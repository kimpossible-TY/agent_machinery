# Offline snapshot handoff verification

이 문서는 동결 snapshot 단계의 기존 56개 시험 기록입니다. 이후 추가한 개발용 생성 결과 조회와 현재 72개 시험의 근거는 [GENERATED_MOCK_RESULTS.md](GENERATED_MOCK_RESULTS.md)에 있습니다. 아래의 runtime 설명은 당시 기본 snapshot 채널에 해당합니다.

2026-11-15, macOS arm64, Python 3.15.2. 전체 명령:

```sh
python3 -B -m unittest discover -s tests -v
```

결과: **56 tests, OK**. 이 중 `tests/test_integration.py`의 통합 시험 5개도 모두 통과했습니다.

## 고정 입력과 정렬

원본 producer는 `/Users/taeyoung/Documents/Codex/2026-11-15/task/revmux-manual-runner`입니다. `runner.py`, `contract.schema.json`, `fixtures/source.txt`, `fixtures/patch.diff`를 읽고 [MOCK_PROVENANCE.json](MOCK_PROVENANCE.json)의 SHA-256과 대조했습니다. 기대값은 producer의 코드 상수와 스키마에서 도출하고 패치·소스의 바이트 해시로 검증했으며, 반환 결과로부터 생성하지 않았습니다.

| 항목 | 값 |
| --- | --- |
| review_id | `mock-synthetic-review-001` |
| task_id / run_id | `human-synthetic-only` / `mock-01` |
| execution_mode | `mock` |
| finder_expected | 정수 `2` |
| revision | `b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c` |

fixture를 바꾸기 **전에** 기존 MCP 예제를 producer 기대값으로 검사해 `Mock request identity mismatch`를 확인했습니다. 임시 사본의 CLI가 생성한 결과도 기존 MCP 기대값으로 검사해 거부했습니다. 예전 식별자는 `mock-review-01`, `mock-synthetic-only/mock-01`, patch digest `6ebc754e…021011`이었습니다. 이 양방향 불일치는 회귀 시험으로도 남겼습니다.

그 뒤에만 MCP의 모의 allowlist·패치 사본·결과 fixture를 producer에 맞췄습니다. `finder_expected`도 producer의 정수 `2`로 고정했습니다. 실제 SSH 채널 `human-synthetic-only/01`과 `PROVENANCE.json`은 수정하지 않았습니다.

## 생성 및 실제 stdio 확인

복사 대상은 위의 고정 입력 4개뿐입니다. 원본을 실행하지 않고 MCP 작업 폴더 아래 임시 사본에서 다음 명령을 실행했습니다.

```sh
python3 -I -B runner.py run mock-synthetic-review-001
```

서로 다른 임시 사본 두 개에서 실행한 출력, 각각의 `state/mock-synthetic-review-001/result.json`, CLI `result` 출력이 모두 동일했습니다. 그 **310바이트**를 재포맷 없이 `fixtures/mock-result.json`으로 고정했습니다.

```text
result SHA-256:
16cac39867858f54e3d0f54987675dc7a51dff1e985b3d6501c4782112067e00
```

실제 서버 subprocess와 파이프로 초기화 응답을 기다리고 `get_mock_review_result`를 호출했습니다. `structuredContent.result`의 모든 값과 Python/JSON 타입이 producer 출력과 같았고, 직렬화된 내부 JSON도 producer의 원본 JSON 바이트와 일치했습니다. `content[0].text`에도 같은 내부 JSON이 포함됩니다. MCP envelope는 전송을 위해 추가됩니다. 반환 타입은 `manual_runner_mock_fixture`, 내부 `execution_mode`는 `mock`입니다.

## 거부 및 불완전성 확인

| 시험 | 관찰 결과 |
| --- | --- |
| 정렬 전 fixture/producer 기대값 불일치 | 양방향 거부 |
| 임시 사본에서 같은 CLI 요청 재실행 | 종료 코드 3, `duplicate_request` |
| 실제 도구로 mock-01 조회 / 모의 도구로 01 조회 | `isError: true` |
| 예전 mock-synthetic-only 식별자로 조회 | `isError: true` |
| producer failure 시나리오 | `failed`, verdict `null`, reported 정수 1, result 종료 코드 1 |
| producer timeout 시나리오 | `timed_out`, verdict `null`, reported 정수 1, result 종료 코드 124 |
| producer finder 누락 시나리오 | `failed`, verdict `null`, reported 정수 1, result 종료 코드 1 |
| 위 record를 succeeded/confirmed로 위조 | MCP 계약 검증 거부 |
| 실행 도중 중단된 임시 claim | status `incomplete`/코드 4, result 출력 없음/코드 2 |
| 불완전 status, 빈 출력, verdict 필드 누락 | MCP 계약 검증 거부 |
| 위 비승인/실패/불완전 bytes를 별도 MCP 시험 사본에 배치 | 실제 stdio에서 `isError: true`, `structuredContent` 없음 |

실패·시간 초과·누락·중단은 producer 내부의 기존 Python 시험 지점으로만 주입했습니다. 새로운 CLI 옵션이나 MCP 실행 도구는 만들지 않았습니다. 유효한 실패 terminal record는 계약상 실패로 인식하며, 현재 승인된 성공 fixture와 해시가 다른 출력은 stdio가 반환하지 않습니다. 시간 초과는 모의 논리 tick 검사입니다.

## 보존 및 범위

원본 producer 전체 파일 트리는 시험 전후 동일했습니다. 원본 `state/`는 시험 전에도 없었고 이후에도 없습니다. 모든 임시 사본·claim은 정리됐습니다. 실제 SSH fixture SHA-256은 `feddbee8a9285b6b8458d8386e96c26e35a89818c7f94b9d973025671b14b80d`, 기존 provenance SHA-256은 `1331273db0c11e1e1e9db2b699e34318210ed4857cccba3c3d76ab9326c5ca1d`로 유지됩니다.

완료한 것은 **오프라인 snapshot handoff**입니다. MCP는 자체 고정 fixture만 읽으며 producer의 상태 디렉터리를 읽거나 가져오거나 갱신하지 않습니다. 임의 경로, 작업 접수, 실행 도구, 실시간 결과 폴더, 등록, SSH, 실제 Revmux/모델 호출, 앱 설정, 프로젝트 이동, 의존성 설치를 추가하거나 수행하지 않았습니다. 이번 통합에 남은 차단 사항은 없습니다. 동적·실시간 결과 전달이나 실모델 검증의 완료를 뜻하지 않습니다.
