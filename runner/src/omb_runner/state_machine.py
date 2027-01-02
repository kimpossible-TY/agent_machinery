"""Deterministic state machine handlers and execution loop for omb-runner."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from functools import partial
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time

from . import __version__, deliver, evolution, gui_backends, merge_gui, merge_tests, selection_policy
from .adapters import CliRequest
from .cli_runner import run_cli
from .verifiers.common import _matches_revision, escape_paths, record_transient_failure
from .config import RunnerConfig
from . import capacity, integrations, spot
from . import delivery_owner, delivery_prepush, delivery_recheck, merge_contract, pr_ownership, pr_publication, trusted_review, vm_delivery
from .private_lock import idle_shutdown_admission, open_lock_file
from .machinery_root import (
    InvalidMachineryRootError,
    VM_MACHINERY_ROOT_FILE,
    normalize_remote_directory as _validated_machinery_root,
    resolve_vm_state_dir,
)
from .preflight import (
    finder_results_current, review_evidence_lines, stamp_verifier_result,
    verification_result_current, verifier_scope_id,
)
from .review_scope import (
    BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
    BRANCH_REVIEW_TASK_ID,
    MALFORMED_ACCEPTANCE_PREFIX,
    MALFORMED_EVIDENCE_PREFIX,
    MALFORMED_LEASE_PREFIX,
    MALFORMED_VERIFICATION_PREFIX,
    current_pr_number, is_stale_delivery_outcome_text, verifier_scope_required, verifier_task,
    checkpoint_acceptance_errors,
    checkpoint_dict,
    checkpoint_evidence_errors,
    lease_errors,
    lease_lists,
    verification_commands,
    verification_errors,
)
from .prompts import (
    FIX_RETRY_GUIDANCE,
    _build_verifier_prompt,
    _build_worker_prompt,
    _review_gate_summary,
)
from .state_locks import (
    admission_shutdown_pending,
    ensure_locks_dir,
    open_admission_lock,
)
from . import merge_comparison, quota_state, spec_successors, vm_context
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
from .catalog_schema import (
    paths_conflict,
    reviewer_priority,
    supports_step,
    validate_catalog,
    write_json_atomic,
)
from .route_binding import (
    normalize_legacy_ranks,
    _candidate_route, _reusable_resume_session, _retain_matching_sessions, _simulation, _simulation_pending,
)
from .review_locations import finding_label
from .verifiers.egm_docs import pending_egm_steps
from .verifiers.code_review import _discard_stale_finder_evidence, preserve_exhausted_deep_reviews
from .verifiers.common import collect_changed_paths, snapshot_ignored_paths, spec_copy_ignored_paths
from .verifiers.merge_findings import (
    MERGE_FINDINGS_VERSION, _classify_finding, _missing_evidence_paths,
    collect_blocking_findings,
    collect_merge_finder_defects,
    collect_preserved_unverified_items,
    collect_stale_merge_finder_defects,
    collect_synth_blocking_findings,
    is_stale_delivery_outcome_finding,
)


def _same_git_worktrees(left, right):
    common = repo_profile.resolve_git_common_dir(Path(left))
    return common is not None and common == repo_profile.resolve_git_common_dir(Path(right))


def _merge_review_run_id(key: bytes, previous_id: str = "") -> str:
    return "merge-" + hashlib.sha256(key + previous_id.encode()).hexdigest()


def _malformed_review_audit(ctx: dict) -> bool:
    """Reject malformed historical evidence before advancing or overwriting a run."""
    substeps = ctx.get("verifier_substeps")
    if substeps is None:
        return False
    if not isinstance(substeps, dict):
        return True
    for sub in substeps.values():
        if not isinstance(sub, dict) or not isinstance(sub.get("prior_scope_audit", []), list):
            return True
        audit = sub.get("stale_finder_defects")
        if audit is not None:
            if not isinstance(audit, dict):
                return True
            for field in ("findings", "unverified_items"):
                values = audit.get(field)
                if values is not None and (not isinstance(values, list)
                                           or any(not isinstance(item, str) for item in values)):
                    return True
        finders = sub.get("finders")
        if finders is not None and (not isinstance(finders, dict) or any(
                role not in ("finder1", "finder2") or not isinstance(finder, dict)
                for role, finder in finders.items())):
            return True
    return False


def _merge_finder_evidence_blocks_retry(previous: dict) -> bool:
    """Apply Finder, synthesis, and audit integrity checks before replacing any merge review."""
    ctx = previous.get("context")
    if ctx is None:
        ctx = {}
    if not isinstance(ctx, dict) or _malformed_review_audit(ctx):
        return True
    merge_candidate = ctx.get("merge_candidate")
    if merge_candidate is not None and not isinstance(merge_candidate, dict):
        return True
    expected_sha = (
        merge_candidate.get("candidate_sha") if isinstance(merge_candidate, dict) else None
    ) or previous.get("current_sha")
    plan = ctx.get("verification_plan")
    if plan is not None and not isinstance(plan, dict):
        return True
    changed_paths = plan.get("changed_paths") if isinstance(plan, dict) else None
    substeps = ctx.get("verifier_substeps")
    if substeps is None:
        substeps = {}
    if not isinstance(substeps, dict):
        return True
    pr_number = current_pr_number(ctx)
    for sub in substeps.values():
        if not isinstance(sub, dict):
            return True
        audit = sub.get("stale_finder_defects")
        if audit is None:
            audit = {}
        if not isinstance(audit, dict):
            return True
        # Missing/None audit fields stay compatible with older checkpoints.
        # Any other non-list value is malformed evidence, never an empty list:
        # it must block (not raise, and not be iterated as text/keys or dropped).
        for field, checker in (
            ("findings", is_stale_delivery_outcome_finding),
            ("unverified_items", is_stale_delivery_outcome_text),
        ):
            values = audit.get(field)
            if values is None:
                continue
            if not isinstance(values, list):
                return True
            if any(not checker(item, pr_number=pr_number) for item in values):
                return True
        finders = sub.get("finders")
        if finders is None:
            continue
        if not isinstance(finders, dict):
            return True
        if not finders:
            continue
        if (not isinstance(expected_sha, str) or not expected_sha
                or not isinstance(changed_paths, list) or not changed_paths
                or any(not isinstance(res, dict) for res in finders.values())):
            return True
        if finder_results_current(ctx, sub):
            if any(res.get("verdict") != "pass" or res.get("findings") or res.get("unverified_items")
                   for res in finders.values()):
                return True
            defects, omissions = collect_merge_finder_defects(
                finders, expected_sha=expected_sha, changed_files=changed_paths,
            )
        else:
            defects, omissions = collect_stale_merge_finder_defects(
                finders, expected_sha=expected_sha, changed_files=changed_paths,
                pr_number=pr_number,
            )
        if defects or omissions:
            return True
    v_results = ctx.get("verification_results")
    if v_results is None:
        v_results = {}
    if not isinstance(v_results, dict):
        return True
    specs = ctx.get("verification_specs")
    if specs is not None and not isinstance(specs, list):
        return True
    specs_by_role: dict[str, dict] = {}
    for spec in specs or []:
        if not isinstance(spec, dict) or not isinstance(spec.get("role"), str):
            return True
        specs_by_role[spec["role"]] = spec
    for role, vr in v_results.items():
        if not isinstance(vr, dict):
            return True
        spec = specs_by_role.get(role)
        if spec is not None and spec.get("strategy") != "code-review-deep":
            continue
        for field in ("findings", "unverified_items"):
            values = vr.get(field)
            if values is not None and (
                    not isinstance(values, list) or any(not isinstance(item, str) for item in values)):
                return True
    return False


def _carry_forward_stale_synth_defects(previous: dict, new_ctx: dict) -> None:
    """Carry concrete old-run synthesis defects into the superseding run's audit.

    If the superseding run is interrupted (e.g. during diff collection) before
    a fresh review finishes, _record_incomplete_deep_review merges these back
    into both verification_results and the report so nothing is lost.
    """
    prev_ctx = previous.get("context")
    if not isinstance(prev_ctx, dict):
        return
    pr_number = current_pr_number(prev_ctx)
    merge_candidate = prev_ctx.get("merge_candidate")
    expected_sha = (
        merge_candidate.get("candidate_sha") if isinstance(merge_candidate, dict) else None
    ) or previous.get("current_sha")
    v_results = prev_ctx.get("verification_results")
    if not isinstance(v_results, dict):
        return
    specs_by_role = {
        spec["role"]: spec
        for spec in (prev_ctx.get("verification_specs") or [])
        if isinstance(spec, dict) and isinstance(spec.get("role"), str)
    }
    prev_substeps = prev_ctx.get("verifier_substeps")
    prev_substeps = prev_substeps if isinstance(prev_substeps, dict) else {}
    target_substeps = dict(new_ctx.get("verifier_substeps") or {})
    changed = False
    for role, vr in v_results.items():
        if not isinstance(vr, dict):
            continue
        spec = specs_by_role.get(role)
        if spec is not None and spec.get("strategy") != "code-review-deep":
            continue
        synth_blocking = collect_synth_blocking_findings(
            vr, expected_sha=expected_sha, pr_number=pr_number,
        )
        synth_unverified = collect_preserved_unverified_items(
            ((role, vr),), pr_number=pr_number,
        )
        prev_sub = prev_substeps.get(role)
        prev_audit = prev_sub.get("stale_finder_defects") if isinstance(prev_sub, dict) else None
        prev_findings = (
            [item for item in (prev_audit.get("findings") or []) if isinstance(item, str)]
            if isinstance(prev_audit, dict) and isinstance(prev_audit.get("findings"), list)
            else []
        )
        prev_unverified = (
            collect_preserved_unverified_items((("audit", prev_audit),), pr_number=pr_number)
            if isinstance(prev_audit, dict)
            else []
        )
        merged_findings = list(dict.fromkeys([*prev_findings, *synth_blocking]))
        merged_unverified = list(dict.fromkeys([*prev_unverified, *synth_unverified]))
        if not merged_findings and not merged_unverified:
            continue
        sub = dict(target_substeps.get(role) or {})
        existing_audit = sub.get("stale_finder_defects") if isinstance(sub.get("stale_finder_defects"), dict) else {}
        sub["stale_finder_defects"] = {
            "findings": list(dict.fromkeys([*(existing_audit.get("findings") or []), *merged_findings])),
            "unverified_items": list(dict.fromkeys([*(existing_audit.get("unverified_items") or []), *merged_unverified])),
        }
        target_substeps[role] = sub
        changed = True
    if changed:
        new_ctx["verifier_substeps"] = target_substeps


def _check_saved_merge_tests(config, run):
    ctx = run["context"]
    if (ctx.get("merge_candidate")
            and (run["state"] == "DONE" or run["state"] == "BLOCKED" and ctx.get("gate_summary") is not None)
            and not merge_tests.matches(config, run, ctx, cached=True)):
        raise RunnerError("stale_merge_test_evidence")


def _is_retryable_diff_incomplete_merge(previous: dict) -> bool:
    """Return True only when a BLOCKED merge run failed solely due to transient diff capture failure
    with no completed Finder/synthesis findings, SHA/evidence defects, or non-pass verdicts that would be lost on retry."""
    if previous.get("state") != "BLOCKED":
        return False
    # Single conservative boundary: malformed/non-stale audit evidence blocks
    # here before any audit list is consumed below (and in the cached path).
    if _merge_finder_evidence_blocks_retry(previous):
        return False
    prior_ctx = previous.get("context")
    if prior_ctx is None:
        prior_ctx = {}
    if not isinstance(prior_ctx, dict):
        return False
    gate_summary = prior_ctx.get("gate_summary")
    if gate_summary is not None and not isinstance(gate_summary, dict):
        return False
    failures = gate_summary.get("failures") if isinstance(gate_summary, dict) else None
    if failures is None:
        failures = []
    if not isinstance(failures, list) or not failures:
        return False
    v_results = prior_ctx.get("verification_results")
    if v_results is None:
        v_results = {}
    if not isinstance(v_results, dict):
        return False
    substeps = prior_ctx.get("verifier_substeps")
    if substeps is None:
        substeps = {}
    if not isinstance(substeps, dict):
        return False
    failed_roles: set[str] = set()
    for failure in failures:
        if not isinstance(failure, dict) or failure.get("gate") != "verifying":
            return False
        role = failure.get("role")
        vr = v_results.get(role) if isinstance(role, str) else None
        if not isinstance(vr, dict):
            return False
        if vr.get("verdict") != "unverified" or vr.get("incomplete_reason") != "merge_review_diff_incomplete":
            return False
        role_sub = substeps.get(role)
        if role_sub is not None and not isinstance(role_sub, dict):
            return False
        audit = role_sub.get("stale_finder_defects") if isinstance(role_sub, dict) else None
        if audit is not None and not isinstance(audit, dict):
            return False
        audit = audit if isinstance(audit, dict) else {}
        # The early common check already rejected non-list/missing-incompatible
        # audit values; normalize only list/None here so membership below is
        # list membership, never string substring or int containment.
        audited_findings = audit.get("findings")
        audited_unverified = audit.get("unverified_items")
        if audited_findings is None:
            audited_findings = []
        if audited_unverified is None:
            audited_unverified = []
        if not isinstance(audited_findings, list) or not isinstance(audited_unverified, list):
            return False
        vr_findings = vr.get("findings")
        vr_unverified = vr.get("unverified_items")
        if vr_findings is None:
            vr_findings = []
        if vr_unverified is None:
            vr_unverified = []
        if not isinstance(vr_findings, list) or not isinstance(vr_unverified, list):
            return False
        # Older checkpoints copied stale audit entries into the result. The common
        # Finder check above still rejects any retained defects in that audit.
        retained_findings = [item for item in vr_findings if item not in audited_findings]
        retained_unverified = [item for item in vr_unverified if item not in audited_unverified]
        if (retained_findings != ["merge_review_diff_incomplete"]
                or retained_unverified != ["merge_review_diff_incomplete"]):
            return False
        failed_roles.add(role)
    for role, vr in v_results.items():
        if role not in failed_roles and (not isinstance(vr, dict) or vr.get("verdict") != "pass"):
            return False
    return True


def _branch_review_task(effective_base_ref, head_sha, branch_changed, goal=None, test_commands=None):
    # The synthetic task is persisted (SQLite context, selector digest,
    # prompts), so render Git paths through the injective escape used by
    # the review manifest; raw surrogateescape paths would fail those
    # UTF-8 boundaries. Bytes recover via escape_path_text's scheme.
    branch_changed_text = escape_paths(branch_changed)
    changed_summary = (
        ", ".join(branch_changed_text[:15]) + (f" (+{len(branch_changed_text) - 15} more)" if len(branch_changed_text) > 15 else "")
        if branch_changed_text
        else "working tree / HEAD snapshot"
    )
    review_goal = (
        goal.strip()
        if isinstance(goal, str) and goal.strip()
        else f"Headless branch-wide code verification for {effective_base_ref}..{head_sha[:8]} ({len(branch_changed)} changed file(s): {changed_summary})"
    )
    synthetic_task = {
        "task_id": BRANCH_REVIEW_TASK_ID,
        "title": "Branch-wide verification",
        "goal": review_goal,
        "depends_on": [],
        "acceptance": [
            f"Audit the full branch diff ({effective_base_ref}..{head_sha[:8]}, {len(branch_changed)} changed file(s): {changed_summary}) and confirm zero BLOCKER or SHOULD_FIX findings.",
            "Headless CLI-only code review and automated test verification (no GUI or browser interaction required).",
            BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
        ],
        "verification": list(test_commands or []),
        "write_paths": [],
        "read_paths": list(branch_changed_text[:40]),
        "resources": [],
        "required_tools": ["repository", "shell"],
        "environment": "local",
        "preference": "balanced",
        "role": "code-reviewer",
    }
    return synthetic_task


def _verified_scope(ctx):
    """An independent review received the synthetic branch task, not the delivery worker task."""
    if not ctx.get("delivery_generation"):
        return ctx
    identity = ctx["merge_candidate"]
    plan = ctx["verification_plan"]
    return {
        "task_snapshot": _branch_review_task(
            identity["base_sha"], identity["candidate_sha"], plan["changed_paths"],
            test_commands=plan.get("test_commands"),
        ),
        "review_base_sha": identity["base_sha"], "merge_candidate": identity,
    }


def _clean_finders_for_retry(finders: dict, *, expected_sha, changed_paths) -> bool:
    if not isinstance(expected_sha, str) or not expected_sha:
        return False
    if not isinstance(changed_paths, list) or not changed_paths:
        return False
    if collect_blocking_findings(finders, expected_sha=expected_sha):
        return False
    defect_findings, defect_unverified = collect_merge_finder_defects(
        finders, expected_sha=expected_sha, changed_files=changed_paths,
    )
    if defect_findings or defect_unverified:
        return False
    for finder_res in finders.values():
        if not isinstance(finder_res, dict) or finder_res.get("verdict") != "pass":
            return False
        if finder_res.get("findings") or finder_res.get("unverified_items"):
            return False
    return True


def _is_preserved_comparison_incomplete(
    role: str,
    result: dict,
    *,
    reason: str,
    preserved_roles: list,
    spec_by_role: dict,
    substeps: dict,
    expected_sha,
    changed_paths,
) -> bool:
    if role not in preserved_roles:
        return False
    spec = spec_by_role.get(role)
    if not isinstance(spec, dict) or spec.get("strategy") != "code-review-deep":
        return False
    role_sub = substeps.get(role)
    finders = role_sub.get("finders") if isinstance(role_sub, dict) else None
    if not isinstance(finders, dict) or not finders:
        return False
    if not _clean_finders_for_retry(finders, expected_sha=expected_sha, changed_paths=changed_paths):
        return False
    missing_finders = [k for k in ("finder1", "finder2") if k not in finders]
    expected_unverified = [
        reason,
        *([f"{role}:{k}" for k in missing_finders] if missing_finders else [f"{role}:synth"]),
    ]
    return (
        result.get("verdict") == "unverified"
        and result.get("incomplete_reason") == reason
        and result.get("role") == role
        and result.get("checked_sha") == expected_sha
        and result.get("findings") == [f"review_status=incomplete: {reason}"]
        and result.get("unverified_items") == expected_unverified
    )


def _approved_spec_pause(previous, events, gate):
    # The gate recorded passed=False while waiting for approval, with no
    # failed check. The actual approval must still cover this exact input.
    checks = gate.get("checks")
    check = checks.get("protected_spec_paths") if isinstance(checks, dict) else None
    return bool(
        isinstance(check, dict) and check.get("decision") == "requires_approval"
        and check.get("approved") is False and check.get("paths") and check.get("fingerprint")
        and len(events) >= 3 and events[-3]["reason"] == "spec_change_requires_approval"
        and events[-2]["from_state"] == "PAUSED_APPROVAL" and events[-2]["to_state"] == "GATING"
        and events[-1]["from_state"] == "GATING"
        and _has_valid_spec_change_approval(previous, spec_paths=check["paths"],
                                            fingerprint=check["fingerprint"], sha=previous["current_sha"])
    )


def _is_retryable_comparison_merge(conn, previous: dict, *, context: dict | None = None) -> bool:
    """Only a transient inability to confirm intact comparison evidence is retryable."""
    if previous.get("state") != "BLOCKED":
        return False
    prior_ctx = previous.get("context")
    if not isinstance(prior_ctx, dict):
        return False
    marker = prior_ctx.get("merge_comparison_block")
    if not isinstance(marker, dict):
        return False
    reason = marker.get("reason")
    if reason not in ("invalid_merge_comparison", "stale_merge_comparison"):
        return False
    if marker.get("stored_corrupt") is True:
        return False
    # Saved official preflight failures always take precedence over comparison recovery.
    if "verification_preflight" in prior_ctx and prior_ctx["verification_preflight"] is not None:
        preflight = prior_ctx["verification_preflight"]
        if not isinstance(preflight, dict) or preflight.get("failures") not in (None, []):
            return False
    events = store.list_transition_events(conn, previous["run_id"])
    if not events or events[-1].get("to_state") != "BLOCKED" or events[-1].get("reason") != reason:
        return False
    gate = prior_ctx.get("gate_summary")
    if gate is not None:
        if (not isinstance(gate, dict) or gate.get("failures") != []
                or not (gate.get("passed") is True or (
                    gate.get("passed") is False and _approved_spec_pause(previous, events, gate)))):
            return False

    merge = prior_ctx.get("merge_candidate")
    if not isinstance(merge, dict):
        return False
    if context is not None:
        restored = context.get("merge_comparison")
        stored = prior_ctx.get("merge_comparison")
        current_merge = context.get("merge_candidate")
        current_plan = context.get("verification_plan")
        if (not isinstance(current_merge, dict)
                or current_merge != merge
                or "comparison_sha256" not in merge
                or not isinstance(restored, dict)
                or not isinstance(stored, dict)
                or stored != restored
                or integrations.canonical_digest(stored) != merge.get("comparison_sha256")):
            return False
        base_sha = merge.get("base_sha")
        candidate_sha = merge.get("candidate_sha")
        if (previous.get("base_sha") != base_sha
                or restored.get("base_sha") != base_sha
                or restored.get("candidate_sha") != candidate_sha
                or not isinstance(restored.get("head_sha"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", restored["head_sha"])
                or restored.get("policy_sha256") != merge.get("policy_sha256")
                or prior_ctx.get("review_base_sha") not in (None, base_sha)
                or not isinstance(current_plan, dict)
                or prior_ctx.get("verification_plan") != current_plan
                or restored.get("plan_sha256") != integrations.canonical_digest(current_plan)):
            return False
        allowed_shas = {candidate_sha}
        if (marker.get("from_state") == "INIT"
                or (marker.get("from_state") == "PAUSED_QUOTA"
                    and marker.get("paused_from_state") == "INIT"
                    and gate is None)):
            allowed_shas.add(base_sha)
        if previous.get("current_sha") not in allowed_shas:
            return False
        if (isinstance(gate, dict) and isinstance(gate.get("checks"), dict)
                and "merge_comparison" in gate["checks"]
                and gate["checks"]["merge_comparison"] != restored):
            return False

    expected_sha = merge.get("candidate_sha") or previous.get("current_sha")
    changed_paths = (prior_ctx.get("verification_plan") or {}).get("changed_paths")
    raw_preserved = marker.get("preserved_incomplete_roles", [])
    if not isinstance(raw_preserved, list) or not all(isinstance(r, str) for r in raw_preserved):
        return False
    specs = prior_ctx.get("verification_specs")
    spec_by_role = (
        {s["role"]: s for s in specs if isinstance(s, dict) and isinstance(s.get("role"), str)}
        if isinstance(specs, list) else {}
    )
    if (not isinstance(specs, list) or len(spec_by_role) != len(specs)
            or context is not None and specs != context.get("verification_specs")):
        return False
    raw_substeps = prior_ctx.get("verifier_substeps")
    if raw_substeps is not None and not isinstance(raw_substeps, dict):
        return False
    substeps = raw_substeps if isinstance(raw_substeps, dict) else {}

    results = prior_ctx.get("verification_results")
    if results is not None and not isinstance(results, dict):
        return False
    if (gate is not None or marker.get("from_state") == "GATING") and any(
            spec.get("required", True) and role not in (results or {}) for role, spec in spec_by_role.items()):
        return False
    if isinstance(results, dict):
        for role, result in results.items():
            if not isinstance(role, str) or not isinstance(result, dict):
                return False
            verdict = result.get("verdict")
            if verdict == "unverified":
                if not _is_preserved_comparison_incomplete(
                    role, result,
                    reason=reason,
                    preserved_roles=raw_preserved,
                    spec_by_role=spec_by_role,
                    substeps=substeps,
                    expected_sha=expected_sha,
                    changed_paths=changed_paths,
                ):
                    return False
                continue
            spec = spec_by_role.get(role)
            if (verdict != "pass" or not spec
                    or merge_contract.role_error(spec, result, expected_sha, merge.get("base_sha"))
                    or not verification_result_current(prior_ctx, result)
                    or (spec.get("strategy") == "code-review-deep"
                        and _missing_evidence_paths(result["evidence"], set(changed_paths or [])))):
                return False
            findings = result.get("findings")
            if findings:
                if not isinstance(findings, list):
                    return False
                for item in findings:
                    if not isinstance(item, str):
                        return False
                    if _classify_finding(item, role="synth")[0] not in ("nit", "follow_up"):
                        return False
    for role_sub in substeps.values():
        if not isinstance(role_sub, dict):
            return False
        finders = role_sub.get("finders")
        if finders is None:
            continue
        if not isinstance(finders, dict):
            return False
        if not finders:
            continue
        if not _clean_finders_for_retry(finders, expected_sha=expected_sha, changed_paths=changed_paths):
            return False
    return True


def _is_stale_merge_run(ctx: dict, *, completed: bool = False) -> bool:
    merge = ctx.get("merge_candidate")
    if not merge:
        return False
    if not isinstance(merge, dict):
        return True
    if completed and merge_contract.stale_checkpoint(ctx, completed=True):
        return True
    if not merge_contract.current_version(merge):
        return True
    v_results = checkpoint_dict(ctx.get("verification_results"))
    for spec in ctx.get("verification_specs") or []:
        if not isinstance(spec, dict):
            return True
        if not spec.get("required", True):
            continue
        role = spec.get("role")
        if not isinstance(role, str):
            return True
        vr = v_results.get(role)
        if vr is not None and (not isinstance(vr, dict) or not verification_result_current(_verified_scope(ctx), vr)):
            return True
        if spec.get("strategy") != "code-review-deep":
            continue
        if vr is None:
            if completed:
                return True
            continue
        if not isinstance(vr, dict):
            return True
        if vr.get("verdict") == "pass" and (
            vr.get("merge_findings_version") != MERGE_FINDINGS_VERSION
            or vr.get("synthesizer_skipped")
        ):
            return True
    return False


def _cached_merge_is_stale(previous: dict, new_ctx: dict) -> bool:
    """Supersede old-scope runs and terminal runs with stale review evidence."""
    state = previous.get("state")
    if state not in ("DONE", "BLOCKED") or _merge_finder_evidence_blocks_retry(previous):
        return False
    previous_ctx = previous.get("context")
    if not isinstance(previous_ctx, dict):
        return False
    try:
        if verifier_scope_required(new_ctx) and verifier_scope_id(previous_ctx) != verifier_scope_id(new_ctx):
            return True
    except (KeyError, TypeError, AttributeError, ValueError):
        return True
    # Only supersede actual old verdicts. Missing roles, inconsistent gates,
    # edited candidate SHAs and broken preflights are not an older protocol.
    if state == "DONE":
        roles = previous_ctx.get("verification_results")
        if not isinstance(roles, dict):
            return False
        return any(isinstance(proof, dict) and (
            (type(proof.get("merge_findings_version")) is int
             and 0 < proof["merge_findings_version"] < MERGE_FINDINGS_VERSION)
            or (verifier_scope_required(previous_ctx) and not verification_result_current(previous_ctx, proof))
        ) for proof in roles.values())
    if "merge_comparison_block" in previous_ctx:
        return False
    # Missing verifier output is expected when preflight already blocked the run.
    if _is_stale_merge_run(previous_ctx, completed=state == "DONE"):
        return True
    substeps = previous_ctx.get("verifier_substeps") or {}
    for spec in previous_ctx.get("verification_specs") or []:
        if spec.get("strategy") != "code-review-deep":
            continue
        sub = substeps.get(spec["role"])
        if isinstance(sub, dict) and sub.get("finders") and not finder_results_current(previous_ctx, sub):
            return True
    return False


def _completed_merge_result_is_stale(previous: dict, new_ctx: dict) -> bool:
    """Whether a cached DONE merge result answers a different/stale review scope."""
    if previous.get("state") != "DONE":
        return False
    previous_ctx = previous.get("context")
    if not isinstance(previous_ctx, dict):
        return True
    try:
        if verifier_scope_required(new_ctx) and verifier_scope_id(previous_ctx) != verifier_scope_id(new_ctx):
            return True
    except (KeyError, TypeError, AttributeError, ValueError):
        return True
    return _is_stale_merge_run(previous_ctx, completed=True)


def _run_dir(config: RunnerConfig, run_id: str) -> Path:
    if not run_id or run_id in (".", "..") or Path(run_id).name != run_id:
        raise RunnerError("invalid_run_id")
    d = config.state_dir.resolve() / "runs" / run_id
    if d.resolve() != d or any((d / sub).is_symlink() for sub in ("logs", "reports")):
        raise RunnerError("unsafe_run_directory")
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _path_in_allowed_writes(rel_path: str, write_paths: list[str]) -> bool:
    p = PurePosixPath(rel_path)
    for wp in write_paths:
        w = PurePosixPath(wp)
        if p == w or w in p.parents:
            return True
    return False


def _needs_lease_renewal(ctx: dict) -> bool:
    return os.environ.get("OMB_VM_CAPACITY") == "1" or (
        bool(ctx.get("spot_checks")) and not ctx.get("dry_run")
    )


def _candidate_git(repo: str, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs", "-C", repo, *args],
        env=repo_profile.clean_git_env(), timeout=30,
    )


def _git_ls_tree_entry(repo: str, revision: str, rel_path: str) -> bytes:
    return _candidate_git(repo, "ls-tree", "-z", revision, "--", rel_path).split(b"\0", 1)[0]


def _expand_write_scope_paths(
    repo: str, base_sha: str, write_paths: list[str],
) -> tuple[list[str] | None, list[str]]:
    """Use the base tree for tracked paths and keep every scope where descendants can appear."""
    normalized: list[str] = []
    for raw in write_paths:
        if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
            raise ValueError("write_paths must contain repository-relative paths")
        path = PurePosixPath(raw)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("write_paths must contain repository-relative paths")
        normalized.append(path.as_posix())
    expanded: dict[str, None] = {}
    directories: dict[str, None] = {}
    for wp in normalized:
        try:
            info = b"" if wp == "." else _git_ls_tree_entry(repo, base_sha, wp)
            is_tree = wp == "." or info.startswith(b"040000 tree ")
            directories[wp] = None
            if not is_tree:
                path = Path(repo) / wp
                if not info and not path.is_symlink() and path.is_dir():
                    continue
                expanded[wp] = None
                continue
            args = ["ls-tree", "-r", "--name-only", "-z", base_sha]
            if wp != ".":
                args.extend(["--", wp])
            out = _candidate_git(repo, *args)
        except (OSError, subprocess.SubprocessError):
            return None, []
        expanded.update(dict.fromkeys(os.fsdecode(entry) for entry in out.split(b"\0") if entry))
    return list(expanded), list(directories)


def _potential_policy_commands(run: dict, ctx: dict, task: dict) -> list[str]:
    """Commands from rules that could match new files inside write_paths before a worker runs."""
    policy = ctx.get("verification_policy")
    plan = ctx.get("verification_plan") or {}
    stage = plan.get("stage")
    if not isinstance(policy, dict) or stage not in ("slice", "pr"):
        return []
    actions = (policy.get("stages") or {}).get(stage)
    if not isinstance(actions, dict):
        return []
    write_paths, _ = lease_lists(task)
    if not write_paths:
        return []
    base_sha = _policy_base_sha(run, ctx)
    paths, directories = _expand_write_scope_paths(run["repo_root"], base_sha, write_paths)
    return list(dict.fromkeys(
        cmd.strip() for rule in verification_policy.matching_rules(actions, paths, directories)
        for cmd in rule.get("test_commands", [])
    ))


def _check_write_scope(
    repo_root: str,
    base_sha: str,
    head_sha: str | None,
    write_paths: list[str],
    status_changes: list[dict],
) -> tuple[list[str], dict | None]:
    """Check uncommitted status changes and committed base..head changes against write_paths."""
    unexpected: list[str] = []
    for entry in status_changes:
        p = entry.get("path")
        if p and not _path_in_allowed_writes(p, write_paths):
            unexpected.append(p)
        orig = entry.get("original_path")
        if orig and not _path_in_allowed_writes(orig, write_paths):
            unexpected.append(orig)
    if head_sha and base_sha and head_sha != base_sha:
        try:
            committed = integrations.committed_changes(repo_root, base_sha, head_sha)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return sorted(set(unexpected)), {
                "gate": "write_scope",
                "reason": "committed_scope_unverified",
                "base_sha": base_sha,
                "head": head_sha,
                "error": str(exc)[:300],
            }
        for p in committed:
            if p and not _path_in_allowed_writes(p, write_paths):
                unexpected.append(p)
    unexpected_sorted = sorted(set(unexpected))
    if unexpected_sorted:
        return unexpected_sorted, {
            "gate": "write_scope",
            "reason": "unexpected_modified_paths",
            "paths": unexpected_sorted,
        }
    return [], None


def _verify_files_path_kind(
    repo_root: str, base_sha: str, verify_rev: str, rel_path: str, *, direct: bool,
) -> str:
    """Classify one path as a directory scope, a verify-files target, or an ignored deletion."""
    root = Path(repo_root)
    path = root / rel_path
    info = _git_ls_tree_entry(repo_root, verify_rev, rel_path)
    base_info = _git_ls_tree_entry(repo_root, base_sha, rel_path) if base_sha and base_sha != verify_rev else b""
    if direct and (
        info.startswith(b"040000 tree ") or base_info.startswith(b"040000 tree ")
        or (not (info or base_info) and path.is_dir() and not path.is_symlink())
    ):
        return "directory"
    if not direct and info.startswith(b"040000 tree "):
        # A file replaced by a directory appears in the diff alongside its new files.
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            return "include"
        return "skip"
    if not info and base_info:
        # A committed deletion has no file bytes to verify. Keep paths that
        # still exist, are present as links, or traverse a symlink parent.
        try:
            path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            if not any(parent.is_symlink() for parent in path.parents if root in parent.parents):
                return "skip"
    if info or base_info or path.exists() or path.is_symlink() or any(
        parent.is_symlink() for parent in path.parents if root in parent.parents
    ):
        return "include"
    return "include" if direct else "skip"


def _resolve_verify_files_paths(
    repo_root: str,
    base_sha: str,
    verify_rev: str,
    write_paths: list[str],
    status_changes: list[dict],
    *,
    committed: dict[str, str] | None = None,
) -> tuple[list[str], str | None]:
    """Resolve file-only paths for verify-files, expanding directory write_paths to changed files."""
    dir_scopes: list[str] = []
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in write_paths:
        wp = PurePosixPath(raw).as_posix()
        if wp == ".":
            dir_scopes.append(wp)
            continue
        try:
            kind = _verify_files_path_kind(
                repo_root, base_sha, verify_rev, wp, direct=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return [], str(exc)[:300]
        if kind == "directory":
            dir_scopes.append(wp)
            continue
        if kind == "skip":
            continue
        if wp not in seen:
            seen.add(wp)
            resolved.append(wp)
    if not dir_scopes:
        return resolved, None
    candidates: set[str] = set()
    if committed is not None:
        candidates.update(committed)
    elif base_sha and verify_rev != base_sha:
        try:
            candidates.update(collect_changed_paths(repo_root, base_sha, verify_rev))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return [], str(exc)[:300]
    for entry in status_changes:
        for key in ("path", "original_path"):
            val = entry.get(key)
            if val:
                candidates.add(PurePosixPath(val).as_posix())
    for p in sorted(candidates):
        if p in seen or not _path_in_allowed_writes(p, dir_scopes):
            continue
        if committed and p in committed and committed[p] != "D":
            resolved.append(p)
            continue
        try:
            kind = _verify_files_path_kind(
                repo_root, base_sha, verify_rev, p, direct=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return [], str(exc)[:300]
        if kind == "include":
            # Keep unexpected entries so verify-files rejects them.
            seen.add(p)
            resolved.append(p)
    return resolved, None


ESCALATE_FROM_RETRY = 2  # from the 2nd gate-failure retry, prefer a stronger exec profile
LIGHT_FIX_MAX_SHOULD_FIX = 2  # <= 2 SHOULD_FIX (with 0 BLOCKER) qualifies for lightweight fix routing
LIGHT_FIX_TARGET_TIER = 2  # Tier-2 coding worker target when downgrading mechanical/light Tier-3 fixes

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
        str(Path(readiness_path).absolute())
        if readiness_path
        else (str(config.default_readiness) if config.default_readiness.exists() or config.default_readiness.is_symlink() else None)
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
    if live_selector and decision_file:
        raise RunnerError("--live-selector and --decision-file are mutually exclusive")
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
        "runtime_cooldowns": {},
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
        "gui_background_scope": None,
        "gui_background_role": None,
        "gui_background_completed": False,
        "gui_background_results_path": None,
        "gui_passed_cases": {},
        "gui_deferred_cases": [],
        "gui_background_handoffs": {},
        "gui_built_sha": None,
        "gui_built_cmd_sha256": None,
    }


def _protect_selector_inputs(root, ctx, config=None):
    sources = [Path(ctx[key]) for key in ("catalog_path", "readiness_path", "selector_state_path",
               "decision_file", "plan_path", "acceptance_plan_path",
               "acceptance_results_path", "handoff_path", "selector_results_path") if ctx.get(key)]
    # The runner's own SQLite database (and its -wal/-shm/-journal
    # siblings, expanded by paths_conflict) must never be a JSON output.
    db_path = getattr(config, "db_path", None) or ctx.get("db_path")
    if db_path:
        sources.append(Path(db_path))
    for name in ("selector-input.json", "dispatch-candidates.json", "fixed-review-input.json",
                 "fixed-review-catalog.json", "resolved-catalog.json", "planning-catalog.json"):
        output = root / name
        if output.is_symlink() or paths_conflict(output, sources):
            raise ValueError("selector_input_output_conflict")


def _policy_paths(repo: str, base_sha: str, head_sha: str | None = None, *, merge: bool = False) -> list[str] | None:
    # Share canonical Git diff path collection with merge review evidence.
    # Working-tree comparisons must expose assume-unchanged/skip-worktree edits
    # through the same review_git_env owner the VM screen and fingerprint use.
    try:
        if merge or head_sha is not None:
            return collect_changed_paths(repo, base_sha, head_sha, merge=merge)
        with integrations.review_git_env(Path(repo)) as env:
            return collect_changed_paths(repo, base_sha, head_sha, merge=merge, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _with_verifier_defaults(specs, catalog_path):
    """Opt in through the catalog. Leave fixed profiles and explicit limits intact."""
    if not specs or not Path(catalog_path).is_file():
        return specs
    try:
        catalog = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RunnerError("invalid_verifier_catalog") from exc
    routes = catalog.get("verifier_routes", {}) if isinstance(catalog, dict) else {}
    if not isinstance(routes, dict) or any(not isinstance(steps, dict) for steps in routes.values()):
        raise RunnerError("invalid_verifier_catalog")
    result = []
    for spec in specs:
        strategy = spec["strategy"]
        if (not (spec.get("profile") or spec.get("selection"))
                and any(key.partition(".")[0] == strategy for key in routes.get(spec["role"], {}))):
            spec = {**spec, "default_selection": True, "selection": {
                "required_tools": ["repository", "shell"],
                "allowed_tiers": [3] if strategy == "code-review-deep" else [2, 3],
            }}
        result.append(spec)
    return result


def _verification_plan(policy, stage, changed_paths, explicit_specs, base_sha, *, write_dirs=(), provisional=False, merge_tree=None):
    plan = verification_policy.build_plan(
        policy, stage=stage, changed_paths=changed_paths, review_base=base_sha, write_dirs=write_dirs,
        provisional=provisional, merge_tree=merge_tree,
    )
    by_role = {spec["role"]: spec for spec in plan["verification_specs"]}
    deferred_roles = set(plan.get("deferred_verifier_roles", ()))
    for spec in explicit_specs:
        role = spec["role"]
        if stage != "merge" and spec["strategy"] != "gui-external" and not (spec.get("profile") or spec.get("selection")):
            raise RunnerError(f"policy_explicit_verifier_requires_profile:{role}")
        if role in deferred_roles:
            continue
        if role in by_role and by_role[role] != spec:
            if not provisional:
                raise RunnerError(f"explicit_verifier_conflicts_with_policy:{role}")
            deferred_roles.add(role)
            del by_role[role]
        else:
            by_role[role] = spec
    plan["verification_specs"] = list(by_role.values())
    if deferred_roles:
        plan["deferred_verifier_roles"] = sorted(deferred_roles)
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


def _vm_run_inputs(config, run):
    repo = Path(run["repo_root"])
    ctx = run["context"]
    recorded_root = run.get("canonical_repo_root")
    vm = vm_context.for_run(repo, ctx, canonical=Path(recorded_root) if recorded_root else None)
    if vm is not None:
        canonical = repo_profile.resolve_canonical_repo_root(repo)
        if repo.resolve() != repo or str(canonical) != run["canonical_repo_root"]:
            raise ValueError("changed_vm_checkout")
        _check_vm_state_location(config, repo, canonical)
        if vm["protected_base"] != (ctx.get("review_base_sha") or run["base_sha"]):
            raise ValueError("changed_vm_protected_base")
        policy = (vm["profile"] or {}).get("verification_policy")
        if policy != ctx.get("verification_policy") or (
            policy is not None and vm["profile"] != ctx.get("verification_repo_profile")
        ):
            raise ValueError("changed_vm_verification_profile")
    return vm


def _check_vm_state_location(config, repo, canonical):
    if any(path.resolve().is_relative_to(root)
           for path in (config.state_dir, config.db_path) for root in (repo, canonical)):
        raise ValueError("vm_state_inside_checkout")


def _receive_vm_inputs(config, repo, head):
    context = vm_context.receive(repo, head)
    if context:
        _check_vm_state_location(config, repo, repo_profile.resolve_canonical_repo_root(repo))
    return context


def _check_vm_protected_base(context, base):
    if context and context["vm_inputs"]["protected_base"] != base:
        raise ValueError("changed_vm_protected_base")


def start_run(*args, **kwargs):
    """Start under the VM admission fence from the first setup step.

    drive() acquires the same shared admission lock, but the pre-drive
    setup (plan/profile/base resolution and run creation) previously
    ran unfenced, letting the idle autostop power off mid-start.
    --preview-policy is read-only (no DB/run mutation) and must not create
    locks or otherwise modify the state directory.
    """
    config = args[1] if len(args) > 1 else kwargs["config"]
    if kwargs.get("preview_policy"):
        return _start_run_impl(*args, **kwargs)
    with _run_admission(config):
        return _start_run_impl(*args, **kwargs)


def _start_run_impl(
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
    evolution_proposal_id: str | None = None,
    dry_run: bool = False,
    max_retries: int = 2,
    strict_unittest_log: bool = False,
    require_clean_commit: bool = False,
    review_base: str | None = None,
    stage: str | None = None,
    preview_policy: bool = False,
    spot_checks: str | None = None,
    now_fn=time.time,
) -> dict:
    plan_file, plan, task = _read_plan_task(plan_path, task_id)
    work_item_id = _resolve_work_item(task, work_item_id)

    target_repo = str(Path(repo_root or plan["project_root"]).resolve())
    rc, status_out, _ = integrations.repo_status(config, target_repo)
    if rc != 0 or not status_out or status_out.get("status") != "ok":
        raise RunnerError("repo_status_failed_at_start")
    base_sha = status_out["result"]["head"]
    vm_handoff = _receive_vm_inputs(config, Path(target_repo), base_sha)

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

    verification_specs = _with_verifier_defaults(verification_specs, resolved_cat)
    clean_review_base = review_base.strip() if isinstance(review_base, str) and review_base.strip() else None
    resolved_review_base_sha = (
        repo_profile.resolve_merge_base(Path(target_repo), clean_review_base, base_sha)
        if clean_review_base
        else None
    )
    if clean_review_base and not resolved_review_base_sha:
        raise RunnerError(f"invalid_review_base:{clean_review_base}")

    profile = repo_profile.load_run_profile(config, Path(target_repo), vm_handoff)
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
        write_paths, _ = lease_lists(task)
        paths, directories = _expand_write_scope_paths(target_repo, policy_base_sha, write_paths)
        if stage == "pr" and paths is not None:
            branch_paths = _policy_paths(target_repo, policy_base_sha)
            paths = [*paths, *branch_paths] if branch_paths is not None else None
        verification_plan = _verification_plan(
            policy, stage, paths, verification_specs, policy_base_sha,
            write_dirs=directories if preview_policy else (), provisional=True,
        )
        if preview_policy:
            _check_vm_protected_base(vm_handoff, policy_base_sha)
            commands = list(dict.fromkeys([*verification_commands(task), *verification_plan["test_commands"]]))
            return {
                "status": "preview", "verification_plan": verification_plan,
                **spot.preview(target_repo, spot_checks, stage, commands, config.default_gate_timeout_sec),
            }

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

    _check_vm_protected_base(vm_handoff, resolved_review_base_sha or base_sha)
    context.update(vm_handoff)
    context.update(work_items.planner_display(task))
    context["live_egm"] = live_egm
    if evolution_proposal_id:
        context["evolution_proposal_id"] = evolution_proposal_id
    spot.bind(context, target_repo, spot_checks, stage)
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


def _candidate_changed_gitlinks(repo: str, base_sha: str, candidate_sha: str) -> bool:
    """True when candidate changes any root gitlink; fail closed on inspection error."""
    try:
        env = repo_profile.clean_git_env()

        def links(revision):
            output = subprocess.check_output(
                ["git", "--no-optional-locks", "--no-replace-objects", "-C", repo,
                 "ls-tree", "-r", "-z", "--full-tree", revision],
                env=env, timeout=30, stderr=subprocess.DEVNULL,
            )
            entries = {}
            for row in output.split(b"\0"):
                if not row:
                    continue
                meta, sep, path = row.partition(b"\t")
                if not sep:
                    return None
                mode, _kind, oid = meta.split()
                if mode == b"160000":
                    entries[path] = oid
            return entries

        base_links = links(base_sha)
        candidate_links = links(candidate_sha)
        return base_links is None or candidate_links is None or base_links != candidate_links
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def _check_merge_checkout(
    repo: str, candidate_sha: str, *, verify_gitlink_head: bool = True,
) -> bool:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "-C", repo,
         "status", "--porcelain=v1", "--untracked-files=all"],
        capture_output=True, env=repo_profile.clean_git_env(), timeout=30, check=False,
    )
    return (
        proc.returncode == 0 and not proc.stdout
        and _policy_snapshot(repo, candidate_sha) is not None
        and integrations.checkout_matches_revision(
            repo, candidate_sha, verify_gitlink_head=verify_gitlink_head,
        )
    )


def _merge_review_identity(
    config, repo: str, base_sha: str, candidate_sha: str, *, vm=None,
    verify_gitlink_head: bool | None = None,
) -> tuple[dict, dict]:
    for name, sha in (("base", base_sha), ("candidate", candidate_sha)):
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
            raise RunnerError(f"merge_{name}_must_be_full_sha")
    if verify_gitlink_head is None:
        verify_gitlink_head = _candidate_changed_gitlinks(repo, base_sha, candidate_sha)
    if not _check_merge_checkout(repo, candidate_sha, verify_gitlink_head=verify_gitlink_head):
        raise RunnerError("merge_requires_exact_clean_candidate")
    proc = subprocess.run(
        ["git", "--no-replace-objects", "-C", repo, "merge-base", "--is-ancestor", base_sha, candidate_sha],
        capture_output=True, env=repo_profile.clean_git_env(), timeout=30, check=False,
    )
    if proc.returncode != 0:
        raise RunnerError("merge_base_must_be_ancestor_of_candidate")
    policy_commit = vm["merge_policy_commit"] if vm is not None else merge_gui.policy_commit(config, Path(repo), base_sha)
    if policy_commit is None:
        raise RunnerError("missing_vm_merge_policy_commit")
    profile = repo_profile.load_merge_policy_profile(Path(repo), policy_commit)
    if vm is not None:
        try:
            vm_context.validate_merge_profile(vm, profile)
        except ValueError as exc:
            raise RunnerError(str(exc)) from exc
    if "verification_policy" not in profile:
        raise RunnerError("merge_policy_required_at_base")
    identity = {
        "base_sha": base_sha,
        "candidate_sha": candidate_sha,
        "policy_sha256": merge_comparison.policy_digest(profile),
        "policy_version": profile["verification_policy"]["version"],
        "merge_findings_version": MERGE_FINDINGS_VERSION,
    }
    if policy_commit != base_sha:
        identity["policy_commit"] = policy_commit
    return vm["profile"] if vm is not None else profile, identity


def start_review_run(*args, **kwargs):
    """Review start under the VM admission fence (see start_run)."""
    config = args[1] if len(args) > 1 else kwargs["config"]
    if kwargs.get("preview_policy"):
        return _start_review_run_impl(*args, **kwargs)
    with _run_admission(config):
        return _start_review_run_impl(*args, **kwargs)


def _start_review_run_impl(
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
    routing_intent: str | None = None,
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
    spot_checks: str | None = None,
    now_fn=time.time,
) -> dict:
    """Start a read-only branch-wide verification run (no worker execution or repo mutations)."""
    if (plan_path is None) != (task_id is None):
        raise RunnerError("review_plan_and_task_id_required_together")
    task = _read_plan_task(plan_path, task_id)[2] if plan_path is not None else {}
    if routing_intent is not None and (not isinstance(routing_intent, str) or not routing_intent.strip()):
        raise RunnerError("invalid_review_routing_intent")
    work_item_id = _resolve_work_item(task, work_item_id)
    target_repo = str(Path(repo_root).resolve())
    if not Path(target_repo).is_dir():
        raise RunnerError(f"invalid_repo_root:{repo_root}")

    rc, status_out, _ = integrations.repo_status(config, target_repo)
    if rc != 0 or not status_out or status_out.get("status") != "ok":
        raise RunnerError("repo_status_failed_at_start")
    head_sha = status_out["result"]["head"]
    vm_handoff = _receive_vm_inputs(config, Path(target_repo), head_sha)

    merge_candidate = None
    if candidate_sha is not None:
        if stage != "merge":
            raise RunnerError("candidate_sha_requires_merge_stage")
        if any((verify_roles, verify_spec_path, verify_deep_code, verify_code_test, test_commands,
                verify_egm_docs, verify_gui_background, verify_gui_live, verify_gui_design,
                requested_profile, routing_intent, decision_file, authorize_live_gui, live_egm, acceptance_plan_path)):
            raise RunnerError("merge_evidence_requires_base_policy_without_verifier_overrides")
        profile, merge_candidate = _merge_review_identity(
            config, target_repo, base_ref, candidate_sha, vm=vm_handoff.get("vm_inputs"),
            verify_gitlink_head=True if preview_policy else None,
        )
        if head_sha != candidate_sha:
            raise RunnerError("merge_requires_exact_clean_candidate")
    else:
        if stage == "merge" and not preview_policy:
            raise RunnerError("merge_requires_candidate_sha")
        profile = repo_profile.load_run_profile(config, Path(target_repo), vm_handoff)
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
    _check_vm_protected_base(vm_handoff, review_base_sha)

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

    resolved_cat, resolved_readiness, resolved_sel_state = _resolve_selector_paths(
        config,
        catalog_path=catalog_path,
        readiness_path=readiness_path,
        selector_state_path=selector_state_path,
    )
    if not requested_profile:
        verification_specs = _with_verifier_defaults(verification_specs, resolved_cat)
    if requested_profile and any(spec.get("selection") for spec in verification_specs):
        raise RunnerError("cannot_mix_requested_profile_and_verifier_selection")
    if requested_profile:
        verification_specs = [
            {**spec, "profile": spec.get("profile") or requested_profile}
            for spec in verification_specs
        ]
    comparison = None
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
            merge_tree=(target_repo, head_sha) if stage == "merge" else None,
        )
        if merge_candidate:
            comparison = merge_comparison.load(config, target_repo, merge_candidate, verification_plan)
            if comparison:
                merge_candidate["comparison_sha256"] = integrations.canonical_digest(comparison)
        if requested_profile and any(spec.get("selection") for spec in verification_plan["verification_specs"]):
            raise RunnerError("cannot_mix_requested_profile_and_verifier_selection")
        if preview_policy:
            commands = list(dict.fromkeys([*(test_commands or []), *verification_plan["test_commands"]]))
            return {
                "status": "preview", "verification_plan": verification_plan,
                **spot.preview(target_repo, spot_checks, stage, commands, config.default_gate_timeout_sec),
                **({"merge_candidate": merge_candidate} if merge_candidate else {}),
            }

    branch_changed = (
        list(paths or [])
        if merge_candidate and policy is not None
        else (_policy_paths(target_repo, review_base_sha) or [])
    )
    synthetic_task = _branch_review_task(effective_base_ref, head_sha, branch_changed, goal, test_commands)
    review_goal = synthetic_task["goal"]
    if isinstance(requested_profile, str) and requested_profile.strip():
        synthetic_task["requested_profile"] = requested_profile.strip()
    if not merge_candidate and (routing_intent or task.get("routing_intent")):
        synthetic_task["routing_intent"] = routing_intent or task["routing_intent"]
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

    context.update(vm_handoff)
    # Only user or Planner goals may hint at the domain. The synthetic branch
    # summary includes filenames, and a protected merge uses the base policy.
    if not merge_candidate and "routing_intent" not in synthetic_task:
        routing_goal = goal if isinstance(goal, str) and goal.strip() else task.get("goal")
        if isinstance(routing_goal, str) and routing_goal.strip():
            context["review_routing_goal"] = routing_goal
    context.update(work_items.planner_display(task))
    context["live_egm"] = live_egm
    spot.bind(context, target_repo, spot_checks, stage)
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
        if comparison:
            context["merge_comparison"] = comparison
        context.update(
            review_settings_id=review_cache.review_settings_id(context),
            merge_settings_id=review_cache.merge_settings_id(context),
        )
        scope_id = verifier_scope_id(context) if verifier_scope_required(context) else None
        context["verifier_scope_id"] = scope_id
        # Supplemental packet bytes are evidence, not a new review subject.
        # Otherwise changing only a duration could bypass an unresolved finding.
        subject = {k: v for k, v in merge_candidate.items() if k != "comparison_sha256"}
        fields = [context["canonical_repo_root"], subject]
        key = json.dumps([*fields, scope_id], sort_keys=True).encode()
        legacy_key = json.dumps(fields, sort_keys=True).encode()
        if run_id is None:
            run_id = _merge_review_run_id(key)
            lookup_ids = (run_id, _merge_review_run_id(legacy_key))
        elif not isinstance(run_id, str) or not run_id.strip():
            raise RunnerError("invalid_run_id")
        else:
            lookup_ids = (run_id,)

        # Follow both generations of deterministic retries. A legacy successor
        # can contain the only record of a defect found after an interrupted run.
        while True:
            for lookup_id in lookup_ids:
                try:
                    previous = store.load_run(conn, lookup_id)
                except store.RunNotFoundError:
                    continue
                break
            else:
                break
            prior_ctx = previous["context"]
            prior_identity = prior_ctx.get("merge_candidate") if isinstance(prior_ctx, dict) else None
            if (not isinstance(prior_identity, dict)
                    or {k: v for k, v in prior_identity.items() if k != "comparison_sha256"} != subject):
                raise RunnerError(f"review_run_identity_mismatch:{lookup_id}")
            specs = prior_ctx.get("verification_specs", [])
            if not isinstance(specs, list) or not all(isinstance(item, dict) for item in specs):
                raise RunnerError("stale_merge_review")
            if review_cache.review_goal_id(prior_ctx) != review_cache.review_goal_id(context):
                raise RunnerError(f"review_run_identity_mismatch:{lookup_id}")
            _check_saved_merge_tests(config, previous)
            retry_reason = None
            if (prior_identity != merge_candidate or previous["state"] == "DONE"
                    and merge_comparison.has_successor(conn, lookup_id, _merge_review_run_id(key, lookup_id))):
                merge_comparison.check_reselection(previous, target_repo)
                retry_reason = "retry_of_comparison_change"
            elif (previous.get("state") in ("DONE", "BLOCKED", "FAILED", "CANCELLED")
                    and "catalog_sha256" not in prior_ctx):
                if not _merge_finder_evidence_blocks_retry(previous):
                    retry_reason = "retry_of_legacy_run"
            else:
                try:
                    spec_successors.validate_cached_merge(conn, config, Path(target_repo), previous, work_item_id)
                except ValueError:
                    retry_reason = "retry_of_spec_run"
                else:
                    if _is_retryable_comparison_merge(conn, previous, context=context):
                        retry_reason = "retry_of_comparison_run"
                    elif (merge_tests.retryable_start(conn, config, previous, context)
                            and not _merge_finder_evidence_blocks_retry(previous)):
                        retry_reason = "retry_of_incomplete_tests"
                    elif _is_retryable_diff_incomplete_merge(previous):
                        retry_reason = "retry_of_diff_incomplete_run"
                    elif _cached_merge_is_stale(previous, context):
                        retry_reason = "retry_of_stale_scope_run"
                    elif (previous["state"] == "BLOCKED" and checks
                          and all(check.get("verdict") == "pass" for check in checks.values())
                          and (prior_ctx.get("gate_summary") or {}).get("failures") == [
                              {"gate": "merge_gui", "reason": "merge_gui_evidence_changed"}]):
                        retry_reason = "retry_of_gui_run"
            if retry_reason is None:
                run_id = lookup_id
                break
            if retry_reason in ("retry_of_stale_scope_run", "retry_of_legacy_run"):
                _carry_forward_stale_synth_defects(previous, context)
            context[retry_reason] = lookup_id
            following_legacy_chain = lookup_id != run_id
            run_id = _merge_review_run_id(key, lookup_id)
            lookup_ids = ((_merge_review_run_id(legacy_key, lookup_id), run_id)
                          if following_legacy_chain else (run_id,))

    expected_review_bases = _expected_review_bases(
        target_repo, context, profile, head_sha, review_base_sha,
    )

    def _reuse_existing(existing: dict) -> dict:
        _check_saved_merge_tests(config, existing)
        if merge_candidate:
            merge_comparison.recheck(config, existing, repo_root=target_repo)
        existing_ctx = existing["context"]
        if verifiers.gui._validate_approved_plan_origin(
                existing_ctx, approval_path=existing_ctx.get("acceptance_plan_path"),
                current_sha=existing["current_sha"]):
            raise RunnerError(f"review_run_identity_mismatch:{run_id}")
        if _stored_verification_evidence_malformed(existing_ctx):
            raise RunnerError(f"review_run_identity_mismatch:{run_id}")
        if merge_candidate and _completed_merge_result_is_stale(existing, context):
            raise RunnerError("stale_merge_review")
        identity_row = existing
        if (merge_candidate and existing["state"] == "DONE" and existing["repo_root"] != target_repo
                and _same_git_worktrees(existing["repo_root"], target_repo)):
            # Both snapshots are immutable Git trees; comparison selection was
            # already rechecked above in the requesting worktree.
            identity_row = dict(existing, repo_root=target_repo)
        if review_cache.identity_mismatch(
            identity_row,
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


def start_deliver_run(
    conn,
    config: RunnerConfig,
    *,
    run_id: str,
    pr: int,
    repo_root: str | None = None,
    github_repo: str | None = None,
    origin_url: str | None = None,
    base_ref: str = "main",
    expected_base_sha: str | None = None,
    work_item_id: str | None = None,
    catalog_path: str | None = None,
    readiness_path: str | None = None,
    selector_state_path: str | None = None,
    requested_profile: str | None = None,
    decision_file: str | None = None,
    live_selector: bool = False,
    live_egm: bool = False,
    max_retries: int = 2,
    max_base_resyncs: int = 2,
    auto_merge: str | None = None,
    no_fix: bool = False,
    publish_status: bool = True,
    exec_target: str | None = None,
    vm_host: str | None = None,
    vm_ssh_config: str | None = None,
    owner_session: str | None = None,
    detached: bool = False,
    takeover: int | None = None,
    preview_policy: bool = False,
    authorize: bool = False,
    dry_run: bool = False,
    now_fn=time.time,
) -> dict:
    """Start a first-class SQLite merge-convergence delivery run for a GitHub PR."""
    if pr <= 0:
        raise RunnerError("pr_number_must_be_positive")
    if auto_merge is not None and auto_merge not in ("squash", "merge", "rebase"):
        raise RunnerError(f"invalid_auto_merge_method:{auto_merge}")
    if auto_merge and not publish_status:
        raise RunnerError("auto_merge_requires_published_status")
    if max_retries < 0:
        raise RunnerError("max_retries_must_be_non_negative")
    if max_base_resyncs < 0:
        raise RunnerError("max_base_resyncs_must_be_non_negative")
    try:
        deliver.validate_run_id(run_id)
        owner, repository, eff_origin, local_repo = deliver.resolve_target_repository(
            repo_root, github_repo=github_repo, origin_url=origin_url,
        )
        initial = deliver.inspect_initial_pr(
            config.state_dir,
            pr=pr,
            repository=repository,
            owner=owner,
            origin_url=eff_origin,
            base_ref=base_ref,
        )
    except (deliver.DeliverError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise RunnerError(str(exc)) from exc

    if expected_base_sha is not None and initial["base_sha"] != expected_base_sha:
        raise RunnerError("run this publisher from a clean checkout at the current GitHub main SHA")

    try:
        resolved_exec_target = vm_delivery.resolve_requested_target(exec_target)
        if resolved_exec_target == "vm":
            vm_delivery.select_execution_backend(
                {
                    "deliver_exec_target": resolved_exec_target,
                    "deliver_vm_host": vm_host,
                    "deliver_vm_ssh_config": vm_ssh_config,
                    "deliver_origin_url": eff_origin,
                },
                verification_plan=initial["verification_plan"],
            )
    except (deliver.DeliverError, ValueError) as exc:
        raise RunnerError(str(exc)) from exc

    if preview_policy:
        return {
            "schema_version": 1,
            "tool_version": __version__,
            "mode": "deliver",
            "pr": pr,
            "repository": repository,
            "base_ref": base_ref,
            "base_sha": initial["base_sha"],
            "head_ref": initial["head_ref"],
            "head_sha": initial["head_sha"],
            "policy_sha256": initial["policy_sha256"],
            "verification_plan": initial["verification_plan"],
        }

    eff_no_fix = bool(no_fix or max_retries == 0)
    resolved_cat, resolved_readiness, resolved_sel_state = _resolve_selector_paths(
        config,
        catalog_path=catalog_path,
        readiness_path=readiness_path,
        selector_state_path=selector_state_path,
    )
    if work_item_id is not None:
        work_items.require_registered(conn, work_item_id)

    objects_dir = initial["objects_dir"]
    canonical_target = str(repo_profile.resolve_canonical_repo_root(local_repo)) if local_repo is not None else objects_dir
    pr_resource = f"res:github-pr:{repository}#{pr}"
    synthetic_task: dict = {
        "task_id": f"deliver-pr-{pr}",
        "title": f"Deliver PR #{pr}: {initial['title']}",
        "goal": f"Fix merge-gate findings and deliver PR #{pr} ({initial['title']}) cleanly into {base_ref}",
        "depends_on": [],
        "acceptance": [f"All --stage merge tests and verifiers pass for PR #{pr} against {base_ref}"],
        "verification": [],
        "write_paths": ["."],
        "read_paths": [],
        "resources": [pr_resource],
        "required_tools": ["repository", "shell"],
        "environment": "local",
        "preference": "balanced",
        "role": "worker",
        "routing_intent": "implementation",
    }
    if isinstance(requested_profile, str) and requested_profile.strip():
        synthetic_task["requested_profile"] = requested_profile.strip()
    synthetic_plan = {
        "plan_id": f"deliver-pr-{pr}",
        "project_root": canonical_target,
        "goal": synthetic_task["goal"],
        "tasks": [synthetic_task],
    }

    verification_plan = initial["verification_plan"]
    context = _build_initial_context(
        target_repo=canonical_target,
        plan_path=None,
        review_only=eff_no_fix,
        review_base_ref=base_ref,
        review_base_sha=initial["base_sha"],
        acceptance_plan_path=None,
        acceptance_results_path=None,
        handoff_path=None,
        selector_results_path=None,
        allow_simulation_packet=False,
        catalog_path=resolved_cat,
        readiness_path=resolved_readiness,
        selector_state_path=resolved_sel_state,
        decision_file=decision_file,
        live_selector=live_selector,
        dry_run=dry_run,
        strict_unittest_log=False,
        require_clean_commit=True,
        task_snapshot=synthetic_task,
        selector_input=integrations.build_selector_input(synthetic_plan, synthetic_task),
        blocked_quota_groups=[],
        verification_specs=verification_plan["verification_specs"],
        authorize_live_gui=False,
    )
    context.update({
        "deliver_mode": True,
        "managed_delivery": bool(owner_session or detached or takeover is not None
                                 or (repository == pr_publication.PROJECT and not (
                                     expected_base_sha is not None and eff_no_fix and max_base_resyncs == 0))),
        "deliver_no_fix": eff_no_fix,
        "deliver_pr": pr,
        "deliver_repository": repository,
        "deliver_owner": owner,
        "deliver_origin_url": eff_origin,
        "deliver_base_ref": base_ref,
        "deliver_head_ref": initial["head_ref"],
        "deliver_current_head_sha": initial["head_sha"],
        "deliver_objects_dir": objects_dir,
        "deliver_publish_status": bool(publish_status),
        "deliver_auto_merge": auto_merge,
        "deliver_exec_target": resolved_exec_target,
        "deliver_vm_host": vm_host,
        "deliver_vm_ssh_config": vm_ssh_config,
        "max_base_resyncs": max_base_resyncs,
        "base_resync_count": 0,
        "initial_pr_changed_paths": initial["initial_pr_changed_paths"],
        "verification_policy": initial["policy"],
        "verification_repo_profile": initial["profile"],
        "verification_plan": verification_plan,
        "explicit_verification_specs": [],
        "verification_specs": verification_plan["verification_specs"],
        "verification_roles": [spec["role"] for spec in verification_plan["verification_specs"]],
        "live_egm": live_egm,
    })
    claim = (delivery_owner.bind(config, run_id, context, session=owner_session, detached=detached,
                                 takeover=takeover) if authorize and not dry_run else nullcontext())
    with claim:
        store.create_run(
            conn,
            run_id=run_id,
            work_item_id=work_item_id,
            plan_id=synthetic_plan["plan_id"],
            task_id=synthetic_task["task_id"],
            repo_root=canonical_target,
            base_sha=initial["base_sha"],
            context=context,
            authorized=bool(authorize and not dry_run),
            max_retries=0 if eff_no_fix else max_retries,
            now=int(now_fn()),
        )
        return drive(conn, config, run_id, now_fn=now_fn)


def _roles_already_assigned(ctx):
    specs = ctx.get("verification_specs", [])
    return (ctx.get("review_only")
            and ("verification_policy" in ctx or (specs and not ctx["selector_input"].get("requested_profile")))
            and all(s.get("profile") or s.get("selection") or s.get("strategy") == "gui-external"
                    for s in specs))


def _handle_init(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    blocked = _block_malformed_checkpoint(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    blocked = _block_invalid_merge_comparison(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    rdir = _run_dir(config, run_id)
    attempt = store.next_attempt_number(conn, run_id, "init")
    checks = ctx.get("merge_gui", {})
    failures = [{"gate": "merge_gui", "role": role, **check} for role, check in checks.items()
                if check.get("verdict") != "pass"]
    if failures:
        ctx["gate_summary"] = {"passed": False, "checks": {"merge_gui": checks}, "failures": failures}
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="merge_gui_required",
                                 context=ctx, now=now)

    if ctx.get("deliver_mode"):
        base_sha = run["base_sha"]
    else:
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
    if merge_candidate and (
        not isinstance(merge_candidate, dict)
        or merge_candidate.get("merge_findings_version") != MERGE_FINDINGS_VERSION
    ):
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="stale_merge_review",
            context=ctx, now=now,
        )
    merge_base_sha = (merge_candidate or {}).get("base_sha")
    if merge_candidate and (
        not isinstance(merge_candidate.get("candidate_sha"), str)
        or not _check_merge_checkout(
            run["repo_root"], merge_candidate["candidate_sha"],
            verify_gitlink_head=(
                _candidate_changed_gitlinks(
                    run["repo_root"], merge_base_sha, merge_candidate["candidate_sha"],
                ) if isinstance(merge_base_sha, str) else True
            ),
        )
    ):
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="merge_candidate_changed",
            context=ctx, now=now,
        )

    try:
        _protect_selector_inputs(rdir, ctx, config)
    except (ValueError, OSError, RuntimeError):
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="selector_input_output_conflict",
                                 context=ctx, now=now)
    effective_catalog_path = ctx["catalog_path"]
    planning_path = None
    resolved_sha = None
    if ctx.get("review_only"):
        # Even fixed roles can skip selector resolution. Keep the INIT input
        # so a transient catalog swap cannot be hidden by restoring it later.
        ctx["review_resolution_catalog_sha256"] = review_cache.file_sha256(effective_catalog_path)
    if ctx.get("readiness_path") and not _roles_already_assigned(ctx):
        resolved_out_path = rdir / "resolved-catalog.json"
        if not Path(effective_catalog_path).is_file():
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="resolve_catalog_failed",
                                     context=ctx, now=now)
        if not ctx.get("review_only"):
            # Planner feasibility must not consume a transient quota denial.
            # Selection and dispatch still use current readiness.
            planning_path = str(rdir / "planning-catalog.json")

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
            output_path=str(resolved_out_path), planning_output=planning_path,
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
        # Use the Selector subprocess snapshot instead of reopening raw input.
        if planning_path and not (res_cat.get("infer_intent") or ctx["selector_input"].get("requested_profile")
                                  or ctx["selector_input"].get("routing_intent")):
            planning_path = None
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

    if ctx.get("review_only") or (ctx.get("deliver_mode") and not ctx.get("plan_path")):
        review_base_sha = ctx.get("review_base_sha") or run["base_sha"]
        return store.commit_step(
            conn,
            run_id,
            next_state="PLAN_VALIDATED",
            reason="deliver_init_validated" if ctx.get("deliver_mode") else "review_init_validated",
            context=ctx,
            base_sha=review_base_sha,
            current_sha=ctx.get("deliver_current_head_sha") or base_sha,
            resolved_catalog_sha=resolved_sha,
            attempt_record=store.AttemptRecord(
                step_name="init", attempt=attempt, executor="omb-common",
                status="ok", exit_code=0, started_at=now, finished_at=now,
                result_json={
                    "review_only": bool(ctx.get("review_only")),
                    "deliver_mode": bool(ctx.get("deliver_mode")),
                    "review_base_sha": review_base_sha,
                    "head": ctx.get("deliver_current_head_sha") or base_sha,
                },
                evidence_sha256=resolved_sha,
            ),
            now=now,
        )

    rc_val, val_out, err_val = integrations.validate_plan(
        config,
        ctx["plan_path"],
        catalog_path=planning_path or effective_catalog_path,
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


def _select_review_only_candidates(ctx: dict, sel_input: dict, *, cooldowns=None, deadlines=None) -> tuple[list[dict], str | None]:
    """Select and deterministically sort eligible local verifier profiles for review_only runs."""
    catalog_path = ctx.get("resolved_catalog_path") or ctx.get("catalog_path")
    if not catalog_path or not Path(catalog_path).is_file():
        return [], "review_catalog_not_found"
    try:
        catalog = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"review_catalog_load_failed:{exc}"
    catalog = _normalized_review_catalog(catalog, fixed_specs=ctx.get("verification_specs", []))
    if not catalog:
        return [], "review_catalog_invalid"

    blocked_groups = set(ctx.get("blocked_quota_groups") or []) | set(sel_input.get("blocked_quota_groups") or [])
    disabled_profiles = set(ctx.get("disabled_profiles") or [])
    # In Deliver mode only coding-capable workers may be selected for repairs.
    if ctx.get("deliver_mode") and not ctx.get("review_only"):
        catalog = {**catalog, "profiles": [p for p in catalog["profiles"] if p["capability_tier"] >= 2]}
    try:
        candidates = selection_policy.review_candidates(catalog, sel_input, blocked_groups, disabled_profiles)
        if not candidates and cooldowns and deadlines is not None:
            for p in catalog["profiles"]:
                if p["id"] in cooldowns and selection_policy.eligible_profile(
                        {**p, "availability": "available"}, environment="local",
                        tools=sel_input.get("required_tools", ()), blocked=blocked_groups, disabled=disabled_profiles):
                    deadlines.append(cooldowns[p["id"]])
        return candidates, None
    except (TypeError, ValueError, AttributeError):
        return [], "review_catalog_invalid"


def _handle_plan_validated(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    blocked = _block_malformed_checkpoint(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    if ctx.get("deliver_mode") and ctx.get("live_selector") and not run["authorized"]:
        ctx["pending_approval_step"] = "PLAN_VALIDATED"
        return store.commit_step(conn, run_id, next_state="PAUSED_APPROVAL", reason="execution_not_authorized",
                                 pause_reason="needs_approval", context=ctx, now=now)
    if ctx.pop("selector_diagnostic", None) is not None:
        ctx.pop("question", None)
    if ctx.get("review_only") and ctx.get("review_verified_catalog_sha256") is None:
        ctx["review_verified_catalog_sha256"] = review_cache.file_sha256(ctx.get("catalog_path"))
    rdir = _run_dir(config, run_id)
    attempt = store.next_attempt_number(conn, run_id, "model_select")

    sel_input_path = rdir / "selector-input.json"
    sel_input = dict(ctx["selector_input"])
    try:
        _protect_selector_inputs(rdir, ctx, config)
        write_json_atomic(sel_input_path, sel_input)
    except (ValueError, OSError):
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="selector_input_write_failed",
                                 context=ctx, now=now)

    if _roles_already_assigned(ctx):
        return store.commit_step(
            conn, run_id, next_state="MODEL_SELECTED",
            reason="review_policy_profiles_fixed", context=ctx, now=now,
        )

    if (ctx.get("review_only") or (ctx.get("deliver_mode") and not ctx.get("live_selector") and not ctx.get("decision_file"))) and not sel_input.get("requested_profile"):
        # Read availability and recovery times from the same Selector snapshot.
        # This also refreshes the INIT snapshot on every quota resume.
        deadlines = []
        cooldowns = {}
        digest = run.get("resolved_catalog_sha")
        if ctx.get("readiness_path"):
            output = rdir / "resolved-catalog.json"
            rc, snapshot, _ = integrations.resolve_catalog(
                config, catalog_path=ctx["catalog_path"], readiness_path=ctx["readiness_path"],
                output_path=str(output), include_cooldowns=True, now=now,
            )
            if rc or not snapshot or "cooldowns" not in snapshot:
                return store.commit_step(conn, run_id, next_state="BLOCKED", reason="resolve_catalog_failed",
                                         context=ctx, now=now)
            ctx["resolved_catalog_path"] = str(output)
            digest = integrations.sha256_file(output)
            cooldowns = snapshot["cooldowns"]
        candidates, err_reason = _select_review_only_candidates(ctx, sel_input, cooldowns=cooldowns, deadlines=deadlines)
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
        if not candidates and deadlines:
            ctx["paused_from_state"] = "PLAN_VALIDATED"
            return store.commit_step(
                conn, run_id, next_state="PAUSED_QUOTA", reason="selector_candidates_cooling",
                context=ctx, selector_task_id=sel_input["task_id"], pause_reason="quota_exhausted",
                resume_after=min(deadlines), now=now, resolved_catalog_sha=digest,
                attempt_record=store.AttemptRecord(
                    step_name="model_select", attempt=attempt, executor="model-selector", status="quota_429",
                    exit_code=0, started_at=now, finished_at=now,
                    result_json={"status": "unavailable", "quota_resets": sorted(set(deadlines))},
                ),
            )
        if not candidates:
            return store.commit_step(
                conn,
                run_id,
                next_state="BLOCKED",
                reason="no_available_eligible_profile",
                resolved_catalog_sha=digest,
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
        _retain_matching_sessions(ctx, ctx.get("candidates") or [], candidates)
        ctx["selection_simulated"] = False
        ctx["candidates"] = candidates
        ctx["active_candidate_idx"] = 0
        if ctx.get("deliver_mode") and not ctx.get("review_only"):
            ctx["assessment"] = {"spec_status": "not_evaluated", "routing_intent": "implementation", "minimum_tier": 2, "deliver_mode": True}
            sel_reason = "deliver_worker_candidates_selected"
        else:
            ctx["assessment"] = {"spec_status": "not_evaluated", "review_only": True}
            sel_reason = "review_only_model_selected"
        return store.commit_step(
            conn,
            run_id,
            next_state="MODEL_SELECTED",
            reason=sel_reason,
            resolved_catalog_sha=digest,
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
        ctx["selection_simulated"] = _simulation(sel_out) or bool(ctx.get("decision_file"))
        if ctx["selection_simulated"] and not ctx.get("dry_run"):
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
        candidates = [sel_out["selection"], *sel_out.get("fallbacks", []), *sel_out.get("deferred_fallbacks", [])]
        # Older math assignments may only carry the recovery order.
        if (sel_out.get("candidate_order") or
                (sel_input.get("routing_intent") or sel_out.get("assessment", {}).get("routing_intent")) == "math"):
            if sel_input.get("requested_profile"):
                ctx["assigned_fallback_ids"] = [c["id"] for c in candidates[1:]]
            order = {pid: i for i, pid in enumerate(sel_out.get("candidate_order", []))}
            candidates.sort(key=lambda c: order.get(c["id"], len(order)))
        ctx["assessment"] = sel_out.get("assessment", {})
        # Preserve the selector's dispatch order and cooling peers: the
        # execution recheck must be able to promote a recovered regular
        # candidate over a paid fallback instead of re-deriving order.
        deferred = [c for c in (sel_out.get("deferred_fallbacks") if isinstance(sel_out.get("deferred_fallbacks"), list) else [])
                    if isinstance(c, dict)]
        order = sel_out.get("candidate_order") if isinstance(sel_out.get("candidate_order"), list) else []
        order = list(dict.fromkeys(pid for pid in order if isinstance(pid, str)))
        if not order:
            order = [c["id"] for c in [*candidates, *deferred]]
        else:
            for c in [*candidates, *deferred]:
                if c.get("id") not in order:
                    order.append(c["id"])
        by_id = {c["id"]: c for c in candidates}
        ranked = [by_id[pid] for pid in order if pid in by_id]
        candidates = ranked + [c for c in candidates if c["id"] not in {r["id"] for r in ranked}]
        ctx["candidate_order"] = order
        ctx["deferred_fallbacks"] = deferred
        deferred_resets = sel_out.get("deferred_fallback_resets")
        ctx["deferred_fallback_resets"] = (
            {str(k): v for k, v in deferred_resets.items() if type(v) is int}
            if isinstance(deferred_resets, dict) else {}
        )
        resets = sel_out.get("quota_resets") if isinstance(sel_out.get("quota_resets"), list) else []
        ctx["quota_resets"] = [r for r in resets if type(r) is int]
        ctx.setdefault("runtime_cooldowns", {})
        _retain_matching_sessions(ctx, ctx.get("candidates") or [], candidates)
        ctx["candidates"] = candidates
        ctx["active_candidate_idx"] = candidates.index(sel_out["selection"])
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

    if sel_status == "unavailable":
        deadlines = [t for t in sel_out.get("quota_resets", []) if type(t) is int and t > now]
        if deadlines:
            ctx["paused_from_state"] = "PLAN_VALIDATED"
            return store.commit_step(
                conn, run_id, next_state="PAUSED_QUOTA", reason="selector_candidates_cooling",
                context=ctx, selector_task_id=sel_input["task_id"], pause_reason="quota_exhausted",
                resume_after=min(deadlines), now=now,
                attempt_record=store.AttemptRecord(
                    step_name="model_select", attempt=attempt, executor="model-selector", status="quota_429",
                    exit_code=rc, started_at=now, finished_at=now, result_json=sel_out,
                ),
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

    reason_codes = sel_out.get("reason_codes") if isinstance(sel_out.get("reason_codes"), list) else []
    if sel_status == "unavailable" and "stored_assignment_cooling" in reason_codes:
        resets = sel_out.get("quota_resets") if isinstance(sel_out.get("quota_resets"), list) else []
        valid_resets = [r for r in resets if type(r) is int and r > now]
        if valid_resets:
            ctx["paused_from_state"] = "PLAN_VALIDATED"
            ctx["quota_resets"] = sorted(set(valid_resets))
            return store.commit_step(
                conn,
                run_id,
                next_state="PAUSED_QUOTA",
                reason="selector_stored_assignment_cooling",
                context=ctx,
                selector_task_id=sel_input["task_id"],
                pause_reason="quota_exhausted",
                resume_after=min(valid_resets),
                attempt_record=store.AttemptRecord(
                    step_name="model_select", attempt=attempt, executor="model-selector",
                    status="quota_429", exit_code=rc, started_at=now, finished_at=now,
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


def _malformed_checkpoint_reason(ctx) -> str | None:
    """Single malformed-checkpoint policy shared by every entry path.

    A missing/non-dict ``task_snapshot`` is always malformed; for merge
    checkpoints acceptance is additionally validated via
    ``checkpoint_acceptance_errors``.  Explicitly malformed optional
    ``verification`` and task lease inputs (``write_paths``/``resources``:
    non-list values or invalid entries) are rejected for every dict snapshot,
    while omission and an empty list remain valid.  Non-merge dict snapshots
    keep their existing acceptance contract.
    """
    if not isinstance(ctx, dict):
        return "malformed_task_snapshot"
    task = ctx.get("task_snapshot")
    if not isinstance(task, dict):
        return MALFORMED_ACCEPTANCE_PREFIX if ctx.get("merge_candidate") else "malformed_task_snapshot"
    if ctx.get("merge_candidate"):
        errors = checkpoint_acceptance_errors(ctx)
        if errors:
            if any(
                error != MALFORMED_VERIFICATION_PREFIX
                and not error.startswith(f"{MALFORMED_VERIFICATION_PREFIX}:")
                for error in errors
            ):
                return MALFORMED_ACCEPTANCE_PREFIX
            return MALFORMED_VERIFICATION_PREFIX
    if verification_errors(task):
        return MALFORMED_VERIFICATION_PREFIX
    if lease_errors(task):
        return MALFORMED_LEASE_PREFIX
    if ctx.get("merge_candidate") and _malformed_review_audit(ctx):
        return "malformed_review_audit"
    return None


def _task_lease_keys(run: dict, task: dict) -> list[str]:
    """Single lease-key contract for task snapshots across every state path."""
    write_paths, resources = lease_lists(task)
    if (run.get("context") or {}).get("deliver_mode"):
        return list(resources)
    return store.build_resource_keys(run["repo_root"], write_paths, resources)


_RUN_POSITION_KEYS = (
    "repo_root", "plan_id", "task_id", "base_sha", "current_sha", "state",
    "retry_count", "authorized", "pause_reason", "resume_after", "context",
)


def _commit_block_once(conn, run: dict, *, reason: str, ctx: dict, now: int):
    """Commit a terminal block without overwriting a concurrent transition."""
    current = store.load_run(conn, run["run_id"])
    if any(current.get(key) != run.get(key) for key in _RUN_POSITION_KEYS):
        return current
    return store.commit_step(
        conn, run["run_id"], next_state="BLOCKED", reason=reason, context=ctx,
        expected_run=current, pause_reason=None, resume_after=None, now=now,
    )


def _block_malformed_checkpoint(conn, config: RunnerConfig, run: dict, ctx: dict, now: int, *, expected_run=None):
    """Structured BLOCKED rejection for a malformed checkpoint, or None.

    Every active/paused state may transition directly to ``BLOCKED`` (see
    ``store.ALLOWED_TRANSITIONS``; only the paused states gained that edge,
    for this block), so the rejection is a single atomic transition that
    never fabricates an intermediate VERIFYING visit.  Pause/approval
    fields are cleared in the same commit so no stale resume state survives.
    """
    run_id = run["run_id"]
    reason = _malformed_checkpoint_reason(ctx)
    if reason is None:
        return None
    if reason == MALFORMED_LEASE_PREFIX:
        ctx["lease_input_errors"] = lease_errors(ctx.get("task_snapshot"))
    specs = ctx.get("verification_specs")
    if not _malformed_review_audit(ctx):
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(specs) if isinstance(specs, list) else [], reason=reason,
        )
    ctx["pending_approval_step"] = None
    ctx["pending_spec_approval"] = None
    ctx["question"] = None
    ctx["paused_from_state"] = None
    return store.commit_step(
        conn, run_id, next_state="BLOCKED", reason=reason, context=ctx,
        expected_run=expected_run, raise_on_mismatch=expected_run is not None,
        pause_reason=None, resume_after=None, now=now,
    )


def _record_merge_comparison_block(
    conn, config: RunnerConfig, run: dict, ctx: dict, now: int, reason: str,
):
    current = store.load_run(conn, run["run_id"])
    if current != run:
        return current
    ctx = copy.deepcopy(ctx)
    specs = ctx.get("verification_specs")
    before_roles = (
        set(ctx["verification_results"].keys())
        if isinstance(ctx.get("verification_results"), dict)
        else set()
    )
    preserve_exhausted_deep_reviews(
        config, run, ctx, list(specs) if isinstance(specs, list) else [], reason=reason,
    )
    newly_preserved: list[str] = []
    if isinstance(ctx.get("verification_results"), dict):
        for role in sorted(ctx["verification_results"]):
            if role not in before_roles and isinstance(ctx["verification_results"][role], dict):
                ctx["verification_results"][role] = {
                    **ctx["verification_results"][role],
                    "incomplete_reason": reason,
                }
                newly_preserved.append(role)
    merge = ctx.get("merge_candidate") if isinstance(ctx.get("merge_candidate"), dict) else {}
    stored = ctx.get("merge_comparison")
    gate = ctx.get("gate_summary")
    gate_comparison_corrupt = (
        isinstance(gate, dict)
        and isinstance(gate.get("checks"), dict)
        and "merge_comparison" in gate["checks"]
        and gate["checks"]["merge_comparison"] != stored
    )
    stored_corrupt = (
        "comparison_sha256" in merge
        and (
            not isinstance(stored, dict)
            or integrations.canonical_digest(stored) != merge.get("comparison_sha256")
            or gate_comparison_corrupt
        )
    )
    ctx["merge_comparison_block"] = {
        "reason": reason,
        "from_state": run.get("state"),
        "paused_from_state": ctx.get("paused_from_state"),
        "base_sha": merge.get("base_sha"),
        "candidate_sha": merge.get("candidate_sha"),
        "stored_corrupt": stored_corrupt,
        "preserved_incomplete_roles": newly_preserved,
    }
    ctx["pending_approval_step"] = None
    ctx["pending_spec_approval"] = None
    ctx["question"] = None
    ctx["paused_from_state"] = None
    return _commit_block_once(conn, run, reason=reason, ctx=ctx, now=now)


def _block_invalid_merge_comparison(conn, config: RunnerConfig, run: dict, ctx: dict, now: int):
    try:
        merge_comparison.recheck(config, run)
    except RunnerError as exc:
        return _record_merge_comparison_block(conn, config, run, ctx, now, str(exc))
    return None


def _handle_model_selected(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    blocked = _block_malformed_checkpoint(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    task = ctx["task_snapshot"]

    if ctx.get("review_only") and not ctx.get("deliver_mode"):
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

    target_step = "DELIVER_SYNC" if ctx.get("deliver_mode") else "EXECUTING"
    keys = _task_lease_keys(run, task)
    ok, conflicts = store.acquire_leases(
        conn,
        run_id=run_id,
        owner_step=target_step,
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
        next_state=target_step,
        reason="deliver_authorized_entering_sync" if ctx.get("deliver_mode") else "authorized_and_leases_acquired",
        context=ctx,
        now=now,
    )


def _load_catalog_dict(ctx: dict) -> dict:
    cat_path = ctx.get("resolved_catalog_path") or ctx.get("catalog_path")
    try:
        catalog = json.loads(Path(cat_path).read_text(encoding="utf-8")) if cat_path and Path(cat_path).is_file() else {}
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
    label, _ = finding_label(text)
    return label.lower()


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


def _resequence_candidate_order(ctx: dict) -> None:
    """Reflect a deliberate runtime reorder in the stored candidate_order.

    Non-active (deferred/cooling) ids keep their saved positions so a later
    recovery still wins over later-ranked active peers, while active ids take
    the new runtime order.
    """
    active_ids = [c.get("id") for c in (ctx.get("candidates") or [])
                  if isinstance(c, dict) and isinstance(c.get("id"), str)]
    order = [pid for pid in (ctx.get("candidate_order") or []) if isinstance(pid, str)]
    if not order:
        ctx["candidate_order"] = active_ids
        return
    active_rank = {pid: index for index, pid in enumerate(active_ids)}
    positions = [index for index, pid in enumerate(order) if pid in active_rank]
    for pid in active_ids:
        if pid not in order:
            order.append(pid)
            positions.append(len(order) - 1)
    for pos, pid in zip(positions, active_ids):
        order[pos] = pid
    ctx["candidate_order"] = order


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
    _resequence_candidate_order(ctx)
    ctx["fix_minimum_tier_override"] = LIGHT_FIX_TARGET_TIER
    return {"from_profile": last_id, "to_profile": target_cand["id"]}


def _fallback_only_ids(ctx):
    return {p["id"] for p in _load_catalog_dict(ctx).get("profiles", [])
            if isinstance(p, dict) and p.get("fallback_only") and p.get("id")}


def _timeout_order(ctx, remaining, executor):
    fallback = _fallback_only_ids(ctx)
    return sorted(remaining, key=lambda c: (c["id"] in fallback, c.get("executor") == executor))


def _escalate_exec_candidates(ctx: dict) -> dict | None:
    """Move selector candidates stronger than the last exec profile to the front (weakest-stronger first).

    A pin can have authorized quota fallbacks. A review finding alone never activates one.
    """
    if (ctx.get("selector_input") or {}).get("requested_profile"):
        return None
    last_id = ctx.get("last_exec_profile_id")
    candidates = list(ctx.get("candidates") or [])
    strength = _profile_strength_map(ctx)
    if not last_id or last_id not in strength:
        return None
    base = strength[last_id]
    fallback_only = _fallback_only_ids(ctx)
    stronger = sorted(
        (c for c in candidates if c.get("id") in strength
         and c["id"] not in fallback_only and strength[c["id"]] > base),
        key=lambda c: strength[c["id"]],
    )
    if not stronger:
        return None
    stronger_ids = {c["id"] for c in stronger}
    ctx["candidates"] = stronger + [c for c in candidates if c.get("id") not in stronger_ids]
    _resequence_candidate_order(ctx)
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


def _pick_next_candidate(ctx: dict, eligible_ids: set | None = None) -> tuple[int | None, dict | None]:
    disabled = [*ctx.get("disabled_profiles", []), *ctx.get("exhausted_workers", [])]
    return selection_policy.next_candidate({**ctx, "disabled_profiles": disabled}, eligible_ids)


def _restore_legacy_cooldowns(ctx):
    if "runtime_cooldowns" in ctx:
        return
    permanent = set(ctx.get("task_snapshot", {}).get("blocked_quota_groups", []))
    groups = [g for g in ctx.get("blocked_quota_groups", []) if g not in permanent]
    resets = [t for t in ctx.get("quota_resets", []) if type(t) is int and t >= 0]
    from .readiness_recovery import legacy_cooldowns
    ctx["runtime_cooldowns"] = legacy_cooldowns(groups, resets, ctx.get("readiness_path"))


def _expire_runtime_groups(ctx, now):
    _restore_legacy_cooldowns(ctx)
    expired = {g for g, until in ctx.get("runtime_cooldowns", {}).items() if until <= now}
    if expired:
        permanent = set(ctx.get("task_snapshot", {}).get("blocked_quota_groups", []))
        ctx["blocked_quota_groups"] = sorted(set(ctx.get("blocked_quota_groups", [])) - (expired - permanent))
        ctx["runtime_cooldowns"] = {g: t for g, t in ctx["runtime_cooldowns"].items() if t > now}
        ctx["active_candidate_idx"] = 0


def _worker_resets(ctx, checked, now):
    timers = ctx.get("runtime_cooldowns", {})
    disabled = ctx.get("disabled_profiles", []) + ctx.get("exhausted_workers", [])
    deadlines = {timers[c["quota_group"]] for c in checked["candidates"]
                 if c["environment"] == "local" and c["id"] not in disabled and c["quota_group"] in timers}
    # A recheck may omit every cooling candidate. Keep only timers
    # belonging to this assignment, never a disabled or forbidden worker.
    blocked = set((ctx.get("task_snapshot") or {}).get("blocked_quota_groups", []))
    if not checked["candidates"]:
        deadlines.update(
            timers[c["quota_group"]] for c in ctx.get("candidates", [])
            if c.get("environment") == "local" and c.get("id") not in disabled
            and c.get("quota_group") in timers and c["quota_group"] not in blocked
        )
    if "cooldowns" in checked:
        deadlines.update(max(row["until"], timers.get(row["quota_group"], 0))
                         for row in checked["cooldowns"] if row["id"] not in disabled)
    else:
        deadlines.update(checked.get("quota_resets", []))
    return sorted(t for t in deadlines if t > now)


def _handle_executing(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    blocked = _block_malformed_checkpoint(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    task = ctx["task_snapshot"]
    rdir = _run_dir(config, run_id)
    if ctx.get("deliver_mode") and (not run["authorized"] or ctx.get("deliver_no_fix")
            or run["repo_root"] != ctx.get("deliver_branch_worktree")):
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="unexpected_deliver_worker",
                                 context=ctx, now=now)

    saved = None
    if "coding_checkpoint" in ctx:
        saved = ctx["coding_checkpoint"]
        if not saved or saved != _coding_checkpoint(run["repo_root"]):
            return store.commit_step(conn, run_id, next_state="BLOCKED",
                                     reason="coding_checkout_changed_during_quota_pause", context=ctx, now=now)
    _expire_runtime_groups(ctx, now)
    packet_path = rdir / "dispatch-candidates.json"
    dispatch_task = {**ctx["selector_input"], "verification": verification_commands(task)}
    dispatch_assessment = dict(ctx.get("assessment", {}))
    fix_tier_override = ctx.get("fix_minimum_tier_override")
    if isinstance(fix_tier_override, int) and fix_tier_override >= 1:
        orig_tier = dispatch_assessment.get("minimum_tier")
        dispatch_assessment["minimum_tier"] = (
            min(int(orig_tier), fix_tier_override)
            if isinstance(orig_tier, int)
            else fix_tier_override
        )
    def recheck(at):
        deferred = [c for c in (ctx.get("deferred_fallbacks") or []) if isinstance(c, dict)]
        by_id = {}
        for route in [*ctx["candidates"], *deferred]:
            by_id.setdefault(route["id"], route)
        order = dict.fromkeys([*(ctx.get("candidate_order") or []), *by_id])
        ctx["candidates"] = [by_id[pid] for pid in order if pid in by_id]
        ctx["candidate_order"] = [c["id"] for c in ctx["candidates"]]
        local = [c for c in ctx["candidates"] if c["environment"] == "local"
                 and c["id"] not in ctx.get("disabled_profiles", []) + ctx.get("exhausted_workers", [])]
        try:
            _protect_selector_inputs(rdir, ctx, config)
            write_json_atomic(packet_path, {
                "preferred_worker": ctx.get("question_worker") or ctx.get("retry_worker"),
                "task": dispatch_task, "candidates": local, "assessment": dispatch_assessment,
                "assigned_workers": [c for c in ctx["candidates"] if c["environment"] == "local"],
                "assigned_worker_ids": [c["id"] for c in ctx["candidates"] if c["environment"] == "local"],
                "disabled_profiles": ctx.get("disabled_profiles", []),
                "include_quota_resets": True,
                "assigned_fallback_ids": ctx.get("assigned_fallback_ids", (
                    [] if dispatch_task.get("requested_profile") else [c["id"] for c in local]
                )),
                "runtime_cooldowns": ctx.get("runtime_cooldowns", {}),
            })
        except (ValueError, OSError):
            return None, None
        rc, current, _ = integrations.check_candidates(
            config, packet_path, ctx["catalog_path"], ctx.get("readiness_path"), at)
        if rc or not isinstance(current, dict) or not isinstance(current.get("candidates"), list):
            return None, None
        quota_state.adopt_reported_cooldowns(ctx, current.get("cooldowns"), now=at)
        quota_state.merge_quota_resets(ctx, current.get("quota_resets"), now=at)
        # Never accept a new route under a previously approved identity.
        if any(not isinstance(c, dict) or not isinstance(c.get("id"), str)
               or c["id"] not in by_id
               or any(c.get(key) != by_id[c["id"]].get(key)
                      for key in ("executor", "model", "quota_group", "environment", "effort"))
               for c in current["candidates"]):
            return None, None
        # These worker adapters launch local processes. Cloud jobs need a cloud executor.
        eligible_ids = {p["id"] for p in current["candidates"] if p["environment"] == "local"}
        # A higher priority profile can recover between attempts.
        positions = {c["id"]: i for i, c in enumerate(ctx["candidates"])}
        idx = next((positions[c["id"]] for c in current["candidates"]
                    if c["id"] in positions and c["id"] in eligible_ids
                    and c["id"] not in ctx.get("exhausted_workers", [])
                    and c["id"] not in ctx.get("disabled_profiles", [])
                    and c["quota_group"] not in ctx.get("blocked_quota_groups", [])), None)
        return idx, current

    idx, current = recheck(now)
    if current is None:
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="candidate_recheck_failed",
                                 context=ctx, now=now)
    cand = ctx["candidates"][idx] if idx is not None else None
    if idx is not None:
        ctx["active_candidate_idx"] = idx
    if cand is None:
        resets = _worker_resets(ctx, current, now)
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

    ctx.pop("retry_worker", None)
    ctx.pop("question_worker", None)
    attempt = store.next_attempt_number(conn, run_id, "exec")
    try:
        exec_profile = repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
    except (ValueError, OSError):
        exec_profile = None
    spot_requires_commit = False
    if ctx.get("spot_checks"):
        try:
            spot_requires_commit = spot.requires_clean_candidate(run["repo_root"], ctx, [
                *verification_commands(task), *(ctx.get("verification_plan") or {}).get("test_commands", []),
                *_potential_policy_commands(run, ctx, task),
            ])
        except spot.Unavailable as exc:
            return _spot_interrupted(conn, run, ctx, exc, now_fn)
    effective_require_clean_commit = bool(ctx.get("require_clean_commit")) or bool(
        (exec_profile or {}).get("require_clean_commit")
    ) or spot_requires_commit
    resume_sid = _reusable_resume_session(ctx, cand)
    contract_paths = list(task.get("write_paths") or [])
    contract_base = None
    if ctx.get("deliver_mode"):
        contract_base = run["base_sha"]
        contract_paths = (ctx.get("verification_plan") or {}).get("changed_paths") or deliver.changed_paths(
            Path(run["repo_root"]), contract_base, ctx["deliver_current_head_sha"])
        exec_profile = ctx["verification_repo_profile"]
    review_context, review_specs = repo_profile.load_review_contract(
        Path(run["repo_root"]), exec_profile, contract_paths, base=contract_base)
    prompt = _build_worker_prompt(
        task,
        fix_feedback=ctx.get("fix_feedback"),
        human_note=ctx.get("human_note"),
        require_clean_commit=effective_require_clean_commit,
        review_gate=_review_gate_summary(ctx),
        review_context=review_context,
        review_spec_context=review_specs,
        fresh_session_retry=resume_sid is None,
    )
    if idx != run["context"].get("active_candidate_idx"):
        store.record_worker_selection(conn, run_id, idx)
    started_at = now

    def renew_leases(duration):
        if saved and saved != _coding_checkpoint(run["repo_root"]):
            return False
        keys = _task_lease_keys(run, task)
        return store.renew_run_leases(
            conn, run_id, keys, now=int(now_fn()), pid=os.getpid(),
            ttl_sec=max(config.default_lease_ttl_sec, duration),
        )

    def worker_started():
        # Only a launched worker may change the baseline for the next pause.
        ctx.pop("coding_checkpoint", None)


    exec_env_overrides: tuple[tuple[str, str | None], ...] = (
        tuple(deliver.masked_subprocess_env_overrides(config.state_dir).items())
        if ctx.get("deliver_mode")
        else ()
    )
    use_remote_repair = False
    remote_endpoint: dict = {}
    if ctx.get("deliver_mode"):
        try:
            backend, remote_endpoint = vm_delivery.select_execution_backend(
                ctx, verification_plan=ctx.get("verification_plan")
            )
            use_remote_repair = backend == "vm"
        except (deliver.DeliverError, ValueError) as exc:
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="remote_repair_unavailable",
                                     context={**ctx, "deliver_error": str(exc)[:400]}, now=int(now_fn()))
    if use_remote_repair:
        if saved:
            worker_started()
        try:
            res = vm_delivery.execute_remote_repair(
                config, run, ctx, remote_endpoint,
                cand=cand, prompt=prompt, resume_session_id=None,
                attempt=attempt, log_dir=rdir / "logs",
            )
        except (deliver.DeliverError, ValueError, OSError, subprocess.SubprocessError) as exc:
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="remote_repair_failed",
                                     context={**ctx, "deliver_error": str(exc)[:400]}, now=int(now_fn()))
    else:
        with _ensure_local_run_slot(config):
            res = run_cli(
                CliRequest(
                    run_id=run_id,
                    workload=capacity.workload(run, coding=True),
                    on_spawn=worker_started if saved else None,
                    step_name="exec",
                    renew_leases=renew_leases if _needs_lease_renewal(ctx) else None,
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
                    env_overrides=exec_env_overrides,
                ),
                config,
            )
    finished_at = int(now_fn())

    if res.session_id and not use_remote_repair:
        sessions = dict(ctx.get("resume_sessions", {}))
        sessions[cand["id"]] = res.session_id
        ctx["resume_sessions"] = sessions
        bound_routes = dict(ctx.get("resume_session_routes") or {})
        bound_routes[cand["id"]] = _candidate_route(cand)
        ctx["resume_session_routes"] = bound_routes

    attempt_rec = store.AttemptRecord(
        step_name="exec",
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
        started_at=started_at,
        finished_at=finished_at,
    )

    if res.status == "ok":
        if ctx.get("spot_checks"):
            ctx["spot_requires_clean_commit"] = spot_requires_commit
        ctx["last_worker_result"] = res.structured_output
        ctx["last_exec_profile_id"] = cand["id"]
        ctx["last_exec_model"] = cand["model"]
        ctx["last_exec_family"] = current.get("candidate_families", {}).get(cand["id"])
        ctx["fix_feedback"] = None
        ctx["human_note"] = None
        if ctx.get("delivery_generation"):
            try:
                proposal = deliver.finalize_and_push_fix(conn, config, run, ctx)
            except (deliver.DeliverError, ValueError, OSError, subprocess.SubprocessError) as exc:
                proposal = {"status": "blocked", "error": str(exc)[:400]}
            if proposal["status"] != "prepush":
                ctx["prepush_error"] = proposal
                return store.commit_step(conn, run_id, next_state="BLOCKED", reason="delivery_commit_incomplete",
                                         context=ctx, attempt_record=attempt_rec, now=int(now_fn()))
            ctx.pop("prepush_receipt", None)
            ctx.pop("prepush_error", None)
            ctx["deliver_pending_push_sha"] = proposal["new_head_sha"]
            return store.commit_step(conn, run_id, next_state="DELIVER_PREPUSH", reason="deliver_fix_ready",
                                     current_sha=proposal["new_head_sha"], context=ctx,
                                     attempt_record=attempt_rec, now=int(now_fn()))
        if ctx.get("deliver_mode"):
            return store.commit_step(conn, run_id, next_state="DELIVER_PUSH", reason="deliver_worker_completed",
                                     context=ctx, attempt_record=attempt_rec, now=finished_at)
        rc_st, st_out, _ = integrations.repo_status(config, run["repo_root"])
        cur_sha = st_out["result"]["head"] if (rc_st == 0 and st_out and st_out.get("status") == "ok") else run["current_sha"]
        ctx.pop("verification_preflight", None)
        ctx.pop("verification_preflight_invalidated", None)
        ctx.pop("spot_gate_checks", None)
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

    def fallback(prefix, exhausted):
        # Another group's cooldown can expire while this CLI runs. Recheck
        # from the start with the failed profile excluded, retaining later timers.
        ctx["active_candidate_idx"] = 0
        _expire_runtime_groups(ctx, finished_at)
        next_idx, refreshed = recheck(finished_at)
        if refreshed is None:
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="candidate_recheck_failed",
                                     context=ctx, attempt_record=attempt_rec, now=finished_at)
        resets = _worker_resets(ctx, refreshed, finished_at)
        if next_idx is not None:
            ctx["active_candidate_idx"] = next_idx
            state, reason = "EXECUTING", f"{prefix}_{cand['id']}"
        elif resets:
            _checkpoint_worker(run, ctx)
            state = "PAUSED_QUOTA"
            reason = {"auth_error": "quota_exhausted_after_auth_error",
                      "quota_429": "quota_429_all_candidates_exhausted"}.get(res.status, exhausted)
            ctx["paused_from_state"] = "EXECUTING"
        else:
            state, reason = "BLOCKED", exhausted
        return store.commit_step(
            conn, run_id, next_state=state, reason=reason, context=ctx,
            pause_reason="quota_exhausted" if state == "PAUSED_QUOTA" else None,
            resume_after=min(resets) if state == "PAUSED_QUOTA" else None,
            attempt_record=attempt_rec, now=finished_at,
        )

    if res.status in ("quota_429", "auth_error"):
        verifiers._record_quota_or_auth(config, run_id, ctx, cand, res, finished_at)
        exhausted = "all_candidates_auth_error" if res.status == "auth_error" else "quota_429_all_candidates_exhausted"
        return fallback(f"{res.status}_fallback_from", exhausted)

    if res.status == "transient_error":
        transient_retries = dict(ctx.get("transient_retries", {}))
        prev_retries = int(transient_retries.get(cand["id"], 0))
        if prev_retries < 1:
            transient_retries[cand["id"]] = prev_retries + 1
            ctx["transient_retries"] = transient_retries
            ctx["retry_worker"] = cand["id"]
            return store.commit_step(
                conn,
                run_id,
                next_state="EXECUTING",
                reason=f"transient_error_retry_{cand['id']}",
                context=ctx,
                attempt_record=attempt_rec,
                now=finished_at,
            )
        ctx.setdefault("exhausted_workers", []).append(cand["id"])
        return fallback("transient_error_fallback_from", "transient_error_all_candidates_exhausted")

    if res.status == "timed_out":
        zero_output = _is_zero_output_timeout(res)
        disabled = list(ctx.get("exhausted_workers", []))
        if cand["id"] not in disabled:
            disabled.append(cand["id"])
        ctx["exhausted_workers"] = disabled
        ctx["active_candidate_idx"] = idx + 1

        timeout_fallbacks = int(ctx.get("timeout_fallbacks", 0))
        if timeout_fallbacks < config.max_timeout_fallbacks:
            if zero_output:
                # Keep failed slots stable for history. Reorder every other
                # route, including earlier candidates that recovered mid-call.
                remaining = [c for c in ctx["candidates"] if c["id"] not in disabled]
                ordered = iter(_timeout_order(ctx, remaining, cand["executor"]))
                ctx["candidates"] = [c if c["id"] in disabled else next(ordered) for c in ctx["candidates"]]
                _resequence_candidate_order(ctx)
            ctx["timeout_fallbacks"] = timeout_fallbacks + 1
            prefix = "cli_timeout_zero_output_fallback_from" if zero_output else "cli_timeout_fallback_from"
            return fallback(prefix, "cli_timeout_all_candidates_exhausted" if timeout_fallbacks else
                            (res.error_detail or "cli_timeout_expired"))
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
        ctx["question_worker"] = cand["id"]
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
    disabled_profiles.update(ctx.get("verifier_exclusions", {}).get(spec.get("role"), []))
    pin = spec.get("lens_profiles", {}).get(spec.get("substep"))
    if "selection" in spec and pin and "fixed_review_profiles" in ctx:
        # A pinned lens is checked against the resolved local snapshot even
        # when no delegated step remains and no selector subprocess is needed.
        if not spec.get("default_selection") and pin not in ctx.get("fixed_lens_eligible", {}).get(spec["role"], []):
            return None
        spec = dict(spec, profile=pin)
    elif "selection" in spec:
        response = ctx.get("verifier_selections", {}).get(spec["role"], {})
        candidates = response.get("candidates", [])
        if ctx.get("merge_candidate") and not pin:
            candidates = [c for c in candidates if not c.get("fallback_only")]
        order = response.get("substeps", {}).get(spec.get("substep"))
        if order is not None:
            # Substeps may only reorder profiles within the selector's eligible pool.
            by_id = {cand["id"]: cand for cand in candidates}
            candidates = [by_id[pid] for pid in order if pid in by_id]
        candidates = [c for c in candidates if supports_step(c, spec.get("substep"), spec.get("codebase_required_jobs"))]
        pin = spec.get("lens_profiles", {}).get(spec.get("substep"))
        if pin:
            if pin in ctx.get("fixed_review_ineligible", []):
                return None
            candidates = [c for c in candidates if c["id"] == pin]
        # Reuse the previous reviewer only within the freshly authorized pool.
        step = spec.get("substep") or "default"
        prior = ctx.get("previous_reviewers", {}).get(spec["role"], {}).get(step)
        same_family = set(response.get("same_worker_family", []))
        if prior in candidates and isinstance(prior, dict):
            if step not in ("default", "synth"):
                same_family = set()
            reuse = not prior.get("fallback_only")
            floor = candidates[0]["capability_tier"]
            if reuse:
                floor = max(floor, prior["capability_tier"])
            candidates.sort(key=lambda p: (reviewer_priority(p, floor, same_family), reuse and p != prior))
        for cand in candidates:
            if cand["id"] not in disabled_profiles and cand["quota_group"] not in blocked_groups:
                return cand
        return None
    if "fixed_review_profiles" in ctx:
        # Only use routes from the current catalog, including for saved worker IDs.
        allowed = ctx["fixed_review_profiles"]
        disabled_profiles.update(ctx.get("fixed_review_timers", {}))
        disabled_profiles.update(ctx.get("fixed_review_ineligible", []))
        if not spec.get("profile"):
            disabled_profiles.update(ctx.get("fixed_review_missing_defaults", []))
        # A reused ID cannot authorize a different model or quota group.
        for saved in ctx.get("candidates", []):
            route = allowed.get(saved["id"])
            if route is None or any(saved.get(key) != value for key, value in route.items()):
                disabled_profiles.add(saved["id"])
        ctx = dict(ctx, resolved_catalog_path=ctx["fixed_review_catalog"],
                   candidates=[allowed[c["id"]] for c in ctx.get("candidates", []) if c["id"] in allowed],
                   active_candidate_idx=0)
    if spec.get("substep") == "codebase-details" and spec.get("codebase_required_jobs") and not spec.get("profile"):
        pool = [*ctx.get("candidates", []), *_load_catalog_dict(ctx).get("profiles", [])]
        disabled_profiles.update(c["id"] for c in pool if not supports_step(c, spec.get("substep"), spec.get("codebase_required_jobs")))
    ctx = dict(ctx, disabled_profiles=list(disabled_profiles))
    explicit_id = spec.get("profile")
    if explicit_id:
        for cand in ctx.get("candidates", []):
            if cand["id"] == explicit_id:
                if cand["quota_group"] in blocked_groups or cand["id"] in disabled_profiles:
                    return None
                return cand
        return _lookup_catalog_profile(ctx, explicit_id, blocked_groups, disabled_profiles)
    paid = _fallback_only_ids(ctx)
    if paid:
        regular = _pick_automatic_reviewer(ctx, spec, blocked_groups, disabled_profiles | paid)
        if regular is not None:
            return regular
    return _pick_automatic_reviewer(ctx, spec, blocked_groups, disabled_profiles)


def _pick_automatic_reviewer(ctx, spec, blocked_groups, disabled_profiles):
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
    _, cand = _pick_next_candidate(dict(ctx, disabled_profiles=list(disabled_profiles),
                                        exhausted_workers=[], active_candidate_idx=0))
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
        verifier_task(ctx),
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
            require_final_report=True,
            quota_group=cand.get("quota_group"),
            env_overrides=(tuple(deliver.masked_subprocess_env_overrides(config.state_dir).items())
                           if ctx.get("deliver_mode") else ()),
        ),
        config,
    )
    finished_at = int(now_fn())
    return spec, cand, attempt_num, started_at, finished_at, res


def _apply_verifier_outcomes(config: RunnerConfig, run: dict, ctx: dict, outcomes: list[tuple]) -> tuple[list[store.AttemptRecord], bool]:
    run_id = run["run_id"]
    results_map = dict(ctx.get("verification_results", {}))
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
                request_metadata=getattr(res, "request_metadata", ()),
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
            if _matches_revision(res.structured_output, run, ctx):
                results_map[role] = res.structured_output
            else:
                results_map[role] = {
                    "role": role, "verdict": "unverified", "checked_sha": run["current_sha"],
                    "findings": ["checked_sha_mismatch"], "unverified_items": [role],
                    "evidence": [p for p in (res.stdout_log_path, res.stderr_log_path) if p],
                    "next_action": "review the current revision",
                }
        elif res.status in ("quota_429", "auth_error"):
            verifiers._record_quota_or_auth(config, run_id, ctx, cand, res, finished_at)
            needs_retry = True
        elif res.status == "transient_error":
            record_transient_failure(ctx, role, cand)
            needs_retry = True
        elif res.status == "timed_out":
            verifier_timeout_fallbacks = dict(ctx.get("verifier_timeout_fallbacks", {}))
            prev_fallbacks = int(verifier_timeout_fallbacks.get(role, 0))
            timeout_result = {
                "role": role, "verdict": "blocked", "findings": [res.error_detail or res.status],
                "checked_sha": run["current_sha"],
                "evidence": [p for p in (res.stdout_log_path, res.stderr_log_path) if p],
                "unverified_items": [role], "next_action": "inspect verifier logs",
            }
            budget_used = (_is_standard_pr_review(ctx, spec) and config.pr_review_budget_sec
                           and ctx.get("pr_review_elapsed_sec", 0) >= config.pr_review_budget_sec)
            if not budget_used and prev_fallbacks < config.max_timeout_fallbacks:
                verifier_timeout_fallbacks[role] = prev_fallbacks + 1
                ctx["verifier_timeout_fallbacks"] = verifier_timeout_fallbacks
                ctx.setdefault("verifier_exclusions", {}).setdefault(role, []).append(cand["id"])
                ctx.setdefault("pending_verifier_timeouts", {})[role] = timeout_result
                needs_retry = True
            else:
                results_map[role] = timeout_result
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

        if role in results_map:
            results_map[role] = stamp_verifier_result(ctx, results_map[role])
            ctx.get("pending_verifier_timeouts", {}).pop(role, None)

    ctx["verification_results"] = results_map
    return attempt_records, needs_retry


def _run_plan_commands(conn, config, run, ctx, commands, log_prefix, *, now_fn, base_sha=None, env_overrides=None,
                       reuse_spot_results=False):
    records = []
    failures = []
    rdir = _run_dir(config, run["run_id"])
    command_env = dict(env_overrides or {})
    if base_sha:
        command_env["OMB_DIFF_BASE"] = base_sha
    command_options = {"env_overrides": command_env} if command_env else {}
    run_test = integrations.run_verification_command
    if ctx.get("deliver_mode"):
        run_test = partial(deliver.run_candidate_revision_test, run["current_sha"])
    paths = [rdir / "logs" / f"{log_prefix}-{index}.log" for index in range(len(commands))]
    if paths:
        paths[0].parent.mkdir(mode=0o700, exist_ok=True)

    def local(index):
        try:
            return run_test(
                commands[index], repo_root=run["repo_root"], log_path=paths[index],
                timeout_sec=config.default_gate_timeout_sec, **command_options,
            )
        except OSError as exc:
            if not ctx.get("merge_candidate") or not merge_tests.labelled(commands[index]):
                raise
            # Keep any partial assertion output if the log was already opened.
            try:
                with paths[index].open("x", encoding="utf-8") as log:
                    log.write(f"Could not start required test ({type(exc).__name__})\n")
            except FileExistsError:
                pass
            return 127, False

    def record_result(index, code, timed_out, evidence=None):
        command = commands[index]
        log_path = paths[index]
        record = {"command": command, "exit_code": code, "timed_out": timed_out, "log_path": str(log_path)}
        if evidence is not None:
            if evidence["zone"] == "local":
                record["log_sha256"] = evidence["log_sha256"]
            else:
                record["spot"] = {k: evidence[k] for k in ("zone", "attempt_id", "log_sha256")}
        if timed_out or code != 0:
            failures.append({"gate": "verification", "reason": "verification_command_failed", **record})
        else:
            log_format = integrations.detect_test_log_format(
                command, strict_unittest_log=bool(ctx.get("strict_unittest_log")),
            )
            if log_format:
                check = integrations.check_required_log(config, log_path, code, timed_out, fmt=log_format)
                record["test_log"] = check.payload
                if not check.passed:
                    failures.append({"gate": "test_log", "reason": f"{log_format}_log_unverified", **record})
        records.append(record)

    if commands and ctx.get("spot_checks"):
        keys = _task_lease_keys(run, ctx["task_snapshot"])

        def guard(duration):
            return store.renew_run_leases(
                conn, run["run_id"], keys, now=int(now_fn()), state=run["state"], pid=os.getpid(),
                ttl_sec=max(config.default_lease_ttl_sec, duration),
            )

        evidence_key = None
        if reuse_spot_results:
            candidate = run["current_sha"]
            fingerprint = _policy_snapshot(run["repo_root"], candidate)
            if fingerprint is not None:
                evidence_key = integrations.canonical_digest([
                    candidate, fingerprint, commands, command_env, config.default_gate_timeout_sec,
                    ctx["spot_checks"], bool(ctx.get("strict_unittest_log")),
                ])
            cached = ctx.pop("spot_gate_checks", None)
            if (evidence_key and cached and cached["key"] == evidence_key
                    and _spot_logs_match(cached["results"], require_hash=True)):
                spot.requires_clean_candidate(run["repo_root"], ctx, commands)
                if not guard(config.default_lease_ttl_sec):
                    raise spot.Unavailable("Spot controller lost the run or its resource leases")
                ctx["spot_gate_checks"] = cached
                return cached["results"], []

        def validate_logs(completed, check_owner):
            for index, evidence in enumerate(completed):
                check_owner()
                record_result(index, evidence["code"], evidence["timed_out"], evidence)
            return not failures

        remote = spot.run_checks(
            run, ctx, commands, paths, command_env, config.default_gate_timeout_sec,
            local=local, guard=guard, validate_logs=validate_logs,
        )
        if remote is not None:
            if evidence_key and not failures and fingerprint == _policy_snapshot(run["repo_root"], candidate):
                ctx["spot_gate_checks"] = {"key": evidence_key, "results": records}
            return records, failures
    for index in range(len(commands)):
        record_result(index, *local(index))
    return records, failures


def _spot_logs_match(results, *, require_hash=False):
    """Check the log receipts from a paid batch, including any local commands in it."""
    try:
        for result in results:
            digest = (result.get("spot") or result).get("log_sha256")
            if digest is None:
                if require_hash:
                    return False
            elif integrations.sha256_file(Path(result["log_path"]), no_follow=True) != digest:
                return False
    except (OSError, ValueError):
        return False
    return True


def _spot_interrupted(conn, run, ctx, exc, now_fn):
    current = store.load_run(conn, run["run_id"])
    if current["state"] != run["state"] or current["owner_pid"] != run["owner_pid"]:
        return current
    pause = isinstance(exc, spot.ApprovalRequired)
    reason = "spot_budget_approval" if pause else "spot_unavailable"
    if pause:
        ctx["pending_approval_step"] = run["state"]
        ctx["question"] = str(exc)
    ctx.setdefault("spot_report", {})["message"] = str(exc)
    return store.commit_step(
        conn, run["run_id"], next_state="PAUSED_APPROVAL" if pause else "BLOCKED",
        reason=reason, pause_reason=reason if pause else None, context=ctx, expected_run=current, now=int(now_fn()),
    )


def _policy_snapshot(repo: str, head: str) -> str | None:
    """Single policy-snapshot owner: delegate to integrations.policy_snapshot."""
    return integrations.policy_snapshot(repo, head)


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
    # A bound GUI copy is an output of the source plan, not a new request.
    # The GUI verifier and the gate also check the copy and its provenance.
    origin = ctx.get("gui_approved_plan_origin")
    if (isinstance(origin, dict) and origin.get("status") == "bound"
            and ctx.get("acceptance_plan_path") == origin.get("bound_path")
            and "gui_approval_input_plan_path" in ctx):
        ctx = dict(ctx, acceptance_plan_path=ctx["gui_approval_input_plan_path"])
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
    command = integrations.run_verification_command
    if run.get("context", {}).get("deliver_mode"):
        command = partial(deliver.run_candidate_revision_test, run["current_sha"])
    return repo_profile.run_invariant_rules(
        rules=matched_invariants,
        config=config,
        repo_root=run["repo_root"],
        command_prefix=f"export OMB_MISSING_LEDGER={ledger_policy} OMB_DIFF_BASE={shlex.quote(base_sha)}; ",
        log_path_fn=lambda inv_idx: rdir / "logs" / f"{log_prefix}-{inv_idx}.log",
        run_command_fn=command,
        env_overrides=env_overrides,
        include_log_path=True,
        gate_name="repo_invariants",
    )


def _requires_clean_commit(run, ctx, profile, commands):
    return not (ctx.get("review_only") or ctx.get("deliver_mode")) and (
        bool(ctx.get("require_clean_commit"))
        or bool((profile or {}).get("require_clean_commit"))
        or bool(ctx.get("spot_requires_clean_commit"))
        or spot.requires_clean_candidate(run["repo_root"], ctx, commands)
    )


def _check_candidate_commit(config, run, snapshot, require_clean_commit):
    """Check the worker's commit and the permitted working-tree bytes."""
    gate_checks = {}
    failures = []
    cur_sha = snapshot["head"] if snapshot is not None else run["current_sha"]
    status_changes = snapshot.get("changes", []) if snapshot is not None else []
    worker_out = run["context"].get("last_worker_result") or {}
    commit_sha = worker_out.get("commit_sha")
    dirty = bool(snapshot and snapshot.get("dirty"))
    if require_clean_commit and snapshot is not None:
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
    elif require_clean_commit and snapshot is not None and not dirty and cur_sha != run["base_sha"]:
        verify_rev = cur_sha

    if verify_rev and require_clean_commit and snapshot is not None:
        reported_rev = verify_rev
        if verify_rev != cur_sha:
            try:
                verify_rev = _candidate_git(
                    run["repo_root"], "rev-parse", "--verify", "--end-of-options", verify_rev + "^{commit}",
                ).strip().decode("ascii")
            except (OSError, ValueError, subprocess.SubprocessError):
                verify_rev = None
        if verify_rev != cur_sha:
            failures.append({
                "gate": "clean_commit",
                "reason": "commit_sha_mismatch_head",
                "commit_sha": reported_rev,
                "head": cur_sha,
            })
            gate_checks["clean_commit"]["passed"] = False

    write_paths, _ = lease_lists(run["context"]["task_snapshot"])
    if verify_rev and write_paths and snapshot is not None and not any(
        failure["reason"] == "commit_sha_mismatch_head" for failure in failures
    ):
        dirty_paths = {entry[k] for entry in status_changes for k in ("path", "original_path") if entry.get(k)}
        try:
            committed = integrations.committed_changes(run["repo_root"], run["base_sha"], cur_sha)
            verify_paths, error = _resolve_verify_files_paths(
                run["repo_root"], run["base_sha"], cur_sha, write_paths, status_changes, committed=committed,
            )
            if error is not None:
                raise ValueError(error)
            rc_vf, vf_out, err_vf = integrations.verify_committed_scope(
                config, run["repo_root"], verify_rev, cur_sha, write_paths, committed, dirty_paths,
                verify_paths=verify_paths,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            rc_vf, vf_out, err_vf = 1, None, str(exc)
        gate_checks["verify_files"] = vf_out or {"error": err_vf[:300]}
        if rc_vf != 0:
            if (vf_out or {}).get("error") == "commit_sha_mismatch_head":
                failures.append({
                    "gate": "clean_commit", "reason": "commit_sha_mismatch_head",
                    "commit_sha": verify_rev, "head": cur_sha,
                })
                if "clean_commit" in gate_checks:
                    gate_checks["clean_commit"]["passed"] = False
            else:
                failures.append({"gate": "verify_files", "reason": "committed_bytes_mismatch_or_untracked", "revision": verify_rev})
    return gate_checks, failures


def _verification_preflight(conn, config, run, ctx, now_fn):
    now = int(now_fn())
    run_id = run["run_id"]
    number = store.next_attempt_number(conn, run_id, "verify:preflight")
    policy = ctx.get("verification_policy")
    _task_snapshot = ctx.get("task_snapshot")
    _task_snapshot = _task_snapshot if isinstance(_task_snapshot, dict) else {}
    task_verification_errors = verification_errors(_task_snapshot)
    if task_verification_errors:
        ctx["verification_plan_error"] = ", ".join(task_verification_errors)
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []),
            reason=MALFORMED_VERIFICATION_PREFIX,
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason=MALFORMED_VERIFICATION_PREFIX,
            context=ctx, now=now,
        )
    task_lease_errors = lease_errors(_task_snapshot)
    if task_lease_errors:
        ctx["lease_input_errors"] = task_lease_errors
        ctx["verification_plan_error"] = ", ".join(task_lease_errors)
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []),
            reason=MALFORMED_LEASE_PREFIX,
        )
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason=MALFORMED_LEASE_PREFIX,
            context=ctx, now=now,
        )
    commands = verification_commands(_task_snapshot)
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
    merge_base_sha = (merge or {}).get("base_sha")
    if merge and not _check_merge_checkout(
        run["repo_root"], merge["candidate_sha"],
        verify_gitlink_head=(
            _candidate_changed_gitlinks(
                run["repo_root"], merge_base_sha, merge["candidate_sha"],
            ) if isinstance(merge_base_sha, str) else True
        ),
    ):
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
                merge_tree=(run["repo_root"], merge["candidate_sha"]) if merge else None,
            )
        except (KeyError, TypeError, ValueError, RunnerError) as exc:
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
    # Slice commands use the task base. Repository invariants also cover the
    # requested review range and must see the same diff base at both gates.
    invariant_base = ctx.get("review_base_sha") or run["base_sha"]
    invariant_paths = paths
    if invariant_paths is not None:
        _write_paths = _task_snapshot.get("write_paths", [])
        invariant_paths = list(
            set(invariant_paths) | (set(_write_paths) if isinstance(_write_paths, list) else set())
        )
        for other_base in dict.fromkeys((run["base_sha"], invariant_base)):
            if base_sha == other_base:
                continue
            other_paths = (
                _policy_paths(run["repo_root"], other_base, merge["candidate_sha"], merge=True)
                if merge else _policy_paths(run["repo_root"], other_base)
            )
            if other_paths is None:
                invariant_paths = None
                break
            invariant_paths.extend(other_paths)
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
    # Apply the candidate gates before reserving money or transferring source to Spot.
    if ctx.get("spot_checks") and not ctx.get("review_only"):
        _unexpected, scope_failure = _check_write_scope(
            run["repo_root"], run["base_sha"], snapshot["head"],
            ctx["task_snapshot"].get("write_paths", []), snapshot.get("changes", []),
        )
        if scope_failure is not None:
            candidate_failures = [scope_failure]
        else:
            try:
                require_clean_commit = _requires_clean_commit(run, ctx, profile, commands)
            except spot.Unavailable as exc:
                return _spot_interrupted(conn, run, ctx, exc, now_fn)
            _, candidate_failures = _check_candidate_commit(config, run, snapshot, require_clean_commit)
        if candidate_failures:
            evidence = {
                "base_sha": base_sha, "candidate_sha": snapshot["head"], "dirty": snapshot.get("dirty"),
                "fingerprint": fingerprint, "results": [], "failures": candidate_failures,
                "invariant_results": [], "warnings": [],
            }
            ctx["verification_preflight"] = evidence
            return store.commit_step(
                conn, run_id, next_state="GATING", reason="policy_preflight_failed",
                context=ctx, now=int(now_fn()),
                attempt_record=store.AttemptRecord(
                    step_name="verify:preflight", attempt=number, status="blocked",
                    exit_code=1, started_at=now, finished_at=int(now_fn()),
                    result_json=evidence,
                ),
            )
    # Python imports can otherwise create untracked files during the check.
    preflight_env = {"PYTHONDONTWRITEBYTECODE": "1"}
    try:
        results, failures = _run_plan_commands(
            conn, config, run, ctx, commands, f"policy-preflight-{number}", now_fn=now_fn,
            base_sha=base_sha if policy is not None else None, env_overrides=preflight_env,
        )
    except spot.Unavailable as exc:
        return _spot_interrupted(conn, run, ctx, exc, now_fn)
    invariant_results, warnings, invariant_failures = _run_invariant_commands(
        config, run, profile, invariant_rules, invariant_base, f"policy-invariant-{number}",
        env_overrides=preflight_env,
    )
    failures.extend(invariant_failures)
    if ctx.get("review_only") and recorded_catalog is not None and catalog_fp != recorded_catalog:
        failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
    if (fingerprint != _policy_snapshot(run["repo_root"], snapshot["head"])
            or (merge and not _check_merge_checkout(run["repo_root"], merge["candidate_sha"]))):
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
        "snapshot_version": integrations.POLICY_SNAPSHOT_VERSION,
        "results": results, "failures": failures,
        "invariant_results": invariant_results, "warnings": warnings,
        "invariant_base_sha": invariant_base,
        "invariant_rules": invariant_rules,
        "missing_ledger": (profile or {}).get("missing_ledger", "warn"),
    }
    ctx["verification_preflight"] = evidence
    if ctx.get("review_verified_acceptance_plan_sha256") is None:
        ctx["review_verified_acceptance_plan_sha256"] = plan_fp
    if ctx.get("review_only") and not ctx.get("review_verified_catalog_sha256"):
        ctx["review_verified_catalog_sha256"] = catalog_fp
    try:
        report = merge_tests.capture(config, run, ctx, evidence, allow_unstarted=True)
        if report and any(s.get("unstarted") for s in report["suites"]):
            evidence["incomplete_merge_tests"] = report
            incomplete = True
        else:
            incomplete = False
            if report:
                evidence["merge_tests"] = report
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
        failures.append({"gate": "verification", "reason": "incomplete_merge_test_evidence"})
        incomplete = True
    # An absent or partial suite is not a candidate verdict. In particular do
    # not spend a repair attempt, publish a status, or invoke a reviewer.
    return store.commit_step(
        conn, run_id, next_state="BLOCKED" if incomplete else "GATING" if failures else "VERIFYING",
        reason="incomplete_merge_test_evidence" if incomplete else (
            "policy_preflight_failed" if failures else "policy_preflight_passed"),
        context=ctx, now=int(now_fn()),
        attempt_record=store.AttemptRecord(
            step_name="verify:preflight", attempt=number, status="blocked" if failures else "ok",
            exit_code=int(bool(failures)), started_at=now, finished_at=int(now_fn()),
            result_json=evidence,
        ),
    )


