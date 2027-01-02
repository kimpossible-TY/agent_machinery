"""Regression tests for gate rework findings (path alias, verified flag, snapshot)."""
import io
import json
import sys
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from model_selector import cli, core
from model_selector.catalog_schema import paths_conflict
from model_selector.selection_policy import math_candidates


def _catalog():
    return {
        "version": "t1",
        "require_verified_math_profiles": True,
        "infer_intent": False,
        "profiles": [
            {"id": "verified-one", "executor": "codex", "model": "m1", "effort": "high",
             "environment": "local", "quota_group": "g1", "tools": ["repository", "shell"],
             "capability_tier": 3, "availability": "available", "priority": 1,
             "usage_rank": 1, "latency_rank": 1, "verified_availability": True},
            {"id": "static-one", "executor": "agy", "model": "m2", "effort": "high",
             "environment": "local", "quota_group": "g2", "tools": ["repository", "shell"],
             "capability_tier": 3, "availability": "available", "priority": 1,
             "usage_rank": 1, "latency_rank": 1},
        ],
        "routing_preferences": {"math": ["verified-one", "static-one"]},
    }


class VerifiedMathProfileTests(unittest.TestCase):
    def test_local_math_catalog_requires_an_explicit_ready_profile(self):
        path = Path(__file__).resolve().parents[1] / "config" / "catalog.local.json"
        catalog = json.loads(path.read_text())
        profile = next(p for p in catalog["profiles"] if p["id"] == "codex-sol-62")
        profile["availability"] = "available"
        task = dict(task_id="pinned", goal="Review a proof", routing_intent="math",
                    requested_profile=profile["id"], required_tools=["repository", "shell"])
        snapshot = cli.resolve_catalog(catalog, None, now=1000)
        self.assertNotIn(profile["id"], [p["id"] for p in math_candidates(snapshot, None, set(), set())])
        self.assertFalse(core.eligible(task, snapshot))
        readiness = dict(schema_version=1, updated_at=950, quota_groups={}, profiles={
            profile["id"]: {"availability": "available", "verified_by": "operator", "verified_at": 950}})
        verified = cli.resolve_catalog(catalog, readiness, now=1000)
        self.assertIn(profile["id"], [p["id"] for p in math_candidates(verified, None, set(), set())])
        self.assertEqual([p["id"] for p in core.eligible(task, verified)], [profile["id"]])

    def test_core_eligible_math_excludes_unverified_static_profile(self):
        task = {"task_id": "t", "goal": "math proof", "required_tools": ["repository", "shell"],
                "routing_intent": "math"}
        ids = [p["id"] for p in core.eligible(task, _catalog())]
        self.assertEqual(ids, ["verified-one"])

    def test_math_candidates_excludes_unverified_static_profile(self):
        ids = [c["id"] for c in math_candidates(_catalog(), None, set(), set())]
        self.assertEqual(ids, ["verified-one"])

    def test_flag_off_keeps_both(self):
        catalog = _catalog()
        catalog["require_verified_math_profiles"] = False
        ids = [c["id"] for c in math_candidates(catalog, None, set(), set())]
        self.assertEqual(set(ids), {"verified-one", "static-one"})


