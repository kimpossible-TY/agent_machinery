# 병합 검수와 게시 소유권

상태 DB를 여럿 사용해도 같은 호스트의 같은 사용자에게는 GitHub 저장소 숫자 ID와 PR 번호마다 한 명의 게시 담당자만 있습니다. 맥의 Runner가 `~/.local/state/omb-runner/pr-ownership`에 세대, 검수 근거, 미확인 전송과 확인 이력을 저장합니다. 별도 호스트의 직접 GitHub 호출까지 통제하는 분산 잠금은 아닙니다. VM은 검수 결과를 반환하고 맥에서만 게시합니다. 이 디렉터리는 백업할 때 실행 DB와 함께 보존하세요.

## 적용 범위

이 문서의 소유권과 후속 승인 절차는 세대를 등록하는 실행에 적용합니다. 이 저장소의 일반 `deliver`는 소유자를 등록합니다. 다른 저장소에서는 `--owner-session`, `--detached` 또는 `--takeover`를 지정하면 같은 절차를 사용합니다. 세대를 등록하지 않은 기존 실행은 같은 PR의 다른 담당자가 있을 때 시작할 수 없습니다.

`omb-github-merge-gate PR` 단독 실행은 깨끗한 기준 커밋에서 한 번만 검사하고 시험 병합 SHA에 상태를 게시합니다. 아래처럼 `--trusted-runtime`과 소유자를 지정하면 소유권과 검수 근거를 대조한 뒤 후보와 PR head에 각각 게시합니다. VM에서 검사한 결과의 게시도 호스트에서 담당합니다.

## 판정

기준 브랜치의 정확한 커밋에서 실행한 `review --stage merge --preview-policy`와 완료 결과를 대조합니다. 기준·브랜치·시험 병합 SHA, 정책 지문과 검수 계획이 일치해야 합니다. 심층 검수는 버전 2의 두 Finder와 독립 종합 검수 결과를 요구합니다. 검수 미완료, 버전 누락, 입력 변경, 시간 초과와 확인할 수 없는 시험 결과는 재확인이 필요합니다. 재확인만으로 실패 상태를 게시하거나 수정 예산을 쓰지 않습니다.

일반 `deliver`에서 소유자를 등록하고 수리를 허용한 경우, 심층 검수에서 결함과 미검증 항목을 함께 보고해도 `repair_only` 판정으로 수리할 수 있습니다. 다음 조건을 모두 확인합니다.

- 공식 사전 시험이 통과했고 다른 필수 검수와 게이트에 문제가 없어야 합니다. 두 Finder와 종합 검수자가 동일한 후보에서 검수를 끝내고 각 변경 파일에 대한 근거를 남겨야 합니다.
- 실패를 보고한 Finder 한 명 이상과 종합 검수자가 같은 변경 파일의 같은 시작 행에 같은 등급(`BLOCKER` 또는 `SHOULD_FIX`)으로 결함을 지적해야 합니다. 수리 작업자에게는 이 조건에 맞는 종합 지적만 전달하고 직접 재현한 결함을 수정하도록 요청합니다.
- 수리 승인 전후에 검수 DB, 보고서, 시험 로그 및 후보 정보를 대조합니다. 기존 소유권, 승인과 수리 한도를 적용합니다. `--no-fix`, 검수 전용 재실행, 별도 인수 절차에서는 이 판정을 사용할 수 없습니다.

`repair_only`로는 성공·실패 상태를 게시하거나 병합할 수 없습니다. 수리를 시작하면 `status`의 `repair_only_history`에 원래 후보, 검수 ID, 근거 해시, 수리 대상과 미검증 항목이 남습니다. 다른 검수자의 통과 보고만으로 미검증 항목을 삭제하지 않습니다. 수정본을 전송한 뒤 새 후보에서 필수 검수를 다시 통과해야 합니다.

게시기는 `--trusted-runtime`으로 전달된 깨끗한 현행 main을 검사합니다. 로컬 게시 예시는 다음과 같습니다.

```sh
runner/bin/omb-github-merge-gate "$pr" --trusted-runtime "$clean_main" --owner-session "$session"
```

### 실행 위치 통합 (Mac 컨트롤 플레인 + Linux VM 루프)

