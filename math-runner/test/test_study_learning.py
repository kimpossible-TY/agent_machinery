"""Synthetic graph tasks only. No personal data, external model, or manuscript build."""
from collections import defaultdict
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study import corpus, learning
from math_runner.study.corpus.graph import Graph as Evidence
from math_runner.study.corpus.syntax import INDEXES, Tree
from math_runner.study.files import digest, decode, read
from math_runner.study.learning import data
from math_runner.study.learning.examples import (MASK, Origin, View, Record, Hole, Pool, concentration,
                                                 prepare, reserve, vocabulary, weights, word)

try:
    import numpy as np
except ImportError:
    np = None
else:
    from math_runner.study.learning import network, graph, scores, study, trainer

SYNTAX = Path(MathRunnerConfig.from_env().typst_lint_bin).resolve().parent


def origin(eq="a", topic="main"):
    return Origin("set", topic, topic, eq, "cl_"+eq, "clean_"+eq)


def tokens(text):
    return tuple(map(word, text.split()))


def row(label=0, eq="a", topic="main"):
    v = View("annotation", tokens("first x"), (tokens("x"), tokens("y z")))
    return Record(v, (label,), origin(eq, topic), "note")


def scope():
    return Record(View("cancel", tokens("x y + y z"), rows=(0, 0, 0, 1, 1), align=(0, 0, 0, 1, 1),
                       expressions=((0, 2), (3, 5))), (1, 2, 0, 0, 0), origin(), "scope")


def color():
    return Record(View("color", tokens("x"), (tokens("x u"), tokens("v"), tokens("x y"))),
                  (1, 0, 1), origin(), "paint")


def load(path):
    return decode(read(path, 128 << 20))


def cli(*args, code=0):
    stream = StringIO()
    with redirect_stdout(stream):
        rc = main(["study", *map(str, args), "--json"])
    if rc != code:
        raise AssertionError((rc, stream.getvalue()[:400]))
    return json.loads(stream.getvalue())


