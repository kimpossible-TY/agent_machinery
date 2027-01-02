# Deep Review 관측과 Finder Shadow

`code-review-deep`의 회차와 실제 시도를 OMB Runner의 기존 SQLite에 기록한다.
Shadow는 두 Finder가 전체 범위를 검토하는 동안 다른 순서로 읽었다면 어느 지적의
근거 파일을 먼저 만났을지 계산한다. Finder·Synth·수리 프롬프트에 추천 순위나
예산을 넣지 않는다. 검토 범위, 호출 조건, 모델 배정, 재시도와 병합 기준을 그대로 유지한다.
이전 PASS로 새 후보를 승인하거나 자동으로 정책을 갱신하지 않는다.

## 설정과 조회

| 환경변수 | 기본값 | 동작 |
|---|---|---|
| `OMB_REVIEW_CAPTURE` | `1` | 회차, 파일, 시도, 지적 위치를 로컬에 기록한다. `0`이면 새 관측과 Shadow를 함께 끈다. |
| `OMB_FINDER_SHADOW` | `0` | `1`이면 Finder를 보내기 전에 순위를 고정하고, 판정 후 예산별 포함률을 비교할 수 있다. |

두 변수는 실행기를 시작하는 **프로세스 환경**에서 읽는다.
`~/.config/omb-runner/host.env`는 자원·시간 제한을 조정하는 키만 허용하므로
이 파일에 `OMB_REVIEW_CAPTURE=0`을 적어도 수집이 계속된다. 새 관측을 중지하려면
해당 셸에서 `export OMB_REVIEW_CAPTURE=0`을 실행한 뒤 Runner를 시작한다.
`1`, `true`, `yes`, `on`이 참이다. 재개할 때도 같은 설정과
Python 환경을 사용한다. 이미 고정한 순위는 재개해도 바뀌지 않는다. 수집을 꺼도
기존 [Harness 이벤트](HARNESS_DATA.md)와 검수에 필요한 패치·실행 이력은 남는다.

다음 명령은 저장소 루트에서 기존 DB를 읽는다. 모델을 호출하거나 스키마를 바꾸지 않는다.

```sh
H=runner/bin/harness-data
DB=runner/state/runner.sqlite3
"$H" --db "$DB" reviews
"$H" --db "$DB" reviews --run-id "$RUN_ID"
"$H" --db runner/state/github-merge-gate/runner.sqlite3 reviews
```

`--state-dir`이나 `--db`를 바꾼 경우 실제 DB를 지정한다. 이 기능은 OMB 전용이다.
새 Runner가 처음 DB를 열 때 관측 테이블을 추가한다. 기존 이력에서 과거에 고정하지
않은 순위는 만들지 않는다. 미설치 스키마, 없는 DB·run 등은 조회 종료 코드 2다.

### 선택 사항 · 이전 지적의 해결 근거 비교

```sh
"$H" --db "$DB" reviews --receipts
"$H" --db "$DB" reviews --receipts --links links.json --run-id "$RUN_ID"
```

`receipts.rounds`는 독립적인 사후 관측이다. 선택하지 않으면 기존 출력이 유지된다.
실행 중 판정·프롬프트·재시도·DB 스키마는 그대로다. `authorizes_merge`는 항상 거짓이다.
이 데이터와 연결 파일은 로컬에만 보관한다. 보고서에 지적 원문, 근거 문장, 파일 경로를 싣지 않는다.

첫 조회의 `source_id`, `identity_sha256`와 `observations`에서 필요한 항목을 골라 다음 형태로 연결한다.
키는 회차 번호다. 파일은 1 MiB 이하이며 선택한 회차와 그 선행 회차만 포함한다.

```json
{
  "1": [{
    "source_id": "<stream_id>",
    "identity_sha256": "<round digest>",
    "attempt_id": 6,
    "ref": "synth.1",
    "text_sha256": "<finding digest>",
    "causes": ["evolution-v1/cli/linter", "evolution-v1/reviewer/name"]
  }]
}
```

원인 ID는 규칙 버전/대상 동작/반례로 구성한다. 세 부분은 각각 영숫자로 시작하는 1~64자의
ASCII 영숫자와 `_.-`만 쓴다. `finder1.1`은 해당 시도의 원본 순번 0이다. 중복도 순번을 유지한다.
문구나 위치가 비슷하다는 이유로 자동 연결하지 않는다. 원인 지정은 사람의 판단이며, 출처·시도·해시가
다르면 조회가 실패한다. 위치나 스냅샷이 불확실하면 연결을 보류한다. 짧은 파일명은 전체 경로가
같은 관측에 있고 그 파일로 유일하게 해석되는 반복 인용일 때만 허용한다.

