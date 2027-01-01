"""Replay matched Git snapshots and stored Synth outputs, with no new model calls."""
import json
import math
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import sources
import study
from policies import Frame
from replay_shadow import compare_order

sys.path.insert(0, str(sources.ROOT / "runner/src"))
from omb_runner import harness_capture, review_capture, review_report, store
from omb_runner.config import RunnerConfig

SPEC = {"role": "code-reviewer", "strategy": "code-review-deep"}


def project(db, cfg, review):
    """Simulate the two coordinator boundaries in a fresh in-memory database."""
    repo, base, target = review.repo, review.base, review.head
    rid = f"{repo}-{review.id}"
    names = list(review.files)
    digest = sha256(sources.diff(repo, base, target, "--full-index")).hexdigest()
    identity = [base, target, sha256(b"").hexdigest(), "a" * 64, digest, digest, names]
    bundle = {
        "paths_sha256": harness_capture.digest(names), "paths_file": Path("mock.json"),
        "diff_path": Path("mock.patch"), "file_truncated": False,
    }
    ctx = {"verifier_substeps": {SPEC["role"]: {"finders": {}, "review_identity": identity}}}
    if repo == "pr14":
        ctx.update(deliver_pr=14, deliver_repository="fixture/runner", merge_candidate={
            "base_sha": base, "head_sha": sources.lineage(repo, target), "candidate_sha": target,
        })
    run = {"run_id": rid, "repo_root": str(sources.REPOS[repo])}
    db.execute("""INSERT INTO runs(run_id,plan_id,task_id,repo_root,base_sha,current_sha,state,
                  context_json,created_at,updated_at) VALUES (?,'offline','test',?,?,?,'VERIFYING','{}',?,?)""",
               (rid, run["repo_root"], base, target, review.started, review.finished))
    binding = review_capture.freeze(db, cfg, run, ctx, SPEC, bundle, identity, review.started)
    assert binding is not None
    ctx["verification_results"] = {SPEC["role"]: dict(review.synth)}
    attempt = store.AttemptRecord(
        step_name="verify:code-reviewer:synth", attempt=1, status="ok", started_at=review.started,
        finished_at=review.finished, result_json=review.synth, review=binding,
    )
    store.commit_step(db, rid, next_state="GATING", reason="simulation", context=ctx,
                      now=review.finished, attempt_record=attempt)
    row = db.execute("SELECT * FROM review_rounds WHERE id=?", (binding.round_id,)).fetchone()
    assert not row["measurement_error"], (rid, row["measurement_error"])
    return row


def verify(db, row, ref, primary):
    previous = db.execute("SELECT run_id FROM review_rounds WHERE id=?", (row["previous_id"],)).fetchone()
    assert previous and previous[0] == f"{row['run_id'].split('-')[0]}-{ref['prior_id']}"
    files = {f["path"]: dict(f) for f in db.execute(
        "SELECT * FROM review_files WHERE round_id=? AND cumulative=1 ORDER BY ordinal", (row["id"],))}
    scores = {s["path"]: dict(s) for s in db.execute(
        "SELECT * FROM shadow_scores WHERE round_id=?", (row["id"],))}
    frame = Frame(ref)
    assert len(files) == len(scores) == frame.n
    for i, path in enumerate(files):
        expected = ref["files"][i]
        assert expected["cost"] == files[path]["patch_tokens"]
        assert expected["delta"] == files[path]["delta_tokens"]
        assert math.isclose(scores[path]["ppr"], frame.ppr[i], abs_tol=1e-14)
        assert math.isclose(scores[path]["history"], expected["cited"], abs_tol=1e-14)
    compare_order(ref, frame, files, scores, primary)
    return len(files)


def project_series(db, cfg, series, required, counts):
    """Project every required round, but compare only histories in the original sample."""
    unverified = set()
    for parents, review in series:
        if review.id not in required:
            continue
        counts["total_rounds"] += 1
        row = project(db, cfg, review)
        reason = None
        if row["status"] == "unverified":
            unverified.add(review.id)
            reason = "unverified"
        elif row["status"] != "complete":
            raise ValueError(f"unexpected capture status {row['status']}")
        elif any(parent.id in unverified for parent in parents):
            reason = "unverified_ancestor"
        yield review, row, reason


def compare(db):
    primary = study.validated_selection()["primary"]
    expected = {(r["group"], r["id"]): r for r in study.read()}
    cfg = RunnerConfig(finder_shadow=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(store.SCHEMA_SQL + harness_capture.SCHEMA)
    review_capture.install(db)
    counts = Counter()
    results = []
    for repo in sources.REPOS:
        matched = [r for r in sources.reviews(repo, Counter()) if r.matched == "match"]
        for group, reviews in sources.groups(matched):
            series = list(sources.chains(reviews))
            required = {p.id for parents, r in series if (group, r.id) in expected for p in [*parents, r]}
            for review, row, reason in project_series(db, cfg, series, required, counts):
                ref = expected.pop((group, review.id), None)
                if ref:
                    if reason:
                        counts[reason] += 1
                        counts["excluded_files"] += len(ref["files"])
                        continue
                    counts["files"] += verify(db, row, ref, primary)
                    results.append(review_report._score(db, row, counts))
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    excluded = counts["unverified"] + counts["unverified_ancestor"]
    assert not expected and len(results) + excluded == 127
    assert counts["files"] + counts["excluded_files"] == 6027
    summary = review_report._summary(results)
    if excluded:
        return {"complete": False, "counts": counts, "comparison": None, "eligible_subset": summary}
    assert (summary["anchors"], summary["blockers"], summary["multi"]) == (349, 171, 278)
    hits = summary["orders"]["ppr"]["budgets"][50]
    assert (hits["anchors"], hits["blockers"], hits["multi"], hits["patch_tokens"]) == (332, 166, 241, 13032630)
    return {"complete": True, "counts": counts, "comparison": summary}


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Replay checks require Python assertions")
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        result = compare(conn)
        print(json.dumps(result, indent=2))
        if not result["complete"]:
            sys.exit("Incomplete comparison: unverified rounds in frozen history")
