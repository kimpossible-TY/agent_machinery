"""Regression coverage for independently pinned EGM reviewers."""

from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from omb_runner import state_machine, verifiers
from omb_runner.adapters.base import CliResult
from omb_runner.config import RunnerConfig
from omb_runner.verification_policy import build_plan
from omb_runner.verifiers.egm_docs import EGM_LENS_MAP, _run_egm_docs
from omb_runner.verifiers.specs import VerifierSpecError, normalize_verification_specs


class EgmLensProfilesTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "repo"
        repo.mkdir()
        (repo / "guide.md").write_text("Read [background](background.md).\n", encoding="utf-8")
        (repo / "background.md").write_text("Background notes.\n", encoding="utf-8")

        plugin = root / "plugin"
        for lens in ("comprehension", "codebase-details"):
            persona, standard = EGM_LENS_MAP[lens]
            for name in (persona, standard):
                if name:
                    path = plugin / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(name, encoding="utf-8")
        (plugin / "agents" / "synthesizer.md").write_text("Synthesize results.", encoding="utf-8")

        self.config = RunnerConfig(state_dir=root / "state", egm_plugin_root=plugin)
        self.run_row = {"run_id": "egm-test", "repo_root": str(repo), "current_sha": "a" * 40}
        self.ctx = {
            "task_snapshot": {"goal": "Explicit task goal", "read_paths": ["background.md"]},
            "candidates": [
                {"id": profile, "executor": "codex", "model": profile, "quota_group": profile}
                for profile in ("review-default", "review-cheap", "synthesis")
            ],
        }
        self.raw_spec = {
            "role": "docs-auditor",
            "strategy": "egm-docs",
            "target_files": ["guide.md"],
            "profile": "review-default",
            "lens_profiles": {"comprehension": " review-cheap ", "synth": "synthesis"},
        }
        self.attempts = Counter()

    def _run_egm(self):
        def next_attempt(_conn, _run_id, step):
            self.attempts[step] += 1
            return self.attempts[step]

        spec, = normalize_verification_specs(raw_specs=[self.raw_spec])
        return _run_egm_docs(
            None, self.config, self.run_row, self.ctx, spec,
            pick_candidate_fn=state_machine._pick_verifier_candidate,
            next_attempt_fn=next_attempt,
            now_fn=lambda: 100,
        )

    def _result(self, status="ok"):
        output = None
        if status == "ok":
            output = {
                "role": "docs-auditor", "verdict": "pass", "findings": [], "evidence": [],
                "checked_sha": self.run_row["current_sha"], "unverified_items": [], "next_action": None,
            }
        return 100, 101, CliResult(status, 0, None, output, "", "", None, None)

    def test_normalizes_lens_profiles_from_stage_policy(self):
        policy = {
            "version": 1,
            "merge_review_profile": "review-default",
            "stages": {
                "slice": {},
                "pr": {"verifiers": [self.raw_spec]},
                "merge": {"test_commands": ["make test"]},
            },
        }
        result = build_plan(policy, stage="pr", changed_paths=["guide.md"])
        spec, = result["verification_specs"]
        self.assertEqual(spec["lens_profiles"], {"comprehension": "review-cheap", "synth": "synthesis"})

    def test_rejects_unknown_unselected_or_empty_profiles(self):
        for profiles in ({"style": "known"}, {"unknown": "known"}, {"synth": " "}, [], None):
            with self.subTest(profiles=profiles), self.assertRaisesRegex(
                VerifierSpecError, "invalid_egm_lens_profiles",
            ):
                normalize_verification_specs(raw_specs=[{**self.raw_spec, "lens_profiles": profiles}])

    def test_routes_lenses_and_synthesis_without_leaking_context_to_comprehension(self):
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()) as launch:
            records, outcome, _ = self._run_egm()
        self.assertEqual(outcome, "done")
        self.assertEqual(
            {row.step_name.split(":")[-1]: row.profile_id for row in records},
            {"comprehension": "review-cheap", "codebase-details": "review-default", "synth": "synthesis"},
        )
        prompts = {call.args[2].split(":")[-1]: call.args[4] for call in launch.call_args_list}
        self.assertIn("guide.md", prompts["comprehension"])
        self.assertNotIn("background.md", prompts["comprehension"])
        self.assertNotIn("Target Standard", prompts["comprehension"])
        self.assertNotIn("Explicit task goal", prompts["comprehension"])
        self.assertIn("background.md", prompts["codebase-details"])
        self.assertEqual(self.ctx["verification_results"]["docs-auditor"]["verdict"], "pass")

    def test_quota_pause_persists_completed_lenses_and_retries_the_pin(self):
        with patch.object(
            verifiers, "_run_fresh_verifier_cli", side_effect=[self._result("quota_429"), self._result()],
        ):
            records, outcome, _ = self._run_egm()
        self.assertEqual(outcome, "retry")
        self.assertEqual([row.profile_id for row in records], ["review-cheap", "review-default"])
        self.assertEqual(self.ctx["blocked_quota_groups"], ["review-cheap"])
        self.assertEqual(list(self.ctx["verifier_substeps"]["docs-auditor"]["lenses"]), ["codebase-details"])

        with patch.object(verifiers, "_run_fresh_verifier_cli") as launch:
            self.assertEqual(self._run_egm(), ([], "no_candidate", None))
        launch.assert_not_called()

        self.ctx["blocked_quota_groups"] = []
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()):
            records, outcome, _ = self._run_egm()
        self.assertEqual(outcome, "done")
        self.assertEqual([(row.profile_id, row.attempt) for row in records], [("review-cheap", 2), ("synthesis", 1)])

    def test_timed_out_lens_retries_once_and_stays_unverified(self):
        with patch.object(
            verifiers, "_run_fresh_verifier_cli", side_effect=[self._result("timed_out"), self._result()],
        ):
            self.assertEqual(self._run_egm()[1], "retry")
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result("timed_out")) as launch:
            records, outcome, _ = self._run_egm()
        launch.assert_called_once()
        self.assertEqual(outcome, "done")
        self.assertEqual([(row.profile_id, row.attempt) for row in records], [("review-cheap", 2)])
        result = self.ctx["verification_results"]["docs-auditor"]
        self.assertEqual(result["verdict"], "unverified")
        self.assertIn("egm:comprehension:not_run", result["unverified_items"])
