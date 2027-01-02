"""Versioned, local observations. Kept byte-identical in both standalone runners.

Only emit explicitly selected metadata. Never serialize a context, a CLI response,
a free-form reason, a path, a session ID or a prompt into this stream.
"""
from functools import lru_cache
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from . import __version__

SOURCE = "math" if __package__ == "math_runner" else "omb"
VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS harness_stream (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  stream_id TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS harness_events (
  cursor INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  schema_version INTEGER NOT NULL,
  source TEXT NOT NULL,
  kind TEXT NOT NULL,
  occurred_at INTEGER NOT NULL,
  run_id TEXT,
  transition_seq INTEGER,
  data_json TEXT NOT NULL,
  UNIQUE(run_id, transition_seq)
);
CREATE INDEX IF NOT EXISTS idx_harness_run ON harness_events(run_id, cursor);
"""


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def label(value):
    """Machine identifiers only. Keep nonstandard identifiers joinable without copying prose."""
    if not isinstance(value, str) or not value:
        return None
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@+\-]{0,127}", value):
        return value
    return "hash-" + digest(value)


def revision(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value) else None


def _sha256(value):
    return value if isinstance(value, str) and len(value) == 64 and revision(value) else None


def _obj(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


@lru_cache(maxsize=1)
def code_hash():
    """Fingerprint the installed package, including local changes, once per process."""
    root = Path(__file__).parent
    result = sha256()
    try:
        for path in sorted([*root.rglob("*.py"), *root.glob("schemas/*.json")]):
            if not path.is_symlink() and path.is_file():
                result.update(path.relative_to(root).as_posix().encode() + b"\0")
                result.update(sha256(path.read_bytes()).digest())
    except OSError:
        return None
    return result.hexdigest()


def request_metadata(req):
    raw = req.prompt.encode("utf-8", errors="surrogateescape")
    return dict(step=label(req.step_name), prompt_sha256=sha256(raw).hexdigest(), prompt_bytes=len(raw),
                requested_effort=label(req.effort), resumed=bool(req.resume_session_id),
                read_only=bool(req.read_only), usage=None)


# CLI result parsing is deliberately tail-only. Usage, in contrast, can be
# emitted once per tool step throughout the log. Bound both work and memory.
MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_USAGE_ROWS = 100_000
USAGE_SOURCES = ("codex", "opencode", "agy")


def reserve_log_paths(directory, prefix):
    """Keep each invocation's streams and final message together across restarts."""
    stem = prefix
    while True:
        stdout = directory / f"{stem}.stdout.log"
        stderr = directory / f"{stem}.stderr.log"
        message = directory / f"{stem}.last-message.json"
        # A process can stop before its attempt reaches SQLite. Retain every
        # partial file, including a final message with no matching streams.
        if not os.path.lexists(message) and not os.path.lexists(stderr):
            try:
                stdout.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
            else:
                stderr.touch(mode=0o600, exist_ok=False)
                return stdout, stderr, message
        stem = f"{prefix}.run-{uuid4().hex[:16]}"


def observe_usage(meta, executor, stdout_path, *, interrupted=False):
    """Sum only native accounting events, never model-generated text or estimates."""
    if executor not in USAGE_SOURCES:
        return
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(stdout_path, flags), "rb") as log:
            info = os.fstat(log.fileno())
            if not stat.S_ISREG(info.st_mode):
                return
            meta["usage"] = _accounting(log, executor, info.st_size, interrupted)
    except OSError:
        pass  # An unavailable log is not evidence of zero usage.


