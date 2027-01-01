"""GUI design review strategy (`gui-design`)."""
import json
from pathlib import Path
import sys

from ..adapters import CliRequest
from ..capacity import workload
from ..config import RunnerConfig
from .common import load_verifier_profile
from .common import capture_review_diff, _matches_revision, gui_attempt_status
from .. import store
from ..design_skills import (
    MAX_DESIGN_SKILL_CHARS,
    MAX_DESIGN_SKILLS_TOTAL_CHARS,
    resolve_design_skill_docs,
)
from ..review_scope import VERIFIER_SCOPE_ACCEPTANCE, verifier_scope_required, verifier_task
from .gui import _reset_gui_artifacts, _IMAGE_EXTS, _is_fresh_artifact, _snapshot_gui_artifacts

def _pkg():
    return sys.modules[__package__]


def _resolve_design_skill_docs(
    repo_root: Path,
    canonical_root: Path,
    skill_refs: list[str],
) -> tuple[list[dict], list[str]]:
    """Resolve and read local design skill SKILL.md files with SHA-256 provenance."""
    return resolve_design_skill_docs(repo_root, canonical_root, skill_refs)


def _discover_existing_gui_screenshots(
    reports_dir: Path, *, run: dict | None = None, ctx: dict | None = None, exclude_role_token: str | None = None,
) -> list[str]:
    """Return only captures bound to the current candidate and verifier prompt scope."""
    if not isinstance(run, dict) or not isinstance(ctx, dict):
        return []
    return _pkg()._discover_scoped_gui_screenshots(
        reports_dir, run=run, ctx=ctx, exclude_role_token=exclude_role_token,
    )

def _current_attempt_reused_screenshots(reports_dir: Path, ctx: dict) -> list[str]:
    """Collect screenshots explicitly shared by the current verification attempt."""
    reports_resolved = reports_dir.resolve()
    base = (reports_dir / "gui-artifacts").resolve()
    found: list[str] = []
    role_bases: dict[str, Path] = {}

    def role_base(role: str) -> Path:
        safe_role = _pkg()._safe_gui_token(role)
        if safe_role not in role_bases:
            role_bases[safe_role] = base / safe_role
        return role_bases[safe_role]

    def add_ref(ref, role: str) -> None:
        if not isinstance(ref, str) or not ref.strip() or "://" in ref:
            return
        ref_s = ref.strip()
        if Path(ref_s).is_absolute():
            candidates = [Path(ref_s)]
            containment = base
        else:
            exact_role_base = role_base(role)
            candidates = [exact_role_base / ref_s]
            containment = exact_role_base
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
                if not resolved.is_relative_to(containment):
                    continue
                if (not resolved.is_file() or resolved.suffix.lower() not in _IMAGE_EXTS
                        or resolved.stat().st_size <= 0):
                    continue
            except (OSError, RuntimeError):
                continue
            value = str(resolved)
            if value not in found:
                found.append(value)
            return

    def add_rows(rows, role: str) -> None:
        if not isinstance(rows, list):
            return
        for row in rows:
            if isinstance(row, dict):
                evidence = row.get("evidence")
                if isinstance(evidence, list):
                    for ref in evidence:
                        add_ref(ref, role)

    def add_results_payload(payload, role: str) -> None:
        if isinstance(payload, dict):
            add_rows(payload.get("cases"), role)

    verification_results = ctx.get("verification_results")
    background_result = (
        verification_results.get("gui-background")
        if isinstance(verification_results, dict) else None
    )
    background_trusted = (
        not isinstance(background_result, dict)
        or background_result.get("verdict") == "pass"
    )

    if background_trusted:
        passed = ctx.get("gui_passed_cases")
        if isinstance(passed, dict):
            add_rows(list(passed.values()), "gui-background")

        background_results = ctx.get("gui_background_results_path")
        if isinstance(background_results, str) and background_results.strip():
            try:
                results_path = Path(background_results.strip()).resolve()
                if (results_path.is_relative_to(reports_resolved)
                        and results_path.is_file()):
                    add_results_payload(
                        json.loads(results_path.read_text(encoding="utf-8")),
                        "gui-background",
                    )
            except (OSError, ValueError, RuntimeError):
                pass

    if isinstance(verification_results, dict):
        for role, result in verification_results.items():
            if not isinstance(role, str):
                continue
            if not isinstance(result, dict) or result.get("verdict") != "pass":
                continue
            reported_role = result.get("role")
            if (isinstance(reported_role, str) and reported_role.strip()
                    and reported_role.strip() != role):
                continue
            for ref in result.get("evidence") or []:
                if not isinstance(ref, str) or not ref.strip().lower().endswith(".json"):
                    continue
                try:
                    path = Path(ref.strip()).resolve()
                    if not path.is_relative_to(reports_resolved) or not path.is_file():
                        continue
                    add_results_payload(
                        json.loads(path.read_text(encoding="utf-8")),
                        role,
                    )
                except (OSError, ValueError, RuntimeError):
                    continue

    return sorted(found)


