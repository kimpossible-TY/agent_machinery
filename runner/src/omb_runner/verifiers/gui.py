"""GUI verification strategies (`gui-background`, `gui-live`, `gui-external`)."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys

from ..adapters import CliRequest
from ..capacity import workload
from ..config import RunnerConfig
from .. import gui_backends, store

def _pkg():
    return sys.modules[__package__]

def _run_gui_external(
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    role = spec["role"]
    if ctx.get("merge_candidate") and spec.get("required", True):
        # Only the independent, base-scoped check can satisfy an external merge role.
        check = ctx.get("merge_gui", {}).get(role)
        if check and check.get("verdict") == "pass":
            ctx["verification_results"][role] = check
            return [], "done", None
        return [], "paused_approval", "awaiting_external_gui_verification"
    ap = ctx.get("acceptance_plan_path")
    ar = ctx.get("acceptance_results_path")

    if ap and ar and Path(ap).is_file() and Path(ar).is_file():
        rev_ok = False
        try:
            ar_data = json.loads(Path(ar).read_text(encoding="utf-8"))
            rev_ok = isinstance(ar_data, dict) and ar_data.get("revision") == run["current_sha"]
        except ValueError:
            rev_ok = False
        rc_ac, ac_out, _ = _pkg().integrations.acceptance_check(config, ap, ar)
        if rc_ac == 0 and rev_ok:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "pass",
                "findings": [],
                "checked_sha": run["current_sha"],
                "evidence": [str(ar)],
                "unverified_items": [],
                "next_action": None,
            }
            ctx["verification_results"] = results
            return [], "done", None

        if ctx.get("gui_results_submitted"):
            reason = "acceptance_results_revision_mismatch" if not rev_ok else "acceptance_check_failed"
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "fail",
                "findings": [reason],
                "checked_sha": run["current_sha"],
                "evidence": [str(ar)],
                "unverified_items": [role],
                "next_action": "fix failed GUI cases and re-verify on current revision",
            }
            ctx["verification_results"] = results
            return [], "done", None

    reports_dir = config.state_dir / "runs" / run["run_id"] / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    handoff_file = reports_dir / "gui-handoff.json"
    handoff_file.write_text(
        json.dumps(
            {
                "run_id": run["run_id"],
                "task_id": run["task_id"],
                "repo_root": run["repo_root"],
                "current_sha": run["current_sha"],
                "role": role,
                "resources": spec.get("resources", []),
                "acceptance_plan_path": ap,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return [], "paused_approval", "awaiting_external_gui_verification"

def _safe_gui_token(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-")
    return cleaned[:48] or "gui"

def _resolve_gui_plan_source(repo_root: Path, ctx: dict, spec: dict, gui_cfg: dict) -> Path | None:
    raw = ctx.get("acceptance_plan_path") or spec.get("acceptance_plan_path") or gui_cfg.get("acceptance_plan_path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = Path(raw.strip())
    if p.is_absolute():
        return p.resolve()
    rp = PurePosixPath(raw.strip())
    if ".." in rp.parts:
        return None
    return (repo_root / rp).resolve()


DEFAULT_GUI_OWNER = "omb-runner-gui"


def _prepare_bound_acceptance_plan(
    config: RunnerConfig,
    *,
    plan_src: Path,
    run: dict,
    default_owner: str,
    artifact_id: str | None,
    reports_dir: Path,
) -> tuple[Path | None, dict | None, dict[str, str], str | None]:
    """Load and bind an acceptance plan to `current_sha` + `artifact_id`, returning contract hashes."""
    if not plan_src.is_file():
        return None, None, {}, f"acceptance_plan_not_found:{plan_src}"
    try:
        raw_plan = json.loads(plan_src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, None, {}, f"acceptance_plan_invalid_json:{exc}"
    if not isinstance(raw_plan, dict):
        return None, None, {}, "acceptance_plan_not_object"

    bound_plan = json.loads(json.dumps(raw_plan))
    needs_rewrite = False
    cur_sha = run["current_sha"]

    if bound_plan.get("stage") == "design":
        bound_plan["stage"] = "bound"
        needs_rewrite = True
    if bound_plan.get("revision") != cur_sha:
        bound_plan["revision"] = cur_sha
        needs_rewrite = True

    effective_artifact = artifact_id or bound_plan.get("artifact_id")
    if not effective_artifact:
        if bound_plan.get("target_surface") == "files":
            effective_artifact = f"git:{cur_sha}"
        else:
            effective_artifact = "sha256:" + hashlib.sha256(f"{run['repo_root']}:{cur_sha}".encode("utf-8")).hexdigest()
    if bound_plan.get("artifact_id") != effective_artifact:
        bound_plan["artifact_id"] = effective_artifact
        needs_rewrite = True

    for case in bound_plan.get("cases") or []:
        if isinstance(case, dict) and not (isinstance(case.get("owner"), str) and case["owner"].strip()):
            case["owner"] = default_owner
            needs_rewrite = True

    if needs_rewrite:
        effective_path = reports_dir / "gui-bound-acceptance-plan.json"
        effective_path.write_text(json.dumps(bound_plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        effective_path = plan_src

    rc_ac, ac_out, ac_err = _pkg().integrations.acceptance_check(config, str(effective_path))
    if rc_ac != 0 or not isinstance(ac_out, dict) or ac_out.get("status") != "ok":
        return effective_path, bound_plan, {}, f"acceptance_plan_check_failed:{(ac_out or {}).get('result') or ac_err[:300]}"
    contracts = (ac_out.get("result") or {}).get("case_contract_sha256") or {}
    if not isinstance(contracts, dict):
        contracts = {}
    return effective_path, bound_plan, {str(k): str(v) for k, v in contracts.items()}, None

_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")


def _path_signature(path: Path) -> tuple | None:
    try:
        if not path.is_file():
            return None
        st = path.stat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, digest)


def _snapshot_files(root: Path) -> dict[str, tuple]:
    snapshot: dict[str, tuple] = {}
    if not root.is_dir():
        return snapshot
    try:
        candidates = sorted(root.rglob("*"))
    except OSError:
        return snapshot
    for path in candidates:
        try:
            if not path.is_file():
                continue
            resolved = str(path.resolve())
        except OSError:
            continue
        signature = _path_signature(path)
        if signature is not None:
            snapshot[resolved] = signature
    return snapshot


def _snapshot_gui_artifacts(reports_dir: Path) -> dict[str, tuple]:
    return _snapshot_files(reports_dir / "gui-artifacts")


def _is_fresh_artifact(before: dict[str, tuple], path: Path) -> bool:
    try:
        resolved = str(path.resolve())
    except OSError:
        return False
    signature = _path_signature(path)
    return signature is not None and before.get(resolved) != signature


def _set_aside_previous_output(path: Path, attempt: int) -> Path | None:
    """Move an older attempt's canonical output aside without deleting it."""
    if not path.is_file():
        return None
    target = path.with_name(f"{path.stem}.attempt-{attempt}.previous{path.suffix}")
    serial = 1
    while target.exists():
        target = path.with_name(f"{path.stem}.attempt-{attempt}.previous-{serial}{path.suffix}")
        serial += 1
    path.rename(target)
    return target


