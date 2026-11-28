# Offline generated mock verification

2026-11-15, macOS arm64, Python 3.15.2. 변경 위치는 `/Users/taeyoung/Developer/agent_machinery/revmux-results-mcp`입니다. 이 위치의 쓰기가 허용되어 원본 MCP 구현을 수정했고, 실행·상태 생성 시험은 그 안의 임시 사본에서만 수행했습니다. 권한 우회나 권한 변경은 없었습니다.

## 실행 및 결과

```sh
python3 -B -m unittest discover -s tests -q
```

```text
Ran 72 tests in 2.617s
OK
```

기존 시험 56개와 새 `tests/test_generated.py`의 16개가 통과했습니다. 기존 동결 mock 및 실제 SSH snapshot 조회도 그대로 통과합니다.

개발 모드에서만 `get_generated_mock_result`를 노출합니다. 시작 명령은 `python3 -B server.py --offline-generated-mock`입니다. 기본 시작 명령의 도구 목록은 기존 3개이며, 새 도구를 호출하면 `Unknown tool`로 거부합니다. 플래그는 고정된 bool 선택 하나이고 경로·프로젝트·명령·환경 변수 선택을 추가하지 않았습니다.

## 같은 서버에서의 상태 전환

핵심 시험은 인접한 `revmux-results-mcp`와 `revmux-manual-runner`를 임시 디렉터리에 복사하고 다음 순서로 실행했습니다.

1. 실제 MCP subprocess를 개발 모드로 시작하고 초기화 응답을 기다림.
2. `human-synthetic-only/mock-01` 조회: `not_started`, `result: null`, `review_succeeded: false`.
3. **서버를 유지한 채** 별도 `python3 -I -B runner.py run mock-synthetic-review-001` CLI 실행.
4. 실행기가 임시 사본의 고정 state 경로에 claim/result를 원자적으로 공개함.
5. 같은 stdio 연결로 재조회: `terminal`, `state: succeeded`, `verification_verdict: confirmed`, `review_succeeded: true`.
6. 처음과 같은 서버 PID이고 프로세스가 살아 있음을 확인. 반환 결과는 새 CLI stdout 및 생성 파일과 값·타입·JSON 바이트가 일치함.
7. MCP 파일 트리와 snapshot 바이트가 전후 동일함을 확인.

동결 fixture 교체는 하지 않았습니다. 별도 no_findings 시험에서는 생성 채널이 `no_findings`를 반환하는 동안 동결 mock 채널은 원래의 `confirmed`를 반환했습니다.

| 생성 시점/결과 | 관찰 |
| --- | --- |
| state/request 디렉터리 없음 | `record_state: not_started`, 성공 false, result null |
| claim 디렉터리만 있거나 claim/result 중 하나 없음 | `incomplete`, 성공 false, result null |
| 결과 공개 직전 | `incomplete`, 성공 false |
| 최종 이름은 링크됐지만 pending hard link가 남음 | `isError: true`, 결과 없음 |
| 공개 완료, finder 2/2와 confirmed | terminal succeeded, 성공 true |
| 공개 완료, finder 2/2와 no_findings | terminal succeeded, 성공 true |
| 모의 실패 | terminal failed, verdict null, reported 1, 성공 false |
| 모의 논리 tick 시간 초과 | terminal timed_out, verdict null, reported 1, 성공 false |
| finder 누락 | terminal failed, verdict null, reported 1, 성공 false |
| 실행 중단으로 claim만 남음 | incomplete, 성공 false |
| 변조·불일치·불안전한 파일 | `isError: true`, structuredContent 없음 |

`isError: false`는 읽기/관찰 성공이며 리뷰 성공을 뜻하지 않습니다. 생성 채널의 리뷰 성공은 `review_succeeded`로 명시합니다. 없거나 불완전한 결과를 frozen snapshot으로 대체하지 않습니다. 오류가 발생했을 때 이전 성공 데이터를 캐시에서 반환하지도 않습니다.

## 고정 경로와 검증

서버 파일의 실제 경로를 기준으로 인접 `../revmux-manual-runner`만 열고 다음 고정 경로를 사용합니다.

```text
runner.py
contract.schema.json
fixtures/source.txt
fixtures/patch.diff
state/mock-synthetic-review-001/claim.json
state/mock-synthetic-review-001/result.json
```

