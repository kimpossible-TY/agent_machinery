# omb-runner 0.6.0

새 실행과 상태 전이는 기존 SQLite DB에 [Harness 기록 v1](HARNESS_DATA.md)으로 함께 저장합니다.
`runner/bin/harness-data --db runner/state/runner.sqlite3 status`로 수집 범위를 확인할 수 있습니다.
사후 평가와 PM 목표 도달, 실행 종료는 각각 별도 이벤트입니다.
[과거 이력 복원과 품질 점검](HARNESS_HISTORY.md)은 `harness-data --db DB backfill`에서 지원합니다.
심층 코드 리뷰는 [회차·시도별 사용량과 Finder Shadow 비교](REVIEW_DATA.md)를
`runner/bin/harness-data --db runner/state/runner.sqlite3 reviews`로 조회합니다.
회차 수집은 기본으로 켜져 있고, 순위 비교는 `OMB_FINDER_SHADOW=1`로 선택합니다.
두 기능 모두 실제 검토 순서와 전체 검토 의무를 유지합니다.

### 작업 목록에 표시할 한글 문구

Planner v2의 각 task에 공개용 `display_title`(한글 포함 60자 이내)과 `display_summary`(한글 포함 200자 이내 한 줄)를 작성합니다. v1은 두 필드를 함께 생략할 수 있습니다. 실행 전 작업 등록 시 `work-item register`에도 `--plan PLAN --task-id TASK`를 추가할 수 있습니다. 기존 등록 인수는 유지합니다. `start`와 독립 `review`에 `--plan PLAN --task-id TASK`를 전달합니다. 등록된 `work_item_id`를 함께 사용하면 최초 문구를 저장하며 이후 ID만 넘기는 검토도 이를 상속합니다. 같은 작업에 서로 다른 문구를 주면 실행을 만들지 않습니다. `status --run-id`, `work-item status --id`, `work-item list`로 문구를 조회합니다. 표시 문구에 프롬프트, 경로, 인증 정보는 적지 않습니다.

로컬 코딩 CLI(`codex`, `agy`, `opencode`, `cursor`)와 검수 파이프라인을 연결하는 **순수 Python 표준 라이브러리 + SQLite WAL 결정론적 실행 상태 머신**입니다.

- **외부 의존성 0개 / 상주 서버 없음**: Python 3.11+ 표준 라이브러리만으로 동작하며, 1회성 실행 후 SQLite WAL에 체크포인트를 커밋하고 종료합니다.
- **거짓 완료 차단 (Fail-Closed Gating)**: `EXECUTING → DONE` 전이를 코드로 금지하며, 독립 검수(`VERIFYING`)와 `GATING`(`omb-common repo-status`, `verify-files`, `test-log`, `acceptance-check`, `pm-packet`, 저장소 불변식 및 `verification` 명령)을 모두 통과해야 `DONE`이 됩니다.
  - `--require-clean-commit` 또는 저장소 프로필의 `"require_clean_commit": true`를 설정하면 워커가 `write_paths`를 커밋해 `dirty=false`이고 `current_sha != base_sha`인 새 커밋을 생성해야 `GATING`을 통과합니다(커밋 바이트 일치 `verify-files` 및 `verify-push` 연결 보장).
  - 시작 커밋부터 현재 HEAD까지의 변경과 미커밋 변경에 모두 `write_paths`를 적용합니다. 이름 변경은 이전 경로와 새 경로를 각각 검사합니다. 디렉터리와 `.`은 실제 변경 파일로 펼쳐 비교하고 삭제한 경로가 작업 트리에도 없는지 확인합니다.
  - `test-log`는 Python `unittest`뿐 아니라 단일 실행 `vitest` 및 `node --test` 명령에도 적용되어 0건/전부 skip/잘림/복수 요약 통과를 차단합니다.
- **브랜치 전체 통합 검수와 패치 스냅샷 (0.6.0)**:
  - `omb-runner start --review-base <REF>` 또는 별도 `plan.json` 없는 읽기 전용 `omb-runner review --repo <PATH> --base <REF>`로 단일 커밋이 아닌 **전체 브랜치 누적 diff(`merge-base..HEAD`)**를 기준으로 `code-review-deep` / `code-test-isolated`를 실행할 수 있습니다.
  - 등록된 PM 작업의 `work_item_id`를 Planner task에 넣으면 `start`가 해당 실행을 작업에 연결합니다. 독립 리뷰에는 `review --repo <PATH> --plan <PLAN> --task-id <TASK>`로 같은 task를 지정하거나 `--work-item-id <ID>`를 전달합니다. 리뷰의 기준 브랜치와 검증 옵션은 기존 방식으로 지정합니다. 두 출처의 ID가 다르면 실행 전에 오류를 반환합니다. ID를 생략하면 실행은 작업 연결 없이 기록됩니다.
  - `logs/code-review-diff-<역할과 기준 SHA의 해시>-<패치 해시>.patch`는 최대 2 MiB, 인라인 발췌는 24 KiB입니다. 미추적 파일은 파일별 최대 64 KiB까지 담습니다. 잘림 경고와 별도 전체 경로 목록을 확인하고 원본 파일까지 직접 검토합니다.
  - `code-review-deep` / `code-test-isolated` 프롬프트에 삭제된 가드·본문 읽기 전 조기 503(DoS), 교차 경계 EOF/재연결·검증기 불일치, 교차 파일 정책 중복, `review_context`(OpenSpec 포함) 준수 감사를 내장했습니다.
  - 병합 후보의 `code-review-deep`은 두 Finder와 Synth 모두 전체 변경과 기존 호출 경로를 검수합니다. 전체 패치가 잘리거나 어느 한 검수라도 후보 SHA·근거·검수 완료 조건을 충족하지 못하면 차단합니다. 일반 PR의 깨끗한 결과에 대한 Synth 생략은 유지합니다.
  - 병합 패치는 기준과 후보 커밋에서 직접 생성해 스트리밍 단계에서 2 MiB 한도를 적용하고 기준·후보 SHA별 전용 파일(전체 패치·변경 파일 목록·diff 요약)로 원자적으로 저장하므로 병렬 검수(`code-test-isolated`·GUI)와 충돌하지 않습니다. 공용 프롬프트 크기 상한·스냅샷 오프로드(`verifiers/common.py`)를 `code-review-deep`과 `code-test-isolated`가 공유해 인라인 목록·diff 요약·대용량 Finder 출력·저장소 문맥·OpenSpec·선행 검사 근거·작업 목표/기준을 스냅샷으로 오프로드하고 최종 조립 프롬프트 전체를 96 KiB UTF-8 이하로 강제해 Linux 단일 인수 한도(128 KiB)를 쓰는 CLI(`agy`·`opencode`)의 `E2BIG` 실행 실패를 방지합니다. 짝 없는 UTF-16 서로게이트는 공용 `utf8_safe.py`와 SQLite 단일 영속 경계(`store.py`의 `create_run`·`commit_step`·`_serialize_result_json`·작업 항목·리스·조회 바인딩)를 중심으로 어댑터 출력·프롬프트·스냅샷·보고서·경로 검증·stdin 인코딩 전 구간에서 안전 치환/거부합니다. 또한 `cli_runner`는 대용량 변경 파일의 구조화 JSON 응답이 64 KiB를 넘어도 유실되지 않도록 최대 16 MiB 범위의 stdout을 어댑터 파서에 전달하며(오류 분류 tail 64 KiB 유지), 모든 CLI 어댑터(`codex`·`agy`·`opencode`·`cursor`)가 `adapters/base.py`의 `extract_last_expected_result`·`is_error_envelope`를 공유해 오류 봉투(`is_error: true` / `status: "error"`)를 일괄 차단하고 마지막 유효 판정만 채택합니다. `CodexAdapter`는 비어 있지 않은 `-o` 마지막 메시지 파일을 권위 있는 최종 출력으로 취급하고 부재·빈 파일 시에만 `agent_message`·완료된 턴(`turn.completed`, `item.completed` 포함 열린 턴 종료 필수) 기준의 종단 stdout 폴백을 적용하며, `AgyAdapter`·`CursorAdapter`도 공용 종단 파서(`parse_terminal_json_output`)로 후속 도구·오류·미완료 이벤트 시 이전 판정을 초기화하고, `OpencodeAdapter`와 `read_review_progress`는 동일한 단계 프로토콜(`step_start`/`step_finish`, `_RESET_EVENT_TYPES`, `is_error_envelope`, 세션 없는 오류/재시도, 후행 미처리 이벤트 초기화, UTF-8 서로게이트 정규화)을 공유해 동일 부모 `sessionID`·동일 `messageID`·명시적 `step_finish` 종료 사유(`reason="stop"`)가 있는 최종 완료 메시지만 현재 판정으로 채택합니다. 선행 정책 경로 계산, 비병합·병합 최종 게이트 동반 경로·불변식 검사, `push_gate.py`(`verify_push`·`_git_modified_or_deleted_paths`), 비병합·병합 브랜치 리뷰 diff·경로 수집(`_capture_diff_bundle` 포함)은 동일한 Git 옵션(`--no-renames --ignore-submodules=none --no-ext-diff --no-textconv --no-replace-objects` 및 `--`)을 공유합니다. Git 명령 실패, 빈 패치, 변경 경로 불일치, 크기 초과 시 모델 호출 전에 차단하며, 완료된 Finder의 결함·`checked_sha` 불일치·변경 파일별 근거 누락·실패 판정이 없는 순수 일시적 `merge_review_diff_incomplete` 차단 실행에 한해 실패 감사 기록을 유지한 채 같은 기준·후보 SHA로 새 재검수를 허용합니다(보존된 Finder 결함이나 SHA·파일 근거 결함, 비통과 판정이 있으면 보고서·결과에 기록하고 동일 후보 재검수를 허용하지 않음). 선택 도구 `jscpd`의 오류·디코딩 실패·짝 없는 서로게이트 인코딩 오류·시간 초과·보고서 구조 오류는 참고 근거로만 남기고 리뷰를 계속 진행합니다. Finder·Synth가 실행 실패·시간 초과하거나 재시도 중 패치 수집 실패, 재개 시 후보 체크아웃 변경(`policy_candidate_changed`), 구버전 차단, `verifier_selector_failed`, 병렬/직렬 표준·특화 검수 후보 소진(`verifying_no_unblocked_candidates`), 예산·후보 소진으로 `BLOCKED`가 돼도 이미 완료된 Finder의 차단·비규격 결함(공유 분류 규칙 적용)·SHA 불일치·파일 근거 누락·미검증 항목은 실제 차단 사유와 원래 등급(SHA 불일치 시 제출 SHA 포함)으로 중복 제거해 보고서와 최종 결과에 보존합니다. 이전 판정 버전의 실행(정밀 리뷰 미배정 실행 및 기존 `DONE` 실행 재개 포함) 또는 Synth가 생략된 결과는 재개해도 통과할 수 없습니다. 새 병합 검수를 시작하세요.
  - 필수 검증 누락은 `unverified_items`에 기록하며 Finder의 구체적인 미검증 항목과 변경 파일별 근거 누락 경로도 최종 결과와 게이트 실패 사유에 그대로 전달됩니다. 선택 도구 부재 등 참고 사항은 `evidence`에만 기록하며, 각 검수자는 `changed_files`의 각 변경 파일마다 별도 항목으로 해당 상대경로를 공백·문장부호·백틱으로 구분해 적고 실제 확인한 호출·검증 근거를 남깁니다(한 항목당 최대 1개 변경 파일만 인정, 불일치 백틱·인용 구간 재토큰화·부분 경로·접미사 변형 불인정, 경로 제외 설명 10자 이상, 서로 다른 문자 5개 이상).
  - `BLOCKER`, `SHOULD_FIX` 및 실패 판정은 종합 단계에서 통과로 바꿀 수 없으며, 교정 시에도 원래 등급을 보존하고 중복을 제거합니다. 신규·회귀·악화·노출·교차 경계·보안·권한·비용·데이터 무결성·계약 문제와 관련성 불명은 차단합니다. `NIT`는 표현·스타일에 한합니다.
  - 기존의 독립적인 유지보수 부채는 Finder가 `FOLLOW_UP: path:line | 기존 문제 | base 근거 | 영향 경로 대조 | 후속 작업`으로 기록합니다. 이번 변경이 수정하지 않은 기존 형제 파일(`base == head`)에 원래부터 존재하던 정책 분산·중복 정리나 추가 단일 소유자화 리팩터링은 이번 변경으로 새로 깨지거나 계약이 모순·회귀하지 않는 한 `SHOULD_FIX`가 아니라 `FOLLOW_UP`으로 분류합니다. Synth는 원본을 확인해 각각 `FOLLOW_UP: finder1.2 | 독립적인 영향 경로 대조`로 확인합니다(번호는 전체 findings의 1부터 시작). 각 설명은 10자 이상입니다. runner는 공백·UTF-8 경로를 포함해 같은 경로·모드·blob의 일반 UTF-8 파일(2 MiB 이하)과 실제 행, 항목별 확인을 검사합니다(최대 32건). 의미상 무관함은 검수자가 판단합니다. 한 항목이라도 근거가 누락되면 차단합니다. 후속 작업은 실행별 `reports/code-review-deep.md`와 결과의 `follow_ups`에 남으며 이슈를 자동 생성하지 않습니다.
  - 다른 항목 때문에 병합이 차단돼도 확인된 후속 작업과 누락된 Finder 차단 항목(원래 등급 유지·중복 제거)은 함께 보존합니다. 설명에 포함된 `critical-path` 같은 표현은 허용하지만 `BLOCKER:` 또는 `[SHOULD_FIX]` 같은 명시적 등급을 다른 등급에 중첩할 수 없습니다.
- **양방향 Readiness 피드백**: 실행·검수 중 `quota_429` 또는 `auth_error` 발생 시 `model-selector update-readiness`를 즉시 갱신하고 다른 `quota_group` 후보로 폴백합니다.

PR 단계의 일반 코드 리뷰는 선행 테스트가 통과한 기준·후보 SHA, 명령, 종료 코드와 로그 경로를 대체 모델에도 전달합니다. `OMB_PR_REVIEW_BUDGET_SEC`에 초를 지정하면 일반 코드 리뷰의 CLI 실행 시간을 재시도까지 합산해 제한합니다. 기본값 0은 합산 제한을 끕니다. 개별 시도의 기존 제한은 계속 적용됩니다.

## 실험 관리와 검수 수렴

- [Experiment Manager](EXPERIMENTS.md)에서 등록 현황, 측정 장애와 로컬 검토 기한을 확인합니다.
- [검수 수렴 규칙](REVIEW_DECISION.md)과 [Lean 검증](verification/REVIEW.md)은 실행 경로와 분리해 시험합니다.
- [GPT Dots 재확인 이벤트](../runner-observer-mcp/EXPERIMENT_EVENTS.md)는 로컬 모의 전송으로 검증합니다.

## Decision 모델을 쓰는 검수 도구

