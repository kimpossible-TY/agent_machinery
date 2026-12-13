"""The tool introduction advisory is independent of scoring and repair eligibility."""
from math_agent_linter.engine import DecisionClient, MockGenAIClient, evaluate_document
from math_agent_linter.engine.cache import DecisionCache
from math_agent_linter.parser import parse_typst_text


def parse(directory, reason):
    return parse_typst_text(
        f"== Topic\n=== Boundary\n\n#paragraph_tab\n{reason}\n\n"
        "#paragraph_tab\nWe now introduce the boundary kernel.\n",
        target_path="source.typ", repo_root=directory, mode="reader-check",
        subsection_id="S01", line_range=(8, 8),
    )


def test_warning_on_unselected_prose_is_nonblocking_and_depends_on_lead_in(tmp_path):
    doc = parse(tmp_path, "Our previous integral solves the equation.")
    assert not doc.blocks
    block, = doc.reader_advisory_passages
    assert "previous integral" in block.metadata["reader_lead_in"]
    key = f"{block.block_id}__P_tool_introduction"
    api = MockGenAIClient(overrides={key: {
        "type": "choice", "choice": "missing", "probabilities": {"missing": 0.96},
        "confidence": 0.96,
    }})
    with DecisionCache(tmp_path / "cache.sqlite") as cache:
        client = DecisionClient(client=api, cache=cache)
        report = evaluate_document(doc, decision_client=client)
        assert report.passed and report.defects == [] and report.reader_paragraphs == []
        row, = report.reader_tool_advisory["paragraphs"]
        assert row["hard_check_status"] == "not_selected"
        assert row["verdict"] == "missing" and row["suggestion"]
        assert evaluate_document(doc, decision_client=client).reader_tool_advisory["cache_stats"]["hits"] == 1
        revised = parse(tmp_path, "The kernel itself must vanish at both walls for every source.")
        assert evaluate_document(revised, decision_client=client).reader_tool_advisory["cache_stats"]["misses"] == 1


def test_advisory_failure_leaves_core_verdict_and_marks_unavailable(tmp_path, monkeypatch):
    client = DecisionClient(client=MockGenAIClient(), no_cache=True)
    evaluate = client.evaluate

    def fail_advice(doc, questions, **kwargs):
        if any(q.template_id == "P_tool_introduction" for q in questions):
            raise TimeoutError("advisory failed")
        return evaluate(doc, questions, **kwargs)

    monkeypatch.setattr(client, "evaluate", fail_advice)
    result = evaluate_document(parse(tmp_path, "We have just chosen a basis."), decision_client=client)
    assert result.passed and not result.defects
    assert result.reader_tool_advisory["error"] == "TimeoutError"
    assert result.reader_tool_advisory["paragraphs"][0]["verdict"] == "unavailable"


def test_failed_transport_records_attempt_without_claiming_a_success(tmp_path):
    class SlowTransport:
        def create(self, **kwargs):
            raise TimeoutError("advisory failed")

    client = DecisionClient(client=SlowTransport(), no_cache=True)
    report = evaluate_document(parse(tmp_path, "A known basis."), decision_client=client)
    assert report.passed
    assert report.reader_tool_advisory["request_attempted"] is True
    assert report.reader_tool_advisory["error"] == "TimeoutError"
