"""OpenCode (`opencode run`) CLI adapter."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path

from ..config import RunnerConfig
from .base import (
    AdapterCommand,
    CliRequest,
    extract_session_id_from_obj,
    looks_like_expected_result,
    try_decode_json_dict,
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MCP_RESERVED_KEYS = frozenset({"servers", "enabled", "disabled"})
_PLUGIN_KEYS = frozenset({"plugins", "plugin"})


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


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _is_diagnostic_event(event, *, failed=False) -> bool:
    """Single diagnostic predicate shared by worker and review paths.

    A typeless ``message``-only event counts only on a failed run, so a
    healthy stream's incidental message fields are not provider errors.
    """
    kind = event.get("type")
    return kind in ("error", "retry") or (
        not kind and (event.get("error") or (failed and event.get("message")))
    )


def classify_single_envelope(envelope, *, failed=False) -> str:
    """Classify a lone JSON envelope with the JSONL stream rules.

    Returns ``diagnostic`` (provider error), ``incomplete`` (a lone
    stream-typed event, which by itself has no step_finish-completed
    message) or ``legacy`` (a typeless single-object response, the
    pre-streaming format). A typeless envelope whose ``error`` field is
    null is *not* a diagnostic: the shared predicate treats only a
    truthy error as failure, exactly as in the JSONL path.
    """
    if _is_diagnostic_event(envelope, failed=failed):
        return "diagnostic"
    if envelope.get("type"):
        return "incomplete"
    return "legacy"


EGM_EVENT_LIMIT = 8 * 1024 * 1024
EGM_LOG_LIMIT = 64 * 1024 * 1024
EGM_RECORD_LIMIT = 100_000


def _overflow_progress(stream, size, parent, final, failed=False):
    """Recover only provider diagnostics from bounded complete JSONL records."""
    result = OpenCodeReviewProgress()
    if not final:
        return result
    window = 256 * 1024
    stream.seek(0)
    if not parent:
        pre_start = []
        for line in stream.read(min(size, window)).split(b"\n")[:-1]:
            try:
                event = _object(json.loads(line))
            except (ValueError, UnicodeError, RecursionError):
                continue
            sid = extract_session_id_from_obj(event)
            if event.get("type") == "step_start" and sid:
                parent = sid
                for esid, text in pre_start:
                    if esid in (None, parent):
                        result.provider_error = ((result.provider_error or "") + "\n" + text)[-65536:]
                break
            if _is_diagnostic_event(event, failed=failed):
                pre_start.append((sid, json.dumps(event, ensure_ascii=False)))
    if not parent:
        # No step_start in the opening window: startup diagnostics are
        # preserved like worker_output does (shared attribution rule).
        # Events carrying another session id are still never promoted
        # once a parent is known; here none was ever established.
        if pre_start:
            result.provider_error = "\n".join(text for _, text in pre_start)[-65536:]
        return result
    start = max(0, size - window)
    stream.seek(start)
    for line in stream.read(size - start).split(b"\n")[int(bool(start)):]:
        try:
            event = _object(json.loads(line))
        except (ValueError, UnicodeError, RecursionError):
            continue
        if parent and extract_session_id_from_obj(event) not in (None, parent):
            continue
        if _is_diagnostic_event(event, failed=failed):
            result.provider_error = ((result.provider_error or "") + "\n" + json.dumps(event, ensure_ascii=False))[-65536:]
        elif event.get("type") == "step_start":
            result.provider_error = None
    return result


def read_review_progress(path: Path, *, final=False, legacy_finish=False, failed=False) -> OpenCodeReviewProgress:
    """Read a snapshot of complete events from the standalone parent session."""
    progress = OpenCodeReviewProgress()
    invalid_stream = False
    chunks: list[str] = []
    message_size = job_size = 0
    message_id = None
    part_id = None
    pre_parent_errors: list[tuple] = []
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
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                invalid_stream = True
                continue
            if not isinstance(event, dict):
                invalid_stream = True
                continue
            kind, sid = event.get("type"), extract_session_id_from_obj(event)
            diagnostic = _is_diagnostic_event(event, failed=failed)
            established = bool(progress.session_id)
            if not established and kind == "step_start" and isinstance(sid, str):
                progress.session_id = sid
                # Provider failures may precede the first step_start. Keep
                # those belonging to this parent (or unattributed), but
                # never let a child session's error authorize a quota pause
                # or establish the parent identity.
                matching = [text for esid, text in pre_parent_errors if esid in (None, sid)]
                pre_parent_errors = []
                if matching:
                    progress.provider_error = ("\n".join(matching))[-65536:]
            elif not established and diagnostic:
                pre_parent_errors.append((sid, json.dumps(event, ensure_ascii=False)))
                if sum(len(text) for _, text in pre_parent_errors) > 65536:
                    pre_parent_errors = pre_parent_errors[-1:]
                continue
            if sid and not progress.session_id:
                continue
            if progress.session_id and sid != progress.session_id and (sid or not diagnostic):
                continue
            if diagnostic and not kind:
                kind = "error"
            if kind in ("error", "retry"):
                progress.provider_error = ((progress.provider_error or "") + "\n" + json.dumps(event, ensure_ascii=False))[-65536:]
            elif kind == "step_start" and established:
                progress.provider_error = None
            if invalid_stream or not progress.session_id:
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
            legacy = legacy_finish and kind == "step_finish" and part is None and bool(message_id)
            if legacy:
                part = {"messageID": message_id, "reason": "stop"}
            if kind in ("step_start", "tool_use", "retry", "error"):
                chunks.clear()
                message_id = None
                part_id = None
                progress.report_is_current = False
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
            if kind == "text" and isinstance(part.get("text"), str):
                progress.report_is_current = False
                # Fragments join only within the same part; a new part in
                # the same message replaces, never extends, the prior part.
                new_part = part.get("id") if isinstance(part.get("id"), str) else None
                if part.get("messageID") != message_id or new_part != part_id:
                    chunks.clear()
                    message_id = part.get("messageID")
                    part_id = new_part
                message_size = (message_size if chunks else 0) + len(part["text"]) + 1
                if message_size > EGM_EVENT_LIMIT:
                    return _overflow_progress(stream, size, progress.session_id, final, failed)
                chunks.append(part["text"])
            if kind == "step_finish" and message_id and part.get("messageID") == message_id:
                if part.get("reason") == "stop":
                    try:
                        text = "".join(chunks).strip()
                        report = try_decode_json_dict(text, single_object=not legacy)
                    except (ValueError, RecursionError):
                        report = None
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
            progress.provider_error = "\n".join(text for _, text in pre_parent_errors)[-65536:]
    if invalid_stream:
        return OpenCodeReviewProgress(provider_error=progress.provider_error)
    return progress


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
        session_id = req.resume_session_id
        structured = None

        try:
            whole = json.loads(stdout_tail.strip())
        except ValueError:
            whole = None
        objs = [whole] if isinstance(whole, dict) else []
        if not objs:
            for raw_line in stdout_tail.splitlines():
                line = raw_line.strip()
                if line.startswith("{"):
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        objs.append(obj)

        parent = req.resume_session_id or next(
            (extract_session_id_from_obj(obj) for obj in objs if obj.get("type") == "step_start"), None)
        if parent and not (isinstance(whole, dict) and not extract_session_id_from_obj(whole)
                           and not whole.get("type") and "part" not in whole):
            objs = [obj for obj in objs if extract_session_id_from_obj(obj) == parent]
            session_id = parent
        text_by_msg: dict[tuple, list[str]] = {}
        last_text_key = None
        for obj in objs:
            if obj.get("type") in ("step_start", "tool_use", "retry", "error"):
                text_by_msg.clear()
                last_text_key = None
                structured = None
                continue
            sid = extract_session_id_from_obj(obj)
            if sid:
                session_id = sid
            if looks_like_expected_result(obj, req.result_kind):
                structured = obj
                continue
            part = obj.get("part")
            if isinstance(part, dict):
                ptext = part.get("text")
                if isinstance(ptext, str):
                    mid = str(part.get("messageID") or obj.get("messageID") or "_default")
                    # Only fragments of the same part join; validate the
                    # last part instead of merging distinct parts.
                    pid = part.get("id") if isinstance(part.get("id"), str) else None
                    key = (mid, pid)
                    if key not in text_by_msg:
                        text_by_msg.clear()
                    structured = None
                    last_text_key = key
                    text_by_msg.setdefault(key, []).append(ptext)
                candidate = try_decode_json_dict(ptext) if not isinstance(ptext, str) else None
                if candidate and looks_like_expected_result(candidate, req.result_kind):
                    structured = candidate
            for key in ("structured_output", "text", "content", "message", "result"):
                candidate = try_decode_json_dict(obj.get(key))
                if candidate and looks_like_expected_result(candidate, req.result_kind):
                    structured = candidate

        if structured is None and last_text_key in text_by_msg:
            for chunks in (text_by_msg[last_text_key],):
                candidate = _last_response("".join(chunks))
                if candidate and looks_like_expected_result(candidate, req.result_kind):
                    structured = candidate
        return session_id, structured


def _last_response(text):
    """Read successive complete objects in order, including split text events."""
    decoder = json.JSONDecoder()
    pos = 0
    last = None
    while (start := text.find("{", pos)) >= 0:
        try:
            last, pos = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            # Skip prose braces, but do not recover nested examples from
            # a malformed or truncated JSON object.
            pos = start + 1
            if not text[pos:pos + 64].strip() or text[pos:pos + 64].lstrip().startswith('"'):
                return None
    return last


def _child_prefix(raw, parent):
    """Only trust a complete top-level session field before an oversized part."""
    if not parent:
        return False
    text = raw[:65536].decode("utf-8", "replace").lstrip()
    if not text.startswith("{"):
        return False
    decoder = json.JSONDecoder()
    pos = 1
    try:
        for _ in range(32):
            while text[pos].isspace():
                pos += 1
            key, pos = decoder.raw_decode(text, pos)
            while text[pos].isspace():
                pos += 1
            if text[pos] != ":":
                return False
            pos += 1
            while text[pos].isspace():
                pos += 1
            value, pos = decoder.raw_decode(text, pos)
            if key in ("sessionID", "sessionId", "session_id"):
                return isinstance(value, str) and bool(value.strip()) and value.strip() != parent
            while text[pos].isspace():
                pos += 1
            if text[pos] != ",":
                return False
            pos += 1
    except (ValueError, IndexError, RecursionError):
        pass
    return False


def worker_output(path, resume_id=None, *, failed=False):
    """Keep only the parent stream. Bound both record and retained output sizes."""
    from collections import deque
    import time

    deadline = time.monotonic() + 5
    limit = 1024 * 1024
    parent, failure = resume_id, None
    retained = deque()
    size = 0
    with path.open("rb") as stream:
        end = path.stat().st_size
        if end <= limit:
            data = stream.read(end)
            try:
                envelope = json.loads(data)
            except (ValueError, UnicodeError, RecursionError):
                envelope = None
            if isinstance(envelope, dict):
                sid = extract_session_id_from_obj(envelope)
                if not parent and envelope.get("type") and (sid or envelope.get("part")):
                    if envelope.get("type") in ("error", "retry") or envelope.get("error"):
                        return sid, "", data.decode("utf-8", "replace")
                    # A lone step_start establishes the parent but proves
                    # nothing completed; other lone typed events cannot
                    # establish a parent at all.
                    if envelope.get("type") == "step_start":
                        return sid, "", "OpenCode log incomplete or over limit"
                    return None, "", "OpenCode event without parent session"
                if parent and sid and parent != sid:
                    return parent, "", None
                text = data.decode("utf-8", "replace")
                if _is_diagnostic_event(envelope, failed=failed):
                    return parent or sid, "", text
                # A lone stream-typed envelope must meet the same
                # completion condition as the JSONL path below: any
                # stream event without its step_finish is incomplete,
                # never a finished response (even on exit 0 / resumed
                # sessions). Typeless envelopes keep the legacy path.
                if envelope.get("type") in ("text", "step_start", "tool_use", "step_finish"):
                    return parent or sid, "", "OpenCode log incomplete or over limit"
                return parent or sid, text, None
            stream.seek(0)
        # Scan the initial file once. Never follow a growing log or retain child data.
        incomplete = expired = False
        stream_started = False
        current_mid = None
        current_pid = None
        finished = False
        pre_parent_errors: list[tuple] = []
        while stream.tell() < end:
            if time.monotonic() >= deadline:
                # Keep terminal parent diagnostics, but never certify partial output.
                incomplete = expired = True
                start = max(stream.tell(), end - limit)
                if start:
                    stream.seek(start - 1)
                    if stream.read(1) != b"\n":
                        stream.readline(min(limit, end - stream.tell()))
                deadline = float("inf")
            raw = stream.readline(min(limit, end - stream.tell()))
            if not raw:
                break
            if len(raw) == limit and stream.tell() < end and not raw.endswith(b"\n"):
                incomplete = incomplete or not _child_prefix(raw, parent)
                while raw and not raw.endswith(b"\n") and stream.tell() < end and time.monotonic() < deadline:
                    raw = stream.readline(min(limit, end - stream.tell()))
                continue
            if not raw.strip():
                continue
            try:
                event = json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                if raw.lstrip().startswith(b"{") and not _child_prefix(raw, parent):
                    incomplete = True
                continue
            if not isinstance(event, dict):
                continue
            sid = extract_session_id_from_obj(event)
            kind = event.get("type")
            just_established = False
            if not parent and kind == "step_start" and sid:
                parent = sid
                just_established = True
            diagnostic = _is_diagnostic_event(event, failed=failed)
            if not parent and not just_established:
                if diagnostic:
                    # Buffer every startup failure in arrival order until
                    # the parent identity is known -- including
                    # session-less diagnostics, which previously wrote
                    # straight to `failure` and shadowed (dropped) any
                    # session-carrying provider error buffered beside
                    # them. At step_start only parent/unattributed
                    # entries survive; with no step_start at all, this
                    # ordered buffer is the preserved provider error.
                    pre_parent_errors.append((sid, raw.decode("utf-8", "replace")))
                    if sum(len(t) for _, t in pre_parent_errors) > limit:
                        pre_parent_errors = pre_parent_errors[-1:]
                elif sid:
                    incomplete = True
                continue
            if parent and sid != parent and (sid or not diagnostic):
                continue
            if kind in ("step_start", "tool_use", "text", "step_finish"):
                stream_started = True
            if kind in ("step_start", "tool_use", "text") or diagnostic:
                finished = False
            if kind == "step_start":
                if parent and sid == parent:
                    incomplete = expired
                    current_mid = None
                    current_pid = None
                    retained.clear()
                    size = 0
                prior_failure = failure
                failure = None
                if just_established:
                    matching = [t for esid, t in pre_parent_errors if esid in (None, parent)]
                    pre_parent_errors = []
                    parts = ([prior_failure] if prior_failure else []) + matching
                    if parts:
                        failure = "\n".join(parts)[-limit:]
            if diagnostic:
                retained.clear()
                size = 0
                failure = ((failure or "") + raw.decode("utf-8", "replace"))[-limit:]
                continue
            if not parent or kind == "step_start":
                continue
            part = event.get("part")
            if kind == "step_finish":
                finish = part if isinstance(part, dict) else event
                # step_finish(stop) completes the step: it must match the
                # tracked message when one is known, and a finish with no
                # tracked message (tool-only/empty step) still completes.
                finished = (finish.get("reason") == "stop"
                            and (current_mid is None
                                 or (finish.get("messageID") or event.get("messageID") or "_default") == current_mid))
                continue
            if kind == "tool_use":
                retained.clear()
                tool_part = part if isinstance(part, dict) else event
                current_mid = tool_part.get("messageID") or event.get("messageID") or None
                current_pid = None
                size = 0
                continue
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                finished = False
                mid = part.get("messageID") or event.get("messageID") or "_default"
                pid = part.get("id") if isinstance(part.get("id"), str) else None
                if mid != current_mid or pid != current_pid:
                    retained.clear()
                    current_mid = mid
                    current_pid = pid
                    size = 0
            size += len(raw)
            if size > limit:
                # Never interpret a suffix of an oversized message in isolation.
                retained.clear()
                continue
            retained.append(raw)
    if not parent and pre_parent_errors:
        # No step_start ever arrived: a startup failure is the only stream
        # content, so preserve it instead of a generic incomplete marker.
        # Child events after a parent step_start are handled above and
        # remain excluded.
        failure = "\n".join(t for _, t in pre_parent_errors)[-limit:]
    if incomplete or size > limit or (stream_started and not finished) or (current_mid is not None and not finished):
        return parent, "", failure or "OpenCode log incomplete or over limit"
    return parent, b"".join(retained).decode("utf-8", "replace"), failure
