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
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from typing import Any

from . import design_skills, integrations, path_remap, repo_profile, spec_successors, state_locks, store, vm_context
from .archive import extract_gzip_tar, receive_archive
from .atomic_write import write_json_atomic
from .machinery_root import normalize_remote_directory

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
    "--preset", "--requirements", "--results", "--revision",
    "--document", "--line", "--term", "--path-prefix", "--limit",
    "--max-retries", "--decision-file", "--stage",
    "--exec-target", "--vm-host", "--vm-ssh-config",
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
    "--gui-artifacts-only", "--no-keep-reports",
})
_KNOWN_FLAGS = _VALUE_TAKING_FLAGS | _BOOLEAN_FLAGS

# Linux MAX_ARG_STRLEN (128 KiB) counts a single argv string including its
# trailing NUL byte.  The whole remote command travels as one SSH argument.
_MAX_SSH_COMMAND_BYTES = 128 * 1024
# Linux PATH_MAX includes the trailing NUL.  A resolved VM staging directory
# must fit in that path budget; preflight uses the same bound for its unknown
# name and worst-case shell quoting.
_MAX_REMOTE_STAGE_DIR_BYTES = 4095

# Shared path/command remapping owners (used by verifiers and GUI/test paths too).
_expand_local_path = path_remap.expand_local_path
_repo_path_aliases = path_remap.repo_path_aliases
_remap_path = path_remap.remap_path
_remap_command = path_remap.remap_command


def _is_cli_option_token(token: str) -> bool:
    """Mirror argparse's option-looking test for a separate value token.

    argparse refuses to consume an option-looking token as a missing option's
    value (e.g. ``--goal --verify-gui-live`` is an error, not goal text).
    Single-dash negative-looking values and tokens containing spaces stay
    positional values, matching argparse.
    """
    if not isinstance(token, str) or not token or token == "-" or not token.startswith("-"):
        return False
    if " " in token:
        return False
    if len(token) > 1 and (token[1].isdigit() or token[1] == "."):
        return False
    return True