`omb-runner deliver`는 단일 명령으로 맥북을 최종 결정권자·조율기로 두고, 무거운 루프 작업(`VERIFYING` 병합 검수, `FIX_LOOP -> EXECUTING` 수정 워커, `DELIVER_PREPUSH`의 `slice`/`pr` 시험·불변식)을 `remote.json`(또는 `--vm-host`)으로 지정된 Linux VM에 위임합니다.

- **맥북(항상 호스트 유지)**: SQLite 상태, `pr-ownership`, GitHub 토큰·`git push`·상태 게시·`--auto-merge`, 보호 스펙 및 컨트롤플레인 변경 승인(`PAUSED_APPROVAL`).
- **Linux VM(무권한 연산 워커)**: GitHub 토큰과 원격 `origin` 푸시 권한 없이 `git bundle`로 커밋만 주고받으며, `pr_ownership`의 감독 채널(`register_remote` / `start_remote` / `finish_remote`) 아래에서 실행됩니다.
- **옵션**: `--exec-target auto|vm|local` (`--vm`, `--local`), `--vm-host <ssh-alias>`, `--vm-ssh-config <path>`. 기본값 `auto`는 `remote.json`의 `enabled: true`이고 `gui-*`나 macOS 전용 명령·로컬 origin이 아닐 때 VM을 사용합니다.
- **동시 실행 슬롯 분리**: VM 연산을 사용하는 `deliver` 코디네이터는 맥북의 무거운 로컬 실행 슬롯(`locks/run-slot-*.lock`, 기본 1개)과 분리된 경량 코디네이터 슬롯(`locks/vm-deliver-slot-*.lock`)을 사용합니다. 따라서 다른 로컬 실행이 맥에서 진행 중이어도 VM 위임 `deliver`는 대기하지 않고 즉시 시작되며, `auto` 모드에서 `gui-*`나 macOS 명령 등으로 로컬 실행으로 폴백하는 단계가 생길 때만 해당 단계 동안 로컬 `run-slot`을 획득합니다. 실제 VM 연산 동시성은 Linux VM 쪽 `OMB_VM_CAPACITY`가 제어합니다.
- **원격 종료 확인**: SSH가 끊긴 뒤 `review:remote`가 남으면 아래 명령으로 종료 영수증만 대조할 수 있습니다.

```sh
omb-runner ownership reconcile-remote --repo-id "$id" --pr "$pr" --generation "$gen" --operation-id "$unit" [--vm-host "$host" [--vm-ssh-config "$cfg"]]
```

기존 단발 스크립트 `omb-vm-merge-gate`는 하위 호환을 위해 유지됩니다.

### 로컬 검수기의 병렬도

`deliver`는 실행 중인 운영 Runner가 확정한 `OMB_MAX_PARALLEL_VERIFIERS`를 신뢰 기준 검수기에 전달합니다. 프로세스 환경변수, 허용된 `host.env` 값, 기본값 1 순으로 결정합니다. 상한이 2 이상이면 두 Finder가 동시에 실행될 수 있습니다. 공급자별 직렬화와 자원 제한은 그대로 적용됩니다. 종합 검수는 두 Finder가 완료된 뒤 시작합니다. 이 설정은 푸시 전 시험 명령의 병렬 실행을 변경하지 않습니다.

## 실행 제어

`CODEX_THREAD_ID` 또는 `CODEX_SESSION_ID`가 있으면 기본값으로 사용합니다. 그 외에는 담당 세션 하나에 고유한 `--owner-session` 값을 사용합니다. 세션을 연결한 채 다른 터미널에서 아래 명령을 각각 필요한 시점에 실행합니다. 실제 소유자가 활동하는 동안에만 180초가 되기 전에 갱신합니다. 요청의 작업, SHA, 승인 범위와 검수 근거를 확인한 후 해당 요청 ID를 한 번만 확인합니다. 자동 응답이나 주기적 갱신 작업을 등록하지 마세요. 명시적 `--detached`는 세션이 없어져도 독립적으로 계속할 의도가 있는 경우에만 사용합니다.

```sh
omb-runner ownership status --repo-id "$id" --pr "$pr" --history
omb-runner ownership pulse --repo-id "$id" --pr "$pr" --generation "$gen" --owner-session "$session"
omb-runner ownership ack --repo-id "$id" --pr "$pr" --generation "$gen" --owner-session "$session" --operation-id "$request"
omb-runner ownership stop --repo-id "$id" --pr "$pr" --generation "$gen"
```

