# 서울 Spot에서 Linux 검증 실행

맥에서 `omb-runner`를 실행합니다. 실행 DB, 승인, 모델 선택, 코드 수정, 검수 판정,
불변식 검사와 최종 게이트는 맥에 남습니다. `--spot-checks`를 생략하면 종전 경로를 사용합니다.

## 적용 범위

- `start`의 작업 계획에 있는 `verification`, `review`의 `--test-cmd`, 적용된
  `verification_policy`의 `test_commands`에만 적용합니다. 같은 명령이 별도 검수자의
  격리 테스트에도 지정됐다면 그 검수자는 기존 절차대로 실행합니다.
- 운영자가 Linux에서 여러 번 실행해도 안전하다고 지정한 **신뢰된 코드와 명령**만 사용하세요.
  테스트·린트·빌드 확인에 적합합니다. 매번 빈 작업 폴더에서 시작합니다.
  명령을 이어서 실행해야 한다면 `build && test`처럼 하나로 등록하세요.
  종료 상태와 로그만 돌아옵니다. 빌드 산출물은 보관하지 않습니다.
- 맥 전용 검사와 Git 이력이 필요한 검사는 `local_commands`에 넣습니다.
  양쪽 모두에 없거나 중복된 명령은 차단합니다. 검증할 커밋과 호스트의 허용 목록을 분리합니다.
- 검증 명령이 저장소 스크립트를 실행할 수 있습니다. 허용 목록은 샌드박스가 아닙니다.
  외부 기여자의 검토 전 코드, 배포, 게시, 푸시, 비가역적 변경, GUI 조작을 보내지 마세요.
  공식 `merge` 검수와 `deliver`에는 적용할 수 없습니다.

## 호스트와 VM 준비

1. 맥에 Python 3.11 이상, Git, OpenSSH, `gcloud`와 기존 Runner 도구를 준비합니다.
   운영자가 선택한 프로젝트에서 폐기용 VM 생성·조회·게스트 속성 읽기·삭제와
   지정된 일반 VM 조회·시작 권한이 필요합니다. 이 기능은 IAM, 방화벽, 프로젝트 메타데이터를 변경하지 않습니다.
