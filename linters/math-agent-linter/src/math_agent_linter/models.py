"""Pydantic v2 data contracts for math-agent-linter (SPEC.md Section 4)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

BlockKind = Literal["S", "B", "E", "P", "R", "V"]
EvaluationMode = Literal["section-check", "document-check", "reader-check"]
QuestionType = Literal["noul", "choice", "score"]
QuestionDirection = Literal["router", "requirement", "defect", "scale", "balance", "application"]
DefectSeverity = Literal["critical", "major", "minor"]


class BlockSpan(BaseModel):
    """A semantically tagged block extracted from a Typst source file."""

    block_id: str
    kind: BlockKind
    subsection_id: str
    line_start: int
    line_end: int
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class ResolvedReference(BaseModel):
    """A local or cross-project reference paired with its resolved target excerpt."""

    block_id: str
    subsection_id: str
    line_start: int
    line_end: int
    ref_syntax: str
    target_key: str
    target_excerpt: str | None = None
    context_text: str


class QuantitativeSignals(BaseModel):
    """Deterministic Python-computed structural density signals."""

    subsection_metrics: dict[str, dict[str, float]] = Field(default_factory=dict)
    subsection_density_ratio_tail_vs_head: float | None = None
    tail_collapse_warning: bool = False


class ParsedDocument(BaseModel):
    """Output of the Typst AST/block parser consumed by the evaluation engine."""

    target_path: str
    mode: EvaluationMode | Literal["math-review"]
    tagged_text: str
    blocks: list[BlockSpan] = Field(default_factory=list)
    references: list[ResolvedReference] = Field(default_factory=list)
    glossary_summary: str = ""
    lexicon_summary: str = ""
    reader_advisory_passages: list[BlockSpan] = Field(default_factory=list)
    deterministic_defects: list[DefectItem] = Field(default_factory=list)
    quantitative_signals: QuantitativeSignals = Field(
        default_factory=QuantitativeSignals
    )


class QuestionSpec(BaseModel):
    """A single Decisions API evaluation question bound to a tagged block."""

    key: str
    block_id: str
    template_id: str
    qtype: QuestionType
    instructions: str
    criteria: dict[str, str] | list[str] | None = None
    group: str
    direction: QuestionDirection
    is_tier1: bool = False
    multimodal_only: bool = False
    prescription: str = ""


class DecisionAnswer(BaseModel):
    """Normalized answer returned by gemini-decision-2 for one QuestionSpec."""

    key: str
    qtype: QuestionType
    noul: float | None = None
    choice: str | None = None
    score: float | None = None
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float = 1.0


class DefectItem(BaseModel):
    """Actionable diagnostic item produced when a block fails a check."""

    subsection_id: str = "S00"
    block_id: str
    line_start: int
    line_end: int
    template_id: str
    severity: DefectSeverity
    defect_probability: float
    confidence: float
    prescription: str


class EvaluationReport(BaseModel):
    """Final structured evaluation report for section-check, document-check, or reader-check."""

    mode: EvaluationMode
    target_path: str
    overall_score: float
    passed: bool
    tier1_math_gate_passed: bool
    quantitative_signals: QuantitativeSignals
    subsection_scores: dict[str, float] = Field(default_factory=dict)
    defects: list[DefectItem] = Field(default_factory=list)
    low_confidence_review_flags: list[dict[str, Any]] = Field(default_factory=list)
    raw_answers: dict[str, DecisionAnswer] = Field(default_factory=dict)
    api_called: bool = False
    scoped_line_range: tuple[int, int] | None = None
    scoped_score: float | None = None
    scoped_passed: bool | None = None
    scoped_defects: list[DefectItem] = Field(default_factory=list)
    reader_paragraphs: list[dict[str, Any]] = Field(default_factory=list)
    reader_tool_advisory: dict[str, Any] = Field(default_factory=dict)
    gate_verdict: dict[str, Any] = Field(default_factory=dict)
    cache_stats: dict[str, int] = Field(default_factory=dict)


__all__ = [
    "BlockKind",
    "BlockSpan",
    "DecisionAnswer",
    "DefectItem",
    "DefectSeverity",
    "EvaluationMode",
    "EvaluationReport",
    "ParsedDocument",
    "QuantitativeSignals",
    "QuestionDirection",
    "QuestionSpec",
    "QuestionType",
    "ResolvedReference",
]
