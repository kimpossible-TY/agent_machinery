"""Bind Runner delivery checkpoints to the host-wide PR owner."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import os
import sqlite3
from pathlib import Path
import time

from . import deliver, merge_contract, pr_ownership as ownership, pr_publication, review_budget_store as budgets, store


def run_identity(config, run_id):
    return hashlib.sha256(
        f"{config.db_path.resolve()}\n{config.state_dir.resolve()}\n{run_id}".encode()
    ).hexdigest()


@contextmanager
def bind(config, run_id, ctx, *, session=None, detached=False, takeover=None, adopting=False,
         partial_review=None):
    if not ctx.get("deliver_mode"):
        yield None
        return
    repo, pr = ctx["deliver_repository"], ctx["deliver_pr"]
    scope = pr_publication.scope_for(repo, pr, deliver.github_api)
    if scope.repo_id != ctx.get("delivery_repo_id", scope.repo_id):
        raise ownership.OwnershipError("repository identity changed since approval")
    if not (ctx.get("managed_delivery") or ctx.get("delivery_generation") or adopting):
        with ownership._driver(scope.key):
            if scope.inspect()["state"] != "unclaimed":
                raise ownership.OwnershipError("registered delivery requires its controller")
            yield None
        return
    state_key = run_identity(config, run_id)
    if adopting and not takeover and scope.inspect()["state"] != "unclaimed":
        raise ownership.OwnershipError("explicit takeover required for a registered delivery")
    if ctx.get("delivery_generation") and takeover is None:
        if detached and not ctx.get("delivery_detached"):
            raise ownership.OwnershipError("an attached run cannot silently become detached")
        detached = ctx.get("delivery_detached", False)
    with scope.claim(run_id, run_key=state_key, session=ownership.session_name(session),
                     detached=detached, takeover=takeover, resume=ctx.get("delivery_generation"),
                     partial_review=partial_review) as owner:
        with ownership.watch_spawns(config.state_dir, run_id, owner):
            stamp(ctx, owner)
            yield owner


def stamp(ctx, owner):
    if ctx.get("delivery_interruption"):
        ctx.setdefault("delivery_interruptions", []).append(ctx.pop("delivery_interruption"))
    ctx.update(delivery_generation=owner.generation, delivery_detached=owner.detached,
               delivery_repo_id=owner.scope.repo_id)


def interrupted(conn, run_id, owner, now):
    """Keep the resumable stage and budget. Never convert cancellation into a defect."""
    ended = owner.interrupt()
    run = store.load_run(conn, run_id)
    state = run["state"]
    if state not in ("VERIFYING", "DELIVER_PREPUSH", "DELIVER_PUBLISH", "EXECUTING"):
        return
    ctx = run["context"]
    if ctx.get("delivery_generation") != owner.generation:
        return
    if state == "VERIFYING" and owner.review_id:
        ctx["trusted_review_id"] = owner.review_id
    ctx["delivery_interruption"] = dict(**ended, stage=state, at=now, completed=False)
    store.commit_step(conn, run_id, next_state=state, context=ctx,
                      reason="delivery_interrupted", now=now)


def owns(run):
    if not run["context"].get("deliver_mode") or not run["authorized"]:
        return
    owner = ownership.current()
    ctx = run["context"]
    if (ctx.get("delivery_generation") != owner.generation
            or (ctx.get("delivery_repo_id"), ctx["deliver_pr"]) != (owner.scope.repo_id, owner.scope.pr)):
        raise ownership.OwnershipError("run is not bound to this delivery owner")
    owner.check()


def _never_created(conn, run, *, recheck=False):
    """Accept a missing branch only with a recorded, read-only sync and no write history."""
    ctx = run["context"]
    if (run["retry_count"] != 0 or ctx.get("base_resync_count") != 0
            or ctx.get("deliver_branch_created", False) is not False
            or any(key in ctx for key in ("prepush_receipt", "prepush_error", "prepush_approval_history",
                                          "fix_routing", "last_exec_profile_id"))):
        return False
    attempts = store.list_step_attempts(conn, run["run_id"])
    events = store.list_transition_events(conn, run["run_id"])
    scheduled = [e for e in events if e["to_state"] == "FIX_LOOP"]
    if scheduled and not (recheck and len(scheduled) == 1 and scheduled[0]["from_state"] == "GATING"
                          and scheduled[0]["reason"] == "gate_failed_scheduling_fix"):
        return False
    syncs = [a for a in attempts if a["step_name"] == "deliver_sync"]
    # Legacy checkpoints have no materialization marker. Only migrate a first sync.
    if not syncs or ("deliver_branch_created" not in ctx and len(syncs) != 1):
        return False
    if (any(a["step_name"] in ("exec", "deliver_prepush") for a in attempts)
            or any(a["status"] != "ok" or a["exit_code"] != 0 for a in syncs)
            or any(e["to_state"] in ("EXECUTING", "DELIVER_PREPUSH", "DELIVER_PUSH")
                   for e in events)):
        return False
    target = {k: ctx["merge_candidate"][k] for k in ("base_sha", "head_sha", "candidate_sha")}
    return (syncs[-1]["result"] == target
            and len(syncs) == sum(e["reason"] == "deliver_candidate_synced" for e in events))


def _adoption_trees(conn, config, run, objects, *, recheck=False):
    """Check the worktrees without creating, pruning or resetting either one."""
    from . import state_machine as sm
    ctx = run["context"]
    root = config.state_dir / "deliver" / run["run_id"]
    candidate, branch = root / "candidate-ro", root / "branch-rw"
    if (root.parent.is_symlink() or root.is_symlink() or root.parent != config.state_dir / "deliver"
            or Path(run["repo_root"]) not in (candidate, candidate.resolve())
            or ctx.get("deliver_candidate_worktree") != str(candidate)
            or ctx.get("deliver_branch_worktree") != str(branch)):
        raise ownership.OwnershipError("delivery worktree paths changed")
    def registrations(tree):
        gitdir = tree.with_suffix(".git")
        if not gitdir.exists():
            return []
        if gitdir.is_symlink() or not gitdir.is_dir():
            raise ownership.OwnershipError("invalid delivery metadata")
        listing = deliver.clean_git(gitdir, "worktree", "list", "--porcelain", "-z").stdout
        return [Path(item.removeprefix("worktree ")) for item in listing.split("\0")
                if item.startswith("worktree ")]

    def exact(tree, sha):
        if (tree.is_symlink() or not tree.is_dir() or not (tree / ".git").is_file()
                or (tree / ".git").is_symlink() or registrations(tree).count(tree.resolve()) != 1):
            return False
        git = deliver.clean_git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir",
                                "--show-toplevel", "HEAD", check=False)
        return (git.returncode == 0 and git.stdout.splitlines() == [
                    str(tree.with_suffix(".git").resolve()), str(tree.resolve()), sha]
                and sm._check_merge_checkout(str(tree), sha))

    if not exact(candidate, run["current_sha"]):
        raise ownership.OwnershipError("candidate worktree changed")
    if os.path.lexists(branch):
        if (ctx.get("deliver_branch_created", True) is not True
                or not exact(branch, ctx["deliver_current_head_sha"])):
            raise ownership.OwnershipError("branch worktree changed")
        return True
    if branch.resolve() in registrations(branch) or not _never_created(conn, run, recheck=recheck):
        raise ownership.OwnershipError("missing or previously registered branch worktree")
    return False


def check_adoption(conn, config, run, expected, *, recheck=False):
    ctx = run["context"]
    identity = ctx["merge_candidate"]
    repo, pr = ctx["deliver_repository"], ctx["deliver_pr"]
    pull, base = deliver._resolve_pr_snapshot(repo, ctx["deliver_owner"], pr, ctx["deliver_base_ref"])
    if (expected != (base, pull["head"]["sha"], pull.get("merge_commit_sha"))
            or pull["head"]["ref"] != ctx["deliver_head_ref"]):
        raise ownership.OwnershipError("GitHub candidate moved before adoption")
    objects = Path(ctx["deliver_objects_dir"])
    key = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:16]
    if (objects != config.state_dir / "deliver" / "objects" / f"{key}.git"
            or objects.is_symlink() or objects.parent.is_symlink() or not objects.is_dir()):
        raise ownership.OwnershipError("delivery object store changed")
    deliver._verify_identical_head_tree(objects, *expected)
    if deliver.load_trusted_policy(objects, base)[2] != identity.get("policy_sha256"):
        raise ownership.OwnershipError("review policy no longer matches")
    return _adoption_trees(conn, config, run, objects, recheck=recheck)


def adopt_verification(conn, config, run_id, *, expected_base, expected_head, expected_candidate,
                       authorize, session=None, detached=False, takeover=None, park=False, now_fn=time.time):
    """Preserve the interrupted evidence but run a fresh review with the original budget."""
    from . import state_machine as sm
    run = store.load_run(conn, run_id)
    ctx = deepcopy(run["context"])
    identity = ctx.get("merge_candidate") or {}
    expected = (expected_base, expected_head, expected_candidate)
    if not (authorize and run["authorized"] and ctx.get("deliver_mode") and run["state"] == "VERIFYING"
            and not ctx.get("active_preflight_recheck")
            and not store.is_pid_alive(run.get("owner_pid"))
            and run["current_sha"] == expected_candidate and run["base_sha"] == expected_base
            and expected == (identity.get("base_sha"), identity.get("head_sha"), identity.get("candidate_sha"))
            and ctx.get("deliver_current_head_sha") == expected_head
            and not ctx.get("deliver_auto_merge")
            and not any(k in ctx for k in ("deliver_pending_push_sha", "deliver_unpushed_fix_sha",
                                           "deliver_pending_base_merge_sha", "deliver_sync_proposal"))):
        raise ownership.OwnershipError("not a stopped, authorized verification of this exact candidate")
    with bind(config, run_id, ctx, session=session, detached=detached, takeover=takeover, adopting=True) as owner:
        ctx["deliver_branch_created"] = check_adoption(conn, config, run, expected)
        owner.check()
        if store.load_run(conn, run_id) != run:
            raise ownership.OwnershipError("run changed before adoption")
        ok, _ = store.acquire_leases(conn, run_id=run_id, owner_step="VERIFYING",
                                     resource_keys=ctx["task_snapshot"]["resources"],
                                     now=int(now_fn()), ttl_sec=config.default_lease_ttl_sec)
        if not ok:
            raise ownership.OwnershipError("resource conflict during adoption")
        from . import trusted_review
        # The older Finder results are retained only for auditing, outside the new prompts.
        archive = {k: ctx[k] for k in (
            "merge_candidate", "verification_plan", "verification_specs", "verification_preflight",
            "verification_results", "verifier_substeps", "verifier_selections", "trusted_result",
            "trusted_preview", "trusted_review_id", "gate_summary") if k in ctx}
        archive.update(retry_count=run["retry_count"], max_retries=run["max_retries"])
        ctx.setdefault("past_delivery_checks", []).append(archive)
        trusted_review.clear(ctx)
        budget(run, owner)
        if park:
            ctx.update(pending_approval_step="DELIVER_SYNC",
                       question="Delivery parked. Approve to fetch the current PR and review a new candidate.")
            store.commit_step(conn, run_id, next_state="PAUSED_APPROVAL", context=ctx, now=int(now_fn()),
                              pause_reason="delivery_parked", reason="delivery_parked")
            owner.paused = True
            return sm.build_summary(conn, run_id)
        store.commit_step(conn, run_id, next_state="VERIFYING", context=ctx, now=int(now_fn()),
                          reason="delivery_fresh_verification_adopted")
        return sm.drive(conn, config, run_id, now_fn=now_fn)


def continuation(fn):
    """Acquire before recording approvals or resuming, including resume --due."""
    from functools import wraps

    @wraps(fn)
    def wrapped(conn, config, run_id, *, owner_session=None, detached=False, takeover=None, **kwargs):
        run = store.load_run(conn, run_id)
        # This first read identifies the request the caller saw. A second read
        # after acquiring ownership must not redirect it to another pause.
        if fn.__name__ == "approve_run":
            kwargs["requested_run"] = run
        elif run["state"] == "PAUSED_QUOTA" and kwargs.get("expected_run") is None:
            kwargs["expected_run"] = run
        ctx = deepcopy(run["context"])
        if not ctx.get("deliver_mode") or run["state"] in store.TERMINAL_STATES:
            return fn(conn, config, run_id, **kwargs)
        if not (ctx.get("delivery_generation") or ctx.get("managed_delivery")):
            if owner_session or detached or takeover is not None:
                raise ownership.OwnershipError("cannot change delivery ownership on an existing local run")
            with bind(config, run_id, ctx):
                return fn(conn, config, run_id, **kwargs)
        partial_review = None
        if fn.__name__ == "approve_run":
            if run["state"] != "PAUSED_APPROVAL":
                raise ownership.OwnershipError("delivery is not paused for approval")
            recheck = ctx.get("pending_preflight_recheck")
            if recheck or run.get("pause_reason") == "preflight_recheck_required":
                from . import incomplete_review
                count = kwargs.get("expected_tests")
                if (not recheck or detached or kwargs.get("confirm_recheck") != recheck.get("review")
                        or (incomplete_review.applies(recheck) and (type(count) is not int or count < 1))
                        or (not incomplete_review.applies(recheck) and count is not None)
                        or any(kwargs.get(k) for k in ("note", "approval_kind", "allow_spec_successors",
                                                       "authorize_live_gui", "acceptance_plan_path",
                                                       "acceptance_results_path"))):
                    raise ownership.OwnershipError("confirm the exact preflight review with no other approvals")
            elif kwargs.get("confirm_recheck") is not None or kwargs.get("expected_tests") is not None:
                raise ownership.OwnershipError("no pending preflight recheck")
        elif run["state"] == "PAUSED_QUOTA":
            now = kwargs.get("now_fn", time.time)()
            if run.get("resume_after") and now < run["resume_after"]:
                return fn(conn, config, run_id, **kwargs)
        elif run["state"] == "PAUSED_APPROVAL":
            raise ownership.OwnershipError("approval is still required")
        elif run["state"] == "DELIVER_PREPUSH" and takeover is not None:
            if (not run["authorized"] or store.is_pid_alive(run.get("owner_pid"))
                    or ctx.get("deliver_pending_push_sha") != run["current_sha"]):
                raise ownership.OwnershipError("cannot recover this prepush checkpoint")
        elif run["state"] == "DELIVER_PUBLISH" and takeover is not None:
            from . import trusted_review
            if (not run["authorized"] or store.is_pid_alive(run.get("owner_pid"))
                    or not ctx.get("delivery_generation") or not ctx.get("deliver_publish_status", True)
                    or (ctx.get("gate_summary") or {}).get("passed") is not True):
                raise ownership.OwnershipError("cannot recover this publication checkpoint")
            target = trusted_review.verify_target(run, ctx)
            receipt = trusted_review.receipt(ctx, "success")
            partial_review = receipt.check(base=target["base"], head=target["head"],
                                           candidate=target["candidate"], state="success")["review_sha256"]
        elif (not ctx.get("delivery_awaiting_drive") or store.is_pid_alive(run.get("owner_pid"))):
            raise ownership.OwnershipError("use adopt-verification for interrupted delivery")
        with bind(config, run_id, ctx, session=owner_session, detached=detached, takeover=takeover,
                  partial_review=partial_review) as owner:
            if store.load_run(conn, run_id) != run:
                raise ownership.OwnershipError("delivery changed before continuation")
            if run["state"] in ("DELIVER_PREPUSH", "DELIVER_PUBLISH") and takeover is not None:
                reason = "publication_owner_replaced" if partial_review else "prepush_owner_replaced"
                store.commit_step(conn, run_id, next_state=run["state"], context=ctx,
                                  expected_run=run, raise_on_mismatch=True,
                                  now=int(kwargs.get("now_fn", time.time)()), reason=reason)
            result = fn(conn, config, run_id, **kwargs)
            owner.paused = result["state"] not in store.TERMINAL_STATES
            return result

    return wrapped


def _scope(owner):
    return budgets.SqliteScope(str(owner.scope.repo_id), owner.scope.pr)


def budget(run, owner):
    """Carry in only the remaining authorized credits. A new DB cannot reset a PR."""
    if not run["authorized"] or run["context"].get("deliver_no_fix") or run["context"].get("verification_only_recheck"):
        return None

    def bind_limit(db, row):
        key = dict(scope=_scope(owner), run_id=row["run_key"])
        try:
            return budgets.get_budget(db, **key)
        except (budgets.BudgetNotInitializedError, budgets.UnboundRunError):
            pass
        remaining = run["max_retries"] - run["retry_count"]
        try:
            snapshot = budgets.initialize_run_budget(db, **key, run_limit=remaining, authorized=True)
        except budgets.BudgetNotInitializedError:
            budgets.initialize_pr_budget(db, scope=key["scope"], pr_limit=remaining, authorized=True)
            snapshot = budgets.initialize_run_budget(db, **key, run_limit=remaining, authorized=True)
        ownership._log(db, row, "repair_budget_bound",
                       dict(previously_used=run["retry_count"], original_limit=run["max_retries"],
                            run_remaining=snapshot.run_remaining, pr_remaining=snapshot.pr_remaining))
        return snapshot

    try:
        return owner.guarded(bind_limit)
    except budgets.ReviewBudgetError as exc:
        raise ownership.OwnershipError("cannot bind delivery budget: " + str(exc)) from exc


def can_repair(run):
    if run["retry_count"] >= run["max_retries"]:
        return False
    ctx = run["context"]
    if not ctx.get("deliver_mode"):
        return True
    if ctx.get("managed_delivery") is False and not ctx.get("delivery_generation"):
        return not ctx.get("deliver_no_fix")
    if ctx.get("deliver_no_fix") or ctx.get("verification_only_recheck") or ctx.get("pending_preflight_recheck"):
        return False
    snapshot = budget(run, ownership.current())
    return snapshot is not None and not snapshot.exhausted


def repair_detail(run, *, config=None):
    from . import trusted_review
    ctx = run["context"]
    if ctx.get("deliver_no_fix") or ctx.get("verification_only_recheck") or run["retry_count"] >= run["max_retries"]:
        raise ownership.OwnershipError("delivery repair not authorized or exhausted")
    detail = dict(run_id=run["run_id"], retry=run["retry_count"] + 1,
                  base=run["base_sha"], head=ctx["deliver_current_head_sha"])
    if "repair_only" in ctx:
        try:
            if (config is None or ctx.get("trusted_outcome") != "repair_only"
                    or ctx.get("fix_feedback") != trusted_review.repair_feedback(ctx)
                    or ctx["gate_summary"]["failures"] != ctx["trusted_result"]["gate_summary"]["failures"]):
                raise ownership.OwnershipError("repair-only feedback changed")
            detail.update(candidate=run["current_sha"], **trusted_review.decision(config, run, ctx))
        except (KeyError, TypeError, ValueError, OSError, store.StoreError, sqlite3.Error) as exc:
            raise ownership.OwnershipError("invalid repair-only evidence") from exc
    elif not (ctx.get("deliver_pending_base_merge_sha") or ctx.get("deliver_unpushed_fix_sha")):
        receipt = trusted_review.receipt(ctx, "failure")
        detail["candidate"] = run["current_sha"]
        detail.update(receipt.check(base=run["base_sha"], head=detail["head"],
                                    candidate=run["current_sha"], state="failure"))

    policy = (ctx.get("merge_candidate") or {}).get("policy_sha256")
    if ctx.get("deliver_pending_base_merge_sha") or not policy:
        policy = deliver.load_trusted_policy(Path(ctx["deliver_objects_dir"]), detail["base"])[2]
    stable = merge_contract.digest([detail["base"], detail["head"], policy,
                                    ctx.get("deliver_unpushed_fix_sha"), ctx.get("deliver_pending_base_merge_sha")])
    link = ctx.get("prepush_supplement")
    if link:
        detail.update(supplement_sha256=link["evidence_sha256"], proposal=ctx["deliver_unpushed_fix_sha"],
                      source_run=link["pins"]["run"], source_plan_sha256=link["pins"]["plan_sha256"],
                      note_sha256=link["note_sha256"], change_id=link["change_id"])
    review = ctx.get("reviewed_repair")
    if review:
        detail.update(reviewed_failure_sha256=review["evidence_sha256"], source_run=review["pins"]["run"],
                      note_sha256=review["note_sha256"], change_id=review["change_id"])
    detail.update(pr_request_id=stable, policy_sha256=policy)
    return detail


def authorize_repair(run, owner, *, conn=None, config=None):
    from . import delivery_recheck, delivery_supplement, reviewed_repair
    ctx = run["context"]
    detail = repair_detail(run, config=config)
    stable = detail["pr_request_id"]
    policy = detail["policy_sha256"]
    delivery_recheck.check_repair(run, owner, detail)
    if ctx.get("reviewed_repair"):
        reviewed_repair.check_repair(conn, config, run, detail)
    if ctx.get("prepush_supplement"):
        delivery_supplement.check_repair(conn, config, run, detail)

    def validate():
        if ctx.get("reviewed_repair"):
            reviewed_repair.check_repair(conn, config, run, detail)
        if ctx.get("prepush_supplement"):
            delivery_supplement.check_repair(conn, config, run, detail)
            return
        repo, pr = ctx["deliver_repository"], ctx["deliver_pr"]
        pull, live_base = deliver._resolve_pr_snapshot(repo, ctx["deliver_owner"], pr, ctx["deliver_base_ref"])
        if (live_base != detail["base"] or pull["head"]["sha"] != detail["head"]
                or pull["head"]["ref"] != ctx["deliver_head_ref"]
                or "candidate" in detail and pull.get("merge_commit_sha") != detail["candidate"]):
            raise ownership.OwnershipError("PR changed before repair")
        if detail.get("repair_only"):
            current = store.load_run(conn, run["run_id"])
            if (current["state"] != "FIX_LOOP" or current["context"] != ctx or not current["authorized"]
                    or current["current_sha"] != run["current_sha"] or current["base_sha"] != run["base_sha"]):
                raise ownership.OwnershipError("repair checkpoint changed before admission")
        if (ctx.get("trusted_control_purposes") or detail.get("repair_only")) and "candidate" in detail:
            if repair_detail(run, config=config) != detail:
                raise ownership.OwnershipError("review changed before admission")
        delivery_recheck.check_repair(run, owner, detail)

    def reserve(db, row):
        # The PR credit, run credit and owner admission commit or roll back together.
        try:
            reservation = budgets.reserve(
                db, scope=_scope(owner), run_id=row["run_key"], request_id=f'{row["run_key"]}-{detail["retry"]}',
                pr_request_id=stable, base_sha=detail["base"], head_sha=detail["head"], policy_id=policy,
                authorized=bool(run["authorized"]))
            if reservation.duplicate:
                raise ownership.OwnershipError("repair already admitted for this revision")
        except budgets.ReviewBudgetError as exc:
            raise ownership.OwnershipError("cannot reserve a repair: " + str(exc)) from exc

    owner.admit("repair", detail, validate, reserve=reserve)


def merge_verified(args):
    """Finish a released, successful publication after both final CI jobs have completed."""
    repo, pr = pr_publication.PROJECT, args.pr
    expected = (args.expected_base, args.expected_head, args.expected_candidate)
    if not args.authorize or not all(map(deliver._is_sha40, expected)):
        raise ownership.OwnershipError("expected explicit merge authorization and three exact SHAs")
    if args.after_pr is not None and (args.after_pr <= 0 or args.after_pr == pr):
        raise ownership.OwnershipError("invalid predecessor PR")
    scope = pr_publication.scope_for(repo, pr, deliver.github_api)
    identity = f"merge-{pr}-{args.expected_candidate}"

    def validate():
        if args.after_pr is not None:
            previous = deliver.github_api(f"repos/{repo}/pulls/{args.after_pr}")
            if previous.get("merged") is not True or previous["base"]["ref"] != "main":
                raise ownership.OwnershipError("preceding PR has not merged into main")
        pull, base = deliver._resolve_pr_snapshot(repo, repo.split("/")[0], pr, "main")
        if (expected != (base, pull["head"]["sha"], pull.get("merge_commit_sha"))
                or pull.get("mergeable") is not True):
            raise ownership.OwnershipError("PR is no longer the exact mergeable candidate")

    def transmit():
        result = deliver.github_api(f"repos/{repo}/pulls/{pr}/merge", "--method", "PUT",
                                    "-f", "merge_method=merge", "-f", f"sha={args.expected_head}")
        if not deliver._is_sha40(result.get("sha")):
            raise ownership.OwnershipError("merge result must be reconciled")
        return result

    with scope.claim(identity, run_key=identity, session=ownership.session_name(args.owner_session),
                     detached=args.detached, takeover=args.takeover):
        validate()
        return pr_publication.merge(repo, pr, base=expected[0], head=expected[1], candidate=expected[2],
                                    method="merge", validate=validate, transmit=transmit, github=deliver.github_api)
