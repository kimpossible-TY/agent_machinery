# 요청과 검수표 비교, EGM 검수 순서 추천

두 도구 모두 검토할 위치를 찾기 위한 보조 수단입니다. 결과의 `advisory_only`는
참이고 `execution_authorized`, `product_verified`, `evidence_verified`는 거짓입니다.
기존 검수자, 테스트, 승인 및 커밋 확인 절차는 그대로 적용됩니다. 아래 예제는
`agent_machinery` 루트에서 실행합니다.

## 1. 요청에서 빠진 검수 항목 찾기

사용자가 요청한 기능을 검수표와 독립적으로 준비합니다. 검수표에서 요구사항을
역으로 만들면 둘 다 빠뜨린 동작을 찾기 어렵습니다. UTF-8 텍스트 파일은 빈 줄을
제외한 각 줄에 원본 줄 번호를 붙입니다. 식별자를 유지하려면 다음처럼
`.json` 파일을 사용합니다.

```json
{"requirements":[{"id":"resume","text":"다른 기기에서도 마지막 페이지부터 읽을 수 있다."}]}
```

기본 동작은 오프라인 미리보기입니다. 아래 두 번째 명령은 모의 응답을 재생합니다.

```sh
sample=runner/examples/semantic
runner/bin/omb-runner acceptance-coverage \
  --requirements "$sample/requirements.txt" --plan "$sample/plan.json"
runner/bin/omb-runner acceptance-coverage \
  --requirements "$sample/requirements.txt" --plan "$sample/plan.json" \
  --decision-file "$sample/fixture.json"
```

[예제 검수표](examples/semantic/plan.json)는 같은 기기에서 책을 다시 여는 동작만
확인합니다. 구조 검사를 통과해도 [원문](examples/semantic/requirements.txt)의
두 번째 요구사항인 기기 간 동기화는 빠져 있습니다. 예제 출력은
`coverage_counts={"covered":1,"missing":1}`, `review_recommended=["L2"]`입니다.
`candidate_case_id`는 가장 관련 있는 항목 하나를 가리킵니다. 판정에는 전체 필수
항목을 사용합니다.

| 시점 | 입력 | 확인할 항목 |
| --- | --- | --- |
| 계획 | `--requirements FILE --plan PLAN` | `coverage`의 `covered`, `partial`, `missing`, `contradicted`, `unclear` |
| 결과 취합 | 같은 인자에 `--results RESULTS` 추가 | `observation`의 `supported`, `partial`, `not_shown`, `contradicted`, `unclear` |

먼저 [omb-common acceptance-check](../common-tools/README.md)로 동일한 입력
스냅샷을 검사합니다. 계획이 잘못됐거나 제출한 결과가 대상 버전과 다르거나 필수
검수가 미완료이면 분류 전에 중단합니다. 실패 원인은 원본에
`common-tools/bin/omb-common acceptance-check --plan PLAN --results RESULTS`를
실행해 확인합니다. 설계 시에는 `--results`를 생략합니다.

실제 분류에는 `--live`를 추가합니다. 요청 텍스트와 필수 항목의 `mode`,
`preconditions`, `steps`, `expected`, 결과가 있을 때의 `observed`가 전송됩니다.
원래 ID는 별칭으로 치환하고 담당자·증거 파일·경로·검수 배정 정보 필드는 전송하지
않습니다. 관찰 내용에서 결과를 확인하기 어려우면 계획이 충실해도 다시 확인할
목록에 넣습니다. 각 파일은 최대 1 MiB이고 요구사항은 1~40개, 각 4,096자까지,
필수 검수는 1~100개입니다. 전체 요청 크기 제한도 함께 적용됩니다.

## 2. 문서와 구현이 어긋나는 위치부터 검토하기

```sh
repo=/path/to/repo
rev=$(git -C "$repo" rev-parse HEAD)
runner/bin/omb-runner egm-search --repo "$repo" --revision "$rev" \
  --document docs/design.md --preview
runner/bin/omb-runner egm-search --repo "$repo" --revision "$rev" \
  --document docs/design.md --line 42 --term 'default_limit' --preview
```

