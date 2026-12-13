"""Non-blocking feedback on the motivation for introducing a mathematical tool."""
from math_agent_linter.catalog import QuestionTemplate
from math_agent_linter.engine.decision_client import DecisionClient
from math_agent_linter.models import EvaluationReport, ParsedDocument

TOOL_INTRODUCTION = QuestionTemplate(
    template_id="P_tool_introduction", group="P", qtype="choice", direction="router",
    instructions_template=(
        "Read the lead-in and target [{block_id}]. At the first introduction of a mathematical "
        "method, construction, or representation, can a reader trace a specific step from the "
        "existing problem to choosing this tool? Judge the text, not an expert's ability to "
        "supply an unstated reason. Naming the goal and announcing a technique for it alone "
        "does not supply that step. Extracting and naming an object from a previous formula is "
        "also an introduction: distinguish being able to read off its formula from knowing why "
        "one wants that object for the problem. Credit a concise explanation, including one already given "
        "in the lead-in. A displayed formula can demonstrate the connection. Ignore style and length."
    ),
    criteria={
        "missing": "A new tool is introduced and the text leaves the choice unexplained.",
        "explained": "The constraint, calculation or obstruction in the text explains this choice.",
        "not_applicable": "No new mathematical tool is being introduced here, or this is a routine continuation.",
    },
)

PRESCRIPTION = "Explain which constraint or calculation leads from the current problem to this tool."


def assess_tool_introductions(
    doc: ParsedDocument, report: EvaluationReport, client: DecisionClient,
    line_range: tuple[int, int] | None = None,
) -> dict:
    core = {row["block_id"]: row for row in report.reader_paragraphs}
    passages = [p for p in doc.reader_advisory_passages
                if line_range is None or (p.line_start <= line_range[1] and p.line_end >= line_range[0])]
    criteria = TOOL_INTRODUCTION.criteria
    rows = []
    cache_stats = {"hits": 0, "misses": 0, "total": 0}
    request_attempted = False
    error = None
    # Bound the shared Decisions input on whole-subsection runs.
    for offset in range(0, len(passages), 8):
        batch = passages[offset:offset + 8]
        excerpts = [
            f"Lead-in for [{b.block_id}]:\n{b.metadata['reader_lead_in']}\nTarget [{b.block_id}]:\n{b.text}"
            for b in batch
        ]
        packet = ParsedDocument(target_path=doc.target_path, mode="reader-check", blocks=batch,
                                tagged_text="\n\n".join(excerpts))
        questions = [TOOL_INTRODUCTION.instantiate(b.block_id) for b in batch]
        answers = {}
        if error is None:
            try:
                answers = client.evaluate(packet, questions)
                for key in cache_stats:
                    cache_stats[key] += client.last_cache_stats[key]
            except Exception as exc:
                # A failed advisory request must not veto an already computed gate.
                error = type(exc).__name__
            finally:
                request_attempted |= client.last_request_attempted
        for b, spec in zip(batch, questions):
            answer = answers.get(spec.key)
            verdict = answer.choice if answer and answer.choice in criteria else "unavailable"
            hard = core.get(b.block_id)
            hard_status = "not_selected"
            if hard is not None:
                hard_status = "skipped" if hard.get("skipped") else "scored"
            row = {
                "block_id": b.block_id, "subsection_id": b.subsection_id,
                "line_start": b.line_start, "line_end": b.line_end,
                "verdict": verdict, "hard_check_status": hard_status,
            }
            if verdict == "missing":
                row["suggestion"] = PRESCRIPTION
                row["confidence"] = answer.confidence
                row["missing_probability"] = (answer.probabilities or {}).get("missing", answer.confidence)
            rows.append(row)
    return {"paragraphs": rows, "cache_stats": cache_stats, "error": error,
            "request_attempted": request_attempted}
