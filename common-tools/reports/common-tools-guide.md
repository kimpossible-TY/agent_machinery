# OpenMausBots common tools 0.1.0

반복 조회·검증을 위한 Python 표준 라이브러리 CLI. 설치 의존성, 상주 서버, 모델 호출, 자동 스케줄러는 없다. 기존 프로젝트/사용자 권한 범위에서만 실행한다. 도구가 파일을 읽을 수 있다는 사실은 새로운 접근 허가가 아니다.

진입점: `/Users/taeyoung/Developer/agent_machinery/common-tools/bin/omb-common`

`catalog`로 공통 기능과 기존 도구 위치를 조회한다. 각 명령의 `--help`로 정확한 인자를 확인한다. 셸 예시에서 `C`는 위 실행 파일의 약어일 뿐 실제 명령/alias로 설치하지 않았다.

```sh
C=/Users/taeyoung/Developer/agent_machinery/common-tools/bin/omb-common
"$C" catalog
"$C" repo-status --repo /absolute/project --revision FULL_COMMIT_SHA
"$C" verify-files --repo /absolute/project --revision FULL_COMMIT_SHA --path src/file.py --path README.md
"$C" json-check --file /absolute/result.json --select /task_id --select /revision --expect /absolute/expected.json
"$C" json-check --url http://127.0.0.1:8769/d/typst-pde-reader/api/state --select /compiling --select /exitCode
"$C" test-log --format unittest --file /absolute/test.log --exit-code 0
"$C" pm-packet --plan /absolute/plan.json --handoff /absolute/handoff.json --results /absolute/results.json
```

`expected.json`은 JSON Pointer → 기대값의 객체다. 기대값은 검증 대상이 아니라 원래 요청/고정 revision에서 가져온다. 예:

```json
{"/task_id":"TASK-001","/revision":"EXPECTED_FULL_SHA","/review_status":"complete"}
```

## 결과와 종료 코드

출력은 schema_version, tool_version, command, observed_at, status, result를 가진 JSON 한 개다. 정상 호출의 status=ok는 해당 명령의 조회/비교 성공이다. 프로젝트 완료·리뷰 품질·실제 모델 실행·실행 권한을 뜻하지 않는다.

- 0: 조회 성공 또는 요청한 비교 일치. pm-packet은 기존 CLI 종료 0을 전달한다.
- 1: 불일치, 테스트 실패/미검증, 또는 기존 Planner의 실패. 구체적인 result를 확인한다.
- 2: 입력/환경/처리 오류. 인자 오류는 argparse가 stderr에 안내한다.

`repo-status`의 dirty는 정보다. 깨끗함을 요구하는 작업에서는 호출자가 dirty=false를 확인한다. HEAD는 관찰 전후 확인하지만 전체 작업 트리의 원자적 스냅샷이 아니다. verify-files는 지정 파일의 바이트만 비교하며 전체 저장소·권한·파일 모드 동일성을 보증하지 않는다. revision은 가능하면 전체 commit SHA를 사용한다. 심볼릭 링크/서브모듈/특수 파일은 지원하지 않는다.

`json-check`는 선택 필드만 반환한다. 누락된 기대 필드는 불일치, 누락된 선택 필드는 오류다. 중복 JSON 키, NaN, bool/숫자 혼동을 거부한다. 실제 JSON 타입도 일치해야 한다. 파일 입력은 16MiB 이하의 일반 파일이다. URL은 명시한 127.0.0.1 포트의 HTTP `/api/state`, `/api/health`, `/d/ID/api/state`만 GET한다. 리다이렉트·프록시·인증정보·임의 API 호출은 지원하지 않는다. 인증이 필요하거나 경로가 다르면 기존 승인된 도구를 사용한다. 캐시는 없으며 매 호출 최신 관찰값이다.

`test-log`는 unittest의 단일 완료 로그만 지원한다. 실제 실행의 종료 코드를 전달해야 하며 0을 추정해서 넣지 않는다. 종료 코드 미제공, 잘림, 여러 실행 혼합, 0개 검사, 전부 skip은 unverified이다. pytest/npm 로그를 억지로 unittest 형식으로 해석하지 않는다. 테스트 성공이 수학/화면/제품 전체의 검증 성공은 아니다.

`pm-packet`은 `/Users/taeyoung/Developer/task-planner/bin/task-planner pm-packet`을 그대로 실행한다. 검증 로직을 복제하지 않는다. fixture 허용은 명시적 `--allow-simulation`만 사용하며 결과의 simulation 및 execution_authorized=false를 보존한다. 실제 Beads 상태 재조회/claim과 실행 결정은 PM의 기존 절차다.

## 기존 도구 우선

- DAG·catalog preflight·Beads 인계는 기존 Task Planner.
- 모델 추천과 task_id/입력 캐시는 기존 Model Selector. 이 CLI가 모델을 고르거나 live API를 호출하지 않는다.
- Code Reviewer의 native 심층 검토와 공식 최종 보고 수용 규칙은 그대로다. 공통 도구 사용을 이유로 child UUID/로그를 재요구하지 않는다.
- 승인 snapshot 결과는 기존 revmux-results-approved MCP. 일반 리뷰 실행기로 사용하지 않는다.
- 적용 가능한 공통 명령이 있으면 즉석 Python/Node 작성 전에 사용한다. 지원하지 않는 분석은 기존 도구 또는 작업 전용 코드로 진행하며 공통 CLI로 억지로 바꾸지 않는다.

## 유지보수

관리 책임은 기존 요청 PM에 둔다. common tool manager 봇은 추가하지 않는다. 반복 후보의 입력·출력이 안정되고 여러 작업에서 재사용 가치가 확인될 때 기능과 경계 시험을 함께 추가한다. catalog, 버전, README를 갱신하고 봇 지침에는 짧은 진입점만 유지한다. 테스트가 끝나기 전에 운영 명령으로 안내하지 않는다.

```sh
/opt/homebrew/bin/python3 -B -m unittest discover -s /Users/taeyoung/Developer/agent_machinery/common-tools/tests -v
```

현재 실행기는 `/opt/homebrew/bin/python3`를 사용한다. 다른 머신 배포와 원격/격리 봇의 파일 접근은 별도 검증 대상이다. 파일 읽기는 제한하고 자식 명령 출력은 임시 파일로 받아 Python 메모리가 로그 크기만큼 증가하는 것을 피한다. 자식 명령은 30초 timeout이며 임시 파일의 디스크 사용량까지 엄격히 제한하는 sandbox는 아니다.

봇 연결은 13개 봇 모두가 기존 soul에서 참조하는 `/Users/taeyoung/Developer/agent_skills/GLOBAL.md`의 공통 도구 절을 통해 이뤄진다. 앱 프로필 API는 데스크톱 인증이 필요해 변경되지 않았다. 봇 프로필·권한·모델·MCP 서버는 그대로다. 각 봇이 다음에 공통 지침을 읽을 때 적용되며, 진행 중 턴의 즉시 반영이나 실제 미래 호출률·비용 절감은 검증하지 않았다. 새 봇도 같은 GLOBAL.md를 참조하도록 기존 온보딩 절차를 따른다.
