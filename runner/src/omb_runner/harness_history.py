"""Read-only projections of pre-instrumentation runner records.

A final row is a snapshot, never an observation at creation or at a prior step.
Do not call the live event constructors here: they fingerprint today's installation.
"""
from collections import Counter, defaultdict
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from types import SimpleNamespace

from . import harness_capture as capture
from .harness_capture import digest, label, revision, _count, _obj

TERMINAL = {"DONE", "BLOCKED", "FAILED", "CANCELLED"}
STATES = TERMINAL | {"INIT", "PLAN_VALIDATED", "SCOPE_VALIDATED", "MODEL_SELECTED", "DELIVER_SYNC", "DELIVER_PREPUSH", "EXECUTING",
                     "VERIFYING", "GATING", "DELIVER_PUSH", "DELIVER_PUBLISH", "FIX_LOOP", "AUTHORING", "ARCHITECT_REWRITE",
                     "SCOPED_FIX_LOOP", "PAUSED_QUOTA", "PAUSED_APPROVAL"}
MODEL_STEPS = {"exec", "authoring", "architect_rewrite", "scoped_fix", "verify"}


def _bool(value):
    return value if type(value) is bool else None


def _list(value):
    return value if isinstance(value, list) else []


def _object(raw, issues, issue):
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except (ValueError, TypeError, RecursionError):
        pass
    issues.add(issue)
    return {}


