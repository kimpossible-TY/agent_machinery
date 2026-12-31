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

OWNER = "kimpossible-TY"
REPOSITORY = f"{OWNER}/agent_machinery"
ORIGIN = f"https://github.com/{REPOSITORY}.git"
CONTEXT = "omb-runner/merge"
PULL_ENDPOINT = f"repos/{REPOSITORY}/pulls"


class GateError(RuntimeError):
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
    proc = command(
        [str(runtime / "runner/bin/omb-runner"), "--state-dir", str(state_dir), *args],
        # VM admission and each actual model/test step have separate deadlines.
        # Killing the state machine between them would lose durable evidence.
        cwd=runtime, env=env, check=False,
        timeout=None if env.get("OMB_VM_CAPACITY") == "1" else 3600,
    )
    try:
        result = json.loads(proc.stdout)
    except ValueError as exc:
        raise GateError("runner failed to return structured merge evidence") from exc
    return proc.returncode, result


def verify(runtime, state_dir, checkout, candidate, policy_digest):
    code, result = run_review(runtime, state_dir, checkout, candidate)
    return validate_evidence(code, result, candidate, policy_digest)


def validate_evidence(code, result, candidate, policy_digest):
    if (type(code) is not int or not isinstance(result, dict)
            or result.get("current_sha", candidate.merge) != candidate.merge
            or result.get("base_sha", candidate.base) != candidate.base):
        raise GateError("runner evidence is not for this candidate")
    identity = result.get("merge_candidate") or {}
    if (identity.get("candidate_sha"), identity.get("base_sha"), identity.get("policy_sha256")) != (
        candidate.merge, candidate.base, policy_digest,
    ):
        raise GateError("runner evidence does not match the trusted candidate and policy")
    if (result.get("verification_plan") or {}).get("stage") != "merge":
        raise GateError("runner evidence did not use merge policy")
    state = result.get("state")
    gate = result.get("gate_summary") or {}
    if (state == "DONE" and code == 0 and gate.get("passed") is True
            and gate.get("failures", []) == []):
        checks = (gate.get("checks") or {}).get("merge_gui") or {}
        for spec in result["verification_plan"].get("verification_specs", []):
            if spec.get("required", True) and spec.get("strategy") in ("gui-external", "gui-background", "gui-live"):
                proof = checks.get(spec["role"]) or {}
                if (proof.get("verdict") != "pass" or proof.get("checked_sha") != candidate.merge
                        or not proof.get("evidence") or proof.get("unverified_items")
                        or identity.get("gui_sha256") != hashlib.sha256(json.dumps(
                            checks, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                        ).encode()).hexdigest()):
                    raise GateError("missing or inconsistent merge GUI evidence")
        return "success", result
    if state in {"BLOCKED", "FAILED"} and code == 1:
        return "failure", result
    raise GateError(f"runner did not reach a publishable terminal state: {state}")


def publish(number, candidate, state, run_id, state_dir):
    if state not in ("success", "failure"):
        raise GateError("unexpected publication state")
    if resolve_candidate(number) != candidate:
        raise GateError("main or the PR head moved during verification")
    require_identical_head_tree(state_dir / "candidates.git", candidate)
    # Some GitHub rulesets require the status on the PR head. Both SHAs have the tested tree.
    for sha in dict.fromkeys((candidate.merge, candidate.head)):
        if resolve_candidate(number) != candidate:
            raise GateError("main or the PR head moved during publication")
        result = github(
            f"repos/{REPOSITORY}/statuses/{sha}", "--method", "POST",
            "-f", f"state={state}", "-f", f"context={CONTEXT}",
            "-f", f"description=omb-runner merge candidate {state}",
            "-f", f"target_url=https://github.com/{REPOSITORY}/pull/{number}",
        )
        if (result.get("state"), result.get("context"), result.get("sha", sha)) != (state, CONTEXT, sha):
            raise GateError("GitHub did not confirm the requested status")
    print(json.dumps({"pr": number, "candidate_sha": candidate.merge, "head_sha": candidate.head,
                      "base_sha": candidate.base, "github_status": state, "context": CONTEXT,
                      "run_id": run_id}))
