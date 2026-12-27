# 검수 수렴 관측 계약

[관측 모듈](src/omb_runner/review_convergence.py)은 #27의 순수 판정을 호출하는 작은 수렴 관측기다. 검증된 정규화 입력만 받고, PR별 누적 진척과 기존 결정의 차이를 계산해 회차별 관측 결과를 돌려준다. 실행 이력 수집기, DB 원장, `FIX_LOOP` 연결은 후속 범위이며 이 모듈은 파일·네트워크·모델 호출·상태 변경·게시·권한 부여를 하지 않는다. 원인 연결(#24)·종결 영수증(#25) 해석과 새 SQLite 원장·예산 스토어는 재구현하지 않는다. #14의 Finder 순위 Shadow는 Finder 후보 순위를 실험하는 별도 관측자여서 목적과 입력이 이 PR 수렴 판정 관측 모듈과 다르다.

## 판정 재사용

- 진척은 기존 `review_decision.progress`, 제안 동작은 기존 `review_decision.decide`를 그대로 호출한다. `Evidence`·`Round`·`Budget` 타입도 재사용하며 새 기준을 만들지 않는다.
- `proposed_action`은 제안일 뿐 게시·수리 허가가 아니다. `recheck_publication`도 게시 직전 재확인이 필요하다.

## 어댑터 계약

신뢰 어댑터가 `TrustScope(repository, pr_id)` 하나에 대해 시간순 `ShadowRound` 튜플을 제공한다.

- 회차·후보·기준·정책·run 식별자, 저장소/PR 스코프, 0부터 연속한 `sequence`를 명시한다. 순서는 정렬로 임의 보정하지 않는다.
- 각 회차는 기존 단계의 대응 동작(`legacy_action`), 중단/미검증 구분(`VerificationStatus`), 현재 `Evidence`, 양 잔량 스냅샷(`Budget`)과 권한 플래그(`authorized`·`no_fix`·`repairable`)를 담는다.
- 현재 후보에서 새로 난 수정 여부(`new_fix`)와 `repair_id`, 확정된 `open_ids`·`verified_closed`, 이력 완전성(`history_complete`)를 담는다. 원문 지적 텍스트는 입력에도 출력에도 담지 않는다.
- `Budget` 스냅샷은 예약·개정 이력을 그대로 이월해야 한다. run 변경이나 기준 갱신이 PR 잔량을 되돌려서는 안 되며, 개정 기록 없는 잔량 증가와 예약 소실은 미확정으로 본다.

## 거부와 미확정

- 구조 오류(잘못된 식별자·수치·`bool` 타입, 잘못된 집합/열거형, 잘못된 스코프)는 `ValueError`로 거부한다.
- 순서 누락·중복, 스코프·정책 불일치, 동일 후보·회차·수리 ID의 모순된 중복, 검증 중단/미검증, 이력 공백, 근거 없는 소멸, 열려 있지 않은 의무의 종결, 개정 없는 예산 증가는 관측 결과를 미확정으로 표시하고 제안 동작과 누적 수치를 `None`으로 둔다. 미확정은 이후 회차에도 보수적으로 전파된다.
- 근거 없는 지적 소멸, 최초 이전 이력 공백, 불완전한 검증·미귀속 상태는 정상 0건, 확인 종결, 진척, 게시 제안, 수리 허가로 간주하지 않는다. 단순 미언급(raw PASS 포함)만으로 닫지 않는다.
- metrics가 `None`인 구간은 비교 불가능 구간이다. `confirmed_open_count`는 확인된 부분집합이며 전체 PR 의무 수인 것처럼 읽지 않는다. 누적 수치는 전 회차가 확정적일 때만 제공한다.

## 경로 분리

- 이 모듈은 `review_convergence` 경로에만 존재한다. 옛 `review_shadow` 경로에는 파일·심볼릭 링크·호환 임포트 별칭을 남기지 않으며, 회귀 테스트가 그 부재와 새 모듈의 임포트 가능 여부를 확인한다.

## 검증

```sh
(cd runner && PYTHONPATH=src:test python3 -B -m unittest test_review_convergence test_review_decision)
```
