"""Select by development base-macro residual AUC; test only frozen policies."""

import csv
import json
import sys
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

import numpy as np
from policies import Frame, learned

HERE = Path(__file__).resolve().parent
CACHE = HERE / ".cache"
RESULTS = HERE / "results"
FREEZE = RESULTS / "selection.json"
HELD = {"lg-5e47b476d5": "LG-test", "pr14-f605493341": "PR14"}
FAMILIES = ["simple", "static", "walk", "field", "mix", "pair", "learn"]
SEVS = {"BLOCKER", "SHOULD_FIX"}
BUDGETS = (0, 10, 25, 50, 75, 90, 100)


def write(name, rows):
    RESULTS.mkdir(exist_ok=True)
    with (RESULTS / name).open("w", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        for row in rows:
            w.writerow(
                {
                    k: round(v, 6) if isinstance(v, (float, np.floating)) else v
                    for k, v in row.items()
                }
            )


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def split(r):
    return HELD.get(r["group"], "dev")


def read(dev_only=False):
    rows = json.loads((CACHE / "replay.json").read_text())
    assert len(rows) == 127 and {r["group"] for r in rows} >= HELD.keys()
    return [r for r in rows if not dev_only or split(r) == "dev"]


def targets(r, sevs=SEVS):
    return [
        t for t in r["targets"] if t["severity"] in sevs and t["anchor"] is not None
    ]


def labels(r, sevs=SEVS):
    return np.bincount(
        [t["anchor"] for t in targets(r, sevs)], minlength=len(r["files"])
    )


def mid_score(f, scores):
    """Area for each file: 1 - its normalized cost midpoint; average tied orders."""
    result = np.ones(f.n)
    if not f.free.any():
        return result
    v, cost = scores[f.free], f.cost[f.free]
    assert np.isfinite(v).all()
    _, idx = np.unique(-v, return_inverse=True)
    mass = np.bincount(idx, weights=cost)
    result[f.free] = 1 - (mass.cumsum() - mass / 2)[idx] / mass.sum()
    return result


def hard(f, scores, budget, tie):
    selected = f.must.copy()
    remaining = f.cost[f.free].sum() * budget // 100
    for i in np.lexsort((tie, -scores)):
        if f.free[i] and f.cost[i] <= remaining:
            selected[i] = True
            remaining -= f.cost[i]
    return selected


def rankings(rows, *, source=False, force_previous=False, shuffle=None, names=None):
    frames = [
        Frame(r, source=source, force_previous=force_previous, shuffle=shuffle)
        for r in rows
    ]
    scores = {
        f.key: {k: v for k, v in f.rules() if names is None or k in names}
        for f in frames
    }
    if names is None or any(k.startswith("learn/") for k in names):
        for group in sorted({f.group for f in frames}):
            train = [
                (f, labels(r))
                for f, r in zip(frames, rows)
                if f.group != group and split(r) == "dev"
            ]
            test = [f for f in frames if f.group == group]
            for f, k, v in learned(train, test):
                if names is None or k in names:
                    scores[f.key][k] = v
    return [(r, f, scores[f.key]) for r, f in zip(rows, frames)]


def areas(triples):
    total = defaultdict(Counter)
    den = Counter()
    for r, f, score in triples:
        y = labels(r) * f.free
        if y.sum():
            den[f.group] += int(y.sum())
            for name, v in score.items():
                total[name][f.group] += float(y @ mid_score(f, v))
    return {k: {g: t[g] / n for g, n in den.items()} for k, t in total.items()}, den


def select(auc, groups):
    means = {k: float(np.mean([d[g] for g in groups])) for k, d in auc.items()}
    best = {}
    for family in FAMILIES:
        best[family] = min(
            (k for k in auc if k.startswith(family + "/")), key=lambda k: (-means[k], k)
        )
    pick = next(k for k in best.values() if means[k] >= max(means.values()) - 0.02)
    return pick, best, means


def provenance():
    src = HERE.parents[1] / "src/omb_runner"
    return {
        p.name: digest(p)
        for p in (
            [HERE / (s + ".py") for s in ("sources", "extract", "policies", "study")]
            + [HERE / "PLAN.md", CACHE / "replay.json"]
            + [src / "review_graph.py", src / "review_tokens.py", src / "review_locations.py"]
        )
    }


def validated_selection():
    """Preserve the original freeze; verify the port against the same exact input."""
    original = json.loads(FREEZE.read_text())
    port = json.loads((RESULTS / "reproduction.json").read_text())
    if port["selection_sha256"] != digest(FREEZE) or port["provenance"] != provenance():
        raise RuntimeError("unexpected selection, inputs or replay code")
    for key in ("PLAN.md", "policies.py", "replay.json"):
        if original["provenance"][key] != port["provenance"][key]:
            raise RuntimeError("original study rule or dataset changed: " + key)
    return original


def development():
    original = validated_selection()
    rows = read(True)
    triples = rankings(rows)
    auc, den = areas(triples)
    pick, best, means = select(auc, den)
    names = list(
        dict.fromkeys(
            [
                "random/order",
                "simple/small",
                "simple/large",
                "simple/directory",
                "simple/recent",
                "simple/hot",
                "simple/old",
                "simple/evidence",
                "static/hop1",
                "static/hop2",
                "static/distance",
                "static/edge-c0.0",
                *best.values(),
            ]
        )
    )
    for prefix in (
        "walk/rw",
        "walk/ppr",
        "walk/heat",
        "learn/base",
        "learn/graph",
        "learn/history",
        "learn/both",
        "pair/avoid",
        "mix/none",
    ):
        names.append(
            min((k for k in auc if k.startswith(prefix)), key=lambda k: (-means[k], k))
        )
    names = list(dict.fromkeys(names))
    fixed = {
        "provenance": provenance(),
        "primary": pick,
        "families": best,
        "policies": names,
        "dev_macro": {k: round(means[k], 6) for k in names},
        "residual": dict(den),
    }
    if original != validated_selection() or {**original, "provenance": fixed["provenance"]} != fixed:
        raise RuntimeError("selection changed; keep the original freeze")
    write(
        "dev_grid.csv",
        [
            dict(
                policy=k,
                macro=means[k],
                micro=np.average(list(auc[k].values()), weights=list(den.values())),
                **auc[k],
            )
            for k in sorted(auc, key=lambda k: (-means[k], k))
        ],
    )
    print(FREEZE.read_text(), "rules", len(means), "sha256", digest(FREEZE))
    for drop in den:
        print("omit", drop, select(auc, [g for g in den if g != drop])[0])


if __name__ == "__main__":
    if sys.argv[1:] != ["select"]:
        sys.exit("usage: study.py select")
    development()
