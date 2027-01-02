"""Pluggable GUI verification backend adapters (`cua`, `agent-desktop`) for omb-runner."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Protocol

from .config import RunnerConfig

VALID_GUI_BACKENDS = frozenset({"auto", "cua", "agent-desktop"})
VALID_GUI_MODES = frozenset({"background", "live"})
MAX_GUI_RESULTS_BYTES = 2**21
LIVE_GUI_FOCUS_RESOURCE = "os:foreground-focus"

GUI_META_FLAGS = ("-h", "--help", "-V", "--version")
GUI_META_COMMANDS = {
    "agent-desktop": (*GUI_META_FLAGS, "help", "version", "skills", "permissions", "status"),
    "cua": (*GUI_META_FLAGS, "status", "permissions", "help", "version"),
}

AGENT_DESKTOP_FORBIDDEN_BACKGROUND_COMMANDS = frozenset({
    "focus-window",
    "double-click",
    "triple-click",
    "hover",
    "drag",
    "mouse-move",
    "mouse-click",
    "mouse-down",
    "mouse-up",
    "mouse-wheel",
})
AGENT_DESKTOP_OBSERVATION_COMMANDS = frozenset({
    "snapshot",
    "find",
    "screenshot",
    "get",
    "is",
    "list-windows",
    "list-displays",
    "list-apps",
    "list-surfaces",
    "wait",
    "status",
    "permissions",
})
AGENT_DESKTOP_ACTION_COMMANDS = frozenset({
    "click",
    "double-click",
    "triple-click",
    "right-click",
    "type",
    "set-value",
    "clear",
    "focus",
    "select",
    "toggle",
    "check",
    "uncheck",
    "expand",
    "collapse",
    "scroll",
    "scroll-to",
    "press",
    "hover",
    "drag",
    "mouse-click",
    "mouse-wheel",
    "launch",
    "close-app",
    "focus-window",
    "resize-window",
    "move-window",
    "minimize",
    "maximize",
    "restore",
})

CUA_FORBIDDEN_BACKGROUND_TOOLS = frozenset({
    "bring_to_front",
    "get_desktop_state",
    "move_cursor",
})
CUA_OBSERVATION_TOOLS = frozenset({
    "get_window_state",
    "list_windows",
    "list_apps",
    "get_browser_state",
    "get_cursor_position",
    "get_screen_size",
    "check_permissions",
    "health_report",
    "parse_visual_regions",
    "page",
    "agent_display",
})
CUA_ACTION_TOOLS = frozenset({
    "click",
    "double_click",
    "right_click",
    "drag",
    "scroll",
    "press_key",
    "hotkey",
    "set_value",
    "invoke_menu",
    "launch_app",
    "kill_app",
    "set_window_frame",
    "run_script",
    "browser_click",
    "browser_type",
    "browser_navigate",
    "browser_select",
    "browser_pointer",
    "browser_dialog",
    "browser_prepare",
    "browser_set_input_files",
    "agent_display",
})


@dataclass(frozen=True)
class GuiBackendReadiness:
    backend: str
    ready: bool
    reason: str | None
    details: dict
    next_step: str | None = None


@dataclass(frozen=True)
class GuiSessionHandle:
    backend: str
    mode: str
    session_id: str
    state_dir: Path
    bin_dir: Path
    audit_log_path: Path
    trace_path: Path
    env_overrides: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class GuiTraceAudit:
    backend: str
    mode: str
    total_calls: int
    observation_calls: int
    action_calls: int
    policy_violations: tuple[str, ...]
    raw_events: tuple[dict, ...]


_OPAQUE_GUI_CALLS = {"agent-desktop": {"batch"}, "cua": {"run_steps", "run_script"}}
_GUI_SETUP_CALLS = {
    "agent-desktop": {"launch", "close-app", "focus-window", "resize-window", "move-window",
                      "minimize", "maximize", "restore"},
    "cua": {"launch_app", "kill_app", "set_window_frame", "agent_display", "browser_prepare"},
}


def trace_supports_receipt(events, backend, cases):
    """Require successful GUI evidence after the last failure or interaction."""
    if backend == "agent-desktop":
        key, actions = "command", AGENT_DESKTOP_ACTION_COMMANDS
        observations = {"snapshot", "screenshot", "get", "is", "find"}
    elif backend == "cua":
        key, actions = "tool", CUA_ACTION_TOOLS
        observations = {"get_window_state", "get_browser_state", "parse_visual_regions", "page"}
    else:
        return False
    needs_action = any(case.get("mode") in ("native_interaction", "browser_interaction", "headless_interaction")
                       for case in cases if case.get("required", True))
    observed = acted = False
    for event in events:
        if (not isinstance(event, dict) or event.get("backend") != backend
                or event.get("mode") != "background" or event.get("headed") or event.get("policy_violation")):
            return False
        code = event.get("exit_code")
        command = event.get(key)
        meta = event.get("subcommand") if backend == "cua" else command
        argv = event.get("argv", [])
        if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
            return False
        # Both CLIs accept metadata flags after positional arguments. Legacy
        # desktop traces also have command=null for a leading metadata flag.
        is_meta = (any(arg in GUI_META_FLAGS for arg in argv)
                   or (meta in GUI_META_COMMANDS[backend] and (backend != "cua" or command is None)))
        if is_meta:
            if type(code) is not int or code != 0:
                return False
            continue
        if type(code) is not int or not isinstance(command, str):
            return False
        if command in _OPAQUE_GUI_CALLS[backend] or command in _GUI_SETUP_CALLS[backend]:
            # Neither environment setup nor opaque batches prove user interaction.
            observed = False
            if code != 0:
                acted = False
            continue
        if code != 0:
            observed = False
            if command in actions:
                acted = False
        elif command in actions:
            acted = True
            observed = False
        elif command in observations:
            observed = True
    return observed and (acted or not needs_action)


class GuiBackend(Protocol):
    name: str

    def check_readiness(self, config: RunnerConfig, mode: str) -> GuiBackendReadiness:
        ...

    def prepare_session(
        self,
        config: RunnerConfig,
        *,
        run_id: str,
        role: str,
        attempt: int,
        mode: str,
        run_dir: Path,
        artifacts_dir: Path,
    ) -> GuiSessionHandle:
        ...

    def build_tool_instructions(
        self,
        handle: GuiSessionHandle,
        *,
        artifacts_dir: Path,
    ) -> str:
        ...

    def audit_trace(self, handle: GuiSessionHandle) -> GuiTraceAudit:
        ...


def gui_role_token(role: str) -> str:
    """Keep standard report paths stable and isolate custom roles' files."""
    if role in ("gui-background", "gui-live", "gui-design-reviewer"):
        return role
    return "role-" + hashlib.sha256(role.encode("utf-8")).hexdigest()[:40]


