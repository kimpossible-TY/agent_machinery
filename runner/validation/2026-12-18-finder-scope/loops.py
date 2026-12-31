"""Supplement: same-run, explicit FIX_LOOP steps with separate clean Git evidence.

Some older workers overwrote the previous patch. These records are NEVER
combined with the matched-patch primary sample or used to retrain a policy.
"""

import json
import sqlite3
from collections import Counter, defaultdict

import numpy as np
from evaluate import coverage, frozen
from extract import Snapshot, citations, transition
from policies import Frame, rng_for
from sources import LIMITS, STATE, ancestor, paths, reviews
from study import CACHE, hard, labels, mid_score, read, write


def get_data():
    db = sqlite3.connect((STATE / "runner.sqlite3").as_uri() + "?mode=ro", uri=True)
    db.execute("pragma query_only=on")
    gates = defaultdict(list)
    for run, gid, raw in db.execute(
        """
        SELECT run_id,id,result_json FROM step_attempts
        WHERE step_name='gate' AND id<=? ORDER BY id""",
        (LIMITS["lg"],),
    ):
        checks = (json.loads(raw or "{}") or {}).get("checks", {})
        if not isinstance(checks, dict):
            continue
        status = checks.get("repo_status") or {}
        report = (checks.get("verifying") or {}).get("code-reviewer") or {}
        if status.get("dirty") is False and report.get("checked_sha") == status.get(
            "head"
        ):
            gates[run].append((gid, status["head"]))
    fix = defaultdict(set)
    for run, gid in db.execute(
        "select run_id,attempt_id from transition_events where to_state='FIX_LOOP'"
    ):
        fix[run].add(gid)
    db.close()
    by_run = defaultdict(list)
    for r in reviews("lg", Counter()):
        by_run[r.run].append(r)
    records = []
    snap = Snapshot("lg")
    for run, rs in by_run.items():
        if len(rs) < 2 or not fix[run]:
            continue
        prior, refs, changes = [], {}, {}
        for i, r in enumerate(rs):
            if prior and (
                prior[-1].base != r.base
                or prior[-1].finished > r.started
                or prior[-1].head == r.head
                or not ancestor("lg", prior[-1].head, r.head)
            ):
                prior = []
            gate = next(
                (
                    gid
                    for gid, head in gates[run]
                    if head == r.head
                    and gid > r.id
                    and (i + 1 == len(rs) or gid < rs[i + 1].id)
                ),
                None,
            )
            if gate is None:
                prior = []
                continue
            refs[r.id] = citations(r, snap.load(r.head, r.files))
            if prior:
                changes[r.id] = set(paths("lg", prior[-1].head, r.head))
                t = transition(snap, prior, r, refs, changes)
                t["matched_now"] = r.matched == "match"
                records.append(t)
            prior = prior + [r] if gate in fix[run] else []
    (CACHE / "loops.json").write_text(json.dumps(records, sort_keys=True))
    return records


def evaluate():
    fixed = frozen()
    primary = {(r["group"], r["id"]) for r in read()}
    rows = get_data()
    names = [
        fixed["primary"],
        "mix/none-cited-s-0.5",
        "walk/ppr0.35-delta-c0.5",
        "static/hop1",
        "simple/code",
        "random/order",
    ]
    details, out = [], []
    for r in rows:
        f = Frame(r)
        y = labels(r)
        b = labels(r, {"BLOCKER"})
        details.append(
            {
                "group": f.group,
                "id": r["id"],
                "parent": r["prior_id"],
                "head": r["head"],
                "files": f.n,
                "matched_now": r["matched_now"],
                "in_main": (r["group"], r["id"]) in primary,
                "anchors": int(y.sum()),
                "residual": int(y[f.free].sum()),
                "blockers": int(b.sum()),
                "residual_blockers": int(b[f.free].sum()),
            }
        )
    write("loop_steps.csv", details)
    for label, chosen in [
        ("all", rows),
        ("matched_now", [r for r in rows if r["matched_now"]]),
        ("8plus", [r for r in rows if len(r["files"]) >= 8]),
    ]:
        for name in names:
            area = 0.0
            n = 0
            spent = defaultdict(lambda: np.zeros(10))
            for r in chosen:
                f = Frame(r)
                v = dict(f.rules())[name]
                y = labels(r) * f.free
                area += mid_score(f, v) @ y
                n += int(y.sum())
                for budget in (0, 25, 50, 75, 100):
                    repeats = (
                        64
                        if budget not in (0, 100) and len(set(v[f.free])) < f.free.sum()
                        else 1
                    )
                    for j in range(repeats):
                        sel = hard(f, v, budget, rng_for(f.key, f"tie{j}").random(f.n))
                        spent[budget] += coverage(r, f, sel) / repeats
            for budget, c in spent.items():
                out.append(
                    {
                        "set": label,
                        "steps": len(chosen),
                        "policy": name,
                        "budget": budget,
                        "cost": c[0] / spent[100][0],
                        "anchors": c[2],
                        "blockers": c[3],
                        "residual": n,
                        "auc": area / n if n else "",
                    }
                )
    write("loop_summary.csv", out)
    for d in out:
        if d["policy"] == fixed["primary"]:
            print(d)


if __name__ == "__main__":
    evaluate()
