# v1.0 · 중간 등식을 한 줄 더 쓰는 편이 좋을까

[독서 실험 코드](../src/math_runner/study/active/) · [검증 결과](../validation/2026-12-24-study-v100/README.md)

균일한 매질의 파수를 $k=nk_0$라 하자. 두께 $L$인 판을 수직으로 통과하는 평면파의 위상을 $kz-\omega t$로 놓고 같은 시각에 두 면의 위상을 비교한다. 원본과 세 가지 후보는 다음과 같다.

| 문안 | 식 | 독자가 바로 확인할 수 있는 것 |
|---|---|---|
| 원본 | $\theta=nk_0L$ | 최종 위상차 |
| 중간 등식 | $\theta=kL=nk_0L$ | 위상의 공간 의존성에서 생긴 $kL$ |
| 앞 식 병기 | $\theta=nk_0L\quad(k=nk_0)$ | 대입한 식 |
| 대응 표시 | $k=n\underline{k_0},\quad\theta=n\underline{k_0}L$ | 두 식에서 같은 진공 파수 $k_0$ |

원본이 이미 잘 읽힌다면 추가 기호가 번거로울 수 있다. **식이 옳은지, 독자가 어떤 표현을 선호하는지, 이 원고에 어떤 표현을 적용할지**를 따로 판단한다.

## 평소 작성과 수정

`run --prompt`와 국소 수정 지시는 필요한 계산을 등식으로 보여 주고 그 등호 곁에 근거와 대상을 복원하도록 안내한다. 이미 자명한 전개에는 설명을 더하지 않아도 된다. 기존 약분·상쇄, 이항·분배, 색과 괄호, `mannot`의 사용 지침도 유지한다. 앞 식을 다시 열었다는 사실만으로 설명이 부족하다고 단정하지 않는다. [작성 지시](../src/math_runner/reader_policy.py)에 실제 설문 응답이나 추정 가중치를 삽입하지 않는다.

명시적으로 비교할 때는 `personalize`를 사용한다. 새 파일은 승인할 출발 원고를 `--draft`로 지정한다. 기존 파일은 현재 내용이 원본이다. 이 경로는 한 곳의 수학적 전개를 고른다. 새 글 전체를 작성하는 기존 경로는 `run --prompt`다.

## 1. 한 곳을 지정해 비교한다

`math-runner` 폴더에서 실행한다. Python, 기존 `typst-lint` 구문 어댑터, Typst, `qpdf`와 Poppler의 `pdftotext` 및 `pdftoppm`을 사용한다. 책의 절과 독립 원고 미리보기를 렌더링하려면 `math-agent-linter render-excerpt`도 필요하다. 직접 확인할 수 있는 로컬 프로젝트에서 실행한다.

아래 예시는 [새 주제 세 편](../validation/2026-12-24-study-v100/cases.py)을 별도 폴더에 만든다. 외부 모델을 호출하지 않는다. 먼저 `state`가 Git에서 제외되는 경로인지 확인한다.

```sh
umask 077
mr=bin/math-runner
v=validation/2026-12-24-study-v100
s="$v/state"
mkdir -p "$s"
tag="walkthrough-$(date +%Y%m%d-%H%M%S)"
base="$s/$tag"
python3 -B "$v/verify.py" prepare --phase synthetic --tag "$tag"
p="$base-optical-phase"
book="$p-repo"
file="$book/chapter.typ"
```

이 예시에서 아래 명령은 같은 위상차 문안을 두 번째 이름으로 만든다. 각 출력은 새로운 이름을 사용한다.

```sh
"$mr" personalize plan "$file" --repo-root "$book" --project-render \
  --family optical-phase --premise 13 --at 20 --subsection S01 \
  --scalar --symbol k_0 --output "$base-phase" --json > "$base-phase-pin.json"
pin=$(jq -r .plan_sha256 "$base-phase-pin.json")
```

