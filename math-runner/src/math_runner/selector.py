"""Model-selector and direct `--cli` routing, readiness cooldown updates, and cross-quota-group fallback."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess

from .config import MathRunnerConfig
from .selection_policy import DEFAULT_MATH_PROFILE_ORDER, MATH_TOOLS, candidate as project, math_candidates
from .workspace_guard import sha256_file

DIRECT_CLI_DEFAULTS: dict[str, dict[str, str]] = {
    "codex": {
        "id": "direct-codex",
        "executor": "codex",
        "model": "gpt-6.1-sol",
        "effort": "high",
        "quota_group": "chatgpt-primary",
    },
    "agy": {
        "id": "direct-agy",
        "executor": "agy",
        "model": "gemini-4-neon-high",
        "effort": "high",
        "quota_group": "google-primary",
    },
    "opencode": {
        "id": "direct-opencode",
        "executor": "opencode",
        "model": "google/antigravity-gemini-4-neon-high",
        "effort": "model-defined",
        "quota_group": "google-primary",
    },
}


def _selector_env(config: MathRunnerConfig) -> dict[str, str]:
    src = str(config.model_selector_root / "src")
    prev = os.environ.get("PYTHONPATH", "")
    return {"PYTHONPATH": f"{src}:{prev}" if prev else src}


def _run_json_tool(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[int, dict | None, str]:
    merged_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "NO_COLOR": "1"}
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    parsed = None
    raw = (proc.stdout or "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None
    return proc.returncode, parsed, proc.stderr or proc.stdout


def resolve_catalog(
    config: MathRunnerConfig,
    *,
    catalog_path: str,
    readiness_path: str,
    output_path: str,
    now: int | None = None,
) -> tuple[int, dict | None, str]:
    argv = [
        config.python_bin,
        "-B",
        "-m",
        "model_selector.cli",
        "resolve-catalog",
        "--catalog",
        catalog_path,
        "--readiness",
        readiness_path,
        "--output",
        output_path,
    ]
    if now is not None:
        argv.extend(["--now", str(now)])
    return _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))


def recommend_model(
    config: MathRunnerConfig,
    *,
    task_path: str,
    catalog_path: str,
    state_path: str,
    readiness_path: str | None = None,
    decision_file: str | None = None,
    live: bool = False,
    now: int | None = None,
) -> tuple[int, dict | None, str]:
    argv = [
        config.python_bin,
        "-B",
        "-m",
        "model_selector.cli",
        "recommend",
        "--task",
        task_path,
        "--catalog",
        catalog_path,
        "--state",
        state_path,
    ]
    if readiness_path:
        argv.extend(["--readiness", readiness_path])
        if now is not None:
            argv.extend(["--now", str(now)])
    if decision_file:
        argv.extend(["--decision-file", decision_file])
    elif live:
        argv.append("--live")
    return _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))


def update_readiness(
    config: MathRunnerConfig,
    *,
    readiness_path: str,
    event: str,
    profile_id: str | None = None,
    quota_group: str | None = None,
    blocked_until: int | None = None,
    source_run_id: str | None = None,
    reason: str | None = None,
    now: int | None = None,
) -> tuple[int, dict | None, str]:
    if not readiness_path:
        return 0, None, ""
    if not (config.model_selector_root / "src" / "model_selector").is_dir():
        return 0, None, "model_selector_unavailable"
    argv = [
        config.python_bin,
        "-B",
        "-m",
        "model_selector.cli",
        "update-readiness",
        "--readiness",
        readiness_path,
        "--event",
        event,
    ]
    if profile_id:
        argv.extend(["--profile", profile_id])
    if quota_group:
        argv.extend(["--quota-group", quota_group])
    if blocked_until is not None:
        argv.extend(["--blocked-until", str(blocked_until)])
    if source_run_id:
        argv.extend(["--source-run-id", source_run_id])
    if reason:
        argv.extend(["--reason", reason])
    if now is not None:
        argv.extend(["--now", str(now)])
    return _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))


def build_math_selector_input(
    *,
    target_file: str,
    scope: dict,
    has_authoring_prompt: bool,
    requested_profile: str | None = None,
    blocked_quota_groups: list[str] | None = None,
) -> dict:
    mode = str(scope.get("mode") or "section")
    sub_ids = [str(s) for s in (scope.get("subsection_ids") or []) if s]
    sub_desc = ", ".join(sub_ids) if sub_ids else "file-wide"
    raw_lines = scope.get("lines")
    if isinstance(raw_lines, (list, tuple)) and len(raw_lines) == 2:
        line_desc = f"lines {int(raw_lines[0])}:{int(raw_lines[1])}"
    else:
        line_desc = "full scope span"
    doc_stage = bool(scope.get("document_stage"))

    if has_authoring_prompt:
        goal = (
            f"Execute a deterministic math-runner authoring workflow on target Typst source file "
            f"{target_file} (scope mode={mode}, subsections=[{sub_desc}], range={line_desc}, "
            f"document_stage={doc_stage}). Prerequisite handoff: math-runner provides the explicit "
            f"operator authoring prompt specifying the mathematical definitions, propositions/theorems, "
            f"and proofs to write, the exact target file path {target_file}, the resolved scope metadata, "
            f"and local style/exposition reference guides (math-writing-and-logic/SKILL.md and "
            f"my-typst-style/SKILL.md). Draft or update only {target_file} in-place while preserving "
            f"all other repository files byte-identically under a SHA-256 workspace boundary snapshot, "
            f"return the structured JSON worker result, and satisfy the headless 4-stage CLI "
            f"verification gate; no viewing or operating of any rendered UI, database, or network "
            f"service is required."
        )
    else:
        goal = (
            f"Execute a deterministic context-isolated math-runner scoped repair workflow on target "
            f"Typst source file {target_file} (scope mode={mode}, subsections=[{sub_desc}], "
            f"range={line_desc}, document_stage={doc_stage}). Prerequisite handoff: math-runner first "
            f"runs its read-only 4-stage Typst and mathematical exposition gate and hands the worker "
            f"failing repair_targets with exact subsection IDs, block/equation IDs, 1-based line ranges, "
            f"defect template_id codes, concrete repair prescriptions, numbered source window excerpts "
            f"with enclosing theorem/definition statements, and local style/exposition reference guides "
            f"(math-writing-and-logic/SKILL.md and my-typst-style/SKILL.md). Apply surgical in-place "
            f"Typst edits strictly inside {target_file} to resolve every reported defect without "
            f"compressing surrounding mathematical arguments, preserving all other repository files "
            f"byte-identically under a SHA-256 workspace boundary guard, and return the structured JSON "
            f"worker result; no viewing or operating of any rendered UI, database, or network service "
            f"is required."
        )

    stage4_criterion = (
        "Stage 4 (math-agent-linter document-check --theme both): headless CLI compilation of light "
        "and dark excerpt PDFs exits 0 and passes cross-subsection document exposition checks with "
        "zero remaining defects; no interactive GUI or visual viewer operation is required."
        if doc_stage
        else "Stage 4 (math-agent-linter document-check): not active when document_stage=False for "
        "this scoped run (Stages 1-3 govern completion); if document_stage=True is enabled, headless "
        "CLI light/dark compilation and document-check must also exit 0 without GUI operation."
    )
    acceptance = [
        (
            f"Single-file SHA-256 write boundary: modify only {target_file}; creating, modifying, or "
            "deleting any other repository file is forbidden and verified byte-identically by SHA-256 "
            "workspace snapshot."
        ),
        (
            "Stage 1 (typst-lint check-authoring): headless CLI check exits 0 with zero Typst syntax "
            "errors and zero authoring rule violations (parenthesized math scripts, non-empty citation-free "
            "theorem block titles, blank lines around #paragraph_tab and #proof[...], no lists or "
            "scaffolding labels inside proofs, text-only #highlight[...])."
        ),
        (
            f"Stage 2 (math-agent-linter section-check on subsections [{sub_desc}], {line_desc}): "
            "headless CLI check exits 0 with passed=true, tier1_math_gate_passed=true, and zero "
            "remaining exposition or mathematical rigor defects."
        ),
        (
            f"Stage 3 (math-agent-linter reader-check on proof paragraphs in [{sub_desc}], {line_desc}): "
            "headless CLI check exits 0 with passed=true across opening state-gap/roadmap, "
            "purpose-before-operation, and repeated-tool role contrast."
        ),
        stage4_criterion,
        (
            "Worker output contract: return a single valid JSON object matching "
            "{status:'completed', changed_files:[...], summary:'...', remaining_issues:[], question:null}, "
            "followed by a fresh headless GATING checkpoint with target_sha256 == verified_gate_sha256."
        ),
    ]

    task_body: dict = {
        "goal": goal,
        "acceptance": acceptance,
        "required_tools": list(MATH_TOOLS),
        "preference": "quality",
        "environment": "local",
    }
    if requested_profile:
        task_body["requested_profile"] = requested_profile
    if blocked_quota_groups:
        task_body["blocked_quota_groups"] = list(blocked_quota_groups)

    fingerprint_source = {
        "target_file": target_file,
        "scope": scope,
        "mode": "authoring" if has_authoring_prompt else "repair",
        "task": task_body,
    }
    fp = hashlib.sha256(
        json.dumps(fingerprint_source, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    stem = Path(target_file).stem.replace(" ", "_") or "typst"
    return {
        "task_id": f"math-runner:{stem}:{fp}",
        **task_body,
    }


def _read_readiness_cooldowns(readiness_path: str | None, *, now: int) -> tuple[dict[str, int], set[str]]:
    """Inspect readiness JSON directly for active quota cooldown timestamps and unavailable profiles."""
    group_resets: dict[str, int] = {}
    disabled_profiles: set[str] = set()
    if not readiness_path or not Path(readiness_path).is_file():
        return group_resets, disabled_profiles
    try:
        raw = json.loads(Path(readiness_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return group_resets, disabled_profiles
    if not isinstance(raw, dict):
        return group_resets, disabled_profiles

    qgroups = raw.get("quota_groups") or raw.get("cooldowns") or {}
    if isinstance(qgroups, dict):
        for gname, ginfo in qgroups.items():
            if isinstance(ginfo, dict):
                bu = ginfo.get("blocked_until")
                if isinstance(bu, int) and bu > now:
                    group_resets[str(gname)] = bu
            elif isinstance(ginfo, int) and ginfo > now:
                group_resets[str(gname)] = ginfo

    profs = raw.get("profiles") or {}
    if isinstance(profs, dict):
        for pid, pinfo in profs.items():
            if isinstance(pinfo, dict):
                avail = pinfo.get("availability")
                if avail is not None and avail != "available":
                    disabled_profiles.add(str(pid))
                bu = pinfo.get("blocked_until")
                if isinstance(bu, int) and bu > now:
                    disabled_profiles.add(str(pid))
    return group_resets, disabled_profiles


def load_math_readiness_snapshot(
    config, *, run_dir, catalog_path, readiness_path, now,
    effective_filename: str = "resolved-catalog.json",
):
    """One validated snapshot for timers, disabled profiles and the
    effective catalog.  Returns a dict with ``profile_resets``,
    ``group_resets``, ``disabled``, ``effective_path``, ``effective_catalog``
    and ``resolved_catalog_sha`` or ``None`` on failure.  Deriving timers
    from one read and availability from a second could resurrect/cool a
    profile between reads; the selector CLI derives all three from a
    single load."""
    resolved_out = run_dir / effective_filename
    argv = [
        config.python_bin, "-B", "-m", "model_selector.cli", "math-readiness",
        "--readiness", str(readiness_path), "--now", str(now),
        "--catalog", str(catalog_path), "--effective-output", str(resolved_out),
    ]
    rc, parsed, _err = _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))
    if rc != 0 or not isinstance(parsed, dict) or not resolved_out.is_file():
        return None
    timers = parsed.get("profiles") if isinstance(parsed.get("profiles"), dict) else {}
    groups = parsed.get("quota_groups") if isinstance(parsed.get("quota_groups"), dict) else {}
    profile_resets = {str(k): v for k, v in timers.items() if type(v) is int and v > now}
    group_resets = {str(k): v for k, v in groups.items() if type(v) is int and v > now}
    try:
        catalog = json.loads(resolved_out.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # Profiles the effective snapshot itself marks unavailable are also
    # disabled for deterministic pooling (same single snapshot). Track
    # which of those are permanent (not explained by an active timer).
    disabled = set(profile_resets)
    permanent = set()
    for p in catalog.get("profiles", []):
        if not isinstance(p, dict) or not isinstance(p.get("id"), str):
            continue
        pid = p["id"]
        if p.get("availability") != "available":
            disabled.add(pid)
            if pid not in profile_resets and p.get("quota_group") not in group_resets:
                permanent.add(pid)
    for pid in parsed.get("disabled") or []:
        if isinstance(pid, str):
            disabled.add(pid)
            permanent.add(pid)
    return {
        "profile_resets": profile_resets,
        "group_resets": group_resets,
        "disabled": disabled,
        "permanently_disabled": permanent,
        "effective_path": str(resolved_out),
        "effective_catalog": catalog,
        "resolved_catalog_sha": sha256_file(resolved_out),
    }


def _run_math_snapshot(config, *, run_dir, catalog_path, readiness_path, now):
    """Backwards-compatible tuple view of the single readiness snapshot."""
    snapshot = load_math_readiness_snapshot(
        config, run_dir=run_dir, catalog_path=catalog_path,
        readiness_path=readiness_path, now=now,
    )
    if snapshot is None:
        return None
    return (snapshot["group_resets"], snapshot["disabled"], snapshot["effective_path"],
            snapshot["resolved_catalog_sha"])


def _format_selector_question(sel_out: dict, status: str | None) -> str:
    for key in ("question", "clarification_question"):
        raw_q = sel_out.get(key)
        if isinstance(raw_q, str) and raw_q.strip():
            return raw_q.strip()
    rcodes = sel_out.get("reason_codes")
    if isinstance(rcodes, list):
        cleaned = [str(code).strip() for code in rcodes if str(code).strip()]
        if cleaned:
            return f"model-selector {status or 'paused'}: {', '.join(cleaned)}"
    return f"model-selector {status or 'paused'}"


def _resolve_deterministic_catalog_candidates(
    *,
    effective_catalog_path: str | None,
    catalog_path: str | None,
    profile_id: str | None,
    readiness_disabled: set[str],
    blocked_groups: set[str],
    group_resets: dict[str, int],
    resolved_catalog_sha: str | None,
) -> dict:
    cat_source = effective_catalog_path or catalog_path
    if not cat_source:
        return {"status": "error", "error": "catalog_not_found"}
    try:
        catalog = json.loads(Path(cat_source).read_text(encoding="utf-8"))
        candidates = math_candidates(catalog, profile_id, blocked_groups, readiness_disabled)
    except (OSError, ValueError):
        return {"status": "error", "error": "invalid_math_catalog"}
    if profile_id and not any(p["id"] == profile_id for p in catalog["profiles"]):
        return {"status": "error", "error": f"unknown_profile:{profile_id}"}

    if not candidates:
        if catalog["profiles"] and group_resets:
            return {
                "status": "paused_quota",
                "routing_mode": "profile" if profile_id else "catalog_default",
                "selector_task_id": None,
                "resolved_catalog_sha": resolved_catalog_sha,
                "resume_after": min(group_resets.values()),
            }
        return {"status": "error", "error": "no_available_profiles"}

    return {
        "status": "assigned",
        "routing_mode": "profile" if profile_id else "catalog_default",
        "selector_task_id": None,
        "resolved_catalog_sha": resolved_catalog_sha,
        "candidates": candidates,
        "candidate_order": [c["id"] for c in candidates],
        "quota_resets": sorted(group_resets.values()),
        "blocked_quota_groups_from_readiness": sorted(group_resets.keys()),
    }


def extract_explicit_effort(routing_request: dict | None) -> str | None:
    """Return the caller's explicit `--effort` override if non-empty and not `'default'`, else `None`."""
    if not isinstance(routing_request, dict):
        return None
    raw = routing_request.get("effort")
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or val == "default":
        return None
    return val


