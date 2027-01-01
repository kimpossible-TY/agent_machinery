# 고정 합성 작업의 staged 결과 조회 계약

이 문서는 정식 MCP 작업 폴더의 `--staged-test` adapter reader 계약이다. 등록된 `--approved-snapshot-only`와 별도로 시험 컨트롤러가 시작한 stdio 프로세스에서만 사용할 수 있다. 서버는 실행기, 모델, 네트워크를 호출하지 않는다.

## 고정 식별자와 실행 경계

| 필드 | 정확한 값 |
|---|---|
| `request_id` / 내부 `review_id` | `mock-synthetic-review-001` |
| `task_id` | `human-synthetic-only` |
| `run_id` | `mock-01` |
| `patch_sha256` / 내부 `revision` | `b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c` |
| source SHA-256 | `24cd4bd39ffbd81cfce72aa3c5de1e1d4efd74355176c7a4603ab3a7fd387b7c` |
| `execution_mode` | `mock` |

ID와 hash는 결과를 만들기 전에 고정한다. patch digest는 Git revision이 아닌 합성 patch 바이트의 SHA-256이다. `01` 실제 SSH snapshot과 `mock-01`은 서로 다른 채널이며 새 생성 파일이 고정 snapshot을 대체하지 않는다.

시험 컨트롤러가 `new_stage()`로 생성한 `.staged-test-work/session-*` root를 다음 argv에 넣는다. root는 절대·canonical 경로여야 하며 도구 호출자는 이를 선택하거나 변경할 수 없다.

```text
python3 -B "$AGENT_MACHINERY_ROOT/revmux-results-mcp/server.py" --staged-test <TEST_ROOT>
```

공개 도구는 `get_staged_review_result` 하나다. 초기화 완료 후 다음 네 인수만 허용한다. 추가 필드·다른 ID/hash·bool/int 타입 혼동·path/project/command/env는 거부한다.

```json
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_staged_review_result","arguments":{"request_id":"mock-synthetic-review-001","task_id":"human-synthetic-only","run_id":"mock-01","patch_sha256":"b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c"}}}
```

## root와 입력

기동 전에 `staged-test.json`이 아래 정확한 7필드를 가져야 한다.

```json
{"schemaVersion":1,"request_id":"mock-synthetic-review-001","task_id":"human-synthetic-only","run_id":"mock-01","patch_sha256":"b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c","mode":"staged-test","execution_mode":"mock"}
```

또한 빈 `results/`와 아래 고정 입력이 있어야 한다. 중간 디렉터리와 파일 목록도 검사하며 임의 프로젝트 파일이나 설정은 허용하지 않는다. `server.py`의 `ADAPTER_INPUT_PINS`가 코드상의 기준이다.

| root 상대 경로 | SHA-256 |
|---|---|
| `workdir/synthetic.txt` | `24cd4bd39ffbd81cfce72aa3c5de1e1d4efd74355176c7a4603ab3a7fd387b7c` |
| `workdir/patch.diff` | `b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c` |
| `workdir/AGENTS.md` | `f6347d21aeff0c6dc31c35e86208c43ecbf24854980b97fd50eb47e31e3a4f61` |
| `config/config` | `070977d2d2aaacf92140f6bd9bb1d8472badbb7bbdf4dfefc4e0f702b1fd9007` |
| `config/prompts/profiles/code-reviewer-readonly.md` | `21bb558e11183269b63cd3d5ae5f042fd18df0d8d95a20b18a7fca824506e060` |
| `tasks/human-synthetic-only/mock-01/input/scope.md` | `44f9bf6b003de5548ec43ce104d77b7679ed4beb67c872389faf902abeb78a74` |
| `tasks/human-synthetic-only/mock-01/input/goal.md` | `8168611807566c463c0689c41dc5fa15d615e4b2aa49e968387c11f6ef9505f7` |
| `tasks/human-synthetic-only/mock-01/input/profile.md` | `78d80fab30e160d6034e22aef7d644b8ea181743e6b09c92d1c5718317ae72d3` |

서버는 startup marker 바이트와 root·상위 test 폴더·관찰한 하위 디렉터리를 고정한다. 매 조회에서 입력을 다시 검증한다. 파일은 현재 사용자 소유의 일반 파일, 최대 16,384 bytes, group/world write 불가, hard link 수 1이어야 한다. 모든 경로 구성요소에서 symlink를 거부하고 읽기 전후 메타데이터를 확인한다.

## 원자적 결과 공개

실행기는 동일 root 안에서 다음 두 파일만 공개한다.

```text
results/mock-synthetic-review-001/claim.json
results/mock-synthetic-review-001/envelope.json
```

claim은 marker의 7필드에 위 source hash인 `source_sha256`을 더한 정확한 8필드다. envelope는 [staged-contract.schema.json](staged-contract.schema.json)의 정확한 7필드다.

```text
schemaVersion: integer 1
request_id, task_id, run_id, patch_sha256: 위 고정값
status: succeeded | failed | timed_out
result: 기존 10필드 결과
```

