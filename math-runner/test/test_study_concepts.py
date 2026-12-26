"""Source-level, numerical and command-boundary tests. All documents are synthetic."""
from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import math
import subprocess
import sys
import unittest

from types import SimpleNamespace
from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study import corpus, concepts, direct
from math_runner.study.concepts import evidence
from math_runner.study.concepts.evidence import AXES, Case, catalogue, lexical, observe
from math_runner.study.corpus.syntax import INDEXES
from math_runner.study.files import decode, digest, read
from math_runner.study.learning.examples import MASK, Origin, Record, View, word

try:
    import numpy as np
except ImportError:
    np = None
else:
    from math_runner.study.concepts import assess, bottleneck as bn, encoder, review, study

NEEDS_NUMPY = unittest.skipIf(np is None, "Graph studies require optional NumPy")


def tokenize(text):
    return tuple(word(x) for x in text.split())


def example(i=0, topic="a", *, first=(1, 0), second=(0, 1), target=0, query="x y"):
    v = View("annotation", tokenize(query), (tokenize("x y"), tokenize("y z")))
    o = Origin("demo", topic, topic, str(i), "group"+str(i), "content"+str(i))
    r = Record(v, (target,), o, "ref"+str(i), (("source_nearest", (-1., -3.)),))
    detail = {"candidates": [{"missing": {"C21": "no_ink"}} for _ in v.options]}
    return Case(r, tuple((x, y, 1, 1, 0, None) for x, y in zip(first, second)), detail)


def fixture():
    return [example(i, f"t{i//2}", second=((1, 0) if i%2 == 0 else (0, 1)),
                    target=(0 if i != 5 else 1), query="x y" if i%2 else "x")
            for i in range(6)]


def node(i, j, name="unit"):
    return {"id": name, "span": {"start": i, "end": j, "sha256": digest(name)}}


def get(p):
    return decode(read(p, 128 << 20))


def cli(*args, code=0):
    log = StringIO()
    with redirect_stdout(log):
        rc = main(["study", *map(str, args), "--json"])
    if rc != code:
        raise AssertionError((rc, log.getvalue()[:500]))
    return json.loads(log.getvalue())


