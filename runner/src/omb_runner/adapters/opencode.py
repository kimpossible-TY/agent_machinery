"""OpenCode (`opencode run`) CLI adapter."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import time

from ..config import RunnerConfig
from ..opencode_stream import (
    INCOMPLETE_LOG,
    MAX_PARSE_STDOUT_BYTES,
    TAIL_BYTES,
    OpenCodeStreamReducer,
    as_object,
    consume_oversized_line_is_child,
    decode_event_line,
    extract_single_json_object,
    is_child_line,
    message_id_string,
    normalize_session_id,
    parse_envelope_output,
    parse_single_envelope,
    read_tail,
)
from ..utf8_safe import sanitize_utf8_value
from ..envelope import (
    extract_last_expected_result,
    extract_session_id_from_obj,
    is_error_envelope,
    looks_like_expected_result,
)
from .base import AdapterCommand, CliRequest

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MCP_RESERVED_KEYS = frozenset({"servers", "enabled", "disabled"})
_PLUGIN_KEYS = frozenset({"plugins", "plugin"})


@dataclass
class _ReviewIdentity:
    session_id: str | None
    message_id: str | None
    launched_jobs: dict[str, str]
    waiting_jobs: dict[str, str]
    pending_at_report: set[str]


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
    _identity: _ReviewIdentity | None = field(default=None, init=False, repr=False, compare=False)
    _may_be_single_envelope: bool = field(default=False, init=False, repr=False, compare=False)

    @property
    def raw_session_id(self) -> str | None:
        return self._identity.session_id if self._identity is not None else self.session_id

    @property
    def raw_report_message_id(self) -> str | None:
        return self._matching_identity().message_id

    def launched_titles(self) -> set[str]:
        return set(self._matching_identity().launched_jobs.values())

    def _matching_identity(self) -> _ReviewIdentity:
        return self._identity or _ReviewIdentity(
            self.session_id, self.report_message_id, self.launched_jobs,
            self.waiting_jobs, self.pending_at_report,
        )

    def waiting_on_launched_titles(self) -> set[str]:
        identity = self._matching_identity()
        return {identity.launched_jobs[child] for child in identity.waiting_jobs
                if child in identity.launched_jobs}


def _sanitize_progress(progress: OpenCodeReviewProgress) -> OpenCodeReviewProgress:
    """Sanitize every returned field uniformly at the boundary."""
    progress._identity = progress._matching_identity()
    progress.session_id = sanitize_utf8_value(progress.session_id)
    progress.waiting_jobs = sanitize_utf8_value(progress.waiting_jobs)
    progress.launched_jobs = sanitize_utf8_value(progress.launched_jobs)
    progress.pending_at_report = {sanitize_utf8_value(v) for v in progress.pending_at_report}
    progress.report = sanitize_utf8_value(progress.report)
    progress.report_message_id = sanitize_utf8_value(progress.report_message_id)
    progress.report_timestamp = sanitize_utf8_value(progress.report_timestamp)
    progress.provider_error = sanitize_utf8_value(progress.provider_error)
    return progress


def _extract_progress_report(raw_text: str) -> dict | None:
    """Extract a verifier result from finished report text.

    Uses the shared ``extract_last_expected_result`` contract first so prose
    with auxiliary JSON snippets alongside a valid verifier verdict succeeds
    consistently across all adapters. Falls back to ``extract_single_json_object``
    only when no full verifier-schema object is present (preserving sole partial
    objects while still rejecting ambiguous multi-object or truncated payloads).
    """
    report = extract_last_expected_result(raw_text, "verifier")
    if isinstance(report, dict):
        return report
    single = extract_single_json_object(raw_text)
    if isinstance(single, dict) and not is_error_envelope(single):
        return sanitize_utf8_value(single)
    return None


EGM_EVENT_LIMIT = MAX_PARSE_STDOUT_BYTES
EGM_LOG_LIMIT = 64 * 1024 * 1024
EGM_RECORD_LIMIT = 100_000


def _verifier_candidate(value):
    return extract_last_expected_result(value, "verifier")


def _iter_bytes_lines(data: bytes):
    """Yield raw lines using strict ``b"\\n"`` framing."""
    offset = 0
    total = len(data)
    while offset < total:
        nl = data.find(b"\n", offset)
        if nl < 0:
            yield data[offset:]
            break
        end = nl + 1
        yield data[offset:end]
        offset = end


def _overflow_progress(
    stream,
    size: int,
    reducer: OpenCodeStreamReducer,
    *,
    processed_until: int = 0,
    final: bool = False,
    may_be_single_envelope: bool = False,
) -> OpenCodeReviewProgress:
    """Recover diagnostics from bounded complete records via the shared reducer."""
    if not final:
        result = OpenCodeReviewProgress(session_id=reducer.parent, provider_error=reducer.provider_error)
        result._may_be_single_envelope = may_be_single_envelope
        return _sanitize_progress(result)

    window = 256 * 1024
    parent_known = reducer.parent is not None
    parent_end_offset = 0
    opening_end_offset = 0

    if not parent_known:
        # Continue from ``processed_until`` with the same reducer instead of
        # re-scanning from byte 0: records before that offset were already
        # proven parentless and their pre-parent diagnostics already sit in
        # ``reducer.pre_parent_errors``, so feeding them again would only
        # duplicate work. The continuation is bounded by the same 256 KiB
        # byte window as the tail, ``EGM_RECORD_LIMIT`` records, and a
        # wall-clock deadline; oversized lines are consumed in bounded
        # chunks and skipped without decoding. Pre-parent attribution is
        # the reducer's single-owner rule (parent-matching or unattributed
        # process-level diagnostics), shared with every other entry point.
        stream.seek(min(max(processed_until, 0), size))
        bytes_used = 0
        records = 0
        deadline = time.monotonic() + 5.0
        while (stream.tell() < size and bytes_used < window
               and records < EGM_RECORD_LIMIT and time.monotonic() < deadline):
            parts: list[bytes] = []
            line_len = 0
            line_complete = False
            while stream.tell() < size and bytes_used < window:
                chunk = stream.readline(min(65536, window - bytes_used,
                                            size - stream.tell()))
                if not chunk:
                    break
                bytes_used += len(chunk)
                if line_len <= EGM_EVENT_LIMIT:
                    parts.append(chunk)
                    line_len += len(chunk)
                if chunk.endswith(b"\n") or stream.tell() >= size:
                    line_complete = True
                    break
            records += 1
            if not line_complete or line_len > EGM_EVENT_LIMIT:
                continue
            raw = b"".join(parts)
            if not raw.strip():
                continue
            try:
                event = decode_event_line(raw)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if event is None:
                continue
            reducer.feed_event(event, raw=raw)
            if reducer.parent is not None:
                parent_end_offset = stream.tell()
                break
        opening_end_offset = stream.tell()
        if reducer.parent is None and opening_end_offset >= size:
            # The bounded opening continuation already reached the snapshot
            # end; a tail re-scan would only duplicate buffered diagnostics.
            result = OpenCodeReviewProgress(
                session_id=None,
                provider_error=reducer.finalize_provider_error(),
            )
            result._may_be_single_envelope = may_be_single_envelope
            return _sanitize_progress(result)
        # Otherwise the bounded tail scan below may still establish the
        # parent (its step_start can lie inside the final window even when
        # it lies beyond the bounded opening continuation).

    tail_start = max(0, size - window)
    if parent_known:
        scan_start = max(tail_start, processed_until)
        scanned_until = processed_until
    elif reducer.parent is not None:
        scan_start = max(tail_start, parent_end_offset)
        scanned_until = parent_end_offset
    else:
        scan_start = max(tail_start, opening_end_offset)
        scanned_until = opening_end_offset
    if reducer.parent is not None and scan_start > scanned_until:
        # Skipping an unread gap invalidates any pre-gap active response so
        # a later finish cannot certify text across unobserved events, while
        # retaining superseded keys so pre-gap trailing fragments cannot
        # reactivate a response or clear a provider diagnostic.
        reducer.reset_response(preserve_seen=True)
    if reducer.parent is None and scan_start > scanned_until:
        # The tail starts after an unobserved gap and no parent was found
        # before it. Tail events alone cannot prove the parent session, so
        # never adopt a child step_start or attribute its result/429.
        reducer.close_parent_discovery()
    stream.seek(scan_start)
    if 0 < scan_start < size:
        stream.seek(scan_start - 1)
        if stream.read(1) != b"\n":
            # Discard the partial line in bounded chunks: never buffer a
            # size-proportional line or read into a growing log.
            while stream.tell() < size:
                chunk = stream.readline(min(65536, size - stream.tell()))
                if not chunk or chunk.endswith(b"\n"):
                    break
            scan_start = stream.tell()
    data = stream.read(max(0, size - scan_start))
    for raw in _iter_bytes_lines(data):
        if not raw.strip():
            continue
        if len(raw) > EGM_EVENT_LIMIT:
            if not is_child_line(raw, reducer.parent):
                reducer.feed_corrupt_line()
            continue
        try:
            event = decode_event_line(raw)
        except (ValueError, UnicodeError, RecursionError):
            reducer.feed_corrupt_line()
            continue
        if event is None:
            reducer.feed_non_json_line()
            continue
        reducer.feed_event(event, raw=raw)

    result = OpenCodeReviewProgress(
        session_id=reducer.parent,
        provider_error=reducer.finalize_provider_error(),
    )
    result._may_be_single_envelope = may_be_single_envelope
    return _sanitize_progress(result)


def read_review_progress(path: Path, *, final=False, failed=False, resume_session_id=None) -> OpenCodeReviewProgress:
    """Read a snapshot of complete events from the standalone parent session."""
    progress = OpenCodeReviewProgress(session_id=normalize_session_id(resume_session_id))
    reducer = OpenCodeStreamReducer(
        resume_session_id=resume_session_id,
        failed=failed,
        candidate_fn=_verifier_candidate,
        diagnostic_limit=TAIL_BYTES,
        max_response_bytes=EGM_EVENT_LIMIT,
    )
    job_size = 0
    with path.open("rb") as stream:
        remaining = size = os.fstat(stream.fileno()).st_size
        may_be_single_envelope = 0 < size <= MAX_PARSE_STDOUT_BYTES
        saw_non_blank_line = False
        saw_complete_json_line = False

        def _overflow(processed_until=None):
            return _overflow_progress(
                stream,
                size,
                reducer,
                processed_until=stream.tell() if processed_until is None else processed_until,
                final=final,
                may_be_single_envelope=may_be_single_envelope,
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
            is_first_non_blank_line = False
            if line.strip():
                if not saw_non_blank_line:
                    saw_non_blank_line = True
                    is_first_non_blank_line = True
                    if not line.lstrip().startswith(b"{"):
                        may_be_single_envelope = False
                elif saw_complete_json_line:
                    may_be_single_envelope = False
            if len(line) > EGM_EVENT_LIMIT:
                is_child, extra_consumed = consume_oversized_line_is_child(
                    line,
                    stream,
                    remaining - len(line),
                    reducer.parent,
                    stop_on_invalid=True,
                )
                if is_child:
                    # A complete, proven child record must not discard an
                    # already-completed parent report.
                    remaining -= len(line) + extra_consumed
                    continue
                reducer.feed_corrupt_line()
                return _overflow(line_start)
            if not final and not line.endswith(b"\n"):
                break
            remaining -= len(line)
            try:
                event = decode_event_line(line)
            except (ValueError, UnicodeError, RecursionError):
                reducer.feed_corrupt_line()
                progress.waiting_jobs.clear()
                continue
            if event is None:
                if line.strip():
                    outcome = reducer.feed_non_json_line()
                    if outcome.response_invalidated:
                        progress.report_is_current = False
                        progress.waiting_jobs.clear()
                continue
            if is_first_non_blank_line:
                # Only a complete JSON object on the very first non-blank
                # line proves JSONL framing; inner lines of a pretty-printed
                # single envelope (e.g. ``{}`` inside an array) must not
                # flip the single-envelope heuristic.
                saw_complete_json_line = True
            outcome = reducer.feed_event(event, raw=line)
            progress.session_id = reducer.parent
            if outcome.ignored:
                continue
            if outcome.response_invalidated:
                progress.report_is_current = False
            if outcome.kind == "background_wait":
                if outcome.response_reset or outcome.response_invalidated:
                    progress.waiting_jobs.clear()
                    continue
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
            if (outcome.kind == "tool_use" and not outcome.diagnostic
                    and reducer.parent is not None and extract_session_id_from_obj(event) == reducer.parent):
                part = event.get("part")
                if isinstance(part, dict) and part.get("tool") == "subagent":
                    state = as_object(part.get("state"))
                    metadata = as_object(as_object(state.get("metadata")).get("metadata"))
                    child = metadata.get("sessionID")
                    title = as_object(state.get("input")).get("description")
                    if (state.get("status") == "completed" and not is_error_envelope(state)
                            and isinstance(child, str) and isinstance(title, str)):
                        if child not in progress.launched_jobs:
                            job_size += len(child) + len(title) + 1
                            if job_size > EGM_EVENT_LIMIT:
                                return _overflow()
                            progress.launched_jobs[child] = title
            if outcome.completed:
                report = (
                    outcome.completed_structured
                    if outcome.completed_structured is not None
                    else _extract_progress_report(outcome.completed_text)
                )
                if isinstance(report, dict):
                    progress.pending_at_report.clear()
                    progress.report_message_id = message_id_string(outcome.completed_key)
                    progress.report = report
                    progress.report_timestamp = event.get("timestamp")
                    progress.report_is_current = True

    progress.session_id = reducer.parent
    progress.provider_error = reducer.finalize_provider_error()
    if reducer.invalid_stream:
        failed_progress = OpenCodeReviewProgress(
            session_id=progress.session_id,
            provider_error=progress.provider_error,
        )
        failed_progress._may_be_single_envelope = may_be_single_envelope
        return _sanitize_progress(failed_progress)
    progress._may_be_single_envelope = may_be_single_envelope
    return _sanitize_progress(progress)


def read_verifier_output(
    adapter: OpencodeAdapter,
    req: CliRequest,
    stdout_path: Path,
    *,
    exit_code: int | None,
    timed_out: bool = False,
    review_deadline_detail: str | None = None,
    last_message_path: str | None = None,
) -> tuple[OpenCodeReviewProgress, str | None, dict | None]:
    """Resolve OpenCode verifier progress and legacy single-envelope fallback.

    Single-envelope fallback runs only when the file could actually be a single
    JSON envelope (not a multi-line JSONL stream), keeping resumed and
    non-resumed verifiers on the same bounded tail-diagnostic path.
    """
    progress = read_review_progress(
        stdout_path,
        final=True,
        failed=exit_code != 0,
        resume_session_id=req.resume_session_id,
    )
    session_id = progress.session_id
    structured = progress.report if progress.report_is_current else None
    if (
        not timed_out
        and not review_deadline_detail
        and structured is None
        and progress._may_be_single_envelope
        and stdout_path.is_file()
        and stdout_path.stat().st_size <= MAX_PARSE_STDOUT_BYTES
    ):
        stdout_tail = read_tail(stdout_path, MAX_PARSE_STDOUT_BYTES)
        kind, envelope = parse_single_envelope(stdout_tail, failed=exit_code != 0)
        parent_raw = normalize_session_id(req.resume_session_id)
        envelope_sid = extract_session_id_from_obj(envelope) if isinstance(envelope, dict) else None
        foreign = bool(parent_raw and envelope_sid and envelope_sid != parent_raw)
        if kind == "diagnostic":
            if not foreign:
                progress.provider_error = sanitize_utf8_value(
                    json.dumps(envelope, ensure_ascii=False)
                )[-TAIL_BYTES:]
        elif kind == "incomplete":
            if not foreign:
                merged = ((progress.provider_error or "") + "\n" + INCOMPLETE_LOG)[-TAIL_BYTES:]
                progress.provider_error = sanitize_utf8_value(merged)
        elif kind == "legacy" and exit_code == 0 and not req.egm_required_jobs and not foreign:
            session_id, structured = adapter.parse_output(req, stdout_tail, last_message_path)
    return progress, session_id, structured


def completed_review_jobs(progress, transcript):
    """Only parent-session completion notices before the final answer count."""
    identity = progress._matching_identity()
    sid = identity.session_id
    if not sid or not identity.message_id:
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
        if info.get("id") == identity.message_id:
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
        title = identity.launched_jobs.get(child)
        if title is None:
            continue
        # Outstanding descendants can leave the envelope running even after
        # the immediate child has finished. Only the envelope can attest state.
        text = info.get("text")
        closing = "</background-result>"
        text = text.rstrip() if isinstance(text, str) else ""
        body = ""
        if len(text) > len(child) + len(title) and text.endswith(closing):
            header = f'<background-result kind="subagent" sessionID="{child}" state="completed" description="{title}">'
            if text.startswith(header):
                body = text[len(header):-len(closing)].strip()
        if metadata.get("state") == "completed" and body and body != "Subagent completed without a text response.":
            done.add(child)
        else:
            done.discard(child)
    return {title for child, title in identity.launched_jobs.items()
            if found and child in done and child not in identity.pending_at_report}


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
        # Both worker and verifier enforce step completion when step protocol
        # events are present; worker_output emits the reducer-certified protocol
        # framing for completed responses so direct adapter calls and the worker
        # path apply the same completion condition.
        sid, result = parse_envelope_output(
            stdout_tail,
            resume_session_id=req.resume_session_id,
            try_decode=lambda value: extract_last_expected_result(value, req.result_kind),
            matches=lambda item: looks_like_expected_result(item, req.result_kind) and not is_error_envelope(item),
        )
        return sanitize_utf8_value(sid), sanitize_utf8_value(result)
