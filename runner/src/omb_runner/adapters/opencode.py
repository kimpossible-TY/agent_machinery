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
    extract_single_json_object,
    is_child_line,
    message_id_string,
    normalize_session_id,
    parse_envelope_output,
    parse_single_envelope,
    single_diagnostic_text,
    seek_tail_records,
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


def _update_review_progress(progress, reducer, event, outcome, job_size):
    """Project reducer transitions onto report and subagent evidence."""
    if outcome.ignored:
        return job_size
    if outcome.response_invalidated:
        progress.report_is_current = False
    if outcome.kind == "background_wait" and not (outcome.response_reset or outcome.response_invalidated):
        jobs = event.get("jobs")
        waiting = {
            job["id"]: job["title"] for job in jobs
            if isinstance(job, dict) and job.get("kind") == "subagent"
            and isinstance(job.get("id"), str) and isinstance(job.get("title"), str)
        } if isinstance(jobs, list) else {}
        job_size += sum(len(child) + 1 for child in waiting.keys() - progress.pending_at_report)
        if job_size <= EGM_EVENT_LIMIT:
            progress.waiting_jobs = waiting
            progress.pending_at_report.update(waiting)
            return job_size

    progress.waiting_jobs.clear()
    if (outcome.kind == "tool_use" and not outcome.diagnostic
            and reducer.parent is not None and extract_session_id_from_obj(event) == reducer.parent):
        part = as_object(event.get("part"))
        if part.get("tool") == "subagent":
            state = as_object(part.get("state"))
            metadata = as_object(as_object(state.get("metadata")).get("metadata"))
            child = metadata.get("sessionID")
            title = as_object(state.get("input")).get("description")
            if (state.get("status") == "completed" and not is_error_envelope(state)
                    and isinstance(child, str) and isinstance(title, str)
                    and child not in progress.launched_jobs):
                job_size += len(child) + len(title) + 1
                if job_size <= EGM_EVENT_LIMIT:
                    progress.launched_jobs[child] = title
    if outcome.completed:
        report = outcome.completed_structured or _extract_progress_report(outcome.completed_text)
        if isinstance(report, dict):
            progress.pending_at_report.clear()
            progress.report_message_id = message_id_string(outcome.completed_key)
            progress.report = report
            progress.report_timestamp = event.get("timestamp")
            progress.report_is_current = True
    if job_size > EGM_EVENT_LIMIT:
        progress.launched_jobs.clear()
        progress.pending_at_report.clear()
    return job_size