중단된 세대와 만료된 세대는 새 작업을 시작할 수 없습니다. 전송 응답이 유실되면 해당 원격 결과가 확인될 때까지 재시도를 막습니다. 정확한 작업 ID에 대해 `ownership reconcile`을, 후보 상태만 게시된 경우에는 `ownership reconcile-pair`를 사용합니다. 두 명령 모두 `--repo-id`, `--pr`, `--generation`, `--operation-id`가 필요합니다. 미확인 결과가 남으면 원격 상태와 이력을 조사하세요. DB나 잠금 파일을 삭제하지 마세요. 이전 실행이 종료되고 명시적으로 정지된 세대만 `--takeover "$gen"`으로 인수할 수 있습니다.

### 하위 실행 종료와 인수

소유권을 가진 로컬 검수와 수리 명령은 세대별로 등록됩니다. 본 작업은 등록 후에만 시작합니다. 중단 또는 세션 만료가 확인되면 새 실행과 전송을 차단하고, 각 실행자가 자신이 만든 그룹을 정리합니다. 저장된 PID만 보고 신호를 보내지 마세요. 검수기 자체는 해당 기준 커밋을 유지합니다.

- `ownership status --history`에서 `generation`, `groups`, `remaining_groups`, `cleanup_pending`, `pending`, `publication`을 함께 확인합니다. `stopping`은 정리 중입니다. 만료된 세대는 명시적으로 `ownership stop`을 요청하세요. 중단이 확인되기 전에는 인수할 수 없습니다.
- 이전 명령이 끝나고 `stopped`, 남은 그룹 0개, 미확인 전송과 부분 게시 없음이 확인되면 그 세대 번호를 `--takeover`에 지정합니다. PID 재사용, 권한 부족 등으로 종료를 증명할 수 없으면 인수를 보류합니다. 이전 세대의 판정과 한도는 자동으로 초기화되지 않습니다.
- VM 게시 경로는 동일한 호스트와 작업 ID로 발급한 하위 실행 종료 확인을 기다립니다. SSH가 끊긴 뒤 `review:remote`가 남으면 원래의 고정 호스트와 `groups`에 표시된 `unit`으로 아래 명령을 실행하세요. 이 명령은 종료 기록만 대조합니다. 검수 실행, 상태 게시, 병합을 수행하지 않습니다. 증거가 없으면 원격 실행과 기록을 확인할 때까지 인수할 수 없습니다.

```sh
omb-vm-merge-gate "$pr" --host "$host" --publish --takeover "$gen" --reconcile-review "$unit"
```

`$host`에는 중단된 작업의 `groups`에 기록된 SSH 별칭을 지정합니다. 처음 실행할 때 별도 SSH 설정 파일을 썼다면 같은 `--ssh-config`를 지정합니다.

검수 전용 VM 호출과 별도 작업 지시에는 게시 소유권을 부여하지 않습니다. 이 기능을 도입하기 전의 실행에는 그룹 등록 기록이 없으므로 인수 전에 이전 작업기와 하위 실행의 종료를 별도로 확인해야 합니다.

## 병합 조건

후보와 head의 최신 성공 상태 ID가 저장된 한 쌍과 일치해야 합니다. 이 저장소에서는 해당 head와 기준 SHA에 연결된 최종 CI의 후보 확인, Ubuntu와 macOS 시험이 모두 통과해야 합니다. 엄격한 최신 기준 검사와 우회 권한이 없는 보호 규칙을 재확인합니다. 병합 요청은 검수한 head에 고정합니다.

## 로컬 deliver의 푸시 전 단계

이 저장소에서는 기준 SHA로부터 격리한 Runner가 병합 검수를 수행합니다. 다른 저장소에서는 운영자가 설치한 `~/.local/share/omb-runner/reviewer`의 깨끗한 Runner 체크아웃을 사용합니다. 이 체크아웃의 HEAD가 저장된 `origin/main`과 일치해야 합니다.