def _resolve_local_gui_evidence(ref: str, artifacts_dir: Path) -> tuple[Path | None, str | None]:
    """Resolve a local evidence reference inside `artifacts_dir`.

    Returns `(None, None)` for non-file references, `(None, reason)` for
    malformed or escaping local references, and `(resolved, None)` otherwise.
    """
    if "://" in ref:
        return None, None
    try:
        candidate = Path(ref)
        if not candidate.is_absolute():
            candidate = artifacts_dir / candidate
        root = artifacts_dir.resolve()
        resolved = candidate.resolve()
    except (OSError, ValueError):
        return None, "invalid"
    if not resolved.is_relative_to(root):
        return None, "outside"
    return resolved, None


def _verify_fresh_gui_evidence_files(
    cases: list[dict],
    artifacts_dir: Path,
    before: dict[str, tuple],
) -> list[str]:
    """Reject local evidence references that predate this verifier attempt."""
    errors: list[str] = []
    for row in cases:
        if not isinstance(row, dict) or row.get("status") != "passed":
            continue
        cid = str(row.get("id") or "unknown")
        ev_list = row.get("evidence")
        if not isinstance(ev_list, list):
            continue
        for ref in ev_list:
            if not isinstance(ref, str) or not ref.strip():
                continue
            ref_s = ref.strip()
            path, _ = _resolve_local_gui_evidence(ref_s, artifacts_dir)
            if path is None:
                continue
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            if not _is_fresh_artifact(before, path):
                errors.append(f"stale_gui_evidence_file:{cid}:{ref_s}")
    return errors


def capture_digest(rows, artifacts_dir):
    """Bind GUI screenshots and non-GUI evidence files to the verified results."""
    digest = hashlib.sha256()
    for row in rows:
        if not isinstance(row, dict) or row.get("status") != "passed":
            continue
        needs_image = row.get("mode") not in ("automated_test", "code_review", "document_review")
        ev_list = row.get("evidence")
        if not isinstance(ev_list, list):
            return None
        found = False
        for ref in ev_list:
            if not isinstance(ref, str) or not ref.strip():
                return None
            ref_s = ref.strip()
            if "://" in ref_s:
                continue
            if needs_image and Path(ref_s).suffix.lower() not in _IMAGE_EXTS:
                continue
            path, rejection = _resolve_local_gui_evidence(ref_s, artifacts_dir)
            if path is None:
                if rejection is None:
                    continue
                return None
            try:
                if not path.is_file() or path.stat().st_size <= 0:
                    return None
                digest.update(hashlib.sha256(path.read_bytes()).digest())
            except (OSError, ValueError):
                return None
            found = True
        if not found:
            return None
    return digest.hexdigest()


