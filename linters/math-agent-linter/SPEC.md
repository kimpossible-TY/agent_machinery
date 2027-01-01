# math-agent-linter 설계 및 0단계 명세서 (Phase 0 Specification)

개인화 검증에서 `section-check`, `reader-check`, `document-check`의 입력이 후보 사본이면 `--logical-target`에 프로젝트 내 원고 경로를 지정한다. 참조와 용어집은 그 경로의 프로젝트 문맥에서 찾고, 원고 본문과 해당 원고의 정리 카드는 후보 사본으로 검증한다. 조판이 임시 프로젝트에서 이루어지면 `document-check`의 `--render-root`로 조판 루트를 의미 검사용 `--repo-root`와 분리하고, 후보 사본은 `--logical-target`을 기준으로 프로젝트 상대 위치에 배치한다. 다른 조판 위치가 필요하면 `--replace-in-repo`로 `--render-root`(기본값은 `--repo-root`) 기준 상대 경로를 지정한다. 책 개인화에서는 `--compile-mode book --theme both --verify-input --verify-single-include`로 실제 `main.typ`을 컴파일하고 테마별 입력 목록에 후보가 있는지 확인한다. 이 모드에서는 후보를 한 번 직접 포함하는 리터럴 `#include "…"` 앞뒤의 조판 위치를 확인하고, 지연 배치된 그림을 발췌 경계 전에 배치한다. 두 테마의 발췌는 첫 제목 앞의 본문과 이후 모든 절을 포함한다. 조판 위치를 확인할 수 없으면 검사를 중단한다. `excerpt-heading`은 조판 없이 발췌 가능한 제목을 검사한다. 평가 JSON의 `api_called`는 실제 외부 요청 시도 여부를 기록하고 `cache_stats`는 캐시 적중을 별도로 보고한다. 개인화 최종 검사는 `--no-cache`로 실행한다.

## 1. 목적 및 도구 간 역할 경계

`math-agent-linter`는 수학 Typst 노트를 작성하는 AI 에이전트가 저자의 탐색적·동기 중심 서술 스타일과 인지적 가독성 기준을 끝까지 일관되게 유지하도록 **`gemini-decision-2` (Gemini Decisions API)** 기반으로 평가·진단하는 의미론적 Linter다.

* **원본 집필 스타일 기준서**: [TARGET_WRITING_STYLE.md](./TARGET_WRITING_STYLE.md) (기존 `SKILL.md`에서 저장소 루트 스킬 혼동을 막기 위해 개명)
* **`typst-linter`와의 엄격한 경계** (`../typst-linter`):
  * 괄호 스크립트(`$X^(i)$`), `#paragraph_tab` 빈 줄·위치·대문자화 규칙, `#proof[...]` 뒤 공백, `#dots_space #footnote`, `#highlight` / `#highlighted` 내부 수식 배제(`pde.text-only-highlight`), `#project-ref("...", <label>)` 인자·카탈로그 검증, 그리고 **`#proof[...]` 내 불릿/번호 리스트 금지(`authoring.no-list-in-proof`), 기계적 청사진 라벨(`Given:`, `Gap:`, `Check 1:`) 금지(`authoring.no-scaffolding-label`), 블록 `title:` 내 세미콜론·교과서 출처 번호 금지(`authoring.clean-block-title`)** 등 모든 결정론적 Typst 코드·구문·구조 불변식은 `typst-linter`가 전담한다.
  * `math-agent-linter`는 기계적 규칙을 중복 검사하지 않고 오직 **수학적 신뢰성, 논리 입자도(Zero-Gap), 서사 밀도(Tail Collapse 방지), 독자의 인지·시선 피로 최소화, 참조 재연결성, 시각화의 의미적 명확성**에만 집중한다.
  * 문서 검사에서 `B_title_purity`는 제목이 수학적 대상이나 주장을 제대로 설명하는지 평가한다. 통용되는 사람 이름을 포함한 정리명도 설명이 충분하면 허용한다. 제목 판단의 신뢰도가 기준보다 낮으면 검토 표시와 원래 응답을 남기고 자동 차단에서 제외한다.

---

## 2. 실증 데이터 기반 핵심 실패 패턴 및 보강 원칙

### 2.1 기준 데이터셋 (`Partial_Differential_Equations`)
* **Gold Positive (합격 정본)**: `chapter 3` 전체 (`3.3.typ`, `3.4.typ`, `3.5.typ`, `3.6.typ`) 및 `Supplementary/Schwartz_kernel_theorem.typ`
* **Hard Negative (미통과 사례)**: `chapter 4/4.1.typ`

### 2.2 집중 차단할 5대 실패 패턴 (개정 `TARGET_WRITING_STYLE.md` 반영 대상)
1. **후반부 교과서 요약체 붕괴 (Tail Collapse)**:
   문서 초반에는 동기와 구성을 충실히 전개하다가 중반 이후 출력 길이를 줄이기 위해 동기 없이 `#proposition`과 5~10줄짜리 압축 증명을 연달아 나열하는 현상.