- 이전 회차는 같은 저장소·PR·역할·기준에서 미리 고정된 `previous_id`를 따라간다.
  `--run-id`는 해당 실행만 출력하되 비교를 위해 선행 회차를 읽는다. 최초 관측으로 과거 의무의 부재를 보장할 수 없다.
- 전체 관측 중 최종 Synth의 BLOCKER와 SHOULD_FIX가 차단 원인을 만든다. `comparison.prior`는
  이전 항목마다 `still_open`, `closed`, `unclear` 중 한 값을 갖는다. 신규와 재발은 따로 표시한다.
  미언급과 일반 PASS는 `unclear`다. 현재 재지적은 종결 근거보다 우선한다.
- 이 단계에서 확인 가능한 종결은 같은 후보에서 끝난 Synth의 기존 `evidence` 문자열에
  `verified-fix/v1 <원인 ID> <경로>:<행> <수정 근거>`가 있고, 해당 파일이 이전 head 이후 바뀌었으며
  시도·후보·명세·정책·관측이 일치한 경우로 제한한다. 자유 형식 근거를 추측해 변환하지 않는다.
  원문 내용의 타당성은 독립 검수자의 판단에 의존한다. `--links`로 종결을 선언할 수 없다.
- `sample=false`인 미완료·누락·동일 후보 회차는 추세에서 제외한다. 누락이 있으면
  `unresolved`는 확인한 부분집합이다. `same_input`과 `same_result`로 재저장 여부를 비교한다.
  비교 가능한 두 연속 변경에서 미해결 수가 줄지 않으면 `stall_reason`에 이유만 남긴다.

### 선택 사항: 네트워크 없이 토큰 측정하기

Python 3.11+ 표준 라이브러리만으로 검수와 기본 기록이 동작한다. 패치 토큰과
순위가 필요하면 **Runner를 실행하는 Python 환경**에 `runner[review]`의
`tiktoken==0.14.0`을 준비한다. 별도 프로세스도 같은 인터프리터를 `-I`로 사용한다.
다음은 로컬 wheel과 검증된 사전이 있는 경우의 예다.

```sh
python3 -m venv "$REVIEW_VENV"
"$REVIEW_VENV/bin/python" -m pip install --no-index --find-links "$WHEEL_DIR" 'tiktoken==0.14.0'
export TIKTOKEN_CACHE_DIR="$RANKS_DIR"
PYTHONPATH=runner/src "$REVIEW_VENV/bin/python" -B -c \
  'from omb_runner.review_tokens import cache_path, encoding; print(encoding(cache_path()).name)'
```

사전 디렉터리는 절대 경로로 지정한다. 파일명은 `fb374d419588a4632f3f557e76b4b70aebbca790`,
내용은 `o200k_base`의 병합 순위, SHA-256은
`446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d`다.
`TIKTOKEN_CACHE_DIR` 미지정 시 `DATA_GYM_CACHE_DIR`, 그다음 시스템 임시 디렉터리의
`data-gym-cache`를 찾는다. 빈 값은 캐시 사용을 끈다. 심볼릭 링크, 버전·해시 불일치,
파일 누락은 미측정이다. 사전을 내려받거나 수정하지 않는다.

선택한 **기존** 검토 명령의 실행 파일을 다음과 같이 바꾼다. 실제 검토는 기존 승인과
비용 규칙을 따른다. 별도 검토를 추가할 필요가 없다.

```sh
OMB_FINDER_SHADOW=1 "$REVIEW_VENV/bin/python" -B runner/bin/omb-runner "$@"
```

## 기록과 계보

| 로컬 테이블 | 의미 |
|---|---|
| `review_rounds` | 저장소 키, PR, 역할, 이전 회차, 유효 base·head·candidate, 작업 트리·정책·계약·diff·저장한 패치·목록의 지문, 시간과 결과 |
| `review_files` | 경로와 순서, 파일 종류, Git 객체 ID, 변경·삭제·이름 변경의 양쪽 경로, 누적·직전 토큰과 필수 여부 |
| `review_attempts` | `step_attempts.id`당 한 행. Finder 1·2 또는 Synth, 시도 번호, 실행기, 상태, 시간, 출처와 사용량 |
| `finding_observations`, `finding_locations` | 원본 시도·지적 순번, 문장 해시, 정확한 중복, 심각도, 대표·관련 경로와 행, 해석 방식과 실패 사유 |
| `shadow_plans`, `shadow_scores` | 버전, 입력·그래프·계획 지문과 상태, 파일별 종류 가중치, 이력·PPR 원시값과 정규화값, 점수와 잔여 순위 |
| `review_capture_failures` | 관측 준비 또는 시도 저장 실패의 시점·단계와 예외 종류 |

