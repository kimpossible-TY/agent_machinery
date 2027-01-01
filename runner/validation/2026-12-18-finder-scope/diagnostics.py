"""Distance, repeat opportunities, Finder overlap, and a relabelled-graph control."""

import json
from collections import Counter, defaultdict

import numpy as np
from evaluate import frozen
from policies import Frame, heat, restart, rng_for, transition_matrix
from scipy.optimize import minimize
from study import CACHE, labels, mid_score, read, split, write


def age_bin(v):
    return np.select(
        [v == 0, v == 1, v == 2, v < 6, v < 10],
        ["0", "1", "2", "3-5", "6-9"],
        default="10+",
    )


def contributions(agg, group, feature, bins, mask, f, y, blocker):
    # Conditional expected counts under uniform per-token hazard within
    # transition and within transition x file class, respectively.
    for k in np.unique(bins[mask]):
        sel = mask & (bins == k)
        obs = agg[group, feature, k]
        obs.update(
            steps=1,
            files=int(sel.sum()),
            tokens=int(f.cost[sel].sum()),
            findings=int(y[sel].sum()),
            sites=int((y[sel] > 0).sum()),
            blockers=int(blocker[sel].sum()),
            no_prior=int(y[sel & (f.prior == 0)].sum()),
            expected=y[mask].sum() * f.cost[sel].sum() / f.cost[mask].sum(),
            by_kind=sum(
                y[mask & (f.kinds == kind)].sum()
                * f.cost[sel & (f.kinds == kind)].sum()
                / f.cost[mask & (f.kinds == kind)].sum()
                for kind in np.unique(f.kinds[sel])
            ),
        )


def distributions(rows):
    agg = defaultdict(Counter)
    overlap = defaultdict(Counter)
    for r in rows:
        f = Frame(r)
        y = labels(r)
        b = labels(r, {"BLOCKER"})
        finder = [set(v) for v in r["finder"].values()]
        for group in ["all", split(r), r["group"]]:
            whole = np.ones(f.n, bool)
            dist = np.select(
                [f.dist == i for i in range(5)] + [np.isinf(f.dist)],
                ["0", "1", "2", "3", "4", "unreachable"],
                default="5+",
            )
            for feature, bins, mask in [
                ("hop", dist, whole),
                ("residual_hop", dist, f.free),
                ("age", age_bin(f.age), f.free),
                ("evidence", age_bin(f.evidence), f.free),
                ("age_no_prior", age_bin(f.age), f.free & (f.prior == 0)),
                ("prior", age_bin(f.prior), f.free),
                ("kind", f.kinds, f.free),
            ]:
                contributions(agg, group, feature, bins, mask, f, y, b)
            if len(finder) == 2:
                a, c = finder
                overlap[group].update(
                    pairs=1,
                    f1=len(a),
                    f2=len(c),
                    union=len(a | c),
                    both=len(a & c),
                    synth_sites=int((y > 0).sum()),
                    synth_in_either=sum(int(y[i] > 0) for i in a | c),
                )
    table = []
    for (g, feature, k), d in sorted(agg.items()):
        table.append(
            dict(
                group=g,
                feature=feature,
                bin=k,
                **d,
                per100k=1e5 * d["findings"] / d["tokens"],
                ratio=d["findings"] / d["expected"] if d["expected"] else "",
                ratio_kind=d["findings"] / d["by_kind"] if d["by_kind"] else "",
            )
        )
    write("density.csv", table)
    write("finder_overlap.csv", [dict(group=g, **d) for g, d in overlap.items()])
    repeats = json.loads((CACHE / "repeats.json").read_text())
    if repeats:
        write("repeated.csv", repeats)
    for row in table:
        if row["group"] == "all":
            print(
                row["feature"],
                row["bin"],
                row["findings"],
                round(row["per100k"], 2),
                round(row["ratio_kind"], 2) if row["ratio_kind"] != "" else "-",
            )


