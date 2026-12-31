from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import shlex
import sys
import tempfile
import time
import unittest
from runner_test_case import IsolatedRunnerTestCase, _isolated_host_tuning
from unittest.mock import patch

from omb_runner import cli, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RunnerConfig
from omb_runner.preflight import review_evidence_lines


class PolicyPreflightTests(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Tests")
        self.git("config", "user.email", "tests@example.com")
        source = self.repo / "code.py"
        source.write_text("value = 1\n", encoding="utf-8")
        self.git("add", "code.py")
        self.git("commit", "-qm", "Initial")
        self.git("checkout", "-qb", "feature")
        source.write_text("value = 2\n", encoding="utf-8")
        self.git("commit", "-qam", "Change code")
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"profiles": [{
            "id": "test-profile", "executor": "codex", "model": "test",
            "effort": "high", "quota_group": "test", "environment": "local",
            "availability": "available", "tools": ["repository", "shell"],
        }]}), encoding="utf-8")
        status = patch.object(state_machine.integrations, "repo_status", side_effect=self.repo_status)
        status.start()
        self.addCleanup(status.stop)
        # Omit readiness resolution so only the test fixture catalog is used.
        selector = patch.object(
            state_machine, "_resolve_selector_paths",
            return_value=(str(self.catalog), None, str(self.root / "selector.db")),
        )
        selector.start()
        self.addCleanup(selector.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=self.repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def repo_status(self, config, repo, **kwargs):
        self.assertEqual(Path(repo).resolve(), self.repo.resolve())
        return 0, {"status": "ok", "result": {
            "head": self.git("rev-parse", "HEAD"),
            "dirty": bool(self.git("status", "--porcelain")),
            "changes": [],
        }}, ""

    def set_policy(self, *, pr_commands=(), slice_policy=None):
        profile = self.state / "repo-profiles" / "repo.json"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(json.dumps({
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "test-profile",
                "stages": {
                    "slice": slice_policy or {},
                    "pr": {"test_commands": list(pr_commands)},
                    "merge": {"test_commands": ["true"]},
                },
            },
        }), encoding="utf-8")

    def review(self, *args, now_fn=time.time):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            status = cli.main([
                "--state-dir", str(self.state), "review",
                "--repo", str(self.repo), "--stage", "pr", *args,
            ], now_fn=now_fn)
        return status, json.loads(stdout.getvalue())

    def test_review_without_policy_checks_matching_invariants_before_finders(self):
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True)
        candidate = self.git("rev-parse", "HEAD")
        (self.repo / "preflight_fixture.py").write_text("value = 1\n")
        for name, path, command, expected_checks, expected_models in (
            ("failure", "code.py", "false", 1, 0),
            ("pass", "code.py", f'{shlex.quote(sys.executable)} -c "import preflight_fixture"', 1, 2),
            ("unmatched", "other.py", "false", 0, 2),
            ("profile-changed", "code.py", "true", 2, 2),
        ):
            with self.subTest(name=name):
                profile_path = profiles / "repo.json"
                rule = {
                    "name": "check-code", "when_paths": [path], "commands": [command],
                    "scope": "gating", "enforcement": "block",
                }
                profile_path.write_text(json.dumps({"invariant_rules": [rule]}))
                response = CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                    stderr_log_path=None, error_detail=None, retry_after_sec=None,
                    structured_output={"role": "finder", "verdict": "pass", "findings": [],
                                       "checked_sha": candidate, "evidence": ["code.py"],
                                       "unverified_items": [], "next_action": None},
                )
                def review_model(request, config):
                    if name == "profile-changed":
                        profile_path.write_text(json.dumps({
                            "invariant_rules": [dict(rule, commands=["false"])],
                        }))
                    return response

                with patch.object(verifiers, "run_cli", side_effect=review_model) as model, patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as check, redirect_stdout(io.StringIO()) as stdout:
                    rc = cli.main(["--state-dir", str(self.state), "review", "--repo", str(self.repo),
                                   "--base", "main", "--run-id", name, "--verify-deep-code"])
                result = json.loads(stdout.getvalue())
                self.assertEqual(rc, int(name in ("failure", "profile-changed")), result)
                self.assertEqual(check.call_count, expected_checks)
                self.assertEqual(model.call_count, expected_models)
                if name == "pass":
                    for call in model.call_args_list:
                        self.assertIn("policy-invariant-1-0.log", call.args[0].prompt)

    def test_writable_verifier_rechecks_ignored_input_without_policy(self):
        self.assert_writable_verifier_rechecks_ignored_input("standard")

    def test_gui_build_rechecks_ignored_input_without_policy(self):
        self.assert_writable_verifier_rechecks_ignored_input("gui-background")

    def assert_writable_verifier_rechecks_ignored_input(self, strategy):
        (self.repo / ".git" / "info" / "exclude").write_text("generated.txt\n")
        (self.repo / "generated.txt").write_text("old input\n")
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True)
        (profiles / "repo.json").write_text(json.dumps({"invariant_rules": [{
            "name": "check-code", "when_paths": ["code.py"], "commands": ["cat generated.txt"],
            "scope": "gating", "enforcement": "block",
        }]}))
        spec = self.root / "writable.json"
        spec.write_text(json.dumps([{
            "role": "code-tester", "read_only": False, "profile": "test-profile", "strategy": strategy,
        }]))
        candidate = self.git("rev-parse", "HEAD")

        def review_model(request, config):
            (self.repo / "generated.txt").write_text("new input\n")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={"role": "code-tester", "verdict": "pass", "findings": [],
                                   "checked_sha": candidate, "evidence": ["code.py"],
                                   "unverified_items": [], "next_action": None},
            )

        def gui_verifier(conn, config, run, ctx, spec, **kwargs):
            result = review_model(None, config)
            ctx["verification_results"][spec["role"]] = result.structured_output
            return [], "done", None

        with patch.object(state_machine, "run_cli", side_effect=review_model) as model, patch.object(
            verifiers, "run_specialized_verifier", side_effect=gui_verifier,
        ) as gui, patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as check, redirect_stdout(io.StringIO()) as stdout:
            rc = cli.main(["--state-dir", str(self.state), "review", "--repo", str(self.repo),
                           "--base", "main", "--verify-spec", str(spec)])
        result = json.loads(stdout.getvalue())
        self.assertEqual(rc, 0, result)
        self.assertEqual(model.call_count, int(strategy == "standard"))
        self.assertEqual(gui.call_count, int(strategy == "gui-background"))
        self.assertEqual(check.call_count, 2)
        evidence, = result["gate_summary"]["checks"]["repo_invariants"]
        self.assertEqual(Path(evidence["log_path"]).read_text().strip(), "new input")

    def test_task_command_without_policy_blocks_before_review(self):
        head = self.git("rev-parse", "HEAD")
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        context = {
            "task_snapshot": {"verification": ["exit 7"], "write_paths": ["code.py"]},
            "verification_roles": ["code-reviewer"],
        }
        with closing(store.connect(config.db_path)) as conn:
            run = store.create_run(conn, run_id="plan-only", plan_id="p", task_id="t",
                                   repo_root=str(self.repo), base_sha=head, context=context,
                                   max_retries=0, now=1)
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                run = store.commit_step(conn, run["run_id"], next_state=state, reason="fixture",
                                        current_sha=head, context=context, now=1)
            with patch.object(state_machine, "run_cli", side_effect=AssertionError("model invoked")):
                run = state_machine._handle_verifying(conn, config, run, lambda: 2)
        self.assertEqual(run["state"], "GATING")
        failure, = run["context"]["verification_preflight"]["failures"]
        self.assertEqual((failure["command"], failure["exit_code"]), ("exit 7", 7))

    def test_preview_policy_does_not_touch_state_dir(self):
        policy = {
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1, "merge_review_profile": "test-profile",
                "stages": {
                    "slice": {}, "pr": {"test_commands": ["true"]},
                    "merge": {"test_commands": ["true"]},
                },
            },
        }
        (self.repo / ".omb-runner.json").write_text(json.dumps(policy))
        fresh = self.root / "fresh-state"
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--state-dir", str(fresh), "review", "--repo",
                           str(self.repo), "--preview-policy"], now_fn=time.time)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertFalse(fresh.exists())
        readonly = self.root / "readonly-state"
        readonly.mkdir(mode=0o500)
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["--state-dir", str(readonly), "review", "--repo",
                               str(self.repo), "--preview-policy"], now_fn=time.time)
            self.assertEqual(rc, 0, out.getvalue())
            self.assertEqual(list(readonly.iterdir()), [])
        finally:
            readonly.chmod(0o700)

    def test_legacy_preflight_fingerprint_is_refreshed_not_blocked(self):
        head = self.git("rev-parse", "HEAD")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        legacy = {
            "base_sha": head, "candidate_sha": head, "dirty": False,
            "fingerprint": "legacy-format-hash", "results": [], "failures": [],
            "invariant_results": [], "warnings": [],
        }
        ctx = {
            "task_snapshot": {"verification": ["true"], "write_paths": []},
            "verification_roles": [], "verification_specs": [],
            "verification_preflight": dict(legacy),
        }
        with closing(store.connect(cfg.db_path)) as conn:
            run = store.create_run(
                conn, run_id="legacy-verify", plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=head, context=ctx,
                max_retries=0, now=1,
            )
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                run = store.commit_step(conn, run["run_id"], next_state=state,
                                        reason="fixture", current_sha=head,
                                        context=ctx, now=1)
            with patch.object(state_machine.integrations, "run_verification_command",
                              wraps=state_machine.integrations.run_verification_command) as command:
                run = state_machine._handle_verifying(conn, cfg, run, lambda: 2)
            self.assertNotEqual(run["state"], "BLOCKED")
            self.assertIn("verification_preflight", run["context"])
            self.assertEqual(
                run["context"]["verification_preflight"].get("snapshot_version"),
                state_machine.integrations.POLICY_SNAPSHOT_VERSION,
            )
            self.assertGreaterEqual(command.call_count, 1)
            # Legacy evidence reaching GATING is ignored and refreshed by rerunning
            # the gate checks instead of failing policy_candidate_changed.
            gate_ctx = {
                "task_snapshot": {"verification": ["true"], "write_paths": []},
                "verification_roles": [], "verification_specs": [],
                "review_only": True,
                "verification_preflight": dict(legacy, candidate_sha=head),
            }
            gate_run = store.create_run(
                conn, run_id="legacy-gate", plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=head, context=gate_ctx,
                max_retries=0, now=1, authorized=True,
            )
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING",
                          "VERIFYING", "GATING"):
                gate_run = store.commit_step(conn, gate_run["run_id"], next_state=state,
                                             reason="fixture", current_sha=head,
                                             context=gate_ctx, now=1)
            gate_run = state_machine._handle_gating(conn, cfg, gate_run, lambda: 2)
            self.assertEqual(gate_run["state"], "DONE", gate_run["context"].get("gate_summary"))
            self.assertTrue(gate_run["context"]["gate_summary"]["passed"])

    def test_legacy_preflight_mismatch_reruns_required_verifiers_on_resume(self):
        head = self.git("rev-parse", "HEAD")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        # Dirty the working tree with the same HEAD to simulate post-preflight edits.
        (self.repo / "code.py").write_text("value = 999\n", encoding="utf-8")
        legacy = {
            "base_sha": head, "candidate_sha": head, "dirty": False,
            "fingerprint": "legacy-format-hash", "results": [], "failures": [],
            "invariant_results": [], "warnings": [],
        }
        stale_pass = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": head, "evidence": ["stale"], "unverified_items": [],
            "next_action": None,
        }
        verifier_spec = {
            "role": "code-reviewer", "strategy": "standard", "read_only": True,
            "resources": [], "profile": "test-profile", "required": True,
        }
        fresh_result = CliResult(
            status="ok", exit_code=0, session_id=None, stdout_log_path=None,
            stderr_log_path=None, error_detail=None, retry_after_sec=None,
            structured_output=dict(stale_pass, evidence=["fresh"]),
        )
        for resume_state in ("VERIFYING", "GATING"):
            with self.subTest(resume_state=resume_state):
                run_id = f"legacy-stale-verifier-{resume_state.lower()}"
                ctx = {
                    "task_snapshot": {
                        "goal": "verify stale evidence refresh",
                        "acceptance": ["fresh review passes"],
                        "verification": ["true"],
                        "write_paths": ["code.py"],
                    },
                    "candidates": [{
                        "id": "test-profile", "executor": "codex", "model": "test",
                        "effort": "high", "quota_group": "test", "environment": "local",
                    }],
                    "verification_roles": ["code-reviewer"],
                    "verification_specs": [verifier_spec],
                    "verification_results": {"code-reviewer": dict(stale_pass)},
                    "work_item_role_checkouts": {"code-reviewer": head},
                    "review_only": True,
                    "verification_preflight": dict(legacy),
                }
                with closing(store.connect(cfg.db_path)) as conn:
                    store.create_run(
                        conn, run_id=run_id, plan_id="p", task_id="t",
                        repo_root=str(self.repo), base_sha=head, context=ctx,
                        max_retries=0, now=1, authorized=True,
                    )
                    states = ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING")
                    if resume_state == "GATING":
                        states = (*states, "GATING")
                    for st in states:
                        store.commit_step(conn, run_id, next_state=st, reason="fixture",
                                          current_sha=head, context=ctx, now=1)
                    with patch.object(state_machine, "run_cli", return_value=fresh_result) as model:
                        summary = state_machine.drive(conn, cfg, run_id, now_fn=lambda: 2)
                self.assertEqual(summary["state"], "DONE", summary)
                self.assertEqual(model.call_count, 1)
                self.assertEqual(summary["verification_results"]["code-reviewer"]["evidence"], ["fresh"])

    def test_preflight_refresh_invalidates_deep_review_finder_substeps(self):
        head = self.git("rev-parse", "HEAD")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        (self.repo / "code.py").write_text("value = 999\n", encoding="utf-8")
        legacy = {
            "base_sha": head, "candidate_sha": head, "dirty": False,
            "fingerprint": "legacy-format-hash", "results": [], "failures": [],
            "invariant_results": [], "warnings": [],
        }
        stale_finder = {
            "verdict": "pass", "findings": [], "checked_sha": head,
            "evidence": ["stale-finder"], "unverified_items": [], "next_action": None,
        }
        stale_result = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": head, "evidence": ["stale-finder"], "unverified_items": [],
            "next_action": None,
        }
        verifier_spec = {
            "role": "code-reviewer", "strategy": "code-review-deep",
            "read_only": True, "resources": [], "profile": "test-profile",
            "required": True, "use_jscpd": False,
        }
        fresh_result = CliResult(
            status="ok", exit_code=0, session_id=None, stdout_log_path=None,
            stderr_log_path=None, error_detail=None, retry_after_sec=None,
            structured_output={
                "role": "code-reviewer", "verdict": "pass", "findings": [],
                "checked_sha": head, "evidence": ["fresh-finder"],
                "unverified_items": [], "next_action": None,
            },
        )
        ctx = {
            "task_snapshot": {
                "goal": "verify stale finder invalidation",
                "acceptance": ["fresh finders run after refresh"],
                "verification": ["true"],
                "write_paths": ["code.py"],
            },
            "candidates": [{
                "id": "test-profile", "executor": "codex", "model": "test",
                "effort": "high", "quota_group": "test", "environment": "local",
            }],
            "verification_roles": ["code-reviewer"],
            "verification_specs": [verifier_spec],
            "verification_results": {"code-reviewer": dict(stale_result)},
            "verifier_substeps": {"code-reviewer": {
                "finders": {"finder1": dict(stale_finder), "finder2": dict(stale_finder)},
            }},
            "review_only": True,
            "verification_preflight": dict(legacy),
        }
        with closing(store.connect(cfg.db_path)) as conn:
            store.create_run(
                conn, run_id="legacy-stale-finders", plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=head, context=ctx,
                max_retries=0, now=1, authorized=True,
            )
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                store.commit_step(conn, "legacy-stale-finders", next_state=st, reason="fixture",
                                  current_sha=head, context=ctx, now=1)
            with patch.object(verifiers, "run_cli", return_value=fresh_result) as model:
                summary = state_machine.drive(conn, cfg, "legacy-stale-finders", now_fn=lambda: 2)
        self.assertEqual(summary["state"], "DONE", summary)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(summary["verification_results"]["code-reviewer"]["evidence"][0], "fresh-finder")

    def test_hidden_assume_unchanged_and_skip_worktree_paths_are_visible(self):
        from omb_runner import spec_successors
        (self.repo / "hidden.py").write_text("v1\n", encoding="utf-8")
        (self.repo / "skipped.py").write_text("v1\n", encoding="utf-8")
        self.git("add", "hidden.py", "skipped.py")
        self.git("commit", "-qm", "track hidden files")
        head = self.git("rev-parse", "HEAD")
        (self.repo / "hidden.py").write_text("v2\n", encoding="utf-8")
        (self.repo / "skipped.py").write_text("v2\n", encoding="utf-8")
        self.git("update-index", "--assume-unchanged", "hidden.py")
        self.git("update-index", "--skip-worktree", "skipped.py")
        policy_paths = state_machine._policy_paths(str(self.repo), head)
        self.assertIn("hidden.py", policy_paths or [])
        self.assertIn("skipped.py", policy_paths or [])
        self.assertTrue({"hidden.py", "skipped.py"} <= set(spec_successors.modified_paths(self.repo, head)))
        self.assertTrue({"hidden.py", "skipped.py"} <= set(
            state_machine._git_modified_or_deleted_paths(str(self.repo), head)))
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True)
        (profiles / "repo.json").write_text(json.dumps({"invariant_rules": [{
            "name": "hidden-check", "when_paths": ["hidden.py"],
            "commands": ["false"], "scope": "gating", "enforcement": "block",
        }]}), encoding="utf-8")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        ctx = {
            "task_snapshot": {
                "goal": "hidden visibility", "acceptance": ["hidden path checked"],
                "verification": [], "write_paths": [],
            },
            "verification_roles": [], "verification_specs": [],
        }
        with closing(store.connect(cfg.db_path)) as conn:
            run = store.create_run(
                conn, run_id="hidden-visibility", plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=head, context=ctx,
                max_retries=0, now=1,
            )
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                run = store.commit_step(
                    conn, "hidden-visibility", next_state=st, reason="fixture",
                    current_sha=head, context=ctx, now=1,
                )
            updated = state_machine._verification_preflight(
                conn, cfg, run, run["context"], lambda: 2,
            )
        self.assertIsNotNone(updated)
        preflight = updated["context"]["verification_preflight"]
        self.assertTrue(any(f.get("gate") == "repo_invariants" for f in preflight["failures"]))
        self.assertEqual(len(preflight["invariant_rules"]), 1)

    def test_merge_checkout_integrity_checks_actual_tree_and_sparse_omission(self):
        (self.repo / "extra.py").write_text("value = 1\n", encoding="utf-8")
        (self.repo / "script.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(self.repo / "script.sh", 0o755)
        self.git("add", "extra.py", "script.sh")
        self.git("commit", "-qm", "add integrity fixtures")
        head = self.git("rev-parse", "HEAD")
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), head))
        # A hidden worktree edit must be rejected even though git status is empty.
        (self.repo / "extra.py").write_text("tampered\n", encoding="utf-8")
        self.git("update-index", "--assume-unchanged", "extra.py")
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), head))
        self.git("update-index", "--no-assume-unchanged", "extra.py")
        self.git("checkout", "--", "extra.py")
        # Actual executable bits must match the commit even if Git's worktree
        # mode tracking is disabled.
        self.git("config", "core.fileMode", "false")
        os.chmod(self.repo / "script.sh", 0o644)
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), head))
        self.git("config", "core.fileMode", "true")
        os.chmod(self.repo / "script.sh", 0o755)
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), head))
        # Sparse omission is rejected; the same tree with the file restored is
        # a complete checkout and remains valid.
        self.git("config", "core.sparseCheckout", "true")
        (self.repo / ".git" / "info" / "sparse-checkout").write_text("/code.py\n", encoding="utf-8")
        self.git("update-index", "--skip-worktree", "extra.py")
        (self.repo / "extra.py").unlink()
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), head))
        (self.repo / "extra.py").write_text("value = 1\n", encoding="utf-8")
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), head))

    def test_merge_checkout_accepts_clean_eol_filtered_checkout(self):
        (self.repo / ".gitattributes").write_text("*.txt text=auto eol=crlf\n", encoding="utf-8")
        (self.repo / "note.txt").write_text("line1\nline2\n", encoding="utf-8")
        self.git("add", ".gitattributes", "note.txt")
        self.git("commit", "-qm", "crlf attributes")
        head = self.git("rev-parse", "HEAD")
        (self.repo / "note.txt").unlink()
        self.git("checkout", "--", "note.txt")
        self.assertEqual((self.repo / "note.txt").read_bytes(), b"line1\r\nline2\r\n")
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), head))

    def test_resuming_gating_validates_required_stage_evidence(self):
        class InterruptedBeforeGate(Exception):
            pass

        def interrupt_gating(*args):
            raise InterruptedBeforeGate()

        for evidence_state, expect_pass in (("legacy-failed", False), ("missing", False), ("partial", False),
                                            ("partial-plan", False), ("legacy-passed", True), ("current", True)):
            with self.subTest(evidence=evidence_state):
                required = "echo required-stage" if expect_pass else "exit 23"
                self.set_policy(pr_commands=[required])
                run_id = f"required-stage-{evidence_state}"
                with patch.dict(state_machine.HANDLERS, {"GATING": interrupt_gating}):
                    with self.assertRaises(InterruptedBeforeGate):
                        self.review("--run-id", run_id, "--test-cmd", "true")

                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    run = store.load_run(conn, run_id)
                    self.assertEqual(run["state"], "GATING")
                    context = run["context"]
                    self.assertEqual(context["task_snapshot"]["verification"], ["true"])
                    evidence = context["verification_preflight"]
                    stage_result, = [check for check in evidence["results"] if check["command"] == required]
                    self.assertEqual(stage_result["exit_code"], 0 if expect_pass else 23)
                    if evidence_state.startswith("legacy"):
                        evidence.pop("snapshot_version")
                        evidence["fingerprint"] = "0" * 64
                    elif evidence_state == "missing":
                        del context["verification_preflight"]
                    elif evidence_state in ("partial", "partial-plan"):
                        evidence["failures"] = []
                        evidence["results"].remove(stage_result)
                        if evidence_state == "partial-plan":
                            context["verification_plan"]["test_commands"] = []
                    conn.execute("UPDATE runs SET context_json=? WHERE run_id=?",
                                 (json.dumps(context), run_id))

                # Open a fresh connection through the resume CLI, as after an interruption.
                with (
                    redirect_stdout(io.StringIO()) as stdout,
                    patch.object(
                        state_machine.integrations, "run_verification_command",
                        wraps=state_machine.integrations.run_verification_command,
                    ) as run_command,
                ):
                    rc = cli.main(["--state-dir", str(self.state), "resume", "--run-id", run_id])
                result = json.loads(stdout.getvalue())
                expected = "DONE" if expect_pass else "BLOCKED"
                self.assertEqual((rc, result["state"]), (int(not expect_pass), expected), result)
                gate = result["gate_summary"]
                self.assertEqual(gate["passed"], expect_pass)
                if expect_pass:
                    self.assertIn(required, [check["command"] for check in gate["checks"]["verification"]])
                    replayed = [call.args[0] for call in run_command.call_args_list]
                    self.assertEqual(replayed, ["true", required] if evidence_state == "legacy-passed" else [])
                elif evidence_state == "legacy-failed":
                    self.assertTrue(any(
                        failure.get("command") == required and failure.get("exit_code") == 23
                        for failure in gate["failures"]
                    ), gate)

    def test_failed_policy_command_blocks_before_required_model_verification(self):
        self.set_policy(pr_commands=["false"])
        verify_spec = self.root / "verify.json"
        verify_spec.write_text(json.dumps([{
            "role": "code-reviewer", "strategy": "code-review-deep",
            "profile": "test-profile", "required": True,
        }]), encoding="utf-8")
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("called model")), patch.object(
            verifiers, "run_cli", side_effect=AssertionError("called verifier model"),
        ), patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as run_command:
            rc, result = self.review("--verify-spec", str(verify_spec))
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        run_command.assert_called_once()
        self.assertEqual(run_command.call_args.args[0], "false")
        self.assertFalse(result["gate_summary"]["passed"])

    def test_passing_policy_command_runs_once_and_persists_evidence(self):
        self.set_policy(pr_commands=["echo matched-pr"])
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("called model")), patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as run_command:
            rc, result = self.review()
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["state"], "DONE")
        run_command.assert_called_once()
        evidence, = result["gate_summary"]["checks"]["verification"]
        self.assertEqual(evidence["command"], "echo matched-pr")
        self.assertEqual(evidence["exit_code"], 0)
        self.assertIn("matched-pr", Path(evidence["log_path"]).read_text(encoding="utf-8"))

    def test_timeout_fallback_reuses_preflight_and_can_report_a_defect(self):
        command = "echo matched-pr"
        self.set_policy(pr_commands=[command])
        catalog_path = Path(__file__).resolve().parents[2] / "model-selector/config/catalog.local.json"
        catalog = json.loads(catalog_path.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        self.catalog.write_text(json.dumps(catalog))
        spec = self.root / "review.json"
        spec.write_text(json.dumps([{
            "role": "code-reviewer", "selection": {"required_tools": ["shell"], "allowed_tiers": [2]},
        }]))
        candidate = self.git("rev-parse", "HEAD")
        prompts = []
        models = []
        timeouts = []
        clock = 1700000000

        def review_model(request, config):
            nonlocal clock
            clock += 7
            timeouts.append(request.timeout_sec)
            prompts.append(request.prompt)
            models.append(request.model)
            common = dict(session_id=None, stdout_log_path=None, stderr_log_path=None, retry_after_sec=None)
            if len(prompts) == 1:
                return CliResult(status="timed_out", exit_code=1, error_detail="timeout",
                                 structured_output=None, **common)
            return CliResult(status="ok", exit_code=0, error_detail=None, structured_output={
                "role": "code-reviewer", "verdict": "fail", "findings": ["incorrect value"],
                "checked_sha": candidate, "evidence": ["code.py:1"], "unverified_items": [],
                "next_action": "fix value",
            }, **common)

        with patch.dict(os.environ, {"OMB_PR_REVIEW_BUDGET_SEC": "20"}), patch.object(
            state_machine, "run_cli", side_effect=review_model,
        ), patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as run_command:
            rc, result = self.review("--verify-spec", str(spec), now_fn=lambda: clock)
        self.assertEqual(timeouts, [20, 13])
        run_command.assert_called_once()
        self.assertEqual(len(set(models)), 2)
        self.assertEqual(prompts[0], prompts[1])
        for expected in (self.git("rev-parse", "main"), candidate, command, '"exit_code": 0',
                         "policy-preflight-1-0.log", "중복 실행하지"):
            self.assertIn(expected, prompts[0])
        self.assertNotEqual(rc, 0, result)
        self.assertIn("incorrect value", json.dumps(result))

        prompts.clear()
        timeouts.clear()
        with patch.dict(os.environ, {"OMB_PR_REVIEW_BUDGET_SEC": "7"}), patch.object(
            state_machine, "run_cli", side_effect=review_model,
        ):
            rc, result = self.review("--verify-spec", str(spec), now_fn=lambda: clock)
        self.assertEqual(timeouts, [7])
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["state"], "BLOCKED")

    def test_review_evidence_requires_matching_revisions_and_success(self):
        check = {"command": "suite", "log_path": "suite.log", "exit_code": 0}
        evidence = {"base_sha": "base", "candidate_sha": "head", "invariant_results": [check]}
        self.assertTrue(review_evidence_lines(evidence, "base", "head"))
        self.assertFalse(review_evidence_lines(evidence, "other", "head"))
        self.assertFalse(review_evidence_lines(evidence, "base", "other"))
        self.assertFalse(review_evidence_lines(dict(evidence, failures=["failed"]), "base", "head"))
        self.assertFalse(review_evidence_lines(
            dict(evidence, invariant_results=[dict(check, timed_out=True)]), "base", "head",
        ))

    def test_selector_quota_exhaustion_never_launches_premium(self):
        self.set_policy(pr_commands=["true"])
        catalog_path = Path(__file__).resolve().parents[2] / "model-selector/config/catalog.local.json"
        catalog = json.loads(catalog_path.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        self.catalog.write_text(json.dumps(catalog))
        spec = self.root / "tester.json"
        spec.write_text(json.dumps([{
            "role": "code-tester", "selection": {"required_tools": ["shell"], "allowed_tiers": [2]},
        }]))
        limited = CliResult(status="quota_429", exit_code=1, session_id=None, stdout_log_path=None,
                            stderr_log_path=None, error_detail="quota", retry_after_sec=300, structured_output=None)
        with patch.object(state_machine, "run_cli", return_value=limited) as model:
            code, result = self.review("--verify-spec", str(spec))
        self.assertEqual(code, 10, result)
        self.assertEqual(result["state"], "PAUSED_QUOTA")
        self.assertEqual([call.args[0].quota_group for call in model.call_args_list],
                         ["meta-api", "opengateway"])

        for profile in catalog["profiles"]:
            if profile["capability_tier"] == 2:
                profile["availability"] = "unavailable"
        self.catalog.write_text(json.dumps(catalog))
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("unexpected premium call")):
            code, result = self.review("--verify-spec", str(spec))
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")

    def test_worker_completion_uses_actual_paths_and_runs_overlapping_commands_once(self):
        command = "echo auth-tests"
        self.set_policy(slice_policy={"rules": [{
            "name": "auth-tests",
            "when_paths": ["src/auth.py"],
            "test_commands": [command],
        }]})
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps({
            "plan_id": "worker-scope",
            "project_root": str(self.repo),
            "goal": "Change a file under src",
            "tasks": [{
                "task_id": "T1",
                "title": "Update implementation",
                "goal": "Add source",
                "acceptance": ["Source tests pass"],
                "write_paths": ["src"],
                "read_paths": [],
                "required_tools": ["repository", "shell"],
                "verification": [command],
            }],
        }), encoding="utf-8")
        candidate = {
            "id": "test-profile", "executor": "codex", "model": "test",
            "effort": "high", "quota_group": "test", "environment": "local",
        }
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")

        def worker(request, config):
            self.assertEqual(request.step_name, "exec")
            source = self.repo / "src" / "auth.py"
            source.parent.mkdir()
            source.write_text("enabled = True\n", encoding="utf-8")
            self.git("add", "src/auth.py")
            self.git("commit", "-qm", "Add auth implementation")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "status": "completed", "changed_files": ["src/auth.py"],
                    "commit_sha": None, "test_summary": "", "remaining_issues": [],
                    "question": None,
                },
            )

        now = 1700000000
        with closing(store.connect(config.db_path)) as conn:
            # Seed the execution phase without invoking the external planner or selector.
            with patch.object(state_machine, "drive"):
                state_machine.start_run(
                    conn, config, run_id="worker-scope", plan_path=str(plan_path),
                    task_id="T1", stage="slice", authorized=True, now_fn=lambda: now,
                )
            context = store.load_run(conn, "worker-scope")["context"]
            self.assertEqual(context["verification_plan"]["matched_rules"], [])
            context["candidates"] = [candidate]
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                store.commit_step(
                    conn, "worker-scope", next_state=state, reason="test_fixture",
                    context=context, now=now,
                )
            with patch.object(state_machine, "run_cli", side_effect=worker), patch.object(
                state_machine.integrations, "check_candidates", return_value=(
                    0, {"candidates": [candidate]}, "",
                ),
            ), patch.object(
                state_machine.integrations, "run_verification_command",
                wraps=state_machine.integrations.run_verification_command,
            ) as run_command:
                result = state_machine.drive(conn, config, "worker-scope", now_fn=lambda: now)
        self.assertEqual(result["state"], "DONE", result)
        self.assertEqual(result["verification_plan"]["matched_rules"], ["auth-tests"])
        self.assertIn("src/auth.py", result["verification_plan"]["changed_paths"])
        run_command.assert_called_once()
        self.assertEqual(run_command.call_args.args[0], command)


