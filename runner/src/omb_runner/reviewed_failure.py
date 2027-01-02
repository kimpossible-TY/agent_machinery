"""Validate negative reviews for strictly separate repair and timeout handoff decisions.

Reconstruct the failure from the original reviewer's database and artifacts.
Never import reviewer code, resume either source, or mint a new test ticket.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3

from . import (delivery_recheck as rr, incomplete_review as timeout, pr_publication,
               store, trusted_review)
from .delivery_recheck import _hash, _need
from .merge_contract import digest, repair_review
from .sqlite_readonly import open_reader


def _file(path, directory):
    _need(path.parent == directory and path.is_file() and path.resolve(strict=True) == path
          and 0 < path.stat().st_size <= 4 * 1024 * 1024, "missing or relocated review evidence")
    return path.read_bytes()


def _completed_stage(attempts, stage, candidate):
    steps = [a for a in attempts if a["step_name"] == "verify:code-reviewer:" + stage]
    _need(steps and sum(a["status"] == "ok" for a in steps) == 1, "missing or repeated review stage")
    step = steps[-1]
    proof = step["result"]
    # The step identifies the role. The display label may be localized.
    _need(step["status"] == "ok" and step["exit_code"] == 0 and isinstance(proof, dict)
          and isinstance(proof["role"], str) and proof["role"].strip()
          and proof["checked_sha"] == candidate and proof["verdict"] in ("pass", "fail"),
          "incomplete reviewer decision")
    return step


def _reviews(directory, attempts, worker, target):
    """All three successful CLI calls must have a complete verdict on this exact candidate."""
    ctx = worker["context"]
    final = ctx["verification_results"]["code-reviewer"]
    finders = ctx["verifier_substeps"]["code-reviewer"]["finders"]
    candidate = target["candidate"]
    _need(final["verdict"] == "fail" and final["checked_sha"] == candidate and not final["unverified_items"]
          and final["findings"] and not final.get("synthesizer_skipped")
          and set(finders) == {"finder1", "finder2"}, "expected a completed negative deep review")
    roles = {}
    for stage in ("finder1", "finder2", "synth"):
        step = _completed_stage(attempts, stage, candidate)
        proof = step["result"]
        _need(not proof["unverified_items"] and proof["evidence"]
              and (proof["verdict"] == "fail") == bool(proof["findings"]), "incomplete reviewer decision")
        path = Path(step["stdout_log_path"])
        _need(path.name.startswith("verify_code-reviewer_" + stage + "-") and path.name.endswith(".stdout.log"),
              "unexpected review output path")
        message = path.with_name(path.name.removesuffix(".stdout.log") + ".last-message.json")
        raw = _file(message, directory / "logs")
        _need(json.loads(raw) == proof, "review output changed")
        if stage == "synth":
            _need(proof["verdict"] == "fail" and all(s in final["findings"] for s in proof["findings"]),
                  "no corresponding final findings")
        else:
            _need(finders[stage] == proof, "reviewer checkpoint mismatch")
        roles[stage] = dict(verdict=proof["verdict"], findings=len(proof["findings"]), sha256=_hash(raw))

    return dict(roles=roles, findings=len(final["findings"]), findings_sha256=digest(final["findings"]),
                report_sha256=_report(directory, worker, target))


def _report(directory, worker, target):
    from .verifiers import report_directory
    ctx = worker["context"]
    final = ctx["verification_results"]["code-reviewer"]
    candidate = target["candidate"]
    report = directory / "reports/code-review-deep.md"
    body = _file(report, directory / "reports")
    specs = [s for s in ctx["verification_plan"]["verification_specs"]
             if s["role"] == "code-reviewer" and s["strategy"] == "code-review-deep"]
    _need(len(specs) == 1, "missing deep review specification")
    snapshot = report_directory(directory, worker, specs[0]) / report.name
    # Older pinned workers recorded only the report path. A snapshot receipt
    # must match the exact role, retry and revision, including its display copy.
    if str(snapshot) in final["evidence"]:
        _need(body == _file(snapshot, snapshot.parent), "review report differs from snapshot")
    else:
        _need(str(report) in final["evidence"] and not (report.parent / "snapshots").exists(),
              "missing role-specific review report")
    _need(candidate.encode() in body and all(s.encode() in body for s in final["findings"])
          and all(s.encode() in body for s in final["unverified_items"]),
          "missing revision-bound review report")
    return _hash(body)


def _worker(config, run, item, target, logs):
    ctx = run["context"]
    result = ctx["trusted_result"]
    directory = rr._dir(config, run["run_id"], ctx["trusted_review_id"])
    if ctx["deliver_repository"] == pr_publication.PROJECT:
        runtime = directory / "runtime"
        _need(runtime.is_dir() and not runtime.is_symlink(), "missing original reviewer")
    _, revision = trusted_review._runtime(ctx, directory, target["base"])
    _need(revision == ctx["trusted_runner_sha"], "reviewer changed")
    fresh = rr._evidence(config, run, ctx, replay=True)
    prior = deepcopy(item["evidence"]["suites"])
    prior[item["evidence"]["index"]]["tests"] = item["expected_tests"]
    _need(fresh["decision"] == "passed" and rr._match_counts(prior, fresh["suites"])
          and [s["log_sha256"] for s in fresh["suites"]] == logs, "preflight result or coverage changed")

    worker, attempts, events = _worker_records(directory, result, target)
    return dict(preflight=fresh, worker_sha256=digest([worker, attempts, events]),
                **_reviews(directory / "runs" / result["run_id"], attempts, worker, target))


def _worker_records(directory, result, target):
    gate = result["gate_summary"]
    path = directory / "review.sqlite3"
    _need(path.is_file() and not path.is_symlink(), "missing review database")
    worker_id = result["run_id"]
    with closing(open_reader(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        worker = store.load_run(db, worker_id)
        attempts = store.list_step_attempts(db, worker_id)
        events = store.list_transition_events(db, worker_id)
    wc = worker["context"]
    pre = wc["verification_preflight"]
    _need(worker["state"] == result["state"] == "BLOCKED" and not worker["owner_pid"] and not worker["heartbeat_at"]
          and worker["current_sha"] == target["candidate"] and worker["base_sha"] == target["base"]
          and all(worker[k] == result[k] for k in ("current_sha", "base_sha", "repo_root"))
          and Path(worker["repo_root"]) == directory.parent.parent / "candidate-ro" and wc.get("review_only")
          and all(wc[k] == result[k] for k in ("merge_candidate", "gate_summary", "verification_plan",
                                               "verification_results"))
          and pre["dirty"] is False and pre["fingerprint"] == _hash(b"") and pre["failures"] == []
          and pre["base_sha"] == target["base"] and pre["candidate_sha"] == target["candidate"]
          and pre["results"] == gate["checks"]["verification"]
          and pre["invariant_results"] == gate["checks"]["repo_invariants"], "worker mismatch")
    tests = [a for a in attempts if a["step_name"] == "verify:preflight"]
    _need(events and len(tests) == 1 and tests[0]["result"] == pre and tests[0]["status"] == "ok"
          and tests[0]["exit_code"] == 0 and attempts[-1]["step_name"] == "gate"
          and attempts[-1]["result"] == gate and attempts[-1]["status"] == "failed"
          and events[-1]["to_state"] == "BLOCKED", "missing completed worker decisions")
    return worker, attempts, events


def repair_evidence(config, run, ctx):
    """Prove a bounded repair from successful review calls with outstanding checks.

    This is local evidence for the owner. It is never a status receipt, a new
    credit or permission to reuse a review after a push.
    """
    from .verifiers import merge_findings as findings
    from .preflight import finder_results_current, verification_result_current

    _need(run["authorized"] and ctx.get("delivery_generation") and ctx.get("deliver_mode")
          and ctx.get("managed_delivery") and not ctx.get("dry_run")
          and ctx.get("deliver_no_fix") is False and not ctx.get("review_only")
          and not any(ctx.get(k) for k in ("verification_only_recheck", "active_preflight_recheck",
              "pending_preflight_recheck", "reviewed_repair", "prepush_supplement",
              "deliver_pending_base_merge_sha", "deliver_unpushed_fix_sha", "deliver_pending_push_sha")),
          "not an ordinary authorized delivery repair")
    target = trusted_review.subject(ctx)
    result = ctx["trusted_result"]
    preview = ctx["trusted_preview"]
    final = repair_review(ctx["trusted_exit_code"], result, preview, **target)
    directory = rr._dir(config, run["run_id"], ctx["trusted_review_id"])
    worker, attempts, events = _worker_records(directory, result, target)
    wc = worker["context"]
    paths = preview["verification_plan"]["changed_paths"]
    substeps = wc["verifier_substeps"]["code-reviewer"]
    _need(verification_result_current(wc, final) and finder_results_current(wc, substeps)
          and isinstance(paths, list) and paths and all(isinstance(p, str) and p for p in paths)
          and final["changed_files_count"] == len(paths)
          and (run["base_sha"], ctx["deliver_current_head_sha"], run["current_sha"]) ==
              (target["base"], target["head"], target["candidate"]), "review scope changed")
    stages = {}
    for role in ("finder1", "finder2", "synth"):
        proof = _completed_stage(attempts, role, target["candidate"])["result"]
        _need(not proof.get("incomplete_reason") and not proof.get("synthesizer_skipped")
              and all(isinstance(proof[k], list) and all(isinstance(s, str) and s.strip() for s in proof[k])
                      for k in ("findings", "evidence", "unverified_items"))
              and not findings._missing_evidence_paths(proof["evidence"], set(paths)),
              "incomplete or stale review stage")
        stages[role] = proof
    synth = stages["synth"]
    _need(synth["verdict"] == "fail" and all(s in final["findings"] for s in synth["findings"])
          and substeps["finders"] == {k: stages[k] for k in ("finder1", "finder2")}
          and final["unverified_items"] == findings.collect_unverified_items(
              (k, stages[k]) for k in ("synth", "finder1", "finder2")),
          "unverified review provenance")
    confirmed = findings.corroborated_findings(stages, set(paths))
    _need(confirmed, "no corroborated candidate defect")
    report = _report(directory / "runs" / result["run_id"], worker, target)
    suites = [rr._suite(config, directory, result["run_id"], row)
              for row in result["gate_summary"]["checks"]["verification"]]
    return dict(review=ctx["trusted_review_id"], target=target, worker=result["run_id"],
                review_sha256=digest(["repair_only", target, preview, result, worker, attempts, events, report, suites]),
                findings=confirmed, unverified_items=final["unverified_items"])


def source(conn, config, run, pins):
    """Require the terminal recheck, not a generic failure, a test failure, or an unverified item."""
    from . import timeout_handoff
    ctx = run["context"]
    item = ctx["active_preflight_recheck"]
    _need(timeout.applies(item) and not item["source_no_fix"] and run["state"] == "BLOCKED"
          and not run["owner_pid"] and not run["heartbeat_at"] and not run["pause_reason"]
          and not conn.execute("SELECT 1 FROM resource_leases WHERE run_id=?", (run["run_id"],)).fetchone()
          and ctx["trusted_outcome"] == "failure" and ctx["trusted_exit_code"] == 1
          and ctx.get("trusted_error") == timeout.NEGATIVE_REVIEW
          and not any(ctx.get(k) for k in ("delivery_interruption", "delivery_awaiting_drive",
              "deliver_publication", "deliver_pending_push_sha", "deliver_unpushed_fix_sha",
              "deliver_pending_base_merge_sha", "pending_approval_step", "completed_preflight_recheck",
              "trusted_paused_run", "pending_preflight_recheck")), "expected completed read-only failure")
    _need(pins["run"] == run["run_id"] and pins["generation"] == ctx["delivery_generation"] > 0
          and pins["review"] == ctx["trusted_review_id"] != item["review"]
          and (pins["repo_id"], pins["pr"]) == (ctx["delivery_repo_id"], ctx["deliver_pr"])
          and (pins["base"], pins["head"], pins["candidate"]) ==
              (run["base_sha"], ctx["deliver_current_head_sha"], run["current_sha"]), "wrong review or PR")
    timeout.check(config, run, item, conn=conn)
    timeout_handoff.check_retired(config, run)
    target = trusted_review.verify_target(run, ctx)
    _need(item["target"] == target and rr._subject(ctx) == item["subject"]
          and trusted_review._binding(ctx["trusted_preview"]) == item["preview_sha256"], "unexpected review plan")
    proof = trusted_review.receipt(ctx, "failure").check(base=pins["base"], head=pins["head"],
                                                          candidate=pins["candidate"], state="failure")
    result = ctx["trusted_result"]
    gate = result["gate_summary"]
    failures = gate["failures"]
    _need(proof["review_sha256"] == pins["review_sha256"] and proof["roles"] == ["code-reviewer"]
          and ctx["gate_summary"]["failures"] == failures and len(failures) == 1
          and (failures[0]["gate"], failures[0]["role"], failures[0]["verdict"]) == ("verifying", "code-reviewer", "fail")
          and failures[0]["findings"] == ctx["verification_results"]["code-reviewer"]["findings"]
          and not failures[0]["unverified_items"], "unexpected failure receipt")

    events = store.list_transition_events(conn, run["run_id"])
    attempts = store.list_step_attempts(conn, run["run_id"])
    _need([r["reason"] for r in events[-2:]] == ["trusted_merge_review", "preflight_not_repairable"]
          and events[-1]["to_state"] == "BLOCKED" and attempts[-1]["step_name"] == "gate"
          and attempts[-1]["result"] == ctx["gate_summary"] and attempts[-1]["status"] == "failed"
          and attempts[-2]["step_name"] == "trusted_review" and attempts[-2]["exit_code"] == 1
          and attempts[-2]["result"] == dict(outcome="failure", error=None, review_id=pins["review"],
              runtime=ctx["trusted_runner_sha"], worker=result["run_id"],
              preview_sha256=digest(ctx["trusted_preview"]), result_sha256=digest(result)),
          "unconfirmed failure transition")
    return dict(pins=pins, proof=proof, subject=item["subject"], tree=item["evidence"]["tree"],
                source_sha256=digest([run, attempts, events]), recheck_sha256=digest(item),
                **_worker(config, run, item, target, pins["logs"]))
