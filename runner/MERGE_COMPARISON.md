# 정책 변경을 검수할 때 대조 실험 전달하기

새로운 시험으로 이미 알려진 결함을 검출할 수 있는지 확인할 때 사용합니다. 결함을 포함한 버전을 참조 커밋으로 고정합니다. 운영자는 후보 PR의 브랜치와 참조 커밋을 합친 별도 트리에서 정상 대조와 실패 대조를 실행합니다. 실행 전에 정한 기대값과 실제 로그가 일치하면 두 Finder와 종합 검수자가 내역을 읽을 수 있습니다.

공식 병합 검수는 기존 기준 커밋의 정책을 따릅니다. 대조 실험은 검토 자료로만 사용합니다. 대조 결과로 필수 검사를 대체하거나 미검증 항목을 해제할 수 없습니다. 참조 PR의 판정, 게시 권한과 수리 예산에도 영향을 주지 않습니다.

## 준비

- 이 기능은 선택 사항입니다. 사용하려면 Git의 `merge-tree --write-tree` 지원과 두 부모가 있는 40자리 SHA의 병합 후보가 필요합니다. 첫 부모는 기준, 두 번째 부모는 검수 대상 PR 브랜치의 끝 커밋입니다. 후보와 두 번째 부모의 트리가 같아야 합니다. 참조 커밋과 병합에 필요한 Git 객체가 로컬에 있어야 합니다. 참조 변경으로 `.omb-runner.json`이나 고정한 시험 스크립트가 달라지면 결과를 받지 않습니다.
- 시험 실행과 자료 준비는 검수 대상에서 분리된 신뢰하는 운영자의 책임입니다. 검토하고 고정한 명령과 이미지로 격리 실행합니다. 후보가 제안한 셸 명령을 호스트에서 실행하지 않습니다. Runner의 수신부는 명령을 데이터로만 읽습니다.
- 신뢰 경계는 운영자가 지정한 계약 해시와 보호된 로컬 저장소입니다. 같은 사용자 권한으로 임의의 결과를 쓸 수 있는 프로세스와 이 위치를 공유하지 않습니다. 계약과 결과를 PR에서 가져와 함께 신뢰하지 않습니다. 로그에는 자격 증명이나 민감한 데이터를 넣지 않습니다.

## 계약과 결과

1. 실행 전에 `contract`를 확정합니다. `version`은 정수 `1` 또는 `2`입니다. `base_sha`, `reference_sha`, `script`(정규화된 저장소 상대 일반 파일 경로; `.`·`..`·`//`·심볼릭 링크 불가), `script_sha256`, 해시로 고정한 `image`, 순서가 있는 `controls`를 포함합니다. `.omb-runner.json`도 일반 파일이어야 합니다. 추가로 `review_topics`에 독립 확인이 필요한 주제를 최대 4개 지정할 수 있습니다. 각 주제는 96자 이내의 문자·숫자·밑줄·공백과 `./·()-`만 허용합니다.
2. `controls`에는 서로 다른 명령 2~8개의 기대값을 작성합니다. 각 항목은 `name`, `command_sha256`, `tests`, `failures`, `transcript_sha256`을 포함합니다. 계약 `version`이 `2`이면 각 항목에 `purpose`(`unittest`, `script`, `git-stdin` 중 하나)를 필수로 적어야 합니다. 기존 `version` `1`은 명령 자체의 실행 목적이 명확한 경우에만 생략을 허용하며, `purpose`를 적은 경우에는 판정한 목적과 정확히 일치해야 합니다. 이름은 영문 소문자로 시작하며 소문자·숫자·밑줄·붙임표로 최대 40자입니다. 이름 `experiments`는 `unittest` 전용, `assessment`는 `git-stdin` 전용입니다. 명령은 제안한 병합 계획에서 참조 변경 경로에 실제로 선택되는 원문을 사용합니다.
   - 전체 대조 목록에는 정상 통과하는 `unittest` 대조(`exit_code == 0`)와 스크립트 대조(`script` 또는 `git-stdin`)가 각각 필요하며, 통과(`exit_code == 0`)와 예상한 단언 실패(`exit_code == 1`)가 모두 있어야 합니다. 기대 실패 횟수만으로 실행 목적을 추론하지 않으며, 다른 대조가 스크립트 대조 조건을 대신 충족할 수 없습니다.
   - 검증에 성공하면 `gate_summary.checks.merge_comparison.controls`의 각 행에도 판정한 `purpose`가 보존되며, 두 독립 검수자와 종합 검수자에게 공식 병합 시험(`verification`)과 분리된 별도 대조의 역할로 전달됩니다.