Selector v4에서 보류한 작업은 `omb-runner status --run-id ID`의 `selector_diagnostic`에서 원인과 다음 확인 사항을 볼 수 있습니다. [보류 사유와 정확도 측정](../model-selector/docs/POLICY_V4.md)을 참고하세요.

`acceptance-coverage`는 요청 원문과 필수 검수 항목 및 관찰 결과를 비교합니다. `egm-search`는 문서와 구현이 충돌할 가능성이 큰 항목을 먼저 보여줍니다. [실행 예제와 전송 범위](SEMANTIC_REVIEWS.md)에 두 명령의 오프라인 미리보기와 실제 호출 방법을 정리했습니다. `--live-selector`만으로 두 검수 도구의 외부 호출이 켜지지 않습니다.

## 실행 상태 머신

```text
  INIT ──▶ PLAN_VALIDATED ──▶ MODEL_SELECTED ──▶ EXECUTING ──▶ VERIFYING ──▶ GATING ──▶ DONE
                                    ▲                 │            │            │
                                    │                 │            ▼            ▼
                                    └─────────── FIX_LOOP ◀────────┴────────────┘
                                                      │
         (쿼터 소진 / 429) ──▶ PAUSED_QUOTA (exit 10)  │  (승인/리스/외부 GUI 대기) ──▶ PAUSED_APPROVAL (exit 11)
         (한도 초과 / 치명 실패) ──▶ BLOCKED / FAILED (exit 1)   (수동/회수 취소) ──▶ CANCELLED
```

## 5분 Quick Start

### 1. 설치

Python 3.11 이상과 `git`이 있으면 추가 패키지 설치 없이 바로 사용할 수 있습니다.

```sh
# 방법 A: editable 설치 (추천 — `omb-runner` 콘솔 스크립트 등록)
cd /path/to/agent_machinery/runner
pip install -e .

# 방법 B: 직접 실행 / 심볼릭 링크 연결
ln -sf /path/to/agent_machinery/runner/bin/omb-runner ~/.local/bin/omb-runner
```

일반 설치(`python3 -m pip install .`)에도 `omb-runner check`에 등록된 검사
5개가 포함됩니다. 별도로 설치한 경우 `--state-dir`로 쓰기 가능한 상태
디렉터리를 지정하고 `doctor`로 함께 사용하는 도구와 모델 설정을 확인하세요.

### 2. 환경 진단 (`doctor`)

설치된 코딩 CLI, 동반 도구, readiness 상태를 한 번에 점검합니다.

```sh
omb-runner doctor
```

누락된 CLI나 `available` 프로필이 0개인 경우 즉시 실행 가능한 조치 안내(`hints`)를 출력합니다.

### 3. 새 저장소 1분 온보딩 (`init`)

저장소의 기본 브랜치(`origin/HEAD`), 언어/테스트 스택(Python/Node/Rust/Swift/Go), 설계 문서(`AGENTS.md`, `docs/ARCHITECTURE.md`, `openspec/` 등)를 자동 탐지해 `.omb-runner.json`, `.omb/open-findings.json`, 관리형 `pre-push` 훅을 생성합니다.

```sh
# 변경 내용을 쓰지 않고 생성될 프로필·훅만 미리 확인
omb-runner init --repo /path/to/repo --dry-run

# minimal(기본값)은 불변식 위반을 경고합니다. 설치된 훅은 DONE 기록이 없는 SHA를 차단합니다.
omb-runner init --repo /path/to/repo --preset minimal

# 엄격 차단 모드(strict)로 온보딩 — 불변식·브랜치 리뷰를 즉시 block으로 강제
omb-runner init --repo /path/to/repo --preset strict

# 저장소 내부에 파일을 남기지 않고 runner state 디렉터리에 외부 프로필만 생성
omb-runner init --repo /path/to/repo --external --no-hook
```

추가 옵션: `--with-checks`(사용자 정의 체크 스크립트 템플릿 `.omb/checks/check-example.py` 생성), `--no-hook`(`pre-push` 훅 설치 생략), `--force`(기존 파일/훅 덮어쓰기).

### 4. 첫 실행 (`review` 및 `start`)

```sh
# plan.json 없이 현재 브랜치 전체 누적 diff를 읽기 전용으로 심화 리뷰 + 격리 테스트
omb-runner review --repo /path/to/repo --base origin/main \
  --verify-deep-code --verify-code-test

# plan.json 기반 전체 상태 머신 실행 (--authorize 없으면 PAUSED_APPROVAL로 정지)
omb-runner start --plan /path/to/plan.json --task-id TASK-001 --repo /path/to/repo \
  --verify-deep-code --verify-code-test \
  --authorize
```

### 5. 서울 Spot으로 Linux 검증 실행 (선택)

맥에 상태와 승인을 유지하고 재실행 가능한 검증 명령만 보내려면
[서울 Spot 설정과 비용 미리보기](SPOT.md)를 참고하세요.
`start`와 `review`에 `--spot-checks normal` 또는 `--spot-checks urgent`를 지정한 실행에만 적용됩니다.
먼저 `--preview-policy`에서 대상과 예상 비용을 확인하세요.

## 동반 도구 의존성 매트릭스

| 도구 / 구성요소 | 필수 여부 | 용도 | 기본 탐색 경로 / 환경변수 |
| --- | --- | --- | --- |
| `python3` (>= 3.11), `git` | **필수** | 상태 머신 실행, SQLite WAL, `git worktree` 격리 | `PATH` / `OMB_PYTHON_BIN` |
| 로컬 코딩 CLI (`codex`, `agy`, `opencode`, `cursor`) | **최소 1개 필수** | 구현(`EXECUTING`) 및 독립 검수(`VERIFYING`) 실행 | `PATH` · `~/.local/bin` · `OMB_*_BIN` |
| `omb-common` | **권장** (`GATING` 필수) | `repo-status`, `verify-files`, `test-log`, `acceptance-check`, `pm-packet` | `$AGENT_MACHINERY_ROOT/common` / `OMB_COMMON_BIN` |
| `model-selector` | 선택 (Selector 및 의미 검수 호출에는 필수) | 카탈로그·readiness 기반 모델 선택 및 쿼터 폴백 | `$AGENT_MACHINERY_ROOT/model-selector` |
| `task-planner` | 선택 (`start` 계획 검증 시 사용) | `plan.json` 스키마 검증 (`PLAN_VALIDATED`) | `$AGENT_MACHINERY_ROOT/task-planner` / `OMB_TASK_PLANNER_BIN` |
| `agent-desktop` / `cua-driver` | 선택 | `gui-background` · `gui-live` 데스크톱 GUI 자동 검수 | `PATH` / `OMB_AGENT_DESKTOP_BIN`, `OMB_CUA_DRIVER_BIN` |
| `egm` 플러그인 | 선택 | `egm-docs` Goldfish 문서 감사 | `OMB_EGM_PLUGIN_ROOT` 또는 설치된 0.1.1, 0.2.0 순 |
| `jscpd` | 선택 | `code-review-deep` Finder 2 중복 코드 참고 분석 | `PATH` / `OMB_JSCPD_BIN` |

## 기본 사용법

`omb-runner`가 `PATH`에 연결되어 있으며, `--readiness`를 생략하면 `$AGENT_MACHINERY_ROOT/model-selector/.state/readiness.local.json`을 자동 사용합니다.

```sh
# 1. 계획 검증 + 모델 선택 + 병렬 읽기 전용 검수 (--authorize 없으면 PAUSED_APPROVAL 정지)
omb-runner start --plan /abs/plan.json --task-id TASK-001 --repo /abs/repo \
  --verify-role code-reviewer --verify-role code-tester --verify-role docs-auditor \
  --live-selector --authorize

# 2. 심화 코드 리뷰 + 격리 코드 테스터 + EGM 문서 감사 + 외부 GUI 핸드오프
omb-runner start --plan /abs/plan.json --task-id TASK-001 --repo /abs/repo \
  --verify-deep-code \
  --verify-code-test \
  --verify-egm-docs docs/DESIGN.md --egm-preset feature_spec \
  --verify-gui-external \
  --live-selector --authorize

# 3. 자원 격리 검수 / pm-packet 포함 실행
omb-runner start --plan /abs/plan.json --task-id TASK-001 --repo /abs/repo \
  --verify-spec /abs/verify-spec.json \
  --handoff /abs/handoff.json --selector-results /abs/selector-results.json \
  --live-selector --authorize

# 4. 승인 대기 해제 / 외부 GUI 검수 결과 제출 / 쿨다운 만료 건 재개
omb-runner approve --run-id <RUN_ID> --run-now
omb-runner approve --run-id <RUN_ID> --acceptance-plan /abs/acceptance-plan.json --acceptance-results /abs/acceptance-results.json --run-now
omb-runner resume --due

# 5. 상태·이력 조회 및 실시간 터미널 대시보드
omb-runner status --run-id <RUN_ID> --history
omb-runner list --active
omb-runner list --watch             # 또는 omb-runner watch (목록 → Enter로 상세 드릴다운, a: 진행 중만, q: 종료)
omb-runner watch --run-id <RUN_ID>  # 특정 실행의 파이프라인·시도·최신 로그 tail 실시간 추적

# 6. plan.json 없이 브랜치 전체 누적 diff 읽기 전용 통합 검수 (0.6.0)
omb-runner review --repo /abs/repo --base origin/main \
  --verify-deep-code --verify-code-test \
  --live-selector

# 7. Pre-push DONE-SHA 물리 게이트 및 git pre-push 훅 설치
omb-runner verify-push --repo /abs/repo --sha HEAD --target-ref refs/heads/main [--base-ref origin/main]
omb-runner install-hook --repo /abs/repo [--force]
```

### Experiment Manager 오프라인 평가

`experiment-manager assess --id ID --report FILE`은 지정한 JSON 보고서로 관측값을 계산합니다.

- 같은 검수 계보에서 같은 head를 여러 번 검사하면 스냅샷이 일치하는 첫 `complete` 회차를 기준으로 후속 검수를 연결하고 비교 중복을 판별합니다. 완료 기록이 없을 때만 `synth_skipped` 회차를 전임자로 쓸 수 있습니다. 이미 저장한 연결과 시도별 사용량은 유지합니다.
- Finder 비교는 전임자가 확인된 현재 Shadow 버전의 `complete` 회차만 집계합니다. Shadow를 끈 회차나 이전 Shadow 버전의 `complete` 및 `synth_skipped` 회차도 전임자가 될 수 있습니다. `plan_status`와 `version`이 모두 명시적으로 `null`이면 `disabled`로 집계하고, 키가 빠졌거나 한 값만 `null`이면 `missing_plans`를 기록합니다. 그 밖에 `version`이 양끝에 공백이 없고 비어 있지 않은 출력 가능 문자열(최대 768자)이 아니면 이전 버전으로 분류하지 않고 `measurement_gap`을 기록합니다. 관측된 측정 오류는 건수에 포함하며, 평가 버전의 `complete` 및 `synth_skipped` 회차에서 발생한 오류를 측정 가용성 판단에 반영합니다.
- Finder 내보내기의 반복 head 개수는 생성기의 Shadow 버전 하나에 적용됩니다. `selection_notes`가 생략됐거나 객체 안에 `repeated_heads` 키가 없는 경우(빈 객체·다른 키만 있는 경우 포함)와 명시된 정확한 정수 `0`은 유효한 반복 없음으로 처리합니다. 명시된 `selection_notes`가 객체가 아니거나, 명시된 `repeated_heads`가 정규화 후 허용 범위(`0`~`2147483647`)의 정확한 정수가 아니면 `measurement_gap`을 기록합니다. 보고서 전체에서 비교 키가 없거나 값이 `null`인 완료된 `ranked` 회차를 누락으로 셉니다. 측정 오류가 없고 비교가 유효한 완료 `ranked` 회차에 유효한 Shadow 버전이 없으면 평가 범위 밖에서도 `measurement_gap`을 기록합니다. 정상 비교에 여러 버전이 섞였거나, 확인된 생성기 버전의 누락 개수와 반복 개수가 다르면 `measurement_gap`을 기록합니다. 정상 비교가 없으면 반복 개수 이상으로 비교가 누락된 버전이 후보이며, 반복 개수가 양수인데 후보가 없을 때도 `measurement_gap`을 기록합니다. 평가 대상 회차의 누락은 생성기 버전이 평가 버전으로 확인되고, 반복 개수가 해당 버전의 모든 누락과 일치하며, 전임자가 확인될 때만 반복으로 처리합니다. 이 조건을 충족하지 못하면 `measurement_gap`을 기록합니다.
- `selection_notes.unresolved`는 대표 파일을 찾지 못해 AUC 표본에서 제외한 `BLOCKER`·`SHOULD_FIX`의 내보내기 전체 건수입니다. 명시된 값이 정규화 후 허용 범위(`0`~`2147483647`)의 정확한 정수이면 `observation.counts.export_unresolved`에 기록합니다. 양수이면 `unresolved_anchors`를 기록합니다. 명시된 `selection_notes`가 객체가 아니거나 `unresolved` 값이 유효하지 않으면 `measurement_gap`을 기록합니다. 이 두 경우 모두 유효 전환 수와 측정된 앵커의 AUC를 유지하며 `target_reached`를 `false`로 처리합니다. `selection_notes`나 `unresolved`가 생략됐거나 `unresolved`가 `0`이면 유효 전환이 한 건 이상일 때 목표에 도달합니다.
- Decision Ops 아카이브의 `observation.metrics.cases_per_report`는 선택된 보고서 순서대로 사례 수를 제공합니다. 완료된 보고서의 분모가 허용 범위의 양의 정수일 때만 사례 수를 기록하며 나머지 위치의 값은 `null`입니다. 보고서 간 사례가 겹칠 수 있어 합계는 제공하지 않습니다.
- Review Control은 서로 다른 관측이 같은 PR에 기록된 경우 해당 PR을 유효 표본, 적용 범위, 지연 시간 집계에서 제외합니다. PR 번호가 없거나 유효하지 않은 실관측도 집계에서 제외합니다. 이러한 실관측에서 확인된 안전 신호는 유지합니다.
- 정수 필드와 AUC 범위 검사, 보고서 지문 계산에는 입력 JSON의 정확한 십진값을 사용합니다.

## 운영 수명주기 관리

`status`, `list`, `verify-push`, `recover --dry-run`, `gc-runs --dry-run`과
인계 조회 명령 `inspect-prepush`, `inspect-timeout`, `inspect-reviewed-failure`는
실행 DB를 만들거나 스키마를 갱신하지 않습니다. 상태와 이력은 같은 시점의
기록을 읽습니다. 쓰기 가능한 DB는 인계 조회 중에도 다시 읽을 때 그 사이
확정된 변경을 확인합니다. 실행 기록이 없으면 전송을 허용하지 않습니다.

쓰기 권한 비트가 모두 꺼진 보관본은 DB와 WAL을 비공개 임시 디렉터리에
함께 복사해 읽습니다. 조회가 끝나면 사본을 정리합니다. 복사 중 원본이
바뀌면 조회를 중단합니다. `work-item`과 `harness-data`의 조회에도 적용합니다.

