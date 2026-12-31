"""Bind one confirmed review failure to one explicitly funded repair successor.

The verification-only run remains terminal. A separate record fences both state
databases while the successor is created. Its ordinary repair admission consumes
the credit. Only a confirmed push retires the grant.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import os
import re
import subprocess
import time
import uuid

from . import (delivery_owner, delivery_recheck as rr, delivery_supplement as handoff,
               incomplete_review as timeout, pr_ownership as po, review_budget_store as funds,
               reviewed_failure, store)
from .delivery_recheck import _hash, _need
from .merge_contract import digest


def _history(db, key, entry):
    """Check a spent test ticket and actual, completed worker dispatches."""
    pins = entry["pins"]
    events = [(s["event"], json.loads(s["detail"])) for s in db.execute(
        "SELECT event,detail FROM history WHERE scope=? AND generation=? AND run_id=? ORDER BY seq",
        (key, pins["generation"], pins["run"]))]
    _need(events and events[0][0] == "claim" and events[-1][0] == "released"
          and not any(k in ("admitted", "request", "ack", "sending", "confirmed") for k, _ in events),
          "recheck did not finish without effects")
    commands = entry["preflight"]["suites"]
    mark = dict(subject=entry["subject"], review=pins["review"])
    checks = [(k, v) for k, v in events if k.startswith("preflight_recheck_")]
    _need(checks[:2] == [("preflight_recheck_armed", mark), ("preflight_recheck_started", mark)]
          and len(checks) == len(commands) + 2, "not a single authorized recheck")
    units = {d["unit"]: d["step"] for k, d in events if k == "group_registered"}
    expected = ["preview", "review"] + ["review:command"] * len(commands)
    work = [step for step in units.values() if step not in ("review:snapshot", "review:capture")]
    # Parallel Finders can register in either order. Both must precede synthesis.
    _need(work[:-3] == expected and sorted(work[-3:-1]) == ["review:finder1", "review:finder2"]
          and work[-1:] == ["review:synth"]
          and sum(k.startswith("group_") for k, _ in events) == 3 * len(units),
          "not a single complete deep review")
    for unit in units:
        _need([k for k, v in events if k.startswith("group_") and v["unit"] == unit]
              == ["group_registered", "group_started", "group_exited"], "incomplete review process")
    command_units = [unit for unit, step in units.items() if step == "review:command"]
    _need(len(command_units) == len(commands) and all(
        checks[i+2] == ("preflight_recheck_command", dict(mark, index=i, unit=unit))
        for i, unit in enumerate(command_units)), "test dispatch history changed")
    return digest(events)


def _ticket(db, scope, source, key):
    ctx = source["context"]
    row = dict(scope=scope.key, run_key=key)
    item = ctx["active_preflight_recheck"]
    ticket = rr._registered(db, row, item, "started")
    _need(ticket["review_id"] == ctx["trusted_review_id"] and not rr._passed(db, row, item["subject"])
          and not po._hold(db, scope.key), "incompatible review, push or pass receipt")
    return item


def _active(db, scope):
    return db.execute("SELECT * FROM reviewed_repairs WHERE scope=? AND phase!='pushed'", (scope,)).fetchone()


def _inspect(db, scope, source, key, record, controller):
    pins = record["pins"]
    row = po._read(db, scope.key)
    pair = po._pair(db, scope.key)
    _need(row and row["state"] == "released" and row["generation"] == pins["generation"]
          and row["session"] == controller and row["run_key"] == key and row["run_id"] == pins["run"]
          and row["pending"] is row["request"] is row["acknowledged"] is None
          and (not pair or (pair["head_status"] or pair["reconciled"])
               and pair["first_op"]["detail"]["candidate"] != pins["candidate"]), "unsettled or changed owner")
    item = _ticket(db, scope, source, key)
    timeout._ledger(db, row, item)
    old = handoff._budget(db, scope, item["source_key"])
    _need(old.pr_version == pins["pr_version"] and old.pr_remaining == 0 and old.run_remaining == 0,
          "expected the exhausted original repair budget and current version")
    if item.get("child"):
        _need(not db.execute("SELECT 1 FROM review_budget_runs WHERE run_id=?", (key,)).fetchone(),
              "verification successor was funded")
    return dict(record, history_sha256=_history(db, scope.key, record),
                prior_budget=json.loads(po._encode(asdict(old))), prior_sha256=item["budget_sha256"])


def transfer(conn, config, pins, *, session, successor=None, change_id=None, note=None,
             authorize=False, expected=None):
    source = store.load_run(conn, pins["run"])
    scope, key = handoff._operator(config, source, pins, session)
    controller = po._session_hash(po.session_name(session))
    with po._driver(scope.key):
        record = reviewed_failure.source(conn, config, source, pins)
        with handoff._reader() as db:
            bound = _inspect(db, scope, source, key, record, controller)
            _need(store.load_run(conn, pins["run"]) == source, "changed during inspection")
        if successor is None:
            return dict(recorded=False, evidence_sha256=digest(bound), **bound)
        _need(authorize is True and expected == digest(bound) and note and note.strip()
              and all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,110}", v or "") for v in (successor, change_id))
              and successor != pins["run"], "one named repair, instructions and exact evidence required")
        prior = bound["prior_budget"]
        _need(all(k != change_id for k, _ in prior["amendments"]) and _stable(bound) not in prior["reservations"],
              "used amendment or repair already admitted for this revision")
        child_key = delivery_owner.run_identity(config, successor)
        link = dict(pins=pins, child=successor, child_key=child_key, source_key=key,
                    note_sha256=_hash(note.encode()), evidence_sha256=expected, change_id=change_id)
        consent = po._encode(dict(link, session=controller))
        context = handoff.successor_context(source, pins["generation"], note)
        context["reviewed_repair"] = link

        def validate(db, final=False):
            current = _inspect(db, scope, source, key, record, controller)
            _need(bound == current and store.load_run(conn, pins["run"]) == source,
                  "repair evidence or controller changed")
            opened = _active(db, scope.key)
            _need((not final and not opened) or (opened and opened["phase"] == "preparing"
                  and opened["child_key"] == child_key and opened["source_key"] == key
                  and opened["subject"] == bound["subject"] and opened["consent"] == consent
                  and opened["record"] == po._encode(bound) and opened["proof"] is None),
                  "different repair already pending")
            _need(not db.execute("SELECT 1 FROM review_budget_runs WHERE run_id=?", (child_key,)).fetchone()
                  and not db.execute("SELECT 1 FROM reviewed_repairs WHERE scope=? AND phase='pushed' "
                                     "AND (subject=? OR child_key=?)", (scope.key, bound["subject"], child_key)).fetchone(),
                  "repair successor already used")
            return bool(opened)

        with store.transaction(conn), po._transaction() as db:
            recovering = validate(db)
            exists = conn.execute("SELECT 1 FROM runs WHERE run_id=?", (successor,)).fetchone()
            _need((recovering or not exists) and not any(os.path.lexists(config.state_dir/d/successor)
                  for d in ("runs", "deliver")), "successor is not unused")
            if not recovering:
                db.execute("INSERT INTO reviewed_repairs VALUES(?,?,?,?,'preparing',?,?,NULL)",
                           (scope.key, bound["subject"], key, child_key, po._encode(bound), consent))
        handoff._child(conn, config, source, successor, context, create=not exists, now=int(time.time()))
        _need(reviewed_failure.source(conn, config, source, pins) == record, "source changed during adoption")
        with store.transaction(conn), po._transaction() as db:
            validate(db, final=True)
            handoff._child(conn, config, source, successor, context, create=False, now=int(time.time()))
            handoff._fund(db, scope, link)
            _credit(db, bound, link, 0)
            generation = pins["generation"] + 1
            now = time.time()
            db.execute("UPDATE reviewed_repairs SET phase='ready' WHERE scope=? AND subject=?",
                       (scope.key, bound["subject"]))
            db.execute("""UPDATE owners SET generation=?,grant_id=?,run_key=?,run_id=?,session=?,pid=?,
                          state='paused',issued=?,expires=? WHERE scope=?""",
                       (generation, uuid.uuid4().hex, child_key, successor, controller, os.getpid(),
                        now, now+po.TTL, scope.key))
            po._log(db, po._read(db, scope.key), "reviewed_repair_ready", link)
        return dict(run_id=successor, state="INIT", owner_state="paused", generation=generation,
                    retry_count=0, max_retries=1, reviewed_repair=link)


def _stable(record):
    return digest([record["pins"]["base"], record["pins"]["head"], record["proof"]["policy_sha256"], None, None])


def _credit(db, record, link, spent):
    """Verify only the approved append to the original PR ledger, including the reservation history."""
    pins, prior = record["pins"], record["prior_budget"]
    scope = po.Scope(pins["repo_id"], pins["pr"])
    before = handoff._budget(db, scope, prior["run_id"])
    child = handoff._budget(db, scope, link["child_key"])
    history = funds.list_reservations(db, scope=funds.SqliteScope(str(scope.repo_id), scope.pr))
    count = len(prior["reservations"])
    expected = dict(prior, amendments=prior["amendments"] + [[link["change_id"], 1]],
                    reservations=prior["reservations"] + ([_stable(record)] if spent else []),
                    pr_version=pins["pr_version"] + 1 + spent, pr_remaining=1-spent)
    _need(len(history) == count + spent and digest([prior, history[:count]]) == record["prior_sha256"]
          and json.loads(po._encode(asdict(before))) == expected
          and child.run_limit_initial == 1 and child.run_remaining == 1-spent and child.run_version == 1+spent
          and (not spent or history[-1]["run_id"] == link["child_key"]), "failure handoff budget changed")


def _grant(db, row, active):
    record = json.loads(active["record"])
    link = json.loads(active["consent"])
    controller = link.pop("session")
    _need(controller and controller == row["session"] and active["subject"] == record["subject"]
          and row["scope"] == po.Scope(record["pins"]["repo_id"], record["pins"]["pr"]).key
          and link["pins"] == record["pins"] and link["child"] == row["run_id"]
          and active["child_key"] == row["run_key"] == link["child_key"]
          and link["source_key"] == active["source_key"]
          and digest(record) == link["evidence_sha256"], "failure handoff binding changed")
    _credit(db, record, link, int(active["phase"] == "admitted"))
    return record, link


def _bound(conn, config, run, phase):
    ctx = run["context"]
    link = ctx["reviewed_repair"]
    pins = link["pins"]
    source = store.load_run(conn, pins["run"])
    handoff._same_target(config, run, source, link)
    _need(not ctx.get("deliver_no_fix") and not ctx.get("review_only") and not ctx.get("deliver_auto_merge")
          and ctx["deliver_publish_status"] == source["context"]["deliver_publish_status"]
          and not ctx.get("verification_only_recheck") and not ctx.get("prepush_supplement")
          and ctx["max_base_resyncs"] == 0 and run["retry_count"] == int(phase == "admitted")
          and delivery_owner.run_identity(config, pins["run"]) == link["source_key"], "unexpected successor")
    detail = reviewed_failure.source(conn, config, source, pins)
    scope = po.Scope(pins["repo_id"], pins["pr"])
    with handoff._reader() as db:
        row = po._read(db, scope.key)
        po._live(row)
        active = _active(db, scope.key)
        _need(active and active["phase"] == phase and row["generation"] == ctx["delivery_generation"],
              "no matching failure handoff")
        record, grant = _grant(db, row, active)
        item = _ticket(db, scope, source, link["source_key"])
        _need(digest(row["session"]) == item["controller_sha256"]
              and timeout._groups(db, row, item) == item["groups_sha256"], "original review history changed")
        _need(link == grant and item["budget_sha256"] == record["prior_sha256"]
              and _history(db, scope.key, detail) == record["history_sha256"]
              and all(record[k] == v for k, v in detail.items())
              and store.load_run(conn, source["run_id"]) == source, "archived review changed")
        if item.get("child"):
            from . import timeout_handoff
            timeout_handoff.check_push(db, row, item)
    if phase == "ready":
        _need(_hash((ctx.get("human_note") or "").encode()) == link["note_sha256"]
              and not any(ctx.get(k) for k in ("deliver_unpushed_fix_sha", "deliver_pending_base_merge_sha",
                  "deliver_pending_push_sha", "prepush_receipt", "control_plane_approval", "spec_change_approval")),
              "unexpected repair state or instructions")
    return source, record


def _feedback(source):
    return dict(failures=source["context"]["trusted_result"]["gate_summary"]["failures"])


def enter(conn, config, run, now):
    """The successor goes through ordinary planning, model selection, leases, FIX_LOOP and push."""
    source, record = _bound(conn, config, run, "ready")
    ctx = dict(run["context"])
    prev = source["context"]
    _need(run["state"] == "DELIVER_SYNC" and run["current_sha"] == record["pins"]["head"]
          and ctx["verification_plan"] == prev["verification_plan"] and handoff._unchanged(conn, run),
          "unexpected successor position")
    ctx.update({k: prev[k] for k in ("trusted_review_id", "trusted_runner_sha", "trusted_preview", "trusted_result",
                                    "trusted_exit_code", "trusted_outcome", "merge_candidate", "verification_results",
                                    "verification_specs", "verification_plan", "gate_summary")})
    ctx["trusted_control_purposes"] = prev.get("trusted_control_purposes")
    ctx["fix_feedback"] = _feedback(source)
    return store.commit_step(conn, run["run_id"], next_state="FIX_LOOP", reason="reviewed_failure_confirmed",
                             current_sha=record["pins"]["candidate"], context=ctx, now=now)


def check_repair(conn, config, run, detail):
    source, record = _bound(conn, config, run, "ready")
    _need(run["state"] == "FIX_LOOP" and run["current_sha"] == source["current_sha"]
          and run["context"]["fix_feedback"] == _feedback(source)
          and handoff._unchanged(conn, run) and detail == delivery_owner.repair_detail(run)
          and all(detail[k] == v for k, v in record["proof"].items()), "repair checkpoint changed")


def push_plan(conn, config, run, tree, target):
    source, record = _bound(conn, config, run, "admitted")
    handoff._single(tree, target["after"], source["context"]["deliver_current_head_sha"])
    _need(target["policy_sha256"] == record["proof"]["policy_sha256"], "changed base policy")
    return dict(evidence_sha256=digest(record), review_sha256=record["proof"]["review_sha256"],
                candidate=record["pins"]["candidate"], source=source["run_id"])


def guard_transfer(db, scope, run_key, attached, controller):
    active = _active(db, scope)
    if active and (not attached or active["phase"] not in ("ready", "admitted")
                   or active["child_key"] != run_key or json.loads(active["consent"])["session"] != controller):
        raise po.OwnershipError("only the attached repair successor may claim this PR")
    if db.execute("SELECT 1 FROM reviewed_repairs WHERE scope=? AND source_key=?", (scope, run_key)).fetchone():
        raise po.OwnershipError("review failure already transferred")


def guard_action(db, row, action, detail):
    active = _active(db, row["scope"])
    if not active:
        if "reviewed_failure_sha256" in detail:
            raise po.OwnershipError("missing review failure grant")
        return
    if active["phase"] == "preparing":
        raise po.OwnershipError("finish the review failure handoff first")
    try:
        record, link = _grant(db, row, active)
        pins = record["pins"]
        _need(detail.get("reviewed_failure_sha256") == link["evidence_sha256"]
              and detail.get("base") == pins["base"]
              and detail.get("policy_sha256") == record["proof"]["policy_sha256"],
              "unrelated operation during review repair")
        if action == "repair":
            expected = dict(record["proof"], run_id=link["child"], retry=1, base=pins["base"], head=pins["head"],
                            candidate=pins["candidate"], pr_request_id=_stable(record), source_run=pins["run"],
                            reviewed_failure_sha256=link["evidence_sha256"], note_sha256=link["note_sha256"],
                            change_id=link["change_id"])
            _need(active["phase"] == "ready" and detail == expected and not active["proof"],
                  "incorrect or duplicate review repair")
            db.execute("UPDATE reviewed_repairs SET phase='admitted' WHERE scope=? AND subject=?",
                       (row["scope"], active["subject"]))
            return
        _need(action == "push" and active["phase"] == "admitted" and active["proof"]
              and detail["before"] == pins["head"] and detail["pr"] == pins["pr"]
              and json.loads(active["proof"]) == dict(after=detail["after"], generation=row["generation"],
                  receipt=detail["prepush_sha256"], repo=detail["repo"], ref=detail["ref"]),
              "missing exact prepush proof for review repair")
    except (ValueError, TypeError, KeyError, funds.ReviewBudgetError) as exc:
        raise po.OwnershipError("invalid review repair operation") from exc


def register_proof(run, receipt):
    def save(db, row):
        active = _active(db, row["scope"])
        _need(active and active["phase"] == "admitted", "missing review repair")
        record, link = _grant(db, row, active)
        plan = receipt["decision"]
        target = plan["target"]
        _need(link == run["context"]["reviewed_repair"] and receipt["passed"] is True
              and receipt["generation"] == row["generation"] and target["after"] == run["current_sha"]
              and plan["reviewed_repair"]["evidence_sha256"] == digest(record)
              and (not active["proof"] or json.loads(active["proof"])["after"] == target["after"]),
              "changed review repair proposal")
        proof = dict(generation=row["generation"], after=target["after"], receipt=digest(receipt),
                     repo=target["repo"], ref=target["ref"])
        db.execute("UPDATE reviewed_repairs SET proof=? WHERE scope=? AND subject=?",
                   (po._encode(proof), row["scope"], active["subject"]))
    po.current().guarded(save)


def confirm_push(db, row, info):
    if "reviewed_failure_sha256" in info or _active(db, row["scope"]):
        guard_action(db, row, "push", info)
        db.execute("UPDATE reviewed_repairs SET phase='pushed' WHERE scope=? AND phase='admitted'",
                   (row["scope"],))


def options(sub):
    for name in ("inspect-reviewed-failure", "adopt-reviewed-repair"):
        parser = sub.add_parser(name, allow_abbrev=False)
        parser.add_argument("--owner-session")
        parser.add_argument("--run-id", required=True)
        for opt in ("pr", "repo-id", "expected-generation", "expected-pr-version"):
            parser.add_argument("--" + opt, required=True, type=int)
        for opt in ("base", "head", "candidate", "review", "review-sha256"):
            parser.add_argument("--expected-" + opt, required=True)
        parser.add_argument("--expected-log-sha256", action="append", required=True)
        if name == "adopt-reviewed-repair":
            for opt in ("successor", "change-id", "note", "expected-evidence-sha256"):
                parser.add_argument("--" + opt, required=True)
            parser.add_argument("--authorize", action="store_true", required=True)


def command(conn, config, args):
    pins = dict(run=args.run_id, repo_id=args.repo_id, pr=args.pr, logs=args.expected_log_sha256,
                **{k: getattr(args, "expected_" + k) for k in
                   ("base", "head", "candidate", "review", "review_sha256", "generation", "pr_version")})
    try:
        if args.command == "inspect-reviewed-failure":
            return transfer(conn, config, pins, session=args.owner_session)
        return transfer(conn, config, pins, session=args.owner_session, authorize=args.authorize,
                        successor=args.successor, change_id=args.change_id, note=args.note,
                        expected=args.expected_evidence_sha256)
    except (KeyError, IndexError, TypeError, subprocess.SubprocessError, funds.ReviewBudgetError) as exc:
        raise po.OwnershipError("incomplete review repair handoff") from exc
