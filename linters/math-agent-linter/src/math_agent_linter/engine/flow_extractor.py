"""Fractal purpose-driven causal flow (`role` + `gist`) extractor for Typst math notes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence

from pydantic import BaseModel, Field, ValidationError

from math_agent_linter.engine.decision_client import load_dotenv
from math_agent_linter.models import BlockSpan, ParsedDocument, ResolvedReference
from math_agent_linter.parser import build_tagged_text, parse_typst_file

CHAPTER_FLOW_SCHEMA_VERSION = 1
FLOW_EXTRACTOR_VERSION = "flow-v3"
DEFAULT_AGY_MODEL = "gemini-4-hydrogen-low"
DEFAULT_AGY_EFFORT = "low"
DEFAULT_GENAI_MODEL = "gemini-2.5-flash"
DEFAULT_FLOW_BATCH_SIZE = 4
DEFAULT_MAX_BATCH_CHARS = 24000
DEFAULT_AGY_TIMEOUT_SEC = 180
ENV_AGY_BIN = "MATH_AGENT_LINTER_AGY_BIN"
MIN_PROSE_WORDS_WITHOUT_THEOREMS = 15

FlowRole = Literal[
    "motivation",
    "gap",
    "setup",
    "tool",
    "move",
    "result",
    "example",
]

_FOOTNOTE_PREFIX = "#footnote["
_LEVEL2_HEADING_RE = re.compile(r"^==[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_TRAILING_LABEL_RE = re.compile(r"\s*<[A-Za-z][A-Za-z0-9_:-]*>\s*$")
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


class FlowExtractionError(RuntimeError):
    """Raised when chapter flow extraction or backend invocation fails."""


class FlowNode(BaseModel):
    """A fractal motivation-driven causal flow node (`beat` or nested `proof_step`)."""

    id: str
    kind: Literal["beat", "proof_step"]
    role: FlowRole
    title: str
    lines: tuple[int, int]
    anchor_block_ids: list[str] = Field(default_factory=list)
    label: str | None = None
    gist: str
    refs: list[str] = Field(default_factory=list)
    children: list[FlowNode] = Field(default_factory=list)


FlowNode.model_rebuild()


class SectionFlow(BaseModel):
    """Extracted logical flow for a single Typst subsection."""

    section_id: str
    subsection_id: str
    title: str
    lines: tuple[int, int]
    content_sha256: str
    summary: str
    nodes: list[FlowNode] = Field(default_factory=list)


class FileFlow(BaseModel):
    """Extracted logical flow for one `.typ` file."""

    file: str
    title: str
    file_sha256: str
    sections: list[SectionFlow] = Field(default_factory=list)


class ChapterFlowMap(BaseModel):
    """Top-level JSON contract written to `.lagrangian/chapter-flow.json`."""

    schema_version: int = CHAPTER_FLOW_SCHEMA_VERSION
    extractor_version: str = FLOW_EXTRACTOR_VERSION
    backend: str
    model: str
    lang: Literal["en"] = "en"
    generated_at: str
    files: list[FileFlow] = Field(default_factory=list)


class ExtractedProofStep(BaseModel):
    """Non-recursive structured output for one proof sub-step."""

    role: FlowRole
    title: str
    anchor_block_ids: list[str] = Field(default_factory=list)
    gist: str


class ExtractedFlowBeat(BaseModel):
    """Non-recursive structured output for one logical beat in a subsection."""

    role: FlowRole
    title: str
    anchor_block_ids: list[str] = Field(default_factory=list)
    gist: str
    proof_steps: list[ExtractedProofStep] = Field(default_factory=list)


class ExtractedSectionFlow(BaseModel):
    """Non-recursive structured output for one subsection."""

    section_id: str
    summary: str
    beats: list[ExtractedFlowBeat] = Field(default_factory=list)


class BatchFlowExtractionResponse(BaseModel):
    """Batch structured JSON response expected from extraction backends."""

    sections: list[ExtractedSectionFlow] = Field(default_factory=list)


@dataclass(frozen=True)
class SectionCandidate:
    """Deterministic intermediate representation of one extractable subsection."""

    section_id: str
    file: str
    file_title: str
    file_sha256: str
    subsection_id: str
    title: str
    lines: tuple[int, int]
    content_sha256: str
    block_map: dict[str, BlockSpan]
    blocks_ordered: list[BlockSpan]
    references: list[ResolvedReference]
    tagged_input: str


@dataclass(frozen=True)
class FlowExtractionStats:
    """Execution statistics for `extract_chapter_flow`."""

    files_scanned: int
    files_emitted: int
    sections_found: int
    reused: int
    extracted: int
    batches: int
    total_beats: int
    total_proof_steps: int
    written: bool


@dataclass(frozen=True)
class FlowExtractionResult:
    """Result returned by `extract_chapter_flow`."""

    flow_map: ChapterFlowMap
    out_path: Path
    stats: FlowExtractionStats


class FlowExtractorBackend(Protocol):
    """Backend protocol producing `ExtractedSectionFlow`s for a batch of sections."""

    backend_name: str
    model_name: str

    def extract_batch(
        self, sections: Sequence[SectionCandidate]
    ) -> list[ExtractedSectionFlow]: ...


def _normalize_text_for_hash(text: str) -> str:
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip(" \t") for line in s.split("\n")).strip()


def compute_content_sha256(text: str) -> str:
    """Return stable SHA-256 hex digest for normalized Typst text."""
    return hashlib.sha256(_normalize_text_for_hash(text).encode("utf-8")).hexdigest()


def clean_title(raw_title: str | None) -> str:
    """Strip `#footnote[...]` annotations, trailing `<label>`, and extra whitespace."""
    if not raw_title:
        return ""
    out: list[str] = []
    i = 0
    n = len(raw_title)
    while i < n:
        if raw_title.startswith(_FOOTNOTE_PREFIX, i):
            j = i + len(_FOOTNOTE_PREFIX)
            depth = 1
            while j < n and depth > 0:
                ch = raw_title[j]
                if ch == "\\":
                    j += 2
                    continue
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                j += 1
            i = j
            continue
        out.append(raw_title[i])
        i += 1
    cleaned = " ".join("".join(out).split()).strip()
    return _TRAILING_LABEL_RE.sub("", cleaned).strip()


def _extract_file_title(text: str, file_path: Path) -> str:
    m = _LEVEL2_HEADING_RE.search(text)
    if m:
        cleaned = clean_title(m.group(1))
        if cleaned:
            return cleaned
    return file_path.stem


def _resolve_repo_root(target: Path, repo_root: Path | None) -> Path | None:
    if repo_root is not None:
        return repo_root.resolve()
    resolved = target.resolve()
    start_dir = resolved if resolved.is_dir() else resolved.parent
    for cand in (start_dir, *list(start_dir.parents)[:4]):
        if (cand / "main.typ").is_file():
            return cand
    return start_dir if resolved.is_dir() else None


def _rel_file_path(file_path: Path, repo_root: Path | None) -> str:
    resolved = file_path.resolve()
    if repo_root is not None:
        try:
            return resolved.relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            pass
    return resolved.name


def discover_typst_files(target: Path) -> list[Path]:
    """Return sorted `.typ` files for a file path or directory tree."""
    resolved = target.resolve()
    if resolved.is_file():
        return [resolved]
    if resolved.is_dir():
        files: list[Path] = []
        for path in sorted(resolved.rglob("*.typ")):
            rel_parts = path.relative_to(resolved).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            files.append(path)
        return files
    raise FileNotFoundError(f"Target path not found: {target}")


def _build_section_block_index(slice_blocks: Sequence[BlockSpan]) -> str:
    lines: list[str] = ["Block index (cite ONLY these block IDs in anchor_block_ids):"]
    for blk in slice_blocks:
        if blk.kind == "B":
            btype = blk.metadata.get("block_type", "block")
            title = clean_title(blk.metadata.get("title"))
            has_proof = bool(blk.metadata.get("has_proof"))
            tag = blk.metadata.get("tag")
            extra = f" title={title!r}" if title else ""
            if has_proof:
                p_ls = blk.metadata.get("proof_line_start")
                p_le = blk.metadata.get("proof_line_end")
                extra += f" has_proof=True proof_lines=L{p_ls}:L{p_le}"
            if tag:
                extra += f" label=<{tag}>"
            lines.append(
                f"  - {blk.block_id} [B/{btype}] L{blk.line_start}:L{blk.line_end}{extra}"
            )
        elif blk.kind == "P":
            in_proof = bool(blk.metadata.get("in_proof"))
            in_stmt = bool(blk.metadata.get("in_statement"))
            if in_proof:
                parent_id = blk.metadata.get("parent_block_id")
                lines.append(
                    f"  - {blk.block_id} [P/in_proof parent={parent_id}] L{blk.line_start}:L{blk.line_end}"
                )
            elif not in_stmt:
                lines.append(
                    f"  - {blk.block_id} [P/prose] L{blk.line_start}:L{blk.line_end}"
                )
        elif blk.kind in ("E", "V"):
            in_proof = bool(blk.metadata.get("in_proof"))
            if not in_proof:
                lines.append(
                    f"  - {blk.block_id} [{blk.kind}] L{blk.line_start}:L{blk.line_end}"
                )
    return "\n".join(lines)


def collect_section_candidates_from_document(
    doc: ParsedDocument,
    file_text: str,
    *,
    rel_file: str,
    file_title: str,
) -> list[SectionCandidate]:
    """Extract deterministic subsection candidates from one `ParsedDocument`."""
    file_sha = compute_content_sha256(file_text)
    s_blocks = sorted(
        (b for b in doc.blocks if b.kind == "S"),
        key=lambda b: (b.line_start, b.line_end),
    )
    candidates: list[SectionCandidate] = []

    for s_blk in s_blocks:
        sub_id = s_blk.subsection_id
        slice_blocks = sorted(
            (
                b
                for b in doc.blocks
                if b.kind != "S" and b.subsection_id == sub_id
            ),
            key=lambda b: (b.line_start, b.line_end, b.block_id),
        )
        b_blocks = [b for b in slice_blocks if b.kind == "B"]
        p_blocks = [b for b in slice_blocks if b.kind == "P"]
        prose_words = sum(int(p.metadata.get("word_count", 0)) for p in p_blocks)

        if len(b_blocks) == 0 and prose_words < MIN_PROSE_WORDS_WITHOUT_THEOREMS:
            continue

        slice_refs = [r for r in doc.references if r.subsection_id == sub_id]
        raw_title = clean_title(s_blk.metadata.get("title"))
        section_title = raw_title or file_title or sub_id
        section_id = f"{rel_file}::{sub_id}"
        block_index = _build_section_block_index(slice_blocks)
        tagged_body = build_tagged_text(
            file_text,
            slice_blocks,
            references=slice_refs,
            line_range=(s_blk.line_start, s_blk.line_end),
        )
        tagged_input = f"{block_index}\n\n{tagged_body}"

        candidates.append(
            SectionCandidate(
                section_id=section_id,
                file=rel_file,
                file_title=file_title,
                file_sha256=file_sha,
                subsection_id=sub_id,
                title=section_title,
                lines=(s_blk.line_start, s_blk.line_end),
                content_sha256=compute_content_sha256(s_blk.text),
                block_map={b.block_id: b for b in slice_blocks},
                blocks_ordered=slice_blocks,
                references=slice_refs,
                tagged_input=tagged_input,
            )
        )

    return candidates


def collect_section_candidates(
    target: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> tuple[list[SectionCandidate], set[str], Path | None]:
    """Parse one `.typ` file or a directory tree into subsection candidates."""
    target_path = Path(target)
    resolved_root = _resolve_repo_root(
        target_path, Path(repo_root) if repo_root is not None else None
    )
    files = discover_typst_files(target_path)
    all_candidates: list[SectionCandidate] = []
    processed_files: set[str] = set()

    for file_path in files:
        rel_file = _rel_file_path(file_path, resolved_root)
        processed_files.add(rel_file)
        file_text = file_path.read_text(encoding="utf-8")
        file_title = _extract_file_title(file_text, file_path)
        doc = parse_typst_file(
            file_path,
            mode="document-check",
            repo_root=resolved_root,
        )
        all_candidates.extend(
            collect_section_candidates_from_document(
                doc,
                file_text,
                rel_file=rel_file,
                file_title=file_title,
            )
        )

    return all_candidates, processed_files, resolved_root


def build_flow_extraction_prompt(sections: Sequence[SectionCandidate]) -> str:
    """Build a self-contained English prompt for extracting motivation-driven causal flows."""
    lines: list[str] = [
        "You are building a scannable, motivation-driven causal flow map (like a living Table of Contents) for mathematical Typst notes.",
        "Every beat and proof step must be declarative (NO artificial rhetorical questions) yet strictly PURPOSE-BEFORE-OPERATION: never write bare action summaries ('Define X', 'Compute Y', 'Diagonalize P(D)') without stating WHY the step is taken or what mathematical payoff/problem it addresses.",
        "",
        "Strict requirements:",
        "1. Write ALL output text strictly in English (use standard math notation or plain Unicode where helpful).",
        "2. Do NOT inspect or modify any files on disk; every needed tagged source block is included below.",
        "3. Return ONLY JSON matching the output schema, with exactly one entry in `sections` for every `section_id` listed below.",
        "4. Roles (`role`) to classify each beat or proof step by its genuine function in the argument:",
        "   - `motivation`: why a new problem, viewpoint, or shift in framework is needed.",
        "   - `gap`: an obstruction, breakdown, or counterexample showing where a previous/naive approach fails.",
        "   - `setup`: definitions, notation, or problem formulation introduced for a specific purpose.",
        "   - `tool`: an auxiliary lemma, identity, or estimate built to unlock a subsequent step.",
        "   - `move`: a key derivation or transformation and the simplification/reduction it achieves.",
        "   - `result`: a main theorem, proposition, or payoff characterization.",
        "   - `example`: a concrete PDE, operator, or special case testing or illustrating the mechanism.",
        "5. Writing `gist` — Purpose-Before-Operation Causal Spine (CRITICAL):",
        "   - Write 1 cohesive declarative English sentence connecting `[driving purpose / structural reason / prior gap] -> [key definition, operation, or result and its payoff]`.",
        "   - FORBIDDEN: starting with unmotivated bare imperatives/descriptions like 'Define the full symbol...', 'Show F P(D) F^{-1} = M_p...', or 'Apply Green's identity...' that omit WHY.",
        "   - Contrast examples:",
        "     * BAD (`setup`): \"Define the full symbol p(ξ) and principal symbol p_m(ξ) for P(D).\"",
        "     * GOOD (`setup`): \"To upgrade the leading-order oscillatory test into an exact Fourier law without discarding lower-order terms, record all orders in the full symbol p(ξ) alongside p_m(ξ).\"",
        "     * BAD (`move`): \"Define the multiplication operator M_p and show F P(D) F^{-1} = M_p, diagonalizing P(D).\"",
        "     * GOOD (`move`): \"Because constant coefficients do not mix frequencies, decouple P(D) at each ξ into pointwise multiplication (F P(D) F^{-1} = M_p) to turn solving P(D)u = f into algebraic division by p(ξ).\"",
        "     * BAD (`gap`): \"Variable coefficients give a convolution.\"",
        "     * GOOD (`gap`): \"Testing whether this extends to variable coefficients, p_α(x) D^α u transforms into a convolution p̂_α * (ξ^α û) that couples frequencies and blocks pointwise diagonalization.\"",
        "     * BAD (`move` in proof): \"Apply Green's second identity on the annulus Ω_{ε,R}.\"",
        "     * GOOD (`move` in proof): \"Because Φ_n is singular at 0, excise B_ε(0) and apply Green's second identity on Ω_{ε,R} to push Δ onto the smooth test function φ and isolate the inner boundary flux as ε → 0.\"",
        "6. For each section:",
        "   - `section_id`: copy the exact `section_id` verbatim.",
        "   - `summary`: 1 crisp causal sentence capturing why this subsection opens, how it progresses, and where it lands.",
        "   - `beats`: split the subsection into fine-grained logical beats in reading order so consecutive `gist` sentences read top-to-bottom as a connected causal chain.",
        "     For each beat: provide `{role, title, anchor_block_ids, gist, proof_steps}` using exact block IDs from that section's Block Index.",
        "   - `proof_steps`: whenever a beat includes a non-trivial `#proof[...]` with multiple proof paragraphs (`[P../in_proof]`), decompose the proof into sequential `proof_steps` using the exact same purpose-before-operation `{role, title, anchor_block_ids, gist}` rule citing the proof's `[P..]` IDs. For beats without proofs or trivial 1-paragraph proofs, set `proof_steps` to `[]`.",
        "",
        "=== SUBSECTIONS ===",
    ]

    for idx, sec in enumerate(sections, start=1):
        lines.append(f"\n--- Section {idx} ---")
        lines.append(f"section_id: {sec.section_id}")
        lines.append(f"file: {sec.file} (file_title: {sec.file_title})")
        lines.append(f"subsection_id: {sec.subsection_id}")
        lines.append(f"title: {sec.title}")
        lines.append(f"lines: L{sec.lines[0]}:L{sec.lines[1]}")
        lines.append(sec.tagged_input)

    return "\n".join(lines)


def _strip_code_fences(text: str) -> str:
    m = _FENCE_RE.match(text)
    return m.group(1).strip() if m else text.strip()


def _try_decode_json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        cleaned = _strip_code_fences(value)
        if not cleaned.startswith("{"):
            return None
        try:
            parsed = json.loads(cleaned)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _looks_like_flow_response(obj: Mapping[str, Any]) -> bool:
    return isinstance(obj.get("sections"), list)


def parse_agy_flow_stdout(stdout: str) -> BatchFlowExtractionResponse:
    """Parse `agy --output-format json` stdout into `BatchFlowExtractionResponse`."""
    objects: list[dict[str, Any]] = []
    stripped = stdout.strip()
    whole: Any = None
    if stripped:
        try:
            whole = json.loads(stripped)
        except ValueError:
            whole = None

    if isinstance(whole, dict):
        objects.append(whole)
    elif isinstance(whole, list):
        for item in whole:
            if isinstance(item, dict):
                objects.append(item)
    else:
        for raw_line in stdout.splitlines():
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                objects.append(obj)

    structured: dict[str, Any] | None = None
    for obj in objects:
        if _looks_like_flow_response(obj):
            structured = obj
            continue
        for key in (
            "structured_output",
            "structuredOutput",
            "result",
            "response",
            "output",
            "message",
            "data",
        ):
            candidate = _try_decode_json_object(obj.get(key))
            if candidate and _looks_like_flow_response(candidate):
                structured = candidate

    if structured is None:
        tail = stripped[-400:] if stripped else "<empty>"
        raise FlowExtractionError(
            f"agy output did not contain a valid BatchFlowExtractionResponse JSON payload (tail: {tail!r})"
        )

    try:
        return BatchFlowExtractionResponse.model_validate(structured)
    except ValidationError as exc:
        raise FlowExtractionError(
            f"Invalid BatchFlowExtractionResponse from agy: {exc}"
        ) from exc


def resolve_agy_bin(explicit: str | None = None) -> str:
    """Resolve the `agy` CLI executable path."""
    if explicit:
        return explicit
    env_bin = os.environ.get(ENV_AGY_BIN, "").strip()
    if env_bin:
        return env_bin
    default_local = Path.home() / ".local" / "bin" / "agy"
    if default_local.is_file() and os.access(default_local, os.X_OK):
        return str(default_local)
    found = shutil.which("agy")
    if found:
        return found
    raise FlowExtractionError(
        "Could not locate `agy` executable; set MATH_AGENT_LINTER_AGY_BIN or pass --backend genai."
    )


def _inline_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline `$defs` references so strict CLI schema validators accept Pydantic schemas."""
    defs = schema.get("$defs")
    if not isinstance(defs, dict) or not defs:
        return schema

    def _resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                def_name = ref[len("#/$defs/") :]
                if def_name in defs:
                    merged = dict(_resolve(defs[def_name]))
                    for k, v in node.items():
                        if k != "$ref":
                            merged[k] = _resolve(v)
                    return merged
            return {k: _resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [_resolve(item) for item in node]
        return node

    resolved = _resolve(schema)
    assert isinstance(resolved, dict)
    return resolved


class AgyFlowBackend:
    """Batch flow extractor calling the local `agy` CLI."""

    backend_name = "agy"

    def __init__(
        self,
        *,
        model: str = DEFAULT_AGY_MODEL,
        effort: str | None = DEFAULT_AGY_EFFORT,
        timeout_sec: int = DEFAULT_AGY_TIMEOUT_SEC,
        agy_bin: str | None = None,
        cwd: Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.model_name = model
        self.effort = effort
        self.timeout_sec = timeout_sec
        self.agy_bin = agy_bin
        self.cwd = cwd
        self._runner = runner or subprocess.run

    def build_command(self, prompt: str, schema_path: Path) -> list[str]:
        exe = resolve_agy_bin(self.agy_bin)
        argv = [
            exe,
            "--output-format",
            "json",
            "--model",
            self.model_name,
        ]
        if self.effort and self.effort not in ("default", "model-defined"):
            argv.extend(["--effort", self.effort])
        argv.extend(
            [
                "--mode",
                "plan",
                "--disable-slash-commands",
                "--json-schema",
                str(schema_path),
                "--print-timeout",
                f"{self.timeout_sec}s",
                f"--print={prompt}",
            ]
        )
        return argv

    def extract_batch(
        self, sections: Sequence[SectionCandidate]
    ) -> list[ExtractedSectionFlow]:
        prompt = build_flow_extraction_prompt(sections)
        schema = _inline_json_schema(BatchFlowExtractionResponse.model_json_schema())
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".schema.json",
            delete=True,
        ) as tmp:
            json.dump(schema, tmp, indent=2)
            tmp.flush()
            argv = self.build_command(prompt, Path(tmp.name))
            try:
                proc = self._runner(
                    argv,
                    cwd=str(self.cwd) if self.cwd else None,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_sec + 30,
                    check=False,
                )
            except OSError as exc:
                raise FlowExtractionError(f"Failed to execute agy CLI: {exc}") from exc
            except subprocess.TimeoutExpired as exc:
                raise FlowExtractionError(
                    f"agy CLI timed out after {self.timeout_sec}s"
                ) from exc

        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise FlowExtractionError(
                f"agy CLI exited with code {proc.returncode}: {err_msg}"
            )
        parsed = parse_agy_flow_stdout(proc.stdout or "")
        return parsed.sections


class GenAIFlowBackend:
    """Batch flow extractor calling `google.genai` `generate_content` directly."""

    backend_name = "genai"

    def __init__(
        self,
        *,
        model: str = DEFAULT_GENAI_MODEL,
        client: Any | None = None,
    ) -> None:
        self.model_name = model
        self._client = client

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        load_dotenv()
        from google import genai  # type: ignore[import-untyped]

        self._client = genai.Client()
        return self._client

    def extract_batch(
        self, sections: Sequence[SectionCandidate]
    ) -> list[ExtractedSectionFlow]:
        from google.genai import types  # type: ignore[import-untyped]

        client = self._ensure_client()
        prompt = build_flow_extraction_prompt(sections)
        resp = client.models.generate_content(
            model=self.model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=BatchFlowExtractionResponse,
            ),
        )
        raw_text = getattr(resp, "text", None)
        if not raw_text:
            raise FlowExtractionError("google.genai returned empty text response.")
        try:
            parsed = BatchFlowExtractionResponse.model_validate_json(
                _strip_code_fences(raw_text)
            )
        except ValidationError as exc:
            raise FlowExtractionError(
                f"Invalid BatchFlowExtractionResponse from google.genai: {exc}"
            ) from exc
        return parsed.sections


