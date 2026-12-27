# 검증 의무 원장 계약 (`review_obligations`)

`runner/src/omb_runner/review_obligations.py`는 외부에서 검수·정규화된 원인 ID와
해결 근거 digest를 호출자가 넘긴 전용 SQLite 연결에 저장하는 **Shadow 전용 원장**이다.
승인·병합·재시도·수리 실행 권한을 부여하지 않는다(`shadow_only=True`, `authorizes_merge=False`).

## 누가 무엇을 검증하는가

| 계층 | 책임 | 하지 않는 일 |
|---|---|---|
| 외부 호출자·상위 검수 (#24·#25) | 보고서 파싱, 원문·위치 해석, 원인(`규칙/행동/반례`) ID 지정, 출처·시도·후보 진위와 `provenance_verified=True` 확인, 정규화 회차 생성 | 원장 테이블 직접 수정 |
| 이 원장 | `(repo, pr, cause_id)` 정체성 안정화, 관측·종결 증거 분리 저장, 스칼라·경로·토큰 차단, 외부 증거 거부, 회차 원자성·멱등·순서 검사, 종결 조건과 상태 투영 | 보고서 파싱, 문구·위치·태그 유사 병합, 종결 문구 해석, 수렴·예산 판정(#27), 권한 부여 |

## 정체성과 저장 규칙

- 의무 ID는 신뢰된 `(repo, pr, cause_id)`만으로 결정한다(`obl_<sha256>`). 관측(`attempt_id`, `ref`, `observation_digest`, `severity`, `related_prior_obligation_id`)은 별도 행으로 모두 보존한다.
- 한 회차는 `Round` 하나로 받는다. 회차 행에 출처(`source_id`, `run_id`), 스코프, `base/head/candidate/policy/spec` 식별자를, 관측·종결 행에 각 `attempt/ref/digest`를 연결한다. 종결 증거는 이 맥락에 사전 결합되어야 한다.
- 지적 원문, 로컬 절대 경로, 토큰 형태의 입력은 저장 전에 거부한다. 미검증 출처, 다른 repo·PR·스코프·기준·후보·정책·명세·의무를 가리키는 증거는 거부한다.

## 종결 조건과 상태

순수 함수 `closure_rejection`이 실제 원장에서 호출하는 인정 조건이다(Lean 대조용 동형 명세).

1. 같은 회차의 차단(`BLOCKER`, `SHOULD_FIX`) 재지적이 종결 증거보다 항상 우선한다.
2. 불완전 회차, 근거 없는 소멸, 일반 `PASS`는 종결이 아니다.
3. 이미 검증 종결된 의무, 마지막으로 열린 맥락(`base/policy/spec`)과 달라진 회차, 마지막으로 열린 후보와 같은 후보에 대한 증거는 인정하지 않는다.
4. 인정된 경우에만 `verified_closed`가 된다. 거부된 종결 시도는 audit 행으로 남지만 종결이 아니다.

상태 전이는 저장값을 다시 읽어 순차 투영한다. 검증 종결 후의 차단 재지적은 재발(`reopened`, `reopen_count` 증가)이고, 종결 없이 사라진 의무는 미확정(`uncertain`)이다. 미확정은 새 `run_id`·재시작 후에도 유실되지 않으며 재발로 세지 않는다. 정책·명세·기준 변경 뒤에는 재관측된 맥락에서만 종결할 수 있다.

## 원자성과 이력

- 한 회차 기록은 호출자 연결의 한 트랜잭션 안에서 완료되며 중간 실패 시 전체 롤백한다. 호출자가 이미 트랜잭션 중이면 savepoint로 그 경계만 되돌린다.
- 같은 회차의 정확히 같은 재전송은 멱등하게 반환한다. 키가 같은데 내용이 다르면 충돌, 순서가 역전되거나 낡은 선행 회차를 가리키면 거부한다.
- 선행 회차 누락·미검증, 순번 공백, 맥락 변경 같은 이력 단절은 숨기지 않고 `tracking_gaps`에 노출한다.

## 조회

`get_scope_state(conn, repo=, pr=, scope=)` 한 번으로 확인된 미해결, 검증된 종결, 미확정, 재발, 추적 누락, 관측·종결 audit, 회차 이력을 읽는다. 각 회차는 `as_round_kwargs()`로 #27 `Round` 호환 입력(`base`, `head`, `open_ids`, `verified_closed`, `complete`, `repair_id`)을 제공한다. 이력 단절이 있으면 `complete=False`로 낮춘다.

```sh
cd runner && PYTHONPATH=src python3 -B -m unittest discover -s test -p test_review_obligations.py
```
