"""Tests for integrated 2-tier GUI verification (`gui-background`, `gui-live`) and pluggable backends (`cua`, `agent-desktop`)."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import cli, config as cfg_mod, gui_backends, repo_profile, state_machine as sm, store


def _write_exec(path: Path, body: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n" + body.lstrip(), encoding="utf-8")
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return str(path)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "app.bin").write_bytes(b"fake-app-binary-v1")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


MODEL_SELECTOR_ROOT = Path(__file__).resolve().parents[2] / "model-selector"


def _seed_readiness(root: Path, profiles: list[str], now: int = 1000) -> Path:
    rpath = root / "readiness.local.json"
    for pid in profiles:
        subprocess.run(
            [
                sys.executable, "-B", "-m", "model_selector.cli",
                "update-readiness", "--readiness", str(rpath),
                "--event", "set-availability", "--profile", pid,
                "--availability", "available", "--verified-by", "operator",
                "--now", str(now),
            ],
            cwd=MODEL_SELECTOR_ROOT,
            env={"PYTHONPATH": str(MODEL_SELECTOR_ROOT / "src"), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True, check=True,
        )
    return rpath


def _make_mock_agent_desktop(root: Path, *, granted: bool = True) -> str:
    state = "granted" if granted else "denied"
    return _write_exec(
        root / "mock-agent-desktop",
        f"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if "permissions" in args:
    print(json.dumps({{"ok": True, "data": {{"accessibility": {{"state": {state!r}}}, "screen_recording": {{"state": {state!r}}}}}}}))
    raise SystemExit(0)
if "screenshot" in args:
    shot_path = None
    value_opts = {{"--app", "--window-id", "--screen", "--session", "--trace", "--agent-id", "--screenshot", "--wait-for", "-w", "--wait-for-gone", "--wait-timeout"}}
    i = args.index("screenshot") + 1
    while i < len(args):
        tok = args[i]
        if tok in ("-o", "--output") and i + 1 < len(args):
            shot_path = Path(args[i + 1])
            break
        if tok in value_opts:
            i += 2
            continue
        if any(tok.startswith(opt + "=") for opt in value_opts):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        shot_path = Path(tok)
        break
    if shot_path is not None:
        shot_path.parent.mkdir(parents=True, exist_ok=True)
        shot_path.write_bytes(b"\\x89PNG\\r\\n\\x1a\\nfakepngdata")
    print(json.dumps({{"ok": True, "command": "screenshot", "data": {{"saved": True}}}}))
    raise SystemExit(0)
print(json.dumps({{"ok": True, "command": args[-1] if args else "noop", "data": {{"argv": args}}}}))
""",
    )


