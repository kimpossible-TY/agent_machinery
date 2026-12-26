"""Opt-in Selector decision path for Revmux; generates candidates, never executes."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
import time

from .core import InvalidInput, eligible, route, validate
from .credentials import read_api_key
from .decision import evaluate
from .revmux import (DEEP_LENSES, EFFORTS, POLICY_VERSION, compatible_catalog,
                     decide_slot, digest, render_profile, require, review_slots, selector_task)


def utc_now():
    return datetime.now(timezone.utc)


def timestamp(value):
    require(isinstance(value, str))
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0)
    return parsed


def verified_catalog(catalog, inventory, readiness, now):
    """Check caller-supplied readiness assertions, never discover auth or promote availability."""
    require(isinstance(readiness, dict) and set(readiness) == {
        "schema_version", "simulation", "catalog_sha256", "inventory_sha256",
        "checked_at", "expires_at", "profiles"})
    require(type(readiness["schema_version"]) is int and readiness["schema_version"] == 1)
    require(type(readiness["simulation"]) is bool)
    require(readiness["catalog_sha256"] == digest(catalog) and readiness["inventory_sha256"] == digest(inventory))
    checked, expires = timestamp(readiness["checked_at"]), timestamp(readiness["expires_at"])
    require(0 < (expires - checked).total_seconds() <= 3600)
    require(isinstance(readiness["profiles"], list))
    evidence = {}
    for item in readiness["profiles"]:
        require(isinstance(item, dict) and set(item) == {"profile_id", "profile_sha256", "checks", "evidence_id"})
        require(isinstance(item["profile_id"], str) and item["profile_id"] not in evidence)
        require(isinstance(item["profile_sha256"], str))
        require(isinstance(item["evidence_id"], str) and bool(item["evidence_id"].strip())
                and "\x00" not in item["evidence_id"])
        checks = item["checks"]
        require(isinstance(checks, dict) and set(checks) == {"authentication", "quota", "repository", "shell"})
        require(all(type(v) is bool for v in checks.values()))
        evidence[item["profile_id"]] = item
    require(isinstance(now, datetime) and now.tzinfo is not None)
    supported, excluded = compatible_catalog(catalog, inventory)
    accepted = []
    for profile in supported["profiles"]:
        item = evidence.get(profile["id"])
        reason = None
        if not checked <= now < expires:
            reason = "readiness_not_current"
        elif profile["availability"] != "available":
            reason = "profile_not_available"
        elif item is None or item["profile_sha256"] != digest(profile):
            reason = "profile_readiness_not_bound"
        elif not all(item["checks"].values()):
            reason = "profile_readiness_unverified"
        if reason:
            excluded.append({"profile_id": profile["id"], "reason": reason})
        else:
            accepted.append(profile)
    return {**supported, "profiles": accepted}, excluded


def stopped(task, status, reason):
    return {"task_id": task["task_id"], "status": status, "reason_codes": [reason],
            "execution_authorized": False}


def error_result(task, error):
    # Safe, bounded taxonomy: no upstream messages, responses or key values are echoed.
    if isinstance(error, TimeoutError) or str(error) == "decision_timeout":
        return stopped(task, "timeout", "selector_timeout")
    code = {"decision_http_429": "selector_rate_limited",
            "decision_http_401": "selector_authentication_failed",
            "decision_http_403": "selector_authentication_failed",
            "decision_network_failure": "selector_network_failure"}.get(str(error), "selector_response_or_transport_failure")
    return stopped(task, "error", code)


def build_selector_review(review, catalog, inventory, readiness, body, *, live=False,
                          timeout_seconds=30, provider=None, key_loader=None,
                          clock=time.monotonic, now=None):
    """Reuse actual Decisions REST and routing; injected dependencies are always simulation.

    Both dependencies must be injected together for tests. No mock transport is
    exposed as a CLI flag and no injected result can become an execution candidate.
    """
    require(type(live) is bool)
    require(type(timeout_seconds) in (int, float) and math.isfinite(timeout_seconds) and 0 < timeout_seconds <= 60)
    require((provider is None) == (key_loader is None))
    injected = provider is not None
    now = now or utc_now
    deadline = clock() + timeout_seconds
    require(isinstance(body, str) and bool(body.strip()) and "\0" not in body)
    slots = review_slots(review)
    tasks = [(slot, role, item, selector_task(review, slot, role, item)) for slot, role, item in slots]
    for _, _, _, task in tasks:
        validate(task, catalog)
    require(type(catalog.get("simulation", False)) is bool)
    compatible, excluded = verified_catalog(catalog, inventory, readiness, now())
    simulation = injected or readiness["simulation"] or catalog.get("simulation", False) is True
    source = "injected_selector_transport" if injected else "gemini_api"
    result = {"schema_version": 1, "review_id": review["review_id"], "revision": review["revision"],
              "policy_version": POLICY_VERSION, "catalog_version": catalog.get("version", "unspecified"),
              "decision_source": "selector", "transport": source, "simulation": simulation,
              "execution_candidate": False, "execution_authorized": False, "dispatch_authorized": False,
              "status": "blocked", "slots": [], "excluded_profiles": excluded,
              "input_sha256": digest(review), "catalog_sha256": digest(catalog),
              "inventory_sha256": digest(inventory), "readiness_sha256": digest(readiness),
              "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
              "required_runtime": {"codex_sandbox": "read-only", "max_parallel": 2, "verify_groups": 1}}
    for slot, role, item, task in tasks:
        preflight = route(task, compatible)
        if preflight["status"] == "needs_decision":
            deep = role == "verify" or (role == "finder" and bool(set(item.get("lenses", [])) & DEEP_LENSES))
            minimum_tier = 3 if deep else 2
            requested = item.get("requested_effort", "auto")
            candidates = [p for p in eligible(task, compatible) if p["capability_tier"] >= minimum_tier
                          and EFFORTS.index(p["effort"]) >= EFFORTS.index("high")
                          and (requested == "auto" or p["effort"] == requested)]
            if not candidates:
                preflight = stopped(task, "unavailable", "review_base_requirements_unavailable")
        result["slots"].append({"slot": slot, "role": role, "lenses": item.get("lenses", []),
                                "selector_input": task, "routing": preflight})

    def finish(reason):
        result["reason_codes"] = [reason]
        result["blocked_slots"] = [s["slot"] for s in result["slots"] if s["routing"]["status"] != "assigned"]
        for s in result["slots"]:
            s["routing"].update(simulation=simulation, decision_source=source, execution_authorized=False)
        return result

    if any(s["routing"]["status"] != "needs_decision" for s in result["slots"]):
        return finish("selector_preflight_blocked")
    if not live:
        return finish("live_opt_in_required")
    if simulation and not injected:
        return finish("simulation_input_not_eligible_for_live")
    if clock() >= deadline:
        return finish("selector_deadline_exceeded")
    if not injected:
        provider, key_loader = evaluate, read_api_key
    try:
        key = key_loader()
    except (ValueError, OSError):
        for s in result["slots"]:
            s["routing"] = stopped(s["selector_input"], "error", "selector_key_unavailable")
        return finish("selector_key_unavailable")
    responses = []
    for index, (slot, role, item, task) in enumerate(tasks):
        remaining = deadline - clock()
        if remaining <= 0:
            result["slots"][index]["routing"] = stopped(task, "timeout", "selector_deadline_exceeded")
            return finish("selector_configuration_incomplete")
        try:
            response = provider(task, key, timeout=remaining)
            require(isinstance(response, dict))
            routing = decide_slot(task, role, item, compatible, {"response": response})
            responses.append(digest(response))
            if isinstance(response.get("usage"), dict):
                routing["decision_usage"] = {k: v for k, v in response["usage"].items()
                    if k in ("total_input_tokens", "total_output_tokens", "total_tokens") and type(v) is int and v >= 0}
        except (ValueError, OSError, TypeError, KeyError) as error:
            routing = error_result(task, error)
        if clock() >= deadline:
            routing = stopped(task, "timeout", "selector_deadline_exceeded")
        result["slots"][index]["routing"] = routing
        if routing["status"] != "assigned":
            return finish("selector_configuration_incomplete")
    # Evidence can expire during evaluation. Recheck before exposing a whole-review candidate.
    current, _ = verified_catalog(catalog, inventory, readiness, now())
    current_ids = {p["id"] for p in current["profiles"]}
    for s in result["slots"]:
        if s["routing"]["selection"]["id"] not in current_ids:
            s["routing"] = stopped(s["selector_input"], "unavailable", "readiness_expired_during_evaluation")
    if any(s["routing"]["status"] != "assigned" for s in result["slots"]):
        return finish("selector_configuration_incomplete")
    result["status"] = "selector_review_simulation" if simulation else "selector_review_candidate"
    result["execution_candidate"] = not simulation
    result["responses_sha256"] = digest(responses)
    finish("mock_transport_only" if simulation else "verified_selector_candidate_requires_pm_dispatch")
    result["profile_preview"] = render_profile(review, result["slots"], body, simulation=simulation)
    result["profile_sha256"] = hashlib.sha256(result["profile_preview"].encode()).hexdigest()
    return result


def main(argv=None, *, provider=None, key_loader=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decision-source", choices=["selector"], required=True)
    for flag in ("review", "catalog", "inventory", "readiness", "body-file"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--live", action="store_true", help="Explicit opt-in to existing Google Decisions evaluation")
    parser.add_argument("--timeout-seconds", type=float, default=30)
    args = parser.parse_args(argv)
    try:
        read = lambda path: json.loads(Path(path).read_bytes().decode("utf-8"))
        result = build_selector_review(read(args.review), read(args.catalog), read(args.inventory),
            read(args.readiness), Path(args.body_file).read_bytes().decode("utf-8"), live=args.live,
            timeout_seconds=args.timeout_seconds, provider=provider, key_loader=key_loader)
    except (InvalidInput, ValueError, TypeError, KeyError, AttributeError, OSError):
        print(json.dumps({"status": "error", "reason_codes": ["invalid_selector_review_input"],
                          "execution_candidate": False, "execution_authorized": False, "dispatch_authorized": False}))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] in ("selector_review_simulation", "selector_review_candidate") else 2


if __name__ == "__main__":
    sys.exit(main())
