# Revmux results MCP

합성 리뷰 결과를 읽는 로컬 stdio MCP 시제품입니다. 기본 모드는 고정 snapshot만 읽고, 명시적인 개발용 플래그로 실행하면 인접 mock runner가 새로 생성한 결과도 읽습니다. Python 표준 라이브러리만 사용합니다. 서버가 리뷰를 실행하거나 요청을 접수하지 않습니다.

## 승인된 단일 결과 모드

해시 고정된 `human-synthetic-only / 01`만 노출하려면 다음과 같이 시작합니다.

```sh
python3 -B "$AGENT_MACHINERY_ROOT/revmux-results-mcp/server.py" --approved-snapshot-only
```

실행 파일 뒤의 서버 인수는 정확히 `--approved-snapshot-only` 하나입니다. 이 모드는 `get_review_status`, `get_review_result` 두 도구만 목록에 표시하고 호출도 허용합니다. 둘 다 `task_id: human-synthetic-only`, `run_id: "01"`만 받으며 같은 승인된 fixture의 SHA-256을 확인합니다. `get_mock_review_result`와 `get_generated_mock_result`는 이름을 알고 직접 호출해도 `-32602 Unknown tool`로 거부합니다. `_meta`나 요청 인자로 모드를 바꿀 수 없습니다. 허용되지 않은 ID·추가 경로/명령 인자는 파일을 열기 전에 거부합니다.

| 실행 플래그 | 목록과 호출에서 허용하는 도구 |
| --- | --- |
| `--approved-snapshot-only` | 승인된 `01`의 상태/결과 2개 |
| 없음 (기존 호환 모드) | 승인된 `01`의 상태/결과와 동결 `mock-01` 결과, 3개 |
| `--offline-generated-mock` | 기존 3개와 개발용 생성 mock 결과, 4개 |
| `--staged-test TEST_ROOT` | 전용 임시 root의 `get_staged_review_result`만, 1개 |

플래그를 함께 쓰거나 중복하면 시작하지 않고 종료 코드 2를 반환합니다. 임의 경로나 다른 실행 옵션은 없습니다. 기존 무인수 실행 동작은 유지했습니다. 이번 변경에서는 앱 등록이나 봇 호출을 수행하지 않았습니다.

검증: `python3 -B -m unittest discover -s tests -v`에서 **80개 시험 통과**(기존 72개 + `tests/test_approved.py`의 8개). 실제 stdio의 목록·승인 결과·숨겨진 mock 도구 직접 호출·메타데이터 우회·다른 ID·임의 경로·쓰기/실행 도구 거부를 검사했습니다. 승인 fixture가 바뀌거나 없으면 모의 결과로 대체하지 않고 거부합니다. 데이터 fixture 및 provenance는 변경하지 않았습니다.

## Staged adapter의 새 결과 조회

`--staged-test`는 기존 legacy root 외에 staged harness의 `.staged-test-work/session-*` root도 읽습니다. 실제 adapter가 원자적으로 공개한 `results/mock-synthetic-review-001/envelope.json`을 먼저 기동한 같은 stdio 프로세스에서 읽는 결합 시험을 통과했습니다. 7필드 봉투 자체를 반환하고 구분 정보는 MCP `_meta`에 둡니다. 고정 ID/hash·입력 8개 pin·marker/claim·스키마·정확한 실행 인수·실모델과의 남은 경계는 [STAGED_CONTRACT.md](STAGED_CONTRACT.md)에 있습니다.

이 기능은 명시적 test 모드에서만 노출됩니다. `--approved-snapshot-only` 응답은 수정 전후 실제 stdio 바이트 비교와 독립 시험 프로세스의 파일 교체 실험에서 동일했습니다. 기존 실제 결과/모의 fixture 및 provenance 해시는 유지했습니다. 등록된 앱이나 프로세스에 연결하거나 재시작하지 않았습니다.

## 기존 staged/test 형식과 독립 검증