def _make_mock_cua_driver(root: Path, *, ready: bool = True) -> str:
    status_str = "granted" if ready else "unknown"
    reason_str = "" if ready else "Cua Driver isn't installed in Applications (/Applications/CuaDriver.app is missing)."
    return _write_exec(
        root / "mock-cua-driver",
        f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "permissions" and args[1] == "status":
    print(json.dumps({{"status": {status_str!r}, "accessibility": {ready!r}, "screen_recording": {ready!r}, "reason": {reason_str!r}}}))
    raise SystemExit(0)
if args and args[0] == "call":
    for i, tok in enumerate(args):
        if tok == "--screenshot-out-file" and i + 1 < len(args):
            p = Path(args[i + 1])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\\x89PNG\\r\\n\\x1a\\ncuapngdata")
    print(json.dumps({{"ok": True, "tool": args[1] if len(args) > 1 else "unknown"}}))
    raise SystemExit(0)
print(json.dumps({{"ok": True, "args": args}}))
""",
    )


def _make_plan(root: Path, repo: Path, *, profile: str = "agy-neon-high") -> Path:
    plan_path = root / "plan.json"
    plan_path.write_text(
        json.dumps({
            "schema_version": 1,
            "plan_id": "gui-int-plan",
            "project_root": str(repo),
            "goal": "Implement and verify GUI feature",
            "tasks": [{
                "task_id": "t1",
                "title": "GUI feature",
                "goal": "Update app",
                "depends_on": [],
                "acceptance": ["GUI cases pass"],
                "verification": ["true"],
                "write_paths": ["src/app.py"],
                "read_paths": [],
                "resources": [],
                "required_tools": ["repository", "shell"],
                "environment": "local",
                "requested_profile": profile,
                "role": "worker",
            }],
        }),
        encoding="utf-8",
    )
    return plan_path


def _make_design_acceptance_plan(root: Path, cases: list[dict], features: list[dict]) -> Path:
    path = root / "acceptance-design.json"
    path.write_text(
        json.dumps({
            "schema_version": 1,
            "project_id": "gui-proj",
            "plan_id": "acc-plan-1",
            "task_id": "acc-task-1",
            "stage": "design",
            "target_surface": "native",
            "features": features,
            "cases": cases,
        }),
        encoding="utf-8",
    )
    return path


class GuiRetryTests(IsolatedRunnerTestCase):
    def test_modified_checkout_cannot_be_retried(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner.verifiers.common import gui_attempt_status
        for status in ("quota_429", "auth_error", "transient_error"):
            with patch("omb_runner.verifiers._record_quota_or_auth") as feedback:
                args = (None, "run", {}, "gui", {"id": "worker"}, SimpleNamespace(status=status), 1000)
                self.assertEqual(gui_attempt_status(*args, {}, {"changed": "hash"}), (["changed"], False))
                self.assertEqual(feedback.called, status != "transient_error")
                self.assertEqual(gui_attempt_status(*args, {}, {}), ([], True))


class GuiBackendsUnitTest(IsolatedRunnerTestCase):
    def test_bundle_identity_tracks_current_framework_directory_link(self):
        from omb_runner.gui_backends import compute_artifact_id
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "Demo.app"
            versions = bundle / "Kit.framework" / "Versions"
            for name in ("A", "B"):
                folder = versions / name
                folder.mkdir(parents=True)
                (folder / "Kit").write_text(name)
            current = versions / "Current"
            current.symlink_to("A", target_is_directory=True)
            first = compute_artifact_id(bundle)
            current.unlink()
            current.symlink_to("B", target_is_directory=True)
            self.assertNotEqual(first, compute_artifact_id(bundle))

    def test_receipt_requires_successful_action_and_post_action_observation(self):
        for backend, key, observe in (("cua", "tool", "get_window_state"),
                                      ("agent-desktop", "command", "snapshot")):
            with self.subTest(backend=backend):
                def event(command, code):
                    return {"backend": backend, "mode": "background", key: command, "exit_code": code}

                def valid(*events):
                    return gui_backends.trace_supports_receipt(events, backend, [{"mode": "native_interaction"}])

                opaque = ("run_steps", "run_script", "agent_display", "launch_app") if backend == "cua" else ("batch", "launch")
                for command in opaque:
                    batch = dict(event(command, 0), argv=[command, json.dumps({"steps": [{"tool": observe}]})])
                    self.assertFalse(valid(batch, event(observe, 0)), command)
                for flag in gui_backends.GUI_META_FLAGS:
                    def help_event(cmd):
                        args = ["call", cmd, "{}", flag] if backend == "cua" else [cmd, flag]
                        return dict(event(cmd, 0), argv=args)
                    self.assertFalse(valid(help_event("click"), help_event(observe)))
                    self.assertFalse(valid(help_event("click"), event(observe, 0)))
                    self.assertFalse(valid(event("click", 0), help_event(observe)))
                action = event("click", 0)
                seen = event(observe, 0)
                self.assertFalse(valid(event("click", 1), event(observe, 1)))
                self.assertFalse(valid(event("click", 1), seen))
                self.assertFalse(valid(seen, action))
                self.assertFalse(valid(action, seen, event(observe, 1)))
                self.assertTrue(valid(action, event(observe, 1), seen))


    def test_required_merge_live_still_requests_authorization_after_background_pass(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner.verifiers.gui import _run_gui_verify

        with tempfile.TemporaryDirectory() as tmp, patch.object(repo_profile, "load_run_profile", return_value={}):
            run = dict(run_id="review", task_id="t", current_sha="a"*40, repo_root=tmp)
            ctx = dict(task_snapshot={"acceptance": ["open"]}, merge_candidate={"candidate_sha": run["current_sha"]},
                       gui_background_completed=True, gui_deferred_cases=[], gui_passed_cases={"open": {}})
            result = _run_gui_verify(None, SimpleNamespace(state_dir=Path(tmp)), run, ctx,
                                     dict(role="gui-live", strategy="gui-live"),
                                     pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
            self.assertEqual(result, ([], "paused_approval", "awaiting_live_gui_authorization"))
            ctx.update(live_gui_authorized=True, gui_live_foreground_lease_held=False)
            result = _run_gui_verify(None, SimpleNamespace(state_dir=Path(tmp)), run, ctx,
                                     dict(role="gui-live", strategy="gui-live"),
                                     pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
            self.assertEqual(result, ([], "retry", "gui_live_foreground_lease_required"))

    def test_stale_background_failed_flag_does_not_skip_required_live(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner.preflight import verifier_scope_id
        from omb_runner.verifiers.gui import _run_gui_verify

        _, base_ctx = self._deliver_ctx()
        for stale_ctx in (
            dict(base_ctx, gui_background_failed=True),
            dict(base_ctx, gui_background_failed=True, gui_background_scope="old-scope"),
        ):
            with self.subTest(stale_ctx=stale_ctx.get("gui_background_scope")):
                with tempfile.TemporaryDirectory() as tmp, patch.object(
                    repo_profile, "load_run_profile", return_value={},
                ):
                    run = dict(run_id="review-stale-bg", task_id="deliver-pr-38",
                               current_sha="a" * 40, repo_root=tmp)
                    ctx = dict(stale_ctx, verification_results={})
                    result = _run_gui_verify(
                        None, SimpleNamespace(state_dir=Path(tmp)), run, ctx,
                        dict(role="gui-live", strategy="gui-live", required=True),
                        pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
                    )
                    self.assertEqual(result, ([], "paused_approval", "awaiting_live_gui_authorization"))
                    self.assertNotIn("gui-live", ctx["verification_results"])

        # A failure recorded under the current scope still skips live.
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            repo_profile, "load_run_profile", return_value={},
        ):
            run = dict(run_id="review-current-bg", task_id="deliver-pr-38",
                       current_sha="a" * 40, repo_root=tmp)
            ctx = dict(base_ctx, verification_results={}, gui_background_failed=True,
                       gui_background_scope=verifier_scope_id(base_ctx))
            result = _run_gui_verify(
                None, SimpleNamespace(state_dir=Path(tmp)), run, ctx,
                dict(role="gui-live", strategy="gui-live", required=True),
                pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
            )
            self.assertEqual(result, ([], "done", None))
            self.assertEqual(
                ctx["verification_results"]["gui-live"]["findings"],
                ["gui_live_skipped_due_to_gui_background_failure"],
            )

    def test_second_background_role_not_ready_preserves_first_background_pass(self):
        # Regression: dispatching a second (optional) gui-background role must
        # not wipe the first role's completed evidence before it produces any
        # replacement. Otherwise an optional role whose backend is not ready
        # turns an automatic live skip into PAUSED_APPROVAL.
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner.preflight import verifier_scope_id
        from omb_runner.verifiers.gui import _run_gui_verify

        for seeded_owner in (True, False):
            with self.subTest(seeded_owner=seeded_owner), tempfile.TemporaryDirectory() as tmp, patch.object(
                repo_profile, "load_run_profile", return_value={},
            ), patch.object(
                gui_backends, "resolve_gui_backend",
                return_value=(None, SimpleNamespace(reason="no-backend", next_step=None, details={}), None),
            ):
                _, ctx = self._deliver_ctx()
                sha = ctx["merge_candidate"]["candidate_sha"]
                first_results = Path(tmp) / "first-background-results.json"
                passed_row = {
                    "id": "open", "owner": "omb-runner-gui", "mode": "headless_interaction",
                    "revision": sha, "artifact_id": "sha256:" + "1" * 64, "status": "passed",
                    "contract_sha256": "c" * 64,
                }
                first_results.write_text(json.dumps({"revision": sha, "cases": [passed_row]}), encoding="utf-8")
                ctx.update(
                    verification_results={},
                    gui_background_completed=True,
                    gui_background_scope=verifier_scope_id(ctx),
                    gui_background_results_path=str(first_results),
                    gui_passed_cases={"open": passed_row},
                    gui_deferred_cases=[],
                )
                if seeded_owner:
                    ctx["gui_background_role"] = "gui-background"
                run = dict(run_id="review-two-bg", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
                cfg = SimpleNamespace(state_dir=Path(tmp))
                result = _run_gui_verify(
                    None, cfg, run, ctx,
                    dict(role="gui-background-alt", strategy="gui-background", required=False),
                    pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
                )
                self.assertEqual(result, ([], "done", None))
                self.assertEqual(ctx["verification_results"]["gui-background-alt"]["verdict"], "blocked")
                self.assertTrue(ctx["gui_background_completed"])
                self.assertEqual(list(ctx["gui_passed_cases"]), ["open"])
                self.assertEqual(ctx["gui_background_results_path"], str(first_results))

                # The optional live role still auto-skips on the first pass.
                live = _run_gui_verify(
                    None, cfg, run, ctx,
                    dict(role="gui-live", strategy="gui-live", required=False),
                    pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
                )
                self.assertEqual(live, ([], "done", None))
                self.assertEqual(ctx["verification_results"]["gui-live"]["verdict"], "pass")

    def test_owning_background_role_redispatch_clears_its_own_state(self):
        # The owning role re-running (e.g. under a new scope) may invalidate
        # its own prior evidence; only another role's dispatch must preserve it.
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner.preflight import verifier_scope_id
        from omb_runner.verifiers.gui import _run_gui_verify

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            repo_profile, "load_run_profile", return_value={},
        ), patch.object(
            gui_backends, "resolve_gui_backend",
            return_value=(None, SimpleNamespace(reason="no-backend", next_step=None, details={}), None),
        ):
            _, ctx = self._deliver_ctx()
            sha = ctx["merge_candidate"]["candidate_sha"]
            ctx.update(
                verification_results={},
                gui_background_completed=True,
                # Same scope as the current run, so discard_stale_* cannot
                # clear the state first: only the owning-role branch at
                # gui.py (gui_background_owner == role) may clear it here.
                gui_background_scope=verifier_scope_id(ctx),
                gui_background_role="gui-background",
                gui_background_results_path="/tmp/old-results.json",
                gui_passed_cases={"open": {"id": "open", "status": "passed"}},
                gui_deferred_cases=["select"],
            )
            run = dict(run_id="review-own-bg", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            result = _run_gui_verify(
                None, SimpleNamespace(state_dir=Path(tmp)), run, ctx,
                dict(role="gui-background", strategy="gui-background", required=False),
                pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
            )
            self.assertEqual(result, ([], "done", None))
            self.assertFalse(ctx["gui_background_completed"])
            self.assertEqual(ctx["gui_passed_cases"], {})
            self.assertEqual(ctx["gui_deferred_cases"], [])
            self.assertIsNone(ctx["gui_background_results_path"])

    def test_live_without_foreground_lease_retries_instead_of_entering_backend(self):
        # Lease race regression: the dispatcher may skip acquiring
        # os:foreground-focus because the background results file existed
        # at its check, then the file vanishes before _run_gui_verify
        # re-checks. The dispatcher signals lease_held=False; the live
        # verifier must retry for re-dispatch (which acquires the lease)
        # instead of resolving/entering a live backend unleased. The
        # skippable case (file still present) must still auto-skip.
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner.preflight import verifier_scope_id
        from omb_runner.verifiers.gui import _run_gui_verify

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            repo_profile, "load_run_profile", return_value={},
        ), patch.object(
            gui_backends, "resolve_gui_backend",
            side_effect=AssertionError("live backend entered without foreground lease"),
        ):
            _, ctx = self._deliver_ctx()
            sha = ctx["merge_candidate"]["candidate_sha"]
            run = dict(run_id="review-lease-race", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            cfg = SimpleNamespace(state_dir=Path(tmp))
            spec = dict(role="gui-live", strategy="gui-live", required=False)

            # File vanished since the dispatcher's skip check: no lease.
            ctx.update(
                verification_results={},
                live_gui_authorized=True,
                gui_live_foreground_lease_held=False,
                gui_background_completed=True,
                gui_background_scope=verifier_scope_id(ctx),
                gui_background_results_path=str(Path(tmp) / "gone.json"),
                gui_deferred_cases=[],
            )
            result = _run_gui_verify(
                None, cfg, run, ctx, spec,
                pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
            )
            self.assertEqual(result, ([], "retry", "gui_live_foreground_lease_required"))
            self.assertNotIn("gui-live", ctx["verification_results"])

            # Unauthorized still pauses for approval (never reaches backend).
            ctx["live_gui_authorized"] = False
            result = _run_gui_verify(
                None, cfg, run, ctx, spec,
                pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
            )
            self.assertEqual(result, ([], "paused_approval", "awaiting_live_gui_authorization"))

            # Empty/missing/mismatched background results must never auto-skip.
            present = Path(tmp) / "present.json"
            passed_row = {
                "id": "open", "owner": "omb-runner-gui", "mode": "headless_interaction",
                "revision": sha, "artifact_id": "sha256:" + "1" * 64, "status": "passed",
                "contract_sha256": "c" * 64,
            }
            ctx.update(
                live_gui_authorized=True,
                gui_passed_cases={"open": passed_row},
                gui_background_role="gui-background",
            )
            for label, bg_path, payload, owner_verdict in (
                ("missing_path", None, None, "pass"),
                ("empty_object", present, {}, "pass"),
                ("wrong_revision", present, {"revision": "b" * 40, "cases": [passed_row]}, "pass"),
                ("contract_mismatch", present, {
                    "revision": sha,
                    "cases": [{**passed_row, "contract_sha256": "d" * 64}],
                }, "pass"),
                ("owner_unverified", present, {"revision": sha, "cases": [passed_row]}, "unverified"),
            ):
                with self.subTest(case=label):
                    if bg_path is not None and payload is not None:
                        bg_path.write_text(json.dumps(payload), encoding="utf-8")
                    ctx.update(
                        gui_background_results_path=str(bg_path) if bg_path else None,
                        verification_results={
                            "gui-background": {
                                "verdict": owner_verdict,
                                "checked_sha": sha,
                                "verifier_scope": verifier_scope_id(ctx),
                            },
                        },
                    )
                    result = _run_gui_verify(
                        None, cfg, run, ctx, spec,
                        pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
                    )
                    self.assertEqual(result, ([], "retry", "gui_live_foreground_lease_required"))
                    self.assertNotIn("gui-live", ctx["verification_results"])

            # Valid matching background results allow the auto-skip branch without lease.
            present.write_text(json.dumps({"revision": sha, "cases": [passed_row]}), encoding="utf-8")
            ctx.update(
                live_gui_authorized=True,
                gui_background_results_path=str(present),
                verification_results={
                    "gui-background": {
                        "verdict": "pass",
                        "checked_sha": sha,
                        "verifier_scope": verifier_scope_id(ctx),
                    },
                },
            )
            result = _run_gui_verify(
                None, cfg, run, ctx, spec,
                pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
            )
            self.assertEqual(result, ([], "done", None))
            self.assertEqual(ctx["verification_results"]["gui-live"]["verdict"], "pass")

    def _deliver_ctx(self):
        aggregate = "All --stage merge tests and verifiers pass for PR #38 against main"
        task = {"task_id": "deliver-pr-38", "title": "PR #38", "goal": "Deliver PR #38 cleanly into main",
                "acceptance": [aggregate, "app opens"], "write_paths": []}
        return aggregate, dict(task_snapshot=task, deliver_mode=True, deliver_pr=38,
                               deliver_base_ref="main", merge_candidate={"candidate_sha": "a" * 40},
                               verification_results={})

    def test_gui_build_reuse_requires_same_command_and_revision(self):
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.verifiers.gui import _run_gui_verify

        _, ctx = self._deliver_ctx()
        commands = []
        with tempfile.TemporaryDirectory() as tmp:
            run = dict(run_id="review", task_id="deliver-pr-38", current_sha="a" * 40, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=Path(tmp) / "state")
            artifact = Path(tmp) / "app.bin"

            def build(cmd, **kwargs):
                commands.append(cmd)
                artifact.write_text(cmd)
                return int(cmd == "broken"), False

            def check(role, cmd):
                spec = dict(role=role, strategy="gui-background", build_cmd=cmd, artifact_path="app.bin")
                return _run_gui_verify(None, cfg, run, ctx, spec, pick_candidate_fn=None,
                                       next_attempt_fn=None, now_fn=lambda: 100)

            # Stop at the artifact boundary before creating a GUI session.
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_gui_plan_source", return_value=None), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(object(), None, None)), \
                    patch.object(verifiers.integrations, "run_verification_command", side_effect=build), \
                    patch.object(gui_backends, "compute_artifact_id", side_effect=StopIteration):
                for role, cmd in (("one", "debug"), ("two", "debug"), ("three", "release")):
                    with self.assertRaises(StopIteration):
                        check(role, cmd)
                    self.assertEqual(artifact.read_text(), cmd)
                self.assertEqual(commands, ["debug", "release"])
                self.assertEqual(check("four", "broken"), ([], "done", None))
                self.assertEqual(ctx["verification_results"]["four"]["verdict"], "fail")
                with self.assertRaises(StopIteration):
                    check("five", "release")
                self.assertEqual(artifact.read_text(), "release")
                run["current_sha"] = "b" * 40
                with self.assertRaises(StopIteration):
                    check("six", "release")
                self.assertEqual(commands, ["debug", "release", "broken", "release", "release"])

    def test_gui_verify_prompt_uses_scoped_merge_task(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.verifiers.gui import _run_gui_verify

        aggregate, ctx = self._deliver_ctx()
        prompts = []
        backend = SimpleNamespace(
            name="fake",
            prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=()),
            build_tool_instructions=lambda session, artifacts_dir=None: "tools",
        )
        readiness = SimpleNamespace(reason="fake", next_step=None, details={})

        def fake_cli(request, config):
            prompts.append(request.prompt)
            return CliResult(status="transient_error", exit_code=1, session_id=None,
                             stdout_log_path=None, stderr_log_path=None, error_detail="stop",
                             retry_after_sec=None, structured_output=None)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(repo_profile, "load_run_profile", return_value={}), \
                patch.object(verifiers, "_resolve_gui_plan_source", return_value=None), \
                patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, readiness, None)), \
                patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                patch.object(verifiers, "run_cli", side_effect=fake_cli):
            run = dict(run_id="review", task_id="deliver-pr-38", current_sha="a" * 40, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=Path(tmp) / "state")
            cand = {"id": "fake", "executor": "codex", "model": "m", "effort": None, "quota_group": "q"}
            _, outcome, _ = _run_gui_verify(None, cfg, run, ctx, dict(role="gui-tester", strategy="gui-background"),
                                            pick_candidate_fn=lambda _c, _s: cand,
                                            next_attempt_fn=lambda _conn, _rid, _step: 1, now_fn=lambda: 100)
        self.assertEqual(outcome, "retry")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn(aggregate, prompts[0])
        self.assertIn("app opens", prompts[0])
        self.assertIn("검수 이후 러너가 수행", prompts[0])
        self.assertNotIn("Deliver PR #38 cleanly into main", prompts[0])

    def test_optional_live_requires_stale_background_cases_and_cannot_merge_them(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult

        _, ctx = self._deliver_ctx()
        ctx.update(gui_background_completed=True, gui_background_scope="previous-scope",
                   gui_passed_cases={"open": {"id": "open", "status": "passed"}},
                   gui_deferred_cases=["select"])
        spec = dict(role="gui-live", strategy="gui-live", required=False)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = "a" * 40
            run = dict(run_id="review", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state")
            reports = cfg.state_dir / "runs" / run["run_id"] / "reports"
            cand = {"id": "fake", "executor": "codex", "model": "m", "quota_group": "q"}
            plan = root / "acceptance-plan.json"
            bound = {"schema_version": 1, "project_id": "demo", "plan_id": "current",
                     "task_id": run["task_id"], "revision": sha, "artifact_id": "app-current",
                     "cases": [{"id": "open"}, {"id": "select"}]}
            plan.write_text(json.dumps(bound), encoding="utf-8")
            backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=root / "audit"),
                build_tool_instructions=lambda *a, **k: "tools",
                audit_trace=lambda session: SimpleNamespace(policy_violations=(), total_calls=1,
                                                            observation_calls=1, action_calls=0),
            )

            def fake_cli(request, config):
                # An incomplete live submission cannot be supplemented by the stale pass.
                (reports / "gui-gui-live-acceptance-results.json").write_text(json.dumps({
                    **bound, "cases": [{"id": "select", "status": "blocked"}],
                }), encoding="utf-8")
                return CliResult(status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                                 stderr_log_path=None, error_detail=None, retry_after_sec=None,
                                 structured_output={"verdict": "unverified", "checked_sha": sha})

            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_gui_plan_source", return_value=plan), \
                    patch.object(verifiers, "_prepare_bound_acceptance_plan", return_value=(plan, bound, {}, None)), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                    patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers.integrations, "acceptance_check", return_value=(1, None, "incomplete")), \
                    patch.object(verifiers, "run_cli", side_effect=fake_cli) as run_cli:
                kwargs = dict(pick_candidate_fn=lambda *_: cand, next_attempt_fn=lambda *_: 1, now_fn=lambda: 100)
                before = verifiers._run_gui_verify(None, cfg, run, ctx, spec, **kwargs)
                ctx["live_gui_authorized"] = ctx["_gui_live_lease_held"] = True
                _, outcome, _ = verifiers._run_gui_verify(None, cfg, run, ctx, spec, **kwargs)

            self.assertEqual(before, ([], "paused_approval", "awaiting_live_gui_authorization"))
            handoff = json.loads((reports / "gui-live-handoff.json").read_text())
            self.assertEqual(handoff["passed_background_cases"], [])
            self.assertEqual(handoff["deferred_cases"], [])
            self.assertEqual(outcome, "done")
            prompt = run_cli.call_args.args[0].prompt
            self.assertIn("Cases YOU MUST verify in this `live` pass: open, select", prompt)
            self.assertNotIn("Cases already PASSED", prompt)
            unified = json.loads((reports / "acceptance-results.json").read_text())
            self.assertEqual([row["id"] for row in unified["cases"]], ["select"])

    def test_new_gui_attempt_requires_its_own_valid_results_at_the_same_sha(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.preflight import verifier_scope_id
        from omb_runner.verifiers.gui import skip_live_after_background

        cases = [{"id": "open", "feature_id": "app", "task_ref": "deliver-pr-38",
                  "role": "tester", "mode": "native_interaction", "preconditions": ["App installed"],
                  "steps": ["Open the app"], "expected": ["Window appears"]}]
        features = [{"id": "app", "required_modes": ["native_interaction"]}]
        stale_references = ("stale_relative", "stale_absolute")
        fixtures = ("missing", "malformed", "non_object", "invalid_cases", "invalid_evidence",
                    "wrong_revision", "wrong_plan", "duplicate_id", *stale_references, "fresh", "reset_error")
        for role in ("gui-background", "gui-live"):
            for fixture in fixtures:
                with self.subTest(role=role, fixture=fixture), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _, old_ctx = self._deliver_ctx()
                    _, ctx = self._deliver_ctx()
                    ctx["task_snapshot"]["acceptance"].append("Open under the new prompt scope")
                    self.assertNotEqual(verifier_scope_id(ctx), verifier_scope_id(old_ctx))
                    sha = old_ctx["merge_candidate"]["candidate_sha"]
                    run = dict(run_id="review", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
                    cfg = cfg_mod.RunnerConfig(state_dir=root / "state")
                    reports = cfg.state_dir / "runs" / run["run_id"] / "reports"
                    tier = reports / f"gui-{role}-acceptance-results.json"
                    unified = reports / f"gui-{role}-checked-acceptance-results.json"
                    plan = _make_design_acceptance_plan(root, cases, features)
                    cand = {"id": "fake", "executor": "codex", "model": "m", "quota_group": "q"}
                    live = dict(role="gui-live", strategy="gui-live", required=False)
                    spec = dict(role=role, strategy=role, required=False)
                    artifact = root / "app.bin"
                    artifact.write_bytes(b"test app build")
                    audit = root / "audit"
                    audit.write_text("mock audit record", encoding="utf-8")
                    events = tuple(
                        {"backend": "agent-desktop", "mode": "background", "command": command, "exit_code": 0}
                        for command in ("click", "screenshot")
                    )
                    backend = SimpleNamespace(
                        name="agent-desktop",
                        prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=audit),
                        build_tool_instructions=lambda *a, **k: "tools",
                        audit_trace=lambda session: SimpleNamespace(policy_violations=(), total_calls=2,
                                                                    observation_calls=1, action_calls=1,
                                                                    raw_events=events),
                    )
                    if role == "gui-background":
                        spec["artifact_path"] = str(artifact)

                    def fake_cli(request, config):
                        submission = fixture if request.attempt == 2 else "fresh"
                        path = Path(re.search(r"Write your acceptance results JSON to: `([^`]+)`", request.prompt)[1])
                        shot = reports / "gui-artifacts" / role / f"attempt-{request.attempt}.png"
                        if submission in stale_references:
                            previous_shot = shot.with_name("attempt-1.png")
                            evidence = [previous_shot.name if submission == "stale_relative" else str(previous_shot)]
                        else:
                            shot.write_bytes(b"fake screenshot")
                            evidence = [] if submission == "invalid_evidence" else [shot.name]
                        bound = json.loads(Path(re.search(r"Bound plan JSON path: `([^`]+)`", request.prompt)[1]).read_text())
                        contract = re.search(r"contract_sha256='([a-f0-9]{64})'", request.prompt)[1]
                        result = {k: bound[k] for k in (
                            "schema_version", "project_id", "plan_id", "task_id", "revision", "artifact_id",
                        )}
                        result["cases"] = [dict(
                            id="open", owner=bound["cases"][0]["owner"], mode="native_interaction",
                            revision=sha, artifact_id=bound["artifact_id"], status="passed",
                            assignment_ref="assignment", result_ref=f"attempt-{request.attempt}",
                            observed_at="2026-12-06T20:47:00+09:00", observed="Window appeared",
                            evidence=evidence,
                            contract_sha256=contract,
                        )]
                        if submission == "invalid_cases":
                            result["cases"] = 1
                        if submission == "wrong_revision":
                            result["revision"] = "b" * 40
                        if submission == "wrong_plan":
                            result["plan_id"] += "-other"
                        if submission == "duplicate_id":
                            result["cases"].insert(0, dict(result["cases"][0], status="failed"))
                        if submission != "missing":
                            path.write_text({"malformed": "{", "non_object": "[]"}.get(submission, json.dumps(result)))
                        return CliResult(status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                                         stderr_log_path=None, error_detail=None, retry_after_sec=None,
                                         structured_output={"verdict": "pass", "checked_sha": sha})

                    with patch.object(repo_profile, "load_run_profile", return_value={}), \
                            patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                            patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                            patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                            patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                            patch.object(verifiers, "run_cli", side_effect=fake_cli) as run_cli:
                        for attempt, attempt_ctx in enumerate((old_ctx, ctx), 1):
                            if attempt == 2 and fixture == "reset_error":
                                tier.unlink()
                                tier.mkdir()
                            attempt_ctx.update(acceptance_plan_path=str(plan), live_gui_authorized=True,
                                               _gui_live_lease_held=True)
                            _, outcome, _ = verifiers._run_gui_verify(
                                None, cfg, run, attempt_ctx, spec, pick_candidate_fn=lambda *_: cand,
                                next_attempt_fn=lambda *_: attempt, now_fn=lambda: 100,
                            )
                            self.assertEqual(outcome, "done")
                            expected = "pass" if attempt == 1 or fixture == "fresh" else "unverified"
                            if attempt == 2 and fixture == "reset_error":
                                expected = "blocked"
                            result = attempt_ctx["verification_results"][role]
                            self.assertEqual(result["verdict"], expected, result)
                            if role == "gui-background" and expected == "pass":
                                self.assertRegex(result["gui_receipt"]["captures_sha256"], r"^[a-f0-9]{64}$")
                            if attempt == 2 and fixture in stale_references:
                                self.assertIn(f"{role}:missing_evidence", result["unverified_items"])
                                self.assertNotIn("gui_receipt", result)

                    if fixture == "fresh":
                        self.assertIn(str(tier), result["evidence"])
                        self.assertIn(str(unified), result["evidence"])
                        self.assertEqual(json.loads(tier.read_text())["cases"][0]["result_ref"], "attempt-2")
                        if role == "gui-background":
                            self.assertEqual(ctx["gui_background_scope"], verifier_scope_id(ctx))
                            self.assertEqual(list(ctx["gui_passed_cases"]), ["open"])
                            self.assertTrue(skip_live_after_background(ctx, live))
                            # The same candidate ID cannot justify edited case results.
                            modified = json.loads(tier.read_text())
                            modified["cases"][0]["result_ref"] = "other-attempt"
                            tier.write_text(json.dumps(modified))
                            self.assertFalse(skip_live_after_background(ctx, live))
                    else:
                        if fixture == "missing":
                            self.assertFalse(tier.exists())
                        if fixture == "reset_error":
                            self.assertEqual(run_cli.call_count, 1)
                        if fixture in stale_references:
                            self.assertEqual(json.loads(unified.read_text())["cases"][0]["result_ref"], "attempt-2")
                        elif fixture != "invalid_evidence":
                            self.assertNotIn(str(unified), result["evidence"])
                        self.assertFalse(ctx.get("gui_passed_cases"))
                        self.assertFalse(skip_live_after_background(ctx, live))

    def test_background_roles_keep_independent_evidence_and_required_failures(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.preflight import stamp_verifier_result

        for first_fails, second_retries in ((False, True), (True, False), (False, False)):
            with self.subTest(first_fails=first_fails, second_retries=second_retries), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _, ctx = self._deliver_ctx()
                sha = ctx["merge_candidate"]["candidate_sha"]
                run = dict(run_id="multi-background", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
                cfg = cfg_mod.RunnerConfig(state_dir=root / "state")
                first = dict(role="audit.native", strategy="gui-background", required=True)
                second = dict(role="audit-native", strategy="gui-background", required=False)
                live = dict(role="gui-live", strategy="gui-live", required=first_fails)
                ctx["verification_specs"] = [first, second, live]
                plan = _make_design_acceptance_plan(root, [{
                    "id": "open", "feature_id": "app", "task_ref": run["task_id"],
                    "role": "tester", "mode": "native_interaction", "preconditions": ["App installed"],
                    "steps": ["Open the app"], "expected": ["Window appears"],
                }], [{"id": "app", "required_modes": ["native_interaction"]}])
                ctx["acceptance_plan_path"] = str(plan)
                backend = gui_backends.BACKENDS["agent-desktop"]
                trace = SimpleNamespace(policy_violations=(), total_calls=1, observation_calls=1, action_calls=0)
                paths = []
                artifacts = []
                sessions = []

                def fake_cli(request, config):
                    role = request.step_name.removeprefix("verify:")
                    path = Path(re.search(r"Write your acceptance results JSON to: `([^`]+)`", request.prompt)[1])
                    paths.append(path)
                    env = dict(request.env_overrides)
                    artifacts.append(Path(env["OMB_GUI_ARTIFACTS_DIR"]))
                    sessions.append(env["AGENT_DESKTOP_SESSION"])
                    failed = role == first["role"] and first_fails
                    transient = role == second["role"] and second_retries
                    if not transient:
                        bound = json.loads(Path(re.search(r"Bound plan JSON path: `([^`]+)`", request.prompt)[1]).read_text())
                        row = dict(id="open", status="failed" if failed else "passed")
                        if failed:
                            row["blocker"] = {"reason": "App did not open", "owner": "worker", "next_action": "fix launch"}
                        else:
                            shot = artifacts[-1] / "window.png"
                            shot.write_bytes(b"test capture")
                            row.update(
                                owner=bound["cases"][0]["owner"], mode="native_interaction", revision=sha,
                                artifact_id=bound["artifact_id"], assignment_ref="assignment", result_ref=role,
                                observed_at="2026-12-06T20:47:00+09:00", observed="Window appeared",
                                evidence=[shot.name],
                                contract_sha256=re.search(r"contract_sha256='([a-f0-9]{64})'", request.prompt)[1],
                            )
                        path.write_text(json.dumps({**bound, "cases": [row]}))
                    return CliResult(
                        status="transient_error" if transient else "ok", exit_code=int(transient),
                        session_id=None, stdout_log_path=None, stderr_log_path=None, error_detail=None,
                        retry_after_sec=None, structured_output=None if transient else {
                            "verdict": "fail" if failed else "pass", "checked_sha": sha,
                        },
                    )

                def dispatch(spec):
                    result = verifiers._run_gui_verify(
                        None, cfg, run, ctx, spec,
                        pick_candidate_fn=lambda *_: {"id": "fake", "executor": "codex", "model": "m",
                                                      "quota_group": "q"},
                        next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                    )
                    role = spec["role"]
                    if role in ctx["verification_results"]:
                        ctx["verification_results"][role] = stamp_verifier_result(ctx, ctx["verification_results"][role])
                    return result[1]

                with patch.object(repo_profile, "load_run_profile", return_value={}), \
                        patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                        patch.object(backend, "audit_trace", return_value=trace), \
                        patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                        patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                        patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                        patch.object(verifiers, "run_cli", side_effect=fake_cli) as run_cli:
                    self.assertEqual(dispatch(first), "done")
                    self.assertEqual(ctx["verification_results"][first["role"]]["verdict"], "fail" if first_fails else "pass")
                    original = paths[0].read_bytes()
                    self.assertEqual(dispatch(second), "retry" if second_retries else "done")
                    self.assertEqual(dispatch(live), "done")
                    if first_fails:
                        self.assertEqual(ctx["verification_results"][second["role"]]["verdict"], "pass")
                        self.assertEqual(ctx["verification_results"][live["role"]]["verdict"], "unverified")
                        ctx["live_gui_authorized"] = ctx["_gui_live_lease_held"] = True
                        self.assertEqual(dispatch(live), "done")
                        self.assertIn("gui_live_skipped_due_to_gui_background_failure",
                                      ctx["verification_results"][live["role"]]["findings"])
                        first_result = ctx["verification_results"][first["role"]]
                        first_result.pop("gui_failed_cases")
                        self.assertEqual(dispatch(live), "done")
                        first_result["verifier_scope"] = "previous-scope"
                        ctx["live_gui_authorized"] = False
                        self.assertEqual(dispatch(live), "paused_approval")
                    else:
                        self.assertEqual(ctx["verification_results"][live["role"]]["verdict"], "pass")
                        live_source = paths[0] if second_retries else paths[1]
                        self.assertIn(str(live_source), ctx["verification_results"][live["role"]]["evidence"])
                        if not second_retries:
                            for spec in (first, second):
                                evidence = ctx["verification_results"][spec["role"]]["evidence"]
                                checked = next(Path(p) for p in evidence if p.endswith("-checked-acceptance-results.json"))
                                self.assertEqual(json.loads(checked.read_text())["cases"][0]["result_ref"], spec["role"])
                    self.assertEqual(run_cli.call_count, 2)
                    self.assertNotEqual(paths[0], paths[1])
                    self.assertNotEqual(artifacts[0], artifacts[1])
                    self.assertNotEqual(sessions[0], sessions[1])
                    self.assertEqual(paths[0].read_bytes(), original)
                    if not first_fails:
                        self.assertEqual((artifacts[0] / "window.png").read_bytes(), b"test capture")
                        live_source.unlink()
                        self.assertEqual(dispatch(live), "paused_approval")

    def test_resumed_gui_attempt_clears_stale_audit_and_trace_logs(self):
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.verifiers.gui_design import _run_gui_design

        for backend_name in ("agent-desktop", "cua"):
            with self.subTest(backend=backend_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                if backend_name == "agent-desktop":
                    mock_bin = _make_mock_agent_desktop(root, granted=True)
                    cfg = cfg_mod.RunnerConfig(state_dir=root / "state", agent_desktop_bin=mock_bin)
                    backend = gui_backends.BACKENDS["agent-desktop"]
                    shim_name = "agent-desktop"
                    call_args = ["snapshot", "--app", "Demo", "-i"]
                else:
                    mock_bin = _make_mock_cua_driver(root, ready=True)
                    cfg = cfg_mod.RunnerConfig(state_dir=root / "state", cua_driver_bin=mock_bin)
                    backend = gui_backends.BACKENDS["cua"]
                    shim_name = "cua-driver"
                    call_args = ["call", "get_window_state", '{"pid": 123}']

                run_dir = cfg.state_dir / "runs" / "resume-audit"
                artifacts_dir = run_dir / "reports" / "gui-artifacts" / "gui-background"
                first = backend.prepare_session(
                    cfg, run_id="resume-audit", role="gui-background", attempt=1,
                    mode="background", run_dir=run_dir, artifacts_dir=artifacts_dir,
                )
                env = {**os.environ, **dict(first.env_overrides)}
                subprocess.run([str(first.bin_dir / shim_name), *call_args], env=env, check=True, capture_output=True)
                if first.trace_path != first.audit_log_path:
                    first.trace_path.write_text('{"stale": true}\n', encoding="utf-8")
                self.assertEqual(backend.audit_trace(first).total_calls, 1)

                resumed = backend.prepare_session(
                    cfg, run_id="resume-audit", role="gui-background", attempt=1,
                    mode="background", run_dir=run_dir, artifacts_dir=artifacts_dir,
                )
                self.assertFalse(resumed.audit_log_path.exists())
                self.assertFalse(resumed.trace_path.exists())
                self.assertEqual(backend.audit_trace(resumed).total_calls, 0)

                # End-to-end via _run_gui_verify: a crashed attempt's log must not satisfy the resumed attempt.
                _, ctx = self._deliver_ctx()
                sha = ctx["merge_candidate"]["candidate_sha"]
                run = dict(run_id="resume-audit-e2e", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
                spec = dict(role="gui-background", strategy="gui-background", required=False)
                cand = {"id": "fake", "executor": "codex", "model": "m", "quota_group": "q"}
                calls = []

                def crash_then_noop(request, config):
                    calls.append(request.attempt)
                    if len(calls) == 1:
                        shim_env = {k: v for k, v in {**os.environ, **dict(request.env_overrides)}.items()
                                    if v is not None}
                        subprocess.run(
                            [str(Path(dict(request.env_overrides)["PATH"].split(":")[0]) / shim_name), *call_args],
                            env=shim_env, check=True, capture_output=True,
                        )
                        raise RuntimeError("interrupted before commit_step")
                    return CliResult(status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                                     stderr_log_path=None, error_detail=None, retry_after_sec=None,
                                     structured_output={"verdict": "pass", "checked_sha": sha})

                with patch.object(repo_profile, "load_run_profile", return_value={}), \
                        patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                        patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                        patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                        patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                        patch.object(verifiers, "run_cli", side_effect=crash_then_noop):
                    with self.assertRaisesRegex(RuntimeError, "interrupted before commit_step"):
                        verifiers._run_gui_verify(None, cfg, run, ctx, spec, pick_candidate_fn=lambda *_: cand,
                                                  next_attempt_fn=lambda *_: 1, now_fn=lambda: 100)
                    stale_audit = cfg.state_dir / "runs" / run["run_id"] / "logs" / "gui-gui-background-attempt-1.audit.jsonl"
                    self.assertTrue(stale_audit.is_file())
                    _, outcome, _ = verifiers._run_gui_verify(None, cfg, run, ctx, spec, pick_candidate_fn=lambda *_: cand,
                                                              next_attempt_fn=lambda *_: 1, now_fn=lambda: 101)
                    self.assertEqual(outcome, "done")
                    result = ctx["verification_results"]["gui-background"]
                    self.assertEqual(result["verdict"], "unverified", result)
                    self.assertTrue(any("gui_no_tool_calls_recorded" in f for f in result["findings"]), result)
                    self.assertFalse(stale_audit.exists())

                    # Unremovable audit log path fails closed as blocked in both gui and gui-design.
                    stale_audit.mkdir(parents=True)
                    _, outcome, _ = verifiers._run_gui_verify(None, cfg, run, ctx, spec, pick_candidate_fn=lambda *_: cand,
                                                              next_attempt_fn=lambda *_: 1, now_fn=lambda: 102)
                    self.assertEqual(outcome, "done")
                    self.assertEqual(ctx["verification_results"]["gui-background"]["verdict"], "blocked")
                    self.assertTrue(any("gui_session_prepare_failed" in f for f in ctx["verification_results"]["gui-background"]["findings"]))

                    design_spec = dict(role="gui-design-reviewer", strategy="gui-design", required=False)
                    design_audit = cfg.state_dir / "runs" / run["run_id"] / "logs" / "gui-gui-design-reviewer-attempt-1.audit.jsonl"
                    design_audit.mkdir(parents=True)
                    _, outcome, _ = _run_gui_design(None, cfg, run, ctx, design_spec, pick_candidate_fn=lambda *_: cand,
                                                    next_attempt_fn=lambda *_: 1, now_fn=lambda: 103)
                    self.assertEqual(outcome, "done")
                    self.assertEqual(ctx["verification_results"]["gui-design-reviewer"]["verdict"], "blocked")
                    self.assertTrue(any("gui_session_prepare_failed" in f for f in ctx["verification_results"]["gui-design-reviewer"]["findings"]))

    def test_default_gui_background_and_live_keep_independent_checked_evidence(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.preflight import stamp_verifier_result

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, ctx = self._deliver_ctx()
            sha = ctx["merge_candidate"]["candidate_sha"]
            run = dict(run_id="default-both", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state")
            reports = cfg.state_dir / "runs" / run["run_id"] / "reports"
            bg_spec = dict(role="gui-background", strategy="gui-background", required=True)
            live_spec = dict(role="gui-live", strategy="gui-live", required=True)
            ctx["verification_specs"] = [bg_spec, live_spec]
            ctx["live_gui_authorized"] = ctx["_gui_live_lease_held"] = True
            plan = _make_design_acceptance_plan(root, [{
                "id": "open", "feature_id": "app", "task_ref": run["task_id"],
                "role": "tester", "mode": "native_interaction", "preconditions": ["App installed"],
                "steps": ["Open the app"], "expected": ["Window appears"],
            }], [{"id": "app", "required_modes": ["native_interaction"]}])
            ctx["acceptance_plan_path"] = str(plan)
            backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=root / "audit"),
                build_tool_instructions=lambda *a, **k: "tools",
                audit_trace=lambda session: SimpleNamespace(policy_violations=(), total_calls=1,
                                                            observation_calls=1, action_calls=0, raw_events=()),
            )

            def fake_cli(request, config):
                role = request.step_name.removeprefix("verify:")
                path = Path(re.search(r"Write your acceptance results JSON to: `([^`]+)`", request.prompt)[1])
                bound = json.loads(Path(re.search(r"Bound plan JSON path: `([^`]+)`", request.prompt)[1]).read_text())
                shot = reports / "gui-artifacts" / role / "window.png"
                shot.write_bytes(b"test capture")
                path.write_text(json.dumps({
                    **{k: bound[k] for k in ("schema_version", "project_id", "plan_id", "task_id", "revision", "artifact_id")},
                    "cases": [{
                        "id": "open", "owner": bound["cases"][0]["owner"], "mode": "native_interaction",
                        "revision": sha, "artifact_id": bound["artifact_id"], "status": "passed",
                        "assignment_ref": "assignment", "result_ref": role,
                        "observed_at": "2026-12-06T20:47:00+09:00", "observed": f"passed in {role}",
                        "evidence": [shot.name],
                        "contract_sha256": re.search(r"contract_sha256='([a-f0-9]{64})'", request.prompt)[1],
                    }],
                }), encoding="utf-8")
                return CliResult(status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                                 stderr_log_path=None, error_detail=None, retry_after_sec=None,
                                 structured_output={"verdict": "pass", "checked_sha": sha})

            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                    patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "run_cli", side_effect=fake_cli):
                for spec in (bg_spec, live_spec):
                    _, outcome, _ = verifiers._run_gui_verify(
                        None, cfg, run, ctx, spec,
                        pick_candidate_fn=lambda *_: {"id": "fake", "executor": "codex", "model": "m", "quota_group": "q"},
                        next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                    )
                    self.assertEqual(outcome, "done")
                    ctx["verification_results"][spec["role"]] = stamp_verifier_result(
                        ctx, ctx["verification_results"][spec["role"]]
                    )

            bg_ev = ctx["verification_results"]["gui-background"]["evidence"]
            live_ev = ctx["verification_results"]["gui-live"]["evidence"]
            bg_checked = reports / "gui-gui-background-checked-acceptance-results.json"
            live_checked = reports / "gui-gui-live-checked-acceptance-results.json"
            shared_unified = reports / "acceptance-results.json"

            self.assertIn(str(bg_checked), bg_ev)
            self.assertNotIn(str(shared_unified), bg_ev)
            self.assertIn(str(live_checked), live_ev)
            self.assertNotIn(str(bg_checked), live_ev)
            self.assertEqual(json.loads(bg_checked.read_text())["cases"][0]["result_ref"], "gui-background")
            self.assertEqual(json.loads(live_checked.read_text())["cases"][0]["result_ref"], "gui-live")
            self.assertEqual(json.loads(shared_unified.read_text())["cases"][0]["result_ref"], "gui-live")

    def test_custom_gui_design_reports_do_not_overwrite_each_other(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner.verifiers.gui_design import _run_gui_design

        with tempfile.TemporaryDirectory() as tmp, patch.object(repo_profile, "load_run_profile", return_value={}):
            _, ctx = self._deliver_ctx()
            sha = ctx["merge_candidate"]["candidate_sha"]
            run = dict(run_id="design-roles", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=Path(tmp) / "state")
            reports = {}
            for role in ("audit.native", "audit-native"):
                readiness = SimpleNamespace(reason=f"{role} unavailable", next_step=None)
                with patch.object(gui_backends, "resolve_gui_backend", return_value=(None, readiness, None)):
                    _, outcome, _ = _run_gui_design(
                        None, cfg, run, ctx, dict(role=role, strategy="gui-design"),
                        pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
                    )
                self.assertEqual(outcome, "done")
                reports[role] = Path(ctx["verification_results"][role]["evidence"][0])
            for role, report in reports.items():
                self.assertIn(f"reason={role} unavailable", report.read_text())

    def test_gui_design_prompt_uses_scoped_merge_goal(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.verifiers.gui_design import _run_gui_design

        aggregate, ctx = self._deliver_ctx()
        prompts = []
        readiness = SimpleNamespace(reason="no backend", next_step="")

        def fake_cli(request, config):
            prompts.append(request.prompt)
            return CliResult(status="transient_error", exit_code=1, session_id=None,
                             stdout_log_path=None, stderr_log_path=None, error_detail="stop",
                             retry_after_sec=None, structured_output=None)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(repo_profile, "load_run_profile", return_value={}), \
                patch.object(verifiers, "_resolve_design_skill_docs", return_value=([], [])), \
                patch.object(verifiers, "_discover_existing_gui_screenshots", return_value=["shot.png"]), \
                patch.object(gui_backends, "resolve_gui_backend", return_value=(None, readiness, None)), \
                patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                patch.object(verifiers, "run_cli", side_effect=fake_cli):
            run = dict(run_id="review", task_id="deliver-pr-38", current_sha="a" * 40, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=Path(tmp) / "state")
            cand = {"id": "fake", "executor": "codex", "model": "m", "effort": None, "quota_group": "q"}
            _, outcome, _ = _run_gui_design(None, cfg, run, ctx, dict(role="gui-designer", strategy="gui-design"),
                                            pick_candidate_fn=lambda _c, _s: cand,
                                            next_attempt_fn=lambda _conn, _rid, _step: 1, now_fn=lambda: 100)
        self.assertEqual(outcome, "retry")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn(aggregate, prompts[0])
        self.assertNotIn("Deliver PR #38 cleanly into main", prompts[0])
        self.assertIn("Verify the candidate diff against main for PR #38", prompts[0])


    def test_gui_design_rejects_captures_from_previous_scope_or_candidate(self):
        """Regression for stale-gui-capture: reused captures must match current candidate and scope."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.preflight import verifier_scope_id
        from omb_runner.verifiers.gui import _run_gui_verify
        from omb_runner.verifiers.gui_design import _run_gui_design

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, old_ctx = self._deliver_ctx()
            sha = old_ctx["merge_candidate"]["candidate_sha"]
            run = dict(run_id="design-capture-scope", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state")
            reports = cfg.state_dir / "runs" / run["run_id"] / "reports"
            shot = reports / "gui-artifacts" / "gui-background" / "old.png"

            bg_backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=root / "audit"),
                build_tool_instructions=lambda *a, **k: "tools",
                audit_trace=lambda session: SimpleNamespace(
                    policy_violations=(), total_calls=1, observation_calls=1, action_calls=0, raw_events=(),
                ),
            )

            def bg_cli(request, config):
                shot.parent.mkdir(parents=True, exist_ok=True)
                shot.write_bytes(b"old capture")
                return CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None, stderr_log_path=None,
                    error_detail=None, retry_after_sec=None,
                    structured_output={"verdict": "pass", "checked_sha": sha, "evidence": [str(shot)]},
                )

            cand = {"id": "fake", "executor": "codex", "model": "m", "effort": None, "quota_group": "q"}
            bg_spec = dict(role="gui-background", strategy="gui-background", required=True)
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(bg_backend, None, None)), \
                    patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "run_cli", side_effect=bg_cli):
                _, outcome, _ = _run_gui_verify(
                    None, cfg, run, old_ctx, bg_spec, pick_candidate_fn=lambda *_: cand,
                    next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                )
            self.assertEqual(outcome, "done")
            self.assertEqual(old_ctx["verification_results"]["gui-background"]["verdict"], "pass")
            self.assertTrue(shot.is_file())
            self.assertTrue((shot.parent / ".omb-gui-captures.json").is_file())
            self.assertIn(str(shot.resolve()),
                          verifiers._discover_scoped_gui_screenshots(reports, run=run, ctx=old_ctx))

            for altered in (dict(old_ctx, verification_results={}),
                            dict(old_ctx, verification_results={"gui-background": {
                                **old_ctx["verification_results"]["gui-background"], "verdict": "fail",
                            }})):
                self.assertEqual(verifiers._discover_scoped_gui_screenshots(reports, run=run, ctx=altered), [])
            self.assertEqual(verifiers._discover_scoped_gui_screenshots(
                reports, run={**run, "run_id": "different"}, ctx=old_ctx), [])

            design_spec = dict(role="gui-design-reviewer", strategy="gui-design", required=True)
            readiness = SimpleNamespace(reason="no backend", next_step=None, details={})
            calls = []

            def design_cli(request, config):
                calls.append(request)
                return CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None, stderr_log_path=None,
                    error_detail=None, retry_after_sec=None,
                    structured_output={
                        "verdict": "pass", "checked_sha": run["current_sha"],
                        "findings": [], "evidence": [str(shot)], "unverified_items": [],
                    },
                )

            # Same candidate, old prompt scope: capture must not be reused.
            _, new_scope_ctx = self._deliver_ctx()
            new_scope_ctx["merge_candidate"]["candidate_sha"] = sha
            new_scope_ctx["task_snapshot"]["acceptance"].append("changed verifier prompt scope")
            self.assertNotEqual(verifier_scope_id(new_scope_ctx), verifier_scope_id(old_ctx))
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_design_skill_docs", return_value=([], [])), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(None, readiness, None)), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "run_cli", side_effect=design_cli):
                _, outcome, _ = _run_gui_design(
                    None, cfg, run, new_scope_ctx, design_spec, pick_candidate_fn=lambda *_: cand,
                    next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                )
            self.assertEqual(outcome, "done")
            self.assertEqual(new_scope_ctx["verification_results"]["gui-design-reviewer"]["verdict"], "blocked")
            self.assertEqual(calls, [])

            # Same scope, old candidate: capture must not be reused either.
            _, new_cand_ctx = self._deliver_ctx()
            new_cand_ctx["merge_candidate"]["candidate_sha"] = "b" * 40
            run_candidate = dict(run, current_sha="b" * 40)
            self.assertEqual(verifier_scope_id(new_cand_ctx), verifier_scope_id(old_ctx))
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_design_skill_docs", return_value=([], [])), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(None, readiness, None)), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "run_cli", side_effect=design_cli):
                _, outcome, _ = _run_gui_design(
                    None, cfg, run_candidate, new_cand_ctx, design_spec, pick_candidate_fn=lambda *_: cand,
                    next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                )
            self.assertEqual(outcome, "done")
            self.assertEqual(new_cand_ctx["verification_results"]["gui-design-reviewer"]["verdict"], "blocked")
            self.assertEqual(calls, [])

            # Backend exists but records no GUI call and creates no capture; old capture
            # must not satisfy the post-run visual-evidence check.
            _, backend_ctx = self._deliver_ctx()
            backend_ctx["merge_candidate"]["candidate_sha"] = sha
            backend_ctx["task_snapshot"]["acceptance"].append("changed verifier prompt scope")
            no_call_backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=root / "audit"),
                build_tool_instructions=lambda *a, **k: "tools",
                audit_trace=lambda session: SimpleNamespace(
                    policy_violations=(), total_calls=0, observation_calls=0, action_calls=0, raw_events=(),
                ),
            )
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_design_skill_docs", return_value=([], [])), \
                    patch.object(gui_backends, "resolve_gui_backend",
                                 return_value=(no_call_backend, None, None)), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "run_cli", side_effect=design_cli):
                _, outcome, _ = _run_gui_design(
                    None, cfg, run, backend_ctx, design_spec, pick_candidate_fn=lambda *_: cand,
                    next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                )
            self.assertEqual(outcome, "done")
            result = backend_ctx["verification_results"]["gui-design-reviewer"]
            self.assertEqual(result["verdict"], "unverified")
            self.assertTrue(any("gui_design_no_visual_evidence" in f for f in result["findings"]))
            self.assertEqual(len(calls), 1)

            # A background retry in the new scope can produce identical pixels
            # at the identical filename. They still belong to the new attempt.
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(bg_backend, None, None)), \
                    patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "run_cli", side_effect=bg_cli):
                _, outcome, _ = _run_gui_verify(
                    None, cfg, run, new_scope_ctx, bg_spec, pick_candidate_fn=lambda *_: cand,
                    next_attempt_fn=lambda *_: 2, now_fn=lambda: 100,
                )
            self.assertEqual(outcome, "done")
            self.assertEqual(new_scope_ctx["verification_results"]["gui-background"]["verdict"], "pass")
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_design_skill_docs", return_value=([], [])), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(None, readiness, None)), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "run_cli", side_effect=design_cli):
                _, outcome, _ = _run_gui_design(
                    None, cfg, run, new_scope_ctx, design_spec, pick_candidate_fn=lambda *_: cand,
                    next_attempt_fn=lambda *_: 2, now_fn=lambda: 100,
                )
            self.assertEqual(outcome, "done")
            self.assertEqual(new_scope_ctx["verification_results"]["gui-design-reviewer"]["verdict"], "pass")
            self.assertEqual(len(calls), 2)
            self.assertIn(f"`{shot.resolve()}`", calls[-1].prompt)

    def test_gui_design_retry_cannot_reuse_its_own_old_capture(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.verifiers.gui_design import _run_gui_design

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, ctx = self._deliver_ctx()
            sha = ctx["merge_candidate"]["candidate_sha"]
            run = dict(run_id="design-retry", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state")
            spec = dict(role="gui-design-reviewer", strategy="gui-design", required=True)
            cand = {"id": "fake", "executor": "codex", "model": "m", "quota_group": "q"}
            backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, artifacts_dir, **k: SimpleNamespace(
                    env_overrides=(("OMB_GUI_ARTIFACTS_DIR", str(artifacts_dir)),), audit_log_path=root / "audit",
                ),
                build_tool_instructions=lambda *a, **k: "mock screen",
                audit_trace=lambda session: SimpleNamespace(policy_violations=(), total_calls=1),
            )
            readiness = SimpleNamespace(reason="no backend", next_step=None)

            def fake_cli(request, config):
                capture = Path(dict(request.env_overrides)["OMB_GUI_ARTIFACTS_DIR"]) / "window.png"
                if request.attempt == 1:
                    capture.write_bytes(b"mock screenshot")
                return CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None, stderr_log_path=None,
                    error_detail=None, retry_after_sec=None,
                    structured_output={"verdict": "pass", "checked_sha": sha, "evidence": [str(capture)]},
                )

            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_design_skill_docs", return_value=([], [])), \
                    patch.object(gui_backends, "resolve_gui_backend",
                                 side_effect=[(backend, None, None), (None, readiness, None)]), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "run_cli", side_effect=fake_cli) as run_cli:
                for attempt, expected in ((1, "pass"), (2, "blocked")):
                    _, outcome, _ = _run_gui_design(
                        None, cfg, run, ctx, spec, pick_candidate_fn=lambda *_: cand,
                        next_attempt_fn=lambda *_: attempt, now_fn=lambda: 100,
                    )
                    self.assertEqual(outcome, "done")
                    self.assertEqual(ctx["verification_results"][spec["role"]]["verdict"], expected)
            run_cli.assert_called_once()

    def test_agent_desktop_background_shim_blocks_headed_and_physical_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_ad = _make_mock_agent_desktop(root, granted=True)
            cfg = cfg_mod.RunnerConfig(agent_desktop_bin=mock_ad)
            backend = gui_backends.AgentDesktopBackend()

            readiness = backend.check_readiness(cfg, "background")
            self.assertTrue(readiness.ready, msg=readiness)

            session = backend.prepare_session(
                cfg,
                run_id="run-ad-1",
                role="gui-background",
                attempt=1,
                mode="background",
                run_dir=root / "run",
                artifacts_dir=root / "run" / "artifacts",
            )
            env = {**os.environ, **dict(session.env_overrides)}
            shim = str(session.bin_dir / "agent-desktop")

            for flag in ("--help", "--version"):
                subprocess.run([shim, flag], env=env, capture_output=True, check=True)
            cases = [{"mode": "native_interaction"}]
            self.assertFalse(gui_backends.trace_supports_receipt(backend.audit_trace(session).raw_events, "agent-desktop", cases))
            subprocess.run([shim, "click", "@s1:e1"], env=env, capture_output=True, check=True)
            ok_proc = subprocess.run([shim, "snapshot", "--app", "Demo", "-i"], env=env, capture_output=True, text=True)
            self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stdout + ok_proc.stderr)
            payload = json.loads(ok_proc.stdout)
            self.assertIn("--session", payload["data"]["argv"])
            self.assertIn("--trace", payload["data"]["argv"])

            events = backend.audit_trace(session).raw_events
            self.assertTrue(gui_backends.trace_supports_receipt(events, "agent-desktop", cases))
            legacy = [dict(ev, command=None) for ev in events[:2]] + list(events[2:])
            self.assertTrue(gui_backends.trace_supports_receipt(legacy, "agent-desktop", cases))

            blocked_headed = subprocess.run([shim, "--headed", "click", "@s1:e1"], env=env, capture_output=True, text=True)
            self.assertEqual(blocked_headed.returncode, 2)
            self.assertIn("POLICY_DENIED", blocked_headed.stdout)

            blocked_drag = subprocess.run([shim, "drag", "@s1:e1", "@s1:e2"], env=env, capture_output=True, text=True)
            self.assertEqual(blocked_drag.returncode, 2)
            self.assertIn("POLICY_DENIED", blocked_drag.stdout)

            audit = backend.audit_trace(session)
            self.assertEqual(audit.total_calls, 6)
            self.assertEqual(audit.observation_calls, 1)
            self.assertIn("background_forbids_headed_flag", audit.policy_violations)
            self.assertIn("background_forbids_physical_command:drag", audit.policy_violations)

    def test_cua_background_shim_blocks_foreground_and_bring_to_front(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_cua = _make_mock_cua_driver(root, ready=True)
            cfg = cfg_mod.RunnerConfig(cua_driver_bin=mock_cua)
            backend = gui_backends.CuaDriverBackend()

            readiness = backend.check_readiness(cfg, "background")
            self.assertTrue(readiness.ready, msg=readiness)

            session = backend.prepare_session(
                cfg,
                run_id="run-cua-1",
                role="gui-background",
                attempt=1,
                mode="background",
                run_dir=root / "run",
                artifacts_dir=root / "run" / "artifacts",
            )
            env = {**os.environ, **dict(session.env_overrides)}
            shim = str(session.bin_dir / "cua-driver")

            subprocess.run([shim, "status"], env=env, capture_output=True, check=True)
            cases = [{"mode": "native_interaction"}]
            self.assertFalse(gui_backends.trace_supports_receipt(backend.audit_trace(session).raw_events, "cua", cases))

            ok1 = subprocess.run([shim, "call", "get_window_state", '{"pid": 123}'], env=env, capture_output=True, text=True)
            self.assertEqual(ok1.returncode, 0, msg=ok1.stdout + ok1.stderr)

            ok2 = subprocess.run([shim, "call", "click", '{"pid": 123, "delivery_mode": "background"}'], env=env, capture_output=True, text=True)
            self.assertEqual(ok2.returncode, 0, msg=ok2.stdout + ok2.stderr)

            subprocess.run([shim, "call", "get_window_state", '{"pid": 123}'], env=env, capture_output=True, check=True)
            self.assertTrue(gui_backends.trace_supports_receipt(backend.audit_trace(session).raw_events, "cua", cases))

            bad_front = subprocess.run([shim, "call", "bring_to_front", '{"pid": 123}'], env=env, capture_output=True, text=True)
            self.assertEqual(bad_front.returncode, 2)
            self.assertIn("POLICY_DENIED", bad_front.stdout)

            bad_fg = subprocess.run([shim, "call", "click", '{"pid": 123, "delivery_mode": "foreground"}'], env=env, capture_output=True, text=True)
            self.assertEqual(bad_fg.returncode, 2)
            self.assertIn("POLICY_DENIED", bad_fg.stdout)

            bad_steps = subprocess.run(
                [shim, "call", "run_steps", '{"steps": [{"tool": "click", "arguments": {"delivery_mode": "foreground"}}]}'],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(bad_steps.returncode, 2)
            self.assertIn("POLICY_DENIED", bad_steps.stdout)

            audit = backend.audit_trace(session)
            self.assertEqual(audit.total_calls, 7)
            self.assertEqual(audit.observation_calls, 2)
            self.assertEqual(audit.action_calls, 2)
            self.assertIn("background_forbids_cua_tool:bring_to_front", audit.policy_violations)
            self.assertIn("background_forbids_foreground_delivery_mode", audit.policy_violations)

    def test_auto_backend_prefers_cua_and_falls_back_to_agent_desktop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_ad = _make_mock_agent_desktop(root, granted=True)
            mock_cua_ok = _make_mock_cua_driver(root / "ok", ready=True)
            mock_cua_bad = _make_mock_cua_driver(root / "bad", ready=False)

            cfg_both = cfg_mod.RunnerConfig(agent_desktop_bin=mock_ad, cua_driver_bin=mock_cua_ok)
            b1, r1, fb1 = gui_backends.resolve_gui_backend(cfg_both, requested_backend="auto", mode="background")
            self.assertIsNotNone(b1)
            self.assertEqual(b1.name, "cua")
            self.assertTrue(r1.ready)
            self.assertIsNone(fb1)

            cfg_fb = cfg_mod.RunnerConfig(agent_desktop_bin=mock_ad, cua_driver_bin=mock_cua_bad)
            b2, r2, fb2 = gui_backends.resolve_gui_backend(cfg_fb, requested_backend="auto", mode="background")
            self.assertIsNotNone(b2)
            self.assertEqual(b2.name, "agent-desktop")
            self.assertTrue(r2.ready)
            self.assertIn("cua->agent-desktop", fb2 or "")

            # Explicit cua fails closed when unavailable
            b3, r3, _ = gui_backends.resolve_gui_backend(cfg_fb, requested_backend="cua", mode="background")
            self.assertIsNone(b3)
            self.assertFalse(r3.ready)

            # Live mode defaults to agent-desktop even if cua is ready
            b4, r4, _ = gui_backends.resolve_gui_backend(cfg_both, requested_backend="auto", mode="live")
            self.assertIsNotNone(b4)
            self.assertEqual(b4.name, "agent-desktop")
            self.assertTrue(r4.ready)

    def test_repo_profile_gui_test_validation_and_vision_routing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            (repo / ".omb-runner.json").write_text(
                json.dumps({
                    "gui_test": {
                        "backend": "cua",
                        "artifact_path": "build/App.app",
                        "build_cmd": "echo build",
                        "launch_cmd": "open -g build/App.app",
                        "isolated_env": {"APP_DATA_DIR": "/tmp/iso"},
                        "resources": ["app:demo"],
                    }
                }),
                encoding="utf-8",
            )
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3")
            prof = repo_profile.load_repo_profile(cfg, repo)
            self.assertEqual(prof["gui_test"]["backend"], "cua")

            # Reject path traversal in artifact_path
            (repo / ".omb-runner.json").write_text(
                json.dumps({"gui_test": {"artifact_path": "../escape.app"}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                repo_profile.load_repo_profile(cfg, repo)

            # Verify vision routing preference picks gui_verification over generic candidates
            cat_path = root / "cat.json"
            cat_path.write_text(
                json.dumps({
                    "routing_preferences": {
                        "review": ["codex-sol"],
                        "gui_verification": ["codex-terra", "agy-neon-high"],
                    },
                    "profiles": [
                        {
                            "id": "opencode-deepseek",
                            "executor": "opencode",
                            "model": "opencode/deepseek-v4.1-flash-free",
                            "effort": "default",
                            "environment": "local",
                            "quota_group": "opencode-free",
                            "availability": "available",
                        },
                        {
                            "id": "codex-terra",
                            "executor": "codex",
                            "model": "gpt-6.1-terra",
                            "effort": "high",
                            "environment": "local",
                            "quota_group": "chatgpt-primary",
                            "availability": "available",
                        },
                    ],
                }),
                encoding="utf-8",
            )
            ctx = {
                "resolved_catalog_path": str(cat_path),
                "candidates": [{
                    "id": "opencode-deepseek",
                    "executor": "opencode",
                    "model": "opencode/deepseek-v4.1-flash-free",
                    "effort": "default",
                    "environment": "local",
                    "quota_group": "opencode-free",
                }],
                "blocked_quota_groups": [],
                "disabled_profiles": [],
            }
            picked = sm._pick_verifier_candidate(ctx, {"role": "gui-background", "strategy": "gui-background"})
            self.assertIsNotNone(picked)
            self.assertEqual(picked["id"], "codex-terra")

    def test_background_manifest_error_leaves_background_incomplete_and_does_not_skip_live(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.verifiers.gui import _run_gui_verify, skip_live_after_background

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = "a" * 40
            plan = root / "plan.json"
            shot = root / "runs" / "r-bg" / "reports" / "gui-artifacts" / "gui-background" / "ok.png"
            tier = root / "runs" / "r-bg" / "reports" / "gui-gui-background-acceptance-results.json"
            bound = {
                "schema_version": 1, "project_id": "p", "plan_id": "pl", "task_id": "t",
                "revision": sha, "artifact_id": "sha256:" + "1" * 64,
                "cases": [{"id": "open", "owner": "omb-runner-gui", "mode": "headless_interaction", "required": True}],
            }
            plan.write_text(json.dumps(bound), encoding="utf-8")
            run = dict(run_id="r-bg", task_id="t", current_sha=sha, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=root)
            _, ctx = self._deliver_ctx()
            ctx.update(acceptance_plan_path=str(plan))
            cand = {"id": "fake", "executor": "codex", "model": "m", "effort": None, "quota_group": "q"}
            backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=root / "audit"),
                build_tool_instructions=lambda *a, **k: "tools",
                audit_trace=lambda session: SimpleNamespace(
                    policy_violations=(), total_calls=1, observation_calls=1, action_calls=0, raw_events=(),
                ),
            )

            def fake_cli(request, config):
                shot.parent.mkdir(parents=True, exist_ok=True)
                shot.write_bytes(b"png")
                tier.parent.mkdir(parents=True, exist_ok=True)
                tier.write_text(json.dumps({
                    **bound,
                    "cases": [{
                        "id": "open", "owner": "omb-runner-gui", "mode": "headless_interaction",
                        "revision": sha, "artifact_id": bound["artifact_id"], "status": "passed",
                        "evidence": [str(shot)], "contract_sha256": "c" * 64,
                    }],
                }), encoding="utf-8")
                return CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None, stderr_log_path=None,
                    error_detail=None, retry_after_sec=None,
                    structured_output={"verdict": "pass", "checked_sha": sha, "evidence": [str(shot)]},
                )

            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_gui_plan_source", return_value=plan), \
                    patch.object(verifiers, "_prepare_bound_acceptance_plan", return_value=(plan, bound, {"open": "c" * 64}, None)), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                    patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers.integrations, "acceptance_check", return_value=(0, {"status": "ok"}, "")), \
                    patch.object(verifiers, "run_cli", side_effect=fake_cli), \
                    patch("omb_runner.verifiers.gui._write_gui_capture_manifest", side_effect=OSError("disk full")):
                _, outcome, _ = _run_gui_verify(
                    None, cfg, run, ctx, dict(role="gui-background", strategy="gui-background", required=False),
                    pick_candidate_fn=lambda *_: cand, next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                )

            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["gui-background"]["verdict"], "unverified")
            self.assertFalse(ctx.get("gui_background_completed"))
            self.assertEqual(ctx.get("gui_passed_cases") or {}, {})
            self.assertIsNone(ctx.get("gui_background_results_path"))
            self.assertFalse(skip_live_after_background(
                ctx, dict(role="gui-live", strategy="gui-live", required=False), current_sha=sha,
            ))

    def test_gui_live_handoff_matches_reuse_background_cases_policy(self):
        from unittest.mock import patch
        from omb_runner.preflight import verifier_scope_id
        from omb_runner.verifiers.gui import _run_gui_verify

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, base_ctx = self._deliver_ctx()
            sha = base_ctx["merge_candidate"]["candidate_sha"]
            passed_row = {
                "id": "open", "owner": "omb-runner-gui", "mode": "headless_interaction",
                "revision": sha, "artifact_id": "sha256:" + "1" * 64, "status": "passed",
                "contract_sha256": "c" * 64,
            }
            valid_results = root / "bg-results.json"
            valid_results.write_text(json.dumps({"revision": sha, "cases": [passed_row]}), encoding="utf-8")
            run = dict(run_id="r-handoff", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=root)
            handoff_path = root / "runs" / "r-handoff" / "reports" / "gui-live-handoff.json"

            for label, spec, bg_path, expected_passed, expected_deferred in (
                (
                    "required_merge_live",
                    dict(role="gui-live", strategy="gui-live", required=True),
                    str(valid_results),
                    [],
                    [],
                ),
                (
                    "optional_live_missing_results",
                    dict(role="gui-live", strategy="gui-live", required=False),
                    str(root / "missing.json"),
                    [],
                    [],
                ),
                (
                    "optional_live_valid_results",
                    dict(role="gui-live", strategy="gui-live", required=False),
                    str(valid_results),
                    ["open"],
                    ["live-case"],
                ),
            ):
                with self.subTest(case=label), patch.object(repo_profile, "load_run_profile", return_value={}):
                    ctx = dict(
                        base_ctx,
                        live_gui_authorized=False,
                        gui_background_completed=True,
                        gui_background_role="gui-background",
                        gui_background_scope=verifier_scope_id(base_ctx),
                        gui_background_results_path=bg_path,
                        gui_passed_cases={"open": passed_row},
                        gui_deferred_cases=["live-case"],
                        verification_results={
                            "gui-background": {
                                "verdict": "pass",
                                "checked_sha": sha,
                                "verifier_scope": verifier_scope_id(base_ctx),
                            },
                        },
                    )
                    res = _run_gui_verify(
                        None, cfg, run, ctx, spec,
                        pick_candidate_fn=None, next_attempt_fn=None, now_fn=lambda: 100,
                    )
                    self.assertEqual(res, ([], "paused_approval", "awaiting_live_gui_authorization"))
                    handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
                    self.assertEqual(handoff["passed_background_cases"], expected_passed)
                    self.assertEqual(handoff["deferred_cases"], expected_deferred)

    def test_external_gui_checks_only_the_bounded_results_snapshot(self):
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.verifiers.gui import _MAX_GUI_RESULTS_BYTES

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = dict(run_id="external", task_id="review", current_sha="a" * 40, repo_root=tmp)
            config = cfg_mod.RunnerConfig(state_dir=root / "state")
            spec = dict(role="gui-external")
            plan = root / "plan.json"
            plan.touch()
            submitted = root / "results.json"
            valid = json.dumps({"revision": run["current_sha"]}).encode()
            for fixture, expected in (
                ("symlink", "acceptance_results_unreadable"),
                ("oversize", "acceptance_results_unreadable"),
                ("wrong_sha", "acceptance_results_revision_mismatch"),
                ("valid", None),
            ):
                with self.subTest(fixture=fixture):
                    submitted.unlink(missing_ok=True)
                    if fixture == "symlink":
                        target = root / "target.json"
                        target.write_bytes(valid)
                        submitted.symlink_to(target)
                    elif fixture == "oversize":
                        with submitted.open("wb") as stream:
                            stream.truncate(_MAX_GUI_RESULTS_BYTES + 1)
                    else:
                        submitted.write_bytes(valid if fixture == "valid" else b'{"revision":"old"}')
                    ctx = {"acceptance_plan_path": str(plan), "acceptance_results_path": str(submitted),
                           "gui_results_submitted": True}

                    def check(_config, _plan, snapshot):
                        submitted.write_bytes(b"replaced before checker")
                        self.assertEqual(Path(snapshot).read_bytes(), valid)
                        return 0, {"status": "ok"}, ""

                    with patch.object(verifiers.integrations, "acceptance_check", side_effect=check) as checker:
                        self.assertEqual(verifiers._run_gui_external(config, run, ctx, spec), ([], "done", None))
                    result = ctx["verification_results"]["gui-external"]
                    self.assertEqual(result["evidence"], [str(submitted)])
                    if expected:
                        self.assertEqual(result["findings"], [expected])
                        checker.assert_not_called()
                    else:
                        self.assertEqual(result["verdict"], "pass")
                        checker.assert_called_once()
                        self.assertFalse(Path(checker.call_args.args[2]).exists())

    def test_gating_rechecks_external_gui_results_against_candidate(self):
        from unittest.mock import patch
        from omb_runner import integrations, merge_comparison

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            sha = _init_git_repo(repo)
            config = cfg_mod.RunnerConfig(state_dir=root / "state")
            plan = root / "plan.json"
            plan.touch()
            valid = root / "valid.json"
            valid.write_text(json.dumps({"revision": sha}), encoding="utf-8")
            wrong_revision = root / "wrong-revision.json"
            wrong_revision.write_text(json.dumps({"revision": "0" * 40}), encoding="utf-8")
            symlink = root / "symlink.json"
            symlink.symlink_to(valid)

            with contextlib.closing(store.connect(config.state_dir / "runner.sqlite3")) as conn:
                for merge in (False, True):
                    submissions = [(valid, None), (wrong_revision, "acceptance_results_revision_mismatch"),
                                   (symlink, "acceptance_results_unreadable")]
                    role = "gui-external"
                    spec = {"role": role, "strategy": role, "required": not merge}
                    if merge:
                        policy = {"version": 1, "merge_review_profile": "fixture", "stages": {
                            "slice": {}, "pr": {},
                            "merge": {"verifiers": [spec], "test_commands": ["test -f src/app.py"]},
                        }}
                        (repo / ".omb-runner.json").write_text(json.dumps({"verification_policy": policy}))
                        subprocess.run(["git", "add", ".omb-runner.json"], cwd=repo, check=True)
                        subprocess.run(["git", "commit", "-qm", "merge policy"], cwd=repo, check=True)
                        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
                        profile = repo_profile.load_merge_policy_profile(repo, sha)
                        valid.write_text(json.dumps({"revision": sha}), encoding="utf-8")
                        submissions.append((valid, "stale_merge_review"))
                    for submission, error in submissions:
                        with self.subTest(merge=merge, submission=submission.name):
                            stale = error == "stale_merge_review"
                            run_id = f"external-{merge}-{submission.stem}-{stale}"
                            ctx = {
                                "task_snapshot": {"task_id": "review", "write_paths": [], "acceptance": ["GUI"]},
                                "acceptance_plan_path": str(plan),
                                "acceptance_results_path": str(submission),
                                "verification_specs": [spec],
                                "verification_results": {role: {"verdict": "pass", "checked_sha": sha}},
                            }
                            if merge:
                                ctx["merge_candidate"] = {
                                    "base_sha": sha, "candidate_sha": sha,
                                    "merge_findings_version": sm.MERGE_FINDINGS_VERSION,
                                }
                                ctx["verification_repo_profile"] = {}
                                if not stale:
                                    ctx["merge_candidate"].update(
                                        policy_version=1, policy_sha256=merge_comparison.policy_digest(profile),
                                    )
                                    ctx.update(verification_repo_profile=profile, verification_policy=policy,
                                               verification_plan={"stage": "merge"}, explicit_verification_specs=[])
                            store.create_run(conn, run_id=run_id, task_id="review", plan_id="plan",
                                             repo_root=str(repo), base_sha=sha, context=ctx, max_retries=0)
                            if merge and not stale:
                                with store.transaction(conn):
                                    conn.execute("UPDATE runs SET state='VERIFYING' WHERE run_id=?", (run_id,))
                                row = store.load_run(conn, run_id)
                                checked = sm._verification_preflight(conn, config, row, row["context"], lambda: 99)
                                self.assertEqual(checked["state"], "VERIFYING")
                            with store.transaction(conn):
                                conn.execute("UPDATE runs SET state='GATING' WHERE run_id=?", (run_id,))
                            row = store.load_run(conn, run_id)

                            with patch.object(integrations, "acceptance_check",
                                              return_value=(0, {"status": "ok"}, "")) as checker:
                                result = sm._handle_gating(conn, config, row, lambda: 100)
                            if stale:
                                checker.assert_called_once()
                                self.assertEqual(result["state"], "BLOCKED")
                                self.assertEqual(store.list_transition_events(conn, run_id)[-1]["reason"], error)
                                self.assertIsNone(result["context"]["gate_summary"])
                                continue
                            checks = result["context"]["gate_summary"]["checks"]
                            if error:
                                self.assertEqual(result["state"], "BLOCKED")
                                self.assertEqual(checks["acceptance_check"], {"error": error})
                                checker.assert_not_called()
                            else:
                                self.assertEqual(result["state"], "DONE")
                                checker.assert_called_once()
                                self.assertNotEqual(checker.call_args.args[2], str(submission))

    def test_live_plan_mismatch_is_not_skipped_or_reused_from_background_plan(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.verifiers.gui import _run_gui_verify, reuse_background_cases, skip_live_after_background

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, ctx = self._deliver_ctx()
            # GUI dispatch is a local review. Publishing always requires
            # independent GUI evidence and has a separate repository record.
            ctx["deliver_mode"] = False
            ctx["task_snapshot"]["task_id"] = sm.BRANCH_REVIEW_TASK_ID
            from test_gui_plan_handoff import _candidate_git_repo
            candidate_repo, base_sha, sha = _candidate_git_repo(root)
            ctx["merge_candidate"].update(candidate_sha=sha, base_sha=base_sha)
            run = dict(run_id="plan-mismatch", task_id="deliver-pr-38", current_sha=sha, repo_root=str(candidate_repo))
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state")
            reports = cfg.state_dir / "runs" / run["run_id"] / "reports"

            def write_plan(name, case_id, feature_id, plan_id):
                path = root / name
                path.write_text(json.dumps({
                    "schema_version": 1, "project_id": "gui-proj", "plan_id": plan_id,
                    "task_id": f"task-{case_id}", "stage": "design", "target_surface": "native",
                    "features": [{"id": feature_id, "required_modes": ["native_interaction"]}],
                    "cases": [{
                        "id": case_id, "feature_id": feature_id, "task_ref": "deliver-pr-38",
                        "role": "tester", "mode": "native_interaction",
                        "preconditions": ["App installed"], "steps": [f"Open {case_id}"],
                        "expected": [f"Show {case_id}"],
                    }],
                }), encoding="utf-8")
                return path

            plan_a = write_plan("plan-a.json", "open", "app-a", "acc-open")
            plan_b = write_plan("plan-b.json", "close", "app-b", "acc-close")
            background = dict(role="gui-background", strategy="gui-background", required=False,
                              acceptance_plan_path=str(plan_a))
            live = dict(role="gui-live", strategy="gui-live", required=False, only_unresolved=True,
                        resources=[gui_backends.LIVE_GUI_FOCUS_RESOURCE])
            gui_cfg = {"acceptance_plan_path": str(plan_b)}
            calls = []
            backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=root / "audit"),
                build_tool_instructions=lambda *a, **k: "tools",
                audit_trace=lambda session: SimpleNamespace(
                    policy_violations=(), total_calls=1, observation_calls=1, action_calls=0, raw_events=(),
                ),
            )
            cand = {"id": "fake", "executor": "codex", "model": "m", "quota_group": "q"}

            def fake_cli(request, config):
                calls.append(request)
                role = request.step_name.rsplit(":", 1)[-1]
                bound_path = Path(re.search(r"Bound plan JSON path: `([^`]+)`", request.prompt)[1])
                bound = json.loads(bound_path.read_text(encoding="utf-8"))
                contract = re.search(r"contract_sha256='([a-f0-9]{64})'", request.prompt)[1]
                case = bound["cases"][0]
                shot = reports / "gui-artifacts" / role / f"{case['id']}.png"
                shot.parent.mkdir(parents=True, exist_ok=True)
                shot.write_bytes(b"png")
                results_path = Path(re.search(r"Write your acceptance results JSON to: `([^`]+)`", request.prompt)[1])
                payload = {k: bound[k] for k in (
                    "schema_version", "project_id", "plan_id", "task_id", "revision", "artifact_id",
                )}
                payload["cases"] = [dict(
                    id=case["id"], owner=case["owner"], mode=case["mode"], revision=sha,
                    artifact_id=bound["artifact_id"], status="passed",
                    assignment_ref="assignment", result_ref=role,
                    observed_at="2026-12-06T20:47:00+09:00", observed="shown",
                    evidence=[shot.name], contract_sha256=contract,
                )]
                results_path.write_text(json.dumps(payload), encoding="utf-8")
                return CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None, stderr_log_path=None,
                    error_detail=None, retry_after_sec=None,
                    structured_output={"verdict": "pass", "checked_sha": sha,
                                       "findings": [], "evidence": [str(shot)],
                                       "unverified_items": [], "next_action": None},
                )

            with patch.object(repo_profile, "load_run_profile", return_value={"gui_test": gui_cfg}), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                    patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "run_cli", side_effect=fake_cli):
                _, outcome, _ = _run_gui_verify(
                    None, cfg, run, ctx, background, pick_candidate_fn=lambda *_: cand,
                    next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                )
                self.assertEqual(outcome, "done")
                self.assertEqual(ctx["verification_results"]["gui-background"]["verdict"], "pass")
                self.assertFalse(skip_live_after_background(ctx, live, current_sha=sha, gui_cfg=gui_cfg))
                self.assertFalse(reuse_background_cases(ctx, live, current_sha=sha, gui_cfg=gui_cfg))
                self.assertTrue(skip_live_after_background(ctx, live, current_sha=sha, gui_cfg={}))
                explicit_live = {**live, "acceptance_plan_path": str(plan_b)}
                background_default = {"acceptance_plan_path": str(plan_a)}
                self.assertFalse(skip_live_after_background(
                    ctx, explicit_live, current_sha=sha, gui_cfg=background_default,
                ))
                self.assertFalse(reuse_background_cases(
                    ctx, explicit_live, current_sha=sha, gui_cfg=background_default,
                ))
                for invalid in ("../outside.json", "subdir/../plan-a.json"):
                    with self.subTest(invalid_plan=invalid):
                        invalid_live = {**live, "acceptance_plan_path": invalid}
                        self.assertFalse(skip_live_after_background(
                            ctx, invalid_live, current_sha=sha, repo_root=root, gui_cfg=gui_cfg,
                        ))
                        self.assertFalse(reuse_background_cases(
                            ctx, invalid_live, current_sha=sha, repo_root=root, gui_cfg=gui_cfg,
                        ))
                        live_ctx = {**ctx, "live_gui_authorized": True, "_gui_live_lease_held": True}
                        before = len(calls)
                        _, outcome, _ = _run_gui_verify(
                            None, cfg, run, live_ctx, invalid_live, pick_candidate_fn=lambda *_: cand,
                            next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                        )
                        self.assertEqual(outcome, "done")
                        result = live_ctx["verification_results"]["gui-live"]
                        self.assertEqual(result["verdict"], "blocked")
                        self.assertEqual(result["findings"], [f"acceptance_plan_invalid_path:{invalid}"])
                        self.assertEqual(len(calls), before)
                ctx.update(live_gui_authorized=True, verification_specs=[background, live],
                           verification_preflight_invalidated=True)
                ctx["merge_candidate"]["merge_findings_version"] = sm.MERGE_FINDINGS_VERSION
                for race in (False, True):
                    # During the race, every dispatcher check sees the old
                    # default and every verifier check sees the new default.
                    dispatch_config = (
                        patch.object(sm, "load_gui_config", return_value={"acceptance_plan_path": str(plan_a)})
                        if race else contextlib.nullcontext()
                    )
                    with self.subTest(plan_changed_between_reads=race), \
                            contextlib.closing(store.connect(root / f"runner-{race}.sqlite3")) as conn, \
                            dispatch_config, \
                            patch.object(sm, "_pick_verifier_candidate", return_value=cand), \
                            patch.object(store, "acquire_leases", wraps=store.acquire_leases) as acquire:
                        store.create_run(conn, run_id=run["run_id"], task_id=run["task_id"], plan_id="plan",
                                         repo_root=str(candidate_repo), base_sha=sha, context=ctx)
                        with store.transaction(conn):
                            conn.execute("UPDATE runs SET state='VERIFYING' WHERE run_id=?", (run["run_id"],))
                        before = len(calls)
                        row = store.load_run(conn, run["run_id"])
                        result = sm._handle_verifying(conn, cfg, row, lambda: 100)
                        if race:
                            self.assertEqual(result["state"], "VERIFYING")
                            acquire.assert_not_called()
                            self.assertEqual(len(calls), before)
                            result = sm._handle_verifying(conn, cfg, result, lambda: 101)
                        self.assertEqual(result["state"], "GATING")
                        acquire.assert_called_once()
                        self.assertIn(f"res:{gui_backends.LIVE_GUI_FOCUS_RESOURCE}",
                                      acquire.call_args.kwargs["resource_keys"])
                        self.assertEqual(len(calls), before + 1)
                        self.assertIn("plan_id='acc-close'", calls[-1].prompt)
                        self.assertIn("Cases YOU MUST verify in this `live` pass: close", calls[-1].prompt)
                        self.assertNotIn("Cases YOU MUST verify in this `live` pass: open", calls[-1].prompt)
                        live_result = result["context"]["verification_results"]["gui-live"]
                        self.assertEqual(live_result["verdict"], "pass", live_result)
                        self.assertIn("close", " ".join(live_result["evidence"]) + " " + json.dumps(live_result))

                with self.subTest(regression="same source path edited before retry"):
                    plan_a.write_bytes(plan_b.read_bytes())
                    matching_live = {**live, "acceptance_plan_path": str(plan_a)}
                    self.assertFalse(skip_live_after_background(ctx, matching_live, current_sha=sha))
                    _, outcome, _ = _run_gui_verify(
                        None, cfg, run, ctx, background, pick_candidate_fn=lambda *_: cand,
                        next_attempt_fn=lambda *_: 2, now_fn=lambda: 101,
                    )
                    self.assertEqual(outcome, "done")
                    self.assertIn("plan_id='acc-close'", calls[-1].prompt)
                    self.assertEqual(list(ctx["gui_passed_cases"]), ["close"])
                    self.assertTrue(skip_live_after_background(ctx, matching_live, current_sha=sha))
                    self.assertTrue(skip_live_after_background(ctx, live, current_sha=sha))

                with self.subTest(regression="unreadable source cannot use the saved binding"):
                    plan_a.unlink()
                    self.assertFalse(skip_live_after_background(ctx, matching_live, current_sha=sha))
                    self.assertFalse(skip_live_after_background(ctx, live, current_sha=sha))
                    before = len(calls)
                    _, outcome, _ = _run_gui_verify(
                        None, cfg, run, ctx, background, pick_candidate_fn=lambda *_: cand,
                        next_attempt_fn=lambda *_: 3, now_fn=lambda: 102,
                    )
                    self.assertEqual(outcome, "done")
                    self.assertEqual(ctx["verification_results"]["gui-background"]["verdict"], "blocked")
                    self.assertEqual(len(calls), before)

    def test_gui_acceptance_results_reader_enforces_shared_size_limit(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.verifiers import gui as gui_mod
        from omb_runner.verifiers.gui import _run_gui_verify

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = "a" * 40
            plan = _make_design_acceptance_plan(root, [{
                "id": "open", "feature_id": "app", "task_ref": "deliver-pr-38",
                "role": "tester", "mode": "native_interaction",
                "preconditions": ["App installed"], "steps": ["Open"], "expected": ["Shown"],
            }], [{"id": "app", "required_modes": ["native_interaction"]}])
            run = dict(run_id="oversized-results", task_id="deliver-pr-38", current_sha=sha, repo_root=tmp)
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state")
            reports = cfg.state_dir / "runs" / run["run_id"] / "reports"
            ctx = {"task_snapshot": {"task_id": "deliver-pr-38", "title": "PR #38", "goal": "g",
                                     "acceptance": []},
                   "acceptance_plan_path": str(plan)}
            backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=root / "audit"),
                build_tool_instructions=lambda *a, **k: "tools",
                audit_trace=lambda session: SimpleNamespace(
                    policy_violations=(), total_calls=1, observation_calls=1, action_calls=0, raw_events=(),
                ),
            )

            def fake_cli(request, config):
                bound = json.loads(Path(re.search(
                    r"Bound plan JSON path: `([^`]+)`", request.prompt,
                )[1]).read_text(encoding="utf-8"))
                contract = re.search(r"contract_sha256='([a-f0-9]{64})'", request.prompt)[1]
                shot = reports / "gui-artifacts" / "gui-background" / "open.png"
                shot.parent.mkdir(parents=True, exist_ok=True)
                shot.write_bytes(b"png")
                results_path = Path(re.search(
                    r"Write your acceptance results JSON to: `([^`]+)`", request.prompt,
                )[1])
                payload = {k: bound[k] for k in (
                    "schema_version", "project_id", "plan_id", "task_id", "revision", "artifact_id",
                )}
                payload["cases"] = [dict(
                    id="open", owner=bound["cases"][0]["owner"], mode=bound["cases"][0]["mode"],
                    revision=sha, artifact_id=bound["artifact_id"], status="passed",
                    assignment_ref="assignment", result_ref="background",
                    observed_at="2026-12-06T20:47:00+09:00", observed="shown",
                    evidence=[shot.name], contract_sha256=contract,
                )]
                # Valid JSON with trailing whitespace must still be rejected when over the shared limit.
                with results_path.open("w", encoding="utf-8") as fh:
                    fh.write(json.dumps(payload))
                    fh.write(" " * (gui_mod._MAX_GUI_RESULTS_BYTES + 1 - len(json.dumps(payload))))
                return CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None, stderr_log_path=None,
                    error_detail=None, retry_after_sec=None,
                    structured_output={"verdict": "pass", "checked_sha": sha,
                                       "findings": [], "evidence": [str(shot)],
                                       "unverified_items": [], "next_action": None},
                )

            cand = {"id": "fake", "executor": "codex", "model": "m", "quota_group": "q"}
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                    patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "run_cli", side_effect=fake_cli):
                _, outcome, _ = _run_gui_verify(
                    None, cfg, run, ctx, dict(role="gui-background", strategy="gui-background", required=False),
                    pick_candidate_fn=lambda *_: cand, next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                )
            self.assertEqual(outcome, "done")
            result = ctx["verification_results"]["gui-background"]
            self.assertEqual(result["verdict"], "unverified", result)
            self.assertTrue(any("gui_acceptance_results_invalid_json" in f for f in result["findings"]))

    def test_merge_gui_runner_report_reader_enforces_shared_size_limit(self):
        import hashlib
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import merge_gui
        from omb_runner.verifiers.gui import capture_digest

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            repo = root / "repo"
            repo.mkdir()
            cfg = cfg_mod.RunnerConfig(state_dir=state)
            sha = "a" * 40
            base = "b" * 40
            role = "gui-background"
            source = "source-run"
            run_root = state.resolve() / "runs" / source
            (run_root / "logs").mkdir(parents=True)
            artifacts = run_root / "reports" / "gui-artifacts" / role
            artifacts.mkdir(parents=True)
            report = run_root / "reports" / f"gui-{role}-acceptance-results.json"
            report_text = json.dumps({"revision": sha, "cases": []}) + " " * (
                merge_gui._MAX_GUI_RESULTS_BYTES + 1
            )
            report.write_text(report_text, encoding="utf-8")
            trace = run_root / "logs" / f"gui-{role}-attempt-1.audit.jsonl"
            trace.write_bytes(b"{}\n")
            artifact = "sha256:" + "1" * 64
            folder = state.resolve() / "merge-gui" / sha / role
            folder.mkdir(parents=True)
            (folder / "source-run-id").write_text(source, encoding="utf-8")
            plan = {"target_surface": "native", "artifact_id": artifact, "cases": []}
            receipt = {
                "target_surface": "native", "artifact_id": artifact, "attempt": 1,
                "results_sha256": hashlib.sha256(report_text.encode("utf-8")).hexdigest(),
                "trace_sha256": hashlib.sha256(b"{}\n").hexdigest(),
                "captures_sha256": capture_digest([], artifacts),
            }
            run = {
                "state": "DONE", "current_sha": sha,
                "context": {
                    "review_only": True, "merge_candidate": None, "dry_run": False,
                    "review_base_sha": base, "canonical_repo_root": str(repo.resolve()),
                    "gate_summary": {"passed": True, "checks": {"repo_status": {"dirty": False, "head": sha}}},
                    "verification_results": {role: {
                        "verdict": "pass", "checked_sha": sha, "unverified_items": [],
                        "gui_receipt": receipt,
                    }},
                    "verification_specs": [{"role": role, "strategy": role, "required": True}],
                },
            }
            attempt = {
                "step_name": "verify:gui-background", "attempt": 1, "status": "ok", "exit_code": 0,
                "profile_id": "prof", "finished_at": 100,
            }
            with patch.object(merge_gui.store, "load_run", return_value=run), \
                    patch.object(merge_gui.store, "list_step_attempts", return_value=[attempt]), \
                    patch.object(merge_gui.repo_profile, "resolve_canonical_repo_root",
                                 return_value=str(repo.resolve())), \
                    patch.object(merge_gui.gui_backends, "trace_supports_receipt", return_value=True):
                with self.assertRaises(ValueError) as cm:
                    merge_gui._runner_report(
                        None, cfg, str(repo),
                        {"candidate_sha": sha, "base_sha": base},
                        {"runner_gui_profile": "prof"}, folder, plan,
                    )
            self.assertIn("gui_results_unreadable", str(cm.exception))

    def test_unbounded_capture_reads_are_rejected_and_skipped_on_policy_failure(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import verifiers
        from omb_runner.adapters import CliResult
        from omb_runner.verifiers import gui as gui_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifacts = root / "runs" / "r-cap" / "reports" / "gui-artifacts" / "gui-background"
            artifacts.mkdir(parents=True)
            big = artifacts / "huge.png"
            # Sparse file larger than the limit: stat reports > limit without consuming disk.
            with big.open("wb") as fh:
                fh.seek(gui_mod._MAX_GUI_IMAGE_BYTES + 1024)
                fh.write(b"\x01")
            sha = "a" * 40
            run = dict(run_id="r-cap", task_id="t", current_sha=sha, repo_root=tmp)
            ctx = dict(task_snapshot={})

            self.assertEqual(gui_mod._snapshot_gui_screenshots(artifacts), {})
            self.assertEqual(gui_mod._changed_gui_screenshots(artifacts, {}), [])
            with self.assertRaises(OSError):
                gui_mod._write_gui_capture_manifest(artifacts, run, ctx, [str(big)])
            self.assertIsNone(
                gui_mod.capture_digest([{"status": "passed", "mode": "web_visual", "evidence": ["huge.png"]}], artifacts)
            )
            # Prove that all identity and digest checks pass before varying only the size.
            role = artifacts.name
            verified = dict(ctx, verification_results={
                role: dict(role=role, verdict="pass", checked_sha=sha),
            })
            small = artifacts / "valid.png"
            small.write_bytes(b"example")
            gui_mod._write_gui_capture_manifest(artifacts, run, verified, [str(small)])
            reports = artifacts.parents[1]
            self.assertEqual(gui_mod._discover_scoped_gui_screenshots(reports, run=run, ctx=verified),
                             [str(small.resolve())])
            manifest = artifacts / gui_mod._GUI_CAPTURE_MANIFEST
            data = json.loads(manifest.read_bytes())
            data["captures"][small.name]["size"] = gui_mod._MAX_GUI_IMAGE_BYTES + 1
            manifest.write_text(json.dumps(data), encoding="utf-8")
            with patch.object(gui_mod, "_hash_regular_file_bounded",
                              side_effect=AssertionError("oversized metadata should be rejected before hashing")):
                self.assertEqual(gui_mod._discover_scoped_gui_screenshots(reports, run=run, ctx=verified), [])

            # Policy violation runs before _changed_gui_screenshots scan.
            cfg = cfg_mod.RunnerConfig(state_dir=root)
            cand = {"id": "fake", "executor": "codex", "model": "m", "effort": None, "quota_group": "q"}
            backend = SimpleNamespace(
                name="fake",
                prepare_session=lambda *a, **k: SimpleNamespace(env_overrides=(), audit_log_path=root / "audit"),
                build_tool_instructions=lambda *a, **k: "tools",
                audit_trace=lambda session: SimpleNamespace(
                    policy_violations=("forbidden_cmd",), total_calls=1, observation_calls=1, action_calls=0, raw_events=(),
                ),
            )
            cli_ok = CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None, stderr_log_path=None,
                error_detail=None, retry_after_sec=None,
                structured_output={"verdict": "pass", "checked_sha": sha, "evidence": []},
            )
            with patch.object(repo_profile, "load_run_profile", return_value={}), \
                    patch.object(verifiers, "_resolve_gui_plan_source", return_value=None), \
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(backend, None, None)), \
                    patch.object(gui_backends, "probe_frontmost_app", return_value=None), \
                    patch.object(verifiers, "_snapshot_worktree_files", return_value={}), \
                    patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}), \
                    patch.object(verifiers, "run_cli", return_value=cli_ok), \
                    patch.object(gui_mod, "_changed_gui_screenshots", side_effect=AssertionError("must not scan on policy failure")):
                _, outcome, _ = gui_mod._run_gui_verify(
                    None, cfg, run, ctx, dict(role="gui-background", strategy="gui-background"),
                    pick_candidate_fn=lambda *_: cand, next_attempt_fn=lambda *_: 1, now_fn=lambda: 100,
                )
            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["gui-background"]["verdict"], "unverified")


