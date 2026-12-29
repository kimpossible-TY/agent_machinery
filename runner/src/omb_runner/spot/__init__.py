"""Opt-in Linux checks controlled by the local Runner."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid

from . import gce, snapshot
from .policy import ApprovalRequired, Policy, USD, Unavailable, charge, reserve


def bind(ctx, repo, mode, stage):
    if mode is None:
        return
    if mode not in ("normal", "urgent") or stage == "merge":
        raise ValueError("Spot checks require normal or urgent mode outside merge")
    policy = Policy.read(repo)
    ctx["spot_checks"] = {"mode": mode, "policy": policy.fingerprint()}


def approve(ctx):
    pending = ctx.pop("pending_spot", None)
    if not pending:
        raise ValueError("missing pending Spot budget request")
    ctx["spot_approval"] = {**pending, "token": uuid.uuid4().hex}


def _execute(policy, ticket, commands, paths, data, env, timeout, duration, report, completed):
    for zone in ticket.zones:
        worker = gce.Worker(policy, zone)
        attempt = {"zone": zone, "worker": worker.name, "from_index": len(completed), "state": "starting"}
        report["attempts"].append(attempt)
        start = time.monotonic()
        try:
            with worker.open(duration):
                attempt.update(instance_id=worker.instance_id, state="running")
                while len(completed) < len(commands):
                    index = len(completed)
                    attempt_id = uuid.uuid4().hex
                    attempt.update(index=index, attempt_id=attempt_id)
                    result = worker.check(commands[index], data, env, timeout, attempt_id)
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
            attempt["state"] = "finished"
        except gce.Capacity:
            attempt["state"] = "capacity"
            continue
        except gce.Lost:
            attempt["state"] = "lost"
        elapsed = math.ceil(time.monotonic() - start)
        if worker.started:
            elapsed += 45 * 60
        ticket.used += charge(policy.spot_rate if worker.spot else policy.standard_rate, elapsed)
        if len(completed) == len(commands):
            break


def _batch(run, ctx, commands, paths, env, timeout):
    repo = run["repo_root"]
    policy = Policy.read(repo)
    options = ctx["spot_checks"]
    if policy.fingerprint() != options["policy"]:
        raise Unavailable("Spot policy changed since run creation")
    if ctx.get("dry_run") or not run["authorized"] or ctx.get("merge_candidate"):
        raise Unavailable("this run is ineligible for Spot checks")
    if not all(cmd in policy.commands and len(json.dumps(cmd)) < 60000 for cmd in commands):
        raise Unavailable("checks must be explicitly approved for Linux replay")
    if (set(env) - {"OMB_DIFF_BASE", "PYTHONDONTWRITEBYTECODE"}
            or env.get("PYTHONDONTWRITEBYTECODE", "1") != "1"
            or ("OMB_DIFF_BASE" in env and not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", env["OMB_DIFF_BASE"]))):
        raise Unavailable("unsupported remote environment")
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
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != record["log_sha256"]:
            raise Unavailable("previous Spot evidence changed")
    duration = gce.BOOT_SECONDS + 180 + (len(commands) - len(completed)) * (timeout + gce.TRANSFER_SECONDS)
    if duration > 86400:
        raise Unavailable("Spot check batch exceeds 24 hours")
    report = ctx["spot_report"] = {
        "revision": run["current_sha"], "snapshot": digest, "attempts": list(grant.get("attempts", [])),
    }
    try:
        with reserve(policy, duration, urgent=options["mode"] == "urgent",
                     approval=grant.get("token"), standard_only=grant.get("standard_only", False)) as ticket:
            report.update(ticket.summary())
            _execute(policy, ticket, commands, paths, data, env, timeout, duration, report, completed)
            report["batch_estimate_usd"] = ticket.used / USD
    except ApprovalRequired:
        ctx["pending_spot"] = {"batch": batch}
        raise
    if len(completed) != len(commands):
        ctx["pending_spot"] = {"batch": batch, "completed": completed,
                               "attempts": report["attempts"], "standard_only": True}
        raise ApprovalRequired("Spot routes exhausted. Approve remaining checks on standard b?")
    if data != snapshot.package(repo, run["current_sha"]):
        raise Unavailable("candidate changed during Spot checks")
    return completed


def run_checks(run, ctx, commands, paths: list[Path], env, timeout):
    try:
        return _batch(run, ctx, commands, paths, env, timeout)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            subprocess.SubprocessError, sqlite3.Error) as exc:
        raise Unavailable(f"Spot configuration, staging or transport error ({type(exc).__name__})") from exc
