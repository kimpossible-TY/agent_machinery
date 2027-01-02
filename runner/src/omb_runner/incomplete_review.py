"""Single-use, verification-only recovery of a trusted command deadline.

A worker with an interrupted test provides no verdict. Bind the original review,
the execution record and the existing repair ledger before offering a recheck.
"""
from __future__ import annotations

import ast
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import re
import shlex
import sqlite3

from . import (deliver, delivery_owner, delivery_recheck as rr, integrations, merge_contract as contract,
               pr_ownership as po, pr_publication, review_budget_store as funds, store, trusted_review)
from .delivery_recheck import _hash, _need
from .merge_contract import digest
from .sqlite_readonly import open_reader

KIND = "command_timeout"
NEGATIVE_REVIEW = "read-only recheck did not pass, no repair or publication allowed"


def applies(intent):
    return isinstance(intent, dict) and intent.get("kind") == KIND


def _limit(runtime):
    # The worker gets the pinned checkout and no timeout override. Read its
    # declared default as data. Never import that checkout in the controller.
    raw = (runtime / "runner/src/omb_runner/config.py").read_bytes()
    values = [node.value for cls in ast.parse(raw).body if isinstance(cls, ast.ClassDef)
              and cls.name == "RunnerConfig" for node in cls.body if isinstance(node, ast.AnnAssign)
              and isinstance(node.target, ast.Name) and node.target.id == "default_gate_timeout_sec"]
    _need(len(values) == 1 and isinstance(values[0], ast.Constant)
          and type(values[0].value) is int and values[0].value > 0, "unknown worker deadline")
    return dict(timeout_sec=values[0].value, config_sha256=_hash(raw))