def _tokenize_cli_args(args: list[str]) -> list[tuple[str | None, str | None, list[str]]]:
    """Tokenize argv into (flag, value, original_tokens) entries.

    Positional tokens (including everything after ``--``) get flag=None.
    Value-taking flags consume the next token as their value only when it
    does not look like an option (or use the ``--flag=value`` form), staying
    aligned with argparse so dispatcher screening never runs a command that
    Runner will reject as a missing option value.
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
                elif idx + 1 < len(args) and not _is_cli_option_token(args[idx + 1]):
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

    def __post_init__(self):
        for name in ("remote_workspaces_root", "remote_worktrees_root", "remote_machinery_root"):
            path = normalize_remote_directory(getattr(self, name))
            if path is not None:
                object.__setattr__(self, name, str(path))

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
            if normalize_remote_directory(path) is None:
                raise ValueError("invalid remote directory")

    @property
    def remote_runner_bin(self) -> str:
        return f"{self.remote_machinery_root}/runner/bin/omb-runner"

    @property
    def remote_state_dir(self) -> str:
        return f"{self.remote_machinery_root}/runner/state"


def load_remote_config(config_path: Path | None = None) -> RemoteVmConfig:
    if (
        config_path is None
        and os.environ.get("OMB_IGNORE_HOST_ENV") == "1"
        and "OMB_REMOTE_CONFIG" not in os.environ
    ):
        return RemoteVmConfig(enabled=False)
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
    while time.monotonic() < deadline:
        info = _describe_instance(cfg)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        status = str(info.get("status") or "UNKNOWN")
        if status == "UNKNOWN":
            raise RuntimeError("cannot determine VM state")
        ip = info.get("nat_ip") or ""
        if status != last_status:
            acted_status = ""
            last_status = status
        if status == "RUNNING" and ip:
            try:
                probe = _ssh_exec(cfg, ip, "true", timeout=min(8, remaining), connect_timeout=5)
            except subprocess.TimeoutExpired:
                # RUNNING can precede guest SSH readiness. Keep the original deadline.
                pass
            else:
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
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(3, remaining))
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


def _plan_requires_macos(plan: dict, task_id: str | None) -> bool:
    tasks = plan.get("tasks")
    if not isinstance(tasks, list):
        return False
    for task in tasks:
        if not isinstance(task, dict):
            continue
        tid = str(task.get("task_id") or task.get("id") or "")
        if task_id and tid != task_id:
            continue
        for field in ("write_paths", "verification"):
            entries = task.get(field)
            if isinstance(entries, list) and any(_looks_macos_specific(str(entry)) for entry in entries):
                return True
    return False


_MACOS_APP_RE = re.compile(r"(?:^|[\s/\"'=;|&()<>~$])(?:Applications|\.?[^\s/\"'=;|&()<>]*\.app)(?:/|$|[\s\"';|&]|\\)")
_MACOS_CMD_RE = re.compile(r"(?:\bswiftc\b|\bswift\s+(?:build|test)\b|\bxcodebuild\b)")
_MACOS_HOST_PATH_RE = re.compile(
    r"(?:^|[\s\"'=;|&()<>])(?:"
    r"/opt/homebrew(?:/|$|[\s\"';|&()<>])|"
    r"/usr/local/(?:Cellar|opt|Homebrew)(?:/|$|[\s\"';|&()<>])|"
    r"/System/Library(?:/|$|[\s\"';|&()<>])|"
    r"/Library/Developer(?:/|$|[\s\"';|&()<>])"
    r")"
)


def _looks_macos_specific(text: str) -> bool:
    """Single macOS-only heuristic shared by plan/CLI/spec routing.

    Catches apps/macos paths, Swift/Xcode tooling, flow:test, any .app
    bundle reference (bare, trailing slash, or interior path such as
    App.app/Contents/MacOS/...), /Applications (including unexpanded
    ~/Applications / $HOME/Applications), and macOS-only host prefixes
    (/opt/homebrew, /usr/local/{Cellar,opt,Homebrew}, /System/Library,
    /Library/Developer).
    """
    t = str(text)
    if "apps/macos" in t or "swiftc" in t or "flow:test" in t:
        return True
    if _MACOS_CMD_RE.search(t) or _MACOS_HOST_PATH_RE.search(t):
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
    expanded = _expand_local_path(t)
    parts = expanded.parts
    if any(part.endswith(".app") for part in parts):
        return True
    if any(part == "Applications" for part in parts):
        return True
    return _looks_macos_specific(t)


def _read_staged_bytes(path: Path) -> bytes:
    if path.is_symlink():
        raise ValueError("refusing symlink staged input")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"staged input is not a regular file: {path}")
        return stream.read()


def _load_verify_spec_snapshot(spec_path: str | None, **normalize_options) -> tuple[list[dict], list[dict]]:
    """Read once and keep both the source fields and the effective verifier specs.

    All CLI verifier/GUI options must be passed through so host screening uses
    the same normalizer and effective option set as Runner.
    """
    payload = _read_staged_bytes(Path(spec_path).expanduser()) if spec_path else b"[]"
    try:
        data = json.loads(payload.decode("utf-8"))
    except ValueError as exc:
        raise ValueError(f"invalid verify-spec JSON: {spec_path}") from exc
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("verify-spec must be a JSON list of objects")
    from .verifiers.specs import normalize_verification_specs
    try:
        normalized = normalize_verification_specs(raw_specs=data, **normalize_options)
    except ValueError as exc:
        raise ValueError(f"invalid verify-spec: {exc}") from exc
    return data, normalized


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


def _canonical_gui_alias(raw: Path, repo: Path) -> tuple[Path, Path] | None:
    """Return (canonical source, requested-worktree candidate) for a canonical path.

    Only lexical aliases of the canonical checkout root are mapped, and only
    when neither the reference nor the canonical path traverses a symlink or
    ``..`` component.  Different worktrees and external paths stay unmapped.
    """
    if not raw.is_absolute():
        return None
    repo_resolved = Path(repo).expanduser().resolve()
    canonical = repo_profile.resolve_canonical_repo_root(repo_resolved)
    if canonical == repo_resolved:
        return None
    raw_text = str(raw)
    matched = None
    for alias in sorted(_repo_path_aliases(canonical), key=len, reverse=True):
        if raw_text == alias or raw_text.startswith(alias + "/"):
            matched = alias
            break
    if matched is None:
        return None
    candidate = Path(str(repo_resolved) + raw_text[len(matched):])
    try:
        rel = candidate.relative_to(repo_resolved)
    except ValueError:
        return None
    if not rel.parts or ".." in rel.parts or ".git" in rel.parts:
        return None
    source = canonical / rel
    if (raw.resolve(strict=False) != source
            or source.resolve(strict=False) != source):
        return None
    return source, candidate


def _same_gui_input_contents(source: Path, target: Path) -> bool:
    """True only for regular files/directories with identical transferable bytes."""
    if source.is_symlink() or target.is_symlink():
        return False
    if target.resolve(strict=False) != target:
        return False
    if source.is_file() and target.is_file():
        try:
            return _read_staged_bytes(source) == _read_staged_bytes(target)
        except (OSError, ValueError):
            return False
    if source.is_dir() and target.is_dir():
        def snapshot(root: Path) -> dict[str, bytes]:
            entries: dict[str, bytes] = {}
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                base = Path(dirpath)
                for name in [*dirnames, *filenames]:
                    path = base / name
                    if path.is_symlink():
                        raise ValueError("refusing symlink input")
                for name in filenames:
                    path = base / name
                    entries[path.relative_to(root).as_posix()] = _read_staged_bytes(path)
            return entries

        try:
            return snapshot(source) == snapshot(target)
        except (OSError, ValueError):
            return False
    return False


def _gui_file_blocker(value: str, repo: Path | None, label: str, *, artifact=False,
                      generated=False) -> str | None:
    if repo is None:
        return f"{label} outside the synced repo requires local execution"
    repo_resolved = Path(repo).expanduser().resolve()
    raw_text = value.strip()
    raw = _expand_local_path(raw_text)
    if ".." in Path(raw_text).parts or ".." in raw.parts:
        return f"{label} cannot be preserved in the synced repo"
    target = raw if raw.is_absolute() else repo_resolved / raw
    canonical_existing = False
    if raw.is_absolute():
        canonical_alias = _canonical_gui_alias(raw, repo_resolved)
        if canonical_alias is not None:
            source, candidate = canonical_alias
            if artifact and generated and not raw.exists() and not raw.is_symlink():
                # A build in the requested worktree may produce an output
                # described using its canonical root, just as with remapped
                # build commands.
                target = candidate
            elif raw.exists() or raw.is_symlink():
                # Existing canonical inputs may only stand in for the worktree
                # copy when that copy is the same tracked file and bytes that
                # the sync actually transfers.
                if _same_gui_input_contents(source, candidate):
                    target = candidate
                    canonical_existing = True
    if _is_external_local_ref(str(target), repo_resolved):
        return f"{label} outside the synced repo requires local execution"
    # Map common root aliases, then require a direct path within the checkout.
    mapped = _remap_path(str(target), dict.fromkeys(_repo_path_aliases(repo_resolved), str(repo_resolved)))
    target = Path(mapped)
    if (".." in Path(raw_text).parts or ".." in raw.parts or not target.is_relative_to(repo_resolved)
            or target.resolve() != target or target == repo_resolved
            or ".git" in target.relative_to(repo_resolved).parts):
        return f"{label} cannot be preserved in the synced repo"
    if not target.exists() and artifact and generated:
        return None
    if not target.is_file() and not (artifact and target.is_dir()):
        return f"{label} is missing or unsupported in the synced repo"
    relative = target.relative_to(repo_resolved).as_posix()
    pathspec = f":(literal){relative}"
    try:
        visible = _local_git(repo_resolved, "ls-files", "-v", "--cached", "--others",
                             "--exclude-standard", "-z", "--", pathspec).split(b"\0")
        ignored = _local_git(repo_resolved, "ls-files", "--others", "--ignored",
                             "--exclude-standard", "-z", "--", pathspec)
        if canonical_existing:
            canonical = repo_profile.resolve_canonical_repo_root(repo_resolved)
            canonical_visible = _local_git(
                canonical, "ls-files", "-v", "--cached", "-z", "--", pathspec,
            ).split(b"\0")
    except (OSError, subprocess.SubprocessError):
        return f"{label} transfer visibility could not be determined"
    if ignored:
        return f"{label} contains ignored input that is not synced"
    if not any(row.startswith((b"H ", b"? ")) for row in visible):
        return f"{label} is not part of the synced checkout"
    if any(row and not row.startswith((b"H ", b"? ")) for row in visible):
        return f"{label} contains input that is not synced"
    if canonical_existing and (
        not any(row.startswith(b"H ") for row in visible)
        or any(row and not row.startswith(b"H ") for row in visible)
        or not any(row.startswith(b"H ") for row in canonical_visible)
    ):
        return f"{label} is not part of the synced checkout"
    return None


def _verify_spec_blocker(specs: list[dict], *, repo: Path | None = None, label="verify-spec",
                         gui_inputs: bool = True) -> str | None:
    for spec in specs:
        strategy = str(spec.get("strategy") or "standard")
        if strategy in ("gui-live", "gui-external"):
            return f"{label} strategy {strategy} requires a local GUI host"
        if spec.get("copy_ignored_paths"):
            return f"{label} copy_ignored_paths cannot be satisfied on the VM (ignored files are not synced)"
        artifact = spec.get("artifact_path")
        if isinstance(artifact, str) and _looks_macos_artifact_path(artifact):
            return f"{label} macOS artifact_path requires a local host"
        for key in ("build_cmd", "launch_cmd"):
            val = spec.get(key)
            if isinstance(val, str) and _looks_macos_specific(val):
                return f"{label} macOS {key} requires a local host"
        for key in ("test_commands", "target_files", "test_paths"):
            vals = spec.get(key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and _looks_macos_specific(item):
                        return f"{label} macOS {key} entry requires a local host"
        if not gui_inputs:
            continue
        if isinstance(artifact, str):
            reason = _gui_file_blocker(artifact, repo, f"{label} artifact_path",
                                       artifact=True, generated=bool(spec.get("build_cmd")))
            if reason:
                return reason
        acc = spec.get("acceptance_plan_path")
        if isinstance(acc, str):
            reason = _gui_file_blocker(acc, repo, f"{label} acceptance_plan_path")
            if reason:
                return reason
        skills = spec.get("design_skills")
        if isinstance(skills, list):
            reason = _design_skills_blocker(skills, repo, label=label)
            if reason:
                return reason
    return None


def _design_skills_blocker(skills: list, repo: Path | None, *, label: str) -> str | None:
    if not skills:
        return None
    if repo is None:
        return f"{label} design_skills require --repo to sync skill files"
    repo_resolved = Path(repo).expanduser().resolve()
    canonical_root = repo_profile.resolve_canonical_repo_root(repo_resolved)
    for item in skills:
        if not isinstance(item, str):
            return f"{label} design_skills must be strings"
        ref = item.strip()
        if not ref:
            return f"{label} design_skills entries must be non-empty"
        if ref.endswith(".md"):
            reason = _gui_file_blocker(ref, repo_resolved, f"{label} design_skills")
            if reason:
                return reason
            continue
        candidate, _ = design_skills.resolve_design_skill_candidate(repo_resolved, canonical_root, ref)
        if candidate is None:
            return f"{label} design_skill_not_found:{ref}"
        try:
            rel = candidate.relative_to(repo_resolved)
        except ValueError:
            return f"{label} design_skills outside the synced repo requires local execution"
        if not rel.parts[:2] == (".agents", "skills"):
            return f"{label} design_skills outside the synced repo requires local execution"
        reason = _gui_file_blocker(str(Path(".agents/skills") / ref / "SKILL.md"), repo_resolved,
                                   f"{label} design_skills")
        if reason:
            return reason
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
    stage_vals = [v for f, v, _t in entries if f == "--stage" and v is not None]
    effective_stage = stage_vals[-1] if stage_vals else ("pr" if subcmd == "review" else "slice")
    cand_vals = [v for f, v, _t in entries if f == "--candidate-sha" and v is not None]
    candidate_sha = cand_vals[-1].strip() if cand_vals else None
    base_flag = "--base" if subcmd == "review" else "--review-base"
    base_vals = [v for f, v, _t in entries if f == base_flag and v is not None]
    explicit_base = (base_vals[-1].strip() or None) if base_vals else None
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


def _load_vm_profile(entries, repo: Path) -> tuple[dict | None, str | None]:
    """Load the effective profile and, for a merge review, its trusted source commit."""
    subcmd, stage, candidate_sha, explicit_base = _subcmd_and_stage(entries)
    if subcmd == "review" and candidate_sha is not None and stage == "merge":
        if not explicit_base or not _SHA_RE.fullmatch(explicit_base):
            raise ValueError("merge review requires a full SHA --base")
        try:
            from . import merge_gui
            policy_commit = merge_gui.policy_commit(_repo_profile_config(), repo, explicit_base)
            return repo_profile.load_merge_policy_profile(repo, policy_commit), policy_commit
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError(f"invalid merge base policy: {exc}") from exc
    try:
        return _repo_profile_data(repo), None
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid repo profile: {exc}") from exc


def _effective_changed_paths(
    repo: Path | None,
    subcmd: str,
    effective_stage: str,
    candidate_sha: str | None,
    explicit_base: str | None,
    profile: dict | None,
    *, pinned_base: str | None = None,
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
        if ((subcmd == "review" and not candidate_sha and effective_stage == "pr")
                or subcmd == "start"):
            base_ref = explicit_base or ((profile or {}).get("branch_base_ref") or None)
            base_sha = pinned_base or (
                repo_profile.resolve_merge_base(repo_resolved, base_ref, "HEAD") if base_ref else None
            )
            if not base_sha:
                return None
            from .verifiers.common import collect_changed_paths
            with integrations.review_git_env(repo_resolved) as env:
                paths = collect_changed_paths(repo_resolved, base_sha, env=env)
                proc = subprocess.run(
                    ["git", "--no-optional-locks", "-c", "core.quotePath=false",
                     "-C", str(repo_resolved), "status", "--porcelain=v1", "-z",
                     "--untracked-files=all"],
                    capture_output=True, env=env, timeout=30, check=False,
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
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _plan_write_scopes(plan: dict, task_id: str | None) -> list[str] | None:
    tasks = plan.get("tasks")
    if not task_id or not isinstance(tasks, list):
        return None
    matches = [task for task in tasks if isinstance(task, dict)
               and (task.get("task_id") or task.get("id")) == task_id]
    if len(matches) != 1 or not isinstance(paths := matches[0].get("write_paths"), list):
        return None
    scopes = []
    for path in paths:
        if not isinstance(path, str) or not path.strip() or "\0" in path:
            return None
        scope = PurePosixPath(path)
        if scope.is_absolute() or ".." in scope.parts:
            return None
        scopes.append(scope.as_posix())
    return scopes


def _policy_vm_inputs(policy, stage, changed_paths, write_scopes):
    from . import verification_policy
    from .verifiers.specs import normalize_verification_specs

    plan = verification_policy.build_plan(policy, stage=stage, changed_paths=changed_paths)
    commands = list(plan["test_commands"])
    specs = list(plan["verification_specs"])
    actions = policy["stages"][stage]
    if stage == "merge" and changed_paths is None:
        commands.extend(actions.get("documentation_test_commands", ()))
    matched = set(plan["matched_rules"])
    # Screen prospective rules individually. Combining their specs into the
    # current plan would create conflicts before the task has made a change.
    for rule in actions.get("rules", ()):
        if rule["name"] not in matched and any(
            repo_profile.might_match_write_scope(scope, rule["when_paths"]) for scope in write_scopes
        ):
            commands.extend(rule.get("test_commands", ()))
            specs.extend(normalize_verification_specs(raw_specs=rule.get("verifiers", [])))
    return commands, specs


def _repo_profile_blocker(
    repo: Path | None,
    *,
    profile: dict | None,
    stage: str,
    changed_paths: list[str] | None,
    write_scopes: list[str],
    explicit_specs: list[dict],
    staged_acceptance: bool,
) -> str | None:
    profile = profile or {}
    specs = list(explicit_specs)
    if (policy := profile.get("verification_policy")) is not None:
        try:
            commands, policy_specs = _policy_vm_inputs(policy, stage, changed_paths, write_scopes)
        except ValueError as exc:
            return f"invalid verification_policy: {exc}"
        if any(_looks_macos_specific(cmd) for cmd in commands):
            return "verification_policy macOS test_commands requires a local host"
        reason = _verify_spec_blocker(policy_specs, repo=repo, label="verification_policy", gui_inputs=False)
        if reason:
            return reason
        specs.extend(policy_specs)
    invariant_rules = profile.get("invariant_rules") or []
    if isinstance(invariant_rules, list):
        invariant_commands = []
        for rule in invariant_rules:
            if not isinstance(rule, dict) or rule.get("scope", "both") == "push":
                continue
            when_paths = rule.get("when_paths") or []
            commands = rule.get("commands") or []
            if not when_paths or not commands:
                continue
            applies = changed_paths is None or any(
                repo_profile.match_posix_glob(path, when_paths)
                for path in changed_paths if isinstance(path, str)
            ) or any(
                repo_profile.might_match_write_scope(scope, when_paths)
                for scope in write_scopes if isinstance(scope, str)
            )
            if applies:
                invariant_commands.extend(cmd for cmd in commands if isinstance(cmd, str))
        if any(_looks_macos_specific(cmd) for cmd in invariant_commands):
            return "repository invariant_rules macOS commands require a local host"
    gui_test = profile.get("gui_test") or {}
    gui_specs = [spec for spec in specs if spec.get("strategy") in ("gui-design", "gui-background")]
    for spec in gui_specs or [{}]:
        keys = ["artifact_path", "build_cmd", "launch_cmd"]
        if spec.get("strategy") != "gui-background":
            keys.append("design_skills")
        if spec.get("strategy") != "gui-design" and not staged_acceptance:
            keys.append("acceptance_plan_path")
        effective = {key: spec.get(key) or gui_test.get(key) for key in keys}
        reason = _verify_spec_blocker([effective], repo=repo, label="repo-profile gui_test")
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
            ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo), "rev-parse",
             "--verify", f"{ref}^{{commit}}"],
            capture_output=True, text=True, timeout=10, check=False,
            env=integrations.review_patch_env(repo_profile.clean_git_env()),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and _SHA_RE.fullmatch(sha) else None


def _prepare_run_inputs(entries, repo: Path, profile, merge_policy_commit,
                        verify_specs) -> tuple[dict, dict[str, str], str | None, dict[str, str]]:
    """Pin the run base, protected policy sources, and every ref needed by the VM."""
    subcmd, stage, _candidate_sha, explicit_base = _subcmd_and_stage(entries)
    head = _resolve_ref_sha(repo, "HEAD")
    if head is None:
        raise ValueError("cannot resolve HEAD locally for VM sync")
    refs: dict[str, str] = {}

    def pin(ref: str) -> str:
        ref = ref.strip()
        if ref not in refs:
            sha = _resolve_ref_sha(repo, ref)
            if sha is None:
                raise ValueError(f"cannot resolve base ref locally for VM sync: {ref}")
            refs[ref] = sha
        return refs[ref]

    used_ref = explicit_base
    if not used_ref and (subcmd == "review" or (subcmd == "start" and stage == "pr")):
        used_ref = (profile or {}).get("branch_base_ref")
    base = head
    used_ref_pinned = None
    if used_ref:
        used_ref_pinned = pin(used_ref)
        base = used_ref_pinned if merge_policy_commit else repo_profile.resolve_merge_base(repo, used_ref_pinned, head)
        if not base:
            raise ValueError(f"cannot resolve comparison base locally for VM sync: {used_ref}")
    if merge_policy_commit:
        pin(merge_policy_commit)

    canonical = repo_profile.resolve_canonical_repo_root(repo)
    trusted = spec_successors.base_profile(repo, base)
    operator = {}
    if trusted is None:
        config = _repo_profile_config()
        if any(config.state_dir.resolve().is_relative_to(root) for root in (repo, canonical)):
            raise ValueError("VM operator profile state must be outside the host checkout")
        trusted = repo_profile.load_operator_profile(config, canonical) or {}
        operator = {key: trusted[key] for key in ("branch_base_ref", "protected_spec_paths") if key in trusted}
    protected_refs = {}
    for policy in (profile, trusted):
        ref = (policy or {}).get("branch_base_ref")
        if ref and policy.get("protected_spec_paths"):
            sha = pin(ref)
            if not repo_profile.resolve_merge_base(repo, sha, head, strict=True):
                raise ValueError(f"cannot verify protected comparison base locally for VM sync: {ref}")
            protected_refs[ref.strip()] = sha

    spec_bases: dict[str, str] = {}
    for spec in verify_specs:
        if spec.get("review_base"):
            spec_ref = spec["review_base"].strip()
            spec_pinned = pin(spec_ref)
            if not repo_profile.resolve_merge_base(repo, spec_pinned, head):
                raise ValueError(f"cannot resolve review_base locally for VM sync: {spec_ref}")
            # Verification resolves merge-base(candidate, ref) at verification
            # time; preserve the ref's target commit rather than collapsing it
            # to the start-time merge-base.  The latter remains protected_base
            # for policy comparison and cannot move when the base is merged.
            spec_bases[spec_ref] = spec_pinned

    aliases = list(dict.fromkeys([*_repo_path_aliases(repo), *_repo_path_aliases(canonical)]))
    data = dict(head=head, profile=profile, protected_base=base, operator_profile=operator,
                base_refs=protected_refs, repo_aliases=aliases, merge_policy_commit=merge_policy_commit,
                merge_profile_digest=vm_context.digest(profile) if merge_policy_commit else None)
    return data, refs, used_ref_pinned if used_ref and not explicit_base else None, spec_bases


def _workspace_path_map(cfg):
    return {str(Path.home() / "Developer"): cfg.remote_workspaces_root,
            str(LOCAL_MACHINERY_ROOT.parent): cfg.remote_workspaces_root}


def _bind_vm_inputs(cfg, data, remote_repo):
    remote_repo = str(Path(remote_repo))
    path_map = _workspace_path_map(cfg)
    path_map.update(dict.fromkeys(data["repo_aliases"], remote_repo))
    return dict(data, repo=remote_repo, path_map=path_map,
                workspaces=cfg.remote_workspaces_root,
                profile=path_remap.remap_profile_paths(data["profile"], path_map))


def _effective_repo_value(entries, repo_raw: str | None, plan: dict) -> str | None:
    """Effective --repo for state_machine: explicit value or start plan project_root."""
    if isinstance(repo_raw, str) and repo_raw.strip():
        return repo_raw.strip()
    subcmd, _stage, _candidate, _base = _subcmd_and_stage(entries)
    if subcmd != "start":
        return None
    root = plan.get("project_root")
    if isinstance(root, str) and root.strip():
        return root.strip()
    return None


def _stage_base_blocker(
    subcmd: str,
    stage: str,
    *,
    candidate_sha: str | None,
    explicit_base: str | None,
    profile: dict | None,
    head: str | None,
    preview_policy: bool,
    explicit_stage: bool,
) -> str | None:
    """Mirror local Runner stage/base validation before any VM start."""
    if subcmd not in ("start", "review"):
        return None
    from . import verification_policy
    if stage not in verification_policy.STAGES:
        return f"invalid verification stage: {stage}"
    policy = (profile or {}).get("verification_policy")
    branch_base = (profile or {}).get("branch_base_ref")
    if subcmd == "start":
        if (explicit_stage or preview_policy) and policy is None:
            return "verification_policy_required"
        if stage == "merge":
            return "merge_stage_requires_review"
        if stage == "pr" and policy is not None and not (explicit_base or branch_base):
            return "review_base_required"
        return None
    if candidate_sha is not None:
        if stage != "merge":
            return "candidate_sha_requires_merge_stage"
        if not _SHA_RE.fullmatch(candidate_sha):
            return "merge_candidate_must_be_full_sha"
        if not explicit_base or not _SHA_RE.fullmatch(explicit_base):
            return "merge review requires a full SHA --base"
        if head is not None and candidate_sha != head:
            return "merge_requires_exact_clean_candidate"
        return None
    if stage == "merge" and not preview_policy:
        return "merge_requires_candidate_sha"
    if (explicit_stage or preview_policy) and policy is None:
        return "verification_policy_required"
    if not (explicit_base or branch_base):
        return "review_base_required"
    return None


def _dispatch_blocker_reason(
    argv: list[str], *, prepared=None, cfg=None,
) -> str | None:
    """Single VM-screening owner: returns why argv must not go to the VM.

    Shared by decide_dispatch (route local) and _validate_local_inputs
    (fail before billing the VM). Invalid --verify-spec/--plan JSON and
    VM-unsatisfiable copy_ignored_paths / GUI / submodule-adjacent
    declarations are all screened here before any VM start.
    """
    entries = _upload_arguments(argv)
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

    staged = {}
    plan = {}
    if vals.get("--plan"):
        staged["--plan"] = _read_staged_bytes(Path(vals["--plan"][-1]).expanduser())
        try:
            plan = json.loads(staged["--plan"].decode("utf-8"))
        except ValueError as exc:
            return f"invalid JSON in staged input --plan: {exc}"
        if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
            return "invalid --plan: expected an object with a tasks list"
    task_id = vals.get("--task-id", [None])[-1]
    if _plan_requires_macos(plan, task_id):
        return "plan requires macOS"
    repo_raw = _effective_repo_value(entries, vals.get("--repo", [None])[-1], plan)
    repo = Path(repo_raw).expanduser().resolve() if repo_raw else None
    if repo is not None and repo.is_dir() and _repo_has_submodules(repo):
        return "repository has Git submodules"
    if repo is not None and (repo / ".git").exists():
        try:
            sparse_omitted = integrations.sparse_checkout_omitted_paths(str(repo))
        except (OSError, subprocess.SubprocessError):
            return "cannot inspect sparse checkout for VM transfer"
        if sparse_omitted:
            return "sparse checkout omits tracked files that cannot be reproduced on the VM"
        try:
            filemode_reason = _worktree_filemode_blocker(repo)
        except (OSError, ValueError, subprocess.SubprocessError):
            return "cannot inspect tracked file modes for VM transfer"
        if filemode_reason:
            return filemode_reason
    head = _resolve_ref_sha(repo, "HEAD") if repo is not None and (repo / ".git").exists() else None
    if head and prepared is not None:
        prepared["git_snapshot"] = _vm_policy_snapshot(repo, head)
    subcmd, effective_stage, candidate_sha, explicit_base = _subcmd_and_stage(entries)
    verify_gui_background = "--verify-gui-background" in flags
    verify_gui_design = "--verify-gui-design" in flags
    if artifact and not (verify_gui_background or verify_gui_design):
        reason = _gui_file_blocker(artifact, repo, "--gui-artifact-path", artifact=True,
                                   generated=bool(vals.get("--gui-build-cmd", [None])[-1]))
        if reason:
            return reason
    if vals.get("--gui-design-skill") and not verify_gui_design:
        reason = _design_skills_blocker(vals["--gui-design-skill"], repo, label="--gui-design-skill")
        if reason:
            return reason
    specs = []
    normalized_specs = []
    has_verifier_inputs = bool(
        vals.get("--verify-spec") or vals.get("--verify-role")
        or vals.get("--test-cmd") or vals.get("--verify-egm-docs")
        or any(f in flags for f in (
            "--verify-deep-code", "--verify-code-test", "--verify-gui-background",
            "--verify-gui-design", "--verify-gui-external", "--verify-gui-live",
        ))
    )
    if has_verifier_inputs:
        try:
            specs, normalized_specs = _load_verify_spec_snapshot(
                vals.get("--verify-spec", [None])[-1],
                verify_roles=vals.get("--verify-role"),
                verify_deep_code="--verify-deep-code" in flags,
                verify_code_test="--verify-code-test" in flags,
                test_commands=vals.get("--test-cmd"),
                copy_ignored_paths=vals.get("--copy-ignored-path"),
                verify_egm_docs=vals.get("--verify-egm-docs"),
                egm_preset=vals.get("--egm-preset", ["light"])[-1],
                verify_gui_external="--verify-gui-external" in flags,
                verify_gui_background=verify_gui_background,
                verify_gui_live="--verify-gui-live" in flags,
                verify_gui_design=verify_gui_design,
                gui_design_skills=vals.get("--gui-design-skill"),
                gui_backend=vals.get("--gui-backend", ["auto"])[-1],
                gui_artifact_path=artifact, gui_build_cmd=vals.get("--gui-build-cmd", [None])[-1],
                gui_launch_cmd=vals.get("--gui-launch-cmd", [None])[-1],
                review_base=explicit_base,
            )
        except (ValueError, OSError) as exc:
            return f"invalid --verify-spec: {exc}"
        reason = _verify_spec_blocker(normalized_specs, repo=repo, gui_inputs=False)
        if reason:
            return reason
    profile = None
    changed_paths = None
    write_scopes = []
    if repo_raw:
        try:
            profile, policy_commit = _load_vm_profile(entries, repo)
        except ValueError as exc:
            return str(exc)
        reason = _stage_base_blocker(
            subcmd, effective_stage, candidate_sha=candidate_sha,
            explicit_base=explicit_base, profile=profile, head=head,
            preview_policy="--preview-policy" in flags, explicit_stage="--stage" in flags,
        )
        if reason:
            return reason
        pinned_base = None
        if (repo / ".git").exists():
            try:
                data, refs, injected, spec_base_map = _prepare_run_inputs(
                    entries, repo, profile, policy_commit, normalized_specs,
                )
                if head != data["head"]:
                    raise ValueError("local HEAD changed during VM screening")
                data["repo_aliases"] = list(dict.fromkeys([*data["repo_aliases"], *_repo_path_aliases(repo_raw)]))
                if cfg is not None:
                    placeholder = f"{cfg.remote_worktrees_root}/task-{'x' * 16}.{'x' * 8}"
                    handoff = _bind_vm_inputs(cfg, data, placeholder)
                    vm_context.validate(handoff, Path(placeholder), data["head"])
                    # Leave room below Linux's per-argument limit for quoting and argv.
                    if len(shlex.quote(vm_context.encode(handoff))) > 65536:
                        raise ValueError("VM run profile is too large to preserve in the SSH handoff")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return str(exc)
            pinned_base = data["protected_base"]
            if prepared is not None:
                prepared.update(data=data, refs=refs, injected=injected,
                                spec_base_map=spec_base_map, repo=repo)
        changed_paths = _effective_changed_paths(
            repo, subcmd, effective_stage, candidate_sha, explicit_base, profile,
            pinned_base=pinned_base,
        )
        if subcmd == "start":
            scopes = _plan_write_scopes(plan, task_id)
            if scopes is None:
                if "--plan" in staged:
                    return "cannot determine the selected task's write paths"
                changed_paths = None
            else:
                write_scopes = scopes
    else:
        reason = _stage_base_blocker(
            subcmd, effective_stage, candidate_sha=candidate_sha,
            explicit_base=explicit_base, profile=profile, head=head,
            preview_policy="--preview-policy" in flags, explicit_stage="--stage" in flags,
        )
        if reason:
            return reason
    reason = _repo_profile_blocker(
        repo, profile=profile, stage=effective_stage, changed_paths=changed_paths,
        write_scopes=write_scopes, explicit_specs=normalized_specs,
        staged_acceptance=bool(vals.get("--acceptance-plan")),
    )
    if reason:
        return reason
    if prepared is not None:
        for flag, value, _ in entries:
            if flag in _STAGED_FILE_FLAGS - {"--verify-spec", "--plan"}:
                staged[flag] = _read_staged_bytes(Path(value).expanduser())
        prepared.update(local_repo=repo_raw, staged=staged, plan=plan, specs=specs,
                        normalized_specs=normalized_specs)
    if cfg is not None and prepared is not None and (
            not prepared.get("local_repo") or prepared.get("data")):
        prepared["entries"] = entries
        try:
            _validate_remote_command_budget(cfg, prepared)
        except (OSError, ValueError) as exc:
            return str(exc)
    return None


_ORIGIN_RE = re.compile(r"(?:https://|ssh://git@|git@)[A-Za-z0-9.-]+[/:][A-Za-z0-9._/-]+")


def _valid_git_origin(origin: str | None) -> bool:
    """Strict credential-free HTTPS/Git-SSH origin (single owner)."""
    return bool(origin) and re.fullmatch(_ORIGIN_RE, origin.strip()) is not None


_HOST_DELIVERY_COMMANDS = frozenset({
    "deliver", "adopt-verification", "ownership", "merge-verified",
    "inspect-prepush", "hold-prepush", "adopt-prepush", "inspect-timeout", "adopt-timeout",
    "inspect-reviewed-failure", "adopt-reviewed-repair",
})


def _host_only_delivery(argv, local_db, environ):
    """Honor the existing host ledger even if the VM is explicitly selected."""
    command = next(iter(_cli_positionals(argv)), "")
    if command in _HOST_DELIVERY_COMMANDS:
        return True
    if command not in ("approve", "resume", "cancel"):
        return False
    flags = {name for name, _, _ in _tokenize_cli_args(argv)}
    if (flags & {"--db", "--state-dir", "--owner-session", "--takeover", "--detached",
                 "--confirm-recheck", "--approval-kind", "--expected-tests"}
            or environ.get("OMB_RUNNER_DB") or environ.get("OMB_RUNNER_STATE_DIR")):
        return True
    run_id = _extract_opt_value(argv, "--run-id")
    return bool(run_id and _run_id_in_sqlite(local_db, run_id))


def decide_dispatch(
    argv: list[str],
    *,
    remote_cfg: RemoteVmConfig | None = None,
    local_db: Path = LOCAL_RUNNER_DB,
    mirror_db: Path = LOCAL_MIRROR_DB,
    env: dict[str, str] | None = None,
    repo_has_remote_fn=None,
    pin_mirror=None,
    prepared: dict | None = None,
) -> tuple[str, list[str]]:
    """Return (target, cleaned_argv) where target is 'local', 'vm', or 'mirror_local'."""
    cfg = remote_cfg or load_remote_config()
    environ = env if env is not None else os.environ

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

    if _host_only_delivery(cleaned, local_db, environ):
        if forced in ("vm", "local") and next(iter(_cli_positionals(cleaned)), "") == "deliver":
            existing_flags = {f for f, _v, _t in _tokenize_cli_args(cleaned) if f}
            if not (existing_flags & {"--exec-target", "--vm", "--local"}):
                cleaned.extend(["--exec-target", forced])
        return "local", cleaned
    if forced is not None:
        return forced, cleaned
    env_target = (environ.get("OMB_EXEC_TARGET") or "auto").strip().lower()
    if env_target == "local":
        return "local", cleaned
    if env_target == "vm":
        return "vm", cleaned
    try:
        cfg.require_target()
    except ValueError:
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
        # Work items live in the host DB. Only an explicit VM target can
        # select a separate VM-local registry.
        if "--work-item-id" in cleaned_flags:
            return "local", cleaned
        snapshot = {}
        try:
            repo = _validate_local_inputs(_upload_arguments(cleaned), prepared=snapshot, cfg=cfg)
        except (OSError, ValueError, subprocess.SubprocessError):
            return "local", cleaned
        task_id = _extract_opt_value(cleaned, "--task-id")
        if task_id and any(
            isinstance(task, dict) and (task.get("task_id") or task.get("id")) == task_id
            and task.get("work_item_id") is not None
            for task in snapshot.get("plan", {}).get("tasks", [])
        ):
            return "local", cleaned
        if not repo or (repo_has_remote_fn is not None and not repo_has_remote_fn(repo)):
            return "local", cleaned
        if prepared is not None:
            prepared.update(snapshot)
        return "vm", cleaned

    return "local", cleaned


def _shared_state_locks_source() -> str:
    """Embed the single lock-policy owner so remote python -I guards run standalone."""
    return Path(state_locks.__file__).read_text(encoding="utf-8") + "\n"


_ADMISSION_GUARD_SCRIPT = _shared_state_locks_source() + (
    "import signal, subprocess, sys\n"
    "mode, lock, activity = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "state_dir = os.path.dirname(os.path.dirname(lock))\n"
    "try:\n"
    "    fd = open_admission_lock(state_dir, create=True)\n"
    "except OSError as exc:\n"
    "    sys.stderr.write(str(exc) + '\\n'); sys.exit(1)\n"
    "fcntl.flock(fd, fcntl.LOCK_SH)\n"
    "if admission_shutdown_pending(fd):\n"
    "    sys.stderr.write('vm_shutdown_pending\\n'); sys.exit(75)\n"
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
    try:
        root_resolved = root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("unsupported or sensitive untracked input; use --local") from exc
    for raw in paths.split(b"\0"):
        if not raw:
            continue
        rel = Path(os.fsdecode(raw))
        path = root_resolved / rel
        try:
            resolved = path.resolve()
            if (rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts
                    or resolved != path or not resolved.is_relative_to(root_resolved)):
                raise ValueError("unsupported or sensitive untracked input; use --local")
            mode = path.lstat().st_mode
        except (OSError, RuntimeError) as exc:
            raise ValueError("unsupported or sensitive untracked input; use --local") from exc
        if (not stat.S_ISREG(mode) or stat.S_IMODE(mode) & ~0o777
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


# Admission keeps umask 077 for the checkout and its directories. The policy
# snapshot includes all untracked file permission bits, and not every remote
# tar honors -p. Restore ordinary modes only on files we just created.
_RESTORE_UNTRACKED = """\
import os, shutil, sys, tarfile
from pathlib import Path

