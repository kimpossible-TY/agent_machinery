# GPT Dots 실험 재확인 이벤트

[Experiment Manager](../runner/EXPERIMENTS.md)의 `runner.experiment_recheck`를 로컬에서 재현한다. 현재는 서버에 연결되지 않은 모의 연동이다. 운영 엔드포인트, 기존 승인 이벤트, 설치 디렉터리, 실제 구독을 변경하지 않는다.

## 발송 형식 확인

저장소 루트에서 합성 예시를 생성한다. 원장과 전송 대기열에는 접근하지 않는다.

```sh
runner/bin/experiment-manager preview-event \
  --reason measurement_blocked --as-of 2026-12-26T00:00:00Z
```

[이벤트 정의](../runner/experiments/dots-event.json)와 [봉투 스키마](../runner/experiments/dots-envelope.schema.json)를 함께 관리한다. `data`에는 `project`, `experiment_id`, `revision`, `occurrence`, `reason`만 둔다. 실험 범위는 `agent_machinery / finder-ranking / 1`로 고정했다. 원문, 사용자 이름, 경로, URL, 명령, 승인 정보, 인증값은 본문에 넣지 않는다.

| 우선순위 | 사유 | 다시 확인할 항목 |
|---:|---|---|
| 1 | `rollback_needed` | 정식 적용 뒤 회귀와 복귀 절차 |
| 2 | `safety_violation` | 관찰 중 안전 위반과 영향 범위 |
| 3 | `decision_overdue` | 담당 결정 기한과 미결 사유 |
| 4 | `measurement_blocked` | 자료 누락과 측정 복구 계획 |
| 5 | `review_due` | 표본 목표, 검토일, 다음 선택지 |

다섯 사유의 형식을 모두 검증한다. 현재 로컬 원장은 적용 권한을 다루지 않으며 실제 적용 후 회귀를 감지하지 않는다. 실험 시작, 우선순위 변경과 재발은 모의 사건으로 검증할 수 있다.

## 격리된 동작

1. [모의 구독기](experiment_events.py)는 명시한 시험 수신기와 `https://events.invalid/experiment`만 받는다. 대상·주체·프로젝트·호환성을 확인하고 기존 challenge와 서명 함수를 재사용한다. 메모리에서만 구독 자격을 보유한다. 실제 WSGI 경로에 등록되지 않는다.
2. [재생 대기열](../runner/src/omb_runner/experiments/outbox.py)은 시험에서 별도 SQLite 파일을 연다. 구독 시점의 원장 위치와 열린 사건을 기록하고 그 이전의 사건은 보내지 않는다. 처리 위치와 발송 후보는 한 트랜잭션으로 기록한다. 중간에 이미 해소된 사건은 건너뛴다. CLI와 기본 Runner에는 대기열을 켜는 경로가 없다.
3. [모의 전송](experiment_dispatch.py)은 유효한 구독과 최신 사건을 다시 확인한다. 한 시도에 60초 동안 처리권을 부여하며 응답을 잃으면 같은 `eventId`와 본문으로 제한 재시도한다. 시각과 서명은 다시 생성한다. 구독 상한은 24시간, 사건 유효 기간은 30분, 총 시도는 4회다. 기본 간격은 10·60·300초다. 모의 전송기는 수신기가 제공한 대기 시간과 추가 지연을 반영할 수 있다.
4. 2xx는 수신처가 요청을 받았다는 기록이다. 410은 해지, 413은 크기 오류로 종결한다. 응답 불명·408·429·5xx는 한도 내에서 재시도하고 리디렉션을 따라가지 않는다. [별도 재조회 함수](experiment_reader.py)는 별도 권한과 현재 사건 식별자가 모두 일치할 때만 제한된 요약을 반환한다. 승인·적용·재개·병합 기능은 없다.

## 회귀 검사

```sh
(cd runner && PYTHONPATH=src:test python3 -B -m unittest test_experiment_events test_experiment_outbox)
(cd runner-observer-mcp && PYTHONPATH=.:tests python3 -B -m unittest \
  test_dots_experiment_subscription test_experiment_delivery test_experiment_reader)
```

## 배포 전에 남은 일

현행 `runner.approval_recheck` 및 PM·워크플로 확장과의 공존을 실제 설치본에서 검증해야 한다. 현재 테스트는 권한 분리와 호환성 거부를 모의한다. 운영 주체 인증, 승인된 수신처 결합, 자격 저장·철회, 발송량 제한과 장애 복구, 실제 Dot의 수신 및 재조회는 별도 작업이다. 사용자 승인과 수신 확인 없이 운영 연결을 켜지 않는다.
