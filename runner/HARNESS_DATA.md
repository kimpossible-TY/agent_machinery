# Harness 실행 기록 v1

OMB Runner와 Math Runner가 **실행 당시**의 모델 선택, 검수, 수리와 결과를
각자의 SQLite DB에 자동으로 기록한다. 기존 실행 명령을 그대로 쓴다.
새 서버, 스케줄러, 외부 API, 모델 호출은 필요 없다. 기록은 추천 순위나 승인 판단에 쓰이지 않는다.

[JSON Schema 2020-12](src/omb_runner/schemas/harness-event-v1.schema.json)와
[조회 CLI](src/omb_runner/harness_data.py)가 두 Runner에 공통으로 적용된다.
수집기 설치 이전 실행은 [과거 이력 복원과 품질 점검](HARNESS_HISTORY.md)의 `backfill`로 조회한다.
복원은 기존 피드나 `status`의 실시간 수집 범위를 변경하지 않는다.
OMB의 [Deep Review 관측](REVIEW_DATA.md)은 별도 로컬 테이블에서 회차와 시도를 연결한다.
`reviews`는 이 테이블과 기존 `run.transition`을 함께 읽는다. 파일 경로와 Shadow 순위는
공통 이벤트 피드에 추가하지 않는다.

## 조회와 내보내기

저장소 루트에서 실행한다. 별도 상태 디렉터리나 `--db`를 사용했다면 그 DB를 지정한다.

```sh
H=runner/bin/harness-data
OMB=runner/state/runner.sqlite3
MATH=math-runner/state/math_runner.sqlite3

"$H" --db "$OMB" status
"$H" --db "$MATH" status
"$H" --db "$OMB" export --limit 20
"$H" --db "$MATH" export --run-id "$RUN_ID"
```

- `status`와 `export`는 DB를 읽기 전용으로 연다. 없는 파일이나 심볼릭 링크는 거부한다.
  `status`는 초기 기록이 없는 구버전 DB도 읽는다. 이때 `stream_id`는 null이고 `export`는 종료 코드 2를 반환한다.
- `captured_from_start`는 생성 이벤트가 있는 실행 수다. 업데이트 이후 재개한 과거 실행은
  `partial_runs`, 관측 이벤트가 전혀 없는 과거 실행은 `unobserved_runs`에 속한다.
  이전 기록에 현재 코드 해시나 모델 설정을 소급해서 부여하지 않는다.
- `export`는 표준 출력에 한 줄당 이벤트 하나를 쓴다. 민감한 내부 식별자가 포함될 수 있다.
  보관할 때는 접근을 제한한 경로와 `umask 077`을 사용한다.
- 다음 페이지는 마지막으로 **저장에 성공한** 행의 `stream_id`와 `cursor`로 요청한다.
  DB별로 커서를 분리한다. `--run-id` 필터를 쓴 페이지는 전체 스트림의 커서를 전진시키지 않는다.
  실행 하나에 귀속되지 않는 PM 목표 이벤트는 전체 스트림에서 읽는다.

```sh
"$H" --db "$OMB" export --stream-id "$STREAM_ID" --after "$LAST_CURSOR" --limit 500
```

종료 코드 0은 요청한 읽기나 평가 기록이 성공했다는 의미다. 입력·저장소 오류는 2다.
출력이 도중에 실패하면 마지막으로 반영한 커서부터 재시도한다. 소비자는
`(stream_id, event_id)`로 중복을 제거한다. DB 복제본은 동일한 스트림의 스냅샷으로 다룬다.
동일 DB 복제본에서 서로 다른 실행을 병행할 경우 스트림 분기가 발생하므로 실험에는 새 상태 DB를 쓴다.

## 데이터 계약

