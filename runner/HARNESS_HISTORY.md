# 과거 실행 이력 복원과 품질 점검

`harness-data backfill`은 OMB Runner와 Math Runner의 기존 SQLite DB를 읽기 전용으로 열고,
[실시간 피드](HARNESS_DATA.md)가 없는 실행을 분석한다. 원본의 상태, 검수 결과, 모델 선택 정책,
실시간 이벤트와 커서를 변경하지 않는다. 별도 모델 호출이나 서버는 필요 없다.

## 실행 방법

저장소 루트에서 실행한다. 기본값은 DB만 이용한 품질 점검이다. 출력 경로를 지정해야 파일이 생긴다.

```sh
H=runner/bin/harness-data
OMB=runner/state/runner.sqlite3
MATH=math-runner/state/math_runner.sqlite3
OUT=runner/state/harness-history

"$H" --db "$OMB" backfill
"$H" --db "$MATH" backfill
```

저장된 모델 사용량까지 복원하려면 다음과 같이 실행한다. 출력 JSON의 `directory`가 스냅샷 경로다.
다른 DB를 사용 중이라면 해당 파일을 직접 지정한다.

```sh
"$H" --db "$OMB" backfill --with-usage --output "$OUT"
"$H" --db "$MATH" backfill --with-usage --output "$OUT"
```

| 파일 | 단위 | 용도 |
|---|---|---|
| `quality.json` | 한 DB의 한 스냅샷 | 수집 범위, 신뢰성 검사, 주별·도구별 누락, 행 수와 SHA-256 |
| `runs.jsonl` | 실행 1건당 한 줄 | 최종 상태, 상태 전이, 각 시도, 선택 근거, 사용량, 검수 품질 |
| `work-items.jsonl` | 목표 이벤트 1건당 한 줄 | 작업 시작·재개, 기준별 검수와 목표 도달. Math에서는 빈 파일 |

저장 경로는 `OUT/{source}-{snapshot_id}`다. 출력 파일은 소유자만 읽고 쓸 수 있게 만든다.
임시 디렉터리에서 작성을 마친 뒤 이름을 바꿔 한 번에 공개한다. 같은 입력과 옵션으로 다시 실행하면
기존 파일의 내용까지 대조하고 `created=false`를 반환한다. 원본 또는 계측 범위가 달라지면 새 디렉터리가 생긴다.
기존 스냅샷이 손상됐으면 덮어쓰지 않고 종료 코드 2를 반환한다. 종료 코드 0은 점검이나 저장이 끝났다는 뜻이다.
상태 불일치나 미검증 항목은 정상적으로 저장된 스냅샷에도 있을 수 있다.

## 복원 범위와 식별자

- 각 DB를 단일 읽기 트랜잭션에서 조회한다. 두 DB의 시점은 서로 다를 수 있다.
  `time_bounds`는 저장된 실행의 생성·갱신 시각 범위이며 시각 단위는 Unix 초다.
  `created_week_utc`는 실행 생성 시점의 UTC 기준 ISO 주차다. 첫 주와 마지막 주는 일부 기간일 수 있다.
- `coverage.total_runs`는 `historical_runs`, `excluded_live`, `excluded_partial`의 합이다.
  `run.created`가 있으면 실시간, 생성 없이 `run.transition`만 있으면 부분 수집으로 구분해 두 집단 모두 복원에서 제외한다.
  재개 시점에 과거 실행이 이 경계를 넘을 수 있다. 분석 시 출처별로 스냅샷 하나를 고르고,
  이후 실시간 피드에 등장한 같은 실행은 중복 집계하지 않는다.
- `source_key`는 Runner 종류와 DB의 실제 절대 경로를 해시한 값이다. DB 이동이나 같은 경로의 DB 교체를 자동으로 식별할 수 없다.
  `record_id`는 같은 원본의 실행 또는 목표 이벤트를 연결하는 키다. 최신 스냅샷으로 교체할 때 사용한다.
  `snapshot_id`는 자신을 제외한 보고서의 정렬된 JSON과 각 데이터 파일 해시를 반영한다.
  스냅샷 여러 개를 단순 합산하면 같은 실행이 중복된다.
- 실시간 피드의 `stream_id`가 존재하면 `quality.json`의 `live_stream_id`로 대조할 수 있다.
  업무 목표는 여러 실행이 공유할 수 있다. `work_item_ids`를 펼친 뒤 비용을 합산하면 중복될 수 있다.
  복원 대상에 연결된 목표만 수록하며 이미 실시간으로 기록된 목표 이벤트의 원본 커서는 제외한다.
  `evidence[].resolved`는 같은 목표, 실행과 전이 번호가 연결됐는지 표시한다.
  이후 `reopened`가 있으면 이전 도달 기록을 현재 후보의 평가로 사용하지 않는다.