2. **공간 지시 산문(Spatial Deixis)으로 인한 시선 왕복 피로**:
   수식을 먼저 적어놓고 아래 산문에서 `"우변의 첫째 항은..."`, `"가운데 적분은..."`, `"두 번째 도함수의 두 항은 각각..."`처럼 말로 수식 내부 위치를 가리켜 독자의 시선을 위아래로 왕복시키는 패턴. 이러한 설명이 필요할 때는 산문 지시를 제거하고 수식 내부 인플레이스 `mannot`(`mark` / `markub` + `#annot`) 또는 의미 있는 중간 기호 도입으로 해결한다.
3. **말로 풀어쓴 대수(Verbal Algebra) 피로**:
   부등식 사슬, 다항 계수 상하한, 변수 치환 효과 등 수식 한두 줄이면 즉각 보일 대수적 관계를 긴 산문으로 풀어 설명해 독자의 작업기억에 부담을 주는 패턴.
4. **어휘 흔들림(Lexical Drift) 및 모호한 직관 동사 남발**:
   이미 명명된 동일 수학적 대상을 설명 없이 여러 비유적 별칭(*weight / base / multiplier / factor* 등)으로 바꿔 부르거나, 증명·성질 서술에서 정확한 수학적 술어 대신 `"harmless"`, `"absorbs"`, `"kills"` 같은 구어적 비유 어휘로 논리를 뭉개는 패턴.
5. **시각화의 과소·과잉·모호성 불균형**:
   * *누락*: 반사·경계 기하·영역 분할·매개변수 임계 영역처럼 공간적/구조적 도표가 있으면 해독 비용이 크게 줄어드는 소절을 수식으로만 넘기는 문제(`S_missing_visual_aid`).
   * *장식 과잉*: $2ab = ab + ba$ 같은 자명한 항등식이나 단순 좌표축에 불필요한 `mannot`/CeTZ를 붙이는 문제(`V_nontrivial_value`).
   * *의미적 모호성*: 도표나 주석의 선분·화살표·영역·색상이 어떤 수학적 대상에 대응하는지 1:1로 드러나지 않아 무엇을 뜻하는지 알 수 없는 문제(`V_unambiguous_mapping`).

---

## 3. 운영 워크플로우 (독립 수학 집필 4단계 게이트 — `omb-runner` 완전 분리)

`gemini-decision-2`의 제로 출력 토큰 비용(\$0 output tokens)과 ~200ms 응답 속도를 살려, `omb-runner`와 완전히 분리된 경량 수학 전용 게이트로 운영한다.

1. **Stage 1 — `section-check` (소절 `===` 작성 직후 실시간 텍스트 게이트)**:
   * **입력**: 방금 작성한 소절 `.typ` 블록 태깅 텍스트 + 앞선 소절들에서 확정된 핵심 용어·기호 목록 요약 + 파일 내/카탈로그 참조 원문 (PDF 컴파일 생략).
   * **목적**: 약 0.2초 내에 요약체 압축(`S_exposition_density`), 공간 지시 산문(`E_spatial_deixis_prose`), 산문 대수(`P_verbal_algebra`), 어휘 흔들림(`P_lexical_drift`), 도표 누락(`S_missing_visual_aid`), 논리 빈칸(`B_logical_granularity`), 전환 결핍·로드맵 누락(`P_missing_state_gap`), 동일 도구 반복 대비 누락(`P_repeated_tool_no_contrast`)을 잡아 해당 소절이 기준점을 넘긴 뒤 다음 소절을 집필하게 함으로써 나쁜 문체의 전염과 후반부 붕괴를 원천 차단한다.
2. **Sequential Reader Pass — `reader-check`**
   * `#proof[...]`의 `#paragraph_tab` 하위 문단과 디스플레이 수식, 증명 밖의 설명 문단과 결과 직후 전환 후보를 검사한다. 상위 명제와 증명 문맥을 보존한다. `--all-proof-paragraphs`는 증명의 첫 문단까지 포함하며 `--subsection`과 `--lines START:END`로 범위를 정할 수 있다.
   * 기본 독자 검사는 다음 세 항목을 문단별로 평가한다.
     * (a) **도입부 상태 결핍·전이 로드맵 (`P_missing_state_gap`)**: 첫 문장만 보고 아직 무엇이 남았는지와 어떤 전략/경로(예: $H^s \to L^2 \to H^s$ 왕복 및 후보 극한 구성 + 노름 수렴의 2개 하위 목표)가 이를 연결하는지 예측할 수 있는가?
     * (b) **연산 전 목적 명시 (`E_role` + `E_purpose_stated_before`)**: 1줄짜리 연산자·등거리 전이 항등식(`operator_transfer`)을 포함한 모든 증명 단계 수식·정리 적용 직전에 단순 기계적 연산 선언이 아닌 *목적*이 드러나는가?
     * (c) **반복 도구 역할 대비 (`P_repeated_tool_no_contrast`)**: 같은 정리·연산자·항등식(예: 등거리 항등식의 정방향 $H^s \to L^2$ 대 역방향 $L^2 \to H^s$)을 한 문단에서 서로 다른/반대 역할로 재사용할 때 두 역할의 대비가 명시적인가?
     * (d) **결과 직후 전환 (`P_transition_motivation`)** 은 별도 조건부 문항이다. 정의나 정리 직후 새 후보나 구성을 도입할 때 왜 필요한지 설명했는지 확인한다. 증명 밖에서도 이 진단으로 판정이 실패할 수 있다.
