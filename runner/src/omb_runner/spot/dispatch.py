"""Route explicit Spot invocations and follow-ups for registered Spot runs."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys

FOLLOW_UPS = {"approve", "cancel", "recover", "resume", "revoke-spec-successors", "status", "watch"}


def _absolute_path(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("an absolute path is required")
    return path


def _before_separator(args):
    return args[:args.index("--")] if "--" in args else args


def _has_flag(args, flag):
    return any(arg == flag or arg.startswith(flag + "=") for arg in args)


def _option_value(args, flag):
    value = None
    for index, arg in enumerate(args):
        if arg.startswith(flag + "="):
            value = arg.split("=", 1)[1]
        elif arg == flag:
            value = args[index + 1] if index + 1 < len(args) else None
    return value


def _known_run(db, run_id):
    if not db.is_file():
        return False
    # An active Runner uses WAL. Read its live journal when present, and avoid
    # creating journal sidecars for a closed, checkpointed database.
    has_journal = Path(str(db) + "-wal").is_file() and Path(str(db) + "-shm").is_file()
    uri = db.as_uri() + ("?mode=ro" if has_journal else "?mode=ro&immutable=1")
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
            return conn.execute("SELECT 1 FROM runs WHERE run_id=? LIMIT 1", (run_id,)).fetchone() is not None
    return False


def _is_spot_follow_up(args, spot_db):
    # The CLI takes DB and state overrides before the subcommand.
    overrides = {"--db", "--state-dir"}
    skip_value = False
    for index, arg in enumerate(args):
        if skip_value:
            skip_value = False
        elif arg in overrides:
            skip_value = True
        elif not arg.startswith("-"):
            if arg not in FOLLOW_UPS:
                return False
            break
    else:
        return False
    run_id = _option_value(args[index + 1:], "--run-id")
    if not run_id:
        return False
    prefix = args[:index]
    explicit_db = _option_value(prefix, "--db")
    state_dir = _option_value(prefix, "--state-dir")
    if state_dir and not explicit_db:
        explicit_db = os.environ.get("OMB_RUNNER_DB") or str(Path(state_dir) / "runner.sqlite3")
    if explicit_db and Path(explicit_db).resolve() != spot_db.resolve():
        return False
    return _known_run(spot_db, run_id)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    wrapper = _before_separator(args)
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--spot-cli", required=True, type=_absolute_path)
    parser.add_argument("--legacy-cli", required=True, type=_absolute_path)
    parser.add_argument("--spot-db", required=True, type=_absolute_path)
    options = parser.parse_args(wrapper)
    if len(wrapper) == len(args):
        parser.error("separate the original arguments with --")

    forwarded = args[len(wrapper) + 1:]
    flags = _before_separator(forwarded)
    explicit_spot = _has_flag(flags, "--spot-checks")
    if explicit_spot and _has_flag(flags, "--vm"):
        parser.error("--spot-checks cannot be combined with --vm")
    try:
        if explicit_spot or _is_spot_follow_up(flags, options.spot_db):
            executable = options.spot_cli
            forwarded = [arg for arg in flags if arg != "--local"] + forwarded[len(flags):]
        else:
            executable = options.legacy_cli
        os.execv(executable, [str(executable), *forwarded])
    except (OSError, sqlite3.Error) as exc:
        print(f"omb-spot-dispatch: {exc}", file=sys.stderr)
        return 2
