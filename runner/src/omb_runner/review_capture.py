"""Private Deep Review measurements. Nothing here selects, verifies or gates.

The coordinator freezes one plan per input before dispatch and projects the
actual attempts *after* the durable runner checkpoint. A failed projection
must never roll back a paid attempt or cause another call.
"""
import json
import logging
import math
import os
import sqlite3
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from . import harness_capture as harness
from . import review_graph, review_shadow, review_tokens
from .process_groups import terminate_process_group
from .review_locations import Resolver

LOG = logging.getLogger(__name__)
MEASURES = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_tokens",
            "reasoning_tokens", "reported_cost_usd")
SCHEMA = """
CREATE TABLE IF NOT EXISTS review_rounds (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    role TEXT NOT NULL,
    project_key TEXT NOT NULL,
    pr INTEGER,
    lineage_key TEXT NOT NULL,
    previous_id INTEGER REFERENCES review_rounds(id),
    base_sha TEXT NOT NULL, head_sha TEXT NOT NULL, candidate_sha TEXT NOT NULL,
    identity_sha256 TEXT NOT NULL, fingerprint TEXT NOT NULL,
    contract_sha256 TEXT NOT NULL, policy_sha256 TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL, patch_sha256 TEXT NOT NULL, paths_sha256 TEXT NOT NULL,
    patch_name TEXT NOT NULL, paths_name TEXT NOT NULL, truncated INTEGER NOT NULL,
    snapshot_matched INTEGER NOT NULL, measurement_error TEXT, tokenizer TEXT,
    started_at INTEGER NOT NULL, finished_at INTEGER, completion_seq INTEGER,
    status TEXT NOT NULL, verdict TEXT, final_attempt_id INTEGER REFERENCES step_attempts(id),
    UNIQUE(run_id, role, identity_sha256)
);
CREATE INDEX IF NOT EXISTS review_lineage ON review_rounds(lineage_key,finished_at,id);
CREATE TABLE IF NOT EXISTS review_files (
    round_id INTEGER NOT NULL REFERENCES review_rounds(id) ON DELETE CASCADE,
    path TEXT NOT NULL, ordinal INTEGER NOT NULL, kind TEXT NOT NULL,
    cumulative INTEGER NOT NULL, mandatory INTEGER NOT NULL,
    change TEXT, rename_peer TEXT, delta_change TEXT, delta_rename_peer TEXT,
    base_oid TEXT, previous_oid TEXT, candidate_oid TEXT,
    patch_tokens INTEGER, delta_tokens INTEGER,
    PRIMARY KEY(round_id,path), UNIQUE(round_id,ordinal)
);
CREATE TABLE IF NOT EXISTS review_attempts (
    attempt_id INTEGER PRIMARY KEY REFERENCES step_attempts(id),
    round_id INTEGER NOT NULL REFERENCES review_rounds(id) ON DELETE CASCADE,
    role TEXT NOT NULL, number INTEGER NOT NULL, executor TEXT, status TEXT NOT NULL,
    started_at INTEGER NOT NULL, finished_at INTEGER, verdict TEXT,
    request_count INTEGER NOT NULL, usage_source TEXT, coverage TEXT NOT NULL,
    input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER,
    cache_write_tokens INTEGER, reasoning_tokens INTEGER, reported_cost_usd REAL
);
CREATE INDEX IF NOT EXISTS review_attempt_round ON review_attempts(round_id);
CREATE TABLE IF NOT EXISTS finding_observations (
    attempt_id INTEGER NOT NULL REFERENCES review_attempts(attempt_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, text_sha256 TEXT NOT NULL, duplicate_of INTEGER,
    severity TEXT NOT NULL, unresolved_reason TEXT,
    PRIMARY KEY(attempt_id,ordinal)
);
CREATE TABLE IF NOT EXISTS finding_locations (
    attempt_id INTEGER NOT NULL, finding_ordinal INTEGER NOT NULL, ordinal INTEGER NOT NULL,
    path TEXT, line INTEGER, representative INTEGER NOT NULL, confidence TEXT, unresolved_reason TEXT,
    PRIMARY KEY(attempt_id,finding_ordinal,ordinal),
    FOREIGN KEY(attempt_id,finding_ordinal) REFERENCES finding_observations(attempt_id,ordinal) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS shadow_plans (
    round_id INTEGER PRIMARY KEY REFERENCES review_rounds(id) ON DELETE CASCADE,
    version TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
    input_sha256 TEXT NOT NULL, graph_sha256 TEXT, plan_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shadow_scores (
    round_id INTEGER NOT NULL REFERENCES shadow_plans(round_id) ON DELETE CASCADE,
    path TEXT NOT NULL, weight REAL NOT NULL, history REAL NOT NULL, history_norm REAL NOT NULL,
    ppr REAL NOT NULL, ppr_norm REAL NOT NULL, score REAL NOT NULL, history_score REAL NOT NULL, rank INTEGER,
    PRIMARY KEY(round_id,path),
    FOREIGN KEY(round_id,path) REFERENCES review_files(round_id,path) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS review_capture_failures (
    run_id TEXT NOT NULL, at INTEGER NOT NULL, phase TEXT NOT NULL, code TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Binding:
    """Transient lookup data only. Never added to a prompt, context or event."""
    round_id: int
    resolver: Resolver


def install(conn):
    try:
        conn.executescript(SCHEMA)
    except sqlite3.Error as exc:
        LOG.warning("Review capture schema unavailable (%s)", type(exc).__name__)


def _missing(conn, run_id, now, phase, exc):
    code = type(exc).__name__
    LOG.warning("Review capture incomplete: %s (%s)", phase, code)
    if conn.in_transaction:
        return
    try:
        conn.execute("INSERT INTO review_capture_failures VALUES (?,?,?,?)", (run_id, now, phase, code))
    except sqlite3.Error:
        # Even the optional failure table can be unavailable on a full disk.
        pass


def _analyze(request, timeout):
    env = {
        "PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
    }
    script = Path(__file__).resolve().with_name("review_worker.py")
    with subprocess.Popen(
        [sys.executable, "-IB", str(script)], cwd=script.parent, env=env, start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            output, _ = proc.communicate(json.dumps(request).encode(), timeout=timeout)
        except subprocess.TimeoutExpired:
            terminate_process_group(proc, grace_sec=0.25)
            return {"error": "analysis_timeout"}
        except BaseException:
            terminate_process_group(proc, grace_sec=0.25)
            raise
        if proc.returncode:
            return {"error": "analysis_failed"}
        return json.loads(output)


def _prior(conn, lineage, now):
    # A skipped synthesis is a fallback only. Keep the first complete result
    # per head so later repeats cannot replace its evidence in a child's history.
    return [tuple(r) for r in conn.execute("""
        SELECT id, head_sha FROM (
          SELECT id,head_sha,finished_at,
                 row_number() OVER (
                     PARTITION BY head_sha ORDER BY status='synth_skipped',finished_at,id
                 ) AS occurrence
          FROM review_rounds WHERE lineage_key=? AND snapshot_matched=1 AND finished_at<=?
          AND status IN ('complete','synth_skipped')
        ) WHERE occurrence=1 ORDER BY finished_at DESC,id DESC LIMIT 1024""", (lineage, now))]


def _history(conn, previous, paths):
    # Follow only the already-frozen chain, one vote per round and cited path.
    rows = conn.execute("""
        WITH RECURSIVE prior(id,depth) AS (
            SELECT ?,0 UNION ALL
            SELECT r.previous_id,p.depth+1 FROM review_rounds r JOIN prior p ON p.id=r.id
            WHERE r.previous_id IS NOT NULL AND r.previous_id<r.id
        )
        SELECT DISTINCT p.depth,l.path FROM prior p JOIN review_rounds r ON r.id=p.id
        JOIN finding_observations f ON f.attempt_id=r.final_attempt_id
        JOIN finding_locations l ON l.attempt_id=f.attempt_id AND l.finding_ordinal=f.ordinal
        WHERE r.status='complete' AND f.severity IN ('BLOCKER','SHOULD_FIX')
        AND l.path IS NOT NULL ORDER BY p.depth,l.path""", (previous,))
    history = defaultdict(float)
    for depth, path in rows:
        if path in paths:
            history[path] += review_shadow.DECAY ** depth
    return dict(history)


def _plan(conn, identity, data, files):
    previous = data.get("previous_id")
    graph = data.get("graph_sha256")
    history, scores = {}, {}
    reason = data.get("error")
    if not data.get("matched"):
        status = "unmeasured"
    elif previous is None:
        status, reason = "baseline", "no_verified_predecessor"
    elif reason:
        status = "unmeasured"
    else:
        current = {p: f for p, f in files.items() if f["cumulative"]}
        history = _history(conn, previous, current)
        scores = review_shadow.score(current, history, data["walk"])
        status = "ranked"
    inputs = harness.digest([identity, graph, history, files])
    version = review_shadow.VERSION
    fingerprint = harness.digest([version, status, reason, inputs, scores])
    return (version, status, reason, inputs, graph, fingerprint), scores


def freeze(conn, config, run, ctx, spec, bundle, identity, now):
    """Called by the coordinator only. Failures cannot suppress a verifier."""
    if conn is None or not config.review_capture:
        return None
    try:
        return _freeze(conn, config, run, ctx, spec, bundle, identity, now)
    except Exception as exc:  # noqa: BLE001 - optional instrumentation boundary
        _missing(conn, run["run_id"], now, "prepare", exc)
        return None


def _freeze(conn, config, run, ctx, spec, bundle, identity, now):
    if conn.in_transaction:
        raise RuntimeError("review_projection_inside_checkpoint")
    run_id, role = run["run_id"], spec["role"]
    base, candidate, fingerprint, contract, diff, patch, paths = identity
    merge = ctx.get("merge_candidate") or {}
    head = merge.get("head_sha", candidate)
    policy = merge.get("policy_sha256") or harness.digest(ctx.get("verification_policy") or spec)
    pr = ctx.get("deliver_pr")
    repository = ctx.get("deliver_repository")
    project = harness.digest(["github", repository.casefold()] if repository else
                             ["local", run.get("canonical_repo_root") or run["repo_root"]])
    # A local merge without a known PR cannot prove cross-run PR identity.
    lineage = harness.digest([project, pr, base, role, bool(merge), run_id if merge and not pr else None])
    key = harness.digest([lineage, head, spec, policy, identity])
    existing = conn.execute("SELECT id,status FROM review_rounds WHERE run_id=? AND role=? AND identity_sha256=?",
                            (run_id, role, key)).fetchone()
    # A process upgraded or re-enabled partway through a review cannot retroactively
    # freeze a plan for Finders that have already run.
    resumed = bool(ctx["verifier_substeps"][role].get("finders"))
    cache = review_tokens.cache_path()
    request = {
        "root": str(Path(run["repo_root"]).resolve()), "candidate": candidate, "head": head,
        "base": base, "paths": paths, "diff_sha256": diff, "fingerprint": fingerprint,
        "prior": [] if existing else _prior(conn, lineage, now), "resume": bool(existing),
        # A standalone `review --stage merge` can have just a candidate and
        # trusted base, without an identified GitHub head or PR.
        "merge": bool(merge.get("head_sha")), "merge_diff": bool(merge),
        "finder_shadow": config.finder_shadow and not resumed,
        "cache": str(cache) if cache else None,
    }
    try:
        data = _analyze(request, config.review_capture_timeout_sec)
    except Exception:  # noqa: BLE001 - retain the manifest even if the worker fails
        data = {"error": "analysis_failed"}
    resolver = Resolver(paths, data.get("tree"))
    if existing:
        # A repair can return to a previously abandoned input, or retry one
        # that produced no verdict. Reuse the original pre-dispatch plan.
        # Once accepted, the first completion remains the historical label.
        if existing["status"] != "pending":
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                _supersede(conn, run_id, role, now)
                conn.execute("""UPDATE review_rounds SET status='pending',finished_at=NULL,
                                completion_seq=NULL,verdict=NULL,final_attempt_id=NULL
                                WHERE id=? AND status IN ('superseded','unverified','incomplete','interrupted')""",
                             (existing["id"],))
        return Binding(existing["id"], resolver)
    files = data.get("files") or {
        p: {"kind": review_graph.category(p), "mandatory": True, "cumulative": True} for p in paths
    }
    names = [*paths, *sorted(files.keys() - set(paths))]
    plan = None
    if config.finder_shadow:
        if resumed:
            data = {**data, "error": "late_capture", "matched": False}
        try:
            plan = _plan(conn, key, data, files)
        except Exception:  # noqa: BLE001 - retain the observed review when ranking fails
            data["error"] = "ranking_failed"
            plan = _plan(conn, key, data, files)
    tokenizer = None
    if paths and all(files[p].get("patch_tokens") for p in paths):
        tokenizer = f"o200k_base/tiktoken-{review_tokens.VERSION}"
    # No worker, Git, or tokenization while holding a write transaction.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _supersede(conn, run_id, role, now)
        row = conn.execute("""
            INSERT INTO review_rounds(run_id,role,project_key,pr,lineage_key,previous_id,base_sha,head_sha,
                candidate_sha,identity_sha256,fingerprint,contract_sha256,policy_sha256,diff_sha256,patch_sha256,
                paths_sha256,patch_name,paths_name,truncated,snapshot_matched,measurement_error,tokenizer,started_at,status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending')""", (
            run_id, role, project, pr, lineage, data.get("previous_id"), base, head, candidate, key,
            fingerprint, contract, policy, diff, patch, bundle["paths_sha256"], bundle["diff_path"].name,
            bundle["paths_file"].name, bundle["file_truncated"], bool(data.get("matched")),
            data.get("error"), tokenizer, now,
        ))
        round_id = row.lastrowid
        columns = ("kind", "cumulative", "mandatory", "change", "rename_peer", "delta_change",
                   "delta_rename_peer", "base_oid", "previous_oid", "candidate_oid", "patch_tokens", "delta_tokens")
        conn.executemany("INSERT INTO review_files VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         [(round_id, p, i, *(files[p].get(k) for k in columns)) for i, p in enumerate(names)])
        if plan:
            summary, scores = plan
            conn.execute("INSERT INTO shadow_plans VALUES (?,?,?,?,?,?,?)", (round_id, *summary))
            fields = ("weight", "history", "history_norm", "ppr", "ppr_norm", "score", "history_score", "rank")
            conn.executemany("INSERT INTO shadow_scores VALUES (?,?,?,?,?,?,?,?,?,?)",
                             [(round_id, p, *(s[k] for k in fields)) for p, s in scores.items()])
    return Binding(round_id, resolver)


def _supersede(conn, run_id, role, now):
    conn.execute("""UPDATE review_rounds SET status='superseded',finished_at=?
                    WHERE run_id=? AND role=? AND status='pending'""", (now, run_id, role))


def usage_summary(raw):
    requests = [harness._request(item) for item in raw]
    rows = [req["usage"] for req in requests if req and req["usage"]]
    sources = sorted({r["source"] for r in rows})
    complete = len(rows) == len(requests) and all(r["coverage"] == "full_stream" for r in rows)
    coverage = ("full_stream" if complete else "partial_stream") if rows else "missing"
    values = []
    for key in MEASURES:
        known = [row[key] for row in rows if row[key] is not None]
        total = math.fsum(known) if key == "reported_cost_usd" else sum(known)
        values.append(total if known and len(known) == len(requests) and total < 2**63 else None)
    return len(requests), ",".join(sources) or None, coverage, *values


def _observations(records, ids):
    """Finish path resolution before taking SQLite's single writer lock."""
    for rec, attempt_id in zip(records, ids, strict=True):
        if rec.review is None:
            continue
        result = rec.result_json if isinstance(rec.result_json, dict) else {}
        findings = list(rec.review.resolver.observations(result.get("findings") or []))
        yield rec, attempt_id, result.get("verdict"), usage_summary(rec.request_metadata), findings


def _record(conn, run_id, ctx, observations, seq, now, terminal):
    completed = {}
    for rec, attempt_id, verdict, usage, findings in observations:
        round_id = rec.review.round_id
        role, _, lens = rec.step_name.removeprefix("verify:").rpartition(":")
        inserted = conn.execute("""
            INSERT INTO review_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(attempt_id) DO NOTHING""", (
            attempt_id, round_id, lens, rec.attempt, rec.executor, rec.status,
            rec.started_at, rec.finished_at, verdict, *usage,
        ))
        if not inserted.rowcount:
            continue
        for index, text_hash, duplicate, severity, reason, sites in findings:
            conn.execute("INSERT INTO finding_observations VALUES (?,?,?,?,?,?)",
                         (attempt_id, index, text_hash, duplicate, severity, reason))
            conn.executemany("INSERT INTO finding_locations VALUES (?,?,?,?,?,?,?,?)",
                             [(attempt_id, index, n, *site) for n, site in enumerate(sites)])
        completed.setdefault((round_id, role), None)
        if lens == "synth" and rec.status == "ok":
            completed[round_id, role] = attempt_id
    for (round_id, role), synth in completed.items():
        result = (ctx.get("verification_results") or {}).get(role)
        if not result:
            continue
        verdict = result.get("verdict")
        if verdict == "pass" and result.get("unverified_items"):
            status = "unverified"
        elif verdict not in ("pass", "fail"):
            status = "unverified" if verdict == "unverified" else "incomplete"
        elif synth:
            status = "complete"
        elif result.get("synthesizer_skipped"):
            status = "synth_skipped"
        else:
            status = "incomplete"
        conn.execute("""UPDATE review_rounds SET status=?,verdict=?,finished_at=?,completion_seq=?,final_attempt_id=?
                        WHERE id=? AND run_id=? AND status='pending'""",
                     (status, verdict, now, seq, synth, round_id, run_id))
    if terminal:
        conn.execute("""UPDATE review_rounds SET status='interrupted',finished_at=?,completion_seq=?
                        WHERE run_id=? AND status='pending'""", (now, seq, run_id))


def record_step(conn, run_id, ctx, records, ids, seq, now, terminal):
    try:
        if not any(rec.review for rec in records) and (not terminal or not conn.execute(
            "SELECT 1 FROM review_rounds WHERE run_id=? AND status='pending'", (run_id,)
        ).fetchone()):
            return
        observations = list(_observations(records, ids))
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _record(conn, run_id, ctx, observations, seq, now, terminal)
    except Exception as exc:  # noqa: BLE001 - the primary checkpoint has already committed
        _missing(conn, run_id, now, "attempts", exc)