def resolve_routing_candidates(
    config: MathRunnerConfig,
    *,
    run_dir: Path,
    target_file: str,
    scope: dict,
    has_authoring_prompt: bool,
    cli: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    profile_id: str | None = None,
    catalog_path: str | None = None,
    readiness_path: str | None = None,
    selector_state_path: str | None = None,
    decision_file: str | None = None,
    live_selector: bool = False,
    blocked_quota_groups: list[str] | None = None,
    now: int,
) -> dict:
    """Resolve ordered CLI/model candidates via direct `--cli`, `model-selector`, or catalog+readiness.

    Preserves whether the caller explicitly requested `--effort` via `explicit_effort` in assigned
    responses (and never mutates the caller's `routing_request`), while keeping each candidate's
    profile/default `effort` intact when `effort` is `None`.
    """
    explicit_effort = extract_explicit_effort({"effort": effort})
    # Timers/disabled/effective catalog come from one validated snapshot
    # taken below (no separate local parse that could disagree with it).
    # The direct-`--cli` path does not consume them.
    profile_resets: dict[str, int] = {}
    group_resets, readiness_disabled = {}, set()
    # Static task blocked groups are part of task identity; transient
    # readiness timers are not and must never be folded into the task.
    blocked_groups = set(blocked_quota_groups or [])

    # 1. Direct interactive CLI selection (`--cli codex|agy|opencode [--model ...]`)
    if cli:
        if cli not in DIRECT_CLI_DEFAULTS:
            return {"status": "error", "error": f"unsupported --cli {cli!r}"}
        base = dict(DIRECT_CLI_DEFAULTS[cli])
        chosen_model = model or base["model"]
        chosen_effort = explicit_effort or base["effort"]
        chosen_group = base["quota_group"]
        chosen_id = base["id"]

        # Match catalog profile metadata (id / quota_group) when model matches catalog
        if catalog_path and Path(catalog_path).is_file():
            try:
                cat = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
                for p in cat.get("profiles", []):
                    if p.get("executor") == cli and (
                        (model and p.get("model") == model) or (not model and p.get("model") == chosen_model)
                    ):
                        chosen_group = str(p.get("quota_group") or chosen_group)
                        chosen_id = str(p.get("id") or chosen_id)
                        if not explicit_effort and p.get("effort"):
                            chosen_effort = str(p["effort"])
                        break
            except (OSError, ValueError):
                pass
        if cli == "opencode" and chosen_model.startswith("opencode/"):
            chosen_group = "opencode-free"

        candidate = {
            "id": chosen_id,
            "executor": cli,
            "model": chosen_model,
            "effort": chosen_effort,
            "quota_group": chosen_group,
            "environment": "local",
        }
        # Explicit `--cli` always attempts the caller-selected CLI first; if it hits 429 at runtime,
        # `_execute_cli_with_boundary` updates readiness and transitions to PAUSED_QUOTA (exit 10).
        return {
            "status": "assigned",
            "routing_mode": "cli",
            "selector_task_id": None,
            "resolved_catalog_sha": None,
            "candidates": [candidate],
            "explicit_effort": explicit_effort,
            "quota_resets": [],
            "blocked_quota_groups_from_readiness": [],
        }

    # Resolve catalog with model-selector when readiness file exists
    resolved_catalog_sha = None
    effective_catalog_path = catalog_path
    if not catalog_path or not Path(catalog_path).is_file():
        return {"status": "error", "error": f"catalog_not_found:{catalog_path}"}
    if readiness_path and os.path.lexists(readiness_path):
        if not Path(readiness_path).is_file() or not (config.model_selector_root / "src" / "model_selector").is_dir():
            return {"status": "error", "error": "readiness_resolution_unavailable"}
        snapshot = load_math_readiness_snapshot(
            config, run_dir=run_dir, catalog_path=catalog_path,
            readiness_path=readiness_path, now=now,
        )
        if snapshot is None:
            return {"status": "error", "error": "readiness_resolution_failed"}
        profile_resets = snapshot["profile_resets"]
        group_resets = snapshot["group_resets"]
        readiness_disabled = snapshot["disabled"]
        effective_catalog_path = snapshot["effective_path"]
        resolved_catalog_sha = snapshot["resolved_catalog_sha"]

    # 2. Live or decision-file `model-selector recommend`
    if live_selector or decision_file:
        sel_input = build_math_selector_input(
            target_file=target_file,
            scope=scope,
            has_authoring_prompt=has_authoring_prompt,
            requested_profile=profile_id,
            blocked_quota_groups=sorted(blocked_groups),
        )
        sel_input_path = run_dir / "selector-input.json"
        sel_input_path.write_text(json.dumps(sel_input, indent=2, ensure_ascii=False), encoding="utf-8")
        sel_state = selector_state_path or str(config.default_selector_state)
        rc, sel_out, err = recommend_model(
            config,
            task_path=str(sel_input_path),
            catalog_path=catalog_path,
            state_path=sel_state,
            readiness_path=readiness_path if (readiness_path and Path(readiness_path).is_file()) else None,
            decision_file=decision_file,
            live=live_selector,
            now=now,
        )
        if not sel_out:
            return {
                "status": "error",
                "error": f"selector_failed:{(err or '')[:300]}",
                "exit_code": rc,
            }
        s_status = sel_out.get("status")
        if s_status == "assigned":
            if sel_out.get("simulation") or decision_file:
                return {"status": "error", "error": "simulation_assignment_not_executable"}
            try:
                catalog = json.loads(Path(effective_catalog_path).read_text(encoding="utf-8"))
                pool = math_candidates(catalog, profile_id, blocked_groups, readiness_disabled)
                deferred_raw = sel_out.get("deferred_fallbacks") or []
                candidates = [project(c) for c in (sel_out["selection"], *sel_out.get("fallbacks", []))]
                deferred = [project(c) for c in deferred_raw]
                # Deferred (cooling) peers are not in the current pool;
                # validate them against the recovered catalog instead of
                # dropping them, mirroring the selector's own deferral.
                sel_resets = [r for r in (sel_out.get("quota_resets") or []) if type(r) is int]
                if deferred:
                    raw_cat = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
                    # Deferred peers must match a raw catalog route
                    # exactly (same route fields the selector compares),
                    # so a stale/forged deferred entry cannot smuggle
                    # an unapproved profile into dispatch.
                    raw_by_id = {p["id"]: project(p) for p in raw_cat.get("profiles", [])
                                 if isinstance(p, dict) and isinstance(p.get("id"), str)}
                    if any(raw_by_id.get(c["id"]) != c for c in deferred):
                        return {"status": "error", "error": "ineligible_selector_assignment"}
                raw_order = sel_out.get("candidate_order") if isinstance(sel_out.get("candidate_order"), list) else []
                candidate_order = [pid for pid in raw_order if isinstance(pid, str)]
                by_id = {c["id"]: c for c in candidates}
                if candidate_order:
                    candidates = [by_id[pid] for pid in candidate_order if pid in by_id] + [
                        c for c in candidates if c["id"] not in set(candidate_order)]
                deferred_ids = [c["id"] for c in deferred]
                for pid in [*[c["id"] for c in candidates], *deferred_ids]:
                    if pid not in candidate_order:
                        candidate_order.append(pid)
            except (OSError, KeyError, TypeError, ValueError):
                return {"status": "error", "error": "invalid_selector_assignment"}
            if (rc != 0 or any(c not in pool for c in candidates)
                    or (profile_id and candidates[0]["id"] != profile_id)):
                return {"status": "error", "error": "ineligible_selector_assignment"}
            # Per-profile resume times for deferred peers. The selector's
            # exact per-candidate map is authoritative; snapshot profile /
            # group timers are only a structured fallback for older rows.
            supplied_resets = sel_out.get("deferred_fallback_resets")
            supplied_resets = supplied_resets if isinstance(supplied_resets, dict) else {}
            deferred_resets = {}
            for c in deferred:
                until = supplied_resets.get(c["id"])
                if type(until) is not int or until <= now:
                    until = None
                if until is None:
                    per_id = profile_resets.get(c["id"])
                    per_group = group_resets.get(c.get("quota_group"))
                    candidates_until = [t for t in (per_id, per_group) if type(t) is int and t > now]
                    if candidates_until:
                        until = max(candidates_until)
                    elif sel_resets:
                        # Conservative (never earlier than any reported reset)
                        # when an older response omitted per-id deadlines.
                        until = max(sel_resets)
                if type(until) is int and until > now:
                    deferred_resets[c["id"]] = until
            all_resets = sorted(
                set(group_resets.values()) | set(sel_resets) | set(deferred_resets.values()))
            return {
                "status": "assigned",
                "routing_mode": "selector",
                "selector_task_id": sel_input["task_id"],
                "resolved_catalog_sha": resolved_catalog_sha,
                "candidates": candidates,
                "deferred_fallbacks": deferred,
                "deferred_fallback_resets": deferred_resets,
                "candidate_order": candidate_order,
                "explicit_effort": explicit_effort,
                "quota_resets": all_resets,
                "blocked_quota_groups_from_readiness": sorted(group_resets.keys()),
                "selector_raw": sel_out,
            }
        if s_status in ("needs_review", "needs_clarification", "needs_decision"):
            # Stored-assignment outage is a hold, not a re-selection
            # trigger: never auto-promote a (possibly paid) fallback
            # because the previously assigned worker disappeared.
            reason_codes = sel_out.get("reason_codes") if isinstance(sel_out.get("reason_codes"), list) else []
            if "stored_assignment_no_longer_available" in reason_codes:
                return {
                    "status": "paused_approval",
                    "pause_reason": s_status,
                    "question": _format_selector_question(sel_out, s_status),
                    "routing_mode": "selector",
                    "selector_task_id": sel_input["task_id"],
                    "resolved_catalog_sha": resolved_catalog_sha,
                    "selector_raw": sel_out,
                }
            # Defense-in-depth: on automated live `--live-selector` runs (without an explicit offline
            # `decision_file`), fall back cleanly to the deterministic catalog + readiness chain
            # (`DEFAULT_MATH_PROFILE_ORDER`) while preserving `selector_raw` metadata instead of
            # stranding the run in PAUSED_APPROVAL with active_candidate=None.
            if live_selector and not decision_file:
                fallback = _resolve_deterministic_catalog_candidates(
                    effective_catalog_path=effective_catalog_path,
                    catalog_path=catalog_path,
                    profile_id=profile_id,
                    readiness_disabled=readiness_disabled,
                    blocked_groups=blocked_groups,
                    group_resets=group_resets,
                    resolved_catalog_sha=resolved_catalog_sha,
                )
                if fallback["status"] == "assigned":
                    return {
                        **fallback,
                        "routing_mode": "selector_fallback",
                        "selector_task_id": sel_input["task_id"],
                        "explicit_effort": explicit_effort,
                        "selector_raw": sel_out,
                        "selector_fallback_reason": s_status,
                    }
                if fallback["status"] == "paused_quota":
                    return {
                        **fallback,
                        "routing_mode": "selector_fallback",
                        "selector_task_id": sel_input["task_id"],
                        "selector_raw": sel_out,
                        "selector_fallback_reason": s_status,
                    }
                return {
                    **fallback,
                    "selector_raw": sel_out,
                }
            return {
                "status": "paused_approval",
                "pause_reason": s_status,
                "question": _format_selector_question(sel_out, s_status),
                "routing_mode": "selector",
                "selector_task_id": sel_input["task_id"],
                "resolved_catalog_sha": resolved_catalog_sha,
                "selector_raw": sel_out,
            }
        # Stored-assignment cooling and any other selector-reported
        # resume times must be honoured even when this snapshot has no
        # group timer of its own (e.g. profile-level timers).
        sel_resets = [r for r in (sel_out.get("quota_resets") or []) if type(r) is int and r > now]
        all_resets = sorted(set(group_resets.values()) | set(sel_resets))
        if all_resets:
            return {
                "status": "paused_quota",
                "routing_mode": "selector",
                "selector_task_id": sel_input["task_id"],
                "resolved_catalog_sha": resolved_catalog_sha,
                "resume_after": min(all_resets),
                "quota_resets": all_resets,
                "selector_raw": sel_out,
            }
        return {
            "status": "error",
            "error": f"selector_{s_status or 'rejected'}",
            "selector_raw": sel_out,
        }

    # 3. Explicit `--profile` or deterministic catalog + readiness fallback chain
    det = _resolve_deterministic_catalog_candidates(
        effective_catalog_path=effective_catalog_path,
        catalog_path=catalog_path,
        profile_id=profile_id,
        readiness_disabled=readiness_disabled,
        blocked_groups=blocked_groups,
        group_resets=group_resets,
        resolved_catalog_sha=resolved_catalog_sha,
    )
    if det.get("status") == "assigned":
        return {**det, "explicit_effort": explicit_effort}
    return det
