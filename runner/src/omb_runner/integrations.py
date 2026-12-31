"""Subprocess wrappers for task-planner, model-selector, omb-common, and verification commands."""
from contextlib import contextmanager
import tempfile
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import selectors
import time

from .config import RunnerConfig
from .process_groups import terminate_process_group, wait_group
from . import repo_profile


class IntegrationError(RuntimeError):
    pass


# Mode-agnostic canonical git-diff comparison flags (safe for --stat,
# --name-only, --raw, diff-tree, and patch output). --no-renames is final
# (rename detection is disabled; a rename appears as a delete plus an add),
# so no rename-detection flags may follow it.
CANONICAL_GIT_DIFF_FLAGS: tuple[str, ...] = (
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--ignore-submodules=none",
)

# Patch-rendering options layered on top of CANONICAL_GIT_DIFF_FLAGS for
# deterministic unified patch output (policy_snapshot, sync_repo_to_vm,
# review/merge patch capture). --unified=3 implies --patch in Git and MUST
# NOT be included in mode-agnostic CANONICAL_GIT_DIFF_FLAGS.
REVIEW_PATCH_OPTIONS: tuple[str, ...] = (
    "--no-color",
    "--submodule=short",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--diff-algorithm=myers",
    "--indent-heuristic",
    "--inter-hunk-context=0",
    "--unified=3",
)

REVIEW_DIFF_OPTIONS: tuple[str, ...] = (
    *CANONICAL_GIT_DIFF_FLAGS,
    *REVIEW_PATCH_OPTIONS,
)


def review_patch_env(env=None):
    source = os.environ if env is None else env
    canonical = {
        k: v for k, v in source.items()
        if k not in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_DIFF_OPTS",
                     "GIT_CONFIG_SYSTEM")
        and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    canonical.update({
        "LC_ALL": "C", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1",
    })
    return canonical


def canonical_git_diff_cmd(repo, *diff_args, patch: bool = False):
    """Canonical git-diff argv (single owner for all Runner diff invocations).

    Uses mode-agnostic ``CANONICAL_GIT_DIFF_FLAGS`` by default (safe with
    ``--stat``, ``--name-only``, ``--raw``). Pass ``patch=True`` when
    generating unified patch bytes so ``REVIEW_DIFF_OPTIONS`` (including
    ``--unified=3``) are applied without leaking patch hunks into
    non-patch modes.
    """
    flags = REVIEW_DIFF_OPTIONS if patch else CANONICAL_GIT_DIFF_FLAGS
    return [*review_git_command(repo), "diff", *flags, *diff_args]


def review_git_command(repo):
    return [
        "git", "--no-optional-locks", "--no-replace-objects", "-c", "core.quotePath=false", "-c", "core.fsmonitor=false",
        "-c", "diff.mnemonicPrefix=false", "-c", "diff.relative=false",
        "-c", f"core.attributesFile={os.devnull}",
        "-c", "diff.suppressBlankEmpty=false", "-c", "diff.outputIndicatorNew=+",
        "-c", "diff.outputIndicatorOld=-", "-c", "diff.outputIndicatorContext= ",
        "-C", str(repo),
    ]


def _hidden_and_skipped_index_paths(repo, env):
    flags = subprocess.check_output(["git", "ls-files", "-v", "-z"], cwd=repo, env=env, timeout=30)
    hidden = [row[2:] for row in flags.split(b"\0") if row[:1].islower()]
    skipped = [row[2:] for row in flags.split(b"\0") if row[:1].upper() == b"S"]
    return hidden, skipped


def _sparse_checkout_omitted(repo, env, skipped):
    if not skipped:
        return []
    sparse = subprocess.run(["git", "config", "--bool", "core.sparseCheckout"], cwd=repo,
                            env=env, capture_output=True, timeout=30)
    if sparse.returncode != 0 or sparse.stdout.strip() != b"true":
        return []
    return [path for path in skipped
            if not os.path.lexists(Path(repo) / os.fsdecode(path))]


def sparse_checkout_omitted_paths(repo: str) -> list[str]:
    """Tracked paths intentionally absent from a sparse checkout worktree.

    The single sparse-omission predicate shared by policy snapshots and VM
    transfer screening; inspecting flags never changes the user's index or
    sparse configuration.
    """
    env = review_patch_env(repo_profile.clean_git_env())
    _, skipped = _hidden_and_skipped_index_paths(repo, env)
    return [os.fsdecode(path) for path in _sparse_checkout_omitted(repo, env, skipped)]


