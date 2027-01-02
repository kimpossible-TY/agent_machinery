"""Candidate-scoped goal evidence and the public, replayable work-item feed."""
from contextlib import nullcontext
import json
import re
from uuid import uuid4

from . import harness_capture

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_item_display (
  work_item_id TEXT PRIMARY KEY REFERENCES work_items(work_item_id),
  display_title TEXT NOT NULL,
  display_summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_item_events (
  cursor INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  work_item_id TEXT NOT NULL REFERENCES work_items(work_item_id),
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,
  at INTEGER NOT NULL,
  candidate_sha TEXT NOT NULL,
  payload TEXT NOT NULL,
  UNIQUE(work_item_id, seq)
);
CREATE TABLE IF NOT EXISTS work_item_relations (
  work_item_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('parent','supersedes')),
  related_run_id TEXT NOT NULL,
  PRIMARY KEY (work_item_id,run_id,kind,related_run_id),
  FOREIGN KEY(work_item_id,run_id) REFERENCES work_item_runs(work_item_id,run_id),
  FOREIGN KEY(work_item_id,related_run_id) REFERENCES work_item_runs(work_item_id,run_id)
);
CREATE TABLE IF NOT EXISTS work_item_epochs (
  work_item_id TEXT NOT NULL REFERENCES work_items(work_item_id),
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  epoch INTEGER NOT NULL REFERENCES work_item_events(cursor),
  PRIMARY KEY(work_item_id, run_id)
);
"""


def planner_display(task, *, required=False):
    if not required and "display_title" not in task and "display_summary" not in task:
        return {}
    result = {}
    for key, limit in (("display_title", 60), ("display_summary", 200)):
        value = task.get(key)
        if (not isinstance(value, str) or not re.search("[가-힣]", value)
                or not value.isprintable() or len(value) > limit):
            raise ValueError(f"invalid {key}")
        result[key] = value
    return result


def display_for(conn, item):
    # Read-only clients may open a pre-display DB without running migrations.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_item_display'").fetchone():
        return {}
    row = conn.execute("SELECT display_title,display_summary FROM work_item_display WHERE work_item_id=?",
                       (item,)).fetchone()
    return dict(row) if row else {}


def bind_display(conn, item, supplied):
    existing = display_for(conn, item)
    if existing and supplied and existing != supplied:
        raise ValueError("conflicting display for work_item_id")
    if supplied and not existing:
        conn.execute("INSERT INTO work_item_display(work_item_id,display_title,display_summary) VALUES (?,?,?)",
                     (item, supplied["display_title"], supplied["display_summary"]))
    return existing or supplied


def history(conn, item):
    return [event(row) for row in conn.execute(
        "SELECT * FROM work_item_events WHERE work_item_id=? ORDER BY seq", (item,)
    )]


def event(row):
    return dict(cursor=row["cursor"], event_id=row["event_id"], work_item_id=row["work_item_id"],
                seq=row["seq"], type="work_item." + row["kind"], occurred_at=row["at"],
                criteria_revision=1, candidate_sha=row["candidate_sha"], **json.loads(row["payload"]))


def append(conn, item, kind, sha, payload, now):
    if not conn.in_transaction:
        raise RuntimeError("work item and harness events require one transaction")
    event = conn.execute(
        """INSERT INTO work_item_events(event_id,work_item_id,seq,kind,at,candidate_sha,payload)
           SELECT ?,?,coalesce(max(seq),0)+1,?,?,?,? FROM work_item_events WHERE work_item_id=?""",
        (str(uuid4()), item, kind, now, sha, json.dumps(payload), item))
    check = payload.get("check", {})
    evidence = check.get("evidence", payload.get("evidence", []))
    harness_capture.append(conn, "work_item." + kind, now, dict(
        work_item_id=harness_capture.label(item), work_item_cursor=event.lastrowid,
        candidate_revision=sha, required_roles=[harness_capture.label(r) for r in payload.get("roles", [])],
        criterion=harness_capture.label(check.get("criterion")), status=check.get("status"),
        evidence=[dict(run_id=harness_capture.label(e["run_id"]), transition_seq=e["transition_seq"],
                       criterion=harness_capture.label(e.get("criterion", check.get("criterion"))))
                  for e in evidence],
    ))


def run_progress(conn, run):
    """Project one run's observed transitions onto stages shown on the work card."""
    stages = ["plan", "verify", "done"] if run["review_only"] else ["plan", "implement", "verify", "done"]
    mapping = {"INIT": "plan", "PLAN_VALIDATED": "plan", "MODEL_SELECTED": "plan",
               "EXECUTING": "implement", "FIX_LOOP": "implement", "VERIFYING": "verify",
               "GATING": "verify", "DONE": "done"}
    transitions = conn.execute("SELECT from_state,to_state,attempt_id FROM transition_events WHERE run_id=? ORDER BY seq",
                               (run["run_id"],))
    visited = set()
    current = None
    returned = False
    last_gate_attempt = 0
    for before, after, attempt_id in transitions:
        for state in (before, after):
            if mapping.get(state) in stages:
                current = mapping[state]
                visited.add(current)
        if before == "GATING" and after == "FIX_LOOP":
            returned = True
            last_gate_attempt = attempt_id or 0
    if mapping.get(run["state"]) in stages:
        current = mapping[run["state"]]
        visited.add(current)
    retry = None
    if current in ("implement", "verify") and run["state"] in ("EXECUTING", "VERIFYING"):
        step_filter = "step_name='exec'" if current == "implement" else "step_name LIKE 'verify:%'"
        latest = conn.execute(f"SELECT step_name,attempt FROM step_attempts WHERE run_id=? AND id>? AND {step_filter} "
                              "ORDER BY id DESC LIMIT 1", (run["run_id"], last_gate_attempt)).fetchone()
        if latest and latest["attempt"] > 1 and conn.execute(
            "SELECT 1 FROM step_attempts WHERE run_id=? AND step_name=? AND attempt<? AND id>? LIMIT 1",
            (run["run_id"], latest["step_name"], latest["attempt"], last_gate_attempt)
        ).fetchone():
            retry = dict(latest)
    failure = None
    if returned and last_gate_attempt:
        result = conn.execute("""SELECT coalesce(json_extract(result_json,'$.failures[0].role'),
                                  json_extract(result_json,'$.failures[0].gate')) FROM step_attempts
                                  WHERE id=? AND run_id=?""", (last_gate_attempt, run["run_id"])).fetchone()
        failure = result[0] if result else None
    return dict(run_id=run["run_id"], steps=stages, current=current, visited=[s for s in stages if s in visited],
                returned=returned, failure=failure, retry=retry, state=run["state"])