class SnapshotPathAliasTests(unittest.TestCase):
    def test_resolve_catalog_canonical_equivalents_before_either_output_exists(self):
        import unicodedata

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "catalog.json"
            catalog.write_text(json.dumps(_catalog()))
            ready = root / "readiness.json"
            ready.write_text(json.dumps({"schema_version": 1, "updated_at": 0,
                                         "profiles": {}, "quota_groups": {}}))
            ready.chmod(0o600)
            for stem in ("café", "시도"):
                with self.subTest(stem=stem):
                    first = root / (stem + ".json")
                    second = root / (unicodedata.normalize("NFD", stem) + ".json")
                    self.assertNotEqual(first, second)
                    self.assertFalse(first.exists() or second.exists())
                    with redirect_stdout(io.StringIO()):
                        rc = cli.main(["resolve-catalog", "--catalog", str(catalog),
                                       "--readiness", str(ready), "--now", "1000",
                                       "--no-opengateway-pricing",
                                       "--planning-output", str(first), "--output", str(second)])
                    if sys.platform == "darwin":
                        self.assertEqual(rc, 1)
                        self.assertFalse(first.exists() or second.exists())
                    else:
                        self.assertEqual(rc, 0)
                        self.assertFalse(first.samefile(second))

    def test_unicode_alias_comparison_keeps_accents_and_checks_volume_case(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, "platform", "darwin"):
            root = Path(tmp)
            self.assertFalse(paths_conflict(root / "café", [root / "cafe"]))
            with patch("model_selector.catalog_schema._volume_case_insensitive",
                       return_value=False):
                self.assertTrue(paths_conflict(root / "café", [root / "cafe\u0301"]))
                self.assertFalse(paths_conflict(root / "CAFÉ", [root / "cafe\u0301"]))
            with patch("model_selector.catalog_schema._volume_case_insensitive",
                       return_value=True):
                self.assertTrue(paths_conflict(root / "CAFÉ", [root / "cafe\u0301"]))

    def test_case_only_alias_conflicts_on_case_insensitive_volume(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Probe: does a case-varied spelling of this dir resolve?
            varied = root.parent / root.name.swapcase()
            if root.name.swapcase() == root.name or not varied.exists():
                self.skipTest("volume is case-sensitive")
            planning = root / "Resolved.json"
            output = root / "resolved.json"
            self.assertTrue(paths_conflict(output, [planning]))

    def test_resolve_catalog_rejects_case_alias_outputs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            varied = root.parent / root.name.swapcase()
            if root.name.swapcase() == root.name or not varied.exists():
                self.skipTest("volume is case-sensitive")
            catalog = deepcopy(_catalog())
            catalog["require_verified_math_profiles"] = False
            cat_path = root / "catalog.json"
            cat_path.write_text(json.dumps(catalog))
            ready = root / "readiness.json"
            ready.write_text(json.dumps({"schema_version": 1, "updated_at": 0,
                                         "profiles": {}, "quota_groups": {}}))
            ready.chmod(0o600)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["resolve-catalog", "--catalog", str(cat_path),
                               "--readiness", str(ready), "--now", "1000",
                               "--planning-output", str(root / "Snapshot.json"),
                               "--output", str(root / "snapshot.json")])
            self.assertEqual(rc, 1)


