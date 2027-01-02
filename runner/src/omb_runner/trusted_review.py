"""Read-only merge reviews for the delivery coordinator.

agent_machinery is self-hosting: only objects from its verified main commit
are executable here. For other projects use the operator-installed Runner
checkout. The policy and diff always come from the target's base and PR.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
import subprocess
import sys
import time
import uuid

from . import comparison_purpose, deliver, integrations, merge_contract as contract, pr_ownership, pr_publication, store


def _git(path, *args):
    return deliver.clean_git(path, *args).stdout.strip()


def _runtime(ctx, directory, base):
    if ctx["deliver_repository"] == pr_publication.PROJECT:
        if ctx["deliver_base_ref"] != "main":
            raise contract.Recheck("self-hosted delivery requires main")
        runtime = directory / "runtime"
        if not runtime.exists():
            runtime.mkdir(mode=0o700)
            _git(runtime, "init", "--quiet")
            _git(runtime, "fetch", "--no-tags", "--no-write-fetch-head", ctx["deliver_objects_dir"],
                 f"{base}:refs/remotes/origin/main")
            _git(runtime, "checkout", "--quiet", "--detach", base)
        revision = base
    else:
        runtime = Path.home() / ".local/share/omb-runner/reviewer"
        revision = _git(runtime, "rev-parse", "refs/remotes/origin/main")
    if (_git(runtime, "rev-parse", "HEAD") != revision
            or _git(runtime, "status", "--porcelain=v1", "--untracked-files=all")
            or not (runtime / "runner/bin/omb-runner").is_file()):
        raise contract.Recheck("trusted review checkout changed")
    return runtime, revision


def subject(ctx):
    identity = ctx["merge_candidate"]
    return dict(base=identity["base_sha"], head=identity["head_sha"],
                candidate=identity["candidate_sha"], policy=identity["policy_sha256"])


def verify_target(run, ctx):
    target = subject(ctx)
    base, head, candidate = (target[k] for k in ("base", "head", "candidate"))
    objects = Path(ctx["deliver_objects_dir"])
    if ((run["base_sha"], run["current_sha"], ctx["deliver_current_head_sha"]) != (base, candidate, head)
            or deliver.load_trusted_policy(objects, base)[2] != target["policy"]):
        raise contract.Recheck("delivery checkpoint no longer matches target")
    deliver._verify_identical_head_tree(objects, base, head, candidate)
    pull, live_base = deliver._resolve_pr_snapshot(
        ctx["deliver_repository"], ctx["deliver_owner"], ctx["deliver_pr"], ctx["deliver_base_ref"])
    if ((live_base, pull["head"]["sha"], pull.get("merge_commit_sha"), pull["head"]["ref"])
            != (base, head, candidate, ctx["deliver_head_ref"])):
        raise contract.Recheck("PR changed, re-review the new candidate")
    return target


def _invoke(config, runtime, directory, args):
    """The worker has no publication command or GitHub credentials."""
    owner = pr_ownership.current()
    owner.check()
    env = os.environ.copy()
    for name, value in deliver.sanitized_test_env_overrides(config.state_dir).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    for key in list(env):
        if key.startswith("GIT_") or key in (
            "PYTHONPATH", "PYTHONHOME", "OMB_VM_CAPACITY", "OMB_COMMON_BIN", "OMB_TASK_PLANNER_BIN",
            "OMB_MODEL_SELECTOR_ROOT", "OMB_RUNNER_ROOT", "OMB_PYTHON_BIN",
        ):
            env.pop(key)
    # Keep the coordinator's resolved limit even if the reviewer reads a different host.env.
    env.update(AGENT_MACHINERY_ROOT=str(runtime), OMB_RUNNER_REMOTE_WORKER="1",
               OMB_MAX_PARALLEL_VERIFIERS=str(config.max_parallel_verifiers),
               PYTHONDONTWRITEBYTECODE="1", GIT_TERMINAL_PROMPT="0", OMB_PYTHON_BIN=sys.executable,
               OMB_COMMON_BIN=str(runtime / "common-tools/bin/omb-common"))
    argv = [str(runtime / "runner/bin/omb-runner"),
            "--state-dir", str(directory), "--db", str(directory / "review.sqlite3"), *args]
    with (directory / "review.stderr").open("ab") as log:
        proc = owner.run_review(argv, cwd=runtime, env=env, stderr=log)
    result = json.loads(proc.stdout)
    if not isinstance(result, dict):
        raise contract.Recheck("missing worker result")
    return proc.returncode, result


def _binding(preview):
    return contract.digest([preview["merge_candidate"], preview["verification_plan"]])


def _approval_target(run, ctx, result):
    """Only a displayed candidate-spec request can authorize a worker approve."""
    from . import push_gate
    checks = (result.get("gate_summary") or {}).get("checks") or {}
    item = checks.get("protected_spec_paths") or {}
    paths = item.get("paths")
    preview = ctx["trusted_preview"]
    if not (ctx["trusted_exit_code"] == 11 and result.get("state") == "PAUSED_APPROVAL"
            and result.get("pause_reason") == "spec_change_requires_approval"
            and result.get("run_id") == ctx["trusted_paused_run"]
            and result.get("current_sha") == run["current_sha"]
            and result.get("base_sha") == run["base_sha"]
            and result.get("repo_root") == run["repo_root"]
            and _binding(result) == _binding(preview)
            and item.get("decision") == "requires_approval" and item.get("approved") is False
            and isinstance(paths, list) and paths and all(isinstance(p, str) and p for p in paths)
            and item.get("fingerprint") == push_gate._compute_spec_change_fingerprint(
                run["repo_root"], paths, commit_sha=run["current_sha"])):
        raise contract.Recheck("no matching candidate specification approval")
    return dict(worker=result["run_id"], sha=run["current_sha"], paths=sorted(paths),
                fingerprint=item["fingerprint"], preview_sha256=_binding(preview),
                result_sha256=contract.digest(result))


def approve_candidate(run, ctx, note, now):
    item = _approval_target(run, ctx, ctx["trusted_result"])
    ctx["trusted_approval"] = dict(item=item, note=note, approved_at=now)


def _receive(config, run, ctx, directory, now):
    target = verify_target(run, ctx)
    runtime, revision = _runtime(ctx, directory, target["base"])
    from .verifiers.common import merge_patch_command
    repo, candidate = run["repo_root"], target["candidate"]
    pr_ownership.current().snapshot_commands = (
        *integrations.policy_snapshot_commands(repo, candidate),
        integrations.policy_snapshot_commands(repo, candidate, generated=True)[1],
        merge_patch_command(repo, target["base"], candidate),
        [sys.executable, "-IB", str((runtime / "runner/src/omb_runner/review_worker.py").resolve())],
    )
    args = ["review", "--repo", run["repo_root"], "--stage", "merge", "--base", target["base"],
            "--candidate-sha", target["candidate"]]
    for name, flag in (("catalog_path", "--catalog"), ("readiness_path", "--readiness"),
                       ("selector_state_path", "--selector-state")):
        if ctx.get(name):
            args.extend([flag, ctx[name]])
    if ctx.get("live_selector"):
        args.append("--live-selector")
    code, preview = _invoke(config, runtime, directory, [*args, "--preview-policy"])
    if code != 0:
        raise contract.Recheck("trusted merge preview failed")
    contract.validate_preview(preview, **target)
    previous = ctx.get("trusted_paused_run")
    controls = comparison_purpose.observe(ctx, preview)
    if previous and controls != ctx.get("trusted_control_purposes"):
        raise contract.Recheck("the paused control purposes changed")
    if controls:
        ctx["trusted_control_purposes"] = controls
    if previous:
        if ctx["trusted_runner_sha"] != revision or _binding(ctx["trusted_preview"]) != _binding(preview):
            raise contract.Recheck("the paused review plan changed")
    from . import delivery_recheck, vm_delivery
    backend, endpoint = vm_delivery.select_execution_backend(ctx, verification_plan=preview["verification_plan"])
    if previous and ctx.get("trusted_exec_target", "local") != backend:
        raise contract.Recheck("the paused review target changed")
    grant = None
    if previous:
        args = ["resume", "--run-id", previous]
        if ctx["trusted_result"]["state"] == "PAUSED_APPROVAL":
            grant = ctx.pop("trusted_approval", None)
            if backend == "vm":
                rc, current = vm_delivery.probe_remote_review_status(
                    endpoint, ctx["deliver_repository"], target["candidate"], previous,
                    local_state_dir=directory, local_checkout=Path(run["repo_root"]),
                )
            else:
                rc, current = _invoke(config, runtime, directory, ["status", "--run-id", previous])
            if (rc or not grant or current != ctx["trusted_result"]
                    or _approval_target(run, ctx, current) != grant["item"]):
                raise contract.Recheck("the candidate approval no longer matches the request")
            args = ["approve", "--run-id", previous, "--run-now"]
            if grant["note"]:
                args.append("--note=" + grant["note"])
            ctx["spec_change_approval"] = dict(grant["item"], approved=True, note=grant["note"],
                                                approved_at=grant["approved_at"])
    delivery_recheck.before_worker(ctx, preview, revision, resuming=bool(previous), config=config, run=run)
    ctx["trusted_preview"] = preview
    ctx["trusted_runner_sha"] = revision
    ctx["trusted_exec_target"] = backend
    if backend == "vm":
        ctx["trusted_vm_host"] = endpoint["host"]
        code, result = vm_delivery.execute_remote_merge_review(
            config, run, ctx, directory, target, preview, endpoint,
            previous=previous, grant=grant,
        )
    else:
        from . import state_machine as sm
        ctx.pop("trusted_vm_host", None)
        with sm._ensure_local_run_slot(config):
            code, result = _invoke(config, runtime, directory, args)
    if (previous and result.get("run_id") != previous or not result.get("run_id")
            or Path(result.get("repo_root", "")).resolve() != Path(run["repo_root"]).resolve()
            or result.get("current_sha") != target["candidate"] or result.get("base_sha") != target["base"]
            or _runtime(ctx, directory, target["base"]) != (runtime, revision)):
        raise contract.Recheck("trusted review subject changed")
    ctx["trusted_result"] = result
    ctx["trusted_exit_code"] = code
    if ctx.get("verification_only_recheck"):
        delivery_recheck.check_dispatch(ctx)
    if (code, result.get("state")) in ((10, "PAUSED_QUOTA"), (11, "PAUSED_APPROVAL")):
        ctx["trusted_paused_run"] = result["run_id"]
        ctx["paused_from_state"] = "VERIFYING"
        ctx["question"] = (result.get("question") or "").replace(result["run_id"], run["run_id"])
        ctx["pending_approval_step"] = "VERIFYING"
        return result["state"]
    ctx.pop("trusted_paused_run", None)
    ctx.pop("pending_approval_step", None)
    if code == 1 and result.get("state") == "BLOCKED":
        gate = result.get("gate_summary")
        checks = gate.get("checks") if isinstance(gate, dict) else None
        rows = checks.get("verification") if isinstance(checks, dict) else None
        if isinstance(rows, list) and any(isinstance(r, dict) and r.get("timed_out") is True for r in rows):
            from . import incomplete_review
            return incomplete_review.park(config, run, ctx)
    try:
        outcome = contract.classify(code, result, preview, **target)
    except contract.PartialReview:
        if ctx.get("deliver_no_fix") or ctx.get("verification_only_recheck"):
            raise
        from . import reviewed_failure
        ctx["repair_only"] = reviewed_failure.repair_evidence(config, run, ctx)
        outcome = "repair_only"
    verify_target(run, ctx)
    ctx["trusted_outcome"] = outcome
    return "GATING"


def clear(ctx):
    for key in ("trusted_control_purposes", "trusted_preview", "trusted_runner_sha", "trusted_paused_run",
                "trusted_result", "trusted_approval", "trusted_exec_target", "trusted_vm_host",
                "trusted_exit_code", "trusted_outcome", "trusted_review_id", "trusted_error", "repair_only",
                "verification_preflight", "verification_preflight_invalidated", "verifier_selections",
                "pending_verifier_timeouts", "exhausted_verifiers", "gate_summary", "fix_feedback",
                "deliver_publication", "preflight_decision", "merge_comparison"):
        ctx.pop(key, None)
    ctx.update(verification_results={}, verifier_substeps={})


def receipt(ctx, outcome):
    target = subject(ctx)
    result = ctx.get("trusted_result")
    packet = contract.Receipt.issue(ctx.get("trusted_exit_code"), result, ctx.get("trusted_preview"), **target)
    packet.check(base=target["base"], head=target["head"], candidate=target["candidate"], state=outcome)
    _check_binding(ctx, outcome, result, target)
    return packet


def _check_binding(ctx, outcome, result, target):
    if comparison_purpose.observe(ctx, ctx["trusted_preview"], result=result) != ctx.get("trusted_control_purposes"):
        raise contract.Recheck("operator comparison changed")
    if (ctx.get("trusted_outcome") != outcome
            or ctx.get("verification_plan") != result["verification_plan"]
            or ctx.get("verification_specs") != result["verification_plan"]["verification_specs"]
            or ctx.get("verification_results") != result.get("verification_results", {})
            or ctx["merge_candidate"] != dict(result["merge_candidate"], head_sha=target["head"])
            or (ctx["deliver_repository"] == pr_publication.PROJECT
                and ctx.get("trusted_runner_sha") != target["base"])):
        raise contract.Recheck("delivery checkpoint differs from the trusted review")


def decision(config, run, ctx):
    """Recheck evidence locally. Only receipt() can authorize publication."""
    target = subject(ctx)
    outcome = ctx["trusted_outcome"]
    if outcome == "repair_only":
        from . import reviewed_failure
        _check_binding(ctx, outcome, ctx["trusted_result"], target)
        evidence = reviewed_failure.repair_evidence(config, run, ctx)
        if evidence != ctx.get("repair_only"):
            raise contract.Recheck("repair evidence changed")
        return dict(review_sha256=evidence["review_sha256"], repair_only=True)
    return receipt(ctx, outcome).check(base=target["base"], head=target["head"],
                                       candidate=target["candidate"], state=outcome)


def repair_feedback(ctx):
    if ctx.get("trusted_outcome") != "repair_only":
        return {"failures": ctx["gate_summary"]["failures"]}
    evidence = ctx["repair_only"]
    return dict(failures=[dict(gate="verifying", role="code-reviewer", verdict="fail",
                               findings=evidence["findings"])],
                unverified_items=evidence["unverified_items"],
                instruction="미검증 항목은 후속 검수 대상으로 보존한다. 지적 목록에서 직접 재현한 결함만 수정하고 검증을 생략하지 않는다.")


def verify(conn, config, run, ctx, now_fn=time.time):
    from . import state_machine as sm
    run_id = run["run_id"]
    started = int(now_fn())
    attempt = store.next_attempt_number(conn, run_id, "trusted_review")
    extra = {}
    try:
        if not sm._check_merge_checkout(run["repo_root"], run["current_sha"]):
            raise contract.Recheck("candidate checkout changed")
        review_id = ctx.setdefault("trusted_review_id", uuid.uuid4().hex)
        if uuid.UUID(review_id).hex != review_id:
            raise contract.Recheck("invalid review directory")
        directory = config.state_dir / "deliver" / run_id / "reviews" / review_id
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.parent.is_symlink():
            raise contract.Recheck("invalid review directory")
        pr_ownership.current().review_id = review_id
        state = _receive(config, run, ctx, directory, started)
        result = ctx["trusted_result"]
        reason = "trusted_merge_review"
        if state == "GATING":
            plan = result["verification_plan"]
            checks = result["gate_summary"]["checks"]
            if not sm._check_merge_checkout(run["repo_root"], run["current_sha"]):
                raise contract.Recheck("candidate checkout changed after verification")
            ctx.update(merge_candidate=dict(result["merge_candidate"], head_sha=ctx["deliver_current_head_sha"]),
                       verification_plan=plan, verification_specs=plan["verification_specs"],
                       verification_roles=[s["role"] for s in plan["verification_specs"]],
                       verification_results=result.get("verification_results", {}),
                       verifier_selections=result.get("verifier_selections") or {},
                       verification_preflight=dict(
                           results=checks["verification"], candidate_sha=run["current_sha"], dirty=False,
                           invariant_results=checks["repo_invariants"], warnings=result["gate_summary"]["warnings"],
                           base_sha=run["base_sha"],
                           fingerprint=sm._policy_snapshot(run["repo_root"], run["current_sha"]),
                           failures=[f for f in result["gate_summary"]["failures"] if f["gate"] == "verification"]))
            if checks.get("merge_comparison"):
                ctx["merge_comparison"] = checks["merge_comparison"]
            if checks.get("merge_tests"):
                ctx["verification_preflight"]["merge_tests"] = checks["merge_tests"]
            if checks.get("merge_gui"):
                ctx["merge_gui"] = checks["merge_gui"]
            if ctx["trusted_outcome"] == "repair_only":
                _check_binding(ctx, "repair_only", result, subject(ctx))
            else:
                receipt(ctx, ctx["trusted_outcome"])
        elif ctx.get("pending_preflight_recheck"):
            from . import delivery_recheck
            reason = delivery_recheck.REASON
            extra = dict(pause_reason=reason)
        else:
            extra = dict(pause_reason=result.get("pause_reason") or "trusted_review_paused",
                         resume_after=result.get("resume_after"))
    except (contract.Recheck, deliver.DeliverError, OSError, ValueError, KeyError, TypeError,
            sqlite3.Error, store.StoreError, subprocess.SubprocessError) as exc:
        state, reason = "BLOCKED", "merge_recheck_required"
        ctx["trusted_error"] = str(exc)[:300]
    record = {"outcome": ctx.get("trusted_outcome"), "error": ctx.get("trusted_error"),
              "review_id": ctx.get("trusted_review_id"), "runtime": ctx.get("trusted_runner_sha"),
              "worker": (ctx.get("trusted_result") or {}).get("run_id"),
              "preview_sha256": contract.digest(ctx.get("trusted_preview")),
              "result_sha256": contract.digest(ctx.get("trusted_result"))}
    finished = int(now_fn())
    return store.commit_step(
        conn, run_id, next_state=state, context=ctx, reason=reason, now=finished,
        attempt_record=store.AttemptRecord(step_name="trusted_review", attempt=attempt,
            executor="omb-runner", status="ok" if state == "GATING" else "blocked" if state == "BLOCKED" else "paused",
            exit_code=ctx.get("trusted_exit_code", 2), started_at=started, finished_at=finished,
            result_json=record), **extra)
