import csv
import json
import sqlite3
import unittest
from contextlib import closing
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import sources
from dynamics import order_batch, select_batch
from evaluate import frozen
from extract import citations, hunk_distance
from followup import nearby
from policies import (
    Frame,
    distances,
    heat,
    pairwise,
    restart,
    rng_for,
    transition_matrix,
)
from scipy.linalg import expm
from study import BUDGETS, RESULTS, hard, labels, mid_score, read


class Inputs(unittest.TestCase):
    def test_replay_gap_excludes_descendants_without_hiding_independent_rounds(self):
        import replay_capture as capture

        a, b, c, d = [SimpleNamespace(id=i) for i in range(4)]
        series = [([], a), ([a], b), ([a, b], c), ([], d)]
        counts = capture.Counter()
        with patch.object(capture, "project", side_effect=[
            {"status": "unverified"}, {"status": "complete"},
            {"status": "complete"}, {"status": "complete"},
        ]):
            rows = list(capture.project_series(None, None, series, {0, 1, 2, 3}, counts))
        self.assertEqual([(r.id, reason) for r, _, reason in rows], [
            (0, "unverified"), (1, "unverified_ancestor"), (2, "unverified_ancestor"), (3, None)
        ])

    def test_fix_after_approval_pause_stays_in_the_same_review_window(self):
        import loops

        def gate(head):
            return json.dumps({"checks": {
                "repo_status": {"dirty": False, "head": head},
                "verifying": {"code-reviewer": {"checked_sha": head}},
            }})

        reviews = [SimpleNamespace(run="r", id=i, head=h, base="b", started=i, finished=i,
                                   files=[], matched="match") for i, h in [(10, "a"), (20, "c")]]
        for fix_id, expected_count in [(12, 1), (22, 0)]:
            db = sqlite3.connect(":memory:")
            db.executescript("""
                CREATE TABLE step_attempts(run_id, id, step_name, result_json);
                CREATE TABLE transition_events(run_id, attempt_id, to_state);
                INSERT INTO transition_events VALUES('r', 11, 'PAUSED_APPROVAL');
            """)
            db.executemany("INSERT INTO step_attempts VALUES('r', ?, 'gate', ?)",
                           [(11, gate("a")), (12, gate("a")), (21, gate("c")), (22, gate("a"))])
            db.execute("INSERT INTO transition_events VALUES('r', ?, 'FIX_LOOP')", (fix_id,))
            with patch.object(loops.sqlite3, "connect", return_value=db), \
                 patch.object(loops, "CACHE"), patch.object(loops, "Snapshot"), \
                 patch.object(loops, "reviews", return_value=reviews), \
                 patch.object(loops, "ancestor", return_value=True), \
                 patch.object(loops, "citations"), patch.object(loops, "paths", return_value=[]), \
                 patch.object(loops, "transition", return_value={}):
                self.assertEqual(len(loops.get_data()), expected_count)

    def test_capture_preserves_unverified_items_and_excludes_the_round_from_history(self):
        import replay_capture as capture

        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.executescript(capture.store.SCHEMA_SQL + capture.harness_capture.SCHEMA)
            capture.review_capture.install(db)
            review = SimpleNamespace(
                repo="lg", id=1, base="1"*40, head="2"*40, started=10, finished=11,
                files=["one.py"], synth={"verdict": "pass", "unverified_items": ["gap"]},
            )
            with patch.object(sources, "diff", return_value=b"diff"), patch.object(
                capture.review_capture, "_analyze", return_value={"matched": True}
            ):
                row = capture.project(db, capture.RunnerConfig(finder_shadow=False), review)
                self.assertEqual(row["status"], "unverified")
                self.assertFalse(capture.review_capture._prior(db, row["lineage_key"], 12))
                review.id = 2
                review.synth = {"verdict": "pass", "unverified_items": []}
                row = capture.project(db, capture.RunnerConfig(finder_shadow=False), review)
                self.assertEqual(row["status"], "complete")
                self.assertEqual(capture.review_capture._prior(db, row["lineage_key"], 12),
                                 [(row["id"], review.head)])

    def test_selection_validates_inputs_before_scoring_or_writing(self):
        import study

        with patch.object(study, "validated_selection", side_effect=RuntimeError("stale")), \
             patch.object(study, "read") as read_rows, patch.object(study, "write") as write:
            with self.assertRaisesRegex(RuntimeError, "stale"):
                study.development()
            read_rows.assert_not_called()
            write.assert_not_called()

    def test_patch(self):
        p = b"index " + b"a" * 40 + b".." + b"b" * 40 + b" 100644\n+yes\n"
        self.assertTrue(
            sources.patch_match(p, b"index aaaaaaaa..bbbbbbb 100644\n+yes\n")
        )
        self.assertFalse(
            sources.patch_match(p, b"index aaaaaaac..bbbbbbb 100644\n+yes\n")
        )
        self.assertFalse(sources.patch_match(p, p.replace(b"yes", b"no")))

    def test_order(self):
        def review(h, s, e):
            return SimpleNamespace(repo="lg", head=h, started=s, finished=e)

        group = [
            review("a", 0, 1),
            review("b", 1, 3),
            review("b", 3, 4),
            review("c", 2, 5),
            review("d", 4, 6),
        ]
        with patch.object(
            sources,
            "ancestor",
            side_effect=lambda _, old, new: (old, new) != ("b", "d"),
        ):
            pairs = list(sources.chains(group))
        self.assertEqual(
            [([p.head for p in ps], r.head) for ps, r in pairs],
            [([], "a"), (["a"], "b"), (["a"], "c"), (["a"], "d")],
        )

    def test_citations(self):
        text = "BLOCKER [tag]: [/tmp/a/u.py:18] b/v.js:40, u.py:12"
        r = SimpleNamespace(
            files=["a/u.py", "b/v.js"],
            finders={},
            synth={"findings": [text, text, "NIT: u.py"]},
        )
        parsed, _, _ = citations(r, {"x/u.py"})
        self.assertEqual(
            parsed, [("BLOCKER", {"a/u.py": 18, "b/v.js": 40}), ("NIT", {})]
        )
        self.assertEqual(hunk_distance(b"@@ -8,1 +8,4 @@ x\n@@ -20 +21 @@", 12), 1)
        self.assertEqual(hunk_distance(b"@@ -8,1 +8,0 @@ x", 8), 0)
        # A subsequent edit must match the old coordinates, not the new ones.
        self.assertTrue(nearby(b"@@ -10,2 +23,2 @@ x", 16, 5))
        self.assertFalse(nearby(b"@@ -10,2 +23,2 @@ x", 23, 5))

    def test_runner_citation_syntax_and_primary_file(self):
        command, module = "runner/bin/omb-runner", "runner/src/omb_runner/state_machine.py"
        findings = [f"BLOCKER: `{command}:10` calls {module}:52", f"1. SHOULD_FIX: {module}:52"]
        review = SimpleNamespace(
            files=[command, module], synth={"findings": findings},
            finders={"a": {"findings": findings, "evidence": [f"{command}:10"]}},
        )
        parsed, evidence, finder = citations(review, set())
        self.assertEqual(list(parsed[0][1].items()), [(command, 10), (module, 52)])
        self.assertEqual(parsed[1], ("SHOULD_FIX", {module: 52}))
        self.assertEqual(finder["a"], {command, module})
        self.assertEqual(evidence, {command: 1})

    def test_changed_extraction_preserves_frozen_replay(self):
        from hashlib import sha256
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import extract

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            replay = root / "replay.json"
            replay.write_bytes(b'[{"id":1}]')
            (root / "results").mkdir()
            pin = {"provenance": {"replay.json": sha256(replay.read_bytes()).hexdigest()}}
            (root / "results/selection.json").write_text(json.dumps(pin))
            with patch.multiple(extract, CACHE=root, HERE=root, REPOS={}):
                with self.assertRaisesRegex(RuntimeError, "frozen replay"):
                    extract.extract()
                self.assertEqual(replay.read_bytes(), b'[{"id":1}]')
                self.assertFalse((root / "repeats.json").exists())


