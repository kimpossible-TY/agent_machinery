"""Bind opt-in verbose unittest logs to one immutable merge plan."""
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess

from . import integrations, repo_profile, store


_LABEL = re.compile(r"(?:^| )--label omb-runner\.unittest=([a-z0-9_-]+)(?= |$)")
_IMAGE = re.compile(r"(?:^| )([^ ]+@sha256:[0-9a-f]{64})(?= |$)")
_ID = r"(?P<method>test\w*) \((?P<identifier>(?:\w+\.)+(?P=method))\)"
_CASE = re.compile(_ID + r"(?:\n[^\n]+)? \.\.\. (?P<outcome>ok|FAIL)")
_FAILURE = re.compile(r"FAIL: " + _ID)
_LIMIT = 4 * 1024 * 1024
_INVALID = (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError)


def labelled(command):
    return _LABEL.search(command) is not None


def assessment_rules(actions, matches, base, merge_tree):
    """Before assess exists, list/status changes need only the experiment suite.

    For actual reviews inspect Git objects on both sides. Never extend the
    reported diff or consult whichever checkout happens to be active.
    """
    def named(rule, name):
        return any((match := _LABEL.search(command)) and match[1] == name
                   for command in rule.get("test_commands", ()))

    if not merge_tree or not any(named(r, "experiments") for r in matches):
        return matches
    rules = actions.get("rules", ())
    extra = [r for r in rules if r not in matches and named(r, "assessment")]
    if not extra:
        return matches
    repo, candidate = merge_tree
    for revision in (base, candidate):
        if not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{40}", revision):
            raise ValueError("missing assessment tree")
        try:
            item = subprocess.run(
                ["git", "--no-replace-objects", "-C", repo, "ls-tree", "-z", revision, "--",
                 "runner/src/omb_runner/experiments/assessment.py"],
                capture_output=True, check=True, timeout=15, env=repo_profile.clean_git_env(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("unreadable assessment tree") from exc
        if item.stdout:
            return [r for r in rules if r in matches or r in extra]
    return matches


def _cases(raw, tests, failures):
    # unittest.TextTestResult.getDescription prints an optional first docstring
    # line before the result. Do not mistake an unfinished header for a case.
    lines = raw.decode("utf-8").splitlines()
    names, failed, summaries = [], [], []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.startswith("FAIL: "):
            summary = _FAILURE.fullmatch(line)
            _require(summary)
            summaries.append(summary["identifier"])
        elif line.startswith("test") or line.lstrip().startswith(("test", "FAIL:", "ERROR:")):
            match = _CASE.fullmatch(line)
            if not match and re.fullmatch(_ID, line) and index < len(lines):
                _require(not re.match(r"\s*test\w* \(", lines[index]))
                match = _CASE.fullmatch(line + "\n" + lines[index])
                index += 1
            _require(match)
            names.append(match["identifier"])
            if match["outcome"] == "FAIL":
                failed.append(match["identifier"])
    _require(names and len(names) == len(set(names)) == tests
             and len(failed) == failures and sorted(summaries) == sorted(failed))
    return names


def _raw(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_size <= _LIMIT and info.st_nlink == 1)
        raw = stream.read(_LIMIT + 1)
        _require(len(raw) == info.st_size)
        return raw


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


def _suite(config, name, row, *, allow_unstarted=False):
    command, code = row["command"], row["exit_code"]
    image, = _IMAGE.findall(command)
    path = Path(row["log_path"])
    _require(row["timed_out"] is False and type(code) is int)
    raw = _raw(path)
    details = dict(suite=name, image=image, command_sha256=hashlib.sha256(command.encode()).hexdigest(),
                   log_sha256=hashlib.sha256(raw).hexdigest(), exit_code=code)
    _require(row.get("log_sha256", details["log_sha256"]) == details["log_sha256"]
             and row.get("spot", {}).get("log_sha256", details["log_sha256"]) == details["log_sha256"])
    if allow_unstarted and code and not re.search(
            rb"(?im)^\s*(?:test\w* \(|Ran \d+ tests?|FAIL|ERROR:|OK\b|Traceback|[.EFs]+$)", raw):
        return dict(details, unstarted=True)
    _require(code in (0, 1))
    rc, log, _ = integrations.test_log_unittest(config, str(path), code)
    _require(rc == code and log["status"] == ("check_failed" if code else "ok") and raw == _raw(path))
    stats = log["result"]
    _require(stats["format"] == "unittest" and stats["exit_code"] == code
             and stats["test_status"] == ("failed" if code else "passed"))
    counts = stats["counts"]
    if code:
        _require(set(counts) == {"failures"} and counts["failures"] > 0)
    else:
        _require(not counts and row["test_log"]["status"] == "ok"
                 and integrations.canonical_digest(row["test_log"]["result"]) == integrations.canonical_digest(stats))
    failures = counts.get("failures", 0)
    summary = f"FAILED (failures={failures})" if failures else "OK"
    _require(raw.decode("utf-8").rstrip().splitlines()[-1] == summary)
    names = _cases(raw, stats["tests"], failures)
    return dict(details, tests=len(names), test_ids=names, skipped=0, failures=failures)


def capture(config, run, ctx, preflight, *, allow_unstarted=False):
    """Return None for plans without labelled tests. Reject partial collections."""
    plan = ctx.get("verification_plan") or {}
    merge = ctx.get("merge_candidate")
    if not merge:
        return None
    commands = list(dict.fromkeys([*(ctx.get("task_snapshot") or {}).get("verification", []),
                                   *plan.get("test_commands", [])]))
    selected = [(index, match[1]) for index, command in enumerate(commands)
                if (match := _LABEL.search(command))]
    if not selected:
        return None
    base, candidate = merge["base_sha"], merge["candidate_sha"]
    _require(plan["stage"] == "merge" and preflight["candidate_sha"] == run["current_sha"] == candidate
             and preflight["base_sha"] == run["base_sha"] == base and preflight["dirty"] is False
             and [row["command"] for row in preflight["results"]] == commands)
    if run.get("run_id"):
        root = config.state_dir.resolve()
        owner = run["run_id"]
        if ctx.get("delivery_generation") and ctx.get("trusted_result"):
            review = ctx["trusted_review_id"]
            _require(re.fullmatch("[0-9a-f]{32}", review))
            root = root / "deliver" / owner / "reviews" / review
            owner = ctx["trusted_result"]["run_id"]
        _require(owner and owner not in (".", "..") and Path(owner).name == owner)
        directory = root / "runs" / owner / "logs"
        _require(directory.resolve() == directory)
        for index, _ in selected:
            path = Path(preflight["results"][index]["log_path"])
            _require(path.parent == directory and re.fullmatch(rf"policy-preflight-[1-9]\d*-{index}\.log", path.name))
    suites = [_suite(config, name, preflight["results"][index], allow_unstarted=allow_unstarted)
              for index, name in selected]
    _require(len({s["suite"] for s in suites}) == len(suites))
    return dict(base_sha=base, candidate_sha=candidate, head_sha=_head(run["repo_root"], base, candidate),
                policy_sha256=merge["policy_sha256"], plan_sha256=integrations.canonical_digest(plan),
                suites=suites)


def matches(config, run, ctx, *, cached=False):
    """Recheck saved logs on resume and before using a cached or fresh verdict."""
    try:
        saved = ctx.get("verification_preflight") or {}
        report = capture(config, run, ctx, saved)
        if integrations.canonical_digest(report) != integrations.canonical_digest(saved.get("merge_tests")):
            return False
        if report and cached:
            checks = ctx["gate_summary"]["checks"]
            return integrations.canonical_digest([checks["merge_tests"], checks["verification"]]) == (
                integrations.canonical_digest([report, saved["results"]]))
        return True
    except _INVALID:
        return False

def retryable_start(conn, config, previous, current):
    """Only an original, unaltered attempt with no test verdict can be retried."""
    try:
        ctx = previous["context"]
        proof = ctx["verification_preflight"]
        if (previous["state"] != "BLOCKED" or ctx.get("gate_summary") is not None
                or ctx.get("verification_results") or ctx.get("verifier_substeps")
                or ctx.get("verification_plan") != current["verification_plan"]
                or ctx.get("merge_settings_id") != current["merge_settings_id"]
                or ctx.get("catalog_sha256") != current.get("catalog_sha256")):
            return False
        events = store.list_transition_events(conn, previous["run_id"])
        attempts = store.list_step_attempts(conn, previous["run_id"])
        last = events[-1]
        attempt = attempts[-1]
        if (last["reason"] != "incomplete_merge_test_evidence" or last["to_state"] != "BLOCKED"
                or last["attempt_id"] != attempt["id"] or attempt["step_name"] != "verify:preflight"
                or attempt["status"] != "blocked" or attempt["attempt"] != 1
                or integrations.canonical_digest(attempt["result"]) != integrations.canonical_digest(proof)):
            return False
        report = capture(config, previous, ctx, proof, allow_unstarted=True)
        if not report or report != proof.get("incomplete_merge_tests") or "merge_tests" in proof:
            return False
        missing = {s["suite"] for s in report["suites"] if s.get("unstarted")}
        expected = [dict(gate="verification", reason="verification_command_failed", **row)
                    for row in proof["results"] if (label := _LABEL.search(row["command"])) and label[1] in missing]
        return bool(missing and proof["failures"] == expected)
    except _INVALID:
        return False
