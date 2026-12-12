import json

import pytest

from math_agent_linter.cli import main
from math_agent_linter.engine.cache import DocumentDependencyIndex
from math_agent_linter.math_wiki import application_questions, load_cards
from math_agent_linter.models import BlockSpan, ParsedDocument


@pytest.fixture
def book(tmp_path):
    statement = "#theorem[Stationarity is necessary for a minimum.]"
    (tmp_path / "main.typ").write_text(statement + " <stationary>\n")
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules/math-wiki.json").write_text(json.dumps([dict(
        label="stationary", source="main.typ", statement=statement,
        assumptions=["differentiable", "local minimum"], conclusion="stationary",
        aliases=["first variation", "일차변분"],
    )]))
    return tmp_path


def test_author_context_and_stale_source(book, capsys):
    argv = ["wiki-context", "--repo-root", str(book), "--query", "first variation"]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)[0]["label"] == "stationary"
    assert main([*argv[:-1], "일차변분이 왜 0이지?"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["label"] == "stationary"
    (book / "main.typ").write_text("#theorem[Changed.] <stationary>")
    assert main(argv) == 2
    assert "stale theorem card stationary" in capsys.readouterr().err


def test_application_evidence_scope_and_cache(book):
    text = "A minimum follows from the first variation vanishing."
    block = BlockSpan(block_id="P1", kind="P", subsection_id="S01", line_start=3,
                      line_end=3, text=text)
    doc = ParsedDocument(target_path="draft.typ", mode="section-check", tagged_text=text,
                         blocks=[block])
    cards = load_cards(book)
    assert not application_questions(doc, cards, (4, 6))
    (premise,) = application_questions(doc, cards, (2, 3))
    assert set(premise.criteria) == {"compatible", "converse", "missing_premise"}
    assert "main.typ <stationary>" in premise.prescription and text in premise.prescription
    key = DocumentDependencyIndex(doc).compute_key(premise, model="test")
    doc.tagged_text = "Assume a local minimum.\n" + text
    assert key != DocumentDependencyIndex(doc).compute_key(premise, model="test")


@pytest.mark.parametrize(("choice", "advice"), [
    ("compatible", None),
    ("converse", "reversed implication"),
    ("missing_premise", "each hypothesis"),
])
def test_application_diagnosis(book, choice, advice):
    from math_agent_linter.engine.scorer import score_document
    from math_agent_linter.models import DecisionAnswer

    text = "Apply @stationary to this functional."
    block = BlockSpan(block_id="P1", kind="P", subsection_id="S01", line_start=5,
                      line_end=5, text=text)
    doc = ParsedDocument(target_path="draft.typ", mode="section-check", tagged_text=text,
                         blocks=[block])
    (question,) = application_questions(doc, load_cards(book), None)
    answer = DecisionAnswer(key=question.key, qtype="choice", choice=choice,
                            probabilities={choice: 1.0})
    report = score_document(doc, [question], {question.key: answer})
    if advice is None:
        assert not report.defects
    else:
        (defect,) = report.defects
        assert defect.line_start == 5
        assert advice in defect.prescription and text in defect.prescription
