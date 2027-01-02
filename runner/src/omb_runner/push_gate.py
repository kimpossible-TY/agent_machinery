"""Push-gate verification, pre-push hook installation, and git/spec-approval helpers."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from . import __version__
from .config import RunnerConfig
from . import integrations
from . import repo_profile
from . import store, spec_successors
from . import verifiers


class RunnerError(RuntimeError):
    pass


def _collab(name: str, default):
    sm = sys.modules.get("omb_runner.state_machine")
    return getattr(sm, name, default) if sm is not None else default


def _git_name_only_paths(repo_root: str | Path, git_args: list[str], *, env=None) -> list[str]:
    """Run a NUL-delimited, unquoted git `--name-only -z` query and return repo-relative paths."""
    _subprocess = _collab("subprocess", subprocess)
    _repo_profile = _collab("repo_profile", repo_profile)
    proc = _subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "--no-replace-objects",
            "-c",
            "core.quotePath=false",
            "-C",
            str(repo_root),
            *git_args,
        ],
        capture_output=True,
        env=env or _repo_profile.clean_git_env(),
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    return [os.fsdecode(entry) for entry in proc.stdout.split(b"\0") if entry]


def _git_modified_or_deleted_paths(
    repo_root: str | Path,
    base_sha: str,
    head_sha: str | None = None,
) -> list[str]:
    """Return existing files modified, deleted, or type-changed relative to `base_sha` (excluding brand-new adds)."""
    if not isinstance(base_sha, str) or not base_sha.strip():
        return []
    _verifiers = _collab("verifiers", verifiers)
    args = [
        "diff",
        *_verifiers.common.CANONICAL_GIT_DIFF_FLAGS,
        "--name-only",
        "--diff-filter=MDT",
        "-z",
        base_sha.strip(),
    ]
    if isinstance(head_sha, str) and head_sha.strip():
        args.append(head_sha.strip())
        args.append("--")
        return _collab("_git_name_only_paths", _git_name_only_paths)(repo_root, args)
    args.append("--")
    with integrations.review_git_env(Path(repo_root)) as env:
        return _collab("_git_name_only_paths", _git_name_only_paths)(repo_root, args, env=env)


def _compute_spec_change_fingerprint(
    repo_root: str | Path,
    paths: list[str],
    *,
    commit_sha: str | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest over the current/committed state of modified protected spec paths."""
    _subprocess = _collab("subprocess", subprocess)
    _repo_profile = _collab("repo_profile", repo_profile)
    h = hashlib.sha256()
    root = Path(repo_root)
    git_env = _repo_profile.clean_git_env()
    for rel in sorted(paths):
        h.update(rel.encode("utf-8", errors="surrogateescape") + b"\0")
        if commit_sha is None:
            p = root / rel
            if p.is_symlink():
                target = os.readlink(p).encode("utf-8", errors="surrogateescape")
                h.update(b"L\0" + str(len(target)).encode("ascii") + b"\0" + target + b"\0")
            elif p.is_file():
                data = p.read_bytes()
                h.update(b"F\0" + str(len(data)).encode("ascii") + b"\0" + data + b"\0")
            else:
                h.update(b"D\0")
        else:
            ls_proc = _subprocess.run(
                ["git", "--no-optional-locks", "-C", str(root), "ls-tree", "-z", commit_sha, "--", rel],
                capture_output=True,
                text=False,
                env=git_env,
                timeout=15,
                check=False,
            )
            ls_out = ls_proc.stdout or b""
            if ls_proc.returncode != 0 or not ls_out:
                h.update(b"D\0")
                continue
            mode = ls_out.split(b" ", 1)[0]
            cat_proc = _subprocess.run(
                ["git", "--no-optional-locks", "-C", str(root), "cat-file", "-p", f"{commit_sha}:{rel}"],
                capture_output=True,
                text=False,
                env=git_env,
                timeout=15,
                check=False,
            )
            if cat_proc.returncode != 0:
                h.update(b"D\0")
                continue
            data = cat_proc.stdout or b""
            tag = b"L\0" if mode == b"120000" else b"F\0"
            h.update(tag + str(len(data)).encode("ascii") + b"\0" + data + b"\0")
    return h.hexdigest()