2. 기본 VPC에서 맥이 외부 IPv4로 SSH 접속할 수 있어야 합니다. 신뢰할 수 있는 출발지에서만 SSH를 허용하세요.
   c·a존에는 이름을 지정한 이미지로 `e2-standard-8`과 30GB `pd-balanced` 부팅 디스크를 만듭니다.
   서비스 계정을 연결하지 않고 프로젝트 공통 SSH 키를 차단합니다. VM별 메타데이터 공개 키와
   [게스트 속성에 게시되는 SSH 호스트 키](https://docs.cloud.google.com/compute/docs/metadata/manage-guest-attributes)를 사용합니다.
   OS Login 강제 환경은 이 접속 방식을 지원하지 않습니다.
3. 이미지에 Python 3.11 이상, bash, Google 게스트 에이전트와 필요한 빌드·테스트 도구를 설치해 두세요.
   부팅 시 새 Ed25519 호스트 키를 게시해야 합니다. 운영 비밀, 개인 계정, 기존 SSH 호스트 키가 포함된 이미지를 사용하지 마세요.
4. b존에는 동일 사양의 일반 Runner가 필요합니다. 미리 전용 공개 키를 등록하고, 별도로 확인한
   인스턴스 숫자 ID와 SSH 호스트 공개 키를 고정합니다. 해당 사용자의
   `~/Developer/agent_machinery/runner/state` 디렉터리를 사용하는 Runner와
   [유휴 종료 스크립트](scripts/vm-idle-autostop.py)를 함께 갱신하세요. 스크립트를 루트 소유의
   경로(예: `/usr/local/sbin/omb-vm-idle-autostop`)에 설치한 뒤 기존
   `omb-idle-autostop.service`의 `ExecStart`가 그 경로를 사용하도록 수정하고 `systemctl daemon-reload`를 실행합니다.
   `ExecStart`에 `--user`로 Runner의 Linux 계정을 지정하고 기존 `--idle-minutes` 설정을 유지합니다.
   b존 SSH 세션은 묶음 시작부터 연결 종료까지 상태 디렉터리의 공유 잠금과
   `locks/run-slot-0.lock`의 배타 잠금을 유지합니다. 원격 검사 사이에 맥에서 실행하는 검사도 포함합니다.
   유휴 종료 스크립트는 상태 디렉터리에 배타 잠금을 잡은 상태에서 종료 여부를 확인합니다.
   종료가 예약되면 `/run/omb-runner-poweroff.pending`으로 다음 부팅까지 새 검사를 차단합니다.
   이미 켜져 있으면 그대로 사용하고, 정지 상태면 고정한 인스턴스 숫자 ID로 시작합니다. 이 경로는 공유 VM을 중지하거나 삭제하지 않습니다.
   조회 응답에서 `provisioningModel`을 생략한 일반 VM은 허용하지만 `preemptible=true`이거나 Spot VM이면 거부합니다.
5. 맥의 저장소 바깥에 아래 두 파일을 만듭니다. 각 파일은 본인 소유의 일반 파일이어야 하며
   `chmod 600`을 사용하세요. 예시 프로젝트·이미지·경로·VM·키·요금은 실제 운영 값으로 교체하세요.

### `~/.config/omb-runner/spot.json`

```json
{
  "project": "example-project",
  "repo": "/absolute/path/to/agent_machinery",
  "image": "projects/example-project/global/images/runner-linux-20261201",
  "user": "runner",
  "key": "/absolute/path/to/.ssh/runner_ed25519",
  "standard": "example-runner",
  "standard_id": "1234567890123456789",
  "standard_key": "ssh-ed25519 REPLACE_WITH_VERIFIED_HOST_PUBLIC_KEY",
  "commands": [
    "cd runner && env -u OMB_DIFF_BASE PYTHONPATH=src python3 -B -m unittest discover -s test -p test_experiment_events.py"
  ],
  "local_commands": [
    "cd runner && if [ -n \"$OMB_DIFF_BASE\" ] && parallel_unittest=$(git --no-replace-objects show \"${OMB_DIFF_BASE}:runner/scripts/parallel_unittest.py\") && [ -n \"$parallel_unittest\" ]; then exec env -u OMB_DIFF_BASE python3 -I -B -c \"$parallel_unittest\"; else exec env -u OMB_DIFF_BASE PYTHONPATH=src python3 -B -m unittest discover -s test; fi",
    "git diff --check \"$OMB_DIFF_BASE\""
  ],
  "spot_rate": 180000,
  "standard_rate": 350000,
  "reuse": true
}
```

위 `local_commands`에는 이 저장소의 PR 규칙 `runner integration`을 넣었습니다.
기준 커밋에서 병렬 시험 스크립트를 읽기 때문에 Git 이력이 있는 로컬에서 실행합니다.
Spot 예제는 Git 이력이 필요 없는 실험 이벤트 시험만 선택합니다.
허용 목록은 공백과 따옴표까지 전체 명령을 비교합니다. 기준 정책이 바뀌면 신뢰하는
기준 커밋의 `.omb-runner.json`에서 실행할 명령을 검토하고 허용 목록을 갱신하세요.

`repo`는 심볼릭 링크를 해소한 단일 체크아웃 경로입니다. `key`는 비대화식 SSH에 쓸 전용 키 경로입니다.
같은 경로에 `.pub`를 붙인 파일도 준비합니다. 개인 키 내용은 설정에 적지 마세요.
요금 단위는 VM 한 대의 시간당 백만분의 1달러입니다. 예시 180000은 시간당 $0.18입니다.
[Spot 가격](https://cloud.google.com/spot-vms/pricing)과 일반 VM 단가를 확인해 갱신하세요.
이미 시작한 실행은 설정 변경을 감지하면 차단됩니다.

### `~/.config/omb-runner/spot-budget.json`

```json
{
  "project": "example-project",
  "month": "2026-12",
  "other_micro_usd": 15000000
}
```

UTC 기준으로 매달 갱신합니다. `other_micro_usd`는 이 맥의 Runner가 기록한 계산 비용을 제외한
프로젝트의 월 예상 총액입니다. 디스크·IP·네트워크·백업·API·다른 호스트의 사용액을 포함하세요.
예시 값은 $15입니다. 실제 Cloud Billing과 자동으로 연동하지 않습니다.

## 미리보기와 실행

원격 디스패치(`omb-vm dispatch`)가 활성화된 Mac 설치 환경에서는 `origin` 원격이 있는 체크아웃에서
`omb-runner` 래퍼를 실행하면 CLI 인자(`--preview-policy`, `--spot-checks`)를 처리하기 전에 기존 VM을 켜고
저장소를 동기화합니다. 미리보기와 Spot 실행은 `OMB_EXEC_TARGET=local`을 지정하거나
(래퍼에서는 `--local` 플래그도 가능) 체크아웃의 `runner/bin/omb-runner`를 직접 호출해 맥에서 실행하세요.
Spot 요청을 자동으로 분기하려면 아래 선택적 연동을 사용하세요.

`verification_policy`가 있는 저장소에서 먼저 계획을 확인합니다. 이 단계에서는 VM을 조회하거나 시작하지 않으며 비용도 예약하지 않습니다.

```sh
OMB_EXEC_TARGET=local omb-runner review --repo "$PWD" --base origin/main --stage pr \
  --spot-checks normal --preview-policy
```

위 규칙만 선택하면 `local_only`입니다. 개발 중 별도 Linux 확인이 필요하면
추가 시험을 지정해 두 경로를 함께 미리 봅니다. 아래 예제는 검증을 실행하지 않습니다.

```sh
OMB_EXEC_TARGET=local omb-runner review --repo "$PWD" --base origin/main --stage pr \
  --test-cmd 'cd runner && env -u OMB_DIFF_BASE PYTHONPATH=src python3 -B -m unittest discover -s test -p test_experiment_events.py' \
  --spot-checks normal --preview-policy
```

`spot_preview.commands`에서 명령별 `local`, `spot`, `blocked`를 확인합니다.
`spot_preview.status`가 `unconfigured` 또는 `command_not_allowed`라면 설정부터 수정하세요.
미리보기는 허용 목록과 예상 요금만 확인합니다. 실제 실행 시 체크아웃·호스트·승인·비용을 다시 검사합니다.
`start --preview-policy`의 작업 계획에 `verification`을 지정하면 비어 있지 않은 명령 문자열의 목록이어야 합니다.

다음 명령은 **실제 비용이 발생할 수 있습니다**. 검증 계획을 확인한 뒤 필요한 명령 하나를 선택하세요.

```sh
OMB_EXEC_TARGET=local omb-runner review --repo "$PWD" --base origin/main --stage pr --spot-checks normal \
  --test-cmd 'cd runner && env -u OMB_DIFF_BASE PYTHONPATH=src python3 -B -m unittest discover -s test -p test_experiment_events.py'
OMB_EXEC_TARGET=local omb-runner start --repo "$PWD" --plan /path/to/plan.json --task-id TASK-001 \
  --spot-checks urgent --authorize
```

실행 중에는 다음 순서를 따릅니다.

1. 깨끗한 HEAD에서 Git이 추적하는 일반 파일만 읽고 객체 ID와 실행 비트를 확인합니다.
   수정·미추적 파일, 링크, 서브모듈, 10만 파일 초과, 합계 128 MiB 초과는 차단합니다.
   Linux Spot 검사가 예정된 `start`는 작업자 프롬프트에 변경 허용 경로를 커밋하라는 지시를 추가합니다.
   `start`에서는 새 커밋, 깨끗한 체크아웃, 보고한 커밋과 HEAD의 일치, 변경 허용 경로와 커밋된 파일의 일치를
   확인한 뒤 비용을 예약하고 소스를 전송합니다. 이 검사에 실패하면 설정된 재시도 횟수 내에서 작업자가 수정할 수 있습니다.
   변경 허용 경로에 직접 지정한 추적 파일을 커밋에서 삭제했고 체크아웃에도 없으면 파일 바이트 검사에서 제외합니다.
   Git 이력과 무시된 파일은 제외합니다. **커밋된 비밀도 전송 대상**이므로 저장소 자체를 먼저 확인하세요.
2. 같은 설정으로 만든 Spot이 10분 이내에 대기 중이고 이번 묶음을 처리할 시간이 충분하면 우선 재사용합니다.
   맥의 SQLite 트랜잭션으로 한 실행만 VM을 가져갑니다. 같은 실행 DB를 쓰면 상태 디렉터리가 달라도
   한 컨트롤러만 검증을 디스패치합니다. 이름·숫자 ID·시도 라벨과 이전 SSH 호스트 키를 확인합니다.
   사용 가능한 VM이 없으면 서울 c존 Spot을 요청하고, 용량 부족이나 인스턴스 중단·소실이 확인되면 a존 Spot을 요청합니다.
   VM 사양을 명시하는 용량 오류는 요청한 사양과 존이 일치해야 합니다. 디스크 등 연결된 리소스가
   설명에 포함되거나 메시지가 여러 줄에 걸쳐 있어도 같은 방식으로 판정합니다. `gcloud`가 YAML로
   출력하는 생성 오류는 각 오류의 최상위 용량 코드로 판정합니다.
   대기 중인 a존을 먼저 사용하다 회수되면 c존을 시도합니다.
   두 경로가 모두 소진되면 예산에 따라 b존 일반 VM으로 넘어갑니다. 각 존은 한 번만 시도합니다.
   정상 종료한 명령의 로그를 맥에 남기고 결과를 받지 못한 명령부터 이어갑니다.
3. 원격 검증은 별도 임시 홈과 작업 폴더에서 실행합니다. 호스트에서 전달할 수 있는 환경 변수는
   `OMB_DIFF_BASE`와 `PYTHONDONTWRITEBYTECODE`입니다. 로그는 명령당 최대 16 MiB입니다.
   맥에서 시도 ID, 소스와 로그의 해시, 종료 상태, 시간 초과 여부, 실행 후 커밋을 확인합니다.
   호스트는 SSH의 표준 출력과 표준 오류를 받는 동안 같은 로그 상한으로 메모리 사용을 제한합니다.
   기존 `omb-common test-log` 판정을 유지합니다.
   보호 명세 승인 후에는 후보 SHA, 검사 입력과 로그 해시가 일치하는 검증 결과를 재사용합니다.
4. 테스트 실패와 테스트 시간 초과는 기존 검증 실패로 기록합니다.
   인증 오류, 잘못된 호스트, 불확실한 SSH 단절, 불완전한 결과, 정리 실패는 `BLOCKED`로 끝납니다.
   SSH 연결이 끊기거나 응답 시간이 초과되면 같은 Spot 인스턴스를 짧은 간격으로 다시 조회합니다.
   GCE에서 `STOPPING`, `TERMINATED` 또는 해당 인스턴스의 소실을 확인해야 이어서 실행합니다.
   숫자 ID로 요청한 삭제가 `not found`를 포함한 오류를 반환하면 VM을 이름으로 다시 조회해 소실을 확인합니다.
   삭제 여부를 확인할 수 없으면 예약액을 유지합니다.
   b존 검사 중 컨트롤러 연결이 끊기거나 게스트가 `SIGTERM` 또는 `SIGHUP`을 받으면
   검사 프로세스 그룹을 종료한 뒤 슬롯 잠금을 풉니다.
   인프라 오류만으로 코드 수정 루프를 시작하지 않습니다.
5. `reuse`의 기본값은 `true`입니다. 각 명령이 정상 종료한 Spot은 마지막 사용 후 10분 동안 재사용할 수 있습니다.
   이후 첫 `omb-runner resume --due`에서 정리합니다. [기존 LaunchAgent](README.md#launchagent-resume---due-자동-복구-macos)가
   5분마다 정상 실행되면 통상 10~15분 안에 삭제됩니다. 이 기능이 별도 스케줄러를 설치하지는 않습니다.
   같은 맥 계정의 기본 Runner DB(또는 Spot 실행 기록이 있는 DB)에서 `resume --due`를 실행해야 합니다.
   만료된 Spot 정리는 쿼터 대기 작업 재개를 시도하고 `resume-due.lock`을 해제한 뒤 수행합니다.
   재개 중 오류가 발생해도 정리를 시도하고 원래 CLI 오류와 종료 코드를 반환합니다.
   `spot_cleanup.failed`는 다음 회차에 다시 확인합니다.
   이전 컨트롤러가 잠금을 해제하기 전에 `approve --run-now`나 `resume`을 호출하면 승인 대기(11)나
   쿼터 대기(10) 상태를 유지합니다. 잠금 경합으로 `spot_controller_busy`가 반환되면 잠금 해제 후 다시 호출할 수 있습니다.
   `approval_request_changed`가 반환되면 새 예산 요청을 확인한 뒤 다시 승인할 수 있습니다.
   만료된 VM은 삭제가 완료되거나 이미 사라진 것을 확인한 시점의 비용을 반영해 남은 예약액을 환불합니다.
   `reuse`를 `false`로 설정하면 묶음 종료 시 바로 삭제합니다. 검증 실패나 통신 오류가 난 Spot은 재사용하지 않습니다.
   명령 종료 상태와 필수 호스트 로그 검증을 모두 확인한 뒤 재사용 풀에 등록합니다.
   [실행 시간 제한](https://docs.cloud.google.com/compute/docs/instances/limit-vm-runtime)과
   [종료 시 삭제](https://docs.cloud.google.com/compute/docs/instances/create-use-spot)를 함께 설정합니다.
   컨트롤러가 사라져도 Spot에 종료 기한이 적용됩니다. 시간 제한을 합쳐 24시간이 넘는 묶음은 거부합니다.

## 기존 원격 디스패처와 선택적 연동

별도 원격 디스패처를 사용하는 설치에서 기존 맥 래퍼가 원격 디스패처를 호출하는 위치에
체크아웃의 `runner/bin/omb-spot-dispatch`를 연결할 수 있습니다. 기존 래퍼와 원격 디스패처는
설치 환경에서 관리합니다. 도우미에는 맥 CLI, 종전 디스패처, 맥 Spot 실행 DB의 절대 경로를
전달하고, `--` 뒤에 래퍼가 받은 인자를 그대로 넘기세요.

```sh
exec /absolute/checkout/runner/bin/omb-spot-dispatch \
  --spot-cli /absolute/checkout/runner/bin/omb-runner \
  --legacy-cli /absolute/path/to/legacy-dispatcher \
  --spot-db /absolute/path/to/spot/runner.sqlite3 -- "$@"
```

`--spot-checks normal`과 `--spot-checks=normal` 형식 모두 미리보기를 포함해 맥 CLI로 보냅니다.
Spot DB에 기록된 `--run-id`의 `status`, `approve`, `resume` 등 후속 명령도 맥 CLI로 보냅니다.
`--spot-db`는 후속 요청을 읽기 전용으로 조회할 DB이자 맥 CLI의 기본 DB입니다.
별도 DB나 상태 디렉터리를 지정해 유효 DB가 달라지는 Spot 요청은 실행 전에 오류를 반환합니다.
맥 CLI로 전달할 때 래퍼의 `--local` 플래그를 제거합니다.
`--spot-checks`와 `--vm`을 함께 지정하면 실행 전에 오류를 반환합니다.
일반 요청은 사용자 지정 `--db`나 `--state-dir`을 포함해 전체 인자를 종전 디스패처에 전달합니다.

## 월 예산과 승인

| 월 비용 예상치 | 동작 |
| --- | --- |
| $40 이상 | `credit_warning` 표시 |
| 일반 VM까지 포함하면 $50 이상 | `normal`은 c·a만 시도하고 둘 다 소진되면 b 사용 승인 요청. `urgent`는 b까지 허용 |
| 허용된 경로의 예약으로 $60 이상 | 새 유료 묶음을 시작하기 전에 `PAUSED_APPROVAL`과 종료 코드 11 반환. 이미 실행 중인 묶음은 계속 진행 |

b 사용 승인은 요청 당시의 UTC 월과 그 달의 $60 기준 예산 판단에 묶입니다.
예약 트랜잭션에서 UTC 월과 비용을 다시 확인합니다. 월이 바뀌거나 $60 미만을 기준으로 받은 승인으로
$60 이상을 예약하려 하면 새 승인을 요청합니다.

`--authorize`는 예산 초과 동의를 대신하지 않습니다. 다음 명령으로 `question`, `spot_report`의
예약액·시도 내역을 확인하고 해당 묶음만 승인할 수 있습니다.
후보가 파일 검사에 실패해 수정 작업을 다시 시작하면 기존 승인과 대기 요청은 만료됩니다. 새 후보의 비용을 다시 판단합니다.

```sh
OMB_EXEC_TARGET=local omb-runner status --run-id RUN_ID --history
OMB_EXEC_TARGET=local omb-runner approve --run-id RUN_ID --run-now
```

비용은 같은 맥·사용자·프로젝트의 SQLite 원장에 먼저 예약합니다.
경로는 `~/.local/state/omb-runner/spot/PROJECT/charges.sqlite3`입니다.
계산에는 명령별 제한 시간과 전송·부팅 여유, 일반 VM의 유휴 시간 45분을 포함합니다.
완료 후에는 시도별 경과 시간을 최소 60초로 계산합니다. 일반 VM은 이미 켜져 있었더라도 검사로 늘어날 수 있는
유휴 시간을 최대 45분으로 잡아 정산합니다.
대기 중인 Spot은 GCP 종료 기한까지의 잔여 시간을 보수적으로 반영합니다.
다시 배정하거나 삭제를 확인하면 남은 대기 예약액을 돌려줍니다.
SSH 인증이나 전송이 실패했어도 Spot 삭제가 확인된 경우에는 해당 시도까지의 비용으로 정산합니다.
로컬 검사나 유휴 VM 배정이 실패해 VM을 확보하거나 시작하지 못한 경우에는 새 예약을 0으로 정산합니다.
월 경계는 예약을 시작한 UTC 월을 따릅니다. 실제 유휴 시간이 다르거나 외부 지출이 늘면 예상액도 달라집니다.

컨트롤러 중단이나 정리 여부가 불확실한 경우 예약액을 유지합니다. 원장 `charges`에서
`settled = 0`인 행에는 실행 중인 작업도 포함됩니다. `spot_report.receipt`는 해당 행의 `rowid`입니다.
실행 상태와 GCP의 VM·디스크·청구 내역을 대조하기 전에 예약을 지우지 마세요.
기존 경로로 돌아가려면 새 실행에서 `--spot-checks`를 생략하세요.
