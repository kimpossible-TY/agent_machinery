"""OpenCode (`opencode run`) CLI adapter."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path

from ..config import RunnerConfig
from ..opencode_stream import (
    RESET_EVENT_TYPES as _RESET_EVENT_TYPES,
    _child_prefix,
    _is_diagnostic_event,
    _object,
    classify_single_envelope,
    decode_event_line,
    extract_single_json_object,
    finishes_response,
    has_response_text,
    extract_session_id_from_obj as raw_session_id,
    response_message_id,
    worker_output,
)
from ..utf8_safe import sanitize_utf8_value
from .base import (
    AdapterCommand,
    CliRequest,
    extract_expected_from_envelope,
    extract_last_expected_result,
    extract_session_id_from_obj,
    is_error_envelope,
    looks_like_expected_result,
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MCP_RESERVED_KEYS = frozenset({"servers", "enabled", "disabled"})
_PLUGIN_KEYS = frozenset({"plugins", "plugin"})


def _event_kind(obj: dict) -> str | None:
    kind = obj.get("type")
    return kind if isinstance(kind, str) else None


def _is_sessionless_reset_event(kind: str | None, obj: dict, ev_sid: str | None) -> bool:
    return (kind in ("error", "retry") or is_error_envelope(obj)) and ev_sid is None


def _step_field(obj: dict, key: str):
    part = obj.get("part")
    if isinstance(part, dict) and key in part:
        return part.get(key)
    return obj.get(key)


@dataclass
class OpenCodeReviewProgress:
    session_id: str | None = None
    waiting_jobs: dict[str, str] = field(default_factory=dict)
    pending_at_report: set[str] = field(default_factory=set)
    launched_jobs: dict[str, str] = field(default_factory=dict)
    report: dict | None = None
    report_message_id: str | None = None
    report_timestamp: int | None = None
    report_is_current: bool = False
    provider_error: str | None = None


def _sanitize_progress(progress: OpenCodeReviewProgress) -> OpenCodeReviewProgress:
    """Sanitize every returned field uniformly at the boundary."""
    progress.session_id = sanitize_utf8_value(progress.session_id)
    progress.waiting_jobs = sanitize_utf8_value(progress.waiting_jobs)
    progress.launched_jobs = sanitize_utf8_value(progress.launched_jobs)
    progress.pending_at_report = {sanitize_utf8_value(v) for v in progress.pending_at_report}
    progress.report = sanitize_utf8_value(progress.report)
    progress.report_message_id = sanitize_utf8_value(progress.report_message_id)
    progress.provider_error = sanitize_utf8_value(progress.provider_error)
    return progress


def _extract_progress_report(raw_text: str) -> dict | None:
    """Parse the sole top-level JSON object in a finished report text."""
    report = extract_single_json_object(raw_text)
    if isinstance(report, dict) and not is_error_envelope(report):
        return sanitize_utf8_value(report)
    return None


EGM_EVENT_LIMIT = 8 * 1024 * 1024
EGM_LOG_LIMIT = 64 * 1024 * 1024
EGM_RECORD_LIMIT = 100_000


def _overflow_progress(stream, size, parent, final, failed=False):
    """Recover only provider diagnostics from bounded complete JSONL records."""
    result = OpenCodeReviewProgress()
    parent = sanitize_utf8_value(parent) if parent else None
    if not final:
        return result
    window = 256 * 1024
    retry_only = True
    response_id = None
    response_part_id = None
    stream.seek(0)
    if not parent:
        pre_start = []
        for line in stream.read(min(size, window)).split(b"\n")[:-1]:
            try:
                event = _object(json.loads(line))
            except (ValueError, UnicodeError, RecursionError):
                continue
            sid = raw_session_id(event)
            if event.get("type") == "step_start" and sid:
                parent = sid
                for esid, text, ekind in pre_start:
                    if esid in (None, parent):
                        if ekind != "retry":
                            retry_only = False
                        result.provider_error = ((result.provider_error or "") + "\n" + text)[-65536:]
                break
            if _is_diagnostic_event(event, failed=failed):
                pre_start.append((sid, json.dumps(event, ensure_ascii=False), event.get("type")))
    if not parent:
        # No step_start in the opening window: startup diagnostics are
        # preserved like worker_output does (shared attribution rule).
        # Events carrying another session id are still never promoted
        # once a parent is known; here none was ever established.
        if pre_start:
            result.provider_error = "\n".join(text for _, text, _ in pre_start)[-65536:]
        return _sanitize_progress(result)
    start = max(0, size - window)
    stream.seek(start)
    for line in stream.read(size - start).split(b"\n")[int(bool(start)):]:
        try:
            event = _object(json.loads(line))
        except (ValueError, UnicodeError, RecursionError):
            continue
        sid = raw_session_id(event)
        diagnostic = _is_diagnostic_event(event, failed=failed)
        if sid != parent and (sid or not diagnostic):
            continue
        if diagnostic:
            if event.get("type") != "retry":
                retry_only = False
            response_id = None
            response_part_id = None
            result.provider_error = ((result.provider_error or "") + "\n" + json.dumps(event, ensure_ascii=False))[-65536:]
        elif event.get("type") in _RESET_EVENT_TYPES:
            response_id = None
            response_part_id = None
        elif event.get("type") == "text":
            part = _object(event.get("part"))
            if event.get("part") is None or not isinstance(part.get("text"), str):
                response_id = None
                response_part_id = None
            else:
                mid = response_message_id(event, part)
                pid = part.get("id") if isinstance(part.get("id"), str) else None
                if pid != response_part_id or response_id != mid:
                    response_id = None
                    response_part_id = pid
                if has_response_text(part.get("text")):
                    response_id = mid
        elif event.get("type") == "step_finish":
            if response_id and retry_only and finishes_response(event, response_id):
                result.provider_error = None
            # Any step_finish (stop or not) closes the response; a
            # non-stop finish must not let later diagnostics be cleared
            # by text retained before it.
            response_id = None
            response_part_id = None
        elif event.get("type") in ("thinking", "reasoning"):
            pass
        else:
            # Unknown/non-response event kinds (patch, synthetic, ...)
            # break the response just like reset types do in
            # read_review_progress, so retry diagnostics cannot be
            # cleared across them by stale retained text.
            response_id = None
            response_part_id = None
    return _sanitize_progress(result)


def read_review_progress(path: Path, *, final=False, failed=False) -> OpenCodeReviewProgress:
    """Read a snapshot of complete events from the standalone parent session."""
    progress = OpenCodeReviewProgress()
    invalid_stream = False
    chunks: list[str] = []
    message_size = job_size = 0
    message_id = None
    part_id = None
    pre_parent_errors: list[tuple] = []
    provider_retry_only = True
    text_since_failure = False
    with path.open("rb") as stream:
        remaining = size = os.fstat(stream.fileno()).st_size
        if remaining > EGM_LOG_LIMIT:
            return _overflow_progress(stream, size, None, final, failed)
        records = 0
        while remaining > 0:
            records += 1
            if records > EGM_RECORD_LIMIT:
                return _overflow_progress(stream, size, progress.session_id, final, failed)
            line = stream.readline(min(remaining, EGM_EVENT_LIMIT + 1))
            if len(line) > EGM_EVENT_LIMIT:
                return _overflow_progress(stream, size, progress.session_id, final, failed)
            if not final and not line.endswith(b"\n"):
                break
            remaining -= len(line)
            try:
                event = decode_event_line(line)
            except (ValueError, UnicodeError, RecursionError):
                if not _child_prefix(line, progress.session_id):
                    invalid_stream = True
                    progress.waiting_jobs.clear()
                    part_id = None
                continue
            if event is None:
                if line.strip() and progress.session_id:
                    progress.report_is_current = False
                    progress.waiting_jobs.clear()
                    chunks.clear()
                    message_id = None
                    part_id = None
                continue
            kind, sid = _event_kind(event), raw_session_id(event)
            diagnostic = _is_diagnostic_event(event, failed=failed)
            established = bool(progress.session_id)
            if not established and kind == "step_start" and isinstance(sid, str):
                progress.session_id = sid
                # Provider failures may precede the first step_start. Keep
                # those belonging to this parent (or unattributed), but
                # never let a child session's error authorize a quota pause
                # or establish the parent identity.
                matching = [(text, ekind) for esid, text, ekind in pre_parent_errors if esid in (None, sid)]
                pre_parent_errors = []
                if matching:
                    provider_retry_only = all(ekind == "retry" for _, ekind in matching)
                    progress.provider_error = ("\n".join(text for text, _ in matching))[-65536:]
            elif not established and diagnostic:
                pre_parent_errors.append((sid, json.dumps(event, ensure_ascii=False), kind))
                if sum(len(text) for _, text, _ in pre_parent_errors) > 65536:
                    pre_parent_errors = pre_parent_errors[-1:]
                continue
            if sid and not progress.session_id:
                continue
            if progress.session_id and sid != progress.session_id and (sid or not diagnostic):
                continue
            if kind == "step_start" and sid and sid == progress.session_id:
                invalid_stream = False
            if diagnostic and kind not in ("error", "retry"):
                kind = "error"
            if kind in ("error", "retry"):
                if kind != "retry":
                    provider_retry_only = False
                text_since_failure = False
                progress.provider_error = ((progress.provider_error or "") + "\n" + json.dumps(event, ensure_ascii=False))[-65536:]
            elif kind == "step_start":
                text_since_failure = False
            if not progress.session_id:
                continue
            if kind == "background_wait":
                jobs = event.get("jobs")
                progress.waiting_jobs = {
                    job["id"]: job["title"] for job in jobs
                    if isinstance(job, dict) and job.get("kind") == "subagent"
                    and isinstance(job.get("id"), str) and isinstance(job.get("title"), str)
                } if isinstance(jobs, list) else {}
                for child in progress.waiting_jobs.keys() - progress.pending_at_report:
                    job_size += len(child) + 1
                if job_size > EGM_EVENT_LIMIT:
                    return _overflow_progress(stream, size, progress.session_id, final, failed)
                progress.pending_at_report.update(progress.waiting_jobs)
                continue
            progress.waiting_jobs.clear()
            part = event.get("part")
            if kind == "step_finish" and part is None:
                part = event
            if kind in _RESET_EVENT_TYPES or kind not in ("text", "step_finish", "reasoning", "thinking"):
                chunks.clear()
                message_id = None
                part_id = None
                progress.report_is_current = False
            if kind == "step_finish" or (kind in ("thinking", "reasoning") and not message_id):
                progress.report_is_current = False
            if kind == "text" and not (isinstance(part, dict) and isinstance(part.get("text"), str)):
                # Malformed text invalidates any prior report/message.
                chunks.clear()
                message_id = None
                part_id = None
                progress.report_is_current = False
                continue
            if not isinstance(part, dict):
                continue
            if kind == "tool_use" and part.get("tool") == "subagent":
                state = _object(part.get("state"))
                metadata = _object(_object(state.get("metadata")).get("metadata"))
                child = metadata.get("sessionID")
                title = _object(state.get("input")).get("description")
                if state.get("status") == "completed" and isinstance(child, str) and isinstance(title, str):
                    if child not in progress.launched_jobs:
                        job_size += len(child) + len(title) + 1
                        if job_size > EGM_EVENT_LIMIT:
                            return _overflow_progress(stream, size, progress.session_id, final, failed)
                        progress.launched_jobs[child] = title
            if invalid_stream:
                continue
            if kind == "text" and isinstance(part.get("text"), str):
                text_since_failure = True
                progress.report_is_current = False
                # Fragments join only within the same part; a new part in
                # the same message replaces, never extends, the prior part.
                new_part = part.get("id") if isinstance(part.get("id"), str) else None
                mid = response_message_id(event, part)
                if mid != message_id or new_part != part_id:
                    chunks.clear()
                    message_id = mid
                    part_id = new_part
                message_size = (message_size if chunks else 0) + len(part["text"]) + 1
                if message_size > EGM_EVENT_LIMIT:
                    return _overflow_progress(stream, size, progress.session_id, final, failed)
                chunks.append(part["text"])
            if kind == "step_finish" and message_id:
                if isinstance(message_id, str) and finishes_response(event, message_id):
                    if provider_retry_only and text_since_failure and any(map(has_response_text, chunks)):
                        # Recovered retry: text was emitted after it and
                        # the step completed, so it must not poison quota
                        # classification even if the text is not valid JSON.
                        progress.provider_error = None
                        text_since_failure = False
                    report = _extract_progress_report("".join(chunks))
                    if isinstance(report, dict):
                        progress.pending_at_report.clear()
                        progress.report_message_id = message_id
                        progress.report = report
                        progress.report_timestamp = event.get("timestamp")
                        progress.report_is_current = True
                chunks.clear()
                message_id = None
                part_id = None
    if not progress.session_id and not progress.provider_error:
        # Shared startup-attribution rule (see worker_output): when no
        # step_start ever establishes a parent session, diagnostics that
        # preceded it cannot be child-session failures (children only
        # exist after a parent step starts), so the buffered startup
        # failures are the provider error. Once a parent is established,
        # child-session diagnostics are excluded by exact id above.
        if pre_parent_errors:
            progress.provider_error = "\n".join(text for _, text, _ in pre_parent_errors)[-65536:]
    if invalid_stream:
        return _sanitize_progress(OpenCodeReviewProgress(provider_error=progress.provider_error))
    return _sanitize_progress(progress)


def completed_review_jobs(progress, transcript):
    """Only parent-session completion notices before the final answer count."""
    sid = progress.session_id
    if not sid or not progress.report_message_id:
        return set()
    transcript = _object(transcript)
    messages = transcript.get("messages")
    if _object(transcript.get("info")).get("id") != sid or not isinstance(messages, list):
        return set()
    done = set()
    found = False
    for entry in messages:
        message = _object(entry)
        info = _object(message.get("info")) or message
        if info.get("id") == progress.report_message_id:
            if found or (info.get("type") or info.get("role")) != "assistant":
                return set()
            found = True
            continue
        if found:
            if (info.get("type") or info.get("role")) == "assistant":
                return set()
            continue
        if info.get("type") != "synthetic" and info.get("role") != "synthetic":
            continue
        metadata = _object(info.get("metadata"))
        child = metadata.get("childID")
        if metadata.get("source") != "subagent" or not isinstance(child, str):
            continue
        # Outstanding descendants can leave the envelope running even after
        # the immediate child has finished. Only the envelope can attest state.
        prefix = f'<background-result kind="subagent" sessionID="{child}" state="completed"'
        text = info.get("text")
        title = progress.launched_jobs.get(child)
        body = ""
        closing = "</background-result>"
        if isinstance(text, str) and text.rstrip().endswith(closing):
            for header in (prefix + ">", f'{prefix} description="{title}">'):
                if text.startswith(header):
                    body = text.rstrip()[len(header):-len(closing)].strip()
                    break
        if metadata.get("state") == "completed" and body and body != "Subagent completed without a text response.":
            done.add(child)
        else:
            done.discard(child)
    return {title for child, title in progress.launched_jobs.items()
            if found and child in done and child not in progress.pending_at_report}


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
        if req.result_kind == "worker":
            # worker_output enforces completion on the original event stream.
            # Its retained text may omit step_finish and must respect part IDs.
            from ..opencode_stream import parse_envelope_output
            sid, result = parse_envelope_output(
                stdout_tail, resume_session_id=req.resume_session_id,
                extract_session_id=raw_session_id, try_decode=lambda v: extract_last_expected_result(v, "worker"),
                matches=lambda item: looks_like_expected_result(item, "worker") and not is_error_envelope(item),
            )
            return sanitize_utf8_value(sid), sanitize_utf8_value(result)
        # Verifier legacy framing (bare objects, split chunks) is retained
        # for compatibility, with the session/part/_default divergences
        # from read_review_progress fixed via the shared extractor and
        # (messageID, part.id) keys above.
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
        step_msgs: dict[tuple, list[str]] = {}
        step_order: list[str] = []
        final_result: dict | None = None

        for obj in objs:
            if obj is None:
                step_msgs.clear()
                step_order.clear()
                final_result = None
                step_open = False
                continue
            kind = _event_kind(obj)
            ev_sid = extract_session_id_from_obj(obj)
            if not saw_step_protocol and (kind in ("step_start", "step_finish") or kind in _RESET_EVENT_TYPES):
                saw_step_protocol = True
                step_msgs.clear()
                step_order.clear()
                final_result = None
                step_open = False
            if not parent_session_id and kind == "step_start" and ev_sid:
                parent_session_id = ev_sid
            if saw_step_protocol:
                if _is_sessionless_reset_event(kind, obj, ev_sid):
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
                raw_reason = _step_field(obj, "reason")
                raw_mid = _step_field(obj, "messageID")
                finish_mid = raw_mid if isinstance(raw_mid, str) and raw_mid else "_default"
                part_keys = [k for k in step_order if k[0] == finish_mid] if finish_mid is not None else []
                if step_open and raw_reason == "stop" and part_keys:
                    final_result = extract_last_expected_result("".join(step_msgs[part_keys[-1]]), req.result_kind)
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
                raw_mid = _step_field(obj, "messageID")
                mid = raw_mid if isinstance(raw_mid, str) and raw_mid else "_default"
                pid = part.get("id") if isinstance(part.get("id"), str) else None
                key = (mid, pid)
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
