"""Deterministic state machine for math-runner (`run`, `approve`, `resume`, `cancel`, `status`, `list`)."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import difflib
import json
from pathlib import Path
import re
import shlex
import time
from typing import Any

from .readiness_recovery import note_auth_failure, record_readiness_event
from .route_binding import (
    _candidate_route, _reusable_resume_session, _retain_matching_sessions, _simulation, _simulation_pending,
)
from . import __version__
from . import aci
from . import reader_policy
from .adapters import CliRequest
from .cli_runner import run_cli
from .config import MathRunnerConfig
from .effort import resolve_effective_effort
from .gate import (
    GateInputError,
    GateQuotaError,
    _strip_raw_for_public,
    consolidate_defects_and_repair_targets,
    resolve_lexicon_file,
    run_scoped_compile,
    run_gate,
    run_lexicon_preflight,
    run_pending_subsections_gate,
    run_scope_stage1_preflight,
    run_stage1_typst_lint,
    run_stage4_document_check,
)
from . import reducer
from . import selector
from .selection_policy import next_candidate as _pick_next_candidate
from . import store
from .typst_scope import (
    extract_enclosing_context_snippet,
    extract_structure,
    infer_repo_root,
    parse_line_range,
    resolve_scope,
)
from .workspace_guard import (
    capture_workspace_snapshot,
    sha256_file,
    verify_and_rollback_if_violated,
)


class RunnerError(RuntimeError):
    """Input, usage, or invalid lifecycle operation error (exit code 2)."""


class ChangedModelError(RunnerError):
    """The saved catalog route cannot be used until its identity is restored."""


def _refresh_deferred_candidates(ctx: dict, now: int) -> None:
    """Promote deferred (cooling) peers that have recovered back into
    ``candidates`` at their ``candidate_order`` position, re-evaluated
    immediately before dispatch.  Still-cooling peers stay deferred and
    their resume times stay in ``quota_resets``."""
    deferred = [c for c in (ctx.get("deferred_fallbacks") or []) if isinstance(c, dict)]
    if not deferred:
        # Still honour a stored candidate_order for the active list.
        order = [p for p in (ctx.get("candidate_order") or []) if isinstance(p, str)]
        if order:
            start = int(ctx.get("active_candidate_idx") or 0)
            remaining = list(ctx.get("candidates", [])[start:])
            by_id = {c["id"]: c for c in remaining}
            ranked = [by_id[p] for p in order if p in by_id]
            if ranked:
                head = list(ctx.get("candidates", [])[:start])
                tail = ranked + [c for c in remaining if c["id"] not in {r["id"] for r in ranked}]
                ctx["candidates"] = head + tail
        return
    resets = ctx.get("deferred_fallback_resets") if isinstance(ctx.get("deferred_fallback_resets"), dict) else {}
    recovered, still = [], []
    for cand in deferred:
        until = resets.get(cand["id"])
        if type(until) is int and until > now:
            still.append(cand)
        else:
            recovered.append(cand)
    ctx["deferred_fallbacks"] = still
    if still:
        qr = list(ctx.get("quota_resets") or [])
        for cand in still:
            until = resets.get(cand["id"])
            if type(until) is int and until > now and until not in qr:
                qr.append(until)
        ctx["quota_resets"] = qr
    if not recovered:
        return
    order = [p for p in (ctx.get("candidate_order") or []) if isinstance(p, str)]
    rank = {pid: i for i, pid in enumerate(order)}
    fallback_rank = len(order)
    start = int(ctx.get("active_candidate_idx") or 0)
    head = list(ctx.get("candidates", [])[:start])
    tail = list(ctx.get("candidates", [])[start:])
    merged = sorted(tail + recovered, key=lambda c: rank.get(c["id"], fallback_rank))
    ctx["candidates"] = head + merged


def _refresh_dispatch_state(ctx: dict, config: MathRunnerConfig, run_id: str, now: int) -> bool:
    """Re-evaluate readiness and approved candidate order immediately before dispatch.

    Re-reads one validated readiness snapshot (when configured) so extended
    cooldowns, new auth failures and expired group timers are reflected in the
    dispatch list.  Recovered deferred candidates return to their stored
    ``candidate_order`` position; still-cooling candidates move back to the
    deferred list with their exact per-candidate resume deadline.
    """
    rreq = ctx.get("routing_request") if isinstance(ctx.get("routing_request"), dict) else {}
    readiness_path = rreq.get("readiness_path")
    catalog_path = rreq.get("catalog_path")
    snapshot = None
    if selector._has_readiness(readiness_path) and catalog_path and not rreq.get("cli"):
        run_dir = _run_dir(config, run_id)
        try:
            selector._protect_dispatch_inputs(
                run_dir, catalog_path, readiness_path, rreq.get("decision_file"),
                rreq.get("selector_state_path") or config.default_selector_state,
                config.db_path, rreq.get("target_file") or ctx.get("target_file"))
        except (ValueError, OSError, RuntimeError):
            return False
        snapshot = selector.load_math_readiness_snapshot(
            config, run_dir=_run_dir(config, run_id), catalog_path=catalog_path,
            readiness_path=readiness_path, now=now,
            effective_filename="dispatch-resolved-catalog.json",
        )
        if snapshot is None:
            return False
    ctx.setdefault("deferred_fallbacks", ctx.get("deferred_candidates") or [])
    approved = ctx.get("approved_candidates")
    approved = dict(approved) if isinstance(approved, dict) else {}
    for cand in [*(ctx.get("candidates") or []), *(ctx.get("deferred_fallbacks") or [])]:
        if isinstance(cand, dict) and isinstance(cand.get("id"), str):
            approved.setdefault(cand["id"], cand)
    ctx["approved_candidates"] = approved
    order = [pid for pid in (ctx.get("candidate_order") or []) if isinstance(pid, str)]
    existing = [c.get("id") for c in [*(ctx.get("candidates") or []), *(ctx.get("deferred_fallbacks") or [])]
                if isinstance(c, dict) and isinstance(c.get("id"), str)]
    for pid in [*existing, *approved.keys()]:
        if pid in approved and pid not in order:
            order.append(pid)

    old_candidates = list(ctx.get("candidates") or [])
    start = int(ctx.get("active_candidate_idx") or 0)
    consumed = old_candidates[:start]
    consumed_ids = {c.get("id") for c in consumed if isinstance(c, dict)}

    runtime = ctx.get("runtime_cooldowns") if isinstance(ctx.get("runtime_cooldowns"), dict) else {}
    runtime = {str(k): v for k, v in runtime.items() if type(v) is int and v > now}
    ctx["runtime_cooldowns"] = runtime
    profile_resets = snapshot["profile_resets"] if snapshot else {}
    group_resets = snapshot["group_resets"] if snapshot else {}
    permanently_disabled = set(snapshot["permanently_disabled"]) if snapshot else set()
    effective_profiles = {}
    if snapshot:
        effective_profiles = {
            p["id"]: p for p in (snapshot.get("effective_catalog") or {}).get("profiles", [])
            if isinstance(p, dict) and isinstance(p.get("id"), str)
        }
    runtime_disabled = set(ctx.get("disabled_profiles") or [])
    previous_deferred = ctx.get("deferred_fallback_resets")
    previous_deferred = previous_deferred if isinstance(previous_deferred, dict) else {}
    active_list: list[dict] = []
    deferred_list: list[dict] = []
    deferred_resets: dict[str, int] = {}
    for pid in order:
        if pid not in approved or pid in consumed_ids:
            continue
        cand = approved[pid]
        group = cand.get("quota_group")
        deadline_values = [profile_resets.get(pid), group_resets.get(group), runtime.get(group)]
        if snapshot is None:
            # Without a readiness snapshot the previous deferred timer is
            # the only available source; with a snapshot, timers are
            # authoritative so an expired/cleared cooldown recovers.
            deadline_values.append(previous_deferred.get(pid))
        deadlines = [value for value in deadline_values if type(value) is int and value > now]
        until = max(deadlines) if deadlines else None
        if pid in runtime_disabled or pid in permanently_disabled:
            continue
        profile = effective_profiles.get(pid) if snapshot else None
        if snapshot and (profile is None or profile.get("availability") != "available"):
            if until is not None:
                deferred_list.append(cand)
                deferred_resets[pid] = until
            continue
        if until is not None:
            deferred_list.append(cand)
            deferred_resets[pid] = until
        else:
            active_list.append(cand)

    ctx["candidates"] = consumed + active_list
    ctx["active_candidate_idx"] = len(consumed)
    ctx["deferred_fallbacks"] = deferred_list
    ctx["deferred_candidates"] = deferred_list
    ctx["deferred_fallback_resets"] = deferred_resets
    ctx["candidate_order"] = order
    active_group_timers = {
        group: until for group, until in {**group_resets, **runtime}.items()
        if type(until) is int and until > now
    }
    ctx["blocked_quota_groups"] = sorted(active_group_timers)
    resets = {
        value for value in (
            *profile_resets.values(), *group_resets.values(), *runtime.values(),
            *deferred_resets.values(),
        ) if type(value) is int and value > now
    }
    ctx["quota_resets"] = sorted(resets)
    return True


def _run_dir(config: MathRunnerConfig, run_id: str) -> Path:
    d = config.state_dir / "runs" / run_id
    (d / "logs").mkdir(parents=True, exist_ok=True, mode=0o700)
    (d / "reports").mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _safe_stem(path_str: str) -> str:
    stem = Path(path_str).stem
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", stem).strip("_") or "section"


def _skill_paths(config: MathRunnerConfig) -> dict[str, str]:
    mw = config.skills_root / "math-writing-and-logic" / "SKILL.md"
    mt = config.skills_root / "my-typst-style" / "SKILL.md"
    return {
        "math_writing_and_logic": str(mw),
        "my_typst_style": str(mt),
    }


def _refresh_default_candidates(config, run_dir, ctx, now, *, target_file=None):
    """Refresh automatic catalog choices without restarting an authoring or repair step."""
    request = ctx["routing_request"]
    path = request.get("catalog_path")
    if not path or any(request.get(k) for k in ("cli", "profile_id", "live_selector", "decision_file")):
        return
    default = selector.DIRECT_CLI_DEFAULTS["codex"]
    legacy = dict(default, id="codex-sol", model="gpt-6.1-sol")
    selector._validate_catalog_path(path)
    if not Path(path).exists():
        if ctx.get("candidates") == [legacy]:
            ctx["candidates"] = [dict(default)]
            ctx["routing_migration"] = "catalogless_codex_default_6_2"
            ctx["resume_sessions"] = {}
            ctx["resume_session_routes"] = {}
        return
    fresh = selector.resolve_routing_candidates(
        config, run_dir=run_dir,
        target_file=target_file or request.get("target_file") or ctx.get("target_file") or "resume",
        selector_state_path=request.get("selector_state_path"),
        scope={}, has_authoring_prompt=False,
        catalog_path=path, readiness_path=request.get("readiness_path"), now=now,
        runtime_cooldowns=ctx.get("runtime_cooldowns"),
    )
    if fresh.get("error") == "selector_input_output_conflict":
        raise RunnerError("selector_input_output_conflict")
    if fresh["status"] not in ("assigned", "paused_quota"):
        return
    ctx["resolved_catalog_sha"] = fresh.get("resolved_catalog_sha")
    old = ctx.get("candidates", []) + ctx.get("deferred_candidates", [])
    # Refresh may omit a previously authorized worker during an auth outage.
    # Bind readiness to the original route across refreshes, including outages.
    for worker in old:
        ctx.setdefault("prior_default_routes", {}).setdefault(worker["id"], worker)
    ctx["prior_default_ids"] = sorted(set(ctx.get("prior_default_ids", [])) | {c["id"] for c in old})
    prior = ctx.get("prior_default_routes", {})
    active = [c for c in fresh.get("candidates", []) if prior.get(c["id"], c) == c]
    deferred = [c for c in fresh.get("deferred_candidates", []) if prior.get(c["id"], c) == c]
    _retain_matching_sessions(ctx, old, active + deferred)
    ctx["candidate_order"] = fresh.get("candidate_order", [])
    ctx["candidates"] = active or deferred
    ctx["deferred_candidates"] = deferred if active else []


def _restore_legacy_cooldowns(ctx):
    if "runtime_cooldowns" in ctx:
        return
    groups = list(ctx.get("blocked_quota_groups", []))
    resets = [t for t in ctx.get("quota_resets", []) if type(t) is int and t >= 0]
    from .readiness_recovery import legacy_cooldowns
    ctx["runtime_cooldowns"] = legacy_cooldowns(groups, resets, (ctx.get("routing_request") or {}).get("readiness_path"))


def _record_math_cooldown(ctx, group, until):
    timers = ctx.setdefault("runtime_cooldowns", {})
    timers[group] = max(timers.get(group, 0), until)
    ctx["blocked_quota_groups"] = sorted(set(ctx.get("blocked_quota_groups", [])) | {group})


def _pick_dispatch_candidate(config, run_dir, ctx, now, target_file=None):
    _restore_legacy_cooldowns(ctx)
    request = ctx.get("routing_request") or {}
    # Legacy contexts did not persist the target document; the run row is
    # its owner, so callers pass it explicitly for collision checks.
    if target_file:
        request = {**request, "target_file": target_file}
    elif not request.get("target_file") and ctx.get("target_file"):
        request = {**request, "target_file": ctx["target_file"]}
    candidates = ctx.get("candidates") or []
    if (ctx.get("routing_mode") == "profile" and not ctx.get("dispatch_assignment")
            and request.get("profile_id") and request.get("catalog_path") and not request.get("cli")):
        # Legacy pins authorize only the saved identity, never new fallback IDs.
        ctx["dispatch_assignment"] = {"standalone_minimum_tier": 0, "assigned_fallback_ids": []}
    # Older live fallbacks retained only the deterministic local candidate list.
    if (ctx.get("routing_mode") == "selector_fallback" and not ctx.get("dispatch_assignment")
            and request.get("live_selector") and not any(request.get(k) for k in ("profile_id", "decision_file", "cli"))):
        ctx["dispatch_assignment"] = {"standalone_minimum_tier": 0, "assessment": {}}
    if ctx.get("routing_mode") == "selector" and not ctx.get("dispatch_assignment"):
        ctx["quota_resets"] = []
        return None, None
    if ctx.get("routing_mode") == "catalog_default" and "deferred_candidates" not in ctx:
        _refresh_default_candidates(config, run_dir, ctx, now, target_file=target_file)
        candidates = ctx.get("candidates") or []
        ctx["active_candidate_idx"] = 0
    # Recheck originally cooling peers without accepting a replacement model
    # under a reused ID.
    deferred = ctx.get("deferred_candidates") or []
    timers = ctx.get("runtime_cooldowns", {})
    permanent = set(ctx.get("blocked_quota_groups", [])) - set(timers)
    allowed = [c for c in candidates + deferred
               if c["quota_group"] not in permanent and c["id"] not in ctx.get("disabled_profiles", [])]
    rank = {pid: i for i, pid in enumerate(ctx.get("candidate_order", []))}
    allowed.sort(key=lambda c: rank.get(c["id"], len(rank)))
    current, resets = selector.checked_math_candidates(
        config, run_dir, request, allowed, now, assignment=ctx.get("dispatch_assignment"), runtime=timers,
        preferred=ctx.get("question_worker"), disabled_profiles=ctx.get("disabled_profiles", []),
        assigned_workers=[*ctx.get("prior_default_routes", {}).values(), *candidates, *deferred],
        assigned_worker_ids=[*ctx.get("prior_default_ids", []), *(c["id"] for c in candidates + deferred)],
    )
    if deferred or ctx.get("candidate_order"):
        candidates = [*candidates, *(c for c in deferred if c in current)]
        candidates.sort(key=lambda c: rank.get(c["id"], len(rank)))
        ctx["candidates"] = candidates
        ctx["active_candidate_idx"] = 0
        ctx["deferred_candidates"] = [c for c in deferred if c not in current]
    expired = {group for group, until in timers.items() if until <= now}
    if expired:
        ctx["blocked_quota_groups"] = sorted(set(ctx.get("blocked_quota_groups", [])) - expired)
        ctx["active_candidate_idx"] = 0
    ctx["runtime_cooldowns"] = {g: t for g, t in timers.items() if t > now}
    ctx["quota_resets"] = resets
    positions = {c["id"]: i for i, c in enumerate(candidates)}
    for candidate in current:
        if candidate["id"] in positions and candidate["quota_group"] not in ctx.get("blocked_quota_groups", []):
            ctx["active_candidate_idx"] = positions[candidate["id"]]
            return ctx["active_candidate_idx"], candidate
    return None, None


def _load_lexicon_guidance(
    repo_root: Path | None,
    explicit_lexicon: str | None = None,
) -> str | None:
    try:
        lex_path = resolve_lexicon_file(repo_root, explicit_lexicon)
    except GateInputError:
        return None
    if lex_path is None:
        return None
    try:
        lines = [
            ln.rstrip()
            for ln in lex_path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
    except OSError:
        return None
    text = "\n".join(lines).strip()
    if not text:
        return None
    if len(text) > 2400:
        text = text[:2400].rstrip() + "\n... (truncated)"
    return text


def _build_authoring_prompt(
    config: MathRunnerConfig,
    *,
    target_file: str,
    scope: dict[str, Any],
    user_prompt: str,
    human_note: str | None = None,
    lexicon_guidance: str | None = None,
) -> str:
    skills = _skill_paths(config)
    schema_hint = (
        '{"status":"completed"|"needs_input"|"blocked","changed_files":["..."],'
        '"summary":"...","remaining_issues":["..."],"question":string|null}'
    )
    scope_desc = f"mode={scope['mode']}, subsections={scope['subsection_ids']}"
    if scope.get("lines"):
        scope_desc += f", lines={scope['lines'][0]}:{scope['lines'][1]}"

    lines = [
        "Role: Mathematical Typst Author.",
        f"Target File (ONLY allowed write path): {target_file}",
        f"Target Scope: {scope_desc}",
        f"Style & Exposition References (read if needed): {skills['math_writing_and_logic']} , {skills['my_typst_style']}",
        "",
        "Authoring Task:",
        user_prompt.strip(),
        "",
        reader_policy.prompt(),
        "",
        "Hard Constraints:",
        f"1. Modify ONLY {target_file}. Creating, modifying, or deleting any other file in the repository triggers an automatic SHA-256 rollback and BLOCKS the run.",
        "2. Follow project Typst invariants: parenthesized math scripts `$X^(i)$`, blank line before `#paragraph_tab`, blank line after `#proof[...]`, concise citation-free theorem `title:`, no bullet/numbered lists or `Given:`/`Gap:`/`Check 1:` labels inside `#proof[...]`, and text-only `#highlight[...]`.",
        "3. State mathematical purpose before non-obvious equations/operator transfers, weave state-gap + transfer roadmap into `#paragraph_tab` sub-proof openings, and explicitly contrast opposite roles when reusing the same identity/operator twice.",
        "4. Never substitute hollow convention assertions ('the natural next step is...', 'it is standard to ask...') for concrete motivation; state intermediate bridge premises before introducing a new category in motivating questions, explain why simpler spaces/operators break down when stating nontrivial `#definition` blocks, and obey the project lexicon/register strictly.",
        f"5. Return your final response strictly as a single JSON object matching: {schema_hint}",
    ]
    if lexicon_guidance:
        lines.extend(["", "Project Lexicon & Register Rules (MUST obey in all prose):", lexicon_guidance])
    if human_note:
        lines.extend(["", f"Operator Clarification / Note: {human_note}"])
    return "\n".join(lines)


def _build_scoped_fix_prompt(
    config: MathRunnerConfig,
    *,
    target_file: Path,
    repair_targets: list[dict[str, Any]],
    human_note: str | None = None,
) -> str:
    skills = _skill_paths(config)
    text = target_file.read_text(encoding="utf-8")
    schema_hint = (
        '{"status":"completed"|"needs_input"|"blocked","changed_files":["..."],'
        '"summary":"...","remaining_issues":["..."],"question":string|null}'
    )

    # Merge overlapping/nearby target windows so context remains minimal and non-repetitive
    merged_windows: list[tuple[int, int, str | None]] = []
    for rt in sorted(repair_targets, key=lambda x: (int(x["line_start"]), int(x["line_end"]))):
        ls = int(rt["line_start"])
        le = int(rt["line_end"])
        sid = rt.get("subsection_id")
        if merged_windows and ls <= merged_windows[-1][1] + 10 and sid == merged_windows[-1][2]:
            prev_ls, prev_le, prev_sid = merged_windows[-1]
            merged_windows[-1] = (prev_ls, max(prev_le, le), prev_sid)
        else:
            merged_windows.append((ls, le, sid))

    context_blocks: list[str] = []
    for ls, le, sid in merged_windows[:8]:
        ctx_snip = extract_enclosing_context_snippet(text, ls, le, subsection_id=sid)
        header_parts = [f"Subsection: {ctx_snip['subsection_id']}"]
        if ctx_snip.get("subsection_title"):
            header_parts.append(f"({ctx_snip['subsection_title']})")
        if ctx_snip.get("enclosing_block_type"):
            btitle = f" {ctx_snip['enclosing_block_title']!r}" if ctx_snip.get("enclosing_block_title") else ""
            header_parts.append(f"| Enclosing #{ctx_snip['enclosing_block_type']}{btitle}")
        context_blocks.append(" ".join(header_parts))
        if ctx_snip.get("enclosing_statement_excerpt"):
            context_blocks.append("Enclosing Theorem/Definition Statement:")
            context_blocks.append(ctx_snip["enclosing_statement_excerpt"])
        w_ls, w_le = ctx_snip["window_range"]
        context_blocks.append(f"Target Source Window (L{w_ls}-L{w_le}):")
        context_blocks.append(ctx_snip["window_excerpt"])
        context_blocks.append("")

    defect_lines: list[str] = []
    for idx, rt in enumerate(repair_targets, start=1):
        tids = ", ".join(rt.get("template_ids") or [])
        defect_lines.append(
            f"{idx}. [{rt.get('severity', 'major').upper()}] {rt.get('subsection_id')} {rt.get('block_id')} "
            f"L{rt['line_start']}-L{rt['line_end']} ({rt.get('engine')}): {tids}"
        )
        for rx in rt.get("prescriptions") or []:
            defect_lines.append(f"   Prescription: {rx}")

    lines = [
        "Role: Context-Isolated Mathematical Typst Scoped Fixer.",
        f"Target File (ONLY allowed write path): {target_file}",
        f"Reference Guides: {skills['math_writing_and_logic']} , {skills['my_typst_style']}",
        "",
        "Failing Repair Targets (fix ONLY these defects):",
        *defect_lines,
        "",
        "Scoped Enclosing Context & Numbered Source Excerpt:",
        *context_blocks,
        reader_policy.repair_prompt(text,config,[(a,b) for a,b,_ in merged_windows[:8]]),
        "Hard Constraints:",
        f"1. Modify ONLY {target_file}, making surgical edits restricted to the failing repair target window(s). Touching, creating, or deleting ANY other file in the repository triggers an automatic SHA-256 rollback and BLOCKS the run.",
        "2. Preserve all deterministic Typst rules: parenthesized scripts `$X^(i)$`, blank line before `#paragraph_tab`, blank line after `#proof[...]`, NO bullet/numbered lists (`-`, `+`, `1.`) and NO mechanical labels (`Given:`, `Gap:`, `Check 1:`) inside `#proof[...]`, citation-free block `title:`, and text-only `#highlight[...]`.",
        "3. Do NOT compress surrounding subsections or remove mathematical hypotheses/steps to silence a check.",
        f"4. Return your final response strictly as a single JSON object matching: {schema_hint}",
    ]
    if human_note:
        lines.extend(["", f"Operator Clarification / Note: {human_note}"])
    return "\n".join(lines)


def _excluded_workspace_paths(config: MathRunnerConfig, ctx: dict[str, Any]) -> list[Path]:
    excluded = [config.state_dir]
    for key in ("output_pdf", "output_dark_pdf"):
        val = ctx.get(key)
        if val:
            p = Path(val)
            excluded.append(p)
            excluded.append(p.with_name(f"{p.stem}_dark{p.suffix or '.pdf'}"))
    return excluded


def _remap_line_range_after_edit(
    old_text: str,
    new_text: str,
    line_range: tuple[int, int],
) -> tuple[int, int]:
    """Map 1-indexed `line_range` across `old_text -> new_text` so expanded proofs stay inside `--lines`."""
    return reducer.remap_line_range_after_edit(old_text, new_text, line_range)


def _changed_new_line_spans(old_text: str, new_text: str) -> list[tuple[int, int]]:
    """Return 1-indexed line intervals in `new_text` touched by `old_text -> new_text`."""
    return reducer.changed_new_line_spans(old_text, new_text)


def _gate_semantic_skipped(gate_report: dict[str, Any]) -> bool:
    if gate_report.get("failed_stage") in ("typst-lint", "math-lexicon"):
        return True
    for sr in gate_report.get("subsection_results") or []:
        stages = sr.get("stages") or {}
        if (
            (stages.get("section_check") or {}).get("status") == "skipped_fail_fast"
            or (stages.get("reader_check") or {}).get("status") == "skipped_fail_fast"
        ):
            return True
    return False


def _subsection_retry_counters(ctx: dict[str, Any], sid: str) -> tuple[int, int, bool]:
    s1_used = int((ctx.get("stage1_subsection_retries") or {}).get(sid, 0))
    sem_used = int((ctx.get("subsection_retries") or {}).get(sid, 0))
    sem_ran = bool((ctx.get("semantic_ran_subsections") or {}).get(sid))
    return s1_used, sem_used, sem_ran


def _apply_subsection_gate_decision(
    ctx: dict[str, Any],
    *,
    sid: str,
    decision: reducer.TransitionDecision,
) -> None:
    if decision.mark_semantic_ran:
        sem_ran_map = dict(ctx.get("semantic_ran_subsections") or {})
        sem_ran_map[sid] = True
        ctx["semantic_ran_subsections"] = sem_ran_map
    if decision.increment_stage1_retry:
        s1_retries = dict(ctx.get("stage1_subsection_retries") or {})
        s1_retries[sid] = int(s1_retries.get(sid, 0)) + 1
        ctx["stage1_subsection_retries"] = s1_retries
    if decision.increment_semantic_retry:
        sub_retries = dict(ctx.get("subsection_retries") or {})
        sub_retries[sid] = int(sub_retries.get(sid, 0)) + 1
        ctx["subsection_retries"] = sub_retries
    if decision.reset_recheck_window:
        ctx["pending_recheck_lines"] = None
    if decision.repair_tier is not None:
        ctx["active_repair_tier"] = decision.repair_tier
        ctx["preflight_feedback"] = None
        ctx["preflight_retry_count"] = 0


def _enrich_subsection_result_for_reducer(
    sub_result: dict[str, Any] | None,
    reports_dir: Path,
    sid: str,
) -> dict[str, Any] | None:
    if sub_result is None:
        return None
    raw_report_path = reports_dir / f"section-check-{sid}.json"
    if not raw_report_path.is_file():
        return sub_result
    try:
        raw_sec = json.loads(raw_report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return sub_result
    if not isinstance(raw_sec, dict):
        return sub_result
    enriched = dict(sub_result)
    enriched["raw"] = raw_sec
    return enriched


def start_run(
    conn,
    config: MathRunnerConfig,
    *,
    run_id: str,
    target_file: str,
    lines_arg: str | None = None,
    subsection_id: str | None = None,
    section_flag: bool = False,
    document_flag: bool = False,
    prompt_text: str | None = None,
    prompt_file: str | None = None,
    personalized: Path | None = None,
    expect_personalized_sha256: str | None = None,
    repo_root: str | None = None,
    replace_in_repo: str | None = None,
    cli: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    profile_id: str | None = None,
    catalog_path: str | None = None,
    readiness_path: str | None = None,
    selector_state_path: str | None = None,
    decision_file: str | None = None,
    live_selector: bool = False,
    max_retries: int = 2,
    output_pdf: str | None = None,
    output_dark_pdf: str | None = None,
    glossary: str | None = None,
    lexicon: str | None = None,
    all_proof_paragraphs: bool = False,
    compile_mode: str | None = None,
    check_compile: bool = False,
    dry_run: bool = False,
    authorized: bool = False,
    now_fn=time.time,
) -> dict[str, Any]:
    if live_selector and decision_file:
        raise RunnerError("--live-selector and --decision-file are mutually exclusive")
    if prompt_text and prompt_file:
        raise RunnerError("Specify at most one of --prompt and --prompt-file")
    if max_retries < 0:
        raise RunnerError("--max-retries must be >= 0")
    if compile_mode is not None and compile_mode not in ("auto", "section", "book"):
        raise RunnerError(f"Invalid --compile-mode {compile_mode!r}: expected 'auto', 'section', or 'book'")

    authoring_prompt: str | None = None
    if prompt_file is not None:
        pf = Path(prompt_file).resolve()
        if not pf.is_file():
            raise RunnerError(f"--prompt-file not found: {prompt_file}")
        authoring_prompt = pf.read_text(encoding="utf-8")
    elif prompt_text is not None:
        authoring_prompt = prompt_text

    if (personalized is None) != (expect_personalized_sha256 is None):
        raise RunnerError("Supply --personalized and --expect-personalized-sha256 together")
    reviewed = None
    if personalized is not None:
        if live_selector or any(v is not None for v in (
            authoring_prompt, cli, model, effort, profile_id, catalog_path, readiness_path, selector_state_path,
            decision_file, replace_in_repo, output_pdf, output_dark_pdf,
        )):
            raise RunnerError("A reviewed change owns its authoring step, target, and private PDF paths")
        from .personalize.transaction import bind
        reviewed = bind(config, run_id, personalized, expect_personalized_sha256, target_file, repo_root,
                        lines_arg, subsection_id, section_flag)
        section_flag = reviewed["binding"]["scope_args"]["section_flag"]
        document_flag = check_compile = True
        authoring_prompt = "Apply the locally reviewed, pinned version only."
    raw_target = Path(target_file)
    resolved_target = raw_target.resolve() if raw_target.exists() else (raw_target.parent.resolve() / raw_target.name)
    if resolved_target.suffix != ".typ":
        raise RunnerError(f"Expected a .typ target file: {target_file}")
    if not resolved_target.is_file() and authoring_prompt is None:
        raise RunnerError(f"Target Typst file not found: {target_file}")

    try:
        resolved_repo = infer_repo_root(resolved_target, repo_root)
        scope = resolve_scope(
            resolved_target,
            lines_arg=lines_arg,
            subsection_id=subsection_id,
            section_flag=section_flag,
            document_flag=document_flag,
            allow_missing_for_authoring=bool(authoring_prompt),
        )
    except ValueError as exc:
        raise RunnerError(str(exc)) from exc

    base_sha = sha256_file(resolved_target) if resolved_target.is_file() else "UNCREATED"
    rdir = _run_dir(config, run_id)

    # Default output PDFs inside reports_dir when --section or --document is active
    eff_output_pdf = str(Path(output_pdf).resolve()) if output_pdf else None
    eff_output_dark = str(Path(output_dark_pdf).resolve()) if output_dark_pdf else None
    if scope.document_stage and eff_output_pdf is None:
        stem = _safe_stem(str(resolved_target))
        eff_output_pdf = str((rdir / "reports" / f"{stem}_excerpt.pdf").resolve())

    selector._validate_catalog_path(catalog_path or config.default_catalog)
    resolved_cat = str(Path(catalog_path).resolve()) if catalog_path else str(config.default_catalog)
    resolved_readiness = (
        str(Path(readiness_path).absolute())
        if readiness_path
        else (str(config.default_readiness) if config.default_readiness.exists() or config.default_readiness.is_symlink() else None)
    )
    resolved_sel_state = (
        str(Path(selector_state_path).resolve())
        if selector_state_path
        else None
    )

    context: dict[str, Any] = {
        "schema_version": 1,
        "scope_args": {
            "lines_arg": lines_arg,
            "subsection_id": subsection_id,
            "section_flag": bool(section_flag),
            "document_flag": bool(document_flag),
        },
        "scope": scope.to_dict(),
        "authoring_prompt": authoring_prompt,
        "replace_in_repo": replace_in_repo,
        "glossary": glossary,
        "lexicon": lexicon,
        "all_proof_paragraphs": bool(all_proof_paragraphs),
        "compile_mode": compile_mode,
        "check_compile": check_compile,
        "output_pdf": eff_output_pdf,
        "output_dark_pdf": eff_output_dark,
        "dry_run": bool(dry_run),
        "routing_request": {
            "cli": cli,
            "model": model,
            "effort": effort,
            "profile_id": profile_id,
            "catalog_path": resolved_cat,
            "readiness_path": resolved_readiness,
            "selector_state_path": resolved_sel_state,
            "target_file": str(resolved_target),
            "decision_file": str(Path(decision_file).resolve()) if decision_file else None,
            "live_selector": bool(live_selector),
        },
        "routing_mode": None,
        "candidates": [],
        "active_candidate_idx": 0,
        "blocked_quota_groups": [],
        "disabled_profiles": [],
        "quota_resets": [],
        "runtime_cooldowns": {},
        "resume_sessions": {},
        "human_note": None,
        "pending_approval_step": None,
        "paused_from_state": None,
        "question": None,
        "completed_subsections": [],
        "subsection_retries": {},
        "stage1_subsection_retries": {},
        "stage1_batch_retries": 0,
        "semantic_ran_subsections": {},
        "doc_retries": 0,
        "stage1_doc_retries": 0,
        "doc_semantic_ran": False,
        "effective_lines_arg": lines_arg,
        "last_failed_stage": None,
        "last_gate_semantic_skipped": False,
        "subsection_results_map": {},
        "subsection_results": [],
        "document_result": None,
        "output_pdfs": {"light": None, "dark": None},
        "active_repair_subsection": None,
        "active_repair_tier": None,
        "active_repair_targets": [],
        "preflight_feedback": None,
        "preflight_retry_count": 0,
        "last_aci_outcome": None,
        "pending_recheck_lines": None,
        "remaining_defects": [],
        "repair_targets": [],
        "boundary_violation": None,
        "last_worker_result": None,
    }

    if reviewed is not None:
        context["personalization"] = reviewed

    store.create_run(
        conn,
        run_id=run_id,
        target_file=str(resolved_target),
        repo_root=str(resolved_repo),
        scope_mode=scope.mode,
        base_sha256=base_sha,
        context=context,
        authorized=authorized,
        max_retries=max_retries,
        now=int(now_fn()),
    )
    return drive(conn, config, run_id, now_fn=now_fn)


def _handle_init(conn, config: MathRunnerConfig, run: dict[str, Any], now_fn) -> dict[str, Any]:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    attempt = store.next_attempt_number(conn, run_id, "init")
    target_path = Path(run["target_file"])

    try:
        sc_args = ctx["scope_args"]
        scope = resolve_scope(
            target_path,
            lines_arg=sc_args.get("lines_arg"),
            subsection_id=sc_args.get("subsection_id"),
            section_flag=bool(sc_args.get("section_flag")),
            document_flag=bool(sc_args.get("document_flag")),
            allow_missing_for_authoring=bool(ctx.get("authoring_prompt")),
        )
    except ValueError as exc:
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason=f"scope_validation_failed:{exc}",
            context=ctx,
            attempt_record=store.AttemptRecord(
                step_name="init",
                attempt=attempt,
                executor="math-runner",
                status="blocked",
                exit_code=2,
                started_at=now,
                finished_at=now,
                result_json={"error": str(exc)},
            ),
            now=now,
        )

    ctx["scope"] = scope.to_dict()
    cur_sha = sha256_file(target_path) if target_path.is_file() else "UNCREATED"
    return store.commit_step(
        conn,
        run_id,
        next_state="SCOPE_VALIDATED",
        reason="scope_validated",
        context=ctx,
        current_sha256=cur_sha,
        attempt_record=store.AttemptRecord(
            step_name="init",
            attempt=attempt,
            executor="math-runner",
            status="ok",
            exit_code=0,
            started_at=now,
            finished_at=now,
            result_json={"scope": ctx["scope"], "target_sha256": cur_sha},
            evidence_sha256=cur_sha if cur_sha != "UNCREATED" else None,
        ),
        now=now,
    )


def _handle_scope_validated(conn, config: MathRunnerConfig, run: dict[str, Any], now_fn) -> dict[str, Any]:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    rdir = _run_dir(config, run_id)
    attempt = store.next_attempt_number(conn, run_id, "model_select")
    rreq = ctx["routing_request"]
    _restore_legacy_cooldowns(ctx)

    routing = selector.resolve_routing_candidates(
        config,
        run_dir=rdir,
        target_file=run["target_file"],
        scope=ctx["scope"],
        has_authoring_prompt=bool(ctx.get("authoring_prompt")),
        cli=rreq.get("cli"),
        model=rreq.get("model"),
        effort=rreq.get("effort"),
        profile_id=rreq.get("profile_id"),
        catalog_path=rreq.get("catalog_path"),
        readiness_path=rreq.get("readiness_path"),
        selector_state_path=rreq.get("selector_state_path"),
        decision_file=rreq.get("decision_file"),
        live_selector=bool(rreq.get("live_selector")),
        blocked_quota_groups=sorted(set(ctx.get("blocked_quota_groups", [])) - set(ctx.get("runtime_cooldowns", {}))),
        runtime_cooldowns=ctx.get("runtime_cooldowns"),
        now=now,
    )

    ctx.pop("resolved_catalog_sha", None)
    if routing.get("status") == "assigned" and (
        _simulation(routing.get("selector_raw") or {}) or
        (rreq.get("decision_file") and routing.get("routing_mode") != "cli")
    ):
        routing = {"status": "error", "error": "simulation_assignment_not_executable"}
    r_status = routing.get("status")
    if r_status == "assigned":
        ctx["selection_simulated"] = False
        _retain_matching_sessions(
            ctx,
            list(ctx.get("candidates") or []) + list(ctx.get("deferred_candidates") or []),
            list(routing["candidates"]) + list(routing.get("deferred_candidates") or []),
        )
        ctx.pop("prior_default_ids", None)
        ctx.pop("prior_default_routes", None)
        ctx["routing_mode"] = routing["routing_mode"]
        ctx["dispatch_assignment"] = routing.get("dispatch_assignment")
        ctx["candidates"] = routing["candidates"]
        deferred = routing.get("deferred_candidates") or routing.get("deferred_fallbacks") or []
        ctx["candidate_order"] = routing.get("candidate_order") or [
            c["id"] for c in [*routing["candidates"], *deferred]]
        ctx["deferred_fallbacks"] = deferred
        ctx["deferred_fallback_resets"] = routing.get("deferred_fallback_resets") or {}
        approved = {}
        for cand in [*routing["candidates"], *deferred]:
            if isinstance(cand, dict) and isinstance(cand.get("id"), str):
                approved[cand["id"]] = cand
        ctx["approved_candidates"] = approved
        ctx["runtime_cooldowns"] = {
            g: deadline for g, deadline in (ctx.get("runtime_cooldowns") or {}).items()
            if type(deadline) is int and deadline > now
        }
        ctx["active_candidate_idx"] = 0
        # Active runtime 429s stay separate from transient readiness snapshots.
        ctx["deferred_candidates"] = deferred
        if routing["routing_mode"] == "selector_fallback":
            ctx["dispatch_assignment"] = {"standalone_minimum_tier": 0, "assessment": {}}
        qr = list(ctx.get("quota_resets") or [])
        for ts in routing.get("quota_resets") or []:
            if ts not in qr:
                qr.append(ts)
        ctx["quota_resets"] = qr

        primary = routing["candidates"][0]
        return store.commit_step(
            conn,
            run_id,
            next_state="MODEL_SELECTED",
            reason=f"routing_{routing['routing_mode']}",
            context=ctx,
            selector_task_id=routing.get("selector_task_id"),
            resolved_catalog_sha=routing.get("resolved_catalog_sha"),
            attempt_record=store.AttemptRecord(
                step_name="model_select",
                attempt=attempt,
                executor=routing["routing_mode"],
                profile_id=primary["id"],
                model=primary["model"],
                quota_group=primary["quota_group"],
                status="ok",
                exit_code=0,
                started_at=now,
                finished_at=now,
                result_json={
                    "routing_mode": routing["routing_mode"],
                    "candidate_count": len(routing["candidates"]),
                    "primary": primary,
                    **{k: v for k, v in (routing.get("selector_raw") or {}).items()
                       if k in ("policy_version", "simulation")},
                },
            ),
            now=now,
        )

    if r_status == "paused_approval":
        ctx["pending_approval_step"] = "SCOPE_VALIDATED"
        if routing.get("question"):
            ctx["question"] = routing.get("question")
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason=f"selector_{routing['pause_reason']}",
            context=ctx,
            selector_task_id=routing.get("selector_task_id"),
            resolved_catalog_sha=routing.get("resolved_catalog_sha"),
            pause_reason=routing["pause_reason"],
            attempt_record=store.AttemptRecord(
                step_name="model_select",
                attempt=attempt,
                executor="model-selector",
                status="paused",
                exit_code=0,
                started_at=now,
                finished_at=now,
                result_json=routing.get("selector_raw"),
            ),
            now=now,
        )

    if r_status == "paused_quota":
        ctx["paused_from_state"] = "SCOPE_VALIDATED"
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_QUOTA",
            reason="selector_all_candidates_cooling_down",
            context=ctx,
            selector_task_id=routing.get("selector_task_id"),
            resolved_catalog_sha=routing.get("resolved_catalog_sha"),
            pause_reason="quota_exhausted",
            resume_after=routing.get("resume_after"),
            attempt_record=store.AttemptRecord(
                step_name="model_select",
                attempt=attempt,
                executor="model-selector",
                status="quota_429",
                exit_code=10,
                started_at=now,
                finished_at=now,
                result_json=routing.get("selector_raw"),
            ),
            now=now,
        )

    return store.commit_step(
        conn,
        run_id,
        next_state="BLOCKED",
        reason=routing.get("error") or "routing_failed",
        context=ctx,
        attempt_record=store.AttemptRecord(
            step_name="model_select",
            attempt=attempt,
            executor="model-selector",
            status="blocked",
            exit_code=routing.get("exit_code", 1),
            started_at=now,
            finished_at=now,
            result_json=routing,
        ),
        now=now,
    )


def _handle_model_selected(conn, config: MathRunnerConfig, run: dict[str, Any], now_fn) -> dict[str, Any]:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])

    if ctx.get("dry_run"):
        ctx["pending_approval_step"] = "MODEL_SELECTED"
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason="dry_run_ready",
            context=ctx,
            pause_reason="dry_run_ready",
            now=now,
        )

    if not run["authorized"]:
        ctx["pending_approval_step"] = "MODEL_SELECTED"
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason="execution_not_authorized",
            context=ctx,
            pause_reason="awaiting_authorization",
            now=now,
        )

    lease_keys = store.build_target_lease_keys(run["target_file"])
    ok, conflicts = store.acquire_leases(
        conn,
        run_id=run_id,
        owner_step="EXECUTION",
        resource_keys=lease_keys,
        now=now,
        ttl_sec=config.default_lease_ttl_sec,
    )
    if not ok:
        ctx["pending_approval_step"] = "MODEL_SELECTED"
        ctx["lease_conflicts"] = conflicts
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason="resource_lease_conflict",
            context=ctx,
            pause_reason="resource_conflict",
            now=now,
        )

    # A change of worker during a quota pause must not replay a completed
    # authoring step. Consume this only after selection and lease acquisition.
    next_state = ctx.pop("resume_after_selection", None)
    if next_state not in ("GATING", "ARCHITECT_REWRITE", "SCOPED_FIX_LOOP"):
        next_state = "AUTHORING" if ctx.get("authoring_prompt") else "GATING"
    if not ctx.get("personalization"):
        ctx["execution_lease_step"] = "EXECUTION"
    return store.commit_step(
        conn,
        run_id,
        next_state=next_state,
        reason=f"authorized_start_{next_state.lower()}",
        context=ctx,
        now=now,
    )


def _record_candidate_failure(config, rdir, ctx, run, cand, res, finished_at):
    """Record quota/auth readiness for a failed candidate and probe fallback.

    Returns True when another dispatch candidate is available. Shared by
    the authoring and ACI-repair paths so cooldown/auth bookkeeping and
    fallback selection cannot drift between them.
    """
    readiness_path = (ctx.get("routing_request") or {}).get("readiness_path")
    if res.status == "quota_429":
        cooldown = (
            res.retry_after_sec
            if (res.retry_after_sec and res.retry_after_sec > 0)
            else config.default_quota_cooldown_sec
        )
        reset_ts = finished_at + cooldown
        if readiness_path:
            record_readiness_event(ctx, selector.update_readiness, config,
                readiness_path=readiness_path,
                event="quota_429",
                quota_group=cand["quota_group"],
                blocked_until=reset_ts,
                source_run_id=run["run_id"],
                now=finished_at,
            )
        _record_math_cooldown(ctx, cand["quota_group"], reset_ts)
    elif res.status == "auth_error":
        result = None
        if readiness_path:
            result = record_readiness_event(ctx, selector.update_readiness, config,
                readiness_path=readiness_path,
                event="auth_error",
                profile_id=cand["id"],
                now=finished_at,
            )
        note_auth_failure(ctx, readiness_path, cand["id"], finished_at, result=result)
        disabled = list(ctx.get("disabled_profiles") or [])
        if cand["id"] not in disabled:
            disabled.append(cand["id"])
        ctx["disabled_profiles"] = disabled
    else:
        return False
    ctx["active_candidate_idx"] = 0
    next_idx, _ = _pick_dispatch_candidate(config, rdir, ctx, finished_at, target_file=run["target_file"])
    return next_idx is not None


def _execution_lease(conn, config, run, now_fn):
    return store.TargetLease(conn, config, run, now_fn,
                             owner_step=run["context"].get("execution_lease_step", "EXECUTION"))


def _execute_cli_with_boundary(
    conn,
    config: MathRunnerConfig,
    run: dict[str, Any],
    *,
    state_name: str,
    step_name: str,
    prompt: str,
    allow_session_resume: bool,
    now_fn,
) -> tuple[str, dict[str, Any] | None]:
    """Shared CLI execution + SHA-256 repo write-boundary + quota/auth fallback handler."""
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    rdir = _run_dir(config, run_id)
    target_path = Path(run["target_file"])
    repo_path = Path(run["repo_root"])

    ctx["target_file"] = run["target_file"]
    if not _refresh_dispatch_state(ctx, config, run_id, now):
        committed = store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="dispatch_readiness_unavailable",
            context=ctx,
            now=now,
        )
        return "committed", committed
    idx, cand = _pick_dispatch_candidate(config, rdir, ctx, now, target_file=run["target_file"])
    if cand is None:
        resets = [r for r in (ctx.get("quota_resets") or []) if isinstance(r, int) and r > now]
        if resets:
            ctx["paused_from_state"] = state_name
            committed = store.commit_step(
                conn,
                run_id,
                next_state="PAUSED_QUOTA",
                reason="all_candidates_quota_exhausted",
                context=ctx,
                pause_reason="quota_exhausted",
                resume_after=min(resets),
                now=now,
            )
            return "committed", committed
        committed = store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="no_unblocked_candidates_remaining",
            context=ctx,
            now=now,
        )
        return "committed", committed

    ctx.pop("question_worker", None)
    ctx["last_dispatched_candidate"] = dict(cand)
    attempt = store.next_attempt_number(conn, run_id, step_name)
    resume_sid = _reusable_resume_session(ctx, cand) if allow_session_resume else None

    with closing(capture_workspace_snapshot(
        repo_path,
        target_path,
        excluded_paths=_excluded_workspace_paths(config, ctx),
    )) as snapshot:
        lease = _execution_lease(conn, config, run, now_fn)
        lease.renew(conn)
        started_at = now
        res = run_cli(
            CliRequest(
                run_id=run_id,
                step_name=step_name,
                repo_root=run["repo_root"],
                executor=cand["executor"],
                model=cand["model"],
                effort=cand.get("effort"),
                prompt=prompt,
                resume_session_id=resume_sid,
                output_schema_path=str(config.worker_schema_path),
                timeout_sec=config.default_cli_timeout_sec,
                read_only=False,
                log_dir=str(rdir / "logs"),
                attempt=attempt,
            ),
            config,
            now_fn=now_fn,
        )
        finished_at = int(now_fn())

        # A late owner must never roll back its successor's work.
        with lease.fenced():
            boundary = verify_and_rollback_if_violated(snapshot)

    if res.session_id and allow_session_resume:
        sessions = dict(ctx.get("resume_sessions") or {})
        sessions[cand["id"]] = res.session_id
        ctx["resume_sessions"] = sessions
        bound_routes = dict(ctx.get("resume_session_routes") or {})
        bound_routes[cand["id"]] = _candidate_route(cand)
        ctx["resume_session_routes"] = bound_routes

    if not boundary.ok:
        ctx["boundary_violation"] = boundary.to_dict()
        attempt_rec = store.AttemptRecord(
            step_name=step_name,
            attempt=attempt,
            executor=cand["executor"],
            profile_id=cand["id"],
            model=cand["model"],
            quota_group=cand["quota_group"],
            cli_session_id=res.session_id,
            request_metadata=getattr(res, "request_metadata", ()),
            exit_code=res.exit_code,
            status="write_boundary_violation",
            stdout_log_path=res.stdout_log_path,
            stderr_log_path=res.stderr_log_path,
            result_json={"boundary_violation": boundary.to_dict(), "cli_status": res.status},
            evidence_sha256=boundary.target_sha256_after,
            started_at=started_at,
            finished_at=finished_at,
        )
        committed = store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="write_boundary_violation",
            context=ctx,
            current_sha256=boundary.target_sha256_after or run["current_sha256"],
            attempt_record=attempt_rec,
            now=finished_at,
        )
        return "committed", committed

    attempt_rec = store.AttemptRecord(
        step_name=step_name,
        attempt=attempt,
        executor=cand["executor"],
        profile_id=cand["id"],
        model=cand["model"],
        quota_group=cand["quota_group"],
        cli_session_id=res.session_id,
        request_metadata=getattr(res, "request_metadata", ()),
        exit_code=res.exit_code,
        status=res.status,
        stdout_log_path=res.stdout_log_path,
        stderr_log_path=res.stderr_log_path,
        result_json=res.structured_output or ({"error": res.error_detail} if res.error_detail else None),
        evidence_sha256=boundary.target_sha256_after,
        started_at=started_at,
        finished_at=finished_at,
    )

    if res.status == "quota_429":
        if _record_candidate_failure(config, rdir, ctx, run, cand, res, finished_at):
            committed = store.commit_step(
                conn,
                run_id,
                next_state=state_name,
                reason=f"quota_429_fallback_from_{cand['id']}",
                context=ctx,
                attempt_record=attempt_rec,
                now=finished_at,
            )
            return "committed", committed

        resume_after = min(ctx["quota_resets"], default=None)
        if resume_after is not None:
            ctx["paused_from_state"] = state_name
        committed = store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_QUOTA" if resume_after is not None else "BLOCKED",
            reason="quota_429_all_candidates_exhausted" if resume_after is not None else "no_eligible_candidate",
            context=ctx,
            pause_reason="quota_exhausted" if resume_after is not None else None,
            resume_after=resume_after,
            attempt_record=attempt_rec,
            now=finished_at,
        )
        return "committed", committed

    if res.status == "auth_error":
        if _record_candidate_failure(config, rdir, ctx, run, cand, res, finished_at):
            committed = store.commit_step(
                conn,
                run_id,
                next_state=state_name,
                reason=f"auth_error_fallback_from_{cand['id']}",
                context=ctx,
                attempt_record=attempt_rec,
                now=finished_at,
            )
            return "committed", committed

        resume_after = min(ctx["quota_resets"], default=None)
        if resume_after is not None:
            ctx["paused_from_state"] = state_name
        committed = store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_QUOTA" if resume_after is not None else "BLOCKED",
            reason="quota_exhausted_after_auth_error" if resume_after is not None else "all_candidates_auth_error",
            pause_reason="quota_exhausted" if resume_after is not None else None,
            resume_after=resume_after,
            context=ctx,
            attempt_record=attempt_rec,
            now=finished_at,
        )
        return "committed", committed

    if res.status == "needs_input":
        ctx["pending_approval_step"] = state_name
        ctx["question_worker"] = cand["id"]
        ctx["question"] = (res.structured_output or {}).get("question")
        committed = store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason="worker_needs_input",
            context=ctx,
            current_sha256=boundary.target_sha256_after or run["current_sha256"],
            pause_reason="needs_input",
            attempt_record=attempt_rec,
            now=finished_at,
        )
        return "committed", committed

    if res.status != "ok":
        committed = store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason=res.error_detail or res.status,
            context=ctx,
            attempt_record=attempt_rec,
            now=finished_at,
        )
        return "committed", committed

    return "ok", {
        "ctx": ctx,
        "attempt_record": attempt_rec,
        "boundary": boundary,
        "structured_output": res.structured_output,
        "finished_at": finished_at,
    }


def _handle_authoring(conn, config: MathRunnerConfig, run: dict[str, Any], now_fn) -> dict[str, Any]:
    ctx = dict(run["context"])
    lex_guidance = _load_lexicon_guidance(Path(run["repo_root"]), ctx.get("lexicon"))
    prompt = _build_authoring_prompt(
        config,
        target_file=run["target_file"],
        scope=ctx["scope"],
        user_prompt=ctx.get("authoring_prompt") or "",
        human_note=ctx.get("human_note"),
        lexicon_guidance=lex_guidance,
    )
    root = Path(run["repo_root"])
    if (root / "rules/math-wiki.json").is_file():
        command = shlex.join([str(config.math_agent_linter_bin), "wiki-context", "--repo-root", str(root)])
        prompt += (f"\nBefore drafting, read the project's source-checked theorem cards with {command}. "
                   "Check each invoked implication and its hypotheses against this draft's local assumptions.")
    outcome_kind, payload = _execute_cli_with_boundary(
        conn,
        config,
        run,
        state_name="AUTHORING",
        step_name="authoring",
        prompt=prompt,
        allow_session_resume=True,
        now_fn=now_fn,
    )
    if outcome_kind == "committed":
        assert payload is not None
        return payload

    assert payload is not None
    new_ctx = payload["ctx"]
    target_path = Path(run["target_file"])
    if not target_path.is_file():
        return store.commit_step(
            conn,
            run["run_id"],
            next_state="BLOCKED",
            reason="authoring_did_not_produce_target_file",
            context=new_ctx,
            attempt_record=payload["attempt_record"],
            now=payload["finished_at"],
        )

    # Re-resolve scope so newly drafted `===` subsections are registered
    sc_args = new_ctx["scope_args"]
    new_ctx["effective_lines_arg"] = sc_args.get("lines_arg")
    resolved_scope = resolve_scope(
        target_path,
        lines_arg=sc_args.get("lines_arg"),
        subsection_id=sc_args.get("subsection_id"),
        section_flag=bool(sc_args.get("section_flag")),
        document_flag=bool(sc_args.get("document_flag")),
    )
    new_ctx["scope"] = resolved_scope.to_dict()
    new_ctx["human_note"] = None
    new_ctx["completed_subsections"] = []
    new_ctx["last_worker_result"] = payload["structured_output"]
    cur_sha = sha256_file(target_path)

    # Hard invariant: AUTHORING always transitions to GATING (never DONE) with verified_gate_sha256=None
    return store.commit_step(
        conn,
        run["run_id"],
        next_state="GATING",
        reason="authoring_completed_pending_gate",
        context=new_ctx,
        current_sha256=cur_sha,
        verified_gate_sha256=None,
        attempt_record=payload["attempt_record"],
        now=payload["finished_at"],
    )


def _execute_aci_repair_step(
    conn,
    config: MathRunnerConfig,
    run: dict[str, Any],
    *,
    state_name: str,
    mode: str,
    step_prefix: str,
    now_fn,
) -> dict[str, Any]:
    """Execute context-isolated two-tier repair (`ARCHITECT_REWRITE` or `SCOPED_FIX_LOOP`) via `aci.py`."""
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    rdir = _run_dir(config, run_id)
    target_path = Path(run["target_file"])
    repo_path = Path(run["repo_root"])

    ctx["target_file"] = run["target_file"]
    if not _refresh_dispatch_state(ctx, config, run_id, now):
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="dispatch_readiness_unavailable",
            context=ctx,
            now=now,
        )
    idx, cand = _pick_dispatch_candidate(config, rdir, ctx, now, target_file=run["target_file"])
    if cand is None:
        resets = [r for r in (ctx.get("quota_resets") or []) if isinstance(r, int) and r > now]
        if resets:
            ctx["paused_from_state"] = state_name
            return store.commit_step(
                conn,
                run_id,
                next_state="PAUSED_QUOTA",
                reason="all_candidates_quota_exhausted",
                context=ctx,
                pause_reason="quota_exhausted",
                resume_after=min(resets),
                now=now,
            )
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="no_unblocked_candidates_remaining",
            context=ctx,
            now=now,
        )

    step_sub = ctx.get("active_repair_subsection") or "scope"
    step_name = f"{step_prefix}:{step_sub}"
    ctx.pop("question_worker", None)
    attempt = store.next_attempt_number(conn, run_id, step_name)

    old_text = target_path.read_text(encoding="utf-8") if target_path.is_file() else ""
    old_lines = len(old_text.splitlines()) if old_text else 0
    repair_targets = ctx.get("active_repair_targets") or ctx.get("repair_targets") or []

    eff_lines_raw = ctx.get("effective_lines_arg") or (ctx.get("scope_args") or {}).get("lines_arg")
    parsed_scope_lines = parse_line_range(eff_lines_raw) if eff_lines_raw is not None else None

    allowed_spans = reducer.compute_allowed_aci_spans(
        old_text,
        repair_tier=mode,
        subsection_id=step_sub if step_sub not in ("scope", "FILE") else None,
        scope_lines=parsed_scope_lines,
        repair_targets=repair_targets,
    )

    scope_info = dict(ctx.get("scope") or {})
    if parsed_scope_lines is not None:
        scope_info["lines"] = [parsed_scope_lines[0], parsed_scope_lines[1]]
    if ctx.get("glossary"):
        scope_info["glossary"] = ctx["glossary"]
    if ctx.get("lexicon"):
        scope_info["lexicon"] = ctx["lexicon"]
    lex_guidance = _load_lexicon_guidance(repo_path, ctx.get("lexicon"))
    if lex_guidance:
        scope_info["lexicon_guidance"] = lex_guidance

    # Defense-in-depth SHA-256 repository snapshot around ACI execution
    with closing(capture_workspace_snapshot(
        repo_path,
        target_path,
        excluded_paths=_excluded_workspace_paths(config, ctx),
    )) as snapshot:
        effective_effort = resolve_effective_effort(
            state_name=state_name,
            failed_stage=ctx.get("last_failed_stage"),
            repair_targets=repair_targets,
            candidate_effort=cand.get("effort"),
            explicit_effort=(ctx.get("routing_request") or {}).get("effort"),
            executor=cand.get("executor"),
        )

        lease = _execution_lease(conn, config, run, now_fn)
        lease.renew(conn)
        started_at = now
        outcome = aci.execute_span_repair_aci(
            config,
            write_guard=lease.fenced,
            run_id=run_id,
            step_name=step_name,
            attempt=attempt,
            mode=mode,
            target_file=target_path,
            repo_root=repo_path,
            candidate=cand,
            scope_info=scope_info,
            allowed_spans=allowed_spans,
            repair_targets=repair_targets,
            preflight_feedback=ctx.get("preflight_feedback"),
            user_note=ctx.get("human_note"),
            effort_override=effective_effort,
            log_dir=rdir / "logs",
            timeout_sec=config.default_cli_timeout_sec,
            now_fn=now_fn,
        )
        finished_at = int(now_fn())

        with lease.fenced():
            boundary = verify_and_rollback_if_violated(snapshot)
    res = outcome.cli_result
    has_fallback = False
    reset_ts: int | None = None
    if boundary.ok and res.status in ("quota_429", "auth_error"):
        has_fallback = _record_candidate_failure(config, rdir, ctx, run, cand, res, finished_at)
        reset_ts = min(ctx["quota_resets"], default=None)

    structured = res.structured_output or {}
    is_legacy_noop = (
        res.status == "ok"
        and "patches" not in structured
        and "changed_files" in structured
        and not outcome.preflight_defects
        and outcome.rejection_reason in ("missing_patches_in_structured_output", "legacy_worker_made_no_edits")
    )
    eff_preflight_ok = True if is_legacy_noop else outcome.preflight_stage1_passed
    eff_legacy = outcome.used_legacy_direct_edit or is_legacy_noop
    eff_rejection = None if is_legacy_noop else outcome.rejection_reason

    new_text = target_path.read_text(encoding="utf-8") if target_path.is_file() else ""
    new_lines = len(new_text.splitlines()) if new_text else 0
    line_delta = outcome.line_delta if outcome.applied else max(0, new_lines - old_lines)
    prev_sem_skipped = bool(ctx.get("last_gate_semantic_skipped")) or (
        ctx.get("last_failed_stage") in ("typst-lint", "math-lexicon")
    )
    preflight_retries_used = int(ctx.get("preflight_retry_count") or 0)

    decision = reducer.reduce_repair_outcome(
        current_state=state_name,  # type: ignore[arg-type]
        cli_status=res.status,
        boundary_violated=not boundary.ok,
        applied=outcome.applied,
        preflight_stage1_passed=eff_preflight_ok,
        rejection_reason=eff_rejection,
        used_legacy_direct_edit=eff_legacy,
        has_fallback_candidate=has_fallback,
        profile_id=cand["id"],
        error_detail=res.error_detail,
        resume_after=reset_ts,
        preflight_retries_used=preflight_retries_used,
        max_preflight_retries=2,
        scope_mode=str((ctx.get("scope") or {}).get("mode") or "subsection"),
        step_subsection=step_sub,
        prev_semantic_skipped=prev_sem_skipped,
        repair_targets=repair_targets,
        new_total_lines=new_lines,
        line_delta=line_delta,
    )

    eff_used = getattr(outcome, "effective_effort", None) or effective_effort
    ctx["last_dispatched_candidate"] = dict(cand, effort=eff_used)
    aci_meta = dict(outcome.to_dict())
    aci_meta["effective_effort"] = eff_used
    ctx["last_aci_outcome"] = aci_meta

    if not boundary.ok:
        ctx["boundary_violation"] = boundary.to_dict()
        att_status = "write_boundary_violation"
        att_result: dict[str, Any] | None = {
            "boundary_violation": boundary.to_dict(),
            "cli_status": res.status,
            "effective_effort": eff_used,
        }
    elif res.status != "ok":
        att_status = res.status
        base_err_res = res.structured_output or ({"error": res.error_detail} if res.error_detail else None)
        att_result = ({**base_err_res, "effective_effort": eff_used} if isinstance(base_err_res, dict) else None)
    elif not eff_preflight_ok:
        att_status = "preflight_rejected"
        att_result = {"aci": aci_meta, "worker": res.structured_output, "effective_effort": eff_used}
    else:
        att_status = "ok"
        att_result = {
            **(res.structured_output or {}),
            "aci": {k: v for k, v in aci_meta.items() if k != "preflight_defects"},
            "effective_effort": eff_used,
        }

    attempt_rec = store.AttemptRecord(
        step_name=step_name,
        attempt=attempt,
        executor=cand["executor"],
        profile_id=cand["id"],
        model=cand["model"],
        quota_group=cand["quota_group"],
        cli_session_id=res.session_id,
        request_metadata=getattr(res, "request_metadata", ()),
        exit_code=res.exit_code,
        status=att_status,
        stdout_log_path=res.stdout_log_path,
        stderr_log_path=res.stderr_log_path,
        result_json=att_result,
        evidence_sha256=boundary.target_sha256_after,
        started_at=started_at,
        finished_at=finished_at,
    )

    if decision.use_preflight_feedback:
        fb = list(outcome.preflight_defects)
        if not fb:
            fb = [
                {
                    "subsection_id": step_sub,
                    "block_id": "ACI_PREFLIGHT",
                    "line_start": allowed_spans[0][0],
                    "line_end": allowed_spans[-1][1],
                    "engine": "aci-preflight",
                    "template_id": "aci.patch_rejected",
                    "severity": "critical",
                    "prescription": (
                        f"Previous patch was rejected ({outcome.rejection_reason}); emit non-empty "
                        f"1-indexed `patches` strictly inside {allowed_spans} with valid Typst syntax."
                    ),
                }
            ]
        ctx["preflight_feedback"] = fb
        ctx["preflight_retry_count"] = preflight_retries_used + 1
        cur_sha = sha256_file(target_path) if target_path.is_file() else run["current_sha256"]
        return store.commit_step(
            conn,
            run_id,
            next_state=decision.next_state,
            reason=decision.reason,
            context=ctx,
            current_sha256=cur_sha,
            attempt_record=attempt_rec,
            now=finished_at,
        )

    if decision.next_state != "GATING":
        if decision.next_state == "PAUSED_QUOTA":
            ctx["paused_from_state"] = state_name
        elif decision.next_state == "PAUSED_APPROVAL":
            ctx["pending_approval_step"] = state_name
            ctx["question_worker"] = cand["id"]
            ctx["question"] = (res.structured_output or {}).get("question")
        cur_sha = boundary.target_sha256_after or run["current_sha256"]
        return store.commit_step(
            conn,
            run_id,
            next_state=decision.next_state,
            reason=decision.reason,
            context=ctx,
            current_sha256=cur_sha,
            pause_reason=decision.pause_reason,
            resume_after=decision.resume_after,
            attempt_record=attempt_rec,
            now=finished_at,
        )

    ctx["human_note"] = None
    ctx["preflight_feedback"] = None
    ctx["preflight_retry_count"] = 0
    ctx["last_worker_result"] = res.structured_output
    cur_sha = sha256_file(target_path)

    remapped_lines: tuple[int, int] | None = None
    if parsed_scope_lines is not None:
        remapped_lines = reducer.remap_line_range_after_edit(old_text, new_text, parsed_scope_lines)
        ctx["effective_lines_arg"] = f"{remapped_lines[0]}:{remapped_lines[1]}"

    ctx["completed_subsections"] = reducer.compute_kept_completed_subsections(
        old_text,
        new_text,
        list(ctx.get("completed_subsections") or []),
        remapped_lines,
    )

    if decision.pending_recheck_lines is not None and decision.recheck_subsection is not None:
        ctx["pending_recheck_lines"] = {
            "subsection_id": decision.recheck_subsection,
            "line_start": decision.pending_recheck_lines[0],
            "line_end": decision.pending_recheck_lines[1],
        }
    else:
        ctx["pending_recheck_lines"] = None

    # Hard invariant: ARCHITECT_REWRITE and SCOPED_FIX_LOOP ALWAYS transition to GATING (never DONE)
    return store.commit_step(
        conn,
        run_id,
        next_state="GATING",
        reason=decision.reason,
        context=ctx,
        current_sha256=cur_sha,
        verified_gate_sha256=None,
        attempt_record=attempt_rec,
        now=finished_at,
    )


def _handle_architect_rewrite(conn, config: MathRunnerConfig, run: dict[str, Any], now_fn) -> dict[str, Any]:
    return _execute_aci_repair_step(
        conn,
        config,
        run,
        state_name="ARCHITECT_REWRITE",
        mode="expand_structure",
        step_prefix="architect_rewrite",
        now_fn=now_fn,
    )


def _handle_scoped_fix_loop(conn, config: MathRunnerConfig, run: dict[str, Any], now_fn) -> dict[str, Any]:
    return _execute_aci_repair_step(
        conn,
        config,
        run,
        state_name="SCOPED_FIX_LOOP",
        mode="patch_local",
        step_prefix="scoped_fix",
        now_fn=now_fn,
    )


def _handle_gating(conn, config: MathRunnerConfig, run: dict[str, Any], now_fn) -> dict[str, Any]:
    started_at = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    rdir = _run_dir(config, run_id)
    reports_dir = rdir / "reports"
    target_path = Path(run["target_file"])
    repo_root = Path(run["repo_root"])

    def checked_revision():
        # All subsections and the final decision must cover the same version.
        if (not target_path.is_file() or target_path.is_symlink()
                or sha256_file(target_path) != input_sha):
            raise GateInputError("Target changed during verification; start a fresh run.")
        return input_sha

    compile_options = {
        "check_compile": bool(ctx.get("authoring_prompt") or ctx.get("check_compile")),
        "replace_in_repo": ctx.get("replace_in_repo"),
        "compile_mode": ctx.get("compile_mode"),
    }

    try:
        input_sha = run.get("current_sha256") or sha256_file(target_path)
        checked_revision()
        # Step 0: If returning from a semantic SCOPED_FIX_LOOP on subsection/section, re-verify repaired --lines window FIRST
        recheck = ctx.get("pending_recheck_lines")
        if isinstance(recheck, dict):
            r_sid = str(recheck["subsection_id"])
            r_ls = int(recheck["line_start"])
            r_le = int(recheck["line_end"])
            # Clamp against current file length and verify subsection still exists
            sc_now = resolve_scope(target_path, subsection_id=r_sid)
            max_ln = max(s.line_end for s in sc_now.all_subsections)
            r_ls = min(r_ls, max_ln)
            r_le = min(max(r_ls, r_le), max_ln)

            step_name = f"gate:recheck:{r_sid}:L{r_ls}-{r_le}"
            att_num = store.next_attempt_number(conn, run_id, step_name)
            recheck_report = run_gate(
                config,
                target_path,
                lines_arg=f"{r_ls}:{r_le}",
                subsection_id=r_sid,
                repo_root_arg=repo_root,
                glossary=ctx.get("glossary"),
                lexicon=ctx.get("lexicon"),
                all_proof_paragraphs=bool(ctx.get("all_proof_paragraphs")),
                reports_dir=reports_dir,
                **compile_options,
            )
            finished_at = int(now_fn())
            cur_sha = checked_revision()
            compile_result = recheck_report.get("compile_check")
            if compile_result and compile_result["target_sha256"] != cur_sha:
                raise GateInputError("Target changed after compile verification.")
            att_rec = store.AttemptRecord(
                step_name=step_name,
                attempt=att_num,
                executor="math-runner-gate",
                status="passed" if recheck_report["passed"] else "failed",
                exit_code=0 if recheck_report["passed"] else 1,
                result_json={
                    **({"compile_check": compile_result} if compile_result else {}),
                    "passed": recheck_report["passed"],
                    "failed_stage": recheck_report["failed_stage"],
                    "defect_count": recheck_report["defect_count"],
                },
                evidence_sha256=cur_sha,
                started_at=started_at,
                finished_at=finished_at,
            )
            recheck_sub_res = _enrich_subsection_result_for_reducer(
                recheck_report["subsection_results"][0] if recheck_report.get("subsection_results") else None,
                reports_dir,
                r_sid,
            )
            recheck_sem_skipped = _gate_semantic_skipped(recheck_report)
            s1_used, sem_used, sem_ran = _subsection_retry_counters(ctx, r_sid)
            recheck_decision = reducer.reduce_gate_outcome(
                passed=bool(recheck_report["passed"]),
                gate_phase="recheck",
                failed_stage=recheck_report["failed_stage"],
                semantic_skipped=recheck_sem_skipped,
                defects=recheck_report["defects"],
                subsection_id=r_sid,
                scope_mode=str(ctx["scope"]["mode"]),
                stage1_retries_used=s1_used,
                semantic_retries_used=sem_used,
                semantic_already_ran=sem_ran,
                max_retries=run["max_retries"],
                subsection_result=recheck_sub_res,
                document_result=recheck_report.get("document_result"),
            )
            ctx["pending_recheck_lines"] = None
            if recheck_decision.next_state != "GATING":
                ctx["remaining_defects"] = recheck_report["defects"]
                ctx["repair_targets"] = recheck_report["repair_targets"]
                ctx["active_repair_targets"] = recheck_report["repair_targets"]
                ctx["active_repair_subsection"] = r_sid
                ctx["last_failed_stage"] = recheck_report["failed_stage"]
                ctx["last_gate_semantic_skipped"] = recheck_sem_skipped
                _apply_subsection_gate_decision(ctx, sid=r_sid, decision=recheck_decision)
                new_rc = run["retry_count"] + 1 if recheck_decision.increment_retry_count else run["retry_count"]
                return store.commit_step(
                    conn,
                    run_id,
                    next_state=recheck_decision.next_state,
                    reason=recheck_decision.reason,
                    context=ctx,
                    current_sha256=cur_sha,
                    retry_count=new_rc,
                    attempt_record=att_rec,
                    now=finished_at,
                )
            # Record the successful narrow check before starting the full
            # pass. A later quota pause must not discard its audit trail.
            return store.commit_step(
                conn, run_id, next_state="GATING", reason=recheck_decision.reason,
                context=ctx, current_sha256=cur_sha, attempt_record=att_rec, now=finished_at,
            )

        sc_args = ctx["scope_args"]
        eff_lines_arg = ctx.get("effective_lines_arg") or sc_args.get("lines_arg")
        if eff_lines_arg is not None:
            parsed_eff = parse_line_range(eff_lines_arg)
            total_now = max(1, len(target_path.read_text(encoding="utf-8").splitlines()))
            if parsed_eff is not None and parsed_eff[0] > total_now:
                eff_lines_arg = f"{total_now}:{max(total_now, parsed_eff[1])}"
                ctx["effective_lines_arg"] = eff_lines_arg

        live_scope = resolve_scope(
            target_path,
            lines_arg=eff_lines_arg,
            subsection_id=sc_args.get("subsection_id"),
            section_flag=bool(sc_args.get("section_flag")),
            document_flag=bool(sc_args.get("document_flag")),
        )
        ctx["scope"] = live_scope.to_dict()

        # Case A: Single-subsection `--lines` or `--subsection` WITHOUT `--document`
        if (
            live_scope.mode in ("lines", "subsection")
            and len(live_scope.subsection_ids) == 1
            and not live_scope.document_stage
        ):
            only_sid = live_scope.subsection_ids[0]
            step_name = f"gate:{live_scope.mode}"
            att_num = store.next_attempt_number(conn, run_id, step_name)
            gate_report = run_gate(
                config,
                target_path,
                lines_arg=eff_lines_arg,
                subsection_id=only_sid,
                document_flag=False,
                repo_root_arg=repo_root,
                output_pdf=ctx.get("output_pdf"),
                output_dark_pdf=ctx.get("output_dark_pdf"),
                glossary=ctx.get("glossary"),
                lexicon=ctx.get("lexicon"),
                all_proof_paragraphs=bool(ctx.get("all_proof_paragraphs")),
                **compile_options,
                reports_dir=reports_dir,
            )
            finished_at = int(now_fn())
            cur_sha = checked_revision()
            compile_result = gate_report.get("compile_check")
            if compile_result and compile_result["target_sha256"] != cur_sha:
                raise GateInputError("Target changed after compile verification.")
            ctx["subsection_results"] = gate_report["subsection_results"]
            ctx["document_result"] = gate_report["document_result"]
            ctx["output_pdfs"] = gate_report["output_pdfs"]
            ctx["remaining_defects"] = gate_report["defects"]
            ctx["repair_targets"] = gate_report["repair_targets"]

            att_rec = store.AttemptRecord(
                step_name=step_name,
                attempt=att_num,
                executor="math-runner-gate",
                status="passed" if gate_report["passed"] else "failed",
                exit_code=0 if gate_report["passed"] else 1,
                result_json={
                    **({"compile_check": compile_result} if compile_result else {}),
                    "passed": gate_report["passed"],
                    "failed_stage": gate_report["failed_stage"],
                    "defect_count": gate_report["defect_count"],
                },
                evidence_sha256=cur_sha,
                started_at=started_at,
                finished_at=finished_at,
            )
            sem_skipped = _gate_semantic_skipped(gate_report)
            s1_used, sem_used, sem_ran = _subsection_retry_counters(ctx, only_sid)
            single_sub_res = _enrich_subsection_result_for_reducer(
                gate_report["subsection_results"][0] if gate_report.get("subsection_results") else None,
                reports_dir,
                only_sid,
            )
            single_decision = reducer.reduce_gate_outcome(
                passed=bool(gate_report["passed"]),
                gate_phase="single",
                failed_stage=gate_report["failed_stage"],
                semantic_skipped=sem_skipped,
                defects=gate_report["defects"],
                subsection_id=only_sid,
                scope_mode=live_scope.mode,
                document_stage=False,
                stage1_retries_used=s1_used,
                semantic_retries_used=sem_used,
                semantic_already_ran=sem_ran,
                max_retries=run["max_retries"],
                subsection_result=single_sub_res,
                document_result=gate_report.get("document_result"),
            )
            _apply_subsection_gate_decision(ctx, sid=only_sid, decision=single_decision)

            if single_decision.next_state == "DONE":
                ctx["completed_subsections"] = [only_sid]
                ctx["active_repair_targets"] = []
                ctx["active_repair_tier"] = None
                ctx["remaining_defects"] = []
                ctx["repair_targets"] = []
                ctx["last_failed_stage"] = None
                ctx["last_gate_semantic_skipped"] = False
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="DONE",
                    reason=single_decision.reason,
                    context=ctx,
                    current_sha256=cur_sha,
                    verified_gate_sha256=cur_sha,
                    commit_guard=checked_revision,
                    attempt_record=att_rec,
                    now=finished_at,
                )

            ctx["last_failed_stage"] = gate_report["failed_stage"]
            ctx["last_gate_semantic_skipped"] = sem_skipped
            if single_decision.next_state == "BLOCKED":
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="BLOCKED",
                    reason=single_decision.reason,
                    context=ctx,
                    current_sha256=cur_sha,
                    attempt_record=att_rec,
                    now=finished_at,
                )

            ctx["active_repair_subsection"] = only_sid
            ctx["active_repair_targets"] = gate_report["repair_targets"]
            return store.commit_step(
                conn,
                run_id,
                next_state=single_decision.next_state,
                reason=single_decision.reason,
                context=ctx,
                current_sha256=cur_sha,
                retry_count=run["retry_count"] + (1 if single_decision.increment_retry_count else 0),
                attempt_record=att_rec,
                now=finished_at,
            )

        # Case B: Sequential per-subsection checkpoints (for `--section`, multi-subsection `--lines`,
        # or any `--lines`/`--subsection` run with `--document` Stage 4 enabled)
        subs_by_id = {s.subsection_id: s for s in live_scope.all_subsections}
        completed = list(ctx.get("completed_subsections") or [])
        sub_map = dict(ctx.get("subsection_results_map") or {})
        pending_subs = [sid for sid in live_scope.subsection_ids if sid not in completed]

        batch_compile_sha = None
        batch_evidence = {}
        if pending_subs and (len(pending_subs) >= 2 or live_scope.document_stage or compile_options["check_compile"]):
            s1_ok, s1_defects, s1_targets, s1_summary = run_scope_stage1_preflight(
                config,
                target_path,
                scope=live_scope,
                repo_root=repo_root,
                lexicon=ctx.get("lexicon"),
                reports_dir=reports_dir,
            )
            if s1_ok and compile_options["check_compile"]:
                batch_compile_sha = sha256_file(target_path)
                compile_defects = run_scoped_compile(
                    config, target_path, repo_root, live_scope, ctx.get("replace_in_repo"), ctx.get("compile_mode"),
                )
                if sha256_file(target_path) != batch_compile_sha:
                    raise GateInputError("Target changed during compile verification.")
                batch_evidence = {"compile_check": {"passed": not compile_defects, "target_sha256": batch_compile_sha}}
                if compile_defects:
                    s1_ok = False
                    s1_defects, s1_targets = consolidate_defects_and_repair_targets(compile_defects)
                    s1_summary["failed_stage"] = "typst-compile"
                    s1_summary["affected_subsections"] = sorted({rt["subsection_id"] for rt in s1_targets})
            if not s1_ok:
                s1_failed_stage = str(s1_summary.get("failed_stage") or "typst-lint")
                # If only one subsection is pending and every Stage-1 defect belongs strictly
                # inside that subsection's active scope, let per-subsection Stage-1 fail-fast
                # handle `scoped_fix:<sid>` directly (same 1 LLM call, preserves single-sub step names).
                only_single_pending = len(pending_subs) == 1
                single_sid = pending_subs[0]
                all_in_single_pending = (
                    only_single_pending
                    and s1_failed_stage != "typst-compile"
                    and bool(s1_targets)
                    and all(
                        str(rt.get("subsection_id") or "FILE") == single_sid
                        and (
                            live_scope.lines is None
                            or (
                                int(rt["line_start"]) <= live_scope.lines[1]
                                and live_scope.lines[0] <= int(rt["line_end"])
                            )
                        )
                        for rt in s1_targets
                    )
                )
                if not all_in_single_pending:
                    step_name = "gate:stage1_batch"
                    att_num = store.next_attempt_number(conn, run_id, step_name)
                    finished_at = int(now_fn())
                    cur_sha = checked_revision()
                    ctx["remaining_defects"] = s1_defects
                    ctx["repair_targets"] = s1_targets
                    ctx["last_failed_stage"] = s1_failed_stage
                    ctx["last_gate_semantic_skipped"] = True

                    att_rec = store.AttemptRecord(
                        step_name=step_name,
                        attempt=att_num,
                        executor="math-runner-gate",
                        status="failed",
                        exit_code=1,
                        result_json={
                            "passed": False,
                            "failed_stage": s1_failed_stage,
                            **batch_evidence,
                            "defect_count": len(s1_defects),
                            "repair_target_count": len(s1_targets),
                            "affected_subsections": s1_summary.get("affected_subsections") or [],
                            "scan_lines": s1_summary.get("scan_lines"),
                        },
                        evidence_sha256=cur_sha,
                        started_at=started_at,
                        finished_at=finished_at,
                    )

                    batch_retries_used = int(ctx.get("stage1_batch_retries") or 0)
                    batch_decision = reducer.reduce_gate_outcome(
                        passed=False,
                        gate_phase="stage1_batch",
                        failed_stage=s1_failed_stage,
                        semantic_skipped=True,
                        defects=s1_defects,
                        subsection_id="STAGE1_BATCH",
                        scope_mode=live_scope.mode,
                        document_stage=live_scope.document_stage,
                        remaining_pending_subsections=len(pending_subs),
                        stage1_retries_used=batch_retries_used,
                        semantic_retries_used=0,
                        semantic_already_ran=False,
                        max_retries=run["max_retries"],
                    )
                    if batch_decision.increment_stage1_retry:
                        ctx["stage1_batch_retries"] = batch_retries_used + 1
                    if batch_decision.reset_recheck_window:
                        ctx["pending_recheck_lines"] = None
                    if batch_decision.repair_tier is not None:
                        ctx["active_repair_tier"] = batch_decision.repair_tier
                        ctx["preflight_feedback"] = None
                        ctx["preflight_retry_count"] = 0

                    if batch_decision.next_state == "BLOCKED":
                        return store.commit_step(
                            conn,
                            run_id,
                            next_state="BLOCKED",
                            reason=batch_decision.reason,
                            context=ctx,
                            current_sha256=cur_sha,
                            attempt_record=att_rec,
                            now=finished_at,
                        )

                    ctx["active_repair_subsection"] = "STAGE1_BATCH"
                    ctx["active_repair_targets"] = s1_targets
                    return store.commit_step(
                        conn,
                        run_id,
                        next_state=batch_decision.next_state,
                        reason=batch_decision.reason,
                        context=ctx,
                        current_sha256=cur_sha,
                        retry_count=run["retry_count"] + (1 if batch_decision.increment_retry_count else 0),
                        attempt_record=att_rec,
                        now=finished_at,
                    )

        if pending_subs:
            if len(pending_subs) >= 2 and max(1, int(getattr(config, "max_gate_workers", 4) or 1)) > 1:
                scanned = run_pending_subsections_gate(
                    config,
                    target_path,
                    scope=live_scope,
                    pending_subsection_ids=pending_subs,
                    repo_root=repo_root,
                    glossary=ctx.get("glossary"),
                    lexicon=ctx.get("lexicon"),
                    all_proof_paragraphs=bool(ctx.get("all_proof_paragraphs")),
                    reports_dir=reports_dir,
                )
                finished_at = int(now_fn())
                cur_sha = checked_revision()

                if batch_compile_sha and batch_compile_sha != cur_sha:
                    raise GateInputError("Target changed after compile verification.")

                for item in scanned:
                    if item["subsection_results"]:
                        sub_map[item["subsection_id"]] = item["subsection_results"][0]
                ctx["subsection_results_map"] = sub_map
                ctx["subsection_results"] = [
                    sub_map[s] for s in live_scope.subsection_ids if s in sub_map
                ]

                passed_items = [it for it in scanned if it["passed"]]
                failed_items = [it for it in scanned if not it["passed"]]
                completed_set = set(completed)
                last_committed: dict[str, Any] | None = None

                for idx_p, item in enumerate(passed_items):
                    p_sid = str(item["subsection_id"])
                    p_step = str(item["step_name"])
                    p_lines = item.get("scoped_lines")
                    p_att_num = store.next_attempt_number(conn, run_id, p_step)
                    p_att = store.AttemptRecord(
                        step_name=p_step,
                        attempt=p_att_num,
                        executor="math-runner-gate",
                        status="passed",
                        exit_code=0,
                        result_json={
                            "subsection_id": p_sid,
                            "scoped_lines": p_lines,
                            "passed": True,
                            "failed_stage": None,
                            "defect_count": 0,
                            "parallel_scan": True,
                            **batch_evidence,
                        },
                        evidence_sha256=cur_sha,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    completed_set.add(p_sid)
                    completed = [s for s in live_scope.subsection_ids if s in completed_set]
                    ctx["completed_subsections"] = completed
                    sem_ran_map = dict(ctx.get("semantic_ran_subsections") or {})
                    sem_ran_map[p_sid] = True
                    ctx["semantic_ran_subsections"] = sem_ran_map
                    ctx["remaining_defects"] = []
                    ctx["repair_targets"] = []
                    ctx["last_failed_stage"] = None
                    ctx["last_gate_semantic_skipped"] = False

                    is_final_done = (
                        not failed_items
                        and idx_p == len(passed_items) - 1
                        and len(completed) == len(live_scope.subsection_ids)
                        and not live_scope.document_stage
                    )
                    if is_final_done:
                        ctx["active_repair_targets"] = []
                        ctx["active_repair_tier"] = None
                        return store.commit_step(
                            conn,
                            run_id,
                            next_state="DONE",
                            reason="gate_passed",
                            context=ctx,
                            current_sha256=cur_sha,
                            verified_gate_sha256=cur_sha,
                            commit_guard=checked_revision,
                            attempt_record=p_att,
                            now=finished_at,
                        )
                    last_committed = store.commit_step(
                        conn,
                        run_id,
                        next_state="GATING",
                        reason=f"subsection_{p_sid}_passed_checkpoint",
                        context=ctx,
                        current_sha256=cur_sha,
                        attempt_record=p_att,
                        now=finished_at,
                    )

                if not failed_items:
                    assert last_committed is not None
                    return last_committed

                first_fail = failed_items[0]
                sid = str(first_fail["subsection_id"])
                sub_lines_arg = first_fail.get("scoped_lines")
                step_name = str(first_fail["step_name"])
                sub_gate = first_fail
                att_num = store.next_attempt_number(conn, run_id, step_name)
                att_rec = store.AttemptRecord(
                    step_name=step_name,
                    attempt=att_num,
                    executor="math-runner-gate",
                    status="failed",
                    exit_code=1,
                    result_json={
                        "subsection_id": sid,
                        "scoped_lines": sub_lines_arg,
                        "passed": False,
                        "failed_stage": sub_gate["failed_stage"],
                        "defect_count": sub_gate["defect_count"],
                        "parallel_scan": True,
                        **batch_evidence,
                    },
                    evidence_sha256=cur_sha,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                sem_skipped = _gate_semantic_skipped(sub_gate)
                s1_used, sem_used, sem_ran = _subsection_retry_counters(ctx, sid)
                enriched_sub = _enrich_subsection_result_for_reducer(
                    sub_gate["subsection_results"][0] if sub_gate.get("subsection_results") else None,
                    reports_dir,
                    sid,
                )
                sub_decision = reducer.reduce_gate_outcome(
                    passed=False,
                    gate_phase="subsection",
                    failed_stage=sub_gate["failed_stage"],
                    semantic_skipped=sem_skipped,
                    defects=sub_gate["defects"],
                    subsection_id=sid,
                    scope_mode=live_scope.mode,
                    document_stage=live_scope.document_stage,
                    remaining_pending_subsections=max(0, len(failed_items) - 1),
                    stage1_retries_used=s1_used,
                    semantic_retries_used=sem_used,
                    semantic_already_ran=sem_ran,
                    max_retries=run["max_retries"],
                    subsection_result=enriched_sub,
                )
                _apply_subsection_gate_decision(ctx, sid=sid, decision=sub_decision)
                ctx["remaining_defects"] = sub_gate["defects"]
                ctx["repair_targets"] = sub_gate["repair_targets"]
                ctx["last_failed_stage"] = sub_gate["failed_stage"]
                ctx["last_gate_semantic_skipped"] = sem_skipped
                if sub_decision.next_state == "BLOCKED":
                    return store.commit_step(
                        conn,
                        run_id,
                        next_state="BLOCKED",
                        reason=sub_decision.reason,
                        context=ctx,
                        current_sha256=cur_sha,
                        attempt_record=att_rec,
                        now=finished_at,
                    )
                ctx["active_repair_subsection"] = sid
                ctx["active_repair_targets"] = sub_gate["repair_targets"]
                return store.commit_step(
                    conn,
                    run_id,
                    next_state=sub_decision.next_state,
                    reason=sub_decision.reason,
                    context=ctx,
                    current_sha256=cur_sha,
                    retry_count=run["retry_count"] + (1 if sub_decision.increment_retry_count else 0),
                    attempt_record=att_rec,
                    now=finished_at,
                )

            sid = pending_subs[0]
            if live_scope.lines is not None:
                sub_span = subs_by_id.get(sid)
                sub_ls = sub_span.line_start if sub_span else 1
                sub_le = sub_span.line_end if sub_span else live_scope.lines[1]
                clip_lo = max(live_scope.lines[0], sub_ls)
                clip_hi = min(live_scope.lines[1], sub_le)
                sub_lines_arg: str | None = (
                    f"{clip_lo}:{clip_hi}"
                    if clip_lo <= clip_hi
                    else f"{live_scope.lines[0]}:{live_scope.lines[1]}"
                )
                step_name = f"gate:lines:{sid}"
            else:
                sub_lines_arg = None
                step_name = f"gate:subsection:{sid}"

            att_num = store.next_attempt_number(conn, run_id, step_name)
            sub_gate = run_gate(
                config,
                target_path,
                lines_arg=sub_lines_arg,
                subsection_id=sid,
                repo_root_arg=repo_root,
                glossary=ctx.get("glossary"),
                lexicon=ctx.get("lexicon"),
                all_proof_paragraphs=bool(ctx.get("all_proof_paragraphs")),
                reports_dir=reports_dir,
            )
            finished_at = int(now_fn())
            cur_sha = checked_revision()
            if batch_compile_sha and batch_compile_sha != cur_sha:
                raise GateInputError("Target changed after compile verification.")
            if sub_gate["subsection_results"]:
                sub_map[sid] = sub_gate["subsection_results"][0]
            ctx["subsection_results_map"] = sub_map
            ctx["subsection_results"] = [
                sub_map[s] for s in live_scope.subsection_ids if s in sub_map
            ]

            att_rec = store.AttemptRecord(
                step_name=step_name,
                attempt=att_num,
                executor="math-runner-gate",
                status="passed" if sub_gate["passed"] else "failed",
                exit_code=0 if sub_gate["passed"] else 1,
                result_json={
                    "subsection_id": sid,
                    "scoped_lines": sub_lines_arg,
                    **batch_evidence,
                    "passed": sub_gate["passed"],
                    "failed_stage": sub_gate["failed_stage"],
                    "defect_count": sub_gate["defect_count"],
                },
                evidence_sha256=cur_sha,
                started_at=started_at,
                finished_at=finished_at,
            )

            sem_skipped = _gate_semantic_skipped(sub_gate)
            s1_used, sem_used, sem_ran = _subsection_retry_counters(ctx, sid)
            enriched_sub = _enrich_subsection_result_for_reducer(
                sub_gate["subsection_results"][0] if sub_gate.get("subsection_results") else None,
                reports_dir,
                sid,
            )
            sub_decision = reducer.reduce_gate_outcome(
                passed=bool(sub_gate["passed"]),
                gate_phase="subsection",
                failed_stage=sub_gate["failed_stage"],
                semantic_skipped=sem_skipped,
                defects=sub_gate["defects"],
                subsection_id=sid,
                scope_mode=live_scope.mode,
                document_stage=live_scope.document_stage,
                remaining_pending_subsections=len(pending_subs) - 1,
                stage1_retries_used=s1_used,
                semantic_retries_used=sem_used,
                semantic_already_ran=sem_ran,
                max_retries=run["max_retries"],
                subsection_result=enriched_sub,
            )
            _apply_subsection_gate_decision(ctx, sid=sid, decision=sub_decision)

            if sub_decision.mark_subsection_completed:
                completed_set = set(completed) | {sid}
                completed = [s for s in live_scope.subsection_ids if s in completed_set]
                ctx["completed_subsections"] = completed
                ctx["remaining_defects"] = []
                ctx["repair_targets"] = []
                ctx["last_failed_stage"] = None
                ctx["last_gate_semantic_skipped"] = False

                if sub_decision.next_state == "DONE":
                    ctx["active_repair_targets"] = []
                    ctx["active_repair_tier"] = None
                    return store.commit_step(
                        conn,
                        run_id,
                        next_state="DONE",
                        reason=sub_decision.reason,
                        context=ctx,
                        current_sha256=cur_sha,
                        verified_gate_sha256=cur_sha,
                        commit_guard=checked_revision,
                        attempt_record=att_rec,
                        now=finished_at,
                    )

                # Persist per-subsection SQLite checkpoint and continue GATING next subsection / Stage 4
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="GATING",
                    reason=sub_decision.reason,
                    context=ctx,
                    current_sha256=cur_sha,
                    attempt_record=att_rec,
                    now=finished_at,
                )

            ctx["remaining_defects"] = sub_gate["defects"]
            ctx["repair_targets"] = sub_gate["repair_targets"]
            ctx["last_failed_stage"] = sub_gate["failed_stage"]
            ctx["last_gate_semantic_skipped"] = sem_skipped
            if sub_decision.next_state == "BLOCKED":
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="BLOCKED",
                    reason=sub_decision.reason,
                    context=ctx,
                    current_sha256=cur_sha,
                    attempt_record=att_rec,
                    now=finished_at,
                )

            ctx["active_repair_subsection"] = sid
            ctx["active_repair_targets"] = sub_gate["repair_targets"]
            return store.commit_step(
                conn,
                run_id,
                next_state=sub_decision.next_state,
                reason=sub_decision.reason,
                context=ctx,
                current_sha256=cur_sha,
                retry_count=run["retry_count"] + (1 if sub_decision.increment_retry_count else 0),
                attempt_record=att_rec,
                now=finished_at,
            )

        # All scoped subsections passed: run file-wide Stage 1 + Stage 4 document-check --theme both
        step_name = "gate:document"
        att_num = store.next_attempt_number(conn, run_id, step_name)
        s1_full, s1_defects = run_stage1_typst_lint(config, target_path)
        lex_full, lex_full_defects = (
            run_lexicon_preflight(config, target_path, repo_root=repo_root, explicit_lexicon=ctx.get("lexicon"))
            if s1_full["passed"]
            else ({"passed": True}, [])
        )
        doc_sem_skipped = False
        s4_for_reducer: dict[str, Any] | None = None
        document_evidence = {}
        if not s1_full["passed"]:
            deduped, rtargets = consolidate_defects_and_repair_targets(s1_defects)
            doc_passed = False
            failed_stage = "typst-lint"
            doc_sem_skipped = True
            doc_public = None
            pdfs = {"light": None, "dark": None}
        elif not lex_full["passed"]:
            deduped, rtargets = consolidate_defects_and_repair_targets(lex_full_defects)
            doc_passed = False
            failed_stage = "math-lexicon"
            doc_sem_skipped = True
            doc_public = None
            pdfs = {"light": None, "dark": None}
        else:
            out_pdf = Path(ctx["output_pdf"]) if ctx.get("output_pdf") else (reports_dir / f"{_safe_stem(str(target_path))}_excerpt.pdf")
            out_dark = Path(ctx["output_dark_pdf"]) if ctx.get("output_dark_pdf") else None
            document_sha = sha256_file(target_path)
            s4_summary, s4_defects, pdfs, _ = run_stage4_document_check(
                config,
                target_path,
                repo_root=repo_root,
                replace_in_repo=ctx.get("replace_in_repo"),
                output_pdf=out_pdf,
                output_dark_pdf=out_dark,
                all_subsections=live_scope.all_subsections,
                compile_mode=ctx.get("compile_mode"),
                lexicon=ctx.get("lexicon"),
                dry_run=False,
            )
            (reports_dir / "document-check.json").write_text(
                json.dumps(s4_summary["raw"], indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            deduped, rtargets = consolidate_defects_and_repair_targets(s4_defects)
            doc_passed = bool(s4_summary["passed"])
            compile_failed = bool(s4_summary.get("compile_error"))
            document_evidence = {"compile_check": {"passed": not compile_failed, "target_sha256": document_sha}}
            failed_stage = None if doc_passed else ("typst-compile" if compile_failed else "document-check")
            # A Typst compile error is a mechanical, pre-semantic failure: route it through the
            # Stage-1-style retry budget so the semantic document-check budget stays intact.
            doc_sem_skipped = compile_failed
            doc_public = _strip_raw_for_public(s4_summary)
            s4_for_reducer = s4_summary

        finished_at = int(now_fn())
        cur_sha = checked_revision()
        if document_evidence and cur_sha != document_sha:
            raise GateInputError("Target changed during document verification.")
        ctx["document_result"] = doc_public
        ctx["output_pdfs"] = pdfs
        ctx["remaining_defects"] = [] if doc_passed else deduped
        ctx["repair_targets"] = [] if doc_passed else rtargets

        att_rec = store.AttemptRecord(
            step_name=step_name,
            attempt=att_num,
            executor="math-runner-gate",
            status="passed" if doc_passed else "failed",
            exit_code=0 if doc_passed else 1,
            result_json={
                "passed": doc_passed,
                "failed_stage": failed_stage,
                "defect_count": len(deduped),
                "output_pdfs": pdfs,
                **document_evidence,
            },
            evidence_sha256=cur_sha,
            started_at=started_at,
            finished_at=finished_at,
        )

        doc_sem_already_ran = bool(ctx.get("doc_semantic_ran"))
        s1_doc_used = int(ctx.get("stage1_doc_retries") or 0)
        doc_retries = int(ctx.get("doc_retries") or 0)
        doc_decision = reducer.reduce_gate_outcome(
            passed=doc_passed,
            gate_phase="document",
            failed_stage=failed_stage,
            semantic_skipped=doc_sem_skipped,
            defects=deduped,
            subsection_id="DOC",
            scope_mode=live_scope.mode,
            document_stage=True,
            stage1_retries_used=s1_doc_used,
            semantic_retries_used=doc_retries,
            semantic_already_ran=doc_sem_already_ran,
            max_retries=run["max_retries"],
            document_result=s4_for_reducer,
        )
        if doc_decision.mark_semantic_ran:
            ctx["doc_semantic_ran"] = True
        if doc_decision.increment_stage1_retry:
            ctx["stage1_doc_retries"] = s1_doc_used + 1
        if doc_decision.increment_semantic_retry:
            ctx["doc_retries"] = doc_retries + 1
        if doc_decision.reset_recheck_window:
            ctx["pending_recheck_lines"] = None
        if doc_decision.repair_tier is not None:
            ctx["active_repair_tier"] = doc_decision.repair_tier
            ctx["preflight_feedback"] = None
            ctx["preflight_retry_count"] = 0

        if doc_decision.next_state == "DONE":
            ctx["active_repair_targets"] = []
            ctx["active_repair_tier"] = None
            ctx["last_failed_stage"] = None
            ctx["last_gate_semantic_skipped"] = False
            return store.commit_step(
                conn,
                run_id,
                next_state="DONE",
                reason=doc_decision.reason,
                context=ctx,
                current_sha256=cur_sha,
                verified_gate_sha256=cur_sha,
                commit_guard=checked_revision,
                attempt_record=att_rec,
                now=finished_at,
            )

        ctx["last_failed_stage"] = failed_stage
        ctx["last_gate_semantic_skipped"] = doc_sem_skipped
        if doc_decision.next_state == "BLOCKED":
            return store.commit_step(
                conn,
                run_id,
                next_state="BLOCKED",
                reason=doc_decision.reason,
                context=ctx,
                current_sha256=cur_sha,
                attempt_record=att_rec,
                now=finished_at,
            )

        ctx["active_repair_subsection"] = "DOC"
        ctx["active_repair_targets"] = rtargets
        # Re-queue any completed subsection whose active scoped span is directly targeted by document-stage repair
        affected_subs: set[str] = set()
        for rt in rtargets:
            rt_sid = rt.get("subsection_id")
            if rt_sid not in completed:
                continue
            if live_scope.lines is not None:
                sp = subs_by_id.get(rt_sid)
                if sp is not None:
                    clip_lo = max(live_scope.lines[0], sp.line_start)
                    clip_hi = min(live_scope.lines[1], sp.line_end)
                    if clip_lo <= clip_hi and not (
                        int(rt["line_start"]) <= clip_hi and clip_lo <= int(rt["line_end"])
                    ):
                        continue
            affected_subs.add(rt_sid)
        ctx["completed_subsections"] = [s for s in completed if s not in affected_subs]
        return store.commit_step(
            conn,
            run_id,
            next_state=doc_decision.next_state,
            reason=doc_decision.reason,
            context=ctx,
            current_sha256=cur_sha,
            retry_count=run["retry_count"] + (1 if doc_decision.increment_retry_count else 0),
            attempt_record=att_rec,
            now=finished_at,
        )

    except GateQuotaError as exc:
        finished_at = int(now_fn())
        resume_ts = finished_at + config.default_quota_cooldown_sec
        ctx["paused_from_state"] = "GATING"
        quota_step = step_name if isinstance(ctx.get("pending_recheck_lines"), dict) else "gate"
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_QUOTA",
            reason="linter_gemini_quota_exhausted",
            context=ctx,
            pause_reason="quota_exhausted",
            resume_after=resume_ts,
            attempt_record=store.AttemptRecord(
                step_name=quota_step,
                attempt=store.next_attempt_number(conn, run_id, quota_step),
                executor="math-agent-linter",
                status="quota_429",
                exit_code=10,
                result_json={"error": str(exc)},
                started_at=started_at,
                finished_at=finished_at,
            ),
            now=finished_at,
        )
    except GateInputError as exc:
        finished_at = int(now_fn())
        return store.commit_step(
            conn,
            run_id,
            next_state="FAILED",
            reason="gate_input_or_env_error",
            context=ctx,
            attempt_record=store.AttemptRecord(
                step_name="gate",
                attempt=store.next_attempt_number(conn, run_id, "gate"),
                executor="math-runner-gate",
                status="error",
                exit_code=2,
                result_json={"error": str(exc)},
                started_at=started_at,
                finished_at=finished_at,
            ),
            now=finished_at,
        )


def drive(conn, config: MathRunnerConfig, run_id: str, *, now_fn=time.time) -> dict[str, Any]:
    while True:
        run = store.load_run(conn, run_id)
        st = run["state"]
        if st in store.TERMINAL_OR_PAUSED:
            return build_summary(conn, config, run_id)
        if st not in ("INIT", "SCOPE_VALIDATED") and _simulation_pending(conn, run):
            store.commit_step(conn, run_id, next_state="BLOCKED", context=run["context"],
                              reason="simulation_assignment_not_allowed_for_execution", now=int(now_fn()))
        elif run["context"].get("personalization") and st not in ("INIT", "MODEL_SELECTED"):
            from .personalize.transaction import step
            step(conn, config, run, now_fn)
        elif st == "INIT":
            _handle_init(conn, config, run, now_fn)
        elif st == "SCOPE_VALIDATED":
            _handle_scope_validated(conn, config, run, now_fn)
        elif st == "MODEL_SELECTED":
            _handle_model_selected(conn, config, run, now_fn)
        else:
            handler = {"AUTHORING": _handle_authoring, "GATING": _handle_gating,
                       "ARCHITECT_REWRITE": _handle_architect_rewrite,
                       "SCOPED_FIX_LOOP": _handle_scoped_fix_loop}.get(st)
            if handler is None:
                raise RunnerError(f"unexpected_run_state:{st}")
            lease = _execution_lease(conn, config, run, now_fn)
            try:
                with store.transaction(conn):
                    lease.renew(conn)
                with lease.heartbeat():
                    handler(conn, config, run, now_fn)
            except store.LeaseLost:
                store.commit_step(conn, run_id, next_state="BLOCKED", reason="target_lease_lost",
                                  context=run["context"], now=int(now_fn()), expected_run=run)


def _paused_target_changed(run):
    # Reviewed versions have their own source/bundle checks and rollback path.
    if run["context"].get("personalization"):
        return False
    target = Path(run["target_file"])
    try:
        if target.is_symlink() or target.resolve() != target or (target.exists() and not target.is_file()):
            return True
        current = sha256_file(target) if target.is_file() else "UNCREATED"
        return current != run["current_sha256"]
    except (OSError, RuntimeError):
        return True


def _require_unchanged_target(run):
    if run["pause_reason"] == "target_changed" or _paused_target_changed(run):
        raise RunnerError("target changed while paused; cancel and start a new run")


def _continue_paused(conn, config, run, ctx, next_state, reason, now, now_fn):
    run_id = run["run_id"]
    # MODEL_SELECTED takes the lease itself. A question or quota pause may
    # return directly to an editing step, after releasing the previous lease.
    lease = None
    if next_state in ("AUTHORING", "GATING", "ARCHITECT_REWRITE", "SCOPED_FIX_LOOP"):
        lease = ("RESUME", config.default_lease_ttl_sec)
        if not ctx.get("personalization"):
            ctx["execution_lease_step"] = "RESUME"
    ctx.pop("lease_conflicts", None)
    try:
        store.commit_step(
            conn, run_id, next_state=next_state, reason=reason, context=ctx,
            authorized=run["authorized"] or run["state"] == "PAUSED_APPROVAL",
            pause_reason=None, resume_after=None, now=now, expected_run=run, resume_lease=lease,
        )
    except store.LeaseConflictError as exc:
        ctx["pending_approval_step"] = next_state
        ctx["lease_conflicts"] = exc.conflicts
        store.commit_step(
            conn, run_id, next_state="PAUSED_APPROVAL", reason="resume_resource_lease_conflict",
            context=ctx, pause_reason="resource_conflict", resume_after=None, now=now, expected_run=run,
        )
        return build_summary(conn, config, run_id)
    return drive(conn, config, run_id, now_fn=now_fn)


def approve_run(
    conn,
    config: MathRunnerConfig,
    run_id: str,
    *,
    note: str | None = None,
    run_now: bool = False,
    now_fn=time.time,
) -> dict[str, Any]:
    now = int(now_fn())
    run = store.load_run(conn, run_id)
    if run["state"] != "PAUSED_APPROVAL":
        raise RunnerError(f"run {run_id} is in state {run['state']}, expected PAUSED_APPROVAL")
    if run.get("pause_reason") == "approved_pending_execution":
        raise RunnerError("already approved; use resume --run-id to execute")

    if _simulation_pending(conn, run):
        raise RunnerError("simulation_assignment: start a new run without --decision-file")
    _require_unchanged_target(run)
    ctx = dict(run["context"])
    ctx["dry_run"] = False
    if note is not None:
        ctx["human_note"] = note
        if ctx.get("question_worker") and ctx.get("question"):
            ctx["human_note"] = f"Worker question: {ctx['question']}\nOperator answer: {note}"
    ctx["question"] = None
    if not run_now:
        store.commit_step(
            conn, run_id, next_state="PAUSED_APPROVAL", reason="approved_by_operator",
            context=ctx, authorized=True, pause_reason="approved_pending_execution",
            resume_after=None, now=now, expected_run=run,
        )
        return build_summary(conn, config, run_id)
    return _execute_approval(conn, config, run, ctx, "approved_by_operator", now, now_fn)


def _execute_approval(conn, config, run, ctx, reason, now, now_fn):
    target_step = ctx.get("pending_approval_step") or "MODEL_SELECTED"
    if target_step not in (
        "SCOPE_VALIDATED",
        "MODEL_SELECTED",
        "AUTHORING",
        "GATING",
        "ARCHITECT_REWRITE",
        "SCOPED_FIX_LOOP",
    ):
        target_step = "MODEL_SELECTED"
    ctx["pending_approval_step"] = None
    return _continue_paused(conn, config, run, ctx, target_step, reason, now, now_fn)


def resume_run(
    conn,
    config: MathRunnerConfig,
    run_id: str,
    *,
    cli: str | None = None,
    model: str | None = None,
    profile_id: str | None = None,
    readiness_path: str | None = None,
    live_selector: bool = False,
    scheduled_run: dict | None = None,
    now_fn=time.time,
) -> dict[str, Any]:
    now = int(now_fn())
    run = store.load_run(conn, run_id)
    if scheduled_run is not None and (
        run != scheduled_run or run["state"] != "PAUSED_QUOTA"
        or (run["resume_after"] is not None and run["resume_after"] > now)
    ):
        # --due may only take the exact quota pause it selected. commit_step
        # checks this snapshot a second time under the SQLite write lock.
        raise store.StaleRunError("scheduled quota pause changed")
    if (run["state"] == "PAUSED_APPROVAL" and run["authorized"]
            and run["pause_reason"] == "approved_pending_execution"):
        if any(x is not None for x in (cli, model, profile_id, readiness_path)) or live_selector:
            raise RunnerError("a deferred approval cannot switch workers on resume")
        if _simulation_pending(conn, run):
            raise RunnerError("simulation_assignment: start a new run without --decision-file")
        _require_unchanged_target(run)
        return _execute_approval(conn, config, run, dict(run["context"]), "resumed_after_approval", now, now_fn)
    if run["state"] != "PAUSED_QUOTA":
        raise RunnerError(f"run {run_id} is in state {run['state']}, expected PAUSED_QUOTA")

    ctx = deepcopy(run["context"])
    rreq = dict(ctx.get("routing_request") or {})
    override_routing = bool(cli or model or profile_id or live_selector)
    if ctx.get("personalization") and (override_routing or readiness_path is not None):
        raise RunnerError("A reviewed change cannot switch workers on resume")
    if cli is not None:
        rreq["cli"] = cli
    if model is not None:
        rreq["model"] = model
    if profile_id is not None:
        rreq["profile_id"] = profile_id
        rreq["cli"] = None
    if readiness_path is not None:
        rreq["readiness_path"] = str(Path(readiness_path).absolute())
    if (live_selector or rreq.get("live_selector")) and rreq.get("decision_file"):
        raise RunnerError("--live-selector conflicts with the saved --decision-file")
    if _simulation_pending(conn, run):
        raise RunnerError("simulation_assignment: start a new run without --decision-file")
    if live_selector:
        rreq["live_selector"] = True
        rreq["cli"] = None
    ctx["routing_request"] = rreq

    from .readiness_recovery import restore_verified_profiles
    restore_verified_profiles(ctx, rreq.get("readiness_path"), now)
    # Refresh cooldown state on resume
    _restore_legacy_cooldowns(ctx)
    ctx["quota_resets"] = []
    ctx["runtime_cooldowns"] = {g: t for g, t in ctx.get("runtime_cooldowns", {}).items() if t > now}
    ctx["blocked_quota_groups"] = sorted(ctx["runtime_cooldowns"])
    ctx["active_candidate_idx"] = 0

    refresh_defaults = not override_routing and ctx.get("routing_mode") == "catalog_default"
    if refresh_defaults:
        _refresh_default_candidates(config, _run_dir(config, run_id), ctx, now, target_file=run["target_file"])

    changed_model = refresh_defaults and bool(ctx.get("prior_default_routes")) and not ctx.get("candidates")
    # Reject an invalid manual route before touching the paused run. Scheduled
    # recovery must still remove an edited manuscript from the due queue.
    if (scheduled_run is not None or not changed_model) and _paused_target_changed(run):
        # Keep the last authorized routing in the record, even if the catalog
        # also changed while this manuscript was waiting.
        original = dict(run["context"])
        original["question"] = "Target changed during cooldown. Cancel and start a new run."
        store.commit_step(
            conn, run_id, next_state="PAUSED_APPROVAL", reason="target_changed_during_quota_pause",
            context=original, authorized=False, pause_reason="target_changed", resume_after=None,
            now=now, expected_run=run,
        )
        return build_summary(conn, config, run_id)
    if changed_model:
        raise ChangedModelError(
            "Assigned model identity changed. Restore the catalog or specify an explicit routing override."
        )

    if override_routing or not ctx.get("candidates"):
        if ctx.get("paused_from_state") in ("GATING", "ARCHITECT_REWRITE", "SCOPED_FIX_LOOP"):
            ctx["resume_after_selection"] = ctx["paused_from_state"]
        next_state = "SCOPE_VALIDATED"
    else:
        resumed_from = ctx.get("paused_from_state") or "SCOPED_FIX_LOOP"
        next_state = (
            resumed_from
            if resumed_from in (
                "SCOPE_VALIDATED",
                "AUTHORING",
                "GATING",
                "ARCHITECT_REWRITE",
                "SCOPED_FIX_LOOP",
            )
            else "GATING"
        )
    ctx["paused_from_state"] = None
    return _continue_paused(conn, config, run, ctx, next_state, "resumed_from_quota_pause", now, now_fn)


def cancel_run(
    conn,
    config: MathRunnerConfig,
    run_id: str,
    *,
    reason: str = "cancelled_by_operator",
    now_fn=time.time,
) -> dict[str, Any]:
    now = int(now_fn())
    run = store.load_run(conn, run_id)
    if run["state"] not in store.PAUSED_STATES:
        raise RunnerError(
            f"only paused runs (PAUSED_APPROVAL, PAUSED_QUOTA) can be cancelled; current state is {run['state']}"
        )
    ctx = dict(run["context"])
    ctx["cancel_reason"] = reason
    store.commit_step(
        conn,
        run_id,
        next_state="CANCELLED",
        expected_run=run,
        reason=reason,
        context=ctx,
        pause_reason=None,
        resume_after=None,
        now=now,
    )
    return build_summary(conn, config, run_id)


def build_summary(
    conn,
    config: MathRunnerConfig,
    run_id: str,
    *,
    include_history: bool = False,
) -> dict[str, Any]:
    run = store.load_run(conn, run_id)
    ctx = run["context"]
    rdir = config.state_dir / "runs" / run_id
    step_rows = store.list_step_attempts(conn, run_id)

    idx = ctx.get("active_candidate_idx")
    candidates = ctx.get("candidates") or []
    active_cand = None
    if run["state"] not in {"PAUSED_QUOTA", "BLOCKED"} and isinstance(idx, int) and 0 <= idx < len(candidates):
        active_cand = candidates[idx]

    concise_attempts = [
        {
            "id": a["id"],
            "step_name": a["step_name"],
            "attempt": a["attempt"],
            "executor": a["executor"],
            "profile_id": a["profile_id"],
            "model": a["model"],
            "status": a["status"],
            "exit_code": a["exit_code"],
            "started_at": a["started_at"],
            "finished_at": a["finished_at"],
        }
        for a in step_rows
    ]

    summary: dict[str, Any] = {
        "schema_version": 1,
        "tool_version": __version__,
        "run_id": run["run_id"],
        "state": run["state"],
        "target_file": run["target_file"],
        "target_sha256": run["current_sha256"],
        "base_sha256": run["base_sha256"],
        "verified_gate_sha256": run["verified_gate_sha256"],
        "repo_root": run["repo_root"],
        "authorized": run["authorized"],
        "dry_run": bool(ctx.get("dry_run")),
        "scope": ctx.get("scope"),
        "routing": {
            "mode": ctx.get("routing_mode"),
            "active_candidate": active_cand,
            "last_dispatched_candidate": ctx.get("last_dispatched_candidate"),
            "candidate_count": len(ctx.get("candidates") or []),
            "blocked_quota_groups": ctx.get("blocked_quota_groups") or [],
        },
        "pause_reason": run["pause_reason"],
        "resume_after": run["resume_after"],
        "question": ctx.get("question"),
        "readiness_write_failures": ctx.get("readiness_write_failures", []),
        "retry_count": run["retry_count"],
        "max_retries": run["max_retries"],
        "completed_subsections": ctx.get("completed_subsections") or [],
        "subsection_results": ctx.get("subsection_results") or [],
        "document_result": ctx.get("document_result"),
        "attempts_count": len(concise_attempts),
        "attempts": concise_attempts,
        "remaining_defects": ctx.get("remaining_defects") or [],
        "repair_targets": ctx.get("repair_targets") or [],
        "boundary_violation": ctx.get("boundary_violation"),
        "reports_dir": str(rdir / "reports"),
        "logs_dir": str(rdir / "logs"),
        "output_pdfs": ctx.get("output_pdfs") or {"light": None, "dark": None},
        "created_at": run["created_at"],
        "updated_at": run["updated_at"],
    }
    if ctx.get("personalization"):
        summary["personalization"] = ctx["personalization"]
    if include_history:
        summary["step_attempts"] = step_rows
        summary["transitions"] = store.list_transition_events(conn, run_id)
    return summary


def format_run_human(summary: dict[str, Any]) -> str:
    sc = summary.get("scope") or {}
    cand = (summary.get("routing") or {}).get("active_candidate") or {}
    cand_txt = f"{cand.get('executor')}/{cand.get('model')} ({cand.get('id')})" if cand else "n/a"
    lines = [
        f"math-runner [{summary['state']}] — {summary['run_id']}",
        f"  Target: {summary['target_file']} (sha256={str(summary.get('target_sha256'))[:12]})",
        f"  Scope: {sc.get('mode')} | Subsections: {', '.join(sc.get('subsection_ids') or [])}"
        + (f" | Lines: L{sc['lines'][0]}-L{sc['lines'][1]}" if sc.get("lines") else ""),
        f"  Routing: {(summary.get('routing') or {}).get('mode')} -> {cand_txt}",
        f"  Retries: {summary['retry_count']}/{summary['max_retries']} | Attempts: {summary['attempts_count']}",
    ]
    if selected := summary.get("personalization"):
        lines.extend([
            f"  Reviewed change  {selected['choice']} ({selected['why']})",
            f"  Model choice  {selected['model_choice']} ({selected['model_reason']})",
            f"  Decision  {selected['path']}  {selected['decision_sha256']}",
        ])
        if selected.get("gate_stage") or selected.get("error"):
            lines.append(f"  Verification  {selected.get('gate_stage') or 'preparation'}"
                         f"  rollback={selected['rollback']}  error={selected.get('error') or 'none'}")
        if selected.get("journal"):
            lines.append(f"  Recovery directory  {selected['journal']}")
        if selected.get("recovery_copy"):
            lines.append(f"  Preserved manuscripts  {selected['recovery_copy']}")
    if summary.get("pause_reason"):
        lines.append(
            f"  Pause: {summary['pause_reason']}"
            + (f" | resume_after={summary['resume_after']}" if summary.get("resume_after") else "")
            + (f" | question={summary['question']}" if summary.get("question") else "")
        )
    if summary.get("boundary_violation"):
        lines.append(f"  Write Boundary Violation (rolled back): {summary['boundary_violation']}")
    pdfs = summary.get("output_pdfs") or {}
    if pdfs.get("light") or pdfs.get("dark"):
        lines.append(f"  Preview PDFs: light={pdfs.get('light')} | dark={pdfs.get('dark')}")
    lines.append(f"  Reports Dir: {summary['reports_dir']}")
    targets = summary.get("repair_targets") or []
    if targets:
        lines.append(f"  Remaining Repair Targets ({len(targets)}):")
        for t in targets:
            lines.append(
                f"    - [{t['severity'].upper()}] {t['subsection_id']} {t['block_id']} "
                f"(L{t['line_start']}-L{t['line_end']}, {t['engine']}): {', '.join(t['template_ids'])}"
            )
    return "\n".join(lines)
