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

표준 라이브러리만 사용하며, 설치·네트워크·모델 호출을 하지 않습니다.
stdout에는 비민감 JSON 한 줄만 출력되고, `PATH`나 환경변수 값은 표시하지
않습니다. 종료 코드: `0` 정상, `1` 환경 누락, `2` 버전 차이, `3` 점검
실패, `4` 코드 결함(고정값 파일 오류 포함). 검증할 수 없거나 누락된 항목은
통과로 처리하지 않습니다.

## 프로필

명시적으로 요청한 프로필만 요구합니다. 프로필을 주지 않으면 전체를
점검합니다.

| 프로필 | 점검 항목 |
| --- | --- |
| `core` | Python, Ruby, 테스트 child 환경 위생 |
| `lean` | Lean |
| `math` | Typst, typst-lint, Math Agent Linter |
| `docker` | Docker (명시적으로 요청할 때만 실제 컨테이너 점검) |

예: `--profile lean --profile math`, 전체 점검은 `--all`.

## 고정 버전 (`VM_TOOLCHAIN.json`)

Python 3.12.3, Ruby 3.2.3(+json/yaml 로드 확인), Lean 4.24.0
(`leanprover/lean4:v4.24.0`), Typst 0.15.1, typst-lint 0.4.0-rules,
Math Agent Linter 0.1.0과 `linters/math-agent-linter/uv.lock`의 SHA-256
`6153aaebe082df5323e50864d5067bb7b9c6b9f5214564619abd290fe2705c7f`,
Docker 이미지
`python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149`.

고정값 파일은 키·버전 형식·다이제스트를 엄격히 검증하며, 어긋나면 코드
결함으로 실패합니다. 점검 결과에서 항목마다 `checked`(검증됨)와
`unverified`(미검증)를 구분합니다.

## 도구별 주의

- **typst-lint**: 버전 문자열만으로 통과시키지 않습니다. 공개 `6840f3e`
  버전과 Mac 도구는 버전 문자열이 같아도 기능이 다릅니다. 격리된 임시
  `.typ` fixture로 실제 `check-authoring`와 JSON 계약을 확인합니다.
  대체 구현을 만들지 않습니다.
- **Math Agent Linter**: 네트워크·모델을 호출하지 않고 실행 파일의 실제
  명령 지원, 설치 환경의 패키지 버전, `uv.lock` 해시를 진단합니다.
  잠금 파일이 있는 것만으로 설치가 일치한다고 단정하지 않습니다.
- **Docker**: `--profile docker`일 때만 `--pull=never --network none
  --read-only --cap-drop ALL --security-opt no-new-privileges`로,
  비공개 `0700` 임시 디렉터리의 마커를 read-only로 바인드해 host
  UID:GID로 읽고 일치 여부를 확인합니다. 임의 저장소·홈 마운트나 권한
  상승은 하지 않습니다.
- **child 환경**: 테스트가 상속하는 `OMB_*` 타임아웃·DB·슬롯·인증 변수와
  Python 사용자 패키지 관련 변수 누출을 점검합니다(값은 표시하지 않음).
  실제 러너의 메모리 보호 설정은 보존하며 실패로 보지 않습니다. 과거
  `OMB_RUNNER_GATE_TIMEOUT_SEC=2600`이 기본 600 검사를 깨뜨린 사례가 이
  점검의 계기입니다.

## 한계와 #40 이후 연결 지점

이 진단은 설치된 도구가 고정값과 일치하는지, 프로브가 실제로 동작하는지만
확인합니다. 도구 설치·수정, VM 시작, 원격 전송은 하지 않으며(#40 경로
불변), 점검에 없는 도구나 VM 내부 설정은 `unverified`로 남습니다.
#40 이후에는 trusted checkout의 이 진단을 게이트로 먼저 통과시킨 뒤
기존 설치·전송·분배 경로를 타는 방식으로 연결할 수 있습니다. 현재 이
PR에서는 그 자동 연결을 구현하지 않습니다.
