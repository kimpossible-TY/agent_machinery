"""Format revision-bound deterministic checks for independent review."""

import hashlib
import json
import re

from .utf8_safe import utf8_bytes

BRANCH_REVIEW_TASK_ID = "BRANCH-REVIEW"
BRANCH_REVIEW_AGGREGATE_ACCEPTANCE = "All configured verifiers and repository invariants pass cleanly."
VERIFIER_SCOPE_ACCEPTANCE = (
    "담당 검증 범위에서 후보 변경과 필수 근거를 확인하라. 실제 필수 검증 누락은 unverified_items에 남긴다. "
    "이번 실행의 최종 게이트 판정, omb-runner/merge 상태 게시와 PR 병합은 검수 이후 러너가 수행한다. "
    "이 후속 단계의 완료 여부를 검수하거나 unverified_items에 넣지 말라. "
    "단, 변경된 코드가 이 단계를 구현한다면 그 동작과 테스트는 검토한다."
)


def _explicit_candidate_goal(task):
    """Return the candidate-focused --goal text, excluding runner-outcome-only goals."""
    goal = task.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        return None
    text = goal.strip()
    if (re.match(r"^Deliver the PR\b", text, re.I)
            or re.match(r"^Deliver\s+PR\s*#?\d*\s+cleanly\s+into\b", text, re.I)
            or re.match(r"^(?:Ship|Merge)\s+PR\s*#?\d+\b", text, re.I)):
        return None
    candidate_code_terms = r"\b(?:code|implementation|timeout|timeouts|lease|leases|function|module|logic|handler|test|tests)\b"
    if re.match(r"^(?:Confirm|Verify|Check|Ensure|Validate|Report)\b", text, re.I):
        if (not re.search(candidate_code_terms, text, re.I)
                and re.search(r"\b(?:this|current)\s+(?:run|review)\b", text, re.I)
                and re.search(r"\b(?:published|posted|merged|completed|gate|status|publication)\b", text, re.I)):
            return None
        if (not re.search(candidate_code_terms, text, re.I)
                and re.search(r"\bomb-runner/merge\b", text, re.I)
                and re.search(r"\b(?:status|published|posted|merged|completion)\b", text, re.I)):
            return None
    if (re.search(r"(?:이번|현재|이|해당)\s*(?:실행|검수)", text)
            and re.search(r"(?:상태\s*게시|병합|최종\s*게이트|omb-runner/merge)", text)
            and re.search(r"(?:완료|여부|게시|병합|판정)", text)
            and not re.search(r"(?:코드|구현|테스트|타임아웃|리스|함수|모듈|로직|핸들러)", text)):
        return None
    return text


def verifier_task(ctx):
    """Keep runner-owned outcomes out of the verifier's own prerequisites."""
    task = ctx["task_snapshot"]
    if not ctx.get("merge_candidate"):
        return task

    # Project only the runner's synthetic tasks. Keep the original for workers,
    # reporting and final gating, including when resuming an existing run.
    explicit_goal = _explicit_candidate_goal(task) if isinstance(task, dict) else None
    if ctx.get("deliver_mode"):
        pr, base = ctx["deliver_pr"], ctx["deliver_base_ref"]
        aggregate = f"All --stage merge tests and verifiers pass for PR #{pr} against {base}"
        goal = explicit_goal or f"Verify the candidate diff against {base} for {task['title']}"
    elif task.get("task_id") == BRANCH_REVIEW_TASK_ID:
        aggregate = BRANCH_REVIEW_AGGREGATE_ACCEPTANCE
        base = (
            ctx.get("review_base_ref")
            or ctx.get("review_base_sha")
            or (ctx["merge_candidate"].get("base_sha") if isinstance(ctx.get("merge_candidate"), dict) else None)
            or "base"
        )
        goal = explicit_goal or f"Verify the candidate diff against {base} for {task.get('title') or BRANCH_REVIEW_TASK_ID}"
    else:
        return task

    acceptance = [item for item in task["acceptance"] if item != aggregate]
    acceptance.append(VERIFIER_SCOPE_ACCEPTANCE)
    return {**task, "goal": goal, "acceptance": acceptance}


def verifier_scope_required(ctx):
    """Whether merge task projection actually changes the prompt shown to verifiers."""
    if not ctx.get("merge_candidate"):
        return False
    original = ctx.get("task_snapshot")
    if not isinstance(original, dict):
        return False
    return verifier_task(ctx) != original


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
    scope = verifier_scope_id(ctx)
    if result.get("verifier_scope") == scope:
        return result
    return {**result, "verifier_scope": scope}


def verification_result_current(ctx, result):
    """Whether a stored role result was produced under the current verifier scope."""
    if not verifier_scope_required(ctx):
        return True
    return isinstance(result, dict) and result.get("verifier_scope") == verifier_scope_id(ctx)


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
    return (sub or {}).get("verifier_scope") == verifier_scope_id(ctx)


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
