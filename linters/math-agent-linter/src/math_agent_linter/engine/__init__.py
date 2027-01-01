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
from math_agent_linter.engine.flow_extractor import (
    CHAPTER_FLOW_SCHEMA_VERSION,
    DEFAULT_AGY_EFFORT,
    DEFAULT_AGY_MODEL,
    DEFAULT_AGY_TIMEOUT_SEC,
    DEFAULT_FLOW_BATCH_SIZE,
    DEFAULT_GENAI_MODEL,
    DEFAULT_MAX_BATCH_CHARS,
    ENV_AGY_BIN,
    FLOW_EXTRACTOR_VERSION,
    MIN_PROSE_WORDS_WITHOUT_THEOREMS,
    AgyFlowBackend,
    BatchFlowExtractionResponse,
    ChapterFlowMap,
    ExtractedFlowBeat,
    ExtractedProofStep,
    ExtractedSectionFlow,
    FileFlow,
    FlowExtractionError,
    FlowExtractionResult,
    FlowExtractionStats,
    FlowExtractorBackend,
    FlowNode,
    FlowRole,
    GenAIFlowBackend,
    MockFlowBackend,
    SectionCandidate,
    SectionFlow,
    build_flow_extraction_prompt,
    chunk_section_candidates,
    clean_title,
    collect_section_candidates,
    collect_section_candidates_from_document,
    compute_content_sha256,
    discover_typst_files,
    extract_chapter_flow,
    load_existing_flow_map,
    parse_agy_flow_stdout,
    resolve_agy_bin,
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
from math_agent_linter.engine.reader_advisory import assess_tool_introductions
from math_agent_linter.engine.scorer import (
    validate_scoring_range,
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
    validate_scoring_range(doc, line_range)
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
    core_request_attempted = bool(client.last_request_attempted)
    report = score_document(
        doc,
        q_list,
        answers,
        config=scoring_config,
        line_range=line_range,
    )
    report.api_called = core_request_attempted
    if doc.mode == "reader-check":
        core_stats = dict(client.last_cache_stats)
        report.reader_tool_advisory = assess_tool_introductions(doc, report, client, line_range)
        report.api_called = core_request_attempted or bool(
            report.reader_tool_advisory.get("request_attempted")
        )
        # Existing cache statistics describe the scored questions; advisory statistics are separate.
        client.last_cache_stats = core_stats
        client.last_request_attempted = core_request_attempted
    return report


__all__ = [
    "AgyFlowBackend",
    "BatchFlowExtractionResponse",
    "CHAPTER_FLOW_SCHEMA_VERSION",
    "CORE_MAJOR_TEMPLATES",
    "ChapterFlowMap",
    "DECISIONS_API_VERSION",
    "DEFAULT_AGY_EFFORT",
    "DEFAULT_AGY_MODEL",
    "DEFAULT_AGY_TIMEOUT_SEC",
    "DEFAULT_DECISION_MODEL",
    "DEFAULT_FLOW_BATCH_SIZE",
    "DEFAULT_GENAI_MODEL",
    "DEFAULT_MAX_BATCH_CHARS",
    "DecisionClient",
    "DecisionsResourceProtocol",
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
    "GenAIClientProtocol",
    "GenAIFlowBackend",
    "MIN_PROSE_WORDS_WITHOUT_THEOREMS",
    "MockDecisionsResource",
    "MockFlowBackend",
    "MockGenAIClient",
    "RenderError",
    "RenderedArtifact",
    "SEVERITY_RANK",
    "ScoringConfig",
    "SectionCandidate",
    "SectionFlow",
    "aggregate_subsection_scores",
    "build_decision_input",
    "build_flow_extraction_prompt",
    "chunk_section_candidates",
    "clean_title",
    "collect_section_candidates",
    "collect_section_candidates_from_document",
    "compile_typst_to_pdf",
    "compute_content_sha256",
    "discover_font_paths",
    "discover_typst_files",
    "encode_file_base64",
    "evaluate_document",
    "extract_chapter_flow",
    "extract_section_heading",
    "find_section_page_range",
    "fork_typst_sources",
    "linear_percentile",
    "load_dotenv",
    "load_existing_flow_map",
    "load_pdf_as_artifact",
    "parse_agy_flow_stdout",
    "pdf_to_png_pages",
    "render_section_excerpt",
    "render_typst_document",
    "resolve_agy_bin",
    "score_document",
    "slice_pdf_pages",
]
