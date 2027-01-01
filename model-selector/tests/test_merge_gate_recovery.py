"""Regression tests for the PR #36 merge-gate findings (split-36-b)."""
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
import sqlite3
from contextlib import closing, redirect_stdout
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from model_selector import cli, core
from model_selector.catalog_schema import ESCAPED_STORAGE_PREFIX, escape_id_text, reviewer_order, strings
from model_selector.core import verifier_candidates
from model_selector.opengateway import is_cache_fresh
from model_selector.readiness import resolve_catalog, update_readiness
from model_selector.readiness_schema import validate_readiness
from model_selector.selection_policy import math_candidates, sort_candidates

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
LOCAL_CATALOG = Path(__file__).resolve().parents[1] / "config/catalog.local.json"


def _examples():
    return [json.loads((EXAMPLES / f"{name}.json").read_text())
            for name in ("task", "catalog", "decision")]


def _profile(pid):
    return {"id": pid, "executor": "codex", "model": "fixture", "effort": "high",
            "environment": "local", "quota_group": pid,
            "tools": ["repository", "shell"], "capability_tier": 3,
            "availability": "available", "priority": 1, "usage_rank": 1, "latency_rank": 1}


class PaidMathFallbackGuardTests(unittest.TestCase):
    def test_assigned_workers_disable_paid_fallback(self):
        task, catalog, response = _examples()
        task["routing_intent"] = "math"
        deep = next(p for p in catalog["profiles"] if p["id"] == "deep")
        deep["fallback_only"] = True
        standard = next(p for p in catalog["profiles"] if p["id"] == "standard")
        first = core.route(task, catalog, response)
        packet = {"task": task, "assessment": first["assessment"],
                  "assigned_workers": [core.public_profile(standard)],
                  "disabled_profiles": ["standard"],
                  "candidates": [core.public_profile(deep)]}
        with patch.object(cli, "load", side_effect=[packet, catalog]), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["check-candidates", "--packet", "p", "--catalog", "c"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"], [])


class PacketValidationTests(unittest.TestCase):
    def _packet(self, **overrides):
        task, catalog, _ = _examples()
        packet = {"task": task, "assessment": {}, "candidates": []}
        packet.update(overrides)
        return packet

    def test_malformed_packet_fields_fail_closed(self):
        bad = [
            {"disabled_profiles": "standard"},
            {"assigned_worker_ids": "standard"},
            {"assigned_workers": "standard"},
            {"assigned_workers": [{"id": " "}]},
            {"candidates": "standard"},
            {"preferred_worker": "   "},
            {"preferred_worker": 3},
            {"include_quota_resets": "true"},
            {"assigned_fallback_ids": ""},
            {"assigned_fallback_ids": 0},
            {"assigned_fallback_ids": False},
            {"assigned_fallback_ids": {}},
        ]
        for overrides in bad:
            with self.subTest(overrides=overrides):
                packet = self._packet(**overrides)
                with self.assertRaises(core.InvalidInput):
                    cli.validate_packet(packet)
                with patch.object(cli, "load", return_value=packet), \
                        redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        cli.main(["check-candidates", "--packet", "p", "--catalog", "c"]), 1)

    def test_current_candidates_rejects_falsy_non_list_fallback_ids(self):
        task, catalog, _ = _examples()
        for value in ("", 0, False, {}):
            with self.subTest(value=value), self.assertRaises(core.InvalidInput):
                cli.current_candidates(task, catalog, [], {}, fallback_ids=value)


