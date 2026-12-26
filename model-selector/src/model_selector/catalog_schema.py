"""Catalog validation and shared helpers for model-selector."""
import json
import os
from pathlib import Path
import tempfile


class InvalidInput(ValueError):
    pass


def is_valid_identifier(value):
    """Single identifier rule shared across catalog/task/readiness layers."""
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def is_valid_family(value):
    """Single-owner family rule: a valid identifier with no surrounding
    whitespace. Catalog families are stored trimmed and compared by exact
    equality, so a padded family must fail closed everywhere it is used
    (validate_catalog and verifier_candidates' worker_family) rather than
    silently never matching and bypassing family independence."""
    return is_valid_identifier(value) and value == value.strip()


def strings(value, name):
    if not isinstance(value, list) or any(not is_valid_identifier(x) for x in value):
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


def validate_catalog(catalog):
    if not isinstance(catalog, dict):
        raise InvalidInput("catalog must be a JSON object")
    if not isinstance(catalog.get("profiles"), list):
        raise InvalidInput("profiles must be a list")
    seen = set()
    for p in catalog["profiles"]:
        if not isinstance(p, dict):
            raise InvalidInput("profile must be a JSON object")
        for key in ("id", "executor", "model", "effort", "environment", "quota_group"):
            if not is_valid_identifier(p.get(key)):
                raise InvalidInput(f"profile {key} is required")
        if p["id"] in seen:
            raise InvalidInput("duplicate profile id")
        seen.add(p["id"])
        if "family" in p and not is_valid_family(p["family"]):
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
            if not is_valid_identifier(intent_name):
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
                    or "default" not in choices
                    or any(not is_valid_identifier(k) for k in choices)
                    or any(not isinstance(v, str) or not routing_prefs or v not in routing_prefs
                           for v in choices.values())):
                raise InvalidInput("verifier_routes must reference existing routing preferences")


def escape_id_text(text: str) -> str:
    """Render an identifier (e.g. a task_id derived from a file name) safely.

    Valid UTF-8 without a backslash or control byte is returned
    unchanged. Every other value (non-UTF-8 bytes arriving via
    surrogateescape, a literal backslash, or a control/NUL byte) is
    escaped byte-wise as ``\\xNN`` with backslashes doubled, so the
    result is pure ASCII and injective and can never contain a literal
    NUL -- keeping the ESCAPED_STORAGE_PREFIX namespace disjoint from
    every escaped or legacy literal ID -- and remains bindable in
    SQLite and storable in JSON.
    """
    raw = os.fsencode(text)
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        if "\\" not in text and all(0x20 <= ord(ch) != 0x7F for ch in text):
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


def reviewer_order(candidates, same_family):
    """Keep billing and the selected tier floor ahead of family independence."""
    if not candidates:
        return []
    floor = candidates[0]["capability_tier"]
    return sorted(candidates, key=lambda p: (
        bool(p.get("fallback_only")), p["capability_tier"] < floor,
        p["id"] in same_family,
    ))


# Storage-key namespace for non-UTF-8 (surrogateescape) task IDs. The
# prefix contains literal NUL bytes, which escape_id_text never emits
# (control bytes become \xNN text), so a namespaced key can never equal
# an escaped ID or a legacy literal UTF-8 task_id row key.
ESCAPED_STORAGE_PREFIX = "\x00model-selector:escaped\x00"
