# omb-runner 0.6.0

`task-planner` · `model-selector` · `omb-common` · 로컬 코딩 CLI(`codex`, `agy`, `opencode`)를 연결하는 **순수 Python 표준 라이브러리 + SQLite WAL 결정론적 실행 상태 머신**입니다.

- **외부 의존성 0개 / 상주 서버 없음**: `/opt/homebrew/bin/python3 -B` 1회성 실행 후 SQLite에 체크포인트를 커밋하고 종료합니다.
- **거짓 완료 차단**: `EXECUTING → DONE` 전이를 코드로 금지하며, 독립 검수(`VERIFYING`)와 `GATING`(`omb-common repo-status`, `verify-files`, `test-log`, `acceptance-check`, `pm-packet` 및 `verification` 명령)을 모두 통과해야 `DONE`이 됩니다.
  - `--require-clean-commit` 또는 저장소 프로필의 `"require_clean_commit": true`를 설정하면 워커가 `write_paths`를 커밋해 `dirty=false`이고 `current_sha != base_sha`인 새 커밋을 생성해야 `GATING`을 통과합니다(커밋 바이트 일치 `verify-files` 및 `verify-push` 연결 보장).
  - `test-log`는 Python `unittest`뿐 아니라 단일 실행 `vitest` 및 `node --test` 명령에도 적용되어 0건/전부 skip/잘림/복수 요약 통과를 차단합니다.
- **브랜치 전체 통합 검수 & 무손실 Diff 전달 (0.6.0)**:
  - `omb-runner start --review-base <REF>` 또는 별도 `plan.json` 없는 읽기 전용 `omb-runner review --repo <PATH> --base <REF>`로 단일 커밋이 아닌 **전체 브랜치 누적 diff(`merge-base..HEAD`)**를 기준으로 `code-review-deep` / `code-test-isolated`를 실행할 수 있습니다.
  - `logs/code-review-diff.patch`의 최대 크기를 2 MiB로 확장하고 신규 untracked 파일까지 항상 포함하며, 인라인 발췌(24 KiB)가 생략될 때는 전체 `git diff --stat`·변경 파일 목록·명시적 `INLINE DIFF TRUNCATED` 경고와 패치 파일 경로를 Finder 1·Finder 2·Synthesizer·Code Tester 모두에게 전달합니다.
  - `code-review-deep` / `code-test-isolated` 프롬프트에 삭제된 가드·본문 읽기 전 조기 503(DoS), 교차 경계 EOF/재연결·검증기 불일치, 교차 파일 정책 중복, `review_context`(OpenSpec 포함) 준수 감사를 내장했습니다.
- **양방향 Readiness 피드백**: 실행·검수 중 `quota_429` 또는 `auth_error` 발생 시 `model-selector update-readiness`를 즉시 갱신하고 다른 `quota_group` 후보로 폴백합니다.

## 기본 사용법

