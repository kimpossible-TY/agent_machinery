"""Deep multi-pass code review strategy (`code-review-deep`)."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys

from ..adapters.base import sanitize_utf8_value
from ..config import RunnerConfig
from ..preflight import review_evidence_lines
from .. import store
from .common import _merge_artifact_filename, _write_text_atomic
from .merge_findings import (
    FINDER_RULES,
    MERGE_FINDINGS_VERSION,
    MERGE_RULES,
    SYNTH_RULES,
    collect_blocking_findings,
    collect_merge_finder_defects,
    collect_unverified_items,
    enforce_merge_findings,
)

MAX_CLI_PROMPT_BYTES = 96 * 1024  # Strictly under Linux MAX_ARG_STRLEN (128 KiB) with headroom for CLI flags + NUL
MAX_INLINE_CHANGED_FILES_BYTES = 6 * 1024
MAX_INLINE_DIFF_STAT_BYTES = 6 * 1024
MAX_INLINE_FINDER_BYTES = 16 * 1024
MAX_INLINE_CONTEXT_BYTES = 12 * 1024
MAX_INLINE_PREFLIGHT_BYTES = 4 * 1024
MAX_INLINE_TASK_BYTES = 4 * 1024

_SANDBOX_NOTE = (
    "읽기 전용 샌드박스 규칙: 임시 파일 생성, 소켓 바인딩, 선택적 외부 도구가 필요한 테스트를 직접 실행하지 못한 "
    "사실은 unverified_items에 참고 사항으로만 기록하라. 테스트 실행 검증은 code-tester와 GATING이 담당한다. "
    "이 사유만으로 verdict를 'unverified'로 내리지 말고 코드 검수가 완료되고 차단 결함이 없으면 'pass'로 판정하라."
)


def _pkg():
    return sys.modules[__package__]


def _utf8_bytes(text: str) -> bytes:
    return text.encode("utf-8", errors="replace")


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = _utf8_bytes(text)
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8"), False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _format_inline_path_list(
    paths: list[str],
    max_bytes: int,
    full_file_path: Path | None = None,
    *,
    max_items: int | None = None,
) -> str:
    preview: list[str] = []
    used = 2
    limit = len(paths) if max_items is None else min(len(paths), max_items)
    for item in paths[:limit]:
        safe_item = sanitize_utf8_value(item)
        piece = json.dumps(safe_item, ensure_ascii=False)
        extra = len(_utf8_bytes(piece)) + (2 if preview else 0)
        if preview and used + extra > max_bytes:
            break
        if not preview and used + extra > max_bytes:
            clipped, _ = _truncate_utf8(safe_item, max(64, max_bytes - 16))
            preview.append(clipped + "...")
            break
        preview.append(safe_item)
        used += extra
    rendered = json.dumps(preview, ensure_ascii=False)
    omitted = len(paths) - len(preview)
    if omitted > 0:
        ref = f" — 전체 목록은 {full_file_path}에서 직접 확인하라" if full_file_path else ""
        return f"{rendered} ... ({omitted}개 생략{ref})"
    return rendered


def _format_inline_diff_stat(diff_stat: str, max_bytes: int, full_file_path: Path | None = None) -> str:
    clipped, truncated = _truncate_utf8(diff_stat, max_bytes)
    if not truncated:
        return clipped
    ref = f" — 전체 요약은 {full_file_path}에서 직접 확인하라" if full_file_path else ""
    return f"{clipped}\n... [DIFF STAT TRUNCATED at {max_bytes} UTF-8 bytes{ref}]"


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


def _format_inline_text_block(
    header: str,
    body: str,
    snapshot_path: Path,
    max_bytes: int,
    *,
    tag: str,
    snapshot_content: str | None = None,
) -> tuple[str, bool]:
    """Format a text context section within max_bytes UTF-8, offloading full text to snapshot_path if needed."""
    full_block = sanitize_utf8_value(f"{header}\n{body}" if header else body)
    if len(_utf8_bytes(full_block)) <= max_bytes:
        return full_block, False
    snapshot_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    to_write = body if snapshot_content is None else snapshot_content
    _write_text_atomic(snapshot_path, to_write if to_write.endswith("\n") else to_write + "\n")
    notice = f"\n... [{tag} TRUNCATED — 반드시 {snapshot_path}를 직접 읽어 전체 내용을 확인하라]"
    prefix = sanitize_utf8_value(f"{header}\n") if header else ""
    budget = max(256, max_bytes - len(_utf8_bytes(prefix)) - len(_utf8_bytes(notice)))
    clipped, _ = _truncate_utf8(body, budget)
    return f"{prefix}{clipped}{notice}", True


def _finalize_bounded_prompt(
    entries: list[tuple[str, bool, Path | None, str | None]],
    *,
    max_bytes: int,
    overflow_path: Path,
) -> str:
    """Assemble prompt sections strictly within max_bytes UTF-8 bytes.

    Each entry is (text, shrinkable, offload_path, full_text). When the assembled
    prompt exceeds max_bytes, shrinkable sections are trimmed proportionally after
    persisting their full text to offload_path. If fixed sections alone exceed
    max_bytes, the complete prompt is saved to overflow_path and a compact pointer
    prompt <= max_bytes is returned.
    """
    safe_entries = [(sanitize_utf8_value(text), shrinkable, offload_path, full_text) for text, shrinkable, offload_path, full_text in entries]
    full_prompt = "\n".join(text for text, *_ in safe_entries)
    if len(_utf8_bytes(full_prompt)) <= max_bytes:
        return full_prompt

    shrink_indices: list[int] = []
    notices: dict[int, str] = {}
    for idx, (_text, shrinkable, offload_path, full_text) in enumerate(safe_entries):
        if not shrinkable:
            continue
        if offload_path is not None and full_text is not None:
            offload_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _write_text_atomic(offload_path, full_text if full_text.endswith("\n") else full_text + "\n")
        ref = f" — 전체 내용은 {offload_path}에서 직접 확인하라" if offload_path else ""
        notices[idx] = f"\n... [PROMPT SECTION TRUNCATED{ref}]"
        shrink_indices.append(idx)

    if shrink_indices:
        fixed_bytes = max(0, len(safe_entries) - 1)
        shrink_sizes: dict[int, int] = {}
        for idx, (text, shrinkable, *_rest) in enumerate(safe_entries):
            b = len(_utf8_bytes(text))
            if shrinkable:
                shrink_sizes[idx] = b
                fixed_bytes += len(_utf8_bytes(notices[idx]))
            else:
                fixed_bytes += b

        available = max_bytes - fixed_bytes
        if available >= 0:
            total_shrink = sum(shrink_sizes.values())
            rendered: list[str] = []
            remaining_avail = available
            remaining_total = total_shrink
            for idx, (text, shrinkable, *_rest) in enumerate(safe_entries):
                if not shrinkable:
                    rendered.append(text)
                    continue
                cur_size = shrink_sizes[idx]
                if remaining_total <= 0 or remaining_avail <= 0:
                    alloc = 0
                else:
                    alloc = min(cur_size, (remaining_avail * cur_size) // remaining_total)
                remaining_total -= cur_size
                if alloc >= cur_size:
                    rendered.append(text)
                    remaining_avail -= cur_size
                else:
                    clipped, _ = _truncate_utf8(text, alloc)
                    piece = f"{clipped}{notices[idx]}" if clipped else notices[idx].lstrip("\n")
                    rendered.append(piece)
                    remaining_avail -= len(_utf8_bytes(clipped))
            candidate = "\n".join(rendered)
            if len(_utf8_bytes(candidate)) <= max_bytes:
                return candidate

    overflow_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_text_atomic(overflow_path, full_prompt + "\n")
    role_header = safe_entries[0][0] if safe_entries else "역할: Code Reviewer"
    schema_line = safe_entries[-1][0] if len(safe_entries) > 1 else ""
    pointer = (
        f"[PROMPT OFFLOADED DUE TO CLI ARG SIZE LIMIT] "
        f"반드시 전체 검수 지시 파일({overflow_path})을 직접 열어 처음부터 끝까지 읽은 뒤 모든 규칙과 출력 계약을 준수해 판정하라."
    )
    compact_parts = [role_header, pointer]
    if schema_line and schema_line != role_header:
        compact_parts.append(schema_line)
    compact = "\n".join(compact_parts)
    if len(_utf8_bytes(compact)) <= max_bytes:
        return compact
    clipped, _ = _truncate_utf8(compact, max_bytes)
    return clipped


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
    reports_dir = run_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_path = reports_dir / "code-review-deep.md"
    merge = ctx.get("merge_candidate")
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
    if merge:
        changed_paths = (ctx.get("verification_plan") or {}).get("changed_paths")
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
    findings_md = "\n".join(f"- {item}" for item in combined_findings)
    unverified_md = "\n".join(f"- {item}" for item in unverified_items)
    header = "\n".join([
        "review_status=incomplete",
        f"task_id={run['task_id']}",
        f"revision={run['base_sha']}..{run['current_sha']}",
        *status_lines,
    ])
    _write_text_atomic(
        report_path,
        f"{header}\n\n## Findings\n{findings_md}\n\n## Unverified Items\n{unverified_md}\n",
    )
    results = dict(ctx.get("verification_results") or {})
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
    results[role] = sanitize_utf8_value(entry)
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
    substeps = ctx.get("verifier_substeps") or {}
    results = ctx.get("verification_results") or {}
    for spec in specs:
        if spec.get("strategy") != "code-review-deep":
            continue
        role = spec["role"]
        if role in results:
            continue
        sub = substeps.get(role) or {}
        finders_done = sub.get("finders") or {}
        if not finders_done:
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
        )

def _run_code_review_deep(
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
    task = ctx["task_snapshot"]
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = run_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_path = reports_dir / "code-review-deep.md"

    substeps = dict(ctx.get("verifier_substeps") or {})
    sub = dict(substeps.get(role) or {"finders": {}})
    finders_done = dict(sub.get("finders") or {})

    try:
        profile = _pkg().repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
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
    if merge and (effective_base_sha != merge["base_sha"] or run["current_sha"] != merge["candidate_sha"]):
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

    ctx["review_base_sha"] = effective_base_sha
    review_rev_str = f"{effective_base_sha}..{run['current_sha']}"
    reason = None
    try:
        diff_bundle = _pkg()._capture_diff_bundle(
            config, run, spec, run_dir, diff_base_sha=effective_base_sha, merge=bool(merge),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        if not merge:
            raise
        reason = "merge_review_diff_incomplete"
    else:
        if merge and diff_bundle.get("file_truncated"):
            reason = "merge_review_full_diff_truncated"
        elif merge and diff_bundle["changed_files"] != ctx["verification_plan"].get("changed_paths"):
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
        write_paths_list, MAX_INLINE_CHANGED_FILES_BYTES, write_paths_snapshot,
    )
    if "생략" in inline_write_paths:
        log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_text_atomic(write_paths_snapshot, write_paths_json + "\n")
    inline_changed_files = _format_inline_path_list(
        changed_files,
        MAX_INLINE_CHANGED_FILES_BYTES,
        changed_files_path,
        max_items=None if merge else 200,
    )
    inline_diff_stat = _format_inline_diff_stat(diff_stat, MAX_INLINE_DIFF_STAT_BYTES, diff_stat_path)

    review_context = _pkg().repo_profile.load_review_context_excerpt(Path(run["repo_root"]), profile)
    review_context_path = _artifact_path("context", "txt")
    review_context_block = None
    if review_context:
        review_context_block, _ = _format_inline_text_block(
            "저장소 설계·운영 불변식(review_context) — 아래 문서는 이 저장소의 권위 있는 설계·운영 불변식이다. "
            "이 불변식을 위반하거나 뒤집는 변경을 절대 요구하지 말고, 반대로 변경 사항이 이 문서의 필수 규칙(예: OpenSpec 변경, 계약/보안 경계)을 빠뜨렸는지는 반드시 점검할 것:",
            review_context,
            review_context_path,
            MAX_INLINE_CONTEXT_BYTES,
            tag="REVIEW CONTEXT",
        )

    review_spec_context = _pkg().repo_profile.load_review_spec_context_excerpt(
        Path(run["repo_root"]),
        profile,
        changed_files,
    )
    review_spec_context_path = _artifact_path("spec-context", "txt")
    review_spec_context_block = None
    if review_spec_context:
        review_spec_context_block, _ = _format_inline_text_block(
            "관련 OpenSpec 계약(review_spec_context) — 아래 OpenSpec 명세는 변경된 파일 영역에 적용되는 기존 요구사항 및 설계 철학 계약이다. "
            "승인된 명세 변경 없이 코드 변경이 아래 OpenSpec 계약이나 설계 철학을 위반·모순하는 경우, 단순 참고가 아닌 반드시 BLOCKER로 보고하고 해당 OpenSpec 파일·조항을 근거로 인용할 것:",
            review_spec_context,
            review_spec_context_path,
            MAX_INLINE_CONTEXT_BYTES,
            tag="REVIEW SPEC CONTEXT",
        )

    preflight_context = review_evidence_lines(
        ctx.get("verification_preflight"), effective_base_sha, run["current_sha"],
    )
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

    pending_finders = [k for k in ("finder1", "finder2") if k not in finders_done]
    attempt_records: list[_pkg().store.AttemptRecord] = []

    if pending_finders:
        cand = pick_candidate_fn(ctx, spec)
        if cand is None:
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
            "2. 교차 파일 정책 중복 감사: changed_files 전체와 형제 핸들러/모듈 간에 전송·캐싱·압축·프레이밍·입력검증 정책이 중복 구현되거나 서로 다른 기준으로 분산되지 않았는지 대조하고, 단일 소유자(single owner)로 통합해야 할 중복이나 불일치는 SHOULD_FIX로 보고하라.",
            "3. SOLID·의존 경계·YAGNI 및 명세 정합성: 불필요한 추상화/오버엔지니어링을 지적하되, review_context의 아키텍처 소유권 및 필수 문서/OpenSpec 계약 누락도 함께 점검하라.",
            *([MERGE_RULES, FINDER_RULES] if merge else [_SANDBOX_NOTE]),
        ]
        finder1_entries.extend((line, False, None, None) for line in finder1_tail)
        finder2_entries.extend((line, False, None, None) for line in finder2_tail)
        if preflight_context_block:
            pf_entry = (preflight_context_block, True, preflight_context_path, preflight_context_raw)
            finder1_entries.append(pf_entry)
            finder2_entries.append(pf_entry)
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
                (fkey, att, pool.submit(_pkg()._run_fresh_verifier_cli, config, run, f"verify:{role}:{fkey}", cand, pr, att, now_fn))
                for fkey, att, pr in jobs
            ]
            raw_outcomes = [(fkey, att, fut.result()) for fkey, att, fut in futs]

        needs_retry = False
        failed_finders: list[tuple[str, str]] = []
        for fkey, att, (st, fn, res) in raw_outcomes:
            attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:{fkey}", att, cand, st, fn, res))
            if res.status == "ok":
                finders_done[fkey] = sanitize_utf8_value(res.structured_output)
            elif res.status in ("quota_429", "auth_error"):
                _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, fn)
                needs_retry = True
            else:
                failed_finders.append((fkey, res.error_detail or res.status))

        sub["finders"] = finders_done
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
        and not (f1.get("findings") or [])
        and not (f2.get("findings") or [])
        and not (f1.get("unverified_items") or [])
        and not (f2.get("unverified_items") or [])
    )
    if unanimous_clean_pass:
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
        results = dict(ctx.get("verification_results") or {})
        results[role] = sanitize_utf8_value({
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
        })
        ctx["verification_results"] = results
        return attempt_records, "done", None

    # Otherwise run Parent Synthesizer
    cand = pick_candidate_fn(ctx, spec)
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
        "findings의 BLOCKER:/SHOULD_FIX:/NIT: 항목에는 file:line 근거를 적을 것. SHOULD_FIX는 구체적인 정확성·회귀·보안·교차경계 불일치·정책 중복·문서화된 계약 결함을 근거로 해야 하며, 요청하지 않은 기능을 요구하거나 기존 fallback 계약을 뒤집는 요구를 결함으로 삼지 말 것. 파일은 수정하지 말 것.",
        *([MERGE_RULES, SYNTH_RULES] if merge else [_SANDBOX_NOTE]),
    ]
    synth_entries.extend((line, False, None, None) for line in synth_tail)
    if preflight_context_block:
        synth_entries.append((preflight_context_block, True, preflight_context_path, preflight_context_raw))
    synth_entries.append((
        f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_pkg()._verifier_schema_hint()}",
        False, None, None,
    ))
    synth_prompt = _finalize_bounded_prompt(
        synth_entries, max_bytes=MAX_CLI_PROMPT_BYTES, overflow_path=_artifact_path("prompt-synth", "txt"),
    )
    st, fn, res = _pkg()._run_fresh_verifier_cli(config, run, f"verify:{role}:synth", cand, synth_prompt, synth_att, now_fn)
    attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:synth", synth_att, cand, st, fn, res))

    if res.status in ("quota_429", "auth_error"):
        _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, fn)
        return attempt_records, "retry", None

    if res.status != "ok":
        err = res.error_detail or res.status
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

    results = dict(ctx.get("verification_results") or {})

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
    results[role] = sanitize_utf8_value(synth_out)
    ctx["verification_results"] = results
    return attempt_records, "done", None
