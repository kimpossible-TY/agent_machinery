"""Regression tests for gate rework findings (path alias, verified flag, snapshot)."""
import io
import json
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
import unittest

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


if __name__ == "__main__":
    unittest.main()