장기간 운영 시 좀비 런 정리, 디스크 용량 회수, 내장 범용 불변식 체크를 CLI에서 직접 수행할 수 있습니다.

### 좀비·중단 런 감지 및 회수 (`recover`)

활성 상태(`INIT`..`FIX_LOOP`)의 런은 SQLite에 `owner_pid`와 `heartbeat_at`을 기록합니다. 소유 프로세스가 비정상 종료되었거나 하트비트가 `--stale-after-sec`(기본 `300`초) 이상 갱신되지 않은 런은 대시보드(`watch`/`list`)에 `[STALLED]`로 표시되며, `recover`로 안전하게 회수할 수 있습니다.

```sh
# 중단된 런 목록만 미리 확인
omb-runner recover --dry-run

# 모든 중단 런을 CANCELLED로 전환하고 점유 리스 해제
omb-runner recover --action cancel

# 특정 런을 BLOCKED(stalled_owner_dead)로 표시
omb-runner recover --run-id <RUN_ID> --action mark-blocked
```

### 아티팩트 및 GUI 산출물 정리 (`gc-runs`)

종료된 런(`DONE`, `BLOCKED`, `FAILED`, `CANCELLED`)의 오래된 실행 디렉터리나 용량이 큰 GUI 스크린샷·녹화 파일을 정리합니다. `--gui-artifacts-only`는 종료 시점과 관계없이 현재 경로인 `reports/gui-artifacts/`와 구형 경로인 `gui-artifacts-*`를 정리합니다. 심볼릭 링크는 거부하며 `$STATE_DIR/runs/` 내부 경로만 다룹니다.

```sh
# 정리 대상과 예상 회수 용량 미리 확인
omb-runner gc-runs --older-than-days 14 --dry-run

# 14일 이상 지난 종료 런 정리 (기본적으로 reports/는 보존, 완전 삭제 시 --no-keep-reports)
omb-runner gc-runs --older-than-days 14

# 종료 런의 reports/gui-artifacts/ 및 구형 gui-artifacts-* 정리 (나머지 보고서와 로그 유지)
omb-runner gc-runs --gui-artifacts-only
```

### 내장 범용 체크 실행 (`check`)

`.omb-runner.json`의 `invariant_rules`나 로컬 터미널에서 범용 불변식 스크립트를 일관된 인터페이스로 실행합니다.

```sh
omb-runner check <name> [extra args...]
```

| 체크 이름 | 설명 |
| --- | --- |
| `findings` | `.omb/open-findings.json` 원장의 `require-match` / `forbid-match` 단언 및 해결 커밋 이력 검증. 비교 기준은 `--base`, Runner가 전달한 `OMB_DIFF_BASE`, `origin/main` 순서로 결정합니다. 병합 기준에 지적이 있으면 원장 파일 전체를 지워도 검사가 실패합니다. 지적이 없었다면 원장 누락에 `missing_ledger` 설정을 적용합니다. |
| `test-deletions` | diff에서 기존 테스트 파일·테스트 케이스 무단 삭제 감지 |
| `task-evidence` | `openspec/changes/**/tasks.md`의 체크된 항목에 대한 `<!-- evidence: file=... test=... commit=... -->` 검증 |
| `openspec-conflicts` | OpenSpec 변경 문서 간 스펙 충돌 검사 |
| `workflows` | GitHub Actions 등 워크플로우 파일 정합성 검사 |

## 저장소 불변식 프로필 (`.omb-runner.json`) 및 Pre-push 게이트 (0.5.0 / 0.6.0)

`omb-runner`는 연결된 `git worktree`를 포함해 `git rev-parse --path-format=absolute --git-common-dir` 기반으로 저장소의 정규 루트(`canonical_repo_root`, `repo_key = canonical_root.name`)를 판별합니다.

### 저장소 프로필 탐색 우선순위

1. `<repo_root>/.omb-runner.json`
2. `<canonical_root>/.omb-runner.json`
3. `<state_dir>/repo-profiles/<repo_key>.json`

심볼릭 링크는 거부되며 JSON 객체만 허용됩니다.

```json
{
  "require_clean_commit": true,
  "branch_base_ref": "origin/main",
  "require_branch_review_on_push": false,
  "review_context_files": ["docs/ARCHITECTURE.md", "docs/INVARIANTS.md", "openspec/config.yaml"],
  "companion_path_rules": [
    {
      "name": "require-openspec-on-multi-file-feature",
      "scope": "push",
      "when_paths": ["src/**", "tools/**"],
      "require_any_paths": ["openspec/changes/**", "openspec/specs/**"],
      "min_changed_files": 4,
      "message": "멀티 파일 기능 변경에는 OpenSpec 문서가 동반되어야 합니다."
    }
  ],
  "invariant_rules": [
    {
      "name": "schema-check",
      "scope": "both",
      "when_paths": ["src/**", "schemas/*.json"],
      "commands": ["python3 -B -m unittest discover -s test -v"]
    },
    {
      "name": "gating-only-lint",
      "scope": "gating",
      "when_paths": ["src/**"],
      "commands": ["./scripts/lint.sh"]
    },
    {
      "name": "push-only-release-check",
      "scope": "push",
      "when_paths": ["VERSION", "src/**"],
      "commands": ["./scripts/verify-release.sh"],
      "timeout_sec": 300
    }
  ]
}
```

- **`branch_base_ref` / `require_branch_review_on_push` (0.6.0)**:
  - `branch_base_ref`(예: `"origin/main"`)를 설정하면 `omb-runner review`의 기본 diff 기준 및 `verify-push`의 브랜치 변경 경로 합집합(`merge-base..HEAD`) 기준으로 사용됩니다. 마지막 커밋이 작더라도 브랜치 앞선 커밋에서 건드린 경로의 `push` 불변식과 동반 경로 규칙을 놓치지 않습니다.
  - `require_branch_review_on_push: true`를 켜면, `merge-base != HEAD`인 브랜치를 푸시할 때 `HEAD` 기준 clean 워킹트리에서 `merge-base..HEAD` 전체를 대상으로 `code-review-deep`가 통과한 `DONE` 실행이 있어야 `verify-push`를 통과합니다(단일 슬라이스 커밋 리뷰만으로는 차단되며 `omb-runner review` 안내를 반환).
  - 관리형 푸시는 동일 저장소의 검수 완료 기록에서 PR 기준 SHA와 푸시할 SHA가 모두 일치하는지 확인합니다. 검수 실행 ID와 두 SHA를 푸시 계획에 기록하고 전송 직전에 다시 확인합니다.
- Node 프로젝트에서 `npm test` 불변식은 `pretest`와 `posttest` 훅을 그대로 실행합니다. `package.json`의 단일 `node --test` 또는 Vitest 명령을 인식하면 npm의 기본 출력에서 `test` 단계만 분리해 실제 통과 수를 확인합니다. 단계 제목을 숨기거나 시험을 전부 건너뛰면 결과가 미확인으로 남습니다.
- **`companion_path_rules` (0.6.0)**: `scope`는 `"both"`(기본값), `"gating"`, `"push"` 중 하나입니다. `when_paths`에 일치하는 변경 파일이 `min_changed_files`(기본 1)개 이상일 때 `require_any_paths` 또는 `require_all_paths`에 일치하는 동반 파일(예: OpenSpec 변경 문서, 마이그레이션 스키마 등)이 없으면 `GATING` 또는 `verify-push`에서 기계적으로 차단합니다.
  - 변경 증거는 Git 비교와 작업 트리 상태에서 얻은 원래 경로를 사용합니다. 경로 앞뒤 공백을 유지하며, 계획의 `write_paths`에만 있는 파일은 변경 수와 충족 근거에서 제외합니다.
- **`review_context_files`**: `repo_root` 내부의 일반 파일(심볼릭 링크·`..` 탈출 차단)을 발췌해 `code-review-deep`의 Finder 1, Finder 2, Synthesizer 프롬프트에 권위 있는 `저장소 설계·운영 불변식(review_context)` 블록으로 주입합니다.
- **`invariant_rules`**: `scope`는 `"both"`(기본값), `"gating"`, `"push"` 중 하나이며, `"enforcement": "warn" | "block"`(기본 `"block"`)으로 단계적 도입이 가능합니다. 선택적 `"timeout_sec"`(양의 정수, 미지정 시 `OMB_RUNNER_GATE_TIMEOUT_SEC`/기본 600초 유지)로 규칙별 타임아웃을 재정의할 수 있습니다.
  - 각 실행 결과(`invariant_results` / `gate_summary.checks.repo_invariants`)에는 `duration_sec`과 `timeout_sec`가 기록되며, 명령이 `timeout_sec`의 65%를 초과해 통과한 경우 비차단 `OMB_WARNING`을 `stderr`와 `warnings`(`reason: "slow_invariant"`)에 기록해 병목을 조기 노출합니다.
  - `unittest`, `vitest`, `node --test`로 감지한 명령은 종료 코드가 0이어도 공통 로그 검사 결과를 `test_log`에 기록합니다. 전체 건너뛰기처럼 실행을 확인할 수 없는 결과는 `GATING`과 `verify-push`에서 규칙의 `enforcement`에 따라 차단하거나 경고합니다.
  - `GATING` 단계에서는 `scope`가 `"gating"` 또는 `"both"`이고 변경 경로(`git diff --name-only <review_base_sha|base_sha>` + `repo_status` 변경 + `task.write_paths`)가 `when_paths` POSIX glob과 일치하는 규칙을 실행하며, 실패 시 `repo_invariants` 게이트 실패로 차단합니다.
  - `verify-push` 단계에서는 `scope`가 `"push"` 또는 `"both"`인 일치 규칙을 대상 커밋의 임시 detached `git worktree`에서 실행하고 종료 시 worktree를 항상 정리합니다.
- **`gui_test`** (선택): 프로젝트별 통합 GUI 검수 기본값(`backend`: `"auto"|"cua"|"agent-desktop"`, `artifact_path`, `build_cmd`, `launch_cmd`, `acceptance_plan_path`, `isolated_env`, `resources`)을 선언합니다. `artifact_path`/`acceptance_plan_path`는 저장소 상대 경로(`..` 금지)로 검증됩니다.

> **실전 프로필 참고 예시**: 대규모 저장소에서 `warn` → `block` 단계적 불변식 롤아웃, `.omb/open-findings.json` 원장, OpenSpec 작업 근거 감사를 조합한 전체 예시는 [`profiles/lagrangian.example.json`](profiles/lagrangian.example.json)과 [`profiles/lagrangian.example.md`](profiles/lagrangian.example.md)를 참고하세요.

### 단계별 검수 정책

저장소 프로필의 `verification_policy`로 단계별 테스트와 독립 검수를 지정합니다.
`start`의 기본 단계는 `slice`이고, `review`의 기본 단계는 `pr`입니다.
정책이 없는 저장소에서도 독립 검수 전에 작업의 `verification` 명령과 변경 경로에
해당하는 gating 불변식을 실행합니다. 필수 검사에 실패하면 해당 후보의 검수 모델
호출을 건너뛰고 gate 결과에 실패 로그를 남깁니다. 경고 규칙만 실패하거나 적용할
검사가 없으면 요청한 독립 검수를 진행합니다. 작업 트리에 쓰기 권한이 있는 검수나 GUI 빌드 뒤에는 최종 게이트가 현재 작업
트리에서 검사를 다시 실행합니다.

```sh
omb-runner start --repo "$repo" --plan "$plan" --task-id "$task" --stage slice --preview-policy
omb-runner review --repo "$repo" --base origin/main --stage pr --preview-policy
# --preview-policy는 DB 연결과 admission 락을 만들지 않아 상태 디렉터리를 변경하지 않습니다.
omb-runner review --repo "$repo" --base origin/main --stage pr
```

미리보기는 선택된 변경 경로, 규칙, 테스트 명령, 검수 프로필을 JSON으로 출력합니다.
`start` 미리보기에는 계획의 쓰기 경로 아래에 새 파일을 추가할 때 적용될 수 있는 규칙도
포함됩니다. 같은 검수 역할에 서로 다른 명세가 적용될 수 있으면 해당 역할을
`deferred_verifier_roles`에 표시하고 테스트 명령은 미리보기에 유지합니다.
워커 완료 후 실제 변경을 기준으로 다시 분류하며, 그때도 명세가 충돌하면 검증을 중단합니다. 디렉터리 글롭은
끝에 `/`를 붙여 그 아래 경로에 적용할 수 있습니다. 필수 테스트와 해당 저장소의 gating
불변식을 먼저 실행합니다. 검수가 실패한 경우 로그와 종료 코드가 실행 기록에 남습니다.
검수 명세를 명시적으로
추가할 수 있으며 실제 변경에 적용되는 동일 역할의 정책 명세와 충돌하면 오류를 반환합니다.

[단계별 예제 프로필](profiles/agent-machinery-staged.example.json)은 일반 슬라이스에는
자동 검사만 적용하고, 상태 저장·재시도·push 경계를 변경할 때만 독립 테스트를
추가합니다. 기존 프로필에 합쳐 사용합니다. 테스트 명령에서 `OMB_DIFF_BASE`로
검수 기준 SHA를 참조할 수 있습니다. 병합 후보의 모든 변경 경로가
`documentation_paths`와 일치하면 `documentation_test_commands`를 사용할 수
있습니다. CLI 계약이나 실행 예제가 포함된 문서는 경로 예외를 좁게 잡습니다.
#### 이 저장소의 PR 전체 시험

`pr` 단계의 `runner integration` 규칙은 `OMB_DIFF_BASE`가 가리키는 기준 커밋에서
[`parallel_unittest.py`](scripts/parallel_unittest.py)를 읽습니다. 깨끗한 후보의 동일한
커밋을 두 임시 사본에 체크아웃하고 HOME과 임시 디렉터리를 분리합니다. 두 작업자가
`runner/test` 전체에서 수집한 시험의 순서와 중복 횟수, 사용자 정의 묶음의 범위를
먼저 대조합니다. 서로 다르면 시험을 시작하지 않습니다. 표준 묶음은 모듈별 예상
시간으로 배정합니다. 같은 모듈이 반복되면 그 사이의 모듈까지 한 작업자에 배정합니다.

사용자 정의 `TestSuite` 또는 `BaseTestSuite`가 있으면 첫 작업자가 이미 수집한
전체 묶음을 원래 순서로 실행합니다. 각 객체가 수집된 횟수만큼 호출됐는지 확인하고
클래스나 모듈 준비 단계의 생략은 영향을 받은 시험에만 적용합니다. 작업자가 종료된
뒤에도 파이프의 마지막 출력까지 읽으며 5초 안에 닫히지 않으면 미완료로 처리합니다.
전체 로그 한도는 마지막 요약까지 포함해 16MiB입니다. `unittest-test-skips`는
한 시험을 통째로 생략한 횟수이며, 같은 시험의 정리 단계에서 다시 생략해도 한 번만
셉니다. 전체 이벤트 수는 unittest 요약의 `skipped`에 남습니다.

