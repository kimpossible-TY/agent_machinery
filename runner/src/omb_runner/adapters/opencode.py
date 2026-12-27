"""OpenCode (`opencode run`) CLI adapter."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path

from ..config import RunnerConfig
from ..opencode_stream import (
    RESET_EVENT_TYPES,
    EarlyDiagnosticBuffer,
    as_object,
    decode_event_line,
    envelope_candidate_present,
    envelope_error_present,
    event_kind,
    extract_single_json_object,
    finishes_response,
    find_structured_payload,
    has_response_text,
    is_child_line,
    is_diagnostic_event,
    is_malformed_message_key,
    message_id_string,
    normalize_session_id,
    parse_envelope_output,
    response_key,
    response_message_id,
    structured_presence,
)
from ..utf8_safe import sanitize_utf8_value
from ..envelope import extract_session_id_from_obj, is_error_envelope
from .base import (
    AdapterCommand,
    CliRequest,
    extract_last_expected_result,
    looks_like_expected_result,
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


def _overflow_progress(stream, size, *, session_id=None, provider_error=None,
                       provider_retry_only=True, active_response_id=None,
                       active_response_part_id=None, processed_until=0,
                       final=False, failed=False, superseded_keys=(),
                       candidate_matches=None):
    """Recover only provider diagnostics from bounded complete JSONL records.

    ``superseded_keys`` are the main scan's already-replaced response
    keys: handing off to the overflow tail scan must not forget them,
    or a trailing fragment of a superseded part could re-establish an
    earlier response and erase a real provider failure.
    ``candidate_matches(value)`` schema-validates structured payloads
    for retry clearing, as in ``worker_output``.
    """
    parent = normalize_session_id(session_id)
    result = OpenCodeReviewProgress(
        session_id=parent,
        provider_error=sanitize_utf8_value(provider_error) if provider_error else None,
    )
    if not final:
        return _sanitize_progress(result)
    window = 256 * 1024
    retry_only = provider_retry_only
    response_id = active_response_id
    response_part_id = active_response_part_id
    active_key = (response_id, response_part_id) if response_id is not None else None
    seen_keys: set = set(superseded_keys)
    if active_key is not None:
        seen_keys.add(active_key)

    def _reset_response():
        nonlocal response_id, response_part_id, active_key
        response_id = None
        response_part_id = None
        active_key = None
        seen_keys.clear()
    parent_known = parent is not None
    parent_end_offset = 0

    def _append_error(event):
        text = json.dumps(event, ensure_ascii=False)
        if result.provider_error:
            result.provider_error = (result.provider_error + "\n" + text)[-65536:]
        else:
            result.provider_error = text[-65536:]

    if not parent:
        pre_start = EarlyDiagnosticBuffer(65536)
        stream.seek(0)
        opening = stream.read(min(size, window))
        offset = 0
        opening_len = len(opening)
        while offset < opening_len:
            newline = opening.find(b"\n", offset)
            if newline < 0:
                if size > window:
                    break
                raw = opening[offset:]
                next_offset = opening_len
            else:
                raw = opening[offset:newline]
                next_offset = newline + 1
            offset = next_offset
            if not raw.strip():
                continue
            try:
                event = decode_event_line(raw)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            sid = extract_session_id_from_obj(event)
            kind = event_kind(event)
            if kind == "step_start" and sid:
                parent = sid
                result.session_id = sid
                parent_end_offset = next_offset
                matching = pre_start.matching(parent)
                if matching:
                    if not all(ekind == "retry" for _, ekind in matching):
                        retry_only = False
                    joined = "\n".join(text for text, _ in matching)
                    if result.provider_error:
                        result.provider_error = (result.provider_error + "\n" + joined)[-65536:]
                    else:
                        result.provider_error = joined[-65536:]
                break
            if is_diagnostic_event(event, failed=failed):
                pre_start.append(sid, json.dumps(event, ensure_ascii=False), kind)
        if parent is None:
            if pre_start:
                startup = "\n".join(pre_start.texts())[-65536:]
                if result.provider_error:
                    result.provider_error = (result.provider_error + "\n" + startup)[-65536:]
                else:
                    result.provider_error = startup
            return _sanitize_progress(result)

    tail_start = max(0, size - window)
    scan_start = max(tail_start, processed_until) if parent_known else max(tail_start, parent_end_offset)
    if parent_known and scan_start > processed_until:
        # Skipping an unread gap invalidates any pre-gap active response so
        # a later finish cannot certify text across unobserved events.
        _reset_response()
    stream.seek(scan_start)
    if scan_start > 0 and scan_start < size:
        stream.seek(scan_start - 1)
        if stream.read(1) != b"\n":
            # Bound the boundary alignment to the snapshot: never read
            # past ``size`` into a concurrently growing log.
            stream.readline(max(0, size - stream.tell()))
            scan_start = stream.tell()
    data = stream.read(max(0, size - scan_start))
    offset = scan_start
    for raw in data.splitlines(keepends=True):
        line_start = offset
        offset += len(raw)
        if not raw.strip():
            continue
        try:
            event = decode_event_line(raw)
        except (ValueError, UnicodeError, RecursionError):
            _reset_response()
            continue
        if event is None or not isinstance(event, dict):
            # Corrupt/non-JSON lines reset response tracking so stale text
            # cannot certify a retry across them.
            _reset_response()
            continue
        sid = extract_session_id_from_obj(event)
        kind = event_kind(event)
        diagnostic = is_diagnostic_event(event, failed=failed)
        if sid != parent and (sid or not (diagnostic or is_error_envelope(event) or kind in RESET_EVENT_TYPES)):
            continue
        if event.get("type") is not None and kind is None:
            _reset_response()
            continue
        if diagnostic:
            if kind != "retry":
                retry_only = False
            _reset_response()
            if line_start >= processed_until:
                _append_error(event)
            continue
        if kind in RESET_EVENT_TYPES:
            _reset_response()
            continue
        if kind == "text":
            part_raw = event.get("part")
            part = as_object(part_raw)
            # Shared structured policy (as in worker_output): a
            # structured error fails closed, a contentful structured
            # payload counts as the response for its message even
            # with empty/absent part text, and superseded fragments
            # (seen_keys) never re-establish an earlier response.
            presence = structured_presence(event, part_raw)
            validated = candidate_matches is not None and envelope_candidate_present(
                event, part_raw, candidate_matches)
            generic = envelope_candidate_present(event, part_raw)
            if presence == "error" or envelope_error_present(event, part_raw):
                _reset_response()
            elif presence == "contentful" or validated or generic or isinstance(part.get("text"), str):
                mid, pid = response_key(event, part)
                key = (mid, pid)
                if active_key is not None and key != active_key and key in seen_keys:
                    pass
                else:
                    if key != active_key:
                        active_key = key
                        seen_keys.add(key)
                        response_id = None
                        response_part_id = pid
                    # Only actual response content may let a later
                    # finish erase a retry-only failure: validated
                    # payloads, text bodies, or (validator-less mode)
                    # the legacy structured channel. Generic metadata
                    # objects do not count.
                    if validated or has_response_text(part.get("text")) or (
                            candidate_matches is None and presence == "contentful"):
                        response_id = mid
            else:
                _reset_response()
        elif kind == "step_finish":
            if response_id is not None and retry_only and finishes_response(event, response_id):
                result.provider_error = None
            # Any step_finish (stop or not) closes the response; a
            # non-stop finish must not let later diagnostics be cleared
            # by text retained before it.
            _reset_response()
        elif kind in ("thinking", "reasoning"):
            pass
        else:
            # Unknown/non-response event kinds (patch, synthetic, ...)
            # break the response just like reset types do.
            _reset_response()
    return _sanitize_progress(result)


def read_review_progress(path: Path, *, final=False, failed=False, resume_session_id=None) -> OpenCodeReviewProgress:
    """Read a snapshot of complete events from the standalone parent session."""
    progress = OpenCodeReviewProgress(session_id=normalize_session_id(resume_session_id))
    invalid_stream = False
    chunks: list[str] = []
    message_size = job_size = 0
    message_id = None
    part_id = None
    seen_keys: set[tuple] = set()
    structured_report = None
    pre_parent_errors = EarlyDiagnosticBuffer(65536)
    provider_retry_only = True
    text_since_failure = False
    with path.open("rb") as stream:
        remaining = size = os.fstat(stream.fileno()).st_size

        def _overflow(processed_until=None, *, allow_active_response=True):
            has_active = (
                allow_active_response
                and not invalid_stream
                and message_id is not None
                and not is_malformed_message_key(message_id)
                and text_since_failure
                and (any(map(has_response_text, chunks)) or structured_report is not None)
            )
            return _overflow_progress(
                stream, size,
                session_id=progress.session_id,
                provider_error=progress.provider_error,
                provider_retry_only=provider_retry_only,
                active_response_id=message_id if has_active else None,
                active_response_part_id=part_id if has_active else None,
                processed_until=stream.tell() if processed_until is None else processed_until,
                final=final,
                failed=failed,
                superseded_keys=set(seen_keys),
                candidate_matches=lambda val: extract_last_expected_result(val, "verifier") is not None,
            )

        if remaining > EGM_LOG_LIMIT:
            return _overflow()
        records = 0
        while remaining > 0:
            records += 1
            if records > EGM_RECORD_LIMIT:
                return _overflow()
            line_start = stream.tell()
            line = stream.readline(min(remaining, EGM_EVENT_LIMIT + 1))
            if len(line) > EGM_EVENT_LIMIT:
                if is_child_line(line, progress.session_id):
                    # A child's oversized record must not discard an
                    # already-completed parent report: skip the rest
                    # of this record (bounded by the snapshot) and
                    # keep scanning the parent stream.
                    consumed = len(line)
                    while not line.endswith(b"\n") and consumed < remaining:
                        line = stream.readline(min(remaining - consumed, EGM_EVENT_LIMIT + 1))
                        if not line:
                            break
                        consumed += len(line)
                    remaining -= consumed
                    continue
                invalid_stream = True
                chunks.clear()
                message_id = None
                part_id = None
                seen_keys.clear()
                structured_report = None
                text_since_failure = False
                return _overflow(line_start)
            if not final and not line.endswith(b"\n"):
                break
            remaining -= len(line)
            try:
                event = decode_event_line(line)
            except (ValueError, UnicodeError, RecursionError):
                if not is_child_line(line, progress.session_id):
                    invalid_stream = True
                    progress.waiting_jobs.clear()
                    chunks.clear()
                    message_id = None
                    part_id = None
                    seen_keys.clear()
                    structured_report = None
                    text_since_failure = False
                continue
            if event is None:
                if line.strip() and progress.session_id:
                    progress.report_is_current = False
                    progress.waiting_jobs.clear()
                    chunks.clear()
                    message_id = None
                    part_id = None
                    seen_keys.clear()
                    structured_report = None
                    text_since_failure = False
                continue
            kind, sid = event_kind(event), extract_session_id_from_obj(event)
            diagnostic = is_diagnostic_event(event, failed=failed)
            established = bool(progress.session_id)
            if not established and kind == "step_start" and isinstance(sid, str):
                progress.session_id = sid
                # Provider failures may precede the first step_start. Keep
                # those belonging to this parent (or unattributed), but
                # never let a child session's error authorize a quota pause
                # or establish the parent identity.
                matching = pre_parent_errors.matching(sid)
                if matching:
                    provider_retry_only = all(ekind == "retry" for _, ekind in matching)
                    progress.provider_error = ("\n".join(text for text, _ in matching))[-65536:]
            elif not established and diagnostic:
                pre_parent_errors.append(sid, json.dumps(event, ensure_ascii=False), kind)
                continue
            if sid and not progress.session_id:
                continue
            if progress.session_id and sid != progress.session_id:
                if sid or not (diagnostic or is_error_envelope(event) or kind in RESET_EVENT_TYPES):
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
            if event.get("type") is not None and kind is None:
                # Malformed non-string type: fail closed like the
                # envelope/worker parsers -- never adopt structured
                # payloads, never mark text-since-failure.
                chunks.clear()
                message_id = None
                part_id = None
                seen_keys.clear()
                structured_report = None
                progress.report_is_current = False
                text_since_failure = False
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
                    return _overflow()
                progress.pending_at_report.update(progress.waiting_jobs)
                continue
            progress.waiting_jobs.clear()
            part = event.get("part")
            if kind == "step_finish" and part is None:
                part = event
            if kind in RESET_EVENT_TYPES or kind not in ("text", "step_finish", "reasoning", "thinking"):
                chunks.clear()
                message_id = None
                part_id = None
                seen_keys.clear()
                structured_report = None
                progress.report_is_current = False
            if kind == "step_finish" or (kind in ("thinking", "reasoning") and not message_id):
                progress.report_is_current = False
            if kind == "step_finish" and not isinstance(part, dict):
                # Malformed step_finish (non-None non-dict part) closes and
                # discards buffered chunks without ever certifying them.
                chunks.clear()
                message_id = None
                part_id = None
                seen_keys.clear()
                structured_report = None
                continue
            if kind in (None, "text") and not invalid_stream:
                # Shared structured policy (find_structured_payload):
                # schema-validated verifier payloads only -- metadata
                # dicts under generic keys (event.data/message/...)
                # are ignored rather than adopted verbatim, so they
                # cannot hijack part.text. Error envelopes (including
                # truncated stringified payloads) fail closed. The
                # payload stays bound to its own message key for the
                # step_finish tautology check below, and seen_keys is
                # retained so superseded fragments cannot overwrite it.
                structured_candidate, structured_error = find_structured_payload(
                    event, part,
                    lambda val: extract_last_expected_result(val, "verifier"))
                if structured_error:
                    chunks.clear()
                    message_id = None
                    part_id = None
                    seen_keys.clear()
                    structured_report = None
                    progress.report_is_current = False
                    continue
                if structured_candidate is not None:
                    skey = response_key(event, part if isinstance(part, dict) else {})
                    if message_id is not None and skey != (message_id, part_id) and skey in seen_keys:
                        continue
                    if message_id is not None and (message_id, part_id) != skey:
                        seen_keys.add((message_id, part_id))
                    structured_report = structured_candidate
                    chunks.clear()
                    message_id, part_id = skey
                    seen_keys.add(skey)
                    text_since_failure = True
                    progress.report_is_current = False
                    continue
            if kind == "text" and not (isinstance(part, dict) and isinstance(part.get("text"), str)):
                # Malformed text invalidates any prior report/message.
                chunks.clear()
                message_id = None
                part_id = None
                seen_keys.clear()
                structured_report = None
                progress.report_is_current = False
                continue
            if not isinstance(part, dict):
                continue
            if kind == "tool_use" and part.get("tool") == "subagent":
                state = as_object(part.get("state"))
                metadata = as_object(as_object(state.get("metadata")).get("metadata"))
                child = metadata.get("sessionID")
                title = as_object(state.get("input")).get("description")
                if state.get("status") == "completed" and isinstance(child, str) and isinstance(title, str):
                    if child not in progress.launched_jobs:
                        job_size += len(child) + len(title) + 1
                        if job_size > EGM_EVENT_LIMIT:
                            return _overflow()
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
                key = (mid, new_part)
                if message_id is not None and key != (message_id, part_id) and key in seen_keys:
                    # Trailing fragment of a superseded part must not
                    # discard the current response (parity with
                    # parse_envelope_output's seen-key guard).
                    continue
                if structured_report is not None and key == (message_id, part_id):
                    # Same part as the structured payload: structured
                    # precedence within the part (parity with
                    # parse_envelope_output).
                    continue
                if mid != message_id or new_part != part_id:
                    chunks.clear()
                    structured_report = None
                    message_id = mid
                    part_id = new_part
                    seen_keys.add(key)
                message_size = (message_size if chunks else 0) + len(part["text"]) + 1
                if message_size > EGM_EVENT_LIMIT:
                    return _overflow(allow_active_response=False)
                chunks.append(part["text"])
            if kind == "step_finish":
                if structured_report is not None and isinstance(part, dict) \
                        and message_id is not None and finishes_response(event, message_id):
                    if provider_retry_only and text_since_failure:
                        progress.provider_error = None
                        text_since_failure = False
                    progress.pending_at_report.clear()
                    # Only a real string id is reported; missing or
                    # malformed ids stay None and can never collide
                    # with a transcript message id of "_default".
                    progress.report_message_id = message_id_string(message_id)
                    progress.report = structured_report
                    progress.report_timestamp = event.get("timestamp")
                    progress.report_is_current = True
                elif message_id is not None and finishes_response(event, message_id):
                    if provider_retry_only and text_since_failure and any(map(has_response_text, chunks)):
                        # Recovered retry: text was emitted after it and
                        # the step completed, so it must not poison quota
                        # classification even if the text is not valid JSON.
                        progress.provider_error = None
                        text_since_failure = False
                    report = _extract_progress_report("".join(chunks))
                    if isinstance(report, dict):
                        progress.pending_at_report.clear()
                        progress.report_message_id = message_id_string(message_id)
                        progress.report = report
                        progress.report_timestamp = event.get("timestamp")
                        progress.report_is_current = True
                chunks.clear()
                message_id = None
                part_id = None
                seen_keys.clear()
                structured_report = None
    if not progress.session_id and not progress.provider_error:
        # Shared startup-attribution rule (see worker_output): when no
        # step_start ever establishes a parent session, diagnostics that
        # preceded it cannot be child-session failures (children only
        # exist after a parent step starts), so the buffered startup
        # failures are the provider error. Once a parent is established,
        # child-session diagnostics are excluded by exact id above.
        if pre_parent_errors:
            progress.provider_error = "\n".join(pre_parent_errors.texts())[-65536:]
    if invalid_stream:
        return _sanitize_progress(OpenCodeReviewProgress(
            session_id=progress.session_id,
            provider_error=progress.provider_error,
        ))
    return _sanitize_progress(progress)


def completed_review_jobs(progress, transcript):
    """Only parent-session completion notices before the final answer count."""
    sid = progress.session_id
    if not sid or not progress.report_message_id:
        return set()
    transcript = as_object(transcript)
    messages = transcript.get("messages")
    if as_object(transcript.get("info")).get("id") != sid or not isinstance(messages, list):
        return set()
    done = set()
    found = False
    for entry in messages:
        message = as_object(entry)
        info = as_object(message.get("info")) or message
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
        metadata = as_object(info.get("metadata"))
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
        # Both worker and verifier use the shared framing: worker_output
        # enforces completion on the original stream, and the envelope parser
        # applies parent-session filtering, reset rules, and structured_output
        # precedence identically for both result kinds.
        sid, result = parse_envelope_output(
            stdout_tail,
            resume_session_id=req.resume_session_id,
            extract_session_id=extract_session_id_from_obj,
            try_decode=lambda value: extract_last_expected_result(value, req.result_kind),
            matches=lambda item: looks_like_expected_result(item, req.result_kind) and not is_error_envelope(item),
            # worker_output already enforces completion on the original stream;
            # verifier parse_output must enforce the step protocol here.
            require_step_completion=req.result_kind != "worker",
        )
        return sanitize_utf8_value(sid), sanitize_utf8_value(result)