1. `deliver --authorize` 실행의 수정 커밋과 기준 브랜치 동기화 커밋은 `DELIVER_PREPUSH`로 들어갑니다. 승인 대상 두 종류, 필요한 `slice`와 `pr` 명령, 동반 파일, 저장소 규칙을 한 번에 계산합니다.
2. `PAUSED_APPROVAL`이면 `status --run-id "$run"`에서 `pending_prepush`의 경로와 SHA를 검토합니다. `approve --run-id "$run" --approval-kind control_plane` 또는 `--approval-kind protected_spec`으로 요청된 항목 하나만 승인합니다. 생략하면 표시된 첫 항목만 승인합니다. 구버전 대기도 이전에 표시된 항목에 한합니다. 승인 명령은 전이를 먼저 저장합니다. `--run-now`를 생략하면 `resume --run-id "$run"`으로 다시 구동합니다.
3. 모든 필수 시험과 규칙이 통과하면 검증 기록을 저장합니다. 이어 소유자, 원격 브랜치와 기준 SHA, 로컬 커밋과 트리, 승인 범위, 시험 로그를 다시 검사한 뒤 전송합니다. 시간 초과나 불완전한 시험 기록으로 `prepush_checks_incomplete`가 표시되면 로그를 확인한 뒤 같은 실행에서 `approve --run-id "$run" --run-now`로 검사만 재시도할 수 있습니다. 이때 파일 변경 승인은 추가되지 않습니다. 다른 세대에서는 시험을 다시 합니다. 이전 전송이 확인됐다면 로컬 체크포인트만 복구합니다.
4. 푸시 뒤에는 새 시험 병합 후보를 별도로 검수합니다. 이 후보에 대한 보호 명세 승인이 요청되면 후보의 파일과 변경 내용을 다시 확인하세요. 수정 횟수는 DB를 바꿔도 PR 총한도 안에서만 허용됩니다. 세션 연결 실행은 자동 `resume --due` 대상에서 제외됩니다.

## 중단된 검수 인수와 최종 병합

`adopt-verification`은 기존 실행자의 종료, 미전송 변경 유무, 원격 SHA와 정책, 후보 작업 트리의 등록·커밋·변경 여부를 확인하고 구버전 검수 결과를 보존한 채 새 검수를 시작합니다. `--park`를 붙이면 인수만 기록합니다. 이후 명시적으로 승인할 때 최신 기준에서 다시 동기화합니다. 첫 검수에서 아직 만들지 않은 `branch-rw`는 수리 또는 기준 동기화 때까지 생성을 미룹니다. 동기화 기록과 대상이 일치하고 수리·푸시 이력 및 Git 작업 트리 등록이 없을 때만 생성 전으로 인정합니다. 생성 여부를 기록하지 않던 구버전은 첫 동기화 한 건만 허용합니다. 이미 생성한 트리는 등록, HEAD, 변경 여부를 대조합니다. 트리 유실, 경로 변경, 링크, 미전송 작업이 있으면 인수를 중단합니다. 실패 시 최신 소유권 세대를 확인하고 원인을 점검하세요. 실행 DB가 다르면 최초 실행과 같은 전역 `--state-dir` 및 `--db` 옵션을 명령 이름 앞에 붙입니다.

```sh
omb-runner adopt-verification --run-id "$run" --authorize --owner-session "$session" --takeover "$gen" \
  --expected-base "$base" --expected-head "$head" --expected-candidate "$candidate"

omb-runner merge-verified --pr "$pr" --after-pr "$previous" --authorize --owner-session "$session" \
  --expected-base "$base" --expected-head "$head" --expected-candidate "$candidate"
```

첫 명령은 소유자가 등록된 실행을 명시적으로 중지한 경우의 예입니다.
`ownership status`에서 `stopped`와 정리 완료를 확인하고 그 세대 번호를 `$gen`에 넣습니다.
소유권이 등록된 적 없는 `unclaimed` 실행은 `--takeover "$gen"`을 생략합니다.

마지막 명령은 이 저장소에서 저장된 검수 근거, 게시 기록, 최종 CI를 확인하고 병합합니다. 순서 지정이 필요한 경우 `--after-pr`로 선행 PR의 병합을 확인합니다. 검수 또는 게시가 끝났다는 사실만으로는 병합되지 않습니다.

### 중단된 로컬 단계 확인

`status --run-id "$run"`의 `delivery_interruption`은 실행자가 중단을 기록한 시점의 단계, 세대, 남은 그룹과 미완료 여부를 표시합니다. 강제 종료 때 이 기록이 없을 수도 있습니다. 최종 종료 여부는 소유권 기록에서 다시 확인합니다. 검수 중단은 완료나 추가 수리로 처리하지 않습니다. 실행을 인수하면 이전 검수 ID와 중단 기록은 이력에 남습니다.

