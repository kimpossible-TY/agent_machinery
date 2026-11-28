"""Evaluation engine connecting catalog, renderer, Decisions API client, and scorer."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from math_agent_linter.catalog import build_questions
from math_agent_linter.engine.decision_client import (
    DECISIONS_API_VERSION,
    DEFAULT_DECISION_MODEL,
    DecisionClient,
    DecisionsResourceProtocol,
    GenAIClientProtocol,
    MockDecisionsResource,
    MockGenAIClient,
    build_decision_input,
    load_dotenv,
)
from math_agent_linter.engine.renderer import (
    RenderError,
    RenderedArtifact,
    compile_typst_to_pdf,
    discover_font_paths,
    encode_file_base64,
    extract_section_heading,
    find_section_page_range,
    fork_typst_sources,
    load_pdf_as_artifact,
    pdf_to_png_pages,
    render_section_excerpt,
    render_typst_document,
    slice_pdf_pages,
)
from math_agent_linter.engine.scorer import (
    CORE_MAJOR_TEMPLATES,
    SEVERITY_RANK,
    ScoringConfig,
    aggregate_subsection_scores,
    linear_percentile,
    score_document,
)
from math_agent_linter.models import EvaluationReport, ParsedDocument, QuestionSpec


def evaluate_document(
    doc: ParsedDocument,
    *,
    decision_client: DecisionClient | None = None,
    media_blocks: Sequence[Mapping[str, Any]] | None = None,
    glossary_text: str | None = None,
    include_multimodal: bool | None = None,
    scoring_config: ScoringConfig | None = None,
    questions: Sequence[QuestionSpec] | None = None,
    line_range: tuple[int, int] | None = None,
) -> EvaluationReport:
    """Run full question generation, Decisions API evaluation, and scoring."""
    use_multimodal = (
        bool(media_blocks) if include_multimodal is None else include_multimodal
    )
    q_list = (
        list(questions)
        if questions is not None
        else build_questions(doc, include_multimodal=use_multimodal)
    )
    client = decision_client or DecisionClient()
    answers = client.evaluate(
        doc,
        q_list,
        media_blocks=media_blocks,
        glossary_text=glossary_text,
    )
    return score_document(
        doc,
        q_list,
        answers,
        config=scoring_config,
        line_range=line_range,
    )


__all__ = [
    "CORE_MAJOR_TEMPLATES",
    "DECISIONS_API_VERSION",
    "DEFAULT_DECISION_MODEL",
    "DecisionClient",
    "DecisionsResourceProtocol",
    "GenAIClientProtocol",
    "MockDecisionsResource",
    "MockGenAIClient",
    "RenderError",
    "RenderedArtifact",
    "SEVERITY_RANK",
    "ScoringConfig",
    "aggregate_subsection_scores",
    "build_decision_input",
    "compile_typst_to_pdf",
    "discover_font_paths",
    "encode_file_base64",
    "evaluate_document",
    "extract_section_heading",
    "find_section_page_range",
    "fork_typst_sources",
    "linear_percentile",
    "load_dotenv",
    "load_pdf_as_artifact",
    "pdf_to_png_pages",
    "render_section_excerpt",
    "render_typst_document",
    "score_document",
    "slice_pdf_pages",
]
