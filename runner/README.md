# omb-runner 0.4.1

`task-planner` · `model-selector` · `omb-common` · 로컬 코딩 CLI(`codex`, `agy`, `opencode`)를 연결하는 **순수 Python 표준 라이브러리 + SQLite WAL 결정론적 실행 상태 머신**입니다.

- **외부 의존성 0개 / 상주 서버 없음**: `/opt/homebrew/bin/python3 -B` 1회성 실행 후 SQLite에 체크포인트를 커밋하고 종료합니다.
- **거짓 완료 차단**: `EXECUTING → DONE` 전이를 코드로 금지하며, 독립 검수(`VERIFYING`)와 `GATING`(`omb-common repo-status`, `verify-files`, `test-log`, `acceptance-check`, `pm-packet` 및 `verification` 명령)을 모두 통과해야 `DONE`이 됩니다.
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
```

## 특화 검수 전략 (`VERIFYING` 0.4.0)

`--verify-spec`의 `strategy` 또는 CLI 단축 플래그로 다음 전략을 실행하며, 산출물은 `$STATE_DIR/runs/<run_id>/reports/`에 저장됩니다.

- **`code-review-deep` (`--verify-deep-code`)**: fresh-context 병렬 Finder 2개(`finder1` 정확성·회귀, `finder2` 재사용·설계 + 선택적 참고용 `jscpd`)를 독립 실행한 뒤 부모 `synthesizer`가 중복 제거·최종 판정합니다. 결과를 `reports/code-review-deep.md`(`review_status=complete|incomplete`)에 기록하며, Finder/Synthesizer 누락 시 `pass` 처리하지 않습니다(`unverified` → 실패/차단).
- **`code-test-isolated` (`--verify-code-test`, 선택적 `--test-cmd`, `--copy-ignored-path`)**: 임시 `git worktree`에 현재 작업 상태(미커밋 변경 및 `--copy-ignored-path`/`copy_ignored_paths`로 지정한 사전 빌드 바이너리 포함)를 복제한 뒤 fresh-context 테스터 CLI로 사용자 기대 결과·경계·회귀 테스트를 `test/**`/`tests/**` 아래에 작성·실행합니다. 실행 전후 SHA-256 스냅샷으로 **제품 소스 및 복사된 바이너리 무변경을 물리적으로 강제**하고(`tester_modified_product_source` 시 즉시 `unverified` 실격), `omb-runner`가 테스트 명령을 독립 재실행(`unittest`는 `omb-common test-log`로 0건·전부 skip·잘림 차단)합니다. 결과는 `reports/code-test-report.md`와 `git apply` 가능한 `reports/code-tester-tests.patch`로 보존하고 worktree는 항상 정리해 본 저장소를 오염시키지 않습니다.
- **`egm-docs` (`--verify-egm-docs <REL_PATH>`, `--egm-preset light|feature_spec|implementation|full`)**: `/Users/taeyoung/.codex/plugins/cache/openai-curated-remote/egm/0.1.1`의 공식 페르소나/표준을 로드해 stateless Goldfish 렌즈로 병렬 감사하고 `reports/comprehension_report.md`, `reports/goldfish_review_report.md`를 생성합니다. `comprehension` 렌즈는 문서 표준·보조 컨텍스트·목표를 엄격히 격리하며, 렌즈 실패 시 1회 재시도 후 `not run`이면 `verdict="unverified"`로 기록합니다.
- **`gui-external` (`--verify-gui-external`)**: `reports/gui-handoff.json`을 작성하고 `PAUSED_APPROVAL`(`pause_reason="awaiting_external_gui_verification"`)로 정지합니다. 외부 `Dogfood Eater` 검수 후 `omb-runner approve --run-id <RUN_ID> --acceptance-plan <PLAN> --acceptance-results <RESULTS> --run-now`로 결과를 제출하면 `current_sha` 일치 및 `omb-common acceptance-check`를 검증해 `DONE` 또는 수정 루프로 진행합니다.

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

- `0`: `DONE` 도달 또는 조회(`status`/`list`/`gc-leases`/`cancel`/`resume --due`) 성공
- `10`: `PAUSED_QUOTA` (모든 후보 쿼터 소진 — `resume_after` 이후 재개 필요)
- `11`: `PAUSED_APPROVAL` (승인 미부여, 리스 경합, 또는 워커 질문 대기)
- `1`: `BLOCKED` / `FAILED` (게이트 실패, 재시도 상한 초과 등)
- `2`: 입력·환경·내부 오류

## 테스트

```sh
cd /Users/taeyoung/Developer/agent_machinery/runner
PYTHONPATH=src /opt/homebrew/bin/python3 -B -m unittest discover -s test -v
```

작업자 실행 직전마다 Selector의 `check-candidates`로 현재 카탈로그와 설정된 readiness를 다시 읽고, 원래 추천 순서에서 여전히 적격인 후보만 사용한다. 로컬 작업자 어댑터는 `environment: local` 프로필만 실행한다. Selector v3의 `assessment`는 실행 기록에 보존되어 PM이 명세 평가 여부와 독립 검수 권고를 확인할 수 있다.