`~/.local/bin/omb-runner`가 `PATH`에 연결되어 있으며, `--readiness`를 생략하면 `AGENT_MACHINERY_ROOT/model-selector/.state/readiness.local.json`(기본 `/Users/taeyoung/Developer/agent_machinery/model-selector/.state/readiness.local.json`)을 자동 사용합니다.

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
      "commands": ["./scripts/verify-release.sh"]
    }
  ]
}
```

- **`branch_base_ref` / `require_branch_review_on_push` (0.6.0)**:
  - `branch_base_ref`(예: `"origin/main"`)를 설정하면 `omb-runner review`의 기본 diff 기준 및 `verify-push`의 브랜치 변경 경로 합집합(`merge-base..HEAD`) 기준으로 사용됩니다. 마지막 커밋이 작더라도 브랜치 앞선 커밋에서 건드린 경로의 `push` 불변식과 동반 경로 규칙을 놓치지 않습니다.
  - `require_branch_review_on_push: true`를 켜면, `merge-base != HEAD`인 브랜치를 푸시할 때 `HEAD` 기준 clean 워킹트리에서 `merge-base..HEAD` 전체를 대상으로 `code-review-deep`가 통과한 `DONE` 실행이 있어야 `verify-push`를 통과합니다(단일 슬라이스 커밋 리뷰만으로는 차단되며 `omb-runner review` 안내를 반환).
- **`companion_path_rules` (0.6.0)**: `scope`는 `"both"`(기본값), `"gating"`, `"push"` 중 하나입니다. `when_paths`에 일치하는 변경 파일이 `min_changed_files`(기본 1)개 이상일 때 `require_any_paths`에 일치하는 동반 파일(예: OpenSpec 변경 문서, 마이그레이션 스키마 등)이 없으면 `GATING` 또는 `verify-push`에서 기계적으로 차단합니다.
- **`review_context_files`**: `repo_root` 내부의 일반 파일(심볼릭 링크·`..` 탈출 차단)을 발췌해 `code-review-deep`의 Finder 1, Finder 2, Synthesizer 프롬프트에 권위 있는 `저장소 설계·운영 불변식(review_context)` 블록으로 주입합니다.
- **`invariant_rules`**: `scope`는 `"both"`(기본값), `"gating"`, `"push"` 중 하나입니다.
  - `GATING` 단계에서는 `scope`가 `"gating"` 또는 `"both"`이고 변경 경로(`git diff --name-only <review_base_sha|base_sha>` + `repo_status` 변경 + `task.write_paths`)가 `when_paths` POSIX glob과 일치하는 규칙을 실행하며, 실패 시 `repo_invariants` 게이트 실패로 차단합니다.
  - `verify-push` 단계에서는 `scope`가 `"push"` 또는 `"both"`인 일치 규칙을 대상 커밋의 임시 detached `git worktree`에서 실행하고 종료 시 worktree를 항상 정리합니다.
- **`gui_test`** (선택): 프로젝트별 통합 GUI 검수 기본값(`backend`: `"auto"|"cua"|"agent-desktop"`, `artifact_path`, `build_cmd`, `launch_cmd`, `acceptance_plan_path`, `isolated_env`, `resources`)을 선언합니다. `artifact_path`/`acceptance_plan_path`는 저장소 상대 경로(`..` 금지)로 검증됩니다.

### `verify-push` 및 `install-hook`

- **`omb-runner verify-push --repo <PATH> [--sha <SHA>] [--target-ref <REF>] [--base-ref <REF>]`**: 대상 커밋이 동일 `canonical_repo_root`(연결된 worktree 포함)의 clean `DONE` 실행(`current_sha == resolved_sha`)으로 검증되었는지 확인하고, `branch_base_ref`/`--base-ref` 기반 전체 브랜치 변경 경로 합집합에 대해 `require_branch_review_on_push`, `companion_path_rules`(`push`/`both`), `invariant_rules`(`push`/`both`)를 검증합니다. `BLOCKED`/미완료 SHA, dirty 상태에서 수행된 `review` 실행, `DONE` 이후 rebase된 미검증 SHA, 또는 불변식/동반 경로/브랜치 리뷰 누락 시 `status="blocked"`로 종료 코드 `1`을 반환합니다.
- **`omb-runner install-hook --repo <PATH> [--force]`**: `<git-common-dir>/hooks/pre-push`에 실행 가능한 관리형 훅(`# omb-runner-managed-pre-push`)을 설치해 `git push` 시 각 ref의 `local_sha`(삭제용 all-zero SHA 제외)에 대해 `verify-push`를 물리적으로 강제합니다. 기존 비관리 훅은 `--force` 없이 덮어쓰지 않으며 심볼릭 링크를 거부합니다.

## 특화 검수 전략 (`VERIFYING` 0.4.0)

`--verify-spec`의 `strategy` 또는 CLI 단축 플래그로 다음 전략을 실행하며, 산출물은 `$STATE_DIR/runs/<run_id>/reports/`에 저장됩니다.

