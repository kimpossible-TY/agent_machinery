"""Pure, zero-I/O state-transition reducer and two-tier repair classifier for math-runner.

Follows a Temporal / Pydantic-Graph style pure reducer boundary combined with an Aider-style
two-tier repair routing policy:
- ``"expand_structure"`` -> ``ARCHITECT_REWRITE`` for structural/density compression defects
  (``S_exposition_density``, ``B_logical_granularity``, ``B_unstructured_multi_check``,
  ``P_missing_justification``, ``P_transition_motivation``, ``tail_collapse_warning``,
  quantitative compression failures, and local block defect concentration failures).
- ``"patch_local"`` -> ``SCOPED_FIX_LOOP`` for Stage 1 ``typst-lint`` syntax/title rules and
  localized block/paragraph/equation/reference defects.

Every function and dataclass in this module is 100% deterministic and performs zero file,
SQLite, or subprocess I/O.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import difflib
from typing import Any, Literal

from .typst_scope import (
    IDENT_RE,
    EnclosingBlockSpan,
    SubsectionSpan,
    _LineIndex,
    _find_matching_delim,
    _parse_macro,
    _skip_block_comment,
    _skip_line_comment,
    _skip_math,
    _skip_raw_block,
    _skip_string,
    extract_structure,
)

RepairTier = Literal["expand_structure", "patch_local"]
GatePhase = Literal["recheck", "single", "subsection", "document", "stage1_batch"]

REPAIR_TIER_TO_STATE: dict[RepairTier, str] = {
    "expand_structure": "ARCHITECT_REWRITE",
    "patch_local": "SCOPED_FIX_LOOP",
}

STATE_TO_REPAIR_TIER: dict[str, RepairTier] = {
    "ARCHITECT_REWRITE": "expand_structure",
    "SCOPED_FIX_LOOP": "patch_local",
}

STRUCTURAL_EXPANSION_TEMPLATES: frozenset[str] = frozenset({
    "S_exposition_density",
    "B_logical_granularity",
    "B_unstructured_multi_check",
    "B_proof_arc_coherence",
    "B_definition_rationale",
    "L_formulaic_purpose_staccato",
    "P_missing_justification",
    "P_transition_motivation",
    "tail_collapse_warning",
    "quantitative_compression",
    "S_tail_collapse",
    "S_quantitative_compression",
})


@dataclass(frozen=True)
class TransitionDecision:
    """Immutable pure control-flow decision produced by ``reduce_gate_outcome`` / ``reduce_repair_outcome``."""

    next_state: str
    reason: str
    repair_tier: RepairTier | None = None
    target_subsection: str | None = None
    reset_recheck_window: bool = False
    pending_recheck_lines: tuple[int, int] | None = None
    recheck_subsection: str | None = None
    increment_retry_count: bool = False
    increment_stage1_retry: bool = False
    increment_semantic_retry: bool = False
    mark_semantic_ran: bool = False
    mark_subsection_completed: str | None = None
    use_preflight_feedback: bool = False
    pause_reason: str | None = None
    resume_after: int | None = None


def _metrics_indicate_quantitative_compression(metrics: dict[str, Any]) -> bool:
    if bool(metrics.get("is_quantitatively_compressed")):
        return True
    thm = float(metrics.get("theorem_block_count", 0.0))
    prf = float(metrics.get("proof_count", 0.0))
    prose_per_thm = float(metrics.get("prose_per_theorem", 999.0))
    lines_per_prf = float(metrics.get("lines_per_proof", 999.0))
    exp_density = float(metrics.get("exposition_density", 999.0))
    if thm < 2.0 or prf < 1.0 or prose_per_thm >= 7.0:
        return False
    if prf >= 2.0:
        return lines_per_prf < 18.0 and exp_density < 16.0
    return lines_per_prf < 12.0 and exp_density < 14.0


def _result_has_structural_compression_signal(
    result_obj: dict[str, Any] | None,
    *,
    subsection_id: str | None = None,
) -> bool:
    if not isinstance(result_obj, dict):
        return False

    candidates: list[dict[str, Any]] = [result_obj]
    raw = result_obj.get("raw")
    if isinstance(raw, dict):
        candidates.append(raw)
    stages = result_obj.get("stages")
    if isinstance(stages, dict):
        for stage_key in ("section_check", "reader_check"):
            stage_obj = stages.get(stage_key)
            if isinstance(stage_obj, dict):
                candidates.append(stage_obj)
                stage_raw = stage_obj.get("raw")
                if isinstance(stage_raw, dict):
                    candidates.append(stage_raw)

    eff_sid = subsection_id or (
        str(result_obj["subsection_id"]) if result_obj.get("subsection_id") else None
    )

    for obj in candidates:
        if (
            bool(obj.get("tail_collapse_warning"))
            or bool(obj.get("is_quantitatively_compressed"))
            or obj.get("local_block_concentration_passed") is False
        ):
            return True
        verdict = obj.get("gate_verdict")
        if isinstance(verdict, dict):
            scoped_v = verdict.get("scoped")
            if isinstance(scoped_v, dict):
                if scoped_v.get("quantitative_density_passed") is False:
                    return True
                if "local_block_concentration_passed" in scoped_v:
                    if scoped_v.get("local_block_concentration_passed") is False:
                        return True
                elif verdict.get("local_block_concentration_passed") is False:
                    return True
            elif verdict.get("local_block_concentration_passed") is False:
                return True
            if verdict.get("quantitative_density_passed") is False:
                return True
        qsig = obj.get("quantitative_signals")
        if isinstance(qsig, dict):
            if bool(qsig.get("tail_collapse_warning")):
                return True
            sub_metrics = qsig.get("subsection_metrics")
            if isinstance(sub_metrics, dict):
                if eff_sid and isinstance(sub_metrics.get(eff_sid), dict):
                    if _metrics_indicate_quantitative_compression(sub_metrics[eff_sid]):
                        return True
                elif eff_sid is None:
                    if any(
                        isinstance(m, dict) and _metrics_indicate_quantitative_compression(m)
                        for m in sub_metrics.values()
                    ):
                        return True
    return False


MECHANICAL_PATCH_LOCAL_ENGINES: frozenset[str] = frozenset({
    "typst-lint",
    "typst-compile",
    "math-lexicon",
})


def _is_subsection_level_block_id(bid: str, sid: str) -> bool:
    if not bid or bid in ("DOC", "FILE", "STAGE1_BATCH", sid):
        return True
    if bid.startswith("S") and bid[1:].isdigit():
        return True
    return False


def _defects_have_local_block_concentration(
    defects: list[dict[str, Any]],
    *,
    min_distinct: int = 3,
) -> bool:
    """Return True if ``>= min_distinct`` distinct non-Stage-1 defects hit the same block/paragraph window."""
    by_block: dict[tuple[str, str], set[str]] = {}
    positioned: list[tuple[str, str, int, int, set[str]]] = []

    for d in defects or []:
        if not isinstance(d, dict):
            continue
        eng = str(d.get("engine") or "")
        if eng in MECHANICAL_PATCH_LOCAL_ENGINES:
            continue
        engines = d.get("engines")
        if isinstance(engines, (list, tuple, set)) and MECHANICAL_PATCH_LOCAL_ENGINES.intersection(engines):
            continue

        tids: set[str] = set()
        t_single = str(d.get("template_id") or "").strip()
        if t_single and not t_single.startswith("typst."):
            tids.add(t_single)
        t_list = d.get("template_ids")
        if isinstance(t_list, (list, tuple, set)):
            for t in t_list:
                ts = str(t or "").strip()
                if ts and not ts.startswith("typst."):
                    tids.add(ts)
        if not tids:
            continue

        sid = str(d.get("subsection_id") or "")
        bid = str(d.get("block_id") or "").strip()
        parent_pid = str(d.get("parent_paragraph_id") or "").strip()

        if not _is_subsection_level_block_id(bid, sid):
            by_block.setdefault((sid, bid), set()).update(tids)
        if parent_pid and not _is_subsection_level_block_id(parent_pid, sid):
            by_block.setdefault((sid, parent_pid), set()).update(tids)

        ls_raw = d.get("line_start")
        le_raw = d.get("line_end", ls_raw)
        if (
            isinstance(ls_raw, int)
            and not isinstance(ls_raw, bool)
            and isinstance(le_raw, int)
            and not isinstance(le_raw, bool)
        ):
            ls = min(ls_raw, le_raw)
            le = max(ls_raw, le_raw)
            if ls >= 1:
                positioned.append((sid, bid, ls, le, tids))

    if any(len(tset) >= min_distinct for tset in by_block.values()):
        return True

    for sid, bid, ls, le, _tids in positioned:
        if _is_subsection_level_block_id(bid, sid):
            continue
        window_tids: set[str] = set()
        for o_sid, _o_bid, o_ls, o_le, o_tids in positioned:
            if o_sid != sid:
                continue
            if ls <= o_ls and o_le <= le:
                window_tids.update(o_tids)
        if len(window_tids) >= min_distinct:
            return True

    return False


def classify_repair_tier(
    defects: list[dict[str, Any]],
    *,
    subsection_result: dict[str, Any] | None = None,
    document_result: dict[str, Any] | None = None,
) -> RepairTier:
    """Classify active gate defects into ``"expand_structure"`` vs ``"patch_local"``.

    1. Mechanical Stage 1 ``typst-lint`` findings and Stage 4 ``typst-compile`` errors
       (``typst.compile_error``) ALWAYS route to ``"patch_local"`` first so syntax, block-title,
       and compiler errors are repaired fast before any structural rewrite.
    2. Otherwise, any structural/density defect in ``STRUCTURAL_EXPANSION_TEMPLATES``, an
       explicit quantitative compression / ``tail_collapse_warning`` / ``local_block_concentration_passed == False``
       verdict, or ``>= 3`` distinct non-Stage-1 defects concentrated on the same block/paragraph
       window routes to ``"expand_structure"`` (``ARCHITECT_REWRITE``).
    3. All other localized mathematical or reader-flow defects route to ``"patch_local"``
       (``SCOPED_FIX_LOOP``).
    """
    for d in defects or []:
        if d.get("engine") in MECHANICAL_PATCH_LOCAL_ENGINES:
            return "patch_local"
        tid_str = str(d.get("template_id") or "")
        if tid_str.startswith(("typst.", "L_")) and tid_str not in STRUCTURAL_EXPANSION_TEMPLATES:
            return "patch_local"
        engines = d.get("engines")
        if isinstance(engines, (list, tuple, set)) and MECHANICAL_PATCH_LOCAL_ENGINES.intersection(engines):
            return "patch_local"
        tids = d.get("template_ids")
        if isinstance(tids, (list, tuple, set)) and any(
            str(t).startswith(("typst.", "L_")) and str(t) not in STRUCTURAL_EXPANSION_TEMPLATES
            for t in tids
        ):
            return "patch_local"

    if isinstance(document_result, dict) and document_result.get("compile_error"):
        return "patch_local"

    for d in defects or []:
        tid = str(d.get("template_id") or "")
        if tid in STRUCTURAL_EXPANSION_TEMPLATES:
            return "expand_structure"
        tids = d.get("template_ids")
        if isinstance(tids, (list, tuple, set)) and any(str(t) in STRUCTURAL_EXPANSION_TEMPLATES for t in tids):
            return "expand_structure"

    if _defects_have_local_block_concentration(defects or []):
        return "expand_structure"

    inferred_sid: str | None = None
    for d in defects or []:
        s = d.get("subsection_id")
        if isinstance(s, str) and s not in ("", "DOC", "FILE", "STAGE1_BATCH"):
            inferred_sid = s
            break

    if _result_has_structural_compression_signal(subsection_result, subsection_id=inferred_sid):
        return "expand_structure"
    if _result_has_structural_compression_signal(document_result, subsection_id=inferred_sid):
        return "expand_structure"

    return "patch_local"


@dataclass(frozen=True)
class _BalancedAtom:
    kind: str  # "math" | "macro_paren" | "macro_body" | "bracket" | "paren"
    name: str | None
    line_start: int
    line_end: int


def _extract_balanced_atoms(text: str) -> list[_BalancedAtom]:
    """Scan Typst source for balanced math ``$...$``, ``#macro(...)``, and ``[...]`` spans."""
    li = _LineIndex(text)
    atoms: list[_BalancedAtom] = []

    def walk(start: int, end: int) -> None:
        i = start
        while i < end:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if text[i : i + 2] == "//":
                i = _skip_line_comment(text, i)
                continue
            if text[i : i + 2] == "/*":
                i = _skip_block_comment(text, i)
                continue
            if ch == '"':
                i = _skip_string(text, i)
                continue
            if ch == "`":
                i = _skip_raw_block(text, i)
                continue
            if ch == "$":
                close_m = _skip_math(text, i, end)
                atoms.append(
                    _BalancedAtom(
                        kind="math",
                        name=None,
                        line_start=li.offset_to_line(i),
                        line_end=li.offset_to_line(close_m),
                    )
                )
                i = close_m + 1
                continue
            if ch == "#":
                parsed = _parse_macro(text, i, end)
                if parsed is not None:
                    name, paren_span, content_span, after_pos = parsed
                    if name == "local-tag-scope" and paren_span is not None:
                        arrow = text.find("=>", paren_span[0] + 1, paren_span[1])
                        if arrow != -1:
                            b_open = text.find("[", arrow + 2, paren_span[1])
                            if b_open != -1:
                                b_close = _find_matching_delim(
                                    text, b_open, "[", "]", mode="content", limit=paren_span[1]
                                )
                                walk(b_open + 1, b_close)
                                i = after_pos
                                continue
                    if paren_span is not None:
                        atoms.append(
                            _BalancedAtom(
                                kind="macro_paren",
                                name=name,
                                line_start=li.offset_to_line(i),
                                line_end=li.offset_to_line(paren_span[1]),
                            )
                        )
                    if content_span is not None:
                        end_off = content_span[1]
                        atoms.append(
                            _BalancedAtom(
                                kind="macro_body",
                                name=name,
                                line_start=li.offset_to_line(i),
                                line_end=li.offset_to_line(end_off),
                            )
                        )
                        walk(content_span[0] + 1, content_span[1])
                    i = after_pos
                    continue
                m = IDENT_RE.match(text, i + 1, end)
                i = m.end() if m else i + 1
                continue
            if ch == "[":
                close_b = _find_matching_delim(text, i, "[", "]", mode="content", limit=end)
                atoms.append(
                    _BalancedAtom(
                        kind="bracket",
                        name=None,
                        line_start=li.offset_to_line(i),
                        line_end=li.offset_to_line(close_b),
                    )
                )
                walk(i + 1, close_b)
                i = close_b + 1
                continue
            if ch == "(":
                close_p = _find_matching_delim(text, i, "(", ")", mode="code", limit=end)
                atoms.append(
                    _BalancedAtom(
                        kind="paren",
                        name=None,
                        line_start=li.offset_to_line(i),
                        line_end=li.offset_to_line(close_p),
                    )
                )
                i = close_p + 1
                continue
            i += 1

    walk(0, len(text))
    return atoms