새 `--staged-test TEST_ROOT` 모드는 기존 세 모드와 서로 배타적입니다. `--approved-snapshot-only`의 도구 목록/호출 허용 범위는 그대로이며 앱 설정을 수정하거나 staged 모드를 등록하지 않았습니다. 이 절의 legacy reader는 시험 코드가 만든 `.staged-test-` 접두사의 전용 임시 디렉터리를 받습니다. 새 adapter 형식은 위 링크의 별도 root 계약을 따릅니다. **TEST_ROOT는 신뢰된 시험 컨트롤러가 프로세스 시작 인수로 전달**하고, MCP 도구 호출자는 경로·환경 변수·명령을 전달할 수 없습니다. 실제 절대 경로여야 하며 경로 구성요소에 symlink가 있으면 시작을 거부합니다.

통합용 실행 인수는 다음과 같습니다. `<TEST_ROOT>`는 이미 준비된 임시 root의 실제 절대 경로로 치환합니다.

```text
python3 -B "$AGENT_MACHINERY_ROOT/revmux-results-mcp/server.py" --staged-test <TEST_ROOT>
```

Python argv 배열은 `[python_executable, "-B", server_path, "--staged-test", str(test_root)]`입니다. root를 만드는 시험 코드는 [tests/test_staged.py](tests/test_staged.py)의 `setUp`에 있습니다. 단독 재검증 명령은 다음과 같습니다.

```sh
python3 -B -m unittest discover -s tests -p test_staged.py -v
```

서버 시작 **전에** `request.json`과 `fixtures/source.txt`, `fixtures/patch.diff`를 준비합니다. `request.json`은 기존 실행기의 claim과 같은 정확한 8개 필드입니다. 결과에서 기대값을 역으로 만들지 않으며 아래 값이 코드의 고정값과 모두 같아야 시작할 수 있습니다.

```json
{
  "schema_version": 1,
  "review_id": "mock-synthetic-review-001",
  "task_id": "human-synthetic-only",
  "run_id": "mock-01",
  "revision": "b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c",
  "execution_mode": "mock",
  "finder_expected": 2,
  "source_sha256": "24cd4bd39ffbd81cfce72aa3c5de1e1d4efd74355176c7a4603ab3a7fd387b7c"
}
```

실행기는 이 root 안의 `state/mock-synthetic-review-001/claim.json`과 `result.json`을 기존 규약대로 원자적으로 공개합니다. MCP는 그 고정 경로만 다시 읽습니다. 시험은 기존 mock CLI의 코드·입력 해시를 검증한 사본을 root에서 실행했습니다. 서버는 실행기 코드를 import하거나 실행하지 않습니다. 초기에는 `state/`가 없어도 됩니다.

초기화 후 도구 호출에는 아래 네 고정값만 허용됩니다. 하나라도 다르거나 필드가 추가되면 파일을 읽기 전에 거부합니다.

```json
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_staged_review_result","arguments":{"request_id":"mock-synthetic-review-001","task_id":"human-synthetic-only","run_id":"mock-01","patch_sha256":"b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c"}}}
```

현재 **디스크의 result는 기존 실행기의 평평한 10개 필드 v1 형식**입니다. `schemaVersion` 봉투가 디스크에 이미 존재한다고 가정하지 않습니다. 소비자가 검증한 뒤 MCP `structuredContent`에서 다음 의미로 매핑합니다.

| 공통 봉투 필드 | 현재 디스크 형식/매핑 |
| --- | --- |
| `schemaVersion: 1` | result의 `schema_version: 1` 검사 후 정수 1 |
| `request_id` | 고정 `review_id`; request/claim/result와 일치 |
| `task_id`, `run_id` | 같은 이름의 고정 필드; request/claim/result와 일치 |
| `patch_sha256` | `revision`; 실제 patch 바이트 SHA-256과 일치 |
| `status` | 미생성 `not_started`, claim/result 미완료 `incomplete`, 또는 검증된 result의 `state` (`succeeded`, `failed`, `timed_out`) |
| `result` | 검증된 기존 10개 필드 객체 그대로; 없음/미완료는 `null` |
| 구분/판정 보조 필드 | `record_kind: staged_test`, `execution_mode: mock`, `review_succeeded` |

