"""Post hoc: vary graph sparsity and sample scopes at finite temperature."""

from collections import Counter, defaultdict

import numpy as np
from evaluate import frozen
from policies import Frame, average, distances, restart, rng_for, transition_matrix
from study import labels, mid_score, read, split, targets, write


def order_batch(score, noise, temperature):
    if temperature == 0:
        return np.lexsort((noise[0], -score))[None, :]
    # Sequential draws, without replacement, proportional to value ** (1/T).
    return np.argsort(-(np.log(score) / temperature + noise), axis=1)


def select_batch(order, f, budget):
    sel = np.tile(f.must, (len(order), 1))
    remain = np.full(len(order), f.cost[f.free].sum() * budget // 100)
    ii = np.arange(len(order))
    for col in order.T:
        fits = f.free[col] & (remain >= f.cost[col])
        sel[ii[fits], col[fits]] = True
        remain[fits] -= f.cost[col[fits]]
    return sel


def run():
    frozen()
    agg, sampling = defaultdict(Counter), defaultdict(Counter)
    for r in read():
        f = Frame(r)
        y = labels(r)
        b = labels(r, {"BLOCKER"})
        cohort = split(r)
        field = f.prod * f.size ** (-0.5)
        history = average(f.cited, f.free)
        for threshold in (0.25, 0.5, 1.0, 2.0):
            adj = np.where(f.a >= threshold, f.a, 0.0)
            dist = distances(adj, f.changed)
            z = restart(transition_matrix(adj), f.seed, 0.35)
            if threshold == 0.25:
                np.testing.assert_allclose(z, f.ppr)
            for k, v in [
                ("ppr", z * f.size ** (-0.5)),
                ("mix", field * (1 + average(z, f.free) + history)),
                ("flat", field * (2 + history)),
            ]:
                k1 = dist <= 1
                d = agg[cohort, k, threshold, f.group]
                d.update(
                    hop1=int(y[k1].sum()),
                    cost=f.cost[k1].sum() + f.extra,
                    full=f.cost.sum() + f.extra,
                    unreachable=int(b[np.isinf(dist)].sum()),
                    auc=mid_score(f, v) @ (y * f.free),
                    n=int(y[f.free].sum()),
                )
        noise = rng_for(f.key, "temper").gumbel(size=(128, f.n))
        for k, graph in [("mix", average(f.ppr, f.free)), ("flat", 1.0)]:
            value = field * (1 + graph + history)
            for temp in (0, 0.15, 0.5, 1.0, 2.0):
                order = order_batch(value, noise, temp)
                for budget in (25, 50):
                    sel = select_batch(order, f, budget)
                    assert np.all(
                        (sel[:, f.free] @ f.cost[f.free])
                        <= f.cost[f.free].sum() * budget / 100
                    )
                    d = sampling[cohort, k, temp, budget]
                    multi = [t for t in targets(r) if len(t["cited"]) > 1]
                    d.update(
                        hits=(sel @ y).mean(),
                        blockers=(sel @ b).mean(),
                        multi=sum(sel[:, t["cited"]].all(axis=1).mean() for t in multi),
                        cost=(sel @ f.cost).mean() + f.extra,
                        full=f.cost.sum() + f.extra,
                    )
    sparse = []
    for cohort, k, threshold in sorted({key[:3] for key in agg}):
        ds = [v for key, v in agg.items() if key[:3] == (cohort, k, threshold)]
        d = sum(ds, Counter())
        sparse.append(
            {
                "cohort": cohort,
                "policy": k,
                "threshold": threshold,
                "hop1_cost": d["cost"] / d["full"],
                "hop1": d["hop1"],
                "unreachable_blocker": d["unreachable"],
                "macro": np.mean([v["auc"] / v["n"] for v in ds if v["n"]]),
                "micro": d["auc"] / d["n"],
            }
        )
    write("sparsity.csv", sparse)
    write(
        "temperature.csv",
        [
            dict(
                cohort=c,
                policy=k,
                temp=t,
                budget=b,
                **d,
                fraction=d["cost"] / d["full"],
            )
            for (c, k, t, b), d in sorted(sampling.items())
        ],
    )


if __name__ == "__main__":
    run()