def _invalidate_gui_verification_state(ctx):
    """Drop GUI build, bound-plan and passed-case caches tied to old verification."""
    ctx.update({
        "gui_results_submitted": False,
        "gui_background_scope": None,
        "gui_background_role": None,
        "gui_background_completed": False,
        "gui_background_failed": False,
        "gui_background_results_path": None,
        "gui_passed_cases": {},
        "gui_deferred_cases": [],
        "gui_built_sha": None,
        "gui_built_cmd_sha256": None,
        "gui_bound_acceptance_plan_path": None,
        "gui_bound_plan_sha": None,
        "gui_bound_acceptance_plans": {},
        "gui_background_handoffs": {},
        "gui_background_plan_source": None,
        "gui_background_plan_digest": None,
    })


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


def _legacy_fingerprint_changed(preflight: object, repo_root: str, current_sha: str) -> bool:
    return (
        isinstance(preflight, dict)
        and ("snapshot_version" not in preflight
             or type(preflight["snapshot_version"]) is int
             and 0 < preflight["snapshot_version"] < integrations.POLICY_SNAPSHOT_VERSION
             and "ignored_inputs_sha256" in preflight)
        and not preflight.get("failures")
        and preflight.get("candidate_sha") == current_sha
        and preflight.get("fingerprint") != _policy_snapshot(repo_root, current_sha)
    )


