"""Deterministic 4-stage hard gate (`typst-lint` -> `section-check` -> `reader-check` -> `document-check`)."""
from __future__ import annotations

import bisect
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from . import __version__
from . import reader_policy
from ._book_render import standalone_book
from .config import MathRunnerConfig
from .typst_scope import ResolvedScope, extract_structure, infer_repo_root, resolve_scope
from .workspace_guard import sha256_file

TIER1_TEMPLATE_IDS = frozenset({
    "B_hypotheses_complete",
    "B_type_index_error",
    "B_unverified_candidate",
    "R_supports_claim",
})

SEVERITY_RANK = {"critical": 0, "major": 1, "minor": 2}
READER_PASS_THRESHOLD = 0.75
STAGE4_DOCUMENT_MIN_TIMEOUT_SEC = 900

READER_CHECK_SYNTHESIS_MAP: dict[str, tuple[str, str]] = {
    "opening_roadmap": (
        "P_missing_state_gap",
        (
            "Before launching into the new construction or sub-proof stage, weave "
            "the state-gap and proof-transfer roadmap naturally into the opening "
            "sentence: name what is already proved vs. still missing, and preview "
            "the transfer path and subgoals."
        ),
    ),
    "purpose_before_operation": (
        "E_purpose_stated_before",
        (
            "Before each display equation or operator transfer in this paragraph, "
            "state the mathematical purpose (what this step achieves for the active "
            "subgoal) rather than only naming the mechanical operation or rule being applied."
        ),
    ),
    "repeated_tool_contrast": (
        "P_repeated_tool_no_contrast",
        (
            "When reusing the same theorem, operator, or identity in a distinct or "
            "opposite role (such as forward transfer vs. backward recovery), explicitly "
            "state the new purpose and contrast it with the earlier application."
        ),
    ),
    "transition_motivation": (
        "P_transition_motivation",
        (
            "Ground this post-result transition in a concrete mathematical limitation or unresolved "
            "question from the just-proved result (avoiding convention assertions like 'the natural next step') "
            "and state any intermediate bridge premise before introducing a new category."
        ),
    ),
}

AUTHORING_RULE_PRESCRIPTIONS = {
    "authoring.no-list-in-proof": (
        "Replace bullet or numbered lists inside #proof[...] with continuous prose, "
        "#paragraph_tab sub-proof breaks, natural transitions (First, Next, Finally), and display equations."
    ),
    "authoring.no-scaffolding-label": (
        "Remove mechanical scaffolding labels (Given:, Gap:, Construction:, Check 1:, etc.) "
        "and weave the logical structure into natural prose."
    ),
    "authoring.clean-block-title": (
        "Keep theorem/definition/proposition/lemma/note `title:` to a concise mathematical noun phrase "
        "without semicolons, citations, or textbook numbering; move citations into prose or #footnote[...]."
    ),
    "authoring.require-block-title": (
        "Provide a non-empty concise mathematical noun-phrase `title: [...]` on theorem, definition, "
        "proposition, lemma, and corollary blocks without semicolons or textbook citations."
    ),
    "authoring.require-paragraph-tab": (
        "Start every top-level prose paragraph (after headings, closed math/proof/figure blocks, or blank lines) "
        "and every subsequent paragraph after a blank line inside `#proof[...]` with `#paragraph_tab` on its own line; "
        "never place `#paragraph_tab` before the opening sentence immediately inside `#proof[`, `#proposition[`, "
        "`#definition[`, `#lemma[`, or `#theorem[`, nor before same-paragraph continuations directly following a "
        "display equation."
    ),
}


class GateInputError(RuntimeError):
    """Input, CLI usage, or tool-availability error (exit code 2)."""


class GateQuotaError(RuntimeError):
    """Upstream rate-limit / 429 encountered during semantic gating."""


def _byte_offset_to_line(raw_bytes: bytes, byte_offset: int) -> int:
    if byte_offset <= 0:
        return 1
    nl_positions: list[int] = [0]
    pos = 0
    while True:
        idx = raw_bytes.find(b"\n", pos)
        if idx == -1:
            break
        nl_positions.append(idx + 1)
        pos = idx + 1
    clamped = min(byte_offset, len(raw_bytes))
    return bisect.bisect_right(nl_positions, clamped)