- `--premise`와 `--at`은 각각 앞 식과 결론의 1부터 시작하는 행이다. `--lines` 또는 `--subsection`으로 범위를 좁힐 수 있다. 두 표시가 모두 범위 안에 있어야 대응 표시를 제안한다. 앞 식을 읽는 것만으로 수정 범위가 늘어나지 않는다.
- `--scalar`는 같은 문맥에서 스칼라의 교환 곱을 쓸 수 있다는 확인이다. $L=R$과 $C=qR$에서 인자의 개수와 부호가 맞을 때만 $C=qL=qR$을 만든다. `--symbol`은 두 식에 각각 한 번만 나오는 정확한 기호다.
- 책에서는 `--project-render`로 임시 사본에 후보를 넣는다. 독립 원고는 옵션을 빼고 두 테마의 기본색을 적용하며, `=` 또는 `==` 제목이 있어야 한다. 미리보기와 최종 검사는 같은 전체 원고 발췌를 쓰며, 첫 제목 앞의 본문과 뒤에 이어지는 절도 포함한다. 책에서 대상 원고는 한 줄의 리터럴 `#include "…"`로 한 번 포함해야 한다. 두 테마에서 원고의 조판 범위를 확인할 수 없으면 검사를 중단한다. 최종 검사는 의미 캐시를 끄고 실제 외부 호출을 기록하며, 캐시 재사용과 호출 여부를 따로 보고한다. 새 파일은 전체 범위로 계획하며 대상 경로가 아직 존재하지 않아야 한다.
- `--observation UPDATE.json PIN`은 선택 사항이다. PIN은 `study active-observe`가 반환한 `update_sha256`이다. 서로 겹치지 않는 실험 묶음별로 마지막 갱신 한 개만 지정한다. 같은 묶음의 중간 기록과 마지막 기록을 함께 넣으면 같은 글이 두 번 집계되므로 거절한다. 같은 주제의 변형에는 같은 `--family`를 쓴다.
- `plan.json`에 근거가 된 행과 바이트 구간, 수정 전후 식, 변환 근거와 후보 누락 사유를 기록한다. `*.typ`과 `*.diff`, `*-light.pdf`와 `*-dark.pdf`는 원고별로 남긴다.

[구문 분석과 변환](../src/math_runner/personalize/source.py)은 한 행에 있는 독립 등식을 지원한다. 인자는 공백으로 분리한다. 예를 들어 `-phi_n'' = n^2 phi_n`에서 `phi_n''`와 `n^2`는 각각 한 인자다. $x^2$을 $xx$로 풀거나 나눗셈, 합, 연산자 교환, 함수 인수 생략을 추정하지 않는다. 눈에 보이는 기호가 같은 대상을 가리키는지와 원래 결론의 타당성은 검토자가 확인한다.

## 2. 필수 검토와 추정치를 분리한다

```sh
cp -n "$base-phase/review-template.json" "$base-phase-review.json"
```

원본을 포함한 모든 문안에서 `mathematics`, `hypotheses`, `argument`, `references`, `light`, `dark`를 확인한다. 확인한 항목만 `true`로 바꾸고 `note`에 근거를 쓴다. 실패는 `false`, 미확인은 `null`이다. 두 테마 모두 식 번호, 기호와 표시의 겹침, 분할과 참조를 본다. 렌더링 기록에는 페이지 수, 추출한 문자열과 축소 렌더링의 해시, 페이지 경계를 넘는 단어 수가 들어간다. PDF의 바이트가 달라도 두 화면이 같으면 통과시키지 않는다.

```sh
"$mr" personalize decide --plan "$base-phase" --expect-plan-sha256 "$pin" \
  --review "$base-phase-review.json" --output "$base-decision.json" --json > "$base-answer.json"
choice=$(jq -r .decision_sha256 "$base-answer.json")
"$mr" personalize verify --decision "$base-decision.json" --expect-decision-sha256 "$choice"
"$mr" personalize explain --decision "$base-decision.json" --expect-decision-sha256 "$choice" \
  --output "$base-phase-report"
```

`$base-phase-report/light.pdf`와 `dark.pdf`는 식과 비교 결과를 한 장에 놓는다. `comparison.typ`은 보고서의 원본이다. 검토가 끝나지 않은 원본은 `manual_review`, 검토를 통과한 기존 원본을 그대로 두면 `keep_original`이다. 두 경우 모두 `can_run=false`다. 새 초안은 원본이 선택되어도 파일 생성이 필요하므로 `author_draft`가 될 수 있다.

편집자가 특정 문안을 직접 요청했다면 `decide` 단계에서 `--choose bridge --reason "위상에서 kL이 생기는 자리를 보여 준다"`처럼 적는다. 모형의 판단은 그대로 남는다. 필수 검토가 빠진 원본이나 후보를 이 방식으로 통과시킬 수 없다. 명시적 편집 결정을 학습용 선호로 세지 않는다.

## 3. 불확실성을 읽는다

같은 가설 $\theta$에서 원본 $D_0$과 후보 $D$의 효용을 계산한다. 두 부담 응답의 ‘거의 없음’, ‘조금’, ‘많이’를 각각 $0,1,2$로 두고 $U_\theta(D)=-\mathbb E_\theta[(M+V)/4\mid D]$를 쓴다. 여기서 $M$은 머릿속에서 단계를 보충하는 수고, $V$는 눈으로 대상을 찾는 수고다. 따라서 큰 값이 낮은 부담에 해당한다.

