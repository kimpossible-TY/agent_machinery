"""Post-hoc floor check. Use replicated synthetic effort labels only, never reader data."""
from argparse import ArgumentParser
from collections import Counter
from itertools import product

from verify import folder, load, MANUSCRIPTS
from math_runner.personalize import scores
from math_runner.study.active import model, plans
from math_runner.study.corpus.verify import require
from math_runner.study.files import digest
from math_runner._publish import json_bytes, publish_bytes


def simulation(tag):
    designs = {}
    for family in MANUSCRIPTS:
        # Only rendered covariates are used. Ignore the decision, posterior and topic responses.
        plan = load(folder(tag + "-" + family) / "plan.json")
        designs[family] = {op: row["design"] for op, row in plan["candidates"].items()}
        require(set(designs[family]) == {"original", "bridge", "recall", "cue"}, "Incomplete example")
    actions = {k: model.prepare(dict(operation=k, load=.45, extra=extra, distance=.60, seconds=30))
               for k, extra in (("original", 0), ("bridge", .06))}
    cases = []
    totals = Counter()
    for base, variant in product(model.OUTCOMES, repeat=2):
        weights = model.PRIOR
        profile = dict(original=base, bridge=variant)
        for _ in range(4):
            for op, action in actions.items():
                m, v = profile[op]
                weights = model.update(weights, action, dict(mental=model.LABELS[m], visual=model.LABELS[v]))
        evidence = {"support": dict.fromkeys(actions, 4),
                    "burden_quarters": {k: 4*sum(labels) for k, labels in profile.items()}}
        gap = (sum(base) - sum(variant)) / 4
        group = "lower" if gap > 0 else "equal" if gap == 0 else "higher"
        for fam, covariates in designs.items():
            result = scores.evaluate(weights, evidence, covariates, {k: {"ok": True} for k in covariates})
            row, = (r for r in result["comparisons"] if r["operation"] == "bridge")
            require(row["reported_gap"] == gap and row["supported"], "Check reported differences")
            before, after = result["model_only_choice"], result["choice"]
            require(before in actions and after == (before if gap > 0 else "original"),
                    "An unsupported choice survived or a new one was promoted")
            if base == variant == (0, 0):
                require(before == "bridge" and after == "original", "Missing floor control")
            if base == (2, 2) and variant == (0, 0):
                require(before == after == "bridge", "Missing sensitivity control")
            totals[group + "_cases"] += 1
            totals[group + "_model_suggestions"] += int(before != "original")
            totals[group + "_guarded_suggestions"] += int(after != "original")
            cases.append(dict(family=fam, base=base, variant=variant, lower=row["lower"],
                              gap=gap, before=before, after=after))
    require(len(cases) == 81 * len(designs), "Incomplete outcome grid")
    return plans.seal(dict(synthetic=True, covariates=digest(designs), cases=cases, totals=dict(totals)))


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--tag", required=True)
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    report = simulation(args.tag)
    out = folder(args.tag + "-sensitivity.json")
    if args.replay:
        require(json_bytes(load(out)) == json_bytes(report), "Changed synthetic result")
    else:
        publish_bytes(out, json_bytes(report))
    print(report["totals"])
