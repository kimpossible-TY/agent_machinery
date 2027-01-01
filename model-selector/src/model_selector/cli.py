import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from . import floors
from .catalog_schema import (
    ESCAPED_STORAGE_PREFIX, dispatch_order, escape_id_text, is_valid_identifier,
    json_digest, json_loads_bounded, json_text, math_retry_pool, paths_conflict,
    reject_symlink_loops_in_family, reject_symlink_path, safe_resolve_path,
    validate_catalog,
)
from .readiness_schema import with_cooldowns as _with_cooldowns
from .core import public_profile, sort_candidates, InvalidInput, eligible, route, strings, task_intent, validate, verifier_candidates
from .credentials import read_api_key
from .decision import evaluate
from .opengateway import collect_tracked_model_ids, is_cache_fresh, load_pricing_cache, load_or_refresh_pricing, ranking_summary
from .readiness import _require_nonneg_int, _require_nonempty_str, load_readiness, resolve_catalog, update_readiness, write_json_atomic
from .review_queue import checksum, review_queue, valid_assignment

_FALSY = frozenset({"0", "false", "no", "off"})


def _sample_now(now):
    """Single validated clock sample for a command or function call."""
    return _require_nonneg_int(int(time.time()) if now is None else now, "now")


def _pricing_cache_path(pricing_cache_arg=None, readiness_path=None, fallback=None):
    if pricing_cache_arg:
        return Path(pricing_cache_arg)
    if readiness_path:
        return Path(readiness_path).parent / "opengateway_pricing.local.json"
    return fallback


def _validate_assessment_routing_intent(assessment):
    # Omitted/None falls back to the task intent; any other value must be
    # a valid identifier. A malformed truthy value must not silently
    # bypass the math outage/fallback guards, and a falsy malformed
    # value must fail closed instead of looking like "no intent".
    if "routing_intent" in assessment and assessment["routing_intent"] is not None \
            and not is_valid_identifier(assessment["routing_intent"]):
        raise InvalidInput("assessment routing_intent must be a nonempty string")


def _validate_minimum_tier(assessment):
    if "minimum_tier" in assessment:
        minimum = assessment["minimum_tier"]
        # type() excludes bool (False == 0 would authorise low tiers);
        # non-int/negative must fail closed as InvalidInput, not TypeError.
        if type(minimum) is not int or minimum < 0:
            raise InvalidInput("assessment minimum_tier must be a nonnegative integer")
    return assessment.get("minimum_tier", 0)


def _packet_str_list(packet, key):
    if key not in packet:
        return []
    # strings() rejects bare strings and falsy non-lists ("", 0, False, {})
    # instead of iterating them character-by-character / skipping them.
    return list(strings(packet[key], key))


def _packet_profiles(packet, key, *, required=False):
    if key not in packet:
        if required:
            raise InvalidInput(f"{key} is required")
        return []
    value = packet[key]
    if not isinstance(value, list) or any(
            not isinstance(item, dict) or not is_valid_identifier(item.get("id")) for item in value):
        raise InvalidInput(f"{key} must be a list of profile objects with nonempty id")
    return value


def _packet_optional_label(packet, key):
    if key not in packet or packet[key] is None:
        return None
    if not is_valid_identifier(packet[key]):
        raise InvalidInput(f"{key} must be a nonempty string")
    return packet[key]


def validate_packet(packet):
    """Fail closed on malformed check-candidates packet fields."""
    if not isinstance(packet, dict):
        raise InvalidInput("packet must be a JSON object")
    if not isinstance(packet.get("task"), dict):
        raise InvalidInput("packet task must be a JSON object")
    if not isinstance(packet.get("assessment"), dict):
        raise InvalidInput("packet assessment must be a JSON object")
    if "include_quota_resets" in packet and type(packet["include_quota_resets"]) is not bool:
        raise InvalidInput("include_quota_resets must be a boolean")
    _validate_minimum_tier(packet["assessment"])
    _validate_assessment_routing_intent(packet["assessment"])
    return {
        "candidates": _packet_profiles(packet, "candidates", required=True),
        "assigned_workers": _packet_profiles(packet, "assigned_workers"),
        "disabled_profiles": _packet_str_list(packet, "disabled_profiles"),
        "assigned_worker_ids": _packet_str_list(packet, "assigned_worker_ids"),
        "assigned_fallback_ids": _packet_str_list(packet, "assigned_fallback_ids"),
        "preferred_worker": _packet_optional_label(packet, "preferred_worker"),
        "include_quota_resets": packet.get("include_quota_resets", False),
    }


def _resolve_pricing_overlay(catalog, readiness_path, pricing_cache_arg=None, no_pricing=False, now=None):
    if now is not None:
        _require_nonneg_int(now, "now")
    if no_pricing or os.environ.get("MODEL_SELECTOR_OPENGATEWAY_PRICING", "1").strip().lower() in _FALSY:
        return None
    tracked = collect_tracked_model_ids(catalog)
    if len(tracked) < 2:
        return None  # A single provider model cannot change relative price order.
    cache_path = _pricing_cache_path(pricing_cache_arg, readiness_path)
    if cache_path is None:
        return None
    snapshot = load_pricing_cache(cache_path)
    clock = _sample_now(now)
    return _usable_prices(snapshot, clock, tracked)