3. **Stage 2 — `document-check` (전체 초안 완성 후 멀티모달 전역 게이트) 및 `render-excerpt` (내장 PDF 발췌 파이프라인)**:
   * **책 검수**에는 `main.typ`이 있는 조판 루트와 대상 원고를 지정하고 `--compile-mode book --theme both`를 사용한다. `document-check`와 `render-excerpt`의 기본 옵션은 `--compile-mode auto --theme light`다. 중첩된 책에서 `auto`는 합성 진입점과 장간 참조 대체값을 사용할 수 있다. 이 경우 `Definition 0.0`이나 `Equation (0.0)`이 표시될 수 있다.
   * **발췌 과정**에서 소스와 데이터·에셋을 임시 프로젝트에 준비하고 후보를 지정한 경로에 배치한다. 책 모드는 실제 진입점을 컴파일한다. 테마별로 `pdftotext`로 범위를 확인하고 `qpdf`로 각 발췌 PDF를 만든다. `render-excerpt`는 발췌물을 생성한다. `document-check`는 원고·참조와 함께 발췌 페이지의 PNG를 평가한다. 총 이미지 16장까지는 `high`, 그보다 많으면 `medium` 해상도를 요청한다. 외부 PDF를 직접 입력하거나 `--dry-run`을 사용하면 책의 두 테마가 컴파일됐다고 볼 수 없다. `render-excerpt --theme both --json`에서 `page_start`, `page_end`, `page_count`, `total_book_pages`는 밝은 테마 기준이며 어두운 테마는 같은 이름 앞에 `dark_`를 붙인다. 한 테마만 요청하면 그 결과는 기존 필드에 담긴다.
   * **목적**: 문서 전체에 걸친 어휘 통일성, 소절 간 밀도 하락률(Tail Collapse 정량 지표), 장거리 참조 재연결성, 미연결 구두 역참조(`P_unlinked_mention`), 그리고 **실제 렌더링된 페이지 위의 `mannot`/CeTZ 가독성·겹침·시선 동선(`V_rendered_legibility`)** 을 최종 채점하고, 미달 블록만 국소 외과수술식 패치(Surgical Patch)하도록 유도한다.

---

## 4. 공통 데이터 계약 (Phase 0 Interface Schema)

### 4.1 AST 블록 태깅 규격
전처리 파서는 `.typ` 소스를 의미 단위로 분할해 고유 태그를 부여하고 `input` 텍스트에 인라인 마커로 삽입한다:

* `[S01]..[Snn]`: `===` 소절(Subsection) 단위 (도입부 `==` 직후 무소절 구간은 `[S00]`)
* `[B01]..[Bnn]`: `#definition`, `#proposition`, `#lemma`, `#theorem`, `#note` 및 그에 결합된 `#proof` 블록 쌍
* `[E01]..[Enn]`: 디스플레이 수식(`$ ... $`) 및 직전·직후 연결 문장 문맥 창
* `[P01]..[Pnn]`: 일반 산문 문단 (`#paragraph_tab` 또는 빈 줄 경계 기준)
* `[R01]..[Rnn]`: `@label`, `#(s.ref)("...")`, `#project-ref(...)` 인용 문장과 실제 해석된 타겟 원문(`[Target_R01]`) 쌍
* `[V01]..[Vnn]`은 `mannot-scope`, `local-scope-annotations`, `#flowbox`, `#figure` 등 시각 블록이다. 이미지 입력에 발췌 페이지와 블록별 쪽수 색인을 함께 보낸다. 색인은 페이지 텍스트와 인접 블록을 이용해 추정한다. 두 테마의 쪽수나 배치가 다르면 별도의 색인을 쓴다. 캐시도 테마마다 대응하는 이미지의 해시를 사용하며 쪽수 정보가 빠진 테마는 전체 이미지를 비교한다.

### 4.2 `gemini-decision-2` API 호출 규격
* **엔드포인트**: `google-genai >= 3.2.0`, `http_options={"api_version": "v1beta"}`, `client.decisions.create(model="gemini-decision-2", ...)`
* 문항 키는 `"{BlockID}__{TemplateID}"` 형식으로 만든다. `E08__E_spatial_deixis_prose`처럼 `[A-Za-z0-9_-]{1,64}`를 만족해야 한다. 요청당 기본 500문항, 상한 1,000문항이며 한 블록의 문항은 제한 내에서 함께 묶는다.
* **지시문(`instructions`) 작성 절대 원칙**:
  1. 모델은 문항 키를 볼 수 없으므로 `instructions` 본문 안에 반드시 평가 대상 블록 태그(예: `"In equation block [E08] and its surrounding sentences..."`)를 명시한다.
  2. 부정문 질문을 피하고 **긍정문**으로 서술한다 (`noul`의 경우 `criteria: {"true_description": ..., "false_description": ...}` 명시).
  3. 양극단(부족 vs 과잉)이 모두 결함인 규칙은 기댓값 상쇄 착시를 막기 위해 절대 `score`에 넣지 않고 독립된 `noul` 문항들로 분리한다. `score`는 오직 `0 -> 1 -> 2` 단조 증가 품질 척도에만 사용한다.

