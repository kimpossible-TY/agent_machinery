"""GitHub effects shared by local delivery and the Mac side of the VM gate."""
from __future__ import annotations

import json
import re
import subprocess

from . import merge_contract, pr_ownership as ownership

CONTEXT = "omb-runner/merge"
PROJECT = "kimpossible-TY/agent_machinery"
GITHUB_ACTIONS_APP_ID = 15368
UBUNTU_CHECK = "unittest (ubuntu-latest)"


def _github(endpoint, *args):
    proc = subprocess.run(["gh", "api", endpoint, *args], capture_output=True, text=True,
                          timeout=30, check=True)
    return json.loads(proc.stdout)


def scope_for(repository, number, github):
    obj = github(f"repos/{repository}")
    if obj.get("full_name") != repository:
        raise ownership.OwnershipError("repository changed")
    scope = ownership.Scope(obj["id"], number)
    scope.key  # Validate even for the read-only path.
    return scope


def _bound(repository, pr, github):
    owner = ownership.current()
    owner.check()
    if owner.scope != scope_for(repository, pr, github):
        raise ownership.OwnershipError("delivery owner does not match target")
    return owner


def _status_text(state, operation):
    return f"omb-runner merge candidate {state} ({operation})"


def _pull_url(repo, pr):
    return f"https://github.com/{repo}/pull/{pr}"


def bind_review(receipt, *, base, head, candidate, state):
    owner = ownership.current()
    if not isinstance(receipt, merge_contract.Receipt):
        raise ownership.OwnershipError("missing trusted merge receipt")
    metadata = receipt.check(base=base, head=head, candidate=candidate, state=state)
    owner.remember(receipt, dict(**metadata, base=base, head=head, candidate=candidate, state=state))
    owner.review = receipt
    return metadata


def _confirmed(owner, base, head, candidate, state):
    if not isinstance(owner.review, merge_contract.Receipt):
        raise ownership.OwnershipError("publish requires a validated review")
    return owner.review.check(base=base, head=head, candidate=candidate, state=state)


def publish_status(repository, pr, *, sha, state, base, head, candidate, validate, github):
    owner = _bound(repository, pr, github)
    if state not in ("success", "failure") or sha not in (head, candidate):
        raise ownership.OwnershipError("invalid publication target")
    record = _confirmed(owner, base, head, candidate, state)
    detail = dict(repo=repository, pr=pr, sha=sha, state=state, base=base, head=head, candidate=candidate,
                  **record)
    pair = owner.scope.inspect().get("publication")
    if pair:
        first = pair["first_op"]["detail"]
        same = (first["base"], first["head"], first["candidate"]) == (base, head, candidate)
        if same and first["state"] == state and pair["digest"] != record["review_sha256"]:
            raise ownership.OwnershipError("different review already published for this candidate")
        if same and pair["digest"] == record["review_sha256"]:
            previous = pair["candidate_status" if sha == candidate else "head_status"]
            if previous is not None:
                validate()
                statuses = github(f"repos/{repository}/commits/{sha}/statuses?per_page=100")
                latest = next((s for s in statuses if s.get("context") == CONTEXT), None)
                if not latest or (latest.get("id"), latest.get("state")) != (previous, state):
                    raise ownership.OwnershipError("previously published status changed")
                return latest
        elif pair["head_status"] is None and (same or not pair["reconciled"]):
            raise ownership.OwnershipError("cannot replace partial publication")
    if sha != candidate and (not pair or pair["digest"] != record["review_sha256"]):
        raise ownership.OwnershipError("publish the verified candidate first")

    def check():
        validate()
        if _confirmed(owner, base, head, candidate, state) != record:
            raise ownership.OwnershipError("review changed while awaiting consent")

    def transmit(operation):
        result = github(
            f"repos/{repository}/statuses/{sha}", "--method", "POST",
            "-f", f"state={state}", "-f", f"context={CONTEXT}",
            "-f", f"description={_status_text(state, operation)}",
            "-f", f"target_url={_pull_url(repository, pr)}",
        )
        if (result.get("state") != state or result.get("context") != CONTEXT
                or result.get("sha", sha) != sha
                or type(result.get("id")) is not int or result["id"] <= 0
                or result.get("description") != _status_text(state, operation)
                or result.get("target_url") != _pull_url(repository, pr)):
            raise ownership.OwnershipError("GitHub did not confirm status")
        return result

    return owner.send("status", detail, check, transmit)