class Measurements(unittest.TestCase):
    def test_old_commands_have_no_new_dependency(self):
        code = ("import sys;sys.path.insert(0,'src');from math_runner.cli import main;"
                "main(['study','design']);assert 'numpy' not in sys.modules")
        p = subprocess.run([sys.executable, "-BS", "-c", code], capture_output=True,
                           cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(p.returncode, 0, p.stderr[:300])
        self.assertIn(b"designed", p.stdout)

    def test_partial_catalogue_records_all_missing_reasons(self):
        cards = catalogue()
        self.assertEqual(set(cards), {f"C{i}" for i in range(1, 22)})
        self.assertEqual({k for k, v in cards.items() if v["proxy"]}, set(AXES))
        self.assertTrue(all(x["requires"] for x in cards.values() if x["kind"] == "unmeasured"))
        self.assertEqual(cards["C11"]["requires"], "recorded_reader_path")
        self.assertEqual(cards["C17"]["kind"], "unmeasured")
        self.assertTrue(all(c["status"] == "unknown" for c in evidence._roles(node(1, 2), []).values()))

    def test_repetition_mask_competitors_and_permutation(self):
        v = example().view
        x = lexical(v)
        self.assertEqual(x[0], {"C4": [[0, 0]], "C10": [[1, 1]], "C15": [[[0, 1], [0, 1]]]})
        self.assertEqual(x[1]["C4"], [])
        self.assertEqual(lexical(replace(v, options=v.options[::-1])), x[::-1])
        broken = replace(v, query=(word("x"), MASK, word("y")))
        self.assertEqual(lexical(broken)[0]["C15"], [])
        self.assertFalse(any(lexical(replace(v, query=tokenize("_ - and")))[0].values()))

    def test_overlaps_are_unknown_and_color_not_interpreted_as_pixels(self):
        view = example().view
        a, b = node(0, 4), node(3, 8)
        tags, audit = observe(view, node(2, 5), [a, b], [1, 3, 7], [None, node(1, 2)])
        self.assertTrue(all(y[1] is None and y[3] is None and y[5] is None for y in tags))
        self.assertEqual(set(audit[0]["missing"]), {"C9", "C12", "C21"})
        styles = [node(7, 9, "red"), node(17, 21, "green")]
        labs, details = observe(view, node(12, 14), [a, node(7, 8)], [1, 5, 7, 9], styles)
        self.assertEqual([z[1] for z in labs], [0, 1])
        self.assertEqual([z[3] for z in labs], [1, 1])
        self.assertEqual([z[5] for z in labs], [1, 1])
        self.assertEqual(details[0]["gap"], 3)
        ref, _ = observe(replace(view, task="reference"), node(12, 14), [a, b], [], styles)
        self.assertEqual([z[5] for z in ref], [None, None])

    def test_invalid_label_and_option_counts(self):
        with self.assertRaises(ValueError):
            replace(example(), labels=((0,)*len(AXES),))
        with self.assertRaises(ValueError):
            replace(example(), labels=((.51,)*len(AXES),)*2)
        with self.assertRaises(ValueError):
            observe(example().view, node(0, 2), [node(3, 4)], [], [None])


@NEEDS_NUMPY
class Models(unittest.TestCase):
    def test_missing_does_not_give_an_opponent_an_advantage(self):
        labels = [list(row) for row in example().labels]
        labels[0][0] = None
        self.assertEqual(bn.predict(labels, {"coefficients": {"C4": 20}})["probabilities"], [.5, .5])
        with self.assertRaises(ValueError):
            bn.predict([[.04]*6, [.62]*6], {"coefficients": {"C9": 1}})
        with self.assertRaises(ValueError):
            bn.predict(labels, {"coefficients": {"unobserved": 1}})
        with self.assertRaises(ValueError):
            bn.predict(labels, {"coefficients": {"C9": float("nan")}})

    def test_grouping_fixed_mass_and_invariance_to_copies(self):
        cases = [example(i, "big" if i < 4 else "small") for i in range(5)]
        w = bn.weights(cases)
        self.assertAlmostEqual(sum(w), 1)
        self.assertAlmostEqual(w[-1], 1/3)
        many = cases + [cases[-1]]*20
        self.assertAlmostEqual(bn.weights(many, "sqrt")[0], w[0])
        self.assertAlmostEqual(bn.weights(many, "display")[0], .2)
        self.assertAlmostEqual(bn.concentration(many)["topic"]["topic_mass"]["big"], .5)
        self.assertAlmostEqual(bn.concentration(many)["question"]["topic_mass"]["small"], 21/25)
        self.assertAlmostEqual(bn.fit(cases, ["C4"])["coefficients"]["C4"],
                               bn.fit(many, ["C4"])["coefficients"]["C4"])
        with self.assertRaises(ValueError):
            bn.weights(cases, "other")

    def test_identification_requires_independence_after_each_topic_deletion(self):
        rows = fixture()
        d = bn.design(rows)
        self.assertEqual(d["active"]["names"], ["C4", "C9"])
        self.assertEqual(d["all"]["nullity"], 4)
        self.assertTrue(all(r["active_rank"] == 2 for r in d["drop_topic"].values()))
        dependent = [example(i, f"t{i//2}") for i in range(6)]
        self.assertEqual(bn.design(dependent)["active"]["names"], ["C4"])
        weak = [example(i, f"t{i//2}", second=(int(i == 5), 0)) for i in range(6)]
        self.assertEqual(bn.design(weak)["columns"]["C9"]["excluded_from_ranker"], "only_one_topic")
        self.assertFalse(bn.design([example()])["active"]["names"])
        self.assertEqual(bn.fit(rows, [])["coefficients"], {})

    def test_resolution_of_actual_predictions_handles_missing_or_folded_axes(self):
        labels = [example().labels, example(first=(1, 1)).labels]
        a = bn.resolution(labels, ["C4"])
        self.assertEqual(a["indistinguishable"], 1)
        self.assertEqual(a["any_collision"], 1)
        self.assertEqual(a["varying_questions"], {"C4": 1})
        self.assertEqual(a["spectrum"]["rank"], 1)
        b = bn.resolution(labels, ["C4", "C9"])
        self.assertEqual(b["indistinguishable"], 0)
        self.assertEqual(b["spectrum"]["rank"], 2)
        self.assertEqual(bn.resolution(labels, [])["indistinguishable"], 2)
        self.assertEqual(bn.resolution(labels, ["C21"])["spectrum"]["rank"], 0)

    def test_change_has_exact_log_odds_effect_and_is_local(self):
        c = example()
        r = {"coefficients": {"C4": 1.2, "C9": -.5}}
        v = bn.change(c.labels, r, "C4", {0: 0})
        def odds(p):
            a, b = p["probabilities"]
            return math.log(a/b)
        self.assertAlmostEqual(odds(v["after"])-odds(v["before"]), -1.2)
        self.assertEqual(v["before"]["contributions"]["C9"], v["after"]["contributions"]["C9"])
        self.assertAlmostEqual(sum(v["probability_delta"]), 0)
        self.assertEqual(bn.change(c.labels, r, "C21", {1: 0})["before"], v["before"])
        self.assertEqual(bn.change(c.labels, r, "C21", {1: 0})["after"], v["before"])
        for changes in ({-1: 0}, {0: 2}, {10: 1}, {1: True}):
            with self.assertRaises(ValueError):
                bn.change(c.labels, r, "C4", changes)

    def test_prior_shrinkage_and_swap(self):
        rows = fixture()
        a = bn.fit(rows, ["C4"], prior=.5)
        b = bn.fit(rows, ["C4"], prior=2.)
        self.assertGreater(b["coefficients"]["C4"], a["coefficients"]["C4"])
        left = bn.predict(rows[0].labels, a)["probabilities"]
        right = bn.predict(rows[0].labels[::-1], a)["probabilities"]
        np.testing.assert_allclose(left, right[::-1])

    def test_choice_optimizer_residual(self):
        x = [np.array([[1., -1.], [0., 0.]]), np.array([[0., 1.], [1., 1.], [-1., 1.]])]
        point = bn._choice_fit(x, [0, 2], [1., 3.], .8)
        gradient = sum(w*(bn._softmax(a@point)@a-a[j]) for a, j, w in zip(x, [0, 2], [1., 3.]))
        np.testing.assert_allclose(gradient + point/.8**2, 0, atol=1.e-8)

    def test_concept_supervision_invariant_to_slot_or_privileged_controls(self):
        original = fixture()
        altered = [replace(c, record=replace(c.record, answer=(1-c.record.answer[0],),
                           controls=(("source_nearest", (2., -20.)),))) for c in original]
        p = {"states": []}
        batch = encoder.features([c.view for c in original], p)
        a = encoder.fit(original, batch, "sqrt", graph=False)
        b = encoder.fit(altered, batch, "sqrt", graph=False)
        self.assertEqual(a, b)
        self.assertNotEqual(bn.fit(original, ["C4"]), bn.fit(altered, ["C4"]))
        self.assertNotIn("C21", bn.design(original)["active"]["names"])
        self.assertFalse(a["heads"]["C12"]["shared"]["probes"])
        with self.assertRaises(ValueError):
            encoder.features([original[0]], p)

    def test_concept_predictions_permute_and_missing_heads_abstain(self):
        cases = fixture()
        pre = {"states": [{"params": encoder.network.dump(encoder.network.initialize(19))}]}
        batch = encoder.features([c.view for c in cases], pre)
        fit = encoder.fit(cases, batch, "sqrt")
        v = cases[0].view
        views = [v, replace(v, options=v.options[::-1])]
        a, b = encoder.predict(views, encoder.features(views, pre), fit)
        self.assertEqual(a["bits"], b["bits"][::-1])
        np.testing.assert_allclose(a["uncertainty"]["C4"]["probabilities"],
                                   b["uncertainty"]["C4"]["probabilities"][::-1])
        self.assertIsNone(a["bits"][0][-1])
        self.assertIsNone(a["uncertainty"]["C21"]["probabilities"])
        self.assertEqual(a["uncertainty"]["C21"]["reason"], "no_training_observation_for_task")

    def test_pretext_never_trains_on_links(self):
        cases = fixture()
        pre = replace(cases[0].record, view=replace(cases[0].view, task="symbol"))
        items = [c.record for c in cases]
        self.assertEqual(encoder.pretrain([pre, *items], (5,)), encoder.pretrain([pre], (5,)))
        with self.assertRaises(ValueError):
            encoder.pretrain(items, (5,))

    def test_corrected_concepts_do_not_see_the_true_answer(self):
        a = example()
        b = replace(a, record=replace(a.record, answer=(1,)))
        guessed = {"bits": [list(v) for v in a.labels], "uncertainty": {}}
        guessed["bits"][0][0] = 0
        heads = {"annotation": {"sqrt": {"coefficients": {"C4": 2.}}}}
        inputs = {k: [guessed]*2 for k in ("sqrt", "local", "plain")}
        p, q = assess.trace([a, b], inputs, heads)
        self.assertEqual(p["estimates"], q["estimates"])
        self.assertEqual(p["scores"]["sqrt"]["top1"], .5)
        self.assertEqual(p["scores"]["correct_C4"]["top1"], 1.)
        self.assertEqual(q["scores"]["correct_C4"]["top1"], 0.)
        self.assertEqual(p["estimates"]["sqrt"], p["estimates"]["correct_C10"])

    def test_zero_minority_support_not_perfect_and_topic_macro(self):
        rows = [{"equation": "same", "topic": "big", "observed": [[1]],
                 "concept_uncertainty": {"C4": {"probabilities": [.7], "min": [.2], "max": [.9]}}}]*20
        result = assess._concept_summary(rows, 0)
        self.assertEqual(result["topic"]["error"], 0)
        self.assertEqual(result["topic"]["threshold_crossed"], 1)
        self.assertIsNone(result["candidate_balanced_accuracy"])
        other = {**rows[0], "observed": [[0]], "topic": "small", "equation": "other"}
        result = assess._concept_summary([*rows, other], 0)
        self.assertAlmostEqual(result["topic"]["error"], .5)
        self.assertAlmostEqual(result["question"]["error"], 1/21)
        self.assertAlmostEqual(result["candidate_balanced_accuracy"], .5)

    def test_interventions_are_explicit_and_conserve_mass(self):
        bits = example().labels
        ranker = {"coefficients": {"C4": .6}}
        row = {"case": "X", "task": "annotation", "ranker": ranker, "observed": bits,
               "concepts": bits, "candidate_order": "bound", "input": "signature", "evidence": {},
               "estimates": {"sqrt": bn.predict(bits, ranker)["probabilities"]}}
        report, model = {"trace": [row]}, {"rankers": {"annotation": {"sqrt": ranker}}}
        a = review.edit(report, model, "X", "C4", "0,1")
        self.assertEqual(a["basis"], "counterfactual")
        self.assertAlmostEqual(sum(a["probability_delta"]), 0)
        self.assertEqual(a["changed_cells"], 2)
        self.assertEqual(review.edit(report, model, "X", "C4")["changed_cells"], 0)
        for key, axis, values in [("Y", "C4", None), ("X", "C11", "0,1"), ("X", "C21", None),
                                  ("X", "C4", "9,9"), ("X", "C4", "1"), ("X", "C4", "-,-")]:
            with self.assertRaises(ValueError):
                review.edit(report, model, key, axis, values)
        with self.assertRaises(ValueError):
            review.edit(report, model, "X", "C4", "0,1", reviewed=True)
        self.assertEqual(row["concepts"], bits)

    def test_private_answer_key_cannot_be_pasted_as_probe(self):
        model = {"rankers": {"annotation": {}}}
        sample = {"id": "one", "task": "annotation", "query": ["a"], "options": [["a"], ["b"]]}
        for change in ({"target_slot": 1}, {"tag": "literal"}, {"options": [["a"], ["a"]]},
                       {"query": []}, {"id": "path/x"}, {"query": [""]}):
            with self.assertRaises(ValueError):
                review.probe({"questions": [{**sample, **change}]}, model)


@NEEDS_NUMPY
class CommandBoundary(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.state = base/"validation/lab/state"
        self.root = base/"notes"
        self.ds, self.run = self.state/"dataset", self.state/"model"
        self.args = ["--root", self.root, "--dataset", self.ds, "--run", self.run]
        template = """#local-scope-annotations(m => [
  $ mark(S, tag: #(m.tag)("one")) + mark(T, tag: #(m.tag)("two"))
      #annot((m.tag)("two"))[term $T$]
      #annot((m.tag)("one"))[item $S$] $
])
$ (S + W)^2 = S + W $
$ S /(W + T) + W = 0 $
"""
        for i, (_, project, index, _) in enumerate(INDEXES):
            idx = self.root/project/index
            idx.parent.mkdir(parents=True, exist_ok=True)
            idx.write_text(''.join(f'#include "{i}.{j}.typ"\n' for j in (1, 2)))
            for j in (1, 2):
                chars = "abcdefghijklmnopqrstuvwxyz"[(i*2+j-1)*3:][:3]
                idx.with_name(f"{i}.{j}.typ").write_text(template.translate(str.maketrans("STW", chars)))
        patched = patch.object(corpus, "VALIDATION", base/"validation")
        patched.start()
        self.addCleanup(patched.stop)
        cli("corpus-build", "--root", self.root, "--dataset", self.ds)

    def test_separate_fit_frozen_test_probe_edit_and_fail_closed_paths(self):
        with patch.object(study.data, "fold", wraps=study.data.fold) as track:
            summary = cli("concept-fit", *self.args, "--replay")
        self.assertEqual([c.args[-1] for c in track.call_args_list], ["train", "validation"]*2)
        self.assertTrue(summary["independent_replay"])
        self.assertFalse(summary["test_scored"])
        self.assertFalse(summary["gate_changed"])
        self.assertEqual(summary["call_count"], 0)
        cli("concept-fit", *self.args, code=2)
        expected = ["--expect-run-sha256", summary["run_sha256"]]
        original = get(self.run/"checkpoint.json")
        training = get(self.run/"training.json")
        self.assertNotIn("pde3", training["collections"])
        self.assertEqual(len(training["observations"]), training["eligible"])
        self.assertTrue(all("target" not in r and r["evidence"]["site"]["node"]
                            for r in training["observations"]))
        self.assertTrue(all(p.stat().st_mode & 0o077 == 0 for p in self.run.iterdir()))
        out = self.state/"test.json"
        with patch.object(encoder, "fit", side_effect=AssertionError("refit")), \
                patch.object(encoder, "pretrain", side_effect=AssertionError("pretrain")), \
                patch.object(study.data, "fold", wraps=study.data.fold) as track:
            cli("concept-test", *self.args, *expected, "--output", out)
            self.assertEqual([call.args[-1] for call in track.call_args_list], ["test"])
            held = get(out)
            self.assertFalse(held["prospective"])
            self.assertEqual(held["training_updates"], 0)
            self.assertEqual(set(held["collections"]), {"pde3"})
            self.assertGreater(held["scored"], 0)
            self.assertIn("cases_sha256", held)
            self.assertEqual(held["fingerprint"], digest({k: v for k, v in held.items() if k != "fingerprint"}))
            self.assertEqual(held["format"], direct.TEST)
            self.assertEqual(held["resolution_sha256"],
                             digest(Path(direct.__file__).read_bytes()))
            direct_out = self.state/"concepts-direct-test.json"
            concepts.command(SimpleNamespace(
                study_command="concept-test", run=self.run, output=direct_out,
                expect_run_sha256=summary["run_sha256"], root=self.root, dataset=self.ds,
                lineage=None, renderings=None, as_json=True), MathRunnerConfig.from_env())
            direct_record = get(direct_out)
            self.assertEqual(direct_record["format"], direct.TEST)
            self.assertEqual(direct_record["resolution_sha256"],
                             digest(Path(direct.__file__).read_bytes()))
            changed = self.state/"held-edit.json"
            cli("concept-edit", "--run", self.run, *expected, "--report", out,
                "--expect-report-sha256", held["fingerprint"], "--case", held["trace"][0]["case"],
                "--concept", "C4", "--observed", "--output", changed)
            self.assertEqual(get(changed)["report_sha256"], held["fingerprint"])
            cli("concept-test", *self.args, *expected, "--output", out, code=2)
            cli("concept-test", *self.args, *expected, code=2)
            sample = self.state/"input.json"
            sample.write_text(json.dumps({"questions": [{"id": "A", "task": "annotation",
                                    "query": ["x", "y"], "options": [["x", "y"], ["z"]]}]}))
            trial = self.state/"probe.json"
            probed = cli("concept-probe", "--input", sample, "--run", self.run, *expected, "--output", trial)
            self.assertNotIn("trace", probed)
            self.assertNotIn("target", get(trial)["trace"][0])
            args = ["concept-edit", "--run", self.run, *expected, "--report", trial,
                    "--expect-report-sha256", probed["fingerprint"], "--case", "A", "--concept", "C4"]
            source = self.state/"change.json"
            observed = cli(*args, "--observed", "--output", source)
            self.assertEqual(observed["basis"], "recorded_measurement")
            cli(*args, "--values", "1,-", "--reviewed", "--note", "seen x",
                "--output", self.state/"manual.json")
            self.assertEqual(get(self.state/"manual.json")["basis"], "reported_review")
            trial.write_bytes(trial.read_bytes().replace(b'"case":"A"', b'"case":"B"'))
            cli(*args, "--observed", "--output", self.state/"invalid.json", code=2)
        self.assertEqual(get(self.run/"checkpoint.json"), original)
        bad = self.state/"bad.json"
        cli("concept-probe", "--input", sample, "--run", self.run,
            "--expect-run-sha256", "f"*64, "--output", bad, code=2)
        (self.run/"validation.json").write_bytes(b"{}")
        cli("concept-probe", "--input", sample, "--run", self.run, *expected, "--output", bad, code=2)
        self.assertFalse(bad.exists())

    def test_fresh_fit_can_be_reproduced_without_test_or_positional_metadata(self):
        result = cli("concept-fit", *self.args)
        stamp = result["run_sha256"]
        files = concepts.restore(self.run, stamp)
        sample = {"id": "opaque", "task": "annotation", "query": ["D", "x"],
                  "options": [["x"], ["y"], ["D", "z"]]}
        other = {**sample, "id": "random", "options": sample["options"][::-1]}
        with patch.object(study.data, "fold", side_effect=AssertionError("source access")):
            a, b = review.probe({"questions": [sample, other]}, files["checkpoint.json"])["trace"]
        self.assertNotIn("target", a)
        self.assertEqual(a["input"], b["input"])
        self.assertNotEqual(a["candidate_order"], b["candidate_order"])
        self.assertEqual(a["observed"], b["observed"][::-1])
        self.assertTrue(all(row[1] is None and row[3] is None and row[5] is None for row in a["observed"]))
        for key in ("sqrt", "lexical", "use_visible"):
            np.testing.assert_allclose(a["estimates"][key], b["estimates"][key][::-1])
        self.assertEqual(bn.predict(a["observed"], a["ranker"])["probabilities"], a["estimates"]["lexical"])

    def test_no_public_destinations_or_link_traversal(self):
        cli("concept-fit", *self.args[:-1], self.root/"outside", code=2)
        cli("concept-fit", *self.args, "--output", self.state/"wrong", code=2)
        self.run.symlink_to(self.root)
        cli("concept-fit", *self.args, code=2)
        self.assertFalse((self.root/"index.json").exists())