class GuiVerifiersE2ETest(IsolatedRunnerTestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, dict]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(argv, now_fn=lambda: 1000)
        return code, json.loads(buf.getvalue())

    def _build_mock_agy(self, root: Path, *, mode_script: str) -> str:
        return _write_exec(
            root / "mock-agy",
            f"""
import json, os, re, subprocess, sys
from pathlib import Path

prompt = ""
for a in sys.argv[1:]:
    if a.startswith("--print="):
        prompt = a[len("--print="):]

# Worker step (not GUI verifier)
if "You are the independent GUI Verifier" not in prompt:
    p = Path("src/app.py")
    prev = p.read_text(encoding="utf-8") if p.exists() else ""
    p.write_text(prev + "# rev\\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "update app"], check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    print(json.dumps({{
        "conversation_id": "conv-w",
        "structured_output": {{
            "status": "completed",
            "changed_files": ["src/app.py"],
            "commit_sha": sha,
            "test_summary": "ok",
            "remaining_issues": [],
            "question": None,
        }},
    }}))
    raise SystemExit(0)

m_plan = re.search(r"Bound plan JSON path: `([^`]+)`", prompt)
m_out = re.search(r"Write your acceptance results JSON to: `([^`]+)`", prompt)
bound_plan_path = Path(m_plan.group(1))
results_out_path = Path(m_out.group(1))
bound_plan = json.loads(bound_plan_path.read_text(encoding="utf-8"))
contracts = dict(re.findall(r"- `([^`]+)` .*?contract_sha256='([0-9a-f]{{64}})'", prompt))
artifacts_dir = Path(os.environ["OMB_GUI_ARTIFACTS_DIR"])
gui_mode = os.environ["OMB_GUI_MODE"]
gui_backend = os.environ["OMB_GUI_BACKEND"]
cur_sha = bound_plan["revision"]
artifact_id = bound_plan["artifact_id"]

{mode_script}
""",
        )

    def _with_env(self, env_updates: dict[str, str]):
        old = {k: os.environ.get(k) for k in env_updates}
        os.environ.update(env_updates)

        @contextlib.contextmanager
        def _cm():
            try:
                yield
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

        return _cm()

    def test_gui_background_passes_and_rejects_fabricated_or_dirty_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)
            plan_path = _make_plan(root, repo)
            acc_design = _make_design_acceptance_plan(
                root,
                features=[{"id": "f1", "required_modes": ["native_interaction"]}],
                cases=[{
                    "id": "c-click",
                    "task_ref": "t1",
                    "feature_id": "f1",
                    "role": "native tester",
                    "mode": "native_interaction",
                    "required": True,
                    "preconditions": ["app ready"],
                    "steps": ["click main button"],
                    "expected": ["status updates"],
                }],
            )
            mock_ad = _make_mock_agent_desktop(root, granted=True)
            mock_cua_bad = _make_mock_cua_driver(root / "cua-missing", ready=False)

            # 1. Legitimate pass via auto fallback (cua unavailable -> agent-desktop headless)
            mock_agy_ok = self._build_mock_agy(
                root / "ok",
                mode_script="""
subprocess.run(["agent-desktop", "snapshot", "--app", "Demo", "-i"], check=True)
shot = artifacts_dir / "c-click.png"
subprocess.run(["agent-desktop", "screenshot", "--app", "Demo", str(shot)], check=True)
case = bound_plan["cases"][0]
results_out_path.write_text(json.dumps({
    "schema_version": 1,
    "project_id": bound_plan["project_id"],
    "plan_id": bound_plan["plan_id"],
    "task_id": bound_plan["task_id"],
    "revision": cur_sha,
    "artifact_id": artifact_id,
    "cases": [{
        "id": case["id"],
        "owner": case["owner"],
        "mode": case["mode"],
        "revision": cur_sha,
        "artifact_id": artifact_id,
        "status": "passed",
        "assignment_ref": "omb-bg-1",
        "result_ref": "omb-bg-res-1",
        "observed_at": "2026-12-06T20:45:00+09:00",
        "observed": "Button updated status text",
        "evidence": [str(shot)],
        "contract_sha256": contracts[case["id"]],
    }],
}), encoding="utf-8")
print(json.dumps({
    "conversation_id": "conv-bg-ok",
    "structured_output": {
        "role": "gui-background",
        "verdict": "pass",
        "findings": [],
        "checked_sha": cur_sha,
        "evidence": [str(shot)],
        "unverified_items": [],
        "next_action": None,
    },
}))
""",
            )
            sdir = root / "rstate"
            db_path = root / "runner.sqlite3"
            with self._with_env({
                "OMB_AGY_BIN": mock_agy_ok,
                "OMB_AGENT_DESKTOP_BIN": mock_ad,
                "OMB_CUA_DRIVER_BIN": mock_cua_bad,
            }):
                code, out = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--acceptance-plan", str(acc_design),
                    "--verify-gui-background", "--gui-backend", "auto",
                    "--gui-artifact-path", "app.bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-bg-ok",
                ])
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["state"], "DONE")
            vr = out["verification_results"]["gui-background"]
            self.assertEqual(vr["verdict"], "pass")
            self.assertEqual(vr["gui_backend"], "agent-desktop")
            rep_text = (sdir / "runs" / "run-bg-ok" / "reports" / "gui-gui-background-report.md").read_text(encoding="utf-8")
            self.assertIn("backend_fallback=cua->agent-desktop", rep_text)
            self.assertIn("acceptance_check_ok=True", rep_text)

            # 2. Fabricated pass (zero GUI calls) -> mechanically downgraded to unverified -> BLOCKED
            mock_agy_fake = self._build_mock_agy(
                root / "fake",
                mode_script="""
shot = artifacts_dir / "fake.png"
shot.write_bytes(b"\\x89PNG\\r\\n\\x1a\\nfake")
case = bound_plan["cases"][0]
results_out_path.write_text(json.dumps({
    "schema_version": 1,
    "project_id": bound_plan["project_id"],
    "plan_id": bound_plan["plan_id"],
    "task_id": bound_plan["task_id"],
    "revision": cur_sha,
    "artifact_id": artifact_id,
    "cases": [{
        "id": case["id"],
        "owner": case["owner"],
        "mode": case["mode"],
        "revision": cur_sha,
        "artifact_id": artifact_id,
        "status": "passed",
        "assignment_ref": "omb-bg-2",
        "result_ref": "omb-bg-res-2",
        "observed_at": "2026-12-06T20:45:00+09:00",
        "observed": "claimed without calling tool",
        "evidence": [str(shot)],
        "contract_sha256": contracts[case["id"]],
    }],
}), encoding="utf-8")
print(json.dumps({
    "conversation_id": "conv-bg-fake",
    "structured_output": {
        "role": "gui-background",
        "verdict": "pass",
        "findings": [],
        "checked_sha": cur_sha,
        "evidence": [str(shot)],
        "unverified_items": [],
        "next_action": None,
    },
}))
""",
            )
            with self._with_env({
                "OMB_AGY_BIN": mock_agy_fake,
                "OMB_AGENT_DESKTOP_BIN": mock_ad,
                "OMB_CUA_DRIVER_BIN": mock_cua_bad,
            }):
                c_f, r_f = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--acceptance-plan", str(acc_design),
                    "--verify-gui-background", "--gui-backend", "agent-desktop",
                    "--gui-artifact-path", "app.bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-bg-fake",
                ])
            self.assertEqual(c_f, 1, msg=r_f)
            self.assertEqual(r_f["state"], "BLOCKED")
            vr_f = r_f["verification_results"]["gui-background"]
            self.assertEqual(vr_f["verdict"], "unverified")
            self.assertTrue(any("gui_no_tool_calls_recorded" in x for x in vr_f["findings"]))

            # 3. Repo mutation during GUI test -> mechanically downgraded to unverified
            mock_agy_dirty = self._build_mock_agy(
                root / "dirty",
                mode_script="""
subprocess.run(["agent-desktop", "snapshot", "--app", "Demo", "-i"], check=True)
Path("src/app.py").write_text("# tampered by gui tester\\n", encoding="utf-8")
shot = artifacts_dir / "shot.png"
shot.write_bytes(b"\\x89PNG\\r\\n\\x1a\\nok")
case = bound_plan["cases"][0]
results_out_path.write_text(json.dumps({
    "schema_version": 1,
    "project_id": bound_plan["project_id"],
    "plan_id": bound_plan["plan_id"],
    "task_id": bound_plan["task_id"],
    "revision": cur_sha,
    "artifact_id": artifact_id,
    "cases": [{
        "id": case["id"],
        "owner": case["owner"],
        "mode": case["mode"],
        "revision": cur_sha,
        "artifact_id": artifact_id,
        "status": "passed",
        "assignment_ref": "omb-bg-3",
        "result_ref": "omb-bg-res-3",
        "observed_at": "2026-12-06T20:45:00+09:00",
        "observed": "ok",
        "evidence": [str(shot)],
        "contract_sha256": contracts[case["id"]],
    }],
}), encoding="utf-8")
print(json.dumps({
    "conversation_id": "conv-bg-dirty",
    "structured_output": {
        "role": "gui-background",
        "verdict": "pass",
        "findings": [],
        "checked_sha": cur_sha,
        "evidence": [str(shot)],
        "unverified_items": [],
        "next_action": None,
    },
}))
""",
            )
            with self._with_env({
                "OMB_AGY_BIN": mock_agy_dirty,
                "OMB_AGENT_DESKTOP_BIN": mock_ad,
            }):
                c_d, r_d = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--acceptance-plan", str(acc_design),
                    "--verify-gui-background", "--gui-backend", "agent-desktop",
                    "--gui-artifact-path", "app.bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-bg-dirty",
                ])
            self.assertEqual(c_d, 1, msg=r_d)
            vr_d = r_d["verification_results"]["gui-background"]
            self.assertEqual(vr_d["verdict"], "unverified")
            self.assertTrue(any("gui_tester_modified_repo" in x for x in vr_d["findings"]))

    def test_tiered_escalation_background_to_live_and_auto_skip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)
            plan_path = _make_plan(root, repo)
            acc_design = _make_design_acceptance_plan(
                root,
                features=[
                    {"id": "f-bg", "required_modes": ["native_interaction"]},
                    {"id": "f-live", "required_modes": ["native_visual"]},
                ],
                cases=[
                    {
                        "id": "c-bg",
                        "task_ref": "t1",
                        "feature_id": "f-bg",
                        "role": "native tester",
                        "mode": "native_interaction",
                        "required": True,
                        "preconditions": ["app ready"],
                        "steps": ["click sidebar item"],
                        "expected": ["pane updates"],
                    },
                    {
                        "id": "c-live",
                        "task_ref": "t1",
                        "feature_id": "f-live",
                        "role": "native tester",
                        "mode": "native_visual",
                        "required": True,
                        "preconditions": ["app ready"],
                        "steps": ["drag select text and verify live highlight"],
                        "expected": ["selection highlight rendered"],
                    },
                ],
            )
            mock_ad = _make_mock_agent_desktop(root, granted=True)
            mock_cua = _make_mock_cua_driver(root, ready=True)

            # Tiered run where background (CUA) passes c-bg and defers c-live -> gui-live pauses -> approves -> merges -> DONE
            mock_agy_tiered = self._build_mock_agy(
                root / "tiered",
                mode_script="""
by_id = {c["id"]: c for c in bound_plan["cases"]}
if gui_mode == "background":
    shot_bg = artifacts_dir / "c-bg.png"
    subprocess.run(["cua-driver", "call", "get_window_state", '{"pid": 42}', "--screenshot-out-file", str(shot_bg)], check=True)
    subprocess.run(["cua-driver", "call", "click", '{"pid": 42, "delivery_mode": "background"}'], check=True)
    results_out_path.write_text(json.dumps({
        "schema_version": 1,
        "project_id": bound_plan["project_id"],
        "plan_id": bound_plan["plan_id"],
        "task_id": bound_plan["task_id"],
        "revision": cur_sha,
        "artifact_id": artifact_id,
        "cases": [
            {
                "id": "c-bg",
                "owner": by_id["c-bg"]["owner"],
                "mode": by_id["c-bg"]["mode"],
                "revision": cur_sha,
                "artifact_id": artifact_id,
                "status": "passed",
                "assignment_ref": "bg-assign-1",
                "result_ref": "bg-res-1",
                "observed_at": "2026-12-06T20:46:00+09:00",
                "observed": "pane updated in virtual display",
                "evidence": [str(shot_bg)],
                "contract_sha256": contracts["c-bg"],
            },
            {
                "id": "c-live",
                "owner": by_id["c-live"]["owner"],
                "mode": by_id["c-live"]["mode"],
                "revision": cur_sha,
                "artifact_id": artifact_id,
                "status": "blocked",
                "blocker": {
                    "reason": "requires_headed_live_screen",
                    "owner": "gui-live",
                    "next_action": "verify live drag selection with agent-desktop --headed",
                },
            },
        ],
    }), encoding="utf-8")
    print(json.dumps({
        "conversation_id": "conv-bg",
        "structured_output": {
            "role": "gui-background",
            "verdict": "blocked",
            "findings": [],
            "checked_sha": cur_sha,
            "evidence": [str(shot_bg)],
            "unverified_items": ["c-live"],
            "next_action": "escalate c-live to gui-live",
        },
    }))
else:
    # Live mode: must ONLY test c-live (c-bg already passed in background!)
    assert "c-bg" in prompt and "already PASSED" in prompt
    shot_live = artifacts_dir / "c-live.png"
    subprocess.run(["agent-desktop", "--headed", "drag", "@s1:e1", "@s1:e2"], check=True)
    subprocess.run(["agent-desktop", "screenshot", "--app", "Demo", str(shot_live)], check=True)
    results_out_path.write_text(json.dumps({
        "schema_version": 1,
        "project_id": bound_plan["project_id"],
        "plan_id": bound_plan["plan_id"],
        "task_id": bound_plan["task_id"],
        "revision": cur_sha,
        "artifact_id": artifact_id,
        "cases": [{
            "id": "c-live",
            "owner": by_id["c-live"]["owner"],
            "mode": by_id["c-live"]["mode"],
            "revision": cur_sha,
            "artifact_id": artifact_id,
            "status": "passed",
            "assignment_ref": "live-assign-1",
            "result_ref": "live-res-1",
            "observed_at": "2026-12-06T20:47:00+09:00",
            "observed": "live selection highlight visible on Retina screen",
            "evidence": [str(shot_live)],
            "contract_sha256": contracts["c-live"],
        }],
    }), encoding="utf-8")
    print(json.dumps({
        "conversation_id": "conv-live",
        "structured_output": {
            "role": "gui-live",
            "verdict": "pass",
            "findings": [],
            "checked_sha": cur_sha,
            "evidence": [str(shot_live)],
            "unverified_items": [],
            "next_action": None,
        },
    }))
""",
            )
            sdir = root / "rstate"
            db_path = root / "runner.sqlite3"
            with self._with_env({
                "OMB_AGY_BIN": mock_agy_tiered,
                "OMB_AGENT_DESKTOP_BIN": mock_ad,
                "OMB_CUA_DRIVER_BIN": mock_cua,
            }):
                c1, r1 = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--acceptance-plan", str(acc_design),
                    "--verify-gui-background", "--verify-gui-live",
                    "--gui-artifact-path", "app.bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-tiered-1",
                ])
                self.assertEqual(c1, 11, msg=r1)
                self.assertEqual(r1["state"], "PAUSED_APPROVAL")
                self.assertEqual(r1["pause_reason"], "awaiting_live_gui_authorization")
                self.assertEqual(r1["verification_results"]["gui-background"]["verdict"], "pass")
                self.assertEqual(r1["verification_results"]["gui-background"]["gui_backend"], "cua")

                handoff = json.loads((sdir / "runs" / "run-tiered-1" / "reports" / "gui-live-handoff.json").read_text())
                self.assertEqual(handoff["deferred_cases"], ["c-live"])
                self.assertEqual(handoff["passed_background_cases"], ["c-bg"])

                c2, r2 = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "approve", "--run-id", "run-tiered-1", "--authorize-live-gui", "--run-now",
                ])
                self.assertEqual(c2, 0, msg=r2)
                self.assertEqual(r2["state"], "DONE")
                self.assertEqual(r2["verification_results"]["gui-live"]["verdict"], "pass")
                self.assertEqual(r2["verification_results"]["gui-live"]["gui_backend"], "agent-desktop")
                merged = json.loads((sdir / "runs" / "run-tiered-1" / "reports" / "acceptance-results.json").read_text())
                self.assertEqual([c["id"] for c in merged["cases"]], ["c-bg", "c-live"])
                self.assertTrue(all(c["status"] == "passed" for c in merged["cases"]))

            # Auto-skip test: if background passes BOTH cases, gui-live skips without pausing for live approval!
            mock_agy_all_bg = self._build_mock_agy(
                root / "allbg",
                mode_script="""
assert gui_mode == "background", "gui-live should have been auto-skipped!"
shot = artifacts_dir / "all-bg.png"
subprocess.run(["cua-driver", "call", "get_window_state", '{"pid": 99}', "--screenshot-out-file", str(shot)], check=True)
rows = []
for c in bound_plan["cases"]:
    rows.append({
        "id": c["id"],
        "owner": c["owner"],
        "mode": c["mode"],
        "revision": cur_sha,
        "artifact_id": artifact_id,
        "status": "passed",
        "assignment_ref": "bg-all",
        "result_ref": "bg-all-res",
        "observed_at": "2026-12-06T20:48:00+09:00",
        "observed": "verified cleanly in background virtual display",
        "evidence": [str(shot)],
        "contract_sha256": contracts[c["id"]],
    })
results_out_path.write_text(json.dumps({
    "schema_version": 1,
    "project_id": bound_plan["project_id"],
    "plan_id": bound_plan["plan_id"],
    "task_id": bound_plan["task_id"],
    "revision": cur_sha,
    "artifact_id": artifact_id,
    "cases": rows,
}), encoding="utf-8")
print(json.dumps({
    "conversation_id": "conv-allbg",
    "structured_output": {
        "role": "gui-background",
        "verdict": "pass",
        "findings": [],
        "checked_sha": cur_sha,
        "evidence": [str(shot)],
        "unverified_items": [],
        "next_action": None,
    },
}))
""",
            )
            with self._with_env({
                "OMB_AGY_BIN": mock_agy_all_bg,
                "OMB_AGENT_DESKTOP_BIN": mock_ad,
                "OMB_CUA_DRIVER_BIN": mock_cua,
            }):
                c_skip, r_skip = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--acceptance-plan", str(acc_design),
                    "--verify-gui-background", "--verify-gui-live",
                    "--gui-artifact-path", "app.bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-autoskip-1",
                ])
            self.assertEqual(c_skip, 0, msg=r_skip)
            self.assertEqual(r_skip["state"], "DONE")
            live_rep = (sdir / "runs" / "run-autoskip-1" / "reports" / "gui-gui-live-report.md").read_text(encoding="utf-8")
            self.assertIn("gui_status=skipped_all_passed_in_background", live_rep)

    def test_gui_live_enforces_foreground_focus_lease_conflict(self):
        self._check_foreground_conflict()

    def test_required_live_merge_after_background_respects_foreground_lock(self):
        from unittest.mock import patch
        from omb_runner.preflight import verifier_scope_id
        verify = sm.HANDLERS["VERIFYING"]
        can_skip = sm.verifiers.skip_live_after_background
        checked = []

        def with_background_pass(conn, config, run, now_fn):
            sha = run["current_sha"]
            original = run["context"]
            passed = dict(id="open", status="passed", owner="omb-runner-gui", mode="headless_interaction",
                          revision=sha, artifact_id="sha256:" + "1" * 64, contract_sha256="c" * 64)
            evidence = config.state_dir / "background.json"
            evidence.write_text(json.dumps(dict(revision=sha, cases=[passed])), encoding="utf-8")
            ctx = dict(original, task_snapshot={**original["task_snapshot"], "task_id": sm.BRANCH_REVIEW_TASK_ID},
                       merge_candidate=dict(candidate_sha=sha, merge_findings_version=sm.MERGE_FINDINGS_VERSION),
                       gui_background_completed=True, gui_deferred_cases=[], gui_passed_cases={"open": passed},
                       gui_background_role="gui-background", gui_background_results_path=str(evidence))
            scope = ctx["gui_background_scope"] = verifier_scope_id(ctx)
            ctx["verification_results"] = {"gui-background": dict(
                role="gui-background", verdict="pass", checked_sha=sha, verifier_scope=scope)}
            spec = next(s for s in ctx["verification_specs"] if s["role"] == "gui-live")
            kwargs = dict(repo_root=Path(run["repo_root"]), gui_cfg={}, current_sha=sha)
            self.assertTrue(spec.get("required", True))
            self.assertTrue(can_skip(ctx, dict(spec, required=False), **kwargs))
            self.assertFalse(can_skip(ctx, spec, **kwargs))
            checked.append(spec["role"])
            return verify(conn, config, dict(run, context=ctx), now_fn)

        with patch.dict(sm.HANDLERS, VERIFYING=with_background_pass), \
                patch.object(sm.verifiers, "run_specialized_verifier",
                             side_effect=AssertionError("live verifier ran without the foreground lease")):
            self._check_foreground_conflict(required_merge=True)
        self.assertIn("gui-live", checked)

    def test_live_merge_with_stale_background_failure_respects_foreground_lock(self):
        from unittest.mock import patch
        verify = sm._handle_verifying

        def with_stale_failure(conn, config, run, now_fn):
            original = run["context"]
            ctx = dict(original, task_snapshot={**original["task_snapshot"], "task_id": sm.BRANCH_REVIEW_TASK_ID},
                       merge_candidate={"candidate_sha": run["current_sha"],
                                        "merge_findings_version": sm.MERGE_FINDINGS_VERSION},
                       verification_specs=[dict(spec, required=False) for spec in original["verification_specs"]],
                       gui_background_failed=True, gui_background_scope="previous-scope")
            return verify(conn, config, dict(run, context=ctx), now_fn)

        with patch.dict(sm.HANDLERS, VERIFYING=with_stale_failure), patch.object(
            sm.verifiers, "run_specialized_verifier",
            side_effect=AssertionError("gui-live dispatched without acquiring the leased foreground resource"),
        ):
            self._check_foreground_conflict()

    def _check_foreground_conflict(self, *, required_merge=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)
            plan_path = _make_plan(root, repo)
            mock_ad = _make_mock_agent_desktop(root, granted=True)
            mock_agy = self._build_mock_agy(
                root / "lease",
                mode_script="""
raise AssertionError("gui-live should not execute while os:foreground-focus is leased")
""",
            )
            sdir = root / "rstate"
            db_path = root / "runner.sqlite3"
            with contextlib.closing(store.connect(db_path)) as conn:
                store.create_run(
                    conn,
                    run_id="other-run",
                    plan_id="p-other",
                    task_id="t-other",
                    repo_root=str(repo),
                    base_sha="a" * 40,
                    context={"schema_version": 1},
                    authorized=True,
                    max_retries=0,
                    now=1000,
                )
                ok, _ = store.acquire_leases(
                    conn,
                    run_id="other-run",
                    owner_step="verify:gui-live",
                    resource_keys=["res:os:foreground-focus"],
                    now=1000,
                    ttl_sec=1800,
                )
                self.assertTrue(ok)

            with self._with_env({
                "OMB_AGY_BIN": mock_agy,
                "OMB_AGENT_DESKTOP_BIN": mock_ad,
            }):
                c_lc, r_lc = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-gui-live", "--authorize", "--authorize-live-gui",
                    "--max-retries", "0", "--run-id", "run-lease-conflict",
                ])
            if required_merge:
                # The publisher must block before dispatch even with a valid background pass.
                self.assertEqual((c_lc, r_lc["state"]), (1, "BLOCKED"), r_lc)
                results = r_lc["verification_results"]
                self.assertEqual(results["gui-background"]["verdict"], "pass")
                self.assertEqual(results["gui-live"]["findings"], ["independent_gui_evidence_required"])
                return
            self.assertEqual(c_lc, 11, msg=r_lc)
            self.assertEqual(r_lc["state"], "PAUSED_APPROVAL")
            self.assertEqual(r_lc["pause_reason"], "verifier_resource_conflict")

    def test_gui_background_rejects_missing_evidence_and_product_failure_does_not_defer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)
            plan_path = _make_plan(root, repo)
            acc_design = _make_design_acceptance_plan(
                root,
                features=[{"id": "f1", "required_modes": ["native_interaction"]}],
                cases=[{
                    "id": "c-main",
                    "task_ref": "t1",
                    "feature_id": "f1",
                    "role": "native tester",
                    "mode": "native_interaction",
                    "required": True,
                    "preconditions": ["app ready"],
                    "steps": ["click submit"],
                    "expected": ["saved"],
                }],
            )
            mock_ad = _make_mock_agent_desktop(root, granted=True)
            sdir = root / "rstate"
            db_path = root / "runner.sqlite3"

            # 1. Missing screenshot evidence file -> unverified
            mock_agy_missing_ev = self._build_mock_agy(
                root / "missing-ev",
                mode_script="""
subprocess.run(["agent-desktop", "snapshot", "--app", "Demo", "-i"], check=True)
case = bound_plan["cases"][0]
results_out_path.write_text(json.dumps({
    "schema_version": 1,
    "project_id": bound_plan["project_id"],
    "plan_id": bound_plan["plan_id"],
    "task_id": bound_plan["task_id"],
    "revision": cur_sha,
    "artifact_id": artifact_id,
    "cases": [{
        "id": case["id"],
        "owner": case["owner"],
        "mode": case["mode"],
        "revision": cur_sha,
        "artifact_id": artifact_id,
        "status": "passed",
        "assignment_ref": "a1",
        "result_ref": "r1",
        "observed_at": "2026-12-06T20:50:00+09:00",
        "observed": "ok",
        "evidence": [str(artifacts_dir / "does-not-exist.png")],
        "contract_sha256": contracts[case["id"]],
    }],
}), encoding="utf-8")
print(json.dumps({
    "conversation_id": "conv-missing-ev",
    "structured_output": {
        "role": "gui-background",
        "verdict": "pass",
        "findings": [],
        "checked_sha": cur_sha,
        "evidence": [],
        "unverified_items": [],
        "next_action": None,
    },
}))
""",
            )
            with self._with_env({"OMB_AGY_BIN": mock_agy_missing_ev, "OMB_AGENT_DESKTOP_BIN": mock_ad}):
                c_m, r_m = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--acceptance-plan", str(acc_design),
                    "--verify-gui-background", "--gui-backend", "agent-desktop",
                    "--gui-artifact-path", "app.bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-missing-ev",
                ])
            self.assertEqual(c_m, 1, msg=r_m)
            vr_m = r_m["verification_results"]["gui-background"]
            self.assertEqual(vr_m["verdict"], "unverified")
            self.assertTrue(any("missing_gui_evidence_file" in x for x in vr_m["findings"]))

            # 2. Product failure (`status: "failed"`) in background does NOT defer to gui-live
            mock_agy_fail = self._build_mock_agy(
                root / "prod-fail",
                mode_script="""
subprocess.run(["agent-desktop", "snapshot", "--app", "Demo", "-i"], check=True)
case = bound_plan["cases"][0]
results_out_path.write_text(json.dumps({
    "schema_version": 1,
    "project_id": bound_plan["project_id"],
    "plan_id": bound_plan["plan_id"],
    "task_id": bound_plan["task_id"],
    "revision": cur_sha,
    "artifact_id": artifact_id,
    "cases": [{
        "id": case["id"],
        "owner": case["owner"],
        "mode": case["mode"],
        "revision": cur_sha,
        "artifact_id": artifact_id,
        "status": "failed",
        "blocker": {"reason": "button did not save", "owner": "worker", "next_action": "fix save handler"},
    }],
}), encoding="utf-8")
print(json.dumps({
    "conversation_id": "conv-prod-fail",
    "structured_output": {
        "role": "gui-background",
        "verdict": "fail",
        "findings": ["submit button did not save"],
        "checked_sha": cur_sha,
        "evidence": [],
        "unverified_items": [],
        "next_action": "fix save handler",
    },
}))
""",
            )
            with self._with_env({"OMB_AGY_BIN": mock_agy_fail, "OMB_AGENT_DESKTOP_BIN": mock_ad}):
                c_pf, r_pf = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--acceptance-plan", str(acc_design),
                    "--verify-gui-background", "--verify-gui-live",
                    "--gui-backend", "agent-desktop",
                    "--gui-artifact-path", "app.bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-prod-fail",
                ])
            # Even with --verify-gui-live, gui-background records fail immediately and gui-live auto-skips without interrupting the user.
            self.assertEqual(c_pf, 1, msg=r_pf)
            self.assertEqual(r_pf["state"], "BLOCKED")
            self.assertEqual(r_pf["verification_results"]["gui-background"]["verdict"], "fail")
            self.assertEqual(r_pf["verification_results"]["gui-live"]["verdict"], "unverified")

    def test_gui_design_gate_injects_skills_reuses_screenshots_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            skill_dir = repo / ".agents" / "skills" / "demo-design"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Demo Design\nMaintain >= 4.5:1 text contrast and 8pt spacing.\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add design skill"], cwd=repo, check=True)

            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)
            plan_path = _make_plan(root, repo)
            acc_design = _make_design_acceptance_plan(
                root,
                features=[{"id": "f1", "required_modes": ["native_interaction"]}],
                cases=[{
                    "id": "c-home",
                    "task_ref": "t1",
                    "feature_id": "f1",
                    "role": "native tester",
                    "mode": "native_interaction",
                    "required": True,
                    "preconditions": ["app ready"],
                    "steps": ["open home"],
                    "expected": ["home renders"],
                }],
            )
            mock_ad = _make_mock_agent_desktop(root, granted=True)
            sdir = root / "rstate"
            db_path = root / "runner.sqlite3"

            # 1. Combined gui-background + gui-design: gui-design receives injected SKILL.md + reused screenshot -> DONE
            mock_agy_design = _write_exec(
                root / "mock-agy-design",
                """
import json, os, re, subprocess, sys
from pathlib import Path
prompt = ""
for a in sys.argv[1:]:
    if a.startswith("--print="):
        prompt = a[len("--print="):]

if "You are the independent GUI & Visual Design Reviewer" in prompt:
    assert "Maintain >= 4.5:1 text contrast" in prompt, "design skill not injected!"
    assert "Reused Screenshots from Earlier GUI Verification" in prompt, "reused screenshots not listed!"
    assert "c-home.png" in prompt
    m_sha = re.search(r"Revision SHA: ([0-9a-f]+)", prompt)
    sha = m_sha.group(1) if m_sha else None
    print(json.dumps({
        "conversation_id": "conv-design",
        "structured_output": {
            "role": "gui-design-reviewer",
            "verdict": "pass",
            "findings": ["NIT: optional spacing polish"],
            "checked_sha": sha,
            "evidence": ["reused:c-home.png"],
            "unverified_items": [],
            "next_action": None,
        },
    }))
    raise SystemExit(0)

if "You are the independent GUI Verifier" in prompt:
    m_plan = re.search(r"Bound plan JSON path: `([^`]+)`", prompt)
    m_out = re.search(r"Write your acceptance results JSON to: `([^`]+)`", prompt)
    bound_plan = json.loads(Path(m_plan.group(1)).read_text(encoding="utf-8"))
    contracts = dict(re.findall(r"- `([^`]+)` .*?contract_sha256='([0-9a-f]{64})'", prompt))
    artifacts_dir = Path(os.environ["OMB_GUI_ARTIFACTS_DIR"])
    shot = artifacts_dir / "c-home.png"
    subprocess.run(["agent-desktop", "screenshot", "--app", "Demo", str(shot)], check=True)
    case = bound_plan["cases"][0]
    Path(m_out.group(1)).write_text(json.dumps({
        "schema_version": 1,
        "project_id": bound_plan["project_id"],
        "plan_id": bound_plan["plan_id"],
        "task_id": bound_plan["task_id"],
        "revision": bound_plan["revision"],
        "artifact_id": bound_plan["artifact_id"],
        "cases": [{
            "id": case["id"],
            "owner": case["owner"],
            "mode": case["mode"],
            "revision": bound_plan["revision"],
            "artifact_id": bound_plan["artifact_id"],
            "status": "passed",
            "assignment_ref": "a1",
            "result_ref": "r1",
            "observed_at": "2026-12-07T19:56:00+09:00",
            "observed": "home rendered cleanly",
            "evidence": [str(shot)],
            "contract_sha256": contracts[case["id"]],
        }],
    }), encoding="utf-8")
    print(json.dumps({
        "conversation_id": "conv-bg",
        "structured_output": {
            "role": "gui-background",
            "verdict": "pass",
            "findings": [],
            "checked_sha": bound_plan["revision"],
            "evidence": [str(shot)],
            "unverified_items": [],
            "next_action": None,
        },
    }))
    raise SystemExit(0)

p = Path("src/app.py")
p.write_text(p.read_text(encoding="utf-8") + "# design rev\\n", encoding="utf-8")
subprocess.run(["git", "add", "src/app.py"], check=True)
subprocess.run(["git", "commit", "-q", "-m", "ui update"], check=True)
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
print(json.dumps({
    "conversation_id": "conv-w",
    "structured_output": {
        "status": "completed",
        "changed_files": ["src/app.py"],
        "commit_sha": sha,
        "test_summary": "ok",
        "remaining_issues": [],
        "question": None,
    },
}))
""",
            )
            with self._with_env({"OMB_AGY_BIN": mock_agy_design, "OMB_AGENT_DESKTOP_BIN": mock_ad}):
                c_ok, r_ok = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--acceptance-plan", str(acc_design),
                    "--verify-gui-background", "--verify-gui-design",
                    "--gui-design-skill", "demo-design",
                    "--gui-backend", "agent-desktop", "--gui-artifact-path", "app.bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-design-ok",
                ])
            self.assertEqual(c_ok, 0, msg=r_ok)
            self.assertEqual(r_ok["state"], "DONE")
            dr = r_ok["verification_results"]["gui-design-reviewer"]
            self.assertEqual(dr["verdict"], "pass")
            self.assertEqual(len(dr["design_skills"]), 1)
            self.assertEqual(dr["design_skills"][0]["name"], "demo-design")
            rep = (sdir / "runs" / "run-design-ok" / "reports" / "gui-design-review.md").read_text(encoding="utf-8")
            self.assertIn("reused_screenshots_count=1", rep)

            # 2. Missing requested design skill -> fails closed (blocked)
            with self._with_env({"OMB_AGY_BIN": mock_agy_design, "OMB_AGENT_DESKTOP_BIN": mock_ad}):
                c_miss, r_miss = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-gui-design", "--gui-design-skill", "nonexistent-skill-xyz",
                    "--gui-backend", "agent-desktop",
                    "--authorize", "--max-retries", "0", "--run-id", "run-design-missing",
                ])
            self.assertEqual(c_miss, 1, msg=r_miss)
            self.assertEqual(r_miss["verification_results"]["gui-design-reviewer"]["verdict"], "blocked")
            self.assertTrue(any("design_skill_not_found" in f for f in r_miss["verification_results"]["gui-design-reviewer"]["findings"]))

    def test_agent_desktop_tool_instructions_fast_patterns_and_screenshot_syntax(self):
        backend = gui_backends.AgentDesktopBackend()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            artifacts = base / "artifacts"
            bg_handle = gui_backends.GuiSessionHandle(
                backend="agent-desktop",
                mode="background",
                session_id="sess-bg",
                state_dir=base / "bg",
                bin_dir=base / "bg" / "bin",
                audit_log_path=base / "bg.audit.jsonl",
                trace_path=base / "bg.trace.jsonl",
                env_overrides=(),
            )
            live_handle = gui_backends.GuiSessionHandle(
                backend="agent-desktop",
                mode="live",
                session_id="sess-live",
                state_dir=base / "live",
                bin_dir=base / "live" / "bin",
                audit_log_path=base / "live.audit.jsonl",
                trace_path=base / "live.trace.jsonl",
                env_overrides=(),
            )
            bg_text = backend.build_tool_instructions(bg_handle, artifacts_dir=artifacts)
            live_text = backend.build_tool_instructions(live_handle, artifacts_dir=artifacts)

            for text in (bg_text, live_text):
                self.assertNotIn("screenshot --app <App> -o", text)
                self.assertIn("screenshot --app <App> <path>", text)
                self.assertIn("list-windows --app", text)
                self.assertIn("find", text)
                self.assertIn("--skeleton", text)
                self.assertIn("--max-depth", text)
                self.assertIn("get", text)
                self.assertIn("is", text)

            self.assertIn("FORBIDDEN in background mode: `--headed`", bg_text)
            self.assertIn("batch", bg_text)
            self.assertIn("opaque", bg_text)

            self.assertIn("--headed", live_text)
            self.assertIn("disposition.retry", live_text)


