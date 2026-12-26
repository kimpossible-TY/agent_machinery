"""Shared archive loader for the offline replay scripts.

Both replay scripts read a private validation archive (inputs.json plus
gzipped .typ sources) and, in the tool-introduction replay, manuscript
sources under a study root. The manifest fields in that archive are
data, not trusted paths: a tampered archive must not be able to read
files outside the supplied root, follow a symlink out of it, or feed
arbitrary files to the live reader-check. Every read therefore

* rejects absolute paths and ``..`` components in manifest-supplied
  parts,
* rejects any symlink component below the (user-supplied) root,
* requires the resolved target to stay inside the resolved root, and
* opens the final file with ``O_NOFOLLOW`` and requires a regular file.

All text I/O is explicit UTF-8 so behaviour does not depend on the
process locale.
"""
import gzip
import hashlib
import json
import os
from pathlib import Path
import stat
import zlib


class ArchiveError(ValueError):
    """A manifest-supplied path or archive member failed validation."""


def _resolved_root(root):
    path = Path(root)
    try:
        if not path.is_dir():
            raise ArchiveError(f"Root is not an existing directory: {path}")
        return path.resolve()
    except ArchiveError:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise ArchiveError(
            f"Root is not an existing directory: {path}: {error}") from error


def resolved_root(root):
    """Resolve ``root`` to an existing directory or raise ``ArchiveError``."""
    return _resolved_root(root)


def _check_relative_parts(parts):
    for part in parts:
        if not isinstance(part, str) or not part or "\x00" in part:
            raise ArchiveError(f"Invalid archive path component: {part!r}")
        path = Path(part)
        if path.is_absolute() or ".." in path.parts:
            raise ArchiveError(f"Archive path escapes its root: {part!r}")


def _contained(root, parts):
    """Join ``parts`` onto the resolved ``root`` with containment checks."""
    root = _resolved_root(root)
    _check_relative_parts(parts)
    current = root
    try:
        for part in parts:
            for component in Path(part).parts:
                current = current / component
                if current.is_symlink():
                    raise ArchiveError(f"Symlink inside archive root: {current}")
        resolved = current.resolve()
    except ArchiveError:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise ArchiveError(
            f"Cannot resolve archive path {parts!r}: {error}") from error
    if not resolved.is_relative_to(root):
        raise ArchiveError(f"Archive path escapes its root: {parts!r}")
    return current


