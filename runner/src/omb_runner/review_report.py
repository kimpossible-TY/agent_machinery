"""Read-only, path-free accounting and counterfactual scores for local reviews."""
import json
import math
from collections import Counter, defaultdict

from . import harness_capture as harness
from . import review_shadow as shadow
from .review_capture import MEASURES

# Historical steps have no review_attempts link. EGM uses a separate
# `verify:<role>:egm:synth` namespace, even within a Deep Review run.
_DEEP_STEP = """(step_name GLOB 'verify:*:finder[12]'
                 OR (step_name GLOB 'verify:*:synth' AND step_name NOT GLOB 'verify:*:egm:synth'))"""


class Usage:
    """Include failed calls and follow-ups, even for executors without metering."""

    def __init__(self):
        self.status = Counter()
        self.coverage = Counter()
        self.totals = Counter()
        self.known = Counter()
        self.no_metadata = 0
        self.retries = 0

    def add(self, attempt, requests):
        self.status[harness.label(attempt["status"]) or "unknown"] += 1
        self.retries += int(attempt["attempt"] > 1)
        if not requests:
            self.no_metadata += 1
            return
        for raw in requests:
            req = harness._request(raw)
            usage = req and req["usage"]
            self.coverage[usage["coverage"] if usage else "missing"] += 1
            for key in MEASURES:
                if usage and usage[key] is not None:
                    self.totals[key] += usage[key]
                    self.known[key] += 1

    def report(self):
        n = self.coverage.total()
        measures = {}
        for key in MEASURES:
            known = self.known[key]
            complete = known and known == n == self.coverage["full_stream"] and not self.no_metadata
            measures[key] = {
                "reported": self.totals[key] if known else None,
                "total": self.totals[key] if complete else None,
                "missing_requests": n - known,
                "missing_fraction": (n - known) / n if n else None,
            }
        attempts = self.status.total()
        return {
            "attempts": attempts, "repeat_attempts": self.retries, "status": self.status,
            "attempts_without_requests": self.no_metadata,
            "attempts_without_requests_fraction": self.no_metadata / attempts if attempts else None, "requests": n,
            "coverage": self.coverage, "measures": measures,
        }


def _usage(conn, run_id, totals, executors, roles):
    # step_attempts is authoritative for the denominator. A missing Harness event
    # (including a pre-upgrade attempt) is not evidence of zero cost.
    events = {}
    for row in conn.execute("""SELECT data_json FROM harness_events WHERE run_id=?
                               AND kind='run.transition' AND source='omb' AND schema_version=?""",
                            (run_id, harness.VERSION)):
        for event in json.loads(row[0])["attempts"]:
            if event["id"] in events:
                raise ValueError("duplicate Harness attempt")
            events[event["id"]] = event
    missing = 0
    rows = conn.execute(f"""
        SELECT a.id,a.executor,a.step_name,a.attempt,a.status,r.role,{_DEEP_STEP} AS deep FROM step_attempts a
        LEFT JOIN review_attempts r ON a.id=r.attempt_id
        WHERE a.run_id=? AND (a.step_name='exec' OR a.step_name GLOB 'verify:*')
        AND (a.model IS NOT NULL OR r.attempt_id IS NOT NULL OR {_DEEP_STEP})
        ORDER BY a.id""", (run_id,))
    for attempt in rows:
        event = events.get(attempt["id"], {})
        executor = harness.label(attempt["executor"]) or "unknown"
        if attempt["role"] or attempt["deep"]:
            missing += int(attempt["role"] is None)
            role = attempt["role"] or attempt["step_name"].rsplit(":", 1)[-1]
        elif attempt["step_name"] == "exec":
            role = event.get("role", "worker")
        else:
            role = "other_verifier"
        for bucket in (totals, executors[executor], roles[role]):
            bucket.add(attempt, event.get("requests", []))
    return missing


def _targets(conn, attempt_id, current, counts):
    """The accepted Synth alone supplies labels. Do not count Finder duplicates."""
    sites = defaultdict(list)
    for row in conn.execute("""SELECT finding_ordinal,path,representative FROM finding_locations
                               WHERE attempt_id=? ORDER BY finding_ordinal,ordinal""", (attempt_id,)):
        if row["path"] is not None:
            sites[row["finding_ordinal"]].append(row)
    for row in conn.execute("""SELECT ordinal,severity,duplicate_of FROM finding_observations
                               WHERE attempt_id=? ORDER BY ordinal""", (attempt_id,)):
        if row["duplicate_of"] is not None:
            counts["duplicates"] += 1
            continue
        label = row["severity"]
        if label not in ("BLOCKER", "SHOULD_FIX"):
            counts["other_severity"] += 1
            continue
        locations = sites[row["ordinal"]]
        first = next((r["path"] for r in locations if r["representative"]), None)
        if first not in current:
            counts["external_anchor" if first else "unresolved"] += 1
            continue
        cited = {r["path"] for r in locations}
        if cited - current.keys():
            counts["also_external"] += 1
        yield label, first, cited & current.keys()