3. Runner는 후보 명령을 절대 실행하지 않고 허용된 소수의 형태만 정적으로 파싱해 역할을 확정합니다.
   - 단일 명령 `docker run [허용 옵션...] IMAGE <실행 대상>` 또는 단일 파이프 `git --no-replace-objects cat-file blob "${OMB_DIFF_BASE}:<script>" | docker run [허용 옵션...] IMAGE python3 [허용 옵션...] -`만 허용합니다.
   - `docker run` 뒤에는 허용된 값 없는 플래그(`--rm`, `--init`, `-i`, `--interactive`, `--read-only`)와 허용된 값 옵션(`--pull`, `--network`, `--cap-drop`, `--security-opt`, `--tmpfs`, `--mount`, `-w`, `--workdir`, `-e`, `--env`, `--label`, `-l`)만 정확히 소비하며, 그 직후의 실제 위치 인수 한 곳에서만 고정 `image`와 일치시킵니다. 인용한 이미지와 `./`가 붙은 상대 스크립트 경로는 정적 토큰 일치로 유지합니다.
   - `--entrypoint` 교체, 미지원 옵션, 래퍼(`env`, `sh -c`, `timeout` 등), 명령 연결(`&&`, `||`, `;`, 다중 파이프), 주석(`#`), 다른 데이터 공급(`echo`/`cat` 등), 잘못된 Git 소스(`--no-replace-objects` 누락, `HEAD:` 등), 단일 인용·이스케이프된 `${OMB_DIFF_BASE}`, 치환(`$(...)`, 백틱, 임의 `$VAR`/`${VAR}`)과 셸 모호성은 거부합니다. `--mount`의 `src=$PWD`와 `git cat-file blob`의 `${OMB_DIFF_BASE}:<script>` 외의 치환은 허용하지 않습니다. 이미지가 옵션 값으로만 등장해도 거부합니다.
   - Python은 `-I`, `-B`, `-E`, `-O`, `-OO`, `-S`, `-s`, `-u`, `-v`, `-q`, `-P` 등 허용된 인터프리터 옵션만 건너뛴 뒤 **첫 번째 실행 대상**에서 역할을 확정합니다. `-m unittest`는 `unittest`, 파이프 없이 지정 스크립트(`runner/check.py` 또는 `./runner/check.py`)를 실행하면 `script`, 위 지정 Git blob 파이프와 함께 `-`를 실행하면 `git-stdin`입니다.
   - `git-stdin`은 `docker run` 옵션 중 `IMAGE` 앞의 **독립된 `-i` 또는 `--interactive` 플래그**가 있어 표준 입력이 연결될 때만 인정합니다. 두 플래그가 모두 없으면 Python이 빈 입력만 읽고 종료 `0`이 됩니다. `--label probe=-i`, `--label -i`, `--env OPT=--interactive` 등 옵션 값, `--interactive=false`, `IMAGE` 뒤 인수(`python3 -I -B - -i`)는 연결로 인정하지 않습니다. `-i`가 있어도 Git 출처 오류나 `python3 runner/summary.py -`처럼 표준 입력이 Python 소스가 아닌 경우는 거부합니다.
   - 구형 `docker run IMAGE unit` 약칭은 계약 `version` 정수 `1`의 정확한 이름 `positive`인 대조에서만 `unittest`로 허용합니다. `v1`의 `experiments`나 다른 이름, 계약 `version` `2`의 모든 대조에서는 거부하며 기본 판정 도우미도 계약 `version`·이름 없이 이를 `unittest`로 확정하지 않습니다. `version` `2`에서는 실제 Python `-m unittest` 실행만 `unittest`로 인정합니다. `docker run IMAGE runner/check.py` 직접 실행은 유지합니다. 뒤따르는 프로그램 인수는 실행 대상이 될 수 없습니다.
   - 유효한 예:
     - `docker run IMAGE unit` (계약 `version` `1`, 이름 `positive` 전용) → `unittest`
     - `docker run IMAGE runner/check.py` / `docker run --rm "IMAGE" python3 -I -B ./runner/check.py` → `script`
     - `docker run --rm --init --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m --mount "type=bind,src=$PWD,dst=/candidate,readonly" -w /candidate/runner -e HOME=/tmp --label omb-runner.unittest=experiments -e PYTHONPATH=src:test -e PYTHONDONTWRITEBYTECODE=1 IMAGE python3 -B -m unittest discover -s test -p 'test_experiment*.py' -v` → `unittest`
     - `git --no-replace-objects cat-file blob "${OMB_DIFF_BASE}:runner/check.py" | docker run --rm -i "IMAGE" python3 -I -B -` (`--interactive`도 허용) → `git-stdin`
   - 불명확하거나 거부되는 예:
     - `git --no-replace-objects cat-file blob "${OMB_DIFF_BASE}:runner/check.py" | docker run --rm "IMAGE" python3 -I -B -` (`-i`/`--interactive` 누락)
     - `git --no-replace-objects cat-file blob "${OMB_DIFF_BASE}:runner/check.py" | docker run --rm --label probe=-i "IMAGE" python3 -I -B -` / `--label -i` / `--env OPT=--interactive` / `--interactive=false` / `docker run --rm "IMAGE" python3 -I -B - -i` (독립된 이미지 앞 표준 입력 플래그 아님)
     - 계약 `version` `1`의 `experiments` 또는 다른 이름, 계약 `version` `2`의 `docker run IMAGE unit` (`v1` `positive` 외 허용 안 됨)
     - `docker run IMAGE python3 -I -B -m py_compile runner/check.py` (컴파일 전용, 실행 아님)
     - `docker run IMAGE python3 -I -B runner/summary.py runner/check.py` (스크립트가 일반 인수로만 전달됨)
     - `git --no-replace-objects cat-file blob "${OMB_DIFF_BASE}:runner/check.py" | docker run --rm -i "IMAGE" python3 runner/summary.py -` (표준 입력을 Python 소스가 아니라 데이터 인수로 받음)
     - `docker run IMAGE python3 runner/check.py.bak` (파일명 변형)
     - `docker run --entrypoint echo IMAGE python3 -I -B runner/check.py` (엔트리포인트 교체)
     - `docker run --label IMAGE other python3 -I -B runner/check.py` (이미지가 옵션 값으로만 등장)
     - `docker run IMAGE python3 -c "runner/check.py"` / `docker run IMAGE python3 -I -B other.py runner/check.py`
