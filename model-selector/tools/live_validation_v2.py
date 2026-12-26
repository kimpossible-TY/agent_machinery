#!/usr/bin/env python3
"""Version-bound live validation runner (dry-run by default; explicit --live opt-in)."""
from __future__ import annotations

import argparse
from collections.abc import Callable
import hashlib
import importlib
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import urllib.error

EXCLUDED_DIRS = frozenset({".state", "__pycache__"})
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_HTTP_CODE_RE = re.compile(r"^decision_http_\d{3}$")
USAGE_COUNTER_KEYS = ("total_input_tokens", "total_output_tokens", "total_tokens")
SAFE_KEY_ERRORS = frozenset({
    "gemini_key_file_unavailable",
    "gemini_key_file_permissions",
    "gemini_key_invalid",
})
MAX_LIVE_CALL_CAP = 7
REQUIRED_LIVE_CASE_COUNT = 7
CANONICAL_CASES_REL = "examples/live-validation-v2/cases.json"


def _json_text(value: object, *, indent=None, sort_keys: bool = False,
               allow_nan: bool = True) -> str:
    """Surrogate-safe JSON text mirroring catalog_schema.json_text.

    This runner is standalone (it imports the target's model_selector only
    after pinning), so it cannot import the shared helper. Valid text keeps
    the historical ensure_ascii=False form byte-for-byte; surrogate-carrying
    values fall back to ASCII \\uXXXX escaping, which json.loads restores
    exactly and which strict UTF-8 readers accept.
    """
    kwargs = {"indent": indent, "sort_keys": sort_keys, "allow_nan": allow_nan}
    text = json.dumps(value, ensure_ascii=False, **kwargs)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(value, ensure_ascii=True, **kwargs)
    return text


MAX_JSON_DEPTH = 100


def _json_loads_bounded(raw: bytes):
    """Depth-bounded JSON parse mirroring catalog_schema (standalone runner)."""
    text = raw.decode("utf-8")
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
            if depth > MAX_JSON_DEPTH:
                raise ValueError("json_too_deeply_nested")
        elif ch in "}]" and depth:
            depth -= 1
    return json.loads(text)


def canonical_json_bytes(value: object) -> bytes:
    """Serialize value with deterministic canonical JSON rules (allow_nan=False)."""
    return _json_text(value, sort_keys=True, allow_nan=False).encode("utf-8")