`harness_stream`은 DB의 식별자를, `harness_events`는 추가 순서와 데이터 본문을 보관한다.
상태 전이와 그 관측값은 하나의 트랜잭션에서 커밋한다. 기록을 저장하지 못하면 해당 DB 변경도 롤백한다.
이미 수행한 CLI의 파일 변경까지 되돌리지는 않는다. 커밋 전 프로세스가 중단된 시도는 관측하지 못할 수 있다.

공통 필드는 `schema_version`, `source`(omb 또는 math), `stream_id`, `cursor`, `event_id`,
`kind`, `occurred_at`(Unix 초), `run_id`, `transition_seq`, `data`다.
같은 초에 여러 전이가 생겨도 커서 순서로 재생할 수 있다.
실행 키는 `(stream_id, run_id)`, 시도 키는 `(stream_id, data.attempts[].id)`다.
`transition_seq`는 생성 시 0, 전이 시 원본 `transition_events.seq`, 그 밖에는 null이다.

| 이벤트 | 관측 내용 |
|---|---|
| `run.created` | 프로젝트 키, 작업 ID·입력 지문, 기준 버전, 작업 형태, 범위, 실험군, 실행 권한, 재시도 한도 |
| `run.transition` | 전후 상태, 시점별 하네스·검수 정책 지문, 후보 버전, 선택 조건과 순서, 실패 신호, 시도 목록 및 검수 스냅샷 |
| `work_item.linked` | 명시적인 작업과 실행의 연결. 여러 작업이 같은 검수 실행을 공유할 수 있다 |
| `work_item.started`, `work_item.reopened` | 목표의 후보 버전과 필수 검수 역할. 다시 열리면 새 평가 구간이 시작된다 |
| `work_item.checked`, `work_item.goal_reached` | PM 절차가 인정한 검수 결과와 근거가 된 실행·전이. 후보별로 집계한다 |
| `run.feedback` | 종료된 특정 실행에 대한 별도 사용자·비공개 테스트·출시 후 평가 |

### 모델 경로를 복원하는 방법

1. `run.created`의 `mode`로 구현, 검토 전용, 수학 집필과 수리를 나눈다.
   `task_sha256`은 OMB의 목표·인수 기준·검증 명령·수정 범위 또는 Math의 대상·범위·집필 입력에서 계산한다.
   경로가 다른 실험 사이의 대응은 명시적인 `case_id`를 쓴다.
2. 생성 및 전이 시점의 `selection_request`에서 실시간 선택 요청(`live_requested`),
   저장된 결정 파일 지정 여부(`decision_file_supplied`), 프로필, 직접 지정한 CLI·모델,
   비용 선호와 요구 도구를 읽는다. Math는 재개 시 조건이 바뀔 수 있다.
   검토 전용 실행은 역할별 설정에 따라 일반 선택 단계를 건너뛸 수 있다.
   `run.transition`에는 선택 시점의 `selector_policy`, `simulation`, 난이도·영향도,
   `minimum_tier`, 수리 시 하한 조정(`fix_minimum_tier_override`), GUI 요구, 후보 목록과
   `catalog_sha256`도 있다. 후보 순서에는 일시적으로 사용할 수 없는 모델이 포함될 수 있다.
   `verification`에는 검수 역할별 고정 프로필, 허용 등급과 필수 도구가 들어간다.
   `simulation=null`은 미보고다. `dry_run`은 승인 전후에 달라질 수 있다.
   시뮬레이션·미승인 대기·부분 기록을 성공률 모집단에 자동으로 넣지 않는다.
3. `data.attempts[]`의 `role`과 `step`으로 구현·수리·검수·게이트를 구분한다.
   `selection`은 선택 결과다. 실제 CLI 경로는 실행·검수 시도의 `executor`, `profile`, `model`과
   `requests[]`에서 읽는다. 할당된 후보가 한도나 오류로 바뀔 수 있다.
   병렬 검수 한 번에 여러 시도가 들어간다. 배열 순서는 기록 순서이며 실제 병렬 시간은 시작·종료 시각으로 확인한다.