@contextmanager
def review_git_env(repo, *, include_sparse_omitted: bool = False):
    """Expose assume-unchanged and skip-worktree edits to Git without changing the user index."""
    env = review_patch_env(repo_profile.clean_git_env())
    hidden, skipped = _hidden_and_skipped_index_paths(repo, env)
    if not include_sparse_omitted:
        omitted = set(_sparse_checkout_omitted(repo, env, skipped))
        skipped = [path for path in skipped if path not in omitted]
    if not hidden and not skipped:
        yield env
        return
    with tempfile.TemporaryDirectory() as tmp:
        source = subprocess.check_output(["git", "rev-parse", "--git-path", "index"],
                                         cwd=repo, env=env, timeout=30).removesuffix(b"\n")
        index = Path(tmp) / "index"
        index.write_bytes((Path(repo) / os.fsdecode(source)).read_bytes())
        env["GIT_INDEX_FILE"] = str(index)
        for option, paths in (("--no-assume-unchanged", hidden), ("--no-skip-worktree", skipped)):
            if paths:
                subprocess.run(["git", "-c", "core.ignorestat=false", "update-index", "--no-split-index",
                                option, "-z", "--stdin"], input=b"\0".join(paths) + b"\0",
                               cwd=repo, env=env, check=True, timeout=30)
        yield env


def checkout_matches_revision(
    repo: str, revision: str, *, verify_gitlink_head: bool = True,
) -> bool:
    """True iff index and worktree exactly reproduce ``revision``'s tree.

    Verifies every tracked entry's content through Git's clean/EOL filters,
    plus its type (regular/symlink/gitlink) and executable bit directly from
    the filesystem instead of relying only on ``git status``. Hidden
    assume-unchanged/skip-worktree edits and sparse checkout omissions are
    rejected, and nested gitlinks must be clean checkouts at the pinned
    commit. With ``verify_gitlink_head=False`` an inherited gitlink whose
    checkout is clean at its own HEAD is tolerated at admission time; the
    final gate always re-checks the pinned commit. The user's index, sparse
    configuration, and working paths are never modified.
    """
    try:
        env = review_patch_env(repo_profile.clean_git_env())

        def git_bytes(*args):
            return subprocess.check_output(
                ["git", "--no-optional-locks", "--no-replace-objects", "-C", repo, *args],
                env=env, timeout=30, stderr=subprocess.DEVNULL,
            )

        head = git_bytes("rev-parse", "--verify", "HEAD^{commit}").strip()
        target = git_bytes("rev-parse", "--verify", f"{revision}^{{commit}}").strip()
        if head != target:
            return False

        tree: dict[bytes, tuple[bytes, bytes]] = {}
        for entry in git_bytes("ls-tree", "-r", "-z", "--full-tree", target).split(b"\0"):
            if not entry:
                continue
            meta, sep, path = entry.partition(b"\t")
            if not sep or not path:
                return False
            mode, kind, oid = meta.split()
            if kind not in (b"blob", b"commit") or path in tree:
                return False
            tree[path] = (mode, oid)

        index: dict[bytes, tuple[bytes, bytes]] = {}
        for entry in git_bytes("ls-files", "--stage", "-z").split(b"\0"):
            if not entry:
                continue
            meta, sep, path = entry.partition(b"\t")
            if not sep or not path:
                return False
            mode, oid, stage = meta.split()
            if stage != b"0" or path in index:
                return False
            index[path] = (mode, oid)
        if index != tree:
            return False
        if git_bytes("ls-files", "--others", "--exclude-standard", "-z"):
            return False

        with review_git_env(repo, include_sparse_omitted=True) as raw_env:
            diff_env = review_patch_env(raw_env)
            diff_args = ["--raw", "-z", "--no-abbrev"]
            if not verify_gitlink_head:
                diff_args.append("--ignore-submodules=all")
            diff_args.extend([target.decode("ascii"), "--"])
            command = canonical_git_diff_cmd(repo, *diff_args)
            proc = subprocess.run(
                command, env=diff_env, capture_output=True, timeout=30, check=False,
            )
            if proc.returncode != 0 or proc.stdout:
                return False

        root = os.fsencode(repo)
        verified_dirs: set[bytes] = set()

        def parents_are_directories(path: bytes) -> bool:
            parts = path.split(b"/")[:-1]
            prefix = b""
            for part in parts:
                prefix = prefix + b"/" + part if prefix else part
                if prefix in verified_dirs:
                    continue
                try:
                    parent = os.lstat(os.path.join(root, prefix))
                except OSError:
                    return False
                if not stat.S_ISDIR(parent.st_mode):
                    return False
                verified_dirs.add(prefix)
            return True

        for path, (mode, oid) in tree.items():
            if not parents_are_directories(path):
                return False
            full = os.path.join(root, path)
            try:
                info = os.lstat(full)
            except OSError:
                return False
            if mode == b"160000":
                if not stat.S_ISDIR(info.st_mode):
                    return False
                sub_revision = oid.decode("ascii") if verify_gitlink_head else "HEAD"
                if not checkout_matches_revision(
                    os.fsdecode(full), sub_revision, verify_gitlink_head=True,
                ):
                    return False
                continue
            if mode == b"120000":
                if not stat.S_ISLNK(info.st_mode):
                    return False
                continue
            if mode not in (b"100644", b"100755") or not stat.S_ISREG(info.st_mode):
                return False
            if bool(info.st_mode & stat.S_IXUSR) != (mode == b"100755"):
                return False
        return True
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        return False



