"""Post-selection stress tests; retain the original selection and test scores."""

from collections import Counter, defaultdict

import numpy as np
from evaluate import coverage, frozen
from extract import citations
from policies import average, rng_for
from sources import REPOS, chains, git, groups, reviews
from study import SEVS, hard, labels, mid_score, rankings, read, split, targets, write


def contexts(rows):
    wanted = {(r["group"], r["id"]) for r in rows}
    out = {}
    for repo in REPOS:
        for g, rs in groups(
            [a for a in reviews(repo, Counter()) if a.matched == "match"]
        ):
            if not any((g, a.id) in wanted for a in rs):
                continue
            sites = {}
            for ps, a in chains(rs):
                tree = set(
                    git(repo, "ls-tree", "-r", "--name-only", a.head)
                    .stdout.decode()
                    .splitlines()
                )
                parsed = citations(a, tree)[0]
                sites[a.id] = [
                    (next(iter(d)), next(iter(d.values())), set(d))
                    for s, d in parsed
                    if s in SEVS and d
                ]
                if (g, a.id) in wanted:
                    out[g, a.id] = (
                        a.files,
                        [(p.id, sites[p.id]) for p in reversed(ps)],
                    )
    return out


def fresh(r, ctx, tolerance):
    names, prior = ctx[r["group"], r["id"]]
    keep = []
    for t in targets(r):
        i, line = t["anchor"], t["line"]
        history = prior[: r["files"][i]["age"]]
        if line and any(
            p == names[i] and old and abs(old - line) <= tolerance
            for _, reports in history
            for p, old, _ in reports
        ):
            continue
        keep.append(t)
    return dict(r, targets=keep)


def baseline(triples):
    totals = defaultdict(lambda: np.zeros(10))
    for r, f, _ in triples:
        for key, sel in [
            ("delta", f.changed),
            ("delta+last", f.changed | (f.prev > 0)),
            ("hop1", f.dist <= 1),
            ("hop2", f.dist <= 2),
            ("full", np.ones(f.n, bool)),
        ]:
            for cohort in ("all", split(r)):
                totals[cohort, key] += coverage(r, f, sel)
    out = []
    for (cohort, key), v in totals.items():
        out.append(
            {
                "cohort": cohort,
                "rule": key,
                "tokens": v[0],
                "fraction": v[0] / totals[cohort, "full"][0],
                "anchors": v[2],
                "blockers": v[3],
                "multi": v[6],
                "all_cited": v[7],
                "blocker_miss_steps": v[9],
            }
        )
    write("fixed_scopes.csv", out)


def reweight(triples, ctx):
    ag = defaultdict(Counter)
    for r, f, score in triples:
        for kind, record in [
            ("raw", r),
            ("same_line", fresh(r, ctx, 0)),
            ("near5", fresh(r, ctx, 5)),
            (
                "first_only",
                dict(r, targets=[t for t in targets(r) if not f.prior[t["anchor"]]]),
            ),
            (
                "no_149",
                dict(
                    r,
                    targets=[
                        t
                        for t in targets(r)
                        if not (
                            split(r) == "LG-test"
                            and t["line"] == 149
                            and t["anchor"] == 4
                        )
                    ],
                ),
            ),
        ]:
            y, b = labels(record) * f.free, labels(record, {"BLOCKER"}) * f.free
            if not y.sum():
                continue
            for name, s in score.items():
                mid = mid_score(f, s)
                a = ag[split(r), kind, name, f.group]
                a.update(
                    n=int(y.sum()), area=mid @ y, block=int(b.sum()), block_area=mid @ b
                )
                for budget in (25, 50, 75):
                    sel = hard(f, s, budget, rng_for(f.key, "tie0").random(f.n))
                    a["hit" + str(budget)] += int(y[sel].sum())
                    a["block" + str(budget)] += int(b[sel].sum())
    out = []
    for cohort, kind, name in sorted({k[:3] for k in ag}):
        ds = [d for k, d in ag.items() if k[:3] == (cohort, kind, name)]
        d = sum(ds, Counter())
        out.append(
            dict(
                cohort=cohort,
                variant=kind,
                policy=name,
                n=d["n"],
                blockers=d["block"],
                macro=np.mean([a["area"] / a["n"] for a in ds]),
                micro=d["area"] / d["n"],
                blocker_auc=d["block_area"] / d["block"] if d["block"] else "",
                **{
                    k + str(b): d[k + str(b)]
                    for k in ["hit", "block"]
                    for b in (25, 50, 75)
                },
            )
        )
    write("fresh.csv", out)