def _has_valid_spec_change_approval(
    run: dict,
    *,
    spec_paths: list[str],
    fingerprint: str,
    sha: str | None,
) -> bool:
    ctx = run.get("context") or {}
    approval = ctx.get("spec_change_approval")
    if not isinstance(approval, dict) or approval.get("approved") is not True:
        return False
    approved_paths = approval.get("paths")
    if not isinstance(approved_paths, list) or sorted(approved_paths) != sorted(spec_paths):
        return False
    if approval.get("fingerprint") != fingerprint:
        return False
    if sha and approval.get("sha") != sha:
        return False
    return True


def _sh_double_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _is_dirty_review_only_run(run: dict) -> bool:
    ctx = run.get("context") or {}
    if not ctx.get("review_only"):
        return False
    return spec_successors.recorded_checkout(run).get("dirty") is True


def _has_passing_branch_deep_review(done_run: dict, branch_merge_base: str) -> bool:
    ctx = done_run.get("context") or {}
    if (done_run.get("state") != "DONE" or not spec_successors.clean_checkout(done_run)
            or (ctx.get("gate_summary") or {}).get("passed") is False):
        return False
    specs = ctx.get("verification_specs") or []
    results = ctx.get("verification_results") or {}
    for spec in specs:
        if not isinstance(spec, dict) or spec.get("strategy") != "code-review-deep":
            continue
        vr = results.get(spec.get("role"))
        if (not isinstance(vr, dict) or vr.get("verdict") != "pass"
                or vr.get("checked_sha") != done_run["current_sha"]):
            continue
        covered_base = vr.get("review_base_sha") or ctx.get("review_base_sha") or done_run.get("base_sha")
        if covered_base == branch_merge_base:
            return True
    return False