기준 커밋이나 그 안의 실행기가 없으면 기존 직렬 시험을 사용합니다. 실행기가 있고
미커밋 변경이 있으면 현재 작업 트리에서 같은 호출 횟수 검사를 적용해 직렬 실행합니다.
실행이 시작된 후에는 다른 경로로 재시도하지 않습니다. 단언 실패는 종료 코드 1,
수집 오류·호출 누락·전체 생략·출력 한도 초과는 종료 코드 2입니다. 두 작업자는
상위 명령의 프로세스 그룹과 시간 제한을 공유합니다.
이 설정은 검수기 동시성, GitHub Actions, `merge`의 Docker 시험을 변경하지 않습니다.

파일럿에서 검수 역할별 모델 선택은 model-selector에 위임합니다.
검수 명세의 `selection`에는 `required_tools`와 `allowed_tiers`를 지정합니다.
병합 deep review에는 동일한 형식의 `merge_review_selection`을 사용합니다.
Selector는 역할과 가용성, 허용 등급, 도구를 확인하고 [분야별 배정표](../model-selector/docs/MODEL_CANDIDATES.md)에 따라 후보를 정렬합니다.
작업의 `routing_intent`가 검수에도 전달됩니다. 단독 검수에서는 `--routing-intent math`처럼
분야를 지정하거나 `--plan`과 `--task-id`로 작업을 연결할 수 있습니다. 분야가 없으면
Selector가 `--goal` 또는 계획에 적힌 작업 목표에서 분야를 추론합니다. 자동 생성된 파일 목록은
추론에 쓰지 않습니다. 보호된 병합 후보는 기준 커밋의 정책을 따르며 분야 재지정을 허용하지 않습니다.

기본 카탈로그에서 고정 프로필이나 별도 제약이 없는 일반 검수, 격리 테스트 및 EGM은
Tier 2·3을 사용하고, 심층 코드 리뷰는 Tier 3을 사용합니다. 저장소에서 명시한
`selection`은 재시도에도 그대로 유지합니다. 후보가 소진되면 대기하거나 차단합니다.
`status --history`의 `verifier_selections`에는 후보 순서가, 실행 이력에는 실제 호출한
프로필이 기록됩니다.

| 단계 | 기본 배정 |
| --- | --- |
| 일반 테스트 및 문서 감사 | Ember |
| 격리 테스트 및 일반 코드 리뷰 | DeepSeek Eco |
| EGM 이해도·스타일 | Ember |
| EGM 전체 방향·구조 | Neon |
| EGM 설계 | Sol |
| EGM 구현 준비·코드 대조 | DeepSeek Eco, 수학은 Sol |
| 심층 코드 리뷰의 정확성·회귀 / 설계·중복 | Finder 1은 Sol, Finder 2는 Neon |
| EGM 및 심층 코드 리뷰 종합 판정 | 기본 Sol, 분석·GUI는 Neon |

수학 작업의 테스트와 일반 검수는 Sol을 우선합니다. 구현자를 아는 경우 일반 검수와
종합 판정에는 다른 모델 계열을 우선합니다. 각 Finder와 EGM 렌즈는 독립적인
컨텍스트에서 실행합니다. 두 Finder가 모두 지적과 미검증 항목 없이 통과하고
diff가 잘리지 않았을 때만 심층 코드 리뷰의 종합 호출을 생략할 수 있습니다.

EGM 검수 명세의 `lens_profiles`로 렌즈와 종합 검수의 모델을 지정할 수 있습니다. `selection`을 함께 지정하면 고정하지 않은 단계만 Selector에 위임합니다. 역할 전체를 고정하는 `profile`과 `selection`은 함께 쓸 수 없습니다.
`selection`을 명시하면 고정 렌즈도 해당 역할의 후보 목록에 속하고 허용 등급과 필수 도구 조건을 충족해야 합니다.
카탈로그가 자동으로 추가한 기본 `selection`은 고정하지 않은 단계에만 적용됩니다.
고정 렌즈의 로컬 가용성, 모델 일치 여부와 쿼터는 두 경우 모두 확인합니다.
아래 명세에서 `comprehension`과 `synth`는 역할의 기본 프로필을 사용합니다.

```json
{
  "role": "docs-auditor",
  "strategy": "egm-docs",
  "profile": "opencode-deepseek-eco",
  "target_files": ["docs/design.md"],
  "lenses": ["comprehension", "codebase-details"],
  "lens_profiles": {"codebase-details": "codex-sol-62"}
}
```

OpenCode의 `codebase-details` 렌즈는 기본 CLI 마감에 도달하면 부모 세션의 마지막 대기 상태를 확인합니다.
검수 대상 SHA가 일치하고 근거와 파일 위치가 포함된 Blocker 또는 Major 지적을 담은 최종 `fail`
판정이 있고 필수 하위 작업 지정이 없으면, 이를 로그에 먼저 저장한 뒤 독립 CLI 프로세스 그룹을 종료합니다.
`codebase_required_jobs`에 필수 하위 작업의 설명을 문자열 배열로 지정할 수 있습니다.
정상 종료 시에도 OpenCode의 상위 세션을 메모리로 내보내 지정한 하위 작업이 최종 보고 전에 성공했는지 확인합니다. 세션을 내보낼 수 없거나 완료 근거가 없으면 해당 검수를 통과시키지 않습니다.
그 작업을 실제로 시작했고 마감 시 기다리고 있으면 최대 120초를 한 번 추가합니다.
마감까지 판정을 확정하지 못하면 기존 지적을 보존하고 검수를 `unverified`로 기록합니다.
정상 종료 후에도 필수 하위 작업의 완료는 부모 세션 export에서 각 작업의 완료 알림이
최종 부모 응답보다 앞서고, 부모 세션의 성공한 도구 호출에서 기록한 하위 세션 ID 및
`description`과 일치할 때 인정합니다. Runner는 보고서 스키마, 메시지 ID, 필수 작업의
시작 기록, `checked_sha`를 먼저 확인한 뒤 세션을 export합니다. 이 조건을 충족하지 않거나
export에서 완료 근거를 확인할 수 없으면 `invalid_output`과
`egm_required_jobs_unverified`를 반환합니다.

OpenCode JSONL 워커 응답과 검수 보고서는 부모 세션에서 메시지 ID가 일치하는
`step_finish`의 `stop` 이벤트가 있어야 완료로 처리합니다. 응답에 속한 원본 JSONL
레코드의 합은 16 MiB까지 허용합니다. 응답 텍스트는 조각을 모두 합친 뒤 평가하며,
잘렸거나 잘못 감싼 오류·보고서(`is_error`/`status: "error"` 오류 봉투, 닫히지 않은
JSON, 객체가 든 비최상위 배열 래퍼)는 정상 보고서로 승격하지 않습니다. 거부되었거나
다른 메시지로 교체된 메시지 ID의 이력은 같은 단계의 무관한 `step_finish`나 지연된
조각으로 지워지지 않고, 다음 부모 `step_start`부터 새 단계로 재개합니다. 이미
성공적으로 완료된 메시지 ID만 같은 단계에서 다시 사용할 수 있습니다. 교체 이력이
16 MiB 예산을 초과하면 다음 부모 `step_start`부터 완료 판정을 재개합니다. 로그
중간을 건너뛴 초과 경로에서 부모 세션이 확인되지 않으면 꼬리 이벤트만으로 부모를
확정하거나 하위 세션의 결과·429를 부모 진단으로 귀속하지 않으며, 확인된 부모의
완료·세션·quota 신호는 보존합니다. 일반 레코드와 초과 레코드 검증은 같은 JSON 문법·
정수 자릿수·중첩·깨진 레코드 한도를 적용합니다.

`codebase-details`는 검수 SHA에서 문서가 인용한 경로를 찾아 `reports/egm/document_references.json`에 저장합니다.
모델을 호출하기 전에 문서에 인용된 식별자를 검색하고, 구현·테스트 후보의 위치와 발췌를 같은 파일에 저장합니다.
후보 위치는 검수 프롬프트에도 포함됩니다. `start`나 `review`에 `--live-egm`을 명시하면 이 렌즈만 Gemini Decisions로 문서·코드·테스트 발췌를 보내 검수 순서를 추천받습니다.
저장소 프로필의 `egm_30min_review_paths`에 일치하는 대상 문서가 있으면
`codebase-details`에 30분 상한을 적용합니다. 진행 중인 검수는 15분에 stderr 로그로
`egm_midpoint`를 남기고 선택 하위 검수도 상한까지 기다립니다. Lagrangian 프로필에는
Flow Drawer 변경 문서와 정식 명세 경로가 등록돼 있습니다.

하위 검수는 좁은 범위와 파일·줄 번호를 포함한 결과를 요청하고, 완료 알림으로 회수합니다.
OpenCode가 근거를 갖춘 최종 실패 판정을 내고 선택 하위 검수만 기다리면 runner는 판정을 저장한 뒤
프로세스 그룹을 종료하고 대기 중이던 범위를 미검증 항목에 기록합니다.
검색어를 지정하면 해당 요구사항의 문서 줄과 구현·테스트 후보의 파일, 줄 번호, 발췌를 함께 조회할 수 있습니다.
이 검색을 켜고 끄는 비교 실험에는 검수 명세의 `codebase_search`를 사용합니다. 기본값은 `true`입니다.

```sh
omb-runner egm-search --repo /path/to/repo --revision COMMIT_SHA \
  --document docs/design.md --line 42 --term 'keydown' --term 'NumpadAdd' --path-prefix tools
```

`--line`과 검색 인자를 생략하면 하나 이상의 `--document`에 인용된 경로를 조회합니다. 여러 후보가 일치하거나
경로를 확인할 수 없는 경우 JSON에 그 상태가 표시됩니다.

#### 보호된 `main` 병합 후보

검수 정책을 바꾸는 PR은 [참조 커밋을 사용한 대조 실험](MERGE_COMPARISON.md)을 검수자에게 별도로 전달할 수 있습니다. 후보 자체의 필수 검사는 기준 커밋이 지정합니다.

저장소가 신뢰하는 CI에서 정확한 기준 SHA와 깨끗하게 체크아웃한 후보 SHA를 넘깁니다.
GitHub merge queue를 쓰는 경우 `merge_group.checks_requested` 이벤트의
`merge_group.base_sha`와 `merge_group.head_sha`입니다.

```sh
omb-runner --state-dir "$trusted_state_dir" review --repo "$candidate_checkout" \
  --stage merge --base "$base_sha" --candidate-sha "$candidate_sha"
```

runner는 기준 커밋의 `.omb-runner.json`을 읽고 그 프로필을 실행에 고정합니다.
JSON 결과의 `state`가 `DONE`이고 `gate_summary.passed`가 true이며 `merge_candidate`의 두 SHA가 현재 이벤트와
일치할 때 CI가 해당 후보의 필수 검사를 성공으로 게시합니다. Runner는 완료 기록의 기준·후보·정책·검수
버전, 필수 역할과 시험 근거, 최종 `gate_summary`와 `checks`를 다시 확인하며 손상된 완료 기록은 수정하지
않고 review와 resume에서 거부합니다. 대조 자료를 선택한 검수는 판정 확정 직전에도 자료를 재검증하고,
일시적으로 자료 확인만 실패한 차단은 원본 기록과 ID를 보존한 채 복원된 동일 자료를 다시 검증한 후속
검수 하나로 이어집니다. 확정 지적·변조·다른 사유의 차단은 우회하지 않습니다. 자세한 계약은
[대조 실험 문서](MERGE_COMPARISON.md)를 참고합니다. GitHub에서는 보호된
워크플로 또는 지정된 GitHub App이 검사 결과를 게시하도록 설정합니다. 같은 저장소와
상태 DB에서 동일 기준·후보·정책·검수 범위의 요청은 하나의 실행을 공유합니다. 진행 중,
일시 정지, 사전 검사 차단 상태도 재사용합니다. 진행 중인 중복 요청은 비성공 상태를
반환하므로 기존 실행 결과를 기다려 게시합니다.

검수자는 후보 변경과 담당 검증 근거를 확인합니다. 해당 실행의 최종 게이트 판정, 상태 게시,
PR 병합은 검수 후에 이뤄집니다. 검수 중단 후 프롬프트 범위가 바뀌면 이전 범위에서 저장된
결과는 새 범위로 다시 검수합니다. 재개가 중단되면 이전 Finder의 차단 결함과 후보 SHA·파일별
근거 결함, 종합 검수에서 발견한 구체적 차단 결함과 실제 검증 누락 항목을 보고서와 결과에 보존합니다.
이전 프롬프트에 의존하는 판정과 후속 단계 완료 여부만 요구한 미검증 항목은 새 검수의 근거로 사용하지 않습니다.
이전 실행의 상태 게시나 PR 병합 완료만 요구한 지적은 일시적인 diff 수집 실패 후의 재시도를
막지 않습니다. 게시·병합 로직의 구체적 결함은 보존합니다.
각 GUI 역할은 자체 결과 파일과 캡처를 기록하며 캡처는 후보 SHA와 검수 범위에 결속됩니다.
라이브 GUI 검수는 현재 범위의 백그라운드 사례와 해당 결과 파일을 재사용하고, GUI 디자인
검수도 현재 후보와 범위에 결속된 캡처만 재사용합니다. 같은 범위의 필수 백그라운드 역할에 제품 실패가 남아
있으면 다른 백그라운드 역할이 통과해도 라이브 검수를 생략합니다.

병합 GUI 검증 계획의 지문은 후보 체크아웃 경로를 읽지 않고 검증기가 소비하는 신뢰
정책 커밋의 Git blob과 상한으로 계산합니다. `review` 재사용은 저장소·기준·후보·검증
설정뿐 아니라 실제로 소비한 계획과 카탈로그, 미추적 파일 권한 비트까지 동일한 비교
규칙으로 확인하고, 승인 중 검수 계획을 교체하면 이전 계획에 결속된 GUI 결과와 캐시를
무효화해 다시 검증합니다. 반면 일반 `start`는 실행 직전 현재 카탈로그로 작업자
적격성을 다시 확인하므로 검수 재사용용 카탈로그 변경 차단을 적용하지 않습니다.
카탈로그 지문이 없는 구버전 병합 완료 기록은 감사 이력으로 보존하면서 같은 후보의
새 검수를 결정적 후속 실행 ID로 발급합니다. 병합 검수에 `--run-id`를 명시하면 해당
ID를 사용하고, 생략하면 기존처럼 동일 요청이 하나의 결정적 실행을 공유합니다.

### 변경 범위별 병합 시험 근거