def push(repository, pr, *, ref, before, after, base, validate, transmit, github, receipt):
    owner = _bound(repository, pr, github)
    detail = dict(repo=repository, pr=pr, ref=ref, before=before, after=after, base=base)
    plan = receipt["decision"]
    if (receipt.get("passed") is not True or receipt.get("failures") != []
            or receipt.get("generation") != owner.generation or plan.get("missing") != []
            or set(plan["required"]) != set(plan["approvals"])
            or any(plan["target"].get(k) != v for k, v in detail.items())):
        raise ownership.OwnershipError("push requires complete prepush evidence for this target")
    detail.update(prepush_sha256=merge_contract.digest(receipt), plan_sha256=plan["plan_sha256"],
                  policy_sha256=plan["target"]["policy_sha256"], approvals=sorted(plan["approvals"]))
    if "reviewed_repair" in plan:
        detail["reviewed_failure_sha256"] = plan["reviewed_repair"]["evidence_sha256"]
    if "supplement" in plan:
        detail.update(supplement_sha256=plan["supplement"]["evidence_sha256"],
                      proposal=plan["supplement"]["proposal"])
    def send(_):
        try:
            return transmit()
        except Exception as exc:
            # The transport may have sent the update. Preserve the local checkpoint for reconciliation.
            raise ownership.OwnershipError("unknown push result, reconcile before continuing") from exc

    return owner.send("push", detail, validate, send)


def merge(repository, pr, *, base, head, candidate, method, validate, transmit, github):
    owner = _bound(repository, pr, github)
    pair = owner.scope.inspect().get("publication")
    if not pair or pair["head_status"] is None:
        raise ownership.OwnershipError("merge requires a confirmed pair of statuses")
    receipt = owner.saved_review(pair["digest"])
    record = receipt.check(base=base, head=head, candidate=candidate, state="success")
    if record["review_sha256"] != pair["digest"]:
        raise ownership.OwnershipError("saved merge evidence changed")
    detail = dict(repo=repository, pr=pr, base=base, head=head, candidate=candidate, method=method, **record)

    def check():
        status_ids = [pair["candidate_status"], pair["head_status"]]
        if repository == PROJECT:
            proof = require_final_ci(repository, pr, head, base, candidate, github,
                                     status_ids=status_ids)
            require_strict_main(repository, github)
            owner.record("final_ci", proof)
        else:
            for sha, expected in zip((candidate, head), status_ids):
                _latest_success(repository, pr, sha, github, expected)
        validate()

    def do_merge(_):
        receipt = transmit()
        if receipt.get("merged") is not True:
            raise ownership.OwnershipError("GitHub did not confirm the merge")
        return receipt

    return owner.send("merge", detail, check, do_merge)