### 4.3 진단 결과 JSON 예시

아래는 `test/test_conjunctive_gate_and_split.py`의 후반부 밀도 시험에서 얻은 필드 일부다. 문서 전체의 판정은 `passed`로 읽는다. `--lines START:END`를 지정하면 `scoped_passed`가 CLI의 종료 코드를 결정한다. 검사에 성공하면 통과는 0, 미달은 1이다. `--dry-run`의 요청 미리보기는 검사 결과에 해당하지 않는다.

```json
{
  "mode": "document-check",
  "target_path": "synthetic_large.typ",
  "overall_score": 0.95,
  "passed": false,
  "tier1_math_gate_passed": true,
  "quantitative_signals": {"tail_collapse_warning": true},
  "subsection_scores": {"S01": 0.95},
  "gate_verdict": {
    "architecture": "conjunctive_v1",
    "tier1_math_gate_passed": true,
    "core_defects_passed": true,
    "local_block_concentration_passed": true,
    "quantitative_density_passed": false,
    "rendered_legibility_passed": true,
    "reader_paragraphs_passed": true,
    "auxiliary_score": 0.95
  }
}
```

`mode`에는 `section-check`, `document-check`, `reader-check` 중 하나가 들어간다. `defects`의 항목에는 소절·블록 ID, 시작·끝 줄, `template_id`, 심각도, 결함 확률, 신뢰도와 처방이 담긴다. 판정 근거는 `gate_verdict`에서 확인하고 불확실한 응답은 `low_confidence_review_flags`에서 검토한다. `reader_paragraphs`는 독자 검사의 각 문단에 대해 위치, 수식 목록, 개별 점검 결과, 점수와 통과 여부를 제공한다.

범위 검사의 `scoped_line_range`, `scoped_score`, `scoped_passed`, `scoped_defects`와 `gate_verdict.scoped`는 전체 결과와 함께 제공된다. 범위가 통과해도 문서 전체에는 결함이 남을 수 있다.

---

## 5. 문항 카탈로그 (6개 그룹, 채점 35개와 라우터 2개)

단계 열의 `both`는 `section-check`와 `document-check`를 뜻한다. 각 문항은 블록 종류와 문맥에 따라 선택한다.

방향 표기:
* `라우터 (choice)`: 문맥 분류용(점수 직접 합산 안 함, 조건부 문항 활성화에 사용). 알파벳 정렬 및 비적합 입력 대비 규칙 준수.
* `요건 (noul, P)`: 바람직한 속성이 존재할 확률 `P = answer.noul`을 점수로 반영 (`1 - P`가 결함 확률).
* `결함 (noul, 1-P)`: 금지된 결함 패턴이 존재할 확률 `P = answer.noul`을 탐지하여 `1 - P`를 점수로 반영.
* `척도 (score, 0..2)`: 3단계 단조 루브릭 배열(`0`, `1`, `2`), 정규화 점수 `answer.score / 2.0`.

### Group 1. 소절 단위 `[S_i]` — 서사 구조, 요약체 붕괴, 도표 누락 (6문항)

| 템플릿 ID | 타입 | 방향 / 단계 | 평가 내용 및 적발 시 처방 |
| :--- | :---: | :---: | :--- |
| `S_role` | `choice` | 라우터 (`both`) | 소절 성격 분류: `central_concept`(새 핵심 개념·공간·연산자 도입) / `major_result`(주요 정리·성질 유도) / `routine_support`(보조정리·짧은 계산·복습) |
| `S_baseline_bottleneck` | `noul` | 요건 `P` (`both`) | *(`central_concept` 시 활성)* 새 정의·구성 도입 전 익숙한 기준 사례와 **그 기준이 실패하거나 막히는 수학적 병목(bottleneck)** 을 먼저 제시하는가? |
| `S_fake_dilemma` | `noul` | 결함 `1-P` (`both`) | 서사 연출만을 위해 수학적으로 불필요한 가짜 실패 시나리오나 인위적 딜레마를 억지로 지어냈는가? |
| `S_interpretation` | `noul` | 요건 `P` (`both`) | *(`central_concept`/`major_result` 시 활성)* 형식적 유도·증명 후 결과의 기하학적·물리적·해석학적 의미를 짚어주는가? |
| `S_exposition_density` | `score` | `0..2` (`both`) | **요약체 붕괴 핵심 지표**: `0`=동기 없이 명제·압축 증명이 연달아 나열된 교과서 요약체 / `1`=일부 명제 도입이 급작스러움 / `2`=모든 객체·명제의 등장 이유가 앞 문단과 유기적으로 이어짐 |
| `S_missing_visual_aid` | `noul` | **결함 `1-P`** (`both`) | **도표 부재 탐지**: 복잡한 영역 반사·경계 기하·공간 제한(초평면 trace 등)·다중 매개변수 영역 분할처럼 도표(`#figure` / `#flowbox`)가 있으면 정신적 재구성 수고가 크게 줄어드는 비자명 구조를 도표 없이 수식과 글로만 넘겼는가? *(순수 대수적 소절은 `False`)* |