def _verify_gui_evidence_files(cases: list[dict], artifacts_dir: Path) -> list[str]:
    """Ensure local evidence references cited by passed cases exist, are readable, and stay contained."""
    errors: list[str] = []
    for row in cases:
        if not isinstance(row, dict) or row.get("status") != "passed":
            continue
        cid = str(row.get("id") or "unknown")
        ev_list = row.get("evidence")
        if not isinstance(ev_list, list):
            errors.append(f"invalid_gui_evidence_file:{cid}:evidence")
            continue
        for ref in ev_list:
            if not isinstance(ref, str) or not ref.strip():
                errors.append(f"invalid_gui_evidence_file:{cid}:{ref!r}")
                continue
            ref_s = ref.strip()
            path, rejection = _resolve_local_gui_evidence(ref_s, artifacts_dir)
            if path is None:
                if rejection is None:
                    continue
                if rejection == "outside":
                    errors.append(f"outside_gui_evidence_file:{cid}:{ref_s}")
                else:
                    errors.append(f"unreadable_gui_evidence_file:{cid}:{ref_s}")
                continue
            try:
                if not path.is_file():
                    errors.append(f"missing_gui_evidence_file:{cid}:{ref_s}")
                    continue
                if path.stat().st_size <= 0:
                    errors.append(f"empty_gui_evidence_file:{cid}:{ref_s}")
                    continue
                with path.open("rb") as stream:
                    stream.read(1)
            except (OSError, ValueError):
                errors.append(f"unreadable_gui_evidence_file:{cid}:{ref_s}")
    return errors

def _merge_acceptance_results(
    bound_plan: dict,
    passed_background_cases: dict[str, dict],
    tier_results: dict | None,
    *,
    current_sha: str,
    artifact_id: str,
) -> dict:
    """Merge already-passed background cases with newly executed live cases into a unified results payload."""
    merged_by_id: dict[str, dict] = {}
    for cid, row in (passed_background_cases or {}).items():
        if isinstance(row, dict):
            merged_by_id[str(cid)] = dict(row)
    if isinstance(tier_results, dict):
        for row in tier_results.get("cases") or []:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                merged_by_id[row["id"]] = dict(row)

    ordered: list[dict] = []
    seen: set[str] = set()
    for pcase in bound_plan.get("cases") or []:
        if isinstance(pcase, dict) and isinstance(pcase.get("id"), str):
            cid = pcase["id"]
            if cid in merged_by_id:
                ordered.append(merged_by_id[cid])
                seen.add(cid)
    for cid, row in merged_by_id.items():
        if cid not in seen:
            ordered.append(row)

    return {
        "schema_version": bound_plan.get("schema_version", 1),
        "project_id": bound_plan.get("project_id"),
        "plan_id": bound_plan.get("plan_id"),
        "task_id": bound_plan.get("task_id"),
        "revision": current_sha,
        "artifact_id": artifact_id,
        "cases": ordered,
    }

