"""Pre-pilot controls. Run production review logic with only the model stubbed."""
from contextlib import closing
from itertools import product
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import integrations, store, verifiers
from omb_runner.adapters.base import CliResult
from omb_runner.config import RunnerConfig
from omb_runner.verifiers.merge_findings import enforce_merge_findings

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((Path(__file__).parent / "fixtures/review_contracts/baseline.json").read_text())


class ReviewControls(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.base = self.commit("old.py", "legacy = 1\n")
        self.head = self.commit("app.py", "main = 1\n")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def commit(self, path, body):
        (self.repo / path).write_text(body, encoding="utf-8")
        self.git("add", path)
        self.git("commit", "-qm", path)
        return self.git("rev-parse", "HEAD")

    def report(self, **changes):
        return dict({
            "role": "code-reviewer", "verdict": "pass", "checked_sha": self.head,
            "findings": [], "evidence": ["app.py: checked the new assignment"],
            "unverified_items": [], "next_action": None,
        }, **changes)

    def test_follow_up_cannot_hide_a_current_defect_or_missing_evidence(self):
        old = ("FOLLOW_UP: old.py:1 | duplicated legacy constant | present in the original file"
               " | app has no imports or shared callers | remove the old duplicate")
        confirm = "FOLLOW_UP: finder1.1 | independently checked the new module and its import graph"

        def check(first, confirmations=()):
            synth = self.report(findings=list(confirmations))
            enforce_merge_findings(self.repo, self.base, self.head,
                                   {"finder1": first, "finder2": self.report()}, synth)
            return synth

        self.assertEqual(check(self.report())["verdict"], "pass")
        good = check(self.report(findings=[old]), [confirm])
        self.assertEqual(good["verdict"], "pass", good)
        self.assertEqual(good["follow_ups"]["finder1.1"]["candidate_sha"], self.head)
        for first, confirmations in [
            (self.report(findings=[old]), []),
            (self.report(findings=[old, "SHOULD_FIX: app.py newly broke the public import"]), [confirm]),
            (self.report(findings=[old.replace("old.py", "app.py")]), [confirm]),
            (self.report(checked_sha=self.base), []),
            (self.report(unverified_items=["caller"]), []),
        ]:
            with self.subTest(finder=first):
                self.assertEqual(check(first, confirmations)["verdict"], "fail")

    def test_unanimous_non_merge_skip_is_distinct_from_an_interrupted_review(self):
        config = RunnerConfig(state_dir=self.repo.parent / "state", db_path=self.repo.parent / "db")
        spec = {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": False}
        profile = dict(id="test", model="mock", executor="agy", quota_group="test", effort="high")

        def check(name, *, merge=False, interrupt=False):
            steps = []

            def model(_cfg, _run, step, *_):
                steps.append(step.split(":")[-1])
                if interrupt and step.endswith(":finder2"):
                    result = CliResult("timed_out", 1, None, None, "", "", "timeout", None)
                else:
                    result = CliResult("ok", 0, None, self.report(), "", "", None, None)
                return 1, 2, result

            ctx = {"task_snapshot": {"goal": "review", "acceptance": ["review app.py"],
                                     "write_paths": ["app.py"]}}
            if merge:
                ctx.update(merge_candidate={"base_sha": self.base, "candidate_sha": self.head},
                           verification_plan={"changed_paths": ["app.py"]})
            with closing(store.connect(config.db_path)) as conn:
                run = store.create_run(conn, run_id=name, plan_id="p", task_id="t",
                                       repo_root=str(self.repo), base_sha=self.base,
                                       context=ctx, max_retries=0, now=1)
                run = store.commit_step(conn, name, next_state="PLAN_VALIDATED", reason="test",
                                        current_sha=self.head, context=ctx, now=1)
                with patch.object(verifiers, "_run_fresh_verifier_cli", side_effect=model):
                    verifiers._run_code_review_deep(
                        conn, config, run, ctx, spec, pick_candidate_fn=lambda *_: profile,
                        next_attempt_fn=store.next_attempt_number, now_fn=lambda: 2,
                    )
            self.assertCountEqual(steps, ["finder1", "finder2"] + (["synth"] if merge else []))
            return ctx["verification_results"]["code-reviewer"]

        clean = check("ordinary")
        self.assertTrue(clean["synthesizer_skipped"])
        self.assertEqual(clean["verdict"], "pass")
        self.assertEqual(check("merge", merge=True)["verdict"], "pass")
        interrupted = check("interrupted", interrupt=True)
        self.assertFalse(interrupted.get("synthesizer_skipped"))
        self.assertEqual(interrupted["verdict"], "unverified")
        self.assertTrue(interrupted["unverified_items"])


class PilotInputs(IsolatedRunnerTestCase):
    def test_log_controls(self):
        keys = set(product((False, True), (False, True), (False, True), CASES["report_kinds"]))
        self.assertEqual(len(keys), 64)
        self.assertIn((True, False, True, "passed"), keys)
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db",
                                  omb_common_bin=str(ROOT / "common-tools/bin/omb-common"))
            path = Path(tmp) / "summary"
            for row in CASES["unittest_samples"]:
                with self.subTest(case=row["name"]):
                    path.write_text(row["log"], encoding="utf-8")
                    rc, out, _ = integrations.test_log(config, str(path), row["exit"])
                    self.assertEqual(rc == 0, row["accept"])
                    self.assertEqual(out["result"]["test_status"] == "passed", row["accept"])

    def test_observation_controls_preserve_distinct_causes_and_unmentioned_items(self):
        before, after = [set(row["causes"]) for row in CASES["observations"]]
        self.assertEqual(before & after, {"surface"})
        self.assertEqual(after - before, {"role", "target"})
        sample = CASES["closure_controls"]
        remaining = set(sample["previous"]) - set(sample["verified_closed"])
        self.assertEqual(remaining, set(sample["expected_open"]))
        self.assertEqual(remaining - set(sample["mentioned"]), {"surface"})