def _gui_session_id(run_id: str, role: str, attempt: int) -> str:
    return "omb-" + hashlib.sha256(json.dumps([run_id, role, attempt]).encode()).hexdigest()[:60]


def _reset_session_logs(*paths: Path) -> None:
    """Keep interrupted logs, separate from the new attempt's audit trail."""
    archive = None
    for path in dict.fromkeys(paths):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise OSError(f"unsafe GUI session output: {path}")
        if path.exists():
            if archive is None:
                archive = Path(tempfile.mkdtemp(prefix="interrupted-gui-", dir=path.parent))
            path.rename(archive / path.name)


def _parse_last_json_object(text: str) -> dict | None:
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    last_obj: dict | None = None
    for idx, ch in enumerate(stripped):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(stripped, idx)
            if isinstance(obj, dict):
                last_obj = obj
        except ValueError:
            continue
    return last_obj


def _write_executable_script(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError(f"refusing symlink shim path: {path}")
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o700)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o700)


def compute_artifact_id(path: Path) -> str:
    """Compute a deterministic `sha256:<64-hex>` artifact identifier for a file or bundle directory."""
    resolved = path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"gui_artifact_not_found:{resolved}")
    h = hashlib.sha256()
    if resolved.is_file():
        with resolved.open("rb") as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return f"sha256:{h.hexdigest()}"
    if resolved.is_dir():
        entries: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in {".git", "__pycache__"})
            # Framework aliases such as Versions/Current select the build
            # even when both version directories are already present.
            entries.extend(Path(dirpath) / d for d in dirnames if (Path(dirpath) / d).is_symlink())
            for fname in sorted(filenames):
                if fname == ".DS_Store":
                    continue
                entries.append(Path(dirpath) / fname)
        entries.sort(key=lambda p: p.relative_to(resolved).as_posix())
        for item in entries:
            rel = item.relative_to(resolved).as_posix()
            h.update(rel.encode("utf-8", errors="surrogateescape"))
            h.update(b"\0")
            if item.is_symlink():
                h.update(b"symlink:")
                h.update(os.readlink(item).encode("utf-8", errors="surrogateescape"))
            elif item.is_file():
                h.update(b"file:")
                with item.open("rb") as stream:
                    while True:
                        chunk = stream.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
            h.update(b"\n")
        return f"sha256:{h.hexdigest()}"
    raise ValueError(f"unsupported_gui_artifact_type:{resolved}")