def require_registered(conn, item):
    row = conn.execute("SELECT * FROM work_items WHERE work_item_id=?", (item,)).fetchone()
    if row is None:
        raise ValueError("unknown work_item_id: " + item)
    return row


def status(conn, item, now):
    row = require_registered(conn, item)
    events = history(conn, item)
    checks = {}
    state, last_reached, sha = "unconfigured", None, None
    for e in events:
        kind = e["type"]
        sha = e["candidate_sha"]
        if kind in ("work_item.started", "work_item.reopened"):
            checks = {role: {"criterion": role, "status": "no_evidence", "evidence": []} for role in e["roles"]}
            state = "reopened" if kind.endswith("reopened") else "in_progress"
        elif kind == "work_item.checked":
            check = e["check"]
            checks[check["criterion"]] = check
        elif kind == "work_item.goal_reached":
            last_reached, state = e, "reached"
    runs = [dict(r) for r in conn.execute(
        """SELECT r.run_id,r.state,r.updated_at,r.pause_reason,r.resume_after,r.retry_count,
                  e.candidate_sha AS target_sha,e.cursor AS epoch,
                  coalesce(json_extract(r.context_json,'$.review_only'),0) AS review_only,
                  json_extract(r.context_json,'$.verification_roles') AS roles_json
           FROM work_item_runs l JOIN runs r USING(run_id)
           LEFT JOIN work_item_epochs b USING(work_item_id,run_id)
           LEFT JOIN work_item_events e ON e.cursor=b.epoch
           WHERE l.work_item_id=? ORDER BY r.created_at,r.run_id""", (item,))]
    relations = [dict(r) for r in conn.execute(
        "SELECT run_id,kind,related_run_id FROM work_item_relations WHERE work_item_id=?", (item,))]
    superseded = {r["related_run_id"] for r in relations if r["kind"] == "supersedes"}
    epoch = next((e["cursor"] for e in reversed(events)
                  if e["type"] in ("work_item.started", "work_item.reopened")), None)
    active = []
    for run in runs:
        run["roles"] = json.loads(run.pop("roles_json") or "[]")
        if run["epoch"] == epoch and run["run_id"] not in superseded:
            active.append(run)
    activity = _activity(active, checks, state)
    progress = [run_progress(conn, run) for run in active]
    last = events[-1] if events else {}
    return dict(work_item_id=item, project_id=row["project_id"], title=row["title"], **display_for(conn, item),
                acceptance=json.loads(row["acceptance_json"]), state=state, candidate_sha=sha,
                criteria_revision=1, as_of_seq=last.get("seq", 0), state_event_id=last.get("event_id"),
                state_changed_at=last.get("occurred_at", row["created_at"]), observed_at=now,
                checks=list(checks.values()), last_reached=last_reached, pr_merge_status="unknown",
                events=events, runs=runs, relations=relations, activity=activity, progress=progress)