class MockFlowBackend:
    """Deterministic offline backend for `--dry-run` and unit tests."""

    backend_name = "mock"

    def __init__(self, *, model: str = "mock-flow-extractor") -> None:
        self.model_name = model
        self.calls: list[list[str]] = []

    def extract_batch(
        self, sections: Sequence[SectionCandidate]
    ) -> list[ExtractedSectionFlow]:
        self.calls.append([s.section_id for s in sections])
        results: list[ExtractedSectionFlow] = []
        for sec in sections:
            top_blocks = [
                b
                for b in sec.blocks_ordered
                if b.kind == "B"
                or (
                    b.kind == "P"
                    and not b.metadata.get("in_proof")
                    and not b.metadata.get("in_statement")
                )
            ]
            proof_ps_by_parent: dict[str, list[BlockSpan]] = {}
            for b in sec.blocks_ordered:
                if b.kind == "P" and b.metadata.get("in_proof"):
                    pid = str(b.metadata.get("parent_block_id") or "")
                    if pid:
                        proof_ps_by_parent.setdefault(pid, []).append(b)

            b_blocks = [b for b in top_blocks if b.kind == "B"]
            beats: list[ExtractedFlowBeat] = []
            if b_blocks:
                for b_blk in b_blocks:
                    b_type = str(b_blk.metadata.get("block_type") or "result")
                    b_title = clean_title(b_blk.metadata.get("title")) or b_blk.block_id
                    if b_type in ("definition", "note"):
                        role: FlowRole = "setup"
                    elif b_type in ("theorem", "proposition"):
                        role = "result"
                    else:
                        role = "tool"
                    p_children = proof_ps_by_parent.get(b_blk.block_id, [])
                    steps: list[ExtractedProofStep] = []
                    if len(p_children) >= 2:
                        for s_idx, p_blk in enumerate(p_children, start=1):
                            steps.append(
                                ExtractedProofStep(
                                    role="move",
                                    title=f"Proof step {s_idx}",
                                    anchor_block_ids=[p_blk.block_id],
                                    gist=f"To advance {b_title}, carry out derivation step {s_idx} in {p_blk.block_id}.",
                                )
                            )
                    beats.append(
                        ExtractedFlowBeat(
                            role=role,
                            title=b_title,
                            anchor_block_ids=[b_blk.block_id],
                            gist=f"To progress through {sec.title}, establish {b_type} {b_title}.",
                            proof_steps=steps,
                        )
                    )
            else:
                anchors = [b.block_id for b in top_blocks] or [
                    b.block_id for b in sec.blocks_ordered[:2]
                ]
                beats.append(
                    ExtractedFlowBeat(
                        role="setup",
                        title=sec.title,
                        anchor_block_ids=anchors,
                        gist=f"To frame {sec.title}, develop its core mathematical setup.",
                        proof_steps=[],
                    )
                )

            results.append(
                ExtractedSectionFlow(
                    section_id=sec.section_id,
                    summary=f"Dry-run summary for {sec.title}.",
                    beats=beats,
                )
            )
        return results


