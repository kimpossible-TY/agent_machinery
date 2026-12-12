"""Regression coverage for independently pinned EGM reviewers."""

from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from omb_runner import state_machine, verifiers
from omb_runner.adapters.base import CliResult
from omb_runner.cli_runner import EGM_DEADLINE_FAIL, EGM_DEADLINE_UNVERIFIED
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
            "codebase_search": False,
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
        spec_with_jobs = {**self.raw_spec, "codebase_required_jobs": [" Review code references "]}
        policy = {
            "version": 1,
            "merge_review_profile": "review-default",
            "stages": {
                "slice": {},
                "pr": {"verifiers": [spec_with_jobs]},
                "merge": {"test_commands": ["make test"]},
            },
        }
        result = build_plan(policy, stage="pr", changed_paths=["guide.md"])
        spec, = result["verification_specs"]
        self.assertEqual(spec["lens_profiles"], {"comprehension": "review-cheap", "synth": "synthesis"})
        self.assertEqual(spec["codebase_required_jobs"], ["Review code references"])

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

    def test_30min_project_paths_apply_only_to_matching_codebase_lens(self):
        for pattern, expected in (("guide.md", True), ("other.md", False)):
            self.ctx.pop("verifier_substeps", None)
            self.ctx["verification_repo_profile"] = {"egm_30min_review_paths": [pattern]}
            with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()) as launch:
                self.assertEqual(self._run_egm()[1], "done")
            extended = [call.args[2].split(":")[-1] for call in launch.call_args_list
                        if call.kwargs.get("extended_egm_review")]
            self.assertEqual(extended, ["codebase-details"] if expected else [])

    def test_codebase_search_artifact_is_scoped_to_its_lens_and_can_be_disabled(self):
        self.raw_spec.pop("codebase_search")
        self.ctx["candidates"][0]["executor"] = "opencode"
        def write_refs(repo, sha, documents, path):
            self.assertEqual(repo, Path(self.run_row["repo_root"]))
            self.assertEqual(sha, self.run_row["current_sha"])
            self.assertEqual(documents, ["guide.md"])
            path.write_text(json.dumps({"revision": sha}), encoding="utf-8")
            return [("features", "tools/reader/features")], {"candidates": [{
                "requirement": {"document": "guide.md", "line": 3},
                "terms": ["change_font"],
                "implementation": [{"path": "reader.py", "matches": [{"line": 10}]}],
                "tests": [],
            }]}

        with (
            patch("omb_runner.verifiers.egm_docs.write_reference_report", side_effect=write_refs) as refs,
            patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()) as launch,
        ):
            self.assertEqual(self._run_egm()[1], "done")
        refs.assert_called_once()
        prompts = {call.args[2].split(":")[-1]: call.args[4] for call in launch.call_args_list}
        self.assertIn("document_references.json", prompts["codebase-details"])
        self.assertIn("egm-search", prompts["codebase-details"])
        self.assertIn("features/ → tools/reader/features/", prompts["codebase-details"])
        self.assertIn("guide.md:3 (change_font) → implementation: reader.py:10", prompts["codebase-details"])
        self.assertIn("Incorporate completion notifications", prompts["codebase-details"])
        self.assertNotIn("document_references.json", prompts["comprehension"])
        self.assertNotIn("egm-search", prompts["synth"])

        self.ctx.pop("verifier_substeps")
        self.raw_spec["codebase_search"] = False
        with (
            patch("omb_runner.verifiers.egm_docs.write_reference_report") as refs,
            patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()) as launch,
        ):
            self.assertEqual(self._run_egm()[1], "done")
        refs.assert_not_called()
        self.assertTrue(all("egm-search" not in call.args[4] for call in launch.call_args_list))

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
        report = Path(result["evidence"][0]).read_text(encoding="utf-8")
        self.assertIn("| `comprehension` | not run |", report)

    def test_codebase_deadline_report_bypasses_retry_and_synthesis(self):
        for verdict, status, detail in (
            ("fail", "ok", EGM_DEADLINE_FAIL),
            ("unverified", "timed_out", EGM_DEADLINE_UNVERIFIED),
        ):
            with self.subTest(verdict=verdict):
                self.ctx.pop("verifier_substeps", None)
                self.ctx["candidates"][0]["executor"] = "opencode"
                self.raw_spec.update(lenses=["codebase-details"], lens_profiles={})
                self.raw_spec["codebase_required_jobs"] = ["Check documented behavior"] if verdict == "unverified" else []
                payload = {
                    **self._result()[2].structured_output, "verdict": "fail",
                    "findings": ["[Major] `guide.md:1` diverges from code."],
                }
                cli_result = CliResult(status, 143, "session", payload, "stdout", "stderr", detail, None)
                with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=(100, 101, cli_result)) as launch:
                    records, outcome, _ = self._run_egm()
                self.assertEqual(outcome, "done")
                self.assertEqual(len(records), 1)
                launch.assert_called_once()
                self.assertEqual(launch.call_args.kwargs["egm_required_jobs"], tuple(self.raw_spec["codebase_required_jobs"]))
                result = self.ctx["verification_results"]["docs-auditor"]
                self.assertEqual(result["verdict"], verdict)
                self.assertIn(payload["findings"][0], result["findings"][0])
                self.assertEqual("provisional" in result["findings"][0], verdict == "unverified")
