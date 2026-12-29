"""Deterministic state machine handlers and execution loop for omb-runner."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time

from . import __version__, merge_gui, selection_policy
from .selection_policy import next_candidate as _pick_next_candidate
from .adapters import CliRequest
from .cli_runner import run_cli
from .config import RunnerConfig
from . import capacity, integrations
from .preflight import review_evidence_lines
from .prompts import (
    FIX_RETRY_GUIDANCE,
    _build_verifier_prompt,
    _build_worker_prompt,
    _review_gate_summary,
)
from . import spec_successors
from .push_gate import (
    RunnerError,
    _compute_spec_change_fingerprint,
    _git_modified_or_deleted_paths,
    _git_name_only_paths,
    _has_passing_branch_deep_review,
    _has_valid_spec_change_approval,
    _is_dirty_review_only_run,
    _sh_double_quote,
    install_pre_push_hook,
    verify_push,
)
from . import repo_profile
from . import review_cache
from . import store
from . import work_items
from . import verification_policy
from . import verifiers
from .verifiers.code_review import preserve_exhausted_deep_reviews
from .verifiers.common import collect_changed_paths, snapshot_ignored_paths, spec_copy_ignored_paths
from .verifiers.merge_findings import (
    MERGE_FINDINGS_VERSION,
    collect_blocking_findings,
    collect_merge_finder_defects,
)


def _is_retryable_diff_incomplete_merge(previous: dict) -> bool:
    """Return True only when a BLOCKED merge run failed solely due to transient diff capture failure
    with no completed Finder findings, SHA/evidence defects, or non-pass verdicts that would be lost on retry."""
    if previous.get("state") != "BLOCKED":
        return False
    prior_ctx = previous.get("context") or {}
    failures = (prior_ctx.get("gate_summary") or {}).get("failures") or []
    if not failures:
        return False
    v_results = prior_ctx.get("verification_results") or {}
    substeps = prior_ctx.get("verifier_substeps") or {}
    merge = prior_ctx.get("merge_candidate") or {}
    expected_sha = merge.get("candidate_sha") or previous.get("current_sha")
    changed_paths = (prior_ctx.get("verification_plan") or {}).get("changed_paths")
    failed_roles: set[str] = set()
    for failure in failures:
        if failure.get("gate") != "verifying":
            return False
        role = failure.get("role")
        vr = v_results.get(role) if isinstance(role, str) else None
        if not isinstance(vr, dict):
            return False
        if vr.get("verdict") != "unverified" or vr.get("incomplete_reason") != "merge_review_diff_incomplete":
            return False
        if vr.get("findings") != ["merge_review_diff_incomplete"]:
            return False
        if vr.get("unverified_items") != ["merge_review_diff_incomplete"]:
            return False
        role_sub = substeps.get(role)
        finders_done = role_sub.get("finders") if isinstance(role_sub, dict) else None
        if isinstance(finders_done, dict) and finders_done:
            if not isinstance(expected_sha, str) or not expected_sha:
                return False
            if not isinstance(changed_paths, list) or not changed_paths:
                return False
            if collect_blocking_findings(finders_done, expected_sha=expected_sha):
                return False
            defect_findings, defect_unverified = collect_merge_finder_defects(
                finders_done,
                expected_sha=expected_sha,
                changed_files=changed_paths,
            )
            if defect_findings or defect_unverified:
                return False
            for finder_res in finders_done.values():
                if not isinstance(finder_res, dict) or finder_res.get("verdict") != "pass":
                    return False
                if finder_res.get("findings") or finder_res.get("unverified_items"):
                    return False
        failed_roles.add(role)
    for role, vr in v_results.items():
        if role not in failed_roles and (not isinstance(vr, dict) or vr.get("verdict") != "pass"):
            return False
    return True


def _is_stale_merge_run(ctx: dict, *, completed: bool = False) -> bool:
    merge = ctx.get("merge_candidate")
    if not merge:
        return False
    if merge.get("merge_findings_version") != MERGE_FINDINGS_VERSION:
        return True
    v_results = ctx.get("verification_results") or {}
    for spec in ctx.get("verification_specs") or []:
        if not spec.get("required", True) or spec.get("strategy") != "code-review-deep":
            continue
        vr = v_results.get(spec["role"])
        if vr is None:
            if completed:
                return True
            continue
        if vr.get("verdict") == "pass" and (
            vr.get("merge_findings_version") != MERGE_FINDINGS_VERSION
            or vr.get("synthesizer_skipped")
        ):
            return True
    return False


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


ESCALATE_FROM_RETRY = 2  # from the 2nd gate-failure retry, prefer a stronger exec profile
LIGHT_FIX_MAX_SHOULD_FIX = 2  # <= 2 SHOULD_FIX (with 0 BLOCKER) qualifies for lightweight fix routing
LIGHT_FIX_TARGET_TIER = 2  # Tier-2 coding worker target when downgrading mechanical/light Tier-3 fixes

_BLOCKER_FINDING_RE = re.compile(
    r"^\s*(?:\[\s*)?(?:BLOCKER|CRITICAL|MUST[_ -]?FIX)(?:\s*\])?(?:\s*[:\-—]|\b)",
    re.IGNORECASE,
)
_SHOULD_FIX_FINDING_RE = re.compile(
    r"^\s*(?:\[\s*)?SHOULD[_ -]?FIX(?:\s*\])?(?:\s*[:\-—]|\b)",
    re.IGNORECASE,
)
_NIT_FINDING_RE = re.compile(
    r"^\s*(?:\[\s*)?NIT(?:\s*\])?(?:\s*[:\-—]|\b)",
    re.IGNORECASE,
)
_LIGHT_VERIFICATION_CMD_RE = re.compile(
    r"(?:\blint\b|eslint|prettier|ruff|flake8|black\s+--check|isort\s+--check|"
    r"check-dead-assets|check-task-evidence|check-reader-contracts|"
    r"openspec\s+validate|git\s+diff\s+--check|link-docs\.mjs\s+--check)",
    re.IGNORECASE,
)
_MECHANICAL_GATES = frozenset({"clean_commit", "verify_files", "write_scope"})
_LIGHT_REVIEW_ROLES = frozenset({"code-reviewer", "docs-auditor"})


def _resolve_selector_paths(
    config: RunnerConfig,
    *,
    catalog_path: str | None,
    readiness_path: str | None,
    selector_state_path: str | None,
) -> tuple[str, str | None, str]:
    resolved_cat = str(Path(catalog_path).resolve()) if catalog_path else str(config.default_catalog)
    resolved_readiness = (
        str(Path(readiness_path).resolve())
        if readiness_path
        else (str(config.default_readiness) if config.default_readiness.is_file() else None)
    )
    resolved_sel_state = (
        str(Path(selector_state_path).resolve())
        if selector_state_path
        else str(config.default_selector_state)
    )
    return resolved_cat, resolved_readiness, resolved_sel_state


def _build_initial_context(
    *,
    target_repo: str,
    plan_path: str | None,
    review_only: bool,
    review_base_ref: str | None,
    review_base_sha: str | None,
    acceptance_plan_path: str | None,
    acceptance_results_path: str | None,
    handoff_path: str | None,
    selector_results_path: str | None,
    allow_simulation_packet: bool,
    catalog_path: str,
    readiness_path: str | None,
    selector_state_path: str,
    decision_file: str | None,
    live_selector: bool,
    dry_run: bool,
    strict_unittest_log: bool,
    require_clean_commit: bool,
    task_snapshot: dict,
    selector_input: dict,
    blocked_quota_groups: list[str],
    verification_specs: list[dict],
    authorize_live_gui: bool,
) -> dict:
    return {
        "schema_version": 1,
        "canonical_repo_root": str(repo_profile.resolve_canonical_repo_root(Path(target_repo))),
        "plan_path": plan_path,
        "review_only": review_only,
        "review_base_ref": review_base_ref,
        "review_base_sha": review_base_sha,
        "acceptance_plan_path": str(Path(acceptance_plan_path).resolve()) if acceptance_plan_path else None,
        "acceptance_results_path": str(Path(acceptance_results_path).resolve()) if acceptance_results_path else None,
        "handoff_path": str(Path(handoff_path).resolve()) if handoff_path else None,
        "selector_results_path": str(Path(selector_results_path).resolve()) if selector_results_path else None,
        "allow_simulation_packet": bool(allow_simulation_packet),
        "catalog_path": catalog_path,
        "resolved_catalog_path": None,
        "readiness_path": readiness_path,
        "selector_state_path": selector_state_path,
        "decision_file": str(Path(decision_file).resolve()) if decision_file else None,
        "live_selector": bool(live_selector),
        "dry_run": bool(dry_run),
        "strict_unittest_log": bool(strict_unittest_log),
        "require_clean_commit": bool(require_clean_commit),
        "task_snapshot": task_snapshot,
        "selector_input": selector_input,
        "candidates": [],
        "active_candidate_idx": 0,
        "blocked_quota_groups": list(blocked_quota_groups),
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
        "live_gui_authorized": bool(authorize_live_gui),
        "gui_background_completed": False,
        "gui_background_results_path": None,
        "gui_passed_cases": {},
        "gui_deferred_cases": [],
        "gui_built_sha": None,
    }


def _policy_paths(repo: str, base_sha: str, head_sha: str | None = None, *, merge: bool = False) -> list[str] | None:
    # Share canonical Git diff path collection with merge review evidence.
    try:
        return collect_changed_paths(repo, base_sha, head_sha, merge=merge)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _verification_plan(policy, stage, changed_paths, explicit_specs, base_sha):
    plan = verification_policy.build_plan(
        policy, stage=stage, changed_paths=changed_paths, review_base=base_sha,
    )
    by_role = {spec["role"]: spec for spec in plan["verification_specs"]}
    for spec in explicit_specs:
        role = spec["role"]
        if stage != "merge" and spec["strategy"] != "gui-external" and not (spec.get("profile") or spec.get("selection")):
            raise RunnerError(f"policy_explicit_verifier_requires_profile:{role}")
        if role in by_role and by_role[role] != spec:
            raise RunnerError(f"explicit_verifier_conflicts_with_policy:{role}")
        by_role[role] = spec
    plan["verification_specs"] = list(by_role.values())
    return plan


def _read_plan_task(plan_path: str, task_id: str) -> tuple[Path, dict, dict]:
    plan_file = Path(plan_path).resolve()
    if not plan_file.is_file():
        raise RunnerError("plan_file_not_found")
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    matches = [t for t in plan.get("tasks", []) if isinstance(t, dict) and t.get("task_id") == task_id]
    if not matches:
        raise RunnerError(f"task_id_not_found:{task_id}")
    if len(matches) > 1:
        raise RunnerError(f"ambiguous_task_id:{task_id}")
    work_items.planner_display(matches[0], required=plan.get("schema_version") == 2)
    return plan_file, plan, matches[0]


def _resolve_work_item(task: dict, requested: str | None) -> str | None:
    planned = task.get("work_item_id")
    if any(not isinstance(value, str) or not value.strip()
           for value in (planned, requested) if value is not None):
        raise RunnerError("invalid_work_item_id")
    if planned is not None and requested is not None and planned != requested:
        raise RunnerError("work_item_id_conflicts_with_plan_task")
    return planned if planned is not None else requested


def start_run(
    conn,
    config: RunnerConfig,
    *,
    run_id: str,
    plan_path: str,
    task_id: str,
    work_item_id: str | None = None,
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
    verify_gui_background: bool = False,
    verify_gui_live: bool = False,
    verify_gui_design: bool = False,
    gui_design_skills: list[str] | None = None,
    gui_backend: str = "auto",
    gui_artifact_path: str | None = None,
    gui_build_cmd: str | None = None,
    gui_launch_cmd: str | None = None,
    authorize_live_gui: bool = False,
    decision_file: str | None = None,
    live_selector: bool = False,
    live_egm: bool = False,
    authorized: bool = False,
    dry_run: bool = False,
    max_retries: int = 2,
    strict_unittest_log: bool = False,
    require_clean_commit: bool = False,
    review_base: str | None = None,
    stage: str | None = None,
    preview_policy: bool = False,
    now_fn=time.time,
) -> dict:
    plan_file, plan, task = _read_plan_task(plan_path, task_id)
    work_item_id = _resolve_work_item(task, work_item_id)

    target_repo = str(Path(repo_root or plan["project_root"]).resolve())
    rc, status_out, _ = integrations.repo_status(config, target_repo)
    if rc != 0 or not status_out or status_out.get("status") != "ok":
        raise RunnerError("repo_status_failed_at_start")
    base_sha = status_out["result"]["head"]

    resolved_cat, resolved_readiness, resolved_sel_state = _resolve_selector_paths(
        config,
        catalog_path=catalog_path,
        readiness_path=readiness_path,
        selector_state_path=selector_state_path,
    )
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
        verify_gui_background=verify_gui_background,
        verify_gui_live=verify_gui_live,
        verify_gui_design=verify_gui_design,
        gui_design_skills=gui_design_skills,
        gui_backend=gui_backend,
        gui_artifact_path=gui_artifact_path,
        gui_build_cmd=gui_build_cmd,
        gui_launch_cmd=gui_launch_cmd,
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

    profile = repo_profile.load_repo_profile(config, Path(target_repo))
    policy = (profile or {}).get("verification_policy")
    if (stage or preview_policy) and policy is None:
        raise RunnerError("verification_policy_required")
    verification_plan = None
    if policy is not None:
        stage = stage or "slice"
        if stage == "merge":
            raise RunnerError("merge_stage_requires_review")
        if stage == "pr":
            clean_review_base = clean_review_base or profile.get("branch_base_ref")
            if not clean_review_base:
                raise RunnerError("review_base_required")
            resolved_review_base_sha = repo_profile.resolve_merge_base(
                Path(target_repo), clean_review_base, base_sha,
            )
            if not resolved_review_base_sha:
                raise RunnerError(f"invalid_review_base:{clean_review_base}")
        policy_base_sha = resolved_review_base_sha or base_sha
        paths = [PurePosixPath(path).as_posix() for path in task.get("write_paths", [])]
        if stage == "pr":
            branch_paths = _policy_paths(target_repo, policy_base_sha)
            paths = [*paths, *branch_paths] if branch_paths is not None else None
        verification_plan = _verification_plan(
            policy, stage, paths, verification_specs, policy_base_sha,
        )
        if preview_policy:
            return {"status": "preview", "verification_plan": verification_plan}

    context = _build_initial_context(
        target_repo=target_repo,
        plan_path=str(plan_file),
        review_only=False,
        review_base_ref=clean_review_base,
        review_base_sha=resolved_review_base_sha,
        acceptance_plan_path=acceptance_plan_path,
        acceptance_results_path=acceptance_results_path,
        handoff_path=handoff_path,
        selector_results_path=selector_results_path,
        allow_simulation_packet=allow_simulation_packet,
        catalog_path=resolved_cat,
        readiness_path=resolved_readiness,
        selector_state_path=resolved_sel_state,
        decision_file=decision_file,
        live_selector=live_selector,
        dry_run=dry_run,
        strict_unittest_log=strict_unittest_log,
        require_clean_commit=require_clean_commit,
        task_snapshot=task,
        selector_input=integrations.build_selector_input(plan, task),
        blocked_quota_groups=list(task.get("blocked_quota_groups", [])),
        verification_specs=verification_specs,
        authorize_live_gui=authorize_live_gui,
    )

    context.update(work_items.planner_display(task))
    context["live_egm"] = live_egm
    if verification_plan is not None:
        context["verification_policy"] = policy
        context["verification_repo_profile"] = profile
        context["verification_plan"] = verification_plan
        context["explicit_verification_specs"] = verification_specs
        context["verification_specs"] = verification_plan["verification_specs"]
        context["verification_roles"] = [spec["role"] for spec in context["verification_specs"]]

    store.create_run(
        conn,
        run_id=run_id,
        work_item_id=work_item_id,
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


def _check_merge_checkout(repo: str, candidate_sha: str) -> bool:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", repo, "status", "--porcelain=v1", "--untracked-files=all"],
        capture_output=True, env=repo_profile.clean_git_env(), timeout=30, check=False,
    )
    return proc.returncode == 0 and not proc.stdout and _policy_snapshot(repo, candidate_sha) is not None


def _merge_review_identity(config, repo: str, base_sha: str, candidate_sha: str) -> tuple[dict, dict]:
    for name, sha in (("base", base_sha), ("candidate", candidate_sha)):
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
            raise RunnerError(f"merge_{name}_must_be_full_sha")
    if not _check_merge_checkout(repo, candidate_sha):
        raise RunnerError("merge_requires_exact_clean_candidate")
    proc = subprocess.run(
        ["git", "-C", repo, "merge-base", "--is-ancestor", base_sha, candidate_sha],
        capture_output=True, env=repo_profile.clean_git_env(), timeout=30, check=False,
    )
    if proc.returncode != 0:
        raise RunnerError("merge_base_must_be_ancestor_of_candidate")
    policy_commit = merge_gui.policy_commit(config, Path(repo), base_sha)
    profile = repo_profile.load_merge_policy_profile(Path(repo), policy_commit)
    if "verification_policy" not in profile:
        raise RunnerError("merge_policy_required_at_base")
    profile_bytes = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
    identity = {
        "base_sha": base_sha,
        "candidate_sha": candidate_sha,
        "policy_sha256": hashlib.sha256(profile_bytes).hexdigest(),
        "policy_version": profile["verification_policy"]["version"],
        "merge_findings_version": MERGE_FINDINGS_VERSION,
    }
    if policy_commit != base_sha:
        identity["policy_commit"] = policy_commit
    return profile, identity


def start_review_run(
    conn,
    config: RunnerConfig,
    *,
    run_id: str | None,
    repo_root: str,
    work_item_id: str | None = None,
    plan_path: str | None = None,
    task_id: str | None = None,
    base_ref: str | None = None,
    candidate_sha: str | None = None,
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
    acceptance_plan_path: str | None = None,
    verify_gui_background: bool = False,
    verify_gui_live: bool = False,
    verify_gui_design: bool = False,
    gui_design_skills: list[str] | None = None,
    gui_backend: str = "auto",
    gui_artifact_path: str | None = None,
    gui_build_cmd: str | None = None,
    gui_launch_cmd: str | None = None,
    authorize_live_gui: bool = False,
    decision_file: str | None = None,
    live_selector: bool = False,
    live_egm: bool = False,
    strict_unittest_log: bool = False,
    stage: str | None = None,
    preview_policy: bool = False,
    now_fn=time.time,
) -> dict:
    """Start a read-only branch-wide verification run (no worker execution or repo mutations)."""
    if (plan_path is None) != (task_id is None):
        raise RunnerError("review_plan_and_task_id_required_together")
    task = _read_plan_task(plan_path, task_id)[2] if plan_path is not None else {}
    work_item_id = _resolve_work_item(task, work_item_id)
    target_repo = str(Path(repo_root).resolve())
    if not Path(target_repo).is_dir():
        raise RunnerError(f"invalid_repo_root:{repo_root}")

    rc, status_out, _ = integrations.repo_status(config, target_repo)
    if rc != 0 or not status_out or status_out.get("status") != "ok":
        raise RunnerError("repo_status_failed_at_start")
    head_sha = status_out["result"]["head"]

    merge_candidate = None
    if candidate_sha is not None:
        if stage != "merge":
            raise RunnerError("candidate_sha_requires_merge_stage")
        if any((verify_roles, verify_spec_path, verify_deep_code, verify_code_test, test_commands,
                verify_egm_docs, verify_gui_background, verify_gui_live, verify_gui_design,
                requested_profile, decision_file, authorize_live_gui, live_egm, acceptance_plan_path)):
            raise RunnerError("merge_evidence_requires_base_policy_without_verifier_overrides")
        profile, merge_candidate = _merge_review_identity(config, target_repo, base_ref, candidate_sha)
        if head_sha != candidate_sha:
            raise RunnerError("merge_requires_exact_clean_candidate")
    else:
        if stage == "merge" and not preview_policy:
            raise RunnerError("merge_requires_candidate_sha")
        profile = repo_profile.load_repo_profile(config, Path(target_repo))
    policy = (profile or {}).get("verification_policy")
    if (stage or preview_policy) and policy is None:
        raise RunnerError("verification_policy_required")
    effective_base_ref = (
        base_ref.strip()
        if isinstance(base_ref, str) and base_ref.strip()
        else ((profile or {}).get("branch_base_ref") or None)
    )
    if not effective_base_ref:
        raise RunnerError("review_base_required")

    review_base_sha = (
        merge_candidate["base_sha"] if merge_candidate else
        repo_profile.resolve_merge_base(Path(target_repo), effective_base_ref, head_sha)
    )
    if not review_base_sha:
        raise RunnerError(f"invalid_review_base:{effective_base_ref}")

    if policy is None and not any([
        verify_roles,
        verify_spec_path,
        verify_deep_code,
        verify_code_test,
        verify_egm_docs,
        verify_gui_background,
        verify_gui_live,
        verify_gui_design,
    ]):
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
        verify_gui_background=verify_gui_background,
        verify_gui_live=verify_gui_live,
        verify_gui_design=verify_gui_design,
        gui_design_skills=gui_design_skills,
        gui_backend=gui_backend,
        gui_artifact_path=gui_artifact_path,
        gui_build_cmd=gui_build_cmd,
        gui_launch_cmd=gui_launch_cmd,
        review_base=effective_base_ref,
    )

    if policy is not None and requested_profile:
        if any(spec.get("selection") for spec in verification_specs):
            raise RunnerError("cannot_mix_requested_profile_and_verifier_selection")
        verification_specs = [
            {**spec, "profile": spec.get("profile") or requested_profile}
            for spec in verification_specs
        ]
    verification_plan = None
    paths = None
    if policy is not None:
        if merge_candidate:
            paths = _policy_paths(target_repo, review_base_sha, merge_candidate["candidate_sha"], merge=True)
        else:
            paths = _policy_paths(target_repo, review_base_sha, candidate_sha)
            if paths is not None:
                paths.extend(
                    path for change in status_out["result"].get("changes", [])
                    for key in ("path", "original_path") if (path := change.get(key))
                )
        verification_plan = _verification_plan(
            policy, stage or "pr", paths, verification_specs, review_base_sha,
        )
        if preview_policy:
            return {
                "status": "preview", "verification_plan": verification_plan,
                **({"merge_candidate": merge_candidate} if merge_candidate else {}),
            }

    resolved_cat, resolved_readiness, resolved_sel_state = _resolve_selector_paths(
        config,
        catalog_path=catalog_path,
        readiness_path=readiness_path,
        selector_state_path=selector_state_path,
    )

    branch_changed = (
        list(paths or [])
        if merge_candidate and policy is not None
        else (_policy_paths(target_repo, review_base_sha) or [])
    )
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

    context = _build_initial_context(
        target_repo=target_repo,
        plan_path=None,
        review_only=True,
        review_base_ref=effective_base_ref,
        review_base_sha=review_base_sha,
        acceptance_plan_path=acceptance_plan_path,
        acceptance_results_path=None,
        handoff_path=None,
        selector_results_path=None,
        allow_simulation_packet=False,
        catalog_path=resolved_cat,
        readiness_path=resolved_readiness,
        selector_state_path=resolved_sel_state,
        decision_file=decision_file,
        live_selector=live_selector,
        dry_run=False,
        strict_unittest_log=strict_unittest_log,
        require_clean_commit=False,
        task_snapshot=synthetic_task,
        selector_input=integrations.build_selector_input(synthetic_plan, synthetic_task),
        blocked_quota_groups=[],
        verification_specs=verification_specs,
        authorize_live_gui=authorize_live_gui,
    )

    context.update(work_items.planner_display(task))
    context["live_egm"] = live_egm
    if verification_plan is not None:
        context["verification_policy"] = policy
        context["verification_repo_profile"] = profile
        context["verification_plan"] = verification_plan
        context["explicit_verification_specs"] = verification_specs
        context["verification_specs"] = verification_plan["verification_specs"]
        context["verification_roles"] = [spec["role"] for spec in context["verification_specs"]]

    dirty = status_out["result"].get("dirty") is True
    ignored_paths = spec_copy_ignored_paths(context.get("verification_specs"))
    ignored_inputs_sha = snapshot_ignored_paths(Path(target_repo), ignored_paths) if ignored_paths else None
    if ignored_paths and ignored_inputs_sha is None:
        raise RunnerError("review_candidate_unreadable")
    plan_sha = (
        review_cache.merge_acceptance_plan_sha256(context, target_repo, profile, merge_candidate)
        if merge_candidate else
        review_cache.acceptance_plan_sha256(context, target_repo, profile)
    )
    context.update(
        review_repo_profile_sha256=review_cache.profile_sha256(profile),
        acceptance_plan_sha256=plan_sha,
        review_ignored_inputs_sha256=ignored_inputs_sha,
        catalog_sha256=review_cache.file_sha256(context.get("catalog_path")),
    )
    worktree = None
    if not merge_candidate:
        worktree = _policy_snapshot(target_repo, head_sha) if dirty else None
        if dirty and worktree is None:
            raise RunnerError("review_candidate_unreadable")
        context.update(
            review_head_sha=head_sha,
            review_worktree=worktree,
            review_settings_id=review_cache.review_settings_id(context),
        )

    if merge_candidate:
        checks = merge_gui.check(conn, config, target_repo, merge_candidate, profile, context["verification_specs"])
        if checks:
            # Re-evaluate before the cache lookup, including after a failed or withdrawn report.
            context["merge_gui"] = checks
            merge_candidate["gui_sha256"] = integrations.canonical_digest(checks)
        context["merge_candidate"] = merge_candidate
        context.update(
            review_settings_id=review_cache.review_settings_id(context),
            merge_settings_id=review_cache.merge_settings_id(context),
        )
        key = json.dumps([context["canonical_repo_root"], merge_candidate], sort_keys=True).encode()
        if run_id is None:
            run_id = f"merge-{hashlib.sha256(key).hexdigest()}"
        elif not isinstance(run_id, str) or not run_id.strip():
            raise RunnerError("invalid_run_id")
        # Preserve each failed audit. Concurrent retries converge on the same
        # next run ID, and unrelated gate failures remain cached.
        while True:
            try:
                previous = store.load_run(conn, run_id)
            except store.RunNotFoundError:
                break
            prior_ctx = previous["context"]
            if prior_ctx.get("merge_candidate") != merge_candidate:
                break
            if review_cache.review_goal_id(prior_ctx) != review_cache.review_goal_id(context):
                raise RunnerError(f"review_run_identity_mismatch:{run_id}")
            if (previous.get("state") in ("DONE", "BLOCKED", "FAILED", "CANCELLED")
                    and "catalog_sha256" not in prior_ctx):
                # Preserve the legacy audit record and issue a distinct review
                # under a deterministic successor ID.
                context["retry_of_legacy_run"] = run_id
                run_id = "merge-" + hashlib.sha256(key + run_id.encode()).hexdigest()
                continue
            try:
                spec_successors.validate_cached_merge(conn, config, Path(target_repo), previous, work_item_id)
            except ValueError:
                context["retry_of_spec_run"] = run_id
                run_id = "merge-" + hashlib.sha256(key + run_id.encode()).hexdigest()
                continue
            if _is_retryable_diff_incomplete_merge(previous):
                context["retry_of_diff_incomplete_run"] = run_id
                run_id = "merge-" + hashlib.sha256(key + run_id.encode()).hexdigest()
                continue
            if (previous["state"] != "BLOCKED" or not checks
                    or not all(check.get("verdict") == "pass" for check in checks.values())
                    or (prior_ctx.get("gate_summary") or {}).get("failures") != [
                        {"gate": "merge_gui", "reason": "merge_gui_evidence_changed"}]):
                break
            context["retry_of_gui_run"] = run_id
            run_id = "merge-" + hashlib.sha256(key + run_id.encode()).hexdigest()

    expected_review_bases = _expected_review_bases(
        target_repo, context, profile, head_sha, review_base_sha,
    )

    def _reuse_existing(existing: dict) -> dict:
        existing_ctx = existing["context"]
        if _stored_verification_evidence_malformed(existing_ctx):
            raise RunnerError(f"review_run_identity_mismatch:{run_id}")
        if merge_candidate and existing.get("state") == "DONE" and _is_stale_merge_run(existing_ctx, completed=True):
            raise RunnerError("stale_merge_review")
        if review_cache.identity_mismatch(
            existing,
            new_context=context,
            target_repo=target_repo,
            review_base_sha=review_base_sha,
            head_sha=merge_candidate["candidate_sha"] if merge_candidate else head_sha,
            worktree=None if merge_candidate else worktree,
            existing_dirty=_is_dirty_review_only_run(existing),
            expected_review_bases=expected_review_bases,
        ):
            raise RunnerError(f"review_run_identity_mismatch:{run_id}")
        spec_successors.validate_cached_merge(conn, config, Path(target_repo), existing, work_item_id)
        if work_item_id is not None:
            with store.transaction(conn):
                work_items.bind_display(conn, work_item_id, work_items.planner_display(task))
                store.link_work_item(conn, work_item_id, run_id)
                goal = work_items.status(conn, work_item_id, int(now_fn()))
                if existing["state"] == "DONE" and goal["candidate_sha"] == existing["current_sha"]:
                    work_items.attach_existing(conn, work_item_id, run_id, int(now_fn()))
        return build_summary(conn, run_id, run=existing)

    if not merge_candidate:
        try:
            existing = store.load_run(conn, run_id)
        except store.RunNotFoundError:
            existing = None
        if existing is not None:
            return _reuse_existing(existing)
    try:
        store.create_run(
            conn,
            run_id=run_id,
            work_item_id=work_item_id,
            plan_id=synthetic_plan["plan_id"],
            task_id=synthetic_task["task_id"],
            repo_root=target_repo,
            base_sha=review_base_sha,
            context=context,
            authorized=True,
            max_retries=0,
            now=int(now_fn()),
        )
    except sqlite3.IntegrityError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
            raise
        return _reuse_existing(store.load_run(conn, run_id))
    return drive(conn, config, run_id, now_fn=now_fn)


def _handle_init(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    rdir = _run_dir(config, run_id)
    attempt = store.next_attempt_number(conn, run_id, "init")
    checks = ctx.get("merge_gui", {})
    failures = [{"gate": "merge_gui", "role": role, **check} for role, check in checks.items()
                if check.get("verdict") != "pass"]
    if failures:
        ctx["gate_summary"] = {"passed": False, "checks": {"merge_gui": checks}, "failures": failures}
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="merge_gui_required",
                                 context=ctx, now=now)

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

    merge_candidate = ctx.get("merge_candidate")
    if merge_candidate and merge_candidate.get("merge_findings_version") != MERGE_FINDINGS_VERSION:
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="stale_merge_review",
            context=ctx, now=now,
        )
    if merge_candidate and not _check_merge_checkout(run["repo_root"], merge_candidate["candidate_sha"]):
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="merge_candidate_changed",
            context=ctx, now=now,
        )

    effective_catalog_path = ctx["catalog_path"]
    resolved_sha = None
    if ctx.get("readiness_path"):
        resolved_out_path = rdir / "resolved-catalog.json"

        def catalog_source_state():
            source_path = ctx.get("catalog_path")
            try:
                st = Path(source_path).stat()
                return (review_cache.file_sha256(source_path), st.st_mtime_ns, st.st_ino)
            except OSError:
                return (review_cache.file_sha256(source_path), None, None)

        source_before = catalog_source_state() if ctx.get("review_only") else None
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
            source_after = catalog_source_state()
            if source_before == source_after:
                ctx["review_resolution_catalog_sha256"] = source_before[0]
            else:
                ctx["review_resolution_catalog_sha256"] = hashlib.sha256(json.dumps({
                    "before": source_before,
                    "after": source_after,
                    "resolved_catalog_sha256": resolved_sha,
                }, sort_keys=True).encode("utf-8")).hexdigest()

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


def _select_review_only_candidates(ctx: dict, sel_input: dict) -> tuple[list[dict], str | None]:
    """Select and deterministically sort eligible local verifier profiles for review_only runs."""
    catalog_path = ctx.get("resolved_catalog_path") or ctx.get("catalog_path")
    if not catalog_path or not Path(catalog_path).is_file():
        return [], "review_catalog_not_found"
    try:
        catalog = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"review_catalog_load_failed:{exc}"
    if not isinstance(catalog, dict) or not isinstance(catalog.get("profiles"), list):
        return [], "review_catalog_invalid"

    blocked_groups = set(ctx.get("blocked_quota_groups") or []) | set(sel_input.get("blocked_quota_groups") or [])
    disabled_profiles = set(ctx.get("disabled_profiles") or [])
    try:
        return selection_policy.review_candidates(catalog, sel_input, blocked_groups, disabled_profiles), None
    except (TypeError, ValueError, AttributeError):
        return [], "review_catalog_invalid"


def _handle_plan_validated(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    if ctx.pop("selector_diagnostic", None) is not None:
        ctx.pop("question", None)
    if ctx.get("review_only") and ctx.get("review_verified_catalog_sha256") is None:
        ctx["review_verified_catalog_sha256"] = review_cache.file_sha256(ctx.get("catalog_path"))
    rdir = _run_dir(config, run_id)
    attempt = store.next_attempt_number(conn, run_id, "model_select")

    sel_input_path = rdir / "selector-input.json"
    sel_input = dict(ctx["selector_input"])
    sel_input_path.write_text(json.dumps(sel_input, indent=2, ensure_ascii=False), encoding="utf-8")

    if ctx.get("review_only") and "verification_policy" in ctx and all(
        spec.get("profile") or spec.get("selection") or spec.get("strategy") == "gui-external"
        for spec in ctx.get("verification_specs", [])
    ):
        return store.commit_step(
            conn, run_id, next_state="MODEL_SELECTED",
            reason="review_policy_profiles_fixed", context=ctx, now=now,
        )

    if ctx.get("review_only") and not sel_input.get("requested_profile"):
        candidates, err_reason = _select_review_only_candidates(ctx, sel_input)
        if err_reason:
            return store.commit_step(
                conn,
                run_id,
                next_state="BLOCKED",
                reason=err_reason,
                context=ctx,
                selector_task_id=sel_input["task_id"],
                attempt_record=store.AttemptRecord(
                    step_name="model_select", attempt=attempt, executor="omb-runner",
                    status="blocked", exit_code=1, started_at=now, finished_at=now,
                    result_json={"status": "error", "reason": err_reason},
                ),
                now=now,
            )
        if not candidates:
            return store.commit_step(
                conn,
                run_id,
                next_state="BLOCKED",
                reason="no_available_eligible_profile",
                context=ctx,
                selector_task_id=sel_input["task_id"],
                attempt_record=store.AttemptRecord(
                    step_name="model_select", attempt=attempt, executor="omb-runner",
                    status="blocked", exit_code=1, started_at=now, finished_at=now,
                    result_json={
                        "status": "unavailable",
                        "reason_codes": ["no_available_eligible_profile"],
                        "catalog_path": ctx.get("resolved_catalog_path") or ctx.get("catalog_path"),
                    },
                ),
                now=now,
            )
        selected = candidates[0]
        ctx["candidates"] = candidates
        ctx["active_candidate_idx"] = 0
        ctx["assessment"] = {"spec_status": "not_evaluated", "review_only": True}
        return store.commit_step(
            conn,
            run_id,
            next_state="MODEL_SELECTED",
            reason="review_only_model_selected",
            context=ctx,
            selector_task_id=sel_input["task_id"],
            attempt_record=store.AttemptRecord(
                step_name="model_select", attempt=attempt, executor="omb-runner",
                profile_id=selected["id"],
                model=selected["model"],
                quota_group=selected["quota_group"],
                status="ok", exit_code=0, started_at=now, finished_at=now,
                result_json={
                    "status": "assigned",
                    "reason_codes": ["review_only_local_catalog_selection"],
                    "catalog_path": ctx.get("resolved_catalog_path") or ctx.get("catalog_path"),
                    "assessment": ctx["assessment"],
                    "selection": selected,
                    "fallbacks": candidates[1:],
                },
            ),
            now=now,
        )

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
        ctx["question"] = sel_out.get("clarification_question")
        ctx["selector_diagnostic"] = {
            key: sel_out[key] for key in ("policy_version", "reason_codes", "diagnostic",
                                         "spec_gap", "decision_source", "simulation") if key in sel_out
        }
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


def _load_catalog_dict(ctx: dict) -> dict:
    cat_path = ctx.get("resolved_catalog_path") or ctx.get("catalog_path")
    try:
        catalog = json.loads(Path(cat_path).read_text(encoding="utf-8")) if cat_path else {}
    except (OSError, ValueError):
        return {}
    return catalog if isinstance(catalog, dict) else {}


def _profile_strength_map(ctx: dict) -> dict[str, tuple[int, int]]:
    """Catalog (capability_tier, usage_rank) per profile id; usage_rank orders effort within a tier."""
    catalog = _load_catalog_dict(ctx)
    profiles = catalog.get("profiles")
    strength: dict[str, tuple[int, int]] = {}
    for p in profiles if isinstance(profiles, list) else []:
        if not isinstance(p, dict) or not isinstance(p.get("id"), str):
            continue
        try:
            strength[p["id"]] = (int(p.get("capability_tier", 0)), int(p.get("usage_rank", 0)))
        except (TypeError, ValueError):
            continue
    return strength


def _finding_severity(finding) -> str:
    """Classify a verifier finding into 'blocker', 'should_fix', 'nit', or 'unknown'."""
    if isinstance(finding, dict):
        sev = str(finding.get("severity") or finding.get("priority") or "").strip().lower()
        if sev in ("blocker", "critical", "must_fix", "must-fix", "p0"):
            return "blocker"
        if sev in ("should_fix", "should-fix", "major", "p1"):
            return "should_fix"
        if sev in ("nit", "minor", "info", "p2"):
            return "nit"
        text = str(finding.get("title") or finding.get("summary") or finding.get("message") or "")
    else:
        text = str(finding or "")
    if _BLOCKER_FINDING_RE.search(text):
        return "blocker"
    if _SHOULD_FIX_FINDING_RE.search(text):
        return "should_fix"
    if _NIT_FINDING_RE.search(text):
        return "nit"
    return "unknown"


def _classify_fix_loop_failures(failures: list | None) -> str:
    """Deterministically classify gate failures into 'severe', 'light', or 'standard'.

    - 'severe': any verifier reported a BLOCKER/CRITICAL/MUST_FIX finding -> immediate escalation.
    - 'light': all failures are mechanical (clean_commit/write_scope/verify_files/lint) or
      bounded review findings (code-reviewer/docs-auditor, 0 BLOCKER, <= LIGHT_FIX_MAX_SHOULD_FIX
      SHOULD_FIX, no unclassified findings) -> eligible for Tier-2 downgrade if Tier-3 ran first,
      otherwise keep existing Tier<=2 worker session to preserve prompt cache.
    - 'standard': test/GUI/unknown failures, empty failures, or >=3 SHOULD_FIX -> keep worker
      session on retry 1 and escalate on retry >= ESCALATE_FROM_RETRY.
    """
    if not isinstance(failures, list) or not failures:
        return "standard"
    has_blocker = False
    all_light = True
    total_should_fix = 0
    for item in failures:
        if not isinstance(item, dict):
            all_light = False
            continue
        gate = str(item.get("gate") or "").strip().lower()
        if gate == "verifying":
            role = str(item.get("role") or "").strip().lower()
            verdict = str(item.get("verdict") or "").strip().lower()
            findings = item.get("findings")
            findings_list = findings if isinstance(findings, list) else []
            for f in findings_list:
                sev = _finding_severity(f)
                if sev == "blocker":
                    has_blocker = True
                    all_light = False
                elif sev == "should_fix":
                    total_should_fix += 1
                elif sev == "unknown":
                    all_light = False
            if role not in _LIGHT_REVIEW_ROLES or verdict not in ("fail", "pass") or not findings_list:
                all_light = False
        elif gate in _MECHANICAL_GATES:
            continue
        elif gate == "verification":
            cmd = str(item.get("command") or "")
            if item.get("timed_out") or not _LIGHT_VERIFICATION_CMD_RE.search(cmd):
                all_light = False
        else:
            all_light = False

    if has_blocker:
        return "severe"
    if all_light and total_should_fix <= LIGHT_FIX_MAX_SHOULD_FIX:
        return "light"
    return "standard"


def _downgrade_exec_candidates(ctx: dict) -> dict | None:
    """For mechanical/light fixes after a Tier-3 attempt, delegate to an eligible Tier-2 worker.

    Preserves session cache when the previous worker was already Tier <= LIGHT_FIX_TARGET_TIER,
    respects explicit requested_profile, tools/GUI/readiness constraints, and keeps all original
    Tier-3 candidates behind the downgraded worker as fallbacks/escalation targets.
    """
    sel_input = ctx.get("selector_input") if isinstance(ctx.get("selector_input"), dict) else {}
    if sel_input.get("requested_profile"):
        return None
    last_id = ctx.get("last_exec_profile_id")
    strength = _profile_strength_map(ctx)
    if not last_id or last_id not in strength:
        return None
    base = strength[last_id]
    if base[0] <= LIGHT_FIX_TARGET_TIER:
        return None

    catalog = _load_catalog_dict(ctx)
    profiles = catalog.get("profiles")
    if not isinstance(profiles, list):
        return None
    blocked_groups = set(ctx.get("blocked_quota_groups", []))
    disabled_profiles = set(ctx.get("disabled_profiles", []))
    req_tools = set(sel_input.get("required_tools") or [])
    requires_gui = bool((ctx.get("assessment") or {}).get("requires_gui"))

    routing_prefs = catalog.get("routing_preferences")
    impl_order = (
        routing_prefs.get("implementation", [])
        if isinstance(routing_prefs, dict) and isinstance(routing_prefs.get("implementation"), list)
        else []
    )
    rank = {pid: idx for idx, pid in enumerate(impl_order) if isinstance(pid, str)}
    default_rank = len(impl_order)

    eligible: list[dict] = []
    for p in profiles:
        if not isinstance(p, dict) or not isinstance(p.get("id"), str):
            continue
        pid = p["id"]
        if not selection_policy.eligible_profile(p, environment="local", tools=req_tools, blocked=blocked_groups,
                                                 disabled=disabled_profiles):
            continue
        if p.get("fallback_only"):
            continue
        if pid not in strength:
            continue
        cap, _ = strength[pid]
        if cap != LIGHT_FIX_TARGET_TIER or strength[pid] >= base:
            continue
        if requires_gui and "gui" not in p.get("tools", []):
            continue
        eligible.append(p)

    if not eligible:
        return None
    eligible.sort(
        key=lambda p: (
            rank.get(p["id"], default_rank),
            int(p.get("usage_rank", 0)),
            int(p.get("latency_rank", 0)),
            int(p.get("priority", 0)),
            p["id"],
        )
    )
    target = eligible[0]
    target_cand = {k: target[k] for k in ("id", "executor", "model", "effort", "environment", "quota_group")}
    existing = list(ctx.get("candidates") or [])
    ctx["candidates"] = [target_cand] + [c for c in existing if c.get("id") != target_cand["id"]]
    ctx["fix_minimum_tier_override"] = LIGHT_FIX_TARGET_TIER
    return {"from_profile": last_id, "to_profile": target_cand["id"]}


def _escalate_exec_candidates(ctx: dict) -> dict | None:
    """Move selector candidates stronger than the last exec profile to the front (weakest-stronger first).

    Only reorders the Selector's eligible list, so tools/environment/GUI eligibility and an explicit
    requested_profile (single candidate) are preserved. Weaker candidates stay as quota fallbacks.
    """
    last_id = ctx.get("last_exec_profile_id")
    candidates = list(ctx.get("candidates") or [])
    strength = _profile_strength_map(ctx)
    if not last_id or last_id not in strength:
        return None
    base = strength[last_id]
    stronger = sorted(
        (c for c in candidates if c.get("id") in strength and strength[c["id"]] > base),
        key=lambda c: strength[c["id"]],
    )
    if not stronger:
        return None
    stronger_ids = {c["id"] for c in stronger}
    ctx["candidates"] = stronger + [c for c in candidates if c.get("id") not in stronger_ids]
    return {"from_profile": last_id, "to_profile": stronger[0]["id"]}


def _is_log_empty(path_str: str | None) -> bool:
    if not path_str:
        return True
    try:
        path = Path(path_str)
        if not path.is_file():
            return True
        return path.stat().st_size == 0
    except OSError:
        return False


def _is_zero_output_timeout(res) -> bool:
    return (
        res.status == "timed_out"
        and res.session_id is None
        and res.structured_output is None
        and _is_log_empty(res.stdout_log_path)
        and _is_log_empty(res.stderr_log_path)
    )


def _coding_checkpoint(repo):
    """Bind a quota pause to the actual commit, index and working tree."""
    root = Path(repo)
    if root.is_symlink():
        return None

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-optional-locks", "-C", repo, *args],
            env=repo_profile.clean_git_env(), timeout=30,
        )

    try:
        head = git("rev-parse", "HEAD").strip().decode("ascii")
        index = hashlib.sha256(git("ls-files", "--stage", "-z")).hexdigest()
        modes = hashlib.sha256()
        for raw in git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
            if raw:
                mode = (root / os.fsdecode(raw)).lstat().st_mode
                modes.update(raw + b"\0" + str(mode).encode("ascii") + b"\0")
        tree = _policy_snapshot(repo, head)
        if tree is None or git("rev-parse", "HEAD").strip().decode("ascii") != head:
            return None
        return {"head": head, "index": index, "worktree": tree, "modes": modes.hexdigest()}
    except (OSError, subprocess.SubprocessError):
        return None


def _checkpoint_worker(run, ctx):
    # Repeated admission delays must never adopt edits made while we waited.
    if "coding_checkpoint" in ctx:
        return
    if os.environ.get("OMB_VM_CAPACITY") == "1" and not ctx.get("review_only"):
        ctx["coding_checkpoint"] = _coding_checkpoint(run["repo_root"])


def _handle_executing(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    task = ctx["task_snapshot"]
    rdir = _run_dir(config, run_id)

    saved = None
    if "coding_checkpoint" in ctx:
        saved = ctx["coding_checkpoint"]
        if not saved or saved != _coding_checkpoint(run["repo_root"]):
            return store.commit_step(conn, run_id, next_state="BLOCKED",
                                     reason="coding_checkout_changed_during_quota_pause", context=ctx, now=now)
    packet_path = rdir / "dispatch-candidates.json"
    dispatch_task = {**ctx["selector_input"], "verification": task["verification"]}
    dispatch_assessment = dict(ctx.get("assessment", {}))
    fix_tier_override = ctx.get("fix_minimum_tier_override")
    if isinstance(fix_tier_override, int) and fix_tier_override >= 1:
        orig_tier = dispatch_assessment.get("minimum_tier")
        dispatch_assessment["minimum_tier"] = (
            min(int(orig_tier), fix_tier_override)
            if isinstance(orig_tier, int)
            else fix_tier_override
        )
    packet_path.write_text(json.dumps({"task": dispatch_task, "candidates": ctx["candidates"],
                                       "assessment": dispatch_assessment}), encoding="utf-8")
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
            _checkpoint_worker(run, ctx)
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
    try:
        exec_profile = repo_profile.load_repo_profile(config, Path(run["repo_root"]))
    except (ValueError, OSError):
        exec_profile = None
    effective_require_clean_commit = bool(ctx.get("require_clean_commit")) or bool(
        (exec_profile or {}).get("require_clean_commit")
    )
    resume_sid = ctx.get("resume_sessions", {}).get(cand["id"])
    prompt = _build_worker_prompt(
        task,
        fix_feedback=ctx.get("fix_feedback"),
        human_note=ctx.get("human_note"),
        require_clean_commit=effective_require_clean_commit,
        review_gate=_review_gate_summary(ctx),
        review_context=repo_profile.load_review_context_excerpt(Path(run["repo_root"]), exec_profile),
        review_spec_context=repo_profile.load_review_spec_context_excerpt(
            Path(run["repo_root"]), exec_profile, list(task.get("write_paths") or []),
        ),
        fresh_session_retry=resume_sid is None,
    )
    started_at = now

    def renew_leases(duration):
        if saved and saved != _coding_checkpoint(run["repo_root"]):
            return False
        keys = store.build_resource_keys(run["repo_root"], task["write_paths"], task["resources"])
        return store.renew_run_leases(
            conn, run_id, keys, now=int(now_fn()), ttl_sec=max(config.default_lease_ttl_sec, duration),
        )

    def worker_started():
        # Only a launched worker may change the baseline for the next pause.
        ctx.pop("coding_checkpoint", None)

    res = run_cli(
        CliRequest(
            run_id=run_id,
            workload=capacity.workload(run, coding=True),
            on_spawn=worker_started if saved else None,
            step_name="exec",
            renew_leases=renew_leases if os.environ.get("OMB_VM_CAPACITY") == "1" else None,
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
            quota_group=cand.get("quota_group"),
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
        ctx["last_exec_profile_id"] = cand["id"]
        ctx["fix_feedback"] = None
        ctx["human_note"] = None
        rc_st, st_out, _ = integrations.repo_status(config, run["repo_root"])
        cur_sha = st_out["result"]["head"] if (rc_st == 0 and st_out and st_out.get("status") == "ok") else run["current_sha"]
        ctx.pop("verification_preflight", None)
        ctx.pop("verification_preflight_invalidated", None)
        next_state = "VERIFYING" if (
            "verification_policy" in ctx or ctx.get("verification_specs") or ctx.get("verification_roles")
        ) else "GATING"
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
        _checkpoint_worker(run, ctx)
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

    if res.status == "transient_error":
        transient_retries = dict(ctx.get("transient_retries", {}))
        prev_retries = int(transient_retries.get(cand["id"], 0))
        if prev_retries < 1:
            transient_retries[cand["id"]] = prev_retries + 1
            ctx["transient_retries"] = transient_retries
            return store.commit_step(
                conn,
                run_id,
                next_state="EXECUTING",
                reason=f"transient_error_retry_{cand['id']}",
                context=ctx,
                attempt_record=attempt_rec,
                now=finished_at,
            )
        ctx["active_candidate_idx"] = idx + 1
        next_idx, _ = _pick_next_candidate(ctx)
        if next_idx is not None:
            return store.commit_step(
                conn,
                run_id,
                next_state="EXECUTING",
                reason=f"transient_error_fallback_from_{cand['id']}",
                context=ctx,
                attempt_record=attempt_rec,
                now=finished_at,
            )
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="transient_error_all_candidates_exhausted",
            context=ctx,
            attempt_record=attempt_rec,
            now=finished_at,
        )

    if res.status == "timed_out":
        zero_output = _is_zero_output_timeout(res)
        disabled = list(ctx.get("disabled_profiles", []))
        if cand["id"] not in disabled:
            disabled.append(cand["id"])
        ctx["disabled_profiles"] = disabled
        ctx["active_candidate_idx"] = idx + 1

        timeout_fallbacks = int(ctx.get("timeout_fallbacks", 0))
        if timeout_fallbacks < config.max_timeout_fallbacks:
            if zero_output:
                remaining = list(ctx.get("candidates", [])[idx + 1 :])
                diff_exec = [c for c in remaining if c.get("executor") != cand.get("executor")]
                same_exec = [c for c in remaining if c.get("executor") == cand.get("executor")]
                if diff_exec and same_exec:
                    ctx["candidates"] = list(ctx["candidates"][: idx + 1]) + diff_exec + same_exec
            next_idx, _ = _pick_next_candidate(ctx, eligible_ids)
            if next_idx is not None:
                ctx["timeout_fallbacks"] = timeout_fallbacks + 1
                reason_prefix = "cli_timeout_zero_output_fallback_from" if zero_output else "cli_timeout_fallback_from"
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="EXECUTING",
                    reason=f"{reason_prefix}_{cand['id']}",
                    context=ctx,
                    attempt_record=attempt_rec,
                    now=finished_at,
                )
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="cli_timeout_all_candidates_exhausted" if timeout_fallbacks > 0 else (res.error_detail or "cli_timeout_expired"),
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


def _lookup_catalog_profile(ctx: dict, profile_id: str, blocked_groups: set, disabled_profiles: set) -> dict | None:
    cat_path = ctx.get("resolved_catalog_path") or ctx.get("catalog_path")
    if not cat_path or not Path(cat_path).is_file():
        return None
    try:
        cat = json.loads(Path(cat_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for p in cat.get("profiles", []) if isinstance(cat, dict) else []:
        if isinstance(p, dict) and p.get("id") == profile_id:
            if not selection_policy.eligible_profile(p, environment="local", blocked=blocked_groups,
                                                     disabled=disabled_profiles):
                return None
            return selection_policy.candidate(p)
    return None


def _pick_routing_preference_candidate(
    ctx: dict,
    pref_key: str,
    blocked_groups: set,
    disabled_profiles: set,
) -> dict | None:
    """Pick the highest-ranked available local verifier from catalog `routing_preferences.<pref_key>`."""
    cat_path = ctx.get("resolved_catalog_path") or ctx.get("catalog_path")
    if not cat_path or not Path(cat_path).is_file():
        return None
    try:
        cat = json.loads(Path(cat_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cat, dict):
        return None
    routing_prefs = cat.get("routing_preferences")
    pref_order = routing_prefs.get(pref_key) if isinstance(routing_prefs, dict) else None
    if not isinstance(pref_order, list) or not pref_order:
        return None

    try:
        profiles = selection_policy.local_pool(cat, tools=(), blocked=blocked_groups, disabled=disabled_profiles)
    except ValueError:
        return None
    profile_by_id = {p["id"]: p for p in profiles}
    for pid in pref_order:
        if isinstance(pid, str) and pid in profile_by_id:
            return selection_policy.candidate(profile_by_id[pid])
    return None


def _pick_review_preference_candidate(ctx: dict, blocked_groups: set, disabled_profiles: set) -> dict | None:
    """Pick the highest-ranked available local verifier from catalog routing_preferences.review."""
    return _pick_routing_preference_candidate(ctx, "review", blocked_groups, disabled_profiles)


def _pick_verifier_candidate(ctx: dict, spec: dict) -> dict | None:
    blocked_groups = set(ctx.get("blocked_quota_groups", []))
    disabled_profiles = set(ctx.get("disabled_profiles", []))
    if "selection" in spec:
        response = ctx.get("verifier_selections", {}).get(spec["role"], {})
        for cand in response.get("candidates", []):
            if cand["id"] not in disabled_profiles and cand["quota_group"] not in blocked_groups:
                return cand
        return None
    explicit_id = spec.get("profile")
    if explicit_id:
        for cand in ctx.get("candidates", []):
            if cand["id"] == explicit_id:
                if cand["quota_group"] in blocked_groups or cand["id"] in disabled_profiles:
                    return None
                return cand
        return _lookup_catalog_profile(ctx, explicit_id, blocked_groups, disabled_profiles)
    if spec.get("strategy") in ("gui-background", "gui-live", "gui-design"):
        gui_cand = _pick_routing_preference_candidate(ctx, "gui_verification", blocked_groups, disabled_profiles)
        if gui_cand is not None:
            return gui_cand
    pinned = ctx.get("verifier_profile_id")
    if pinned:
        # Keep the review bar stable across an exec escalation: reviewers stay on the pre-escalation profile.
        for cand in ctx.get("candidates", []):
            if cand["id"] == pinned and cand["quota_group"] not in blocked_groups and cand["id"] not in disabled_profiles:
                return cand
        pinned_cand = _lookup_catalog_profile(ctx, pinned, blocked_groups, disabled_profiles)
        if pinned_cand is not None:
            return pinned_cand
    if not ctx.get("review_only"):
        review_cand = _pick_review_preference_candidate(ctx, blocked_groups, disabled_profiles)
        if review_cand is not None:
            return review_cand
    _, cand = _pick_next_candidate(ctx)
    return cand


def _policy_base_sha(run, ctx):
    if ctx.get("verification_plan", {}).get("stage") != "slice" and ctx.get("review_base_sha"):
        return ctx["review_base_sha"]
    return run["base_sha"]


def _is_standard_pr_review(ctx, spec):
    return (ctx.get("verification_plan", {}).get("stage") == "pr"
            and spec["role"] == "code-reviewer" and spec.get("strategy", "standard") == "standard")


def _run_verifier_once(config: RunnerConfig, run: dict, ctx: dict, spec: dict, cand: dict, attempt_num: int, now_fn) -> tuple[dict, dict, int, int, int, object]:
    role = spec["role"]
    started_at = int(now_fn())
    prompt = _build_verifier_prompt(
        ctx["task_snapshot"],
        spec,
        worker_result=ctx.get("last_worker_result"),
        current_sha=run["current_sha"],
    )
    if role == "code-reviewer" and ctx.get("verification_preflight"):
        base_sha = _policy_base_sha(run, ctx)
        evidence = review_evidence_lines(ctx.get("verification_preflight"), base_sha, run["current_sha"])
        if evidence:
            prompt = "\n".join([prompt, *evidence])
    timeout_sec = config.default_cli_timeout_sec
    if _is_standard_pr_review(ctx, spec) and config.pr_review_budget_sec:
        timeout_sec = min(timeout_sec, config.pr_review_budget_sec - ctx.get("pr_review_elapsed_sec", 0))
    rdir = _run_dir(config, run["run_id"])
    res = run_cli(
        CliRequest(
            workload=capacity.workload(run),
            run_id=run["run_id"],
            step_name=f"verify:{role}",
            repo_root=run["repo_root"],
            executor=cand["executor"],
            model=cand["model"],
            effort=cand.get("effort"),
            prompt=prompt,
            resume_session_id=None,
            output_schema_path=str(config.verifier_schema_path),
            timeout_sec=timeout_sec,
            read_only=bool(spec["read_only"]),
            log_dir=str(rdir / "logs"),
            attempt=attempt_num,
            result_kind="verifier",
            quota_group=cand.get("quota_group"),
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
        if _is_standard_pr_review(ctx, spec):
            ctx["pr_review_elapsed_sec"] = ctx.get("pr_review_elapsed_sec", 0) + max(0, finished_at - started_at)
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
        elif res.status == "transient_error":
            transient_retries = dict(ctx.get("verifier_transient_retries", {}))
            key = f"{role}:{cand['id']}"
            prev_retries = int(transient_retries.get(key, 0))
            if prev_retries < 1:
                transient_retries[key] = prev_retries + 1
                ctx["verifier_transient_retries"] = transient_retries
            else:
                if cand["id"] not in disabled_profiles:
                    disabled_profiles.append(cand["id"])
            needs_retry = True
        elif res.status == "timed_out":
            verifier_timeout_fallbacks = dict(ctx.get("verifier_timeout_fallbacks", {}))
            prev_fallbacks = int(verifier_timeout_fallbacks.get(role, 0))
            probe_disabled = disabled_profiles + ([cand["id"]] if cand["id"] not in disabled_profiles else [])
            probe_ctx = {
                **ctx,
                "blocked_quota_groups": blocked_groups,
                "disabled_profiles": probe_disabled,
            }
            if prev_fallbacks < config.max_timeout_fallbacks and _pick_verifier_candidate(probe_ctx, spec) is not None:
                verifier_timeout_fallbacks[role] = prev_fallbacks + 1
                ctx["verifier_timeout_fallbacks"] = verifier_timeout_fallbacks
                disabled_profiles = probe_disabled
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


def _run_plan_commands(config, run, ctx, commands, log_prefix, *, base_sha=None, env_overrides=None):
    records = []
    failures = []
    rdir = _run_dir(config, run["run_id"])
    command_env = dict(env_overrides or {})
    if base_sha:
        command_env["OMB_DIFF_BASE"] = base_sha
    command_options = {"env_overrides": command_env} if command_env else {}
    for index, command in enumerate(commands):
        log_path = rdir / "logs" / f"{log_prefix}-{index}.log"
        code, timed_out = integrations.run_verification_command(
            command, repo_root=run["repo_root"], log_path=log_path,
            timeout_sec=config.default_gate_timeout_sec, **command_options,
        )
        record = {"command": command, "exit_code": code, "timed_out": timed_out, "log_path": str(log_path)}
        if timed_out or code != 0:
            failures.append({"gate": "verification", "reason": "verification_command_failed", **record})
        else:
            log_format = integrations.detect_test_log_format(
                command, strict_unittest_log=bool(ctx.get("strict_unittest_log")),
            )
            if log_format:
                log_rc, log_result, _ = integrations.test_log(config, str(log_path), code, fmt=log_format)
                record["test_log"] = log_result
                if log_rc:
                    failures.append({"gate": "test_log", "reason": f"{log_format}_log_unverified", **record})
        records.append(record)
    return records, failures


def _policy_snapshot(repo: str, head: str) -> str | None:
    """Bind preflight evidence to tracked changes and untracked input bytes."""
    def git(*args):
        return subprocess.check_output(
            ["git", "--no-optional-locks", "-C", repo, *args],
            env=repo_profile.clean_git_env(), timeout=30,
        )

    try:
        if git("rev-parse", "HEAD").strip().decode("ascii") != head:
            return None
        digest = hashlib.sha256(git("diff", "--binary", "--no-ext-diff", "--no-textconv", head, "--"))
        for raw_path in git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
            if not raw_path:
                continue
            path = Path(repo) / os.fsdecode(raw_path)
            st = path.lstat()
            mode = f"{stat.S_IMODE(st.st_mode):o}".encode("ascii")
            if path.is_symlink():
                content = os.fsencode(os.readlink(path))
            elif path.is_file():
                content = integrations.sha256_file(path).encode("ascii")
            else:
                return None
            digest.update(
                raw_path + b"\0" + mode + b"\0" + hashlib.sha256(content).digest()
            )
        return digest.hexdigest()
    except (OSError, subprocess.SubprocessError):
        return None


_VERIFIER_PROFILE_TRACK_KEY = "_track_verifier_profile_consumption"


@contextmanager
def _track_verifier_profile_consumption(ctx: dict):
    """Record profiles consumed by verifiers through the shared loader wrapper."""
    had_key = _VERIFIER_PROFILE_TRACK_KEY in ctx
    previous = ctx.get(_VERIFIER_PROFILE_TRACK_KEY)
    ctx[_VERIFIER_PROFILE_TRACK_KEY] = True
    try:
        yield
    finally:
        if had_key:
            ctx[_VERIFIER_PROFILE_TRACK_KEY] = previous
        else:
            ctx.pop(_VERIFIER_PROFILE_TRACK_KEY, None)


def _record_consumed_repo_profile(ctx: dict, profile: dict | None) -> str | None:
    return review_cache.record_consumed_profile_sha256(
        ctx, review_cache.profile_sha256(profile),
    )


def _acceptance_plan_fingerprint(config, run, ctx, profile=None):
    if profile is None:
        try:
            profile = repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
        except (ValueError, OSError):
            profile = ctx.get("verification_repo_profile")
    merge = ctx.get("merge_candidate")
    if merge:
        return review_cache.merge_acceptance_plan_sha256(ctx, run["repo_root"], profile, merge)
    return review_cache.acceptance_plan_sha256(ctx, run["repo_root"], profile)


def _capture_review_checked_snapshot(config, run, ctx, profile=None):
    if profile is None:
        try:
            profile = repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
        except (ValueError, OSError):
            profile = ctx.get("verification_repo_profile")
    profile_fp = _record_consumed_repo_profile(ctx, profile)
    rc, status, _ = integrations.repo_status(config, run["repo_root"])
    if rc or not status or status.get("status") != "ok":
        return None, "policy_preflight_repo_status_failed"
    res = status["result"]
    if res.get("head") != run["current_sha"]:
        return None, "policy_candidate_changed"
    snap_fp = _policy_snapshot(run["repo_root"], res["head"])
    ignored_paths = spec_copy_ignored_paths(ctx.get("verification_specs"))
    current_ignored_fp = snapshot_ignored_paths(Path(run["repo_root"]), ignored_paths) if ignored_paths else None
    if snap_fp is None or (ignored_paths and current_ignored_fp is None):
        return None, "policy_candidate_unreadable"
    checked = {
        "head": res["head"],
        "dirty": res.get("dirty") is True,
        "fingerprint": snap_fp,
        "ignored_inputs_sha256": current_ignored_fp,
        "acceptance_plan_sha256": _acceptance_plan_fingerprint(config, run, ctx, profile),
        "catalog_sha256": review_cache.file_sha256(ctx.get("catalog_path")),
        "review_repo_profile_sha256": profile_fp,
    }
    return checked, None


def _expected_review_bases(target_repo, context, profile, head_sha, review_base_sha):
    expected = {}
    run = {
        "repo_root": str(target_repo),
        "base_sha": review_base_sha,
        "current_sha": head_sha,
    }
    for spec in context.get("verification_specs") or []:
        if not isinstance(spec, dict):
            continue
        if spec.get("strategy") not in review_cache._REVIEW_BASE_REQUIRED_STRATEGIES:
            continue
        role = spec.get("role")
        if not isinstance(role, str):
            continue
        resolved, _ref, error = verifiers._resolve_effective_review_base(
            run, context, spec, profile,
        )
        expected[role] = None if error else resolved
    return expected


def _run_invariant_commands(config, run, profile, matched_invariants, base_sha, log_prefix, *, env_overrides=None):
    rdir = _run_dir(config, run["run_id"])
    ledger_policy = (profile or {}).get("missing_ledger", "warn")
    return repo_profile.run_invariant_rules(
        rules=matched_invariants,
        config=config,
        repo_root=run["repo_root"],
        command_prefix=f"export OMB_MISSING_LEDGER={ledger_policy} OMB_DIFF_BASE={shlex.quote(base_sha)}; ",
        log_path_fn=lambda inv_idx: rdir / "logs" / f"{log_prefix}-{inv_idx}.log",
        run_command_fn=integrations.run_verification_command,
        env_overrides=env_overrides,
        include_log_path=True,
        gate_name="repo_invariants",
    )


def _verification_preflight(conn, config, run, ctx, now_fn):
    now = int(now_fn())
    run_id = run["run_id"]
    number = store.next_attempt_number(conn, run_id, "verify:preflight")
    policy = ctx.get("verification_policy")
    commands = list(ctx["task_snapshot"].get("verification", []))
    try:
        profile = repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
    except (ValueError, OSError) as exc:
        ctx["verification_plan_error"] = str(exc)
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="invalid_repo_profile",
        )
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="invalid_repo_profile",
                                 context=ctx, now=now)
    profile_fp = _record_consumed_repo_profile(ctx, profile)
    if policy is None and not commands and not (profile or {}).get("invariant_rules"):
        return None
    base_sha = _policy_base_sha(run, ctx)
    rc, status, _ = integrations.repo_status(config, run["repo_root"])
    if rc or not status or status.get("status") != "ok":
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_preflight_repo_status_failed",
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="policy_preflight_repo_status_failed",
            context=ctx, now=now,
        )
    snapshot = status["result"]
    if snapshot["head"] != run["current_sha"]:
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_changed",
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="policy_candidate_changed",
            context=ctx, now=now,
        )
    merge = ctx.get("merge_candidate")
    if merge and not _check_merge_checkout(run["repo_root"], merge["candidate_sha"]):
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="merge_candidate_changed",
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="merge_candidate_changed",
            context=ctx, now=now,
        )
    fingerprint = _policy_snapshot(run["repo_root"], snapshot["head"])
    if fingerprint is None:
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_unreadable",
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="policy_candidate_unreadable",
            context=ctx, now=now,
        )
    if merge:
        paths = _policy_paths(run["repo_root"], base_sha, merge["candidate_sha"], merge=True)
    else:
        paths = _policy_paths(run["repo_root"], base_sha)
        if paths is not None:
            paths.extend(
                path for change in snapshot.get("changes", [])
                for key in ("path", "original_path") if (path := change.get(key))
            )
    if policy is not None:
        try:
            plan = _verification_plan(
                policy, ctx["verification_plan"]["stage"], paths, ctx["explicit_verification_specs"], base_sha,
            )
        except (ValueError, RunnerError) as exc:
            ctx["verification_plan_error"] = str(exc)
            preserve_exhausted_deep_reviews(
                config, run, ctx, list(ctx.get("verification_specs") or []), reason="invalid_verification_plan",
            )
            return store.commit_step(
                conn, run_id, next_state="BLOCKED", reason="invalid_verification_plan",
                context=ctx, now=now,
            )
        ctx["verification_plan"] = plan
        ctx["verification_specs"] = plan["verification_specs"]
        ctx["verification_roles"] = [spec["role"] for spec in plan["verification_specs"]]
        commands = list(dict.fromkeys([*commands, *plan["test_commands"]]))
    invariant_paths = paths
    if invariant_paths is not None:
        invariant_paths = list(set(invariant_paths) | set(ctx["task_snapshot"].get("write_paths", [])))
        if base_sha != run["base_sha"]:
            slice_paths = (
                _policy_paths(run["repo_root"], run["base_sha"], merge["candidate_sha"], merge=True)
                if merge else _policy_paths(run["repo_root"], run["base_sha"])
            )
            invariant_paths = invariant_paths + slice_paths if slice_paths is not None else None
    invariant_rules = (
        [rule for rule in (profile or {}).get("invariant_rules", []) if rule.get("scope", "both") != "push"]
        if invariant_paths is None else
        repo_profile.match_invariant_rules(profile, invariant_paths, scope="gating")
    )
    if policy is None and not commands and not invariant_rules:
        return None
    ignored_paths = spec_copy_ignored_paths(ctx.get("verification_specs"))
    ignored_fp = snapshot_ignored_paths(Path(run["repo_root"]), ignored_paths) if ignored_paths else None
    if ignored_paths and ignored_fp is None:
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_unreadable",
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="policy_candidate_unreadable",
            context=ctx, now=now,
        )
    if ignored_paths and isinstance(ctx.get("review_ignored_inputs_sha256"), str) and ctx.get("review_ignored_inputs_sha256"):
        # Bind the review request to the ignored bytes this preflight actually checked.
        if ctx.get("review_ignored_inputs_sha256") != ignored_fp:
            ctx["review_ignored_inputs_sha256"] = ignored_fp
            if ctx.get("review_only"):
                ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
            if ctx.get("merge_candidate") is not None or "merge_settings_id" in ctx:
                ctx["merge_settings_id"] = review_cache.merge_settings_id(ctx)
    if ctx.get("review_only") and not ctx.get("merge_candidate") and "review_worktree" in ctx:
        ctx["review_worktree"] = fingerprint if snapshot.get("dirty") is True else None
    plan_fp = _acceptance_plan_fingerprint(config, run, ctx, profile)
    catalog_fp = review_cache.file_sha256(ctx.get("catalog_path"))
    recorded_catalog = ctx.get("review_verified_catalog_sha256")
    # Python imports can otherwise create untracked files during the check.
    preflight_env = {"PYTHONDONTWRITEBYTECODE": "1"}
    results, failures = _run_plan_commands(
        config, run, ctx, commands, f"policy-preflight-{number}",
        base_sha=base_sha if policy is not None else None, env_overrides=preflight_env,
    )
    invariant_results, warnings, invariant_failures = _run_invariant_commands(
        config, run, profile, invariant_rules, base_sha, f"policy-invariant-{number}",
        env_overrides=preflight_env,
    )
    failures.extend(invariant_failures)
    if ctx.get("review_only") and recorded_catalog is not None and catalog_fp != recorded_catalog:
        failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
    if fingerprint != _policy_snapshot(run["repo_root"], snapshot["head"]):
        failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
    elif ignored_paths and ignored_fp != snapshot_ignored_paths(Path(run["repo_root"]), ignored_paths):
        failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
    elif plan_fp != _acceptance_plan_fingerprint(config, run, ctx, profile):
        failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
    elif ctx.get("review_only") and catalog_fp != review_cache.file_sha256(ctx.get("catalog_path")):
        failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
    evidence = {
        "base_sha": base_sha, "candidate_sha": snapshot["head"], "dirty": snapshot.get("dirty"),
        "fingerprint": fingerprint, "ignored_inputs_sha256": ignored_fp,
        "acceptance_plan_sha256": plan_fp, "catalog_sha256": catalog_fp,
        "review_repo_profile_sha256": profile_fp,
        "results": results, "failures": failures,
        "invariant_results": invariant_results, "warnings": warnings,
    }
    if policy is None:
        evidence["invariant_rules"] = invariant_rules
        evidence["missing_ledger"] = (profile or {}).get("missing_ledger", "warn")
    ctx["verification_preflight"] = evidence
    if ctx.get("review_verified_acceptance_plan_sha256") is None:
        ctx["review_verified_acceptance_plan_sha256"] = plan_fp
    if ctx.get("review_only") and not ctx.get("review_verified_catalog_sha256"):
        ctx["review_verified_catalog_sha256"] = catalog_fp
    return store.commit_step(
        conn, run_id, next_state="GATING" if failures else "VERIFYING",
        reason="policy_preflight_failed" if failures else "policy_preflight_passed",
        context=ctx, now=int(now_fn()),
        attempt_record=store.AttemptRecord(
            step_name="verify:preflight", attempt=number, status="blocked" if failures else "ok",
            exit_code=int(bool(failures)), started_at=now, finished_at=int(now_fn()),
            result_json=evidence,
        ),
    )


def _invalidate_preflight_after_writable_verifier(ctx, spec) -> bool:
    if (
        (ctx.get("verification_preflight") or ctx.get("review_checked_snapshot"))
        and "verification_policy" not in ctx
        and not spec["read_only"]
        and spec.get("strategy") != "code-test-isolated"
    ):
        # Writable verifiers and GUI builds can change ignored inputs in the
        # main checkout. Isolated code tests run in a separate worktree.
        ctx.pop("verification_preflight", None)
        ctx["verification_preflight_invalidated"] = True
        return True
    return False


def _ignored_input_provenance_mismatch(
    ctx: dict,
    evidence: object,
    *,
    ignored_paths: list[str],
    current_ignored_sha256: str | None,
) -> bool:
    """Whether the request and evidence fail to prove the current ignored bytes."""
    if not ignored_paths:
        return False
    if not isinstance(current_ignored_sha256, str) or not current_ignored_sha256:
        return True
    if ctx.get("review_only") or "review_ignored_inputs_sha256" in ctx:
        if "review_ignored_inputs_sha256" not in ctx:
            return True
        requested = ctx.get("review_ignored_inputs_sha256")
        if (
            not isinstance(requested, str)
            or not requested
            or requested != current_ignored_sha256
        ):
            return True
    if not isinstance(evidence, dict):
        return True
    if "ignored_inputs_sha256" not in evidence:
        return True
    recorded = evidence.get("ignored_inputs_sha256")
    if not isinstance(recorded, str) or not recorded or recorded != current_ignored_sha256:
        return True
    return False


def _stored_preflight_present(ctx: dict) -> bool:
    """Whether a stored preflight record exists; None is legitimate absence."""
    return ctx.get("verification_preflight") is not None


def _preflight_shape_mismatch(preflight: object, *, require_evidence_fields: bool) -> bool:
    """Whether stored preflight evidence has a malformed structural shape."""
    if not isinstance(preflight, dict) or not preflight:
        return True
    for key in ("results", "failures"):
        if key not in preflight:
            if require_evidence_fields:
                return True
            continue
        value = preflight.get(key)
        if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
            return True
    return False


def _stored_preflight_valid(ctx: dict, *, require_evidence_fields: bool) -> bool:
    """Whether a present preflight record passes structural validation."""
    preflight = ctx.get("verification_preflight")
    return preflight is not None and not _preflight_shape_mismatch(
        preflight, require_evidence_fields=require_evidence_fields,
    )


def _checked_snapshot_malformed(ctx: dict) -> bool:
    """Whether a stored review snapshot is present but not a non-empty mapping."""
    if "review_checked_snapshot" not in ctx:
        return False
    snapshot = ctx.get("review_checked_snapshot")
    return snapshot is not None and (not isinstance(snapshot, dict) or not snapshot)


def _stored_verification_evidence_malformed(ctx: dict) -> bool:
    if _checked_snapshot_malformed(ctx):
        return True
    return _stored_preflight_present(ctx) and not _stored_preflight_valid(
        ctx, require_evidence_fields=True,
    )


def _is_legacy_preflight_mismatch(
    ctx: dict,
    preflight: object,
    *,
    candidate_sha: str,
    base_sha: str | None,
    fingerprint: str | None,
    ignored_paths: list[str],
    ignored_inputs_sha256: str | None,
    acceptance_plan_sha256: str | None,
    catalog_sha256: str | None,
    review_only: bool,
) -> bool:
    """Whether a v2-era preflight lacks ignored-input binding and must be refreshed.

    Legacy v2 evidence has no ``ignored_inputs_sha256`` field.  Missing is not a
    valid empty digest: when the current request copies ignored inputs, the old
    evidence cannot prove which ignored bytes its checks consumed.  Refresh is
    allowed only when every other binding still matches the current candidate;
    changed inputs or malformed records must take the normal mismatch path.
    """
    if not isinstance(preflight, dict) or "ignored_inputs_sha256" in preflight:
        return False
    if not ignored_paths or not isinstance(ignored_inputs_sha256, str) or not ignored_inputs_sha256:
        return False
    if ctx.get("review_repo_profile_sha256") is not None:
        # Old evidence cannot prove which profile its checks consumed.
        return False
    if "snapshot_version" in preflight:
        if type(preflight.get("snapshot_version")) is not int or preflight.get("snapshot_version") != 2:
            return False
    required = ("base_sha", "candidate_sha", "dirty", "fingerprint", "results", "failures")
    if any(key not in preflight for key in required):
        return False
    if preflight.get("candidate_sha") != candidate_sha:
        return False
    if base_sha is None or preflight.get("base_sha") != base_sha:
        return False
    if not isinstance(fingerprint, str) or preflight.get("fingerprint") != fingerprint:
        return False
    if type(preflight.get("dirty")) is not bool:
        return False
    if not isinstance(preflight.get("results"), list) or not isinstance(preflight.get("failures"), list):
        return False
    if any(not isinstance(item, dict) for item in preflight["results"]):
        return False
    if any(not isinstance(item, dict) for item in preflight["failures"]):
        return False
    if review_only or "review_ignored_inputs_sha256" in ctx:
        if "review_ignored_inputs_sha256" not in ctx:
            return False
        reviewed_ignored = ctx.get("review_ignored_inputs_sha256")
        if (
            not isinstance(reviewed_ignored, str)
            or not reviewed_ignored
            or reviewed_ignored != ignored_inputs_sha256
        ):
            return False
    if review_only:
        saved_settings = ctx.get("review_settings_id")
        if not isinstance(saved_settings, str) or not saved_settings:
            return False
        if saved_settings != review_cache.review_settings_id(ctx):
            return False
    if ctx.get("merge_candidate") is not None:
        saved_merge = ctx.get("merge_settings_id")
        if not isinstance(saved_merge, str) or not saved_merge:
            return False
        if saved_merge != review_cache.merge_settings_id(ctx):
            return False
    checked_snap = ctx.get("review_checked_snapshot")
    if checked_snap is not None:
        if not isinstance(checked_snap, dict) or not checked_snap:
            return False
        if checked_snap.get("head") != candidate_sha:
            return False
        if type(checked_snap.get("dirty")) is not bool:
            return False
        if checked_snap.get("fingerprint") != fingerprint:
            return False
        if "ignored_inputs_sha256" not in checked_snap:
            return False
        if (
            not isinstance(checked_snap.get("ignored_inputs_sha256"), str)
            or not checked_snap.get("ignored_inputs_sha256")
            or checked_snap.get("ignored_inputs_sha256") != ignored_inputs_sha256
        ):
            return False
    if review_cache.verification_evidence_mismatch(
        ctx,
        candidate_sha=candidate_sha,
        base_sha=base_sha,
        fingerprint=fingerprint,
        ignored_inputs_sha256=ignored_inputs_sha256,
        acceptance_plan_sha256=acceptance_plan_sha256,
        catalog_sha256=catalog_sha256,
        require_source=True,
        require_preflight_candidate=True,
        check_ignored=False,
        check_catalog=review_only,
        check_recorded_catalog=review_only,
        check_recorded_plan=True,
    ):
        return False
    return True


def _guard_verifier_leases(conn, config, run, keys, now_fn):
    if not keys or os.environ.get("OMB_VM_CAPACITY") != "1":
        return config
    owner_thread = threading.get_ident()
    database = conn.execute("PRAGMA database_list").fetchone()[2]

    def renew(duration):
        def check(db):
            return store.renew_run_leases(
                db, run["run_id"], keys, now=int(now_fn()), state="VERIFYING",
                ttl_sec=max(config.default_lease_ttl_sec, duration),
            )

        if threading.get_ident() == owner_thread:
            return check(conn)
        # Nested Finders cannot borrow the dispatch thread's SQLite connection.
        if not database:
            return False
        with closing(sqlite3.connect(Path(database).as_uri() + "?mode=rw",
                                     uri=True, timeout=5, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            return check(db)

    return replace(config, verifier_lease_guard=renew)


def _handle_verifying(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    if _is_stale_merge_run(ctx):
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="stale_merge_review",
        )
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="stale_merge_review",
                                 context=ctx, now=now)
    preflight = ctx.get("verification_preflight")
    ignored_paths = spec_copy_ignored_paths(ctx.get("verification_specs"))
    review_only = bool(ctx.get("review_only"))
    recorded_catalog = ctx.get("review_verified_catalog_sha256")
    if (review_only and recorded_catalog is not None
            and recorded_catalog != review_cache.file_sha256(ctx.get("catalog_path"))):
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_changed",
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="policy_candidate_changed",
            context=ctx, now=now,
        )
    preflight_required_fields = bool(ignored_paths or review_only)
    if (
        _checked_snapshot_malformed(ctx)
        or (preflight is not None and _preflight_shape_mismatch(
            preflight, require_evidence_fields=preflight_required_fields,
        ))
    ):
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_changed",
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="policy_candidate_changed",
            context=ctx, now=now,
        )
    if preflight is None:
        checked_snap = ctx.get("review_checked_snapshot")
        if checked_snap is not None:
            current_ignored_fp = snapshot_ignored_paths(Path(run["repo_root"]), ignored_paths) if ignored_paths else None
            current_plan_fp = _acceptance_plan_fingerprint(config, run, ctx)
            current_catalog_fp = review_cache.file_sha256(ctx.get("catalog_path"))
            current_fingerprint = _policy_snapshot(run["repo_root"], run["current_sha"])
            if (
                _ignored_input_provenance_mismatch(
                    ctx,
                    checked_snap,
                    ignored_paths=ignored_paths,
                    current_ignored_sha256=current_ignored_fp,
                )
                or review_cache.verification_evidence_mismatch(
                    ctx,
                    candidate_sha=run["current_sha"],
                    fingerprint=current_fingerprint,
                    ignored_inputs_sha256=current_ignored_fp,
                    acceptance_plan_sha256=current_plan_fp,
                    catalog_sha256=current_catalog_fp,
                    require_source=True,
                    require_checked_head=True,
                    check_catalog=review_only,
                    check_recorded_catalog=review_only,
                    check_recorded_plan=True,
                )
            ):
                preserve_exhausted_deep_reviews(
                    config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_changed",
                )
                return store.commit_step(
                    conn, run_id, next_state="BLOCKED", reason="policy_candidate_changed",
                    context=ctx, now=now,
                )
    if not (_stored_preflight_present(ctx) or ctx.get("verification_preflight_invalidated")):
        transition = _verification_preflight(conn, config, run, ctx, now_fn)
        if transition is not None:
            return transition
        preflight = ctx.get("verification_preflight")
    if preflight is not None:
        current_ignored_fp = snapshot_ignored_paths(Path(run["repo_root"]), ignored_paths) if ignored_paths else None
        current_plan_fp = _acceptance_plan_fingerprint(config, run, ctx)
        current_catalog_fp = review_cache.file_sha256(ctx.get("catalog_path"))
        current_base_sha = _policy_base_sha(run, ctx)
        current_fingerprint = _policy_snapshot(run["repo_root"], run["current_sha"])
        if _is_legacy_preflight_mismatch(
            ctx,
            preflight,
            candidate_sha=run["current_sha"],
            base_sha=current_base_sha,
            fingerprint=current_fingerprint,
            ignored_paths=ignored_paths,
            ignored_inputs_sha256=current_ignored_fp,
            acceptance_plan_sha256=current_plan_fp,
            catalog_sha256=current_catalog_fp,
            review_only=review_only,
        ):
            # Re-run the latest preflight format instead of inheriting legacy
            # evidence that never bound the ignored input bytes.
            ctx.pop("verification_preflight", None)
            transition = _verification_preflight(conn, config, run, ctx, now_fn)
            if transition is not None:
                return transition
            preflight = ctx.get("verification_preflight")
        if preflight is not None and ignored_paths and "ignored_inputs_sha256" not in preflight:
            preserve_exhausted_deep_reviews(
                config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_changed",
            )
            return store.commit_step(
                conn, run_id, next_state="BLOCKED", reason="policy_candidate_changed",
                context=ctx, now=now,
            )
        if preflight is not None and (
            _ignored_input_provenance_mismatch(
                ctx,
                preflight,
                ignored_paths=ignored_paths,
                current_ignored_sha256=current_ignored_fp,
            )
            or (ignored_paths and current_ignored_fp is None)
            or review_cache.verification_evidence_mismatch(
                ctx,
                candidate_sha=run["current_sha"],
                base_sha=current_base_sha,
                fingerprint=current_fingerprint,
                ignored_inputs_sha256=current_ignored_fp,
                acceptance_plan_sha256=current_plan_fp,
                catalog_sha256=current_catalog_fp,
                require_source=True,
                require_preflight_candidate=True,
                check_catalog=review_only,
                check_recorded_catalog=review_only,
                check_recorded_plan=True,
            )
        ):
            preserve_exhausted_deep_reviews(
                config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_changed",
            )
            return store.commit_step(
                conn, run_id, next_state="BLOCKED", reason="policy_candidate_changed",
                context=ctx, now=now,
            )
    elif review_only and not ctx.get("merge_candidate"):
        checked, reason = _capture_review_checked_snapshot(config, run, ctx)
        if reason:
            preserve_exhausted_deep_reviews(
                config, run, ctx, list(ctx.get("verification_specs") or []), reason=reason,
            )
            return store.commit_step(
                conn, run_id, next_state="BLOCKED", reason=reason,
                context=ctx, now=now,
            )
        prior_checked = ctx.get("review_checked_snapshot")
        if prior_checked is None:
            ctx["review_checked_snapshot"] = checked
            if ctx.get("review_verified_acceptance_plan_sha256") is None:
                ctx["review_verified_acceptance_plan_sha256"] = checked.get("acceptance_plan_sha256")
        elif prior_checked != checked:
            preserve_exhausted_deep_reviews(
                config, run, ctx, list(ctx.get("verification_specs") or []), reason="policy_candidate_changed",
            )
            return store.commit_step(
                conn, run_id, next_state="BLOCKED", reason="policy_candidate_changed",
                context=ctx, now=now,
            )

    def record_post_verifier_snapshot(invalidated: bool):
        if not (invalidated and ctx.get("review_only") and not ctx.get("merge_candidate")):
            return None
        checked, reason = _capture_review_checked_snapshot(config, run, ctx)
        if reason:
            preserve_exhausted_deep_reviews(
                config, run, ctx, list(ctx.get("verification_specs") or []), reason=reason,
            )
            return store.commit_step(
                conn, run_id, next_state="BLOCKED", reason=reason,
                context=ctx, now=now,
            )
        ctx["review_checked_snapshot"] = checked
        if ctx.get("review_verified_acceptance_plan_sha256") is None:
            ctx["review_verified_acceptance_plan_sha256"] = checked.get("acceptance_plan_sha256")
        return None
    linked = conn.execute("SELECT 1 FROM work_item_epochs WHERE run_id=?", (run_id,)).fetchone()

    def clean_candidate():
        rc, snapshot, _ = integrations.repo_status(config, run["repo_root"])
        result = (snapshot or {}).get("result", {})
        return (rc == 0 and result.get("dirty") is False
                and result.get("head") == run["current_sha"])

    # A preflight-backed run may be attached after verification.
    track_checkout = linked or (preflight and preflight.get("dirty") is False)
    started_clean = track_checkout and clean_candidate()

    def bind_work_item_evidence():
        if track_checkout:
            # A later clean batch must never certify a different role's dirty attempt.
            sha = run["current_sha"] if started_clean and clean_candidate() else None
            proofs = dict(ctx.get("work_item_role_checkouts", {}))
            for role in ctx.get("verification_results", {}):
                if role not in completed_roles:
                    proofs[role] = sha
            ctx["work_item_role_checkouts"] = proofs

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

    if (config.pr_review_budget_sec and ctx.get("pr_review_elapsed_sec", 0) >= config.pr_review_budget_sec
            and any(_is_standard_pr_review(ctx, spec) for spec in pending)):
        preserve_exhausted_deep_reviews(config, run, ctx, pending, reason="pr_review_budget_exhausted")
        bind_work_item_evidence()
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="pr_review_budget_exhausted", context=ctx, now=now,
        )

    for spec in pending:
        if "selection" in spec:
            rc, response, _ = integrations.verifier_candidates(config, ctx, spec)
            if rc or not response or not isinstance(response.get("candidates"), list):
                preserve_exhausted_deep_reviews(
                    config, run, ctx, pending, reason="verifier_selector_failed",
                )
                bind_work_item_evidence()
                return store.commit_step(conn, run_id, next_state="BLOCKED",
                                         reason="verifier_selector_failed", context=ctx, now=now)
            ctx.setdefault("verifier_selections", {})[spec["role"]] = response

    task_keys = []
    if not ctx.get("review_only") and os.environ.get("OMB_VM_CAPACITY") == "1":
        task = ctx["task_snapshot"]
        task_keys = store.build_resource_keys(run["repo_root"], task["write_paths"], task["resources"])
        config = _guard_verifier_leases(conn, config, run, task_keys, now_fn)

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
                preserve_exhausted_deep_reviews(
                    config, run, ctx, pending, reason="verifying_no_unblocked_candidates",
                )
                bind_work_item_evidence()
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

        max_workers = max(1, min(config.max_parallel_verifiers, len(assignments)))
        with _track_verifier_profile_consumption(ctx):
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [
                    pool.submit(_run_verifier_once, config, run, ctx, spec, cand, attempt_num, now_fn)
                    for spec, cand, attempt_num in assignments
                ]
                outcomes = [fut.result() for fut in futures]

        attempt_records, needs_retry = _apply_verifier_outcomes(config, run, ctx, outcomes)
        bind_work_item_evidence()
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
            preserve_exhausted_deep_reviews(
                config, run, ctx, pending, reason="verifying_no_unblocked_candidates",
            )
            bind_work_item_evidence()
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
        parallel_specialized_strategies = frozenset({"code-review-deep", "code-test-isolated", "egm-docs"})
        parallel_specialized = [
            s for s in specialized_specs
            if s.get("strategy") in parallel_specialized_strategies and not s.get("resources")
        ]
        if len(parallel_specialized) >= 2 and config.max_parallel_verifiers > 1:
            # Pre-read max attempt counters on the main thread so worker threads never touch sqlite3.Connection.
            attempt_counts: dict[str, int] = {
                row["step_name"]: int(row["max_attempt"] or 0)
                for row in conn.execute(
                    "SELECT step_name, MAX(attempt) AS max_attempt FROM step_attempts WHERE run_id = ? GROUP BY step_name",
                    (run_id,),
                ).fetchall()
            }
            attempt_lock = threading.Lock()

            def _thread_safe_next_attempt(_conn, _rid: str, step_name: str) -> int:
                with attempt_lock:
                    nxt = attempt_counts.get(step_name, 0) + 1
                    attempt_counts[step_name] = nxt
                    return nxt

            def _run_spec_isolated(spec_item: dict):
                local_ctx = copy.deepcopy(ctx)
                recs, okind, preason = verifiers.run_specialized_verifier(
                    None,
                    config,
                    run,
                    local_ctx,
                    spec_item,
                    pick_candidate_fn=_pick_verifier_candidate,
                    next_attempt_fn=_thread_safe_next_attempt,
                    now_fn=now_fn,
                )
                return spec_item, local_ctx, recs, okind, preason

            max_workers = max(1, min(3, config.max_parallel_verifiers, len(parallel_specialized)))
            with _track_verifier_profile_consumption(ctx):
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futs = [pool.submit(_run_spec_isolated, s) for s in parallel_specialized]
                    par_results = [fut.result() for fut in futs]

            attempt_records: list[store.AttemptRecord] = []
            results_map = dict(ctx.get("verification_results") or {})
            substeps_map = dict(ctx.get("verifier_substeps") or {})
            blocked_groups = list(ctx.get("blocked_quota_groups") or [])
            disabled_profiles = list(ctx.get("disabled_profiles") or [])
            quota_resets = list(ctx.get("quota_resets") or [])
            retry_specs: list[dict] = []
            no_cand_specs: list[dict] = []

            for spec_item, local_ctx, recs, okind, _preason in par_results:
                role = spec_item["role"]
                attempt_records.extend(recs)
                for digest in review_cache.consumed_profile_sha256s(local_ctx):
                    review_cache.record_consumed_profile_sha256(ctx, digest)
                if role in (local_ctx.get("verification_results") or {}):
                    results_map[role] = local_ctx["verification_results"][role]
                if role in (local_ctx.get("verifier_substeps") or {}):
                    substeps_map[role] = local_ctx["verifier_substeps"][role]
                for g in local_ctx.get("blocked_quota_groups") or []:
                    if g not in blocked_groups:
                        blocked_groups.append(g)
                for p in local_ctx.get("disabled_profiles") or []:
                    if p not in disabled_profiles:
                        disabled_profiles.append(p)
                for rts in local_ctx.get("quota_resets") or []:
                    if rts not in quota_resets:
                        quota_resets.append(rts)
                if okind == "retry":
                    retry_specs.append(spec_item)
                elif okind == "no_candidate":
                    no_cand_specs.append(spec_item)

            ctx["verification_results"] = results_map
            bind_work_item_evidence()
            ctx["verifier_substeps"] = substeps_map
            ctx["blocked_quota_groups"] = blocked_groups
            ctx["disabled_profiles"] = disabled_profiles
            ctx["quota_resets"] = quota_resets

            end_now = int(now_fn())
            if retry_specs or no_cand_specs:
                if retry_specs and all(_pick_verifier_candidate(ctx, s) is not None for s in retry_specs):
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
                preserve_exhausted_deep_reviews(config, run, ctx, [*retry_specs, *no_cand_specs])
                preserve_exhausted_deep_reviews(
                    config, run, ctx, pending, reason="verifying_no_unblocked_candidates",
                )
                bind_work_item_evidence()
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
                reason="verifying_complete" if not remaining_after else "specialized_verifiers_parallel_completed",
                context=ctx,
                attempt_records=attempt_records,
                now=end_now,
            )

        # Order specialized GUI verifiers cleanly: non-GUI/gui-background -> gui-live -> gui-design (so design reuses captured screenshots).
        first_tier = [s for s in specialized_specs if s.get("strategy") not in ("gui-live", "gui-design")]
        second_tier = [s for s in specialized_specs if s.get("strategy") == "gui-live"]
        spec = first_tier[0] if first_tier else (second_tier[0] if second_tier else specialized_specs[0])
        needs_lease = not (
            spec.get("strategy") == "gui-live"
            and (
                not ctx.get("live_gui_authorized")
                or bool(ctx.get("gui_background_failed"))
                or verifiers.skip_live_after_background(ctx, spec)
            )
        )
        res_keys = store.build_resource_keys(run["repo_root"], [], spec.get("resources", [])) if needs_lease else []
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
            if res_keys:
                config = _guard_verifier_leases(conn, config, run, task_keys + res_keys, now_fn)
            with _track_verifier_profile_consumption(ctx):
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
                store.release_resource_keys(conn, run_id, [k for k in res_keys if k not in task_keys])

        invalidated = _invalidate_preflight_after_writable_verifier(ctx, spec)
        post_transition = record_post_verifier_snapshot(invalidated)
        if post_transition is not None:
            return post_transition
        bind_work_item_evidence()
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
            preserve_exhausted_deep_reviews(config, run, ctx, [spec])
            preserve_exhausted_deep_reviews(
                config, run, ctx, pending, reason="verifying_no_unblocked_candidates",
            )
            bind_work_item_evidence()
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
        preserve_exhausted_deep_reviews(
            config, run, ctx, pending, reason="verifying_no_unblocked_candidates",
        )
        bind_work_item_evidence()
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
        if res_keys:
            config = _guard_verifier_leases(conn, config, run, task_keys + res_keys, now_fn)
        with _track_verifier_profile_consumption(ctx):
            outcome = _run_verifier_once(config, run, ctx, spec, cand, attempt_num, now_fn)
    finally:
        if res_keys:
            store.release_resource_keys(conn, run_id, [k for k in res_keys if k not in task_keys])

    invalidated = _invalidate_preflight_after_writable_verifier(ctx, spec)
    post_transition = record_post_verifier_snapshot(invalidated)
    if post_transition is not None:
        return post_transition

    attempt_records, needs_retry = _apply_verifier_outcomes(config, run, ctx, [outcome])
    bind_work_item_evidence()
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
        preserve_exhausted_deep_reviews(
            config, run, ctx, pending, reason="verifying_no_unblocked_candidates",
        )
        bind_work_item_evidence()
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

    # 0. Check merge review version & independent verifier results when configured
    merge = ctx.get("merge_candidate")
    if merge and merge.get("merge_findings_version") != MERGE_FINDINGS_VERSION:
        failures.append({"gate": "verifying", "reason": "stale_merge_review"})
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
            if merge and vr and vr.get("verdict") == "pass":
                if vr.get("checked_sha") != merge["candidate_sha"] or vr.get("unverified_items"):
                    failures.append({"gate": "verifying", "role": role, "reason": "incomplete_merge_evidence"})
                if spec.get("strategy") == "code-review-deep" and (
                    vr.get("merge_findings_version") != MERGE_FINDINGS_VERSION
                    or vr.get("synthesizer_skipped")
                ):
                    failures.append({"gate": "verifying", "role": role, "reason": "stale_merge_review"})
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
    if merge:
        checks = merge_gui.check(conn, config, run["repo_root"], merge,
                                 ctx["verification_repo_profile"], specs)
        if checks or ctx.get("merge_gui"):
            gate_checks["merge_gui"] = checks
            if checks != ctx.get("merge_gui") or any(c.get("verdict") != "pass" for c in checks.values()):
                failures.append({"gate": "merge_gui", "reason": "merge_gui_evidence_changed"})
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
        profile = repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
        spec_profile = spec_successors.guard_profile(config, Path(run["repo_root"]), run, profile)
    except (ValueError, OSError) as exc:
        profile_error = exc
    else:
        _record_consumed_repo_profile(ctx, profile)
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
    preflight = ctx.get("verification_preflight")
    preflight_present = _stored_preflight_present(ctx)
    preflight_valid = _stored_preflight_valid(ctx, require_evidence_fields=True)
    checked_snapshot_malformed = _checked_snapshot_malformed(ctx)
    ignored_paths = spec_copy_ignored_paths(ctx.get("verification_specs"))
    current_ignored_fp = snapshot_ignored_paths(Path(run["repo_root"]), ignored_paths) if ignored_paths else None
    current_plan_fp = _acceptance_plan_fingerprint(config, run, ctx, profile)
    current_catalog_fp = review_cache.file_sha256(ctx.get("catalog_path"))
    current_fingerprint = _policy_snapshot(run["repo_root"], cur_sha)
    recorded_catalog = ctx.get("review_verified_catalog_sha256")
    verification_untrusted = False
    verify_results = []
    if review_only and recorded_catalog is not None and recorded_catalog != current_catalog_fp:
        failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
        verification_untrusted = True
    if preflight_present:
        if not preflight_valid:
            failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
            verification_untrusted = True
            verify_results = []
        else:
            verify_results = preflight["results"]
            failures.extend(preflight["failures"])
            if (
                _ignored_input_provenance_mismatch(
                    ctx,
                    preflight,
                    ignored_paths=ignored_paths,
                    current_ignored_sha256=current_ignored_fp,
                )
                or checked_snapshot_malformed
                or review_cache.verification_evidence_mismatch(
                    ctx,
                    candidate_sha=cur_sha,
                    base_sha=_policy_base_sha(run, ctx),
                    fingerprint=current_fingerprint,
                    ignored_inputs_sha256=current_ignored_fp,
                    acceptance_plan_sha256=current_plan_fp,
                    catalog_sha256=current_catalog_fp,
                    require_source=True,
                    require_preflight_candidate=True,
                    check_catalog=review_only,
                    check_recorded_catalog=review_only,
                    check_recorded_plan=True,
                )
            ):
                failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
                verification_untrusted = True
    else:
        checked_snap = ctx.get("review_checked_snapshot")
        checked_ok = True
        if review_only and not merge:
            checked, reason = _capture_review_checked_snapshot(config, run, ctx, profile)
            if reason:
                failures.append({"gate": "verification", "reason": reason})
                checked_ok = False
                verification_untrusted = True
            elif checked_snap is not None and checked_snap != checked:
                failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
                checked_ok = False
                verification_untrusted = True
            else:
                ctx["review_checked_snapshot"] = checked
                if ctx.get("review_verified_acceptance_plan_sha256") is None:
                    ctx["review_verified_acceptance_plan_sha256"] = checked.get("acceptance_plan_sha256")
                checked_snap = checked
        if checked_ok and (checked_snap is not None or checked_snapshot_malformed):
            if (
                checked_snapshot_malformed
                or _ignored_input_provenance_mismatch(
                    ctx,
                    checked_snap,
                    ignored_paths=ignored_paths,
                    current_ignored_sha256=current_ignored_fp,
                )
                or review_cache.verification_evidence_mismatch(
                    ctx,
                    candidate_sha=cur_sha,
                    fingerprint=current_fingerprint,
                    ignored_inputs_sha256=current_ignored_fp,
                    acceptance_plan_sha256=current_plan_fp,
                    catalog_sha256=current_catalog_fp,
                    require_source=True,
                    require_checked_dirty=dirty,
                    require_checked_head=True,
                    check_catalog=review_only,
                    check_recorded_catalog=review_only,
                    check_recorded_plan=True,
                )
            ):
                failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
                verification_untrusted = True
        if not verification_untrusted:
            verify_results, command_failures = _run_plan_commands(
                config, run, ctx, task.get("verification", []), f"gate-attempt-{attempt}-verify",
            )
            failures.extend(command_failures)
        else:
            verify_results = []
    gate_checks["verification"] = verify_results
    if review_only and ctx.get("review_verified_catalog_sha256") is None:
        ctx["review_verified_catalog_sha256"] = current_catalog_fp

    # 4. Run acceptance-check if acceptance plan is attached
    if ctx.get("acceptance_plan_path"):
        plan_before = _acceptance_plan_fingerprint(config, run, ctx, profile)
        rc_ac, ac_out, err_ac = integrations.acceptance_check(
            config,
            ctx["acceptance_plan_path"],
            ctx.get("acceptance_results_path"),
        )
        plan_after = _acceptance_plan_fingerprint(config, run, ctx, profile)
        if ctx.get("review_verified_acceptance_plan_sha256") is None:
            ctx["review_verified_acceptance_plan_sha256"] = plan_before
        if plan_before != current_plan_fp or plan_before != plan_after:
            failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
        gate_checks["acceptance_check"] = ac_out or {"error": err_ac[:300]}
        if rc_ac != 0:
            failures.append({"gate": "acceptance_check", "reason": "acceptance_check_failed"})
    else:
        if ctx.get("review_verified_acceptance_plan_sha256") is None:
            ctx["review_verified_acceptance_plan_sha256"] = current_plan_fp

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
    touched_paths_set: set[str] = set()
    non_merge_paths_unknown = False
    if merge:
        merge_bases = list(dict.fromkeys([merge["base_sha"], touched_base_sha, run["base_sha"]]))
        try:
            for base_rev in merge_bases:
                touched_paths_set.update(
                    collect_changed_paths(run["repo_root"], base_rev, merge["candidate_sha"], merge=True)
                )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            gate_checks["merge_changed_paths"] = {"error": str(exc)[:300]}
            failures.append({
                "gate": "companion_paths",
                "reason": "merge_path_collection_failed",
                "error": str(exc)[:300],
            })
    else:
        base_touched = _policy_paths(run["repo_root"], touched_base_sha)
        if base_touched is None:
            non_merge_paths_unknown = True
        else:
            touched_paths_set.update(base_touched)
        if touched_base_sha != run["base_sha"]:
            run_base_touched = _policy_paths(run["repo_root"], run["base_sha"])
            if run_base_touched is None:
                non_merge_paths_unknown = True
            else:
                touched_paths_set.update(run_base_touched)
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
    modified_protected_specs: list[str] = []
    spec_fingerprint: str | None = None
    spec_approved = False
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
        if not merge and non_merge_paths_unknown:
            matched_invariants = [
                rule for rule in (profile or {}).get("invariant_rules", [])
                if rule.get("scope", "both") != "push"
            ]
        else:
            matched_invariants = repo_profile.match_invariant_rules(profile, sorted_touched, scope="gating")
        if verification_untrusted:
            invariant_results = []
        elif (
            preflight_valid
            and isinstance(preflight.get("invariant_results"), list)
            and isinstance(preflight.get("warnings"), list)
            and (
                "verification_policy" in ctx or (
                    preflight.get("base_sha") == touched_base_sha
                    and preflight.get("invariant_rules") == matched_invariants
                    and preflight.get("missing_ledger") == (profile or {}).get("missing_ledger", "warn")
                    and preflight.get("review_repo_profile_sha256") == review_cache.profile_sha256(profile)
                )
            )
        ):
            invariant_results = preflight["invariant_results"]
            warnings.extend(preflight["warnings"])
        else:
            invariant_results, invariant_warnings, invariant_failures = _run_invariant_commands(
                config, run, profile, matched_invariants, touched_base_sha, f"gate-attempt-{attempt}-invariant",
            )
            warnings.extend(invariant_warnings)
            failures.extend(invariant_failures)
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

        if (spec_profile or {}).get("protected_spec_paths"):
            spec_diff_bases: list[str] = []
            for candidate_base in (touched_base_sha, run["base_sha"]):
                if isinstance(candidate_base, str) and candidate_base.strip() and candidate_base not in spec_diff_bases:
                    spec_diff_bases.append(candidate_base)
            branch_base_ref = spec_profile.get("branch_base_ref")
            if isinstance(branch_base_ref, str) and branch_base_ref.strip():
                mb = repo_profile.resolve_merge_base(Path(run["repo_root"]), branch_base_ref, cur_sha or "HEAD")
                if mb and mb not in spec_diff_bases:
                    spec_diff_bases.append(mb)
            modified_existing_set: set[str] = set()
            for base_rev in spec_diff_bases:
                modified_existing_set.update(_git_modified_or_deleted_paths(run["repo_root"], base_rev))
            modified_protected_specs = repo_profile.match_protected_spec_paths(
                spec_profile, sorted(modified_existing_set)
            )
            if modified_protected_specs:
                spec_fingerprint = _compute_spec_change_fingerprint(run["repo_root"], modified_protected_specs)
                spec_approved = _has_valid_spec_change_approval(
                    run,
                    spec_paths=modified_protected_specs,
                    fingerprint=spec_fingerprint,
                    sha=cur_sha,
                )
                source = None
                if not spec_approved and not failures and gate_checks["repo_status"]["dirty"] is False:
                    source = spec_successors.inherited(
                        conn, config, Path(run["repo_root"]), run, cur_sha, modified_protected_specs,
                    )
                    spec_approved = source is not None
                gate_checks["protected_spec_paths"] = {
                    "decision": "inherited" if source else ("direct" if spec_approved else "requires_approval"),
                    **({"source": source} if source else {}),
                    "paths": modified_protected_specs,
                    "fingerprint": spec_fingerprint,
                    "approved": spec_approved,
                    "requires_approval": True,
                }

    merge = ctx.get("merge_candidate")
    if merge and not _check_merge_checkout(run["repo_root"], merge["candidate_sha"]):
        failures.append({"gate": "merge", "reason": "merge_candidate_changed"})
    needs_spec_approval = (not failures) and bool(modified_protected_specs) and (not spec_approved)

    ctx["gate_summary"] = {
        "passed": (not failures) and (not needs_spec_approval),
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
        status="paused" if needs_spec_approval else ("ok" if not failures else "failed"),
        exit_code=0 if not failures else 1,
        result_json=ctx["gate_summary"],
        started_at=now,
        finished_at=finished_at,
    )

    if needs_spec_approval:
        paths_text = ", ".join(modified_protected_specs)
        ctx["pending_approval_step"] = "GATING"
        ctx["pending_spec_approval"] = {
            "paths": modified_protected_specs,
            "fingerprint": spec_fingerprint,
            "sha": cur_sha,
        }
        ctx["question"] = (
            f"Protected spec file(s) were modified or deleted: {paths_text}. "
            f"Review the specification/contract change and run "
            f"`omb-runner approve --run-id {run_id} --run-now` to approve."
        )
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason="spec_change_requires_approval",
            context=ctx,
            current_sha=cur_sha,
            pause_reason="spec_change_requires_approval",
            attempt_record=attempt_rec,
            now=finished_at,
        )

    if not failures:
        ctx["pending_spec_approval"] = None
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
    ctx.pop("work_item_role_checkouts", None)
    ctx.pop("work_item_verified_checkout", None)
    ctx["verifier_substeps"] = {}
    ctx["gui_results_submitted"] = False
    ctx["gui_background_completed"] = False
    ctx["gui_background_failed"] = False
    ctx["gui_background_results_path"] = None
    ctx["gui_passed_cases"] = {}
    ctx["gui_deferred_cases"] = []
    ctx["gui_built_sha"] = None
    ctx["gui_bound_acceptance_plan_path"] = None
    ctx["gui_bound_plan_sha"] = None
    retry_count = run["retry_count"] + 1
    reason = "retry_with_gate_feedback"
    ctx["fix_minimum_tier_override"] = None
    severity = _classify_fix_loop_failures((ctx.get("fix_feedback") or {}).get("failures"))
    should_escalate = retry_count >= ESCALATE_FROM_RETRY or severity == "severe"
    if should_escalate:
        pre_esc_verifier = _pick_verifier_candidate(ctx, {"role": "default"})
        escalation = _escalate_exec_candidates(ctx)
        if escalation:
            pin_id = pre_esc_verifier["id"] if pre_esc_verifier else escalation["from_profile"]
            ctx.setdefault("verifier_profile_id", pin_id)
            ctx["escalations"] = [*(ctx.get("escalations") or []), {**escalation, "retry": retry_count}]
            ctx["fix_routing"] = [
                *(ctx.get("fix_routing") or []),
                {"retry": retry_count, "severity": severity, "action": "escalate", **escalation},
            ]
            reason = f"retry_with_gate_feedback_escalated_to_{escalation['to_profile']}"
        else:
            ctx["fix_routing"] = [
                *(ctx.get("fix_routing") or []),
                {
                    "retry": retry_count,
                    "severity": severity,
                    "action": "keep_session",
                    "profile": ctx.get("last_exec_profile_id"),
                },
            ]
    elif severity == "light":
        pre_dg_verifier = _pick_verifier_candidate(ctx, {"role": "default"})
        downgrade = _downgrade_exec_candidates(ctx)
        if downgrade:
            pin_id = pre_dg_verifier["id"] if pre_dg_verifier else downgrade["from_profile"]
            ctx.setdefault("verifier_profile_id", pin_id)
            ctx["fix_routing"] = [
                *(ctx.get("fix_routing") or []),
                {"retry": retry_count, "severity": severity, "action": "downgrade", **downgrade},
            ]
            reason = f"retry_with_gate_feedback_downgraded_to_{downgrade['to_profile']}"
        else:
            ctx["fix_routing"] = [
                *(ctx.get("fix_routing") or []),
                {
                    "retry": retry_count,
                    "severity": severity,
                    "action": "keep_session",
                    "profile": ctx.get("last_exec_profile_id"),
                },
            ]
    else:
        ctx["fix_routing"] = [
            *(ctx.get("fix_routing") or []),
            {
                "retry": retry_count,
                "severity": severity,
                "action": "keep_session",
                "profile": ctx.get("last_exec_profile_id"),
            },
        ]
    return store.commit_step(
        conn,
        run["run_id"],
        next_state="EXECUTING",
        reason=reason,
        context=ctx,
        retry_count=retry_count,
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


def _open_run_slot_lock(locks_dir: Path, idx: int) -> int:
    lock_path = locks_dir / f"run-slot-{idx}.lock"
    if lock_path.is_symlink():
        raise OSError(f"refusing symlink run-slot lock: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    return os.open(lock_path, flags, 0o600)


@contextmanager
def _acquire_run_slot_lock(config: RunnerConfig, ticket=None):
    """Acquire a global OS flock slot under <state_dir>/locks/run-slot-{idx}.lock."""
    slots = config.max_concurrent_runs
    if slots < 1:
        raise ValueError(f"max_concurrent_runs must be a positive integer >= 1, got {slots!r}")
    locks_dir = config.state_dir / "locks"
    if os.environ.get("OMB_VM_CAPACITY") == "1":
        # The dedicated VM's idle timer and local runners observe this flock
        # directory. Keep job databases and evidence in their own state dirs.
        host = Path.home() / "Developer/agent_machinery/runner/state"
        if host.is_dir() and not host.is_symlink():
            locks_dir = host / "locks"
    if locks_dir.is_symlink():
        raise OSError(f"refusing symlink locks directory: {locks_dir}")
    locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    if slots == 1 and (ticket is None or ticket.deadline is None):
        lock_fd = _open_run_slot_lock(locks_dir, 0)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
        return

    acquired_fd: int | None = None
    backoff = 0.02
    max_backoff = 0.25
    while acquired_fd is None:
        for idx in range(slots):
            fd = _open_run_slot_lock(locks_dir, idx)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired_fd = fd
                break
            except BlockingIOError:
                os.close(fd)
            except BaseException:
                os.close(fd)
                raise
        if acquired_fd is None:
            if ticket is None:
                time.sleep(backoff)
            elif not ticket.wait(backoff):
                # The caller handles both admission failures identically.
                yield
                return
            backoff = min(backoff * 1.5, max_backoff)

    try:
        yield
    finally:
        try:
            fcntl.flock(acquired_fd, fcntl.LOCK_UN)
        finally:
            os.close(acquired_fd)


def drive(conn, config: RunnerConfig, run_id: str, *, now_fn=time.time) -> dict:
    run = store.load_run(conn, run_id)
    if run["state"] == "DONE" and _is_stale_merge_run(run["context"], completed=True):
        raise RunnerError("stale_merge_review")
    if run["state"] in store.TERMINAL_OR_PAUSED:
        return build_summary(conn, run_id)
    pid = os.getpid()
    vm = os.environ.get("OMB_VM_CAPACITY") == "1"
    if vm and not store.claim_waiting_run(
        conn, run, pid=pid, now=int(now_fn()),
        lease_horizon=capacity.WAIT_SECONDS + config.default_lease_ttl_sec,
    ):
        return build_summary(conn, run_id)
    try:
        return _drive_admitted(conn, config, run, pid, vm, now_fn)
    finally:
        if vm:
            store.release_waiting_run(conn, run_id, pid)


def _drive_admitted(conn, config, run, pid, vm, now_fn):
    run_id = run["run_id"]
    lane = capacity.workload(run, coding=not run["context"].get("review_only"))
    with capacity.admit(config, run_id, group=lane) as slot, (
        nullcontext() if slot.expired else _acquire_run_slot_lock(config, slot)
    ):
        if slot.expired:
            current = store.load_run(conn, run_id)
            if (current["state"] in store.TERMINAL_OR_PAUSED
                    or current["owner_pid"] != (pid if vm else None)):
                return build_summary(conn, run_id)
            ctx = dict(current["context"])
            now = int(now_fn())
            state = current["state"]
            candidate = (ctx.get("merge_candidate") or {}).get("candidate_sha")
            resumable = state in ("INIT", "EXECUTING", "VERIFYING")
            if candidate and not _check_merge_checkout(current["repo_root"], candidate):
                resumable = False
            if resumable:
                ctx["paused_from_state"] = state
            else:
                preserve_exhausted_deep_reviews(
                    config, current, ctx, list(ctx.get("verification_specs") or []),
                    reason="vm_capacity_timeout",
                )
            store.commit_step(conn, run_id, context=ctx, expected_run=current,
                              next_state="PAUSED_QUOTA" if resumable else "BLOCKED",
                              reason="vm_capacity_timeout", pause_reason="vm_capacity_timeout",
                              resume_after=now + 60 if resumable else None,
                              current_sha=candidate or current["current_sha"], now=now)
            return build_summary(conn, run_id)
        if not vm:
            store.claim_run_owner(conn, run_id, pid=pid, now=int(now_fn()))
        try:
            while True:
                run = store.load_run(conn, run_id)
                if run["state"] in store.TERMINAL_OR_PAUSED or (vm and run["owner_pid"] != pid):
                    return build_summary(conn, run_id)
                store.touch_run_heartbeat(conn, run_id, pid=pid, now=int(now_fn()))
                handler = HANDLERS[run["state"]]
                handler(conn, config, run, now_fn)
                if not vm:
                    store.touch_run_heartbeat(conn, run_id, pid=pid, now=int(now_fn()))
        finally:
            if not vm:
                try:
                    store.clear_run_owner(conn, run_id)
                except Exception:
                    pass


def resume_run(conn, config: RunnerConfig, run_id: str, *, now_fn=time.time) -> dict:
    now = int(now_fn())
    run = store.load_run(conn, run_id)
    if run["state"] == "PAUSED_QUOTA":
        if run["resume_after"] is not None and now < run["resume_after"]:
            return build_summary(conn, run_id)
        ctx = dict(run["context"])
        if "coding_checkpoint" in ctx:
            saved = ctx["coding_checkpoint"]
            if not saved or saved != _coding_checkpoint(run["repo_root"]):
                raise RunnerError("coding_checkout_changed_during_quota_pause")
        if run["pause_reason"] == "vm_capacity_timeout" and ctx.get("paused_from_state") == "INIT":
            ctx["paused_from_state"] = None
            store.commit_step(conn, run_id, next_state="INIT", reason="vm_capacity_retry",
                              context=ctx, pause_reason=None, resume_after=None, now=now)
            return drive(conn, config, run_id, now_fn=now_fn)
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


def _approval_input_evidence_state(run, ctx, old_plan_sha, *, config=None):
    """Classify stored verification evidence as match, revalidatable input drift, or invalid."""
    preflight = ctx.get("verification_preflight")
    snapshot = ctx.get("review_checked_snapshot")
    if preflight is None and snapshot is None:
        return "fail"
    if _stored_verification_evidence_malformed(ctx):
        return "fail"
    current_fingerprint = _policy_snapshot(run["repo_root"], run["current_sha"])
    if not isinstance(current_fingerprint, str) or not current_fingerprint:
        return "fail"
    ignored_paths = spec_copy_ignored_paths(ctx.get("verification_specs"))
    if ignored_paths:
        current_ignored_fp = snapshot_ignored_paths(Path(run["repo_root"]), ignored_paths)
        if not isinstance(current_ignored_fp, str) or not current_ignored_fp:
            return "fail"
    else:
        current_ignored_fp = None
    track_request_ignored = bool(ctx.get("review_only") or "review_ignored_inputs_sha256" in ctx)
    requested_ignored = None
    if track_request_ignored:
        if "review_ignored_inputs_sha256" not in ctx:
            return "fail"
        requested_ignored = ctx.get("review_ignored_inputs_sha256")
        if ignored_paths:
            if not isinstance(requested_ignored, str) or not requested_ignored:
                return "fail"
        elif requested_ignored is not None:
            return "fail"
    current_catalog_fp = review_cache.file_sha256(ctx.get("catalog_path"))
    if ctx.get("review_only"):
        recorded_catalog = ctx.get("review_verified_catalog_sha256")
        if recorded_catalog is not None and recorded_catalog != current_catalog_fp:
            return "fail"
        recorded_plan = ctx.get("review_verified_acceptance_plan_sha256")
        if recorded_plan is not None and recorded_plan != old_plan_sha:
            return "fail"
    require_expected_profile = bool(
        "review_repo_profile_sha256" in ctx or "verification_repo_profile" in ctx
    )
    if "review_repo_profile_sha256" in ctx:
        expected_profile_fp = ctx.get("review_repo_profile_sha256")
    elif "verification_repo_profile" in ctx:
        expected_profile_fp = review_cache.profile_sha256(ctx.get("verification_repo_profile"))
    else:
        expected_profile_fp = None
    if config is not None:
        try:
            current_profile = repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
        except (ValueError, OSError):
            return "fail"
        current_profile_fp = review_cache.profile_sha256(current_profile)
    elif "verification_repo_profile" in ctx:
        current_profile_fp = review_cache.profile_sha256(ctx.get("verification_repo_profile"))
    else:
        current_profile_fp = expected_profile_fp
    expected_base = _policy_base_sha(run, ctx)
    changed = track_request_ignored and requested_ignored != current_ignored_fp
    for consumed_profile in review_cache.consumed_profile_sha256s(ctx):
        if require_expected_profile and consumed_profile != expected_profile_fp:
            return "fail"
        if consumed_profile != current_profile_fp:
            changed = True
    for kind, evidence in (("preflight", preflight), ("snapshot", snapshot)):
        if evidence is None:
            continue
        if not isinstance(evidence, dict) or not evidence:
            return "fail"
        if kind == "preflight":
            if evidence.get("candidate_sha") != run["current_sha"]:
                return "fail"
            if evidence.get("base_sha") != expected_base:
                return "fail"
        else:
            if evidence.get("head") != run["current_sha"]:
                return "fail"
        if type(evidence.get("dirty")) is not bool:
            return "fail"
        if "fingerprint" not in evidence or not isinstance(evidence.get("fingerprint"), str):
            return "fail"
        if "ignored_inputs_sha256" not in evidence:
            return "fail"
        if ctx.get("review_only"):
            if "catalog_sha256" not in evidence or evidence.get("catalog_sha256") != current_catalog_fp:
                return "fail"
        if "acceptance_plan_sha256" not in evidence or evidence.get("acceptance_plan_sha256") != old_plan_sha:
            return "fail"
        if "review_repo_profile_sha256" in evidence:
            recorded_profile = evidence.get("review_repo_profile_sha256")
        elif require_expected_profile and expected_profile_fp is not None:
            return "fail"
        else:
            recorded_profile = None
        if require_expected_profile and recorded_profile != expected_profile_fp:
            return "fail"
        if recorded_profile != current_profile_fp:
            changed = True
        recorded_ignored = evidence.get("ignored_inputs_sha256")
        if ignored_paths and not isinstance(recorded_ignored, str):
            return "fail"
        if track_request_ignored and recorded_ignored != requested_ignored:
            return "fail"
        if evidence.get("fingerprint") != current_fingerprint or recorded_ignored != current_ignored_fp:
            changed = True
    return "revalidate" if changed else "match"


def _refresh_review_identity_after_revalidation(config, run, ctx):
    """Keep stored review request identity aligned with revalidated trusted inputs."""
    ctx.pop("review_consumed_repo_profile_sha256s", None)
    ctx.pop("review_verified_repo_profile_sha256", None)
    if not ctx.get("review_only"):
        return
    try:
        current_profile = repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
    except (ValueError, OSError):
        current_profile = ctx.get("verification_repo_profile")
    ctx["review_repo_profile_sha256"] = review_cache.profile_sha256(current_profile)
    ignored_paths = spec_copy_ignored_paths(ctx.get("verification_specs"))
    if ignored_paths and ("review_ignored_inputs_sha256" in ctx or ctx.get("review_only")):
        current_ignored = snapshot_ignored_paths(Path(run["repo_root"]), ignored_paths)
        if isinstance(current_ignored, str) and current_ignored:
            ctx["review_ignored_inputs_sha256"] = current_ignored
    if ctx.get("merge_candidate") is None and "review_worktree" in ctx:
        rc, status, _ = integrations.repo_status(config, run["repo_root"])
        if rc == 0 and isinstance(status, dict) and status.get("status") == "ok":
            result = status.get("result") or {}
            if result.get("head") == run["current_sha"]:
                if result.get("dirty") is True:
                    fingerprint = _policy_snapshot(run["repo_root"], result["head"])
                    if isinstance(fingerprint, str) and fingerprint:
                        ctx["review_worktree"] = fingerprint
                else:
                    ctx["review_worktree"] = None


def approve_run(
    conn,
    config: RunnerConfig,
    run_id: str,
    *,
    note: str | None = None,
    allow_spec_successors: bool = False,
    acceptance_plan_path: str | None = None,
    acceptance_results_path: str | None = None,
    authorize_live_gui: bool = False,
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
    plan_replaced = False
    cleared_plan_roles: set[str] = set()
    if acceptance_plan_path:
        old_plan_path = ctx.get("acceptance_plan_path")
        old_plan_sha = ctx.get("acceptance_plan_sha256")
        evidence_plan_sha = old_plan_sha
        if evidence_plan_sha is None:
            evidence_plan_sha = _acceptance_plan_fingerprint(config, run, ctx)
        new_plan_path = str(Path(acceptance_plan_path).resolve())
        ctx["acceptance_plan_path"] = new_plan_path
        plan_sha = _acceptance_plan_fingerprint(config, run, ctx)
        ctx["acceptance_plan_sha256"] = plan_sha
        plan_replaced = (new_plan_path != old_plan_path or plan_sha != old_plan_sha)
        if plan_replaced:
            dependent_roles = {
                spec.get("role") for spec in ctx.get("verification_specs") or []
                if isinstance(spec, dict)
                and spec.get("strategy") in ("gui-external", "gui-background", "gui-live", "gui-design")
            }
            results = dict(ctx.get("verification_results") or {})
            substeps = dict(ctx.get("verifier_substeps") or {})
            retained_completed = (
                any(role not in dependent_roles for role in results)
                or any(role not in dependent_roles for role in substeps)
            )
            evidence_state = (
                _approval_input_evidence_state(run, ctx, evidence_plan_sha, config=config)
                if retained_completed else "match"
            )
            if evidence_state == "fail":
                # Never drop submitted inputs or silently resume on a rejected
                # approval. Without --run-now keep the old checkpoint resumable.
                if not run_now:
                    raise RunnerError("approval_input_rejected")
                # With --run-now let normal verification checks fail closed on
                # the unchanged trusted checkpoint.
                pending = run["context"].get("pending_approval_step") or "MODEL_SELECTED"
                next_state = (
                    pending
                    if pending in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING", "GATING")
                    else "GATING"
                )
                store.commit_step(
                    conn, run_id, next_state=next_state, reason="operator_approved",
                    context=dict(run["context"]), authorized=True,
                    pause_reason=None, resume_after=None, now=now,
                )
                return drive(conn, config, run_id, now_fn=now_fn)
            if evidence_state == "revalidate":
                _refresh_review_identity_after_revalidation(config, run, ctx)
                for role in list(results):
                    result = results[role]
                    if (role in dependent_roles or not isinstance(result, dict)
                            or result.get("verdict") == "pass"):
                        results.pop(role, None)
                        cleared_plan_roles.add(role)
                for role in list(substeps):
                    if role not in results:
                        cleared_plan_roles.add(role)
                substeps = {}
                ctx.pop("work_item_role_checkouts", None)
                ctx.pop("work_item_verified_checkout", None)
            else:
                for role in list(results):
                    if role in dependent_roles:
                        results.pop(role, None)
                        cleared_plan_roles.add(role)
                for role in dependent_roles:
                    substeps.pop(role, None)
            ctx["verification_results"] = results
            ctx["verifier_substeps"] = substeps
            ctx.pop("verification_preflight", None)
            ctx.pop("review_checked_snapshot", None)
            ctx.pop("review_verified_acceptance_plan_sha256", None)
            ctx.pop("verification_preflight_invalidated", None)
            ctx["gui_bound_acceptance_plan_path"] = None
            ctx["gui_bound_plan_sha"] = None
            ctx["gui_background_completed"] = False
            ctx["gui_background_failed"] = False
            ctx["gui_background_results_path"] = None
            ctx["gui_passed_cases"] = {}
            ctx["gui_deferred_cases"] = []
            ctx["gui_results_submitted"] = False
            if not acceptance_results_path:
                ctx["acceptance_results_path"] = None
    if acceptance_results_path:
        ctx["acceptance_results_path"] = str(Path(acceptance_results_path).resolve())
        ctx["gui_results_submitted"] = True
    if authorize_live_gui or run.get("pause_reason") == "awaiting_live_gui_authorization":
        ctx["live_gui_authorized"] = True
    ctx["dry_run"] = False
    pending = ctx.get("pending_approval_step") or "MODEL_SELECTED"

    spec_grant = None
    if allow_spec_successors and (pending != "GATING" or not ctx.get("pending_spec_approval")):
        raise RunnerError("not_a_pending_spec_approval")
    if pending == "PLAN_VALIDATED":
        next_state = "PLAN_VALIDATED"
    elif pending == "GATING":
        pending_spec = ctx.get("pending_spec_approval")
        if isinstance(pending_spec, dict) and pending_spec.get("paths"):
            ctx["spec_change_approval"] = {
                "approved": True,
                "approved_at": now,
                "paths": sorted(str(p) for p in pending_spec["paths"]),
                "fingerprint": pending_spec.get("fingerprint"),
                "sha": pending_spec.get("sha"),
                "note": note,
            }
            if allow_spec_successors:
                spec_grant = spec_successors.grant(conn, config, run, ctx["spec_change_approval"])
            ctx["pending_spec_approval"] = None
        next_state = "VERIFYING" if plan_replaced and cleared_plan_roles else "GATING"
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

    if ctx.get("review_only"):
        ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
    if ctx.get("merge_candidate") is not None or "merge_settings_id" in ctx:
        ctx["merge_settings_id"] = review_cache.merge_settings_id(ctx)

    ctx["pending_approval_step"] = None
    ctx["question"] = None
    store.commit_step(
        conn,
        run_id,
        next_state=next_state,
        reason="operator_approved",
        spec_grant=spec_grant,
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


def build_summary(conn, run_id: str, *, run: dict | None = None) -> dict:
    if run is None:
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
        **work_items.planner_display(ctx),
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
        **({"selector_diagnostic": ctx["selector_diagnostic"]} if ctx.get("selector_diagnostic") else {}),
        **({"verification_plan_error": ctx["verification_plan_error"]} if "verification_plan_error" in ctx else {}),
        "last_attempt": {
            "step_name": last_attempt["step_name"],
            "attempt": last_attempt["attempt"],
            "executor": last_attempt["executor"],
            "profile_id": last_attempt["profile_id"],
            "status": last_attempt["status"],
            "exit_code": last_attempt["exit_code"],
        } if last_attempt else None,
        "worker_result": worker_out,
        **({"verification_plan": ctx["verification_plan"]} if "verification_plan" in ctx else {}),
        **({"coding_checkpoint": ctx["coding_checkpoint"]} if "coding_checkpoint" in ctx else {}),
        **({"merge_candidate": ctx["merge_candidate"]} if "merge_candidate" in ctx else {}),
        **({"verifier_selections": ctx["verifier_selections"]} if ctx.get("verifier_selections") else {}),
        "verification_results": ctx.get("verification_results") or {},
        "gate_summary": ctx.get("gate_summary"),
        **({"advisory_unverified": advisory_unverified} if advisory_unverified else {}),
        "updated_at": run["updated_at"],
    }
