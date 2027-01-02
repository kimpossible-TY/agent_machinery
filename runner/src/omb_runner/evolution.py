"""Deterministic friction observation ledger and governed evolution pipeline for omb-runner."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any
from uuid import uuid4

from .catalog_schema import write_bytes_atomic, write_json_atomic
from .config import RunnerConfig
from .review_locations import ACTIONABLE, finding_label

SCHEMA = """
CREATE TABLE IF NOT EXISTS friction_observations (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id              TEXT NOT NULL REFERENCES runs(run_id),
  canonical_repo_root TEXT NOT NULL,
  task_id             TEXT,
  plan_id             TEXT,
  pr_number           INTEGER,
  kind                TEXT NOT NULL,
  target_surface      TEXT NOT NULL,
  signature_key       TEXT NOT NULL,
  wasted_tokens       INTEGER NOT NULL DEFAULT 0,
  retry_delta         INTEGER NOT NULL DEFAULT 0,
  metadata_json       TEXT NOT NULL,
  observed_at         INTEGER NOT NULL,
  UNIQUE(run_id, kind, signature_key)
);
CREATE INDEX IF NOT EXISTS idx_friction_sig ON friction_observations(signature_key, canonical_repo_root);
CREATE INDEX IF NOT EXISTS idx_friction_surface ON friction_observations(target_surface, observed_at);