def _guard_verifier_leases(conn, config, run, keys, now_fn):
    if not keys or not _needs_lease_renewal(run["context"]):
        return config
    owner_thread = threading.get_ident()
    database = conn.execute("PRAGMA database_list").fetchone()[2]

    def renew(duration):
        def check(db):
            return store.renew_run_leases(
                db, run["run_id"], keys, now=int(now_fn()), state="VERIFYING", pid=os.getpid(),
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


def _pending_verifier_steps(ctx, spec):
    if spec.get("strategy") != "egm-docs":
        return [spec]
    sub = ctx.get("verifier_substeps", {}).get(spec["role"], {})
    pins = spec.get("lens_profiles", {})
    return [{**spec, "profile": pins.get(step, spec.get("profile")), "substep": step}
            for step in pending_egm_steps(spec, sub)]


def _step_resets(ctx, step, now):
    timers = ctx.get("runtime_cooldowns", {})
    pin = step.get("lens_profiles", {}).get(step.get("substep"))
    if "selection" in step and not (pin and "fixed_review_profiles" in ctx):
        if pin and pin in ctx.get("fixed_review_ineligible", []):
            return set()
        response = ctx.get("verifier_selections", {}).get(step["role"], {})
        disabled = set(ctx.get("disabled_profiles", []))
        disabled.update(ctx.get("verifier_exclusions", {}).get(step["role"], []))
        resets = set()
        for row in [*response.get("candidates", []), *response.get("cooldowns", [])]:
            if pin and row.get("id") != pin:
                continue
            if row.get("id") in disabled or not supports_step(row, step.get("substep"), step.get("codebase_required_jobs")):
                continue
            until = max(row.get("until", 0), timers.get(row.get("quota_group"), 0))
            if until:
                resets.add(max(now, until))
        return resets

    permanent = set(ctx.get("task_snapshot", {}).get("blocked_quota_groups", []))
    fixed = ctx.get("fixed_review_timers", {})
    for until in sorted(set(timers.values()) | set(fixed.values())):
        restored = dict(ctx, active_candidate_idx=0,
                        fixed_review_timers={k: v for k, v in fixed.items() if v > until},
                        blocked_quota_groups=[g for g in ctx.get("blocked_quota_groups", [])
                                              if g in permanent or timers.get(g, until + 1) > until])
        candidate = _pick_verifier_candidate(restored, step)
        if candidate and supports_step(candidate, step.get("substep"), step.get("codebase_required_jobs")):
            return {max(now, until)}
    return set()


def _verifier_resets(ctx, specs, now, *, known_missing=False):
    """Only wait when each missing step can recover from its own cooldown."""
    resets = set()
    for spec in specs:
        for step in _pending_verifier_steps(ctx, spec):
            candidate = None if known_missing else _pick_verifier_candidate(ctx, step)
            if candidate and supports_step(candidate, step.get("substep"), step.get("codebase_required_jobs")):
                continue
            deadlines = _step_resets(ctx, step, now)
            if not deadlines:
                return []
            resets.update(deadlines)
    return sorted(resets)


def _runnable_verifiers(ctx, pending, now):
    # A cooling optional specialist must not consume the only verifier slot.
    # Keep it pending in the run so it can resume after runnable work.
    waiting = [s for s in pending if not s.get("required", True)
               and s.get("strategy") in ("egm-docs", "code-review-deep", "code-test-isolated")
               and _verifier_resets(ctx, [s], now)]
    return [s for s in pending if s not in waiting] or pending


def _normalized_review_catalog(catalog, *, fixed_specs=()):
    """Legacy fixed reviews omit ranking fields, which are unused for pins."""
    try:
        normalized = normalize_legacy_ranks(catalog)
        if fixed_specs and normalized is not catalog:
            pins = {pid for spec in fixed_specs if "selection" not in spec
                    for pid in (spec.get("profile"), *spec.get("lens_profiles", {}).values()) if pid}
            for profile in normalized["profiles"]:
                if profile.get("id") in pins:
                    # A legacy pin grants no capabilities to automatic selection.
                    profile.setdefault("tools", [])
        validate_catalog(normalized)
        return normalized if normalized["profiles"] else None
    except (ValueError, KeyError, TypeError):
        return None


def load_gui_config(config, repo_root, ctx):
    profile = repo_profile.load_run_profile(config, repo_root, ctx)
    gui_cfg = (profile or {}).get("gui_test")
    return gui_cfg if isinstance(gui_cfg, dict) else {}


def _handle_verifying(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    if ctx.get("delivery_generation"):
        return trusted_review.verify(conn, config, run, ctx, now_fn)
    blocked = _block_malformed_checkpoint(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    blocked = _block_invalid_merge_comparison(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    if "verification_results" in ctx and not isinstance(ctx.get("verification_results"), dict):
        ctx["verification_results"] = {}
    _expire_runtime_groups(ctx, now)
    verifiers.gui.discard_stale_gui_background_state(ctx)
    if ctx.get("verification_results") and verifier_scope_required(ctx):
        specs_by_role = {s["role"]: s for s in ctx.get("verification_specs") or [] if isinstance(s, dict) and s.get("role")}
        for role, result in list(ctx["verification_results"].items()):
            if verification_result_current(ctx, result):
                continue
            spec = specs_by_role.get(role, {})
            if spec.get("strategy") == "code-review-deep":
                _discard_stale_finder_evidence(ctx, role, current_sha=run["current_sha"])
            if spec.get("strategy") == "gui-background":
                if verifiers.gui.gui_background_owner(ctx) == role:
                    verifiers.gui.clear_gui_background_state(ctx)
                ctx.get("gui_background_handoffs", {}).pop(role, None)
            ctx["verification_results"].pop(role)
    if _is_stale_merge_run(ctx):
        preserve_exhausted_deep_reviews(
            config, run, ctx, list(ctx.get("verification_specs") or []), reason="stale_merge_review",
        )
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="stale_merge_review",
                                 context=ctx, now=now)
    preflight = ctx.get("verification_preflight")
    merge = ctx.get("merge_candidate")
    # A branch checkpoint without a review or any verifier evidence may
    # regenerate its first preflight. Never discard stored review evidence.
    if (preflight is not None and not isinstance(preflight, dict)
            and merge and not ctx.get("review_only") and not ctx.get("verification_results")
            and not ctx.get("review_checked_snapshot") and "verification_policy" not in ctx
            and not spec_copy_ignored_paths(ctx.get("verification_specs"))):
        ctx.pop("verification_preflight", None)
        preflight = None
    if merge and (preflight is not None or ctx.get("verification_results")) and not merge_tests.matches(config, run, ctx):
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="stale_merge_test_evidence",
                                 context=ctx, now=now)
    if _legacy_fingerprint_changed(preflight, run["repo_root"], run["current_sha"]):
        # Evidence captured by an older fingerprint format can differ from the
        # current digest even when HEAD matches; drop both the old preflight
        # and any verifier results tied to it so checks and required verifiers
        # re-run against the current working tree.
        for key in ("verification_preflight", "verification_preflight_invalidated",
                    "verification_results", "verifier_substeps", "work_item_role_checkouts"):
            ctx.pop(key, None)
        _invalidate_gui_verification_state(ctx)
        preflight = None
    ignored_paths = spec_copy_ignored_paths(ctx.get("verification_specs"))
    review_only = bool(ctx.get("review_only"))
    recorded_catalog = ctx.get("review_verified_catalog_sha256")
    if ((merge and not _check_merge_checkout(run["repo_root"], merge["candidate_sha"]))
            or (review_only and recorded_catalog is not None
            and recorded_catalog != review_cache.file_sha256(ctx.get("catalog_path")))):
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
                and result.get("head") == run["current_sha"]
                and _policy_snapshot(run["repo_root"], run["current_sha"]) == hashlib.sha256(b"").hexdigest())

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

    completed_roles = set(ctx.get("verification_results", {}))
    if ctx.get("merge_candidate") or ctx.get("deliver_mode"):
        for spec in specs:
            # The publisher never runs a GUI. A local review may use an
            # optional GUI check, but it cannot satisfy a required merge role.
            if (spec.get("strategy") in merge_gui.PUBLISHER_GUI_STRATEGIES
                    and (ctx.get("deliver_mode") or spec.get("required", True))):
                role = spec["role"]
                independent = ctx.get("merge_gui", {}).get(role) or {
                    "role": role, "verdict": "blocked", "checked_sha": run["current_sha"],
                    "findings": ["independent_gui_evidence_required"], "evidence": [], "unverified_items": [role],
                }
                ctx.setdefault("verification_results", {})[role] = stamp_verifier_result(ctx, independent)
    pending = [s for s in specs if s["role"] not in ctx.get("verification_results", {})]
    if not pending:
        bind_work_item_evidence()
        return store.commit_step(
            conn,
            run_id,
            next_state="GATING",
            reason="verifying_complete",
            context=ctx,
            now=now,
        )

    # A resumed batch must not spend review credits on incomplete check results.
    if preflight is not None and not _checks_ready_for_verifiers(ctx, preflight):
        preserve_exhausted_deep_reviews(config, run, ctx, pending, reason="invalid_verification_preflight")
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="invalid_verification_preflight",
                                 context=ctx, now=now)

    # A queued or resumed batch must not spend review credits on a superseded candidate.
    if ctx.get("deliver_mode") and merge:
        try:
            moved = deliver.candidate_drift(ctx)
        except (deliver.DeliverError, OSError, ValueError, subprocess.SubprocessError) as exc:
            ctx["deliver_error"] = str(exc)[:400]
            moved = {"reason": "live_candidate_unavailable"}
        if moved:
            if moved.get("status") == "resync_base":
                return _resync_deliver_base(conn, run_id, ctx, moved, now)
            return store.commit_step(conn, run_id, next_state="BLOCKED",
                                     reason=moved["reason"], context=ctx, now=now)

    if (config.pr_review_budget_sec and ctx.get("pr_review_elapsed_sec", 0) >= config.pr_review_budget_sec
            and any(_is_standard_pr_review(ctx, spec) for spec in pending)):
        preserve_exhausted_deep_reviews(config, run, ctx, pending, reason="pr_review_budget_exhausted")
        bind_work_item_evidence()
        return store.commit_step(
            conn, run_id, next_state="BLOCKED", reason="pr_review_budget_exhausted", context=ctx, now=now,
        )

    catalog_path = ctx.get("catalog_path")
    if (ctx.get("readiness_path") or catalog_path) and any(
            spec.get("strategy") != "gui-external" and ("selection" not in spec or spec.get("lens_profiles"))
            for spec in pending):
        if not catalog_path or not Path(catalog_path).is_file():
            return store.commit_step(conn, run_id, next_state="BLOCKED",
                                     reason="verifier_selector_failed", context=ctx, now=now)
        catalog = _normalized_review_catalog(_load_catalog_dict({"catalog_path": catalog_path}),
                                             fixed_specs=ctx.get("verification_specs") or pending)
        if not catalog:
            return store.commit_step(conn, run_id, next_state="BLOCKED",
                                     reason="verifier_selector_failed", context=ctx, now=now)
        output = _run_dir(config, run_id) / "fixed-review-input.json"
        try:
            _protect_selector_inputs(output.parent, ctx, config)
            write_json_atomic(output, catalog)
        except (ValueError, OSError):
            return store.commit_step(conn, run_id, next_state="BLOCKED",
                                     reason="verifier_selector_failed", context=ctx, now=now)
        snapshot = {"profiles": {}, "quota_groups": {}}
        if ctx.get("readiness_path"):
            normalized = dict(ctx, catalog_path=str(output))
            output = output.with_name("fixed-review-catalog.json")
            rc, snapshot, _ = integrations.fixed_review_snapshot(config, normalized, now, output)
            catalog = _normalized_review_catalog(_load_catalog_dict({"catalog_path": str(output)}))
            if rc or not snapshot or not catalog:
                return store.commit_step(conn, run_id, next_state="BLOCKED",
                                         reason="verifier_selector_failed", context=ctx, now=now)
        profiles = catalog["profiles"]
        ctx["fixed_lens_eligible"] = {
            spec["role"]: [p["id"] for p in profiles
                           if p["id"] in (catalog.get("routing_preferences") or {}).get(spec["role"], [])
                           and p["capability_tier"] in spec["selection"]["allowed_tiers"]
                           and set(spec["selection"]["required_tools"]).issubset(p.get("tools") or [])]
            for spec in pending if spec.get("selection") and not spec.get("default_selection") and spec.get("lens_profiles")
        }
        # Automatic reviews use the same baseline as the catalog's review defaults.
        required = {"repository", "shell"}
        ctx["fixed_review_missing_defaults"] = [
            p["id"] for p in profiles if not isinstance(p.get("tools"), list) or not required.issubset(p["tools"])
        ]
        ctx["fixed_review_catalog"] = str(output)
        routes = {
            p["id"]: {k: p[k] for k in ("id", "executor", "model", "effort", "environment", "quota_group")}
            for p in profiles
        }
        identities = ctx.setdefault("fixed_review_identities", {})
        for spec in pending:
            for pid in (spec.get("profile"), *spec.get("lens_profiles", {}).values()):
                if pid in routes:
                    identities.setdefault(pid, routes[pid])
        ctx["fixed_review_ineligible"] = [pid for pid, route in identities.items() if routes.get(pid) != route]
        ctx["fixed_review_profiles"] = {
            p["id"]: routes[p["id"]] for p in profiles
            if p["availability"] == "available" and p["environment"] == "local"
        }
        ctx["fixed_review_timers"] = {
            p["id"]: until for p in profiles if p["id"] in ctx["fixed_review_profiles"]
            and (until := max(snapshot["profiles"].get(p["id"], 0),
                              snapshot["quota_groups"].get(p["quota_group"], 0))) > now
        }

    for spec in pending:
        if "selection" in spec and spec.get("strategy") != "gui-external":
            if spec.get("lens_profiles") and not any(
                    not step.get("profile") for step in _pending_verifier_steps(ctx, spec)):
                ctx.get("verifier_selections", {}).pop(spec["role"], None)
                continue
            rc, response, _ = integrations.verifier_candidates(config, ctx, spec, now=now)
            if rc or not response or not isinstance(response.get("candidates"), list):
                preserve_exhausted_deep_reviews(
                    config, run, ctx, pending, reason="verifier_selector_failed",
                )
                bind_work_item_evidence()
                return store.commit_step(conn, run_id, next_state="BLOCKED",
                                         reason="verifier_selector_failed", context=ctx, now=now)
            ctx.setdefault("verifier_selections", {})[spec["role"]] = response
            quota_state.adopt_reported_cooldowns(ctx, response.get("cooldowns"), now=now)
            if isinstance(response.get("substeps"), dict):
                substeps_map = dict(ctx.get("verifier_substeps") or {})
                role_sub = dict(substeps_map.get(spec["role"]) or {})
                role_sub.update(response["substeps"])
                substeps_map[spec["role"]] = role_sub
                ctx["verifier_substeps"] = substeps_map

    task_keys = []
    if not ctx.get("review_only"):
        # Local tasks also own leases. Verifier cleanup may only release
        # resources borrowed for verification, even without VM renewal.
        task_keys = _task_lease_keys(run, ctx["task_snapshot"])
        config = _guard_verifier_leases(conn, config, run, task_keys, now_fn)

    # Settle a timeout only after checking the refreshed fallback pool.
    timeouts = ctx.get("pending_verifier_timeouts", {})
    for spec in pending:
        role = spec["role"]
        if role in timeouts:
            saved = timeouts[role]
            if (not isinstance(saved, dict) or saved.get("verdict") != "blocked"
                    or saved.get("checked_sha") != run["current_sha"] or saved.get("role") != role):
                # Only a timeout of the same role on this candidate can
                # become a scoped result when no fallback remains.
                timeouts.pop(role)
        if (role in timeouts and _pick_verifier_candidate(ctx, spec) is None
                and not _verifier_resets(ctx, [spec], now)):
            ctx.setdefault("verification_results", {})[role] = stamp_verifier_result(ctx, timeouts.pop(role))
            bind_work_item_evidence()
            return store.commit_step(conn, run_id, next_state="VERIFYING",
                                     reason="verifier_timeout_exhausted", context=ctx, now=now)

    missing = [spec for spec in pending if spec.get("strategy", "standard") == "standard"
               and _pick_verifier_candidate(ctx, spec) is None]
    optional = [spec for spec in missing if not spec.get("required", True)
                and not _verifier_resets(ctx, [spec], now, known_missing=True)]
    def record_unavailable(optional):
        for spec in optional:
            role = spec["role"]
            result = timeouts.pop(role, {
                "role": role, "verdict": "blocked", "findings": ["no eligible verifier"],
                "checked_sha": run["current_sha"], "evidence": [],
                "unverified_items": [role], "next_action": "check verifier availability",
            })
            ctx.setdefault("verification_results", {})[role] = stamp_verifier_result(ctx, result)

    if optional:
        record_unavailable(optional)
        bind_work_item_evidence()
        return store.commit_step(conn, run_id, next_state="VERIFYING",
                                 reason="optional_verifiers_unavailable", context=ctx, now=now)
    # Run available reviews first when only optional roles are cooling.
    required_missing = [spec for spec in missing if spec.get("required", True)]
    deferred = [spec for spec in missing if not spec.get("required", True)]
    if required_missing:
        missing = required_missing
    elif len(deferred) < len(pending):
        pending = [spec for spec in pending if spec not in deferred]
        missing = []
    if missing:
        resets = _verifier_resets(ctx, missing, now, known_missing=True)
        if resets:
            ctx["paused_from_state"] = "VERIFYING"
            return store.commit_step(conn, run_id, next_state="PAUSED_QUOTA",
                                     reason="verifying_quota_exhausted", context=ctx,
                                     pause_reason="quota_exhausted", resume_after=min(resets), now=now)
        preserve_exhausted_deep_reviews(config, run, ctx, pending, reason="verifying_no_unblocked_candidates")
        bind_work_item_evidence()
        return store.commit_step(conn, run_id, next_state="BLOCKED",
                                 reason="verifying_no_unblocked_candidates", context=ctx, now=now)

    pending = _runnable_verifiers(ctx, pending, now)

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
            attempt_num = store.next_attempt_number(conn, run_id, f"verify:{spec['role']}")
            assignments.append((spec, cand, attempt_num))

        max_workers = max(1, min(config.max_parallel_verifiers, len(assignments)))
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
            exhausted = [s for s in parallel_specs if s.get("required", True)
                         and s["role"] not in ctx.get("verification_results", {})
                         and "selection" not in s and not ctx.get("readiness_path") and not ctx.get("catalog_path")
                         and _pick_verifier_candidate(ctx, s) is None]
            if exhausted and not _verifier_resets(ctx, exhausted, end_now):
                preserve_exhausted_deep_reviews(config, run, ctx, pending, reason="verifying_no_unblocked_candidates")
                bind_work_item_evidence()
                return store.commit_step(conn, run_id, next_state="BLOCKED",
                                         reason="verifying_no_unblocked_candidates", context=ctx,
                                         attempt_records=attempt_records, now=end_now)
            # Re-enter verification to refresh pending routes after this attempt.
            return store.commit_step(conn, run_id, next_state="VERIFYING", reason="verifying_fallback_retry",
                                     context=ctx, attempt_records=attempt_records, now=end_now)

        remaining = [s for s in specs if s["role"] not in ctx["verification_results"]]
        next_state = "VERIFYING" if remaining else "GATING"
        return store.commit_step(
            conn,
            run_id,
            next_state=next_state,
            reason="parallel_verifiers_completed" if next_state == "VERIFYING" else "verifying_complete",
            context=ctx,
            attempt_records=attempt_records,
            now=end_now,
        )

    if specialized_specs:
        def prepare_review(spec_item, local_ctx):
            if spec_item.get("strategy") != "code-review-deep":
                return {}
            return {"prepared": verifiers.prepare_deep_review(
                conn, config, run, local_ctx, spec_item, pick_candidate_fn=_pick_verifier_candidate, now=now,
            )}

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

            def _run_spec_isolated(spec_item, local_ctx, options):
                recs, okind, preason = verifiers.run_specialized_verifier(
                    None,
                    config,
                    run,
                    local_ctx,
                    spec_item,
                    pick_candidate_fn=_pick_verifier_candidate,
                    next_attempt_fn=_thread_safe_next_attempt,
                    now_fn=now_fn,
                    **options,
                )
                return spec_item, local_ctx, recs, okind, preason

            # Keep the connection on this thread. No SQLite handles or scores
            # are exposed to the concurrent verifier workers.
            batches = []
            for item in parallel_specialized:
                local_ctx = copy.deepcopy(ctx)
                local_ctx["readiness_write_failures"] = []
                batches.append((item, local_ctx, prepare_review(item, local_ctx)))
            max_workers = max(1, min(3, config.max_parallel_verifiers, len(parallel_specialized)))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = [pool.submit(_run_spec_isolated, *args) for args in batches]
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
                # Each task starts with a copy of the same round. A stale
                # sibling copy must not undo another task's retry or exclusion.
                for key, count in local_ctx.get("verifier_transient_retries", {}).items():
                    retries = ctx.setdefault("verifier_transient_retries", {})
                    retries[key] = max(count, retries.get(key, 0))
                excluded = local_ctx.get("verifier_exclusions", {}).get(role)
                if excluded:
                    ctx.setdefault("verifier_exclusions", {})[role] = excluded
                ctx.setdefault("readiness_write_failures", []).extend(local_ctx["readiness_write_failures"])
                attempt_records.extend(recs)
                for digest in review_cache.consumed_profile_sha256s(local_ctx):
                    review_cache.record_consumed_profile_sha256(ctx, digest)
                if role in (local_ctx.get("verification_results") or {}):
                    results_map[role] = stamp_verifier_result(ctx, local_ctx["verification_results"][role])
                if role in (local_ctx.get("verifier_substeps") or {}):
                    substeps_map[role] = local_ctx["verifier_substeps"][role]
                for g in local_ctx.get("blocked_quota_groups") or []:
                    if g not in blocked_groups:
                        blocked_groups.append(g)
                for p in local_ctx.get("disabled_profiles") or []:
                    if p not in disabled_profiles:
                        disabled_profiles.append(p)
                failures = ctx.setdefault("auth_failed_at", {})
                failed_seqs = ctx.setdefault("auth_failed_seq", {})
                for pid, failed in local_ctx.get("auth_failed_at", {}).items():
                    take_seq = failed >= failures.get(pid, 0)
                    failures[pid] = max(failures.get(pid, 0), failed)
                    if take_seq:
                        local_seq = (local_ctx.get("auth_failed_seq") or {}).get(pid)
                        if type(local_seq) is int:
                            failed_seqs[pid] = local_seq
                        else:
                            failed_seqs.pop(pid, None)
                timers = ctx.setdefault("runtime_cooldowns", {})
                for group, until in local_ctx.get("runtime_cooldowns", {}).items():
                    timers[group] = max(timers.get(group, 0), until)
                for rts in local_ctx.get("quota_resets") or []:
                    if rts not in quota_resets:
                        quota_resets.append(rts)
                local_runtime = local_ctx.get("runtime_cooldowns") or {}
                if isinstance(local_runtime, dict):
                    for group, until in local_runtime.items():
                        if isinstance(group, str) and type(until) is int:
                            quota_state.record_runtime_cooldown(ctx, group, until)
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
                if retry_specs or attempt_records:
                    return store.commit_step(
                        conn,
                        run_id,
                        next_state="VERIFYING",
                        reason="verifying_substep_retry",
                        context=ctx,
                        attempt_records=attempt_records,
                        now=end_now,
                    )
                optional = [item for item in no_cand_specs if not item.get("required", True)
                            and not _verifier_resets(ctx, [item], end_now)]
                if optional:
                    record_unavailable(optional)
                    bind_work_item_evidence()
                    return store.commit_step(conn, run_id, next_state="VERIFYING",
                                             reason="optional_verifiers_unavailable", context=ctx, now=end_now)
                resets = _verifier_resets(ctx, [*retry_specs, *no_cand_specs], end_now)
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
        # Evaluate the live-skip decision with the same repo_root/gui_cfg
        # _run_gui_verify will load, so the foreground-focus lease is
        # released exactly when (and only when) live will actually skip.
        skip_live = False
        is_live = spec.get("strategy") == "gui-live"
        force_live_lease = is_live and ctx.get("gui_live_lease_retry_role") == spec["role"]
        if is_live and ctx.get("live_gui_authorized") and not force_live_lease:
            try:
                _gui_cfg = load_gui_config(config, Path(run["repo_root"]), ctx)
            except (ValueError, OSError):
                # Keep the lease if the profile cannot establish a valid skip.
                skip_live = False
            else:
                skip_live = verifiers.background_failure_blocks_live(
                    ctx, spec, repo_root=Path(run["repo_root"]), gui_cfg=_gui_cfg,
                ) or verifiers.skip_live_after_background(
                    ctx, spec, repo_root=Path(run["repo_root"]), gui_cfg=_gui_cfg,
                    current_sha=run["current_sha"])
        approved_plan_error = verifiers.gui._validate_approved_plan_origin(
            ctx, approval_path=ctx.get("acceptance_plan_path"),
            current_sha=run["current_sha"])
        needs_lease = not (
            spec.get("strategy") == "gui-live"
            and (
                not ctx.get("live_gui_authorized")
                or skip_live
                or approved_plan_error
            )
        )
        lease_resources = list(spec.get("resources") or [])
        if is_live and gui_backends.LIVE_GUI_FOCUS_RESOURCE not in lease_resources:
            lease_resources.append(gui_backends.LIVE_GUI_FOCUS_RESOURCE)
        res_keys = store.build_resource_keys(run["repo_root"], [], lease_resources) if needs_lease else []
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

        if is_live:
            held = f"res:{gui_backends.LIVE_GUI_FOCUS_RESOURCE}" in res_keys
            ctx["gui_live_foreground_lease_held"] = ctx["_gui_live_lease_held"] = held
        try:
            if res_keys:
                config = _guard_verifier_leases(conn, config, run, task_keys + res_keys, now_fn)
            attempt_records, outcome_kind, pause_reason = verifiers.run_specialized_verifier(
                conn,
                config,
                run,
                ctx,
                spec,
                pick_candidate_fn=_pick_verifier_candidate,
                next_attempt_fn=store.next_attempt_number,
                now_fn=now_fn,
                **prepare_review(spec, ctx),
            )
        finally:
            ctx.pop("_gui_live_lease_held", None)
            ctx.pop("gui_live_foreground_lease_held", None)
            if res_keys:
                store.release_resource_keys(conn, run_id, [k for k in res_keys if k not in task_keys])

        if force_live_lease:
            ctx.pop("gui_live_lease_retry_role", None)
        if is_live and outcome_kind == "retry" and pause_reason == verifiers.gui.GUI_LIVE_LEASE_REQUIRED:
            if needs_lease:
                outcome_kind = "no_candidate"
            else:
                ctx["gui_live_lease_retry_role"] = spec["role"]
                return store.commit_step(
                    conn, run_id, next_state="VERIFYING", reason=pause_reason,
                    context=ctx, attempt_records=attempt_records, now=int(now_fn()),
                )
        results = ctx.get("verification_results") or {}
        if spec["role"] in results:
            results[spec["role"]] = stamp_verifier_result(ctx, results[spec["role"]])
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
            if outcome_kind == "retry" or attempt_records:
                return store.commit_step(
                    conn,
                    run_id,
                    next_state="VERIFYING",
                    reason="verifying_substep_retry",
                    context=ctx,
                    attempt_records=attempt_records,
                    now=end_now,
                )
            resets = _verifier_resets(ctx, [spec], end_now)
            if not resets and not spec.get("required", True):
                record_unavailable([spec])
                bind_work_item_evidence()
                return store.commit_step(conn, run_id, next_state="VERIFYING",
                                         reason="optional_verifiers_unavailable", context=ctx, now=end_now)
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
        # Re-enter verification to refresh pending routes after this attempt.
        return store.commit_step(conn, run_id, next_state="VERIFYING", reason="verifying_fallback_retry",
                                 context=ctx, attempt_records=attempt_records, now=end_now)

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