def _activity(runs, checks, state):
    if state == "reached":
        return "reached"
    if not runs:
        return "awaiting_run"
    outstanding = {role for role, check in checks.items() if check["status"] != "pass"}
    live = [r for r in runs if r["state"] not in ("BLOCKED", "FAILED", "CANCELLED", "DONE")]
    if live and all(r["state"] == "PAUSED_APPROVAL" and r["pause_reason"] in
                    ("needs_approval", "spec_change_requires_approval") for r in live):
        if outstanding.issubset({role for r in live for role in r["roles"]}):
            return "awaiting_approval"
    covered = {role for r in runs for role in r["roles"]}
    if not live and outstanding.issubset(covered) and any(
        checks[role]["status"] in ("fail", "blocked") for role in outstanding
    ):
        return "blocked"
    return "in_progress"


def _remaining_checks(current):
    """Find each active role's last verdict since the most recent start or reopen."""
    active = {r["run_id"] for r in current["progress"]}
    remaining = {}
    for event in reversed(current["events"]):
        if event["type"] in ("work_item.started", "work_item.reopened"):
            break
        if event["type"] != "work_item.checked" or event["candidate_sha"] != current["candidate_sha"]:
            continue
        check = event["check"]
        if check["evidence"] and all(e["run_id"] in active for e in check["evidence"]):
            # The latest remaining verdict wins, including failures and unknowns.
            remaining.setdefault(check["criterion"], check)
    return remaining


def _record_goal_if_complete(conn, item, sha, checks, now):
    if checks and all(c["status"] == "pass" for c in checks.values()):
        append(conn, item, "goal_reached", sha, {"evidence": [
            dict(criterion=c["criterion"], **c["evidence"][0]) for c in checks.values()]}, now)


def relate(conn, item, run, kind, other, now):
    ids = [r[0] for r in conn.execute("""SELECT r.run_id FROM work_item_runs l JOIN runs r USING(run_id)
        WHERE work_item_id=? AND run_id IN (?,?) ORDER BY r.rowid""", (item, run, other))]
    if ids != [other, run]:
        raise ValueError("relationship requires an earlier linked run of this work item")
    inserted = conn.execute("INSERT OR IGNORE INTO work_item_relations VALUES (?,?,?,?)",
                            (item, run, kind, other)).rowcount
    if not inserted or kind != "supersedes":
        return
    current = status(conn, item, now)
    if current["state"] == "reached":
        return
    checks = {c["criterion"]: c for c in current["checks"]}
    affected = [role for role, c in checks.items() if any(e["run_id"] == other for e in c["evidence"])]
    if not affected:
        return
    remaining = _remaining_checks(current)
    sha = current["candidate_sha"]
    for role in affected:
        checks[role] = remaining.get(role, dict(criterion=role, status="no_evidence", evidence=[]))
        append(conn, item, "checked", sha, {"check": checks[role]}, now)
    _record_goal_if_complete(conn, item, sha, checks, now)