class VerifierValidationTests(unittest.TestCase):
    def setUp(self):
        self.catalog = json.loads(LOCAL_CATALOG.read_text())
        for profile in self.catalog["profiles"]:
            profile["availability"] = "available"

    def test_blank_intent_and_worker_labels_rejected(self):
        for kwargs in ({"routing_intent": "   "}, {"routing_intent": "a\x00b"},
                       {"worker_family": " "}, {"worker_model": " "},
                       {"worker_profile": " "}, {"blocked_groups": "google-primary"},
                       {"disabled_profiles": "codex-sol-62"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(core.InvalidInput):
                verifier_candidates(self.catalog, "code-reviewer", ["shell"], [2], **kwargs)

    def test_verifier_routes_none_rejected_not_attribute_error(self):
        self.catalog["verifier_routes"] = None
        with self.assertRaises(core.InvalidInput):
            verifier_candidates(self.catalog, "code-reviewer", ["shell"], [2])

    def test_blank_choices_intent_key_rejected(self):
        routes = self.catalog.setdefault("verifier_routes", {})
        routes.setdefault("code-reviewer", {})["standard"] = {"default": "code-reviewer", "  ": "code-reviewer"}
        with self.assertRaises(core.InvalidInput):
            verifier_candidates(self.catalog, "code-reviewer", ["shell"], [2])

    def test_gui_strategy_applies_family_independence_without_routes(self):
        result = verifier_candidates(
            self.catalog, "code-reviewer", ["shell", "repository"], [2, 3],
            strategy="gui-external", routing_intent="math", worker_profile="codex-sol-62-deep")
        self.assertTrue(result["same_worker_family"])
        self.assertNotIn(result["candidates"][0]["id"], result["same_worker_family"])


class CooldownContractTests(unittest.TestCase):
    def test_check_candidates_always_emits_cooldowns_with_quota_resets(self):
        task, catalog, _ = _examples()
        packet = {"task": task, "assessment": {}, "candidates": [],
                  "include_quota_resets": True}
        with patch.object(cli, "load", side_effect=[packet, catalog]), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["check-candidates", "--packet", "p", "--catalog", "c",
                                       "--now", "1000"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["cooldowns"], [])
        self.assertEqual(result["quota_resets"], [])

    def test_verifier_cooldowns_gated_on_queried_pool(self):
        catalog = json.loads(LOCAL_CATALOG.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        pool = set(catalog["routing_preferences"]["code-reviewer"])
        unrelated_profile = dict(next(p for p in catalog["profiles"]
                                      if p["capability_tier"] == 2), id="unrelated-profile")
        catalog["profiles"].append(unrelated_profile)
        unrelated = unrelated_profile["id"]
        self.assertNotIn(unrelated, pool)
        raced = next(pid for pid in catalog["routing_preferences"]["code-reviewer"]
                     if any(p["id"] == pid and p["capability_tier"] in (2, 3)
                            for p in catalog["profiles"]))
        for pid, expect_key in ((unrelated, False), (raced, True)):
            readiness = {"schema_version": 1, "updated_at": 1000,
                         "profiles": {pid: {"blocked_until": 2000}}, "quota_groups": {}}
            with patch.object(cli, "load", return_value=catalog), \
                    patch.object(cli, "load_readiness", return_value=readiness), \
                    redirect_stdout(io.StringIO()) as output:
                rc = cli.main(["verifier-candidates", "--role", "code-reviewer",
                               "--tier", "2", "--tier", "3", "--catalog", "c",
                               "--readiness", "r", "--now", "1000"])
            self.assertEqual(rc, 0, pid)
            self.assertEqual("cooldowns" in json.loads(output.getvalue()), expect_key, pid)


class ClockValidationTests(unittest.TestCase):
    def test_resolve_catalog_validates_now_without_readiness(self):
        _, catalog, _ = _examples()
        with self.assertRaises(core.InvalidInput):
            resolve_catalog(catalog, None, now=-1)

    def test_expired_pricing_never_fresh_at_negative_now(self):
        entry = {"prompt_per_1m": 1, "completion_per_1m": 2, "until_epoch": 105}
        snapshot = {"schema_version": 1, "fetched_at": 0, "ttl_sec": 900,
                    "models": {"m": entry}}
        self.assertFalse(is_cache_fresh(snapshot, -1, {"m"}))
        self.assertFalse(is_cache_fresh(snapshot, 200, {"m"}))
        with self.assertRaises(core.InvalidInput):
            cli._resolve_pricing_overlay({"profiles": []}, None, now=-1)

    def test_handlers_reject_negative_now_without_readiness(self):
        for argv in (["check-candidates", "--packet", "p", "--catalog", "c", "--now", "-1"],
                     ["verifier-candidates", "--role", "code-reviewer", "--tier", "2",
                      "--catalog", "c", "--now", "-1"],
                     ["recommend", "--task", "t", "--catalog", "c", "--now", "-1"]):
            with self.subTest(argv=argv[0]), \
                    patch.object(cli, "load", side_effect=FileNotFoundError) as load_input, \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(argv), 1, argv)
                self.assertEqual(json.loads(output.getvalue())["status"], "error")
                load_input.assert_not_called()


class MathOrderTests(unittest.TestCase):
    def _catalog(self, prefs):
        catalog = {"profiles": [_profile(pid) for pid in ("a", "b", "c")]}
        if prefs is not None:
            catalog["routing_preferences"] = prefs
        return catalog

    def test_duplicate_math_preferences_match_sort_candidates(self):
        catalog = self._catalog({"math": ["a", "b", "a"]})
        self.assertEqual([c["id"] for c in math_candidates(catalog, None, (), ())],
                         ["a", "b", "c"])
        pool = deepcopy(catalog["profiles"])
        sort_candidates(pool, {"routing_intent": "math"}, catalog)
        self.assertEqual([p["id"] for p in pool], ["a", "b", "c"])

    def test_malformed_math_preferences_fail_closed(self):
        for prefs in ({"math": "a"}, {"math": ["a", " "]}, {"math": [1]},
                      {"math": None}, "math", {"math": "standard"}):
            with self.subTest(prefs=prefs), self.assertRaises(ValueError):
                math_candidates(self._catalog(prefs), None, (), ())

    def test_malformed_sort_preferences_fail_closed(self):
        catalog = self._catalog({"math": "a"})
        with self.assertRaises(ValueError):
            sort_candidates(deepcopy(catalog["profiles"]), {"routing_intent": "math"}, catalog)

    def test_omitted_or_empty_math_preferences_use_default(self):
        for prefs in (None, {}, {"math": []}):
            result = math_candidates(self._catalog(prefs), None, (), ())
            self.assertEqual(len(result), 3)


class TaskIdAliasTests(unittest.TestCase):
    def setUp(self):
        self.task, self.catalog, self.response = _examples()
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "assignments.sqlite3"

    @staticmethod
    def _digest(task):
        return hashlib.sha256(json.dumps(
            task, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogateescape")).hexdigest()

    def test_non_utf8_and_literal_backslash_ids_coexist(self):
        non_utf8 = dict(self.task, task_id="a\udcff")
        literal = dict(self.task, task_id=r"a\xff")
        first = cli.recommend(non_utf8, self.catalog, self.response, self.state, now=1000)
        self.assertEqual(first["status"], "assigned")
        self.assertEqual(first["task_id"], r"a\xff")
        second = cli.recommend(literal, self.catalog, self.response, self.state, now=1000)
        self.assertEqual(second["status"], "assigned")
        self.assertEqual(second["task_id"], r"a\\xff")
        self.assertNotIn("reused", second)
        again = cli.recommend(non_utf8, self.catalog, self.response, self.state, now=1000)
        self.assertTrue(again.get("reused"))
        self.assertEqual(again["task_id"], r"a\xff")

    def test_non_utf8_input_never_reuses_legacy_literal_row(self):
        literal = dict(self.task, task_id=r"a\xff")
        # Build a genuine stored assignment, then re-key it as a legacy
        # literal row (raw task_id key, raw digest, raw result identity).
        seeded = cli.recommend(literal, self.catalog, self.response,
                               self.state.with_name("seed.sqlite3"), now=1000)
        stored = {k: v for k, v in seeded.items() if k != "reused"}
        stored["task_id"] = literal["task_id"]
        if "decision_engine" in stored:
            from model_selector.review_queue import checksum
            stored["review_checksum"] = checksum(self._digest(literal), stored)
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("CREATE TABLE assignments "
                       "(task_id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL)")
            db.execute("INSERT INTO assignments VALUES (?, ?, ?)",
                       (literal["task_id"], self._digest(literal), json.dumps(stored)))
        non_utf8 = dict(self.task, task_id="a\udcff")
        result = cli.recommend(non_utf8, self.catalog, self.response, self.state, now=1000)
        self.assertEqual(result["status"], "assigned")
        self.assertNotIn("reused", result)
        with closing(sqlite3.connect(self.state)) as db:
            count = db.execute("SELECT COUNT(*) FROM assignments").fetchone()[0]
        self.assertEqual(count, 2)
        # The legacy literal input still reuses its own row.
        reused = cli.recommend(literal, self.catalog, self.response, self.state, now=1000)
        self.assertTrue(reused.get("reused"))


class DeferredOrderTests(unittest.TestCase):
    def test_deferred_fallbacks_follow_candidate_order_after_rotation(self):
        task, catalog, response = _examples()
        task["routing_intent"] = "math"
        standard = next(p for p in catalog["profiles"] if p["id"] == "standard")
        deep = next(p for p in catalog["profiles"] if p["id"] == "deep")
        catalog["profiles"] = [standard, deep, dict(standard, id="peer")]
        catalog["routing_preferences"] = {"math": ["standard", "deep", "peer"]}

        def readiness(**profiles):
            return {"schema_version": 1, "updated_at": 1000, "profiles": profiles,
                    "quota_groups": {}}

        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "s.sqlite3"
            first = cli.recommend(task, catalog, response, state, now=1000,
                                  readiness=readiness(standard={"blocked_until": 1500}))
            self.assertEqual(first["selection"]["id"], "deep")
            rotated = cli.recommend(
                task, catalog, response, state, now=1100,
                readiness=readiness(standard={"blocked_until": 1500},
                                    deep={"blocked_until": 1300}))
        self.assertEqual(rotated["selection"]["id"], "peer")
        self.assertEqual(rotated["candidate_order"], ["standard", "deep", "peer"])
        self.assertEqual([d["id"] for d in rotated["deferred_fallbacks"]],
                         ["standard", "deep"])


class BackslashAliasRegressionTests(unittest.TestCase):
    def setUp(self):
        self.task, self.catalog, self.response = _examples()

    def _state(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name) / "assignments.sqlite3"

    def test_distinct_backslash_ids_do_not_alias_same_goal(self):
        state = self._state()
        single = dict(self.task, task_id=r"a\b")
        double = dict(self.task, task_id=r"a\\b")
        first = cli.recommend(single, self.catalog, self.response, state, now=1000)
        second = cli.recommend(double, self.catalog, self.response, state, now=1000)
        self.assertEqual((first["status"], second["status"]), ("assigned", "assigned"))
        self.assertNotIn("reused", second)
        self.assertNotEqual(first["task_id"], second["task_id"])
        again = cli.recommend(single, self.catalog, self.response, state, now=1000)
        self.assertTrue(again.get("reused"))
        self.assertEqual(again["task_id"], first["task_id"])

    def test_distinct_backslash_ids_do_not_reject_different_goal(self):
        state = self._state()
        cli.recommend(dict(self.task, task_id=r"a\b"), self.catalog, self.response, state, now=1000)
        other = dict(self.task, task_id=r"a\\b", goal="A completely different goal here")
        result = cli.recommend(other, self.catalog, self.response, state, now=1000)
        self.assertEqual(result["status"], "assigned")

    def test_backslash_ids_do_not_hijack_catalog(self):
        state = self._state()
        double = dict(self.task, task_id=r"a\\b")
        single = dict(self.task, task_id=r"a\b")
        cat_a = dict(self.catalog, version="cat-A")
        cat_b = dict(self.catalog, version="cat-B")
        cli.recommend(double, cat_a, self.response, state, now=1000)
        cli.recommend(single, cat_b, self.response, state, now=1000)
        again = cli.recommend(double, cat_a, self.response, state, now=1000)
        self.assertTrue(again.get("reused"))
        self.assertEqual(again["catalog_version"], "cat-A")

    def test_legacy_digest_mismatch_rejects_without_shadowing(self):
        state = self._state()
        literal = dict(self.task, task_id=r"a\b")
        seeded = cli.recommend(literal, self.catalog, self.response,
                               state.with_name("seed.sqlite3"), now=1000)
        stored = {k: v for k, v in seeded.items() if k != "reused"}
        stored["task_id"] = literal["task_id"]
        if "decision_engine" in stored:
            from model_selector.review_queue import checksum
            stored["review_checksum"] = checksum(
                TaskIdAliasTests._digest(literal), stored)
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("CREATE TABLE assignments "
                       "(task_id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL)")
            db.execute("INSERT INTO assignments VALUES (?, ?, ?)",
                       (literal["task_id"], TaskIdAliasTests._digest(literal), json.dumps(stored)))
        changed = dict(literal, goal="Changed goal after legacy assignment")
        with self.assertRaises(core.InvalidInput):
            cli.recommend(changed, self.catalog, self.response, state, now=1000)
        with closing(sqlite3.connect(state)) as db:
            count = db.execute("SELECT COUNT(*) FROM assignments").fetchone()[0]
        self.assertEqual(count, 1)


class NamespaceInvariantTests(unittest.TestCase):
    def test_nul_and_control_task_ids_rejected_or_escaped(self):
        _, catalog, _ = _examples()
        for task_id in (ESCAPED_STORAGE_PREFIX + "foo", "a\x00b", "  ", None):
            with self.subTest(task_id=task_id), self.assertRaises(core.InvalidInput):
                core.validate({"task_id": task_id, "goal": "g"}, catalog)
        self.assertNotIn("\x00", escape_id_text(ESCAPED_STORAGE_PREFIX + "foo"))
        self.assertEqual(escape_id_text("a\x00b"), r"a\x00b")
        self.assertEqual(escape_id_text("a\x01b"), r"a\x01b")
        self.assertEqual(escape_id_text("plain"), "plain")

    def test_whitespace_and_nul_requested_profile_rejected(self):
        task, catalog, _ = _examples()
        for value in (" ", "  \t ", "deep\x00", "\x00deep"):
            with self.subTest(value=value), self.assertRaises(core.InvalidInput):
                core.validate(dict(task, requested_profile=value), catalog)


class CrossLayerValidationTests(unittest.TestCase):
    def test_nul_rejected_across_layers(self):
        task, catalog, _ = _examples()
        bad_catalog = deepcopy(catalog)
        bad_catalog["routing_preferences"] = {"math": ["standard\x00"]}
        with self.assertRaises(core.InvalidInput):
            resolve_catalog(bad_catalog, None, now=1000)
        with self.assertRaises(core.InvalidInput):
            strings(["a\x00"], "x")
        packet = {"task": task, "assessment": {}, "candidates": [],
                  "assigned_worker_ids": ["a\x00"]}
        with self.assertRaises(core.InvalidInput):
            cli.validate_packet(packet)
        with self.assertRaises(core.InvalidInput):
            cli.validate_packet({"task": task, "assessment": {},
                                   "candidates": [{"id": "a\x00"}]})
        with self.assertRaises(core.InvalidInput):
            cli._packet_cooldowns({"runtime_cooldowns": {"g\x00": 100}})
        local = json.loads(LOCAL_CATALOG.read_text())
        for p in local["profiles"]:
            p["availability"] = "available"
        for kwargs in ({"required_tools": ["shell\x00"]},
                       {"blocked_groups": ["g\x00"]},
                       {"disabled_profiles": ["x\x00"]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(core.InvalidInput):
                if "required_tools" in kwargs:
                    verifier_candidates(local, "code-reviewer", kwargs["required_tools"], [2])
                else:
                    verifier_candidates(local, "code-reviewer", ["shell"], [2], **kwargs)
        base = {"schema_version": 1, "updated_at": 0, "profiles": {}, "quota_groups": {}}
        for mutated in (dict(base, profiles={"p\x00": {}}),
                        dict(base, quota_groups={"g\x00": {}})):
            with self.assertRaises(core.InvalidInput):
                validate_readiness(mutated)


class MinimumTierValidationTests(unittest.TestCase):
    def test_malformed_minimum_tier_rejected_everywhere(self):
        task, catalog, _ = _examples()
        for value in (False, True, -1, "3", 1.5, None):
            with self.subTest(value=value):
                with self.assertRaises(core.InvalidInput):
                    cli.validate_packet({"task": task,
                                           "assessment": {"minimum_tier": value},
                                           "candidates": []})
                with self.assertRaises(core.InvalidInput):
                    cli.current_candidates(task, catalog, [],
                                           {"minimum_tier": value})

    def test_pinned_math_fallback_not_authorized_by_false_tier(self):
        task, catalog, _ = _examples()
        task = dict(task, task_id="pinned-math", requested_profile="deep",
                    routing_intent="math")
        candidates = [core.public_profile(p) for p in catalog["profiles"]]
        with self.assertRaises(core.InvalidInput):
            cli.current_candidates(task, catalog, candidates,
                                   {"minimum_tier": False},
                                   fallback_ids=["fast"])
        current = cli.current_candidates(task, catalog, candidates,
                                         {"minimum_tier": 3},
                                         fallback_ids=["fast"])
        self.assertEqual([c["id"] for c in current], ["deep"])


class VerifierCooldownContractRegressionTests(unittest.TestCase):
    def _run(self, catalog, readiness, extra=()):
        with patch.object(cli, "load", return_value=catalog), \
                patch.object(cli, "load_readiness", return_value=readiness), \
                redirect_stdout(io.StringIO()) as output:
            rc = cli.main(["verifier-candidates", "--role", "code-reviewer",
                           "--tier", "2", "--tier", "3", "--catalog", "c",
                           "--readiness", "r", "--now", "1000", *extra])
        self.assertEqual(rc, 0)
        return json.loads(output.getvalue())

    def _pool_profile(self, catalog):
        pool = catalog["routing_preferences"]["code-reviewer"]
        return next(p for p in catalog["profiles"]
                    if p["id"] in pool and p["capability_tier"] in (2, 3))

    def test_no_cooldowns_key_for_unknown_unavailable_or_blocked_pool(self):
        catalog = json.loads(LOCAL_CATALOG.read_text())  # static availability unknown
        profile = self._pool_profile(catalog)
        readiness = {"schema_version": 1, "updated_at": 1000,
                     "profiles": {profile["id"]: {"blocked_until": 2000}},
                     "quota_groups": {}}
        self.assertNotIn("cooldowns", self._run(catalog, readiness))

        for p in catalog["profiles"]:
            p["availability"] = "available"
        demoted = {"schema_version": 1, "updated_at": 1000,
                   "profiles": {profile["id"]: {"availability": "unavailable",
                                                 "blocked_until": 2000}},
                   "quota_groups": {}}
        self.assertNotIn("cooldowns", self._run(catalog, demoted))
        blocked = {"schema_version": 1, "updated_at": 1000,
                   "profiles": {profile["id"]: {"blocked_until": 2000}},
                   "quota_groups": {}}
        result = self._run(catalog, blocked,
                           ("--blocked-group", profile["quota_group"]))
        self.assertNotIn("cooldowns", result)


class SymlinkSidecarAndStaleWriteTests(unittest.TestCase):
    def test_recommend_rejects_resolved_output_at_symlinked_state_sidecar(self):
        task, catalog, response = _examples()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "real.sqlite3"
            state = root / "link.sqlite3"
            state.symlink_to(target)
            with self.assertRaises(core.InvalidInput):
                cli.recommend(task, catalog, response, state, now=1000,
                              resolved_output=str(state) + "-wal")

    def test_stale_readiness_update_does_not_rewrite_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "readiness.json"
            update_readiness(path, event="set-availability", now=2000,
                             profile_id="p1", availability="available",
                             verified_by="operator")
            before = path.read_bytes()
            result = update_readiness(path, event="auth_error", now=1000,
                                      profile_id="p1")
            self.assertFalse(result["applied"])
            self.assertTrue(result["stale"])
            self.assertEqual(path.read_bytes(), before)


class AssessmentRoutingIntentValidationTests(unittest.TestCase):
    MALFORMED = ("   ", "math\x00", 123, True, ["math"], "", False, 0)

    def test_validate_packet_rejects_malformed_assessment_routing_intent(self):
        task, _, _ = _examples()
        for value in self.MALFORMED:
            with self.subTest(value=value), self.assertRaises(core.InvalidInput):
                cli.validate_packet({"task": task,
                                     "assessment": {"routing_intent": value},
                                     "candidates": []})

    def test_validate_packet_allows_omitted_none_and_valid_intent(self):
        task, _, _ = _examples()
        for assessment in ({}, {"routing_intent": None}, {"routing_intent": "math"}):
            with self.subTest(assessment=assessment):
                cli.validate_packet({"task": task, "assessment": assessment,
                                     "candidates": []})

    def test_current_candidates_and_assignment_intent_reject_malformed(self):
        task, catalog, _ = _examples()
        task = dict(task, routing_intent="math")
        for value in self.MALFORMED:
            with self.subTest(value=value):
                with self.assertRaises(core.InvalidInput):
                    cli.current_candidates(task, catalog, [], {"routing_intent": value})
                with self.assertRaises(core.InvalidInput):
                    cli.assignment_intent(task, catalog, {"routing_intent": value})
        # Omitted/None assessment intent falls back to the task intent.
        self.assertEqual(cli.assignment_intent(task, catalog, {}), "math")
        self.assertEqual(cli.assignment_intent(task, catalog, {"routing_intent": None}), "math")
        self.assertEqual(cli.assignment_intent(task, catalog, {"routing_intent": "analysis"}), "analysis")

    def test_malformed_assessment_intent_cannot_authorize_paid_math_fallback(self):
        task, catalog, response = _examples()
        task["routing_intent"] = "math"
        deep = next(p for p in catalog["profiles"] if p["id"] == "deep")
        deep["fallback_only"] = True
        standard = next(p for p in catalog["profiles"] if p["id"] == "standard")
        first = core.route(task, catalog, response)
        for value in ("   ", "math\x00", 123, True, ["math"], "", False, 0):
            with self.subTest(value=value):
                assessment = {**first["assessment"], "routing_intent": value}
                packet = {"task": task, "assessment": assessment,
                          "assigned_workers": [core.public_profile(standard)],
                          "disabled_profiles": ["standard"],
                          "candidates": [core.public_profile(deep)]}
                with patch.object(cli, "load", side_effect=[packet, catalog]), \
                        redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(
                        cli.main(["check-candidates", "--packet", "p", "--catalog", "c"]), 1)
                self.assertNotIn('"deep"', output.getvalue())


class CooldownPartialCandidateTests(unittest.TestCase):
    def test_deadlines_skip_partial_and_unhashable_candidates(self):
        readiness = {"profiles": {}, "quota_groups": {"g": {"blocked_until": 2000}}}
        candidates = [{"id": "stale-worker"},
                      {"id": "list-group", "quota_group": ["g"]},
                      {"id": "dict-group", "quota_group": {"g": 1}},
                      {"quota_group": "g"},
                      "not-a-dict",
                      {"id": "standard", "quota_group": "g"},
                      {"id": "profile-only", "quota_group": "other"}]
        readiness["profiles"]["profile-only"] = {"blocked_until": 1500}
        self.assertEqual(cli._deadlines(readiness, candidates, 1000),
                         {"standard": 2000, "profile-only": 1500})

    def test_check_candidates_with_quota_resets_tolerates_partial_candidates(self):
        task, catalog, _ = _examples()
        task = dict(task, routing_intent="math")
        standard = next(p for p in catalog["profiles"] if p["id"] == "standard")
        packet = {"task": task, "assessment": {"independent_verification_recommended": True},
                  "candidates": [core.public_profile(standard),
                                 {"id": "stale-worker"},
                                 {"id": "list-group", "quota_group": ["g"]},
                                 {"id": "dict-group", "quota_group": {"g": 1}}],
                  "runtime_cooldowns": {"g": 2000},
                  "include_quota_resets": True}
        with patch.object(cli, "load", side_effect=[packet, catalog]), \
                redirect_stdout(io.StringIO()) as output:
            rc = cli.main(["check-candidates", "--packet", "p", "--catalog", "c",
                           "--now", "1000"])
        self.assertEqual(rc, 0)
        result = json.loads(output.getvalue())
        self.assertEqual([c["id"] for c in result["candidates"]], ["standard"])
        self.assertEqual(result["cooldowns"], [])
        self.assertEqual(result["quota_resets"], [])


class DirectApiValidationTests(unittest.TestCase):
    def test_validate_catalog_rejects_non_dict(self):
        for value in (None, [], "catalog", 3):
            with self.subTest(value=value), self.assertRaises(core.InvalidInput):
                core.validate_catalog(value)

    def test_verifier_candidates_rejects_non_iterable_tiers(self):
        catalog = json.loads(LOCAL_CATALOG.read_text())
        for value in (3, None):
            with self.subTest(value=value), self.assertRaises(core.InvalidInput):
                verifier_candidates(catalog, "code-reviewer", ["shell"], value)

    def test_with_cooldowns_does_not_mutate_supplied_readiness(self):
        from model_selector.readiness_schema import with_cooldowns
        readiness = {"schema_version": 1, "updated_at": 1000, "profiles": {},
                     "quota_groups": {"g": {"blocked_until": 1200}}}
        updated = with_cooldowns(readiness, [("g", 2000)], 1000)
        self.assertEqual(readiness["quota_groups"]["g"]["blocked_until"], 1200)
        self.assertEqual(updated["quota_groups"]["g"]["blocked_until"], 2000)


class SymmetricMalformedIntentAndCooldownTests(unittest.TestCase):
    """Same defect class as the assessment-intent fix, on sibling paths
    that never ran validate() first: task_intent/requires_cloud,
    selection_policy.sort_candidates (all copies share this source),
    and with_cooldowns group pairs."""

    MALFORMED = (["math"], {"math": 1}, 123, True, "   ", "math\x00", "", False, 0)

    def test_task_intent_rejects_malformed_routing_intent(self):
        for value in self.MALFORMED:
            with self.subTest(value=value), self.assertRaises(core.InvalidInput):
                core.task_intent({"routing_intent": value, "goal": "prove convergence"},
                                 {"infer_intent": True})
        # Valid/omitted/None behaviour is unchanged.
        self.assertEqual(core.task_intent({"routing_intent": "math"}, {"infer_intent": True}), "math")
        self.assertIsNone(core.task_intent({"goal": "x"}, {"infer_intent": False}))
        self.assertEqual(core.task_intent({"goal": "prove convergence"}, {"infer_intent": True}), "math")

    def test_task_intent_rejects_non_string_goal_when_inferring(self):
        with self.assertRaises(core.InvalidInput):
            core.task_intent({"goal": 123}, {"infer_intent": True})
        with self.assertRaises(core.InvalidInput):
            core.task_intent({"goal": "x"}, None)
        with self.assertRaises(core.InvalidInput):
            core.task_intent(None, {"infer_intent": True})

    def test_requires_cloud_rejects_malformed_routing_intent(self):
        for value in self.MALFORMED:
            with self.subTest(value=value), self.assertRaises(core.InvalidInput):
                core.requires_cloud({"routing_intent": value, "goal": "x"})
        self.assertTrue(core.requires_cloud({"routing_intent": "ci_execution", "goal": "x"}))
        self.assertFalse(core.requires_cloud({"routing_intent": "math", "goal": "write docs"}))

    def test_sort_candidates_rejects_malformed_routing_intent(self):
        def pool():
            return [_profile("a"), _profile("b")]
        catalog = {"routing_preferences": {"math": ["a"]}}
        for value in self.MALFORMED:
            with self.subTest(value=value), self.assertRaises(ValueError):
                sort_candidates(pool(), {"routing_intent": value}, catalog)
        with self.assertRaises(ValueError):
            sort_candidates(pool(), None, catalog)
        # Valid intent still orders by the intent preference list.
        ordered = pool()
        sort_candidates(ordered, {"routing_intent": "math"}, catalog)
        self.assertEqual([p["id"] for p in ordered], ["a", "b"])

    def test_with_cooldowns_rejects_malformed_groups_as_invalid_input(self):
        from model_selector.readiness_schema import with_cooldowns
        for groups in (None, 3, "g", [("g",)], [("g", 1, 2)], [123], [None]):
            with self.subTest(groups=groups), self.assertRaises(core.InvalidInput):
                with_cooldowns(None, groups, 1000)
        # A bad later pair must not partially apply earlier pairs to the
        # caller's snapshot.
        readiness = {"schema_version": 1, "updated_at": 1000, "profiles": {},
                     "quota_groups": {"g": {"blocked_until": 1200}}}
        with self.assertRaises(core.InvalidInput):
            with_cooldowns(readiness, [("g", 2000), ("h",)], 1000)
        self.assertEqual(readiness["quota_groups"]["g"]["blocked_until"], 1200)


class GateReworkRegressionTests(unittest.TestCase):
    """PR #36 gate rework: readiness validation before cooldown overlays,
    cooldown pair shape, and trimmed worker_family (single-owner rule)."""

    def _valid_readiness(self):
        return {"schema_version": 1, "updated_at": 1000, "profiles": {},
                "quota_groups": {"g": {"blocked_until": 1200}}}

    def test_with_cooldowns_validates_readiness_before_overlay(self):
        from model_selector.readiness_schema import with_cooldowns
        base = self._valid_readiness()
        malformed = [
            dict(base, profiles="corrupt"),
            dict(base, quota_groups={"g": "corrupt"}),
            dict(base, quota_groups={"g": {"blocked_until": "bad"}}),
            dict(base, quota_groups={"g": {"blocked_until": -5}}),
            dict(base, profiles={"p": {"blocked_until": "bad"}}),
            dict(base, schema_version=999),
            dict(base, unknown_key=1),
            dict(base, profiles={"p": {"availability": "available"}}),
            {"schema_version": 1, "updated_at": 1000},
            "corrupt",
            ["not-a-dict"],
        ]
        for readiness in malformed:
            for groups in ([("g", 2000)], []):
                with self.subTest(readiness=repr(readiness)[:60], groups=groups), \
                        self.assertRaises(core.InvalidInput):
                    with_cooldowns(deepcopy(readiness), groups, 1000)

    def test_with_cooldowns_preserves_none_and_copies_valid_snapshot(self):
        from model_selector.readiness_schema import with_cooldowns
        self.assertIsNone(with_cooldowns(None, [], 1000))
        readiness = self._valid_readiness()
        updated = with_cooldowns(readiness, [], 1000)
        self.assertEqual(updated, readiness)
        self.assertIsNot(updated, readiness)
        updated = with_cooldowns(readiness, [("g", 900)], 1000)
        self.assertEqual(updated["quota_groups"]["g"]["blocked_until"], 1200)
        self.assertEqual(readiness["quota_groups"]["g"]["blocked_until"], 1200)

    def test_with_cooldowns_rejects_non_pair_containers_and_items(self):
        from model_selector.readiness_schema import with_cooldowns
        bad = [
            {"g1": 2000},
            bytearray(b"g5"),
            b"g5",
            "g5",
            ["g5"],
            [{"g": 100, "5": 200}],
            [123],
            [("g", 2000), "h5"],
            [("g", 2000), {"h": 1}],
        ]
        for groups in bad:
            with self.subTest(groups=repr(groups)), self.assertRaises(core.InvalidInput):
                with_cooldowns(None, groups, 1000)
            with self.subTest(groups=repr(groups), snapshot=True), \
                    self.assertRaises(core.InvalidInput):
                with_cooldowns(self._valid_readiness(), groups, 1000)
        # Accepted shapes: list-of-lists (argparse --cooling-group), tuples,
        # and dict.items() (check-candidates runtime_cooldowns path).
        for groups in ([["g", 2000]], [("g", 2000)], {"g": 2000}.items()):
            with self.subTest(groups=repr(groups)):
                updated = with_cooldowns(None, groups, 1000)
                self.assertEqual(updated["quota_groups"]["g"]["blocked_until"], 2000)

    def test_worker_family_whitespace_rejected_and_shared_with_catalog(self):
        from model_selector.catalog_schema import is_valid_family, validate_catalog
        self.assertTrue(is_valid_family("sol"))
        for value in (" sol ", "sol ", " sol", "\tsol", "", " ", None, 3):
            with self.subTest(value=value):
                self.assertFalse(is_valid_family(value))
        catalog = json.loads(LOCAL_CATALOG.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        for kwargs in ({"worker_family": " sol "},
                       {"worker_family": "sol "},
                       {"worker_profile": "agy-neon-high", "worker_family": " neon "}):
            with self.subTest(kwargs=kwargs), self.assertRaises(core.InvalidInput):
                verifier_candidates(catalog, "code-reviewer", ["shell", "repository"],
                                    [2, 3], routing_intent="math", **kwargs)
        # Catalog-side family shares the same rule.
        bad_catalog = deepcopy(catalog)
        next(p for p in bad_catalog["profiles"] if p.get("family"))["family"] = " sol "
        with self.assertRaises(core.InvalidInput):
            validate_catalog(bad_catalog)
        # Valid family still constrains ranking (same-family not first).
        result = verifier_candidates(catalog, "code-reviewer", ["shell", "repository"],
                                     [2, 3], routing_intent="math", worker_family="sol")
        self.assertIn("codex-sol-62", result["same_worker_family"])
        self.assertNotEqual(result["candidates"][0]["id"], "codex-sol-62")

    def test_cli_worker_family_whitespace_fails_closed(self):
        catalog = json.loads(LOCAL_CATALOG.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        with patch.object(cli, "load", return_value=catalog), \
                redirect_stdout(io.StringIO()) as output:
            rc = cli.main(["verifier-candidates", "--role", "code-reviewer",
                           "--tool", "shell", "--tier", "2", "--tier", "3",
                           "--catalog", "c", "--worker-family", " sol "])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(output.getvalue())["status"], "error")


class SecondGateReworkRegressionTests(unittest.TestCase):
    """Rework gate: adjacent/lone surrogates, strategy/catalog/infer types."""

    def setUp(self):
        self.task, self.catalog, self.response = _examples()

    def test_adjacent_surrogateescape_ids_escape_injectively_and_bind_sqlite(self):
        adjacent = ["\udcc3\udca9", "a\udcc3\udca9b", "\udce2\udc80\udc94",
                    "\ud800", "\udfff", "\udc00", "\udcff"]
        for task_id in adjacent:
            with self.subTest(task_id=repr(task_id)):
                escaped = escape_id_text(task_id)
                escaped.encode("utf-8")  # strict: must be SQLite-bindable
                self.assertNotEqual(escaped, task_id)
                self.assertNotIn("\x00", escaped)
        # Adjacent surrogateescape bytes must not collapse onto valid é.
        self.assertEqual(escape_id_text("\udcc3\udca9"), r"\xc3\xa9")
        self.assertEqual(escape_id_text("a\udcff"), r"a\xff")
        self.assertEqual(escape_id_text("\ud800"), r"\ud800")
        self.assertNotEqual(escape_id_text("\udcc3\udca9\\"),
                            escape_id_text("é\\"))
        # End-to-end through recommend/SQLite: adjacent-surrogate and
        # valid-é backslash IDs coexist without aliasing or crashing.
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "assignments.sqlite3"
            for task_id in ("a\udcc3\udca9b", "é\\"):
                result = cli.recommend(dict(self.task, task_id=task_id),
                                       self.catalog, self.response, state, now=1000)
                self.assertEqual(result["status"], "assigned", task_id)
                self.assertNotIn("reused", result)
            again = cli.recommend(dict(self.task, task_id="a\udcc3\udca9b"),
                                  self.catalog, self.response, state, now=1000)
            self.assertTrue(again.get("reused"))
            lone = cli.recommend(dict(self.task, task_id="\ud800x"),
                                 self.catalog, self.response, state, now=1000)
            self.assertEqual(lone["status"], "assigned")
            self.assertEqual(lone["task_id"], r"\ud800x")

    def test_surrogate_safe_digests_are_injective_and_crash_free(self):
        from model_selector.catalog_schema import json_digest
        from model_selector.revmux import digest as revmux_digest
        self.assertNotEqual(json_digest({"x": "\udcc3\udca9"}, sort_keys=True),
                            json_digest({"x": "é"}, sort_keys=True))
        self.assertNotEqual(revmux_digest({"x": "\udcc3\udca9\\"}),
                            revmux_digest({"x": "é\\"}))
        # Lone (non-surrogateescape) surrogates must not raise.
        json_digest({"x": "\ud800"}, sort_keys=True)
        revmux_digest({"x": "\ud800"})
        # Readiness canonical hash (apply_readiness via resolve_catalog)
        # must not crash or collapse surrogate vs valid text.
        def version_for(pid):
            readiness = {"schema_version": 1, "updated_at": 1000,
                         "profiles": {pid: {"blocked_until": 1200}},
                         "quota_groups": {}}
            return resolve_catalog(self.catalog, readiness, now=1000)["version"]
        self.assertNotEqual(version_for("\udcc3\udca9"), version_for("é"))
        self.assertTrue(version_for("\ud800"))

    def test_verifier_strategy_unhashable_and_tiers_container_fail_closed(self):
        catalog = json.loads(LOCAL_CATALOG.read_text())
        for p in catalog["profiles"]:
            p["availability"] = "available"
        for strategy in (["standard"], {"a": 1}, None, 123, b"standard"):
            with self.subTest(strategy=repr(strategy)), \
                    self.assertRaises(core.InvalidInput):
                verifier_candidates(catalog, "code-reviewer", ["shell"], [2],
                                    strategy=strategy)
        for tiers in (bytearray(b"\x02"), {2: "bad"}, "2", b"2"):
            with self.subTest(tiers=repr(tiers)), \
                    self.assertRaises(core.InvalidInput):
                verifier_candidates(catalog, "code-reviewer", ["shell"], tiers)

    def test_sort_candidates_rejects_non_dict_catalog(self):
        pool = lambda: [_profile("a"), _profile("b")]
        for catalog in (None, "bad", [], 123):
            with self.subTest(catalog=repr(catalog)), \
                    self.assertRaisesRegex(ValueError, "catalog must be an object"):
                sort_candidates(pool(), {}, catalog)

    def test_task_intent_rejects_non_bool_infer_intent_on_all_paths(self):
        for value in ("false", 1, 0, [1], "true", None):
            with self.subTest(infer_intent=repr(value)):
                with self.assertRaises(core.InvalidInput):
                    core.task_intent({"goal": "prove convergence"},
                                     {"infer_intent": value})
                # Even with an explicit intent (pre-fix early return).
                with self.assertRaises(core.InvalidInput):
                    core.task_intent({"routing_intent": "math", "goal": "x"},
                                     {"infer_intent": value})
                with self.assertRaises(core.InvalidInput):
                    cli.assignment_intent({"goal": "prove convergence"},
                                          {"infer_intent": value}, {})
                with self.assertRaises(core.InvalidInput):
                    core.sort_candidates([_profile("a")], {"goal": "prove convergence"},
                                         {"infer_intent": value})
        self.assertEqual(core.task_intent({"goal": "prove convergence"},
                                          {"infer_intent": True}), "math")
        self.assertIsNone(core.task_intent({"goal": "prove convergence"},
                                           {"infer_intent": False}))


def _run_strict_stdout(callback):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8", errors="strict")
    try:
        with redirect_stdout(stream):
            result = callback()
        stream.flush()
        text = raw.getvalue().decode("utf-8")
    finally:
        stream.detach()
    return result, text


class SurrogateStdoutAndFetchOrderTests(unittest.TestCase):
    """Third gate rework: all ensure_ascii=False CLI stdout emitters must
    use the surrogate-safe json_text policy, and sync-opengateway-pricing
    must validate inputs before any network fetch or cache write."""

    def setUp(self):
        self.task, self.catalog, self.response = _examples()

    def _write_json(self, path, value):
        path.write_text(json.dumps(value, ensure_ascii=True))
        return path

    def test_review_queue_and_update_readiness_stdout_escape_surrogates(self):
        queue_result = {
            "status": "ok", "version": "4", "simulation": False,
            "order": "lower_mass", "execution_authorized": False,
            "counts": {}, "items": [{"task_id": "queue-\ud800"}],
        }
        with patch.object(cli, "review_queue", return_value=queue_result):
            rc, text = _run_strict_stdout(
                lambda: cli.main(["review-queue", "--state", "state.sqlite3"]))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(text)["items"][0]["task_id"], "queue-\ud800")

        updated = {"updated_at": 1000, "availability_seq": "seq-\ud800",
                   "applied": True, "stale": False}
        with patch.object(cli, "update_readiness", return_value=updated):
            rc, text = _run_strict_stdout(
                lambda: cli.main(["update-readiness", "--readiness", "r.json",
                                  "--event", "quota_429"]))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(text)["availability_seq"], "seq-\ud800")

    def test_recommend_cli_stdout_succeeds_after_commit_and_resolved_write(self):
        self.catalog["version"] = "catalog-\ud800"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_path = self._write_json(root / "task.json", self.task)
            catalog_path = self._write_json(root / "catalog.json", self.catalog)
            decision_path = self._write_json(root / "decision.json", self.response)
            state = root / "state.sqlite3"
            resolved = root / "resolved.json"
            rc, text = _run_strict_stdout(
                lambda: cli.main(["recommend", "--task", str(task_path),
                                  "--catalog", str(catalog_path),
                                  "--decision-file", str(decision_path),
                                  "--state", str(state),
                                  "--resolved-output", str(resolved),
                                  "--no-opengateway-pricing", "--now", "1000"]))
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text)["catalog_version"], "catalog-\ud800")
            self.assertTrue(resolved.exists())
            self.assertEqual(json.loads(resolved.read_text())["version"], "catalog-\ud800")
            with closing(sqlite3.connect(state)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM assignments").fetchone()[0], 1)

    def test_resolve_catalog_cli_stdout_succeeds_after_output_writes(self):
        self.catalog["version"] = "catalog-\ud800"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog_path = self._write_json(root / "catalog.json", self.catalog)
            readiness_path = self._write_json(
                root / "readiness.json",
                {"schema_version": 1, "updated_at": 1000, "profiles": {}, "quota_groups": {}})
            readiness_path.chmod(0o600)
            output = root / "resolved.json"
            planning = root / "planning.json"
            rc, text = _run_strict_stdout(
                lambda: cli.main(["resolve-catalog", "--catalog", str(catalog_path),
                                  "--readiness", str(readiness_path),
                                  "--output", str(output),
                                  "--planning-output", str(planning),
                                  "--no-opengateway-pricing", "--now", "1000"]))
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(text)["version"].startswith("catalog-\ud800+readiness:"))
            self.assertTrue(output.exists() and planning.exists())
            self.assertTrue(json.loads(output.read_text())["version"].startswith(
                "catalog-\ud800+readiness:"))

    def test_sync_opengateway_pricing_stdout_escapes_surrogate_paths_and_ids(self):
        self.catalog["profiles"][0] = dict(
            self.catalog["profiles"][0], id="profile-\ud800",
            quota_group="opengateway", model="opengateway/model-a")
        snapshot = {"schema_version": 1, "source_url": "https://example.invalid/models",
                    "fetched_at": int(time.time()), "ttl_sec": 900,
                    "models": {"model-a": {"prompt_per_1m": 1.0, "completion_per_1m": 2.0}}}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog_path = self._write_json(root / "catalog.json", self.catalog)
            cache_path = root / os.fsdecode(b"pricing-\xff.json")
            with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing",
                       return_value=snapshot) as fetch:
                rc, text = _run_strict_stdout(
                    lambda: cli.main(["sync-opengateway-pricing",
                                      "--catalog", str(catalog_path),
                                      "--cache", str(cache_path)]))
            self.assertEqual(rc, 0)
            fetch.assert_called_once()
            # macOS APFS/HFS+ reject non-UTF-8 filenames (OSError EILSEQ in
            # write_bytes_atomic, swallowed by load_or_refresh_pricing), so
            # the cache file may legitimately never appear there. Probe this
            # filesystem's support before asserting persistence; the rc,
            # fetch, and strict-UTF-8 stdout round-trip assertions above and
            # below are unconditional on every platform.
            probe_path = root / os.fsdecode(b"pricing-probe-\xff.json")
            try:
                probe_path.write_bytes(b"probe")
            except OSError:
                supports_non_utf8_names = False
            else:
                supports_non_utf8_names = True
                probe_path.unlink()
            if supports_non_utf8_names:
                self.assertTrue(cache_path.exists())
                self.assertEqual(
                    json.loads(cache_path.read_text(encoding="utf-8"))["models"],
                    snapshot["models"])
            else:
                self.assertFalse(cache_path.exists())
            result = json.loads(text)
            self.assertEqual(result["cache_path"], str(cache_path))
            self.assertEqual(result["ranking"][0]["profile_id"], "profile-\ud800")

    def test_sync_opengateway_pricing_persists_cache_with_utf8_name(self):
        # Companion to the non-UTF-8-name test above: cache persistence is
        # asserted unconditionally with a UTF-8 filename (supported on every
        # filesystem, including macOS APFS/HFS+).
        self.catalog["profiles"][0] = dict(
            self.catalog["profiles"][0], id="profile-\ud800",
            quota_group="opengateway", model="opengateway/model-a")
        snapshot = {"schema_version": 1, "source_url": "https://example.invalid/models",
                    "fetched_at": int(time.time()), "ttl_sec": 900,
                    "models": {"model-a": {"prompt_per_1m": 1.0, "completion_per_1m": 2.0}}}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog_path = self._write_json(root / "catalog.json", self.catalog)
            cache_path = root / "pricing.json"
            with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing",
                       return_value=snapshot) as fetch:
                rc, text = _run_strict_stdout(
                    lambda: cli.main(["sync-opengateway-pricing",
                                      "--catalog", str(catalog_path),
                                      "--cache", str(cache_path)]))
            self.assertEqual(rc, 0)
            fetch.assert_called_once()
            self.assertTrue(cache_path.exists())
            self.assertEqual(
                json.loads(cache_path.read_text(encoding="utf-8"))["models"],
                snapshot["models"])
            result = json.loads(text)
            self.assertEqual(result["cache_path"], str(cache_path))
            self.assertEqual(result["ranking"][0]["profile_id"], "profile-\ud800")

    def test_decision_request_body_and_send_request_escape_surrogates(self):
        from model_selector import decision

        task = {"goal": "goal-\ud800", "acceptance": ["accept-\udcff"],
                "required_tools": ["tool"], "secret": "must-not-leak"}
        body = decision.request_body(task)
        # Input must be strict-UTF-8 encodable and round-trip the surrogates.
        body["input"].encode("utf-8")
        self.assertEqual(json.loads(body["input"])["goal"], "goal-\ud800")
        self.assertEqual(json.loads(body["input"])["acceptance"], ["accept-\udcff"])
        self.assertNotIn("must-not-leak", body["input"])

        captured = {}

        class _Response:
            def read(self, _size):
                return b'{"ok": true}'

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _Opener:
            def open(self, req, timeout=None):
                captured["data"] = req.data
                captured["timeout"] = timeout
                return _Response()

        with patch("model_selector.decision.urllib.request.build_opener",
                   return_value=_Opener()):
            result = decision.send_request(body, "test-key", timeout=5)
        self.assertEqual(result, {"ok": True})
        # Wire bytes must be strict UTF-8 and round-trip the surrogates.
        self.assertEqual(json.loads(captured["data"].decode("utf-8"))["input"],
                         body["input"])

    def test_inventory_main_stdout_escapes_surrogate_profile_id(self):
        from model_selector import inventory

        result = {"observed_at": "2026-01-01T00:00:00+00:00", "executors": {},
                  "catalog_checks": [{"profile_id": "profile-\ud800",
                                       "registry_status": "model_not_observed",
                                       "availability": "unknown"}]}
        with patch.object(inventory, "collect", return_value=result), \
                patch.object(sys, "argv", ["inventory.py"]):
            rc, text = _run_strict_stdout(inventory.main)
        self.assertEqual(
            json.loads(text)["catalog_checks"][0]["profile_id"], "profile-\ud800")

    def test_sync_opengateway_pricing_validates_before_fetch_or_cache_write(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "pricing.json"
            bad_catalog = root / "bad-catalog.json"
            self._write_json(bad_catalog, {"profiles": "not-a-list"})
            valid_catalog = self._write_json(root / "catalog.json", self.catalog)
            bad_readiness = root / "bad-readiness.json"
            self._write_json(bad_readiness, {"schema_version": 999})
            bad_readiness.chmod(0o600)
            for argv in (
                ["sync-opengateway-pricing", "--catalog", str(bad_catalog),
                 "--cache", str(cache_path)],
                ["sync-opengateway-pricing", "--catalog", str(valid_catalog),
                 "--readiness", str(bad_readiness), "--cache", str(cache_path)],
            ):
                with self.subTest(argv=argv), \
                        patch("model_selector.opengateway.pricing.fetch_opengateway_pricing") as fetch:
                    rc, text = _run_strict_stdout(lambda: cli.main(argv))
                    self.assertEqual(rc, 1)
                    self.assertEqual(json.loads(text)["status"], "error")
                    fetch.assert_not_called()
                    self.assertFalse(cache_path.exists())

    def test_revmux_cli_stdout_escapes_surrogate_revision(self):
        from model_selector import revmux
        fixtures = EXAMPLES / "revmux"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            review = json.loads((fixtures / "review.json").read_text())
            review["revision"] = "revision-\ud800"
            decisions = json.loads((fixtures / "decisions.fixture.json").read_text())
            decisions["review_sha256"] = revmux.digest(review)
            review_path = self._write_json(root / "review.json", review)
            decisions_path = self._write_json(root / "decisions.json", decisions)
            argv = ["revmux", "--review", str(review_path),
                    "--catalog", str(fixtures / "catalog.fixture.json"),
                    "--inventory", str(EXAMPLES.parent / "docs/model-inventory.json"),
                    "--decisions-file", str(decisions_path),
                    "--body-file", str(fixtures / "profile-body.md")]
            with patch.object(sys, "argv", argv):
                rc, text = _run_strict_stdout(revmux.main)
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text)["revision"], "revision-\ud800")

    def test_revmux_selector_cli_stdout_escapes_surrogate_revision(self):
        from model_selector import revmux, revmux_selector
        fixtures = EXAMPLES / "revmux"
        now = datetime(2026, 11, 13, tzinfo=timezone.utc)
        catalog = json.loads((fixtures / "catalog.fixture.json").read_text())
        inventory = json.loads((EXAMPLES.parent / "docs/model-inventory.json").read_text())
        review = json.loads((fixtures / "review.json").read_text())
        review["revision"] = "revision-\ud800"
        readiness = {
            "schema_version": 1, "simulation": True,
            "catalog_sha256": revmux.digest(catalog),
            "inventory_sha256": revmux.digest(inventory),
            "checked_at": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(minutes=14)).isoformat(),
            "profiles": [{"profile_id": p["id"], "profile_sha256": revmux.digest(p),
                          "checks": {"authentication": True, "quota": True,
                                     "repository": True, "shell": True},
                          "evidence_id": "fabricated-unit-test-evidence"}
                         for p in catalog["profiles"]],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            review_path = self._write_json(root / "review.json", review)
            readiness_path = self._write_json(root / "readiness.json", readiness)
            argv = ["--decision-source", "selector",
                    "--review", str(review_path),
                    "--catalog", str(fixtures / "catalog.fixture.json"),
                    "--inventory", str(EXAMPLES.parent / "docs/model-inventory.json"),
                    "--readiness", str(readiness_path),
                    "--body-file", str(fixtures / "profile-body.md")]
            with patch.object(revmux_selector, "utc_now", return_value=now):
                rc, text = _run_strict_stdout(
                    lambda: revmux_selector.main(argv))
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(text)["revision"], "revision-\ud800")


