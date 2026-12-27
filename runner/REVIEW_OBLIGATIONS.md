# 검증 의무 원장 계약 (`review_obligations`)

`runner/src/omb_runner/review_obligations.py`는 이미 외부에서 검수·정규화된 원인 ID와 해결 근거 digest를 호출자가 넘긴 전용 SQLite 연결에 저장하는 **Shadow 전용 원장**이다. 승인, 병합, 재시도, 수리 실행, 정책 변경 권한을 부여하지 않는다(`shadow_only=True`, `authorizes_merge=False`). 기존 Runner 실행기와 병합·검수 정책 동작은 변경하지 않는다.

## 책임 경계: 누가 검증하는가

| 계층 | 책임 | 하지 않는 일 |
|---|---|---|
| 외부 호출자·상위 검수 계층 (#24·#25 등) | 보고서 파싱, 지적 원문·위치 해석, 원인 ID 지정, `verified-fix/v1` 판독, Git 후보·시도·스냅샷·출처 진위 검증, 정규화 입력 생성(`provenance_verified=True`) | 원장의 SQLite 상태 직접 수정 |
| 검증 의무 원장 (`review_obligations.py`) | `(repo, pr, cause_id)` 기반 의무 정체성 안정화, 관측과 종결 증거의 분리 저장, 스칼라·식별자·경로·토큰 차단, 미검증 출처 및 외부 증거 거부, 회차 원자성·멱등 재전송·순서 역전/충돌 거부, 종결 조건 강제, 이력 단절·추적 누락 노출 | 보고서 파싱, 문구·위치·태그 유사성 자동 병합, `verified-fix/v1` 판독, 수렴 의사결정·예산 계산(#27), 승인/병합 권한 부여, 네트워크·실모델·운영 DB 접근 |

## 의무 정체성과 저장 금지 규칙

- **의무 정체성**: 신뢰된 `(repo, pr, cause_id)`로 결정적 ID(`obl_<sha256>`)를 생성한다. `cause_id`는 `규칙/행동/반례` 3단 형식(`REVIEW_DATA.md`와 동일)만 허용한다.
- **관측 분리 보존**: 같은 원인에 대한 여러 관측(`attempt_id`, `ref`, `observation_digest`, `severity`, 선택적 `related_prior_obligation_id`)을 `obligation_observations`에 모두 보존한다. 문구 digest·위치·태그가 같아도 다른 `cause_id`는 합치지 않는다.
- **저장 금지**: 지적 원문, 근거 문장, 로컬 절대 경로(`/...`, `~/...`, `C:\...`, `file://...`), 인증 토큰(`ghp_`, `github_pat_`, `sk-`, `AKIA...` 등)은 입력 검증 단계에서 거부한다.

## 종결 및 상태 전이 규칙

- **즉시 거부(트랜잭션 롤백)**:
  - `provenance_verified`가 정확히 `True`가 아닌 회차·관측·종결 증거(`UnverifiedProvenanceError`).
  - 다른 저장소·PR·스코프·기준(`base_sha`)·후보(`candidate_sha`)·정책(`policy_id`)·명세(`spec_id`)·의무 ID 또는 미존재/비차단 의무를 가리키는 증거(`ForeignEvidenceError`).
  - 잘못된 스칼라(`bool`/`int` 혼용 등), 빈 ID, 형식 오류(`ValidationError`).
  - 같은 `round_id` 또는 같은 `(repo, pr, scope, round_seq)`의 내용 불일치(`RoundConflictError`), `round_seq` 역전 또는 과거 회차 분기(`RoundOrderingError`).
- **종결 불인정(기록하되 `credited=False`, 추적 누락에 노출)**:
  - 같은 회차의 차단(`BLOCKER`, `SHOULD_FIX`) 재지적은 종결 증거보다 우선한다.
  - 불완전 회차(`complete=False`), 근거 없는 소멸, 일반 `PASS`, 마지막 지적과 동일한 `candidate_sha`의 종결 시도는 종결이 되지 않는다.
  - `policy_id`, `spec_id`, `base_sha` 변경 회차 또는 기존 의무의 활성 맥락과 불일치한 종결 시도는 자동 종결하지 않으며 변경 사실을 `tracking_gaps`에 남긴다.
- **재발과 미확정 구별 및 유지**:
  - `verified_closed` 이후 차단 재지적은 **재발(`reopened`, `reopen_count += 1`)**이다.
  - 이전 `open` 또는 `uncertain` 의무가 재지적·검증 종결 없이 사라지면 **미확정(`uncertain`)**이 되며, 이후 회차·새 `run_id`·재시작에서도 검증 종결 전까지 유실되지 않는다. `uncertain`에서 다시 지적되어도 재발로 세지 않는다.
  - 선행 회차 누락(`missing_predecessor_link`, `unverified_predecessor`, `sequence_gap`, `missing_initial_rounds`)은 숨기지 않고 `tracking_gaps`에 노출한다.

## 조회 및 검증

- `get_scope_state`: 확인된 미해결(`confirmed_open`), 검증된 종결(`verified_closed`), 미확정(`uncertain`), 재발(`reopened`), 추적 누락(`tracking_gaps`)을 반환한다.
- `get_round_history` / `get_decision_rounds`: 시간순 회차 이력과 `#27 Round` 호환 입력(`base`, `head`, `open_ids`, `verified_closed`, `complete`, `repair_id`)을 제공한다.
- `get_observations` / `get_closures`: 보존된 관측과 종결 감사 기록을 조회한다.

```sh
cd runner && PYTHONPATH=src python3 -B -m unittest discover -s test -p test_review_obligations.py
```
