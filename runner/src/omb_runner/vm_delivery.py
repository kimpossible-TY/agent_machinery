"""Owner-supervised Linux VM compute loop for `omb-runner deliver`.

Control plane (SQLite, `pr-ownership`, approvals, `git push`, GitHub status
publication, and `--auto-merge`) stays strictly on the MacBook host. Heavy
loop steps (`merge_review`, `repair_exec`, `prepush_check`) run over an
owner-supervised SSH channel on a pinned Linux VM with zero GitHub credentials.

This module uses stdlib-only top-level imports so the exact source file can be
streamed over SSH to a fresh Linux host via `python3 -I -B -c <source>`.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import runpy
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid

MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
MAX_TOTAL_ARTIFACTS_BYTES = 16 * 1024 * 1024
MAX_LOG_TAIL_BYTES = 4 * 1024 * 1024

_VALID_TARGETS = frozenset({"auto", "vm", "local"})
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_UNIT_RE = re.compile(r"^[0-9a-f]{32}$")
_MAC_CMD_MARKERS = ("swiftc", "xcodebuild", "flow:test", "osascript", "xcrun", ".app/", "/Users/")
_SELF_HOST_REPO = "kimpossible-TY/agent_machinery"
_VM_AUTOSTOP = Path("/usr/local/sbin/omb-idle-autostop")
_VM_LIB = Path("/usr/local/lib/omb-runner")
_REMOTE_STATE_ROOT_NAME = ".local/state/omb-merge-review"
_CLEAN_BOT_NAME = "omb-runner"
_CLEAN_BOT_EMAIL = "omb-runner@users.noreply.github.com"


# ---------------------------------------------------------------------------
# Target selection (host-side)
# ---------------------------------------------------------------------------

def resolve_requested_target(
    exec_target: str | None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve and validate the deliver compute execution target."""
    if exec_target is not None:
        raw = str(exec_target).strip().lower()
    else:
        raw = str((environ if environ is not None else os.environ).get("OMB_EXEC_TARGET") or "auto").strip().lower()
    if raw not in _VALID_TARGETS:
        raise ValueError(f"invalid_deliver_exec_target:{raw}")
    return raw


def plan_requires_local_host(
    verification_plan: dict | None = None,
    commands: Sequence[str] = (),
    origin_url: str | None = None,
) -> str | None:
    """Return a non-empty reason when a delivery step cannot be delegated to Linux VM."""
    from . import deliver

    if isinstance(origin_url, str) and origin_url.strip():
        if deliver.parse_github_repo_slug(origin_url) is None:
            return "local_origin_url"
    plan = verification_plan if isinstance(verification_plan, dict) else {}
    for spec in plan.get("verification_specs") or ():
        if isinstance(spec, dict) and str(spec.get("strategy") or "").startswith("gui-"):
            return "gui_verification_requires_local_host"
    all_cmds = [*(plan.get("test_commands") or ()), *commands]
    for cmd in all_cmds:
        if not isinstance(cmd, str):
            continue
        if any(marker in cmd for marker in _MAC_CMD_MARKERS):
            return "macos_command_requires_local_host"
    return None


def select_execution_backend(
    ctx: dict,
    *,
    verification_plan: dict | None = None,
    commands: Sequence[str] = (),
    remote_cfg=None,
) -> tuple[str, dict]:
    """Choose ('local', info) or ('vm', endpoint) for a deliver loop step."""
    from . import deliver, remote_vm

    mode = resolve_requested_target(ctx.get("deliver_exec_target") or "auto", environ={})
    if mode == "local":
        return "local", {}
    vm_host = ctx.get("deliver_vm_host")
    vm_ssh_config = ctx.get("deliver_vm_ssh_config")
    local_reason = plan_requires_local_host(
        verification_plan,
        commands=commands,
        origin_url=ctx.get("deliver_origin_url"),
    )
    if local_reason:
        if mode == "vm":
            raise deliver.DeliverError(f"cannot delegate to VM ({local_reason}); use --local")
        return "local", {"fallback_reason": local_reason}
    if isinstance(vm_host, str) and vm_host.strip():
        host = vm_host.strip()
        if not _HOST_RE.fullmatch(host):
            raise deliver.DeliverError(f"invalid_vm_host:{host}")
        return "vm", {"kind": "ssh_host", "host": host, "ssh_config": vm_ssh_config}
    cfg = remote_cfg if remote_cfg is not None else remote_vm.load_remote_config()
    if not cfg.enabled:
        if mode == "vm":
            cfg.require_target()
        return "local", {"fallback_reason": "remote_vm_disabled"}
    cfg.require_target()
    return "vm", {
        "kind": "remote_config",
        "config": cfg,
        "host": f"{cfg.instance}.{cfg.zone}.{cfg.project}",
    }


def uses_vm_coordinator_slot(ctx: dict | None, *, remote_cfg=None) -> bool:
    """Whether a host-side deliver coordinator delegates compute to a VM and should skip local run-slot."""
    from . import deliver

    if not isinstance(ctx, dict) or not ctx.get("deliver_mode"):
        return False
    if os.environ.get("OMB_VM_CAPACITY") == "1":
        return False
    try:
        backend, _endpoint = select_execution_backend(
            ctx,
            verification_plan=ctx.get("verification_plan"),
            remote_cfg=remote_cfg,
        )
    except (deliver.DeliverError, ValueError):
        return False
    return backend == "vm"


# ---------------------------------------------------------------------------
# SSH command construction & supervised protocol (shared)
# ---------------------------------------------------------------------------