$$
\begin{aligned}
d_\theta &= U_\theta(D)-U_\theta(D_0),\\
\mu &= \sum_\theta w_\theta d_\theta,\qquad
\sigma^2 = \sum_\theta w_\theta(d_\theta-\mu)^2,\\
B(D) &= \mu-\sigma,\qquad B(D_0)=0.
\end{aligned}
$$

두 문안의 차이를 먼저 구하므로 원본과 후보의 공분산이 반영된다. $B$는 불확실성을 보수적으로 반영한 점수다. 시간 절약량이나 채택 확률을 측정하지 않는다. [기존 32개 가설](../src/math_runner/study/active/model.py)을 유지한다. 양축을 모두 보고한 서로 다른 주제가 8개 이상이고 원본 2개 이상, 해당 연산 2개 이상이며 $B>0.025$인 후보를 남긴다. 한 축만 표시하면 다른 축을 주변화하고 완전한 주제 수에는 더하지 않는다.

**두 표현 모두 쉽게 읽혔다면 어떻게 될까?** 모의 실험에서 원본 4편과 중간 등식 4편의 두 응답을 모두 ‘거의 없음’으로 놓았다. 기존 가설에는 연산 효과가 정확히 0인 경우가 없다. 이때 세 주제 모두 중간 등식을 권했다. [이 결과를 확인한 뒤](../validation/2026-12-24-study-v100/sensitivity.py) 작성·수정 단계에 보수적인 조건을 추가했다.

$$
R_i=\frac{M_i+V_i}{4},\qquad
G_k = \overline{R}_{\mathrm{original}} - \overline{R}_k.
$$

$k$는 후보에 쓰인 표현의 종류다. 두 축을 모두 표시한 글만 묶어 산술평균을 구한다. $G_k\le 0$이면 해당 후보를 추천에서 빼고, 남은 후보 중 $B$가 가장 큰 문안을 제시한다. 남은 후보가 없으면 검토를 통과한 원본을 유지한다. 주제와 독서 조건이 다르므로 $G_k$를 인과적 효과로 해석하거나 $B$에 더하지 않는다. 표본이 부족하면 $G_k$를 미정으로 둔다. `model_only_choice`와 `reported_gap`에 이전 판단과 관측 차이가 남는다. 이 조건은 최초 사전 계획 이후에 추가했고 고정된 실험 예측을 바꾸지 않는다.

[계산 코드](../src/math_runner/personalize/scores.py)는 이전 실험의 독서 화면과 저장 기록부터 재검증한다. 독서 자료를 명시하지 않으면 기본 사전분포를 쓴다. 다른 형식의 글로 옮긴 추정에는 불확실성이 남는다. PDF에서 추출한 공백 제외 문자 수와 추가 길이를 각각 900과 60으로 나누고 1에서 자른다. 식 사이의 소스 문단 수는 3으로 나누고 1에서 자른다. 문자 추출은 폰트, 문자 결합과 쪽 머리말의 영향을 받는다. 문단 수는 시선 이동의 근삿값에 불과하다. 주제 이름을 달리 붙인 유사한 증명까지 자동으로 알아내지는 못한다.

### 비교표에서 거리와 폭 읽기

`explain`은 [두 테마의 PDF 좌표](../src/math_runner/personalize/geometry.py)에서 앞 식과 결론의 첫 등호 중심 사이 직선거리, 결론 식의 단어 상자가 차지하는 가로 폭을 잰다. 앞 식을 옆에 다시 쓴 경우에 한해 새로 붙인 등호를 기준으로 삼고 괄호를 폭에 포함한다. 아래와 같이 **찾을 식을 가까이 놓으면 한 줄이 길어질 수 있다.**

| 광학 예시 | 등호 사이 거리 | 결론 식의 폭 |
|---|---:|---:|
| $\theta=nk_0L$ | 28.5 mm | 15.8 mm |
| $\theta=nk_0L\quad(k=nk_0)$ | 21.4 mm | 36.1 mm |

PDF에서 정규화한 한 행의 문자열이 유일하게 일치할 때만 위치를 추정한다. 위첨자와 아래첨자 등은 정규화 과정에서 구별이 사라질 수 있다. 여러 후보가 있거나 등호가 분리되지 않으면 측정을 보류한다. 쪽이 다르면 두 점 사이 거리를 산출하지 않는다. 각 테마의 결과는 `manifest.json`에 따로 남기고, 비교표에서는 두 값이 같을 때만 수치를 함께 표시한다. 실제 시선 이동과 읽기 속도는 알 수 없다. 이 측정은 $B$에 들어가지 않는다.