def select_candidate(conn, item, sha, roles, actor, reason, now, expected_seq=None):
    """Serialize the sequence check with the candidate and audit writes."""
    from . import store

    with nullcontext() if conn.in_transaction else store.transaction(conn):
        _select_candidate(conn, item, sha, roles, actor, reason, now, expected_seq)


def _select_candidate(conn, item, sha, roles, actor, reason, now, expected_seq):
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ValueError("expected full lowercase candidate SHA")
    current = status(conn, item, now)
    existing = [c["criterion"] for c in current["checks"]]
    if expected_seq is None and existing:
        if sha == current["candidate_sha"] and roles == existing:
            return
        raise ValueError("work item already configured")
    if expected_seq is not None:
        if not existing or current["as_of_seq"] != expected_seq:
            raise ValueError("work item changed; read current status")
        if not actor.strip() or not reason.strip():
            raise ValueError("reopen requires actor and reason")
        roles = existing
    if not roles or any(not r.strip() for r in roles) or len(set(roles)) != len(roles):
        raise ValueError("expected unique required verifier roles")
    append(conn, item, "started" if expected_seq is None else "reopened", sha,
           dict(roles=roles, requested_by=actor, reason=reason,
                reopens_event_id=(current["last_reached"] or {}).get("event_id")), now)


def bind(conn, item, run):
    conn.execute("""INSERT OR IGNORE INTO work_item_epochs
        SELECT work_item_id,?,cursor FROM work_item_events
        WHERE work_item_id=? AND kind IN ('started','reopened') ORDER BY seq DESC LIMIT 1""", (run, item))


def _typed_map(ctx, key):
    """Return a typed mapping for consumed checkpoint evidence, or None if corrupt.

    Absent and explicit ``None`` optional fields retain their legacy empty-map
    meaning (for example the initial ``gate_summary`` value).  Any other
    non-mapping value is corrupt evidence and must not be consumed.
    """
    value = ctx.get(key)
    if value is None:
        return {}
    return value if isinstance(value, dict) else None


def eligible_results(ctx, sha, *, replay=False):
    """Use the same role-specific checkout proofs for live and replayed evidence."""
    if not isinstance(ctx, dict) or not sha or ctx.get("dry_run"):
        return {}
    results = _typed_map(ctx, "verification_results")
    if results is None:
        return {}
    if replay:
        proof = _typed_map(ctx, "verification_preflight")
        if proof is None:
            return {}
        if proof.get("candidate_sha") != sha or proof.get("dirty") is not False:
            return {}
        gate_summary = _typed_map(ctx, "gate_summary")
        if gate_summary is None:
            return {}
        checks = gate_summary.get("checks", {})
        if not isinstance(checks, dict):
            return {}
        gate = checks.get("repo_status", {})
        if not isinstance(gate, dict):
            return {}
        if gate and (gate.get("head") != sha or gate.get("dirty") is not False):
            return {}
        if "work_item_role_checkouts" not in ctx:
            # Preserve preflight-only replay for legacy runs without a checkout field.
            # An explicit failed checkout must never fall back to preflight.
            return results if ctx.get("work_item_verified_checkout", sha) == sha else {}
    proofs = _typed_map(ctx, "work_item_role_checkouts")
    if proofs is None:
        return {}
    return {role: result for role, result in results.items() if proofs.get(role) == sha}


