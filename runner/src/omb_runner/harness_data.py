"""Local event feed for both runner databases. No runner startup, migrations or model calls."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import harness_capture as capture
from .sqlite_readonly import open_reader


def _label_only(action, table, column, database, caller):
    """Labels may add one observation, never update the runner or fire side-effecting triggers."""
    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_UPDATE):
        if (action, database, table, caller) != (sqlite3.SQLITE_INSERT, "main", "harness_events", None):
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _connect(path, writable):
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected an existing, non-symlink runner database")
    if writable:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    else:
        conn = open_reader(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA trusted_schema=OFF")
    if writable:
        conn.set_authorizer(_label_only)
    else:
        conn.execute("PRAGMA query_only=ON")
    return conn


def _source(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
    if {"run_id", "current_sha", "task_id"} <= columns:
        return "omb"
    if {"run_id", "current_sha256", "target_file"} <= columns:
        return "math"
    raise ValueError("not a supported runner store")


def _stream(conn):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"harness_events", "harness_stream"} <= tables:
        return None
    row = conn.execute("SELECT stream_id FROM harness_stream WHERE singleton=1").fetchone()
    return row[0] if row else None


def status(conn):
    source, stream = _source(conn), _stream(conn)
    runs = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    counts = {}
    last = captured = partial = 0
    if stream:
        for row in conn.execute("SELECT kind,COUNT(*),MAX(cursor) FROM harness_events GROUP BY kind"):
            counts[row[0]] = row[1]
            last = max(last, row[2])
        captured = counts.get("run.created", 0)
        partial = conn.execute("""SELECT count(DISTINCT e.run_id) FROM harness_events e
            WHERE e.kind='run.transition' AND NOT EXISTS (
              SELECT 1 FROM harness_events c WHERE c.run_id=e.run_id AND c.kind='run.created')""").fetchone()[0]
    return dict(schema_version=capture.VERSION, source=source, stream_id=stream, last_cursor=last,
                events=counts, runs=runs, captured_from_start=captured, partial_runs=partial,
                unobserved_runs=runs-captured-partial)


def events(conn, *, after=0, stream_id=None, limit=None, run_id=None):
    """Read an ordered page from a consistent snapshot. Cursors are local to a stream."""
    source, stream = _source(conn), _stream(conn)
    if stream is None:
        raise ValueError("no captured events yet; capture starts on the next runner write")
    if (after and not stream_id) or (stream_id and stream_id != stream):
        raise ValueError("resume requires the matching --stream-id")
    if after < 0 or (limit is not None and limit < 1):
        raise ValueError("invalid cursor or page size")
    if after and not conn.execute("SELECT 1 FROM harness_events WHERE cursor=?", (after,)).fetchone():
        raise ValueError("cursor is absent from this stream")
    sql = "SELECT * FROM harness_events WHERE cursor>?"
    params = [after]
    if run_id is not None:
        sql += " AND run_id=?"
        params.append(run_id)
    sql += " ORDER BY cursor"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    for row in conn.execute(sql, params):
        if row["source"] != source or row["schema_version"] != capture.VERSION:
            raise ValueError("unsupported event source or version")
        yield dict(schema_version=row["schema_version"], source=source, stream_id=stream,
                   cursor=row["cursor"], event_id=row["event_id"], kind=row["kind"],
                   occurred_at=row["occurred_at"], run_id=capture.label(row["run_id"]),
                   transition_seq=row["transition_seq"], data=json.loads(row["data_json"]))


def _feedback(conn, args):
    source, stream = _source(conn), _stream(conn)
    if stream is None:
        raise ValueError("missing capture stream")
    if not re.fullmatch("[0-9a-f]{32}", args.target_event):
        raise ValueError("invalid target event ID")
    if args.evidence_sha256 and not re.fullmatch("[0-9a-f]{64}", args.evidence_sha256):
        raise ValueError("expected a lowercase evidence SHA-256")
    if not args.key.strip():
        raise ValueError("empty feedback key")
    revision_field = "current_sha" if source == "omb" else "current_sha256"
    row = conn.execute(f"""SELECT e.run_id,e.data_json,r.state,r.{revision_field} AS revision
        FROM harness_events e JOIN runs r ON r.run_id=e.run_id
        WHERE e.kind='run.transition' AND e.event_id=? AND e.schema_version=? AND e.source=?""",
        (args.target_event, capture.VERSION, source)).fetchone()
    if row is None or row["state"] not in ("DONE", "BLOCKED", "FAILED", "CANCELLED"):
        raise ValueError("expected a terminal run.transition event")
    target = json.loads(row["data_json"])
    if target["state"] != row["state"] or target["candidate_revision"] != capture.revision(row["revision"]):
        raise ValueError("target does not match the final state and candidate")
    body = dict(target_event_id=args.target_event, candidate_revision=target["candidate_revision"],
                origin=args.origin, verdict=args.verdict, category=args.category,
                evidence_sha256=args.evidence_sha256)
    event_id = capture.digest([stream, "feedback", args.key])[:32]
    prior = conn.execute("SELECT kind,data_json FROM harness_events WHERE event_id=?", (event_id,)).fetchone()
    if prior:
        if prior["kind"] != "run.feedback" or json.loads(prior["data_json"]) != body:
            raise ValueError("feedback key already used for a different evaluation")
    else:
        capture.append(conn, "run.feedback", int(time.time()), body, run_id=row["run_id"],
                       event_id=event_id, source=source)
    return dict(event_id=event_id, inserted=not prior, stream_id=stream)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="Existing OMB or Math Runner SQLite database")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Report capture coverage and the stream cursor")
    reviews = commands.add_parser("reviews", help="Summarize local Deep Review measurements and Shadow results")
    reviews.add_argument("--run-id", help="Limit the comparison and all model attempts to one OMB run")
    reviews.add_argument("--receipts", action="store_true", help="Include local per-candidate closure observations")
    reviews.add_argument("--links", type=Path, help="Optional cause links for --receipts, grouped by round ID")
    history = commands.add_parser("backfill", help="Audit historical data or publish a separate history snapshot")
    history.add_argument("--output", type=Path, help="Parent directory for immutable snapshots (default: audit only)")
    history.add_argument("--with-usage", action="store_true", help="Read bounded native accounting logs under DB-adjacent runs/")
    export = commands.add_parser("export", help="Print versioned JSONL to stdout")
    export.add_argument("--run-id")
    export.add_argument("--after", type=int, default=0)
    export.add_argument("--stream-id")
    export.add_argument("--limit", type=int)
    feedback = commands.add_parser("feedback", help="Append a label without modifying any runner decision")
    feedback.add_argument("--target-event", required=True, help="event_id of a terminal transition")
    feedback.add_argument("--key", required=True, help="Idempotency key unique in this stream")
    feedback.add_argument("--origin", required=True, choices=("user", "held_out", "post_release"))
    feedback.add_argument("--verdict", required=True, choices=("pass", "fail", "unverified"))
    feedback.add_argument("--category", choices=("requirements", "routing", "context", "implementation",
                                                "verification", "environment", "other"))
    feedback.add_argument("--evidence-sha256")
    args = parser.parse_args(argv)
    write = args.command == "feedback"
    try:
        with closing(_connect(args.db, write)) as conn:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if args.command == "export":
                for event in events(conn, after=args.after, stream_id=args.stream_id,
                                    limit=args.limit, run_id=args.run_id):
                    print(json.dumps(event, allow_nan=False, separators=(",", ":")))
            else:
                if args.command == "reviews":
                    from . import review_report
                    if args.links and not args.receipts:
                        raise ValueError("--links requires --receipts")
                    result = review_report.report(conn, run_id=args.run_id)
                    if args.receipts:
                        from . import review_receipt
                        result["receipts"] = review_receipt.build(
                            conn, [r["id"] for r in result["rounds"]], review_receipt.read_links(args.links))
                elif args.command == "backfill":
                    from . import history_snapshot
                    result = history_snapshot.build(conn, args.db, _source(conn), _stream(conn),
                                                    output=args.output, with_usage=args.with_usage)
                else:
                    result = _feedback(conn, args) if write else status(conn)
                conn.commit()
                print(json.dumps(result, allow_nan=False))
        return 0
    except (ValueError, sqlite3.Error, OSError, OverflowError, KeyError) as exc:
        print(f"harness-data: {exc}", file=sys.stderr)
        return 2
