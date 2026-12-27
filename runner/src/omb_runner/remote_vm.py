"""Remote GCP VM controller, atomic state mirror, and smart MacBook dispatch for omb-runner."""
from __future__ import annotations

from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass
import fcntl
import getpass
import copy
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from typing import Any

from . import design_skills, integrations, path_remap, repo_profile, store
from .archive import extract_gzip_tar, receive_archive
from .atomic_write import write_json_atomic

DEFAULT_PROJECT = ""
DEFAULT_ZONE = "asia-northeast3-b"
DEFAULT_INSTANCE = "agent-runner-icn"
DEFAULT_USER = getpass.getuser()
DEFAULT_REMOTE_WORKSPACES_ROOT = f"/home/{DEFAULT_USER}/Developer"
DEFAULT_REMOTE_MACHINERY_ROOT = DEFAULT_REMOTE_WORKSPACES_ROOT + "/agent_machinery"
DEFAULT_REMOTE_WORKTREES_ROOT = f"/home/{DEFAULT_USER}/worktrees"

LOCAL_STATE_ROOT = Path.home() / ".local" / "state" / "omb-vm"
LOCAL_MIRROR_DIR = LOCAL_STATE_ROOT / "mirror"
LOCAL_MIRROR_DB = LOCAL_MIRROR_DIR / "runner.sqlite3"
LOCAL_INSTANCE_CACHE = LOCAL_STATE_ROOT / "instance.json"
LOCAL_PULL_LOCK = LOCAL_STATE_ROOT / "pull.lock"
LOCAL_CM_DIR = LOCAL_STATE_ROOT / "cm"
DEFAULT_REMOTE_CONFIG_PATH = Path.home() / ".config" / "omb-runner" / "remote.json"

LOCAL_MACHINERY_ROOT = Path(__file__).resolve().parents[3]
LOCAL_RUNNER_BIN = LOCAL_MACHINERY_ROOT / "runner" / "bin" / "omb-runner"
LOCAL_RUNNER_DB = LOCAL_MACHINERY_ROOT / "runner" / "state" / "runner.sqlite3"

_ROUTING_INPUT_FLAGS = frozenset({"--catalog", "--readiness", "--decision-file"})
_STAGED_FILE_FLAGS = _ROUTING_INPUT_FLAGS | {
    "--plan",
    "--verify-spec",
    "--acceptance-plan",
    "--acceptance-results",
    "--handoff",
    "--selector-results",
}

_LOCAL_ONLY_COMMANDS = frozenset({
    "doctor",
    "gc-runs",
    "gc-leases",
    "install-hook",
    "verify-push",
    "init",
    "check",
    "recover",
    "egm-search",
})

_RUN_ID_COMMANDS = frozenset({"status", "watch", "approve", "resume", "cancel", "revoke-spec-successors"})

# Single CLI option tokenizer (aligned with cli.py): flags below take a
# value, so a following token is that value -- never a flag or subcommand --
# even when it spells --repo/--vm/--local/watch/help/etc.
_VALUE_TAKING_FLAGS = frozenset({
    "--db", "--state-dir", "--plan", "--task-id", "--repo", "--run-id",
    "--work-item-id", "--catalog", "--readiness", "--selector-state",
    "--acceptance-plan", "--acceptance-results", "--handoff", "--selector-results",
    "--verify-role", "--verify-spec", "--test-cmd", "--copy-ignored-path",
    "--verify-egm-docs", "--egm-preset", "--gui-design-skill", "--gui-backend",
    "--gui-artifact-path", "--gui-build-cmd", "--gui-launch-cmd",
    "--review-base", "--candidate-sha", "--base", "--base-ref", "--goal",
    "--profile", "--note", "--reason", "--action", "--state", "--interval",
    "--older-than-days", "--stale-after-sec", "--sha", "--target-ref",
    "--preset", "--name", "--requirements", "--results", "--revision",
    "--document", "--line", "--term", "--path-prefix", "--limit",
    "--max-retries", "--decision-file", "--stage",
    # work-item subcommand options (work_items.py)
    "--id", "--project", "--title", "--acceptance", "--require-role",
    "--requested-by", "--expected-seq", "--kind", "--related-run-id", "--after",
})
_APPEND_FLAGS = frozenset({
    "--test-cmd", "--copy-ignored-path", "--gui-design-skill", "--verify-role",
    "--verify-egm-docs", "--document", "--term", "--path-prefix",
    "--acceptance", "--require-role",
})
_BOOLEAN_FLAGS = frozenset({
    "--help", "-h", "--vm", "--local", "--watch", "-w", "--active", "--once",
    "--history", "--json", "--verify-deep-code", "--verify-code-test",
    "--verify-gui-external", "--verify-gui-background", "--verify-gui-live",
    "--verify-gui-design", "--authorize-live-gui",
    "--live-selector", "--live-egm", "--allow-simulation-packet", "--dry-run",
    "--strict-unittest-log", "--require-clean-commit", "--preview-policy",
    "--due", "--authorize", "--run-now", "--allow-spec-successors", "--preview",
    "--live", "--external", "--with-checks", "--no-hook", "--force",
    "--gui-artifacts-only", "--no-keep-reports", "--quiet",
})
_KNOWN_FLAGS = _VALUE_TAKING_FLAGS | _BOOLEAN_FLAGS

# Shared path/command remapping owners (used by verifiers and GUI/test paths too).
_expand_local_path = path_remap.expand_local_path
_repo_path_aliases = path_remap.repo_path_aliases
_remap_path = path_remap.remap_path
_remap_command = path_remap.remap_command


def _tokenize_cli_args(args: list[str]) -> list[tuple[str | None, str | None, list[str]]]:
    """Tokenize argv into (flag, value, original_tokens) entries.

    Positional tokens (including option values' neighbors and everything
    after ``--``) get flag=None. Value-taking flags consume the next token
    as their value (or the ``--flag=value`` form), so option values can
    never be misclassified as real flags, subcommands, or ``watch``.
    """
    entries: list[tuple[str | None, str | None, list[str]]] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            entries.append((None, tok, [tok]))
            for rest in args[idx + 1:]:
                entries.append((None, rest, [rest]))
            break
        if tok.startswith("--") and len(tok) > 2:
            flag, equals, attached = tok.partition("=")
            if flag in _VALUE_TAKING_FLAGS:
                if equals:
                    entries.append((flag, attached, [tok]))
                    idx += 1
                elif idx + 1 < len(args):
                    # Always consume the next token as the value: a
                    # value-taking flag's argument is never reclassified
                    # as a flag/subcommand, even when it spells one.
                    # (Upload flags additionally reject flag-like values
                    # as missing in _upload_arguments, matching argparse.)
                    entries.append((flag, args[idx + 1], [tok, args[idx + 1]]))
                    idx += 2
                else:
                    entries.append((flag, None, [tok]))
                    idx += 1
            elif equals:
                entries.append((flag, attached, [tok]))
                idx += 1
            else:
                entries.append((flag, None, [tok]))
                idx += 1
            continue
        if tok.startswith("-") and len(tok) > 1 and tok != "-":
            entries.append((tok.split("=", 1)[0], None, [tok]))
            idx += 1
            continue
        entries.append((None, tok, [tok]))
        idx += 1
    return entries


def _cli_positionals(args: list[str]) -> list[str]:
    return [val for flag, val, _toks in _tokenize_cli_args(args) if flag is None and val is not None]


def _has_cli_flag(args: list[str], flag: str) -> bool:
    return any(entry_flag == flag for entry_flag, _v, _t in _tokenize_cli_args(args))


@dataclass(frozen=True)
class RemoteVmConfig:
    enabled: bool = False
    project: str = DEFAULT_PROJECT
    zone: str = DEFAULT_ZONE
    instance: str = DEFAULT_INSTANCE
    user: str = DEFAULT_USER
    ssh_key: Path = Path.home() / ".ssh" / "google_compute_engine"
    remote_machinery_root: str = DEFAULT_REMOTE_MACHINERY_ROOT
    remote_workspaces_root: str = DEFAULT_REMOTE_WORKSPACES_ROOT
    remote_worktrees_root: str = DEFAULT_REMOTE_WORKTREES_ROOT

    @property
    def target(self) -> list[str]:
        return [self.project, self.zone, self.instance, self.user, self.remote_state_dir]

    def require_target(self) -> None:
        if not self.enabled or not self.project:
            raise ValueError("VM disabled: set enabled=true and project in remote.json")
        if not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part)
                   for part in (self.user, self.project, self.zone, self.instance)):
            raise ValueError("invalid VM target")
        for path in (self.remote_workspaces_root, self.remote_worktrees_root, self.remote_machinery_root):
            if not re.fullmatch(r"/[A-Za-z0-9_./-]+", path) or ".." in Path(path).parts or len(Path(path).parts) < 3:
                raise ValueError("invalid remote directory")

    @property
    def remote_runner_bin(self) -> str:
        return f"{self.remote_machinery_root}/runner/bin/omb-runner"

    @property
    def remote_state_dir(self) -> str:
        return f"{self.remote_machinery_root}/runner/state"


def load_remote_config(config_path: Path | None = None) -> RemoteVmConfig:
    path = config_path or Path(os.environ.get("OMB_REMOTE_CONFIG") or DEFAULT_REMOTE_CONFIG_PATH)
    data: dict[str, Any] = {}
    if path.is_file() and not path.is_symlink():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}
    user = str(data.get("user") or DEFAULT_USER)
    workspaces = str(data.get("remote_workspaces_root") or f"/home/{user}/Developer")
    return RemoteVmConfig(
        enabled=data.get("enabled") is True,
        project=str(data.get("project") or DEFAULT_PROJECT),
        zone=str(data.get("zone") or DEFAULT_ZONE),
        instance=str(data.get("instance") or DEFAULT_INSTANCE),
        user=user,
        ssh_key=Path(str(data.get("ssh_key") or (Path.home() / ".ssh" / "google_compute_engine"))).expanduser(),
        remote_machinery_root=str(data.get("remote_machinery_root") or f"{workspaces}/agent_machinery"),
        remote_workspaces_root=workspaces,
        remote_worktrees_root=str(data.get("remote_worktrees_root") or f"/home/{user}/worktrees"),
    )


