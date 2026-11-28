# OpenMausBots 운영 분석

분석일: 2026-11-16 KST. 로컬 설정·역할 지침·보존된 이벤트·공통 도구 소스와 문서를 읽었다. 운영 설정 변경, 봇 호출, 모델 API 호출, 서비스 재시작은 하지 않았다.

## 결론

반복되는 운영 로직을 검증된 공통 명령으로 만드는 것이 타당하다. Python을 다른 언어로 일괄 교체하는 것보다, 같은 상태 조회·증거 대조·로그 요약을 매번 생성하지 않도록 하는 편이 현재 구조에 맞는다. 자동 감지는 후보 선정에 쓰고, 검토·시험을 거쳐 도구로 승격한다. 빈도가 높다는 이유로 임의 코드를 자동 등록·실행하지 않는다.

## 실제 운영 구조

등록 봇은 13개다. Primary가 총괄하고 Lagrangian·PDE·Typst 계열이 프로젝트 책임을 맡는다. Task Planner/Model selector는 계획과 실행자 추천, Code Reviewer/Docs Auditor/UI Design Reviewer는 검토, Code Tester/Dogfood Eater는 자동 및 화면 검증을 맡는다. Storage Manager도 별도로 있다.

기본 모델 설정은 Sol 11개, Terra 1개, Luna 1개다. 이는 설정값이며 모든 실행의 실제 모델을 증명하지 않는다. 13개 등록이 동시 실행 13개를 뜻하지 않는다. 역할 지침에는 작은 작업에서 전원 호출을 생략하라는 규칙이 이미 있다.

흐름은 사용자 → Supervisor/PM → 필요 시 Planner → Selector → PM의 CLI 실행 배정 → 영향에 맞는 검토/검증 → PM 취합이다. 실제 도구 호출 기록에는 coordinate_bots 144건이 있다. 구조는 자연어 협업과 부분적으로 구현된 CLI가 혼합된 상태다. 이 수치만으로 위임이 과도하다고 단정할 수는 없다.

cacheKeepWarm은 꺼져 있고 routines.json에 등록된 루틴 두 개는 모두 비활성이다. 다른 앱·launchd·외부 스케줄러까지 없다는 의미는 아니다.

## 로그 집계