내부 10필드는 `schema_version`, `review_id`, `task_id`, `run_id`, `revision`, `execution_mode`, `finder_expected`, `state`, `verification_verdict`, `finder_reported`다. 외부 status와 내부 state, 외부/내부 ID와 hash가 일치해야 한다. `finder_expected=2`; 성공에는 `finder_reported=2`와 `confirmed` 또는 `no_findings`가 필요하다. 실패·시간 초과는 verdict가 null이다. 원본 로그·source·finding body·임의 경로 등의 추가 필드는 거부한다. Python validator는 schemaVersion/schema_version의 bool도 거부한다.

기존 producer의 fsync + 같은 디렉터리 atomic hard-link 공개를 그대로 사용한다. pending alias가 남아 link 수가 2인 순간에는 조회가 오류다. 완료 후 MCP는 7필드 envelope를 재작성하지 않고 `structuredContent`로 반환한다. text+마지막 LF의 바이트 일치도 시험했다. MCP `_meta`에만 `record_kind=staged_test`, `execution_mode=mock`, `review_succeeded`를 넣는다.

`not_started`/`incomplete`는 파일 미생성/미완료에 대한 consumer 관측값이며 result가 null, review_succeeded가 false다. producer terminal schema에는 이 두 상태를 저장하지 않는다. `failed`/`timed_out`은 조회 자체는 성공(`isError=false`)이지만 리뷰 성공이 아니다. 변조·불일치는 `isError=true`, structuredContent 없음이다. 최초 terminal 이후 파일 변조·교체·소실은 이전 성공을 반환하지 않는다.

## 다음 연결 확인

정식 MCP 폴더에서 검증에 쓸 외부 사본을 명시하고 실행한다.

```sh
export REVMUX_STAGED_COUPLING_DIR="$HOME/Developer/revmux-staged-coupling-20261115"
export REVMUX_BASELINE_SERVER="$REVMUX_STAGED_COUPLING_DIR/baseline-server.py"
python3 -I -B -m unittest discover -s tests -p test_staged_adapter_coupling.py -v
python3 -I -B -m unittest discover -s tests -v
```

결합 시험은 이미 독립 검증한 `~/Developer/revmux-staged-coupling-20261115/revmux-manual-runner-staged` 사본을 사용한다. 실행 전에 producer 코드의 SHA-256을 초기 manifest와 대조한다. **새 정식 MCP `server.py`를 실제 subprocess로 시작**한 다음 producer의 기존 `new_stage()`와 `StagedSession.run(..., _test_transport=TestDouble(...))`를 실행한다. root를 유지한 채 동일 stdio PID의 `not_started → incomplete → pending alias 거부 → terminal`과 원본 envelope 바이트를 비교한다. 정상·무발견·실패·timeout·모의 EPERM 및 ID/hash/파일 거부를 검증한다. fixture를 교체하거나 성공 봉투를 손으로 만들지 않는다. 별도 root를 만들고 종료 때 지우는 standalone harness CLI를 먼저 실행해 그 뒤 다른 root를 조회하는 것은 이 연결 시험을 대체하지 않는다.

외부 개발 사본은 시험에서만 사용한다. 서버는 그 경로나 코드를 import하지 않는다. 위와 같이 입력을 명시하면 사본이나 manifest가 없거나 pin이 다를 때 해당 시험이 실패한다. 공개 저장소의 일반 시험에서는 환경 변수를 지정하지 않고 기본 경로에 외부 사본도 없는 경우에만 해당 외부 시험을 건너뛴다. 건너뛴 시험은 검증 실적에 포함하지 않는다. 병행 실행기 변경을 검증할 때는 새 코드·고정 입력·스키마를 먼저 대조하고 독립 시험 사본의 pin을 검토해야 한다. 결과가 잘 맞게 보이도록 임의로 marker/hash를 변경하지 않는다.

## 실제 모델 결과와의 남은 경계

현재 새 reader는 명시적으로 **mock만 허용**한다. 새 실제 Revmux/Codex 결과를 이 MCP에 전달하는 기능이 완성됐다는 뜻이 아니다. 실제 실행 결과를 `execution_mode: mock` 또는 `mock-01`로 바꾸어 통과시키면 출처를 잘못 표시하므로 허용하지 않는다.

실모델 단계에는 테스트 데이터와 구분되는 고정 request/run ID와 execution_mode, 사전에 고정한 patch/source 및 입력 hash, 실행기 검증 증거와 안전한 요약의 대응 계약이 먼저 필요하다. 실제 CLI stdout/manifest/verified artifact 수집, timeout/프로세스 종료 검증도 남아 있다. 이 턴에서는 새 실제 ID나 모드를 임의로 승인하거나 허용 목록을 넓히지 않았다. 병행 실행기가 그 계약을 확정하면 별도 개발 모드에서 대조·연결 시험할 수 있다. 활성 `--approved-snapshot-only`에 새 결과를 노출하려면 별도의 등록 변경이 필요한데, 이번 작업에는 포함하지 않는다.

같은 UID의 writer가 고정 입력·claim·봉투를 일관되게 위조하는 경우를 암호학적으로 인증하지는 않는다. 이 한계와 실모델 실행 미검증 상태를 유지하며, 성공 표시는 모의 adapter의 완료·검증 판정을 뜻한다.
