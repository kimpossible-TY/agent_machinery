"""Catalog validation and shared helpers for model-selector."""
import errno
import os
from pathlib import Path
import stat
import tempfile

from .selection_policy import preference_key
from .json_policy import (
    InvalidInput, MAX_JSON_DEPTH, canonical_json_bytes, check_json_depth,
    json_digest, json_loads_bounded, json_text,
)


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

    Strictly UTF-8-encodable text without a backslash or control byte
    is returned unchanged. Every other value is escaped per code point
    so the result is pure ASCII, injective, NUL-free (keeping the
    ESCAPED_STORAGE_PREFIX namespace disjoint), and bindable in SQLite:
    backslashes are doubled, surrogateescape code points
    (U+DC80..U+DCFF) become ``\\xNN`` for their byte, all other
    surrogates (U+D800..U+DFFF) become ``\\uXXXX``, controls become
    ``\\xNN``, and valid non-ASCII code points become ``\\uXXXX`` /
    ``\\UXXXXXXXX``. Checking ``text.encode("utf-8")`` directly (not
    ``os.fsencode`` bytes) means adjacent surrogateescape code points
    whose bytes happen to form valid UTF-8 (e.g. U+DCC3 U+DCA9) are
    still escaped, and never collapse onto the valid character they
    would decode to (``é``).
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        pass
    else:
        if "\\" not in text and all(0x20 <= ord(ch) != 0x7F for ch in text):
            return text
    out = []
    for ch in text:
        cp = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif 0xDC80 <= cp <= 0xDCFF:
            out.append(f"\\x{cp - 0xDC00:02x}")
        elif 0xD800 <= cp <= 0xDFFF:
            out.append(f"\\u{cp:04x}")
        elif cp < 0x20 or cp == 0x7F:
            out.append(f"\\x{cp:02x}")
        elif cp < 0x80:
            out.append(ch)
        elif cp <= 0xFFFF:
            out.append(f"\\u{cp:04x}")
        else:
            out.append(f"\\U{cp:08x}")
    return "".join(out)


def write_json_atomic(path: Path, payload: dict) -> None:
    write_bytes_atomic(path, (json_text(payload, indent=2) + "\n").encode("utf-8"))


def _reject_symlink_loop(path: Path) -> None:
    """Reject circular symlinks in *path* or any ancestor.

    os.stat (unlike pathlib.Path.exists/is_symlink, which swallow ELOOP
    as "missing") surfaces circular symlink chains portably across
    Python 3.11-3.15.
    """
    try:
        os.stat(path)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise InvalidInput("symlink_loop_rejected") from None


def _normalized_target(path: Path) -> Path:
    """Lexically-normalized final target without following its last component.

    The safe component resolver collapses a nonexistent ``missing/..``
    segment the same way the filesystem will once the missing directory
    is created, so ``d/missing/../link.json`` maps to ``d/link.json`` for
    symlink/loop checks even though lstat/stat on the raw path return
    ENOENT, while still rejecting any symlink cycle encountered on the
    way before the later ``..`` can erase it. The final name is appended
    unresolved so a symlink final component is visible to lstat.
    """
    path = Path(path)
    if path.name in ("", ".", ".."):
        return safe_resolve_path(path)
    return safe_resolve_path(path.parent) / path.name


def _lstat_is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise InvalidInput("symlink_loop_rejected") from None
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False
        raise


def reject_symlink_path(path: Path, reason: str = "refusing_symlink_target") -> None:
    """Reject a symlink target or a circular symlink in its path/ancestors."""
    path = Path(path)
    _reject_symlink_loop(path)
    # Nonexistent-intermediate + ".." bypass: check the normalized target
    # (and its realpath) before any mkdir/fetch/write can make it reachable.
    normalized = _normalized_target(path)
    _reject_symlink_loop(normalized)
    _reject_symlink_loop(safe_resolve_path(path))
    if _lstat_is_symlink(normalized):
        raise InvalidInput(reason)
    if _lstat_is_symlink(path):
        raise InvalidInput(reason)


def _join_safe_realpath(path, rest, seen, expansions):
    """Resolve *rest* from *path*, rejecting cycles as soon as re-entered.

    This mirrors filesystem component resolution (including missing
    components and ``..``) instead of relying on os.path.realpath's
    strict=False fallback, which can return a partially resolved path and
    let a later ``..`` lexically erase an unresolved symlink loop.
    """
    sep = os.sep
    if os.altsep and os.altsep != sep:
        rest = rest.replace(os.altsep, sep)
    if os.path.isabs(rest):
        drive, tail = os.path.splitdrive(rest)
        rest = tail.lstrip(sep)
        path = (drive + sep) if drive else sep
    while rest:
        name, _, rest = rest.partition(sep)
        if not name or name == os.curdir:
            continue
        if name == os.pardir:
            if path:
                parent, base = os.path.split(path)
                if base == os.pardir:
                    path = os.path.join(path, os.pardir, os.pardir)
                else:
                    path = parent or path
            else:
                path = os.pardir
            continue
        newpath = os.path.join(path, name)
        try:
            info = os.lstat(newpath)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise InvalidInput("symlink_loop_rejected") from None
            is_link = False
        else:
            is_link = stat.S_ISLNK(info.st_mode)
        if not is_link:
            path = newpath
            continue
        if newpath in seen:
            cached = seen[newpath]
            if cached is None:
                raise InvalidInput("symlink_loop_rejected")
            path = cached
            continue
        expansions[0] += 1
        if expansions[0] > 40:
            raise InvalidInput("symlink_loop_rejected")
        seen[newpath] = None
        try:
            target = os.readlink(newpath)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise InvalidInput("symlink_loop_rejected") from None
            raise
        path = _join_safe_realpath(path, target, seen, expansions)
        seen[newpath] = path
    return path


