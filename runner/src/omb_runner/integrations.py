"""Subprocess wrappers for task-planner, model-selector, omb-common, and verification commands."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from .config import RunnerConfig
from .process_groups import terminate_process_group, wait_group
from . import repo_profile


class IntegrationError(RuntimeError):
    pass


def canonical_digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_selector_input(plan: dict, task: dict) -> dict:
    """Capture task inputs and the plan-contract fingerprint before Planner preflight."""
    contract = {
        "plan_id": plan["plan_id"],
        "project_root": plan["project_root"],
        "plan_goal": plan["goal"],
        "task": copy.deepcopy(task),
    }
    fp = canonical_digest(contract)
    result = {
        "task_id": f"{plan['plan_id']}:{task['task_id']}:{fp[:12]}",
        "goal": task["goal"],
        "acceptance": list(task["acceptance"]),
        "required_tools": list(task["required_tools"]),
        "preference": task.get("preference", "balanced"),
    }
    for key in ("environment", "requested_profile", "blocked_quota_groups", "routing_intent"):
        if key in task:
            result[key] = copy.deepcopy(task[key])
    return result


def _run_json_tool(argv: list[str], *, cwd: Path | None = None, env: dict | None = None, timeout: int = 60) -> tuple[int, dict | None, str]:
    merged_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "NO_COLOR": "1"}
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    parsed = None
    raw = (proc.stdout or "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None
    return proc.returncode, parsed, proc.stderr or proc.stdout


def repo_status(config: RunnerConfig, repo_root: str, *, revision: str | None = None) -> tuple[int, dict | None, str]:
    argv = [config.omb_common_bin, "repo-status", "--repo", repo_root]
    if revision:
        argv.extend(["--revision", revision])
    return _run_json_tool(argv)


def verify_files(config: RunnerConfig, repo_root: str, revision: str, paths: list[str]) -> tuple[int, dict | None, str]:
    argv = [config.omb_common_bin, "verify-files", "--repo", repo_root, "--revision", revision]
    for rel in paths:
        argv.extend(["--path", rel])
    return _run_json_tool(argv)


def test_log(config: RunnerConfig, log_path: str, exit_code: int, *, fmt: str = "unittest") -> tuple[int, dict | None, str]:
    return _run_json_tool([
        config.omb_common_bin,
        "test-log",
        "--format",
        fmt,
        "--file",
        log_path,
        "--exit-code",
        str(exit_code),
    ])


def test_log_unittest(config: RunnerConfig, log_path: str, exit_code: int) -> tuple[int, dict | None, str]:
    return test_log(config, log_path, exit_code, fmt="unittest")


_VITEST_SEG_RE = re.compile(r"(?:^|[\s/])vitest(?:\s|$)")
_NODE_TEST_SEG_RE = re.compile(r"(?:^|[\s/])node\b[^\n]*\s--test(?:\s|=|$)")


def detect_test_log_format(cmd: str, *, strict_unittest_log: bool = False) -> str | None:
    if "unittest" in cmd:
        return "unittest"
    segments = [seg.strip() for seg in re.split(r"(?:&&|\|\||[;\n|])", cmd) if seg.strip()]
    if segments:
        vitest_count = sum(1 for seg in segments if _VITEST_SEG_RE.search(seg))
        node_test_count = sum(1 for seg in segments if _NODE_TEST_SEG_RE.search(seg))
        if _VITEST_SEG_RE.search(segments[-1]) and vitest_count == 1 and node_test_count == 0:
            return "vitest"
        if _NODE_TEST_SEG_RE.search(segments[-1]) and node_test_count == 1 and vitest_count == 0:
            return "node-test"
    if strict_unittest_log:
        return "unittest"
    return None


def acceptance_check(config: RunnerConfig, plan_path: str, results_path: str | None = None) -> tuple[int, dict | None, str]:
    argv = [config.omb_common_bin, "acceptance-check", "--plan", plan_path]
    if results_path:
        argv.extend(["--results", results_path])
    return _run_json_tool(argv)


def pm_packet(
    config: RunnerConfig,
    *,
    plan_path: str,
    handoff_path: str,
    results_path: str,
    allow_simulation: bool = False,
) -> tuple[int, dict | None, str]:
    argv = [
        config.omb_common_bin,
        "pm-packet",
        "--plan",
        plan_path,
        "--handoff",
        handoff_path,
        "--results",
        results_path,
    ]
    if allow_simulation:
        argv.append("--allow-simulation")
    return _run_json_tool(argv)


def validate_plan(config: RunnerConfig, plan_path: str, *, catalog_path: str | None = None) -> tuple[int, dict | None, str]:
    argv = [config.task_planner_bin, "validate", "--plan", plan_path]
    if catalog_path:
        argv.extend(["--catalog", catalog_path])
    return _run_json_tool(argv)


def _selector_env(config: RunnerConfig) -> dict[str, str]:
    src = str(config.model_selector_root / "src")
    prev = os.environ.get("PYTHONPATH", "")
    return {"PYTHONPATH": f"{src}:{prev}" if prev else src}


def resolve_catalog(
    config: RunnerConfig,
    *,
    catalog_path: str,
    readiness_path: str,
    output_path: str,
    now: int | None = None,
) -> tuple[int, dict | None, str]:
    argv = [
        config.python_bin,
        "-B",
        "-m",
        "model_selector.cli",
        "resolve-catalog",
        "--catalog",
        catalog_path,
        "--readiness",
        readiness_path,
        "--output",
        output_path,
    ]
    if now is not None:
        argv.extend(["--now", str(now)])
    return _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))


def verifier_candidates(config, ctx, spec):
    selection = spec["selection"]
    argv = [config.python_bin, "-B", "-m", "model_selector.cli", "verifier-candidates",
            "--catalog", ctx["catalog_path"], "--role", spec["role"]]
    for tool in selection["required_tools"]:
        argv.extend(["--tool", tool])
    for tier in selection["allowed_tiers"]:
        argv.extend(["--tier", str(tier)])
    for group in ctx.get("blocked_quota_groups", []):
        argv.extend(["--blocked-group", group])
    for profile in ctx.get("disabled_profiles", []):
        argv.extend(["--disabled-profile", profile])
    if ctx.get("readiness_path"):
        argv.extend(["--readiness", ctx["readiness_path"]])
    # Protected merge review must never delegate to a fallback-only
    # (paid) billing route, and omits both domain hints (routing intent and
    # goal inference).
    plan = ctx.get("verification_plan") if isinstance(ctx.get("verification_plan"), dict) else {}
    protected_merge = bool(
        ctx.get("merge_candidate") or plan.get("stage") == "merge" or spec.get("protected_merge"))
    if protected_merge:
        argv.append("--protected-merge")
    # Strategy/substep specialization, worker independence and the
    # codebase-details OpenCode requirement are selector-side policy;
    # forward them instead of silently collapsing to the plain ordering.
    argv.extend(["--strategy", str(spec.get("strategy", "standard"))])
    task = ctx.get("task_snapshot") if isinstance(ctx.get("task_snapshot"), dict) else {}
    sel_input = ctx.get("selector_input") if isinstance(ctx.get("selector_input"), dict) else {}
    assessment = ctx.get("assessment") if isinstance(ctx.get("assessment"), dict) else {}
    intent = (spec.get("routing_intent") or task.get("routing_intent")
              or sel_input.get("routing_intent") or assessment.get("routing_intent"))
    if intent and not protected_merge:
        argv.extend(["--routing-intent", str(intent)])
    worker = None
    worker_id = ctx.get("last_exec_profile_id")
    for cand in ctx.get("candidates", []) or []:
        if isinstance(cand, dict) and cand.get("id") == worker_id:
            worker = cand
            break
    profile_by_id = {}
    resolved_path = ctx.get("resolved_catalog_path") or ctx.get("catalog_path")
    if resolved_path:
        try:
            catalog = json.loads(Path(resolved_path).read_text(encoding="utf-8"))
            if isinstance(catalog, dict):
                profile_by_id = {p["id"]: p for p in catalog.get("profiles", [])
                                 if isinstance(p, dict) and isinstance(p.get("id"), str)}
        except (OSError, ValueError):
            profile_by_id = {}
    worker_profile = profile_by_id.get(worker_id) if worker_id else None
    if worker_id:
        argv.extend(["--worker-profile", str(worker_id)])
    worker_model = (worker or {}).get("model") or (worker_profile or {}).get("model")
    if worker_model:
        argv.extend(["--worker-model", str(worker_model)])
    # Only pass the catalog family when that profile id still describes the
    # executed model; a reused id must not suppress model-based family inference.
    worker_family = None
    if worker_profile and worker_model and worker_profile.get("model") == worker_model:
        worker_family = worker_profile.get("family")
    if worker_family:
        argv.extend(["--worker-family", str(worker_family)])
    runtime_cooldowns = ctx.get("runtime_cooldowns")
    if isinstance(runtime_cooldowns, dict):
        for group, until in runtime_cooldowns.items():
            if isinstance(group, str) and group and type(until) is int and until > 0:
                argv.extend(["--cooling-group", group, str(until)])
    if spec.get("codebase_required_jobs"):
        argv.append("--codebase-required-jobs")
    try:
        return _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, None, str(exc)


def check_candidates(config, packet_path, catalog_path, readiness_path, now):
    argv = [config.python_bin, "-B", "-m", "model_selector.cli", "check-candidates",
            "--packet", str(packet_path), "--catalog", catalog_path, "--now", str(now)]
    if readiness_path:
        argv.extend(["--readiness", readiness_path])
    return _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))


def recommend_model(
    config: RunnerConfig,
    *,
    task_path: str,
    catalog_path: str,
    state_path: str,
    readiness_path: str | None = None,
    decision_file: str | None = None,
    live: bool = False,
    now: int | None = None,
) -> tuple[int, dict | None, str]:
    argv = [
        config.python_bin,
        "-B",
        "-m",
        "model_selector.cli",
        "recommend",
        "--task",
        task_path,
        "--catalog",
        catalog_path,
        "--state",
        state_path,
    ]
    if readiness_path:
        argv.extend(["--readiness", readiness_path])
        if now is not None:
            argv.extend(["--now", str(now)])
    if live:
        argv.append("--live")
    elif decision_file:
        argv.extend(["--decision-file", decision_file])
    return _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))


def update_readiness(
    config: RunnerConfig,
    *,
    readiness_path: str,
    event: str,
    profile_id: str | None = None,
    quota_group: str | None = None,
    blocked_until: int | None = None,
    source_run_id: str | None = None,
    reason: str | None = None,
    now: int | None = None,
) -> tuple[int, dict | None, str]:
    argv = [
        config.python_bin,
        "-B",
        "-m",
        "model_selector.cli",
        "update-readiness",
        "--readiness",
        readiness_path,
        "--event",
        event,
    ]
    if profile_id:
        argv.extend(["--profile", profile_id])
    if quota_group:
        argv.extend(["--quota-group", quota_group])
    if blocked_until is not None:
        argv.extend(["--blocked-until", str(blocked_until)])
    if source_run_id:
        argv.extend(["--source-run-id", source_run_id])
    if reason:
        argv.extend(["--reason", reason])
    if now is not None:
        argv.extend(["--now", str(now)])
    return _run_json_tool(argv, cwd=config.model_selector_root, env=_selector_env(config))


def _resolve_shell_command(command: str) -> list[str]:
    for shell in ("/bin/zsh", "/bin/bash"):
        if os.path.isfile(shell) and os.access(shell, os.X_OK):
            return [shell, "-lc", command]
    return ["/bin/sh", "-c", command]


def run_verification_command(
    command: str, *, repo_root: str, log_path: Path, timeout_sec: int = 300,
    env_overrides: dict[str, str] | None = None,
) -> tuple[int, bool]:
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = {**repo_profile.clean_git_env(), "NO_COLOR": "1"}
    for k, v in (env_overrides or {}).items():
        env[str(k)] = str(v)
    fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out_f:
        proc = subprocess.Popen(
            _resolve_shell_command(command),
            cwd=repo_root,
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )

        # Shared policy (process_groups.wait_group): the group outlives
        # its leader when the command backgrounds work, so one deadline
        # covers both the leader wait and the group-exit probe.
        try:
            code = wait_group(proc, timeout_sec)
            return code, False
        except subprocess.TimeoutExpired:
            terminate_process_group(proc)
            return -1, True
        except BaseException:
            terminate_process_group(proc)
            raise