검수를 통과한 실행이 후보 상태만 게시하고 `DELIVER_PUBLISH`에서 중단되면 소유권 기록을 확인합니다. 미확인 전송에는 먼저 `ownership reconcile`을 사용합니다. `ownership reconcile-pair`로 후보 게시를 대조한 후 같은 실행과 DB에서 `resume --run-id "$run" --takeover "$generation"`으로 중단된 세대를 인수합니다. 원래 세션이 연결된 실행은 세션을 연결해서 인수해야 합니다. 기존 검수 근거와 현재 PR·기준·후보·게시 ID가 일치하면 후보 상태를 재사용하고 누락된 head 상태만 게시합니다. 새 검수나 수리 횟수를 소비하지 않습니다.

### 수리 승인 전 사전 시험 재검수

사전 시험에서 같은 기준·헤드·후보·정책·계획·검수기 조합의 통과 기록과 실패가 충돌하거나, 완료된 unittest의 단언이 내부 시간 초과를 보고하면 Runner가 수리를 보류합니다. 개별 시험명이나 임의 로그 메시지로 실패를 무시하지 않습니다. 시작 오류, 불완전한 집계, 외부 시간 초과, 서로 다른 유형의 실패가 섞인 경우에는 자동 진행을 차단합니다. 정상적으로 집계된 일반 단언 실패와 독립 검수의 수정 지적은 기존 수리 절차를 따릅니다.

`preflight_recheck_required`로 보류되면 `status --run-id "$run"`의 `pending_preflight_recheck`에서 원래 검수 ID, 실패한 명령과 하위 사례, 이전 결과, 정책 대상과 로그를 대조하세요. 사전 시험 기록이 없거나 내용이 달라지면 수리를 승인하지 마세요. 보류를 해제할 때는 기존 수리 지시를 유지하고 다른 승인과 분리합니다.

```sh
omb-runner approve --run-id "$run" --owner-session "$session" --confirm-recheck "$review_id" --run-now
```

**도입 전에 이미 수리 요청이 발행된 경우** 해당 요청에 응답하기 전에 명시적으로 중지했고 실행 그룹과 전송이 모두 정리된 경우에만 아래 명령으로 인수합니다. `ownership status --history`의 마지막 수리 요청 ID·판정 해시와 원래 실행 당시 확보한 세 SHA, 명령 순서대로 계산한 로그의 SHA-256, 저장된 `human_note` 문자열의 UTF-8 SHA-256이 필요합니다. 로그가 여럿이면 `--expected-log-sha256`을 반복합니다. 이미 승인했거나 예산을 예약한 작업, 미전송 작업은 인수할 수 없습니다.

```sh
omb-runner adopt-verification --run-id "$run" --owner-session "$session" --takeover "$stopped_generation" \
  --expected-base "$base" --expected-head "$head" --expected-candidate "$candidate" \
  --recheck-request "$operation_id" --expected-review-sha256 "$review_sha256" \
  --expected-log-sha256 "$log_sha256" --expected-note-sha256 "$note_sha256" --authorize --park
```

정상 인수 시 종료 코드는 11입니다. 두 장부에 인수 정보를 기록하는 도중 중단됐다면 동일한 인수 명령을 다시 실행해 미완료 인수를 마무리합니다. 승인 전후에 원래 근거와 작업 트리를 다시 확인합니다. 새 검수 시작은 호스트의 PR별 장부에서 같은 입력에 한 번만 허용합니다. 실행 ID나 소유 세대가 바뀌어도 재검수 기회는 늘어나지 않습니다. 승인된 재검수 도중 할당량에 걸리면 같은 검수의 재개만 가능합니다. 시험이 다시 실패하거나 대상·검사 수가 달라지면 중지하고 원인을 조사하세요. 사전 시험이 통과해도 새 필수 독립 검수와 최종 게이트를 완료해야 수리나 게시를 진행할 수 있습니다.

### 시험 명령 자체가 시간 초과로 종료된 경우

