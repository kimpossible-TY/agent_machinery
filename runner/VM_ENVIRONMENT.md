# Linux VM 환경 진단 (사전 점검)

`scripts/setup-agent-vm.sh`(#40의 설치 경로)와 `remote_vm.py`의
`sync_machinery_to_vm`(전송 경로)은 설치·전송을 담당합니다. 이 문서는 그와
겹치지 않는 **읽기 전용 진단**만 설명합니다. 이 PR은 설치, 원격 전송, 분배,
타이머, 자동 실행, 실행 코드를 바꾸지 않습니다.

## 사용법 — 신뢰한 checkout에서 모델 실행 전에 수동 호출

대상 PR이 제공한 도구를 신뢰하지 않으므로, 별도 trusted checkout의 진단
스크립트를 모델 실행 전에 직접 호출합니다.

```sh
cd <trusted-checkout>/runner
python3 -I scripts/check-vm-environment.py --profile math || exit 1
# 위 명령이 0이 아니면 모델로 넘어가지 마세요.
```

#19 개인화 렌더링처럼 발췌(excerpt) 명령이 명시적으로 필요한 작업만 할 때,
기본 프로필 의미는 바꾸지 않고 `--require-math-excerpts`를 추가로 명시합니다
(math 프로필이 포함될 때만 적용되며, `core`/`lean`/`docker` 같은 무관한
프로필에는 강제하지 않습니다).

```sh
python3 -I scripts/check-vm-environment.py --profile math --require-math-excerpts || exit 1
```

표준 라이브러리만 사용하며, 설치·네트워크·모델 호출을 하지 않습니다.
stdout에는 비민감 JSON 한 줄만 출력되고, `PATH`나 환경변수 값은 표시하지
않습니다. 종료 코드: `0` 정상, `1` 환경 누락, `2` 버전 차이, `3` 점검
실패, `4` 코드 결함(고정값 파일 오류 포함). 검증할 수 없거나 누락된 항목은
통과로 처리하지 않습니다.

## 프로필

명시적으로 요청한 프로필만 요구합니다. 프로필을 주지 않으면
`core`+`lean`+`math`만 점검하며 Docker는 실행하지 않습니다. Docker는
`--all` 또는 `--profile docker`에서만 점검합니다.

| 프로필 | 점검 항목 |
| --- | --- |
| `core` | Python, Ruby, 테스트 child 환경 위생 |
| `lean` | Lean |
| `math` | Typst, typst-lint, Math Agent Linter |
| `docker` | Docker (명시적으로 요청할 때만 실제 컨테이너 점검) |

예: `--profile lean --profile math`, 전체 점검은 `--all`.

## 고정 버전 (`VM_TOOLCHAIN.json`)

Python 3.12.3, Ruby 3.2.3(+json/yaml 로드 확인), Lean 4.24.0
(`leanprover/lean4:v4.24.0`, 접미사 없는 전체 버전 토큰만 일치로 인정),
Typst 0.15.1, typst-lint 0.4.0-rules,
Math Agent Linter 0.1.0과 `linters/math-agent-linter/uv.lock`의 SHA-256
`6153aaebe082df5323e50864d5067bb7b9c6b9f5214564619abd290fe2705c7f`,
Docker 이미지
`python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149`.

고정값 파일은 키·버전 형식·다이제스트를 엄격히 검증하며, 어긋나면 코드
결함으로 실패합니다. 점검 결과에서 항목마다 `checked`(검증됨)와
`unverified`(미검증)를 구분합니다.

## 도구별 주의

- **typst-lint**의 `--version` 출력은 `typst-lint 0.4.0-rules` 또는
  `0.4.0-rules` 한 줄만 허용합니다. 공개 `6840f3e`
  버전과 Mac 도구는 버전 문자열이 같아도 기능이 다릅니다. 격리된 임시
  디렉터리(`0700`)에서 실제 도구로
  `check-authoring <절대경로 파일> --root <임시 디렉터리> --format json`을
  실행합니다. 제목(`= 점검 제목`)과 끝 줄바꿈만 있는 `clean.typ`은
  `schema=1, status=0, passed=true, pack=authoring,
  pack_version=0.1.0-authoring, tool_version=0.4.0-rules,
  catalog_sha256=efab3016…ac13, checked_files=["clean.typ"],
  diagnostics=[], configuration_failures=[], parse_failures=[]`
  (rc 0)여야 하고, 제목 바로 아래 일반 문장이 오는 fixture는 rc 1,
  `status=1, passed=false`,
  `diagnostics[0].rule_id=authoring.require-paragraph-tab`이며
  `path`가 해당 파일명인 실제 JSON이어야 합니다. 실측 응답에는 위 필드들
  외에 모든 응답에 `enabled_rules`(catalog 규칙 5개 전체 목록),
  `out_of_scope_count=0`, `scoped_line_range=null`,
  `suppressed_count=0`이 있고, dirty 응답의 `diagnostics[0]`에는
  `grade="error"`, `line=2`, `column=1`과 문자열
  `explanation`·`source`도 있습니다. 진단기는 최상위 키 집합
  (`set(doc)==…`)과 이 메타데이터·진단 필드까지 엄격히 검증합니다.
  범위 지정, 억제, 범위 밖 항목, 누락, 잘못된 타입은 정상 응답으로
  오인하지 않습니다. 명령 부재/미지원,
  잘못된 버전·catalog, 실패·빈 응답·엉뚱한 JSON·경로·필드 타입·내용은
  통과시키지 않습니다. 대체 구현(가짜 린터)은 만들지 않습니다. 위
  catalog 등은 실측한 고정 기대값이며, 도구를 실제로 실행해 확인한
  항목과 구분합니다(`checked`/`unverified` 참조).
- **격리 Ruby (`--ruby-prefix`)**: 시스템 Ruby가 없는 VM에서 운영자가
  이미 승인해 압축 해제한 Ubuntu 24.04 amd64 Ruby 3.2.3 트리를 쓸 때만
  `--ruby-prefix <절대경로>`를 명시합니다. 이 경우에만
  `${PREFIX}/bin/ruby3.2`를 실행하고, 그 프로세스에만 계산된
  `LD_LIBRARY_PATH=${PREFIX}/lib/x86_64-linux-gnu`와
  `RUBYLIB=${PREFIX}/lib/ruby/3.2.0:${PREFIX}/lib/x86_64-linux-gnu/ruby/3.2.0:${PREFIX}/lib/ruby/vendor_ruby`를
  주입합니다. 지정 경로는 절대경로여야 하고, `..` 상위 이탈, 누락된
  실행 파일·`libruby-3.2.so.3.2`·표준 라이브러리 디렉터리, 심볼릭 링크를
  따라 루트 밖으로 빠져나가는 항목은 거부합니다(경로는 출력하지 않음).
  명시하지 않으면 기존처럼 PATH의 `ruby`를 쓰고 로더 환경을 주입하지
  않으며, 다른 프로필은 이 인수에 의존하지 않습니다. 임의 환경의
  `LD_LIBRARY_PATH`/`RUBYLIB` 등 `LD_*`/`RUBY*` 로더 훅은 일반 허용하지
  않고 다른 도구 자식에게 넘기지 않으며, `child-env` 검사는 상속 환경의
  이런 누출을 보고합니다. 진단기는 설치나 사용자 설정 변경을 하지 않고
  운영자가 승인한 압축 해제본에 대한 명시적 호출만 지원합니다.
- **Math Agent Linter**: 네트워크·모델을 호출하지 않고 실행 파일의 실제
  명령 지원, 설치 환경의 패키지 버전, `uv.lock` 해시를 진단합니다.
  `importlib.metadata`의 Version 값은 `X.Y.Z` 형식으로 검증된 경우에만
  `observed`로 내보내며, 손상된 원문(경로·민감 문자열 포함 가능)은
  버전 불일치로도 출력하지 않습니다. 잠금 파일이 있는 것만으로 설치가 일치한다고 단정하지 않습니다.
  `--require-math-excerpts`를 명시한 경우에만(기본 기준 불변) 위 검사에 더해
  실제 CLI를 작고 무해한 로컬 명령으로 실행합니다. 임시 디렉터리의
  `== 점검 제목` fixture로 `excerpt-heading <file>`(성공 시 rc 0)을 실제로
  실행하고, `render-excerpt <없는 파일> --repo-root <임시> --output-pdf <임시>`
  는 Typst 컴파일 전에 CLI가 스스로 반환하는 `target file not found`(rc 2)
  지점까지만 디스패치되는지 확인합니다(전체 렌더링·PDF 생성은 하지 않음).
  도움말에 이름만 인쇄되거나 argparse가 거부하는 설치본, 같은 버전·같은
  락 해시라도 명령이 없는 옛 설치본은 `failed`/`math_excerpts_unsupported`
  (환경 오류, 종료 코드 3)로 차단하며 `checked`에 `math_excerpts`를 넣지
  않고 통과나 코드 결함으로 보고하지 않습니다. 타임아웃도 `failed`로
  구분합니다. 이 검사가 없는 프로필·기본 실행에서는 `math_excerpts`를
  요구하지 않으며, 전체 렌더링 동작 자체는 여전히 미검증(`unverified`)입니다.
- **Docker**: `--profile docker`일 때만 `--pull=never --network none
  --read-only --cap-drop ALL --security-opt no-new-privileges`로,
  비공개 `0700` 임시 디렉터리의 마커를 read-only로 바인드해 host
  UID:GID로 읽고 일치 여부를 확인합니다. 임의 저장소·홈 마운트나 권한
  상승은 하지 않습니다. 프로브 컨테이너는 고유 이름과 `--rm`으로 만들고
  성공·실패·시간초과 경로 모두에서 그 이름만 제한 시간 내
  `docker rm -f`로 독립 정리합니다.
- **child 환경**: 두 가지를 구분합니다. (1) 프로브가 도구 자식에 전달하는
  환경은 allowlist(`PATH`·`HOME`·로케일·`TMPDIR`·`TERM`과 정확한 메모리
  보호 키만, 그리고 강제 `PYTHONNOUSERSITE=1`/`PYTHONDONTWRITEBYTECODE=1`)로
  제한하며, `OMB_*` 여부와 무관하게 GitHub·모델 제공자·인증·시간제한·DB·슬롯
  변수와 `PYTHON*`/`RUBY*`/`LD_*` 등의 로더 훅을 전달하지 않습니다.
  (2) `child-env` 검사는 그 자체 정리와 무관하게 **상속 환경**을 검사합니다:
  `OMB_`가 아닌 토큰도 포함해 인증·시간제한·DB·슬롯 누출, 게이트 타임아웃
  `600` 이탈, Python 경로 변수와 `PYTHONNOUSERSITE=1` 비활성 상태,
  `LD_*`/`RUBY*` 로더 훅 누출을 모두
  범주별로 보고합니다(값은 표시하지 않음). 실제 러너의 정확한 메모리 보호
  키(`OMB_SUBPROCESS_NICE`, `OMB_MAX_SUBPROCESS_RSS_MB`,
  `OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE`,
  `OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB`)는 보존하며 실패로 보지 않지만,
  부분 문자열이 겹치는 다른 키(예: 토큰)가 면제되지는 않습니다. 과거
  `OMB_RUNNER_GATE_TIMEOUT_SEC=2600`이 기본 600 검사를 깨뜨린 사례가 이
  점검의 계기입니다.
- **도구 경로·출력·시간**: 진단은 trusted checkout에서 실행하고, 도구는
  절대경로로 resolve된 것만 신뢰합니다(상대 PATH 항목/현재 디렉터리 해석은
  거부). 각 프로브 자식은 별도 프로세스 그룹/세션에서 실행하며, 시간제한
  안에 리더와 그 그룹 전체가 끝나야 정상 결과로 인정합니다. 시간초과나
  부모 선종료 후 남은 자손은 그룹 단위로 정리하고, 읽기 스레드와 파이프도
  제한된 시간 안에 종료·정리합니다(관련 없는 프로세스는 신호하지 않음).
  출력은 stdout/stderr 각각 65,536바이트 상한을 지키되 상한 초과는 잘라서
  통과시키지 않고 프로브 실패(`output_overflow`)로 처리해 도구명·기대값
  외의 출력·경로·비밀을 표시하지 않습니다. 시간제한, 잘못된 JSON/빈 응답,
  `check-authoring` 미지원은 서로 다른 상세 코드로 분리합니다.

- **테스트 임시 저장소의 기준**: 운영용 `OMB_DIFF_BASE`는 상위 저장소의
  기준 커밋을 가리키므로 `test_reader_invariants`의 임시 Git 저장소에는
  그대로 넘기지 않는다. 그 테스트에서 `check-task-evidence.py`를 실행할 때만
  서브프로세스 환경에서 이 변수를 제거해 저장소 자신의 `origin/main`과
  대조하게 하며, 부모 환경·다른 검사·운영 정책은 바꾸지 않는다. 명시적
  `--base`는 환경보다 우선한다. 재현:
  `OMB_DIFF_BASE=<임시 저장소에 없는 커밋> PYTHONPATH=src:test python3 -B -m unittest -v test_reader_invariants.ReaderInvariants.test_external_diff_base_does_not_leak_into_temp_repo`
  (정상 근거는 통과하고 잘못된 근거는 여전히 실패해야 하며, 수정 전에는
  정상 케이스가 기준 커밋 오류로 실패한다).

## 한계와 #40 이후 연결 지점

이 진단은 설치된 도구가 고정값과 일치하는지, 프로브가 실제로 동작하는지만
확인합니다. 도구 설치·수정, VM 시작, 원격 전송은 하지 않으며(#40 경로
불변), 점검에 없는 도구나 VM 내부 설정은 `unverified`로 남습니다.
#40 이후에는 trusted checkout의 이 진단을 게이트로 먼저 통과시킨 뒤
기존 설치·전송·분배 경로를 타는 방식으로 연결할 수 있습니다. 현재 이
PR에서는 그 자동 연결을 구현하지 않습니다.
