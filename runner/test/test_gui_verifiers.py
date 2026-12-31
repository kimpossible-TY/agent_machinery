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
    for i, tok in enumerate(args):
        if tok in ("-o", "--output") and i + 1 < len(args):
            p = Path(args[i + 1])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\\x89PNG\\r\\n\\x1a\\nfakepngdata")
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
            ctx = dict(task_snapshot={}, merge_candidate={"candidate_sha": run["current_sha"]},
                       gui_background_completed=True, gui_deferred_cases=[], gui_passed_cases={"open": {}})
            result = _run_gui_verify(None, SimpleNamespace(state_dir=Path(tmp)), run, ctx,
                                     dict(role="gui-live", strategy="gui-live"),
                                     pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
            self.assertEqual(result, ([], "paused_approval", "awaiting_live_gui_authorization"))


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
subprocess.run(["agent-desktop", "screenshot", "--app", "Demo", "-o", str(shot)], check=True)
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
    subprocess.run(["agent-desktop", "screenshot", "--app", "Demo", "-o", str(shot_live)], check=True)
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
        verify = sm._handle_verifying

        def with_background_pass(conn, config, run, now_fn):
            ctx = dict(run["context"], merge_candidate={"candidate_sha": run["current_sha"]},
                       gui_background_completed=True, gui_deferred_cases=[])
            return verify(conn, config, dict(run, context=ctx), now_fn)

        with patch.object(sm, "_handle_verifying", with_background_pass):
            self._check_foreground_conflict()

    def _check_foreground_conflict(self):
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
    subprocess.run(["agent-desktop", "screenshot", "--app", "Demo", "-o", str(shot)], check=True)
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
            self.assertEqual(tier_path.read_bytes(), stale_bytes)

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
                        total_calls=0,
                        policy_violations=(),
                        raw_events=(),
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
