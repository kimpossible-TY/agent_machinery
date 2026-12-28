"""Identity checks for reusing an existing review run by its explicit run_id.

A cached run may only be returned when the new request matches the stored
request on repository, base, candidate, verifier settings, review goal and
dirty-worktree snapshot.  Changing only the review goal must never silently
discard the earlier run: a goal change is an identity mismatch, so unresolved
defects or verification gaps from the earlier execution stay visible instead
of being replaced by a fresh, narrower pass.  No new cache table or schema is
introduced; the stored context fields already present in a run row are enough.
"""
import hashlib
import json
import os
from pathlib import Path

from . import integrations


_REVIEW_BASE_REQUIRED_STRATEGIES = frozenset({"code-review-deep", "code-test-isolated"})


def profile_sha256(profile: dict | None) -> str | None:
    if profile is None:
        return None
    payload = json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def file_sha256(path: str | Path | None) -> str | None:
    if not path:
        return None
    p = Path(path)
    try:
        if p.is_symlink():
            return f"symlink:{os.readlink(p)}"
        if not p.exists():
            return "missing"
        if not p.is_file():
            return "not_file"
        return integrations.sha256_file(p)
    except OSError:
        return "unreadable"


def acceptance_plan_sha256(context: dict, target_repo: str | Path, profile: dict | None) -> str | None:
    """Hash all referenced acceptance plan files so content edits invalidate reuse."""
    repo = Path(target_repo)
    candidates: list[tuple[str, Path]] = []
    ctx_plan = (context or {}).get("acceptance_plan_path")
    if isinstance(ctx_plan, str) and ctx_plan.strip():
        candidates.append(("context", Path(ctx_plan.strip())))
    for spec in (context or {}).get("verification_specs") or []:
        if not isinstance(spec, dict):
            continue
        raw = spec.get("acceptance_plan_path")
        if isinstance(raw, str) and raw.strip():
            p = Path(raw.strip())
            candidates.append((f"spec:{spec.get('role')}", p if p.is_absolute() else repo / p))
    gui_plan = ((profile or {}).get("gui_test") or {}).get("acceptance_plan_path")
    if isinstance(gui_plan, str) and gui_plan.strip():
        p = Path(gui_plan.strip())
        candidates.append(("profile", p if p.is_absolute() else repo / p))
    if not candidates:
        return None
    entries = {label: file_sha256(path) for label, path in sorted(candidates)}
    payload = json.dumps(entries, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _stable_settings(context: dict, *, merge: bool = False) -> dict:
    ctx = context or {}
    task = ctx.get("task_snapshot") or {}
    plan = ctx.get("verification_plan") or {}
    if "review_repo_profile_sha256" in ctx:
        prof_hash = ctx.get("review_repo_profile_sha256")
    elif "verification_repo_profile" in ctx:
        prof_hash = profile_sha256(ctx.get("verification_repo_profile"))
    else:
        prof_hash = None
    settings = {
        "verification_stage": plan.get("stage"),
        "plan_test_commands": plan.get("test_commands"),
        "verification_policy": ctx.get("verification_policy"),
        "explicit_verification_specs": ctx.get("explicit_verification_specs"),
        "verification_specs": ctx.get("verification_specs"),
        "merge_run": bool(ctx.get("merge_candidate")),
        "merge_candidate": ctx.get("merge_candidate"),
        "readiness_path": ctx.get("readiness_path"),
        "selector_state_path": ctx.get("selector_state_path"),
        "decision_file": ctx.get("decision_file"),
        "live_selector": bool(ctx.get("live_selector")),
        "live_egm": bool(ctx.get("live_egm")),
        "strict_unittest_log": bool(ctx.get("strict_unittest_log")),
        "live_gui_authorized": bool(ctx.get("live_gui_authorized")),
        "acceptance_plan_path": ctx.get("acceptance_plan_path"),
        "acceptance_plan_sha256": ctx.get("acceptance_plan_sha256"),
        "review_repo_profile_sha256": prof_hash,
        "review_ignored_inputs_sha256": ctx.get("review_ignored_inputs_sha256"),
        "test_commands": task.get("verification"),
        "requested_profile": task.get("requested_profile"),
    }
    if merge:
        settings["catalog_sha256"] = file_sha256(ctx.get("catalog_path"))
    else:
        settings["catalog_path"] = ctx.get("catalog_path")
    return settings


def _digest_settings(settings: dict) -> str:
    payload = json.dumps(settings, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def review_settings_id(context: dict) -> str:
    return _digest_settings(_stable_settings(context, merge=False))


def merge_settings_id(context: dict) -> str:
    return _digest_settings(_stable_settings(context, merge=True))


def merge_settings_mismatch(existing_ctx: dict, new_ctx: dict) -> bool:
    saved = (existing_ctx or {}).get("merge_settings_id")
    if saved is None:
        saved = merge_settings_id(existing_ctx)
    expected = (new_ctx or {}).get("merge_settings_id")
    if expected is None:
        expected = merge_settings_id(new_ctx)
    return saved != expected


def review_goal_id(context: dict) -> tuple:
    task = (context or {}).get("task_snapshot") or {}
    return (task.get("goal"), tuple(task.get("acceptance") or []))


def is_complete_success(run: dict) -> bool:
    """True only for a DONE run whose gate summary and required verifiers all passed."""
    if run.get("state") != "DONE":
        return False
    ctx = run.get("context") or {}
    gate_summary = ctx.get("gate_summary")
    if not isinstance(gate_summary, dict) or gate_summary.get("passed") is not True:
        return False
    if gate_summary.get("failures"):
        return False
    results = ctx.get("verification_results") or {}
    for spec in ctx.get("verification_specs") or []:
        if not spec.get("required", True):
            continue
        vr = results.get(spec.get("role"))
        if not isinstance(vr, dict) or vr.get("verdict") != "pass":
            return False
    return True


def effective_review_base_mismatch(ctx: dict, review_base_sha: str, head_sha: str, *, require_result_base: bool) -> bool:
    if ctx.get("review_base_sha") not in (None, review_base_sha):
        return True
    results = ctx.get("verification_results") or {}
    for spec in ctx.get("verification_specs") or []:
        if not spec.get("required", True):
            continue
        vr = results.get(spec.get("role"))
        if not isinstance(vr, dict):
            continue
        vr_base = vr.get("review_base_sha")
        if vr_base is not None and vr_base != review_base_sha:
            return True
        if require_result_base and spec.get("strategy") in _REVIEW_BASE_REQUIRED_STRATEGIES and vr_base != review_base_sha:
            return True
        vr_checked = vr.get("checked_sha")
        if vr_checked is not None and vr_checked != head_sha:
            return True
    return False


def identity_mismatch(
    existing: dict,
    *,
    new_context: dict,
    target_repo: str,
    review_base_sha: str,
    head_sha: str,
    worktree: str | None,
    existing_dirty: bool,
) -> bool:
    """Return True when ``existing`` must not be reused for the new request."""
    ctx = existing.get("context") or {}
    if not ctx.get("review_only"):
        return True
    if bool(ctx.get("merge_candidate")) != bool(new_context.get("merge_candidate")):
        return True
    if existing.get("repo_root") != target_repo:
        return True
    if ctx.get("canonical_repo_root") != new_context.get("canonical_repo_root"):
        return True
    if existing.get("base_sha") != review_base_sha:
        return True
    if ctx.get("review_head_sha", existing.get("current_sha")) != head_sha:
        return True
    is_done = existing.get("state") == "DONE"
    if effective_review_base_mismatch(ctx, review_base_sha, head_sha, require_result_base=is_done):
        return True
    # A changed review goal is a different request: never reuse (and thereby
    # hide) the earlier run's outcome, whether it passed or recorded defects.
    if review_goal_id(ctx) != review_goal_id(new_context):
        return True
    saved_settings = ctx.get("review_settings_id")
    if saved_settings is None:
        saved_settings = review_settings_id(ctx)
    if saved_settings != new_context.get("review_settings_id", review_settings_id(new_context)):
        return True
    if ctx.get("review_ignored_inputs_sha256") != new_context.get("review_ignored_inputs_sha256"):
        return True
    preflight = ctx.get("verification_preflight") or {}
    checked_snap = ctx.get("review_checked_snapshot") or {}
    checked_source = preflight or checked_snap
    checked_worktree = checked_source.get("fingerprint") if checked_source.get("dirty") else None
    saved_worktree = ctx.get("review_worktree", checked_worktree)
    if saved_worktree != worktree:
        return True
    if is_done:
        if existing.get("current_sha") != head_sha:
            return True
        if not is_complete_success(existing):
            return True
        if preflight and preflight.get("base_sha") not in (None, review_base_sha):
            return True
        gate_repo = ((ctx.get("gate_summary") or {}).get("checks") or {}).get("repo_status") or {}
        gate_dirty = gate_repo.get("dirty")
        if gate_dirty is not None and bool(gate_dirty) != (worktree is not None):
            return True
        # Require verified checkout evidence from preflight or verify+gate;
        # never trust a registration-time snapshot alone for a DONE run.
        if not checked_source:
            return True
        checked_dirty = checked_source.get("dirty")
        if checked_dirty is None or bool(checked_dirty) != (worktree is not None):
            return True
        if checked_snap and not preflight and checked_snap.get("head") != head_sha:
            return True
        if checked_worktree != worktree:
            return True
        if checked_source.get("ignored_inputs_sha256") != new_context.get("review_ignored_inputs_sha256"):
            return True
    if worktree is None and existing_dirty:
        return True
    return False
