"""Prospective reader checks. Later definitions are evidence for the local report only."""
from __future__ import annotations

from collections import defaultdict

from ..parser.blocks import LineIndex, extract_blocks, extract_glossary_summary
from ..parser.references import _scan_label_definitions, _scan_reference_occurrences
from .engine import validate_review_options, Plan, ReviewError, digest, read_bytes, select_lines, verdict

NEED = {
    "need_stated": "A specific obstruction, missing capability or open subgoal is clear before the cut.",
    "goal_only": "There is a broad goal but the particular obstacle is still hidden.",
    "no_setup": "There is no recognizable mathematical need at the cut.",
    "unclear": "There is too little reliable context to judge.",
}
BRIDGE = {
    "answers_need": "A new tool or idea directly addresses an identifiable need already set up in the lead-in.",
    "explained_here": "The target introduces a new tool and supplies its motivation only at introduction.",
    "missing": "A new nonroutine tool appears without a clear reason to want it here.",
    "routine": "No substantive new tool appears. The target is a routine continuation or an opening goal.",
    "unclear": "It is unclear how the new idea connects or whether the context is complete enough.",
}
KNOWLEDGE = {
    "grounded": "The required terms and facts are elementary or supported by the supplied prior material.",
    "introduced_here": "New prerequisites are defined or explained in the passage before they are used.",
    "unstated": "A nontrivial prerequisite is used implicitly with no supplied introduction or declared basis.",
    "unclear": "A missing context or ambiguous reference prevents a reliable judgment.",
}


def _targets(text, lines, subsection):
    if lines and subsection:
        raise ReviewError("Choose a line range or a subsection")
    if lines is not None:
        passage, start, end = select_lines(text, lines)
        index = LineIndex(text)
        return [(None, start, end, passage, index.line_to_start_offset(start), index.line_to_end_offset(end))]
    blocks = extract_blocks(text, include_offsets=True)
    if subsection and not any(b.subsection_id == subsection for b in blocks):
        raise ReviewError("Subsection does not exist")
    return [(b.block_id, b.line_start, b.line_end, b.text, b.metadata["start_offset"], b.metadata["end_offset"])
            for b in blocks
            if b.kind == "P" and (not subsection or b.subsection_id == subsection) and b.text.strip()]


def _prior(path, prior, glossary):
    if len(prior) > 12:
        raise ReviewError("Supply up to 12 earlier documents or an explicit glossary")
    known = []
    sources = []
    for source in prior:
        if path.samefile(source):
            raise ReviewError("The current document cannot serve as its own prerequisite")
        raw = read_bytes(source)
        sources.append(digest(raw))
        known.append(extract_glossary_summary(raw.decode("utf-8"), multilingual=True))
    if glossary is not None:
        if path.samefile(glossary):
            raise ReviewError("The current document cannot serve as its own glossary")
        raw = read_bytes(glossary, 8192)
        sources.append(digest(raw))
        known.append(raw.decode("utf-8"))
    return [s for s in known if s], sources


def _forward_labels(text, passages):
    """Global labels only. Scope-local keys and cross-project targets may be homonyms."""
    if not passages:
        return []
    index = LineIndex(text)
    labels = defaultdict(list)
    for kind, start, _, name in _scan_label_definitions(text):
        if kind == "angle_label":
            labels[name].append(start)
    # Scan in document context so a slice beginning inside a comment or a
    # code example cannot invent references. Only positions enter this report.
    occurrences = _scan_reference_occurrences(text, include_native=True)
    findings = []
    for _, _, end, _, left, right in passages:
        found = set()
        for pos, stop, syntax, name, project in occurrences:
            if not left <= pos < stop <= right:
                continue
            if project or not syntax.startswith(("@", "#ref(")) or len(labels[name]) != 1:
                continue
            definition_line = index.offset_to_line(labels[name][0])
            if definition_line > end:
                found.add((name, index.offset_to_line(pos), definition_line))
        findings.append([{"label": name, "use_line": use, "definition_line": definition}
                         for name, use, definition in sorted(found)])
    return findings


def _anticipation(before, after):
    if "not_evaluated" in (before, after):
        return "not_evaluated"
    if after == "routine":
        return "not_applicable"
    if before in ("uncertain", "unclear") or after in ("uncertain", "unclear"):
        return "uncertain"
    if after == "answers_need":
        return "anticipated" if before == "need_stated" else "inconsistent"
    return "motivated_at_introduction" if after == "explained_here" else "motivation_gap"


def read_passages(path, *, lines=None, subsection=None, prior=(), glossary=None, checks=None,
                  offset=0, limit=10, **options):
    validate_review_options(**options)
    checks = set(checks or ("prerequisites", "anticipation"))
    if checks - {"prerequisites", "anticipation"}:
        raise ReviewError("Unknown reader check")
    if not 1 <= limit <= 10 or offset < 0:
        raise ReviewError("Use a nonnegative offset and a limit from 1 to 10")
    raw = read_bytes(path)
    text = raw.decode("utf-8")
    known, prior_hashes = _prior(path, prior, glossary)
    candidates = _targets(text, lines, subsection)
    if offset and offset >= len(candidates):
        raise ReviewError("Offset outside the selection")
    passages = candidates[offset:offset + limit]
    forward = _forward_labels(text, passages)
    scope = {"sha256": digest(raw), "prior_sha256": prior_hashes, "subsection": subsection,
             "range": lines, "total": len(candidates), "offset": offset, "selected": len(passages),
             "next_offset": offset + limit if offset + limit < len(candidates) else None}
    plan = Plan("read", scope=scope)
    rows = []
    source_lines = text.splitlines()
    for (block, start, end, passage, _, _), references in zip(passages, forward, strict=True):
        prefix = "\n".join(source_lines[:start-1])
        context = {"assumed_background": known, "earlier_terms": extract_glossary_summary(prefix, multilingual=True),
                   "lead_in": prefix[-6000:]}
        keys = {}
        questions = []
        if "anticipation" in checks:
            keys["before"] = plan.add(context, [(
                "need", "Stop at the end of the lead-in. As a first-time reader, is a concrete mathematical "
                "need already foreseeable? Look for a blocked step or open task. Do not invent the next "
                "paragraph or require the name of a particular technique.", NEED)])[0]
            questions.append((
                "bridge", "Does the first substantive new technique in the target answer a need already visible "
                "before it, or is its purpose explained only now? Distinguish routine steps from new ideas.", BRIDGE))
        if "prerequisites" in checks:
            questions.append((
                "prerequisites", "Does the target silently require any technical concept, notation or result "
                "that has not been introduced? Check the lead-in, earlier terms and declared background first. "
                "Do not infer knowledge of specialized theory from the topic or an author's confidence. "
                "If only partial context supports a suspicion, choose unclear.", KNOWLEDGE))
        for (name, _, _), key in zip(questions, plan.add({**context, "target": passage}, questions), strict=True):
            keys[name] = key
        rows.append({"block": block, "lines": [start, end], "lead_in_truncated": len(prefix) > 6000,
                     "forward_references": references, "questions": keys})
    report, answers = plan.evaluate(**options)
    for row in rows:
        for name, key in row["questions"].items():
            row[name] = verdict(answers, key)
        if "anticipation" in checks:
            row["anticipation"] = _anticipation(row["before"]["choice"], row["bridge"]["choice"])
    return {**report, "scope": scope, "passages": rows}