def _checks_ready_for_verifiers(ctx, preflight):
    commands = verification_commands(ctx["task_snapshot"])
    if "verification_policy" in ctx:
        plan = ctx.get("verification_plan")
        stage = plan.get("test_commands") if isinstance(plan, dict) else None
        if not isinstance(stage, list) or not all(isinstance(cmd, str) for cmd in stage):
            return False
        commands = list(dict.fromkeys([*commands, *stage]))
    if preflight.get("failures") or not _preflight_commands_passed(ctx, commands, preflight.get("results", [])):
        return False
    # Older policy snapshots did not record the rules. GATING resolves them
    # from the profile and reruns any checks without reusable scope evidence.
    return "invariant_rules" not in preflight or integrations.invariant_results_match(
        preflight["invariant_rules"], preflight.get("invariant_results"),
    )


def _preflight_commands_passed(ctx, commands, results):
    """Match the sequence actually scheduled, including repeated task commands."""
    if not isinstance(results, list) or len(results) != len(commands):
        return False
    strict = bool(ctx.get("strict_unittest_log"))
    return all(integrations.recorded_command_passed(cmd, row, strict_unittest_log=strict)
               for cmd, row in zip(commands, results))


def _block_malformed_gating_evidence(conn, run: dict, ctx: dict, now: int, errors: list[str]):
    """Reject malformed stored review evidence before GATING consumes it.

    Omitted optional fields remain valid legacy/unset data; any explicitly
    stored mapping/list field with a shape GATING cannot safely consume is a
    structured BLOCKED transition that preserves the original evidence and
    performs no gate work, commands, or model calls.
    """
    ctx["checkpoint_evidence_errors"] = errors
    ctx["pending_approval_step"] = None
    ctx["pending_spec_approval"] = None
    ctx["question"] = None
    ctx["paused_from_state"] = None
    return _commit_block_once(conn, run, reason=MALFORMED_EVIDENCE_PREFIX, ctx=ctx, now=now)