def _run_json_command(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout_sec: int = 360,
    stdin_text: str | None = None,
) -> tuple[int, dict[str, Any] | None, str, str]:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "NO_COLOR": "1"}
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            env=env,
            input=stdin_text,
            capture_output=True,
            encoding="utf-8",
            timeout=timeout_sec,
            check=False,
        )
    except UnicodeError as exc:
        raise GateInputError(f"Invalid UTF-8 in linter input or output: {argv[0]}") from exc
    except FileNotFoundError as exc:
        raise GateInputError(f"Required linter executable not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise GateInputError(f"Linter command timed out after {timeout_sec}s: {' '.join(argv[:3])}") from exc

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    parsed: dict[str, Any] | None = None
    stripped = stdout.strip()
    if stripped:
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None
    return proc.returncode, parsed, stdout, stderr


def _cache_stats(payload: dict[str, Any] | None) -> dict[str, int]:
    raw = payload.get("cache_stats") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return {"hits": 0, "misses": 0, "total": 0}
    return {key: int(raw.get(key) or 0) for key in ("hits", "misses", "total")}


def _payload_api_called(payload: dict[str, Any], *, dry_run: bool) -> bool:
    if dry_run:
        return False
    if "api_called" in payload:
        return bool(payload["api_called"])
    stats = payload.get("cache_stats")
    if isinstance(stats, dict) and int(stats.get("total") or 0) > 0:
        return int(stats.get("misses") or 0) > 0
    return bool(payload.get("raw_answers"))


def run_stage1_typst_lint(
    config: MathRunnerConfig,
    target_file: Path,
    *,
    subsection_id: str | None = None,
    line_range: tuple[int, int] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run Engine 1 (`typst-lint check-authoring`) and convert any syntax/rule findings into defects."""
    argv = [config.typst_lint_bin, "check-authoring", str(target_file)]
    if line_range is not None:
        argv.extend(["--lines", f"{line_range[0]}:{line_range[1]}"])
    argv.extend(["--format", "json"])

    rc, payload, stdout, stderr = _run_json_command(
        argv,
        timeout_sec=min(60, config.default_gate_timeout_sec),
    )
    if payload is None:
        raise GateInputError(
            f"typst-lint check-authoring returned invalid JSON (exit {rc}): {(stderr or stdout)[:400]}"
        )
    if "error" in payload and not payload.get("parse_failures") and not payload.get("configuration_failures"):
        raise GateInputError(f"typst-lint input error: {payload['error']}")

    raw_bytes = target_file.read_bytes()
    defects: list[dict[str, Any]] = []

    for pf in payload.get("parse_failures") or []:
        spans = pf.get("spans") or [{"start": 0, "end": 0}]
        for idx, sp in enumerate(spans, start=1):
            b_start = int(sp.get("start", 0))
            b_end = max(b_start, int(sp.get("end", b_start)))
            ls = _byte_offset_to_line(raw_bytes, b_start)
            le = _byte_offset_to_line(raw_bytes, max(0, b_end - 1)) if b_end > b_start else ls
            defects.append(
                {
                    "subsection_id": subsection_id or "FILE",
                    "block_id": f"SYNTAX_{idx:02d}",
                    "line_start": ls,
                    "line_end": le,
                    "engine": "typst-lint",
                    "template_id": "typst.parse_error",
                    "severity": "critical",
                    "defect_probability": 1.0,
                    "confidence": 1.0,
                    "prescription": (
                        f"Fix Typst syntax parse error at lines {ls}-{le} (unclosed delimiter, "
                        "invalid math/code syntax, or malformed macro call)."
                    ),
                }
            )

    for cf in payload.get("configuration_failures") or []:
        defects.append(
            {
                "subsection_id": subsection_id or "FILE",
                "block_id": "DIRECTIVE_01",
                "line_start": line_range[0] if line_range else 1,
                "line_end": line_range[1] if line_range else 1,
                "engine": "typst-lint",
                "template_id": "typst.directive_error",
                "severity": "critical",
                "defect_probability": 1.0,
                "confidence": 1.0,
                "prescription": f"Fix typst-lint directive error: {cf.get('error', 'invalid suppression directive')}",
            }
        )

    for diag in payload.get("diagnostics") or []:
        rule_id = str(diag.get("rule_id") or "authoring.rule")
        ln = int(diag.get("line") or 1)
        explanation = str(diag.get("explanation") or "").strip()
        base_rx = AUTHORING_RULE_PRESCRIPTIONS.get(rule_id, "")
        rx = f"{explanation} {base_rx}".strip() if explanation else (base_rx or f"Fix {rule_id} violation.")
        grade = str(diag.get("grade") or "error")
        defects.append(
            {
                "subsection_id": subsection_id or "FILE",
                "block_id": f"L{ln:04d}",
                "line_start": ln,
                "line_end": ln,
                "engine": "typst-lint",
                "template_id": rule_id,
                "severity": "critical" if grade == "error" else "major",
                "defect_probability": 1.0,
                "confidence": 1.0,
                "prescription": rx,
            }
        )

    passed = rc == 0 and bool(payload.get("passed")) and not defects
    stage_summary = {
        "status": "passed" if passed else "failed",
        "passed": passed,
        "exit_code": rc,
        "defect_count": len(defects),
        "parse_failure_count": len(payload.get("parse_failures") or []),
        "diagnostic_count": len(payload.get("diagnostics") or []),
        "raw": payload,
    }
    return stage_summary, defects


def resolve_lexicon_file(
    repo_root: Path | None,
    explicit_lexicon: str | Path | None = None,
) -> Path | None:
    """Resolve explicit `--lexicon` or `<repo_root>/rules/lexicon.yaml` if present."""
    if explicit_lexicon is not None:
        p = Path(explicit_lexicon).resolve()
        if not p.is_file():
            raise GateInputError(f"Lexicon file not found: {explicit_lexicon}")
        return p
    if repo_root is not None:
        cand = Path(repo_root) / "rules" / "lexicon.yaml"
        if cand.is_file():
            return cand.resolve()
    return None


def run_lexicon_preflight(
    config: MathRunnerConfig,
    target_file: Path,
    *,
    repo_root: Path | None,
    explicit_lexicon: str | Path | None = None,
    subsection_id: str | None = None,
    line_range: tuple[int, int] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Invoke `math-agent-linter lexicon-check` (0 API calls) when a project lexicon exists."""
    lex_path = resolve_lexicon_file(repo_root, explicit_lexicon)
    if lex_path is None:
        return (
            {
                "status": "skipped_no_lexicon",
                "passed": True,
                "defect_count": 0,
                "lexicon_path": None,
            },
            [],
        )

    argv = [
        config.math_agent_linter_bin,
        "lexicon-check",
        str(target_file),
        "--lexicon",
        str(lex_path),
    ]
    if repo_root is not None:
        argv.extend(["--repo-root", str(repo_root)])
    if subsection_id is not None:
        argv.extend(["--subsection", subsection_id])
    if line_range is not None:
        argv.extend(["--lines", f"{line_range[0]}:{line_range[1]}"])
    argv.append("--json")

    rc, payload, stdout, stderr = _run_json_command(
        argv,
        timeout_sec=min(60, config.default_gate_timeout_sec),
    )
    if payload is None or rc == 2:
        raise GateInputError(
            f"math-agent-linter lexicon-check failed (exit {rc}): {(stderr.strip() or stdout.strip())[:400]}"
        )

    defects: list[dict[str, Any]] = []
    for d in payload.get("defects") or []:
        defects.append(
            {
                "subsection_id": str(d.get("subsection_id") or subsection_id or "FILE"),
                "block_id": str(d.get("block_id") or f"L{int(d.get('line_start') or 1):04d}"),
                "line_start": int(d.get("line_start") or 1),
                "line_end": int(d.get("line_end") or d.get("line_start") or 1),
                "engine": "math-lexicon",
                "template_id": str(d.get("template_id") or "L_avoided_register_term"),
                "severity": str(d.get("severity") or "major"),
                "defect_probability": float(d.get("defect_probability") or 1.0),
                "confidence": float(d.get("confidence") or 1.0),
                "prescription": str(d.get("prescription") or ""),
            }
        )

    passed = rc == 0 and bool(payload.get("passed")) and not defects
    summary = {
        "status": "passed" if passed else "failed",
        "passed": passed,
        "exit_code": rc,
        "lexicon_path": str(lex_path),
        "defect_count": len(defects),
        "raw": payload,
    }
    return summary, defects


def _classify_linter_failure(rc: int, stdout: str, stderr: str, subcommand: str) -> None:
    combined = f"{stderr}\n{stdout}"
    lower = combined.lower()
    if "429" in lower or "resource_exhausted" in lower or "quota" in lower or "rate limit" in lower:
        raise GateQuotaError(f"math-agent-linter {subcommand} hit Gemini rate limit/quota: {combined[:400]}")
    raise GateInputError(
        f"math-agent-linter {subcommand} failed (exit {rc}): {(stderr.strip() or stdout.strip())[:500]}"
    )


TYPST_COMPILE_MARKERS = ("typst compile failed", "error rendering section excerpt", "error rendering pdf")

# Common LaTeX-only math identifiers hallucinated by LLMs, mapped to their Typst math equivalents.
LATEX_TO_TYPST_MATH_HINTS: dict[str, str] = {
    "widehat": "hat",
    "widetilde": "tilde",
    "mathbb": "bb",
    "mathcal": "cal",
    "mathfrak": "frak",
    "mathrm": "upright",
    "mathbf": "bold",
    "operatorname": "op",
    "frac": "a / b or frac(a, b)",
    "infty": "infinity",
    "leq": "<=",
    "geq": ">=",
    "neq": "!=",
    "cdot": "dot",
    "ldots": "dots",
    "partial": "diff",
    "langle": "angle.l",
    "rangle": "angle.r",
    "mapsto": "|->",
    "to": "->",
}

_TYPST_DIAG_HEAD_RE = re.compile(r"^\s*(error|warning):\s*(.*?)\s*$")
_TYPST_DIAG_LOC_RE = re.compile(r"^\s*(?:┌─|-->|╭─)\s*(.+?):(\d+):(\d+)\s*$")
_TYPST_DIAG_SRC_RE = re.compile(r"^\s*(\d+)\s*│\s?(.*)$")
_TYPST_DIAG_HINT_RE = re.compile(r"^\s*=\s*(hint|help|note):\s*(.*?)\s*$")
_UNKNOWN_VAR_RE = re.compile(r"unknown variable:\s*([A-Za-z_][A-Za-z0-9_.-]*)")


def _is_typst_compile_failure(text: str) -> bool:
    lower = text.lower()
    if not any(marker in lower for marker in TYPST_COMPILE_MARKERS):
        return False
    return any(_TYPST_DIAG_HEAD_RE.match(ln) and ln.strip().lower().startswith("error:") for ln in text.splitlines()) or (
        "typst compile failed" in lower and "error:" in lower
    )


def _diag_path_matches_target(
    loc_path: str,
    target_file: Path,
    *,
    repo_root: Path | None,
    replace_in_repo: str | None,
) -> bool:
    norm = loc_path.replace("\\", "/").strip()
    suffixes: list[str] = []
    if replace_in_repo:
        suffixes.append(replace_in_repo.replace("\\", "/").lstrip("./"))
    if repo_root is not None:
        try:
            suffixes.append(target_file.resolve().relative_to(repo_root.resolve()).as_posix())
        except ValueError:
            pass
    for suf in suffixes:
        if suf and (norm == suf or norm.endswith("/" + suf)):
            return True
    return Path(norm).name == target_file.name and not suffixes


def parse_typst_compile_diagnostics(
    text: str,
    target_file: Path,
    *,
    repo_root: Path | None = None,
    replace_in_repo: str | None = None,
) -> list[dict[str, Any]]:
    """Parse Typst compiler `error:` diagnostics into `{message, path, line, column, source, hints, in_target}`."""
    diags: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for raw_ln in text.splitlines():
        head = _TYPST_DIAG_HEAD_RE.match(raw_ln)
        if head and not _TYPST_DIAG_SRC_RE.match(raw_ln):
            if cur is not None:
                diags.append(cur)
            cur = None
            if head.group(1) == "error":
                msg = head.group(2)
                # Strip renderer prefixes like "... for /tmp/fork/main.typ: error: unknown variable"
                cur = {"message": msg, "path": None, "line": None, "column": None, "source": None, "hints": []}
            continue
        # Renderer wraps the first diagnostic on the same line: "typst compile failed (...) for X: error: msg"
        if cur is None and "error:" in raw_ln and "typst compile failed" in raw_ln.lower():
            msg = raw_ln.split("error:", 1)[1].strip()
            cur = {"message": msg, "path": None, "line": None, "column": None, "source": None, "hints": []}
            continue
        if cur is None:
            continue
        loc = _TYPST_DIAG_LOC_RE.match(raw_ln)
        if loc and cur["path"] is None:
            cur["path"] = loc.group(1)
            cur["line"] = int(loc.group(2))
            cur["column"] = int(loc.group(3))
            continue
        src = _TYPST_DIAG_SRC_RE.match(raw_ln)
        if src and cur["source"] is None and cur["line"] is not None and int(src.group(1)) == cur["line"]:
            cur["source"] = src.group(2).rstrip()
            continue
        hint = _TYPST_DIAG_HINT_RE.match(raw_ln)
        if hint:
            cur["hints"].append(f"{hint.group(1)}: {hint.group(2)}")
    if cur is not None:
        diags.append(cur)

    for d in diags:
        d["in_target"] = bool(d["path"]) and _diag_path_matches_target(
            str(d["path"]), target_file, repo_root=repo_root, replace_in_repo=replace_in_repo
        )
    return diags


def run_scoped_compile(
    config: MathRunnerConfig,
    target: Path,
    repo_root: Path,
    scope: ResolvedScope,
    replace_in_repo: str | None,
    compile_mode: str | None,
    *,
    verify_single_include: bool = False,
) -> list[dict[str, Any]]:
    """Compile the actual candidate, routing only diagnostics owned by the requested scope."""
    main = repo_root / "main.typ"
    use_book = main.is_file() and (target != main or replace_in_repo is not None)
    with tempfile.TemporaryDirectory(prefix="math-runner-compile-") as tmp:
        pdf = Path(tmp) / "check.pdf"
        if use_book:
            argv = [
                config.math_agent_linter_bin, "render-excerpt", str(target),
                "--repo-root", str(repo_root), "--output-pdf", str(pdf), "--verify-input", "--json",
            ]
            if replace_in_repo:
                argv.extend(["--replace-in-repo", replace_in_repo])
            if compile_mode:
                argv.extend(["--compile-mode", compile_mode])
            if verify_single_include and compile_mode == "book":
                argv.append("--verify-single-include")
        else:
            argv = ["typst", "compile", "--root", str(repo_root), str(target), str(pdf)]
        rc, payload, stdout, stderr = _run_json_command(
            argv, cwd=repo_root, timeout_sec=config.default_gate_timeout_sec,
        )
        if rc == 0:
            if not pdf.is_file() or not pdf.stat().st_size:
                raise GateInputError("Compile check produced no PDF.")
            return []

    message = stderr or stdout
    compiler_target = (payload or {}).get("compiler_target") if use_book else str(target)
    diagnostics = parse_typst_compile_diagnostics(
        message, target, repo_root=repo_root, replace_in_repo=replace_in_repo,
    )
    if not compiler_target or not diagnostics:
        raise GateInputError(f"Compile check failed (exit {rc}): {message[:1600]}")
    spans = [sub for sub in scope.all_subsections if sub.subsection_id in scope.subsection_ids]
    for diagnostic in diagnostics:
        line = diagnostic.get("line")
        location = diagnostic.get("path")
        diagnostic["in_target"] = bool(location) and (repo_root / location).resolve() == Path(compiler_target)
        if (
            not diagnostic["in_target"] or line is None
            or not any(sub.line_start <= line <= sub.line_end for sub in spans)
            or (scope.lines and not scope.lines[0] <= line <= scope.lines[1])
        ):
            raise GateInputError(f"Compile error outside the repair scope: {message[:1600]}")
    return _build_compile_error_defects(diagnostics, target, all_subsections=spans, raw_message=message)


def _build_compile_error_defects(
    diags: list[dict[str, Any]],
    target_file: Path,
    *,
    all_subsections: list | None,
    raw_message: str,
) -> list[dict[str, Any]]:
    total_lines = 1
    if target_file.is_file():
        total_lines = max(1, len(target_file.read_text(encoding="utf-8").splitlines()))

    def _sub_for(line_no: int) -> str:
        for s in all_subsections or []:
            if s.line_start <= line_no <= s.line_end:
                return s.subsection_id
        return "FILE"

    if not diags:
        diags = [{"message": raw_message.strip()[:400] or "typst compile failed", "path": None, "line": None,
                  "column": None, "source": None, "hints": [], "in_target": False}]

    defects: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for idx, d in enumerate(diags, start=1):
        in_target = bool(d.get("in_target"))
        ln = int(d["line"]) if (in_target and d.get("line")) else 1
        ln = max(1, min(ln, total_lines))
        msg = str(d.get("message") or "typst compile error")
        key = (ln, msg)
        if key in seen:
            continue
        seen.add(key)
        col_txt = f":{d['column']}" if in_target and d.get("column") else ""
        loc_txt = (
            f"{target_file.name}:{ln}{col_txt}"
            if in_target
            else (f"external file {d['path']}:{d.get('line')}" if d.get("path") else "unknown location")
        )
        parts = [f"Typst compiler error at {loc_txt}: `{msg}`."]
        if d.get("source"):
            parts.append(f"Offending source: `{str(d['source']).strip()}`.")
        uv = _UNKNOWN_VAR_RE.search(msg)
        if uv:
            name = uv.group(1)
            repl = LATEX_TO_TYPST_MATH_HINTS.get(name)
            if repl:
                parts.append(
                    f"`{name}` is LaTeX-only and undefined in Typst math; replace `{name}(...)` with Typst `{repl}(...)` "
                    f"(e.g. `{name}(u)` -> `{repl}(u)`)."
                )
            else:
                parts.append(
                    f"`{name}` is undefined in Typst; use a defined Typst math symbol/function, or quote multi-letter "
                    f'text as `"{name}"` inside math.'
                )
        for h in d.get("hints") or []:
            parts.append(f"Compiler {h}.")
        if not in_target:
            parts.append("The diagnostic does not point inside the target file; check the target's imports and macro usage.")
        defects.append(
            {
                "subsection_id": _sub_for(ln) if in_target else "FILE",
                "block_id": f"COMPILE_{idx:02d}",
                "line_start": ln,
                "line_end": ln,
                "engine": "typst-compile",
                "template_id": "typst.compile_error",
                "severity": "critical",
                "defect_probability": 1.0,
                "confidence": 1.0,
                "prescription": " ".join(parts),
            }
        )
    return defects


def _resolve_fallback_span(
    target_file: Path,
    *,
    subsection_id: str | None = None,
    line_range: tuple[int, int] | None = None,
    subsection_range: tuple[int, int] | None = None,
    all_subsections: list | None = None,
) -> tuple[int, int]:
    if line_range is not None:
        return line_range
    if subsection_range is not None:
        return subsection_range
    subs = all_subsections
    total_lines = 1
    if subs is None and target_file.is_file():
        text = target_file.read_text(encoding="utf-8")
        subs, _ = extract_structure(text)
        total_lines = max(1, len(text.splitlines()))
    elif target_file.is_file():
        total_lines = max(1, len(target_file.read_text(encoding="utf-8").splitlines()))
    if subsection_id and subs:
        for s in subs:
            if s.subsection_id == subsection_id:
                return (int(s.line_start), int(s.line_end))
    if subs:
        return (int(subs[0].line_start), int(subs[-1].line_end))
    return (1, total_lines)


def _extract_local_concentration_verdict(
    gate_verdict: Any,
    *,
    scoped: bool,
) -> tuple[bool, list[dict[str, Any]]]:
    """Return ``(local_block_concentration_passed, concentrated_defect_blocks)`` from ``gate_verdict``."""
    if not isinstance(gate_verdict, dict):
        return True, []
    scoped_v = gate_verdict.get("scoped") if scoped else None
    if isinstance(scoped_v, dict) and (
        "local_block_concentration_passed" in scoped_v
        or "concentrated_defect_blocks" in scoped_v
    ):
        passed_flag = scoped_v.get("local_block_concentration_passed", True) is not False
        blocks = scoped_v.get("concentrated_defect_blocks")
        if not isinstance(blocks, list):
            blocks = gate_verdict.get("concentrated_defect_blocks") or []
        return passed_flag, [b for b in blocks if isinstance(b, dict)]
    passed_flag = gate_verdict.get("local_block_concentration_passed", True) is not False
    blocks = gate_verdict.get("concentrated_defect_blocks") or []
    return passed_flag, [b for b in blocks if isinstance(b, dict)]


def _collect_local_concentration_defects(
    *,
    existing_defects: list[dict[str, Any]],
    concentrated_blocks: list[dict[str, Any]],
    payload: dict[str, Any],
    subsection_id: str,
    engine: str,
    target_file: Path,
    line_range: tuple[int, int] | None = None,
    subsection_range: tuple[int, int] | None = None,
    all_subsections: list | None = None,
) -> list[dict[str, Any]]:
    """Collect or synthesize defects for blocks failing ``local_block_concentration_passed``."""
    if not concentrated_blocks:
        return []

    def _sub_for_line(line_no: int) -> str:
        for s in all_subsections or []:
            if s.line_start <= line_no <= s.line_end:
                return str(s.subsection_id)
        return subsection_id

    candidate_records: list[dict[str, Any]] = []
    for key in ("scoped_defects", "defects", "low_confidence_review_flags"):
        for item in payload.get(key) or []:
            if isinstance(item, dict):
                candidate_records.append(item)

    added: list[dict[str, Any]] = []

    def _is_covered(sid: str, bid: str, tid: str, ls: int, le: int) -> bool:
        for d in (*existing_defects, *added):
            if str(d.get("subsection_id") or "") != sid:
                continue
            if str(d.get("template_id") or "") != tid:
                continue
            d_bid = str(d.get("block_id") or "")
            d_ls = int(d.get("line_start") or 1)
            d_le = int(d.get("line_end") or d_ls)
            if d_bid == bid or (d_ls <= le and ls <= d_le):
                return True
        return False

    def _block_has_any_defect(sid: str, bid: str, ls: int, le: int) -> bool:
        for d in (*existing_defects, *added):
            if str(d.get("subsection_id") or "") != sid:
                continue
            d_bid = str(d.get("block_id") or "")
            d_ls = int(d.get("line_start") or 1)
            d_le = int(d.get("line_end") or d_ls)
            if d_bid == bid or (d_ls <= le and ls <= d_le):
                return True
        return False

    def _find_matching_record(bid: str, tid: str, ls: int, le: int) -> dict[str, Any] | None:
        for rec in candidate_records:
            if str(rec.get("template_id") or "") != tid:
                continue
            r_bid = str(rec.get("block_id") or "")
            r_ls = int(rec.get("line_start") or 0)
            r_le = int(rec.get("line_end") or r_ls)
            if r_bid == bid or (r_ls > 0 and r_ls <= le and ls <= r_le):
                return rec
        return None

    for cb in concentrated_blocks:
        raw_ls = cb.get("line_start")
        raw_le = cb.get("line_end")
        if isinstance(raw_ls, int) and raw_ls >= 1:
            cb_ls = raw_ls
            cb_le = int(raw_le) if isinstance(raw_le, int) and raw_le >= cb_ls else cb_ls
        else:
            cb_ls, cb_le = _resolve_fallback_span(
                target_file,
                subsection_id=str(cb.get("subsection_id") or subsection_id) if subsection_id != "DOC" else None,
                line_range=line_range,
                subsection_range=subsection_range,
                all_subsections=all_subsections,
            )
        if line_range is not None and not (cb_ls <= line_range[1] and line_range[0] <= cb_le):
            continue

        cb_sid = str(cb.get("subsection_id") or (_sub_for_line(cb_ls) if subsection_id == "DOC" else subsection_id))
        cb_bid = str(cb.get("block_id") or cb.get("parent_block_id") or cb_sid)

        embedded = cb.get("defects") or cb.get("items") or []
        if isinstance(embedded, list):
            for cd in embedded:
                if not isinstance(cd, dict):
                    continue
                tid = str(cd.get("template_id") or "").strip()
                if not tid:
                    continue
                c_bid = str(cd.get("block_id") or cb_bid)
                c_ls = int(cd.get("line_start") or cb_ls)
                c_le = int(cd.get("line_end") or c_ls)
                if _is_covered(cb_sid, c_bid, tid, c_ls, c_le):
                    continue
                rx = str(cd.get("prescription") or "").strip()
                if not rx:
                    rx = (
                        f"[Local Block Concentration] Block {cb_bid} (L{cb_ls}-L{cb_le}) accumulated multiple "
                        f"distinct defects including {tid}; structurally redesign and expand this block."
                    )
                added.append(
                    {
                        "subsection_id": cb_sid,
                        "block_id": c_bid,
                        "line_start": c_ls,
                        "line_end": c_le,
                        "engine": engine,
                        "template_id": tid,
                        "severity": str(cd.get("severity") or "major"),
                        "defect_probability": round(
                            float(cd.get("defect_probability") or cb.get("max_defect_probability") or 0.70), 4
                        ),
                        "confidence": round(float(cd.get("confidence") or cb.get("confidence") or 0.75), 4),
                        "prescription": rx,
                    }
                )

        tpl_list = cb.get("template_ids") or cb.get("templates") or cb.get("defect_templates") or []
        if isinstance(tpl_list, list):
            for raw_tid in tpl_list:
                tid = str(raw_tid or "").strip()
                if not tid or _is_covered(cb_sid, cb_bid, tid, cb_ls, cb_le):
                    continue
                matched = _find_matching_record(cb_bid, tid, cb_ls, cb_le)
                m_bid = str(matched.get("block_id") or cb_bid) if matched else cb_bid
                m_ls = int(matched.get("line_start") or cb_ls) if matched else cb_ls
                m_le = int(matched.get("line_end") or m_ls) if matched else cb_le
                m_prob = float(
                    (matched.get("defect_probability") if matched else None)
                    or cb.get("max_defect_probability")
                    or cb.get("defect_probability")
                    or 0.70
                )
                m_conf = float(
                    (matched.get("confidence") if matched else None)
                    or cb.get("confidence")
                    or 0.75
                )
                m_rx = str(matched.get("prescription") or "").strip() if matched else ""
                if not m_rx:
                    m_rx = (
                        f"[Local Block Concentration] Block {cb_bid} (L{cb_ls}-L{cb_le}) failed local defect "
                        f"concentration ({tid}); redesign and expand this block with explicit motivation and "
                        "step-by-step justification."
                    )
                added.append(
                    {
                        "subsection_id": cb_sid,
                        "block_id": m_bid,
                        "line_start": m_ls,
                        "line_end": m_le,
                        "engine": engine,
                        "template_id": tid,
                        "severity": str((matched.get("severity") if matched else None) or "major"),
                        "defect_probability": round(m_prob, 4),
                        "confidence": round(m_conf, 4),
                        "prescription": m_rx,
                    }
                )

        if not _block_has_any_defect(cb_sid, cb_bid, cb_ls, cb_le):
            for rec in candidate_records:
                tid = str(rec.get("template_id") or "").strip()
                if not tid:
                    continue
                r_bid = str(rec.get("block_id") or "")
                r_ls = int(rec.get("line_start") or 0)
                r_le = int(rec.get("line_end") or r_ls)
                if r_bid != cb_bid and not (r_ls > 0 and r_ls <= cb_le and cb_ls <= r_le):
                    continue
                if line_range is not None and r_ls > 0 and not (r_ls <= line_range[1] and line_range[0] <= r_le):
                    continue
                if _is_covered(cb_sid, r_bid or cb_bid, tid, r_ls or cb_ls, r_le or cb_le):
                    continue
                added.append(
                    {
                        "subsection_id": cb_sid,
                        "block_id": r_bid or cb_bid,
                        "line_start": r_ls or cb_ls,
                        "line_end": r_le or cb_le,
                        "engine": engine,
                        "template_id": tid,
                        "severity": str(rec.get("severity") or "major"),
                        "defect_probability": round(float(rec.get("defect_probability") or 0.70), 4),
                        "confidence": round(float(rec.get("confidence") or 0.75), 4),
                        "prescription": str(rec.get("prescription") or "").strip()
                        or (
                            f"[Local Block Concentration] Block {cb_bid} (L{cb_ls}-L{cb_le}) failed local defect "
                            f"concentration ({tid}); redesign and expand this block."
                        ),
                    }
                )

        if not _block_has_any_defect(cb_sid, cb_bid, cb_ls, cb_le):
            synth_tid = "S_exposition_density" if cb_bid == cb_sid else "P_missing_justification"
            defect_cnt = cb.get("defect_count")
            cnt_txt = f" ({defect_cnt} distinct defects)" if isinstance(defect_cnt, int) and defect_cnt > 0 else ""
            added.append(
                {
                    "subsection_id": cb_sid,
                    "block_id": cb_bid,
                    "line_start": cb_ls,
                    "line_end": cb_le,
                    "engine": engine,
                    "template_id": synth_tid,
                    "severity": "major",
                    "defect_probability": round(
                        float(cb.get("max_defect_probability") or cb.get("defect_probability") or 0.70), 4
                    ),
                    "confidence": round(float(cb.get("confidence") or 0.75), 4),
                    "prescription": (
                        f"[Local Block Concentration] Block {cb_bid} (L{cb_ls}-L{cb_le}) failed local defect "
                        f"concentration{cnt_txt}; redesign and expand this block into coherent mathematical "
                        "exposition with explicit transitions and complete justifications."
                    ),
                }
            )

    return added


def run_stage2_section_check(
    config: MathRunnerConfig,
    target_file: Path,
    *,
    subsection_id: str,
    repo_root: Path,
    line_range: tuple[int, int] | None = None,
    subsection_range: tuple[int, int] | None = None,
    glossary: str | None = None,
    lexicon: str | None = None,
    dry_run: bool = False,
    logical_target: Path | None = None,
    no_cache: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Run Engine 2 Stage 1 (`math-agent-linter section-check`)."""
    argv = [
        config.math_agent_linter_bin,
        "section-check",
        str(target_file),
        "--subsection",
        subsection_id,
        "--repo-root",
        str(repo_root),
    ]
    if line_range is not None:
        argv.extend(["--lines", f"{line_range[0]}:{line_range[1]}"])
    if glossary is not None:
        argv.extend(["--glossary", glossary])
    if lexicon is not None:
        argv.extend(["--lexicon", lexicon])
    if logical_target is not None:
        argv.extend(["--logical-target", str(logical_target)])
    if no_cache:
        argv.append("--no-cache")
    if dry_run:
        argv.append("--dry-run")
    argv.append("--json")

    rc, payload, stdout, stderr = _run_json_command(argv, timeout_sec=config.default_gate_timeout_sec)
    if payload is None or rc == 2:
        _classify_linter_failure(rc, stdout, stderr, "section-check")
    assert payload is not None

    api_called = _payload_api_called(payload, dry_run=dry_run)
    gate_verdict = payload.get("gate_verdict")
    local_conc_ok, concentrated_blocks = _extract_local_concentration_verdict(
        gate_verdict,
        scoped=(line_range is not None),
    )
    if line_range is not None and payload.get("scoped_passed") is not None:
        raw_defects = payload.get("scoped_defects") or []
        tier1_ok = not any(
            d.get("template_id") in TIER1_TEMPLATE_IDS and d.get("severity") == "critical"
            for d in raw_defects
        )
        passed = bool(payload["scoped_passed"]) and tier1_ok and local_conc_ok
        score = float(payload.get("scoped_score") if payload.get("scoped_score") is not None else payload.get("overall_score", 0.0))
    else:
        raw_defects = payload.get("defects") or []
        tier1_ok = bool(payload.get("tier1_math_gate_passed", True))
        passed = bool(payload.get("passed")) and tier1_ok and local_conc_ok
        score = float(payload.get("overall_score", 0.0))

    if dry_run:
        passed = True

    defects = [
        {
            "subsection_id": subsection_id,
            "block_id": str(d.get("block_id") or subsection_id),
            "line_start": int(d.get("line_start") or 1),
            "line_end": int(d.get("line_end") or d.get("line_start") or 1),
            "engine": "section-check",
            "template_id": str(d.get("template_id") or ""),
            "severity": str(d.get("severity") or "major"),
            "defect_probability": float(d.get("defect_probability") or 0.0),
            "confidence": float(d.get("confidence") or 1.0),
            "prescription": str(d.get("prescription") or ""),
        }
        for d in raw_defects
    ]

    if not passed and not local_conc_ok:
        defects.extend(
            _collect_local_concentration_defects(
                existing_defects=defects,
                concentrated_blocks=concentrated_blocks,
                payload=payload,
                subsection_id=subsection_id,
                engine="section-check",
                target_file=target_file,
                line_range=line_range,
                subsection_range=subsection_range,
            )
        )

    if not passed and not defects:
        fb_ls, fb_le = _resolve_fallback_span(
            target_file,
            subsection_id=subsection_id,
            line_range=line_range,
            subsection_range=subsection_range,
        )
        review_flags = [
            rf
            for rf in (payload.get("low_confidence_review_flags") or [])
            if line_range is None
            or (
                int(rf.get("line_start") or fb_ls) <= line_range[1]
                and line_range[0] <= int(rf.get("line_end") or rf.get("line_start") or fb_le)
            )
        ]
        if review_flags:
            top_rf = max(review_flags, key=lambda x: float(x.get("defect_probability") or 0.0))
            rf_tid = str(top_rf.get("template_id") or "S_exposition_density")
            rf_bid = str(top_rf.get("block_id") or subsection_id)
            rf_ls = int(top_rf.get("line_start") or fb_ls)
            rf_le = int(top_rf.get("line_end") or rf_ls)
            rf_prob = float(top_rf.get("defect_probability") or max(0.01, 1.0 - score))
            rf_conf = float(top_rf.get("confidence") or 0.5)
            defects.append(
                {
                    "subsection_id": subsection_id,
                    "block_id": rf_bid,
                    "line_start": rf_ls,
                    "line_end": rf_le,
                    "engine": "section-check",
                    "template_id": rf_tid,
                    "severity": "critical" if not tier1_ok else "major",
                    "defect_probability": round(rf_prob, 4),
                    "confidence": round(rf_conf, 4),
                    "prescription": (
                        f"Subsection {subsection_id} failed section-check (score={score:.3f}); "
                        f"address {rf_tid} in block {rf_bid} (L{rf_ls}-L{rf_le}) by expanding compressed "
                        "justifications, stating mathematical purpose before equations, and restoring exploratory prose."
                    ),
                }
            )
        else:
            synth_tid = "B_hypotheses_complete" if not tier1_ok else "S_exposition_density"
            synth_rx = (
                f"[Tier-1 Math Gate] Subsection {subsection_id} failed Tier-1 mathematical verification "
                f"(score={score:.3f}); explicitly state all required hypotheses, verify candidate constructions, "
                "and check index/domain consistency."
                if not tier1_ok
                else (
                    f"Subsection {subsection_id} failed section-check (score={score:.3f} < 0.75); "
                    "restore exploratory exposition density by motivating each proposition, stating mathematical "
                    "purpose before display equations, and expanding compressed proof sketches."
                )
            )
            defects.append(
                {
                    "subsection_id": subsection_id,
                    "block_id": subsection_id,
                    "line_start": fb_ls,
                    "line_end": fb_le,
                    "engine": "section-check",
                    "template_id": synth_tid,
                    "severity": "critical" if not tier1_ok else "major",
                    "defect_probability": round(max(0.01, min(1.0, 1.0 - score)), 4),
                    "confidence": 1.0,
                    "prescription": synth_rx,
                }
            )

    summary = {
        "status": "passed" if passed else "failed",
        "passed": passed,
        "score": round(score, 4),
        "overall_score": round(float(payload.get("overall_score", 0.0)), 4),
        "scoped_score": (
            round(float(payload["scoped_score"]), 4)
            if payload.get("scoped_score") is not None
            else None
        ),
        "tier1_math_gate_passed": tier1_ok,
        "gate_verdict": gate_verdict,
        "defect_count": len(defects),
        "api_called": api_called,
        "cache_stats": _cache_stats(payload),
        "raw": payload,
    }
    return summary, defects, api_called


def run_stage3_reader_check(
    config: MathRunnerConfig,
    target_file: Path,
    *,
    subsection_id: str,
    repo_root: Path,
    line_range: tuple[int, int] | None = None,
    subsection_range: tuple[int, int] | None = None,
    glossary: str | None = None,
    lexicon: str | None = None,
    all_proof_paragraphs: bool = False,
    dry_run: bool = False,
    logical_target: Path | None = None,
    no_cache: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Run Engine 3 (`math-agent-linter reader-check`); clean skip if 0 proof paragraphs exist."""
    argv = [
        config.math_agent_linter_bin,
        "reader-check",
        str(target_file),
        "--subsection",
        subsection_id,
        "--repo-root",
        str(repo_root),
    ]
    if line_range is not None:
        argv.extend(["--lines", f"{line_range[0]}:{line_range[1]}"])
    if all_proof_paragraphs:
        argv.append("--all-proof-paragraphs")
    if glossary is not None:
        argv.extend(["--glossary", glossary])
    if lexicon is not None:
        argv.extend(["--lexicon", lexicon])
    if logical_target is not None:
        argv.extend(["--logical-target", str(logical_target)])
    if no_cache:
        argv.append("--no-cache")
    if dry_run:
        argv.append("--dry-run")
    argv.append("--json")

    rc, payload, stdout, stderr = _run_json_command(argv, timeout_sec=config.default_gate_timeout_sec)
    if payload is None or rc == 2:
        _classify_linter_failure(rc, stdout, stderr, "reader-check")
    assert payload is not None

    reader_paragraphs = payload.get("reader_paragraphs") or []
    advisory = payload.get("reader_tool_advisory") or {}
    # Older linters only reported cache misses after successful evaluation.
    advisory_called = not dry_run and bool(advisory.get(
        "request_attempted", (advisory.get("cache_stats") or {}).get("misses"),
    ))
    scored_count = sum(not rp.get("skipped", False) for rp in reader_paragraphs)
    coverage = {
        "scored_paragraph_count": scored_count,
        "skipped_paragraph_count": len(reader_paragraphs) - scored_count,
        "advisory_only_count": sum(row["hard_check_status"] == "not_selected"
                                   for row in advisory.get("paragraphs", [])),
        "reader_tool_advisory": advisory,
    }
    # In dry-run mode on empty proof scope, question_count == 0 and reader_paragraphs == []
    if not reader_paragraphs and int(payload.get("question_count") or len(payload.get("raw_answers") or {})) == 0:
        return (
            {
                **coverage,
                "status": "skipped_no_proof_paragraphs",
                "passed": True,
                "score": None,
                "paragraph_count": 0,
                "gate_verdict": payload.get("gate_verdict"),
                "defect_count": 0,
                "reader_paragraphs": [],
                "api_called": advisory_called,
                "cache_stats": _cache_stats(payload),
                "raw": payload,
            },
            [],
            advisory_called,
        )

    api_called = advisory_called or _payload_api_called(payload, dry_run=dry_run)
    if line_range is not None and payload.get("scoped_passed") is not None:
        raw_defects = payload.get("scoped_defects") or []
        passed = bool(payload["scoped_passed"])
        score = float(payload.get("scoped_score") if payload.get("scoped_score") is not None else payload.get("overall_score", 1.0))
    else:
        raw_defects = payload.get("defects") or []
        passed = bool(payload.get("passed"))
        score = float(payload.get("overall_score", 1.0))

    if dry_run:
        passed = True

    defects = [
        {
            "subsection_id": subsection_id,
            "block_id": str(d.get("block_id") or subsection_id),
            "line_start": int(d.get("line_start") or 1),
            "line_end": int(d.get("line_end") or d.get("line_start") or 1),
            "engine": "reader-check",
            "template_id": str(d.get("template_id") or ""),
            "severity": str(d.get("severity") or "major"),
            "defect_probability": float(d.get("defect_probability") or 0.0),
            "confidence": float(d.get("confidence") or 1.0),
            "prescription": str(d.get("prescription") or ""),
        }
        for d in raw_defects
    ]

    if not passed:
        existing_defects = list(defects)
        failing_rps = [
            rp
            for rp in reader_paragraphs
            if not bool(rp.get("passed", True))
            and (
                line_range is None
                or (
                    int(rp.get("line_start") or 1) <= line_range[1]
                    and line_range[0] <= int(rp.get("line_end") or rp.get("line_start") or 1)
                )
            )
        ]
        for rp in failing_rps:
            rp_bid = str(rp.get("block_id") or subsection_id)
            rp_ls = int(rp.get("line_start") or (line_range[0] if line_range else 1))
            rp_le = int(rp.get("line_end") or rp_ls)
            eq_ids = {str(eid) for eid in (rp.get("equation_ids") or [])}
            covered = any(
                d["block_id"] == rp_bid
                or d["block_id"] in eq_ids
                or (int(d["line_start"]) <= rp_le and rp_ls <= int(d["line_end"]))
                for d in existing_defects
            )
            if covered:
                continue

            rp_score = float(rp.get("score") if rp.get("score") is not None else score)
            checks = rp.get("checks") or {}
            numeric_checks = [
                (ck, float(cv))
                for ck, cv in checks.items()
                if ck in READER_CHECK_SYNTHESIS_MAP and isinstance(cv, (int, float))
            ]
            if numeric_checks:
                threshold = float(rp.get("pass_threshold", READER_PASS_THRESHOLD))
                check_floor = float(rp.get("check_floor", threshold))
                sub_threshold = check_floor if rp_score >= threshold else threshold
                sub_thresh = sorted(
                    [(ck, cv) for ck, cv in numeric_checks if cv < sub_threshold],
                    key=lambda kv: kv[1],
                )
                chosen = sub_thresh if sub_thresh else [min(numeric_checks, key=lambda kv: kv[1])]
                for ck, cv in chosen:
                    tid, base_rx = READER_CHECK_SYNTHESIS_MAP[ck]
                    prob = round(max(0.01, min(1.0, 1.0 - cv)), 4)
                    defects.append(
                        {
                            "subsection_id": subsection_id,
                            "block_id": rp_bid,
                            "line_start": rp_ls,
                            "line_end": rp_le,
                            "engine": "reader-check",
                            "template_id": tid,
                            "severity": "major",
                            "defect_probability": prob,
                            "confidence": round(max(0.5, cv), 4),
                            "prescription": (
                                f"{base_rx} (Paragraph {rp_bid}: {ck}={cv:.3f}, check floor={check_floor:.2f}, "
                                f"overall score={rp_score:.3f}, overall threshold={threshold:.2f}.)"
                            ),
                        }
                    )
            else:
                tid, base_rx = READER_CHECK_SYNTHESIS_MAP["opening_roadmap"]
                defects.append(
                    {
                        "subsection_id": subsection_id,
                        "block_id": rp_bid,
                        "line_start": rp_ls,
                        "line_end": rp_le,
                        "engine": "reader-check",
                        "template_id": tid,
                        "severity": "major",
                        "defect_probability": round(max(0.01, min(1.0, 1.0 - rp_score)), 4),
                        "confidence": 0.75,
                        "prescription": (
                            f"{base_rx} Also state the mathematical purpose before any display equations "
                            f"in paragraph {rp_bid} (reader-check score={rp_score:.3f})."
                        ),
                    }
                )

        if not defects:
            fb_ls, fb_le = _resolve_fallback_span(
                target_file,
                subsection_id=subsection_id,
                line_range=line_range,
                subsection_range=subsection_range,
            )
            tid, base_rx = READER_CHECK_SYNTHESIS_MAP["opening_roadmap"]
            defects.append(
                {
                    "subsection_id": subsection_id,
                    "block_id": subsection_id,
                    "line_start": fb_ls,
                    "line_end": fb_le,
                    "engine": "reader-check",
                    "template_id": tid,
                    "severity": "major",
                    "defect_probability": round(max(0.01, min(1.0, 1.0 - score)), 4),
                    "confidence": 0.75,
                    "prescription": (
                        f"{base_rx} Also state the mathematical purpose before each display equation "
                        f"in {subsection_id} (reader-check score={score:.3f})."
                    ),
                }
            )

    summary = {
        "status": ("passed" if scored_count else "skipped") if passed else "failed",
        "passed": passed,
        **coverage,
        "score": round(score, 4) if scored_count else None,
        "paragraph_count": len(reader_paragraphs),
        "gate_verdict": payload.get("gate_verdict"),
        "defect_count": len(defects),
        "reader_paragraphs": reader_paragraphs,
        "api_called": api_called,
        "cache_stats": _cache_stats(payload),
        "raw": payload,
    }
    return summary, defects, api_called


def _derive_dark_pdf_path(output_pdf: Path | None, output_dark_pdf: Path | None) -> Path | None:
    if output_dark_pdf is not None:
        return output_dark_pdf
    if output_pdf is None:
        return None
    return output_pdf.with_name(f"{output_pdf.stem}_dark{output_pdf.suffix or '.pdf'}")


def run_stage4_document_check(
    config: MathRunnerConfig,
    target_file: Path,
    *,
    repo_root: Path,
    replace_in_repo: str | None = None,
    output_pdf: Path | None = None,
    output_dark_pdf: Path | None = None,
    all_subsections: list | None = None,
    compile_mode: str | None = None,
    lexicon: str | None = None,
    dry_run: bool = False,
    logical_target: Path | None = None,
    render_root: Path | None = None,
    no_cache: bool = False,
    verify_input: bool = False,
    verify_single_include: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, str | None], bool]:
    """Run Engine 2 Stage 2 (`math-agent-linter document-check --theme both`)."""
    if output_pdf is not None:
        output_pdf.parent.mkdir(parents=True, exist_ok=True)
    if output_dark_pdf is not None:
        output_dark_pdf.parent.mkdir(parents=True, exist_ok=True)

    argv = [
        config.math_agent_linter_bin,
        "document-check",
        str(target_file),
        "--repo-root",
        str(repo_root),
        "--theme",
        "both",
    ]
    if render_root is not None:
        argv.extend(["--render-root", str(render_root)])
    if replace_in_repo:
        argv.extend(["--replace-in-repo", replace_in_repo])
    if output_pdf is not None:
        argv.extend(["--output-pdf", str(output_pdf)])
    if output_dark_pdf is not None:
        argv.extend(["--output-dark-pdf", str(output_dark_pdf)])
    if compile_mode is not None:
        argv.extend(["--compile-mode", compile_mode])
    if lexicon is not None:
        argv.extend(["--lexicon", lexicon])
    if logical_target is not None:
        argv.extend(["--logical-target", str(logical_target)])
    if no_cache:
        argv.append("--no-cache")
    if verify_input:
        argv.append("--verify-input")
    if verify_single_include:
        argv.append("--verify-single-include")
    if dry_run:
        argv.append("--dry-run")
    argv.append("--json")

    stage4_timeout_sec = max(STAGE4_DOCUMENT_MIN_TIMEOUT_SEC, config.default_gate_timeout_sec)
    rc, payload, stdout, stderr = _run_json_command(argv, timeout_sec=stage4_timeout_sec)
    if payload is None or rc == 2:
        payload_err = str((payload or {}).get("error") or "")
        combined_fail = "\n".join(x for x in (stderr, payload_err, "" if payload is not None else stdout) if x)
        if rc != 0 and _is_typst_compile_failure(combined_fail):
            # Typst document compile error inside the target: return a repairable failing Stage 4 result
            # instead of aborting the run with GateInputError (environment/CLI errors still raise below).
            diag_src = stderr if _is_typst_compile_failure(stderr) else combined_fail
            diags = parse_typst_compile_diagnostics(
                diag_src,
                target_file,
                repo_root=repo_root,
                replace_in_repo=replace_in_repo,
            )
            c_defects = _build_compile_error_defects(
                diags,
                target_file,
                all_subsections=all_subsections,
                raw_message=diag_src,
            )
            c_summary = {
                "status": "failed",
                "passed": False,
                "compile_error": True,
                "score": 0.0,
                "tier1_math_gate_passed": True,
                "gate_verdict": None,
                "title_purity_defect_count": 0,
                "severe_legibility_defect_count": 0,
                "defect_count": len(c_defects),
                "subsection_scores": {},
                "quantitative_signals": {},
                "api_called": False,
                "cache_stats": {"hits": 0, "misses": 0, "total": 0},
                "raw": {
                    "mode": "document-check",
                    "passed": False,
                    "compile_error": True,
                    "exit_code": rc,
                    "error": (payload_err or stderr.strip())[:8000],
                    "compile_diagnostics": diags,
                },
            }
            return c_summary, c_defects, {"light": None, "dark": None}, False
        _classify_linter_failure(rc, stdout, stderr, "document-check")
    assert payload is not None

    api_called = _payload_api_called(payload, dry_run=dry_run)
    raw_defects = payload.get("defects") or []

    def _sub_for_line(line_no: int) -> str:
        for s in (all_subsections or []):
            if s.line_start <= line_no <= s.line_end:
                return s.subsection_id
        return "DOC"

    defects: list[dict[str, Any]] = []
    title_purity_defects = 0
    severe_legibility_defects = 0
    for d in raw_defects:
        tid = str(d.get("template_id") or "")
        sev = str(d.get("severity") or "major")
        ls = int(d.get("line_start") or 1)
        le = int(d.get("line_end") or ls)
        if tid in ("B_title_purity", "authoring.clean-block-title"):
            title_purity_defects += 1
        if tid == "V_rendered_legibility" and sev in ("critical", "major"):
            severe_legibility_defects += 1
        defects.append(
            {
                "subsection_id": _sub_for_line(ls),
                "block_id": str(d.get("block_id") or "DOC"),
                "line_start": ls,
                "line_end": le,
                "engine": "document-check",
                "template_id": tid,
                "severity": sev,
                "defect_probability": float(d.get("defect_probability") or 0.0),
                "confidence": float(d.get("confidence") or 1.0),
                "prescription": str(d.get("prescription") or ""),
            }
        )

    tier1_ok = bool(payload.get("tier1_math_gate_passed", True))
    doc_gate_verdict = payload.get("gate_verdict")
    doc_local_conc_ok, doc_concentrated_blocks = _extract_local_concentration_verdict(
        doc_gate_verdict,
        scoped=False,
    )
    passed = (
        bool(payload.get("passed"))
        and tier1_ok
        and doc_local_conc_ok
        and title_purity_defects == 0
        and severe_legibility_defects == 0
    )
    if dry_run:
        passed = True

    if not passed and not doc_local_conc_ok:
        defects.extend(
            _collect_local_concentration_defects(
                existing_defects=defects,
                concentrated_blocks=doc_concentrated_blocks,
                payload=payload,
                subsection_id="DOC",
                engine="document-check",
                target_file=target_file,
                all_subsections=all_subsections,
            )
        )

    doc_score = float(payload.get("overall_score", 0.0))
    if not passed and not defects:
        subs_list = list(all_subsections or [])
        if not subs_list and target_file.is_file():
            subs_list, _ = extract_structure(target_file.read_text(encoding="utf-8"))
        sub_scores = {
            str(k): float(v)
            for k, v in (payload.get("subsection_scores") or {}).items()
            if isinstance(v, (int, float))
        }
        worst_sid: str | None = min(sub_scores, key=lambda k: sub_scores[k]) if sub_scores else None
        fb_ls, fb_le = _resolve_fallback_span(
            target_file,
            subsection_id=worst_sid,
            all_subsections=subs_list,
        )
        resolved_sid = worst_sid if (worst_sid and any(s.subsection_id == worst_sid for s in subs_list)) else _sub_for_line(fb_ls)
        synth_tid = "B_hypotheses_complete" if not tier1_ok else "S_exposition_density"
        worst_score = sub_scores.get(worst_sid, doc_score) if worst_sid else doc_score
        defects.append(
            {
                "subsection_id": resolved_sid,
                "block_id": worst_sid or "DOC",
                "line_start": fb_ls,
                "line_end": fb_le,
                "engine": "document-check",
                "template_id": synth_tid,
                "severity": "critical" if not tier1_ok else "major",
                "defect_probability": round(max(0.01, min(1.0, 1.0 - worst_score)), 4),
                "confidence": 1.0,
                "prescription": (
                    f"[Tier-1 Math Gate] Document-level verification failed (overall_score={doc_score:.3f}); "
                    f"verify all hypotheses, candidate constructions, and reference claims in {worst_sid or 'the section'}."
                    if not tier1_ok
                    else (
                        f"Document-level check failed (overall_score={doc_score:.3f}"
                        + (f", {worst_sid}={worst_score:.3f}" if worst_sid else "")
                        + "); restore consistent exposition density across subsections, expand compressed tail proofs, "
                        "and ensure clean rendered visual layout in both light and dark themes."
                    )
                ),
            }
        )

    expected_dark = _derive_dark_pdf_path(output_pdf, output_dark_pdf)
    light_str = str(output_pdf.resolve()) if (output_pdf and output_pdf.is_file()) else None
    dark_str = str(expected_dark.resolve()) if (expected_dark and expected_dark.is_file()) else None

    summary = {
        "status": "passed" if passed else "failed",
        "passed": passed,
        "score": round(doc_score, 4),
        "tier1_math_gate_passed": tier1_ok,
        "gate_verdict": doc_gate_verdict,
        "title_purity_defect_count": title_purity_defects,
        "severe_legibility_defect_count": severe_legibility_defects,
        "defect_count": len(defects),
        "subsection_scores": payload.get("subsection_scores") or {},
        "quantitative_signals": payload.get("quantitative_signals") or {},
        "api_called": api_called,
        "cache_stats": _cache_stats(payload),
        **(
            {"compiled_inputs": payload["compiled_inputs"]}
            if isinstance(payload.get("compiled_inputs"), dict)
            else {}
        ),
        "raw": payload,
    }
    return summary, defects, {"light": light_str, "dark": dark_str}, api_called


def consolidate_defects_and_repair_targets(
    raw_defects: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deduplicate identical `(subsection_id, block_id, template_id)` defects and group `repair_targets`."""
    # Prefer reader-check specificity when both section-check and reader-check flag the exact same block+template.
    engine_priority = {
        "typst-lint": 0,
        "typst-compile": 0,
        "math-lexicon": 0,
        "reader-check": 1,
        "section-check": 2,
        "document-check": 3,
    }

    dedup_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for d in raw_defects:
        key = (
            str(d["subsection_id"]),
            str(d["block_id"]),
            str(d["template_id"]),
        )
        prev = dedup_map.get(key)
        if prev is None:
            dedup_map[key] = dict(d)
            continue
        # Keep higher defect_probability, breaking ties by engine_priority
        cur_rank = (-float(d["defect_probability"]), engine_priority.get(d["engine"], 9))
        prev_rank = (-float(prev["defect_probability"]), engine_priority.get(prev["engine"], 9))
        if cur_rank < prev_rank:
            dedup_map[key] = dict(d)

    deduped = sorted(
        dedup_map.values(),
        key=lambda x: (
            int(x["line_start"]),
            int(x["line_end"]),
            SEVERITY_RANK.get(str(x["severity"]), 9),
            -float(x["defect_probability"]),
            str(x["template_id"]),
        ),
    )

    grouped: dict[tuple[str, str, int, int], dict[str, Any]] = {}
    for d in deduped:
        gkey = (
            str(d["subsection_id"]),
            str(d["block_id"]),
            int(d["line_start"]),
            int(d["line_end"]),
        )
        entry = grouped.get(gkey)
        if entry is None:
            grouped[gkey] = {
                "subsection_id": str(d["subsection_id"]),
                "block_id": str(d["block_id"]),
                "line_start": int(d["line_start"]),
                "line_end": int(d["line_end"]),
                "engine": str(d["engine"]),
                "engines": [str(d["engine"])],
                "severity": str(d["severity"]),
                "template_ids": [str(d["template_id"])],
                "prescriptions": [str(d["prescription"])] if d.get("prescription") else [],
            }
        else:
            eng = str(d["engine"])
            if eng not in entry["engines"]:
                entry["engines"].append(eng)
            if engine_priority.get(eng, 9) < engine_priority.get(entry["engine"], 9):
                entry["engine"] = eng
            if SEVERITY_RANK.get(str(d["severity"]), 9) < SEVERITY_RANK.get(entry["severity"], 9):
                entry["severity"] = str(d["severity"])
            tid = str(d["template_id"])
            if tid not in entry["template_ids"]:
                entry["template_ids"].append(tid)
            rx = str(d.get("prescription") or "")
            if rx and rx not in entry["prescriptions"]:
                entry["prescriptions"].append(rx)

    repair_targets = sorted(
        grouped.values(),
        key=lambda t: (t["line_start"], t["line_end"], SEVERITY_RANK.get(t["severity"], 9), t["block_id"]),
    )
    return deduped, repair_targets


def _strip_raw_for_public(stage_obj: dict[str, Any] | None) -> dict[str, Any] | None:
    if stage_obj is None:
        return None
    return {k: v for k, v in stage_obj.items() if k != "raw"}


def run_scope_stage1_preflight(
    config: MathRunnerConfig,
    target_file: Path,
    *,
    scope: ResolvedScope,
    repo_root: Path | None = None,
    lexicon: str | None = None,
    reports_dir: Path | None = None,
) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Run whole-scope Stage 1 (`typst-lint check-authoring`, then `lexicon-check`) in fast calls.

    When ``scope.document_stage`` is True, scans the entire file so ``S00``/out-of-``--lines``
    authoring defects are surfaced upfront alongside subsection defects. Otherwise scans
    ``scope.lines`` if provided, or the bounding span of ``scope.subsection_ids``.
    """
    resolved_target = target_file.resolve()
    subs_by_id = {s.subsection_id: s for s in scope.all_subsections}

    if scope.document_stage:
        scan_lines: tuple[int, int] | None = None
    elif scope.lines is not None:
        scan_lines = scope.lines
    else:
        scoped_spans = [subs_by_id[sid] for sid in scope.subsection_ids if sid in subs_by_id]
        if scoped_spans:
            scan_lines = (
                min(int(s.line_start) for s in scoped_spans),
                max(int(s.line_end) for s in scoped_spans),
            )
        else:
            scan_lines = None

    s1_summary, raw_defects = run_stage1_typst_lint(
        config,
        resolved_target,
        subsection_id=None,
        line_range=scan_lines,
    )
    if reports_dir is not None:
        reports_dir.mkdir(parents=True, exist_ok=True)
        (reports_dir / "typst-lint-stage1-batch.json").write_text(
            json.dumps(s1_summary["raw"], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    lex_summary: dict[str, Any] = {"status": "skipped_fail_fast", "passed": True, "defect_count": 0}
    if bool(s1_summary["passed"]) and not raw_defects:
        eff_repo = repo_root if repo_root is not None else infer_repo_root(resolved_target)
        lex_summary, lex_defects = run_lexicon_preflight(
            config,
            resolved_target,
            repo_root=eff_repo,
            explicit_lexicon=lexicon,
            line_range=scan_lines,
        )
        if lex_defects:
            raw_defects = list(raw_defects) + list(lex_defects)
        if reports_dir is not None and "raw" in lex_summary:
            (reports_dir / "lexicon-check-stage1-batch.json").write_text(
                json.dumps(lex_summary["raw"], indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

    def _sub_for_line(line_no: int) -> str:
        for s in scope.all_subsections:
            if s.line_start <= line_no <= s.line_end:
                return s.subsection_id
        return "FILE"

    mapped_defects: list[dict[str, Any]] = []
    for d in raw_defects:
        md = dict(d)
        ln = int(md.get("line_start") or 1)
        md["subsection_id"] = _sub_for_line(ln)
        mapped_defects.append(md)

    deduped_defects, repair_targets = consolidate_defects_and_repair_targets(mapped_defects)
    passed = bool(s1_summary["passed"]) and bool(lex_summary.get("passed", True)) and not deduped_defects
    affected_subsections = sorted({str(rt["subsection_id"]) for rt in repair_targets})
    summary: dict[str, Any] = {
        **(_strip_raw_for_public(s1_summary) or {}),
        "lexicon_check": _strip_raw_for_public(lex_summary),
        "failed_stage": (
            None
            if passed
            else ("typst-lint" if not bool(s1_summary["passed"]) else "math-lexicon")
        ),
        "passed": passed,
        "status": "passed" if passed else "failed",
        "scan_lines": [scan_lines[0], scan_lines[1]] if scan_lines is not None else None,
        "affected_subsections": affected_subsections,
        "defect_count": len(deduped_defects),
        "repair_target_count": len(repair_targets),
    }
    return passed, deduped_defects, repair_targets, summary


def _run_subsections_stage2_stage3_parallel(
    config: MathRunnerConfig,
    resolved_target: Path,
    *,
    repo_root: Path,
    per_sub_meta: list[tuple[str, int, int, tuple[int, int] | None, dict[str, Any]]],
    glossary: str | None = None,
    lexicon: str | None = None,
    all_proof_paragraphs: bool = False,
    dry_run: bool = False,
    reports_dir: Path | None = None,
    logical_target: Path | None = None,
    no_cache: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], bool, str | None]:
    """Run Stage 2 (`section-check`) and Stage 3 (`reader-check`) concurrently across subsections.

    Uses a single flat `ThreadPoolExecutor` bounded by `config.max_gate_workers` (so Stage 2 + Stage 3
    run concurrently even for a single subsection, and multiple subsections share the same pool without
    nested thread pools). Report writing and output ordering remain 100% deterministic in `per_sub_meta`
    order.
    """
    if not per_sub_meta:
        return [], [], [], False, None

    tasks: list[tuple[str, str, int, int, tuple[int, int] | None]] = []
    for sid, sub_ls, sub_le, sub_eff_lines, _ in per_sub_meta:
        tasks.append(("section", sid, sub_ls, sub_le, sub_eff_lines))
        tasks.append(("reader", sid, sub_ls, sub_le, sub_eff_lines))

    source_context = {"logical_target": logical_target} if logical_target is not None else {}

    def _exec_task(
        kind: str,
        sid: str,
        sub_ls: int,
        sub_le: int,
        sub_eff_lines: tuple[int, int] | None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
        if kind == "section":
            return run_stage2_section_check(
                config,
                resolved_target,
                subsection_id=sid,
                repo_root=repo_root,
                line_range=sub_eff_lines,
                subsection_range=(sub_ls, sub_le),
                glossary=glossary,
                lexicon=lexicon,
                dry_run=dry_run,
                no_cache=no_cache,
                **source_context,
            )
        return run_stage3_reader_check(
            config,
            resolved_target,
            subsection_id=sid,
            repo_root=repo_root,
            line_range=sub_eff_lines,
            subsection_range=(sub_ls, sub_le),
            glossary=glossary,
            lexicon=lexicon,
            all_proof_paragraphs=all_proof_paragraphs,
            dry_run=dry_run,
            no_cache=no_cache,
            **source_context,
        )

    configured_workers = max(1, int(getattr(config, "max_gate_workers", 4) or 1))
    worker_count = min(len(tasks), configured_workers)

    s2_by_sid: dict[str, tuple[dict[str, Any], list[dict[str, Any]], bool]] = {}
    s3_by_sid: dict[str, tuple[dict[str, Any], list[dict[str, Any]], bool]] = {}

    if worker_count <= 1:
        for kind, sid, sub_ls, sub_le, sub_eff_lines in tasks:
            res = _exec_task(kind, sid, sub_ls, sub_le, sub_eff_lines)
            if kind == "section":
                s2_by_sid[sid] = res
            else:
                s3_by_sid[sid] = res
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            submitted = [
                (kind, sid, pool.submit(_exec_task, kind, sid, sub_ls, sub_le, sub_eff_lines))
                for kind, sid, sub_ls, sub_le, sub_eff_lines in tasks
            ]
            quota_err: GateQuotaError | None = None
            input_err: GateInputError | None = None
            other_err: Exception | None = None
            for kind, sid, fut in submitted:
                try:
                    res = fut.result()
                except GateQuotaError as exc:
                    if quota_err is None:
                        quota_err = exc
                except GateInputError as exc:
                    if input_err is None:
                        input_err = exc
                except Exception as exc:
                    if other_err is None:
                        other_err = exc
                else:
                    if kind == "section":
                        s2_by_sid[sid] = res
                    else:
                        s3_by_sid[sid] = res
            if quota_err is not None:
                raise quota_err
            if input_err is not None:
                raise input_err
            if other_err is not None:
                raise other_err

    subsection_results: list[dict[str, Any]] = []
    collected_defects: list[dict[str, Any]] = []
    collected_warnings: list[dict[str, Any]] = []
    gemini_api_called = False
    failed_stage: str | None = None

    for sid, sub_ls, sub_le, sub_eff_lines, s1_summary in per_sub_meta:
        s2_summary, s2_defects, s2_api = s2_by_sid[sid]
        s3_summary, s3_defects, s3_api = s3_by_sid[sid]
        gemini_api_called = gemini_api_called or s2_api or s3_api

        if reports_dir is not None:
            (reports_dir / f"section-check-{sid}.json").write_text(
                json.dumps(s2_summary["raw"], indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            (reports_dir / f"reader-check-{sid}.json").write_text(
                json.dumps(s3_summary["raw"], indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        if not s2_summary["passed"]:
            collected_defects.extend(s2_defects)
        elif s2_defects:
            collected_warnings.extend(s2_defects)
        for row in s3_summary.get("reader_tool_advisory", {}).get("paragraphs", []):
            if row["verdict"] == "missing":
                collected_warnings.append({
                    "subsection_id": sid, "block_id": row["block_id"],
                    "line_start": row["line_start"], "line_end": row["line_end"],
                    "engine": "reader-check", "template_id": "P_tool_introduction", "severity": "minor",
                    "defect_probability": row.get("missing_probability", row["confidence"]), "confidence": row["confidence"],
                    "prescription": row["suggestion"],
                })
        if not s3_summary["passed"]:
            collected_defects.extend(s3_defects)
        elif s3_defects:
            collected_warnings.extend(s3_defects)

        sub_passed = bool(s1_summary["passed"] and s2_summary["passed"] and s3_summary["passed"])
        if not sub_passed and failed_stage is None:
            failed_stage = "section-check" if not s2_summary["passed"] else "reader-check"

        entry: dict[str, Any] = {
            "subsection_id": sid,
            "line_start": sub_ls,
            "line_end": sub_le,
            "passed": sub_passed,
            "stages": {
                "typst_lint": _strip_raw_for_public(s1_summary),
                "section_check": _strip_raw_for_public(s2_summary),
                "reader_check": _strip_raw_for_public(s3_summary),
            },
        }
        if sub_eff_lines is not None:
            entry["scoped_lines"] = [sub_eff_lines[0], sub_eff_lines[1]]
        subsection_results.append(entry)

    return subsection_results, collected_defects, collected_warnings, gemini_api_called, failed_stage


def run_pending_subsections_gate(
    config: MathRunnerConfig,
    target_file: Path,
    *,
    scope: ResolvedScope,
    pending_subsection_ids: list[str],
    repo_root: Path,
    glossary: str | None = None,
    lexicon: str | None = None,
    all_proof_paragraphs: bool = False,
    dry_run: bool = False,
    reports_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Gate multiple pending subsections concurrently and return per-subsection reports in order."""
    if not target_file.is_file():
        raise GateInputError(f"Target Typst file not found: {target_file}")
    resolved_target = target_file.resolve()
    if reports_dir is not None:
        reports_dir.mkdir(parents=True, exist_ok=True)

    subs_by_id = {s.subsection_id: s for s in scope.all_subsections}
    per_sub_info: list[tuple[str, int, int, tuple[int, int] | None, str | None, str]] = []
    s1_by_sid: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    s1_passed_meta: list[tuple[str, int, int, tuple[int, int] | None, dict[str, Any]]] = []

    for sid in pending_subsection_ids:
        sub_span = subs_by_id.get(sid)
        sub_ls = sub_span.line_start if sub_span else 1
        sub_le = sub_span.line_end if sub_span else (scope.lines[1] if scope.lines else 1)
        if scope.lines is not None:
            clip_lo = max(scope.lines[0], sub_ls)
            clip_hi = min(scope.lines[1], sub_le)
            sub_eff_lines: tuple[int, int] | None = (clip_lo, clip_hi) if clip_lo <= clip_hi else scope.lines
            sub_lines_arg: str | None = f"{sub_eff_lines[0]}:{sub_eff_lines[1]}"
            s1_lines = sub_eff_lines
            step_name = f"gate:lines:{sid}"
        else:
            sub_eff_lines = None
            sub_lines_arg = None
            s1_lines = (sub_ls, sub_le)
            step_name = f"gate:subsection:{sid}"

        s1_summary, s1_defects = run_stage1_typst_lint(
            config,
            resolved_target,
            subsection_id=sid,
            line_range=s1_lines,
        )
        if reports_dir is not None:
            (reports_dir / f"typst-lint-{sid}.json").write_text(
                json.dumps(s1_summary["raw"], indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        s1_by_sid[sid] = (s1_summary, s1_defects)
        per_sub_info.append((sid, sub_ls, sub_le, sub_eff_lines, sub_lines_arg, step_name))
        if s1_summary["passed"]:
            lex_summary, lex_defects = run_lexicon_preflight(
                config,
                resolved_target,
                repo_root=repo_root,
                explicit_lexicon=lexicon,
                subsection_id=sid,
                line_range=s1_lines,
            )
            if not lex_summary["passed"]:
                s1_by_sid[sid] = (s1_summary, list(s1_defects) + list(lex_defects))
                s1_summary["lexicon_failed"] = True
                continue
            s1_passed_meta.append((sid, sub_ls, sub_le, sub_eff_lines, s1_summary))

    sem_entries_by_sid: dict[str, dict[str, Any]] = {}
    sem_defects_by_sid: dict[str, list[dict[str, Any]]] = {}
    sem_warnings_by_sid: dict[str, list[dict[str, Any]]] = {}
    sem_api_called = False
    if s1_passed_meta:
        sem_entries, sem_defects, sem_warnings, sem_api_called, _ = _run_subsections_stage2_stage3_parallel(
            config,
            resolved_target,
            repo_root=repo_root,
            per_sub_meta=s1_passed_meta,
            glossary=glossary,
            lexicon=lexicon,
            all_proof_paragraphs=all_proof_paragraphs,
            dry_run=dry_run,
            reports_dir=reports_dir,
        )
        for entry in sem_entries:
            sem_entries_by_sid[str(entry["subsection_id"])] = entry
        for d in sem_defects:
            sem_defects_by_sid.setdefault(str(d["subsection_id"]), []).append(d)
        for w in sem_warnings:
            sem_warnings_by_sid.setdefault(str(w["subsection_id"]), []).append(w)

    out_reports: list[dict[str, Any]] = []
    reader_notes = reader_policy.inspect_file(resolved_target, config)
    for sid, sub_ls, sub_le, sub_eff_lines, sub_lines_arg, step_name in per_sub_info:
        s1_summary, s1_defects = s1_by_sid[sid]
        if not s1_summary["passed"] or s1_summary.get("lexicon_failed"):
            entry: dict[str, Any] = {
                "subsection_id": sid,
                "line_start": sub_ls,
                "line_end": sub_le,
                "passed": False,
                "stages": {
                    "typst_lint": _strip_raw_for_public(s1_summary),
                    "section_check": {"status": "skipped_fail_fast", "passed": False, "defect_count": 0},
                    "reader_check": {"status": "skipped_fail_fast", "passed": False, "defect_count": 0},
                },
            }
            if sub_eff_lines is not None:
                entry["scoped_lines"] = [sub_eff_lines[0], sub_eff_lines[1]]
            raw_defects = list(s1_defects)
            sub_passed = False
            failed_stage: str | None = "math-lexicon" if s1_summary.get("lexicon_failed") else "typst-lint"
            sub_api_called = False
        else:
            entry = sem_entries_by_sid[sid]
            raw_defects = list(sem_defects_by_sid.get(sid) or [])
            sub_passed = bool(entry["passed"])
            if dry_run:
                sub_passed = True
                entry = {**entry, "passed": True}
            s2_ok = bool((entry["stages"]["section_check"] or {}).get("passed"))
            failed_stage = None if sub_passed else ("section-check" if not s2_ok else "reader-check")
            sub_api_called = sem_api_called

        if not sub_passed and not raw_defects:
            fb_ls, fb_le = _resolve_fallback_span(
                resolved_target,
                subsection_id=sid,
                line_range=sub_eff_lines,
                subsection_range=(sub_ls, sub_le),
                all_subsections=scope.all_subsections,
            )
            raw_defects.append(
                {
                    "subsection_id": sid,
                    "block_id": sid,
                    "line_start": fb_ls,
                    "line_end": fb_le,
                    "engine": failed_stage or "section-check",
                    "template_id": "S_exposition_density",
                    "severity": "major",
                    "defect_probability": 0.5,
                    "confidence": 1.0,
                    "prescription": (
                        f"Gate failed at {failed_stage or 'verification'} in {sid} (L{fb_ls}-L{fb_le}); "
                        "expand compressed derivations, state purpose before equations, and ensure clean exposition."
                    ),
                }
            )

        deduped, rtargets = consolidate_defects_and_repair_targets(raw_defects)
        deduped_warnings, _ = consolidate_defects_and_repair_targets(
            list(sem_warnings_by_sid.get(sid) or [])
        )
        out_reports.append(
            {
                "subsection_id": sid,
                "scoped_lines": sub_lines_arg,
                "reader_style": reader_policy.scoped(reader_notes,[sub_eff_lines or (sub_ls,sub_le)]),
                "step_name": step_name,
                "passed": sub_passed,
                "failed_stage": failed_stage,
                "gemini_api_called": sub_api_called,
                "subsection_results": [entry],
                "defect_count": len(deduped),
                "defects": deduped,
                "warning_count": len(deduped_warnings),
                "warnings": deduped_warnings,
                "repair_targets": rtargets,
            }
        )

    return out_reports


def run_gate(
    config: MathRunnerConfig,
    target_file: Path,
    *,
    lines_arg: str | None = None,
    subsection_id: str | None = None,
    section_flag: bool = False,
    document_flag: bool = False,
    repo_root_arg: str | Path | None = None,
    replace_in_repo: str | None = None,
    output_pdf: str | Path | None = None,
    output_dark_pdf: str | Path | None = None,
    glossary: str | None = None,
    lexicon: str | None = None,
    all_proof_paragraphs: bool = False,
    compile_mode: str | None = None,
    check_compile: bool = False,
    dry_run: bool = False,
    reports_dir: Path | None = None,
    standalone_themes: bool = False,
    source_snapshot: Path | None = None,
    no_cache: bool = False,
    verify_book_input: bool = False,
) -> dict[str, Any]:
    """Execute the deterministic 4-stage hard gate and return a structured report."""
    gate_input = target_file if source_snapshot is None else source_snapshot
    if not gate_input.is_file():
        raise GateInputError(f"Target Typst file not found: {gate_input}")
    resolved_target = gate_input.resolve()
    input_sha = sha256_file(resolved_target)
    # The personalized transaction supplies a canonical destination for the
    # report and a separate private manuscript for every check.
    logical_target = resolved_target if source_snapshot is None else target_file
    source_context = {"logical_target": logical_target} if source_snapshot is not None else {}
    try:
        repo_root = infer_repo_root(logical_target, repo_root_arg)
        scope: ResolvedScope = resolve_scope(
            resolved_target,
            lines_arg=lines_arg,
            subsection_id=subsection_id,
            section_flag=section_flag,
            document_flag=document_flag,
        )
    except ValueError as exc:
        raise GateInputError(str(exc)) from exc

    subs_by_id = {s.subsection_id: s for s in scope.all_subsections}
    subsection_results: list[dict[str, Any]] = []
    collected_defects: list[dict[str, Any]] = []
    gemini_api_called = False
    failed_stage: str | None = None

    if reports_dir is not None:
        reports_dir.mkdir(parents=True, exist_ok=True)

    # Phase 1: Run Stage 1 (`typst-lint check-authoring`) across all scoped subsections FIRST
    # so any syntax/authoring violation fails fast with 0 Gemini API calls while reporting all scoped Stage 1 defects.
    per_sub_meta: list[tuple[str, int, int, tuple[int, int] | None, dict[str, Any]]] = []
    any_s1_failed = False
    any_lex_failed = False
    for sid in scope.subsection_ids:
        sub_span = subs_by_id.get(sid)
        sub_ls = sub_span.line_start if sub_span else 1
        sub_le = sub_span.line_end if sub_span else 1
        if scope.lines is not None:
            clip_lo = max(scope.lines[0], sub_ls)
            clip_hi = min(scope.lines[1], sub_le)
            sub_eff_lines: tuple[int, int] | None = (clip_lo, clip_hi) if clip_lo <= clip_hi else scope.lines
            s1_lines = sub_eff_lines
        else:
            sub_eff_lines = None
            s1_lines = (sub_ls, sub_le)

        s1_summary, s1_defects = run_stage1_typst_lint(
            config,
            resolved_target,
            subsection_id=sid,
            line_range=s1_lines,
        )
        if reports_dir is not None:
            (reports_dir / f"typst-lint-{sid}.json").write_text(
                json.dumps(s1_summary["raw"], indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        if not s1_summary["passed"]:
            any_s1_failed = True
            collected_defects.extend(s1_defects)
        else:
            lex_summary, lex_defects = run_lexicon_preflight(
                config,
                resolved_target,
                repo_root=repo_root,
                explicit_lexicon=lexicon,
                subsection_id=sid,
                line_range=s1_lines,
            )
            if not lex_summary["passed"]:
                any_lex_failed = True
                collected_defects.extend(lex_defects)
                s1_summary["lexicon_failed"] = True
        per_sub_meta.append((sid, sub_ls, sub_le, sub_eff_lines, s1_summary))

    collected_warnings: list[dict[str, Any]] = []
    compile_result = None
    if check_compile and not (any_s1_failed or any_lex_failed):
        compiled_sha = sha256_file(resolved_target)
        compile_root = resolved_target.parent if source_snapshot is not None and standalone_themes else repo_root
        compile_defects = run_scoped_compile(
            config, resolved_target, compile_root, scope, replace_in_repo, compile_mode,
            verify_single_include=verify_book_input,
        )
        if sha256_file(resolved_target) != compiled_sha:
            raise GateInputError("Target changed during compile verification.")
        compile_result = {"passed": not compile_defects, "defect_count": len(compile_defects), "target_sha256": compiled_sha}
        if compile_defects:
            collected_defects.extend(compile_defects)
            failed_stage = "typst-compile"
    if any_s1_failed or any_lex_failed or failed_stage:
        failed_stage = failed_stage or ("typst-lint" if any_s1_failed else "math-lexicon")
        for sid, sub_ls, sub_le, sub_eff_lines, s1_summary in per_sub_meta:
            entry: dict[str, Any] = {
                "subsection_id": sid,
                "line_start": sub_ls,
                "line_end": sub_le,
                "passed": False,
                "stages": {
                    "typst_lint": _strip_raw_for_public(s1_summary),
                    "section_check": {"status": "skipped_fail_fast", "passed": False, "defect_count": 0},
                    "reader_check": {"status": "skipped_fail_fast", "passed": False, "defect_count": 0},
                },
            }
            if sub_eff_lines is not None:
                entry["scoped_lines"] = [sub_eff_lines[0], sub_eff_lines[1]]
            subsection_results.append(entry)
    else:
        par_results, par_defects, par_warnings, par_api, par_failed = _run_subsections_stage2_stage3_parallel(
            config,
            resolved_target,
            repo_root=repo_root,
            per_sub_meta=per_sub_meta,
            glossary=glossary,
            lexicon=lexicon,
            all_proof_paragraphs=all_proof_paragraphs,
            dry_run=dry_run,
            reports_dir=reports_dir,
            no_cache=no_cache,
            **source_context,
        )
        subsection_results.extend(par_results)
        collected_defects.extend(par_defects)
        collected_warnings.extend(par_warnings)
        gemini_api_called = gemini_api_called or par_api
        if par_failed is not None and failed_stage is None:
            failed_stage = par_failed

    all_subs_passed = len(subsection_results) == len(scope.subsection_ids) and all(
        r["passed"] for r in subsection_results
    )

    doc_public: dict[str, Any] | None = None
    output_pdfs: dict[str, str | None] = {"light": None, "dark": None}

    # Stage 4: Engine 2 Stage 2 (`document-check --theme both`) when all subsections pass
    if scope.document_stage and all_subs_passed:
        # Also run file-wide Stage 1 typst-lint + lexicon-check across the whole file
        full_s1, full_s1_defects = run_stage1_typst_lint(config, resolved_target)
        full_lex, full_lex_defects = (
            run_lexicon_preflight(config, resolved_target, repo_root=repo_root, explicit_lexicon=lexicon)
            if full_s1["passed"]
            else ({"passed": True}, [])
        )
        if not full_s1["passed"]:
            collected_defects.extend(full_s1_defects)
            failed_stage = "typst-lint"
            all_subs_passed = False
        elif not full_lex["passed"]:
            collected_defects.extend(full_lex_defects)
            failed_stage = "math-lexicon"
            all_subs_passed = False
        else:
            out_pdf_path = Path(output_pdf) if output_pdf else None
            out_dark_path = Path(output_dark_pdf) if output_dark_pdf else None
            # The document linter emits *both* PDFs through its book path.
            # Compile and evaluate the same source as the earlier stages.
            project = nullcontext((repo_root, replace_in_repo))
            if standalone_themes:
                main = repo_root / "main.typ"
                if replace_in_repo is not None or (main.exists() and logical_target != main):
                    raise GateInputError("Use the existing project's two-theme gate")
                project = standalone_book()
            with project as (layout_root, mounted):
                s4_summary, s4_defects, output_pdfs, s4_api = run_stage4_document_check(
                    config,
                    resolved_target,
                    repo_root=repo_root,
                    render_root=layout_root if standalone_themes else None,
                    replace_in_repo=mounted,
                    output_pdf=out_pdf_path,
                    output_dark_pdf=out_dark_path,
                    all_subsections=scope.all_subsections,
                    compile_mode="book" if standalone_themes else compile_mode,
                    lexicon=lexicon,
                    dry_run=dry_run,
                    logical_target=logical_target if source_snapshot is not None else None,
                    no_cache=no_cache,
                    verify_input=verify_book_input,
                    verify_single_include=verify_book_input,
                )
            gemini_api_called = gemini_api_called or s4_api
            if reports_dir is not None:
                (reports_dir / "document-check.json").write_text(
                    json.dumps(s4_summary["raw"], indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            if not s4_summary["passed"]:
                collected_defects.extend(s4_defects)
            elif s4_defects:
                collected_warnings.extend(s4_defects)
            doc_public = _strip_raw_for_public(s4_summary)
            if not s4_summary["passed"] and failed_stage is None:
                failed_stage = "typst-compile" if s4_summary.get("compile_error") else "document-check"

    overall_passed = all_subs_passed and (doc_public["passed"] if doc_public is not None else True)
    if dry_run and failed_stage not in ("typst-lint", "math-lexicon", "typst-compile"):
        overall_passed = True

    # Hard invariant: run_gate MUST NEVER return passed=False with empty repair_targets.
    if not overall_passed and not collected_defects:
        fb_sid = scope.subsection_ids[0] if scope.subsection_ids else "DOC"
        fb_ls, fb_le = _resolve_fallback_span(
            resolved_target,
            subsection_id=fb_sid if fb_sid != "DOC" else None,
            line_range=scope.lines,
            all_subsections=scope.all_subsections,
        )
        collected_defects.append(
            {
                "subsection_id": fb_sid,
                "block_id": fb_sid,
                "line_start": fb_ls,
                "line_end": fb_le,
                "engine": failed_stage or "section-check",
                "template_id": "S_exposition_density",
                "severity": "major",
                "defect_probability": 0.5,
                "confidence": 1.0,
                "prescription": (
                    f"Gate failed at {failed_stage or 'verification'} in {fb_sid} (L{fb_ls}-L{fb_le}); "
                    "expand compressed derivations, state purpose before equations, and ensure clean exposition."
                ),
            }
        )

    deduped_defects, repair_targets = consolidate_defects_and_repair_targets(collected_defects)
    deduped_warnings, _ = consolidate_defects_and_repair_targets(collected_warnings)
    deduped_warnings.sort(
        key=lambda w: (
            -float(w.get("defect_probability") or 0.0),
            str(w.get("subsection_id") or ""),
            int(w.get("line_start") or 0),
        )
    )

    semantic_cache = {"hits": 0, "misses": 0, "total": 0}
    cache_holders = [
        stage
        for entry in subsection_results
        for stage in (entry.get("stages") or {}).values()
        if isinstance(stage, dict)
    ]
    if isinstance(doc_public, dict):
        cache_holders.append(doc_public)
    for holder in cache_holders:
        stats = holder.get("cache_stats")
        if isinstance(stats, dict):
            for key in semantic_cache:
                semantic_cache[key] += int(stats.get(key) or 0)

    report = {
        "schema_version": 1,
        "tool_version": __version__,
        "command": "gate",
        "target_file": str(logical_target),
        "repo_root": str(repo_root),
        "scope": scope.to_dict(),
        "passed": overall_passed,
        "dry_run": bool(dry_run),
        "gemini_api_called": gemini_api_called,
        "semantic_cache_policy": "disabled" if no_cache else "enabled",
        "semantic_cache": semantic_cache,
        "failed_stage": None if overall_passed else failed_stage,
        "subsection_results": subsection_results,
        "document_result": doc_public,
        "output_pdfs": output_pdfs,
        "defect_count": len(deduped_defects),
        "defects": deduped_defects,
        "warning_count": len(deduped_warnings),
        "warnings": deduped_warnings,
        "repair_targets": repair_targets,
    }
    # This report never enters defect consolidation, retries, or repair routing.
    ranges = [scope.lines] if scope.lines else [
        (s.line_start, s.line_end) for s in scope.all_subsections if s.subsection_id in scope.subsection_ids
    ]
    report["reader_style"] = reader_policy.scoped(reader_policy.inspect_file(resolved_target, config), ranges)
    if source_snapshot is not None:
        report["source_snapshot"] = str(resolved_target)
    if compile_result is not None:
        if sha256_file(resolved_target) != compile_result["target_sha256"]:
            raise GateInputError("Target changed during compile verification; run the gate again.")
        report["compile_check"] = compile_result
    if not resolved_target.is_file() or sha256_file(resolved_target) != input_sha:
        raise GateInputError("Target changed during verification; run the gate again.")
    if reports_dir is not None:
        (reports_dir / "gate-summary.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    return report


def format_gate_human(report: dict[str, Any]) -> str:
    warnings = report.get("warnings") or []
    if report["passed"] and warnings:
        status = f"PASS ({len(warnings)} warning{'s' if len(warnings) != 1 else ''})"
    else:
        status = "PASS" if report["passed"] else f"FAIL ({report.get('failed_stage')})"
    sc = report["scope"]
    lines = [
        f"math-runner gate [{sc['mode']}] — {report['target_file']}",
        f"  Status: {status} | Subsections: {', '.join(sc['subsection_ids'])} | Gemini API Called: {report['gemini_api_called']}",
    ]
    if sc.get("lines"):
        lines.append(f"  Scoped Lines: L{sc['lines'][0]}-L{sc['lines'][1]}")
    for sub in report.get("subsection_results") or []:
        st = sub["stages"]
        s1 = st["typst_lint"]["status"]
        s2 = st["section_check"]["status"]
        s2_sc = st["section_check"].get("score")
        s3 = st["reader_check"]["status"]
        s3_sc = st["reader_check"].get("score")
        s2_txt = f"{s2} ({s2_sc:.3f})" if isinstance(s2_sc, (int, float)) else s2
        s3_txt = f"{s3} ({s3_sc:.3f})" if isinstance(s3_sc, (int, float)) else s3
        if "scored_paragraph_count" in st["reader_check"]:
            reader = st["reader_check"]
            s3_txt += (f" [{reader['scored_paragraph_count']} scored, {reader['skipped_paragraph_count']} skipped, "
                       f"{reader['advisory_only_count']} advisory only]")
            if reader["reader_tool_advisory"].get("error"):
                s3_txt += " [tool introduction advisory unavailable]"
        lines.append(
            f"  - {sub['subsection_id']} (L{sub['line_start']}-L{sub['line_end']}): "
            f"{'PASS' if sub['passed'] else 'FAIL'} | typst-lint={s1}, section-check={s2_txt}, reader-check={s3_txt}"
        )
    doc = report.get("document_result")
    if doc:
        lines.append(
            f"  - document-check: {'PASS' if doc['passed'] else 'FAIL'} (score={doc.get('score')}, "
            f"tier1={doc.get('tier1_math_gate_passed')}, severe_legibility={doc.get('severe_legibility_defect_count')})"
        )
    pdfs = report.get("output_pdfs") or {}
    if pdfs.get("light") or pdfs.get("dark"):
        lines.append(f"  Preview PDFs: light={pdfs.get('light')} | dark={pdfs.get('dark')}")
    targets = report.get("repair_targets") or []
    if targets:
        lines.append(f"  Repair Targets ({len(targets)}):")
        for t in targets:
            tids = ", ".join(t["template_ids"])
            lines.append(
                f"    - [{t['severity'].upper()}] {t['subsection_id']} {t['block_id']} "
                f"(L{t['line_start']}-L{t['line_end']}, {t['engine']}): {tids}"
            )
            for rx in t.get("prescriptions") or []:
                lines.append(f"        -> {rx}")
    else:
        lines.append("  Repair Targets: none")
    if warnings:
        lines.append(f"  Warnings ({len(warnings)}, non-blocking):")
        for w in warnings:
            prob = w.get("defect_probability")
            prob_txt = f" ({prob:.2f})" if isinstance(prob, (int, float)) else ""
            lines.append(
                f"    - [{str(w.get('severity', 'minor')).upper()}] {w.get('subsection_id')} {w.get('block_id')} "
                f"(L{w.get('line_start')}-L{w.get('line_end')}, {w.get('engine')}): {w.get('template_id')}{prob_txt}"
            )
            rx = w.get("prescription")
            if rx:
                lines.append(f"        -> {rx}")
    style = report.get("reader_style") or {}
    if style.get("status") == "unavailable":
        lines.append("  Local reader advice unavailable. Gate unchanged.")
    elif style.get("findings"):
        lines.append("  Local reader advice (optional)")
        locations = dict.fromkeys((x["line"], x["rule"]) for x in style["findings"])
        for line, key in list(locations)[:10]:
            lines.append(f"    L{line} [{key}] {style['guidance'][key]}")
        if len(locations) > 10 or style.get("truncated"):
            lines.append("    See study measure --structure for full evidence.")
    return "\n".join(lines)