- **`code-review-deep` (`--verify-deep-code`)**: fresh-context 병렬 Finder 2개(`finder1` 정확성·회귀, `finder2` 재사용·설계 + 선택적 참고용 `jscpd`)를 독립 실행한 뒤 부모 `synthesizer`가 중복 제거·최종 판정합니다. 결과를 `reports/code-review-deep.md`(`review_status=complete|incomplete`)에 기록하며, Finder/Synthesizer 누락 시 `pass` 처리하지 않습니다(`unverified` → 실패/차단).
- **`code-test-isolated` (`--verify-code-test`, 선택적 `--test-cmd`, `--copy-ignored-path`)**: 임시 `git worktree`에 현재 작업 상태(미커밋 변경 및 `--copy-ignored-path`/`copy_ignored_paths`로 지정한 사전 빌드 바이너리 포함)를 복제한 뒤 fresh-context 테스터 CLI로 사용자 기대 결과·경계·회귀 테스트를 `test/**`/`tests/**` 아래에 작성·실행합니다. 실행 전후 SHA-256 스냅샷으로 **제품 소스 및 복사된 바이너리 무변경을 물리적으로 강제**하고(`tester_modified_product_source` 시 즉시 `unverified` 실격), `omb-runner`가 테스트 명령을 독립 재실행(`unittest`/`vitest`/`node --test`는 `omb-common test-log`로 0건·전부 skip·잘림 차단)합니다. 결과는 `reports/code-test-report.md`와 `git apply` 가능한 `reports/code-tester-tests.patch`(새 패치가 없는 재시도 시 이전 패치 제거)로 보존하고 worktree는 항상 정리해 본 저장소를 오염시키지 않습니다.
- **`egm-docs` (`--verify-egm-docs <REL_PATH>`, `--egm-preset light|feature_spec|implementation|full`)**: `/Users/taeyoung/.codex/plugins/cache/openai-curated-remote/egm/0.1.1`의 공식 페르소나/표준을 로드해 stateless Goldfish 렌즈로 병렬 감사하고 `reports/comprehension_report.md`, `reports/goldfish_review_report.md`를 생성합니다. `comprehension` 렌즈는 문서 표준·보조 컨텍스트·목표를 엄격히 격리하며, 렌즈 실패 시 1회 재시도 후 `not run`이면 `verdict="unverified"`로 기록합니다.
- **`gui-background` (`--verify-gui-background`, `--gui-backend auto|cua|agent-desktop`, `--gui-artifact-path`, `--gui-build-cmd`, `--gui-launch-cmd`)**: 사용자 화면·포커스·커서를 방해하지 않는 1차 백그라운드 자동 GUI 검수입니다. `auto` 백엔드는 독립 `CuaDriver.app`(`cua-driver`, `agent_display` 가상 디스플레이·비활성 `launch_app`·`delivery_mode="background"`)을 우선 사용하고, 미설치/권한 미충족 시 `agent-desktop` 기본 headless(semantic AX) 모드로 자동 폴백합니다. 런별 `PATH` 정책+감사 shim이 `--headed`/`focus-window`/`bring_to_front`/`delivery_mode="foreground"` 호출을 물리 차단하고 모든 호출을 `logs/gui-*-attempt-*.audit.jsonl`에 기록합니다. 사후에 저장소 SHA-256 무변경, 실제 GUI 호출 1건 이상(코드만 읽고 허위 통과 차단), 스크린샷 증거 존재/비어있지 않음, `omb-common acceptance-check`를 결정론적으로 검증합니다.
- **`gui-live` (`--verify-gui-live`, `--authorize-live-gui`)**: `agent-desktop --headed` 기반 2차 실화면 GUI 검수입니다. `res:os:foreground-focus` SQLite 리스를 자동 강제해 동시 화면 충돌을 방지하고, `--authorize-live-gui` 미지정 시 `reports/gui-live-handoff.json`을 작성한 뒤 `PAUSED_APPROVAL`(`pause_reason="awaiting_live_gui_authorization"`)로 정지합니다. `gui-background`와 함께 구성하면 (1) 백그라운드에서 모든 필수 case가 통과하면 실화면 점유 없이 자동 스킵(`skipped_all_passed_in_background`), (2) 백그라운드에서 제품 결함(`failed`)이 발견되면 즉시 `FIX_LOOP`/차단으로 전환(`skipped_background_failed`), (3) 백그라운드에서 `blocked`/`unverified`(예: `requires_headed_live_screen`)로 보류된 case만 이어서 실행해 `reports/acceptance-results.json`으로 병합 검증합니다.
- **`gui-design` (`--verify-gui-design`, `--gui-design-skill <NAME_OR_PATH>`)**: UI/UX·시각·모션 변경 시 선택적으로 여는 디자인 감리 게이트입니다. 프로젝트 `.agents/skills/` 또는 `agent_skills/`에서 요청된 디자인 스킬(`apple-design`, `web-design-guidelines`, `transitions-dev` 등)의 `SKILL.md` 원문과 SHA-256을 읽어 프롬프트에 직접 주입하고, 앞선 `gui-background`/`gui-live`가 `reports/gui-artifacts/`에 캡처한 스크린샷을 재사용(필요 시 백그라운드 추가 캡처)해 `BLOCKER`/`SHOULD_FIX`/`NIT`를 분리 판정합니다. 결과를 `reports/gui-design-review.md`에 기록하며, 스킬 누락·저장소 변조·시각 증거 없음(코드만 읽고 통과 주장)은 fail-closed 차단합니다.
- **`gui-external` (`--verify-gui-external`)**: `reports/gui-handoff.json`을 작성하고 `PAUSED_APPROVAL`(`pause_reason="awaiting_external_gui_verification"`)로 정지합니다. 외부 `Dogfood Eater` 검수 후 `omb-runner approve --run-id <RUN_ID> --acceptance-plan <PLAN> --acceptance-results <RESULTS> --run-now`로 결과를 제출하면 `current_sha` 일치 및 `omb-common acceptance-check`를 검증해 `DONE` 또는 수정 루프로 진행합니다.

