"""Deterministic state machine handlers and execution loop for omb-runner."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import subprocess
import tempfile
import time

from . import __version__
from .adapters import CliRequest
from .cli_runner import run_cli
from .config import RunnerConfig
from . import integrations
from . import repo_profile
from . import store
from . import verifiers


class RunnerError(RuntimeError):
    pass


def _run_dir(config: RunnerConfig, run_id: str) -> Path:
    d = config.state_dir / "runs" / run_id
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _path_in_allowed_writes(rel_path: str, write_paths: list[str]) -> bool:
    p = PurePosixPath(rel_path)
    for wp in write_paths:
        w = PurePosixPath(wp)
        if p == w or w in p.parents:
            return True
    return False


def _build_worker_prompt(
    task: dict,
    *,
    fix_feedback: dict | None = None,
    human_note: str | None = None,
    require_clean_commit: bool = False,
) -> str:
    schema_hint = (
        '{"status":"completed"|"needs_input"|"blocked","changed_files":["..."],'
        '"commit_sha":string|null,"test_summary":"...","remaining_issues":["..."],"question":string|null}'
    )
    lines = [
        f"목표: {task['goal']}",
        f"수정 허용 파일(write_paths): {json.dumps(task['write_paths'], ensure_ascii=False)}",
        f"완료 기준(acceptance): {json.dumps(task['acceptance'], ensure_ascii=False)}",
        f"검증 명령(verification): {json.dumps(task['verification'], ensure_ascii=False)}",
        f"출력 계약(유일한 최종 응답은 설명 없이 순수 JSON 객체 하나만 출력): {schema_hint}",
        "금지 사항: write_paths 밖의 파일을 수정하거나 삭제하지 말 것. commit_sha는 새 커밋을 생성한 경우에만 채우고 커밋하지 않았으면 null로 둘 것. 결과를 반드시 지정된 JSON 스키마로만 반환할 것.",
    ]
    if require_clean_commit:
        lines.append(
            "커밋 필수 규칙(require_clean_commit): 완료 전 write_paths의 모든 변경 사항을 스테이징하고 git commit하여 작업 트리를 깨끗하게(dirty=false) 만든 뒤, 생성한 새 커밋의 전체 SHA를 commit_sha에 반환할 것."
        )
    if human_note:
        lines.append(f"사용자 답변/지시: {human_note}")
    if fix_feedback:
        lines.append(f"이전 게이트 실패 피드백(이 문제만 수정): {json.dumps(fix_feedback, ensure_ascii=False)}")
    return "\n".join(lines)


def _build_verifier_prompt(task: dict, spec: dict, *, worker_result: dict | None, current_sha: str | None) -> str:
    schema_hint = (
        '{"role":"...","verdict":"pass"|"fail"|"blocked"|"unverified","findings":["..."],'
        '"checked_sha":string|null,"evidence":["..."],"unverified_items":["..."],"next_action":string|null}'
    )
    lines = [
        f"검수 역할(role): {spec['role']}",
        f"검수 대상 수정본(checked_sha): {current_sha}",
        f"원래 작업 목표(goal): {task['goal']}",
        f"수정 허용 범위(write_paths): {json.dumps(task['write_paths'], ensure_ascii=False)}",
        f"완료 기준(acceptance): {json.dumps(task['acceptance'], ensure_ascii=False)}",
        f"실행 결과 요약(worker_result): {json.dumps(worker_result, ensure_ascii=False)}",
        f"조작/공유 자원(resources): {json.dumps(spec['resources'], ensure_ascii=False)}",
        f"출력 계약(유일한 최종 응답은 설명 없이 순수 JSON 객체 하나만 출력): {schema_hint}",
        "규칙: 읽기 전용 검수일 경우 파일을 수정하지 말고, 관찰한 실제 근거와 미확인 항목(unverified_items)을 지정된 JSON 스키마로만 반환할 것.",
    ]
    if spec.get("read_only"):
        lines.append(
            "읽기 전용 샌드박스 규칙: 읽기 전용 샌드박스 제약(임시 디렉터리 생성 불가, EPERM, 파일 쓰기/소켓 바인딩 불가, 선택적 환경 부재)으로 테스트를 직접 실행하지 못한 사실은 unverified_items에만 기록하고, 코드/대상 검토에서 결함이 없으면 verdict를 'unverified'로 내리지 말고 'pass'로 판정할 것."
        )
    return "\n".join(lines)


def start_run(
    conn,
    config: RunnerConfig,
    *,
    run_id: str,
    plan_path: str,
    task_id: str,
    repo_root: str | None = None,
    catalog_path: str | None = None,
    readiness_path: str | None = None,
    selector_state_path: str | None = None,
    acceptance_plan_path: str | None = None,
    acceptance_results_path: str | None = None,
    handoff_path: str | None = None,
    selector_results_path: str | None = None,
    allow_simulation_packet: bool = False,
    verify_roles: list[str] | None = None,
    verify_spec_path: str | None = None,
    verify_deep_code: bool = False,
    verify_code_test: bool = False,
    test_commands: list[str] | None = None,
    copy_ignored_paths: list[str] | None = None,
    verify_egm_docs: list[str] | None = None,
    egm_preset: str = "light",
    verify_gui_external: bool = False,
    decision_file: str | None = None,
    live_selector: bool = False,
    authorized: bool = False,
    dry_run: bool = False,
    max_retries: int = 2,
    strict_unittest_log: bool = False,
    require_clean_commit: bool = False,
    review_base: str | None = None,
    now_fn=time.time,
) -> dict:
    plan_file = Path(plan_path).resolve()
    if not plan_file.is_file():
        raise RunnerError("plan_file_not_found")
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    tasks = {t["task_id"]: t for t in plan.get("tasks", []) if isinstance(t, dict) and "task_id" in t}
    if task_id not in tasks:
        raise RunnerError(f"task_id_not_found:{task_id}")
    task = tasks[task_id]

    target_repo = str(Path(repo_root or plan["project_root"]).resolve())
    rc, status_out, _ = integrations.repo_status(config, target_repo)
    if rc != 0 or not status_out or status_out.get("status") != "ok":
        raise RunnerError("repo_status_failed_at_start")
    base_sha = status_out["result"]["head"]

    resolved_cat = str(Path(catalog_path).resolve()) if catalog_path else str(config.default_catalog)
    resolved_readiness = (
        str(Path(readiness_path).resolve())
        if readiness_path
        else (str(config.default_readiness) if config.default_readiness.is_file() else None)
    )
    resolved_sel_state = str(Path(selector_state_path).resolve()) if selector_state_path else str(config.default_selector_state)
    verification_specs = verifiers.normalize_verification_specs(
        verify_roles,
        verify_spec_path,
        verify_deep_code=verify_deep_code,
        verify_code_test=verify_code_test,
        test_commands=test_commands,
        copy_ignored_paths=copy_ignored_paths,
        verify_egm_docs=verify_egm_docs,
        egm_preset=egm_preset,
        verify_gui_external=verify_gui_external,
        review_base=review_base,
    )

    clean_review_base = review_base.strip() if isinstance(review_base, str) and review_base.strip() else None
    resolved_review_base_sha = (
        repo_profile.resolve_merge_base(Path(target_repo), clean_review_base, base_sha)
        if clean_review_base
        else None
    )
    if clean_review_base and not resolved_review_base_sha:
        raise RunnerError(f"invalid_review_base:{clean_review_base}")

    context = {
        "schema_version": 1,
        "canonical_repo_root": str(repo_profile.resolve_canonical_repo_root(Path(target_repo))),
        "plan_path": str(plan_file),
        "review_only": False,
        "review_base_ref": clean_review_base,
        "review_base_sha": resolved_review_base_sha,
        "acceptance_plan_path": str(Path(acceptance_plan_path).resolve()) if acceptance_plan_path else None,
        "acceptance_results_path": str(Path(acceptance_results_path).resolve()) if acceptance_results_path else None,
        "handoff_path": str(Path(handoff_path).resolve()) if handoff_path else None,
        "selector_results_path": str(Path(selector_results_path).resolve()) if selector_results_path else None,
        "allow_simulation_packet": bool(allow_simulation_packet),
        "catalog_path": resolved_cat,
        "resolved_catalog_path": None,
        "readiness_path": resolved_readiness,
        "selector_state_path": resolved_sel_state,
        "decision_file": str(Path(decision_file).resolve()) if decision_file else None,
        "live_selector": bool(live_selector),
        "dry_run": bool(dry_run),
        "strict_unittest_log": bool(strict_unittest_log),
        "require_clean_commit": bool(require_clean_commit),
        "task_snapshot": task,
        "selector_input": integrations.build_selector_input(plan, task),
        "candidates": [],
        "active_candidate_idx": 0,
        "blocked_quota_groups": list(task.get("blocked_quota_groups", [])),
        "disabled_profiles": [],
        "quota_resets": [],
        "resume_sessions": {},
        "fix_feedback": None,
        "human_note": None,
        "pending_approval_step": None,
        "paused_from_state": None,
        "question": None,
        "last_worker_result": None,
        "gate_summary": None,
        "verification_specs": verification_specs,
        "verification_roles": [s["role"] for s in verification_specs],
        "verification_results": {},
        "verifier_substeps": {},
        "gui_results_submitted": False,
    }

    store.create_run(
        conn,
        run_id=run_id,
        plan_id=plan["plan_id"],
        task_id=task_id,
        repo_root=target_repo,
        base_sha=base_sha,
        context=context,
        authorized=authorized,
        max_retries=max_retries,
        now=int(now_fn()),
    )
    return drive(conn, config, run_id, now_fn=now_fn)


def start_review_run(
    conn,
    config: RunnerConfig,
    *,
    run_id: str,
    repo_root: str,
    base_ref: str | None = None,
    goal: str | None = None,
    requested_profile: str | None = None,
    catalog_path: str | None = None,
    readiness_path: str | None = None,
    selector_state_path: str | None = None,
    verify_roles: list[str] | None = None,
    verify_spec_path: str | None = None,
    verify_deep_code: bool = False,
    verify_code_test: bool = False,
    test_commands: list[str] | None = None,
    copy_ignored_paths: list[str] | None = None,
    verify_egm_docs: list[str] | None = None,
    egm_preset: str = "light",
    decision_file: str | None = None,
    live_selector: bool = False,
    strict_unittest_log: bool = False,
    now_fn=time.time,
) -> dict:
    """Start a read-only branch-wide verification run (no worker execution or repo mutations)."""
    target_repo = str(Path(repo_root).resolve())
    if not Path(target_repo).is_dir():
        raise RunnerError(f"invalid_repo_root:{repo_root}")

    rc, status_out, _ = integrations.repo_status(config, target_repo)
    if rc != 0 or not status_out or status_out.get("status") != "ok":
        raise RunnerError("repo_status_failed_at_start")
    head_sha = status_out["result"]["head"]

    profile = repo_profile.load_repo_profile(config, Path(target_repo))
    effective_base_ref = (
        base_ref.strip()
        if isinstance(base_ref, str) and base_ref.strip()
        else ((profile or {}).get("branch_base_ref") or None)
    )
    if not effective_base_ref:
        raise RunnerError("review_base_required")

    review_base_sha = repo_profile.resolve_merge_base(Path(target_repo), effective_base_ref, head_sha)
    if not review_base_sha:
        raise RunnerError(f"invalid_review_base:{effective_base_ref}")

    if not any([verify_roles, verify_spec_path, verify_deep_code, verify_code_test, verify_egm_docs]):
        verify_deep_code = True

    verification_specs = verifiers.normalize_verification_specs(
        verify_roles,
        verify_spec_path,
        verify_deep_code=verify_deep_code,
        verify_code_test=verify_code_test,
        test_commands=test_commands,
        copy_ignored_paths=copy_ignored_paths,
        verify_egm_docs=verify_egm_docs,
        egm_preset=egm_preset,
        review_base=effective_base_ref,
    )

    resolved_cat = str(Path(catalog_path).resolve()) if catalog_path else str(config.default_catalog)
    resolved_readiness = (
        str(Path(readiness_path).resolve())
        if readiness_path
        else (str(config.default_readiness) if config.default_readiness.is_file() else None)
    )
    resolved_sel_state = str(Path(selector_state_path).resolve()) if selector_state_path else str(config.default_selector_state)

    branch_changed = _git_name_only_paths(target_repo, ["diff", "--name-only", "-z", review_base_sha])
    changed_summary = (
        ", ".join(branch_changed[:15]) + (f" (+{len(branch_changed) - 15} more)" if len(branch_changed) > 15 else "")
        if branch_changed
        else "working tree / HEAD snapshot"
    )
    review_goal = (
        goal.strip()
        if isinstance(goal, str) and goal.strip()
        else f"Headless branch-wide code verification for {effective_base_ref}..{head_sha[:8]} ({len(branch_changed)} changed file(s): {changed_summary})"
    )
    synthetic_task = {
        "task_id": "BRANCH-REVIEW",
        "title": "Branch-wide verification",
        "goal": review_goal,
        "depends_on": [],
        "acceptance": [
            f"Audit the full branch diff ({effective_base_ref}..{head_sha[:8]}, {len(branch_changed)} changed file(s): {changed_summary}) and confirm zero BLOCKER or SHOULD_FIX findings.",
            "Headless CLI-only code review and automated test verification (no GUI or browser interaction required).",
            "All configured verifiers and repository invariants pass cleanly.",
        ],
        "verification": list(test_commands or []),
        "write_paths": [],
        "read_paths": list(branch_changed[:40]),
        "resources": [],
        "required_tools": ["repository", "shell"],
        "environment": "local",
        "preference": "balanced",
        "role": "code-reviewer",
    }
    if isinstance(requested_profile, str) and requested_profile.strip():
        synthetic_task["requested_profile"] = requested_profile.strip()
    synthetic_plan = {
        "plan_id": f"branch-review-{head_sha[:8]}",
        "project_root": target_repo,
        "goal": review_goal,
        "tasks": [synthetic_task],
    }

    context = {
        "schema_version": 1,
        "canonical_repo_root": str(repo_profile.resolve_canonical_repo_root(Path(target_repo))),
        "plan_path": None,
        "review_only": True,
        "review_base_ref": effective_base_ref,
        "review_base_sha": review_base_sha,
        "acceptance_plan_path": None,
        "acceptance_results_path": None,
        "handoff_path": None,
        "selector_results_path": None,
        "allow_simulation_packet": False,
        "catalog_path": resolved_cat,
        "resolved_catalog_path": None,
        "readiness_path": resolved_readiness,
        "selector_state_path": resolved_sel_state,
        "decision_file": str(Path(decision_file).resolve()) if decision_file else None,
        "live_selector": bool(live_selector),
        "dry_run": False,
        "strict_unittest_log": bool(strict_unittest_log),
        "require_clean_commit": False,
        "task_snapshot": synthetic_task,
        "selector_input": integrations.build_selector_input(synthetic_plan, synthetic_task),
        "candidates": [],
        "active_candidate_idx": 0,
        "blocked_quota_groups": [],
        "disabled_profiles": [],
        "quota_resets": [],
        "resume_sessions": {},
        "fix_feedback": None,
        "human_note": None,
        "pending_approval_step": None,
        "paused_from_state": None,
        "question": None,
        "last_worker_result": None,
        "gate_summary": None,
        "verification_specs": verification_specs,
        "verification_roles": [s["role"] for s in verification_specs],
        "verification_results": {},
        "verifier_substeps": {},
        "gui_results_submitted": False,
    }

    store.create_run(
        conn,
        run_id=run_id,
        plan_id=synthetic_plan["plan_id"],
        task_id=synthetic_task["task_id"],
        repo_root=target_repo,
        base_sha=review_base_sha,
        context=context,
        authorized=True,
        max_retries=0,
        now=int(now_fn()),
    )
    return drive(conn, config, run_id, now_fn=now_fn)


def _handle_init(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    rdir = _run_dir(config, run_id)
    attempt = store.next_attempt_number(conn, run_id, "init")

    rc, status_out, err = integrations.repo_status(config, run["repo_root"])
    if rc != 0 or not status_out or status_out.get("status") != "ok":
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="repo_status_failed",
            context=ctx,
            attempt_record=store.AttemptRecord(
                step_name="init", attempt=attempt, executor="omb-common",
                status="blocked", exit_code=rc, started_at=now, finished_at=now,
                result_json={"error": err[:500]},
            ),
            now=now,
        )
    base_sha = status_out["result"]["head"]

    effective_catalog_path = ctx["catalog_path"]
    resolved_sha = None
    if ctx.get("readiness_path"):
        resolved_out_path = rdir / "resolved-catalog.json"
        rc_res, res_cat, err_res = integrations.resolve_catalog(
            config,
            catalog_path=ctx["catalog_path"],
            readiness_path=ctx["readiness_path"],
            output_path=str(resolved_out_path),
            now=now,
        )
        if rc_res != 0 or res_cat is None:
            return store.commit_step(
                conn,
                run_id,
                next_state="BLOCKED",
                reason="resolve_catalog_failed",
                context=ctx,
                attempt_record=store.AttemptRecord(
                    step_name="init", attempt=attempt, executor="model-selector",
                    status="blocked", exit_code=rc_res, started_at=now, finished_at=now,
                    result_json=res_cat or {"error": err_res[:500]},
                ),
                now=now,
            )
        effective_catalog_path = str(resolved_out_path)
        ctx["resolved_catalog_path"] = effective_catalog_path
        resolved_sha = integrations.sha256_file(resolved_out_path)

    if ctx.get("review_only"):
        review_base_sha = ctx.get("review_base_sha") or run["base_sha"]
        return store.commit_step(
            conn,
            run_id,
            next_state="PLAN_VALIDATED",
            reason="review_init_validated",
            context=ctx,
            base_sha=review_base_sha,
            current_sha=base_sha,
            resolved_catalog_sha=resolved_sha,
            attempt_record=store.AttemptRecord(
                step_name="init", attempt=attempt, executor="omb-common",
                status="ok", exit_code=0, started_at=now, finished_at=now,
                result_json={"review_only": True, "review_base_sha": review_base_sha, "head": base_sha},
                evidence_sha256=resolved_sha,
            ),
            now=now,
        )

    rc_val, val_out, err_val = integrations.validate_plan(
        config,
        ctx["plan_path"],
        catalog_path=effective_catalog_path,
    )
    if rc_val != 0 or not val_out or val_out.get("status") != "valid":
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="plan_or_catalog_validation_failed",
            context=ctx,
            base_sha=base_sha,
            resolved_catalog_sha=resolved_sha,
            attempt_record=store.AttemptRecord(
                step_name="init", attempt=attempt, executor="task-planner",
                status="blocked", exit_code=rc_val, started_at=now, finished_at=now,
                result_json=val_out or {"error": err_val[:500]},
                evidence_sha256=resolved_sha,
            ),
            now=now,
        )

    # Planner may derive cloud placement from verification commands omitted from selector input.
    rows = val_out.get("selector_contract", {}).get("tasks", [])
    row = next((item for item in rows if item["task_id"] == run["task_id"]), None)
    captured_id = ctx["selector_input"]["task_id"]
    if row is None or (row.get("contract_sha256", "")[:12] != captured_id.rsplit(":", 1)[-1]
                       and row["selector_task_id"] != captured_id):
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="planner_task_binding_changed",
                                 context=ctx, now=now)
    ctx["selector_input"]["task_id"] = row["selector_task_id"]
    if row.get("environment"):
        ctx["selector_input"]["environment"] = row["environment"]

    return store.commit_step(
        conn,
        run_id,
        next_state="PLAN_VALIDATED",
        reason="plan_and_catalog_validated",
        context=ctx,
        base_sha=base_sha,
        current_sha=base_sha,
        resolved_catalog_sha=resolved_sha,
        attempt_record=store.AttemptRecord(
            step_name="init", attempt=attempt, executor="task-planner",
            status="ok", exit_code=0, started_at=now, finished_at=now,
            result_json=val_out, evidence_sha256=resolved_sha,
        ),
        now=now,
    )


def _handle_plan_validated(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    rdir = _run_dir(config, run_id)
    attempt = store.next_attempt_number(conn, run_id, "model_select")

    sel_input_path = rdir / "selector-input.json"
    sel_input = dict(ctx["selector_input"])
    sel_input_path.write_text(json.dumps(sel_input, indent=2, ensure_ascii=False), encoding="utf-8")

    rc, sel_out, err = integrations.recommend_model(
        config,
        task_path=str(sel_input_path),
        catalog_path=ctx["catalog_path"],
        state_path=ctx["selector_state_path"],
        readiness_path=ctx.get("readiness_path"),
        decision_file=ctx.get("decision_file"),
        live=bool(ctx.get("live_selector")),
        now=now,
    )
    if not sel_out:
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="selector_invalid_response",
            context=ctx,
            attempt_record=store.AttemptRecord(
                step_name="model_select", attempt=attempt, executor="model-selector",
                status="blocked", exit_code=rc, started_at=now, finished_at=now,
                result_json={"error": err[:500]},
            ),
            now=now,
        )

    sel_status = sel_out.get("status")
    if sel_status == "assigned":
        if sel_out.get("simulation") is True and not ctx.get("dry_run"):
            return store.commit_step(
                conn,
                run_id,
                next_state="BLOCKED",
                reason="simulation_assignment_not_allowed_for_execution",
                context=ctx,
                selector_task_id=sel_input["task_id"],
                attempt_record=store.AttemptRecord(
                    step_name="model_select", attempt=attempt, executor="model-selector",
                    status="blocked", exit_code=rc, started_at=now, finished_at=now,
                    result_json=sel_out,
                ),
                now=now,
            )
        candidates = [sel_out["selection"], *sel_out.get("fallbacks", [])]
        ctx["assessment"] = sel_out.get("assessment", {})
        ctx["candidates"] = candidates
        ctx["active_candidate_idx"] = 0
        return store.commit_step(
            conn,
            run_id,
            next_state="MODEL_SELECTED",
            reason="model_assigned",
            context=ctx,
            selector_task_id=sel_input["task_id"],
            attempt_record=store.AttemptRecord(
                step_name="model_select", attempt=attempt, executor="model-selector",
                profile_id=sel_out["selection"]["id"],
                model=sel_out["selection"]["model"],
                quota_group=sel_out["selection"]["quota_group"],
                status="ok", exit_code=rc, started_at=now, finished_at=now,
                result_json=sel_out,
            ),
            now=now,
        )

    if sel_status in ("needs_review", "needs_clarification", "needs_decision"):
        ctx["pending_approval_step"] = "PLAN_VALIDATED"
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason=f"selector_{sel_status}",
            context=ctx,
            selector_task_id=sel_input["task_id"],
            pause_reason=sel_status,
            attempt_record=store.AttemptRecord(
                step_name="model_select", attempt=attempt, executor="model-selector",
                status="blocked", exit_code=rc, started_at=now, finished_at=now,
                result_json=sel_out,
            ),
            now=now,
        )

    return store.commit_step(
        conn,
        run_id,
        next_state="BLOCKED",
        reason=f"selector_{sel_status or 'error'}",
        context=ctx,
        selector_task_id=sel_input["task_id"],
        attempt_record=store.AttemptRecord(
            step_name="model_select", attempt=attempt, executor="model-selector",
            status="blocked", exit_code=rc, started_at=now, finished_at=now,
            result_json=sel_out,
        ),
        now=now,
    )


def _handle_model_selected(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    task = ctx["task_snapshot"]

    if ctx.get("review_only"):
        return store.commit_step(
            conn,
            run_id,
            next_state="VERIFYING",
            reason="review_only_entering_verifying",
            context=ctx,
            now=now,
        )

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
            pause_reason="needs_approval",
            now=now,
        )

    keys = store.build_resource_keys(run["repo_root"], task["write_paths"], task["resources"])
    ok, conflicts = store.acquire_leases(
        conn,
        run_id=run_id,
        owner_step="EXECUTING",
        resource_keys=keys,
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

    return store.commit_step(
        conn,
        run_id,
        next_state="EXECUTING",
        reason="authorized_and_leases_acquired",
        context=ctx,
        now=now,
    )


def _pick_next_candidate(ctx: dict, eligible_ids: set | None = None) -> tuple[int | None, dict | None]:
    candidates = ctx.get("candidates", [])
    start = ctx.get("active_candidate_idx", 0)
    blocked_groups = set(ctx.get("blocked_quota_groups", []))
    disabled_profiles = set(ctx.get("disabled_profiles", []))
    for idx in range(start, len(candidates)):
        cand = candidates[idx]
        if eligible_ids is not None and cand["id"] not in eligible_ids:
            continue
        if cand["quota_group"] in blocked_groups:
            continue
        if cand["id"] in disabled_profiles:
            continue
        return idx, cand
    return None, None


def _handle_executing(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    task = ctx["task_snapshot"]
    rdir = _run_dir(config, run_id)

    packet_path = rdir / "dispatch-candidates.json"
    dispatch_task = {**ctx["selector_input"], "verification": task["verification"]}
    packet_path.write_text(json.dumps({"task": dispatch_task, "candidates": ctx["candidates"],
                                       "assessment": ctx.get("assessment", {})}), encoding="utf-8")
    rc, current, _ = integrations.check_candidates(
        config, packet_path, ctx["catalog_path"], ctx.get("readiness_path"), now)
    if rc or not isinstance(current, dict) or not isinstance(current.get("candidates"), list):
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="candidate_recheck_failed",
                                 context=ctx, now=now)
    # These worker adapters launch local processes. Cloud jobs need a cloud executor.
    eligible_ids = {p["id"] for p in current["candidates"] if p["environment"] == "local"}
    idx, cand = _pick_next_candidate(ctx, eligible_ids)
    if cand is None:
        resets = [r for r in ctx.get("quota_resets", []) if type(r) is int and r > now]
        if resets:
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

    attempt = store.next_attempt_number(conn, run_id, "exec")
    effective_require_clean_commit = bool(ctx.get("require_clean_commit"))
    if not effective_require_clean_commit:
        try:
            exec_profile = repo_profile.load_repo_profile(config, Path(run["repo_root"]))
        except (ValueError, OSError):
            exec_profile = None
        effective_require_clean_commit = bool((exec_profile or {}).get("require_clean_commit"))
    prompt = _build_worker_prompt(
        task,
        fix_feedback=ctx.get("fix_feedback"),
        human_note=ctx.get("human_note"),
        require_clean_commit=effective_require_clean_commit,
    )
    resume_sid = ctx.get("resume_sessions", {}).get(cand["id"])
    started_at = now
    res = run_cli(
        CliRequest(
            run_id=run_id,
            step_name="exec",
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
    )
    finished_at = int(now_fn())

    if res.session_id:
        sessions = dict(ctx.get("resume_sessions", {}))
        sessions[cand["id"]] = res.session_id
        ctx["resume_sessions"] = sessions

    attempt_rec = store.AttemptRecord(
        step_name="exec",
        attempt=attempt,
        executor=cand["executor"],
        profile_id=cand["id"],
        model=cand["model"],
        quota_group=cand["quota_group"],
        cli_session_id=res.session_id,
        exit_code=res.exit_code,
        status=res.status,
        stdout_log_path=res.stdout_log_path,
        stderr_log_path=res.stderr_log_path,
        result_json=res.structured_output or ({"error": res.error_detail} if res.error_detail else None),
        started_at=started_at,
        finished_at=finished_at,
    )

    if res.status == "ok":
        ctx["last_worker_result"] = res.structured_output
        ctx["fix_feedback"] = None
        ctx["human_note"] = None
        rc_st, st_out, _ = integrations.repo_status(config, run["repo_root"])
        cur_sha = st_out["result"]["head"] if (rc_st == 0 and st_out and st_out.get("status") == "ok") else run["current_sha"]
        next_state = "VERIFYING" if (ctx.get("verification_specs") or ctx.get("verification_roles")) else "GATING"
        return store.commit_step(
            conn,
            run_id,
            next_state=next_state,
            reason="worker_completed",
            context=ctx,
            current_sha=cur_sha,
            attempt_record=attempt_rec,
            now=finished_at,
        )

    if res.status == "quota_429":
        cooldown = res.retry_after_sec if res.retry_after_sec and res.retry_after_sec > 0 else config.default_quota_cooldown_sec
        reset_ts = finished_at + cooldown
        if ctx.get("readiness_path"):
            integrations.update_readiness(
                config,
                readiness_path=ctx["readiness_path"],
                event="quota_429",
                quota_group=cand["quota_group"],
                blocked_until=reset_ts,
                source_run_id=run_id,
                now=finished_at,
            )
        groups = list(ctx.get("blocked_quota_groups", []))
        if cand["quota_group"] not in groups:
            groups.append(cand["quota_group"])
        ctx["blocked_quota_groups"] = groups
        resets = list(ctx.get("quota_resets", []))
        resets.append(reset_ts)
        ctx["quota_resets"] = resets
        ctx["active_candidate_idx"] = idx + 1

        next_idx, _ = _pick_next_candidate(ctx)
        if next_idx is not None:
            return store.commit_step(
                conn,
                run_id,
                next_state="EXECUTING",
                reason=f"quota_429_fallback_from_{cand['id']}",
                context=ctx,
                attempt_record=attempt_rec,
                now=finished_at,
            )
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_QUOTA",
            reason="quota_429_all_candidates_exhausted",
            context=ctx,
            pause_reason="quota_exhausted",
            resume_after=min(resets),
            attempt_record=attempt_rec,
            now=finished_at,
        )

    if res.status == "auth_error":
        if ctx.get("readiness_path"):
            integrations.update_readiness(
                config,
                readiness_path=ctx["readiness_path"],
                event="auth_error",
                profile_id=cand["id"],
                now=finished_at,
            )
        disabled = list(ctx.get("disabled_profiles", []))
        if cand["id"] not in disabled:
            disabled.append(cand["id"])
        ctx["disabled_profiles"] = disabled
        ctx["active_candidate_idx"] = idx + 1

        next_idx, _ = _pick_next_candidate(ctx)
        if next_idx is not None:
            return store.commit_step(
                conn,
                run_id,
                next_state="EXECUTING",
                reason=f"auth_error_fallback_from_{cand['id']}",
                context=ctx,
                attempt_record=attempt_rec,
                now=finished_at,
            )
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="all_candidates_auth_error",
            context=ctx,
            attempt_record=attempt_rec,
            now=finished_at,
        )

    if res.status == "needs_input":
        ctx["pending_approval_step"] = "EXECUTING"
        ctx["question"] = (res.structured_output or {}).get("question")
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason="worker_needs_input",
            context=ctx,
            pause_reason="needs_input",
            attempt_record=attempt_rec,
            now=finished_at,
        )

    return store.commit_step(
        conn,
        run_id,
        next_state="BLOCKED",
        reason=res.error_detail or res.status,
        context=ctx,
        attempt_record=attempt_rec,
        now=finished_at,
    )


def _pick_verifier_candidate(ctx: dict, spec: dict) -> dict | None:
    blocked_groups = set(ctx.get("blocked_quota_groups", []))
    disabled_profiles = set(ctx.get("disabled_profiles", []))
    explicit_id = spec.get("profile")
    if explicit_id:
        for cand in ctx.get("candidates", []):
            if cand["id"] == explicit_id:
                if cand["quota_group"] in blocked_groups or cand["id"] in disabled_profiles:
                    return None
                return cand
        cat_path = ctx.get("resolved_catalog_path") or ctx.get("catalog_path")
        if cat_path and Path(cat_path).is_file():
            cat = json.loads(Path(cat_path).read_text(encoding="utf-8"))
            for p in cat.get("profiles", []):
                if p.get("id") == explicit_id:
                    if p.get("availability") != "available":
                        return None
                    if p.get("quota_group") in blocked_groups or p.get("id") in disabled_profiles:
                        return None
                    return {k: p[k] for k in ("id", "executor", "model", "effort", "environment", "quota_group")}
        return None
    _, cand = _pick_next_candidate(ctx)
    return cand


def _run_verifier_once(config: RunnerConfig, run: dict, ctx: dict, spec: dict, cand: dict, attempt_num: int, now_fn) -> tuple[dict, dict, int, int, int, object]:
    role = spec["role"]
    started_at = int(now_fn())
    prompt = _build_verifier_prompt(
        ctx["task_snapshot"],
        spec,
        worker_result=ctx.get("last_worker_result"),
        current_sha=run["current_sha"],
    )
    rdir = _run_dir(config, run["run_id"])
    res = run_cli(
        CliRequest(
            run_id=run["run_id"],
            step_name=f"verify:{role}",
            repo_root=run["repo_root"],
            executor=cand["executor"],
            model=cand["model"],
            effort=cand.get("effort"),
            prompt=prompt,
            resume_session_id=None,
            output_schema_path=str(config.verifier_schema_path),
            timeout_sec=config.default_cli_timeout_sec,
            read_only=bool(spec["read_only"]),
            log_dir=str(rdir / "logs"),
            attempt=attempt_num,
            result_kind="verifier",
        ),
        config,
    )
    finished_at = int(now_fn())
    return spec, cand, attempt_num, started_at, finished_at, res


def _apply_verifier_outcomes(config: RunnerConfig, run: dict, ctx: dict, outcomes: list[tuple]) -> tuple[list[store.AttemptRecord], bool]:
    run_id = run["run_id"]
    results_map = dict(ctx.get("verification_results", {}))
    blocked_groups = list(ctx.get("blocked_quota_groups", []))
    disabled_profiles = list(ctx.get("disabled_profiles", []))
    quota_resets = list(ctx.get("quota_resets", []))
    attempt_records: list[store.AttemptRecord] = []
    needs_retry = False

    for spec, cand, attempt_num, started_at, finished_at, res in outcomes:
        role = spec["role"]
        attempt_records.append(
            store.AttemptRecord(
                step_name=f"verify:{role}",
                attempt=attempt_num,
                executor=cand["executor"],
                profile_id=cand["id"],
                model=cand["model"],
                quota_group=cand["quota_group"],
                cli_session_id=res.session_id,
                exit_code=res.exit_code,
                status=res.status,
                stdout_log_path=res.stdout_log_path,
                stderr_log_path=res.stderr_log_path,
                result_json=res.structured_output or ({"error": res.error_detail} if res.error_detail else None),
                started_at=started_at,
                finished_at=finished_at,
            )
        )
        if res.status == "ok":
            results_map[role] = res.structured_output
        elif res.status == "quota_429":
            cooldown = res.retry_after_sec if res.retry_after_sec and res.retry_after_sec > 0 else config.default_quota_cooldown_sec
            reset_ts = finished_at + cooldown
            if ctx.get("readiness_path"):
                integrations.update_readiness(
                    config,
                    readiness_path=ctx["readiness_path"],
                    event="quota_429",
                    quota_group=cand["quota_group"],
                    blocked_until=reset_ts,
                    source_run_id=run_id,
                    now=finished_at,
                )
            if cand["quota_group"] not in blocked_groups:
                blocked_groups.append(cand["quota_group"])
            quota_resets.append(reset_ts)
            needs_retry = True
        elif res.status == "auth_error":
            if ctx.get("readiness_path"):
                integrations.update_readiness(
                    config,
                    readiness_path=ctx["readiness_path"],
                    event="auth_error",
                    profile_id=cand["id"],
                    now=finished_at,
                )
            if cand["id"] not in disabled_profiles:
                disabled_profiles.append(cand["id"])
            needs_retry = True
        else:
            results_map[role] = {
                "role": role,
                "verdict": "blocked",
                "findings": [res.error_detail or res.status],
                "checked_sha": run["current_sha"],
                "evidence": [p for p in (res.stdout_log_path, res.stderr_log_path) if p],
                "unverified_items": [role],
                "next_action": "inspect verifier logs",
            }

    ctx["verification_results"] = results_map
    ctx["blocked_quota_groups"] = blocked_groups
    ctx["disabled_profiles"] = disabled_profiles
    ctx["quota_resets"] = quota_resets
    return attempt_records, needs_retry


def _handle_verifying(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    specs = list(ctx.get("verification_specs") or [])
    if not specs and ctx.get("verification_roles"):
        specs = [{"role": r, "read_only": True, "resources": [], "profile": None, "required": True} for r in ctx["verification_roles"]]
        ctx["verification_specs"] = specs

    completed_roles = set(ctx.get("verification_results", {}).keys())
    pending = [s for s in specs if s["role"] not in completed_roles]
    if not pending:
        return store.commit_step(
            conn,
            run_id,
            next_state="GATING",
            reason="verifying_complete",
            context=ctx,
            now=now,
        )

    parallel_specs = [
        s for s in pending
        if s.get("strategy", "standard") == "standard" and s["read_only"] and not s["resources"]
    ]
    specialized_specs = [s for s in pending if s.get("strategy", "standard") != "standard"]
    serial_specs = [
        s for s in pending
        if s.get("strategy", "standard") == "standard" and not (s["read_only"] and not s["resources"])
    ]

    if parallel_specs:
        assignments: list[tuple[dict, dict, int]] = []
        for spec in parallel_specs:
            cand = _pick_verifier_candidate(ctx, spec)
            if cand is None:
                resets = [r for r in ctx.get("quota_resets", []) if type(r) is int and r > now]
                if resets:
                    ctx["paused_from_state"] = "VERIFYING"
                    return store.commit_step(
                        conn,
                        run_id,
                        next_state="PAUSED_QUOTA",
                        reason="verifying_quota_exhausted",
                        context=ctx,
                        pause_reason="quota_exhausted",
                        resume_after=min(resets),
                        now=now,
                    )
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="BLOCKED",
                    reason="verifying_no_unblocked_candidates",
                    context=ctx,
                    now=now,
                )
            attempt_num = store.next_attempt_number(conn, run_id, f"verify:{spec['role']}")
            assignments.append((spec, cand, attempt_num))

        with ThreadPoolExecutor(max_workers=min(3, len(assignments))) as pool:
            futures = [
                pool.submit(_run_verifier_once, config, run, ctx, spec, cand, attempt_num, now_fn)
                for spec, cand, attempt_num in assignments
            ]
            outcomes = [fut.result() for fut in futures]

        attempt_records, needs_retry = _apply_verifier_outcomes(config, run, ctx, outcomes)
        end_now = int(now_fn())

        if needs_retry:
            still_pending = [s for s in parallel_specs if s["role"] not in ctx["verification_results"]]
            if all(_pick_verifier_candidate(ctx, s) is not None for s in still_pending):
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="VERIFYING",
                    reason="verifying_fallback_retry",
                    context=ctx,
                    attempt_records=attempt_records,
                    now=end_now,
                )
            resets = [r for r in ctx.get("quota_resets", []) if type(r) is int and r > end_now]
            if resets:
                ctx["paused_from_state"] = "VERIFYING"
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="PAUSED_QUOTA",
                    reason="verifying_quota_exhausted",
                    context=ctx,
                    pause_reason="quota_exhausted",
                    resume_after=min(resets),
                    attempt_records=attempt_records,
                    now=end_now,
                )
            return store.commit_step(
                conn,
                run_id,
                next_state="BLOCKED",
                reason="verifying_no_unblocked_candidates",
                context=ctx,
                attempt_records=attempt_records,
                now=end_now,
            )

        next_state = "GATING" if not (serial_specs or specialized_specs) else "VERIFYING"
        return store.commit_step(
            conn,
            run_id,
            next_state=next_state,
            reason="parallel_verifiers_completed" if (serial_specs or specialized_specs) else "verifying_complete",
            context=ctx,
            attempt_records=attempt_records,
            now=end_now,
        )

    if specialized_specs:
        spec = specialized_specs[0]
        res_keys = store.build_resource_keys(run["repo_root"], [], spec.get("resources", []))
        if res_keys:
            ok, conflicts = store.acquire_leases(
                conn,
                run_id=run_id,
                owner_step=f"verify:{spec['role']}",
                resource_keys=res_keys,
                now=now,
                ttl_sec=config.default_lease_ttl_sec,
            )
            if not ok:
                ctx["pending_approval_step"] = "VERIFYING"
                ctx["lease_conflicts"] = conflicts
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="PAUSED_APPROVAL",
                    reason="verifier_resource_lease_conflict",
                    context=ctx,
                    pause_reason="verifier_resource_conflict",
                    now=now,
                )

        try:
            attempt_records, outcome_kind, pause_reason = verifiers.run_specialized_verifier(
                conn,
                config,
                run,
                ctx,
                spec,
                pick_candidate_fn=_pick_verifier_candidate,
                next_attempt_fn=store.next_attempt_number,
                now_fn=now_fn,
            )
        finally:
            if res_keys:
                store.release_resource_keys(conn, run_id, res_keys)

        end_now = int(now_fn())
        if outcome_kind == "paused_approval":
            ctx["pending_approval_step"] = "VERIFYING"
            return store.commit_step(
                conn,
                run_id,
                next_state="PAUSED_APPROVAL",
                reason=pause_reason or "awaiting_external_verification",
                context=ctx,
                pause_reason=pause_reason or "awaiting_external_verification",
                attempt_records=attempt_records,
                now=end_now,
            )

        if outcome_kind in ("retry", "no_candidate"):
            if outcome_kind == "retry" and _pick_verifier_candidate(ctx, spec) is not None:
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="VERIFYING",
                    reason="verifying_substep_retry",
                    context=ctx,
                    attempt_records=attempt_records,
                    now=end_now,
                )
            resets = [r for r in ctx.get("quota_resets", []) if type(r) is int and r > end_now]
            if resets:
                ctx["paused_from_state"] = "VERIFYING"
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="PAUSED_QUOTA",
                    reason="verifying_quota_exhausted",
                    context=ctx,
                    pause_reason="quota_exhausted",
                    resume_after=min(resets),
                    attempt_records=attempt_records,
                    now=end_now,
                )
            return store.commit_step(
                conn,
                run_id,
                next_state="BLOCKED",
                reason="verifying_no_unblocked_candidates",
                context=ctx,
                attempt_records=attempt_records,
                now=end_now,
            )

        remaining_after = [s for s in specs if s["role"] not in ctx["verification_results"]]
        next_state = "GATING" if not remaining_after else "VERIFYING"
        return store.commit_step(
            conn,
            run_id,
            next_state=next_state,
            reason="verifying_complete" if not remaining_after else "specialized_verifier_completed",
            context=ctx,
            attempt_records=attempt_records,
            now=end_now,
        )

    # Serial / resource-scoped verifier
    spec = serial_specs[0]
    cand = _pick_verifier_candidate(ctx, spec)
    if cand is None:
        resets = [r for r in ctx.get("quota_resets", []) if type(r) is int and r > now]
        if resets:
            ctx["paused_from_state"] = "VERIFYING"
            return store.commit_step(
                conn,
                run_id,
                next_state="PAUSED_QUOTA",
                reason="verifying_quota_exhausted",
                context=ctx,
                pause_reason="quota_exhausted",
                resume_after=min(resets),
                now=now,
            )
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="verifying_no_unblocked_candidates",
            context=ctx,
            now=now,
        )

    res_keys = store.build_resource_keys(run["repo_root"], [], spec["resources"])
    if res_keys:
        ok, conflicts = store.acquire_leases(
            conn,
            run_id=run_id,
            owner_step=f"verify:{spec['role']}",
            resource_keys=res_keys,
            now=now,
            ttl_sec=config.default_lease_ttl_sec,
        )
        if not ok:
            ctx["pending_approval_step"] = "VERIFYING"
            ctx["lease_conflicts"] = conflicts
            return store.commit_step(
                conn,
                run_id,
                next_state="PAUSED_APPROVAL",
                reason="verifier_resource_lease_conflict",
                context=ctx,
                pause_reason="verifier_resource_conflict",
                now=now,
            )

    attempt_num = store.next_attempt_number(conn, run_id, f"verify:{spec['role']}")
    try:
        outcome = _run_verifier_once(config, run, ctx, spec, cand, attempt_num, now_fn)
    finally:
        if res_keys:
            store.release_resource_keys(conn, run_id, res_keys)

    attempt_records, needs_retry = _apply_verifier_outcomes(config, run, ctx, [outcome])
    end_now = int(now_fn())
    if needs_retry:
        if _pick_verifier_candidate(ctx, spec) is not None:
            return store.commit_step(
                conn,
                run_id,
                next_state="VERIFYING",
                reason="verifying_fallback_retry",
                context=ctx,
                attempt_records=attempt_records,
                now=end_now,
            )
        resets = [r for r in ctx.get("quota_resets", []) if type(r) is int and r > end_now]
        if resets:
            ctx["paused_from_state"] = "VERIFYING"
            return store.commit_step(
                conn,
                run_id,
                next_state="PAUSED_QUOTA",
                reason="verifying_quota_exhausted",
                context=ctx,
                pause_reason="quota_exhausted",
                resume_after=min(resets),
                attempt_records=attempt_records,
                now=end_now,
            )
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="verifying_no_unblocked_candidates",
            context=ctx,
            attempt_records=attempt_records,
            now=end_now,
        )

    remaining_after = [s for s in specs if s["role"] not in ctx["verification_results"]]
    next_state = "GATING" if not remaining_after else "VERIFYING"
    return store.commit_step(
        conn,
        run_id,
        next_state=next_state,
        reason="verifying_complete" if not remaining_after else "serial_verifier_completed",
        context=ctx,
        attempt_records=attempt_records,
        now=end_now,
    )


def _handle_gating(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    task = ctx["task_snapshot"]
    rdir = _run_dir(config, run_id)
    attempt = store.next_attempt_number(conn, run_id, "gate")

    failures = []
    gate_checks = {}
    warnings = []
    advisory_unverified = {}

    # 0. Check independent verifier results when verification specs are configured
    specs = ctx.get("verification_specs") or []
    if specs:
        v_results = ctx.get("verification_results") or {}
        v_summary = {}
        for spec in specs:
            role = spec["role"]
            vr = v_results.get(role)
            v_summary[role] = vr
            if vr is not None and vr.get("verdict") == "pass" and vr.get("unverified_items"):
                advisory_unverified[role] = list(vr["unverified_items"])
            if not spec.get("required", True):
                continue
            if vr is None or vr.get("verdict") != "pass":
                failures.append({
                    "gate": "verifying",
                    "role": role,
                    "verdict": vr.get("verdict") if vr else "missing",
                    "findings": vr.get("findings", []) if vr else [],
                    "evidence": vr.get("evidence", []) if vr else [],
                    "unverified_items": vr.get("unverified_items", []) if vr else [role],
                })
        gate_checks["verifying"] = v_summary
    gate_checks["advisory_unverified"] = advisory_unverified

    review_only = bool(ctx.get("review_only"))

    # 1. Check repo status & enforce write_paths scope
    status_changes: list[dict] = []
    rc_st, st_out, err_st = integrations.repo_status(config, run["repo_root"])
    if rc_st != 0 or not st_out or st_out.get("status") != "ok":
        failures.append({"gate": "repo_status", "reason": "repo_status_failed", "detail": err_st[:300]})
        cur_sha = run["current_sha"]
    else:
        res_st = st_out["result"]
        cur_sha = res_st["head"]
        status_changes = list(res_st.get("changes", []))
        unexpected = []
        if not review_only:
            for entry in status_changes:
                p = entry.get("path")
                if p and not _path_in_allowed_writes(p, task["write_paths"]):
                    unexpected.append(p)
                orig = entry.get("original_path")
                if orig and not _path_in_allowed_writes(orig, task["write_paths"]):
                    unexpected.append(orig)
        gate_checks["repo_status"] = {"head": cur_sha, "dirty": res_st.get("dirty"), "unexpected_paths": unexpected}
        if unexpected:
            failures.append({"gate": "write_scope", "reason": "unexpected_modified_paths", "paths": sorted(set(unexpected))})

    # 2. Check clean commit requirement & verify committed write_paths bytes match working tree
    profile = None
    profile_error: Exception | None = None
    try:
        profile = repo_profile.load_repo_profile(config, Path(run["repo_root"]))
    except (ValueError, OSError) as exc:
        profile_error = exc
    require_clean_commit = (
        False
        if review_only
        else (bool(ctx.get("require_clean_commit")) or bool((profile or {}).get("require_clean_commit")))
    )

    worker_out = ctx.get("last_worker_result") or {}
    commit_sha = worker_out.get("commit_sha")
    dirty = bool(gate_checks.get("repo_status", {}).get("dirty"))
    if require_clean_commit and "repo_status" in gate_checks:
        clean_commit_ok = (not dirty) and (cur_sha != run["base_sha"])
        gate_checks["clean_commit"] = {
            "required": True,
            "dirty": dirty,
            "base_sha": run["base_sha"],
            "head": cur_sha,
            "passed": clean_commit_ok,
        }
        if dirty:
            failures.append({
                "gate": "clean_commit",
                "reason": "working_tree_dirty",
                "head": cur_sha,
                "base_sha": run["base_sha"],
            })
        if cur_sha == run["base_sha"]:
            failures.append({
                "gate": "clean_commit",
                "reason": "no_new_commit_created",
                "head": cur_sha,
                "base_sha": run["base_sha"],
            })

    verify_rev = None
    if isinstance(commit_sha, str) and commit_sha.strip() and (commit_sha.strip() != run["base_sha"] or not dirty):
        verify_rev = commit_sha.strip()
    elif require_clean_commit and ("repo_status" in gate_checks) and not dirty and cur_sha != run["base_sha"]:
        verify_rev = cur_sha

    if verify_rev and task["write_paths"]:
        rc_vf, vf_out, err_vf = integrations.verify_files(config, run["repo_root"], verify_rev, task["write_paths"])
        gate_checks["verify_files"] = vf_out or {"error": err_vf[:300]}
        if rc_vf != 0:
            failures.append({"gate": "verify_files", "reason": "committed_bytes_mismatch_or_untracked", "revision": verify_rev})
        elif require_clean_commit:
            resolved_rev = (vf_out or {}).get("result", {}).get("revision")
            if resolved_rev and resolved_rev != cur_sha:
                failures.append({
                    "gate": "clean_commit",
                    "reason": "commit_sha_mismatch_head",
                    "commit_sha": verify_rev,
                    "head": cur_sha,
                })
                if "clean_commit" in gate_checks:
                    gate_checks["clean_commit"]["passed"] = False

    # 3. Run verification commands declared in plan
    verify_results = []
    for idx_cmd, cmd in enumerate(task.get("verification", [])):
        log_path = rdir / "logs" / f"gate-attempt-{attempt}-verify-{idx_cmd}.log"
        v_code, v_timeout = integrations.run_verification_command(
            cmd,
            repo_root=run["repo_root"],
            log_path=log_path,
            timeout_sec=config.default_gate_timeout_sec,
        )
        v_rec = {"command": cmd, "exit_code": v_code, "timed_out": v_timeout, "log_path": str(log_path)}
        if v_timeout or v_code != 0:
            failures.append({"gate": "verification", "reason": "verification_command_failed", **v_rec})
        else:
            log_fmt = integrations.detect_test_log_format(
                cmd, strict_unittest_log=bool(ctx.get("strict_unittest_log"))
            )
            if log_fmt:
                rc_tl, tl_out, _ = integrations.test_log(config, str(log_path), v_code, fmt=log_fmt)
                v_rec["test_log"] = tl_out
                if rc_tl != 0:
                    failures.append({"gate": "test_log", "reason": f"{log_fmt}_log_unverified", **v_rec})
        verify_results.append(v_rec)
    gate_checks["verification"] = verify_results

    # 4. Run acceptance-check if acceptance plan is attached
    if ctx.get("acceptance_plan_path"):
        rc_ac, ac_out, err_ac = integrations.acceptance_check(
            config,
            ctx["acceptance_plan_path"],
            ctx.get("acceptance_results_path"),
        )
        gate_checks["acceptance_check"] = ac_out or {"error": err_ac[:300]}
        if rc_ac != 0:
            failures.append({"gate": "acceptance_check", "reason": "acceptance_check_failed"})

    # 5. Run pm-packet check if handoff & selector results are attached
    if ctx.get("handoff_path") and ctx.get("selector_results_path"):
        rc_pm, pm_out, err_pm = integrations.pm_packet(
            config,
            plan_path=ctx["plan_path"],
            handoff_path=ctx["handoff_path"],
            results_path=ctx["selector_results_path"],
            allow_simulation=bool(ctx.get("allow_simulation_packet")),
        )
        gate_checks["pm_packet"] = pm_out or {"error": err_pm[:300]}
        if rc_pm != 0:
            failures.append({"gate": "pm_packet", "reason": "pm_packet_failed"})

    # 6. Run repository invariant rules & companion path rules matched in gating scope
    touched_base_sha = ctx.get("review_base_sha") or run["base_sha"]
    touched_paths_set: set[str] = set(_git_name_only_paths(run["repo_root"], ["diff", "--name-only", "-z", touched_base_sha]))
    if touched_base_sha != run["base_sha"]:
        touched_paths_set.update(_git_name_only_paths(run["repo_root"], ["diff", "--name-only", "-z", run["base_sha"]]))
    for entry in status_changes:
        p = entry.get("path")
        if isinstance(p, str) and p.strip():
            touched_paths_set.add(p.strip())
        orig = entry.get("original_path")
        if isinstance(orig, str) and orig.strip():
            touched_paths_set.add(orig.strip())
    for wp in task.get("write_paths", []):
        if isinstance(wp, str) and wp.strip():
            touched_paths_set.add(wp.strip())

    invariant_results = []
    companion_results = []
    if profile_error is not None:
        gate_checks["repo_invariants"] = [{"error": str(profile_error)}]
        failures.append({
            "gate": "repo_invariants",
            "rule": "repo_profile",
            "reason": "invalid_repo_profile",
            "error": str(profile_error),
        })
    else:
        sorted_touched = sorted(touched_paths_set)
        matched_invariants = repo_profile.match_invariant_rules(profile, sorted_touched, scope="gating")
        inv_idx = 0
        ledger_policy = (profile or {}).get("missing_ledger", "warn")
        for rule in matched_invariants:
            for cmd in rule.get("commands", []):
                log_path = rdir / "logs" / f"gate-attempt-{attempt}-invariant-{inv_idx}.log"
                code, timed_out = integrations.run_verification_command(
                    f"export OMB_MISSING_LEDGER={ledger_policy} OMB_DIFF_BASE={shlex.quote(touched_base_sha)}; " + cmd,
                    repo_root=run["repo_root"],
                    log_path=log_path,
                    timeout_sec=config.default_gate_timeout_sec,
                )
                inv_rec = {
                    "rule": rule["name"],
                    "command": cmd,
                    "exit_code": code,
                    "timed_out": timed_out,
                    "log_path": str(log_path),
                }
                invariant_results.append(inv_rec)
                if timed_out or code != 0:
                    issues = warnings if rule.get("enforcement") == "warn" else failures
                    issues.append({"gate": "repo_invariants", **inv_rec})
                elif log_path.is_file() and "OMB_WARNING: missing findings ledger:" in log_path.read_text(errors="replace"):
                    warnings.append({"gate": "repo_invariants", "reason": "missing_findings_ledger", **inv_rec})
                inv_idx += 1
        gate_checks["repo_invariants"] = invariant_results

        companion_results = repo_profile.evaluate_companion_path_rules(profile, sorted_touched, scope="gating")
        for crec in companion_results:
            if not crec["passed"]:
                issues = warnings if crec["enforcement"] == "warn" else failures
                issues.append({
                    "gate": "companion_paths",
                    "rule": crec["rule"],
                    "reason": "missing_required_companion_path",
                    "message": crec["message"],
                    "matched_trigger_paths": crec["matched_trigger_paths"],
                    "require_any_paths": crec["require_any_paths"],
                })
        if companion_results:
            gate_checks["companion_paths"] = companion_results

    ctx["gate_summary"] = {
        "passed": not failures,
        "checks": gate_checks,
        "failures": failures,
        "warnings": warnings,
        "advisory_unverified": advisory_unverified,
    }
    finished_at = int(now_fn())
    attempt_rec = store.AttemptRecord(
        step_name="gate",
        attempt=attempt,
        executor="omb-common",
        status="ok" if not failures else "failed",
        exit_code=0 if not failures else 1,
        result_json=ctx["gate_summary"],
        started_at=now,
        finished_at=finished_at,
    )

    if not failures:
        return store.commit_step(
            conn,
            run_id,
            next_state="DONE",
            reason="all_gates_passed",
            context=ctx,
            current_sha=cur_sha,
            attempt_record=attempt_rec,
            now=finished_at,
        )

    if run["retry_count"] < run["max_retries"]:
        ctx["fix_feedback"] = {"failures": failures}
        return store.commit_step(
            conn,
            run_id,
            next_state="FIX_LOOP",
            reason="gate_failed_scheduling_fix",
            context=ctx,
            current_sha=cur_sha,
            attempt_record=attempt_rec,
            now=finished_at,
        )

    return store.commit_step(
        conn,
        run_id,
        next_state="BLOCKED",
        reason="gate_failed_max_retries_exceeded",
        context=ctx,
        current_sha=cur_sha,
        attempt_record=attempt_rec,
        now=finished_at,
    )


def _handle_fix_loop(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    ctx = dict(run["context"])
    ctx["active_candidate_idx"] = 0
    ctx["verification_results"] = {}
    ctx["verifier_substeps"] = {}
    ctx["gui_results_submitted"] = False
    return store.commit_step(
        conn,
        run["run_id"],
        next_state="EXECUTING",
        reason="retry_with_gate_feedback",
        context=ctx,
        retry_count=run["retry_count"] + 1,
        now=now,
    )


HANDLERS = {
    "INIT": _handle_init,
    "PLAN_VALIDATED": _handle_plan_validated,
    "MODEL_SELECTED": _handle_model_selected,
    "EXECUTING": _handle_executing,
    "VERIFYING": _handle_verifying,
    "GATING": _handle_gating,
    "FIX_LOOP": _handle_fix_loop,
}


def drive(conn, config: RunnerConfig, run_id: str, *, now_fn=time.time) -> dict:
    while True:
        run = store.load_run(conn, run_id)
        if run["state"] in store.TERMINAL_OR_PAUSED:
            return build_summary(conn, run_id)
        handler = HANDLERS[run["state"]]
        handler(conn, config, run, now_fn)


def resume_run(conn, config: RunnerConfig, run_id: str, *, now_fn=time.time) -> dict:
    now = int(now_fn())
    run = store.load_run(conn, run_id)
    if run["state"] == "PAUSED_QUOTA":
        if run["resume_after"] is not None and now < run["resume_after"]:
            return build_summary(conn, run_id)
        ctx = dict(run["context"])
        task = ctx["task_snapshot"]
        ctx["blocked_quota_groups"] = list(task.get("blocked_quota_groups", []))
        ctx["quota_resets"] = []
        ctx["active_candidate_idx"] = 0
        target_state = ctx.get("paused_from_state") or "EXECUTING"
        ctx["paused_from_state"] = None

        keys = store.build_resource_keys(run["repo_root"], task["write_paths"], task["resources"])
        ok, conflicts = store.acquire_leases(
            conn,
            run_id=run_id,
            owner_step=target_state,
            resource_keys=keys,
            now=now,
            ttl_sec=config.default_lease_ttl_sec,
        )
        if not ok:
            ctx["pending_approval_step"] = target_state if target_state == "VERIFYING" else "MODEL_SELECTED"
            ctx["lease_conflicts"] = conflicts
            store.commit_step(
                conn,
                run_id,
                next_state="PAUSED_APPROVAL",
                reason="resource_lease_conflict_on_quota_resume",
                context=ctx,
                pause_reason="resource_conflict",
                now=now,
            )
            return build_summary(conn, run_id)

        store.commit_step(
            conn,
            run_id,
            next_state=target_state,
            reason="quota_cooldown_elapsed_resume",
            context=ctx,
            pause_reason=None,
            resume_after=None,
            now=now,
        )
    return drive(conn, config, run_id, now_fn=now_fn)


def approve_run(
    conn,
    config: RunnerConfig,
    run_id: str,
    *,
    note: str | None = None,
    acceptance_plan_path: str | None = None,
    acceptance_results_path: str | None = None,
    run_now: bool = False,
    now_fn=time.time,
) -> dict:
    now = int(now_fn())
    run = store.load_run(conn, run_id)
    if run["state"] != "PAUSED_APPROVAL":
        raise RunnerError(f"run_not_paused_for_approval:{run['state']}")
    ctx = dict(run["context"])
    if note:
        ctx["human_note"] = note
    if acceptance_plan_path:
        ctx["acceptance_plan_path"] = str(Path(acceptance_plan_path).resolve())
    if acceptance_results_path:
        ctx["acceptance_results_path"] = str(Path(acceptance_results_path).resolve())
        ctx["gui_results_submitted"] = True
    ctx["dry_run"] = False
    pending = ctx.get("pending_approval_step") or "MODEL_SELECTED"

    if pending == "PLAN_VALIDATED":
        next_state = "PLAN_VALIDATED"
    else:
        task = ctx["task_snapshot"]
        keys = store.build_resource_keys(run["repo_root"], task["write_paths"], task["resources"])
        target_step = "VERIFYING" if pending == "VERIFYING" else "EXECUTING"
        ok, conflicts = store.acquire_leases(
            conn,
            run_id=run_id,
            owner_step=target_step,
            resource_keys=keys,
            now=now,
            ttl_sec=config.default_lease_ttl_sec,
        )
        if not ok:
            ctx["lease_conflicts"] = conflicts
            raise RunnerError("resource_lease_conflict_on_approve")
        next_state = target_step

    ctx["pending_approval_step"] = None
    ctx["question"] = None
    store.commit_step(
        conn,
        run_id,
        next_state=next_state,
        reason="operator_approved",
        context=ctx,
        authorized=True,
        pause_reason=None,
        resume_after=None,
        now=now,
    )
    if run_now:
        return drive(conn, config, run_id, now_fn=now_fn)
    return build_summary(conn, run_id)


def cancel_run(conn, run_id: str, *, reason: str, now_fn=time.time) -> dict:
    now = int(now_fn())
    run = store.load_run(conn, run_id)
    if run["state"] in store.TERMINAL_STATES:
        raise RunnerError(f"cannot_cancel_terminal_state:{run['state']}")
    if run["state"] not in store.PAUSED_STATES:
        raise RunnerError(f"cancel_requires_paused_state:{run['state']}")
    store.commit_step(
        conn,
        run_id,
        next_state="CANCELLED",
        reason=reason,
        context=dict(run["context"]),
        pause_reason=None,
        resume_after=None,
        now=now,
    )
    return build_summary(conn, run_id)


def build_summary(conn, run_id: str) -> dict:
    run = store.load_run(conn, run_id)
    ctx = run["context"]
    attempts = store.list_step_attempts(conn, run_id)
    last_attempt = attempts[-1] if attempts else None
    worker_out = ctx.get("last_worker_result")
    advisory_unverified = (ctx.get("gate_summary") or {}).get("advisory_unverified")
    return {
        "schema_version": 1,
        "tool_version": __version__,
        "run_id": run["run_id"],
        "plan_id": run["plan_id"],
        "task_id": run["task_id"],
        "selector_task_id": run["selector_task_id"],
        "repo_root": run["repo_root"],
        "base_sha": run["base_sha"],
        "current_sha": run["current_sha"],
        "state": run["state"],
        "retry_count": run["retry_count"],
        "authorized": run["authorized"],
        "pause_reason": run["pause_reason"],
        "resume_after": run["resume_after"],
        "question": ctx.get("question"),
        "last_attempt": {
            "step_name": last_attempt["step_name"],
            "attempt": last_attempt["attempt"],
            "executor": last_attempt["executor"],
            "profile_id": last_attempt["profile_id"],
            "status": last_attempt["status"],
            "exit_code": last_attempt["exit_code"],
        } if last_attempt else None,
        "worker_result": worker_out,
        "verification_results": ctx.get("verification_results") or {},
        "gate_summary": ctx.get("gate_summary"),
        **({"advisory_unverified": advisory_unverified} if advisory_unverified else {}),
        "updated_at": run["updated_at"],
    }


def _git_name_only_paths(repo_root: str | Path, git_args: list[str]) -> list[str]:
    """Run a NUL-delimited, unquoted git `--name-only -z` query and return repo-relative paths."""
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.quotePath=false", "-C", str(repo_root), *git_args],
        capture_output=True,
        text=True,
        env=repo_profile.clean_git_env(),
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    return [entry for entry in proc.stdout.split("\0") if entry]


def _sh_double_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _is_dirty_review_only_run(run: dict) -> bool:
    ctx = run.get("context") or {}
    if not ctx.get("review_only"):
        return False
    gate_repo = ((ctx.get("gate_summary") or {}).get("checks") or {}).get("repo_status") or {}
    return gate_repo.get("dirty") is True


def _has_passing_branch_deep_review(done_run: dict, branch_merge_base: str) -> bool:
    ctx = done_run.get("context") or {}
    gate_repo = ((ctx.get("gate_summary") or {}).get("checks") or {}).get("repo_status") or {}
    if gate_repo.get("dirty") is True:
        return False
    specs = ctx.get("verification_specs") or []
    results = ctx.get("verification_results") or {}
    for spec in specs:
        if spec.get("strategy") != "code-review-deep":
            continue
        vr = results.get(spec["role"])
        if not isinstance(vr, dict) or vr.get("verdict") != "pass":
            continue
        covered_base = vr.get("review_base_sha") or ctx.get("review_base_sha") or done_run.get("base_sha")
        if covered_base == branch_merge_base:
            return True
    return False


def verify_push(
    conn,
    config: RunnerConfig,
    *,
    repo_root: str,
    sha: str | None = None,
    target_ref: str | None = None,
    base_ref: str | None = None,
) -> dict:
    repo_path = Path(repo_root).resolve()
    if not repo_path.is_dir():
        raise RunnerError(f"invalid_repo_root:{repo_root}")

    git_env = repo_profile.clean_git_env()
    rev_spec = f"{sha or 'HEAD'}^{{commit}}"
    rev_proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_path), "rev-parse", "--verify", rev_spec],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=15,
        check=False,
    )
    resolved_sha = (rev_proc.stdout or "").strip()
    if rev_proc.returncode != 0 or not resolved_sha:
        raise RunnerError(f"invalid_git_revision:{sha or 'HEAD'}")

    canonical_root = repo_profile.resolve_canonical_repo_root(repo_path)
    warnings = []
    base_payload = {
        "warnings": warnings,
        "schema_version": 1,
        "tool_version": __version__,
        "sha": resolved_sha,
        "canonical_repo_root": str(canonical_root),
        "target_ref": target_ref,
    }

    runs = store.list_runs_for_canonical_repo(conn, str(canonical_root), str(repo_path))
    all_done_runs = [r for r in runs if r["state"] == "DONE" and r["current_sha"] == resolved_sha]
    done_runs = [r for r in all_done_runs if not _is_dirty_review_only_run(r)]
    if not done_runs:
        if all_done_runs:
            reason = "review_only_run_was_dirty"
        else:
            other_runs = [r for r in runs if r["current_sha"] == resolved_sha]
            reason = f"non_done_run_sha:{other_runs[0]['state']}" if other_runs else "missing_done_run_for_sha"
        return {
            **base_payload,
            "status": "blocked",
            "passed": False,
            "matched_done_run_id": None,
            "reason": reason,
            "invariant_results": [],
        }

    done_run = done_runs[0]
    matched_done_run_id = done_run["run_id"]
    profile = repo_profile.load_repo_profile(config, repo_path)

    effective_branch_base_ref = (
        base_ref.strip()
        if isinstance(base_ref, str) and base_ref.strip()
        else ((profile or {}).get("branch_base_ref") or None)
    )
    branch_merge_base = (
        repo_profile.resolve_merge_base(repo_path, effective_branch_base_ref, resolved_sha)
        if effective_branch_base_ref
        else None
    )

    touched_paths_set: set[str] = set()
    done_base_sha = done_run.get("base_sha")
    if done_base_sha:
        touched_paths_set.update(_git_name_only_paths(repo_path, ["diff", "--name-only", "-z", done_base_sha, resolved_sha]))
    if branch_merge_base and branch_merge_base != resolved_sha:
        touched_paths_set.update(_git_name_only_paths(repo_path, ["diff", "--name-only", "-z", branch_merge_base, resolved_sha]))
    touched_paths_set.update(
        _git_name_only_paths(repo_path, ["diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--root", "-z", resolved_sha])
    )

    if (profile or {}).get("require_branch_review_on_push") is True:
        if not effective_branch_base_ref or not branch_merge_base:
            return {
                **base_payload,
                "status": "blocked",
                "passed": False,
                "matched_done_run_id": matched_done_run_id,
                "reason": "branch_base_ref_unresolved_for_branch_review",
                "invariant_results": [],
            }
        if branch_merge_base != resolved_sha:
            branch_review_run = next(
                (r for r in done_runs if _has_passing_branch_deep_review(r, branch_merge_base)),
                None,
            )
            if branch_review_run is None:
                return {
                    **base_payload,
                    "status": "blocked",
                    "passed": False,
                    "matched_done_run_id": matched_done_run_id,
                    "branch_base_ref": effective_branch_base_ref,
                    "branch_merge_base": branch_merge_base,
                    "reason": "missing_branch_wide_code_review",
                    "next_action": f"omb-runner review --repo {repo_path} --base {effective_branch_base_ref} --verify-deep-code --live-selector",
                    "invariant_results": [],
                }
            matched_done_run_id = branch_review_run["run_id"]

    sorted_touched = sorted(touched_paths_set)
    companion_results = repo_profile.evaluate_companion_path_rules(profile, sorted_touched, scope="push")
    warnings.extend(c for c in companion_results if not c["passed"] and c["enforcement"] == "warn")
    failed_companion = next((c for c in companion_results if not c["passed"] and c["enforcement"] == "block"), None)
    if failed_companion is not None:
        return {
            **base_payload,
            "status": "blocked",
            "passed": False,
            "matched_done_run_id": matched_done_run_id,
            "reason": f"companion_path_rule_failed:{failed_companion['rule']}",
            "companion_path_results": companion_results,
            "invariant_results": [],
        }

    matched_rules = repo_profile.match_invariant_rules(profile, sorted_touched, scope="push")
    invariant_results: list[dict] = []
    failed_rule_name: str | None = None

    if matched_rules:
        ledger_policy = (profile or {}).get("missing_ledger", "warn")
        unset_prefix = f"unset {' '.join(repo_profile.GIT_REPO_ENV_VARS)}; export OMB_MISSING_LEDGER={ledger_policy}; "
        diff_base = branch_merge_base or done_base_sha or resolved_sha
        unset_prefix += f"export OMB_DIFF_BASE={shlex.quote(diff_base)}; "
        with tempfile.TemporaryDirectory(prefix="omb-verify-push-") as tmpdir:
            tmp_root = Path(tmpdir)
            wt_dir = tmp_root / "worktree"
            logs_dir = tmp_root / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

            add_proc = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(repo_path), "worktree", "add", "--detach", str(wt_dir), resolved_sha],
                capture_output=True,
                text=True,
                env=git_env,
                timeout=60,
                check=False,
            )
            if add_proc.returncode != 0:
                raise RunnerError(f"verify_push_worktree_add_failed:{(add_proc.stderr or add_proc.stdout).strip()[:300]}")

            try:
                inv_idx = 0
                for rule in matched_rules:
                    for cmd in rule.get("commands", []):
                        log_path = logs_dir / f"push-invariant-{inv_idx}.log"
                        code, timed_out = integrations.run_verification_command(
                            unset_prefix + cmd,
                            repo_root=str(wt_dir),
                            log_path=log_path,
                            timeout_sec=config.default_gate_timeout_sec,
                        )
                        output_tail = ""
                        if log_path.is_file():
                            output_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-500:]
                        invariant_results.append({
                            "rule": rule["name"],
                            "command": cmd,
                            "exit_code": code,
                            "timed_out": timed_out,
                            "output_tail": output_tail,
                        })
                        inv_idx += 1
                        if timed_out or code != 0:
                            if rule.get("enforcement") == "warn":
                                warnings.append(invariant_results[-1])
                            elif failed_rule_name is None:
                                failed_rule_name = rule["name"]
                        elif "OMB_WARNING: missing findings ledger:" in output_tail:
                            warnings.append({"reason": "missing_findings_ledger", **invariant_results[-1]})
            finally:
                verifiers._cleanup_isolated_worktree(repo_path, wt_dir)

    if failed_rule_name is not None:
        return {
            **base_payload,
            "status": "blocked",
            "passed": False,
            "matched_done_run_id": matched_done_run_id,
            "reason": f"repo_invariant_failed:{failed_rule_name}",
            "invariant_results": invariant_results,
        }

    return {
        **base_payload,
        "status": "ok",
        "passed": True,
        "matched_done_run_id": matched_done_run_id,
        "reason": "verified",
        **({"companion_path_results": companion_results} if companion_results else {}),
        "invariant_results": invariant_results,
    }


def install_pre_push_hook(
    config: RunnerConfig,
    *,
    repo_root: str,
    force: bool = False,
) -> dict:
    repo_path = Path(repo_root).resolve()
    if not repo_path.is_dir():
        raise RunnerError(f"invalid_repo_root:{repo_root}")

    git_common_dir = repo_profile.resolve_git_common_dir(repo_path)
    if git_common_dir is None:
        raise RunnerError(f"not_a_git_repository:{repo_root}")

    canonical_root = git_common_dir.parent.resolve() if git_common_dir.name == ".git" else git_common_dir.resolve()
    hooks_dir = git_common_dir / "hooks"
    if hooks_dir.is_symlink():
        raise RunnerError(f"refusing_symlink_hooks_dir:{hooks_dir}")
    hooks_dir.mkdir(parents=True, exist_ok=True)

    hook_path = hooks_dir / "pre-push"
    if hook_path.is_symlink():
        raise RunnerError(f"refusing_symlink_pre_push_hook:{hook_path}")

    marker = "# omb-runner-managed-pre-push"
    existed = hook_path.exists()
    if existed:
        if not hook_path.is_file():
            raise RunnerError(f"pre_push_hook_not_regular_file:{hook_path}")
        existing_text = hook_path.read_text(encoding="utf-8", errors="replace")
        if not force and marker not in existing_text:
            raise RunnerError(f"existing_pre_push_hook_refused_without_force:{hook_path}")

    local_bin = (config.runner_root / "bin" / "omb-runner").resolve()
    runner_bin = str(local_bin) if local_bin.is_file() else (shutil.which("omb-runner") or str(local_bin))
    state_dir_str = str(config.state_dir.resolve())
    db_path_str = str(config.db_path.resolve())
    unset_vars = " ".join(repo_profile.GIT_REPO_ENV_VARS)

    script = (
        "#!/bin/sh\n"
        f"{marker}\n"
        "set -eu\n"
        f"unset {unset_vars}\n"
        "\n"
        'ZERO_SHA="0000000000000000000000000000000000000000"\n'
        'ZERO_SHA256="0000000000000000000000000000000000000000000000000000000000000000"\n'
        "\n"
        'while IFS=\' \' read -r local_ref local_sha remote_ref remote_sha || [ -n "${local_ref:-}" ]; do\n'
        '  [ -z "${local_sha:-}" ] && continue\n'
        '  if [ "$local_sha" = "$ZERO_SHA" ] || [ "$local_sha" = "$ZERO_SHA256" ]; then\n'
        "    continue\n"
        "  fi\n"
        f"  {_sh_double_quote(runner_bin)} --state-dir {_sh_double_quote(state_dir_str)} --db {_sh_double_quote(db_path_str)} "
        'verify-push --repo "$(pwd)" --sha "$local_sha" --target-ref "$remote_ref"\n'
        "done\n"
    )

    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(hook_path, flags, 0o755)
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with stream:
        stream.write(script)
    os.chmod(hook_path, 0o755)

    return {
        "schema_version": 1,
        "tool_version": __version__,
        "status": "ok",
        "hook_path": str(hook_path),
        "canonical_repo_root": str(canonical_root),
        "runner_bin": runner_bin,
        "state_dir": state_dir_str,
        "db_path": db_path_str,
        "overwritten": existed,
    }
