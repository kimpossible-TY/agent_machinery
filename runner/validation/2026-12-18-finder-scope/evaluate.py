"""Score frozen development choices, budgets, and sensitivity scenarios."""

from collections import Counter, defaultdict

import numpy as np
from policies import rng_for
from study import (
    BUDGETS,
    SEVS,
    areas,
    hard,
    labels,
    mid_score,
    rankings,
    read,
    split,
    targets,
    validated_selection,
    write,
)


def frozen():
    return validated_selection()


def coverage(r, f, sel):
    ts = targets(r)
    y = labels(r)
    block = labels(r, {"BLOCKER"})
    multi = [t for t in ts if len(t["cited"]) > 1]
    first = (y > 0) & (f.prior == 0)
    return np.array(
        [
            f.extra + f.cost[sel].sum(),
            sel.sum(),
            y[sel].sum(),
            block[sel].sum(),
            np.count_nonzero(y[sel]),
            first[sel].sum(),
            sum(sel[t["cited"]].all() for t in multi),
            sum(sel[t["cited"]].all() for t in ts),
            int((y[~sel] > 0).any()),
            int((block[~sel] > 0).any()),
        ],
        float,
    )


KEYS = [
    "tokens",
    "files",
    "anchors",
    "blockers",
    "sites",
    "first_sites",
    "multi",
    "all_cited",
    "steps_miss",
    "steps_miss_blocker",
]


def budgets(triples, names, scenario):
    totals = defaultdict(lambda: np.zeros(len(KEYS)))
    cuts = defaultdict(lambda: np.zeros(len(KEYS)))
    for r, f, scores in triples:
        cohort = split(r)
        totals[cohort] += coverage(r, f, np.ones(f.n, bool))
        for name in names:
            v = scores[name]
            # Same deterministic pseudorandom tie permutations across strategies.
            ties = np.unique(v[f.free]).size < f.free.sum()
            repeats = (256 if name == "random/order" else 32) if ties else 1
            for k in range(repeats):
                tie = rng_for(f.key, f"tie{k}").random(f.n)
                for b in BUDGETS:
                    if b in (0, 100) and k:
                        continue
                    sel = hard(f, v, b, tie)
                    assert f.cost[sel & f.free].sum() <= f.cost[f.free].sum() * b / 100
                    cuts[cohort, name, b] += coverage(r, f, sel) / (
                        1 if b in (0, 100) else repeats
                    )
    out = []
    for (cohort, name, b), counter in cuts.items():
        full = totals[cohort]
        if b == 100:
            np.testing.assert_equal(counter, full)
        out.append(
            dict(
                scenario=scenario,
                cohort=cohort,
                policy=name,
                budget=b,
                **dict(zip(KEYS, counter)),
                **{
                    k + "_fraction": a / d if d else ""
                    for k, a, d in zip(KEYS, counter, full)
                    if d
                },
            )
        )
    return out


def summary(triples, scenario):
    out = []
    for cohort in sorted({split(r) for r, _, _ in triples}):
        batch = [(r, f, s) for r, f, s in triples if split(r) == cohort]
        auc, den = areas(batch)
        for name, group in auc.items():
            agg = Counter()
            for r, f, s in batch:
                y = labels(r)
                b = labels(r, {"BLOCKER"})
                mid = mid_score(f, s[name])
                for k, target in [
                    ("anchors", y),
                    ("blockers", b),
                    ("sites", y > 0),
                    ("first_sites", (y > 0) & (f.prior == 0)),
                    ("first_anchors", y * (f.prior == 0)),
                ]:
                    agg[k] += float(mid @ (target * f.free))
                    agg[k + "_n"] += int(target[f.free].sum())
            out.append(
                dict(
                    scenario=scenario,
                    cohort=cohort,
                    policy=name,
                    macro=np.mean(list(group.values())),
                    groups=len(den),
                    **{
                        k: v / agg[k + "_n"] if agg[k + "_n"] else ""
                        for k, v in agg.items()
                        if not k.endswith("_n")
                    },
                    **{k: v for k, v in agg.items() if k.endswith("_n")},
                )
            )
    return out