## 자원 스로틀링 및 동시 실행 제어

메모리가 제한된 Mac 환경(예: 16~24 GB 통합 메모리)에서 여러 `omb-runner` 프로세스와 내부 병렬 검수 CLI가 동시에 기동해 메모리 압박·스왑 폭주를 일으키는 것을 방지하기 위해, 기본값은 **단일 슬롯 직렬화(single-slot serialization)**로 동작합니다.

| 환경변수 | 기본값 | 허용 범위 | 설명 |
| --- | --- | --- | --- |
| `OMB_MAX_CONCURRENT_RUNS` | `1` | 양의 정수 (`>= 1`) | `<state_dir>/locks/run-slot-{idx}.lock` OS `flock` 슬롯 락(`O_NOFOLLOW`, `0o600`)으로 전역 동시 실행 런 수를 제한합니다. 기본값 `1`에서는 `run-slot-0.lock` 블로킹 `LOCK_EX`로 모든 활성 런을 순차 직렬화하며, `2` 이상에서는 슬롯별 non-blocking 획득 + 짧은 backoff 대기를 사용합니다. 이미 종료·일시정지 상태(`DONE`, `BLOCKED`, `FAILED`, `CANCELLED`, `PAUSED_*`)인 런은 슬롯 락을 기다리지 않고 즉시 요약을 반환합니다. |
| `OMB_MAX_PARALLEL_VERIFIERS` | `1` | 양의 정수 (`>= 1`) | 단일 런 내부의 표준 읽기 전용 검수자, `code-review-deep` Finder(`finder1`/`finder2`), `egm-docs` Goldfish 렌즈의 `ThreadPoolExecutor` 동시 워커 상한입니다. 기본값 `1`에서는 순차 실행되며, 메모리 여유가 충분할 때 `2` 또는 `3` 등으로 병렬 실행을 opt-in 할 수 있습니다. |
| `OMB_SUBPROCESS_NICE` | `10` | 정수 `0..20` | `cli_runner.run_cli()`가 스폰하는 CLI 서브프로세스를 `/usr/bin/nice -n <값>`으로 감싸 낮은 CPU 우선순위로 실행해 대화형 작업 응답성을 보호합니다(`cwd`/`stdin`/`env`/`start_new_session=True` 및 타임아웃 프로세스 그룹 종료 유지). `0`으로 설정하면 `nice` 래핑을 비활성화하고 명령을 직접 실행합니다. |

잘못된 형식이나 허용 범위를 벗어난 값은 시작 시 즉시 `ValueError`를 발생시킵니다.

## Readiness 운영자 시드 (초기 1회 및 프로필 추가 시)

`catalog.local.json`의 기본값은 `"unknown"`이므로 사용할 프로필은 운영자가 명시적으로 등록합니다.

```sh
cd /Users/taeyoung/Developer/agent_machinery/model-selector
PYTHONPATH=src /opt/homebrew/bin/python3 -B -m model_selector.cli update-readiness \
  --readiness .state/readiness.local.json \
  --event set-availability --profile codex-sol \
  --availability available --verified-by operator
```

## LaunchAgent (`resume --due` 자동 복구)

`com.taeyoung.codex-scheduler`와 분리된 독립 LaunchAgent(`com.taeyoung.omb-runner-resume`, 매시 2·7·12…분 실행)가 `PAUSED_QUOTA` 중 `resume_after`가 지난 작업을 재개합니다. `resume-due.lock`으로 중복 실행을 방지하며 DB가 없으면 즉시 종료합니다.