class CircularSymlinkLoopSafetyTests(unittest.TestCase):
    """PR #36: circular symlinks are rejected portably before writes/pricing."""

    def setUp(self):
        self.task, self.catalog, self.response = _examples()
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _subdir(self, name):
        path = self.root / name
        path.mkdir()
        return path

    def _write_json(self, path, value):
        path.write_text(json.dumps(value, ensure_ascii=True))
        path.chmod(0o600)
        return path

    def test_write_bytes_atomic_and_update_readiness_reject_circular_paths(self):
        from model_selector.catalog_schema import write_bytes_atomic
        loop_dir = self.root / "loopdir"
        loop_dir.symlink_to("loopdir")
        with self.assertRaises(core.InvalidInput):
            write_bytes_atomic(loop_dir / "out.json", b"{}")
        with self.assertRaises(core.InvalidInput):
            update_readiness(loop_dir / "nested" / "readiness.json",
                             event="quota_429", quota_group="g",
                             blocked_until=10, now=1000)

        sidecar_dir = self._subdir("sidecar")
        out = sidecar_dir / "out.json"
        (sidecar_dir / "out.json.lock").symlink_to("out.json.lock")
        with self.assertRaises(core.InvalidInput):
            write_bytes_atomic(out, b"{}")
        self.assertFalse(out.exists())

        lock_dir = self._subdir("lock")
        rpath = lock_dir / "readiness.json"
        (lock_dir / "readiness.json.lock").symlink_to("readiness.json.lock")
        with self.assertRaises(core.InvalidInput):
            update_readiness(rpath, event="quota_429", quota_group="g",
                             blocked_until=10, now=1000)
        self.assertFalse(rpath.exists())

    def test_paths_conflict_and_resolved_output_reject_circular_families(self):
        from model_selector.catalog_schema import paths_conflict
        loop_dir = self.root / "loopdir"
        loop_dir.symlink_to("loopdir")
        with self.assertRaises(core.InvalidInput):
            paths_conflict(loop_dir / "out.json", [])

        mutual = self._subdir("mutual")
        candidate = mutual / "out.json"
        readiness = mutual / "readiness.json"
        (mutual / "out.json.lock").symlink_to("readiness.json.lock")
        (mutual / "readiness.json.lock").symlink_to("out.json.lock")
        with self.assertRaises(core.InvalidInput):
            cli._check_resolved_output(str(candidate), str(readiness))

        lock_candidate = self._subdir("candidate_lock")
        out = lock_candidate / "out.json"
        (lock_candidate / "out.json.lock").symlink_to("out.json.lock")
        with self.assertRaises(core.InvalidInput):
            cli._check_resolved_output(str(out), str(lock_candidate / "input.json"))

        wal_source = self._subdir("source_wal")
        state = wal_source / "state.sqlite3"
        (wal_source / "state.sqlite3-wal").symlink_to("state.sqlite3-wal")
        with self.assertRaises(core.InvalidInput):
            cli._check_resolved_output(str(wal_source / "out.json"), str(state))

    def test_recommend_direct_api_rejects_circular_state_family_before_writes(self):
        for name, suffix in (("state", ""), ("wal", "-wal"), ("shm", "-shm"),
                             ("journal", "-journal"), ("lock", ".lock")):
            directory = self._subdir(name)
            state = directory / "state.sqlite3"
            if suffix == "":
                state.symlink_to("state.sqlite3")
            else:
                (directory / ("state.sqlite3" + suffix)).symlink_to("state.sqlite3" + suffix)
            out = directory / "resolved.json"
            with self.subTest(suffix=suffix):
                with self.assertRaises(core.InvalidInput):
                    cli.recommend(self.task, self.catalog, self.response, state,
                                  now=1000, resolved_output=out)
                self.assertFalse(out.exists())
                with self.assertRaises(core.InvalidInput):
                    cli.recommend(self.task, self.catalog, self.response, state, now=1000)

        parent = self._subdir("parent")
        loop_dir = parent / "loop"
        loop_dir.symlink_to("loop")
        state = loop_dir / "assignments.sqlite3"
        out = parent / "resolved.json"
        with self.assertRaises(core.InvalidInput):
            cli.recommend(self.task, self.catalog, self.response, state,
                          now=1000, resolved_output=out)
        self.assertFalse(out.exists())

    def test_recommend_cli_rejects_state_loops_and_key_conflict_before_pricing(self):
        directory = self._subdir("cli")
        task_path = self._write_json(directory / "task.json", self.task)
        catalog_path = self._write_json(directory / "catalog.json", self.catalog)
        decision_path = self._write_json(directory / "decision.json", self.response)
        state = directory / "state.sqlite3"
        (directory / "state.sqlite3-wal").symlink_to("state.sqlite3-wal")
        out = directory / "resolved.json"
        with patch.object(cli, "_resolve_pricing_overlay") as pricing:
            rc, text = _run_strict_stdout(lambda: cli.main([
                "recommend", "--task", str(task_path), "--catalog", str(catalog_path),
                "--decision-file", str(decision_path), "--state", str(state),
                "--resolved-output", str(out), "--now", "1000"]))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["status"], "error")
        pricing.assert_not_called()
        self.assertFalse(out.exists())

        key_dir = self._subdir("key")
        key_path = key_dir / "gemini-api-key"
        key_path.write_text("secret", encoding="utf-8")
        key_path.chmod(0o600)
        with patch.object(cli, "_resolve_pricing_overlay") as pricing:
            rc, text = _run_strict_stdout(lambda: cli.main([
                "recommend", "--task", str(task_path), "--catalog", str(catalog_path),
                "--decision-file", str(decision_path),
                "--state", str(key_dir / "state.sqlite3"),
                "--key-file", str(key_path),
                "--resolved-output", str(key_path), "--now", "1000"]))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["status"], "error")
        pricing.assert_not_called()
        self.assertEqual(key_path.read_text(encoding="utf-8"), "secret")

        target_dir = self._subdir("resolved_target")
        target = target_dir / "real.sqlite3"
        state = target_dir / "state.sqlite3"
        state.symlink_to(target)
        (target_dir / "real.sqlite3-wal").symlink_to("real.sqlite3-wal")
        resolved = target_dir / "resolved.json"
        with patch.object(cli, "_resolve_pricing_overlay") as pricing:
            rc, text = _run_strict_stdout(lambda: cli.main([
                "recommend", "--task", str(task_path), "--catalog", str(catalog_path),
                "--decision-file", str(decision_path), "--state", str(state),
                "--resolved-output", str(resolved), "--now", "1000"]))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["status"], "error")
        pricing.assert_not_called()
        self.assertFalse(resolved.exists())

    def test_review_queue_rejects_circular_state_parent_and_sidecar(self):
        from model_selector.review_queue import review_queue
        loop_dir = self.root / "loopdir"
        loop_dir.symlink_to("loopdir")
        state = loop_dir / "assignments.sqlite3"
        with self.assertRaises(core.InvalidInput):
            review_queue(state, limit=1)
        rc, text = _run_strict_stdout(
            lambda: cli.main(["review-queue", "--state", str(state)]))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["status"], "error")

        sidecar_dir = self._subdir("queue_sidecar")
        state = sidecar_dir / "assignments.sqlite3"
        (sidecar_dir / "assignments.sqlite3-wal").symlink_to("assignments.sqlite3-wal")
        with self.assertRaises(core.InvalidInput):
            review_queue(state, limit=1)
        rc, text = _run_strict_stdout(
            lambda: cli.main(["review-queue", "--state", str(state)]))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["status"], "error")

    def test_pricing_rejects_circular_cache_parent_and_sidecars_before_fetch(self):
        from model_selector.opengateway.pricing import load_or_refresh_pricing
        loop_dir = self.root / "loopdir"
        loop_dir.symlink_to("loopdir")
        with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing") as fetch:
            with self.assertRaises(ValueError):
                load_or_refresh_pricing(loop_dir / "sub" / "pricing.json",
                                        force_refresh=True)
            fetch.assert_not_called()
            for suffix in ("-wal", "-shm", "-journal", ".lock"):
                directory = self._subdir("sidecar_" + suffix.strip("-."))
                cache = directory / "pricing.json"
                (directory / ("pricing.json" + suffix)).symlink_to("pricing.json" + suffix)
                with self.subTest(suffix=suffix):
                    with self.assertRaises(ValueError):
                        load_or_refresh_pricing(cache, force_refresh=True)
                    fetch.assert_not_called()

        catalog_path = self._write_json(self.root / "catalog.json", self.catalog)
        cli_dir = self._subdir("sync_cli")
        cli_loop = cli_dir / "loop"
        cli_loop.symlink_to("loop")
        with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing") as fetch:
            rc, text = _run_strict_stdout(lambda: cli.main([
                "sync-opengateway-pricing", "--catalog", str(catalog_path),
                "--cache", str(cli_loop / "pricing.json")]))
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(text)["status"], "error")
            fetch.assert_not_called()

        cache = cli_dir / "pricing.json"
        (cli_dir / "pricing.json-wal").symlink_to("pricing.json-wal")
        with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing") as fetch:
            rc, text = _run_strict_stdout(lambda: cli.main([
                "sync-opengateway-pricing", "--catalog", str(catalog_path),
                "--cache", str(cache)]))
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(text)["status"], "error")
            fetch.assert_not_called()
            self.assertFalse(cache.exists())

    def test_pre_pricing_input_validation_is_uniform_across_cli_commands(self):
        catalog_path = self._write_json(self.root / "catalog.json", self.catalog)
        bad_catalog = self._write_json(self.root / "bad-catalog.json", {"profiles": "not-a-list"})
        readiness_path = self._write_json(self.root / "readiness.json", {
            "schema_version": 1, "updated_at": 1000, "profiles": {}, "quota_groups": {}})
        bad_readiness = self._write_json(self.root / "bad-readiness.json", {"schema_version": 999})
        task_path = self._write_json(self.root / "task.json", self.task)
        bad_task = self._write_json(self.root / "bad-task.json", {"task_id": "t"})
        decision_path = self._write_json(self.root / "decision.json", self.response)
        output = self.root / "out.json"

        cases = [
            ["resolve-catalog", "--catalog", str(bad_catalog),
             "--readiness", str(readiness_path), "--output", str(output), "--now", "1000"],
            ["resolve-catalog", "--catalog", str(catalog_path),
             "--readiness", str(bad_readiness), "--output", str(output), "--now", "1000"],
            ["verifier-candidates", "--role", "code-reviewer", "--tier", "2",
             "--catalog", str(bad_catalog), "--readiness", str(readiness_path), "--now", "1000"],
            ["verifier-candidates", "--role", "code-reviewer", "--tier", "2",
             "--catalog", str(catalog_path), "--readiness", str(bad_readiness), "--now", "1000"],
            ["recommend", "--task", str(task_path), "--catalog", str(bad_catalog),
             "--decision-file", str(decision_path), "--state", str(self.root / "s1.sqlite3"),
             "--now", "1000"],
            ["recommend", "--task", str(bad_task), "--catalog", str(catalog_path),
             "--decision-file", str(decision_path), "--state", str(self.root / "s2.sqlite3"),
             "--now", "1000"],
        ]
        for argv in cases:
            with self.subTest(argv=argv[0:3]),                     patch.object(cli, "_resolve_pricing_overlay") as pricing:
                rc, text = _run_strict_stdout(lambda: cli.main(argv))
                self.assertEqual(rc, 1)
                self.assertEqual(json.loads(text)["status"], "error")
                pricing.assert_not_called()
        self.assertFalse(output.exists())


