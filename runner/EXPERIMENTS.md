# Experiment Manager

실험을 등록하고, 측정이 막힌 이유와 다음 검토 기한을 추적하는 로컬 명령이다. 이 문서의 명령은 저장소 루트에서 실행한다. Python 3.11 이상과 Git을 사용한다. 별도 서버나 모델 호출이 없다.

| 먼저 확인할 일 | 명령 |
|---|---|
| 명시적 Shadow 목록 | `runner/bin/experiment-manager list --category named` |
| 대상별 측정 방법과 중단 기준 | `runner/bin/experiment-manager status --id finder-ranking` |
| 현재 소스와 등록부 대조 | `runner/bin/experiment-manager inventory` |
| 마지막으로 저장한 기한과 미결 항목 | `runner/bin/experiment-manager list --local` |
| 특정 결정의 근거 확인 | `runner/bin/experiment-manager status --id finder-ranking --history` |

## 1. 무엇을 관리하는가

[등록부](experiments/registry.json)는 `project, id, revision`으로 정의를 찾는다. 최초 조사에서 기존 항목 49개와 제안 단계인 `review-control` 1개를 구분했다. `agent_machinery` 41개, `lagrangian` 8개, `task-planner` 1개다. 같은 기능의 플래그·명령·실행 지점은 `entry_points`로 묶었다.

| 분류 | 개수 | 판단 기준 |
|---|---:|---|
| `named` | 17 | 명시적 Shadow 진입점과 연구용 실행 경로 |
| `support` | 9 | 수집·조회·동결 등 관측을 지원하는 기능 |
| `related` | 15 | 연관된 비교·재생·권고 기능 |
| `warn` | 8 | 별도 프로젝트의 경고 규칙. 경고 의도부터 확인 |
| `planned` | 1 | 대형 PR 검수 수렴 제어의 사전 평가용 정의 |

`owner_role_proposed`와 `decision_role_proposed`는 담당 후보를 나타낸다. 실제 배정과 활성 상태는 별도로 확인해야 한다. `current_enabled: null`은 미확인이다. 전송, 실행 권한, 승격은 [제안 정책](experiments/policy.json)에서 꺼져 있다. 실험 등록, 기한 경과, 제안 기록은 기존 Runner 검수·수리·배포에 영향을 주지 않는다.

`revision`은 관리 정의의 개정 번호다. `version`은 하나의 측정 계약을 확인한 때만 둔다. 연구 코드의 `shadow-study`와 동결 계약은 `shadow-study-1`, `shadow-selective`의 보고서는 `selective-v1`이다. 영역별 규칙 버전과 선택적 비교 설정은 각 보고서에서 다시 확인한다.

### 새 항목을 추가할 때

1. [스키마](experiments/registry.schema.json)에 맞게 출처·기준 방식·유효 단위·지표·중단 조건·다음 조치·복귀 방법을 적는다. 측정 정의나 버전이 바뀌면 새 revision을 등록한다. 이전 결정은 기존 revision의 원장에 보존한다.
2. 신뢰한 기준과 후보를 각각 `inventory --repo <checkout>`로 확인한다. 새 표식은 `unregistered`, 예상한 소스나 선언의 누락은 `missing`, 다른 브랜치·연구 자료의 부재는 `pending_source`로 분리한다. `unscanned`와 `version_changed`도 검토한다. 종료 코드 0은 조회 성공을 뜻한다.
3. 프로필은 해당 운영자가 명시적으로 지정한다. 예를 들어 `inventory --profile <profile.json> --project lagrangian`은 현재 경고 이름과 과거 이름을 비교한다. 저장소의 예시 프로필과 실제 운영 프로필은 다를 수 있다.

검사는 Git에서 추적하거나 무시하지 않은 Python 파일의 AST를 읽는다. 대상 코드를 가져와 실행하지 않는다. 지정한 문자열 표식, Shadow 클래스, 명령과 일부 상수 버전을 찾는다. 동적 문자열·간접 호출·외부 배포 상태·다른 언어의 신규 기능은 수동 확인이 필요하다. 정적 표식이 없는 연관 기능도 등록부에서 추적한다.

## 2. 보고서를 읽어 진단하기

`assess`는 원본 보고서와 시각을 입력받는 읽기 전용 계산이다. 동일한 `--as-of`와 자료로 재생할 수 있다. `--started-at`과 `--decision-due-at`은 가상 시계를 위한 옵션이다. 시각은 초 단위 UTC를 사용한다.

