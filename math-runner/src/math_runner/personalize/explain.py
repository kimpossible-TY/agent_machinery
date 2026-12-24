"""Build a private, native comparison sheet from a replayed decision."""
from __future__ import annotations

import json

from ..study import corpus
from ..study.active import model, plans
from ..study.corpus.verify import require
from ..study.files import decode, digest
from ..study.corpus.syntax import local_file
from ..study.learning import _bytes
from . import bundle, geometry, render, source

LABEL = {"original": "원본", "bridge": "중간 등식", "recall": "앞 식 병기", "cue": "대응 표시"}
HEAD = {"manual_review": "원본 검토 필요", "original": "원본 유지",
        "bridge": "중간 등식 제안", "recall": "앞 식 병기 제안", "cue": "대응 표시 제안"}
WHY = {"insufficient_evidence": "비교에 필요한 독서 기록이 부족하다.",
       "uncertain_or_small_gain": "불확실성을 감안한 이득이 기준을 넘지 못했다.",
       "positive_paired_margin": "독서 기록과 모형의 추정 모두 이 표현을 지지한다.",
       "no_observed_advantage": "직접 표시한 평균 부담이 원본보다 낮지 않아 원본을 유지한다.",
       "unverified_original": "원본의 필수 검토를 먼저 마쳐야 한다."}
CHECK = {"mathematics": "수학적 동치", "hypotheses": "가정", "argument": "논증",
         "references": "참조", "light": "밝은 화면", "dark": "어두운 화면", "reason": "검토 사유",
         "two_distinct_compiles": "두 테마 조판"}
STYLE = '''
#let dark = sys.inputs.at("theme", default: "light") == "dark"
#let ink = if dark {rgb("#e9f0f5")} else {rgb("#192936")}
#let page-color = if dark {rgb("#111c26")} else {rgb("#ffffff")}
#let accent = if dark {rgb("#74e1c4")} else {rgb("#006e5a")}
#let muted = if dark {rgb("#afc3d2")} else {rgb("#486072")}
#let panel = if dark {rgb("#1d3040")} else {rgb("#eef5f6")}
#let rule = if dark {rgb("#355469")} else {rgb("#d0dfe4")}
#set page(width: 174mm, height: auto, margin: (x: 14mm, y: 13mm), fill: page-color)
#set text(size: 10.6pt, fill: ink, font: ("Helvetica Neue", "Apple SD Gothic Neo", "Libertinus Serif"), lang: "ko")
#set par(leading: .69em)
#let label(s) = text(fill: accent, size: 9pt, weight: "semibold", s)
#let small(s) = text(fill: muted, size: 9.2pt, s)
#let divider() = line(length: 100%, stroke: .55pt + rule)
#let pair(key, content) = grid(columns: (29mm, 1fr), align: (left+horizon, left+horizon),
    label(key), text(size: 12pt, content))
#let row(a,b,c,d,e) = grid(columns: (1fr,25mm,25mm,25mm,33mm),
    align: (left, right, right, right, right), a, b, c, d, e)
#let layoutrow(a, b, c) = grid(columns: (31mm, 1fr, 1fr), column-gutter: 5mm,
    align: (left+horizon, left+horizon, left+horizon), a, b, c)
#let bar(n, val, color) = grid(columns: (1fr, 14mm), align: (left+horizon, right+horizon),
    rect(width: n * 35mm, height: 4pt, stroke: none, radius: 1pt, fill: color), small(val))

'''


def quoted(value):
    return json.dumps(str(value), ensure_ascii=False)


def _math(text):
    # All text in math mode was independently re-parsed as an allowed
    # product, or produced by the local renderer. No review text enters math.
    require(text.startswith("$") and text.endswith("$") and text.count("$") == 2
            and all(c not in text for c in "#[]\\\n\r"), "Invalid equation for report")
    return "$" + text[1:-1].strip() + "$"


def _geometry(position):
    rows = position["measurements"]

    def metric(op, key):
        left, right = rows[op]["light"], rows[op]["dark"]
        if not left or not right:
            return 'small("위치 미확인")'
        if left != right:
            return 'small("테마별 차이")'
        n = left[key]
        if n is None:
            return 'small("서로 다른 쪽")'
        color = "accent" if key == "equals_gap_mm" else "muted"
        return f'bar({n / high:.6f}, "{n:.1f}", {color})'

    high = max([1.] + [p[k] for themes in rows.values() for p in themes.values() if p
                        for k in ("equals_gap_mm", "display_width_mm") if p[k] is not None])
    content = ['#v(3mm)', '#text(weight: "bold", size: 13pt)[두 테마에서 확인한 식의 배치]',
               '#layoutrow(small("표현"),small("등호 사이 거리  ·  mm"),small("결론 식의 폭  ·  mm"))',
               '#divider()']
    for key in LABEL:
        if key in rows:
            content.append('#layoutrow(' + ', '.join([quoted(LABEL[key]), metric(key, "equals_gap_mm"),
                                                        metric(key, "display_width_mm")]) + ')')
    content.append('#small[앞 식과 결론의 첫 등호 사이를 잰다. 앞 식을 병기한 경우에는 바로 옆의 등호까지 재고, '
                   '괄호까지 폭에 넣는다. 두 막대의 눈금은 같다. 이 거리는 지면상의 길이로만 사용한다.]')
    return content