class JsonBoundaryHardeningTests(unittest.TestCase):
    """PR #36: deeply nested/huge JSON numbers fail closed everywhere."""

    def setUp(self):
        self.task, self.catalog, self.response = _examples()
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _deep_json(self, name):
        path = self.root / name
        depth = 12000
        path.write_bytes((b'{"x":' * depth) + b"0" + (b"}" * depth))
        path.chmod(0o600)
        return path

    def test_cli_and_readiness_reject_deep_json_with_structured_errors(self):
        from model_selector.readiness_schema import load_readiness
        deep = self._deep_json("deep.json")
        with self.assertRaises(core.InvalidInput):
            cli.load(deep)
        with self.assertRaises(core.InvalidInput):
            load_readiness(deep)
        rc, text = _run_strict_stdout(
            lambda: cli.main(["math-readiness", "--readiness", str(deep), "--now", "1000"]))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["status"], "error")
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps(self.catalog), encoding="utf-8")
        readiness = self.root / "readiness.json"
        readiness.write_text(json.dumps({
            "schema_version": 1, "updated_at": 1000,
            "profiles": {}, "quota_groups": {}}), encoding="utf-8")
        readiness.chmod(0o600)
        rc, text = _run_strict_stdout(lambda: cli.main([
            "resolve-catalog", "--catalog", str(deep),
            "--readiness", str(readiness), "--now", "1000"]))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["status"], "error")

    def test_pricing_cache_fetch_and_numeric_parse_fail_safe_on_deep_or_huge_json(self):
        import urllib.error
        from model_selector.opengateway.pricing import (
            load_or_refresh_pricing, load_pricing_cache, parse_models_api_payload,
        )
        deep = self._deep_json("deep-pricing.json")
        self.assertIsNone(load_pricing_cache(deep))
        with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing",
                   side_effect=urllib.error.URLError("offline")):
            self.assertIsNone(load_or_refresh_pricing(deep, force_refresh=True))

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size):
                return deep.read_bytes()

        missing = self.root / "missing.json"
        with patch("model_selector.opengateway.pricing.urllib.request.urlopen",
                   return_value=_Response()):
            self.assertIsNone(load_or_refresh_pricing(missing, force_refresh=True))

        payload = {"data": [
            {"id": "huge-prompt", "status": "active",
             "pricing": {"prompt": 10 ** 310, "completion": "0.000001"}},
            {"id": "huge-discount", "status": "active",
             "pricing": {"prompt": "0.000001", "completion": "0.000002",
                         "discount_percent": 10 ** 310}},
        ]}
        parsed = parse_models_api_payload(payload, fetched_at=1)
        self.assertNotIn("huge-prompt", parsed["models"])
        self.assertIn("huge-discount", parsed["models"])
        self.assertNotIn("discount_percent", parsed["models"]["huge-discount"])

    def test_decision_and_revmux_cli_boundaries_return_structured_errors(self):
        from model_selector import decision, revmux, revmux_selector
        deep = self._deep_json("deep.json")

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size):
                return deep.read_bytes()

        class _Opener:
            def open(self, req, timeout=None):
                return _Response()

        with patch("model_selector.decision.urllib.request.build_opener",
                   return_value=_Opener()):
            with self.assertRaises(ValueError):
                decision.send_request({"input": "x", "questions": {}}, "k", timeout=1)

        fixtures = EXAMPLES / "revmux"
        argv = ["revmux", "--review", str(deep),
                "--catalog", str(fixtures / "catalog.fixture.json"),
                "--inventory", str(EXAMPLES.parent / "docs/model-inventory.json"),
                "--decisions-file", str(fixtures / "decisions.fixture.json"),
                "--body-file", str(fixtures / "profile-body.md")]
        with patch.object(sys, "argv", argv):
            rc, text = _run_strict_stdout(revmux.main)
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["reason_codes"], ["invalid_revmux_input"])

        argv = ["--decision-source", "selector", "--review", str(deep),
                "--catalog", str(fixtures / "catalog.fixture.json"),
                "--inventory", str(EXAMPLES.parent / "docs/model-inventory.json"),
                "--readiness", str(self._deep_json("deep-readiness.json")),
                "--body-file", str(fixtures / "profile-body.md")]
        rc, text = _run_strict_stdout(lambda: revmux_selector.main(argv))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["reason_codes"], ["invalid_selector_review_input"])

        from model_selector import inventory
        with patch.object(inventory, "collect", return_value={"executors": {}}), \
                patch.object(sys, "argv", ["inventory.py", "--catalog", str(deep)]):
            rc, text = _run_strict_stdout(inventory.main)
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(text)["status"], "error")