의미 검수 옵션이 없으면 기존 로컬 경로·문자열 검색을 수행합니다.
`--preview`를 `--live`로 바꾸면 해당 커밋의 문서 문장과 구현·테스트 발췌문을
전송합니다. 각 발췌는 파일당 최대 8줄, 줄당 240자이고 문서 문장은 최대 500자입니다.
로컬 파일 경로 필드는 전송하지 않습니다. 명령 출력에는 원래 위치와 검색 결과가 남습니다.

* 자동 검색은 문서에서 백틱으로 감싼 5~100자 식별자(예를 들어 `open_book`,
  `open-book`, `openBook`)를 찾습니다. 같은 식별자가 다른 문장에 나와도 개별 비교합니다.
  최대 24개 문서에서 총 24개 문장을 표본 추출하고 각 문장의 구현·테스트 후보를
  하나씩 비교합니다. `prefetched_search.status`가 `limit` 또는 `time_limit`이면
  일부만 조사했습니다. 결과는 `prefetched_search.semantic.review_order`에 있습니다.
* 특정 문장에는 `--line`과 1~8개의 `--term`을 사용합니다. `--path-prefix`와
  `--limit`(종류별 기본 5개, 최대 20개)으로 후보를 조정할 수 있습니다.
  `semantic.review_order`는 관련도가 높은 파일을 먼저 표시하고 기존 문자열
  검색 결과도 보존합니다. 식별자가 없거나 표현이 다른 문장은 직접 검색어를 지정합니다.

우선순위는 문서와의 충돌(`contradicted`), 테스트 공백 가능성(`test_gap`),
근거 부족(`insufficient`), 낮은 신뢰도(`uncertain`), 미평가(`not_evaluated`),
구현과 테스트 모두의 뒷받침(`supported`) 순입니다. 미검색은 구현 부재의 근거가
될 수 없습니다. 발췌문 밖의 구현과 실제 테스트 결과까지 독립적으로 확인합니다.

`start` 또는 `review`의 EGM 검수에 통합하려면 `--live-egm`을 명시합니다.
`codebase_search`가 켜진 `codebase-details` 렌즈에서만 사용하며, 선행 검사
실패와 dry run에서는 호출하지 않습니다. 보호된 병합 후보의 검수 설정 재정의는
거부합니다. 순서는 검수 프롬프트와 `reports/egm/document_references.json`에
반영됩니다. 같은 실행에서 해당 렌즈를 재시도할 때 커밋·후보·입력과 질문이
동일하면 저장된 분류 또는 호출 실패 상태를 재사용합니다. 이때 `reused=true`이고
사용량은 원래 요청의 수치입니다. 분류에 실패해도 기존 검색 후보와 독립 검수가 유지됩니다.
`--live-selector`는 이 옵션을 활성화하지 않습니다.

## 호출과 결과 해석

* 독립 명령은 러너의 작업이나 배정을 만들지 않습니다. `--preview`,
  `--decision-file FILE`, `--live` 중 하나만 사용합니다. 미리보기와 모의 응답은
  `simulation=true`입니다. 모의 응답은 [예제](examples/semantic/fixture.json)처럼
  미리보기의 `request_sha256`과 각 질문의 모든 선택지에 대한 확률을 넣습니다.
  입력이나 질문, EGM의 커밋·후보가 바뀌면 다시 만듭니다.
* `--live`와 `--live-egm`은 Runner와 Selector가 모두 `gemini-decision-2`를
  지원해야 합니다. 모델 버전이 맞지 않으면 전송 전에 중단합니다. 새 Runner가
  `incompatible_selector`를 반환하면 `OMB_MODEL_SELECTOR_ROOT`가 가리키는
  Selector 버전을 확인하세요. 같은 요청의 실패도 체크포인트에 저장되므로
  버전을 맞춘 뒤 새 실행으로 다시 확인하세요. 오프라인 재생은 기존 모델의
  기록도 요청 해시와 응답 형식이 일치하면 허용합니다. 재생 결과의 `model`은
  저장된 기록의 출처 문자열입니다. 수동 기록의 `manual`도 허용하며 출처가 없으면 `null`입니다.
