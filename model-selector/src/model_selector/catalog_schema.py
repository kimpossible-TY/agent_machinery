"""Catalog validation shared with standalone runners.

Edit model-selector/src/model_selector/catalog_schema.py and copy it unchanged
to the standalone packages. A repository test checks these vendored copies.
"""
import json
import os
from pathlib import Path
import tempfile


class InvalidInput(ValueError):
    pass


def strings(value, name):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise InvalidInput(f"{name} must be a list of nonempty strings")
    return value


VERIFIER_STRATEGIES = frozenset({
    "standard", "code-review-deep", "code-test-isolated", "egm-docs",
    "gui-external", "gui-background", "gui-live", "gui-design",
})
EGM_LENSES = ("zoom-out", "comprehension", "design", "structural", "style",
              "implementation-readiness", "codebase-details")
VERIFIER_STEPS = VERIFIER_STRATEGIES | {
    "code-review-deep.finder1", "code-review-deep.finder2", "code-review-deep.synth",
    "egm-docs.synth", *(f"egm-docs.{lens}" for lens in EGM_LENSES),
}


def supports_step(profile, substep, required_jobs):
    return not (required_jobs and substep == "codebase-details") or profile.get("executor") == "opencode"


def normalize_legacy_ranks(catalog):
    """Only older, unranked catalogs may omit sorting metadata."""
    profiles = catalog["profiles"]
    if (catalog.get("require_verified_math_profiles") or catalog.get("verifier_routes")
            or not isinstance(profiles, list)
            or any(not isinstance(p, dict) or {"priority", "usage_rank", "latency_rank"}.intersection(p)
                   for p in profiles)):
        return catalog
    return {**catalog, "profiles": [
        {"capability_tier": 0, "priority": index, "usage_rank": 0, "latency_rank": 0, **p}
        for index, p in enumerate(profiles)
    ]}


def validate_catalog(catalog):
    if not isinstance(catalog.get("profiles"), list):
        raise InvalidInput("profiles must be a list")
    seen = set()
    for p in catalog["profiles"]:
        if not isinstance(p, dict):
            raise InvalidInput("profile must be a JSON object")
        for key in ("id", "executor", "model", "effort", "environment", "quota_group"):
            if not isinstance(p.get(key), str) or not p[key].strip():
                raise InvalidInput(f"profile {key} is required")
        if p["id"] in seen:
            raise InvalidInput("duplicate profile id")
        seen.add(p["id"])
        if "family" in p and (not isinstance(p["family"], str) or not p["family"]
                              or p["family"] != p["family"].strip()):
            raise InvalidInput("invalid profile family")
        if "tools" not in p:
            raise InvalidInput("profile tools is required")
        strings(p["tools"], "tools")
        if p.get("availability") not in ("available", "unavailable", "unknown"):
            raise InvalidInput("invalid availability")
        for key in ("capability_tier", "usage_rank", "latency_rank", "priority"):
            if type(p.get(key)) is not int or p[key] < 0:
                raise InvalidInput(f"{key} must be a nonnegative integer")
        if "fallback_only" in p and not isinstance(p["fallback_only"], bool):
            raise InvalidInput("fallback_only must be a boolean")
    routing_prefs = catalog.get("routing_preferences")
    if routing_prefs is not None:
        if not isinstance(routing_prefs, dict):
            raise InvalidInput("routing_preferences must be a mapping")
        for intent_name, profile_ids in routing_prefs.items():
            if not isinstance(intent_name, str) or not intent_name.strip():
                raise InvalidInput("routing_preferences keys must be nonempty strings")
            strings(profile_ids, f"routing_preferences.{intent_name}")
    if type(catalog.get("require_verified_math_profiles", False)) is not bool:
        raise InvalidInput("require_verified_math_profiles must be a boolean")
    if type(catalog.get("infer_intent", False)) is not bool:
        raise InvalidInput("infer_intent must be a boolean")
    routes = catalog.get("verifier_routes", {})
    if not isinstance(routes, dict):
        raise InvalidInput("verifier_routes must be a mapping")
    for role, steps in routes.items():
        if role not in (routing_prefs or {}) or not isinstance(steps, dict):
            raise InvalidInput("verifier_routes requires an existing role pool")
        if not steps.keys() <= VERIFIER_STEPS:
            raise InvalidInput("unknown verifier_routes strategy or substep")
        for step, choices in steps.items():
            if (not isinstance(step, str) or not step or not isinstance(choices, dict)
                    or "default" not in choices or any(not isinstance(v, str) or v not in routing_prefs
                                                      for v in choices.values())):
                raise InvalidInput("verifier_routes must reference existing routing preferences")


