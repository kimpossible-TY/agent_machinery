import json
from pathlib import Path

import pytest

from math_agent_linter.cli import main
from math_agent_linter.engine.cache import DocumentDependencyIndex
from math_agent_linter.math_wiki import application_questions, inspect_cards, load_cards
from math_agent_linter.models import BlockSpan, ParsedDocument
from math_agent_linter.parser import parse_typst_file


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


def test_inline_inequalities_do_not_duplicate_a_wiki_label(book):
    source = book / "main.typ"
    source.write_text(source.read_text() + "\n$a<stationary>c$\n")
    assert load_cards(book)[0].label == "stationary"
    assert not inspect_cards(book)["changes"]


def test_author_context_and_stale_source(book, capsys):
    argv = ["wiki-context", "--repo-root", str(book), "--query", "first variation"]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)[0]["label"] == "stationary"
    assert main([*argv[:-1], "일차변분이 왜 0이지?"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["label"] == "stationary"
    (book / "main.typ").write_text("#theorem[Changed.] <stationary>")
    assert main(argv) == 2
    assert "stale theorem card stationary" in capsys.readouterr().err


def test_snapshot_uses_project_context_and_never_reads_live_manuscript_content(book, tmp_path, capsys):
    logical = book / "main.typ"
    snapshot = tmp_path / ".review" / "selected.typ"
    snapshot.parent.mkdir()
    snapshot.write_text("== Demo\n\n=== Proof\n\n" + logical.read_text()
                        + "\n#paragraph_tab\nApply @stationary and see @external-label and @live-only.\n")
    logical.write_text("#theorem[Changed externally.] <stationary>\n$ y = 5 $ <live-only>\n")
    (book / "other.typ").write_text("$ z = 4 $ <external-label>\n")
    (book / "rules/lexicon.yaml").write_text('domain_notes:\n  - "Preserve local terminology."\n')

    doc = parse_typst_file(snapshot, logical_target=logical)
    refs = {ref.target_key: ref.target_excerpt for ref in doc.references}
    assert "necessary for a minimum" in refs["stationary"]
    assert "z = 4" in refs["external-label"]
    assert refs["live-only"] is None
    assert "Preserve local terminology" in doc.lexicon_summary

    argv = ["section-check", str(snapshot), "--repo-root", str(book), "--dry-run", "--json"]
    assert main([*argv, "--logical-target", str(logical)]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"]
    assert main(argv) == 2
    assert "stale theorem card stationary" in capsys.readouterr().err

    # Relative and symlink logical paths still exclude the live manuscript itself.
    alias = book / "alias"
    alias.symlink_to(book, target_is_directory=True)
    original = Path.cwd()
    try:
        import os
        os.chdir(book.parent)
        rel_doc = parse_typst_file(snapshot, logical_target=Path(book.name) / "main.typ")
        link_doc = parse_typst_file(snapshot, logical_target=alias / "main.typ")
    finally:
        os.chdir(original)
    for doc in (rel_doc, link_doc):
        refs = {ref.target_key: ref.target_excerpt for ref in doc.references}
        assert refs["live-only"] is None
        assert "z = 4" in refs["external-label"]
        assert "necessary for a minimum" in refs["stationary"]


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


def test_comment_can_swallow_a_conclusion_without_changing_the_words(book, capsys):
    wiki = book / "rules/math-wiki.json"
    records = json.loads(wiki.read_text())
    statement = "#theorem[If $x > 0$. // Motivation.\nThen $1/x > 0$.\n]"
    records[0]["statement"] = statement
    wiki.write_text(json.dumps(records))
    source = book / "main.typ"
    source.write_text("\n\n" + statement + " <stationary>\n")
    assert load_cards(book)[0].statement == statement
    assert not inspect_cards(book)["changes"]

    changed = statement.replace("\nThen", " Then")
    source.write_text(changed + " <stationary>\n")
    assert main(["wiki-context", "--repo-root", str(book)]) == 2
    assert "stale theorem card" in capsys.readouterr().err
    change, = inspect_cards(book)["changes"]
    assert change["statement"] == changed


def test_wiki_inspect_extracts_the_replacement_under_the_same_label(book, capsys):
    source = book / "main.typ"
    statement = '#theorem(title: [Sufficient condition])[Convexity [on the domain].]'
    source.write_text(f'// #theorem[Old copy.] <other>\n\n{statement}\n<stationary>\n')
    assert main(["wiki-inspect", "--repo-root", str(book)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["changes"] == [{
        "label": "stationary", "source": "main.typ", "statement": statement, "line": 3,
    }]
    assert report["cards"][0]["statement"] != statement
    assert len(report["source_sha256"]["main.typ"]) == 64


@pytest.mark.parametrize(("source", "problem"), [
    ("// <stationary>\n", "missing_label"),
    ("#theorem[P.] <stationary>\n#theorem[Q.] <stationary>", "ambiguous_label"),
    ("== Heading <stationary>\n", "unsupported_statement"),
])
def test_wiki_inspect_requires_unambiguous_statement_anchor(book, source, problem, capsys):
    (book / "main.typ").write_text(source)
    assert main(["wiki-inspect", "--repo-root", str(book)]) == 0
    change, = json.loads(capsys.readouterr().out)["changes"]
    assert change["problem"] == problem
    assert "statement" not in change


def test_multiline_ref_is_not_a_second_theorem_definition(book, capsys):
    source = book / "main.typ"
    source.write_text(source.read_text() + "#ref(\n  <stationary>\n)\n")
    assert load_cards(book)[0].label == "stationary"
    assert main(["wiki-inspect", "--repo-root", str(book)]) == 0
    assert json.loads(capsys.readouterr().out)["changes"] == []
    baseline = (book / "rules/math-wiki.json").read_bytes()
    assert inspect_cards(book, baseline=baseline)["changes"] == []


def test_statement_suffix_cannot_certify_a_theorem(book):
    path = book / "rules/math-wiki.json"
    cards = json.loads(path.read_text())
    full = cards[0]["statement"]
    cards[0]["statement"] = "for a minimum.]"
    path.write_text(json.dumps(cards))
    with pytest.raises(ValueError, match="stale theorem card"):
        load_cards(book)
    assert inspect_cards(book)["changes"][0]["statement"] == full


@pytest.mark.parametrize("entry", ["rules", "rules/math-wiki.json", "main.typ"])
def test_reject_linked_wiki_components(book, entry):
    original = book / entry
    moved = original.rename(book / "moved")
    original.symlink_to(moved)
    for read in (load_cards, inspect_cards):
        with pytest.raises((ValueError, OSError)):
            read(book)


def test_reject_large_or_special_wiki_and_hide_invalid_values(book, capsys):
    import os
    path = book / "rules/math-wiki.json"
    path.write_text('["private-field-value"]')
    assert main(["wiki-inspect", "--repo-root", str(book)]) == 2
    assert "private-field-value" not in capsys.readouterr().err
    path.write_bytes(b"[]" + b" " * (2 * 1024 * 1024))
    with pytest.raises(ValueError, match="2 MiB"):
        load_cards(book)
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(ValueError, match="regular"):
        inspect_cards(book)