def _clamp_lines(span: tuple[int, int], bounds: tuple[int, int]) -> tuple[int, int]:
    lo = max(bounds[0], min(span[0], bounds[1]))
    hi = max(lo, min(span[1], bounds[1]))
    return (lo, hi)


def _resolve_anchors(
    anchor_ids: Sequence[str],
    block_map: Mapping[str, BlockSpan],
    bounds: tuple[int, int],
    fallback: tuple[int, int],
) -> tuple[list[str], tuple[int, int], str | None]:
    valid_ids: list[str] = []
    seen: set[str] = set()
    for bid in anchor_ids:
        if bid in block_map and bid not in seen:
            seen.add(bid)
            valid_ids.append(bid)
    if not valid_ids:
        return ([], fallback, None)

    ls = min(block_map[bid].line_start for bid in valid_ids)
    le = max(block_map[bid].line_end for bid in valid_ids)
    label: str | None = None
    for bid in valid_ids:
        tag = block_map[bid].metadata.get("tag")
        if tag:
            label = str(tag)
            break
    return (valid_ids, _clamp_lines((ls, le), bounds), label)


def _refs_in_span(
    references: Sequence[ResolvedReference], span: tuple[int, int]
) -> list[str]:
    lo, hi = span
    return sorted({r.target_key for r in references if lo <= r.line_start <= hi})


