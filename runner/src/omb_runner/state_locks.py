"""Single symlink-safe owner for `<state_dir>/locks` creation."""
from pathlib import Path


def ensure_locks_dir(state_dir) -> Path:
    """Create (if needed) and return the locks dir, refusing a symlink at any step."""
    locks = Path(state_dir) / "locks"
    if locks.is_symlink():
        raise OSError(f"refusing symlink locks directory: {locks}")
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    if locks.is_symlink():
        raise OSError(f"refusing symlink locks directory: {locks}")
    return locks