def overview(triples):
    data = defaultdict(Counter)
    for r, f, s in triples:
        ts = targets(r)
        raw = [t for t in r["targets"] if t["severity"] in SEVS]
        y = labels(r)
        b = labels(r, {"BLOCKER"})
        for key in [split(r), r["group"], "all"]:
            d = data[key]
            d.update(
                steps=1,
                same_run=int(r["same_run"]),
                no_anchor=int(not ts),
                files=f.n,
                delta_files=int(f.changed.sum()),
                reverts=int(f.extra > 0),
                tokens=int(f.cost.sum() + f.extra),
                mandatory=int(f.cost[f.must].sum() + f.extra),
                findings=len(r["targets"]),
                action=len(raw),
                unresolved=sum(not t["resolved"] for t in raw),
                outside=sum(t["resolved"] and t["anchor"] is None for t in raw),
                blockers_unmapped=sum(
                    t["anchor"] is None and t["severity"] == "BLOCKER" for t in raw
                ),
                anchors=int(y.sum()),
                blockers=int(b.sum()),
                residual=int(y[f.free].sum()),
                residual_blockers=int(b[f.free].sum()),
                sites=int((y > 0).sum()),
                multi=sum(len(t["cited"]) > 1 for t in ts),
                external=sum(t["external"] > 0 for t in ts),
                line=sum(bool(t["line"]) for t in ts),
                near5=sum(t["distance"] is not None and t["distance"] <= 5 for t in ts),
                zero_seed=int(not f.changed.any()),
                nits=sum(t["severity"] == "NIT" for t in r["targets"]),
                unknown=sum(t["severity"] == "UNKNOWN" for t in r["targets"]),
            )
    return [dict(cohort=k, **d) for k, d in data.items()]


def detail(triples, primary):
    out = []
    for r, f, s in triples:
        y = labels(r)
        b = labels(r, {"BLOCKER"})
        ties = rng_for(f.key, "tie0").random(f.n)
        out.append(
            dict(
                cohort=split(r),
                group=f.group,
                id=r["id"],
                parent=r["prior_id"],
                head=r["head"],
                depth=r["depth"],
                files=f.n,
                mandatory=int(f.must.sum()),
                tokens=f.cost.sum() + f.extra,
                mandatory_tokens=f.cost[f.must].sum() + f.extra,
                anchors=int(y.sum()),
                blockers=int(b.sum()),
                **{
                    f"{k}_miss_{budget}": int(
                        z[~hard(f, s[primary], budget, ties)].sum()
                    )
                    for k, z in [("all", y), ("block", b)]
                    for budget in BUDGETS
                },
            )
        )
    return out


def evaluate():
    fixed = frozen()
    names, primary = fixed["policies"], fixed["primary"]
    rows = read()
    au, bc = [], []
    for label, kwargs in [
        ("patch", {}),
        ("source", {"source": True}),
        ("previous", {"force_previous": True}),
    ]:
        print("evaluate", label, flush=True)
        subset = (
            names
            if label == "patch"
            else list(
                dict.fromkeys([primary, "random/order", *fixed["families"].values()])
            )
        )
        triples = rankings(rows, names=subset, **kwargs)
        if label == "patch":
            write("cohort.csv", overview(triples))
            write("transitions.csv", detail(triples, primary))
        au.extend(summary(triples, label))
        bc.extend(budgets(triples, subset, label))
    write("auc.csv", au)
    write("budgets.csv", bc)
    for item in au:
        if item["policy"] in fixed["families"].values() and item["scenario"] == "patch":
            print(item["cohort"], item["policy"], round(item["macro"], 3))
    for item in bc:
        if item["policy"] == primary and item["scenario"] == "patch":
            print(
                item["cohort"],
                item["budget"],
                *(
                    round(item[k], 3)
                    for k in [
                        "tokens_fraction",
                        "anchors",
                        "blockers",
                        "multi",
                        "steps_miss_blocker",
                    ]
                ),
            )


if __name__ == "__main__":
    evaluate()