def _usable_prices(snapshot, clock, tracked):
    if not is_cache_fresh(snapshot, clock, tracked):
        return None
    return snapshot


def load(path):
    try:
        value = json_loads_bounded(Path(path).read_text(encoding="utf-8"))
    except (ValueError, OverflowError, RecursionError) as exc:
        raise InvalidInput("invalid_json_input") from exc
    if not isinstance(value, dict):
        raise InvalidInput("input must be a JSON object")
    return value


def _packet_cooldowns(packet):
    groups = packet.get("runtime_cooldowns", {})
    if not isinstance(groups, dict):
        raise InvalidInput("runtime_cooldowns must be an object")
    for group, until in groups.items():
        _require_nonempty_str(group, "quota_group")
        _require_nonneg_int(until, "blocked_until")
    return groups.items()


def _deadlines(readiness, candidates, now):
    """Use only cooldowns on the supplied profiles, from one validated snapshot.

    Partial/stale candidates (missing ``quota_group``, unhashable or
    non-string route fields) are skipped exactly as ``_same_route``
    filters them, instead of crashing ``check-candidates`` when quota
    resets are requested alongside valid sibling candidates.
    """
    deadlines = {}
    if not isinstance(readiness, dict) or not readiness:
        return deadlines
    sections = {name: readiness.get(name) if isinstance(readiness.get(name), dict) else {}
                for name in ("profiles", "quota_groups")}
    for c in candidates or ():
        if not isinstance(c, dict) or not is_valid_identifier(c.get("id")):
            continue
        until = 0
        for section, ident in (("profiles", c["id"]), ("quota_groups", c.get("quota_group"))):
            if not is_valid_identifier(ident):
                continue
            row = sections[section].get(ident)
            if isinstance(row, dict):
                value = row.get("blocked_until")
                if type(value) is int and value > until:
                    until = value
        if until > now:
            deadlines[c["id"]] = until
    return deadlines


def assignment_intent(task, catalog, assessment):
    if not isinstance(assessment, dict):
        raise InvalidInput("assessment must be a JSON object")
    _validate_assessment_routing_intent(assessment)
    intent = assessment.get("routing_intent")
    if intent is not None:
        return intent
    # core.task_intent is the single owner of task/catalog/routing_intent
    # (and infer_intent) validation for this fallback path.
    return task_intent(task, catalog)


def _math_outages(task, assessment, assigned, raw_catalog, readiness, routes, now):
    # Ignore timers only. Loss of identity, tools, tier or verification must
    # not promote a paid route when an assigned worker is no longer eligible.
    cooling = _deadlines(readiness, raw_catalog["profiles"], now)
    recovered = resolve_catalog(raw_catalog, readiness, now=max(cooling.values(), default=now))
    profiles = {p["id"]: p for p in recovered["profiles"]}
    saved = {c["id"] for c in routes}
    routes = [*routes, *(public_profile(profiles[pid]) for pid in set(assigned) - saved if pid in profiles)]
    eligible_routes = current_candidates(task, recovered, routes, assessment)
    return (set(assigned) - profiles.keys()) | {c["id"] for c in routes if c not in eligible_routes}


def _same_route(profile, candidate):
    return all(profile[key] == candidate.get(key) for key in
               ("id", "executor", "model", "effort", "environment", "quota_group"))


def current_candidates(task, catalog, candidates, assessment, *, fallback_ids=(), preferred=None):
    validate(task, catalog)
    if not isinstance(assessment, dict):
        raise InvalidInput("assessment must be a JSON object")
    if not isinstance(candidates, list) or any(
            not isinstance(c, dict) or not is_valid_identifier(c.get("id")) for c in candidates):
        raise InvalidInput("candidates must be a list of profile objects with nonempty id")
    minimum = _validate_minimum_tier(assessment)
    _validate_assessment_routing_intent(assessment)
    if preferred is not None and not is_valid_identifier(preferred):
        raise InvalidInput("preferred_worker must be a nonempty string")
    # A falsy non-list ("", 0, False, {}) must fail closed, not be skipped.
    if not isinstance(fallback_ids, (list, tuple)):
        raise InvalidInput("assigned_fallback_ids must be a list of nonempty strings")
    if fallback_ids:
        strings(list(fallback_ids), "assigned_fallback_ids")
        if assignment_intent(task, catalog, assessment) != "math" or not task.get("requested_profile") or "minimum_tier" not in assessment:
            fallback_ids = ()
    if not task.get("requested_profile"):
        context = floors.assess(task)
        minimum = max(minimum, context["impact"], context["complexity"])
        if context["impact"] >= 3 and assessment.get("independent_verification_recommended") is not True:
            # An older recommendation cannot silently skip the new review.
            return []
    # Stored math assignments still require verified readiness if inference
    # is later disabled. A saved non-math label must not relax a current gate.
    eligibility_task = (dict(task, routing_intent="math")
                        if assessment.get("routing_intent") == "math" else task)
    profiles = {p["id"]: p for p in eligible(eligibility_task, catalog)
                if not task.get("requested_profile") or p["id"] == task["requested_profile"]
                or (p["id"] in fallback_ids and not p.get("fallback_only"))}
    current = []
    for candidate in candidates:
        profile = profiles.get(candidate["id"])
        if profile is None or profile["capability_tier"] < minimum:
            continue
        if assessment.get("requires_gui") and "gui" not in profile["tools"]:
            continue
        if _same_route(profile, candidate):
            current.append(candidate)
    pin = task.get("requested_profile")
    return dispatch_order(current, profiles.values(), pin, preferred)