같은 실행·역할·입력의 재시도는 시도 행만 추가한다. 입력이 바뀌면 대기 중이던 회차를
`superseded`로 표시한다. 원래 입력으로 돌아오면 처음 고정한 계획을 사용한다.
같은 계보·head를 재검토한 경우 최초 유효 완료만 이력과 비교에 쓰고 사용량은 모두 센다.
일반 검토는 Git 공통 디렉터리 기준 저장소를, `deliver`는 GitHub 저장소와 PR을 구분한다.
유효 base와 역할이 같고 시작 전 완료한 조상만 연결한다. 합성 병합은 부모 순서
`base, head`와 head·candidate 트리 일치를 확인하고 PR head로 조상을 찾는다.
PR을 확인할 수 없는 단독 병합 검토는 다른 run과 연결하지 않는다.

- `pending`은 진행 또는 대기, `interrupted`는 완료 전에 실행이 끝난 경우다.
  `complete`는 Synth가 pass 또는 fail로 판정한 경우다. `synth_skipped`는
  기존 생략 조건이 충족된 경우다. `unverified`와 `incomplete`를 분리한다.
  이 상태들은 검수 관측값이며 최종 승인 여부는 원래 게이트에서 확인한다.
- 현재 Git 트리와 변경 목록에서 첫 번째로 식별한 경로를 대표 위치로 잡고,
  관련 인용도 저장한다. 전체 경로, 절대 경로의 접미부, 유일한 상대 접미부나
  파일명을 구분한다. 모호한 참조, 트리 부재, 경로 누락은 원문에 추측을 덧붙이지
  않고 사유로 남긴다. 파서는 문자열 계약에 기반하므로 인용을 놓칠 수 있다.
- 중앙 스레드가 검수 전에 계획을 고정한다. 실제 시도와 [Harness](HARNESS_DATA.md)는
  상태 전이와 함께 커밋한다. 그 뒤 별도 트랜잭션으로 관측 행을 저장한다.
  이 사이에 중단되면 일부 기록이 빠질 수 있다. 관측 오류 때문에 검수를 다시 호출하지 않는다.
  `projection_failures`, `unlinked_deep_attempts`, 오래된 `pending`과 Runner 경고를 함께 본다.
  연결되지 않은 시도에는 구버전과 수집을 끈 기간도 포함된다.

## 결과 해석

`usage`는 심층 검토가 있는 실행의 모델 시도를 합산한다. `--run-id`로 한 실행을
선택할 수 있다. `by_executor`, `by_role`도 같은 기준이다. 수리, 실패, 429와
후속 요청까지 포함한다. `repeat_attempts`는 같은 실행·단계의 시도 번호가 2 이상인
건수로, 새 후보 검토도 포함할 수 있다. `attempts_without_requests`와 그 비율은 요청
메타데이터 누락을, `coverage`는 기록된 요청의 전체·부분·미보고를 보여 준다.

각 지표의 `reported`는 확인한 부분의 합이다. 모든 시도에 요청 기록이 있고 모든 요청이
`full_stream`이며 해당 값이 전부 있을 때만 `total`을 채운다. `missing_fraction`의
분모는 기록된 요청 수다. `agy`는 최상위 `usage`의 토큰을 읽고, 보고하지 않는 금액과
캐시 쓰기 토큰은 `null`로 남긴다. 중단·429 응답의 사용량도 부분 집계에 포함한다. 입력·출력,
캐시 읽기·쓰기와 추론 토큰은 실행기별 포함 관계가 달라 합치지 않는다.
`reported_cost_usd`는 CLI 보고액이다. 실제 청구액과 크레딧은 별도로 확인한다.

`plans`의 `disabled`는 미사용, `baseline`은 검증된 이전 회차가 없는 전체 검토,
`ranked`는 순위 계산 완료, `unmeasured`는 측정 불가다. `measurement_errors`에서
토큰·그래프·스냅샷 문제를 확인한다. 첫 회차에는 사전이 없어도 기준선을 남긴다.
Git 분석은 별도 프로세스에서 기본 12초, 변경 집합당 400개, 트리 10만 blob,
개별 Git 출력과 그래프용 본문 총량 각각 16 MiB로 제한한다. 더러운 작업 트리,
스냅샷 불일치, 뒤늦은 Shadow 시작, 시간 초과 시 순위를 산출하지 않는다.

