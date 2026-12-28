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


def _stable_settings(context: dict) -> dict:
    ctx = context or {}
    task = ctx.get("task_snapshot") or {}
    return {
        "verification_policy": ctx.get("verification_policy"),
        "explicit_verification_specs": (
            ctx.get("explicit_verification_specs") or ctx.get("verification_specs")
        ),
        "catalog_path": ctx.get("catalog_path"),
        "readiness_path": ctx.get("readiness_path"),
        "selector_state_path": ctx.get("selector_state_path"),
        "decision_file": ctx.get("decision_file"),
        "live_selector": ctx.get("live_selector"),
        "strict_unittest_log": ctx.get("strict_unittest_log"),
        "live_gui_authorized": ctx.get("live_gui_authorized"),
        "acceptance_plan_path": ctx.get("acceptance_plan_path"),
        "test_commands": task.get("verification"),
        "requested_profile": task.get("requested_profile"),
    }


def review_settings_id(context: dict) -> str:
    payload = json.dumps(_stable_settings(context), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def review_goal_id(context: dict) -> tuple:
    task = (context or {}).get("task_snapshot") or {}
    return (task.get("goal"), tuple(task.get("acceptance") or []))


def is_complete_success(run: dict) -> bool:
    """True only for a DONE run whose required verifiers all passed."""
    if run.get("state") != "DONE":
        return False
    ctx = run.get("context") or {}
    if (ctx.get("gate_summary") or {}).get("failures"):
        return False
    results = ctx.get("verification_results") or {}
    for spec in ctx.get("verification_specs") or []:
        if not spec.get("required", True):
            continue
        verdict = (results.get(spec.get("role")) or {}).get("verdict")
        if verdict != "pass":
            return False
    return True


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
    if existing.get("repo_root") != target_repo:
        return True
    if ctx.get("canonical_repo_root") != new_context.get("canonical_repo_root"):
        return True
    if existing.get("base_sha") != review_base_sha:
        return True
    if ctx.get("review_head_sha", existing.get("current_sha")) != head_sha:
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
    preflight = ctx.get("verification_preflight") or {}
    checked_worktree = preflight.get("fingerprint") if preflight.get("dirty") else None
    saved_worktree = ctx.get("review_worktree", checked_worktree)
    if saved_worktree != worktree:
        return True
    if existing.get("state") == "DONE":
        if existing.get("current_sha") != head_sha:
            return True
        # The worktree actually checked during the run (preflight fingerprint)
        # must still be the worktree the caller is asking about now.
        if preflight and checked_worktree != worktree:
            return True
        if not is_complete_success(existing):
            return True
    if worktree is None and existing_dirty:
        return True
    return False
