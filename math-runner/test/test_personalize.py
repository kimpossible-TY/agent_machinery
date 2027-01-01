"""v1.0 supplied decisions. Synthetic labels and gates, no real project or network."""
from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Barrier, Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from math_runner import cli, gate, reader_policy, state_machine, store
from math_runner.config import MathRunnerConfig
from math_runner.personalize import bundle, render, scope_args, scores, source, storage, transaction
from math_runner.study import _compat, corpus
from math_runner.study.active import model, plans
from math_runner.study.files import decode, digest, read
from math_runner._publish import json_bytes as _bytes
from math_runner.typst_scope import resolve_scope

TEXT = "= Title\n\n== First\n\n$ A = a_n b $ <premise>\n\n=== Second\n\nBy @premise we obtain\n\n$ C = v a_n b $ <answer>\n"
SPEC = dict(family="new-geometry", premise=5, at=11, symbol="a_n", scalar=True)
SCOPE = scope_args(None, None, True)


def external_write(path, data, mode):
    with NamedTemporaryFile(dir=path.parent, prefix=".external-", delete=False) as stream:
        stream.write(data)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        temp = Path(stream.name)
    os.replace(temp, path)


def synthetic_visual(pdf):
    theme = pdf.removeprefix(b"%PDF-").removeprefix(b"fixture-")
    return {"pages": 1, "raster_sha256": "light" if theme.startswith(b"light") else "dark", "text_sha256": "text",
            "extracted_characters": 360, "out_of_page_words": 0}


def synthetic_preview(config, binding, raw, project, parent, *, sheet=False):
    files = {t: b"%PDF-fixture-" + t.encode() + digest(raw).encode() for t in render.THEMES}
    deps = None
    if project and not sheet:
        repo = Path(binding["repo"])
        deps = {"main.typ": digest(read(repo / "main.typ"))}
    return {
        t: dict(
            sha256=digest(data),
            status="compiled",
            visual=synthetic_visual(data),
            **({"dependencies": dict(deps)} if deps is not None else {}),
        )
        for t, data in files.items()
    }, files


def synthetic_gate(config, target, **kw):
    assert kw["check_compile"] is True and kw["document_flag"] is True and kw["dry_run"] is False
    candidate = kw.get("source_snapshot", target)
    scope = resolve_scope(candidate, **{k: kw[k] for k in SCOPE}).to_dict()
    paths = {"light": str(kw["output_pdf"]), "dark": str(kw["output_dark_pdf"])}
    for theme, path in paths.items():
        assert not Path(path).exists()
        Path(path).write_bytes(b"%PDF-" + theme.encode())
    passed = dict(status="passed", passed=True, tier1_math_gate_passed=True)
    doc_res = dict(passed)
    if kw.get("replace_in_repo"):
        repo = Path(kw["repo_root_arg"])
        doc_res["compiled_inputs"] = {"main.typ": digest(read(repo / "main.typ"))}
    return dict(passed=True, dry_run=False, target_file=str(target), scope=scope, source_snapshot=str(candidate),
                repo_root=str(kw["repo_root_arg"]), command="gate", gemini_api_called=True, failed_stage=None,
                semantic_cache_policy="disabled", semantic_cache={"hits": 0, "misses": 1, "total": 1},
                defects=[], output_pdfs=paths, document_result=doc_res,
                compile_check=dict(passed=True, target_sha256=digest(read(candidate))),
                subsection_results=[dict(subsection_id=sid, passed=True, stages={
                    k: dict(passed) for k in ("typst_lint", "section_check", "reader_check")
                }) for sid in scope["subsection_ids"]])


