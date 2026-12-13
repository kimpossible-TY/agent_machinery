"""Exact, local navigation hints. A textual deletion does not imply a lost hypothesis."""
import re

from ..parser.blocks import (
    LineIndex, find_matching_math, skip_block_comment, skip_line_comment, skip_raw_text, skip_string,
)
from ..parser.references import _scan_reference_occurrences

_RELATION = re.compile(r"!=|<=|>=|:=|[=<>≠≤≥∈∉⊂⊆]|\b(?:in|notin|subset|subseteq|lt|gt|neq)\b")


def _evidence(text, first_line):
    li = LineIndex(text)
    found = {}

    def add(kind, key, pos, **extra):
        line = li.offset_to_line(pos)
        found.setdefault((kind, key), {"kind": kind, "line": line + first_line - 1,
                                      "column": pos - li.line_to_start_offset(line) + 1, **extra})

    i = 0
    while i < len(text):
        if text.startswith("//", i):
            i = skip_line_comment(text, i)
        elif text.startswith("/*", i):
            i = skip_block_comment(text, i)
        elif text[i] == '"':
            i = skip_string(text, i)
        elif text[i] == "`":
            i = skip_raw_text(text, i)
        elif text[i] == "\\":
            i += 2
        elif text[i] == "$":
            end = find_matching_math(text, i)
            formula = text[i+1:end]
            op = _RELATION.search(formula)
            if op and text[end] == "$":
                add("relation", " ".join(formula.split()), i, operator=op.group())
            i = end + 1
        else:
            i += 1
    for pos, _, syntax, label, project in _scan_reference_occurrences(text, include_native=True):
        group = "global" if syntax.startswith(("@", "#ref(")) else syntax
        add("reference", (project, group, label), pos)
    return found


def changes(before, after, *, first_before=1, first_after=1):
    original = _evidence(before, first_before)
    revised = _evidence(after, first_after)

    def only(left, right):
        items = sorted((v for k, v in left.items() if k not in right), key=lambda v: (v["line"], v["column"]))
        return {"count": len(items), "locations": items[:25]}

    return {"removed": only(original, revised), "added": only(revised, original)}