root = Path(sys.argv[1]).resolve(strict=True)
written = {}
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
    for member in archive:
        rel = Path(member.name)
        dest = root / rel
        if (rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts
                or dest.resolve() != dest or member.mode & ~0o777):
            raise ValueError("unsupported untracked member")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if member.isreg():
            with archive.extractfile(member) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
                out.flush()
                os.fchmod(out.fileno(), member.mode)
                os.utime(out.fileno(), (member.mtime, member.mtime))
        elif member.islnk() and member.linkname in written:
            os.link(written[member.linkname], dest)
        else:
            raise ValueError("unsupported untracked member type")
        written[member.name] = dest
"""


def _local_git(local_dir: Path, *args, env=None, stderr=None):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(local_dir), *args],
        timeout=120, stderr=stderr,
        env=env or integrations.review_patch_env(repo_profile.clean_git_env()))


def _repo_has_submodules(local_dir: Path, *, strict: bool = False) -> bool:
    """True when the index or HEAD tracks any Git submodule (mode 160000)."""
    env = integrations.review_patch_env(repo_profile.clean_git_env())
    for git_args in (("ls-files", "--stage", "-z"), ("ls-tree", "-r", "-z", "HEAD")):
        try:
            proc = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(local_dir), *git_args],
                capture_output=True, timeout=120, check=False, env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            if strict:
                raise ValueError("cannot inspect repository submodules; use --local") from exc
            return False
        if proc.returncode != 0:
            if strict:
                raise ValueError("cannot inspect repository submodules; use --local")
            continue
        if any(entry.startswith(b"160000 ") for entry in proc.stdout.split(b"\0")):
            return True
    return False


def _worktree_filemode_blocker(repo: Path) -> str | None:
    """Reject tracked executable-bit drift hidden by core.fileMode=false.

    Git's index-to-worktree diff omits executable-bit changes when
    core.fileMode=false, so VM transfer cannot reproduce them even though the
    checkout looks clean to policy_snapshot. Only ordinary tracked regular
    files with a stage-0 100644/100755 index entry are checked against their
    actual lstat executable bit; absent/omitted paths, symlinks, gitlinks,
    nonregular paths, and unmerged stages keep existing Git semantics. With
    core.fileMode=true these differences are representable in the working
    patch, so they remain allowed.
    """
    env = integrations.review_patch_env(repo_profile.clean_git_env())
    git_cmd = ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo)]
    try:
        proc = subprocess.run(
            [*git_cmd, "config", "--bool", "--get", "core.fileMode"],
            env=env, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot inspect core.fileMode for VM transfer") from exc
    if proc.returncode == 1:
        return None  # default is true
    if proc.returncode != 0:
        raise ValueError("cannot inspect core.fileMode for VM transfer")
    if proc.stdout.strip() != b"false":
        return None
    try:
        entries = subprocess.check_output(
            [*git_cmd, "ls-files", "--stage", "-z"], env=env, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot inspect tracked file modes for VM transfer") from exc
    root = os.fsencode(repo)
    verified_dirs: set[bytes] = set()

    def parents_are_directories(path: bytes) -> bool:
        prefix = b""
        for part in path.split(b"/")[:-1]:
            prefix = prefix + b"/" + part if prefix else part
            if prefix in verified_dirs:
                continue
            try:
                parent = os.lstat(os.path.join(root, prefix))
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise ValueError("cannot inspect tracked file modes for VM transfer") from exc
            if not stat.S_ISDIR(parent.st_mode):
                return False
            verified_dirs.add(prefix)
        return True

    for entry in entries.split(b"\0"):
        if not entry:
            continue
        meta, sep, path = entry.partition(b"\t")
        fields = meta.split()
        if not sep or not path or len(fields) != 3:
            raise ValueError("cannot inspect tracked file modes for VM transfer")
        mode, _oid, stage = fields
        if stage != b"0" or mode not in (b"100644", b"100755"):
            continue
        if not parents_are_directories(path):
            continue
        try:
            info = os.lstat(os.path.join(root, path))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError("cannot inspect tracked file modes for VM transfer") from exc
        if not stat.S_ISREG(info.st_mode):
            continue
        if bool(info.st_mode & stat.S_IXUSR) != (mode == b"100755"):
            return (
                "tracked executable mode differs from the index while "
                "core.fileMode=false and cannot be reproduced on the VM: "
                f"{os.fsdecode(path)}"
            )
    return None


def _validate_local_repo(local_repo_path: str) -> tuple[Path, str, str, bytes]:
    """Single local-repo validation owner shared by pre-start and sync.

    Returns (root, HEAD, origin, untracked NUL-list). Validates repository
    root, credential-free origin, HEAD, and untracked-input sensitivity --
    but never builds/compresses the untracked archive (sync builds it once).
    """
    try:
        local_dir = Path(local_repo_path).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot resolve repository path: {local_repo_path}") from exc
    if not local_dir.is_dir():
        raise FileNotFoundError(f"Repository path not found: {local_dir}")
    try:
        toplevel = _local_git(
            local_dir, "rev-parse", "--show-toplevel", stderr=subprocess.DEVNULL,
        ).rstrip(b"\n")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Repository path is not a readable Git worktree: {local_dir}") from exc
    if Path(os.fsdecode(toplevel)).resolve() != local_dir:
        raise ValueError("sync requires the repository root")
    try:
        origin = _local_git(
            local_dir, "remote", "get-url", "origin", stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ValueError("missing origin: expected a credential-free HTTPS or Git SSH origin") from exc
    if not _valid_git_origin(origin):
        raise ValueError("expected a credential-free HTTPS or Git SSH origin")
    try:
        head = _local_git(
            local_dir, "rev-parse", "--verify", "HEAD", stderr=subprocess.DEVNULL,
        ).decode().strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot resolve local HEAD for VM transfer; use --local") from exc
    if not head:
        raise ValueError("cannot resolve local HEAD for VM transfer; use --local")
    # Git submodules (160000 gitlinks) cannot be reproduced by the detached
    # worktree sync: clean ones vanish silently, dirty ones break patch
    # application on the VM. Fail closed before billing, like other inputs.
    if _repo_has_submodules(local_dir, strict=True):
        raise ValueError("repository has Git submodules; use --local")
    try:
        sparse_omitted = integrations.sparse_checkout_omitted_paths(str(local_dir))
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot inspect sparse checkout for VM transfer; use --local") from exc
    if sparse_omitted:
        raise ValueError("sparse checkout omits tracked files that cannot be reproduced on the VM; use --local")
    try:
        filemode_reason = _worktree_filemode_blocker(local_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot inspect tracked file modes for VM transfer; use --local") from exc
    if filemode_reason:
        raise ValueError(f"{filemode_reason}; use --local")
    try:
        others = _local_git(
            local_dir, "ls-files", "--others", "--exclude-standard", "-z",
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot inspect untracked inputs for VM transfer; use --local") from exc
    if others:
        _validate_untracked_paths(local_dir, others)
    return local_dir, head, origin, others


_LOCK_SCRIPT = _shared_state_locks_source() + (
    "import signal, subprocess, sys\n"
    "try:\n"
    "    fd = open_regular_lock(sys.argv[1], create=True)\n"
    "except OSError as exc:\n"
    "    sys.stderr.write(str(exc) + '\\n'); sys.exit(1)\n"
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


def _vm_policy_snapshot(repo: str | Path, head: str) -> str | None:
    """Include the tracked bytes read by tools, even when Git normalizes them."""
    root = Path(repo).resolve()
    policy = integrations.policy_snapshot(str(root), head)
    if not policy:
        return None
    digest = hashlib.sha256(policy.encode("ascii"))
    checked_parents = set()
    try:
        entries = subprocess.check_output(
            ["git", "--no-optional-locks", "-C", str(root), "ls-files", "--cached", "-z"],
            env=integrations.review_patch_env(repo_profile.clean_git_env()), timeout=30,
        )
        for name in entries.split(b"\0"):
            if not name:
                continue
            digest.update(name + b"\0")
            path = root / os.fsdecode(name)
            if path.parent not in checked_parents:
                if path.parent.resolve() != path.parent:
                    return None
                checked_parents.add(path.parent)
            try:
                mode = path.lstat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                digest.update(b"absent")
                continue
            if stat.S_ISREG(mode):
                digest.update(b"file" + integrations.sha256_file(path, no_follow=True).encode("ascii"))
            elif stat.S_ISLNK(mode):
                digest.update(b"link" + hashlib.sha256(os.fsencode(os.readlink(path))).digest())
            else:
                return None
        return digest.hexdigest()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def sync_repo_to_vm(cfg: RemoteVmConfig, ip: str, local_repo_path: str,
                    preserve_refs=(), *, screened_repo=None) -> str:
    """Create an isolated detached checkout, including deletions and the separate index.

    ``preserve_refs`` are base refs (or resolved SHAs) the VM run may
    resolve -- CLI --base/--review-base, per-spec review_base, and the
    repo-profile branch_base_ref. Their commits are bundled into the
    mirror even when absent from origin, so the VM resolves exactly
    the local commits instead of a stale mirror head or a drifted
    origin/<branch>.
    """
    cfg.require_target()
    local_repo = _validate_local_repo(local_repo_path)
    local_dir, head, origin, others = local_repo
    if screened_repo is not None and local_repo != screened_repo[0]:
        raise ValueError("local repository changed after VM screening; use --local")
    preserve_shas: list[str] = []
    for ref in preserve_refs:
        sha = _resolve_ref_sha(local_dir, str(ref))
        if sha is None:
            raise ValueError(f"cannot resolve base ref locally for VM sync: {ref}")
        if sha not in preserve_shas:
            preserve_shas.append(sha)

    def git(*args, env=None):
        return _local_git(local_dir, *args, env=env)

    snapshot = _vm_policy_snapshot(local_dir, head)
    if not snapshot:
        raise ValueError("cannot fingerprint local checkout")
    if screened_repo is not None and snapshot != screened_repo[1]:
        raise ValueError("local checkout changed after VM screening; use --local")
    with integrations.review_git_env(local_dir) as env:
        command = integrations.canonical_git_diff_cmd(local_dir, "--binary", patch=True)
        env = integrations.review_patch_env(env)
        staged = subprocess.check_output([*command, "--cached", head, "--"], env=env, timeout=30)
        working = subprocess.check_output([*command, "--"], env=env, timeout=30)
    untracked = _untracked_archive(local_dir, others) if others else None
    if _vm_policy_snapshot(local_dir, head) != snapshot:
        raise ValueError("local checkout changed during VM transfer preparation; use --local")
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
    all_shas = list(dict.fromkeys([head, *preserve_shas]))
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
            local_git_env = integrations.review_patch_env(repo_profile.clean_git_env())
            subprocess.check_call(
                ["git", "init", "--bare", "--quiet", f"--object-format={obj_fmt}", str(bundle_repo)],
                env=local_git_env, timeout=30,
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
                    env=local_git_env, timeout=120,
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
                    env=local_git_env, timeout=10, check=False,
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
    # Even a commit already present in the mirror may become unreachable when
    # origin moves. Retain each comparison commit for later timer/approval runs.
    updates = "".join(f"update refs/omb-vm-base/{sha} {sha}\n" for sha in preserve_shas)
    pin = f"printf '%s' {shlex.quote(updates)} | git -C {mirror} update-ref --stdin; " if updates else ""
    _remote_checked(cfg, ip, locked(f"{pin}git -C {mirror} worktree add --quiet --detach {target} {head}"))
    if staged:
        _remote_checked(cfg, ip, f"git -C {target} apply --index --whitespace=nowarn -", staged)
    if working:
        _remote_checked(cfg, ip, f"git -C {target} apply --whitespace=nowarn -", working)
    if untracked:
        restore = shlex.join(["python3", "-I", "-B", "-c", _RESTORE_UNTRACKED, target])
        _remote_checked(cfg, ip, restore, untracked)
    check = f"from omb_runner.remote_vm import _vm_policy_snapshot; print(_vm_policy_snapshot({target!r}, {head!r}))"
    verified = _remote_checked(cfg, ip, f"PYTHONPATH={cfg.remote_machinery_root}/runner/src python3 -B -P -c {shlex.quote(check)}")
    if verified != snapshot:
        raise RuntimeError("VM checkout does not match local inputs")
    # Sparse omissions are intentionally absent from policy_snapshot, so a
    # checkout can become sparse during the transfer while the fingerprint
    # still matches. Re-check both sides after all writes and before success
    # so the model never starts on divergent local/remote trees.
    try:
        local_sparse_omitted = integrations.sparse_checkout_omitted_paths(str(local_dir))
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot inspect sparse checkout after VM transfer; use --local") from exc
    if local_sparse_omitted:
        raise ValueError("sparse checkout omits tracked files that cannot be reproduced on the VM after transfer; use --local")
    sparse_check = (
        "from omb_runner.integrations import sparse_checkout_omitted_paths; "
        f"print(len(sparse_checkout_omitted_paths({target!r})))"
    )
    remote_sparse = _remote_checked(
        cfg, ip,
        f"PYTHONPATH={cfg.remote_machinery_root}/runner/src python3 -B -P -c {shlex.quote(sparse_check)}",
    ).strip()
    if remote_sparse != "0":
        raise ValueError("sparse checkout on the VM omits tracked files that cannot be reproduced after transfer; use --local")
    try:
        filemode_reason = _worktree_filemode_blocker(local_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot inspect tracked file modes for VM transfer; use --local") from exc
    if filemode_reason:
        raise ValueError(f"{filemode_reason}; use --local")
    if _vm_policy_snapshot(local_dir, head) != snapshot:
        raise RuntimeError("VM checkout does not match local inputs")
    return target


def _rewrite_staged_json(snapshot, path_map, flag, base_sha_map) -> bytes:
    data = copy.deepcopy(snapshot)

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
            path_remap.remap_verifier_spec(spec, path_map, base_sha_map)
    return json.dumps(data, ensure_ascii=True).encode("utf-8")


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
        if flag_or_none in _VALUE_TAKING_FLAGS and value is None:
            raise ValueError(f"missing value for {flag_or_none}")
        val = value if value is not None else ""
        if flag_or_none in uploads:
            if not val:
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
    prepared: dict | None = None,
    cfg: RemoteVmConfig | None = None,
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
    snapshot = {} if prepared is None else prepared
    if any(flag is not None and flag not in _KNOWN_FLAGS for flag, _, _ in inputs):
        raise ValueError("unknown VM input option; use --local")
    flat: list[str] = [tok for _f, _v, toks in inputs for tok in toks]
    reason = _dispatch_blocker_reason(flat, prepared=snapshot, cfg=cfg)
    if reason is not None:
        raise ValueError(f"{reason}; use --local")
    local_repo = snapshot["local_repo"]
    if local_repo:
        repo_info = _validate_local_repo(local_repo)
        repo, head, _, _ = repo_info
        git_snapshot = snapshot.get("git_snapshot")
        if (not git_snapshot or head != snapshot["data"]["head"]
                or _vm_policy_snapshot(repo, head) != git_snapshot):
            raise ValueError("cannot preserve VM repository inputs; use --local")
        snapshot["screened_repo"] = repo_info, git_snapshot
    else:
        subcmd, _, _, base = _subcmd_and_stage(inputs)
        if base or any(s.get("review_base") for s in snapshot["normalized_specs"]):
            raise ValueError("base ref on the VM requires --repo to sync the base commit; use --local")
        if subcmd == "start" and "--plan" in snapshot["staged"]:
            raise ValueError("start plan has no repository to sync; use --local")
    snapshot["entries"] = inputs
    return local_repo


def _entry_with_value(flag: str, value: str, original: list[str]) -> list[str]:
    if len(original) == 1 and "=" in original[0]:
        return [f"{flag}={value}"]
    return [flag, value]


def _preflight_remote_repo(cfg: RemoteVmConfig) -> str:
    """Placeholder with the exact byte shape of a synced VM worktree path."""
    return f"{cfg.remote_worktrees_root}/task-{'x' * 16}.{'x' * 8}"


def _preflight_remote_stage_dir() -> str:
    """Worst-case-quoting stand-in for any bounded VM staging directory.

    Each quote expands 5x under shlex.quote, so a full PATH_MAX-length string
    of quotes bounds both the unknown filename length and its shell escaping.
    """
    return "'" * _MAX_REMOTE_STAGE_DIR_BYTES


def _remote_omb_staged_file(stage_dir: str, idx: int, local_value: str) -> str:
    return f"{stage_dir}/{idx}-{Path(local_value).name}"


def _rewrite_remote_omb_args(
    cfg: RemoteVmConfig,
    prepared: dict,
    *,
    remote_repo: str | None,
    stage_dir: str | None,
) -> tuple[list[str], dict[str, str], str]:
    """Pure argument rewrite shared by preflight budgeting and VM transport."""
    inputs = prepared["entries"]
    if prepared.get("local_repo"):
        data = _bind_vm_inputs(cfg, prepared["data"], remote_repo)
        path_map = data["path_map"]
        handoff = f"export {vm_context.ENV}={shlex.quote(vm_context.encode(data))}; "
    else:
        path_map = _workspace_path_map(cfg)
        handoff = ""
    base_sha_map = prepared.get("refs", {})
    subcmd, _, _, _ = _subcmd_and_stage(inputs)
    inject_base_flag = "--base" if subcmd == "review" else "--review-base"
    rewritten: list[str] = []
    for idx, (matched_flag, val, original) in enumerate(inputs):
        if matched_flag == "--repo" and remote_repo:
            rewritten.extend(["--repo", remote_repo])
            continue
        if matched_flag in _STAGED_FILE_FLAGS:
            if stage_dir is None:
                raise ValueError("missing VM staging directory")
            rewritten.extend([
                matched_flag,
                _remote_omb_staged_file(stage_dir, idx, val),
            ])
            continue
        if matched_flag in ("--test-cmd", "--gui-build-cmd", "--gui-launch-cmd"):
            rewritten.extend(_entry_with_value(matched_flag, _remap_command(val, path_map), original))
            continue
        if matched_flag in ("--gui-artifact-path", "--gui-design-skill"):
            rewritten.extend(_entry_with_value(matched_flag, _remap_path(val, path_map), original))
            continue
        if matched_flag == inject_base_flag and prepared.get("data") and val.strip() in base_sha_map:
            rewritten.extend(_entry_with_value(matched_flag, base_sha_map[val.strip()], original))
            continue
        rewritten.extend(original)

    extra: list[str] = []
    if remote_repo and not any(flag == "--repo" for flag, _, _ in inputs):
        extra.extend(["--repo", remote_repo])
    injected_base_sha = prepared.get("injected")
    if injected_base_sha:
        extra.extend([inject_base_flag, injected_base_sha])
    if extra:
        try:
            sep_idx = rewritten.index("--")
        except ValueError:
            sep_idx = len(rewritten)
        rewritten[sep_idx:sep_idx] = extra
    return rewritten, path_map, handoff


def _build_remote_omb_command(
    cfg: RemoteVmConfig,
    prepared: dict,
    *,
    remote_repo: str | None,
    stage_dir: str | None,
) -> tuple[str, list[str], dict[str, str]]:
    """Build the single SSH remote-command argument and return rewrite info."""
    rewritten, path_map, handoff = _rewrite_remote_omb_args(
        cfg, prepared, remote_repo=remote_repo, stage_dir=stage_dir,
    )
    remote_cmd = (
        f'export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin"; '
        f"export OMB_REMOTE_MACHINERY_ROOT={shlex.quote(cfg.remote_machinery_root)}; "
        + handoff
        + f"{shlex.quote(cfg.remote_runner_bin)} "
        + " ".join(shlex.quote(a) for a in rewritten)
    )
    return remote_cmd, rewritten, path_map


def _check_remote_command_bytes(remote_cmd: str) -> None:
    """Reject a remote command exceeding Linux's NUL-inclusive argv budget."""
    if len(remote_cmd.encode("utf-8")) + 1 > _MAX_SSH_COMMAND_BYTES:
        raise ValueError("VM command is too large for the SSH transport")