def verify_push(
    conn,
    config: RunnerConfig,
    *,
    repo_root: str,
    sha: str | None = None,
    target_ref: str | None = None,
    base_ref: str | None = None,
) -> dict:
    _subprocess = _collab("subprocess", subprocess)
    _repo_profile = _collab("repo_profile", repo_profile)
    _store = _collab("store", store)
    _integrations = _collab("integrations", integrations)
    _verifiers = _collab("verifiers", verifiers)
    _version = _collab("__version__", __version__)
    _err_cls = _collab("RunnerError", RunnerError)
    _git_paths = _collab("_git_name_only_paths", _git_name_only_paths)
    _git_mod_del = _collab("_git_modified_or_deleted_paths", _git_modified_or_deleted_paths)
    _spec_fp = _collab("_compute_spec_change_fingerprint", _compute_spec_change_fingerprint)
    _spec_ok = _collab("_has_valid_spec_change_approval", _has_valid_spec_change_approval)
    _is_dirty_ro = _collab("_is_dirty_review_only_run", _is_dirty_review_only_run)
    _has_branch_review = _collab("_has_passing_branch_deep_review", _has_passing_branch_deep_review)

    repo_path = Path(repo_root).resolve()
    if not repo_path.is_dir():
        raise _err_cls(f"invalid_repo_root:{repo_root}")

    git_env = _repo_profile.clean_git_env()
    rev_spec = f"{sha or 'HEAD'}^{{commit}}"
    rev_proc = _subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_path), "rev-parse", "--verify", rev_spec],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=15,
        check=False,
    )
    resolved_sha = (rev_proc.stdout or "").strip()
    if rev_proc.returncode != 0 or not resolved_sha:
        raise _err_cls(f"invalid_git_revision:{sha or 'HEAD'}")

    canonical_root = _repo_profile.resolve_canonical_repo_root(repo_path)
    warnings = []
    base_payload = {
        "warnings": warnings,
        "schema_version": 1,
        "tool_version": _version,
        "sha": resolved_sha,
        "canonical_repo_root": str(canonical_root),
        "target_ref": target_ref,
    }

    runs = _store.list_runs_for_canonical_repo(conn, str(canonical_root), str(repo_path))
    all_done_runs = [r for r in runs if r["state"] == "DONE" and r["current_sha"] == resolved_sha]
    # A worker may finish with local edits. Its checks describe those bytes,
    # even if the operator has since restored a clean working tree.
    done_runs = [r for r in all_done_runs if spec_successors.clean_checkout(r)]
    if not done_runs:
        if all_done_runs:
            if all(_is_dirty_ro(r) for r in all_done_runs):
                reason = "review_only_run_was_dirty"
            elif all(spec_successors.recorded_checkout(r).get("dirty") is True for r in all_done_runs):
                reason = "done_run_was_dirty"
            else:
                reason = "done_run_checkout_unverified"
        else:
            other_runs = [r for r in runs if r["current_sha"] == resolved_sha]
            reason = f"non_done_run_sha:{other_runs[0]['state']}" if other_runs else "missing_done_run_for_sha"
        return {
            **base_payload,
            "status": "blocked",
            "passed": False,
            "matched_done_run_id": None,
            "reason": reason,
            "invariant_results": [],
        }

    done_run = done_runs[0]
    matched_done_run_id = done_run["run_id"]
    profile = _repo_profile.load_repo_profile(config, repo_path)

    effective_branch_base_ref = (
        base_ref.strip()
        if isinstance(base_ref, str) and base_ref.strip()
        else ((profile or {}).get("branch_base_ref") or None)
    )
    branch_merge_base = (
        _repo_profile.resolve_merge_base(repo_path, effective_branch_base_ref, resolved_sha)
        if effective_branch_base_ref
        else None
    )

    canonical_diff_flags = _verifiers.common.CANONICAL_GIT_DIFF_FLAGS
    touched_paths_set: set[str] = set()
    done_base_sha = done_run.get("base_sha")
    if done_base_sha:
        touched_paths_set.update(
            _git_paths(repo_path, ["diff", *canonical_diff_flags, "--name-only", "-z", done_base_sha, resolved_sha, "--"])
        )
    if branch_merge_base and branch_merge_base != resolved_sha:
        touched_paths_set.update(
            _git_paths(repo_path, ["diff", *canonical_diff_flags, "--name-only", "-z", branch_merge_base, resolved_sha, "--"])
        )
    touched_paths_set.update(
        _git_paths(
            repo_path,
            [
                "diff-tree",
                "--no-commit-id",
                *canonical_diff_flags,
                "--name-only",
                "-r",
                "-m",
                "--root",
                "-z",
                resolved_sha,
            ],
        )
    )

    if (profile or {}).get("require_branch_review_on_push") is True:
        if not effective_branch_base_ref or not branch_merge_base:
            return {
                **base_payload,
                "status": "blocked",
                "passed": False,
                "matched_done_run_id": matched_done_run_id,
                "reason": "branch_base_ref_unresolved_for_branch_review",
                "invariant_results": [],
            }
        if branch_merge_base != resolved_sha:
            branch_review_run = next(
                (r for r in done_runs if _has_branch_review(r, branch_merge_base)),
                None,
            )
            if branch_review_run is None:
                return {
                    **base_payload,
                    "status": "blocked",
                    "passed": False,
                    "matched_done_run_id": matched_done_run_id,
                    "branch_base_ref": effective_branch_base_ref,
                    "branch_merge_base": branch_merge_base,
                    "reason": "missing_branch_wide_code_review",
                    "next_action": f"omb-runner review --repo {repo_path} --base {effective_branch_base_ref} --verify-deep-code --live-selector",
                    "invariant_results": [],
                }
            matched_done_run_id = branch_review_run["run_id"]

    sorted_touched = sorted(touched_paths_set)
    protected_spec_approval_info: dict | None = None
    spec_profile = spec_successors.guard_profile(config, repo_path, done_run, profile)
    if (spec_profile or {}).get("protected_spec_paths"):
        spec_diff_bases: list[str] = []
        done_review_base = (done_run.get("context") or {}).get("review_base_sha")
        spec_ref = spec_profile.get("branch_base_ref")
        spec_base = (_repo_profile.resolve_merge_base(repo_path, spec_ref, resolved_sha)
                     if spec_ref and spec_ref != effective_branch_base_ref else branch_merge_base)
        for candidate_base in (done_base_sha, done_review_base, branch_merge_base, spec_base):
            if (
                isinstance(candidate_base, str)
                and candidate_base.strip()
                and candidate_base != resolved_sha
                and candidate_base not in spec_diff_bases
            ):
                spec_diff_bases.append(candidate_base)
        modified_existing_set: set[str] = set()
        for base_rev in spec_diff_bases:
            modified_existing_set.update(_git_mod_del(repo_path, base_rev, resolved_sha))
        modified_protected_specs = _repo_profile.match_protected_spec_paths(
            spec_profile, sorted(modified_existing_set)
        )
        if modified_protected_specs:
            spec_fingerprint = _spec_fp(
                repo_path, modified_protected_specs, commit_sha=resolved_sha
            )
            approved_run = next(
                (
                    r
                    for r in done_runs
                    if _spec_ok(
                        r,
                        spec_paths=modified_protected_specs,
                        fingerprint=spec_fingerprint,
                        sha=resolved_sha,
                    )
                ),
                None,
            )
            source = None
            if approved_run is None:
                source = spec_successors.inherited(
                    conn, config, repo_path, done_run, resolved_sha, modified_protected_specs,
                    push=True, push_base=branch_merge_base,
                )
                if source:
                    approved_run = done_run
            if approved_run is None:
                return {
                    **base_payload,
                    "status": "blocked",
                    "passed": False,
                    "matched_done_run_id": matched_done_run_id,
                    "reason": "protected_spec_change_unapproved",
                    "decision": "requires_approval",
                    "protected_spec_paths": modified_protected_specs,
                    "next_action": (
                        f"Re-run omb-runner gating/review on {resolved_sha} and approve the protected spec "
                        f"change via `omb-runner approve --run-id <ID> --run-now`"
                    ),
                    "invariant_results": [],
                }
            protected_spec_approval_info = {
                "approved": True,
                "paths": modified_protected_specs,
                "fingerprint": spec_fingerprint,
                "run_id": approved_run["run_id"],
                "decision": "inherited" if source else "direct",
                **({"source": source} if source else {}),
            }

    prior = (done_run["context"].get("gate_summary") or {}).get("checks", {}).get("protected_spec_paths", {})
    if prior.get("decision") == "inherited" and not protected_spec_approval_info:
        return {**base_payload, "status": "blocked", "passed": False,
                "matched_done_run_id": matched_done_run_id, "decision": "requires_approval",
                "reason": "protected_spec_change_unapproved", "invariant_results": []}

    companion_results = _repo_profile.evaluate_companion_path_rules(profile, sorted_touched, scope="push")
    warnings.extend(c for c in companion_results if not c["passed"] and c["enforcement"] == "warn")
    failed_companion = next((c for c in companion_results if not c["passed"] and c["enforcement"] == "block"), None)
    if failed_companion is not None:
        return {
            **base_payload,
            "status": "blocked",
            "passed": False,
            "matched_done_run_id": matched_done_run_id,
            "reason": f"companion_path_rule_failed:{failed_companion['rule']}",
            "companion_path_results": companion_results,
            "invariant_results": [],
        }

    matched_rules = _repo_profile.match_invariant_rules(profile, sorted_touched, scope="push")
    invariant_results: list[dict] = []
    failed_rule_name: str | None = None

    if matched_rules:
        ledger_policy = (profile or {}).get("missing_ledger", "warn")
        unset_prefix = f"unset {' '.join(_repo_profile.GIT_REPO_ENV_VARS)}; export OMB_MISSING_LEDGER={ledger_policy}; "
        diff_base = branch_merge_base or done_base_sha or resolved_sha
        unset_prefix += f"export OMB_DIFF_BASE={shlex.quote(diff_base)}; "
        with tempfile.TemporaryDirectory(prefix="omb-verify-push-") as tmpdir:
            tmp_root = Path(tmpdir)
            wt_dir = tmp_root / "worktree"
            logs_dir = tmp_root / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

            add_proc = _subprocess.run(
                ["git", "--no-optional-locks", "-C", str(repo_path), "worktree", "add", "--detach", str(wt_dir), resolved_sha],
                capture_output=True,
                text=True,
                env=git_env,
                timeout=60,
                check=False,
            )
            if add_proc.returncode != 0:
                raise _err_cls(f"verify_push_worktree_add_failed:{(add_proc.stderr or add_proc.stdout).strip()[:300]}")

            try:
                invariant_results, rule_warnings, failures = _repo_profile.run_invariant_rules(
                    rules=matched_rules,
                    config=config,
                    repo_root=str(wt_dir),
                    command_prefix=unset_prefix,
                    log_path_fn=lambda inv_idx: logs_dir / f"push-invariant-{inv_idx}.log",
                    run_command_fn=_integrations.run_verification_command,
                    include_output_tail=True,
                )
                warnings.extend(rule_warnings)
                if failures:
                    failed_rule_name = failures[0]["rule"]
            finally:
                _verifiers._cleanup_isolated_worktree(repo_path, wt_dir)

    if failed_rule_name is not None:
        return {
            **base_payload,
            "status": "blocked",
            "passed": False,
            "matched_done_run_id": matched_done_run_id,
            "reason": f"repo_invariant_failed:{failed_rule_name}",
            "invariant_results": invariant_results,
        }

    return {
        **base_payload,
        "status": "ok",
        "passed": True,
        "matched_done_run_id": matched_done_run_id,
        "reason": "verified",
        **({"protected_spec_approval": protected_spec_approval_info} if protected_spec_approval_info else {}),
        **({"companion_path_results": companion_results} if companion_results else {}),
        "invariant_results": invariant_results,
    }