def _line_net_delimiters(line: str) -> tuple[int, int]:
    """Return ``(net_open_minus_close, min_prefix_balance)`` ignoring line comments and strings."""
    bal = 0
    min_bal = 0
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if line[i : i + 2] == "//":
            break
        if ch == '"':
            i = _skip_string(line, i)
            continue
        if ch in ("(", "["):
            bal += 1
        elif ch in (")", "]"):
            bal -= 1
            if bal < min_bal:
                min_bal = bal
        i += 1
    return bal, min_bal


def _trim_outer_wrapper_bounds(lines: list[str], lo: int, hi: int) -> tuple[int, int]:
    """Exclude outer file-level wrapper lines (such as trailing ``])`` of ``#local-tag-scope``)."""
    total = max(1, len(lines))
    lo = max(1, min(lo, total))
    hi = max(lo, min(hi, total))

    while lo < hi:
        stripped = lines[lo - 1].strip()
        if stripped.startswith(("#import ", "#include ", "#local-tag-scope(")):
            lo += 1
        else:
            break

    # Compute net delimiter balance across [lo, hi]; if trailing wrapper-closer lines make
    # balance negative (meaning their opener lies strictly before `lo`), step `hi` back.
    while hi > lo:
        tail = lines[hi - 1].strip()
        if not tail:
            hi -= 1
            continue
        if all(ch in "]) \t" for ch in tail):
            total_bal = 0
            for ln_idx in range(lo - 1, hi):
                net, _ = _line_net_delimiters(lines[ln_idx])
                total_bal += net
            if total_bal < 0:
                hi -= 1
                continue
        break
    return lo, hi


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted((min(a, b), max(a, b)) for a, b in spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def _balance_patch_window(
    w_lo: int,
    w_hi: int,
    *,
    t_start: int,
    t_end: int,
    bound_lo: int,
    bound_hi: int,
    blocks: list[EnclosingBlockSpan],
    atoms: list[_BalancedAtom],
) -> tuple[int, int]:
    """Adjust a local padded window ``[w_lo, w_hi]`` so it never slices macros or math mid-flight."""
    lo = max(bound_lo, min(w_lo, t_start))
    hi = min(bound_hi, max(w_hi, t_end))

    # 1. Respect enclosing theorem statement vs proof container boundaries so padding `+-3`
    #    around an interior proof paragraph doesn't accidentally grab `#proof[` or prior `]`.
    for blk in blocks:
        if blk.proof_line_start is not None and blk.proof_line_end is not None:
            if blk.proof_line_start < t_start and t_end < blk.proof_line_end:
                lo = max(lo, blk.proof_line_start + 1)
                hi = min(hi, blk.proof_line_end - 1)
            elif (
                t_start <= blk.proof_line_start <= t_end
                or t_start <= blk.proof_line_end <= t_end
            ):
                lo = min(lo, max(bound_lo, blk.proof_line_start))
                hi = max(hi, min(bound_hi, blk.proof_line_end))
        if blk.statement_line_start < blk.statement_line_end:
            if blk.statement_line_start < t_start and t_end < blk.statement_line_end:
                lo = max(lo, blk.statement_line_start + 1)
                hi = min(hi, blk.statement_line_end - 1)
            elif (
                t_start <= blk.statement_line_start <= t_end
                or t_start <= blk.statement_line_end <= t_end
            ):
                lo = min(lo, max(bound_lo, blk.statement_line_start))
                hi = max(hi, min(bound_hi, blk.statement_line_end))

    # 2. Expand across any straddled display `$...$`, `#macro(...)` header, or small inline/inner
    #    content macro `[...]` within `[bound_lo, bound_hi]` until stable.
    CONTAINER_NAMES = frozenset({
        "proof",
        "theorem",
        "proposition",
        "lemma",
        "definition",
        "note",
        "local-tag-scope",
        "block",
    })
    # Trim incidental padding once, before expanding required syntax. Two
    # blocks can share a line ("] #align(left)["): balancing the second then
    # needs the first block's closing line. Never trim it back off mid-loop.
    for atom in atoms:
        if atom.kind == "macro_body" and atom.name in CONTAINER_NAMES:
            if atom.line_start < lo <= atom.line_end < t_start:
                lo = atom.line_end + 1
            if t_end < atom.line_start <= hi < atom.line_end:
                hi = atom.line_start - 1

    changed = True
    while changed:
        changed = False
        for atom in atoms:
            if atom.line_end < lo or atom.line_start > hi:
                continue
            if atom.line_start >= lo and atom.line_end <= hi:
                continue
            # If `[lo, hi]` lies strictly inside a large container body, do not force the whole container
            if atom.line_start < lo and hi < atom.line_end:
                if atom.kind in ("macro_body", "bracket") and (
                    atom.name in CONTAINER_NAMES or (atom.line_end - atom.line_start) > 12
                ):
                    continue
            new_lo = max(bound_lo, min(lo, atom.line_start))
            new_hi = min(bound_hi, max(hi, atom.line_end))
            if new_lo != lo or new_hi != hi:
                lo, hi = new_lo, new_hi
                changed = True

    lo = max(1, min(lo, t_start))
    hi = max(lo, hi, t_end)
    return (lo, hi)


def _target_is_subsection_wide(rt: dict[str, Any], sub: SubsectionSpan) -> bool:
    bid = str(rt.get("block_id") or "")
    if bid == sub.subsection_id or (bid.startswith("S") and bid[1:].isdigit()):
        return True
    tids = list(rt.get("template_ids") or [])
    if rt.get("template_id"):
        tids.append(str(rt["template_id"]))
    if any(
        t in ("S_exposition_density", "tail_collapse_warning", "quantitative_compression", "S_tail_collapse")
        or t.startswith("S_")
        for t in tids
    ):
        return True
    return False


def _targets_touch_span(targets: list[dict[str, Any]], lo: int, hi: int) -> bool:
    for rt in targets:
        rt_ls = int(rt.get("line_start", lo))
        rt_le = int(rt.get("line_end", rt_ls))
        if rt_ls <= hi and lo <= rt_le:
            return True
    return False


def compute_allowed_aci_spans(
    text: str,
    *,
    repair_tier: str,
    subsection_id: str | None,
    scope_lines: tuple[int, int] | None,
    repair_targets: list[dict[str, Any]],
) -> list[tuple[int, int]]:
    """Compute sorted, non-overlapping 1-indexed ``(line_start, line_end)`` ACI edit spans.

    - ``"expand_structure"``: returns full enclosing ``#proposition``/``#theorem``+``#proof`` span(s)
      or full subsection ``[sub_ls, sub_le]`` (intersected with ``scope_lines`` when narrower than the
      subsection, while expanding across any overlapping ``#proof[...]`` or statement block so a
      partial proof is never sliced mid-macro).
    - ``"patch_local"``: returns merged padded windows ``[max(bound_lo, t_start - 3), min(bound_hi, t_end + 3)]``
      around ``repair_targets``, adjusted to preserve Typst macro and math delimiter balance.
    """
    lines = text.splitlines()
    if not lines:
        return [(1, 1)]
    total_lines = len(lines)
    subsections, blocks = extract_structure(text)
    subs_by_id: dict[str, SubsectionSpan] = {s.subsection_id: s for s in subsections}

    if repair_tier == "expand_structure":
        target_sids: list[str] = []
        if subsection_id and subsection_id in subs_by_id:
            target_sids = [subsection_id]
        else:
            for rt in repair_targets or []:
                s = rt.get("subsection_id")
                if isinstance(s, str) and s in subs_by_id and s not in target_sids:
                    target_sids.append(s)
            if not target_sids:
                if scope_lines is not None:
                    target_sids = [
                        s.subsection_id
                        for s in subsections
                        if s.line_start <= scope_lines[1] and scope_lines[0] <= s.line_end
                    ]
                if not target_sids:
                    target_sids = [s.subsection_id for s in subsections]

        spans: list[tuple[int, int]] = []
        for sid in target_sids:
            sub = subs_by_id[sid]
            sub_lo, sub_hi = _trim_outer_wrapper_bounds(lines, sub.line_start, sub.line_end)
            sub_targets = [
                rt
                for rt in (repair_targets or [])
                if rt.get("subsection_id") in (sid, None, "DOC", "FILE", "STAGE1_BATCH")
                and int(rt.get("line_start", sub_lo)) <= sub.line_end
                and sub.line_start <= int(rt.get("line_end", sub_hi))
            ]

            if scope_lines is not None and (scope_lines[0] > sub_lo or scope_lines[1] < sub_hi):
                clip_lo = max(sub_lo, scope_lines[0])
                clip_hi = min(sub_hi, scope_lines[1])
                if clip_lo > clip_hi:
                    clip_lo, clip_hi = sub_lo, sub_hi
                else:
                    # Only expand across an enclosing `#proof[...]` or statement block that an
                    # active repair target actually touches. If targets live strictly in post-proof
                    # prose (e.g. `P22` at L201-206 inside `--lines 186:206`), keep the span
                    # strictly clamped within `scope_lines` and step past any untouched straddling
                    # `#proof[...]` closer so already-approved lines before `scope_lines[0]` are
                    # never dragged into the editable span.
                    concrete_targets = [
                        rt for rt in sub_targets if not _target_is_subsection_wide(rt, sub)
                    ]
                    eff_targets = concrete_targets if concrete_targets else sub_targets
                    min_t_ls = (
                        min(int(rt.get("line_start", clip_lo)) for rt in eff_targets)
                        if eff_targets
                        else None
                    )
                    max_t_le = (
                        max(int(rt.get("line_end", rt.get("line_start", clip_hi))) for rt in eff_targets)
                        if eff_targets
                        else None
                    )
                    orig_clip_lo, orig_clip_hi = clip_lo, clip_hi
                    for blk in blocks:
                        if blk.line_end < clip_lo or blk.line_start > clip_hi:
                            continue
                        stmt_touched = (not eff_targets) or _targets_touch_span(
                            eff_targets, blk.statement_line_start, blk.statement_line_end
                        )
                        proof_touched = (
                            blk.proof_line_start is not None
                            and blk.proof_line_end is not None
                            and (
                                (not eff_targets)
                                or _targets_touch_span(eff_targets, blk.proof_line_start, blk.proof_line_end)
                            )
                        )
                        if stmt_touched and blk.statement_line_start <= clip_hi and clip_lo <= blk.statement_line_end:
                            clip_lo = min(clip_lo, max(sub_lo, blk.statement_line_start))
                            clip_hi = max(clip_hi, min(sub_hi, blk.line_end))
                        elif (
                            proof_touched
                            and blk.proof_line_start is not None
                            and blk.proof_line_end is not None
                            and blk.proof_line_start <= clip_hi
                            and clip_lo <= blk.proof_line_end
                        ):
                            clip_lo = min(clip_lo, max(sub_lo, blk.proof_line_start))
                            clip_hi = max(clip_hi, min(sub_hi, blk.proof_line_end))
                        elif eff_targets:
                            if (
                                blk.line_start < clip_lo <= blk.line_end
                                and min_t_ls is not None
                                and blk.line_end < min_t_ls
                            ):
                                clip_lo = max(clip_lo, blk.line_end + 1)
                            if (
                                blk.line_start <= clip_hi < blk.line_end
                                and max_t_le is not None
                                and max_t_le < blk.line_start
                            ):
                                clip_hi = min(clip_hi, blk.line_start - 1)
                    if clip_lo > clip_hi:
                        clip_lo, clip_hi = orig_clip_lo, orig_clip_hi
                clip_lo, clip_hi = _trim_outer_wrapper_bounds(lines, clip_lo, clip_hi)
                spans.append((clip_lo, clip_hi))
                continue

            # Full subsection available: check whether defects are subsection-wide or confined to
            # specific `#theorem`/`#proposition`+`#proof` block(s).
            if not sub_targets or any(_target_is_subsection_wide(rt, sub) for rt in sub_targets):
                spans.append((sub_lo, sub_hi))
                continue

            matched_blocks: list[tuple[int, int]] = []
            unmatched = False
            for rt in sub_targets:
                rt_ls = max(1, min(int(rt.get("line_start", sub_lo)), total_lines))
                rt_le = max(rt_ls, min(int(rt.get("line_end", rt_ls)), total_lines))
                overlapping_blks = [
                    b for b in blocks if b.line_start <= rt_le and rt_ls <= b.line_end
                ]
                if not overlapping_blks:
                    unmatched = True
                    break
                for b in overlapping_blks:
                    b_lo = max(sub_lo, b.line_start)
                    b_hi = min(sub_hi, b.line_end)
                    matched_blocks.append((b_lo, b_hi))

            if unmatched or not matched_blocks:
                spans.append((sub_lo, sub_hi))
            else:
                spans.extend(matched_blocks)

        if not spans:
            fb_lo, fb_hi = _trim_outer_wrapper_bounds(lines, 1, total_lines)
            return [(fb_lo, fb_hi)]
        return _merge_spans(spans)

    # Mode 2: `patch_local`
    atoms = _extract_balanced_atoms(text)
    if not repair_targets:
        if subsection_id and subsection_id in subs_by_id:
            s = subs_by_id[subsection_id]
            lo, hi = _trim_outer_wrapper_bounds(lines, s.line_start, s.line_end)
            if scope_lines is not None:
                c_lo, c_hi = max(lo, scope_lines[0]), min(hi, scope_lines[1])
                if c_lo <= c_hi:
                    return [(c_lo, c_hi)]
            return [(lo, hi)]
        if scope_lines is not None:
            lo = max(1, min(scope_lines[0], total_lines))
            hi = max(lo, min(scope_lines[1], total_lines))
            return [_trim_outer_wrapper_bounds(lines, lo, hi)]
        return [_trim_outer_wrapper_bounds(lines, 1, total_lines)]

    local_windows: list[tuple[int, int]] = []
    for rt in repair_targets:
        t_start = max(1, min(int(rt.get("line_start", 1)), total_lines))
        t_end = max(t_start, min(int(rt.get("line_end", t_start)), total_lines))
        rt_sid = rt.get("subsection_id") or (
            subsection_id if subsection_id not in ("DOC", "STAGE1_BATCH", "FILE") else None
        )
        sub = subs_by_id.get(str(rt_sid)) if rt_sid else None
        if sub is None:
            sub = next(
                (s for s in subsections if s.line_start <= t_end and t_start <= s.line_end),
                None,
            )

        if sub is not None:
            sub_lo, sub_hi = _trim_outer_wrapper_bounds(lines, sub.line_start, sub.line_end)
            bound_lo = min(t_start, sub_lo)
            bound_hi = max(t_end, sub_hi)
        else:
            file_lo, file_hi = _trim_outer_wrapper_bounds(lines, 1, total_lines)
            bound_lo = min(t_start, file_lo)
            bound_hi = max(t_end, file_hi)

        if (
            scope_lines is not None
            and subsection_id not in ("DOC", "STAGE1_BATCH")
            and t_start >= scope_lines[0]
            and t_end <= scope_lines[1]
        ):
            bound_lo = max(bound_lo, scope_lines[0])
            bound_hi = min(bound_hi, scope_lines[1])
            bound_lo, bound_hi = _trim_outer_wrapper_bounds(lines, bound_lo, bound_hi)
            bound_lo = min(bound_lo, t_start)
            bound_hi = max(bound_hi, t_end)

        tids = list(rt.get("template_ids") or [])
        if rt.get("template_id"):
            tids.append(str(rt["template_id"]))
        pad = 8 if "typst.parse_error" in tids else 3

        raw_lo = max(bound_lo, t_start - pad)
        raw_hi = min(bound_hi, t_end + pad)
        if "typst.parse_error" in tids:
            local_windows.append((raw_lo, raw_hi))
        else:
            win = _balance_patch_window(
                raw_lo,
                raw_hi,
                t_start=t_start,
                t_end=t_end,
                bound_lo=bound_lo,
                bound_hi=bound_hi,
                blocks=blocks,
                atoms=atoms,
            )
            local_windows.append(win)

    return _merge_spans(local_windows)


def reduce_gate_outcome(
    *,
    passed: bool,
    gate_phase: GatePhase = "subsection",
    failed_stage: str | None = None,
    semantic_skipped: bool = False,
    defects: list[dict[str, Any]] | None = None,
    subsection_id: str | None = None,
    scope_mode: str = "subsection",
    document_stage: bool = False,
    remaining_pending_subsections: int = 0,
    stage1_retries_used: int = 0,
    semantic_retries_used: int = 0,
    semantic_already_ran: bool = False,
    max_retries: int = 2,
    subsection_result: dict[str, Any] | None = None,
    document_result: dict[str, Any] | None = None,
) -> TransitionDecision:
    """Pure transition reducer for ``GATING`` outcomes across recheck, subsection, and document stages."""
    eff_defects = list(defects or [])
    if failed_stage in ("typst-lint", "math-lexicon"):
        semantic_skipped = True

    if passed:
        if gate_phase == "stage1_batch":
            return TransitionDecision(
                next_state="GATING",
                reason="stage1_batch_preflight_passed",
                reset_recheck_window=True,
            )
        if gate_phase == "recheck":
            return TransitionDecision(
                next_state="GATING",
                reason=f"scoped_lines_recheck_passed_{subsection_id or 'scope'}",
                reset_recheck_window=True,
            )
        if gate_phase == "single":
            return TransitionDecision(
                next_state="DONE",
                reason="gate_passed",
                reset_recheck_window=True,
                mark_subsection_completed=subsection_id,
            )
        if gate_phase == "subsection":
            if remaining_pending_subsections <= 0 and not document_stage:
                return TransitionDecision(
                    next_state="DONE",
                    reason="gate_passed",
                    reset_recheck_window=True,
                    mark_subsection_completed=subsection_id,
                )
            return TransitionDecision(
                next_state="GATING",
                reason=f"subsection_{subsection_id}_passed_checkpoint",
                reset_recheck_window=True,
                mark_subsection_completed=subsection_id,
            )
        return TransitionDecision(
            next_state="DONE",
            reason="section_and_document_gate_passed",
            reset_recheck_window=True,
        )

    # Gate failed: evaluate separate Stage-1 pre-semantic vs semantic retry budgets
    mark_sem = not semantic_skipped
    use_stage1_budget = semantic_skipped and not semantic_already_ran
    if use_stage1_budget:
        budget_exhausted = stage1_retries_used >= max_retries
        inc_s1 = not budget_exhausted
        inc_sem = False
    else:
        budget_exhausted = semantic_retries_used >= max_retries
        inc_s1 = False
        inc_sem = not budget_exhausted

    if budget_exhausted:
        if gate_phase == "stage1_batch":
            exhaust_reason = "stage1_batch_max_retries_exhausted"
            exhaust_target: str | None = "STAGE1_BATCH"
        elif gate_phase == "document":
            exhaust_reason = "document_check_max_retries_exhausted"
            exhaust_target = "DOC"
        elif gate_phase == "subsection" or (gate_phase == "recheck" and scope_mode == "section"):
            exhaust_reason = f"subsection_{subsection_id}_max_retries_exhausted"
            exhaust_target = subsection_id
        else:
            exhaust_reason = "gate_failed_max_retries_exhausted"
            exhaust_target = subsection_id
        return TransitionDecision(
            next_state="BLOCKED",
            reason=exhaust_reason,
            target_subsection=exhaust_target,
            reset_recheck_window=True,
            mark_semantic_ran=mark_sem,
        )

    tier = classify_repair_tier(
        eff_defects,
        subsection_result=subsection_result,
        document_result=document_result,
    )
    next_state = REPAIR_TIER_TO_STATE[tier]
    if gate_phase == "stage1_batch":
        target_sub: str | None = "STAGE1_BATCH"
    elif gate_phase == "document":
        target_sub = "DOC"
    else:
        target_sub = subsection_id
    stage_label = failed_stage or ("document-check" if gate_phase == "document" else "verification")

    if gate_phase == "stage1_batch":
        fail_reason = f"stage1_batch_failed_{stage_label}"
    elif gate_phase == "recheck":
        fail_reason = f"scoped_lines_recheck_failed_{subsection_id}"
    elif gate_phase == "single":
        fail_reason = f"gate_failed_{stage_label}"
    elif gate_phase == "subsection":
        fail_reason = f"subsection_{subsection_id}_failed_{stage_label}"
    else:
        fail_reason = f"document_gate_failed_{stage_label}"

    return TransitionDecision(
        next_state=next_state,
        reason=fail_reason,
        repair_tier=tier,
        target_subsection=target_sub,
        reset_recheck_window=True,
        increment_retry_count=True,
        increment_stage1_retry=inc_s1,
        increment_semantic_retry=inc_sem,
        mark_semantic_ran=mark_sem,
    )


def reduce_repair_outcome(
    *,
    current_state: Literal["ARCHITECT_REWRITE", "SCOPED_FIX_LOOP"],
    cli_status: str,
    boundary_violated: bool = False,
    applied: bool = True,
    preflight_stage1_passed: bool = True,
    rejection_reason: str | None = None,
    used_legacy_direct_edit: bool = False,
    has_fallback_candidate: bool = False,
    profile_id: str | None = None,
    error_detail: str | None = None,
    resume_after: int | None = None,
    preflight_retries_used: int = 0,
    max_preflight_retries: int = 2,
    scope_mode: str = "subsection",
    step_subsection: str | None = None,
    prev_semantic_skipped: bool = False,
    repair_targets: list[dict[str, Any]] | None = None,
    new_total_lines: int = 1,
    line_delta: int = 0,
) -> TransitionDecision:
    """Pure transition reducer for ``ARCHITECT_REWRITE`` and ``SCOPED_FIX_LOOP`` repair steps.

    Hard invariant: a repair state NEVER transitions directly to ``DONE``; successful repairs
    always route to ``GATING`` with ``verified_gate_sha256`` cleared.
    """
    current_tier = STATE_TO_REPAIR_TIER[current_state]

    if rejection_reason == "target_changed_during_repair":
        return TransitionDecision(next_state="BLOCKED", reason=rejection_reason, reset_recheck_window=True)

    if boundary_violated:
        return TransitionDecision(
            next_state="BLOCKED",
            reason="write_boundary_violation",
            reset_recheck_window=True,
        )

    if cli_status == "quota_429" or (cli_status == "auth_error" and not has_fallback_candidate and resume_after is not None):
        if has_fallback_candidate:
            return TransitionDecision(
                next_state=current_state,
                reason=f"quota_429_fallback_from_{profile_id or 'candidate'}",
                repair_tier=current_tier,
                target_subsection=step_subsection,
            )
        if resume_after is None:
            return TransitionDecision(next_state="BLOCKED", reason="no_eligible_candidate", reset_recheck_window=True)
        return TransitionDecision(
            next_state="PAUSED_QUOTA",
            reason="quota_429_all_candidates_exhausted" if cli_status == "quota_429" else "quota_exhausted_after_auth_error",
            repair_tier=current_tier,
            target_subsection=step_subsection,
            pause_reason="quota_exhausted",
            resume_after=resume_after,
        )

    if cli_status == "auth_error":
        if has_fallback_candidate:
            return TransitionDecision(
                next_state=current_state,
                reason=f"auth_error_fallback_from_{profile_id or 'candidate'}",
                repair_tier=current_tier,
                target_subsection=step_subsection,
            )
        return TransitionDecision(
            next_state="BLOCKED",
            reason="all_candidates_auth_error",
            reset_recheck_window=True,
        )

    if cli_status == "needs_input":
        return TransitionDecision(
            next_state="PAUSED_APPROVAL",
            reason="worker_needs_input",
            repair_tier=current_tier,
            target_subsection=step_subsection,
            pause_reason="needs_input",
        )

    if cli_status != "ok":
        return TransitionDecision(
            next_state="BLOCKED",
            reason=error_detail or cli_status,
            reset_recheck_window=True,
        )

    # In-memory ACI Stage-1 preflight or span-bounds rejection: target file on disk is untouched!
    preflight_or_patch_rejected = (not preflight_stage1_passed) or (
        not used_legacy_direct_edit and not applied and rejection_reason is not None
    )
    if preflight_or_patch_rejected:
        detail = rejection_reason or "stage1_preflight_failed"
        if preflight_retries_used < max_preflight_retries:
            return TransitionDecision(
                next_state=current_state,
                reason=(
                    "aci_preflight_stage1_retry"
                    if not preflight_stage1_passed
                    else f"aci_patch_rejected_retry:{detail}"
                ),
                repair_tier=current_tier,
                target_subsection=step_subsection,
                use_preflight_feedback=True,
            )
        return TransitionDecision(
            next_state="BLOCKED",
            reason=f"aci_preflight_retries_exhausted:{detail}",
            reset_recheck_window=True,
        )

    if current_state == "ARCHITECT_REWRITE":
        return TransitionDecision(
            next_state="GATING",
            reason="architect_rewrite_completed_pending_gate",
            repair_tier=current_tier,
            target_subsection=step_subsection,
            reset_recheck_window=True,
            pending_recheck_lines=None,
        )

    # `SCOPED_FIX_LOOP`: schedule narrow `--lines` recheck ONLY after a semantic subsection/section fix
    recheck_lines: tuple[int, int] | None = None
    recheck_sid: str | None = None
    if (
        not prev_semantic_skipped
        and step_subsection not in (None, "DOC", "STAGE1_BATCH")
        and scope_mode in ("subsection", "section")
        and repair_targets
    ):
        sub_targets = [
            rt for rt in repair_targets if rt.get("subsection_id") not in (None, "DOC", "FILE")
        ]
        if sub_targets:
            sid = str(sub_targets[0]["subsection_id"])
            min_ls = min(int(rt["line_start"]) for rt in sub_targets if rt.get("subsection_id") == sid)
            max_le = max(int(rt["line_end"]) for rt in sub_targets if rt.get("subsection_id") == sid)
            adj_le = min(max(1, new_total_lines), max(min_ls, max_le + max(0, line_delta)))
            recheck_lines = (max(1, min_ls), adj_le)
            recheck_sid = sid

    return TransitionDecision(
        next_state="GATING",
        reason="scoped_fix_completed_pending_gate",
        repair_tier=current_tier,
        target_subsection=step_subsection,
        reset_recheck_window=(recheck_lines is None),
        pending_recheck_lines=recheck_lines,
        recheck_subsection=recheck_sid,
    )


def remap_line_range_after_edit(
    old_text: str,
    new_text: str,
    line_range: tuple[int, int],
) -> tuple[int, int]:
    """Map 1-indexed ``line_range`` across ``old_text -> new_text`` so expanded proofs stay inside ``--lines``."""
    if old_text == new_text:
        return line_range
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    if not new_lines:
        return (1, 1)
    if not old_lines:
        return (1, len(new_lines))

    orig_start, orig_end = line_range
    s0 = max(0, min(orig_start - 1, len(old_lines)))
    reaches_eof = orig_end >= len(old_lines)
    e0 = max(s0, min(orig_end, len(old_lines)))

    opcodes = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()

    if orig_start <= 1:
        new_s0 = 0
    else:
        new_s0 = len(new_lines) - 1
        for tag, i1, i2, j1, _j2 in opcodes:
            if tag == "insert" and i1 == s0:
                new_s0 = j1
                break
            if i1 <= s0 < i2:
                new_s0 = (j1 + (s0 - i1)) if tag == "equal" else j1
                break

    if reaches_eof:
        new_e0 = len(new_lines)
    else:
        new_e0 = len(new_lines)
        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "insert" and i1 == i2 == e0:
                continue
            if i1 <= e0 < i2:
                if tag == "equal":
                    new_e0 = j1 + (e0 - i1)
                else:
                    new_e0 = j1 if i1 == e0 else j2
                break

    new_start = max(1, min(new_s0 + 1, len(new_lines)))
    new_end = max(new_start, min(new_e0, len(new_lines)))
    return (new_start, new_end)


def changed_new_line_spans(old_text: str, new_text: str) -> list[tuple[int, int]]:
    """Return 1-indexed line intervals in ``new_text`` touched by ``old_text -> new_text``."""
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
    return spans


def compute_kept_completed_subsections(
    old_text: str,
    new_text: str,
    completed_subsections: list[str],
    remapped_lines: tuple[int, int] | None = None,
) -> list[str]:
    """Filter ``completed_subsections``, dropping any subsection whose active span was modified."""
    if not completed_subsections or old_text == new_text:
        return list(completed_subsections)
    chg_spans = changed_new_line_spans(old_text, new_text)
    if not chg_spans:
        return list(completed_subsections)
    old_subs, _ = extract_structure(old_text)
    new_subs, _ = extract_structure(new_text)
    old_subs_map = {s.subsection_id: s for s in old_subs}
    new_subs_map = {s.subsection_id: s for s in new_subs}
    old_lines, new_lines = old_text.splitlines(), new_text.splitlines()
    old_headings = [(s.heading_level, s.title) for s in old_subs]
    new_headings = [(s.heading_level, s.title) for s in new_subs]
    structure_changed = old_headings != new_headings
    if structure_changed:
        old_count, new_count = Counter(old_headings), Counter(new_headings)
    kept: list[str] = []
    for c_sid in completed_subsections:
        sp = new_subs_map.get(c_sid)
        previous = old_subs_map.get(c_sid)
        if sp is None or previous is None:
            continue
        # IDs are ordinal. After renumbering, even identical text cannot
        # disambiguate repeated headings. Recheck those occurrences.
        if structure_changed:
            key = (sp.heading_level, sp.title)
            if old_count[key] != 1 or new_count[key] != 1:
                continue
        if ((structure_changed or remapped_lines is None)
                and old_lines[previous.line_start-1:previous.line_end] != new_lines[sp.line_start-1:sp.line_end]):
            continue
        c_lo, c_hi = sp.line_start, sp.line_end
        if remapped_lines is not None:
            clip_lo = max(remapped_lines[0], c_lo)
            clip_hi = min(remapped_lines[1], c_hi)
            if clip_lo <= clip_hi:
                c_lo, c_hi = clip_lo, clip_hi
            else:
                kept.append(c_sid)
                continue
        touched = any(chg_lo <= c_hi and c_lo <= chg_hi for chg_lo, chg_hi in chg_spans)
        if not touched:
            kept.append(c_sid)
    return kept