class Methods(unittest.TestCase):
    def test_symmetric_priority_uses_same_path_tie_in_solver_and_replay(self):
        import replay_shadow as replay

        features = dict(kind="code", cost=100, age=0, evidence=0, recent=0, prior=0,
                        cited=0, previous=0, source=0, hot=0, directory=0)
        row = dict(group="tie", id=1, delta_out=0,
                   files=[dict(features, delta=int(i == 0)) for i in range(8)],
                   edges=[(0, 1, .25), (0, 2, .25), (0, 3, .25), (1, 2, .5)])
        frame = Frame(row)
        files = {i: dict(kind="code", patch_tokens=100, mandatory=i == 0) for i in range(8)}
        edges = {(i, j): weight for i, j, weight in row["edges"]}
        walk = replay.shadow.ppr(files, edges, [0])
        scores = replay.shadow.score(files, {}, walk)
        primary = replay.shadow.VERSION.split("@")[0]
        values = dict(frame.rules())[primary]
        # BLAS versions can differ by a single floating-point step for symmetric nodes.
        values[2] = np.nextafter(values[1], np.inf)
        with patch.object(frame, "rules", return_value=[(primary, values)]):
            replay.compare_order(row, frame, files, scores, primary)
        walk[2] = np.nextafter(walk[1], np.inf)
        scores = replay.shadow.score(files, {}, walk)
        order = replay.shadow.ordering(files, scores, "ppr")
        self.assertEqual(replay.shadow.select(files, order, 25), {0, 1})
        walk[2] += 0.001
        different = replay.shadow.score(files, {}, walk)
        with self.assertRaises(AssertionError):
            replay.compare_order(row, frame, files, different, primary)

    def test_walk(self):
        a = np.array([[0.0, 1, 0, 0], [1, 0, 2, 0], [0, 2, 0, 0], [0, 0, 0, 0]])
        p = transition_matrix(a)
        seed = np.array([1.0, 0, 0, 0])
        np.testing.assert_equal(distances(a, seed > 0), [0.0, 1, 2, np.inf])
        np.testing.assert_allclose(p.sum(axis=1), 1.0)
        for t in (0.25, 2, 16):
            np.testing.assert_allclose(
                heat(p, seed, t), expm(t * (p.T - np.eye(4))) @ seed, atol=1e-12
            )
        q = restart(p, seed, 0.35)
        np.testing.assert_allclose(0.65 * p.T @ q + 0.35 * seed, q)
        self.assertAlmostEqual(q.sum(), 1.0)
        self.assertEqual(q[-1], 0.0)
        self.assertGreater(pairwise(a, np.ones(4), seed > 0, np.ones(4), 1, 0)[1], 1)

    def test_budget(self):
        f = SimpleNamespace(
            cost=np.array([100, 2, 4, 2]),
            must=np.array([True, False, False, False]),
            n=4,
        )
        f.free = ~f.must
        v = np.array([0.0, 3, 2, 1])
        np.testing.assert_allclose(mid_score(f, v), [1, 0.875, 0.5, 0.125])
        np.testing.assert_allclose(mid_score(f, 0 * v), [1, 0.5, 0.5, 0.5])
        np.testing.assert_equal(hard(f, v, 50, v), [True, True, False, True])
        np.testing.assert_equal(hard(f, v, 0, v), f.must)
        self.assertTrue(hard(f, v, 100, v).all())
        draws = [
            mid_score(f, np.array([0.0, *perm])) for perm in permutations((1, 2, 3))
        ]
        np.testing.assert_allclose(np.mean(draws, axis=0), mid_score(f, 0 * v))
        order = order_batch(v + 1, np.zeros((1, len(v))), 0)
        np.testing.assert_equal(select_batch(order, f, 50)[0], hard(f, v, 50, v))


