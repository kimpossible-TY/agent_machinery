"""Local interface independent of the optional review and Harness data producers."""

import argparse
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from ..utf8_safe import sanitize_utf8_value
from .assessment import assess, iso
from .events import example
from .inventory import inventory
from .journal import Journal
from .lifecycle import ACTIONS, PLANS, RATIONALES
from .registry import CATEGORIES, PROJECT, REASONS, ROOT, Registry, read_json


def parser():
    p = argparse.ArgumentParser(prog="experiment-manager", allow_abbrev=False)
    groups = p.add_subparsers(dest="command", required=True)
    listing = groups.add_parser("list", allow_abbrev=False)
    listing.add_argument("--project")
    listing.add_argument("--category")
    listing.add_argument("--local", action="store_true", help="include saved local reminders")
    preview = groups.add_parser("preview-event", allow_abbrev=False, help="synthetic example, never sent")
    preview.add_argument("--reason", choices=REASONS, required=True)
    preview.add_argument("--as-of", required=True)
    scan = groups.add_parser("inventory", allow_abbrev=False)
    scan.add_argument("--repo", type=Path, default=ROOT.parent)
    scan.add_argument("--profile", type=Path)
    scan.add_argument("--project")
    for command in ("status", "assess", "reconcile", "record"):
        lookup = groups.add_parser(command, allow_abbrev=False)
        lookup.add_argument("--project", default="agent_machinery")
        lookup.add_argument("--id", required=command != "reconcile")
        lookup.add_argument("--revision", type=int, required=command == "record")
        if command == "status":
            lookup.add_argument("--history", action="store_true")
        if command in ("assess", "reconcile"):
            lookup.add_argument("--report", type=Path)
        if command == "assess":
            lookup.add_argument("--as-of")
            lookup.add_argument("--started-at")
            lookup.add_argument("--decision-due-at")
        if command == "reconcile":
            lookup.add_argument("--start-calendar", type=Path, help="start a local review clock")
            lookup.add_argument(
                "--missing", action="store_true", help="mark a previously imported source unavailable"
            )
        if command == "record":
            lookup.add_argument("--expected-sequence", type=int, required=True)
            lookup.add_argument("--expected-evidence", required=True)
            lookup.add_argument("--action", choices=ACTIONS, required=True)
            lookup.add_argument("--rationale", choices=RATIONALES, required=True)
            lookup.add_argument("--until")
            lookup.add_argument("--plan", choices=PLANS)
            lookup.add_argument("--change-pr", type=int)
    return p


def _object(path):
    if path is None:
        return None
    obj = read_json(path)
    if not isinstance(obj, dict):
        raise TypeError("expected an input object")
    return obj


def _list(args, registry):
    rows = [
        {k: row[k] for k in ("project", "id", "revision", "title", "category", "track", "origin")}
        for row in registry.entries.values()
        if (not args.project or row["project"] == args.project)
        and (not args.category or row["category"] == args.category)
    ]
    rows.sort(key=lambda r: (r["project"], r["id"], r["revision"]))
    if args.local:
        Journal().summaries(rows)
        order = {name: i for i, name in enumerate(REASONS)}
        rows.sort(
            key=lambda r: (
                order.get((r["local"] or {}).get("priority"), len(order)),
                not (r["local"] or {}).get("triage_due"),
                bool((r["local"] or {}).get("local_owner")),
            )
        )
    return {"count": len(rows), "categories": Counter(r["category"] for r in rows), "entries": rows}


def _reconcile(args, registry):
    if args.id is None:
        if args.revision is not None or args.report or args.start_calendar or args.missing:
            raise ValueError("a single experiment id is required")
        # Superseded definitions remain addressable in the journal. Applying
        # today's policy to them would invalidate an otherwise valid batch.
        current = {}
        for (project, key, revision), entry in registry.entries.items():
            if project == args.project and (key not in current or revision > current[key]["revision"]):
                current[key] = entry
        entries = list(current.values())
    else:
        entries = [registry.resolve(args.project, args.id, args.revision)]
    states, changed = Journal().reconcile(
        entries,
        registry.policy,
        report=_object(args.report),
        start_calendar=_object(args.start_calendar),
        missing=args.missing,
    )
    return {
        "count": len(states),
        "changed": changed,
        "triage_due": sum(s["triage_due"] for s in states),
        "local": states[0] if len(states) == 1 else None,
    }


def execute(args, registry):
    if args.command == "preview-event":
        return example(registry, args.reason, args.as_of)
    if args.project is not None and not PROJECT.fullmatch(args.project):
        raise ValueError("invalid project")
    if args.command == "inventory":
        profile = read_json(args.profile) if args.profile is not None else None
        if args.profile is not None and not isinstance(profile, dict):
            raise ValueError("expected a profile object")
        return inventory(registry, args.repo, profile=profile, project=args.project)
    if args.command == "list":
        if args.category is not None and args.category not in CATEGORIES:
            raise ValueError("invalid category")
        return _list(args, registry)
    if args.command == "reconcile":
        return _reconcile(args, registry)
    entry = registry.resolve(args.project, args.id, args.revision)
    if args.command == "assess":
        return assess(
            entry,
            registry.policy,
            _object(args.report),
            as_of=iso(datetime.now(UTC)) if args.as_of is None else args.as_of,
            started_at=args.started_at,
            decision_due_at=args.decision_due_at,
        )
    if args.command == "record":
        fields = (
            "expected_sequence",
            "expected_evidence",
            "action",
            "rationale",
            "until",
            "plan",
            "change_pr",
        )
        state = Journal().record(entry, registry.policy, **{field: getattr(args, field) for field in fields})
        return {"local": state}
    return dict(
        definition=entry,
        current_enabled=None,
        decision=None,
        owner_confirmed=False,
        **Journal().inspect(entry, history=args.history),
    )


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
    except (
        OSError,
        OverflowError,
        RecursionError,
        TypeError,
        ValueError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as e:
        # Never echo raw report contents, paths or credentials in a diagnostic.
        detail = str(e) if type(e) is ValueError else "invalid or unavailable input"
        print(json.dumps({"error": detail, "execution_authorized": False}), file=sys.stderr)
        return 2