def _fresh_gui_screenshots(reports_dir: Path, before: dict[str, tuple]) -> list[str]:
    raw_base = reports_dir / "gui-artifacts"
    if not raw_base.is_dir():
        return []
    base = raw_base.resolve()
    found: list[str] = []
    for p in sorted(base.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in _IMAGE_EXTS:
            continue
        try:
            resolved = p.resolve()
            if not resolved.is_relative_to(base):
                continue
            if resolved.stat().st_size <= 0:
                continue
        except (OSError, RuntimeError):
            continue
        if _is_fresh_artifact(before, p):
            found.append(str(resolved))
    return found


def _run_gui_design(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    run_id = run["run_id"]
    role = spec["role"]
    safe_role = _pkg().gui_backends.gui_role_token(role)
    task = verifier_task(ctx)
    repo_root = Path(run["repo_root"])
    canonical_root = Path(ctx.get("canonical_repo_root") or repo_root)
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = run_dir / "reports"
    logs_dir = run_dir / "logs"
    artifacts_dir = reports_dir / "gui-artifacts" / safe_role
    for d in (reports_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)

    report_path = reports_dir / ("gui-design-review.md" if role == "gui-design-reviewer"
                                 else f"gui-design-review-{safe_role}.md")

    try:
        profile = load_verifier_profile(config, repo_root, ctx)
    except (ValueError, OSError):
        profile = None
    gui_cfg = (profile or {}).get("gui_test") if isinstance((profile or {}).get("gui_test"), dict) else {}

    skill_refs = list(spec.get("design_skills") or gui_cfg.get("design_skills") or [])
    loaded_skills, missing_skills = _pkg()._resolve_design_skill_docs(repo_root, canonical_root, skill_refs)
    if missing_skills:
        report_path.write_text(
            "\n".join([
                "# GUI Design Review Report",
                "",
                "design_status=missing_skills",
                f"missing_skills={json.dumps(missing_skills, ensure_ascii=False)}",
                "verdict=blocked",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [f"design_skill_not_found:{', '.join(missing_skills)}"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:design_skills"],
            "next_action": "specify valid design skill names/paths or install missing skills",
        }
        ctx["verification_results"] = results
        return [], "done", None

    reused_screenshots = _pkg()._discover_existing_gui_screenshots(
        reports_dir, run=run, ctx=ctx, exclude_role_token=safe_role,
    )
    requested_backend = spec.get("backend") or gui_cfg.get("backend") or "auto"
    backend, readiness, fallback_note = _pkg().gui_backends.resolve_gui_backend(
        config,
        requested_backend=requested_backend,
        mode="background",
    )
    if backend is None and not reused_screenshots:
        report_path.write_text(
            "\n".join([
                "# GUI Design Review Report",
                "",
                "design_status=no_backend_or_screenshots",
                f"requested_backend={requested_backend}",
                f"reason={readiness.reason}",
                "verdict=blocked",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [f"gui_design_no_backend_or_screenshots:{readiness.reason}"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:visual_evidence"],
            "next_action": readiness.next_step or "provide gui-background screenshots or configure a GUI backend",
        }
        ctx["verification_results"] = results
        return [], "done", None

    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return [], "no_candidate", None

    step_name = f"verify:{role}"
    attempt = next_attempt_fn(conn, run_id, step_name)
    try:
        _reset_gui_artifacts(artifacts_dir)
    except OSError as exc:
        return _pkg()._blocked_plan_result(ctx, role, run, [f"gui_attempt_reset_failed:{exc}"])
    try:
        session = (
            backend.prepare_session(
                config,
                run_id=run_id,
                role=role,
                attempt=attempt,
                mode="background",
                run_dir=run_dir,
                artifacts_dir=artifacts_dir,
            )
            if backend is not None
            else None
        )
    except (OSError, ValueError) as exc:
        return _pkg()._blocked_plan_result(ctx, role, run, [f"gui_session_prepare_failed:{exc}"])

    isolated_env_cfg = gui_cfg.get("isolated_env") if isinstance(gui_cfg.get("isolated_env"), dict) else {}
    env_pairs: list[tuple[str, str]] = list(session.env_overrides) if session is not None else [("OMB_GUI_ARTIFACTS_DIR", str(artifacts_dir))]
    for k, v in isolated_env_cfg.items():
        env_pairs.append((str(k), str(v)))
    if ctx.get("deliver_mode"):
        from .. import deliver
        env_pairs.extend(deliver.masked_subprocess_env_overrides(config.state_dir).items())

    diff_bundle = capture_review_diff(config, run, ctx, {"role": role, "use_jscpd": False}, run_dir)
    if diff_bundle is None:
        return [], "done", None
    changed_files = diff_bundle["changed_files"]
    launch_cmd = spec.get("launch_cmd") or gui_cfg.get("launch_cmd")

    prompt_lines = [
        f"You are the independent GUI & Visual Design Reviewer (`{role}`) running inside `omb-runner`.",
        "",
        "## Strict Rules",
        "1. NEVER modify, create, or delete any file inside the git repository. Repo immutability is verified via SHA-256 snapshot.",
        "2. Distinguish objective design-rule violations (BLOCKER / SHOULD_FIX: broken hierarchy, overlapping/clipped layout, unreadable contrast, broken empty/loading/error/focus states, jarring/broken motion) from subjective taste (NIT).",
        "3. Visually inspect ACTUAL rendered screenshots (reused artifacts below and/or new non-intrusive background captures). NEVER claim visual design passes from reading code alone.",
        "4. Visual design approval does NOT imply functional interaction pass; keep scope strictly on UI/UX/visual/motion quality.",
        "",
        "## Target Task & Revision",
        f"- Task ID: {task.get('task_id')}",
        f"- Title: {task.get('title')}",
        f"- Goal: {task.get('goal')}",
        f"- Revision SHA: {run['current_sha']}",
        f"- Changed files ({len(changed_files)}): {', '.join(_pkg().escape_paths(changed_files[:30])) or '(working tree snapshot)'}",
    ]
    if verifier_scope_required(ctx):
        prompt_lines.extend(["", "## Merge Review Scope", VERIFIER_SCOPE_ACCEPTANCE])
    if launch_cmd:
        prompt_lines.extend(["", "## Isolated Launch Command (if additional state captures are needed)", f"- `{launch_cmd}`"])

    if reused_screenshots:
        prompt_lines.extend([
            "",
            f"## Reused Screenshots from Earlier GUI Verification ({len(reused_screenshots)})",
            "Inspect these actual captured screenshots first before launching any extra captures:",
            *[f"- `{p}`" for p in reused_screenshots[:30]],
        ])

    if session is not None and backend is not None:
        prompt_lines.extend(["", "## Non-Intrusive Background Capture Tooling", backend.build_tool_instructions(session, artifacts_dir=artifacts_dir)])

    if loaded_skills:
        prompt_lines.extend(["", "## Authoritative Local Design Skills (Injected Verbatim)"])
        for sk in loaded_skills:
            trunc_note = " (truncated; read full file at path if needed)" if sk["truncated"] else ""
            prompt_lines.extend([
                f"### Skill `{sk['name']}` — `{sk['path']}` (sha256: `{sk['sha256'][:16]}`){trunc_note}",
                sk["excerpt"],
                "",
            ])
    else:
        prompt_lines.extend([
            "",
            "## Design Review Criteria",
            "- No specific design skill was pinned; evaluate visual hierarchy, typography, spacing/alignment, contrast/legibility, light/dark consistency, responsive layout, and interactive states objectively.",
        ])

    prompt_lines.extend([
        "",
        "## Required Final Output",
        "Return ONLY one valid JSON object matching this exact schema (prefix each finding with `BLOCKER:`, `SHOULD_FIX:`, or `NIT:`; set `verdict: \"fail\"` if any `BLOCKER` exists):",
        _pkg()._verifier_schema_hint(),
    ])
    prompt = "\n".join(prompt_lines)

    before_snap = _pkg()._snapshot_worktree_files(repo_root)
    artifacts_before = _pkg()._snapshot_gui_screenshots(artifacts_dir)
    started_at = int(now_fn())
    res = _pkg().run_cli(
        CliRequest(
            workload=workload(run),
            run_id=run_id,
            step_name=step_name,
            repo_root=str(repo_root),
            executor=cand["executor"],
            model=cand["model"],
            effort=cand.get("effort"),
            prompt=prompt,
            resume_session_id=None,
            output_schema_path=str(config.verifier_schema_path),
            timeout_sec=config.default_gui_timeout_sec,
            read_only=False,
            log_dir=str(logs_dir),
            attempt=attempt,
            result_kind="verifier",
            require_final_report=True,
            quota_group=cand.get("quota_group"),
            env_overrides=tuple(env_pairs),
        ),
        config,
    )
    finished_at = int(now_fn())
    after_snap = _pkg()._snapshot_worktree_files(repo_root)
    attempt_records = [_pkg()._make_attempt_record(step_name, attempt, cand, started_at, finished_at, res)]

    modified_repo_paths, retry = gui_attempt_status(
        config, run_id, ctx, role, cand, res, finished_at, before_snap, after_snap)
    if retry:
        return attempt_records, "retry", None

    if res.status != "ok" or not _matches_revision(res.structured_output, run, ctx):
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [(res.error_detail or res.status) if res.status != "ok" else "checked_sha_mismatch"],
            "checked_sha": run["current_sha"],
            "evidence": [p for p in (res.stdout_log_path, res.stderr_log_path) if p],
            "unverified_items": [role],
            "next_action": "inspect GUI design reviewer CLI logs",
        }
        if modified_repo_paths:
            results[role]["verdict"] = "unverified"
            results[role]["findings"].append(f"gui_design_reviewer_modified_repo:{', '.join(_pkg().escape_paths(modified_repo_paths[:20]))}")
            results[role]["unverified_items"].append(f"{role}:repo_immutability")
        ctx["verification_results"] = results
        return attempt_records, "done", None

    out = dict(res.structured_output)
    findings = list(out.get("findings") or [])
    unverified_items = list(out.get("unverified_items") or [])
    evidence = list(out.get("evidence") or [])
    final_verdict = out.get("verdict", "unverified")

    hard_unverified = False
    if modified_repo_paths:
        hard_unverified = True
        findings.append(f"gui_design_reviewer_modified_repo:{', '.join(_pkg().escape_paths(modified_repo_paths[:20]))}")
        unverified_items.append(f"{role}:repo_immutability")

    trace_audit = backend.audit_trace(session) if (backend is not None and session is not None) else None
    if trace_audit and trace_audit.policy_violations:
        hard_unverified = True
        for viol in trace_audit.policy_violations:
            findings.append(f"gui_policy_violation:{viol}")
        unverified_items.append(f"{role}:policy_violation")

    new_screenshots = []
    if not hard_unverified:
        try:
            new_screenshots = _pkg()._changed_gui_screenshots(artifacts_dir, artifacts_before)
            _pkg()._write_gui_capture_manifest(artifacts_dir, run, ctx, new_screenshots)
        except OSError as exc:
            hard_unverified = True
            findings.append(f"gui_capture_manifest_failed:{exc}")
            unverified_items.append(f"{role}:capture_manifest")
    if (
        not reused_screenshots
        and not new_screenshots
        and (trace_audit is None or trace_audit.total_calls == 0)
        and final_verdict == "pass"
    ):
        hard_unverified = True
        findings.append("gui_design_no_visual_evidence: verifier claimed pass with zero screenshots and zero GUI calls")
        unverified_items.append(f"{role}:no_visual_evidence")

    if hard_unverified:
        final_verdict = "unverified"

    for ev_path in (
        report_path,
        session.audit_log_path if (session is not None and session.audit_log_path.is_file()) else None,
    ):
        if ev_path is not None and str(ev_path) not in evidence:
            evidence.append(str(ev_path))

    report_lines = [
        "# GUI Design Review Report",
        "",
        "design_status=complete",
        f"role={role}",
        f"backend={backend.name if backend is not None else 'reused-only'}",
        f"backend_fallback={fallback_note or 'none'}",
        f"task_id={run['task_id']}",
        f"revision={run['current_sha']}",
        f"repo_immutability={'verified' if not modified_repo_paths else 'violated'}",
        f"reused_screenshots_count={len(reused_screenshots)}",
        f"total_screenshots_count={len(set(reused_screenshots) | set(new_screenshots))}",
        f"trace_total_calls={trace_audit.total_calls if trace_audit else 0}",
        f"verdict={final_verdict}",
        "",
        "## Injected Design Skills",
        *(
            [f"- `{sk['name']}`: `{sk['path']}` (sha256=`{sk['sha256']}`)" for sk in loaded_skills]
            or ["- (none specified)"]
        ),
        "",
        "## Findings",
        *([f"- {f}" for f in findings] or ["- (none)"]),
    ]
    if unverified_items:
        report_lines.extend(["", "## Unverified Items", *[f"- {u}" for u in unverified_items]])
    report_path.write_text(_pkg().escape_nonutf8_text("\n".join(report_lines) + "\n"), encoding="utf-8")

    results = dict(ctx.get("verification_results") or {})
    results[role] = {
        "role": role,
        "verdict": final_verdict,
        "findings": findings,
        "checked_sha": out.get("checked_sha") or run["current_sha"],
        "evidence": evidence,
        "unverified_items": unverified_items,
        "next_action": out.get("next_action") or ("address GUI design BLOCKER findings and re-run" if final_verdict != "pass" else None),
        "design_skills": [{"name": sk["name"], "path": sk["path"], "sha256": sk["sha256"]} for sk in loaded_skills],
    }
    ctx["verification_results"] = results
    return attempt_records, "done", None
