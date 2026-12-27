"""Paths shared by dispatch, systemd installation, and the VM idle fence."""
import os
from pathlib import Path
import re
import stat

VM_MACHINERY_ROOT_FILE = Path("/etc/omb-runner/machinery-root")
_MAX_PERSISTED_ROOT_BYTES = 4096


class InvalidMachineryRootError(ValueError):
    """Raised when a configured or persisted VM machinery root is invalid."""


def normalize_remote_directory(value: str, *, min_parts: int = 3) -> Path | None:
    """Normalize lexically without consulting the host filesystem."""
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", value):
        return None
    root = Path("/" + value.lstrip("/"))
    if ".." in root.parts or len(root.parts) < min_parts:
        return None
    return root


def resolve_vm_state_dir(
    *,
    home_dir: str | None = None,
    persisted_file: Path | None = None,
    environ: dict[str, str] | None = None,
) -> Path | None:
    """Resolve <machinery_root>/runner/state under the single VM fence contract.

    Discovery order:
    1. ``OMB_REMOTE_MACHINERY_ROOT`` env var (explicit custom root).
    2. Persisted root file (default ``VM_MACHINERY_ROOT_FILE``), read
       atomically with ``O_NOFOLLOW | O_NONBLOCK``, ``S_ISREG`` check, and
       4096-byte cap. Only a missing or empty file falls through to
       ``home_dir``.
    3. ``<home_dir>/Developer/agent_machinery`` when ``home_dir`` is given.

    Raises ``InvalidMachineryRootError`` on any symlink, non-regular,
    oversized, unreadable, or invalid root value.
    """
    env = os.environ if environ is None else environ
    env_root = env.get("OMB_REMOTE_MACHINERY_ROOT")
    if env_root:
        validated = normalize_remote_directory(env_root)
        if validated is None:
            raise InvalidMachineryRootError("invalid_vm_machinery_root")
        return validated / "runner/state"
    persisted = VM_MACHINERY_ROOT_FILE if persisted_file is None else persisted_file
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(persisted, flags)
    except FileNotFoundError:
        fd = -1
    except OSError as exc:
        raise InvalidMachineryRootError("invalid_vm_machinery_root") from exc
    if fd >= 0:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise InvalidMachineryRootError("invalid_vm_machinery_root")
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                raw = stream.read(_MAX_PERSISTED_ROOT_BYTES + 1)
                if len(raw) > _MAX_PERSISTED_ROOT_BYTES:
                    raise InvalidMachineryRootError("invalid_vm_machinery_root")
        except InvalidMachineryRootError:
            raise
        except OSError as exc:
            raise InvalidMachineryRootError("invalid_vm_machinery_root") from exc
        finally:
            if fd >= 0:
                os.close(fd)
        try:
            recorded = raw.decode("utf-8").removesuffix("\n")
        except UnicodeError as exc:
            raise InvalidMachineryRootError("invalid_vm_machinery_root") from exc
        if recorded:
            validated = normalize_remote_directory(recorded)
            if validated is None:
                raise InvalidMachineryRootError("invalid_vm_machinery_root")
            return validated / "runner/state"
    if not home_dir:
        return None
    validated = normalize_remote_directory(f"{home_dir}/Developer/agent_machinery")
    if validated is None:
        raise InvalidMachineryRootError("invalid_vm_machinery_root")
    return validated / "runner/state"
