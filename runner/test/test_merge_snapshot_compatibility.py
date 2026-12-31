"""Snapshot format compatibility regressions for legacy v2 preflight evidence."""
from contextlib import closing
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout

from runner_test_case import IsolatedRunnerTestCase

for _host_selector_var in (
    "OMB_DEFAULT_CATALOG",
    "OMB_DEFAULT_READINESS",
    "OMB_DEFAULT_SELECTOR_STATE",
    "OMB_MODEL_SELECTOR_ROOT",
):
    os.environ.pop(_host_selector_var, None)
del _host_selector_var

from omb_runner import cli, integrations, review_cache, state_machine, store


class LegacyPreflightSnapshotCompatibilityTests(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Tests")
        self.git("config", "user.email", "tests@example.com")
        (self.repo / "app.py").write_text("value = 1\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "feature")
        (self.repo / "app.py").write_text("value = 2\n", encoding="utf-8")
        self.git("commit", "-qam", "candidate")
        self.head = self.git("rev-parse", "HEAD")
        (self.repo / ".git" / "info" / "exclude").write_text(".env\n", encoding="utf-8")
        self.env_file = self.repo / ".env"
        self.env_file.write_text("TOKEN=original\n", encoding="utf-8")
        self.state = self.root / "state"
        self.db = self.state / "runner.sqlite3"
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"profiles": [{
            "id": "test-profile", "executor": "codex", "model": "test-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
            "availability": "available", "capability_tier": 2,
            "tools": ["repository", "shell"],
        }]}), encoding="utf-8")
        self.ignored_fp = state_machine.snapshot_ignored_paths(self.repo, [".env"])
        self.fingerprint = state_machine._policy_snapshot(str(self.repo), self.head)
        self.assertIsNotNone(self.ignored_fp)
        self.assertIsNotNone(self.fingerprint)

    def git(self, *args):
        return subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=self.repo,
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def _context(self, preflight, *, review_ignored=None):
        catalog_sha = review_cache.file_sha256(self.catalog)
        ctx = {
            "review_only": True,
            "canonical_repo_root": str(self.repo.resolve()),
            "review_base_sha": self.base,
            "review_head_sha": self.head,
            "review_worktree": None,
            "task_snapshot": {
                "task_id": "TASK", "goal": "Verify candidate", "acceptance": ["ok"],
                "verification": ["true"], "write_paths": [], "read_paths": [],
                "resources": [], "required_tools": ["repository", "shell"],
            },
            "verification_specs": [{
                "role": "code-tester", "strategy": "code-test-isolated",
                "profile": "test-profile", "copy_ignored_paths": [".env"],
                "test_commands": ["true"], "required": True,
                "read_only": False, "resources": [],
            }],
            "verification_roles": ["code-tester"],
            "verification_results": {
                "code-tester": {
                    "role": "code-tester", "verdict": "pass", "findings": [],
                    "checked_sha": self.head, "evidence": ["ok"],
                    "unverified_items": [], "review_base_sha": self.base,
                },
            },
            "catalog_path": str(self.catalog),
            "catalog_sha256": catalog_sha,
            "review_verified_catalog_sha256": catalog_sha,
            "readiness_path": None,
            "selector_state_path": str(self.state / "selector.sqlite3"),
            "decision_file": None,
            "live_selector": False, "live_egm": False,
            "strict_unittest_log": False, "live_gui_authorized": False,
            "acceptance_plan_path": None,
            "acceptance_plan_sha256": None,
            "review_verified_acceptance_plan_sha256": None,
            "review_repo_profile_sha256": None,
            "review_ignored_inputs_sha256": (
                self.ignored_fp if review_ignored is None else review_ignored
            ),
        }
        if preflight is not None:
            ctx["verification_preflight"] = preflight
        ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
        return ctx

    def _legacy_preflight(self, **overrides):
        preflight = {
            "snapshot_version": 2,
            "base_sha": self.base,
            "candidate_sha": self.head,
            "dirty": False,
            "fingerprint": self.fingerprint,
            "results": [{
                "command": "true", "exit_code": 0, "timed_out": False,
                "log_path": str(self.root / "old-preflight.log"),
            }],
            "failures": [], "warnings": [], "invariant_results": [],
        }
        preflight.update(overrides)
        return preflight

    def _seed_verifying(self, run_id, ctx):
        with closing(store.connect(self.db)) as conn:
            store.create_run(
                conn, run_id=run_id, plan_id="plan", task_id="TASK",
                repo_root=str(self.repo), base_sha=self.base,
                context=ctx, authorized=True, max_retries=0, now=1,
            )
            run = None
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"):
                run = store.commit_step(
                    conn, run_id, next_state=state, reason="fixture",
                    context=ctx, current_sha=self.head, now=1,
                )
            return run

    def _seed_gating(self, run_id, ctx):
        with closing(store.connect(self.db)) as conn:
            store.create_run(
                conn, run_id=run_id, plan_id="plan", task_id="TASK",
                repo_root=str(self.repo), base_sha=self.base,
                context=ctx, authorized=True, max_retries=0, now=1,
            )
            run = None
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING", "GATING"):
                run = store.commit_step(
                    conn, run_id, next_state=state, reason="fixture",
                    context=ctx, current_sha=self.head, now=1,
                )
            return run

    def _resume(self, run_id):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = cli.main(
                ["--state-dir", str(self.state), "--db", str(self.db),
                 "resume", "--run-id", run_id],
                now_fn=lambda: 100,
            )
        return code, json.loads(stdout.getvalue())

    def test_old_v2_with_copy_ignored_paths_refreshes_instead_of_false_drift(self):
        ctx = self._context(self._legacy_preflight())
        self._seed_verifying("legacy-v2", ctx)
        original = integrations.run_verification_command
        commands = []

        def counted(command, **kwargs):
            commands.append(command)
            return original(command, **kwargs)

        with patch.object(integrations, "run_verification_command", side_effect=counted), \
                patch.object(state_machine, "run_cli", side_effect=AssertionError("verifier must not run")):
            code, result = self._resume("legacy-v2")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(commands, ["true"])
        with closing(store.connect(self.db)) as conn:
            stored = store.load_run(conn, "legacy-v2")
        preflight = stored["context"].get("verification_preflight")
        self.assertIsInstance(preflight, dict)
        self.assertEqual(preflight.get("ignored_inputs_sha256"), self.ignored_fp)
        self.assertEqual(preflight.get("fingerprint"), self.fingerprint)
        self.assertEqual(preflight.get("failures"), [])

    def test_old_v2_refresh_keeps_existing_checkpoint_and_runs_once(self):
        checked = {
            "head": self.head, "dirty": False,
            "fingerprint": self.fingerprint,
            "ignored_inputs_sha256": self.ignored_fp,
            "acceptance_plan_sha256": None,
            "catalog_sha256": review_cache.file_sha256(self.catalog),
        }
        ctx = self._context(self._legacy_preflight())
        ctx["review_checked_snapshot"] = checked
        self._seed_verifying("legacy-checkpoint", ctx)
        original = integrations.run_verification_command
        commands = []

        def counted(command, **kwargs):
            commands.append(command)
            return original(command, **kwargs)

        with patch.object(integrations, "run_verification_command", side_effect=counted):
            code, result = self._resume("legacy-checkpoint")
        self.assertEqual(code, 0, result)
        self.assertEqual(commands, ["true"])
        with closing(store.connect(self.db)) as conn:
            stored = store.load_run(conn, "legacy-checkpoint")
        self.assertEqual(stored["context"].get("review_checked_snapshot"), checked)
        self.assertEqual(
            stored["context"]["verification_preflight"].get("ignored_inputs_sha256"),
            self.ignored_fp,
        )

    def test_old_v2_changed_ignored_input_is_blocked_without_rerun(self):
        ctx = self._context(self._legacy_preflight())
        self._seed_verifying("legacy-changed", ctx)
        self.env_file.write_text("TOKEN=changed\n", encoding="utf-8")
        with patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as command:
            code, result = self._resume("legacy-changed")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        with closing(store.connect(self.db)) as conn:
            event = store.list_transition_events(conn, "legacy-changed")[-1]
        self.assertEqual(event["reason"], "policy_candidate_changed")
        self.assertEqual(command.call_count, 0)

    def test_old_v2_changed_fingerprint_or_version_is_not_refreshed_as_compatible(self):
        cases = {
            "fingerprint": self._legacy_preflight(fingerprint="0" * 64),
            "version": self._legacy_preflight(snapshot_version=3),
            "corrupt_results": self._legacy_preflight(results="not-a-list"),
            "mismatched_digest": {
                **self._legacy_preflight(), "ignored_inputs_sha256": "1" * 64,
            },
        }
        for name, preflight in cases.items():
            with self.subTest(name=name):
                run_id = f"legacy-bad-{name}"
                self._seed_verifying(run_id, self._context(preflight))
                with patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as command:
                    code, result = self._resume(run_id)
                self.assertEqual(code, 1, result)
                self.assertEqual(result["state"], "BLOCKED")
                with closing(store.connect(self.db)) as conn:
                    event = store.list_transition_events(conn, run_id)[-1]
                self.assertEqual(event["reason"], "policy_candidate_changed")
                self.assertEqual(command.call_count, 0)

    def test_missing_request_ignored_digest_blocks_without_refresh(self):
        mutations = {
            "missing": lambda ctx: ctx.pop("review_ignored_inputs_sha256", None),
            "none": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", None),
            "malformed": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", ["not-a-digest"]),
        }
        for name, mutate in mutations.items():
            for changed in (False, True):
                with self.subTest(name=name, changed=changed):
                    run_id = f"missing-request-{name}-{changed}"
                    ctx = self._context(self._legacy_preflight())
                    mutate(ctx)
                    ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
                    self._seed_verifying(run_id, ctx)
                    if changed:
                        self.env_file.write_text("TOKEN=changed\n", encoding="utf-8")
                    with patch.object(
                        state_machine.integrations, "run_verification_command",
                        wraps=state_machine.integrations.run_verification_command,
                    ) as command:
                        code, result = self._resume(run_id)
                    self.env_file.write_text("TOKEN=original\n", encoding="utf-8")
                    self.assertEqual(code, 1, result)
                    self.assertEqual(result["state"], "BLOCKED")
                    self.assertEqual(command.call_count, 0)
                    with closing(store.connect(self.db)) as conn:
                        event = store.list_transition_events(conn, run_id)[-1]
                        stored = store.load_run(conn, run_id)
                    self.assertEqual(event["reason"], "policy_candidate_changed")
                    self.assertEqual(
                        stored["context"].get("verification_preflight"),
                        self._legacy_preflight(),
                    )

    def test_legacy_v2_refresh_requires_proven_settings_source_and_digest(self):
        cases = (
            ("missing_settings", {}, lambda ctx: ctx.pop("review_settings_id", None)),
            ("malformed_settings", {}, lambda ctx: ctx.__setitem__("review_settings_id", ["bad"])),
            ("mismatched_settings", {}, lambda ctx: ctx.__setitem__("review_settings_id", "0" * 64)),
            ("malformed_snapshot_version", {"snapshot_version": 2.0}, None),
            ("malformed_checked_snapshot", {}, lambda ctx: ctx.__setitem__("review_checked_snapshot", "corrupt")),
            (
                "checked_snapshot_missing_head",
                {},
                lambda ctx: ctx.__setitem__("review_checked_snapshot", {
                    "dirty": False,
                    "fingerprint": self.fingerprint,
                    "ignored_inputs_sha256": self.ignored_fp,
                }),
            ),
        )
        for name, overrides, mutate in cases:
            with self.subTest(name=name):
                run_id = f"legacy-binding-{name}"
                ctx = self._context(self._legacy_preflight(**overrides))
                if mutate is not None:
                    mutate(ctx)
                self._seed_verifying(run_id, ctx)
                with patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as command:
                    code, result = self._resume(run_id)
                self.assertEqual(code, 1, result)
                self.assertEqual(result["state"], "BLOCKED")
                self.assertEqual(command.call_count, 0)
                with closing(store.connect(self.db)) as conn:
                    event = store.list_transition_events(conn, run_id)[-1]
                self.assertEqual(event["reason"], "policy_candidate_changed")

    def test_gating_rejects_preflight_without_request_ignored_provenance(self):
        self.env_file.write_text("TOKEN=changed\n", encoding="utf-8")
        changed_fp = state_machine.snapshot_ignored_paths(self.repo, [".env"])
        self.assertIsNotNone(changed_fp)
        self.assertNotEqual(changed_fp, self.ignored_fp)
        for preflight_name, preflight in {
            "bound_preflight": self._legacy_preflight(ignored_inputs_sha256=changed_fp),
            "legacy_preflight": self._legacy_preflight(),
        }.items():
            for request_name, mutate in {
                "missing": lambda ctx: ctx.pop("review_ignored_inputs_sha256", None),
                "none": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", None),
                "malformed": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", {"bad": "digest"}),
                "different": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", "f" * 64),
                "previous": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", self.ignored_fp),
            }.items():
                with self.subTest(preflight=preflight_name, request=request_name):
                    run_id = f"gate-{preflight_name}-{request_name}"
                    ctx = self._context(preflight)
                    mutate(ctx)
                    ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
                    self._seed_gating(run_id, ctx)
                    with patch.object(
                        state_machine.integrations, "run_verification_command",
                        wraps=state_machine.integrations.run_verification_command,
                    ) as command:
                        code, result = self._resume(run_id)
                    self.assertEqual(code, 1, result)
                    self.assertEqual(result["state"], "BLOCKED")
                    self.assertEqual(command.call_count, 0)
                    self.assertIn(
                        {"gate": "verification", "reason": "policy_candidate_changed"},
                        result["gate_summary"]["failures"],
                    )

    def _assert_preflight_rejected_before_gate(self, run_id, result, preflight):
        # The checkpoint boundary rejects malformed records before a gate
        # summary can be created. Keep the offending bytes for the audit.
        self.assertIsNone(result.get("gate_summary"))
        with closing(store.connect(self.db)) as conn:
            event = store.list_transition_events(conn, run_id)[-1]
            ctx = store.load_run(conn, run_id)["context"]
        self.assertEqual(event["reason"], state_machine.MALFORMED_EVIDENCE_PREFIX)
        self.assertEqual(ctx["verification_preflight"], preflight)
        self.assertTrue(any("verification_preflight" in error for error in ctx["checkpoint_evidence_errors"]))

    def test_malformed_preflight_blocks_at_verifying_and_gating(self):
        malformed = {
            "corrupt": "corrupt",
            "results": {"results": "not-a-list", "failures": []},
            "failures": {"results": [], "failures": "not-a-list"},
            "result_items": {
                **self._legacy_preflight(ignored_inputs_sha256=self.ignored_fp),
                "results": ["not-a-dict"],
            },
            "failure_items": {
                **self._legacy_preflight(ignored_inputs_sha256=self.ignored_fp),
                "failures": ["not-a-dict"],
            },
        }
        for stage in ("verifying", "gating"):
            for name, preflight in malformed.items():
                with self.subTest(stage=stage, name=name):
                    run_id = f"malformed-{stage}-{name}"
                    ctx = self._context(preflight)
                    seed = self._seed_verifying if stage == "verifying" else self._seed_gating
                    seed(run_id, ctx)
                    with patch.object(
                        state_machine.integrations, "run_verification_command",
                        wraps=state_machine.integrations.run_verification_command,
                    ) as command:
                        code, result = self._resume(run_id)
                    self.assertEqual(code, 1, result)
                    self.assertEqual(result["state"], "BLOCKED")
                    self.assertEqual(command.call_count, 0)
                    if stage == "verifying":
                        with closing(store.connect(self.db)) as conn:
                            event = store.list_transition_events(conn, run_id)[-1]
                        self.assertEqual(event["reason"], "policy_candidate_changed")
                    else:
                        self._assert_preflight_rejected_before_gate(run_id, result, preflight)

    def test_gating_rejects_checked_snapshot_without_request_ignored_provenance(self):
        self.env_file.write_text("TOKEN=changed\n", encoding="utf-8")
        changed_fp = state_machine.snapshot_ignored_paths(self.repo, [".env"])
        self.assertIsNotNone(changed_fp)
        mutations = {
            "missing": lambda ctx: ctx.pop("review_ignored_inputs_sha256", None),
            "none": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", None),
            "malformed": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", ["bad"]),
            "different": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", "f" * 64),
            "previous": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", self.ignored_fp),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                run_id = f"gate-checked-{name}"
                ctx = self._context(None)
                ctx["review_checked_snapshot"] = {
                    "head": self.head, "dirty": False,
                    "fingerprint": self.fingerprint,
                    "ignored_inputs_sha256": changed_fp,
                    "acceptance_plan_sha256": None,
                    "catalog_sha256": review_cache.file_sha256(self.catalog),
                }
                mutate(ctx)
                ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
                self._seed_gating(run_id, ctx)
                with patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ):
                    code, result = self._resume(run_id)
                self.assertEqual(code, 1, result)
                self.assertEqual(result["state"], "BLOCKED")
                self.assertIn(
                    {"gate": "verification", "reason": "policy_candidate_changed"},
                    result["gate_summary"]["failures"],
                )

    def test_modern_preflight_requires_matching_request_ignored_digest(self):
        self.env_file.write_text("TOKEN=changed\n", encoding="utf-8")
        changed_fp = state_machine.snapshot_ignored_paths(self.repo, [".env"])
        self.assertIsNotNone(changed_fp)
        preflight = self._legacy_preflight(ignored_inputs_sha256=changed_fp)
        mutations = {
            "missing": lambda ctx: ctx.pop("review_ignored_inputs_sha256", None),
            "none": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", None),
            "malformed": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", ["bad"]),
            "different": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", "f" * 64),
            "previous": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", self.ignored_fp),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                run_id = f"modern-verifying-{name}"
                ctx = self._context(preflight)
                mutate(ctx)
                ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
                self._seed_verifying(run_id, ctx)
                with patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as command:
                    code, result = self._resume(run_id)
                self.assertEqual(code, 1, result)
                self.assertEqual(result["state"], "BLOCKED")
                self.assertEqual(command.call_count, 0)
                with closing(store.connect(self.db)) as conn:
                    event = store.list_transition_events(conn, run_id)[-1]
                self.assertEqual(event["reason"], "policy_candidate_changed")

    def test_corrupt_checked_snapshot_with_modern_preflight_blocks(self):
        preflight = self._legacy_preflight(ignored_inputs_sha256=self.ignored_fp)
        for stage in ("verifying", "gating"):
            with self.subTest(stage=stage):
                run_id = f"corrupt-checked-{stage}"
                ctx = self._context(preflight)
                ctx["review_checked_snapshot"] = "corrupt"
                ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
                seed = self._seed_verifying if stage == "verifying" else self._seed_gating
                seed(run_id, ctx)
                with patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as command:
                    code, result = self._resume(run_id)
                self.assertEqual(code, 1, result)
                self.assertEqual(result["state"], "BLOCKED")
                self.assertEqual(command.call_count, 0)
                if stage == "verifying":
                    with closing(store.connect(self.db)) as conn:
                        event = store.list_transition_events(conn, run_id)[-1]
                    self.assertEqual(event["reason"], "policy_candidate_changed")
                else:
                    self.assertIn(
                        {"gate": "verification", "reason": "policy_candidate_changed"},
                        result["gate_summary"]["failures"],
                    )

    def test_reuse_rejects_malformed_stored_verification_evidence(self):
        for name, mutate in {
            "preflight": lambda ctx: ctx.__setitem__("verification_preflight", "corrupt"),
            "checked_snapshot": lambda ctx: ctx.__setitem__("review_checked_snapshot", "corrupt"),
        }.items():
            with self.subTest(name=name):
                run_id = f"reuse-malformed-{name}"
                args = [
                    "--state-dir", str(self.state), "--db", str(self.db),
                    "review", "--repo", str(self.repo), "--base", self.base,
                    "--run-id", run_id, "--catalog", str(self.catalog),
                ]
                with patch.object(
                    state_machine, "drive",
                    side_effect=lambda conn, config, rid, **kwargs: state_machine.build_summary(conn, rid),
                ):
                    stdout = io.StringIO()
                    with redirect_stdout(stdout):
                        cli.main(args, now_fn=lambda: 100)
                with closing(store.connect(self.db)) as conn:
                    stored = store.load_run(conn, run_id)
                    ctx = stored["context"]
                    mutate(ctx)
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(ctx, ensure_ascii=False), run_id),
                        )
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    code = cli.main(args, now_fn=lambda: 100)
                result = json.loads(stdout.getvalue())
                self.assertEqual(code, 2, result)
                self.assertEqual(
                    result.get("error"), f"review_run_identity_mismatch:{run_id}",
                )

    def test_malformed_falsy_preflight_containers_block_without_commands(self):
        malformed = {"empty_mapping": {}, "empty_list": []}
        for stage in ("verifying", "gating"):
            for name, preflight in malformed.items():
                with self.subTest(stage=stage, name=name):
                    run_id = f"malformed-falsy-{stage}-{name}"
                    ctx = self._context(preflight)
                    seed = self._seed_verifying if stage == "verifying" else self._seed_gating
                    seed(run_id, ctx)
                    with patch.object(
                        state_machine.integrations, "run_verification_command",
                        wraps=state_machine.integrations.run_verification_command,
                    ) as command:
                        code, result = self._resume(run_id)
                    self.assertEqual(code, 1, result)
                    self.assertEqual(result["state"], "BLOCKED")
                    self.assertEqual(command.call_count, 0)
                    if stage == "verifying":
                        with closing(store.connect(self.db)) as conn:
                            event = store.list_transition_events(conn, run_id)[-1]
                        self.assertEqual(event["reason"], "policy_candidate_changed")
                    else:
                        self._assert_preflight_rejected_before_gate(run_id, result, preflight)

    def test_verifying_checked_snapshot_missing_request_provenance_blocks_before_commands(self):
        self.env_file.write_text("TOKEN=changed\n", encoding="utf-8")
        changed_fp = state_machine.snapshot_ignored_paths(self.repo, [".env"])
        self.assertIsNotNone(changed_fp)
        self.assertNotEqual(changed_fp, self.ignored_fp)
        mutations = {
            "missing": lambda ctx: ctx.pop("review_ignored_inputs_sha256", None),
            "none": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", None),
            "malformed": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", ["bad"]),
            "different": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", "f" * 64),
            "previous": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", self.ignored_fp),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                run_id = f"verify-checked-before-commands-{name}"
                ctx = self._context(None)
                ctx["review_checked_snapshot"] = {
                    "head": self.head, "dirty": False,
                    "fingerprint": self.fingerprint,
                    "ignored_inputs_sha256": changed_fp,
                    "acceptance_plan_sha256": None,
                    "catalog_sha256": review_cache.file_sha256(self.catalog),
                }
                mutate(ctx)
                ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
                self._seed_verifying(run_id, ctx)
                with patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as command:
                    code, result = self._resume(run_id)
                self.assertEqual(code, 1, result)
                self.assertEqual(result["state"], "BLOCKED")
                self.assertEqual(command.call_count, 0)
                with closing(store.connect(self.db)) as conn:
                    event = store.list_transition_events(conn, run_id)[-1]
                self.assertEqual(event["reason"], "policy_candidate_changed")

    def test_gating_checked_snapshot_missing_request_provenance_blocks_before_commands(self):
        self.env_file.write_text("TOKEN=changed\n", encoding="utf-8")
        changed_fp = state_machine.snapshot_ignored_paths(self.repo, [".env"])
        self.assertIsNotNone(changed_fp)
        self.assertNotEqual(changed_fp, self.ignored_fp)
        mutations = {
            "missing": lambda ctx: ctx.pop("review_ignored_inputs_sha256", None),
            "none": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", None),
            "malformed": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", ["bad"]),
            "different": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", "f" * 64),
            "previous": lambda ctx: ctx.__setitem__("review_ignored_inputs_sha256", self.ignored_fp),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                run_id = f"gate-checked-before-commands-{name}"
                ctx = self._context(None)
                ctx["review_checked_snapshot"] = {
                    "head": self.head, "dirty": False,
                    "fingerprint": self.fingerprint,
                    "ignored_inputs_sha256": changed_fp,
                    "acceptance_plan_sha256": None,
                    "catalog_sha256": review_cache.file_sha256(self.catalog),
                }
                mutate(ctx)
                ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
                self._seed_gating(run_id, ctx)
                with patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as command:
                    code, result = self._resume(run_id)
                self.assertEqual(code, 1, result)
                self.assertEqual(result["state"], "BLOCKED")
                self.assertEqual(command.call_count, 0)
                self.assertIn(
                    {"gate": "verification", "reason": "policy_candidate_changed"},
                    result["gate_summary"]["failures"],
                )

    def test_reuse_rejects_structurally_malformed_preflight_missing_results_fields(self):
        field_sets = {
            "missing_results": ("results",),
            "missing_failures": ("failures",),
            "missing_both": ("results", "failures"),
        }
        for name, fields in field_sets.items():
            with self.subTest(name=name):
                run_id = f"reuse-missing-{name}"
                args = [
                    "--state-dir", str(self.state), "--db", str(self.db),
                    "review", "--repo", str(self.repo), "--base", self.base,
                    "--run-id", run_id, "--catalog", str(self.catalog),
                ]
                with patch.object(
                    state_machine, "drive",
                    side_effect=lambda conn, config, rid, **kwargs: state_machine.build_summary(conn, rid),
                ):
                    stdout = io.StringIO()
                    with redirect_stdout(stdout):
                        cli.main(args, now_fn=lambda: 100)
                with closing(store.connect(self.db)) as conn:
                    stored = store.load_run(conn, run_id)
                    ctx = stored["context"]
                    preflight = self._legacy_preflight(ignored_inputs_sha256=self.ignored_fp)
                    for field in fields:
                        preflight.pop(field, None)
                    ctx["verification_preflight"] = preflight
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(ctx, ensure_ascii=False), run_id),
                        )
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    code = cli.main(args, now_fn=lambda: 100)
                result = json.loads(stdout.getvalue())
                self.assertEqual(code, 2, result)
                self.assertEqual(
                    result.get("error"), f"review_run_identity_mismatch:{run_id}",
                )

    def test_current_preflight_without_ignored_paths_is_not_refreshed(self):
        preflight = {
            "base_sha": self.base, "candidate_sha": self.head,
            "dirty": False, "fingerprint": self.fingerprint,
            "ignored_inputs_sha256": None,
            "acceptance_plan_sha256": None,
            "catalog_sha256": review_cache.file_sha256(self.catalog),
            "results": [{"command": "true", "exit_code": 0, "timed_out": False}],
            "failures": [], "warnings": [], "invariant_results": [],
        }
        ctx = self._context(preflight)
        ctx["verification_specs"][0].pop("copy_ignored_paths")
        ctx["review_ignored_inputs_sha256"] = None
        ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
        self._seed_verifying("current-empty", ctx)
        with patch.object(
            state_machine.integrations, "run_verification_command",
            side_effect=AssertionError("current evidence must be reused"),
        ):
            code, result = self._resume("current-empty")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")


if __name__ == "__main__":
    unittest.main()
