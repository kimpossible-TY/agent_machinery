"""VM review receipts and owner-side publication for the pinned checkout.

Loaded directly by omb-vm-merge-gate on the controller and trusted worker.
The local single-shot CLI uses Deliver, which has its own publication policy.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from omb_runner import merge_contract, pr_ownership, pr_publication

OWNER = "kimpossible-TY"
REPOSITORY = f"{OWNER}/agent_machinery"
ORIGIN = f"https://github.com/{REPOSITORY}.git"
CONTEXT = "omb-runner/merge"
PULL_ENDPOINT = f"repos/{REPOSITORY}/pulls"


class GateError(ValueError):
    pass


@dataclass(frozen=True)
class Candidate:
    base: str
    head: str
    merge: str


def command(argv, *, cwd=None, env=None, timeout=30, check=True, umask=-1):
    return subprocess.run(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=timeout, check=check, umask=umask,
    )


def github(endpoint, *args):
    return json.loads(command(["gh", "api", endpoint, *args]).stdout)


def git(repo, *args, umask=-1):
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    return command(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        env=env, timeout=120, umask=umask,
    ).stdout.strip()


def resolve_candidate(number):
    pull = github(f"{PULL_ENDPOINT}/{number}")
    base = pull.get("base") or {}
    head = pull.get("head") or {}
    if (
        pull.get("state") != "open"
        or pull.get("draft") is not False
        or (pull.get("user") or {}).get("login") != OWNER
        or (base.get("repo") or {}).get("full_name") != REPOSITORY
        or (head.get("repo") or {}).get("full_name") != REPOSITORY
        or base.get("ref") != "main"
    ):
        raise GateError("pilot accepts only open, ready same-repository PRs by the owner into main")

    latest = github(f"repos/{REPOSITORY}/git/ref/heads/main")["object"]["sha"]
    candidate = Candidate(base.get("sha"), head.get("sha"), pull.get("merge_commit_sha"))
    if not all(isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha)
               for sha in (candidate.base, candidate.head, candidate.merge)):
        raise GateError("GitHub has not produced an exact merge candidate")
    if candidate.base != latest:
        raise GateError("main advanced while resolving the candidate")
    return candidate


def trusted_policy_digest(runtime, candidate):
    if git(runtime, "rev-parse", "HEAD") != candidate.base or git(
        runtime, "status", "--porcelain=v1", "--untracked-files=all",
    ):
        raise GateError("run this publisher from a clean checkout at the current GitHub main SHA")
    entry = git(runtime, "ls-tree", candidate.base, "--", ".omb-runner.json")
    if not entry.startswith(("100644 blob ", "100755 blob ")):
        raise GateError("trusted main does not contain an ordinary .omb-runner.json")
    profile = json.loads(git(runtime, "show", f"{candidate.base}:.omb-runner.json"))
    if "verification_policy" not in profile:
        raise GateError("trusted main does not have a stage verification policy")
    data = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def require_identical_head_tree(objects, candidate):
    if git(objects, "merge-base", candidate.base, candidate.head) != candidate.base:
        raise GateError("update the PR branch to the latest main before running the gate")
    head_tree = git(objects, "rev-parse", f"{candidate.head}^{{tree}}")
    merge_tree = git(objects, "rev-parse", f"{candidate.merge}^{{tree}}")
    if head_tree != merge_tree:
        raise GateError("the PR head tree does not match the exact merge candidate")


@contextmanager
def candidate_checkout(state_dir, number, candidate, *, persistent=None):
    # A stable, separate object store gives retries the same runner repository identity.
    objects = state_dir / "candidates.git"
    objects.mkdir(mode=0o700, exist_ok=True)
    git(objects, "init", "--bare", "-q")
    git(objects, "fetch", "--no-write-fetch-head", "--no-tags", ORIGIN,
        f"refs/pull/{number}/merge:refs/candidates/{candidate.merge}")
    actual = git(objects, "rev-parse", f"refs/candidates/{candidate.merge}")
    if actual != candidate.merge:
        raise GateError("GitHub's merge ref moved before checkout")
    lineage = git(objects, "rev-list", "--parents", "-n", "1", candidate.merge).split()
    if lineage != [candidate.merge, candidate.base, candidate.head]:
        raise GateError("merge candidate has unexpected base or PR head")
    require_identical_head_tree(objects, candidate)
    if persistent is not None:
        # Quota resumption must use the original checkout and catalog paths.
        if not persistent.exists():
            # The worker uses umask 077. Container root with all capabilities
            # dropped needs ordinary read/traverse bits on the public checkout.
            # Keep its parent, runner state and logs private.
            if persistent.parent.stat().st_mode & 0o077:
                raise GateError("persistent checkout needs a private parent")
            git(objects, "worktree", "add", "--quiet", "--detach", str(persistent), candidate.merge,
                umask=0o022)
        common = git(persistent, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if (Path(common).resolve() != objects.resolve() or persistent.is_symlink()
                or git(persistent, "rev-parse", "HEAD") != candidate.merge
                or git(persistent, "status", "--porcelain=v1", "--untracked-files=all")):
            raise GateError("saved checkout does not match merge candidate")
        yield persistent
        return
    with tempfile.TemporaryDirectory(prefix="candidate-", dir=state_dir) as workspace:
        checkout = Path(workspace) / "checkout"
        git(objects, "worktree", "add", "--quiet", "--detach", str(checkout), candidate.merge)
        try:
            yield checkout
        finally:
            git(objects, "worktree", "remove", "--force", str(checkout))


def run_review(runtime, state_dir, checkout, candidate, *, preview=False):
    return run_runner(runtime, state_dir, [
        "review", "--repo", str(checkout), "--stage", "merge", "--base", candidate.base,
        "--candidate-sha", candidate.merge, *(["--preview-policy"] if preview else []),
    ])


def run_runner(runtime, state_dir, args):
    # Keep the publisher's GitHub token environment variables out of the runner.
    env = {
        key: value for key, value in os.environ.items()
        if key not in {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
    }
    env["AGENT_MACHINERY_ROOT"] = str(runtime)
    argv = [str(runtime / "runner/bin/omb-runner"), "--state-dir", str(state_dir), *args]
    owner = pr_ownership.current(required=False)
    if owner is not None:
        proc = owner.run_review(argv, cwd=runtime, env=env, stderr=subprocess.PIPE, timeout=3600)
    else:
        proc = command(argv, cwd=runtime, env=env, check=False,
                       timeout=None if env.get("OMB_VM_CAPACITY") == "1" else 3600)
    try:
        result = json.loads(proc.stdout)
    except ValueError as exc:
        raise GateError("runner failed to return structured merge evidence") from exc
    return proc.returncode, result


def subject(candidate, policy_digest):
    return dict(base=candidate.base, head=candidate.head, candidate=candidate.merge, policy=policy_digest)


def check_recheck(candidate, policy_digest, preview, *, number=None):
    """Consult the controller ledger before dispatch, including a remote review."""
    from omb_runner import delivery_recheck
    owner = pr_ownership.current(required=False)
    key = merge_contract.preflight_key(subject(candidate, policy_digest), preview["verification_plan"], candidate.base)
    if owner is not None:
        owner.guarded(lambda db, row: delivery_recheck.require_available(db, row["scope"], key))
    elif number is not None:
        scope = pr_publication.scope_for(REPOSITORY, number, github)
        with pr_ownership._transaction() as db:
            delivery_recheck.require_available(db, scope.key, key)


def verify(runtime, state_dir, checkout, candidate, policy_digest):
    code, preview = run_review(runtime, state_dir, checkout, candidate, preview=True)
    if code != 0:
        raise GateError("could not preview trusted merge policy")
    try:
        merge_contract.validate_preview(preview, **subject(candidate, policy_digest))
        check_recheck(candidate, policy_digest, preview)
    except merge_contract.Recheck as exc:
        raise GateError(str(exc)) from exc
    code, result = run_review(runtime, state_dir, checkout, candidate)
    return validate_evidence(code, result, candidate, policy_digest, preview)


def validate_evidence(code, result, candidate, policy_digest, preview=None):
    try:
        receipt = merge_contract.Receipt.issue(code, result, preview, **subject(candidate, policy_digest))
        outcome = json.loads(receipt.packet)["outcome"]
        if pr_ownership.current(required=False) is not None:
            pr_publication.bind_review(receipt, base=candidate.base, head=candidate.head,
                                       candidate=candidate.merge, state=outcome)
        return outcome, result
    except merge_contract.Recheck as exc:
        raise GateError(str(exc)) from exc


def publishing_owner(number, candidate, args):
    scope = pr_publication.scope_for(REPOSITORY, number, github)
    run_id = f"publisher-{number}-{candidate.merge}"
    return scope.claim(run_id, run_key=run_id, session=pr_ownership.session_name(args.owner_session),
                       detached=args.detached, takeover=args.takeover)


def publish_merge(number, candidate, validate, transmit):
    return pr_publication.merge(REPOSITORY, number, base=candidate.base, head=candidate.head,
                                candidate=candidate.merge, method="merge", validate=validate,
                                transmit=transmit, github=github)


def publish(number, candidate, state, run_id, state_dir):
    if state not in ("success", "failure"):
        raise GateError("unexpected publication state")
    if resolve_candidate(number) != candidate:
        raise GateError("main or the PR head moved during verification")
    require_identical_head_tree(state_dir / "candidates.git", candidate)
    def validate():
        if resolve_candidate(number) != candidate:
            raise GateError("main or the PR head moved during publication")

    for sha in dict.fromkeys((candidate.merge, candidate.head)):
        pr_publication.publish_status(
            REPOSITORY, number, sha=sha, state=state, base=candidate.base, head=candidate.head,
            candidate=candidate.merge, validate=validate, github=github,
        )
    print(json.dumps({"pr": number, "candidate_sha": candidate.merge, "head_sha": candidate.head,
                      "base_sha": candidate.base, "github_status": state, "context": CONTEXT,
                      "run_id": run_id}))