def censored(triples, ctx, primary):
    # Restrict future citation history to previously selected sites.
    # Keep the observed commit sequence fixed (not a simulated repair loop).
    out = []
    for mode in ("original", "seen_anchor", "seen_all"):
        for name in [primary, "mix/none-cited-s-0.5"]:
            for budget in (10, 25, 50, 75, 90):
                allowed = {}
                stats = defaultdict(lambda: np.zeros(10))
                strict = Counter()
                for r, f, score in triples:
                    paths, prior = ctx[f.group, r["id"]]
                    cited = Counter()
                    for k, (step, findings) in enumerate(prior):
                        available = allowed.get((f.group, step))
                        reports = set()
                        for anchor, _, refs in findings:
                            if (
                                mode == "original"
                                or available is None
                                or (
                                    anchor in available
                                    if mode == "seen_anchor"
                                    else refs <= available
                                )
                            ):
                                reports.update(refs)
                        for path in reports:
                            cited[path] += 0.65**k
                    h = np.array([cited[p] for p in paths], float)
                    z = average(f.ppr, f.free) if name == primary else 1.0
                    v = f.prod * f.size ** (-0.5) * (1 + z + average(h, f.free))
                    if mode == "original":
                        np.testing.assert_allclose(h, f.cited, atol=1e-11)
                        np.testing.assert_allclose(v, score[name], atol=1e-11)
                    sel = hard(f, v, budget, rng_for(f.key, "tie0").random(f.n))
                    allowed[f.group, r["id"]] = {
                        p for i, p in enumerate(paths) if sel[i]
                    }
                    stats[split(r)] += coverage(r, f, sel)
                    strict[split(r)] += sum(
                        t["severity"] == "BLOCKER" and sel[t["cited"]].all()
                        for t in targets(r)
                    )
                for cohort, c in stats.items():
                    out.append(
                        {
                            "cohort": cohort,
                            "history": mode,
                            "policy": name,
                            "budget": budget,
                            "tokens": c[0],
                            "anchors": c[2],
                            "blockers": c[3],
                            "multi": c[6],
                            "blockers_all_cited": strict[cohort],
                        }
                    )
    write("masked_history.csv", out)


def paired(triples, ctx, primary):
    """Descriptive sensitivity to resampling base series, conditional on frozen scores."""
    out = []
    for kind in ("raw", "same_line"):
        by = defaultdict(Counter)
        for r, f, scores in triples:
            y = labels(r if kind == "raw" else fresh(r, ctx, 0)) * f.free
            if not y.sum():
                continue
            for name, v in scores.items():
                by[f.group][name] += y @ mid_score(f, v)
            by[f.group]["n"] += int(y.sum())
        weights = np.array([d["n"] for d in by.values()])
        sample = rng_for("study", "paired").integers(len(by), size=(20000, len(by)))
        for name in scores:
            delta = np.array([(d[primary] - d[name]) / d["n"] for d in by.values()])
            boot = delta[sample].mean(axis=1)
            out.append(
                {
                    "variant": kind,
                    "vs": name,
                    "groups": len(by),
                    "wins": int((delta > 1e-9).sum()),
                    "losses": int((delta < -1e-9).sum()),
                    "macro_diff": delta.mean(),
                    "micro_diff": np.average(delta, weights=weights),
                    "q025": np.quantile(boot, 0.025),
                    "q975": np.quantile(boot, 0.975),
                }
            )
    write("paired.csv", out)


def run():
    fixed = frozen()
    rows = read()
    ctx = contexts(rows)
    methods = [
        fixed["primary"],
        "mix/none-cited-s-0.5",
        "learn/history-r100.0-c0.5",
        "learn/both-r100.0-c0.5",
        "walk/ppr0.35-delta-c0.5",
        "field/prod-s-0.5",
        "pair/history-w0.25-c1.0",
        "walk/rw3-delta-c0.5",
        "walk/heat8.0-uniform-c0.5",
    ]
    triples = rankings(rows, names=methods)
    baseline(triples)
    reweight(triples, ctx)
    censored(triples, ctx, fixed["primary"])
    paired(triples, ctx, fixed["primary"])


if __name__ == "__main__":
    run()