## 데이터를 읽는 기준

[이력 스키마](src/omb_runner/schemas/harness-history-v1.schema.json)는
[실시간 스키마](src/omb_runner/schemas/harness-event-v1.schema.json)의 시도·사용량 정의를 참조한다.
오프라인 검증에서는 두 번째 파일을 같은 이름으로 로컬 스키마 레지스트리에 등록한다.
실행 스냅샷의 `kind`는 `run.history`, 목표 이벤트는 `work_item.history`다.
당시 하네스 코드, 프롬프트, 실험군, 사용자 사후 평가를 추정해서 채우지 않는다.

- `last_context`는 승인·재시도·재개 이후 저장된 맥락이다. 당시 입력을 대표하는 실험 특성으로 간주하면
  결과를 미리 알고 있는 것처럼 분석될 수 있다. 작업·정책 해시도 이 스냅샷의 지문이다.
- `transitions[]`는 원본 전이 순서를 보존한다. `attempts[].attempt`에 실제 실행기·모델·프로필,
  종료 코드, 역할, 검수자 보고, 검증 명령 근거가 있다. 모델 선택 시도는 `selection`에서 후보와
  당시 평가를 읽는다. 모델 선택과 실제 CLI 사용을 구분한다.
- `attempts[].link=direct`는 원본 전이의 `attempt_id`가 직접 가리킨 시도다.
  예전 Runner는 한 전이에 여러 검수 시도가 있을 때 마지막 ID만 기록했다.
  동일 실행의 연속된 검수 시도들이 전이 간 시간 구간 안에 있고 순서와 단계가 맞으면
  앞선 시도를 `inferred_batch`로 표시한다. 사전 검사, ID 공백, 다른 단계와의 혼합,
  근거 부족은 추정하지 않는다. `unlinked`에는 전이 번호가 없다.
  추정된 연결을 빼더라도 원본 시도 수와 보고 사용량은 별도로 보존한다.
- `command_evidence[].reused=true`는 직전 사전 검사와 게이트의 명령 결과 목록이 같고
  중간에 새 구현 시도가 없는 경우다. 일치 근거가 없는 경우를 독립 재실행의 증명으로 삼지 않는다.
  `command_records`는 근거 행 수이므로 실제 테스트 실행 횟수와 다르다.

## 완료와 검수 신뢰도

`quality.cohort`는 실행별 분류다. 위에서 처음 해당하는 한 집단만 배정한다.

| 분류 | 적용 조건 |
|---|---|
| `conflict` | 상태·전이 불일치, 증거 누락, 시간 오류, 연결 오류 등 `issues`가 있음 |
| `dry_or_simulated` | 마지막 dry-run 설정이 참이거나 시뮬레이션 선택 기록이 있음 |
| `nonterminal` | 종료 전 상태. 실제로 프로세스가 살아 있는지는 알 수 없음 |
| `unconfirmed_execution` | 실행 권한이 없거나 dry-run 여부가 기록되지 않은 종료 건 |
| `terminal` | 그 외 종료 건. 취소, 차단, 실패도 포함 |

`issues`는 한 실행에 여러 개가 붙을 수 있다. `cohorts.conflict`가 중복을 제거한 실행 수다.
`simulation_observed=false`는 명시적인 시뮬레이션 표시를 발견하지 못했다는 뜻이다.

`quality.gate_baseline=true`는 다음 근거가 모두 있는 실행만 고른다.

1. `terminal` 집단에서 직접 연결된 게이트가 통과했고 종료 코드가 0이다.
   일반 실행은 `GATING → DONE`을 확인한다. Deliver는 `GATING → DELIVER_PUBLISH → DONE`에서
   게이트와 성공 게시 기록이 같은 후보 SHA를 가리켜야 한다. 게시 승인 대기 후의 재개도 포함한다.
2. OMB는 게이트의 Git HEAD가 실행의 후보 SHA와 같고 작업 트리가 깨끗하다(`matched_clean`).
   미커밋 변경이 있으면 `matched_dirty`, 판정에 필요한 근거가 없거나 다르면 `unproven`으로 남긴다.
3. Math는 대상 파일 SHA-256, 마지막 검수 SHA-256, 게이트 증거 SHA-256이 같다(`matched_file`).
   실제 컴파일 근거는 `compile_passed`와 `compiled_sha256`에서 별도로 조회한다.

