# 검증 의무 원장 계약 (`review_obligations`)

`runner/src/omb_runner/review_obligations.py`는 외부에서 검수·정규화된 원인 ID와
해결 근거 digest를 호출자가 넘긴 전용 SQLite 연결에 저장하는 **Shadow 전용 원장**이다.
승인·병합·재시도·수리 실행 권한을 부여하지 않는다(`shadow_only=True`, `authorizes_merge=False`).

## 누가 무엇을 검증하는가

| 계층 | 책임 | 하지 않는 일 |
|---|---|---|
| 외부 호출자·상위 검수 (#24·#25) | 보고서 파싱, 원문·위치 해석, 원인(`규칙/행동/반례`) ID 지정, 출처·시도·후보 진위와 `provenance_verified=True` 확인, 영수증 판독(#25 책임이며 이 원장은 재구현하지 않는다), 정규화 회차 생성 | 원장 테이블 직접 수정 |
| 이 원장 | `(repo, pr, cause_id)` 정체성 안정화, 관측·종결 증거 분리 저장, 스칼라·경로·토큰 차단, 외부 증거 거부, 회차 원자성·멱등·순서 검사, 종결 조건과 상태 투영 | 보고서·영수증 파싱, 문구·위치·태그 유사 병합, 종결 문구 해석, 수렴·예산 판정(#27), 권한 부여 |

### 신뢰 가정 (호출자가 이미 검증한 입력)

원장은 다음 값들이 외부에서 올바르게 검증됐다고 가정하고, 그 상호 일관성만 검사한다.

- `Round`/`Observation`/`Closure`의 `provenance_verified=True` 표시는 호출자의 검증 완료를 뜻하며, 원장은 그 진위를 독자적으로 확인하지 않는다.
- `source_id`, `run_id`, `round_id`, `base/head/candidate/policy/spec` 식별자와 각 `attempt_id`, `ref`, digest가 실제 출처·실행·회차·후보에 속한다는 사실은 호출자가 확정한 입력이다.
- 영수증의 존재·형식·서명·내용 판독은 #25의 책임이다. 이 원장은 영수증을 읽거나 재검증하지 않으며, 호출자가 확정해 넘긴 정규화 값들만 대조한다.

## 정체성과 저장 규칙

- 의무 ID는 신뢰된 `(repo, pr, cause_id)`만으로 결정한다(`obl_<sha256>`). 관측(`attempt_id`, `ref`, `observation_digest`, `severity`, `related_prior_obligation_id`)은 별도 행으로 모두 보존한다.
- 한 회차는 `Round` 하나로 받는다. 회차 행에 출처(`source_id`, `run_id`, `round_id`), 스코프, `base/head/candidate/policy/spec` 식별자를, 관측·종결 행에 각 `attempt/ref/digest`를 연결한다.
- `Closure`는 현재 회차에 사전 결합되어야 한다. 원장은 종결 증거의 `repo/pr/scope/base/head/candidate/policy/spec`가 회차와 모두 일치하는지, 그리고 `source_id/run_id/round_id`가 현재 회차의 신뢰된 출처와 일치하는지를 명시적으로 대조한다. 어느 하나라도 어긋나면(다른 회차·실행·출처의 근거를 같은 후보/스코프라는 이유로 재사용한 경우 포함) 해당 회차는 `ForeignEvidenceError`로 거부되며 종결로 승격하지 않는다.
- 종결 증거의 `attempt_id`는 그 증거 자체의 시도이며 관측의 `attempt_id`와 다를 수 있다. 원장은 두 시도 ID의 일치를 강제하지 않지만, 양쪽 모두 양의 정수로 존재해야 한다.
- 지적 원문, 로컬 절대 경로, 토큰 형태의 입력은 저장 전에 거부한다. 토큰 검사는 실제 토큰 형태와 식별자 내부 문자열을 구분하므로 `rule-v1/io/disk-full`, `risk-policy-v1` 같은 정상 ID는 허용하고 자격 증명 형태는 계속 거부한다. 미검증 출처, 다른 repo·PR·스코프·기준·후보·정책·명세·의무를 가리키는 증거는 거부한다.
- 같은 회차에서 `obligation_id`·`attempt_id`·`ref`가 같으면서 `evidence_digest`만 다른 종결 근거는 모호한 증거 정체성으로 보고 입력 순서와 무관하게 `RoundConflictError`로 거부한다. 정규화와 SQL 조회는 모두 `(obligation_id, attempt_id, ref, evidence_digest)` 전체 정렬 기준을 사용해 재투영 선택을 일치시킨다.
- 후보 정체성은 `(base_sha, head_sha, candidate_sha, policy_id, spec_id, repair_id)` 전체 맥락이다. 종결 근거 캐시는 이 맥락별로 분리되므로 다른 `candidate_sha`나 정책·명세·수리 맥락의 회차는 앞 후보의 종결 근거를 물려받지 않는다. 같은 `base/head`에 호환되지 않는 맥락이 섞이면 `candidate_context_conflict` 추적 누락으로 노출한다.
- 같은 후보 정체성의 뒤늦은 보완 회차는 원래 후보 위치에 적용하고 이후 후보를 다시 투영한다. 회차 뷰와 `decision_rounds()`는 이 권위적 후보 순서를 따르며, 기록 순번·선행 회차 같은 이력 누락은 실제 기록 체인 기준으로 각 회차에 귀속시킨다.

## 종결 조건과 상태

순수 함수 `closure_rejection`이 실제 원장에서 호출하는 인정 조건이다(Lean 대조용 동형 명세).

1. 같은 회차의 차단(`BLOCKER`, `SHOULD_FIX`) 재지적이 종결 증거보다 항상 우선한다.
2. 불완전 회차, 근거 없는 소멸, 일반 `PASS`는 종결이 아니다.
3. 이미 검증 종결된 의무, 마지막으로 열린 맥락(`base/policy/spec`)과 달라진 회차, 마지막으로 열린 후보와 같은 후보에 대한 증거는 인정하지 않는다.
4. 인정된 경우에만 `verified_closed`가 된다. 거부된 종결 시도는 audit 행으로 남지만 종결이 아니다.

상태 전이는 저장값을 다시 읽어 순차 투영한다. 검증 종결 후의 차단 재지적은 재발(`reopened`, `reopen_count` 증가)이고, 종결 없이 사라진 의무는 미확정(`uncertain`)이다. 미확정은 새 `run_id`·재시작 후에도 유실되지 않으며 재발로 세지 않는다. 정책·명세·기준 변경 뒤에는 재관측된 맥락에서만 종결할 수 있다.

## Lean 검증 인식 범위

Lean이 다룰 정확한 범위는 순수 함수 `closure_rejection`의 입력·출력 계약이다.

- 입력: `complete`, `rereported`, `prior_status`, 마지막으로 열린 맥락(`prior_base_sha`, `prior_candidate_sha`, `prior_policy_id`, `prior_spec_id`)과 현재 회차의 후보 맥락(`base_sha`, `candidate_sha`, `policy_id`, `spec_id`).
- 출력: 인정 시 `None`, 거부 시 이유 문자열. 잘못된 호출자 입력(`prior_status`가 `None`이거나 `open`/`uncertain`/`verified_closed`/`non_blocking`이 아닌 값, `rereported`가 불리언이 아닌 값, 누락·빈 문자열·앞뒤 또는 내부 공백·제어 문자를 포함한 맥락 필드)이 전달돼도 `None`을 반환하지 않는다.
- 인정 가능한 선행 상태는 `open`과 `uncertain`뿐이다. `verified_closed`와 `non_blocking`은 전용 이유로 거부하고, 없음·미확인·비정상 상태는 `invalid_prior_status`로 거부한다.
- 거부 우선순위: 같은 회차 재지적 > 재지적 플래그 무효 > 불완전 회차 > 선행 상태 무효 > 종결됨/비차단 선행 > 맥락 입력 불완전 > 기준·정책·명세 변경 > 동일 후보.

다음 검사는 순수 함수 밖에서 강제하므로 Lean 인식 범위에 포함하지 않는다.

- `Closure`와 현재 `Round`의 `head_sha` 및 `source_id/run_id/round_id` 포함 전 필드 결합 대조(`_normalize`/`record_round`).
- 시도·참조·digest 형식, 출처 검증 플래그, 이전 run·없는 의무·비차단 의무에 대한 종결 거부(`record_round`).
- 이력 순번·선행 회차·원자성·멱등 재생과 그로부터의 상태 투영(`record_round`/`_project`/`get_scope_state`).

## 원자성과 이력

- 한 회차 기록은 호출자 연결의 한 트랜잭션 안에서 완료되며 중간 실패 시 전체 롤백한다. 호출자가 이미 트랜잭션 중이면 savepoint로 그 경계만 되돌린다. `COMMIT`이나 savepoint `RELEASE` 자체가 거부된 경우에도 즉시 롤백하므로 실패한 회차 행이 남아 이후 호출자의 커밋으로 저장되지 않는다.
- 같은 회차의 정확히 같은 재전송은 멱등하게 반환한다. 키가 같은데 내용이 다르면 충돌, 순서가 역전되거나 낡은 선행 회차를 가리키면 거부한다.
- 선행 회차 누락·미검증, 순번 공백, 맥락 변경·후보 맥락 충돌 같은 이력 단절은 숨기지 않고 `tracking_gaps`에 노출한다. `no_rounds_recorded`는 실제 회차가 하나도 없을 때만 사용하며, 단절 없는 이력의 `history_intact`는 `True`다.

## 조회

`get_scope_state(conn, repo=, pr=, scope=)` 한 번으로 확인된 미해결, 검증된 종결, 미확정, 재발, 추적 누락, 관측·종결 audit, 회차 이력을 읽는다. 스키마 확인과 회차·관측·종결 조회는 하나의 읽기 스냅샷 트랜잭션에서 수행하며, 호출자가 이미 트랜잭션 중이면 그 트랜잭션을 소유·종료하지 않고 같은 스냅샷만 읽는다. 각 회차는 `as_round_kwargs()`로 #27 `Round` 호환 입력(`base`, `head`, `open_ids`, `verified_closed`, `complete`, `repair_id`)을 제공한다. `verified_closed`는 그 후보 정체성 전체 맥락에서 지금까지 인정된 종결 집합을 누적해 유지하므로 동일 후보의 PASS 재검수에서도 이전 종결 근거를 잃지 않고, 다른 후보 맥락에는 재사용되지 않는다. 이력 단절이 있으면 `complete=False`로 낮춘다.

```sh
cd runner && PYTHONPATH=src python3 -B -m unittest discover -s test -p test_review_obligations.py
```