def _worker(directory, result, limit):
    """Match the interrupted command against the worker's own durable attempts."""
    path = directory / "review.sqlite3"
    _need(path.is_file() and not path.is_symlink(), "missing trusted review database")
    with closing(open_reader(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        worker = store.load_run(db, result["run_id"])
        attempts = store.list_step_attempts(db, result["run_id"])
    src = worker["context"]
    gate = result["gate_summary"]
    checks = gate["checks"]
    pre = src["verification_preflight"]
    _need(worker["state"] == "BLOCKED" and not worker["owner_pid"] and not worker["heartbeat_at"]
          and all(worker[k] == result[k] for k in ("current_sha", "base_sha", "repo_root"))
          and src.get("review_only") and src.get("verification_results") == {}
          and all(src[k] == result[k] for k in ("verification_plan", "gate_summary", "merge_candidate"))
          and pre["dirty"] is False and pre["base_sha"] == result["base_sha"]
          and pre["candidate_sha"] == result["current_sha"] and pre["results"] == checks["verification"]
          and pre["invariant_results"] == checks["repo_invariants"]
          and pre["failures"] == [item for item in gate["failures"] if item["gate"] == "verification"]
          and pre["fingerprint"] == _hash(b""), "worker and command evidence disagree")
    _need([(a["step_name"], a["status"]) for a in attempts]
          == [("init", "ok"), ("verify:preflight", "blocked"), ("gate", "failed")]
          and attempts[1]["result"] == pre and attempts[1]["exit_code"] == 1
          and attempts[2]["result"] == gate and attempts[2]["exit_code"] == 1,
          "expected a single preflight before model dispatch")
    attempt = attempts[1]
    seconds = attempt["finished_at"] - attempt["started_at"]
    _need(seconds >= limit["timeout_sec"], "worker deadline was not reached")
    return dict(started_at=attempt["started_at"], elapsed_sec=seconds, attempts_sha256=digest(attempts),
                worker_sha256=digest(worker), **limit)


def _evidence(config, ctx, source):
    result = ctx["trusted_result"]
    preview = ctx["trusted_preview"]
    target = trusted_review.subject(ctx)
    index = contract.command_timeout(ctx["trusted_exit_code"], result, preview, **target)
    directory = rr._dir(config, source, ctx["trusted_review_id"])
    _need(ctx["verification_plan"] == preview["verification_plan"]
          and ctx["verification_specs"] == preview["verification_plan"]["verification_specs"]
          and Path(result["repo_root"]) == directory.parent.parent / "candidate-ro"
          and not ctx.get("trusted_outcome") and not ctx.get("trusted_paused_run"),
          "unrelated delivery or stale worker")
    if ctx["deliver_repository"] == pr_publication.PROJECT:
        runtime = directory / "runtime"
        _need(runtime.is_dir() and not runtime.is_symlink(), "missing original reviewer")
    runtime, revision = trusted_review._runtime(ctx, directory, target["base"])
    _need(revision == ctx["trusted_runner_sha"], "reviewer changed")
    worker = result["run_id"]
    rows = result["gate_summary"]["checks"]["verification"]
    suites = []
    for i, row in enumerate(rows):
        if i != index:
            suites.append(rr._suite(config, directory, worker, row))
            continue
        cmd = row["command"]
        args = shlex.split(cmd)
        _need(integrations.detect_test_log_format(cmd) == "unittest", "unknown interrupted test format")
        images = [a for a in args if re.fullmatch(r"[^ ]+@sha256:[a-f0-9]{64}", a)]
        _need(args[:2] != ["docker", "run"] or len(images) == 1, "unpinned test image")
        raw = rr._log(directory, worker, row)
        _need(not re.search(rb"^(?:Ran \d+ tests? in |FAILED \(|OK(?:$| \())", raw, re.M),
              "conflicting completed test output")
        suites.append(dict(command_sha256=_hash(cmd.encode()), log_sha256=_hash(raw), exit_code=-1,
                           timed_out=True, images=images))
    objects = Path(ctx["deliver_objects_dir"])
    return dict(suites=suites, index=index, worker=_worker(directory, result, _limit(runtime)),
                tree=trusted_review._git(objects, "rev-parse", target["candidate"] + "^{tree}"),
                plan_sha256=digest(preview["verification_plan"]), preview_sha256=digest(preview))


def _budget(db, item):
    """Never initialize or amend a budget, including for an unfunded --no-fix run."""
    scope = funds.SqliteScope(str(item["repo_id"]), item["pr"])
    try:
        if item["source_no_fix"]:
            value = funds.read_pr_budget(db, scope=scope)
            if value is None:
                return digest(None)
        else:
            value = funds.get_budget(db, scope=scope, run_id=item["source_key"])
            _need(value.run_remaining == item["limit"] - item["used"], "source repair budget changed")
        return digest([asdict(value), funds.list_reservations(db, scope=scope)])
    except funds.ReviewBudgetError as exc:
        raise contract.Recheck("missing or inconsistent repair ledger") from exc


def _groups(db, row, item):
    """Require a real start and a confirmed exit, including the nested command."""
    scope = row["scope"]
    _need(not any(db.execute(f"SELECT 1 FROM {table} WHERE scope=?", (scope,)).fetchone()
                  for table in ("execution_groups", "execution_remote")), "review still running")
    events = db.execute("""SELECT event,detail FROM history WHERE scope=? AND generation=? AND run_id=?
                        AND event IN ('group_registered','group_started','group_exited') ORDER BY seq""",
                        (scope, item["source_generation"], item["source_run"])).fetchall()
    entries = [(r["event"], json.loads(r["detail"])) for r in events]
    start = [i for i, (event, data) in enumerate(entries)
             if event == "group_registered" and data["step"] == "review"]
    _need(start, "no review registered")
    entries = entries[start[-1]:]
    units = {data["unit"]: data["step"] for event, data in entries if event == "group_registered"}
    work = [step for step in units.values() if step != "review:snapshot"]
    _need(work == ["review"] + ["review:command"] * len(item["evidence"]["suites"])
          and all([event for event, data in entries if data["unit"] == unit]
                  == ["group_registered", "group_started", "group_exited"] for unit in units)
          and len(entries) == 3 * len(units), "missing review group start or exit")
    return digest(entries)


def intent(config, run, ctx):
    _need(run["authorized"] and ctx["deliver_mode"] and not ctx.get("delivery_detached")
          and not ctx.get("dry_run") and not ctx.get("active_preflight_recheck")
          and not ctx.get("pending_preflight_recheck") and not ctx.get("verification_only_recheck")
          and not any(ctx.get(k) for k in ("deliver_pending_push_sha", "deliver_unpushed_fix_sha",
                         "deliver_pending_base_merge_sha", "deliver_sync_proposal", "deliver_publication",
                         "prepush_supplement", "trusted_paused_run", "trusted_outcome", "verification_results")),
          "not an attached, first preflight timeout")
    evidence = _evidence(config, ctx, run["run_id"])
    target = trusted_review.verify_target(run, ctx)
    return dict(kind=KIND, subject=rr._subject(ctx), review=ctx["trusted_review_id"],
                repo_id=ctx["delivery_repo_id"], pr=ctx["deliver_pr"], target=target,
                preview_sha256=trusted_review._binding(ctx["trusted_preview"]),
                result_sha256=digest(ctx["trusted_result"]), note_sha256=_hash((ctx.get("human_note") or "").encode()),
                source_generation=ctx["delivery_generation"], source_run=run["run_id"],
                source_key=delivery_owner.run_identity(config, run["run_id"]), limit=run["max_retries"],
                used=run["retry_count"], source_no_fix=bool(ctx.get("deliver_no_fix")), evidence=evidence)


def bind_source(db, row, item):
    _need(row and row["session"] and row["run_key"] == item["source_key"]
          and row["run_id"] == item["source_run"] and row["generation"] == item["source_generation"]
          and row["request"] is row["pending"] is row["acknowledged"] is None
          and not rr._passed(db, row, item["subject"]), "unexpected review owner, remote operation or prior pass")
    return dict(item, budget_sha256=_budget(db, item), groups_sha256=_groups(db, row, item),
                controller_sha256=digest(row["session"]))


def park(config, run, ctx):
    from . import state_machine as sm
    owner = po.current()
    _need(not owner.detached and sm._check_merge_checkout(run["repo_root"], run["current_sha"]),
          "command timeout requires an unchanged checkout and attached controller")
    pending = intent(config, run, ctx)

    def hold(db, row):
        item = bind_source(db, row, pending)
        _need(not rr._record(db, row["scope"], item["subject"]), "preflight recheck exhausted")
        db.execute("INSERT INTO preflight_rechecks VALUES(?,?,?,?,'parked',NULL)",
                   (row["scope"], item["subject"], row["run_key"], po._encode(item)))
        po._log(db, row, "preflight_timeout_parked", dict(subject=item["subject"], review=item["review"]))
        return item
    rr._park(ctx, owner.guarded(hold))
    ctx["question"] = "Test command timed out. Confirm one read-only review with its independently verified test count."
    return "PAUSED_APPROVAL"


def _test_count(value):
    _need(type(value) is int and value > 0, "expected an independently checked positive unittest count")
    return value


def activate(ctx, source, item):
    """Copy evidence only. Do not confer permission to fix, sync a new base or merge."""
    prev = source["context"]
    archive = {k: prev[k] for k in ("merge_candidate", "verification_plan", "verification_specs",
               "trusted_result", "trusted_preview", "trusted_review_id", "trusted_runner_sha",
               "trusted_exit_code", "deliver_repository", "deliver_base_ref", "deliver_objects_dir")}
    archive.update(retry_count=item["used"], max_retries=item["limit"], recheck=item)
    ctx.update(past_delivery_checks=[*ctx.get("past_delivery_checks", []), archive],
               active_preflight_recheck=item, verification_only_recheck=item["subject"],
               review_only=True, deliver_no_fix=True, deliver_auto_merge=None, max_base_resyncs=0)
    ctx.pop("pending_preflight_recheck", None)
    trusted_review.clear(ctx)


def _ledger(db, row, item):
    _need(row["session"] and digest(row["session"]) == item["controller_sha256"]
          and _budget(db, item) == item["budget_sha256"]
          and _groups(db, row, item) == item["groups_sha256"],
          "timeout controller, original execution or repair ledger changed")
    if item.get("child"):
        from . import timeout_handoff
        timeout_handoff.check_push(db, row, item)


def confirm(conn, config, run, ctx, pending, expected_tests):
    expected = rr._pinned(run, pending)
    delivery_owner.check_adoption(conn, config, run, expected, recheck=True)
    _need(trusted_review.subject(ctx) == pending["target"]
          and run["run_id"] == pending["source_run"]
          and delivery_owner.run_identity(config, run["run_id"]) == pending["source_key"]
          and run["context"]["delivery_generation"] == pending["source_generation"]
          and (run["max_retries"], run["retry_count"]) == (pending["limit"], pending["used"])
          and rr._subject(ctx) == pending["subject"]
          and _evidence(config, ctx, run["run_id"]) == pending["evidence"]
          and store.load_run(conn, run["run_id"]) == run, "interrupted preflight changed")
    item = dict(pending, expected_tests=_test_count(expected_tests))

    def approve(db, row):
        # The owner transaction can commit before the run checkpoint. Replay
        # only the identical count, on the same parked record and controller.
        record = rr._record(db, row["scope"], item["subject"])
        recorded = record is not None and record["intent"] == po._encode(item)
        rr._registered(db, row, item if recorded else pending, "parked")
        _ledger(db, row, item)
        if recorded:
            return
        db.execute("UPDATE preflight_rechecks SET intent=? WHERE scope=? AND subject=?",
                   (po._encode(item), row["scope"], item["subject"]))
        po._log(db, row, "preflight_timeout_approved", dict(subject=item["subject"], tests=expected_tests))
    po.current().guarded(approve)
    activate(ctx, run, item)


def check(config, run, item, *, conn=None):
    """Revalidate the input archive at sync, launch, result and publication."""
    ctx = run["context"]
    child = item.get("child")
    counters = (0, 0) if child else (item["limit"], item["used"])
    _need(ctx.get("verification_only_recheck") == item["subject"] and ctx.get("deliver_no_fix") is True
          and ctx.get("review_only") is True and ctx.get("deliver_auto_merge") is None
          and ctx["max_base_resyncs"] == 0 and not ctx.get("delivery_detached")
          and (run["max_retries"], run["retry_count"]) == counters
          and run["run_id"] == (child or item["source_run"]) and run["authorized"]
          and (ctx["delivery_repo_id"], ctx["deliver_pr"]) == (item["repo_id"], item["pr"])
          and _hash((ctx.get("human_note") or "").encode()) == item["note_sha256"]
          and delivery_owner.run_identity(config, run["run_id"]) == item.get("child_key", item["source_key"]),
          "changed read-only recheck authority")
    rr._check_archive(config, run, item)
    archive = ctx["past_delivery_checks"][-1]
    _need(_evidence(config, archive, item["source_run"]) == item["evidence"]
          and trusted_review.subject(archive) == item["target"] and _test_count(item["expected_tests"]),
          "archived command timeout changed")
    if child:
        from . import timeout_handoff
        if conn is None:
            with closing(open_reader(config.db_path.resolve())) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                timeout_handoff.check_parent(db, item)
        else:
            timeout_handoff.check_parent(conn, item)


def sync(conn, config, run, item):
    check(config, run, item, conn=conn)
    ctx = run["context"]
    target = item["target"]
    expected = tuple(target[k] for k in ("base", "head", "candidate"))
    if item.get("child"):
        original = store.load_run(conn, item["source_run"])
        _need(trusted_review.verify_target(original, original["context"]) == target
              and ctx["deliver_current_head_sha"] == run["current_sha"] == target["head"]
              and run["base_sha"] == target["base"], "wrong initial target for timeout successor")
    else:
        _need(rr._pinned(run, item) == expected, "preflight target changed")
        delivery_owner.check_adoption(conn, config, run, expected, recheck=True)

    def validate(db, row):
        rr._registered(db, row, item, "parked")
        _ledger(db, row, item)
    po.current().guarded(validate)
    return expected


def completed(config, run, ctx, item):
    check(config, run, item)
    _need(ctx.get("trusted_outcome") == "success" and ctx["trusted_exit_code"] == 0
          and ctx["trusted_review_id"] != item["review"] and rr._subject(ctx) == item["subject"],
          NEGATIVE_REVIEW)
    original = deepcopy(item["evidence"]["suites"])
    original[item["evidence"]["index"]]["tests"] = item["expected_tests"]
    return original


def before_publish(conn, config, run, ctx):
    if not ctx.get("verification_only_recheck"):
        return
    _need(ctx.get("past_delivery_checks"), "missing read-only recheck archive")
    item = ctx["past_delivery_checks"][-1]["recheck"]
    original = completed(config, run, ctx, item)
    fresh = rr._evidence(config, run, ctx, replay=True)
    _need(fresh == ctx["completed_preflight_recheck"]["evidence"]
          and rr._match_counts(original, fresh["suites"]), "review changed before publication")

    def validate(db, row):
        rec = rr._registered(db, row, item, "passed")
        _need(rec["review_id"] == ctx["trusted_review_id"], "wrong recheck at publication")
        _ledger(db, row, item)
    po.current().guarded(validate)


def guard_action(db, row, ticket, item, action, detail):
    """Enforce the read-only grant again at actual admission, after controller consent."""
    target = item["target"]
    if not (ticket["phase"] == "passed" and ticket["review_id"] and ticket["subject"] == item["subject"]
            and action == "status" and detail.get("state") == "success"
            and all(target[k] == detail.get(k) for k in ("base", "head", "candidate"))
            and detail.get("sha") in (target["candidate"], target["head"])
            and detail.get("review_sha256") and rr._passed(db, row, item["subject"]) == detail["review_sha256"]):
        raise po.OwnershipError("verification-only grant requires an exact, successful review")
    _ledger(db, row, item)
