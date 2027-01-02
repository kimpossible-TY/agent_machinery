"""Operator grants for identical protected-spec transitions in one registered work item."""
import json
from pathlib import Path
import re
import subprocess

from . import integrations, repo_profile, store, vm_context

KIND = "protected_spec_transition_v1"


def _git(repo, *args):
    try:
        with integrations.review_git_env(Path(repo)) as env:
            return subprocess.run(
                ["git", "--no-replace-objects", "-C", str(repo), *args],
                env=env, check=True, capture_output=True, timeout=30,
            ).stdout.decode("utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ValueError("spec_git_evidence_unavailable") from exc


def _item(conn, run):
    rows = conn.execute("SELECT work_item_id FROM work_item_runs WHERE run_id=?",
                        (run["run_id"],)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def base_profile(repo, base):
    """Read only the regular profile blob recorded in the exact base commit."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base or ""):
        raise ValueError("invalid_spec_base")
    name = ".omb-runner.json"
    entry = _git(repo, "ls-tree", base, "--", name)
    if not entry:
        return None
    if not entry.startswith(("100644 blob ", "100755 blob ")):
        raise ValueError("invalid_spec_profile")
    source = Path(f"{base}:{name}")
    raw = _git(repo, "cat-file", "blob", str(source))
    return repo_profile._validate_profile_dict(json.loads(raw), source)


def _policy(config, repo, run):
    ctx = run["context"]
    base = ctx.get("review_base_sha") or run["base_sha"]
    vm = vm_context.for_run(repo, ctx)
    if vm is not None and vm["protected_base"] != base:
        raise ValueError("changed_vm_protected_base")
    profile = base_profile(repo, base)
    if profile is None:
        if vm is not None:
            return vm["operator_profile"]
        root = repo_profile.resolve_canonical_repo_root(repo)
        return repo_profile.load_operator_profile(config, root) or {}
    return profile


def modified_paths(repo, base):
    """Collect protected-path changes, failing if Git cannot read the comparison."""
    return [path for path in _git(repo, "diff", *integrations.CANONICAL_GIT_DIFF_FLAGS,
                                 "--name-only", "--diff-filter=MDT", "-z", base, "--").split("\0")
            if path]


def guard_profile(config, repo, run, profile):
    """Keep base protections even if a candidate shadows or edits its profile."""
    if not (repo / ".git").exists() and not profile:
        return profile
    trusted = _policy(config, repo, run)
    if not trusted.get("protected_spec_paths"):
        return profile
    patterns = set((profile or {}).get("protected_spec_paths") or [])
    return {**trusted, "protected_spec_paths": sorted(patterns.union(trusted["protected_spec_paths"]))}


def _entries(repo, base, sha, patterns):
    # Preserve raw path spelling and both modes and full OIDs. A zero mode/OID
    # encodes absence. Include additions in equality even though alone they don't pause.
    raw = _git(repo, "diff-tree", "-r", "--no-renames", "--no-commit-id", "--raw",
               "--no-abbrev", "--ignore-submodules=none", "-z", base, sha, "--")
    parts = raw.split("\0")
    if parts.pop() or len(parts) % 2:
        raise ValueError("invalid_spec_diff")
    entries = []
    for header, path in zip(parts[::2], parts[1::2]):
        before, after, old, new, status = header.removeprefix(":").split()
        if not repo_profile.match_posix_glob(path, patterns):
            continue
        if status not in ("A", "D", "M", "T") or path != path.strip():
            raise ValueError("ambiguous_spec_diff")
        entries.append([path, before, old, after, new])
    return sorted(entries)


def _scope(config, repo, run, sha, paths):
    base = run["context"].get("review_base_sha") or run["base_sha"]
    policy = _policy(config, repo, run)
    ref = (policy.get("branch_base_ref") or "").strip()
    patterns = sorted(policy.get("protected_spec_paths") or [])
    if not ref or not patterns or ref.startswith("-") or ref == "HEAD":
        raise ValueError("missing_spec_scope")
    resolved_ref = vm_context.base_ref(vm_context.for_run(repo, run["context"]), ref)
    if _git(repo, "merge-base", "--all", resolved_ref, sha).splitlines() != [base]:
        raise ValueError("untrusted_spec_base")
    entries = _entries(repo, base, sha, patterns)
    if not entries or [e[0] for e in entries if e[1] != "000000"] != paths:
        raise ValueError("spec_path_scope_mismatch")
    if run["base_sha"] not in (base, sha):
        # A worker may start on the already approved spec and only edit code.
        local = _entries(repo, run["base_sha"], sha, patterns)
        if local and local != entries:
            raise ValueError("ambiguous_spec_base")
    return dict(kind=KIND, repo=str(repo_profile.resolve_canonical_repo_root(repo)),
                branch=ref, patterns=patterns, entries=entries)


def _checks(run):
    return (run["context"].get("gate_summary") or {}).get("checks", {})


def recorded_checkout(run):
    summary = (run.get("context") or {}).get("gate_summary")
    checks = summary.get("checks") if isinstance(summary, dict) else None
    status = checks.get("repo_status") if isinstance(checks, dict) else None
    return status if isinstance(status, dict) else {}


def clean_checkout(run):
    status = recorded_checkout(run)
    return (status.get("dirty") is False and bool(run.get("current_sha"))
            and status.get("head") == run["current_sha"])


def grant(conn, config, run, receipt):
    item = _item(conn, run)
    repo = Path(run["repo_root"])
    sha = run["current_sha"]
    if (not item or run["pause_reason"] != "spec_change_requires_approval"
            or receipt["sha"] != sha or _git(repo, "rev-parse", "HEAD").strip() != sha
            or _git(repo, "status", "--porcelain", "--untracked-files=no")):
        raise ValueError("spec_successors_require_clean_registered_spec_pause")
    checks = _checks(run)
    if (not clean_checkout(run)
            or checks.get("protected_spec_paths", {}).get("fingerprint") != receipt.get("fingerprint")
            or not receipt.get("fingerprint")):
        raise ValueError("missing_spec_fingerprint")
    scope = _scope(config, repo, run, sha, receipt["paths"])
    return dict(scope=scope, item=item, receipt=receipt,
                base=run["context"].get("review_base_sha") or run["base_sha"])


def inherited(conn, config, repo, run, sha, paths, *, push=False, push_base=None):
    """Push must revalidate the particular source used at GATING, never find a substitute."""
    item = _item(conn, run)
    if not item:
        return None
    recorded = _checks(run).get("protected_spec_paths", {})
    if push and (recorded.get("decision") != "inherited" or run["current_sha"] != sha):
        return None
    rows = conn.execute("""
        SELECT g.event_seq,g.payload,e.run_id,e.at FROM spec_successor_grants g
        JOIN transition_events e ON e.seq=g.event_seq JOIN runs r ON r.run_id=e.run_id
        JOIN work_item_runs w ON w.run_id=r.run_id
        WHERE w.work_item_id=? AND r.state='DONE' AND r.canonical_repo_root=?
          AND e.from_state='PAUSED_APPROVAL' AND e.to_state='GATING'
          AND e.reason='operator_approved' AND g.revoked_at IS NULL AND r.run_id<>?
        ORDER BY e.seq DESC
    """, (item, run["canonical_repo_root"], run["run_id"])).fetchall()
    if not rows:
        return None
    base = run["context"].get("review_base_sha") or run["base_sha"]
    if push_base and push_base != base:
        return None
    try:
        scope = _scope(config, repo, run, sha, paths)
    except (ValueError, OSError):
        return None
    for row in rows:
        source = store.load_run(conn, row["run_id"])
        original = source["context"].get("spec_change_approval")
        direct = _checks(source).get("protected_spec_paths", {})
        parent = source["context"].get("review_base_sha") or source["base_sha"]
        if (not clean_checkout(source) or not isinstance(original, dict) or original.get("approved") is not True
                or original.get("sha") != source["current_sha"] or original.get("paths") != paths
                or original.get("approved_at") != row["at"] or not original.get("fingerprint")
                or direct.get("decision") != "direct" or direct.get("approved") is not True
                or direct.get("fingerprint") != original["fingerprint"]
                or _item(conn, source) != item):
            continue
        try:
            if json.loads(row["payload"]) != dict(scope=scope, item=item, receipt=original, base=parent):
                continue
            if _entries(repo, parent, original["sha"], scope["patterns"]) != scope["entries"]:
                continue
        except (ValueError, OSError):
            continue
        audit = dict(source_run_id=row["run_id"], approval_event=row["event_seq"],
                     source_sha=original["sha"], source_base=parent, candidate_base=base,
                     candidate_sha=sha, work_item_id=item, kind=KIND)
        if not push:
            # Verification commands may have changed the checkout since repo-status.
            try:
                if (_git(repo, "rev-parse", "HEAD").strip() != sha
                        or _git(repo, "status", "--porcelain", "--untracked-files=all")):
                    return None
            except ValueError:
                return None
            return audit
        if recorded.get("source") == audit:
            return audit
    return None


def validate_cached_merge(conn, config, repo, run, item):
    if run["state"] != "DONE":
        return
    check = _checks(run).get("protected_spec_paths") or {}
    if check.get("decision") != "inherited":
        return
    if (not item or item != _item(conn, run)
            or not inherited(conn, config, repo, run, run["current_sha"], check.get("paths"), push=True)):
        raise ValueError("cached_spec_approval_invalid")
