"""SHA-256 repository write-boundary snapshot, violation detection, and atomic rollback."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO
import zlib

SKIP_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "node_modules",
})
SKIP_FILES = frozenset({".DS_Store"})
MAX_INLINE_BACKUP_BYTES = 8 * 1024 * 1024


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, *, copy_to: BinaryIO | None = None) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            h.update(chunk)
            if copy_to is not None:
                copy_to.write(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class FileEntry:
    rel_path: str
    is_symlink: bool
    sha256: str
    mode: int
    size: int
    compressed_bytes: bytes | None = None
    symlink_target: str | None = None
    backup_offset: int | None = None


@dataclass(frozen=True)
class WorkspaceSnapshot:
    repo_root: Path
    target_file: Path
    target_rel_path: str | None
    target_existed: bool
    target_sha256: str | None
    target_mode: int | None
    target_compressed: bytes | None
    entries: dict[str, FileEntry]
    existing_dirs: frozenset[str]
    git_head: str | None
    excluded_abs_paths: frozenset[Path]
    large_files: BinaryIO

    def close(self) -> None:
        self.large_files.close()


@dataclass(frozen=True)
class BoundaryCheckResult:
    ok: bool
    target_changed: bool
    target_sha256_after: str | None
    created_outside_target: list[str]
    modified_outside_target: list[str]
    deleted_outside_target: list[str]
    git_head_changed: bool
    rolled_back: bool
    rollback_errors: list[str]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "target_changed": self.target_changed,
            "target_sha256_after": self.target_sha256_after,
            "created_outside_target": list(self.created_outside_target),
            "modified_outside_target": list(self.modified_outside_target),
            "deleted_outside_target": list(self.deleted_outside_target),
            "git_head_changed": self.git_head_changed,
            "rolled_back": self.rolled_back,
            "rollback_errors": list(self.rollback_errors),
        }


def _read_git_head(repo_root: Path) -> str | None:
    if not (repo_root / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return proc.stdout.strip() or None
    return None


def _is_excluded(path: Path, excluded_abs: frozenset[Path]) -> bool:
    resolved = path.resolve() if not path.is_symlink() else (path.parent.resolve() / path.name)
    for ex in excluded_abs:
        if resolved == ex or ex in resolved.parents:
            return True
    return False


def _scan_repo(
    repo_root: Path,
    excluded_abs: frozenset[Path],
    *,
    archive: BinaryIO | None = None,
) -> tuple[dict[str, FileEntry], frozenset[str]]:
    def scan_error(error: OSError) -> None:
        # An unreadable folder must not look empty on either side of a rollback.
        raise error

    entries: dict[str, FileEntry] = {}
    dirs_seen: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False, onerror=scan_error):
        cur_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in SKIP_DIRS:
                continue
            dpath = cur_dir / d
            if _is_excluded(dpath, excluded_abs):
                continue
            rel_d = dpath.relative_to(repo_root).as_posix()
            if dpath.is_symlink():
                target = os.readlink(dpath)
                entries[rel_d] = FileEntry(
                    rel_path=rel_d,
                    is_symlink=True,
                    sha256=sha256_bytes(target.encode("utf-8", errors="surrogateescape")),
                    mode=0o777,
                    size=len(target),
                    symlink_target=target,
                )
                continue
            dirs_seen.add(rel_d)
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if fname in SKIP_FILES:
                continue
            fpath = cur_dir / fname
            if _is_excluded(fpath, excluded_abs):
                continue
            rel = fpath.relative_to(repo_root).as_posix()
            if fpath.is_symlink():
                target = os.readlink(fpath)
                entries[rel] = FileEntry(
                    rel_path=rel,
                    is_symlink=True,
                    sha256=sha256_bytes(target.encode("utf-8", errors="surrogateescape")),
                    mode=0o777,
                    size=len(target),
                    symlink_target=target,
                )
                continue
            st = fpath.stat(follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                continue
            offset = None
            if archive is not None and st.st_size <= MAX_INLINE_BACKUP_BYTES:
                raw = fpath.read_bytes()
                digest = sha256_bytes(raw)
                comp = zlib.compress(raw, level=1)
            else:
                # Save the exact pre-step bytes, including dirty and untracked
                # large files, in a single private, disk-backed temporary file.
                if archive is not None:
                    offset = archive.tell()
                digest = sha256_file(fpath, copy_to=archive)
                comp = None
            if archive is not None:
                after = fpath.stat(follow_symlinks=False)
                if (not os.path.samestat(st, after) or after.st_size != st.st_size
                        or after.st_mtime_ns != st.st_mtime_ns or after.st_mode != st.st_mode):
                    raise OSError(f"File changed during snapshot: {rel}")
            entries[rel] = FileEntry(
                rel_path=rel,
                is_symlink=False,
                sha256=digest,
                mode=st.st_mode & 0o777,
                size=st.st_size,
                compressed_bytes=comp,
                backup_offset=offset,
            )
    return entries, frozenset(dirs_seen)


def capture_workspace_snapshot(
    repo_root: Path,
    target_file: Path,
    *,
    excluded_paths: list[Path] | None = None,
) -> WorkspaceSnapshot:
    resolved_repo = repo_root.resolve()
    resolved_target = target_file.resolve() if target_file.exists() else (target_file.parent.resolve() / target_file.name)
    excluded_abs = frozenset(p.resolve() for p in (excluded_paths or []))

    try:
        target_rel = resolved_target.relative_to(resolved_repo).as_posix()
    except ValueError:
        target_rel = None

    if resolved_target.is_file() and not resolved_target.is_symlink():
        raw_target = resolved_target.read_bytes()
        target_existed = True
        target_sha = sha256_bytes(raw_target)
        target_mode = resolved_target.stat().st_mode & 0o777
        target_comp = zlib.compress(raw_target, level=1)
    else:
        target_existed = False
        target_sha = None
        target_mode = None
        target_comp = None

    git_head = _read_git_head(resolved_repo)
    archive = TemporaryFile(mode="w+b")
    try:
        entries, existing_dirs = _scan_repo(resolved_repo, excluded_abs, archive=archive)
        archive.flush()
    except BaseException:
        archive.close()
        raise
    return WorkspaceSnapshot(
        repo_root=resolved_repo,
        target_file=resolved_target,
        target_rel_path=target_rel,
        target_existed=target_existed,
        target_sha256=target_sha,
        target_mode=target_mode,
        target_compressed=target_comp,
        entries=entries,
        existing_dirs=existing_dirs,
        git_head=git_head,
        excluded_abs_paths=excluded_abs,
        large_files=archive,
    )


def _restore_entry(dest: Path, entry: FileEntry, archive: BinaryIO) -> str | None:
    try:
        if dest.parent.resolve() != dest.parent:
            raise OSError("parent directory changed")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".restore-", dir=dest.parent) as temp:
            stage = Path(temp) / "file"
            if entry.is_symlink:
                assert entry.symlink_target is not None
                os.symlink(entry.symlink_target, stage)
            else:
                with stage.open("xb") as out:
                    if entry.compressed_bytes is not None:
                        out.write(zlib.decompress(entry.compressed_bytes))
                    elif entry.backup_offset is not None:
                        archive.seek(entry.backup_offset)
                        remaining = entry.size
                        while remaining:
                            chunk = archive.read(min(remaining, 65536))
                            if not chunk:
                                raise OSError("incomplete snapshot")
                            out.write(chunk)
                            remaining -= len(chunk)
                    else:
                        raise OSError("missing snapshot")
                    out.flush()
                    os.fsync(out.fileno())
                if sha256_file(stage) != entry.sha256:
                    raise OSError("snapshot hash mismatch")
                os.chmod(stage, entry.mode)
            os.replace(stage, dest)
        return None
    except (OSError, zlib.error) as exc:
        return f"restore_error:{entry.rel_path}:{exc}"


def verify_and_rollback_if_violated(snapshot: WorkspaceSnapshot) -> BoundaryCheckResult:
    """Consume the snapshot and restore each affected file by atomic replacement."""
    try:
        return _verify(snapshot)
    finally:
        snapshot.close()


def _verify(snapshot: WorkspaceSnapshot) -> BoundaryCheckResult:
    after_entries, after_dirs = _scan_repo(
        snapshot.repo_root,
        snapshot.excluded_abs_paths,
    )
    after_git_head = _read_git_head(snapshot.repo_root)
    git_head_changed = snapshot.git_head != after_git_head

    created_outside: list[str] = []
    modified_outside: list[str] = []
    deleted_outside: list[str] = []

    before_keys = set(snapshot.entries.keys())
    after_keys = set(after_entries.keys())

    for rel in sorted(after_keys - before_keys):
        if rel == snapshot.target_rel_path:
            continue
        created_outside.append(rel)

    for rel in sorted(before_keys - after_keys):
        if rel == snapshot.target_rel_path:
            continue
        deleted_outside.append(rel)

    for rel in sorted(before_keys & after_keys):
        if rel == snapshot.target_rel_path:
            continue
        b = snapshot.entries[rel]
        a = after_entries[rel]
        if b.is_symlink != a.is_symlink or b.sha256 != a.sha256 or b.mode != a.mode:
            modified_outside.append(rel)

    # Check target_file status
    if snapshot.target_file.is_file() and not snapshot.target_file.is_symlink():
        target_sha_after = sha256_file(snapshot.target_file)
    else:
        target_sha_after = None

    target_changed = target_sha_after != snapshot.target_sha256

    has_violation = bool(created_outside or modified_outside or deleted_outside or git_head_changed)
    if not has_violation:
        return BoundaryCheckResult(
            ok=True,
            target_changed=target_changed,
            target_sha256_after=target_sha_after,
            created_outside_target=[],
            modified_outside_target=[],
            deleted_outside_target=[],
            git_head_changed=False,
            rolled_back=False,
            rollback_errors=[],
        )

    rollback_errors: list[str] = []
    if git_head_changed:
        # Restoring working files does not restore repository history.
        rollback_errors.append("git_head_changed")

    # 1. Remove newly created rogue files via Path.unlink() (never `rm`)
    for rel in created_outside:
        rogue = snapshot.repo_root / rel
        try:
            if rogue.exists() or rogue.is_symlink():
                rogue.unlink()
        except OSError as exc:
            rollback_errors.append(f"unlink_failed:{rel}:{exc}")

    # Remove newly created empty directories deepest-first
    new_dirs = sorted(after_dirs - snapshot.existing_dirs, key=lambda s: s.count("/"), reverse=True)
    for rel_d in new_dirs:
        dpath = snapshot.repo_root / rel_d
        try:
            if dpath.is_dir() and not any(dpath.iterdir()):
                dpath.rmdir()
        except OSError:
            pass

    # 2. Restore modified and deleted non-target files
    for rel in (*modified_outside, *deleted_outside):
        err = _restore_entry(snapshot.repo_root / rel, snapshot.entries[rel], snapshot.large_files)
        if err:
            rollback_errors.append(err)

    # 3. Also roll back target_file to pre-step bytes so a violating step leaves zero partial edits
    try:
        if snapshot.target_existed and snapshot.target_compressed is not None:
            assert snapshot.target_sha256 is not None and snapshot.target_mode is not None
            entry = FileEntry(snapshot.target_file.name, False, snapshot.target_sha256,
                              snapshot.target_mode, 0, snapshot.target_compressed)
            err = _restore_entry(snapshot.target_file, entry, snapshot.large_files)
            if err:
                rollback_errors.append(err)
            else:
                target_sha_after = snapshot.target_sha256
        elif not snapshot.target_existed and (snapshot.target_file.exists() or snapshot.target_file.is_symlink()):
            snapshot.target_file.unlink()
            target_sha_after = None
    except OSError as exc:
        rollback_errors.append(f"target_restore_failed:{exc}")

    return BoundaryCheckResult(
        ok=False,
        target_changed=target_sha_after != snapshot.target_sha256,
        target_sha256_after=target_sha_after,
        created_outside_target=created_outside,
        modified_outside_target=modified_outside,
        deleted_outside_target=deleted_outside,
        git_head_changed=git_head_changed,
        rolled_back=not rollback_errors,
        rollback_errors=rollback_errors,
    )