class RunnerTestIsolationContractTests(IsolatedRunnerTestCase):
    def test_host_env_is_ignored_by_shared_test_base(self):
        self.assertEqual(os.environ.get("OMB_IGNORE_HOST_ENV"), "1")
        with tempfile.TemporaryDirectory() as directory:
            host_env = Path(directory) / "host.env"
            host_env.write_text("OMB_MAX_CONCURRENT_RUNS=9\n", encoding="utf-8")
            with patch.dict(os.environ, {"OMB_HOST_ENV_FILE": str(host_env)}, clear=False):
                cfg = RunnerConfig.from_env(state_dir=Path(directory) / "state")
                self.assertEqual(cfg.max_concurrent_runs, 1)

    def test_routing_env_from_outside_test_is_removed_and_restored(self):
        routing = {
            "OMB_RUNNER_DB": "/tmp/outside-test.sqlite3",
            "OMB_RUNNER_STATE_DIR": "/tmp/outside-test-state",
            "OMB_EXEC_TARGET": "local",
        }
        # Simulate values injected into the test process from outside: the
        # shared isolation boundary must hide exactly those keys during the
        # test, leave unrelated variables and host tuning intact, and
        # restore the injected values on exit.
        with patch.dict(os.environ, {**routing, "OMB_UNRELATED_TEST_SENTINEL": "keep"}, clear=False):
            with _isolated_host_tuning():
                for key in routing:
                    self.assertNotIn(key, os.environ)
                self.assertEqual(os.environ["OMB_UNRELATED_TEST_SENTINEL"], "keep")
                self.assertEqual(os.environ.get("OMB_IGNORE_HOST_ENV"), "1")
                # A value set explicitly by the test body inside the
                # isolation context remains effective there.
                os.environ["OMB_EXEC_TARGET"] = "vm"
                self.assertEqual(os.environ["OMB_EXEC_TARGET"], "vm")
                # Nested entry hides the body value; failure inside the
                # nested context restores it exactly, and exiting the outer
                # context restores the originally injected values.
                with self.assertRaises(RuntimeError):
                    with _isolated_host_tuning():
                        self.assertNotIn("OMB_EXEC_TARGET", os.environ)
                        # Nested explicit setting is likewise effective.
                        os.environ["OMB_RUNNER_DB"] = "/tmp/body-set.sqlite3"
                        self.assertEqual(os.environ["OMB_RUNNER_DB"], "/tmp/body-set.sqlite3")
                        raise RuntimeError("nested failure")
                self.assertEqual(os.environ["OMB_EXEC_TARGET"], "vm")
                self.assertNotIn("OMB_RUNNER_DB", os.environ)
            for key, value in routing.items():
                self.assertEqual(os.environ.get(key), value)

    def test_host_memory_pressure_probe_is_isolated_by_shared_test_base(self):
        from omb_runner import cli_runner

        self.assertEqual(os.environ.get("OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB"), "1")
        with patch.object(cli_runner.sys, "platform", "linux"), patch.object(
            cli_runner, "_linux_memory_pressure_level", return_value=4,
        ):
            self.assertEqual(cli_runner._host_memory_pressure_level(3072), 1)

    def test_agent_machinery_root_is_isolated_to_checkout(self):
        expected_root = Path(__file__).resolve().parents[2]
        self.assertEqual(Path(os.environ["AGENT_MACHINERY_ROOT"]).resolve(), expected_root)