def _agy_usage(log, size, interrupted):
    """`agy --output-format json` reports one aggregate for the entire request."""
    if not 0 < size <= min(MAX_LINE_BYTES, MAX_LOG_BYTES):
        return None
    raw = log.read(size + 1)
    if len(raw) != size:
        return None
    try:
        event = _obj(json.loads(raw))
    except (ValueError, RecursionError):
        return None
    # Exclude subcommands (including `agy usage`) and model-produced JSON.
    # Never recurse into response, structured_output or diagnostics.
    if ("command" in event or event.get("status") not in ("SUCCESS", "ERROR")
            or not isinstance(event.get("conversation_id"), str)
            or _count(event.get("num_turns")) is None or not isinstance(event.get("response"), str)):
        return None
    native = _obj(event.get("usage"))
    tokens = dict(input_tokens=_count(native.get("input_tokens")),
                  output_tokens=_count(native.get("output_tokens")),
                  cached_input_tokens=_count(native.get("cache_read_tokens")),
                  reasoning_tokens=_count(native.get("thinking_tokens")))
    if all(value is None for value in tokens.values()):
        return None
    partial = interrupted or event["status"] != "SUCCESS" or bool(event.get("error"))
    return dict(source="agy", coverage="partial_stream" if partial else "full_stream",
                reported_steps=1, cache_write_tokens=None, reported_cost_usd=None, **tokens)


def _accounting(log, executor, size, interrupted):
    if executor == "agy":
        return _agy_usage(log, size, interrupted)
    complete = not interrupted and size <= MAX_LOG_BYTES
    remaining = min(size, MAX_LOG_BYTES)
    rows = []
    seen_parts = set()
    skipping = False
    while remaining:
        line = log.readline(min(remaining, MAX_LINE_BYTES))
        remaining -= len(line)
        if not line:
            complete = False
            break
        overflow = not line.endswith(b"\n") and (remaining > 0 or size > MAX_LOG_BYTES)
        if skipping or overflow:
            complete, skipping = False, overflow
            continue
        if not line.strip():
            continue
        try:
            event = _obj(json.loads(line))
        except (ValueError, RecursionError):
            complete = False
            continue
        if executor == "codex" and event.get("type") == "turn.completed":
            usage = _obj(event.get("usage"))
            rows.append((usage.get("input_tokens"), usage.get("output_tokens"),
                         usage.get("cached_input_tokens"), None, usage.get("reasoning_output_tokens"), None))
        if executor == "opencode" and event.get("type") == "step_finish":
            part = _obj(event.get("part"))
            part_id = part.get("id")
            if isinstance(part_id, str) and 0 < len(part_id) <= 128:
                if part_id in seen_parts:
                    complete = False
                    continue
                seen_parts.add(part_id)
            tokens = _obj(part.get("tokens"))
            cache = _obj(tokens.get("cache"))
            rows.append((tokens.get("input"), tokens.get("output"), cache.get("read"), cache.get("write"),
                         tokens.get("reasoning"), part.get("cost")))
        if len(rows) >= MAX_USAGE_ROWS:
            complete = False
            break
    if not rows:
        return None
    usage = {"source": executor, "coverage": "full_stream" if complete else "partial_stream",
             "reported_steps": len(rows), "reported_cost_usd": None}
    for i, name in enumerate(("input_tokens", "output_tokens", "cached_input_tokens",
                              "cache_write_tokens", "reasoning_tokens")):
        values = [_count(row[i]) for row in rows]
        usage[name] = _count(sum(values)) if None not in values else None
    prices = [row[-1] for row in rows]
    if all(type(p) in (float, int) and 0 <= p < 1e12 for p in prices):
        usage["reported_cost_usd"] = math.fsum(prices)
    return usage


def append(conn, kind, at, data, *, run_id=None, seq=None, event_id=None, source=SOURCE):
    """The caller owns the same transaction that commits the underlying fact."""
    if not conn.in_transaction:
        raise RuntimeError("harness event requires a transaction")
    if not conn.execute("SELECT 1 FROM harness_stream").fetchone():
        conn.execute("INSERT INTO harness_stream VALUES (1,?)", (uuid4().hex,))
    conn.execute("""INSERT INTO harness_events
        (event_id,schema_version,source,kind,occurred_at,run_id,transition_seq,data_json)
        VALUES (?,?,?,?,?,?,?,?)""",
        (event_id or uuid4().hex, VERSION, source, kind, at, run_id, seq,
         json.dumps(data, separators=(",", ":"), allow_nan=False)))