완료된 단언 실패와 구분합니다. 신뢰한 검수기의 시험 명령 하나에 `timed_out=true`와 종료 코드 `-1`이 함께 기록되고, 실행 시작·제한 시간·종료·원본 로그와 검수 DB가 일치할 때만 검수 전용 기회를 보류합니다. 미시작, 로그 누락, 다른 실패와의 혼합, 독립 검수 결과가 이미 있는 경우는 이 절차로 진행하지 않습니다. 브랜치 수정과 푸시, 수리 예약, 자동 병합은 허용되지 않습니다. 수리 잔량 0도 유효합니다.

`pending_preflight_recheck.kind`가 `command_timeout`이면, 고정된 후보에서 해당 명령의 unittest 시험 목록을 동일한 정책과 이미지로 따로 확인합니다. 잘린 로그에서 시험 수를 추정하지 마세요. 같은 소유 세션에서 원본 검수 ID와 확인한 시험 수로 승인합니다.

```sh
omb-runner approve --run-id "$run" --owner-session "$session" --confirm-recheck "$review_id" --expected-tests "$count" --run-now
```

**이전 버전에서 푸시 후 이미 종료된 경우** 전송이 확인되고 소유자가 반환된 `BLOCKED` 실행만 아래 절차를 사용합니다. 원본 실행과 같은 상태 DB·디렉터리 및 소유 세션을 사용하고, 원본의 검수 ID와 확인한 로그의 SHA-256을 고정합니다. `inspect-timeout`은 인수 기록을 생성하지 않습니다. 반환된 근거와 기존 수리 장부를 대조한 뒤 `evidence_sha256`을 사용합니다.

```sh
set -- --run-id "$run" --owner-session "$session" --repo-id "$id" --pr "$pr" --expected-generation "$generation" \
  --expected-base "$base" --expected-head "$head" --expected-candidate "$candidate" \
  --expected-review "$review_id" --expected-log-sha256 "$log_sha256" --expected-tests "$count"
omb-runner inspect-timeout "$@"
omb-runner adopt-timeout "$@" --expected-evidence-sha256 "$digest" --successor "$child" --authorize
omb-runner resume --run-id "$child" --owner-session "$session"
```

원본은 종료 상태로 보존합니다. 인수 도중 중단되어 장부에 `preparing`이 남으면 정확히 같은 인수 명령만 마무리할 수 있습니다. 인수가 끝나면 후속 실행이 `INIT`에서 대기합니다. 미리보기 후 `armed`로 준비하고 첫 시험 프로세스에 시작 신호를 보내기 직전에 `started`로 기록합니다. 이 기록은 실행 ID와 상태 DB를 바꾸어도 유지됩니다. 같은 입력에 대해 별도의 `deliver --no-fix` 실행과 로컬 및 VM 병합 검수도 새 시험을 시작하지 못합니다. 집계·실행 범위 또는 장부가 변하거나, 다시 중단되거나, 새 지적이 나오면 자동 진행하지 않습니다. 시험과 독립 검수를 모두 통과한 새 결과만 후보와 헤드의 성공 상태를 게시할 수 있습니다. 병합에는 별도 필수 검사와 최종 대상 확인이 필요합니다.

## 읽기 전용 재검수의 지적을 수리 실행으로 넘기기

명령 시간 초과 뒤 허용한 재검수에서 **공식 시험이 모두 통과하고 독립 검수 두 단계와 종합 검수가 모두 완료되어 지적으로 차단된 경우**에만 사용합니다. 재검수는 종료되고 소유권과 자원을 반환해야 합니다. 시험 중단·실패, 누락되거나 변한 검수 근거, 미검증 항목, 기존 성공 판정, 미확인 전송, 남은 수리 예산이 있으면 이 경로로 수리를 추가할 수 없습니다. 처음부터 `--no-fix`로 시작한 요청도 제외됩니다.

같은 소유 세션과 상태 DB·디렉터리를 사용합니다. 종료된 **재검수** 실행 ID와 세대, 새 검수 ID, 실패 판정의 `review_sha256`, 공식 시험 로그별 SHA-256, 기준·헤드·후보와 현재 PR 장부 버전을 고정합니다. 명령이 여러 개면 검수 계획 순서대로 `--expected-log-sha256`을 반복합니다.

```sh
set -- --run-id "$recheck" --owner-session "$session" --repo-id "$id" --pr "$pr" --expected-generation "$generation" \
  --expected-base "$base" --expected-head "$head" --expected-candidate "$candidate" \
  --expected-review "$review_id" --expected-review-sha256 "$failure_sha256" \
  --expected-log-sha256 "$log_sha256" --expected-pr-version "$version"
omb-runner inspect-reviewed-failure "$@"
```