4. 신뢰하는 기준 로그를 UTF-8로 읽어 `Ran N tests in 0.123s` 형식(LF·CRLF 줄 끝 모두 허용, 줄 끝 유지)의 시간만 `0s`로 바꾸고 Python traceback의 파일 위치에 나타나는 `/tmp/tmp` 뒤의 무작위 소문자·숫자·밑줄 8자만 `*`로 바꿉니다. 이 텍스트의 SHA-256이 `transcript_sha256`입니다. 시험별 이름과 단언 내용은 보존합니다. 계약 자체의 해시는 `integrations.canonical_digest(contract)`로 계산합니다.
5. 검수 브랜치와 참조 커밋을 이 순서로 합친 트리에서 시험을 실행합니다. 각 결과는 `command_sha256`, `exit_code`, `timed_out`, `log`(원본 UTF-8), `log_sha256`(원본 바이트)을 기록합니다. Runner는 원본 해시와 기준 로그를 대조하고 `omb-common test-log`로 시험 수와 종료 상태를 검사합니다. 오류·누락·시간 초과·건너뜀·예상 밖 실패는 수용하지 않습니다.
6. 최종 JSON에는 `contract`, `head_sha`, `combined_tree`, `profile_sha256`(검수 브랜치의 `.omb-runner.json` 원본), 계약 순서의 `results`를 담습니다. 후보 체크아웃 밖의 전용 디렉터리(0700)에 `<head_sha>.json` 일반 파일(0600, 최대 2 MiB)로 저장합니다. 수신부는 임시 Git 저장소에서 결합 트리를 다시 계산합니다.