def _safe_realpath(path):
    raw = os.fspath(path)
    if not isinstance(raw, str):
        raw = os.fsdecode(raw)
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    resolved = _join_safe_realpath(raw[:0], raw, {}, [0])
    return Path(resolved or os.sep)


def safe_resolve_path(path: Path) -> Path:
    """Resolve a path without crashing on or silently accepting symlink loops."""
    path = Path(path)
    try:
        return _safe_realpath(path)
    except InvalidInput:
        raise
    except (OSError, RuntimeError):
        raise InvalidInput("symlink_loop_rejected") from None


def write_bytes_atomic(path: Path, encoded: bytes) -> None:
    path = Path(path)
    reject_symlink_path(path, "refusing_symlink_target")
    reject_symlink_loops_in_family(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Creating a previously-missing intermediate (e.g. missing/) can make
    # a ".." segment reachable for the first time; re-check before writing.
    reject_symlink_path(path, "refusing_symlink_target")
    reject_symlink_loops_in_family(path)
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


def reject_symlink_loops_in_family(path: Path) -> None:
    """Reject circular symlinks on a path, its SQLite sidecars, or its lock."""
    for member in protected_path_family(path):
        _reject_symlink_loop(member)
        _reject_symlink_loop(_normalized_target(member))
        _reject_symlink_loop(safe_resolve_path(member))


def _samefile(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _probe_case_alias(base: Path, name: str) -> bool | None:
    """Probe whether ``base/name.swapcase()`` aliases ``base/name``.

    Returns None when the name has no cased characters to vary; otherwise
    True only when both spellings resolve to the same inode (so an
    unrelated sibling directory with swapped case on a case-sensitive
    volume is not mistaken for aliasing).
    """
    if name.swapcase() == name:
        return None
    try:
        return os.path.samefile(base / name, base / name.swapcase())
    except OSError:
        return False


def _volume_case_insensitive(path: Path) -> bool:
    """Probe an existing ancestor (or parent chain) with a case-varied name.

    On a case-insensitive volume a differently-cased spelling of an
    existing directory still resolves to the same inode; on a
    case-sensitive volume it does not. Numeric-only directory names have
    no cased characters, so continue walking up the parent chain until a
    cased component is found. This never creates files.
    """
    ancestor = path
    while not ancestor.exists():
        if ancestor.parent == ancestor:
            return False
        ancestor = ancestor.parent
    probe = ancestor
    while probe.parent != probe:
        result = _probe_case_alias(probe.parent, probe.name)
        if result is not None:
            return result
        probe = probe.parent
    # Numeric-only existing path: fall back to probing an existing directory
    # entry with cased characters inside the nearest existing ancestor.
    try:
        entries = os.listdir(ancestor)
    except OSError:
        entries = []
    for name in entries:
        result = _probe_case_alias(ancestor, name)
        if result is not None:
            return result
    return False


def _case_alias(first: Path, second: Path) -> bool:
    """True when two (possibly not yet existing) paths alias solely by case
    on a case-insensitive volume, e.g. ``Out.json`` vs ``out.json``."""
    if str(first).casefold() != str(second).casefold():
        return False
    return _volume_case_insensitive(first) or _volume_case_insensitive(second)


def paths_conflict(candidate, sources) -> bool:
    """True when candidate, its sidecars, or its lock alias any source family.

    Circular symlinks anywhere in the candidate/source families are rejected
    before any resolution so callers fail closed on every Python version.
    """
    candidate = Path(candidate)
    reject_symlink_loops_in_family(candidate)
    candidates = [(item, safe_resolve_path(item))
                  for item in protected_path_family(candidate)]
    for source in sources:
        if source is None or (isinstance(source, str) and not source):
            continue
        source_path = Path(source)
        reject_symlink_loops_in_family(source_path)
        for member in protected_path_family(source_path):
            member_resolved = safe_resolve_path(member)
            for item, item_resolved in candidates:
                if (item_resolved == member_resolved
                        or _samefile(item_resolved, member_resolved)
                        or _samefile(item, member)
                        or _case_alias(item_resolved, member_resolved)):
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


# Storage-key namespace for non-UTF-8 (surrogateescape) task IDs. The
# prefix contains literal NUL bytes, which escape_id_text never emits
# (control bytes become \xNN text), so a namespaced key can never equal
# an escaped ID or a legacy literal UTF-8 task_id row key.
ESCAPED_STORAGE_PREFIX = "\x00model-selector:escaped\x00"
