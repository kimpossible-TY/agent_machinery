"""Optional, local audit receipts over one read-only Harness snapshot."""
from hashlib import sha256
import json
import re

from . import review_closure, review_ledger
from .harness_capture import digest
from .review_locations import ACTIONABLE

_IDENTITY = ("project_key", "pr", "base_sha", "head_sha", "candidate_sha", "policy_sha256", "contract_sha256")
_SCOPE = ("project_key", "pr", "role", "lineage_key", "base_sha")
# The explanation can quote other file:line sites. Only the primary
# citation is evidence of a change for this cause.
_CONFIRM = re.compile(r"verified-fix/v1 (\S+) (.+?):[1-9][0-9]* (.+)")


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate review link field")
    return values


def read_links(path):
    if path is None:
        return {}
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular links file")
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("links file exceeds 1 MiB")
    try:
        data = json.loads(raw, object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("invalid links file") from exc
    if not isinstance(data, dict) or not all(isinstance(items, list) for items in data.values()):
        raise ValueError("expected links grouped by review round")
    return data


def _decode(raw):
    try:
        return json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        return None


def _result(conn, row, final, gaps):
    """Check the authoritative attempt, never an earlier PASS or sidecar verdict."""
    step = conn.execute("""
        SELECT s.* FROM step_attempts s JOIN review_attempts a ON a.attempt_id=s.id
        WHERE s.id=? AND s.run_id=? AND s.step_name=? AND s.status='ok' AND s.exit_code=0
          AND s.finished_at IS NOT NULL AND a.round_id=? AND a.role='synth' AND a.status='ok'
          AND a.finished_at IS NOT NULL AND a.verdict=?""",
        (row["final_attempt_id"], row["run_id"], f"verify:{row['role']}:synth", row["id"], row["verdict"])
    ).fetchone()
    result = _decode(step["result_json"]) if step else None
    if (not isinstance(result, dict) or result.get("truncated")
            or result.get("checked_sha") != row["candidate_sha"]
            or result.get("verdict") != row["verdict"] or row["verdict"] not in ("pass", "fail")
            or any(not isinstance(result.get(k), list) or not all(isinstance(s, str) for s in result[k])
                   for k in ("findings", "evidence", "unverified_items"))):
        gaps.add("unverified_attempt")
        return None
    expected = [(n, sha256(s.encode("utf-8", "surrogatepass")).hexdigest())
                for n, s in enumerate(result["findings"])]
    if expected != [(f["ordinal"], f["text_sha256"]) for f in final]:
        gaps.add("observation_mismatch")
    if result["unverified_items"]:
        gaps.add("unverified_items")
    return result


def _checks(sites, result, prior):
    """Only explicit, cause-specific Synth confirmations with a changed site."""
    for evidence in result["evidence"]:
        match = _CONFIRM.fullmatch(evidence)
        if match and match[1] in prior and match[2] in sites and match[3].strip():
            yield match[1], digest(evidence)


def _receipt(conn, row, ledger, parent, previous):
    gaps = set()
    if row["status"] != "complete" or row["finished_at"] is None:
        gaps.add("incomplete_round")
    if not ledger["source_id"] or row["truncated"] or not row["snapshot_matched"]:
        gaps.add("unverified_snapshot")
    if conn.execute("SELECT 1 FROM review_capture_failures WHERE run_id=?", (row["run_id"],)).fetchone():
        gaps.add("capture_failure")
    finders = conn.execute("""
        SELECT a.role,s.result_json FROM review_attempts a JOIN step_attempts s ON s.id=a.attempt_id
        WHERE a.round_id=? AND a.role IN ('finder1','finder2') AND a.status='ok' AND a.finished_at IS NOT NULL
          AND s.run_id=? AND s.step_name=? || a.role AND s.status='ok' AND s.exit_code=0
          AND s.finished_at IS NOT NULL ORDER BY a.role""", (row["id"], row["run_id"], f"verify:{row['role']}:")
    ).fetchall()
    if [f["role"] for f in finders] != ["finder1", "finder2"]:
        gaps.add("incomplete_finders")
    for finder in finders:
        response = _decode(finder["result_json"])
        if (not isinstance(response, dict) or response.get("checked_sha") != row["candidate_sha"]
                or response.get("verdict") not in ("pass", "fail") or response.get("unverified_items") != []):
            gaps.add("unverified_finder")
    final = [o for o in ledger["observations"] if o["attempt_id"] == row["final_attempt_id"]]
    result = _result(conn, row, final, gaps)
    actionable = [o for o in final if o["severity"] in ACTIONABLE]
    if any(not o["causes"] for o in actionable) or any(o["severity"] == "UNKNOWN" for o in final):
        gaps.add("unmapped_findings")
    if row["verdict"] == "pass" and actionable:
        gaps.add("contradictory_pass")
    if row["verdict"] == "fail" and not actionable:
        gaps.add("unexplained_failure")
    reported = {cause for o in actionable for cause in o["causes"]}
    if not parent and row["previous_id"] is not None:
        gaps.add("unverified_predecessor")
    changed = [k for k in ("policy_sha256", "contract_sha256") if parent and parent[k] != row[k]]
    prior = review_closure.states(previous["comparison"]) if previous else {}
    # A quota pause can invert start and completion order. Use the same
    # completion key as capture and reporting, including the tie-breaker.
    repeat = conn.execute("""
        SELECT r.id,r.identity_sha256,s.result_json FROM review_rounds r
        LEFT JOIN step_attempts s ON s.id=r.final_attempt_id
        WHERE r.lineage_key=? AND r.status='complete' AND r.snapshot_matched=1
          AND (r.finished_at,r.id)<(?,?) AND (r.head_sha=? OR r.candidate_sha=?)
        ORDER BY r.finished_at,r.id LIMIT 1""",
        (row["lineage_key"], row["finished_at"], row["id"], row["head_sha"], row["candidate_sha"]),
    ).fetchone()
    same_input = bool(repeat and repeat["identity_sha256"] == row["identity_sha256"])
    sample = not gaps and not repeat
    sites = {r[0] for r in conn.execute("""
        SELECT path FROM review_files WHERE round_id=? AND delta_change IS NOT NULL""", (row["id"],))}
    comparable = sample and bool(sites) and not changed and previous is not None and previous["sample"]
    checked = sorted(set(_checks(sites, result, prior))) if comparable else []
    comparison = review_closure.evaluate(prior, reported, {c for c, _ in checked})
    return {
        **ledger, "identity": {key: row[key] for key in _IDENTITY},
        "previous_id": row["previous_id"], "final_attempt_id": row["final_attempt_id"],
        "evidence_sha256": digest(result) if result else None, "projection_sha256": digest(ledger),
        "history": "linked" if parent else "no_verified_predecessor",
        "checked": [{"cause": c, "evidence_sha256": h} for c, h in checked],
        "assumptions": ["manual_cause_mapping", "synth_confirmation", "local_history_only"],
        "unverified": sorted(gaps), "versions_changed": changed, "sample": sample,
        "repeat_of": repeat["id"] if repeat else None, "comparable": comparable,
        "same_input": same_input,
        "same_result": same_input and result is not None and result == _decode(repeat["result_json"]),
        "comparison": comparison, "authorizes_merge": False,
        **review_closure.progress(previous, comparison, eligible=comparable),
    }


def build(conn, ids, links):
    """Walk frozen predecessors, including ancestors outside a run filter, once."""
    selected = sorted(set(ids))
    rows = {}
    for number in selected:
        while number and number not in rows:
            row = conn.execute("SELECT * FROM review_rounds WHERE id=?", (number,)).fetchone()
            if not row:
                break
            rows[number] = row
            number = row["previous_id"]
            if number and number >= row["id"]:
                break
    if links.keys() - {str(i) for i in rows}:
        raise ValueError("links outside selected history")
    receipts = {}
    for number, row in sorted(rows.items()):
        parent = rows.get(row["previous_id"])
        if parent and (parent["id"] >= number or not row["pr"] or any(parent[k] != row[k] for k in _SCOPE)):
            parent = None
        ledger = review_ledger.project(conn, number, links.get(str(number), []))
        receipts[number] = _receipt(conn, row, ledger, parent, receipts[parent["id"]] if parent else None)
    return {"schema_version": 1, "rounds": [receipts[n] for n in selected]}