def stream_command_stdout(command, consume, timeout=30, *, env=None, stderr_limit=0, read_size=65536):
    """Stream subprocess output under one wall-clock deadline.

    `read_size` is an int or a zero-arg callable returning the next read
    size, so a bounded consumer can stop reading exactly at its limit
    instead of reading (and buffering) a full chunk past it.
    """
    deadline = time.monotonic() + timeout
    stderr = bytearray()
    with subprocess.Popen(command, env=env or repo_profile.clean_git_env(), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE if stderr_limit else subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, start_new_session=True) as proc:
        try:
            with selectors.DefaultSelector() as events:
                events.register(proc.stdout, selectors.EVENT_READ)
                if proc.stderr:
                    events.register(proc.stderr, selectors.EVENT_READ)
                while events.get_map():
                    remaining = deadline - time.monotonic()
                    ready = events.select(remaining) if remaining > 0 else []
                    if not ready:
                        raise subprocess.TimeoutExpired(command, timeout, stderr=bytes(stderr))
                    for key, _ in ready:
                        size = read_size() if callable(read_size) else read_size
                        data = os.read(key.fd, max(1, int(size)))
                        if not data:
                            events.unregister(key.fileobj)
                        elif key.fileobj is proc.stdout:
                            consume(data)
                        else:
                            stderr.extend(data)
                            del stderr[:-stderr_limit]
            if proc.wait(timeout=max(0, deadline - time.monotonic())):
                raise subprocess.CalledProcessError(proc.returncode, command, stderr=bytes(stderr))
        except BaseException:
            terminate_process_group(proc)
            raise


# Version of the policy_snapshot digest format. Increment whenever the byte
# stream fed into the digest changes so persisted preflight evidence from an
# older format is refreshed instead of being compared byte-for-byte.
POLICY_SNAPSHOT_VERSION = 2


def policy_snapshot(repo: str, head: str) -> str | None:
    """Bind preflight evidence to tracked changes and untracked input bytes."""
    def git(*args):
        return subprocess.check_output(
            ["git", "--no-optional-locks", "-C", repo, *args],
            env=review_patch_env(repo_profile.clean_git_env()), timeout=30,
        )

    try:
        if git("rev-parse", "HEAD").strip().decode("ascii") != head:
            return None
        # Hash staged content separately, preserving the historical byte
        # stream when there are no staged changes.
        digest = hashlib.sha256()
        with review_git_env(repo) as env:
            env = review_patch_env(env)
            staged = hashlib.sha256()
            stream_command_stdout(
                canonical_git_diff_cmd(
                    repo, "--cached", "--raw", "--no-abbrev", "-z", head, "--",
                ),
                staged.update, env=env,
            )
            if staged.digest() != hashlib.sha256(b"").digest():
                digest.update(b"index\0" + staged.digest())
            stream_command_stdout(
                canonical_git_diff_cmd(repo, "--binary", head, "--", patch=True),
                digest.update, env=env,
            )
        for raw_path in git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
            if not raw_path:
                continue
            path = Path(repo) / os.fsdecode(raw_path)
            if path.is_symlink():
                content = os.fsencode(os.readlink(path))
            elif path.is_file():
                content = sha256_file(path).encode("ascii")
            else:
                return None
            digest.update(raw_path + b"\0" + hashlib.sha256(content).digest())
        return digest.hexdigest()
    except (OSError, subprocess.SubprocessError):
        return None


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
    merged_env.pop("OMB_VM_CAPACITY", None)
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
    env.pop("OMB_VM_CAPACITY", None)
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
