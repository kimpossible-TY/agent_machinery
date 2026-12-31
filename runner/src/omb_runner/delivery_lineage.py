"""Read a spent prepush grant as history and atomically replace its single active slot."""
from __future__ import annotations

import json

from . import pr_ownership as po, review_budget_store as funds
from .merge_contract import digest


def _need(ok, reason):
    if not ok:
        raise po.OwnershipError(reason)


def predecessor(db, scope, run, key, pins):
    """Require an admitted repair for the *immediate* parent, before any transmission.

    A held successor stores the exact historical row's fingerprint in its pins. The
    same validation applies before and after slot rotation. Old proof is never imported.
    """
    link = run["context"].get("prepush_supplement")
    if not link:
        _need("prior_sha256" not in pins, "unexpected previous grant")
        return None
    parent = link["pins"]
    _need(link["child_key"] == key and link["child"] == run["run_id"] and
          parent["proposal"] == run["context"].get("deliver_unpushed_fix_sha") and
          all(parent[k] == pins[k] for k in ("repo_id", "pr", "base", "head", "candidate")) and
          pins["pr_version"] == parent["pr_version"]+2 and pins["generation"] > parent["generation"] and
          run["retry_count"] == run["max_retries"] == 1, "not the admitted successor of this proposal")
    active = po._hold(db, scope.key)
    if active and active["child_key"] == key:
        entry = dict(active)
    else:
        archived = db.execute("""SELECT snapshot FROM prepush_predecessors
            WHERE scope=? AND proposal=? AND child_key=? AND source_key=? AND successor=?""",
            (scope.key, parent["proposal"], key, link["source_key"], pins["proposal"])).fetchone()
        _need(archived and active and active["proposal"] == pins["proposal"]
              and active["source_key"] == key, "missing predecessor of this grant")
        entry = json.loads(archived["snapshot"])
    _need(entry["scope"] == scope.key and entry["proposal"] == parent["proposal"]
          and entry["source_key"] == link["source_key"] and entry["child_key"] == key
          and entry["phase"] == "admitted" and entry["proof"] is None
          and digest(entry) == pins["prior_sha256"], "previous prepush grant changed or already used")
    grant = json.loads(entry["consent"])
    record = json.loads(entry["record"])
    _need(grant.pop("session") and grant == link and digest(record) == link["evidence_sha256"]
          and record["source_key"] == entry["source_key"] and record["pins"] == parent,
          "predecessor consent or findings changed")
    policy = record["report"]["target"]["policy_sha256"]
    stable = digest([pins["base"], pins["head"], policy, parent["proposal"], None])
    detail = dict(run_id=run["run_id"], retry=1, base=pins["base"], head=pins["head"], policy_sha256=policy,
                  proposal=parent["proposal"], pr_request_id=stable, supplement_sha256=digest(record),
                  source_run=parent["run"], source_plan_sha256=parent["plan_sha256"],
                  note_sha256=link["note_sha256"], change_id=link["change_id"])
    events = db.execute("""SELECT generation,event,detail FROM history WHERE scope=? AND run_id=?
                        AND generation<=? ORDER BY seq""", (scope.key, run["run_id"], pins["generation"])).fetchall()
    admissions = [r for r in events if r["event"] == "admitted"]
    _need(len(admissions) == 1 and not any(r["event"] in ("sending", "confirmed")
          or r["event"] == "request" and json.loads(r["detail"])["action"] != "repair" for r in events),
          "ambiguous admission or earlier remote operation")
    admitted = json.loads(admissions[0]["detail"])
    approvals = [(r["event"], json.loads(r["detail"])) for r in events
                 if r["generation"] == admissions[0]["generation"] and r["event"] in ("request", "ack", "admitted")]
    _need(admitted["action"] == "repair" and admitted["detail"] == detail
          and approvals == [("request", admitted), ("ack", admitted["id"]), ("admitted", admitted)]
          and [json.loads(r["detail"]) for r in events if r["event"] == "prepush_successor_ready"] == [link],
          "missing or unrelated repair approval")
    sql = funds.SqliteScope(str(scope.repo_id), scope.pr)
    budget = funds.get_budget(db, scope=sql, run_id=key)
    rows = [r for r in funds.list_reservations(db, scope=sql) if r["run_id"] == key]
    _need(budget.run_remaining == 0 and budget.run_limit_initial == 1 and (link["change_id"], 1) in budget.amendments
          and len(rows) == 1 and rows[0]["pr_request_id"] == stable and rows[0]["request_id"] == key+"-1"
          and rows[0]["policy_id"] == policy and rows[0]["base_sha"] == pins["base"]
          and rows[0]["head_sha"] == pins["head"] and rows[0]["pr_version_after"] == pins["pr_version"]
          and rows[0]["pr_remaining_after"] == rows[0]["run_remaining_after"] == 0,
          "predecessor did not spend exactly its approved credit")
    return record


def rotate(db, row, pins, key, record):
    """Only called within the owner's existing IMMEDIATE transaction."""
    scope = row["scope"]
    old = po._hold(db, scope)
    if "prior_sha256" not in pins:
        _need(not old, "an unresolved prepush hold already exists")
        db.execute("INSERT INTO prepush_holds VALUES(?,?,?,?,'held',NULL,NULL,NULL)",
                   (scope, pins["proposal"], key, po._encode(record)))
        return
    _need(old and key == old["child_key"] and old["phase"] == "admitted" and old["proof"] is None
          and digest(dict(old)) == pins["prior_sha256"], "spent grant changed before rotation")
    db.execute("INSERT INTO prepush_predecessors VALUES(?,?,?,?,?,?)",
               (scope, old["source_key"], key, old["proposal"], pins["proposal"], po._encode(dict(old))))
    changed = db.execute("""UPDATE prepush_holds SET proposal=?, source_key=?, record=?, phase='held',
                         child_key=NULL, consent=NULL, proof=NULL
                         WHERE scope=? AND proposal=? AND child_key=? AND phase='admitted' AND proof IS NULL""",
                         (pins["proposal"], key, po._encode(record), scope, old["proposal"], key))
    _need(changed.rowcount == 1, "previous grant no longer current")
    po._log(db, row, "prepush_predecessor_archived",
            dict(prior_sha256=pins["prior_sha256"], proposal=old["proposal"], successor=pins["proposal"]))
