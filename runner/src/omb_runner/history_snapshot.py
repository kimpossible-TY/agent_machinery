"""Materialize a reproducible, private history dataset outside the live DB."""
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import time

from . import harness_history
from .harness_capture import digest


def _empty_usage():
    return dict(attempts=0, with_model=0, full_tokens=0, full_cost=0, logs=Counter())


def _count_usage(summary, entry):
    status = entry["log_status"]
    summary["attempts"] += 1
    summary["with_model"] += int(entry["attempt"]["model"] is not None)
    summary["logs"][status] += 1
    summary["full_tokens"] += int(harness_history.measured(entry, "input_tokens", "output_tokens"))
    summary["full_cost"] += int(harness_history.measured(entry, "reported_cost_usd"))


def _summarize(summary, run):
    if run["kind"] == "work_item.history":
        summary["work_item_events"][run["action"]] += 1
        summary["work_item_issues"].update(run["issues"])
        return
    quality = run["quality"]
    summary["states"][run["state"]] += 1
    summary["modes"][run["last_context"]["mode"] or "unknown"] += 1
    summary["cohorts"][quality["cohort"]] += 1
    summary["gates"][quality["gate_evidence"]] += 1
    for key in ("token_coverage", "cost_coverage"):
        summary["run_usage"][key][quality[key]] += 1
        if quality["gate_baseline"]:
            summary["gate_baseline_usage"][key][quality[key]] += 1
    if run["source"] == "omb" and run["state"] == "DONE":
        summary["done_advisory"][quality["final_advisory"]] += 1
        if quality["gate_baseline"]:
            summary["gate_baseline_advisory"][quality["final_advisory"]] += 1
    summary["issues"].update(quality["issues"])
    for key in ("created_at", "updated_at"):
        bounds = summary["time_bounds"][key]
        value = run[key]
        bounds["first"] = min(bounds["first"], value) if bounds["first"] is not None else value
        bounds["last"] = max(bounds["last"], value) if bounds["last"] is not None else value
    period = datetime.fromtimestamp(run["created_at"], timezone.utc).strftime("%G-W%V")
    week = summary["created_week_utc"][period]
    week["runs"] += 1
    week["conflicts"] += int(quality["cohort"] == "conflict")
    week["done"] += int(run["state"] == "DONE")
    week["gate_baseline"] += int(quality["gate_baseline"])
    totals = summary["totals"]
    totals["runs"] += 1
    totals["transitions"] += len(run["transitions"])
    totals["attempts"] += len(run["attempts"])
    totals["work_item_links"] += len(run["work_item_ids"])
    totals["gate_baseline"] += int(quality["gate_baseline"])
    totals["task_fingerprint"] += int(run["last_context"]["task_sha256"] is not None)
    totals["catalog_fingerprint"] += int(run["catalog_sha256"] is not None)
    totals["last_policy_fingerprint"] += int(run["last_context"]["policy_sha256"] is not None)
    totals["retried_runs"] += int(run["retry_count"] > 0)
    for link in set(item["link"] for item in run["attempts"]):
        summary["runs_with_links"][link] += 1
    for entry in run["attempts"]:
        summary["attempt_links"][entry["link"]] += 1
        attempt = entry["attempt"]
        summary["roles"][attempt["role"]] += 1
        if attempt["role"] == "verification" and attempt["reported_verdict"] == "pass":
            count = entry["unverified_count"]
            summary["pass_advisory"]["not_recorded" if count is None else
                                     "has_unverified" if count else "none_reported"] += 1
        totals["command_records"] += len(attempt["command_evidence"])
        totals["reused_command_records"] += sum(int(c["reused"]) for c in attempt["command_evidence"])
        if entry["log_status"] == "not_applicable":
            continue
        _count_usage(summary["model_attempts"], entry)
        _count_usage(summary["executors"][attempt["executor"] or "unknown"], entry)
        week["model_attempts"] += 1
        week["full_tokens"] += int(harness_history.measured(entry, "input_tokens", "output_tokens"))