이 조건은 게이트에서 확인한 산출물 버전을 비교하기 위한 것이다. 모델의 정답률이나 사용자 목표 달성을 보장하지 않는다.
특히 OMB의 `quality.final_advisory`는 최종 게이트의 미검증 항목을 별도 표시한다.

- `has_unverified`는 검수자가 pass를 보고하면서 미검증 항목을 남긴 역할이 있다.
- `none_reported`는 기록된 미검증 역할 목록이 비어 있다. 모든 요구사항이 검수됐다는 뜻은 아니다.
- `not_recorded`는 판정에 필요한 목록을 확인할 수 없다. `not_applicable`은 OMB의 DONE에 해당하지 않는다.

`pass_advisory`는 개별 검수 시도 단위다. 실행 단위의 `done_advisory`나 `gate_baseline_advisory`와 더하지 않는다.
거짓 완료율이나 모델별 성과 우열을 판단하려면 동일 과제 및 별도의 사후 판정이 필요하다.

## 토큰과 비용

`--with-usage`는 DB가 있는 디렉터리의 `runs/<실행 ID>/logs/` 아래에서만 지원되는 로그 이름을 연다.
원본 경로는 이름과 실행 소속 확인에만 사용한다. 심볼릭 링크와 다중 하드 링크를 거부하고
시도 시간 밖에서 수정된 로그, 중복 참조 및 읽는 동안 바뀐 로그는 집계에서 제외한다.
로그 파일은 DB 트랜잭션에 포함되지 않는다. 이 검사는 파일 진위나 CLI 외부의 추가 호출을 보증하지 않는다.

| 지표 | 분모와 포함 조건 |
|---|---|
| `model_attempts.attempts` | 모델 또는 stdout 경로가 있는 구현·집필·수리·검수 시도. 선택·게이트·사전 검사 제외 |
| `model_attempts.full_tokens` | 그중 전체 스트림에서 유효한 입력·출력 토큰을 모두 읽은 시도 수 |
| `model_attempts.full_cost` | 그중 전체 스트림에서 금액을 읽은 시도 수. 0으로 보고된 금액 포함 |
| `run_usage` | 전체 실행의 토큰·비용 기록 범위. `gate_baseline_usage`는 게이트 기준을 만족한 실행에 한정 |

`attempts[].usage`에는 Codex, OpenCode, Antigravity(`agy`)가 직접 보고한 값만 있다.
`agy`의 입력·출력·캐시 읽기·추론 토큰은 [실시간 수집과 같은 규칙](HARNESS_DATA.md#성공-판정과-비용)으로 읽는다.
부분 집계는 `partial_stream`, 미지원 실행기는 `unsupported`, 사용량 이벤트가 없으면 `no_usage` 등으로 구분한다.
미보고 값은 null이다. 과거 요청 본문과 요청별 경계는 복원할 수 없어 `attempt.requests`는 빈 배열이다.
하나의 시도에 여러 CLI 요청이 있었다면 DB에 연결된 로그에 한정된 수치다.

`quality.token_coverage`, `quality.cost_coverage`의 `all`은 해당 실행에 기록된 모든 모델 시도가 위 조건을 만족한다는 뜻이다.
`some`은 일부, `none`은 충족하는 시도가 없음, `not_requested`는 로그 미조회, `no_model_attempt`는 대상 시도가 없음이다.
`all`을 실제 청구 내역과 동일시하지 않는다. 도구별 보고 범위가 다르므로 항상 `executors`의 누락 분포를 함께 본다.

## 조회 예시

`SNAPSHOT`은 저장 명령이 반환한 `directory`다. 아래 예시는 jq를 사용한다.

```sh
jq '{coverage, cohorts, issues, gates, gate_baseline_advisory, run_usage}' "$SNAPSHOT/quality.json"
jq -c 'select(.quality.cohort=="conflict") | {run_id,state,issues:.quality.issues}' "$SNAPSHOT/runs.jsonl"
jq -c 'select(.quality.gate_baseline and .quality.cost_coverage=="all") |
  {run_id,reported_usd:([.attempts[].usage.reported_cost_usd | numbers] | add)}' "$SNAPSHOT/runs.jsonl"
```

실행·과제·모델 식별자와 연결 가능한 해시가 남아 있으므로 스냅샷과 원본 로그는 로컬에서 관리한다.
특히 Git 추적 경로나 공용 디렉터리를 출력 대상으로 사용하지 않는다. 프롬프트, 명령, 오류, 경로,
세션 ID, 검수 본문은 복원 데이터에 복사하지 않는다.