def _version(ctx):
    policy = ctx.get("verification_policy")
    return dict(version=__version__, code_sha256=code_hash(),
                policy_sha256=digest(policy) if policy is not None else None,
                stage=label(_obj(ctx.get("verification_plan")).get("stage")))


def _selection_request(ctx):
    """Snapshot the request separately from the selected and actually executed profiles.

    A review may bypass the main selector. A resumed Math run may change its request.
    Never infer either a live selection or a simulation from a missing flag.
    """
    options = ctx if SOURCE == "omb" else _obj(ctx.get("routing_request"))
    task = _obj(ctx.get("selector_input")) if SOURCE == "omb" else options
    live = options.get("live_selector")
    return dict(
        live_requested=live if type(live) is bool else None,
        decision_file_supplied=bool(options.get("decision_file")) if "decision_file" in options else None,
        profile=label(task.get("requested_profile") or task.get("profile_id")),
        executor=label(task.get("cli")), model=_model(task.get("model")),
        preference=label(task.get("preference")),
        required_tools=[label(t) for t in task.get("required_tools") or []],
    )


def _verification_spec(spec):
    selection = _obj(spec.get("selection"))
    return dict(role=label(spec.get("role")), strategy=label(spec.get("strategy")),
                required=bool(spec.get("required", True)), profile=label(spec.get("profile")),
                allowed_tiers=[t for t in selection.get("allowed_tiers") or [] if _count(t) is not None],
                required_tools=[label(t) for t in selection.get("required_tools") or []])


def created(conn, run_id, ctx, now, repo, base, *, authorized, max_retries,
            task=None, plan=None, scope=None, target=None):
    selector = _obj(ctx.get("selector_input"))
    mode = ("review" if ctx.get("review_only") else "implementation") if SOURCE == "omb" else (
        "authoring" if ctx.get("authoring_prompt") else "repair")
    experiment = label(os.environ.get("HARNESS_EXPERIMENT_ID"))
    variant = label(os.environ.get("HARNESS_VARIANT"))
    task_input = _obj(ctx.get("task_snapshot"))
    signature = ([task_input.get(k) for k in ("goal", "acceptance", "verification", "write_paths")]
                 if SOURCE == "omb" else [target, ctx.get("scope_args"), ctx.get("authoring_prompt")])
    append(conn, "run.created", now, dict(
        harness=_version(ctx), project_key=digest(str(repo)), task_id=label(task), plan_id=label(plan),
        task_sha256=digest(signature), authorized=bool(authorized), max_retries=max_retries,
        base_revision=revision(base), mode=mode, scope=label(scope), dry_run=bool(ctx.get("dry_run")),
        intent=label(selector.get("routing_intent")) if SOURCE == "omb" else "math",
        selection_request=_selection_request(ctx),
        experiment_id=experiment, variant=variant if experiment else None,
        case_id=label(os.environ.get("HARNESS_CASE_ID")) if experiment else None,
        compile_requested=bool(ctx.get("check_compile") or ctx.get("authoring_prompt")) if SOURCE == "math" else None,
    ), run_id=run_id, seq=0)


def _model(value):
    # Preserve nested provider/vendor/model identifiers, excluding absolute or relative paths.
    if (isinstance(value, str) and len(value) <= 160 and "/" in value
            and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:+@-]*", s) for s in value.split("/"))):
        return value
    return label(value)


def _verdict(result, *, effective=False):
    verdict = result.get("verdict")
    if effective and verdict == "pass" and result.get("unverified_items"):
        return "unverified"
    return verdict if verdict in ("pass", "fail", "blocked", "unverified") else None


