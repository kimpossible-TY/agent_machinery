"""Recheck review assertions against tracked text in the pushed checkout."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def findings(document):
    if not isinstance(document, dict) or set(document) != {"findings"} or not isinstance(document["findings"], list):
        raise ValueError("expected a findings array")
    result = {}
    for row in document["findings"]:
        required = {"id", "status", "path", "pattern", "command"}
        fields = required | ({"commit"} if row.get("status") == "resolved" else set())
        if set(row) != fields or not all(isinstance(v, str) and v for v in row.values()):
            raise ValueError("invalid finding fields")
        if row["status"] not in {"open", "resolved"} or row["command"] not in {"require-match", "forbid-match"}:
            raise ValueError("invalid finding status or command")
        if row["id"] in result:
            raise ValueError("duplicate finding " + row["id"])
        result[row["id"]] = row
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--base", default=os.environ.get("OMB_DIFF_BASE"),
                        help="base git ref to compare (default: OMB_DIFF_BASE or origin/main)")
    args = parser.parse_args()
    relative = ".omb/open-findings.json"
    ledger = args.ledger or Path(relative)
    if not args.ledger and ledger.resolve() != Path.cwd() / relative:
        raise ValueError("symlinked findings ledger")
    missing = None
    try:
        contents = ledger.read_text()
    except FileNotFoundError:
        policy = os.environ.get("OMB_MISSING_LEDGER", "warn")
        message = f"missing findings ledger: {ledger}"
        if policy == "block" or args.ledger:
            sys.exit(message)
        if policy not in ("warn", "pass"):
            sys.exit(f"invalid missing_ledger policy: {policy}")
        missing = ("OMB_WARNING: " if policy == "warn" else "") + message
        # A fresh standalone checkout may have neither a ledger nor origin/main.
        # An explicit gate base must always resolve, including for a deletion.
        if args.base is None and subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "origin/main"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode:
            print(missing, file=sys.stderr)
            return
        current = {}
    else:
        current = findings(json.loads(contents))
    errors = []
    if not args.ledger:
        try:
            base = subprocess.check_output(
                ["git", "merge-base", "--", args.base if args.base is not None else "origin/main", "HEAD"],
                text=True,
            ).strip()
        except subprocess.CalledProcessError:
            sys.exit("cannot determine the findings comparison base; check --base or OMB_DIFF_BASE")
        if subprocess.check_output(["git", "ls-tree", base, "--", relative]):
            old = findings(json.loads(subprocess.check_output(["git", "show", base + ":" + relative])))
            for key, row in old.items():
                if key not in current or any(row[k] != current[key][k] for k in ("path", "pattern", "command")):
                    errors.append(key + ": historical assertion removed or replaced")
    for key, row in current.items():
        path = Path(row["path"])
        if path.is_absolute() or ".." in path.parts or ".git" in path.parts or path.resolve() != Path.cwd() / path:
            raise ValueError("invalid finding path: " + str(path))
        if row["status"] == "resolved":
            sha = row["commit"]
            if not re.fullmatch("[0-9a-f]{40}", sha) or subprocess.run(["git", "merge-base", "--is-ancestor", sha, "HEAD"]).returncode:
                errors.append(key + ": resolution needs an ancestor commit")
        # git show binds the assertion to the exact commit. Missing inputs fail closed.
        blob = subprocess.check_output(["git", "show", "HEAD:" + path.as_posix()])
        matched = bool(re.search(row["pattern"], blob.decode(), re.MULTILINE))
        if matched != (row["command"] == "require-match"):
            errors.append(f"{key}: {path} failed {row['command']}")
    if errors:
        sys.exit("\n".join(errors))
    if missing:
        print(missing, file=sys.stderr)


if __name__ == "__main__":
    main()