`isError: false`는 관찰 성공입니다. `review_succeeded: true`는 오직 `status: succeeded`, finder 2/2, verdict `confirmed` 또는 `no_findings`를 모두 만족할 때 나옵니다. producer가 선언한 모의 판정이며 실제 Revmux/모델 검증 증거가 아닙니다. 미생성·미완료·실패·시간 초과는 false이고, 타입/상태 모순·검증 판정 누락·다른 작업·추가 logs/source/path/body 필드는 오류로 거부합니다. 실제 raw 로그나 소스 내용을 응답하지 않습니다.

기존 파일 검사(UID, group/world 쓰기 금지, 일반 파일, 단일 hard link, 16 KiB 제한과 result의 4 KiB 제한, no-follow, 읽기 전후 inode/metadata)를 재사용합니다. request 바이트와 root/fixtures 및 관찰한 state/claim 디렉터리를 세션에 고정합니다. 디렉터리 이동·교체, 최초 terminal 이후 결과 변경·소실을 거부합니다. 원자적 공개 중 pending alias로 hard link가 2개인 시점에도 성공을 반환하지 않습니다. Prefix나 같은 UID 검사는 서명/인증이 아니며, 최초 읽기 전에 소유자가 일관되게 위조하는 경우까지 증명하지는 못합니다.

독립 검사 결과: staged **12개**, 기존 회귀 포함 **92개 통과**. 같은 PID·stdio에서 `not_started → mock CLI 원자적 공개 → succeeded`를 확인했습니다. `incomplete`, `failed`, `timed_out`, `no_findings` 및 각 거부 조건도 시험했습니다. 이는 기존 legacy 형식을 검증한 당시의 기록입니다. 이후 staged adapter와의 오프라인 결합 시험 20개도 통과했으며 그 실제 형식과 검증 범위는 [STAGED_CONTRACT.md](STAGED_CONTRACT.md)에 기록했습니다. 두 형식 모두 `execution_mode: mock`만 수용하며 실모델 실행은 검증하지 않았습니다.

## 결과 채널

| 도구 | 허용 `task_id` / `run_id` | 반환 자료 |
| --- | --- | --- |
| `get_review_status` | `human-synthetic-only` / `01` | 실제 독립 SSH 실행의 저장된 상태 요약 |
| `get_review_result` | `human-synthetic-only` / `01` | 같은 실행의 정제된 전체 fixture |
| `get_mock_review_result` | `human-synthetic-only` / `mock-01` | 실행기의 임시 사본에서 생성해 고정한 모의 결과 |
| `get_generated_mock_result` (개발 모드에서만 노출) | `human-synthetic-only` / `mock-01` | 인접 실행기의 고정 claim/result 경로를 호출마다 다시 검사한 `generated_mock` |

실제 결과는 `fixtures/approved-result.json`입니다. 인계받은 바이트와 `PROVENANCE.json`을 보존했습니다. 반환되는 `record_kind`는 `sanitized_completed_synthetic_run`이고, `status: completed`, finder 2/2, 확인된 합성 finding 1건을 담고 있습니다. 실시간 상태나 운영 코드 검토 결과가 아닙니다. 원래 report/manifest를 다시 열거나 이번 세션에서 SSH·실모델 실행을 재검증하지 않았습니다.

모의 도구는 다음처럼 별도 타입으로 반환합니다. 내부 `result`만 수동 실행기와 공유할 v1 계약입니다.

