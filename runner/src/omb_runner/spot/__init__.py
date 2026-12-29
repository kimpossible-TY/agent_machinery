"""Opt-in Linux checks controlled by the local Runner."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..integrations import detect_test_log_format, sha256_file
from ..private_lock import file_lock
from . import gce, pool, snapshot
from .policy import (
    IDLE_SECONDS,
    USD,
    ApprovalRequired,
    Policy,
    Unavailable,
    approval_fields,
    charge,
    preview_cost,
    quote,
    reserve,
)


@contextmanager
def controller(directory):
    """Prevent simultaneous resume/drive calls from purchasing duplicate workers."""
    with file_lock(directory / "spot.lock") as acquired:
        yield acquired


def bind(ctx, repo, mode, stage):
    if mode is None:
        return
    if mode not in ("normal", "urgent") or stage == "merge":
        raise ValueError("Spot checks require normal or urgent mode outside merge")
    policy = Policy.read(repo)
    ctx["spot_checks"] = {"mode": mode, "policy": policy.fingerprint()}


def _bound_policy(repo, options):
    policy = Policy.read(repo)
    if policy.fingerprint() != options["policy"]:
        raise Unavailable("Spot policy changed since run creation")
    return policy


def requires_clean_candidate(repo, ctx, commands):
    options = ctx.get("spot_checks")
    if not options or not commands:
        return False
    try:
        policy = _bound_policy(repo, options)
    except (OSError, ValueError) as exc:
        raise Unavailable("Spot configuration unavailable before worker dispatch") from exc
    return any(cmd in policy.commands for cmd in commands)


def _duration(count, timeout):
    seconds = gce.BOOT_SECONDS + 180 + count * (timeout + gce.TRANSFER_SECONDS)
    if seconds > 86400:
        raise Unavailable("Spot check batch exceeds 24 hours")
    return seconds


def preview(repo, mode, stage, commands, timeout):
    """Show routing and cost without reserving money or contacting GCP."""
    if not mode:
        return {}
    if stage == "merge":
        raise ValueError("Spot checks cannot override merge evidence")
    report = {"mode": mode, "status": "unconfigured"}
    try:
        policy = Policy.read(repo)
        routing = ["spot" if cmd in policy.commands else
                   "local" if cmd in policy.local_commands else "blocked" for cmd in commands]
        report["commands"] = [{"command": cmd, "target": target} for cmd, target in zip(commands, routing, strict=True)]
        if "blocked" in routing:
            report["status"] = "command_not_allowed"
        elif "spot" not in routing:
            report["status"] = "local_only"
        else:
            ticket = preview_cost(policy, _duration(len(commands), timeout), mode == "urgent")
            report.update(ticket.summary(), status="preview")
    except (OSError, ValueError, sqlite3.Error, Unavailable) as exc:
        report["message"] = str(exc)
    return {"spot_preview": report}


def approve(ctx):
    pending = ctx.pop("pending_spot", None)
    if not pending:
        raise ValueError("missing pending Spot budget request")
    ctx["spot_approval"] = {**pending, "token": uuid.uuid4().hex}


@dataclass
class _Plan:
    commands: list[str]
    paths: list[Path]
    env: dict
    timeout: int
    local: Callable | None
    guard: Callable | None
    validate_logs: Callable | None

    def check_owner(self):
        if self.guard and not self.guard(self.timeout + gce.TRANSFER_SECONDS + gce.BOOT_SECONDS + 240):
            raise Unavailable("Spot controller lost the run or its resource leases")


def _execute(plan, policy, ticket, data, duration, report, completed, finish):
    commands, paths = plan.commands, plan.paths

    def local_prefix():
        while len(completed) < len(commands) and commands[len(completed)] in policy.local_commands:
            index = len(completed)
            plan.check_owner()
            code, timed_out = plan.local(index)
            completed.append({"code": code, "timed_out": timed_out, "zone": "local",
                              "log_sha256": sha256_file(paths[index], no_follow=True)})

    warm = None
    warm_opened = False
    settle_if_clean = True
    try:
        local_prefix()  # A Git preflight does not need a running VM.
        if len(completed) == len(commands):
            finish()
            return
        plan.check_owner()
        claim_time = time.monotonic()
        if len(ticket.zones) > 1:
            warm = pool.claim(policy, duration, ticket)
            settle_if_clean = warm is None
            if warm:
                claim_time = time.monotonic()
        routes = list(ticket.zones)
        if warm:
            routes.remove(warm.zone)
            routes.insert(0, warm.zone)
        for zone in routes:
            plan.check_owner()
            worker = warm if warm and warm.zone == zone else gce.Worker(policy, zone)
            attempt = {"zone": zone, "worker": worker.name, "from_index": len(completed),
                       "reused": worker.reused, "state": "starting"}
            report["attempts"].append(attempt)
            start = time.monotonic()
            batch_deadline = start + duration
            settle_if_clean = False
            try:
                if worker is warm:
                    warm_opened = True
                with worker.open(duration, len(data), deadline=batch_deadline):
                    attempt.update(instance_id=worker.instance_id, state="running")
                    while len(completed) < len(commands):
                        index = len(completed)
                        attempt_id = uuid.uuid4().hex
                        attempt.update(index=index, attempt_id=attempt_id)
                        plan.check_owner()
                        result = worker.check(commands[index], data, plan.env, plan.timeout, attempt_id,
                                              deadline=batch_deadline)
                        path = paths[index]
                        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                        with os.fdopen(fd, "wb") as f:
                            f.write(result.log)
                        completed.append({
                            "code": result.code, "timed_out": result.timed_out,
                            "zone": zone, "attempt_id": attempt_id,
                            "log_sha256": hashlib.sha256(result.log).hexdigest(),
                        })
                        local_prefix()
                    if worker.spot and finish():
                        pool.park(ticket, worker)
                    attempt["retained"] = worker.retained
                if not worker.spot:
                    finish()
                attempt["state"] = "finished"
            except gce.Capacity:
                attempt["state"] = "capacity"
                settle_if_clean = True
                continue
            except gce.Lost:
                attempt["state"] = "lost"
            except gce.CreateRejected:
                attempt["state"] = "rejected"
                settle_if_clean = True
                raise
            except Exception:
                attempt["state"] = "failed"
                raise
            finally:
                if worker.deleted or attempt["state"] in ("finished", "lost"):
                    billed_from = claim_time if worker is warm else start
                    elapsed = math.ceil(time.monotonic() - billed_from)
                    # Include the full potential idle extension for the shared worker.
                    if not worker.spot:
                        elapsed += IDLE_SECONDS
                    rate = policy.spot_rate if worker.spot else policy.standard_rate
                    ticket.used += charge(rate, elapsed)
                    settle_if_clean = True
                elif not worker.reused and not worker.contacted_gce:
                    settle_if_clean = True
            if len(completed) == len(commands):
                break
    except BaseException as exc:
        if warm is not None and not warm_opened and not warm.retained:
            warm.delete_spot()
            ticket.used += charge(policy.spot_rate, math.ceil(time.monotonic() - claim_time))
            settle_if_clean = True
        if settle_if_clean and isinstance(exc, Exception):
            ticket.settle_on_error = True
        raise
    if warm is not None and not warm_opened and not warm.retained:
        warm.delete_spot()


def _batch(run, ctx, plan):
    commands, paths, env, timeout = plan.commands, plan.paths, plan.env, plan.timeout
    repo = run["repo_root"]
    options = ctx["spot_checks"]
    policy = _bound_policy(repo, options)
    if ctx.get("dry_run") or not run["authorized"] or ctx.get("merge_candidate"):
        raise Unavailable("this run is ineligible for Spot checks")
    if not all(cmd in policy.commands or cmd in policy.local_commands for cmd in commands):
        raise Unavailable("explicitly allow every command as a Linux or local check")
    if not any(cmd in policy.commands for cmd in commands):
        return None
    if (set(env) - {"OMB_DIFF_BASE", "PYTHONDONTWRITEBYTECODE"}
            or env.get("PYTHONDONTWRITEBYTECODE", "1") != "1"
            or ("OMB_DIFF_BASE" in env and not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", env["OMB_DIFF_BASE"]))):
        raise Unavailable("unsupported remote environment")
    plan.check_owner()
    policy.validate_identity()
    data = snapshot.package(repo, run["current_sha"])
    digest = hashlib.sha256(data).hexdigest()
    batch = hashlib.sha256(json.dumps([
        run["run_id"], run["state"], run["current_sha"], digest, options,
        commands, env, timeout, [str(path) for path in paths],
    ], sort_keys=True).encode()).hexdigest()
    grant = ctx.pop("spot_approval", {})
    if grant and grant["batch"] != batch:
        raise Unavailable("approved Spot batch changed")
    completed = list(grant.get("completed", []))
    for index, record in enumerate(completed):
        path = paths[index]
        if path.is_symlink() or sha256_file(path, no_follow=True) != record["log_sha256"]:
            raise Unavailable("previous Spot evidence changed")
    duration = _duration(len(commands) - len(completed), timeout)
    report = ctx["spot_report"] = {
        "revision": run["current_sha"], "snapshot": digest, "attempts": list(grant.get("attempts", [])),
    }

    def finish():
        if plan.validate_logs is None:
            passed = all(
                not (record["code"] or record["timed_out"] or detect_test_log_format(
                    command, strict_unittest_log=bool(ctx.get("strict_unittest_log")),
                ))
                for command, record in zip(commands, completed, strict=True)
            )
        else:
            passed = plan.validate_logs(completed, plan.check_owner)
        plan.check_owner()
        if data != snapshot.package(repo, run["current_sha"]):
            raise Unavailable("candidate changed during Spot checks")
        return passed

    try:
        with reserve(policy, duration, urgent=options["mode"] == "urgent",
                     approval=grant or None, standard_only=grant.get("standard_only", False)) as ticket:
            report.update(ticket.summary())
            _execute(plan, policy, ticket, data, duration, report, completed, finish)
            report["batch_estimate_usd"] = ticket.used / USD
    except ApprovalRequired as exc:
        report.update(exc.quote.summary())
        pending = {"batch": batch, **approval_fields(exc.quote)}
        if grant:
            pending.update({key: grant[key] for key in ("completed", "attempts", "standard_only")
                            if key in grant})
        ctx["pending_spot"] = pending
        raise
    if len(completed) != len(commands):
        refund = ticket.refund[0] if ticket.refund else 0
        fallback = quote(policy, _duration(len(commands) - len(completed), timeout),
                         urgent=False, estimate=ticket.estimate + ticket.used - refund, standard_only=True)
        fallback.month = ticket.month
        ctx["pending_spot"] = {"batch": batch, "completed": completed,
                               "attempts": report["attempts"], "standard_only": True,
                               **approval_fields(fallback)}
        report["fallback"] = fallback.summary()
        raise ApprovalRequired(
            f"Spot routes exhausted. Approve up to ${fallback.hold/USD:.4f} "
            "for remaining checks on standard b?", fallback,
        )
    return completed


def run_checks(run, ctx, commands, paths: list[Path], env, timeout, *, local=None, guard=None, validate_logs=None):
    try:
        return _batch(run, ctx, _Plan(commands, paths, env, timeout, local, guard, validate_logs))
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            subprocess.SubprocessError, sqlite3.Error) as exc:
        raise Unavailable(f"Spot configuration, staging or transport error ({type(exc).__name__})") from exc
