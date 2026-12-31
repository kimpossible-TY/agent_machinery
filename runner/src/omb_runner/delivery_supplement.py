"""Turn one reproducible finding on a stopped local proposal into a separately funded repair.

Only an attached controller can hold a proposal or grant its named successor. The
original run and its reservations remain intact. A durable owner-side intent fences
both run databases while the successor is created, including across a crash.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid

from . import (deliver, delivery_lineage as lineage, delivery_owner, delivery_prepush as pre, delivery_probe as probe,
               execution_groups, pr_ownership as po, pr_publication, review_budget_store as funds, store)
from .merge_contract import digest


def _need(ok, reason):
    if not ok:
        raise po.OwnershipError(reason)


def _single(tree, commit, parent):
    _need(pre._git(tree, "--no-replace-objects", "rev-list", "--parents", "-1", commit).split()
          == [commit, parent], "expected one commit on top of the pinned parent")


def _reader():
    uri = (po.root()/"owners.sqlite3").resolve(strict=True).as_uri()+"?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    return closing(db)


def _historical_plan(conn, config, run, pins):
    """Reconstruct the original decision on a stopped checkout, without minting a new proof."""
    ctx = run["context"]
    link = ctx["prepush_supplement"]
    original = store.load_run(conn, link["pins"]["run"])
    _need(not original["context"].get("prepush_supplement"), "unexpected prior continuation")
    _same_target(config, run, original, link)
    scope = po.Scope(pins["repo_id"], pins["pr"])
    with _reader() as db:
        record = lineage.predecessor(db, scope, run, delivery_owner.run_identity(config, run["run_id"]), pins)
    previous = _source(conn, config, original, link["pins"])
    _report(record, link["pins"], delivery_owner.run_identity(config, original["run_id"]),
            original, previous, history=True)
    tree, result, inherited = pre._obligations(conn, config, run, ctx, pins["candidate"])
    _need(result["target"]["policy_sha256"] == previous["policy_sha256"], "policy changed since admission")
    result["supplement"] = _changes(run, tree, result, record, record["report"]["probe"]["name"])
    return pre._decision(ctx, result, inherited)


def _source(conn, config, run, pins, *, inspecting=False):
    ctx = run["context"]
    end = ctx.get("delivery_interruption") or {}
    _need(run["state"] == "DELIVER_PREPUSH" and run["authorized"] and not run["owner_pid"]
          and not run["heartbeat_at"] and not run["pause_reason"]
          and run["max_retries"] == run["retry_count"] > 0 and run["run_id"] == pins["run"]
          and ctx.get("deliver_mode") and not ctx.get("deliver_no_fix")
          and not ctx.get("delivery_detached") and not ctx.get("dry_run")
          and ctx.get("delivery_generation") == pins["generation"] == end.get("generation")
          and end.get("state") == "stopped" and end.get("stage") == run["state"]
          and end.get("completed") is False and end.get("pending_remote") is False
          and end.get("remaining_groups") == 0 and ctx.get("deliver_branch_created")
          and ctx.get("deliver_pending_push_sha") == run["current_sha"] == pins["proposal"]
          and not any(ctx.get(k) for k in ("prepush_receipt", "pending_prepush", "completed_prepush_supplement",
                                            "deliver_sync_proposal", "deliver_pending_base_merge_sha",
                                            "delivery_awaiting_drive", "pending_preflight_recheck",
                                            "active_preflight_recheck", "pending_approval_step")),
          "not an exhausted, stopped prepush checkpoint")
    _need(all(deliver._is_sha40(pins[k]) for k in ("proposal", "tree", "head", "base", "candidate"))
          and (inspecting or re.fullmatch("[0-9a-f]{64}", pins["plan_sha256"]))
          and (ctx["delivery_repo_id"], ctx["deliver_pr"], run["base_sha"], ctx["deliver_current_head_sha"])
              == (pins["repo_id"], pins["pr"], pins["base"], pins["head"]),
          "wrong proposal or PR pins")
    if ctx.get("prepush_supplement"):
        _need("prior_sha256" in pins and not ctx.get("merge_candidate"), "pin the previous grant")
        decision = _historical_plan(conn, config, run, pins)
    else:
        identity = ctx.get("merge_candidate") or {}
        _need("prior_sha256" not in pins and
              (identity.get("base_sha"), identity.get("head_sha"), identity.get("candidate_sha"))
              == (pins["base"], pins["head"], pins["candidate"]), "unexpected predecessor review")
        decision = pre.plan(conn, config, run, ctx, expected_candidate=pins["candidate"])
        _need(decision["target"]["policy_sha256"] == identity.get("policy_sha256"), "trusted policy changed")
        _single(run["repo_root"], pins["proposal"], pins["head"])
    _need(decision["target"]["tree"] == pins["tree"] and not decision["missing"]
          and (inspecting or decision["plan_sha256"] == pins["plan_sha256"]),
          "the interrupted proposal, policy or plan changed")
    return decision if inspecting else decision["target"]


def _budget(db, scope, key):
    try:
        return funds.get_budget(db, scope=funds.SqliteScope(str(scope.repo_id), scope.pr), run_id=key)
    except funds.ReviewBudgetError as exc:
        raise po.OwnershipError("missing or invalid repair ledger") from exc


def _quiet(db, scope, key, run, pins):
    row = po._read(db, scope.key)
    pair = po._pair(db, scope.key)
    _need(row and row["state"] == "stopped" and row["session"] and row["generation"] == pins["generation"]
          and row["run_id"] == pins["run"] and row["run_key"] == key
          and row["request"] is row["acknowledged"] is row["pending"] is None
          and not execution_groups.collect(db, row)
          and (not pair or pair["reconciled"] or pair["head_status"] is not None)
          and not db.execute("SELECT 1 FROM preflight_rechecks WHERE scope=? AND phase='preparing'",
                             (scope.key,)).fetchone(), "PR owner is not stopped and drained")
    events = db.execute("SELECT * FROM history WHERE scope=? AND generation=? ORDER BY seq",
                        (scope.key, pins["generation"])).fetchall()
    _need(events and events[0]["event"] == "claim" and all(e["run_id"] == pins["run"] for e in events)
          and any(e["event"] == "stop" for e in events)
          and not any(e["event"] in ("sending", "confirmed")
                      or e["event"] == "request" and json.loads(e["detail"])["action"] != "repair"
                      for e in events), "not an explicit stop before remote admission")
    pushes = db.execute("SELECT op FROM pushes WHERE scope=?", (scope.key,))
    _need(not any(json.loads(r["op"])["detail"]["after"] == pins["proposal"] for r in pushes),
          "already confirmed proposal")
    budget = _budget(db, scope, key)
    _need(budget.pr_version == pins["pr_version"] and budget.pr_remaining == budget.run_remaining == 0
          and budget.run_limit_initial == run["max_retries"], "stale or unexhausted repair budget")
    lineage.predecessor(db, scope, run, key, pins)
    return row, json.loads(po._encode(asdict(budget)))


def _operator(config, run, pins, session):
    _need(po.session_name(session) and os.environ.get("OMB_VM_CAPACITY") != "1"
          and os.environ.get("OMB_RUNNER_REMOTE_WORKER") != "1", "attached local publisher required")
    ctx = run["context"]
    scope = pr_publication.scope_for(ctx["deliver_repository"], ctx["deliver_pr"], deliver.github_api)
    _need((scope.repo_id, scope.pr) == (pins["repo_id"], pins["pr"]), "unrelated repository or PR")
    return scope, delivery_owner.run_identity(config, run["run_id"])


def inspect_plan(conn, config, pins, *, session=None):
    """Read only. Derive the unpersisted decision and the exact prior slot before a hold."""
    run = store.load_run(conn, pins["run"])
    scope, key = _operator(config, run, pins, session)
    with po._driver(scope.key):
        with _reader() as db:
            held = po._hold(db, scope.key)
            if run["context"].get("prepush_supplement"):
                _need(held and held["child_key"] == key, "no active predecessor")
                pins = dict(pins, prior_sha256=digest(dict(held)))
            _quiet(db, scope, key, run, pins)
        decision = _source(conn, config, run, pins, inspecting=True)
        _need(store.load_run(conn, pins["run"]) == run, "proposal changed during inspection")
        return dict(recorded=False, pins=dict(pins, plan_sha256=decision["plan_sha256"]),
                    target=decision["target"], supplement=decision.get("supplement"))


def _report(record, pins, key, run, target, *, history=False):
    _need(record["pins"] == pins and record["source_key"] == key and record["source_sha256"] == digest(run),
          "unrelated supplemental finding")
    continuation = "prior_sha256" in pins
    actual = (probe.archived_defects(record["report"], target) if history else
              probe.validate(record["report"], target, extended=continuation))
    expected = probe.CONTINUATION_DEFECTS if continuation else probe.EXPECTED_DEFECTS
    _need(actual == expected, "wrong or inconclusive supplemental finding")


def hold(conn, config, pins, *, session=None, expected=None):
    """Without an expected digest this previews only. Never charge or create a worker here."""
    run = store.load_run(conn, pins["run"])
    scope, key = _operator(config, run, pins, session)
    with po._driver(scope.key):
        target = _source(conn, config, run, pins)
        with po._transaction() as db:
            _, before = _quiet(db, scope, key, run, pins)
        report = probe.replay(Path(run["repo_root"]), target, extended="prior_sha256" in pins)
        record = dict(pins=pins, source_key=key, source_sha256=digest(run), budget=before, report=report)
        _report(record, pins, key, run, target)
        sha = digest(record)
        result = dict(evidence_sha256=sha, finding=record, recorded=False)
        if expected is None:
            return result
        _need(re.fullmatch("[0-9a-f]{64}", expected) and sha == expected, "finding digest changed")
        _need(_source(conn, config, run, pins) == target, "target moved during comparison")
        with store.transaction(conn), po._transaction() as db:
            row, checked = _quiet(db, scope, key, run, pins)
            _need(checked == before and store.load_run(conn, pins["run"]) == run, "checkpoint changed")
            lineage.rotate(db, row, pins, key, record)
            po._log(db, row, "prepush_finding_held", dict(evidence_sha256=sha, proposal=pins["proposal"]))
        result["recorded"] = True
        return result

def _child_context(run, link, note):
    ctx = successor_context(run, link["pins"]["generation"], note)
    ctx["prepush_supplement"] = link
    return ctx


def successor_context(run, generation, note, *, review_only=False):
    """Start with pinned delivery inputs, without prior approvals or worker results."""
    from . import state_machine as sm
    prev = run["context"]
    ctx = sm._build_initial_context(
        target_repo=run["canonical_repo_root"], plan_path=None, review_only=review_only,
        review_base_ref=prev["deliver_base_ref"], review_base_sha=run["base_sha"],
        acceptance_plan_path=None, acceptance_results_path=None, handoff_path=None,
        selector_results_path=None, allow_simulation_packet=False, dry_run=False,
        strict_unittest_log=prev["strict_unittest_log"], require_clean_commit=True,
        authorize_live_gui=False, blocked_quota_groups=[], verification_specs=prev["verification_specs"],
        **{k: prev[k] for k in ("catalog_path", "readiness_path", "selector_state_path", "decision_file",
                                "live_selector", "task_snapshot", "selector_input")})
    for k in ("deliver_pr", "deliver_repository", "deliver_owner", "deliver_origin_url", "deliver_base_ref",
              "deliver_head_ref", "deliver_current_head_sha", "deliver_objects_dir", "deliver_publish_status",
              "initial_pr_changed_paths", "verification_policy", "verification_repo_profile", "verification_plan",
              "explicit_verification_specs", "live_egm", "delivery_repo_id"):
        ctx[k] = prev[k]
    ctx.update(deliver_mode=True, deliver_no_fix=review_only, deliver_auto_merge=None, max_base_resyncs=0,
               base_resync_count=0, delivery_generation=generation + 1,
               delivery_detached=False, delivery_awaiting_drive=True, human_note=note)
    return ctx


def _child(conn, config, run, child, context, *, create, now):
    for root in ("runs", "deliver"):
        _need(not os.path.lexists(config.state_dir/root/child), "successor workspace is not empty")
    fields = dict(run_id=child, plan_id=run["plan_id"], task_id=run["task_id"],
                  repo_root=run["canonical_repo_root"], base_sha=run["base_sha"],
                  context=context, authorized=True, max_retries=0 if context["deliver_no_fix"] else 1)
    if create:
        store.create_run(conn, **fields, now=now,
                         prepush_from=run if context.get("prepush_supplement") else None)
    current = store.load_run(conn, child)
    _need(all(current[k] == v for k, v in fields.items()) and current["state"] == "INIT"
          and current["current_sha"] == run["base_sha"] and not current["owner_pid"]
          and not current["retry_count"] and not store.list_step_attempts(conn, child)
          and not store.list_transition_events(conn, child), "successor is not the original unused checkpoint")


def _fund(db, scope, link):
    try:
        target = funds.SqliteScope(str(scope.repo_id), scope.pr)
        version = link["pins"]["pr_version"]
        amendment = funds.amend_pr_limit(db, scope=target, change_id=link["change_id"], pr_remaining=1,
                                          expected_pr_version=version, authorized=True)
        _need(not amendment.duplicate, "already used amendment")
        snapshot = funds.initialize_run_budget(db, scope=target, run_id=link["child_key"], run_limit=1,
                                                expected_pr_version=version+1, authorized=True)
        _need(snapshot.pr_remaining == snapshot.run_remaining == 1, "could not bind one credit")
    except funds.ReviewBudgetError as exc:
        raise po.OwnershipError("could not fund the named successor") from exc


def adopt(conn, config, pins, *, session, expected, successor, change_id, note, authorize, now_fn=time.time):
    _need(authorize is True and re.fullmatch("[0-9a-f]{64}", expected or "") and note and note.strip()
          and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,110}", s or "") for s in (successor, change_id))
          and successor != pins["run"], "expected authorization, evidence, successor, change ID and instructions")
    run = store.load_run(conn, pins["run"])
    scope, key = _operator(config, run, pins, session)
    child_key = delivery_owner.run_identity(config, successor)
    session_hash = po._session_hash(po.session_name(session))
    link = dict(pins=pins, source_key=key, child_key=child_key, child=successor, evidence_sha256=expected,
                change_id=change_id, note_sha256=hashlib.sha256(note.encode()).hexdigest())
    consent = po._encode(dict(**link, session=session_hash))
    context = _child_context(run, link, note)

    def check(db, *, final):
        row, budget = _quiet(db, scope, key, run, pins)
        entry = po._hold(db, scope.key)
        _need(entry and entry["source_key"] == key and entry["proposal"] == pins["proposal"]
              and entry["proof"] is None and (not final and entry["phase"] == "held"
              or entry["phase"] == "preparing" and entry["consent"] == consent and entry["child_key"] == child_key),
              "no matching, unused hold for this successor")
        record = json.loads(entry["record"])
        _need(digest(record) == expected and budget == record["budget"]
              and store.load_run(conn, run["run_id"]) == run, "hold, ledger or source changed")
        _report(record, pins, key, run, target)
        _need(not any(c[0] == change_id for c in budget["amendments"]), "already used amendment")
        _need(not db.execute("SELECT 1 FROM review_budget_runs WHERE repo_id=? AND pr_number=? AND run_id=?",
                             (str(scope.repo_id), scope.pr, child_key)).fetchone(), "existing run budget")
        return row, entry

    with po._driver(scope.key):
        target = _source(conn, config, run, pins)
        with store.transaction(conn), po._transaction() as db:
            row, entry = check(db, final=False)
            exists = conn.execute("SELECT 1 FROM runs WHERE run_id=?", (successor,)).fetchone()
            _need((entry["phase"] == "preparing" or not exists)
                  and not any(os.path.lexists(config.state_dir/d/successor) for d in ("deliver", "runs")),
                  "successor already exists")
            if entry["phase"] == "held":
                db.execute("""UPDATE prepush_holds SET phase='preparing',child_key=?,consent=?
                              WHERE scope=? AND proposal=?""", (child_key, consent, scope.key, pins["proposal"]))
                po._log(db, row, "prepush_successor_preparing", link)
        # Claiming either run is fenced until this exact intent completes. A crash before or
        # after creation can be replayed with identical pins, instructions and controller.
        _child(conn, config, run, successor, context, create=not exists, now=int(now_fn()))
        _need(_source(conn, config, run, pins) == target, "source moved during handoff")
        # The fenced, stopped parent cannot work again. Only its own PR resource
        # can be released. The successor must acquire its lease normally.
        resource = f'res:github-pr:{run["context"]["deliver_repository"]}#{pins["pr"]}'
        _need(resource in context["task_snapshot"]["resources"], "missing original PR resource")
        store.release_resource_keys(conn, run["run_id"], [resource])
        with store.transaction(conn), po._transaction() as db:
            row, entry = check(db, final=True)
            _child(conn, config, run, successor, context, create=False, now=int(now_fn()))
            _fund(db, scope, link)
            now = time.time()
            generation = row["generation"] + 1
            db.execute("UPDATE prepush_holds SET phase='ready' WHERE scope=? AND proposal=?",
                       (scope.key, pins["proposal"]))
            db.execute("""UPDATE owners SET generation=?,grant_id=?,run_key=?,run_id=?,session=?,pid=?,
                          state='paused',issued=?,expires=? WHERE scope=?""",
                       (generation, uuid.uuid4().hex, child_key, successor, session_hash, os.getpid(),
                        now, now+po.TTL, scope.key))
            po._log(db, po._read(db, scope.key), "prepush_successor_ready", link)
    return dict(run_id=successor, state="INIT", owner_state="paused", generation=generation, max_retries=1,
                retry_count=0, supplement=link)

def _registered(db, row, run, phase):
    link = run["context"]["prepush_supplement"]
    hold = po._hold(db, row["scope"])
    _need(hold and hold["phase"] == phase and hold["proposal"] == link["pins"]["proposal"]
          and hold["source_key"] == link["source_key"] and hold["child_key"] == row["run_key"] == link["child_key"]
          and row["run_id"] == run["run_id"] == link["child"] and row["session"]
          and row["generation"] == run["context"]["delivery_generation"],
          "prepush grant does not belong to this controller and run")
    grant = json.loads(hold["consent"])
    session = grant.pop("session")
    _need(grant == link and session == row["session"], "changed prepush grant or controller")
    record = json.loads(hold["record"])
    _need(digest(record) == link["evidence_sha256"], "prepush finding changed")
    budget = _budget(db, po.Scope(link["pins"]["repo_id"], link["pins"]["pr"]), row["run_key"])
    spent = int(phase == "admitted")
    _need(budget.pr_version == link["pins"]["pr_version"] + 1 + spent
          and budget.pr_remaining == budget.run_remaining == 1-spent and budget.run_limit_initial == 1
          and (link["change_id"], 1) in budget.amendments, "supplemental budget changed")
    return record


def _same_target(config, run, original, link):
    ctx = run["context"]
    pins = link["pins"]
    prev = original["context"]
    _need(run["max_retries"] == 1 and run["authorized"] and not ctx.get("delivery_detached")
          and run["base_sha"] == pins["base"] and ctx["deliver_current_head_sha"] == pins["head"]
          and delivery_owner.run_identity(config, run["run_id"]) == link["child_key"]
          and all(ctx[k] == prev[k] for k in ("deliver_pr", "deliver_owner", "deliver_repository",
              "deliver_origin_url", "deliver_head_ref", "deliver_base_ref", "delivery_repo_id",
              "deliver_objects_dir", "initial_pr_changed_paths", "task_snapshot")),
          "successor target changed")


def _bound(conn, config, run, *, phase):
    ctx = run["context"]
    link = ctx["prepush_supplement"]
    pins = link["pins"]
    original = store.load_run(conn, pins["run"])
    _same_target(config, run, original, link)
    owner = po.current(required=False)
    if owner is None and phase == "admitted":
        # A separate attached controller may independently reconstruct the push
        # decision. This connection cannot authorize any action or alter proof.
        with _reader() as db:
            row = po._read(db, po.Scope(pins["repo_id"], pins["pr"]).key)
            _need(row is not None, "missing controller")
            po._live(row)
            record = _registered(db, row, run, phase)
    else:
        record = po.current().guarded(lambda db, row: _registered(db, row, run, phase))
    target = _source(conn, config, original, pins)
    _report(record, pins, delivery_owner.run_identity(config, original["run_id"]), original, target)
    if phase == "ready":
        _need(run["retry_count"] == 0 and hashlib.sha256((ctx.get("human_note") or "").encode()).hexdigest()
              == link["note_sha256"] and not any(ctx.get(k) for k in
              ("trusted_review_id", "trusted_result", "prepush_receipt", "control_plane_approval",
               "spec_change_approval", "deliver_pending_push_sha", "deliver_pending_base_merge_sha")),
              "repair instructions or approval state changed")
    return record


def _feedback(record):
    return dict(failures=[dict(gate="prepush_supplement", reason="invalid_control_purpose",
                               cases=record["report"]["disagreements"], proposal=record["pins"]["proposal"],
                               evidence_sha256=digest(record))])


def _unchanged(conn, run):
    # drive records a heartbeat between loading the checkpoint and entering the handler.
    saved = store.load_run(conn, run["run_id"])
    return saved == dict(run, heartbeat_at=saved["heartbeat_at"])


def enter(conn, config, run, now):
    """Use normal selection and resource leases, then enter FIX_LOOP without resyncing away the parent."""
    record = _bound(conn, config, run, phase="ready")
    proposal = record["pins"]["proposal"]
    ctx = dict(run["context"], deliver_unpushed_fix_sha=proposal, fix_feedback=_feedback(record))
    _need(run["state"] == "DELIVER_SYNC" and run["current_sha"] == record["pins"]["head"]
          and _unchanged(conn, run), "not an unspent fresh successor")
    source = store.load_run(conn, record["pins"]["run"])
    deliver.import_local_repair(Path(ctx["deliver_objects_dir"]), Path(source["repo_root"]), proposal)
    return store.commit_step(conn, run["run_id"], next_state="FIX_LOOP", reason="prepush_finding_confirmed",
                             current_sha=proposal, context=ctx, now=now)


def check_repair(conn, config, run, detail):
    record = _bound(conn, config, run, phase="ready")
    pins = record["pins"]
    _need(run["state"] == "FIX_LOOP" and run["current_sha"] == pins["proposal"] == detail["proposal"]
          and _unchanged(conn, run)
          and run["context"]["fix_feedback"] == _feedback(record)
          and detail["supplement_sha256"] == digest(record) and detail["policy_sha256"] == record["report"]["target"]["policy_sha256"],
          "supplemental repair changed before admission")


def push_plan(conn, config, run, tree, decision):
    record = _bound(conn, config, run, phase="admitted")
    return _changes(run, tree, decision, record, probe.NAME)


def _changes(run, tree, decision, record, regression):
    pins = record["pins"]
    ctx = run["context"]
    _need(ctx.get("deliver_unpushed_fix_sha") == pins["proposal"] and run["retry_count"] == 1
          and run["current_sha"] != pins["proposal"] and not ctx.get("deliver_sync_proposal"),
          "missing repaired proposal")
    _single(tree, run["current_sha"], pins["proposal"])
    def paths_since(start):
        raw = deliver.clean_git(tree, "--no-replace-objects", "diff", "--no-renames", "--name-only", "-z",
                                start, run["current_sha"], "--").stdout
        return sorted(set(filter(None, raw.split("\0"))))

    changed = paths_since(pins["proposal"])
    _need(changed and set(changed) <= set(ctx["initial_pr_changed_paths"]),
          "unexpected changed paths in supplementary repair")
    cumulative = paths_since(pins["head"])
    return dict(evidence_sha256=digest(record), proposal=pins["proposal"], source_plan_sha256=pins["plan_sha256"],
                added_paths=changed, cumulative_paths=cumulative,
                regression=regression, policy_sha256=decision["target"]["policy_sha256"])


def register_proof(run, receipt):
    def save(db, row):
        record = _registered(db, row, run, "admitted")
        _need(receipt["decision"]["supplement"]["evidence_sha256"] == digest(record),
              "unrelated supplemental receipt")
        proof = dict(generation=row["generation"], after=run["current_sha"], receipt=digest(receipt))
        db.execute("UPDATE prepush_holds SET proof=? WHERE scope=? AND phase='admitted'",
                   (po._encode(proof), row["scope"]))
    po.current().guarded(save)

def options(sub):
    for name in ("inspect-prepush", "hold-prepush", "adopt-prepush"):
        parser = sub.add_parser(name, allow_abbrev=False)
        parser.add_argument("--owner-session")
        parser.add_argument("--run-id", required=True)
        for opt in ("repo-id", "pr", "takeover", "expected-pr-version"):
            parser.add_argument("--"+opt, type=int, required=True)
        for opt in ("base", "head", "candidate", "proposal", "tree"):
            parser.add_argument("--expected-"+opt, required=True)
        if name == "inspect-prepush":
            continue
        parser.add_argument("--expected-plan-sha256", required=True)
        parser.add_argument("--expected-prior-sha256")
        parser.add_argument("--expected-evidence-sha256", required=name == "adopt-prepush")
        if name == "adopt-prepush":
            parser.add_argument("--successor", required=True)
            parser.add_argument("--change-id", required=True)
            parser.add_argument("--note", required=True)
            parser.add_argument("--authorize", action="store_true", required=True)


def command(conn, config, args):
    pins = dict(run=args.run_id, generation=args.takeover, repo_id=args.repo_id, pr=args.pr,
                **{k: getattr(args, "expected_"+k) for k in
                   ("base", "head", "candidate", "proposal", "tree", "pr_version")})
    try:
        if args.command == "inspect-prepush":
            return inspect_plan(conn, config, pins, session=args.owner_session)
        pins["plan_sha256"] = args.expected_plan_sha256
        if args.expected_prior_sha256 is not None:
            pins["prior_sha256"] = args.expected_prior_sha256
        kwargs = dict(session=args.owner_session, expected=args.expected_evidence_sha256)
        if args.command == "hold-prepush":
            return hold(conn, config, pins, **kwargs)
        return adopt(conn, config, pins, successor=args.successor, change_id=args.change_id, note=args.note,
                     authorize=args.authorize, **kwargs)
    except (KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise po.OwnershipError("incomplete prepush handoff") from exc
