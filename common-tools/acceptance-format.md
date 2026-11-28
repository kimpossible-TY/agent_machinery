# 기능별 검수 계획·결과 형식 v1

PM이 원본 요구사항에서 기능 목록을 고정하고 Task Planner가 검사 경로를 붙인다. 결과에서 기대 목록을 역으로 만들지 않는다. CLI는 원본 요구사항을 해석하거나 실제 증거를 인증하지 않는다.

## 기존 계획과 연결

이 파일은 기존 Planner DAG/Beads/`pm-packet`의 plan을 대체하지 않는 별도 `acceptance-plan.json`이다. `plan_id`는 검수표 ID, 최상위 `task_id`는 검수 취합의 논리 작업 ID, 각 case의 `task_ref`는 기존 작업 또는 새 검수 논리 작업을 가리킨다. `planner_plan_ref`에 원래 DAG의 ID/경로를 기록할 수 있다. 논리 참조만 작성한 것은 Beads 생성·배정·claim의 증거가 아니다. 계약이 달라진 작업은 새 논리 task ID로 추가하고 기존 Beads 상태·간선은 덮어쓰지 않는다.

## 계획 단계와 빌드 결속

`stage=design`에서는 PM의 원래 기능 범위, Planner의 역할·필요 역량·조작·기대 결과·시작 조건을 고정한다. 아직 만들지 않은 앱의 해시나 확정 담당자는 요구하지 않는다. 결과 파일을 함께 검증할 수 없다.

배정 전 PM이 `stage=bound`로 전환해 실제 대상 SHA·산출물 해시·확정 담당자를 결합한다. `stage` 생략은 bound로 해석한다. 아래 예시는 bound 단계다.

공통 필드: `schema_version=1`, `project_id`, `plan_id`, `task_id`, `target_surface`(`native`, `browser`, `files`, `mixed`). bound 단계는 `revision`(소문자 전체 Git SHA 40/64자리), `artifact_id`도 필수다. native/browser/mixed에는 `sha256:<산출물 해시 64자리>`를 요구하고, files에서만 `git:<전체 SHA>`도 허용한다. 앱 산출물은 실행 파일·패키지 등 정확히 무엇을 해시했는지 인계서에 명시한다. 변경 가능한 파일 경로만을 산출물 ID로 쓰지 않는다.

`features`는 `id`, `required_modes`를 가진 객체 목록이다. `cases`는 `id`, `task_ref`, `feature_id`, `mode`, `steps`(문자열 목록), `expected`(문자열 목록), `preconditions`(시작 조건 문자열 목록), `required`(선택, 기본 true)다. design은 `role`이 필수이며 bound는 PM이 확정한 `owner`가 필수다. 필요 역량은 `capabilities`에 기록할 수 있다. 필수 기능·검수 방식마다 필수 case가 있어야 한다. optional case는 필수 범위를 충족하지 않는다.

검수 방식은 `native_interaction`, `browser_interaction`, `headless_interaction`, `native_visual`, `web_visual`, `automated_test`, `code_review`, `document_review`다. 기대 방식은 요구사항과 실제 대상에 맞춰 PM이 정한다. 기능 동작을 확인하는 네이티브 항목에는 `native_interaction`을 사용하고, 시각 검수나 코드 검토는 별도 case로 둔다.

아래는 실제 앱 검증이 아닌 형식 설명용 예시다. revision과 artifact_id는 실제 인계 값으로 바꿔야 한다.

```json
{
  "schema_version": 1,
  "project_id": "example-only",
  "plan_id": "example-acceptance-v1",
  "task_id": "example-acceptance",
  "stage": "bound",
  "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "artifact_id": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "target_surface": "native",
  "features": [{"id": "toc", "required_modes": ["native_interaction"]}],
  "cases": [{
    "id": "toc-jump", "task_ref": "example-gui-toc", "feature_id": "toc",
    "role": "native tester", "owner": "Dogfood Eater",
    "mode": "native_interaction", "required": true,
    "preconditions": ["고정된 앱과 격리 데이터 준비 완료"],
    "steps": ["고정된 검수 앱에서 목차 항목을 한 번 선택"],
    "expected": ["선택한 절의 본문이 실제로 표시됨"]
  }]
}
```

## 결과

계획의 `schema_version`, `project_id`, `plan_id`, `task_id`, `revision`, `artifact_id`를 포함한다. 제출된 모든 case는 필수 여부와 무관하게 `id`, `owner`, `mode`, `revision`, `artifact_id`, `status`의 일관성을 검사한다. 누락과 미통과에 따른 완료 판정만 필수 case에 적용한다. 동일한 인계 원본에서 확인한 값을 기입하며, 오래된 근거의 표기만 새 버전으로 바꾸지 않는다.

`status`는 `passed`, `failed`, `blocked`, `unverified`, `not_run`이다. `passed`에는 `assignment_ref`(실제 배정 식별자), `result_ref`(실제 결과 보고 식별자), `observed_at`(시간대 포함 ISO 시각), `observed`(실제로 관찰한 결과), `evidence`(보고서·로그·캡처 참조 문자열 목록), `contract_sha256`이 필요하다. 큐 전달 근거와 결과 보고를 한 필드로 합치지 않는다. 단순 상담·캡처·자동 검사라는 사실을 실제 조작으로 고쳐 적지 않는다. 캡처를 보지 않은 상태에서 렌더링 성공을 보고하지 않는다.

`contract_sha256`은 배정 시 계획 검사 출력 `case_contract_sha256[case ID]`에서 전달한다. 프로젝트/계획/논리 task·SHA·산출물·대상, case ID/논리 task/기능/역할/담당자/방식/조작/기대 결과/시작 조건/필수 여부를 결속한다. 담당자는 실제 검증한 배정 계약의 해시를 결과에 기록한다. 같은 앱 SHA와 case ID라도 조작·기대 결과가 달라지면 이전 통과 결과는 불일치가 된다. 검사 후 새 해시를 오래된 통과 보고에 덧붙이는 것은 재검증이 아니다. 이 해시는 서명이나 실제 실행의 인증이 아니다.

통과하지 못한 case에는 `blocker: {"reason": "...", "owner": "...", "next_action": "..."}`를 기록한다. 이미 끝난 배정에 답례를 새 작업으로 보내지 않는다. 도구의 queued 영수증은 전달 근거이며 검수 실행 완료 근거는 아니다.

## PM 위임 양식

- project_id / plan_id / 논리 task_id↔case_id / 절대 작업 경로 / 전체 revision / 산출물 해시와 해시 범위
- 이번 배정의 case ID, 담당자, 목표 앱 또는 URL, 실제 작업 위치, 필요한 검수 방식
- 사전 조건·격리 데이터, 조작 단계, 기대 결과, 증거 위치
- 수정·읽기 파일, 프로젝트 지침·스킬, 실제 공유 자원, 보고 대상
- 중단하면 이미 확인한 경로와 남은 case, 원인·후속 담당·다음 조치를 보고

PM은 배정 전 계획을, 결과 취합 후 계획+결과를 검사한다. 관련 없는 작업·새 계정·권한·자동 일정·서비스 연결은 추가하지 않는다. GUI 실패 시 새 경로로 권한을 우회하지 않으며 독립된 코드·문서 검토는 계속할 수 있다.
