"""Compare the dependency-free ranking to the frozen numerical reference."""
import json
import sys
from collections import Counter, defaultdict

import numpy as np
from policies import Frame
from study import CACHE, HERE, digest, hard, read, targets

sys.path.insert(0, str(HERE.parents[1] / "src"))
from omb_runner import review_shadow as shadow


def compare_order(row, frame, files, scores, primary):
    """Check the total order and every selected set against the numerical study."""
    paths = list(files)
    expected = dict(frame.rules())[primary]
    order = shadow.ordering(files, scores, "ppr")
    priority = np.array([shadow.ranking_value(x) for x in expected])
    indices = [i for i in np.lexsort((np.arange(frame.n), -priority)) if frame.free[i]]
    np.testing.assert_allclose(
        [scores[paths[i]]["score"] for i in indices], expected[indices], rtol=1e-11
    )
    assert list(order) == [paths[i] for i in indices], frame.key
    for q in shadow.BUDGETS:
        mask = hard(frame, priority, q, np.arange(frame.n))
        assert shadow.select(files, order, q) == {paths[i] for i in np.flatnonzero(mask)}, (row["id"], q)


def compare():
    original = json.loads((HERE / "results/selection.json").read_text())
    assert digest(CACHE / "replay.json") == original["provenance"]["replay.json"]
    assert digest(HERE / "policies.py") == original["provenance"]["policies.py"]
    assert shadow.VERSION == original["primary"] + "@1"
    totals = Counter()
    budgets = defaultdict(Counter)
    for row in read():
        frame = Frame(row)
        # Indices follow Git's full path order. No path text or source is needed.
        files = {
            i: {
                "kind": f["kind"],
                "patch_tokens": f["cost"],
                "mandatory": f["delta"] > 0,
            }
            for i, f in enumerate(row["files"])
        }
        edges = {(i, j): w for i, j, w in row["edges"]}
        walk = shadow.ppr(files, edges, np.flatnonzero(frame.changed))
        np.testing.assert_allclose(list(walk.values()), frame.ppr, atol=1e-14)
        history = {i: f["cited"] for i, f in enumerate(row["files"])}
        scores = shadow.score(files, history, walk)
        compare_order(row, frame, files, scores, original["primary"])
        locations = [
            (t["severity"], t["anchor"], set(t["cited"])) for t in targets(row)
        ]
        result = shadow.evaluate(files, scores, locations, row["delta_out"])
        for key in ("anchors", "blockers", "multi", "full_patch_tokens"):
            totals[key] += result[key]
        totals["rounds"] += 1
        totals["paths"] += len(files)
        for q in shadow.BUDGETS:
            budgets[q].update(result["orders"]["ppr"]["budgets"][q])
    assert (totals["rounds"], totals["paths"]) == (127, 6027)
    assert (totals["anchors"], totals["blockers"]) == (349, 171)
    assert (budgets[50]["anchors"], budgets[50]["blockers"]) == (332, 166)
    return {"cohort": totals, "residual_budgets": budgets}


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Replay checks require Python assertions")
    print(json.dumps(compare(), indent=2, sort_keys=True))