class Example(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "experiment" / "state"
        self.state.mkdir(parents=True)
        override = patch.object(storage, "VALIDATION", self.root)
        override.start()
        self.addCleanup(override.stop)
        self.renderer = patch.object(render, "compile_pair", side_effect=synthetic_preview)
        self.renderer.start()
        self.addCleanup(self.renderer.stop)
        self.config = MathRunnerConfig.from_env(state_dir=self.state, db_path=self.state/"isolated.sqlite")
        self.repo = self.root / "book"
        self.repo.mkdir()
        self.target = self.repo / "test.typ"
        self.target.write_text(TEXT)
        self.orig = read(self.target)
        self.path = self.state / "plan"
        self.review = self.state / "review.json"
        self.decision = self.state / "decision.json"
        self.visual = patch.object(render, "inspect_pdf", side_effect=synthetic_visual)
        self.visual.start()
        self.addCleanup(self.visual.stop)
        ready = patch.object(gate, "run_scope_stage1_preflight",
                             return_value=(True, [], [], {"failed_stage": None}))
        self.preflight = ready.start()
        self.addCleanup(ready.stop)
        self.gate = patch.object(gate, "run_gate", side_effect=synthetic_gate)
        self.mock = self.gate.start()
        self.addCleanup(self.gate.stop)

    def generate(self, spec=None, scope=None):
        return source.generate(read(self.target), Path(self.config.typst_lint_bin).resolve().parent,
                               resolve_scope(self.target, **(scope or SCOPE)), spec or SPEC)

    def plan(self, new=False, scope=None, spec=None):
        self.draft = None
        if new:
            self.draft = self.state / "starter.typ"
            self.target.rename(self.draft)
        self.sc = scope or SCOPE
        self.out = bundle.create(self.config, self.target, self.draft, self.repo, self.sc,
                                 spec or SPEC, [], False, self.path)
        self.form = decode(read(self.path/"review-template.json"))
        for check in self.form["checks"].values():
            check.update(note="Fixture only", results=dict.fromkeys(bundle.CHECKS, True))
        self.review.write_bytes(_bytes(self.form))

    def select(self, pick="bridge", dest=None):
        self.review.write_bytes(_bytes(self.form))
        answer = bundle.decide(self.config, self.path, self.out["plan_sha256"], self.review, pick,
                               "Explicit fixture" if pick else None, dest or self.decision)
        self.pin = answer["decision_sha256"]
        return answer

    def replay(self):
        return bundle.replay(self.config, self.decision, self.pin)

    def start(self, conn, name="a", **kwargs):
        args = dict(self.sc, repo_root=str(self.repo), target_file=str(self.target),
                    personalized=self.decision, expect_personalized_sha256=self.pin, authorized=True)
        args.update(kwargs)
        return state_machine.start_run(conn, self.config, run_id=name, **args)

    def connect(self):
        return closing(store.connect(self.config.db_path))


class Source(Example):
    def test_reversibility_and_reference(self):
        site, cards = self.generate()
        self.assertEqual(site["omitted"], {})
        self.assertEqual(set(cards), {"original", "bridge", "recall", "cue"})
        self.assertIn(b"$ C = v A = v a_n b $ <answer>", cards["bridge"][0])
        self.assertIn(b"quad (A = a_n b)", cards["recall"][0])
        self.assertEqual(cards["cue"][0].count(b"underline(a_n)"), 2)
        for op, (data, change) in cards.items():
            self.assertIn(b"By @premise", data)
            if op != "original":
                self.assertEqual(change["roundtrip_sha256"], digest(self.orig))

    def test_signs_primes_subscripts_and_multiplicities(self):
        mid, proof = source._bridge("-phi_n'' = n^2 phi_n", "b_n'' phi_n = -n^2 b_n phi_n")
        self.assertEqual((mid, proof["factor"]), ("b_n phi_n''", "-b_n"))
        self.assertEqual(source._bridge("A = u u", "C = u u u")[0], "A u")
        self.assertEqual(source._bridge("S = -a", "C = a b")[0], "-S b")
        self.assertEqual(source._bridge("-A = -a b", "C = a b z")[0], "A z")
        for problem in ("C = u", "C = u^2", "C = u + u", "C = u/u", "C = #u u", "C = uu", "C = u u = t"):
            with self.subTest(problem=problem), self.assertRaises(ValueError):
                source._bridge("A = u u", problem)

    def test_ambiguity_and_existing_step(self):
        for sym in ("a", "n", "a_n", "w"):
            with self.assertRaises(ValueError):
                source._mark("$ v = a_n a_n $", sym)
        self.assertEqual(source._mark("$ v = -w $", "w"), "$ v = -underline(w) $")
        with self.assertRaises(ValueError):
            source._bridge("A = a b", "v A = a b v")
        with self.assertRaises(ValueError):
            source._bridge("a b = b a", "v = a b")

    def test_native_scope_restricts_all_marked_occurrences(self):
        info, cards = self.generate(scope=scope_args("11:11", None, False))
        self.assertIn("bridge", cards)
        self.assertEqual(info["omitted"]["cue"], "outside_approved_scope")
        self.assertNotIn("cue", cards)
        self.assertEqual(cards["bridge"][0].splitlines()[:10], self.orig.splitlines()[:10])
        with self.assertRaisesRegex(ValueError, "outside"):
            self.generate(scope=scope_args("5:5", None, False))
        info, cards = self.generate(spec=dict(SPEC, scalar=False, symbol=None))
        self.assertNotIn("bridge", cards)
        self.assertNotIn("cue", cards)

    def test_unsupported_math_never_guesses(self):
        for expression in ("// $ A = a_n b $", "`$ A = a_n b $`", "$A=a_n b$", "$ A = a_n + b $",
                           "$ A = a_n b $ $ z = t $", "#let f = [$ A = a_n b $]", "$ A = #x b $"):
            self.target.write_text(TEXT.replace("$ A = a_n b $", expression))
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                self.generate()

    def test_non_ascii_crlf_and_display_spans(self):
        self.orig = TEXT.replace("Title", "열과 파동").replace("\n", "\r\n").encode()
        self.target.write_bytes(self.orig)
        _, cards = self.generate()
        self.assertEqual(cards["bridge"][0], self.orig.replace(b"C = v", b"C = v A = v"))
        self.assertEqual(cards["bridge"][1]["edits"][0]["span"]["line"], 11)

    def test_paths(self):
        other = self.repo / "alias.typ"
        other.symlink_to(self.target)
        with self.assertRaises(ValueError):
            source.binding(other, None, self.repo, SCOPE)
        other.unlink()
        os.link(self.target, other)
        with self.assertRaises(ValueError):
            source.snapshot(self.target)
        other.unlink()
        with self.assertRaises(ValueError):
            source.binding(self.target, None, self.state, SCOPE)
        with self.assertRaises(ValueError):
            source.binding(self.target, self.target, self.repo, SCOPE)
        with self.assertRaises(ValueError):
            source.binding(other, self.target, self.repo, scope_args("1:4", None, False))

    def test_compatibility_requires_exact_manifest(self):
        members = plans._members()
        current = plans.protocol()
        self.assertEqual(current["code"], digest(members))
        self.assertEqual(current["code"], _compat.CURRENT_ACTIVE)
        self.assertNotEqual(current["code"], _compat.ISSUED)
        self.assertEqual(_compat.active_protocol(members)["code"], current["code"])
        self.assertEqual(_compat.active_protocol(members, previous=True)["code"], _compat.PREVIOUS_ACTIVE)
        with self.assertRaises(ValueError):
            _compat.active_protocol(members, legacy=True, previous=True)
        self.assertNotEqual(_compat.active_protocol([("active/plans.py", "unrecognized")])["code"], _compat.ISSUED)
        historical = [(name, _compat._LEGACY_ACTIVE_FILES.get(name, sha)) for name, sha in members]
        self.assertEqual(digest(historical), _compat.CONSOLIDATED)
        self.assertEqual(_compat.active_protocol(historical), {"runner": "0.17.0", "code": _compat.ISSUED})
        self.assertEqual(_compat.active_protocol(members, legacy=True),
                         {"runner": "0.17.0", "code": _compat.ISSUED})
        for name, _ in historical:
            changed = [(n, "0"*64 if n == name else sha) for n, sha in historical]
            self.assertNotEqual(_compat.active_protocol(changed)["code"], _compat.ISSUED)
        for name, _ in members:
            changed = [(n, "0"*64 if n == name else sha) for n, sha in members]
            self.assertEqual(_compat.active_protocol(changed)["code"], digest(changed))
            self.assertNotEqual(_compat.active_protocol(changed)["code"], _compat.ISSUED)
            with self.assertRaises(ValueError):
                _compat.active_protocol(changed, legacy=True)
            with self.assertRaises(ValueError):
                _compat.active_protocol(changed, previous=True)
        self.assertIn("local_transition", reader_policy.prompt())
        self.assertNotIn("posterior", reader_policy.prompt())


class Choices(Example):
    def test_inadequate_support_keeps_original(self):
        self.plan()
        answer = self.select(None)
        self.assertEqual(answer["choice"], "original")
        self.assertFalse(answer["can_run"])
        self.assertEqual(answer["model"]["reason"], "insufficient_evidence")
        self.assertEqual(len(answer["model"]["comparisons"]), 4)
        self.assertFalse(self.mock.called)
        with self.connect() as conn, self.assertRaises(ValueError):
            self.start(conn)
        self.assertEqual(read(self.target), self.orig)

    def test_declared_and_model_choices_are_not_pooled(self):
        self.plan()
        result = self.select()
        self.assertEqual(result["choice"], "bridge")
        self.assertEqual(result["model"]["choice"], "original")
        data, selected = self.replay()
        self.assertEqual(data["why"], "explicit_editor_choice")
        self.assertEqual(data["change"]["witness"]["middle"], "v A")
        self.assertIn(b"v A = v", selected)
        self.assertFalse(self.mock.called)

    def test_checks_are_required_for_original_and_editor(self):
        self.plan()
        for item in bundle.CHECKS:
            row = self.form["checks"]["original"]["results"]
            row[item] = None
            self.assertEqual(self.select(None, self.state/(item+".json"))["status"], "manual_review")
            with self.assertRaises(ValueError):
                self.select("bridge")
            row[item] = True
        self.form["checks"]["bridge"]["results"]["argument"] = False
        with self.assertRaisesRegex(ValueError, "cannot waive"):
            self.select()
        self.form["checks"]["bridge"]["results"]["argument"] = 1
        with self.assertRaises(ValueError):
            self.select()
        self.form["checks"]["bridge"]["results"]["argument"] = True
        self.form["checks"]["bridge"]["note"] = "   "
        with self.assertRaises(ValueError):
            self.select()

    def test_compiler_failure_or_identical_themes_never_eligible(self):
        self.plan()
        plan = decode(read(self.path/"plan.json"))
        for pair in ({"light": dict(status="compiled", sha256="same"),
                      "dark": dict(status="compiled", sha256="same")},
                     {"light": dict(status="compiled", sha256="x"),
                      "dark": dict(status="compile_failed", sha256=None)}):
            plan["renderings"]["bridge"] = pair
            self.form["checks"]["bridge"]["proof"] = digest([plan["candidates"]["bridge"], pair])
            self.assertFalse(bundle.gate_reviews(plan, self.form)["bridge"]["ok"])

    def test_mutations_cannot_be_substituted(self):
        self.plan()
        self.select()
        for path in (self.target, self.path/"bridge.typ", self.path/"original.typ", self.path/"cue.diff",
                     self.path/"plan.json", self.path/"bridge-light.pdf", self.path/"recall-dark.pdf",
                     self.review, self.decision):
            old = read(path)
            try:
                path.write_bytes(old + b"!")
                with self.subTest(name=path.name), self.assertRaises(ValueError):
                    self.replay()
            finally:
                path.write_bytes(old)
        changed = decode(read(self.decision))
        changed["choice"] = "cue"
        changed.pop("fingerprint")
        changed = plans.seal(changed)
        self.decision.write_bytes(_bytes(changed))
        with self.assertRaisesRegex(ValueError, "changed"):
            bundle.replay(self.config, self.decision, changed["fingerprint"])

    def test_reviews_cannot_move_or_be_reused(self):
        self.plan()
        result = self.select()
        with self.assertRaises(ValueError):
            bundle.replay(self.config, self.decision, "0"*64)
        with self.assertRaises(FileExistsError):
            self.select()
        with self.assertRaises(ValueError):
            bundle.decide(self.config, self.path, self.out["plan_sha256"], self.review, "cue",
                          None, self.state/"other.json")
        verdict = decode(read(self.decision))
        verdict["review"] = "../review.json"
        verdict.pop("fingerprint")
        verdict = plans.seal(verdict)
        self.decision.write_bytes(_bytes(verdict))
        with self.assertRaises(ValueError):
            bundle.replay(self.config, self.decision, verdict["fingerprint"])
        self.assertTrue(result["can_run"])

    def test_model_requires_positive_paired_gain_and_absolute_support(self):
        self.plan()
        plan = decode(read(self.path/"plan.json"))
        rows = {k: c["design"] for k,c in plan["candidates"].items() if k in ("original", "bridge")}
        ok = {k: {"ok": True} for k in rows}
        beneficent = tuple(float(w == (-1.,)*5) for w in model.HYPOTHESES)
        adverse = tuple(float(w == (1.,)*5) for w in model.HYPOTHESES)
        for w, a, b, chosen in ((beneficent, 4, 4, "bridge"), (beneficent, 4, 3, "original"),
                                (beneficent, 1, 8, "original"), (beneficent, 8, 1, "original"),
                                (model.PRIOR, 4, 4, "original"), (adverse, 10, 10, "original")):
            evidence = {"support": {"original": a, "bridge": b},
                        "burden_quarters": {"original": 3*a, "bridge": b}}
            self.assertEqual(scores.evaluate(w, evidence, rows, ok)["choice"], chosen)
        ok["bridge"]["ok"] = False
        self.assertEqual(scores.evaluate(beneficent, evidence, rows, ok)["choice"], "original")
        ok["original"]["ok"] = False
        self.assertIsNone(scores.evaluate(beneficent, evidence, rows, ok)["choice"])

    def test_all_low_reports_do_not_promote_a_variant(self):
        raw = {k: dict(id=k, operation=k, distance=.6, load=.45, extra=padding)
               for k, padding in (("original", 0), ("bridge", .06))}
        actions = [model.prepare(dict(row, seconds=30)) for row in raw.values()]
        w = model.PRIOR
        for action in actions * 4:
            w = model.update(w, action, {"mental": "low", "visual": "low"})
        stats = dict(support={"original": 4, "bridge": 4},
                     burden_quarters={"original": 0, "bridge": 0})
        result = scores.evaluate(w, stats, raw, {k: {"ok": True} for k in raw})
        self.assertEqual(result["model_only_choice"], "bridge")
        self.assertEqual(result["choice"], "original")
        self.assertEqual(result["reason"], "no_observed_advantage")
        self.assertEqual(result["comparisons"][1]["reported_gap"], 0.)

    def test_direction_uses_per_topic_averages_and_can_only_veto(self):
        raw = {k: dict(id=k, operation=k, distance=.6, load=.45, extra=0)
               for k in ("original", "bridge", "recall")}
        gates = {k: {"ok": True} for k in raw}
        w = tuple(float(h == (-1.,)*5) for h in model.HYPOTHESES)
        stats = dict(support={"original": 6, "bridge": 2, "recall": 3},
                     burden_quarters={"original": 6, "bridge": 3, "recall": 1})
        result = scores.evaluate(w, stats, raw, gates)
        gaps = {row["id"]: row["reported_gap"] for row in result["comparisons"]}
        self.assertAlmostEqual(gaps["bridge"], -.125)
        self.assertAlmostEqual(gaps["recall"], 1 / 6)
        self.assertEqual(result["model_only_choice"], "bridge")
        self.assertEqual(result["choice"], "recall")
        self.assertEqual(scores.evaluate(model.PRIOR, stats, raw, gates)["choice"], "original")

    def test_no_default_ledger(self):
        with patch.object(scores.trials, "replay", side_effect=AssertionError):
            w, stats = scores.transport([], "new-family")
            self.assertEqual(w, model.PRIOR)
            self.assertEqual(stats["support"], {})
            self.plan()
            self.select()
        self.assertFalse(self.mock.called)

    def test_topic_exclusion_and_double_counting(self):
        self.plan()
        update = self.state / "obs.json"
        plan = {"spec": {"entries": [{"article": {"family": "parent-topic"}}]}}
        row = {"family": "parent-topic", "events_sha256": "abc", "axes_used": 0}
        pair = ((self.state, plan, {}), {"state": {"history": [row]}})
        obs = [[str(update), "pin"]]
        with patch.object(scores.trials, "replay", return_value=pair) as replay, \
             patch.object(scores.trials, "groups", return_value={}):
            with self.assertRaisesRegex(ValueError, "fresh topic"):
                scores.transport(obs, "parent-topic")
            with self.assertRaisesRegex(ValueError, "Overlapping"):
                scores.transport(obs * 2, "new-topic")
            self.assertEqual(replay.call_args.args[-1], "reader")


class Execution(Example):
    def test_reader_may_skip_every_paragraph_only_with_coverage_evidence(self):
        self.plan()
        self.select()
        def reported(*args, **kwargs):
            report = synthetic_gate(*args, **kwargs)
            check = report["subsection_results"][0]["stages"]["reader_check"]
            check.update(status="skipped", paragraph_count=1, scored_paragraph_count=0,
                         skipped_paragraph_count=1, defect_count=0,
                         reader_paragraphs=[{"skipped": evidence}])
            return report

        self.mock.side_effect = reported
        with self.connect() as conn:
            evidence = False
            self.assertEqual(self.start(conn, "missing")["state"], "BLOCKED")
            evidence = True
            self.assertEqual(self.start(conn, "complete")["state"], "DONE")

    def test_no_execution_before_approval_then_exact_install(self):
        self.plan()
        self.select()
        with self.connect() as conn:
            summary = self.start(conn, authorized=False)
            self.assertEqual(summary["state"], "PAUSED_APPROVAL")
            self.assertEqual(read(self.target), self.orig)
            self.mock.assert_not_called()
            done = state_machine.approve_run(conn, self.config, "a", run_now=True)
            self.assertEqual(done["state"], "DONE", done["personalization"])
            self.assertEqual(done["target_sha256"], done["verified_gate_sha256"])
            self.assertEqual(read(self.target), read(self.path/"bridge.typ"))
            self.assertEqual(done["routing"]["mode"], "reviewed_local_change")
            self.mock.assert_called_once()
            history = store.list_transition_events(conn, "a")
            self.assertEqual(history[-1]["from_state"], "GATING")
            self.assertEqual(conn.execute("select count(*) from resource_leases").fetchone()[0], 0)

    def test_private_draft_can_create_or_restore_absence(self):
        self.plan(new=True)
        self.select(None)
        self.mock.side_effect = gate.GateInputError("Synthetic")
        with self.connect() as conn:
            stopped = self.start(conn)
            self.assertEqual(stopped["state"], "BLOCKED")
            self.assertEqual(stopped["personalization"]["rollback"], "creation_removed")
            self.assertFalse(self.target.exists())
            self.mock.side_effect = synthetic_gate
            done = self.start(conn, "b")
            self.assertEqual(done["state"], "DONE", done["personalization"])
            self.assertEqual(read(self.target), read(self.draft))
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)

    def test_approval_revalidates_stale_inputs(self):
        self.plan()
        self.select()
        with self.connect() as conn:
            summary = self.start(conn, dry_run=True)
            self.assertEqual(summary["state"], "PAUSED_APPROVAL")
            self.target.write_bytes(self.orig + b"\nAn independent change.\n")
            abort = state_machine.approve_run(conn, self.config, "a", run_now=True)
            self.assertEqual(abort["state"], "BLOCKED")
            self.assertIn(b"independent", read(self.target))
            self.mock.assert_not_called()

    def test_different_scope_or_worker_refused(self):
        self.plan(scope=scope_args("11", None, False))
        self.select()
        with self.connect() as conn:
            for addition in (dict(lines_arg="5:11"), dict(cli="codex"), dict(prompt_text="more edits"),
                             dict(output_pdf="wrong.pdf"), dict(replace_in_repo="swap.typ"),
                             dict(repo_root=str(self.root)), dict(expect_personalized_sha256=None),
                             dict(expect_personalized_sha256="tampered")):
                with self.subTest(args=addition), self.assertRaises((ValueError, state_machine.RunnerError)):
                    self.start(conn, **addition)
            self.assertEqual(store.list_runs(conn), [])
            self.assertEqual(self.start(conn)["state"], "DONE")
            self.assertEqual(self.mock.call_args.kwargs["lines_arg"], "11")

    def test_other_target_and_worker_cannot_compete(self):
        self.plan()
        self.select()
        with self.connect() as conn:
            self.start(conn, "a", authorized=False)
            self.assertTrue(store.acquire_leases(conn, run_id="a", owner_step="test",
                resource_keys=store.build_target_lease_keys(str(self.target)))[0])
            blocked = self.start(conn, "b")
            self.assertEqual(blocked["pause_reason"], "resource_conflict")
            self.assertEqual(read(self.target), self.orig)
            self.mock.assert_not_called()

    def test_gate_error_restores_original_mode_and_crlf(self):
        self.orig = self.orig.replace(b"\n", b"\r\n")
        self.target.write_bytes(self.orig)
        self.target.chmod(0o640)
        self.plan()
        self.select()

        def interrupted(config, target, **kw):
            self.assertIn(b"v A = v", read(target))
            raise gate.GateInputError("Synthetic fault")
        self.mock.side_effect = interrupted
        with self.connect() as conn:
            result = self.start(conn)
            self.assertEqual(result["state"], "BLOCKED")
            self.assertEqual(result["personalization"]["error"], "GateInputError")
            self.assertEqual(result["personalization"]["rollback"], "restored")
            self.assertIsNone(result["verified_gate_sha256"])
            self.assertEqual(read(self.target), self.orig)
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o640)

    def test_gate_with_invalid_proof_cannot_finish(self):
        self.plan()
        self.select()
        for i, fault in enumerate(("dry_run", "bad_sha", "skipped", "no_api", "wrong_target", "math",
                                   "cover", "compile", "stale_pdf", "same_pdf", "incomplete", "failed",
                                   "cache_policy", "cache_hits")):
            def fault_gate(*args, **kwargs):
                r = synthetic_gate(*args, **kwargs)
                if fault == "dry_run":
                    r["dry_run"] = True
                if fault == "bad_sha":
                    r["compile_check"]["target_sha256"] = digest(self.orig)
                if fault == "skipped":
                    r["subsection_results"][0]["stages"]["section_check"]["status"] = "skipped"
                if fault == "no_api":
                    r["gemini_api_called"] = False
                if fault == "wrong_target":
                    r["target_file"] = "unrelated"
                if fault == "math":
                    r["document_result"]["tier1_math_gate_passed"] = False
                if fault == "cover":
                    r["subsection_results"] = []
                if fault == "compile":
                    r["compile_check"]["passed"] = False
                if fault == "stale_pdf":
                    r["output_pdfs"]["dark"] = str(self.path/"bridge-dark.pdf")
                if fault == "same_pdf":
                    kwargs["output_dark_pdf"].write_bytes(read(kwargs["output_pdf"]))
                if fault == "incomplete":
                    kwargs["output_dark_pdf"].unlink()
                if fault == "failed":
                    r["passed"] = False
                if fault == "cache_policy":
                    r["semantic_cache_policy"] = "enabled"
                if fault == "cache_hits":
                    r["semantic_cache"] = {"hits": 1, "misses": 0, "total": 1}
                return r
            self.mock.side_effect = fault_gate
            with self.subTest(fault=fault), self.connect() as conn:
                done = self.start(conn, f"bad{i}")
                self.assertEqual(done["state"], "BLOCKED")
                self.assertEqual(done["personalization"]["rollback"], "restored")
                self.assertIsNone(done["verified_gate_sha256"])
                self.assertEqual(read(self.target), self.orig)

    def test_edit_after_final_file_check_cannot_commit_approved_hash(self):
        self.plan()
        self.select()
        original_match = transaction._matches_publication
        edited = False

        def edit_after_match(paths, path, record):
            nonlocal edited
            result = original_match(paths, path, record)
            if result and not edited and Path(path) == self.target:
                edited = True
                external_write(self.target, b"External change after verification\n", 0o600)
            return result

        with patch.object(transaction, "_matches_publication", side_effect=edit_after_match), \
                self.connect() as conn:
            result = self.start(conn)
        self.assertTrue(edited)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertEqual(result["personalization"]["rollback"], "conflict")
        self.assertIsNone(result["verified_gate_sha256"])
        self.assertEqual(read(self.target), b"External change after verification\n")

    def test_never_overwrite_an_independent_edit(self):
        self.plan()
        self.select()
        def concurrent(*args, **kwargs):
            result = synthetic_gate(*args, **kwargs)
            self.target.write_bytes(b"External change\n")
            return result
        self.mock.side_effect = concurrent
        with self.connect() as conn:
            result = self.start(conn)
            self.assertEqual(result["state"], "BLOCKED")
            info = result["personalization"]
            self.assertEqual(info["rollback"], "conflict")
            self.assertEqual(read(self.target), b"External change\n")
            self.assertEqual(read(Path(info["journal"])/"original.typ"), self.orig)

    def test_external_deletion_after_publication_is_preserved(self):
        self.plan()
        self.select()

        def delete_during_gate(*args, **kwargs):
            self.target.unlink()
            raise gate.GateInputError("Verification interrupted")

        with self.connect() as conn:
            for interrupted in (True, False):
                with self.subTest(interrupted=interrupted):
                    self.target.write_bytes(self.orig)
                    name = f"delete-{interrupted}"
                    self.mock.side_effect = delete_during_gate
                    if interrupted:
                        with patch.object(transaction, "_fail", side_effect=SystemExit), self.assertRaises(SystemExit):
                            self.start(conn, name)
                        result = transaction.recover(conn, self.config, name, self.pin)
                        self.assertEqual(result["status"], "recovery_conflict")
                        info = result
                    else:
                        info = self.start(conn, name)["personalization"]
                    self.assertEqual(info["rollback"], "conflict")
                    self.assertFalse(self.target.exists())
                    self.assertEqual(read(Path(info["recovery_copy"]) / "displaced.typ"), self.orig)
                    self.assertIsNone(store.load_run(conn, name)["verified_gate_sha256"])

    def test_verification_renews_lease_before_a_competitor_can_acquire_it(self):
        self.plan()
        self.select()
        self.config = replace(self.config, default_lease_ttl_sec=4)
        clock = 1000
        renewed = Event()
        renew = getattr(store, "renew_lease", None)
        keys = store.build_target_lease_keys(str(self.target))

        def track_renewal(*args, **kwargs):
            result = renew(*args, **kwargs)
            if result and kwargs["now"] == 1003:
                renewed.set()
            return result

        def long_gate(*args, **kwargs):
            nonlocal clock
            clock = 1003
            self.assertTrue(renewed.wait(5), "Lease was not renewed during the gate")
            clock = 1005
            with self.connect() as other:
                claimed, conflicts = store.acquire_leases(other, run_id="competitor", owner_step="EXECUTION",
                                                            resource_keys=keys, now=clock, ttl_sec=4)
            self.assertFalse(claimed)
            self.assertEqual(conflicts[0]["run_id"], "a")
            return synthetic_gate(*args, **kwargs)

        self.mock.side_effect = long_gate
        with self.connect() as conn, patch.object(store, "renew_lease", side_effect=track_renewal, create=True):
            self.start(conn, "competitor", authorized=False, now_fn=lambda: clock)
            result = self.start(conn, now_fn=lambda: clock)
        self.assertEqual(result["state"], "DONE", result["personalization"])

    def test_lost_lease_forbids_rollback_after_gate_pass_or_error(self):
        self.plan()
        self.select()
        selected = read(self.path / "bridge.typ")
        keys = store.build_target_lease_keys(str(self.target))
        for failed, claimed in ((False, True), (True, True), (True, False)):
            with self.subTest(gate_failed=failed, lease_claimed=claimed), self.connect() as conn:
                self.target.write_bytes(self.orig)
                clock = 1000
                name = f"expired-{failed}-{claimed}"
                competitor = f"competitor-{failed}-{claimed}"
                self.start(conn, competitor, authorized=False, now_fn=lambda: clock)

                def expire_gate(*args, **kwargs):
                    nonlocal clock
                    clock += self.config.default_lease_ttl_sec + 1
                    if claimed:
                        with self.connect() as other:
                            ok, _ = store.acquire_leases(other, run_id=competitor, owner_step="EXECUTION",
                                                         resource_keys=keys, now=clock)
                            self.assertTrue(ok)
                    if failed:
                        raise gate.GateInputError("Verification failed after expiry")
                    return synthetic_gate(*args, **kwargs)

                self.mock.side_effect = expire_gate
                result = self.start(conn, name, now_fn=lambda: clock)
                self.assertEqual(result["personalization"]["rollback"], "conflict")
                self.assertEqual(store.list_transition_events(conn, name)[-1]["reason"], "recovery_conflict")
                self.assertEqual(read(self.target), selected)
                self.assertIsNone(result["verified_gate_sha256"])
                if claimed:
                    owner, = conn.execute("SELECT run_id FROM resource_leases").fetchone()
                    self.assertEqual(owner, competitor)
                    store.gc_expired_leases(conn, now=clock + self.config.default_lease_ttl_sec)

    def test_identical_external_replacement_during_gate_cannot_commit(self):
        self.plan()
        self.select()
        selected = read(self.path / "bridge.typ")

        def replace_during_gate(*args, **kwargs):
            result = synthetic_gate(*args, **kwargs)
            external_write(self.target, selected, self.target.stat().st_mode & 0o777)
            return result

        self.mock.side_effect = replace_during_gate
        with self.connect() as conn:
            result = self.start(conn)
        self.assertEqual(result["personalization"]["rollback"], "conflict")
        self.assertIsNone(result["verified_gate_sha256"])
        self.assertEqual(read(self.target), selected)

    def test_quota_can_resume_only_after_rollback(self):
        self.plan()
        self.select()
        self.mock.side_effect = gate.GateQuotaError("synthetic quota")
        with self.connect() as conn:
            paused = self.start(conn)
            self.assertEqual(paused["state"], "PAUSED_QUOTA")
            self.assertEqual(read(self.target), self.orig)
            with self.assertRaises(state_machine.RunnerError):
                state_machine.resume_run(conn, self.config, "a", cli="codex")
            self.mock.side_effect = synthetic_gate
            done = state_machine.resume_run(conn, self.config, "a")
            self.assertEqual(done["state"], "DONE", done["personalization"])
            self.assertNotEqual(done["personalization"]["journal"], paused["personalization"]["journal"])

    def test_interrupt_restores_and_propagates(self):
        self.plan()
        self.select()
        self.mock.side_effect = KeyboardInterrupt()
        with self.connect() as conn:
            with self.assertRaises(KeyboardInterrupt):
                self.start(conn)
            self.assertEqual(read(self.target), self.orig)
            self.assertEqual(store.load_run(conn, "a")["state"], "BLOCKED")

    def test_recovery_after_process_loss_is_rollback_only(self):
        self.plan()
        self.select()
        with self.connect() as conn:
            with patch.object(transaction, "_fail", side_effect=SystemExit):
                self.mock.side_effect = KeyboardInterrupt()
                with self.assertRaises(SystemExit):
                    self.start(conn)
            self.assertIn(b"v A = v", read(self.target))
            self.assertEqual(store.load_run(conn, "a")["state"], "GATING")
            with self.assertRaises(ValueError):
                transaction.recover(conn, self.config, "a", "bad")
            with transaction._lock(self.config, "a"), self.assertRaises(ValueError):
                transaction.recover(conn, self.config, "a", self.pin)
            self.assertEqual(transaction.recover(conn, self.config, "a", self.pin)["rollback"], "restored")
            self.assertEqual(read(self.target), self.orig)
            with self.assertRaises(ValueError):
                transaction.recover(conn, self.config, "a", self.pin)

    def test_creation_is_recovered_after_process_dies_at_publication(self):
        self.plan(new=True)
        self.select()
        publish = getattr(transaction, "_rename_exclusive", None)
        link = os.link

        def interrupt_after(operation):
            def move(src, dest, *args, **kwargs):
                operation(src, dest, *args, **kwargs)
                if Path(dest) == self.target:
                    os._exit(42)
            return move

        pid = os.fork()
        if pid == 0:
            try:
                with patch.object(os, "link", side_effect=interrupt_after(link)), \
                     patch.object(transaction, "_rename_exclusive", side_effect=interrupt_after(publish),
                                  create=True), self.connect() as conn:
                    self.start(conn)
            finally:
                os._exit(1)
        _, wait = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(wait), 42)
        self.assertEqual(read(self.target), read(self.path / "bridge.typ"))
        with self.connect() as conn:
            result = transaction.recover(conn, self.config, "a", self.pin)
        self.assertEqual(result["rollback"], "creation_removed")
        self.assertFalse(self.target.exists())

    def test_legacy_creation_with_two_links_is_recoverable(self):
        self.plan(new=True)
        self.select()
        with self.connect() as conn:
            self._prepared_crash(conn)
            journal = Path(store.load_run(conn, "a")["context"]["personalization"]["journal"])
            raw = read(journal / "selected.typ")
            alias = self.target.parent / ".personalize-staged"
            storage.write(alias, raw)
            installed = alias.stat()
            (journal / "publication.json").write_bytes(_bytes({
                "device": installed.st_dev, "inode": installed.st_ino,
                "sha256": digest(raw), "mode": 0o600}))
            os.link(alias, self.target)
            self.assertEqual(self.target.stat().st_nlink, 2)
            result = transaction.recover(conn, self.config, "a", self.pin)
        self.assertEqual(result["rollback"], "creation_removed")
        self.assertFalse(self.target.exists())
        self.assertFalse(alias.exists())

    def test_rollback_keeps_a_same_inode_save_at_displacement(self):
        for creating in (False, True):
            with self.subTest(creating=creating):
                target = self.repo / f"proof-{creating}.typ"
                target.write_bytes(self.orig)
                self.target = target
                self.path = self.state / f"plan-{creating}"
                self.decision = self.state / f"decision-{creating}.json"
                self.plan(new=creating)
                self.select()
                replaced = b"= Editor saved new text\n"
                rename = getattr(transaction, "_rename_exclusive", None)
                unlink = Path.unlink
                replace = os.replace

                def save_then_move(src, dest, **kwargs):
                    if src == target and dest.name == "withdrawn.typ":
                        target.write_bytes(replaced)
                    rename(src, dest, **kwargs)

                def save_then_unlink(path, *args, **kwargs):
                    if path == target:
                        target.write_bytes(replaced)
                    return unlink(path, *args, **kwargs)

                def save_then_replace(src, dest):
                    if dest == target and b"v A = v" in read(target):
                        target.write_bytes(replaced)
                    replace(src, dest)

                self.mock.side_effect = gate.GateInputError("Force rollback")
                with patch.object(transaction, "_rename_exclusive", side_effect=save_then_move, create=True), \
                     patch.object(Path, "unlink", save_then_unlink), \
                     patch.object(os, "replace", side_effect=save_then_replace), \
                     self.connect() as conn:
                    result = self.start(conn, f"race-{creating}")
                self.assertEqual(result["state"], "BLOCKED")
                self.assertEqual(result["personalization"]["rollback"], "conflict")
                self.assertEqual(read(target), replaced)

    def test_rollback_retains_a_save_through_an_already_open_descriptor(self):
        self.plan()
        self.select()
        rename = transaction._rename_exclusive
        original = self.target
        saved = b"= Edited from an open descriptor\n"
        with self.connect() as conn:
            installed = None

            def open_editor(*args, **kwargs):
                nonlocal installed
                installed = original.open("r+b")
                self.addCleanup(installed.close)
                raise gate.GateInputError("Force rollback")

            def save_when_restored(src, dest, **kwargs):
                if src.name == "displaced.typ" and dest == original:
                    installed.seek(0)
                    installed.write(saved)
                    installed.truncate()
                    installed.flush()
                rename(src, dest, **kwargs)

            self.mock.side_effect = open_editor
            with patch.object(transaction, "_rename_exclusive", side_effect=save_when_restored):
                result = self.start(conn)
        recovery = Path(result["personalization"]["recovery_copy"])
        self.assertEqual(result["personalization"]["rollback"], "conflict")
        self.assertEqual(read(recovery / "withdrawn.typ"), saved)
        self.assertEqual(read(original), self.orig)

    def test_parent_symlink_swap_cannot_displace_an_unrelated_manuscript(self):
        self.plan()
        self.select()
        moved, other = self.root / "moved", self.root / "other"
        other.mkdir()
        unrelated = other / self.target.name
        unrelated.write_bytes(b"= Unrelated manuscript\n")
        inode = self.target.stat().st_ino
        rename = transaction._rename_exclusive

        def swap_before_move(src, dest, **kwargs):
            if src == self.target and dest.name == "displaced.typ":
                self.repo.rename(moved)
                self.repo.symlink_to(other, target_is_directory=True)
            rename(src, dest, **kwargs)

        with patch.object(transaction, "_rename_exclusive", side_effect=swap_before_move), self.connect() as conn:
            result = self.start(conn)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertEqual(result["personalization"]["rollback"], "conflict")
        self.assertTrue(unrelated.is_file(), "The unrelated manuscript was displaced")
        self.assertEqual(read(unrelated), b"= Unrelated manuscript\n")
        self.assertEqual(read(moved / self.target.name), self.orig)
        self.assertEqual((moved / self.target.name).stat().st_ino, inode)
        self.mock.assert_not_called()

    def test_recovery_refuses_a_replaced_parent_after_process_loss(self):
        self.plan()
        self.select()
        rename = transaction._rename_exclusive

        def stop_after_displacing(src, dest, **kwargs):
            rename(src, dest, **kwargs)
            if src == self.target and dest.name == "displaced.typ":
                raise SystemExit("Stopped before publishing")

        with self.connect() as conn:
            with patch.object(transaction, "_rename_exclusive", side_effect=stop_after_displacing), \
                 patch.object(transaction, "_fail", side_effect=SystemExit), self.assertRaises(SystemExit):
                self.start(conn)
            self.repo.rename(self.root / "moved")
            self.repo.mkdir()
            result = transaction.recover(conn, self.config, "a", self.pin)
        self.assertEqual(result["rollback"], "conflict")
        self.assertFalse(self.target.exists())
        self.assertEqual(read(Path(result["recovery_copy"]) / "displaced.typ"), self.orig)

    def test_cross_volume_recovery_staging_is_outside_the_git_work_tree(self):
        worktree = self.root / "worktree"
        worktree.mkdir()
        moved_repo = worktree / self.repo.name
        self.repo.rename(moved_repo)
        self.repo = moved_repo
        self.target = moved_repo / self.target.name
        subprocess.run(["git", "init", "-q", str(worktree)], check=True)
        self.plan()
        self.select()
        runs = self.state / "runs"
        stat_path, fstat = Path.stat, os.fstat

        def different_device(st):
            return SimpleNamespace(st_dev=st.st_dev + 1, st_ino=st.st_ino,
                                   st_mode=st.st_mode, st_uid=st.st_uid)

        def state_device_for_path(path, *args, **kwargs):
            st = stat_path(path, *args, **kwargs)
            return different_device(st) if path.parent.parent == runs and path.name.startswith(".reviewed-") else st

        def state_device_for_fd(fd):
            st = fstat(fd)
            for journal in runs.glob("*/.reviewed-*"):
                if st.st_ino == stat_path(journal).st_ino:
                    return different_device(st)
            return st

        # Model the device boundary while exercising the real directory
        # placement, descriptor-relative renames and Git index.
        with patch.object(Path, "stat", state_device_for_path), \
             patch.object(os, "fstat", state_device_for_fd), self.connect() as conn:
            result = self.start(conn)
        self.assertEqual(result["state"], "DONE", result["personalization"])
        recovery = Path(result["personalization"]["recovery_copy"])
        self.assertEqual(recovery.parent, self.root)
        self.assertEqual(read(recovery / "displaced.typ"), self.orig)
        subprocess.run(["git", "-C", str(worktree), "add", "-A"], check=True)
        tracked = subprocess.check_output(["git", "-C", str(worktree), "ls-files"], text=True)
        self.assertEqual(tracked.splitlines(), [self.target.relative_to(worktree).as_posix()])

    def test_recovery_restores_original_if_publication_stops_after_displacing_it(self):
        self.plan()
        self.select()
        rename = transaction._rename_exclusive

        def interrupt_after_displacing(src, dest, **kwargs):
            rename(src, dest, **kwargs)
            if src == self.target and dest.name == "displaced.typ":
                raise SystemExit("Stopped before publishing the candidate")

        with self.connect() as conn:
            with patch.object(transaction, "_rename_exclusive", side_effect=interrupt_after_displacing), \
                 patch.object(transaction, "_fail", side_effect=SystemExit), self.assertRaises(SystemExit):
                self.start(conn)
            self.assertFalse(self.target.exists())
            self.assertEqual(store.load_run(conn, "a")["state"], "GATING")
            def interrupt_restore(src, dest, **kwargs):
                if src.name == "displaced.typ" and dest == self.target:
                    raise SystemExit("Stopped before restoring the original")
                rename(src, dest, **kwargs)

            with (patch.object(transaction, "_rename_exclusive", side_effect=interrupt_restore),
                  self.assertRaises(SystemExit)):
                transaction.recover(conn, self.config, "a", self.pin)
            journal = Path(store.load_run(conn, "a")["context"]["personalization"]["journal"])
            work = journal / "publication"
            self.assertEqual(read(work / "candidate.typ"), read(self.path / "bridge.typ"))
            self.assertFalse(self.target.exists())
            result = transaction.recover(conn, self.config, "a", self.pin)
            self.assertEqual(result["rollback"], "restored")
            self.assertFalse((Path(result["recovery_copy"]) / "candidate.typ").exists())
        self.assertEqual(read(self.target), self.orig)

    def _prepared_crash(self, conn, name="a"):
        with patch.object(transaction, "_final", side_effect=SystemExit("crash")), \
             patch.object(transaction, "_fail", side_effect=SystemExit("crash")):
            with self.assertRaises(SystemExit):
                self.start(conn, name)
        run = store.load_run(conn, name)
        self.assertEqual(run["state"], "GATING")
        self.assertEqual(run["context"]["personalization"]["rollback"], "prepared")

    def test_recovery_does_not_remove_another_editors_identical_file(self):
        self.plan(new=True)
        self.select("bridge")
        selected = read(self.path / "bridge.typ")
        with self.connect() as conn:
            self._prepared_crash(conn)
            external_write(self.target, selected, 0o600)
            result = transaction.recover(conn, self.config, "a", self.pin)
            self.assertEqual(result["rollback"], "conflict")
            self.assertEqual(result["state"], "BLOCKED")
            self.assertEqual(read(self.target), selected)
            self.assertIsNone(store.load_run(conn, "a")["pause_reason"])

    def test_recovery_does_not_overwrite_an_existing_identical_edit(self):
        self.plan()
        self.select("bridge")
        selected = read(self.path / "bridge.typ")
        mode = self.target.stat().st_mode & 0o777
        with self.connect() as conn:
            self._prepared_crash(conn)
            external_write(self.target, selected, mode)
            result = transaction.recover(conn, self.config, "a", self.pin)
            self.assertEqual(result["rollback"], "conflict")
            self.assertEqual(read(self.target), selected)
            self.assertEqual(self.target.stat().st_mode & 0o777, mode)

    def test_failed_publication_preserves_a_concurrent_identical_edit(self):
        self.plan()
        self.select("bridge")
        selected = read(self.path / "bridge.typ")
        mode = self.target.stat().st_mode & 0o777
        original_replace = transaction._replace

        def racing_replace(target, expected, data, mode_, expected_mode, **kwargs):
            external_write(target, data, mode_)
            return original_replace(target, expected, data, mode_, expected_mode, **kwargs)

        with patch.object(transaction, "_replace", side_effect=racing_replace), \
             self.connect() as conn:
            result = self.start(conn)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertEqual(result["personalization"]["rollback"], "conflict")
        self.assertEqual(read(self.target), selected)
        self.assertEqual(self.target.stat().st_mode & 0o777, mode)

    def test_blocked_and_quota_pause_contracts(self):
        self.plan()
        self.select()
        self.mock.side_effect = gate.GateInputError("Synthetic fault")
        with self.connect() as conn:
            blocked = self.start(conn, "blocked")
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertIsNone(blocked["pause_reason"])
        self.assertIsNone(blocked["resume_after"])
        self.assertNotIn("Pause:", state_machine.format_run_human(blocked))
        self.mock.side_effect = gate.GateQuotaError("synthetic quota")
        with self.connect() as conn:
            paused = self.start(conn, "quota")
            history = store.list_transition_events(conn, "quota")
        self.assertEqual(paused["state"], "PAUSED_QUOTA")
        self.assertEqual(paused["pause_reason"], "quota_exhausted")
        self.assertIsNotNone(paused["resume_after"])
        self.assertEqual(history[-1]["reason"], "quota_exhausted")

    def test_parse_and_runtime_errors_follow_json_default(self):
        for argv in (["personalize", "verify"], ["study", "compare"]):
            with self.subTest(argv=argv):
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(argv)
                self.assertEqual(code, 2)
                self.assertEqual(decode(out.getvalue())["status"], "error")
                self.assertEqual(err.getvalue(), "")

    def test_standalone_heading_is_required_before_preview(self):
        titleless = TEXT.replace("= Title", "// Title").replace("== First", "=== First")
        self.target.write_text(titleless)
        with self.assertRaisesRegex(ValueError, "heading"):
            self.plan()
        self.assertFalse(self.path.exists())
        render.require_standalone_heading(self.config, b"= Title\n\nText\n")
        render.require_standalone_heading(self.config, b"== Title\n\nText\n")

    def test_preflight_failure_has_no_visible_effect(self):
        self.plan()
        self.select()
        self.preflight.return_value = False, [], [], {"failed_stage": "typst-lint"}
        with self.connect() as conn:
            result = self.start(conn)
            self.assertEqual(result["state"], "BLOCKED")
            self.assertEqual(result["personalization"]["gate_stage"], "typst-lint")
            self.assertEqual(result["personalization"]["rollback"], "not_needed")
            self.assertEqual(read(self.target), self.orig)
            self.mock.assert_not_called()

    def test_visual_equivalence_is_checked_independently_of_bytes(self):
        self.plan()
        self.select()
        same = synthetic_visual(b"%PDF-light")
        def changed_at_gate(pdf):
            return synthetic_visual(pdf) if pdf.startswith(b"%PDF-fixture-") else same
        with patch.object(render, "inspect_pdf", side_effect=changed_at_gate), self.connect() as conn:
            self.assertEqual(self.start(conn)["personalization"]["rollback"], "restored")
            self.assertEqual(read(self.target), self.orig)
        for change in (dict(pages=2), dict(text_sha256="other"), dict(out_of_page_words=1)):
            pair = {"light": same, "dark": dict(synthetic_visual(b"%PDF-dark"), **change)}
            self.assertFalse(render.visible_pair(pair))

    def test_modified_evidence_during_gate_is_stale(self):
        self.plan()
        self.select()
        def mutate(*args, **kwargs):
            result = synthetic_gate(*args, **kwargs)
            (self.path/"original-dark.pdf").write_bytes(b"%PDF-exchanged")
            return result
        self.mock.side_effect = mutate
        with self.connect() as conn:
            result = self.start(conn)
            self.assertEqual(result["state"], "BLOCKED")
            self.assertEqual(read(self.target), self.orig)

    def test_cli_approval_and_replay(self):
        def invoke(*args, expected=0):
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                code = cli.main(["--db", str(self.config.db_path), "--state-dir", str(self.state),
                                 *map(str, args), "--json"])
            self.assertEqual(code, expected, (out.getvalue(), err.getvalue()))
            return decode(out.getvalue())
        planned = invoke("personalize", "plan", self.target, "--repo-root", self.repo, "--family", "fresh",
                         "--premise", "5", "--at", "11", "--symbol", "a_n", "--scalar", "--output", self.path)
        form = decode(read(self.path/"review-template.json"))
        for entry in form["checks"].values():
            entry.update(note="Synthetic", results=dict.fromkeys(bundle.CHECKS, True))
        self.review.write_bytes(_bytes(form))
        dec = invoke("personalize", "decide", "--plan", self.path, "--expect-plan-sha256",
                     planned["plan_sha256"], "--review", self.review, "--choose", "cue",
                     "--reason", "Fixture", "--output", self.decision)
        self.assertEqual(invoke("personalize", "verify", "--decision", self.decision, "--expect-decision-sha256",
                                dec["decision_sha256"])["choice"], "cue")
        ready = invoke("run", self.target, "--repo-root", self.repo, "--personalized", self.decision,
                       "--expect-personalized-sha256", dec["decision_sha256"], "--dry-run", expected=11)
        self.assertEqual(ready["state"], "PAUSED_APPROVAL")
        self.mock.assert_not_called()
        done = invoke("approve", "--run-id", ready["run_id"], "--run-now")
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(read(self.target), read(self.path/"cue.typ"))

    def test_recover_accepts_shared_state_flags_before_subcommand(self):
        self.plan()
        self.select()
        with self.connect() as conn:
            self._prepared_crash(conn)
        flags = ["--db", str(self.config.db_path), "--state-dir", str(self.state)]
        with redirect_stdout(StringIO()) as output:
            rc = cli.main(["personalize", *flags, "recover", "--run-id", "a",
                           "--expect-decision-sha256", self.pin, "--authorize"])
        self.assertEqual(rc, 0, output.getvalue())
        self.assertEqual(decode(output.getvalue())["status"], "interruption_recovered")


