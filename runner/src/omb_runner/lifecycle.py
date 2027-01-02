"""Artifact garbage collection and stalled-run recovery for omb-runner."""
import os
from pathlib import Path
import sqlite3
import time

from . import __version__
from .config import RunnerConfig
from . import store


def _is_within_root(path: Path, root_resolved: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return resolved != root_resolved and resolved.is_relative_to(root_resolved)


def _safe_tree_size(path: Path) -> int:
    """Return total byte size under path without following symlinks."""
    if path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.lstat().st_size
        except OSError:
            return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
        dp = Path(dirpath)
        # Never descend into symlinked directories.
        dirnames[:] = [d for d in dirnames if not (dp / d).is_symlink()]
        for fname in filenames:
            fp = dp / fname
            if fp.is_symlink():
                continue
            try:
                total += fp.lstat().st_size
            except OSError:
                pass
    return total


def _contains_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    if not path.is_dir():
        return False
    for dirpath, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
        dp = Path(dirpath)
        for name in dirnames:
            if (dp / name).is_symlink():
                return True
        for name in filenames:
            if (dp / name).is_symlink():
                return True
    return False


def _safe_remove_path(path: Path, runs_root_resolved: Path) -> None:
    """Remove a file or directory strictly inside runs_root_resolved, refusing symlinks."""
    if path.is_symlink():
        raise store.StoreError(f"refusing to delete symlink: {path}")
    if not _is_within_root(path, runs_root_resolved):
        raise store.StoreError(f"refusing to delete path outside runs root: {path}")
    if path.is_file():
        path.unlink()
        return
    if not path.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(path, topdown=False, followlinks=False):
        dp = Path(dirpath)
        for fname in filenames:
            fp = dp / fname
            if fp.is_symlink():
                raise store.StoreError(f"refusing to delete symlink: {fp}")
            fp.unlink()
        for dname in dirnames:
            sub = dp / dname
            if sub.is_symlink():
                raise store.StoreError(f"refusing to delete symlink: {sub}")
            sub.rmdir()
    path.rmdir()


def gc_runs(
    conn: sqlite3.Connection,
    config: RunnerConfig,
    *,
    older_than_days: int = 14,
    include_states: tuple[str, ...] = ("DONE", "BLOCKED", "FAILED", "CANCELLED"),
    prune_gui_artifacts_only: bool = False,
    keep_reports: bool = True,
    dry_run: bool = False,
    now: int | None = None,
) -> dict:
    """Prune old terminal run directories or heavy GUI artifacts safely."""
    if older_than_days < 0:
        raise ValueError(f"older_than_days must be >= 0, got {older_than_days!r}")

    ts = int(time.time()) if now is None else int(now)
    cutoff = ts - int(older_than_days) * 86400
    allowed_states = set(include_states)

    if config.state_dir.is_symlink():
        raise store.StoreError("refusing symlink state_dir")
    runs_root = config.state_dir / "runs"
    if runs_root.is_symlink():
        raise store.StoreError("refusing symlink runs directory")

    reclaimed_bytes = 0
    pruned_runs: list[str] = []
    pruned_paths: list[str] = []
    skipped_runs: list[dict] = []

    if not runs_root.exists() or not runs_root.is_dir():
        return {
            "schema_version": 1,
            "tool_version": __version__,
            "dry_run": bool(dry_run),
            "older_than_days": int(older_than_days),
            "prune_gui_artifacts_only": bool(prune_gui_artifacts_only),
            "keep_reports": bool(keep_reports),
            "reclaimed_bytes": 0,
            "pruned_runs": [],
            "pruned_paths": [],
            "skipped_runs": [],
        }

    runs_root_resolved = runs_root.resolve()

    for run in store.list_runs(conn):
        run_id = run["run_id"]
        if run["state"] not in allowed_states:
            continue

        if "/" in run_id or "\\" in run_id or run_id in (".", ".."):
            skipped_runs.append({"run_id": run_id, "reason": "invalid_run_id"})
            continue

        run_dir = runs_root / run_id
        if run_dir.is_symlink():
            skipped_runs.append({"run_id": run_id, "reason": "symlink_refused"})
            continue
        if not run_dir.exists():
            continue
        if not run_dir.is_dir():
            skipped_runs.append({"run_id": run_id, "reason": "not_a_directory"})
            continue
        if not _is_within_root(run_dir, runs_root_resolved):
            skipped_runs.append({"run_id": run_id, "reason": "path_outside_runs_root"})
            continue

        run_ts = int(run.get("updated_at") or run.get("created_at") or 0)
        if not prune_gui_artifacts_only and run_ts > cutoff:
            continue

        targets: list[Path] = []
        if prune_gui_artifacts_only:
            for child in sorted(run_dir.iterdir(), key=lambda p: p.name):
                if child.name == "reports":
                    # Refuse a link even when it points into another run under runs_root.
                    if child.is_symlink():
                        skipped_runs.append({"run_id": run_id, "path": str(child), "reason": "symlink_refused"})
                        continue
                    child = child / "gui-artifacts"
                    if not child.is_symlink() and not child.is_dir():
                        continue
                elif not child.name.startswith("gui-artifacts-"):
                    continue
                if _contains_symlink(child):
                    skipped_runs.append({"run_id": run_id, "path": str(child), "reason": "symlink_refused"})
                    continue
                if not _is_within_root(child, runs_root_resolved):
                    skipped_runs.append({"run_id": run_id, "path": str(child), "reason": "path_outside_runs_root"})
                    continue
                targets.append(child)
        elif keep_reports:
            for child in sorted(run_dir.iterdir(), key=lambda p: p.name):
                if child.name == "reports":
                    continue
                if child.is_symlink() or _contains_symlink(child):
                    skipped_runs.append(
                        {"run_id": run_id, "path": str(child), "reason": "symlink_refused"}
                    )
                    continue
                if not _is_within_root(child, runs_root_resolved):
                    skipped_runs.append(
                        {"run_id": run_id, "path": str(child), "reason": "path_outside_runs_root"}
                    )
                    continue
                targets.append(child)
        else:
            if _contains_symlink(run_dir):
                skipped_runs.append(
                    {"run_id": run_id, "path": str(run_dir), "reason": "symlink_refused"}
                )
                continue
            targets.append(run_dir)

        if not targets:
            continue

        run_pruned = False
        for target in targets:
            size = _safe_tree_size(target)
            if not dry_run:
                _safe_remove_path(target, runs_root_resolved)
            reclaimed_bytes += size
            pruned_paths.append(str(target))
            run_pruned = True

        if run_pruned:
            pruned_runs.append(run_id)

    return {
        "schema_version": 1,
        "tool_version": __version__,
        "dry_run": bool(dry_run),
        "older_than_days": int(older_than_days),
        "prune_gui_artifacts_only": bool(prune_gui_artifacts_only),
        "keep_reports": bool(keep_reports),
        "reclaimed_bytes": reclaimed_bytes,
        "pruned_runs": pruned_runs,
        "pruned_paths": pruned_paths,
        "skipped_runs": skipped_runs,
    }


def find_stalled_runs(
    conn: sqlite3.Connection,
    *,
    now: int | None = None,
    stale_after_sec: int = 300,
) -> list[dict]:
    """Return active runs whose owner PID is dead or heartbeat/updated_at is stale."""
    ts = int(time.time()) if now is None else int(now)
    return [
        run
        for run in store.list_runs(conn)
        if store.is_run_stalled(run, now=ts, stale_after_sec=stale_after_sec)
    ]


def recover_stalled_runs(
    conn: sqlite3.Connection,
    config: RunnerConfig,
    *,
    action: str = "cancel",
    run_id: str | None = None,
    stale_after_sec: int = 300,
    dry_run: bool = False,
    now: int | None = None,
) -> dict:
    """Recover stalled active runs by cancelling them or marking them BLOCKED."""
    if action not in ("cancel", "mark-blocked"):
        raise ValueError(f"unsupported recover action: {action!r}")
    if stale_after_sec < 0:
        raise ValueError(f"stale_after_sec must be >= 0, got {stale_after_sec!r}")

    ts = int(time.time()) if now is None else int(now)
    next_state = "CANCELLED" if action == "cancel" else "BLOCKED"
    reason = "stalled_owner_dead"

    recovered: list[dict] = []
    skipped: list[dict] = []

    if run_id is not None:
        run = store.load_run(conn, run_id)
        if not store.is_run_stalled(run, now=ts, stale_after_sec=stale_after_sec):
            skipped.append(
                {
                    "run_id": run_id,
                    "state": run["state"],
                    "reason": "not_stalled",
                }
            )
            candidates = []
        else:
            candidates = [run]
    else:
        candidates = find_stalled_runs(conn, now=ts, stale_after_sec=stale_after_sec)

    for run in candidates:
        entry = {
            "run_id": run["run_id"],
            "from_state": run["state"],
            "to_state": next_state,
            "owner_pid": run.get("owner_pid"),
            "heartbeat_at": run.get("heartbeat_at"),
            "reason": reason,
        }
        if not dry_run:
            ctx = dict(run.get("context") or {})
            ctx["recovery_reason"] = reason
            try:
                store.commit_step(
                    conn,
                    run["run_id"],
                    expected_run=run,
                    raise_on_mismatch=True,
                    next_state=next_state,
                    reason=reason,
                    context=ctx,
                    now=ts,
                )
            except store.StateConflictError as exc:
                # A racing operator may have made the same state transition.
                skipped.append({"run_id": run["run_id"], "state": exc.actual_state,
                                "reason": "run_changed"})
                continue
        recovered.append(entry)

    return {
        "schema_version": 1,
        "tool_version": __version__,
        "action": action,
        "dry_run": bool(dry_run),
        "stale_after_sec": int(stale_after_sec),
        "recovered_count": len(recovered),
        "recovered": recovered,
        "skipped": skipped,
    }
