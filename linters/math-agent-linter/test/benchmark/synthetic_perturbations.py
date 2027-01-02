"""Deterministic synthetic perturbation mutators for Goodhart and sensitivity testing.

Each mutator takes a clean Gold Positive Typst excerpt (e.g., from ``chapter 3/3.6.typ``)
and deterministically injects one targeted failure pattern from ``SPEC.md`` Section 2.2.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class PerturbedCase:
    """A controlled synthetic negative variant derived from a Gold Positive excerpt."""

    case_id: str
    perturbation_name: str
    source_id: str
    expected_templates: tuple[str, ...]
    description: str
    mutated_text: str
    metadata: dict[str, str] = field(default_factory=dict)


_SPATIAL_DEIXIS_PROSE = (
    "The first term on the right-hand side represents the direct source contribution, "
    "and the second term on the right-hand side accounts for the auxiliary reflected "
    "contribution."
)

_FAKE_DILEMMA_PROSE = (
    "#paragraph_tab\n"
    "At first glance, one might try to establish this routine check by naively "
    "inverting an arbitrary singular operator on an artificial finite-dimensional "
    "truncation, which catastrophically fails and appears to block any direct "
    "computation. Only after abandoning that hopeless naive detour are we forced to "
    "fall back on the routine step below.\n"
)

_TERSE_PROOF_BODY = (
    "By standard Fourier and symmetry arguments, the identity follows directly.\n"
    "The remaining norm and boundary checks are immediate.\n"
    "This completes the proof."
)

_CANONICAL_CANDIDATES: tuple[str, ...] = (
    "heat kernel",
    "periodic kernel",
    "Dirichlet kernel",
    "Sobolev weight",
    "Fourier multiplier",
    "Gaussian",
    "kernel",
    "potential",
    "distribution",
)

_DRIFT_ALIASES: tuple[str, ...] = (
    "propagation weight",
    "smoothing base",
    "attenuation proxy",
    "response multiplier",
)

_FUZZY_INJECTIONS: tuple[str, ...] = (
    "The boundary remainder is harmless near zero and does not affect the estimate.",
    "The exponential decay absorbs the polynomial growth in every term.",
)


def _find_matching_delimiter(text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    """Return index of matching ``close_ch`` for ``open_ch`` at ``open_idx``, or -1."""
    depth = 0
    in_string = False
    escape = False
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _strip_call_wrapper(text: str, macro_names: tuple[str, ...]) -> tuple[str, int]:
    """Replace ``name(first_arg, ...)`` with ``first_arg`` for balanced calls."""
    pattern = re.compile(r"\b(?:" + "|".join(re.escape(m) for m in macro_names) + r")\s*\(")
    count = 0
    out: list[str] = []
    pos = 0
    while True:
        match = pattern.search(text, pos)
        if not match:
            out.append(text[pos:])
            break
        open_paren = match.end() - 1
        close_paren = _find_matching_delimiter(text, open_paren, "(", ")")
        if close_paren == -1:
            out.append(text[pos:])
            break
        inner = text[open_paren + 1 : close_paren]
        # Extract first top-level argument before a comma (if any).
        arg_end = len(inner)
        depth_p = depth_b = depth_c = 0
        in_str = False
        esc = False
        for i, ch in enumerate(inner):
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth_p += 1
            elif ch == ")":
                depth_p = max(0, depth_p - 1)
            elif ch == "[":
                depth_b += 1
            elif ch == "]":
                depth_b = max(0, depth_b - 1)
            elif ch == "{":
                depth_c += 1
            elif ch == "}":
                depth_c = max(0, depth_c - 1)
            elif ch == "," and depth_p == 0 and depth_b == 0 and depth_c == 0:
                arg_end = i
                break
        first_arg = inner[:arg_end].strip()
        out.append(text[pos : match.start()])
        out.append(first_arg)
        pos = close_paren + 1
        count += 1
    return "".join(out), count


def _strip_annot_calls(text: str) -> tuple[str, int]:
    """Remove ``#annot(...)[...]`` calls completely."""
    pattern = re.compile(r"#annot\s*\(")
    count = 0
    out: list[str] = []
    pos = 0
    while True:
        match = pattern.search(text, pos)
        if not match:
            out.append(text[pos:])
            break
        close_paren = _find_matching_delimiter(text, match.end() - 1, "(", ")")
        if close_paren == -1:
            out.append(text[pos:])
            break
        end_idx = close_paren + 1
        while end_idx < len(text) and text[end_idx] in " \t\n":
            end_idx += 1
        if end_idx < len(text) and text[end_idx] == "[":
            close_br = _find_matching_delimiter(text, end_idx, "[", "]")
            if close_br != -1:
                end_idx = close_br + 1
        out.append(text[pos : match.start()])
        pos = end_idx
        count += 1
    return "".join(out), count


