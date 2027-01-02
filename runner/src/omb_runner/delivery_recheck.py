"""One official preflight recheck before repair admission, scoped to a PR and immutable inputs."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from . import deliver, delivery_owner, integrations, merge_contract as contract, pr_ownership as ownership
from . import pr_publication, review_budget_store as budgets, store, trusted_review
from .sqlite_readonly import open_reader

REASON = "preflight_recheck_required"


def _need(ok, error):
    if not ok:
        raise contract.Recheck(error)


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _subject(ctx, plan=None, revision=None):
    return contract.preflight_key(trusted_review.subject(ctx), plan or ctx["verification_plan"],
                                  revision or ctx["trusted_runner_sha"])


def _dir(config, run_id, review_id):
    _need(isinstance(review_id, str) and re.fullmatch("[0-9a-f]{32}", review_id),
          "invalid preflight review ID")
    path = config.state_dir / "deliver" / run_id / "reviews" / review_id
    _need(path.resolve(strict=True) == path and path.parent.parent.parent == config.state_dir / "deliver",
          "unsafe review path")
    return path


def _log(directory, worker, row):
    _need(isinstance(worker, str) and re.fullmatch(r"[A-Za-z0-9._-]+", worker) and worker not in (".", ".."),
          "invalid worker ID")
    path = Path(row["log_path"])
    # A successful non-test command such as git diff --check can be silent.
    # Counted test suites still need real output, as do failed commands.
    quiet = (row.get("timed_out") is False and type(row.get("exit_code")) is int
             and row["exit_code"] == 0 and not row.get("test_log")
             and integrations.detect_test_log_format(row["command"]) is None)
    _need(path.parent == directory / "runs" / worker / "logs" and path.resolve(strict=True) == path
          and re.fullmatch(r"policy-preflight-[0-9]+-[0-9]+\.log", path.name)
          and path.is_file() and (0 if quiet else 1) <= path.stat().st_size <= 4 * 1024 * 1024,
          "invalid preflight log")
    raw = path.read_bytes()
    _need(row.get("log_sha256", _hash(raw)) == _hash(raw), "preflight log changed")
    return raw


def _suite(config, directory, worker, row):
    code = row["exit_code"]
    _need(row["timed_out"] is False and type(code) is int and code in (0, 1), "incomplete preflight command")
    raw = _log(directory, worker, row)
    result = dict(command_sha256=_hash(row["command"].encode()), log_sha256=_hash(raw),
                  exit_code=code, failures=[])
    fmt = integrations.detect_test_log_format(row["command"])
    if fmt != "unittest":
        _need(code == 0, "unclassified preflight failure")
        return result
    status, summary, _ = integrations.test_log_unittest(config, row["log_path"], code)
    stats = (summary or {}).get("result") or {}
    _need(status == code and stats.get("format") == "unittest" and stats.get("exit_code") == code
          and stats.get("test_status") == ("failed" if code else "passed")
          and type(stats.get("tests")) is int and stats["tests"] > 0
          and raw == _log(directory, worker, row), "incomplete or inconsistent unittest evidence")
    result["tests"] = stats["tests"]
    counts = stats.get("counts")
    if code:
        _need(isinstance(counts, dict) and set(counts) == {"failures"}
              and raw.splitlines()[-1] == f"FAILED (failures={counts['failures']})".encode(),
              "unclassified unittest exit")
        result["failures"] = contract.unittest_failures(raw.decode("utf-8"), counts["failures"])
    else:
        original = row.get("test_log", {}).get("result", {})
        _need(original.get("tests") == stats["tests"] and original.get("counts", {}) == counts,
              "saved unittest totals changed")
        result["counts"] = counts
    return result


def _prior_pass(config, run, ctx):
    """An interrupted review can hold a contradictory failure, never authorize a pass."""
    for past in reversed(ctx.get("past_delivery_checks", [])):
        identity = past.get("merge_candidate") or {}
        if (not past.get("trusted_review_id") or past.get("verification_plan") != ctx["verification_plan"]
                or any(identity.get(k) != ctx["merge_candidate"].get(k)
                       for k in ("base_sha", "head_sha", "candidate_sha", "policy_sha256"))):
            continue
        directory = _dir(config, run["run_id"], past["trusted_review_id"])
        path = directory / "review.sqlite3"
        if not path.exists():
            continue
        _need(path.is_file() and not path.is_symlink(), "unexpected prior review database")
        with closing(open_reader(path)) as db:
            db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            worker = ctx["trusted_result"]["run_id"]
            if not db.execute("SELECT 1 FROM runs WHERE run_id=?", (worker,)).fetchone():
                continue
            old = store.load_run(db, worker)
        prior = old["context"]
        check = prior.get("verification_preflight") or {}
        if (old["current_sha"] == run["current_sha"] and old["base_sha"] == run["base_sha"]
                and prior.get("verification_plan") == ctx["verification_plan"]
                and prior.get("merge_candidate") == ctx["trusted_result"]["merge_candidate"]
                and check.get("candidate_sha") == run["current_sha"] and check.get("base_sha") == run["base_sha"]
                and check.get("dirty") is False and check.get("failures") == []
                and [v["command"] for v in check.get("results", [])] == ctx["verification_plan"]["test_commands"]
                and all(v["exit_code"] == 0 for v in check["results"])):
            return dict(review=past["trusted_review_id"],
                        suites=[_suite(config, directory, worker, v) for v in check["results"]])
    return None


def _evidence(config, run, ctx, *, previous=False, replay=False):
    result = ctx["trusted_result"]
    rows = result["gate_summary"]["checks"]["verification"]
    directory = _dir(config, run["run_id"], ctx["trusted_review_id"])
    suites = [_suite(config, directory, result["run_id"], row) for row in rows]
    history = _prior_pass(config, run, ctx) if not previous and not replay else None
    return dict(subject=_subject(ctx), suites=suites, earlier_pass=history or previous,
                decision=contract.preflight_decision(suites, prior_pass=bool(history or previous), replay=replay))


def _snapshot(db, row, run):
    scope = budgets.SqliteScope(str(run["context"]["delivery_repo_id"]), run["context"]["deliver_pr"])
    try:
        value = budgets.get_budget(db, scope=scope, run_id=row["run_key"])
    except budgets.ReviewBudgetError as exc:
        raise ownership.OwnershipError("unbound or inconsistent repair budget") from exc
    _need(not value.exhausted and value.run_remaining == run["max_retries"] - run["retry_count"],
          "repair budget no longer matches the run")
    return value


def _intent(run, evidence, budget, request=None):
    ctx = run["context"]
    return dict(subject=evidence["subject"], review=ctx["trusted_review_id"], request=request,
                preview_sha256=trusted_review._binding(ctx["trusted_preview"]),
                result_sha256=contract.digest(ctx["trusted_result"]), note_sha256=_hash((ctx.get("human_note") or "").encode()),
                budget_sha256=contract.digest(asdict(budget)), source_generation=ctx["delivery_generation"],
                evidence=evidence)


def _park(ctx, intent):
    ctx.update(pending_preflight_recheck=intent, pending_approval_step="DELIVER_SYNC",
               question="One fresh preflight for the same candidate is available. Confirm the recheck before repair.")


def _record(db, scope, subject):
    return db.execute("SELECT * FROM preflight_rechecks WHERE scope=? AND subject=?",
                      (scope, subject)).fetchone()


def _check_stopped(run, expected, generation):
    ctx = run["context"]
    recovery = (run["state"] == "PAUSED_APPROVAL" and run.get("pause_reason") == REASON
                and ctx.get("pending_approval_step") == "DELIVER_SYNC" and ctx.get("pending_preflight_recheck"))
    _need(generation and (run["state"] == "FIX_LOOP" or recovery) and not run.get("owner_pid")
          and run["authorized"] and ctx.get("deliver_mode") and not ctx.get("deliver_no_fix")
          and ctx.get("delivery_generation") == generation + int(bool(recovery))
          and not ctx.get("delivery_detached") and not ctx.get("deliver_auto_merge")
          and not any(k in ctx for k in ("deliver_pending_push_sha", "deliver_unpushed_fix_sha",
                                        "deliver_pending_base_merge_sha", "deliver_sync_proposal",
                                        "deliver_publication", "active_preflight_recheck"))
          and expected == (run["base_sha"], ctx["deliver_current_head_sha"], run["current_sha"])
          and expected == tuple(trusted_review.subject(ctx)[k] for k in ("base", "head", "candidate")),
          "expected this stopped, authorized pre-repair checkpoint")
    _need(ctx.get("fix_feedback") == {"failures": ctx["trusted_result"]["gate_summary"]["failures"]}
          and ctx.get("gate_summary") == ctx["trusted_result"]["gate_summary"]
          and not ctx["trusted_result"].get("verification_results")
          and not ctx.get("trusted_paused_run"), "expected only a failed preflight")
    return recovery


def adopt(conn, config, run_id, *, expected, generation, session, op_id, review_hash, log_hashes,
          note_hash, now_fn=time.time):
    """Park a legacy stopped repair. No new execution, receipt, publication or reservation."""
    from . import state_machine as sm

    run = store.load_run(conn, run_id)
    ctx = run["context"]
    recovery = _check_stopped(run, expected, generation)
    _need(re.fullmatch("[a-f0-9]{32}", op_id or ""), "expected the exact repair operation")
    detail = delivery_owner.repair_detail(run)
    request = dict(id=op_id, action="repair", detail=detail)
    _need(detail["review_sha256"] == review_hash and _hash((ctx.get("human_note") or "").encode()) == note_hash,
          "review receipt or operator instruction changed")
    scope = pr_publication.scope_for(ctx["deliver_repository"], ctx["deliver_pr"], deliver.github_api)
    _need(scope.repo_id == ctx["delivery_repo_id"], "repository identity changed before recheck")
    key = delivery_owner.run_identity(config, run_id)
    delivery_owner.check_adoption(conn, config, run, expected, recheck=True)
    evidence = _evidence(config, run, ctx)
    _need(evidence["decision"] == "hold" and [s["log_sha256"] for s in evidence["suites"]] == log_hashes,
          "expected an ambiguous preflight with the exact log hashes")
    # Read the existing ledger only. Initializing a new run budget is never permitted here.
    with ownership._transaction() as db:
        snapshot = _snapshot(db, {"run_key": key}, run)
    intent = _intent(run, evidence, snapshot, op_id)
    intent["source_generation"] = generation
    intent["receipt_sha256"] = review_hash
    _need(not recovery or recovery == intent, "different interrupted recheck")
    _need(detail["pr_request_id"] not in snapshot.reservations, "repair was already reserved")

    def validate(db, row, *, final):
        _need(snapshot == _snapshot(db, row, run), "repair ledger changed")
        request_id = f'{key}-{detail["retry"]}'
        for table in ("review_budget_reservations", "review_budget_deliveries"):
            existing = db.execute(f"SELECT 1 FROM {table} WHERE repo_id=? AND pr_number=? AND request_id=?",
                                  (str(scope.repo_id), scope.pr, request_id)).fetchone()
            _need(not existing, "delivery already owns this reservation")
        current = store.load_run(conn, run_id)
        if final:
            _need(current["state"] == "PAUSED_APPROVAL" and current["pause_reason"] == REASON
                  and current["context"] == parked and current["retry_count"] == run["retry_count"]
                  and current["max_retries"] == run["max_retries"] and current["authorized"]
                  and current["base_sha"] == run["base_sha"] and current["current_sha"] == run["current_sha"]
                  and not current["owner_pid"], "parking was not committed for this transfer")
        else:
            _need(current == run, "delivery changed during handoff")

    def park():
        if not recovery:
            store.commit_step(conn, run_id, next_state="PAUSED_APPROVAL", pause_reason=REASON,
                              reason=REASON, context=parked, recheck_from=run, now=int(now_fn()))

    parked = deepcopy(ctx)
    _park(parked, intent)
    parked["delivery_generation"] = generation + 1
    scope.park_unapproved(generation=generation, session=ownership.session_name(session),
                         run_id=run_id, run_key=key, request=request, intent=intent, validate=validate, park=park)
    return sm.build_summary(conn, run_id)


def _registered(db, row, intent, phase):
    rec = _record(db, row["scope"], intent["subject"])
    _need(rec and rec["phase"] == phase and rec["run_key"] == row["run_key"]
          and json.loads(rec["intent"]) == intent, "preflight recheck missing, changed or already used")
    return rec


def _pinned(run, intent):
    ctx = run["context"]
    target = trusted_review.subject(ctx)
    _need(run["base_sha"] == target["base"] and run["current_sha"] == target["candidate"]
          and ctx["deliver_current_head_sha"] == target["head"]
          and _hash((ctx.get("human_note") or "").encode()) == intent["note_sha256"],
          "preflight target or instructions changed")
    return target["base"], target["head"], target["candidate"]


def confirm(conn, config, run, ctx, *, expected_tests=None):
    """Bind a separate approval to the archived evidence. Ordinary approvals cannot trigger it."""
    intent = ctx["pending_preflight_recheck"]
    _need(run["pause_reason"] == REASON and ctx["pending_approval_step"] == "DELIVER_SYNC"
          and intent["review"] == ctx["trusted_review_id"]
          and trusted_review._binding(ctx["trusted_preview"]) == intent["preview_sha256"]
          and contract.digest(ctx["trusted_result"]) == intent["result_sha256"],
          "inconsistent preflight pause")
    from . import incomplete_review as timeout
    if timeout.applies(intent):
        return timeout.confirm(conn, config, run, ctx, intent, expected_tests)
    _need(expected_tests is None, "test count is only accepted for an incomplete command")
    trusted_review.receipt(ctx, "failure")
    delivery_owner.check_adoption(conn, config, run, _pinned(run, intent), recheck=True)
    prior = intent["evidence"]["earlier_pass"]
    verified = _evidence(config, run, ctx, previous=prior if isinstance(prior, str) else False)
    _need(verified == intent["evidence"] and verified["decision"] == "hold", "preflight evidence changed")

    def check(db, row):
        _registered(db, row, intent, "parked")
        _need(intent["budget_sha256"] == contract.digest(asdict(_snapshot(db, row, run))),
              "repair ledger changed before recheck")
        if isinstance(prior, str):
            _need(_passed(db, row, intent["subject"]) == prior, "previous pass changed")
    ownership.current().guarded(check)
    _need(store.load_run(conn, run["run_id"]) == run, "checkpoint changed before recheck")
    archive = {k: ctx[k] for k in ("merge_candidate", "verification_plan", "verification_specs",
               "verification_preflight", "verification_results", "trusted_result", "trusted_preview",
               "trusted_review_id", "trusted_runner_sha", "trusted_exit_code", "trusted_outcome",
               "fix_feedback", "gate_summary") if k in ctx}
    archive.update(retry_count=run["retry_count"], max_retries=run["max_retries"], recheck=intent)
    ctx["past_delivery_checks"] = [*ctx.get("past_delivery_checks", []), archive]
    ctx["active_preflight_recheck"] = ctx.pop("pending_preflight_recheck")
    trusted_review.clear(ctx)


def _check_archive(config, run, intent):
    ctx = run["context"]
    archives = ctx.get("past_delivery_checks") or []
    _need(archives and archives[-1].get("recheck") == intent, "missing archived preflight")
    previous = archives[-1]
    result = previous["trusted_result"]
    _need(previous["trusted_review_id"] == intent["review"]
          and trusted_review._binding(previous["trusted_preview"]) == intent["preview_sha256"]
          and contract.digest(result) == intent["result_sha256"] and _subject(previous) == intent["subject"],
          "changed source of preflight recheck")
    directory = _dir(config, intent.get("source_run", run["run_id"]), intent["review"])
    logs = [_hash(_log(directory, result["run_id"], row))
            for row in result["gate_summary"]["checks"]["verification"]]
    _need(logs == [s["log_sha256"] for s in intent["evidence"]["suites"]], "archived preflight log changed")


def sync_target(conn, config, run):
    intent = run["context"].get("active_preflight_recheck")
    from . import incomplete_review as timeout
    if timeout.applies(intent):
        return timeout.sync(conn, config, run, intent)
    _need(not run["context"].get("verification_only_recheck"), "missing timeout recheck")
    if intent:
        expected = _pinned(run, intent)
        _check_archive(config, run, intent)
        delivery_owner.check_adoption(conn, config, run, expected, recheck=True)
        return expected
    return None


def require_available(db, scope, subject):
    """All coordinators consult the same PR-wide registry before independent dispatch."""
    _need(not _record(db, scope, subject), "preflight recheck already owned or attempted")


def before_worker(ctx, preview, revision, *, resuming, config=None, run=None):
    """Validate a fresh preview. A timeout ticket is spent at supervised command admission."""
    subject = _subject(ctx, preview["verification_plan"], revision)
    intent = ctx.get("active_preflight_recheck")
    from . import incomplete_review as timeout
    if timeout.applies(intent):
        _need(config and run, "timeout recheck requires an active delivery")
        timeout.check(config, run, intent)
        directory = _dir(config, run["run_id"], ctx["trusted_review_id"])
    else:
        _need(not ctx.get("verification_only_recheck"), "missing timeout recheck")

    def check(db, row):
        if not intent:
            require_available(db, row["scope"], subject)
            return
        _need(subject == intent["subject"] and ctx["trusted_review_id"] != intent["review"]
              and trusted_review._binding(preview) == intent["preview_sha256"],
              "recheck requires the original preview and a fresh review")
        rec = _registered(db, row, intent, "started" if resuming else "parked")
        if timeout.applies(intent):
            timeout._ledger(db, row, intent)
            if not resuming:
                db.execute("UPDATE preflight_rechecks SET phase='armed',review_id=? WHERE scope=? AND subject=?",
                           (ctx["trusted_review_id"], row["scope"], subject))
                ownership._log(db, row, "preflight_recheck_armed", dict(subject=subject, review=ctx["trusted_review_id"]))
                return
        if resuming:
            _need(rec["review_id"] == ctx["trusted_review_id"], "different worker on recheck resume")
        else:
            db.execute("UPDATE preflight_rechecks SET phase='started',review_id=? WHERE scope=? AND subject=?",
                       (ctx["trusted_review_id"], row["scope"], subject))
            ownership._log(db, row, "preflight_recheck_started",
                           dict(subject=subject, review=ctx["trusted_review_id"]))
    owner = ownership.current()
    owner.guarded(check)
    if timeout.applies(intent):
        owner.preflight_ticket = dict(subject=subject, review=ctx["trusted_review_id"],
                                      intent_sha256=_hash(ownership._encode(intent).encode()),
                                      database=str(directory / "review.sqlite3"))


def check_dispatch(ctx):
    item = ctx["active_preflight_recheck"]

    def verify(db, row):
        rec = _record(db, row["scope"], item["subject"])
        _need(rec and rec["phase"] != "rejected", "repeated command or unverified test count before model dispatch")
        _need(_registered(db, row, item, "started")["review_id"] == ctx["trusted_review_id"],
              "no matching test command was started")
    ownership.current().guarded(verify)


def _passed(db, row, subject):
    record = db.execute("SELECT receipt FROM preflight_passes WHERE scope=? AND subject=?",
                        (row["scope"], subject)).fetchone()
    return record["receipt"] if record else False


def _match_counts(original, fresh):
    return [(s["command_sha256"], s.get("tests")) for s in original] == [
        (s["command_sha256"], s.get("tests")) for s in fresh] and not any(s.get("counts") for s in fresh)


def assess(config, run, ctx):
    """Return True to park a contradictory preflight before any repair, model or status."""
    owner = ownership.current()
    target = trusted_review.subject(ctx)
    subject = _subject(ctx)
    result = ctx["trusted_result"]
    receipt = trusted_review.receipt(ctx, ctx["trusted_outcome"])
    metadata = receipt.check(base=target["base"], head=target["head"], candidate=target["candidate"],
                             state=ctx["trusted_outcome"])
    intent = ctx.get("active_preflight_recheck")
    failed = any(r["exit_code"] for r in result["gate_summary"]["checks"]["verification"])
    from . import incomplete_review as timeout
    if timeout.applies(intent):
        original = timeout.completed(config, run, ctx, intent)
    else:
        _need(not ctx.get("verification_only_recheck"), "missing active timeout recheck")
        original = intent["evidence"]["suites"] if intent else None
    if not failed:
        if intent:
            _check_archive(config, run, intent)
            fresh = _evidence(config, run, ctx, replay=True)
            _need(fresh["subject"] == intent["subject"] and fresh["decision"] == "passed"
                  and _match_counts(original, fresh["suites"]),
                  "recheck command, test count or coverage changed")
            ctx["completed_preflight_recheck"] = dict(source=intent["review"], review=ctx["trusted_review_id"],
                                                       evidence=fresh)
            ctx.pop("active_preflight_recheck")

        def passed(db, row):
            if intent:
                rec = _registered(db, row, intent, "started")
                _need(rec["review_id"] == ctx["trusted_review_id"], "wrong preflight recheck worker")
                if timeout.applies(intent):
                    timeout._ledger(db, row, intent)
                db.execute("UPDATE preflight_rechecks SET phase='passed' WHERE scope=? AND subject=?",
                           (row["scope"], subject))
                ownership._log(db, row, "preflight_recheck_passed", ctx["completed_preflight_recheck"])
            db.execute("INSERT OR IGNORE INTO preflight_passes VALUES(?,?,?)",
                       (row["scope"], subject, metadata["review_sha256"]))
        owner.guarded(passed)
        return False

    _need(not ctx.get("verification_results"), "inconsistent failure after preflight")
    previous = owner.guarded(lambda db, row: _passed(db, row, subject))
    evidence = _evidence(config, run, ctx, previous=previous, replay=bool(intent))
    ctx["preflight_decision"] = evidence
    if evidence["decision"] == "repair":
        return False
    _need(delivery_owner.can_repair(run) and not owner.detached, "ambiguous preflight requires supervised recheck")

    def hold(db, row):
        _need(not _record(db, row["scope"], subject), "preflight recheck exhausted")
        item = _intent(run, evidence, _snapshot(db, row, run))
        item["receipt_sha256"] = metadata["review_sha256"]
        db.execute("INSERT INTO preflight_rechecks VALUES(?,?,?,?,'parked',NULL)",
                   (row["scope"], subject, row["run_key"], ownership._encode(item)))
        ownership._log(db, row, "preflight_recheck_parked", dict(subject=subject, review=item["review"]))
        return item
    _park(ctx, owner.guarded(hold))
    return True


def check_repair(run, owner, detail):
    """Check again before asking and after consent. Never admit a hold as a repair."""
    ctx = run["context"]
    if "candidate" not in detail:
        return
    _need("pending_preflight_recheck" not in ctx and "active_preflight_recheck" not in ctx,
          "unresolved preflight recheck")
    rows = ctx["trusted_result"]["gate_summary"]["checks"]["verification"]
    failed = any(r["exit_code"] for r in rows)
    if failed:
        decision = ctx.get("preflight_decision")
        expected = "repair"
    else:
        completed = ctx.get("completed_preflight_recheck") or {}
        if completed.get("review") != ctx["trusted_review_id"]:
            return
        decision = completed["evidence"]
        expected = "passed"
    _need(decision and decision["subject"] == _subject(ctx) and decision["decision"] == expected
          and contract.preflight_decision(decision["suites"]) == expected
          and len(decision["suites"]) == len(rows), "no matching test outcome for this repair")
    path = Path(ctx["deliver_candidate_worktree"]).parent / "reviews" / ctx["trusted_review_id"]
    for suite, row in zip(decision["suites"], rows):
        _need(suite["command_sha256"] == _hash(row["command"].encode())
              and suite["log_sha256"] == _hash(_log(path, ctx["trusted_result"]["run_id"], row)),
              "changed preflight before repair")
    if failed:
        _need(not owner.guarded(lambda db, row: _record(db, row["scope"], decision["subject"])
                                or _passed(db, row, decision["subject"])), "contradictory preflight before repair")