조회 결과에서 검수 단계별 근거와 시험 집계, 기존 수리 이력을 대조합니다. 해당 PR에 한해 1회 추가 승인을 받은 뒤 조회한 `evidence_sha256`과 새 실행 ID, 고유한 변경 ID, 전체 수리 지시문을 전달합니다.

```sh
omb-runner adopt-reviewed-repair "$@" --expected-evidence-sha256 "$digest" \
  --successor "$repair" --change-id "$change" --note="$instructions" --authorize
omb-runner resume --run-id "$repair" --owner-session "$session"
```

인수 중 `preparing`에서 멈추면 같은 인수 명령으로만 마무리합니다. `ready`이면 이미 PR 한도 변경과 후속 실행의 예산 등록이 끝났습니다. 기존 실행과 검수 기회 사용 기록은 유지합니다. 후속 실행은 실패 판정과 지적 원문을 `FIX_LOOP`으로 넘깁니다. 소유자가 해당 수리 요청을 확인하고 실제 수리를 시작할 때만 1회를 사용하고 `admitted`가 됩니다. 이전 후보에서 시험이나 검수 기회를 더 쓰지 않습니다.

기존 헤드 바로 위의 커밋 하나만 푸시할 수 있습니다. 원래 검수 근거와 대상이 유지되고 푸시 전 검사와 필요한 승인이 끝나야 전송합니다. 전송이 확인된 뒤에만 `pushed`로 기록하고 새 후보를 처음부터 검수합니다. 상태 게시와 최종 병합은 기존 절차를 따릅니다.

## 중지한 푸시 전 커밋에 추가 결함을 기록하기

이 절차는 운영자가 고정한 `comparison-purpose-v2` 검증에서 재현되는 실행 목적 오류에만 사용합니다. 원래 실행은 수리 예산을 모두 사용한 채 `DELIVER_PREPUSH`에서 명시적으로 중지돼 있어야 합니다. 원격 헤드부터 마지막 로컬 커밋까지의 계보와 각 실행에 등록된 깨끗한 작업 트리를 보존하세요. 전송 대기나 승인이 남았거나 프로세스 그룹의 종료를 확인하지 못하면 진행할 수 없습니다. 기존에 끝나지 않은 공식 시험의 결과는 그대로 둡니다.

고정된 기준과 헤드, 병합 후보, 원본 실행과 세대, 로컬 커밋과 트리, 푸시 전 계획 해시, 현재 PR 장부 버전을 준비합니다. 모든 명령에서 같은 상태 디렉터리와 DB를 사용하세요. 아래 예시는 Bash와 zsh 배열을 사용합니다.

```sh
pins=(--run-id "$old_run" --repo-id "$id" --pr "$pr" --takeover "$gen"
      --owner-session "$session" --expected-pr-version "$version"
      --expected-base "$base" --expected-head "$head" --expected-candidate "$candidate"
      --expected-proposal "$local_commit" --expected-tree "$tree")
omb-runner inspect-prepush "${pins[@]}"
```

`inspect-prepush`는 중지한 실행의 대상과 푸시 전 계획을 조회합니다. 새 수리나 전송 승인을 만들지 않습니다. 출력의 `pins.plan_sha256`을 대조하세요. 이전 수리를 잇는 경우에는 `pins.prior_sha256`도 확인해 아래 명령 모두에 전달합니다. 직전 수리의 동의 내역과 사용 기록, 소유 세대와 중지 상태, 기존 로컬 커밋에서 직계 자식 하나만 추가한 이력을 확인합니다.

```sh
pins+=(--expected-plan-sha256 "$plan")
if [ -n "${prior:-}" ]; then pins+=(--expected-prior-sha256 "$prior"); fi
omb-runner hold-prepush "${pins[@]}"
```

근거 해시를 생략한 `hold-prepush`는 진단만 수행합니다. 운영자가 고정한 Docker 이미지를 로컬에서 사용합니다. 네트워크와 쓰기 가능한 호스트 마운트는 제공하지 않습니다. 기준 커밋의 시험 도구와 대상 커밋의 Runner 소스를 Git에서 읽고, 예시 정책과 대조 기록으로 검수 미리보기만 수행합니다. 후보 정책의 명령을 실행하거나 모델을 호출하지 않습니다. 최초 수리는 정상 세 가지를 연결하고 컴파일 대상, 일반 인수, 입력 데이터, 다른 이름을 거부해야 합니다. 이 중 처음 세 거부 사례에서만 오판이 재현될 때 수리를 요청합니다.