def _available_assignment(result, task, catalog, raw_catalog, readiness, now, digest):
    """Keep immutable authorization in SQLite and expose cooling math peers separately."""
    assessment = result["assessment"]
    peers = result["fallbacks"]
    ids = [p["id"] for p in peers] if assignment_intent(task, catalog, assessment) == "math" else []
    active = current_candidates(task, catalog, peers, assessment, fallback_ids=ids)
    available = {**result, "fallbacks": active}
    if ids and readiness:
        cooling = _deadlines(readiness, peers, now)
        if cooling:
            recovered = resolve_catalog(raw_catalog, readiness, now=max(cooling.values()))
            eligible_peers = current_candidates(task, recovered, peers, assessment, fallback_ids=ids)
            deferred = [p for p in eligible_peers if p["id"] in cooling]
            if deferred:
                available.update(
                    deferred_fallbacks=deferred, fallback_order=ids,
                    deferred_fallback_resets={p["id"]: cooling[p["id"]] for p in deferred},
                    quota_resets=sorted({cooling[p["id"]] for p in deferred}))
    if assignment_intent(task, catalog, assessment) == "math":
        allowed = {c["id"] for c in [result["selection"], *active, *available.get("deferred_fallbacks", [])]}
        # Older rows only recorded a selection followed by ordered peers.
        order = result.get("candidate_order", [result["selection"]["id"], *ids])
        paid = {p["id"] for p in catalog["profiles"] if p.get("fallback_only")}
        pin = task.get("requested_profile")
        order = sorted((pid for pid in order if pid in allowed), key=lambda pid: (pid != pin, pid in paid))
        available["candidate_order"] = order
        ready = {c["id"]: c for c in [result["selection"], *active]}
        ranked = [ready[pid] for pid in order if pid in ready]
        available["selection"], available["fallbacks"] = ranked[0], ranked[1:]
        if "fallback_order" in available:
            available["fallback_order"] = [pid for pid in order if pid != ranked[0]["id"]]
        if "deferred_fallbacks" in available:
            # Emit deferred fallbacks in candidate_order, not pool order:
            # after a cached rotation the stored selection may be cooling
            # while a higher-ranked peer has recovered.
            rank = {pid: index for index, pid in enumerate(order)}
            available["deferred_fallbacks"] = sorted(
                available["deferred_fallbacks"], key=lambda c: rank.get(c["id"], len(order)))
    if "review_checksum" in available:
        available["review_checksum"] = checksum(digest, available)
    return available


def _check_resolved_output(output, *inputs):
    if not output:
        return
    output_path = Path(output)
    # Reject symlink outputs here, before any pricing fetch or write, so
    # callers never spend an external lookup on an unwritable target.
    reject_symlink_path(output_path, "resolved_output_symlink_rejected")
    if paths_conflict(output_path, [Path(source) for source in inputs if source]):
        raise InvalidInput("resolved_output_conflicts_with_input")


def _validate_state_and_output(state, resolved_output, key_file, conflict_inputs=()):
    """Single owner for state/output path safety used by CLI and direct API.

    Rejects circular symlinks on state, its resolved target, sidecars and
    lock, and validates resolved-output conflicts before pricing/reads/writes.
    """
    state = Path(state)
    reject_symlink_loops_in_family(state)
    resolved_state = safe_resolve_path(state)
    reject_symlink_loops_in_family(resolved_state)
    sources = [state, resolved_state, Path(key_file) if key_file else
               Path.home() / ".config/model-selector/gemini-api-key"]
    for source in conflict_inputs:
        if source:
            sources.append(Path(source))
    if resolved_output:
        _check_resolved_output(resolved_output, *sources)
    return resolved_state


