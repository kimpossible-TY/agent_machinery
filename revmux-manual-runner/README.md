# Revmux manual runner — offline mock v1

사람이 명시적으로 실행하는 **단일 합성 요청 전용 CLI**입니다. Python 3.10 이상과
표준 라이브러리만 사용합니다. Revmux/Codex 실행, 셸 명령 실행, 네트워크, 설치,
자동 실행, daemon, 봇 설정 변경 기능은 없습니다. import나 조회도 실행을 시작하지 않습니다.

## 실행

이 폴더에서 실행합니다. `-I`는 Python의 사용자 사이트·환경 기반 import 설정을
무시하고, `-B`는 bytecode 파일 생성을 막습니다.

```sh
python3 -I -B runner.py status mock-synthetic-review-001
python3 -I -B runner.py run mock-synthetic-review-001
python3 -I -B runner.py result mock-synthetic-review-001
```

`run`은 새 작업 공간에서 한 번만 성공합니다. 이후 같은 요청은 종료 코드 3으로
거부됩니다. 재시도, reset, queue, watch, 서버, 일정 등록 명령은 제공하지 않습니다.
실패·중단 후에도 claim은 남습니다. 기본 mock은 두 finder의 보고와 취합·검증을
모의하고, 합성 산술 변경을 `confirmed`로 반환합니다. 실제 코드 검토의 증거가 아닙니다.

임의 요청 ID, 프로젝트, 파일 경로, 명령, 환경 변수, revision, 실행 모드,
시나리오, timeout을 인자로 받지 않습니다. fixture와 state의 위치는 실행기 파일의
폴더에 고정됩니다. 임의 환경 변수로 변경할 수도 없습니다. 소스와 diff는 텍스트로
해시만 계산하며 실행하거나 적용하지 않습니다.

조회 결과는 `record_state: not_started | incomplete | terminal`로 구분합니다.
`incomplete`는 claim은 있으나 검증된 최종 결과가 없다는 뜻이며, 실행 중인지
중단됐는지는 추측하지 않습니다. 손상된 결과는 출력하지 않고 오류를 반환합니다.
`state: succeeded | failed | timed_out`은 terminal 결과 안에서만 사용합니다.

| 종료 코드 | 의미 |
| --- | --- |
| 0 | run/result의 검증된 mock 성공, 또는 성공한 status 조회/help |
| 1 | mock 실패 결과 |
| 2 | 잘못된 입력, 무결성 위반, 조회/기록 오류, 결과 없음 |
| 3 | 이미 claim된 요청 |
| 4 | status의 not_started/incomplete |
| 124 | mock 시간 초과 결과 |

`status`의 코드 0은 조회 성공을 의미합니다. 리뷰 성공 여부는 반드시
`result.state`와 나머지 계약 필드를 검증해서 판단해야 합니다.

## 고정 합성 작업과 소비자 계약

| 필드 | 고정 값 |
| --- | --- |
| schema_version | 1 (정수) |
| review_id | `mock-synthetic-review-001` |
| task_id | `human-synthetic-only` |
| run_id | `mock-01` |
| execution_mode | `mock` |
| finder_expected | 2 (정수) |
| source_sha256 (claim 내부) | `24cd4bd39ffbd81cfce72aa3c5de1e1d4efd74355176c7a4603ab3a7fd387b7c` |
| revision | `b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c` |

`revision`은 이 폴더의 `fixtures/patch.diff` 바이트에 대한 **SHA-256 합성 patch
digest**입니다. Git 커밋 ID가 아닙니다. `mock-01`은 기존 독립 SSH 시험의 실행 ID와
분리한 새로운 mock 식별자입니다. 기존 합성 결과나 실행 로그는 읽거나 변경하지 않습니다.

소비자에게 전달할 파일은 `state/mock-synthetic-review-001/result.json`입니다.
[examples/succeeded.json](examples/succeeded.json)은 작은 예시이며,
[contract.schema.json](contract.schema.json)이 타입·필드·식별자·상태 불변식을 명시합니다.
예시 파일은 고정 모의 데이터이며 실행 기록이 아닙니다.

- 정확히 10개 필드만 허용합니다. 누락·추가 필드와 잘못된 타입을 거부합니다.
- 일곱 고정 필드가 위 값과 모두 일치해야 합니다. revision의 형식만 확인해서는 안 됩니다.
- `finder_reported`는 0~2의 정수입니다. bool은 정수로 인정하지 않습니다.
- `succeeded`는 보고 수가 2이고 verdict가 `confirmed` 또는 `no_findings`일 때만 허용합니다.
- `failed`/`timed_out`은 verdict가 반드시 `null`입니다.
- 실행기 내부에서는 finder ID 두 개의 고유성, 취합, 검증 완료, 검증된 finding의 일치까지
  확인합니다. 누락되거나 서로 모순되면 `failed`로 기록합니다.

같은 신뢰 경계 안의 Python 소비자는 다음처럼 조회할 수 있습니다. `inspect`가
소스/diff 해시, claim 식별자, terminal 계약을 검증한 후에만 결과를 반환합니다.

```python
from runner import REVIEW_ID, inspect

status = inspect(REVIEW_ID)  # 읽기 전용; 실행/claim 없음
if status["record_state"] == "terminal":
    result = status["result"]
    # 표시할 때 execution_mode=mock을 함께 표시한다.
else:
    result = None  # 미완료를 성공/no_findings로 대체하지 않는다.
```