def job_digest(request: dict) -> str:
    return hashlib.sha256(
        json.dumps(request, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def build_worker_ssh_command(endpoint: dict) -> tuple[str, list[str]]:
    """Return (host_label, ssh_argv) executing this module's worker over SSH stdin."""
    from . import remote_vm

    source = Path(__file__).read_text(encoding="utf-8")
    remote_cmd = shlex.join(["python3", "-I", "-B", "-c", source])
    kind = endpoint.get("kind")
    if kind == "remote_config":
        cfg = endpoint["config"]
        cfg.require_target()
        host_label = endpoint.get("host") or f"{cfg.instance}.{cfg.zone}.{cfg.project}"
        ip = remote_vm.ensure_vm_running(cfg)
        base = remote_vm._ssh_base_args(cfg, ip, allocate_tty=False, connect_timeout=15)
        user_host = base[-1]
        argv = [
            *base[:-1],
            "-T",
            "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            user_host,
            remote_cmd,
        ]
        return host_label, argv
    if kind == "ssh_host":
        host = str(endpoint.get("host") or "")
        if not _HOST_RE.fullmatch(host):
            raise ValueError("expected an SSH host alias")
        argv = [
            "ssh", "-T",
            "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes",
            "-oForwardAgent=no",
            "-oClearAllForwardings=yes",
            "-oConnectTimeout=15",
            "-oServerAliveInterval=30",
            "-oServerAliveCountMax=3",
        ]
        ssh_config = endpoint.get("ssh_config")
        if ssh_config:
            argv.extend(["-F", str(ssh_config)])
        argv.extend([host, remote_cmd])
        return host, argv
    raise ValueError(f"unsupported_vm_endpoint_kind:{kind}")


def dispatch_once(endpoint: dict, request: dict, *, timeout: float | None = 60) -> dict:
    """Run a non-mutating observe/probe query over SSH without registering a remote unit."""
    _host, argv = build_worker_ssh_command(endpoint)
    proc = subprocess.run(
        argv,
        input=(json.dumps(request) + "\n").encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=True,
    )
    return json.loads(proc.stdout.decode("utf-8"))


def owned_dispatch(owner, endpoint: dict, request: dict) -> dict:
    """Execute one supervised VM operation bound to the active Mac PR owner."""
    host_label, argv = build_worker_ssh_command(endpoint)
    identity = {
        "scope": owner.scope.key,
        "generation": owner.generation,
        "unit": uuid.uuid4().hex,
        "host": host_label,
        "job": job_digest(request),
    }
    owner.require_drained()
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        proc.stdin.write(json.dumps({"identity": identity, "request": request}).encode("utf-8") + b"\n")
        proc.stdin.flush()
        if not select.select([proc.stdout], [], [], 60)[0]:
            raise ValueError("remote review registration timeout")
        ready_line = proc.stdout.readline()
        if not ready_line:
            raise ValueError("remote worker exited before registration")
        ready = json.loads(ready_line.decode("utf-8"))
        if ready != identity or type(ready.get("generation")) is not int:
            raise ValueError("unexpected remote review registration")
        owner.register_remote(identity)
        owner.start_remote(identity, proc.stdin)
        stopping = False
        deadline = 0.0
        while not select.select([proc.stdout], [], [], 0.5)[0]:
            if stopping:
                if time.monotonic() > deadline:
                    raise ValueError("remote cleanup requires confirmation")
                continue
            try:
                owner.check()
            except Exception:
                stopping = True
                deadline = time.monotonic() + 20.0
            try:
                proc.stdin.write(b"-" if stopping else b".")
                proc.stdin.flush()
            except BrokenPipeError:
                stopping = True
                deadline = time.monotonic() + 20.0
        result_line = proc.stdout.readline()
        if not result_line:
            raise ValueError("unknown remote worker outcome")
        result = json.loads(result_line.decode("utf-8"))
        if proc.wait(timeout=15) != 0:
            raise ValueError("unknown remote worker outcome")
        owner.scope.finish_remote(identity, result["proof"])
        owner.require_drained()
        if result.get("packet") is None:
            err = result.get("error") or "remote worker interrupted"
            raise ValueError(err)
        return result["packet"]
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()


def reconcile_remote_operation(
    scope,
    *,
    generation: int,
    unit: str | None,
    vm_host: str | None = None,
    vm_ssh_config: str | None = None,
    remote_cfg=None,
) -> dict:
    """Confirm a stopped owner's remote VM exit receipt without starting new work."""
    from . import remote_vm

    if not unit or not _UNIT_RE.fullmatch(unit):
        raise ValueError("expected valid 32-hex --operation-id for reconcile-remote")
    view = scope.inspect()
    saved = next(
        (
            e for e in view.get("groups", [])
            if e.get("unit") == unit and e.get("step") == "review:remote"
        ),
        None,
    )
    if not saved or view.get("state") != "stopping" or view.get("generation") != generation:
        raise ValueError("need the stopped generation and matching remote operation")
    if vm_host:
        if not _HOST_RE.fullmatch(vm_host) or saved.get("host") != vm_host:
            raise ValueError("pinned --vm-host does not match the recorded remote operation")
        endpoint = {"kind": "ssh_host", "host": vm_host, "ssh_config": vm_ssh_config}
    else:
        cfg = remote_cfg if remote_cfg is not None else remote_vm.load_remote_config()
        cfg.require_target()
        host_label = f"{cfg.instance}.{cfg.zone}.{cfg.project}"
        if saved.get("host") != host_label:
            raise ValueError("configured VM does not match the recorded remote operation")
        endpoint = {"kind": "remote_config", "config": cfg, "host": host_label}
    identity = {k: saved[k] for k in ("scope", "generation", "unit", "host", "job")}
    proof = dispatch_once(endpoint, {"identity": identity, "observe": True})
    status = scope.finish_remote(identity, proof)
    return {"state": status["state"], "published": False, "drained": True}


# ---------------------------------------------------------------------------
# Git bundle & artifact helpers (shared, stdlib only)
# ---------------------------------------------------------------------------

def _git_clean_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_LITERAL_PATHSPECS": "1",
    }


def _git_cmd(repo: str | Path, *args: str, check: bool = True, timeout: int = 120,
             extra_env: dict[str, str] | None = None, umask: int = -1) -> subprocess.CompletedProcess:
    env = _git_clean_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="surrogateescape",
        env=env,
        check=check,
        timeout=timeout,
        umask=umask,
    )


def _repo_key(repository: str) -> str:
    return hashlib.sha256(repository.encode("utf-8")).hexdigest()[:16]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _valid_rel_artifact_path(rel: str) -> bool:
    if not isinstance(rel, str) or not rel or "\0" in rel or "\\" in rel:
        return False
    p = PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts or any(part in ("", ".") for part in p.parts):
        return False
    return True


