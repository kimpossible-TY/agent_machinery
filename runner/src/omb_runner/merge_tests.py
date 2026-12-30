"""Bind opt-in verbose unittest logs to one immutable merge plan."""
import hashlib
from pathlib import Path
import re
import subprocess

from . import integrations, repo_profile


_LABEL = re.compile(r"(?:^| )--label omb-runner\.unittest=([a-z0-9_-]+)(?= |$)")
_IMAGE = re.compile(r"(?:^| )([^ ]+@sha256:[0-9a-f]{64})(?= |$)")
_CASE = re.compile(r"^test\w* \(([\w.]+)\)(?: \.\.\. (ok|FAIL|ERROR)?)?$", re.M)


def _require(ok):
    if not ok:
        raise ValueError("incomplete merge test evidence")


def _head(repo, base, candidate):
    # PR merge candidates have the reviewed base as their first parent.
    # An ordinary local candidate can also be reviewed directly.
    parents = subprocess.run(
        ["git", "-C", repo, "rev-list", "--parents", "-n", "1", candidate],
        capture_output=True, text=True, check=True, timeout=15, env=repo_profile.clean_git_env(),
    ).stdout.split()
    _require(parents and parents[0] == candidate)
    return parents[2] if len(parents) == 3 and parents[1] == base else candidate


def _suite(config, name, row):
    command, code = row["command"], row["exit_code"]
    image, = _IMAGE.findall(command)
    path = Path(row["log_path"])
    _require(row["timed_out"] is False and type(code) is int and code in (0, 1)
             and not path.is_symlink() and path.is_file() and path.stat().st_size <= 4 * 1024 * 1024)
    raw = path.read_bytes()
    # The ordinary gate parses successful logs. Reuse the same parser on failures
    # so a crash or a missing test run cannot be charged as an assertion failure.
    if code:
        _, log, _ = integrations.test_log_unittest(config, str(path), code)
    else:
        log = row["test_log"]
    stats = log["result"]
    _require(stats["format"] == "unittest" and stats["exit_code"] == code
             and stats["test_status"] == ("failed" if code else "passed"))
    text = raw.decode("utf-8")
    cases = _CASE.findall(text)
    names = [identifier for identifier, _ in cases]
    counts = stats["counts"]
    _require(names and len(names) == len(set(names)) == stats["tests"])
    if code:
        _require(set(counts) == {"failures"} and counts["failures"] > 0
                 and len(re.findall("^FAIL: ", text, re.M)) == counts["failures"])
    else:
        _require(not counts and all(outcome == "ok" for _, outcome in cases))
    return dict(suite=name, image=image, command_sha256=hashlib.sha256(command.encode()).hexdigest(),
                log_sha256=hashlib.sha256(raw).hexdigest(), tests=len(names), test_ids=names,
                skipped=0, failures=counts.get("failures", 0), exit_code=code)


def capture(config, run, ctx, preflight):
    """Return None for plans without labelled tests. Reject partial collections."""
    plan = ctx.get("verification_plan") or {}
    merge = ctx.get("merge_candidate")
    if not merge:
        return None
    commands = plan.get("test_commands", [])
    selected = [(index, match[1]) for index, command in enumerate(commands)
                if (match := _LABEL.search(command))]
    if not selected:
        return None
    base, candidate = merge["base_sha"], merge["candidate_sha"]
    _require(plan["stage"] == "merge" and preflight["candidate_sha"] == run["current_sha"] == candidate
             and preflight["base_sha"] == run["base_sha"] == base and preflight["dirty"] is False
             and [row["command"] for row in preflight["results"]] == commands)
    suites = [_suite(config, name, preflight["results"][index]) for index, name in selected]
    _require(len({s["suite"] for s in suites}) == len(suites))
    return dict(base_sha=base, candidate_sha=candidate, head_sha=_head(run["repo_root"], base, candidate),
                policy_sha256=merge["policy_sha256"], plan_sha256=integrations.canonical_digest(plan),
                suites=suites)


def matches(config, run, ctx, *, cached=False):
    """Recheck saved logs on resume and before using a cached or fresh verdict."""
    try:
        saved = ctx.get("verification_preflight") or {}
        report = capture(config, run, ctx, saved)
        if report != saved.get("merge_tests"):
            return False
        if report and cached:
            checks = ctx["gate_summary"]["checks"]
            return checks["merge_tests"] == report and checks["verification"] == saved["results"]
        return True
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
        return False
