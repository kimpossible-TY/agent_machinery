# Lean으로 검증하는 병합 조건과 수리 한도

Lean 4.24.0과 표준 라이브러리를 사용한다. [Python 판정](../src/omb_runner/review_decision.py)은 Lean을 설치하지 않고 실행할 수 있다. [판정의 입력과 한계](../REVIEW_DECISION.md)와 함께 읽는다.

| 명세 | 정리 | Python 대조 |
|---|---|---|
| [GATE-01](Specs/Eligibility.lean) | [세 정리](Proofs/Eligibility.lean)가 여덟 조건의 동치, 기존 게이트로의 함의, 정상 통과 사례를 보인다. | [256개 행](oracle/eligibility.csv)에서 모든 조건 조합이 정확히 한 번씩 나온다. |
| [RETRY-01](Specs/RepairBudget.lean) | [아홉 정리](Proofs/RepairBudget.lean)가 잔량 비증가, 0에서의 차감 금지, 한 단계와 전체 합 보존, 수리 조건이 아닌 전이의 잔량·사용량 유지, 차감의 필요충분조건, 수리 횟수 상한, 마지막 성공·실패를 보인다. | [3,124개 이력](oracle/repair_traces.jsonl)은 초기 예산 0~3과 다섯 사건의 길이 0~4를 모두 포함한다. |

`repair` 사건은 승인되고 중복이 제거된 새 요청 한 건이다. `unverified`는 근거 보완 대기 상태로 전이한다. 이 상태에서 `resume`은 근거가 보완되어 다시 판정할 수 있음을 나타내며 잔량과 사용량을 유지한다. `drift`는 상태와 예산을 유지한다. 검수 중 `clean`은 예산이 0이어도 게시 전 확인으로 전이하며, 잔량이 0인 상태에서 `repair`를 받으면 차단된다. 게시 전 확인과 차단 상태는 해당 이력의 종결 상태다. 한도 재승인은 새 예산 구간을 시작한다. 한 구간에서 **사용량 + 잔량이 일정**하다는 정리는 임의의 유한 이력에 적용된다. 실제 CLI 대기 시간, 모델의 정확성, 영속 원장의 무결성, 리뷰의 최종 통과를 보증하지 않는다.

## 재현

저장소 루트에서 다음 두 검사를 따로 실행한다. `lean`이 PATH에서 고정 버전으로 실행되어야 한다. 기존 로그 검증용 LOG-01 파일과 검사 명령을 그대로 유지할 수 있도록 진입점을 분리했다.

```sh
python3 -I -B runner/verification/check_review.py
(cd runner && PYTHONPATH=src:test python3 -B -m unittest test_review_verification test_review_decision test_review_decision_oracle)
```

[검사기](check_review.py)는 임시 빌드 디렉터리에서 Specs, Model, Proofs를 차례로 컴파일한다. 검증 프로세스는 고정 도구의 표준 라이브러리만 임포트한다. 검사기 소유의 [Lean 코드](GenerateReview.lean)를 표준 입력으로 전달하고, 빌드 산출물 여섯 개에서 선언 상수만 읽는다. 후보의 환경 확장과 초기화 코드는 로딩 대상에서 제외한다. 상수의 이름 충돌을 거부한 뒤 Lean 커널에 선언을 다시 제출해 검사한다.

한 검증 프로세스가 다시 검사한 동일 선언으로 [정리별 타입](review-theorems.json)을 확인하고, `#print axioms`로 `propext`, `Classical.choice`, `Quot.sound` 외 의존성을 거부하고, 두 참조표를 생성한다. 참조표는 모든 정의를 투명하게 두고 스마트 전개를 끈 `whnf`로 커널 정의를 환원한 뒤 바이트 단위로 대조한다. 이 방식에서는 `@[implemented_by]`나 `@[extern]`으로 지정한 실행 구현이 참조표 값에 관여하지 않는다. Python은 각 입력을 한 번씩 읽어 판정, 잔량, 사용량, 마지막 상태를 비교한다.

명제·검사기·컴파일러 변경은 별도 검토 대상이다. `--source`를 사용하면 후보의 정리 목록, 도구 고정값, 생성기가 검사기 쪽 파일과 바이트 단위로 일치해야 한다. 검증 프로세스에는 검사기 쪽 코드만 전달한다. 컴파일 자체는 Lean 메타 코드를 실행할 수 있다. 검토 전 소스를 컴파일하는 환경에서는 검사기와 도구 체인을 읽기 전용으로 두고 호스트로부터 격리한다. 실제 Lean 회귀 테스트는 일반 임포트에서 초기화 코드가 실행되는 후보와 컴파일된 결과가 커널 환원과 다른 후보를 각각 검증한다.