def _find_proof_block_for_beat(
    cand: SectionCandidate,
    beat_anchors: Sequence[str],
    beat_lines: tuple[int, int],
) -> BlockSpan | None:
    for bid in beat_anchors:
        blk = cand.block_map.get(bid)
        if blk is not None and blk.kind == "B" and blk.metadata.get("has_proof"):
            return blk
    for blk in cand.blocks_ordered:
        if (
            blk.kind == "B"
            and blk.metadata.get("has_proof")
            and beat_lines[0] <= blk.line_start <= beat_lines[1]
            and beat_lines[0] <= blk.line_end <= beat_lines[1]
        ):
            return blk
    return None


def _materialize_section_flow(
    cand: SectionCandidate,
    extracted: ExtractedSectionFlow,
) -> SectionFlow:
    beat_nodes: list[FlowNode] = []

    for b_idx, raw_beat in enumerate(extracted.beats, start=1):
        beat_id = f"{cand.section_id}::beat-{b_idx}"
        valid_beat_ids, beat_lines, beat_label = _resolve_anchors(
            raw_beat.anchor_block_ids,
            cand.block_map,
            cand.lines,
            cand.lines,
        )
        proof_blk = _find_proof_block_for_beat(cand, valid_beat_ids, beat_lines)
        proof_fallback = beat_lines
        proof_end_line: int | None = None
        last_proof_p_id: str | None = None
        if proof_blk is not None:
            p_ls = proof_blk.metadata.get("proof_line_start")
            p_le = proof_blk.metadata.get("proof_line_end")
            if p_ls is not None and p_le is not None:
                proof_fallback = _clamp_lines((int(p_ls), int(p_le)), cand.lines)
                proof_end_line = proof_fallback[1]
            proof_ps = [
                b
                for b in cand.blocks_ordered
                if b.kind == "P"
                and b.metadata.get("in_proof")
                and b.metadata.get("parent_block_id") == proof_blk.block_id
            ]
            if proof_ps:
                last_proof_p_id = proof_ps[-1].block_id

        step_nodes: list[FlowNode] = []
        num_steps = len(raw_beat.proof_steps)
        for s_idx, raw_step in enumerate(raw_beat.proof_steps, start=1):
            step_id = f"{beat_id}::step-{s_idx}"
            valid_step_ids, step_lines, step_label = _resolve_anchors(
                raw_step.anchor_block_ids,
                cand.block_map,
                cand.lines,
                proof_fallback,
            )
            if (
                s_idx == num_steps
                and proof_end_line is not None
                and step_lines[1] < proof_end_line
                and (
                    (last_proof_p_id is not None and last_proof_p_id in valid_step_ids)
                    or proof_blk is not None
                )
            ):
                # Extend final proof step across trailing #flowbox / math blocks inside #proof[...]
                if last_proof_p_id is None or last_proof_p_id in valid_step_ids:
                    step_lines = (step_lines[0], proof_end_line)

            step_nodes.append(
                FlowNode(
                    id=step_id,
                    kind="proof_step",
                    role=raw_step.role,
                    title=raw_step.title.strip() or f"Step {s_idx}",
                    lines=step_lines,
                    anchor_block_ids=valid_step_ids,
                    label=step_label,
                    gist=raw_step.gist.strip(),
                    refs=_refs_in_span(cand.references, step_lines),
                    children=[],
                )
            )

        beat_nodes.append(
            FlowNode(
                id=beat_id,
                kind="beat",
                role=raw_beat.role,
                title=raw_beat.title.strip() or f"Beat {b_idx}",
                lines=beat_lines,
                anchor_block_ids=valid_beat_ids,
                label=beat_label,
                gist=raw_beat.gist.strip(),
                refs=_refs_in_span(cand.references, beat_lines),
                children=step_nodes,
            )
        )

    return SectionFlow(
        section_id=cand.section_id,
        subsection_id=cand.subsection_id,
        title=cand.title,
        lines=cand.lines,
        content_sha256=cand.content_sha256,
        summary=extracted.summary.strip(),
        nodes=beat_nodes,
    )


