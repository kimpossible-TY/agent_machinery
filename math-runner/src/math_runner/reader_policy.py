"""Declared editing preferences. No survey access, fitted weights, or admission criteria."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

POLICY = "math-reader-policy-v1"
ROLE_POLICY = "math-sentence-roles-v1"
VISUAL_POLICY = "math-visual-search-v1"
RULES = {
    "visual_search": (
        "Let a short, self-explanatory chain of equalities stand alone. When the reader must "
        "find what changed, make it visible on the mathematical objects themselves. Use the "
        "smallest cue that distinguishes the intended terms from their neighbours. If the reason "
        "still needs words, put it at the term using the project's mannot/CeTZ conventions "
        "where available. Keep multi-step reasoning in prose. Check both themes for legibility, "
        "overlap and page breaks.",
        "짧은 계산은 식으로 충분하다. 변화한 자리를 식 위에서 곧바로 식별할 수 있게 한다. "
        "근거가 더 필요하면 해당 항 곁에 두고 두 테마에서 확인한다."),
    "mark_cancellation": (
        "For cancellation, mark both nonzero common factors or the exact opposite terms. "
        "For a vanishing contribution strike just that term. Use cancelmark where defined "
        "or Typst cancel. Keep the nonzero condition, boundary data or other justification nearby.",
        "약분하는 두 인자나 상쇄되는 두 항, 또는 0이 되는 항에만 소거선을 긋는다. "
        "0이 아닌 조건과 경계조건 등 근거는 바로 곁에 둔다."),
    "trace_terms": (
        "For transposition pair the old and new signed terms. For distribution track the factor "
        "into each product. In longer expansions give corresponding terms or objects a consistent "
        "theme-aware color, alignment or brace. Retain signs and grouping without relying on color "
        "alone. Omit decoration that leaves the same search or obscures a symbol.",
        "이항은 바뀌는 부호까지, 분배는 각 곱에 들어가는 인자까지 짝을 짓는다. 긴 전개에서는 "
        "같은 역할을 하는 항에 같은 색을 쓰고 정렬이나 괄호로도 대응을 드러낸다."),
    "local_transition": (
        "At a non-obvious substitution, consider a single intermediate equality that shows "
        "the actual factor or object carried from the earlier formula. Keep the nearby reason, "
        "hypotheses and original reference. A lookup alone says little about difficulty. "
        "Keep an already legible step intact when a longer line or cue offers no clear benefit.",
        "멀리 있는 식을 대입할 때 필요한 인자나 대상을 한 등호 곁에 드러낸다. "
        "근거와 가정, 원래 참조는 보존한다. 이미 잘 읽히는 식은 유지한다."),
    "show_calculation": (
        "Write the calculation as a chain of equalities. A brief purpose can come first "
        "when it explains why this operation helps. Attach a justification to the specific "
        "equality it licenses, naming the relevant hypothesis, theorem or boundary value.",
        "계산은 등식으로 보인다. 필요하면 연산의 목적을 먼저 짚고, 해당 등호 곁에 가정이나 정리를 붙인다."),
    "place_calculation": (
        "Keep a calculation beside its explanation. Replace a word-for-word narration of "
        "the arithmetic with the equation. Retain a useful goal or reason in the same sentence. "
        "A self-contained step may stand alone. Sentence order alone does not imply duplication.",
        "식을 말로 읽어 주는 부분을 줄인다. 짧은 목적과 등식의 근거는 살리고 자명한 식은 단독으로 둘 수 있다."),
    "name_object": (
        "Give the actual object at the point of use. In a translation write $a$ or "
        "$y=x-a$ alongside 'the shift'. For a divergence calculation name "
        "$partial_x v_1$ and $partial_y v_2$ alongside horizontal and vertical derivatives. "
        "Use the manuscript's own notation.",
        "그 자리에서 실제 기호를 쓴다. 이동량은 a 또는 y=x−a, 각 편미분은 ∂ₓv₁, ∂ᵧv₂처럼 표시한다."),
    "useful_motivation": (
        "Open with the mathematical problem. Keep physical motivation where it supplies "
        "a condition, a question or an interpretation the reader needs.",
        "도입부를 지워도 문제와 조건, 해석이 온전히 남는지 확인한다."),
}
REQUIREMENT = "Preserve every needed assumption and justify the transition to the conclusion."
GUIDANCE = {**{k:v[1] for k,v in RULES.items()},
            "check_dependency":"결론에 필요한 가정, 적용한 정리 또는 중간 단계를 확인한다."}


def prompt(observations=()):
    """Only bounded, known rule IDs and line numbers may pass from inspection to a worker."""
    lines = [
        "Mathematical reasoning",
        REQUIREMENT,
        f"Reader preferences ({POLICY}, {ROLE_POLICY}, {VISUAL_POLICY}). Apply within the requested task and editable spans only.",
        *(f"[{key}] {value[0]}" for key,value in RULES.items()),
    ]
    hints = list(dict.fromkeys(
        (c["line"],c["rule"]) for c in observations
        if c.get("rule") in GUIDANCE and type(c.get("line")) is int and c["line"]>0))
    if hints:
        lines.append("Review these local cues only when relevant to an existing edit. "
                     "They neither establish defects nor expand the task.")
        lines.extend(f"L{line:04d} [{rule}]" for line,rule in hints[:8])
    return "\n".join(lines)


def inspect_text(text, config):
    """Best effort only. An unavailable local parser cannot invalidate a manuscript."""
    base = {"policy":POLICY,"advisory_only":True,"call_count":0,"findings":[]}
    try:
        from .study.measure import measure
        if not text.strip():
            return {**base,"status":"empty"}
        syntax = Path(config.typst_lint_bin).resolve().parent
        from .study.sentence_roles import findings
        output = measure(text,syntax,structure=True)
        graph,roles = output["structure"],output["sentence_roles"]
        return {**base,"status":"inspected","source_sha256":graph["source_sha256"],
                "graph_sha256":graph["graph_sha256"],"role_rows":roles["sentences"],
                "findings":findings(graph,roles)+output["visual_cues"]["findings"]}
    except Exception:
        # Keep advisory failures separate from hard checks, without copying draft text.
        return {**base,"status":"unavailable"}


def inspect_file(path,config):
    try:
        from .study.files import read
        text = read(path,1 << 20).decode()
    except (OSError,ValueError):
        return {"policy":POLICY,"advisory_only":True,"call_count":0,
                "findings":[],"status":"unavailable"}
    return inspect_text(text,config)


def scoped(result,spans):
    """Never send locations from read-only context to an editor."""
    result = dict(result)
    if "role_rows" in result:
        from .study.sentence_roles import counts as role_counts
        rows = result.pop("role_rows")
        included = [r for r in rows if any(a<=r["evidence"]["line"]<=r["evidence"]["end_line"]<=b
                                             for a,b in spans)]
        cues = [{**{k:r["evidence"][k] for k in ("line","end_line")},
                 "basis":r["basis"],"roles":r["roles"]} for r in included if r["roles"]]
        result["role_summary"] = {"format":ROLE_POLICY,**role_counts(included),
                                  "examples":cues[:12],"truncated":len(cues)>12}
    relevant = [item for item in result["findings"]
                if any(a<=item["line"]<=item["end_line"]<=b for a,b in spans)]
    counts = dict(Counter(item["rule"] for item in relevant))
    return {**result,"counts":counts,"guidance":{k:GUIDANCE[k] for k in counts},
            "findings":relevant[:100],"truncated":len(relevant)>100}


def repair_prompt(text,config,spans):
    if config is None:
        return prompt()
    result = scoped(inspect_text(text,config),spans)
    base = prompt(result["findings"])
    locations = result.get("role_summary",{}).get("examples",[])
    if not locations:
        return base
    from .study.sentence_roles import NAMES
    cues = [f'L{r["line"]:04d} possible '+", ".join(k for k in NAMES if k in r["roles"])
            for r in locations if any(k in NAMES for k in r["roles"])]
    return "\n".join([base,"Check these tentative sentence roles only within existing targets.",*cues])