def _ensure_private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise ValueError("refusing symlink state directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _read_instance_cache(cache_path: Path = LOCAL_INSTANCE_CACHE) -> dict[str, Any]:
    if not cache_path.is_file() or cache_path.is_symlink():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_instance_cache(payload: dict[str, Any], cache_path: Path = LOCAL_INSTANCE_CACHE) -> None:
    _ensure_private_dir(cache_path.parent)
    write_json_atomic(cache_path, payload)


def _cache_payload(cfg: RemoteVmConfig, status: str, nat_ip: str = "", **extra: Any) -> dict[str, Any]:
    """Single cache-payload owner: always binds the full VM target."""
    return {"target": cfg.target, "status": status, "nat_ip": nat_ip,
            "checked_at": int(time.time()), **extra}


def _describe_instance(cfg: RemoteVmConfig, *, timeout: float = 8.0) -> dict[str, Any]:
    cfg.require_target()
    cmd = [
        "gcloud",
        "compute",
        "instances",
        "describe",
        cfg.instance,
        f"--project={cfg.project}",
        f"--zone={cfg.zone}",
        "--format=json(status,networkInterfaces[0].networkIP,networkInterfaces[0].accessConfigs[0].natIP,machineType)",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    now = int(time.time())
    if proc.returncode != 0:
        return {
            "status": "UNKNOWN",
            "nat_ip": "",
            "internal_ip": "",
            "checked_at": now,
            "error": (proc.stderr or proc.stdout).strip()[:240],
        }
    raw = json.loads(proc.stdout or "{}")
    nics = raw.get("networkInterfaces") or [{}]
    nic0 = nics[0] if isinstance(nics, list) and nics else {}
    access = nic0.get("accessConfigs") or [{}]
    nat_ip = (access[0].get("natIP") if isinstance(access, list) and access and isinstance(access[0], dict) else "") or ""
    internal_ip = nic0.get("networkIP") or ""
    info = _cache_payload(
        cfg, str(raw.get("status") or "UNKNOWN"), str(nat_ip),
        internal_ip=str(internal_ip),
        machine_type=Path(str(raw.get("machineType") or "")).name,
    )
    _write_instance_cache(info)
    return info


def _ssh_control_path(cfg: RemoteVmConfig, ip: str) -> str:
    """Per-target SSH control socket path (independent of ssh's %C host key hash)."""
    key_material = "\0".join([
        cfg.project, cfg.zone, cfg.instance, cfg.user,
        str(cfg.ssh_key), cfg.remote_machinery_root, ip,
    ]).encode("utf-8")
    socket_name = hashlib.sha256(key_material).hexdigest()[:32]
    return str(LOCAL_CM_DIR / socket_name)


def _ssh_base_args(cfg: RemoteVmConfig, ip: str, *, allocate_tty: bool = False, connect_timeout: int = 8) -> list[str]:
    cfg.require_target()
    ipaddress.IPv4Address(ip)
    _ensure_private_dir(LOCAL_CM_DIR)
    cm_path = _ssh_control_path(cfg, ip)
    args = [
        "ssh",
        "-i",
        str(cfg.ssh_key),
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"HostKeyAlias={cfg.instance}.{cfg.zone}.{cfg.project}",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={cm_path}",
        "-o",
        "ControlPersist=120",
    ]
    if allocate_tty:
        args.append("-t")
    args.append(f"{cfg.user}@{ip}")
    return args


def _ssh_exec(
    cfg: RemoteVmConfig,
    ip: str,
    remote_cmd: str,
    *,
    capture_output: bool = True,
    text: bool = True,
    stdin_data: bytes | str | None = None,
    timeout: float | None = None,
    allocate_tty: bool = False,
    connect_timeout: int = 8,
) -> subprocess.CompletedProcess:
    argv = _ssh_base_args(cfg, ip, allocate_tty=allocate_tty, connect_timeout=connect_timeout) + [remote_cmd]
    return subprocess.run(
        argv,
        input=stdin_data,
        capture_output=capture_output,
        text=text,
        timeout=timeout,
        check=False,
    )


def ensure_vm_running(cfg: RemoteVmConfig, *, wait_sec: int = 90) -> str:
    deadline = time.monotonic() + wait_sec
    ip = ""
    last_status = ""
    acted_status = ""
    while True:
        info = _describe_instance(cfg)
        status = str(info.get("status") or "UNKNOWN")
        if status == "UNKNOWN":
            raise RuntimeError("cannot determine VM state")
        ip = info.get("nat_ip") or ""
        if status != last_status:
            acted_status = ""
            last_status = status
        if status == "RUNNING" and ip:
            probe = _ssh_exec(cfg, ip, "true", timeout=8, connect_timeout=5)
            if probe.returncode == 0:
                return ip
        elif status in {"TERMINATED", "SUSPENDED"} and acted_status != status:
            # Also handles a VM that finishes STOPPING/SUSPENDING mid-wait:
            # it transitions to TERMINATED inside the loop and is started here.
            acted_status = status
            print(f"[omb-vm] Starting {cfg.instance} ({cfg.zone})...", file=sys.stderr, flush=True)
            subprocess.run(
                [
                    "gcloud",
                    "compute",
                    "instances",
                    "resume" if status == "SUSPENDED" else "start",
                    cfg.instance,
                    f"--project={cfg.project}",
                    f"--zone={cfg.zone}",
                    "--quiet",
                ],
                check=True,
            )
        # STOPPING/SUSPENDING/PROVISIONING etc.: wait for the transition.
        if time.monotonic() >= deadline:
            break
        time.sleep(3)
    raise RuntimeError(f"Timed out waiting for SSH on {cfg.instance} ({ip})")


_MIRROR_FILES = ("runner.sqlite3", "reports_index.json", "readiness.local.json")
_MIRROR_REQUIRED = _MIRROR_FILES[:2]


def _read_mirror_meta(cfg, mirror_dir):
    path = mirror_dir / "mirror_meta.json"
    try:
        if path.is_symlink():
            return {}
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(meta, dict) and meta.get("target") == cfg.target:
        return meta
    return {}


def _receive_mirror(cfg, ip, command, stream):
    argv = [*_ssh_base_args(cfg, ip, connect_timeout=3), command]
    receive_archive(argv, stream, timeout=10)


def pull_mirror(cfg: RemoteVmConfig, *, quiet: bool = False, cache_ttl_sec: int = 15,
                blocking: bool | None = None) -> int:
    """Non-waking atomic pull of VM runner.sqlite3, reports_index.json, readiness, and merge-gui.

    Lock waiting is decoupled from ``quiet`` output: ``blocking=True`` waits
    (bounded) for the pull lock even when quiet, so a final post-run refresh
    does not silently no-op behind the background mirror loop. When
    ``blocking`` is None it defaults to ``not quiet`` for compatibility.
    """
    cfg.require_target()
    _ensure_private_dir(LOCAL_STATE_ROOT)
    _ensure_private_dir(LOCAL_MIRROR_DIR)

    if blocking is None:
        blocking = not quiet
    lock_fd = os.open(LOCAL_PULL_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if blocking:
            deadline = time.monotonic() + 30.0
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("timed out waiting for mirror pull lock")
                    time.sleep(0.1)
        else:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0

        now = int(time.time())
        cached = _read_instance_cache()
        if cached.get("target") != cfg.target:
            cached = {}
        status = str(cached.get("status") or "")
        checked_at = int(cached.get("checked_at") or 0)
        ip = str(cached.get("nat_ip") or "")

        if status != "RUNNING" and (now - checked_at) < cache_ttl_sec and checked_at > 0:
            return 0
        if not ip or (now - checked_at) >= 30 or status != "RUNNING":
            info = _describe_instance(cfg, timeout=5.0)
            status = str(info.get("status") or "")
            ip = str(info.get("nat_ip") or "")
        if status != "RUNNING" or not ip:
            return 0

        remote_py = (
            "import json, shutil, sqlite3, sys, tarfile, tempfile\n"
            "from pathlib import Path\n"
            f"sdir = Path({cfg.remote_state_dir!r})\n"
            f"readiness = Path({cfg.remote_machinery_root + '/model-selector/.state/readiness.local.json'!r})\n"
            "db = sdir / 'runner.sqlite3'\n"
            "if not db.is_file() or db.is_symlink():\n"
            "    sys.exit(42)\n"
            "tmp = Path(tempfile.mkdtemp(prefix='omb-vm-export-'))\n"
            "try:\n"
            "    dst_db = tmp / 'runner.sqlite3'\n"
            "    src = sqlite3.connect(f'{db.as_uri()}?mode=ro', uri=True, timeout=2.0)\n"
            "    dst = sqlite3.connect(str(dst_db))\n"
            "    try:\n"
            "        src.backup(dst)\n"
            "        dst.execute('PRAGMA journal_mode=DELETE')\n"
            "    finally:\n"
            "        dst.close()\n"
            "        src.close()\n"
            "    rep_idx = {}\n"
            "    runs_dir = sdir / 'runs'\n"
            "    if runs_dir.is_dir():\n"
            "        for run_dir in runs_dir.iterdir():\n"
            "            rdir = run_dir / 'reports'\n"
            "            if rdir.is_dir():\n"
            "                names = sorted(p.name for p in rdir.iterdir() if p.is_file() and not p.is_symlink())\n"
            "                if names:\n"
            "                    rep_idx[run_dir.name] = names\n"
            "    (tmp / 'reports_index.json').write_text(json.dumps(rep_idx, ensure_ascii=False), encoding='utf-8')\n"
            "    if readiness.is_file() and not readiness.is_symlink():\n"
            "        shutil.copy2(readiness, tmp / 'readiness.local.json')\n"
            "    mg = sdir / 'merge-gui'\n"
            "    if mg.is_dir() and not mg.is_symlink():\n"
            "        shutil.copytree(mg, tmp / 'merge-gui', symlinks=True, "
            "ignore=lambda d, names: [n for n in names if (Path(d)/n).is_symlink()])\n"
            "    with tarfile.open(fileobj=sys.stdout.buffer, mode='w|gz') as tf:\n"
            "        for item in tmp.iterdir():\n"
            "            tf.add(item, arcname=item.name)\n"
            "finally:\n"
            "    shutil.rmtree(tmp, ignore_errors=True)\n"
        )
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=LOCAL_MIRROR_DIR) as folder:
            staging = Path(folder)
            try:
                with tempfile.TemporaryFile(dir=staging) as archive:
                    _receive_mirror(cfg, ip, _remote_admission_command(
                        cfg, f"python3 -B -c {shlex.quote(remote_py)}", touch_activity=False,
                    ), archive)
                    extract_gzip_tar(archive, staging, roots={*_MIRROR_FILES, "merge-gui"})
                if (not all((staging / name).is_file() for name in _MIRROR_REQUIRED)
                        or any((staging / name).is_dir() for name in _MIRROR_FILES)
                        or (staging / "merge-gui").is_file()):
                    raise ValueError("missing or invalid mirror snapshot files")
            except subprocess.CalledProcessError as exc:
                if exc.returncode == 42:
                    return 0
                if exc.returncode == 255:
                    _write_instance_cache(_cache_payload(cfg, "UNKNOWN", "", checked_at=0))
                if not quiet:
                    detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
                    print(f"[omb-vm] pull-mirror failed (rc={exc.returncode}): {detail}", file=sys.stderr)
                return 0 if quiet else 1
            except (OSError, ValueError, EOFError, RecursionError, tarfile.TarError, zlib.error,
                    subprocess.TimeoutExpired) as exc:
                if not quiet:
                    print(f"[omb-vm] invalid or incomplete mirror: {exc}", file=sys.stderr)
                return 0 if quiet else 1

            meta_path = LOCAL_MIRROR_DIR / "mirror_meta.json"
            meta_path.unlink(missing_ok=True)
            for fname in _MIRROR_FILES:
                source, dest = staging / fname, LOCAL_MIRROR_DIR / fname
                if source.is_file():
                    os.replace(source, dest)
                else:
                    dest.unlink(missing_ok=True)
            mg_src = staging / "merge-gui"
            mg_dst = LOCAL_MIRROR_DIR / "merge-gui"
            if mg_src.is_dir() or mg_dst.exists():
                old_mg = LOCAL_MIRROR_DIR / ".merge-gui-old"
                if old_mg.exists():
                    shutil.rmtree(old_mg, ignore_errors=True)
                if mg_dst.exists():
                    os.replace(mg_dst, old_mg)
                if mg_src.is_dir():
                    os.replace(mg_src, mg_dst)
                if old_mg.exists():
                    shutil.rmtree(old_mg, ignore_errors=True)
            meta = {"synced_at": int(time.time()), "snapshot_ns": time.time_ns(),
                    "target": cfg.target, "instance": cfg.instance, "nat_ip": ip}
            write_json_atomic(meta_path, meta)
        return 0
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def _run_id_in_sqlite(db_path: Path, run_id: str) -> bool:
    if not db_path.is_file() or db_path.is_symlink():
        return False
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.5)
        try:
            row = conn.execute("SELECT 1 FROM runs WHERE run_id = ? LIMIT 1", (run_id,)).fetchone()
            return row is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _open_mirror_snapshot(cfg, path, run_id):
    meta = _read_mirror_meta(cfg, path.parent)
    if not meta or not path.is_file() or path.is_symlink():
        return None
    conn = None
    pinned = False
    try:
        conn = store.connect_snapshot(path)
        pinned = (conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is not None
                  and _read_mirror_meta(cfg, path.parent) == meta)
        if pinned:
            return conn
    except sqlite3.Error:
        pass
    finally:
        if conn is not None and not pinned:
            conn.close()
    return None


def _extract_opt_value(args: list[str], opt: str) -> str | None:
    # argparse's single-value options keep the last occurrence.
    values = _extract_all_opt_values(args, opt)
    return values[-1] if values else None


def _extract_all_opt_values(args: list[str], opt: str) -> list[str]:
    return [val for flag, val, _toks in _tokenize_cli_args(args)
            if flag == opt and val is not None]


def _plan_requires_macos(plan_path: str | None, task_id: str | None) -> bool:
    if not plan_path:
        return False
    p = Path(plan_path).expanduser()
    if not p.is_file() or p.is_symlink():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list):
        return False
    for task in tasks:
        if not isinstance(task, dict):
            continue
        tid = str(task.get("task_id") or task.get("id") or "")
        if task_id and tid != task_id:
            continue
        paths = list(task.get("write_paths") or []) + list(task.get("verification") or [])
        for entry in paths:
            if _looks_macos_specific(str(entry)):
                return True
    return False