def _shift_flow_node(
    node: FlowNode,
    line_delta: int,
    bounds: tuple[int, int],
) -> FlowNode:
    shifted = _clamp_lines(
        (node.lines[0] + line_delta, node.lines[1] + line_delta),
        bounds,
    )
    return node.model_copy(
        update={
            "lines": shifted,
            "children": [
                _shift_flow_node(child, line_delta, bounds) for child in node.children
            ],
        }
    )


def _reuse_section_with_shift(
    prev: SectionFlow,
    cand: SectionCandidate,
) -> SectionFlow | None:
    def still_current(node: FlowNode) -> bool:
        # Block numbers are assigned across the whole file. Inserting a theorem
        # upstream can invalidate even a byte-identical subsection or proof.
        if node.anchor_block_ids:
            ids, span, label = _resolve_anchors(
                node.anchor_block_ids, cand.block_map, cand.lines, node.lines
            )
            if ids != node.anchor_block_ids or label != node.label or span[0] != node.lines[0]:
                return False
            # The final step may include trailing material up to the end of its proof.
            if span[1] != node.lines[1] and not (
                node.kind == "proof_step" and span[1] < node.lines[1]
            ):
                return False
        return node.refs == _refs_in_span(cand.references, node.lines) and all(
            still_current(child) for child in node.children
        )

    line_delta = cand.lines[0] - prev.lines[0]
    shifted_nodes = [
        _shift_flow_node(node, line_delta, cand.lines) for node in prev.nodes
    ]
    if not all(still_current(node) for node in shifted_nodes):
        return None
    return SectionFlow(
        section_id=cand.section_id,
        subsection_id=cand.subsection_id,
        title=cand.title,
        lines=cand.lines,
        content_sha256=cand.content_sha256,
        summary=prev.summary,
        nodes=shifted_nodes,
    )