`review_id`는 `mock-synthetic-review-001`, `task_id/run_id`는 `human-synthetic-only/mock-01`, revision은 `b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c`입니다. 식별자와 source/patch/code/schema 해시는 기존 producer 고정 입력에서 가져왔으며 결과로부터 도출하지 않습니다. 서버는 producer 코드를 import하거나 실행하지 않고 해시만 대조합니다.

매 호출마다 고정 입력 4개의 해시를 검사합니다. claim은 정확한 8개 필드와 타입·값, result는 정확한 10개 필드와 타입·값·finder 수·상태/판정을 검사합니다. claim과 result의 review/task/run/revision 및 mock 모드는 고정 요청과 같아야 합니다. source digest도 claim과 고정 source의 해시에 일치해야 합니다.

디렉터리는 `O_DIRECTORY|O_NOFOLLOW`, 파일은 `O_RDONLY|O_NOFOLLOW|O_NONBLOCK`으로 엽니다. 현재 UID 소유, group/world 쓰기 금지, 일반 파일, 단일 hard link, 최대 16,384바이트를 검사하고 result JSON에는 더 좁은 4,096바이트 제한을 적용합니다. 경로 구성요소별 디렉터리 FD를 유지하고 읽기 전후 파일 메타데이터 및 현재 이름의 inode를 대조합니다. claim을 result 뒤에 다시 읽어 두 문서의 일관성도 확인합니다.

한 세션에서 최초로 수용한 terminal의 claim 디렉터리 inode와 claim/result 바이트 해시를 메모리에 보관합니다. 이후 같은 요청의 terminal이 변하거나 없어지면 성공 데이터 대신 오류를 반환합니다. 정상 JSON 형태를 유지하면서 verdict만 바꾼 변조도 이 검사로 거부했습니다.

실제 stdio 시험은 symlink 디렉터리·파일, 다중 hard link, FIFO, 파일 자리에 디렉터리, 과대/부분/중복 키 JSON, 입력 파일 변경, claim/result 식별자·revision·타입 불일치를 거부했습니다. 읽는 도중 같은 이름의 파일이 교체되는 경우도 별도 시험에서 거부했습니다. 다른 UID 및 group/world 쓰기 권한은 가상 stat 값으로 검증했으며 chown/chmod는 수행하지 않았습니다.

## 보존 및 한계

- 원본 실행기 전체 파일 트리는 각 시험 전후 동일하며 원본 `state/`를 생성하거나 수정하지 않았습니다. 모든 임시 사본과 상태는 정리했습니다.
- 실제 SSH fixture SHA-256: `feddbee8a9285b6b8458d8386e96c26e35a89818c7f94b9d973025671b14b80d`.
- 기존 `PROVENANCE.json` SHA-256: `1331273db0c11e1e1e9db2b699e34318210ed4857cccba3c3d76ab9326c5ca1d`.
- 동결 mock fixture SHA-256: `16cac39867858f54e3d0f54987675dc7a51dff1e985b3d6501c4782112067e00`.
- 기존 MCP 경로 및 Documents의 실행기 경로 호환 symlink를 보존했습니다. symlink entrypoint를 통한 동일한 고정 인접 경로 해석도 시험했습니다.

완료 범위는 **오프라인 개발 모드에서 새로 생성된 mock 결과의 조회**입니다. 서버 시작 후 결과를 읽을 수 있지만 자동 실행·백그라운드 polling·push 알림은 없습니다. 임의 요청이나 실 Revmux 실행 어댑터, 실모델, 벽시계 timeout/취소는 검증하지 않았습니다. SSH, 네트워크, 앱/MCP 등록, PM/봇 실행, 설치 및 권한 부여도 수행하지 않았습니다.

같은 macOS 사용자와 신뢰된 Python/코드/상위 폴더를 전제합니다. 소유자가 최초 조회 전에 claim/result를 일관되게 위조하거나 서버 코드를 바꾸는 경우까지 인증하는 서명 시스템은 아닙니다. terminal 불변성 기록은 서버 재시작 시 사라집니다. producer의 원자적 one-shot 공개 규약을 전제로 하며 네트워크/공유 파일 시스템은 검증하지 않았습니다. 현재 범위의 남은 차단 사항은 없습니다.
