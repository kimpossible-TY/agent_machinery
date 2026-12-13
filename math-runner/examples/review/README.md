# 수학 원고의 여섯 가지 검수

저장소 루트에서 실행한다. `math-runner review`는 설치된 `math-agent-linter review`에 검수를 전달한다. 두 명령 모두 기본값은 **로컬 미리보기**다. 아래 예제는 독립된 Typst 발췌문이며, 일부는 검사를 위해 수학적 오류를 포함한다.

| 확인할 내용 | 명령과 검토할 결과 |
|---|---|
| 정리의 가정이나 결론 변경 | `impact`의 `changes[].uses`에서 직접 적용을 확인한다. `indirect`는 후속 검토용 인용 경로다. |
| 증명 전략 | `compare --check strategy`가 핵심 논법의 일치, 차이, 부분 중복, 비교 불가를 판정한다. |
| 선수지식 | `read --check prerequisites`가 앞에서 도입한 내용과 대조한다. `forward_references`에는 뒤에서 정의되는 라벨의 줄 번호가 나온다. |
| 다음 도구의 필요성 | `read --check anticipation`이 앞부분만 읽은 판정과 도구가 등장하는 문단의 판정을 결합한다. |
| 개인 문체 | `compare --check style`이 원본과 수정본을 가린 상태로 두 번 비교한다. `calibrate-style`은 과거 편집으로 이 방식을 평가한다. |
| 수정 회귀 | `compare --check regression`이 가정, 결론, 논증, 설명을 각각 확인한다. `text_changes`는 사라지거나 추가된 수식·참조의 위치다. |

## 증명과 수정본 비교

```sh
d=math-runner/examples/review
math-runner review compare "$d/pairing.typ" "$d/induction.typ" --seed 20261213
math-runner review compare "$d/pairing.typ" "$d/omission.typ" --check regression
math-runner review compare "$d/division.typ" "$d/division.typ" \
  --before-lines 1:1 --lines 3:3 --check regression
```

첫 예제는 양끝을 짝짓는 방법과 귀납법을 비교한다. 두 번째는 계산 과정을 압축했다. 세 번째는 0이 아닌 수로 나눈다는 조건이 사라진 경우다. 모델을 호출하지 않아도 미리보기에서 조건식 위치를 확인할 수 있다. 표기가 바뀐 경우에도 위치가 잡힐 수 있다. `flagged_axes`에는 모델이 손실 또는 변경으로 판정한 항목, `review_axes`에는 보류까지 포함한 검토 대상이 나온다.

`--check`를 반복해 범위를 좁힌다. 생략하면 해당 명령의 검사를 모두 준비한다. 비교 순서는 발췌문의 해시로 초기화하며 `--seed`로 고정할 수 있다. 문체의 기본 기준은 편집 기록에서 정리한 11개 원칙이다. `--profile FILE`은 기본 기준을 JSON 문자열 배열로 교체한다. 예를 들어 `["Introduce a problem before giving its construction."]`을 쓸 수 있다. 프로필도 실제 요청에 포함된다.

## 독자 관점과 선수지식

```sh
math-runner review read "$d/reader.typ" --lines 5:5 --show-input
math-runner review read "$d/motivated.typ" --lines 5:5
math-runner review read "$d/reader.typ" --prior "$d/prior.typ" --lines 5:5 --check prerequisites
```

`--lines`는 양 끝을 포함하는 1부터 시작하는 줄 범위다. 짧은 한 문장도 지정할 수 있다. 범위를 생략하면 산문 문단을 순서대로 선택한다. `--subsection S01`로 소절을 고르고, `--offset`과 `--limit`으로 문단을 최대 10개씩 읽는다. JSON의 `scope.next_offset`이 남아 있으면 다음 페이지가 있다.

첫 요청은 대상 줄 직전까지의 용어 요약과 최근 6,000자만 읽는다. 두 번째 요청에서 대상 문단을 보여 준다. `anticipated`는 앞에서 구체적 필요가 제기되고 뒤에서 그 필요에 맞는 도구가 나왔음을 뜻한다. 동기가 등장 시점에 설명되면 `motivated_at_introduction`, 빠졌으면 `motivation_gap`이다. 판단이 엇갈리면 `inconsistent`, 일상적인 계산이면 `not_applicable`로 구분한다.