def chunk_section_candidates(
    sections: Sequence[SectionCandidate],
    *,
    batch_size: int = DEFAULT_FLOW_BATCH_SIZE,
    max_batch_chars: int = DEFAULT_MAX_BATCH_CHARS,
) -> list[list[SectionCandidate]]:
    """Group sections into batches bounded by both item count and prompt character budget."""
    eff_size = max(1, int(batch_size))
    eff_chars = max(1, int(max_batch_chars))
    batches: list[list[SectionCandidate]] = []
    current: list[SectionCandidate] = []
    current_chars = 0

    for sec in sections:
        sec_chars = len(sec.tagged_input)
        if current and (
            len(current) >= eff_size or current_chars + sec_chars > eff_chars
        ):
            batches.append(current)
            current = [sec]
            current_chars = sec_chars
        else:
            current.append(sec)
            current_chars += sec_chars

    if current:
        batches.append(current)
    return batches


def load_existing_flow_map(out_path: Path) -> ChapterFlowMap | None:
    """Load an existing `.lagrangian/chapter-flow.json` if present and compatible."""
    try:
        raw = out_path.read_text(encoding="utf-8")
        flow_map = ChapterFlowMap.model_validate_json(raw)
    except (FileNotFoundError, ValueError, ValidationError):
        return None
    except OSError as exc:
        raise FlowExtractionError(f"Unable to read existing flow map: {out_path}") from exc
    if flow_map.schema_version != CHAPTER_FLOW_SCHEMA_VERSION:
        return None
    return flow_map