관찰 범위는 보존된 events/*.ndjson 117개 파일을 읽은 시점의 약 38MB 이벤트다. 시각 범위는 2026-11-08 08:06 ~ 2026-11-16 21:29 KST다. 활성 로그라 이후 수치는 달라진다. item.started/itemType=tool 이벤트를 threadId+turnId+itemId로 중복 제거했다.

- 도구 시작 이벤트: 5,434건
- command 활동: 3,501건
- command 문자열에 Python 실행명 패턴이 포함된 후보: 985건
- Python 명령행의 heredoc 패턴 후보: 817건, 65개 대화
- 위 817건 중 JSON load/dump: 629건; subprocess: 308건; hashlib/sha256: 197건; 로그 파일 관련 문자열: 309건
- 상태 API·pipeline-status·release.json 관련: 23건, 9개 대화

키워드 범주는 서로 중복된다. 문자열 패턴은 실행 성공·실제 CPU 시간·모든 호출의 의미를 증명하지 않는다. 특히 Python 언급 전체를 재작성이나 낭비로 볼 수 없다. 제품 구현·시험·새 검증 스크립트 작성도 포함한다. native 서브에이전트와 중첩 CLI 내부의 전체 활동은 이 이벤트 집계에 포함된다고 보장하지 않는다.

확인된 반복 사례는 Reader /api/state에서 선택 필드를 추출하는 즉석 스크립트, 테스트 로그의 성공/실패/skip 집계, git show의 파일과 작업 사본 바이트 비교, JSON 증거의 revision·상태·개수 대조다. 11월 16일 PDF 비교 작업에는 본문/좌표/페이지 정렬·인용부호 비교를 위한 새 코드도 있으며, 이 부분은 프로젝트 전용 도구 후보로 분리해야 한다.

정확히 같은 명령 문자열 중 GLOBAL.md 읽기는 81회였다(다른 인용 형태는 별도). 여러 세션이 지침을 읽는 것은 정상이다. 단순 파일 캐시로 지침 확인을 생략하지 말고, 같은 세션 안의 불필요한 재출력과 지나치게 긴 역할 지침을 우선 검토할 수 있다. 봇 soul 문자열은 약 1,800~8,000자로 차이가 있다. 실제 토큰 비용은 측정하지 않았다.

## 이미 구현된 자산과 한계

1. Task Planner: validate/preflight/sync/export/pm-packet CLI가 있다. pm-packet은 계획·인계·추천 결과의 정합성을 확인한다. 모델 호출이나 실행 배정은 하지 않는다. 문서에는 모의 통합 검증과 실제 PM/Planner 작업 폴더 경계가 구분돼 있다.
2. Model Selector: Python 표준 라이브러리 기반. task_id와 입력 digest를 SQLite에 저장하고 동일 입력의 기존 배정을 재사용한다. 이미 언어 교체 없이 반복 모델 판단을 줄이는 구조다. 입력이 바뀌거나 기존 프로필이 가용하지 않으면 재검토한다. 실제 제품 전체 자동 배정·실행이 완료된 것으로 볼 수 없다.
3. Revmux 결과 MCP: Code Reviewer 프로필에 revmux-results-approved가 연결돼 있다. 문서상 승인 snapshot 조회와 mock/staged 시험 모드를 분리한다. 일반 작업의 실시간 리뷰 실행 서비스가 아니다.
4. Revmux manual runner: 고정 합성 요청 하나를 위한 offline mock이다. 범용 작업 실행기로 간주하면 안 된다.
5. Code Reviewer 최신 역할 지침: 작은 변경은 단독 검토, 복잡한 변경은 native finder 두 개와 필요 시 최대 한 번의 추가 검증. PM은 task_id/revision이 맞는 공식 최종 보고를 수용하도록 이미 단순화됐다. PM이 매번 child 로그·UUID를 다시 조사하는 도구를 새로 만드는 방향은 맞지 않는다.

## 우선 만들거나 보완할 공통 기능

| 순서 | 기능 | 구현 방향 |
|---|---|---|
| 1 | 저장소/작업 사전 확인 | project, branch, HEAD, dirty 상태, 요청 revision 일치 여부를 한 JSON으로 반환. 기존 변경을 수정하지 않음 |
| 1 | 상태 조회 | 승인된 서비스의 상태를 정해진 필드와 관찰 시각으로 반환. 캐시는 명시적 짧은 유효기간을 사용하고 실행 직전 재확인 |
| 1 | 증거·로그 요약 | task_id/revision/exit code/검사 수/skip/미검증을 구조화. 조회 성공과 검사 성공을 구분 |
| 2 | PM 인계 검사 | 기존 pm-packet 확장 또는 얇은 adapter. ID·revision·필수 보고 누락을 기계 검사하고 의미 판단은 PM이 수행 |
| 2 | 기존 CLI 실행 관리 | 기존 ai-run 등과 중복 여부를 확인한 뒤 job ID·resume·timeout·로그 위치·자원 제한을 통일. 새 오케스트레이터는 먼저 만들지 않음 |
| 3 | PDF/Typst 반복 검증 | 프로젝트 전용 비교기를 재사용. 페이지 번호·좌표·정규화 규칙을 고정 상수로 숨기지 않고 입력/명세로 관리 |

자연어 요구사항 해석, 설계, 코드 리뷰의 최종 판단, 새 오류 진단은 에이전트가 맡는다. 입력 파싱·반복 조회·형식 검증·집계·이미 알려진 실행 순서는 코드가 맡는다. 명령 이름은 설계 예시이며 위 기능이 모두 설치됐다는 뜻은 아니다.

## 감지와 승격 절차 제안

기존 이벤트 로그를 수동 또는 요청 시 배치로 분석한다. 상주 감시 봇/모델을 추가할 필요는 없다. 코드·명령에서 경로, task ID, SHA, 시각 등 변동값을 정규화해 비슷한 후보를 묶되 읽기와 쓰기 동작은 분리한다. 처음에는 서로 다른 작업 세 건 이상에서 나타난 후보를 검토하는 정도의 기준을 둘 수 있다. 이 숫자는 측정에서 도출한 최적값이 아니라 시작 기준이다.

빈도뿐 아니라 생성 코드 길이, 실패/재시도, 절약 가능한 모델 호출과 사람이 유지할 비용을 함께 본다. 후보를 사람이 읽을 수 있는 입력/출력 계약으로 정리하고 정상·누락·revision 불일치·실패 사례를 시험한 뒤 공통 도구로 등록한다. 봇 지침에는 같은 기능은 해당 도구를 먼저 쓰도록 짧게 명시한다. 사용률과 우회 이유를 다시 관찰한다.

공통 결과에 tool_version, task_id, revision, observed_at, status, evidence_paths 등을 포함하면 재사용과 추적이 쉬워진다. 운영 상태와 코드 revision은 변하므로 캐시를 무조건 재사용해서는 안 된다. 기존 권한과 범위를 그대로 적용한다.

## 로컬 자원 관찰과 언어 선택

RAM은 8GiB다. 관찰 순간 swap used는 5,269.62MiB(약 5.15GiB)였다. 별도 순간 표본에서 Python 프로세스는 4개, RSS 합계 39,472KiB(약 38.5MiB)였다. OpenMausBot Renderer 하나의 RSS는 약 250MiB였다. RSS에는 압축·스왑된 메모리와 공유 메모리 산정의 한계가 있고, 이 표본은 피크/누적 비용이나 현재 메모리 압력을 증명하지 않는다. 따라서 Python이 병목이라고 결론낼 수 없다.

첫 구현은 기존 Python 표준 라이브러리 기반 도구를 재사용하는 것이 합리적이다. 간단한 처리는 기존 셸/CLI로 충분하다. Python/Node/Go 등의 전환은 동일 기능의 시간·피크 메모리를 측정한 뒤 결정한다. 새 상주 서버나 봇마다 중복 MCP 프로세스를 무작정 늘리지 않는다. 실제 자원 절감은 무거운 실행의 동시성 제한, 중복 실행 방지, 종료된 프로세스 정리, 필요한 범위의 검증에서 별도로 측정해야 한다.

우선 목표는 동일 입력 재요청 시 새 스크립트 생성 없이 도구 호출로 완료하고, ID/revision 불일치는 기계적으로 잡으며, 불필요한 모델 왕복과 중복 실행을 줄이는 것이다. 절감률은 아직 측정하지 않았다.

## 확인한 로컬 근거

- ~/.openmausbot/bots.json, config.json, routines.json, events/*.ndjson
- ~/Developer/agent_skills/GLOBAL.md
- ~/Developer/task-planner/docs/PM_HANDOFF.md 및 src/task_planner/cli.py
- ~/Developer/agent_machinery/model-selector/README.md, AGENTS.md 및 src/model_selector/cli.py
- ~/Developer/agent_machinery/revmux-results-mcp/README.md
- ~/Developer/agent_machinery/revmux-manual-runner/README.md
- ps RSS, sysctl hw.memsize/vm.swapusage, vm_stat의 읽기 전용 순간 표본

OpenMausBot 앱 내부 전체 소스 감사나 부하 시험은 수행하지 않았다. 이 분석은 현재 로컬 운영 구성과 보존된 실행 기록에 대한 것이다.
