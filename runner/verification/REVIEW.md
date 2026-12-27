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
(cd runner && PYTHONPATH=src:test python3 -B -m unittest test_review_decision test_review_decision_oracle)
```

[검사기](check_review.py)는 빈 임시 디렉터리에서 Specs, Model, Proofs를 차례로 컴파일한다. [정리별 타입](review-theorems.json)을 확인하고 `#print axioms`에서 `propext`, `Classical.choice`, `Quot.sound` 외 의존성을 거부한다. 검사기 소유의 [생성기](GenerateReview.lean)만 실행해 후보가 컴파일한 Model·Proofs로부터 참조표를 다시 만들어 바이트 단위로 대조한다. 이때 생성기는 후보 정의의 컴파일된 구현을 실행하지 않고, `@[implemented_by]`나 `@[extern]`을 따르지 않는 커널 정의 환원(`whnf`, 모든 정의 투명·스마트 전개 비활성)으로 참조표 값을 계산해 정리에 쓰인 정의와 참조표를 결속한다. Python은 각 입력을 한 번씩 읽어 판정, 잔량, 사용량, 마지막 상태를 비교한다.

명제·검사기·컴파일러 변경은 별도 검토 대상이다. `--source`에 후보의 verification 디렉터리를 지정하면 검사기를 실행한 쪽의 정리 목록과 도구 고정값을 기준으로 검사한다. 이 기능은 소스를 컴파일하고 생성기를 실행하므로 신뢰한 코드 또는 격리한 검증 환경에서 사용한다. 참조표만 바꾸어 검사 실패를 없애지 않는다.

생성기 소유권: `GenerateReview.lean`은 검사기 소유이므로 후보가 `--source`로 제공한 생성기는 실행하지 않는다. 후보 생성기가 검사기 쪽 생성기와 바이트 단위로 다르면 그 차이를 무시하지 않고 명시적으로 검증을 실패시킨다. 일치하더라도 실행은 검사기 쪽 복사본으로 하며, 그 출력이 후보 참조표와 다르면 참조표 불일치로 실패한다. 따라서 후보가 생성기와 참조표를 함께 맞추어 고정 출력을 내는 식으로는 모델·증명을 거치지 않고 검증을 통과할 수 없다. 또한 참조표는 컴파일된 실행 구현이 아니라 정리 검사와 같은 커널 정의에서 환원하므로, 실행 구현만 바꾸는 속성으로 참조표를 바꾸어 통과할 수 없다.