def _commands(result, step_name, reused):
    """Project the evidence considered at this checkpoint, including reused preflight tests."""
    if step_name == "verify:preflight":
        commands = result.get("results")
    elif step_name == "gate":
        commands = _obj(result.get("checks")).get("verification")
    else:
        return []
    evidence = []
    for row in commands if isinstance(commands, list) else ():
        if not isinstance(row, dict) or not isinstance(row.get("command"), str):
            continue
        test = _obj(_obj(row.get("test_log")).get("result"))
        status = test.get("test_status")
        evidence.append(dict(
            command_sha256=digest(row["command"]), reused=reused and step_name == "gate",
            exit_code=row.get("exit_code") if type(row.get("exit_code")) is int else None,
            timed_out=row.get("timed_out") if type(row.get("timed_out")) is bool else None,
            test_status=status if status in ("passed", "failed", "unverified") else None,
            test_count=_count(test.get("tests")),
        ))
    return evidence


def _request(value):
    """Restrict optional adapter diagnostics to v1 measurements even if adapters add fields."""
    req = _obj(value)
    if not _sha256(req.get("prompt_sha256")) or _count(req.get("prompt_bytes")) is None:
        return None
    raw = _obj(req.get("usage"))
    usage = None
    if (raw.get("source") in USAGE_SOURCES and _count(raw.get("reported_steps"))
            and raw.get("coverage") in ("partial_stream", "full_stream")):
        usage = {k: _count(raw.get(k)) for k in ("input_tokens", "output_tokens", "cached_input_tokens",
                                                "cache_write_tokens", "reasoning_tokens", "reported_steps")}
        price = raw.get("reported_cost_usd")
        usage.update(source=raw["source"], coverage=raw["coverage"],
                     reported_cost_usd=price if type(price) in (float, int) and 0 <= price < 1e17 else None)
    return dict(step=label(req.get("step")), status=label(req.get("status")),
                exit_code=req.get("exit_code") if type(req.get("exit_code")) is int else None,
                prompt_sha256=req["prompt_sha256"], prompt_bytes=req["prompt_bytes"],
                requested_effort=label(req.get("requested_effort")), resumed=req.get("resumed") is True,
                read_only=req.get("read_only") is True, usage=usage)


def _attempt(rec, row_id, retries, reused):
    result = _obj(rec.result_json)
    step = rec.step_name.split(":")[0]
    role = {"exec": "repair" if retries else "implementation",
            "authoring": "authoring", "architect_rewrite": "repair", "scoped_fix": "repair",
            "verify": "verification", "model_select": "selection", "gate": "gate",
            "init": "setup"}.get(step, "other")
    worker = None
    if role in ("implementation", "authoring", "repair"):
        worker = result.get("status") or _obj(result.get("worker")).get("status")
    passed = result.get("passed") if role == "gate" and rec.status != "paused" else None
    failures = result.get("failures")
    failed_checks = []
    if isinstance(failures, list) and role in ("gate", "verification"):
        for failure in failures:
            gate = _obj(failure).get("gate")
            if gate in ("verification", "test_log", "verifying", "merge_gui", "repo_status",
                        "write_scope", "verify_files", "acceptance_check", "pm_packet", "merge",
                        "repo_invariants", "companion_paths", "clean_commit"):
                failed_checks.append(gate)
    stage = result.get("failed_stage")
    compile_check = _obj(result.get("compile_check"))
    compiled = compile_check.get("passed") if role == "gate" else None
    return dict(
        id=row_id, step=label(rec.step_name), role=role, number=rec.attempt,
        executor=label(rec.executor), profile=label(rec.profile_id), model=_model(rec.model),
        quota_group_key=digest(rec.quota_group) if rec.quota_group else None,
        status=label(rec.status), exit_code=rec.exit_code,
        started_at=rec.started_at, finished_at=rec.finished_at,
        worker_status=worker if worker in ("completed", "needs_input", "blocked") else None,
        reported_verdict=_verdict(result), checked_revision=revision(result.get("checked_sha")),
        gate_passed=passed if type(passed) is bool else None,
        failed_checks=sorted(set(failed_checks)), command_evidence=_commands(result, rec.step_name, reused),
        failed_stage=stage if stage in ("typst-lint", "math-lexicon", "section-check",
                                        "reader-check", "document-check", "typst-compile") else None,
        defects=_count(result.get("defect_count")),
        compile_passed=compiled if type(compiled) is bool else None,
        compiled_sha256=_sha256(compile_check.get("target_sha256")),
        evidence_sha256=_sha256(rec.evidence_sha256),
        requests=[req for raw in rec.request_metadata if (req := _request(raw)) is not None],
    )


