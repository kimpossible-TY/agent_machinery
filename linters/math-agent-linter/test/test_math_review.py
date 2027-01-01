"""Offline checks for advisory review. No personal cases or API keys are required."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from math_agent_linter import cli
from math_agent_linter.parser.references import _scan_reference_occurrences
from math_agent_linter.review import pairs
from math_agent_linter.review.engine import Plan, ReviewError, digest, load_json, select_lines
from math_agent_linter.review.impact import impact
from math_agent_linter.review.pairs import calibrate_style, compare
from math_agent_linter.review.reading import read_passages


@pytest.mark.parametrize("other", [.06999, .07, .075, .07999, .08, .085, .095, .10, .10001, .105, .11, .11001])
def test_math_review_choice_sum_legacy_float_behavior(other):
    from math_agent_linter.review.engine import _validated

    probs = {"yes": .91, "no": other}
    answer = {"type": "choice", "choice": "yes", "confidence": .91, "probabilities": probs}
    if other in (.085, .095):
        assert _validated(answer, probs) == ("yes", .91)
    else:
        with pytest.raises(ReviewError):
            _validated(answer, probs)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False))
    return path


def fixture(tmp_path, preview, values):
    return write(tmp_path / "answers.json", {
        "request_sha256": preview["request_sha256"],
        "answers": dict(zip(preview["options"], values, strict=True)),
    })


def vote(labels, selected, confidence=.94):
    probabilities = {k: confidence if k == selected else (1-confidence)/(len(labels)-1) for k in labels}
    return dict(type="choice", probabilities=probabilities, choice=selected, confidence=confidence)


class Fake:
    def __init__(self, mutate=None):
        self.calls = []
        self.mutate = mutate

    def create(self, *, model, input, questions):
        self.calls.append((model, input, questions))
        answers = {key: vote(q["criteria"], next(iter(q["criteria"]))) for key, q in questions.items()}
        if self.mutate:
            self.mutate(answers)
        return {"answers": answers, "usage": {"total_tokens": 100}}


def data(report, n=0):
    return json.loads(report["requests"][n]["input"].split("\n", 1)[1])


@pytest.fixture
def passages(tmp_path):
    return (write(tmp_path / "original.typ", "Private start\nOriginal proof\nPrivate end"),
            write(tmp_path / "after.typ", "Revised proof"))


@pytest.mark.parametrize("args", [["--live"], ["--decision-file", "missing.json"]])
def test_conflicting_preview_options_precede_source_access(args, capsys):
    assert cli.main(["review", "compare", "missing.typ", "gone.typ", "--preview-model",
                     "gemini-decision-1", *args, "--json"]) == 2
    assert "offline previews" in json.loads(capsys.readouterr().out)["error"]


def test_python_review_validates_options_before_sources(tmp_path):
    missing = tmp_path / "missing"
    for fn, paths in ((compare, (missing, missing)), (impact, (missing,)),
                      (read_passages, (missing,)), (calibrate_style, (missing,))):
        with pytest.raises(ReviewError, match="offline previews"):
            fn(*paths, preview_model="gemini-decision-1", live=True)


def test_packet_limit_precedes_fixture_access(monkeypatch, passages, tmp_path):
    with pytest.raises(ReviewError, match="no longer matches"):
        compare(*passages, decision_file=tmp_path / "missing.json", expect_request_sha256="bad")
    monkeypatch.setattr("math_agent_linter.review.engine.MAX_INPUT_BYTES", 1)
    with pytest.raises(ReviewError, match="packet too large"):
        compare(*passages, decision_file=tmp_path / "missing.json")


def test_archived_preview_shows_original_packets(passages, capsys):
    assert cli.main(["review", "compare", *map(str, passages), "--preview-model", "gemini-decision-1",
                     "--show-input"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["call_count"] == 0 and report["requests"]
    assert all(packet["model"] == "gemini-decision-1" for packet in report["requests"])


def test_blind_comparison_preview_and_replay(tmp_path, passages, monkeypatch):
    opts = dict(before_lines="2:2", seed=35)
    p = compare(*passages, **opts, show_input=True, cache_dir=tmp_path / "cache")
    assert p["status"] == "preview" and p["request_count"] == 3 and p["call_count"] == 0
    assert not (tmp_path / "cache").exists()
    assert "Private" not in str(p["requests"]) and str(tmp_path) not in str(p)
    a, b = (data(p, i)["pair_0"] for i in (0, 1))
    assert a["A"] == b["B"] and a["B"] == b["A"]
    assert list(a) == ["A", "B"]
    assert set(data(p, 2)) == {"original", "revised"}
    votes = []
    for x in (a, b):
        votes += ["a" if x["A"] == "Revised proof" else "b", "different"]
    votes += ["lost", "preserved", "changed", "not_applicable"]
    assert p["model"] == "gemini-decision-2"
    legacy = compare(*passages, **opts, preview_model="gemini-decision-1")
    assert legacy["request_sha256"] != p["request_sha256"]
    saved = fixture(tmp_path, legacy, votes)
    assert compare(*passages, **opts, decision_file=saved)["model"] == legacy["model"]
    write(saved, dict(json.loads(saved.read_text()), model=None))
    assert compare(*passages, **opts, decision_file=saved)["model"] == legacy["model"]
    write(saved, dict(json.loads(saved.read_text()), model=legacy["model"]))
    versions = []
    original = Plan.payloads

    def count_build(plan, model):
        versions.append(model)
        return original(plan, model)

    monkeypatch.setattr(Plan, "payloads", count_build)
    assert compare(*passages, **opts, decision_file=saved)["model"] == legacy["model"]
    with pytest.raises(ReviewError):
        compare(*passages, **opts, live=True, preview_model=legacy["model"], resource=Fake())
    assert versions.count(legacy["model"]) == 1
    f = fixture(tmp_path, p, votes)
    r = compare(*passages, **opts, decision_file=f)
    assert r["style"]["choice"] == "revised" and r["strategy"]["choice"] == "different"
    assert r["review_axes"] == ["assumptions", "derivation"]
    assert r["simulation"] and r["advisory_only"] and r["call_count"] == 0
    assert not (r["proof_verified"] or r["execution_authorized"] or r["gate_changed"])
    assert "requests" not in r and "options" not in r
    with pytest.raises(ReviewError, match="does not match"):
        compare(*passages, **{**opts, "seed": 37}, decision_file=f)
    write(passages[0], "Changed\nOriginal proof\nPrivate end")
    with pytest.raises(ReviewError, match="does not match"):
        compare(*passages, **opts, decision_file=f)


@pytest.mark.parametrize("votes,expected", [
    (["a", "a"], "order_sensitive"), (["tie", "tie"], "tie"), (["unclear", "unclear"], "unclear"),
    (["tie", vote(pairs.STYLE, "tie", .55)], "uncertain"),
])
def test_order_effect_and_abstention(tmp_path, passages, votes, expected):
    p = compare(*passages, checks=["style"])
    r = compare(*passages, checks=["style"], decision_file=fixture(tmp_path, p, votes))
    assert r["style"]["choice"] == expected
    assert "regression" not in r and "strategy" not in r


def test_profile_scope_and_input_errors(tmp_path, passages):
    profile = write(tmp_path / "rules.json", ["Explain the main step."])
    p = compare(*passages, profile=profile, checks=["style"], show_input=True)
    assert data(p)["editorial_priorities"] == ["Explain the main step."]
    with pytest.raises(ReviewError):
        compare(*passages, profile=profile, checks=["strategy"])
    with pytest.raises(ReviewError):
        compare(*passages, profile=write(profile, []))
    assert "editorial_priorities" not in data(compare(*passages, checks=["strategy"], show_input=True))
    with pytest.raises(ReviewError):
        load_json(b'{"id":1,"id":2}')
    for span in ("0:2", "2:1", "2", "1:4", "2:2"):
        with pytest.raises(ReviewError):
            select_lines("a\n\nb", span)


def test_budget_and_preview_guard_precede_client(tmp_path, passages):
    fake = Fake()
    for options in (dict(max_calls=2), dict(max_calls=21), dict(max_calls=0),
                    dict(expect_request_sha256="invalid"), dict(show_input=True),
                    dict(decision_file=tmp_path / "empty")):
        with pytest.raises(ReviewError):
            compare(*passages, live=True, resource=fake, cache_dir=tmp_path / "unused", **options)
    assert fake.calls == [] and not (tmp_path / "unused").exists()
    p = compare(*passages)
    r = compare(*passages, live=True, resource=fake, no_cache=True, max_calls=3,
                expect_request_sha256=p["request_sha256"])
    assert len(fake.calls) == r["call_count"] == 3
    assert r["status"] == "evaluated" and r["usage_reported"]["total_tokens"] == 300


@pytest.mark.parametrize("mutate", [
    lambda a: a.clear(),
    lambda a: a.update(extra={}),
    lambda a: next(iter(a.values())).update(type="score"),
    lambda a: next(iter(a.values())).update(choice="invented"),
    lambda a: next(iter(a.values())).update(confidence=True),
    lambda a: next(iter(a.values())).update(confidence=float("nan")),
    lambda a: next(iter(a.values())).update(probabilities={"a": 1.0}),
])
def test_invalid_api_response_is_not_cached(tmp_path, passages, mutate):
    bad = Fake(mutate)
    opts = dict(live=True, cache_dir=tmp_path / "cache", checks=["style"])
    r = compare(*passages, **opts, resource=bad)
    assert r["status"] == "incomplete" and r["call_count"] == 1
    assert r["style"]["choice"] == "not_evaluated"
    good = compare(*passages, **opts, resource=Fake())
    assert good["call_count"] == 2 and good["cache_hits"] == 0


def test_cache_scope_and_replay_isolation(tmp_path, passages):
    fake = Fake()
    opts = dict(cache_dir=tmp_path / "cache", checks=["style"])
    p = compare(*passages, **opts)
    compare(*passages, **opts, decision_file=fixture(tmp_path, p, ["tie", "tie"]))
    assert not opts["cache_dir"].exists()
    first = compare(*passages, **opts, live=True, resource=fake)
    repeated = compare(*passages, **opts, live=True, resource=fake)
    assert first["call_count"] == repeated["cache_hits"] == 2
    assert repeated["call_count"] == 0 and first["style"] == repeated["style"]
    write(passages[1], "Different claim")
    changed = compare(*passages, **opts, live=True, resource=fake)
    assert changed["call_count"] == 2 and changed["cache_hits"] == 0
    rules = write(tmp_path / "profile.json", ["Avoid shorthand."])
    assert compare(*passages, **opts, live=True, resource=fake, profile=rules)["call_count"] == 2


def test_no_partial_consensus_or_error_echo(passages):
    def fail_second(answers):
        if len(fake.calls) == 2:
            raise OSError("private input or secret")

    fake = Fake(fail_second)
    r = compare(*passages, live=True, resource=fake, no_cache=True)
    assert r["status"] == "incomplete" and r["call_count"] == 2 and "secret" not in str(r)
    assert r["style"]["choice"] == "not_evaluated"
    assert r["regression"]["assumptions"]["choice"] == "not_evaluated"



@pytest.fixture
def cases(tmp_path, monkeypatch):
    rows, eligible = [], {}
    for i in range(1, 26):
        pair = [f"initial_{i}!", f"latest_{i}!"]
        if any(i in batch for batch in pairs.CALIBRATION_BATCHES):
            eligible[i] = pair
        rows.append(dict(id=i, feedback="Private transcript", evidence=[
            dict(before_excerpt=pair[0], after_excerpt=pair[1], path="/private/notes"),
            dict(before_excerpt="Private", after_excerpt="Private")]))
    monkeypatch.setattr(pairs, "PAIR_SHA256", digest(eligible))
    return write(tmp_path / "cases.json", rows)


def test_historical_projection_and_holdout(tmp_path, cases):
    p = calibrate_style(cases, seed=20261213, show_input=True)
    assert (p["case_count"], p["pair_count"], p["request_count"], p["question_count"]) == (25, 9, 8, 18)
    excluded = [i for group in p["exclusions"].values() for i in group]
    assert sorted([row["case_id"] for row in p["pairs"]] + excluded) == list(range(1, 26))
    assert not any(s in str(p["requests"]) for s in ("Private", "/private", "case_id", "initial_12!"))
    assert "metrics" not in p
    answers = {}
    for row in p["pairs"]:
        for v in row["orientations"]:
            pos = next(i for i, req in enumerate(p["requests"]) if v["question"] in req["questions"])
            packet = data(p, pos)
            assert packet["editorial_priorities"] == pairs.preferences(row["held_out_chapter"])
            assert f"initial_{row['case_id']}!" in str(packet)
            answers[v["question"]] = "a" if v["a_is"] == "revised" else "b"
    f = fixture(tmp_path, p, [answers[key] for key in p["options"]])
    r = calibrate_style(cases, seed=20261213, decision_file=f)
    assert r["metrics"]["edited_fraction_all"] == 1 and r["metrics"]["decisive"] == 9
    assert r["by_held_out_chapter"]["4"]["pairs"] == 2
    assert r["reference"] == "recorded_edit_direction"
    assert all(not (set(g) & pairs.CHAPTER_FOUR) or set(g) <= pairs.CHAPTER_FOUR
               for g in pairs.CALIBRATION_BATCHES)
    for chapter in (3, 4):
        for ids, rule in pairs.RULES:
            if any((4 if i in pairs.CHAPTER_FOUR else 3) == chapter for i in ids):
                assert rule not in pairs.preferences(chapter)
    write(cases, cases.read_text().replace("initial_2!", "Changed"))
    with pytest.raises(ReviewError, match="digest"):
        calibrate_style(cases, live=True, resource=Fake(), no_cache=True)


def test_historical_no_decisive_results(tmp_path, cases):
    p = calibrate_style(cases)
    f = fixture(tmp_path, p, ["tie"] * 18)
    r = calibrate_style(cases, decision_file=f)
    assert r["metrics"]["edited_fraction_among_decisive"] is None
    assert r["metrics"]["choices"] == {"tie": 9}


@pytest.mark.parametrize(("opening", "closing"), [
    ("/* Example only:", "*/"), (chr(96) * 3 + "typ", chr(96) * 3),
])
def test_reader_respects_the_context_before_a_line_selection(tmp_path, opening, closing):
    path = write(tmp_path / "private.typ", f"{opening}\n@later\n{closing}\n"
                 "Apply @later in a real sentence.\n#definition[Hidden result.] <later>")
    hidden = read_passages(path, lines="2:2", show_input=True)
    assert hidden["passages"][0]["forward_references"] == []
    mixed = read_passages(path, lines="2:4", show_input=True)
    assert mixed["passages"][0]["forward_references"] == [
        {"label": "later", "use_line": 4, "definition_line": 5}]
    assert "Hidden result" not in str(mixed["requests"])


def test_korean_prose_read_by_section_matches_a_line_selection(tmp_path):
    sentence = "앞선 부등식을 사용하여 두 항을 각각 추정한다."
    path = write(tmp_path / "notes.typ", "== 장\n=== 추정\n\n" + sentence)
    by_line = read_passages(path, lines="4:4", show_input=True)
    by_section = read_passages(path, subsection="S01", show_input=True)
    assert by_section["request_count"] == 2
    assert by_section["passages"][0]["lines"] == [4, 4]
    assert data(by_section, 1)["target"] == data(by_line, 1)["target"] == sentence


def test_reader_prior_only_and_local_forward_references(tmp_path):
    path = write(tmp_path / "private.typ",
                 "== A\nA concrete problem.\n\nApply @later to the new target.\n\n"
                 "#definition[The *future term* is never assumed.] <later>")
    prior = write(tmp_path / "prior.typ", "#definition[The *previous term* is known.] <earlier>")
    glossary = write(tmp_path / "background.txt", "Calculus only")
    opts = dict(lines="4:4", prior=[prior], glossary=glossary)
    p = read_passages(path, show_input=True, **opts)
    before, after = data(p), data(p, 1)
    assert p["request_count"] == 2 and p["question_count"] == 3
    assert "new target" not in str(before) and "later" not in str(before)
    assert "future term" not in str(p["requests"])
    assert "previous term" in str(before) and "Calculus only" in str(before)
    assert after["target"] == "Apply @later to the new target."
    assert p["passages"][0]["forward_references"] == [{"label": "later", "use_line": 4, "definition_line": 6}]
    assert "private.typ" not in str(p)
    f = fixture(tmp_path, p, ["need_stated", "answers_need", "unstated"])
    r = read_passages(path, **opts, decision_file=f)
    assert r["passages"][0]["anticipation"] == "anticipated"
    assert r["passages"][0]["prerequisites"]["choice"] == "unstated"
    write(glossary, "A changed assumption")
    with pytest.raises(ReviewError):
        read_passages(path, **opts, decision_file=f)
    for bad in (dict(prior=[path]), dict(glossary=path), dict(subsection="S99"), dict(offset=-1),
                dict(limit=11), dict(offset=100), dict(subsection="S00", lines="1:2")):
        with pytest.raises(ReviewError):
            read_passages(path, **bad)


@pytest.mark.parametrize("votes,result", [
    (["no_setup", "missing"], "motivation_gap"), (["goal_only", "answers_need"], "inconsistent"),
    (["goal_only", "explained_here"], "motivated_at_introduction"), (["unclear", "missing"], "uncertain"),
    (["no_setup", "routine"], "not_applicable"),
])
def test_short_transition(tmp_path, votes, result):
    path = write(tmp_path / "tiny.typ", "== Title\n\nWe can now use it.")
    args = dict(lines="3:3", checks=["anticipation"])
    p = read_passages(path, **args)
    r = read_passages(path, **args, decision_file=fixture(tmp_path, p, votes))
    assert r["passages"][0]["anticipation"] == result and "prerequisites" not in r["passages"][0]


def test_empty_selection_still_binds_the_replayed_decision(tmp_path, capsys):
    path = write(tmp_path / "story.typ", "== A\n\nWe have a concrete obstruction.")
    preview = read_passages(path)
    saved = fixture(tmp_path, preview, ["need_stated", "answers_need", "unstated"])
    argv = ["review", "read", str(path), "--decision-file", str(saved), "--json"]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "evaluated"
    write(path, "== A")
    empty = read_passages(path)
    assert empty["status"] == "no_candidates" and empty["request_sha256"] != preview["request_sha256"]
    assert cli.main(argv) == 2
    assert "does not match" in json.loads(capsys.readouterr().out)["error"]
    fixture(tmp_path, empty, [])
    assert read_passages(path, decision_file=saved)["status"] == "no_candidates"
    write(saved, {"request_sha256": empty["request_sha256"], "answers": {"stale": "a"}})
    with pytest.raises(ReviewError, match="exactly"):
        read_passages(path, decision_file=saved)


def test_reader_pagination_and_context_bound(tmp_path):
    path = write(tmp_path / "chapter.typ", "== Title\n" + "Word " * 1280 + "\n\n"
                 + "\n\n".join(f"Step {i}." for i in range(1, 14)))
    p = read_passages(path, subsection="S00", limit=3, offset=1, checks=["prerequisites"], show_input=True)
    assert p["scope"]["next_offset"] == 4 and p["scope"]["total"] == 14
    assert p["request_count"] == 3 and p["passages"][0]["lead_in_truncated"]
    assert len(data(p)["lead_in"]) == 6000 and data(p)["target"] == "Step 1."
    assert read_passages(write(path, ""), live=True, resource=Fake())["status"] == "no_candidates"



OLD = "#theorem[If $x$ is real, then $x^2 >= 0$.]"
NEW = "#theorem[If $x$ is positive, then $x^2 >= 0$.]"


@pytest.fixture
def book(tmp_path):
    root = tmp_path / "book"
    write(root / "rules" / "math-wiki.json", [{
        "label": "square", "source": "main.typ", "statement": OLD,
        "assumptions": ["x real"], "conclusion": "square nonnegative",
        "aliases": ["square inequality", "제곱 부등식"],
    }])
    write(root / "main.typ", NEW + " <square>\n#proof[Immediate.]\n")
    write(root / "chapter.typ", """== Chapter
