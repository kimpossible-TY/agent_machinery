"""Prompt construction helpers for omb-runner workers and verifiers."""
from __future__ import annotations

import json
import sys

from . import verifiers
from .review_scope import lease_lists, verification_commands


def _collab(name: str, default):
    sm = sys.modules.get("omb_runner.state_machine")
    return getattr(sm, name, default) if sm is not None else default


def _prompt_write_paths(task: dict) -> list[str]:
    """Resolve optional write_paths through the single lease validation contract."""
    return lease_lists(task)[0]


def _prompt_verification(task: dict) -> list[str]:
    """Resolve optional verification through the shared verification contract."""
    return verification_commands(task)


FIX_RETRY_GUIDANCE = (
    "재작업 지침:",
    "1. 각 지적은 증상만 덮지 말고 근본 원인을 수정할 것.",
    "2. 같은 유형의 결함이 변경 범위의 형제·대칭 경로(다른 핸들러, 오류·취소·timeout 경로, 반대편 클라이언트·호출자)에도 있는지 "
    "찾아 함께 수정할 것. 재검수는 같은 유형을 다시 찾는다.",
    "3. 지적된 결함마다 수정 전에는 실패하고 수정 후에는 통과하는 회귀 테스트를 write_paths 안에 추가할 것.",
    "4. write_paths와 원래 목표 범위를 벗어나는 리팩터링·기능 추가는 하지 말 것.",
    "5. 완료 전 위 자체 점검 기준을 수정 결과 전체에 다시 적용할 것.",
)


def _review_gate_summary(ctx: dict) -> dict:
    """Which independent code verifiers will grade this worker's output."""
    specs = [s for s in (ctx.get("verification_specs") or []) if isinstance(s, dict)]
    pairs = {(s.get("role"), s.get("strategy")) for s in specs}
    pairs |= {(r, None) for r in (ctx.get("verification_roles") or [])}
    return {
        "code_review": any(r == "code-reviewer" or st == "code-review-deep" for r, st in pairs),
        "code_test": any(r == "code-tester" or st == "code-test-isolated" for r, st in pairs),
    }


def _build_worker_prompt(
    task: dict,
    *,
    fix_feedback: dict | None = None,
    human_note: str | None = None,
    require_clean_commit: bool = False,
    review_gate: dict | None = None,
    review_context: str | None = None,
    review_spec_context: str | None = None,
    fresh_session_retry: bool = False,
) -> str:
    schema_hint = (
        '{"status":"completed"|"needs_input"|"blocked","changed_files":["..."],'
        '"commit_sha":string|null,"test_summary":"...","remaining_issues":["..."],"question":string|null}'
    )
    lines = [
        f"목표: {task['goal']}",
        f"수정 허용 파일(write_paths): {json.dumps(_prompt_write_paths(task), ensure_ascii=False)}",
        f"완료 기준(acceptance): {json.dumps(task['acceptance'], ensure_ascii=False)}",
        f"검증 명령(verification): {json.dumps(_prompt_verification(task), ensure_ascii=False)}",
        f"출력 계약(유일한 최종 응답은 설명 없이 순수 JSON 객체 하나만 출력): {schema_hint}",
        "금지 사항: write_paths 밖의 파일을 수정하거나 삭제하지 말 것. commit_sha는 새 커밋을 생성한 경우에만 채우고 커밋하지 않았으면 null로 둘 것. 결과를 반드시 지정된 JSON 스키마로만 반환할 것.",
    ]
    if require_clean_commit:
        lines.append(
            "커밋 필수 규칙(require_clean_commit): 완료 전 write_paths의 모든 변경 사항을 스테이징하고 git commit하여 작업 트리를 깨끗하게(dirty=false) 만든 뒤, 생성한 새 커밋의 전체 SHA를 commit_sha에 반환할 것."
        )
    gate = review_gate or {}
    if gate.get("code_review"):
        lines.append(
            "검수 기준: 완료 후 fresh-context 독립 리뷰어가 아래 기준으로 diff를 검토하며, "
            "BLOCKER 또는 SHOULD_FIX가 1건이라도 있으면 게이트가 실패하고 재작업이 예약된다."
        )
    if gate.get("code_test"):
        lines.append("격리 code-tester가 사용자 기대 결과·경계·회귀 테스트를 별도로 작성·실행해 동작을 검증한다.")
    lines.append("자체 점검 기준:")
    _verifiers = _collab("verifiers", verifiers)
    lines.extend(_verifiers.IMPLEMENTER_REVIEW_CRITERIA)
    if review_context:
        lines.append(
            "저장소 설계·운영 불변식(review_context, 리뷰어에게도 동일하게 제공됨):\n" + review_context
        )
    if review_spec_context:
        lines.append(
            "관련 OpenSpec 계약(review_spec_context, 리뷰어에게도 동일하게 제공됨). 승인된 명세 변경 없이 위반하면 BLOCKER다:\n"
            + review_spec_context
        )
    lines.append(
        "완료 보고 전 자체 점검: 작업 시작 시점 대비 전체 변경(커밋했다면 커밋 포함)을 다시 읽고 위 기준 각각을 확인할 것. 위반을 찾으면 고친 뒤 보고하고, "
        "write_paths 밖이라 고칠 수 없는 항목은 remaining_issues에 적을 것. test_summary에는 추가한 회귀 테스트와 실행 결과를 적을 것."
    )
    if human_note:
        lines.append(f"사용자 답변/지시: {human_note}")
    if fix_feedback:
        if fresh_session_retry:
            lines.append(
                "이 재작업은 이전 시도와 다른 세션에서 실행된다. 먼저 git status·git log·git diff로 현재 작업 트리와 이전 시도의 변경을 확인할 것."
            )
        lines.append(f"이전 게이트 실패 피드백: {json.dumps(fix_feedback, ensure_ascii=False)}")
        lines.extend(_collab("FIX_RETRY_GUIDANCE", FIX_RETRY_GUIDANCE))
    return "\n".join(lines)


def _build_verifier_prompt(
    task: dict,
    spec: dict,
    *,
    worker_result: dict | None,
    current_sha: str | None,
) -> str:
    schema_hint = (
        '{"role":"...","verdict":"pass"|"fail"|"blocked"|"unverified","findings":["..."],'
        '"checked_sha":string|null,"evidence":["..."],"unverified_items":["..."],"next_action":string|null}'
    )
    lines = [
        f"검수 역할(role): {spec['role']}",
        f"검수 대상 수정본(checked_sha): {current_sha}",
        f"원래 작업 목표(goal): {task['goal']}",
        f"수정 허용 범위(write_paths): {json.dumps(_prompt_write_paths(task), ensure_ascii=False)}",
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