def probe_frontmost_app() -> dict | None:
    """Best-effort macOS frontmost application probe via `lsappinfo` (zero TCC prompts)."""
    if sys.platform != "darwin":
        return None
    lsappinfo = Path("/usr/bin/lsappinfo")
    if not lsappinfo.is_file():
        return None
    try:
        front = subprocess.run(
            [str(lsappinfo), "front"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        asn = (front.stdout or "").strip()
        if front.returncode != 0 or not asn:
            return None
        info = subprocess.run(
            [str(lsappinfo), "info", "-only", "pid", "-only", "name", asn],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        text = info.stdout or ""
        pid_m = re.search(r"\bpid\s*=\s*(\d+)", text)
        name_m = re.search(r'^"([^"]+)"', text.strip())
        if not pid_m and not name_m:
            return None
        return {
            "pid": int(pid_m.group(1)) if pid_m else None,
            "name": name_m.group(1) if name_m else None,
            "asn": asn,
        }
    except (OSError, subprocess.SubprocessError):
        return None


def _build_agent_desktop_shim(
    *,
    python_bin: str,
    real_bin: str,
    mode: str,
    session_id: str,
    trace_path: str,
    audit_log_path: str,
    agent_desktop_home: str,
) -> str:
    forbidden = sorted(AGENT_DESKTOP_FORBIDDEN_BACKGROUND_COMMANDS)
    return f"""#!{python_bin}
import json
import os
import subprocess
import sys
import time

REAL_BIN = {real_bin!r}
MODE = {mode!r}
SESSION_ID = {session_id!r}
TRACE_PATH = {trace_path!r}
AUDIT_LOG_PATH = {audit_log_path!r}
AGENT_DESKTOP_HOME = {agent_desktop_home!r}
FORBIDDEN_BG_CMDS = set({forbidden!r})
VALUE_GLOBAL_OPTS = {{"--screenshot", "--session", "--agent-id", "--trace", "--wait-for", "-w", "--wait-for-gone", "--wait-timeout"}}
META_CMDS = {GUI_META_COMMANDS["agent-desktop"]!r}


def append_audit(entry):
    os.makedirs(os.path.dirname(AUDIT_LOG_PATH), exist_ok=True)
    with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\\n")


def find_subcommand(argv):
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in {GUI_META_FLAGS!r}:
            return tok
        if tok in VALUE_GLOBAL_OPTS:
            i += 2
            continue
        if any(tok.startswith(opt + "=") for opt in VALUE_GLOBAL_OPTS):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok
    return None


def has_flag(argv, flag):
    return any(tok == flag or tok.startswith(flag + "=") for tok in argv)


def main():
    args = sys.argv[1:]
    subcmd = find_subcommand(args)
    is_headed = has_flag(args, "--headed")
    if MODE == "background":
        violation = None
        if is_headed:
            violation = "background_forbids_headed_flag"
        elif subcmd in FORBIDDEN_BG_CMDS:
            violation = f"background_forbids_physical_command:{{subcmd}}"
        if violation:
            append_audit({{
                "ts": time.time(),
                "backend": "agent-desktop",
                "mode": MODE,
                "command": subcmd,
                "argv": args,
                "headed": is_headed,
                "policy_violation": violation,
                "exit_code": 2,
            }})
            print(json.dumps({{
                "ok": False,
                "command": subcmd or "unknown",
                "error": {{
                    "code": "POLICY_DENIED",
                    "message": f"omb-runner gui-background policy blocked invocation: {{violation}}",
                    "disposition": {{"delivery": "not_delivered", "retry": "safe"}},
                }},
            }}, ensure_ascii=False))
            return 2

    forwarded = list(args)
    if subcmd and subcmd not in META_CMDS:
        prefix = []
        if not has_flag(forwarded, "--session"):
            prefix.extend(["--session", SESSION_ID])
        if not has_flag(forwarded, "--trace"):
            prefix.extend(["--trace", TRACE_PATH])
        forwarded = prefix + forwarded

    env = dict(os.environ)
    env.setdefault("AGENT_DESKTOP_HOME", AGENT_DESKTOP_HOME)
    env.setdefault("AGENT_DESKTOP_SESSION", SESSION_ID)
    proc = subprocess.run([REAL_BIN, *forwarded], env=env, check=False)
    append_audit({{
        "ts": time.time(),
        "backend": "agent-desktop",
        "mode": MODE,
        "command": subcmd,
        "argv": args,
        "headed": is_headed,
        "policy_violation": None,
        "exit_code": proc.returncode,
    }})
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _build_cua_driver_shim(
    *,
    python_bin: str,
    real_bin: str,
    mode: str,
    session_id: str,
    audit_log_path: str,
    socket_path: str | None,
) -> str:
    forbidden = sorted(CUA_FORBIDDEN_BACKGROUND_TOOLS)
    return f"""#!{python_bin}
import json
import os
import subprocess
import sys
import time

REAL_BIN = {real_bin!r}
MODE = {mode!r}
SESSION_ID = {session_id!r}
AUDIT_LOG_PATH = {audit_log_path!r}
SOCKET_PATH = {socket_path!r}
FORBIDDEN_BG_TOOLS = set({forbidden!r})
CALL_VALUE_OPTS = {{"--screenshot-out-file", "--socket"}}


def append_audit(entry):
    os.makedirs(os.path.dirname(AUDIT_LOG_PATH), exist_ok=True)
    with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\\n")


def parse_call_args(args):
    if not args or args[0] != "call":
        return None, None
    i = 1
    tool = None
    json_arg = None
    while i < len(args):
        tok = args[i]
        if tok in CALL_VALUE_OPTS:
            i += 2
            continue
        if any(tok.startswith(opt + "=") for opt in CALL_VALUE_OPTS):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if tool is None:
            tool = tok
        elif json_arg is None:
            json_arg = tok
        i += 1
    return tool, json_arg


def check_payload_for_foreground(payload):
    if not isinstance(payload, dict):
        return None
    dm = payload.get("delivery_mode")
    if isinstance(dm, str) and dm.strip().lower() == "foreground":
        return "background_forbids_foreground_delivery_mode"
    steps = payload.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            st = step.get("tool") or step.get("action") or step.get("name")
            if isinstance(st, str) and st in FORBIDDEN_BG_TOOLS:
                return f"background_forbids_cua_tool:{{st}}"
            step_args = step.get("arguments") or step.get("args") or step
            nested = check_payload_for_foreground(step_args)
            if nested:
                return nested
    return None


def main():
    args = sys.argv[1:]
    subcmd = args[0] if args else None
    tool, raw_json = parse_call_args(args)
    stdin_data = None
    if subcmd == "call" and raw_json is None and not sys.stdin.isatty():
        stdin_data = sys.stdin.read()
        raw_json = stdin_data

    payload = None
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            payload = json.loads(raw_json)
        except ValueError:
            payload = None

    if MODE == "background" and subcmd == "call":
        violation = None
        if tool in FORBIDDEN_BG_TOOLS:
            violation = f"background_forbids_cua_tool:{{tool}}"
        else:
            violation = check_payload_for_foreground(payload)
        if violation:
            append_audit({{
                "ts": time.time(),
                "backend": "cua",
                "mode": MODE,
                "subcommand": subcmd,
                "tool": tool,
                "argv": args,
                "policy_violation": violation,
                "exit_code": 2,
            }})
            print(json.dumps({{
                "ok": False,
                "error": {{
                    "code": "POLICY_DENIED",
                    "message": f"omb-runner gui-background policy blocked cua-driver call: {{violation}}",
                }},
            }}, ensure_ascii=False))
            return 2

    forwarded = list(args)
    if SOCKET_PATH and subcmd in ("call", "status") and not any(t == "--socket" or t.startswith("--socket=") for t in forwarded):
        forwarded = [forwarded[0], "--socket", SOCKET_PATH, *forwarded[1:]]

    proc = subprocess.run(
        [REAL_BIN, *forwarded],
        input=stdin_data if stdin_data is not None else None,
        text=stdin_data is not None,
        check=False,
    )
    append_audit({{
        "ts": time.time(),
        "backend": "cua",
        "mode": MODE,
        "subcommand": subcmd,
        "tool": tool,
        "argv": args,
        "policy_violation": None,
        "exit_code": proc.returncode,
    }})
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
"""


class AgentDesktopBackend:
    name = "agent-desktop"

    def check_readiness(self, config: RunnerConfig, mode: str) -> GuiBackendReadiness:
        binary = Path(config.agent_desktop_bin)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="agent_desktop_binary_not_found",
                details={"binary": str(binary)},
                next_step="install agent-desktop or set OMB_AGENT_DESKTOP_BIN",
            )
        try:
            proc = subprocess.run(
                [str(binary), "permissions"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="agent_desktop_permissions_probe_failed",
                details={"binary": str(binary), "error": str(exc)},
                next_step="verify agent-desktop permissions manually",
            )

        parsed = _parse_last_json_object(proc.stdout) or _parse_last_json_object(proc.stderr)
        if proc.returncode != 0 or not isinstance(parsed, dict) or not parsed.get("ok"):
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="agent_desktop_permissions_check_error",
                details={"exit_code": proc.returncode, "output": (proc.stdout or proc.stderr)[:400]},
                next_step="run `agent-desktop permissions` to inspect TCC state",
            )

        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else data
        ax_state = (perms.get("accessibility") or {}).get("state") if isinstance(perms.get("accessibility"), dict) else None
        sr_state = (perms.get("screen_recording") or {}).get("state") if isinstance(perms.get("screen_recording"), dict) else None
        if ax_state != "granted":
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="agent_desktop_accessibility_not_granted",
                details={"accessibility": ax_state, "screen_recording": sr_state},
                next_step="grant macOS Accessibility permission via `agent-desktop permissions --guide`",
            )
        if sr_state != "granted":
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="agent_desktop_screen_recording_not_granted",
                details={"accessibility": ax_state, "screen_recording": sr_state},
                next_step="grant macOS Screen Recording permission via `agent-desktop permissions --guide`",
            )
        return GuiBackendReadiness(
            backend=self.name,
            ready=True,
            reason=None,
            details={"binary": str(binary), "accessibility": ax_state, "screen_recording": sr_state},
        )

    def prepare_session(
        self,
        config: RunnerConfig,
        *,
        run_id: str,
        role: str,
        attempt: int,
        mode: str,
        run_dir: Path,
        artifacts_dir: Path,
    ) -> GuiSessionHandle:
        safe_role = gui_role_token(role)
        session_id = _gui_session_id(run_id, role, attempt)
        state_dir = run_dir / "gui-state" / safe_role
        ad_home = state_dir / "agent-desktop-home"
        bin_dir = state_dir / "bin"
        logs_dir = run_dir / "logs"
        for d in (state_dir, ad_home, bin_dir, logs_dir, artifacts_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)

        audit_log_path = logs_dir / f"gui-{safe_role}-attempt-{attempt}.audit.jsonl"
        trace_path = logs_dir / f"gui-{safe_role}-attempt-{attempt}.trace.jsonl"
        _reset_session_logs(audit_log_path, trace_path)
        shim_path = bin_dir / "agent-desktop"
        _write_executable_script(
            shim_path,
            _build_agent_desktop_shim(
                python_bin=config.python_bin,
                real_bin=config.agent_desktop_bin,
                mode=mode,
                session_id=session_id,
                trace_path=str(trace_path),
                audit_log_path=str(audit_log_path),
                agent_desktop_home=str(ad_home),
            ),
        )
        orig_path = os.environ.get("PATH", "/opt/homebrew/bin:/usr/bin:/bin")
        env_overrides = (
            ("PATH", f"{bin_dir}:{orig_path}"),
            ("AGENT_DESKTOP_HOME", str(ad_home)),
            ("AGENT_DESKTOP_SESSION", session_id),
            ("AGENT_DESKTOP_AGENT_ID", safe_role),
            ("OMB_GUI_BACKEND", self.name),
            ("OMB_GUI_MODE", mode),
            ("OMB_GUI_ARTIFACTS_DIR", str(artifacts_dir)),
        )
        return GuiSessionHandle(
            backend=self.name,
            mode=mode,
            session_id=session_id,
            state_dir=state_dir,
            bin_dir=bin_dir,
            audit_log_path=audit_log_path,
            trace_path=trace_path,
            env_overrides=env_overrides,
        )

    def build_tool_instructions(self, handle: GuiSessionHandle, *, artifacts_dir: Path) -> str:
        if handle.mode == "background":
            return (
                "GUI Backend: `agent-desktop` (STRICT BACKGROUND HEADLESS SEMANTIC MODE)\n"
                f"- Use `agent-desktop` from PATH (policy+audit shim pre-configured with session `{handle.session_id}`).\n"
                "- FORBIDDEN in background mode: `--headed`, `focus-window`, `double-click`, `triple-click`, `hover`, `drag`, or raw `mouse-*` commands. The shim will refuse them.\n"
                "- Observe efficiently: always filter `list-windows --app <App>` (avoid bare `list-windows`; use `list-apps` if the app name is unknown). Prefer `agent-desktop find --app <App> --role <role> --name <name> --exact --first` (or `--native-id`) when the target is known; on dense windows use `agent-desktop snapshot --app <App> --skeleton -i --compact` or `--max-depth 5 -i --compact` and drill in with `--root @ref` instead of full depth-10 dumps, and omit `--include-bounds` unless coordinates are needed.\n"
                "- Act via semantic AX refs (`set-value`, `type` without `--interval-ms`, `select`, `check`/`uncheck`, `toggle`, `click` — avoid redundant `click` before `set-value`/`type`). Do NOT use `agent-desktop batch` for required action/observation evidence — `omb-runner` treats `batch` as opaque for background/merge receipts; use standalone commands.\n"
                "- Re-observe post-state after every action using lightweight `agent-desktop get <ref>` / `is <ref>` (or scoped `find` / `snapshot --root @ref`) instead of full-window re-snapshots.\n"
                "- Never switch to `--headed` on headless failure. If a case requires physical focus/drag/hover or fails semantic AX, mark that case `status: \"blocked\"` with `blocker.reason` mentioning `requires_headed_live_screen`.\n"
                f"- Capture screenshots with positional path syntax: `agent-desktop screenshot --app <App> <path>` (never pass `-o`, never omit `<path>` to avoid base64 stdout dumps). Save all screenshots into `{artifacts_dir}` and inspect them visually before marking any visual/UI case `passed`."
            )
        return (
            "GUI Backend: `agent-desktop` (AUTHORIZED LIVE-SCREEN `--headed` MODE)\n"
            f"- Use `agent-desktop --headed` from PATH (session `{handle.session_id}` is pre-bound; operator has explicitly authorized foreground OS focus).\n"
            "- Observe efficiently: always filter `list-windows --app <App>` (use `list-apps` if unknown), prefer `find --app <App> --role <role> --name <name> --exact --first` (or `--native-id`), use `--skeleton` or `--max-depth 5 -i --compact` + `--root @ref` on dense windows, omit unneeded `--include-bounds` or `--interval-ms`, and verify single-element post-state with `get`/`is`.\n"
            "- Follow observe -> act -> verify: inspect `disposition.delivery` and `disposition.retry` before retrying any action (only retry when `retry == \"safe\"`).\n"
            "- Verify post-action live UI state AND inspect screenshots visually before marking cases `passed`.\n"
            f"- Capture screenshots with positional path syntax: `agent-desktop screenshot --app <App> <path>` (never pass `-o`, never omit `<path>`). Save all screenshots into `{artifacts_dir}`.\n"
            "- Close any isolated test app windows you launched when verification finishes."
        )

    def audit_trace(self, handle: GuiSessionHandle) -> GuiTraceAudit:
        events: list[dict] = []
        violations: list[str] = []
        obs_calls = 0
        act_calls = 0
        if handle.audit_log_path.is_file():
            for raw in handle.audit_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                events.append(ev)
                if ev.get("policy_violation"):
                    violations.append(str(ev["policy_violation"]))
                if handle.mode == "background" and ev.get("headed"):
                    violations.append("background_trace_contains_headed")
                cmd = ev.get("command")
                if cmd in AGENT_DESKTOP_OBSERVATION_COMMANDS:
                    obs_calls += 1
                elif cmd in AGENT_DESKTOP_ACTION_COMMANDS:
                    act_calls += 1
        return GuiTraceAudit(
            backend=self.name,
            mode=handle.mode,
            total_calls=len(events),
            observation_calls=obs_calls,
            action_calls=act_calls,
            policy_violations=tuple(sorted(set(violations))),
            raw_events=tuple(events),
        )


class CuaDriverBackend:
    name = "cua"

    def check_readiness(self, config: RunnerConfig, mode: str) -> GuiBackendReadiness:
        binary = Path(config.cua_driver_bin)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="cua_driver_not_installed",
                details={"binary": str(binary)},
                next_step="install standalone CuaDriver.app (`curl -fsSL https://cua.ai/driver/install.sh | bash`) or set OMB_CUA_DRIVER_BIN",
            )
        argv = [str(binary), "permissions", "status", "--json"]
        if config.cua_driver_socket:
            argv = [str(binary), "status", "--socket", config.cua_driver_socket]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="cua_driver_probe_failed",
                details={"binary": str(binary), "error": str(exc)},
                next_step="verify standalone CuaDriver.app installation and permissions",
            )

        if config.cua_driver_socket:
            if proc.returncode == 0:
                return GuiBackendReadiness(
                    backend=self.name,
                    ready=True,
                    reason=None,
                    details={"binary": str(binary), "socket": config.cua_driver_socket},
                )
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="cua_driver_socket_unavailable",
                details={"socket": config.cua_driver_socket, "output": (proc.stdout or proc.stderr)[:400]},
                next_step="ensure the configured OMB_CUA_DRIVER_SOCKET daemon is running",
            )

        parsed = _parse_last_json_object(proc.stdout) or _parse_last_json_object(proc.stderr)
        if not isinstance(parsed, dict):
            return GuiBackendReadiness(
                backend=self.name,
                ready=False,
                reason="cua_driver_permissions_unparseable",
                details={"exit_code": proc.returncode, "output": (proc.stdout or proc.stderr)[:400]},
                next_step="run `cua-driver permissions status --json` to diagnose",
            )

        status_val = str(parsed.get("status") or "").lower()
        ax_ok = parsed.get("accessibility") in (True, "granted") or (
            isinstance(parsed.get("accessibility"), dict) and parsed["accessibility"].get("state") == "granted"
        )
        sr_ok = parsed.get("screen_recording") in (True, "granted") or (
            isinstance(parsed.get("screen_recording"), dict) and parsed["screen_recording"].get("state") == "granted"
        )
        if status_val in ("granted", "ok", "ready") or (ax_ok and sr_ok):
            return GuiBackendReadiness(
                backend=self.name,
                ready=True,
                reason=None,
                details={"binary": str(binary), **parsed},
            )
        return GuiBackendReadiness(
            backend=self.name,
            ready=False,
            reason=str(parsed.get("reason") or "cua_driver_not_ready"),
            details=parsed,
            next_step=str(parsed.get("next_step") or "run `cua-driver permissions grant`"),
        )

    def prepare_session(
        self,
        config: RunnerConfig,
        *,
        run_id: str,
        role: str,
        attempt: int,
        mode: str,
        run_dir: Path,
        artifacts_dir: Path,
    ) -> GuiSessionHandle:
        safe_role = gui_role_token(role)
        session_id = _gui_session_id(run_id, role, attempt)
        state_dir = run_dir / "gui-state" / safe_role
        bin_dir = state_dir / "bin"
        logs_dir = run_dir / "logs"
        for d in (state_dir, bin_dir, logs_dir, artifacts_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)

        audit_log_path = logs_dir / f"gui-{safe_role}-attempt-{attempt}.audit.jsonl"
        trace_path = audit_log_path
        _reset_session_logs(audit_log_path, trace_path)
        shim_path = bin_dir / "cua-driver"
        _write_executable_script(
            shim_path,
            _build_cua_driver_shim(
                python_bin=config.python_bin,
                real_bin=config.cua_driver_bin,
                mode=mode,
                session_id=session_id,
                audit_log_path=str(audit_log_path),
                socket_path=config.cua_driver_socket,
            ),
        )
        orig_path = os.environ.get("PATH", "/opt/homebrew/bin:/usr/bin:/bin")
        env_overrides_list = [
            ("PATH", f"{bin_dir}:{orig_path}"),
            ("OMB_GUI_BACKEND", self.name),
            ("OMB_GUI_MODE", mode),
            ("OMB_GUI_SESSION", session_id),
            ("OMB_GUI_ARTIFACTS_DIR", str(artifacts_dir)),
        ]
        if config.cua_driver_socket:
            env_overrides_list.append(("OMB_CUA_DRIVER_SOCKET", config.cua_driver_socket))
        return GuiSessionHandle(
            backend=self.name,
            mode=mode,
            session_id=session_id,
            state_dir=state_dir,
            bin_dir=bin_dir,
            audit_log_path=audit_log_path,
            trace_path=trace_path,
            env_overrides=tuple(env_overrides_list),
        )

    def build_tool_instructions(self, handle: GuiSessionHandle, *, artifacts_dir: Path) -> str:
        if handle.mode == "background":
            return (
                "GUI Backend: `cua-driver` (STRICT BACKGROUND NON-INTRUSIVE MODE)\n"
                f"- Use `cua-driver call <tool> '<json>'` from PATH (policy+audit shim pre-configured for session `{handle.session_id}`).\n"
                "- Prefer `launch_app` (background), `agent_display` (virtual off-screen display + `set_window_frame`), `get_window_state --screenshot-out-file <path>`, AX `element_token` clicks, and `delivery_mode: \"background\"` with standalone action calls. A `run_steps` batch cannot prove individual step success for merge evidence.\n"
                "- FORBIDDEN in background mode: `bring_to_front`, `get_desktop_state`, `move_cursor`, and `delivery_mode: \"foreground\"`. The shim will refuse them.\n"
                "- If a case genuinely requires physical foreground focus/interaction, do NOT escalate; mark that case `status: \"blocked\"` with `blocker.reason` mentioning `requires_headed_live_screen`.\n"
                f"- Save all window screenshots into `{artifacts_dir}` and inspect them visually before marking any visual/UI case `passed`."
            )
        return (
            "GUI Backend: `cua-driver` (AUTHORIZED LIVE-SCREEN MODE)\n"
            f"- Use `cua-driver call <tool> '<json>'` from PATH (session `{handle.session_id}`, foreground focus authorized).\n"
            f"- Save all screenshots into `{artifacts_dir}` and verify live state after every action."
        )

    def audit_trace(self, handle: GuiSessionHandle) -> GuiTraceAudit:
        events: list[dict] = []
        violations: list[str] = []
        obs_calls = 0
        act_calls = 0
        if handle.audit_log_path.is_file():
            for raw in handle.audit_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                events.append(ev)
                if ev.get("policy_violation"):
                    violations.append(str(ev["policy_violation"]))
                tool = ev.get("tool")
                if tool in CUA_OBSERVATION_TOOLS:
                    obs_calls += 1
                if tool in CUA_ACTION_TOOLS:
                    act_calls += 1
        return GuiTraceAudit(
            backend=self.name,
            mode=handle.mode,
            total_calls=len(events),
            observation_calls=obs_calls,
            action_calls=act_calls,
            policy_violations=tuple(sorted(set(violations))),
            raw_events=tuple(events),
        )


BACKENDS: dict[str, GuiBackend] = {
    "agent-desktop": AgentDesktopBackend(),
    "cua": CuaDriverBackend(),
}


def resolve_gui_backend(
    config: RunnerConfig,
    *,
    requested_backend: str = "auto",
    mode: str = "background",
) -> tuple[GuiBackend | None, GuiBackendReadiness, str | None]:
    """Resolve and check readiness for the requested GUI backend (`auto` | `cua` | `agent-desktop`)."""
    if requested_backend not in VALID_GUI_BACKENDS:
        raise ValueError(f"unsupported_gui_backend:{requested_backend}")
    if mode not in VALID_GUI_MODES:
        raise ValueError(f"unsupported_gui_mode:{mode}")

    if requested_backend != "auto":
        backend = BACKENDS[requested_backend]
        readiness = backend.check_readiness(config, mode)
        return (backend if readiness.ready else None), readiness, None

    if mode == "background":
        cua = BACKENDS["cua"]
        cua_ready = cua.check_readiness(config, mode)
        if cua_ready.ready:
            return cua, cua_ready, None
        ad = BACKENDS["agent-desktop"]
        ad_ready = ad.check_readiness(config, mode)
        if ad_ready.ready:
            fallback_note = f"cua->agent-desktop ({cua_ready.reason or 'unavailable'})"
            return ad, ad_ready, fallback_note
        return None, GuiBackendReadiness(
            backend="auto",
            ready=False,
            reason=f"no_ready_gui_background_backend (cua={cua_ready.reason}; agent-desktop={ad_ready.reason})",
            details={"cua": cua_ready.details, "agent_desktop": ad_ready.details},
            next_step=cua_ready.next_step or ad_ready.next_step,
        ), None

    # mode == "live": default to agent-desktop (--headed)
    ad = BACKENDS["agent-desktop"]
    ad_ready = ad.check_readiness(config, mode)
    if ad_ready.ready:
        return ad, ad_ready, None
    return None, ad_ready, None
