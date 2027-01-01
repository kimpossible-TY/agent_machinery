"""Route explicit Spot invocations and follow-ups for registered Spot runs."""
import argparse
from contextlib import closing, suppress
import errno
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import weakref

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


def _follow_up_run_id(command, args):
    # Match the CLI's unambiguous argparse prefixes, including --flag=value.
    # --run-now and --reason compete with --run-id on these subcommands.
    competing = {"approve": "--run-now", "cancel": "--reason", "revoke-spec-successors": "--reason"}
    value = None
    for index, arg in enumerate(args):
        flag, equals, item = arg.partition("=")
        if not flag.startswith("--r") or not "--run-id".startswith(flag):
            continue
        if competing.get(command, "").startswith(flag):
            continue
        value = item if equals else (args[index + 1] if index + 1 < len(args) else None)
    return value


def _check_regular_file(path, label):
    """Return True if path exists as a non-symlink regular file, False if absent."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        raise OSError(f"refusing symlink {label}: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"regular file required for {label}: {path}")
    return True


def _sidecars(db):
    """Validate every journal sidecar, even when an earlier one already exists."""
    found = []
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(db) + suffix)
        if _check_regular_file(sidecar, f"database {suffix.lstrip('-').upper()}"):
            found.append(sidecar)
    return found


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _unlink_quiet(path):
    with suppress(OSError):
        Path(path).unlink()


class _SnapshotConnection:
    """Own a private immutable snapshot and delete its temp file on close."""

    def __init__(self, conn, path):
        self._conn = conn
        self._path = path
        self._finalizer = weakref.finalize(self, _unlink_quiet, path)

    def execute(self, sql, parameters=()):
        return self._conn.execute(sql, parameters)

    def close(self):
        try:
            self._conn.close()
        finally:
            self._finalizer()


def _open_snapshot_connection(path):
    conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5)
    return _SnapshotConnection(conn, path)


def _open_live_db(db, opened_info):
    # SQLite handles concurrency and recovery while a journal is present.
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        current = db.lstat()
        if not stat.S_ISREG(current.st_mode):
            raise OSError(f"database path changed during open: {db}")
        if (current.st_dev, current.st_ino) != (opened_info.st_dev, opened_info.st_ino):
            raise OSError(f"database changed during open: {db}")
    except BaseException:
        conn.close()
        raise
    return conn


def _copy_snapshot(db, source_fd, before):
    # A checkpoint may update the source while we copy it. Open only a stable
    # private copy as immutable so SQLite cannot create sidecars on the source.
    temp_fd, raw_path = tempfile.mkstemp(prefix="omb-spot-db-", suffix=".sqlite3")
    temp_path = Path(raw_path)
    keep_temp = False
    try:
        while chunk := os.read(source_fd, 1024 * 1024):
            offset = 0
            while offset < len(chunk):
                offset += os.write(temp_fd, chunk[offset:])
        try:
            current = db.lstat()
        except FileNotFoundError:
            return None
        if (_file_identity(os.fstat(source_fd)) != _file_identity(before)
                or not stat.S_ISREG(current.st_mode)
                or _file_identity(current) != _file_identity(before)
                or _sidecars(db)):
            return None
        conn = _open_snapshot_connection(temp_path)
        keep_temp = True
        return conn
    finally:
        try:
            os.close(temp_fd)
        finally:
            if not keep_temp:
                _unlink_quiet(temp_path)


def _open_readonly_db(db):
    for _attempt in range(3):
        try:
            fd = os.open(db, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise OSError(f"refusing symlink database: {db}") from exc
            raise
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise OSError(f"regular file required for database: {db}")
            if _sidecars(db):
                break
            if conn := _copy_snapshot(db, fd, before):
                return conn
        finally:
            os.close(fd)
    else:
        raise OSError(f"database changed during snapshot: {db}")
    return _open_live_db(db, before)


def _known_run(db, run_id):
    conn = _open_readonly_db(db)
    if conn is None:
        return False
    with closing(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
            return False
        columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "context_json" not in columns:
            return False
        return conn.execute(
            "SELECT 1 FROM runs WHERE run_id=? AND json_valid(context_json) "
            "AND json_extract(context_json, '$.spot_checks') IS NOT NULL LIMIT 1",
            (run_id,),
        ).fetchone() is not None


def _resolve_effective_db(overrides, spot_db):
    # Match RunnerConfig.from_env precedence:
    # --db > OMB_RUNNER_DB > --state-dir/runner.sqlite3 > OMB_RUNNER_STATE_DIR/runner.sqlite3 > default.
    explicit_db = overrides.get("--db")
    explicit_state_dir = overrides.get("--state-dir")
    env_db = os.environ.get("OMB_RUNNER_DB") or None
    env_state_dir = os.environ.get("OMB_RUNNER_STATE_DIR") or None
    if explicit_db:
        return Path(explicit_db)
    if env_db:
        return Path(env_db)
    if explicit_state_dir:
        return Path(explicit_state_dir) / "runner.sqlite3"
    if env_state_dir:
        return Path(env_state_dir) / "runner.sqlite3"
    return spot_db


def _command_and_overrides(args):
    # The CLI takes DB and state overrides before the subcommand, including
    # unambiguous abbreviations accepted by its global argparse parser.
    overrides = {}
    index = 0
    while index < len(args) and args[index].startswith("-"):
        flag, equals, value = args[index].partition("=")
        index += 1
        if flag.startswith("--") and flag != "--":
            key = next((key for key in ("--db", "--state-dir") if key.startswith(flag)), None)
            if key:
                if not equals and index < len(args):
                    value = args[index]
                    index += 1
                overrides[key] = value
    return index, overrides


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
    explicit_vm = _has_flag(flags, "--vm")
    if explicit_spot and explicit_vm:
        parser.error("--spot-checks cannot be combined with --vm")
    try:
        if not explicit_vm:
            index, overrides = _command_and_overrides(flags)
            run_id = (
                _follow_up_run_id(flags[index], flags[index + 1:])
                if index < len(flags) and flags[index] in FOLLOW_UPS else None
            )
            if explicit_spot or run_id:
                effective_db = _resolve_effective_db(overrides, options.spot_db)
                same_db = effective_db.resolve() == options.spot_db.resolve()
                if explicit_spot:
                    if not same_db:
                        parser.error("Spot commands require the database configured by --spot-db")
                    _check_regular_file(options.spot_db, "database")
                    _sidecars(options.spot_db)
                if same_db and (explicit_spot or _known_run(options.spot_db, run_id)):
                    forwarded = [arg for arg in flags if arg != "--local"] + forwarded[len(flags):]
                    # Pin the default too, so lookup and execution use the same DB.
                    os.execve(options.spot_cli, [str(options.spot_cli), *forwarded],
                              {**os.environ, "OMB_RUNNER_DB": str(options.spot_db)})
        os.execv(options.legacy_cli, [str(options.legacy_cli), *forwarded])
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"omb-spot-dispatch: {exc}", file=sys.stderr)
        return 2
