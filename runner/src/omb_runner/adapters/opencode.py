"""OpenCode (`opencode run`) CLI adapter."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path

from ..config import RunnerConfig
from .base import (
    AdapterCommand,
    CliRequest,
    extract_expected_from_envelope,
    extract_last_expected_result,
    extract_session_id_from_obj,
    is_error_envelope,
    looks_like_expected_result,
    sanitize_utf8_value,
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MCP_RESERVED_KEYS = frozenset({"servers", "enabled", "disabled"})
_PLUGIN_KEYS = frozenset({"plugins", "plugin"})
_RESET_EVENT_TYPES = frozenset(
    {"step_start", "tool_use", "tool_call", "tool_result", "tool", "retry", "error", "turn.failed"}
)


@dataclass
class OpenCodeReviewProgress:
    session_id: str | None = None
    waiting_jobs: dict[str, str] = field(default_factory=dict)
    launched_jobs: dict[str, str] = field(default_factory=dict)
    report: dict | None = None
    report_timestamp: int | None = None
    report_is_current: bool = False


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def read_review_progress(path: Path) -> OpenCodeReviewProgress:
    """Read a snapshot of complete events from the standalone parent session."""
    progress = OpenCodeReviewProgress()
    chunks: list[str] = []
    message_id = None
    with path.open("rb") as stream:
        remaining = os.fstat(stream.fileno()).st_size
        while remaining > 0:
            line = stream.readline(remaining)
            if not line.endswith(b"\n"):
                break
            remaining -= len(line)
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict):
                continue
            kind, sid = event.get("type"), event.get("sessionID")
            if not progress.session_id and kind == "step_start" and isinstance(sid, str):
                progress.session_id = sid
            if not progress.session_id or sid != progress.session_id:
                continue
            if kind == "background_wait":
                jobs = event.get("jobs")
                progress.waiting_jobs = {
                    job["id"]: job["title"] for job in jobs
                    if isinstance(job, dict) and job.get("kind") == "subagent"
                    and isinstance(job.get("id"), str) and isinstance(job.get("title"), str)
                } if isinstance(jobs, list) else {}
                continue
            progress.waiting_jobs.clear()
            part = event.get("part")
            if kind in ("step_start", "tool_use", "retry", "error"):
                chunks.clear()
                message_id = None
                progress.report_is_current = False
            if not isinstance(part, dict):
                continue
            if kind == "tool_use" and part.get("tool") == "subagent":
                state = _object(part.get("state"))
                metadata = _object(_object(state.get("metadata")).get("metadata"))
                child = metadata.get("sessionID")
                title = _object(state.get("input")).get("description")
                if state.get("status") == "completed" and isinstance(child, str) and isinstance(title, str):
                    progress.launched_jobs.setdefault(child, title)
            if kind == "text" and isinstance(part.get("text"), str):
                progress.report_is_current = False
                if part.get("messageID") != message_id:
                    chunks.clear()
                    message_id = part.get("messageID")
                chunks.append(part["text"])
            if kind == "step_finish" and message_id and part.get("messageID") == message_id:
                if part.get("reason") == "stop":
                    try:
                        report = json.loads("".join(chunks))
                    except ValueError:
                        report = None
                    if isinstance(report, dict):
                        progress.report = report
                        progress.report_timestamp = event.get("timestamp")
                        progress.report_is_current = True
                chunks.clear()
                message_id = None
    return progress


def _read_json_dict(config_path: Path) -> dict | None:
    if not config_path.is_file():
        return None
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _collect_mcp_server_names(config_path: Path) -> set[str]:
    raw = _read_json_dict(config_path)
    if not raw:
        return set()
    mcp = raw.get("mcp")
    if not isinstance(mcp, dict):
        return set()
    names: set[str] = set()
    servers = mcp.get("servers")
    if isinstance(servers, dict):
        for key in servers:
            if isinstance(key, str) and key.strip():
                names.add(key)
    for key, val in mcp.items():
        if isinstance(key, str) and key.strip() and key not in _MCP_RESERVED_KEYS and isinstance(val, dict):
            names.add(key)
    return names


def _plugin_entry_name(entry) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("package"), str):
        return entry["package"]
    if isinstance(entry, list) and entry and isinstance(entry[0], str):
        return entry[0]
    return ""


def _should_keep_plugin_for_model(entry, model: str) -> bool:
    name = _plugin_entry_name(entry).lower()
    if model.startswith("google/") and "antigravity-auth" in name:
        return True
    return False


def _ensure_isolated_config_dir(state_dir: Path) -> Path:
    isolated = state_dir / "opencode-isolated"
    if isolated.is_symlink():
        raise OSError(f"refusing symlink opencode isolated config dir: {isolated}")
    isolated.mkdir(parents=True, exist_ok=True, mode=0o700)
    return isolated


def _build_runtime_env(
    repo_root: str,
    model: str = "",
    state_dir: Path | None = None,
) -> tuple[tuple[str, str], ...]:
    keep_mcp = os.environ.get("OMB_OPENCODE_KEEP_MCP", "").strip().lower() in _TRUTHY
    keep_plugins = os.environ.get("OMB_OPENCODE_KEEP_PLUGINS", "").strip().lower() in _TRUTHY

    config_paths: list[Path] = []
    explicit_cfg = os.environ.get("OPENCODE_CONFIG", "").strip()
    if explicit_cfg:
        config_paths.append(Path(explicit_cfg).expanduser())
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base_cfg_dir = Path(xdg_cfg).expanduser() if xdg_cfg else (Path.home() / ".config")
    user_cfg_path = base_cfg_dir / "opencode" / "opencode.json"
    config_paths.append(user_cfg_path)
    if repo_root:
        repo_path = Path(repo_root)
        config_paths.append(repo_path / "opencode.json")
        config_paths.append(repo_path / ".opencode" / "opencode.json")

    server_names: set[str] = set()
    if not keep_mcp:
        for cfg_path in config_paths:
            server_names.update(_collect_mcp_server_names(cfg_path))

    user_cfg = _read_json_dict(user_cfg_path) or {}
    user_plugins_raw = user_cfg.get("plugins")
    if not isinstance(user_plugins_raw, list):
        user_plugins_raw = user_cfg.get("plugin") if isinstance(user_cfg.get("plugin"), list) else []
    isolate_plugins = (not keep_plugins) and bool(user_plugins_raw) and (state_dir is not None)

    if not server_names and not isolate_plugins:
        return ()

    merged: dict = {}
    if isolate_plugins:
        for k, v in user_cfg.items():
            if k in _PLUGIN_KEYS or k == "mcp":
                continue
            merged[k] = v
        kept_plugins = [e for e in user_plugins_raw if _should_keep_plugin_for_model(e, model)]
        if kept_plugins:
            merged["plugins"] = kept_plugins

    existing_raw = os.environ.get("OPENCODE_CONFIG_CONTENT", "").strip()
    if existing_raw:
        try:
            parsed = json.loads(existing_raw)
            if isinstance(parsed, dict):
                merged.update(parsed)
        except ValueError:
            pass

    if server_names:
        mcp_section = merged.get("mcp")
        if not isinstance(mcp_section, dict):
            mcp_section = {}
        else:
            mcp_section = dict(mcp_section)
        existing_servers = mcp_section.get("servers")
        existing_server_keys = set(existing_servers.keys()) if isinstance(existing_servers, dict) else set()

        for name in sorted(server_names):
            if name in mcp_section or name in existing_server_keys:
                continue
            mcp_section[name] = {"type": "local", "command": ["true"], "enabled": False}
        merged["mcp"] = mcp_section

    env_items: list[tuple[str, str]] = []
    if isolate_plugins and state_dir is not None:
        iso_dir = _ensure_isolated_config_dir(state_dir)
        env_items.append(("OPENCODE_CONFIG_DIR", str(iso_dir)))
    if merged:
        env_items.append(("OPENCODE_CONFIG_CONTENT", json.dumps(merged, separators=(",", ":"))))
    return tuple(env_items)


def _build_mcp_disable_env(repo_root: str) -> tuple[tuple[str, str], ...]:
    return _build_runtime_env(repo_root)


class OpencodeAdapter:
    name = "opencode"

    def preflight(self, req: CliRequest) -> str | None:
        if not req.model or "/" not in req.model or any(ch.isspace() for ch in req.model):
            return "opencode_model_missing_provider_prefix"
        return None

    def build_command(self, req: CliRequest, config: RunnerConfig, last_message_path: str) -> AdapterCommand:
        argv = [
            config.opencode_bin,
            "run",
            "--standalone",
            "--format",
            "json",
            "--model",
            req.model,
            "--agent",
            "plan" if req.read_only else "build",
            "--archived",
        ]
        if not req.read_only:
            argv.append("--auto")
        if req.resume_session_id:
            argv.extend(["--session", req.resume_session_id])
        argv.extend(["--", req.prompt])
        return AdapterCommand(
            argv=argv,
            cwd=req.repo_root,
            stdin_text=None,
            last_message_path=None,
            env_overrides=_build_runtime_env(req.repo_root, req.model, config.state_dir),
        )

    def parse_output(self, req: CliRequest, stdout_tail: str, last_message_path: str | None) -> tuple[str | None, dict | None]:
        session_id = None
        parent_session_id = None

        try:
            whole = json.loads(stdout_tail.strip())
        except ValueError:
            whole = None
        objs: list[dict | None] = [whole] if isinstance(whole, dict) else []
        if not objs:
            for raw_line in stdout_tail.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if not line.startswith("{"):
                    objs.append(None)
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    objs.append(None)
                    continue
                objs.append(obj if isinstance(obj, dict) else None)

        saw_step_protocol = False
        step_open = False
        step_msgs: dict[str, list[str]] = {}
        step_order: list[str] = []
        final_result: dict | None = None

        for obj in objs:
            if obj is None:
                step_msgs.clear()
                step_order.clear()
                final_result = None
                step_open = False
                continue
            kind = obj.get("type") if isinstance(obj.get("type"), str) else None
            raw_ev_sid = obj.get("sessionID")
            ev_sid = raw_ev_sid if isinstance(raw_ev_sid, str) and raw_ev_sid else None
            if not saw_step_protocol and (kind in ("step_start", "step_finish") or kind in _RESET_EVENT_TYPES):
                saw_step_protocol = True
                step_msgs.clear()
                step_order.clear()
                final_result = None
                step_open = False
            if not parent_session_id and kind == "step_start" and ev_sid:
                parent_session_id = ev_sid
            if saw_step_protocol:
                if (kind in ("error", "retry") or is_error_envelope(obj)) and ev_sid is None:
                    step_msgs.clear()
                    step_order.clear()
                    final_result = None
                    step_open = False
                    continue
                if not parent_session_id or ev_sid != parent_session_id:
                    continue

            sid = extract_session_id_from_obj(obj)
            if sid:
                session_id = sid

            if kind == "background_wait":
                continue

            if is_error_envelope(obj):
                step_msgs.clear()
                step_order.clear()
                final_result = None
                step_open = False
                continue

            if kind in _RESET_EVENT_TYPES:
                step_msgs.clear()
                step_order.clear()
                final_result = None
                step_open = kind == "step_start"
                continue

            if kind == "step_finish":
                part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
                raw_reason = part.get("reason") if "reason" in part else obj.get("reason")
                raw_mid = part.get("messageID") if "messageID" in part else obj.get("messageID")
                finish_mid = raw_mid if isinstance(raw_mid, str) and raw_mid else None
                if step_open and raw_reason == "stop" and finish_mid is not None and finish_mid in step_msgs:
                    final_result = extract_last_expected_result("".join(step_msgs[finish_mid]), req.result_kind)
                else:
                    final_result = None
                step_msgs.clear()
                step_order.clear()
                step_open = False
                continue

            if not saw_step_protocol and looks_like_expected_result(obj, req.result_kind):
                step_msgs.clear()
                step_order.clear()
                step_open = False
                final_result = sanitize_utf8_value(obj)
                continue

            part = obj.get("part")
            if kind in (None, "text") and isinstance(part, dict) and isinstance(part.get("text"), str):
                final_result = None
                step_open = True
                raw_mid = part.get("messageID") if "messageID" in part else obj.get("messageID")
                mid = raw_mid if isinstance(raw_mid, str) and raw_mid else None
                if saw_step_protocol:
                    if mid is not None:
                        if mid not in step_msgs:
                            step_msgs[mid] = []
                            step_order.append(mid)
                        step_msgs[mid].append(part["text"])
                else:
                    key = mid or "_default"
                    if key not in step_msgs:
                        step_msgs[key] = []
                        step_order.append(key)
                    step_msgs[key].append(part["text"])
                continue

            if not saw_step_protocol and kind is None:
                step_msgs.clear()
                step_order.clear()
                step_open = False
                final_result = extract_expected_from_envelope(
                    obj,
                    ("structured_output", "text", "content", "message", "result"),
                    req.result_kind,
                )
                continue

            final_result = None
            if not (saw_step_protocol and step_open and kind in ("reasoning", "thinking")):
                step_msgs.clear()
                step_order.clear()
                step_open = False

        if step_open:
            if saw_step_protocol:
                return session_id, None
            if step_order:
                joined = "".join(step_msgs[step_order[-1]])
                return session_id, extract_last_expected_result(joined, req.result_kind)
            return session_id, None
        return session_id, final_result