def _validate_remote_command_budget(cfg: RemoteVmConfig, prepared: dict) -> None:
    """Preflight the complete final SSH command before any VM side effect."""
    remote_repo = _preflight_remote_repo(cfg) if prepared.get("local_repo") else None
    has_staged = any(
        flag in _STAGED_FILE_FLAGS for flag, _, _ in prepared["entries"]
    )
    remote_cmd, _rewritten, _path_map = _build_remote_omb_command(
        cfg,
        prepared,
        remote_repo=remote_repo,
        stage_dir=_preflight_remote_stage_dir() if has_staged else None,
    )
    _check_remote_command_bytes(remote_cmd)


def run_remote_omb(cfg: RemoteVmConfig, args: list[str]) -> int:
    if _host_only_delivery(args, LOCAL_RUNNER_DB, os.environ):
        print("PR ownership and local delivery checkpoints must stay on the host", file=sys.stderr)
        return 2
    cfg.require_target()
    if _has_cli_flag(args, "--selector-state"):
        raise ValueError("use VM default selector state or run locally")
    prepared = {}
    _validate_local_inputs(_upload_arguments(args), prepared=prepared, cfg=cfg)
    return _run_prepared_remote_omb(cfg, prepared)


def _run_prepared_remote_omb(cfg: RemoteVmConfig, prepared: dict) -> int:
    inputs = prepared["entries"]
    local_repo = prepared["local_repo"]
    base_sha_map = prepared.get("refs", {})
    spec_base_map = prepared.get("spec_base_map", {})
    ip = ensure_vm_running(cfg)

    remote_repo = None
    if local_repo:
        data_head = prepared["data"]["head"] if prepared.get("data") else None
        protected_base = prepared["data"]["protected_base"] if prepared.get("data") else None
        preserve_refs = tuple(dict.fromkeys([
            *base_sha_map.values(),
            *([protected_base] if protected_base and protected_base != data_head else []),
            *spec_base_map.values(),
        ]))
        remote_repo = sync_repo_to_vm(cfg, ip, str(prepared["repo"]),
                                      preserve_refs=preserve_refs,
                                      screened_repo=prepared["screened_repo"])

    staging_local = Path(tempfile.mkdtemp(prefix="omb-vm-stage-"))
    remote_stage_dir: str | None = None

    try:
        if any(flag in _STAGED_FILE_FLAGS for flag, _, _ in inputs):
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

        remote_cmd, rewritten, path_map = _build_remote_omb_command(
            cfg, prepared, remote_repo=remote_repo, stage_dir=remote_stage_dir,
        )
        # Defense in depth: preflight already rejected oversized commands.
        _check_remote_command_bytes(remote_cmd)

        for idx, (matched_flag, val, _original) in enumerate(inputs):
            if matched_flag not in _STAGED_FILE_FLAGS:
                continue
            if matched_flag == "--verify-spec":
                payload = _rewrite_staged_json(prepared["specs"], path_map, matched_flag, spec_base_map)
            elif matched_flag == "--plan":
                payload = _rewrite_staged_json(prepared["plan"], path_map, matched_flag, base_sha_map)
            else:
                payload = prepared["staged"][matched_flag]
            if remote_stage_dir is None:
                raise ValueError("missing VM staging directory")
            remote_file = _remote_omb_staged_file(remote_stage_dir, idx, val)
            _remote_checked(cfg, ip, f"umask 077; cat > {shlex.quote(remote_file)}", payload)

        rewritten_entries = _tokenize_cli_args(rewritten)
        rewritten_positionals = [v for f, v, _t in rewritten_entries if f is None and v]
        rewritten_flags = {f for f, _v, _t in rewritten_entries if f}
        use_tty = bool(rewritten_positionals and rewritten_positionals[0] == "watch"
                       or (rewritten_flags & {"--watch", "-w"})) and sys.stdin.isatty() and sys.stdout.isatty()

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
            prepared = {}
            target, clean_argv = decide_dispatch(rest, remote_cfg=cfg, mirror_db=LOCAL_MIRROR_DB,
                                                 pin_mirror=pin, prepared=prepared)
            if target == "mirror_local":
                from . import cli
                return cli.main(clean_argv, status_snapshot=snapshots[0])
        if target == "vm":
            if prepared:
                return _run_prepared_remote_omb(cfg, prepared)
            return run_remote_omb(cfg, clean_argv)
        os.execv(str(LOCAL_RUNNER_BIN), [str(LOCAL_RUNNER_BIN), *clean_argv])
    print(f"Unknown omb-vm subcommand: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