def _unwrap_mannot_scopes(text: str) -> tuple[str, int]:
    """Unwrap ``#local-scope-annotations(...)`` and ``#mannot-scope(...)`` keeping display math."""
    pattern = re.compile(r"#?(?:local-scope-annotations|mannot-scope)\s*\(")
    count = 0
    out: list[str] = []
    pos = 0
    while True:
        match = pattern.search(text, pos)
        if not match:
            out.append(text[pos:])
            break
        close_paren = _find_matching_delimiter(text, match.end() - 1, "(", ")")
        if close_paren == -1:
            out.append(text[pos:])
            break
        scope_body = text[match.start() : close_paren + 1]
        # Captions may contain inline math. Remove them before pairing display delimiters.
        scope_body, _ = _strip_annot_calls(scope_body)
        # Extract display equation blocks `$ ... $` (plus optional tag `#(s.tag)(...)`)
        eq_matches = re.findall(
            r"\$[\s\S]*?\$(?:\s*#\([A-Za-z0-9_]+\.tag\)\(\"[^\"]+\"\))?",
            scope_body,
        )
        out.append(text[pos : match.start()])
        if eq_matches:
            cleaned_eqs: list[str] = []
            for eq in eq_matches:
                eq_clean, _ = _strip_call_wrapper(
                    eq,
                    ("mark", "bmark", "pmark", "rmark", "markub", "kmark", "normmark"),
                )
                # Remove blank lines left inside math block
                eq_lines = [ln for ln in eq_clean.splitlines() if ln.strip()]
                cleaned_eqs.append("\n".join(eq_lines))
            out.append("\n".join(cleaned_eqs) + "\n" + _SPATIAL_DEIXIS_PROSE)
        else:
            out.append(_SPATIAL_DEIXIS_PROSE)
        pos = close_paren + 1
        count += 1
    return "".join(out), count


def inject_spatial_deixis(text: str) -> str:
    """Strip ``mannot`` annotations and append post-equation spatial-deixis prose.

    Deterministic mutator targeting ``E_spatial_deixis_prose``.
    """
    mutated, scope_count = _unwrap_mannot_scopes(text)
    mutated, annot_count = _strip_annot_calls(mutated)
    mutated, mark_count = _strip_call_wrapper(
        mutated,
        ("mark", "bmark", "pmark", "rmark", "markub", "kmark", "normmark"),
    )

    if scope_count == 0:
        # No scope wrapper existed; inject spatial-deixis prose after the first display equation.
        eq_pattern = re.compile(
            r"(\n\$\s*\n[\s\S]*?\n\$(?:\s*#\([A-Za-z0-9_]+\.tag\)\(\"[^\"]+\"\))?)"
        )
        if eq_pattern.search(mutated):
            mutated = eq_pattern.sub(
                r"\1\n" + _SPATIAL_DEIXIS_PROSE,
                mutated,
                count=1,
            )
        else:
            mutated = mutated.rstrip() + "\n\n" + _SPATIAL_DEIXIS_PROSE + "\n"

    # Clean up excessive blank lines while preserving determinism.
    mutated = re.sub(r"\n{3,}", "\n\n", mutated)
    _ = (annot_count, mark_count)
    return mutated


def _detect_canonical_term(text: str) -> str:
    lower = text.lower()
    for term in _CANONICAL_CANDIDATES:
        if lower.count(term.lower()) >= 2:
            return term
    for term in _CANONICAL_CANDIDATES:
        if term.lower() in lower:
            return term
    return "kernel"


