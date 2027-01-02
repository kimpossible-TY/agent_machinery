"""Model-selector and direct `--cli` routing, readiness cooldown updates, and cross-quota-group fallback."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import subprocess

from .catalog_schema import dispatch_order, escape_id_text, math_retry_pool, paths_conflict, validate_catalog, write_json_atomic
from .route_binding import normalize_legacy_ranks
from .config import MathRunnerConfig
from .selector_transport import _run_json_tool, _selector_env
from .readiness_schema import apply_readiness, load_readiness, with_cooldowns
from .selection_policy import DEFAULT_MATH_PROFILE_ORDER, MATH_TOOLS, candidate as project, local_pool, math_candidates, sort_candidates
from .workspace_guard import sha256_file

DIRECT_CLI_DEFAULTS: dict[str, dict[str, str]] = {
    "codex": {
        "id": "direct-codex",
        "executor": "codex",
        "model": "gpt-6.2-sol",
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


def _has_readiness(path):
    # A dangling link is an invalid input, not an absent optional file.
    return bool(path and (Path(path).exists() or Path(path).is_symlink()))


def _validate_catalog_path(catalog):
    if catalog and (Path(catalog).exists() or Path(catalog).is_symlink()) and not Path(catalog).is_file():
        raise ValueError("invalid_catalog_path")


def _math_snapshot(config, readiness, catalog, output, now, runtime=None):
    _validate_catalog_path(catalog)
    original = catalog
    digest = None
    state = load_readiness(Path(readiness)) if _has_readiness(readiness) else None
    state = with_cooldowns(state, (runtime or {}).items(), now)
    if catalog and Path(catalog).is_file():
        catalog = _selector_catalog(catalog, output.parent)
        data = json.loads(Path(catalog).read_text(encoding="utf-8"))
        validate_catalog(data)
        if data.get("require_verified_math_profiles") and state is None:
            # Catalog data alone, including a forged verified_availability flag,
            # never counts as a live probe or operator verification.
            state = {"schema_version": 1, "updated_at": now, "profiles": {}, "quota_groups": {}}
        if state:
            snapshot = copy.deepcopy(data)
            apply_readiness(snapshot, state, now)
            write_json_atomic(output, snapshot)
            digest = sha256_file(output)
            # Keep cooling candidates in the pool for deferred dispatch.
            for profile, resolved in zip(data["profiles"], snapshot["profiles"]):
                profile["verified_availability"] = resolved["verified_availability"]
                availability = state["profiles"].get(profile["id"], {}).get("availability")
                if availability is not None:
                    profile["availability"] = availability
            pool_path = output.with_suffix(".pool.json")
            write_json_atomic(pool_path, data)
            catalog = str(pool_path)
    if not state:
        return {}, set(), {}, catalog, sha256_file(Path(catalog)) if catalog != original else None

    def deadlines(section):
        return {key: row["blocked_until"] for key, row in state[section].items()
                if (row.get("blocked_until") or 0) > now}

    disabled = {pid for pid, row in state["profiles"].items() if row.get("availability") in ("unavailable", "unknown")}
    return deadlines("quota_groups"), disabled, deadlines("profiles"), catalog, digest


def recommend_model(
    config: MathRunnerConfig,
    *,
    task_path: str,
    catalog_path: str,
    state_path: str,
    readiness_path: str | None = None,
    decision_file: str | None = None,
    live: bool = False,
    runtime_cooldowns: dict[str, int] | None = None,
    now: int | None = None,
) -> tuple[int, dict | None, str]:
    if live and decision_file:
        return 2, None, "--live-selector and --decision-file are mutually exclusive"
    argv = [
        config.python_bin,
        "-B",
        "-m",
        "model_selector.cli",
        "recommend",
        "--task",
        task_path,
        "--resolved-output", str(Path(task_path).parent / "selector-resolved-catalog.json"),
        "--catalog",
        catalog_path,
        "--state",
        state_path,
    ]
    if readiness_path:
        argv.extend(["--readiness", readiness_path])
    for group, until in (runtime_cooldowns or {}).items():
        argv.extend(["--cooling-group", group, str(until)])
    if now is not None and (readiness_path or runtime_cooldowns):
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
        from .readiness_schema import update_readiness as persist
        try:
            data = persist(Path(readiness_path), event=event, profile_id=profile_id,
                           quota_group=quota_group, blocked_until=blocked_until,
                           source_run_id=source_run_id, reason=reason, now=now)
        except TimeoutError as exc:
            if str(exc) == "readiness_lock_timeout":
                return 1, {"reason_codes": ["readiness_lock_timeout"]}, ""
            return 1, None, str(exc)
        except (ValueError, OSError) as exc:
            return 1, None, str(exc)
        return 0, data, ""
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
    raw_task_id: bool = False,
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
        "routing_intent": "math",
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
        json.dumps(fingerprint_source, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogateescape")
    ).hexdigest()[:12]
    stem = Path(target_file).stem.replace(" ", "_") or "typst"
    task_id = f"math-runner:{stem}:{fp}"
    return {
        "task_id": task_id if raw_task_id else escape_id_text(task_id),
        **task_body,
    }


def _reset_times(profiles, groups, by_profile):
    """A route recovers after both its profile and group cooldowns expire."""
    return sorted({max(groups.get(p.get("quota_group"), 0), by_profile.get(p["id"], 0))
                   for p in profiles if p.get("quota_group") in groups or p["id"] in by_profile})


def _selector_catalog(path, run_dir):
    """Adapt minimal legacy fields only. Selector owns pin and fallback eligibility."""
    catalog = json.loads(Path(path).read_text(encoding="utf-8"))
    if catalog.get("require_verified_math_profiles"):
        return path
    # Only the original unranked standalone format implied local shell access.
    legacy = all(not {"usage_rank", "latency_rank", "priority"}.intersection(p)
                 for p in catalog["profiles"])
    for index, entry in enumerate(catalog["profiles"] if legacy else []):
        entry.setdefault("environment", "local")
        entry.setdefault("effort", "default")
        entry.setdefault("quota_group", f"{entry['executor']}-default")
        entry.setdefault("tools", ["repository", "shell"])
        entry.setdefault("availability", "unknown" if entry.get("fallback_only") else "available")
        if entry["availability"] in ("blocked", "disabled"):
            entry["availability"] = "unavailable"
    catalog = normalize_legacy_ranks(catalog)
    validate_catalog(catalog)
    output = run_dir / "normalized-math-catalog.json"
    write_json_atomic(output, catalog)
    return str(output)


def load_math_readiness_snapshot(
    config, *, run_dir, catalog_path, readiness_path, now,
    effective_filename: str = "resolved-catalog.json",
):
    """Build the timer and eligibility views from one validated readiness read."""
    resolved_out = run_dir / effective_filename
    try:
        group_resets, disabled_by_state, profile_resets, _, digest = _math_snapshot(
            config, readiness_path, catalog_path, resolved_out, now)
        if digest is None:
            return None
        catalog = json.loads(resolved_out.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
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
    for pid in disabled_by_state:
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
        "resolved_catalog_sha": digest,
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


def _local_pin_pool(catalog, pin, floor, blocked):
    profiles = [p for p in catalog["profiles"]
            if p["environment"] == "local" and p["availability"] == "available"
            and (not catalog.get("require_verified_math_profiles") or p.get("verified_availability") is True)
            and p["capability_tier"] >= floor and p["quota_group"] not in blocked
            and (p["id"] == pin or not p.get("fallback_only"))
            and {"repository", "shell"}.issubset(p["tools"])]
    sort_candidates(profiles, {"routing_intent": "math", "preference": "quality"}, catalog)
    profiles.sort(key=lambda p: p["id"] != pin)
    return [project(p) for p in profiles]


def _protect_dispatch_inputs(run_dir, *sources):
    inputs = [Path(value) for value in sources if value]
    for name in ("selector-input.json", "selector-resolved-catalog.json", "resolved-catalog.json",
                 "resolved-catalog.pool.json", "normalized-math-catalog.json", "pinned-selector.sqlite3",
                 "dispatch-catalog.json", "dispatch-catalog.pool.json", "math-check-candidates.json",
                 "dispatch-resolved-catalog.json", "dispatch-resolved-catalog.pool.json"):
        output = run_dir / name
        if output.is_symlink() or paths_conflict(output, inputs):
            raise ValueError("selector_input_output_conflict")


def checked_math_candidates(config, run_dir, request, candidates, now, *, assignment=None, runtime=None, preferred=None, disabled_profiles=(), assigned_worker_ids=(), assigned_workers=()):
    """Recheck stored model identities, tools and readiness without a new model call."""
    path = request.get("catalog_path")
    runtime = {g: t for g, t in (runtime or {}).items() if t > now}
    if not candidates:
        return [], []
    if request.get("cli") or (not path and candidates != [DIRECT_CLI_DEFAULTS["codex"]]):
        return [c for c in candidates if c["quota_group"] not in runtime], _reset_times(candidates, runtime, {})
    if assignment is None and any(request.get(k) for k in ("profile_id", "decision_file", "live_selector")):
        # Pre-upgrade runs did not persist the authorized tier or fallback set.
        # Never infer permission to downgrade from today's catalog.
        return [], []
    readiness = request.get("readiness_path")
    try:
        _protect_dispatch_inputs(run_dir, path, readiness, request.get("decision_file"),
                                 request.get("selector_state_path") or config.default_selector_state,
                                 config.db_path, request.get("target_file"))
    except (ValueError, OSError, RuntimeError):
        return [], []
    try:
        _validate_catalog_path(path)
        if candidates == [DIRECT_CLI_DEFAULTS["codex"]] and (not path or not Path(path).exists()):
            resets, disabled, by_profile, _, _ = _math_snapshot(config, readiness, None, None, now, runtime)
            if candidates[0]["id"] in disabled:
                return [], []
            deadlines = _reset_times(candidates, resets, by_profile)
            return ([] if deadlines else candidates), deadlines
        if not Path(path).is_file():
            return [], []
        if assignment is None or "standalone_minimum_tier" in assignment:
            resets, disabled, by_profile, effective, _ = _math_snapshot(
                config, readiness, path, run_dir / "dispatch-catalog.json", now, runtime)
            catalog = json.loads(Path(effective).read_text(encoding="utf-8"))
            pin = request.get("profile_id")
            if pin:
                pool = _local_pin_pool(catalog, pin, assignment["standalone_minimum_tier"], set())
                authorized = {pin, *assignment["assigned_fallback_ids"]}
                recovered = [c for c in candidates if c in pool and c["id"] in authorized]
            else:
                fresh = _resolve_deterministic_catalog_candidates(
                    effective_catalog_path=effective, catalog_path=path,
                    readiness_disabled=disabled, blocked_groups=set(), group_resets={}, profile_resets={},
                    resolved_catalog_sha=None,
                )
                recovered = [c for c in candidates if c in fresh.get("candidates", [])]
            assigned_ids = set(assigned_worker_ids) | {c["id"] for c in candidates}
            outages = (set(disabled_profiles) | disabled) & assigned_ids
            if not pin:
                # fresh is evaluated with quota timers removed but all other
                # eligibility checks intact, including required tools.
                eligible = fresh.get("candidates", [])
                outages.update(assigned_ids - {p["id"] for p in eligible})
                outages.update(c["id"] for c in (*assigned_workers, *candidates) if c not in eligible)
            recovered = [c for c in recovered if c["id"] not in outages]
            recovered = math_retry_pool(recovered, catalog["profiles"], outages, pin)
            recovered = dispatch_order(recovered, catalog["profiles"], pin, preferred)
            return ([c for c in recovered if c["id"] not in by_profile and c["quota_group"] not in resets],
                    _reset_times(recovered, resets, by_profile))
        if request.get("profile_id"):
            path = _selector_catalog(path, run_dir)
            if not assignment.get("task", {}).get("requested_profile"):
                return [], []
        packet = run_dir / "math-check-candidates.json"
        write_json_atomic(packet, {
            "task": {"task_id": "math-dispatch", "goal": "Math", "environment": "local",
                     "required_tools": ["repository", "shell"], "routing_intent": "math"},
            "assessment": {}, **(assignment or {}), "preferred_worker": preferred,
            "candidates": candidates, "include_quota_resets": True, "runtime_cooldowns": runtime,
            "assigned_workers": list(assigned_workers),
            "disabled_profiles": list(disabled_profiles), "assigned_worker_ids": list(assigned_worker_ids),
        })
        argv = [config.python_bin, "-B", "-m", "model_selector.cli", "check-candidates",
                "--packet", str(packet), "--catalog", str(path), "--now", str(now),
                "--no-opengateway-pricing"]
        if _has_readiness(readiness):
            argv.extend(["--readiness", str(request["readiness_path"])])
        rc, result, _ = _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))
        return (result["candidates"], result.get("quota_resets", [])) if not rc and result else ([], [])
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.TimeoutExpired):
        return [], []


def _resolve_deterministic_catalog_candidates(
    *,
    effective_catalog_path: str | None,
    catalog_path: str | None,
    readiness_disabled: set[str],
    blocked_groups: set[str],
    group_resets: dict[str, int],
    profile_resets: dict[str, int],
    resolved_catalog_sha: str | None,
) -> dict:
    cat_source = effective_catalog_path or catalog_path
    if not cat_source:
        return {"status": "error", "error": "catalog_not_found"}
    try:
        catalog = json.loads(Path(cat_source).read_text(encoding="utf-8"))
        local = local_pool(catalog, tools=MATH_TOOLS, blocked=blocked_groups, disabled=readiness_disabled)
        if catalog.get("require_verified_math_profiles"):
            local = [p for p in local if p.get("verified_availability") is True]
        preferences = catalog.get("routing_preferences") or {}
        if "math" not in preferences and not catalog.get("require_verified_math_profiles"):
            preferences = dict(preferences, math=list(DEFAULT_MATH_PROFILE_ORDER))
        sort_candidates(local, {"routing_intent": "math", "preference": "quality"},
                        {"routing_preferences": preferences})
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"status": "error", "error": "invalid_math_catalog"}
    ordered_ids = [p["id"] for p in local]
    candidates, cooling = [], []
    for p in local:
        queue = cooling if p["quota_group"] in group_resets or p["id"] in profile_resets else candidates
        queue.append(project(p))

    deadlines = _reset_times(cooling, group_resets, profile_resets)
    if not candidates:
        if deadlines:
            return {
                "status": "paused_quota",
                "routing_mode": "catalog_default",
                "selector_task_id": None,
                "resolved_catalog_sha": resolved_catalog_sha,
                "resume_after": min(deadlines),
                "deferred_candidates": cooling,
            }
        return {"status": "error", "error": "no_available_profiles"}

    return {
        "status": "assigned",
        "routing_mode": "catalog_default",
        "selector_task_id": None,
        "resolved_catalog_sha": resolved_catalog_sha,
        "candidates": candidates,
        "quota_resets": deadlines,
        "deferred_candidates": cooling,
        "candidate_order": ordered_ids,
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
    runtime_cooldowns: dict[str, int] | None = None,
    now: int,
) -> dict:
    """Resolve ordered CLI/model candidates via direct `--cli`, `model-selector`, or catalog+readiness.

    Preserves whether the caller explicitly requested `--effort` via `explicit_effort` in assigned
    responses (and never mutates the caller's `routing_request`), while keeping each candidate's
    profile/default `effort` intact when `effort` is `None`.
    """
    if live_selector and decision_file:
        return {"status": "error", "error": "--live-selector and --decision-file are mutually exclusive"}
    explicit_effort = extract_explicit_effort({"effort": effort})
    # 1. Direct interactive CLI selection (`--cli codex|agy|opencode [--model ...]`)
    if cli:
        if cli not in DIRECT_CLI_DEFAULTS:
            return {"status": "error", "error": f"unsupported --cli {cli!r}"}
        base = dict(DIRECT_CLI_DEFAULTS[cli])
        chosen_model = model or base["model"]
        chosen_effort = explicit_effort or base["effort"]
        chosen_group = base["quota_group"]
        if cli == "opencode":
            provider = chosen_model.partition("/")[0]
            chosen_group = {"openai": "openai-api", "meta": "meta-api", "opengateway": "opengateway",
                            "google": "google-primary", "opencode": "opencode-free"}.get(provider, chosen_group)
        chosen_id = base["id"]
        if (chosen_model, chosen_effort) != (base["model"], base["effort"]):
            identity = json.dumps([cli, chosen_model, chosen_effort]).encode()
            chosen_id += "-" + hashlib.sha256(identity).hexdigest()[:24]

        # Match catalog profile metadata (id / quota_group) when model matches catalog
        if catalog_path and Path(catalog_path).is_file():
            try:
                cat = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
                for p in cat.get("profiles", []):
                    if p.get("executor") == cli and (
                        (model and p.get("model") == model) or (not model and p.get("model") == chosen_model)
                    ):
                        chosen_group = str(p.get("quota_group") or chosen_group)
                        if explicit_effort and explicit_effort != p.get("effort"):
                            continue
                        chosen_id = str(p.get("id") or chosen_id)
                        if not explicit_effort and p.get("effort"):
                            chosen_effort = str(p["effort"])
                        break
            except (OSError, ValueError):
                pass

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

    try:
        # Protect inputs before even the preliminary readiness snapshot is written.
        _protect_dispatch_inputs(run_dir, catalog_path, readiness_path, decision_file,
                                 selector_state_path or config.default_selector_state, config.db_path, target_file)
    except (ValueError, OSError, RuntimeError):
        return {"status": "error", "error": "selector_input_output_conflict"}
    if not catalog_path or not Path(catalog_path).is_file():
        return {"status": "error", "error": f"catalog_not_found:{catalog_path}"}
    try:
        group_resets, readiness_disabled, profile_resets, effective_catalog_path, resolved_catalog_sha = _math_snapshot(
            config, readiness_path, catalog_path, run_dir / "resolved-catalog.json", now, runtime_cooldowns)
        if profile_id:
            catalog = json.loads(Path(effective_catalog_path).read_text(encoding="utf-8"))
            validate_catalog(catalog)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.TimeoutExpired):
        return {"status": "error", "error": "invalid_readiness_or_catalog"}
    blocked_groups = set(blocked_quota_groups or [])

    if profile_id and any(p["id"] == profile_id and p["quota_group"] in blocked_groups
                          for p in catalog["profiles"]):
        return {"status": "error", "error": "no_available_profiles"}
    if (profile_id and not live_selector and not decision_file
            and effective_catalog_path and Path(effective_catalog_path).is_file()
            and not (config.model_selector_root / "src" / "model_selector").is_dir()):
        floor = next((p["capability_tier"] for p in catalog["profiles"] if p["id"] == profile_id), 0)
        pool = _local_pin_pool(catalog, profile_id, floor, blocked_groups)
        if not pool or pool[0]["id"] != profile_id:
            return {"status": "error", "error": f"profile_not_verified:{profile_id}"}
        pin_resets = _reset_times(pool[:1], group_resets, profile_resets)
        if pin_resets:
            return {"status": "paused_quota", "routing_mode": "selector",
                    "resolved_catalog_sha": resolved_catalog_sha, "resume_after": pin_resets[0]}
        return {"status": "assigned", "routing_mode": "selector", "selector_task_id": None,
                "resolved_catalog_sha": resolved_catalog_sha, "explicit_effort": explicit_effort,
                "dispatch_assignment": {"standalone_minimum_tier": floor, "assessment": {"minimum_tier": floor},
                                        "assigned_fallback_ids": [c["id"] for c in pool[1:]]},
                "candidates": [c for c in pool if not _reset_times([c], group_resets, profile_resets)],
                "deferred_candidates": [c for c in pool if _reset_times([c], group_resets, profile_resets)],
                "candidate_order": [c["id"] for c in pool], "quota_resets": _reset_times(pool, group_resets, profile_resets)}

    # 2. Live or decision-file `model-selector recommend`
    if live_selector or decision_file or profile_id:
        if not (config.model_selector_root / "src" / "model_selector").is_dir():
            return {"status": "error", "error": "selector_unavailable"}
        if not catalog_path or not Path(catalog_path).is_file():
            return {"status": "error", "error": f"catalog_not_found:{catalog_path}"}
        try:
            selector_catalog = _selector_catalog(catalog_path, run_dir) if profile_id else catalog_path
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            return {"status": "error", "error": "invalid_catalog"}
        sel_input = build_math_selector_input(
            target_file=target_file,
            scope=scope,
            has_authoring_prompt=has_authoring_prompt,
            requested_profile=profile_id,
            blocked_quota_groups=sorted(blocked_quota_groups or []),
            # The Selector normalizes the wire ID before binding it in SQLite.
            raw_task_id=True,
        )
        sel_input_path = run_dir / "selector-input.json"
        try:
            (run_dir / "selector-resolved-catalog.json").unlink(missing_ok=True)
            write_json_atomic(sel_input_path, sel_input)
        except (ValueError, OSError):
            return {"status": "error", "error": "selector_input_write_failed"}
        sel_state = selector_state_path or str(config.default_selector_state)
        if profile_id and not (selector_state_path or live_selector or decision_file):
            sel_state = str(run_dir / "pinned-selector.sqlite3")
        rc, sel_out, err = recommend_model(
            config,
            task_path=str(sel_input_path),
            catalog_path=selector_catalog,
            state_path=sel_state,
            readiness_path=readiness_path if _has_readiness(readiness_path) else None,
            runtime_cooldowns=runtime_cooldowns,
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
        if sel_out.get("status") == "assigned":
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
                    raw_cat = json.loads(Path(selector_catalog).read_text(encoding="utf-8"))
                    # Match the same catalog supplied to the selector, including
                    # the defaults it received for standalone legacy profiles,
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
        if sel_out.get("status") in ("assigned", "unavailable"):
            try:
                snapshot = run_dir / "selector-resolved-catalog.json"
                resolved_catalog_sha = sha256_file(snapshot)
                snapshot.replace(run_dir / "resolved-catalog.json")
            except OSError:
                return {"status": "error", "error": "selector_snapshot_unavailable"}
        s_status = sel_out.get("status")
        if s_status == "error":
            return {"status": "error", "error": "selector_error", "selector_raw": sel_out}
        selector_task_id = sel_out.get("task_id")
        deadlines = sel_out.get("quota_resets", [])
        if s_status == "assigned":
            assignment = {"task": {**sel_input, "task_id": selector_task_id},
                          "assessment": dict(sel_out.get("assessment") or {})}
            if profile_id:
                # The Selector authorized these specific non-paid peers when the
                # operator selected the primary. Preserve the original tier floor.
                if "minimum_tier" not in assignment["assessment"]:
                    return {"status": "error", "error": "missing_pinned_tier"}
                assignment["assigned_fallback_ids"] = [c["id"] for c in candidates[1:] + deferred]
            return {
                "status": "assigned",
                "routing_mode": "selector",
                "selector_task_id": selector_task_id,
                "resolved_catalog_sha": resolved_catalog_sha,
                "dispatch_assignment": assignment,
                "deferred_candidates": deferred,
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
            stored_review = any(str(code).startswith("stored_assignment_")
                                for code in sel_out.get("reason_codes", []))
            if live_selector and not decision_file and not profile_id and not stored_review:
                fallback = _resolve_deterministic_catalog_candidates(
                    effective_catalog_path=effective_catalog_path,
                    catalog_path=catalog_path,
                    readiness_disabled=readiness_disabled,
                    blocked_groups=blocked_groups,
                    group_resets=group_resets, profile_resets=profile_resets,
                    resolved_catalog_sha=resolved_catalog_sha,
                )
                if fallback["status"] == "assigned":
                    return {
                        **fallback,
                        "routing_mode": "selector_fallback",
                        "selector_task_id": selector_task_id,
                        "explicit_effort": explicit_effort,
                        "selector_raw": sel_out,
                        "selector_fallback_reason": s_status,
                    }
                if fallback["status"] == "paused_quota":
                    return {
                        **fallback,
                        "routing_mode": "selector_fallback",
                        "selector_task_id": selector_task_id,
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
                "selector_task_id": selector_task_id,
                "resolved_catalog_sha": resolved_catalog_sha,
                "selector_raw": sel_out,
            }
        if profile_id and s_status == "unavailable" and not deadlines:
            return {"status": "error", "error": f"profile_not_verified:{profile_id}", "selector_raw": sel_out}
        # Stored-assignment cooling and any other selector-reported
        # resume times must be honoured even when this snapshot has no
        # group timer of its own (e.g. profile-level timers).
        sel_resets = [r for r in (sel_out.get("quota_resets") or []) if type(r) is int and r > now]
        all_resets = sorted(set(group_resets.values()) | set(sel_resets))
        if all_resets:
            return {
                "status": "paused_quota",
                "routing_mode": "selector",
                "selector_task_id": selector_task_id,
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
        readiness_disabled=readiness_disabled,
        blocked_groups=blocked_groups,
        group_resets=group_resets, profile_resets=profile_resets,
        resolved_catalog_sha=resolved_catalog_sha,
    )
    if det.get("status") == "assigned":
        return {**det, "explicit_effort": explicit_effort}
    return det