### Group 2. 정의·명제·증명 블록 `[B_i]` — 수학적 신뢰성(Priority 1), 논리 입자도 & 다조건 검증 구조 (9문항)

| 템플릿 ID | 타입 | 방향 / 단계 | 평가 내용 및 적발 시 처방 |
| :--- | :---: | :---: | :--- |
| `B_hypotheses_complete` | `noul` | **P1 게이트 `P`** (`both`) | 정의·항등식·정리에 필요한 모든 가정(정칙성, 차원/매개변수 범위, 경계·감쇠 조건, 주변 공간)이 명시되어 있는가? |
| `B_type_index_error` | `noul` | **P1 게이트 `1-P`** (`both`) | 등식/연산 양변의 대상 타입·차원 불일치, 자유·더미 인덱스 충돌, 좌표 의존 식의 좌표 무관 오용이 존재하는가? |
| `B_unverified_candidate` | `noul` | **P1 게이트 `1-P`** (`both`) | 조건을 맞추기 위해 후보(candidate)를 구성한 뒤 남은 검증 없이 결론이 성립한다고 단정하거나, 직관·비유를 증명 단계처럼 사용했는가? |
| `B_logical_granularity` | `score` | `0..2` (`both`) | **Zero-Gap 재구성성**: `0`=비자명 항등식·부호·극한·함수공간 포함 근거가 생략되어 독자가 핵심 단계를 스스로 메워야 함 / `1`=비자명 중간 식 일부 생략 / `2`=모든 비자명 추론과 적용 규칙이 명시됨 |
| `B_trivial_algebra_bloat` | `noul` | 결함 `1-P` (`both`) | 새 아이디어가 없는 초등 산수나 바로 앞에서 이미 보인 동일 규칙의 기계적 반복을 불필요하게 여러 줄 나열했는가? |
| `B_unstructured_multi_check` | `noul` | **결함 `1-P`** (`both`) | **다조건 검증 압축 방지**: 2개 이상의 독립 공리·하위 조건(예: 내적 4공리)을 검증하면서 명확한 하위 목표 표지와 성질별 수식 확인 없이 한 문단 줄글로 뭉개버렸는가? *(자연스러운 산문 전환어 `First / Next / Finally` + 문단 분리 + 성질별 독립 수식으로 구분하면 통과; 증명 내 불릿 리스트·`Given:` 라벨 및 `title:` 출처 번호 금지는 `typst-linter`가 결정론적으로 전담)* |
| `B_proof_arc_coherence` | `noul` | 결함 `1-P` (`both`) | 세 문단 이상인 증명에서 각 단계의 목적과 연결이 끊겼는가? |
| `B_definition_rationale` | `noul` | 결함 `1-P` (`both`) | 정의를 도입하는 이유와 그 정의가 해결할 문제가 빠졌는가? |
| `B_title_purity` | `noul` | 결함 `1-P` (`document-check`) | 제목이 없거나 출처만 적혀 있거나 수학적 대상과 주장을 잘못 설명하는가? 기계적인 구문 규칙은 `typst-linter`가 담당한다. |

### Group 3. 수식 블록 `[E_i]` — 변환 목적성 & 시선 왕복 제거 (4문항)

| 템플릿 ID | 타입 | 방향 / 단계 | 평가 내용 및 적발 시 처방 |
| :--- | :---: | :---: | :--- |
| `E_role` | `choice` | 라우터 (`both` + `reader-check`) | 수식 성격 분류: `nontrivial_derivation`(비자명 변환, 다단 유도, 다항 분해·부등식 평가) / `operator_transfer`(1줄짜리라도 연산자·등거리·정리 적용으로 공간 간 성질·극한·노름을 전이하는 증명 단계 수식) / `simple_definition`(순수 기호 정의 `:=`·정리 진술식·단순 대수 정리) |
| `E_purpose_stated_before` | `noul` | 요건 `P` (`both` + `reader-check`) | *(`nontrivial_derivation` 또는 `operator_transfer` 시 활성)* 수식 **직전**에 단순 기계적 연산 선언(`"By linearity and isometry, we have..."`, `"Applying the isometry identity gives..."`)이 아니라 **현재 하위 목표를 위해 왜 이 수식/연산자/정리를 적용하는지** 목적을 밝히는가? |
| `E_spatial_deixis_prose` | `noul` | **결함 `1-P`** (`both`) | **시선 왕복 피로 탐지**: 수식 전후 산문이 `"우변의 첫째 항은..."`, `"가운데 적분은..."`, `"두 항은 각각..."`처럼 수식 내 위치를 말로 가리켜 시선을 왕복하게 만드는가? → *처방: 산문 지시 삭제 후 수식 내부 인플레이스 `mannot` 부착 또는 중간 기호 도입* |
| `E_equation_echo` | `noul` | 결함 `1-P` (`both`) | 수식 직후 문장이 구조적 변화(소거된 의존성, 드러난 성질)를 설명하는 대신 수식 기호를 그대로 말로 다시 읽기만 하는가? |

### Group 4. 산문 문단 `[P_i]` — 수식 우선, 어휘 고정, 상태 전이·로드맵, 반복 도구 대비, 협업 보이스 & 명시적 참조 연결 (13문항)

