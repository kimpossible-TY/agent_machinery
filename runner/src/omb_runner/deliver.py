"""Trusted GitHub PR merge-convergence control plane for `omb-runner deliver`."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
import uuid
from typing import Any
from urllib.parse import quote

from .config import RunnerConfig
from . import pr_ownership, pr_publication
from . import integrations, merge_gui, merge_tests, push_gate, repo_profile, spec_successors, verification_policy
from .review_locations import has_actionable_findings
from .verifiers.specs import valid_report_path

STATUS_CONTEXT = "omb-runner/merge"
CONTROL_PLANE_PATTERNS: tuple[str, ...] = (
    ".omb-runner.json",
    ".omb-runner-merge.json",
    ".github/**",
    # Protect whole components, including new entry points, tests, catalog
    # data and transitive imports added after the gate was installed.
    "runner/**",
    "model-selector/**",
    "common-tools/**",
    "task-planner/**",
    "runner-observer-mcp/**",
)
# Provisioned from the trusted Dockerfile.deliver-prepush before running Deliver.
_PREPUSH_IMAGE = "omb-runner-deliver-prepush:20261201"
_MERGE_IMAGE = "python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149"
_CONTAINER_FLAGS = (
    "--rm", "--init", "--network", "none", "--read-only", "--cap-drop", "ALL",
    "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:rw,exec,nosuid,nodev",
    "--tmpfs", "/opt/homebrew/bin:rw,exec,nosuid,nodev",
)
_SHA40_RE = re.compile(r"^[a-f0-9]{40}$")
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+")


class DeliverError(RuntimeError):
    pass


class GitHubTransportError(DeliverError):
    """Uncertain response; reconcile GitHub state before repeating a write."""


class PushUncertain(DeliverError):
    """The updated ref could not be confirmed after a transport failure."""

    def __init__(self, sha):
        self.sha = sha
        super().__init__(f"check remote PR head before resuming push of {sha}")


@dataclass(frozen=True)
class DeliverCandidate:
    pr: int
    repository: str
    owner: str
    origin_url: str
    base_ref: str
    head_ref: str
    base: str
    head: str
    merge: str
    title: str


def _is_sha40(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA40_RE.fullmatch(value))


def parse_github_repo_slug(remote_url: str | None) -> str | None:
    if not isinstance(remote_url, str) or not remote_url.strip():
        return None
    raw = remote_url.strip()
    m = re.fullmatch(r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([^/\s]+/[^/\s]+?)(?:\.git)?/?", raw)
    if not m:
        return None
    slug = m.group(1)
    return slug if _SLUG_RE.fullmatch(slug) else None


def clean_git(
    repo: str | Path,
    *args: str,
    check: bool = True,
    timeout: int = 120,
    extra_env: dict[str, str] | None = None,
    binary: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_LITERAL_PATHSPECS": "1",
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=not binary,
        errors=None if binary else "surrogateescape",
        env=env,
        timeout=timeout,
        check=check,
    )


def authenticated_git(
    repo: str | Path,
    *args: str,
    check: bool = True,
    timeout: int = 120,
    hooks_path: Path | str = os.devnull,
) -> subprocess.CompletedProcess[str]:
    """Keep authenticated transport in the private objects repository."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", ""),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_ALLOW_PROTOCOL": "https:ssh",
    }
    if socket := os.environ.get("SSH_AUTH_SOCK"):
        env["SSH_AUTH_SOCK"] = socket
    return subprocess.run(
        ["git", "-c", f"core.hooksPath={hooks_path}", "-c", "fetch.recurseSubmodules=false",
         "-c", "push.recurseSubmodules=no", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=check,
    )


def github_api(endpoint: str, *args: str, timeout: int = 30) -> Any:
    proc = subprocess.run(
        ["gh", "api", "--hostname", "github.com", endpoint, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise GitHubTransportError(f"gh api {endpoint} failed: {detail}")
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise GitHubTransportError(f"gh api {endpoint} returned invalid JSON") from exc


def github_pr_merge(
    repository: str,
    pr: int,
    *,
    method: str,
    match_head_commit: str,
    timeout: int = 60,
) -> dict[str, Any]:
    if method not in ("squash", "merge", "rebase"):
        raise DeliverError(f"invalid auto-merge method: {method}")
    proc = subprocess.run(
        [
            "gh", "pr", "merge", str(pr),
            "--repo", repository,
            f"--{method}",
            "--match-head-commit", match_head_commit,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise DeliverError(f"gh pr merge #{pr} failed: {detail}")
    return {"merged": True, "method": method, "match_head_commit": match_head_commit}


def resolve_target_repository(
    repo_root: str | Path | None = None,
    *,
    github_repo: str | None = None,
    origin_url: str | None = None,
) -> tuple[str, str, str, Path | None]:
    """Resolve (owner, repository, origin_url, local_repo_path) for any owner GitHub repo."""
    local_path: Path | None = None
    detected_origin: str | None = None
    if repo_root:
        candidate = Path(repo_root).resolve()
        if not candidate.is_dir() or clean_git(
                candidate, "rev-parse", "--show-toplevel", check=False).stdout.strip() != str(candidate):
            raise DeliverError("expected local repository root")
        local_path = candidate
        proc = clean_git(candidate, "remote", "get-url", "origin", check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            detected_origin = proc.stdout.strip()

    slug: str | None = None
    if isinstance(github_repo, str) and github_repo.strip():
        slug = github_repo.strip()
        if not _SLUG_RE.fullmatch(slug):
            raise DeliverError(f"invalid --github-repo slug: {slug}")
    else:
        slug = parse_github_repo_slug(origin_url) or parse_github_repo_slug(detected_origin)

    if not slug:
        raise DeliverError("could not resolve GitHub owner/repo; pass --github-repo or --repo with a GitHub origin")

    owner = slug.split("/", 1)[0]
    eff_origin = (origin_url or "").strip() or detected_origin or f"https://github.com/{slug}.git"
    if any(parse_github_repo_slug(url) != slug for url in (eff_origin, detected_origin) if url):
        raise DeliverError("GitHub repository and credential-free origin must match")
    return owner, slug, eff_origin, local_path


def masked_subprocess_env_overrides(state_dir: Path) -> dict[str, str | None]:
    """Return env overrides that remove GitHub tokens and mask gh CLI config."""
    deliver_root = state_dir / "deliver"
    if deliver_root.is_symlink():
        raise DeliverError(f"refusing symlink deliver directory: {deliver_root}")
    deliver_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    empty_gh = deliver_root / "empty-gh-config"
    if empty_gh.is_symlink():
        raise DeliverError(f"refusing symlink empty-gh-config: {empty_gh}")
    empty_gh.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(empty_gh, 0o700)
    except OSError:
        pass
    return {
        **{key: None for key in os.environ if key.startswith(("GIT_", "GH_", "GITHUB_"))},
        "GH_TOKEN": None,
        "GITHUB_TOKEN": None,
        "GH_ENTERPRISE_TOKEN": None,
        "GITHUB_ENTERPRISE_TOKEN": None,
        "GH_CONFIG_DIR": str(empty_gh),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/usr/bin/false",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "SSH_AUTH_SOCK": None,
        "SSH_ASKPASS": None,
    }


def sanitized_test_env_overrides(state_dir: Path) -> dict[str, str | None]:
    """Strip GitHub credentials and parent runner-tuning env vars from test subprocesses."""
    return {
        **masked_subprocess_env_overrides(state_dir),
        **{key: None for key in os.environ if key.startswith(
            ("AWS_", "OPENAI_", "GOOGLE_", "GEMINI_", "ANTHROPIC_", "OPENGATEWAY_", "CODEX_", "OPENCODE_")
        ) or key in ("BASH_ENV", "ENV", "PYTHONPATH", "PYTHONHOME")},
        "OMB_RUNNER_CLI_TIMEOUT_SEC": None,
        "OMB_RUNNER_GATE_TIMEOUT_SEC": None,
        "OMB_RUNNER_GUI_TIMEOUT_SEC": None,
        "OMB_RUNNER_DB": None,
        "OMB_RUNNER_STATE_DIR": None,
        "OMB_MAX_CONCURRENT_RUNS": None,
        "OMB_MAX_PARALLEL_VERIFIERS": None,
    }


def _private_dir(state_dir: Path, *parts: str) -> Path:
    path = state_dir.resolve() / "deliver"
    for part in parts:
        if not part or part in (".", "..") or Path(part).name != part:
            raise DeliverError("invalid deliver directory component")
        path /= part
    if path.resolve() != path:
        raise DeliverError("refusing symlink deliver directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def validate_run_id(run_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,150}", run_id) or run_id in ("objects", "empty-gh-config"):
        raise DeliverError("invalid deliver run id")


def _branch(name: str) -> str:
    if (not isinstance(name, str) or not name or name.startswith("-") or ".." in name or "@{" in name
            or any(c in name for c in " ~^:?*[\\") or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
            or name.endswith(".")):
        raise DeliverError("invalid GitHub branch")
    return name


def _objects_repo(state_dir: Path, repository: str) -> Path:
    key = hashlib.sha256(repository.encode("utf-8")).hexdigest()[:16]
    objects = state_dir.resolve() / "deliver" / "objects" / f"{key}.git"
    if (objects.is_symlink() or objects.parent.is_symlink() or objects.parent.parent.is_symlink()
            or objects.resolve() != objects
            or any((objects / name).is_symlink() for name in ("HEAD", "config", "objects"))):
        raise DeliverError(f"refusing symlink objects repo: {objects}")
    return objects


def ensure_objects_repo(state_dir: Path, repository: str) -> Path:
    _private_dir(state_dir, "objects")
    objects = _objects_repo(state_dir, repository)
    objects.mkdir(mode=0o700, exist_ok=True)
    if not (objects / "HEAD").is_file():
        clean_git(objects, "init", "--bare", "-q")
    return objects


def saved_review_source(state_dir: Path, run: dict) -> dict:
    """Recheck a cleaned candidate from its retained objects without recreating it."""
    ctx = run["context"]
    if (run["state"] not in ("DONE", "BLOCKED") or not ctx.get("deliver_mode")
            or not ctx.get("merge_candidate")):
        return run
    if run["repo_root"] != ctx.get("deliver_candidate_worktree"):
        if run["state"] == "DONE":
            raise DeliverError("delivery candidate path changed")
        return run
    validate_run_id(run["run_id"])
    candidate = state_dir.resolve() / "deliver" / run["run_id"] / "candidate-ro"
    if (candidate != Path(run["repo_root"]) or candidate.is_symlink() or candidate.parent.is_symlink()
            or candidate.parent.parent.is_symlink() or candidate.resolve() != candidate):
        raise DeliverError("delivery candidate path changed")
    if candidate.exists():
        return run
    repository = ctx.get("deliver_repository")
    if not isinstance(repository, str) or not repository:
        raise DeliverError("missing delivery repository")
    objects = _objects_repo(state_dir, repository)
    if (ctx.get("deliver_objects_dir") != str(objects)
            or not (objects / "HEAD").is_file() or not (objects / "objects").is_dir()):
        raise DeliverError("delivery object store changed")
    return dict(run, repo_root=str(objects))


def load_trusted_policy(objects_dir: Path, base_sha: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Read and validate .omb-runner.json directly from the trusted base commit."""
    profile = repo_profile.load_merge_policy_profile(objects_dir, base_sha)
    if not isinstance(profile, dict) or "verification_policy" not in profile:
        raise DeliverError("trusted base commit .omb-runner.json does not define verification_policy")
    policy = profile["verification_policy"]
    verification_policy.validate_policy(policy)
    digest = hashlib.sha256(
        json.dumps(profile, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return profile, policy, digest


def _resolve_pr_snapshot(
    repository: str,
    owner: str,
    pr: int,
    base_ref: str,
    *,
    require_live_base_match: bool = True,
    allow_merged: bool = False,
) -> tuple[dict[str, Any], str]:
    _branch(base_ref)
    login = (github_api("user") or {}).get("login")
    if login != owner:
        raise DeliverError(f"deliver requires repository owner GitHub login ({owner}), got {login!r}")
    pull = github_api(f"repos/{repository}/pulls/{pr}")
    base = pull.get("base") or {}
    head = pull.get("head") or {}
    merged = allow_merged and pull.get("state") == "closed" and pull.get("merged") is True
    if (
        (pull.get("state") != "open" and not merged)
        or pull.get("draft") is not False
        or (pull.get("user") or {}).get("login") != owner
        or (base.get("repo") or {}).get("full_name") != repository
        or (head.get("repo") or {}).get("full_name") != repository
        or base.get("ref") != base_ref
    ):
        raise DeliverError(f"deliver accepts only open, ready same-repository PRs by {owner} into {base_ref}")
    if _branch(head.get("ref")) == base_ref or not _is_sha40(head.get("sha")):
        raise DeliverError("invalid head branch or SHA")
    live_base = ((github_api(f"repos/{repository}/git/ref/heads/{quote(base_ref)}") or {}).get("object") or {}).get("sha")
    if not _is_sha40(live_base):
        raise DeliverError(f"could not resolve live {base_ref} SHA")
    if require_live_base_match and not merged and base.get("sha") != live_base:
        raise DeliverError("base_advanced_while_resolving_pr")
    return pull, live_base


def candidate_drift(ctx):
    identity = ctx["merge_candidate"]
    pull, live_base = _resolve_pr_snapshot(
        ctx["deliver_repository"], ctx["deliver_owner"], ctx["deliver_pr"], ctx["deliver_base_ref"],
        require_live_base_match=False,
    )
    if pull["head"]["sha"] != identity["head_sha"] or pull["head"]["ref"] != ctx["deliver_head_ref"]:
        return {"status": "blocked", "reason": "pr_head_moved_during_verification"}
    if live_base != identity["base_sha"]:
        return {"status": "resync_base", "live_base_sha": live_base}
    if pull["base"]["sha"] != live_base or pull.get("merge_commit_sha") != identity["candidate_sha"]:
        return {"status": "blocked", "reason": "merge_candidate_moved_during_verification"}
    return None


def _remove_worktree_dir(objects_dir: Path, worktree_path: Path, *, discard_ignored: bool = False) -> None:
    """Only Git can remove its registered, clean checkout. Never recursively delete a supplied path."""
    if worktree_path.resolve() != worktree_path or objects_dir.resolve() != objects_dir:
        raise DeliverError("refusing symlink worktree")
    if not worktree_path.exists():
        return
    if (not (worktree_path / ".git").is_file() or (worktree_path / ".git").is_symlink()
            or repo_profile.resolve_git_common_dir(worktree_path) != objects_dir):
        raise DeliverError("refusing to remove unregistered worktree")
    head = clean_git(worktree_path, "rev-parse", "HEAD").stdout.strip()
    if (integrations.policy_snapshot(str(worktree_path), head) != hashlib.sha256(b"").hexdigest()
            or (not discard_ignored
                and clean_git(worktree_path, "status", "--porcelain", "--ignored", "-z", binary=True).stdout)):
        raise DeliverError("refusing to remove dirty worktree")
    if discard_ignored:
        # The registered candidate checkout is disposable. Keep Git's normal
        # removal checks, including any untracked paths introduced meanwhile.
        clean_git(worktree_path, "clean", "-fdX", "--")
    clean_git(objects_dir, "worktree", "remove", str(worktree_path))


def _materialize_worktree(objects_dir: Path, worktree_path: Path, commit_sha: str, *, configure_identity: bool = False) -> Path:
    if not _is_sha40(commit_sha) or worktree_path.resolve() != worktree_path:
        raise DeliverError("invalid worktree target")
    # Keep worker/test Git configuration out of the repository doing authenticated transport.
    local = worktree_path.with_suffix(".git")
    if local.is_symlink() or (local / "config").is_symlink() or (local / "HEAD").is_symlink():
        raise DeliverError("refusing symlink worktree metadata")
    if not local.exists():
        clean_git(worktree_path.parent, "init", "--bare", "-q", str(local))
        (local / "objects/info/alternates").write_bytes(os.fsencode(objects_dir / "objects") + b"\n")
    if worktree_path.exists():
        if (repo_profile.resolve_git_common_dir(worktree_path) == local
                and integrations.policy_snapshot(str(worktree_path), commit_sha) == hashlib.sha256(b"").hexdigest()):
            return worktree_path
        if configure_identity:
            raise DeliverError("existing repair worktree differs; inspect it before retrying")
        _remove_worktree_dir(local, worktree_path, discard_ignored=True)
    clean_git(local, "cat-file", "-e", f"{commit_sha}^{{commit}}")
    clean_git(local, "worktree", "add", "--quiet", "--detach", str(worktree_path), commit_sha)
    if configure_identity:
        clean_git(worktree_path, "config", "user.name", "omb-runner")
        clean_git(worktree_path, "config", "user.email", "omb-runner@users.noreply.github.com")
    return worktree_path


def ensure_branch_worktree(state_dir: Path, run_id: str, objects_dir: Path, head_sha: str) -> Path:
    validate_run_id(run_id)
    branch_rw = _private_dir(state_dir, run_id) / "branch-rw"
    return _materialize_worktree(objects_dir, branch_rw, head_sha, configure_identity=True)


def cleanup_deliver_worktrees(state_dir: Path, run_id: str, ctx: dict) -> None:
    validate_run_id(run_id)
    run_deliver_dir = state_dir.resolve() / "deliver" / run_id
    if not run_deliver_dir.exists() or run_deliver_dir.resolve() != run_deliver_dir:
        return
    # Leave an unpushed repair (including committed work on detached HEAD) recoverable.
    for name, expected in (("candidate-ro", (ctx.get("merge_candidate") or {}).get("candidate_sha")),
                           ("branch-rw", ctx.get("deliver_current_head_sha"))):
        path = run_deliver_dir / name
        if path.is_dir() and not path.is_symlink() and _is_sha40(expected):
            if integrations.policy_snapshot(str(path), expected) == hashlib.sha256(b"").hexdigest():
                _remove_worktree_dir(path.with_suffix(".git"), path, discard_ignored=name == "candidate-ro")


def _paths(repo: Path, *args: str) -> list[str]:
    data = clean_git(repo, *args, binary=True).stdout
    return sorted({os.fsdecode(p) for p in data.split(b"\0") if p})


def changed_paths(repo: Path, base: str, head: str | None) -> list[str]:
    return _paths(repo, "diff", "--no-renames", "--name-only", "-z", base, *([head] if head else []), "--")


def inspect_initial_pr(
    state_dir: Path,
    *,
    pr: int,
    repository: str,
    owner: str,
    origin_url: str,
    base_ref: str,
) -> dict[str, Any]:
    """Fetch PR/base metadata and trusted policy without mutating the PR branch."""
    objects = ensure_objects_repo(state_dir, repository)
    pull, live_base = _resolve_pr_snapshot(repository, owner, pr, base_ref, require_live_base_match=False)
    head_ref = (pull.get("head") or {}).get("ref")
    head_sha = (pull.get("head") or {}).get("sha")
    if not isinstance(head_ref, str) or not head_ref.strip() or not _is_sha40(head_sha):
        raise DeliverError("PR head branch or SHA is missing")
    authenticated_git(objects, "fetch", "--no-write-fetch-head", "--no-tags", origin_url,
                      f"+refs/heads/{base_ref}:refs/deliver/base/{base_ref}",
                      f"+refs/heads/{head_ref}:refs/deliver/heads/{head_ref}")
    fetched_base = clean_git(objects, "rev-parse", f"refs/deliver/base/{base_ref}").stdout.strip()
    fetched_head = clean_git(objects, "rev-parse", f"refs/deliver/heads/{head_ref}").stdout.strip()
    if fetched_base != live_base:
        raise DeliverError(f"origin {base_ref} ({fetched_base}) does not match live GitHub {base_ref} ({live_base})")
    if fetched_head != head_sha:
        raise DeliverError(f"origin {head_ref} ({fetched_head}) does not match PR head ({head_sha})")
    profile, policy, policy_sha256 = load_trusted_policy(objects, live_base)
    mb = clean_git(objects, "merge-base", live_base, head_sha).stdout.strip()
    initial_paths = changed_paths(objects, mb, head_sha)
    plan = verification_policy.build_plan(policy, stage="merge", changed_paths=initial_paths,
                                          review_base=live_base, merge_tree=(objects, head_sha))
    return {
        "objects_dir": str(objects),
        "base_sha": live_base,
        "head_ref": head_ref,
        "head_sha": head_sha,
        "merge_commit_sha": pull.get("merge_commit_sha"),
        "title": str(pull.get("title") or f"PR #{pr}"),
        "profile": profile,
        "policy": policy,
        "policy_sha256": policy_sha256,
        "initial_pr_changed_paths": initial_paths,
        "verification_plan": plan,
    }


def _verify_identical_head_tree(objects: Path, base_sha: str, head_sha: str, merge_sha: str) -> None:
    if clean_git(objects, "merge-base", base_sha, head_sha).stdout.strip() != base_sha:
        raise DeliverError("PR branch is behind base_ref")
    lineage = clean_git(objects, "rev-list", "--parents", "-n", "1", merge_sha).stdout.strip().split()
    if lineage != [merge_sha, base_sha, head_sha]:
        raise DeliverError("merge candidate has unexpected base or PR head parents")
    head_tree = clean_git(objects, "rev-parse", f"{head_sha}^{{tree}}").stdout.strip()
    merge_tree = clean_git(objects, "rev-parse", f"{merge_sha}^{{tree}}").stdout.strip()
    if head_tree != merge_tree:
        raise DeliverError("PR head tree does not match merge candidate tree")


def _push_commit_to_pr_branch(objects: Path, worktree: Path, origin_url: str, commit_sha: str,
                              head_ref: str, *, repository: str, pr: int, base_ref: str,
                              expected_base: str, expected_head: str, receipt=None, recheck=None):
    def transmit():
        _send_repair(objects, worktree, origin_url, commit_sha, head_ref, repository=repository,
                     pr=pr, base_ref=base_ref, expected_base=expected_base, expected_head=expected_head,
                     defer_reconciliation=receipt is not None)
        return {"head": commit_sha}

    if receipt is None and recheck is None:
        transmit()
        return
    if receipt is None or not callable(recheck) or parse_github_repo_slug(origin_url) != repository:
        raise pr_ownership.OwnershipError("missing push receipt or unexpected origin")

    def validate():
        # Revalidate after consent, before a durable sending intent. A moved
        # branch is an ownership conflict, not an uncertain network result.
        pull, actual = _resolve_pr_snapshot(repository, repository.split("/")[0], pr, base_ref)
        if (actual != expected_base or pull["head"]["ref"] != head_ref or pull["head"]["sha"] != expected_head
                or clean_git(worktree, "merge-base", expected_head, commit_sha).stdout.strip() != expected_head
                or clean_git(worktree, "rev-parse", "HEAD").stdout.strip() != commit_sha):
            raise pr_ownership.OwnershipError("refusing to push a changed branch, base or checkout")
        recheck()

    return pr_publication.push(
        repository, pr, ref=head_ref, before=expected_head, after=commit_sha, base=expected_base,
        validate=validate, transmit=transmit, github=github_api, receipt=receipt,
    )


def import_local_repair(objects: Path, worktree: Path, commit_sha: str) -> None:
    """Import one pinned commit without copying the repair worker's Git configuration."""
    if (not _is_sha40(commit_sha) or worktree.resolve() != worktree
            or repo_profile.resolve_git_common_dir(worktree) != worktree.with_suffix(".git")
            or clean_git(worktree, "rev-parse", "HEAD").stdout.strip() != commit_sha):
        raise DeliverError("local repair source changed")
    clean_git(objects, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
              str(worktree), f"{commit_sha}:refs/deliver/repairs/{commit_sha}",
              extra_env={"GIT_ALLOW_PROTOCOL": "file"})


def _send_repair(objects: Path, worktree: Path, origin_url: str, commit_sha: str,
                              head_ref: str, *, repository: str, pr: int, base_ref: str,
                              expected_base: str, expected_head: str, defer_reconciliation=False) -> None:
    if not _is_sha40(commit_sha) or not _is_sha40(expected_head):
        raise DeliverError("invalid push revision")
    if repo_profile.resolve_git_common_dir(worktree) != worktree.with_suffix(".git"):
        raise DeliverError("unexpected repair checkout")
    if (integrations.policy_snapshot(str(worktree), commit_sha) != hashlib.sha256(b"").hexdigest()
            or clean_git(worktree, "merge-base", "--is-ancestor", expected_head, commit_sha, check=False).returncode):
        raise DeliverError("repair checkout changed or is not a successor")
    import_local_repair(objects, worktree, commit_sha)
    pull, base = _resolve_pr_snapshot(repository, repository.split("/")[0], pr, base_ref)
    if base != expected_base or pull["head"]["ref"] != head_ref:
        raise DeliverError("GitHub PR changed before repair push")
    if pull["head"]["sha"] == commit_sha:
        # A process may have died between the remote fast-forward and the SQLite checkpoint.
        return
    if pull["head"]["sha"] != expected_head:
        raise DeliverError("GitHub PR changed before repair push")
    ref = f"refs/heads/{head_ref}"
    # pre-push sees the advertised old SHA that receive-pack will compare
    # during the update. An API read alone cannot bind that transaction.
    expected_update = shlex.quote(f"{commit_sha} {commit_sha} {ref} {expected_head}")
    with tempfile.TemporaryDirectory(prefix="omb-deliver-hooks-") as directory:
        hook = Path(directory) / "pre-push"
        hook.write_text("#!/bin/sh\n"
                        f"if IFS= read -r update && [ \"$update\" = {expected_update} ]"
                        " && ! IFS= read -r extra; then exit 0; fi\n"
                        "echo 'Unexpected negotiated PR ref or SHA' >&2\nexit 1\n")
        hook.chmod(0o700)
        try:
            proc = authenticated_git(objects, "push", "--no-follow-tags", origin_url,
                                     f"{commit_sha}:{ref}", check=False, hooks_path=hook.parent)
            if proc.returncode == 0:
                return
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
        except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
            detail = str(exc)[:300]
    if defer_reconciliation:
        # The owner ledger records an uncertain transmission and requires a
        # matching reconciliation before resuming, even if the ref advanced.
        raise PushUncertain(commit_sha)
    # A dropped reply can follow a successful receive-pack. Reconcile via
    # the branch ref itself; the PR API can still be showing the old head.
    try:
        current = authenticated_git(objects, "ls-remote", "--refs", origin_url, ref).stdout.split()
        pull, base = _resolve_pr_snapshot(repository, repository.split("/")[0], pr, base_ref)
    except (GitHubTransportError, subprocess.SubprocessError, OSError, UnicodeError) as exc:
        raise PushUncertain(commit_sha) from exc
    if (base != expected_base or pull["head"]["ref"] != head_ref
            or pull["head"]["sha"] not in (expected_head, commit_sha)
            or current not in ([expected_head, ref], [commit_sha, ref])):
        raise DeliverError(f"PR changed during push: {detail}")
    if current[0] != commit_sha:
        raise PushUncertain(commit_sha)


@contextmanager
def candidate_test_checkout(checkout: Path, revision: str):
    # A standalone clone exposes the exact commit and its Git history to
    # test commands without mounting the worker checkout or any Runner state.
    with tempfile.TemporaryDirectory(prefix="omb-deliver-prepush-") as directory:
        root = Path(directory).resolve()
        candidate = root / "candidate"
        clean_git(root, "clone", "--no-local", "--no-tags", "--single-branch",
                  "--no-checkout", "--no-recurse-submodules", "--", str(checkout), str(candidate))
        clean_git(candidate, "checkout", "--detach", revision)
        clean_git(candidate, "remote", "remove", "origin")
        yield candidate


def _experiment_container(command, root, base, name, mount):
    """Rebuild just the two fixed merge commands. No host evaluation of policy text."""
    if "omb-runner.unittest=" not in command:
        return None
    flags = ["--rm", "--init", "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL",
             "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=128m"]
    options = ["-w", "/candidate/runner", "-e", "HOME=/tmp"]
    prefix = ["docker", "run", *flags, "--mount", "type=bind,src=$PWD,dst=/candidate,readonly", *options]
    docker = ["docker", "run", *flags, "--name", name, "--mount", mount, *options]
    suite = ["--label", "omb-runner.unittest=experiments", "-e", "PYTHONPATH=src:test",
             "-e", "PYTHONDONTWRITEBYTECODE=1", _MERGE_IMAGE, "python3", "-B", "-m", "unittest",
             "discover", "-s", "test", "-p", "test_experiment*.py", "-v"]
    script = "runner/scripts/assessment_unittest.py"
    cat = ["git", "--no-replace-objects", "cat-file", "blob"]
    assess = ["-i", "--label", "omb-runner.unittest=assessment", _MERGE_IMAGE, "python3", "-I", "-B", "-"]
    args = shlex.split(command)
    if args == prefix + suite:
        return shlex.join(docker + suite)
    if args == cat + ["$" + "{OMB_DIFF_BASE}:" + script, "|"] + prefix + assess:
        if not _is_sha40(base):
            raise DeliverError("missing assessment script revision")
        source = ["git", "--no-replace-objects", "-C", str(root), "cat-file", "blob", f"{base}:{script}"]
        return shlex.join(source) + " | " + shlex.join(docker + assess)
    return None


def run_candidate_test(command, *, repo_root, log_path, timeout_sec, env_overrides=None, report_paths=()):
    """Mount the checkout read-only except for the verifier's declared report files."""
    name = f"omb-deliver-{uuid.uuid4().hex}"
    if any(char in str(repo_root) for char in ',\r\n"'):
        raise DeliverError("unsupported Docker mount path")
    mount = f"type=bind,src={repo_root},dst=/candidate,readonly"
    report_mounts = []
    root = Path(repo_root).resolve()
    for rel in report_paths:
        if not valid_report_path(rel) or (root / rel).resolve() != root / rel:
            raise DeliverError("unsafe candidate report path")
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if not target.is_file() or target.stat().st_nlink != 1:
                raise DeliverError("unsafe candidate report file")
        else:
            target.touch(mode=0o600, exist_ok=False)
        report_mounts.extend(["--mount", f"type=bind,src={target},dst=/candidate/{rel}"])
    env = ["-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "GIT_CONFIG_COUNT=1",
           "-e", "GIT_CONFIG_KEY_0=safe.directory", "-e", "GIT_CONFIG_VALUE_0=/candidate"]
    if base := (env_overrides or {}).get("OMB_DIFF_BASE"):
        env.extend(["-e", f"OMB_DIFF_BASE={base}"])
    # The monorepo's Runner CI uses the checked-in Task Planner fixture.
    fixture = Path("runner/test/fixtures/task-planner")
    if (Path(repo_root) / fixture).is_file():
        env.extend(["-e", f"OMB_TASK_PLANNER_BIN=/candidate/{fixture.as_posix()}"])
    # Accept only the existing pinned preflight's exact Docker envelope.
    # Its shell payload runs in the container, just like a plain command.
    preflight = ["docker", "run", *_CONTAINER_FLAGS, "--mount",
                 "type=bind,src=$PWD,dst=/candidate,readonly", "-w", "/candidate/runner",
                 "-e", "PYTHONPATH=src", "-e", "PYTHONDONTWRITEBYTECODE=1", _MERGE_IMAGE, "/bin/sh", "-ec"]
    args = shlex.split(command) if command.startswith("docker run ") else []
    if args[:-1] == preflight:
        options = ["-w", "/candidate/runner", "-e", "PYTHONPATH=src"]
        entry = [_MERGE_IMAGE, "/bin/sh", "-ec", args[-1]]
    else:
        options = ["--pull=never", "-w", "/candidate"]
        entry = [_PREPUSH_IMAGE, "/bin/sh", "-ec",
                 'ln -s /usr/local/bin/python3 /opt/homebrew/bin/python3 && exec /bin/sh -c "$1"',
                 "sh", command]
    docker = ["docker", "run", *_CONTAINER_FLAGS, "--name", name, "--mount", mount,
              *report_mounts, *options, *env, *entry]
    scoped = None if report_paths else _experiment_container(command, root, base, name, mount)
    succeeded = False
    try:
        result = integrations.run_verification_command(
            scoped or shlex.join(docker), repo_root=str(Path(repo_root).parent), log_path=log_path,
            timeout_sec=timeout_sec, posix_shell=True,
        )
        succeeded = result == (0, False)
        return result
    finally:
        if not succeeded:
            # A timed-out or disconnected client can leave its container running.
            try:
                subprocess.run(["docker", "rm", "-f", name], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass


def run_candidate_revision_test(revision, command, *, repo_root, **options):
    with candidate_test_checkout(Path(repo_root), revision) as checkout:
        return run_candidate_test(command, repo_root=str(checkout), **options)


def _prepush_guards(config, profile, checkout, base, head, log_dir, prefix, *, include_gating):
    """Respect the trusted push-only and shared rules even on a base synchronization."""
    if profile.get("require_branch_review_on_push"):
        raise DeliverError("branch_review_required_before_push")
    touched = changed_paths(checkout, base, head)
    failures, rules = [], []
    for scope in (("push", "gating") if include_gating else ("push",)):
        for item in repo_profile.evaluate_companion_path_rules(profile, touched, scope=scope):
            if not item["passed"] and item["enforcement"] == "block":
                failure = {"gate": "companion_paths", "rule": item["rule"],
                           "reason": "missing_required_companion_path", "message": item["message"]}
                if failure not in failures:
                    failures.append(failure)
        for rule in repo_profile.match_invariant_rules(profile, touched, scope=scope):
            if rule not in rules:
                rules.append(rule)
    if rules:
        with candidate_test_checkout(checkout, head) as isolated:
            _, _, inv_fails = repo_profile.run_invariant_rules(
                rules=rules, config=config, repo_root=str(isolated),
                command_prefix=f"export OMB_MISSING_LEDGER={shlex.quote(profile.get('missing_ledger', 'warn'))}; ",
                log_path_fn=lambda i: log_dir / f"{prefix}-{i}.log",
                run_command_fn=run_candidate_test,
                env_overrides={"OMB_DIFF_BASE": base},
                include_log_path=True, gate_name="repo_invariants",
            )
        failures.extend(inv_fails)
    return failures


def sync_candidate(
    config: RunnerConfig,
    state_dir: Path,
    run_id: str,
    *,
    pr: int,
    repository: str,
    owner: str,
    origin_url: str,
    base_ref: str,
    no_fix: bool,
    authorized: bool,
    expected_head: str | None = None,
    expected_ref: str | None = None,
    expected_base: str | None = None,
    pending_sync: dict | None = None,
    checkpoint_sync=None,
    managed=False,
    expected_recheck=None,
    poll_attempts: int = 45,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Synchronize PR branch with live base_ref (git merge, never rebase) and materialize candidate-ro."""
    validate_run_id(run_id)
    if not authorized:
        raise DeliverError("delivery not authorized")
    objects = ensure_objects_repo(state_dir, repository)
    pull, github_base = _resolve_pr_snapshot(repository, owner, pr, base_ref, require_live_base_match=False)
    head_ref = (pull.get("head") or {}).get("ref")
    title = str(pull.get("title") or f"PR #{pr}")
    if not isinstance(head_ref, str) or not head_ref.strip():
        raise DeliverError("PR head branch is missing")

    authenticated_git(objects, "fetch", "--no-write-fetch-head", "--no-tags", origin_url,
                      f"+refs/heads/{base_ref}:refs/deliver/base/{base_ref}",
                      f"+refs/heads/{head_ref}:refs/deliver/heads/{head_ref}")
    live_base = clean_git(objects, "rev-parse", f"refs/deliver/base/{base_ref}").stdout.strip()
    head_sha = clean_git(objects, "rev-parse", f"refs/deliver/heads/{head_ref}").stdout.strip()
    if not _is_sha40(live_base) or not _is_sha40(head_sha):
        raise DeliverError("could not resolve git-authoritative base or head SHA")
    if ((expected_ref and head_ref != expected_ref) or live_base != github_base
            or (expected_base and live_base != expected_base)):
        raise DeliverError("PR ref, head or base changed since authorization")
    if pending_sync:
        target = pending_sync.get("new_head")
        previous = pending_sync["previous_head"]
        sync_base = pending_sync["base"]
        if previous != expected_head or pending_sync["head_ref"] != head_ref:
            raise DeliverError("base-sync checkpoint does not match this run")
        if head_sha == target:
            if pending_sync.get("guards_pending"):
                raise DeliverError("base-sync ref advanced before pre-push checks")
            lineage = clean_git(objects, "rev-list", "--parents", "-n", "1", target).stdout.split()
            if lineage != [target, previous, sync_base]:
                raise DeliverError("base-sync checkpoint has unexpected commit parents")
            checkpoint_sync(None, target)
            expected_head, pending_sync = target, None
        elif head_sha != previous or sync_base != live_base:
            raise DeliverError("PR head or base changed during interrupted base-sync")
    if expected_head and head_sha != expected_head:
        raise DeliverError("PR ref, head or base changed since authorization")
    profile, policy, policy_sha256 = load_trusted_policy(objects, live_base)

    merge_base = clean_git(objects, "merge-base", live_base, head_sha).stdout.strip()
    if expected_recheck and (live_base, head_sha) != expected_recheck[:2]:
        raise DeliverError("base or head changed during preflight recheck")
    if merge_base != live_base:
        if expected_recheck:
            raise DeliverError("preflight recheck cannot change the branch")
        if no_fix or not authorized:
            return {
                "status": "blocked",
                "reason": "pr_branch_behind_base",
                "base_sha": live_base,
                "head_sha": head_sha,
            }
        if checkpoint_sync is None:
            raise DeliverError("base-sync requires a durable checkpoint")
        intent = {"previous_head": head_sha, "base": live_base, "head_ref": head_ref, "guards_pending": True}
        merged_head = pending_sync.get("new_head") if pending_sync else None
        if pending_sync and not merged_head:
            # The process may have died on either side of Git's HEAD update.
            path = _private_dir(state_dir, run_id) / "branch-rw"
            if (pending_sync != intent or path.resolve() != path
                    or repo_profile.resolve_git_common_dir(path) != path.with_suffix(".git")):
                raise DeliverError("invalid interrupted base-sync worktree")
            actual = clean_git(path, "rev-parse", "HEAD").stdout.strip()
            if actual != head_sha:
                merged_head = actual
        branch_rw = ensure_branch_worktree(state_dir, run_id, objects, merged_head or head_sha)
        if not merged_head:
            checkpoint_sync(intent, None)
            merge_proc = clean_git(
                branch_rw,
                "merge", "--no-edit", "--no-ff", live_base,
                "-m", f"Merge {base_ref} ({live_base[:8]}) into {head_ref}",
                check=False,
            )
            if merge_proc.returncode != 0:
                clean_git(branch_rw, "merge", "--abort", check=False)
                checkpoint_sync(None, None)
                return {
                    "status": "merge_conflict",
                    "reason": "merge_conflict_with_base",
                    "base_sha": live_base,
                    "head_sha": head_sha,
                    "branch_worktree": str(branch_rw),
                    "objects_dir": str(objects),
                    "profile": profile,
                    "policy": policy,
                    "policy_sha256": policy_sha256,
                    "detail": (merge_proc.stderr or merge_proc.stdout or "")[:2000],
                }
            merged_head = clean_git(branch_rw, "rev-parse", "HEAD").stdout.strip()
        if clean_git(branch_rw, "rev-list", "--parents", "-n", "1", merged_head).stdout.split() != [
                merged_head, head_sha, live_base]:
            raise DeliverError("unexpected local base-sync parents")
        if (clean_git(branch_rw, "status", "--porcelain", "--ignored", "-z", binary=True).stdout
                or clean_git(branch_rw, "rev-parse", f"{merged_head}^{{tree}}").stdout.strip()
                != clean_git(branch_rw, "merge-tree", "--write-tree", head_sha, live_base).stdout.splitlines()[0]):
            raise DeliverError("dirty or unexpected base-sync merge tree")
        checkpoint_sync({**intent, "new_head": merged_head}, None)
        if managed:
            return dict(status="prepush", base_sha=live_base, head_sha=head_sha, head_ref=head_ref,
                        new_head_sha=merged_head, branch_worktree=str(branch_rw), objects_dir=str(objects),
                        profile=profile, policy=policy, policy_sha256=policy_sha256)
        modified = _paths(branch_rw, "diff", "--no-renames", "--name-only", "--diff-filter=MDT",
                          "-z", live_base, merged_head, "--")
        if repo_profile.match_protected_spec_paths(profile, modified):
            raise DeliverError("protected_spec_requires_manual_base_sync")
        guards = _prepush_guards(config, profile, branch_rw, live_base, merged_head,
                                 state_dir / "runs" / run_id / "logs", f"base-sync-{live_base}", include_gating=False)
        if guards:
            raise DeliverError("base_sync_push_guard_failed")
        checkpoint_sync({"previous_head": head_sha, "new_head": merged_head,
                         "base": live_base, "head_ref": head_ref}, None)
        _push_commit_to_pr_branch(objects, branch_rw, origin_url, merged_head, head_ref,
                                  repository=repository, pr=pr, base_ref=base_ref,
                                  expected_base=live_base, expected_head=head_sha)
        checkpoint_sync(None, merged_head)
        head_sha = merged_head
        authenticated_git(objects, "fetch", "--no-write-fetch-head", "--no-tags", origin_url,
                          f"+refs/heads/{head_ref}:refs/deliver/heads/{head_ref}")

    # Poll until GitHub's PR head & merge_commit_sha reflect the synchronized head_sha
    merge_sha: str | None = None
    for attempt_idx in range(max(1, poll_attempts)):
        pull, current_live_base = _resolve_pr_snapshot(repository, owner, pr, base_ref, require_live_base_match=False)
        if current_live_base != live_base:
            raise DeliverError("base_advanced_during_sync")
        pr_head = (pull.get("head") or {}).get("sha")
        cand_merge = pull.get("merge_commit_sha")
        if (pr_head == head_sha and _is_sha40(cand_merge) and pull["head"]["ref"] == head_ref
                and pull["base"]["sha"] == live_base):
            fetch_m = authenticated_git(
                objects, "fetch", "--no-write-fetch-head", "--no-tags", origin_url,
                f"+refs/pull/{pr}/merge:refs/candidates/{cand_merge}",
                check=False,
            )
            if fetch_m.returncode == 0:
                actual = clean_git(objects, "rev-parse", f"refs/candidates/{cand_merge}").stdout.strip()
                if actual == cand_merge:
                    try:
                        _verify_identical_head_tree(objects, live_base, head_sha, cand_merge)
                        merge_sha = cand_merge
                        break
                    except DeliverError:
                        pass
        if attempt_idx + 1 < max(1, poll_attempts):
            sleep_fn(1.5)

    if expected_recheck and merge_sha != expected_recheck[2]:
        raise DeliverError("candidate changed during preflight recheck")
    if not merge_sha:
        return {
            "status": "blocked",
            "reason": "merge_candidate_unavailable",
            "base_sha": live_base,
            "head_sha": head_sha,
        }

    candidate_ro = _private_dir(state_dir, run_id) / "candidate-ro"
    _materialize_worktree(objects, candidate_ro, merge_sha, configure_identity=False)
    branch_rw_path = candidate_ro.with_name("branch-rw")

    touched = changed_paths(objects, live_base, merge_sha)
    plan = verification_policy.build_plan(policy, stage="merge", changed_paths=touched,
                                          review_base=live_base, merge_tree=(objects, merge_sha))

    candidate = DeliverCandidate(
        pr=pr,
        repository=repository,
        owner=owner,
        origin_url=origin_url,
        base_ref=base_ref,
        head_ref=head_ref,
        base=live_base,
        head=head_sha,
        merge=merge_sha,
        title=title,
    )
    return {
        "status": "ready",
        "candidate": candidate,
        "candidate_worktree": str(candidate_ro),
        "branch_worktree": str(branch_rw_path),
        "objects_dir": str(objects),
        "profile": profile,
        "policy": policy,
        "policy_sha256": policy_sha256,
        "changed_paths": touched,
        "verification_plan": plan,
    }


def check_control_plane_changes(
    repo_root: Path,
    base_sha: str,
    head_sha: str | None,
    initial_pr_paths: list[str],
    approval: dict[str, Any] | None,
    *,
    equivalent_shas: tuple[str | None, ...] = (),
) -> dict[str, Any]:
    """Detect newly introduced modifications to control-plane files not in initial PR diff."""
    touched = changed_paths(repo_root, base_sha, head_sha)
    initial_set = set(initial_pr_paths or [])
    new_cp = [
        p for p in touched
        if p not in initial_set and repo_profile.match_posix_glob(p, CONTROL_PLANE_PATTERNS)
    ]
    if not new_cp:
        return {"requires_approval": False, "paths": [], "approved": True, "fingerprint": None}
    fp = push_gate._compute_spec_change_fingerprint(repo_root, new_cp, commit_sha=head_sha)
    allowed_shas = {s for s in (head_sha, *equivalent_shas) if isinstance(s, str) and s}
    approved = (
        isinstance(approval, dict)
        and approval.get("approved") is True
        and sorted(approval.get("paths") or []) == sorted(new_cp)
        and approval.get("fingerprint") == fp
        and (not allowed_shas or approval.get("sha") in allowed_shas)
    )
    return {
        "requires_approval": not approved,
        "paths": new_cp,
        "approved": approved,
        "fingerprint": fp,
    }


def _git_porcelain_paths(repo_root: Path) -> list[str]:
    return sorted({row[3:] for row in _paths(
        repo_root, "status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "-z"
    )})


def finalize_and_push_fix(
    conn,
    config: RunnerConfig,
    run: dict[str, Any],
    ctx: dict[str, Any],
) -> dict[str, Any]:
    """Validate worker fix in branch-rw, run slice/pr preflight & guards, then push to PR branch."""
    if not run["authorized"] or ctx.get("deliver_no_fix"):
        raise DeliverError("fix is not authorized")
    branch_rw = Path(ctx["deliver_branch_worktree"])
    if (branch_rw != _private_dir(config.state_dir, run["run_id"]) / "branch-rw"
            or branch_rw.resolve() != branch_rw or repo_profile.resolve_git_common_dir(branch_rw) != branch_rw.with_suffix(".git")):
        raise DeliverError("unexpected repair checkout")
    prev_head = (
        ctx.get("deliver_unpushed_fix_sha")
        or ctx.get("deliver_current_head_sha")
        or (ctx.get("merge_candidate") or {}).get("head_sha")
    )
    base_sha = run["base_sha"]
    approved_head = ctx.get("deliver_pending_push_sha")
    if approved_head and integrations.policy_snapshot(str(branch_rw), approved_head) != hashlib.sha256(b"").hexdigest():
        raise DeliverError("repair changed while awaiting approval")

    # 1. Verify base merge if we were resolving a merge conflict
    pending_base = ctx.get("deliver_pending_base_merge_sha")
    if pending_base:
        mb = clean_git(branch_rw, "merge-base", pending_base, "HEAD", check=False).stdout.strip()
        if mb != pending_base:
            return {
                "status": "fix_failed",
                "failures": [{"gate": "deliver_sync", "reason": "base_branch_not_merged", "base_sha": pending_base}],
            }

    # 2. Ensure clean commit (auto-commit declared worker edits if worker forgot git commit)
    dirty_paths = _git_porcelain_paths(branch_rw)
    worker_out = ctx.get("last_worker_result") or {}
    if worker_out.get("status") != "completed":
        raise DeliverError("repair was not completed")
    if dirty_paths and not approved_head and not worker_out.get("commit_sha"):
        declared = set(worker_out.get("changed_files") or [])
        if declared and set(dirty_paths).issubset(declared):
            clean_git(branch_rw, "add", "--", *dirty_paths)
            clean_git(
                branch_rw, "commit", "-q", "-m",
                f"fix(deliver): address merge verification feedback (retry {run['retry_count']})",
            )
            dirty_paths = _git_porcelain_paths(branch_rw)

    new_head = clean_git(branch_rw, "rev-parse", "HEAD").stdout.strip()
    claimed = worker_out.get("commit_sha")
    if claimed and (not isinstance(claimed, str) or not re.fullmatch(r"[0-9a-f]{7,40}", claimed)
                    or not new_head.startswith(claimed)):
        raise DeliverError("worker_commit_sha_mismatch")
    if dirty_paths:
        return {
            "status": "fix_failed",
            "failures": [{"gate": "clean_commit", "reason": "working_tree_dirty", "paths": dirty_paths}],
        }
    if new_head == prev_head or clean_git(
            branch_rw, "merge-base", "--is-ancestor", prev_head, new_head, check=False).returncode:
        return {
            "status": "fix_failed",
            "failures": [{"gate": "clean_commit", "reason": "no_new_commit_created", "head": new_head}],
        }

    if ctx.get("delivery_generation"):
        return {"status": "prepush", "new_head_sha": new_head}

    # 3. Control-plane & protected-spec approval guards BEFORE pushing
    cp = check_control_plane_changes(
        branch_rw,
        ctx["deliver_current_head_sha"] if not pending_base else base_sha,
        new_head,
        [],
        ctx.get("control_plane_approval"),
    )
    if cp["requires_approval"]:
        return {
            "status": "needs_approval",
            "pause_reason": "control_plane_change_requires_approval",
            "kind": "control_plane",
            "paths": cp["paths"],
            "fingerprint": cp["fingerprint"],
            "new_head_sha": new_head,
        }

    profile = ctx.get("verification_repo_profile") or {}
    spec_profile = spec_successors.guard_profile(config, branch_rw, run, profile)
    if (spec_profile or {}).get("protected_spec_paths"):
        mod_del = _paths(branch_rw, "diff", "--no-renames", "--name-only", "--diff-filter=MDT",
                         "-z", base_sha, new_head, "--")
        modified_specs = repo_profile.match_protected_spec_paths(spec_profile, sorted(set(mod_del)))
        if modified_specs:
            fp = push_gate._compute_spec_change_fingerprint(branch_rw, modified_specs, commit_sha=new_head)
            approved = push_gate._has_valid_spec_change_approval(
                run, spec_paths=modified_specs, fingerprint=fp, sha=new_head,
            )
            if not approved:
                inherited = spec_successors.inherited(
                    conn, config, branch_rw, run, new_head, modified_specs, push=True, push_base=base_sha,
                )
                approved = inherited is not None
            if not approved:
                return {
                    "status": "needs_approval",
                    "pause_reason": "spec_change_requires_approval",
                    "kind": "protected_spec",
                    "paths": modified_specs,
                    "fingerprint": fp,
                    "new_head_sha": new_head,
                }

    # 4. Run local slice + pr stage preflight commands & companion/invariant rules before pushing
    policy = ctx.get("verification_policy")
    touched_paths = changed_paths(branch_rw, base_sha, new_head)
    failures: list[dict[str, Any]] = []
    log_dir = config.state_dir / "runs" / run["run_id"] / "logs"

    if isinstance(policy, dict):
        cmds: list[str] = []
        for stage_name in ("slice", "pr"):
            st_plan = verification_policy.build_plan(policy, stage=stage_name, changed_paths=touched_paths, review_base=base_sha)
            for cmd in st_plan.get("test_commands") or []:
                if cmd not in cmds:
                    cmds.append(cmd)
        if cmds:
            with candidate_test_checkout(branch_rw, new_head) as isolated:
                for idx, cmd in enumerate(cmds):
                    lpath = log_dir / f"deliver-prepush-r{run['retry_count']}-{idx}.log"
                    rc, timed_out = run_candidate_test(
                        cmd, repo_root=str(isolated), log_path=lpath,
                        timeout_sec=config.default_gate_timeout_sec, env_overrides={"OMB_DIFF_BASE": base_sha},
                    )
                    if timed_out or rc != 0:
                        failures.append({
                            "gate": "verification",
                            "reason": "deliver_prepush_test_failed",
                            "command": cmd,
                            "exit_code": rc,
                            "timed_out": timed_out,
                            "log_path": str(lpath),
                        })
                    elif fmt := integrations.detect_test_log_format(cmd, strict_unittest_log=bool(ctx.get("strict_unittest_log"))):
                        if not integrations.check_required_log(config, lpath, rc, timed_out, fmt=fmt).passed:
                            failures.append({"gate": "test_log", "reason": f"{fmt}_log_unverified", "log_path": str(lpath)})

    failures.extend(_prepush_guards(config, profile, branch_rw, base_sha, new_head, log_dir,
                                    f"deliver-prepush-inv-r{run['retry_count']}", include_gating=True))

    if failures:
        return {"status": "fix_failed", "failures": failures, "new_head_sha": new_head}

    # 5. Push verified fix commit to PR branch
    _push_commit_to_pr_branch(Path(ctx["deliver_objects_dir"]), branch_rw, ctx["deliver_origin_url"],
                              new_head, ctx["deliver_head_ref"], repository=ctx["deliver_repository"],
                              pr=ctx["deliver_pr"], base_ref=ctx["deliver_base_ref"], expected_base=base_sha,
                              expected_head=ctx["deliver_current_head_sha"])
    return {"status": "pushed", "new_head_sha": new_head}


def _status_on_commit(repository, sha):
    records = github_api(f"repos/{repository}/commits/{sha}/statuses?per_page=100")
    if not isinstance(records, list):
        raise DeliverError("invalid GitHub status list")
    return next((s for s in records if s.get("context") == STATUS_CONTEXT), {})


def _confirmed_merge(ctx, objects, pull, live_base):
    """Reconcile a previous request against the PR and its actual Git result."""
    identity = ctx["merge_candidate"]
    base, head = identity["base_sha"], identity["head_sha"]
    merged = pull.get("merge_commit_sha")
    if (pull["head"]["sha"] != head or pull["head"]["ref"] != ctx["deliver_head_ref"]
            or not _is_sha40(merged)):
        raise DeliverError("merged PR does not match the verified head")
    base_ref = ctx["deliver_base_ref"]
    fetched = f"refs/deliver/receipts/{ctx['deliver_pr']}"
    authenticated_git(objects, "fetch", "--no-tags", "--no-write-fetch-head",
                      ctx["deliver_origin_url"], f"+refs/heads/{base_ref}:{fetched}")
    tip = clean_git(objects, "rev-parse", fetched).stdout.strip()
    if (tip != live_base
            or clean_git(objects, "merge-base", "--is-ancestor", merged, tip, check=False).returncode
            or clean_git(objects, "rev-parse", f"{merged}^{{tree}}").stdout
            != clean_git(objects, "rev-parse", f"{identity['candidate_sha']}^{{tree}}").stdout):
        raise DeliverError("merged commit does not match the verified candidate tree on the base branch")
    lineage = clean_git(objects, "rev-list", "--parents", "-n", "1", merged).stdout.split()
    method = ctx["deliver_auto_merge"]
    if method == "rebase":
        # A linear replay is provable when the source and rewritten sequence
        # start at the same base and have the same tree at each step.
        source = clean_git(objects, "rev-list", "--reverse", "--first-parent", f"{base}..{head}").stdout.split()
        rewritten = clean_git(objects, "rev-list", "--reverse", "--first-parent",
                              f"{merged}~{len(source)}..{merged}").stdout.split() if source else []
        matches = bool(source) and len(source) == len(rewritten)
        before_source = before_rewritten = base
        for old, new in zip(source, rewritten):
            old_tree = clean_git(objects, "show", "-s", "--format=%P %T", old).stdout.split()
            new_tree = clean_git(objects, "show", "-s", "--format=%P %T", new).stdout.split()
            if old_tree != [before_source, new_tree[-1]] or new_tree[:-1] != [before_rewritten]:
                matches = False
                break
            before_source, before_rewritten = old, new
    else:
        matches = lineage == ([merged, base, head] if method == "merge" else [merged, base])
    if not matches:
        raise DeliverError("merged commit lineage does not bind the verified base")
    return merged


def publish_gate_result(
    config: RunnerConfig,
    state_dir: Path,
    run: dict[str, Any],
    ctx: dict[str, Any],
    *,
    desired_state: str,
) -> dict[str, Any]:
    """Re-verify exact PR/base SHAs, publish status, or reconcile an earlier merge."""
    pr = int(ctx["deliver_pr"])
    repository = str(ctx["deliver_repository"])
    identity = ctx.get("merge_candidate") or {}
    base_sha = identity.get("base_sha")
    head_sha = identity.get("head_sha")
    merge_sha = identity.get("candidate_sha")
    objects = Path(ctx["deliver_objects_dir"])

    if not run["authorized"] or desired_state not in ("success", "failure"):
        raise DeliverError("unauthorized publication")
    if not all(map(_is_sha40, (base_sha, head_sha, merge_sha))):
        return {"status": "blocked", "reason": "missing_candidate_identity"}

    if not merge_tests.matches(config, run, ctx, cached=True):
        return {"status": "blocked", "reason": "stale_merge_test_evidence"}
    if ctx.get("delivery_generation"):
        return _publish_owned(config, state_dir, run, ctx, desired_state=desired_state)
    auto_merge = ctx.get("deliver_auto_merge")
    closed_pull = None
    if desired_state == "success" and auto_merge in ("squash", "merge", "rebase"):
        pull, live_base = _resolve_pr_snapshot(repository, ctx["deliver_owner"], pr, ctx["deliver_base_ref"],
                                               require_live_base_match=False, allow_merged=True)
        if pull["state"] == "closed":
            closed_pull = pull
    if closed_pull is None and (moved := candidate_drift(ctx)):
        return moved
    _verify_identical_head_tree(objects, base_sha, head_sha, merge_sha)
    if desired_state == "success":
        profile, policy, digest = load_trusted_policy(objects, base_sha)
        plan = verification_policy.build_plan(policy, stage="merge", review_base=base_sha,
                                              changed_paths=changed_paths(objects, base_sha, merge_sha),
                                              merge_tree=(objects, merge_sha))
        preflight = ctx.get("verification_preflight") or {}
        results = preflight.get("results") or []
        if (run["state"] != "DELIVER_PUBLISH" or run["current_sha"] != merge_sha
                or run["base_sha"] != base_sha or digest != identity.get("policy_sha256")
                or ctx.get("verification_repo_profile") != profile or ctx.get("verification_policy") != policy
                or ctx.get("verification_plan") != plan or ctx.get("verification_specs") != plan["verification_specs"]
                or preflight.get("candidate_sha") != merge_sha or preflight.get("base_sha") != base_sha
                or preflight.get("failures") != [] or preflight.get("dirty") is not False
                or [r.get("command") for r in results] != plan["test_commands"]
                or any(r.get("exit_code") != 0 or r.get("timed_out") for r in results)
                or integrations.policy_snapshot(run["repo_root"], merge_sha) != hashlib.sha256(b"").hexdigest()):
            return {"status": "blocked", "reason": "stale_or_incomplete_merge_evidence"}
        gate = ctx.get("gate_summary") or {}
        if gate.get("passed") is not True or gate.get("failures") != []:
            return {"status": "blocked", "reason": "gate_summary_not_passed"}
        evidence = gate.get("checks") or {}
        if (evidence.get("verification") != results or evidence.get("repo_invariants") != preflight.get("invariant_results")
                or (evidence.get("repo_status") or {}).get("head") != merge_sha
                or (evidence.get("repo_status") or {}).get("dirty") is not False):
            return {"status": "blocked", "reason": "incomplete_gate_evidence"}
        checks = evidence.get("merge_gui") or {}
        for spec in plan["verification_specs"]:
            result = (evidence.get("verifying") or {}).get(spec["role"]) or {}
            if spec.get("required", True) and (
                result.get("verdict") != "pass" or result.get("checked_sha") != merge_sha
                or result.get("unverified_items") or result != (ctx.get("verification_results") or {}).get(spec["role"])
            ):
                return {"status": "blocked", "reason": "missing_required_merge_verifier"}
            if spec.get("strategy") == "code-review-deep":
                from .verifiers.common import _capture_diff_bundle, escape_paths

                step = (ctx.get("verifier_substeps") or {}).get(spec["role"]) or {}
                review = step.get("review_identity") or []
                bundle = _capture_diff_bundle(config, run, spec, state_dir / "runs" / run["run_id"],
                                              diff_base_sha=base_sha, verify_only=True)
                repo = Path(run["repo_root"])
                contract = integrations.canonical_digest(repo_profile.load_review_contract(
                    repo, profile, plan["changed_paths"], base=base_sha,
                ))
                expected = [base_sha, merge_sha, preflight.get("fingerprint"), contract, bundle["diff_sha256"],
                            bundle["patch_sha256"], escape_paths(plan["changed_paths"])]
                if (review != expected
                        or has_actionable_findings(result)
                        or result.get("review_base_sha") != base_sha
                        or result.get("changed_files_count") != len(plan["changed_paths"])
                        or any((step.get("finders", {}).get(k) or {}).get("checked_sha") != merge_sha
                               for k in ("finder1", "finder2"))):
                    return {"status": "blocked", "reason": "incomplete_deep_review_evidence"}
            if spec.get("required", True) and spec.get("strategy") in merge_gui.PUBLISHER_GUI_STRATEGIES:
                proof = checks.get(spec["role"]) or {}
                gui_digest = integrations.canonical_digest(checks)
                if (
                    proof.get("verdict") != "pass"
                    or proof.get("checked_sha") != merge_sha
                    or not proof.get("evidence")
                    or proof.get("unverified_items")
                    or identity.get("gui_sha256") != gui_digest
                ):
                    return {"status": "blocked", "reason": "missing_or_inconsistent_merge_gui_evidence"}

    published_shas: list[str] = []
    merged_sha = None
    if ctx.get("deliver_publish_status", True):
        # Reconcile a crash after the first POST against GitHub. The marker
        # binds status evidence to this run and the exact base/head/candidate.
        marker = integrations.canonical_digest([run["run_id"], repository, pr, identity])[:24]
        description = f"omb-runner merge candidate {desired_state} ({marker})"
        def matches_status(status):
            return (status.get("description"), status.get("state")) == (description, desired_state)

        already_published = matches_status(_status_on_commit(repository, merge_sha))
        if closed_pull is not None:
            if not already_published:
                raise DeliverError("merged PR is missing this run's candidate publication")
        else:
            if moved := candidate_drift(ctx):
                return {**moved, "published_shas": published_shas}
            if not already_published:
                res = github_api(
                    f"repos/{repository}/statuses/{merge_sha}", "--method", "POST",
                    "-f", f"state={desired_state}",
                    "-f", f"context={STATUS_CONTEXT}",
                    "-f", f"description={description}",
                    "-f", f"target_url=https://github.com/{repository}/pull/{pr}",
                )
                if (res.get("state"), res.get("context")) != (desired_state, STATUS_CONTEXT):
                    raise DeliverError("GitHub did not confirm the requested commit status")
                if not matches_status(_status_on_commit(repository, merge_sha)):
                    raise DeliverError("GitHub did not apply status to the verified merge candidate")
        published_shas.append(merge_sha)

    if closed_pull is not None:
        if not published_shas:
            raise DeliverError("cannot reconcile a merge without publication evidence")
        merged_sha = _confirmed_merge(ctx, objects, closed_pull, live_base)
    else:
        if moved := candidate_drift(ctx):
            return {**moved, "published_shas": published_shas}
    # The REST merge operation cannot pin the verified base and merge candidate.
    merge_blocked = closed_pull is None and desired_state == "success" and bool(auto_merge)
    return {
        "status": "blocked" if merge_blocked else "published",
        **({"reason": "auto_merge_base_binding_unavailable"} if merge_blocked else {}),
        "pr": pr,
        "repository": repository,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "candidate_sha": merge_sha,
        "github_status": desired_state if published_shas else None,
        "status_scope": "merge_candidate_only" if published_shas else None,
        "context": STATUS_CONTEXT,
        "published_shas": published_shas,
        "merged": merged_sha is not None,
        "merge_method": auto_merge if merged_sha else None,
        "merged_sha": merged_sha,
    }


def _publish_owned(
    config: RunnerConfig,
    state_dir: Path,
    run: dict[str, Any],
    ctx: dict[str, Any],
    *,
    desired_state: str,
) -> dict[str, Any]:
    """Re-verify exact PR/base SHAs, publish `omb-runner/merge` status, and optionally auto-merge."""
    pr = int(ctx["deliver_pr"])
    repository = str(ctx["deliver_repository"])
    owner = str(ctx["deliver_owner"])
    base_ref = str(ctx.get("deliver_base_ref") or "main")
    identity = ctx.get("merge_candidate") or {}
    base_sha = identity.get("base_sha")
    head_sha = identity.get("head_sha")
    merge_sha = identity.get("candidate_sha")
    objects = Path(ctx["deliver_objects_dir"])

    pull, live_base = _resolve_pr_snapshot(repository, owner, pr, base_ref, require_live_base_match=False)
    live_head = (pull.get("head") or {}).get("sha")
    live_merge = pull.get("merge_commit_sha")

    if desired_state == "success":
        if live_head != head_sha:
            return {"status": "blocked", "reason": "pr_head_moved_during_verification"}
        if live_base != base_sha:
            return {"status": "resync_base", "live_base_sha": live_base}
        if live_merge != merge_sha:
            return {"status": "blocked", "reason": "merge_candidate_moved_during_verification"}
        _verify_identical_head_tree(objects, base_sha, head_sha, merge_sha)
        gate = ctx.get("gate_summary") or {}
        if gate.get("passed") is not True:
            return {"status": "blocked", "reason": "gate_summary_not_passed"}
        checks = (gate.get("checks") or {}).get("merge_gui") or {}
        for spec in (ctx.get("verification_plan") or {}).get("verification_specs", []):
            if spec.get("required", True) and spec.get("strategy") in ("gui-external", "gui-background", "gui-live"):
                proof = checks.get(spec["role"]) or {}
                gui_digest = hashlib.sha256(
                    json.dumps(checks, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                if (
                    proof.get("verdict") != "pass"
                    or proof.get("checked_sha") != merge_sha
                    or not proof.get("evidence")
                    or proof.get("unverified_items")
                    or identity.get("gui_sha256") != gui_digest
                ):
                    return {"status": "blocked", "reason": "missing_or_inconsistent_merge_gui_evidence"}

    from . import trusted_review
    receipt = trusted_review.receipt(ctx, desired_state)
    pr_publication.bind_review(receipt, base=base_sha, head=head_sha, candidate=merge_sha, state=desired_state)

    def validate_snapshot():
        deliver_target = trusted_review.receipt(ctx, desired_state)
        if deliver_target != receipt:
            raise pr_ownership.OwnershipError("review changed before publication")
        _verify_identical_head_tree(objects, base_sha, head_sha, merge_sha)
        if load_trusted_policy(objects, base_sha)[2] != identity["policy_sha256"]:
            raise pr_ownership.OwnershipError("policy changed before publication")
        current, actual_base = _resolve_pr_snapshot(repository, owner, pr, base_ref)
        if (actual_base != base_sha or current["head"]["sha"] != head_sha
                or current.get("merge_commit_sha") != merge_sha
                or current["head"]["ref"] != ctx["deliver_head_ref"]):
            raise pr_ownership.OwnershipError("PR changed before publication")

    validate_snapshot()
    published_shas: list[str] = []
    if ctx.get("deliver_publish_status", True) and _is_sha40(merge_sha) and _is_sha40(head_sha):
        for sha in dict.fromkeys((merge_sha, head_sha)):
            pr_publication.publish_status(
                repository, pr, sha=sha, state=desired_state, base=base_sha, head=head_sha,
                candidate=merge_sha, validate=validate_snapshot, github=github_api,
            )
            published_shas.append(sha)

    merge_receipt = None
    auto_merge = ctx.get("deliver_auto_merge")
    if desired_state == "success" and auto_merge in ("squash", "merge", "rebase"):
        merge_receipt = pr_publication.merge(
            repository, pr, base=base_sha, head=head_sha, candidate=merge_sha, method=auto_merge,
            validate=validate_snapshot, github=github_api,
            transmit=lambda: github_pr_merge(repository, pr, method=auto_merge, match_head_commit=head_sha),
        )

    return {
        "status": "published",
        "pr": pr,
        "repository": repository,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "candidate_sha": merge_sha,
        "github_status": desired_state,
        "context": STATUS_CONTEXT,
        "published_shas": published_shas,
        "merged": bool(merge_receipt and merge_receipt.get("merged")),
        "merge_method": auto_merge if merge_receipt else None,
    }
