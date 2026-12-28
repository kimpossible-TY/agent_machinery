"""GUI acceptance-plan source resolution and background/live handoff checks."""
import hashlib
import json
import os
import stat
from pathlib import Path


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
    """Read a regular file without following a final symlink; None if unsafe."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def plan_source_digest(path):
    if path is None:
        return None
    data = read_plan_bytes(Path(path))
    if data is None:
        return None
    return hashlib.sha256(data).hexdigest()


def background_plan_matches_live(ctx, spec, *, plan_src=None, repo_root=None, gui_cfg=None):
    """True only when live may rely on background evidence for the same plan bytes."""
    bg_source = ctx.get("gui_background_plan_source")
    bg_digest = ctx.get("gui_background_plan_digest")
    try:
        live_source = plan_src if plan_src is not None else resolve_gui_plan_source(
            repo_root, ctx, spec, gui_cfg or {})
    except ValueError:
        return False
    if live_source is None:
        if bg_source is None:
            return bg_digest is None
        # An unspecified live plan inherits the exact background plan.
        live_source = Path(str(bg_source))
    if bg_source is not None and str(live_source) != str(bg_source):
        return False
    if bg_digest:
        if not isinstance(bg_digest, str):
            return False
        return plan_source_digest(live_source) == bg_digest
    if bg_source is not None:
        # Legacy stamped source without a digest: exact path match only.
        return True
    return bg_digest is None


def required_case_ids_from_plan(path):
    """Required case ids from a plan JSON file, or None when unreadable."""
    data = read_plan_bytes(Path(path)) if path else None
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