_MACOS_APP_RE = re.compile(r"(?:^|[\s/\"'=;|&()<>~$])(?:Applications|\.?[^\s/\"'=;|&()<>]*\.app)(?:/|$|[\s\"';|&]|\\)")
_MACOS_CMD_RE = re.compile(r"(?:\bswiftc\b|\bswift\s+(?:build|test)\b|\bxcodebuild\b)")


def _looks_macos_specific(text: str) -> bool:
    """Single macOS-only heuristic shared by plan/CLI/spec routing.

    Catches apps/macos paths, Swift/Xcode tooling, flow:test, and any
    .app bundle reference (bare, trailing slash, or interior path such
    as App.app/Contents/MacOS/...), plus /Applications and the
    unexpanded ~/Applications / $HOME/Applications spellings.
    """
    t = str(text)
    if "apps/macos" in t or "swiftc" in t or "flow:test" in t:
        return True
    if _MACOS_CMD_RE.search(t):
        return True
    if "~/Applications" in t or "$HOME/Applications" in t or "${HOME}/Applications" in t:
        return True
    if _MACOS_APP_RE.search(t) or ".app/" in t or t.rstrip().endswith(".app"):
        return True
    if "/Applications/" in t or t.rstrip("/").endswith("/Applications"):
        return True
    return False


def _looks_macos_artifact_path(text: str) -> bool:
    t = str(text).strip()
    if not t:
        return False
    expanded = Path(t).expanduser()
    parts = expanded.parts
    if any(part.endswith(".app") for part in parts):
        return True
    if any(part == "Applications" for part in parts):
        return True
    return _looks_macos_specific(t)


def _load_verify_spec_file(spec_path: str) -> list[dict]:
    """Load, structurally validate, and normalizer-check a --verify-spec file (pre-start)."""
    p = Path(spec_path).expanduser()
    if p.is_symlink():
        raise ValueError("refusing symlink staged input")
    if not p.is_file():
        raise FileNotFoundError(f"verify-spec not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid verify-spec JSON: {p}") from exc
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("verify-spec must be a JSON list of objects")
    from .verifiers.specs import normalize_verification_specs
    try:
        normalize_verification_specs(raw_specs=copy.deepcopy(data))
    except Exception as exc:
        raise ValueError(f"invalid verify-spec: {exc}") from exc
    return data


def _is_external_local_ref(value: str, repo: Path | None) -> bool:
    """True for refs that do not resolve inside the synced repository."""
    v = str(value).strip()
    if not v:
        return False
    expanded = _expand_local_path(v)
    if repo is None:
        return expanded.is_absolute()
    repo_resolved = Path(repo).expanduser().resolve()
    target = expanded.resolve() if expanded.is_absolute() else (repo_resolved / expanded).resolve()
    try:
        return not target.is_relative_to(repo_resolved)
    except ValueError:
        return True


def _verify_spec_blocker(specs: list[dict], *, repo: Path | None = None) -> str | None:
    for spec in specs:
        strategy = str(spec.get("strategy") or "standard")
        if strategy in ("gui-live", "gui-external"):
            return f"verify-spec strategy {strategy} requires a local GUI host"
        if spec.get("copy_ignored_paths"):
            return "verify-spec copy_ignored_paths cannot be satisfied on the VM (ignored files are not synced)"
        artifact = spec.get("artifact_path")
        if isinstance(artifact, str) and _looks_macos_artifact_path(artifact):
            return "verify-spec macOS artifact_path requires a local host"
        for key in ("build_cmd", "launch_cmd"):
            val = spec.get(key)
            if isinstance(val, str) and _looks_macos_specific(val):
                return f"verify-spec macOS {key} requires a local host"
        for key in ("test_commands", "target_files", "test_paths"):
            vals = spec.get(key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and _looks_macos_specific(item):
                        return f"verify-spec macOS {key} entry requires a local host"
        for key in ("acceptance_plan_path",):
            val = spec.get(key)
            if isinstance(val, str) and _is_external_local_ref(val, repo):
                return f"verify-spec {key} outside the synced repo requires local execution"
        skills = spec.get("design_skills")
        if isinstance(skills, list):
            reason = _design_skills_blocker(skills, repo, label="verify-spec")
            if reason:
                return reason
    return None


def _design_skills_blocker(skills: list, repo: Path | None, *, label: str) -> str | None:
    if not skills:
        return None
    if repo is None:
        return f"{label} design_skills require --repo to sync skill files"
    repo_resolved = Path(repo).expanduser().resolve()
    try:
        canonical_root = repo_profile.resolve_canonical_repo_root(repo_resolved)
    except Exception:
        canonical_root = repo_resolved
    for item in skills:
        if not isinstance(item, str):
            return f"{label} design_skills must be strings"
        ref = item.strip()
        if not ref:
            return f"{label} design_skills entries must be non-empty"
        candidate, _ = design_skills.resolve_design_skill_candidate(repo_resolved, canonical_root, ref)
        if ref.endswith(".md"):
            if _is_external_local_ref(ref, repo_resolved):
                return f"{label} design_skills outside the synced repo requires local execution"
            continue
        if candidate is None:
            return f"{label} design_skill_not_found:{ref}"
        try:
            rel = candidate.relative_to(repo_resolved)
        except ValueError:
            return f"{label} design_skills outside the synced repo requires local execution"
        if not rel.parts[:2] == (".agents", "skills"):
            return f"{label} design_skills outside the synced repo requires local execution"
    return None


def _subcmd_and_stage(entries) -> tuple[str, str, str | None, str | None]:
    """Return (subcmd, effective_stage, candidate_sha, explicit_base)."""
    positionals: list[str] = []
    for flag, val, _toks in entries:
        if flag is None and val is not None:
            if val == "--":
                break
            positionals.append(val)
    subcmd = positionals[0] if positionals else ""
    stage_vals = [v for f, v, _t in entries if f == "--stage" and v]
    effective_stage = stage_vals[-1] if stage_vals else ("pr" if subcmd == "review" else "slice")
    cand_vals = [v for f, v, _t in entries if f == "--candidate-sha" and v]
    candidate_sha = cand_vals[-1].strip() if cand_vals else None
    base_flag = "--base" if subcmd == "review" else "--review-base"
    base_vals = [v for f, v, _t in entries if f == base_flag and v]
    explicit_base = base_vals[-1].strip() if base_vals else None
    return subcmd, effective_stage, candidate_sha, explicit_base


def _repo_profile_config():
    from . import config as runner_config
    return runner_config.RunnerConfig.from_env()


def _repo_profile_data(repo: Path | None, *, config=None) -> dict | None:
    """Load the effective profile through the Runner's single profile loader."""
    if repo is None:
        return None
    return repo_profile.load_repo_profile(
        config or _repo_profile_config(), Path(repo).expanduser().resolve(),
    )


def _effective_repo_profile(entries, repo: Path | None) -> tuple[dict | None, str | None]:
    """Load the policy profile state_machine will actually enforce for argv."""
    if repo is None:
        return None, None
    subcmd, effective_stage, candidate_sha, explicit_base = _subcmd_and_stage(entries)
    repo_resolved = Path(repo).expanduser().resolve()
    if subcmd == "review" and candidate_sha is not None and effective_stage == "merge":
        if not explicit_base or not _SHA_RE.fullmatch(explicit_base):
            return None, "merge review requires a full SHA --base"
        try:
            from . import merge_gui
            cfg = _repo_profile_config()
            policy_commit = merge_gui.policy_commit(cfg, repo_resolved, explicit_base)
            return repo_profile.load_merge_policy_profile(repo_resolved, policy_commit), None
        except Exception as exc:
            return None, f"invalid merge base policy: {exc}"
    try:
        return _repo_profile_data(repo_resolved), None
    except Exception as exc:
        return None, f"invalid repo profile: {exc}"


def _effective_changed_paths(
    entries,
    repo: Path | None,
    subcmd: str,
    effective_stage: str,
    candidate_sha: str | None,
    explicit_base: str | None,
    profile: dict | None,
) -> list[str] | None:
    """Best-effort changed paths matching state_machine; None means unknown (check all stage rules)."""
    if repo is None:
        return None
    repo_resolved = Path(repo).expanduser().resolve()
    try:
        if subcmd == "review" and candidate_sha and effective_stage == "merge" and explicit_base:
            if _SHA_RE.fullmatch(explicit_base) and _SHA_RE.fullmatch(candidate_sha):
                from .verifiers.common import collect_changed_paths
                return collect_changed_paths(repo_resolved, explicit_base, candidate_sha, merge=True)
            return None
        if subcmd == "review" and not candidate_sha and effective_stage == "pr":
            base_ref = explicit_base or ((profile or {}).get("branch_base_ref") or None)
            if not base_ref or not repo_resolved.is_dir():
                return None
            base_sha = repo_profile.resolve_merge_base(repo_resolved, base_ref, "HEAD")
            if not base_sha:
                return None
            from .verifiers.common import collect_changed_paths
            paths = collect_changed_paths(repo_resolved, base_sha)
            proc = subprocess.run(
                ["git", "--no-optional-locks", "-c", "core.quotePath=false",
                 "-C", str(repo_resolved), "status", "--porcelain=v1", "-z",
                 "--untracked-files=all"],
                capture_output=True, env=repo_profile.clean_git_env(), timeout=30, check=False,
            )
            if proc.returncode != 0:
                return None
            tokens = proc.stdout.split(b"\0")
            idx = 0
            while idx < len(tokens):
                entry = tokens[idx]
                if len(entry) >= 4:
                    xy = entry[:2]
                    paths.append(os.fsdecode(entry[3:]))
                    if (b"R" in xy or b"C" in xy) and idx + 1 < len(tokens):
                        paths.append(os.fsdecode(tokens[idx + 1]))
                        idx += 2
                        continue
                idx += 1
            return sorted(set(p for p in paths if p))
        if subcmd == "start" and effective_stage == "slice":
            plan_vals = [v for f, v, _t in entries if f == "--plan" and v]
            tid_vals = [v for f, v, _t in entries if f == "--task-id" and v]
            if plan_vals and tid_vals:
                p = Path(plan_vals[-1]).expanduser()
                if p.is_file() and not p.is_symlink():
                    data = json.loads(p.read_text(encoding="utf-8"))
                    for task in data.get("tasks", []) if isinstance(data, dict) else []:
                        if isinstance(task, dict) and str(task.get("task_id") or "") == tid_vals[-1]:
                            from pathlib import PurePosixPath
                            return [PurePosixPath(wp).as_posix() for wp in task.get("write_paths", []) if isinstance(wp, str)]
            return None
    except Exception:
        return None
    return None


def _policy_blocker(
    policy: object,
    *,
    stage: str | None = None,
    changed_paths: list[str] | None = None,
    repo: Path | None = None,
) -> str | None:
    """Screen a verification_policy for VM-unsatisfiable declarations in the effective stage."""
    if not isinstance(policy, dict):
        return None
    stages = policy.get("stages")
    if not isinstance(stages, dict):
        return None
    selected_stages = [stage] if stage else list(stages.keys())
    for st in selected_stages:
        actions = stages.get(st)
        if not isinstance(actions, dict):
            continue
        if st in ("slice", "pr", "merge"):
            try:
                from . import verification_policy
                plan = verification_policy.build_plan(
                    policy, stage=st, changed_paths=changed_paths,
                )
            except Exception as exc:
                return f"invalid verification_policy: {exc}"
            cmds = list(plan.get("test_commands") or [])
            if st == "merge" and changed_paths is None:
                cmds.extend(actions.get("documentation_test_commands") or [])
            for cmd in cmds:
                if isinstance(cmd, str) and _looks_macos_specific(cmd):
                    return "verification_policy macOS test_commands requires a local host"
            spec_reason = _verify_spec_blocker(list(plan.get("verification_specs") or []), repo=repo)
            if spec_reason:
                return spec_reason.replace("verify-spec", "verification_policy", 1)
            continue
    return None


def _repo_profile_blocker(
    repo: Path | None,
    *,
    profile: dict | None = None,
    stage: str | None = None,
    changed_paths: list[str] | None = None,
) -> str | None:
    if profile is None:
        try:
            profile = _repo_profile_data(repo)
        except ValueError as exc:
            return f"invalid repo profile: {exc}"
    if not profile:
        return None
    reason = _policy_blocker(profile.get("verification_policy"), stage=stage,
                             changed_paths=changed_paths, repo=repo)
    if reason:
        return reason
    gui_test = profile.get("gui_test") or {}
    if isinstance(gui_test, dict):
        artifact = gui_test.get("artifact_path")
        if isinstance(artifact, str) and _looks_macos_artifact_path(artifact):
            return "repo-profile gui_test macOS artifact_path requires a local host"
        for key in ("build_cmd", "launch_cmd"):
            val = gui_test.get(key)
            if isinstance(val, str) and _looks_macos_specific(val):
                return f"repo-profile gui_test macOS {key} requires a local host"
        acc = gui_test.get("acceptance_plan_path")
        if isinstance(acc, str) and _is_external_local_ref(acc, repo):
            return "repo-profile gui_test acceptance_plan_path outside the synced repo requires local execution"
        skills = gui_test.get("design_skills")
        if isinstance(skills, list):
            reason = _design_skills_blocker(skills, repo, label="repo-profile gui_test")
            if reason:
                return reason
    return None


_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _resolve_ref_sha(repo: Path, ref: str) -> str | None:
    ref = str(ref).strip()
    if not ref or ref.startswith("-") or any(c.isspace() or ord(c) < 32 for c in ref):
        return None
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), "rev-parse",
             "--verify", f"{ref}^{{commit}}"],
            capture_output=True, text=True, timeout=10, check=False,
            env=repo_profile.clean_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and _SHA_RE.fullmatch(sha) else None


