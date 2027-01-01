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
from pathlib import Path, PurePosixPath
import subprocess

from . import integrations, repo_profile


_REVIEW_BASE_REQUIRED_STRATEGIES = frozenset({"code-review-deep", "code-test-isolated"})
MAX_ACCEPTANCE_PLAN_BYTES = 16 * 1024 * 1024
_UNSET_EVIDENCE = object()


def profile_sha256(profile: dict | None) -> str | None:
    if profile is None:
        return None
    payload = json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def file_sha256(path: str | Path | None) -> str | None:
    """Hash the bytes a reader sees, following symbolic links."""
    if not path:
        return None
    p = Path(path)
    try:
        if not p.exists():
            return "dangling_symlink" if p.is_symlink() else "missing"
        if not p.is_file():
            return "not_file"
        return integrations.sha256_file(p)
    except OSError:
        return "unreadable"


def _bounded_plan_file_sha256(path: str | Path) -> str:
    """Hash a referenced plan file while bounding the bytes read into the fingerprint."""
    p = Path(path)
    try:
        if not p.exists():
            return "dangling_symlink" if p.is_symlink() else "missing"
        if not p.is_file():
            return "not_file"
        if p.stat().st_size > MAX_ACCEPTANCE_PLAN_BYTES:
            return "oversize"
        return integrations.sha256_file(p)
    except OSError:
        return "unreadable"


def _git_blob_sha256(repo: str | Path, commit: str, raw_path: str) -> str:
    """Hash a trusted policy tree blob without consulting the candidate checkout."""
    rel = raw_path.strip()
    posix = PurePosixPath(rel)
    if not rel or posix.is_absolute() or ".." in posix.parts or ".git" in posix.parts:
        return "invalid_path"
    try:
        size_proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), "cat-file", "-s", f"{commit}:{rel}"],
            capture_output=True, timeout=30, check=False,
            env=repo_profile.clean_git_env(),
        )
        if size_proc.returncode != 0:
            return "missing"
        size = int(size_proc.stdout.strip())
        if size < 0 or size > MAX_ACCEPTANCE_PLAN_BYTES:
            return "oversize"
        blob_proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), "cat-file", "blob", f"{commit}:{rel}"],
            capture_output=True, timeout=30, check=False,
            env=repo_profile.clean_git_env(),
        )
        if blob_proc.returncode != 0:
            return "missing"
        if len(blob_proc.stdout) > MAX_ACCEPTANCE_PLAN_BYTES:
            return "oversize"
        return hashlib.sha256(blob_proc.stdout).hexdigest()
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unreadable"


