# Experiment Manager 소스 대조

`list`와 `status`는 [등록부](experiments/registry.json)를 조회한다. `inventory`는 지정한 Git 작업 트리의 Python 선언을 읽어 등록부와 비교한다. 이 명령은 대상 코드를 실행하거나 실험을 승인하지 않는다. 결과의 `execution_authorized`, `notifications_enabled`, `eligible_for_promotion`은 모두 `false`다.

## 사용 방법

이 명령이 포함된 체크아웃의 루트에서 Python 3.11 이상과 Git으로 실행한다. 인자 없는 조회는 현재 체크아웃이 대상이다. 다른 체크아웃은 저장소 루트 경로를 지정한다.

```sh
runner/bin/experiment-manager inventory
runner/bin/experiment-manager inventory --repo /path/to/checkout
runner/bin/experiment-manager inventory --repo /path/to/checkout --profile /path/to/profile.json --project lagrangian
```

신뢰한 기준과 후보를 각각 확인한다. 프로젝트별 경고 규칙을 비교하려면 관리자가 사용하는 프로필과 프로젝트 이름을 함께 지정한다. 예시 프로필과 운영 프로필은 다를 수 있다.

| 결과 | 해석 |
|---|---|
| `unregistered` | 선언을 찾았으나 등록된 위치와 일치하는 항목이 없다. |
| `missing` | 확인해야 할 소스나 등록된 선언을 찾지 못했다. |
| `pending_source` | 다른 브랜치나 연구 자료에서 가져올 소스의 통합 기록을 확인하지 못했다. |
| `unscanned` | 파일을 읽거나 분석하지 못했거나 일부 선언을 확정할 수 없다. |
| `version_changed` | 확인한 버전이 등록값과 다르거나 등록된 버전을 찾을 수 없다. |

종료 코드 0은 조회가 끝났다는 뜻이다. 파일별 미확인 사유와 실제 소스의 변경을 검토한 뒤 등록부를 갱신한다. 정의나 측정 계약이 바뀌면 새 개정 번호를 사용한다.

## 범위

Git에서 추적하거나 무시하지 않은 Python 파일 중 스캐너가 지원하는 범위를 대조한다. [분석 모듈](src/omb_runner/experiments/ast_scan.py)은 명시적인 문자열 표식, Shadow 클래스, 명령과 정적으로 확인 가능한 일부 상수 버전을 다룬다. 계산된 명령, 간접 호출, 외부 배포 상태, 다른 언어의 신규 기능은 별도 확인이 필요하다. 정적 표식이 없는 연관 기능도 등록부에서 추적한다.