def record_results(conn, run, sha, records, results, previous, now, only_item=None, *, transition=None):
    if not isinstance(results, dict) or not results:
        return
    if not isinstance(previous, dict):
        previous = {}
    for link in conn.execute("""SELECT l.work_item_id FROM work_item_epochs l
            JOIN work_item_events e ON e.cursor=l.epoch WHERE l.run_id=? AND e.candidate_sha=?
            AND NOT EXISTS (SELECT 1 FROM work_item_events n WHERE n.work_item_id=e.work_item_id
            AND n.seq>e.seq AND n.kind IN ('started','reopened'))""", (run, sha)).fetchall():
        item = link["work_item_id"]
        if only_item is not None and item != only_item:
            continue
        current = status(conn, item, now)
        if current["state"] == "reached" or any(
            edge["kind"] == "supersedes" and edge["related_run_id"] == run for edge in current["relations"]
        ):
            continue
        checks = {c["criterion"]: c for c in current["checks"]}
        for role in checks:
            result = results.get(role)
            if not isinstance(result, dict) or result.get("checked_sha") != sha:
                continue
            attempts = [r for r in records if r.step_name == f"verify:{role}" or r.step_name.startswith(f"verify:{role}:")]
            if not attempts and previous.get(role) == result:
                continue
            rec = attempts[-1] if attempts else None
            verdict = result.get("verdict")
            if verdict not in ("pass", "fail", "blocked", "unverified"):
                continue
            if verdict == "pass" and (result.get("unverified_items") or (rec and (rec.status != "ok" or rec.exit_code != 0))):
                verdict = "unverified"
            if transition is None:
                raise ValueError("missing verification transition")
            evidence = dict(run_id=run, step_name=rec.step_name if rec else None,
                            attempt=rec.attempt if rec else None, verdict=verdict,
                            checked_at=rec.finished_at if rec else now, transition_seq=transition)
            check = dict(criterion=role, status=verdict, evidence=[evidence])
            if checks[role] != check:
                checks[role] = check
                append(conn, item, "checked", sha, {"check": check}, now)
        _record_goal_if_complete(conn, item, sha, checks, now)


def attach_existing(conn, item, run_id, now):
    """Adopt one explicitly selected run; replay only clean, SHA-bound recorded results."""
    from . import harness_history, store

    run = store.load_run(conn, run_id)
    current = status(conn, item, now)
    sha = current["candidate_sha"]
    if not sha or run["current_sha"] != sha:
        raise ValueError("run SHA differs from work item candidate")
    store.link_work_item(conn, item, run_id, now=now)
    ctx = run["context"]
    results = eligible_results(ctx, sha, replay=True)
    if not results:
        return
    # Recover the original transition, including earlier members of the
    # same verification batch. A later gate is not evidence for this role.
    records = {}
    for row in conn.execute("""SELECT id, step_name, attempt, status, started_at, finished_at, exit_code
                               FROM step_attempts WHERE run_id=? ORDER BY id""", (run_id,)):
        fields = dict(row)
        attempt_id = fields.pop("id")
        records[attempt_id] = store.AttemptRecord(**fields)
    _, links = harness_history._timeline(run, store.list_transition_events(conn, run_id), records, set())
    for role, result in results.items():
        prefix = "verify:" + role
        selected = next((i for i, r in reversed(records.items()) if r.finished_at is not None
                         and (r.step_name == prefix or r.step_name.startswith(prefix + ":"))), None)
        if selected not in links:
            continue
        rec = records[selected]
        epoch = next((e for e in reversed(current["events"])
                      if e["type"] in ("work_item.started", "work_item.reopened")), {})
        if epoch.get("type") == "work_item.reopened" and rec.started_at <= epoch["occurred_at"]:
            continue
        seen = [entry for e in current["events"] if e["type"] == "work_item.checked"
                for entry in e["check"]["evidence"]]
        if any(e["run_id"] == run_id and e["step_name"] == rec.step_name
               and e["attempt"] == rec.attempt for e in seen):
            continue
        current_evidence = [e for c in current["checks"] if c["criterion"] == role for e in c["evidence"]]
        if not any(e["checked_at"] >= rec.finished_at for e in current_evidence):
            record_results(conn, run_id, sha, [rec], {role: result}, {}, now,
                           only_item=item, transition=links[selected][0])