앞서 읽은 파일은 `--prior FILE`을 반복해 지정한다. 정의, 결과, 기호를 요약하므로 선행 지식 전체를 대표하지 않는다. 독자에게 가정할 지식은 `--glossary FILE`로 짧게 보충할 수 있다. 앞부분에 없던 지식이나 뒤의 답이 섞이지 않게 입력을 검토한다. 뒤에 나오는 전역 라벨은 로컬에서만 추적한다. 선행 참조는 오류를 확정하는 근거가 아니다.

## 정리 변경 후 검수 순서

```sh
math-runner wiki impact --repo-root "$d/book" --label neighbors
math-runner review impact --repo-root "$d/changed" --baseline "$d/book/rules/math-wiki.json"
```

위키를 새로 쓰기 전의 `rules/math-wiki.json`을 기준으로 삼는다. 이미 갱신했다면 `--baseline`으로 이전 카드 배열을 제공한다. 첫 예제는 모든 정수에서 양의 정수로 적용 범위를 좁힌 정리를 두 곳에서 인용한다. 다음 예제는 이를 음수에 적용한다. `priority=first`인 직접 적용부터 확인하고, `inspect`와 간접 인용 경로를 살핀다. 검수는 카드 갱신이나 적용을 실행하지 않는다.

전역 `@label`과 `#ref(<label>)`을 추적한다. `--include-aliases`를 추가하면 카드에 등록한 별칭도 직접 검토 후보에 넣는다. 별칭은 간접 경로를 늘리지 않는다. 같은 이름의 지역 태그, 외부 프로젝트, 주석, 문자열, 원시 코드, 숨김 파일, 빌드 폴더와 심볼릭 링크는 탐색 대상에서 제외한다. 매크로로 생성된 참조나 암묵적 의존성은 놓칠 수 있다. 라벨이 없거나 모호하면 `problem`과 발견된 인용 위치를 남긴다. 한 페이지에 직접 후보를 최대 20개까지 평가한다.

## 실행과 결과 보관

- `--json`은 전체 구조를 출력한다. `--show-input`은 외부 요청에 들어갈 원문까지 보여 주므로 출력물 관리에 주의한다. 사용자가 직접 선택한 원문 안의 주석과 경로는 자동으로 지워지지 않는다.
- `--live`를 명시하면 선택된 원고와 기준이 Gemini로 전송되고 요금이 발생할 수 있다. `--expect-request-sha256 HASH`를 함께 주면 미리보기와 다른 입력을 전송 전에 거부한다. `--max-calls N`은 한 명령에서 캐시 확인 전에 계산한 요청 상한이다. 1부터 20까지 설정할 수 있다. 여러 명령을 합산하는 한도는 호출자가 관리한다.
- 실제 평가는 기존 린터 캐시를 사용한다. `--no-cache`로 읽기와 쓰기를 모두 끌 수 있다. 실제 평가에서 `--json`으로 저장한 응답은 같은 인자에 `--decision-file REPORT.json`을 붙여 오프라인으로 다시 읽을 수 있다. 문서, 질문, 기준 또는 순서가 바뀌면 재생을 거부한다.
- `uncertain`은 신뢰도 0.8 미만, `unclear`는 모델이 근거 부족을 선택한 경우다. 두 방향에서 결과가 달라지면 `order_sensitive`로 표시한다. `orientations`와 `raw_choice`에서 원래 응답을 확인한다. 판정의 신뢰도는 증명이 옳을 확률을 뜻하지 않는다.
- 종료 0은 미리보기, 후보 없음 또는 검수 결과 생성을 뜻한다. 입력 오류나 중단된 실평가는 종료 2다. `incomplete`면 `call_count`와 미평가 항목을 확인한다. 어떤 결과도 게이트 통과, 자동 수정, 실행 승인으로 이어지지 않는다.

[실제 편집 평가와 재생 예제](../../validation/2026-12-13-math-review/README.md)
