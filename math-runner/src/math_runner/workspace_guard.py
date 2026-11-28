"""SHA-256 repository write-boundary snapshot, violation detection, and atomic rollback."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import subprocess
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


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            h.update(chunk)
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
    capture_backups: bool = True,
) -> tuple[dict[str, FileEntry], frozenset[str]]:
    entries: dict[str, FileEntry] = {}
    dirs_seen: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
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
            try:
                st = fpath.stat(follow_symlinks=False)
            except OSError:
                continue
            if not (st.st_mode & 0o100000):  # regular files only
                continue
            if capture_backups and st.st_size <= MAX_INLINE_BACKUP_BYTES:
                raw = fpath.read_bytes()
                digest = sha256_bytes(raw)
                comp = zlib.compress(raw, level=1)
            else:
                digest = sha256_file(fpath)
                comp = None
            entries[rel] = FileEntry(
                rel_path=rel,
                is_symlink=False,
                sha256=digest,
                mode=st.st_mode & 0o777,
                size=st.st_size,
                compressed_bytes=comp,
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

    entries, existing_dirs = _scan_repo(resolved_repo, excluded_abs, capture_backups=True)
    git_head = _read_git_head(resolved_repo)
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
    )


def _restore_entry(repo_root: Path, entry: FileEntry, git_head: str | None) -> str | None:
    dest = repo_root / entry.rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if dest.exists() or dest.is_symlink():
            dest.unlink()
        if entry.is_symlink:
            assert entry.symlink_target is not None
            os.symlink(entry.symlink_target, dest)
            return None
        if entry.compressed_bytes is not None:
            raw = zlib.decompress(entry.compressed_bytes)
            dest.write_bytes(raw)
            os.chmod(dest, entry.mode)
            return None
        if git_head is not None:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "show", f"{git_head}:{entry.rel_path}"],
                capture_output=True,
                check=False,
            )
            if proc.returncode == 0:
                dest.write_bytes(proc.stdout)
                os.chmod(dest, entry.mode)
                return None
        return f"unable_to_restore_large_file:{entry.rel_path}"
    except OSError as exc:
        return f"restore_error:{entry.rel_path}:{exc}"


def verify_and_rollback_if_violated(snapshot: WorkspaceSnapshot) -> BoundaryCheckResult:
    """Verify only `snapshot.target_file` changed; if any other file changed, atomically roll back."""
    after_entries, after_dirs = _scan_repo(
        snapshot.repo_root,
        snapshot.excluded_abs_paths,
        capture_backups=False,
    )
    after_git_head = _read_git_head(snapshot.repo_root)
    git_head_changed = (
        snapshot.git_head is not None
        and after_git_head is not None
        and snapshot.git_head != after_git_head
    )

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
        if b.is_symlink != a.is_symlink or b.sha256 != a.sha256:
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
        err = _restore_entry(snapshot.repo_root, snapshot.entries[rel], snapshot.git_head)
        if err:
            rollback_errors.append(err)

    # 3. Also roll back target_file to pre-step bytes so a violating step leaves zero partial edits
    try:
        if snapshot.target_existed and snapshot.target_compressed is not None:
            snapshot.target_file.parent.mkdir(parents=True, exist_ok=True)
            snapshot.target_file.write_bytes(zlib.decompress(snapshot.target_compressed))
            if snapshot.target_mode is not None:
                os.chmod(snapshot.target_file, snapshot.target_mode)
            target_sha_after = snapshot.target_sha256
        elif not snapshot.target_existed and (snapshot.target_file.exists() or snapshot.target_file.is_symlink()):
            snapshot.target_file.unlink()
            target_sha_after = None
    except OSError as exc:
        rollback_errors.append(f"target_restore_failed:{exc}")

    return BoundaryCheckResult(
        ok=False,
        target_changed=False,
        target_sha256_after=target_sha_after,
        created_outside_target=created_outside,
        modified_outside_target=modified_outside,
        deleted_outside_target=deleted_outside,
        git_head_changed=git_head_changed,
        rolled_back=not rollback_errors,
        rollback_errors=rollback_errors,
    )
