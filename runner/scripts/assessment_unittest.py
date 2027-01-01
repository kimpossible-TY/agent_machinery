"""Behavior required of the assessment CLI. Run the base copy in the isolated candidate container."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


START = "2026-12-01T00:00:00Z"
EARLY = "2026-12-02T00:00:00Z"
FIRST_REVIEW = "2026-12-15T00:00:00Z"
FINDER = "finder-ranking"
VERSION = "mix/ppr-cited-s-0.5@1"
PROJECT = hashlib.sha256(b'["github","kimpossible-ty/agent_machinery"]').hexdigest()
AUC = {"manifest": 0.5, "history": 0.5, "ppr": 0.5}


def report():
    common = dict(pr=28, project_key=PROJECT, version=VERSION, measurement_error=None, status="complete")
    prior = dict(common, id=1, previous_id=None, plan_status="baseline")
    comparison = dict(anchors=2, orders={
        name: dict(residual_anchors=2, residual_auc=value) for name, value in AUC.items()
    })
    current = dict(common, id=2, previous_id=1, plan_status="ranked", comparison=comparison)
    return dict(schema_version=1, projection_failures=0, unlinked_deep_attempts=0, selection_notes={},
                rounds=[prior, current])


def invoke(root, *args):
    entry = root / "bin/experiment-manager"
    command = [sys.executable, "-I", "-B"]
    if args[0] == "status":
        # The real journal uses the passwd home, even when HOME is temporary.
        # Keep the copied registry's status check independent of operator data.
        command.extend(["-c", """
import runpy, sys, tempfile
from pathlib import Path
from unittest.mock import patch
entry = Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(entry.parents[1] / "src"))
with tempfile.TemporaryDirectory() as home:
    directory = Path(home).resolve() / ".omb-experiments"
    with patch("omb_runner.experiments.journal.local_directory", return_value=directory):
        runpy.run_path(str(entry), run_name="__main__")
"""])
    return subprocess.run(
        [*command, str(entry), *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )


class AssessmentContract(unittest.TestCase):
    def assess(self, packet, *, root=Path.cwd(), name=FINDER, due=None, now=EARLY, reject=False):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / "input.json"
            data.write_text(json.dumps(packet), encoding="utf-8")
            args = ["assess", "--id", name, "--report", str(data), "--started-at", START, "--as-of", now]
            if due is not None:
                args.extend(["--decision-due-at", due])
            proc = invoke(root, *args)
        self.assertEqual(proc.returncode, 2 if reject else 0, proc.stderr[:240])
        if reject:
            self.assertFalse(proc.stdout)
            err = json.loads(proc.stderr)
            self.assertTrue(err["error"])
            self.assertIs(err["execution_authorized"], False)
            return
        return json.loads(proc.stdout)

    def test_predecessor_snapshot(self):
        for version in (None, "older", VERSION):
            for error in (None, "snapshot_mismatch", "tokenizer_unavailable"):
                with self.subTest(version=version, error=error):
                    packet = report()
                    prior = packet["rounds"][0]
                    prior.update(version=version, measurement_error=error)
                    if version is None:
                        prior["plan_status"] = None
                    valid = error != "snapshot_mismatch"
                    result = self.assess(packet)
                    obs = result["observation"]
                    self.assertEqual(obs["counts"]["transitions"], int(valid))
                    self.assertIs(obs["target_reached"], valid)
                    self.assertEqual("review_due" in result["reasons"], valid)
                    if not valid:
                        self.assertIn("unverified_predecessor", obs["issues"])
                    self.assess(packet, due=EARLY, reject=not valid)

    def test_decision_after_first_review(self):
        packet = report()
        packet["rounds"].pop()
        for due, reject in (("2026-12-14T23:59:59Z", True), (FIRST_REVIEW, True),
                            ("2026-12-15T00:00:01Z", False), (None, False)):
            with self.subTest(due=due):
                result = self.assess(packet, now=FIRST_REVIEW, due=due, reject=reject)
                if not reject:
                    self.assertEqual(result["priority"], "review_due")

    def test_comparison_attribution(self):
        for kind in ("mixed", "other_project", "repeat_over", "repeat_under", "explained"):
            with self.subTest(kind=kind):
                packet = report()
                if kind != "repeat_over":
                    extra = dict(packet["rounds"][1], id=3, previous_id=2, version="older")
                    if kind == "other_project":
                        extra["project_key"] = "other"
                    if kind in ("repeat_under", "explained"):
                        extra.update(previous_id=1, version=VERSION)
                        del extra["comparison"]
                    packet["rounds"].append(extra)
                if kind in ("repeat_over", "repeat_under", "explained"):
                    packet["selection_notes"] = dict(repeated_heads=int(kind != "repeat_under"))
                valid = kind == "explained"
                result = self.assess(packet)
                obs = result["observation"]
                self.assertEqual(obs["counts"]["transitions"], 1)
                self.assertEqual(obs["counts"]["residual_anchors"], 2)
                self.assertEqual(obs["metrics"]["residual_auc"], AUC)
                self.assertEqual("measurement_gap" in obs["issues"], not valid)
                self.assertIs(obs["target_reached"], valid)
                self.assertEqual(result["priority"], "review_due" if valid else "measurement_blocked")
                self.assess(packet, due=EARLY, reject=not valid)

    def test_optional_registry_version(self):
        for name in (FINDER, "review-control"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                for sub in ("src", "bin", "experiments"):
                    shutil.copytree(sub, root / sub)
                path = root / "experiments/registry.json"
                registry = json.loads(path.read_bytes())
                entry = next(r for r in registry["entries"] if r["project"] == "agent_machinery" and r["id"] == name)
                version = entry.pop("version", None)
                path.write_text(json.dumps(registry), encoding="utf-8")
                status = invoke(root, "status", "--id", name)
                self.assertEqual(status.returncode, 0, status.stderr[:240])
                data = report() if name == FINDER else dict(
                    schema_version=1, project=entry["project"], id=name, revision=entry["revision"],
                    version=version, consecutive_window_complete=True, recovery_drill_passed=False, prs=[],
                )
                self.assess(data, root=root, name=name, reject=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