def preference_key(profile, preference):
    if preference == "quality":
        return (-profile["capability_tier"], profile["priority"], profile["latency_rank"], profile["id"])
    if preference == "economy":
        return (profile["usage_rank"], profile["priority"], profile["latency_rank"], profile["id"])
    return (profile["usage_rank"] + profile["latency_rank"], profile["priority"], profile["id"])


def sort_profiles(candidates, preferred_order, preference):
    rank = {}
    for idx, pid in enumerate(preferred_order):
        rank.setdefault(pid, idx)
    default_rank = len(preferred_order)
    candidates.sort(key=lambda p: (
        bool(p.get("fallback_only", False)),
        rank.get(p["id"], default_rank),
        preference_key(p, preference),
    ))


def escape_id_text(text: str) -> str:
    """Render an identifier (e.g. a task_id derived from a file name) safely.

    Valid UTF-8 without a backslash is returned unchanged. Every other
    value (non-UTF-8 bytes arriving via surrogateescape, or a literal
    backslash) is escaped byte-wise as ``\\xNN`` with backslashes
    doubled, so the result is pure ASCII and injective. This matches
    the runner's ``escape_path_text`` alias and keeps the identifier
    bindable in SQLite and storable in JSON.
    """
    raw = os.fsencode(text)
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        if "\\" not in text:
            return text
    out = []
    for byte in raw:
        if byte == 0x5C:
            out.append("\\\\")
        elif 0x20 <= byte < 0x7F:
            out.append(chr(byte))
        else:
            out.append(f"\\x{byte:02x}")
    return "".join(out)


def json_text(value, *, indent=None) -> str:
    """JSON text that safely round-trips surrogateescape code points.

    Valid text keeps the historical ensure_ascii=False form. Values
    carrying surrogateescape code points (non-UTF-8 paths) fall back to
    ASCII \\uXXXX escaping, which json.loads restores exactly and which
    is legal UTF-8 for strict readers and SQLite TEXT columns.
    """
    text = json.dumps(value, indent=indent, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(value, indent=indent, ensure_ascii=True)
    return text


def write_json_atomic(path: Path, payload: dict) -> None:
    write_bytes_atomic(path, (json_text(payload, indent=2) + "\n").encode("utf-8"))


def write_bytes_atomic(path: Path, encoded: bytes) -> None:
    if path.is_symlink():
        raise InvalidInput("refusing_symlink_target")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(tmp_fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def sqlite_family(path):
    """A path plus its SQLite WAL/SHM/journal sidecars (no lock sibling)."""
    path = Path(path)
    return [path, *(Path(str(path) + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES)]


def protected_path_family(path):
    """A path plus SQLite sidecars and the readiness writer lock sibling."""
    return [*sqlite_family(path), Path(str(Path(path)) + ".lock")]


def paths_conflict(candidate, sources) -> bool:
    """True when candidate, its sidecars, or its lock alias any source family."""
    candidates = protected_path_family(candidate)
    for source in sources:
        for member in protected_path_family(source):
            if any(item.resolve() == member.resolve() for item in candidates):
                return True
            for item in candidates:
                if item.exists() and member.exists() and item.samefile(member):
                    return True
    return False


def math_retry_pool(candidates, profiles, disabled, pin=None):
    """An unavailable assigned worker cannot promote a paid math fallback."""
    if not disabled or pin:
        return candidates
    paid = {p["id"] for p in profiles if p.get("fallback_only")}
    return [c for c in candidates if c["id"] not in paid]


def dispatch_order(candidates, profiles, pin, preferred):
    """Rank eligible workers by explicit pin, billing class and session continuity."""
    paid = {p["id"] for p in profiles if p.get("fallback_only")}
    return sorted(candidates, key=lambda c: (c["id"] != pin, c["id"] in paid, c["id"] != preferred))


def reviewer_order(candidates, same_family, prior=None):
    """Keep billing and the selected tier floor ahead of continuity."""
    if not candidates:
        return []
    reuse = prior in candidates and not prior.get("fallback_only") if isinstance(prior, dict) else False
    floor = candidates[0]["capability_tier"]
    if reuse:
        floor = max(floor, prior["capability_tier"])
    return sorted(candidates, key=lambda p: (
        bool(p.get("fallback_only")), p["capability_tier"] < floor,
        p["id"] in same_family, reuse and p != prior,
    ))