def _build_gui_verifier_prompt(
    *,
    task: dict,
    run: dict,
    role: str,
    mode: str,
    backend_instructions: str,
    changed_files: list[str],
    artifacts_dir: Path,
    results_output_path: Path,
    bound_plan_path: Path | None,
    bound_plan: dict | None,
    contracts: dict[str, str],
    artifact_id: str | None,
    launch_cmd: str | None,
    target_case_ids: list[str] | None,
    already_passed_case_ids: list[str],
) -> str:
    lines = [
        f"You are the independent GUI Verifier (`{role}`, mode=`{mode}`) running inside `omb-runner`.",
        "",
        "## Strict Rules",
        "1. NEVER modify, create, or delete any file inside the git repository. Repo immutability is verified via SHA-256 snapshot.",
        "2. Do NOT fabricate passes from reading source code. Actually launch/observe/interact with the target UI using the configured GUI CLI on PATH.",
        "3. Capture screenshots into the designated artifacts directory and inspect them before claiming any UI/visual case passes.",
        "4. Report failed/blocked/unverified cases honestly with concrete observations and evidence paths.",
        "",
        "## Target Task & Revision",
        f"- Task ID: {task.get('task_id')}",
        f"- Title: {task.get('title')}",
        f"- Goal: {task.get('goal')}",
        f"- Revision SHA: {run['current_sha']}",
        f"- Artifact ID: {artifact_id or '(not specified)'}",
        f"- Changed files ({len(changed_files)}): {', '.join(changed_files[:30]) or '(working tree snapshot)'}",
        "- Acceptance criteria:",
    ]
    for item in task.get("acceptance") or []:
        lines.append(f"  - {item}")
    if launch_cmd:
        lines.extend(["", "## Isolated Launch Command", f"- `{launch_cmd}`"])

    lines.extend(["", "## Tool & Policy Constraints", backend_instructions])

    if bound_plan_path and bound_plan:
        lines.extend([
            "",
            "## Bound Acceptance Plan",
            f"- Bound plan JSON path: `{bound_plan_path}`",
            f"- Write your acceptance results JSON to: `{results_output_path}`",
            f"- Required top-level fields: schema_version={bound_plan.get('schema_version', 1)}, project_id={bound_plan.get('project_id')!r}, plan_id={bound_plan.get('plan_id')!r}, task_id={bound_plan.get('task_id')!r}, revision={run['current_sha']!r}, artifact_id={bound_plan.get('artifact_id')!r}",
        ])
        if already_passed_case_ids:
            lines.append(f"- Cases already PASSED in `gui-background` (do NOT re-run unless needed): {', '.join(already_passed_case_ids)}")
        if target_case_ids is not None:
            lines.append(f"- Cases YOU MUST verify in this `{mode}` pass: {', '.join(target_case_ids)}")
        lines.append("- Exact `contract_sha256` per case (copy verbatim into each `passed` case row):")
        for pcase in bound_plan.get("cases") or []:
            if not isinstance(pcase, dict):
                continue
            cid = str(pcase.get("id") or "")
            if target_case_ids is not None and cid not in target_case_ids:
                continue
            lines.append(
                f"  - `{cid}` (owner={pcase.get('owner')!r}, mode={pcase.get('mode')!r}, required={pcase.get('required', True)}, contract_sha256={contracts.get(cid, '')!r})"
            )
            lines.append(f"    steps: {json.dumps(pcase.get('steps') or [], ensure_ascii=False)}")
            lines.append(f"    expected: {json.dumps(pcase.get('expected') or [], ensure_ascii=False)}")
        lines.extend([
            "- Every `passed` case row MUST include: `id`, `owner`, `mode`, `revision`, `artifact_id`, `status: \"passed\"`, `assignment_ref`, `result_ref`, `observed_at` (ISO-8601 with timezone), `observed`, `evidence` (non-empty list of screenshot/log paths inside `" + str(artifacts_dir) + "`), `contract_sha256`.",
            "- Every non-passed case row (`failed`, `blocked`, `unverified`, `not_run`) MUST include `blocker: {\"reason\": \"...\", \"owner\": \"...\", \"next_action\": \"...\"}`.",
        ])
    else:
        lines.extend([
            "",
            "## Ad-hoc GUI Verification Output",
            f"- Save screenshots and logs inside `{artifacts_dir}`.",
            f"- Return your findings, observed evidence paths, and verdict in the structured verifier JSON.",
        ])

    lines.extend([
        "",
        "## Required Final Output",
        "Return ONLY one valid JSON object matching this exact schema:",
        _pkg()._verifier_schema_hint(),
    ])
    return "\n".join(lines)

def reuse_background_cases(ctx, spec):
    return (spec.get("strategy") == "gui-live" and spec.get("only_unresolved", True)
            and not (ctx.get("merge_candidate") and spec.get("required", True)))


def skip_live_after_background(ctx, spec):
    return (reuse_background_cases(ctx, spec) and ctx.get("gui_background_completed")
            and not ctx.get("gui_deferred_cases"))