`study search-audit`와 `study search-compare`의 `--output`은 완성된 JSON을 새 경로에 원자적으로 게시한다. 기존 보고서가 있으면 그 경로는 거절한다.

## 4. 승인한 변경만 반영한다

`can_run=true`인 결정에만 다음 경로를 사용한다. `plan`에서 쓴 파일과 범위를 그대로 지정한다. 검토용 실행은 일반 승인 대기 상태(`PAUSED_APPROVAL`, 종료 코드 11)에서 멈춘다. 실제 승인을 내리면 기존 의미 검사에서 외부 호출과 요금이 발생할 수 있다.

```sh
"$mr" list --active --json
"$mr" run "$file" --repo-root "$book" --subsection S01 \
  --personalized "$base-decision.json" --expect-personalized-sha256 "$choice" \
  --dry-run --json
```

대기한 실행에는 `approve --run-id ID --run-now`를 쓴다. 직접 승인한 새 실행은 `--dry-run` 대신 `--authorize`를 준다. 별도 작성 프롬프트, 모델 전환, 대상 교체, 공개 PDF 경로는 한 실행에 섞지 않는다.

1. 기존 실행 잠금을 얻고 원문, 범위, 책의 시작 파일, 선택 문안과 검토 기록을 확인한다. 제출한 내용의 무결성은 해시로 확인한다. 누가 실제로 검토했는지는 해시가 보증하지 않는다.
2. `AUTHORING`에서 비공개 복구 사본을 먼저 남긴다. 후보를 별도 파일에서 구문·작성 규칙과 용어 검사에 통과시킨 뒤 `GATING`으로 넘어간다.
3. 선택한 바이트를 임시로 반영하고 원고 쓰기 리스를 갱신하는 동안 비공개 후보 사본 하나로 구문·용어 검사, 실제 컴파일, 절·독자·문서 검사를 수행한다. 책에서는 미리보기와 최종 검사 모두 실제 `main.typ`을 두 테마로 컴파일하고 각 입력 목록에서 후보를 확인한다. 최종 두 화면을 검토본과 대조하고 반영한 파일과 해시가 그대로일 때 `DONE`으로 끝낸다. 문서는 전체 범위를 확인한다. 식이 있는 줄만 지정해도 두 테마를 확인한다.
4. 실패 시 유효한 쓰기 리스를 확보한 상태에서 기존 파일의 바이트와 권한을 복원한다. 새로 만든 파일은 반영된 상태 그대로일 때만 제거한다. 반영 후 외부에서 수정하거나 삭제한 파일은 그 상태를 보존한다. 이런 변경이 있거나 실행 중 리스를 잃으면 `recovery_conflict`와 복구 사본 위치를 남긴다. 이미 열린 편집기에서 뒤늦게 저장한 내용도 남도록 경로에서 옮긴 파일은 `personalization.recovery_copy`에 보관한다. 상태 폴더가 다른 볼륨에 있으면 원고와 같은 볼륨의 Git 작업 트리 밖에 비공개 복구 폴더를 만든다. 그 위치에 복구 폴더를 만들 수 없으면 원고를 반영하기 전에 중단한다. 반영 도중 원고 경로가 바뀌면 열린 디렉터리 핸들로 복구한다. 중단 뒤 다시 연 디렉터리의 식별자가 기록과 다르면 충돌로 보고하고 복구본을 보존한다. 할당량 소진 시 복원 후 `PAUSED_QUOTA`로 대기한다.

프로세스가 강제 종료되어 `GATING`에 남았다면 `status --run-id ID --json`에서 원고와 결정값을 확인한다. 실행 중인 프로세스와 완료된 실행에는 복구를 적용하지 않는다. 같은 실행 DB와 상태 폴더를 사용한다.

개인화 검증에는 이 버전과 함께 제공되는 `math-agent-linter`가 필요하다. 이 린터는 후보 사본을 검사하면서 `--logical-target`으로 원고의 프로젝트 문맥을 찾는다.

```sh
"$mr" personalize recover --run-id ID --expect-decision-sha256 "$choice" --authorize
```

[설계와 실행 코드](../src/math_runner/personalize/transaction.py) · [검사 코드](../test/test_personalize.py) · [광학 예시 원문](../validation/2026-12-24-study-v100/cases.py)
