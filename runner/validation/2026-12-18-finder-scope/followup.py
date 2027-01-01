"""Validate concentration using changes in the next reviewed snapshot as a proxy.

Never feed the next revision to a policy. Compare the OLD side of U0 hunks
to the previously cited line. A subsequent edit is not a validity label.
"""

import re
from collections import Counter, defaultdict

from evaluate import frozen
from extract import pieces
from policies import rng_for
from sources import LIMITS, paths, rows
from study import hard, labels, mid_score, rankings, read, split, targets, write

OLD = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.MULTILINE)


def nearby(patch, line, radius):
    return bool(
        line
        and any(
            int(a) - radius <= line <= int(a) + max(1, int(b or 1)) - 1 + radius
            for a, b in OLD.findall(patch)
        )
    )


def edits(triples):
    revision = {}
    for repo in LIMITS:
        for r, p in rows(repo):
            if r["step_name"].endswith("synth"):
                revision[repo, r["id"]] = (
                    r["base"],
                    (p.get("checked_sha") or "").split("..")[-1],
                )
    children = defaultdict(list)
    for r, _, _ in triples:
        children[r["group"], r["prior_id"]].append(r["id"])
    report, raw = defaultdict(Counter), defaultdict(Counter)
    for r, f, scores in triples:
        repo = f.group.split("-")[0]
        next_ids = children[f.group, r["id"]]
        cohort = split(r)
        if len(next_ids) != 1:
            raw[cohort]["excluded"] += 1
            continue
        base, head = revision[repo, r["id"]]
        _, nxt = revision[repo, next_ids[0]]
        assert head.startswith(r["head"])
        patch = dict(pieces(repo, head, nxt, True))
        names = paths(repo, base, head)
        raw[cohort]["eligible"] += 1
        for case in ("any", "file", "line5"):
            kept = []
            for t in targets(r):
                path = names[t["anchor"]]
                if (
                    case == "any"
                    or (case == "file" and path in patch)
                    or (case == "line5" and nearby(patch.get(path, b""), t["line"], 5))
                ):
                    kept.append(t)
            y = labels(dict(r, targets=kept)) * f.free
            raw[cohort][case] += len(kept)
            raw[cohort][case + "_residual"] += int(y.sum())
            for name, v in scores.items():
                d = report[cohort, case, name]
                d["area"] += y @ mid_score(f, v)
                for q in (25, 50, 75):
                    sel = hard(f, v, q, rng_for(f.key, "tie0").random(f.n))
                    d[q] += int(y[sel].sum())
    out = []
    for (cohort, case, k), d in sorted(report.items()):
        raw_d = raw[cohort]
        n = raw_d[case + "_residual"]
        out.append(
            {
                "cohort": cohort,
                "subset": case,
                "policy": k,
                "eligible": raw_d["eligible"],
                "excluded": raw_d["excluded"],
                "count": raw_d[case],
                "residual": n,
                "auc": d["area"] / n if n else "",
                "hit25": d[25],
                "hit50": d[50],
                "hit75": d[75],
            }
        )
    write("next_change.csv", out)


def fail_only(triples):
    """Perfect retrieval conditional on all cited PR files selected; never pass on prefix."""
    out = defaultdict(Counter)
    for r, f, scores in triples:
        ts = targets(r)
        for name, v in scores.items():
            for budget in (0, 25, 50, 75, 90, 100):
                sel = hard(f, v, budget, rng_for(f.key, "tie0").random(f.n))
                found = [t for t in ts if sel[t["cited"]].all()]
                for stop in ("BLOCKER", "action"):
                    early = any(
                        t["severity"] == "BLOCKER" or stop == "action" for t in found
                    )
                    for cohort in (split(r), "all"):
                        d = out[cohort, name, stop, budget]
                        d.update(
                            steps=1,
                            full=int(f.cost.sum() + f.extra),
                            prefix=int(f.cost[sel].sum() + f.extra),
                            stopped=int(early),
                            saved=int(f.cost[~sel].sum()) if early else 0,
                            deferred=(len(ts) - len(found)) if early else 0,
                            block_deferred=sum(
                                t["severity"] == "BLOCKER" and not sel[t["cited"]].all()
                                for t in ts
                            )
                            if early
                            else 0,
                        )
    write(
        "fail_only.csv",
        [
            dict(
                cohort=c,
                policy=k,
                stop=stop,
                budget=b,
                **d,
                savings=d["saved"] / d["full"],
            )
            for (c, k, stop, b), d in sorted(out.items())
        ],
    )


if __name__ == "__main__":
    fixed = frozen()
    methods = [
        fixed["primary"],
        "mix/none-cited-s-0.5",
        "walk/ppr0.35-delta-c0.5",
        "learn/history-r100.0-c0.5",
        "learn/both-r100.0-c0.5",
        "field/prod-s-0.5",
    ]
    data = rankings(read(), names=methods)
    edits(data)
    fail_only(data)
