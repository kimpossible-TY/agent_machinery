"""Link a released, post-push timeout to one unfunded verification successor."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from . import (deliver, delivery_owner, delivery_recheck as rr, delivery_supplement as handoff,
               incomplete_review as timeout, pr_ownership as po, store, trusted_review)
from .delivery_recheck import _hash, _need
from .merge_contract import digest


def _parent(conn, run):
    ctx = run["context"]
    events = store.list_transition_events(conn, run["run_id"])
    attempts = store.list_step_attempts(conn, run["run_id"])
    _need(run["state"] == "BLOCKED" and not run["owner_pid"] and not run["heartbeat_at"]
          and not run["pause_reason"] and not ctx.get("pending_approval_step") and not ctx.get("deliver_no_fix")
          and not ctx.get("delivery_awaiting_drive") and not ctx.get("delivery_interruption")
          and not conn.execute("SELECT 1 FROM resource_leases WHERE run_id=?", (run["run_id"],)).fetchone()
          and events and [e["reason"] for e in events[-3:]]
          == ["deliver_fix_pushed", "deliver_candidate_synced", "merge_recheck_required"]
          and events[-1]["from_state"] == "VERIFYING" and events[-1]["to_state"] == "BLOCKED"
          and ctx.get("trusted_error") == "incomplete merge test evidence" and attempts
          and ctx["prepush_receipt"]["passed"] is True and ctx["prepush_receipt"]["generation"] == ctx["delivery_generation"],
          "expected the released post-push timeout with no pending work")
    last = attempts[-1]
    _need(last["step_name"] == "trusted_review" and last["status"] == "blocked" and last["exit_code"] == 1
          and last["executor"] == "omb-runner"
          and last["result"] == dict(outcome=None, error=ctx["trusted_error"], review_id=ctx["trusted_review_id"],
              runtime=ctx["trusted_runner_sha"], worker=ctx["trusted_result"]["run_id"],
              preview_sha256=digest(ctx["trusted_preview"]), result_sha256=digest(ctx["trusted_result"])),
          "original attempt or worker evidence changed")
    return digest([run, events, attempts])


def check_parent(conn, item):
    run = store.load_run(conn, item["source_run"])
    _need(_parent(conn, run) == item["parent_sha256"], "terminal parent changed")


def check_retired(config, run):
    ctx = run["context"]
    root = config.state_dir / "deliver"
    objects = root / "objects" / (_hash(ctx["deliver_repository"].encode())[:16] + ".git")
    _need(Path(ctx["deliver_objects_dir"]) == objects and objects.resolve(strict=True) == objects
          and objects.is_dir(), "delivery object store changed")
    listing = deliver.clean_git(objects, "worktree", "list", "--porcelain", "-z").stdout.split("\0")
    for key, name in (("deliver_branch_worktree", "branch-rw"), ("deliver_candidate_worktree", "candidate-ro")):
        tree = root / run["run_id"] / name
        _need(ctx[key] == str(tree) and not os.path.lexists(tree) and f"worktree {tree}" not in listing,
              "terminal worktree not retired")


def _source(conn, config, run, pins):
    ctx = run["context"]
    parent = _parent(conn, run)
    _need(pins["generation"] == ctx["delivery_generation"] and pins["generation"] > 0
          and pins["review"] == ctx["trusted_review_id"]
          and (pins["repo_id"], pins["pr"]) == (ctx["delivery_repo_id"], ctx["deliver_pr"])
          and (pins["base"], pins["head"], pins["candidate"]) ==
              (run["base_sha"], ctx["deliver_current_head_sha"], run["current_sha"]),
          "wrong PR, generation, review or candidate")
    check_retired(config, run)
    item = timeout.intent(config, run, ctx)
    evidence = item["evidence"]
    _need(evidence["suites"][evidence["index"]]["log_sha256"] == pins["log_sha256"],
          "unexpected timeout log digest")
    item.update(parent_sha256=parent, expected_tests=timeout._test_count(pins["tests"]),
                push_sha256=digest(ctx["prepush_receipt"]), repository=ctx["deliver_repository"],
                head_ref=ctx["deliver_head_ref"], supplement=ctx.get("completed_prepush_supplement"))
    return item


def check_push(db, row, item):
    """Bind the push intent, consent, confirmed head and optional supplemental grant."""
    scope = row["scope"]
    found = db.execute("SELECT op FROM pushes WHERE scope=? AND run_key=? AND digest=?",
                       (scope, item["source_key"], item["push_sha256"])).fetchone()
    _need(found, "no confirmed push for this run and receipt")
    op = json.loads(found["op"])
    detail, target = op["detail"], item["target"]
    _need(op["action"] == "push" and detail["after"] == target["head"] and detail["base"] == target["base"]
          and detail["policy_sha256"] == target["policy"] and detail["prepush_sha256"] == item["push_sha256"]
          and (detail["repo"], detail["pr"], detail["ref"]) == (item["repository"], item["pr"], item["head_ref"]),
          "push receipt does not match the reviewed branch")
    entries = db.execute("""SELECT event,detail,run_id FROM history
                         WHERE scope=? AND generation=? ORDER BY seq""", (scope, item["source_generation"])).fetchall()
    actions = [(e["event"], json.loads(e["detail"])) for e in entries
               if e["event"] in ("request", "ack", "sending", "confirmed")]
    _need(entries and all(e["run_id"] == item["source_run"] for e in entries)
          and entries[0]["event"] == "claim" and sum(e["event"] == "released" for e in entries) == 1
          and entries[-1]["event"] in ("released", "timeout_successor_preparing")
          and actions[-4:] == [("request", op), ("ack", op["id"]), ("sending", op),
                              ("confirmed", dict(action="push", id=op["id"], receipt=dict(head=target["head"])))],
          "missing acknowledged transmission, confirmation or release")
    link = item["supplement"]
    if link:
        hold = db.execute("SELECT * FROM prepush_holds WHERE scope=? AND proposal=?",
                          (scope, link["pins"]["proposal"])).fetchone()
        _need(hold and hold["phase"] == "pushed" and hold["child_key"] == link["child_key"] == item["source_key"]
              and detail["supplement_sha256"] == link["evidence_sha256"] == digest(json.loads(hold["record"]))
              and detail["proposal"] == hold["proposal"] and link["child"] == item["source_run"]
              and json.loads(hold["proof"]) == dict(after=target["head"], generation=item["source_generation"],
                                                    receipt=item["push_sha256"]), "incomplete supplemental push")
    else:
        _need("supplement_sha256" not in detail, "missing supplemental lineage")


def _inspect(db, scope, conn, run, source, session_hash):
    row = po._read(db, scope.key)
    pair = po._pair(db, scope.key)
    _need(row and row["state"] == "released" and row["session"] == session_hash and not po._hold(db, scope.key)
          and (not pair or (pair["reconciled"] or pair["head_status"] is not None)
               and pair["first_op"]["detail"]["candidate"] != source["target"]["candidate"])
          and store.load_run(conn, run["run_id"]) == run, "controller changed, work pending or candidate published")
    check_parent(conn, source)
    check_push(db, row, source)
    return row, timeout.bind_source(db, row, source)


def transfer(conn, config, pins, *, session, successor=None, authorize=False, expected=None):
    """Prepare once under the PR driver. Only an identical transfer can recover a crash."""
    run = store.load_run(conn, pins["run"])
    scope, key = handoff._operator(config, run, pins, session)
    session_hash = po._session_hash(po.session_name(session))
    with po._driver(scope.key):
        source = _source(conn, config, run, pins)
        with handoff._reader() as db:
            row, bound = _inspect(db, scope, conn, run, source, session_hash)
            record = rr._record(db, scope.key, bound["subject"])
            _need(not record or record["phase"] == "preparing", "already granted or spent recheck")
        _need(key == bound["source_key"], "wrong source database")
        if successor is None:
            return dict(recorded=False, evidence_sha256=digest(bound), pins=pins, subject=bound["subject"],
                        evidence=bound["evidence"], budget_sha256=bound["budget_sha256"],
                        result_sha256=bound["result_sha256"], parent_sha256=bound["parent_sha256"],
                        push_sha256=bound["push_sha256"], recovering=bool(record))
        _need(authorize is True and digest(bound) == expected and successor != pins["run"]
              and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,110}", successor or ""),
              "explicit authorization, matching evidence and a fresh successor required")
        child_key = delivery_owner.run_identity(config, successor)
        item = dict(bound, child=successor, child_key=child_key)
        context = handoff.successor_context(run, pins["generation"], run["context"].get("human_note"), review_only=True)
        timeout.activate(context, run, item)
        detail = dict(subject=item["subject"], review=item["review"], source=pins["run"],
                      successor=successor, evidence_sha256=expected, tests=item["expected_tests"])

        def validate(db, *, final=False):
            row, current = _inspect(db, scope, conn, run, source, session_hash)
            _need(bound == current, "recheck evidence changed during transfer")
            rows = db.execute("""SELECT * FROM preflight_rechecks WHERE scope=?
                              AND (subject=? OR phase='preparing')""", (scope.key, item["subject"])).fetchall()
            _need((not rows and not final) or len(rows) == 1 and rows[0]["phase"] == "preparing"
                  and rows[0]["run_key"] == child_key and rows[0]["review_id"] is None
                  and json.loads(rows[0]["intent"]) == item, "different or already granted recheck")
            _need(not db.execute("SELECT 1 FROM review_budget_runs WHERE repo_id=? AND pr_number=? AND run_id=?",
                                 (str(scope.repo_id), scope.pr, child_key)).fetchone(), "successor has a budget")
            return row, bool(rows)

        with store.transaction(conn), po._transaction() as db:
            row, recovering = validate(db)
            exists = conn.execute("SELECT 1 FROM runs WHERE run_id=?", (successor,)).fetchone()
            _need((recovering or not exists) and not any(os.path.lexists(config.state_dir/d/successor)
                  for d in ("deliver", "runs")), "successor already exists")
            if not recovering:
                db.execute("INSERT INTO preflight_rechecks VALUES(?,?,?,?,'preparing',NULL)",
                           (scope.key, item["subject"], child_key, po._encode(item)))
                po._log(db, row, "timeout_successor_preparing", detail)
        handoff._child(conn, config, run, successor, context, create=not exists, now=int(time.time()))
        _need(_source(conn, config, run, pins) == source, "source moved during handoff")
        with store.transaction(conn), po._transaction() as db:
            row, _ = validate(db, final=True)
            handoff._child(conn, config, run, successor, context, create=False, now=int(time.time()))
            db.execute("UPDATE preflight_rechecks SET phase='parked' WHERE scope=? AND subject=?",
                       (scope.key, item["subject"]))
            now = time.time()
            generation = row["generation"] + 1
            db.execute("""UPDATE owners SET generation=?,grant_id=?,run_key=?,run_id=?,session=?,pid=?,
                          state='paused',issued=?,expires=? WHERE scope=?""",
                       (generation, uuid.uuid4().hex, child_key, successor, session_hash, os.getpid(),
                        now, now + po.TTL, scope.key))
            po._log(db, po._read(db, scope.key), "timeout_successor_ready", detail)
    return dict(run_id=successor, state="INIT", owner_state="paused", generation=generation, max_retries=0,
                retry_count=0, verification_only=True, recheck=detail)


def options(sub):
    for name in ("inspect-timeout", "adopt-timeout"):
        parser = sub.add_parser(name, allow_abbrev=False)
        parser.add_argument("--owner-session")
        parser.add_argument("--run-id", required=True)
        for opt in ("pr", "repo-id", "expected-generation", "expected-tests"):
            parser.add_argument("--" + opt, required=True, type=int)
        for opt in ("base", "head", "candidate", "review", "log-sha256"):
            parser.add_argument("--expected-" + opt, required=True)
        if name == "adopt-timeout":
            parser.add_argument("--expected-evidence-sha256", required=True)
            parser.add_argument("--successor", required=True)
            parser.add_argument("--authorize", action="store_true", required=True)


def command(conn, config, args):
    pins = dict(run=args.run_id, repo_id=args.repo_id, pr=args.pr,
                **{k: getattr(args, "expected_" + k) for k in
                   ("base", "head", "candidate", "review", "log_sha256", "generation", "tests")})
    try:
        if args.command == "inspect-timeout":
            return transfer(conn, config, pins, session=args.owner_session)
        return transfer(conn, config, pins, session=args.owner_session, authorize=args.authorize,
                        successor=args.successor, expected=args.expected_evidence_sha256)
    except (KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise po.OwnershipError("incomplete timeout handoff") from exc