이 저장소에서는 실험 관리 코드, CLI, 등록부, 입력 자료 또는 관련 시험이 바뀌면
`test_experiment*.py`를 추가로 실행합니다. 평가기와 어댑터 또는 해당 기능의 시험이 바뀌면
기준 커밋의 `runner/scripts/assessment_unittest.py`도 후보 CLI에 실행합니다.
기준과 후보 중 한 트리라도 `experiments/assessment.py`를 포함하면 CLI 진입점이나 등록부만
바뀌어도 두 시험을 모두 실행합니다. 도입 전의 목록·상태 조회에는 실험 단위 시험만 적용합니다.
전임자 스냅샷, 첫 검토일과 결정 기한, 비교 버전과 반복 횟수, 등록부 버전 생략을 각각 검사합니다.
두 명령 모두 고정된 Python 이미지에서 후보를 읽기 전용으로 열고, 네트워크를 끄고, 임시 파일만
격리된 메모리 파일 시스템에 씁니다. 실행 전에 해당 이미지를 로컬에 준비해야 합니다.

병합 정책에서 `--label omb-runner.unittest=이름`으로 지정한 Docker 명령은
표준 unittest 상세 출력과 단일 종료 요약을 남겨야 합니다. 이름에는 영문 소문자와 숫자,
밑줄, 하이픈을 씁니다. Runner는 `gate_summary.checks.merge_tests`에 기준·브랜치·후보
SHA, 정책과 계획의 해시, 이미지, 명령과 로그의 해시, 시험 이름과 건수를 기록합니다.
재개와 결과 재사용 시 원본 로그를 다시 읽고 요약과 바이트 해시를 대조합니다.
미완료 시험은 검수·수리나 상태 게시 없이 차단합니다. 시험을 시작하지 못한 기록만 있고
다른 결함이 없으면 같은 후보와 정책의 새 검수가 별도 ID로 시험부터 시작합니다.
기존 실행, 로그와 차단 사유는 보존합니다. 검수자는 전달된 요약과 전체 시험 목록을 확인합니다. 필수 항목이 누락됐거나 범위가 불명확하면
`unverified_items`에 기록합니다. 필수 근거를 확인한 뒤 추가로 시도한 탐색에서만 생긴 제약은
`evidence`의 별도 항목에 `EXPLORATORY:`를 붙이며 변경 파일 검토 근거로 셀 수 없습니다.

시험이 정상 종료해 단언 실패가 확인되면 모델 호출 전에 실패를 반환합니다.
시작 실패, 잘린 로그, 실행 오류, 건너뛴 시험이나 변경된 근거가 있으면 판정을 보류합니다.
검수 재개와 판정 재사용 시에도 원본 로그가 필요합니다.

### 병합 검사 배포

CI 배포에는 신뢰된 runner와 모델 카탈로그, 후보 코드의 테스트를 위한 격리 환경,
결과 게시 권한을 가진 별도 CI 구성 요소가 필요합니다. 후보가 실행하는 테스트
프로세스의 환경에서는 모델 자격 증명과 검사 게시 토큰에 접근할 수 없어야 합니다.
runner 프로세스와 후보 테스트가 호스트의 자격 증명을 공유하는 일반 환경에서
이 명령을 필수 검사로 배포하는 구성은 피합니다.

파일럿에서는 기준 브랜치에 정책 파일을 먼저 반영하고, 서버 측 필수 검사가
성공·실패를 올바르게 게시하는 것을 확인합니다. 이후 일반 브랜치 push의 누적
deep review를 줄이려면 해당 저장소의 `require_branch_review_on_push`를 끕니다.
일반 push의 `verify-push`와 GitHub의 병합 정책은 각각 실행됩니다.

#### GitHub PR 검토와 수정 (`deliver`)

이 저장소에서는 소유자를 등록하고 게시 전에 실행 세대와 수리 예산을 확인합니다.
[병합 검수와 게시 소유권](DELIVERY.md)에 담당 세션 연결, 별도 실행 허용,
승인 범위, 중단된 전송 확인 및 원본을 보존하는 인수 절차를 정리했습니다.
다른 저장소에서 소유자 옵션을 생략하면 기존 로컬 절차를 사용합니다.

GitHub에 로그인한 저장소 소유자가 같은 저장소에 작성한 열린 PR만 지원합니다.
초안은 제외합니다. `--repo`는 저장소 최상위 디렉터리이며 `origin`에는 인증 정보를
넣지 않습니다. `--preview-policy`는 PR과 Git 객체를 읽어 기준 커밋의 정책을
표시합니다. 검토 실행이나 상태 게시를 시작하지 않습니다.

```sh
omb-runner --state-dir "$trusted_state_dir" deliver --pr "$pr" --repo "$repo" --preview-policy
omb-runner --state-dir "$trusted_state_dir" deliver --pr "$pr" --repo "$repo" \
  --owner-session "$session" --no-fix --max-base-resyncs 0 --authorize
```

- `$session`에는 담당 세션의 고유 ID를 넣습니다. 관리형 실행을 재개하거나 승인할 때도
  `--owner-session "$session"`을 전달합니다. [소유권과 중단 복구](DELIVERY.md)를 참고하세요.
- 위 예는 브랜치를 수정하지 않고 병합 후보를 검수해 `omb-runner/merge`를 게시합니다.
  기준 브랜치 동기화가 필요하면 차단합니다. `--no-fix`와 `--max-retries 0`은 수정 횟수만
  제한합니다. 쿼터 대기, 대체 실행, 실제 요금의 상한은 보장하지 않습니다.
