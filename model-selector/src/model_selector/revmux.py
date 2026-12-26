"""Offline-only Revmux configuration preview. Never invokes a provider or runner."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import time

from .core import InvalidInput, classify, route, strings, validate

POLICY_VERSION = "revmux-review-1"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
LENSES = {"bugs", "impl", "architecture", "quality", "docs", "tests", "comments", "adversarial"}
DEEP_LENSES = {"bugs", "impl", "architecture", "adversarial"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
UPSTREAM_STOPS = {"needs_review", "needs_clarification", "needs_decision", "unavailable", "error", "timeout"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode("utf-8", "surrogateescape")).hexdigest()


def require(condition):
    if not condition:
        raise InvalidInput("invalid_revmux_contract")


def review_slots(review):
    require(isinstance(review, dict))
    require(set(review) <= {"schema_version", "review_id", "revision", "preference",
                            "blocked_quota_groups", "finders", "synthesis", "verify"})
    require(type(review.get("schema_version")) is int and review["schema_version"] == 1)
    require(isinstance(review.get("review_id"), str) and NAME.fullmatch(review["review_id"]))
    require(isinstance(review.get("revision"), str) and bool(review["revision"].strip())
            and "\x00" not in review["revision"])
    require(review.get("preference", "balanced") in ("balanced", "quality", "economy"))
    strings(review.get("blocked_quota_groups", []), "blocked_quota_groups")
    finders = review.get("finders")
    require(isinstance(finders, list) and 1 <= len(finders) <= 16)
    names, slots = set(), []
    for item in finders:
        require(isinstance(item, dict))
        name = item.get("name")
        require(isinstance(name, str) and NAME.fullmatch(name) and name not in names)
        names.add(name)
        lenses = strings(item.get("lenses"), "lenses")
        require(bool(lenses) and len(lenses) == len(set(lenses)) and set(lenses) <= LENSES)
        slots.append(("finder:" + name, "finder", item))
    for stage in ("synthesis", "verify"):
        require(isinstance(review.get(stage), dict))
        slots.append((stage, stage, review[stage]))
    for _, role, item in slots:
        allowed = {"goal", "acceptance", "requested_effort"}
        require(set(item) <= (allowed | {"name", "lenses"} if role == "finder" else allowed))
        require(isinstance(item.get("goal"), str) and bool(item["goal"].strip())
                and "\x00" not in item["goal"])
        strings(item.get("acceptance", []), "acceptance")
        require(item.get("requested_effort", "auto") in ("auto",) + EFFORTS)
    return slots


def selector_task(review, slot, role, item):
    """Roles/lenses enter the existing goal allowlist as well as local policy."""
    task = {
        "goal": f"Read-only review role: {role}; lenses: {', '.join(item.get('lenses', [])) or 'stage-wide'}.\n{item['goal']}",
        "acceptance": item.get("acceptance", []),
        "required_tools": ["repository", "shell"], "environment": "local",
        "preference": review.get("preference", "balanced"),
        "blocked_quota_groups": review.get("blocked_quota_groups", []),
    }
    identity = {"review_id": review["review_id"], "revision": review["revision"],
                "slot": slot, "item": item, "task": task, "policy": POLICY_VERSION}
    task["task_id"] = "revmux:" + digest(identity)
    return task


def compatible_catalog(catalog, inventory):
    record = inventory.get("executors", {}).get("codex", {})
    require(isinstance(record, dict))
    models = record.get("models", []) if record.get("status") == "observed" else []
    require(isinstance(models, list))
    supported = {}
    for model in models:
        require(isinstance(model, dict) and isinstance(model.get("model"), str))
        efforts = strings(model.get("efforts", []), "efforts")
        supported[model["model"]] = efforts
    accepted, excluded = [], []
    for p in catalog["profiles"]:
        reason = None
        if p["executor"] != "codex":
            reason = "unsupported_executor"
        elif not MODEL.fullmatch(p["model"]) or p["model"] not in supported:
            reason = "model_not_observed"
        elif p["effort"] not in EFFORTS or p["effort"] not in supported[p["model"]]:
            reason = "unsupported_effort"
        if reason:
            excluded.append({"profile_id": p["id"], "reason": reason})
        else:
            accepted.append(p)
    return {**catalog, "profiles": accepted}, excluded


def requirements(role, item, response):
    _, complexity, impact, _ = classify(response)
    lenses = set(item.get("lenses", []))
    deep = role == "verify" or (role == "finder" and bool(lenses & DEEP_LENSES))
    tail = max(complexity["probabilities"]["3"], impact["probabilities"]["3"])
    score = max(complexity["score"], impact["score"])
    # Provisional review policy, not an empirical model-performance claim.
    effort = "xhigh" if (deep and (score >= 2 or tail >= .2)) or (role == "synthesis" and (score >= 2.5 or tail >= .2)) else "high"
    return {"minimum_tier": 3 if deep else 2, "minimum_effort": effort,
            "requested_effort": item.get("requested_effort", "auto")}


def decide_slot(task, role, item, catalog, entry):
    if entry is None:
        return {"task_id": task["task_id"], "status": "needs_decision", "reason_codes": ["missing_fixture_decision"]}
    require(isinstance(entry, dict))
    if "status" in entry:
        require(set(entry) == {"status"} and entry["status"] in UPSTREAM_STOPS)
        return {"task_id": task["task_id"], "status": entry["status"], "reason_codes": ["upstream_" + entry["status"]]}
    require(set(entry) == {"response"} and isinstance(entry["response"], dict))
    response = entry["response"]
    result = route(task, catalog, response)
    if result["status"] != "assigned":
        return result
    floor = requirements(role, item, response)
    requested = floor["requested_effort"]
    if requested != "auto" and EFFORTS.index(requested) < EFFORTS.index(floor["minimum_effort"]):
        return {"task_id": task["task_id"], "status": "needs_review",
                "reason_codes": ["requested_effort_below_review_floor"], "review_requirements": floor}
    candidates = [p for p in catalog["profiles"]
                  if p["capability_tier"] >= floor["minimum_tier"]
                  and EFFORTS.index(p["effort"]) >= EFFORTS.index(floor["minimum_effort"])
                  and (requested == "auto" or p["effort"] == requested)]
    result = route(task, {**catalog, "profiles": candidates}, response)
    result["review_requirements"] = floor
    if result["status"] == "assigned":
        result["reason_codes"].append("review_role_lens_effort_floor")
    return result


def model_string(selection):
    require(selection["executor"] == "codex" and MODEL.fullmatch(selection["model"])
            and selection["effort"] in EFFORTS)
    return f"codex/{selection['model']}:{selection['effort']}"


def render_profile(review, slots, body, *, simulation=True):
    """JSON quoted scalars/lists are YAML-compatible; body bytes are preserved."""
    quote = lambda value: json.dumps(value, ensure_ascii=False)
    by_slot = {s["slot"]: s["routing"]["selection"] for s in slots}
    synthesis = model_string(by_slot["synthesis"])
    label = "SIMULATION ONLY: " if simulation else "SELECTOR CANDIDATE, NOT AUTHORIZED: "
    lines = ["---", "description: " + quote(label + review["review_id"]),
             "model: " + quote(synthesis), "agents:"]
    for item in review["finders"]:
        lines.extend(["  - name: " + quote(item["name"]),
                      "    lenses: " + quote(item["lenses"]),
                      "    model: " + quote(model_string(by_slot["finder:" + item["name"]]))])
    lines.extend(["stages:", "  synthesis: " + quote(synthesis),
                  "  verify: " + quote(model_string(by_slot["verify"])), "---"])
    return "\n".join(lines) + "\n" + body


def build_review(review, catalog, inventory, fixture, body, timeout_seconds=5, clock=time.monotonic):
    require(type(timeout_seconds) in (int, float) and math.isfinite(timeout_seconds) and 0 < timeout_seconds <= 60)
    deadline = clock() + timeout_seconds
    slots = review_slots(review)
    require(isinstance(body, str) and bool(body.strip()) and "\0" not in body)
    require(isinstance(inventory, dict))
    require(isinstance(fixture, dict) and set(fixture) == {"schema_version", "simulation", "review_sha256", "decisions"})
    require(type(fixture["schema_version"]) is int and fixture["schema_version"] == 1 and fixture["simulation"] is True)
    require(fixture["review_sha256"] == digest(review))
    decisions = fixture["decisions"]
    require(isinstance(decisions, dict) and set(decisions) <= {s[0] for s in slots})
    tasks = [(slot, role, item, selector_task(review, slot, role, item)) for slot, role, item in slots]
    for _, _, _, task in tasks:
        validate(task, catalog)
    compatible, excluded = compatible_catalog(catalog, inventory)
    result = {"schema_version": 1, "review_id": review["review_id"], "revision": review["revision"],
              "policy_version": POLICY_VERSION, "catalog_version": catalog.get("version", "unspecified"),
              "simulation": True, "decision_source": "fixture", "execution_authorized": False,
              "dispatch_authorized": False, "status": "blocked", "slots": [],
              "excluded_profiles": excluded, "input_sha256": digest(review),
              "catalog_sha256": digest(catalog), "inventory_sha256": digest(inventory),
              "decisions_sha256": digest(fixture), "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
              "required_runtime": {"codex_sandbox": "read-only", "max_parallel": 2, "verify_groups": 1}}
    for slot, role, item, task in tasks:
        if clock() >= deadline:
            routing = {"task_id": task["task_id"], "status": "timeout", "reason_codes": ["review_deadline_exceeded"]}
        else:
            routing = decide_slot(task, role, item, compatible, decisions.get(slot))
            if clock() >= deadline:
                routing = {"task_id": task["task_id"], "status": "timeout", "reason_codes": ["review_deadline_exceeded"]}
        routing.update(simulation=True, decision_source="fixture", execution_authorized=False)
        result["slots"].append({"slot": slot, "role": role, "lenses": item.get("lenses", []),
                                "selector_input": task, "routing": routing})
    blocked = [s["slot"] for s in result["slots"] if s["routing"]["status"] != "assigned"]
    if blocked:
        result.update(reason_codes=["review_configuration_incomplete"], blocked_slots=blocked)
    else:
        result["status"] = "fixture_review_only"
        result["reason_codes"] = ["offline_preview_only"]
        result["profile_preview"] = render_profile(review, result["slots"], body)
        result["profile_sha256"] = hashlib.sha256(result["profile_preview"].encode()).hexdigest()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("review", "catalog", "inventory", "decisions-file", "body-file"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--timeout-seconds", type=float, default=5)
    args = parser.parse_args()
    try:
        read = lambda path: json.loads(Path(path).read_bytes().decode("utf-8"))
        result = build_review(read(args.review), read(args.catalog), read(args.inventory),
                              read(args.decisions_file), Path(args.body_file).read_bytes().decode("utf-8"),
                              args.timeout_seconds)
    except (InvalidInput, ValueError, TypeError, KeyError, AttributeError, OSError):
        print(json.dumps({"status": "error", "reason_codes": ["invalid_revmux_input"],
                          "simulation": True, "execution_authorized": False, "dispatch_authorized": False}))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "fixture_review_only" else 2


if __name__ == "__main__":
    sys.exit(main())