def _format(obj):
    return (json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n").encode()


def _private(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _publish(stage, destination, manifest):
    """Publish by one rename. An existing dataset must be byte-identical."""
    if not destination.exists() and not destination.is_symlink():
        try:
            os.rename(stage, destination)
            return True
        except OSError:
            if not destination.exists():
                raise
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError("unsafe snapshot destination")
    for name in ("quality.json", *manifest["files"]):
        saved = destination / name
        if not saved.is_file() or saved.is_symlink() or saved.stat().st_size != (stage / name).stat().st_size:
            raise ValueError("existing snapshot is incomplete or unsafe")
        with saved.open("rb") as old, (stage / name).open("rb") as new:
            if any(a != b for a, b in zip(iter(lambda: old.read(65536), b""),
                                          iter(lambda: new.read(65536), b""), strict=True)):
                raise ValueError("existing snapshot differs; choose another output directory")
    return False


def build(conn, db: Path, source, stream, *, output=None, with_usage=False):
    """Without an output directory this is a read-only audit, including manifest digests."""
    key = digest([source, str(db.resolve())])
    totals = Counter({k: 0 for k in ("runs", "transitions", "attempts", "gate_baseline", "command_records",
                                    "reused_command_records", "work_item_links", "retried_runs", "task_fingerprint",
                                    "catalog_fingerprint", "last_policy_fingerprint")})
    summary = dict(schema_version=1, kind="history.quality", source=source, source_key=key,
                   live_stream_id=stream, with_usage=with_usage, coverage={}, totals=totals,
                   time_bounds={k: dict(first=None, last=None) for k in ("created_at", "updated_at")},
                   states=Counter(), modes=Counter(), issues=Counter(), cohorts=Counter(), gates=Counter(),
                   pass_advisory=Counter(), done_advisory=Counter(), gate_baseline_advisory=Counter(),
                   roles=Counter(), attempt_links=Counter(), runs_with_links=Counter(),
                   model_attempts=_empty_usage(), executors=defaultdict(_empty_usage),
                   run_usage=defaultdict(Counter), gate_baseline_usage=defaultdict(Counter),
                   created_week_utc=defaultdict(Counter), work_item_events=Counter(), work_item_issues=Counter(),
                   files={})
    names = {"run.history": "runs.jsonl", "work_item.history": "work-items.jsonl"}
    hashes = {name: sha256() for name in names.values()}
    sizes = Counter()
    with ExitStack() as stack:
        if output is not None:
            if output.is_symlink():
                raise ValueError("refusing symlink output directory")
            output.mkdir(mode=0o700, parents=True, exist_ok=True)
            stage = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".backfill-", dir=output)))
        with ExitStack() as files:
            writers = {name: files.enter_context(_private(stage / name)) for name in hashes} if output else {}
            records = harness_history.project(conn, db, source, stream, key, with_usage,
                                               int(time.time()), summary["coverage"])
            for record in records:
                _summarize(summary, record)
                name = names[record["kind"]]
                line = _format(record)
                hashes[name].update(line)
                sizes[name] += 1
                if writers:
                    writers[name].write(line)
        if totals["runs"] != summary["coverage"]["historical_runs"]:
            raise ValueError("history coverage mismatch")
        summary["files"] = {n: dict(rows=sizes[n], sha256=h.hexdigest()) for n, h in hashes.items()}
        summary["snapshot_id"] = digest(summary)
        if output is None:
            return summary
        with _private(stage / "quality.json") as report:
            report.write((json.dumps(summary, sort_keys=True, indent=2, allow_nan=False) + "\n").encode())
        dest = output / (source + "-" + summary["snapshot_id"])
        created = _publish(stage, dest, summary)
        return dict(source=source, snapshot_id=summary["snapshot_id"], created=created,
                    directory=str(dest.resolve()), coverage=summary["coverage"], totals=totals,
                    model_attempts=summary["model_attempts"])
