"""Shared resume-session route binding policy for standalone runners.

Edit model-selector/src/model_selector/route_binding.py and copy it unchanged
to the standalone packages. A repository test checks these vendored copies.
"""

import json


def _simulation(result):
    return bool(result.get("simulation") or result.get("decision_source") == "fixture")


def _simulation_pending(conn, run):
    """Recover provenance for pre-upgrade runs."""
    ctx = run["context"]
    if "selection_simulated" in ctx:
        return ctx["selection_simulated"] is not False
    if not ctx.get("candidates"):
        return False
    if (ctx.get("routing_request") or ctx).get("decision_file") and ctx.get("routing_mode") != "cli":
        return True
    # Cached fixtures may lack a decision file.
    row = conn.execute(
        "SELECT result_json FROM step_attempts WHERE run_id=? AND step_name='model_select' "
        "AND status='ok' ORDER BY id DESC LIMIT 1", (run["run_id"],)
    ).fetchone()
    return bool(row and row[0] and _simulation(json.loads(row[0])))


def _candidate_route(cand):
    return {"executor": cand.get("executor"), "model": cand.get("model"), "effort": cand.get("effort")}


def _retain_matching_sessions(ctx, previous, current):
    """Keep a resume session only when its route survives reassignment.

    A profile id alone is not a session identity: the same id reassigned
    to another executor/model must not inherit the old CLI session.
    """
    prev = {c["id"]: _candidate_route(c) for c in previous or []
            if isinstance(c, dict) and c.get("id")}
    curr = {c["id"]: _candidate_route(c) for c in current or []
            if isinstance(c, dict) and c.get("id")}
    bound = ctx.get("resume_session_routes") or {}
    kept = {}
    for pid, sid in (ctx.get("resume_sessions") or {}).items():
        if pid not in curr:
            continue
        expected = bound.get(pid, prev.get(pid))
        if expected is not None and expected == curr[pid]:
            kept[pid] = sid
    ctx["resume_sessions"] = kept
    ctx["resume_session_routes"] = {pid: curr[pid] for pid in kept}


def _reusable_resume_session(ctx, cand):
    """Return the stored session only if it was bound to this exact route."""
    sid = (ctx.get("resume_sessions") or {}).get(cand["id"])
    if not sid:
        return None
    bound = (ctx.get("resume_session_routes") or {}).get(cand["id"])
    if bound is not None and bound != _candidate_route(cand):
        return None
    return sid