class SamplePolicy(unittest.TestCase):
    def test_normal_commands_do_not_import_optional_library(self):
        root = Path(__file__).resolve().parents[1]
        cmd = ("import sys; sys.path.insert(0,'src'); from math_runner.cli import main; "
               "main(['study','design','--json']); assert 'numpy' not in sys.modules")
        proc = subprocess.run([sys.executable, "-BS", "-c", cmd], cwd=root, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr[:400])
        self.assertIn(b"designed", proc.stdout)

    def test_topic_display_query_balance(self):
        rows = [row()] * 16 + [row(1, "b")] + [row(0, "c", "rare"), color()]
        w = weights(rows)
        self.assertAlmostEqual(sum(w), 1)
        self.assertAlmostEqual(sum(w[:16]), 1/8)
        self.assertAlmostEqual(w[-3], 1/8)
        self.assertAlmostEqual(w[-2], 1/4)
        self.assertAlmostEqual(w[-1], 1/2)
        self.assertAlmostEqual(weights(rows, False)[-2], 1/36)
        self.assertAlmostEqual(weights(rows, "display")[-2], 1/6)
        with self.assertRaises(ValueError):
            weights(rows, "per-letter")
        stats = concentration(rows)["annotation"]
        self.assertEqual(stats["effective_topics_after"], 2)
        self.assertLess(stats["effective_topics_before"], 2)

    def test_duplicate_content_renamed_lineage_and_option_permutation(self):
        pool = Pool()
        pool.origins.append(origin())
        block = reserve(pool, [row()])
        hold = Pool()
        q = row(0, "b", "test")
        hold.records = [
            replace(q, view=replace(q.view, options=q.view.options[::-1]), answer=(1,)),
            replace(q, origin=replace(q.origin, content=origin().content)),
            replace(q, origin=replace(q.origin, lineage=origin().lineage)),
            replace(q, origin=replace(q.origin, cluster=origin().cluster)),
        ]
        rows, counts = prepare(hold, {}, block)
        self.assertEqual(rows, [])
        self.assertEqual(counts["annotation"]["omitted"], {"repeated_mask": 1, "repeated_source": 3})

    def test_oov_and_training_only_bank(self):
        pool, hold = Pool(), Pool()
        def hole(text):
            return Hole("symbol", (MASK, word("a")), tokens(text), origin(), "a")
        pool.holes = [hole("x"), hole("y"), hole("x")]
        hold.holes = [hole("never")]
        bank = vocabulary(pool)
        self.assertEqual(bank["symbol"], (tokens("x"), tokens("y")))
        rows, report = prepare(hold, bank)
        self.assertFalse(rows)
        self.assertEqual(report["symbol"]["omitted"], {"outside_training_bank": 1})
        self.assertNotIn(tokens("never"), bank["symbol"])

    def test_strip_tag_caption_color_and_evidence_never_features(self):
        def masked(source):
            obj = Evidence({"project": "test", "collection": "test", "topic": "x", "id": "a"},
                           Tree(source.encode(), SYNTAX)).extract(SYNTAX)
            eq = obj.displays[0]
            items = [n for n in obj.nodes.values() if n["equation"] == eq]
            bodies = {e["from"]: obj.nodes[e["to"]] for e in obj.edges if e["kind"] == "marks"}
            return data.strip(items, bodies)
        a = masked("$ mark(x, color: red, tag: <red1>) + y + underbrace(z, p) $")
        b = masked("$ mark(x, color: green, tag: <different>) + y + underbrace(z, q) $")
        self.assertEqual(a.tokens, tokens("x + y + z"))
        self.assertEqual((a.tokens, a.rows, a.align, a.expressions),
                         (b.tokens, b.rows, b.align, b.expressions))
        self.assertNotEqual(a.bounds, b.bounds)
        self.assertEqual(masked("$ cancelmark(x) + y $").tokens, masked("$ x + cancelmark(y) $").tokens)
        nested = masked("$ cancelmark(mark(x, tag: <answer>), stroke: red) + y $")
        self.assertEqual(nested.tokens, tokens("x + y"))

    def test_bio_mask_does_not_reveal_number_of_ranges(self):
        def extract(text):
            graph = Evidence({"project": "test", "collection": "test", "topic": "x", "id": "a"},
                             Tree(text.encode(), SYNTAX)).extract(SYNTAX)
            eq = graph.displays[0]
            unit = {"equation": eq, "duplicate_group": "g"}
            pool = Pool()
            data.extract(pool, graph.document(), [unit], {"topic": "t", "group": "g", "collection": "test"}, [], [])
            return next(r for r in pool.records if r.view.task == "cancel")
        a = extract("$ cancelmark(x y) + u v $")
        b = extract("$ cancelmark(x) y + cancelmark(u) v $")
        self.assertEqual(a.view, b.view)
        self.assertNotEqual(a.answer, b.answer)
        self.assertNotEqual(a.origin.equation, b.origin.equation)

    def test_color_is_a_target_never_a_feature_and_plain_terms_are_unknown(self):
        def sample(choice):
            text = f"$ mark(a, color: #red) + mark(b, color: #{choice}) + mark(c, color: #blue) + z $"
            obj = Evidence({"project": "test", "collection": "test", "topic": "x", "id": "a"},
                           Tree(text.encode(), SYNTAX)).extract(SYNTAX)
            pool = Pool()
            data.extract(pool, obj.document(), [{"equation": obj.displays[0], "duplicate_group": "g"}],
                         {"topic": "t", "group": "g", "collection": "test"}, [], [])
            return [r for r in pool.records if r.view.task == "color"]
        a, b = sample("red"), sample("blue")
        self.assertEqual([r.view for r in a], [r.view for r in b])
        self.assertEqual([r.answer for r in a], [(1, 0), (1, 0), (0, 0)])
        self.assertEqual([r.answer for r in b], [(0, 0), (0, 1), (0, 1)])
        self.assertTrue(all(tokens("z") not in r.view.options for r in a))

    def test_references_cannot_force_an_answer_into_the_pool(self):
        ids = "abcdef"
        names = [f"label-{i}" for i in ids]
        follows = dict(zip(names, ids))
        nodes = {k: {"span": {"start": j*10, "end": j*10+1}} for j, k in enumerate(ids)}
        nodes["ref"] = {"span": {"start": 45, "end": 46}, "paragraph": "there"}
        seq = {q: data.Clean(tokens(q), (0,), (0,), (), ((0, 1),), ()) for q in ids}
        def ask(target):
            refs = [{"node": "ref", "status": "specified", "cross_split": False, "target": target}]
            pool = Pool()
            data._references(pool, refs, {k: origin(k) for k in ids}, seq, nodes, follows, {})
            return pool
        self.assertEqual(ask("label-a").omitted["reference", "outside_previous_four"], 1)
        a, b = ask("label-b"), ask("label-c")
        self.assertEqual(a.records[0].view, b.records[0].view)
        self.assertEqual(a.records[0].answer, (3,))
        self.assertEqual(b.records[0].answer, (2,))
        self.assertEqual(a.records[0].view.options, tuple(tokens(k) for k in "edcb"))
        seen = reserve(Pool(), [])
        seen["content"] = [digest(tokens("d"))]
        rows, counts = prepare(a, {}, seen)
        self.assertEqual(rows, [])
        self.assertEqual(counts["reference"]["omitted"], {"repeated_reference_option": 1})

    def test_subgraph_hides_lexical_identity_but_preserves_order_and_type(self):
        seq = data.Clean(tokens("x y"), (0, 0), (0, 0), ((0, 2),), ((1, 2), (4, 5)),
                         ((0, 2, "MathAttach"),))
        shape = data.subtree(seq, 0, 2, set(seq.bounds))
        self.assertEqual(shape, data.subtree(replace(seq, tokens=tokens("p q")), 0, 2, set(seq.bounds)))
        self.assertNotIn(word("x"), shape)
        self.assertNotEqual(shape, data.subtree(replace(seq, trees=((0, 2, "MathFrac"),)), 0, 2, set(seq.bounds)))
        self.assertNotEqual(shape, data.subtree(seq, 0, 2, {seq.bounds[0]}))

    def test_ambiguous_inputs_count_distinct_targets_not_slot_numbers(self):
        a = row()
        b = replace(row(1), view=replace(a.view, options=a.view.options[::-1]))
        rows = [a, b, row(1)]
        stats = concentration(rows)["annotation"]["ambiguity"]
        self.assertEqual(stats["conflicting_masks"], 1)
        self.assertEqual(stats["distinct_masks"], 1)
        self.assertEqual(stats["conflicting_questions"], 3)
        self.assertAlmostEqual(stats["empirical_query_exact_ceiling"], 2/3)
        self.assertEqual(concentration([a, b])["annotation"]["ambiguity"]["conflicting_masks"], 0)

    def test_inline_excludes_footnote_and_nested_equations(self):
        text = "$t$ #footnote[avoid $x$] $v$"
        obj = Evidence({"project": "test", "collection": "test", "topic": "x", "id": "a"},
                       Tree(text.encode(), SYNTAX)).extract(SYNTAX)
        parts = defaultdict(list)
        for n in obj.nodes.values():
            parts[n["equation"]].append(n)
        groups = data._inline_context(parts, obj.nodes, {})
        items = [x for records in groups.values() for _, _, x in records]
        self.assertCountEqual(items, [tokens("t"), tokens("v")])

    def test_invalid_record(self):
        for bad in ((3,), (-1,), (0, 1)):
            with self.assertRaises(ValueError):
                replace(row(), answer=bad)
        with self.assertRaises(ValueError):
            replace(row().view, rows=(0, 1))
        with self.assertRaises(ValueError):
            replace(scope().view, expressions=((0, 30),))