def _handle_gating(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    blocked = _block_malformed_checkpoint(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    evidence_errors = checkpoint_evidence_errors(ctx)
    if evidence_errors:
        return _block_malformed_gating_evidence(conn, run, ctx, now, evidence_errors)
    if ctx.get("delivery_generation"):
        try:
            trusted_review.verify_target(run, ctx)
            trusted_review.decision(config, run, ctx)
        except (ValueError, deliver.DeliverError, OSError, KeyError, TypeError, sqlite3.Error,
                store.StoreError, subprocess.SubprocessError) as exc:
            ctx["trusted_error"] = str(exc)[:300]
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="merge_recheck_required",
                                     context=ctx, now=now)
    task = ctx["task_snapshot"]
    write_paths, _ = lease_lists(task)
    attempt = store.next_attempt_number(conn, run_id, "gate")

    preflight = ctx.get("verification_preflight")
    if ctx.get("merge_candidate") and not merge_tests.matches(config, run, ctx):
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="stale_merge_test_evidence",
                                 context=ctx, now=now)
    legacy_mismatch = _legacy_fingerprint_changed(preflight, run["repo_root"], run["current_sha"])
    plan = ctx.get("verification_plan")
    recorded_profile = ctx.get("verification_repo_profile", {})
    if plan is not None or "verification_policy" in ctx or "verification_policy" in recorded_profile:
        if not isinstance(ctx.get("verification_policy"), dict) or not isinstance(plan, dict):
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="invalid_verification_plan",
                                     context=ctx, now=now)
        base_sha = _policy_base_sha(run, ctx)
        try:
            expected_plan = _verification_plan(
                ctx["verification_policy"], plan["stage"], plan["changed_paths"],
                ctx["explicit_verification_specs"], base_sha,
                merge_tree=(run["repo_root"], run["current_sha"]) if ctx.get("merge_candidate") else None,
            )
        except (KeyError, TypeError, ValueError, RunnerError):
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="invalid_verification_plan",
                                     context=ctx, now=now)
        recorded = preflight if isinstance(preflight, dict) else {}
        results = recorded.get("results")
        shaped = all(isinstance(recorded.get(key), list)
                     for key in ("results", "failures", "invariant_results", "warnings"))
        if recorded.get("failures") and not shaped:
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="invalid_verification_preflight",
                                     context=ctx, now=now)
        required_commands = list(dict.fromkeys([*verification_commands(task), *expected_plan["test_commands"]]))
        complete = (shaped and plan == expected_plan
                    and _preflight_commands_passed(ctx, required_commands, results)
                    and expected_plan["verification_specs"] == ctx.get("verification_specs")
                    and recorded.get("base_sha") == base_sha)
        if not recorded or (not recorded.get("failures") and (legacy_mismatch or not complete)):
            if ctx.get("delivery_generation"):
                return store.commit_step(conn, run_id, next_state="BLOCKED", reason="trusted_preflight_changed",
                                         context=ctx, now=now)
            # Rebuild the stage plan before trusting its tests or verifier results.
            for key in ("verification_preflight", "verification_preflight_invalidated",
                        "verification_results", "verifier_substeps", "work_item_role_checkouts"):
                ctx.pop(key, None)
            _invalidate_gui_verification_state(ctx)
            return store.commit_step(conn, run_id, next_state="VERIFYING",
                                     reason="policy_preflight_refresh_required", context=ctx, now=now)
    elif (preflight and not legacy_mismatch and not preflight["failures"]
          and not _preflight_commands_passed(ctx, verification_commands(task), preflight["results"])):
        return _block_malformed_gating_evidence(
            conn, run, ctx, now, [f"{MALFORMED_EVIDENCE_PREFIX}:verification_preflight:results:command_mismatch"],
        )

    failures = []
    gate_checks = {}
    warnings = []
    advisory_unverified = {}

    review_only = bool(ctx.get("review_only"))
    deliver_mode = bool(ctx.get("deliver_mode"))
    prepush_failures = ctx.pop("deliver_prepush_failures", None)
    if deliver_mode and prepush_failures:
        ctx["gate_summary"] = {
            "passed": False,
            "checks": {"deliver_prepush": "failed"},
            "failures": list(prepush_failures),
            "warnings": [],
            "advisory_unverified": {},
        }
        finished_at = int(now_fn())
        attempt_rec = store.AttemptRecord(
            step_name="gate",
            attempt=attempt,
            executor="omb-common",
            status="failed",
            exit_code=1,
            result_json=ctx["gate_summary"],
            started_at=now,
            finished_at=finished_at,
        )
        cur_sha = ctx.get("deliver_unpushed_fix_sha") or run["current_sha"]
        if delivery_owner.can_repair(run):
            ctx["fix_feedback"] = {"failures": list(prepush_failures)}
            return store.commit_step(
                conn,
                run_id,
                next_state="FIX_LOOP",
                reason="deliver_prepush_failed_scheduling_fix",
                context=ctx,
                current_sha=cur_sha,
                attempt_record=attempt_rec,
                now=finished_at,
            )
        if ctx.get("deliver_publish_status", True):
            try:
                ctx["deliver_publication"] = deliver.publish_gate_result(
                    config, config.state_dir, run, ctx, desired_state="failure",
                )
            except Exception as exc:
                ctx["deliver_publication"] = {"status": "publish_error", "error": str(exc)[:300]}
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

    # Supplemental controls never become official verification commands or failures.
    # When official preflight already failed, record both failures instead of
    # hiding the official failure behind a comparison-material block.
    stored_preflight = ctx.get("verification_preflight")
    preflight_failed = isinstance(stored_preflight, dict) and bool(stored_preflight.get("failures"))
    comparison_error: str | None = None
    try:
        merge_comparison.recheck(config, run)
    except RunnerError as exc:
        if not preflight_failed:
            return _record_merge_comparison_block(conn, config, run, ctx, now, str(exc))
        comparison_error = str(exc)
    if comparison_error is not None:
        failures.append({"gate": "merge_comparison", "reason": comparison_error})
        gate_checks["merge_comparison_error"] = comparison_error
    elif "merge_comparison" in ctx:
        gate_checks["merge_comparison"] = ctx["merge_comparison"]

    # 0. Check independent verifier results when verification specs are configured
    # 0. Check merge review version & independent verifier results when configured
    merge = ctx.get("merge_candidate")
    if merge and merge.get("merge_findings_version") != MERGE_FINDINGS_VERSION:
        failures.append({"gate": "verifying", "reason": "stale_merge_review"})
    specs = ctx.get("verification_specs") or []
    if specs:
        v_results = ctx.get("verification_results") or {}
        if (merge and not failures and not (ctx.get("verification_preflight") or {}).get("failures")
                and any(spec["role"] in v_results and not verification_result_current(_verified_scope(ctx), v_results[spec["role"]])
                        for spec in specs)):
            if ctx.get("delivery_generation"):
                return store.commit_step(conn, run_id, next_state="BLOCKED", reason="trusted_verifier_scope_changed",
                                         context=ctx, now=now)
            return store.commit_step(conn, run_id, next_state="VERIFYING", reason="verifier_scope_changed",
                                     context=ctx, now=now)
        v_summary = {}
        for spec in specs:
            role = spec["role"]
            vr = v_results.get(role)
            v_summary[role] = vr
            if vr is not None and vr.get("verdict") == "pass" and vr.get("unverified_items"):
                advisory_unverified[role] = list(vr["unverified_items"])
            if not spec.get("required", True):
                continue
            if merge and vr is not None and not verification_result_current(_verified_scope(ctx), vr):
                failures.append({"gate": "verifying", "role": role, "reason": "stale_verifier_scope"})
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
                                 ctx.get("verification_repo_profile") or {}, specs,
                                 **({"deliver_repo_root": ctx["canonical_repo_root"]} if deliver_mode else {}))
        if checks or ctx.get("merge_gui"):
            gate_checks["merge_gui"] = checks
            if checks != ctx.get("merge_gui") or any(c.get("verdict") != "pass" for c in checks.values()):
                failures.append({"gate": "merge_gui", "reason": "merge_gui_evidence_changed"})
    gate_checks["advisory_unverified"] = advisory_unverified

    # 1. Check repo status & enforce write_paths scope
    status_changes: list[dict] = []
    unexpected = []
    rc_st, st_out, err_st = integrations.repo_status(config, run["repo_root"])
    if rc_st != 0 or not st_out or st_out.get("status") != "ok":
        failures.append({"gate": "repo_status", "reason": "repo_status_failed", "detail": err_st[:300]})
        cur_sha = run["current_sha"]
    else:
        res_st = st_out["result"]
        cur_sha = res_st["head"]
        status_changes = list(res_st.get("changes", []))
        if (Path(run["repo_root"]) / ".git").exists():
            tracked = _policy_paths(run["repo_root"], "HEAD")
            if tracked is None:
                failures.append({"gate": "repo_status", "reason": "tracked_paths_unavailable"})
            else:
                known = {entry.get("path") for entry in status_changes}
                status_changes.extend({"path": path} for path in tracked if path not in known)
                if tracked:
                    res_st["dirty"] = True
        if ctx.get("spot_checks") and cur_sha != run["current_sha"]:
            failures.append({"gate": "repo_status", "reason": "spot_candidate_changed", "head": cur_sha})
        if not review_only and not deliver_mode:
            unexpected, scope_failure = _check_write_scope(
                run["repo_root"], run["base_sha"], cur_sha, write_paths, status_changes,
            )
            if scope_failure is not None:
                failures.append(scope_failure)
        gate_checks["repo_status"] = {"head": cur_sha, "dirty": res_st.get("dirty"), "unexpected_paths": unexpected}

    # 2. Check clean commit requirement & verify committed write_paths bytes match working tree
    profile = None
    profile_error: Exception | None = None
    try:
        repo = Path(run["repo_root"])
        vm = _vm_run_inputs(config, run)
        profile = repo_profile.load_run_profile(config, repo, ctx)
        spec_profile = spec_successors.guard_profile(config, repo, run, profile)
    except (ValueError, OSError) as exc:
        profile_error = exc
    else:
        _record_consumed_repo_profile(ctx, profile)
    task_verification_errors = verification_errors(task)
    commands = [] if task_verification_errors else verification_commands(task)
    if not any(f["gate"] in {"repo_status", "write_scope"} for f in failures):
        commit_commands = [*commands, *(ctx.get("verification_plan") or {}).get("test_commands", [])]
    else:
        commit_commands = []
    try:
        require_clean_commit = _requires_clean_commit(run, ctx, profile, commit_commands)
    except spot.Unavailable as exc:
        return _spot_interrupted(conn, run, ctx, exc, now_fn)
    dirty = bool(gate_checks.get("repo_status", {}).get("dirty"))
    if not review_only and not deliver_mode and not any(
        f["gate"] in {"repo_status", "write_scope"} for f in failures
    ):
        commit_checks, commit_failures = _check_candidate_commit(
            config, run, {**res_st, "changes": status_changes}, require_clean_commit,
        )
        gate_checks.update(commit_checks)
        failures.extend(commit_failures)

    # 3. Run verification commands declared in plan
    if (legacy_mismatch and "repo_status" in gate_checks
            and cur_sha == run["current_sha"] and not preflight.get("failures")):
        if ctx.get("verification_specs") or ctx.get("verification_roles") or ctx.get("verification_results"):
            for key in ("verification_preflight", "verification_preflight_invalidated",
                        "verification_results", "verifier_substeps", "work_item_role_checkouts"):
                ctx.pop(key, None)
            _invalidate_gui_verification_state(ctx)
            return store.commit_step(conn, run_id, next_state="VERIFYING",
                                     reason="policy_preflight_refresh_required", context=ctx, now=now)
        _invalidate_gui_verification_state(ctx)
        ctx.pop("verification_preflight", None)
        preflight = None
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
            failures.extend(failure for failure in preflight["failures"] if failure not in failures)
            if ctx.get("spot_checks") and not _spot_logs_match(verify_results):
                failures.append({"gate": "verification", "reason": "spot_preflight_log_changed"})
                verification_untrusted = True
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
        if task_verification_errors:
            verify_results = []
            gate_checks["verification_errors"] = task_verification_errors
            failures.append({
                "gate": "verification",
                "reason": MALFORMED_VERIFICATION_PREFIX,
                "errors": task_verification_errors,
            })
        elif not verification_untrusted and not (ctx.get("spot_checks") and any(
            f["gate"] in {"repo_status", "write_scope", "clean_commit", "verify_files"} for f in failures
        )):
            try:
                verify_results, command_failures = _run_plan_commands(
                    conn, config, run, ctx, commands, f"gate-attempt-{attempt}-verify", now_fn=now_fn,
                    reuse_spot_results=True,
                )
            except spot.Unavailable as exc:
                return _spot_interrupted(conn, run, ctx, exc, now_fn)
            failures.extend(command_failures)
    gate_checks["verification"] = verify_results
    if preflight_valid and "merge_tests" in preflight:
        gate_checks["merge_tests"] = preflight["merge_tests"]
    if review_only and ctx.get("review_verified_catalog_sha256") is None:
        ctx["review_verified_catalog_sha256"] = current_catalog_fp

    # 4. Run acceptance-check if acceptance plan is attached
    approved_plan_error = verifiers.gui._validate_approved_plan_origin(
        ctx, approval_path=ctx.get("acceptance_plan_path"),
        current_sha=cur_sha)
    if approved_plan_error:
        gate_checks["acceptance_check"] = {
            "error": f"gui_approved_plan_identity_invalid:{approved_plan_error}",
        }
        failures.append({
            "gate": "acceptance_check",
            "reason": "gui_approved_plan_identity_invalid",
            "detail": approved_plan_error,
        })
    elif ctx.get("acceptance_plan_path"):
        plan_before = _acceptance_plan_fingerprint(config, run, ctx, profile)
        ap, ar = ctx["acceptance_plan_path"], ctx.get("acceptance_results_path")
        if ar and any(
                spec.get("strategy") == "gui-external" and (not merge or not spec.get("required", True))
                for spec in specs):
            ac_out, error = verifiers.gui.check_external_gui_results(config, ap, ar, revision=cur_sha)
            rc_ac, err_ac = int(error is not None), error or ""
        else:
            rc_ac, ac_out, err_ac = integrations.acceptance_check(config, ap, ar)
        plan_after = _acceptance_plan_fingerprint(config, run, ctx, profile)
        if ctx.get("review_verified_acceptance_plan_sha256") is None:
            ctx["review_verified_acceptance_plan_sha256"] = plan_before
        if plan_before != current_plan_fp or plan_before != plan_after:
            failures.append({"gate": "verification", "reason": "policy_candidate_changed"})
        approved_plan_error = verifiers.gui._validate_approved_plan_origin(
            ctx, approval_path=ctx.get("acceptance_plan_path"),
            current_sha=cur_sha)
        if approved_plan_error:
            gate_checks["acceptance_check"] = {
                "error": f"gui_approved_plan_identity_invalid:{approved_plan_error}",
            }
            failures.append({
                "gate": "acceptance_check",
                "reason": "gui_approved_plan_identity_invalid",
                "detail": approved_plan_error,
            })
        else:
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
            for path in (entry.get("path"), entry.get("original_path")):
                if isinstance(path, str) and path:
                    touched_paths_set.add(path)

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
            # Planned writes can select extra checks, but do not prove companion changes.
            invariant_paths = sorted_touched if merge else [*sorted_touched, *write_paths]
            matched_invariants = repo_profile.match_invariant_rules(profile, invariant_paths, scope="gating")
        if verification_untrusted:
            invariant_results = []
        elif (
            preflight_valid
            and isinstance(preflight.get("invariant_results"), list)
            and isinstance(preflight.get("warnings"), list)
            and preflight.get("invariant_base_sha", preflight.get("base_sha")) == touched_base_sha
            and preflight.get("invariant_rules") == matched_invariants
            and preflight.get("missing_ledger") == (profile or {}).get("missing_ledger", "warn")
            and preflight.get("review_repo_profile_sha256") == review_cache.profile_sha256(profile)
        ):
            invariant_results = preflight["invariant_results"]
            if (not preflight["failures"]
                    and not integrations.invariant_results_match(matched_invariants, invariant_results)):
                error = f"{MALFORMED_EVIDENCE_PREFIX}:verification_preflight:invariant_results:command_mismatch"
                return _block_malformed_gating_evidence(conn, run, ctx, now, [error])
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
            try:
                branch_refs = [spec_profile.get("branch_base_ref")]
                if vm is not None and (profile or {}).get("protected_spec_paths"):
                    branch_refs.append(profile.get("branch_base_ref"))
                for branch_base_ref in dict.fromkeys(branch_refs):
                    if not isinstance(branch_base_ref, str) or not branch_base_ref.strip():
                        continue
                    ref = vm_context.base_ref(vm, branch_base_ref)
                    mb = repo_profile.resolve_merge_base(repo, ref, cur_sha or "HEAD", strict=vm is not None)
                    if mb and mb not in spec_diff_bases:
                        spec_diff_bases.append(mb)
                    elif not mb and vm is not None:
                        raise ValueError("unverifiable_vm_protected_base")
                modified_existing_set = set()
                for base_rev in spec_diff_bases:
                    if vm is not None:
                        modified_existing_set.update(spec_successors.modified_paths(repo, base_rev))
                    else:
                        modified_existing_set.update(_git_modified_or_deleted_paths(repo, base_rev))
            except (ValueError, OSError) as exc:
                modified_existing_set = set()
                failures.append({"gate": "protected_spec_paths", "reason": "unverifiable_spec_comparison",
                                 "error": str(exc)})
            modified_protected_specs = repo_profile.match_protected_spec_paths(
                spec_profile, sorted(modified_existing_set)
            )
            if modified_protected_specs:
                # A clean checkout can differ from its blobs after EOL conversion.
                # Bind approval to the same bytes as verify-push. Uncommitted
                # changes still need their own worktree fingerprint.
                clean = gate_checks.get("repo_status", {}).get("dirty") is False
                spec_fingerprint = _compute_spec_change_fingerprint(
                    run["repo_root"], modified_protected_specs, commit_sha=cur_sha if clean else None,
                )
                spec_approved = _has_valid_spec_change_approval(
                    run,
                    spec_paths=modified_protected_specs,
                    fingerprint=spec_fingerprint,
                    sha=cur_sha,
                )
                identity = ctx.get("merge_candidate") or {}
                if (not spec_approved and deliver_mode and identity.get("head_sha")
                        and identity.get("candidate_sha") == cur_sha):
                    spec_approved = _has_valid_spec_change_approval(
                        run, spec_paths=modified_protected_specs, fingerprint=spec_fingerprint,
                        sha=identity["head_sha"])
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
    if merge and not prepush_failures and not _check_merge_checkout(run["repo_root"], merge["candidate_sha"]):
        failures.append({"gate": "merge", "reason": "merge_candidate_changed"})
    needs_spec_approval = (not failures) and bool(modified_protected_specs) and (not spec_approved)
    cp_check = None
    needs_cp_approval = False
    if deliver_mode and not failures and not needs_spec_approval and not prepush_failures:
        repair = ctx.get("deliver_repair_scope") or {}
        same_repair = (repair.get("head") == (merge or {}).get("head_sha")
                       and repair.get("base") == run["base_sha"] and repair.get("previous"))
        cp_check = deliver.check_control_plane_changes(
            Path(run["repo_root"]),
            repair["previous"] if same_repair else run["base_sha"],
            cur_sha,
            [] if same_repair else ctx.get("initial_pr_changed_paths") or [],
            ctx.get("control_plane_approval"),
            equivalent_shas=((merge or {}).get("head_sha"),),
        )
        if cp_check["requires_approval"]:
            needs_cp_approval = True
            gate_checks["control_plane_paths"] = cp_check

    ctx["gate_summary"] = {
        "passed": (not failures) and (not needs_spec_approval) and (not needs_cp_approval),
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
        status="paused" if (needs_spec_approval or needs_cp_approval) else ("ok" if not failures else "failed"),
        exit_code=0 if not failures else 1,
        result_json=ctx["gate_summary"],
        started_at=now,
        finished_at=finished_at,
    )

    if ctx.get("delivery_generation"):
        remote = ctx["trusted_result"]["gate_summary"]
        if (gate_checks.get("verification") != remote["checks"].get("verification")
                or failures != remote["failures"]):
            ctx["trusted_error"] = "local and trusted gates disagree"
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="merge_recheck_required",
                                     context=ctx, attempt_record=attempt_rec, now=finished_at)
        try:
            if delivery_recheck.assess(config, run, ctx):
                return store.commit_step(conn, run_id, next_state="PAUSED_APPROVAL",
                                         reason=delivery_recheck.REASON, pause_reason=delivery_recheck.REASON,
                                         context=ctx, attempt_record=attempt_rec, now=finished_at)
        except (KeyError, TypeError, OSError, ValueError, sqlite3.Error, store.StoreError) as exc:
            ctx["trusted_error"] = str(exc)[:300]
            return store.commit_step(conn, run_id, next_state="BLOCKED", reason="preflight_not_repairable",
                                     context=ctx, attempt_record=attempt_rec, now=finished_at)
    if needs_cp_approval and cp_check is not None:
        paths_text = ", ".join(cp_check["paths"])
        ctx["pending_approval_step"] = "GATING"
        ctx["pending_control_plane_approval"] = {
            "paths": cp_check["paths"],
            "fingerprint": cp_check["fingerprint"],
            "sha": cur_sha,
        }
        ctx["question"] = (
            f"Control-plane file(s) were modified outside the initial PR diff: {paths_text}. "
            f"Review and run `omb-runner approve --run-id {run_id} --run-now` to approve."
        )
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL",
            reason="control_plane_change_requires_approval",
            context=ctx,
            current_sha=cur_sha,
            pause_reason="control_plane_change_requires_approval",
            attempt_record=attempt_rec,
            now=finished_at,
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

    if not failures and merge:
        proposed_run = dict(run)
        proposed_run["state"] = "DONE"
        proposed_run["current_sha"] = cur_sha
        proposed_run["context"] = ctx
        try:
            merge_comparison.recheck(config, proposed_run, repo_root=run["repo_root"])
            # Rebuilding a combined tree and checking logs may take time.
            if not _check_merge_checkout(run["repo_root"], merge["candidate_sha"]):
                raise RunnerError("policy_candidate_changed")
        except RunnerError as exc:
            reason = str(exc)
            # Keep the previous checkpoint summary; never persist a passing
            # summary alongside a rejected completion.
            ctx["gate_summary"] = (run.get("context") or {}).get("gate_summary")
            if reason in ("invalid_merge_comparison", "stale_merge_comparison"):
                # Commit the first recheck failure directly so a restore before
                # exception handling cannot drop merge_comparison_block.
                return _record_merge_comparison_block(conn, config, run, ctx, now, reason)
            preserve_exhausted_deep_reviews(
                config, run, ctx, list(ctx.get("verification_specs") or []), reason=reason,
            )
            ctx["pending_approval_step"] = None
            ctx["pending_spec_approval"] = None
            ctx["question"] = None
            ctx["paused_from_state"] = None
            return _commit_block_once(conn, run, reason=reason, ctx=ctx, now=now)

    if not failures:
        ctx["pending_spec_approval"] = None
        ctx["pending_control_plane_approval"] = None
        if deliver_mode:
            return store.commit_step(
                conn,
                run_id,
                next_state="DELIVER_PUBLISH",
                reason="all_gates_passed_entering_publish",
                context=ctx,
                current_sha=cur_sha,
                attempt_record=attempt_rec,
                now=finished_at,
            )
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

    if delivery_owner.can_repair(run):
        ctx["fix_feedback"] = trusted_review.repair_feedback(ctx)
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

    if deliver_mode and ctx.get("trusted_outcome") != "repair_only" and ctx.get("deliver_publish_status", True):
        try:
            ctx["deliver_publication"] = deliver.publish_gate_result(
                config, config.state_dir, run, ctx, desired_state="failure",
            )
        except pr_ownership.OwnershipError:
            raise
        except Exception as exc:
            ctx["deliver_publication"] = {"status": "publish_error", "error": str(exc)[:300]}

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