def _read_regular_bytes(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise ArchiveError(f"Cannot open archive file {path}: {error}") from error
    try:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ArchiveError(f"Expected a regular file: {path}")
            with os.fdopen(fd, "rb") as stream:
                fd = None
                return stream.read()
        except OSError as error:
            raise ArchiveError(f"Cannot read archive file {path}: {error}") from error
    finally:
        if fd is not None:
            os.close(fd)


def validate_output_file(path):
    """Preflight an explicit output path before any paid/live work.

    Rejects directory, symlink, non-regular, and unwritable existing
    paths as well as an unwritable parent directory.
    """
    path = Path(path)
    parent = path.parent if str(path.parent) else Path(".")
    try:
        parent_stat = os.stat(parent)
    except OSError as error:
        raise ArchiveError(
            f"--output parent must be an existing writable directory: {parent}: {error}"
        ) from error
    if (not stat.S_ISDIR(parent_stat.st_mode)
            or not (stat.S_IMODE(parent_stat.st_mode) & 0o222)
            or not os.access(parent, os.W_OK | os.X_OK)):
        raise ArchiveError(
            f"--output parent must be an existing writable directory: {parent}")
    try:
        target_stat = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as error:
        raise ArchiveError(f"Cannot inspect --output path {path}: {error}") from error
    if stat.S_ISLNK(target_stat.st_mode):
        raise ArchiveError(f"--output must not be a symlink: {path}")
    if not stat.S_ISREG(target_stat.st_mode):
        raise ArchiveError(f"--output must be a regular file: {path}")
    if (not (stat.S_IMODE(target_stat.st_mode) & 0o222)
            or not os.access(path, os.W_OK)):
        raise ArchiveError(f"--output file is not writable: {path}")


def write_output_text(path, text):
    """Write UTF-8 text to a regular output file without following symlinks."""
    path = Path(path)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_TRUNC
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        raise ArchiveError(f"Cannot open --output file {path}: {error}") from error
    try:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ArchiveError(f"--output must be a regular file: {path}")
            with os.fdopen(fd, "wb") as stream:
                fd = None
                stream.write(text.encode("utf-8"))
        except OSError as error:
            raise ArchiveError(f"Cannot write --output file {path}: {error}") from error
    finally:
        if fd is not None:
            os.close(fd)


def read_bytes(root, *parts):
    return _read_regular_bytes(_contained(root, parts))


def read_text(root, *parts):
    try:
        return read_bytes(root, *parts).decode("utf-8")
    except UnicodeDecodeError as error:
        raise ArchiveError(f"Archive file is not valid UTF-8: {error}") from error


def load_json(root, *parts):
    return json.loads(read_text(root, *parts))


def bare_typ_name(name):
    """Return ``name`` if it is a bare ``.typ`` file name, else reject it."""
    if (not isinstance(name, str) or not name or name in (".", "..")
            or Path(name).name != name or "/" in name or "\\" in name
            or not name.endswith(".typ") or len(name) <= len(".typ")):
        raise ArchiveError(f"Expected a bare Typst file name: {name!r}")
    return name


def load_gz_text(root, file_name, *prefix_parts):
    """Load and UTF-8-decode ``<file_name>.gz`` from inside ``root``."""
    name = bare_typ_name(file_name)
    try:
        return gzip.decompress(read_bytes(root, *prefix_parts, name + ".gz")).decode("utf-8")
    except (OSError, EOFError, UnicodeDecodeError, zlib.error) as error:
        raise ArchiveError(f"Cannot decode archived source {name!r}: {error}") from error


def variant_candidate(source, item, variant):
    """Substitute one variant into ``source``; the passage must be unique."""
    old = item["old"]
    if not isinstance(old, str) or not old or source.count(old) != 1:
        raise ArchiveError("Expected a unique source passage")
    variants = item["variants"]
    if not isinstance(variants, dict):
        raise ArchiveError("Expected a mapping of variants")
    replacement = variants[variant]
    if not isinstance(replacement, str):
        raise ArchiveError("Expected a string variant replacement")
    return source.replace(old, replacement)


def contained_study_path(study, *parts):
    """Resolve a path below ``study`` using the shared containment policy.

    The target need not exist (offline archive checks may refer to a
    manuscript directory that is absent locally), but any symlink
    component below the study root or any escape from it is rejected.
    """
    return _contained(study, parts)


def read_study_source(study, book, file_name):
    """Read a ``.typ`` source below ``study/book``; return ``(text, book_dir)``.

    ``book`` and ``file_name`` come from the archive manifest, so both
    must be relative, stay inside the study root after resolution, and
    traverse no symlink below that root. The file must be a ``.typ``.
    """
    if (not isinstance(file_name, str) or not file_name.endswith(".typ")
            or len(Path(file_name).name) <= len(".typ")):
        raise ArchiveError(f"Expected a Typst file name: {file_name!r}")
    book_dir = contained_study_path(study, book)
    try:
        is_dir = book_dir.is_dir()
    except (OSError, RuntimeError, ValueError) as error:
        raise ArchiveError(
            f"Cannot inspect book directory {book!r}: {error}") from error
    if not is_dir:
        raise ArchiveError(f"Book directory does not exist: {book!r}")
    target = contained_study_path(study, book, file_name)
    try:
        return _read_regular_bytes(target).decode("utf-8"), book_dir
    except UnicodeDecodeError as error:
        raise ArchiveError(f"Study source is not valid UTF-8: {error}") from error


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def linter_bin():
    """Reader-check executable, honouring MATH_RUNNER_MATH_LINTER_BIN."""
    override = os.environ.get("MATH_RUNNER_MATH_LINTER_BIN", "")
    return override.strip() or "math-agent-linter"
