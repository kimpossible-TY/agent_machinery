# OpenMausBots common tools 0.2.4

반복 조회·검증을 위한 Python 표준 라이브러리 CLI. 설치 의존성, 상주 서버, 모델 호출, 자동 스케줄러는 없다. 기존 프로젝트/사용자 권한 범위에서만 실행한다. 도구가 파일을 읽을 수 있다는 사실은 새로운 접근 허가가 아니다.

진입점: `$AGENT_MACHINERY_ROOT/common-tools/bin/omb-common`

공통 카탈로그에 등록된 문서·코드 대조 검색은 `runner/bin/omb-runner egm-search`에서 실행한다.
고정 Git 커밋의 문서 인용 경로와 구현·테스트 후보의 위치를 조회한다.
원문과 검수표의 대응은 `runner/bin/omb-runner acceptance-coverage`에서 확인한다.
두 명령의 [의미 검수 사용법](../runner/SEMANTIC_REVIEWS.md)을 참고한다.
`omb-common`은 외부 모델을 호출하지 않는다. 러너에서만 `--live`를 명시해 해당 발췌문을 전송한다.

`catalog`로 공통 기능과 기존 도구 위치를 조회한다. 각 명령의 `--help`로 정확한 인자를 확인한다. 셸 예시에서 `C`는 위 실행 파일의 약어일 뿐 실제 명령/alias로 설치하지 않았다.