def _read_bounded_file(path: Path, limit: int = MAX_ARTIFACT_BYTES) -> bytes | None:
    if not path.is_file() or path.is_symlink():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if st.st_size > limit:
            raise ValueError(f"artifact exceeds {limit} bytes: {path.name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError(f"artifact exceeds {limit} bytes: {path.name}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_log_tail(path: str | Path | None, limit: int = MAX_LOG_TAIL_BYTES) -> str:
    if not path:
        return ""
    p = Path(path)
    if not p.is_file() or p.is_symlink():
        return ""
    data = p.read_bytes()
    if len(data) > limit:
        data = data[-limit:]
    return data.decode("utf-8", errors="replace")


def create_git_bundle_b64(
    git_dir: Path,
    tip_refs: Mapping[str, str],
    *,
    exclude_commits: Sequence[str] = (),
) -> str | None:
    """Pack tip commits (minus known remote commits) into a bounded base64 git bundle."""
    cleaned_tips: dict[str, str] = {}
    for name, sha in tip_refs.items():
        if not _SHA40_RE.fullmatch(sha):
            raise ValueError(f"invalid bundle tip sha: {sha}")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ValueError(f"invalid bundle ref name: {name}")
        cleaned_tips[name] = sha
    if not cleaned_tips:
        return None
    excludes = [sha for sha in dict.fromkeys(exclude_commits) if _SHA40_RE.fullmatch(sha)]
    # Only include excludes that actually exist locally.
    valid_excludes = [
        sha for sha in excludes
        if _git_cmd(git_dir, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0
    ]
    # If every tip is already in the exclude set, nothing needs to travel.
    if all(sha in valid_excludes for sha in cleaned_tips.values()):
        return None

    token = uuid.uuid4().hex[:12]
    created_refs: list[str] = []
    with tempfile.TemporaryDirectory(prefix="omb-bundle-") as tmp:
        bundle_path = Path(tmp) / "delta.bundle"
        try:
            for name, sha in cleaned_tips.items():
                ref = f"refs/omb-bundle/{token}/{name}"
                _git_cmd(git_dir, "update-ref", ref, sha)
                created_refs.append(ref)
            rev_args = [*created_refs, *(f"^{sha}" for sha in valid_excludes)]
            proc = _git_cmd(git_dir, "bundle", "create", str(bundle_path), *rev_args, check=False)
            if proc.returncode != 0:
                if valid_excludes and "empty bundle" in (proc.stderr or "").lower():
                    return None
                raise ValueError(f"git bundle create failed: {(proc.stderr or proc.stdout).strip()[:300]}")
            raw = bundle_path.read_bytes()
            if len(raw) > MAX_BUNDLE_BYTES:
                raise ValueError(f"git bundle exceeds {MAX_BUNDLE_BYTES} bytes")
            return base64.b64encode(raw).decode("ascii")
        finally:
            for ref in created_refs:
                _git_cmd(git_dir, "update-ref", "-d", ref, check=False)


def unpack_git_bundle_b64(
    objects_dir: Path,
    bundle_b64: str | None,
    expected_shas: Sequence[str],
    *,
    init_bare: bool = True,
) -> None:
    """Decode and fetch a bounded git bundle into `objects_dir`, verifying commits exist."""
    if init_bare:
        objects_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not (objects_dir / "HEAD").is_file():
            _git_cmd(objects_dir, "init", "--bare", "-q")
    if bundle_b64:
        raw = base64.b64decode(bundle_b64.encode("ascii"), validate=True)
        if len(raw) > MAX_BUNDLE_BYTES:
            raise ValueError(f"git bundle exceeds {MAX_BUNDLE_BYTES} bytes")
        token = uuid.uuid4().hex[:12]
        with tempfile.TemporaryDirectory(prefix="omb-unbundle-") as tmp:
            bundle_path = Path(tmp) / "in.bundle"
            bundle_path.write_bytes(raw)
            _git_cmd(
                objects_dir, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                str(bundle_path), f"+refs/omb-bundle/*:refs/omb-remote/{token}/*",
                extra_env={"GIT_ALLOW_PROTOCOL": "file"},
            )
    for sha in expected_shas:
        if not _SHA40_RE.fullmatch(sha):
            raise ValueError(f"invalid expected commit sha: {sha}")
        if _git_cmd(objects_dir, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
            raise ValueError(f"missing commit after unbundle: {sha}")


def _rewrite_prefix_value(value, replacements: Sequence[tuple[str, str]]):
    if isinstance(value, str):
        for old, new in replacements:
            if not old or old == new:
                continue
            if value == old:
                return new
            if value.startswith(old + "/"):
                return new + value[len(old):]
        return value
    if isinstance(value, list):
        return [_rewrite_prefix_value(item, replacements) for item in value]
    if isinstance(value, dict):
        return {k: _rewrite_prefix_value(v, replacements) for k, v in value.items()}
    return value


def _write_artifacts(base_dir: Path, artifacts: Sequence[dict]) -> dict[str, Path]:
    """Validate and materialize returned artifacts strictly beneath `base_dir`."""
    resolved_base = base_dir.resolve()
    written: dict[str, Path] = {}
    total = 0
    for item in artifacts:
        rel = item.get("rel_path")
        expected_sha = item.get("sha256")
        b64 = item.get("content_b64")
        if not _valid_rel_artifact_path(rel) or not isinstance(b64, str) or not isinstance(expected_sha, str):
            raise ValueError("invalid returned artifact metadata")
        raw = base64.b64decode(b64.encode("ascii"), validate=True)
        if len(raw) > MAX_ARTIFACT_BYTES:
            raise ValueError(f"artifact exceeds limit: {rel}")
        total += len(raw)
        if total > MAX_TOTAL_ARTIFACTS_BYTES:
            raise ValueError("total returned artifacts exceed limit")
        if _sha256_bytes(raw) != expected_sha:
            raise ValueError(f"artifact checksum mismatch: {rel}")
        dest = resolved_base.joinpath(*PurePosixPath(rel).parts)
        if dest.resolve() != dest or resolved_base not in dest.parents:
            raise ValueError(f"unsafe artifact path: {rel}")
        dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
        with os.fdopen(os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(raw)
        os.replace(tmp, dest)
        written[rel] = dest
    return written


def _collect_review_artifacts(run_dir: Path) -> list[dict]:
    artifacts: list[dict] = []
    total = 0
    candidates: list[Path] = []
    logs_dir = run_dir / "logs"
    if logs_dir.is_dir() and not logs_dir.is_symlink():
        candidates.extend(
            sorted(p for p in logs_dir.glob("policy-preflight-*.log") if p.is_file() and not p.is_symlink())
        )
    reports_dir = run_dir / "reports"
    if reports_dir.is_dir() and not reports_dir.is_symlink():
        candidates.extend(
            sorted(p for p in reports_dir.rglob("*") if p.is_file() and not p.is_symlink())
        )
    for path in candidates:
        raw = _read_bounded_file(path, limit=MAX_ARTIFACT_BYTES)
        if raw is None:
            continue
        total += len(raw)
        if total > MAX_TOTAL_ARTIFACTS_BYTES:
            raise ValueError("review artifacts exceed transfer limit")
        rel = path.relative_to(run_dir).as_posix()
        if not _valid_rel_artifact_path(rel):
            continue
        artifacts.append({
            "rel_path": rel,
            "sha256": _sha256_bytes(raw),
            "content_b64": base64.b64encode(raw).decode("ascii"),
        })
    return artifacts


# ---------------------------------------------------------------------------
# Host-side step adapters
# ---------------------------------------------------------------------------

def probe_remote_commits(endpoint: dict, repository: str, shas: Sequence[str]) -> set[str]:
    clean = [s for s in dict.fromkeys(shas) if _SHA40_RE.fullmatch(s)]
    if not clean:
        return set()
    resp = dispatch_once(endpoint, {
        "op": "observe_commits",
        "repository": repository,
        "shas": clean,
    })
    present = resp.get("present") if isinstance(resp, dict) else []
    return {s for s in present if isinstance(s, str) and s in clean}


def probe_remote_review_status(
    endpoint: dict,
    repository: str,
    candidate: str,
    run_id: str,
    *,
    local_state_dir: Path,
    local_checkout: Path,
) -> tuple[int, dict]:
    """Read a paused VM review's status without advancing or approving it."""
    review_id = local_state_dir.name if _UNIT_RE.fullmatch(local_state_dir.name) else None
    packet = dispatch_once(endpoint, {
        "op": "review_status",
        "repository": repository,
        "candidate": candidate,
        "run_id": run_id,
        "review_id": review_id,
    })
    if not isinstance(packet, dict) or type(packet.get("exit_code")) is not int or not isinstance(packet.get("result"), dict):
        raise ValueError("malformed remote review status packet")
    replacements: list[tuple[str, str]] = []
    if isinstance(packet.get("remote_state_dir"), str) and packet["remote_state_dir"]:
        replacements.append((packet["remote_state_dir"].rstrip("/"), str(local_state_dir.resolve())))
    if isinstance(packet.get("remote_checkout"), str) and packet["remote_checkout"]:
        replacements.append((packet["remote_checkout"].rstrip("/"), str(local_checkout.resolve())))
    replacements.sort(key=lambda pair: len(pair[0]), reverse=True)
    return int(packet["exit_code"]), _rewrite_prefix_value(packet["result"], replacements)


def execute_remote_merge_review(
    config,
    run: dict,
    ctx: dict,
    directory: Path,
    target: dict,
    preview: dict,
    endpoint: dict,
    *,
    previous: str | None = None,
    grant: dict | None = None,
) -> tuple[int, dict]:
    """Run the read-only merge review on the pinned VM and materialize evidence locally."""
    from . import pr_ownership

    repository = str(ctx["deliver_repository"])
    base, head, candidate = target["base"], target["head"], target["candidate"]
    objects = Path(ctx["deliver_objects_dir"])
    remote_have = probe_remote_commits(endpoint, repository, (base, head, candidate))
    bundle_b64 = create_git_bundle_b64(
        objects,
        {"base": base, "head": head, "candidate": candidate},
        exclude_commits=sorted(remote_have),
    )
    review_id = directory.name if _UNIT_RE.fullmatch(directory.name) else None
    request = {
        "op": "merge_review",
        "repository": repository,
        "pr": int(ctx["deliver_pr"]),
        "base": base,
        "head": head,
        "candidate": candidate,
        "policy": target["policy"],
        "review_id": review_id,
        "live_selector": bool(ctx.get("live_selector")),
        "max_parallel_verifiers": int(config.max_parallel_verifiers),
        "bundle_b64": bundle_b64,
        "previous_run_id": previous,
        "previous_state": (ctx.get("trusted_result") or {}).get("state") if previous else None,
        "approval_note": (grant or {}).get("note") if grant else None,
    }
    packet = owned_dispatch(pr_ownership.current(), endpoint, request)
    if (not isinstance(packet, dict)
            or type(packet.get("exit_code")) is not int
            or not isinstance(packet.get("result"), dict)):
        raise ValueError("malformed remote merge review packet")
    result = packet["result"]
    worker_run_id = result.get("run_id")
    remote_state_dir = packet.get("remote_state_dir")
    remote_checkout = packet.get("remote_checkout")
    if worker_run_id and (
        not isinstance(worker_run_id, str)
        or worker_run_id in (".", "..")
        or Path(worker_run_id).name != worker_run_id
    ):
        raise ValueError("unsafe remote worker run_id")
    if worker_run_id and packet.get("artifacts"):
        _write_artifacts(directory / "runs" / worker_run_id, packet["artifacts"])
    local_checkout = str(Path(run["repo_root"]).resolve())
    replacements: list[tuple[str, str]] = []
    if isinstance(remote_state_dir, str) and remote_state_dir:
        replacements.append((remote_state_dir.rstrip("/"), str(directory.resolve())))
    if isinstance(remote_checkout, str) and remote_checkout:
        replacements.append((remote_checkout.rstrip("/"), local_checkout))
    replacements.sort(key=lambda pair: len(pair[0]), reverse=True)
    rewritten = _rewrite_prefix_value(result, replacements)
    return int(packet["exit_code"]), rewritten


def execute_remote_repair(
    config,
    run: dict,
    ctx: dict,
    endpoint: dict,
    *,
    cand: dict,
    prompt: str,
    resume_session_id: str | None,
    attempt: int,
    log_dir: Path,
):
    """Run one `FIX_LOOP -> EXECUTING` repair turn on the VM and import its commit bundle."""
    from . import deliver, pr_ownership
    from .adapters.base import CliResult

    repository = str(ctx["deliver_repository"])
    base_sha = run["base_sha"]
    prev_head = run["current_sha"]
    objects = Path(ctx["deliver_objects_dir"])
    branch_rw = Path(run["repo_root"])
    remote_have = probe_remote_commits(endpoint, repository, (base_sha, prev_head))
    bundle_b64 = create_git_bundle_b64(
        branch_rw,
        {"head": prev_head},
        exclude_commits=sorted(remote_have),
    )

    attachments: list[dict] = []
    feedback = ctx.get("fix_feedback") or {}
    report_path_str = feedback.get("code_review_report_path") if isinstance(feedback, dict) else None
    if isinstance(report_path_str, str) and report_path_str:
        report_path = Path(report_path_str)
        raw_report = _read_bounded_file(report_path, limit=MAX_ARTIFACT_BYTES)
        if raw_report is not None:
            attachments.append({
                "host_path": report_path_str,
                "rel_path": "code-review-deep.md",
                "sha256": _sha256_bytes(raw_report),
                "content_b64": base64.b64encode(raw_report).decode("ascii"),
            })

    request = {
        "op": "repair_exec",
        "repository": repository,
        "run_id": run["run_id"],
        "base": base_sha,
        "prev_head": prev_head,
        "retry_count": int(run.get("retry_count") or 0),
        "attempt": int(attempt),
        "executor": cand["executor"],
        "model": cand["model"],
        "effort": cand.get("effort"),
        "quota_group": cand.get("quota_group"),
        "resume_session_id": resume_session_id,
        "prompt": prompt,
        "timeout_sec": int(config.default_cli_timeout_sec),
        "bundle_b64": bundle_b64,
        "attachments": attachments,
    }
    packet = owned_dispatch(pr_ownership.current(), endpoint, request)
    if not isinstance(packet, dict) or not isinstance(packet.get("cli_result"), dict):
        raise ValueError("malformed remote repair packet")

    log_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    stdout_path = log_dir / f"exec-attempt-{attempt}-remote.stdout.log"
    stderr_path = log_dir / f"exec-attempt-{attempt}-remote.stderr.log"
    stdout_path.write_text(str(packet.get("stdout_log") or ""), encoding="utf-8")
    stderr_path.write_text(str(packet.get("stderr_log") or ""), encoding="utf-8")

    cr = packet["cli_result"]
    res = CliResult(
        status=str(cr.get("status") or "nonzero_exit"),
        exit_code=cr.get("exit_code"),
        session_id=cr.get("session_id"),
        structured_output=cr.get("structured_output"),
        stdout_log_path=str(stdout_path),
        stderr_log_path=str(stderr_path),
        error_detail=cr.get("error_detail"),
        retry_after_sec=cr.get("retry_after_sec"),
        request_metadata=tuple(cr.get("request_metadata") or ()),
    )

    repair_bundle_b64 = packet.get("repair_bundle_b64")
    new_head = packet.get("new_head")
    if res.status == "ok" and repair_bundle_b64 and isinstance(new_head, str) and _SHA40_RE.fullmatch(new_head):
        unpack_git_bundle_b64(objects, repair_bundle_b64, (new_head,), init_bare=False)
        deliver.clean_git(
            branch_rw, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
            str(objects), f"{new_head}:refs/deliver/remote-repair/{new_head}",
            extra_env={"GIT_ALLOW_PROTOCOL": "file"},
        )
        if deliver.clean_git(branch_rw, "merge-base", "--is-ancestor", prev_head, new_head, check=False).returncode != 0:
            raise deliver.DeliverError("remote repair commit is not a successor of previous head")
        if deliver.clean_git(branch_rw, "status", "--porcelain=v1", "--untracked-files=all").stdout.strip():
            raise deliver.DeliverError("local repair checkout is dirty before applying remote repair")
        deliver.clean_git(branch_rw, "checkout", "--quiet", "--detach", new_head)
    return res


def execute_remote_prepush_checks(
    config,
    run: dict,
    decision: dict,
    endpoint: dict,
    *,
    logs: Path,
    attempt: int,
) -> dict:
    """Run prepush slice/pr tests and invariant rules on the VM and verify logs locally."""
    from . import delivery_prepush, pr_ownership

    ctx = run.get("context") or {}
    target = decision["target"]
    repository = str(target["repo"])
    base_sha, after_sha = target["base"], target["after"]
    objects = Path(ctx["deliver_objects_dir"])
    branch_rw = Path(run["repo_root"])
    remote_have = probe_remote_commits(endpoint, repository, (base_sha, after_sha))
    bundle_b64 = create_git_bundle_b64(
        branch_rw,
        {"base": base_sha, "after": after_sha},
        exclude_commits=sorted(remote_have),
    )
    request = {
        "op": "prepush_check",
        "repository": repository,
        "base": base_sha,
        "after": after_sha,
        "attempt": int(attempt),
        "commands": list(decision["commands"]),
        "rules": list(decision["rules"]),
        "missing_ledger": decision.get("missing_ledger", "warn"),
        "timeout_sec": int(config.default_gate_timeout_sec),
        "bundle_b64": bundle_b64,
    }
    packet = owned_dispatch(pr_ownership.current(), endpoint, request)
    if not isinstance(packet, dict):
        raise ValueError("malformed remote prepush packet")

    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    written = _write_artifacts(logs, packet.get("artifacts") or ())

    rows: list[dict] = []
    failures: list[dict] = []
    for i, cmd in enumerate(decision["commands"]):
        raw_row = (packet.get("tests") or [])[i] if i < len(packet.get("tests") or []) else None
        if not isinstance(raw_row, dict) or raw_row.get("command") != cmd:
            raise delivery_prepush.IncompleteCheck("missing remote prepush command result")
        rel_name = f"deliver-prepush-{attempt}-{i}.log"
        local_log = written.get(rel_name)
        if local_log is None:
            raise delivery_prepush.IncompleteCheck(f"missing remote prepush log: {rel_name}")
        row = {
            "command": cmd,
            "exit_code": raw_row.get("exit_code"),
            "timed_out": raw_row.get("timed_out"),
            "log_path": str(local_log),
        }
        delivery_prepush._log_evidence(config, row)
        rows.append(row)
        delivery_prepush._assert_decided(row)
        if row["exit_code"]:
            failures.append({"gate": "verification", "reason": "deliver_prepush_test_failed", **row})

    for companion in decision["companions"]:
        if not companion["passed"] and companion.get("enforcement") != "warn":
            failures.append({
                "gate": "companion_paths",
                "reason": "missing_required_companion_path",
                "rule": companion["rule"],
                "message": companion["message"],
            })

    invariants: list[dict] = []
    for i, raw_inv in enumerate(packet.get("invariants") or []):
        rel_name = f"deliver-prepush-inv-{attempt}-{i}.log"
        local_log = written.get(rel_name)
        if local_log is None:
            raise delivery_prepush.IncompleteCheck(f"missing remote invariant log: {rel_name}")
        rec = dict(raw_inv, log_path=str(local_log))
        delivery_prepush._log_evidence(config, rec)
        invariants.append(rec)

    remote_errors = []
    for raw_err in packet.get("errors") or []:
        err = dict(raw_err)
        if isinstance(err.get("log_path"), str):
            name = Path(err["log_path"]).name
            if name in written:
                err["log_path"] = str(written[name])
        delivery_prepush._assert_decided(err)
        remote_errors.append(err)
    failures.extend(remote_errors)

    warnings = list(packet.get("warnings") or [])
    out = {
        "decision": decision,
        "generation": pr_ownership.current().generation,
        "tests": rows,
        "invariants": invariants,
        "warnings": warnings,
        "failures": failures,
        "passed": not failures,
    }
    if "supplement" in decision and not failures:
        from . import delivery_probe
        try:
            report = delivery_probe.replay(objects, target, extended=True)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise delivery_prepush.IncompleteCheck("supplemental check incomplete: " + str(exc)[:250]) from exc
        out["supplement"] = report
        if report["disagreements"]:
            failures.append({
                "gate": "prepush_supplement",
                "reason": "unresolved_control_purpose",
                "cases": report["disagreements"],
            })
            out["passed"] = False
    return out


# ---------------------------------------------------------------------------
# Remote Linux worker implementation (runs standalone via SSH stdin)
# ---------------------------------------------------------------------------

_VM_LOCAL_RUNNER_LIB = Path("Developer/agent_machinery/runner/src/omb_runner")


def _load_vm_admission_helpers(home_dir: Path) -> tuple[dict, dict] | None:
    """Load machinery_root + state_locks from /usr/local/lib/omb-runner or user runner checkout."""
    candidates: list[Path] = []
    if _VM_AUTOSTOP.is_file():
        candidates.append(_VM_LIB)
    local_lib = home_dir / _VM_LOCAL_RUNNER_LIB
    if (local_lib / "state_locks.py").is_file() and (local_lib / "machinery_root.py").is_file():
        candidates.append(local_lib)
    for lib_dir in candidates:
        if lib_dir.is_symlink() or not lib_dir.is_dir():
            continue
        mr = lib_dir / "machinery_root.py"
        sl = lib_dir / "state_locks.py"
        if mr.is_file() and sl.is_file() and not mr.is_symlink() and not sl.is_symlink():
            return runpy.run_path(str(mr)), runpy.run_path(str(sl))
    return None


def _touch_transfer_activity(locks_module: dict, state: Path, *, uid: int) -> None:
    """Refresh <state_dir>/locks/transfer.activity mtime safely under LOCK_SH."""
    locks_dir = locks_module["ensure_locks_dir"](state)
    activity_path = locks_dir / "transfer.activity"
    act_fd = locks_module["open_regular_lock"](activity_path, create=True, require_uid=uid)
    try:
        if os.utime in os.supports_fd:
            os.utime(act_fd, None)
        else:
            os.utime(activity_path, None, follow_symlinks=False)
    finally:
        os.close(act_fd)


@contextmanager
def _vm_admission(*, home_dir: Path | None = None, boot_id_path: Path | None = None):
    """Hold LOCK_SH on admission.lock and refresh transfer.activity against idle poweroff."""
    if home_dir is None:
        if os.environ.get("OMB_ALLOW_NON_LINUX_SUPERVISOR_TEST") == "1":
            yield
            return
        import pwd
        home_dir = Path(pwd.getpwuid(os.getuid()).pw_dir)
    uid = os.getuid()
    helpers = _load_vm_admission_helpers(home_dir)
    if helpers is None:
        if _VM_AUTOSTOP.is_file():
            raise ValueError("cannot load VM admission helpers")
        yield
        return
    paths, locks = helpers
    state = paths["resolve_vm_state_dir"](home_dir=str(home_dir))
    if state is None:
        if _VM_AUTOSTOP.is_file():
            raise ValueError("cannot resolve VM admission directory")
        yield
        return
    if not _VM_AUTOSTOP.is_file() and not Path(state).is_dir():
        yield
        return
    fd = locks["open_admission_lock"](state, require_uid=uid)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        if locks["admission_shutdown_pending"](fd, boot_id_path=boot_id_path):
            raise ValueError("vm_shutdown_pending")
        _touch_transfer_activity(locks, Path(state), uid=uid)
        try:
            yield
        finally:
            try:
                _touch_transfer_activity(locks, Path(state), uid=uid)
            except OSError:
                pass
    finally:
        os.close(fd)


def _remote_review_state_dir(job: Path, review_id: object) -> Path:
    if review_id is None:
        return job / "state"
    if not isinstance(review_id, str) or not _UNIT_RE.fullmatch(review_id):
        raise ValueError("invalid remote review_id")
    return job / "states" / review_id


def _remote_objects_dir(root: Path, repository: str) -> Path:
    objects = root / "objects" / f"{_repo_key(repository)}.git"
    objects.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not (objects / "HEAD").is_file():
        _git_cmd(objects, "init", "--bare", "-q")
    return objects


def _seed_objects_from_local_checkout(objects: Path, repository: str) -> None:
    """Optionally seed immutable commits from ~/Developer/<repo_name> without mutating it."""
    repo_name = repository.rsplit("/", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", repo_name):
        return
    local = Path.home() / "Developer" / repo_name
    if not local.is_dir() or local.is_symlink() or not (local / ".git").exists():
        return
    _git_cmd(
        objects, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
        str(local), "refs/heads/*:refs/seed/heads/*", "refs/remotes/origin/*:refs/seed/origin/*",
        check=False, extra_env={"GIT_ALLOW_PROTOCOL": "file"},
    )


def _remote_trusted_runtime(root: Path, objects: Path, repository: str, base_sha: str) -> Path:
    if repository == _SELF_HOST_REPO:
        runtime = root / "runtimes" / base_sha
        runtime.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not runtime.exists():
            with tempfile.TemporaryDirectory(dir=runtime.parent) as tmp:
                fresh = Path(tmp) / "rt"
                _git_cmd(
                    objects, "worktree", "add", "--quiet", "--detach", str(fresh), base_sha,
                    umask=0o022,
                )
                fresh.rename(runtime)
        if runtime.is_symlink() or _git_cmd(runtime, "rev-parse", "HEAD").stdout.strip() != base_sha:
            raise ValueError("VM runtime does not match trusted base")
        if _git_cmd(runtime, "status", "--porcelain=v1", "--untracked-files=all").stdout.strip():
            raise ValueError("VM runtime checkout is dirty")
        return runtime
    for cand in (
        Path.home() / ".local/share/omb-runner/reviewer",
        Path.home() / "Developer/agent_machinery",
    ):
        if (cand / "runner/bin/omb-runner").is_file() and not cand.is_symlink():
            return cand
    raise ValueError("no trusted omb-runner runtime available on VM")


def _remote_runner_env(runtime: Path, *, max_parallel_verifiers: int | None = None) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("GH_", "GITHUB_", "GIT_"))
    }
    env["AGENT_MACHINERY_ROOT"] = str(runtime)
    env["OMB_VM_CAPACITY"] = "1" if platform.system() == "Linux" else "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["OMB_PYTHON_BIN"] = sys.executable
    env["OMB_COMMON_BIN"] = str(runtime / "common-tools/bin/omb-common")
    if max_parallel_verifiers is not None:
        env["OMB_MAX_PARALLEL_VERIFIERS"] = str(int(max_parallel_verifiers))
    return env


def _remote_observe_commits(root: Path, request: dict) -> dict:
    repository = str(request["repository"])
    objects = _remote_objects_dir(root, repository)
    _seed_objects_from_local_checkout(objects, repository)
    present = []
    for sha in request.get("shas") or ():
        if isinstance(sha, str) and _SHA40_RE.fullmatch(sha):
            if _git_cmd(objects, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0:
                present.append(sha)
    return {"present": present}


def _remote_merge_review(root: Path, request: dict) -> dict:
    repository = str(request["repository"])
    base, head, candidate = request["base"], request["head"], request["candidate"]
    with _vm_admission():
        objects = _remote_objects_dir(root, repository)
        unpack_git_bundle_b64(objects, request.get("bundle_b64"), (base, head, candidate))
        if _git_cmd(objects, "merge-base", base, head).stdout.strip() != base:
            raise ValueError("PR branch behind base on VM")
        if (_git_cmd(objects, "rev-parse", f"{head}^{{tree}}").stdout.strip()
                != _git_cmd(objects, "rev-parse", f"{candidate}^{{tree}}").stdout.strip()):
            raise ValueError("PR head tree does not match merge candidate on VM")
        runtime = _remote_trusted_runtime(root, objects, repository, base)
        job = root / "reviews" / candidate
        job.mkdir(parents=True, mode=0o700, exist_ok=True)
        checkout = job / "checkout"
        if not checkout.exists():
            # Public read/traverse bits let cap-dropped Docker containers read /candidate.
            _git_cmd(objects, "worktree", "add", "--quiet", "--detach", str(checkout), candidate, umask=0o022)
        if (checkout.is_symlink()
                or _git_cmd(checkout, "rev-parse", "HEAD").stdout.strip() != candidate
                or _git_cmd(checkout, "status", "--porcelain=v1", "--untracked-files=all").stdout.strip()):
            raise ValueError("remote candidate checkout changed")
        state_dir = _remote_review_state_dir(job, request.get("review_id"))
        state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        env = _remote_runner_env(runtime, max_parallel_verifiers=request.get("max_parallel_verifiers"))
        readiness = Path.home() / "Developer/agent_machinery/model-selector/.state/readiness.local.json"
        previous = request.get("previous_run_id")
        if previous:
            if request.get("previous_state") == "PAUSED_APPROVAL":
                args = ["approve", "--run-id", previous, "--run-now"]
                if request.get("approval_note"):
                    args.append("--note=" + str(request["approval_note"]))
            else:
                args = ["resume", "--run-id", previous]
        else:
            args = [
                "review", "--repo", str(checkout), "--stage", "merge",
                "--base", base, "--candidate-sha", candidate,
            ]
            if readiness.is_file() and not readiness.is_symlink():
                args.extend(["--readiness", str(readiness)])
            if request.get("live_selector"):
                args.append("--live-selector")
        argv = [
            str(runtime / "runner/bin/omb-runner"),
            "--state-dir", str(state_dir),
            "--db", str(state_dir / "review.sqlite3"),
            *args,
        ]
        proc = subprocess.run(
            argv, cwd=runtime, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False,
        )
        try:
            result = json.loads(proc.stdout)
        except ValueError as exc:
            err = (proc.stderr or proc.stdout or "").strip()[:500]
            raise ValueError(f"remote runner failed to emit JSON (rc={proc.returncode}): {err}") from exc
        if not isinstance(result, dict):
            raise ValueError("remote runner returned non-object JSON")
        artifacts: list[dict] = []
        run_id = result.get("run_id")
        if isinstance(run_id, str) and run_id and Path(run_id).name == run_id and run_id not in (".", ".."):
            artifacts = _collect_review_artifacts(state_dir / "runs" / run_id)
        return {
            "exit_code": int(proc.returncode),
            "result": result,
            "runtime_sha": _git_cmd(runtime, "rev-parse", "HEAD", check=False).stdout.strip() or None,
            "remote_state_dir": str(state_dir.resolve()),
            "remote_checkout": str(checkout.resolve()),
            "artifacts": artifacts,
        }


def _remote_repair_exec(root: Path, request: dict) -> dict:
    repository = str(request["repository"])
    base_sha = request["base"]
    prev_head = request["prev_head"]
    with _vm_admission():
        objects = _remote_objects_dir(root, repository)
        unpack_git_bundle_b64(objects, request.get("bundle_b64"), (prev_head,))
        runtime = _remote_trusted_runtime(root, objects, repository, base_sha)
        job = root / "repairs" / f"{request['run_id']}-{uuid.uuid4().hex[:8]}"
        job.mkdir(parents=True, mode=0o700, exist_ok=True)
        branch_rw = job / "branch-rw"
        _git_cmd(objects, "worktree", "add", "--quiet", "--detach", str(branch_rw), prev_head, umask=0o022)
        try:
            # Ensure clean bot identity and zero remotes inside repair worktree.
            _git_cmd(branch_rw, "config", "user.name", _CLEAN_BOT_NAME)
            _git_cmd(branch_rw, "config", "user.email", _CLEAN_BOT_EMAIL)
            _git_cmd(branch_rw, "remote", "remove", "origin", check=False)

            prompt = str(request["prompt"])
            for att in request.get("attachments") or ():
                rel = att.get("rel_path")
                b64 = att.get("content_b64")
                sha = att.get("sha256")
                if not _valid_rel_artifact_path(rel) or not isinstance(b64, str) or not isinstance(sha, str):
                    continue
                raw = base64.b64decode(b64.encode("ascii"), validate=True)
                if _sha256_bytes(raw) != sha:
                    raise ValueError("attachment checksum mismatch")
                dest = job / "reports" / rel
                dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                dest.write_bytes(raw)
                host_path = att.get("host_path")
                if isinstance(host_path, str) and host_path:
                    prompt = prompt.replace(host_path, str(dest))

            state_dir = job / "state"
            state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            log_dir = job / "logs"
            log_dir.mkdir(parents=True, mode=0o700, exist_ok=True)

            env = _remote_runner_env(runtime)
            src_path = str(runtime / "runner/src")
            if src_path not in sys.path:
                sys.path.insert(0, src_path)
            for key in ("AGENT_MACHINERY_ROOT", "OMB_VM_CAPACITY", "OMB_PYTHON_BIN", "OMB_COMMON_BIN"):
                os.environ[key] = env[key]
            from omb_runner.adapters.base import CliRequest
            from omb_runner.cli_runner import run_cli
            from omb_runner.config import RunnerConfig

            vm_config = RunnerConfig.from_env(state_dir=state_dir)
            res = run_cli(
                CliRequest(
                    run_id=str(request["run_id"]),
                    step_name="exec",
                    repo_root=str(branch_rw),
                    executor=str(request["executor"]),
                    model=str(request["model"]),
                    effort=request.get("effort"),
                    prompt=prompt,
                    resume_session_id=request.get("resume_session_id"),
                    output_schema_path=str(vm_config.worker_schema_path),
                    timeout_sec=int(request.get("timeout_sec") or vm_config.default_cli_timeout_sec),
                    read_only=False,
                    log_dir=str(log_dir),
                    attempt=int(request.get("attempt") or 1),
                    quota_group=request.get("quota_group"),
                ),
                vm_config,
            )

            # Mirror deliver.finalize_and_push_fix commit hygiene when worker forgot git commit.
            porcelain = _git_cmd(
                branch_rw, "status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "-z"
            ).stdout
            dirty_paths = sorted({row[3:] for row in porcelain.split("\0") if row})
            worker_out = res.structured_output if isinstance(res.structured_output, dict) else {}
            if (
                res.status == "ok"
                and worker_out.get("status") == "completed"
                and dirty_paths
                and not worker_out.get("commit_sha")
            ):
                declared = set(worker_out.get("changed_files") or ())
                if declared and set(dirty_paths).issubset(declared):
                    _git_cmd(branch_rw, "add", "--", *dirty_paths)
                    _git_cmd(
                        branch_rw, "commit", "-q", "-m",
                        f"fix(deliver): address merge verification feedback (retry {int(request.get('retry_count') or 0)})",
                    )
                    porcelain = _git_cmd(
                        branch_rw, "status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "-z"
                    ).stdout
                    dirty_paths = sorted({row[3:] for row in porcelain.split("\0") if row})

            new_head = _git_cmd(branch_rw, "rev-parse", "HEAD").stdout.strip()
            repair_bundle_b64 = None
            if (
                res.status == "ok"
                and new_head != prev_head
                and _git_cmd(branch_rw, "merge-base", "--is-ancestor", prev_head, new_head, check=False).returncode == 0
            ):
                repair_bundle_b64 = create_git_bundle_b64(
                    branch_rw,
                    {"repair": new_head},
                    exclude_commits=[prev_head],
                )
            return {
                "cli_result": {
                    "status": res.status,
                    "exit_code": res.exit_code,
                    "session_id": res.session_id,
                    "structured_output": res.structured_output,
                    "error_detail": res.error_detail,
                    "retry_after_sec": res.retry_after_sec,
                    "request_metadata": list(getattr(res, "request_metadata", ()) or ()),
                },
                "stdout_log": _read_log_tail(res.stdout_log_path),
                "stderr_log": _read_log_tail(res.stderr_log_path),
                "new_head": new_head,
                "dirty_paths": dirty_paths,
                "repair_bundle_b64": repair_bundle_b64,
            }
        finally:
            _git_cmd(objects, "worktree", "remove", "--force", str(branch_rw), check=False)


def _remote_review_status(root: Path, request: dict) -> dict:
    repository = str(request["repository"])
    candidate = str(request["candidate"])
    run_id = str(request["run_id"])
    if not _SHA40_RE.fullmatch(candidate):
        raise ValueError("invalid candidate sha")
    job = root / "reviews" / candidate
    state_dir = _remote_review_state_dir(job, request.get("review_id"))
    checkout = job / "checkout"
    objects = _remote_objects_dir(root, repository)
    base_sha = _git_cmd(objects, "rev-list", "--parents", "-n", "1", candidate).stdout.split()[1]
    runtime = _remote_trusted_runtime(root, objects, repository, base_sha)
    env = _remote_runner_env(runtime)
    argv = [
        str(runtime / "runner/bin/omb-runner"),
        "--state-dir", str(state_dir),
        "--db", str(state_dir / "review.sqlite3"),
        "status", "--run-id", run_id,
    ]
    proc = subprocess.run(argv, cwd=runtime, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, check=False)
    result = json.loads(proc.stdout)
    return {
        "exit_code": int(proc.returncode),
        "result": result,
        "remote_state_dir": str(state_dir.resolve()),
        "remote_checkout": str(checkout.resolve()),
    }


def _remote_prepush_check(root: Path, request: dict) -> dict:
    repository = str(request["repository"])
    base_sha = request["base"]
    after_sha = request["after"]
    attempt = int(request.get("attempt") or 1)
    with _vm_admission():
        objects = _remote_objects_dir(root, repository)
        unpack_git_bundle_b64(objects, request.get("bundle_b64"), (base_sha, after_sha))
        runtime = _remote_trusted_runtime(root, objects, repository, base_sha)
        job = root / "prepush" / f"{after_sha[:12]}-{uuid.uuid4().hex[:8]}"
        logs = job / "logs"
        logs.mkdir(parents=True, mode=0o700, exist_ok=True)
        src_checkout = job / "src-checkout"
        # Materialize a detached worktree at after_sha so candidate_test_checkout's
        # --single-branch clone always sees after_sha and its base_sha ancestry.
        _git_cmd(objects, "worktree", "add", "--quiet", "--detach", str(src_checkout), after_sha, umask=0o022)
        src_path = str(runtime / "runner/src")
        if src_path not in sys.path:
            sys.path.insert(0, src_path)
        env_set = _remote_runner_env(runtime)
        for key in ("AGENT_MACHINERY_ROOT", "OMB_VM_CAPACITY", "OMB_PYTHON_BIN", "OMB_COMMON_BIN"):
            os.environ[key] = env_set[key]
        from omb_runner import deliver, repo_profile
        from omb_runner.config import RunnerConfig

        vm_config = RunnerConfig.from_env(state_dir=job / "state")
        timeout_sec = int(request.get("timeout_sec") or vm_config.default_gate_timeout_sec)
        cmd_env = {
            **deliver.sanitized_test_env_overrides(job / "state"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMB_DIFF_BASE": base_sha,
        }
        rows: list[dict] = []
        try:
            with deliver.candidate_test_checkout(src_checkout, after_sha) as checkout:
                for i, command in enumerate(request.get("commands") or ()):
                    logfile = logs / f"deliver-prepush-{attempt}-{i}.log"
                    rc, timed_out = deliver.run_candidate_test(
                        command, repo_root=str(checkout), log_path=logfile,
                        timeout_sec=timeout_sec, env_overrides=cmd_env,
                    )
                    rows.append({
                        "command": command,
                        "exit_code": rc,
                        "timed_out": bool(timed_out),
                        "log_path": str(logfile),
                    })
                ledger_policy = shlex.quote(str(request.get("missing_ledger") or "warn"))
                invariants, warnings, errors = repo_profile.run_invariant_rules(
                    rules=list(request.get("rules") or ()),
                    config=vm_config,
                    repo_root=str(checkout),
                    command_prefix=f"export OMB_DIFF_BASE={base_sha} OMB_MISSING_LEDGER={ledger_policy}; ",
                    log_path_fn=lambda i: logs / f"deliver-prepush-inv-{attempt}-{i}.log",
                    run_command_fn=deliver.run_candidate_test,
                    env_overrides=cmd_env,
                    include_log_path=True,
                    gate_name="repo_invariants",
                )
        finally:
            _git_cmd(objects, "worktree", "remove", "--force", str(src_checkout), check=False)
        artifacts: list[dict] = []
        total = 0
        for log_file in sorted(p for p in logs.iterdir() if p.is_file() and not p.is_symlink()):
            raw = _read_bounded_file(log_file, limit=MAX_ARTIFACT_BYTES)
            if raw is None:
                continue
            total += len(raw)
            if total > MAX_TOTAL_ARTIFACTS_BYTES:
                raise ValueError("prepush logs exceed transfer limit")
            artifacts.append({
                "rel_path": log_file.name,
                "sha256": _sha256_bytes(raw),
                "content_b64": base64.b64encode(raw).decode("ascii"),
            })
        return {
            "tests": rows,
            "invariants": invariants,
            "warnings": warnings,
            "errors": errors,
            "artifacts": artifacts,
        }


def _dispatch_remote_op(root: Path, request: dict) -> dict:
    op = request.get("op")
    if op == "observe_commits":
        return _remote_observe_commits(root, request)
    if op == "review_status":
        return _remote_review_status(root, request)
    if op == "merge_review":
        return _remote_merge_review(root, request)
    if op == "repair_exec":
        return _remote_repair_exec(root, request)
    if op == "prepush_check":
        return _remote_prepush_check(root, request)
    raise ValueError(f"unknown remote deliver op: {op}")


def _drain_child(pid: int, control: int, abort, *, linux_subreaper: bool) -> tuple[int | None, bool]:
    code, stopping = None, None
    last_seen = time.monotonic()
    children_file = Path("/proc/self/task") / str(os.getpid()) / "children"
    while True:
        try:
            child, status = os.waitpid(-1 if linux_subreaper else pid, os.WNOHANG)
        except ChildProcessError:
            return code, bool(stopping is not None or abort())
        if child:
            if child == pid:
                code = os.waitstatus_to_exitcode(status)
            if not linux_subreaper:
                return code, bool(stopping is not None or abort())
            continue
        if stopping is None:
            if abort() or code is not None or time.monotonic() - last_seen > 15:
                stopping = time.monotonic()
            elif select.select([control], [], [], 0.1)[0]:
                data = os.read(control, 128)
                if not data or data.strip(b"."):
                    stopping = time.monotonic()
                last_seen = time.monotonic()
        if stopping is not None:
            sig = signal.SIGTERM if time.monotonic() - stopping < 2 else signal.SIGKILL
            if linux_subreaper:
                for number in children_file.read_text(encoding="utf-8").split():
                    try:
                        os.kill(int(number), sig)
                    except ProcessLookupError:
                        pass
            else:
                try:
                    os.killpg(pid, sig)
                except ProcessLookupError:
                    pass
            time.sleep(0.05)


def supervised(root: Path, message: dict, control: int, ready) -> dict:
    """Execute one remote op with durable exit proof in `<root>/exits/<unit>.json`."""
    identity = message["identity"]
    unit = identity["unit"]
    if type(identity.get("generation")) is not int or not _UNIT_RE.fullmatch(str(unit)):
        raise ValueError("invalid review operation")
    receipts = root / "exits"
    receipts.mkdir(parents=True, mode=0o700, exist_ok=True)
    record = receipts / f"{unit}.json"
    if message.get("observe") is True:
        answer = json.loads(record.read_text(encoding="utf-8"))
        if (answer != {"identity": identity, "drained": True}
                or answer["drained"] is not True
                or type(answer["identity"]["generation"]) is not int):
            raise ValueError("worker exit is not confirmed")
        return answer
    request = message["request"]
    if identity.get("job") != job_digest(request):
        raise ValueError("job digest mismatch")
    linux_subreaper = (
        platform.system() == "Linux"
        and Path("/proc/self/task", str(os.getpid()), "children").is_file()
    )
    if not linux_subreaper and os.environ.get("OMB_ALLOW_NON_LINUX_SUPERVISOR_TEST") != "1":
        raise ValueError("need a matching Linux worker")
    if linux_subreaper:
        import ctypes
        if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise ValueError("cannot collect descendants")

    with record.open("x", encoding="utf-8") as f:
        json.dump({"identity": identity, "drained": False}, f)
    cancelled = False

    def stop(*_):
        nonlocal cancelled
        cancelled = True

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, stop)
    ready(identity)
    packet = None
    error_text = None
    if select.select([control], [], [], 30)[0] and os.read(control, 1) == b"+" and not cancelled:
        with tempfile.TemporaryFile() as stream, tempfile.TemporaryFile() as err_stream:
            pid = os.fork()
            if not pid:
                try:
                    os.setsid()
                    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
                        signal.signal(sig, signal.SIG_DFL)
                    with open(os.devnull, "rb") as empty:
                        os.dup2(empty.fileno(), 0)
                    stream.write(json.dumps(_dispatch_remote_op(root, request)).encode("utf-8"))
                    stream.flush()
                except BaseException as exc:
                    err_stream.write(str(exc)[:500].encode("utf-8", errors="replace"))
                    err_stream.flush()
                    os._exit(1)
                os._exit(0)
            code, interrupted = _drain_child(pid, control, lambda: cancelled, linux_subreaper=linux_subreaper)
            if not interrupted and code == 0:
                stream.seek(0)
                packet = json.load(stream)
            else:
                err_stream.seek(0)
                error_text = err_stream.read().decode("utf-8", errors="replace").strip() or None
    proof = {"identity": identity, "drained": True}
    with tempfile.NamedTemporaryFile(mode="w", dir=receipts, delete=False, encoding="utf-8") as f:
        json.dump(proof, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, record)
    out = {"proof": proof, "packet": packet}
    if error_text:
        out["error"] = error_text
    return out


def _remote_worker_main() -> None:
    os.umask(0o077)
    test_root = os.environ.get("OMB_VM_DELIVERY_TEST_ROOT")
    allow_test = os.environ.get("OMB_ALLOW_NON_LINUX_SUPERVISOR_TEST") == "1"
    root = Path(test_root) if (allow_test and test_root) else (Path.home() / _REMOTE_STATE_ROOT_NAME)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Strip caller GitHub/Git/Runner overrides while preserving VM auths & test-only marker.
    for key in list(os.environ):
        if key.startswith(("GH_", "GITHUB_", "GIT_", "OMB_")) or key in (
            "AGENT_MACHINERY_ROOT", "PYTHONPATH", "PYTHONHOME"
        ):
            if allow_test and key in ("OMB_ALLOW_NON_LINUX_SUPERVISOR_TEST", "OMB_VM_DELIVERY_TEST_ROOT"):
                continue
            del os.environ[key]
    os.environ["PATH"] = str(Path.home() / ".local/bin") + os.pathsep + os.environ.get("PATH", os.defpath)
    os.environ["OMB_VM_CAPACITY"] = "1" if platform.system() == "Linux" else "0"
    message = json.loads(sys.stdin.buffer.readline())
    if "identity" in message:
        res = supervised(root, message, sys.stdin.fileno(), lambda x: print(json.dumps(x), flush=True))
        print(json.dumps(res), flush=True)
    else:
        print(json.dumps(_dispatch_remote_op(root, message)), flush=True)


if __name__ == "__main__":
    _remote_worker_main()