@contextmanager
def _flow_output_lock(out: Path):
    """Serialize only the final read/merge/replace, never the model requests."""
    out.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import msvcrt

        with out.with_name(f".{out.name}.lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        # The directory inode stays stable across atomic replacement of out.
        fd = os.open(out.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _compatible_files(flow_map: ChapterFlowMap | None) -> dict[str, FileFlow]:
    if flow_map is None or flow_map.extractor_version != FLOW_EXTRACTOR_VERSION or flow_map.lang != "en":
        return {}
    return {entry.file: entry for entry in flow_map.files}


def _write_flow_map_atomically(out_path: Path, flow_map: ChapterFlowMap) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    payload = flow_map.model_dump_json(indent=2) + "\n"
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=out_path.parent, prefix=f".{out_path.name}.tmp.", delete=False
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(payload)
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _extract_batch_with_single_retry(
    backend: FlowExtractorBackend,
    batch: Sequence[SectionCandidate],
) -> dict[str, ExtractedSectionFlow]:
    items = backend.extract_batch(batch)
    by_id: dict[str, ExtractedSectionFlow] = {item.section_id: item for item in items}
    missing = [sec for sec in batch if sec.section_id not in by_id]
    if missing:
        retry_items = backend.extract_batch(missing)
        for item in retry_items:
            by_id[item.section_id] = item
        still_missing = [sec.section_id for sec in batch if sec.section_id not in by_id]
        if still_missing:
            raise FlowExtractionError(
                f"Backend {backend.backend_name} omitted section_ids after retry: {', '.join(still_missing)}"
            )
    return by_id


def extract_chapter_flow(
    target: str | Path,
    *,
    out_path: str | Path,
    repo_root: str | Path | None = None,
    backend: FlowExtractorBackend | None = None,
    batch_size: int = DEFAULT_FLOW_BATCH_SIZE,
    max_batch_chars: int = DEFAULT_MAX_BATCH_CHARS,
    force: bool = False,
    dry_run: bool = False,
) -> FlowExtractionResult:
    """Extract or incrementally update `.lagrangian/chapter-flow.json` for `target`."""
    out = Path(out_path)
    candidates, processed_files, _ = collect_section_candidates(
        target,
        repo_root=repo_root,
    )

    existing = _compatible_files(load_existing_flow_map(out))
    existing_sections_by_id = {
        sec.section_id: sec for file_flow in existing.values() for sec in file_flow.sections
    }

    reused_sections: dict[str, SectionFlow] = {}
    queued: list[SectionCandidate] = []

    for cand in candidates:
        prev = existing_sections_by_id.get(cand.section_id)
        if not force and prev is not None and prev.content_sha256 == cand.content_sha256:
            shifted = _reuse_section_with_shift(prev, cand)
            if shifted is not None:
                reused_sections[cand.section_id] = shifted
                continue
        queued.append(cand)

    active_backend: FlowExtractorBackend
    if backend is not None:
        active_backend = backend
    elif dry_run:
        active_backend = MockFlowBackend()
    else:
        active_backend = AgyFlowBackend()

    batches = chunk_section_candidates(
        queued,
        batch_size=batch_size,
        max_batch_chars=max_batch_chars,
    )
    extracted_by_id: dict[str, ExtractedSectionFlow] = {}
    for batch in batches:
        extracted_by_id.update(_extract_batch_with_single_retry(active_backend, batch))

    sections_by_file: dict[str, list[SectionFlow]] = {}
    file_meta: dict[str, tuple[str, str]] = {}
    for cand in candidates:
        file_meta[cand.file] = (cand.file_title, cand.file_sha256)
        sec_flow = (
            reused_sections[cand.section_id]
            if cand.section_id in reused_sections
            else _materialize_section_flow(cand, extracted_by_id[cand.section_id])
        )
        sections_by_file.setdefault(cand.file, []).append(sec_flow)

    updated_files: list[FileFlow] = []
    for rel_file, sec_list in sections_by_file.items():
        if not sec_list:
            continue
        f_title, f_sha = file_meta[rel_file]
        updated_files.append(
            FileFlow(
                file=rel_file,
                title=f_title,
                file_sha256=f_sha,
                sections=sec_list,
            )
        )

    with nullcontext() if dry_run else _flow_output_lock(out):
        latest = existing if dry_run else _compatible_files(load_existing_flow_map(out))
        replacements = {entry.file: entry for entry in updated_files}
        for name in processed_files:
            if latest.get(name) != existing.get(name) and latest.get(name) != replacements.get(name):
                raise FlowExtractionError(f"Concurrent flow update for {name}, retry with the current map")
        preserved = [entry for name, entry in latest.items() if name not in processed_files]
        merged_files = sorted(preserved + updated_files, key=lambda f: f.file)
        flow_map = ChapterFlowMap(
            schema_version=CHAPTER_FLOW_SCHEMA_VERSION,
            extractor_version=FLOW_EXTRACTOR_VERSION,
            backend=active_backend.backend_name,
            model=active_backend.model_name,
            lang="en",
            generated_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            files=merged_files,
        )
        if not dry_run:
            _write_flow_map_atomically(out, flow_map)
    written = not dry_run

    total_beats = 0
    total_proof_steps = 0
    for f_flow in merged_files:
        for s_flow in f_flow.sections:
            total_beats += len(s_flow.nodes)
            for node in s_flow.nodes:
                total_proof_steps += len(node.children)

    stats = FlowExtractionStats(
        files_scanned=len(processed_files),
        files_emitted=len(merged_files),
        sections_found=len(candidates),
        reused=len(reused_sections),
        extracted=len(queued),
        batches=len(batches),
        total_beats=total_beats,
        total_proof_steps=total_proof_steps,
        written=written,
    )
    return FlowExtractionResult(flow_map=flow_map, out_path=out, stats=stats)


__all__ = [
    "AgyFlowBackend",
    "BatchFlowExtractionResponse",
    "CHAPTER_FLOW_SCHEMA_VERSION",
    "ChapterFlowMap",
    "DEFAULT_AGY_EFFORT",
    "DEFAULT_AGY_MODEL",
    "DEFAULT_AGY_TIMEOUT_SEC",
    "DEFAULT_FLOW_BATCH_SIZE",
    "DEFAULT_GENAI_MODEL",
    "DEFAULT_MAX_BATCH_CHARS",
    "ENV_AGY_BIN",
    "ExtractedFlowBeat",
    "ExtractedProofStep",
    "ExtractedSectionFlow",
    "FLOW_EXTRACTOR_VERSION",
    "FileFlow",
    "FlowExtractionError",
    "FlowExtractionResult",
    "FlowExtractionStats",
    "FlowExtractorBackend",
    "FlowNode",
    "FlowRole",
    "GenAIFlowBackend",
    "MIN_PROSE_WORDS_WITHOUT_THEOREMS",
    "MockFlowBackend",
    "SectionCandidate",
    "SectionFlow",
    "build_flow_extraction_prompt",
    "chunk_section_candidates",
    "clean_title",
    "collect_section_candidates",
    "collect_section_candidates_from_document",
    "compute_content_sha256",
    "discover_typst_files",
    "extract_chapter_flow",
    "load_existing_flow_map",
    "parse_agy_flow_stdout",
    "resolve_agy_bin",
]
