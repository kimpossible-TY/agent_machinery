"""Advisory comparison of a separately supplied request with a validated acceptance plan."""
from collections import Counter
import hashlib
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from . import integrations, semantic

PLAN = {
    "covered": "Required checks exercise every requested behavior and assert observable outcomes.",
    "partial": "At least one part is tested but a condition, path or observable outcome is omitted.",
    "missing": "No required case exercises the requested behavior.",
    "contradicted": "A required check expects behavior incompatible with the request.",
    "unclear": "The request or check is too ambiguous to judge.",
}
OBSERVED = {
    "supported": "The actual observations explicitly describe every requested outcome after the relevant steps.",
    "partial": "Only some requested outcomes are described as observed.",
    "not_shown": "No observation describes the outcome. A generic success statement is insufficient.",
    "contradicted": "An observation contradicts the request.",
    "unclear": "The available observations are ambiguous.",
}


def _requirements(path, raw):
    if path.suffix.lower() == ".json":
        parsed = semantic.load_json(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("requirements"), list):
            raise ValueError("expected requirements list")
        rows = parsed["requirements"]
    else:
        rows = [{"id": f"L{i}", "text": line.strip()}
                for i, line in enumerate(raw.decode("utf-8").splitlines(), 1) if line.strip()]
    if not 1 <= len(rows) <= 40:
        raise ValueError("provide 1 to 40 requirements per review")
    ids, texts = [], {}
    for index, row in enumerate(rows):
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not re.fullmatch(r"[\w.-]{1,80}", row["id"]) or row["id"] in ids
                or not isinstance(row.get("text"), str) or not 1 <= len(row["text"].strip()) <= 4096):
            raise ValueError("expected unique requirement IDs and nonempty text")
        ids.append(row["id"])
        texts[f"r{index}"] = row["text"].strip()
    return ids, texts


def _questions(count, cases, with_results):
    questions = {}
    choices = {k: f"The required case {k} provides the strongest direct check." for k in cases}
    choices["none"] = "No directly relevant case."
    for i in range(count):
        questions[f"plan_{i}"] = semantic.question(
            f"Compare requirement r{i} with the required cases as a whole. Check every clause, "
            "including recovery and cross-device behavior. A visual check cannot prove interaction. "
            "Use steps and expected results only. Ignore observations.", PLAN)
        questions[f"case_{i}"] = semantic.question(
            f"Which case most directly exercises requirement r{i}? Ignore observations.", choices)
        if with_results:
            questions[f"observed_{i}"] = semantic.question(
                f"Compare requirement r{i} to what was actually reported under observed. "
                "Use steps for context only. Expected results are not observations.", OBSERVED)
    return questions


def _checks(config, plan, results):
    # Pass the identical in-memory snapshots to the existing checker. Do not
    # reopen a potentially changed source after checking it.
    with TemporaryDirectory(prefix="omb-coverage-") as tmp:
        plan_path = Path(tmp) / "plan.json"
        plan_path.write_bytes(plan)
        results_path = None
        if results is not None:
            results_path = Path(tmp) / "results.json"
            results_path.write_bytes(results)
        try:
            rc, out, _ = integrations.acceptance_check(config, str(plan_path),
                                                       str(results_path) if results_path else None)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("acceptance-check unavailable") from exc
    checked = out.get("result") if isinstance(out, dict) else None
    if (rc or not isinstance(checked, dict) or out.get("status") != "ok"
            or out.get("command") != "acceptance-check" or checked.get("issues") != []
            or checked.get("phase") not in (("reported_results",) if results is not None else ("design", "bound"))
            or "revision" not in checked or "artifact_id" not in checked
            or checked.get("product_verified") is not False or checked.get("evidence_verified") is not False
            or checked.get("execution_authorized") is not False):
        raise ValueError("acceptance-check failed. Inspect the original plan and results with omb-common")
    return checked


def assess_coverage(config, requirements, plan, results=None, *, live=False, decision_file=None):
    request_raw = semantic.read_file(requirements)
    ids, texts = _requirements(requirements, request_raw)
    plan_raw = semantic.read_file(plan)
    results_raw = semantic.read_file(results) if results is not None else None
    checked = _checks(config, plan_raw, results_raw)
    document = semantic.load_json(plan_raw)
    if (not isinstance(document, dict)
            or any(checked.get(k) != document.get(k) for k in ("project_id", "plan_id", "task_id",
                                                                "revision", "artifact_id"))
            or (results_raw is None and checked["phase"] != document.get("stage", "bound"))):
        raise ValueError("acceptance-check identity mismatch")
    observed = {}
    if results_raw is not None:
        observed = {case["id"]: case["observed"] for case in semantic.load_json(results_raw)["cases"]
                    if case["status"] == "passed"}
    cases, local_ids = {}, {}
    for case in document["cases"]:
        if not case.get("required", True):
            continue
        alias = f"c{len(cases)}"
        local_ids[alias] = case["id"]
        cases[alias] = {key: case[key] for key in ("mode", "preconditions", "steps", "expected")}
        if results_raw is not None:
            cases[alias]["observed"] = observed[case["id"]]
    if not 1 <= len(cases) <= 100:
        raise ValueError("provide a plan with 1 to 100 required cases per review")
    hashes = {key: hashlib.sha256(raw).hexdigest() for key, raw in
              (("requirements", request_raw), ("plan", plan_raw), ("results", results_raw)) if raw is not None}
    meta, answers = semantic.assess(
        config, {"requirements": texts, "required_cases": cases},
        _questions(len(ids), cases, results_raw is not None), binding=hashes,
        live=live, decision_file=decision_file,
    )
    rows = []
    for i, rid in enumerate(ids):
        row = {"requirement_id": rid}
        if answers:
            plan_answer = answers[f"plan_{i}"]
            match = answers[f"case_{i}"]
            cid = local_ids.get(match["choice"])
            coverage = plan_answer["choice"]
            if (coverage == "covered" and not cid) or (coverage == "missing" and cid):
                coverage = "uncertain"
            row.update(coverage=coverage, coverage_confidence=plan_answer["confidence"],
                       candidate_case_id=cid, match_confidence=match["confidence"])
            if results_raw is not None:
                evidence = answers[f"observed_{i}"]
                row.update(observation=evidence["choice"], observation_confidence=evidence["confidence"])
            row["review_recommended"] = coverage != "covered" or row.get("observation", "supported") != "supported"
        else:
            row.update(coverage="not_evaluated", review_recommended=True)
        rows.append(row)
    return {
        **meta, "phase": checked["phase"], "input_sha256": hashes, "cases": local_ids,
        "revision": checked["revision"], "artifact_id": checked["artifact_id"],
        "requirements": rows, "coverage_counts": dict(Counter(r["coverage"] for r in rows)),
        "review_recommended": [row["requirement_id"] for row in rows if row["review_recommended"]],
    }
