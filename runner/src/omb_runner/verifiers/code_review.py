"""Deep multi-pass code review strategy (`code-review-deep`)."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from typing import Callable

from ..config import RunnerConfig
from .common import load_verifier_profile
from .common import _matches_revision, capture_review_diff, report_directory, review_fingerprint, retry_provider
from ..preflight import (
    finder_results_current,
    review_evidence_lines,
    stamp_verifier_result,
    verification_result_current,
    verifier_scope_id,
    verifier_scope_required,
)
from ..review_scope import (
    MALFORMED_ACCEPTANCE_PREFIX,
    MALFORMED_VERIFICATION_PREFIX,
    candidate_task,
    split_malformed_checkpoint_errors,
)
from ..review_locations import has_actionable_findings
from .. import review_capture, store
from ..utf8_safe import sanitize_utf8_value
from .common import (
    MAX_CLI_PROMPT_BYTES,
    MAX_INLINE_CHANGED_FILES_BYTES,
    MAX_INLINE_CONTEXT_BYTES,
    MAX_INLINE_DIFF_STAT_BYTES,
    MAX_INLINE_FINDER_BYTES,
    MAX_INLINE_PREFLIGHT_BYTES,
    MAX_INLINE_TASK_BYTES,
    _finalize_bounded_prompt,
    _format_inline_diff_stat,
    _format_inline_path_list,
    _format_inline_text_block,
    _merge_artifact_filename,
    _truncate_utf8,
    _utf8_bytes,
    _write_text_atomic,
)
from .merge_findings import (
    FINDER_RULES,
    MERGE_FINDINGS_VERSION,
    MERGE_RULES,
    SYNTH_RULES,
    collect_blocking_findings,
    collect_merge_finder_defects,
    collect_preserved_unverified_items,
    collect_stale_merge_finder_defects,
    collect_synth_blocking_findings,
    collect_unverified_items,
    current_pr_number,
    enforce_merge_findings,
    is_stale_delivery_outcome_finding,
)

_SANDBOX_NOTE = (
    "읽기 전용 샌드박스 규칙: 임시 파일 생성, 소켓 바인딩, 선택적 외부 도구가 필요한 테스트를 직접 실행하지 못한 "
    "사실은 unverified_items에 참고 사항으로만 기록하라. 테스트 실행 검증은 code-tester와 GATING이 담당한다. "
    "이 사유만으로 verdict를 'unverified'로 내리지 말고 코드 검수가 완료되고 차단 결함이 없으면 'pass'로 판정하라."
)


def _pkg():
    return sys.modules[__package__]


def _as_dict(value) -> dict:
    """Copy *value* when it is a dict; a non-dict checkpoint field is absent."""
    return dict(value) if isinstance(value, dict) else {}


def _format_inline_finder_output(
    label: str,
    payload: dict,
    snapshot_path: Path,
    max_bytes: int,
) -> str:
    raw = sanitize_utf8_value(json.dumps(payload, ensure_ascii=False))
    if len(_utf8_bytes(raw)) <= max_bytes:
        return f"{label}: {raw}"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_text_atomic(snapshot_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    summary = {
        "verdict": payload.get("verdict"),
        "checked_sha": payload.get("checked_sha"),
        "findings_count": len(payload.get("findings") or []),
        "evidence_count": len(payload.get("evidence") or []),
        "unverified_items_count": len(payload.get("unverified_items") or []),
        "full_output_path": str(snapshot_path),
    }
    clipped, _ = _truncate_utf8(raw, max(1024, max_bytes - 512))
    return (
        f"{label} (전체 JSON 파일: {snapshot_path}, 요약: {sanitize_utf8_value(json.dumps(summary, ensure_ascii=False))}):\n"
        f"{clipped}\n... [FINDER OUTPUT TRUNCATED — 반드시 {snapshot_path}를 직접 읽어 전체 findings/evidence를 확인하라]"
    )


def _archive_rechecked_defects(ctx, role, result, *, expected_sha, changed_files):
    """Retire the interruption guard only after a complete, grounded new review."""
    sub = _as_dict(ctx.get("verifier_substeps")).get(role)
    if not isinstance(sub, dict):
        return
    audit = sub.get("stale_finder_defects")
    if (not isinstance(audit, dict) or not expected_sha or not changed_files
            or result.get("checked_sha") != expected_sha or result.get("verdict") != "pass"
            or result.get("findings") or result.get("unverified_items")
            or not verification_result_current(ctx, result) or not finder_results_current(ctx, sub)):
        return
    finders = _as_dict(sub.get("finders"))
    if set(finders) != {"finder1", "finder2"} or any(
            not isinstance(f, dict) or f.get("verdict") != "pass"
            or f.get("findings") or f.get("unverified_items") for f in finders.values()):
        return
    if any(collect_merge_finder_defects(finders, expected_sha=expected_sha, changed_files=changed_files)):
        return
    sub.setdefault("prior_scope_audit", []).append({
        "retained_defects": sub.pop("stale_finder_defects"),
        "rechecked_sha": expected_sha,
        "rechecked_scope": result.get("verifier_scope"),
    })


def _discard_stale_finder_evidence(ctx: dict, role: str, current_sha: str | None = None) -> dict:
    """Invalidate old-scope substeps and retain their concrete defects for incomplete reports."""
    substeps = dict(_as_dict(ctx.get("verifier_substeps")))
    sub = dict(_as_dict(substeps.get(role)))
    finders = _as_dict(sub.get("finders"))
    merge = _as_dict(ctx.get("merge_candidate"))
    pr_number = current_pr_number(ctx)
    # current_sha lives on the run, not in ctx; callers pass run["current_sha"].
    expected_sha = merge.get("candidate_sha") or current_sha
    # A stale synthesizer result is discarded by callers filtering
    # verification_results; harvest its own blocking findings first so an
    # interrupted re-review cannot lose defects only the synthesizer reported.
    synth_result = _as_dict(ctx.get("verification_results")).get(role)
    synth_blocking: list[str] = []
    synth_unverified: list[str] = []
    stale_synth = isinstance(synth_result, dict) and not verification_result_current(ctx, synth_result)
    stale_finders = bool(finders) and not finder_results_current(ctx, sub)
    if stale_synth or stale_finders:
        # Preserve the original evidence, including any filtered delivery-only
        # notes, separately from the defects used to block an interrupted retry.
        history = list(sub.get("prior_scope_audit") or [])
        record = {"verifier_scope": sub.get("verifier_scope")}
        if stale_synth:
            record["synthesis"] = synth_result
        if stale_finders:
            record["finders"] = finders
        if not history or history[-1] != record:
            history.append(record)
        sub["prior_scope_audit"] = history
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps
    if stale_synth:
        synth_blocking = collect_synth_blocking_findings(
            synth_result, expected_sha=expected_sha, pr_number=pr_number,
        )
        synth_unverified = collect_preserved_unverified_items(
            (("synth", synth_result),), pr_number=pr_number,
        )
    if finder_results_current(ctx, sub):
        if not synth_blocking and not synth_unverified:
            return sub
        # Finders are current; keep them and only retain the stale synth defects.
        audit = sub.get("stale_finder_defects") or {}
        audit_unverified = collect_preserved_unverified_items(
            (("audit", audit),), pr_number=pr_number,
        )
        sub = {**sub, "stale_finder_defects": {
            "findings": list(dict.fromkeys([*(audit.get("findings") or []), *synth_blocking])),
            "unverified_items": list(dict.fromkeys([*audit_unverified, *synth_unverified])),
        }}
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps
        return sub
    if not finders and not synth_blocking and not synth_unverified:
        return sub

    changed_paths = _as_dict(ctx.get("verification_plan")).get("changed_paths")
    # Unknown changed_paths must not skip the per-file evidence check: passing
    # None would drop the evidence defect from the audit (and make the run
    # look transiently retryable). [] records it as <changed_files>, matching
    # _record_incomplete_deep_review's handling of the same unknown.
    findings, unverified_items = collect_stale_merge_finder_defects(
        finders,
        expected_sha=expected_sha,
        changed_files=changed_paths if isinstance(changed_paths, list) else [],
        pr_number=pr_number,
    )
    # The previous verdict and stale downstream-outcome notes depend on the
    # old prompt. Retain explicit findings, concrete unverified omissions, and
    # independently checked SHA/path defects.
    audit = sub.get("stale_finder_defects") or {}
    audit_unverified = collect_preserved_unverified_items(
        (("audit", audit),), pr_number=pr_number,
    )
    sub = {"finders": {}, "prior_scope_audit": sub.get("prior_scope_audit", []), "stale_finder_defects": {
        "findings": list(dict.fromkeys([*(audit.get("findings") or []), *findings, *synth_blocking])),
        "unverified_items": list(dict.fromkeys([
            *audit_unverified, *synth_unverified, *unverified_items,
        ])),
    }}
    substeps[role] = sub
    ctx["verifier_substeps"] = substeps
    return sub


def _record_incomplete_deep_review(
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    role: str,
    finders_done: dict,
    *,
    failure_reasons: list[str],
    failed_unverified: list[str],
    status_lines: list[str],
    next_action: str,
    incomplete_reason: str | None = None,
) -> None:
    run_dir = config.state_dir / "runs" / run["run_id"]
    specs = ctx.get("verification_specs") or []
    current_spec = next((item for item in specs if isinstance(item, dict) and item.get("role") == role), {"role": role})
    reports_dir = report_directory(run_dir, run, current_spec)
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_path = reports_dir / "code-review-deep.md"
    merge = ctx.get("merge_candidate")
    pr_number = current_pr_number(ctx)
    expected_sha = (merge.get("candidate_sha") if isinstance(merge, dict) else None) or run["current_sha"]
    preserved = collect_blocking_findings(finders_done, expected_sha=expected_sha)
    combined_findings = list(failure_reasons)
    for item in preserved:
        if item not in combined_findings:
            combined_findings.append(item)
    unverified_items = list(failed_unverified)
    for item in collect_unverified_items((k, finders_done.get(k)) for k in ("finder1", "finder2")):
        if item not in unverified_items:
            unverified_items.append(item)
    changed_paths = _as_dict(ctx.get("verification_plan")).get("changed_paths")
    if merge:
        defect_findings, defect_unverified = collect_merge_finder_defects(
            finders_done,
            expected_sha=expected_sha,
            changed_files=changed_paths if isinstance(changed_paths, list) else [],
        )
        for item in defect_findings:
            if item not in combined_findings:
                combined_findings.append(item)
        for item in defect_unverified:
            if item not in unverified_items:
                unverified_items.append(item)
    role_sub = _as_dict(_as_dict(ctx.get("verifier_substeps")).get(role))
    audit = _as_dict(role_sub.get("stale_finder_defects"))
    for item in audit.get("findings", []):
        if not is_stale_delivery_outcome_finding(item, pr_number=pr_number) and item not in combined_findings:
            combined_findings.append(item)
    for item in collect_preserved_unverified_items((("audit", audit),), pr_number=pr_number):
        if item not in unverified_items:
            unverified_items.append(item)
    findings_md = "\n".join(f"- {item}" for item in combined_findings)
    unverified_md = "\n".join(f"- {item}" for item in unverified_items)
    header = "\n".join([
        "review_status=incomplete",
        f"task_id={run['task_id']}",
        f"revision={run['base_sha']}..{run['current_sha']}",
        *status_lines,
    ])
    body = f"{header}\n\n## Findings\n{findings_md}\n\n## Unverified Items\n{unverified_md}\n"
    if incomplete_reason in ("invalid_merge_comparison", "stale_merge_comparison"):
        # A different resumer may have published a complete report. Never
        # share either of its paths, even between the last read and the CAS.
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        report_path = reports_dir / f"comparison-incomplete-{digest}.md"
    _write_text_atomic(report_path, body)
    # A blocked run can exit at the coordinator without normal verifier publication.
    roles = [item["role"] for item in specs if item.get("strategy") == "code-review-deep"]
    owner = "code-reviewer" if "code-reviewer" in roles else (roles[0] if roles else role)
    if role == owner:
        _write_text_atomic(run_dir / "reports" / report_path.name, report_path.read_text(encoding="utf-8"))
    results = _as_dict(ctx.get("verification_results"))
    entry = {
        "role": role,
        "verdict": "unverified",
        "findings": combined_findings,
        "checked_sha": run["current_sha"],
        "evidence": [str(report_path)],
        "unverified_items": unverified_items,
        "next_action": next_action,
    }
    if incomplete_reason:
        entry["incomplete_reason"] = incomplete_reason
    results[role] = sanitize_utf8_value(stamp_verifier_result(ctx, entry))
    ctx["verification_results"] = results


def preserve_exhausted_deep_reviews(
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    specs: list[dict],
    *,
    reason: str | None = None,
) -> None:
    """Persist completed Finder blocking findings before terminal BLOCKED exits."""
    substeps = _as_dict(ctx.get("verifier_substeps"))
    results = _as_dict(ctx.get("verification_results"))
    for spec in specs or []:
        if not isinstance(spec, dict) or spec.get("strategy") != "code-review-deep":
            continue
        role = spec.get("role")
        if not isinstance(role, str) or role in results:
            continue
        sub = _discard_stale_finder_evidence(ctx, role, current_sha=run["current_sha"])
        finders_done = {
            k: v for k, v in _as_dict(sub.get("finders")).items() if isinstance(v, dict)
        }
        if not finders_done and (reason is None or "stale_finder_defects" not in sub):
            continue
        missing_finders = [k for k in ("finder1", "finder2") if k not in finders_done]
        if reason:
            failure_reasons = [f"review_status=incomplete: {reason}"]
            failed_unverified = [reason]
            if missing_finders:
                failed_unverified.extend(f"{role}:{fkey}" for fkey in missing_finders)
            else:
                failed_unverified.append(f"{role}:synth")
            status_lines = [
                f"finder1={'completed' if 'finder1' in finders_done else 'not_run'}",
                f"finder2={'completed' if 'finder2' in finders_done else 'not_run'}",
                f"blocked_reason={reason}",
            ]
            next_action = f"resolve {reason} and re-run deep code review"
        elif missing_finders:
            failure_reasons = [
                f"review_status=incomplete: {fkey} exhausted candidates" for fkey in missing_finders
            ]
            failed_unverified = [f"{role}:{fkey}" for fkey in missing_finders]
            status_lines = [
                f"finder1={'completed' if 'finder1' in finders_done else 'exhausted'}",
                f"finder2={'completed' if 'finder2' in finders_done else 'exhausted'}",
            ]
            next_action = "restore verifier candidates and re-run deep code review"
        else:
            failure_reasons = ["review_status=incomplete: synthesizer exhausted candidates"]
            failed_unverified = [f"{role}:synth"]
            status_lines = [
                "finder1=completed",
                "finder2=completed",
                "synthesizer=exhausted",
            ]
            next_action = "restore verifier candidates and re-run deep code review"
        _record_incomplete_deep_review(
            config,
            run,
            ctx,
            role,
            finders_done,
            failure_reasons=failure_reasons,
            failed_unverified=failed_unverified,
            status_lines=status_lines,
            next_action=next_action,
            incomplete_reason=reason if reason in ("invalid_merge_comparison", "stale_merge_comparison") else None,
        )


_FINDERS = ("finder1", "finder2")


def _normalize_review_verdict(result):
    report = result.structured_output or {}
    if result.status == "ok" and report.get("verdict") == "pass" and has_actionable_findings(report):
        return replace(result, structured_output={**report, "verdict": "fail"})
    return result


@dataclass(frozen=True)
class PreparedReview:
    task: dict
    report_path: Path
    effective_base_sha: str
    review_base_ref: str | None
    candidates: dict
    finders_done: dict
    diff_bundle: dict
    review_context: str | None
    review_spec_context: str | None
    inputs_changed: Callable[[], bool]
    binding: review_capture.Binding | None


def _changed_checkout(run, ctx, role, records):
    ctx.setdefault("verification_results", {})[role] = {
        "role": role, "verdict": "unverified", "checked_sha": run["current_sha"],
        "findings": ["review snapshot changed or unavailable"], "evidence": [],
        "unverified_items": [role], "next_action": "verify checkout and retry",
    }
    return records, "done", None


def prepare_deep_review(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    now,
) -> PreparedReview | tuple[list[store.AttemptRecord], str, str | None]:
    """Prepare the normal verifier inputs and freeze observations on the coordinator."""
    run_id = run["run_id"]
    role = spec["role"]
    # Merge reviews run on a candidate-only task copy: this run's downstream
    # outcomes are separated in the prompt/snapshot, while the persisted task
    # and non-merge reviews are untouched.  A malformed stored checkpoint
    # (missing/string/non-list acceptance) is a structured block, never a
    # KeyError and never a character-by-character acceptance scope.
    task = ctx.get("task_snapshot")
    malformed_errors: list[str] = []
    if ctx.get("merge_candidate"):
        task, malformed_errors = candidate_task(ctx)
    if malformed_errors:
        acceptance_errors, verification_errors = split_malformed_checkpoint_errors(
            malformed_errors,
        )
        if acceptance_errors:
            reason = MALFORMED_ACCEPTANCE_PREFIX
            if verification_errors:
                next_action = (
                    "repair the stored merge checkpoint acceptance and "
                    "task_snapshot.verification fields and re-run review"
                )
            else:
                next_action = "repair the stored merge checkpoint acceptance and re-run review"
        else:
            reason = MALFORMED_VERIFICATION_PREFIX
            next_action = "repair the stored task_snapshot.verification field and re-run review"
        detail = ", ".join(malformed_errors)
        # Preserve any Finder findings already recorded on a resumed
        # checkpoint before this structural early exit, like every other
        # incomplete-review path below.
        resumed_substeps = _as_dict(ctx.get("verifier_substeps"))
        resumed_role = _as_dict(resumed_substeps.get(role))
        finders_done = {
            k: v for k, v in _as_dict(resumed_role.get("finders")).items() if isinstance(v, dict)
        }
        _record_incomplete_deep_review(
            config,
            run,
            ctx,
            role,
            finders_done,
            failure_reasons=[f"BLOCKER: {detail}"],
            failed_unverified=[detail],
            status_lines=[detail, reason],
            next_action=next_action,
            incomplete_reason=reason,
        )
        return [], "done", None
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = report_directory(run_dir, run, spec)
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_path = reports_dir / "code-review-deep.md"

    sub = _discard_stale_finder_evidence(ctx, role, current_sha=run["current_sha"])
    substeps = _as_dict(ctx.get("verifier_substeps"))
    finders_done = {
        k: v for k, v in _as_dict(sub.get("finders")).items() if isinstance(v, dict)
        and (ctx.get("merge_candidate") or _matches_revision(v, run, ctx))
    }

    try:
        profile = load_verifier_profile(config, Path(run["repo_root"]), ctx)
    except (ValueError, OSError) as exc:
        _record_incomplete_deep_review(
            config,
            run,
            ctx,
            role,
            finders_done,
            failure_reasons=[f"invalid_repo_profile: {exc}"],
            failed_unverified=[f"{role}:repo_profile"],
            status_lines=[f"repo_profile_error={exc}"],
            next_action="fix invalid or symlink repository profile and re-run review",
        )
        return [], "done", None

    effective_base_sha, review_base_ref, review_base_err = _pkg()._resolve_effective_review_base(run, ctx, spec, profile)
    merge = ctx.get("merge_candidate")
    merge_info = _as_dict(merge)
    if merge and (
        effective_base_sha != merge_info.get("base_sha")
        or run["current_sha"] != merge_info.get("candidate_sha")
    ):
        review_base_err = "merge_review_revision_mismatch"
    if review_base_err or not effective_base_sha:
        _record_incomplete_deep_review(
            config,
            run,
            ctx,
            role,
            finders_done,
            failure_reasons=[review_base_err or "invalid_review_base"],
            failed_unverified=[f"{role}:review_base"],
            status_lines=[f"review_base_error={review_base_err}"],
            next_action="specify a valid --review-base ref/SHA and re-run review",
        )
        return [], "done", None

    ctx.setdefault("review_base_sha", effective_base_sha)
    # Do not recapture an immutable review while the next provider is cooling down.
    candidates = {}
    if pick_candidate_fn is not None and (not merge or (
            finders_done and not sub.get("stale_finder_defects")
            and isinstance(_as_dict(ctx.get("verification_plan")).get("changed_paths"), list))):
        candidates = {key: pick_candidate_fn(ctx, {**spec, "substep": key})
                      for key in _FINDERS if key not in finders_done}
        if any(cand is None for cand in candidates.values()):
            return [], "no_candidate", None
        if not candidates and pick_candidate_fn(ctx, {**spec, "substep": "synth"}) is None:
            return [], "no_candidate", None
    fingerprint = review_fingerprint(run, run_dir, config)
    if fingerprint is None:
        return _changed_checkout(run, ctx, role, [])
    capture_spec = spec if any(k not in finders_done for k in _FINDERS) else dict(spec, use_jscpd=False)
    review_rev_str = f"{effective_base_sha}..{run['current_sha']}"
    reason = None
    try:
        diff_bundle = _pkg()._capture_diff_bundle(
            config, run, capture_spec, run_dir, diff_base_sha=effective_base_sha, merge=bool(merge),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        if not merge:
            return _changed_checkout(run, ctx, role, [])
        reason = "merge_review_diff_incomplete"
    else:
        if merge and diff_bundle.get("file_truncated"):
            reason = "merge_review_full_diff_truncated"
        elif merge and diff_bundle["changed_files"] != _as_dict(ctx.get("verification_plan")).get("changed_paths"):
            reason = "merge_review_diff_incomplete"
    if reason:
        _record_incomplete_deep_review(
            config,
            run,
            ctx,
            role,
            finders_done,
            failure_reasons=[reason],
            failed_unverified=[reason],
            status_lines=[
                f"review_revision={review_rev_str}",
                f"finder1={'completed' if 'finder1' in finders_done else 'not_run'}",
                f"finder2={'completed' if 'finder2' in finders_done else 'not_run'}",
                reason,
            ],
            next_action="Restore the complete candidate diff and repeat the full review.",
            incomplete_reason=reason,
        )
        return [], "done", None
    changed_files = diff_bundle["changed_files"]

    def contract_excerpts():
        repo = Path(run["repo_root"])
        merge = ctx.get("merge_candidate")
        return _pkg().repo_profile.load_review_contract(
            repo, profile, changed_files, base=merge["base_sha"] if merge else None,
        )

    review_context, review_spec_context = contract_excerpts()

    def inputs_changed():
        return (review_fingerprint(run, run_dir, config) != fingerprint
                or contract_excerpts() != (review_context, review_spec_context))

    # The identity is persisted in ctx (SQLite checkpoint): store the
    # manifest-escaped paths, not raw surrogateescape Git paths, so the
    # checkpoint binding cannot fail and bytes stay recoverable.
    identity = [effective_base_sha, run["current_sha"], fingerprint,
                _pkg().integrations.canonical_digest([review_context, review_spec_context]),
                diff_bundle["diff_sha256"], diff_bundle["patch_sha256"],
                _pkg().escape_paths(diff_bundle["changed_files"])]
    if sub.get("review_identity") != identity:
        finders_done = {}
        sub = {**{k: sub[k] for k in ("stale_finder_defects", "prior_scope_audit") if k in sub},
               "review_identity": identity, "finders": finders_done}
    for key in ("jscpd_note", "jscpd_summary"):
        if capture_spec.get("use_jscpd"):
            sub[key] = diff_bundle.get(key)
        elif spec.get("use_jscpd") and key in sub:
            diff_bundle[key] = sub[key]
    substeps[role] = sub
    ctx["verifier_substeps"] = substeps
    # If the identity changed, reselect any formerly completed finders.
    for key in _FINDERS:
        if key not in finders_done and key not in candidates:
            if pick_candidate_fn is None:
                return [], "no_candidate", None
            candidates[key] = pick_candidate_fn(ctx, {**spec, "substep": key})
            if candidates[key] is None:
                return [], "no_candidate", None

    binding = review_capture.freeze(conn, config, run, ctx, spec, diff_bundle, identity, now)
    return PreparedReview(task, report_path, effective_base_sha, review_base_ref, candidates, finders_done,
                          diff_bundle, review_context, review_spec_context, inputs_changed, binding)


def _run_code_review_deep(
    conn, config: RunnerConfig, run: dict, ctx: dict, spec: dict, *,
    pick_candidate_fn, next_attempt_fn, now_fn, prepared=None,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    if prepared is None:
        # Standalone verifier callers have no coordinating checkpoint.
        prepared = prepare_deep_review(None, config, run, ctx, spec, pick_candidate_fn=pick_candidate_fn, now=None)
    if not isinstance(prepared, PreparedReview):
        return prepared
    run_id, role = run["run_id"], spec["role"]
    task = prepared.task
    substeps = dict(ctx["verifier_substeps"])
    sub = dict(substeps[role])
    report_path, inputs_changed = prepared.report_path, prepared.inputs_changed
    effective_base_sha, review_base_ref = prepared.effective_base_sha, prepared.review_base_ref
    candidates, finders_done = prepared.candidates, prepared.finders_done
    review_context, review_spec_context = prepared.review_context, prepared.review_spec_context
    diff_bundle = prepared.diff_bundle
    merge = ctx.get("merge_candidate")
    run_dir = config.state_dir / "runs" / run_id
    review_rev_str = f"{effective_base_sha}..{run['current_sha']}"
    diff_path = diff_bundle["diff_path"]
    changed_files_path = diff_bundle.get("changed_files_path")
    diff_stat_path = diff_bundle.get("diff_stat_path")
    diff_excerpt = diff_bundle["inline_excerpt"]
    jscpd_summary = diff_bundle["jscpd_summary"]
    changed_files = diff_bundle["changed_files"]
    diff_stat = diff_bundle["diff_stat"]
    truncation_banner = diff_bundle["truncation_banner"]
    log_dir = run_dir / "logs"

    def _artifact_path(prefix: str, ext: str) -> Path:
        return (
            log_dir / _merge_artifact_filename(f"merge-review-{prefix}", effective_base_sha, run["current_sha"], ext)
            if merge else log_dir / f"code-review-{prefix}.{ext}"
        )

    if changed_files_path is None:
        log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        changed_files_path = _artifact_path("changed-files", "json")
        _write_text_atomic(changed_files_path, json.dumps(changed_files, ensure_ascii=False, indent=2) + "\n")
    if diff_stat_path is None:
        log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        diff_stat_path = _artifact_path("diff-stat", "txt")
        _write_text_atomic(diff_stat_path, diff_stat + "\n")

    task_snapshot_path = _artifact_path("task", "json")
    task_full_json = json.dumps(
        {"goal": task["goal"], "acceptance": task["acceptance"]}, ensure_ascii=False, indent=2,
    )
    goal_inline, _ = _format_inline_text_block(
        "", f"원래 목표: {task['goal']}", task_snapshot_path, MAX_INLINE_TASK_BYTES,
        tag="TASK GOAL", snapshot_content=task_full_json,
    )
    acceptance_raw = json.dumps(task["acceptance"], ensure_ascii=False)
    acceptance_inline, _ = _format_inline_text_block(
        "", f"완료 기준: {acceptance_raw}", task_snapshot_path, MAX_INLINE_TASK_BYTES,
        tag="TASK ACCEPTANCE", snapshot_content=task_full_json,
    )

    write_paths_snapshot = _artifact_path("write-paths", "json")
    write_paths_list = list(task.get("write_paths") or [])
    write_paths_json = json.dumps(write_paths_list, ensure_ascii=False, indent=2)
    inline_write_paths = _format_inline_path_list(
        write_paths_list, MAX_INLINE_CHANGED_FILES_BYTES, write_paths_snapshot, write_snapshot=True,
    )
    inline_changed_files = _format_inline_path_list(
        changed_files,
        MAX_INLINE_CHANGED_FILES_BYTES,
        changed_files_path,
        max_items=None if merge else 200,
    )
    inline_diff_stat = _format_inline_diff_stat(diff_stat, MAX_INLINE_DIFF_STAT_BYTES, diff_stat_path)

    contract_source = (
        f"기존 계약 원문은 git show {ctx['merge_candidate']['base_sha']}:경로 로 확인하고 후보의 문서 변경은 diff로 검토하라.\n"
        if ctx.get("merge_candidate") else ""
    )
    review_context_path = _artifact_path("context", "txt")
    review_context_block = None
    if review_context:
        review_context_block, _ = _format_inline_text_block(
            contract_source + "저장소 설계·운영 불변식(review_context) — 아래 문서는 이 저장소의 권위 있는 설계·운영 불변식이다. "
            "이 불변식을 위반하거나 뒤집는 변경을 절대 요구하지 말고, 반대로 변경 사항이 이 문서의 필수 규칙(예: OpenSpec 변경, 계약/보안 경계)을 빠뜨렸는지는 반드시 점검할 것:",
            review_context,
            review_context_path,
            MAX_INLINE_CONTEXT_BYTES,
            tag="REVIEW CONTEXT",
        )

    review_spec_context_path = _artifact_path("spec-context", "txt")
    review_spec_context_block = None
    if review_spec_context:
        review_spec_context_block, _ = _format_inline_text_block(
            contract_source + "관련 OpenSpec 계약(review_spec_context) — 아래 OpenSpec 명세는 변경된 파일 영역에 적용되는 기존 요구사항 및 설계 철학 계약이다. "
            "승인된 명세 변경 없이 코드 변경이 아래 OpenSpec 계약이나 설계 철학을 위반·모순하는 경우, 단순 참고가 아닌 반드시 BLOCKER로 보고하고 해당 OpenSpec 파일·조항을 근거로 인용할 것:",
            review_spec_context,
            review_spec_context_path,
            MAX_INLINE_CONTEXT_BYTES,
            tag="REVIEW SPEC CONTEXT",
        )

    preflight_context = review_evidence_lines(
        _as_dict(ctx.get("verification_preflight")), effective_base_sha, run["current_sha"],
    )
    comparison_entries = []
    comparison = ctx.get("merge_comparison") if merge else None
    if comparison:
        summary_path = _artifact_path("comparison", "json")
        comparison_rule = (
            "정책 대조 실험 사용 제한: 아래는 공식 병합 시험(verification)과 별도로 실행한 대조 실험이며, "
            "각 대조는 목적(unittest/script/git-stdin)으로 구분한다. "
            "대조 결과는 제안한 시험의 동작을 검토할 때만 사용한다. "
            "후보 자체의 필수 시험이나 참조 PR의 병합 판정을 대신할 수 없다. "
            "추가 근거가 필요하면 unverified_items에 남긴다."
        )
        summary_json = json.dumps(
            {"usage_restrictions": comparison_rule, **comparison}, ensure_ascii=False, indent=2,
        ) + "\n"
        _write_text_atomic(summary_path, summary_json)
        counts = ", ".join(
            f"{row['name']}(목적={row['purpose']}) {row['tests']}건 중 예상한 단언 실패 {row['expected_failures']}건"
            for row in comparison["controls"]
        )
        topics = " · ".join(comparison["review_topics"])
        note = (
            f"정책 검출력에 대한 별도 대조 실험(공식 병합 시험 아님). 이 후보의 코드와 참조 커밋 {comparison['reference_sha']}을 "
            f"결합한 트리 {comparison['combined_tree']}에서 고정한 기대 결과와 일치했다. {counts}. "
            f"검증 내역과 원본 위치는 {summary_path}에서 확인한다."
        )
        if topics:
            note += f" 운영자가 지정한 검토 항목은 독립적으로 확인한다. {topics}"
        comparison_entries = [
            (comparison_rule, False, None, None),
            (note, True, summary_path, summary_json),
        ]
    preflight_context_path = _artifact_path("preflight", "txt")
    preflight_context_raw = "\n".join(preflight_context)
    preflight_context_block = None
    if preflight_context_raw:
        preflight_context_block, _ = _format_inline_text_block(
            "",
            preflight_context_raw,
            preflight_context_path,
            MAX_INLINE_PREFLIGHT_BYTES,
            tag="PREFLIGHT CONTEXT",
        )
    jscpd_text, jscpd_clipped = _truncate_utf8(jscpd_summary or "none", MAX_INLINE_PREFLIGHT_BYTES)
    if jscpd_clipped:
        jscpd_text += " ... [JSCPD SUMMARY TRUNCATED]"

    pending_finders = [k for k in _FINDERS if k not in finders_done]
    attempt_records: list[_pkg().store.AttemptRecord] = []

    if pending_finders:
        for key in pending_finders:
            if key not in candidates:
                candidates[key] = pick_candidate_fn(ctx, {**spec, "substep": key})
        if any(cand is None for cand in candidates.values()):
            return attempt_records, "no_candidate", None

        shared_diff_entries: list[tuple[str, bool, Path | None, str | None]] = [
            (
                f"task_id={run['task_id']}, task_revision={run['base_sha']}..{run['current_sha']}, review_revision={review_rev_str}"
                + (f" (review_base={review_base_ref})" if review_base_ref else ""),
                False, None, None,
            ),
            (goal_inline, True, task_snapshot_path, task_full_json),
            (acceptance_inline, True, task_snapshot_path, task_full_json),
            (
                f"변경 허용 파일(write_paths): {inline_write_paths}",
                True, write_paths_snapshot, write_paths_json,
            ),
            (f"실제 변경 파일 목록(changed_files, {len(changed_files)}개): {inline_changed_files}", True, changed_files_path, None),
            (f"전체 변경 파일 목록 파일: {changed_files_path}", False, None, None),
            (f"diff 요약(git diff --stat):\n{inline_diff_stat}", True, diff_stat_path, None),
            (f"전체 diff 요약 파일: {diff_stat_path}", False, None, None),
            (f"전체 diff 스냅샷 파일: {diff_path}", False, None, None),
            (truncation_banner, False, None, None),
            (f"--- DIFF EXCERPT ---\n{diff_excerpt}", True, diff_path, None),
        ]
        finder1_entries: list[tuple[str, bool, Path | None, str | None]] = [
            ("역할: 독립 코드 리뷰어 Finder 1 (정확성·회귀·보안·교차경계 전담). 다른 리뷰어의 결과를 보지 않는 fresh-context 검증자다.", False, None, None),
            *shared_diff_entries,
        ]
        finder2_entries: list[tuple[str, bool, Path | None, str | None]] = [
            ("역할: 독립 코드 리뷰어 Finder 2 (재사용·설계·중복·명세 전담). 다른 리뷰어의 결과를 보지 않는 fresh-context 검증자다.", False, None, None),
            *shared_diff_entries,
            (f"jscpd 중복 보고(참고용, 차단 근거 아님): {jscpd_text}", True, None, None),
        ]
        if review_context_block:
            rc_entry = (review_context_block, True, review_context_path, review_context)
            finder1_entries.append(rc_entry)
            finder2_entries.append(rc_entry)
        if review_spec_context_block:
            rsc_entry = (review_spec_context_block, True, review_spec_context_path, review_spec_context)
            finder1_entries.append(rsc_entry)
            finder2_entries.append(rsc_entry)
        finder1_tail = [
            "필수 검토 체크리스트(파일 수정 금지):",
            "1. 전체 변경 열람: 인라인 diff가 잘린 경우 반드시 전체 diff 파일과 changed_files의 모든 파일을 직접 읽은 뒤 판정하고, 실제 검토한 파일들을 evidence에 기재하라.",
            "2. 삭제된 가드·실행 순서 회귀 감사: diff에서 삭제(`-`)되거나 이동된 조건문·기능 비활성화 가드(`if not <service>:` / `and <pool>`), 요청 크기 상한, 인증/Origin 검사, 락 순서를 빠짐없이 대조하라. 특히 비활성화된 기능이나 거부될 요청이 대용량 본문을 먼저 읽거나 압축 해제한 뒤에야 503/403/413을 반환하는 순서 회귀(DoS)는 반드시 BLOCKER 또는 SHOULD_FIX로 보고하라.",
            "3. 교차 경계 수명주기·계약 대조: 서버 엔드포인트, 스트림(SSE/WebSocket/HTTP), 캐시 헤더, 입력 검증 규칙을 변경했다면 반드시 반대편 클라이언트·호출자·하위 서비스 파일까지 직접 열어 확인하라. (a) 서버의 정상적 주기적 스트림 종료(EOF/timeout)를 클라이언트가 오류로 카운트해 재연결을 포기하거나 폴링으로 영구 강등시키는지, (b) HTTP 계층과 서비스/풀 계층의 입력 검증 규칙(길이·정규식·타입)이 불일치하는지, (c) 서버 캐시 헤더(Cache-Control/ETag/304)와 클라이언트/SW 캐시가 충돌하는지 검증하라.",
            "4. 저장소 정책·명세(OpenSpec 등) 준수: review_context에 명시된 필수 계약(예: observable behavior/contract 변경 시 OpenSpec 문서 추가)이 명시적 면제 없이 누락되었으면 SHOULD_FIX로 보고하라. 또한 주입된 OpenSpec 계약(review_spec_context)의 기존 요구사항·설계 철학을 승인된 명세 변경 없이 코드 변경이 위반·모순하는 경우 반드시 BLOCKER로 보고하라.",
            *([MERGE_RULES, FINDER_RULES] if merge else [_SANDBOX_NOTE]),
        ]
        finder2_tail = [
            "필수 검토 체크리스트(파일 수정 금지):",
            "1. 전체 변경 열람: 인라인 diff가 잘린 경우 반드시 전체 diff 파일과 changed_files의 모든 파일을 직접 읽은 뒤 판정하고, 실제 검토한 파일들을 evidence에 기재하라.",
            "2. 교차 파일 정책 중복 감사: changed_files 내부의 정책 중복·불일치와, 이번 변경으로 인해 기존 형제 핸들러/모듈·호출자와의 전송·캐싱·압축·프레이밍·입력검증 계약이 새로 깨지거나 모순·회귀·보안/무결성 위반이 발생하는 교차 경계 결함은 SHOULD_FIX(또는 BLOCKER)로 보고하라. 단, 이번 변경이 수정하지 않은 기존 형제 파일(base==head)에 원래부터 존재하던 정책 분산·중복 정리나 추가 단일 소유자화 리팩터링은 이번 변경으로 새로 깨지거나 계약이 모순되지 않는 한 SHOULD_FIX로 차단하지 말고 병합 검수에서는 FOLLOW_UP으로 기록하라.",
            "3. SOLID·의존 경계·YAGNI 및 명세 정합성: 불필요한 추상화/오버엔지니어링을 지적하되, review_context의 아키텍처 소유권 및 필수 문서/OpenSpec 계약 누락도 함께 점검하라.",
            *([MERGE_RULES, FINDER_RULES] if merge else [_SANDBOX_NOTE]),
        ]
        finder1_entries.extend((line, False, None, None) for line in finder1_tail)
        finder2_entries.extend((line, False, None, None) for line in finder2_tail)
        if preflight_context_block:
            pf_entry = (preflight_context_block, True, preflight_context_path, preflight_context_raw)
            finder1_entries.append(pf_entry)
            finder2_entries.append(pf_entry)
        if comparison_entries:
            finder1_entries.extend(comparison_entries)
            finder2_entries.extend(comparison_entries)
        schema_entry = (
            f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_pkg()._verifier_schema_hint()}",
            False, None, None,
        )
        finder1_entries.append(schema_entry)
        finder2_entries.append(schema_entry)
        prompts = {
            "finder1": _finalize_bounded_prompt(
                finder1_entries, max_bytes=MAX_CLI_PROMPT_BYTES, overflow_path=_artifact_path("prompt-finder1", "txt"),
            ),
            "finder2": _finalize_bounded_prompt(
                finder2_entries, max_bytes=MAX_CLI_PROMPT_BYTES, overflow_path=_artifact_path("prompt-finder2", "txt"),
            ),
        }

        jobs = []
        for fkey in pending_finders:
            att = next_attempt_fn(conn, run_id, f"verify:{role}:{fkey}")
            jobs.append((fkey, att, prompts[fkey]))

        max_workers = max(1, min(config.max_parallel_verifiers, len(jobs)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                (fkey, att, pool.submit(_pkg()._run_fresh_verifier_cli, config, run, f"verify:{role}:{fkey}", candidates[fkey], pr, att, now_fn))
                for fkey, att, pr in jobs
            ]
            raw_outcomes = [(fkey, att, fut.result()) for fkey, att, fut in futs]

        needs_retry = False
        failed_finders: list[tuple[str, str]] = []
        for fkey, att, (st, fn, res) in raw_outcomes:
            res = _normalize_review_verdict(res)
            cand = candidates[fkey]
            attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:{fkey}", att, cand, st, fn, res,
                                                               review=prepared.binding))
            if res.status == "ok":
                if isinstance(res.structured_output, dict) and (merge or _matches_revision(res.structured_output, run, ctx)):
                    finders_done[fkey] = sanitize_utf8_value(res.structured_output)
                else:
                    failed_finders.append((fkey, "checked_sha_mismatch"))
            elif retry_provider(config, run_id, ctx, role, cand, res, fn):
                needs_retry = True
            else:
                failed_finders.append((fkey, res.error_detail or res.status))

        sub["finders"] = finders_done
        if verifier_scope_required(ctx):
            sub["verifier_scope"] = verifier_scope_id(ctx)
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps

        if needs_retry:
            return attempt_records, "retry", None
        if failed_finders:
            failure_reasons = [f"review_status=incomplete: {fkey} failed ({err})" for fkey, err in failed_finders]
            failed_summary = "\n".join(f"Failed finder: {fkey} ({err})" for fkey, err in failed_finders)
            _record_incomplete_deep_review(
                config,
                run,
                ctx,
                role,
                finders_done,
                failure_reasons=failure_reasons,
                failed_unverified=[f"{role}:{fkey}" for fkey, _ in failed_finders],
                status_lines=[
                    f"finder1={'completed' if 'finder1' in finders_done else 'failed'}",
                    f"finder2={'completed' if 'finder2' in finders_done else 'failed'}",
                    "",
                    failed_summary,
                ],
                next_action="inspect finder logs and re-run deep code review",
            )
            return attempt_records, "done", None

    # Both Finders completed -> skip Parent Synthesizer on unanimous clean pass when inline diff was not truncated.
    f1 = finders_done["finder1"]
    f2 = finders_done["finder2"]
    unanimous_clean_pass = (
        not merge and bool(spec.get("skip_synth_on_clean_pass", True))
        and not diff_bundle.get("inline_truncated")
        and not diff_bundle.get("file_truncated")
        and f1.get("verdict") == "pass"
        and f2.get("verdict") == "pass"
        and all(any(isinstance(item, str) and item.strip() for item in finder.get("evidence") or [])
                for finder in (f1, f2))
        and not (f1.get("findings") or [])
        and not (f2.get("findings") or [])
        and not (f1.get("unverified_items") or [])
        and not (f2.get("unverified_items") or [])
    )
    if unanimous_clean_pass:
        if inputs_changed():
            return _changed_checkout(run, ctx, role, attempt_records)
        merged_ev: list[str] = []
        extra_ev = [diff_bundle["jscpd_note"]] if diff_bundle.get("jscpd_note") else []
        for item in [*(f1.get("evidence") or []), *(f2.get("evidence") or []), *extra_ev, str(report_path)]:
            if isinstance(item, str) and item and item not in merged_ev:
                merged_ev.append(item)
        merged_unverified: list[str] = []
        for item in [*(f1.get("unverified_items") or []), *(f2.get("unverified_items") or [])]:
            if isinstance(item, str) and item and item not in merged_unverified:
                merged_unverified.append(item)
        _write_text_atomic(
            report_path,
            f"review_status=complete\n"
            f"task_id={run['task_id']}\n"
            f"revision={run['base_sha']}..{run['current_sha']}\n"
            f"review_revision={review_rev_str}\n"
            f"diff_chars={diff_bundle['total_chars']}\n"
            f"changed_files_count={len(changed_files)}\n"
            f"finder1=completed\n"
            f"finder2=completed\n"
            f"synthesizer=skipped_unanimous_clean_pass\n"
            f"verdict=pass\n\n"
            f"## Findings\n- (none)\n",
        )
        results = _as_dict(ctx.get("verification_results"))
        results[role] = sanitize_utf8_value(stamp_verifier_result(ctx, {
            "role": role,
            "verdict": "pass",
            "findings": [],
            "checked_sha": run["current_sha"],
            "evidence": merged_ev,
            "unverified_items": merged_unverified,
            "next_action": None,
            "review_base_sha": effective_base_sha,
            "changed_files_count": len(changed_files),
            "synthesizer_skipped": True,
        }))
        ctx["verification_results"] = results
        return attempt_records, "done", None

    # Persist completed work and refresh live routes before synthesis.
    if attempt_records and ("selection" in spec or ctx.get("readiness_path") or ctx.get("catalog_path")):
        return attempt_records, "retry", None

    # Otherwise run Parent Synthesizer
    cand = pick_candidate_fn(ctx, {**spec, "substep": "synth"})
    if cand is None:
        return attempt_records, "no_candidate", None

    synth_att = next_attempt_fn(conn, run_id, f"verify:{role}:synth")
    if diff_bundle.get("file_truncated"):
        synth_diff_banner = (
            f"[WARNING: FULL DIFF SNAPSHOT TRUNCATED — diff body is not included inline for Synthesizer "
            f"({diff_bundle['total_chars']} chars across {len(changed_files)} changed file(s)). "
            f"Read {diff_path}, {changed_files_path}, and {diff_stat_path} directly before judging!]"
        )
    elif diff_bundle.get("inline_truncated"):
        synth_diff_banner = (
            f"[WARNING: INLINE DIFF TRUNCATED — diff body is not included inline for Synthesizer "
            f"({diff_bundle['total_chars']} chars across {len(changed_files)} changed file(s)). "
            f"Read the full diff snapshot file ({diff_path}), {changed_files_path}, and {diff_stat_path} directly before judging!]"
        )
    else:
        synth_diff_banner = (
            f"[Diff body is not included inline for Synthesizer ({diff_bundle['total_chars']} chars across "
            f"{len(changed_files)} changed file(s)). Read the full diff snapshot file ({diff_path}), {changed_files_path}, and {diff_stat_path} directly.]"
        )
    finder1_snapshot = _artifact_path("finder1", "json")
    finder2_snapshot = _artifact_path("finder2", "json")
    finder1_inline = _format_inline_finder_output(
        "Finder 1 (정확성·회귀·교차경계)", finders_done["finder1"], finder1_snapshot, MAX_INLINE_FINDER_BYTES,
    )
    finder2_inline = _format_inline_finder_output(
        "Finder 2 (재사용·설계·중복)", finders_done["finder2"], finder2_snapshot, MAX_INLINE_FINDER_BYTES,
    )
    finder1_full_json = json.dumps(finders_done["finder1"], ensure_ascii=False, indent=2)
    finder2_full_json = json.dumps(finders_done["finder2"], ensure_ascii=False, indent=2)
    synth_entries: list[tuple[str, bool, Path | None, str | None]] = [
        ("역할: Code Reviewer 종합기(Synthesizer). 두 독립 Finder의 결과를 원본 diff 및 요구사항과 대조해 중복 제거 후 최종 판정하라.", False, None, None),
        (f"task_id={run['task_id']}, task_revision={run['base_sha']}..{run['current_sha']}, review_revision={review_rev_str}", False, None, None),
        (goal_inline, True, task_snapshot_path, task_full_json),
        (acceptance_inline, True, task_snapshot_path, task_full_json),
        (f"실제 변경 파일 목록(changed_files, {len(changed_files)}개): {inline_changed_files}", True, changed_files_path, None),
        (f"전체 변경 파일 목록 파일: {changed_files_path}", False, None, None),
        (f"diff 요약(git diff --stat):\n{inline_diff_stat}", True, diff_stat_path, None),
        (f"전체 diff 요약 파일: {diff_stat_path}", False, None, None),
        (f"전체 diff 스냅샷 파일: {diff_path}", False, None, None),
        (synth_diff_banner, False, None, None),
        (finder1_inline, True, finder1_snapshot, finder1_full_json),
        (finder2_inline, True, finder2_snapshot, finder2_full_json),
    ]
    if review_context_block:
        synth_entries.append((review_context_block, True, review_context_path, review_context))
    if review_spec_context_block:
        synth_entries.append((review_spec_context_block, True, review_spec_context_path, review_spec_context))
    synth_tail = [
        "판정 규칙: BLOCKER 또는 SHOULD_FIX 항목이 1건이라도 있으면 verdict='fail', 둘 다 0건이고 범위 내 코드/diff 검토를 완료했으면 verdict='pass'. 승인된 명세 변경 없이 코드 변경이 주입된 OpenSpec 계약(review_spec_context)의 기존 요구사항·설계 철학을 위반·모순하는 경우 반드시 BLOCKER로 판정하라. 반드시 전체 diff 스냅샷 파일(diff_path)과 changed_files의 모든 변경 파일을 직접 열어 두 Finder가 changed_files 전체를 실제로 검토했는지 evidence로 대조하고, 누락된 파일이나 교차 경계(클라이언트↔서버 수명주기, 삭제된 가드/본문 읽기 순서, 중복 검증/캐시 정책, 필수 OpenSpec)가 보이면 직접 확인해 반영하라.",
        "findings의 BLOCKER:/SHOULD_FIX:/NIT: 항목에는 file:line 근거를 적을 것. SHOULD_FIX는 구체적인 정확성·회귀·보안·교차경계 불일치·changed_files 내부 정책 중복·문서화된 계약 결함을 근거로 해야 하며, 이번 변경이 건드리지 않은 기존 형제 파일(base==head)에 원래부터 존재하던 정책 분산·단일 소유자화 리팩터링(이번 변경으로 새로 깨지거나 계약이 모순되지 않는 경우)은 SHOULD_FIX가 아니라 병합 검수에서 FOLLOW_UP으로 분류하고, 요청하지 않은 기능을 요구하거나 기존 fallback 계약을 뒤집는 요구를 결함으로 삼지 말 것. 파일은 수정하지 말 것.",
        *([MERGE_RULES, SYNTH_RULES] if merge else [_SANDBOX_NOTE]),
    ]
    synth_entries.extend((line, False, None, None) for line in synth_tail)
    if preflight_context_block:
        synth_entries.append((preflight_context_block, True, preflight_context_path, preflight_context_raw))
    if comparison_entries:
        synth_entries.extend(comparison_entries)
    synth_entries.append((
        f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_pkg()._verifier_schema_hint()}",
        False, None, None,
    ))
    synth_prompt = _finalize_bounded_prompt(
        synth_entries, max_bytes=MAX_CLI_PROMPT_BYTES, overflow_path=_artifact_path("prompt-synth", "txt"),
    )
    st, fn, res = _pkg()._run_fresh_verifier_cli(config, run, f"verify:{role}:synth", cand, synth_prompt, synth_att, now_fn)
    res = _normalize_review_verdict(res)
    attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:synth", synth_att, cand, st, fn, res,
                                                       review=prepared.binding))

    if retry_provider(config, run_id, ctx, role, cand, res, fn):
        return attempt_records, "retry", None

    if res.status != "ok" or not _matches_revision(res.structured_output, run, ctx):
        err = (res.error_detail or res.status) if res.status != "ok" else "checked_sha_mismatch"
        _record_incomplete_deep_review(
            config,
            run,
            ctx,
            role,
            finders_done,
            failure_reasons=[f"review_status=incomplete: synthesizer failed ({err})"],
            failed_unverified=[f"{role}:synth"],
            status_lines=[
                "finder1=completed",
                "finder2=completed",
                f"synthesizer=failed ({err})",
            ],
            next_action="inspect synthesizer logs",
        )
        return attempt_records, "done", None

    if inputs_changed():
        return _changed_checkout(run, ctx, role, attempt_records)
    results = _as_dict(ctx.get("verification_results"))

    synth_out = dict(sanitize_utf8_value(res.structured_output))
    synth_out.pop("incomplete_reason", None)
    if merge:
        enforce_merge_findings(
            run["repo_root"], effective_base_sha, run["current_sha"], finders_done, synth_out,
            changed_files=changed_files,
        )
        synth_out["merge_findings_version"] = MERGE_FINDINGS_VERSION
    findings_md = "\n".join(f"- {item}" for item in synth_out.get("findings", [])) or "- (none)"
    if synth_out.get("unverified_items"):
        findings_md += "\n\n## Unverified Items\n" + "\n".join(
            f"- {item}" for item in synth_out["unverified_items"]
        )
    if synth_out.get("follow_ups"):
        findings_md += "\n\n## Follow-ups\n" + "\n".join(
            f"- {key}: {row['finding']}" for key, row in synth_out["follow_ups"].items()
        )
    if diff_bundle.get("jscpd_note"):
        jscpd_line = f"jscpd_note={diff_bundle['jscpd_note']}\n"
    else:
        jscpd_line = ""
    _write_text_atomic(
        report_path,
        f"review_status=complete\n"
        f"task_id={run['task_id']}\n"
        f"revision={run['base_sha']}..{run['current_sha']}\n"
        f"review_revision={review_rev_str}\n"
        f"diff_chars={diff_bundle['total_chars']}\n"
        f"changed_files_count={len(changed_files)}\n"
        f"finder1=completed\n"
        f"finder2=completed\n"
        f"{jscpd_line}"
        f"verdict={synth_out['verdict']}\n\n"
        f"## Findings\n{findings_md}\n",
    )
    ev = list(synth_out.get("evidence") or [])
    if diff_bundle.get("jscpd_note") and diff_bundle["jscpd_note"] not in ev:
        ev.append(diff_bundle["jscpd_note"])
    if str(report_path) not in ev:
        ev.append(str(report_path))
    synth_out["evidence"] = ev
    synth_out["role"] = role
    synth_out["review_base_sha"] = effective_base_sha
    synth_out["changed_files_count"] = len(changed_files)
    results[role] = sanitize_utf8_value(stamp_verifier_result(ctx, synth_out))
    if merge:
        _archive_rechecked_defects(ctx, role, results[role], expected_sha=run["current_sha"], changed_files=changed_files)
    ctx["verification_results"] = results
    return attempt_records, "done", None
