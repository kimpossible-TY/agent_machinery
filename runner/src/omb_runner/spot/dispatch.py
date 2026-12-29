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


def _option_value(args, flag):
    value = None
    for index, arg in enumerate(args):
        if arg.startswith(flag + "="):
            value = arg.split("=", 1)[1]
        elif arg == flag:
            value = args[index + 1] if index + 1 < len(args) else None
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


def _open_readonly_db(db):
    if not _check_regular_file(db, "database"):
        return None
    try:
        fd = os.open(db, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(f"refusing symlink database: {db}") from exc
        raise
    try:
        opened_info = os.fstat(fd)
        if not stat.S_ISREG(opened_info.st_mode):
            raise OSError(f"regular file required for database: {db}")
    finally:
        os.close(fd)
    sidecars = _sidecars(db)
    if sidecars:
        # SQLite owns concurrency and recovery for a live WAL/SHM/journal DB.
        # Do not mark a mutable DB immutable; use normal read-only locking.
        uri = db.as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            current_info = db.lstat()
            if stat.S_ISLNK(current_info.st_mode) or not stat.S_ISREG(current_info.st_mode):
                raise OSError(f"database path changed during open: {db}")
            if (current_info.st_dev, current_info.st_ino) != (opened_info.st_dev, opened_info.st_ino):
                raise OSError(f"database changed during open: {db}")
        except BaseException:
            conn.close()
            raise
        return conn
    # With no sidecar present the DB may still be updated concurrently in WAL
    # mode. Copy a validated, stable snapshot and open only that private copy as
    # immutable=1 so the live Runner DB is never treated as immutable.
    for _attempt in range(3):
        if _sidecars(db):
            return _open_readonly_db(db)
        temp_fd, raw_path = tempfile.mkstemp(prefix="omb-spot-db-", suffix=".sqlite3")
        temp_path = Path(raw_path)
        keep_temp = False
        try:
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
                while chunk := os.read(fd, 1024 * 1024):
                    offset = 0
                    while offset < len(chunk):
                        offset += os.write(temp_fd, chunk[offset:])
                after = os.fstat(fd)
            finally:
                os.close(fd)
            if _file_identity(before) != _file_identity(after):
                continue
            try:
                current_info = db.lstat()
            except FileNotFoundError:
                return None
            if (stat.S_ISLNK(current_info.st_mode) or not stat.S_ISREG(current_info.st_mode)
                    or _file_identity(current_info) != _file_identity(before)):
                continue
            if _sidecars(db):
                continue
            os.close(temp_fd)
            temp_fd = None
            conn = _open_snapshot_connection(temp_path)
            keep_temp = True
            return conn
        finally:
            if temp_fd is not None:
                os.close(temp_fd)
            if not keep_temp:
                _unlink_quiet(temp_path)
    raise OSError(f"database changed during snapshot: {db}")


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


def _resolve_effective_db(prefix, spot_db):
    # Match RunnerConfig.from_env precedence:
    # --db > OMB_RUNNER_DB > --state-dir/runner.sqlite3 > OMB_RUNNER_STATE_DIR/runner.sqlite3 > default.
    explicit_db = _option_value(prefix, "--db")
    explicit_state_dir = _option_value(prefix, "--state-dir")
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
    effective_db = _resolve_effective_db(args[:index], spot_db)
    if effective_db.resolve() != spot_db.resolve():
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
    explicit_vm = _has_flag(flags, "--vm")
    if explicit_spot and explicit_vm:
        parser.error("--spot-checks cannot be combined with --vm")
    try:
        if explicit_vm:
            executable = options.legacy_cli
        elif explicit_spot or _is_spot_follow_up(flags, options.spot_db):
            executable = options.spot_cli
            forwarded = [arg for arg in flags if arg != "--local"] + forwarded[len(flags):]
        else:
            executable = options.legacy_cli
        os.execv(executable, [str(executable), *forwarded])
    except (OSError, sqlite3.Error) as exc:
        print(f"omb-spot-dispatch: {exc}", file=sys.stderr)
        return 2
