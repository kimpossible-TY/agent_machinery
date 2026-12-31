# LOG-01 · 필수 테스트 로그의 통과 조건

구조화된 로그를 요구하는 명령에 적용한다. 명령이 성공하고, 시간 초과가 없고, 검사 도구가 성공하고, 응답이 `status=ok` 및 `result.test_status=passed`인 경우에만 통과한다.

- `Specs/RequiredLog.lean`은 입력 분류의 타입과 요구 조건을 정의한다.
- `Model/RequiredLog.lean`은 판정을 계산한다. `Proofs/RequiredLog.lean`은 모든 입력에서의 동치와 정상·근거 누락 사례를 증명한다.
- `theorems.json`은 검사할 이름과 독립적으로 기술한 명제 타입이다. `check.py`는 세 타입을 Lean에서 대조하고 각 정리에 대해 `#print axioms`로 공리 의존성이 없음을 확인한다.
- `Generate.lean`은 판정 모델을 실행해 64개 입력의 참조표를 만든다. Python의 테스트는 같은 입력에 실제 응답 분류기를 사용하며 일반 검사, Deliver 사전 검사, 격리 테스트를 함께 실행한다.

## 검사

저장소 루트에서 Python 3.11 이상으로 참조표와 실제 호출 경로를 확인한다. 이 경로에는 Lean이 필요 없다.

```sh
(cd runner && PYTHONPATH=src:test python3 -B -m unittest test_required_log_oracle test_required_log_contract)
```

검증용 환경에 Lean 4.24.0을 미리 준비한다. 다음 명령은 이전 빌드 파일을 읽지 않고 임시 폴더에서 소스를 컴파일한다. 누락된 정리, 바뀐 명제 타입, 미완성 증명, 공리, 도구 버전 불일치, 누락·중복된 입력 및 저장된 표와의 차이는 실패다. 도구가 없는 경우도 미검증으로 종료한다.

```sh
python3 -I -B runner/verification/check.py --scope log
```

명세를 의도적으로 변경할 때만 이 디렉터리에서 새 표를 별도 파일로 생성해 변경 이유와 함께 검토한다.

```sh
lake build
candidate=$(mktemp)
lake env lean --run Generate.lean > "$candidate"
diff -u oracle/required_log.csv "$candidate"
```

## 보장 범위

Lean에서는 명령 상태와 응답이 이미 분류되었다고 가정한다. 프로세스 실행, JSON 해석, 로그 형식 판별, SHA 대조, Python 구현은 테스트 범위에 속한다. 명령 실패나 시간 초과 시 실제 로그 도구는 실행하지 않는다. 이 경우 표의 나머지 입력은 결과에 영향을 주지 않는다.

명세·검사기·정리 목록 변경은 기존 기준에서 독립적으로 검토한다. 이 검사는 소스 및 컴파일러를 신뢰하는 개발용 검사이며 실행기의 승인, CI 게시, 자동 병합을 수행하지 않는다.
