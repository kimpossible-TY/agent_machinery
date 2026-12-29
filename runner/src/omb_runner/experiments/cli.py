"""Local interface independent of the optional review and Harness data producers."""

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from ..utf8_safe import sanitize_utf8_value
from .assessment import assess, iso
from .common import read_report_json
from .registry import CATEGORIES, PROJECT, Registry


def parser():
    p = argparse.ArgumentParser(prog="experiment-manager", allow_abbrev=False)
    groups = p.add_subparsers(dest="command", required=True)
    listing = groups.add_parser("list", allow_abbrev=False)
    listing.add_argument("--project")
    listing.add_argument("--category")
    for command in ("status", "assess"):
        lookup = groups.add_parser(command, allow_abbrev=False)
        lookup.add_argument("--project", default="agent_machinery")
        lookup.add_argument("--id", required=True)
        lookup.add_argument("--revision", type=int)
        if command == "assess":
            lookup.add_argument("--report", type=Path)
            lookup.add_argument("--as-of")
            lookup.add_argument("--started-at")
            lookup.add_argument("--decision-due-at")
    return p


def execute(args, registry):
    if args.command == "list":
        if args.project is not None and not PROJECT.fullmatch(args.project):
            raise ValueError("invalid project")
        if args.category is not None and args.category not in CATEGORIES:
            raise ValueError("invalid category")
        rows = [
            {k: row[k] for k in ("project", "id", "revision", "title", "category", "track", "origin")}
            for row in registry.entries.values()
            if (args.project is None or row["project"] == args.project)
            and (args.category is None or row["category"] == args.category)
        ]
        rows.sort(key=lambda r: (r["project"], r["id"], r["revision"]))
        return {"count": len(rows), "categories": Counter(r["category"] for r in rows), "entries": rows}
    entry = registry.resolve(args.project, args.id, args.revision)
    if args.command == "assess":
        report = read_report_json(args.report) if args.report else None
        if args.report and not isinstance(report, dict):
            raise ValueError("expected a report object")
        return assess(
            entry,
            registry.policy,
            report,
            as_of=iso(datetime.now(UTC)) if args.as_of is None else args.as_of,
            started_at=args.started_at,
            decision_due_at=args.decision_due_at,
        )
    return {"definition": entry, "current_enabled": None, "decision": None, "owner_confirmed": False}


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(args, Registry.load())
        payload = sanitize_utf8_value(
            dict(
                schema_version=1,
                manager="Experiment Manager",
                execution_authorized=False,
                notifications_enabled=False,
                eligible_for_promotion=False,
                **result,
            )
        )
        print(
            json.dumps(
                payload,
                ensure_ascii=True,
                allow_nan=False,
                sort_keys=True,
            )
        )
        return 0
    except (OSError, OverflowError, RecursionError, ValueError) as e:
        # Keep registry input, report contents and file paths out of diagnostics.
        detail = str(e) if type(e) is ValueError else "invalid or unavailable input"
        print(json.dumps({"error": detail, "execution_authorized": False}), file=sys.stderr)
        return 2