@unittest.skipIf(np is None, "NumPy is optional for normal runner use")
class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.rows = [row(), scope(), color()]
        self.views = [r.view for r in self.rows]
        self.graph = graph.Graph(self.views)
        self.model = network.initialize(17)

    def test_degree_normalized_adjoint_including_duplicates(self):
        rel = graph.Relation([(0, 2), (1, 2), (1, 2), (4, 0), (0, 4), (4, 4)])
        x = np.arange(15.).reshape(5, 3)
        dh = np.arange(9.).reshape(3, 3)
        dx = np.zeros_like(x)
        rel.backward(dh, dx)
        self.assertAlmostEqual(np.sum(dh*rel.aggregate(x)), np.sum(dx*x))
        np.testing.assert_allclose(rel.aggregate(x)[1], (x[0]+2*x[1])/3)

    def test_finite_difference_gradient(self):
        g, m = self.graph, self.model
        y = network.targets(self.rows)
        _, grad = network.loss_grad(g, m, y)
        eps = 1.e-5
        for k in ("in", "self0", "0.component", "0.context", "0.layout", "0.repeat",
                  "1.previous", "1.next", "cancel", "color", "annotation", "b1", "bias"):
            with self.subTest(parameter=k):
                t = np.unravel_index(np.argmax(np.abs(grad[k])), m[k].shape)
                original = m[k][t]
                losses = []
                for sign in (1, -1):
                    m[k][t] = original + sign*eps
                    losses.append(network.loss_grad(g, m, y)[0])
                m[k][t] = original
                self.assertGreater(abs(grad[k][t]), 1.e-9)
                self.assertAlmostEqual(grad[k][t], (losses[0]-losses[1])/(2*eps), delta=1.e-7)

    def test_blind_inputs_and_order_equivariance(self):
        with self.assertRaises(ValueError):
            graph.Graph([row()])
        changed = replace(row(1), evidence="other", controls=(("source_same_row", (10, 0)),))
        np.testing.assert_array_equal(graph.Graph([changed.view]).x, graph.Graph([row().view]).x)
        v = self.views[0]
        p, _ = network.forward(self.graph, self.model)
        q, _ = network.forward(graph.Graph([replace(v, options=v.options[::-1])]), self.model)
        np.testing.assert_allclose(p[:2], q[::-1], atol=1.e-12)
        self.assertAlmostEqual(float(p[:2].sum()), 1.)
        np.testing.assert_allclose(p[2:].sum(axis=1), 1.)
        self.assertTrue(set(self.graph.relations) == set(graph.RELATIONS))

    def test_ablations_disable_only_the_selected_channels(self):
        for arm in ("no_math", "no_discourse", "no_visual", "no_edges"):
            omit = trainer.omitted(arm)
            _, grad = network.loss_grad(self.graph, self.model, network.targets(self.rows), omit)
            for k, names in graph.GROUPS.items():
                for name in names:
                    self.assertEqual("0."+name in grad, k not in omit)
                    self.assertEqual("1."+name in grad, k not in omit)

    def test_bio_and_task_mass(self):
        _, w = network.targets(self.rows)
        self.assertAlmostEqual(w[1, 0], 1/3)
        self.assertAlmostEqual(w[2, 0], .15/3)
        self.assertAlmostEqual(w[3, 0], .35/3)
        self.assertAlmostEqual(w[4:7].sum(), .5/3)
        self.assertAlmostEqual(w[7:].sum(), 1/3)
        self.assertTrue(np.all(np.isfinite(network.targets([replace(scope(), answer=(1,)*5)])[1])))

    def test_checkpoint_roundtrip_and_no_random_unsupported_head(self):
        fit = trainer.train(self.rows, arms=("rgcn", "linear"), seeds=(17, 41), epochs=12)
        replay = trainer.train(self.rows, arms=("rgcn", "linear"), seeds=(17, 41), epochs=12)
        self.assertEqual(digest(fit), digest(replay))
        losses = fit["arms"]["rgcn"][0]["restore"]["loss"]
        self.assertLess(losses[-1], losses[0])
        original = deepcopy(fit)
        votes = trainer.predict([*self.views, replace(self.views[1], task="brace")], fit)
        self.assertEqual(set(votes), {"rgcn", "linear", "seed_17", "seed_41"})
        self.assertTrue(all(v[-1] is None for v in votes.values()))
        self.assertEqual(fit, original)
        fit["arms"]["rgcn"][0]["restore"]["parameters"]["in"][0][0] = float("nan")
        with self.assertRaises(ValueError):
            trainer.predict(self.views, fit)

    def test_separate_pretext_snapshot(self):
        pre = replace(row(), view=replace(row().view, task="symbol"))
        run = trainer.train([pre, *self.rows], arms=("rgcn", "no_pretrain"), seeds=(17,), pre_epochs=3, epochs=5)
        a = run["arms"]["rgcn"][0]
        self.assertNotEqual(a["pretext"]["parameters"]["in"], a["restore"]["parameters"]["in"])
        self.assertNotIn("pretext", run["arms"]["no_pretrain"][0])
        broken = deepcopy(run)
        broken["arms"]["rgcn"][0]["restore"]["parameters"]["in"] = []
        self.assertEqual(trainer.predict([pre.view], run), trainer.predict([pre.view], broken))
        self.assertNotIn("no_pretrain", trainer.predict([pre.view], run))

    def test_error_locations_and_topic_not_query_metrics(self):
        table, details = scores.summarize(self.rows, {"rgcn": [(.2, .2), (1, 1, 0, 0, 0), (1, 0, 1)]})
        self.assertEqual(table["annotation"]["models"]["rgcn"]["topic_mean"]["top1"], .5)
        self.assertEqual(details[0]["predicted"]["rgcn"], [0, 1])
        self.assertEqual(details[1]["target"], [[0, 2]])
        self.assertEqual(details[1]["predicted"]["rgcn"], [[0, 1], [1, 2]])
        self.assertEqual(details[1]["metrics"]["rgcn"]["token_f1"], 1)
        self.assertEqual(details[1]["metrics"]["rgcn"]["span_f1"], 0)
        self.assertEqual(details[2]["target"], [0, 2])
        self.assertEqual(scores.spans((2, 2, 0, 1, 1)), ((0, 2), (3, 4), (4, 5)))
        self.assertIsNone(scores.score(replace(color(), answer=(0, 0, 0)), (0, 0, 0))["positive_exact"])
        rows = [row()]*8 + [row(0, "b")] + [row(0, "c", "minority")]
        table, _ = scores.summarize(rows, {"rgcn": [(1, 0)]*8 + [(0, 1)]*2})
        info = table["annotation"]["models"]["rgcn"]
        self.assertAlmostEqual(info["query_mean"]["top1"], .8)
        self.assertAlmostEqual(info["display_mean"]["top1"], 1/3)
        self.assertAlmostEqual(info["topic_mean"]["top1"], .25)
        diff = table["annotation"]["rgcn_minus"]["rule"]
        self.assertEqual(diff["paired_topics"], 2)
        self.assertLessEqual(diff["min_without_topic"], diff["difference"])
        self.assertGreaterEqual(diff["max_without_topic"], diff["difference"])