class GuiVerifierFreshnessTest(IsolatedRunnerTestCase):
    ARTIFACT_ID = "sha256:" + "0" * 64

    def _background_fixture(self, root: Path, *, run_id: str):
        from omb_runner import verifiers

        repo = root / "repo"
        head = _init_git_repo(repo)
        plan_path = root / "acceptance-bound.json"
        plan = {
            "schema_version": 1,
            "project_id": "gui-proj",
            "plan_id": "acc-plan-1",
            "task_id": "acc-task-1",
            "stage": "bound",
            "revision": head,
            "target_surface": "native",
            "artifact_id": self.ARTIFACT_ID,
            "features": [{"id": "f1", "required_modes": ["native_interaction"]}],
            "cases": [{
                "id": "c-click",
                "task_ref": "t1",
                "feature_id": "f1",
                "owner": "omb-runner-gui",
                "role": "native tester",
                "mode": "native_interaction",
                "required": True,
                "preconditions": ["app ready"],
                "steps": ["click main button"],
                "expected": ["status updates"],
            }],
        }
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        cfg = cfg_mod.RunnerConfig(
            state_dir=root / "state",
            db_path=root / "state" / "runner.sqlite3",
            agent_desktop_bin=_make_mock_agent_desktop(root, granted=True),
        )
        rc, out, err = verifiers.integrations.acceptance_check(cfg, str(plan_path))
        self.assertEqual(rc, 0, msg=err or out)
        contracts = (out.get("result") or {}).get("case_contract_sha256") or {}
        self.assertIn("c-click", contracts)
        run = {
            "run_id": run_id,
            "task_id": "t1",
            "current_sha": head,
            "base_sha": head,
            "repo_root": str(repo),
        }
        ctx = {
            "task_snapshot": {
                "task_id": "t1",
                "title": "GUI feature",
                "goal": "Update app",
                "acceptance": ["GUI cases pass"],
            },
            "acceptance_plan_path": str(plan_path),
        }
        reports_dir = cfg.state_dir / "runs" / run_id / "reports"
        artifacts_dir = reports_dir / "gui-artifacts" / "gui-background"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        old_shot = artifacts_dir / "c-click.png"
        old_shot.write_bytes(b"\x89PNG\r\n\x1a\nold-attempt")
        tier_results_path = reports_dir / "gui-gui-background-acceptance-results.json"

        def stale_tier_payload(evidence_path: Path) -> dict:
            return {
                "schema_version": 1,
                "project_id": plan["project_id"],
                "plan_id": plan["plan_id"],
                "task_id": plan["task_id"],
                "revision": head,
                "artifact_id": self.ARTIFACT_ID,
                "cases": [{
                    "id": "c-click",
                    "owner": "omb-runner-gui",
                    "mode": "native_interaction",
                    "revision": head,
                    "artifact_id": self.ARTIFACT_ID,
                    "status": "passed",
                    "assignment_ref": "stale-assign",
                    "result_ref": "stale-result",
                    "observed_at": "2026-12-20T00:00:00+09:00",
                    "observed": "stale screen",
                    "evidence": [str(evidence_path)],
                    "contract_sha256": contracts["c-click"],
                }],
            }

        return {
            "verifiers": verifiers,
            "cfg": cfg,
            "run": run,
            "ctx": ctx,
            "reports_dir": reports_dir,
            "artifacts_dir": artifacts_dir,
            "old_shot": old_shot,
            "tier_results_path": tier_results_path,
            "stale_tier_payload": stale_tier_payload,
            "contracts": contracts,
        }

    def _run_background(self, fixture: dict, fake_run_cli):
        from types import SimpleNamespace
        from unittest.mock import patch

        verifiers = fixture["verifiers"]
        cand = {
            "id": "agy-neon-high",
            "executor": "agy",
            "model": "mock",
            "effort": "high",
            "quota_group": "mock",
        }
        spec = {
            "role": "gui-background",
            "strategy": "gui-background",
            "backend": "agent-desktop",
            "required": True,
            "resources": [],
        }
        with (
            patch.object(repo_profile, "load_run_profile", return_value={}),
            patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}),
            patch.object(verifiers, "run_cli", side_effect=fake_run_cli),
        ):
            _, outcome, _ = verifiers._run_gui_verify(
                None,
                fixture["cfg"],
                fixture["run"],
                fixture["ctx"],
                spec,
                pick_candidate_fn=lambda ctx, spec: cand,
                next_attempt_fn=lambda conn, run_id, step: 1,
                now_fn=lambda: 1000,
            )
        self.assertEqual(outcome, "done")
        return fixture["ctx"]["verification_results"]["gui-background"]

    def _fake_cli(self, fixture: dict, *, write_results=None):
        from types import SimpleNamespace

        run_id = fixture["run"]["run_id"]

        def fake(req, config):
            log_path = fixture["cfg"].state_dir / "runs" / run_id / "logs" / (
                f"gui-gui-background-attempt-{req.attempt}.audit.jsonl"
            )
            log_path.parent.mkdir(parents=True, exist_ok=True)
            events = [
                {"backend": "agent-desktop", "mode": "background", "command": "snapshot",
                 "exit_code": 0, "argv": ["snapshot", "--app", "Demo", "-i"]},
                {"backend": "agent-desktop", "mode": "background", "command": "screenshot",
                 "exit_code": 0, "argv": ["screenshot", "--app", "Demo", "-o", "shot.png"]},
            ]
            log_path.write_text(
                "".join(json.dumps(event) + "\n" for event in events),
                encoding="utf-8",
            )
            if write_results is not None:
                match = re.search(r"Write your acceptance results JSON to: `([^`]+)`", req.prompt)
                self.assertIsNotNone(match)
                write_results(Path(match.group(1)))
            return SimpleNamespace(
                status="ok",
                exit_code=0,
                session_id="session-1",
                structured_output={
                    "role": "gui-background",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": fixture["run"]["current_sha"],
                    "evidence": [str(fixture["old_shot"])],
                    "unverified_items": [],
                    "next_action": None,
                },
                stdout_log_path=None,
                stderr_log_path=None,
                error_detail=None,
                retry_after_sec=None,
            )

        return fake

    def test_restart_does_not_read_stale_results_json_when_current_cli_writes_none(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self._background_fixture(Path(directory), run_id="restart-missing-results")
            tier_path = fixture["tier_results_path"]
            stale_bytes = json.dumps(fixture["stale_tier_payload"](fixture["old_shot"])).encode("utf-8")
            tier_path.write_bytes(stale_bytes)

            verdict = self._run_background(fixture, self._fake_cli(fixture))
            self.assertEqual(verdict["verdict"], "unverified")
            self.assertTrue(
                any("gui_acceptance_results_missing_or_stale" in f for f in verdict["findings"]),
                verdict["findings"],
            )
            self.assertFalse(tier_path.exists())
            archived = list(tier_path.parent.glob(f"{tier_path.stem}.attempt-*.previous{tier_path.suffix}"))
            self.assertEqual(len(archived), 1)
            self.assertEqual(archived[0].read_bytes(), stale_bytes)

    def test_restart_does_not_count_unchanged_previous_screenshot_as_fresh(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self._background_fixture(Path(directory), run_id="restart-stale-shot")
            tier_path = fixture["tier_results_path"]
            stale_bytes = json.dumps(fixture["stale_tier_payload"](fixture["old_shot"])).encode("utf-8")
            tier_path.write_bytes(stale_bytes)

            def write_fresh_result(path: Path):
                path.write_text(
                    json.dumps(fixture["stale_tier_payload"](fixture["old_shot"])),
                    encoding="utf-8",
                )

            verdict = self._run_background(
                fixture, self._fake_cli(fixture, write_results=write_fresh_result),
            )
            self.assertEqual(verdict["verdict"], "unverified")
            self.assertTrue(
                any("stale_gui_evidence_file" in f for f in verdict["findings"]),
                verdict["findings"],
            )

    def test_restart_accepts_fresh_result_and_screenshot_and_keeps_previous_record(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self._background_fixture(Path(directory), run_id="restart-fresh")
            tier_path = fixture["tier_results_path"]
            stale_bytes = json.dumps(fixture["stale_tier_payload"](fixture["old_shot"])).encode("utf-8")
            tier_path.write_bytes(stale_bytes)
            fresh_shot = fixture["artifacts_dir"] / "fresh-click.png"

            def write_fresh_result(path: Path):
                fresh_shot.write_bytes(b"\x89PNG\r\n\x1a\ncurrent-attempt")
                path.write_text(
                    json.dumps(fixture["stale_tier_payload"](fresh_shot)),
                    encoding="utf-8",
                )

            verdict = self._run_background(
                fixture, self._fake_cli(fixture, write_results=write_fresh_result),
            )
            self.assertEqual(verdict["verdict"], "pass", verdict)
            archived = tier_path.with_name(
                "gui-gui-background-acceptance-results.attempt-1.previous.json"
            )
            self.assertEqual(archived.read_bytes(), stale_bytes)

    def test_gui_design_restart_does_not_reuse_previous_attempt_screenshots(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import gui_backends, verifiers

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            head = _init_git_repo(repo)
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state", db_path=root / "state" / "runner.sqlite3")
            run = {
                "run_id": "design-restart",
                "task_id": "t1",
                "current_sha": head,
                "base_sha": head,
                "repo_root": str(repo),
            }
            reports_dir = cfg.state_dir / "runs" / run["run_id"] / "reports"
            old_shot = reports_dir / "gui-artifacts" / "gui-background" / "old.png"
            old_shot.parent.mkdir(parents=True)
            old_shot.write_bytes(b"\x89PNG\r\n\x1a\nold-attempt")
            ctx = {
                "task_snapshot": {
                    "task_id": "t1",
                    "title": "GUI feature",
                    "goal": "Update app",
                    "acceptance": ["GUI cases pass"],
                },
                "canonical_repo_root": str(repo),
                "verification_results": {},
                "gui_passed_cases": {},
                "gui_background_results_path": None,
            }
            readiness = gui_backends.GuiBackendReadiness(
                backend="agent-desktop",
                ready=False,
                reason="agent_desktop_not_installed",
                details={},
                next_step=None,
            )
            cli = SimpleNamespace(
                status="ok",
                exit_code=0,
                session_id="design-1",
                structured_output={
                    "role": "gui-design-reviewer",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": head,
                    "evidence": [str(old_shot)],
                    "unverified_items": [],
                    "next_action": None,
                },
                stdout_log_path=None,
                stderr_log_path=None,
                error_detail=None,
                retry_after_sec=None,
            )
            with (
                patch.object(repo_profile, "load_run_profile", return_value={}),
                patch.object(gui_backends, "resolve_gui_backend", return_value=(None, readiness, None)),
                patch.object(verifiers, "run_cli", return_value=cli) as run_cli_mock,
            ):
                _, outcome, _ = verifiers._run_gui_design(
                    None,
                    cfg,
                    run,
                    ctx,
                    {"role": "gui-design-reviewer", "strategy": "gui-design", "required": True, "resources": []},
                    pick_candidate_fn=lambda ctx, spec: {
                        "id": "agy-neon-high", "executor": "agy", "model": "mock",
                        "effort": "high", "quota_group": "mock",
                    },
                    next_attempt_fn=lambda conn, run_id, step: 1,
                    now_fn=lambda: 1000,
                )
            self.assertEqual(outcome, "done")
            self.assertEqual(run_cli_mock.call_count, 0)
            verdict = ctx["verification_results"]["gui-design-reviewer"]
            self.assertEqual(verdict["verdict"], "blocked")
            self.assertTrue(
                any("gui_design_no_backend_or_screenshots" in f for f in verdict["findings"]),
                verdict["findings"],
            )

    def test_gui_design_old_screenshot_is_not_new_evidence_with_ready_backend(self):
        self._reject_design_without_screenshot(())

    def test_gui_design_help_call_does_not_replace_visual_evidence(self):
        self._reject_design_without_screenshot(({"command": "help", "exit_code": 0},))

    def _reject_design_without_screenshot(self, events):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner import gui_backends, verifiers

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            head = _init_git_repo(repo)
            cfg = cfg_mod.RunnerConfig(state_dir=root / "state", db_path=root / "state" / "runner.sqlite3")
            run = {
                "run_id": "design-stale-new",
                "task_id": "t1",
                "current_sha": head,
                "base_sha": head,
                "repo_root": str(repo),
            }
            reports_dir = cfg.state_dir / "runs" / run["run_id"] / "reports"
            old_shot = reports_dir / "gui-artifacts" / "gui-background" / "old.png"
            old_shot.parent.mkdir(parents=True)
            old_shot.write_bytes(b"\x89PNG\r\n\x1a\nold-attempt")
            ctx = {
                "task_snapshot": {
                    "task_id": "t1",
                    "title": "GUI feature",
                    "goal": "Update app",
                    "acceptance": ["GUI cases pass"],
                },
                "canonical_repo_root": str(repo),
                "verification_results": {},
                "gui_passed_cases": {},
                "gui_background_results_path": None,
            }
            audit_path = root / "design-audit.jsonl"
            session = SimpleNamespace(
                env_overrides=(),
                audit_log_path=audit_path,
            )

            class FakeBackend:
                name = "agent-desktop"

                def prepare_session(self, config, **kwargs):
                    return session

                def build_tool_instructions(self, handle, *, artifacts_dir):
                    return "mock tool instructions"

                def audit_trace(self, handle):
                    return SimpleNamespace(
                        total_calls=len(events),
                        observation_calls=0,
                        policy_violations=(),
                        raw_events=events,
                    )

            readiness = gui_backends.GuiBackendReadiness(
                backend="agent-desktop", ready=True, reason=None, details={}, next_step=None,
            )
            cli = SimpleNamespace(
                status="ok",
                exit_code=0,
                session_id="design-2",
                structured_output={
                    "role": "gui-design-reviewer",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": head,
                    "evidence": [str(old_shot)],
                    "unverified_items": [],
                    "next_action": None,
                },
                stdout_log_path=None,
                stderr_log_path=None,
                error_detail=None,
                retry_after_sec=None,
            )
            with (
                patch.object(repo_profile, "load_run_profile", return_value={}),
                patch.object(gui_backends, "resolve_gui_backend", return_value=(FakeBackend(), readiness, None)),
                patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}),
                patch.object(verifiers, "run_cli", return_value=cli),
            ):
                _, outcome, _ = verifiers._run_gui_design(
                    None,
                    cfg,
                    run,
                    ctx,
                    {"role": "gui-design-reviewer", "strategy": "gui-design", "required": True, "resources": []},
                    pick_candidate_fn=lambda ctx, spec: {
                        "id": "agy-neon-high", "executor": "agy", "model": "mock",
                        "effort": "high", "quota_group": "mock",
                    },
                    next_attempt_fn=lambda conn, run_id, step: 1,
                    now_fn=lambda: 1000,
                )
            self.assertEqual(outcome, "done")
            verdict = ctx["verification_results"]["gui-design-reviewer"]
            self.assertEqual(verdict["verdict"], "unverified")
            self.assertTrue(
                any("gui_design_no_visual_evidence" in f for f in verdict["findings"]),
                verdict["findings"],
            )


class GuiStandaloneLiveHandoffTests(unittest.TestCase):
    def _run(self, root, ctx, *, pick_candidate_fn, resolve_backend=None):
        from types import SimpleNamespace
        from unittest.mock import patch
        from omb_runner.verifiers.gui import _run_gui_verify

        run = dict(
            run_id="adhoc-live", task_id="t1",
            current_sha="a" * 40, repo_root=str(root))
        cfg = SimpleNamespace(state_dir=root / "state")
        patches = [patch.object(repo_profile, "load_run_profile", return_value={})]
        if resolve_backend is not None:
            patches.append(patch.object(
                gui_backends, "resolve_gui_backend", return_value=resolve_backend))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            return _run_gui_verify(
                None, cfg, run, ctx,
                dict(role="gui-live", strategy="gui-live"),
                pick_candidate_fn=pick_candidate_fn,
                next_attempt_fn=None, now_fn=None)

    def test_approved_standalone_ad_hoc_live_reaches_candidate_selection(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = dict(
                task_snapshot={},
                verification_results={},
                verification_specs=[
                    {"role": "gui-live", "strategy": "gui-live"}],
                live_gui_authorized=True,
            )
            picked = []

            def pick_candidate(_ctx, _spec):
                picked.append(True)
                return None

            backend = SimpleNamespace(name="mock-gui")
            result = self._run(
                root, ctx, pick_candidate_fn=pick_candidate,
                resolve_backend=(
                    backend,
                    SimpleNamespace(
                        ready=True, reason="", next_step=None, details={}),
                    None,
                ))
            self.assertEqual(result, ([], "no_candidate", None))
            self.assertEqual(len(picked), 1)
            self.assertNotIn("gui-live", ctx.get("verification_results") or {})

    def test_unapproved_standalone_ad_hoc_live_still_pauses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = dict(
                task_snapshot={},
                verification_results={},
                verification_specs=[
                    {"role": "gui-live", "strategy": "gui-live"}],
            )
            picked = []

            def pick_candidate(_ctx, _spec):
                picked.append(True)
                return None

            result = self._run(root, ctx, pick_candidate_fn=pick_candidate)
            self.assertEqual(
                result, ([], "paused_approval", "awaiting_live_gui_authorization"))
            self.assertEqual(picked, [])
            handoff = json.loads((
                root / "state" / "runs" / "adhoc-live" / "reports"
                / "gui-live-handoff.json").read_text(encoding="utf-8"))
            self.assertIsNone(handoff["acceptance_plan_path"])
            self.assertEqual(handoff["deferred_cases"], [])
            self.assertEqual(handoff["passed_background_cases"], [])


if __name__ == "__main__":
    unittest.main()
