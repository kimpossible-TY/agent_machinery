"""Format revision-bound deterministic checks for independent review."""

import json

from .review_scope import (
    BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
    BRANCH_REVIEW_TASK_ID,
    MALFORMED_ACCEPTANCE_PREFIX,
    VERIFIER_SCOPE_ACCEPTANCE,
    MalformedCheckpointError,
    acceptance_errors,
    candidate_task,
    checkpoint_acceptance_errors,
    current_pr_number,
    is_current_execution_outcome,
    is_pure_downstream_outcome,
    is_stale_delivery_outcome_text,
    verifier_scope_required,
    verifier_task,
)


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