4. `requests[]`에는 각 CLI 요청 순서대로 단계, 상태, 종료 코드, 프롬프트 SHA-256과 UTF-8 바이트 수,
   요청한 추론 강도, 세션 재사용 요청 여부, 읽기 전용 요청 여부와 계측값이 있다.
   계측된 CLI 요청이 없으면 빈 배열이다. Math의 호환 수리 시도 하나에는 읽기 전용 요청과
   수정 요청이 함께 있을 수 있다. 비용을 집계할 때 각 요청의 `usage`를 한 번씩 읽는다.
   실행 전 점검 실패도 요청에 기록되므로 요청 수만으로 실제 모델 호출 수를 확정할 수 없다.
   `harness.code_sha256`은 설치된 Runner 패키지의 Python 파일과 JSON 스키마 지문이며 프로세스마다 한 번 계산한다.
   `policy_sha256`은 단계별 검수 정책의 지문이다. 외부 CLI 바이너리나 외부 모델의 내부 버전은 포함하지 않는다.
5. `signal`은 관측 신호다. 예를 들어 `quota_429`와 `gate_failed`는 다른 종류의 실패다.
   여러 시도의 상세 상태는 각 시도별로 본다. 한 번의 게이트 재시도에 여러 모델 호출이 들어갈 수 있다.
   `approval`은 승인 경로를 통과했다는 뜻이며 실제 사람이 개입했다는 증거는 아니다.

### 성공 판정과 비용

- `worker_status=completed`, 검수자가 주장한 `reported_verdict`, 검수 스냅샷 `checks`,
  게이트 결과 `gate_passed`, 실행의 `DONE`, PM 목표 도달과 사후 평가를 별개로 유지한다.
  `checks`는 반복될 수 있다. 미검증 항목이 남은 pass는 스냅샷에서 unverified로 표시한다.
  `checked_revision`은 보고된 버전이고 `checkout_revision`은 Runner가 확인한 체크아웃 근거가 있을 때만 채운다.
  OMB의 `candidate_dirty=true`이면 Git HEAD만으로 실제 산출물 바이트를 식별할 수 없다.
  Math의 `verified_revision`은 검수한 파일의 SHA-256이고 컴파일 실행 여부와 결과는 별도 필드다.
- `command_evidence`에 검증 명령의 지문, 실제 종료 코드, 타임아웃, 테스트 로그 판정과 테스트 수를 기록한다.
  종료 코드 0이더라도 테스트가 전부 생략되면 미검증일 수 있다. `reused=true`는 앞선 사전 검증 결과의 재사용이다.
  검증 명령이 없거나 관측하지 못한 경우를 통과로 환산하지 않는다.
- `usage`는 Codex의 `turn.completed`, OpenCode의 `step_finish`, Antigravity(`agy`)의
  최상위 JSON `usage`에서 직접 보고된 값이다. `agy`는 한 요청의 합계를 한 번만 기록한다
  (`reported_steps=1`). `cache_read_tokens`는 `cached_input_tokens`, `thinking_tokens`는
  `reasoning_tokens`에 대응한다. 캐시 쓰기와 금액은 미보고다. 요청이 중단되거나
  `ERROR`로 끝나면 보고된 토큰을 `partial_stream`으로 남긴다. 1 MiB를 넘는 단일 응답,
  잘린 JSON, 여러 응답이 섞인 로그는 집계하지 않는다.
  입력·출력·캐시 읽기·쓰기·추론 토큰의 포함 관계는 실행기별로 다르다. 다섯 값을 단순 합산하지 않는다.
  OpenCode의 `reported_cost_usd`는 CLI 보고액이다. 실제 결제액은 별도로 확인한다.
  다른 도구, 미보고·잘못된 값은 null이다. 누락을 0으로 대체하거나 다른 세션의 비용을 배분하지 않는다.
  추가 모델 호출이나 CLI 외부 서비스 비용을 포괄하지 않는다.