def _overflow_progress(
    stream,
    size: int,
    reducer: OpenCodeStreamReducer,
    *,
    processed_until: int = 0,
    final: bool = False,
    may_be_single_envelope: bool = False,
    progress: OpenCodeReviewProgress | None = None,
    job_size: int = 0,
) -> OpenCodeReviewProgress:
    """Continue a bounded snapshot without rescanning its proven prefix."""
    progress = progress if progress is not None else OpenCodeReviewProgress()

    def feed(raw):
        nonlocal job_size
        if len(raw) <= EGM_EVENT_LIMIT:
            event, outcome = reducer.feed_record(raw)
        elif is_child_line(raw, reducer.parent):
            return
        else:
            event, outcome = None, reducer.feed_corrupt_line()
        job_size = _update_review_progress(progress, reducer, event, outcome, job_size)

    if final:
        window = 256 * 1024
        stream.seek(processed_until)
        if reducer.parent is None or processed_until == 0:
            # Look for parent evidence only in a contiguous prefix. A line cut
            # by the opening window is left unread for the tail handoff.
            opening_end = min(size, processed_until + window)
            deadline = time.monotonic() + 5.0
            for _ in range(EGM_RECORD_LIMIT):
                line_start = stream.tell()
                if line_start >= opening_end or time.monotonic() >= deadline:
                    break
                raw = stream.readline(opening_end - line_start)
                if not raw or (not raw.endswith(b"\n") and stream.tell() < size):
                    stream.seek(line_start)
                    break
                feed(raw)
        if seek_tail_records(stream, size, stream.tell(), window, reducer):
            may_be_single_envelope = False
            progress.waiting_jobs.clear()
        while stream.tell() < size:
            raw = stream.readline(size - stream.tell())
            if not raw:
                break
            feed(raw)
    else:
        progress.waiting_jobs.clear()

    progress.session_id = reducer.parent
    progress.provider_error = reducer.finalize_provider_error() if final else reducer.provider_error
    # Only validated verdicts qualify as evidence in an overflow snapshot.
    # Partial reports remain available in the ordinary live snapshot.
    if not progress.report_is_current or not looks_like_expected_result(progress.report, "verifier"):
        progress.report = None
        progress.report_message_id = None
        progress.report_timestamp = None
        progress.report_is_current = False
    progress._may_be_single_envelope = may_be_single_envelope
    return _sanitize_progress(progress)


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
                progress=progress,
                job_size=job_size,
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
            if not line:
                reducer.feed_gap()
                may_be_single_envelope = False
                break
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
                outcome = reducer.feed_corrupt_line()
                job_size = _update_review_progress(progress, reducer, None, outcome, job_size)
                return _overflow(line_start)
            if not final and not line.endswith(b"\n"):
                break
            remaining -= len(line)
            event, outcome = reducer.feed_record(line)
            if event is not None and is_first_non_blank_line:
                # A complete object on the first non-blank line proves JSONL
                # framing if another non-blank line follows it.
                saw_complete_json_line = True
            job_size = _update_review_progress(progress, reducer, event, outcome, job_size)
            if job_size > EGM_EVENT_LIMIT:
                return _overflow()

    progress.session_id = reducer.parent
    progress.provider_error = reducer.finalize_provider_error() if final else reducer.provider_error
    if reducer.invalid_stream and not reducer.finished:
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
        with stdout_path.open("rb") as stream:
            raw = stream.read(MAX_PARSE_STDOUT_BYTES + 1)
        if len(raw) > MAX_PARSE_STDOUT_BYTES:
            return progress, session_id, structured
        kind, envelope = parse_single_envelope(raw, failed=exit_code != 0)
        parent_raw = normalize_session_id(req.resume_session_id)
        envelope_sid = extract_session_id_from_obj(envelope) if isinstance(envelope, dict) else None
        foreign = bool(parent_raw and envelope_sid and envelope_sid != parent_raw)
        if kind == "diagnostic":
            if not foreign:
                progress.provider_error = sanitize_utf8_value(
                    single_diagnostic_text(envelope, json.dumps(envelope, ensure_ascii=False), failed=exit_code != 0)
                )[-TAIL_BYTES:]
        elif kind == "incomplete":
            if not foreign:
                merged = ((progress.provider_error or "") + "\n" + INCOMPLETE_LOG)[-TAIL_BYTES:]
                progress.provider_error = sanitize_utf8_value(merged)
        elif kind == "legacy" and exit_code == 0 and not req.egm_required_jobs and not foreign:
            session_id, structured = adapter.parse_output(req, raw.decode("utf-8"), last_message_path)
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
        validate_legacy_failure = None
        if req.result_kind == "verifier" and not req.egm_required_jobs:
            # Import at call time because cli_runner owns schema validation
            # and imports this adapter for the completed-report path.
            from ..cli_runner import validate_verifier_result

            validate_legacy_failure = validate_verifier_result
        sid, result = parse_envelope_output(
            stdout_tail,
            resume_session_id=req.resume_session_id,
            try_decode=lambda value: extract_last_expected_result(value, req.result_kind),
            matches=lambda item: looks_like_expected_result(item, req.result_kind) and not is_error_envelope(item),
            validate_legacy_failure=validate_legacy_failure,
        )
        return sanitize_utf8_value(sid), sanitize_utf8_value(result)