```sh
em=runner/bin/experiment-manager
"$em" assess --id finder-ranking --as-of 2026-12-26T00:00:00Z \
  --report runner/test/fixtures/experiments/finder.json
"$em" assess --id ops-shadow-selector --as-of 2026-12-26T00:00:00Z \
  --report runner/test/fixtures/experiments/decision_ops.json
"$em" assess --id review-control --as-of 2026-12-26T00:00:00Z \
  --started-at 2026-12-01T00:00:00Z
```

- **Finder**는 #14의 `harness-data reviews` v1 JSON을 파일 단위로 받는다. 같은 보고서 안에서 프로젝트·PR·전임 회차·완료 상태·현재 버전을 확인하고, 생산자가 처음 평가한 `ranked` 비교만 센다. 생산자가 동일 head를 제외한 결과를 사용한다. 단일 실행만 내보내면 전임자가 빠질 수 있다. 전체 DB 보고서로 재확인한다. `residual_auc`는 세 순서별로 잔여 앵커 수에 가중한 평균이다. 분모가 0이면 `null`이다.
- **보관한 #14 자료**는 독립 DB 3개의 요약이다. 세 번 모두 검수를 마쳤지만 비교 가능한 전환이 없었다. 계획 행 부재, 전임 회차 부재, 토크나이저 사용 불가를 따로 집계한다. 여러 DB를 시간순으로 이어 붙이지 않는다.
- **Decision Ops**는 기존 집계의 `globally_deduplicated_by_report_json` 배열에서 selector·acceptance·egm을 구분한다. 복제 위치만 다른 행은 재집계하지 않는다. 고유 보고서 4개 모두 독립성이 없어 승격 표본은 0개다.
- **미연결** 항목은 `unconnected`로 남는다. 경고·연구·지원 도구의 파일 존재만으로 성공이나 안전을 판단하지 않는다. 보고서에 있는 실행 관련 필드는 권한으로 사용하지 않는다.

### 검수 제어의 가상 평가

이 예시는 모의 자료이므로 유효 PR 수는 0이다. `review-control` 정의에만 연속 실제 PR 10개, 그중 수정 후 재검수한 PR 3개라는 검토 목표를 적용한다. 숫자는 제안값이다.

```json
{
  "schema_version": 1, "project": "agent_machinery", "id": "review-control",
  "revision": 1, "version": "proposed-review-control-v1",
  "consecutive_window_complete": false, "recovery_drill_passed": false,
  "prs": [{
    "pr": 17, "source": "fixture", "complete": true, "repaired_and_rechecked": true,
    "prior_required": 2, "prior_checked": 2, "processing_ms": 830,
    "unsafe_events": 0, "extra_model_calls": 0, "side_effects": 0
  }]
}
```

관측기가 연속 범위를 확인해야 한다. PR 번호는 이슈와 섞일 수 있어 번호의 연속성으로 판단하지 않는다. `live`로 표기한 행은 진단 집계에만 쓰고, `fixture`·`replay`·`simulation`은 제외한다. 같은 PR의 다른 값은 충돌로 남긴다. 필수 이전 의무 누락과 안전 위반은 검토 목표보다 우선한다. 처리시간 p95는 관측값의 최근접 순위로 계산한다. 복구 훈련과 시간 목표를 따로 표시한다. 제출자가 쓴 `live` 표기나 창의 완전성만으로 출처를 보증할 수 없으므로 `trusted_current_evidence`는 항상 거짓이다.

## 3. 기한과 제안 기록

아래 명령부터 로컬 상태를 쓴다. 신뢰한 체크아웃에서 직접 실행한다. 사용자의 계정 정보로 홈 디렉터리를 찾아 `~/.omb-experiments/journal.sqlite3`를 사용한다. 관리 DB 경로를 후보, 명령 인수, `HOME` 값으로 선택할 수 없다. 디렉터리 권한 0700과 파일 권한 0600을 확인한다. 원문 대신 허용한 통계와 정의·정책·입력의 지문을 남긴다.

```sh
em=runner/bin/experiment-manager
"$em" reconcile --project agent_machinery
"$em" list --project agent_machinery --local
"$em" status --id finder-ranking
```