def _effective_profile_base_ref(entries, repo: Path | None) -> tuple[str | None, str | None]:
    """Return (flag_to_inject, ref_name) when profile branch_base_ref is actually used."""
    subcmd, effective_stage, _candidate_sha, explicit_base = _subcmd_and_stage(entries)
    if explicit_base:
        return None, None
    if subcmd == "review":
        target_flag = "--base"
    elif subcmd == "start" and effective_stage == "pr":
        target_flag = "--review-base"
    else:
        return None, None
    profile, _err = _effective_repo_profile(entries, repo)
    bref = (profile or {}).get("branch_base_ref") if isinstance(profile, dict) else None
    if isinstance(bref, str) and bref.strip():
        return target_flag, bref.strip()
    return None, None


def _collect_base_refs(entries, repo: Path | None) -> list[str]:
    """Every base ref the VM run will actually resolve: effective CLI/profile base and verify-spec."""
    refs: list[str] = []

    def add(ref: object) -> None:
        if isinstance(ref, str) and ref.strip() and ref.strip() not in refs:
            refs.append(ref.strip())

    subcmd, effective_stage, _candidate_sha, explicit_base = _subcmd_and_stage(entries)
    profile: dict | None = None
    if repo is not None:
        profile, profile_err = _effective_repo_profile(entries, repo)
        if profile_err:
            raise ValueError(profile_err)
    profile_ref = (profile or {}).get("branch_base_ref") if isinstance(profile, dict) else None
    if explicit_base:
        add(explicit_base)
    elif subcmd == "review" or (subcmd == "start" and effective_stage == "pr"):
        add(profile_ref)
    # Protected-spec gating compares the profile branch_base_ref separately
    # even when an explicit --base/--review-base was supplied.
    if isinstance(profile, dict) and profile.get("protected_spec_paths"):
        add(profile_ref)
    spec_vals = [v for f, v, _t in entries if f == "--verify-spec" and v]
    if spec_vals:
        try:
            for spec in _load_verify_spec_file(spec_vals[-1]):
                add(spec.get("review_base"))
        except (ValueError, OSError):
            pass  # invalid spec is reported by the screening path
    return refs


def _base_ref_sha_map(entries, repo: Path | None) -> dict[str, str]:
    """Map each collected base ref to its local commit SHA (pre-start)."""
    if repo is None:
        if _collect_base_refs(entries, None):
            raise ValueError("base ref on the VM requires --repo to sync the base commit; use --local")
        return {}
    repo_resolved = Path(repo).expanduser().resolve()
    result: dict[str, str] = {}
    for ref in _collect_base_refs(entries, repo_resolved):
        sha = _resolve_ref_sha(repo_resolved, ref)
        if sha is None:
            raise ValueError(f"cannot resolve base ref locally for VM sync: {ref}")
        result[ref] = sha
    return result