별도 MCP 구현은 이 예시를 그대로 실행하지 말고 자기 쪽 허용 경계에서 같은 고정 값과
스키마를 검증해야 합니다. 첫 구현은 MCP와 연결하지 않았으며, 상대 작업 폴더도 수정하지 않았습니다.

## claim, 기록과 신뢰 경계

1. 입력 ID와 fixture의 두 해시를 확인합니다. 실패하면 claim도 만들지 않습니다.
2. 고정 경로의 디렉터리를 `mkdir`로 원자적으로 claim합니다. 경쟁자는 모두 거부합니다.
3. claim 메타데이터를 기록하고 유한한 결정적 mock을 실행합니다.
4. 완성한 JSON을 같은 디렉터리의 임시 파일에 쓰고 flush/fsync한 뒤, hard link를
   이용해 최종 이름을 **원자적으로 최초 생성**합니다. 기존 결과는 덮어쓰지 않습니다.
   임시 이름 제거와 디렉터리 fsync 후, 파일을 다시 읽어 검증한 결과만 출력합니다.

작성자는 결과 파일을 연결하기 전에 claim 안에 빈 디렉터리 `.result-pending`을
만들어 동기화합니다. 결과 이름을 동기화한 뒤에만 이 표시를 지우고, 삭제를
동기화할 때까지 파일 잠금을 유지합니다. CLI와 개발용 MCP는 잠금이 걸렸거나
표시가 남아 있으면 `incomplete`를 반환합니다. 동기화 도중 작성자가 종료돼
잠금이 풀린 뒤에도 마찬가지입니다. 임시 링크가 남은 파일은 기존 다중 링크 검사에서
거부합니다. 최종 동기화가 실패하면 작성자는 자신이 만든 결과와 파일 식별자가
같은 경우에만 결과 이름을 회수합니다. 기존 claim과 독립적으로 교체된 파일은
지우지 않습니다. 이 절차에는 POSIX `flock`을 지원하는 로컬 파일시스템이 필요합니다.

프로세스 중단/기록 오류 시 claim을 지우거나 자동 복구하지 않습니다. 최종 파일이 없거나
손상됐다면 성공으로 표시하지 않습니다. 최종 파일 연결 직후 중단되어 임시 hard link가
남은 경우도 다중 링크 검사로 거부합니다. 복구/claim 제거에는 별도 설계와 승인이 필요합니다.

신뢰하는 대상은 로컬 Python 실행 환경, 이 실행기 코드·상수, 작업 폴더와 상위 경로,
그 폴더를 제어하는 같은 macOS 사용자입니다. 다른 사용자와의 공유 저장소나 악의적인
동일 UID 프로세스에 대한 격리 장치가 아닙니다. 같은 사용자가 코드와 결과를 함께
위조하면 이 계약만으로 진위를 증명할 수 없습니다. 서명·외부 인증 기능은 없습니다.

고정 하위 디렉터리는 file descriptor 기준으로 열며 symlink를 따라가지 않습니다.
읽는 파일은 소유자·일반 파일·단일 hard link·쓰기 권한·크기를 검사합니다. root와
하위 디렉터리의 group/world 쓰기도 거부합니다. 로컬 macOS 파일 시스템을 전제로 하며
NFS/공유 드라이브의 원자성·전원 장애 내구성까지 검증하지 않았습니다.

## 반복 가능한 오프라인 시험

```sh
python3 -I -B tests/test_runner.py
```

시험은 이 폴더 안의 `.test-work/`에만 임시 복사본을 만들고 정리합니다. 실제 CLI의
`state/`는 소비하지 않으므로 반복 실행할 수 있습니다. subprocess 시험은 복사한
mock CLI만 실행하며 외부 프로그램·Revmux·Codex를 호출하지 않습니다.

35개 시험은 정상/무발견/실패/시간 초과, finder·취합·검증 누락, 8개 프로세스의
동시 claim, 중복 요청, 중단된 claim, 결과 기록 실패, 원자적 공개·덮어쓰기 거부,
필드·타입·해시·JSON 검증, 경로/옵션 제한, 환경 설정 무시, symlink/hard link/
FIFO/크기/쓰기 권한 검사를 포함합니다. [TEST_RESULTS.md](TEST_RESULTS.md)에 결과를 기록했습니다.

시간 초과 시험은 실제 대기나 프로세스 종료 대신 **고정 논리 tick deadline**을 사용합니다.
실제 외부 프로세스의 벽시계 timeout·취소·종료는 구현하거나 검증하지 않았습니다.
실패/시간 초과 등의 주입은 Python 시험 내부에서만 이루어지며 CLI 옵션은 없습니다.

## 사용 범위와 다음 승인 단계

현재 사용 범위는 위 한 건의 로컬 수동 mock 실행, 조회, 반복 가능한 오프라인 시험입니다.
설치/배포나 `~/Developer`로의 배치는 하지 않았습니다.

다음에는 MCP 쪽과 위 고정 식별자·digest를 대조하고, 별도 허용된 경로에서 mock 결과를
읽는 연동 시험을 승인·수행해야 합니다. 실제 Revmux/Codex의 합성 한 건 실행은 명시적
별도 승인 후 고정 실행 프로필과 출력 검증·실시간 timeout을 추가하는 다음 단계입니다.
독립 SSH 시험의 성공과 OpenMausBot 중첩 실행 EPERM 미해결 상태는 이번 mock으로 바뀌지 않습니다.