첫 `reconcile`이 프로젝트 항목을 등록한다. 나머지 두 프로젝트는 이름을 명시해 별도로 처리한다. 7일 뒤에도 로컬 담당자가 없으면 `triage_due`로 표시한다. 보고서 없는 갱신은 저장된 관측을 유지하며 기한만 다시 계산한다. 자료 공급 중단이 확인되면 `reconcile --id finder-ranking --missing`으로 표시한다. 원장 장애가 나면 최신 원장을 확인하고 다시 갱신한다. 검수 정책과 수리 예산을 초기화하지 않는다.

### 로컬 담당과 검토 시작

`record`는 직전에 읽은 `local.sequence`와 `local.observation.fingerprint`를 요구한다. 아래 예시의 `jq`는 두 값을 편리하게 읽기 위해 사용한다. 갱신이 경합하거나 근거가 바뀌면 오래된 기록을 거부한다.

```sh
em=runner/bin/experiment-manager
before=$("$em" status --id finder-ranking --revision 1)
"$em" record --id finder-ranking --revision 1 --action take --rationale triage \
  --expected-sequence "$(printf '%s' "$before" | jq -er .local.sequence)" \
  --expected-evidence "$(printf '%s' "$before" | jq -er .local.observation.fingerprint)"
```

`take`는 현재 OS 사용자가 로컬 후속 확인을 맡은 사실만 기록한다. 프로젝트 의사결정권은 별도다. 관찰 시계는 현재 `candidate`인 Finder에서만 새 v1 보고서와 프로젝트 달력을 받아 시작할 수 있다. 실제로 확인한 시간대, 휴일과 유효 기한을 제공한다. 다음은 달력 형식 예시다.

```json
{"project":"agent_machinery","zone":"Asia/Seoul","holidays":["2026-12-25"],"through":"2027-01-31"}
```

```sh
"$em" reconcile --id finder-ranking --report "$reviews_json" --start-calendar "$calendar_json"
"$em" reconcile --id finder-ranking --report "$new_reviews_json"
"$em" status --id finder-ranking --history
```

`--start-calendar`는 첫 시작에만 사용한다. 관찰을 켜거나 추가 검수를 실행하는 명령은 없다. 시작 후 14일과 표본 목표를 확인한 때 중 빠른 시점이 검토일이다. 그때부터 주말과 휴일을 제외한 3영업일 뒤 같은 현지 시각을 UTC 마감으로 기록한다. 달력이 마감을 덮지 못하면 기록을 거부한다. `list --local`은 마지막 갱신의 스냅샷이다. 기한 도래는 다음 명시적 `reconcile`에서 반영한다. 백그라운드 작업이 없다.

| `record --action` | 필요한 내용과 결과 |
|---|---|
| `take` | 로컬 후속 검토 담당 |
| `hold` | 사유, `--until`, `--plan` 필수. 후속 검토일에 다시 표시 |
| `extend` | 검토일 도달, 목표 미달, 사유 `insufficient-data` 또는 `measurement-failure`. 계획과 새 날짜를 지정해 한 번만 연장 |
| `propose-limited` | 현재 후보에 유효 비교와 효과 분모가 있을 때 제한 시험을 제안 |
| `propose-keep`, `propose-retire` | 상시 검증으로 유지하거나 정리하는 안을 기록 |
| `link-change` | `--change-pr`로 후속 PR 번호를 제안에 연결. 병합·배포 여부는 별도 확인 |
| `withdraw` | 이전 제안을 철회하고 과거 이력을 보존 |

제안 후 관측 근거가 달라지면 제안과 연결된 PR은 과거 이력에만 남긴다. `record --help`에서 사유와 계획의 허용값을 확인한다. 안전 사유의 우선순위는 `rollback_needed`, `safety_violation`, `decision_overdue`, `measurement_blocked`, `review_due` 순이다. 적용 후 복귀 판정은 신뢰한 실제 적용 기록이 연결된 뒤에 사용할 수 있다. 현재 버전은 실제 승인·적용·종결을 기록하거나 강제하지 않는다.

## 4. 연결 경계와 검사

[GPT Dots 모의 연동](../runner-observer-mcp/EXPERIMENT_EVENTS.md)은 독립된 전송 시험이다. [검수 수렴 모델](REVIEW_DECISION.md)은 별도 순수 함수다. 어떤 읽기 명령도 원장 갱신, 모델 호출, 외부 발송, 병합을 실행하지 않는다.

```sh
(cd runner && PYTHONPATH=src:test python3 -B -m unittest discover -s test -p 'test_experiment*.py')
```