def _reset_verifier_round(ctx):
    for key in ("verifier_exclusions", "verifier_timeout_fallbacks", "verifier_transient_retries",
                "pending_verifier_timeouts", "work_item_role_checkouts", "work_item_verified_checkout"):
        ctx.pop(key, None)
    ctx["verification_results"] = {}
    ctx["verifier_substeps"] = {}


def _handle_fix_loop(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    ctx = dict(run["context"])
    blocked = _block_malformed_checkpoint(conn, config, run, ctx, now)
    if blocked is not None:
        return blocked
    verifiers.gui.restore_fix_loop_plan_source(
        ctx, current_sha=run.get("current_sha"))
    ctx.pop("gui_approval_input_plan_path", None)
    if ctx.get("trusted_outcome") == "repair_only" and "repair_only" in ctx:
        # Keep the exact outstanding checks and source revision across verifier resets.
        ctx.setdefault("repair_only_history", []).append(ctx.pop("repair_only"))
    ctx["active_candidate_idx"] = 0
    ctx.pop("timeout_fallbacks", None)
    _reset_verifier_round(ctx)
    ctx.pop("exhausted_workers", None)
    ctx.pop("transient_retries", None)
    if ctx.get("verifier_selections"):
        reviewers = {}
        for attempt in reversed(store.list_step_attempts(conn, run["run_id"])):
            parts = attempt["step_name"].split(":")
            if parts[0] == "exec":
                break
            if parts[0] != "verify" or len(parts) < 2 or attempt["status"] != "ok":
                continue
            role = parts[1]
            response = ctx["verifier_selections"].get(role, {})
            step = parts[-1] if parts[-1] in response.get("substeps", {}) else "default"
            for candidate in response.get("candidates", []):
                if (candidate["id"] == attempt["profile_id"] and not candidate.get("fallback_only")
                        and all(candidate.get(k) == attempt.get(k) for k in ("model", "executor", "quota_group"))):
                    reviewers.setdefault(role, {}).setdefault(step, dict(candidate))
                    break
        ctx["previous_reviewers"] = reviewers
    _invalidate_gui_verification_state(ctx)
    ctx.pop("spot_approval", None)
    ctx.pop("pending_spot", None)
    ctx.pop("spot_gate_checks", None)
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
    routing = ctx["fix_routing"][-1]
    if routing["action"] == "keep_session":
        ctx["retry_worker"] = routing["profile"]
    commit_kwargs: dict = {}
    if ctx.get("deliver_mode"):
        head_sha = (
            ctx.get("deliver_unpushed_fix_sha")
            or ctx.get("deliver_current_head_sha")
            or (ctx.get("merge_candidate") or {}).get("head_sha")
        )
        try:
            branch_rw = deliver.ensure_branch_worktree(
                config.state_dir, run["run_id"], Path(ctx["deliver_objects_dir"]), head_sha,
            )
        except (deliver.DeliverError, OSError, ValueError, subprocess.SubprocessError) as exc:
            ctx["deliver_error"] = str(exc)[:400]
            return store.commit_step(conn, run["run_id"], next_state="BLOCKED", reason="repair_checkout_failed",
                                     context=ctx, now=now)
        ctx["deliver_branch_created"] = True
        ctx["deliver_branch_worktree"] = str(branch_rw)
        feedback = dict(ctx.get("fix_feedback") or {})
        reviews_root = (config.state_dir / "deliver" / run["run_id"] / "reviews").resolve()
        for spec in ctx.get("verification_specs", []):
            if spec.get("strategy") != "code-review-deep":
                continue
            report_file = verifiers.report_directory(_run_dir(config, run["run_id"]), run, spec) / "code-review-deep.md"
            matched_failure = next(
                (f for f in feedback.get("failures", []) if f.get("role") == spec["role"]),
                None,
            )
            chosen_report = None
            if (report_file.is_file() and report_file.resolve() == report_file and matched_failure
                    and str(report_file) in (matched_failure.get("evidence") or [])):
                chosen_report = report_file
            elif matched_failure:
                for ev in matched_failure.get("evidence") or []:
                    if not isinstance(ev, str) or Path(ev).name != "code-review-deep.md":
                        continue
                    cand_report = Path(ev)
                    if (cand_report.is_file() and not cand_report.is_symlink()
                            and cand_report.resolve() == cand_report
                            and reviews_root in cand_report.parents):
                        chosen_report = cand_report
                        break
            if chosen_report is not None:
                feedback["code_review_report_path"] = str(chosen_report)
                with chosen_report.open(encoding="utf-8", errors="replace") as report:
                    feedback["code_review_report_excerpt"] = report.read(4000)
        if ctx.get("deliver_pending_base_merge_sha"):
            feedback["merge_base_instruction"] = (
                f"Merge base commit {ctx['deliver_pending_base_merge_sha']} into HEAD cleanly "
                f"(using `git merge`, never rebase or force-push), resolve conflicts, and commit."
            )
        ctx["fix_feedback"] = feedback
        commit_kwargs["repo_root"] = str(branch_rw)
        commit_kwargs["current_sha"] = head_sha
    return store.commit_step(
        conn,
        run["run_id"],
        next_state="EXECUTING",
        reason=reason,
        context=ctx,
        retry_count=retry_count,
        now=now,
        **commit_kwargs,
    )


def _handle_deliver_push(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    """A resumed approval must pass every remaining guard and command before push."""
    now, run_id, ctx = int(now_fn()), run["run_id"], dict(run["context"])
    if ctx.get("delivery_generation"):
        # A previously approved checkpoint must repeat the complete plan
        # under its registered owner before any transmission.
        return store.commit_step(conn, run_id, next_state="DELIVER_PREPUSH",
                                 reason="legacy_prepush_recheck", context=ctx, now=now)
    try:
        previous = (run["base_sha"] if ctx.get("deliver_pending_base_merge_sha")
                    else ctx["deliver_current_head_sha"])
        with _ensure_local_run_slot(config):
            result = deliver.finalize_and_push_fix(conn, config, run, ctx)
    except deliver.PushUncertain as exc:
        ctx["deliver_repair_scope"] = {"base": run["base_sha"], "previous": previous, "head": exc.sha}
        return _pause_uncertain_push(conn, run_id, ctx, "DELIVER_PUSH", exc, now, int(now_fn()))
    except (deliver.DeliverError, ValueError, OSError, subprocess.SubprocessError) as exc:
        ctx["deliver_error"] = str(exc)[:400]
        return store.commit_step(conn, run_id, next_state="BLOCKED", reason="deliver_push_error",
                                 context=ctx, now=int(now_fn()))
    status = result["status"]
    new_head = result.get("new_head_sha") or run["current_sha"]
    ctx.pop("deliver_pending_push_sha", None)
    pause = None
    if status == "pushed":
        state, reason = "DELIVER_SYNC", "deliver_fix_pushed"
        ctx["deliver_repair_scope"] = {"base": run["base_sha"], "previous": previous, "head": new_head}
        ctx["deliver_current_head_sha"] = new_head
        for key in ("deliver_unpushed_fix_sha", "deliver_pending_base_merge_sha",
                    "verification_preflight", "verification_preflight_invalidated"):
            ctx.pop(key, None)
    elif status == "needs_approval":
        state, reason = "PAUSED_APPROVAL", result["pause_reason"]
        pause = reason
        ctx["pending_approval_step"] = "DELIVER_PUSH"
        ctx["deliver_pending_push_sha"] = new_head
        which = "control_plane" if result["kind"] == "control_plane" else "spec"
        ctx[f"pending_{which}_approval"] = {
            "paths": result["paths"], "fingerprint": result["fingerprint"], "sha": new_head,
        }
        ctx["question"] = (f"Review {which} changes at {new_head}: {', '.join(result['paths'])}. "
                           f"Use `omb-runner approve --run-id {run_id} --run-now` to continue checks.")
    else:
        state, reason = "GATING", "deliver_prepush_failed"
        if result.get("new_head_sha") and new_head != ctx["deliver_current_head_sha"]:
            ctx["deliver_unpushed_fix_sha"] = new_head
        ctx["deliver_prepush_failures"] = result["failures"]
    finished = int(now_fn())
    record = store.AttemptRecord(
        step_name="deliver_push", attempt=store.next_attempt_number(conn, run_id, "deliver_push"),
        executor="omb-runner", status="paused" if pause else "ok" if status == "pushed" else "failed",
        exit_code=0 if status == "pushed" else 1, result_json=result, started_at=now, finished_at=finished,
    )
    return store.commit_step(conn, run_id, next_state=state, reason=reason, pause_reason=pause, context=ctx,
                             current_sha=new_head, attempt_record=record, now=finished)


def _pause_uncertain_push(conn, run_id, ctx, step, exc, started, finished):
    ctx["deliver_pending_push_sha"] = exc.sha
    ctx["pending_approval_step"] = step
    ctx["question"] = str(exc)
    name = step.lower()
    record = store.AttemptRecord(
        step_name=name, attempt=store.next_attempt_number(conn, run_id, name),
        executor="omb-runner", status="paused", exit_code=1,
        result_json={"reason": "push_uncertain", "sha": exc.sha}, started_at=started, finished_at=finished,
    )
    return store.commit_step(conn, run_id, next_state="PAUSED_APPROVAL", reason="push_uncertain",
                             pause_reason="push_uncertain", context=ctx, attempt_record=record, now=finished)


def _handle_deliver_sync(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    attempt = store.next_attempt_number(conn, run_id, "deliver_sync")

    if ctx.get("reviewed_repair"):
        from . import reviewed_repair
        return reviewed_repair.enter(conn, config, run, now)
    if ctx.get("prepush_supplement"):
        from . import delivery_supplement
        return delivery_supplement.enter(conn, config, run, now)

    def checkpoint_base_sync(intent, confirmed_head):
        if intent is None:
            ctx.pop("deliver_base_sync", None)
        else:
            ctx["deliver_base_sync"] = intent
        if confirmed_head is not None:
            ctx["deliver_current_head_sha"] = confirmed_head
            ctx.pop("deliver_pending_push_sha", None)
        store.record_deliver_base_sync(conn, run_id, ctx)

    try:
        expected = delivery_recheck.sync_target(conn, config, run) if ctx.get("delivery_generation") else None
        sync_res = deliver.sync_candidate(
            config, config.state_dir, run_id, managed=bool(ctx.get("delivery_generation")), expected_recheck=expected,
            pr=int(ctx["deliver_pr"]),
            repository=str(ctx["deliver_repository"]),
            owner=str(ctx["deliver_owner"]),
            origin_url=str(ctx["deliver_origin_url"]),
            base_ref=str(ctx.get("deliver_base_ref") or "main"),
            no_fix=bool(ctx.get("deliver_no_fix")),
            authorized=bool(run["authorized"]),
            expected_ref=ctx["deliver_head_ref"],
            expected_head=ctx["deliver_current_head_sha"],
            pending_sync=ctx.get("deliver_base_sync"),
            checkpoint_sync=checkpoint_base_sync,
            expected_base=run["base_sha"] if ctx.get("deliver_no_fix") or not ctx.get("max_base_resyncs") else None,
        )
    except deliver.PushUncertain as exc:
        return _pause_uncertain_push(conn, run_id, ctx, "DELIVER_SYNC", exc, now, int(now_fn()))
    except (deliver.DeliverError, ValueError, OSError, subprocess.SubprocessError) as exc:
        finished = int(now_fn())
        ctx["deliver_error"] = str(exc)[:400]
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED",
            reason="deliver_sync_error",
            context=ctx,
            attempt_record=store.AttemptRecord(
                step_name="deliver_sync", attempt=attempt, executor="omb-runner",
                status="blocked", exit_code=1, result_json={"error": str(exc)[:500]},
                started_at=now, finished_at=finished,
            ),
            now=finished,
        )

    finished = int(now_fn())
    status = sync_res["status"]
    if status == "prepush":
        if sync_res["head_ref"] != ctx["deliver_head_ref"] or sync_res["head_sha"] != ctx["deliver_current_head_sha"]:
            raise pr_ownership.OwnershipError("PR branch changed while preparing sync")
        ctx.pop("deliver_base_sync", None)
        ctx.pop("prepush_receipt", None)
        ctx.update(deliver_pending_push_sha=sync_res["new_head_sha"], deliver_sync_proposal=True,
                   deliver_branch_created=True,
                   deliver_branch_worktree=sync_res["branch_worktree"], deliver_objects_dir=sync_res["objects_dir"],
                   verification_policy=sync_res["policy"], verification_repo_profile=sync_res["profile"])
        return store.commit_step(conn, run_id, next_state="DELIVER_PREPUSH", reason="deliver_sync_ready",
                                 current_sha=sync_res["new_head_sha"], base_sha=sync_res["base_sha"],
                                 repo_root=sync_res["branch_worktree"], context=ctx, now=finished)
    if status == "ready":
        if ctx.get("delivery_generation"):
            trusted_review.clear(ctx)
            ctx["deliver_branch_created"] = Path(sync_res["branch_worktree"]).is_dir()
        cand = sync_res["candidate"]
        _reset_verifier_round(ctx)
        for key in ("gate_summary", "deliver_pending_push_sha", "deliver_publication",
                    "verifier_selections", "verification_plan_error"):
            ctx.pop(key, None)
        ctx["verification_policy"] = sync_res["policy"]
        ctx["verification_repo_profile"] = sync_res["profile"]
        ctx["verification_plan"] = sync_res["verification_plan"]
        ctx["verification_specs"] = sync_res["verification_plan"]["verification_specs"]
        ctx["verification_roles"] = [spec["role"] for spec in ctx["verification_specs"]]
        ctx["review_base_sha"] = cand.base
        ctx["deliver_current_head_sha"] = cand.head
        ctx["deliver_objects_dir"] = sync_res["objects_dir"]
        ctx["deliver_branch_worktree"] = sync_res["branch_worktree"]
        ctx["deliver_candidate_worktree"] = sync_res["candidate_worktree"]
        ctx.pop("deliver_unpushed_fix_sha", None)
        ctx.pop("deliver_pending_base_merge_sha", None)
        ctx.pop("verification_preflight", None)
        ctx.pop("verification_preflight_invalidated", None)
        merge_identity = {
            "base_sha": cand.base,
            "head_sha": cand.head,
            "candidate_sha": cand.merge,
            "merge_findings_version": MERGE_FINDINGS_VERSION,
            "policy_sha256": sync_res["policy_sha256"],
            "policy_version": ctx["verification_policy"]["version"],
        }
        checks = merge_gui.check(
            conn, config, sync_res["candidate_worktree"], merge_identity, sync_res["profile"], ctx["verification_specs"],
            deliver_repo_root=ctx["canonical_repo_root"],
        )
        if checks:
            ctx["merge_gui"] = checks
            merge_identity["gui_sha256"] = integrations.canonical_digest(checks)
        else:
            ctx.pop("merge_gui", None)
        ctx.pop("merge_comparison", None)
        if not ctx.get("delivery_generation"):
            try:
                comparison = merge_comparison.load(
                    config, sync_res["candidate_worktree"], merge_identity, ctx["verification_plan"],
                )
            except RunnerError as exc:
                return store.commit_step(conn, run_id, next_state="BLOCKED", reason=str(exc), context=ctx, now=finished)
            if comparison:
                ctx["merge_comparison"] = comparison
                merge_identity["comparison_sha256"] = integrations.canonical_digest(comparison)
        ctx["merge_candidate"] = merge_identity
        gui_blocked = any(check.get("verdict") != "pass" for check in checks.values())
        if gui_blocked:
            ctx["gate_summary"] = {"passed": False, "checks": {"merge_gui": checks}, "failures": [
                {"gate": "merge_gui", "role": role, **check} for role, check in checks.items()
                if check.get("verdict") != "pass"
            ]}
        return store.commit_step(
            conn,
            run_id,
            next_state="BLOCKED" if gui_blocked else "VERIFYING",
            reason="merge_gui_required" if gui_blocked else "deliver_candidate_synced",
            context=ctx,
            repo_root=sync_res["candidate_worktree"],
            base_sha=cand.base,
            current_sha=cand.merge,
            attempt_record=store.AttemptRecord(
                step_name="deliver_sync", attempt=attempt, executor="omb-runner",
                status="ok", exit_code=0,
                result_json={"base_sha": cand.base, "head_sha": cand.head, "candidate_sha": cand.merge},
                started_at=now, finished_at=finished,
            ),
            now=finished,
        )

    if status == "merge_conflict" and delivery_owner.can_repair(run) and not ctx.get("deliver_no_fix"):
        ctx.pop("merge_candidate", None)
        ctx["review_base_sha"] = sync_res["base_sha"]
        ctx["verification_policy"] = sync_res["policy"]
        ctx["verification_repo_profile"] = sync_res["profile"]
        ctx["deliver_current_head_sha"] = sync_res["head_sha"]
        ctx["deliver_branch_worktree"] = sync_res["branch_worktree"]
        ctx["deliver_pending_base_merge_sha"] = sync_res["base_sha"]
        ctx["fix_feedback"] = {
            "failures": [{
                "gate": "deliver_sync",
                "reason": "merge_conflict_with_base",
                "base_sha": sync_res["base_sha"],
                "head_sha": sync_res["head_sha"],
                "detail": sync_res.get("detail", ""),
            }],
        }
        return store.commit_step(
            conn,
            run_id,
            next_state="FIX_LOOP",
            reason="deliver_base_merge_conflict_scheduling_fix",
            context=ctx,
            repo_root=sync_res["branch_worktree"],
            base_sha=sync_res["base_sha"],
            current_sha=sync_res["head_sha"],
            attempt_record=store.AttemptRecord(
                step_name="deliver_sync", attempt=attempt, executor="omb-runner",
                status="failed", exit_code=1, result_json={"reason": "merge_conflict_with_base"},
                started_at=now, finished_at=finished,
            ),
            now=finished,
        )

    return store.commit_step(
        conn,
        run_id,
        next_state="BLOCKED",
        reason=sync_res.get("reason") or "deliver_sync_blocked",
        context=ctx,
        attempt_record=store.AttemptRecord(
            step_name="deliver_sync", attempt=attempt, executor="omb-runner",
            status="blocked", exit_code=1, result_json={"reason": sync_res.get("reason")},
            started_at=now, finished_at=finished,
        ),
        now=finished,
    )


def _resync_deliver_base(conn, run_id, ctx, result, now, *, attempt=None):
    resyncs = int(ctx.get("base_resync_count", 0))
    allowed = resyncs < int(ctx.get("max_base_resyncs", 2)) and not ctx.get("deliver_no_fix")
    if allowed:
        ctx["base_resync_count"] = resyncs + 1
        if attempt:
            attempt = replace(attempt, status="ok", exit_code=0, result_json={**result, "action": "resync_base"})
    return store.commit_step(
        conn, run_id, next_state="DELIVER_SYNC" if allowed else "BLOCKED",
        reason="base_advanced_resync" if allowed else "base_moved_during_verification",
        context=ctx, attempt_record=attempt, now=now,
    )


def _handle_deliver_publish(conn, config: RunnerConfig, run: dict, now_fn) -> dict:
    now = int(now_fn())
    run_id = run["run_id"]
    ctx = dict(run["context"])
    ctx.pop("deliver_error", None)
    attempt = store.next_attempt_number(conn, run_id, "deliver_publish")
    try:
        checks = merge_gui.check(conn, config, run["repo_root"], ctx["merge_candidate"],
                                 ctx["verification_repo_profile"], ctx["verification_specs"],
                                 deliver_repo_root=ctx["canonical_repo_root"])
        if checks != ctx.get("merge_gui", {}):
            raise deliver.DeliverError("merge_gui_evidence_changed")
        if ctx.get("delivery_generation"):
            from . import incomplete_review
            incomplete_review.before_publish(conn, config, run, ctx)
        merge_comparison.recheck(config, dict(run, state="DONE", context=ctx))
        pub_res = deliver.publish_gate_result(
            config, config.state_dir, run, ctx, desired_state="success",
        )
    except (deliver.DeliverError, RunnerError, ValueError, OSError, subprocess.SubprocessError) as exc:
        finished = int(now_fn())
        ctx["deliver_error"] = str(exc)[:400]
        uncertain = isinstance(exc, (deliver.GitHubTransportError, subprocess.TimeoutExpired))
        if uncertain:
            ctx["pending_approval_step"] = "DELIVER_PUBLISH"
            ctx["question"] = "Check GitHub for partial publication or a completed merge before retrying publication."
        return store.commit_step(
            conn,
            run_id,
            next_state="PAUSED_APPROVAL" if uncertain else "BLOCKED",
            pause_reason="publication_uncertain" if uncertain else None,
            reason="deliver_publish_error",
            context=ctx,
            attempt_record=store.AttemptRecord(
                step_name="deliver_publish", attempt=attempt, executor="omb-runner",
                status="paused" if uncertain else "blocked", exit_code=1, result_json={"error": str(exc)[:500]},
                started_at=now, finished_at=finished,
            ),
            now=finished,
        )

    finished = int(now_fn())
    status = pub_res["status"]
    if status == "resync_base":
        return _resync_deliver_base(conn, run_id, ctx, pub_res, finished, attempt=store.AttemptRecord(
            step_name="deliver_publish", attempt=attempt, executor="omb-runner",
            status="blocked", exit_code=1, result_json=pub_res, started_at=now, finished_at=finished,
        ))

    if status == "published":
        ctx["deliver_publication"] = pub_res
        return store.commit_step(
            conn,
            run_id,
            next_state="DONE",
            reason="deliver_published_and_merged" if pub_res.get("merged") else "deliver_published",
            context=ctx,
            attempt_record=store.AttemptRecord(
                step_name="deliver_publish", attempt=attempt, executor="omb-runner",
                status="ok", exit_code=0, result_json=pub_res,
                started_at=now, finished_at=finished,
            ),
            now=finished,
        )

    reason = pub_res.get("reason") or "deliver_publish_blocked"
    ctx["deliver_error"] = reason
    ctx["deliver_publication"] = pub_res
    return store.commit_step(
        conn,
        run_id,
        next_state="BLOCKED",
        reason=reason,
        context=ctx,
        attempt_record=store.AttemptRecord(
            step_name="deliver_publish", attempt=attempt, executor="omb-runner",
            status="blocked", exit_code=1, result_json=pub_res,
            started_at=now, finished_at=finished,
        ),
        now=finished,
    )


HANDLERS = {
    "INIT": _handle_init,
    "PLAN_VALIDATED": _handle_plan_validated,
    "MODEL_SELECTED": _handle_model_selected,
    "DELIVER_SYNC": _handle_deliver_sync,
    "DELIVER_PUSH": _handle_deliver_push,
    "DELIVER_PREPUSH": delivery_prepush.advance,
    "EXECUTING": _handle_executing,
    "VERIFYING": _handle_verifying,
    "GATING": _handle_gating,
    "DELIVER_PUBLISH": _handle_deliver_publish,
    "FIX_LOOP": _handle_fix_loop,
}


_VM_MACHINERY_ROOT_FILE = VM_MACHINERY_ROOT_FILE
_VM_AUTOSTOP_BIN = Path("/usr/local/sbin/omb-idle-autostop")


def _vm_state_dir(config):
    # Gate strictly on VM autostop configuration so ordinary Linux hosts and
    # explicit --state-dir isolation never leak locks outside the chosen
    # state dir, and alternate/test checkouts never shadow the installed
    # service's state dir. All env, persisted-file, and default-root rules
    # live in machinery_root.resolve_vm_state_dir (shared with
    # vm-idle-autostop.py).
    if not Path("/proc/sys/kernel/random/boot_id").is_file():
        return None
    if not os.environ.get("OMB_REMOTE_MACHINERY_ROOT"):
        autostop = _VM_AUTOSTOP_BIN
        if not (autostop.is_file() and not autostop.is_symlink()):
            return None
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        pw_dir = None
    try:
        return resolve_vm_state_dir(
            home_dir=pw_dir or None,
            persisted_file=_VM_MACHINERY_ROOT_FILE,
        )
    except InvalidMachineryRootError as exc:
        raise RunnerError(str(exc)) from exc


@contextmanager
def _run_admission(config: RunnerConfig):
    with ExitStack() as stack:
        vm = _vm_state_dir(config)
        if vm is not None and vm.resolve() != config.state_dir.resolve():
            stack.enter_context(_admission_lock(vm))
        stack.enter_context(_admission_lock(config.state_dir))
        yield


def _ensure_locks_dir(state_dir) -> Path:
    """Single symlink-safe locks-dir helper (shared owner: state_locks)."""
    return ensure_locks_dir(state_dir)


@contextmanager
def _admission_lock(state_dir):
    fd = open_admission_lock(state_dir)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        if admission_shutdown_pending(fd):
            raise RunnerError("vm_shutdown_pending")
        yield
    finally:
        os.close(fd)


_LOCAL_RUN_SLOT_HELD: ContextVar[bool] = ContextVar("omb_local_run_slot_held", default=False)
_VM_COORDINATOR_SLOT_HELD: ContextVar[bool] = ContextVar("omb_vm_coordinator_slot_held", default=False)
_VM_COORDINATOR_SLOTS = 8


def _open_run_slot_lock(locks_dir: Path, idx: int, *, prefix: str = "run-slot") -> int:
    lock_path = locks_dir / f"{prefix}-{idx}.lock"
    return open_lock_file(lock_path)


@contextmanager
def _acquire_run_slot_lock(config: RunnerConfig, ticket=None):
    """Acquire a global OS flock slot under <state_dir>/locks/run-slot-{idx}.lock."""
    slots = config.max_concurrent_runs
    if slots < 1:
        raise ValueError(f"max_concurrent_runs must be a positive integer >= 1, got {slots!r}")
    lock_state_dir = config.state_dir
    admission = nullcontext()
    if os.environ.get("OMB_VM_CAPACITY") == "1":
        # The dedicated VM's idle timer and local runners observe this flock
        # directory. Keep job databases and evidence in their own state dirs.
        host = Path.home() / "Developer/agent_machinery/runner/state"
        if host.is_dir() and not host.is_symlink():
            lock_state_dir = host
            admission = idle_shutdown_admission(host)
    with admission, _run_slot_lock(_ensure_locks_dir(lock_state_dir), slots, ticket):
        token = _LOCAL_RUN_SLOT_HELD.set(True)
        try:
            yield
        finally:
            _LOCAL_RUN_SLOT_HELD.reset(token)


@contextmanager
def _acquire_vm_coordinator_slot_lock(config: RunnerConfig, ticket=None):
    """Acquire a lightweight host coordinator slot separate from heavy local run-slot locks."""
    slots = max(config.max_concurrent_runs, _VM_COORDINATOR_SLOTS)
    with _run_slot_lock(_ensure_locks_dir(config.state_dir), slots, ticket, prefix="vm-deliver-slot"):
        token = _VM_COORDINATOR_SLOT_HELD.set(True)
        try:
            yield
        finally:
            _VM_COORDINATOR_SLOT_HELD.reset(token)


@contextmanager
def _ensure_local_run_slot(config: RunnerConfig):
    """Acquire the heavy local run-slot if a VM-coordinator run falls back to local execution."""
    if _LOCAL_RUN_SLOT_HELD.get() or not _VM_COORDINATOR_SLOT_HELD.get():
        yield
        return
    with _acquire_run_slot_lock(config):
        yield


@contextmanager
def _run_slot_lock(locks_dir, slots, ticket, *, prefix: str = "run-slot"):

    if slots == 1 and (ticket is None or ticket.deadline is None):
        lock_fd = _open_run_slot_lock(locks_dir, 0, prefix=prefix)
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
            fd = _open_run_slot_lock(locks_dir, idx, prefix=prefix)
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


def _run_controller(config, run):
    # Serialize the paused-to-active transition with releasing the prior driver.
    if run["context"].get("spot_checks"):
        return spot.controller(_run_dir(config, run["run_id"]))
    return nullcontext(True)


def _controller_busy_summary(conn, run_id):
    summary = build_summary(conn, run_id)
    if summary["state"] in store.ACTIVE_STATES:
        raise RunnerError("spot_controller_busy")
    return summary


def drive(conn, config: RunnerConfig, run_id: str, *, now_fn=time.time) -> dict:
    run = store.load_run(conn, run_id)
    if run["state"] in store.TERMINAL_OR_PAUSED:
        return _drive_locked(conn, config, run, now_fn)
    with _run_controller(config, run) as acquired:
        if not acquired:
            return _controller_busy_summary(conn, run_id)
        return _drive_locked(conn, config, run, now_fn)


def _drive_locked(conn, config, run, now_fn):
    """Drive an active run while holding its controller lock when required."""
    run_id = run["run_id"]
    run = deliver.saved_review_source(config.state_dir, run)
    _check_saved_merge_tests(config, run)
    if run["state"] == "DONE" and _is_stale_merge_run(run["context"], completed=True):
        raise RunnerError("stale_merge_review")
    if run["state"] in store.TERMINAL_OR_PAUSED:
        merge_comparison.recheck(config, run)
        return build_summary(conn, run_id)
    pid = os.getpid()
    vm = os.environ.get("OMB_VM_CAPACITY") == "1"
    with _run_admission(config):
        spot_enabled = bool(run["context"].get("spot_checks"))
        exclusive_owner = vm or spot_enabled
        if exclusive_owner and not store.claim_waiting_run(
            conn, run, pid=pid, now=int(now_fn()),
            lease_horizon=capacity.WAIT_SECONDS + config.default_lease_ttl_sec if vm else 0,
            reclaim_dead_owner=spot_enabled and not vm,
        ):
            return build_summary(conn, run_id)
        try:
            return _drive_admitted(conn, config, run, pid, exclusive_owner, now_fn)
        finally:
            if exclusive_owner:
                store.release_waiting_run(conn, run_id, pid)


def _drive_admitted(conn, config, run, pid, exclusive_owner, now_fn):
    run_id = run["run_id"]
    owner = None
    if run["authorized"] and run["context"].get("delivery_generation"):
        owner = pr_ownership.current()
        owner.check()
        delivery_owner.budget(run, owner)
    lane = capacity.workload(run, coding=not run["context"].get("review_only"))
    use_vm_coord = vm_delivery.uses_vm_coordinator_slot(run["context"])
    with capacity.admit(config, run_id, group=lane) as slot, (
        nullcontext()
        if slot.expired
        else (_acquire_vm_coordinator_slot_lock(config, slot) if use_vm_coord else _acquire_run_slot_lock(config, slot))
    ):
        if slot.expired:
            current = store.load_run(conn, run_id)
            if (current["state"] in store.TERMINAL_OR_PAUSED
                    or current["owner_pid"] != (pid if exclusive_owner else None)):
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
        if not exclusive_owner:
            store.claim_run_owner(conn, run_id, pid=pid, now=int(now_fn()))
        try:
            while True:
                run = store.load_run(conn, run_id)
                if run["state"] in store.TERMINAL_OR_PAUSED or (exclusive_owner and run["owner_pid"] != pid):
                    if owner:
                        owner.paused = run["state"] in store.PAUSED_STATES
                    if run["state"] in store.TERMINAL_STATES:
                        try:
                            evolution.record_run_observations(conn, config, run_id, now=int(now_fn()))
                        except Exception:
                            pass
                        if (run.get("context") or {}).get("deliver_mode"):
                            try:
                                deliver.cleanup_deliver_worktrees(config.state_dir, run_id, run["context"])
                            except Exception:
                                pass
                    return build_summary(conn, run_id)
                if run["owner_pid"] != pid:
                    raise RunnerError("run_owner_changed")
                if not store.touch_run_heartbeat(conn, run_id, pid=pid, now=int(now_fn())):
                    return build_summary(conn, run_id)
                # Common dispatch entry: no handler (and no work it could
                # launch) is reachable with a malformed checkpoint, even if
                # a handler lacks its own guard or routes into another state.
                if _block_malformed_checkpoint(
                    conn, config, run, dict(run["context"]), int(now_fn()),
                ) is not None:
                    return build_summary(conn, run_id)
                try:
                    _vm_run_inputs(config, run)
                except (OSError, ValueError) as exc:
                    store.commit_step(conn, run_id, next_state="BLOCKED", reason=str(exc),
                                      context=run["context"], now=int(now_fn()))
                    return build_summary(conn, run_id)
                ctx = run["context"]
                preview = run["state"] == "MODEL_SELECTED" and ctx.get("dry_run") and not ctx.get("review_only")
                if not preview and _simulation_pending(conn, run):
                    store.commit_step(conn, run_id, next_state="BLOCKED", context=ctx,
                                      reason="simulation_assignment_not_allowed_for_execution", now=int(now_fn()))
                    continue
                if owner:
                    ctx = run["context"]
                    if ctx.pop("delivery_awaiting_drive", None):
                        delivery_owner.stamp(ctx, owner)
                    delivery_owner.owns(run)
                    if run["state"] == "FIX_LOOP":
                        delivery_owner.authorize_repair(run, owner, conn=conn, config=config)
                handler = HANDLERS[run["state"]]
                handler(conn, config, run, now_fn)
                if not exclusive_owner:
                    store.touch_run_heartbeat(conn, run_id, pid=pid, now=int(now_fn()))
        except (pr_ownership.OwnershipError, InterruptedError, KeyboardInterrupt):
            if owner:
                delivery_owner.interrupted(conn, run_id, owner, int(now_fn()))
            raise
        finally:
            if not exclusive_owner:
                try:
                    store.clear_run_owner(conn, run_id)
                except Exception:
                    pass


@delivery_owner.continuation
def resume_run(conn, config: RunnerConfig, run_id: str, *, expected_run=None, now_fn=time.time) -> dict:
    run = store.load_run(conn, run_id)
    if expected_run is not None and expected_run != run:
        return build_summary(conn, run_id)
    if run["state"] != "PAUSED_QUOTA":
        return drive(conn, config, run_id, now_fn=now_fn)
    with _run_admission(config), _run_controller(config, run) as acquired:
        if not acquired:
            return _controller_busy_summary(conn, run_id)
        run = store.load_run(conn, run_id)
        if (run["state"] != "PAUSED_QUOTA" or expected_run is not None and run != expected_run):
            return build_summary(conn, run_id)
        if not _resume_quota_run(conn, config, run, int(now_fn())):
            return build_summary(conn, run_id)
        if run["context"].get("spot_checks"):
            return _drive_locked(conn, config, store.load_run(conn, run_id), now_fn)
    return drive(conn, config, run_id, now_fn=now_fn)


def _resume_quota_run(conn, config, run, now):
    run_id = run["run_id"]
    if run["resume_after"] is not None and now < run["resume_after"]:
        return False
    try:
        _vm_run_inputs(config, run)
    except (OSError, ValueError) as exc:
        store.commit_step(conn, run_id, next_state="BLOCKED", reason=str(exc),
                          context=run["context"], expected_run=run, now=now, pause_reason=None, resume_after=None)
        return False
    if _simulation_pending(conn, run):
        raise RunnerError("simulation_assignment: start a new run without --decision-file")
    ctx = copy.deepcopy(run["context"])
    if ctx.get("delivery_generation"):
        delivery_owner.stamp(ctx, pr_ownership.current())
    if _block_malformed_checkpoint(conn, config, run, ctx, now, expected_run=run) is not None:
        return False
    if _block_invalid_merge_comparison(conn, config, run, ctx, now) is not None:
        return False
    if "coding_checkpoint" in ctx:
        saved = ctx["coding_checkpoint"]
        if not saved or saved != _coding_checkpoint(run["repo_root"]):
            raise RunnerError("coding_checkout_changed_during_quota_pause")
    if run["pause_reason"] == "vm_capacity_timeout" and ctx.get("paused_from_state") == "INIT":
        ctx["paused_from_state"] = None
        _, resumed, _ = store.resume_with_leases(
            conn, run_id, next_state="INIT", reason="vm_capacity_retry", context=ctx,
            expected_run=run, resource_keys=[], ttl_sec=config.default_lease_ttl_sec, now=now,
        )
        return resumed
    task = ctx["task_snapshot"]
    from .readiness_recovery import restore_verified_profiles
    restore_verified_profiles(ctx, ctx.get("readiness_path"), now)
    _restore_legacy_cooldowns(ctx)
    runtime = quota_state.active_runtime_cooldowns(ctx, now)
    ctx["runtime_cooldowns"] = runtime
    blocked = task.get("blocked_quota_groups", [])
    blocked = list(blocked) if isinstance(blocked, list) else []
    for group in runtime:
        if group not in blocked:
            blocked.append(group)
    ctx["blocked_quota_groups"] = blocked
    ctx["quota_resets"] = sorted(set(runtime.values()))
    ctx["active_candidate_idx"] = 0
    target_state = ctx.get("paused_from_state") or "EXECUTING"
    ctx["paused_from_state"] = None

    selector = target_state == "PLAN_VALIDATED"
    _, resumed, _ = store.resume_with_leases(
        conn, run_id, expected_run=run, next_state=target_state,
        reason="selector_cooldown_elapsed" if selector else "quota_cooldown_elapsed_resume",
        context=ctx, resource_keys=[] if selector else _task_lease_keys(run, task),
        ttl_sec=config.default_lease_ttl_sec, now=now,
        conflict_pending_step=target_state if target_state in ("VERIFYING", "DELIVER_SYNC") else "MODEL_SELECTED",
    )
    return resumed


def _approval_conflict(actual_state: str) -> RunnerError:
    if actual_state == "PAUSED_APPROVAL":
        return RunnerError("approval_request_changed")
    return RunnerError(f"run_not_paused_for_approval:{actual_state}")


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


@delivery_owner.continuation
def approve_run(
    conn,
    config: RunnerConfig,
    run_id: str,
    *,
    requested_run: dict,
    note: str | None = None,
    allow_spec_successors: bool = False,
    acceptance_plan_path: str | None = None,
    acceptance_results_path: str | None = None,
    authorize_live_gui: bool = False,
    run_now: bool = False,
    approval_kind: str | None = None,
    confirm_recheck: str | None = None,
    expected_tests: int | None = None,
    now_fn=time.time,
) -> dict:
    run = requested_run
    if run["state"] != "PAUSED_APPROVAL":
        raise _approval_conflict(run["state"])
    guard = _run_admission(config) if run_now else nullcontext()
    with guard, _run_controller(config, run) as acquired:
        if not acquired:
            if not run_now:
                raise RunnerError("spot_controller_busy")
            return _controller_busy_summary(conn, run_id)
        current = store.load_run(conn, run_id)
        if current != run:
            raise _approval_conflict(current["state"])
        try:
            approved = _approve_paused_run(
                conn, config, run, now=int(now_fn()), note=note, allow_spec_successors=allow_spec_successors,
                acceptance_plan_path=acceptance_plan_path, acceptance_results_path=acceptance_results_path,
                authorize_live_gui=authorize_live_gui, run_now=run_now, approval_kind=approval_kind,
                confirm_recheck=confirm_recheck, expected_tests=expected_tests,
            )
        except store.StateConflictError as exc:
            raise _approval_conflict(exc.actual_state) from exc
        if not approved or not run_now:
            return build_summary(conn, run_id)
        if run["context"].get("spot_checks"):
            return _drive_locked(conn, config, store.load_run(conn, run_id), now_fn)
    return drive(conn, config, run_id, now_fn=now_fn)


def _approve_paused_run(conn, config, run, *, now, note, allow_spec_successors,
                        acceptance_plan_path, acceptance_results_path, authorize_live_gui,
                        run_now, approval_kind, confirm_recheck, expected_tests) -> bool:
    # Validate the original VM checkout, pinned base and policy before
    # granting approval, including deferred approval without --run-now.
    _vm_run_inputs(config, run)
    run_id = run["run_id"]
    if _simulation_pending(conn, run):
        raise RunnerError("simulation_assignment: start a new run without --decision-file")
    ctx = copy.deepcopy(run["context"])
    # Guard before any approval mutation, spec-successor grant, or resume:
    # a malformed checkpoint is blocked atomically without recording an
    # approval the checkpoint cannot support.
    if _block_malformed_checkpoint(conn, config, run, ctx, now, expected_run=run) is not None:
        return False
    if ctx.get("managed_delivery") or ctx.get("delivery_generation"):
        delivery_owner.stamp(ctx, pr_ownership.current())
        ctx["delivery_awaiting_drive"] = not run_now
    if ctx.get("pending_preflight_recheck"):
        delivery_recheck.confirm(conn, config, run, ctx, expected_tests=expected_tests)
    elif confirm_recheck is not None or expected_tests is not None:
        raise RunnerError("no pending preflight recheck")
    if note:
        ctx["human_note"] = note
        if ctx.get("question_worker") and ctx.get("question"):
            ctx["human_note"] = f"Worker question: {ctx['question']}\nOperator answer: {note}"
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
        verifiers.gui.record_approved_plan_path(
            ctx, new_plan_path, current_sha=run.get("current_sha"))
        handoff = ctx.get("gui_approved_plan_origin")
        if handoff is not None:
            ctx.setdefault("gui_approval_input_plan_path", old_plan_path)
        else:
            ctx.pop("gui_approval_input_plan_path", None)
        plan_sha = _acceptance_plan_fingerprint(config, run, ctx)
        ctx["acceptance_plan_sha256"] = plan_sha
        # Keep the handoff and any invalid marker intact. A different
        # operator-supplied plan must instead invalidate completed GUI work.
        plan_replaced = handoff is None and (new_plan_path != old_plan_path or plan_sha != old_plan_sha)
        if plan_replaced:
            dependent_roles = {
                spec.get("role") for spec in ctx.get("verification_specs") or []
                if isinstance(spec, dict)
                and spec.get("strategy") in ("gui-external", "gui-background", "gui-live", "gui-design")
            }
            # Historical runs may only list pending live specs. Identify
            # completed GUI roles from the verified output in that case.
            results = dict(ctx.get("verification_results") or {})
            dependent_roles.update(
                role for role, result in results.items()
                if isinstance(result, dict) and result.get("gui_mode") in ("live", "background")
                and role not in {s.get("role") for s in ctx.get("verification_specs") or [] if isinstance(s, dict)}
            )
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
                # Reject the submitted approval atomically before any approval
                # transition, drive, verifier, model, or tool side effect.
                # Keep the original pending checkpoint and stored inputs intact
                # so the operator can correct or resubmit them.
                raise RunnerError("approval_input_rejected")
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
            verifiers.gui.clear_gui_background_state(ctx)
            ctx["gui_background_failed"] = False
            ctx["gui_background_results_path"] = None
            ctx["gui_passed_cases"] = {}
            ctx["gui_deferred_cases"] = []
            ctx["gui_background_handoffs"] = {}
            ctx["gui_background_plan_source"] = None
            ctx["gui_background_plan_digest"] = None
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
    legacy_prepush = pending == "DELIVER_PUSH" and bool(ctx.get("delivery_generation"))
    if approval_kind is not None and pending != "DELIVER_PREPUSH" and not legacy_prepush:
        raise RunnerError("approval_kind_requires_pending_push")
    if (pending == "VERIFYING" and ctx.get("deliver_mode") and ctx.get("trusted_paused_run")
            and ctx["trusted_result"]["state"] == "PAUSED_APPROVAL"):
        try:
            trusted_review.approve_candidate(run, ctx, note, now)
        except merge_contract.Recheck as exc:
            raise RunnerError(str(exc)) from exc
    if allow_spec_successors and (pending != "GATING" or not ctx.get("pending_spec_approval")):
        raise RunnerError("not_a_pending_spec_approval")
    lease_keys = None if pending == "PLAN_VALIDATED" else _task_lease_keys(run, ctx["task_snapshot"])
    if run["pause_reason"] == "spot_budget_approval":
        spot.approve(ctx)
        next_state = pending
    elif pending == "PLAN_VALIDATED":
        next_state = "PLAN_VALIDATED"
    elif legacy_prepush or pending in ("DELIVER_PREPUSH", "DELIVER_RECHECK"):
        if not ctx.get("delivery_generation") or not run["authorized"]:
            raise RunnerError("prepush approval requires an authorized delivery")
        if pending == "DELIVER_RECHECK":
            decision = delivery_prepush.plan(conn, config, run, ctx)
            if decision["plan_sha256"] != ctx.pop("prepush_recheck_plan", None):
                raise RunnerError("prepush recheck plan changed")
            ctx.pop("prepush_error", None)
        else:
            delivery_prepush.approve(conn, config, run, ctx, approval_kind, note, now)
        next_state = "DELIVER_PREPUSH"
    elif pending in ("DELIVER_PUSH", "GATING", "DELIVER_PUBLISH"):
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
        pending_cp = ctx.get("pending_control_plane_approval")
        if isinstance(pending_cp, dict) and pending_cp.get("paths"):
            ctx["control_plane_approval"] = {
                "approved": True,
                "approved_at": now,
                "paths": sorted(str(p) for p in pending_cp["paths"]),
                "fingerprint": pending_cp.get("fingerprint"),
                "sha": pending_cp.get("sha"),
                "note": note,
            }
            ctx["pending_control_plane_approval"] = None
        next_state = "VERIFYING" if pending == "GATING" and plan_replaced and cleared_plan_roles else pending
    else:
        if ctx.get("deliver_mode") and pending in ("MODEL_SELECTED", "DELIVER_SYNC"):
            target_step = "DELIVER_SYNC"
        else:
            target_step = "VERIFYING" if pending == "VERIFYING" else "EXECUTING"
        next_state = target_step

    if ctx.get("review_only"):
        ctx["review_settings_id"] = review_cache.review_settings_id(ctx)
    if ctx.get("merge_candidate") is not None or "merge_settings_id" in ctx:
        ctx["merge_settings_id"] = review_cache.merge_settings_id(ctx)

    ctx["pending_approval_step"] = None
    ctx["question"] = None
    try:
        store.commit_step(
            conn,
            run_id,
            next_state=next_state,
            reason="operator_approved",
            spec_grant=spec_grant,
            context=ctx,
            expected_run=run,
            raise_on_mismatch=True,
            lease_keys=lease_keys,
            lease_ttl_sec=config.default_lease_ttl_sec,
            authorized=True,
            pause_reason=None,
            resume_after=None,
            now=now,
        )
    except store.LeaseConflictError as exc:
        ctx["lease_conflicts"] = exc.conflicts
        raise RunnerError("resource_lease_conflict_on_approve") from exc
    return True


def cancel_run(conn, run_id: str, *, reason: str, now_fn=time.time, config=None) -> dict:
    now = int(now_fn())
    run = store.load_run(conn, run_id)
    if run["state"] in store.TERMINAL_STATES:
        raise RunnerError(f"cannot_cancel_terminal_state:{run['state']}")
    if run["state"] not in store.PAUSED_STATES:
        raise RunnerError(f"cancel_requires_paused_state:{run['state']}")
    try:
        store.commit_step(
            conn,
            run_id,
            expected_run=run,
            raise_on_mismatch=True,
            next_state="CANCELLED",
            reason=reason,
            context=dict(run["context"]),
            pause_reason=None,
            resume_after=None,
            now=now,
        )
    except store.StateConflictError as exc:
        raise RunnerError(f"cancel_state_changed:{exc.actual_state}") from exc
    if config is not None and (run.get("context") or {}).get("deliver_mode"):
        try:
            deliver.cleanup_deliver_worktrees(
                config.state_dir, run_id, run["context"],
            )
        except Exception:
            pass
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
        "readiness_write_failures": ctx.get("readiness_write_failures", []),
        **{k: ctx[k] for k in ("pending_prepush", "prepush_error", "delivery_interruption",
                                 "pending_preflight_recheck", "completed_preflight_recheck", "preflight_decision") if k in ctx},
        **({"merge_review": {key: ctx.get(key) for key in (
            "trusted_runner_sha", "trusted_review_id", "trusted_outcome", "trusted_error", "trusted_exit_code",
            "delivery_generation")}} if ctx.get("deliver_mode") else {}),
        **({"repair_only_history": ctx["repair_only_history"]} if ctx.get("repair_only_history") else {}),
        **({"spot_report": ctx["spot_report"]} if "spot_report" in ctx else {}),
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
        **({"deliver_publication": ctx["deliver_publication"]} if "deliver_publication" in ctx else {}),
        **({"deliver_error": ctx["deliver_error"]} if ctx.get("deliver_error") else {}),
        **({"verifier_selections": ctx["verifier_selections"]} if ctx.get("verifier_selections") else {}),
        "verification_results": ctx.get("verification_results") or {},
        "gate_summary": ctx.get("gate_summary"),
        **({"advisory_unverified": advisory_unverified} if advisory_unverified else {}),
        "updated_at": run["updated_at"],
    }