class MathReadinessSnapshotTests(unittest.TestCase):
    def test_oversized_readiness_event_leaves_prior_snapshot_readable(self):
        from model_selector import readiness_schema as schema
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "readiness.json"
            schema.update_readiness(path, event="auth_error", profile_id="a", now=100, reason="initial")
            previous = path.read_bytes()
            with self.assertRaisesRegex(schema.InvalidInput, "readiness_too_large"):
                schema.update_readiness(path, event="auth_error", profile_id="b", now=101,
                                        reason="안" * (schema.MAX_READINESS_BYTES // 3))
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(schema.load_readiness(path)["updated_at"], 100)
            schema.update_readiness(path, event="auth_error", profile_id="b", now=102, reason="retry")
            self.assertIn("b", schema.load_readiness(path)["profiles"])

    def test_effective_and_recovered_from_one_snapshot(self):
        import tempfile
        from model_selector.readiness import resolve_catalog as _rc  # noqa: F401
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = _catalog()
            catalog["require_verified_math_profiles"] = False
            cat_path = root / "catalog.json"
            cat_path.write_text(json.dumps(catalog))
            ready = root / "readiness.json"
            ready.write_text(json.dumps({
                "schema_version": 1, "updated_at": 1000,
                "profiles": {"verified-one": {"blocked_until": 1200}},
                "quota_groups": {},
            }))
            ready.chmod(0o600)
            effective = root / "effective.json"
            recovered = root / "recovered.json"
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["math-readiness", "--readiness", str(ready), "--now", "1000",
                               "--catalog", str(cat_path), "--output", str(recovered),
                               "--effective-output", str(effective)])
            self.assertEqual(rc, 0)
            timers = json.loads(out.getvalue())
            self.assertEqual(timers["profiles"], {"verified-one": 1200})
            eff = {p["id"]: p["availability"] for p in json.loads(effective.read_text())["profiles"]}
            rec = {p["id"]: p["availability"] for p in json.loads(recovered.read_text())["profiles"]}
            self.assertEqual(eff["verified-one"], "unavailable")
            self.assertEqual(rec["verified-one"], "available")


class DeferredDeadlineTests(unittest.TestCase):
    def test_deferred_fallback_resets_keep_each_candidate_deadline(self):
        def profile(pid, group):
            return {"id": pid, "executor": "codex", "model": f"model-{pid}", "effort": "high",
                    "environment": "local", "quota_group": group,
                    "tools": ["repository", "shell"], "capability_tier": 3,
                    "availability": "available", "priority": 1, "usage_rank": 1,
                    "latency_rank": 1}
        catalog = {
            "version": "t-deferred",
            "profiles": [profile("p1", "g1"), profile("p2", "g2"), profile("p3", "g3")],
            "routing_preferences": {"math": ["p3", "p1", "p2"]},
        }
        task = {"task_id": "task-deferred", "goal": "prove a theorem",
                "acceptance": ["ok"], "required_tools": ["repository", "shell"],
                "routing_intent": "math", "requested_profile": "p3",
                "preference": "quality", "environment": "local"}
        readiness = {"schema_version": 1, "updated_at": 1000,
                     "profiles": {"p1": {"blocked_until": 1200},
                                  "p2": {"blocked_until": 1500}},
                     "quota_groups": {}}
        with tempfile.TemporaryDirectory() as tmp:
            result = cli.recommend(task, catalog, None, Path(tmp) / "state.sqlite3",
                                   readiness=readiness, now=1000)
        self.assertEqual(result["status"], "assigned")
        self.assertEqual(result["selection"]["id"], "p3")
        self.assertEqual({c["id"] for c in result["deferred_fallbacks"]}, {"p1", "p2"})
        self.assertEqual(result["deferred_fallback_resets"], {"p1": 1200, "p2": 1500})
        self.assertEqual(sorted(result["quota_resets"]), [1200, 1500])


class VerifiedReadinessBypassTests(unittest.TestCase):
    def _catalog(self):
        return {
            "version": "t-verified",
            "require_verified_math_profiles": True,
            "profiles": [{
                "id": "p1", "executor": "codex", "model": "m1", "effort": "high",
                "environment": "local", "quota_group": "g1",
                "tools": ["repository", "shell"], "capability_tier": 3,
                "availability": "available", "priority": 1, "usage_rank": 1,
                "latency_rank": 1, "verified_availability": True,
            }],
            "routing_preferences": {"math": ["p1"]},
        }

    def _task(self):
        return {"task_id": "task-verified", "goal": "prove a theorem",
                "acceptance": ["ok"], "required_tools": ["repository", "shell"],
                "routing_intent": "math", "requested_profile": "p1",
                "preference": "quality", "environment": "local"}

    def test_check_candidates_without_readiness_rejects_static_verified_flag(self):
        catalog = self._catalog()
        candidate = {k: catalog["profiles"][0][k] for k in
                     ("id", "executor", "model", "effort", "environment", "quota_group")}
        packet = {"task": self._task(), "assessment": {},
                  "candidates": [candidate]}
        with patch.object(cli, "load", side_effect=[packet, catalog]), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["check-candidates", "--packet", "p",
                                       "--catalog", "c", "--now", "1000"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"], [])

    def test_recommend_without_readiness_rejects_static_verified_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = cli.recommend(self._task(), self._catalog(), None,
                                   Path(tmp) / "state.sqlite3", now=1000)
        self.assertEqual(result["status"], "unavailable")

    def test_saved_math_intent_survives_disabling_inference(self):
        task = self._task()
        task.pop("routing_intent")
        task["goal"] = "Prove convergence"
        catalog = dict(self._catalog(), infer_intent=True)
        readiness = dict(schema_version=1, updated_at=950, quota_groups={}, profiles={
            "p1": dict(availability="available", verified_by="operator", verified_at=950)})
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.sqlite3"
            result = cli.recommend(task, catalog, None, db, now=1000, readiness=readiness)
            self.assertEqual(result["assessment"]["routing_intent"], "math")
            catalog["infer_intent"] = False
            resumed = cli.recommend(task, catalog, None, db, now=1001)
            snapshot = cli.resolve_catalog(catalog, None, now=1001)
            with self.subTest("dispatch"):
                self.assertFalse(cli.current_candidates(task, snapshot, [result["selection"]], result["assessment"]))
            with self.subTest("resume"):
                self.assertEqual(resumed["status"], "needs_review")
            recovered = cli.recommend(task, catalog, None, db, now=1002, readiness=readiness)
            self.assertTrue(recovered["reused"])
            self.assertNotIn("routing_intent", task)


class ProtectedMergeHintTests(unittest.TestCase):
    def test_protected_merge_ignores_routing_intent_and_goal_stdin(self):
        catalog = json.loads((Path(__file__).resolve().parents[1] / "config/catalog.local.json").read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        with tempfile.TemporaryDirectory() as tmp:
            cat_path = Path(tmp) / "catalog.json"
            cat_path.write_text(json.dumps(catalog))

            def run(argv, stdin_text=""):
                with patch.object(sys, "stdin", io.StringIO(stdin_text)), \
                        redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(argv), 0)
                return json.loads(out.getvalue())

            base = ["verifier-candidates", "--role", "code-reviewer", "--tier", "2",
                    "--tier", "3", "--catalog", str(cat_path), "--now", "1000",
                    "--tool", "repository", "--tool", "shell", "--protected-merge"]
            plain = run(base)
            hinted = run([*base, "--routing-intent", "analysis"])
            inferred = run([*base, "--goal-stdin"], "analyze repository structure")
            self.assertEqual([c["id"] for c in hinted["candidates"]],
                             [c["id"] for c in plain["candidates"]])
            self.assertEqual([c["id"] for c in inferred["candidates"]],
                             [c["id"] for c in plain["candidates"]])
            self.assertNotIn("routing_intent", hinted)
            unprotected = run([a for a in base if a != "--protected-merge"]
                              + ["--routing-intent", "analysis"])
            self.assertNotEqual([c["id"] for c in unprotected["candidates"]],
                                [c["id"] for c in plain["candidates"]])


class ReviewerFamilyIdentityTests(unittest.TestCase):
    def test_stale_worker_family_does_not_override_executed_model_family(self):
        catalog = json.loads((Path(__file__).resolve().parents[1] / "config/catalog.local.json").read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        result = core.verifier_candidates(
            catalog, "code-reviewer", ["shell", "repository"], [2, 3],
            strategy="standard", routing_intent="math",
            worker_profile="agy-neon-high", worker_model="gpt-6.2-sol",
            worker_family="neon")
        self.assertIn("codex-sol-62", result["same_worker_family"])
        self.assertNotIn("agy-neon-high", result["same_worker_family"])
        self.assertNotIn(result["candidates"][0]["id"], result["same_worker_family"])


class NumericSnapshotAliasTests(unittest.TestCase):
    def test_numeric_existing_ancestor_still_detects_case_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            numeric = root / "123"
            numeric.mkdir()
            probe = root.parent / root.name.swapcase()
            if root.name.swapcase() == root.name or not probe.exists():
                self.skipTest("volume is case-sensitive")
            self.assertTrue(paths_conflict(numeric / "out.json", [numeric / "Out.json"]))


class JsonPolicySingleOwnerTests(unittest.TestCase):
    def test_live_validation_uses_shared_json_policy(self):
        import importlib.util
        from model_selector import catalog_schema, json_policy
        tool = Path(__file__).resolve().parents[1] / "tools/live_validation_v2.py"
        spec = importlib.util.spec_from_file_location("live_validation_v2_policy_regression", tool)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        self.assertIs(catalog_schema.InvalidInput, json_policy.InvalidInput)
        self.assertEqual(Path(runner._json_policy.__file__).resolve(),
                         Path(json_policy.__file__).resolve())
        deep = b'{"x":' + b"[" * 200 + b"0" + b"]" * 200 + b"}"
        for loader in (json_policy.json_loads_bounded, runner._json_loads_bounded):
            with self.assertRaises(ValueError):
                loader(deep)
        surrogate = "a\udcff"
        self.assertEqual(runner._json_text({"x": surrogate}),
                         json_policy.json_text({"x": surrogate}))
        utf16 = ('{"x":' + "[" * 101 + "0" + "]" * 101 + "}").encode("utf-16")
        for loader in (json_policy.json_loads_bounded, runner._json_loads_bounded):
            with self.assertRaises(ValueError):
                loader(utf16)


class CheckCandidatesRuntimeCooldownTests(unittest.TestCase):
    def test_runtime_cooldown_without_readiness_reports_recovery_deadline(self):
        catalog = {
            "version": "t-runtime",
            "profiles": [{
                "id": "p1", "executor": "codex", "model": "m1", "effort": "high",
                "environment": "local", "quota_group": "g1",
                "tools": ["repository", "shell"], "capability_tier": 3,
                "availability": "available", "priority": 1, "usage_rank": 1,
                "latency_rank": 1,
            }],
        }
        candidate = {"id": "p1", "executor": "codex", "model": "m1", "effort": "high",
                     "environment": "local", "quota_group": "g1"}
        packet = {"task": {"task_id": "t", "goal": "prove a theorem",
                           "acceptance": ["ok"], "required_tools": ["repository", "shell"],
                           "routing_intent": "math", "requested_profile": "p1",
                           "preference": "quality", "environment": "local"},
                  "assessment": {}, "candidates": [candidate],
                  "runtime_cooldowns": {"g1": 1500}, "include_quota_resets": True}
        with patch.object(cli, "load", side_effect=[packet, catalog]), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["check-candidates", "--packet", "p",
                                       "--catalog", "c", "--now", "1000"]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["quota_resets"], [1500])
        self.assertEqual(result["cooldowns"][0]["until"], 1500)


if __name__ == "__main__":
    unittest.main()