#lemma[For any real $z$, we have $z^2 >= 0$.] <all>
#proof[Apply @square to $z$.]
#lemma[Assume $t > 0$.] <positive>
#proof[Use #ref(<square>) with $t$.]
#lemma[An indirect consequence.] <via>
#proof[Use @all and @end.]
#lemma[Final step.] <end>
#proof[Use @via.]
The square inequality is often useful.
제곱 부등식을 적용한다.
// @square square inequality
/* @square */
#project-ref("different", <square>)
#(s.ref)("square")
#import "@square"
#let text = "@square"
""" + chr(96) + "@square" + chr(96))
    return root


def test_impact_keeps_statement_line_breaks_inside_typst_comments(book):
    wiki = book / "rules" / "math-wiki.json"
    records = json.loads(wiki.read_text())
    old = "#theorem[For real $x$. // Motivation.\nThen $x^2 >= 0$.\n]"
    new = old.replace("\nThen", " Then")
    records[0]["statement"] = old
    write(wiki, records)
    write(book / "main.typ", new + " <square>\n")
    report = impact(book, show_input=True)
    assert report["scope"]["total"] == 2
    context = data(report)
    assert context["previous_statement"] == old
    assert context["current_statement"] == new


def test_impact_distinguishes_a_math_relation_from_a_label(book):
    source = book / "main.typ"
    source.write_text(source.read_text() + "\n$\n a<square>c\n$ <relation>\n")
    report = impact(book, show_input=True)
    assert not report["changes"][0]["problem"]
    assert report["scope"]["total"] == 2


def test_direct_and_transitive_impact(tmp_path, book):
    p = impact(book, show_input=True)
    assert p["scope"]["total"] == 2 and p["request_count"] == 1
    item, = p["changes"]
    assert [use["consumer"] for use in item["uses"]] == ["all", "positive"]
    assert set(tuple(s["via"]) for s in item["indirect"]) == {
        ("square", "all"), ("square", "all", "via"), ("square", "all", "via", "end")}
    context = data(p)
    assert context["previous_statement"] == OLD and context["current_statement"] == NEW
    assert "$z$" in context["consumer_0"]["preceding"] and "$t > 0$" in context["consumer_1"]["preceding"]
    assert "chapter.typ" not in str(p["requests"]) and "main.typ" not in str(p["requests"])
    answers = fixture(tmp_path, p, ["stronger_premises", "missing_premise", "supported"])
    r = impact(book, decision_file=answers)
    change = r["changes"][0]
    assert change["change"]["choice"] == "stronger_premises"
    assert [(s["priority"], s["line"]) for s in change["uses"]] == [("first", 3), ("lower", 5)]
    assert not r["gate_changed"]
    write(book / "other.typ", "Additional context.")
    with pytest.raises(ReviewError):
        impact(book, decision_file=answers)


def test_opt_in_aliases_and_reference_syntax(book):
    assert not _scan_reference_occurrences("#ref(<square>)")
    assert _scan_reference_occurrences("#ref(<square>)", include_native=True)[0][3] == "square"
    result = impact(book, include_aliases=True)
    assert result["scope"]["total"] == 4
    assert [x["line"] for x in result["changes"][0]["uses"] if x["match"] == "alias"] == [10, 11]
    page = impact(book, limit=1)
    assert page["scope"]["next_offset"] == 1
    second = impact(book, limit=1, offset=1)
    assert second["scope"]["next_offset"] is None and second["changes"][0]["uses"][0]["line"] == 5
    with pytest.raises(ReviewError):
        impact(book, labels=["unknown"])


def test_impact_rejects_replay_after_all_changes_disappear(tmp_path, book):
    preview = impact(book)
    saved = fixture(tmp_path, preview, [next(iter(v)) for v in preview["options"].values()])
    assert impact(book, decision_file=saved)["status"] == "evaluated"
    wiki = book / "rules" / "math-wiki.json"
    write(wiki, wiki.read_text().replace(OLD, NEW))
    with pytest.raises(ReviewError, match="does not match"):
        impact(book, decision_file=saved)


def test_impact_missing_stale_refreshed_baseline(tmp_path, book):
    fake = Fake()
    opts = dict(live=True, no_cache=True, resource=fake)
    assert impact(tmp_path, **opts)["reason"] == "missing_wiki"
    wiki = book / "rules" / "math-wiki.json"
    baseline = write(tmp_path / "baseline.json", wiki.read_text())
    write(wiki, wiki.read_text().replace(OLD, NEW))
    assert impact(book, **opts)["reason"] == "no_changes" and not fake.calls
    assert impact(book, baseline=baseline)["status"] == "preview"
    write(book / "main.typ", "#lemma[Lost the global label.]")
    r = impact(book, **opts)
    assert r["reason"] == "unresolved_changes" and not fake.calls
    assert r["changes"][0]["problem"] == "missing_label"
    assert len(r["changes"][0]["unresolved_uses"]) == 2
    write(book / "main.typ", NEW + " <square>")
    write(book / "duplicate.typ", "#lemma[Other.] <square>")
    r = impact(book, baseline=baseline, **opts)
    assert r["changes"][0]["problem"] == "ambiguous_label" and not fake.calls


def test_project_bounds_and_ignored_files(tmp_path, book):
    outside = write(tmp_path / "outside.typ", "@square should never be read")
    (book / "linked.typ").symlink_to(outside)
    write(book / "build" / "tmp.typ", "@square")
    write(book / ".hidden.typ", "@square")
    assert impact(book)["scope"]["file_count"] == 2
    wiki = book / "rules" / "math-wiki.json"
    write(wiki, wiki.read_text().replace("main.typ", "../outside.typ"))
    with pytest.raises(ValueError):
        impact(book)
    with pytest.raises(OSError):
        read_passages(book / "linked.typ")


def test_cli_read_only_and_replay(tmp_path, passages, capsys):
    assert cli.main(["review", "compare", *map(str, passages), "--check", "regression", "--json"]) == 0
    p = json.loads(capsys.readouterr().out)
    assert p["request_count"] == 1 and p["call_count"] == 0 and "requests" not in p
    f = fixture(tmp_path, p, ["lost"] * 4)
    assert cli.main(["review", "compare", *map(str, passages), "--check", "regression",
                     "--decision-file", str(f)]) == 0
    assert "lost" in capsys.readouterr().out
    assert cli.main(["review", "read", str(passages[1]), "--lines", "99:99", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    with pytest.raises(SystemExit):
        cli.main(["review", "read", str(passages[1]), "--liv"])
    with pytest.raises(SystemExit):
        cli.main(["review", "read", str(passages[1]), "--live", "--show-input"])



def test_standalone_proof_does_not_inherit_a_statement(book):
    write(book / "chapter.typ", "A separate argument.\n\n#proof[Use @square with $z=1$.]")
    p = impact(book, show_input=True)
    assert data(p)["consumer_0"]["enclosing_statement"] == ""
    assert p["changes"][0]["uses"][0]["consumer"] is None


def test_saved_decision_report_retains_uncertainty(tmp_path, passages):
    def soften(answers):
        for key in answers:
            answers[key] = vote(pairs.STYLE, "tie", .52)

    opts = dict(checks=["style"])
    r = compare(*passages, live=True, resource=Fake(soften), no_cache=True, **opts)
    assert r["style"]["choice"] == "uncertain" and len(r["answers"]) == 2
    report_path = write(tmp_path / "saved.json", r)
    replay = compare(*passages, decision_file=report_path, **opts)
    assert replay["style"] == r["style"] and replay["call_count"] == 0 and replay["simulation"]
    assert replay["decision_source"] == "fixture"
    assert "Original proof" not in report_path.read_text()


@pytest.mark.parametrize("removed", [0, 1])
def test_each_repeated_condition_and_reference_has_a_location(tmp_path, removed):
    lines = ["First use $a != 0$ per @bound.", "Next use $a != 0$ per @bound."]
    before = write(tmp_path / "a.typ", "\n\n".join(lines))
    after = write(tmp_path / "b.typ", lines[1 - removed])
    for pair, direction in (((before, after), "removed"), ((after, before), "added")):
        report = compare(*pair, checks=["regression"])
        changes = report["text_changes"][direction]
        assert changes["count"] == 2 and "bound" not in str(report)
        assert [(item["kind"], item["line"], item["column"]) for item in changes["locations"]] == [
            (kind, 1 + removed * 2, lines[removed].index(marker) + 1)
            for kind, marker in [("relation", "$"), ("reference", "@")]]


def test_repeated_evidence_counts_all_and_caps_locations(tmp_path):
    before = write(tmp_path / "a.typ", "Use " + " ".join(["@bound"] * 28))
    after = write(tmp_path / "b.typ", "Use #ref(<bound>).")
    changes = compare(before, after, checks=["regression"])["text_changes"]
    assert changes["removed"]["count"] == 27 and changes["added"]["count"] == 0
    assert len(changes["removed"]["locations"]) == 25


def test_locate_deleted_conditions_and_references(tmp_path):
    before = write(tmp_path / "a.typ", "Intro.\nFor $a != 0$ use @division. Then $x = y$.\n"
                   "// @ignored $b = 2$\n" + chr(96) + "$q in NN$" + chr(96))
    after = write(tmp_path / "b.typ", "We conclude $x =  y$. See #ref(<other>).")
    report = compare(before, after, before_lines="2:4", checks=["regression"])
    changes = report["text_changes"]
    assert changes["removed"]["count"] == 2 and changes["added"]["count"] == 1
    first, second = changes["removed"]["locations"]
    assert first == {"kind": "relation", "operator": "!=", "line": 2, "column": 5}
    assert second["kind"] == "reference"
    assert report["flagged_axes"] == []
    assert "division" not in str(report)
    write(after, "$a != 0$, hence $x = y$ by #ref(<division>).")
    r = compare(before, after, checks=["regression"])
    assert r["text_changes"]["removed"]["count"] == r["text_changes"]["added"]["count"] == 0


def test_uncertain_and_flagged_axes_are_distinct(tmp_path, passages):
    p = compare(*passages, checks=["regression"])
    f = fixture(tmp_path, p, [vote(pairs.PRESERVATION, "lost", .72), "changed", "preserved", "unclear"])
    r = compare(*passages, checks=["regression"], decision_file=f)
    assert r["flagged_axes"] == ["conclusion"]
    assert r["review_axes"] == ["assumptions", "conclusion", "explanation"]
    assert r["regression"]["assumptions"]["raw_choice"] == "lost"
    assert r["regression"]["assumptions"]["choice"] == "uncertain"



def test_multilingual_prior_summary_is_opt_in(tmp_path):
    from math_agent_linter.parser.blocks import extract_glossary_summary
    text = "#definition[The *Cesàro mean* is the *산술 평균*.] <averages>"
    assert "Cesàro" not in extract_glossary_summary(text)
    earlier = write(tmp_path / "earlier.typ", text)
    current = write(tmp_path / "chapter.typ", "Use the Cesàro mean.")
    report = read_passages(current, prior=[earlier], lines="1:1", show_input=True)
    knowledge = " ".join(data(report)["assumed_background"])
    assert all(s in knowledge for s in ["Cesàro mean", "산술 평균", "averages"])


def test_simulated_resource_does_not_populate_the_live_cache(tmp_path, passages, monkeypatch):
    root = tmp_path / "cache"
    monkeypatch.setenv("MATH_AGENT_LINTER_CACHE_DIR", str(root))
    p = compare(*passages, live=True, resource=Fake())
    assert p["simulation"] and p["decision_source"] == "injected" and not root.exists()
    assert compare(*passages, max_calls=1)["within_call_budget"] is False


def test_bad_fixtures_never_fall_back_to_a_model(tmp_path, passages):
    p = compare(*passages, checks=["style"])
    template = {"request_sha256": p["request_sha256"], "answers": dict.fromkeys(p["options"], "a")}
    for bad in ({}, {"unused": "a"}, dict.fromkeys(p["options"], "invented"),
                dict.fromkeys(p["options"], {"choice": "a", "confidence": 1.0})):
        f = write(tmp_path / "bad.json", {**template, "answers": bad})
        with pytest.raises(ReviewError):
            compare(*passages, checks=["style"], decision_file=f)


def test_oversize_packet_and_empty_plan(tmp_path):
    empty = Plan("test")
    assert empty.evaluate(decision_file=tmp_path / "missing.json")[0]["status"] == "no_candidates"
    assert empty.evaluate(live=True, resource=Fake())[0]["status"] == "no_candidates"
    empty.add({"huge": "c" * 100000}, [("style", "Which?", pairs.STYLE)])
    fake = Fake()
    with pytest.raises(ReviewError, match="packet too large"):
        empty.evaluate(live=True, resource=fake)
    assert not fake.calls


def test_same_line_owners_and_local_tag_collisions(book):
    write(book / "chapter.typ", '#lemma[First.] <a> #proof[Apply @square.] '
          '#lemma[Second.] <b> #proof[Apply @square.]\n'
          '#lemma[Local.] #(s.tag)("square")\n#proof[Apply @square.]')
    p = impact(book, show_input=True)
    assert [u["consumer"] for u in p["changes"][0]["uses"]] == ["a", "b", None]
    assert "Second" not in str(data(p)["consumer_0"])
    assert "First" not in str(data(p)["consumer_1"])


def test_multiline_native_reference_is_not_a_duplicate_definition(book):
    write(book / "chapter.typ", "#lemma[Another result.] <new>\n#proof[Use #ref(\n <square>\n).]")
    write(book / "main.typ", NEW + " <square>\n\nA link to #ref(\n  <square>\n).")
    p = impact(book)
    assert p["scope"]["total"] == 2 and not p["changes"][0]["problem"]
    assert {u["consumer"] for u in p["changes"][0]["uses"]} == {None, "new"}


def test_cache_never_mixes_review_packets_or_sends_partial_questions(tmp_path, passages, monkeypatch):
    from math_agent_linter.engine.cache import DecisionCache, review_packet_keys

    fake = Fake()
    opts = dict(live=True, cache_dir=tmp_path / "cache", resource=fake)
    compare(*passages, checks=["style"], **opts)
    full = compare(*passages, **opts)
    assert full["cache_hits"] == 0 and full["call_count"] == 3
    expected = fake.calls[-3:]
    assert compare(*passages, **opts)["call_count"] == 0
    model, data, questions = expected[0]
    packet = dict(model=model, input=data, questions=questions)
    reversed_packet = dict(packet, questions=dict(reversed(list(questions.items()))))
    assert review_packet_keys(packet) != review_packet_keys(reversed_packet)

    original = DecisionCache.get_many

    def partial(cache, keys):
        answers = original(cache, keys)
        answers.pop(next(iter(answers)))
        return answers

    monkeypatch.setattr(DecisionCache, "get_many", partial)
    retried = compare(*passages, **opts)
    assert retried["cache_hits"] == 0 and retried["call_count"] == 3
    assert fake.calls[-3:] == expected


def test_preview_and_replay_bind_question_order(tmp_path):
    plan = Plan("test")
    plan.add({"proof": "Example"}, [("style", "First?", pairs.STYLE), ("style", "Second?", pairs.STYLE)])
    preview, _ = plan.evaluate()
    saved = fixture(tmp_path, preview, ["tie", "tie"])
    plan.evaluate(decision_file=saved)
    plan.batches[0][1].reverse()
    assert plan.evaluate()[0]["request_sha256"] != preview["request_sha256"]
    with pytest.raises(ReviewError, match="Fixture does not match"):
        plan.evaluate(decision_file=saved)
    fake = Fake()
    with pytest.raises(ReviewError, match="reviewed preview"):
        plan.evaluate(live=True, resource=fake, expect_request_sha256=preview["request_sha256"])
    assert not fake.calls