def _signal(reason, after, records):
    # Classify observations, not root causes. Reasons can contain raw CLI errors.
    for rec in records:
        if rec.status in ("quota_429", "auth_error", "timed_out", "transient_error", "invalid_output",
                          "nonzero_exit", "write_boundary_violation", "needs_input", "preflight_rejected"):
            return rec.status
    if after == "CANCELLED":
        return "cancelled"
    if reason in ("operator_approved", "approved_by_operator"):
        return "approval"
    if reason in ("policy_preflight_failed", "candidate_recheck_failed", "spec_change_requires_approval"):
        return reason
    if reason.startswith("retry_with_gate_feedback"):
        return "escalate" if "escalated" in reason else "downgrade" if "downgraded" in reason else "retry"
    if after in ("PAUSED_QUOTA", "PAUSED_APPROVAL"):
        return after.lower()
    if any(r.step_name.startswith("gate") and r.status == "failed" for r in records):
        return "gate_failed"
    if after in ("BLOCKED", "FAILED"):
        return "selection_failed" if any(r.step_name == "model_select" for r in records) else "other_failure"
    return None


def transition(conn, run_id, ctx, now, seq, before, after, reason, records, ids,
               *, candidate, retries, catalog, selector_task, authorized, verified=None):
    selection = next((_obj(r.result_json) for r in records if r.step_name == "model_select"), {})
    assessment = _obj(ctx.get("assessment") or _obj(ctx.get("dispatch_assignment")).get("assessment"))
    checks = []
    if before in ("VERIFYING", "GATING"):
        proofs = _obj(ctx.get("work_item_role_checkouts"))
        for role, result in _obj(ctx.get("verification_results")).items():
            result = _obj(result)
            checks.append(dict(role=label(role), verdict=_verdict(result, effective=True),
                               checkout_revision=revision(proofs.get(role)),
                               checked_revision=revision(result.get("checked_sha"))))
    reused = bool(ctx.get("verification_preflight"))
    attempts = [_attempt(r, idx, retries, reused) for r, idx in zip(records, ids, strict=True)]
    dirty = None
    if before == "GATING":
        gate = _obj(ctx.get("gate_summary"))
        dirty = _obj(_obj(gate.get("checks")).get("repo_status")).get("dirty")
    order = ctx.get("candidate_order") or [_obj(c).get("id") for c in ctx.get("candidates") or []]
    append(conn, "run.transition", now, dict(
        harness=_version(ctx), from_state=before, state=after, retry_count=retries,
        signal=_signal(reason, after, records), reason_sha256=digest(reason), dry_run=bool(ctx.get("dry_run")),
        authorized=bool(authorized), candidate_dirty=dirty if type(dirty) is bool else None,
        candidate_revision=revision(candidate), verified_revision=revision(verified),
        selector_task_id=label(selector_task), catalog_sha256=_sha256(catalog),
        selection_request=_selection_request(ctx),
        selector_policy=label(selection.get("policy_version")),
        simulation=selection.get("simulation") if type(selection.get("simulation")) is bool else None,
        intent=label(assessment.get("routing_intent")),
        complexity_tier=_count(assessment.get("complexity_tier")), impact_tier=_count(assessment.get("impact_tier")),
        minimum_tier=_count(assessment.get("minimum_tier")),
        fix_minimum_tier_override=_count(ctx.get("fix_minimum_tier_override")),
        requires_gui=assessment.get("requires_gui") if type(assessment.get("requires_gui")) is bool else None,
        candidate_order=[label(profile) for profile in order],
        verification=[_verification_spec(_obj(spec)) for spec in ctx.get("verification_specs") or []],
        checks=checks, attempts=attempts,
    ), run_id=run_id, seq=seq)