## 선택과 대조

`OMB_MERGE_COMPARISON`은 후보 체크아웃의 절대 실경로를 키로 하는 JSON입니다. 동일한 선택을 미리보기·실제 검수·재개에 전달합니다. 예를 들어 아래 형식에서 경로와 해시는 운영자가 정한 값을 사용합니다.

```json
{
  "/absolute/checkout": {
    "directory": "/private/operator/controls",
    "contract_sha256": "계약의 SHA-256"
  }
}
```

지정하지 않은 체크아웃은 기존 절차로 검수합니다. 선택한 체크아웃에서 입력을 검증할 수 없으면 `invalid_merge_comparison`으로 중단합니다. 미리보기의 `merge_candidate.comparison_sha256`은 실제 후보·기준·브랜치·정책·계획과 실험 결과를 함께 식별합니다. 대조 자료의 시간이나 직렬화만 바꿔도 이전 성공을 재사용하지 않습니다. 같은 후보와 정책에 미해결 지적이 있으면 자료를 바꾸거나 선택을 해제해도 그 실행을 건너뛸 수 없습니다. 연결된 워크트리에서 캐시를 조회할 때도 현재 호출 워크트리의 선택을 기준으로 재검증합니다. 종료된 실행의 재개와 결과 재사용 시에도 자료를 대조하며, 초기 단계 차단 기록(`INIT` 기준 SHA, `merge_gui_required` 요약)은 원래 차단 사유를 보존합니다. 실행 중이나 만료된 `PAUSED_QUOTA` 재개 시점에 자료가 사라지거나 바뀌거나 선택이 빠지면 `BLOCKED`(`stale_merge_comparison` 또는 `invalid_merge_comparison`)로 전이하고 원인과 차단 상태를 기록하며 같은 `resume --due` 배치의 다른 실행을 막지 않습니다. `resume --due`는 목록을 읽은 시점의 실행 스냅샷을 대조해 선행 전이(차단·취소·진행)가 이긴 경우 재검증으로 배치를 끊지 않고 최신 결과를 반환합니다. 명시적 `resume --run-id`의 재검증은 유지합니다. 재개 시 예상 상태 확인, 모든 리스 충돌 확인·확보 및 상태 전이는 단일 SQLite 트랜잭션으로 수행해 중간 실패 시 함께 롤백하고, 실제로 전이를 획득한 호출만 실행에 진입합니다.