def table(name):
    with (RESULTS / (name + ".csv")).open() as source:
        return list(csv.DictReader(source))


class Replay(unittest.TestCase):
    def test_freeze_and_disjoint(self):
        selection = frozen()
        rows = read()
        self.assertEqual(len({(r["group"], r["head"]) for r in rows}), len(rows))
        self.assertEqual(len(table("dev_grid")), 273)
        self.assertEqual(table("dev_grid")[0]["policy"], selection["primary"])
        self.assertEqual(sum(selection["residual"].values()), 68)
        self.assertTrue(
            {"lg-5e47b476d5", "pr14-f605493341"}.isdisjoint(selection["residual"])
        )

    def test_observation_not_used_by_ranking(self):
        r = read()[0]
        a = Frame(r)
        b = Frame(dict(r, targets=[], finder={}))
        for mode in ("base", "history", "graph", "both"):
            np.testing.assert_equal(a.features(mode), b.features(mode))
        for (k, v), (k2, v2) in zip(a.rules(), b.rules(), strict=True):
            self.assertEqual(k, k2)
            np.testing.assert_equal(v, v2)

    def test_all_transitions(self):
        primary = frozen()["primary"]
        result = {(r["group"], int(r["id"])): r for r in table("transitions")}
        n = block = 0
        for r in read():
            f = Frame(r)
            actual = result[f.group, r["id"]]
            v = dict(f.rules())[primary]
            y = labels(r)
            b = labels(r, {"BLOCKER"})
            n += y.sum()
            block += b.sum()
            np.testing.assert_equal(f.changed, f.age == 0)
            self.assertTrue(np.all(f.age >= f.evidence))
            for q in BUDGETS:
                sel = hard(f, v, q, rng_for(f.key, "tie0").random(f.n))
                self.assertTrue(sel[f.must].all())
                self.assertLessEqual(
                    100 * f.cost[sel & f.free].sum(), q * f.cost[f.free].sum()
                )
                self.assertEqual(y[~sel].sum(), int(actual[f"all_miss_{q}"]))
                self.assertEqual(b[~sel].sum(), int(actual[f"block_miss_{q}"]))
        self.assertEqual((n, block), (349, 171))

    def test_full_and_random(self):
        for row in table("budgets"):
            self.assertLessEqual(float(row["all_cited"]), float(row["anchors"]))
            if row["budget"] == "100":
                for key in ("tokens", "anchors", "blockers", "multi", "all_cited"):
                    self.assertEqual(float(row[key + "_fraction"]), 1.0)
        for row in table("auc"):
            if row["policy"] == "random/order":
                self.assertEqual(float(row["macro"]), 0.5)

    def test_replicate_summary(self):
        primary = frozen()["primary"]
        for q in (25, 50, 75, 90):
            rows = [
                r
                for r in table("budgets")
                if r["policy"] == primary
                and r["scenario"] == "patch"
                and int(r["budget"]) == q
            ]
            self.assertEqual(len(rows), 3)
            for name in ("masked_history", "temperature"):
                other = [
                    r
                    for r in table(name)
                    if int(r["budget"]) == q
                    and (
                        r.get("history") == "original"
                        and r.get("policy") == primary
                        or r.get("temp") == "0"
                        and r.get("policy") == "mix"
                    )
                ]
                if name == "temperature" and q > 50:
                    continue
                self.assertEqual(len(other), 3)
                for key in ("anchors", "blockers", "multi"):
                    self.assertEqual(
                        sum(float(r[key]) for r in rows),
                        sum(float(r.get(key, r.get("hits"))) for r in other),
                    )


if __name__ == "__main__":
    unittest.main()