| 템플릿 ID | 타입 | 방향 / 단계 | 평가 내용 및 적발 시 처방 |
| :--- | :---: | :---: | :--- |
| `P_verbal_algebra` | `noul` | **결함 `1-P`** (`both`) | **말로 푼 수식 탐지**: 짧은 수식이나 부등식 한 줄이면 선명할 대수적 조작·계수 상하한·변수 치환 결과를 산문으로 길게 풀어 설명해 피로를 유발하는가? → *처방: 장황한 대수 산문을 압축하고 명시적 수식/부등식으로 전환* |
| `P_lexical_drift` | `noul` | **결함 `1-P`** (`both`) | **어휘 흔들림 탐지**: 앞서 이미 명명된 동일 수학적 대상을 명시적 관계 설명 없이 다른 별칭·비유어로 바꿔 부르는가? → *처방: 확정된 단일 정식 용어로 통일* |
| `P_fuzzy_metaphor_verb` | `noul` | **결함 `1-P`** (`both`) | 수학적 주장·동기 부여·증명 서술에서 정확한 수학적 술어나 수식 없이 `"harmless"`, `"absorbs"`, `"kills"`, `"twists"`, `"distorts"` 같은 모호한 구어적·비유적 어휘에 단독으로 의존하는가? *(표준 수학 동사 및 직관 비유 직후 정확한 수식 대응이 따라오는 경우는 제외)* |
| `P_unlinked_mention` | `noul` | **결함 `1-P`** (`both`) | **미연결 구두 역참조 탐지**: 이전 소절·증명·수식·외부 정칙성 논의(`"from the first subsection"`, `"at the end of the previous subsection"`, `"used earlier"`, `"in the ... proof"`, `"shown above"`, `"in PDE regularity arguments"` 등)를 말로 가리키면서 명시적 `@label`, `#(s.ref)("...")`, `#project-ref(...)` 참조나 자족적 맥락을 생략했는가? *(이미 명시적 참조가 동반된 전환, 절 도입부 로드맵, 같은 문단 내 수식 재진술은 `False`)* → *처방: 모호한 구두 역참조를 명시적 `@label`/`#(s.ref)`/`#project-ref`로 교체(미태깅 대상에는 `#(s.tag)` 부여)하거나 자족적으로 서술* |
| `P_missing_state_gap` | `noul` | **결함 `1-P`** (`both` + `reader-check`) | **상태 전이 결핍 & 증명 전이 로드맵 누락 탐지**: 앞 문단에서 주요 성질이 확립된 직후 새 구성·하위 증명(완비성, 조밀성, 내적 구성 등)을 열면서 단순 선언(`"Next, we verify completeness. Let (u_m) be Cauchy..."`)으로 진입해 남은 구조적 결핍이나 목표를 잇는 전이 전략·하위 목표(예: $H^s \to L^2 \to H^s$ 왕복 및 후보 극한 존재성 + $H^s$ 노름 수렴)를 누락했는가? → *처방: 첫 문장에 이미 확립된 상태·남은 결핍과 함께 전이 경로 및 하위 목표를 자연스럽게 예고* |
| `P_repeated_tool_no_contrast` | `noul` | **결함 `1-P`** (`both` + `reader-check`) | **반복 도구 역할 대비 누락 탐지**: 한 문단 안에서 같은 정리·연산자·항등식(예: 등거리 항등식, 플랑슈렐 정리, 역연산자)을 서로 다른/반대 역할(예: 정방향 $H^s \to L^2$ 전이 대 역방향 $L^2 \to H^s$ 수렴 회수)로 두 번 이상 호출하면서 단순 기계적 문구(`"Applying the isometry identity gives..."`)만 적고 두 역할·방향의 대비를 생략했는가? → *처방: 동일 도구를 다른 역할로 재사용할 때 새 목적과 이전 사용과의 대비를 명시* |
| `P_voice_clarity` | `score` | `0..2` (`both`) | `0`=어색한 비문·현학적 표현·답 없는 수사 의문문 / `1`=건조한 수동태 교과서체 / `2`=짧고 명확한 능동문과 자연스러운 탐색 파트너 톤(`we`, `let's`) |
| `P_missing_justification` | `noul` | 결함 `1-P` (`both`) | 산문에 등장하는 비자명한 주장에 필요한 정당화나 출처가 빠졌는가? |
| `P_footnote_spam` | `noul` | 결함 `1-P` (`both`) | 각주가 있는 문단에서 자명한 내용까지 각주로 반복하는가? |
| `P_transition_motivation` | `noul` | 결함 `1-P` (`both` + `reader-check`) | 결과 직후 새 대상을 도입하는 이유가 생략됐는가? |
| `P_register_shorthand` | `noul` | 결함 `1-P` (`both`) | 문장에 부적합한 약기나 메모체를 사용했는가? |
| `P_missing_paragraph_break` | `noul` | 결함 `1-P` (`both`) | 긴 문단에서 독립된 논증을 구분하지 않았는가? |
| `P_spurious_paragraph_break` | `noul` | 결함 `1-P` (`both`) | 앞 문단과 합칠 수 있는 짧은 연결을 `#paragraph_tab`으로 분리했는가? |

