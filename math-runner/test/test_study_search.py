"""Synthetic-only tests for the search diagnostics. No external calls or preference labels."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from math import log2
import itertools
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study import corpus, measure, visual_search, visual_steps
from math_runner.study.corpus.syntax import INDEXES
from math_runner.study.corpus.verify import verify
from math_runner.study.files import decode, digest, read
from math_runner.study.search import audit, masked, rendered
from math_runner.study.search.metrics import blocked_design, cue_metrics, design, partition_bits

SYNTAX = Path(MathRunnerConfig.from_env().typst_lint_bin).resolve().parent


def cli(*args, code=0):
    stream = StringIO()
    with redirect_stdout(stream):
        rc = main(["study", *map(str, args), "--json"])
    if rc != code:
        raise AssertionError((rc, stream.getvalue()[:500]))
    return json.loads(stream.getvalue())


class Metrics(unittest.TestCase):
    def test_local_goal_partition_and_full_set_are_distinct(self):
        pool = list(range(8))
        exact = cue_metrics(pool, [], [0, 1], [0, 1])
        self.assertEqual(exact["local_reduction_bits"], 2)
        self.assertAlmostEqual(exact["subset_reduction_bits"], log2(28))
        self.assertAlmostEqual(exact["binary_partition_bits"], 3-0.25-0.75*log2(6))
        self.assertEqual(partition_bits([1, 2, 3, 4]), 2)
        self.assertEqual(partition_bits(["same"]*8), 0)
        self.assertIsNone(partition_bits([1, None]))
        self.assertIsNone(partition_bits([]))
        wrong = cue_metrics(pool, [], [0, 1], [0, 2])
        self.assertEqual(wrong["binary_partition_bits"], exact["binary_partition_bits"])
        self.assertEqual(wrong["local_reduction_bits"], 0)
        self.assertEqual(wrong["extra_targets"], [2])
        self.assertEqual(wrong["missing_targets"], [1])

    def test_exhaustive_no_false_credit_and_order_invariance(self):
        for n in range(1, 7):
            pool = list(range(n))
            for size in range(1, n+1):
                for mask in itertools.product([False, True], repeat=n+1):
                    hits = [i for i, bit in enumerate(mask) if bit]
                    result = cue_metrics(pool, [n], pool[:size], hits)
                    self.assertEqual(result, cue_metrics(pool[::-1], [n], pool[:size][::-1], hits[::-1]))
                    self.assertGreaterEqual(result["local_reduction_bits"], 0)
                    self.assertLessEqual(result["local_reduction_bits"], log2(n/size))
                    self.assertEqual(result["remaining"], sum(mask[:-1]) if mask[-1] and all(mask[:size]) else n)
                    self.assertEqual(result["extra"], sum(mask[size:-1]))
                    self.assertEqual(result["missed"], size+1-sum(mask[:size])-mask[-1])

    def test_partial_shared_faint_and_invalid(self):
        pool = list("abcd")
        for hits in ("", "s", "a", "sa", "ab", "sabcd"):
            self.assertEqual(cue_metrics(pool, "s", "ab", hits)["local_reduction_bits"], 0)
        r = cue_metrics(pool, "s", "ab", "sab", "c")
        self.assertEqual(r["remaining"], 3)
        self.assertIsNone(r["binary_partition_bits"])
        self.assertEqual(r["extra"], 0)
        self.assertEqual(r["faint"], ["c"])
        for args in (("aa", "", "a", "a"), ("a", "", "", ""), ("ab", "a", "b", "a"),
                     ("a", "", "b", "a"), ("ab", "", "a", "c"), ("ab", "", "a", "a", "a")):
            with self.assertRaises(ValueError):
                cue_metrics(*args)

    def test_design_missing_constant_and_roundoff(self):
        rows = [{"gap_pt": 16.48+e, "n": i, "alias": 2*i+10, "k": 2}
                for i, e in enumerate((0, 3e-14, -3e-14, 1e-9))]
        row = design(rows + [{**rows[0], "k": None}], list(rows[0]))
        self.assertEqual((row["rank"], row["nullity"], row["omitted"]), (1, 3, 1))
        self.assertEqual(row["constant"], ["gap_pt", "k"])
        self.assertIsNone(row["condition_number"])
        self.assertEqual(len(row["null_space"]), 3)
        self.assertEqual(design([{"x": 0}], ["x"])["rank"], 0)
        self.assertIsNone(design([{"x": None}], ["x"])["rank"])
        for value in [True, "2", float("inf"), float("nan")]:
            with self.assertRaises(ValueError):
                design([{"x": value}], ["x"])

    def test_full_rank_only_because_of_one_topic(self):
        rows = [{"topic": "one", "a": i, "b": 0} for i in range(4)]
        rows.append({"topic": "two", "a": 1, "b": 1})
        report = blocked_design(rows, ("a", "b"), ("topic",))
        self.assertEqual(report["rank"], 2)
        block = report["block_deletion"]["topic"]
        self.assertEqual((block["largest_block"], block["min_rank_after_deletion"]), (4, 0))
        self.assertEqual(block["new_constants"]["b"], 2)

    def test_ties_and_blind_scoring(self):
        item = {"query": ["x"], "options": [["x", "y"], ["x", "z"], ["y"]]}
        scores = masked.overlap_scores(item)
        self.assertEqual(masked.evaluate(scores, 0)["top1"], .5)
        self.assertEqual(masked.evaluate(scores, 0)["mrr"], .75)
        self.assertAlmostEqual(masked.evaluate(scores, 2)["mrr"], 1/3)
        self.assertEqual(masked.evaluate(scores, 0), masked.evaluate(scores[::-1], 2))
        with self.assertRaises(ValueError):
            masked.overlap_scores({**item, "target_slot": 1})
        with patch.object(masked, "overlap_scores", side_effect=AssertionError("Test labels leaked")):
            summary, details = masked.assess([item])
        self.assertFalse(summary["scored"])
        self.assertEqual(details, [])

    def test_weight_by_equation_and_permute(self):
        item = {"query": ["x"], "options": [["x"], ["y"]]}
        keys = [{"equation": eq, "annotation": str(i), "target_slot": int(eq == "B")}
                for i, eq in enumerate("AAAB")]
        report, _ = masked.assess([item]*4, keys)
        self.assertEqual(report["multiset_dice"]["top1"], .5)
        blind = {**item, "options": item["options"][::-1]}
        flipped = [{**r, "target_slot": 1-r["target_slot"]} for r in keys]
        self.assertEqual(masked.assess([blind]*4, flipped)[0], report)


class SourceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.study = self.folder / "study"
        self.dest = self.folder / "validation/probe/state/graph"
        self.bodies = []
        for i, (_, project, index, _) in enumerate(INDEXES):
            toc = self.study/project/index
            toc.parent.mkdir(parents=True, exist_ok=True)
            toc.write_text(f'#include "{i}.typ"\n')
            self.bodies.append(toc.with_name(f"{i}.typ"))
        for text, file in zip([
            "= Title <here>\n\n$ a+b+a $ \n\nSee @here and @missing.\n\n$ underbrace(x+y, z) $",
            """#local-scope-annotations(m => [
            $ mark(a, color: red, tag: #(m.tag)("hideA")) + mark(b, color: red, tag: #(m.tag)("hideB"))
             #annot((m.tag)("hideB"))[second term]
             #annot((m.tag)("hideA"))[first term] $
            ])""",
            "$ cancelmark(z) #footnote[한글] $\n\n$ c & = ((u+v)^2) $",
            """#local-scope-annotations(m => [
              $ mark(u, tag: #(m.tag)("ha")) + mark(v, tag: #(m.tag)("hb"))
                #annot((m.tag)("ha"))[test note one]
                #annot((m.tag)("hb"))[test note two] $
            ])""",
        ], self.bodies, strict=True):
            file.write_text(text)
        self.scope = patch.object(corpus, "VALIDATION", self.folder/"validation")
        self.scope.start()
        self.addCleanup(self.scope.stop)
        self.args = ["search-audit", "--root", self.study, "--dataset", self.dest]

    def test_probe_source_scope_and_missing_pdf(self):
        corpus.build(self.study, SYNTAX, self.dest)
        report = audit(self.study, SYNTAX, self.dest)
        self.assertEqual(report["pdf"]["themes"], {"no_pdf": 8})
        self.assertFalse(report["behavior_measured"] or report["gate_changed"] or report["call_count"])
        rows = report["records"]
        self.assertEqual(len(rows["pairs"]), 4)
        self.assertEqual([p["same_style_rivals"] for p in rows["pairs"]], [1, 1, None, None])
        self.assertEqual([p["same_row_rivals"] for p in rows["pairs"]], [1]*4)
        self.assertEqual(rows["displays"][0]["successive_equal_spellings"][0]["math_tokens_between"], 3)
        self.assertEqual(report["source"]["reference_scope"], {"same_file": 1, "unresolved": 1})
        self.assertTrue(all(r["page_delta"] is None for r in rows["references"]))
        self.assertEqual(report["source"]["cancellation_reasons"], {"candidate": 1})
        self.assertEqual(report["source"]["with_verified_math"], 0)
        self.assertEqual(report["masked"]["test"]["examples"], 2)
        self.assertFalse(report["masked"]["test"]["scored"])
        self.assertFalse(rows["masked_evaluation"]["test"])
        self.assertNotIn("hideA", str(report))
        self.assertNotIn("한글", str(report))
        self.assertEqual(report["fingerprint"], digest({k: v for k, v in report.items() if k != "fingerprint"}))

    def test_summary_only_and_gitignored_create_only(self):
        corpus.build(self.study, SYNTAX, self.dest)
        out = self.dest.parent/"audit.json"
        summary = cli(*self.args, "--output", out)
        self.assertEqual(summary["fingerprint"], cli(*self.args)["fingerprint"])
        self.assertNotIn("records", summary)
        self.assertNotIn("annotation", str(summary))
        self.assertIn("records", decode(read(out)))
        self.assertFalse(out.stat().st_mode & 0o077)
        cli(*self.args, "--output", out, code=2)
        cli(*self.args, "--output", self.folder/"leak.json", code=2)
        self.assertFalse((self.folder/"leak.json").exists())
        linked = self.dest.parent/"link"
        linked.symlink_to(self.folder/"oops")
        cli(*self.args, "--output", linked, code=2)
        self.assertFalse((self.folder/"oops").exists())

    def test_stale_evidence_and_blank_folds(self):
        self.bodies[1].write_text("$ u = y. $")
        self.bodies[3].write_text("$ z = w. $")
        corpus.build(self.study, SYNTAX, self.dest)
        report = audit(self.study, SYNTAX, self.dest)
        self.assertIsNone(report["source"]["training_design"]["masked_displays"]["rank"])
        self.assertIsNone(report["masked"]["train"]["multiset_dice"])
        self.bodies[2].write_text("Changed.")
        with self.assertRaisesRegex(ValueError, "changed"):
            audit(self.study, SYNTAX, self.dest)

    def test_old_header_only_replay_and_direct_byte_replay(self):
        old = {"runner": "0.10.0", "extractor": "corpus-v1", "code_sha256": "1"*64}
        with patch.object(corpus, "_version", return_value=old):
            corpus.build(self.study, SYNTAX, self.dest)
            same = verify(self.study, SYNTAX, self.dest, replay=True)
        self.assertEqual(same["replay_kind"], "byte_identical")
        got = verify(self.study, SYNTAX, self.dest, replay=True)
        self.assertEqual(got["replay_kind"], "content_identical_version_changed")
        self.assertNotEqual(got["replay_fingerprint"], same["fingerprint"])
        modified = self.dest/"quality.json"
        modified.write_bytes(read(modified) + b" ")
        with self.assertRaisesRegex(ValueError, "Artifact changed"):
            audit(self.study, SYNTAX, self.dest)
        # Re-hashing a changed artifact must not allow it to pass a cross-version replay.
        index = decode(read(self.dest/"index.json"))
        index["artifacts"]["quality.json"] = digest(read(modified))
        index["fingerprint"] = digest({k: v for k, v in index.items() if k != "fingerprint"})
        (self.dest/"index.json").write_text(json.dumps(index))
        with self.assertRaisesRegex(ValueError, "extraction mismatch"):
            verify(self.study, SYNTAX, self.dest, replay=True)



def seal(report):
    report["measurement_sha256"] = digest({k: v for k, v in report.items() if k != "measurement_sha256"})
    return report


def note_report(page=1, offset=0.0):
    def endpoint(x, y, w, h, name, number=1):
        return {"box_pt": [x, y, x+w, y+h], "page": number, "source": {"sha256": digest(name)},
                "word_digest": digest(name), "equation_sha256": digest("math"), "word_ids": [1]}
    target = endpoint(20, 10, 10, 10, "term")
    note = endpoint(0, 40, 50, 10, "label", page)
    # The wide label projects onto a second term whose lower edge is tied within rounding error.
    rival = endpoint(40, 10+offset, 10, 10, "second")
    a = {"id": "a", "mode": "mannot_cetz", "role": "purpose", "term": target, "note": note}
    b = {"id": "b", "mode": "bare", "role": None, "term": rival, "note": None}
    doc = ({"pages": [{"width_pt": 80}]}, [[((0, 40, 50, 50), "label")]])
    for item in (a, b):
        item["geometry"] = visual_search.geometry(item, [a, b], doc)
    return seal({"format": visual_search.FORMAT, "source_sha256": digest("source"),
                 "lines": [1, 4], "status": "reviewed_links", "links": [a, b], "pdf_sha256": digest(str(page))})


def ink_report(counts, page=1):
    terms = {k: {"box_pt": [i*10, 0, i*10+8, 8], "page": page if k == "d" else 1,
                 "source": {"start": i*10, "end": i*10+3}, "equation_sha256": digest("eq"), "word_digest": digest(k)}
             for i, k in enumerate("abcd")}
    group = {"origins": ["a"], "targets": ["b", "c"], "form": "color", "ink": "#00735d"}
    step = {"kind": "distribute", "groups": [group], "candidates": list("bcd"), "id": "test", "basis": None}
    numbers = {k: {group["ink"]: v} for k, v in zip("abcd", counts, strict=True)}
    obs = visual_steps._group(group, step, terms, numbers)
    ops = {"format": "math-operation-ink-v1", "reviewed_steps_sha256": digest([step]),
           "rendered_words_sha256": digest("visible"), "steps": [{**step, "groups": [obs], "advice": []}],
           "resolution": visual_steps.RESOLUTION, "channel_tolerance": visual_steps.TOLERANCE,
           "minimum_pixels": visual_steps.MIN_PIXELS}
    return seal({"format": visual_search.FORMAT, "source_sha256": digest("equation"), "lines": [1, 1],
                 "status": "reviewed_links", "operations": ops, "pdf_sha256": digest(counts),
                 "links": [{"id": k, "mode": "bare", "term": v, "note": None, "role": None,
                            "geometry": {"status": "bare"}} for k, v in terms.items()]})


class RenderedTests(unittest.TestCase):
    def test_page_transition_and_unobserved_connector(self):
        result = rendered.compare(note_report(), note_report(page=2))
        a, b = [result[key]["notes"][0] for key in ("before", "after")]
        self.assertIsNone(a["projection"]["connector_observed"])
        self.assertEqual(a["edge_gap_pt"], 20)
        self.assertEqual(a["projection"]["edge_ties"], 1)
        self.assertIsNone(b["edge_gap_pt"])
        self.assertIsNone(b["projection"]["miss_pt"])
        delta = result["delta_after_minus_before"]["notes"][0]
        self.assertIsNone(delta["edge_gap_pt"])
        self.assertEqual(delta["pages_apart"], 1)

    def test_edge_and_alignment_differ_and_roundoff_is_inert(self):
        tiny = rendered.describe(note_report(offset=3e-14))["notes"][0]
        self.assertEqual(tiny["legacy_competing_terms"], 1)
        self.assertEqual(tiny["competing_terms"], 0)
        self.assertEqual(tiny["projection"]["edge_ties"], 1)
        self.assertNotIn("check_target_identity", tiny["advice"])
        other = rendered.describe(note_report(offset=1.0))["notes"][0]
        self.assertEqual(other["competing_terms"], 1)
        self.assertEqual(other["projection"]["closer_by_center"], 0)
        self.assertEqual(other["projection"]["miss_pt"], 0)
        self.assertEqual(other["projection"]["other_sites_along_axis"], 0)

    def test_reverse_ink_invariant_and_crowding_on_other_page(self):
        a, b = ink_report([0]*4), ink_report([3, 3, 3, 0], 2)
        ab, ba = rendered.compare(a, b), rendered.compare(b, a)
        for k in ("extra", "missed", "remaining", "local_reduction_bits", "subset_reduction_bits"):
            self.assertEqual(ab["delta_after_minus_before"]["groups"][0][k],
                             -ba["delta_after_minus_before"]["groups"][0][k])
        g, = ab["after"]["groups"]
        self.assertEqual(g["remaining"], 2)
        self.assertTrue(all(c["nearest_gap_pt"] is None and c["rivals_other_pages"] == 1 for c in g["crowding"]))
        self.assertEqual(ab["before"]["groups"][0]["crowding"][1]["nearest_gap_pt"], 2)
        self.assertFalse(ab["algebra_verified"] or ab["behavior_measured"])

    def test_wrong_scope_stale_or_rehashed_mismatches(self):
        a = ink_report([3, 3, 3, 0])
        b = deepcopy(a)
        b["lines"] = [1, 2]
        with self.assertRaises(ValueError):
            rendered.compare(a, b)
        with self.assertRaises(ValueError):
            rendered.compare(a, seal(b))
        for key, value in (("rendered_words_sha256", digest("other")), ("minimum_pixels", 1)):
            b = deepcopy(a)
            b["operations"][key] = value
            with self.assertRaises(ValueError):
                rendered.compare(a, seal(b))
        for field, value in (("candidates", ["b", "c"]), ("basis", "a")):
            b = deepcopy(a)
            b["operations"]["steps"][0][field] = value
            with self.assertRaises(ValueError):
                rendered.compare(a, seal(b))
        b = deepcopy(a)
        b["operations"]["steps"][0]["groups"][0]["ink_pixels"]["c"] = 0
        with self.assertRaises(ValueError):
            rendered.compare(a, seal(b))
        malformed = note_report()
        malformed["links"][0]["note"]["page"] = 2
        with self.assertRaises(ValueError):
            rendered.compare(note_report(), seal(malformed))

    def test_cli_immutable_and_no_stdout_sites(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            here = folder/"case/state"
            here.mkdir(parents=True)
            a, b, output = [here/name for name in ("a", "b", "delta.json")]
            a.write_text(json.dumps({"visual_search": ink_report([0]*4)}))
            b.write_text(json.dumps(ink_report([4, 6, 8, 0])))
            opts = ("search-compare", "--before", a, "--after", b)
            with patch.object(corpus, "VALIDATION", folder):
                report = cli(*opts, "--output", output)
                self.assertNotIn("before", report)
                self.assertEqual(report["groups"], 1)
                self.assertEqual(report["fingerprint"], cli(*opts)["fingerprint"])
                self.assertFalse(output.stat().st_mode & 0o077)
                cli(*opts, "--output", b, code=2)
                cli(*opts, "--output", folder/"leak", code=2)
                self.assertEqual(decode(read(output))["delta_after_minus_before"]["groups"][0]["remaining"], -1)