```sh
C=$AGENT_MACHINERY_ROOT/common-tools/bin/omb-common
"$C" catalog
"$C" repo-status --repo /absolute/project --revision FULL_COMMIT_SHA
"$C" verify-files --repo /absolute/project --revision FULL_COMMIT_SHA --path src/file.py --path README.md
"$C" json-check --file /absolute/result.json --select /task_id --select /revision --expect /absolute/expected.json
"$C" json-check --url http://127.0.0.1:8769/d/typst-pde-reader/api/state --select /compiling --select /exitCode
"$C" test-log --format unittest --file /absolute/test.log --exit-code 0
"$C" pm-packet --plan /absolute/plan.json --handoff /absolute/handoff.json --results /absolute/results.json
"$C" acceptance-check --plan /absolute/acceptance-plan.json
"$C" acceptance-check --plan /absolute/acceptance-plan.json --results /absolute/acceptance-results.json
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

`json-check`는 소수의 비교와 선택 결과에서 입력 정밀도를 유지한다. 예를 들어 `0.1`과 `0.10000000000000001`은 서로 다르며 `0.10`과 `1e-1`은 같다.

`test-log`는 unittest, Vitest, Node test의 단일 완료 로그를 판정한다. 실제 종료 코드를 전달한다. 종료 코드 미제공, 잘림, 여러 실행 혼합, 0개 검사, 전체 생략은 성공으로 처리하지 않는다. pytest 로그에는 지원 형식을 적용하지 않는다.

Node와 Vitest는 LF와 CRLF 로그를 모두 받는다. 결과별 건수의 합계가 총 시험 수와 일치해야 한다. Vitest는 파일별 집계의 합계도 대조한다. 중복되거나 알 수 없는 항목이 있으면 통과 근거로 사용하지 않는다.

병렬 unittest 요약 바로 앞에 `unittest-test-skips=N`을 한 줄만 허용한다. `counts.skipped`는 fixture와 subTest를 포함한 전체 이벤트 수이고, `test_skips`는 통째로 생략된 시험 수다. 후자는 0 이상의 십진 정수로 전체 이벤트 수와 실행 수를 넘을 수 없다. 잘못된 값, 중복, 위치 오류가 있는 기록은 직렬 시험의 성공으로 해석하지 않는다. 시험 성공만으로 수학·화면·제품 전체가 검증되지는 않는다.

직렬 unittest에서 준비 단계의 생략 때문에 전체 생략처럼 보이는 경우, 기본 진행 기호나 상세 출력으로 실행 수만큼의 성공과 생략 이벤트를 모두 대조할 수 있으면 `test_skips=0`으로 기록한다. 조용한 모드에서 요약만 남아 구분할 수 없는 경우에는 미검증을 유지한다.

`pm-packet`은 `~/Developer/task-planner/bin/task-planner pm-packet`을 그대로 실행한다. 검증 로직을 복제하지 않는다. fixture 허용은 명시적 `--allow-simulation`만 사용하며 결과의 simulation 및 execution_authorized=false를 보존한다. 실제 Beads 상태 재조회/claim과 실행 결정은 PM의 기존 절차다.

## 기능별 검수표

`acceptance-check --plan PLAN [--results RESULTS]`는 PM이 원래 요구사항에서 고정한 기능 목록과 검사 경로의 공백을 읽기 전용으로 검사한다. [입력 형식과 위임 양식](acceptance-format.md)을 먼저 읽는다. design은 역할·논리 작업 연결·실제 조작·시작 조건·기대 결과·기능별 필수 검수 방식의 누락을 찾고, bound는 확정 담당자·전체 SHA·산출물 해시도 요구한다. 결과는 bound 계획에만 대조하며, 제출된 모든 결과의 담당자·버전·방식·근거를 검사한다. 필수 경로의 실패·차단·미검증·결과 누락은 실패로 반환한다. 미통과 경로에는 이유·후속 담당자·다음 조치가 필요하다. 배정 참조와 결과 참조를 분리하고 case 계약 해시로 조작·기대 결과 변경도 탐지한다. GUI 산출물은 sha256 식별자가 필요하다.

종료 0은 선언한 검수표의 형식·대조가 맞다는 의미다. 결과의 `evidence_verified=false`, `product_verified=false`, `execution_authorized=false`는 항상 유지한다. 근거 경로나 URL을 열거나 명령으로 실행하지 않으며, 허위 통과 보고나 기능 목록 자체의 누락은 알아낼 수 없다. PM은 원본 요구사항과 실제 보고 근거를 확인한다. 이전 빌드 검사, Headless 결과 또는 캡처만으로 네이티브 입력 통과를 대신할 수 없다. 단순 문서·설정 수정에는 대규모 검수표나 전체 검토팀을 자동 요구하지 않는다.

## 기존 도구 우선

- DAG·catalog preflight·Beads 인계는 기존 Task Planner.
- 모델 추천과 task_id/입력 캐시는 기존 Model Selector. 이 CLI가 모델을 고르거나 live API를 호출하지 않는다.
- Code Reviewer의 native 심층 검토와 공식 최종 보고 수용 규칙은 그대로다. 공통 도구 사용을 이유로 child UUID/로그를 재요구하지 않는다.
- 승인 snapshot 결과는 기존 revmux-results-approved MCP. 일반 리뷰 실행기로 사용하지 않는다.
- 적용 가능한 공통 명령이 있으면 즉석 Python/Node 작성 전에 사용한다. 지원하지 않는 분석은 기존 도구 또는 작업 전용 코드로 진행하며 공통 CLI로 억지로 바꾸지 않는다.

## 유지보수

2026-11-16 사용자 결정에 따라 모든 봇은 지원되는 반복 조회·검증에 이 도구를 적극 사용하고, 공용화할 만한 반복 작업을 발견하면 Primary에게 개선 후보를 전달한다. 제안에는 작업 예시, 입력·출력, 반복 빈도, 기존 기능으로 해결되지 않는 점, 필요한 권한과 실패 경계를 적는다. 민감한 실제 데이터 대신 최소 재현 예시를 사용한다.

Primary가 제안을 모아 기존 기능과의 중복·재사용 가치·우선순위를 검토하고 common-tools 업그레이드를 조율한다. 각 프로젝트 PM은 프로젝트 맥락·완료 판단을 유지하고, 구현은 기존 CLI 위임 절차를 따른다. common tool manager 봇은 추가하지 않는다. 반복 후보의 입력·출력이 안정되고 여러 작업에서 재사용 가치가 확인될 때 기능과 경계 시험을 함께 추가한다. 기능 변경 시 catalog, 버전, README를 갱신하고 봇 지침에는 짧은 진입점만 유지한다. 테스트가 끝나기 전에 운영 명령으로 안내하지 않는다. 배포 후 Primary가 변경 기능·사용법·검증 범위를 관련 봇에 알린다.

```sh
/opt/homebrew/bin/python3 -B -m unittest discover -s "$AGENT_MACHINERY_ROOT/common-tools/tests" -v
```

현재 실행기는 `/opt/homebrew/bin/python3`를 사용한다. 다른 머신 배포와 원격/격리 봇의 파일 접근은 별도 검증 대상이다. 파일 읽기는 제한하고 자식 명령 출력은 임시 파일로 받아 Python 메모리가 로그 크기만큼 증가하는 것을 피한다. 자식 명령은 30초 timeout이며 임시 파일의 디스크 사용량까지 엄격히 제한하는 sandbox는 아니다.

봇 연결은 13개 봇 모두가 기존 soul에서 참조하는 `~/Developer/agent_skills/GLOBAL.md`의 공통 도구 절을 통해 이뤄진다. 초기 0.1.0 설치 때에는 앱 프로필 API 인증 때문에 프로필이 변경되지 않았으며 당시 기록은 reports/에 남아 있다. 0.2.0의 공통 검수 스킬은 `~/Developer/agent_skills/acceptance-coverage/SKILL.md`이고, GLOBAL.md가 관련 역할에 연결한다. 별도 프로필 반영은 앱의 공식 설정 기능으로만 처리하고 권한·모델·서비스 연결을 바꾸지 않는다. 각 봇이 다음에 공통 지침을 읽을 때 적용되며, 진행 중 턴의 즉시 반영이나 실제 미래 호출률·비용 절감은 검증하지 않았다. 새 봇도 같은 GLOBAL.md를 참조하도록 기존 온보딩 절차를 따른다.

## 작업 자료

- [운영 분석](reports/openmausbots-operation-review.md)
- [설치 기록](reports/common-tools-installation.md)
- [검증 결과](reports/common-tools-validation.json)
- [봇 연결 확인](reports/common-tools-bot-connection.json)
- [설치 당시 사용법](reports/common-tools-guide.md)

`archive/2026-11-16/`에는 설치 당시 스크립트, 로그, 원본 백업을 보관한다. 앱 응답과 도구 이벤트 원본이 포함되어 소유자만 접근할 수 있다. 설치 스크립트와 중간 파일은 당시 작업 위치와 상태를 전제로 한 기록이다. 현재 사용법과 실행 경로는 이 README를 기준으로 한다.