@unittest.skipIf(np is None, "NumPy is optional for normal runner use")
class StudyBoundary(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = base/"notes"
        self.state = base/"validation/demo/state"
        self.run = self.state/"frozen"
        self.ds = self.state/"corpus"
        fixture = """#local-scope-annotations(m => [
  $ mark(S, tag: #(m.tag)("red")) + mark(T, tag: #(m.tag)("blue"))
      #annot((m.tag)("blue"))[term $T$]
      #annot((m.tag)("red"))[item $S$] $
])
$ cancelmark(S T) + W = S $
$ (S + W)^2 = underbrace(S + W, a) $
$ S /(W + T) + W = 0 $
"""
        for i, (_, project, index, _) in enumerate(INDEXES):
            idx = self.root/project/index
            idx.parent.mkdir(parents=True, exist_ok=True)
            idx.write_text(f'#include "{i}.typ"\n')
            text = fixture.translate(str.maketrans("STW", ("xyz", "abc", "ijk", "uvw")[i]))
            idx.with_name(f"{i}.typ").write_text(text)
        patched = patch.object(corpus, "VALIDATION", base/"validation")
        patched.start()
        self.addCleanup(patched.stop)
        self.args = ["--root", self.root, "--dataset", self.ds, "--run", self.run]
        build = cli("corpus-build", "--root", self.root, "--dataset", self.ds)
        self.assertEqual(build["status"], "built")

    def test_freeze_and_blind_holdout_without_train_or_overwrite(self):
        with patch.object(study, "fold", wraps=study.fold) as track:
            summary = cli("graph-fit", *self.args, "--replay")
        self.assertEqual([x.args[-1] for x in track.call_args_list], ["train", "validation"]*2)
        self.assertTrue(summary["independent_replay"])
        self.assertFalse(summary["test_scored"])
        self.assertFalse(summary["gate_changed"])
        self.assertEqual(summary["call_count"], 0)
        self.assertGreater(summary["fit_questions"], 0)
        self.assertNotIn("pde3", load(self.run/"training.json")["used_collections"])
        self.assertEqual({p.name for p in self.run.iterdir()}, learning.FILES | {"index.json"})
        self.assertTrue(all(p.stat().st_mode & 0o077 == 0 for p in self.run.iterdir()))
        original = digest(read(self.run/"checkpoint.json", 128 << 20))
        cli("graph-fit", *self.args, code=2)
        args = [*self.args, "--expect-run-sha256", summary["run_sha256"]]
        out = self.state/"report.json"
        with patch.object(network, "fit", side_effect=AssertionError("training in graph-test")), \
                patch.object(study, "fold", wraps=study.fold) as track:
            scored = cli("graph-test", *args, "--output", out)
            self.assertEqual([x.args[-1] for x in track.call_args_list], ["test"])
            cli("graph-test", *args, "--output", out, code=2)
            cli("graph-test", *args, code=2)
        result = load(out)
        self.assertEqual(result["training_updates"], 0)
        self.assertEqual(scored["fingerprint"], result.pop("fingerprint"))
        self.assertEqual(scored["fingerprint"], digest(result))
        self.assertEqual(result["trace"][0]["collection"], "pde3")
        self.assertEqual(set(result["used_collections"]), {"pde3"})
        self.assertGreater(result["scores"]["annotation"]["models"]["rgcn"]["queries"], 0)
        self.assertNotIn("parameters", scored)
        self.assertEqual(digest(read(self.run/"checkpoint.json", 128 << 20)), original)

    def test_reject_forged_stale_and_symlink_inputs(self):
        out = self.state/"test.json"
        cli("graph-fit", *self.args, "--output", out, code=2)
        cli("graph-fit", *self.args[:-1], self.root/"unsafe", code=2)
        summary = cli("graph-fit", *self.args)
        test = ["graph-test", *self.args, "--output", out, "--expect-run-sha256"]
        cli(*test, "0"*64, code=2)
        with patch.object(study, "protocol", return_value={}):
            cli(*test, summary["run_sha256"], code=2)
        out.symlink_to(self.run/"index.json")
        cli(*test, summary["run_sha256"], code=2)
        out.unlink()
        weight = self.run/"checkpoint.json"
        weight.write_bytes(weight.read_bytes()+b" ")
        cli(*test, summary["run_sha256"], code=2)
        self.assertFalse(out.exists())

    def test_changed_graph_cannot_enter_a_fold(self):
        split = load(self.ds/"splits.json")
        fp = load(self.ds/"index.json")["fingerprint"]
        f = next(k for k, v in split["files"].items() if v["split"] == "test")
        graphfile = self.ds/"graphs"/(f+".json")
        graphfile.write_bytes(graphfile.read_bytes()+b" ")
        data.fold(self.ds, fp, "train")
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            data.fold(self.ds, fp, "test")
        with self.assertRaisesRegex(ValueError, "Stale"):
            data.fold(self.ds, "bad", "train")
