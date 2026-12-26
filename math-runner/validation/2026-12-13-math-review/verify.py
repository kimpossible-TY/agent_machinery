"""Verify the saved measurements locally. No remote calls or manuscript writes."""
from collections import Counter
import json
import os
from pathlib import Path
import stat
import subprocess

HERE = Path(__file__).resolve().parent
RUNNER = HERE.parents[1]
SAMPLES = RUNNER / "examples/review"
SEED = ("--seed", "20261213")


def _resolve_cases():
    """Return ``(path, explicit)`` for the private calibration cases file.

    Unset, empty, or whitespace-only ``MATH_REVIEW_CASES`` counts as
    unset and falls back to the default sibling archive. An explicit
    value is anchored with ``os.path.abspath`` (relative to the current
    directory, before the calibration command runs with ``cwd=SAMPLES``)
    but never ``resolve()``d: dereferencing a symlink here would bypass
    the downstream ``O_NOFOLLOW`` regular-file guard, which must see
    (and reject) the symlink itself.
    """
    raw = os.environ.get("MATH_REVIEW_CASES")
    if raw is None or not raw.strip():
        default = HERE.parent / "2026-12-12-editorial-feedback/cases.json"
        return Path(os.path.abspath(default)), False
    return Path(os.path.abspath(raw.strip())), True


def _is_usable_explicit_cases(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except (OSError, ValueError):
        return False


def check(condition, message):
    if not condition:
        raise ValueError(message)


def command(name, *args):
    env = dict(os.environ, GEMINI_API_KEY="", GOOGLE_API_KEY="", PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [RUNNER / "bin/math-runner", "review", *args, "--json", "--no-cache"],
        cwd=SAMPLES, env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=60, check=False,
    )
    check(result.returncode == 0, f"Offline {name} failed. Check the installed math-agent-linter version.")
    data = json.loads(result.stdout)
    check(data["call_count"] == 0 and data["simulation"], f"Unexpected evaluation mode for {name}")
    return data


def verify():
    cases, cases_explicit = _resolve_cases()
    if cases_explicit and not _is_usable_explicit_cases(cases):
        # Fail closed: an explicitly supplied cases path must exist as a
        # non-symlink regular file. Only the unset default may fall back
        # to the recorded unavailable_inputs entry below.
        raise ValueError(
            f"MATH_REVIEW_CASES must be an existing non-symlink regular file: {cases}")
    commands = {
        "impact": ("impact", "--repo-root", "book"),
        "division": ("compare", "division.typ", "division.typ", "--before-lines", "1:1", "--lines", "3:3",
                     "--check", "regression", *SEED),
        "omission": ("compare", "pairing.typ", "omission.typ", "--check", "regression", *SEED),
        "compare": ("compare", "pairing.typ", "induction.typ", *SEED),
        "reader": ("read", "reader.typ", "--lines", "5:5"),
        "motivated": ("read", "motivated.typ", "--lines", "5:5"),
        "calibration": ("calibrate-style", "--cases", cases, *SEED),
        "contradiction": ("impact", "--repo-root", "changed", "--baseline", "book/rules/math-wiki.json"),
        "prior": ("read", "reader.typ", "--prior", "prior.typ", "--check", "prerequisites", "--lines", "5:5"),
    }
    reports, matched, replayed, skipped = {}, [], [], []
    for name, args in commands.items():
        path = HERE / "reports" / (name + ".json")
        report = reports[name] = json.loads(path.read_bytes())
        check(report["status"] == "evaluated" and report["decision_source"] == "gemini_api"
              and report["call_count"] == report["request_count"] and not report["cache_hits"]
              and report["advisory_only"] and not report["simulation"] and "requests" not in report,
              f"Inconsistent historical run metadata for {name}")
        if name == "calibration" and not cases_explicit and not os.path.isfile(cases):
            skipped.append(name)
            continue
        preview = command(name, *args, "--preview-model", report["model"])
        check(preview["status"] == "preview" and all(
            preview[k] == report[k] for k in ("request_sha256", "request_count", "question_count", "model")),
            f"Review inputs changed for {name}")
        matched.append(name)
        if "answers" in report:
            replay = command(name, *args, "--decision-file", path)
            check(replay["decision_source"] == "fixture" and replay["status"] == "evaluated"
                  and all(replay.get(k) == report.get(k) for k in ("changes", "passages")),
                  f"Offline replay mismatch for {name}")
            replayed.append(name)

    calls = sum(item["call_count"] for item in reports.values())
    questions = sum(item["question_count"] for item in reports.values())
    tokens = sum(item["usage_reported"]["total_tokens"] for item in reports.values())
    check((calls, questions, tokens) == (20, 46, 15284), "Unexpected totals")
    cal = reports["calibration"]
    decisions = Counter()
    for row in cal["pairs"]:
        sides = row["orientations"]
        check({v["a_is"] for v in sides} == {"original", "revised"}, "Missing order reversal")
        outcomes = []
        for v in sides:
            other = "original" if v["a_is"] == "revised" else "revised"
            choice = {"a": v["a_is"], "b": other}.get(v["raw_choice"], v["raw_choice"])
            check(choice == v["mapped"], "Incorrect mapping of a blind vote")
            outcomes.append(choice)
        result = ("order_sensitive" if outcomes[0] != outcomes[1] else
                  "uncertain" if min(v["confidence"] for v in sides) < cal["min_confidence"] else outcomes[0])
        check(result == row["choice"], "Incorrect pair consensus")
        decisions[result] += 1
    check(decisions == cal["metrics"]["choices"] == {"revised": 2, "uncertain": 4, "order_sensitive": 3},
          "Incorrect calibration summary")
    check(replayed == ["contradiction", "prior"], "Missing saved probability distributions")
    return {"api_calls_now": 0, "matched_previews": matched, "replayed": replayed,
            "unavailable_inputs": skipped, "historical_calls": calls, "historical_questions": questions,
            "reported_tokens": tokens, "style_outcomes": dict(decisions)}


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
