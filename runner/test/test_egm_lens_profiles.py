"""Regression coverage for independently pinned EGM reviewers."""

from collections import Counter
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import state_machine, verifiers
from omb_runner.adapters.base import CliResult
from omb_runner.cli_runner import EGM_DEADLINE_FAIL, EGM_DEADLINE_UNVERIFIED
from omb_runner.config import RunnerConfig, _default_egm_plugin_root
from omb_runner.verification_policy import build_plan
from omb_runner.verifiers.egm_docs import EGM_LENS_MAP, _run_egm_docs
from omb_runner.verifiers.specs import VerifierSpecError, normalize_verification_specs


class EgmLensProfilesTest(IsolatedRunnerTestCase):
    def test_role_cannot_alias_deep_step(self):
        with self.assertRaisesRegex(VerifierSpecError, "step_separator"):
            normalize_verification_specs(raw_specs=[{"role": "audit"}, {"role": "audit:finder1"}])

    def setUp(self):
        self.enterContext(patch("omb_runner.verifiers.egm_docs.review_fingerprint", return_value="tree"))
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

    def test_plugin_resolution_keeps_explicit_root_and_existing_version_first(self):
        home = self.config.state_dir.parent / "home"
        base = home / ".codex/plugins/cache/openai-curated-remote/egm"
        with patch.object(Path, "home", return_value=home):
            self.assertEqual(_default_egm_plugin_root(), base / "0.1.1")
            for version in ("0.2.0", "0.1.1"):
                root = base / version
                (root / "agents").mkdir(parents=True)
                (root / "agents/codebase_details.md").touch()
                if version == "0.1.1":
                    self.assertEqual(_default_egm_plugin_root(), base / "0.2.0")
                (root / "resources/document_standards").mkdir(parents=True)
                self.assertEqual(_default_egm_plugin_root(), root)
            with patch.dict(os.environ, {"OMB_EGM_PLUGIN_ROOT": str(self.config.egm_plugin_root)}):
                self.assertEqual(RunnerConfig.from_env().egm_plugin_root, self.config.egm_plugin_root)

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

    def test_blank_markdown_destination_does_not_drop_other_context(self):
        repo = Path(self.run_row["repo_root"])
        target = repo / "guide.md"
        target.write_text("[placeholder](   ) and [notes](background.md)\n")
        self.assertEqual(verifiers._discover_egm_context(repo, [target], [], []),
                         [(repo / "background.md").resolve()])

    def test_required_lens_gap_cannot_disappear_in_synthesis(self):
        def call(*args, **kwargs):
            result = self._result()
            if args[2].endswith(":comprehension"):
                result[2].structured_output.update(
                    verdict="unverified", unverified_items=["missing required interaction"],
                    evidence=["guide.md line 8"], findings=["Action lacks a stated outcome"])
            return result
        with patch.object(verifiers, "_run_fresh_verifier_cli", side_effect=call):
            self.assertEqual(self._run_egm()[1], "done")
        output = self.ctx["verification_results"]["docs-auditor"]
        self.assertEqual(output["verdict"], "unverified")
        self.assertIn("missing required interaction", output["unverified_items"])
        self.assertIn("guide.md line 8", output["evidence"])
        self.assertIn("Action lacks a stated outcome", str(output["findings"]))
        self.assertIn("missing required interaction", Path(output["evidence"][0]).read_text())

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

    def test_semantic_order_is_opt_in_only_for_codebase_details_and_never_changes_verdict(self):
        self.raw_spec.pop("codebase_search")
        hits = [{"requirement": {"document": "guide.md", "line": line}, "terms": ["change_font"],
                 "implementation": [{"path": "reader.py", "matches": [{"line": 10}]}], "tests": []}
                for line in (1, 2)]
        for options, enabled in (({"live_selector": True}, False), ({"live_egm": True}, True),
                                 ({"live_egm": True, "dry_run": True}, False),
                                 ({"live_egm": True, "merge_candidate": {"candidate_sha": "a"*40}}, False)):
            with self.subTest(options=options):
                self.ctx = {"task_snapshot": self.ctx["task_snapshot"], "candidates": self.ctx["candidates"],
                            **options}
                prefetch = {"candidates": hits}
                if enabled:
                    prefetch["semantic"] = {"status": "evaluated", "review_order": [
                        {"candidate_index": 1, "alignment": "contradicted"},
                        {"candidate_index": 0, "alignment": "supported"},
                    ]}
                with (patch("omb_runner.verifiers.egm_docs.write_reference_report",
                            return_value=([], prefetch)) as refs,
                      patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()) as launch):
                    self.assertEqual(self._run_egm()[1], "done")
                self.assertEqual(refs.call_args.kwargs,
                                 {"live_config": self.config, "live_cache": {}} if enabled else {})
                prompts = {call.args[2].split(":")[-1]: call.args[4] for call in launch.call_args_list}
                details = prompts["codebase-details"]
                self.assertEqual(details.index("guide.md:2") < details.index("guide.md:1"), enabled)
                self.assertEqual("[contradicted]" in details, enabled)
                for key in ("comprehension", "synth"):
                    self.assertNotIn("[contradicted]", prompts[key])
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
            with patch("omb_runner.verifiers.egm_docs.review_fingerprint") as fingerprint:
                self.assertEqual(self._run_egm(), ([], "no_candidate", None))
                fingerprint.assert_not_called()
        launch.assert_not_called()

        self.ctx["blocked_quota_groups"] = []
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()):
            records, outcome, _ = self._run_egm()
        self.assertEqual(outcome, "done")
        self.assertEqual([(row.profile_id, row.attempt) for row in records], [("review-cheap", 2), ("synthesis", 1)])

    def test_edited_input_reopens_lenses_when_synthesis_is_cooling(self):
        self.ctx["blocked_quota_groups"] = ["synthesis"]
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()):
            self.assertEqual(len(self._run_egm()[0]), 2)
            self.assertEqual(self._run_egm()[0], [])
            (Path(self.run_row["repo_root"]) / "guide.md").write_text("changed")
            self.assertEqual(len(self._run_egm()[0]), 2)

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

    def test_selector_may_fill_unpinned_lenses(self):
        self.raw_spec.pop("profile")
        self.raw_spec["selection"] = {"required_tools": ["shell"], "allowed_tiers": [2, 3]}
        spec, = normalize_verification_specs(raw_specs=[self.raw_spec])
        self.assertEqual(spec["lens_profiles"]["synth"], "synthesis")
        self.assertEqual(spec["selection"], self.raw_spec["selection"])

    def test_missing_document_precedes_cooldown(self):
        self.ctx["blocked_quota_groups"] = [row["quota_group"] for row in self.ctx["candidates"]]
        (Path(self.run_row["repo_root"]) / "guide.md").unlink()
        self.assertEqual(self._run_egm()[1], "done")
        self.assertEqual(self.ctx["verification_results"]["docs-auditor"]["verdict"], "unverified")

    def test_deleted_context_preserves_lens_attempts(self):
        self.raw_spec.update(lenses=["comprehension"], lens_profiles={})
        def remove_context(*args, **kwargs):
            (Path(self.run_row["repo_root"]) / "background.md").unlink()
            return self._result()
        with patch.object(verifiers, "_run_fresh_verifier_cli", side_effect=remove_context):
            records, outcome, _ = self._run_egm()
        self.assertEqual((len(records), outcome), (1, "done"))
        self.assertEqual(self.ctx["verification_results"]["docs-auditor"]["verdict"], "unverified")

    def test_changed_document_reopens_delegation_before_pinned_synthesis(self):
        self.ctx["catalog_path"] = str(self.config.state_dir / "catalog.json")
        self.raw_spec.pop("profile")
        self.raw_spec.update(lenses=["comprehension"], lens_profiles={"synth": "synthesis"},
                             selection={"allowed_tiers": [2, 3], "required_tools": ["shell"]})
        self.ctx["verifier_selections"] = {"docs-auditor": {"candidates": self.ctx["candidates"]}}
        self.ctx.update(fixed_review_profiles={c["id"]: c for c in self.ctx["candidates"]},
                        fixed_review_catalog=self.ctx["catalog_path"],
                        fixed_lens_eligible={"docs-auditor": ["synthesis"]})
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()):
            self.assertEqual(self._run_egm()[1], "retry")
            response = self.ctx["verifier_selections"].pop("docs-auditor")
            (Path(self.run_row["repo_root"]) / "guide.md").write_text("Revised")
            self.assertEqual(self._run_egm()[1], "retry")
            self.ctx["verifier_selections"]["docs-auditor"] = response
            self.assertEqual(self._run_egm()[1], "retry")
            self.assertEqual(self.attempts["verify:docs-auditor:egm:comprehension"], 2)

    def test_recheck_lenses_after_uncommitted_document_change(self):
        self.ctx["catalog_path"] = str(self.config.state_dir / "catalog.json")
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()):
            self.assertEqual(self._run_egm()[1], "retry")
            (Path(self.run_row["repo_root"]) / "guide.md").write_text("Revised")
            self.assertEqual(self._run_egm()[1], "retry")
            self.assertEqual(self.attempts["verify:docs-auditor:egm:comprehension"], 2)
            standard = self.config.egm_plugin_root / EGM_LENS_MAP["codebase-details"][1]
            standard.write_text("Updated standard")
            self.assertEqual(self._run_egm()[1], "retry")
            self.assertEqual(self.attempts["verify:docs-auditor:egm:codebase-details"], 3)
            self.assertEqual(self._run_egm()[1], "done")

    def test_required_jobs_only_run_on_eligible_opencode_profiles(self):
        self.raw_spec.update(lenses=["codebase-details"], lens_profiles={}, codebase_required_jobs=["Check references"])
        with patch.object(verifiers, "_run_fresh_verifier_cli") as launch:
            self._run_egm()
            launch.assert_not_called()
        self.assertEqual(self.ctx["verification_results"]["docs-auditor"]["verdict"], "unverified")
        primary = self.ctx["candidates"][0]
        alternate = dict(primary, id="alternate", executor="opencode")
        self.ctx["verifier_selections"] = {"docs-auditor": {"candidates": [primary, alternate]}}
        spec = dict(self.raw_spec, selection={}, substep="codebase-details")
        self.assertEqual(state_machine._pick_verifier_candidate(self.ctx, spec), alternate)

    def test_required_opencode_job_waits_for_quota_with_other_executors_available(self):
        self.raw_spec.pop("profile")
        self.raw_spec.update(lenses=["codebase-details"], lens_profiles={}, codebase_required_jobs=["Check"],
                             selection={"allowed_tiers": [2, 3], "required_tools": ["shell"]})
        primary = self.ctx["candidates"][0]
        alternate = dict(primary, id="alternate", executor="opencode", quota_group="limited")
        self.ctx["verifier_selections"] = {"docs-auditor": {"candidates": [primary, alternate]}}
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result("quota_429")) as launch:
            self.assertEqual(self._run_egm()[1], "retry")
            with patch("omb_runner.verifiers.egm_docs.review_fingerprint") as fingerprint:
                self.assertEqual(self._run_egm(), ([], "no_candidate", None))
                fingerprint.assert_not_called()
            launch.assert_called_once()
        self.assertGreater(min(self.ctx["quota_resets"]), 100)
        self.assertNotIn("docs-auditor", self.ctx.get("verification_results", {}))
        self.ctx["blocked_quota_groups"] = []
        with patch.object(verifiers, "_run_fresh_verifier_cli", return_value=self._result()):
            records, outcome, _ = self._run_egm()
            self.assertEqual(outcome, "retry")
            self.assertEqual([r.profile_id for r in records], ["alternate"])
            refreshed = dict(primary, id="recovered")
            self.ctx["verifier_selections"]["docs-auditor"]["candidates"] = [refreshed, alternate]
            records, outcome, _ = self._run_egm()
        self.assertEqual(outcome, "done")
        self.assertEqual([r.profile_id for r in records], ["recovered"])

    def test_codebase_deadline_report_bypasses_retry_and_synthesis(self):
        for verdict, status, detail in (
            ("fail", "ok", EGM_DEADLINE_FAIL),
            ("unverified", "timed_out", EGM_DEADLINE_UNVERIFIED),
            ("unverified", "invalid_output", "egm_required_jobs_unverified"),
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