- `--authorize` 없이 실행하거나 `--dry-run`을 지정하면 승인 대기합니다. 동일 DB에 같은
  PR의 진행·대기 실행이 있으면 해당 ID를 먼저 확인합니다. `resume --run-id ID` 또는
  `approve --run-id ID --run-now`에 **같은 상태 디렉터리와 DB**를 지정합니다.
  `--no-publish-status`는 게시를 생략합니다. GitHub 병합 API는 PR head만 고정합니다.
  기존 로컬 절차에서 `--auto-merge squash|merge|rebase`를 요청하면 상태 게시 후
  `auto_merge_base_binding_unavailable`로 차단합니다. 소유자를 등록한 실행은
  [병합 조건](DELIVERY.md#병합-조건)을 다시 확인합니다.
  [GitHub 병합 API](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request)
- 수정을 허용하면 기준 브랜치를 PR 브랜치로 병합할 수 있습니다. 검수 실패 시
  `FIX_LOOP`가 `branch-rw`에서 수리합니다. 소유자를 등록하면 `DELIVER_PREPUSH`에서,
  기존 로컬 실행은 `DELIVER_PUSH`에서 변경 승인, slice·pr 검사 명령,
  동반 경로와 불변식, 실제 HEAD 및 원격 대상을 확인한 뒤 일반 push합니다.
  자동 수리로 Runner, Model Selector, Task Planner, common-tools, runner-observer-mcp,
  `.github/`, 게이트 설정 또는 보호 명세가 바뀌면 지문과 SHA를 확인해 승인합니다.
  최초 PR에 포함된 경로도 수리 시 다시 확인합니다. push 전 검사, 병합 사전 검사, 불변식 검사와
  Code Tester의 재실행은 독립 Git checkout을 읽기 전용으로 마운트한 네트워크 없는 Docker
  컨테이너에서 실행합니다. 기존 고정 이미지 사전 검사는 단일 컨테이너에서 실행합니다.
  기준 동기화는 로컬 병합 직후 체크포인트를 남기고 재개 시 push 전 검사를 다시 수행합니다.
  push 응답이 유실되면 원격 브랜치와 PR을 대조합니다. `push_uncertain`이면 현재 원격
  head와 대상 커밋을 확인한 후 같은 실행의 재개를 승인합니다.
  설계와 OpenSpec 계약은 검토와 게시 모두 기준 커밋에서 읽고 후보의 문서 수정은 diff로 검사합니다.
  검토·게시 단계는 새 후보에 대해 처음부터 진행합니다. 수정 재시도 기본값은 2회입니다.
- 기준 커밋, PR head, 병합 후보 부모와 트리, 검수 증거가 일치하면 검증한 GitHub
  병합 후보 SHA에 상태를 게시하고 같은 SHA에서 상태를 다시 확인합니다. GitHub가
  후보 상태를 적용하지 않으면 차단합니다.
  [GitHub 필수 상태 검사](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks#conflicts-between-head-commit-and-test-merge-commit)
  Deep Review의 `BLOCKER` 또는 `SHOULD_FIX` 지적은 실패로 기록합니다.
  `publication_uncertain`이면 GitHub 상태와 병합 여부를 먼저 확인합니다. 게시 승인을
  재개하면 현재 후보와 증거를 다시 확인하고 같은 실행의 최신 상태가 이미 있으면 건너뜁니다.
  이전 병합 요청으로 PR이 닫혔다면 같은 PR, 게시 증거, 병합 커밋의 트리와 계보를
  확인한 후 병합 SHA를 기록합니다.
  `DONE`과 `gate_summary.passed`, `deliver_publication`의 SHA, 게시 및 병합 여부를 따로 확인합니다.
- 신뢰한 실행기, 카탈로그, 상태 디렉터리는 후보 checkout 밖에 둡니다. 인증 Git 전송은
  `deliver/objects`에서만 합니다. 검증·수정 checkout은 각각 별도 Git 설정과 인덱스를
  사용합니다. GitHub 환경 변수를 제거하고 `gh` 설정 경로를 격리합니다. 같은 OS 사용자로
  실행하는 코드는 홈 디렉터리나 키체인에 접근할 수 있으므로 후보 테스트는 격리 환경에서
  실행해야 합니다. 종료 시 깨끗한 등록 checkout만 정리합니다. `deliver/ID/branch-rw`에
  미게시 커밋이나 변경이 남았다면 보존 여부를 확인한 뒤 정리합니다.

Deliver 검사를 실행하는 호스트에서는 승인된 Runner 릴리스의 Dockerfile로 Python·Ruby
이미지를 미리 준비합니다. 빌드에는 고정된 기본 이미지와 날짜가 지정된 Debian 패키지
아카이브를 사용합니다. 아래 명령은 Dockerfile만 빌드에 전달합니다.
[Debian 패키지 스냅샷](https://snapshot.debian.org/)

```sh
docker build --tag omb-runner-deliver-prepush:20261201 - \
  < runner/scripts/Dockerfile.deliver-prepush
```

오프라인 호스트에는 같은 플랫폼에서 빌드한 이미지를 `docker save`와 `docker load`로
옮깁니다. 일반 검사에서는 이 로컬 이미지를 사용합니다. 기존 고정 이미지 사전 검사는
기준 정책이 지정한 다이제스트를 사용합니다. 필요한 이미지나 격리 실행이 실패하면
검사가 실패합니다.
[Docker 이미지 가져오기 정책](https://docs.docker.com/reference/cli/docker/container/run/#pull)

#### 반복 작업 개선 제안 (`evolve`)

종료한 실행에서 반복 명령의 연산 종류, 검수 결함 분류, 수리 시 등급 상승을 로컬에
집계합니다. `evolve status`는 제안을 갱신하며, `--mirror-db FILE`을 명시한 경우에만
읽기 전용 미러도 사용합니다. 중복 실행을 제거합니다. `total_wasted_tokens`는 보고된
재시도 입출력 토큰의 하한입니다. 누락이 있어도 합계가 0일 수 있습니다.

```sh
omb-runner evolve status --surface common-tools
omb-runner evolve propose --proposal-id "$id" --target-repo "$repo"
omb-runner evolve apply --proposal-id "$id" --target-repo "$repo" --authorize
```

`evolution/ID/`의 계획과 예시를 먼저 확인합니다. `ready` 제안만 새로 승인할 수 있으며
승인한 작업은 `omb-evolve/…` 브랜치와 고유 worktree에서 일반 `start` 절차를 거칩니다.
진행 중인 실행은 ID로 재개합니다. `delivered`는 그 작업이 `DONE`에 도달했음을 뜻합니다.
원격 게시와 정책 적용은 별도입니다. 제안을 기각하려면 `evolve dismiss --proposal-id ID
--reason REASON`을 사용합니다.

#### GUI 인수가 필요한 병합 후보

기준 커밋의 `verification_policy.stages.merge.rules`에 해당 작업의 경로와 필수 역할을
등록합니다. 아래는 한 작업에만 적용하는 예입니다. 실제 UI 소스 경로도 포함해야
작업 문서가 없는 변경을 검사할 수 있습니다.

```json
{
  "name": "reader-acceptance",
  "when_paths": ["ui/reader/**", "openspec/changes/reader/**"],
  "verifiers": [{
    "role": "dogfood-eater", "strategy": "gui-external", "required": true,
    "acceptance_plan_path": "acceptance/reader.json"
  }]
}
```

`gui-external`, `gui-background`, `gui-live` 필수 역할마다 기준 커밋의 검수 계획을
읽습니다. 역할에 경로가 없으면 기준 프로필의 `gui_test.acceptance_plan_path`를 씁니다.
계획은 `omb-common acceptance-check` 형식이며 필수 화면 조작 또는 시각 검수 사례가
있어야 합니다. 내장 GUI 역할은 기존 실행 검사도 거칩니다. 디자인 의견이나 코드·문서
리뷰, 작업 카드의 상태, 후보가 제출한 계획, push 경고는 인수 증빙을 대신할 수 없습니다.

일반 프로필이 없는 저장소는 기준 커밋에 `.omb-runner-merge.json`을 두면 됩니다.
이 파일은 병합에만 적용됩니다. 정책 도입 전에는 신뢰된 운영자가
`$trusted_state_dir/merge-policies/<base_sha>.json`에 `repository`(공유 Git 루트의
절대 경로)와 `policy_commit`(검토한 정책 커밋 전체 SHA)을 등록할 수 있습니다.
이미 기준 커밋에 정책이 있으면 등록으로 덮어쓸 수 없습니다. 기준이 바뀌면 등록은 만료됩니다.

**별도 Runner 검수**를 사용하는 Lagrangian은 위 `gui-external` 역할에
검수 프로필을 기준 정책에 고정합니다. 아래는 `"runner_gui_profile": "agy-neon-high"`를
지정한 예입니다. 이 경우 서명 키를 사용하지 않습니다.
신뢰된 운영 환경에서 기준 정책의 계획을 추출하고 후보 빌드의 실제 엔진 파일을 지정합니다.
후보 코드와 테스트에서 운영 DB, 검수 기록, 등록 디렉터리를 수정할 수 없도록 격리합니다.
검수 프로필과 카탈로그, GUI 도구는 검수 담당자가 관리합니다.

```sh
git -C "$checkout" show "$policy_commit:.github/acceptance/paged-reader.json" > "$plan"
omb-runner --state-dir "$trusted_state_dir" review --repo "$checkout" --base "$base_sha" \
  --run-id "$review_id" --verify-gui-background --gui-backend cua \
  --profile agy-neon-high --acceptance-plan "$plan" --gui-artifact-path "$engine"
```

실제 제공 중인 엔진과 빌드 해시가 일치하는지 확인한 뒤 검수 담당자가
`$trusted_state_dir/merge-gui/<candidate_sha>/dogfood-eater/`에 `artifact-id`(신뢰된
빌드의 `sha256:<digest>`)와 `source-run-id`(독립 검수 실행 ID)를 등록합니다.
동일 DB로 병합 검사를 실행합니다. SHA와 저장소, 프로필, 실행 결과, 조작·관찰 기록,
캡처와 결과 파일의 해시, 필수 사례 계약을 확인합니다. 과거 실행에 해당 기록이 없으면
새 검수가 필요합니다. 운영 디렉터리 쓰기 권한은 신뢰 경계이므로 임의의 후보가
제출한 실행 ID를 자동 등록하지 않습니다.

Deliver는 `--repo`로 지정한 대상 저장소의 정규 루트로 별도 Runner 검수를 확인합니다.
게시 환경에서는 후보 GUI를 빌드하거나 실행하지 않습니다. 필수 GUI 역할은 독립 증빙을
사용하며 선택적 GUI 역할은 미검증으로 기록합니다.

**외부 서명 검수**는 `runner_gui_profile`이 없는 경우에 사용합니다.
신뢰된 CI는 후보가 읽고 쓸 수 없는 별도 `$trusted_state_dir/merge-gui`에 다음을 준비합니다.

- `allowed_signers`에는 독립 검수자의 OpenSSH 공개 키를 등록합니다. principal은 역할명입니다.
- `<candidate_sha>/<role>/artifact-id`에는 CI가 해당 후보로 만든 실제 대상 빌드의
  `sha256:<64자리 소문자 hex>`를 기록합니다.
- 같은 디렉터리의 `results.json`은 해당 SHA와 빌드로 바인딩한 계획에 대한
  acceptance 결과입니다. 각 필수 사례에 계약 해시, 관찰 결과와 증빙 참조가 필요합니다.
  최상위에 `base_sha`, `revision`(병합 후보 SHA), `target_surface`, `artifact_id`,
   `verdict: "pass"`, `evidence_verified: true`를 넣습니다. 미검증 항목이 없어야 합니다.
   `gui-design`은 필수 시각 사례와 `strategy: "gui-design"`, 적용한 스킬 이름별
   SHA-256 맵 `design_skill_sha256`를 서명한 별도 디자인 검수를 요구합니다.
- 독립 검수자가 실제 증빙을 확인한 뒤 격리된 서명 환경에서
  `ssh-keygen -Y sign -f "$reviewer_key" -n omb-merge-gui results.json`으로 만든
  `results.json.sig`를 함께 전달합니다. Runner는 서명과 계약 일치를 검사합니다.
  증빙 원본의 진위 확인은 서명자가 담당합니다. 개인 키는 Runner에 두지 않습니다.
  `artifact-id`는 1 KiB, `results.json`은 2 MiB, 서명 파일은 64 KiB까지 읽습니다.

누락·실패·불일치 시 `BLOCKED`와 `gate_summary.failures`의 `merge_gui` 사유를 확인하고
증빙을 보완한 뒤 같은 병합 명령을 다시 실행합니다. 결과 재사용 전에도 증빙을 확인합니다.
후보 SHA가 바뀌면 새 검수가 필요합니다. `gate_summary.checks.merge_gui`의 역할별
통과는 해당 후보의 필수 검사 하나를 충족하며 최종 병합 승인은 별도로 진행합니다.
일반 push와 PR 단계는 이 증빙을 요구하지 않습니다.

#### Lagrangian GitHub GUI 필수 검사

`runner/bin/omb-lagrangian-gui-gate`는 GitHub의 `main` 대상 PR에 대해 GUI 인수만
판정합니다. [보호 규칙](https://github.com/kimpossible-TY/Lagrangian/rules/29406721)은
최신 기준 브랜치, PR 및 `omb-runner/gui-acceptance` 성공을 요구합니다. 배포 소스
목록에서 참조하는 커밋을 보존하도록 merge commit만 허용합니다. 예외 사용자는 없습니다.
이 검사는 코드 리뷰나 최종 병합 승인을 부여하지 않습니다.

`com.omb.lagrangian-gui` LaunchAgent가 로그인 중 120초마다 초안이 아닌
열린 PR을 확인합니다. 검사 결과가 없으면 GitHub에서 병합을 기다립니다. Mac이 잠들거나
`gh` 인증, 인터넷, 개발 디스크를 사용할 수 없을 때 새 결과가 지연될 수 있습니다.
인증된 운영자만 GitHub 상태 쓰기 권한과 로컬 운영 상태의 쓰기 권한을 갖도록 관리합니다.
GitHub의 필수 검사 출처는 특정 GitHub App에 고정되어 있지 않습니다.

```sh
launchctl print "gui/$(id -u)/com.omb.lagrangian-gui"
python3 -IB runner/bin/omb-lagrangian-gui-gate --pr "$number"
```

위 조회는 Git 객체를 가져오고 결과를 출력합니다. PR의 코드를 체크아웃하거나 실행하지
않습니다. 출력의 `candidate`는 GitHub 테스트 병합 SHA입니다. GUI가 필요한 경우 해당
SHA에 독립 검수와 빌드 등록을 완료합니다. GUI 실행은 이 게시기가 시작하지 않습니다.
`--publish`를 붙이면 현재 기준과 양쪽 부모 및 동일 트리를 확인하고 GitHub 테스트 병합
커밋과 PR head 양쪽에 결과를 게시합니다. 변경된 SHA에 이전 증빙을 복사하지 않습니다.
로그는 `~/Library/Logs/omb-lagrangian-gui{,.err}.log`에 기록됩니다.
LaunchAgent를 다시 설치할 때는 `runner/launchd/com.omb.lagrangian-gui.plist.template`
의 `__HOME__`을 실제 홈 경로로 치환해 사용합니다.

#### `agent_machinery` 파일럿

이 개인 소유 저장소에서는 준비 완료한 소유자의 동일 저장소 PR을 GitHub의
테스트 병합 커밋으로 검사합니다. 기존 작업 담당 에이전트가 깨끗한 최신 `main`
체크아웃에서 다음 명령을 실행합니다.

```sh
runner/bin/omb-github-merge-gate PR_NUMBER
```

게시기는 `deliver --no-fix`와 동일한 검증·게시 경로를 사용합니다. PR의 머리 SHA와
최신 `main`이 GitHub 병합 후보의 양쪽 부모인지 확인하고 단계와 정책 증거가 일치하면
`omb-runner/merge` 상태를 게시합니다.
PR이 최신 `main`을 포함하고 머리 SHA의 트리가 검증한 병합 후보와 동일해야 합니다.
`omb-runner/merge`는 테스트 병합 후보 SHA에만 게시합니다. `deliver_publication.status_scope`는
`merge_candidate_only`이며 `published_shas`에는 확인한 후보 하나만 들어갑니다. 기준이 바뀌면
PR 머리 SHA가 같아도 새 후보를 검증합니다. Draft PR과 일반 push는 이 검사를 시작하지 않습니다.
이 파일럿은 최신 기준을 강제하고 테스트 병합 커밋의 상태를 인정하는 ruleset을 전제로 합니다.
`DONE`은 게시 완료를 뜻하며 GitHub의 병합 허용 여부는 별도로 확인합니다. PR 머리 SHA에
별도 상태를 요구하는 환경에서는 게시 결과를 복사하지 않고 병합을 중단합니다.

코드 후보의 게이트 회귀 테스트는 OrbStack 또는 Docker의 로컬 데몬에서 네트워크 없이
실행합니다. 후보 소스를 읽기 전용으로 마운트하고 컨테이너에 GitHub·모델 자격
증명을 전달하지 않습니다. 파일럿의 필수 테스트 모음은 병합 정책, 브랜치 검수,
할당량과 실행 상태, EGM 라우팅을 포함합니다. Task Planner 및 GUI 환경에 의존하는
전체 개발 테스트는 별도 환경에서 실행할 수 있습니다. Docker 데몬, 고정 Python
이미지, 저장소 소유자의 `gh` 인증과 사용 가능한 모델 프로필이 실행에 필요합니다.

##### Linux VM에서 공식 병합 검수 실행

깨끗한 최신 `main`에서 소유자가 다음 명령으로 테스트와 코드 검수(두 Finder 및 종합 판정)를
전용 Linux x86_64 VM에 위임할 수 있습니다. 첫 명령은 실제 검수 비용이 발생하며 게시를
생략합니다. 같은 후보로 두 번째 명령을 실행하면 runner가 기존 실행과 증거의 유효성을
다시 확인합니다.

```sh
runner/bin/omb-vm-merge-gate PR_NUMBER --host review-vm
runner/bin/omb-vm-merge-gate PR_NUMBER --host review-vm --publish --owner-session "$session"
```

`review-vm`은 운영자가 호스트 키를 확인해 등록한 신뢰된 SSH 별칭입니다. 필요하면
`--ssh-config PATH`로 별도 설정을 지정합니다. Python 3.11+, Git, 정책의 Docker 이미지와
모델 CLI가 필요합니다. VM에는 병합·상태 게시 권한을 부여하지 마세요. 이 경로는
공개 저장소를 읽으며 Mac의 인증 파일을 복사하지 않습니다. VM 홈의
`.local/state/omb-merge-review`에 실행 기록과 슬롯을 공유하고, 기존
`~/Developer/agent_machinery/model-selector/.state`가 있으면 그곳의 readiness를 사용합니다.
VM의 기존 host.env 한도와 메모리 보호를 유지합니다. VM 실행에서는 각 슬롯 대기와
명령에 설정한 제한 시간을 적용합니다. 전체가 한 시간을 넘어도 진행 중인 runner를
강제 종료하지 않습니다. 연결 손실은 SSH keepalive로 감지합니다.

Mac이 최신 후보, 정책, 계획과 필수 역할별 결과를 대조합니다. GUI를 포함하는 계획은
기존 로컬 게이트에서 처리하세요. SSH가 끊기면 같은 호스트에서 같은 명령으로 확인하고
중복 기동하지 마세요. VM은 후보별로 trusted와 checkout 디렉터리를 보존합니다.
쿼터 재개 시각 이후 같은 명령을 실행하면 원래 작업 경로와 실행 ID로 재개합니다.
실행 중이거나 미확정인 작업은 게시하지 않습니다.
게시 응답이 끊기면 Mac의 `~/.local/state/omb-merge-publisher/<후보 SHA>.publication`과
GitHub 양쪽 SHA의 상태를 먼저 대조하세요. 중복 게시 방지를 위해 자동 재전송하지
않습니다. 실패 게시가 확인되면 같은 후보의 다른 검증된 실행이 성공했을 때만 갱신합니다. 기본적으로 최종 병합은 별도로 Mac에서 수행합니다.

같은 Mac에서 여러 PR을 검수하면서 통과한 순서로 병합하려면 각 명령에
`--publish --merge`를 명시합니다. 로컬 게시 잠금 안에서 두 SHA의 필수 상태와 PR URL,
최신 main과 병합 후보를 다시 확인하고 PR 머리 SHA를 지정해 GitHub에 병합을 요청합니다.
명령은 GitHub가 최신 main 반영과 필수 상태를 강제하는 활성 ruleset을 확인하고
예외 권한이 없을 때만 병합을 요청합니다. 다른 PR이 먼저 병합되면 변경된 후보는 중단됩니다. 최신 main을 반영한 후 재검수하세요.
응답이 끊긴 경우 `<후보 SHA>.merging`과 실제 GitHub 병합 결과를 대조하세요.
VM은 게시나 병합을 요청하지 않습니다.

##### 신규 코딩 배정

```sh
runner/bin/omb-vm-merge-gate --host review-vm --plan PLAN.json --task-id TASK
runner/bin/omb-vm-merge-gate --host review-vm --plan PLAN.json --task-id TASK --authorize
```

첫 명령은 배정 위치만 출력하고 종료 코드 11을 반환합니다. 승인하면 일반 작업은
VM으로 계획 전체를 전송합니다. 공개 agent_machinery의 깨끗한 최신 main과 외부 계획
파일을 사용하세요. VM에는 task-planner와 모델 CLI가 필요합니다. `--live-selector`를
추가하면 필요한 경우 외부 모델 선택을 요청합니다. GUI, macOS, Xcode 등 작업 문구에서
감지한 Mac 전용 작업과 `--local` 작업은 설치된 로컬 omb-runner로 실행합니다.
문구만으로 분류하므로 미리보기를 확인하세요. 연결 실패 시 다른 장비로 자동 재배정하지 않습니다.

VM은 `~/.local/state/omb-coding` 아래에 계획 ID와 작업 ID별로 별도 checkout을 만들고
slice 정책과 clean commit을 요구합니다. 결과 커밋은 VM에 보존하며 자동 push하지 않습니다.
같은 명령을 재실행하면 기존 실행을 조회하고 쿼터 대기 기한이 지난 경우에만 재개합니다.
429로 멈춘 코딩은 실제 HEAD와 인덱스, 추적된 변경과 무시되지 않은 신규 파일을
기록합니다. 이 기록과 대조한 뒤 재개하고, 완료된 작업의 커밋과 작업 디렉터리도
다시 확인합니다. 계획이나 기준 SHA가 바뀌면 먼저 기존 실행과 작업물을 확인하세요. 새 작업에는 새 ID를 사용합니다.

##### VM 공용 실행 한도

VM 검수기는 Linux에서 `OMB_VM_CAPACITY=1`을 설정합니다. 같은 계정의 참여 프로세스는
`~/.local/state/omb-capacity/capacity.sqlite3`에서 실행 슬롯과 모델 CLI 자리를 각각 예약합니다.
`host.env`의 동일한 상한을 사용하세요. `OMB_MAX_CONCURRENT_RUNS`는 진행 중인 실행 수를,
`OMB_MAX_PARALLEL_VERIFIERS`는 중첩된 Finder와 렌즈를 포함한 동시 모델 CLI 수를 제한합니다.
기존 VM의 `~/Developer/agent_machinery/runner/state`가 있으면 실행 슬롯 잠금을 공유해
유휴 종료 타이머가 진행 중인 실행을 감지하도록 합니다. 검수와 코딩 기록은 분리됩니다.
공유 풀을 사용하지 않는 기존 프로세스의 모델 호출이나 모델 내부 HTTP 요청은 세지 않습니다.

MemAvailable에서 기존 보호선과 진행 중인 예약량을 빼고 실행당 512 MiB, CLI당 기본
1536 MiB 또는 최근 관측한 RSS 피크의 120% 중 큰 값을 요구합니다. CLI 예약은 기존
RSS 상한 이내입니다. 여유가 부족하면 진행 중인 작업은 유지하고 신규 배정을 보류합니다.
각 배정의 30분 대기 한도에는 VM의 기존 파일 잠금과 직렬 공급자 잠금 대기도 포함됩니다.
대기 만료 시 시작 전 실행은 60초 뒤 재개할 수 있고 CLI는 일시 오류를 반환합니다.
독립 검수의 다른 결과는 기존 불완전 보고서에 보존합니다. 부모가 종료돼도 CLI 그룹의
작업이 살아 있으면 해당 예약을 유지합니다. 자식 테스트는 운영 풀에서 격리합니다.
검수자가 적은 실행에 먼저 배정하며
60초 이상 기다린 요청은 도착 순서로 우선합니다.

429를 받으면 쿼터 그룹별 재시도 시각을 공유하고, 이후 한 자리부터 재개합니다.
최소 120초의 안정 구간과 연속 성공 4건마다 한 자리씩 복구합니다. 직렬화된 그룹은
기존 한 자리를 유지합니다. Mac의 기본 로컬 실행과 기존 메모리 보호는 유지됩니다.

신규 코딩과 검수는 같은 VM 풀에서 경쟁합니다. 대기 중인 검수를 신규 코딩보다 먼저
시작하며, 모델 자리는 현재 배정 수가 적은 실행부터 채웁니다. 동률이면 최근 모델 사용
시간을 신규 코딩 15, 검수 40, 수정 20, 재검수 15, 병합 검수 10의 상대 가중치로 나눈
값이 작은 작업이 먼저입니다. 진행 중인 호출당 30초를 더하고 과거 사용량은 5분마다
절반으로 줄입니다. 대기자가 없는 작업에 자리를 비워 두지 않습니다. Mac의 독립적인
로컬 호출은 이 VM 풀에 포함되지 않습니다.

##### Runner CI의 최종 후보 확인

이 저장소의 모든 일반 PR은 변경 경로와 관계없이
GitHub 테스트 병합 커밋에서 `unittest (ubuntu-latest)`를 한 번 실행합니다. `main` push에는
Runner CI 실행을 예약하지 않습니다.

게시기는 양쪽에 같은 PR URL을 넣어 GitHub 테스트 병합 SHA에 먼저, PR 머리 SHA에
다음으로 `omb-runner/merge` 상태를 게시합니다. GitHub는 `status` 이벤트에 기본 브랜치
`main`의 워크플로를 사용합니다. 동일 저장소에서 `main`을 대상으로 한 소유자의 초안이
아닌 PR을 대상으로 합니다. 정확한 PR 머리 SHA에 기록된 최신 `omb-runner/merge` 상태가
`kimpossible-TY`의 성공이고, 상태 ID와 PR URL이 이벤트와 일치할 때 두 OS의 테스트를
시작합니다. 열린 PR은 현재 테스트 병합 후보의 최신 상태도 성공인지, 최신 `main`과 PR
머리 SHA가 후보의 양쪽 부모인지 확인합니다. 이벤트가 늦게 도착하면
GitHub의 병합 기록에 남은 최종 PR 머리 SHA와 병합 시각을 확인합니다. 병합 시점까지
게시된 성공이면 PR 브랜치가 삭제되거나 `merge_commit_sha`가 바뀐 뒤에도 실행합니다.
두 테스트는 실행 이름 `runner-test final head <SHA>`에 표시된 전체 머리 SHA를
체크아웃합니다.

이 저장소의 GitHub 필수 검사는 GitHub Actions의 `unittest (ubuntu-latest)`입니다.
Runner를 통한 병합에는 게시 상태와 두 운영체제의 최종 검증도 필요합니다.
먼저 `--auto-merge` 없이 `deliver`를 실행합니다. 관리형 실행은 [최종 병합 절차](DELIVERY.md#중단된-검수-인수와-최종-병합)의
`merge-verified`에 현재 기준·머리·시험 병합 SHA 세 개를 모두 지정합니다.

직접 확인할 때는 후보와 머리에 게시된 최신 성공 상태 ID 및 PR URL을 게시 기록과 대조하세요.
머리 상태 게시 이후 시작한 `status` 실행 중 현재 머리 SHA가 제목에 있고
`head_sha`가 현재 `main`인 최신 실행을 찾습니다. 게시자와 실행 주체가 저장소 소유자이고,
같은 시도의 `candidate`, `unittest (ubuntu-latest)`, `unittest (macos-latest)`가 모두
현재 기준 SHA에서 성공했는지 확인합니다. 병합 전에 SHA 세 개나 상태 ID가 바뀌면
새 후보의 검수 및 게시 결과를 확인하세요.

워크플로를 도입하는 첫 PR은 병합 전의 `main`에 새 `status` 트리거가 없으므로, 일반 PR의
Ubuntu 결과를 확인하고 Linux와 macOS에서 현재 PR 머리 SHA를 각각 체크아웃해 아래 명령을
Python 3.11로 실행합니다. 두 환경이 통과하고 기존 병합 게이트가 성공한 뒤 첫 PR을
병합합니다. 이후 후보부터 `main`의 새 워크플로가 상태 게시를 받아 두 OS를 실행합니다.

```sh
cd runner
PYTHONPATH=src OMB_TASK_PLANNER_BIN="$PWD/test/fixtures/task-planner" \
  python3 -B -m unittest discover -s test
```

### 보호 명세 변경 승인 승계

기본 `approve`는 해당 SHA에만 유효합니다. 이미 발급된 영수증, 승인 메모, 후보 저장소의 파일로는 승계할 수 없습니다. 후속 후보에도 허용할 명세 변경이라면 최초 `spec_change_requires_approval` 대기 중에 운영자가 다음과 같이 범위를 지정합니다.

```sh
omb-runner approve --run-id ORIGINAL --allow-spec-successors --run-now
omb-runner revoke-spec-successors --run-id ORIGINAL --reason "승계 허용 철회"
```

두 번째 명령은 승계만 철회할 때 별도로 실행합니다. 원본 승인과 SHA는 유지됩니다. 승인 이벤트와 함께 저장한 범위는 같은 canonical 저장소와 하나의 동일한 등록 작업 항목에만 적용됩니다. 원본과 후속 실행 모두 `--work-item-id` 또는 Planner 연결을 사용합니다. Runner DB와 외부 프로필, 기준 ref는 운영자가 관리하고 후보의 쓰기 권한 밖에 둡니다.

- 원본은 clean 상태에서 직접 승인 후 `DONE`이어야 합니다. 각 실행의 기록된 검토 기준(없으면 실행 기준)이 기준 트리의 `.omb-runner.json` 또는 외부 프로필에 지정된 `branch_base_ref`와 후보의 유일한 merge-base여야 합니다.
- 보호 패턴과 기준 ref가 같아야 합니다. 보호 경로의 변경 전후 경로, mode, 전체 Git 객체 ID와 부재 여부를 비교합니다. 신규 파일만으로 승인을 요구하지는 않지만 승계 비교에는 추가와 삭제도 포함합니다.
- `status`의 `gate_summary.checks.protected_spec_paths.decision`은 당시 판정을 `direct`, `inherited`, `requires_approval`로 표시합니다. 승계 시 `source`에 원본 run, 승인 이벤트 번호, 양쪽 기준과 후보 SHA가 남습니다. `verify-push`는 이 출처를 다시 검증합니다. 철회 또는 원본 증거 정리 이후에는 새 승인이 필요합니다.
- GUI 증빙, 코드 검수, 병합 승인은 승계 대상에서 제외됩니다. 각 후보는 별도 검증을 거칩니다.

### `verify-push` 및 `install-hook`

- **`omb-runner verify-push --repo <PATH> [--sha <SHA>] [--target-ref <REF>] [--base-ref <REF>]`**: 대상 커밋이 동일 `canonical_repo_root`(연결된 worktree 포함)의 clean `DONE` 실행(`current_sha == resolved_sha`)으로 검증되었는지 확인하고, `branch_base_ref`/`--base-ref` 기반 전체 브랜치 변경 경로 합집합에 대해 `require_branch_review_on_push`, `companion_path_rules`(`push`/`both`), `invariant_rules`(`push`/`both`)를 검증합니다. `BLOCKED`/미완료 SHA, 작업 트리에 미커밋 변경이 남은 실행, `DONE` 이후 rebase된 미검증 SHA, 또는 불변식/동반 경로/브랜치 리뷰 누락 시 `status="blocked"`로 종료 코드 `1`을 반환합니다.
  - 일반 코딩과 검수 모두 완료 당시 `gate_summary.checks.repo_status`에 `dirty=false`와 요청한 커밋의 `head`가 기록되어야 합니다. 변경을 나중에 되돌려도 이전 실행이 해당 커밋의 검증 근거가 되지는 않습니다. 같은 SHA에 조건을 만족하는 다른 완료 기록이 있으면 그 기록을 사용합니다. 상태나 SHA 근거가 누락된 경우 깨끗한 커밋에서 검수를 다시 실행하세요.
- **`omb-runner install-hook --repo <PATH> [--force]`** 명령은 `<git-common-dir>/hooks/pre-push`에 관리형 훅을 설치합니다. 훅은 `git push` 시 삭제하는 ref를 제외하고 각 `local_sha`에 대해 `verify-push`를 실행합니다. 기존 비관리 훅을 덮어쓰려면 `--force`가 필요합니다. 심볼릭 링크는 거부합니다.
- Git이 `core.hooksPath`로 다른 경로를 사용하면 `--force`를 줘도 `install-hook`은 종료 코드 2로 중단합니다. `init`은 프로필을 생성하고 훅을 `skipped`로 표시합니다. `init --dry-run`으로 먼저 확인할 수 있습니다. 기존 훅을 관리하는 저장소에서는 `--no-hook`으로 프로필을 만들고 현재 훅에서 `verify-push`를 호출할 수 있습니다.

## 특화 검수 전략 (`VERIFYING` 0.4.0)

`--verify-spec`의 `strategy` 또는 CLI 단축 플래그로 다음 전략을 실행하며, 산출물은 `$STATE_DIR/runs/<run_id>/reports/`에 저장됩니다.

심층 코드 리뷰·격리 테스트·EGM 문서 검수는 각 역할의 원본을 `reports/snapshots/` 아래에 따로 보관합니다. 전략별 공용 경로에는 기본 역할(각각 `code-reviewer`, `code-tester`, `docs-auditor`)이 기록하고, 기본 역할이 없으면 선언 순서상 해당 전략의 첫 역할이 기록합니다.

- **`code-review-deep` (`--verify-deep-code`)**: fresh-context 병렬 Finder 2개(`finder1` 정확성·회귀, `finder2` 재사용·설계 + 선택적 참고용 `jscpd`)를 독립 실행한 뒤 부모 `synthesizer`가 중복 제거·최종 판정합니다. 결과를 `reports/code-review-deep.md`(`review_status=complete|incomplete`)에 기록하며, Finder/Synthesizer 누락 시 `pass` 처리하지 않습니다(`unverified` → 실패/차단).
- **`code-test-isolated` (`--verify-code-test`, 선택적 `--test-cmd`, `--copy-ignored-path`)**: 임시 `git worktree`에 현재 작업 상태(미커밋 변경 및 `--copy-ignored-path`/`copy_ignored_paths`로 지정한 사전 빌드 바이너리 포함)를 복제한 뒤 fresh-context 테스터 CLI로 사용자 기대 결과·경계·회귀 테스트를 `test/**`/`tests/**` 아래에 작성·실행합니다. 실행 전후 SHA-256 스냅샷으로 **제품 소스 및 복사된 바이너리 무변경을 물리적으로 강제**하고(`tester_modified_product_source` 시 즉시 `unverified` 실격), `omb-runner`가 테스트 명령을 독립 재실행(`unittest`/`vitest`/`node --test`는 `omb-common test-log`로 0건·전부 skip·잘림 차단)합니다. 결과는 `reports/code-test-report.md`와 `git apply` 가능한 `reports/code-tester-tests.patch`(새 패치가 없는 재시도 시 이전 패치 제거)로 보존하고 worktree는 항상 정리해 본 저장소를 오염시키지 않습니다.
- **`egm-docs` (`--verify-egm-docs <REL_PATH>`, `--egm-preset light|feature_spec|implementation|full`)**: `OMB_EGM_PLUGIN_ROOT` 지정 경로에서 공식 페르소나와 표준을 읽습니다. 미지정 시 `~/.codex/plugins/cache/openai-curated-remote/egm/` 아래 0.1.1, 0.2.0 순으로 탐색합니다. 해당 파일을 로드해 stateless Goldfish 렌즈로 병렬 감사하고 `reports/comprehension_report.md`, `reports/goldfish_review_report.md`를 생성합니다. `comprehension` 렌즈는 문서 표준·보조 컨텍스트·목표를 엄격히 격리하며, 렌즈 실패 시 1회 재시도 후 `not run`이면 `verdict="unverified"`로 기록합니다.
- **`gui-background` (`--verify-gui-background`, `--gui-backend auto|cua|agent-desktop`, `--gui-artifact-path`, `--gui-build-cmd`, `--gui-launch-cmd`)**: 사용자 화면·포커스·커서를 방해하지 않는 1차 백그라운드 자동 GUI 검수입니다. `auto` 백엔드는 독립 `CuaDriver.app`(`cua-driver`, `agent_display` 가상 디스플레이·비활성 `launch_app`·`delivery_mode="background"`)을 우선 사용하고, 미설치/권한 미충족 시 `agent-desktop` 기본 headless(semantic AX) 모드로 자동 폴백합니다. 런별 `PATH` 정책+감사 shim이 `--headed`/`focus-window`/`bring_to_front`/`delivery_mode="foreground"` 호출을 물리 차단하고 모든 호출을 `logs/gui-*-attempt-*.audit.jsonl`에 기록합니다. 사후에 저장소 SHA-256 무변경, 실제 GUI 호출 1건 이상(코드만 읽고 허위 통과 차단), 스크린샷 증거 존재/비어있지 않음, `omb-common acceptance-check`를 결정론적으로 검증합니다.
- **`gui-live` (`--verify-gui-live`, `--authorize-live-gui`)**: `agent-desktop --headed` 기반 2차 실화면 GUI 검수입니다. `res:os:foreground-focus` SQLite 리스를 자동 강제해 동시 화면 충돌을 방지하고, `--authorize-live-gui` 미지정 시 `reports/gui-live-handoff.json`을 작성한 뒤 `PAUSED_APPROVAL`(`pause_reason="awaiting_live_gui_authorization"`)로 정지합니다. `gui-background`와 함께 구성하면 (1) 백그라운드에서 모든 필수 case가 통과하면 실화면 점유 없이 자동 스킵(`skipped_all_passed_in_background`), (2) 백그라운드에서 제품 결함(`failed`)이 발견되면 즉시 `FIX_LOOP`/차단으로 전환(`skipped_background_failed`), (3) 백그라운드에서 `blocked`/`unverified`(예: `requires_headed_live_screen`)로 보류된 case만 이어서 실행해 `reports/acceptance-results.json`으로 병합 검증합니다.
- **`gui-design` (`--verify-gui-design`, `--gui-design-skill <NAME_OR_PATH>`)**: UI/UX·시각·모션 변경 시 선택적으로 여는 디자인 감리 게이트입니다. 프로젝트 `.agents/skills/` 또는 `agent_skills/`에서 요청된 디자인 스킬(`apple-design`, `web-design-guidelines`, `transitions-dev` 등)의 `SKILL.md` 원문과 SHA-256을 읽어 프롬프트에 직접 주입하고, 앞선 `gui-background`/`gui-live`가 `reports/gui-artifacts/`에 캡처한 스크린샷을 재사용(필요 시 백그라운드 추가 캡처)해 `BLOCKER`/`SHOULD_FIX`/`NIT`를 분리 판정합니다. 결과를 `reports/gui-design-review.md`에 기록하며, 스킬 누락·저장소 변조·시각 증거 없음(코드만 읽고 통과 주장)은 fail-closed 차단합니다.
- **`gui-external` (`--verify-gui-external`)**: `reports/gui-handoff.json`을 작성하고 `PAUSED_APPROVAL`(`pause_reason="awaiting_external_gui_verification"`)로 정지합니다. 외부 `Dogfood Eater` 검수 후 `omb-runner approve --run-id <RUN_ID> --acceptance-plan <PLAN> --acceptance-results <RESULTS> --run-now`로 결과를 제출하면 `current_sha` 일치 및 `omb-common acceptance-check`를 검증해 `DONE` 또는 수정 루프로 진행합니다.

## 자원 스로틀링 및 동시 실행 제어

Runner는 호스트별 기본값을 `~/.config/omb-runner/host.env`에서 읽습니다.
`OMB_HOST_ENV_FILE`로 경로를 지정할 수 있으며, 심볼릭 링크는 허용하지 않습니다.
프로세스 환경 변수가 파일 값보다 우선합니다. `OMB_IGNORE_HOST_ENV=1`로 파일을 무시할 수 있습니다.
`host.env`에서 허용하는 키는 아래 표의 튜닝 키 12개뿐입니다(`HOST_ENV_KEYS`).
경로·바이너리 설정(`OMB_RUNNER_STATE_DIR`, `OMB_RUNNER_DB`, `OMB_PYTHON_BIN`, `OMB_CODEX_BIN`, `OMB_EGM_PLUGIN_ROOT` 등)은
파일에서 읽지 않으며 반드시 프로세스 환경 변수로만 지정해야 합니다.
CLI와 검증 명령은 각각 자신이 시작한 프로세스 그룹의 작업이 끝날 때까지 기다립니다.
제한 시간을 넘기면 해당 그룹에 종료 신호를 보낸 뒤, 종료되지 않은 프로세스를 강제로 중단합니다.

메모리가 제한된 환경(예: 16~24 GB 통합 메모리)에서 여러 `omb-runner` 프로세스와 내부 병렬 검수 CLI가 동시에 기동해 메모리 압박·스왑 폭주를 일으키는 것을 방지하기 위해, 기본값은 **단일 슬롯 직렬화(single-slot serialization)**로 동작합니다.

| 환경변수 | 기본값 | 허용 범위 | 설명 |
| --- | --- | --- | --- |
| `OMB_RUNNER_CLI_TIMEOUT_SEC` | `900` | 양의 정수 | 작업자와 검수자 CLI 호출별 기본 제한 시간(초) |
| `OMB_RUNNER_GATE_TIMEOUT_SEC` | `600` | 양의 정수 | 검증 명령별 기본 제한 시간(초) |
| `OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB` | `3072` | 양의 정수 | Linux에서 사용 가능한 메모리가 이 값(MiB) 미만이면 메모리 압박 방지 기능이 CLI 실행을 보류합니다. |
| `OMB_MAX_CONCURRENT_RUNS` | `1` | 양의 정수 (`>= 1`) | `<state_dir>/locks/run-slot-{idx}.lock` OS `flock` 슬롯 락(`O_NOFOLLOW`, `0o600`)으로 전역 동시 실행 런 수를 제한합니다. 기본값 `1`에서는 `run-slot-0.lock` 블로킹 `LOCK_EX`로 모든 활성 런을 순차 직렬화하며, `2` 이상에서는 슬롯별 non-blocking 획득 + 짧은 backoff 대기를 사용합니다. 이미 종료·일시정지 상태(`DONE`, `BLOCKED`, `FAILED`, `CANCELLED`, `PAUSED_*`)인 런은 슬롯 락을 기다리지 않고 즉시 요약을 반환합니다. |
| `OMB_MAX_PARALLEL_VERIFIERS` | `1` | 양의 정수 (`>= 1`) | 단일 런 내부의 표준 읽기 전용 검수자, `code-review-deep` Finder(`finder1`/`finder2`), `egm-docs` Goldfish 렌즈의 `ThreadPoolExecutor` 동시 워커 상한입니다. 기본값 `1`에서는 순차 실행되며, 메모리 여유가 충분할 때 `2` 또는 `3` 등으로 병렬 실행을 opt-in 할 수 있습니다. |
| `OMB_SUBPROCESS_NICE` | `10` | 정수 `0..20` | `cli_runner.run_cli()`가 스폰하는 CLI 서브프로세스를 `/usr/bin/nice -n <값>`으로 감싸 낮은 CPU 우선순위로 실행해 대화형 작업 응답성을 보호합니다(`cwd`/`stdin`/`env`/`start_new_session=True` 및 타임아웃 프로세스 그룹 종료 유지). `0`으로 설정하면 `nice` 래핑을 비활성화하고 명령을 직접 실행합니다. |
| `OMB_RUNNER_GUI_TIMEOUT_SEC` | `900` | 양의 정수 | GUI 검증 호출별 기본 제한 시간(초) |
| `OMB_SERIALIZED_QUOTA_GROUPS` | `aws-bedrock,opengateway` | 쉼표 구분 목록 | 쿼터 그룹별 직렬 실행 대상 목록 |
| `OMB_MAX_TIMEOUT_FALLBACKS` | `2` | 정수 (`>= 0`) | CLI 타임아웃 시 대체 실행 허용 횟수 |
| `OMB_PR_REVIEW_BUDGET_SEC` | `0` | 정수 (`>= 0`) | PR 리뷰 예산(초), `0`이면 무제한 |
| `OMB_MAX_SUBPROCESS_RSS_MB` | `2560` | 정수 `0..1048576` | 서브프로세스 그룹 RSS 상한(MiB), `0`이면 무제한 |
| `OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE` | `1` | boolean (`1`/`0`, `true`/`false`, `yes`/`no`, `on`/`off`) | 호스트 메모리 압박이 치명 수준이면 CLI 스폰을 보류할지 여부 |

잘못된 형식이나 허용 범위를 벗어난 값은 시작 시 즉시 `ValueError`를 발생시킵니다.

## Readiness 운영자 시드 (초기 1회 및 프로필 추가 시)

`catalog.local.json`의 기본값은 `"unknown"`이므로 사용할 프로필은 운영자가 명시적으로 등록합니다.

```sh
cd "$AGENT_MACHINERY_ROOT/model-selector"
PYTHONPATH=src python3 -B -m model_selector.cli update-readiness \
  --readiness .state/readiness.local.json \
  --event set-availability --profile codex-sol-62 \
  --availability available --verified-by operator
```

작업자 실행 직전마다 Selector의 `check-candidates`로 현재 카탈로그와 설정된 readiness를 다시 읽고, 원래 추천 순서에서 여전히 적격인 후보만 사용합니다. 로컬 작업자 어댑터는 `environment: local` 프로필만 실행합니다. Selector v4의 `assessment`는 실행 기록에 보존되어 PM이 명세 평가 여부와 독립 검수 권고를 확인할 수 있습니다.

## LaunchAgent (`resume --due` 자동 복구, macOS)

개별 실행에서 체크아웃 변경 같은 Runner 오류가 발생해도 나머지 재개 대상은 계속 처리합니다. 이때 종료 코드는 2이고, JSON의 `error`에는 첫 오류, `errors`에는 실행 ID별 오류, `runs`에는 정상적으로 처리한 결과가 들어갑니다. DB 오류나 미완료 트랜잭션이 있으면 일괄 처리를 중단합니다.

독립 LaunchAgent(`com.omb.runner-resume`, 환경변수 `OMB_LAUNCHAGENT_LABEL`로 재정의 가능, 매시 2·7·12…분 실행)가 `PAUSED_QUOTA` 중 `resume_after`가 지난 작업을 재개합니다. `resume-due.lock`으로 중복 실행을 방지하며 DB가 없으면 즉시 종료합니다.

```sh
"$AGENT_MACHINERY_ROOT/runner/scripts/install-launchagent.sh"
"$AGENT_MACHINERY_ROOT/runner/scripts/uninstall-launchagent.sh"
```

## 종료 코드

- `0`: `DONE` 도달(`review` 포함), `verify-push` 통과, 또는 조회·관리(`init`/`doctor`/`status`/`list`/`recover`/`gc-runs`/`gc-leases`/`cancel`/`resume --due`/`install-hook`) 성공
- `10`: `PAUSED_QUOTA` (모든 후보 쿼터 소진 — `resume_after` 이후 재개 필요)
- `11`: `PAUSED_APPROVAL` (승인 미부여, 리스 경합, 또는 워커 질문 대기)
- `1`: `BLOCKED` / `FAILED` / `CANCELLED`, `verify-push` 차단(게이트 실패, 미검증 SHA, 불변식 위반 등), 또는 `review`가 `DONE`에 도달하지 못한 경우(진행 중 실행 재조회 포함)
- `2`: 입력·환경·내부 오류, 또는 같은 `--run-id`의 요청 불일치(`review_run_identity_mismatch`)

## 테스트

```sh
cd "$AGENT_MACHINERY_ROOT/runner"
PYTHONPATH=src python3 -B -m unittest discover -s test -v
```

### PM 작업 상태와 목표 이벤트

PM이 정한 ID를 등록할 때 현재 후보의 전체 Git SHA와 필수 검증 역할을 함께 지정합니다.
각 역할은 목표에 필요한 검증 하나입니다. 재호출에는 처음 발급한 같은 ID를 사용합니다.

```sh
omb-runner work-item register --id "$item" --project "$project" --title "Reader Studio" \
  --acceptance "현재 후보의 코드 및 GUI 검증 통과" --candidate-sha "$sha" \
  --require-role code-reviewer --require-role gui-verifier
omb-runner work-item status --id "$item" --json
omb-runner work-item events --after 0 --json
omb-runner work-item reopen --id "$item" --candidate-sha "$next_sha" \
  --expected-seq "$as_of_seq" --requested-by "$pm" --reason "새 후보로 재검증"
```

역할 이름은 실행의 verifier spec과 일치해야 합니다. 후보 지정 또는 재개 후 새로 연결된 실행의
검증 결과가 해당 후보를 확인해야 집계됩니다. 작업 조회는 부분 결과, 시각, 실행과 시도 또는
전이 순번을 반환합니다. 모든 필수 역할이 통과하면 같은 트랜잭션에서
`work_item.goal_reached`가 한 번 기록됩니다. 실제 PR 병합은 이 이벤트로 확정되지 않습니다.
재개는 마지막 조회의 작업별 `as_of_seq`를 사용합니다. 값이 바뀌면 다시 조회합니다.

`work-item list`는 일관된 작업 스냅샷과 전체 스트림 커서를 반환합니다.
`events --after CURSOR`는 최대 200건과 `next_cursor`를 반환합니다.
소비자는 처리한 이벤트의 커서를 저장하고 재시작 시 이어 읽습니다. 상태만 필요하면
`status`를 직접 조회합니다. 세 조회 명령 모두 DB를 읽기 전용으로 엽니다.

같은 작업의 과거 실행을 명시적으로 연결하려면
`work-item relate --id ID --run-id NEW --kind parent|supersedes --related-run-id OLD`를 사용합니다.
대체된 실행의 미완료 후보 근거는 현재 판정에서 제외하고 이력을 보존합니다.
같은 역할을 검증한 다른 실행이 있으면 현재 후보를 시작하거나 재개한 이후의 유효한 실행 중
마지막으로 기록한 판정을 사용합니다. 실패나 미검증도 그대로 반영하며, 남은 근거가 없으면
`no_evidence`로 표시합니다. 같은 SHA로 재개하더라도 재개 전 근거는 쓰지 않습니다.

이미 실행 중이던 run을 시범 적용할 때는
`work-item attach --id ID --run-id RUN_ID`로 하나를 명시합니다. 현재 후보 SHA가 일치해야 하며,
구버전 프로세스가 기록한 결과는 같은 명령을 다시 호출해 반영할 수 있습니다.
소급 반영에는 깨끗한 후보의 preflight, 실제 시도와 해당 SHA의 검증 결과가 필요합니다.
각 역할의 검수 전후에 같은 커밋과 깨끗한 작업 트리를 확인합니다. 구버전 실행에
저장소 확인 기록이 없으면 기존 preflight를 사용하며, 명시적인 확인 실패는 재연결해도 반영하지 않습니다.

### VM 설치 경로와 상태

선택 기능인 원격 실행의 설정과 비용, 동기화 범위는 [REMOTE_VM.md](REMOTE_VM.md)를 참고하세요.

`remote.json`에서 `remote_machinery_root`를 변경했다면 VM에서 타이머를 설치할 때
`OMB_REMOTE_MACHINERY_ROOT`에도 같은 절대 경로를 지정합니다. 설치 시 그 경로는
`/etc/omb-runner/machinery-root`에도 영속되고, 재개 서비스와 원격 디스패치는
`OMB_REMOTE_MACHINERY_ROOT`를 내보내며, 단독 도구(`omb-github-merge-gate` 등)는
환경 변수가 없을 때 그 파일을 읽어 같은 아래 `runner/state` 종료 펜스를 적용합니다.
재개 타이머와 유휴 종료 감시기는 그 아래 `runner/state`를 사용합니다. SSH 사용자나 상태 경로가 바뀌면

### 격리 테스트의 XML 출력

`code-test-isolated` 명세에 `"report_paths": ["reports/junit.xml"]`처럼
테스트 명령이 생성할 XML 파일의 상대 경로를 지정할 수 있습니다.
Docker 마운트에 안전하게 전달할 수 없는 쉼표, 큰따옴표, 줄바꿈, NUL은 계획 단계에서 거부합니다.
Git이 무시하고 재실행 전까지 존재하지 않던 일반 파일만 허용합니다.
테스트 경로, 기존 제품 파일, 복사한 입력, 실행 파일과 심볼릭 링크는 제외할 수 없습니다.

보호된 병합의 자동 검수는 `fallback_only` 경로를 제외합니다. 일반 후보가 모두
쿼터 대기 중이면 가장 이른 복구 시각에 다시 확인하고, 적격 후보가 없으면 차단합니다.
이 제한은 명시적 프로필 고정이나 일반 작업 배정의 대체 순서를 변경하지 않습니다.

### VM 설치 경로와 상태

`remote.json`에서 `remote_machinery_root`를 변경했다면 VM에서 타이머를 설치할 때
`OMB_REMOTE_MACHINERY_ROOT`에도 같은 절대 경로를 지정합니다. 재개 타이머와 유휴 종료
감시기는 그 아래 `runner/state`를 사용합니다. SSH 사용자나 상태 경로가 바뀌면
새 미러를 받아야 원격 실행을 승인할 수 있습니다. 로컬 `--selector-state`를 지정하면
자동 디스패치는 로컬 실행을 선택합니다. VM에서는 VM의 기본 Selector DB를 사용합니다.