### Group 5. 참조 지점 `[R_i]` — 참조 정합성 & 국소 재연결 (2문항)

| 템플릿 ID | 타입 | 방향 / 단계 | 평가 내용 및 적발 시 처방 |
| :--- | :---: | :---: | :--- |
| `R_supports_claim` | `noul` | **P1 게이트 `P`** (`both`) | 실제 참조 대상 원문 `[Target_R_i]`가 본문이 주장하는 성질을 실제로 뒷받침하는가(정의만 인용한 경우 필요한 짧은 연결 추론이 본문에 포함되었는가)? |
| `R_local_reconnection` | `noul` | 요건 `P` (`both`) | 논의 전환 후 이전 대상·결과를 다시 부를 때 태그나 관습적 이름만 던지지 않고, **기호의 역할이나 필요한 핵심 식·성질을 참조 옆에 짧게 재진술**해 문맥 이탈 없이 읽히게 했는가? |

### Group 6. 시각화 & 주석 `[V_i]` — 비자명성, 1:1 대응, 렌더 가독성 (3문항)

`V_rendered_legibility`는 문서의 이미지 검사에서 그림이 없는 소절에도 적용된다.

| 템플릿 ID | 타입 | 방향 / 단계 | 평가 내용 및 적발 시 처방 |
| :--- | :---: | :---: | :--- |
| `V_nontrivial_value` | `noul` | 요건 `P` (`both`) | **장식 배제**: 자명한 항등식($2ab=ab+ba$ 등)이나 단순 좌표축이 아니라, 연산자 범위·원거리 상쇄·반사/주기 구조 등 산문만으로 파악 수고가 큰 비자명 관계를 다루는가? |
| `V_unambiguous_mapping` | `noul` | **요건 `P`** (`both`) | **모호한 시각화 배제**: 도표·주석의 화살표·선분·영역·색상·라벨 각각이 어떤 수학적 대상이나 연산 관계에 대응하는지 캡션·라벨을 통해 오해 없이 1:1로 식별되는가? |
| `V_rendered_legibility` | `score` | `0..2` (`document-check` 전용) | 렌더링된 PDF 페이지 이미지 확인: `0`=수식·번호·화살표 겹침, 여백 침범, 페이지 경계 분리 / `1`=간격이 비좁거나 유도선이 복잡함 / `2`=정렬·여백·라이트/다크 테마 대비와 시선 흐름이 즉각적이고 깔끔함 |

---

## 6. 점수 집계 및 Goodhart 방어 메커니즘

1. **통과 조건**은 수학적 신뢰성, 핵심 결함, 한 블록에 집중된 결함, 정량 밀도, 제목·렌더링 가독성, 독자 문단의 여섯 판정을 모두 만족하는 것이다. 해당 모드에서 적용하지 않는 조건은 통과로 처리한다. 문서에서는 보고 대상인 제목 결함이나 `major` 이상인 렌더링 가독성 결함이 있으면 `rendered_legibility_passed`가 거짓이 된다.
   * `B_hypotheses_complete`, `B_type_index_error`, `B_unverified_candidate`, `R_supports_claim` 중 기본값으로 결함 확률이 0.70 이상이고 신뢰도가 0.78 이상인 경우 수학 판정이 실패한다. 이 경우 `overall_score`의 상한은 0.50이다.
2. **보조 점수**는 진척도 비교에 사용한다. 소절 점수 집계식은 `0.5 × mean(S) + 0.3 × p20(S) + 0.2 × min(S)`이다. `gate_verdict.auxiliary_score`는 수학 판정에 따른 상한을 적용하기 전 값이다. 후반부 밀도 붕괴가 확인되면 높은 점수에서도 `quantitative_density_passed`와 `passed`가 거짓일 수 있다. 독자 검사에는 문단마다 기본 점수 하한 0.75와 별도 차단 조건이 적용된다.
3. **코드 기반 정량 지표 결합**:
   * `decisions-api` 권장사항에 따라 줄 수·비율 계산은 파이썬 AST 파서가 직접 수행한다(소절별 명제당 산문·수식 줄 수 비율, 전반부 대비 후반부 밀도 급락률 등).
   * `document-check --lines`는 문서 전체의 후반부 밀도 경고를 유지한다. 지정 범위의 통과 여부에는 후반부 소절의 절반 이상 또는 그 안의 수학 블록과 겹칠 때만 이 경고를 적용한다. 소절 자체의 압축 판정은 지정 범위에서 별도로 확인한다.
4. **`confidence` 분리**:
   * `answer.confidence`가 기준치(예: `0.65`) 미만인 문항은 자동 감점 폭을 완화하는 대신 `low_confidence_review_flags`로 분리 보고한다.

---

## 7. 다이아몬드형 개발 및 보정 로드맵

> **테스트 파일 규칙**: 모든 단위 테스트·합성 픽스처·벤치마크 테스트 파일은 반드시 저장소 루트 하위 `/test` 디렉터리 내부에만 생성한다. 파일 삭제가 필요할 때는 `rm` 대신 `find ... -delete`를 사용한다.