def adjusted(rows):
    # Conditional Poisson estimates with step intercepts conditioned out.
    # Outcome: count of anchor mentions. Offsets: residual patch tokens.
    # Use leave-one-base-out sensitivity instead of independent file CIs.
    data = []
    for r in rows:
        f = Frame(r)
        sel = f.free
        y = labels(r)[sel]
        if y.sum() == 0 or len(y) < 2:
            continue
        x = np.stack(
            [
                np.log2(f.age.clip(min=1)),
                np.log2(1 + f.prior),
                f.dist == 1,
                f.dist == 2,
                f.dist >= 3,
                f.kinds == "code",
                f.kinds == "test",
                np.log2(f.cost / 1000.0),
            ],
            axis=1,
        )[sel]
        x[:, 4] *= np.isfinite(f.dist[sel])
        data.append((r["group"], x, y, np.log(f.cost[sel])))
    names = [
        "age_doubling",
        "prior_plus1_doubling",
        "hop1",
        "hop2",
        "hop3plus",
        "code",
        "test",
        "size_doubling",
    ]
    out = []
    for cohort in ["all", "dev", "LG-test", "PR14"]:
        selected = [
            d for d in data if cohort == "all" or split({"group": d[0]}) == cohort
        ]
        for omit in [""] + (
            sorted({d[0] for d in selected}) if cohort == "all" else []
        ):
            usable = [(x, y, off) for g, x, y, off in selected if g != omit]

            # Ridge for sparse categories / complete separation on small series.
            def obj(beta, usable=usable):
                val, grad = 0.5 * beta @ beta, beta.copy()
                for x, y, off in usable:
                    logits = x @ beta + off
                    logp = logits - np.logaddexp.reduce(logits)
                    val -= logp @ y
                    grad += x.T @ (y.sum() * np.exp(logp) - y)
                return val, grad

            res = minimize(obj, np.zeros(len(names)), jac=True, method="L-BFGS-B")
            assert res.success
            out.append(
                dict(cohort=cohort, omit=omit, **dict(zip(names, np.exp(res.x))))
            )
    write("adjusted.csv", out)


def controls(rows, fixed):
    names = [
        k for k in fixed["policies"] if k.startswith("walk/") or k == "static/edge-c0.0"
    ]
    scores = defaultdict(lambda: np.zeros(201))
    den = Counter()
    for r in rows:
        f = Frame(r)
        y = labels(r) * f.free
        if not y.sum():
            continue
        den[f.group] += int(y.sum())
        rng = rng_for(f.key, "shuffle")
        for trial in range(201):
            perm = rng.permutation(f.n) if trial else np.arange(f.n)
            a = f.a[perm][:, perm]
            p = transition_matrix(a)
            for name in names:
                if name.startswith("walk/"):
                    typ, weight, cost = name[5:].split("-")
                    seed = (
                        f.seed
                        if weight == "uniform"
                        else f.delta / max(1, f.delta.sum())
                    )
                    if typ.startswith("ppr"):
                        v = restart(p, seed, float(typ[3:]))
                    elif typ.startswith("heat"):
                        v = heat(p, seed, float(typ[4:]))
                    else:
                        v = np.linalg.matrix_power(p.T, int(typ[2:])) @ seed
                    v /= f.cost ** float(cost[1:])
                else:
                    v = a[:, f.changed].sum(axis=1)
                scores[f.group, name][trial] += float(y @ mid_score(f, v))
    out = []
    for cohort in ("dev", "LG-test", "PR14"):
        for name in names:
            v = np.mean(
                [
                    scores[g, name] / n
                    for g, n in den.items()
                    if split({"group": g}) == cohort
                ],
                axis=0,
            )
            out.append(
                {
                    "cohort": cohort,
                    "policy": name,
                    "actual": v[0],
                    "mean": v[1:].mean(),
                    "q05": np.percentile(v[1:], 5),
                    "q95": np.percentile(v[1:], 95),
                    "ge": int((v[1:] >= v[0]).sum()),
                }
            )
    write("shuffle.csv", out)


if __name__ == "__main__":
    fixed = frozen()
    rows = read()
    distributions(rows)
    adjusted(rows)
    controls(rows, fixed)