def install_pre_push_hook(
    config: RunnerConfig,
    *,
    repo_root: str,
    force: bool = False,
    dry_run: bool = False,
) -> dict:
    _repo_profile = _collab("repo_profile", repo_profile)
    _shutil = _collab("shutil", shutil)
    _version = _collab("__version__", __version__)
    _err_cls = _collab("RunnerError", RunnerError)

    repo_path = Path(repo_root).resolve()
    if not repo_path.is_dir():
        raise _err_cls(f"invalid_repo_root:{repo_root}")

    git_common_dir = _repo_profile.resolve_git_common_dir(repo_path)
    if git_common_dir is None:
        raise _err_cls(f"not_a_git_repository:{repo_root}")

    canonical_root = git_common_dir.parent.resolve() if git_common_dir.name == ".git" else git_common_dir.resolve()
    hooks_dir = git_common_dir / "hooks"
    if hooks_dir.is_symlink():
        raise _err_cls(f"refusing_symlink_hooks_dir:{hooks_dir}")
    hook_path = hooks_dir / "pre-push"
    if hook_path.is_symlink():
        raise _err_cls(f"refusing_symlink_pre_push_hook:{hook_path}")

    # Custom hook directories may be shared or tracked. Never install into
    # them, and never claim the default path is active without asking Git.
    try:
        effective = subprocess.check_output(
            ["git", "--no-optional-locks", "-C", str(repo_path), "rev-parse",
             "--path-format=absolute", "--git-path", "hooks"],
            env=_repo_profile.clean_git_env(), stderr=subprocess.PIPE, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _err_cls("could_not_resolve_pre_push_hook") from exc
    active = Path(os.fsdecode(effective).removesuffix("\n"))
    if active != hooks_dir:
        raise _err_cls(f"unsupported_core.hooksPath:{active}")

    marker = "# omb-runner-managed-pre-push"
    existed = hook_path.exists()
    if existed:
        if not hook_path.is_file():
            raise _err_cls(f"pre_push_hook_not_regular_file:{hook_path}")
        existing_text = hook_path.read_text(encoding="utf-8", errors="replace")
        if not force and marker not in existing_text:
            raise _err_cls(f"existing_pre_push_hook_refused_without_force:{hook_path}")

    if dry_run:
        return {"status": "dry_run", "would_install": True}
    hooks_dir.mkdir(parents=True, exist_ok=True)

    local_bin = (config.runner_root / "bin" / "omb-runner").resolve()
    runner_bin = str(local_bin) if local_bin.is_file() else (_shutil.which("omb-runner") or str(local_bin))
    state_dir_str = str(config.state_dir.resolve())
    db_path_str = str(config.db_path.resolve())
    unset_vars = " ".join(_repo_profile.GIT_REPO_ENV_VARS)

    script = (
        "#!/bin/sh\n"
        f"{marker}\n"
        "set -eu\n"
        f"unset {unset_vars}\n"
        "\n"
        'ZERO_SHA="0000000000000000000000000000000000000000"\n'
        'ZERO_SHA256="0000000000000000000000000000000000000000000000000000000000000000"\n'
        "\n"
        'while IFS=\' \' read -r local_ref local_sha remote_ref remote_sha || [ -n "${local_ref:-}" ]; do\n'
        '  [ -z "${local_sha:-}" ] && continue\n'
        '  if [ "$local_sha" = "$ZERO_SHA" ] || [ "$local_sha" = "$ZERO_SHA256" ]; then\n'
        "    continue\n"
        "  fi\n"
        f"  {_sh_double_quote(runner_bin)} --state-dir {_sh_double_quote(state_dir_str)} --db {_sh_double_quote(db_path_str)} "
        'verify-push --repo "$(pwd)" --sha "$local_sha" --target-ref "$remote_ref"\n'
        "done\n"
    )

    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(hook_path, flags, 0o755)
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with stream:
        stream.write(script)
    os.chmod(hook_path, 0o755)

    return {
        "schema_version": 1,
        "tool_version": _version,
        "status": "ok",
        "hook_path": str(hook_path),
        "canonical_repo_root": str(canonical_root),
        "runner_bin": runner_bin,
        "state_dir": state_dir_str,
        "db_path": db_path_str,
        "overwritten": existed,
    }