def _score(conn, row, counts):
    files = {r["path"]: dict(r) for r in conn.execute(
        "SELECT * FROM review_files WHERE round_id=? ORDER BY ordinal", (row["id"],))}
    current = {p: f for p, f in files.items() if f["cumulative"]}
    scores = {r["path"]: dict(r) for r in conn.execute(
        "SELECT * FROM shadow_scores WHERE round_id=?", (row["id"],))}
    if scores.keys() != current.keys() or not all(
        (f["patch_tokens"] if f["cumulative"] else f["delta_tokens"]) for f in files.values()
    ):
        raise ValueError("incomplete ranked plan")
    extra = sum(f["delta_tokens"] for f in files.values() if not f["cumulative"])
    targets = list(_targets(conn, row["final_attempt_id"], current, counts))
    return shadow.evaluate(current, scores, targets, extra)


def _summary(evaluations):
    if not evaluations:
        return None
    result = {key: sum(r[key] for r in evaluations)
              for key in ("anchors", "blockers", "multi", "full_patch_tokens")}
    result["transitions"] = len(evaluations)
    orders = result["orders"] = {}
    for policy in shadow.ORDERS:
        rows = [r["orders"][policy] for r in evaluations]
        n = sum(r["residual_anchors"] for r in rows)
        area = math.fsum(r["residual_anchors"] * r["residual_auc"] for r in rows if r["residual_anchors"])
        budgets = {}
        for q in shadow.BUDGETS:
            hits = {key: sum(r["budgets"][q][key] for r in rows) for key in rows[0]["budgets"][q]}
            for key, count in list(hits.items()):
                denominator = result[{"all_cited": "anchors", "patch_tokens": "full_patch_tokens"}.get(key, key)]
                hits[key + "_fraction"] = count / denominator if denominator else None
            budgets[q] = hits
        orders[policy] = {"residual_anchors": n, "residual_auc": area / n if n else None, "budgets": budgets}
    return result


def report(conn, *, run_id=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_rounds'").fetchone():
        raise ValueError("no local Deep Review capture schema")
    if run_id is not None:
        if not conn.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone():
            raise ValueError("unknown run")
        runs = [run_id]
    else:
        runs = [r[0] for r in conn.execute(f"""
            SELECT run_id FROM review_rounds UNION SELECT run_id FROM review_capture_failures
            UNION SELECT run_id FROM step_attempts WHERE {_DEEP_STEP} ORDER BY run_id""")]
    totals, executors, roles = Usage(), defaultdict(Usage), defaultdict(Usage)
    counts, statuses, plans, errors = Counter(), Counter(), Counter(), Counter()
    rounds, evaluations = [], []
    missing = failures = 0
    for rid in runs:
        missing += _usage(conn, rid, totals, executors, roles)
        failures += conn.execute("SELECT COUNT(*) FROM review_capture_failures WHERE run_id=?", (rid,)).fetchone()[0]
        for row in conn.execute("""
                SELECT r.*,s.version,s.status AS plan_status,s.reason,s.plan_sha256
                FROM review_rounds r LEFT JOIN shadow_plans s ON r.id=s.round_id
                WHERE r.run_id=? ORDER BY r.id""", (rid,)):
            statuses[row["status"]] += 1
            plans[row["plan_status"] or "disabled"] += 1
            if row["measurement_error"]:
                errors[row["measurement_error"]] += 1
            detail = {k: row[k] for k in ("id", "previous_id", "project_key", "pr", "status", "verdict",
                                           "version", "plan_status", "plan_sha256", "reason", "measurement_error")}
            detail["run_id"] = harness.label(rid)
            rounds.append(detail)
            if (row["status"] != "complete" or row["plan_status"] != "ranked"
                    or row["version"] != shadow.VERSION or not row["final_attempt_id"]):
                continue
            # Keep the first completed observation of each head, even when filtering
            # by run. Retried calls still contribute to the usage denominator.
            if conn.execute("""SELECT 1 FROM review_rounds WHERE lineage_key=? AND head_sha=?
                               AND status IN ('complete','synth_skipped') AND snapshot_matched=1
                               AND (finished_at,id)<(?,?) LIMIT 1""",
                            (row["lineage_key"], row["head_sha"], row["finished_at"], row["id"])).fetchone():
                counts["repeated_heads"] += 1
                continue
            detail["comparison"] = _score(conn, row, counts)
            evaluations.append(detail["comparison"])
    return {
        "schema_version": 1, "runs": len(runs), "rounds": rounds, "statuses": statuses, "plans": plans,
        "measurement_errors": errors, "projection_failures": failures, "unlinked_deep_attempts": missing,
        "usage": totals.report(), "by_executor": {k: v.report() for k, v in executors.items()},
        "by_role": {k: v.report() for k, v in roles.items()},
        "comparison": _summary(evaluations), "selection_notes": counts,
    }