* 실제 호출은 [Selector의 키 설정](../model-selector/README.md)을 사용합니다.
  Gemini Decisions에 한 묶음으로 보내며 비용이 발생할 수 있습니다.
  민감한 텍스트나 코드가 포함된 경우 외부 전송 권한과 발췌 범위를 먼저 검토하세요.
  요청 본문 제한은 192 KiB입니다. 모델 호출은 HTTP 12초, 어댑터 프로세스는 16초로
  제한합니다. 후보가 없으면 호출하지 않습니다.
* 신뢰도 0.80 미만은 `uncertain`으로 표시합니다. 검수표에 포함됐다는 답과
  대응 항목이 모순돼도 같은 상태가 됩니다. 미리보기와 분류 실패 시의 행은
  `not_evaluated`입니다. `unavailable`, `input_too_large` 또는 잘못된 입력은
  독립 명령에서 종료 코드 2를 반환합니다. 종료 코드 0은 조회·보고 성공을 의미하며
  누락이나 충돌도 보고서에 포함됩니다.
* 2026-12-13 실제 API 확인에서 위 한글 예제는 같은 기기 확인과 기기 간 누락으로
  구분됐습니다. 별도 임시 저장소에서는 문서와 구현이 반대인 함수가 첫 번째,
  테스트 없는 함수가 두 번째로 제시됐습니다. 이 관찰만으로 전체 저장소 탐지율이나
  검수 시간 단축을 추정할 수 없습니다.

## Decision 2 전환 시 오프라인 검증

2026-12-17에 커밋 `5eab23fedcd93af26888238a45355081ecdec817`에서
아래 두 검사를 실행했다. 외부 API 호출은 없었다.

* 위의 `acceptance-coverage` 예제에서 Runner와 Selector 모두 이 커밋을 사용했다.
  임시 검수표를 쓸 수 있는 환경에서 전체 CLI가 종료 코드 0을 반환했다.
  질문 4개에 대해 `evaluated`, `covered=1`, `missing=1`, `model=null`을 확인했다.
  요청 SHA-256은 `16dd86784fca172576b7858bef982d452aaf113dd1558ee8f7c371902ed28a4c`다.
* 이 커밋의 수학 린터를 사용해 저장소 루트에서
  `python3 math-runner/validation/2026-12-13-math-review/verify.py`를 실행했다.
  별도 보관한 `2026-12-12-editorial-feedback/cases.json`을 로컬에서 연결했을 때
  미리보기 9개가 일치하고 저장 응답 2개가 재생됐다. 보정 요청의 SHA-256은
  `091a90b9cc39136e2e05265745a61f6021a49bf54513d1204dd8463a8997d49f`다.
  이 파일이 없는 체크아웃에서는 결과의 `unavailable_inputs`에 `calibration`이 표시된다.

## 선택형 응답의 확률 합 허용 오차

Decision 2로 전환해도 저장한 응답을 같은 방식으로 재생하기 위해 각 경로의
기존 계산식과 부동소수점 판정을 유지한다. 다음은 확률 합 때문에 거부하는 조건이다.

| 용도 | 거부 조건 |
| --- | --- |
| Model Selector의 라우팅 추천과 Runner의 의미 검수(보조 신호) | `abs(sum(p) - 1) > 0.02` |
| 수학 문서 비교·평가용 `math-agent-linter review`(더 엄격한 분포 검증) | `abs(math.fsum(p) - 1) > 0.01` |

여기서 `p`는 선택지별 확률 목록이다. 다른 조건이 모두 맞을 때 합이 0.985 또는
1.015이면 추천과 의미 검수에서는 인정하고 수학 `review`에서는 거부한다.
`section-check`, `reader-check`, `document-check`의 공통 파서는 확률 합을 검사하지 않는다.

십진수 경계의 포함은 보장하지 않는다. 예를 들어 `[0.90, 0.08]`과 `[0.90, 0.12]`의
계산 오차는 약 0.020000000000000018이어서 추천과 의미 검수에서 거부한다.
`[0.90, 0.09]`와 `[0.90, 0.11]`도 수학 `review`에서 같은 이유로 거부한다.
다지선다에서도 합산과 뺄셈의 반올림이 영향을 준다. 구버전 Selector의 오프라인
재생과 일치하도록 별도 반올림이나 오차 보정을 추가하지 않는다.
