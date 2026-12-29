# 병합 검수의 기준 사례

B00은 `main`의 검수 규칙을 테스트로 고정한다. 일반 검토에서 두 Finder가 완전한 근거로 깨끗한 결과를 내면 허용된 Synth 생략을 사용할 수 있다. 병합 검수에는 독립적인 Synth가 필요하다. 검수 중단, 필수 미검증, 과거 후보의 결과는 성공이 아니다. 기존 부채의 `FOLLOW_UP`은 변경과 무관하다는 근거, 동일한 원본 파일과 독립 확인이 모두 필요하다.

## 확인한 경로

| 동작 | 기준 main a3bff83 | PR #14 e899d65 |
|---|---|---|
| 병합 판정 | `verifiers.merge_findings.enforce_merge_findings` | #17·#20 이전 코드 |
| 일반 검사 | `state_machine._run_plan_commands` | 같은 진입점 |
| 격리 검사 | `verifiers.code_test._run_code_test_isolated` | 같은 진입점 |
| 수정 push 전 검사 | 이 기준에는 없음 | `deliver.finalize_and_push_fix` |
| 회차와 관측 | 이 기준에는 없음 | `review_capture`, `harness-data reviews` |

## 고정 자료의 의미

[입력 사례](test/fixtures/review_contracts/baseline.json)는 #14의 세 독립적인 `--no-fix` 검수에서 최종 보고서의 등급별 개수를 집계했다. 짧은 SHA는 과거 사례를 찾는 표식으로만 쓴다. 원본 DB와 보고서는 포함하지 않는다. 20 → 7 → 16은 SHOULD_FIX 관측 수다. 수리 횟수나 서로 다른 결함의 개수를 뜻하지 않는다.

마지막 두 보고서에서 같은 CLI 필터 문제가 단독 NIT와 복합 SHOULD_FIX의 일부로 등장했다. `surface`만 겹친다. 검수자 이름(`role`)과 대상 저장소(`target`)를 별개로 유지한다. 조회 전용 필터인지 확정되지 않아 이 기록 자체로 결함을 확정하지 않는다. `closure_controls`는 미언급과 검증된 종결을 구별하기 위한 합성 사례다.

필수 로그의 기대값은 명령 성공 · 시간 초과 없음 · 도구 성공 · 유효한 passed 응답의 논리곱이다. 3개 불리언과 8개 응답 분류로 총 64개 입력을 만든다. 과거 #14의 세 분기 조각과 비교한 모의 입력에서 8행의 차이가 있었다. 7행은 도구가 성공했으나 통과 응답이 없었던 경우다. 잘못된 내부 자료형에서는 도구 실패 시에도 격리 검사가 예외를 던져 한 행이 추가됐다. 과거 동작은 정답으로 사용하지 않는다.

```sh
cd runner
PYTHONPATH=src:test python3 -B -m unittest test_review_contract_baseline test_merge_policy_gate test_github_merge_gate
```