def sheet(plan, decision, position=None):
    spec = plan["spec"]
    verdict = decision["model"]
    status = verdict["choice"] or "manual_review"
    evidence = plan["evidence"]
    counts = evidence["support"]
    parts = [STYLE, '#grid(columns: (1fr,auto), label("MATH-RUNNER    /    1.0"), small('
             + quoted(spec["family"]) + '))', '#v(3mm)',
             '#text(size: 21pt, weight: "bold", ' + quoted(("모형 판단    " if decision["editor_choice"] else "") +
                                                        HEAD[status]) + ')', '#v(1mm)',
             '#text(' + quoted(WHY[verdict["reason"]]) + ')']
    if decision["editor_choice"]:
        choice = LABEL[decision["editor_choice"]]
        parts.append('#block(width: 100%, inset: 8pt, fill: panel)[#label("편집자가 고른 문안    ·    '
                     + choice + '") #linebreak() #text(' + quoted(decision["editor_reason"]) + ')]')
    parts.extend(['#v(2mm)', '#divider()',
                  '#pair("앞 식    L' + str(spec["premise"]) + '", [' +
                  _math(plan["site"]["premise"]["text"]) + '])',
                  '#pair("원본    L' + str(spec["at"]) + '", [' +
                  _math(plan["site"]["at"]["text"]) + '])'])
    for op in source.OPS:
        if op not in plan["candidates"]:
            continue
        patch = plan["candidates"][op]["change"]
        math = "  #h(5mm)  ".join(_math(edit["after"]) for edit in patch["edits"])
        parts.extend(['#divider()', '#pair(' + quoted(LABEL[op]) + ', [' + math + '])'])
        proof = patch["witness"]
        if op == "bridge":
            parts.append('#small[앞 식의 양변에 곱한 인자  $' + proof["factor"] + '$]')
        elif op == "recall":
            parts.append('#small[괄호 안에 L' + str(spec["premise"]) + '의 식을 옮겼다. 식 번호와 참조는 유지한다.]')
        else:
            parts.append('#small[두 식에서 밑줄로 짚은 기호  $' + proof["symbol"] + '$]')
    if position is not None:
        parts.extend(_geometry(position))
    parts.extend(['#v(3mm)', '#text(weight: "bold", size: 13pt)[원본과 비교한 예상 이득]',
                  '#row(small("표현"),small("기록 반영 전"),small("반영 후 평균"),small("표준편차"),small("평균 − 표준편차"))',
                  '#divider()'])
    comparisons = {r["id"]: r for r in verdict["comparisons"]}
    for op in LABEL:
        if op not in plan["candidates"]:
            continue
        check = decision["gates"][op]
        if not check["ok"]:
            omitted = ", ".join(CHECK[s] for s in check["missing"] + check["failed"])
            parts.append('#small(' + quoted(LABEL[op] + " 검토 필요    ·    " + omitted) + ')')
        elif op in comparisons:
            row = comparisons[op]
            values = (row["prior"]["mean"], row["mean"], row["sd"], row["lower"])
            nums = [quoted(f"{v:z.4f}".replace("-", "−")) for v in values]
            parts.append('#row(' + ', '.join([quoted(LABEL[op]), *nums]) + ')')
    gaps = [LABEL[k] + f' {row["reported_gap"]:+.3f}'
            for k, row in comparisons.items() if row["reported_gap"] is not None]
    if gaps:
        parts.append('#small(' + quoted("다른 글에서 직접 표시한 평균 부담의 차이  ·  원본 − 후보    " +
                                       "   ·   ".join(gaps)) + ')')
    policy = model.POLICY
    detail = "   ·   ".join(LABEL[op] + " " + str(counts.get(op, 0)) for op in LABEL)
    parts.extend(['#v(2mm)',
                  '#block(width: 100%, inset: 10pt, fill: panel, radius: 4pt)[',
                  '#label("두 항목을 모두 표시한 글    ' + str(evidence["complete"]) + '편")',
                  '#linebreak()', '#text(size: 10pt, ' + quoted(detail) + ')', ']',
                  '#small[머릿속에서 단계를 보충하는 수고와 눈으로 대상을 찾는 수고를 바탕으로 추정한다. '
                  '평균이 양수이면 원본보다 수고가 줄어들 것으로 예상한다.]',
                  '#parbreak()',
                  '#small[전체 ' + str(policy["min_topics"]) + '편, 원본 ' +
                  str(policy["min_controls"]) + '편, 해당 표현 ' + str(policy["min_variant"]) +
                  '편 이상이 필요하다. 평균에서 표준편차를 뺀 값이 ' + str(policy["min_gain"]) +
                  '를 넘고 독자가 표시한 평균 부담도 낮을 때 추천한다.]',
                  '#parbreak()', '#small[원고에 반영할 때는 별도 승인과 최종 검사를 거친다.]'])
    return ("\n".join(parts) + "\n").encode()


def publish(config, path, pin, output):
    dest = corpus._directory(output)
    require(not dest.exists(), "Choose an unused report directory")
    decision, _ = bundle.replay(config, path, pin)
    folder = plans.sibling(corpus._directory(path), decision["plan"])
    plan = decode(local_file(folder, "plan.json", bundle.MAX_JSON))
    require(plan.pop("fingerprint") == digest(plan) == decision["plan_sha256"], "Proposal changed")
    position = geometry.report(plan, folder)
    content = sheet(plan, decision, position)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pair, pdfs = render.compile_pair(config, {}, content, False, dest.parent)
    require(render.distinct(pair), "Review the summary sheet width and local fonts")
    info = plans.seal({"format": "math-personalized-sheet-v1", "decision": pin,
                       "source": digest(content), "previews": pair, "geometry": position})
    plans.publish(dest, {"comparison.typ": content, "manifest.json": _bytes(info),
                         **{key+".pdf": raw for key, raw in pdfs.items()}})
    return {"status": "explained", "report": str(dest.resolve()), "sha256": info["fingerprint"],
            "source_edited": False, "semantic_calls": 0}