* **Phase 0 (완료)**: 본 `SPEC.md`로 데이터 계약, 역할 경계, 2단계 워크플로우, 전체 문항 카탈로그 확정.
* **Phase 1 (4트랙 병렬 구현 — 파일 비중첩)**:
  1. **Track 1 (`src/math_agent_linter/parser/`)**: `.typ` AST 블록 분할·태거(`[S]`, `[B]`, `[E]`, `[P]`, `[R]`, `[V]`), 로컬/프로젝트 참조 원문 리졸버, 정량 밀도 계산기.
  2. **Track 2 (`src/math_agent_linter/engine/`)**: `gemini-decision-2` 배치 빌더·클라이언트(`section-check` / `document-check`), Typst PDF/이미지 렌더 파이프라인, 점수 집계 및 처방 생성기.
  3. **Track 3 (`test/benchmark/`)**: `Partial_Differential_Equations` 3장(Gold Positive) vs `4.1.typ`(Hard Negative 결함 구간 라벨링 + 합성 교란 케이스) 벤치마크 러너 및 분리 마진 리포터.
  4. **Track 4 (`TARGET_WRITING_STYLE.md`)**: 2.2절의 인지 피로 최소화 규칙(공간 지시 산문 금지 및 `mannot` 대체, 산문 대수 금지, 어휘 고정, 시각화 1:1 대응 및 도표 누락 기준)을 집필 가이드 본문에 통합.
* **Phase 2 (단일 수렴 보정)**:
  실제 3장 정본과 `4.1.typ`에 벤치마크를 실행하여 **`min(3장 소절 점수) > 합격 커트라인 > max(4.1.typ 결함 소절 점수)`** 및 3장 오탐률 최소화가 달성될 때까지 각 문항의 `instructions` / `criteria` 문구와 임계값을 미세 보정한 뒤 CLI 인터페이스를 최종 확정한다.

### Project theorem cards

A book can keep a JSON array in `rules/math-wiki.json`. Each card has a unique
Typst `label`, project-relative `source`, exact labeled `statement` (including
the Typst macro, excluding the trailing label), a list of `assumptions`, a
`conclusion` and optional search `aliases`. Write the implication in the
direction established in the cited source. Review the assumptions and conclusion
when the source changes. A stale or ambiguous statement requires review and
causes exit 2. Moving the same statement within its file preserves the card.
Wiki files and referenced Typst sources must be regular files within the project.
Each file is limited to 2 MiB. Symbolic links and parent traversal are rejected.

Run `math-agent-linter wiki-context --repo-root BOOK` before writing. Add
`--query "first variation"` to select cards by label or alias. The result is JSON.
Section checks discover the same cards under the book root and ask about
converses and unestablished hypotheses for matching paragraphs in the selected
scope. Model findings include the passage, labeled source and expected
implication. A paragraph without a matching label or alias gets no additional
questions. In multi-section books select the subsection with `--subsection`
when checking a specific line window.

### 수학 원고의 선택 검수

`math-agent-linter review`는 독립적인 검수 보고서를 생성한다. `math-runner review`가 같은 명령을 전달한다. `section-check`, `reader-check`, `document-check`의 채점과 수정 범위는 그대로 유지한다. 검수 입력에는 `math-review` 모드를 사용하고 순서와 문맥을 포함한 전체 요청 본문을 캐시 키에 반영한다.

- `compare BEFORE AFTER`는 A·B를 가린 두 방향에서 증명 전략과 문체를 평가한다. 회귀 검사는 방향을 알려 준 별도 입력으로 가정, 결론, 논증과 설명을 비교한다.
- `read FILE`은 현재 줄 앞의 정보와 명시된 선수지식을 바탕으로 판단한다. 다음 도구의 필요성을 묻는 요청과 실제 도입 문단을 포함하는 요청은 서로 독립이다.
- `impact --repo-root BOOK`은 현재 정리문과 옛 위키의 차이를 찾아 직접 인용을 검수한다. 간접 인용은 후속 검토용이다.
- `calibrate-style --cases FILE`은 2026년 12월 12일의 편집 25건 중 사전 확인한 원문과 수정문 9쌍만 사용한다. 해당 장에 근거한 문체 기준을 제외하고 두 방향에서 평가한다.

기본 동작은 미리보기다. 오프라인 미리보기에서만 `--preview-model`로 과거 모델의 요청을 재구성할 수 있다. `--decision-file`에 모델이 없으면 현재 모델부터 과거 모델까지 요청 해시가 일치하는 버전을 찾는다. 일치하는 버전이 없으면 재생을 거부한다. `--show-input`에서 선택된 발췌문과 질문을 먼저 확인할 수 있다. `--live`를 명시한 경우만 Gemini를 호출한다. `--decision-file`은 요청 해시와 선택지 분포를 검증하고 오프라인에서 재생한다. 결과의 `advisory_only`는 항상 참이다. `proof_verified`, `gate_changed`, `execution_authorized`는 모두 거짓이다.

[실행 예제](../../math-runner/examples/review/README.md) · [실평가와 한계](../../math-runner/validation/2026-12-13-math-review/README.md)

`review` 하위 명령의 선택형 응답 검증과 일반 검사의 차이는
[용도별 확률 합 허용 오차](../../runner/SEMANTIC_REVIEWS.md#선택형-응답의-확률-합-허용-오차)를 참조한다.
