"""Catalog validation and shared helpers for model-selector."""
import codecs
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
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


def json_text(value, *, indent=None, sort_keys=False, separators=None,
              allow_nan=True) -> str:
    """JSON text that safely round-trips any surrogate code points.

    Valid text keeps the historical ensure_ascii=False form. Values
    carrying surrogates (surrogateescape paths or lone surrogates)
    fall back to ASCII \\uXXXX escaping, which json.loads restores
    exactly and which is legal UTF-8 for strict readers and SQLite
    TEXT columns. The fallback is injective: surrogateescape text is
    never collapsed to the valid UTF-8 bytes it would decode to.
    """
    kwargs = {"indent": indent, "sort_keys": sort_keys,
              "separators": separators, "allow_nan": allow_nan}
    text = json.dumps(value, ensure_ascii=False, **kwargs)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(value, ensure_ascii=True, **kwargs)
    return text


def canonical_json_bytes(value, **kwargs) -> bytes:
    """UTF-8 bytes of :func:`json_text`; safe for any surrogate input."""
    return json_text(value, **kwargs).encode("utf-8")


def json_digest(value, **kwargs) -> str:
    """SHA-256 of the canonical JSON bytes (single surrogate-safe owner)."""
    return hashlib.sha256(canonical_json_bytes(value, **kwargs)).hexdigest()


MAX_JSON_DEPTH = 100


def _normalize_json_text(data):
    """Decode bytes once with the same encoding detection as json.loads.

    A UTF-8 BOM is rejected (matching the str loader, which refuses it)
    rather than silently stripped. The decoded str is used for both the
    depth scan and parsing so the scanner and decoder always agree on
    character boundaries across UTF-8/16/32 inputs.
    """
    if isinstance(data, str):
        return data
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        if raw.startswith(codecs.BOM_UTF8):
            raise InvalidInput("invalid_json_encoding")
        return raw.decode(json.detect_encoding(raw), "surrogatepass")
    raise TypeError("json depth scan requires str or bytes")


def check_json_depth(data, max_depth=MAX_JSON_DEPTH) -> None:
    """Iteratively bound {} / [] nesting depth in raw JSON text.

    Python 3.14+/3.15's C decoder can decode 12,000-deep containers
    without RecursionError, so catching RecursionError from json.loads
    is not a depth bound. This scan respects JSON strings/escapes and
    runs before json.loads on every version.
    """
    if type(max_depth) is not int or max_depth < 1:
        raise InvalidInput("invalid_json_depth_limit")
    text = _normalize_json_text(data)
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise InvalidInput("json_too_deeply_nested")
        elif ch in "}]":
            if depth:
                depth -= 1


def json_loads_bounded(data, *, object_pairs_hook=None, parse_constant=None,
                       max_depth=MAX_JSON_DEPTH):
    """Single-owner depth-bounded JSON loader for model_selector."""
    text = _normalize_json_text(data)
    check_json_depth(text, max_depth=max_depth)
    kwargs = {}
    if object_pairs_hook is not None:
        kwargs["object_pairs_hook"] = object_pairs_hook
    if parse_constant is not None:
        kwargs["parse_constant"] = parse_constant
    return json.loads(text, **kwargs)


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


def _volume_case_insensitive(path: Path) -> bool:
    """Probe an existing ancestor with a case-varied name.

    On a case-insensitive volume a differently-cased spelling of an
    existing directory still resolves; on a case-sensitive volume it
    does not.  Only the first existing ancestor is probed, so this
    never creates files.
    """
    ancestor = path
    while not ancestor.exists():
        if ancestor.parent == ancestor:
            return False
        ancestor = ancestor.parent
    varied = ancestor.parent / ancestor.name.swapcase()
    if varied == ancestor:
        return False
    try:
        return os.path.lexists(varied)
    except OSError:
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
