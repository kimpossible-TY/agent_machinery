import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

from .core import InvalidInput, eligible, route, validate
from .credentials import read_api_key
from .decision import evaluate
from .readiness import load_readiness, resolve_catalog, update_readiness, write_json_atomic


def load(path):
    value = json.loads(Path(path).read_text())
    if not isinstance(value, dict):
        raise InvalidInput("input must be a JSON object")
    return value


def current_candidates(task, catalog, candidates, assessment):
    validate(task, catalog)
    profiles = {p["id"]: p for p in eligible(task, catalog)
                if not task.get("requested_profile") or p["id"] == task["requested_profile"]}
    current = []
    for candidate in candidates:
        profile = profiles.get(candidate["id"])
        if profile is None or profile["capability_tier"] < assessment.get("minimum_tier", 0):
            continue
        if assessment.get("requires_gui") and "gui" not in profile["tools"]:
            continue
        if all(profile[key] == candidate.get(key) for key in
               ("id", "executor", "model", "effort", "environment", "quota_group")):
            current.append(candidate)
    return current


def recommend(task, catalog, response, state, live=False, key_file=None, *, readiness=None, now=None):
    if readiness is not None:
        catalog = resolve_catalog(catalog, readiness, now=now)
    validate(task, catalog)
    digest = hashlib.sha256(json.dumps(task, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Reserve a private state file before SQLite opens it.
    fd = os.open(state, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600) if not state.exists() else None
    if fd is not None:
        os.close(fd)
    with closing(sqlite3.connect(state, timeout=35)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS assignments (task_id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT digest, result FROM assignments WHERE task_id=?", (task["task_id"],)).fetchone()
        if old:
            if old[0] != digest:
                raise InvalidInput("task_id already assigned with different input; use a revised task_id")
            result = json.loads(old[1])
            # Preserve assignment identity, but never silently run a now unavailable profile.
            selected = result["selection"]
            assessment = result.get("assessment", {
                "spec_status": "not_evaluated" if result.get("reason_codes") == ["user_selected_profile"]
                               else "previous_policy"
            })
            current = current_candidates(task, catalog, [selected, *result["fallbacks"]], assessment)
            if selected not in current:
                return {"task_id": task["task_id"], "status": "needs_review", "reason_codes": ["stored_assignment_no_longer_available"], "previous_selection": selected}
            return {**result, "reused": True, "assessment": assessment, "fallbacks": current[1:]}
        result = route(task, catalog)
        if result["status"] == "needs_decision":
            if live:
                response = evaluate(task, read_api_key(key_file))
                if not isinstance(response, dict):
                    raise InvalidInput("decision response must be a JSON object")
            if response is not None:
                result = route(task, catalog, response)
                result["decision_source"] = "gemini_api" if live else "fixture"
                if live and isinstance(response.get("usage"), dict):
                    result["decision_usage"] = {
                        key: value for key, value in response["usage"].items()
                        if key in ("total_input_tokens", "total_output_tokens", "total_tokens")
                        and type(value) is int and value >= 0
                    }
                if not live:
                    result["simulation"] = True
        if result["status"] == "assigned":
            db.execute("INSERT INTO assignments VALUES (?, ?, ?)", (task["task_id"], digest, json.dumps(result)))
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Recommend an execution profile; never execute tasks")
    sub = parser.add_subparsers(dest="command", required=True)

    rec = sub.add_parser("recommend")
    rec.add_argument("--task", required=True)
    rec.add_argument("--catalog", required=True)
    group = rec.add_mutually_exclusive_group()
    group.add_argument("--decision-file", help="Offline fixture; output is marked simulation")
    group.add_argument("--live", action="store_true", help="Send goal, acceptance and required_tools to Gemini")
    rec.add_argument("--key-file", help="Private key file for --live; GEMINI_API_KEY takes precedence")
    rec.add_argument("--state", default=".state/assignments.sqlite3")
    rec.add_argument("--readiness", help="Optional dynamic readiness overlay JSON")
    rec.add_argument("--now", type=int, help="Optional Unix epoch timestamp for cooldown evaluation")

    check = sub.add_parser("check-candidates", help="Recheck stored candidates immediately before dispatch")
    check.add_argument("--packet", required=True)
    check.add_argument("--catalog", required=True)
    check.add_argument("--readiness")
    check.add_argument("--now", type=int)

    res = sub.add_parser("resolve-catalog")
    res.add_argument("--catalog", required=True)
    res.add_argument("--readiness", required=True)
    res.add_argument("--now", type=int, help="Optional Unix epoch timestamp for cooldown evaluation")
    res.add_argument("--output", help="Optional file path to atomically write resolved catalog JSON")

    upd = sub.add_parser("update-readiness")
    upd.add_argument("--readiness", required=True)
    upd.add_argument("--event", required=True, choices=["quota_429", "auth_error", "set-availability", "clear-cooldown"])
    upd.add_argument("--profile", dest="profile_id")
    upd.add_argument("--quota-group")
    upd.add_argument("--blocked-until", type=int)
    upd.add_argument("--availability", choices=["available", "unavailable", "unknown"])
    upd.add_argument("--verified-by", choices=["operator", "live_probe"])
    upd.add_argument("--source-run-id")
    upd.add_argument("--reason")
    upd.add_argument("--now", type=int, help="Optional Unix epoch timestamp")

    args = parser.parse_args(argv)
    try:
        if args.command == "check-candidates":
            packet = load(args.packet)
            catalog = resolve_catalog(load(args.catalog), load_readiness(Path(args.readiness))
                                      if args.readiness else None, now=args.now)
            current = current_candidates(packet["task"], catalog, packet["candidates"], packet["assessment"])
            print(json.dumps({"candidates": current, "execution_authorized": False}))
            return 0
        if args.command == "recommend":
            readiness_data = load_readiness(Path(args.readiness)) if args.readiness else None
            result = recommend(
                load(args.task),
                load(args.catalog),
                load(args.decision_file) if args.decision_file else None,
                Path(args.state),
                args.live,
                args.key_file,
                readiness=readiness_data,
                now=args.now,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "assigned" else 2
        if args.command == "resolve-catalog":
            resolved = resolve_catalog(load(args.catalog), load_readiness(Path(args.readiness)), now=args.now)
            if args.output:
                write_json_atomic(Path(args.output), resolved)
            print(json.dumps(resolved, ensure_ascii=False, indent=2))
            return 0
        if args.command == "update-readiness":
            updated = update_readiness(
                Path(args.readiness),
                event=args.event,
                now=args.now,
                profile_id=args.profile_id,
                quota_group=args.quota_group,
                blocked_until=args.blocked_until,
                availability=args.availability,
                verified_by=args.verified_by,
                source_run_id=args.source_run_id,
                reason=args.reason,
            )
            print(json.dumps({"status": "ok", "schema_version": 1, "updated_at": updated["updated_at"]}, ensure_ascii=False, indent=2))
            return 0
    except (ValueError, OSError, KeyError, TypeError, AttributeError, sqlite3.Error):
        # Avoid echoing JSON inputs, paths, or upstream responses into bot transcripts.
        print(json.dumps({"status": "error", "reason_codes": ["invalid_input_state_or_provider_failure"]}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
