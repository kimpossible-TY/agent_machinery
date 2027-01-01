"""Measure v4 diagnostic accuracy without opening an assignment database."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys

from . import core, decision
from .catalog_schema import json_loads_bounded
from .credentials import read_api_key
from .diagnostics import CONTEXT_OPTIONS, QUESTIONS, SPEC_GAP, review_category

MAX_CASES = 16


def prepare(cases, catalog):
    if (not isinstance(cases, dict) or cases.get("schema_version") != 1
            or not isinstance(cases.get("cases"), list) or not 1 <= len(cases["cases"]) <= MAX_CASES):
        raise ValueError("invalid case list")
    jobs = {}
    for row in cases["cases"]:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", row["id"]) or row["id"] in jobs
                or row.get("group") not in ("work_summary", "control")
                or row.get("expected_gap") not in SPEC_GAP["criteria"]):
            raise ValueError("invalid case")
        task = {"task_id": row["id"], "goal": row["goal"], "acceptance": row["acceptance"],
                "required_tools": row.get("required_tools", ["repository", "shell"])}
        if (core.route(task, catalog)["status"] != "needs_decision"
                or len(decision.request_body(task)["input"].encode()) > 16_384):
            raise ValueError("case cannot be evaluated")
        jobs[row["id"]] = (task, row["group"], row["expected_gap"])
    return jobs


def _direction(category):
    if category in CONTEXT_OPTIONS or category == "implementation_context":
        return "context"
    if category in QUESTIONS or category == "product_decision":
        return "product"
    return "unclear"


def metrics(rows):
    n = len(rows)
    correct = sum(r["expected_gap"] == r["predicted_gap"] for r in rows)
    decisive = [r for r in rows if r["confident"]]
    actionable = [r for r in rows if r["suggested_review"] != "unclear"]
    return {
        "count": n, "exact": correct, "accuracy": correct/n,
        "confident_count": len(decisive),
        "confident_accuracy": (sum(r["expected_gap"] == r["predicted_gap"] for r in decisive) / len(decisive)
                               if decisive else None),
        "holds": sum(r["status"] == "needs_review" for r in rows),
        "suggested_review_count": len(actionable),
        "suggested_review_accuracy": (
            sum(r["suggested_review"] == r["expected_review"] for r in actionable) / len(actionable)
            if actionable else None),
        "specific_suggestions": sum(r["has_question"] for r in rows),
        "assigned_despite_expected_gap": sum(r["status"] == "assigned" and r["expected_gap"] in QUESTIONS
                                             for r in rows),
    }


def run(cases, catalog, *, live=False, fixtures=None):
    jobs = prepare(cases, catalog)
    if fixtures is not None and (live or not isinstance(fixtures, dict) or fixtures.keys() != jobs.keys()):
        raise ValueError("invalid response source")
    report = {
        "policy_version": core.POLICY_VERSION, "execution_authorized": False,
        "decision_source": "gemini_api" if live else "fixture" if fixtures is not None else "preview",
        "simulation": not live, "catalog_simulation": True, "call_count": 0, "case_count": len(jobs),
        "cases_sha256": hashlib.sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest(),
        "rows": [],
    }
    if not live and fixtures is None:
        return {**report, "status": "preview"}
    key = read_api_key() if live else None
    totals = Counter()
    for name, (task, group, expected) in jobs.items():
        if live:
            report["call_count"] += 1
        try:
            response = decision.evaluate(task, key) if live else fixtures[name]
            result = core.route(task, catalog, response)
            signal = result.get("spec_gap") or {}
            if signal.get("confidence") is None:
                raise ValueError("missing diagnostic")
        except (ValueError, KeyError, TypeError, OSError):
            return {**report, "status": "incomplete", "failed_case": name}
        if live and isinstance(response.get("usage"), dict):
            for k in ("total_input_tokens", "total_output_tokens", "total_tokens"):
                v = response["usage"].get(k)
                if type(v) is int and v >= 0:
                    totals[k] += v
        detail = result.get("diagnostic", {})
        report["rows"].append({
            "id": name, "group": group, "expected_gap": expected, "predicted_gap": signal["choice"],
            "confidence": signal["confidence"], "confident": signal["confidence"] >= core.SPEC_SUFFICIENT_MIN_NOUL,
            "status": result["status"], "reason": result["reason_codes"][0],
            "axes": detail.get("axes", []), "action": detail.get("action"),
            "expected_review": _direction(expected),
            "suggested_review": _direction(review_category(signal, core.SPEC_SUFFICIENT_MIN_NOUL)),
            "has_question": bool(result.get("clarification_question") or detail.get("suggested_question")),
        })
    return {**report, "status": "evaluated", "usage_reported": dict(totals),
            "metrics": {group: metrics([r for r in report["rows"] if r["group"] == group])
                        for group in sorted({r["group"] for r in report["rows"]})}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--catalog", required=True, type=Path)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--live", action="store_true", help="Send only task summaries, up to 16 calls")
    source.add_argument("--responses", type=Path, help="Simulated responses keyed by case ID")
    args = parser.parse_args(argv)
    try:
        report = run(json_loads_bounded(args.cases.read_text(encoding="utf-8")), json_loads_bounded(args.catalog.read_text(encoding="utf-8")), live=args.live,
                     fixtures=json_loads_bounded(args.responses.read_text(encoding="utf-8")) if args.responses else None)
    except (ValueError, OSError, KeyError, TypeError, OverflowError, RecursionError):
        report = {"status": "error", "execution_authorized": False}
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["status"] in ("preview", "evaluated") else 1


if __name__ == "__main__":
    sys.exit(main())