def _logs(root, run_id, row, enabled, duplicates):
    """Resolve a recorded log *name* under the selected local state directory.

    Old DBs can store moved absolute paths. Never open those paths or follow links.
    """
    if not enabled:
        return "not_requested", None
    executor = row["executor"]
    if executor not in capture.USAGE_SOURCES:
        return "unsupported", None
    path = row["stdout_log_path"]
    if not path:
        return "not_recorded", None
    if not isinstance(path, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:@+-]{0,150}", run_id):
        return "unsafe", None
    step = row["step_name"]
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", step)
    hashed = safe[:110] + "-" + hashlib.sha256(step.encode("utf-8", "surrogatepass")).hexdigest()
    name = Path(path).name
    # Restarts can reserve a fresh stream for the same logical attempt.
    original = re.sub(r"\.run-[0-9a-f]{16}(?=\.stdout\.log\Z)", "", name)
    if (Path(path).parts[-4:] != ("runs", run_id, "logs", name)
            or original not in (f"{safe}-attempt-{row['attempt']}.stdout.log",
                                f"{hashed}-attempt-{row['attempt']}.stdout.log")):
        return "unsafe", None
    if name in duplicates:
        return "ambiguous", None
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        with ExitStack() as files:
            fd = None
            for directory in (root, run_id, "logs"):
                fd = os.open(directory, flags | os.O_DIRECTORY, dir_fd=fd)
                files.callback(os.close, fd)
            log = files.enter_context(os.fdopen(os.open(name, flags | os.O_NONBLOCK, dir_fd=fd), "rb"))
            info = os.fstat(log.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return "unsafe", None
            if not info.st_size:
                return "empty", None
            start, end = row["started_at"], row["finished_at"]
            if start is None or end is None or not start <= int(info.st_mtime) <= end:
                return "outside_window", None
            usage = capture._accounting(log, executor, info.st_size,
                                        row["exit_code"] != 0 or row["status"] == "timed_out")
            after = os.fstat(log.fileno())
            if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                return "changed", None
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unreadable", None
    return (usage["coverage"], usage) if usage else ("no_usage", None)


def _attempt_row(row, issues):
    result = row["result_json"]
    if result is not None:
        result = _object(result, issues, "invalid_attempt_result")
        if result.get("truncated") is True:
            issues.add("truncated_attempt_result")
    if _count(row["started_at"]) is None or _count(row["attempt"]) is None or not row["step_name"]:
        raise ValueError("invalid required attempt fields")
    if _count(row["finished_at"]) is None or row["finished_at"] < row["started_at"]:
        issues.add("invalid_attempt_time")
    return SimpleNamespace(
        step_name=row["step_name"], attempt=row["attempt"], status=row["status"],
        executor=row["executor"], model=row["model"], profile_id=row["profile_id"],
        quota_group=row["quota_group"], started_at=row["started_at"], finished_at=_count(row["finished_at"]),
        exit_code=row["exit_code"] if type(row["exit_code"]) is int else None,
        result_json=result, evidence_sha256=row.get("evidence_sha256"), request_metadata=(),
    )


def _timeline(run, events, records, issues):
    """One old transition points to only the last attempt of a batch.

    Match by FK first. Infer only contiguous verifier batches with consistent
    order, run, phase and time bounds. No nearest-time or cross-run joining.
    """
    anchors = Counter(e["attempt_id"] for e in events if e["attempt_id"] is not None)
    links, steps = {}, []
    state, at, last = "INIT", run["created_at"], 0
    pending = iter(records)
    for e in events:
        seq, pointer = e["seq"], e["attempt_id"]
        if state != e["from_state"] or e["to_state"] not in STATES:
            issues.add("chain_gap")
        if e["at"] < at or e["at"] > run["updated_at"]:
            issues.add("invalid_transition_time")
        rec = records.get(pointer)
        if pointer is not None:
            if not rec or anchors[pointer] != 1 or pointer <= last:
                issues.add("invalid_pointer")
            else:
                links[pointer] = (seq, "direct")
                batch = []
                for i in pending:
                    batch.append(i)
                    if i == pointer:
                        break
                if not issues.intersection({"invalid_pointer", "chain_gap", "invalid_transition_time"}) and (
                    e["from_state"] == "VERIFYING" and len(batch) > 1
                    and pointer - batch[0] + 1 == len(batch)
                    and all(i == pointer or i not in anchors for i in batch)
                    and all(records[i].step_name.startswith("verify:") and records[i].step_name != "verify:preflight"
                            and records[i].finished_at is not None
                            and at <= records[i].started_at <= records[i].finished_at <= e["at"] for i in batch)
                ):
                    links.update({i: (seq, "inferred_batch") for i in batch[:-1]})
                last = pointer
        steps.append(dict(seq=seq, at=e["at"], from_state=label(e["from_state"]), state=label(e["to_state"]),
                          direct_attempt_id=pointer if pointer in links else None,
                          signal=capture._signal(e["reason"] or "", e["to_state"], [rec] if rec else []),
                          reason_sha256=digest(e["reason"])))
        state, at = e["to_state"], e["at"]
    if state != run["state"]:
        issues.add("state_mismatch")
    if len(links) != len(records):
        issues.add("unlinked_attempt")
    return steps, links


def _selection(result):
    assessment = _obj(result.get("assessment"))
    primary = _obj(result.get("selection") or result.get("primary"))
    order = _list(result.get("candidate_order"))
    if not order and primary.get("id"):
        order = [p.get("id") for p in [primary, *_list(result.get("fallbacks")),
                                       *_list(result.get("deferred_fallbacks"))] if isinstance(p, dict)]
    return dict(policy=label(result.get("policy_version")), simulation=_bool(result.get("simulation")),
                intent=label(assessment.get("routing_intent")), minimum_tier=_count(assessment.get("minimum_tier")),
                complexity_tier=_count(assessment.get("complexity_tier")),
                impact_tier=_count(assessment.get("impact_tier")), requires_gui=_bool(assessment.get("requires_gui")),
                candidate_order=[label(p) for p in order])


def _gate_detail(rec, result):
    checks = _obj(result.get("checks"))
    repo = _obj(checks.get("repo_status"))
    advisory = result.get("advisory_unverified", checks.get("advisory_unverified"))
    # An absent map predates the check. An empty map records no advisory roles.
    roles = None
    if isinstance(advisory, dict) and all(isinstance(v, list) for v in advisory.values()):
        roles = sorted(label(k) for k, items in advisory.items() if k and items)
    return dict(candidate_revision=revision(repo.get("head")) or capture._sha256(rec.evidence_sha256),
                candidate_dirty=_bool(repo.get("dirty")), advisory_roles=roles)


def _attempts(root, run_id, rows, records, steps, links, with_usage):
    names = Counter(Path(r["stdout_log_path"]).name for r in rows if isinstance(r["stdout_log_path"], str))
    duplicates = {name for name, count in names.items() if count > 1}
    first_fix = next((e["seq"] for e in steps if e["state"] == "FIX_LOOP"), None)
    preflight, out = None, []
    for row in rows:
        i = row["id"]
        seq, link = links.get(i, (None, "unlinked"))
        rec = records[i]
        result = _obj(rec.result_json)
        step = rec.step_name.split(":")[0]
        if step == "exec":
            preflight = None
        if rec.step_name == "verify:preflight":
            preflight = _list(result.get("results"))
        reused = bool(preflight and _obj(result.get("checks")).get("verification") == preflight)
        retry = seq is not None and first_fix is not None and seq > first_fix
        attempt = capture._attempt(rec, i, retry, reused)
        if step == "exec" and seq is None:
            attempt["role"] = "other"
        status, usage = "not_applicable", None
        if step in MODEL_STEPS and rec.step_name != "verify:preflight" and (rec.model or row["stdout_log_path"]):
            status, usage = _logs(root, run_id, row, with_usage, duplicates)
        unverified = result.get("unverified_items") if step == "verify" else None
        out.append(dict(transition_seq=seq, link=link, attempt=attempt, log_status=status, usage=usage,
                        unverified_count=len(unverified) if isinstance(unverified, list) else None,
                        gate=_gate_detail(rec, result) if step == "gate" else None,
                        selection=_selection(result) if step == "model_select" else None))
    return out


def _final_gate_step(source, steps, records, candidate):
    if not steps or steps[-1]["state"] != "DONE":
        return None
    final = steps[-1]
    if final["from_state"] == "GATING":
        return final
    if source != "omb" or final["from_state"] != "DELIVER_PUBLISH":
        return None
    publication = records.get(final["direct_attempt_id"])
    result = _obj(publication.result_json) if publication else {}
    if (not publication or publication.step_name != "deliver_publish"
            or publication.status != "ok" or publication.exit_code != 0
            or result.get("status") != "published" or result.get("candidate_sha") != candidate
            or result.get("github_status") not in (None, "success")):
        return None
    # A publication may pause and resume. Stop at any other state so a prior
    # candidate's gate cannot attest a later publication after resync.
    for step in reversed(steps[:-1]):
        edge = (step["from_state"], step["state"])
        if edge == ("GATING", "DELIVER_PUBLISH"):
            return step
        # A stopped publisher may record the interruption and one or more
        # takeovers. These events run no new gate or publication attempt.
        if (edge == ("DELIVER_PUBLISH", "DELIVER_PUBLISH")
                and step["direct_attempt_id"] is None
                and step["reason_sha256"] in (digest("delivery_interrupted"),
                                              digest("publication_owner_replaced"))):
            continue
        if edge not in (("DELIVER_PUBLISH", "PAUSED_APPROVAL"), ("PAUSED_APPROVAL", "DELIVER_PUBLISH")):
            break
    return None


def _gate(source, state, final_gate, records, candidate, verified):
    if state != "DONE":
        return "not_done"
    if final_gate is None:
        return "unproven"
    gate = records.get(final_gate["direct_attempt_id"])
    if (not gate or gate.step_name.split(":")[0] != "gate" or gate.status not in ("ok", "passed")
            or gate.exit_code != 0 or _obj(gate.result_json).get("passed") is not True or not candidate):
        return "unproven"
    if source == "math":
        return "matched_file" if verified == candidate == capture._sha256(gate.evidence_sha256) else "unproven"
    repo = _obj(_obj(gate.result_json.get("checks")).get("repo_status"))
    if repo.get("head") != candidate or type(repo.get("dirty")) is not bool:
        return "unproven"
    return "matched_dirty" if repo["dirty"] else "matched_clean"


def measured(entry, *fields):
    return entry["log_status"] == "full_stream" and all(entry["usage"][k] is not None for k in fields)


def _coverage(attempts, enabled, *fields):
    if not attempts:
        return "no_model_attempt"
    if not enabled:
        return "not_requested"
    complete = sum(measured(entry, *fields) for entry in attempts)
    return "all" if complete == len(attempts) else "some" if complete else "none"


def _last_context(source, run, ctx, records):
    # These fields may have been edited on approval, retry, or resume.
    if source == "omb":
        review = _bool(ctx.get("review_only"))
        worker = any(r.step_name == "exec" for r in records.values())
        mode = "review" if review else "implementation" if review is False or worker else None
        task = _obj(ctx.get("task_snapshot"))
        fields = ("goal", "acceptance", "verification", "write_paths")
        signature = [task[k] for k in fields] if all(k in task for k in fields) else None
        request = _obj(ctx.get("selector_input"))
        options = ctx
    else:
        mode = "authoring" if ctx.get("authoring_prompt") else "repair" if "scope_args" in ctx else None
        signature = [run["target_file"], ctx.get("scope_args"), ctx.get("authoring_prompt")] if "scope_args" in ctx else None
        options = request = _obj(ctx.get("routing_request"))
    policy = ctx.get("verification_policy")
    return dict(mode=mode, task_sha256=digest(signature) if signature else None,
                policy_sha256=digest(policy) if isinstance(policy, dict) else None,
                stage=label(_obj(ctx.get("verification_plan")).get("stage")),
                requested_profile=label(request.get("requested_profile") or request.get("profile_id")),
                intent=label(request.get("routing_intent")) if source == "omb" else "math",
                live_requested=_bool(options.get("live_selector")),
                decision_file_supplied=bool(options["decision_file"]) if "decision_file" in options else None,
                dry_run=_bool(ctx.get("dry_run")))


def _run(source, key, root, run, events, rows, items, with_usage, now):
    issues = set()
    rid = run["run_id"]
    if not isinstance(rid, str) or not rid or run["state"] not in STATES:
        raise ValueError("invalid run identity or state")
    if (run["updated_at"] < run["created_at"] or run["created_at"] < 0
            or run["updated_at"] > now + 60):
        issues.add("invalid_run_time")
    ctx = _object(run["context_json"], issues, "invalid_context")
    records = {row["id"]: _attempt_row(row, issues) for row in rows}
    if any(r.started_at < run["created_at"] or (r.finished_at is not None and r.finished_at > run["updated_at"])
           for r in records.values()):
        issues.add("invalid_attempt_time")
    if len(records) != len(rows):
        raise ValueError("duplicate attempt id")
    if len({(r.step_name, r.attempt) for r in records.values()}) != len(rows):
        issues.add("duplicate_attempt_number")
    steps, links = _timeline(run, events, records, issues)
    if source == "omb" and sum(t["from_state"] == "FIX_LOOP" and t["state"] == "EXECUTING"
                               for t in steps) != run["retry_count"]:
        issues.add("retry_mismatch")
    attempts = _attempts(root, rid, rows, records, steps, links, with_usage)
    model_attempts = [entry for entry in attempts if entry["log_status"] != "not_applicable"]
    candidate = revision(run["current_sha" if source == "omb" else "current_sha256"])
    verified = capture._sha256(run.get("verified_gate_sha256"))
    gate_step = _final_gate_step(source, steps, records, candidate)
    gate = _gate(source, run["state"], gate_step, records, candidate, verified)
    if gate == "unproven":
        issues.add("done_without_gate_proof")
    advisory = "not_applicable"
    if source == "omb" and run["state"] == "DONE":
        final_gate = next((a["gate"] for a in attempts if gate_step and a["link"] == "direct"
                           and a["transition_seq"] == gate_step["seq"]), None)
        roles = _obj(final_gate).get("advisory_roles")
        advisory = "not_recorded" if roles is None else "has_unverified" if roles else "none_reported"
    context = _last_context(source, run, ctx, records)
    simulated = any(a["selection"] and a["selection"]["simulation"] is True for a in attempts)
    if issues:
        cohort = "conflict"
    elif context["dry_run"] or simulated:
        cohort = "dry_or_simulated"
    elif run["state"] not in TERMINAL:
        cohort = "nonterminal"
    elif not run["authorized"] or context["dry_run"] is None:
        cohort = "unconfirmed_execution"
    else:
        cohort = "terminal"
    return dict(
        schema_version=1, kind="run.history", source=source, source_key=key,
        record_id=digest([key, "run", rid]), run_id=label(rid), project_key=digest(
            run.get("canonical_repo_root") or run["repo_root"]),
        task_id=label(run.get("task_id")), plan_id=label(run.get("plan_id")), work_item_ids=sorted(items),
        scope=label(run.get("scope_mode")), created_at=run["created_at"], updated_at=run["updated_at"],
        state=run["state"], retry_count=run["retry_count"], max_retries=run["max_retries"],
        authorized=bool(run["authorized"]), base_revision=revision(run["base_sha" if source == "omb" else "base_sha256"]),
        candidate_revision=candidate, verified_revision=verified, catalog_sha256=capture._sha256(run.get("resolved_catalog_sha")),
        last_context=context, transitions=steps, attempts=attempts,
        quality=dict(issues=sorted(issues), cohort=cohort, gate_evidence=gate, final_advisory=advisory,
                     model_attempts=len(model_attempts),
                     token_coverage=_coverage(model_attempts, with_usage, "input_tokens", "output_tokens"),
                     cost_coverage=_coverage(model_attempts, with_usage, "reported_cost_usd"),
                     simulation_observed=simulated,
                     gate_baseline=cohort == "terminal" and gate in ("matched_file", "matched_clean")),
    )


def _work_event(key, row, links, seqs):
    issues = set()
    raw = _object(row["payload"], issues, "invalid_payload")
    check = _obj(raw.get("check"))
    refs = []
    for ref in _list(check.get("evidence", raw.get("evidence"))):
        ref = _obj(ref)
        rid = ref.get("run_id")
        seq = _count(ref.get("transition_seq"))
        bound = (isinstance(rid, str) and rid in links and row["work_item_id"] in links[rid]
                 and seq is not None and seqs.get(seq) == rid)
        if not bound:
            issues.add("unresolved_evidence")
        refs.append(dict(run_id=label(rid), transition_seq=seq, resolved=bound,
                         criterion=label(ref.get("criterion", check.get("criterion")))))
    status = check.get("status")
    if status not in ("pass", "fail", "blocked", "unverified", "no_evidence", None):
        issues.add("invalid_status")
        status = None
    if row["kind"] == "goal_reached" and not refs:
        issues.add("unresolved_evidence")
    return dict(schema_version=1, kind="work_item.history", source="omb", source_key=key,
                record_id=digest([key, "work_item", row["event_id"]]), work_item_id=label(row["work_item_id"]),
                cursor=row["cursor"], seq=row["seq"], at=row["at"], action=label(row["kind"]),
                candidate_revision=revision(row["candidate_sha"]), criterion=label(check.get("criterion")),
                status=status, required_roles=[label(role) for role in _list(raw.get("roles"))],
                evidence=refs, issues=sorted(issues))


def project(conn, db, source, stream, key, with_usage, now, counts):
    """Iterate one consistent read transaction; omit every live or partially observed run."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"runs", "step_attempts", "transition_events"}
    if not required <= tables:
        raise ValueError("missing historical runner tables")
    ids = {r[0] for r in conn.execute("SELECT run_id FROM runs")}
    if None in ids or len(ids) != conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]:
        raise ValueError("invalid source run keys")
    live, partial, observed_work = set(), set(), set()
    if "harness_events" in tables:
        for e in conn.execute("SELECT source,schema_version,kind,run_id,data_json FROM harness_events"):
            if not stream or e["source"] != source or e["schema_version"] != capture.VERSION:
                raise ValueError("unknown capture stream or version")
            if e["kind"] == "run.created":
                live.add(e["run_id"])
            elif e["kind"] == "run.transition":
                partial.add(e["run_id"])
            elif e["kind"].startswith("work_item.") and e["kind"] != "work_item.linked":
                observed_work.add(json.loads(e["data_json"])["work_item_cursor"])
    partial -= live
    if not (live | partial) <= ids:
        raise ValueError("orphan live event")
    selected = ids - live - partial
    counts.update(total_runs=len(ids), excluded_live=len(live), excluded_partial=len(partial),
                  historical_runs=len(selected))
    events, links, ownership = defaultdict(list), defaultdict(set), {}
    for e in conn.execute("SELECT * FROM transition_events ORDER BY seq"):
        rid = e["run_id"]
        if rid not in ids:
            raise ValueError("orphan transition")
        if rid in selected:
            events[rid].append(e)
            ownership[e["seq"]] = rid
    if conn.execute("""SELECT 1 FROM step_attempts a LEFT JOIN runs r ON r.run_id=a.run_id
                    WHERE r.run_id IS NULL LIMIT 1""").fetchone():
        raise ValueError("orphan attempt")
    if source == "omb" and "work_item_runs" in tables:
        for rid, item in conn.execute("SELECT run_id,work_item_id FROM work_item_runs"):
            if rid in selected:
                links[rid].add(item)
    root = db.resolve().parent / "runs"
    for run in conn.execute("SELECT * FROM runs ORDER BY created_at,run_id"):
        rid = run["run_id"]
        if rid not in selected:
            continue
        rows = [dict(row) for row in conn.execute("SELECT * FROM step_attempts WHERE run_id=? ORDER BY id", (rid,))]
        yield _run(source, key, root, dict(run), events[rid], rows, [label(i) for i in links.get(rid, ())],
                   with_usage, now)
    if source == "omb" and "work_item_events" in tables:
        items = {item for group in links.values() for item in group}
        for row in conn.execute("SELECT * FROM work_item_events ORDER BY cursor"):
            if row["work_item_id"] in items and row["cursor"] not in observed_work:
                yield _work_event(key, row, links, ownership)