```sh
/Users/taeyoung/Developer/agent_machinery/runner/scripts/install-launchagent.sh
/Users/taeyoung/Developer/agent_machinery/runner/scripts/uninstall-launchagent.sh
```

## 종료 코드

- `0`: `DONE` 도달, `verify-push` 통과, 또는 조회·설치(`status`/`list`/`gc-leases`/`cancel`/`resume --due`/`install-hook`) 성공
- `10`: `PAUSED_QUOTA` (모든 후보 쿼터 소진 — `resume_after` 이후 재개 필요)
- `11`: `PAUSED_APPROVAL` (승인 미부여, 리스 경합, 또는 워커 질문 대기)
- `1`: `BLOCKED` / `FAILED` 또는 `verify-push` 차단 (게이트 실패, 미검증 SHA, 불변식 위반 등)
- `2`: 입력·환경·내부 오류

## 테스트

```sh
cd /Users/taeyoung/Developer/agent_machinery/runner
PYTHONPATH=src /opt/homebrew/bin/python3 -B -m unittest discover -s test -v
```

작업자 실행 직전마다 Selector의 `check-candidates`로 현재 카탈로그와 설정된 readiness를 다시 읽고, 원래 추천 순서에서 여전히 적격인 후보만 사용한다. 로컬 작업자 어댑터는 `environment: local` 프로필만 실행한다. Selector v3의 `assessment`는 실행 기록에 보존되어 PM이 명세 평가 여부와 독립 검수 권고를 확인할 수 있다.

### Lagrangian review findings

The push invariant reads the tracked `.omb/open-findings.json`. A missing file
produces a diagnostic. Set the top-level `missing_ledger` profile option to
`"pass"`, `"warn"` (default, recorded in warnings), or `"block"` (rule failure).
Rule enforcement determines whether a failure blocks the push. An explicitly
requested historical ledger must exist.
Initialize it with `{"findings":[]}` when the reviewer has no open assertions.
Each finding has a stable ID, repo-relative tracked text path, Python multiline
regular expression and one built-in command, `require-match` or `forbid-match`.
See `schemas/open-findings.schema.json`. A resolved entry requires its full
fix commit in the pushed history. Its check continues to run. Entries in the
merge base cannot disappear or change their assertions. For historical replay,
`check-findings.py --ledger /absolute/reviewer-export.json` reads the supplied
snapshot and still checks the checkout's HEAD blobs.

### Checked OpenSpec tasks

The default audit examines newly checked tasks in changed
`openspec/changes/<id>/**/tasks.md` files against the gate's diff base
(standalone default `origin/main`, override with `--base REF`). Previously
checked numbered tasks retain their identity when edited or moved within the
file. Use `--all` for the complete backlog. Put the following comment at the end of
each checked task line (unchecked tasks and fenced code examples are ignored).

```md
- [x] 2.3 Share transport headers. <!-- evidence: file=src/http.py test=tests/test_http.py#test_shared_headers commit=0123abc -->
```

Both paths must be existing repo-relative regular files. The test name must
occur in the test file and the implementation commit must resolve to an ancestor
of HEAD. The audit checks references. The tests themselves run in their normal gate.

### Invariant rollout

Set a new invariant or companion rule's `enforcement` to `"warn"` to collect
failures in the `warnings` array of verify-push JSON and the gating summary.
Warnings alone allow verification to pass. Review the affected paths and command
output, correct outstanding findings, then change that rule to `"block"`.
Omitting enforcement preserves the default blocking behavior.

A companion rule can specify `require_all_paths` to require a changed file
matching each pattern. If `require_any_paths` is also set, at least one of those
patterns must match as well. The reader example uses server/web paths as a
conservative trigger for contract changes.

The Lagrangian example is the stage-one profile. Of the new rules, only
`delivery_inventory` blocks immediately. Reader contracts, workflow, task
evidence, findings and companion failures produce warnings. Existing production rules keep their enforcement.
For subsequent stages, promote workflow checks, new-task evidence, documentation
companions and findings in that order as each backlog clears. After provisioning
the reviewer ledger, set `missing_ledger` to `block`. Enable
`require_branch_review_on_push` once branch review runs cover the intended pushes.
Promote `reader_contracts` to `block` after resolving the remaining issues on
`main`: the `http.py` poll shim, missing `mtime=0` in `state.py` gzip calls,
duplicated EMA weights and duplicated `Connection` header handling.