이전 수리를 인수할 때는 직전 1회분을 모두 사용했고 전송 기록과 통과 증명이 없어야 합니다. 구버전 판정은 당시의 검증기와 사례 해시로 이력만 확인합니다. 새 검증기는 31건의 미리보기에서 입력 미전달 6건과 구형 명령 호환 범위 3건이 정확히 재현될 때만 추가 보류를 허용합니다. 별도의 고정 Git 파일을 Docker에서 실행해 표식 및 의도한 종료 코드가 두 정상 경로에서만 나오는지도 확인합니다. 불일치 원인이 다르거나 실행할 수 없으면 중단합니다.

반환된 `finding`의 대상, 기대값과 관측값을 직접 대조해 `evidence_sha256`을 고정합니다. 기록하면 같은 PR의 일반 인수나 단순 재개로 해당 커밋을 전송할 수 없습니다. 직전 승인은 원본 그대로 별도 보관하고 새 보류를 같은 트랜잭션에서 기록합니다. 이 시점까지 수리 예산은 변하지 않습니다.

```sh
omb-runner hold-prepush "${pins[@]}" --expected-evidence-sha256 "$finding"
```

**해당 PR에 한해 수리 1회를 별도로 승인받은 후에만** 새 실행 이름과 고유한 증액 ID를 지정합니다. 인수가 도중에 끊겨 `preparing`이 남으면 같은 입력과 세션으로 다시 실행합니다. 이미 완료한 승인은 다시 처리하지 않습니다. 기존 예약과 원본 실행 이력을 유지하고, 잔여량이 0인 PR에 1회를 부여하면서 후속 실행의 한도를 1회로 묶습니다. 다른 PR과 실행에 사용할 수 없습니다.

```sh
omb-runner adopt-prepush "${pins[@]}" --expected-evidence-sha256 "$finding" \
  --successor "$new_run" --change-id "$change" --note "$instructions" --authorize
omb-runner resume --run-id "$new_run" --owner-session "$session"
```

인수 결과는 `INIT`과 일시 정지된 소유자입니다. 재개하면 정상 작업자 선택과 자원 확보를 거쳐 수리 요청을 보냅니다. 제어 세션에서 세대와 요청 ID, 원본 커밋, 지시와 근거의 해시를 확인하고 승인하세요. 잔여량은 실제 수리 요청을 수락할 때 차감합니다. 기존 수정본을 직접 부모로 하는 새 커밋 한 개에 한해 누적 변경 검사와 31건의 미리보기 및 고정 표식 5건의 회귀 검증을 새로 수행합니다. 검증 자체를 완료하지 못하면 사유를 확인한 뒤 같은 커밋에 대해 검증만 재시도할 수 있습니다. 푸시 승인은 별개입니다.

### 보조 대조의 실행 목적

운영자가 고정한 버전 2 계약의 각 `controls` 항목에는 `purpose`를 지정합니다. `unittest`는 Python unittest 모듈을, `script`는 지정한 파일을, `git-stdin`은 지정한 Git 파일을 Python 표준 입력으로 실행하는 경우입니다. `experiments`는 `unittest`, `assessment`는 `git-stdin`이어야 합니다. 버전 1은 명령과 항목으로 목적을 확정할 수 있을 때만 사용합니다. 기존 `docker run IMAGE unit`은 버전 1의 `positive` 대조에 한해 허용합니다. `git-stdin`은 지정 Git blob, Docker 이미지 앞의 독립된 `-i` 또는 `--interactive` 옵션, Python의 첫 실행 대상 `-`를 모두 확인합니다. 라벨의 값이나 Python 인수에 들어간 옵션 문자열은 인정하지 않습니다. 불명확한 자료는 새로 생성하세요.

운영 Runner는 신뢰하는 기준 Runner의 미리보기와 대조 계약, 후보 프로필에 있는 명령의 원문 해시와 목적을 확인합니다. 재개와 판정 사용 시에도 동일한 입력을 요구합니다. 공식 시험, 두 독립 검수와 종합 판정의 요건은 유지합니다.