`mix/ppr-cited-s-0.5@1`은 [과거 127개 전환 실험](validation/2026-12-18-finder-scope/README.md)의
규칙이다. 직전 수정과 되돌림을 항상 포함한다. 나머지 파일은 다음 점수 내림차순,
동점은 경로순으로 정렬한다.

```text
점수 = 종류 가중치 × (1 + 정규화 인용 이력 + 정규화 PPR)
       / sqrt(누적 패치 토큰 / 1000)
```

구현 1, 테스트 0.45, 나머지 0.25다. 과거 완료 Synth의 BLOCKER·SHOULD_FIX에 인용된
경로는 회차마다 한 번만 세며 직전 1에서 0.65씩 감쇠한다. static v2의 가중치 0.25
이상 간선을 쓰며 PPR은 현재 누적 목록 안에 있는 직전 수정 파일에서 균등하게 시작한다.
재시작 확률은 0.35, 고립 노드는 자기 전이, 시드가 없으면 확산 기여는 0이다.
각 신호를 잔여 파일 평균으로 나누며 평균이 0이면 해당 기여도 0이다.

`comparison`은 순위가 있고 완료된 Synth가 있는 전환만 비교한다. 표본이 없으면 `null`이다.
`manifest`는 경로 목록 순서, `history`는 종류·비용·이력 대조군(실험의 상수항 2),
`ppr`은 위 추천 규칙이다. 비용은 이름 변경을 분리한 파일별 Git 패치의 토큰 수다.
누적 패치는 문맥 3행, 직전 변경은 0행이며, 누적 목록에서 사라진 되돌림은 직전 비용을 더한다.
각 잔여 예산 25/50/75/90%에서 파일 전체가 들어갈 때만 선택하고 다음 파일을 계속 검사한다.

`anchors`는 대표 파일을 포함한 지적, `blockers`는 그중 BLOCKER, `multi`는 여러 변경
파일을 인용한 지적 중 모두 포함한 건수, `all_cited`는 단일 파일까지 포함한 전체 인용
충족 건수다. 정확히 같은 문장은 한 번만 센다. `selection_notes`에서 미해석·범위 밖
근거를 함께 확인한다. `residual_auc`는 필수 파일 밖 지적별로 잔여 비용 대비 대표 파일을
얼마나 일찍 만나는지 평균한다. 동점은 비용 구간의 중점을 쓴다. 위치 포함만으로 실제 열람,
결함 검출률, 크레딧 절감이나 검토 생략 가능성을 판단할 수 없다.

## 보존·정리·복구

DB와 `state/runs/<run_id>/logs/`는 비공개로 둔다. 새 상태 디렉터리와 파일의 권한은
각각 `0700`, `0600`을 사용한다. `code-review-diff-*.patch`와 `changed-files-*.json`은
내용 해시로 구별하고 재사용 시 바이트를 검사한다. 인라인 24 KiB, 패치 2 MiB, 미추적
파일당 64 KiB 제한과 잘림 경고를 확인한다. 원본에는 코드·경로·개인정보가 있을 수 있다.
공용 이벤트에 신규 경로·원문·세션 ID·순위를 넣지 않는다. 조회 결과의 실행 ID와 해시도
다른 자료와 연결할 수 있으므로 공개 전에 점검한다.

자동 만료는 없다. 기본 `gc-runs`는 14일 이상 지난 종료 실행의 로그와 스냅샷 등을
정리하고 `reports/`와 DB 행은 보존한다. 필요한 원본과 SQLite 백업을 먼저 보호하고,
다음 미리보기에서 삭제 대상을 확인한 뒤 정리가 승인되면 `--dry-run`을 뺀다.

```sh
runner/bin/omb-runner --state-dir runner/state gc-runs --older-than-days 14 --dry-run
```

별도 DB를 썼다면 `--db`도 지정한다. 즉시 중단은 `OMB_FINDER_SHADOW=0`,
새 관측 전체 중단은 `OMB_REVIEW_CAPTURE=0`이다. 장애 시 실행기를 멈추고 SQLite
backup API로 최신 상태를 별도 보관한다. 이전 실행기와의 호환성은 복사본에서
`PRAGMA quick_check`, `PRAGMA foreign_key_check`와 재개 가능 여부를 확인한다.
신규 이벤트와 이미 수행한 시도·게시 내역을 대조하기 전에 예전 DB를 덮어쓰지 않는다.
로그를 정리한 후에는 과거 패치의 완전한 재현이 불가능할 수 있다.