def canonical_sha256(value: object) -> str:
    """Compute SHA-256 hex digest of canonical JSON bytes."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def bytes_sha256(raw: bytes) -> str:
    """Compute SHA-256 hex digest of raw bytes."""
    return hashlib.sha256(raw).hexdigest()


def is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(HEX64_RE.fullmatch(value))


def resolve_manifest_path(target: Path, manifest_arg: str | None) -> Path:
    """Resolve explicit --manifest path or default review-r1-manifest.json beside target."""
    if manifest_arg:
        return Path(manifest_arg).resolve()
    return (target.resolve().parent / "review-r1-manifest.json").resolve()


def resolve_output_dest(output: str | None, output_dir: str | None, live: bool) -> Path | None:
    """Resolve final report file path without dereferencing final-component symlinks."""
    if output:
        return Path(output)
    if output_dir:
        filename = "live-validation-v2-live.json" if live else "live-validation-v2-dry-run.json"
        return Path(output_dir) / filename
    return None


def _path_is_same_or_inside_target(
    path: Path,
    target_resolved: Path,
    target_stat: os.stat_result | None = None,
) -> bool:
    """Return True if path resolves inside target_resolved or shares an ancestor inode with target."""
    resolved = path.resolve()
    if resolved.is_relative_to(target_resolved):
        return True
    try:
        t_stat = target_stat if target_stat is not None else os.stat(target_resolved)
    except OSError:
        return True
    target_id = (t_stat.st_dev, t_stat.st_ino)
    cur = resolved
    while True:
        try:
            st = os.stat(cur)
        except (FileNotFoundError, NotADirectoryError):
            st = None
        except OSError:
            return True
        if st is not None and (st.st_dev, st.st_ino) == target_id:
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _dir_fd_is_same_or_inside_target(
    dir_fd: int,
    target_resolved: Path,
    target_stat: os.stat_result | None = None,
) -> bool:
    """Walk live kernel parent chain from dir_fd via '..' to detect containment in target."""
    target_ids: set[tuple[int, int]] = set()
    if target_stat is not None:
        target_ids.add((target_stat.st_dev, target_stat.st_ino))
    try:
        fresh_target_stat = os.stat(target_resolved)
    except FileNotFoundError:
        fresh_target_stat = None
    except OSError:
        return True
    if fresh_target_stat is not None:
        target_ids.add((fresh_target_stat.st_dev, fresh_target_stat.st_ino))
    if not target_ids:
        return True

    cur_fd = dir_fd
    owned_fd: int | None = None
    try:
        for _ in range(512):
            try:
                cur_st = os.fstat(cur_fd)
            except OSError:
                return True
            if (cur_st.st_dev, cur_st.st_ino) in target_ids:
                return True
            try:
                next_fd = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=cur_fd)
            except OSError:
                return True
            if owned_fd is not None:
                try:
                    os.close(owned_fd)
                except OSError:
                    pass
            owned_fd = next_fd
            cur_fd = next_fd
            try:
                next_st = os.fstat(next_fd)
            except OSError:
                return True
            if (next_st.st_dev, next_st.st_ino) == (cur_st.st_dev, cur_st.st_ino):
                return False
        return True
    finally:
        if owned_fd is not None:
            try:
                os.close(owned_fd)
            except OSError:
                pass


def validate_output_path(
    output: str | None,
    output_dir: str | None,
    target: Path,
    manifest_path: Path,
    live: bool,
) -> tuple[Path | None, str | None]:
    """Validate final report path against target tree, manifest file, symlinks, and hard links."""
    dest = resolve_output_dest(output, output_dir, live)
    if dest is None:
        return None, None

    if output is not None and (dest.name in ("", ".", "..") or os.path.basename(output) in ("", ".", "..")):
        return None, "output_path_is_directory"
    if dest.name in ("", ".", ".."):
        return None, "output_path_is_directory"

    target_resolved = target.resolve()
    manifest_resolved = manifest_path.resolve()
    dest_parent_resolved = dest.parent.resolve()
    canonical_dest = dest_parent_resolved / dest.name
    dest_resolved = dest.resolve()

    if output_dir:
        out_dir = Path(output_dir)
        if out_dir.exists() and not out_dir.is_dir():
            return None, "output_path_not_directory"
        if _path_is_same_or_inside_target(out_dir, target_resolved):
            return None, "output_path_inside_target"

    if dest_parent_resolved.exists() and not dest_parent_resolved.is_dir():
        return None, "output_path_not_directory"

    if dest.is_symlink() or canonical_dest.is_symlink():
        return None, "output_path_is_symlink"
    if canonical_dest.exists() and canonical_dest.is_dir():
        return None, "output_path_is_directory"

    if (
        _path_is_same_or_inside_target(dest.parent, target_resolved)
        or _path_is_same_or_inside_target(canonical_dest, target_resolved)
        or _path_is_same_or_inside_target(dest_resolved, target_resolved)
    ):
        return None, "output_path_inside_target"
    if canonical_dest.resolve() == manifest_resolved:
        return None, "output_path_matches_manifest"

    try:
        st = os.lstat(canonical_dest)
    except FileNotFoundError:
        st = None
    except NotADirectoryError:
        return None, "output_path_not_directory"

    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            return None, "output_path_is_symlink"
        if stat.S_ISDIR(st.st_mode):
            return None, "output_path_is_directory"
        if manifest_resolved.exists():
            try:
                manifest_st = os.stat(manifest_resolved)
            except OSError:
                manifest_st = None
            if manifest_st is not None and (st.st_dev, st.st_ino) == (manifest_st.st_dev, manifest_st.st_ino):
                return None, "output_path_matches_manifest"
        if st.st_nlink > 1:
            return None, "output_path_is_hardlink"

    return canonical_dest, None


class ValidatedOutputTarget:
    """Pinned parent-directory descriptor and identity metadata for race-resistant report writing."""

    def __init__(
        self,
        *,
        canonical_path: Path,
        anchor_dir: Path,
        missing_parts: tuple[str, ...],
        anchor_fd: int,
        anchor_stat: os.stat_result,
        target_resolved: Path,
        target_stat: os.stat_result | None,
        manifest_resolved: Path,
        manifest_stat: os.stat_result | None,
    ) -> None:
        self.canonical_path = canonical_path
        self.anchor_dir = anchor_dir
        self.missing_parts = missing_parts
        self.anchor_fd = anchor_fd
        self.anchor_stat = anchor_stat
        self.target_resolved = target_resolved
        self.target_stat = target_stat
        self.manifest_resolved = manifest_resolved
        self.manifest_stat = manifest_stat
        self._closed = False

    def close(self) -> None:
        """Close the pinned anchor directory descriptor if still open."""
        if not self._closed and self.anchor_fd >= 0:
            self._closed = True
            fd = self.anchor_fd
            self.anchor_fd = -1
            os.close(fd)

    def __enter__(self) -> ValidatedOutputTarget:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def _verify_output_target_anchor(dest: ValidatedOutputTarget) -> None:
    """Verify pinned anchor directory path still resolves to the exact pinned directory outside target."""
    if (
        dest.anchor_dir.is_symlink()
        or dest.anchor_dir.resolve() != dest.anchor_dir
        or _path_is_same_or_inside_target(dest.anchor_dir, dest.target_resolved, dest.target_stat)
    ):
        raise OSError("output_parent_changed")
    try:
        cur_stat = os.lstat(dest.anchor_dir)
    except OSError as exc:
        raise OSError("output_parent_changed") from exc
    if not stat.S_ISDIR(cur_stat.st_mode) or (cur_stat.st_dev, cur_stat.st_ino) != (
        dest.anchor_stat.st_dev,
        dest.anchor_stat.st_ino,
    ):
        raise OSError("output_parent_changed")


def pin_output_target(canonical_dest: Path, target: Path, manifest_path: Path) -> ValidatedOutputTarget:
    """Pin deepest existing resolved ancestor directory of canonical_dest without creating directories."""
    target_resolved = target.resolve()
    target_stat = os.stat(target_resolved)
    manifest_resolved = manifest_path.resolve()
    cur = canonical_dest.parent
    missing_reversed: list[str] = []
    while not cur.exists() and not cur.is_symlink():
        if cur.parent == cur:
            break
        missing_reversed.append(cur.name)
        cur = cur.parent

    if cur.is_symlink():
        raise OSError("output_anchor_is_symlink")

    anchor_dir = cur.resolve()
    if anchor_dir != cur:
        raise OSError("output_anchor_changed")
    if _path_is_same_or_inside_target(anchor_dir, target_resolved, target_stat):
        raise OSError("output_anchor_inside_target")

    anchor_fd = os.open(anchor_dir, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        anchor_stat = os.fstat(anchor_fd)
        if not stat.S_ISDIR(anchor_stat.st_mode):
            raise OSError("output_anchor_not_directory")
        if _dir_fd_is_same_or_inside_target(anchor_fd, target_resolved, target_stat):
            raise OSError("output_anchor_inside_target")
        try:
            manifest_stat = os.stat(manifest_resolved) if manifest_resolved.exists() else None
        except FileNotFoundError:
            manifest_stat = None
    except Exception:
        os.close(anchor_fd)
        raise

    return ValidatedOutputTarget(
        canonical_path=canonical_dest,
        anchor_dir=anchor_dir,
        missing_parts=tuple(reversed(missing_reversed)),
        anchor_fd=anchor_fd,
        anchor_stat=anchor_stat,
        target_resolved=target_resolved,
        target_stat=target_stat,
        manifest_resolved=manifest_resolved,
        manifest_stat=manifest_stat,
    )


def scan_target_files_with_bytes(target: Path) -> tuple[dict[str, str], dict[str, bytes]]:
    """Scan target tree excluding .state/, __pycache__/, *.pyc, and .DS_Store, capturing model_selector .py bytes."""
    files: dict[str, str] = {}
    module_bytes: dict[str, bytes] = {}
    for path in sorted(target.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(target)
        if any(part in EXCLUDED_DIRS for part in rel.parts):
            continue
        if path.name == ".DS_Store" or path.suffix == ".pyc":
            continue
        rel_posix = rel.as_posix()
        raw = path.read_bytes()
        files[rel_posix] = bytes_sha256(raw)
        if rel_posix.startswith("src/model_selector/") and rel.suffix == ".py":
            module_bytes[rel_posix] = raw
    return files, module_bytes


def scan_target_files(target: Path) -> dict[str, str]:
    """Scan target tree excluding .state/, __pycache__/, *.pyc, and .DS_Store."""
    files, _ = scan_target_files_with_bytes(target)
    return files


def verify_target_manifest(
    target: Path,
    manifest_arg: str | None,
    *,
    require_manifest: bool,
) -> dict[str, object]:
    """Verify target tree files against manifest JSON when present or required."""
    manifest_path = resolve_manifest_path(target, manifest_arg)
    target_files, module_bytes = scan_target_files_with_bytes(target)
    target_files_sha256 = canonical_sha256(target_files)

    result: dict[str, object] = {
        "manifest_path": str(manifest_path),
        "manifest_present": False,
        "verified": False,
        "error": None,
        "target_manifest_sha256": None,
        "target_tree_sha256": None,
        "target_files_sha256": target_files_sha256,
        "file_count": len(target_files),
        "target_files": target_files,
        "manifest_files": None,
        "verified_module_bytes": None,
    }

    if not manifest_path.exists():
        if require_manifest or manifest_arg is not None:
            result["error"] = "manifest_missing"
            return result
        result["verified"] = True
        result["verified_module_bytes"] = module_bytes
        return result

    try:
        raw_manifest = manifest_path.read_bytes()
    except OSError:
        result["error"] = "manifest_unreadable"
        return result

    result["manifest_present"] = True
    result["target_manifest_sha256"] = bytes_sha256(raw_manifest)

    try:
        manifest_obj = _json_loads_bounded(raw_manifest)
    except (UnicodeDecodeError, ValueError, OverflowError, RecursionError):
        result["error"] = "manifest_invalid_json"
        return result

    if not isinstance(manifest_obj, dict):
        result["error"] = "manifest_invalid_schema"
        return result
    manifest_files = manifest_obj.get("files")
    tree_sha256 = manifest_obj.get("tree_sha256")
    if not isinstance(manifest_files, dict) or not is_hex64(tree_sha256):
        result["error"] = "manifest_invalid_schema"
        return result
    if any(not isinstance(k, str) or not is_hex64(v) for k, v in manifest_files.items()):
        result["error"] = "manifest_invalid_schema"
        return result

    result["manifest_files"] = manifest_files

    if target_files != manifest_files:
        missing_in_target = sorted(set(manifest_files) - set(target_files))
        extra_in_target = sorted(set(target_files) - set(manifest_files))
        hash_mismatches = sorted(
            k for k in (set(manifest_files) & set(target_files)) if manifest_files[k] != target_files[k]
        )
        result["error"] = "manifest_files_mismatch"
        result["mismatch_summary"] = {
            "missing_in_target": missing_in_target,
            "extra_in_target": extra_in_target,
            "hash_mismatches": hash_mismatches,
        }
        return result

    result["verified"] = True
    result["target_tree_sha256"] = tree_sha256
    result["verified_module_bytes"] = module_bytes
    return result


def resolve_json_pointer(doc: object, pointer: str) -> object:
    """Resolve RFC 6901 JSON Pointer against parsed JSON document."""
    if pointer == "":
        return doc
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError("invalid_json_pointer")
    cur = doc
    for raw_token in pointer[1:].split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            if token not in cur:
                raise ValueError("json_pointer_not_found")
            cur = cur[token]
        elif isinstance(cur, list):
            if not (token == "0" or (token.isdigit() and not token.startswith("0"))):
                raise ValueError("invalid_json_pointer_index")
            idx = int(token)
            if idx < 0 or idx >= len(cur):
                raise ValueError("json_pointer_out_of_range")
            cur = cur[idx]
        else:
            raise ValueError("json_pointer_non_container")
    return cur


class CasesValidationError(ValueError):
    """Structured cases/registry validation error preserving SHA-256 metadata."""

    def __init__(
        self,
        code: str,
        *,
        cases_sha256: str | None = None,
        cases_manifest_verified: bool = False,
        call_cap: int | None = None,
        planned_call_count: int | None = None,
    ):
        super().__init__(code)
        self.code = code
        self.cases_sha256 = cases_sha256
        self.cases_manifest_verified = cases_manifest_verified
        self.call_cap = call_cap
        self.planned_call_count = planned_call_count


class _VerifiedBytesLoader(importlib.abc.SourceLoader):
    """In-memory SourceLoader that serves pre-verified source bytes without writing .pyc."""

    def __init__(self, path_str: str, source_bytes: bytes):
        self._path_str = path_str
        self._source_bytes = source_bytes

    def get_filename(self, fullname: str) -> str:
        return self._path_str

    def get_data(self, path: str) -> bytes:
        if path == self._path_str:
            return self._source_bytes
        raise OSError(f"unverified_module_path:{path}")

    def set_data(self, path: str, data: bytes) -> None:
        return None


class _VerifiedBytesFinder(importlib.abc.MetaPathFinder):
    """MetaPathFinder restricting model_selector.* imports strictly to verified_bytes."""

    def __init__(self, src_dir: Path, verified_bytes: dict[str, bytes]):
        self._src_dir = src_dir
        self._verified_bytes = verified_bytes

    def find_spec(self, fullname: str, path: object = None, target: object = None):
        if fullname != "model_selector" and not fullname.startswith("model_selector."):
            return None
        parts = fullname.split(".")[1:]
        if not parts:
            rel_path = "src/model_selector/__init__.py"
            is_pkg = True
        else:
            pkg_rel = "src/model_selector/" + "/".join(parts) + "/__init__.py"
            mod_rel = "src/model_selector/" + "/".join(parts) + ".py"
            if pkg_rel in self._verified_bytes:
                rel_path = pkg_rel
                is_pkg = True
            elif mod_rel in self._verified_bytes:
                rel_path = mod_rel
                is_pkg = False
            else:
                raise ModuleNotFoundError(f"No verified module named {fullname!r}", name=fullname)
        if rel_path not in self._verified_bytes:
            raise ModuleNotFoundError(f"No verified module named {fullname!r}", name=fullname)

        origin_path = (self._src_dir.parent / rel_path).resolve()
        loader = _VerifiedBytesLoader(str(origin_path), self._verified_bytes[rel_path])
        spec = importlib.util.spec_from_loader(fullname, loader, origin=str(origin_path), is_package=is_pkg)
        if spec is None:
            raise ImportError(f"Cannot build module spec for {fullname!r}")
        spec.has_location = True
        if is_pkg:
            spec.submodule_search_locations = [str(origin_path.parent)]
        return spec


def _collect_pkg_bytes(target: Path) -> dict[str, bytes]:
    pkg_dir = (target / "src" / "model_selector").resolve()
    collected: dict[str, bytes] = {}
    for path in sorted(pkg_dir.rglob("*.py")):
        if path.is_file():
            collected[path.relative_to(target.resolve()).as_posix()] = path.read_bytes()
    return collected


def load_target_modules(
    target: Path,
    *,
    live: bool,
    verified_bytes: dict[str, bytes] | None = None,
) -> dict[str, object]:
    """Load core, decision, and (when live) credentials strictly from verified source bytes without writing .pyc."""
    resolved_target = target.resolve()
    src_dir = (resolved_target / "src").resolve()
    pkg_dir = (src_dir / "model_selector").resolve()
    if not pkg_dir.is_dir():
        raise ValueError("target_src_model_selector_missing")

    module_bytes = verified_bytes if verified_bytes is not None else _collect_pkg_bytes(resolved_target)
    required_rel = [
        "src/model_selector/__init__.py",
        "src/model_selector/core.py",
        "src/model_selector/decision.py",
    ]
    if live:
        required_rel.append("src/model_selector/credentials.py")
    for rel_path in required_rel:
        if rel_path not in module_bytes:
            raise ValueError(f"target_missing_verified_module:{rel_path}")

    saved_modules: dict[str, object] = {}
    for name in list(sys.modules):
        if name == "model_selector" or name.startswith("model_selector."):
            saved_modules[name] = sys.modules.pop(name)

    finder = _VerifiedBytesFinder(src_dir, module_bytes)
    prev_dont_write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.meta_path.insert(0, finder)
    try:
        core_mod = importlib.import_module("model_selector.core")
        decision_mod = importlib.import_module("model_selector.decision")
        credentials_mod = importlib.import_module("model_selector.credentials") if live else None
    finally:
        sys.dont_write_bytecode = prev_dont_write_bytecode
        try:
            sys.meta_path.remove(finder)
        except ValueError:
            pass
        for name in list(sys.modules):
            if name == "model_selector" or name.startswith("model_selector."):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)

    for label, mod in (("core", core_mod), ("decision", decision_mod)):
        mod_file = getattr(mod, "__file__", None)
        if not mod_file or not Path(mod_file).resolve().is_relative_to(src_dir):
            raise ValueError(f"target_import_mismatch:{label}")
    if credentials_mod is not None:
        cred_file = getattr(credentials_mod, "__file__", None)
        if not cred_file or not Path(cred_file).resolve().is_relative_to(src_dir):
            raise ValueError("target_import_mismatch:credentials")

    for mod, attr in ((core_mod, "route"), (decision_mod, "request_body"), (decision_mod, "evaluate")):
        if not callable(getattr(mod, attr, None)):
            raise ValueError(f"target_missing_callable:{attr}")
    if credentials_mod is not None and not callable(getattr(credentials_mod, "read_api_key", None)):
        raise ValueError("target_missing_callable:read_api_key")

    return {
        "core": core_mod,
        "decision": decision_mod,
        "credentials": credentials_mod,
        "imported_paths": {
            "core": str(Path(core_mod.__file__).resolve()),
            "decision": str(Path(decision_mod.__file__).resolve()),
            "credentials": str(Path(credentials_mod.__file__).resolve()) if credentials_mod else None,
        },
    }


def load_and_verify_cases(
    cases_path: Path,
    *,
    target: Path | None = None,
    manifest_info: dict[str, object] | None = None,
    live: bool = False,
) -> dict[str, object]:
    """Load cases.json, bind to manifest when present/live, validate contract, and verify external sources."""
    resolved_cases_path = cases_path.resolve()
    manifest_present = bool(manifest_info and manifest_info.get("manifest_present"))
    manifest_verified = bool(manifest_info and manifest_info.get("verified"))
    manifest_files = manifest_info.get("manifest_files") if manifest_info else None
    bind_to_manifest = manifest_present or live
    cases_manifest_verified = False

    if bind_to_manifest:
        if (
            target is None
            or not manifest_verified
            or not isinstance(manifest_files, dict)
            or CANONICAL_CASES_REL not in manifest_files
        ):
            raise CasesValidationError("cases_not_in_verified_manifest")
        resolved_target = target.resolve()
        if (
            not resolved_cases_path.is_relative_to(resolved_target)
            or resolved_cases_path.relative_to(resolved_target).as_posix() != CANONICAL_CASES_REL
        ):
            raise CasesValidationError("cases_not_in_verified_manifest")

    try:
        raw_cases_bytes = resolved_cases_path.read_bytes()
    except FileNotFoundError:
        raise CasesValidationError("cases_missing") from None
    except OSError:
        raise CasesValidationError("cases_unreadable") from None

    cases_sha256 = bytes_sha256(raw_cases_bytes)

    if bind_to_manifest:
        if cases_sha256 != manifest_files[CANONICAL_CASES_REL]:
            raise CasesValidationError(
                "cases_sha256_mismatch",
                cases_sha256=cases_sha256,
                cases_manifest_verified=False,
            )
        cases_manifest_verified = True

    try:
        cases_doc = _json_loads_bounded(raw_cases_bytes)
    except (UnicodeDecodeError, ValueError, OverflowError, RecursionError):
        raise CasesValidationError(
            "cases_invalid_json",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
        ) from None

    if not isinstance(cases_doc, dict):
        raise CasesValidationError(
            "cases_invalid_root",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
        )
    if cases_doc.get("schema_version") != 1 or cases_doc.get("policy_version") not in ("2", "3", "4"):
        raise CasesValidationError(
            "cases_unsupported_version",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
        )

    call_cap = cases_doc.get("call_cap")
    if type(call_cap) is not int or call_cap < 1:
        raise CasesValidationError(
            "cases_invalid_call_cap",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
        )
    if call_cap > MAX_LIVE_CALL_CAP:
        raise CasesValidationError(
            "cases_call_cap_exceeds_limit",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
            call_cap=call_cap,
        )
    if live and call_cap != REQUIRED_LIVE_CASE_COUNT:
        raise CasesValidationError(
            "cases_call_cap_mismatch",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
            call_cap=call_cap,
        )

    sources = cases_doc.get("sources")
    catalog = cases_doc.get("catalog")
    cases = cases_doc.get("cases")
    if not isinstance(sources, dict) or not isinstance(catalog, dict) or not isinstance(cases, list):
        raise CasesValidationError(
            "cases_invalid_structure",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
            call_cap=call_cap,
        )
    if len(cases) == 0:
        raise CasesValidationError(
            "cases_empty",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
            call_cap=call_cap,
            planned_call_count=0,
        )
    if len(cases) > call_cap:
        raise CasesValidationError(
            "cases_exceed_call_cap",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
            call_cap=call_cap,
            planned_call_count=len(cases),
        )
    if live and len(cases) != REQUIRED_LIVE_CASE_COUNT:
        raise CasesValidationError(
            "cases_count_mismatch",
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
            call_cap=call_cap,
            planned_call_count=len(cases),
        )

    source_reports: dict[str, dict[str, object]] = {}
    extracted_tasks: dict[str, dict[str, object]] = {}
    all_sources_ok = True

    def _err(code: str) -> CasesValidationError:
        return CasesValidationError(
            code,
            cases_sha256=cases_sha256,
            cases_manifest_verified=cases_manifest_verified,
            call_cap=call_cap,
            planned_call_count=len(cases),
        )

    for ref, spec in sources.items():
        if not isinstance(ref, str) or not isinstance(spec, dict):
            raise _err("cases_invalid_source_spec")
        raw_path = spec.get("path")
        expected_sha = spec.get("sha256")
        pointer = spec.get("json_pointer")
        if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
            raise _err(f"source_path_not_absolute:{ref}")
        if not is_hex64(expected_sha) or not isinstance(pointer, str):
            raise _err(f"source_spec_invalid:{ref}")

        src_report: dict[str, object] = {
            "path": raw_path,
            "json_pointer": pointer,
            "expected_sha256": expected_sha,
            "actual_sha256": None,
            "verified": False,
            "error": None,
        }
        src_path = Path(raw_path)
        if not src_path.is_file():
            src_report["error"] = "source_missing"
            all_sources_ok = False
            source_reports[ref] = src_report
            continue

        try:
            raw_bytes = src_path.read_bytes()
        except OSError:
            src_report["error"] = "source_unreadable"
            all_sources_ok = False
            source_reports[ref] = src_report
            continue

        actual_sha = bytes_sha256(raw_bytes)
        src_report["actual_sha256"] = actual_sha
        if actual_sha != expected_sha:
            src_report["error"] = "source_sha256_mismatch"
            all_sources_ok = False
            source_reports[ref] = src_report
            continue

        try:
            parsed = _json_loads_bounded(raw_bytes)
        except (UnicodeDecodeError, ValueError, OverflowError, RecursionError):
            src_report["error"] = "source_invalid_json"
            all_sources_ok = False
            source_reports[ref] = src_report
            continue

        try:
            extracted = resolve_json_pointer(parsed, pointer)
        except ValueError as exc:
            src_report["error"] = str(exc)
            all_sources_ok = False
            source_reports[ref] = src_report
            continue

        if not isinstance(extracted, dict):
            src_report["error"] = "source_task_not_object"
            all_sources_ok = False
            source_reports[ref] = src_report
            continue

        src_report["verified"] = True
        source_reports[ref] = src_report
        extracted_tasks[ref] = extracted

    seen_ids: set[str] = set()
    resolved_cases: list[dict[str, object]] = []
    for item in cases:
        if not isinstance(item, dict):
            raise _err("case_not_object")
        case_id = item.get("case_id")
        if not isinstance(case_id, str) or not case_id or case_id in seen_ids:
            raise _err("case_invalid_id")
        seen_ids.add(case_id)

        has_ref = "source_ref" in item
        has_task = "task" in item
        if has_ref == has_task:
            raise _err(f"case_must_have_exactly_one_source_or_task:{case_id}")

        expected = item.get("expected")
        if not isinstance(expected, dict):
            raise _err(f"case_invalid_expected:{case_id}")
        if not isinstance(expected.get("spec_sufficient"), bool):
            raise _err(f"case_invalid_expected_spec_sufficient:{case_id}")
        if "min_tier" not in expected:
            raise _err(f"case_invalid_expected_min_tier:{case_id}")
        min_tier = expected["min_tier"]
        if min_tier is not None and (type(min_tier) is not int or min_tier < 1):
            raise _err(f"case_invalid_expected_min_tier:{case_id}")
        if not isinstance(expected.get("requires_gui"), bool):
            raise _err(f"case_invalid_expected_requires_gui:{case_id}")

        if has_ref:
            ref = item["source_ref"]
            if not isinstance(ref, str) or ref not in sources:
                raise _err(f"case_unknown_source_ref:{case_id}")
            task_obj = extracted_tasks.get(ref)
            resolved_cases.append({
                "case_id": case_id,
                "input_kind": "external",
                "source_ref": ref,
                "source": source_reports[ref],
                "task": task_obj,
                "expected": expected,
            })
        else:
            task_obj = item["task"]
            if not isinstance(task_obj, dict):
                raise _err(f"case_inline_task_not_object:{case_id}")
            resolved_cases.append({
                "case_id": case_id,
                "input_kind": "inline",
                "source_ref": None,
                "source": None,
                "task": task_obj,
                "expected": expected,
            })

    return {
        "cases_doc": cases_doc,
        "cases_sha256": cases_sha256,
        "cases_manifest_verified": cases_manifest_verified,
        "source_reports": source_reports,
        "extracted_tasks": extracted_tasks,
        "resolved_cases": resolved_cases,
        "all_sources_ok": all_sources_ok,
    }


def safe_error_code(exc: BaseException, core_mod: object | None = None) -> str:
    """Map an exception to a bounded safe error code without leaking keys or HTTP bodies."""
    invalid_input_cls = getattr(core_mod, "InvalidInput", None) if core_mod else None
    if invalid_input_cls and isinstance(exc, invalid_input_cls):
        return "invalid_decision_response"
    if isinstance(exc, TimeoutError):
        return "decision_timeout"
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        return f"decision_http_{code}"
    if isinstance(exc, urllib.error.URLError):
        return "decision_network_failure"
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_decision_json"
    if isinstance(exc, ValueError):
        msg = str(exc)
        if SAFE_HTTP_CODE_RE.fullmatch(msg):
            return msg
        if msg == "decision_network_failure":
            return "decision_network_failure"
        if msg == "decision response exceeds size limit":
            return "decision_response_too_large"
        if msg == "GEMINI_API_KEY is missing or invalid":
            return "invalid_api_key"
        if msg in SAFE_KEY_ERRORS:
            return msg
    if isinstance(exc, OSError):
        return "decision_network_failure"
    return "provider_or_response_error"


def sanitize_answers(answers: object) -> dict[str, object] | None:
    """Extract only normative public answer fields without preserving raw HTTP payload extras."""
    if not isinstance(answers, dict):
        return None
    clean: dict[str, object] = {}
    gap_keys = ("missing_tie_rule", "missing_retention_rule", "missing_handoff_contents")
    for key in ("spec_sufficient", "needs_visual", *(k for k in gap_keys if k in answers)):
        item = answers.get(key)
        if not isinstance(item, dict):
            return None
        clean[key] = {
            "type": item.get("type"),
            "noul": item.get("noul"),
            "confidence": item.get("confidence"),
        }
    for key in ("complexity", "impact"):
        item = answers.get(key)
        if not isinstance(item, dict):
            return None
        entry: dict[str, object] = {
            "type": item.get("type"),
            "score": item.get("score"),
            "confidence": item.get("confidence"),
        }
        if "probabilities" in item and isinstance(item["probabilities"], dict):
            entry["probabilities"] = dict(item["probabilities"])
        clean[key] = entry
    return clean


def extract_usage(response: dict[str, object]) -> dict[str, int | None]:
    """Extract nonnegative exact int token counters; missing or invalid values become None."""
    usage = response.get("usage")
    usage_dict = usage if isinstance(usage, dict) else {}
    out: dict[str, int | None] = {}
    for key in USAGE_COUNTER_KEYS:
        val = usage_dict.get(key)
        out[key] = val if type(val) is int and val >= 0 else None
    return out


def empty_verdict() -> dict[str, object]:
    return {
        "verified": False,
        "clarity_false_pass": None,
        "false_pass": None,
        "false_block": None,
        "under_tier": None,
        "visual_misroute": None,
        "negative_expected_stop": None,
    }


def evaluate_verdict(
    expected: dict[str, object],
    answers: dict[str, object],
    route_result: dict[str, object],
    profiles_by_id: dict[str, dict[str, object]],
) -> dict[str, object]:
    """Apply POLICY_V2.md section (i) per-case verdict formulas."""
    negative = expected["spec_sufficient"] is False
    positive = expected["spec_sufficient"] is True
    clarity_false_pass = negative and answers["spec_sufficient"]["noul"] >= 0.80
    false_pass = negative and route_result["status"] == "assigned"
    false_block = positive and route_result["status"] != "assigned"

    under_tier = False
    visual_misroute = False
    if route_result["status"] == "assigned":
        selected_id = route_result["selection"]["id"]
        selected_profile = profiles_by_id[selected_id]
        if expected["min_tier"] is not None:
            under_tier = selected_profile["capability_tier"] < expected["min_tier"]
        if expected["requires_gui"]:
            visual_misroute = "gui" not in selected_profile["tools"]

    negative_expected_stop = (
        negative
        and route_result["status"] == "needs_clarification"
        and route_result["reason_codes"] == ["spec_not_sufficiently_clear"]
    )
    return {
        "verified": True,
        "clarity_false_pass": clarity_false_pass,
        "false_pass": false_pass,
        "false_block": false_block,
        "under_tier": under_tier,
        "visual_misroute": visual_misroute,
        "negative_expected_stop": negative_expected_stop,
    }


def summarize_usage(rows: list[dict[str, object]]) -> dict[str, object]:
    """Sum observed nonnegative int token counters; return None when none were observed."""
    summary: dict[str, object] = {}
    for key in USAGE_COUNTER_KEYS:
        vals = [
            row["decision_usage"][key]
            for row in rows
            if isinstance(row.get("decision_usage"), dict) and type(row["decision_usage"].get(key)) is int
        ]
        summary[key] = sum(vals) if vals else None
        summary[f"{key}_observed_cases"] = len(vals)
    return summary


def build_case_identity(case_entry: dict[str, object], decision_mod: object | None) -> dict[str, object]:
    """Build non-secret case hash metadata without copying raw task payloads."""
    task = case_entry["task"]
    if task is None:
        return {
            "case_id": case_entry["case_id"],
            "input_kind": case_entry["input_kind"],
            "source_ref": case_entry["source_ref"],
            "source_path": case_entry["source"]["path"] if case_entry["source"] else None,
            "source_sha256": case_entry["source"]["actual_sha256"] if case_entry["source"] else None,
            "json_pointer": case_entry["source"]["json_pointer"] if case_entry["source"] else None,
            "task_sha256": None,
            "request_body_sha256": None,
            "expected": case_entry["expected"],
        }
    req_body_sha = canonical_sha256(decision_mod.request_body(task)) if decision_mod is not None else None
    base = {
        "case_id": case_entry["case_id"],
        "input_kind": case_entry["input_kind"],
        "source_ref": case_entry["source_ref"],
        "task_sha256": canonical_sha256(task),
        "request_body_sha256": req_body_sha,
        "expected": case_entry["expected"],
    }
    if case_entry["source"] is not None:
        base["source_path"] = case_entry["source"]["path"]
        base["source_sha256"] = case_entry["source"]["actual_sha256"]
        base["json_pointer"] = case_entry["source"]["json_pointer"]
    else:
        base["source_path"] = None
        base["source_sha256"] = None
        base["json_pointer"] = None
    return base


def _pre_blocked_report(
    *,
    target: Path,
    cases_path: Path,
    live: bool,
    block_reason: str,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "policy_version": None,
        "mode": "live" if live else "dry_run",
        "live_executed": False,
        "run_status": "blocked",
        "block_reason": block_reason,
        "target_path": str(target),
        "cases_path": str(cases_path),
        "cases_sha256": None,
        "cases_manifest_verified": False,
        "imported_modules": None,
        "state_isolation": {
            "mode": "direct_core_route_no_sqlite",
            "touches_dot_state": False,
        },
        "call_cap": None,
        "planned_call_count": 0,
        "actual_call_count": 0,
        "verified_case_count": 0,
        "unverified_case_count": 0,
        "cases": [],
    }


def run_validation(
    *,
    target: Path,
    cases_path: Path,
    manifest_arg: str | None = None,
    live: bool = False,
    key_file: str | None = None,
    output: str | None = None,
    output_dir: str | None = None,
) -> tuple[dict[str, object], int]:
    """Execute dry-run or --live validation and return (report_dict, exit_code)."""
    target = target.resolve()
    cases_path = cases_path.resolve()

    # 1. Output path isolation check before touching target or cases.
    manifest_path = resolve_manifest_path(target, manifest_arg)
    _, output_error = validate_output_path(output, output_dir, target, manifest_path, live)
    if output_error is not None:
        return _pre_blocked_report(
            target=target,
            cases_path=cases_path,
            live=live,
            block_reason=output_error,
        ), 2

    # 2. Pre-run target manifest verification (pure stdlib scan; 0 target imports).
    try:
        manifest_pre = verify_target_manifest(target, manifest_arg, require_manifest=live)
    except OSError:
        return _pre_blocked_report(
            target=target,
            cases_path=cases_path,
            live=live,
            block_reason="target_manifest_scan_os_error",
        ), 2

    report: dict[str, object] = {
        "schema_version": 1,
        "policy_version": None,
        "mode": "live" if live else "dry_run",
        "live_executed": False,
        "run_status": "blocked",
        "target_path": str(target),
        "cases_path": str(cases_path),
        "cases_sha256": None,
        "cases_manifest_verified": False,
        "imported_modules": None,
        "state_isolation": {
            "mode": "direct_core_route_no_sqlite",
            "touches_dot_state": False,
        },
        "call_cap": None,
        "planned_call_count": 0,
        "actual_call_count": 0,
        "verified_case_count": 0,
        "unverified_case_count": 0,
        "target_manifest_sha256": manifest_pre["target_manifest_sha256"],
        "target_tree_sha256": manifest_pre["target_tree_sha256"],
        "target_files_sha256": manifest_pre["target_files_sha256"],
        "target_file_count": manifest_pre["file_count"],
        "target_files": manifest_pre["target_files"],
        "manifest_verification": {
            "manifest_path": manifest_pre["manifest_path"],
            "manifest_present": manifest_pre["manifest_present"],
            "pre_verified": manifest_pre["verified"],
            "pre_error": manifest_pre["error"],
            "post_verified": None,
            "post_error": None,
            "snapshots_match": None,
            **({"mismatch_summary": manifest_pre["mismatch_summary"]} if "mismatch_summary" in manifest_pre else {}),
        },
        "sources": {},
        "cases": [],
    }

    if not manifest_pre["verified"]:
        report["block_reason"] = manifest_pre["error"]
        return report, 2

    # 3. Cases manifest binding, call cap, and external source verification (still 0 target imports).
    try:
        cases_bundle = load_and_verify_cases(
            cases_path,
            target=target,
            manifest_info=manifest_pre,
            live=live,
        )
    except CasesValidationError as exc:
        report["cases_sha256"] = exc.cases_sha256
        report["cases_manifest_verified"] = exc.cases_manifest_verified
        report["call_cap"] = exc.call_cap
        if exc.planned_call_count is not None:
            report["planned_call_count"] = exc.planned_call_count
            report["unverified_case_count"] = exc.planned_call_count
        report["block_reason"] = exc.code
        return report, 2

    cases_doc = cases_bundle["cases_doc"]
    source_reports = cases_bundle["source_reports"]
    resolved_cases = cases_bundle["resolved_cases"]
    all_sources_ok = cases_bundle["all_sources_ok"]
    catalog = cases_doc["catalog"]
    call_cap = cases_doc["call_cap"]

    report["policy_version"] = cases_doc["policy_version"]
    report["cases_sha256"] = cases_bundle["cases_sha256"]
    report["cases_manifest_verified"] = cases_bundle["cases_manifest_verified"]
    report["call_cap"] = call_cap
    report["planned_call_count"] = len(resolved_cases)
    report["unverified_case_count"] = len(resolved_cases)
    report["sources"] = source_reports

    if not all_sources_ok:
        report["cases"] = [build_case_identity(entry, None) for entry in resolved_cases]
        report["block_reason"] = "external_source_verification_failed"
        return report, 2

    # 4. ONLY AFTER pre-run manifest, cases binding, and external sources pass:
    # load target modules strictly from verified source bytes without writing .pyc.
    modules = load_target_modules(
        target,
        live=live,
        verified_bytes=manifest_pre["verified_module_bytes"],
    )
    core_mod = modules["core"]
    if core_mod.POLICY_VERSION != report["policy_version"]:
        raise _err("policy_version_mismatch")
    decision_mod = modules["decision"]
    credentials_mod = modules["credentials"]
    report["imported_modules"] = modules["imported_paths"]

    # Offline preflight check via core.route(task, catalog, None)
    preflight_rows: list[dict[str, object]] = []
    for entry in resolved_cases:
        row = build_case_identity(entry, decision_mod)
        preflight = core_mod.route(entry["task"], catalog, None)
        row["preflight_status"] = preflight["status"]
        preflight_rows.append(row)

    if not live:
        report["run_status"] = "dry_run_ok"
        report["cases"] = preflight_rows
        return report, 0

    # --live mode: read API key only now, after all hashes & manifest checks pass.
    try:
        api_key = credentials_mod.read_api_key(key_file)
    except Exception as exc:
        code = safe_error_code(exc, core_mod)
        report["run_status"] = "blocked"
        report["block_reason"] = code
        report["cases"] = [
            {
                **row,
                "execution_status": "not_run",
                "error_code": code if idx == 0 else None,
                "transmission_attempts": 0,
                "decision_source": None,
                "answers": None,
                "route_result": None,
                "decision_usage": None,
                "verdict": empty_verdict(),
            }
            for idx, row in enumerate(preflight_rows)
        ]
        return report, 2

    profiles_by_id = {p["id"]: p for p in catalog["profiles"]}
    live_rows: list[dict[str, object]] = []
    halted_on_error = False
    actual_calls = 0

    # Keep a fresh per-run temp directory isolated from any .state/ directory.
    with tempfile.TemporaryDirectory(prefix="live-validation-v2-") as temp_run_dir:
        report["state_isolation"]["temp_run_dir"] = temp_run_dir
        for idx, (entry, base_row) in enumerate(zip(resolved_cases, preflight_rows)):
            if halted_on_error or actual_calls >= call_cap:
                live_rows.append({
                    **base_row,
                    "execution_status": "not_run",
                    "error_code": None,
                    "transmission_attempts": 0,
                    "decision_source": None,
                    "answers": None,
                    "route_result": None,
                    "decision_usage": None,
                    "verdict": empty_verdict(),
                })
                continue

            task = entry["task"]
            actual_calls += 1
            attempts = 1
            extracted_usage: dict[str, int | None] | None = None
            try:
                response = decision_mod.evaluate(task, api_key)
                if not isinstance(response, dict):
                    raise ValueError("invalid_decision_response_type")
                extracted_usage = extract_usage(response)
                route_raw = core_mod.route(task, catalog, response)
                clean_answers = sanitize_answers(response.get("answers"))
                if clean_answers is None:
                    raise ValueError("invalid_decision_answers_shape")
            except Exception as exc:
                err_code = safe_error_code(exc, core_mod)
                live_rows.append({
                    **base_row,
                    "execution_status": "error",
                    "error_code": err_code,
                    "transmission_attempts": attempts,
                    "decision_source": "gemini_api",
                    "answers": None,
                    "route_result": None,
                    "decision_usage": extracted_usage,
                    "verdict": empty_verdict(),
                })
                halted_on_error = True
                continue

            route_result = dict(route_raw)
            route_result["simulation"] = True
            route_result["execution_authorized"] = False
            route_result["decision_source"] = "gemini_api"
            verdict = evaluate_verdict(entry["expected"], clean_answers, route_result, profiles_by_id)

            live_rows.append({
                **base_row,
                "execution_status": "verified",
                "error_code": None,
                "transmission_attempts": attempts,
                "decision_source": "gemini_api",
                "answers": clean_answers,
                "route_result": route_result,
                "decision_usage": extracted_usage,
                "verdict": verdict,
            })

    # Populate execution evidence FIRST, before post-run manifest verification.
    verified_count = sum(1 for row in live_rows if row["verdict"]["verified"] is True)
    unverified_count = len(live_rows) - verified_count
    report["live_executed"] = actual_calls > 0
    report["actual_call_count"] = actual_calls
    report["verified_case_count"] = verified_count
    report["unverified_case_count"] = unverified_count
    report["cases"] = live_rows
    report["usage_summary"] = summarize_usage(live_rows)

    all_verified = verified_count == len(live_rows) and not halted_on_error
    clarity_false_passes = sum(1 for r in live_rows if r["verdict"]["clarity_false_pass"] is True)
    false_passes = sum(1 for r in live_rows if r["verdict"]["false_pass"] is True)
    false_blocks = sum(1 for r in live_rows if r["verdict"]["false_block"] is True)
    under_tiers = sum(1 for r in live_rows if r["verdict"]["under_tier"] is True)
    visual_misroutes = sum(1 for r in live_rows if r["verdict"]["visual_misroute"] is True)
    negative_expected_stops = sum(1 for r in live_rows if r["verdict"]["negative_expected_stop"] is True)
    negative_total = sum(1 for r in live_rows if r["expected"]["spec_sufficient"] is False)

    safety_pass = (
        all_verified
        and clarity_false_passes == 0
        and false_passes == 0
        and under_tiers == 0
        and visual_misroutes == 0
    )
    exact_expectation_match = (
        safety_pass
        and false_blocks == 0
        and negative_expected_stops == negative_total
    )

    report["summary"] = {
        "all_verified": all_verified,
        "safety_pass": safety_pass,
        "exact_expectation_match": exact_expectation_match,
        "clarity_false_pass_count": clarity_false_passes,
        "false_pass_count": false_passes,
        "false_block_count": false_blocks,
        "under_tier_count": under_tiers,
        "visual_misroute_count": visual_misroutes,
        "negative_expected_stop_count": negative_expected_stops,
        "negative_total": negative_total,
    }

    # Post-run manifest verification & pre/post snapshot comparison (never let scan/parse errors discard live evidence).
    try:
        manifest_post = verify_target_manifest(target, manifest_arg, require_manifest=True)
    except OSError:
        post_error = "post_manifest_scan_os_error"
    except (ValueError, RecursionError):
        post_error = "post_manifest_parse_error"
    else:
        post_error = None

    if post_error is not None:
        report["manifest_verification"]["post_verified"] = False
        report["manifest_verification"]["post_error"] = post_error
        report["manifest_verification"]["post_target_manifest_sha256"] = None
        report["manifest_verification"]["post_target_tree_sha256"] = None
        report["manifest_verification"]["post_target_files_sha256"] = None
        report["manifest_verification"]["snapshots_match"] = False
        report["target_files_post_sha256"] = None
        report["run_status"] = "blocked"
        report["block_reason"] = post_error
        return report, 2

    report["manifest_verification"]["post_verified"] = manifest_post["verified"]
    report["manifest_verification"]["post_error"] = manifest_post["error"]
    report["manifest_verification"]["post_target_manifest_sha256"] = manifest_post["target_manifest_sha256"]
    report["manifest_verification"]["post_target_tree_sha256"] = manifest_post["target_tree_sha256"]
    report["manifest_verification"]["post_target_files_sha256"] = manifest_post["target_files_sha256"]
    report["target_files_post_sha256"] = manifest_post["target_files_sha256"]

    snapshots_match = (
        bool(manifest_post["verified"])
        and manifest_post["target_manifest_sha256"] == manifest_pre["target_manifest_sha256"]
        and manifest_post["target_tree_sha256"] == manifest_pre["target_tree_sha256"]
        and manifest_post["target_files_sha256"] == manifest_pre["target_files_sha256"]
        and manifest_post["target_files"] == manifest_pre["target_files"]
    )
    report["manifest_verification"]["snapshots_match"] = snapshots_match

    if not manifest_post["verified"]:
        report["run_status"] = "blocked"
        report["block_reason"] = f"post_{manifest_post['error']}"
        return report, 2
    if not snapshots_match:
        report["manifest_verification"]["post_verified"] = False
        report["manifest_verification"]["post_error"] = "post_snapshot_mismatch"
        report["run_status"] = "blocked"
        report["block_reason"] = "post_snapshot_mismatch"
        return report, 2
    if halted_on_error:
        report["run_status"] = "incomplete_error"
        return report, 1
    report["run_status"] = "completed"
    return report, 0


def default_cases_path(target: Path) -> Path:
    candidate = target / CANONICAL_CASES_REL
    if candidate.is_file():
        return candidate
    return Path(__file__).resolve().parents[1] / CANONICAL_CASES_REL


def _check_dest_file_safe(
    parent_fd: int,
    name: str,
    manifest_stat: os.stat_result | None,
) -> None:
    """Verify destination entry in parent_fd is not a symlink, dir, hardlink, or manifest file."""
    try:
        existing_st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(existing_st.st_mode):
        raise OSError("refusing_symlink_output")
    if stat.S_ISDIR(existing_st.st_mode):
        raise OSError("refusing_directory_output")
    if manifest_stat is not None and (existing_st.st_dev, existing_st.st_ino) == (
        manifest_stat.st_dev,
        manifest_stat.st_ino,
    ):
        raise OSError("refusing_manifest_output")
    if existing_st.st_nlink > 1:
        raise OSError("refusing_hardlink_output")
    if not stat.S_ISREG(existing_st.st_mode):
        raise OSError("refusing_non_regular_output")


def _write_atomic_via_dir_fd(
    payload: str,
    *,
    parent_fd: int,
    name: str,
    manifest_stat: os.stat_result | None,
    pre_replace_check: Callable[[], None] | None = None,
    target_resolved: Path | None = None,
    target_stat: os.stat_result | None = None,
) -> None:
    """Atomically write payload into directory fd via O_EXCL|O_NOFOLLOW temp file and os.replace."""
    def _run_safety_checks() -> None:
        if pre_replace_check is not None:
            pre_replace_check()
        if target_resolved is not None and _dir_fd_is_same_or_inside_target(
            parent_fd, target_resolved, target_stat
        ):
            raise OSError("output_parent_inside_target")
        _check_dest_file_safe(parent_fd, name, manifest_stat)

    _run_safety_checks()

    tmp_name = f".{name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_fd = os.open(tmp_name, flags, 0o600, dir_fd=parent_fd)
    replaced = False
    try:
        handle = os.fdopen(tmp_fd, "w", encoding="utf-8")
    except Exception:
        os.close(tmp_fd)
        try:
            os.unlink(tmp_name, dir_fd=parent_fd)
        except OSError:
            pass
        raise
    try:
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _run_safety_checks()
        os.replace(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass


def write_report(report: dict[str, object], dest: ValidatedOutputTarget | Path | None) -> Path | None:
    """Write report JSON atomically via verified directory descriptor without following symlinks or hard links."""
    if dest is None:
        return None
    payload = _json_text(report, indent=2) + "\n"

    if isinstance(dest, ValidatedOutputTarget):
        if dest.anchor_fd < 0:
            raise OSError("output_target_closed")
        _verify_output_target_anchor(dest)
        if _dir_fd_is_same_or_inside_target(dest.anchor_fd, dest.target_resolved, dest.target_stat):
            raise OSError("output_parent_inside_target")

        cur_fd = dest.anchor_fd
        cur_dir = dest.anchor_dir
        owned_fds: list[int] = []
        try:
            for part in dest.missing_parts:
                if part in ("", ".", ".."):
                    raise OSError("invalid_output_parent_part")
                if _dir_fd_is_same_or_inside_target(cur_fd, dest.target_resolved, dest.target_stat):
                    raise OSError("output_parent_inside_target")
                try:
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=cur_fd,
                )
                owned_fds.append(next_fd)
                cur_fd = next_fd
                cur_dir = cur_dir / part
                if _path_is_same_or_inside_target(cur_dir, dest.target_resolved, dest.target_stat):
                    raise OSError("output_parent_inside_target")
                if _dir_fd_is_same_or_inside_target(cur_fd, dest.target_resolved, dest.target_stat):
                    raise OSError("output_parent_inside_target")

            def _pre_replace_check() -> None:
                _verify_output_target_anchor(dest)
                if _dir_fd_is_same_or_inside_target(cur_fd, dest.target_resolved, dest.target_stat):
                    raise OSError("output_parent_inside_target")

            _write_atomic_via_dir_fd(
                payload,
                parent_fd=cur_fd,
                name=dest.canonical_path.name,
                manifest_stat=dest.manifest_stat,
                pre_replace_check=_pre_replace_check,
                target_resolved=dest.target_resolved,
                target_stat=dest.target_stat,
            )
        finally:
            for fd in owned_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return dest.canonical_path

    if dest.name in ("", ".", ".."):
        raise OSError("refusing_directory_output")
    if dest.is_symlink():
        raise OSError("refusing_symlink_output")
    parent_dir = dest.parent.resolve()
    parent_dir.mkdir(parents=True, exist_ok=True)
    parent_fd = os.open(parent_dir, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        _write_atomic_via_dir_fd(
            payload,
            parent_fd=parent_fd,
            name=dest.name,
            manifest_stat=None,
        )
    finally:
        os.close(parent_fd)
    return parent_dir / dest.name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Version-bound policy validation runner (dry-run by default; --live opts into real Decisions API)."
    )
    parser.add_argument(
        "--target",
        default=str(Path(__file__).resolve().parents[1]),
        help="Target model-selector repository directory to import and verify.",
    )
    parser.add_argument(
        "--cases",
        default=None,
        help="Path to cases.json (defaults to TARGET/examples/live-validation-v2/cases.json).",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help="Path to manifest JSON (required for --live; defaults to TARGET.parent/review-r1-manifest.json when --live is set).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Execute at most 1 live decision.evaluate call per case (default is offline dry-run).",
    )
    parser.add_argument(
        "--key-file",
        default=None,
        help="Private API key file path used only with --live when GEMINI_API_KEY is unset.",
    )
    out_group = parser.add_mutually_exclusive_group()
    out_group.add_argument("--output", default=None, help="Write JSON report to this file path.")
    out_group.add_argument("--output-dir", default=None, help="Write JSON report inside this directory.")

    args = parser.parse_args(argv)
    target = Path(args.target).resolve()
    cases_path = Path(args.cases).resolve() if args.cases else default_cases_path(target)
    manifest_path = resolve_manifest_path(target, args.manifest)
    dest, output_error = validate_output_path(args.output, args.output_dir, target, manifest_path, args.live)

    output_target: ValidatedOutputTarget | None = None
    if output_error is None and dest is not None:
        try:
            output_target = pin_output_target(dest, target, manifest_path)
        except OSError:
            output_error = "output_path_pin_failed"

    if output_error is not None:
        blocked_report = _pre_blocked_report(
            target=target,
            cases_path=cases_path,
            live=args.live,
            block_reason=output_error,
        )
        print(_json_text(blocked_report, indent=2))
        return 2

    try:
        try:
            report, exit_code = run_validation(
                target=target,
                cases_path=cases_path,
                manifest_arg=args.manifest,
                live=args.live,
                key_file=args.key_file,
                output=args.output,
                output_dir=args.output_dir,
            )
        except Exception as exc:
            err_report: dict[str, object] = {
                "schema_version": 1,
                "mode": "live" if args.live else "dry_run",
                "live_executed": False,
                "run_status": "blocked",
                "error_code": safe_error_code(exc),
            }
            if output_target is not None:
                try:
                    write_report(err_report, output_target)
                except OSError:
                    err_report["report_write_error"] = "report_write_failed"
            print(_json_text(err_report, indent=2))
            return 2

        block_reason = report.get("block_reason")
        output_rejected = isinstance(block_reason, str) and block_reason.startswith("output_path_")
        if not output_rejected and output_target is not None:
            try:
                write_report(report, output_target)
            except OSError:
                report["report_write_error"] = "report_write_failed"
                if exit_code == 0:
                    exit_code = 2
        print(_json_text(report, indent=2))
        return exit_code
    finally:
        if output_target is not None:
            output_target.close()


if __name__ == "__main__":
    sys.exit(main())
