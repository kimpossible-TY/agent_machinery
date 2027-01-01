"""GUI acceptance-plan source resolution and background/live handoff checks."""
import hashlib
import json
import os
import stat
from pathlib import Path


MAX_PLAN_BYTES = 16 * 1024 * 1024


def resolve_gui_plan_source(repo_root, ctx, spec, gui_cfg):
    """Resolve the configured plan, reserving None for an unspecified plan.

    Relative plans are confined to the repository *before* any read: lexical
    ``..`` escapes are rejected and the fully resolved target must stay inside
    the resolved repository root, so a symlink inside the repo cannot point
    the plan outside it. Explicit absolute plans keep their external contract.
    """
    ctx = ctx or {}
    spec = spec or {}
    gui_cfg = gui_cfg or {}
    raw = ctx.get("acceptance_plan_path") or spec.get("acceptance_plan_path") or gui_cfg.get("acceptance_plan_path")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("acceptance_plan_invalid_path")
    p = Path(raw.strip())
    if p.is_absolute():
        try:
            return p.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(f"acceptance_plan_invalid_path:{raw}") from exc
    if ".." in p.parts:
        raise ValueError(f"acceptance_plan_invalid_path:{raw}")
    root = repo_root or ctx.get("canonical_repo_root") or ctx.get("repo_root")
    if root is None:
        raise ValueError(f"acceptance_plan_invalid_path:{raw}")
    try:
        resolved_root = Path(root).resolve()
        resolved = (resolved_root / p).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"acceptance_plan_invalid_path:{raw}") from exc
    if not resolved.is_relative_to(resolved_root):
        raise ValueError(f"acceptance_plan_invalid_path:{raw}")
    return resolved


def read_plan_bytes(path):
    """Read a regular file without following a final symlink; None if unsafe or oversized.

    Both the declared file size and the cumulative bytes actually read are
    bounded by MAX_PLAN_BYTES, so a file that grows while being read cannot
    bypass the limit or consume unbounded memory.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PLAN_BYTES:
            return None
        chunks = []
        total = 0
        while total <= MAX_PLAN_BYTES:
            remaining = MAX_PLAN_BYTES + 1 - total
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_PLAN_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def plan_digest_from_bytes(data):
    if data is None:
        return None
    return hashlib.sha256(data).hexdigest()


def plan_source_digest(path):
    if path is None:
        return None
    return plan_digest_from_bytes(read_plan_bytes(Path(path)))


def _valid_source(value):
    return isinstance(value, str) and bool(value)


_UNSET = object()


def live_plan_source(
        ctx, spec, *, plan_src=None, repo_root=None, gui_cfg=None,
        background_source=_UNSET):
    """Resolved live plan, or the inherited background plan when unspecified.

    Raises ValueError for an invalid explicit path (via resolve). Returns
    None only when neither live nor background recorded a plan.
    """
    ctx = ctx or {}
    live_source = plan_src if plan_src is not None else resolve_gui_plan_source(
        repo_root, ctx, spec, gui_cfg or {})
    if live_source is not None:
        return Path(live_source)
    if background_source is _UNSET:
        background_source = ctx.get("gui_background_plan_source")
    if _valid_source(background_source):
        return Path(background_source)
    return None


def plan_matches_background(
        ctx, spec, *, background_source, background_digest,
        plan_src=None, repo_root=None, gui_cfg=None):
    """True only when live may rely on the attributed background plan bytes.

    Fail closed: whenever either side names a plan, both the background
    source (non-empty str equal to the live source) and its digest
    (non-empty str equal to the live plan's current digest) are required.
    The no-plan legacy path is preserved only when live and background
    sources are both absent, no bound plan is recorded, and no digest is
    recorded.
    """
    ctx = ctx or {}
    try:
        live_source = live_plan_source(
            ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
            background_source=background_source)
    except ValueError:
        return False
    if live_source is None:
        if background_source is not None:
            return False
        bound = ctx.get("gui_bound_acceptance_plan_path")
        if _valid_source(bound):
            return False
        return background_digest is None
    if not _valid_source(background_source) or str(live_source) != background_source:
        return False
    if not _valid_source(background_digest):
        return False
    return plan_source_digest(live_source) == background_digest


def background_plan_matches_live(ctx, spec, *, plan_src=None, repo_root=None, gui_cfg=None):
    """True only when live may rely on the global background evidence plan."""
    ctx = ctx or {}
    return plan_matches_background(
        ctx, spec,
        background_source=ctx.get("gui_background_plan_source"),
        background_digest=ctx.get("gui_background_plan_digest"),
        plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg)


def required_case_ids_from_plan_data(data):
    """Required case ids from already-read plan bytes, or None when invalid."""
    if data is None:
        return None
    try:
        plan = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(plan, dict) or not isinstance(plan.get("cases"), list):
        return None
    return [
        case["id"] for case in plan["cases"]
        if isinstance(case, dict) and isinstance(case.get("id"), str)
        and case.get("required", True) is not False
    ]


def required_case_ids_from_plan(path):
    """Required case ids from a plan JSON file, or None when unreadable."""
    data = read_plan_bytes(Path(path)) if path else None
    return required_case_ids_from_plan_data(data)