def _run_gui_verify(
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
    strategy = spec["strategy"]
    mode = "background" if strategy == "gui-background" else "live"
    safe_role = _pkg()._safe_gui_token(role)
    task = ctx["task_snapshot"]
    repo_root = Path(run["repo_root"])
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = run_dir / "reports"
    logs_dir = run_dir / "logs"
    artifacts_dir = reports_dir / "gui-artifacts" / safe_role
    for d in (reports_dir, logs_dir, artifacts_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)

    report_path = reports_dir / f"gui-{safe_role}-report.md"
    tier_results_path = reports_dir / f"gui-{safe_role}-acceptance-results.json"
    unified_results_path = reports_dir / "acceptance-results.json"

    try:
        profile = _pkg().repo_profile.load_run_profile(config, repo_root, ctx)
    except (ValueError, OSError):
        profile = None
    gui_cfg = (profile or {}).get("gui_test") if isinstance((profile or {}).get("gui_test"), dict) else {}

    # Tier 2 auto-skip: if Tier 1 (`gui-background`) already found a product failure, skip live screen interruption so FIX_LOOP/GATING runs immediately.
    if mode == "live" and ctx.get("gui_background_failed"):
        report_path.write_text(
            "\n".join([
                "# GUI Live Verification Report",
                "",
                "gui_status=skipped_background_failed",
                f"task_id={run['task_id']}",
                f"revision={run['current_sha']}",
                "verdict=unverified",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": ["gui_live_skipped_due_to_gui_background_failure"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:skipped_background_failed"],
            "next_action": "fix failed gui-background cases before running gui-live",
        }
        ctx["verification_results"] = results
        return [], "done", None

    # Tier 2 auto-skip: if Tier 1 (`gui-background`) already passed every required case, skip live screen interruption.
    if skip_live_after_background(ctx, spec):
        bg_res = ctx.get("gui_background_results_path")
        report_path.write_text(
            "\n".join([
                "# GUI Live Verification Report",
                "",
                "gui_status=skipped_all_passed_in_background",
                f"task_id={run['task_id']}",
                f"revision={run['current_sha']}",
                "verdict=pass",
                f"background_results={bg_res or 'none'}",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        ev = [str(report_path)]
        if bg_res:
            ev.append(str(bg_res))
        results[role] = {
            "role": role,
            "verdict": "pass",
            "findings": [],
            "checked_sha": run["current_sha"],
            "evidence": ev,
            "unverified_items": [],
            "next_action": None,
        }
        ctx["verification_results"] = results
        return [], "done", None

    requested_backend = spec.get("backend") or gui_cfg.get("backend") or ("auto" if mode == "background" else "agent-desktop")
    plan_src = _pkg()._resolve_gui_plan_source(repo_root, ctx, spec, gui_cfg)

    # Explicit operator approval gate before acquiring live foreground OS focus.
    if mode == "live" and not ctx.get("live_gui_authorized"):
        handoff_file = reports_dir / "gui-live-handoff.json"
        handoff_file.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "task_id": run["task_id"],
                    "repo_root": run["repo_root"],
                    "current_sha": run["current_sha"],
                    "role": role,
                    "backend": requested_backend,
                    "resources": spec.get("resources", []),
                    "acceptance_plan_path": str(plan_src) if plan_src else None,
                    "deferred_cases": list(ctx.get("gui_deferred_cases") or []),
                    "passed_background_cases": sorted((ctx.get("gui_passed_cases") or {}).keys()),
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        return [], "paused_approval", "awaiting_live_gui_authorization"

    backend, readiness, fallback_note = _pkg().gui_backends.resolve_gui_backend(
        config,
        requested_backend=requested_backend,
        mode=mode,
    )
    if backend is None:
        report_path.write_text(
            "\n".join([
                f"# GUI Verification Report ({mode})",
                "",
                "gui_status=backend_not_ready",
                f"requested_backend={requested_backend}",
                f"reason={readiness.reason}",
                f"next_step={readiness.next_step or 'none'}",
                f"details={json.dumps(readiness.details, ensure_ascii=False)}",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [f"gui_backend_not_ready:{readiness.reason}"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:backend_readiness"],
            "next_action": readiness.next_step or "install/grant permissions for the requested GUI backend",
        }
        ctx["verification_results"] = results
        return [], "done", None

    # Optional build step (skipped if already built on this exact revision)
    build_cmd = spec.get("build_cmd") or gui_cfg.get("build_cmd")
    build_log_path: Path | None = None
    if build_cmd and ctx.get("gui_built_sha") != run["current_sha"]:
        build_log_path = logs_dir / f"gui-{safe_role}-build.log"
        b_code, b_timeout = _pkg().integrations.run_verification_command(
            build_cmd,
            repo_root=str(repo_root),
            log_path=build_log_path,
            timeout_sec=config.default_gui_timeout_sec,
        )
        if b_code != 0 or b_timeout:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "fail",
                "findings": [f"gui_build_failed (exit={b_code}, timed_out={b_timeout}): {build_cmd}"],
                "checked_sha": run["current_sha"],
                "evidence": [str(build_log_path)],
                "unverified_items": [f"{role}:build"],
                "next_action": "fix GUI build command failure and re-run",
            }
            ctx["verification_results"] = results
            return [], "done", None
        ctx["gui_built_sha"] = run["current_sha"]

    # Optional artifact hashing
    artifact_rel = spec.get("artifact_path") or gui_cfg.get("artifact_path")
    artifact_id: str | None = None
    if artifact_rel:
        try:
            art_target = Path(artifact_rel) if Path(artifact_rel).is_absolute() else (repo_root / artifact_rel)
            artifact_id = _pkg().gui_backends.compute_artifact_id(art_target)
        except (OSError, ValueError) as exc:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "blocked",
                "findings": [f"gui_artifact_hash_failed:{exc}"],
                "checked_sha": run["current_sha"],
                "evidence": [],
                "unverified_items": [f"{role}:artifact"],
                "next_action": "ensure gui artifact_path exists after build",
            }
            ctx["verification_results"] = results
            return [], "done", None

    bound_plan_path: Path | None = None
    bound_plan: dict | None = None
    contracts: dict[str, str] = {}
    cached_bound = ctx.get("gui_bound_acceptance_plan_path")
    if (
        isinstance(cached_bound, str)
        and cached_bound
        and ctx.get("gui_bound_plan_sha") == run["current_sha"]
        and Path(cached_bound).is_file()
    ):
        plan_src = Path(cached_bound)
    if plan_src is not None:
        bound_plan_path, bound_plan, contracts, plan_err = _pkg()._prepare_bound_acceptance_plan(
            config,
            plan_src=plan_src,
            run=run,
            default_owner=DEFAULT_GUI_OWNER,
            artifact_id=artifact_id,
            reports_dir=reports_dir,
        )
        if plan_err:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "blocked",
                "findings": [plan_err],
                "checked_sha": run["current_sha"],
                "evidence": [str(bound_plan_path)] if bound_plan_path else [],
                "unverified_items": [f"{role}:acceptance_plan"],
                "next_action": "fix acceptance-plan.json schema/binding and re-run",
            }
            ctx["verification_results"] = results
            return [], "done", None
        if bound_plan_path:
            ctx["gui_bound_acceptance_plan_path"] = str(bound_plan_path)
            ctx["gui_bound_plan_sha"] = run["current_sha"]
        if bound_plan and not artifact_id:
            artifact_id = bound_plan.get("artifact_id")

    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return [], "no_candidate", None

    step_name = f"verify:{role}"
    attempt = next_attempt_fn(conn, run_id, step_name)
    session = backend.prepare_session(
        config,
        run_id=run_id,
        role=role,
        attempt=attempt,
        mode=mode,
        run_dir=run_dir,
        artifacts_dir=artifacts_dir,
    )

    isolated_env_cfg = gui_cfg.get("isolated_env") if isinstance(gui_cfg.get("isolated_env"), dict) else {}
    env_pairs: list[tuple[str, str]] = list(session.env_overrides)
    for k, v in isolated_env_cfg.items():
        env_pairs.append((str(k), str(v)))

    already_passed_map: dict[str, dict] = dict(ctx.get("gui_passed_cases") or {}) if reuse_background_cases(ctx, spec) else {}
    target_case_ids: list[str] | None = None
    if bound_plan:
        all_case_ids = [str(c["id"]) for c in (bound_plan.get("cases") or []) if isinstance(c, dict) and isinstance(c.get("id"), str)]
        if already_passed_map:
            deferred = [cid for cid in (ctx.get("gui_deferred_cases") or []) if cid in all_case_ids]
            remaining = [cid for cid in all_case_ids if cid not in already_passed_map]
            target_case_ids = list(dict.fromkeys([*deferred, *remaining]))
        else:
            target_case_ids = all_case_ids

    diff_bundle = _pkg()._capture_diff_bundle(config, run, {"use_jscpd": False}, run_dir)
    changed_files = diff_bundle["changed_files"]
    launch_cmd = spec.get("launch_cmd") or gui_cfg.get("launch_cmd")

    prompt = _pkg()._build_gui_verifier_prompt(
        task=task,
        run=run,
        role=role,
        mode=mode,
        backend_instructions=backend.build_tool_instructions(session, artifacts_dir=artifacts_dir),
        changed_files=changed_files,
        artifacts_dir=artifacts_dir,
        results_output_path=tier_results_path,
        bound_plan_path=bound_plan_path,
        bound_plan=bound_plan,
        contracts=contracts,
        artifact_id=artifact_id,
        launch_cmd=launch_cmd,
        target_case_ids=target_case_ids,
        already_passed_case_ids=sorted(already_passed_map.keys()),
    )

    before_snap = _pkg()._snapshot_worktree_files(repo_root)
    frontmost_before = _pkg().gui_backends.probe_frontmost_app()
    artifacts_before = _snapshot_gui_artifacts(reports_dir)
    previous_tier_results = _set_aside_previous_output(tier_results_path, attempt)
    tier_written = False

    started_at = int(now_fn())
    try:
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
                quota_group=cand.get("quota_group"),
                env_overrides=tuple(env_pairs),
            ),
            config,
        )
        tier_written = tier_results_path.is_file()
    finally:
        if not tier_results_path.exists() and previous_tier_results is not None:
            previous_tier_results.replace(tier_results_path)
    finished_at = int(now_fn())
    frontmost_after = _pkg().gui_backends.probe_frontmost_app()
    after_snap = _pkg()._snapshot_worktree_files(repo_root)
    attempt_records = [_pkg()._make_attempt_record(step_name, attempt, cand, started_at, finished_at, res)]

    if res.status in ("quota_429", "auth_error"):
        _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, finished_at)
        return attempt_records, "retry", None
    if res.status == "transient_error":
        transient_retries = dict(ctx.get("verifier_transient_retries", {}))
        key = f"{role}:{cand['id']}"
        prev_retries = int(transient_retries.get(key, 0))
        if prev_retries < 1:
            transient_retries[key] = prev_retries + 1
            ctx["verifier_transient_retries"] = transient_retries
        else:
            disabled = list(ctx.get("disabled_profiles", []))
            if cand["id"] not in disabled:
                disabled.append(cand["id"])
            ctx["disabled_profiles"] = disabled
        return attempt_records, "retry", None

    if res.status != "ok" or not isinstance(res.structured_output, dict):
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [res.error_detail or res.status],
            "checked_sha": run["current_sha"],
            "evidence": [p for p in (res.stdout_log_path, res.stderr_log_path, str(session.audit_log_path)) if p],
            "unverified_items": [role],
            "next_action": "inspect GUI verifier CLI logs",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    out = dict(res.structured_output)
    findings = list(out.get("findings") or [])
    unverified_items = list(out.get("unverified_items") or [])
    evidence = list(out.get("evidence") or [])
    llm_verdict = out.get("verdict", "unverified")

    # Hard Gate 1: Repo immutability check
    modified_repo_paths: list[str] = []
    for rel in sorted(set(before_snap.keys()) | set(after_snap.keys())):
        if before_snap.get(rel) != after_snap.get(rel):
            modified_repo_paths.append(rel)

    hard_unverified = False
    if modified_repo_paths:
        hard_unverified = True
        findings.append(f"gui_tester_modified_repo:{', '.join(modified_repo_paths[:20])}")
        unverified_items.append(f"{role}:repo_immutability")

    # Hard Gate 2: Backend trace audit (policy enforcement + anti-fabrication check)
    trace_audit = backend.audit_trace(session)
    if trace_audit.policy_violations:
        hard_unverified = True
        for viol in trace_audit.policy_violations:
            findings.append(f"gui_policy_violation:{viol}")
        unverified_items.append(f"{role}:policy_violation")
    if trace_audit.total_calls == 0 and llm_verdict == "pass":
        hard_unverified = True
        findings.append("gui_no_tool_calls_recorded: verifier claimed pass with zero GUI CLI calls in audit trace")
        unverified_items.append(f"{role}:no_gui_calls")

    # Hard Gate 3: Acceptance results + evidence verification + tiered deferral
    final_verdict = llm_verdict
    acceptance_check_ok: bool | None = None
    tier_data: dict | None = None
    failed_case_ids: list[str] = []
    deferred_case_ids: list[str] = []

    has_pending_gui_live = (
        mode == "background"
        and any(
            s.get("strategy") == "gui-live" and s["role"] not in (ctx.get("verification_results") or {})
            for s in (ctx.get("verification_specs") or [])
        )
    )

    unified_written = False
    if bound_plan_path and bound_plan:
        if not tier_written or not tier_results_path.is_file():
            if previous_tier_results is not None:
                findings.append(f"gui_acceptance_results_missing_or_stale:{tier_results_path}")
            else:
                findings.append(f"gui_acceptance_results_missing:{tier_results_path}")
            hard_unverified = True
        else:
            try:
                loaded_tier = json.loads(tier_results_path.read_text(encoding="utf-8"))
                if isinstance(loaded_tier, dict):
                    tier_data = loaded_tier
            except (OSError, ValueError) as exc:
                findings.append(f"gui_acceptance_results_invalid_json:{exc}")
                hard_unverified = True

        if tier_data is not None:
            tier_cases = [c for c in (tier_data.get("cases") or []) if isinstance(c, dict)]
            ev_errors = _pkg()._verify_gui_evidence_files(tier_cases, artifacts_dir)
            if ev_errors:
                hard_unverified = True
                findings.extend(ev_errors)
                unverified_items.append(f"{role}:missing_evidence")
            stale_errors = _verify_fresh_gui_evidence_files(tier_cases, artifacts_dir, artifacts_before)
            if stale_errors:
                hard_unverified = True
                findings.extend(stale_errors)
                unverified_items.append(f"{role}:stale_evidence")

            if mode == "background":
                passed_map: dict[str, dict] = {}
                reported_by_id = {str(c.get("id")): c for c in tier_cases if isinstance(c.get("id"), str)}
                for pcase in bound_plan.get("cases") or []:
                    if not isinstance(pcase, dict) or not isinstance(pcase.get("id"), str):
                        continue
                    cid = pcase["id"]
                    is_req = pcase.get("required", True) is not False
                    row = reported_by_id.get(cid)
                    if row is None:
                        if is_req:
                            deferred_case_ids.append(cid)
                        continue
                    st = row.get("status")
                    if st == "passed":
                        passed_map[cid] = row
                    elif st == "failed":
                        failed_case_ids.append(cid)
                    elif is_req:
                        deferred_case_ids.append(cid)

                ctx["gui_background_completed"] = True
                ctx["gui_background_results_path"] = str(tier_results_path)
                ctx["gui_passed_cases"] = passed_map
                ctx["gui_deferred_cases"] = deferred_case_ids

                if not deferred_case_ids and not failed_case_ids:
                    # All required cases passed in Tier 1 -> run full acceptance-check immediately.
                    unified_results_path.write_text(
                        json.dumps(tier_data, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                    unified_written = True
                    rc_ac, ac_out, ac_err = _pkg().integrations.acceptance_check(
                        config,
                        str(bound_plan_path),
                        str(unified_results_path),
                    )
                    rev_ok = tier_data.get("revision") == run["current_sha"]
                    acceptance_check_ok = (rc_ac == 0 and rev_ok)
                    if not acceptance_check_ok:
                        hard_unverified = True
                        findings.append(
                            f"acceptance_check_failed:{json.dumps((ac_out or {}).get('result') or ac_err[:300], ensure_ascii=False)}"
                        )
                        unverified_items.append(f"{role}:acceptance_check")
                elif failed_case_ids:
                    final_verdict = "fail"
                    ctx["gui_background_failed"] = True
                    findings.append(f"gui_cases_failed:{', '.join(failed_case_ids)}")
                elif has_pending_gui_live and not hard_unverified:
                    # Cleanly defer remaining background-blocked/headed cases to Tier 2 (`gui-live`).
                    final_verdict = "pass"
                    for cid in deferred_case_ids:
                        tag = f"deferred_to_gui_live:{cid}"
                        if tag not in unverified_items:
                            unverified_items.append(tag)
                else:
                    final_verdict = "blocked"
                    findings.append(f"gui_cases_unresolved_in_background:{', '.join(deferred_case_ids)}")
                    for cid in deferred_case_ids:
                        unverified_items.append(f"{role}:unresolved:{cid}")
            else:
                # Tier 2 (`gui-live`): merge background passed cases + newly executed live cases and run full acceptance-check.
                merged = _pkg()._merge_acceptance_results(
                    bound_plan,
                    already_passed_map,
                    tier_data,
                    current_sha=run["current_sha"],
                    artifact_id=artifact_id or str(bound_plan.get("artifact_id") or ""),
                )
                unified_results_path.write_text(
                    json.dumps(merged, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                unified_written = True
                for row in merged.get("cases") or []:
                    if isinstance(row, dict) and row.get("status") == "failed":
                        failed_case_ids.append(str(row.get("id")))
                rc_ac, ac_out, ac_err = _pkg().integrations.acceptance_check(
                    config,
                    str(bound_plan_path),
                    str(unified_results_path),
                )
                rev_ok = merged.get("revision") == run["current_sha"]
                acceptance_check_ok = (rc_ac == 0 and rev_ok)
                if failed_case_ids:
                    final_verdict = "fail"
                    findings.append(f"gui_cases_failed:{', '.join(failed_case_ids)}")
                elif not acceptance_check_ok:
                    final_verdict = "fail" if llm_verdict == "fail" else "unverified"
                    findings.append(
                        f"acceptance_check_failed:{json.dumps((ac_out or {}).get('result') or ac_err[:300], ensure_ascii=False)}"
                    )
                    unverified_items.append(f"{role}:acceptance_check")
                elif not hard_unverified:
                    final_verdict = "pass"

    if hard_unverified:
        final_verdict = "fail" if failed_case_ids else "unverified"

    for ev_path in (
        report_path,
        session.audit_log_path,
        tier_results_path if tier_written and tier_results_path.is_file() else None,
        unified_results_path if unified_written and unified_results_path.is_file() else None,
        build_log_path,
    ):
        if ev_path is not None and str(ev_path) not in evidence:
            evidence.append(str(ev_path))

    report_lines = [
        f"# GUI Verification Report ({mode})",
        "",
        "gui_status=complete",
        f"role={role}",
        f"mode={mode}",
        f"backend={backend.name}",
        f"backend_fallback={fallback_note or 'none'}",
        f"task_id={run['task_id']}",
        f"revision={run['current_sha']}",
        f"artifact_id={artifact_id or 'none'}",
        f"repo_immutability={'verified' if not modified_repo_paths else 'violated'}",
        f"trace_total_calls={trace_audit.total_calls}",
        f"trace_observation_calls={trace_audit.observation_calls}",
        f"trace_action_calls={trace_audit.action_calls}",
        f"policy_violations={json.dumps(list(trace_audit.policy_violations), ensure_ascii=False)}",
        f"frontmost_before={json.dumps(frontmost_before, ensure_ascii=False)}",
        f"frontmost_after={json.dumps(frontmost_after, ensure_ascii=False)}",
        f"acceptance_check_ok={acceptance_check_ok}",
        f"deferred_to_gui_live={json.dumps(deferred_case_ids, ensure_ascii=False)}",
        f"verdict={final_verdict}",
        "",
        "## Findings",
        *([f"- {f}" for f in findings] or ["- (none)"]),
    ]
    if unverified_items:
        report_lines.extend(["", "## Unverified / Deferred Items", *[f"- {u}" for u in unverified_items]])
    report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    results = dict(ctx.get("verification_results") or {})
    results[role] = {
        "role": role,
        "verdict": final_verdict,
        "findings": findings,
        "checked_sha": out.get("checked_sha") or run["current_sha"],
        "evidence": evidence,
        "unverified_items": unverified_items,
        "next_action": out.get("next_action") or ("fix failed GUI cases and re-run" if final_verdict != "pass" else None),
        "gui_backend": backend.name,
        "gui_mode": mode,
    }
    if (mode == "background" and final_verdict == "pass" and acceptance_check_ok is True
            and artifact_rel and gui_backends.trace_supports_receipt(
                trace_audit.raw_events, backend.name, bound_plan["cases"])
            and out.get("checked_sha") == run["current_sha"] and not unverified_items):
        # Stored by the verifier, never taken from model-supplied proof fields.
        results[role]["gui_receipt"] = {
            "artifact_id": artifact_id, "target_surface": bound_plan.get("target_surface"),
            "results_sha256": hashlib.sha256(tier_results_path.read_bytes()).hexdigest(),
            "captures_sha256": capture_digest(tier_data["cases"], artifacts_dir),
            "trace_sha256": hashlib.sha256(session.audit_log_path.read_bytes()).hexdigest(),
            "attempt": attempt,
        }
    ctx["verification_results"] = results
    return attempt_records, "done", None