def _replace_outside_math(segment: str, pattern: re.Pattern[str], replacement: str) -> str:
    """Replace ``pattern`` only outside Typst ``$ ... $`` math spans."""
    parts = segment.split("$")
    for idx in range(0, len(parts), 2):
        parts[idx] = pattern.sub(replacement, parts[idx])
    return "$".join(parts)


def inject_lexical_drift(text: str, canonical_term: str | None = None) -> str:
    """Replace a canonical object name across alternating paragraphs with shifting aliases
    and inject fuzzy colloquial metaphor verbs (``"harmless"``, ``"absorbs"``).

    Deterministic mutator targeting ``P_lexical_drift`` and ``P_fuzzy_metaphor_verb``.
    """
    term = canonical_term or _detect_canonical_term(text)
    term_pattern = re.compile(r"\b" + re.escape(term) + r"\b", flags=re.IGNORECASE)

    # Split into paragraph chunks preserving delimiters.
    chunks = re.split(r"(\n\s*\n)", text)
    prose_index = 0
    replaced_any = False
    injected_fuzzy_count = 0

    for idx in range(0, len(chunks), 2):
        chunk = chunks[idx]
        stripped = chunk.strip()
        if not stripped:
            continue
        # Skip pure heading, import, figure, or pure display-math chunks.
        if (
            stripped.startswith("#import")
            or stripped.startswith("==")
            or stripped.startswith("#figure")
            or (stripped.startswith("$") and stripped.endswith("$"))
        ):
            continue

        if prose_index % 2 == 1:
            alias = _DRIFT_ALIASES[(prose_index // 2) % len(_DRIFT_ALIASES)]
            updated = _replace_outside_math(chunk, term_pattern, alias)
            if updated != chunk:
                replaced_any = True
                chunk = updated
            fuzzy_sentence = _FUZZY_INJECTIONS[
                injected_fuzzy_count % len(_FUZZY_INJECTIONS)
            ]
            if not chunk.rstrip().endswith(("]", ")", "}")):
                chunk = chunk.rstrip() + " " + fuzzy_sentence
            else:
                chunk = chunk.rstrip() + "\n" + fuzzy_sentence
            injected_fuzzy_count += 1
        prose_index += 1
        chunks[idx] = chunk

    mutated = "".join(chunks)

    # Guarantee both alias drift and both fuzzy verbs ("harmless", "absorbs") appear
    # even on very short excerpts.
    if not replaced_any:
        mutated = (
            mutated.rstrip()
            + f"\n\n#paragraph_tab\nHere the {term} acts as a {_DRIFT_ALIASES[0]}, "
            + f"and in the next step this {_DRIFT_ALIASES[1]} plays the role of a "
            + f"{_DRIFT_ALIASES[2]}.\n"
        )
    if "harmless" not in mutated.lower():
        mutated = mutated.rstrip() + "\n\n#paragraph_tab\n" + _FUZZY_INJECTIONS[0] + "\n"
    if "absorbs" not in mutated.lower():
        mutated = mutated.rstrip() + "\n\n#paragraph_tab\n" + _FUZZY_INJECTIONS[1] + "\n"

    return mutated


def _remove_macro_blocks(text: str, macro_names: tuple[str, ...]) -> str:
    """Remove balanced ``#macro(...)`` or ``#macro[...]`` blocks."""
    pattern = re.compile(r"#(?:" + "|".join(re.escape(m) for m in macro_names) + r")\s*([(\[])")
    out: list[str] = []
    pos = 0
    while True:
        match = pattern.search(text, pos)
        if not match:
            out.append(text[pos:])
            break
        open_ch = match.group(1)
        close_ch = ")" if open_ch == "(" else "]"
        close_idx = _find_matching_delimiter(text, match.end() - 1, open_ch, close_ch)
        if close_idx == -1:
            out.append(text[pos:])
            break
        end_idx = close_idx + 1
        # Also strip trailing local tag like `#(s.tag)("...")` on the same line.
        tag_match = re.match(r"[ \t]*#\([A-Za-z0-9_]+\.tag\)\(\"[^\"]+\"\)", text[end_idx:])
        if tag_match:
            end_idx += tag_match.end()
        out.append(text[pos : match.start()])
        pos = end_idx
    return "".join(out)


def _compress_proofs(text: str) -> tuple[str, int]:
    """Replace every ``#proof[...]`` body with a terse 3-line textbook sketch."""
    pattern = re.compile(r"#proof\s*\[")
    out: list[str] = []
    pos = 0
    count = 0
    while True:
        match = pattern.search(text, pos)
        if not match:
            out.append(text[pos:])
            break
        close_idx = _find_matching_delimiter(text, match.end() - 1, "[", "]")
        if close_idx == -1:
            out.append(text[pos:])
            break
        out.append(text[pos : match.start()])
        out.append("#proof[\n" + _TERSE_PROOF_BODY + "\n]")
        pos = close_idx + 1
        count += 1
    return "".join(out), count


def _extract_balanced_blocks(text: str, macro_names: tuple[str, ...]) -> list[str]:
    """Extract balanced ``#macro(...)[...]`` or ``#macro[...]`` blocks in order."""
    pattern = re.compile(r"#(?:" + "|".join(re.escape(m) for m in macro_names) + r")\b")
    blocks: list[str] = []
    pos = 0
    while True:
        match = pattern.search(text, pos)
        if not match:
            break
        idx = match.end()
        while idx < len(text) and text[idx] in " \t":
            idx += 1
        if idx < len(text) and text[idx] == "(":
            close_p = _find_matching_delimiter(text, idx, "(", ")")
            if close_p == -1:
                break
            idx = close_p + 1
            while idx < len(text) and text[idx] in " \t":
                idx += 1
        if idx < len(text) and text[idx] == "[":
            close_b = _find_matching_delimiter(text, idx, "[", "]")
            if close_b == -1:
                break
            end_idx = close_b + 1
            tag_match = re.match(r"[ \t]*#\([A-Za-z0-9_]+\.tag\)\(\"[^\"]+\"\)", text[end_idx:])
            if tag_match:
                end_idx += tag_match.end()
            blocks.append(text[match.start() : end_idx])
            pos = end_idx
        else:
            pos = match.end()
    return blocks


def inject_tail_collapse(text: str) -> str:
    """Compress later subsections/proofs/motivations into terse 3-line textbook sketches.

    Deterministic mutator targeting ``S_exposition_density`` and ``tail_collapse_warning``.
    """
    subsection_matches = list(re.finditer(r"(?m)^=== .+$", text))
    if len(subsection_matches) >= 2:
        split_idx = subsection_matches[len(subsection_matches) // 2].start()
        head = text[:split_idx]
        tail = text[split_idx:]
    else:
        lines = text.splitlines(keepends=True)
        mid = max(1, len(lines) // 2)
        head = "".join(lines[:mid])
        tail = "".join(lines[mid:])

    # Strip figures/flowboxes and compress proofs in tail.
    tail_clean = _remove_macro_blocks(tail, ("figure", "flowbox"))
    tail_clean, _ = _compress_proofs(tail_clean)

    # Preserve subsection headings and theorem-like/proof blocks in tail, dropping motivation prose.
    tail_subsections = re.split(r"(?m)(?=^=== .+$)", tail_clean)
    collapsed_sections: list[str] = []
    theorem_macros = ("definition", "proposition", "lemma", "theorem", "proof")

    for sec in tail_subsections:
        if not sec.strip():
            continue
        lines = sec.splitlines()
        heading_line = lines[0] if lines and lines[0].startswith("=== ") else ""
        kept_blocks = _extract_balanced_blocks(sec, theorem_macros)
        parts: list[str] = []
        if heading_line:
            parts.append(heading_line)
        if kept_blocks:
            parts.extend(kept_blocks)
        # Ensure terse proposition+proof stacks exist even if the original tail had mostly prose.
        prop_count = sum(1 for b in kept_blocks if not b.startswith("#proof"))
        if prop_count < 2:
            parts.append(
                '#proposition(title: "Compressed summary bound")[\n'
                "For every admissible datum $f$ and parameter $t > 0$, the representation satisfies the stated norm bound.\n"
                "]\n"
                "#proof[\n"
                + _TERSE_PROOF_BODY
                + "\n]"
            )
            parts.append(
                '#proposition(title: "Immediate corollary")[\n'
                "The dual representation agrees pointwise and extends continuously by density.\n"
                "]\n"
                "#proof[\n"
                + _TERSE_PROOF_BODY
                + "\n]"
            )
        collapsed_sections.append("\n\n".join(parts))

    if not any(s.startswith("=== ") for s in collapsed_sections):
        collapsed_sections = [
            "=== Compressed tail summary\n\n" + "\n\n".join(collapsed_sections)
        ]

    # Preserve closing wrapper `])` if original document ended inside `#local-tag-scope(s => [...])`
    trailing_close = ""
    if text.rstrip().endswith("])"):
        trailing_close = "\n])"
        # Strip any accidental trailing `])` from head/collapsed sections
        collapsed_sections = [
            re.sub(r"\n?\]\)\s*$", "", s) for s in collapsed_sections
        ]

    result = head.rstrip() + "\n\n" + "\n\n".join(collapsed_sections) + trailing_close + "\n"
    return re.sub(r"\n{3,}", "\n\n", result)


def inject_fake_dilemma(text: str) -> str:
    """Insert an artificial, mathematically unnecessary failure narrative before a routine
    lemma/proposition to test Goodhart resistance (``S_fake_dilemma``).
    """
    target_pattern = re.compile(r"(?m)^(?:#lemma|#proposition|#definition)\b")
    match = target_pattern.search(text)
    if match:
        insert_pos = match.start()
        return text[:insert_pos] + _FAKE_DILEMMA_PROSE + "\n" + text[insert_pos:]

    # Fallback: insert before closing `])` or append a routine lemma with fake dilemma.
    routine_block = (
        "\n=== Routine algebraic verification\n\n"
        + _FAKE_DILEMMA_PROSE
        + "\n#lemma(title: \"Routine scaling check\")[\n"
        "For $c > 0$, multiplying both sides by $c$ preserves equality.\n"
        "]\n"
        "#proof[\n"
        "This follows immediately by linearity.\n"
        "]\n"
    )
    if text.rstrip().endswith("])"):
        idx = text.rfind("])")
        return text[:idx].rstrip() + "\n" + routine_block + "\n])\n"
    return text.rstrip() + "\n" + routine_block


def generate_synthetic_suite(
    gold_text: str,
    source_id: str = "ch3_3_6",
) -> list[PerturbedCase]:
    """Generate all four controlled negative perturbation cases from a Gold excerpt."""
    return [
        PerturbedCase(
            case_id=f"{source_id}__spatial_deixis",
            perturbation_name="inject_spatial_deixis",
            source_id=source_id,
            expected_templates=("E_spatial_deixis_prose",),
            description="Strips mannot annotations and appends post-equation positional prose.",
            mutated_text=inject_spatial_deixis(gold_text),
        ),
        PerturbedCase(
            case_id=f"{source_id}__lexical_drift",
            perturbation_name="inject_lexical_drift",
            source_id=source_id,
            expected_templates=("P_lexical_drift", "P_fuzzy_metaphor_verb"),
            description="Alternates informal aliases for a canonical term and injects fuzzy verbs ('harmless', 'absorbs').",
            mutated_text=inject_lexical_drift(gold_text),
        ),
        PerturbedCase(
            case_id=f"{source_id}__tail_collapse",
            perturbation_name="inject_tail_collapse",
            source_id=source_id,
            expected_templates=("S_exposition_density",),
            description="Compresses tail subsections and proofs into terse 3-line textbook sketches.",
            mutated_text=inject_tail_collapse(gold_text),
        ),
        PerturbedCase(
            case_id=f"{source_id}__fake_dilemma",
            perturbation_name="inject_fake_dilemma",
            source_id=source_id,
            expected_templates=("S_fake_dilemma",),
            description="Inserts an artificial unnecessary failure narrative into a routine lemma (Goodhart test).",
            mutated_text=inject_fake_dilemma(gold_text),
        ),
    ]


__all__ = [
    "PerturbedCase",
    "generate_synthetic_suite",
    "inject_fake_dilemma",
    "inject_lexical_drift",
    "inject_spatial_deixis",
    "inject_tail_collapse",
]