모든 병합 검수 완료 기록은 대조 선택 여부와 관계없이 공통 판정 검사를 거칩니다. `DONE`은 현재 기준·후보·정책·검수 버전, 필수 역할과 시험 근거, 최종 `gate_summary`의 `passed: true`와 빈 `failures`, 그리고 `checks`가 모두 유효해야 합니다. 공식 `verification_preflight`의 64자리 SHA-256 체크아웃 지문·clean 상태(`dirty: false`)·기준/후보 SHA·빈 `failures`, 계획과 일치하는 명령·정수 종료 코드 `0`·시간 초과 없음·각 `log_path`, 그리고 필수 `unittest`·`vitest`·`node-test` 로그 판정(`status: ok`, `test_status: passed`, 양수 `tests`, 오류·실패·skip뿐인 결과 거부)을 `gate_summary.checks.verification`과 `verification_preflight.results` 양쪽에 똑같이 적용합니다. 두 목록에 같은 잘못된 값을 넣어도 거부하며, 유효한 일반 명령의 재사용은 유지합니다. 요약이 없거나 `null`·`passed: false`이거나 필수 역할·시험 근거가 맞지 않는 완료 기록은 수정하지 않고 review 캐시 조회와 resume에서 명시적으로 거부합니다. 판정을 확정하기 직전에도 대조 자료를 다시 검증하며, 최초 실패를 확인하면 두 번째 검사로 덮지 않고 실패 원인과 복구 표식을 바로 `BLOCKED` 전이에 기록합니다. 공식 `verification_preflight`가 이미 실패한 상태에서 `GATING` 진입 직전 대조 자료가 사라지면 공식 실패를 우선해 `gate_summary.failures`에 공식 실패와 대조 오류를 함께 남깁니다.

일시적인 자료 미확인(`invalid_merge_comparison` 또는 `stale_merge_comparison`)으로 차단된 실행만, 원본 바이트와 선택을 복원해 동일 후보·기준·정책·계획·고정 요약과 이전 저장값이 다시 일치하면 이전 차단 기록과 ID를 보존한 채 한 번의 후속 검수로 이어집니다. Finder 1 통과 뒤 직접 검수 중이나 Finder 2 할당량 중지 후 재개 시 자료가 사라진 경우도, 선행 Finder 근거가 온전하고 확정 지적·별도 미검증 없이 오로지 자료 소실 때문에 Runner가 남긴 중단 요약(`preserved_incomplete_roles`, `incomplete_reason`)만 있으면 복원 뒤 후속 검수 하나로 수렴합니다. 저장된 `merge_comparison` 요약 손상(`packet_sha256` 불일치 등), 저장된 `verification_preflight` 실패, 확정된 지적, 변조된 기록이나 다른 사유의 차단은 원본 파일이 정상이어도 재시도나 새 검수로 우회하지 않습니다. 근거가 유효해지기 전에는 모델 호출이나 수리가 시작되지 않으며 후속 검수는 공식 시험부터 다시 수행합니다. 검수자 프롬프트가 축소돼도 사용 제한 문장은 고정 지시와 요약 참조 파일에 함께 보존됩니다. 새 자료는 다시 미리보기부터 검수합니다.

반환된 `gate_summary.checks.merge_comparison`은 검수용 요약입니다. `gate_summary.checks.verification`에 기존 정책이 요구한 시험만 들어 있는지 함께 확인합니다. 대조 자료를 고정한 실행은 판정과 감사가 끝날 때까지 원본을 보존합니다.

공식 완료 기록은 원래 기준의 정책과 실제 Git 변경 파일로 다시 계산한 계획과 일치해야 합니다. 요청에 사용한 카탈로그와 정책을 유지해야 하며, 변경 파일별 검수 근거와 필수 불변식의 명령·결과도 대조합니다. 후보 스크립트와 정책 파일은 각각 2 MiB를 넘으면 읽기 전에 거부합니다.

명세 변경 승인만 기다리던 실행은 승인 직후 대조 자료가 사라진 경우에도 복원이 가능합니다. 기록한 승인 대상과 후보가 일치하고 다른 결함이 없어야 합니다. 후속 실행은 공식 시험과 승인을 다시 확인합니다. 중단 보고서는 내용의 해시가 들어간 별도 파일로 보관하므로 동시에 재개한 작업의 완료 보고서를 덮지 않습니다.

[격리 시험](test/test_policy_comparison.py)은 임시 저장소의 참조 변경과 정책 변경으로 병합 후보를 만들고, 검수자 세 명에게 전달되는 내용과 원본 제거·변경에 대한 처리를 확인합니다.