class OfflineIntegration(unittest.TestCase):
    """Real native parser, typst-lint, compile, render, SQLite and gate assembly.

    The three semantic responses are deterministic fixtures. They cannot be
    selected by the CLI, and the entire temporary DB is discarded.
    """
    def test_local_stack_with_synthetic_semantics(self):
        self._integration(False, False, None)

    def test_private_draft_with_real_compile(self):
        self._integration(False, True, None)

    def test_mounted_second_section_with_real_compile(self):
        self._integration(True, False, "S01")

    def test_book_preview_rejects_a_candidate_the_real_entry_never_reads(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            target = repo / "chapter.typ"
            raw = b"== A rectangle\n\nCandidate manuscript.\n"
            (repo / "main.typ").write_bytes(render.HEADER + b"== A rectangle\n\nUnrelated book text.\n")
            config = MathRunnerConfig.from_env()
            reports, pdfs = render.compile_pair(
                config, {"repo": str(repo), "target": str(target)}, raw, True, repo,
            )
            self.assertFalse(pdfs)
            self.assertEqual({theme: report["status"] for theme, report in reports.items()},
                             dict.fromkeys(render.THEMES, "compile_failed"))

    def _integration(self, book, create, subsection):
        content = b"""#let paragraph_tab = h(1em)
#set math.equation(numbering: "(1)")
== A rectangle
=== Uniform density
#paragraph_tab
Let $w$ and $h$ be the side lengths. Its area is
$ A = w h $ <area>

#paragraph_tab
The density $r$ is constant. By @area the mass is
$ M = r w h $
"""
        if book:
            content = (b"#let paragraph_tab = h(1em)\n"
                       b"= Chapter introduction\n\n#paragraph_tab\nLead-in material.\n#pagebreak()\n"
                       b"== Earlier section\n\n#paragraph_tab\nEarlier material.\n#pagebreak()\n"
                       + content)
        offset = 11 if book else 0
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "manuscript"
            private = root / "fixture" / "state"
            private.mkdir(parents=True)
            repo.mkdir()
            target = repo / "chapter.typ"
            draft = private/"initial.typ" if create else None
            (draft or target).write_bytes(content)
            if book:
                (repo/"main.typ").write_bytes(render.HEADER + b'#include "chapter.typ"\n')
            scope = scope_args(None, subsection, False)
            cfg = replace(MathRunnerConfig.from_env(state_dir=private, db_path=private/"db"), max_gate_workers=2)
            spec = dict(family="rectangle", premise=7 + offset, at=11 + offset, scalar=True, symbol="w")
            dest, review, pick = private/"plan", private/"review.json", private/"choice.json"
            original_command = gate._run_json_command
            calls = []
            selected = content.replace(b"M = r w h", b"M = r A = r w h")
            swapped, semantic_reads = Event(), Barrier(2)
            def isolated(argv, **kwargs):
                mode = argv[1]
                if mode in ("check-authoring", "compile", "render-excerpt"):
                    calls.append(mode)
                    return original_command(argv, **kwargs)
                if mode not in ("section-check", "reader-check", "document-check"):
                    raise AssertionError("Unexpected command " + mode)
                calls.append(mode)
                self.assertEqual(argv[argv.index("--logical-target") + 1], str(target))
                if mode == "section-check":
                    # Swap the live pathname for both semantic stages, then
                    # restore the original inode before rendering and commit.
                    target.rename(repo / "editor-save.typ")
                    target.write_bytes(content)
                    swapped.set()
                if mode == "reader-check":
                    self.assertTrue(swapped.wait(5))
                self.assertEqual(read(Path(argv[2])), selected)
                if mode in ("section-check", "reader-check"):
                    semantic_reads.wait(5)
                if mode == "reader-check":
                    (repo / "editor-save.typ").replace(target)
                if mode == "document-check":
                    if book:
                        self.assertEqual(argv[argv.index("--repo-root")+1], str(repo))
                        self.assertEqual(argv[argv.index("--replace-in-repo")+1], target.name)
                        self.assertEqual(argv[argv.index("--compile-mode")+1], "book")
                    else:
                        self.assertEqual(argv[argv.index("--repo-root")+1], str(repo))
                        self.assertEqual(argv[argv.index("--replace-in-repo")+1], "chapter.typ")
                        self.assertIn("--render-root", argv)
                    self.assertEqual(argv[argv.index("--theme")+1], "both")
                    self.assertIn("--no-cache", argv)
                    self.assertIn("--verify-input", argv)
                    self.assertIn("--verify-single-include", argv)
                    # Use the linter's real book fork and two-theme render. No model here.
                    raw, i = [argv[0], "render-excerpt"], 2
                    while i < len(argv):
                        if argv[i] == "--logical-target":
                            i += 2
                            continue
                        if argv[i] == "--no-cache":
                            i += 1
                            continue
                        if argv[i] == "--render-root":
                            raw[raw.index("--repo-root") + 1] = argv[i + 1]
                            i += 2
                            continue
                        raw.append(argv[i])
                        i += 1
                    rc, excerpt_payload, _, err = original_command(raw, **kwargs)
                    self.assertEqual(rc, 0, err)
                else:
                    excerpt_payload = None
                response = dict(mode=mode, overall_score=.94, passed=True, tier1_math_gate_passed=True,
                                subsection_scores={"S01": .94}, defects=[], raw_answers={"Q": {"noul": .94}},
                                quantitative_signals={}, reader_paragraphs=[
                                    dict(block_id="P", parent_block_id="B", subsection_id="S01",
                                         line_start=10, line_end=11, passed=True, score=.94)
                                ] if mode == "reader-check" else [])
                if isinstance(excerpt_payload, dict) and "compiled_inputs" in excerpt_payload:
                    response["compiled_inputs"] = excerpt_payload["compiled_inputs"]
                return 0, response, _bytes(response).decode(), ""
            with patch.object(storage, "VALIDATION", root), \
                 patch.object(gate, "_run_json_command", side_effect=isolated):
                result = bundle.create(cfg, target, draft, repo, scope, spec, [], book, dest)
                self.assertEqual(len(result["compiled_both"]), 4)
                form = decode(read(dest / "review-template.json"))
                for row in form["checks"].values():
                    row.update(note="Synthetic review", results=dict.fromkeys(bundle.CHECKS, True))
                review.write_bytes(_bytes(form))
                choice = bundle.decide(cfg, dest, result["plan_sha256"], review, "bridge",
                                       "Expose the area in the mass formula", pick)
                with closing(store.connect(cfg.db_path)) as conn:
                    done = state_machine.start_run(conn, cfg, run_id="isolated", target_file=str(target),
                          repo_root=str(repo), authorized=True, personalized=pick, subsection_id=subsection,
                          compile_mode="section" if book else None,
                          expect_personalized_sha256=choice["decision_sha256"])
                self.assertEqual(done["state"], "DONE", (calls, done.get("personalization")))
                self.assertEqual(read(target), selected)
                self.assertEqual(set(calls), {"check-authoring", "render-excerpt" if book else "compile",
                                              "section-check", "reader-check", "document-check"})
                if book:
                    for theme in render.THEMES:
                        pdf = read(dest / f"bridge-{theme}.pdf")
                        visible = subprocess.check_output(["pdftotext", "-", "-"], input=pdf).decode()
                        self.assertIn("Lead-in material.", visible)
                        self.assertIn("Earlier material.", visible)
                        self.assertIn("the mass is", visible)

                self.assertEqual(done["verified_gate_sha256"], digest(read(target)))
                self.assertEqual(len(done["personalization"]["final_pdfs"]), 2)


class Proofing(Example):
    def test_artifacts_use_personalization_storage_and_private_modes(self):
        with patch.object(corpus, "_directory", side_effect=AssertionError("Corpus path policy")):
            self.plan()
            self.select()
            self.assertEqual(self.replay()[0]["choice"], "bridge")
        for artifact in (self.path / "plan.json", self.path / "bridge.typ", self.decision):
            self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
        original = read(self.decision)
        with self.assertRaises(FileExistsError):
            self.select()
        self.assertEqual(read(self.decision), original)
        alias = self.state / "alias.json"
        alias.symlink_to(self.decision)
        for invalid in (self.target, alias):
            with self.subTest(path=invalid), self.assertRaisesRegex(ValueError, "inputs and outputs"):
                bundle.replay(self.config, invalid, self.pin)
        self.decision.write_bytes(b" " * (storage.MAX_JSON + 1))
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.replay()

    def test_replay_inspects_the_verified_pdf_buffer(self):
        self.plan()
        self.select()
        path = self.path / "bridge-light.pdf"
        verified = read(path)
        original_read = bundle.local_file
        render.inspect_pdf.reset_mock()

        def swap_after_read(folder, name, limit):
            raw = original_read(folder, name, limit)
            if folder == self.path and name == path.name:
                external_write(path, b"%PDF-replacement", 0o600)
            return raw

        with patch.object(bundle, "local_file", side_effect=swap_after_read):
            self.assertEqual(self.replay()[0]["choice"], "bridge")
        self.assertIn(verified, [call.args[0] for call in render.inspect_pdf.call_args_list])
        with self.assertRaisesRegex(ValueError, "Changed preview PDF"):
            self.replay()

    def test_visible_lengths_ignore_source_macros_and_comments(self):
        self.plan()
        pairs = decode(read(self.path/"plan.json"))["renderings"]
        for report in pairs["bridge"].values():
            report["visual"]["extracted_characters"] += 4
        before = scores.designs(self.orig, SPEC, pairs)
        after = scores.designs(self.orig.replace(b"By @premise", b"// hidden " + b"a"*4000), SPEC, pairs)
        self.assertEqual(before["bridge"]["load"], after["bridge"]["load"])
        self.assertEqual(after["bridge"]["load"], 360/900)
        self.assertEqual(after["bridge"]["added_characters"], 4)
        self.assertEqual(after["cue"]["extra"], 0)
        pairs["original"]["dark"]["status"] = "compile_failed"
        self.assertEqual(set(scores.designs(self.orig, SPEC, pairs).values()), {None})

    def test_explanation_uses_reviewed_formulas_and_no_raw_labels(self):
        from math_runner.personalize import explain
        self.plan()
        reason = 'Prefer this one ] #panic("example")'
        result = bundle.decide(self.config, self.path, self.out["plan_sha256"], self.review,
                               "bridge", reason, self.decision)
        target = self.state/"explanation"
        info = explain.publish(self.config, self.decision, result["decision_sha256"], target)
        self.assertEqual(info["status"], "explained")
        sheet = read(target/"comparison.typ").decode()
        self.assertIn("C = v A = v a_n b", sheet)
        self.assertIn("평균 − 표준편차", sheet)
        self.assertIn("underline(a_n)", sheet)
        self.assertIn(explain.quoted(reason), sheet)
        self.assertNotIn(str(self.root), sheet)
        self.assertFalse(self.mock.called)

    def test_explanation_compiles_headingless_sheet_in_both_themes(self):
        from math_runner.personalize import explain
        self.plan()
        self.select()
        dest = self.state / "real-comparison"
        self.renderer.stop()
        self.visual.stop()
        inspect = render.inspect_pdf

        def inspect_pdf(pdf):
            if pdf.startswith(b"%PDF-fixture-"):
                return synthetic_visual(pdf)
            return inspect(pdf)

        with patch.object(render, "inspect_pdf", side_effect=inspect_pdf):
            explained = explain.publish(self.config, self.decision, self.pin, dest)
        self.assertEqual(explained["status"], "explained")
        content = read(dest / "comparison.typ")
        with self.assertRaisesRegex(ValueError, "heading"):
            render.require_standalone_heading(self.config, content)
        self.assertTrue(render.distinct(decode(read(dest / "manifest.json"))["previews"]))
        for theme in render.THEMES:
            self.assertTrue(read(dest / (theme + ".pdf")).startswith(b"%PDF-"))

    def test_book_entry_is_pinned(self):
        main = self.repo/"main.typ"
        main.write_text('#include "test.typ"')
        with self.assertRaises(ValueError):
            self.plan()
        planned = bundle.create(self.config, self.target, None, self.repo, SCOPE, SPEC, [], True, self.path)
        main.write_text("// new context")
        with self.assertRaises(ValueError):
            bundle.restore(self.config, self.path, planned["plan_sha256"])

    def test_intermediate_book_dependency_change_blocks_restore_recheck_and_commit(self):
        """Regression for stale-book-dependencies: all compiled book deps are verified through commit."""
        main = self.repo / "main.typ"
        wrapper = self.repo / "wrapper.typ"
        macros = self.repo / "macros.typ"
        main.write_text('#include "wrapper.typ"\n')
        wrapper.write_text('#include "test.typ"\n')
        macros.write_text("#let k = 1\n")

        def book_preview(config, binding, raw, project, parent, *, sheet=False):
            reports, files = synthetic_preview(config, binding, raw, project, parent, sheet=sheet)
            if project and not sheet:
                deps = {
                    "main.typ": digest(read(main)),
                    "wrapper.typ": digest(read(wrapper)),
                    "macros.typ": digest(read(macros)),
                }
                for rec in reports.values():
                    rec["dependencies"] = dict(deps)
            return reports, files

        def book_gate(config, target, **kw):
            res = synthetic_gate(config, target, **kw)
            res["document_result"]["compiled_inputs"] = {
                "main.typ": digest(read(main)),
                "wrapper.typ": digest(read(wrapper)),
                "macros.typ": digest(read(macros)),
            }
            return res

        with patch.object(render, "compile_pair", side_effect=book_preview), \
             patch.object(gate, "run_gate", side_effect=book_gate):
            planned = bundle.create(self.config, self.target, None, self.repo, SCOPE, SPEC, [], True, self.path)
            form = decode(read(self.path / "review-template.json"))
            for check in form["checks"].values():
                check.update(note="Book fixture", results=dict.fromkeys(bundle.CHECKS, True))
            self.review.write_bytes(_bytes(form))
            dec = bundle.decide(self.config, self.path, planned["plan_sha256"], self.review, "bridge", "ok", self.decision)

            # Mutating an intermediate wrapper must fail restore and recheck_inputs.
            wrapper.write_text("// wrapper dropped target\n")
            with self.assertRaisesRegex(ValueError, "Book dependency changed: wrapper.typ"):
                bundle.restore(self.config, self.path, planned["plan_sha256"])
            with self.assertRaisesRegex(ValueError, "Book dependency changed: wrapper.typ"):
                bundle.recheck_inputs(self.decision, dec["decision_sha256"])

            # Restore wrapper, then mutate macros.typ AFTER recheck_inputs right before verify_commit.
            wrapper.write_text('#include "test.typ"\n')
            orig_recheck = bundle.recheck_inputs
            calls = {"n": 0}

            def mutate_after_first_recheck(path, pin):
                calls["n"] += 1
                res = orig_recheck(path, pin)
                if calls["n"] == 1:
                    macros.write_text("#let k = 999\n")
                return res

            with patch.object(bundle, "recheck_inputs", side_effect=mutate_after_first_recheck), self.connect() as conn:
                self.sc = SCOPE
                self.pin = dec["decision_sha256"]
                run = self.start(conn, name="book-toctou")
                self.assertEqual(run["state"], "BLOCKED")
                self.assertEqual(read(self.target), self.orig)

    def test_selected_candidate_dependencies_not_blocked_by_other_candidate_deps_and_package_deps_verified(self):
        """Regressions for per-candidate book_dependencies and @package-cache verification."""
        with TemporaryDirectory() as pkg_tmp:
            pkg_root = Path(pkg_tmp).resolve()
            pkg_file = pkg_root / "preview" / "mannot" / "0.1.0" / "lib.typ"
            pkg_file.parent.mkdir(parents=True)
            pkg_file.write_text("#let mark(x) = x\n")
            pkg_sha = digest(pkg_file.read_bytes())

            (self.repo / "main.typ").write_text('#include "test.typ"\n')
            helper_a = self.repo / "helper_a.typ"
            helper_b = self.repo / "helper_b.typ"
            helper_a.write_text("#let a = 1\n")
            helper_b.write_text("#let b = 2\n")
            main_sha = digest((self.repo / "main.typ").read_bytes())
            a_sha = digest(helper_a.read_bytes())
            b_sha = digest(helper_b.read_bytes())

            orig_deps = {"main.typ": main_sha, "helper_a.typ": a_sha}
            bridge_deps = {
                "main.typ": main_sha,
                "helper_b.typ": b_sha,
                "@package-cache/preview/mannot/0.1.0/lib.typ": pkg_sha,
            }

            def per_candidate_preview(config, binding, raw, project, parent, *, sheet=False):
                reports, pdfs = synthetic_preview(config, binding, raw, project, parent, sheet=sheet)
                deps = orig_deps if raw == self.orig else bridge_deps
                for rec in reports.values():
                    rec["dependencies"] = dict(deps)
                return reports, pdfs

            def bridge_only_gate(config, target, *args, **kwargs):
                res = synthetic_gate(config, target, *args, **kwargs)
                res["document_result"]["compiled_inputs"] = dict(bridge_deps)
                return res

            with patch.dict(os.environ, {"TYPST_PACKAGE_CACHE_PATH": str(pkg_root)}), \
                 patch.object(render, "compile_pair", side_effect=per_candidate_preview), \
                 patch.object(gate, "run_gate", side_effect=bridge_only_gate):
                planned = bundle.create(self.config, self.target, None, self.repo, SCOPE, SPEC, [], True, self.path)
                form = decode(read(self.path / "review-template.json"))
                for check in form["checks"].values():
                    check.update(note="Different candidate deps", results=dict.fromkeys(bundle.CHECKS, True))
                self.review.write_bytes(_bytes(form))
                dec = bundle.decide(self.config, self.path, planned["plan_sha256"], self.review, "bridge", "ok", self.decision)
                with self.connect() as conn:
                    self.sc = SCOPE
                    self.pin = dec["decision_sha256"]
                    run = self.start(conn, name="per-candidate-deps")
                    self.assertEqual(run["state"], "DONE")

                # Tampering with cached package file must fail verify_book_dependencies.
                pkg_file.write_text("#let mark(x) = [tampered]\n")
                with self.assertRaisesRegex(ValueError, "Book dependency changed: @package-cache/preview/mannot/0.1.0/lib.typ"):
                    bundle.verify_book_dependencies({"repo": str(self.repo), "target": str(self.target)}, True, bridge_deps)

    def test_commit_rechecks_target_after_dependency_check_and_checks_lease_after_lock(self):
        """BLOCKER regressions: verify_commit target ordering and post-BEGIN IMMEDIATE lease expiry."""
        # 1. Target edited during recheck_inputs inside verify_commit must block commit (never record DONE).
        (self.repo / "main.typ").write_text('#include "test.typ"\n')
        main_sha = digest(read(self.repo / "main.typ"))

        def book_preview(config, binding, raw, project, parent, *, sheet=False):
            reports, files = synthetic_preview(config, binding, raw, project, parent, sheet=sheet)
            for rec in reports.values():
                rec["dependencies"] = {"main.typ": main_sha}
            return reports, files

        def book_gate(config, target, **kw):
            res = synthetic_gate(config, target, **kw)
            res["document_result"]["compiled_inputs"] = {"main.typ": main_sha}
            return res

        with patch.object(render, "compile_pair", side_effect=book_preview), \
             patch.object(gate, "run_gate", side_effect=book_gate):
            planned = bundle.create(self.config, self.target, None, self.repo, SCOPE, SPEC, [], True, self.path)
            form = decode(read(self.path / "review-template.json"))
            for check in form["checks"].values():
                check.update(note="Book fixture", results=dict.fromkeys(bundle.CHECKS, True))
            self.review.write_bytes(_bytes(form))
            dec = bundle.decide(self.config, self.path, planned["plan_sha256"], self.review, "bridge", "ok", self.decision)

            orig_recheck = bundle.recheck_inputs
            calls = {"n": 0}

            def edit_target_inside_verify_commit(path, pin):
                calls["n"] += 1
                res = orig_recheck(path, pin)
                if calls["n"] == 2:
                    self.target.write_bytes(self.orig + b"\n% editor save during commit guard\n")
                return res

            with patch.object(bundle, "recheck_inputs", side_effect=edit_target_inside_verify_commit), self.connect() as conn:
                self.sc = SCOPE
                self.pin = dec["decision_sha256"]
                run = self.start(conn, name="target-save-during-commit-guard")
                self.assertEqual(run["state"], "BLOCKED")

        # 2. Lease expiring while waiting for BEGIN IMMEDIATE (expires_at=110, lock acquired at now_fn()=111) must fail.
        with self.connect() as conn:
            store.create_run(
                conn,
                run_id="lease-expiry-race",
                target_file=str(self.target),
                repo_root=str(self.repo),
                scope_mode="subsection",
                base_sha256=digest(self.orig),
                context={"dry_run": False},
                authorized=True,
                now=100,
            )
            for st in ("SCOPE_VALIDATED", "MODEL_SELECTED", "AUTHORING", "GATING"):
                store.commit_step(conn, "lease-expiry-race", next_state=st, reason="test", context={"dry_run": False}, now=100)
            key, = store.build_target_lease_keys(str(self.target), canonical=True)
            ok, _ = store.acquire_leases(conn, run_id="lease-expiry-race", owner_step="PERSONALIZED", resource_keys=[key], now=100, ttl_sec=10)
            self.assertTrue(ok)  # expires_at == 110
            with self.assertRaisesRegex(store.InvalidTransitionError, "Target lease lost"):
                store.commit_step(
                    conn,
                    "lease-expiry-race",
                    next_state="DONE",
                    reason="test",
                    context={"dry_run": False},
                    current_sha256=digest(self.orig),
                    verified_gate_sha256=digest(self.orig),
                    now=109,
                    now_fn=lambda: 111,
                    required_lease=(key, "PERSONALIZED"),
                )
            self.assertEqual(store.load_run(conn, "lease-expiry-race")["state"], "GATING")

        # 3. run_scoped_compile passes --verify-single-include when verify_single_include=True in book mode.
        seen_argv = []
        def fake_json_cmd(argv, **_kw):
            seen_argv.append(list(argv))
            Path(argv[argv.index("--output-pdf") + 1]).write_bytes(b"%PDF-1.4 ok\n")
            return 0, {}, "", ""
        with patch.object(gate, "_run_json_command", side_effect=fake_json_cmd):
            scope_obj = gate.resolve_scope(self.target, subsection_id="S01")
            gate.run_scoped_compile(self.config, self.target, self.repo, scope_obj, None, "book", verify_single_include=True)
            gate.run_scoped_compile(self.config, self.target, self.repo, scope_obj, None, "book", verify_single_include=False)
        self.assertIn("--verify-single-include", seen_argv[0])
        self.assertNotIn("--verify-single-include", seen_argv[1])

        # 4. Intra-repo symlink retargeting is caught by verify_book_dependencies even when original target is unchanged.
        style_a = self.repo / "style_a.typ"
        style_b = self.repo / "style_b.typ"
        style_alias = self.repo / "style_alias.typ"
        style_a.write_text("#let sty = [A]\n")
        style_b.write_text("#let sty = [B]\n")
        style_alias.symlink_to(style_a)
        symlink_deps = {
            "main.typ": main_sha,
            "style_a.typ": digest(style_a.read_bytes()),
            "style_alias.typ": "symlink->style_a.typ",
        }
        bundle.verify_book_dependencies({"repo": str(self.repo), "target": str(self.target)}, True, symlink_deps)
        style_alias.unlink()
        style_alias.symlink_to(style_b)
        with self.assertRaisesRegex(ValueError, "Book dependency changed: style_alias.typ"):
            bundle.verify_book_dependencies({"repo": str(self.repo), "target": str(self.target)}, True, symlink_deps)

        # 5. PostPublishSyncError on withdraw rename during rollback still restores original target (never leaves target empty).
        from math_runner._publish import PostPublishSyncError
        self.target.write_bytes(self.orig)
        (self.repo / "main.typ").unlink()
        with patch.object(render, "compile_pair", side_effect=synthetic_preview), \
             patch.object(gate, "run_gate", side_effect=RuntimeError("forced gate failure")):
            rb_state = self.path.parent
            planned_rb = bundle.create(self.config, self.target, None, self.repo, SCOPE, SPEC, [], False, rb_state / "rb-plan")
            form_rb = decode(read(rb_state / "rb-plan" / "review-template.json"))
            for check in form_rb["checks"].values():
                check.update(note="Rollback fixture", results=dict.fromkeys(bundle.CHECKS, True))
            rb_review = rb_state / "rb-review.json"
            rb_review.write_bytes(_bytes(form_rb))
            rb_dec_path = rb_state / "rb-decision.json"
            dec_rb = bundle.decide(self.config, rb_state / "rb-plan", planned_rb["plan_sha256"], rb_review, "bridge", "ok", rb_dec_path)

            orig_move = transaction.PublicationPaths.move
            injected = {"done": False}

            def fail_fsync_on_withdraw(p_self, src, dest):
                orig_move(p_self, src, dest)
                if dest.name == "withdrawn.typ" and not injected["done"]:
                    injected["done"] = True
                    raise PostPublishSyncError("simulated post-withdraw dir fsync failure")

            with patch.object(transaction.PublicationPaths, "move", fail_fsync_on_withdraw), self.connect() as conn:
                self.sc = SCOPE
                self.decision = rb_dec_path
                self.pin = dec_rb["decision_sha256"]
                run = self.start(conn, name="withdraw-fsync-rollback")
                self.assertEqual(run["state"], "BLOCKED")
                self.assertTrue(injected["done"])
                loaded = store.load_run(conn, run["run_id"])
                self.assertEqual(loaded["context"]["personalization"]["rollback"], "restored")
                self.assertEqual(read(self.target), self.orig)


class PDFGeometry(unittest.TestCase):
    """Layout evidence never supplies a reader label."""

    @staticmethod
    def xml(*pages):
        chunks = ["<doc>"]
        for page in pages:
            chunks.append('<page width="400" height="400">')
            for text, start, y in page:
                chunks.append("<line>")
                for i, glyph in enumerate(text.split()):
                    x = start + i * 10
                    chunks.append(f'<word xMin="{x}" xMax="{x+8}" yMin="{y}" yMax="{y+8}">{glyph}</word>')
                chunks.append("</line>")
            chunks.append("</page>")
        return "".join(chunks + ["</doc>"]).encode()

    def measure(self, xml, op="original"):
        from math_runner.personalize import geometry
        with patch.object(geometry, "run_bounded", return_value=xml):
            return geometry.locate(b"pdf", "F = -U'", "v = -mu U'", op)

    def test_measures_equation_anchor_and_width(self):
        first, last = ("𝐹 = −𝑈 ′", 32, 10), ("𝑣 = −𝜇𝑈 ′", 32, 82)
        m = self.measure(self.xml([first, last]))
        self.assertAlmostEqual(m["equals_gap_mm"], 25.4)
        self.assertEqual(m["display_width_mm"], round(38 * 25.4 / 72, 3))
        split = self.measure(self.xml([first], [last]))
        self.assertIsNone(split["equals_gap_mm"])
        self.assertEqual((split["first_page"], split["target_page"]), (1, 2))

    def test_adjacent_copy_is_measured_and_must_be_collinear(self):
        first, last = ("F = −𝑈 ′", 32, 10), ("v = −μ𝑈 ′", 32, 82)
        side = "(𝐹 = −𝑈 ′ )"
        joined = self.measure(self.xml([first, (last[0]+" "+side, 32, 82)]), "recall")
        apart = self.measure(self.xml([first, last, (side, 72, 82)]), "recall")
        self.assertEqual(apart, joined)
        self.assertEqual(apart["reference"], "adjacent_copy")
        self.assertEqual(apart["equals_gap_mm"], round(40 * 25.4 / 72, 3))
        self.assertGreater(apart["display_width_mm"], self.measure(self.xml([first, last]))["display_width_mm"])
        self.assertIsNone(self.measure(self.xml([first, last, (side, 72, 110)]), "recall"))
        self.assertIsNone(self.measure(self.xml([first, last], [(side, 72, 82)]), "recall"))

    def test_inspect_pdf_rejects_invalid_page_and_word_geometry(self):
        pages = [
            '<page width="inf" height="100"><word xMin="0" xMax="1" yMin="0" yMax="1">A</word></page>',
            '<page width="0" height="100"><word xMin="0" xMax="1" yMin="0" yMax="1">A</word></page>',
            '<page width="100" height="-1"><word xMin="0" xMax="1" yMin="0" yMax="1">A</word></page>',
            '<page width="100" height="100"><word xMin="20" xMax="10" yMin="0" yMax="1">A</word></page>',
            '<page width="100" height="100"><word xMin="nan" xMax="10" yMin="0" yMax="1">A</word></page>',
        ]
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.pdf"
            path.write_bytes(b"%PDF-1.4\n")
            for page in pages:
                xml = ("<doc>" + page + "</doc>").encode()
                def fake(cmd, *_a, **_kw):
                    if cmd[0] == "pdftotext":
                        return xml
                    return b"P5 1 1 255 0 " if "-gray" in cmd else b"P6 1 1 255 0 0 0 0 0 0 "
                with self.subTest(page=page), patch.object(render, "run_bounded", side_effect=fake):
                    with self.assertRaises(ValueError):
                        render.inspect_pdf(path.read_bytes())

    def test_poppler_reads_same_pdf_over_stdin_for_every_batch(self):
        pdf = b"%PDF-1.4\n"
        page = '<page width="100" height="100"><word xMin="0" xMax="1" yMin="0" yMax="1">A</word></page>'
        xml = ("<doc>" + page * 13 + "</doc>").encode()
        with patch.object(render, "run_bounded", side_effect=[
                xml,
                b"P6 rgb-batch",
                b"P6 rgb-page"]) as command:
            self.assertEqual(render.inspect_pdf(pdf)["pages"], 13)
        self.assertEqual([call.args[0] for call in command.call_args_list], [
            ("pdftotext", "-bbox", "-", "-"),
            ("pdftoppm", "-scale-to", "480", "-f", "1", "-l", "12", "-"),
            ("pdftoppm", "-scale-to", "480", "-f", "13", "-l", "13", "-"),
        ])
        self.assertTrue(all(call.args[1] == pdf for call in command.call_args_list))

    def test_poppler_rejects_oversized_text_and_raster(self):
        pdf = b"%PDF-1.4\n"
        xml = self.xml([("A", 32, 10)])
        for oversized, outputs in (
                ("text", (xml + b" " * (32 << 20), b"P6 rgb-page")),
                ("raster", (xml, b"P6" + b"x" * (480 * 480 * 3 + 128)))):
            it = iter(outputs)
            def bounded_fake(_cmd, _data, message, *, limit=None, **_kw):
                raw = next(it)
                if limit is not None and len(raw) > limit:
                    raise ValueError(message)
                return raw
            with self.subTest(oversized=oversized), patch.object(render, "run_bounded", side_effect=bounded_fake):
                with self.assertRaises(ValueError):
                    render.inspect_pdf(pdf)

    def test_layout_rejects_inverted_word_boxes_before_comparing_equations(self):
        xml = self.xml([("F = −𝑈 ′", 32, 10), ("v = −μ𝑈 ′", 32, 82)])
        self.assertIsNotNone(self.measure(xml))
        for good, bad in ((b'xMax="40"', b'xMax="10"'), (b'yMax="90"', b'yMax="72"')):
            with self.subTest(box=bad):
                self.assertIsNone(self.measure(xml.replace(good, bad)))

    def test_standalone_preview_keeps_content_before_the_first_heading(self):
        raw = b"Introductory formula $ P = 4 $.\n#pagebreak()\n\n= Title\n\n$ A = a_n b $\n"
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg = MathRunnerConfig.from_env(state_dir=root, db_path=root/"db")
            reports, outputs = render.compile_pair(cfg, {}, raw, False, root)
        self.assertEqual(set(outputs), set(render.THEMES))
        self.assertTrue(render.distinct(reports))
        self.assertEqual({r["visual"]["pages"] for r in reports.values()}, {2})

    def test_color_only_pdf_change_changes_visual_digest(self):
        typst = shutil.which("typst") or "typst"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            records = []
            for name, color in (("blue", "#0000ff"), ("slate", "#002050")):
                source, pdf = root / (name + ".typ"), root / (name + ".pdf")
                source.write_text(f'#set text(fill: rgb("{color}"))\n= Title\n\n$ A = a_n b $\n')
                subprocess.run([typst, "compile", "--creation-timestamp", "1735689600",
                                str(source), str(pdf)], check=True, capture_output=True)
                records.append(render.inspect_pdf(read(pdf)))
        self.assertEqual(records[0]["text_sha256"], records[1]["text_sha256"])
        self.assertNotEqual(records[0]["raster_sha256"], records[1]["raster_sha256"])

    def test_unknown_or_repeated_text_has_no_distance(self):
        first, last = ("F = −𝑈 ′", 32, 10), ("𝑣 = −𝜇𝑈 ′", 32, 82)
        for rows in ([first], [first, first, last], [first, last, last],
                     [first, ("v=−μU′", 32, 82)], [first, ("M = μU′", 32, 82)],
                     [first, (last[0], 90, 10)], [first, ("v = −μU′ Q", 32, 82)]):
            self.assertIsNone(self.measure(self.xml(rows)))
        self.assertIsNone(self.measure(b"not XML"))


class EvidenceBoundary(unittest.TestCase):
    def test_not_seen_partial_and_complete_have_different_roles(self):
        row = dict(id="one", operation="bridge", distance=.25, load=.33, extra=.10, seconds=30)
        action = model.prepare(row)
        examples = [
            ("unseen", 0, {"mental": "low", "visual": "low"}),
            ("partial", 1, {"mental": None, "visual": "high"}),
            ("complete", 2, {"mental": "low", "visual": "some"}),
        ]
        history = [dict(family=k, action="one", events_sha256=digest(k),
                        axes_used=used, effort=effort) for k, used, effort in examples]
        plan = {"spec": {"entries": [{"article": {"family": k}} for k, _, _ in examples]}}
        ctx = (None, plan, {})
        groups = {k: [action] for k, _, _ in examples}
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root/"experiment"/"state"/"final.json"
            with patch.object(storage, "VALIDATION", root), \
                 patch.object(scores.trials, "replay", return_value=(ctx, {"state": {"history": history}})), \
                 patch.object(scores.trials, "groups", return_value=groups), \
                 patch.object(scores.local, "validate_pool") as validate:
                posterior, info = scores.transport([[path, "pin"]], "unrelated")
                validate.assert_called_once()
                self.assertEqual(len(validate.call_args.args[0]["entries"]), 3)
        expected = model.update(model.update(model.PRIOR, action, examples[1][2]), action, examples[2][2])
        self.assertEqual(expected, posterior)
        self.assertEqual(info["burden_quarters"], {"bridge": 1})
        self.assertEqual(info["support"], {"bridge": 1})
        self.assertEqual([info[k] for k in ("excluded", "partial", "complete")], [1, 1, 1])
        self.assertFalse(info["implicit_labels"])

    def test_factor_witness_with_repeated_interleaved_atoms_and_signs(self):
        # Independent numeric evaluation on a small multiplicatively independent vocabulary.
        from itertools import product
        from math import prod
        atoms = {"U'": 2, "k_0": 3, "n^2": 5}
        def value(expression, env):
            sign = -1 if expression.startswith("-") else 1
            return sign * prod(env[k] for k in expression.lstrip("-").split())
        for n in (1, 2, 3):
            for rhs, extra, signs in product(product(atoms, repeat=n), atoms, product((1, -1), repeat=3)):
                left, first, last = signs
                l = "-A" if left < 0 else "A"
                r = ("-" if first < 0 else "") + " ".join(rhs)
                fact = l + " = " + r
                for i in range(n+1):
                    final = ("-" if last < 0 else "") + " ".join((*rhs[:i], extra, *rhs[i:]))
                    term, witness = source._bridge(fact, "C = " + final)
                    env = dict(atoms, A=left * value(r, atoms))
                    self.assertEqual(value(term, env), value(final, env))
                    self.assertEqual(value(witness["factor"], env) * value(l, env), value(term, env))
                if n >= 2:
                    with self.assertRaises(ValueError):
                        source._bridge(fact, "C = " + " ".join(rhs[:-1]))
