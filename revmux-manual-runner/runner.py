"""One-request, offline, manually invoked mock runner. Python 3.10+; stdlib only."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass


_ROOT = Path(__file__).absolute().parent
REVIEW_ID = "mock-synthetic-review-001"
TASK_ID = "human-synthetic-only"
RUN_ID = "mock-01"
SOURCE_SHA256 = "24cd4bd39ffbd81cfce72aa3c5de1e1d4efd74355176c7a4603ab3a7fd387b7c"
REVISION = "b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c"
FINDER_EXPECTED = 2
_BYTE_LIMIT = 16384
_MOCK_DEADLINE_TICKS = 4
_IDENTITY = {
    "schema_version": 1,
    "review_id": REVIEW_ID,
    "task_id": TASK_ID,
    "run_id": RUN_ID,
    "revision": REVISION,
    "execution_mode": "mock",
    "finder_expected": FINDER_EXPECTED,
}
_RESULT_KEYS = set(_IDENTITY) | {"state", "verification_verdict", "finder_reported"}
_CLAIM = {**_IDENTITY, "source_sha256": SOURCE_SHA256}
_RESULT_PENDING = ".result-pending"


class RunnerError(Exception):
    """A stable, non-secret public error code."""


def _canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise RunnerError("duplicate_json_key")
        obj[key] = value
    return obj


def _decode(data):
    try:
        return json.loads(data, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError) as exc:
        raise RunnerError("invalid_json") from exc


def _check_request(review_id):
    if type(review_id) is not str or review_id != REVIEW_ID:
        raise RunnerError("request_not_allowed")


def validate_result(value):
    """Validate the v1 terminal contract before exposing any result."""
    if type(value) is not dict or set(value) != _RESULT_KEYS:
        raise RunnerError("result_fields_mismatch")
    for key, expected in _IDENTITY.items():
        if type(value[key]) is not type(expected) or value[key] != expected:
            raise RunnerError("result_identity_mismatch")
    reported = value["finder_reported"]
    if type(reported) is not int or not 0 <= reported <= FINDER_EXPECTED:
        raise RunnerError("invalid_finder_count")
    state = value["state"]
    verdict = value["verification_verdict"]
    if type(state) is not str or state not in ("succeeded", "failed", "timed_out"):
        raise RunnerError("invalid_terminal_state")
    if state == "succeeded":
        if reported != FINDER_EXPECTED or verdict not in ("confirmed", "no_findings"):
            raise RunnerError("incomplete_success")
    elif verdict is not None:
        raise RunnerError("failure_has_verdict")
    return dict(value)


def _trusted(stat_result, directory=False):
    kind_ok = stat.S_ISDIR(stat_result.st_mode) if directory else stat.S_ISREG(stat_result.st_mode)
    if not kind_ok or stat_result.st_uid != os.getuid() or stat_result.st_mode & 0o022:
        raise RunnerError("unsafe_local_file")
    if not directory and stat_result.st_nlink != 1:
        raise RunnerError("unsafe_file_link")


@contextmanager
def _directory(name, parent_fd=None, create=False):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except FileExistsError:
            pass
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        _trusted(os.fstat(fd), directory=True)
        yield fd
    finally:
        os.close(fd)


def _entry_exists(directory_fd, name):
    try:
        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _read(directory_fd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        _trusted(info)
        if name == "result.json":
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                # The publisher has linked the name but is still syncing it.
                raise FileNotFoundError(name) from exc
            _trusted(os.fstat(fd))
            # A dead publisher drops its lock even if it never synced the name.
            if _entry_exists(directory_fd, _RESULT_PENDING):
                raise FileNotFoundError(name)
        if info.st_size > _BYTE_LIMIT:
            raise RunnerError("file_too_large")
        chunks = []
        remaining = _BYTE_LIMIT + 1
        while remaining:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > _BYTE_LIMIT:
            raise RunnerError("file_too_large")
        return data
    finally:
        os.close(fd)


def _verify_fixtures(root_fd):
    # Never apply or execute these text fixtures; only hash their exact bytes.
    with _directory("fixtures", root_fd) as fixture_fd:
        for name, digest in (("source.txt", SOURCE_SHA256), ("patch.diff", REVISION)):
            if hashlib.sha256(_read(fixture_fd, name)).hexdigest() != digest:
                raise RunnerError("fixture_hash_mismatch")


def _publish(directory_fd, name, value):
    """Publish complete JSON once, without replacing any existing destination."""
    temp_name = ".pending-" + secrets.token_hex(16)
    fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory_fd)
    with os.fdopen(fd, "wb") as stream:
        try:
            stream.write(_canonical(value))
            stream.flush()
            os.fsync(fd)
            if name == "result.json":
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Do not mask an existing result on a duplicate publish.
                if _entry_exists(directory_fd, name):
                    raise FileExistsError(name)
                # Persist the marker before the result name can become visible.
                os.mkdir(_RESULT_PENDING, 0o700, dir_fd=directory_fd)
                os.fsync(directory_fd)
            # Same-directory hard link is an atomic create-if-absent, unlike replace().
            os.link(temp_name, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
                    follow_symlinks=False)
        finally:
            os.unlink(temp_name, dir_fd=directory_fd)
        try:
            os.fsync(directory_fd)
            if name == "result.json":
                os.rmdir(_RESULT_PENDING, dir_fd=directory_fd)
                os.fsync(directory_fd)
        except OSError:
            # Withdraw only our own failed publication before releasing the lock.
            # Never remove a replacement or the permanent one-shot claim.
            if name == "result.json" and os.path.samestat(
                    os.fstat(fd), os.stat(name, dir_fd=directory_fd, follow_symlinks=False)):
                os.unlink(name, dir_fd=directory_fd)
                if _entry_exists(directory_fd, _RESULT_PENDING):
                    os.rmdir(_RESULT_PENDING, dir_fd=directory_fd)
                os.fsync(directory_fd)
            raise


@dataclass(frozen=True)
class _MockEvidence:
    finder_ids: tuple[str, ...]
    finding_ids: tuple[str, ...]
    aggregated: bool
    verified: bool
    verifier_finding_ids: tuple[str, ...]
    verdict: str | None
    terminal: str


def _mock_execute(scenario="confirmed"):
    """Finite logical-time simulation. Scenario is an internal TEST seam only."""
    if scenario not in ("confirmed", "no_findings", "failure", "timeout", "incomplete"):
        raise RunnerError("unknown_test_scenario")
    reports = []
    for finder, tick in (("finder-a", 1), ("finder-b", 5 if scenario == "timeout" else 2)):
        if tick > _MOCK_DEADLINE_TICKS:
            return _MockEvidence(tuple(reports), (), False, False, (), None, "timed_out")
        if scenario == "failure" and finder == "finder-b":
            return _MockEvidence(tuple(reports), (), False, False, (), None, "failed")
        if scenario != "incomplete" or finder != "finder-b":
            reports.append(finder)
    findings = () if scenario == "no_findings" else ("synthetic-arithmetic-change",)
    return _MockEvidence(tuple(reports), findings, True, True, findings,
                         "no_findings" if not findings else "confirmed", "succeeded")


def _result_from_evidence(evidence):
    expected_ids = {"finder-a", "finder-b"}
    reported = len(set(evidence.finder_ids) & expected_ids)
    complete = (
        len(evidence.finder_ids) == FINDER_EXPECTED
        and set(evidence.finder_ids) == expected_ids
        and evidence.aggregated is True
        and evidence.verified is True
        and evidence.verifier_finding_ids == evidence.finding_ids
        and ((evidence.verdict == "confirmed" and bool(evidence.finding_ids))
             or (evidence.verdict == "no_findings" and not evidence.finding_ids))
    )
    state = evidence.terminal
    if state not in ("failed", "timed_out") and (state != "succeeded" or not complete):
        state = "failed"
    result = {**_IDENTITY, "state": state, "finder_reported": reported,
              "verification_verdict": evidence.verdict if state == "succeeded" else None}
    return validate_result(result)


def _read_terminal(claim_fd):
    if _canonical(_decode(_read(claim_fd, "claim.json"))) != _canonical(_CLAIM):
        raise RunnerError("claim_identity_mismatch")
    return validate_result(_decode(_read(claim_fd, "result.json")))


def run(review_id):
    _check_request(review_id)
    with _directory(str(_ROOT)) as root_fd:
        _verify_fixtures(root_fd)
        with _directory("state", root_fd, create=True) as state_fd:
            try:
                os.mkdir(REVIEW_ID, 0o700, dir_fd=state_fd)
            except FileExistsError as exc:
                raise RunnerError("duplicate_request") from exc
            os.fsync(state_fd)
            # The claim directory is permanent, even on error or process death.
            with _directory(REVIEW_ID, state_fd) as claim_fd:
                _publish(claim_fd, "claim.json", _CLAIM)
                try:
                    result = _result_from_evidence(_mock_execute())
                except Exception:
                    result = {**_IDENTITY, "state": "failed", "finder_reported": 0,
                              "verification_verdict": None}
                _publish(claim_fd, "result.json", validate_result(result))
                return _read_terminal(claim_fd)


def inspect(review_id):
    _check_request(review_id)
    with _directory(str(_ROOT)) as root_fd:
        _verify_fixtures(root_fd)
        try:
            with _directory("state", root_fd) as state_fd:
                try:
                    with _directory(REVIEW_ID, state_fd) as claim_fd:
                        try:
                            terminal = _read_terminal(claim_fd)
                        except FileNotFoundError:
                            return {"review_id": REVIEW_ID, "record_state": "incomplete"}
                        return {"review_id": REVIEW_ID, "record_state": "terminal", "result": terminal}
                except FileNotFoundError:
                    return {"review_id": REVIEW_ID, "record_state": "not_started"}
        except FileNotFoundError:
            return {"review_id": REVIEW_ID, "record_state": "not_started"}


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args == ["--help"]:
        print(f"Usage: python3 -I -B runner.py {{run|status|result}} {REVIEW_ID}")
        return 0
    if len(args) != 2 or args[0] not in ("run", "status", "result"):
        print('{"error":"invalid_arguments"}', file=sys.stderr)
        return 2
    try:
        operation, review_id = args
        if operation == "run":
            value = run(review_id)
            code = {"succeeded": 0, "failed": 1, "timed_out": 124}[value["state"]]
        else:
            status = inspect(review_id)
            if operation == "status":
                value, code = status, 0 if status["record_state"] == "terminal" else 4
            elif status["record_state"] != "terminal":
                raise RunnerError("result_unavailable")
            else:
                value = status["result"]
                code = {"succeeded": 0, "failed": 1, "timed_out": 124}[value["state"]]
        print(_canonical(value).decode(), end="")
        return code
    except RunnerError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 3 if str(exc) == "duplicate_request" else 2
    except OSError:
        # Do not emit arbitrary filesystem paths or a success on failed publication.
        print('{"error":"local_io_error"}', file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