CREATE TABLE IF NOT EXISTS evolution_proposals (
  proposal_id         TEXT PRIMARY KEY,
  signature_key       TEXT NOT NULL UNIQUE,
  target_surface      TEXT NOT NULL,
  status              TEXT NOT NULL,
  distinct_run_count  INTEGER NOT NULL,
  distinct_pr_count   INTEGER NOT NULL,
  distinct_repo_count INTEGER NOT NULL,
  total_wasted_tokens INTEGER NOT NULL DEFAULT 0,
  packet_path         TEXT,
  delivery_run_id     TEXT REFERENCES runs(run_id),
  dismiss_reason      TEXT,
  created_at          INTEGER NOT NULL,
  updated_at          INTEGER NOT NULL
);
"""

MAX_LOG_READ_BYTES = 8 * 1024 * 1024

_OPERATIONS = (
    "json.load", "json.loads", "json.dumps", "json.parse", "json.stringify", "read_text",
    "sqlite3", "group_by", "select", "count", "length", "len", "keys", "items", "values",
    "sorted", "sum", "unittest", "pytest", "git", "diff", "status", "rev-parse", "log",
    "show", "awk", "sort", "grep", "rg", "jq", "sed", "uniq", "sha256", "splitlines",
)
_SIGNATURES = {
    "common-tools": r"adhoc:(python-inline|node-inline|jq-query|git-pipeline|adhoc-log-check):[a-f0-9]{12}",
    "repo-invariant": r"review:[a-z0-9-]{2,64}:[a-zA-Z0-9_.-]{1,40}",
    "model-selector": r"escalate:[\w.-]{1,100}:[\w.-]{1,100}->[\w.-]{1,100}",
}

_BRACKET_TAG_RE = re.compile(r"\s*\[([a-z0-9][a-z0-9-]{1,63})\]\s*:", re.IGNORECASE)

_IGNORED_COMMAND_PREFIXES = (
    "omb-common",
    "omb-runner",
    "git status",
    "git diff",
    "git log",
    "git rev-parse",
    "git show",
    "git branch",
    "ls",
    "pwd",
    "pytest",
    "cargo test",
    "npm test",
    "pnpm test",
)

_DEFECT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("symlink-safety", ("symlink", "nofollow", "o_nofollow", "traversal", "..")),
    ("env-credential-isolation", ("gh_token", "github_token", "credential", "token", "secret", "gh_config_dir")),
    ("companion-spec-drift", ("openspec", "spec.md", "companion", "protected_spec", "readme")),
    ("schema-contract-mismatch", ("schema", "contract", "json", "field", "key mismatch", "enum", "serializer")),
    ("missing-boundary-test", ("boundary", "edge case", "regression test", "missing test", "untested")),
    ("policy-duplication", ("duplicate", "duplication", "single owner", "divergent", "inconsistent")),
)


class EvolutionError(RuntimeError):
    pass


def sanitize_text(text: str) -> str:
    """Keep only known operation names, never arbitrary literals, paths or shell text."""
    words = set(re.findall(r"[a-z][a-z0-9_.-]*", text.lower()))
    return " ".join(op for op in _OPERATIONS if op in words)


def normalize_adhoc_command(command: str) -> dict[str, str] | None:
    """Classify repeatable ad-hoc query/verification commands into a secret-free skeleton."""
    if not isinstance(command, str):
        return None
    raw = command.strip()
    if len(raw) < 12 or len(raw) > 16384:
        return None
    low = raw.lower()
    if "omb-common" in low or "omb-runner" in low:
        return None
    if re.search(r"\bpython3?(?:\.\d+)?\b[^\n]*-m\s+unittest\b", low) and " -c " not in low:
        return None
    stripped_env = re.sub(r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)+", "", low).strip()
    if any(stripped_env == p or stripped_env.startswith(p + " ") for p in _IGNORED_COMMAND_PREFIXES):
        if "|" not in raw:
            return None

    category: str | None = None
    if re.search(r"\bpython3?(?:\.\d+)?\b[^\n]*\s-c\s", low):
        category = "python-inline"
    elif re.search(r"\bnode\b[^\n]*\s-e\s", low):
        category = "node-inline"
    elif re.search(r"(?:^|\|\s*|\s)jq\s+", low):
        category = "jq-query"
    elif re.search(r"\bgit\b[^\n]*\|\s*(?:awk|sed|grep|rg|python3?|jq|sort|uniq)\b", low):
        category = "git-pipeline"
    elif "|" in raw and re.search(r"\b(?:unittest|pytest|test\.log|json\.loads|jq|awk)\b", low):
        category = "adhoc-log-check"

    if category is None:
        return None

    skeleton = sanitize_text(raw)
    if not skeleton:
        return None
    digest = hashlib.sha256(f"{category}:{skeleton}".encode("utf-8")).hexdigest()[:12]
    return {
        "category": category,
        "skeleton": skeleton,
        "signature_key": f"adhoc:{category}:{digest}",
    }


def extract_review_defects(findings: list[Any]) -> list[str]:
    """Extract normalized defect classes from code-review-deep BLOCKER/SHOULD_FIX findings."""
    defects: list[str] = []
    for item in findings or []:
        severity, end = finding_label(item)
        if severity not in ACTIONABLE:
            continue
        tagged = _BRACKET_TAG_RE.match(item, end)
        if tagged:
            cls = tagged.group(1).lower()
        else:
            low = item.lower()
            cls = "general-correctness"
            for name, keywords in _DEFECT_KEYWORDS:
                if any(kw in low for kw in keywords):
                    cls = name
                    break
        if cls not in defects:
            defects.append(cls)
    return defects


def _extract_commands_from_log(path: Path) -> list[str]:
    if not path.exists() or path.is_symlink():
        return []
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return []
    commands: list[str] = []
    try:
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return []
            data = stream.read(MAX_LOG_READ_BYTES)
    except OSError:
        return []
    for raw_line in data.splitlines():
        line = raw_line.strip()
        if not line.startswith(b"{"):
            continue
        try:
            obj = json.loads(line.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        item = obj.get("item")
        if isinstance(item, dict) and item.get("type") == "command_execution":
            cmd = item.get("command")
            if isinstance(cmd, str) and cmd.strip():
                commands.append(cmd)
        part = obj.get("part")
        if isinstance(part, dict) and part.get("tool") in ("bash", "shell"):
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            inp = state.get("input") if isinstance(state.get("input"), dict) else part.get("input")
            if isinstance(inp, dict) and isinstance(inp.get("command"), str) and inp["command"].strip():
                commands.append(inp["command"])
        if obj.get("type") == "tool_use" and obj.get("name") in ("bash", "shell"):
            inp = obj.get("input")
            if isinstance(inp, dict) and isinstance(inp.get("command"), str) and inp["command"].strip():
                commands.append(inp["command"])
    return commands


def _sum_wasted_tokens(conn: sqlite3.Connection, run_id: str) -> int:
    """Sum input+output tokens spent on repair/retry transitions from harness_events."""
    total = 0
    try:
        rows = conn.execute(
            "SELECT data_json FROM harness_events WHERE run_id = ? AND kind = 'run.transition'",
            (run_id,),
        ).fetchall()
    except sqlite3.Error:
        return 0
    for row in rows:
        try:
            data = json.loads(row["data_json"])
        except (ValueError, TypeError):
            continue
        retry_count = int(data.get("retry_count") or 0)
        if retry_count <= 0:
            continue
        for attempt in data.get("attempts") or []:
            for req in attempt.get("requests") or []:
                usage = req.get("usage")
                if isinstance(usage, dict):
                    total += int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
    return total


def _top_scope_label(paths: list[str]) -> str:
    scopes: list[str] = []
    for rel in paths:
        if not isinstance(rel, str) or not rel.strip():
            continue
        head = rel.strip().split("/", 1)[0]
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", head) and head not in scopes:
            scopes.append(head)
    if not scopes:
        return "repo"
    return scopes[0] if len(scopes) == 1 else "multi"


def _upsert_observation(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    canonical_repo_root: str,
    task_id: str | None,
    plan_id: str | None,
    pr_number: int | None,
    kind: str,
    target_surface: str,
    signature_key: str,
    wasted_tokens: int,
    retry_delta: int,
    metadata: dict[str, Any],
    observed_at: int,
) -> dict[str, Any]:
    encoded = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
    conn.execute(
        """
        INSERT INTO friction_observations (
          run_id, canonical_repo_root, task_id, plan_id, pr_number, kind,
          target_surface, signature_key, wasted_tokens, retry_delta,
          metadata_json, observed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id, kind, signature_key) DO UPDATE SET
          wasted_tokens = MAX(friction_observations.wasted_tokens, excluded.wasted_tokens),
          retry_delta = MAX(friction_observations.retry_delta, excluded.retry_delta),
          metadata_json = excluded.metadata_json,
          observed_at = excluded.observed_at
        """,
        (
            run_id,
            canonical_repo_root,
            task_id,
            plan_id,
            pr_number,
            kind,
            target_surface,
            signature_key,
            max(0, int(wasted_tokens)),
            max(0, int(retry_delta)),
            encoded,
            int(observed_at),
        ),
    )
    return {
        "run_id": run_id,
        "kind": kind,
        "target_surface": target_surface,
        "signature_key": signature_key,
        "wasted_tokens": max(0, int(wasted_tokens)),
        "retry_delta": max(0, int(retry_delta)),
        "metadata": metadata,
    }


def record_run_observations(
    conn: sqlite3.Connection,
    config: RunnerConfig,
    run_id: str,
    *,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Deterministically extract friction signals from a terminal run (0 LLM calls)."""
    ts = int(time.time()) if now is None else int(now)
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None or row["state"] not in ("DONE", "FAILED", "BLOCKED", "CANCELLED"):
        return []
    ctx = json.loads(row["context_json"])
    canonical_root = str(row["canonical_repo_root"] or row["repo_root"])
    pr_number = ctx.get("deliver_pr") if isinstance(ctx.get("deliver_pr"), int) else None
    retry_count = int(row["retry_count"] or 0)
    wasted_tokens = _sum_wasted_tokens(conn, run_id)
    recorded: list[dict[str, Any]] = []

    # 1. Ad-hoc shell/script commands from CLI stdout logs -> common-tools candidates
    log_dir = config.state_dir / "runs" / run_id / "logs"
    adhoc_counts: dict[str, dict[str, Any]] = {}
    if (run_id not in ("", ".", "..") and Path(run_id).name == run_id and log_dir.is_dir()
            and log_dir.resolve() == config.state_dir.resolve() / "runs" / run_id / "logs"):
        for log_file in sorted(log_dir.glob("*.stdout.log")):
            for cmd in _extract_commands_from_log(log_file):
                norm = normalize_adhoc_command(cmd)
                if norm is None:
                    continue
                sig = norm["signature_key"]
                entry = adhoc_counts.setdefault(
                    sig,
                    {"category": norm["category"], "skeleton": norm["skeleton"], "occurrences_in_run": 0},
                )
                entry["occurrences_in_run"] += 1

    # 2. Deep Review BLOCKER/SHOULD_FIX failures -> repo-invariant / linter candidates
    review_defects: dict[str, int] = {}
    attempts = conn.execute(
        "SELECT id, step_name, status, result_json FROM step_attempts WHERE run_id = ? ORDER BY id ASC",
        (run_id,),
    ).fetchall()
    for att in attempts:
        step_name = str(att["step_name"] or "")
        if step_name not in ("verify:code-reviewer:synth", "gate"):
            continue
        if not att["result_json"]:
            continue
        try:
            payload = json.loads(att["result_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        if (step_name.startswith("verify:code-reviewer") and att["status"] == "ok"
                and payload.get("verdict") == "fail"):
            for defect in extract_review_defects(payload.get("findings") or []):
                review_defects.setdefault(defect, att["id"])
        elif step_name == "gate":
            for fail in payload.get("failures") or []:
                if isinstance(fail, dict) and fail.get("role") == "code-reviewer":
                    for defect in extract_review_defects(fail.get("findings") or []):
                        review_defects.setdefault(defect, att["id"])

    changed_paths = list((ctx.get("verification_plan") or {}).get("changed_paths") or [])
    if not changed_paths:
        changed_paths = list(ctx.get("initial_pr_changed_paths") or [])
    top_scope = _top_scope_label(changed_paths)

    # 3. Tier escalations that succeeded -> model-selector calibration candidates
    escalations = [
        item for item in (ctx.get("fix_routing") or [])
        if isinstance(item, dict) and item.get("action") == "escalate"
        and item.get("from_profile") and item.get("to_profile")
    ]
    intent = str((ctx.get("assessment") or {}).get("routing_intent")
                 or (ctx.get("selector_input") or {}).get("routing_intent") or "coding")

    conn.execute("BEGIN IMMEDIATE")
    try:
        for sig, info in adhoc_counts.items():
            recorded.append(_upsert_observation(
                conn,
                run_id=run_id,
                canonical_repo_root=canonical_root,
                task_id=row["task_id"],
                plan_id=row["plan_id"],
                pr_number=pr_number,
                kind="adhoc_cli_script",
                target_surface="common-tools",
                signature_key=sig,
                wasted_tokens=0,
                retry_delta=0,
                metadata=info,
                observed_at=ts,
            ))

        for defect, attempt_id in review_defects.items():
            sig = f"review:{defect}:{top_scope}"
            recorded.append(_upsert_observation(
                conn,
                run_id=run_id,
                canonical_repo_root=canonical_root,
                task_id=row["task_id"],
                plan_id=row["plan_id"],
                pr_number=pr_number,
                kind="deep_review_blocker",
                target_surface="repo-invariant",
                signature_key=sig,
                wasted_tokens=wasted_tokens,
                retry_delta=retry_count,
                metadata={
                    "defect_class": defect,
                    "scope": top_scope,
                    "final_state": row["state"],
                    "source_attempt_id": attempt_id,
                },
                observed_at=ts,
            ))

        if row["state"] == "DONE":
            for esc in escalations:
                sig = f"escalate:{intent}:{esc['from_profile']}->{esc['to_profile']}"
                recorded.append(_upsert_observation(
                    conn,
                    run_id=run_id,
                    canonical_repo_root=canonical_root,
                    task_id=row["task_id"],
                    plan_id=row["plan_id"],
                    pr_number=pr_number,
                    kind="tier_escalation",
                    target_surface="model-selector",
                    signature_key=sig,
                    wasted_tokens=wasted_tokens,
                    retry_delta=retry_count,
                    metadata={
                        "intent": intent,
                        "scope": top_scope,
                        "from_profile": esc["from_profile"],
                        "to_profile": esc["to_profile"],
                        "severity": esc.get("severity"),
                    },
                    observed_at=ts,
                ))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    if recorded:
        refresh_proposals(conn, now=ts)
    return recorded


def _proposal_id_for(target_surface: str, signature_key: str) -> str:
    short = hashlib.sha256(f"{target_surface}:{signature_key}".encode("utf-8")).hexdigest()[:8]
    safe_surface = re.sub(r"[^a-z0-9-]+", "-", target_surface.lower()).strip("-") or "tool"
    return f"evo-{safe_surface}-{short}"


def _read_observations(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            """
            SELECT run_id, canonical_repo_root, task_id, plan_id, pr_number, kind,
                   target_surface, signature_key, wasted_tokens, retry_delta,
                   metadata_json, observed_at
            FROM friction_observations
            ORDER BY observed_at ASC, id ASC
            """
        ).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for r in rows:
        try:
            meta = json.loads(r["metadata_json"])
        except (ValueError, TypeError):
            meta = {}
        out.append({
            "run_id": r["run_id"],
            "canonical_repo_root": r["canonical_repo_root"],
            "task_id": r["task_id"],
            "plan_id": r["plan_id"],
            "pr_number": r["pr_number"],
            "kind": r["kind"],
            "target_surface": r["target_surface"],
            "signature_key": r["signature_key"],
            "wasted_tokens": int(r["wasted_tokens"] or 0),
            "retry_delta": int(r["retry_delta"] or 0),
            "metadata": meta if isinstance(meta, dict) else {},
            "observed_at": int(r["observed_at"] or 0),
        })
    return out


def _read_mirror_observations(mirror_db_path: Path | None) -> list[dict[str, Any]]:
    if mirror_db_path is None or not mirror_db_path.is_file() or mirror_db_path.is_symlink():
        return []
    try:
        uri = mirror_db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as mconn:
            mconn.row_factory = sqlite3.Row
            mconn.execute("PRAGMA trusted_schema=OFF")
            return _read_observations(mconn)
    except sqlite3.Error:
        return []


def _meets_promotion_threshold(
    target_surface: str,
    signature_key: str,
    rows: list[dict[str, Any]],
) -> bool:
    distinct_runs = {r["run_id"] for r in rows}
    if target_surface == "common-tools":
        work_units = {
            (r["canonical_repo_root"], f"pr:{r['pr_number']}" if r["pr_number"] is not None else f"plan:{r['plan_id'] or r['run_id']}")
            for r in rows
        }
        return len(distinct_runs) >= 3 and len(work_units) >= 2
    if target_surface in ("repo-invariant", "linter"):
        by_repo: dict[str, set[str]] = {}
        for r in rows:
            by_repo.setdefault(r["canonical_repo_root"], set()).add(r["run_id"])
        threshold = 3 if signature_key.startswith("review:general-correctness:") else 2
        return any(len(runs) >= threshold for runs in by_repo.values())
    if target_surface == "model-selector":
        return len(distinct_runs) >= 3
    return len(distinct_runs) >= 3


def _observations(conn, mirror_db_path):
    combined = {}
    for obs in [*_read_mirror_observations(mirror_db_path), *_read_observations(conn)]:
        surface, sig = obs["target_surface"], obs["signature_key"]
        if surface not in _SIGNATURES or not isinstance(sig, str) or not re.fullmatch(_SIGNATURES[surface], sig):
            continue
        # Even a previously trusted mirror may contain legacy, unfiltered shell fragments.
        meta = obs["metadata"]
        if surface == "common-tools":
            safe = sanitize_text(str(meta.get("skeleton", ""))[:512])
            obs["metadata"] = {"category": sig.split(":")[1], "skeleton": safe}
        elif surface == "repo-invariant":
            obs["metadata"] = {"defect_class": sig.split(":")[1], "scope": sig.split(":")[2]}
        else:
            obs["metadata"] = {"intent": sig.split(":")[1]}
        combined[(obs["run_id"], obs["kind"], sig)] = obs
    return list(combined.values())


def refresh_proposals(
    conn: sqlite3.Connection,
    *,
    mirror_db_path: Path | None = None,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Aggregate friction_observations (local + optional VM mirror) into evolution_proposals."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        # A concurrent recorder may have promoted a proposal while this
        # refresh was waiting. Read local observations under the write lock.
        ts = int(time.time()) if now is None else int(now)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for obs in _observations(conn, mirror_db_path):
            grouped.setdefault(obs["signature_key"], []).append(obs)

        existing = {r["signature_key"]: dict(r) for r in conn.execute("SELECT * FROM evolution_proposals")}
        for sig in existing.keys() - grouped.keys():
            conn.execute("DELETE FROM evolution_proposals WHERE signature_key=? AND status IN ('ready','collecting')",
                         (sig,))
        for sig, rows in grouped.items():
            surface = rows[-1]["target_surface"]
            distinct_runs = len({r["run_id"] for r in rows})
            distinct_prs = len({(r["canonical_repo_root"], r["pr_number"]) for r in rows if r["pr_number"] is not None})
            distinct_repos = len({r["canonical_repo_root"] for r in rows})
            total_tokens = sum(int(r["wasted_tokens"] or 0) for r in rows)
            promoted = _meets_promotion_threshold(surface, sig, rows)
            prev = existing.get(sig)
            if prev is None:
                pid = _proposal_id_for(surface, sig)
                status = "ready" if promoted else "collecting"
                conn.execute(
                    """
                    INSERT INTO evolution_proposals (
                      proposal_id, signature_key, target_surface, status,
                      distinct_run_count, distinct_pr_count, distinct_repo_count,
                      total_wasted_tokens, packet_path, delivery_run_id, dismiss_reason,
                      created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)
                    """,
                    (pid, sig, surface, status, distinct_runs, distinct_prs, distinct_repos, total_tokens, ts, ts),
                )
            else:
                cur_status = prev["status"]
                if cur_status in ("collecting", "ready"):
                    cur_status = "ready" if promoted else "collecting"
                conn.execute(
                    """
                    UPDATE evolution_proposals SET
                      status = ?,
                      distinct_run_count = ?,
                      distinct_pr_count = ?,
                      distinct_repo_count = ?,
                      total_wasted_tokens = ?,
                      updated_at = ?
                    WHERE signature_key = ?
                    """,
                    (cur_status, distinct_runs, distinct_prs, distinct_repos, total_tokens, ts, sig),
                )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return _list_proposals(conn)


def list_proposals(
    conn: sqlite3.Connection,
    *,
    mirror_db_path: Path | None = None,
    surface: str = "all",
    status: str | None = None,
) -> list[dict[str, Any]]:
    refresh_proposals(conn, mirror_db_path=mirror_db_path)
    return _list_proposals(conn, surface=surface, status=status)


def _list_proposals(conn, *, surface="all", status=None):
    clauses: list[str] = []
    params: list[Any] = []
    if surface and surface != "all":
        clauses.append("target_surface = ?")
        params.append(surface)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT * FROM evolution_proposals
        {where}
        ORDER BY
          CASE status WHEN 'ready' THEN 0 WHEN 'approved' THEN 1 WHEN 'collecting' THEN 2 WHEN 'delivered' THEN 3 ELSE 4 END,
          distinct_run_count DESC,
          total_wasted_tokens DESC,
          proposal_id ASC
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def dismiss_proposal(conn: sqlite3.Connection, proposal_id: str, *, reason: str, now: int | None = None) -> dict[str, Any]:
    ts = int(time.time()) if now is None else int(now)
    row = conn.execute("SELECT * FROM evolution_proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
    if row is None:
        raise EvolutionError(f"unknown_proposal:{proposal_id}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        changed = conn.execute(
            "UPDATE evolution_proposals SET status = 'dismissed', dismiss_reason = ?, updated_at = ? "
            "WHERE proposal_id = ? AND status IN ('ready', 'collecting')",
            (reason.strip(), ts, proposal_id),
        )
        if not changed.rowcount:
            raise EvolutionError("proposal_already_applied_or_dismissed")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return dict(conn.execute("SELECT * FROM evolution_proposals WHERE proposal_id = ?", (proposal_id,)).fetchone())


def _build_plan_for_proposal(proposal: dict[str, Any], observations: list[dict[str, Any]], target_repo: Path) -> dict[str, Any]:
    pid = proposal["proposal_id"]
    surface = proposal["target_surface"]
    sig = proposal["signature_key"]
    sample_meta = observations[-1]["metadata"] if observations else {}
    if surface == "common-tools":
        skeleton = sample_meta.get("skeleton", sig)
        return {
            "schema_version": 1,
            "plan_id": f"evolve-{pid}",
            "project_root": str(target_repo.resolve()),
            "goal": f"Promote recurring ad-hoc command pattern ({sig}) into deterministic common-tools CLI with boundary tests",
            "tasks": [{
                "task_id": f"upgrade-{pid}",
                "title": f"Add common-tools support for {sig}",
                "goal": (
                    f"Implement a read-only, Python-stdlib deterministic command or option in common-tools "
                    f"covering recurring pattern `{skeleton}` (observed across {proposal['distinct_run_count']} runs). "
                    f"Update common-tools/VERSION, catalog.json, README.md, and add boundary unit tests."
                ),
                "depends_on": [],
                "acceptance": [
                    "Pure Python stdlib CLI with zero external dependencies, daemons, or LLM calls",
                    "Outputs schema_version/tool_version/command/observed_at/status/result JSON",
                    "Boundary tests cover invalid inputs, symlink rejection, and exit codes 0/1/2",
                    "VERSION, catalog.json and common-tools/README.md updated",
                ],
                "verification": [
                    "cd common-tools && python3 -B -m unittest discover -s tests -v",
                ],
                "write_paths": [
                    "common-tools/common_tools.py",
                    "common-tools/tests",
                    "common-tools/catalog.json",
                    "common-tools/VERSION",
                    "common-tools/README.md",
                ],
                "read_paths": [
                    "common-tools",
                ],
                "resources": [],
                "required_tools": ["repository", "shell"],
                "environment": "local",
                "role": "worker",
            }],
        }
    if surface in ("repo-invariant", "linter"):
        defect = sample_meta.get("defect_class", sig)
        return {
            "schema_version": 1,
            "plan_id": f"evolve-{pid}",
            "project_root": str(target_repo.resolve()),
            "goal": f"Ratchet recurring Deep Review defect ({defect}) into deterministic invariant check",
            "tasks": [{
                "task_id": f"ratchet-{pid}",
                "title": f"Add deterministic invariant check for {defect}",
                "goal": (
                    f"Add a fast (<5s), deterministic check catching recurring Deep Review defect `{defect}` "
                    f"(signature `{sig}`, observed across {proposal['distinct_run_count']} runs) and cover it with tests."
                ),
                "depends_on": [],
                "acceptance": [
                    "Deterministic check catches the defect class without LLM calls",
                    "Unit test verifies both failing violation and passing clean case",
                ],
                "verification": [
                    "cd runner && PYTHONPATH=src python3 -B -m unittest discover -s test -p 'test_repo_profiles_and_push_gate.py' -v",
                ],
                "write_paths": [
                    ".omb-runner.json",
                    "runner/src",
                    "runner/test",
                ],
                "read_paths": [
                    "runner",
                    ".omb-runner.json",
                ],
                "resources": [],
                "required_tools": ["repository", "shell"],
                "environment": "local",
                "role": "worker",
            }],
        }
    return {
        "schema_version": 1,
        "plan_id": f"evolve-{pid}",
        "project_root": str(target_repo.resolve()),
        "goal": f"Calibrate model-selector routing for recurring escalation pattern ({sig})",
        "tasks": [{
            "task_id": f"calibrate-{pid}",
            "title": f"Calibrate selector policy for {sig}",
            "goal": f"Review and calibrate model-selector routing for `{sig}` (observed {proposal['distinct_run_count']} times) with regression tests.",
            "depends_on": [],
            "acceptance": [
                "Selector policy adjustment backed by deterministic regression test",
            ],
            "verification": [
                "cd model-selector && PYTHONPATH=src python3 -B -m unittest discover -s tests -v",
                "cd model-selector && PYTHONPATH=src python3 -B -m unittest discover -s test -v",
            ],
            "write_paths": [
                "model-selector/src",
                "model-selector/tests",
                "model-selector/test",
            ],
            "read_paths": [
                "model-selector",
            ],
            "resources": [],
            "required_tools": ["repository", "shell"],
            "environment": "local",
            "role": "worker",
        }],
    }


def generate_proposal_packet(
    conn: sqlite3.Connection,
    config: RunnerConfig,
    proposal_id: str,
    *,
    target_repo: str | Path,
    mirror_db_path: Path | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Write proposal-packet.json, proposal.md, and plan.json under $STATE_DIR/evolution/<id>/."""
    ts = int(time.time()) if now is None else int(now)
    refresh_proposals(conn, mirror_db_path=mirror_db_path, now=ts)
    row = conn.execute("SELECT * FROM evolution_proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
    if row is None:
        raise EvolutionError(f"unknown_proposal:{proposal_id}")
    proposal = dict(row)
    sig = proposal["signature_key"]
    obs = [o for o in _observations(conn, mirror_db_path) if o["signature_key"] == sig]
    if proposal_id != _proposal_id_for(proposal["target_surface"], sig) or not obs:
        raise EvolutionError("invalid_or_missing_observations")
    repo_path = Path(target_repo).resolve()

    out_dir = config.state_dir.resolve() / "evolution" / proposal_id
    if out_dir.resolve() != out_dir:
        raise EvolutionError("refusing_symlink_proposal_directory")
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    plan = _build_plan_for_proposal(proposal, obs, repo_path)
    plan_path = out_dir / "plan.json"
    packet_path = out_dir / "proposal-packet.json"
    md_path = out_dir / "proposal.md"

    packet = {
        "schema_version": 1,
        "proposal_id": proposal_id,
        "signature_key": sig,
        "target_surface": proposal["target_surface"],
        "status": proposal["status"],
        "frequency": {
            "distinct_run_count": proposal["distinct_run_count"],
            "distinct_pr_count": proposal["distinct_pr_count"],
            "distinct_repo_count": proposal["distinct_repo_count"],
            "total_wasted_tokens": proposal["total_wasted_tokens"],
        },
        "sanitized_examples": [o["metadata"] for o in obs[-5:]],
        "failure_boundaries": [
            "Pure stdlib deterministic execution with zero LLM/network/daemon calls",
            "Explicit exit codes (0=ok, 1=check mismatch, 2=input/environment error)",
            "Reject symlinks and enforce bounded file reads",
        ],
        "packet_path": str(packet_path),
        "plan_path": str(plan_path),
        "generated_at": ts,
    }
    write_json_atomic(plan_path, plan)
    write_json_atomic(packet_path, packet)
    examples_md = "\n".join(f"- `{json.dumps(ex, ensure_ascii=False, sort_keys=True)}`" for ex in packet["sanitized_examples"]) or "- (none)"
    write_bytes_atomic(md_path, (
        f"# Evolution Proposal: `{proposal_id}`\n\n"
        f"- **Target Surface**: `{proposal['target_surface']}`\n"
        f"- **Signature**: `{sig}`\n"
        f"- **Status**: `{proposal['status']}`\n"
        f"- **Distinct Runs / PRs / Repos**: {proposal['distinct_run_count']} / {proposal['distinct_pr_count']} / {proposal['distinct_repo_count']}\n"
        f"- **Reported retry tokens (lower bound)**: {proposal['total_wasted_tokens']}\n\n"
        f"## Sanitized Observations\n{examples_md}\n\n"
        f"## Generated Plan\n- `{plan_path}`\n"
    ).encode("utf-8"))

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE evolution_proposals SET packet_path = ?, updated_at = ? WHERE proposal_id = ?",
            (str(packet_path), ts, proposal_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return packet


def _prepare_isolated_worktree(target_repo: Path, worktree_path: Path, branch_name: str) -> Path:
    from .deliver import clean_git
    if worktree_path.exists() or worktree_path.resolve() != worktree_path:
        raise EvolutionError("unsafe_or_existing_worktree")
    if clean_git(target_repo, "rev-parse", "--show-toplevel", check=False).stdout.strip() != str(target_repo):
        raise EvolutionError("expected_repository_root")
    result = clean_git(target_repo, "worktree", "add", "--quiet", "-b", branch_name, str(worktree_path), "HEAD",
                       check=False)
    if result.returncode:
        raise EvolutionError("cannot_create_isolated_worktree")
    return worktree_path


def apply_proposal(
    conn: sqlite3.Connection,
    config: RunnerConfig,
    proposal_id: str,
    *,
    target_repo: str | Path,
    authorize: bool = False,
    live_selector: bool = False,
    decision_file: str | None = None,
    catalog_path: str | None = None,
    readiness_path: str | None = None,
    mirror_db_path: Path | None = None,
    now_fn=time.time,
) -> dict[str, Any]:
    """Execute an approved evolution proposal inside an isolated git worktree via start_run."""
    ts = int(now_fn())
    repo_path = Path(target_repo).resolve()
    packet = generate_proposal_packet(
        conn, config, proposal_id, target_repo=repo_path, mirror_db_path=mirror_db_path, now=ts,
    )
    row = conn.execute("SELECT * FROM evolution_proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
    if row is None:
        raise EvolutionError(f"unknown_proposal:{proposal_id}")
    if row["status"] not in ("ready", "approved"):
        raise EvolutionError(f"proposal_not_ready:{row['status']}")
    if not authorize:
        return {
            "status": "PAUSED_APPROVAL",
            "pause_reason": "awaiting_authorization",
            "proposal_id": proposal_id,
            "target_surface": row["target_surface"],
            "packet_path": packet["packet_path"],
            "plan_path": packet["plan_path"],
        }

    if row["delivery_run_id"]:
        previous = conn.execute("SELECT state FROM runs WHERE run_id=?", (row["delivery_run_id"],)).fetchone()
        if previous and previous["state"] not in ("BLOCKED", "FAILED", "CANCELLED"):
            raise EvolutionError(f"proposal_already_started:{row['delivery_run_id']}")
    suffix = uuid4().hex[:12]
    out_dir = Path(packet["packet_path"]).parent / suffix
    out_dir.mkdir(mode=0o700)
    branch_name = f"omb-evolve/{proposal_id}-{suffix}"
    from . import state_machine as sm
    from .deliver import clean_git
    run_id = f"evolve-{proposal_id}-{suffix}"
    original = clean_git(repo_path, "rev-parse", "HEAD").stdout.strip()
    worktree = _prepare_isolated_worktree(repo_path, out_dir / "worktree", branch_name)
    try:
        plan_data = _build_plan_for_proposal(dict(row), [{"metadata": m} for m in packet["sanitized_examples"]], worktree)
        wt_plan_path = out_dir / "worktree-plan.json"
        write_json_atomic(wt_plan_path, plan_data)
        summary = sm.start_run(
            conn, config, run_id=run_id, evolution_proposal_id=proposal_id,
            plan_path=str(wt_plan_path), task_id=plan_data["tasks"][0]["task_id"],
            repo_root=str(worktree), catalog_path=catalog_path, readiness_path=readiness_path,
            decision_file=decision_file, live_selector=live_selector, authorized=True, now_fn=now_fn,
        )
    except Exception:
        # A registered run owns its checkout, including on execution failure.
        ref = "refs/heads/" + branch_name
        if (not conn.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone()
                and clean_git(worktree, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip() == ref
                and clean_git(worktree, "rev-parse", "HEAD").stdout.strip() == original
                and not clean_git(worktree, "status", "--porcelain", "--ignored").stdout
                and not clean_git(repo_path, "worktree", "remove", str(worktree), check=False).returncode):
            clean_git(repo_path, "update-ref", "-d", ref, original, check=False)
        raise
    new_status = "delivered" if summary.get("state") == "DONE" else "approved"
    return {
        "status": summary["state"],
        "proposal_id": proposal_id,
        "proposal_status": new_status,
        "branch": branch_name,
        "worktree": str(worktree),
        "run_id": summary["run_id"],
        "run_summary": summary,
    }
