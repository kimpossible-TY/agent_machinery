"""Local interface independent of the optional review and Harness data producers."""

import argparse
import json
import sys
from collections import Counter

from ..utf8_safe import sanitize_utf8_value
from .registry import CATEGORIES, PROJECT, Registry


def parser():
    p = argparse.ArgumentParser(prog="experiment-manager", allow_abbrev=False)
    groups = p.add_subparsers(dest="command", required=True)
    listing = groups.add_parser("list", allow_abbrev=False)
    listing.add_argument("--project")
    listing.add_argument("--category")
    lookup = groups.add_parser("status", allow_abbrev=False)
    lookup.add_argument("--project", default="agent_machinery")
    lookup.add_argument("--id", required=True)
    lookup.add_argument("--revision", type=int)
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
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
            )
        )
        return 0
    except (OSError, RecursionError, ValueError) as e:
        # Keep registry input and file paths out of diagnostics.
        detail = str(e) if type(e) is ValueError else "invalid or unavailable input"
        print(json.dumps({"error": detail, "execution_authorized": False}), file=sys.stderr)
        return 2