def _effective_repo_value(entries, repo_raw: str | None) -> str | None:
    """Effective --repo for state_machine: explicit value or start plan project_root."""
    if isinstance(repo_raw, str) and repo_raw.strip():
        return repo_raw.strip()
    subcmd, _stage, _candidate, _base = _subcmd_and_stage(entries)
    if subcmd != "start":
        return None
    plan_vals = [v for f, v, _t in entries if f == "--plan" and v]
    if not plan_vals:
        return None
    plan = Path(plan_vals[-1]).expanduser()
    if plan.is_symlink() or not plan.is_file():
        return None
    try:
        data = json.loads(plan.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    root = data.get("project_root") if isinstance(data, dict) else None
    if isinstance(root, str) and root.strip():
        return root.strip()
    return None


def _dispatch_blocker_reason(argv: list[str]) -> str | None:
    """Single VM-screening owner: returns why argv must not go to the VM.

    Shared by decide_dispatch (route local) and _validate_local_inputs
    (fail before billing the VM). Invalid --verify-spec/--plan JSON and
    VM-unsatisfiable copy_ignored_paths / GUI / submodule-adjacent
    declarations are all screened here before any VM start.
    """
    entries = _tokenize_cli_args(argv)
    flags = [f for f, _v, _t in entries if f]
    if "--verify-gui-live" in flags:
        return "--verify-gui-live requires a local GUI host"
    if "--verify-gui-external" in flags:
        return "--verify-gui-external requires a local GUI host"
    vals: dict[str, list[str]] = {}
    for flag, val, _t in entries:
        if flag and val is not None:
            vals.setdefault(flag, []).append(val)
    if vals.get("--copy-ignored-path"):
        return "--copy-ignored-path cannot be satisfied on the VM (ignored files are not synced)"
    artifact = vals.get("--gui-artifact-path", [None])[-1]
    if artifact and _looks_macos_artifact_path(artifact):
        return "macOS --gui-artifact-path requires a local host"
    for flag in ("--gui-build-cmd", "--gui-launch-cmd"):
        val = vals.get(flag, [None])[-1]
        if val and _looks_macos_specific(val):
            return f"macOS {flag} requires a local host"
    for val in vals.get("--test-cmd", []):
        if _looks_macos_specific(val):
            return "macOS --test-cmd requires a local host"
    repo_raw = _effective_repo_value(entries, vals.get("--repo", [None])[-1])
    repo = Path(repo_raw).expanduser().resolve() if repo_raw else None
    if repo is not None and repo.is_dir() and _repo_has_submodules(repo):
        return "repository has Git submodules"
    if vals.get("--gui-design-skill"):
        reason = _design_skills_blocker(vals["--gui-design-skill"], repo, label="--gui-design-skill")
        if reason:
            return reason
    if vals.get("--verify-spec"):
        try:
            specs = _load_verify_spec_file(vals["--verify-spec"][-1])
        except (ValueError, OSError) as exc:
            return f"invalid --verify-spec: {exc}"
        reason = _verify_spec_blocker(specs, repo=repo)
        if reason:
            return reason
    if repo_raw:
        subcmd, effective_stage, candidate_sha, explicit_base = _subcmd_and_stage(entries)
        profile, profile_err = _effective_repo_profile(entries, repo)
        if profile_err:
            return profile_err
        changed_paths = _effective_changed_paths(
            entries, repo, subcmd, effective_stage, candidate_sha, explicit_base, profile,
        )
        reason = _repo_profile_blocker(
            repo, profile=profile, stage=effective_stage, changed_paths=changed_paths,
        )
        if reason:
            return reason
    task_id = vals.get("--task-id", [None])[-1]
    if _plan_requires_macos(vals.get("--plan", [None])[-1], task_id):
        return "plan requires macOS"
    return None


_ORIGIN_RE = re.compile(r"(?:https://|ssh://git@|git@)[A-Za-z0-9.-]+[/:][A-Za-z0-9._/-]+")


def _valid_git_origin(origin: str | None) -> bool:
    """Strict credential-free HTTPS/Git-SSH origin (single owner)."""
    return bool(origin) and re.fullmatch(_ORIGIN_RE, origin.strip()) is not None


def _repo_has_git_remote(repo_path: str | None) -> bool:
    if not repo_path:
        return False
    p = Path(repo_path).expanduser()
    if not p.is_dir():
        return False
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(p), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=repo_profile.clean_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and _valid_git_origin(proc.stdout.strip())


def decide_dispatch(
    argv: list[str],
    *,
    remote_cfg: RemoteVmConfig | None = None,
    local_db: Path = LOCAL_RUNNER_DB,
    mirror_db: Path = LOCAL_MIRROR_DB,
    env: dict[str, str] | None = None,
    repo_has_remote_fn=None,
    pin_mirror=None,
) -> tuple[str, list[str]]:
    """Return (target, cleaned_argv) where target is 'local', 'vm', or 'mirror_local'."""
    cfg = remote_cfg or load_remote_config()
    environ = env if env is not None else os.environ
    repo_remote_check = repo_has_remote_fn or _repo_has_git_remote

    forced: str | None = None
    cleaned: list[str] = []
    for flag, _val, toks in _tokenize_cli_args(argv):
        if flag == "--vm":
            forced = "vm"
            continue
        if flag == "--local":
            forced = "local"
            continue
        cleaned.extend(toks)

    if forced is not None:
        return forced, cleaned
    env_target = (environ.get("OMB_EXEC_TARGET") or "auto").strip().lower()
    if env_target == "local":
        return "local", cleaned
    if env_target == "vm":
        return "vm", cleaned
    if not cfg.enabled:
        return "local", cleaned

    if not cleaned or _has_cli_flag(cleaned, "-h") or _has_cli_flag(cleaned, "--help"):
        return "local", cleaned
    if environ.get("OMB_RUNNER_DB") or environ.get("OMB_RUNNER_STATE_DIR"):
        return "local", cleaned
    cleaned_flags = {f for f, _v, _t in _tokenize_cli_args(cleaned) if f}
    if cleaned_flags & {"--db", "--state-dir", "--selector-state"}:
        return "local", cleaned

    positionals = _cli_positionals(cleaned)
    subcmd = positionals[0] if positionals else ""
    if subcmd in _LOCAL_ONLY_COMMANDS:
        return "local", cleaned

    if subcmd in _RUN_ID_COMMANDS:
        run_id = _extract_opt_value(cleaned, "--run-id")
        if run_id:
            if _run_id_in_sqlite(local_db, run_id):
                return "local", cleaned
            snapshot = _open_mirror_snapshot(cfg, mirror_db, run_id)
            if snapshot is not None:
                with closing(snapshot) if pin_mirror is None else nullcontext(snapshot):
                    if pin_mirror is not None:
                        pin_mirror(snapshot)
                    if subcmd == "status":
                        return "mirror_local", ["--db", str(mirror_db), *cleaned]
                    return "vm", cleaned
        return "local", cleaned

    if subcmd in ("start", "review"):
        if _dispatch_blocker_reason(cleaned) is not None:
            return "local", cleaned
        entries = _tokenize_cli_args(cleaned)
        repo = _effective_repo_value(entries, _extract_opt_value(cleaned, "--repo"))
        if not repo_remote_check(repo):
            return "local", cleaned
        return "vm", cleaned

    return "local", cleaned


_ADMISSION_GUARD_SCRIPT = (
    "import fcntl, os, signal, stat, subprocess, sys\n"
    "mode, lock, activity = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "locks_dir = os.path.dirname(lock)\n"
    "if os.path.islink(locks_dir):\n"
    "    sys.stderr.write('refusing symlink locks directory\\n'); sys.exit(1)\n"
    "os.makedirs(locks_dir, mode=0o700, exist_ok=True)\n"
    "if os.path.islink(locks_dir):\n"
    "    sys.stderr.write('refusing symlink locks directory\\n'); sys.exit(1)\n"
    "fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)\n"
    "fcntl.flock(fd, fcntl.LOCK_SH)\n"
    "marker = os.read(fd, 64)\n"
    "if marker:\n"
    "    boot = '/proc/sys/kernel/random/boot_id'\n"
    "    if os.path.exists(boot) and open(boot, 'rb').read() == marker:\n"
    "        sys.stderr.write('vm_shutdown_pending\\n'); sys.exit(75)\n"
    "def _touch():\n"
    "    if not activity:\n"
    "        return\n"
    "    try:\n"
    "        afd = os.open(activity, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)\n"
    "        try:\n"
    "            if stat.S_ISREG(os.fstat(afd).st_mode):\n"
    "                os.utime(afd, None)\n"
    "        finally:\n"
    "            os.close(afd)\n"
    "    except OSError:\n"
    "        pass\n"
    "_touch()\n"
    "cmd = ['/bin/sh', '-ec', sys.argv[4]] if mode == 'sh' else ['rsync', *sys.argv[4:]]\n"
    "try:\n"
    "    rc = subprocess.run(cmd).returncode\n"
    "finally:\n"
    "    _touch()\n"
    "if rc < 0:\n"
    "    signal.signal(-rc, signal.SIG_DFL)\n"
    "    os.kill(os.getpid(), -rc)\n"
    "sys.exit(rc)\n"
)


def _remote_admission_command(cfg, body: str, *, touch_activity: bool = True) -> str:
    """Wrap a remote body in the VM admission fence (single owner).

    Holds LOCK_SH on <state_dir>/locks/admission.lock for the body's
    lifetime -- the same lock vm-idle-autostop must take exclusively
    before writing its boot_id shutdown marker and powering off --,
    refuses to start when that marker names this boot, and (for real
    transfers) refreshes the transfer.activity mtime before and after
    the body runs. Every non-interactive transfer (repo sync, staged
    uploads, machinery rsync transfers, mirror export, omb-vm ssh
    commands) goes through this script, so a transfer can neither race
    a poweroff nor proceed into a VM already fenced for shutdown.
    Read-only mirror polls pass touch_activity=False: they still hold
    the shared lock during the export but do not extend the idle timer.
    The body inherits stdin/stdout.
    """
    locks = f"{cfg.remote_state_dir}/locks"
    activity_arg = (shlex.quote(locks + '/transfer.activity')
                    if touch_activity else "''")
    return (
        f"umask 077; if [ -L {shlex.quote(locks)} ]; then exit 1; fi; "
        f"mkdir -m 700 -p {shlex.quote(locks)}; "
        f"if [ -L {shlex.quote(locks)} ]; then exit 1; fi; "
        f"python3 -I -B -c {shlex.quote(_ADMISSION_GUARD_SCRIPT)} "
        f"sh {shlex.quote(locks + '/admission.lock')} "
        f"{activity_arg} {shlex.quote(body)}"
    )


def _remote_rsync_guard_script(cfg) -> bytes:
    """Remote --rsync-path wrapper invoking the shared _ADMISSION_GUARD_SCRIPT."""
    locks = f"{cfg.remote_state_dir}/locks"
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        f"exec python3 -I -B -c {shlex.quote(_ADMISSION_GUARD_SCRIPT)} "
        f"rsync {shlex.quote(locks + '/admission.lock')} "
        f"{shlex.quote(locks + '/transfer.activity')} \"$@\"\n"
    ).encode("utf-8")


def _remote_checked(cfg, ip, command, data=None, timeout=120):
    result = _ssh_exec(cfg, ip, _remote_admission_command(cfg, command),
                       stdin_data=data, text=False, timeout=timeout)
    result.check_returncode()
    stdout = result.stdout
    if isinstance(stdout, bytes):
        return stdout.decode("utf-8").strip()
    return str(stdout or "").strip()


def _validate_untracked_paths(root: Path, paths: bytes) -> None:
    """Reject sensitive/symlink untracked inputs without building an archive."""
    for raw in paths.split(b"\0"):
        if not raw:
            continue
        rel = Path(os.fsdecode(raw))
        path = root / rel
        if (path.resolve() != path or not path.is_relative_to(root) or not path.is_file()
                or rel.name.startswith(".env") or rel.suffix in {".pem", ".key", ".sqlite3", ".db"}
                or rel.name in {"auth.json", "credentials.json", "id_rsa", "id_ed25519"}):
            raise ValueError("unsupported or sensitive untracked input; use --local")


def _untracked_archive(root: Path, paths: bytes) -> bytes:
    """Only Git-visible regular files; never traverse ignored directories or symlinks."""
    _validate_untracked_paths(root, paths)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for raw in paths.split(b"\0"):
            if not raw:
                continue
            rel = Path(os.fsdecode(raw))
            archive.add(root / rel, arcname=str(rel), recursive=False)
    return buf.getvalue()


def _local_git(local_dir: Path, *args, env=None):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(local_dir), *args],
        timeout=120, env=env or repo_profile.clean_git_env())


def _repo_has_submodules(local_dir: Path) -> bool:
    """True when the repository tracks any Git submodule (mode 160000)."""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(local_dir), "ls-files", "--stage", "-z"],
            capture_output=True, timeout=120, check=False, env=repo_profile.clean_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and any(entry.startswith(b"160000 ") for entry in proc.stdout.split(b"\0"))