```json
{
  "record_kind": "manual_runner_mock_fixture",
  "result": {
    "schema_version": 1,
    "review_id": "mock-synthetic-review-001",
    "task_id": "human-synthetic-only",
    "run_id": "mock-01",
    "revision": "b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c",
    "state": "succeeded",
    "execution_mode": "mock",
    "verification_verdict": "confirmed",
    "finder_expected": 2,
    "finder_reported": 2
  }
}
```

이 결과는 고정 입력을 검증한 수동 실행기의 **임시 사본**에서 `python3 -I -B runner.py run mock-synthetic-review-001`을 실행해 얻은 결정적 모의 출력입니다. 실제 모델이 finding을 확인했다는 증거는 아닙니다. 생성된 `result.json`의 310바이트를 재포맷 없이 `fixtures/mock-result.json`으로 보존했습니다. `revision`은 실행기의 `fixtures/patch.diff`와 바이트가 같은 로컬 `fixtures/mock-synthetic.patch`의 SHA-256이며 Git 커밋이 아닙니다. 패치는 적용하거나 실행하지 않습니다. 실제 SSH 사본을 모의 v1 계약으로 변환하지 않으며, 없는 `review_id`나 `revision`을 만들어 붙이지 않습니다. 같은 `task_id`를 쓰므로 `run_id`까지 포함한 쌍으로 채널을 구별하고, 상대 채널의 쌍은 거부합니다.

위 `get_mock_review_result` 연결은 **오프라인 snapshot handoff**입니다. 실행 후 승인된 고정 사본을 조회합니다. 이 동결 사본의 과거 출처 기록은 [MOCK_PROVENANCE.json](MOCK_PROVENANCE.json), 시험 근거는 [INTEGRATION_RESULTS.md](INTEGRATION_RESULTS.md)에 보존했습니다. 새 `get_generated_mock_result`는 별도 채널이며 [생성 결과 조회 검증](GENERATED_MOCK_RESULTS.md)에 설명합니다. 같은 mock 작업 ID를 공유해도 도구 이름과 반환 `record_kind`로 동결 사본/생성 결과를 구분해야 합니다.

## 실행과 오프라인 확인

```sh
cd "$AGENT_MACHINERY_ROOT/revmux-results-mcp"
python3 -B -m unittest discover -s tests -v
python3 -B server.py
```