def recommend(task, catalog, response, state, live=False, key_file=None, *, readiness=None, now=None, pricing=None, resolved_output=None, conflict_inputs=()):
    now = _sample_now(now)
    state = Path(state)
    _validate_state_and_output(state, resolved_output, key_file, conflict_inputs)
    raw_catalog = catalog
    # Always resolve through the readiness policy owner so a static catalog
    # cannot bypass verified-math readiness evidence or timer handling.
    catalog = resolve_catalog(catalog, readiness, now=now, pricing=pricing)
    validate(task, catalog)
    # A task_id derived from a non-UTF-8 file name cannot be bound in
    # SQLite; escape it once (same scheme for every caller) so the
    # stored key, digest and returned identity agree.
    original = task
    raw_id = original["task_id"]
    escaped_id = escape_id_text(raw_id)
    task = {**task, "task_id": escaped_id}

    digest_raw = json_digest(original, sort_keys=True)
    non_utf8 = any(0xD800 <= ord(ch) <= 0xDFFF for ch in raw_id)
    escaped = raw_id != escaped_id
    if escaped:
        # Namespace EVERY escaped row (non-UTF-8 surrogates and valid
        # UTF-8 backslash/control IDs alike) with the raw-input digest:
        # an escaped identity can never alias a distinct raw ID whose
        # literal/escaped form equals another ID's escaped form, nor a
        # legacy literal UTF-8 row.
        storage_key = ESCAPED_STORAGE_PREFIX + escaped_id
    else:
        storage_key = escaped_id
    digest = digest_raw
    state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Reserve a private state file before SQLite opens it.
    if not state.exists():
        try:
            fd = os.open(state, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            # A simultaneous first request can reserve this file before us.
            # Recheck inputs and let SQLite serialize assignment creation.
            if state.is_symlink() or not state.is_file():
                raise
            _validate_state_and_output(state, resolved_output, key_file, conflict_inputs)
        else:
            os.close(fd)
    with closing(sqlite3.connect(state, timeout=35)) as db, db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables:
            columns = {row[1] for row in db.execute("PRAGMA table_info(assignments)")}
            if "runs" in tables or not {"task_id", "digest", "result"} <= columns:
                raise InvalidInput("not a Model Selector assignments database")
        if resolved_output:
            write_json_atomic(Path(resolved_output), catalog)
        db.execute("CREATE TABLE IF NOT EXISTS assignments (task_id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT digest, result FROM assignments WHERE task_id=?", (storage_key,)).fetchone()
        # Older selectors stored valid UTF-8 task IDs literally. Adopt
        # that binding only when no namespaced row exists (`not old`)
        # and its digest matches this exact raw input; a digest
        # mismatch still rejects rather than shadowing the legacy row
        # with a new namespaced one. Non-UTF-8 inputs never take this
        # path: a legacy literal row cannot hold surrogateescape text.
        if escaped and not old and not non_utf8:
            legacy = db.execute("SELECT digest, result FROM assignments WHERE task_id=?", (raw_id,)).fetchone()
            if legacy:
                if legacy[0] != digest_raw:
                    raise InvalidInput("task_id already assigned with different input; use a revised task_id")
                task, digest, old, storage_key = original, digest_raw, legacy, raw_id
        if old:
            if old[0] != digest:
                raise InvalidInput("task_id already assigned with different input; use a revised task_id")
            try:
                result = json_loads_bounded(old[1])
            except (ValueError, OverflowError, RecursionError) as exc:
                raise InvalidInput("stored_assignment_invalid") from exc
            if not valid_assignment(task["task_id"], digest, result):
                return {"task_id": task["task_id"], "status": "needs_review",
                        "reason_codes": ["stored_assignment_metadata_mismatch"], "execution_authorized": False}
            # Preserve assignment identity, but never silently run a now unavailable profile.
            selected = result["selection"]
            if not any(_same_route(p, selected) for p in catalog["profiles"]):
                return {"task_id": task["task_id"], "status": "needs_review",
                        "reason_codes": ["stored_assignment_no_longer_available"], "previous_selection": selected}
            assessment = result.get("assessment", {
                "spec_status": "not_evaluated" if result.get("reason_codes") == ["user_selected_profile"]
                               else "previous_policy"
            })
            fallback_ids = [p["id"] for p in result["fallbacks"]] if assignment_intent(task, catalog, assessment) == "math" else []
            pool = [selected, *result["fallbacks"]]
            outages = []
            if not task.get("requested_profile") and assignment_intent(task, catalog, assessment) == "math":
                outages = _math_outages(task, assessment, {c["id"] for c in pool}, raw_catalog, readiness, pool, now)
                if outages:
                    pool = math_retry_pool(pool, catalog["profiles"], outages)
                    ids = {c["id"] for c in pool}
                    result = {**result, "fallbacks": [c for c in pool if c != selected],
                              "candidate_order": [pid for pid in result.get("candidate_order", [c["id"] for c in pool])
                                                  if pid in ids]}
            current = current_candidates(task, catalog, pool, assessment,
                                         fallback_ids=fallback_ids)
            if selected not in current:
                pin = task.get("requested_profile")
                if (pin and readiness) or assignment_intent(task, catalog, assessment) == "math":
                    cooling = _deadlines(readiness, pool, now)
                    recovered = (resolve_catalog(raw_catalog, readiness, now=max(cooling.values()), pricing=pricing)
                                 if cooling else catalog)
                    peers = current_candidates(task, recovered, pool, assessment, fallback_ids=fallback_ids)
                    if pin:
                        peers = [c for c in peers if c == selected]
                    elif selected not in peers and selected in pool and selected["id"] not in outages:
                        peers = []
                    ready = [c for c in current if c in peers]
                    if ready:
                        primary = ready[0]
                        rotated = {**result, "reused": True, "assessment": assessment,
                                   "selection": primary, "fallbacks": [c for c in pool if c in peers and c != primary],
                                   "candidate_order": [pid for pid in result.get("candidate_order", [c["id"] for c in pool])
                                                       if any(c["id"] == pid for c in peers)]}
                        return _available_assignment(rotated, task, catalog, raw_catalog, readiness, now, digest)
                    resets = sorted({cooling[c["id"]] for c in peers if c["id"] in cooling})
                    if resets:
                        return {"task_id": task["task_id"], "status": "unavailable",
                                "reason_codes": ["stored_assignment_cooling"], "quota_resets": resets}
                return {"task_id": task["task_id"], "status": "needs_review", "reason_codes": ["stored_assignment_no_longer_available"], "previous_selection": selected}
            return _available_assignment({**result, "reused": True, "assessment": assessment},
                                         task, catalog, raw_catalog, readiness, now, digest)
        result = route(task, catalog)
        if result["status"] == "needs_decision":
            if live:
                response = evaluate(task, read_api_key(key_file))
                if not isinstance(response, dict):
                    raise InvalidInput("decision response must be a JSON object")
            if response is not None:
                result = route(task, catalog, response)
                result["decision_source"] = "gemini_api" if live else "fixture"
                if live and isinstance(response.get("usage"), dict):
                    result["decision_usage"] = {
                        key: value for key, value in response["usage"].items()
                        if key in ("total_input_tokens", "total_output_tokens", "total_tokens")
                        and type(value) is int and value >= 0
                    }
                if not live:
                    result["simulation"] = True
        if result["status"] == "unavailable" and readiness and (task.get("requested_profile") or task_intent(task, catalog)):
            cooling = _deadlines(readiness, catalog["profiles"], now)
            for deadline in sorted(set(cooling.values())):
                recovered = resolve_catalog(raw_catalog, readiness, now=deadline)
                # Replay the same local decision, without another API call or assignment.
                status = route(task, recovered, response)["status"]
                if status == "needs_decision":
                    risk = floors.assess(task)
                    minimum = max(1, risk["impact"], risk["complexity"])
                    if not any(c["capability_tier"] >= minimum for c in eligible(task, recovered)):
                        continue
                if status in ("assigned", "needs_decision"):
                    result["quota_resets"] = [deadline]
                    break
        if result["status"] == "assigned":
            math = assignment_intent(task, catalog, result.get("assessment", {})) == "math"
            if math and readiness:
                cooling = _deadlines(readiness, catalog["profiles"], now)
                if cooling:
                    recovered = resolve_catalog(raw_catalog, readiness, now=max(cooling.values()), pricing=pricing)
                    # Rank recovered candidates under the already approved assessment.
                    pool = eligible(task, recovered)
                    sort_candidates(pool, task, recovered)
                    fallback_ids = [p["id"] for p in pool if not p.get("fallback_only")]
                    ranked = current_candidates(task, recovered, [public_profile(p) for p in pool],
                                                result["assessment"], fallback_ids=fallback_ids)
                    result["candidate_order"] = [p["id"] for p in ranked]
                    result["fallbacks"] = [p for p in ranked if p["id"] != result["selection"]["id"]]
            if math:
                result.setdefault("candidate_order", [c["id"] for c in [result["selection"], *result["fallbacks"]]])
            if "decision_engine" in result:
                result["review_checksum"] = checksum(digest, result)
            db.execute("INSERT INTO assignments VALUES (?, ?, ?)", (storage_key, digest, json.dumps(result)))
            if math:
                return _available_assignment(result, task, catalog, raw_catalog, readiness, now, digest)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Recommend an execution profile; never execute tasks")
    sub = parser.add_subparsers(dest="command", required=True)

    rec = sub.add_parser("recommend", allow_abbrev=False)
    rec.add_argument("--cooling-group", nargs=2, action="append", default=[])
    rec.add_argument("--task", required=True)
    rec.add_argument("--catalog", required=True)
    group = rec.add_mutually_exclusive_group()
    group.add_argument("--decision-file", help="Offline fixture; output is marked simulation")
    group.add_argument("--live", action="store_true", help="Send goal, acceptance and required_tools to Gemini")
    rec.add_argument("--key-file", help="Private key file for --live; GEMINI_API_KEY takes precedence")
    rec.add_argument("--resolved-output", help="Write the effective catalog used for this recommendation")
    rec.add_argument("--state", default=".state/assignments.sqlite3")
    rec.add_argument("--readiness", help="Optional dynamic readiness overlay JSON")
    rec.add_argument("--pricing-cache", help="Optional OpenGateway live pricing cache JSON")
    rec.add_argument("--no-opengateway-pricing", action="store_true", help="Disable dynamic OpenGateway pricing reorder")
    rec.add_argument("--now", type=int, help="Optional Unix epoch timestamp for cooldown evaluation")

    queue = sub.add_parser("review-queue", allow_abbrev=False, help="Rank stored assignments for human review")
    queue.add_argument("--state", type=Path, default=Path(".state/assignments.sqlite3"))
    queue.add_argument("--limit", type=int, default=15)
    queue.add_argument("--order", choices=("lower_mass", "down_kl"), default="lower_mass")
    queue.add_argument("--fixtures", action="store_true", help="Show only simulated assignments")

    snapshot = sub.add_parser("math-readiness", help="Resolve math timers and availability from one validated snapshot")
    snapshot.add_argument("--readiness")
    snapshot.add_argument("--now", required=True, type=int)
    snapshot.add_argument("--catalog", help="Catalog to resolve (requires --output)")
    snapshot.add_argument("--output", help="Resolved snapshot path (requires --catalog)")
    snapshot.add_argument("--effective-output",
                          help="Also write the catalog effective at --now from the same snapshot "
                               "(requires --catalog; must not alias --output)")

    verify = sub.add_parser("verifier-candidates", help="Select available verifiers within allowed tiers")
    verify.add_argument("--role", required=True)
    verify.add_argument("--protected-merge", action="store_true",
                        help="Exclude fallback-only billing routes from delegated merge review")
    verify.add_argument("--codebase-required-jobs", action="store_true")
    verify.add_argument("--strategy", default="standard")
    domain = verify.add_mutually_exclusive_group()
    domain.add_argument("--routing-intent", help="Original work domain, e.g. math or analysis")
    domain.add_argument("--goal-stdin", action="store_true", help="Infer the domain locally from a goal on stdin")
    verify.add_argument("--worker-model")
    verify.add_argument("--worker-family")
    verify.add_argument("--worker-profile", help="Prefer an independent family for the verdict")
    verify.add_argument("--tool", action="append", default=[])
    verify.add_argument("--tier", type=int, action="append", required=True)
    verify.add_argument("--catalog", required=True)
    verify.add_argument("--readiness")
    verify.add_argument("--cooling-group", nargs=2, action="append", default=[])
    verify.add_argument("--blocked-group", action="append", default=[])
    verify.add_argument("--disabled-profile", action="append", default=[])
    verify.add_argument("--pricing-cache")
    verify.add_argument("--now", type=int)

    check = sub.add_parser("check-candidates", help="Recheck stored candidates immediately before dispatch")
    check.add_argument("--packet", required=True)
    check.add_argument("--catalog", required=True)
    check.add_argument("--readiness")
    check.add_argument("--pricing-cache", help="Accepted for compatibility; ignored (check-candidates performs no pricing I/O)")
    check.add_argument("--no-opengateway-pricing", action="store_true", help="Accepted for compatibility; ignored (check-candidates performs no pricing I/O)")
    check.add_argument("--now", type=int)

    res = sub.add_parser("resolve-catalog")
    res.add_argument("--catalog", required=True)
    res.add_argument("--readiness", required=True)
    res.add_argument("--pricing-cache", help="Optional OpenGateway live pricing cache JSON")
    res.add_argument("--no-opengateway-pricing", action="store_true", help="Disable dynamic OpenGateway pricing reorder")
    res.add_argument("--now", type=int, help="Optional Unix epoch timestamp for cooldown evaluation")
    res.add_argument("--planning-output", help="Separate feasibility snapshot after temporary cooldowns expire")
    res.add_argument("--include-cooldowns", action="store_true",
                     help="Return recovery deadlines on stdout only; keep the resolved catalog file unchanged")
    res.add_argument("--output", help="Optional file path to atomically write resolved catalog JSON")

    sync_og = sub.add_parser("sync-opengateway-pricing", help="Fetch/cache live OpenGateway pricing and print effective-cost ranking")
    sync_og.add_argument("--catalog", required=True)
    sync_og.add_argument("--readiness")
    sync_og.add_argument("--cache", help="Pricing cache path (defaults to <readiness_dir>/opengateway_pricing.local.json or .state/opengateway_pricing.local.json)")
    sync_og.add_argument("--force", action="store_true")

    upd = sub.add_parser("update-readiness")
    upd.add_argument("--readiness", required=True)
    upd.add_argument("--event", required=True, choices=["quota_429", "auth_error", "set-availability", "clear-cooldown"])
    upd.add_argument("--profile", dest="profile_id")
    upd.add_argument("--quota-group")
    upd.add_argument("--blocked-until", type=int)
    upd.add_argument("--availability", choices=["available", "unavailable", "unknown"])
    upd.add_argument("--verified-by", choices=["operator", "live_probe"])
    upd.add_argument("--source-run-id")
    upd.add_argument("--reason")
    upd.add_argument("--now", type=int, help="Optional Unix epoch timestamp")

    args = parser.parse_args(argv)
    if args.command == "math-readiness" and args.output and not args.catalog:
        snapshot.error("--catalog and --output must be supplied together")
    if args.command == "math-readiness" and args.effective_output and not args.catalog:
        snapshot.error("--effective-output requires --catalog")
    if args.command == "math-readiness" and args.catalog and not args.output and not args.effective_output:
        snapshot.error("--catalog requires --output or --effective-output")
    try:
        if args.command == "review-queue":
            result = review_queue(args.state, limit=args.limit, fixtures=args.fixtures, order=args.order)
            print(json_text(result, allow_nan=False))
            return 0
        if args.command == "math-readiness":
            _require_nonneg_int(args.now, "now")
            _check_resolved_output(args.output, args.catalog, args.readiness, args.effective_output)
            _check_resolved_output(args.effective_output, args.catalog, args.readiness, args.output)
            # One validated readiness snapshot drives timers, disabled
            # list, the effective catalog and the recovered catalog, so
            # a cooldown expiring mid-run cannot make the timer view and
            # the availability view disagree.
            state = (load_readiness(Path(args.readiness)) if args.readiness else
                     {"schema_version": 1, "updated_at": 0, "profiles": {}, "quota_groups": {}})
            timers = {section: {key: row["blocked_until"] for key, row in state[section].items()
                                if (row.get("blocked_until") or 0) > args.now}
                      for section in ("profiles", "quota_groups")}
            if args.catalog:
                raw = load(args.catalog)
                validate_catalog(raw)
                after = max([args.now, *timers["profiles"].values(), *timers["quota_groups"].values()])
                if args.effective_output:
                    write_json_atomic(Path(args.effective_output), resolve_catalog(raw, state, now=args.now))
                if args.output:
                    recovered = resolve_catalog(raw, state, now=after)
                    write_json_atomic(Path(args.output), recovered)
            timers["disabled"] = [pid for pid, row in state["profiles"].items()
                                  if row.get("availability") == "unavailable"]
            print(json.dumps(timers))
            return 0
        if args.command == "verifier-candidates":
            now = _sample_now(args.now)
            raw_cat = load(args.catalog)
            validate_catalog(raw_cat)
            readiness = load_readiness(Path(args.readiness)) if args.readiness else None
            readiness = _with_cooldowns(readiness, args.cooling_group, now)
            pricing = _resolve_pricing_overlay(raw_cat, args.readiness, args.pricing_cache, False, now)
            catalog = resolve_catalog(raw_cat, readiness, now=now, pricing=pricing)
            # Protected merge reviews omit both domain hints (routing intent
            # and goal inference) regardless of what the caller supplied.
            intent = (None if args.protected_merge else
                      (task_intent({"goal": sys.stdin.read()}, catalog) if args.goal_stdin
                       else args.routing_intent))

            def select(resolved):
                excluded = list(args.disabled_profile)
                if args.protected_merge:
                    excluded.extend(p["id"] for p in resolved["profiles"] if p.get("fallback_only"))
                return verifier_candidates(resolved, args.role, args.tool, args.tier,
                                           strategy=args.strategy, routing_intent=intent,
                                           worker_model=args.worker_model, worker_family=args.worker_family,
                                           worker_profile=args.worker_profile, required_jobs=args.codebase_required_jobs,
                                           blocked_groups=args.blocked_group, disabled_profiles=excluded)

            result = select(catalog)
            # select() is the single owner of verifier eligibility
            # (availability, tools, environment, blocked groups,
            # disabled/protected, role pool and tiers). Do not duplicate
            # a partial pre-filter here: recover timers and let the
            # recovered select() decide who is actually pool-eligible.
            # Emit "cooldowns" only when that recovered list is
            # non-empty, so unverified/unavailable/blocked profiles and
            # unrelated timers never surface an empty cooldown entry.
            cooling = _deadlines(readiness, catalog["profiles"], now)
            if cooling:
                recovered = select(resolve_catalog(raw_cat, readiness, now=max(cooling.values()), pricing=pricing))
                recovered_cooldowns = [{"executor": c["executor"], "until": cooling[c["id"]], "id": c["id"],
                                        "quota_group": c.get("quota_group")}
                                       for c in recovered["candidates"] if c["id"] in cooling]
                if recovered_cooldowns:
                    result["cooldowns"] = recovered_cooldowns
            print(json.dumps(result))
            return 0
        if args.command == "check-candidates":
            now = _sample_now(args.now)
            packet = load(args.packet)
            fields = validate_packet(packet)
            raw_cat = load(args.catalog)
            # Dispatch rechecks eligibility in the assigned order without pricing I/O.
            readiness = load_readiness(Path(args.readiness)) if args.readiness else None
            readiness = _with_cooldowns(readiness, _packet_cooldowns(packet), now)
            catalog = resolve_catalog(raw_cat, readiness, now=now)
            assigned = (set(fields["assigned_worker_ids"])
                        | {c["id"] for c in fields["assigned_workers"]}
                        | {c["id"] for c in packet["candidates"]})
            disabled = set(fields["disabled_profiles"]) & assigned
            if assignment_intent(packet["task"], catalog, packet["assessment"]) == "math":
                routes = [*fields["assigned_workers"], *packet["candidates"]]
                if not packet["task"].get("requested_profile"):
                    disabled.update(_math_outages(packet["task"], packet["assessment"], assigned,
                                                   raw_cat, readiness, routes, now))
                packet["candidates"] = math_retry_pool(
                    [c for c in packet["candidates"] if c["id"] not in disabled],
                    catalog["profiles"], disabled, packet["task"].get("requested_profile"))
            else:
                packet["candidates"] = [c for c in packet["candidates"] if c["id"] not in disabled]
            current = current_candidates(packet["task"], catalog, packet["candidates"], packet["assessment"],
                                         fallback_ids=fields["assigned_fallback_ids"],
                                         preferred=fields["preferred_worker"])
            active_ids = {c["id"] for c in current}
            families = {p["id"]: p["family"] for p in catalog["profiles"]
                        if p["id"] in active_ids and isinstance(p.get("family"), str)}
            result = {"candidates": current, "execution_authorized": False, "candidate_families": families}
            if fields["include_quota_resets"]:
                # Contract: include_quota_resets always yields both keys.
                result["cooldowns"] = []
                result["quota_resets"] = []
                cooling = _deadlines(readiness, packet["candidates"], now)
                if cooling:
                    recovered = resolve_catalog(raw_cat, readiness, now=max(cooling.values()))
                    peers = current_candidates(packet["task"], recovered, packet["candidates"], packet["assessment"],
                                               fallback_ids=fields["assigned_fallback_ids"])
                    result["cooldowns"] = [{"id": c["id"], "quota_group": c.get("quota_group"),
                                            "until": cooling[c["id"]]} for c in peers if c["id"] in cooling]
                    result["quota_resets"] = sorted({row["until"] for row in result["cooldowns"]})
            print(json.dumps(result))
            return 0
        if args.command == "recommend":
            now = _sample_now(args.now)
            price_path = _pricing_cache_path(args.pricing_cache, args.readiness)
            conflict_inputs = (args.task, args.catalog, args.decision_file, args.readiness, price_path)
            _validate_state_and_output(Path(args.state), args.resolved_output, args.key_file, conflict_inputs)
            raw_cat = load(args.catalog)
            validate_catalog(raw_cat)
            readiness_data = load_readiness(Path(args.readiness)) if args.readiness else None
            readiness = _with_cooldowns(readiness_data, args.cooling_group, now)
            task_data = load(args.task)
            decision_data = load(args.decision_file) if args.decision_file else None
            validate(task_data, raw_cat)
            pricing = _resolve_pricing_overlay(raw_cat, args.readiness, args.pricing_cache, args.no_opengateway_pricing, now)
            result = recommend(
                task_data,
                raw_cat,
                decision_data,
                Path(args.state),
                args.live,
                args.key_file,
                readiness=readiness,
                now=now,
                pricing=pricing, resolved_output=args.resolved_output,
                conflict_inputs=conflict_inputs,
            )
            print(json_text(result, indent=2))
            return 0 if result["status"] == "assigned" else 2
        if args.command == "resolve-catalog":
            clock = _sample_now(args.now)
            price_path = _pricing_cache_path(args.pricing_cache, args.readiness)
            _check_resolved_output(args.output, args.catalog, args.readiness, price_path, args.planning_output)
            _check_resolved_output(args.planning_output, args.catalog, args.readiness, price_path)
            raw_cat = load(args.catalog)
            validate_catalog(raw_cat)
            readiness = load_readiness(Path(args.readiness))
            pricing = _resolve_pricing_overlay(raw_cat, args.readiness, args.pricing_cache, args.no_opengateway_pricing, clock)
            resolved = resolve_catalog(raw_cat, readiness, now=clock, pricing=pricing)
            if args.planning_output or args.include_cooldowns:
                timers = _deadlines(readiness, resolved["profiles"], clock)
                feasible = resolve_catalog(raw_cat, readiness, now=max(timers.values(), default=clock), pricing=pricing)
            if args.planning_output:
                write_json_atomic(Path(args.planning_output), feasible)
            if args.output:
                write_json_atomic(Path(args.output), resolved)
            if args.include_cooldowns:
                resolved = {"catalog": resolved, "cooldowns": {
                    p["id"]: timers[p["id"]] for p in feasible["profiles"]
                    if p["id"] in timers and p["availability"] == "available"}}
            print(json_text(resolved, indent=2))
            return 0
        if args.command == "sync-opengateway-pricing":
            raw_cat = load(args.catalog)
            # Validate catalog and readiness before any refresh/fetch or
            # cache write (fail-before-fetch, same rule as output checks).
            validate_catalog(raw_cat)
            readiness = load_readiness(Path(args.readiness)) if args.readiness else None
            cache_path = _pricing_cache_path(
                args.cache, args.readiness, fallback=Path(".state/opengateway_pricing.local.json"))
            _check_resolved_output(cache_path, args.catalog, args.readiness)
            clock = _sample_now(None)
            snapshot = load_or_refresh_pricing(
                cache_path,
                catalog=raw_cat,
                force_refresh=args.force,
                write_atomic=write_json_atomic,
                now=clock,
            )
            snapshot = _usable_prices(snapshot, clock, collect_tracked_model_ids(raw_cat))
            resolved = resolve_catalog(
                raw_cat,
                readiness,
                now=clock,
                pricing=snapshot,
            )
            print(json_text({
                "status": "ok" if snapshot is not None else "unavailable",
                "cache_path": str(cache_path),
                "fetched_at": snapshot.get("fetched_at") if snapshot else None,
                "implementation_order": (resolved.get("routing_preferences") or {}).get("implementation", []),
                "ranking": ranking_summary(resolved, snapshot),
            }, indent=2))
            return 0 if snapshot is not None else 2
        if args.command == "update-readiness":
            updated = update_readiness(
                Path(args.readiness),
                event=args.event,
                now=args.now,
                profile_id=args.profile_id,
                quota_group=args.quota_group,
                blocked_until=args.blocked_until,
                availability=args.availability,
                verified_by=args.verified_by,
                source_run_id=args.source_run_id,
                reason=args.reason,
            )
            print(json_text({
                "status": "ok",
                "schema_version": 1,
                "updated_at": updated["updated_at"],
                "availability_seq": updated.get("availability_seq"),
                "applied": updated.get("applied", True),
                "stale": updated.get("stale", False),
            }, indent=2))
            return 0
    except (ValueError, OSError, KeyError, TypeError, AttributeError, sqlite3.Error, OverflowError, RecursionError) as exc:
        # Avoid echoing JSON inputs, paths, or upstream responses into bot transcripts.
        busy = args.command == "update-readiness" and isinstance(exc, TimeoutError) and str(exc) == "readiness_lock_timeout"
        reason = "readiness_lock_timeout" if busy else "invalid_input_state_or_provider_failure"
        print(json.dumps({"status": "error", "reason_codes": [reason]}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