def _validate_local_repo(local_repo_path: str) -> tuple[Path, str, str, bytes]:
    """Single local-repo validation owner shared by pre-start and sync.

    Returns (root, HEAD, origin, untracked NUL-list). Validates repository
    root, credential-free origin, HEAD, and untracked-input sensitivity --
    but never builds/compresses the untracked archive (sync builds it once).
    """
    local_dir = Path(local_repo_path).expanduser().resolve()
    if not local_dir.is_dir():
        raise FileNotFoundError(f"Repository path not found: {local_dir}")
    if Path(os.fsdecode(_local_git(local_dir, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve() != local_dir:
        raise ValueError("sync requires the repository root")
    origin = _local_git(local_dir, "remote", "get-url", "origin").decode().strip()
    if not _valid_git_origin(origin):
        raise ValueError("expected a credential-free HTTPS or Git SSH origin")
    head = _local_git(local_dir, "rev-parse", "--verify", "HEAD").decode().strip()
    # Git submodules (160000 gitlinks) cannot be reproduced by the detached
    # worktree sync: clean ones vanish silently, dirty ones break patch
    # application on the VM. Fail closed before billing, like other inputs.
    if _repo_has_submodules(local_dir):
        raise ValueError("repository has Git submodules; use --local")
    others = _local_git(local_dir, "ls-files", "--others", "--exclude-standard", "-z")
    if others:
        _validate_untracked_paths(local_dir, others)
    return local_dir, head, origin, others


_LOCK_SCRIPT = (
    "import fcntl, os, signal, subprocess, sys\n"
    "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "rc = subprocess.run(['/bin/sh', '-ec', sys.argv[2]]).returncode\n"
    "if rc < 0:\n"
    "    signal.signal(-rc, signal.SIG_DFL)\n"
    "    os.kill(os.getpid(), -rc)\n"
    "sys.exit(rc)\n"
)


def _remote_locked_command(base: str, lock_path: str, body: str) -> str:
    """Run `body` under an exclusive fcntl.flock via portable Python.

    Never shells out to the util-linux `flock(1)` binary: the command runs
    not only on the Linux VM but also in offline tests on the local host
    (stock macOS ships no flock CLI), so python3 + fcntl is the portable
    owner. The lock is held by the Python parent for the body's lifetime
    and stdin (e.g. a bundle payload) is inherited by the inner shell.
    """
    return (
        f"set -eu; umask 077; mkdir -p {base}; "
        f"python3 -I -B -c {shlex.quote(_LOCK_SCRIPT)} "
        f"{shlex.quote(lock_path)} {shlex.quote(body)}"
    )


def sync_repo_to_vm(cfg: RemoteVmConfig, ip: str, local_repo_path: str,
                    preserve_refs=()) -> str:
    """Create an isolated detached checkout, including deletions and the separate index.

    ``preserve_refs`` are base refs (or resolved SHAs) the VM run may
    resolve -- CLI --base/--review-base, per-spec review_base, and the
    repo-profile branch_base_ref. Their commits are bundled into the
    mirror even when absent from origin, so the VM resolves exactly
    the local commits instead of a stale mirror head or a drifted
    origin/<branch>.
    """
    cfg.require_target()
    local_dir, head, origin, others = _validate_local_repo(local_repo_path)
    preserve_shas: list[str] = []
    for ref in preserve_refs:
        sha = _resolve_ref_sha(local_dir, str(ref))
        if sha is None:
            raise ValueError(f"cannot resolve base ref locally for VM sync: {ref}")
        if sha not in preserve_shas and sha != head:
            preserve_shas.append(sha)

    def git(*args, env=None):
        return _local_git(local_dir, *args, env=env)

    snapshot = integrations.policy_snapshot(str(local_dir), head)
    if not snapshot:
        raise ValueError("cannot fingerprint local checkout")
    with integrations.review_git_env(local_dir) as env:
        command = integrations.canonical_git_diff_cmd(local_dir, "--binary", patch=True)
        env = integrations.review_patch_env(env)
        staged = subprocess.check_output([*command, "--cached", head, "--"], env=env, timeout=30)
        working = subprocess.check_output([*command, "--"], env=env, timeout=30)
    untracked = _untracked_archive(local_dir, others) if others else None
    key = hashlib.sha256(origin.encode()).hexdigest()[:16]
    base = cfg.remote_worktrees_root
    mirror = f"{base}/omb-{key}"
    mirror_lock = f"{base}/.omb-{key}.lock"
    # Serialize shared-mirror clone/fetch/worktree-add across concurrent
    # dispatches (OMB_MAX_CONCURRENT_RUNS>1). Each fcntl.flock-guarded remote
    # invocation re-checks its preconditions while holding the lock.
    def locked(body: str) -> str:
        return _remote_locked_command(base, mirror_lock, body)
    # Never overwrite the installed runner, an existing task or a developer's checkout.
    _remote_checked(cfg, ip, locked(
        f"if [ ! -d {mirror}/.git ]; then git clone --no-checkout -- {shlex.quote(origin)} {mirror}; "
        f"else test \"$(git -C {mirror} remote get-url origin)\" = {shlex.quote(origin)}; "
        f"git -C {mirror} fetch origin; fi"
    ), timeout=180)
    all_shas = [head, *preserve_shas]
    probe_script = (
        "import json, subprocess, sys\n"
        "mirror, shas = sys.argv[1], sys.argv[2:]\n"
        "missing = [s for s in shas if subprocess.run("
        "['git', '-C', mirror, 'cat-file', '-e', s + '^{commit}'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0]\n"
        "shallow = subprocess.run("
        "['git', '-C', mirror, 'rev-parse', '--is-shallow-repository'], "
        "capture_output=True, text=True).stdout.strip() == 'true'\n"
        "have = []\n"
        "if missing and not shallow:\n"
        "    p = subprocess.run(['git', '-C', mirror, 'for-each-ref', '--format=%(objectname)', "
        "'refs/remotes/origin', 'refs/omb-vm-base'], capture_output=True, text=True)\n"
        "    have = sorted(set(p.stdout.split()))\n"
        "print(json.dumps({'missing': missing, 'have': have}))\n"
    )
    probe = json.loads(_remote_checked(
        cfg, ip,
        locked(f"python3 -I -B -c {shlex.quote(probe_script)} {shlex.quote(mirror)} {shlex.join(all_shas)}"),
    ))
    missing = [s for s in probe.get("missing", []) if _SHA_RE.fullmatch(str(s))]
    mirror_have = [s for s in probe.get("have", []) if _SHA_RE.fullmatch(str(s))]
    if missing:
        with tempfile.TemporaryDirectory(prefix="omb-vm-bundle-") as tmp:
            bundle_repo = Path(tmp) / "bundle-repo"
            bundle = Path(tmp) / "head.bundle"
            obj_dir = Path(os.fsdecode(git("rev-parse", "--path-format=absolute", "--git-path", "objects").rstrip(b"\n")))
            try:
                obj_fmt = git("rev-parse", "--show-object-format").decode().strip() or "sha1"
            except subprocess.CalledProcessError:
                obj_fmt = "sha1"
            subprocess.check_call(
                ["git", "init", "--bare", "--quiet", f"--object-format={obj_fmt}", str(bundle_repo)],
                env=repo_profile.clean_git_env(), timeout=30,
            )
            alternates: list[str] = [str(obj_dir)]
            src_alt = obj_dir / "info" / "alternates"
            if src_alt.is_file():
                for line in src_alt.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    alt_path = Path(line)
                    if not alt_path.is_absolute():
                        alt_path = (obj_dir / alt_path).resolve()
                    if str(alt_path) not in alternates:
                        alternates.append(str(alt_path))
            alt_file = bundle_repo / "objects" / "info" / "alternates"
            alt_file.parent.mkdir(parents=True, exist_ok=True)
            alt_file.write_text("\n".join(alternates) + "\n", encoding="utf-8")

            def bgit(*bargs):
                return subprocess.check_output(
                    ["git", "--no-optional-locks", "-C", str(bundle_repo), *bargs],
                    env=repo_profile.clean_git_env(), timeout=120,
                )

            bundle_refs = []
            for sha in missing:
                ref_name = f"refs/omb-vm-bundle/{sha}"
                bgit("update-ref", ref_name, sha)
                bundle_refs.append(ref_name)
            have_count = 0
            for idx, hsha in enumerate(mirror_have):
                check_proc = subprocess.run(
                    ["git", "--no-optional-locks", "-C", str(bundle_repo),
                     "cat-file", "-e", f"{hsha}^{{commit}}"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=repo_profile.clean_git_env(), timeout=10, check=False,
                )
                if check_proc.returncode == 0:
                    bgit("update-ref", f"refs/omb-vm-have/{idx}", f"{hsha}^{{commit}}")
                    have_count += 1
            bundle_args = ["bundle", "create", str(bundle), *bundle_refs]
            if have_count:
                bundle_args.extend(["--not", "--glob=refs/omb-vm-have/*"])
            bgit(*bundle_args)
            fetch_refs = shlex.join([f"refs/omb-vm-bundle/{s}:refs/omb-vm-base/{s}" for s in missing])
            _remote_checked(cfg, ip, locked(
                f"b=$(mktemp {base}/bundle.XXXXXXXX); "
                "trap 'unlink \"$b\"' EXIT; cat >\"$b\"; "
                f"git -C {mirror} fetch \"$b\" {fetch_refs}"
            ), bundle.read_bytes())
    target = _remote_checked(cfg, ip, f"mktemp -d {base}/task-{key}.XXXXXXXX")
    if not re.fullmatch(re.escape(f"{base}/task-{key}.") + r"[a-zA-Z0-9]{8}", target):
        raise ValueError("unexpected VM worktree path")
    _remote_checked(cfg, ip, locked(f"git -C {mirror} worktree add --quiet --detach {target} {head}"))
    if staged:
        _remote_checked(cfg, ip, f"git -C {target} apply --index --whitespace=nowarn -", staged)
    if working:
        _remote_checked(cfg, ip, f"git -C {target} apply --whitespace=nowarn -", working)
    if untracked:
        _remote_checked(cfg, ip, f"tar -xzkf - -C {target}", untracked)
    check = f"from omb_runner.integrations import policy_snapshot; print(policy_snapshot({target!r}, {head!r}))"
    verified = _remote_checked(cfg, ip, f"PYTHONPATH={cfg.remote_machinery_root}/runner/src python3 -B -P -c {shlex.quote(check)}")
    if verified != snapshot or integrations.policy_snapshot(str(local_dir), head) != snapshot:
        raise RuntimeError("VM checkout does not match local inputs")
    return target


def _rewrite_staged_file_copy(src: Path, tmp_dir: Path, path_map: dict[str, str], flag="--plan",
                              base_sha_map: dict[str, str] | None = None,
                              verify_spec_data: list[dict] | None = None) -> Path:
    dst = tmp_dir / src.name
    if flag not in ("--plan", "--verify-spec"):
        shutil.copy2(src, dst)
        return dst
    if flag == "--verify-spec":
        # Stage exactly the content validated by the Runner normalizer.
        data = copy.deepcopy(verify_spec_data) if verify_spec_data is not None else _load_verify_spec_file(str(src))
        if not path_map and not base_sha_map:
            dst.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
            return dst
    elif not path_map and not base_sha_map:
        shutil.copy2(src, dst)
        return dst
    else:
        data = json.loads(src.read_bytes())

    def path(value):
        return _remap_path(value, path_map)

    def command(value):
        return _remap_command(value, path_map)

    def rewrite(row, fields, convert, *, multiple=False):
        for key in fields:
            value = row.get(key)
            if multiple and isinstance(value, list):
                row[key] = [convert(item) if isinstance(item, str) else item for item in value]
            elif not multiple and isinstance(value, str):
                row[key] = convert(value)

    if flag == "--plan" and isinstance(data, dict):
        def plan_root(value: str) -> str:
            mapped = path(value)
            if mapped != value:
                return mapped
            expanded = _expand_local_path(value)
            if not expanded.is_absolute():
                resolved = str(expanded.resolve())
                if resolved in path_map:
                    return path_map[resolved]
            return value

        rewrite(data, ("project_root", "repo"), plan_root)
        tasks = data.get("tasks")
        for task in tasks if isinstance(tasks, list) else []:
            if isinstance(task, dict):
                rewrite(task, ("write_paths", "read_paths"), path, multiple=True)
                rewrite(task, ("verification",), command, multiple=True)
    elif flag == "--verify-spec" and isinstance(data, list):
        for spec in data:
            if isinstance(spec, dict):
                rewrite(spec, ("acceptance_plan_path", "artifact_path"), path)
                # copy_ignored_paths are repository-relative by contract
                # (verifiers/specs.py forbids absolute paths) and are
                # screened out before VM dispatch; never prefix-rewrite
                # them into absolute VM paths.
                rewrite(spec, ("target_files", "test_paths", "design_skills"), path, multiple=True)
                rewrite(spec, ("build_cmd", "launch_cmd"), command)
                rewrite(spec, ("test_commands",), command, multiple=True)
                if base_sha_map:
                    review_base = spec.get("review_base")
                    if isinstance(review_base, str) and review_base.strip() in base_sha_map:
                        spec["review_base"] = base_sha_map[review_base.strip()]
    dst.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
    return dst


def _upload_arguments(args: list[str]) -> list[tuple[str, str, list[str]]]:
    """Keep only the effective local inputs, preserving repeatable options verbatim.

    Built on the shared CLI tokenizer: value-taking flags consume their
    value, append flags keep every occurrence, and single-value upload
    flags keep only the last (argparse) occurrence.
    """
    uploads = _STAGED_FILE_FLAGS | {"--repo"}
    entries: list[tuple[str | None, str, list[str]]] = []
    latest: dict[str, int] = {}
    for flag_or_none, value, toks in _tokenize_cli_args(args):
        val = value if value is not None else ""
        if flag_or_none in uploads:
            if value is None or not val:
                raise ValueError(f"missing value for {flag_or_none}")
            if len(toks) == 2 and val.partition("=")[0] in _KNOWN_FLAGS and val.startswith("-"):
                raise ValueError(f"missing value for {flag_or_none}")
            latest[flag_or_none] = len(entries)
        entries.append((flag_or_none, val, toks))
    return [entry for i, entry in enumerate(entries)
            if entry[0] is None or entry[0] in _APPEND_FLAGS or latest.get(entry[0], i) == i]


def _validate_local_inputs(
    inputs: list[tuple[str, str, list[str]]],
    *,
    validated_verify_specs: dict[str, list[dict]] | None = None,
) -> str | None:
    """Validate every local precondition *before* starting (and billing) the VM.

    Returns the effective --repo value (from the superseded-aware upload
    parse, including a start plan's project_root when --repo is omitted)
    or None. Raises ValueError/FileNotFoundError for invalid origins,
    non-root repos, missing HEAD, sensitive/symlink untracked files, or
    symlinked staged inputs. Repository validation is delegated to the
    single shared owner (_validate_local_repo) that sync_repo_to_vm also
    uses; no untracked archive is built (or compressed) here.
    """
    local_repo: str | None = None
    staged: list[tuple[str, str]] = []
    for flag, val, _original in inputs:
        if flag == "--repo":
            local_repo = val
        elif flag in _STAGED_FILE_FLAGS:
            lp = Path(val).expanduser()
            if lp.is_symlink():
                raise ValueError("refusing symlink staged input")
            if not lp.is_file():
                raise FileNotFoundError(f"staged input not found: {lp}")
            staged.append((flag, val))
    local_repo = _effective_repo_value(inputs, local_repo)
    # Single screening owner (shared with decide_dispatch): GUI-live/
    # external, macOS artifact/build/launch/test commands, copy-ignored
    # requests, and external design/acceptance refs fail here -- before
    # ensure_vm_running bills the VM -- instead of on the Linux VM.
    flat: list[str] = [tok for _f, _v, toks in inputs for tok in toks]
    reason = _dispatch_blocker_reason(flat)
    if reason is not None:
        raise ValueError(f"{reason}; use --local")
    # Validate plans structurally and verify-specs with the Runner normalizer;
    # keep the validated verify-spec content for staging so it cannot drift.
    for flag, val in staged:
        lp = Path(val).expanduser()
        if flag == "--plan":
            try:
                json.loads(lp.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"invalid JSON in staged input {flag}: {val}") from exc
        elif flag == "--verify-spec":
            specs = _load_verify_spec_file(val)
            if validated_verify_specs is not None:
                validated_verify_specs[val] = specs
    if local_repo:
        _validate_local_repo(local_repo)
        # Every base the VM may resolve must resolve locally pre-start.
        _base_ref_sha_map(inputs, Path(local_repo))
    return local_repo


_PROFILE_SYNC_SCRIPT = (
    "import os, re, subprocess, sys\n"
    "from pathlib import Path\n"
    "mode, target, state = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}\n"
    "out = subprocess.check_output(['git', '-C', target, 'rev-parse', "
    "'--path-format=absolute', '--git-common-dir'], text=True, env=env).strip()\n"
    "common = Path(out)\n"
    "root = common.parent if common.name == '.git' else common\n"
    "name = root.name\n"
    "if not re.fullmatch(r'[A-Za-z0-9_.-]+', name) or name in ('.', '..'): sys.exit(2)\n"
    "prof = Path(state) / 'repo-profiles'\n"
    "if prof.is_symlink(): sys.exit(2)\n"
    "prof.mkdir(parents=True, exist_ok=True, mode=0o700)\n"
    "if prof.is_symlink(): sys.exit(2)\n"
    "dst = prof / (name + '.json')\n"
    "if dst.is_symlink(): sys.exit(2)\n"
    "if mode == 'remove':\n"
    "    dst.unlink(missing_ok=True)\n"
    "    sys.exit(0)\n"
    "if mode != 'write': sys.exit(2)\n"
    "data = sys.stdin.buffer.read()\n"
    "tmp = prof / ('.' + name + '.' + str(os.getpid()) + '.tmp')\n"
    "fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)\n"
    "try:\n"
    "    with os.fdopen(fd, 'wb') as stream:\n"
    "        stream.write(data)\n"
    "        stream.flush()\n"
    "        os.fsync(stream.fileno())\n"
    "    if dst.is_symlink(): sys.exit(2)\n"
    "    os.replace(tmp, dst)\n"
    "finally:\n"
    "    try: tmp.unlink()\n"
    "    except FileNotFoundError: pass\n"
)


def _sync_profile_to_vm(cfg: RemoteVmConfig, ip: str, remote_repo: str, profile: dict,
                        path_map: dict[str, str] | None = None) -> None:
    """Install the host's effective profile where the VM Runner will load it."""
    installed = path_remap.remap_profile_paths(profile, path_map) if path_map else profile
    payload = json.dumps(installed, ensure_ascii=False, sort_keys=True).encode("utf-8")
    body = (
        f"python3 -I -B -c {shlex.quote(_PROFILE_SYNC_SCRIPT)} "
        f"write {shlex.quote(remote_repo)} {shlex.quote(cfg.remote_state_dir)}"
    )
    _remote_checked(cfg, ip, body, data=payload)


def _entry_with_value(flag: str, value: str, original: list[str]) -> list[str]:
    if len(original) == 1 and "=" in original[0]:
        return [f"{flag}={value}"]
    return [flag, value]


def run_remote_omb(cfg: RemoteVmConfig, args: list[str]) -> int:
    if _has_cli_flag(args, "--selector-state"):
        raise ValueError("use VM default selector state or run locally")
    inputs = _upload_arguments(args)
    validated_specs: dict[str, list[dict]] = {}
    local_repo = _validate_local_inputs(inputs, validated_verify_specs=validated_specs)
    # Base refs resolve to local SHAs pre-start; the SHAs are bundled by
    # sync_repo_to_vm and rewritten into --base/--review-base (and staged
    # verify-spec review_base fields) so the VM cannot drift to a stale
    # mirror head or an advanced origin/<branch>.
    base_sha_map = _base_ref_sha_map(inputs, Path(local_repo) if local_repo else None)
    effective_profile: dict | None = None
    if local_repo:
        effective_profile, profile_err = _effective_repo_profile(inputs, Path(local_repo))
        if profile_err:
            raise ValueError(profile_err)
    ip = ensure_vm_running(cfg)
    rewritten: list[str] = []
    path_map = {str(Path.home() / "Developer"): cfg.remote_workspaces_root,
                str(LOCAL_MACHINERY_ROOT.parent): cfg.remote_workspaces_root}

    # First pass: sync --repo if present so path_map knows exact remote worktree path.
    # (local_repo already derived from the upload parse above -- no re-parse.)
    remote_repo: str | None = None
    if local_repo and Path(local_repo).expanduser().is_dir():
        remote_repo = sync_repo_to_vm(cfg, ip, local_repo,
                                      preserve_refs=tuple(base_sha_map.values()))
        for alias in _repo_path_aliases(local_repo):
            path_map[alias] = remote_repo
        if effective_profile is not None:
            _sync_profile_to_vm(cfg, ip, remote_repo, effective_profile, path_map)

    staging_local = Path(tempfile.mkdtemp(prefix="omb-vm-stage-"))
    remote_stage_dir: str | None = None
    inject_base_flag, inject_base_ref = _effective_profile_base_ref(
        inputs, Path(local_repo) if local_repo else None,
    )
    injected_base_sha = base_sha_map.get(inject_base_ref) if inject_base_ref else None

    try:
        for idx, (matched_flag, val, original) in enumerate(inputs):
            if matched_flag == "--repo" and remote_repo:
                rewritten.extend(["--repo", remote_repo])
                continue
            if matched_flag in _STAGED_FILE_FLAGS:
                lp = Path(val).expanduser()
                if lp.is_symlink():
                    raise ValueError("refusing symlink staged input")
                if lp.is_file():
                    if remote_stage_dir is None:
                        stage_name = staging_local.name
                        if not re.fullmatch(r"[A-Za-z0-9_.-]+", stage_name):
                            raise ValueError("unexpected local staging directory name")
                        resolved_stage = _remote_checked(
                            cfg,
                            ip,
                            f'set -eu; umask 077; [ -n "${{HOME:-}}" ]; '
                            f'd="${{HOME%/}}/.cache/omb-staged/{stage_name}"; '
                            f'mkdir -p "$d"; printf "%s\\n" "$d"',
                        )
                        stage_path = Path(resolved_stage) if isinstance(resolved_stage, str) else Path("")
                        if (
                            not isinstance(resolved_stage, str)
                            or not resolved_stage
                            or not stage_path.is_absolute()
                            or ".." in stage_path.parts
                            or "\n" in resolved_stage
                            or "\r" in resolved_stage
                            or "\0" in resolved_stage
                            or stage_path.name != stage_name
                            or stage_path.parent.name != "omb-staged"
                            or stage_path.parent.parent.name != ".cache"
                        ):
                            raise ValueError("unexpected VM staging directory path")
                        remote_stage_dir = resolved_stage
                    staged_copy = _rewrite_staged_file_copy(
                        lp, staging_local, path_map, matched_flag,
                        base_sha_map=base_sha_map,
                        verify_spec_data=validated_specs.get(val) if matched_flag == "--verify-spec" else None,
                    )
                    remote_file = f"{remote_stage_dir}/{idx}-{staged_copy.name}"
                    _remote_checked(cfg, ip, f"umask 077; cat > {shlex.quote(remote_file)}", staged_copy.read_bytes())
                    rewritten.extend([matched_flag, remote_file])
                    continue
            if matched_flag in ("--test-cmd", "--gui-build-cmd", "--gui-launch-cmd"):
                rewritten.extend(_entry_with_value(matched_flag, _remap_command(val, path_map), original))
                continue
            if matched_flag in ("--gui-artifact-path", "--gui-design-skill"):
                rewritten.extend(_entry_with_value(matched_flag, _remap_path(val, path_map), original))
                continue
            if matched_flag in ("--base", "--review-base") and val.strip() in base_sha_map:
                rewritten.extend(_entry_with_value(matched_flag, base_sha_map[val.strip()], original))
                continue
            rewritten.extend(original)

        if inject_base_flag and injected_base_sha:
            try:
                sep_idx = rewritten.index("--")
            except ValueError:
                sep_idx = len(rewritten)
            rewritten[sep_idx:sep_idx] = [inject_base_flag, injected_base_sha]

        rewritten_entries = _tokenize_cli_args(rewritten)
        rewritten_positionals = [v for f, v, _t in rewritten_entries if f is None and v]
        rewritten_flags = {f for f, _v, _t in rewritten_entries if f}
        use_tty = bool(rewritten_positionals and rewritten_positionals[0] == "watch"
                       or (rewritten_flags & {"--watch", "-w"})) and sys.stdin.isatty() and sys.stdout.isatty()
        profile_ref_map: dict[str, str] = {}
        if isinstance(effective_profile, dict):
            bref = effective_profile.get("branch_base_ref")
            if isinstance(bref, str) and bref.strip() in base_sha_map:
                profile_ref_map[bref.strip()] = base_sha_map[bref.strip()]
        stale_profile_cleanup = ""
        if remote_repo and effective_profile is None:
            key_match = re.search(r"/task-([0-9a-f]{16})\.", remote_repo)
            if key_match and re.fullmatch(r"[0-9a-f]{16}", key_match.group(1)):
                profiles_dir = f"{cfg.remote_state_dir}/repo-profiles"
                stale_profile = f"{profiles_dir}/omb-{key_match.group(1)}.json"
                stale_profile_cleanup = (
                    f"if [ ! -L {shlex.quote(profiles_dir)} ]; then "
                    f"rm -f -- {shlex.quote(stale_profile)}; fi; "
                )
        remote_cmd = (
            f"export PATH=\"$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin\"; "
            f"export OMB_REMOTE_MACHINERY_ROOT={shlex.quote(cfg.remote_machinery_root)}; "
            f"export {path_remap.ENV_PATH_MAP}={shlex.quote(path_remap.encode_path_map_env(path_map))}; "
            + (f"export OMB_VM_BASE_REFS={shlex.quote(json.dumps(profile_ref_map, sort_keys=True))}; "
               if profile_ref_map else "")
            + stale_profile_cleanup
            + f"{shlex.quote(cfg.remote_runner_bin)} "
            + " ".join(shlex.quote(a) for a in rewritten)
        )

        stop_event = threading.Event()

        def _mirror_loop() -> None:
            while not stop_event.wait(4.0):
                try:
                    pull_mirror(cfg, quiet=True, cache_ttl_sec=1)
                except Exception:
                    pass

        mirror_thread = threading.Thread(target=_mirror_loop, daemon=True)
        mirror_thread.start()
        try:
            ssh_argv = _ssh_base_args(cfg, ip, allocate_tty=use_tty, connect_timeout=10) + [remote_cmd]
            proc = subprocess.run(ssh_argv, check=False)
            return int(proc.returncode)
        finally:
            stop_event.set()
            mirror_thread.join(timeout=2.0)
            try:
                pull_mirror(cfg, quiet=True, cache_ttl_sec=0, blocking=True)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f"[omb-vm] final mirror refresh failed: {exc}", file=sys.stderr)
    finally:
        shutil.rmtree(staging_local, ignore_errors=True)


def sync_machinery_to_vm(cfg: RemoteVmConfig) -> int:
    """Copy tools and selector state. Provision CLI logins separately on the VM."""
    ip = ensure_vm_running(cfg)
    ssh_rsh = shlex.join(_ssh_base_args(cfg, ip)[:-1])
    _remote_checked(
        cfg,
        ip,
        f"umask 077; mkdir -p {cfg.remote_machinery_root} {cfg.remote_workspaces_root} "
        "$HOME/.local/bin $HOME/.config/omb-runner",
    )

    # A runtime-only allowlist keeps state, logs, private research and local files off the wire.
    # Upload a temporary admission-guarded --rsync-path wrapper (simple path,
    # no spaces/quotes, compatible with both openrsync and GNU rsync) so every
    # rsync invocation holds LOCK_SH on admission.lock, rejects fenced VMs,
    # and refreshes transfer.activity mtime for the entire transfer.
    guard_path = _remote_checked(
        cfg, ip,
        "set -eu; umask 077; mkdir -p \"$HOME/.cache\"; "
        "w=$(mktemp \"$HOME/.cache/omb-rsync-guard.XXXXXXXX\"); "
        "cat >\"$w\"; chmod 700 \"$w\"; printf '%s\\n' \"$w\"",
        _remote_rsync_guard_script(cfg),
    )
    if (not isinstance(guard_path, str) or not guard_path
            or not re.fullmatch(r"/[A-Za-z0-9_./-]+", guard_path)
            or ".." in Path(guard_path).parts):
        raise ValueError("unexpected remote rsync guard path")
    rsync_guard_opt = f"--rsync-path={guard_path}"
    try:
        for subdir in ("runner", "common-tools", "model-selector", "task-planner"):
            planner = subdir == "task-planner"
            src = (LOCAL_MACHINERY_ROOT.parent if planner else LOCAL_MACHINERY_ROOT) / subdir
            dst = (cfg.remote_workspaces_root if planner else cfg.remote_machinery_root) + "/" + subdir
            if not src.is_dir():
                if planner:
                    continue
                raise FileNotFoundError(src)
            files = {
                "runner": [b"bin/omb-runner"],
                "common-tools": [b"common_tools.py", b"catalog.json", b"bin/omb-common"],
                "model-selector": [b"config/catalog.local.json"],
                "task-planner": [],
            }[subdir]
            if subdir == "runner":
                from .bootstrap import BUILTIN_CHECKS
                check_names = sorted(set(BUILTIN_CHECKS.values()))
                files.extend(os.fsencode("scripts/" + name) for name in check_names)
                # Shared helpers imported by builtin scripts (e.g. reader_paths,
                # imported unconditionally by check-task-evidence/check-workflows)
                # must travel with them or the checks die with ModuleNotFoundError.
                scripts_dir = src / "scripts"
                helpers: set[str] = set()
                for name in check_names:
                    text = (scripts_dir / name).read_text(encoding="utf-8", errors="replace")
                    for mod in re.findall(r"^(?:from|import)\s+([A-Za-z_][A-Za-z0-9_]*)", text, re.M):
                        if (scripts_dir / f"{mod}.py").is_file():
                            helpers.add(f"{mod}.py")
                if (scripts_dir / "reader_paths.py").is_file():
                    helpers.add("reader_paths.py")
                files.extend(os.fsencode("scripts/" + name) for name in sorted(helpers))
            for name in files:
                source = src / os.fsdecode(name)
                if source.resolve() != source or not source.is_file():
                    raise ValueError("missing or unsafe runtime file")
            for item in (src / "src").rglob("*"):
                if not item.is_file() or item.resolve() != item or "__pycache__" in item.parts:
                    continue
                if (any(p.startswith(".") for p in item.relative_to(src).parts)
                        or not (item.suffix == ".py" or (item.parent.name == "schemas" and item.suffix == ".json"))):
                    continue
                files.append(os.fsencode(item.relative_to(src)))
            if not files:
                raise ValueError("no runtime files to sync")
            subprocess.run(["rsync", "-az", "--from0", "--files-from=-", rsync_guard_opt, "-e", ssh_rsh,
                            f"{src}/", f"{cfg.user}@{ip}:{dst}/"], input=b"\0".join(files) + b"\0", check=True)

        # Sync model-selector pricing & seed readiness if absent on VM.
        ms_state = LOCAL_MACHINERY_ROOT / "model-selector" / ".state"
        _remote_checked(cfg, ip, f"umask 077; mkdir -p {cfg.remote_machinery_root}/model-selector/.state")
        pricing = ms_state / "opengateway_pricing.local.json"
        if pricing.is_file() and not pricing.is_symlink():
            subprocess.run(
                ["rsync", "-az", rsync_guard_opt, "-e", ssh_rsh, str(pricing), f"{cfg.user}@{ip}:{cfg.remote_machinery_root}/model-selector/.state/opengateway_pricing.local.json"],
                check=True,
            )
        readiness = ms_state / "readiness.local.json"
        if readiness.is_file() and not readiness.is_symlink():
            subprocess.run(
                ["rsync", "-az", "--ignore-existing", rsync_guard_opt, "-e", ssh_rsh, str(readiness), f"{cfg.user}@{ip}:{cfg.remote_machinery_root}/model-selector/.state/readiness.local.json"],
                check=True,
            )
    finally:
        try:
            _ssh_exec(cfg, ip, f"unlink {shlex.quote(guard_path)}", timeout=15)
        except Exception:
            pass

    # The sibling planner's developer launcher requires a host-specific .venv.
    # Both shell launchers use $0 to find their package; symlinks break that.
    _remote_checked(cfg, ip, (
        "set -eu; umask 077; "
        f"ln -sf {cfg.remote_machinery_root}/runner/bin/omb-runner ~/.local/bin/omb-runner; "
        "install_entry() { t=$(mktemp ~/.local/bin/omb.XXXXXXXX); "
        "printf '%s\\n' '#!/bin/sh' \"$2\" > \"$t\"; chmod 700 \"$t\"; mv -fT \"$t\" \"$1\"; }; "
        f"install_entry ~/.local/bin/omb-common 'exec {cfg.remote_machinery_root}/common-tools/bin/omb-common \"$@\"'; "
        f"if [ -f {cfg.remote_workspaces_root}/task-planner/src/task_planner/cli.py ]; then "
        f"install_entry ~/.local/bin/task-planner 'PYTHONPATH={cfg.remote_workspaces_root}/task-planner/src "
        "exec python3 -P -B -m task_planner.cli \"$@\"'; fi"
    ))
    return 0


def cmd_status(cfg: RemoteVmConfig, *, as_json: bool = False) -> int:
    info = _describe_instance(cfg)
    mirror_meta = _read_mirror_meta(cfg, LOCAL_MIRROR_DB.parent)
    mirror_exists = bool(mirror_meta and LOCAL_MIRROR_DB.is_file() and not LOCAL_MIRROR_DB.is_symlink())
    remote_mem = None
    if info.get("status") == "RUNNING" and info.get("nat_ip"):
        mem_probe = _ssh_exec(
            cfg,
            info["nat_ip"],
            "awk '/^MemTotal:|^MemAvailable:/ {print $1, $2}' /proc/meminfo",
            timeout=6,
            connect_timeout=4,
        )
        if mem_probe.returncode == 0:
            remote_mem = mem_probe.stdout.strip().replace("\n", ", ")
    payload = {
        "enabled": cfg.enabled,
        "instance": cfg.instance,
        "project": cfg.project,
        "zone": cfg.zone,
        "status": info.get("status"),
        "nat_ip": info.get("nat_ip"),
        "internal_ip": info.get("internal_ip"),
        "machine_type": info.get("machine_type"),
        "remote_memory": remote_mem,
        "mirror_db_exists": mirror_exists,
        "mirror_synced_at": mirror_meta.get("synced_at"),
    }
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"{cfg.instance} ({cfg.zone}, {payload.get('machine_type') or '?'}): "
            f"{payload['status']} nat={payload['nat_ip'] or '-'} internal={payload['internal_ip'] or '-'}"
        )
        if remote_mem:
            print(f"  memory: {remote_mem}")
        print(f"  mirror: {'present' if mirror_exists else 'absent'} (synced_at={payload['mirror_synced_at']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(
            "Usage: omb-vm <status [--json]|start|stop|ssh [--no-start] [cmd...]|"
            "pull-mirror [--quiet]|sync-machinery|sync-repo <path>|run -- <args...>|dispatch -- <args...>>"
        )
        return 0
    cfg = load_remote_config()
    cmd = args[0]
    rest = args[1:]
    if cmd != "dispatch":
        cfg.require_target()

    if cmd == "status":
        return cmd_status(cfg, as_json="--json" in rest)
    if cmd == "start":
        ip = ensure_vm_running(cfg)
        print(f"{cfg.instance} is RUNNING and SSH-ready ({ip}).")
        return 0
    if cmd == "stop":
        pull_mirror(cfg, quiet=True, cache_ttl_sec=0, blocking=True)
        subprocess.run(
            [
                "gcloud",
                "compute",
                "instances",
                "stop",
                cfg.instance,
                f"--project={cfg.project}",
                f"--zone={cfg.zone}",
                "--quiet",
            ],
            check=True,
        )
        _write_instance_cache(_cache_payload(cfg, "TERMINATED", ""))
        print(f"{cfg.instance} STOPPED ($0/hr compute).")
        return 0
    if cmd == "ssh":
        no_start = False
        if rest and rest[0] == "--no-start":
            no_start = True
            rest = rest[1:]
        if no_start:
            info = _describe_instance(cfg)
            if info.get("status") != "RUNNING" or not info.get("nat_ip"):
                print(f"{cfg.instance} is {info.get('status')}", file=sys.stderr)
                return 1
            ip = info["nat_ip"]
        else:
            ip = ensure_vm_running(cfg)
        if rest:
            remote_cmd = " ".join(shlex.quote(a) for a in rest)
            proc = _ssh_exec(cfg, ip, _remote_admission_command(cfg, remote_cmd), capture_output=False)
            return int(proc.returncode)
        ssh_argv = _ssh_base_args(cfg, ip, allocate_tty=True)
        return int(subprocess.run(ssh_argv, check=False).returncode)
    if cmd == "pull-mirror":
        return pull_mirror(cfg, quiet="--quiet" in rest)
    if cmd == "sync-machinery":
        return sync_machinery_to_vm(cfg)
    if cmd == "sync-repo":
        if not rest:
            print("Usage: omb-vm sync-repo <local_repo_path>", file=sys.stderr)
            return 2
        # Validate the local repo before starting (and billing) the VM,
        # mirroring run_remote_omb's prestart validation. sync_repo_to_vm
        # re-validates via the same single owner, but only after this gate.
        _validate_local_repo(rest[0])
        ip = ensure_vm_running(cfg)
        print(sync_repo_to_vm(cfg, ip, rest[0]))
        return 0
    if cmd == "run":
        if rest and rest[0] == "--":
            rest = rest[1:]
        return run_remote_omb(cfg, rest)
    if cmd == "dispatch":
        if rest and rest[0] == "--":
            rest = rest[1:]
        with ExitStack() as resources:
            snapshots = []
            def pin(snapshot):
                snapshots.append(resources.enter_context(closing(snapshot)))
            target, clean_argv = decide_dispatch(rest, remote_cfg=cfg, mirror_db=LOCAL_MIRROR_DB, pin_mirror=pin)
            if target == "mirror_local":
                from . import cli
                return cli.main(clean_argv, status_snapshot=snapshots[0])
        if target == "vm":
            return run_remote_omb(cfg, clean_argv)
        os.execv(str(LOCAL_RUNNER_BIN), [str(LOCAL_RUNNER_BIN), *clean_argv])
    print(f"Unknown omb-vm subcommand: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
