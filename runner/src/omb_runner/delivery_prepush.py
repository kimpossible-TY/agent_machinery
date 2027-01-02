"""One durable decision for every delivery push, including after approval."""
from __future__ import annotations

import hashlib
from pathlib import Path
import shlex
import subprocess

from . import (deliver, delivery_owner, integrations, merge_contract, pr_ownership,
               push_gate, repo_profile, spec_successors, store, test_evidence, verification_policy)


class Recheck(ValueError):
    """No valid decision for this exact commit. Never spend repair credit."""


class IncompleteCheck(Recheck):
    """Retry a check on this proposal without approving any changes or starting a repair."""


def _require(value, reason):
    if not value:
        raise Recheck(reason)


def _git(root, *args):
    return deliver.clean_git(root, *args).stdout.strip()


def _target(config, run, ctx, *, expected_candidate=None):
    sha = ctx.get("deliver_pending_push_sha")
    base, before = run["base_sha"], ctx["deliver_current_head_sha"]
    _require(run["authorized"] and ctx.get("deliver_mode") and not ctx.get("deliver_no_fix")
             and sha == run["current_sha"] and sha != before
             and all(deliver._is_sha40(x) for x in (base, before, sha)), "unbound proposal")
    tree = config.state_dir / "deliver" / run["run_id"] / "branch-rw"
    objects = Path(ctx["deliver_objects_dir"])
    _require(tree.is_dir() and not tree.is_symlink()
             and tree.resolve() == Path(ctx["deliver_branch_worktree"]).resolve()
             and Path(run["repo_root"]).resolve() == tree.resolve()
             and Path(_git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
             == tree.with_suffix(".git").resolve(), "branch checkout changed")
    _require(_git(tree, "rev-parse", "HEAD") == sha
             and not _git(tree, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")
             and _git(tree, "merge-base", before, sha) == before
             and _git(tree, "merge-base", base, sha) == base, "modified checkout or unexpected ancestry")
    pull, live = deliver._resolve_pr_snapshot(ctx["deliver_repository"], ctx["deliver_owner"],
                                             ctx["deliver_pr"], ctx["deliver_base_ref"])
    _require(live == base and pull["head"]["sha"] == before
             and pull["head"]["ref"] == ctx["deliver_head_ref"], "PR moved before push")
    if expected_candidate is not None:
        _require(pull.get("merge_commit_sha") == expected_candidate, "PR merge candidate changed")
    profile, policy, fingerprint = deliver.load_trusted_policy(objects, base)
    target = dict(repo=ctx["deliver_repository"], repo_id=ctx["delivery_repo_id"], pr=ctx["deliver_pr"],
                  ref=ctx["deliver_head_ref"], base=base, before=before, after=sha,
                  tree=_git(tree, "rev-parse", f"{sha}^{{tree}}"), policy_sha256=fingerprint)
    return tree, profile, policy, target


def _all_rules(evaluate, profile, paths):
    rows = evaluate(profile, paths, scope="gating")
    for item in evaluate(profile, paths, scope="push"):
        if item not in rows:
            rows.append(item)
    return rows


def plan(conn, config, run, ctx, *, expected_candidate=None):
    """Compute *all* obligations, even when the first one needs approval."""
    review = ctx.get("reviewed_repair")
    link = ctx.get("prepush_supplement")
    if review:
        _require(not link and review == run["context"].get("reviewed_repair"), "changed review repair link")
        expected_candidate = review["pins"]["candidate"]
    if link:
        expected_candidate = link["pins"]["candidate"]
    tree, result, inherited = _obligations(conn, config, run, ctx, expected_candidate)
    if link:
        from . import delivery_supplement
        _require(link == run["context"].get("prepush_supplement"), "changed prepush link")
        result["supplement"] = delivery_supplement.push_plan(conn, config, dict(run, context=ctx), tree, result)
    if review:
        from . import reviewed_repair
        result["reviewed_repair"] = reviewed_repair.push_plan(conn, config, dict(run, context=ctx),
                                                             tree, result["target"])
    return _decision(ctx, result, inherited)


def _obligations(conn, config, run, ctx, expected_candidate):
    tree, profile, policy, target = _target(config, run, ctx, expected_candidate=expected_candidate)
    base, sha = target["base"], target["after"]
    branch_review = None
    if profile.get("require_branch_review_on_push") and base != sha:
        # _target already verified the live PR base and its ancestry. Bind the
        # same clean, full-range review as verify-push to every plan recheck.
        _require(conn is not None, "branch_review_required_before_push")
        canonical = repo_profile.resolve_canonical_repo_root(tree)
        runs = store.list_runs_for_canonical_repo(conn, str(canonical), str(tree))
        reviewed = next((r for r in runs if r["current_sha"] == sha
                         and push_gate._has_passing_branch_deep_review(r, base)), None)
        _require(reviewed is not None, "branch_review_required_before_push")
        branch_review = dict(run_id=reviewed["run_id"], base=base, head=sha)
    touched = deliver.clean_git(tree, "diff", "--no-renames", "--name-only", "-z",
                                "--ignore-submodules=none", base, sha, "--").stdout
    paths = sorted(set(filter(None, touched.split("\0"))))
    checks = {stage: verification_policy.build_plan(policy, stage=stage, changed_paths=paths,
                                                   review_base=base) for stage in ("slice", "pr")}
    commands = list(dict.fromkeys(cmd for stage in checks.values() for cmd in stage.get("test_commands", [])))
    required = {}
    # Tests cover the whole PR. Approval covers the repair, including edits
    # to control files that the original PR already touched.
    repair_base = base if ctx.get("deliver_pending_base_merge_sha") else target["before"]
    cp = deliver.check_control_plane_changes(tree, repair_base, sha, [], None)
    if cp["paths"]:
        required["control_plane"] = dict(paths=cp["paths"], fingerprint=cp["fingerprint"], sha=sha)
    guard = spec_successors.guard_profile(config, tree, run, profile)
    inherited = None
    if (guard or {}).get("protected_spec_paths"):
        modified = push_gate._git_modified_or_deleted_paths(tree, base, sha)
        protected = repo_profile.match_protected_spec_paths(guard, sorted(set(modified)))
        if protected:
            fingerprint = push_gate._compute_spec_change_fingerprint(tree, protected, commit_sha=sha)
            required["protected_spec"] = dict(paths=sorted(protected), fingerprint=fingerprint, sha=sha)
            inherited = spec_successors.inherited(conn, config, tree, run, sha, protected,
                                                   push=True, push_base=base)
    result = dict(target=target, paths=paths, stages=checks, commands=commands, required=required,
                  companions=_all_rules(repo_profile.evaluate_companion_path_rules, profile, paths),
                  rules=_all_rules(repo_profile.match_invariant_rules, profile, paths))
    if profile.get("missing_ledger", "warn") != "warn":
        result["missing_ledger"] = profile["missing_ledger"]
    if branch_review:
        result["branch_review"] = branch_review
    return tree, result, inherited


def _decision(ctx, result, inherited):
    required = result["required"]
    binding = merge_contract.digest(result)
    approvals = {}
    for kind, item in required.items():
        key = "spec_change_approval" if kind == "protected_spec" else "control_plane_approval"
        grant = ctx.get(key) or {}
        if (grant.get("approved") is True and grant.get("prepush_sha256") == binding
                and all(grant.get(k) == v for k, v in item.items())):
            approvals[kind] = dict(approved_at=grant["approved_at"], kind="direct", **item)
        elif kind == "protected_spec" and inherited is not None:
            approvals[kind] = dict(kind="inherited", source=inherited, **item)
    result.update(plan_sha256=binding, approvals=approvals,
                  missing=[k for k in required if k not in approvals])
    return result


def request(ctx, decision):
    ctx.update(pending_approval_step="DELIVER_PREPUSH", pending_prepush=decision,
               pending_spec_approval=None, pending_control_plane_approval=None)
    parts = []
    for kind in decision["missing"]:
        item = decision["required"][kind]
        key = "pending_spec_approval" if kind == "protected_spec" else "pending_control_plane_approval"
        ctx[key] = item
        parts.append(f"{kind} ({', '.join(item['paths'])})")
    first = decision["missing"][0]
    ctx["question"] = (f"Pending on {decision['target']['after']}: " + ", ".join(parts)
                       + f". Approve one scope with --approval-kind. Default is {first}. "
                         "The runner will recheck all conditions before pushing.")
    return "control_plane_change_requires_approval" if first == "control_plane" else "spec_change_requires_approval"


def approve(conn, config, run, ctx, kind, note, now):
    """Save just the displayed scope. No test, Git push or grant of another scope."""
    decision = plan(conn, config, run, ctx)
    previous = ctx.get("pending_prepush")
    if ctx["pending_approval_step"] == "DELIVER_PUSH":
        # An older run exposed only one item, never grant previously undisclosed paths.
        entries = {k: ctx.get(name) for k, name in (
            ("control_plane", "pending_control_plane_approval"), ("protected_spec", "pending_spec_approval"))
                   if ctx.get(name)}
        _require(len(entries) == 1, "ambiguous legacy approval")
        displayed = list(entries)
        _require(entries[displayed[0]] == decision["required"].get(displayed[0]), "legacy item changed")
    else:
        _require(previous == decision, "approval plan changed")
        displayed = decision["missing"]
    _require(displayed and (not kind or kind in displayed), "scope was not requested")
    kind = kind or displayed[0]
    item = decision["required"][kind]
    field = "spec_change_approval" if kind == "protected_spec" else "control_plane_approval"
    ctx[field] = dict(item, approved=True, approved_at=now, note=note,
                      prepush_sha256=decision["plan_sha256"])
    ctx.setdefault("prepush_approval_history", []).append(dict(kind=kind, **ctx[field]))
    for key in ("pending_prepush", "prepush_receipt", "pending_spec_approval", "pending_control_plane_approval"):
        ctx.pop(key, None)
    return kind


def _log_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _log_evidence(config, row):
    row["log_sha256"] = _log_digest(row["log_path"])
    fmt = integrations.detect_test_log_format(row["command"])
    if fmt and row["exit_code"] == 0 and not row["timed_out"]:
        check = integrations.check_required_log(config, Path(row["log_path"]), 0, False, fmt=fmt)
        if not check.passed:
            raise IncompleteCheck("unverified push test output")
        row["test_log"] = check.payload


def _assert_decided(row):
    # git diff --check reports whitespace errors with exit code 2. A generic
    # command exiting 2 may simply have rejected its arguments.
    code = row["exit_code"]
    whitespace = row["command"].strip() in {
        'git diff --check "$OMB_DIFF_BASE"', "git diff --check $OMB_DIFF_BASE"}
    if (row["timed_out"] is not False or type(code) is not int
            or code not in (0, 1) and not (code == 2 and whitespace)):
        raise IncompleteCheck(f"unconfirmed check (exit {code}, timed out {row['timed_out']})")


def _run_command(command, **kwargs):
    pr_ownership.current().check()
    result = deliver.run_candidate_test(command, **kwargs)
    pr_ownership.current().require_drained()
    return result


def check(config, run, decision, attempt):
    _require(not decision["missing"], "missing approval")
    target = decision["target"]
    env = {**deliver.sanitized_test_env_overrides(config.state_dir),
           "PYTHONDONTWRITEBYTECODE": "1", "OMB_DIFF_BASE": target["base"]}
    logs = config.state_dir / "runs" / run["run_id"] / "logs"
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    from . import vm_delivery
    rule_cmds = [cmd for r in decision["rules"] for cmd in r.get("commands", ())]
    backend, endpoint = vm_delivery.select_execution_backend(
        run.get("context") or {},
        commands=[*decision["commands"], *rule_cmds],
    )
    if backend == "vm" and (decision["commands"] or decision["rules"]):
        return vm_delivery.execute_remote_prepush_checks(
            config, run, decision, endpoint, logs=logs, attempt=attempt,
        )
    from . import state_machine as sm
    with sm._ensure_local_run_slot(config):
        with deliver.candidate_test_checkout(Path(run["repo_root"]), target["after"]) as checkout:
            return _check_isolated(config, run, decision, target, logs, env, attempt, str(checkout))


def _check_isolated(config, run, decision, target, logs, env, attempt, root):
    rows, failures = [], []
    for i, command in enumerate(decision["commands"]):
        logfile = logs / f"deliver-prepush-{attempt}-{i}.log"
        code, timeout = _run_command(command, repo_root=root, log_path=logfile,
                                     timeout_sec=config.default_gate_timeout_sec, env_overrides=env)
        row = dict(command=command, exit_code=code, timed_out=timeout, log_path=str(logfile))
        _log_evidence(config, row)
        rows.append(row)
        _assert_decided(row)
        if code:
            failures.append(dict(gate="verification", reason="deliver_prepush_test_failed", **row))
    for companion in decision["companions"]:
        if not companion["passed"] and companion.get("enforcement") != "warn":
            failures.append(dict(gate="companion_paths", reason="missing_required_companion_path",
                                 rule=companion["rule"], message=companion["message"]))
    ledger_policy = shlex.quote(decision.get("missing_ledger", "warn"))
    invariants, warnings, errors = repo_profile.run_invariant_rules(
        rules=decision["rules"], config=config, repo_root=root,
        command_prefix=f"export OMB_DIFF_BASE={target['base']} OMB_MISSING_LEDGER={ledger_policy}; ",
        log_path_fn=lambda i: logs / f"deliver-prepush-inv-{attempt}-{i}.log",
        run_command_fn=_run_command, env_overrides=env, include_log_path=True, gate_name="repo_invariants")
    for record in invariants:
        _log_evidence(config, record)
    for error in errors:
        _assert_decided(error)
    failures.extend(errors)
    out = dict(decision=decision, generation=pr_ownership.current().generation,
               tests=rows, invariants=invariants, warnings=warnings, failures=failures, passed=not failures)
    if "supplement" in decision and not failures:
        from . import delivery_probe
        try:
            report = delivery_probe.replay(Path(run["context"]["deliver_objects_dir"]), target, extended=True)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise IncompleteCheck("supplemental check incomplete: " + str(exc)[:250]) from exc
        out["supplement"] = report
        if report["disagreements"]:
            failures.append(dict(gate="prepush_supplement", reason="unresolved_control_purpose",
                                 cases=report["disagreements"]))
            out["passed"] = False
    return out


def validate(receipt, decision):
    _require(receipt.get("passed") is True and receipt.get("failures") == []
             and receipt["decision"] == decision and not decision["missing"]
             and receipt["generation"] == pr_ownership.current().generation, "prepush decision is stale")
    _require([x["command"] for x in receipt["tests"]] == decision["commands"], "push tests missing")
    if "supplement" in decision:
        from . import delivery_probe
        _require(not delivery_probe.validate(receipt["supplement"], decision["target"], extended=True),
                 "supplementary finding is unresolved")
    rules = decision["rules"]
    expected = [(r["name"], cmd) for r in rules for cmd in r["commands"]]
    _require([(r["rule"], r["command"]) for r in receipt["invariants"]] == expected,
             "invariant evidence missing")
    _require(all(c["passed"] or c.get("enforcement") == "warn" for c in decision["companions"]),
             "companion check failed")
    warn = {r["name"] for r in rules if r.get("enforcement") == "warn"}
    for row in [*receipt["tests"], *receipt["invariants"]]:
        _require(_log_digest(row["log_path"]) == row["log_sha256"], "push log changed")
        if row.get("rule") not in warn:
            _require(row["timed_out"] is False and type(row["exit_code"]) is int and row["exit_code"] == 0,
                     "unsuccessful push check")
            if integrations.detect_test_log_format(row["command"]):
                _require(test_evidence.classify(row.get("test_log")) is test_evidence.Report.PASSED,
                         "missing verified test log")


def _send(conn, config, run, ctx, receipt, decision):
    validate(receipt, decision)
    target = decision["target"]
    evidence = merge_contract.digest(receipt)

    def recheck():
        pr_ownership.current().check()
        refreshed = store.load_run(conn, run["run_id"])
        _require(refreshed["state"] == "DELIVER_PREPUSH" and refreshed["authorized"]
                 and refreshed["context"].get("delivery_generation") == pr_ownership.current().generation
                 and merge_contract.digest(refreshed["context"].get("prepush_receipt")) == evidence,
                 "prepush checkpoint changed")
        validate(receipt, plan(conn, config, refreshed, refreshed["context"]))

    if "supplement" in decision:
        from . import delivery_supplement
        delivery_supplement.register_proof(run, receipt)
    if "reviewed_repair" in decision:
        from . import reviewed_repair
        reviewed_repair.register_proof(run, receipt)
    deliver._push_commit_to_pr_branch(
        Path(ctx["deliver_objects_dir"]), Path(run["repo_root"]), ctx["deliver_origin_url"], target["after"], target["ref"],
        repository=target["repo"], pr=target["pr"], base_ref=ctx["deliver_base_ref"],
        expected_base=target["base"], expected_head=target["before"], receipt=receipt, recheck=recheck)


def _confirmed(run, ctx, receipt):
    """Bridge an interruption between a confirmed Git push and DELIVER_SYNC."""
    if not receipt:
        return False
    owner = pr_ownership.current()
    operation = owner.confirmed_push(merge_contract.digest(receipt))
    if not operation:
        return False
    detail = operation["detail"]
    pull, _ = deliver._resolve_pr_snapshot(ctx["deliver_repository"], ctx["deliver_owner"],
                                           ctx["deliver_pr"], ctx["deliver_base_ref"])
    _require(receipt.get("passed") is True and run["authorized"]
             and detail["repo"] == ctx["deliver_repository"] and detail["pr"] == ctx["deliver_pr"]
             and detail["base"] == run["base_sha"] and detail["before"] == ctx["deliver_current_head_sha"]
             and detail["ref"] == ctx["deliver_head_ref"] == pull["head"]["ref"]
             and detail["after"] == run["current_sha"] == ctx["deliver_pending_push_sha"] == pull["head"]["sha"],
             "previously confirmed push no longer matches the PR")
    owner.record("push_checkpoint_recovered", {"id": operation["id"], "head": detail["after"]})
    return True


def advance(conn, config, run, now_fn):
    """Checkpoint successful checks *before* the owner can submit a Git operation."""
    ctx = dict(run["context"])
    rid = run["run_id"]
    start = int(now_fn())
    n = store.next_attempt_number(conn, rid, "deliver_prepush")

    def transition(state, reason, result, status, **fields):
        end = int(now_fn())
        record = store.AttemptRecord(step_name="deliver_prepush", attempt=n, executor="omb-runner",
                                     status=status, exit_code=0 if status == "ok" else 1,
                                     result_json=result, started_at=start, finished_at=end)
        return store.commit_step(conn, rid, next_state=state, reason=reason, context=ctx,
                                 attempt_record=record, now=end, **fields)

    receipt = ctx.get("prepush_receipt")
    try:
        if _confirmed(run, ctx, receipt):
            ctx["deliver_current_head_sha"] = run["current_sha"]
            _clear_proposal(ctx)
            return transition("DELIVER_SYNC", "deliver_pushed_before_interruption",
                              dict(head=run["current_sha"], prepush_sha256=merge_contract.digest(receipt)), "ok")
        decision = plan(conn, config, run, ctx)
        if decision["missing"]:
            reason = request(ctx, decision)
            return transition("PAUSED_APPROVAL", reason, decision, "paused", pause_reason=reason)
        if not receipt or receipt.get("generation") != pr_ownership.current().generation:
            receipt = check(config, run, decision, n)
            _require(plan(conn, config, run, ctx) == decision, "inputs changed during push checks")
            ctx["prepush_receipt"] = receipt
            if receipt["failures"]:
                ctx["deliver_unpushed_fix_sha"] = run["current_sha"]
                ctx["fix_feedback"] = {"failures": receipt["failures"]}
                ctx["gate_summary"] = dict(passed=False, checks={"deliver_prepush": receipt},
                                           failures=receipt["failures"], warnings=receipt["warnings"])
                state = "FIX_LOOP" if delivery_owner.can_repair(run) else "BLOCKED"
                return transition(state, "deliver_prepush_failed", receipt, "failed")
            validate(receipt, decision)
            return transition("DELIVER_PREPUSH", "deliver_prepush_verified", receipt, "ok")
        _send(conn, config, run, ctx, receipt, decision)
    except IncompleteCheck as exc:
        reason = "prepush_checks_incomplete"
        ctx.update(prepush_error=str(exc), pending_approval_step="DELIVER_RECHECK",
                   prepush_recheck_plan=decision["plan_sha256"],
                   question=f"Checks incomplete for {run['current_sha']}. Retry checks only after inspecting the logs.")
        ctx.pop("prepush_receipt", None)
        return transition("PAUSED_APPROVAL", reason, {"error": str(exc)}, "paused", pause_reason=reason)
    except (Recheck, deliver.DeliverError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        ctx["prepush_error"] = str(exc)[:400]
        return transition("BLOCKED", "deliver_prepush_recheck_required", {"error": ctx["prepush_error"]}, "blocked")

    ctx["deliver_current_head_sha"] = run["current_sha"]
    reason = "deliver_base_pushed" if ctx.get("deliver_sync_proposal") else "deliver_fix_pushed"
    _clear_proposal(ctx)
    return transition("DELIVER_SYNC", reason, dict(head=run["current_sha"],
                      prepush_sha256=merge_contract.digest(receipt)), "ok")


def _clear_proposal(ctx):
    if "reviewed_repair" in ctx:
        ctx["completed_reviewed_repair"] = ctx.pop("reviewed_repair")
    if "prepush_supplement" in ctx:
        ctx["completed_prepush_supplement"] = ctx.pop("prepush_supplement")
    for name in ("deliver_pending_push_sha", "deliver_unpushed_fix_sha", "deliver_pending_base_merge_sha",
                 "deliver_sync_proposal", "verification_preflight", "verification_preflight_invalidated"):
        ctx.pop(name, None)