마지막 명령은 stdin의 메시지를 기다립니다. MCP 클라이언트는 이 프로세스를 자식 프로세스로 시작하고 파이프로 연결합니다. 수동으로 확인할 때도 다음 요청을 **한 줄씩** 보냅니다. `initialize` 응답의 버전을 확인한 다음 `notifications/initialized`를 보냅니다.

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"offline-client","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_review_result","arguments":{"task_id":"human-synthetic-only","run_id":"01"}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"get_mock_review_result","arguments":{"task_id":"human-synthetic-only","run_id":"mock-01"}}}
```

알림에는 응답하지 않습니다. 나머지 요청에는 같은 ID로 한 응답을 보냅니다. 반환값은 `result.structuredContent`와 그 JSON을 직렬화한 `result.content[0].text`에 함께 들어갑니다. stdin을 닫으면 종료합니다. 허용된 CLI 선택은 무인수, `--approved-snapshot-only`, `--offline-generated-mock`, `--staged-test TEST_ROOT` 중 하나입니다. 마지막 모드의 root만 시험 컨트롤러가 시작 시 지정하며 MCP 호출자는 어떤 모드에서도 경로·프로젝트·명령·환경 변수 입력을 전달할 수 없습니다. 이 문서는 앱 또는 MCP 등록 절차가 아닙니다.

개발용 생성 결과 채널만 재검증하려면 다음 명령을 사용합니다. 시험이 인접한 두 프로젝트의 임시 사본을 이 MCP 폴더 안에 만들고, 원본 실행기의 one-shot state를 소비하지 않은 채 모두 정리합니다.

```sh
python3 -B -m unittest discover -s tests -p test_generated.py -v
```

개발 모드의 시작 명령은 `python3 -B server.py --offline-generated-mock`입니다. 활성화해도 서버는 읽기만 수행합니다. 고정 경로는 `server.py`의 실제 위치에서 인접한 `../revmux-manual-runner/state/mock-synthetic-review-001/{claim,result}.json`입니다. 매 조회마다 입력 해시와 파일을 검사하므로 서버 시작 후 생성된 결과를 재시작 없이 읽습니다. 경로 override와 자동 실행·polling·알림은 없습니다.

```json
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"get_generated_mock_result","arguments":{"task_id":"human-synthetic-only","run_id":"mock-01"}}}
```

이 도구는 `record_kind: generated_mock`, `record_state: not_started|incomplete|terminal`, `review_succeeded`와 `result`를 반환합니다. 없음/미완료에는 `result: null`, `review_succeeded: false`이며 실패/시간 초과 terminal에도 `review_succeeded: false`입니다. `isError: false`는 관찰 성공만 뜻합니다. 변조·불일치·위험한 파일은 `isError: true`로 거부하고 결과를 반환하지 않습니다. 기존 3개 snapshot 도구의 동작은 두 모드에서 같습니다.

## 모의 공통 계약

`validate_mock_result(value, expected=...)`는 파싱된 객체를, `decode_mock_result(raw_bytes, expected=...)`는 최대 4,096바이트 JSON을 검사하는 순수 함수입니다. 파일 접근·상태 저장·실행을 하지 않습니다. 모든 필드는 필수이고 추가 필드는 거부합니다.

| 필드 | v1 검사 |
| --- | --- |
| `schema_version` | 정수 `1`; bool·실수·문자열 거부 |
| `review_id`, `task_id`, `run_id` | 1–128자 ASCII, 첫 문자는 영숫자, 이후 영숫자·`-_.`, `..` 금지 |
| `revision` | 소문자 16진수 64자 SHA-256 |
| `execution_mode` | 정확히 `mock` |
| `state` | `succeeded`, `failed`, `timed_out` |
| `verification_verdict` | 성공 시 `confirmed` 또는 `no_findings`; 실패·시간 초과 시 `null` |
| `finder_expected` | 실행기의 고정 계약과 같은 정수 `2`; bool 거부 |
| `finder_reported` | 0 이상이며 expected 이하의 정수; 성공 시 expected와 같아야 함 |

`succeeded`인데 finder가 누락되거나 판정이 없으면 거부합니다. `failed`·`timed_out`은 유효한 종결 상태로 읽을 수 있지만 성공 판정을 가질 수 없습니다. MCP의 `isError: false`는 **조회 성공**을 뜻하므로 리뷰 성공 여부는 내부 `state`와 판정으로 판단해야 합니다. 현재 공개된 모의 fixture는 성공 예제 하나이며 다른 종결 상태는 오프라인 계약 시험에서 검사합니다.

형식 검증만으로 출처나 특정 요청에 대한 결과임을 증명하지는 못합니다. 통합 확인 때는 별도로 승인된 요청에서 얻은 `review_id`, `task_id`, `run_id`, `revision` 네 필드를 `expected`로 모두 넘겨 일치시켜야 합니다. 반환값 자체에서 expected를 만들면 이 검사가 의미 없어집니다. fixture 확인은 다음과 같습니다.

```sh
python3 -B - <<'PY'
from pathlib import Path
import server