class JsonDepthAndSymlinkDotDotRegressionTests(unittest.TestCase):
    """Depth cap is version-independent (200 < Python 3.12 recursion limit
    but above MAX_JSON_DEPTH) and missing/../ must not bypass symlink checks."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _write(self, name, raw):
        path = self.root / name
        path.write_bytes(raw)
        path.chmod(0o600)
        return path

    def test_depth_200_rejected_by_cli_decision_readiness_and_pricing(self):
        from model_selector import decision
        from model_selector.catalog_schema import check_json_depth
        from model_selector.opengateway.pricing import fetch_opengateway_pricing, load_pricing_cache
        from model_selector.readiness_schema import _parse_json_strict
        deep_obj = self._write("deep200.json", b'{"x":' * 200 + b"0" + b"}" * 200)
        deep_arr = self._write("deeparr.json", b'{"x":' + b"[" * 200 + b"0" + b"]" * 200 + b"}")
        for path in (deep_obj, deep_arr):
            with self.assertRaises(core.InvalidInput):
                cli.load(path)
            with self.assertRaises(core.InvalidInput):
                _parse_json_strict(path.read_bytes())
        # Braces/brackets inside strings do not count toward depth.
        shallow = self._write("shallow.json", b'{"x": "[[[ {{{", "y": [1, {"z": 2}]}')
        self.assertEqual(cli.load(shallow)["y"][1], {"z": 2})
        with self.assertRaises(core.InvalidInput):
            check_json_depth(b'{"x":' * 200 + b"0" + b"}" * 200)
        pricing_cache = self._write(
            "pricing-deep.json",
            b'{"schema_version":1,"models":{"x":' + b"[" * 200 + b"0" + b"]" * 200 + b"}}")
        self.assertIsNone(load_pricing_cache(pricing_cache))

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size):
                return deep_obj.read_bytes()

        class _Opener:
            def open(self, req, timeout=None):
                return _Response()

        with patch("model_selector.decision.urllib.request.build_opener", return_value=_Opener()):
            with self.assertRaises(ValueError):
                decision.send_request({"input": "x"}, "k", timeout=1)
        with patch("model_selector.opengateway.pricing.urllib.request.urlopen", return_value=_Response()):
            with self.assertRaises(ValueError):
                fetch_opengateway_pricing(now=1)

    def test_live_validation_bounded_loader_rejects_depth_200(self):
        import importlib.util
        tool = Path(__file__).resolve().parents[1] / "tools/live_validation_v2.py"
        spec = importlib.util.spec_from_file_location("live_validation_v2_regression", tool)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaises(ValueError):
            module._json_loads_bounded(b'{"x":' + b"[" * 200 + b"0" + b"]" * 200 + b"}")
        self.assertEqual(module._json_loads_bounded(b'{"x": "[[["}'), {"x": "[[["})

    def test_effective_cost_weighted_sum_overflow_is_rejected(self):
        from model_selector.opengateway.pricing import effective_agent_cost
        entry = {"prompt_per_1m": 1e308, "completion_per_1m": 0.0, "cache_read_per_1m": 1e308}
        self.assertIsNone(effective_agent_cost(entry))
        snapshot = {"schema_version": 1, "fetched_at": 1000, "ttl_sec": 900, "models": {"m": entry}}
        self.assertFalse(is_cache_fresh(snapshot, 1000, {"m"}))

    def test_missing_dotdot_symlink_loop_and_link_are_rejected_before_write(self):
        from model_selector.catalog_schema import (
            InvalidInput, paths_conflict, safe_resolve_path, write_bytes_atomic,
        )
        from model_selector.opengateway.pricing import load_or_refresh_pricing
        d = self.root / "d"
        d.mkdir()
        (d / "target.json").write_text("original", encoding="utf-8")
        os.symlink("target.json", d / "link.json")
        os.symlink("loop.json", d / "loop.json")
        with self.assertRaises(InvalidInput):
            safe_resolve_path(d / "missing/../loop.json")
        with self.assertRaises(InvalidInput):
            paths_conflict(d / "missing/../loop.json", [])
        with self.assertRaises(InvalidInput):
            write_bytes_atomic(d / "missing1/../link.json", b"overwritten")
        self.assertFalse((d / "missing1").exists())
        self.assertTrue((d / "link.json").is_symlink())
        self.assertEqual((d / "target.json").read_text(encoding="utf-8"), "original")
        # Pricing must fail before any fetch when the normalized cache is a symlink.
        os.symlink("target.json", d / "plink.json")
        with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing") as fetch:
            with self.assertRaises(InvalidInput):
                load_or_refresh_pricing(d / "missing2/../plink.json", force_refresh=True)
            fetch.assert_not_called()
        self.assertFalse((d / "missing2").exists())
        # Readiness: circular .lock behind missing/../ fails closed before mkdir.
        os.symlink("rd.json.lock", d / "rd.json.lock")
        with self.assertRaises(InvalidInput):
            update_readiness(d / "missing3/../rd.json", event="quota_429",
                             quota_group="g", blocked_until=9999999999)
        self.assertFalse((d / "missing3").exists())

    def test_utf16_utf32_depth_scan_and_decoder_agree(self):
        import codecs
        from model_selector.catalog_schema import InvalidInput, check_json_depth, json_loads_bounded
        deep = {"a": '"', "b": []}
        cur = deep["b"]
        for _ in range(150):
            nxt = []
            cur.append(nxt)
            cur = nxt
        deep_text = json.dumps(deep, separators=(",", ":"))
        deep_variants = [
            ("utf-16-le", deep_text.encode("utf-16-le")),
            ("utf-16-be", deep_text.encode("utf-16-be")),
            ("utf-16-le-bom", codecs.BOM_UTF16_LE + deep_text.encode("utf-16-le")),
            ("utf-16-be-bom", codecs.BOM_UTF16_BE + deep_text.encode("utf-16-be")),
            ("utf-32-le", deep_text.encode("utf-32-le")),
            ("utf-32-be", deep_text.encode("utf-32-be")),
            ("utf-32-le-bom", codecs.BOM_UTF32_LE + deep_text.encode("utf-32-le")),
            ("utf-32-be-bom", codecs.BOM_UTF32_BE + deep_text.encode("utf-32-be")),
        ]
        for label, raw in deep_variants:
            with self.subTest(encoding=label):
                with self.assertRaises(InvalidInput):
                    check_json_depth(raw)
                with self.assertRaises(InvalidInput):
                    json_loads_bounded(raw)
        shallow = {"s": "\u2200" + "\u7b00" * 105, "q": '"{{{'}
        shallow_text = json.dumps(shallow, separators=(",", ":"))
        for label, raw in [
            ("utf-16-le", shallow_text.encode("utf-16-le")),
            ("utf-16-be", shallow_text.encode("utf-16-be")),
            ("utf-32-le", shallow_text.encode("utf-32-le")),
            ("utf-32-be", shallow_text.encode("utf-32-be")),
        ]:
            with self.subTest(shallow=label):
                self.assertEqual(json_loads_bounded(raw), shallow)
        with self.assertRaises(InvalidInput):
            check_json_depth(codecs.BOM_UTF8 + b'{"s": 1}')
        with self.assertRaises(InvalidInput):
            json_loads_bounded(codecs.BOM_UTF8 + b'{"s": 1}')

    def test_decision_and_advisory_reject_deep_utf16_json(self):
        from model_selector import advisory, decision
        deep = {"a": '"', "b": []}
        cur = deep["b"]
        for _ in range(150):
            nxt = []
            cur.append(nxt)
            cur = nxt
        raw_deep = json.dumps(deep, separators=(",", ":")).encode("utf-16-le")

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size):
                return raw_deep

        class _Opener:
            def open(self, req, timeout=None):
                return _Response()

        with patch("model_selector.decision.urllib.request.build_opener",
                   return_value=_Opener()):
            with self.assertRaises(ValueError):
                decision.send_request({"input": "x"}, "k", timeout=1)

        nested = "x"
        for _ in range(150):
            nested = [nested]
        packet = {
            "request": {"input": "x", "questions": {
                "plan_0": {"type": "choice", "instructions": "pick",
                           "criteria": {"a": "A", "b": "B"}}}},
            "fixture": {
                "answers": {"plan_0": {"type": "choice", "choice": "a",
                                       "confidence": 1.0,
                                       "probabilities": {"a": 1.0, "b": 0.0}}},
                "usage": {"quote": '"', "deep": nested},
            },
        }
        raw_packet = json.dumps(packet, separators=(",", ":")).encode("utf-16-le")
        with patch("sys.stdin") as stdin, patch("sys.stdout", new_callable=io.StringIO) as out:
            stdin.buffer.read.return_value = raw_packet
            self.assertEqual(advisory.main(["--fixture"]), 1)
            self.assertEqual(json.loads(out.getvalue())["status"], "unavailable")

    def test_missing_dotdot_before_circular_directory_fails_closed_everywhere(self):
        from model_selector.catalog_schema import (
            InvalidInput, paths_conflict, reject_symlink_loops_in_family,
            reject_symlink_path, safe_resolve_path, write_bytes_atomic,
        )
        from model_selector.opengateway.pricing import load_or_refresh_pricing
        from model_selector.review_queue import review_queue
        d = self.root / "trailing_dotdot"
        d.mkdir()
        (d / "loop").symlink_to("loop")
        bad = d / "missing" / ".." / "loop" / ".." / "out.json"
        for check in (safe_resolve_path, reject_symlink_path,
                      reject_symlink_loops_in_family):
            with self.subTest(check=check.__name__):
                with self.assertRaises(InvalidInput):
                    check(bad)
        with self.assertRaises(InvalidInput):
            paths_conflict(bad, [])
        with self.assertRaises(InvalidInput):
            write_bytes_atomic(bad, b"{}")
        self.assertFalse((d / "missing").exists())

        pricing_path = d / "missing_price" / ".." / "loop" / ".." / "pricing.json"
        with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing") as fetch:
            with self.assertRaises(InvalidInput):
                load_or_refresh_pricing(pricing_path, force_refresh=True)
            fetch.assert_not_called()
        self.assertFalse((d / "missing_price").exists())
        self.assertFalse((d / "pricing.json").exists())

        readiness_path = d / "missing_ready" / ".." / "loop" / ".." / "readiness.json"
        with self.assertRaises(InvalidInput):
            update_readiness(readiness_path, event="quota_429", quota_group="g",
                             blocked_until=9999999999)
        self.assertFalse((d / "missing_ready").exists())
        self.assertFalse((d / "readiness.json").exists())

        queue_path = d / "missing_queue" / ".." / "loop" / ".." / "assignments.sqlite3"
        with self.assertRaises(InvalidInput):
            review_queue(queue_path, limit=1)
        self.assertFalse((d / "missing_queue").exists())
        self.assertFalse((d / "assignments.sqlite3").exists())

        task, catalog, response = _examples()
        state = d / "missing_state" / ".." / "loop" / ".." / "state.sqlite3"
        resolved = d / "resolved.json"
        with self.assertRaises(InvalidInput):
            cli.recommend(task, catalog, response, state, now=1000,
                          resolved_output=resolved)
        self.assertFalse((d / "missing_state").exists())
        self.assertFalse(resolved.exists())

    def test_paths_conflict_rejects_missing_dotdot_hardlink_alias(self):
        from model_selector.catalog_schema import InvalidInput, paths_conflict
        d = self.root / "hardlink_alias"
        d.mkdir()
        state = d / "state.sqlite3"
        state.write_text("protected-state", encoding="utf-8")
        os.link(state, d / "alias.sqlite3")
        candidate = d / "missing" / ".." / "alias.sqlite3"
        self.assertTrue(paths_conflict(candidate, [state]))
        task, catalog, response = _examples()
        with self.assertRaises(InvalidInput):
            cli.recommend(task, catalog, response, state, now=1000,
                          resolved_output=candidate)
        self.assertFalse((d / "missing").exists())
        self.assertEqual(state.read_text(encoding="utf-8"), "protected-state")


class HygieneTests(unittest.TestCase):
    def test_core_does_not_import_unused_verifier_steps(self):
        self.assertFalse(hasattr(core, "VERIFIER_STEPS"))

    def test_reviewer_order_has_no_unused_prior_parameter(self):
        import inspect
        self.assertEqual(list(inspect.signature(reviewer_order).parameters),
                         ["candidates", "same_family"])


if __name__ == "__main__":
    unittest.main()