- `full_stream`은 해당 실행의 구조화된 표준 출력 전체를 읽었다는 의미다.
  중단·파싱 오류·중복 OpenCode 단계 ID·읽기 한도에 걸리면 `partial_stream`으로 구분한다.
  상한은 로그당 64 MiB, 행당 1 MiB, 사용량 이벤트 10만 건이다. 부분 집계는 총비용과 분리한다.
  통계를 낼 때는 표본 수와 사용량·비용을 확인할 수 있는 요청 비율을 함께 표시한다.

## 실험과 평가

기존 실행을 시작하는 명령에 선택적인 환경변수 `HARNESS_EXPERIMENT_ID`, `HARNESS_VARIANT`,
`HARNESS_CASE_ID`를 지정한다. 예를 들어 실험 ID가 `repair-v1`이면 동일 과제 `case-17`을
`baseline`과 `candidate`로 구분할 수 있다. 실험 ID가 없으면 나머지 두 값은 무시한다.
생성 시점에만 읽으므로 재개할 때 값을 다시 줄 필요가 없다. 이 태그는 모델을 지정하거나 정책을 바꾸지 않는다.

사후 평가가 있을 때만 다음 명령을 사용한다. `TARGET`은 종료 전이의 `event_id`다.
`--key`는 DB 내에서 평가 한 건을 식별하는 키다. 동일 키와 동일 내용으로 재시도하면
`inserted=false`를 반환하고 같은 키로 내용을 바꾸면 거부한다. 새 판정은 새 키로 남긴다.

```sh
"$H" --db "$OMB" feedback --target-event "$TARGET" --key "$EVALUATION_ID" \
  --origin held_out --verdict fail --category implementation --evidence-sha256 "$EVIDENCE_SHA256"
```

평가 출처는 `user`, `held_out`, `post_release`이고 판정은 `pass`, `fail`, `unverified`다.
선택적인 원인 범주와 증거 파일 해시는 입력자가 제공한다. CLI는 파일을 열거나 증거의 진위를 판정하지 않는다.
이 명령은 종료 상태와 후보를 대조하고 `harness_events`에만 추가한다. 승인·게이트·PM 목표·추천 순위를 변경하지 않는다.
예를 들어 실행이 DONE인데 동일 산출물의 비공개 테스트에서 실패했다면 거짓 완료 분석의 대상이다.
평가가 없으면 사후 결과를 알 수 없다.

## 개인정보와 유지보수

새 피드에는 프롬프트·원문 명령·로그·오류 전문·검수 본문·CLI 세션 ID·파일 경로를 넣지 않는다.
프로젝트 및 할당량 그룹은 해시로 구분한다. 작업·실행·역할·모델·실험의 기계 식별자는 보일 수 있다.
식별자에 비밀이나 개인정보를 넣지 않는다. 해시는 연결 가능한 데이터다. 원래 Runner DB와 로그에는
민감한 정보가 남을 수 있으므로 원본 DB를 배포하지 않는다.

두 Runner의 독립 설치를 위해 `harness_capture.py`를 각 패키지에 포함한다. 변경할 때는 두 파일을
동일하게 유지하고 스키마, 수집기와 소비자를 함께 검증한다. 기존에 발행된 이벤트 의미를 바꾸는 변경은
새 버전을 쓴다. 과거 이력은 별도 스냅샷으로 관리한다. 이 수집기는 Tail Dashboard 표시나 정책 변경을 수행하지 않는다.

```sh
PYTHONPATH=runner/src python3 -B -m unittest discover -s runner/test -p 'test_harness*.py'
PYTHONPATH=math-runner/src python3 -B -m unittest discover -s math-runner/test -p 'test_harness*.py'
# 선택적으로 Draft 2020-12 검증을 포함하여 실행
PYTHONPATH=runner/src uv run --no-project --with jsonschema python -B -m unittest discover -s runner/test -p 'test_harness*.py'
```