raw = Path("fixtures/mock-result.json").read_bytes()
record = server.decode_mock_result(raw, expected=server.MOCK_IDENTITY)
print(record["execution_mode"], record["state"], record["verification_verdict"])
PY
```

예상 출력은 `mock succeeded confirmed`입니다. 실행기가 생성한 모의 출력과 이 함수의 계약 대조 및 실제 stdio 조회를 완료했습니다. MCP에는 임의 경로나 JSON 업로드 기능이 없습니다. 기본 모드는 실행기 디렉터리를 읽지 않고, 개발 모드의 새 도구만 고정된 인접 실행기를 읽습니다. 다른 결과로 동결 사본을 바꾸려면 출처·계약·허용 ID·파일 해시를 별도로 검토해야 합니다.

통합 시험만 다시 실행하려면 다음 명령을 사용합니다.

```sh
python3 -B -m unittest discover -s tests -p test_integration.py -v
```

동결 사본 통합 시험은 인접한 `$AGENT_MACHINERY_ROOT/revmux-manual-runner`에서 고정 입력 4개를 읽고 해시를 검증합니다. 이 원본이 없거나 바뀌면 명시적으로 실패합니다. 기대 식별자는 반환 결과에서 가져오지 않고 고정된 코드 상수·계약 스키마·패치 바이트에서 도출합니다. 실행할 때만 이 MCP 폴더 아래에 임시 사본을 만들고 종료 후 정리하며, 원본 실행기의 one-shot claim/state는 소비하지 않습니다. 원본 파일 트리의 내용 불변도 검사합니다. MCP 서버 자체는 통합 시험 코드를 import하거나 실행하지 않습니다.

동결 사본의 원본 해시는 `MOCK_PROVENANCE.json`에 보존합니다. 개발용 조회가 읽는
현재 실행기는 결과 공개 도중에 파일을 잠그므로 별도의 해시로 대조합니다.
실행기가 디렉터리 동기화를 완료할 때까지 결과 읽기는 POSIX `flock`의
비차단 공유 잠금을 사용합니다. 잠금이 걸렸거나 claim에 `.result-pending`이
남아 있으면 `incomplete`로 표시합니다. 작성자가 동기화 도중 종료되어
잠금이 풀려도 미완료 결과가 성공으로 공개되지 않습니다.
모의 입력, 식별자, 스키마 및 성공 출력 바이트는 동결 사본과 동일해야 합니다.

## 프로토콜과 거부 동작

구현 대상은 MCP `2025-11-25`의 stdio 부분입니다. 다른 버전으로 초기화하면 지원 버전을 반환하므로 클라이언트가 수용 여부를 판단해야 합니다. `tools`만 capability로 광고하고 `listChanged: false`, `taskSupport: forbidden`을 명시합니다. 입력/출력은 UTF-8 줄 단위 JSON이며 stdout에는 프로토콜 메시지만 기록합니다. JSON Schema 2020-12의 고정 입력 스키마를 게시하고 코드로 이 스키마의 필드·타입·허용 값을 검사합니다. 일반 JSON Schema 엔진은 제공하지 않습니다.

공식 근거: [stdio 전송](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports), [초기화와 종료](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle), [도구 결과와 오류](https://modelcontextprotocol.io/specification/2025-11-25/server/tools), [메시지 스키마](https://modelcontextprotocol.io/specification/2025-11-25/schema).

| 상황 | 동작 |
| --- | --- |
| 초기화 또는 initialized 알림 전 조회 | JSON-RPC `-32000` |
| 잘못된 JSON, 중복 키, 비유한 숫자, 잘못된 UTF-8·surrogate, EOF 전 미완성 줄 | `-32700` |
| 잘못된 RPC 형태·배열 batch·잘못된 ID 타입·과대 메시지 | `-32600` |
| 미지원 메서드 | `-32601` |
| 알 수 없는 도구·잘못된 호출 envelope·비객체 arguments·task 실행 옵션 | `-32602` |
| 누락/추가 조회 인자·임의 경로·허용되지 않은 작업/실행 ID | 도구 결과 `isError: true` |
| 바뀐/오염된/불완전한 fixture·누락 파일·symlink·비정규 파일 | `isError: true`, `structuredContent` 없음 |

알 수 없는 오류 ID는 이 MCP 버전의 오류 스키마에 맞춰 생략하며 `null`을 쓰지 않습니다. 정상 `_meta` 객체는 받아서 무시하고 출력하거나 실행 옵션으로 사용하지 않습니다. 오류에는 입력 내용, 경로, exception 문자열을 노출하지 않습니다. 프로토콜상 정상 요청 ID는 응답에 그대로 돌아갑니다. `tools/list`는 단일 페이지이며 cursor는 거부합니다.

각 입력 줄은 구분자 포함 최대 16,384바이트입니다. 초과 줄을 버린 후 다음 줄에서 회복합니다. 결과 파일은 4,096바이트 이하의 고정 일반 파일만 읽고, 예상 SHA-256이 다르면 공백 변경도 거부합니다. 이 해시는 함께 설치된 코드와 파일이 신뢰된다는 전제의 변경 감지이며 서명 검증은 아닙니다. 클라이언트가 줄을 끝내지 않으면 서버가 기다리므로 클라이언트 측 timeout과 종료 처리가 필요합니다.

## 환경과 검증 범위

2026-11-15, 로컬 macOS의 Python 3.15.2에서 표준 라이브러리 시험 **115개**(기존 92개, 실제 staged adapter 결합 20개, 승인 모드 분리/호환 3개)를 통과했습니다. `tests/test_stdio.py`는 별도 Python 프로세스와 실제 파이프로 초기화 응답을 기다린 뒤 순차 조회하며, EOF 종료·오류 후 회복·서버 실행 전후 파일 내용 불변도 확인합니다. `tests/test_integration.py`의 동결 snapshot 시험도 유지합니다. `tests/test_generated.py`는 같은 서버 PID에서 결과 없음→CLI 원자적 생성→조회, 미완료/실패/시간 초과, 변조·symlink·파일 교체·소유권/쓰기권한 검사, snapshot과 다른 no_findings 반환을 검증합니다. 소유권/쓰기권한의 부정 시험은 가상 stat 값으로 검사하며 chmod/chown을 하지 않습니다. 손상 파일과 실행기 상태는 전용 임시 사본에서만 만들고 종료 후 지웁니다. 새 결합 시험은 고정 개발 사본의 harness 아래 임시 root를 사용하며 시험 의존 경로는 STAGED_CONTRACT.md에 명시했습니다. 영구 런타임 디렉터리·큐·로그·캐시를 만들지 않습니다.

POSIX `O_DIRECTORY`, `O_NOFOLLOW`, `dir_fd`가 필요합니다. Windows 및 다른 Python 버전은 시험하지 않았습니다. 외부 MCP SDK나 Inspector를 설치하거나 앱에 연결하지 않았으므로 해당 클라이언트들과의 상호운용성 인증은 아닙니다. 새 결과를 같은 서버에서 읽는 동작은 오프라인 mock에 한해 검증했습니다. 실 Revmux 실행 어댑터, 실제 프로세스 timeout, 실모델 실행은 검증하지 않았습니다. 같은 UID가 코드·claim·결과를 일관되게 위조하는 것을 인증하는 장치는 아니며, 최초 최종 결과의 변조 감지 기록은 프로세스 메모리에만 있습니다.

현재 MCP의 실제 변경 위치는 `$AGENT_MACHINERY_ROOT/revmux-results-mcp`입니다. `~/Developer/revmux-results-mcp` 호환 symlink를 보존했고, entrypoint의 실제 위치를 기준으로 인접 실행기를 찾도록 시험했습니다. 원본 실행기와 기존 호환 symlink는 수정하지 않았습니다.

이번 범위에서는 Code Reviewer 프로필·MCP 등록·네트워크 리스너·작업 접수/실행 도구·운영 데이터·권한·앱 재시작·실모델 호출·기존 EPERM 우회를 다루지 않습니다. 수동 실행기 폴더와 이전 결과/실행 스크립트를 수정하지 않았고 새 의존성도 설치하지 않았습니다.

보존 확인값:

```text
fixtures/approved-result.json
feddbee8a9285b6b8458d8386e96c26e35a89818c7f94b9d973025671b14b80d
PROVENANCE.json
1331273db0c11e1e1e9db2b699e34318210ed4857cccba3c3d76ab9326c5ca1d
```
