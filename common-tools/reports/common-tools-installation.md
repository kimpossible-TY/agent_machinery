# OpenMausBots 공통 도구 설치 결과

2026-11-16 KST, common-tools v0.1.0 구현 및 기존 공통 지침 연결 완료.

## 설치 위치와 변경 파일

실행 파일: `/Users/taeyoung/Developer/agent_machinery/common-tools/bin/omb-common`

새 파일:
- common-tools/common_tools.py — 표준 라이브러리 기반 조회·검증 구현
- common-tools/bin/omb-common — 절대 경로로 어디서나 호출하는 실행기
- common-tools/catalog.json — 명령과 기존 도구 등록 목록
- common-tools/README.md — 사용법·결과 의미·지원 범위·유지보수
- common-tools/AGENTS.md — 유지보수 규칙
- common-tools/tests/test_common.py — 정상/실패 경계 시험

기존 변경 파일:
- `/Users/taeyoung/Developer/agent_skills/GLOBAL.md` 끝에 공통 도구 절 추가. 원래 바이트를 그대로 보존한 뒤 추가했으며 이전 파일은 [비공개 작업 기록](../archive/2026-11-16/GLOBAL.before-common-tools.md)에 보관했다.

이 설치 디렉터리는 Git 저장소가 아니므로 커밋을 만들지 않았다.

## 제공 기능

| 명령 | 기능 |
|---|---|
| repo-status | HEAD·branch·dirty·기대 revision 일치 확인 |
| verify-files | 지정 파일의 바이트와 고정 커밋 비교 |
| json-check | JSON Pointer 조회·기대값 비교; 파일 또는 제한된 로컬 상태 GET |
| test-log | 실제 exit code를 포함한 단일 unittest 로그 요약 |
| pm-packet | 기존 task-planner pm-packet에 그대로 위임 |
| catalog | 공통 명령·기존 Planner/Selector/MCP 위치 안내 |

새 의존성, 상주 프로세스, 자동 스케줄러, 모델 호출을 추가하지 않았다. 기존 Model Selector의 배정 캐시와 리뷰 MCP를 새로 구현하지 않았다. Code Reviewer의 최종 보고 수용 규칙도 유지한다.

## 봇 연결

13개 봇의 현재 soul이 모두 같은 GLOBAL.md 절대 경로를 참조하는 것을 앱의 읽기 API로 확인했다. 그 공통 지침에 공통 CLI 우선 사용 규칙을 추가했다. 각 봇이 다음에 기존 공통 지침을 읽을 때 적용된다.

UI Design Reviewer, Typst Linter PM, Code Tester, Task Planner, Storage Manager, Typst Supporter, Dogfood Eater, PDE PM, Model selector, Docs Auditor, Code Reviewer, Lagrangian, Primary.

직접 profile API 변경 시도는 데스크톱/paired-device 인증 요구로 HTTP 403을 반환했다. 인증 설정을 바꾸거나 bots.json/SOUL.md를 직접 수정하지 않았다. 기존 공유 지침 경로를 사용했고, 13개 봇의 soul·모델·작업 위치·권한·MCP 설정은 변경 전후 동일함을 확인했다. 프로필별 중복 문구도 추가하지 않았다.

## 검증

- 정상/실패 경계 단위·CLI 시험 20개 통과.
- 실제 Lagrangian 저장소 상태 조회 및 지정 HEAD 일치 확인. 기존 dirty 상태는 그대로 보존했다.
- 실제 OpenMausBot /api/health 읽기 성공.
- 기존 Planner 직접 호출과 공통 CLI를 통한 호출의 JSON 결과 및 내부 exit code 일치 확인.
- Planner fixture 기본 거부 및 명시적 모의 허용의 두 경로 확인. simulation과 execution_authorized=false 보존.
- 13개 봇 공통 지침 참조 및 기존 프로필 불변 확인.

공통 도구가 실사용 에이전트의 다음 턴에서 호출되는지 확인하기 위한 모델 실행은 하지 않았다. 진행 중 턴에 즉시 적용됐다고 주장하지 않는다. 실제 향후 사용률·메모리/토큰 절감률·원격 또는 별도 sandbox 안의 접근은 아직 측정하지 않았다.

## Common tool manager bot

현재는 만들지 않는다. 기존 PM이 유지보수 작업을 배정하고, 이 디렉터리의 catalog·버전·테스트를 함께 관리한다. 전용 봇을 모든 호출 사이에 두지 않는다. 여러 프로젝트에서 호환성 관리와 변경 요청이 지속적으로 쌓이면 역할 분리를 검토한다.
