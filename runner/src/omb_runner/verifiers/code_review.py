"""Deep multi-pass code review strategy (`code-review-deep`)."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
from pathlib import Path
import sys
from typing import Callable

from ..config import RunnerConfig
from .common import _matches_revision, capture_review_diff, report_directory, review_fingerprint
from ..preflight import review_evidence_lines
from ..review_locations import has_actionable_findings
from .. import review_capture, store

def _pkg():
    return sys.modules[__package__]

_FINDERS = ("finder1", "finder2")


def _normalize_review_verdict(result):
    report = result.structured_output or {}
    if result.status == "ok" and report.get("verdict") == "pass" and has_actionable_findings(report):
        return replace(result, structured_output={**report, "verdict": "fail"})
    return result


@dataclass(frozen=True)
class PreparedReview:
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
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = report_directory(run_dir, run, spec)
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_path = reports_dir / "code-review-deep.md"

    substeps = dict(ctx.get("verifier_substeps") or {})
    sub = dict(substeps.get(role) or {"finders": {}})
    finders_done = {key: report for key, report in (sub.get("finders") or {}).items()
                    if _matches_revision(report, run, ctx)}

    try:
        profile = _pkg().repo_profile.load_run_profile(config, Path(run["repo_root"]), ctx)
    except (ValueError, OSError) as exc:
        report_path.write_text(
            f"review_status=incomplete\ntask_id={run['task_id']}\nrevision={run['base_sha']}..{run['current_sha']}\n"
            f"repo_profile_error={exc}\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [f"invalid_repo_profile: {exc}"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:repo_profile"],
            "next_action": "fix invalid or symlink repository profile and re-run review",
        }
        ctx["verification_results"] = results
        return [], "done", None

    effective_base_sha, review_base_ref, review_base_err = _pkg()._resolve_effective_review_base(run, ctx, spec, profile)
    if review_base_err or not effective_base_sha:
        report_path.write_text(
            f"review_status=incomplete\ntask_id={run['task_id']}\nrevision={run['base_sha']}..{run['current_sha']}\n"
            f"review_base_error={review_base_err}\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [review_base_err or "invalid_review_base"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:review_base"],
            "next_action": "specify a valid --review-base ref/SHA and re-run review",
        }
        ctx["verification_results"] = results
        return [], "done", None

    ctx["review_base_sha"] = effective_base_sha
    candidates = {key: pick_candidate_fn(ctx, {**spec, "substep": key})
                  for key in _FINDERS if key not in finders_done}
    if any(cand is None for cand in candidates.values()):
        return [], "no_candidate", None

    fingerprint = review_fingerprint(run, run_dir, config)
    if fingerprint is None:
        return _changed_checkout(run, ctx, role, [])
    capture_spec = spec if candidates else dict(spec, use_jscpd=False)
    diff_bundle = capture_review_diff(config, run, ctx, capture_spec, run_dir, diff_base_sha=effective_base_sha)
    if diff_bundle is None:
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
        sub = {"review_identity": identity, "finders": finders_done}
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps

    binding = review_capture.freeze(conn, config, run, ctx, spec, diff_bundle, identity, now)
    return PreparedReview(report_path, effective_base_sha, review_base_ref, candidates, finders_done,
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
    task = ctx["task_snapshot"]
    substeps = dict(ctx["verifier_substeps"])
    sub = dict(substeps[role])
    report_path, inputs_changed = prepared.report_path, prepared.inputs_changed
    effective_base_sha, review_base_ref = prepared.effective_base_sha, prepared.review_base_ref
    candidates, finders_done = prepared.candidates, prepared.finders_done
    review_context, review_spec_context = prepared.review_context, prepared.review_spec_context
    diff_bundle = prepared.diff_bundle
    diff_path = diff_bundle["diff_path"]
    diff_excerpt = diff_bundle["inline_excerpt"]
    jscpd_summary = diff_bundle["jscpd_summary"]
    changed_files = diff_bundle["changed_files"]
    diff_stat = diff_bundle["diff_stat"]
    truncation_banner = diff_bundle["truncation_banner"]
    review_rev_str = f"{effective_base_sha}..{run['current_sha']}"

    contract_source = (
        f"기존 계약 원문은 git show {ctx['merge_candidate']['base_sha']}:경로 로 확인하고 후보의 문서 변경은 diff로 검토하라.\n"
        if ctx.get("merge_candidate") else ""
    )
    review_context_block = (
        contract_source +
        "저장소 설계·운영 불변식(review_context) — 아래 문서는 이 저장소의 권위 있는 설계·운영 불변식이다. "
        "이 불변식을 위반하거나 뒤집는 변경을 절대 요구하지 말고, 반대로 변경 사항이 이 문서의 필수 규칙(예: OpenSpec 변경, 계약/보안 경계)을 빠뜨렸는지는 반드시 점검할 것:\n"
        f"{review_context}"
    ) if review_context else None

    review_spec_context_block = (
        contract_source +
        "관련 OpenSpec 계약(review_spec_context) — 아래 OpenSpec 명세는 변경된 파일 영역에 적용되는 기존 요구사항 및 설계 철학 계약이다. "
        "승인된 명세 변경 없이 코드 변경이 아래 OpenSpec 계약이나 설계 철학을 위반·모순하는 경우, 단순 참고가 아닌 반드시 BLOCKER로 보고하고 해당 OpenSpec 파일·조항을 근거로 인용할 것:\n"
        f"{review_spec_context}"
    ) if review_spec_context else None

    preflight_context = review_evidence_lines(
        ctx.get("verification_preflight"), effective_base_sha, run["current_sha"],
    )

    pending_finders = [k for k in _FINDERS if k not in finders_done]
    attempt_records: list[_pkg().store.AttemptRecord] = []

    if pending_finders:
        for key in pending_finders:
            if key not in candidates:
                candidates[key] = pick_candidate_fn(ctx, {**spec, "substep": key})
        if any(cand is None for cand in candidates.values()):
            return attempt_records, "no_candidate", None

        shared_diff_lines = [
            f"task_id={run['task_id']}, task_revision={run['base_sha']}..{run['current_sha']}, review_revision={review_rev_str}"
            + (f" (review_base={review_base_ref})" if review_base_ref else ""),
            f"원래 목표: {task['goal']}",
            f"완료 기준: {json.dumps(task['acceptance'], ensure_ascii=False)}",
            f"변경 허용 파일(write_paths): {json.dumps(task['write_paths'], ensure_ascii=False)}",
            f"변경 파일 목록 앞 200개(changed_files, {len(changed_files)}개): {json.dumps(_pkg().escape_paths(changed_files[:200]), ensure_ascii=False)}",
            f"전체 변경 경로는 {diff_bundle['paths_file']}에서 확인하고 모든 파일을 검수하라.",
            f"diff 요약(git diff --stat):\n{diff_stat}",
            f"전체 diff 스냅샷 파일: {diff_path}",
            truncation_banner,
            f"--- DIFF EXCERPT ---\n{diff_excerpt}",
        ]
        finder1_lines = [
            "역할: 독립 코드 리뷰어 Finder 1 (정확성·회귀·보안·교차경계 전담). 다른 리뷰어의 결과를 보지 않는 fresh-context 검증자다.",
            *shared_diff_lines,
        ]
        finder2_lines = [
            "역할: 독립 코드 리뷰어 Finder 2 (재사용·설계·중복·명세 전담). 다른 리뷰어의 결과를 보지 않는 fresh-context 검증자다.",
            *shared_diff_lines,
            f"jscpd 중복 보고(참고용, 차단 근거 아님): {jscpd_summary or 'none'}",
        ]
        if review_context_block:
            finder1_lines.append(review_context_block)
            finder2_lines.append(review_context_block)
        if review_spec_context_block:
            finder1_lines.append(review_spec_context_block)
            finder2_lines.append(review_spec_context_block)
        finder1_lines.extend([
            "필수 검토 체크리스트(파일 수정 금지):",
            "1. 전체 변경 열람: 인라인 diff가 잘린 경우 반드시 전체 diff 파일과 changed_files의 모든 파일을 직접 읽은 뒤 판정하고, 실제 검토한 파일들을 evidence에 기재하라.",
            "2. 삭제된 가드·실행 순서 회귀 감사: diff에서 삭제(`-`)되거나 이동된 조건문·기능 비활성화 가드(`if not <service>:` / `and <pool>`), 요청 크기 상한, 인증/Origin 검사, 락 순서를 빠짐없이 대조하라. 특히 비활성화된 기능이나 거부될 요청이 대용량 본문을 먼저 읽거나 압축 해제한 뒤에야 503/403/413을 반환하는 순서 회귀(DoS)는 반드시 BLOCKER 또는 SHOULD_FIX로 보고하라.",
            "3. 교차 경계 수명주기·계약 대조: 서버 엔드포인트, 스트림(SSE/WebSocket/HTTP), 캐시 헤더, 입력 검증 규칙을 변경했다면 반드시 반대편 클라이언트·호출자·하위 서비스 파일까지 직접 열어 확인하라. (a) 서버의 정상적 주기적 스트림 종료(EOF/timeout)를 클라이언트가 오류로 카운트해 재연결을 포기하거나 폴링으로 영구 강등시키는지, (b) HTTP 계층과 서비스/풀 계층의 입력 검증 규칙(길이·정규식·타입)이 불일치하는지, (c) 서버 캐시 헤더(Cache-Control/ETag/304)와 클라이언트/SW 캐시가 충돌하는지 검증하라.",
            "4. 저장소 정책·명세(OpenSpec 등) 준수: review_context에 명시된 필수 계약(예: observable behavior/contract 변경 시 OpenSpec 문서 추가)이 명시적 면제 없이 누락되었으면 SHOULD_FIX로 보고하라. 또한 주입된 OpenSpec 계약(review_spec_context)의 기존 요구사항·설계 철학을 승인된 명세 변경 없이 코드 변경이 위반·모순하는 경우 반드시 BLOCKER로 보고하라.",
            "읽기 전용 샌드박스 규칙: 이 리뷰어는 읽기 전용 샌드박스에서 실행되므로 임시 디렉터리 생성(tempfile/mktemp), 파일 쓰기, 로컬 소켓 바인딩, 선택적 외부 환경 설정이 필요한 테스트를 직접 실행하지 못할 수 있다. 테스트 실행 검증은 별도의 code-tester 및 GATING 단계가 담당한다. 이러한 샌드박스/환경 제약으로 테스트를 실행하지 못한 사실은 unverified_items에 참고 사항으로만 기록하고, 코드/diff 검토에서 BLOCKER나 SHOULD_FIX 결함이 0건이면 verdict를 'unverified'로 내리지 말고 'pass'로 판정할 것. BLOCKER 또는 SHOULD_FIX 항목은 가능하면 접두사 뒤에 짧은 kebab-case 결함 분류 태그(예: `BLOCKER [symlink-safety]: file.py:42 ...`)를 붙여 기록하라.",
            *preflight_context,
            f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_pkg()._verifier_schema_hint()}",
        ])
        finder2_lines.extend([
            "필수 검토 체크리스트(파일 수정 금지):",
            "1. 전체 변경 열람: 인라인 diff가 잘린 경우 반드시 전체 diff 파일과 changed_files의 모든 파일을 직접 읽은 뒤 판정하고, 실제 검토한 파일들을 evidence에 기재하라.",
            "2. 교차 파일 정책 중복 감사: changed_files 전체와 형제 핸들러/모듈 간에 전송·캐싱·압축·프레이밍·입력검증 정책이 중복 구현되거나 서로 다른 기준으로 분산되지 않았는지 대조하고, 단일 소유자(single owner)로 통합해야 할 중복이나 불일치는 SHOULD_FIX로 보고하라.",
            "3. SOLID·의존 경계·YAGNI 및 명세 정합성: 불필요한 추상화/오버엔지니어링을 지적하되, review_context의 아키텍처 소유권 및 필수 문서/OpenSpec 계약 누락도 함께 점검하라.",
            "읽기 전용 샌드박스 규칙: 이 리뷰어는 읽기 전용 샌드박스에서 실행되므로 임시 디렉터리 생성(tempfile/mktemp), 파일 쓰기, 로컬 소켓 바인딩, 선택적 외부 환경 설정이 필요한 테스트를 직접 실행하지 못할 수 있다. 테스트 실행 검증은 별도의 code-tester 및 GATING 단계가 담당한다. 이러한 샌드박스/환경 제약으로 테스트를 실행하지 못한 사실은 unverified_items에 참고 사항으로만 기록하고, 코드/diff 검토에서 BLOCKER나 SHOULD_FIX 결함이 0건이면 verdict를 'unverified'로 내리지 말고 'pass'로 판정할 것. BLOCKER 또는 SHOULD_FIX 항목은 가능하면 접두사 뒤에 짧은 kebab-case 결함 분류 태그(예: `BLOCKER [symlink-safety]: file.py:42 ...`)를 붙여 기록하라.",
            *preflight_context,
            f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_pkg()._verifier_schema_hint()}",
        ])
        prompts = {
            "finder1": "\n".join(finder1_lines),
            "finder2": "\n".join(finder2_lines),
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
        failed_finder = None
        for fkey, att, (st, fn, res) in raw_outcomes:
            res = _normalize_review_verdict(res)
            cand = candidates[fkey]
            attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:{fkey}", att, cand, st, fn, res,
                                                               review=prepared.binding))
            if res.status == "ok":
                if _matches_revision(res.structured_output, run, ctx):
                    finders_done[fkey] = res.structured_output
                else:
                    failed_finder = (fkey, "checked_sha_mismatch")
            elif res.status in ("quota_429", "auth_error"):
                _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, fn)
                needs_retry = True
            else:
                failed_finder = (fkey, res.error_detail or res.status)

        sub["finders"] = finders_done
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps

        if needs_retry:
            return attempt_records, "retry", None
        if failed_finder is not None:
            fkey, err = failed_finder
            report_path.write_text(
                f"review_status=incomplete\ntask_id={run['task_id']}\nrevision={run['base_sha']}..{run['current_sha']}\n"
                f"finder1={'completed' if 'finder1' in finders_done else 'failed'}\n"
                f"finder2={'completed' if 'finder2' in finders_done else 'failed'}\n\n"
                f"Failed finder: {fkey} ({err})\n",
                encoding="utf-8",
            )
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "unverified",
                "findings": [f"review_status=incomplete: {fkey} failed ({err})"],
                "checked_sha": run["current_sha"],
                "evidence": [str(report_path)],
                "unverified_items": [f"{role}:{fkey}"],
                "next_action": "inspect finder logs and re-run deep code review",
            }
            ctx["verification_results"] = results
            return attempt_records, "done", None

    # Both Finders completed -> skip Parent Synthesizer on unanimous clean pass when inline diff was not truncated.
    f1 = finders_done["finder1"]
    f2 = finders_done["finder2"]
    unanimous_clean_pass = (
        bool(spec.get("skip_synth_on_clean_pass", True))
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
        if inputs_changed():
            return _changed_checkout(run, ctx, role, attempt_records)
        merged_ev: list[str] = []
        for item in [*(f1.get("evidence") or []), *(f2.get("evidence") or []), str(report_path)]:
            if isinstance(item, str) and item and item not in merged_ev:
                merged_ev.append(item)
        merged_unverified: list[str] = []
        for item in [*(f1.get("unverified_items") or []), *(f2.get("unverified_items") or [])]:
            if isinstance(item, str) and item and item not in merged_unverified:
                merged_unverified.append(item)
        report_path.write_text(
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
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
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
        }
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
    synth_lines = [
        "역할: Code Reviewer 종합기(Synthesizer). 두 독립 Finder의 결과를 원본 diff 및 요구사항과 대조해 중복 제거 후 최종 판정하라.",
        f"task_id={run['task_id']}, task_revision={run['base_sha']}..{run['current_sha']}, review_revision={review_rev_str}",
        f"원래 목표: {task['goal']}",
        f"완료 기준: {json.dumps(task['acceptance'], ensure_ascii=False)}",
        f"변경 파일 목록 앞 200개(changed_files, {len(changed_files)}개): {json.dumps(_pkg().escape_paths(changed_files[:200]), ensure_ascii=False)}",
        f"전체 변경 경로는 {diff_bundle['paths_file']}에서 확인하고 모든 파일을 검수하라.",
        f"diff 요약(git diff --stat):\n{diff_stat}",
        f"전체 diff 스냅샷 파일: {diff_path}",
        truncation_banner,
        f"Finder 1 (정확성·회귀·교차경계): {json.dumps(finders_done['finder1'], ensure_ascii=False)}",
        f"Finder 2 (재사용·설계·중복): {json.dumps(finders_done['finder2'], ensure_ascii=False)}",
    ]
    if review_context_block:
        synth_lines.append(review_context_block)
    if review_spec_context_block:
        synth_lines.append(review_spec_context_block)
    synth_lines.extend([
        "판정 규칙: BLOCKER 또는 SHOULD_FIX 항목이 1건이라도 있으면 verdict='fail', 둘 다 0건이고 범위 내 코드/diff 검토를 완료했으면 verdict='pass'. 승인된 명세 변경 없이 코드 변경이 주입된 OpenSpec 계약(review_spec_context)의 기존 요구사항·설계 철학을 위반·모순하는 경우 반드시 BLOCKER로 판정하라. 인라인 diff가 잘린 경우(INLINE DIFF TRUNCATED) 두 Finder가 changed_files 전체를 실제로 검토했는지 evidence로 대조하고, 누락된 파일이나 교차 경계(클라이언트↔서버 수명주기, 삭제된 가드/본문 읽기 순서, 중복 검증/캐시 정책, 필수 OpenSpec)가 보이면 직접 diff_path/파일을 확인해 반영하라. 읽기 전용 샌드박스 제약(임시 디렉터리 생성 불가, EPERM, 파일 쓰기 불가, 소켓 바인딩 불가 등)이나 선택적 외부 환경·도구 부재로 테스트를 직접 실행하지 못한 경우 및 외부 GUI/브라우저 검증 같은 범위 밖 검사는 반드시 unverified_items에만 기록하고 절대 verdict='unverified'를 반환하지 말 것(테스트 실행 검증은 code-tester와 GATING이 담당함). verdict='unverified'는 대상 diff나 소스 파일 자체를 읽거나 검사할 수 없어 코드 리뷰를 수행하지 못한 경우에만 사용하라. findings에는 BLOCKER:/SHOULD_FIX:/NIT: 접두사(BLOCKER·SHOULD_FIX는 가능하면 `BLOCKER [defect-class]:` 형식의 짧은 kebab-case 태그 포함)와 file:line 근거를 적을 것. SHOULD_FIX는 구체적인 정확성·회귀·보안·교차경계 불일치·정책 중복·문서화된 계약 결함을 근거로 해야 하며, 요청하지 않은 기능을 요구하거나 기존 fallback 계약을 뒤집는 요구를 결함으로 삼지 말 것. 파일은 수정하지 말 것.",
        *preflight_context,
        f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_pkg()._verifier_schema_hint()}",
    ])
    synth_prompt = "\n".join(synth_lines)
    st, fn, res = _pkg()._run_fresh_verifier_cli(config, run, f"verify:{role}:synth", cand, synth_prompt, synth_att, now_fn)
    res = _normalize_review_verdict(res)
    attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:synth", synth_att, cand, st, fn, res,
                                                       review=prepared.binding))

    if res.status in ("quota_429", "auth_error"):
        _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, fn)
        return attempt_records, "retry", None

    results = dict(ctx.get("verification_results") or {})
    if res.status != "ok" or not _matches_revision(res.structured_output, run, ctx):
        err = (res.error_detail or res.status) if res.status != "ok" else "checked_sha_mismatch"
        report_path.write_text(
            f"review_status=incomplete\ntask_id={run['task_id']}\nrevision={run['base_sha']}..{run['current_sha']}\n"
            f"finder1=completed\nfinder2=completed\nsynthesizer=failed ({err})\n",
            encoding="utf-8",
        )
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [f"review_status=incomplete: synthesizer failed ({err})"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:synth"],
            "next_action": "inspect synthesizer logs",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    if inputs_changed():
        return _changed_checkout(run, ctx, role, attempt_records)
    synth_out = dict(res.structured_output)
    findings_md = "\n".join(f"- {item}" for item in synth_out.get("findings", [])) or "- (none)"
    report_path.write_text(
        f"review_status=complete\n"
        f"task_id={run['task_id']}\n"
        f"revision={run['base_sha']}..{run['current_sha']}\n"
        f"review_revision={review_rev_str}\n"
        f"diff_chars={diff_bundle['total_chars']}\n"
        f"changed_files_count={len(changed_files)}\n"
        f"finder1=completed\n"
        f"finder2=completed\n"
        f"verdict={synth_out['verdict']}\n\n"
        f"## Findings\n{findings_md}\n",
        encoding="utf-8",
    )
    ev = list(synth_out.get("evidence") or [])
    if str(report_path) not in ev:
        ev.append(str(report_path))
    synth_out["evidence"] = ev
    synth_out["role"] = role
    synth_out["review_base_sha"] = effective_base_sha
    synth_out["changed_files_count"] = len(changed_files)
    results[role] = synth_out
    ctx["verification_results"] = results
    return attempt_records, "done", None
