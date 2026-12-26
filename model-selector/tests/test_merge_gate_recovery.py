"""Regression tests for the PR #36 merge-gate findings (split-36-b)."""
import hashlib
import io
import json
import sqlite3
from contextlib import closing, redirect_stdout
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from model_selector import cli, core
from model_selector.catalog_schema import reviewer_order
from model_selector.core import verifier_candidates
from model_selector.opengateway import is_cache_fresh
from model_selector.readiness import resolve_catalog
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
                    patch.dict("os.environ", {}, clear=False), \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(argv), 1, argv)
            self.assertEqual(json.loads(output.getvalue())["status"], "error")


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


class HygieneTests(unittest.TestCase):
    def test_reviewer_order_has_no_unused_prior_parameter(self):
        import inspect
        self.assertEqual(list(inspect.signature(reviewer_order).parameters),
                         ["candidates", "same_family"])


if __name__ == "__main__":
    unittest.main()