def observe_effect(scope, operation, github=None):
    """Reconciliation is read-only. Lack of evidence never authorizes a replay."""
    github = github or _github
    detail = operation["detail"]
    repo, pr = detail["repo"], detail["pr"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or scope != scope_for(repo, pr, github):
        return None
    root = f"repos/{repo}"
    if operation["action"] == "status":
        statuses = github(f"{root}/commits/{detail['sha']}/statuses?per_page=100")
        for status in statuses:
            if (status.get("context") == CONTEXT and status.get("state") == detail["state"]
                    and status.get("description") == _status_text(detail["state"], operation["id"])
                    and status.get("target_url") == _pull_url(repo, pr)
                    and (status.get("creator") or {}).get("login") == repo.split("/")[0]
                    and type(status.get("id")) is int):
                return {"status_id": status["id"]}
        return None
    pull = github(f"{root}/pulls/{pr}")
    head = pull.get("head") or {}
    if head.get("repo", {}).get("id") != scope.repo_id:
        return None
    if operation["action"] == "push":
        if head.get("ref") == detail["ref"] and head.get("sha") == detail["after"]:
            return {"head": head["sha"]}
    elif operation["action"] == "merge":
        if pull.get("merged") is True and head.get("sha") == detail["head"] and pull.get("merge_commit_sha"):
            return {"merge": pull["merge_commit_sha"]}
    return None


def _required_main_check(repository, check):
    if not isinstance(check, dict):
        return False
    if check.get("context") == CONTEXT:
        return True
    # This repository pins the Actions job on every PR. Its Runner status
    # pair and final CI are still checked separately immediately before merge.
    return (repository == PROJECT and check.get("context") == UBUNTU_CHECK
            and type(check.get("integration_id")) is int
            and check["integration_id"] == GITHUB_ACTIONS_APP_ID)


def require_strict_main(repository, github):
    # The merge API pins the head only. The server must reject a stale base
    # even if main advances after the publisher's final local read.
    rules = github(f"repos/{repository}/rules/branches/main")
    for rule in rules:
        params = rule.get("parameters") or {}
        rule_id = rule.get("ruleset_id")
        if (rule.get("type") == "required_status_checks" and type(rule_id) is int
                and params.get("strict_required_status_checks_policy") is True
                and any(_required_main_check(repository, c) for c in params.get("required_status_checks", []))):
            detail = github(f"repos/{repository}/rulesets/{rule_id}")
            if (detail.get("enforcement") == "active" and detail.get("target") == "branch"
                    and detail.get("bypass_actors") == []):
                return
    raise ownership.OwnershipError("merge requires strict main checks without bypass actors")


def _latest_success(repository, number, sha, github, expected_id):
    statuses = github(f"repos/{repository}/commits/{sha}/statuses?per_page=100")
    row = next((entry for entry in statuses if entry.get("context") == CONTEXT), None)
    if not (row and row.get("state") == "success" and row.get("sha", sha) == sha
            and row.get("target_url") == _pull_url(repository, number)):
        raise ownership.OwnershipError("missing trusted merge status")
    if expected_id is not None and row.get("id") != expected_id:
        raise ownership.OwnershipError("merge status changed after publication")
    return row


def require_final_ci(repository, number, head, base, candidate, github, *, status_ids=None):
    """Match status-triggered workflow to the PR head AND its trusted main commit."""
    root = f"repos/{repository}"
    login = repository.split("/")[0]
    pair = []
    for sha in (candidate, head):
        row = _latest_success(repository, number, sha, github,
                              status_ids[len(pair)] if status_ids is not None else None)
        if row["creator"]["login"] != login:
            raise ownership.OwnershipError("missing trusted merge status")
        pair.append(row["created_at"])
    if pair[0] > pair[1]:
        raise ownership.OwnershipError("status order changed")
    runs = github(f"{root}/actions/workflows/runner-test.yml/runs?event=status&per_page=100")
    run = next((r for r in runs["workflow_runs"]
                if r["display_title"] == f"runner-test final head {head}"
                and r["head_sha"] == base and r["event"] == "status" and r["created_at"] >= pair[1]), None)
    if not (run and run["status"] == "completed" and run["conclusion"] == "success"
            and run["actor"]["login"] == login):
        raise ownership.OwnershipError("final CI is not confirmed on this base/head")
    jobs = github(f"{root}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
    required = {"candidate", UBUNTU_CHECK, "unittest (macos-latest)"}
    rows = [j for j in jobs["jobs"] if j["name"] in required]
    if ({j["name"] for j in rows} != required or len(rows) != len(required)
            or any((j["status"], j["conclusion"], j["head_sha"]) != ("completed", "success", base)
                   for j in rows)):
        raise ownership.OwnershipError("final CI requires both Ubuntu and macOS")
    return dict(run_id=run["id"], attempt=run["run_attempt"], base=base, head=head,
                candidate=candidate, status_ids=status_ids)