def add_commands(sub):
    parser = sub.add_parser("work-item")
    commands = parser.add_subparsers(dest="work_command", required=True)
    register = commands.add_parser("register")
    register.add_argument("--id", required=True)
    register.add_argument("--project", required=True)
    register.add_argument("--title", required=True)
    register.add_argument("--plan", help="Planner JSON containing public display metadata")
    register.add_argument("--task-id")
    register.add_argument("--acceptance", action="append", required=True)
    register.add_argument("--require-role", action="append", required=True)
    register.add_argument("--candidate-sha", required=True)
    reopen = commands.add_parser("reopen")
    reopen.add_argument("--id", required=True)
    reopen.add_argument("--candidate-sha", required=True)
    reopen.add_argument("--requested-by", required=True)
    reopen.add_argument("--reason", required=True)
    reopen.add_argument("--expected-seq", type=int, required=True)
    attach = commands.add_parser("attach")
    attach.add_argument("--id", required=True)
    attach.add_argument("--run-id", required=True)
    relation = commands.add_parser("relate")
    relation.add_argument("--id", required=True)
    relation.add_argument("--run-id", required=True)
    relation.add_argument("--kind", choices=["parent", "supersedes"], required=True)
    relation.add_argument("--related-run-id", required=True)
    commands.add_parser("status").add_argument("--id", required=True)
    commands.add_parser("list")
    events = commands.add_parser("events")
    events.add_argument("--after", type=int, default=0)
    events.add_argument("--id")
    for command in commands.choices.values():
        command.add_argument("--json", action="store_true", help="JSON output (default)")


def command(args, db, now):
    from contextlib import closing
    from . import store

    action = args.work_command
    display = {}
    if action == "register":
        if (args.plan is None) != (args.task_id is None):
            raise ValueError("register requires --plan and --task-id together")
        if args.plan is not None:
            from .state_machine import _read_plan_task, _resolve_work_item
            task = _read_plan_task(args.plan, args.task_id)[2]
            _resolve_work_item(task, args.id)
            display = planner_display(task)
    if action in ("register", "reopen", "relate", "attach"):
        with closing(store.connect(db)) as conn, store.transaction(conn):
            if action == "register":
                store.register_work_item(conn, work_item_id=args.id, project_id=args.project,
                                         title=args.title, acceptance=args.acceptance, now=now)
                if display:
                    bind_display(conn, args.id, display)
                select_candidate(conn, args.id, args.candidate_sha, args.require_role, None, None, now)
            elif action == "attach":
                attach_existing(conn, args.id, args.run_id, now)
            elif action == "relate":
                relate(conn, args.id, args.run_id, args.kind, args.related_run_id, now)
            else:
                select_candidate(conn, args.id, args.candidate_sha, None, args.requested_by,
                                 args.reason, now, args.expected_seq)
            return status(conn, args.id, now)

    if db.is_symlink():
        raise ValueError("refusing symlink database path")
    with closing(store.connect(db, read_only=True)) as conn:
        if action == "events":
            rows = conn.execute("""SELECT * FROM work_item_events WHERE cursor>? AND
                (? IS NULL OR work_item_id=?) ORDER BY cursor LIMIT 200""", (args.after, args.id, args.id))
            events = [event(row) for row in rows]
            return dict(events=events, next_cursor=events[-1]["cursor"] if events else args.after)
        if action == "status":
            return status(conn, args.id, now)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "work_item_events" not in tables:
            return dict(available=False, items=[], observed_at=now)
        return dict(available=True, observed_at=now, cursor=conn.execute(
            "SELECT coalesce(max(cursor),0) FROM work_item_events").fetchone()[0],
            items=[status(conn, r[0], now) for r in conn.execute(
                "SELECT work_item_id FROM work_items ORDER BY project_id,title,work_item_id")])