def acceptance_plan_sha256(context: dict, target_repo: str | Path, profile: dict | None) -> str | None:
    """Hash all referenced acceptance plan files so content edits invalidate reuse."""
    merge_candidate = (context or {}).get("merge_candidate")
    if isinstance(merge_candidate, dict) and merge_candidate:
        return merge_acceptance_plan_sha256(context, target_repo, profile, merge_candidate)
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
    entries = {label: _bounded_plan_file_sha256(path) for label, path in sorted(candidates)}
    payload = json.dumps(entries, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def merge_acceptance_plan_sha256(
    context: dict,
    target_repo: str | Path,
    profile: dict | None,
    merge_candidate: dict,
) -> str | None:
    """Bind merge plan fingerprints to the trusted policy tree, never candidate files."""
    identity = merge_candidate or {}
    commit = identity.get("policy_commit") or identity.get("base_sha")
    if not isinstance(commit, str) or not commit:
        return None
    candidates: list[tuple[str, str]] = []
    for spec in (context or {}).get("verification_specs") or []:
        if not isinstance(spec, dict):
            continue
        raw = spec.get("acceptance_plan_path")
        if isinstance(raw, str) and raw.strip():
            candidates.append((f"spec:{spec.get('role')}", raw))
    gui_plan = ((profile or {}).get("gui_test") or {}).get("acceptance_plan_path")
    if isinstance(gui_plan, str) and gui_plan.strip():
        candidates.append(("profile", gui_plan))
    if not candidates:
        return None
    entries = {
        label: _git_blob_sha256(target_repo, commit, raw)
        for label, raw in sorted(candidates)
    }
    payload = json.dumps(entries, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _catalog_sha256(context: dict | None) -> str | None:
    ctx = context or {}
    if "catalog_sha256" in ctx:
        return ctx.get("catalog_sha256")
    return file_sha256(ctx.get("catalog_path"))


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
        "catalog_sha256": _catalog_sha256(ctx),
        "test_commands": task.get("verification"),
        "requested_profile": task.get("requested_profile"),
    }
    if not merge:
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
    existing = existing_ctx or {}
    saved = existing.get("merge_settings_id")
    if saved is None:
        # Recomputing a missing historical settings id from the current catalog
        # file would compare the present bytes, not the bytes used by the run.
        if "catalog_sha256" not in existing:
            return True
        saved = merge_settings_id(existing)
    expected = (new_ctx or {}).get("merge_settings_id")
    if expected is None:
        expected = merge_settings_id(new_ctx or {})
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


def effective_review_base_mismatch(
    ctx: dict,
    review_base_sha: str,
    head_sha: str,
    *,
    require_result_base: bool,
    expected_bases: dict[str, str | None] | None = None,
) -> bool:
    base_map = expected_bases or {}
    allowed_ctx_bases = {review_base_sha, *(v for v in base_map.values() if v)}
    ctx_base = ctx.get("review_base_sha")
    if ctx_base is not None and ctx_base not in allowed_ctx_bases:
        return True
    results = ctx.get("verification_results") or {}
    for spec in ctx.get("verification_specs") or []:
        if not spec.get("required", True):
            continue
        role = spec.get("role")
        expected_base = base_map.get(role, review_base_sha) if expected_bases is not None else review_base_sha
        vr = results.get(role)
        if not isinstance(vr, dict):
            continue
        vr_base = vr.get("review_base_sha")
        if vr_base is not None and vr_base != expected_base:
            return True
        if expected_base is None and vr_base is not None:
            return True
        if require_result_base and spec.get("strategy") in _REVIEW_BASE_REQUIRED_STRATEGIES:
            if expected_base is None or vr_base != expected_base:
                return True
        vr_checked = vr.get("checked_sha")
        if vr_checked is not None and vr_checked != head_sha:
            return True
    return False


def _verified_acceptance_plan_sha256(ctx: dict) -> str | None:
    if "review_verified_acceptance_plan_sha256" in ctx:
        return ctx.get("review_verified_acceptance_plan_sha256")
    preflight = ctx.get("verification_preflight") or {}
    if "acceptance_plan_sha256" in preflight:
        return preflight.get("acceptance_plan_sha256")
    checked_snap = ctx.get("review_checked_snapshot") or {}
    if "acceptance_plan_sha256" in checked_snap:
        return checked_snap.get("acceptance_plan_sha256")
    return None


def _verified_catalog_sha256(ctx: dict) -> str | None:
    if "review_verified_catalog_sha256" in ctx:
        return ctx.get("review_verified_catalog_sha256")
    preflight = ctx.get("verification_preflight") or {}
    if "catalog_sha256" in preflight:
        return preflight.get("catalog_sha256")
    checked_snap = ctx.get("review_checked_snapshot") or {}
    if "catalog_sha256" in checked_snap:
        return checked_snap.get("catalog_sha256")
    return None


def record_consumed_profile_sha256(context: dict, digest: str | None) -> str | None:
    """Bind one actually consumed repository-profile digest into run evidence."""
    consumed = context.get("review_consumed_repo_profile_sha256s")
    consumed = list(consumed) if isinstance(consumed, list) else []
    if not any(item == digest and type(item) is type(digest) for item in consumed):
        consumed.append(digest)
    context["review_consumed_repo_profile_sha256s"] = consumed
    context["review_verified_repo_profile_sha256"] = digest
    return digest


def consumed_profile_sha256s(ctx: dict) -> list:
    """Return the repository-profile digests actually consumed by a run."""
    hashes: list = []

    def _add(value):
        if value is None or isinstance(value, str):
            if value not in hashes:
                hashes.append(value)

    recorded = (ctx or {}).get("review_consumed_repo_profile_sha256s")
    if isinstance(recorded, list):
        for item in recorded:
            _add(item)
    for field in ("verification_preflight", "review_checked_snapshot"):
        evidence = (ctx or {}).get(field)
        if isinstance(evidence, dict) and "review_repo_profile_sha256" in evidence:
            _add(evidence.get("review_repo_profile_sha256"))
    if "review_verified_repo_profile_sha256" in (ctx or {}):
        _add((ctx or {}).get("review_verified_repo_profile_sha256"))
    return hashes


def verification_provenance_mismatch(existing_ctx: dict, new_context: dict, *, require_evidence: bool) -> bool:
    """Compare the inputs actually consumed by verification with the new request."""
    ctx = existing_ctx or {}
    new_ctx = new_context or {}
    preflight = ctx.get("verification_preflight") or {}
    checked_snap = ctx.get("review_checked_snapshot") or {}
    checked_source = preflight or checked_snap
    expected_profile = new_ctx.get("review_repo_profile_sha256")
    consumed_profiles = consumed_profile_sha256s(ctx)
    if consumed_profiles:
        if any(profile != expected_profile for profile in consumed_profiles):
            return True
    elif require_evidence and "review_repo_profile_sha256" in new_ctx and expected_profile is not None:
        return True
    expected_ignored = new_ctx.get("review_ignored_inputs_sha256")
    if checked_source:
        if checked_source.get("ignored_inputs_sha256") != expected_ignored:
            return True
    elif require_evidence and expected_ignored is not None:
        return True
    expected_plan = new_ctx.get("acceptance_plan_sha256")
    verified_plan = _verified_acceptance_plan_sha256(ctx)
    if verified_plan is not None:
        if verified_plan != expected_plan:
            return True
    elif require_evidence and expected_plan is not None:
        return True
    expected_catalog = _catalog_sha256(new_ctx)
    verified_catalog = _verified_catalog_sha256(ctx)
    if verified_catalog is not None:
        if verified_catalog != expected_catalog:
            return True
    elif require_evidence and expected_catalog is not None:
        return True
    resolution_catalog = ctx.get("review_resolution_catalog_sha256")
    if resolution_catalog is not None and resolution_catalog != expected_catalog:
        return True
    return False


def verification_evidence_mismatch(
    ctx: dict,
    *,
    candidate_sha: str,
    base_sha: str | None = None,
    fingerprint: object = _UNSET_EVIDENCE,
    ignored_inputs_sha256: str | None = None,
    acceptance_plan_sha256: str | None = None,
    catalog_sha256: str | None = None,
    require_source: bool = False,
    require_checked_dirty: bool | None = None,
    require_preflight_candidate: bool = False,
    require_checked_head: bool = False,
    check_ignored: bool = True,
    check_plan: bool = True,
    check_catalog: bool = True,
    check_recorded_catalog: bool = False,
    check_recorded_plan: bool = False,
) -> bool:
    """Compare stored verification evidence against the current/shared inputs."""
    ctx = ctx or {}
    preflight = ctx.get("verification_preflight") or {}
    checked_snap = ctx.get("review_checked_snapshot") or {}
    source = preflight or checked_snap
    if not source:
        return bool(require_source)
    if preflight:
        preflight_candidate = preflight.get("candidate_sha")
        if require_preflight_candidate:
            if preflight_candidate != candidate_sha:
                return True
        elif preflight_candidate is not None and preflight_candidate != candidate_sha:
            return True
        if base_sha is not None and preflight.get("base_sha") not in (None, base_sha):
            return True
        if fingerprint is not _UNSET_EVIDENCE and preflight.get("fingerprint") != fingerprint:
            return True
        if require_checked_dirty is not None:
            dirty = preflight.get("dirty")
            if dirty is None or bool(dirty) != bool(require_checked_dirty):
                return True
    if checked_snap:
        checked_head = checked_snap.get("head")
        if require_checked_head:
            if checked_head != candidate_sha:
                return True
        elif checked_head is not None and checked_head != candidate_sha:
            return True
        if (fingerprint is not _UNSET_EVIDENCE
                and "fingerprint" in checked_snap
                and checked_snap.get("fingerprint") != fingerprint):
            return True
        if require_checked_dirty is not None:
            dirty = checked_snap.get("dirty")
            if dirty is None or bool(dirty) != bool(require_checked_dirty):
                return True
    if check_ignored:
        for evidence in (preflight, checked_snap):
            if evidence and evidence.get("ignored_inputs_sha256") != ignored_inputs_sha256:
                return True
    if check_plan:
        for evidence in (preflight, checked_snap):
            if "acceptance_plan_sha256" in evidence and evidence.get("acceptance_plan_sha256") != acceptance_plan_sha256:
                return True
    if check_catalog:
        for evidence in (preflight, checked_snap):
            if "catalog_sha256" in evidence and evidence.get("catalog_sha256") != catalog_sha256:
                return True
    if check_recorded_catalog:
        recorded = ctx.get("review_verified_catalog_sha256")
        if recorded is not None and catalog_sha256 is not None and recorded != catalog_sha256:
            return True
    if check_recorded_plan:
        recorded_plan = ctx.get("review_verified_acceptance_plan_sha256")
        if recorded_plan is not None and acceptance_plan_sha256 is not None and recorded_plan != acceptance_plan_sha256:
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
    expected_review_bases: dict[str, str | None] | None = None,
) -> bool:
    """Return True when ``existing`` must not be reused for the new request."""
    ctx = existing.get("context") or {}
    if not ctx.get("review_only"):
        return True
    is_merge = bool(ctx.get("merge_candidate"))
    if is_merge != bool(new_context.get("merge_candidate")):
        return True
    if existing.get("repo_root") != target_repo:
        return True
    if ctx.get("canonical_repo_root") != new_context.get("canonical_repo_root"):
        return True
    if existing.get("base_sha") != review_base_sha:
        return True
    if is_merge:
        if ctx.get("merge_candidate") != new_context.get("merge_candidate"):
            return True
        if merge_settings_mismatch(ctx, new_context):
            return True
    else:
        if ctx.get("review_head_sha", existing.get("current_sha")) != head_sha:
            return True
    is_done = existing.get("state") == "DONE"
    if effective_review_base_mismatch(
        ctx, review_base_sha, head_sha,
        require_result_base=is_done,
        expected_bases=expected_review_bases,
    ):
        return True
    # A changed review goal is a different request: never reuse (and thereby
    # hide) the earlier run's outcome, whether it passed or recorded defects.
    if review_goal_id(ctx) != review_goal_id(new_context):
        return True
    if not is_merge:
        saved_settings = ctx.get("review_settings_id")
        if saved_settings is None:
            if "catalog_sha256" not in ctx:
                return True
            saved_settings = review_settings_id(ctx)
        if saved_settings != new_context.get("review_settings_id", review_settings_id(new_context)):
            return True
        if ctx.get("review_ignored_inputs_sha256") != new_context.get("review_ignored_inputs_sha256"):
            return True
    if verification_provenance_mismatch(ctx, new_context, require_evidence=is_done):
        return True
    preflight = ctx.get("verification_preflight") or {}
    checked_snap = ctx.get("review_checked_snapshot") or {}
    checked_source = preflight or checked_snap
    checked_worktree = checked_source.get("fingerprint") if checked_source.get("dirty") else None
    expected_dirty = False if is_merge else (worktree is not None)
    if not is_merge:
        saved_worktree = ctx.get("review_worktree", checked_worktree)
        if saved_worktree != worktree:
            return True
    if (checked_source or is_done) and verification_evidence_mismatch(
        ctx,
        candidate_sha=head_sha,
        base_sha=review_base_sha,
        require_source=is_done,
        require_checked_dirty=expected_dirty if is_done else None,
        require_preflight_candidate=is_merge,
        require_checked_head=True,
        check_ignored=False,
        check_plan=False,
        check_catalog=False,
    ):
        return True
    if is_done:
        if existing.get("current_sha") != head_sha:
            return True
        if not is_complete_success(existing):
            return True
        gate_repo = ((ctx.get("gate_summary") or {}).get("checks") or {}).get("repo_status") or {}
        gate_dirty = gate_repo.get("dirty")
        if gate_dirty is not None and bool(gate_dirty) != expected_dirty:
            return True
        if not is_merge and checked_worktree != worktree:
            return True
    if not is_merge and worktree is None and existing_dirty:
        return True
    return False
