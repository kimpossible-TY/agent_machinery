"""SWE-agent style In-Memory Span-Splicing ACI with ~50ms Stage-1 AST/authoring preflight."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
import difflib
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from .adapters import CliRequest, CliResult
from . import reader_policy
from .cli_runner import run_cli
from .config import MathRunnerConfig
from .gate import (
    GateInputError,
    resolve_lexicon_file,
    run_lexicon_preflight,
    run_stage1_typst_lint,
)
from .typst_scope import (
    _skip_block_comment,
    build_numbered_excerpt,
    extract_enclosing_context_snippet,
    extract_structure,
)
from .workspace_guard import sha256_bytes, sha256_file

SPAN_PATCH_SCHEMA_PATH: Path = Path(__file__).resolve().parent / "schemas" / "span_patch_result.schema.json"

_STRICT_LINE_PREFIX_RE = re.compile(r"^L\d{3,6}:(?: |$)")
_LOOSE_LINE_PREFIX_RE = re.compile(r"^L\d{1,6}:(?: |$)")


@dataclass(frozen=True)
class SpanRepairOutcome:
    cli_result: CliResult
    applied: bool
    mode: str
    allowed_spans: list[tuple[int, int]]
    spliced_spans: list[tuple[int, int]]
    line_delta: int
    preflight_stage1_passed: bool
    preflight_defects: list[dict[str, Any]]
    rejection_reason: str | None
    target_sha256_before: str
    target_sha256_after: str
    used_legacy_direct_edit: bool = False
    effective_effort: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cli_status": self.cli_result.status,
            "applied": self.applied,
            "mode": self.mode,
            "allowed_spans": [[a, b] for a, b in self.allowed_spans],
            "spliced_spans": [[a, b] for a, b in self.spliced_spans],
            "line_delta": self.line_delta,
            "preflight_stage1_passed": self.preflight_stage1_passed,
            "preflight_defect_count": len(self.preflight_defects),
            "preflight_defects": list(self.preflight_defects),
            "rejection_reason": self.rejection_reason,
            "target_sha256_before": self.target_sha256_before,
            "target_sha256_after": self.target_sha256_after,
            "used_legacy_direct_edit": self.used_legacy_direct_edit,
            "effective_effort": self.effective_effort,
        }


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort and merge overlapping or contiguous 1-indexed inclusive intervals."""
    if not spans:
        return []
    cleaned = sorted((min(int(a), int(b)), max(int(a), int(b))) for a, b in spans)
    merged: list[tuple[int, int]] = [cleaned[0]]
    for lo, hi in cleaned[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def _strip_accidental_line_prefixes(lines: list[str]) -> list[str]:
    """Strip accidental `L0001: ` prefixes emitted by models copying numbered excerpts."""
    if not lines:
        return []
    non_empty = [ln for ln in lines if ln.strip()]
    all_have_loose_prefix = bool(non_empty) and all(_LOOSE_LINE_PREFIX_RE.match(ln) is not None for ln in non_empty)
    stripped: list[str] = []
    for ln in lines:
        m = _STRICT_LINE_PREFIX_RE.match(ln)
        if m is not None:
            stripped.append(ln[m.end() :])
        elif all_have_loose_prefix:
            m2 = _LOOSE_LINE_PREFIX_RE.match(ln)
            stripped.append(ln[m2.end() :] if m2 is not None else ln)
        else:
            stripped.append(ln)
    return stripped


def apply_patches_in_memory(
    original_text: str,
    patches: list[dict[str, Any]],
    *,
    allowed_spans: list[tuple[int, int]],
) -> tuple[str | None, list[tuple[int, int]], int, str | None]:
    """Validate and splice 1-indexed inclusive `patches` in memory within `allowed_spans`.

    Returns `(new_text, post_splice_spans, total_line_delta, error_reason)`.
    """
    if not isinstance(patches, list):
        return None, [], 0, "patches_not_list"
    if not patches:
        return None, [], 0, "empty_patches"
    if not allowed_spans:
        return None, [], 0, "no_allowed_spans"

    merged_allowed = _merge_spans(allowed_spans)
    orig_lines = original_text.splitlines(keepends=True)
    num_lines = len(orig_lines)
    max_valid_line = max(1, num_lines)
    endings = [line[len(body):] for line, body in zip(orig_lines, original_text.splitlines(), strict=True)]

    parsed_patches: list[tuple[int, int, list[str]]] = []
    for idx, raw in enumerate(patches):
        if not isinstance(raw, dict):
            return None, [], 0, f"patch_{idx}_not_object"
        ls = raw.get("line_start")
        le = raw.get("line_end")
        rep_text = raw.get("replacement_text")
        if (
            not isinstance(ls, int)
            or isinstance(ls, bool)
            or not isinstance(le, int)
            or isinstance(le, bool)
            or not isinstance(rep_text, str)
        ):
            return None, [], 0, f"patch_{idx}_invalid_field_types"
        if ls < 1 or le < ls or le > max_valid_line:
            return None, [], 0, f"invalid_line_span:L{ls}-L{le}:file_lines={num_lines}"
        if not any(alo <= ls and le <= ahi for alo, ahi in merged_allowed):
            allowed_fmt = ",".join(f"L{a}-L{b}" for a, b in merged_allowed)
            return None, [], 0, f"patch_outside_allowed_spans:L{ls}-L{le}:allowed={allowed_fmt}"
        rep_lines = _strip_accidental_line_prefixes(rep_text.splitlines())
        parsed_patches.append((ls, le, rep_lines))

    parsed_patches.sort(key=lambda item: (item[0], item[1]))
    for i in range(1, len(parsed_patches)):
        prev_ls, prev_le, _ = parsed_patches[i - 1]
        cur_ls, cur_le, _ = parsed_patches[i]
        if cur_ls <= prev_le:
            return (
                None,
                [],
                0,
                f"overlapping_patches:L{prev_ls}-L{prev_le}_and_L{cur_ls}-L{cur_le}",
            )

    # Apply bottom-to-top so earlier line indices remain invariant during splicing
    work_lines = list(orig_lines)
    for ls, le, rep_lines in reversed(parsed_patches):
        # Retain each untouched line verbatim. Match the local separator on
        # inserted lines and keep the replaced span's final terminator.
        last = endings[le-1] if endings else "\n"
        separator = (endings[ls-1] if endings else "") or (endings[ls-2] if ls>1 else "\n")
        work_lines[ls - 1 : le] = [
            line + (last if i == len(rep_lines)-1 else separator) for i,line in enumerate(rep_lines)
        ]

    total_new_lines = len(work_lines)
    total_line_delta = total_new_lines - num_lines

    # Compute exact 1-indexed post-splice spans in new_text top-to-bottom
    post_splice_spans: list[tuple[int, int]] = []
    cum_delta = 0
    for ls, le, rep_lines in parsed_patches:
        new_ls = ls + cum_delta
        orig_len = (le - ls + 1) if num_lines > 0 else 0
        rep_len = len(rep_lines)
        if rep_len > 0:
            post_splice_spans.append((new_ls, new_ls + rep_len - 1))
        else:
            anchor = max(1, min(new_ls, max(1, total_new_lines)))
            post_splice_spans.append((anchor, anchor))
        cum_delta += rep_len - orig_len

    new_text = "".join(work_lines)

    return new_text, post_splice_spans, total_line_delta, None


def _skill_reference_paths(config: MathRunnerConfig | None) -> tuple[str, str]:
    cfg = config if config is not None else MathRunnerConfig()
    mw = cfg.skills_root / "math-writing-and-logic" / "SKILL.md"
    mt = cfg.skills_root / "my-typst-style" / "SKILL.md"
    return str(mw), str(mt)


def _format_repair_targets(repair_targets: list[dict[str, Any]]) -> list[str]:
    if not repair_targets:
        return ["(No explicit defect records provided; repair the allowed target span according to scope goals.)"]
    out: list[str] = []
    for idx, rt in enumerate(repair_targets, start=1):
        tids = ", ".join(str(t) for t in (rt.get("template_ids") or []) if t)
        ls = int(rt.get("line_start") or 1)
        le = int(rt.get("line_end") or ls)
        sev = str(rt.get("severity") or "major").upper()
        sid = rt.get("subsection_id") or "SCOPE"
        bid = rt.get("block_id") or sid
        eng = rt.get("engine") or "gate"
        suffix = f": {tids}" if tids else ""
        out.append(f"{idx}. [{sev}] {sid} {bid} L{ls}-L{le} ({eng}){suffix}")
        for rx in rt.get("prescriptions") or []:
            if rx:
                out.append(f"   Prescription: {rx}")
    return out


def _format_preflight_feedback(preflight_feedback: list[dict[str, Any]]) -> list[str]:
    lines = [
        "URGENT — PREVIOUS PATCH REJECTED BY 50ms STAGE-1 AST/AUTHORING PREFLIGHT (TARGET FILE UNTOUCHED):",
        "Your previous patch was NOT written to disk because it introduced Stage-1 Typst syntax or authoring violations.",
        "Note: Because the file on disk was NOT modified, all `Lxxxx:` line numbers below are STILL the original file lines!",
    ]
    for idx, d in enumerate(preflight_feedback, start=1):
        tid = d.get("template_id") or d.get("error") or "typst.preflight_error"
        ls = d.get("line_start")
        le = d.get("line_end")
        loc = f"candidate L{ls}-L{le}" if ls is not None and le is not None else "candidate patch"
        rx = d.get("prescription") or d.get("detail") or "Fix the syntax/authoring violation."
        offending = d.get("offending_line_text")
        lines.append(f"  - [{idx}] {tid} ({loc}): {rx}")
        if offending:
            lines.append(f"    Offending candidate line: {offending}")
    return lines


def build_aci_repair_prompt(
    *,
    mode: str,
    target_file: Path,
    text: str,
    scope_info: dict[str, Any],
    allowed_spans: list[tuple[int, int]],
    repair_targets: list[dict[str, Any]],
    preflight_feedback: list[dict[str, Any]] | None = None,
    user_note: str | None = None,
    config: MathRunnerConfig | None = None,
) -> str:
    """Build context-isolated prompt for SWE-agent style In-Memory Span-Splicing ACI."""
    if mode not in ("expand_structure", "patch_local"):
        raise ValueError(f"Unsupported ACI repair mode {mode!r}; expected 'expand_structure' or 'patch_local'")

    mw_skill, mt_skill = _skill_reference_paths(config)
    total_lines = max(1, len(text.splitlines()))
    merged_allowed = _merge_spans(allowed_spans) if allowed_spans else [(1, total_lines)]
    allowed_desc = ", ".join(f"L{a:04d}-L{b:04d}" for a, b in merged_allowed)

    subsections, _ = extract_structure(text)
    sub_summary = ", ".join(
        f"{s.subsection_id} (L{s.line_start}-L{s.line_end}: {s.title or 'Intro'})" for s in subsections
    )

    schema_example = (
        '{"status":"completed"|"needs_input"|"blocked",'
        '"summary":"...",'
        '"question":null,'
        '"patches":[{"line_start":20,"line_end":28,"replacement_text":"raw Typst lines WITHOUT L0020: prefixes"}]}'
    )

    scope_desc = f"mode={scope_info.get('mode', 'subsection')}, subsections={scope_info.get('subsection_ids', [])}"
    if scope_info.get("lines"):
        scope_desc += f", lines={scope_info['lines'][0]}:{scope_info['lines'][1]}"

    header_lines: list[str] = []
    if mode == "expand_structure":
        header_lines.extend(
            [
                "Role: Mathematical Typst Architect Rewriter (Structural Expansion via In-Memory Span-Splicing ACI).",
                f"Target File: {target_file}",
                f"Active Scope: {scope_desc}",
                f"Section Outline: {sub_summary}",
                f"Allowed Editable Line Spans (1-indexed inclusive): {allowed_desc}",
                f"Style & Exposition References (do NOT open unless strictly needed): {mw_skill} , {mt_skill}",
            ]
        )
    else:
        header_lines.extend(
            [
                "Role: Context-Isolated Mathematical Typst Surgical Editor (Minimal Patch via In-Memory Span-Splicing ACI).",
                f"Target File: {target_file}",
                f"Active Scope: {scope_desc}",
                f"Allowed Editable Line Spans (1-indexed inclusive): {allowed_desc}",
                f"Style & Exposition References (do NOT open unless strictly needed): {mw_skill} , {mt_skill}",
            ]
        )

    glossary_val = scope_info.get("glossary")
    if glossary_val:
        header_lines.append(f"Glossary / Notation Reference: {glossary_val}")
    lexicon_guidance = scope_info.get("lexicon_guidance")
    if lexicon_guidance:
        header_lines.extend(
            [
                "",
                "Project Lexicon & Register Rules (MUST obey in all prose):",
                str(lexicon_guidance),
            ]
        )

    body_lines: list[str] = list(header_lines)
    if preflight_feedback:
        body_lines.extend(["", *_format_preflight_feedback(preflight_feedback)])

    body_lines.extend(["", "Failing Repair Targets:", *_format_repair_targets(repair_targets), ""])

    if mode == "expand_structure":
        # Provide preamble/header context + read-only surrounding lines + full numbered allowed span(s)
        preamble_end = min(15, merged_allowed[0][0] - 1)
        if preamble_end >= 1:
            body_lines.append(f"[READ-ONLY FILE PREAMBLE / HEADER CONTEXT (L0001-L{preamble_end:04d}) — DO NOT PATCH]:")
            body_lines.append(build_numbered_excerpt(text, 1, preamble_end))
            body_lines.append("")

        for idx, (alo, ahi) in enumerate(merged_allowed, start=1):
            ctx_before_lo = max(preamble_end + 1, alo - 20)
            if ctx_before_lo <= alo - 1:
                body_lines.append(
                    f"[READ-ONLY PRECEDING CONTEXT BEFORE SPAN #{idx} (L{ctx_before_lo:04d}-L{alo - 1:04d}) — DO NOT PATCH]:"
                )
                body_lines.append(build_numbered_excerpt(text, ctx_before_lo, alo - 1))
            ctx_snip = extract_enclosing_context_snippet(text, alo, ahi)
            if ctx_snip.get("enclosing_statement_excerpt") and ctx_snip.get("enclosing_block_type"):
                body_lines.append(
                    f"[READ-ONLY ENCLOSING #{ctx_snip['enclosing_block_type']} STATEMENT CONTEXT — DO NOT PATCH]:"
                )
                body_lines.append(str(ctx_snip["enclosing_statement_excerpt"]))
            body_lines.append(f"[EDITABLE ALLOWED SPAN #{idx} (L{alo:04d}-L{ahi:04d}) — REDESIGN & EXPAND]:")
            body_lines.append(build_numbered_excerpt(text, alo, ahi))
            ctx_after_hi = min(total_lines, ahi + 12)
            if ahi + 1 <= ctx_after_hi:
                body_lines.append(
                    f"[READ-ONLY FOLLOWING CONTEXT AFTER SPAN #{idx} (L{ahi + 1:04d}-L{ctx_after_hi:04d}) — DO NOT PATCH]:"
                )
                body_lines.append(build_numbered_excerpt(text, ahi + 1, ctx_after_hi))
            body_lines.append("")

        body_lines.extend(
            [
                "Architect Rewrite Directives (`expand_structure`):",
                "1. Do NOT apply a superficial 1-sentence Band-Aid. Redesign and expand the mathematical exposition across the allowed span(s) so a graduate reader can follow every conceptual transition without hidden leaps.",
                "2. Motivate each definition/proposition/lemma before stating it, weave an explicit state-gap + proof-transfer roadmap into `#proof[...]` and `#paragraph_tab` sub-proof openings, state the mathematical purpose BEFORE every display equation or operator transfer, unpack compressed multi-step arguments into explicit intermediate symbolic derivations, and explicitly contrast forward vs. reverse roles whenever an operator or identity is reused.",
                "3. Obey ALL deterministic Typst & authoring rules strictly (checked in 50ms AST preflight before any write):",
                "   - Parenthesized scripts (`$X^(i)$`, `$u_(m)$`), balanced `$...$` / `[...]` / `(...)` delimiters, text-only `#highlight[...]`, blank line before every `#paragraph_tab`, and blank line after `#proof[...]`;",
                "   - Paragraph boundaries (`authoring.require-paragraph-tab`): start every top-level prose paragraph (after headings, closed math/proof/figure blocks, or blank lines) and every subsequent paragraph after a blank line inside `#proof[...]` with `#paragraph_tab` on its own line; NEVER place `#paragraph_tab` before the opening sentence immediately inside `#proof[`, `#proposition[`, `#definition[`, `#lemma[`, or `#theorem[`, and NEVER split a continuous equation explanation artificially or place `#paragraph_tab` before a same-paragraph continuation directly following a display equation;",
                "   - Concise noun-phrase `title: [...]` on theorem/proposition/lemma/definition/corollary/note blocks with ZERO semicolons, textbook citations, or numbering (move citations into prose or `#footnote[...]`);",
                "   - ZERO bullet or numbered lists (`-`, `+`, `1.`) inside `#proof[...]`;",
                "   - ZERO mechanical scaffolding labels (`Given:`, `Gap:`, `Claim:`, `Step 1:`, `Check 1:`, `Construction:`, `Verification:`, `Conclusion:`) — use natural prose transitions (`First,`, `Next,`, `To lift convergence,`, `Finally,`).",
                "4. No Motivation-by-Assertion & Definition Rationale:",
                "   - NEVER justify a transition with hollow convention claims such as 'the natural next step is...' or 'it is standard to ask...'; derive every transition from a concrete unresolved limitation or structural tension in the preceding result, state any intermediate embedding/pairing bridge premise BEFORE asking a question about a new category (e.g. dual spaces or distributions), and derive any nontrivial candidate space, pairing, or operator from its motivating constraint or cancellation before displaying it.",
                "   - For any `#definition` introducing a nontrivial ambient space, generalized operator, or specialized weight, explain immediately before or after why simpler classical choices break down.",
                "   - For multi-paragraph proofs (`>= 3` paragraphs inside `#proof[...]`), make the global proof arc natural and constraint-driven: before starting a multi-paragraph auxiliary construction, work backwards from the target condition to show *why* the desired object is forced into that auxiliary subspace/family (avoiding stiff procedural spoilers that pre-announce the final closed-form formula upfront), carry each `#paragraph_tab` paragraph's opening naturally from the prior paragraph's output toward that target subspace/goal, and separate distinct trailing claims (e.g. norm equality or conjugate-linearity) into their own `#paragraph_tab` paragraph.",
                "   - Keep terminology locked strictly to the project register (zero seminar slang such as 'on the Fourier side', 'by standard yoga', or unintroduced terms).",
                "   - Anti-Goodhart prose rhythm: NEVER stack 3 or more sentence-opening `'To <verb>...'` purpose clauses (`To express...`, `To verify...`, `To show...`) inside one paragraph (`L_formulaic_purpose_staccato`); split multi-stage proofs with `#paragraph_tab` and vary causal transitions naturally (`Because ...`, `Substituting ... gives`, `Hence ...`).",
            ]
        )
    else:
        # Surgical local patch mode: show compact enclosing context + exact editable allowed spans
        body_lines.append("Scoped Enclosing Context & Editable Source Windows:")
        for idx, (alo, ahi) in enumerate(merged_allowed[:24], start=1):
            ctx_snip = extract_enclosing_context_snippet(text, alo, ahi)
            hdr = [f"Window #{idx} | Allowed Patch Span: L{alo:04d}-L{ahi:04d}"]
            if ctx_snip.get("subsection_id"):
                hdr.append(f"| Subsection: {ctx_snip['subsection_id']}")
            if ctx_snip.get("subsection_title"):
                hdr.append(f"({ctx_snip['subsection_title']})")
            if ctx_snip.get("enclosing_block_type"):
                btitle = f" {ctx_snip['enclosing_block_title']!r}" if ctx_snip.get("enclosing_block_title") else ""
                hdr.append(f"| Enclosing #{ctx_snip['enclosing_block_type']}{btitle}")
            body_lines.append(" ".join(hdr))
            if ctx_snip.get("enclosing_statement_excerpt"):
                body_lines.append("[READ-ONLY ENCLOSING STATEMENT CONTEXT]:")
                body_lines.append(str(ctx_snip["enclosing_statement_excerpt"]))
            w_lo, w_hi = ctx_snip["window_range"]
            read_before_lo = min(w_lo, alo)
            read_after_hi = max(w_hi, ahi)
            if read_before_lo < alo:
                body_lines.append(f"[READ-ONLY LEAD-IN (L{read_before_lo:04d}-L{alo - 1:04d})]:")
                body_lines.append(build_numbered_excerpt(text, read_before_lo, alo - 1))
            body_lines.append(f"[EDITABLE ALLOWED SPAN (L{alo:04d}-L{ahi:04d})]:")
            body_lines.append(build_numbered_excerpt(text, alo, ahi))
            if ahi < read_after_hi:
                body_lines.append(f"[READ-ONLY TRAIL-OUT (L{ahi + 1:04d}-L{read_after_hi:04d})]:")
                body_lines.append(build_numbered_excerpt(text, ahi + 1, read_after_hi))
            body_lines.append("")

        body_lines.extend(
            [
                "Surgical Editor Directives (`patch_local`):",
                f"1. Propose minimal, surgical `patches` strictly inside the allowed spans ({allowed_desc}) that resolve every failing repair target above without compressing surrounding prose or dropping mathematical hypotheses.",
                "2. Preserve all deterministic Typst & authoring rules: parenthesized scripts `$X^(i)$`, blank line before `#paragraph_tab`, blank line after `#proof[...]`, ZERO bullet/numbered lists (`-`, `+`, `1.`) and ZERO scaffolding labels (`Given:`, `Gap:`, `Check 1:`) inside `#proof[...]`, citation/semicolon-free block `title:`, and text-only `#highlight[...]`.",
                "3. Paragraph boundaries (`authoring.require-paragraph-tab`): start every top-level prose paragraph (after headings, closed math/proof/figure blocks, or blank lines) and every subsequent paragraph after a blank line inside `#proof[...]` with `#paragraph_tab` on its own line; NEVER place `#paragraph_tab` before the opening sentence immediately inside `#proof[`, `#proposition[`, `#definition[`, `#lemma[`, or `#theorem[`, and NEVER split a continuous equation explanation artificially or place `#paragraph_tab` before a same-paragraph continuation directly following a display equation.",
            ]
        )

    body_lines.extend(
        [
            "",
            reader_policy.repair_prompt(text, config, merged_allowed if mode=="expand_structure" else merged_allowed[:24]),
            "",
            "ACI Execution & Output Contract (CRITICAL — READ CAREFULLY):",
            "- You are running in a READ-ONLY sandbox. Do NOT edit files on disk, compile Typst, or invoke linters/shell commands.",
            "- All target lines are already shown above. Do NOT call any file-read or shell tools UNLESS strictly required to inspect a cross-referenced `<label>` in another `.typ` file in `repo_root` (keep this turn fast: ~5-15s!).",
            f"- Every patch `{{\"line_start\": int, \"line_end\": int, \"replacement_text\": str}}` MUST satisfy `1 <= line_start <= line_end` and lie strictly inside `{allowed_desc}`, with non-overlapping spans.",
            "- `replacement_text` MUST contain the raw replacement Typst lines ONLY — NEVER include `L0001:` line-number prefixes!",
            "- Typst math is NOT LaTeX: never write `widehat`, `widetilde`, `mathbb`, `mathcal`, `mathfrak`, `mathrm`, `mathbf`, `operatorname`, `text{...}`, or backslash commands (`\\frac`, `\\sum`, `\\int`, `\\left`, `\\right`); use `hat`, `tilde`, `bb`, `cal`, `frak`, `upright`, `bold`, `op(\"...\")`, `\"...\"`, `frac(a, b)`, `sum`, `integral`, `lr(...)` instead.",
            f"- Return ONLY a single JSON object matching: {schema_example}",
        ]
    )

    if user_note:
        body_lines.extend(["", f"Operator Clarification / Note: {user_note}"])

    return "\n".join(body_lines)


def _changed_line_spans(old_text: str, new_text: str) -> list[tuple[int, int]]:
    if old_text == new_text:
        return []
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    n_new = max(1, len(new_lines))
    spans: list[tuple[int, int]] = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if j2 > j1:
            spans.append((j1 + 1, j2))
        else:
            anchor = max(1, min(j1 + 1, n_new))
            spans.append((anchor, anchor))
    return _merge_spans(spans)


# LaTeX-only math identifiers that are undefined in Typst math (verified absent from the PDE
# `Styles/` package and its `@local` imports) but frequently hallucinated by LLMs. `typst-lint`
# is AST-only and cannot see them; `typst compile` later fails with `unknown variable: <name>`.
LATEX_MATH_IDENT_HINTS: dict[str, str] = {
    "widehat": "hat(...)",
    "widetilde": "tilde(...)",
    "mathbb": "bb(...) (or a predefined symbol such as RR, CC, NN, ZZ)",
    "mathcal": "cal(...)",
    "mathfrak": "frak(...)",
    "mathrm": "upright(...)",
    "mathbf": "bold(...)",
    "operatorname": 'op("...")',
}
LATEX_BACKSLASH_HINTS: dict[str, str] = {
    "frac": "frac(a, b) or a/b",
    "dfrac": "frac(a, b) or a/b",
    "tfrac": "frac(a, b) or a/b",
    "sum": "sum_(k=1)^n",
    "prod": "product_(k=1)^n",
    "int": "integral_a^b",
    "iint": "integral.double",
    "oint": "integral.cont",
    "left": "lr(...) or plain delimiters (Typst scales matched delimiters automatically)",
    "right": "lr(...) or plain delimiters (Typst scales matched delimiters automatically)",
    "cdot": "dot.op (or dot)",
    "infty": "infinity (or oo)",
    "partial": "partial",
    "nabla": "nabla",
    "sqrt": "sqrt(...)",
    "mathbb": "bb(...)",
    "mathcal": "cal(...)",
    "widehat": "hat(...)",
    "widetilde": "tilde(...)",
}
_MATH_IDENT_RE = re.compile(r"[^\W\d_][^\W_]*")


def _math_spans_with_offsets(text: str) -> list[tuple[int, int]]:
    """Return `(start, end)` char offsets of `$...$` math bodies, skipping markup comments/raw/escapes."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if text.startswith("//", i) and not (i > 0 and text[i - 1] == ":"):
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
            continue
        if text.startswith("/*", i):
            i = _skip_block_comment(text, i)
            continue
        if ch == "`":
            ticks = 0
            while i + ticks < n and text[i + ticks] == "`":
                ticks += 1
            end = text.find("`" * ticks, i + ticks)
            i = n if end == -1 else end + ticks
            continue
        if ch == "$":
            start = i + 1
            j = start
            while j < n:
                cj = text[j]
                if cj == "\\":
                    j += 2
                    continue
                if cj == '"':
                    k = j + 1
                    while k < n and text[k] != '"':
                        k += 2 if text[k] == "\\" else 1
                    j = k + 1
                    continue
                if text.startswith("//", j):
                    nl = text.find("\n", j)
                    j = n if nl == -1 else nl
                    continue
                if text.startswith("/*", j):
                    j = _skip_block_comment(text, j)
                    continue
                if cj == "$":
                    break
                j += 1
            spans.append((start, min(j, n)))
            i = j + 1
            continue
        i += 1
    return spans


def _blank_math_strings_and_comments(body: str) -> str:
    """Replace math-mode strings and comments with spaces (offset-preserving)."""
    out = list(body)
    n = len(body)
    j = 0
    while j < n:
        cj = body[j]
        if cj == "\\":
            j += 2
            continue
        if cj == '"':
            k = j + 1
            while k < n and body[k] != '"':
                k += 2 if body[k] == "\\" else 1
            for p in range(j, min(k + 1, n)):
                if out[p] != "\n":
                    out[p] = " "
            j = k + 1
            continue
        if body.startswith("//", j):
            nl = body.find("\n", j)
            stop = n if nl == -1 else nl
            for p in range(j, stop):
                out[p] = " "
            j = stop
            continue
        if body.startswith("/*", j):
            stop = _skip_block_comment(body, j)
            for p in range(j, stop):
                if out[p] != "\n":
                    out[p] = " "
            j = stop
            continue
        j += 1
    return "".join(out)


def find_latex_macros_in_math(
    text: str,
    *,
    line_spans: list[tuple[int, int]] | None = None,
    subsection_id: str | None = None,
) -> list[dict[str, Any]]:
    """Deterministically flag LaTeX-only macros inside Typst `$...$` math (ignoring strings/comments).

    Only hits on 1-indexed lines inside `line_spans` (all lines if None) are reported.
    """
    line_starts = [0]
    for idx, ch in enumerate(text):
        if ch == "\n":
            line_starts.append(idx + 1)
    lines = text.splitlines()
    merged = _merge_spans(line_spans) if line_spans else None

    def _line_of(offset: int) -> int:
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    def _in_scope(ln: int) -> bool:
        return merged is None or any(a <= ln <= b for a, b in merged)

    defects: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()

    def _emit(ln: int, macro: str, hint: str) -> None:
        if (ln, macro) in seen or not _in_scope(ln):
            return
        seen.add((ln, macro))
        defect = {
            "subsection_id": subsection_id or "FILE",
            "block_id": f"L{ln:04d}",
            "line_start": ln,
            "line_end": ln,
            "engine": "typst-lint",
            "template_id": "typst.latex_macro_in_math",
            "severity": "critical",
            "defect_probability": 1.0,
            "confidence": 1.0,
            "prescription": (
                f"LaTeX-only macro `{macro}` inside Typst math at line {ln} is undefined in Typst "
                f"(`typst compile` fails with `unknown variable`). Replace it with the Typst form: {hint}."
            ),
        }
        if 1 <= ln <= len(lines):
            defect["offending_line_text"] = lines[ln - 1]
        defects.append(defect)

    for m_start, m_end in _math_spans_with_offsets(text):
        body = _blank_math_strings_and_comments(text[m_start:m_end])
        pos = 0
        blen = len(body)
        while pos < blen:
            ch = body[pos]
            if ch == "\\":
                mm = _MATH_IDENT_RE.match(body, pos + 1)
                if mm is not None and len(mm.group(0)) >= 2:
                    name = mm.group(0)
                    hint = LATEX_BACKSLASH_HINTS.get(
                        name, f"the Typst symbol/function name without a backslash (e.g. `{name}`) if it exists"
                    )
                    _emit(_line_of(m_start + pos), f"\\{name}", hint)
                    pos = mm.end()
                    continue
                pos += 2
                continue
            if ch.isalpha():
                prev = body[pos - 1] if pos > 0 else ""
                mm = _MATH_IDENT_RE.match(body, pos)
                if mm is None:
                    pos += 1
                    continue
                name = mm.group(0)
                if prev != ".":
                    if name in LATEX_MATH_IDENT_HINTS:
                        _emit(_line_of(m_start + pos), name, LATEX_MATH_IDENT_HINTS[name])
                    elif name == "text":
                        k = mm.end()
                        while k < blen and body[k] in " \t":
                            k += 1
                        if k < blen and body[k] == "{":
                            _emit(_line_of(m_start + pos), "text{", 'text("...") or a quoted string "..."')
                pos = mm.end()
                continue
            pos += 1
    return defects


def _run_stage1_preflight_on_candidate(
    config: MathRunnerConfig,
    *,
    candidate_text: str,
    spliced_spans: list[tuple[int, int]],
    subsection_id: str | None,
    scratch_dir: Path,
    step_name: str,
    attempt: int,
    repo_root: Path | None = None,
    explicit_lexicon: str | None = None,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """Write `candidate_text` to an isolated non-repo scratch `.typ` file and run ~50ms Stage 1 lint."""
    scratch_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    safe_step = re.sub(r"[^A-Za-z0-9_.-]+", "_", step_name)
    tmp_path = scratch_dir / f".aci-preflight-{safe_step}-a{attempt}-{uuid.uuid4().hex[:8]}.typ"
    cand_lines = candidate_text.splitlines()
    spans_to_check = _merge_spans(spliced_spans) if spliced_spans else [(1, max(1, len(cand_lines)))]
    cand_subsections = extract_structure(candidate_text)[0] if subsection_id is None else []

    def _resolve_sub_for_line(line_no: int) -> str:
        if subsection_id:
            return subsection_id
        for sub in cand_subsections:
            if sub.line_start <= line_no <= sub.line_end:
                return sub.subsection_id
        return "FILE"

    dedup_seen: set[tuple[str, int, int, str]] = set()
    collected_defects: list[dict[str, Any]] = []

    # Deterministic LaTeX-in-math guard (pure Python, <1ms): catches `widehat`, `mathbb`, `\frac`, ...
    # that the AST-only `typst-lint` misses but `typst compile` rejects with `unknown variable`.
    for d in find_latex_macros_in_math(candidate_text, line_spans=spans_to_check, subsection_id=subsection_id):
        enriched = dict(d)
        if subsection_id is None:
            enriched["subsection_id"] = _resolve_sub_for_line(int(enriched.get("line_start") or 1))
        dedup_seen.add(
            (str(enriched["template_id"]), int(enriched["line_start"]), int(enriched["line_end"]), str(enriched["prescription"]))
        )
        collected_defects.append(enriched)

    try:
        tmp_path.write_text(candidate_text, encoding="utf-8")
        for s_lo, s_hi in spans_to_check:
            try:
                _summary, defects = run_stage1_typst_lint(
                    config,
                    tmp_path,
                    subsection_id=subsection_id,
                    line_range=(s_lo, s_hi),
                )
            except GateInputError as exc:
                return (
                    False,
                    [
                        {
                            "subsection_id": _resolve_sub_for_line(s_lo),
                            "block_id": "PREFLIGHT",
                            "line_start": s_lo,
                            "line_end": s_hi,
                            "engine": "typst-lint",
                            "template_id": "typst.preflight_error",
                            "severity": "critical",
                            "defect_probability": 1.0,
                            "confidence": 1.0,
                            "prescription": str(exc),
                        }
                    ],
                    f"stage1_preflight_error:{exc}",
                )
            for d in defects:
                key = (
                    str(d.get("template_id") or ""),
                    int(d.get("line_start") or 1),
                    int(d.get("line_end") or 1),
                    str(d.get("prescription") or ""),
                )
                if key in dedup_seen:
                    continue
                dedup_seen.add(key)
                enriched = dict(d)
                ln = int(enriched.get("line_start") or 1)
                if subsection_id is None:
                    enriched["subsection_id"] = _resolve_sub_for_line(ln)
                if 1 <= ln <= len(cand_lines):
                    enriched["offending_line_text"] = cand_lines[ln - 1]
                collected_defects.append(enriched)

        if not collected_defects and resolve_lexicon_file(repo_root, explicit_lexicon) is not None:
            for s_lo, s_hi in spans_to_check:
                try:
                    _lex_sum, lex_defects = run_lexicon_preflight(
                        config,
                        tmp_path,
                        repo_root=repo_root,
                        explicit_lexicon=explicit_lexicon,
                        subsection_id=subsection_id,
                        line_range=(s_lo, s_hi),
                    )
                except GateInputError as exc:
                    return (
                        False,
                        [
                            {
                                "subsection_id": _resolve_sub_for_line(s_lo),
                                "block_id": "PREFLIGHT_LEXICON",
                                "line_start": s_lo,
                                "line_end": s_hi,
                                "engine": "math-lexicon",
                                "template_id": "L_lexicon_preflight_error",
                                "severity": "critical",
                                "defect_probability": 1.0,
                                "confidence": 1.0,
                                "prescription": str(exc),
                            }
                        ],
                        f"stage1_lexicon_preflight_error:{exc}",
                    )
                for d in lex_defects:
                    key = (
                        str(d.get("template_id") or ""),
                        int(d.get("line_start") or 1),
                        int(d.get("line_end") or 1),
                        str(d.get("prescription") or ""),
                    )
                    if key in dedup_seen:
                        continue
                    dedup_seen.add(key)
                    enriched = dict(d)
                    ln = int(enriched.get("line_start") or 1)
                    if subsection_id is None:
                        enriched["subsection_id"] = _resolve_sub_for_line(ln)
                    if 1 <= ln <= len(cand_lines):
                        enriched["offending_line_text"] = cand_lines[ln - 1]
                    collected_defects.append(enriched)
    finally:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()

    if collected_defects:
        return False, collected_defects, "stage1_preflight_failed"
    return True, [], None


def _atomic_write_target(target_file: Path, new_text: str, *, expected_sha256: str | None = None) -> bool:
    """Atomically replace `target_file` via same-directory temp file + `os.replace` (never leaving `.tmp`)."""
    parent = target_file.parent
    parent.mkdir(parents=True, exist_ok=True)
    orig_mode = (target_file.stat().st_mode & 0o777) if target_file.is_file() else 0o644
    tmp_sibling = parent / f".{target_file.name}.aci-{uuid.uuid4().hex[:8]}.tmp"
    data = new_text.encode("utf-8")
    try:
        fd = os.open(tmp_sibling, os.O_CREAT | os.O_WRONLY | os.O_EXCL, orig_mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(tmp_sibling, orig_mode)
        if expected_sha256 is not None and (
            target_file.is_symlink() or not target_file.is_file() or sha256_file(target_file) != expected_sha256
        ):
            return False
        os.replace(tmp_sibling, target_file)
        return True
    finally:
        if tmp_sibling.exists() or tmp_sibling.is_symlink():
            tmp_sibling.unlink()


def execute_span_repair_aci(
    config: MathRunnerConfig,
    *,
    run_id: str,
    step_name: str,
    attempt: int,
    mode: str,
    target_file: Path,
    repo_root: Path,
    candidate: dict[str, Any],
    scope_info: dict[str, Any],
    allowed_spans: list[tuple[int, int]],
    repair_targets: list[dict[str, Any]],
    preflight_feedback: list[dict[str, Any]] | None = None,
    user_note: str | None = None,
    effort_override: str | None = None,
    log_dir: Path | None = None,
    timeout_sec: int = 360,
    allow_legacy_fallback: bool = True,
    write_guard=nullcontext,
    now_fn=time.time,
) -> SpanRepairOutcome:
    """Execute read-only Span-Splicing ACI repair + ~50ms Stage-1 preflight + atomic write."""
    target_path = Path(target_file)
    repo_path = Path(repo_root)
    orig_bytes = target_path.read_bytes()
    orig_text = orig_bytes.decode("utf-8")
    sha_before = sha256_bytes(orig_bytes)

    total_lines = max(1, len(orig_text.splitlines()))
    norm_allowed = _merge_spans(allowed_spans) if allowed_spans else [(1, total_lines)]

    eff_log_dir = Path(log_dir) if log_dir is not None else (config.state_dir / "runs" / run_id / "logs")
    eff_log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    schemas_dir = getattr(config, "schemas_dir", None)
    schema_path = str(
        (Path(schemas_dir) / "span_patch_result.schema.json") if schemas_dir else SPAN_PATCH_SCHEMA_PATH
    )

    prompt = build_aci_repair_prompt(
        mode=mode,
        target_file=target_path,
        text=orig_text,
        scope_info=scope_info,
        allowed_spans=norm_allowed,
        repair_targets=repair_targets,
        preflight_feedback=preflight_feedback,
        user_note=user_note,
        config=config,
    )

    eff_effort = effort_override if effort_override is not None else candidate.get("effort")

    req = CliRequest(
        run_id=run_id,
        step_name=step_name,
        repo_root=str(repo_path),
        executor=str(candidate["executor"]),
        model=str(candidate["model"]),
        effort=eff_effort,
        prompt=prompt,
        resume_session_id=None,
        output_schema_path=schema_path,
        timeout_sec=timeout_sec,
        read_only=True,
        log_dir=str(eff_log_dir),
        attempt=attempt,
    )
    res = run_cli(req, config, now_fn=now_fn)
    sha_after_cli = sha256_file(target_path) if target_path.is_file() else sha_before

    if res.status != "ok":
        return SpanRepairOutcome(
            cli_result=res,
            applied=False,
            mode=mode,
            allowed_spans=norm_allowed,
            spliced_spans=[],
            line_delta=0,
            preflight_stage1_passed=False,
            preflight_defects=[],
            rejection_reason=res.error_detail or f"cli_status:{res.status}",
            target_sha256_before=sha_before,
            target_sha256_after=sha_after_cli,
            used_legacy_direct_edit=False,
            effective_effort=eff_effort,
        )

    structured = res.structured_output or {}

    # Backward-compatibility hook for legacy mock CLI binaries in unit tests that return
    # worker_result JSON without `patches` (and may directly edit target_file on disk).
    if "patches" not in structured:
        if sha_after_cli != sha_before and target_path.is_file():
            disk_text = target_path.read_text(encoding="utf-8")
            spans = _changed_line_spans(orig_text, disk_text)
            delta = len(disk_text.splitlines()) - len(orig_text.splitlines())
            return SpanRepairOutcome(
                cli_result=res,
                applied=True,
                mode=mode,
                allowed_spans=norm_allowed,
                spliced_spans=spans,
                line_delta=delta,
                preflight_stage1_passed=True,
                preflight_defects=[],
                rejection_reason=None,
                target_sha256_before=sha_before,
                target_sha256_after=sha_after_cli,
                used_legacy_direct_edit=True,
                effective_effort=eff_effort,
            )

        changed_decl = structured.get("changed_files")
        if allow_legacy_fallback and isinstance(changed_decl, list) and len(changed_decl) > 0:
            legacy_req = CliRequest(
                run_id=run_id,
                step_name=f"{step_name}_legacy",
                repo_root=str(repo_path),
                executor=str(candidate["executor"]),
                model=str(candidate["model"]),
                effort=eff_effort,
                prompt=prompt,
                resume_session_id=None,
                output_schema_path=str(config.worker_schema_path),
                timeout_sec=timeout_sec,
                read_only=False,
                log_dir=str(eff_log_dir),
                attempt=attempt,
            )
            legacy_res = run_cli(legacy_req, config, now_fn=now_fn)
            # Both requests belong to the same repair attempt. Preserve the
            # read-only request even if the compatibility retry fails.
            legacy_res = replace(legacy_res, request_metadata=res.request_metadata + legacy_res.request_metadata)
            sha_legacy = sha256_file(target_path) if target_path.is_file() else sha_before
            if legacy_res.status == "ok" and sha_legacy != sha_before and target_path.is_file():
                disk_text = target_path.read_text(encoding="utf-8")
                spans = _changed_line_spans(orig_text, disk_text)
                delta = len(disk_text.splitlines()) - len(orig_text.splitlines())
                return SpanRepairOutcome(
                    cli_result=legacy_res,
                    applied=True,
                    mode=mode,
                    allowed_spans=norm_allowed,
                    spliced_spans=spans,
                    line_delta=delta,
                    preflight_stage1_passed=True,
                    preflight_defects=[],
                    rejection_reason=None,
                    target_sha256_before=sha_before,
                    target_sha256_after=sha_legacy,
                    used_legacy_direct_edit=True,
                    effective_effort=eff_effort,
                )
            return SpanRepairOutcome(
                cli_result=legacy_res,
                applied=False,
                mode=mode,
                allowed_spans=norm_allowed,
                spliced_spans=[],
                line_delta=0,
                preflight_stage1_passed=False,
                preflight_defects=[],
                rejection_reason=legacy_res.error_detail or "legacy_worker_made_no_edits",
                target_sha256_before=sha_before,
                target_sha256_after=sha_legacy,
                used_legacy_direct_edit=True,
                effective_effort=eff_effort,
            )

        return SpanRepairOutcome(
            cli_result=res,
            applied=False,
            mode=mode,
            allowed_spans=norm_allowed,
            spliced_spans=[],
            line_delta=0,
            preflight_stage1_passed=False,
            preflight_defects=[],
            rejection_reason="missing_patches_in_structured_output",
            target_sha256_before=sha_before,
            target_sha256_after=sha_after_cli,
            used_legacy_direct_edit=False,
            effective_effort=eff_effort,
        )

    raw_patches = structured.get("patches")
    new_text, post_spans, line_delta, patch_err = apply_patches_in_memory(
        orig_text,
        raw_patches,  # type: ignore[arg-type]
        allowed_spans=norm_allowed,
    )
    if patch_err is not None or new_text is None:
        return SpanRepairOutcome(
            cli_result=res,
            applied=False,
            mode=mode,
            allowed_spans=norm_allowed,
            spliced_spans=[],
            line_delta=0,
            preflight_stage1_passed=False,
            preflight_defects=[
                {
                    "subsection_id": (
                        str(repair_targets[0]["subsection_id"])
                        if repair_targets and repair_targets[0].get("subsection_id")
                        else "SCOPE"
                    ),
                    "block_id": "ACI_SPLICE",
                    "line_start": norm_allowed[0][0],
                    "line_end": norm_allowed[-1][1],
                    "engine": "aci-splice",
                    "template_id": "aci.invalid_patch_span",
                    "severity": "critical",
                    "defect_probability": 1.0,
                    "confidence": 1.0,
                    "prescription": (
                        f"Patch splice rejected ({patch_err}); ensure every patch has non-overlapping "
                        f"1-indexed `line_start <= line_end` strictly inside allowed spans {norm_allowed}."
                    ),
                }
            ],
            rejection_reason=patch_err,
            target_sha256_before=sha_before,
            target_sha256_after=sha_after_cli,
            used_legacy_direct_edit=False,
            effective_effort=eff_effort,
        )

    if new_text == orig_text:
        return SpanRepairOutcome(
            cli_result=res,
            applied=False,
            mode=mode,
            allowed_spans=norm_allowed,
            spliced_spans=post_spans,
            line_delta=0,
            preflight_stage1_passed=True,
            preflight_defects=[],
            rejection_reason="noop_patch_identical_to_original",
            target_sha256_before=sha_before,
            target_sha256_after=sha_after_cli,
            used_legacy_direct_edit=False,
            effective_effort=eff_effort,
        )

    distinct_sids = {str(rt["subsection_id"]) for rt in repair_targets if rt.get("subsection_id")}
    active_sid: str | None = None
    if len(distinct_sids) == 1:
        active_sid = next(iter(distinct_sids))
    elif not distinct_sids:
        scope_sids = [str(s) for s in (scope_info.get("subsection_ids") or []) if s]
        if len(scope_sids) == 1:
            active_sid = scope_sids[0]

    s1_ok, s1_defects, s1_reason = _run_stage1_preflight_on_candidate(
        config,
        candidate_text=new_text,
        spliced_spans=post_spans,
        subsection_id=active_sid,
        scratch_dir=eff_log_dir,
        step_name=step_name,
        attempt=attempt,
        repo_root=repo_path,
        explicit_lexicon=scope_info.get("lexicon"),
    )
    if not s1_ok:
        return SpanRepairOutcome(
            cli_result=res,
            applied=False,
            mode=mode,
            allowed_spans=norm_allowed,
            spliced_spans=post_spans,
            line_delta=0,
            preflight_stage1_passed=False,
            preflight_defects=s1_defects,
            rejection_reason=s1_reason or "stage1_preflight_failed",
            target_sha256_before=sha_before,
            target_sha256_after=sha_after_cli,
            used_legacy_direct_edit=False,
            effective_effort=eff_effort,
        )

    with write_guard():
        if not _atomic_write_target(target_path, new_text, expected_sha256=sha_before):
            return SpanRepairOutcome(
                cli_result=res, applied=False, mode=mode, allowed_spans=norm_allowed,
                spliced_spans=[], line_delta=0, preflight_stage1_passed=True, preflight_defects=[],
                rejection_reason="target_changed_during_repair", target_sha256_before=sha_before,
                target_sha256_after=(sha256_file(target_path)
                                     if not target_path.is_symlink() and target_path.is_file() else "UNAVAILABLE"),
                effective_effort=eff_effort,
            )
        sha_after = sha256_file(target_path)
    return SpanRepairOutcome(
        cli_result=res,
        applied=True,
        mode=mode,
        allowed_spans=norm_allowed,
        spliced_spans=post_spans,
        line_delta=line_delta,
        preflight_stage1_passed=True,
        preflight_defects=[],
        rejection_reason=None,
        target_sha256_before=sha_before,
        target_sha256_after=sha_after,
        used_legacy_direct_edit=False,
        effective_effort=eff_effort,
    )


__all__ = [
    "LATEX_BACKSLASH_HINTS",
    "LATEX_MATH_IDENT_HINTS",
    "SPAN_PATCH_SCHEMA_PATH",
    "SpanRepairOutcome",
    "apply_patches_in_memory",
    "build_aci_repair_prompt",
    "execute_span_repair_aci",
    "find_latex_macros_in_math",
]
