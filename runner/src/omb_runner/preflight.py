"""Format revision-bound deterministic checks for independent review."""

import hashlib
import json

from .utf8_safe import utf8_bytes

from .review_scope import (
    BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
    BRANCH_REVIEW_TASK_ID,
    MalformedCheckpointError,
    verifier_scope_required,
    verifier_task,
)


def verifier_scope_id(ctx):
    """Fingerprint of the goal/acceptance actually shown to a verifier."""
    task = verifier_task(ctx)
    payload = json.dumps(
        {"goal": task.get("goal"), "acceptance": task.get("acceptance")},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(utf8_bytes(payload)).hexdigest()


def stamp_verifier_result(ctx, result):
    """Bind a stored verification result to the verifier prompt scope that produced it."""
    if not verifier_scope_required(ctx) or not isinstance(result, dict):
        return result
    try:
        scope = verifier_scope_id(ctx)
    except MalformedCheckpointError:
        # A structural rejection describes the bad checkpoint. It cannot
        # certify any valid scope.
        return result
    if result.get("verifier_scope") == scope:
        return result
    return {**result, "verifier_scope": scope}


def verification_result_current(ctx, result):
    """Whether a stored role result was produced under the current verifier scope."""
    if not verifier_scope_required(ctx):
        return True
    try:
        return isinstance(result, dict) and result.get("verifier_scope") == verifier_scope_id(ctx)
    except MalformedCheckpointError:
        return False


def finder_results_current(ctx, sub):
    """Whether persisted Finder results were produced under the current scope.

    Results are only stale when the merge projection actually changes the
    task shown to verifiers; unscoped tasks keep their original prompt, so
    legacy unstamped results remain valid there. A scoped result without a
    matching stamp may have been produced under the pre-scoping prompt
    (which asked the verifier to confirm its own gate/status/merge), so it
    must be re-run rather than trusted or silently edited.
    """
    if not verifier_scope_required(ctx):
        return True
    return verification_result_current(ctx, sub)


def review_evidence_lines(preflight, base_sha, candidate_sha):
    if (
        not preflight or not base_sha or not candidate_sha
        or preflight.get("base_sha") != base_sha
        or preflight.get("candidate_sha") != candidate_sha
        or preflight.get("failures")
    ):
        return []
    passed = [
        {key: check[key] for key in ("command", "exit_code", "log_path")}
        for check in [*preflight.get("results", []), *preflight.get("invariant_results", [])]
        if check.get("exit_code") == 0 and not check.get("timed_out")
    ]
    if not passed:
        return []
    return [
        f"동일 기준·후보 SHA에서 runner가 직접 통과시킨 검사 ({base_sha}..{candidate_sha}): "
        + json.dumps(passed, ensure_ascii=False),
        "통과한 검사는 로그를 근거로 재사용하고 중복 실행하지 말 것. 변경된 코드와 완료 기준을 검토하고, "
        "구체적인 결함 가설이나 검증 공백이 있을 때만 이유를 제시하고 필요한 최소 범위의 검사를 실행할 것. "
        "직접 재실행하지 않았다는 이유로 unverified_items에 기록하지 말고, 실제 필수 검증 누락은 보고할 것. "
        "정책에서 요구하지 않는 도구나 별도 환경의 테스트 실행 여부는 코드 리뷰의 필수 검증 범위에 포함하지 않는다.",
    ]
