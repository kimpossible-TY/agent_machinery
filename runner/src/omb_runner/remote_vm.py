"""Remote GCP VM controller, atomic state mirror, and smart MacBook dispatch for omb-runner."""
from __future__ import annotations

from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass
import fcntl
import getpass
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

from . import integrations, repo_profile, store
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


def _ssh_base_args(cfg: RemoteVmConfig, ip: str, *, allocate_tty: bool = False, connect_timeout: int = 8) -> list[str]:
    cfg.require_target()
    ipaddress.IPv4Address(ip)
    _ensure_private_dir(LOCAL_CM_DIR)
    cm_path = str(LOCAL_CM_DIR / "%C")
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
                    _receive_mirror(cfg, ip, f"python3 -B -c {shlex.quote(remote_py)}", archive)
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
    out: list[str] = []
    for idx, tok in enumerate(args):
        if tok == opt and idx + 1 < len(args):
            out.append(args[idx + 1])
        elif tok.startswith(opt + "="):
            out.append(tok.split("=", 1)[1])
    return out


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


def _looks_macos_specific(text: str) -> bool:
    """Single macOS-only heuristic shared by plan and --test-cmd routing."""
    return "apps/macos" in text or "swiftc" in text or "flow:test" in text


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
    for tok in argv:
        if tok == "--vm":
            forced = "vm"
            continue
        if tok == "--local":
            forced = "local"
            continue
        cleaned.append(tok)

    if forced is not None:
        return forced, cleaned
    env_target = (environ.get("OMB_EXEC_TARGET") or "auto").strip().lower()
    if env_target == "local":
        return "local", cleaned
    if env_target == "vm":
        return "vm", cleaned
    if not cfg.enabled:
        return "local", cleaned

    if not cleaned or any(tok in ("-h", "--help") for tok in cleaned):
        return "local", cleaned
    if environ.get("OMB_RUNNER_DB") or environ.get("OMB_RUNNER_STATE_DIR"):
        return "local", cleaned
    if any(tok.split("=", 1)[0] in ("--db", "--state-dir", "--selector-state") for tok in cleaned):
        return "local", cleaned

    subcmd = next((tok for tok in cleaned if not tok.startswith("-")), "")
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
        if "--verify-gui-live" in cleaned:
            return "local", cleaned
        artifact = _extract_opt_value(cleaned, "--gui-artifact-path") or ""
        if artifact.endswith(".app") or artifact.startswith(("/Applications", str(Path.home() / "Applications"))):
            return "local", cleaned
        for tc in _extract_all_opt_values(cleaned, "--test-cmd"):
            if _looks_macos_specific(tc):
                return "local", cleaned
        if _plan_requires_macos(_extract_opt_value(cleaned, "--plan"), _extract_opt_value(cleaned, "--task-id")):
            return "local", cleaned
        repo = _extract_opt_value(cleaned, "--repo")
        if not repo_remote_check(repo):
            return "local", cleaned
        return "vm", cleaned

    return "local", cleaned


def _remote_checked(cfg, ip, command, data=None, timeout=120):
    result = _ssh_exec(cfg, ip, command, stdin_data=data, text=False, timeout=timeout)
    result.check_returncode()
    return result.stdout.decode("utf-8").strip()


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


def sync_repo_to_vm(cfg: RemoteVmConfig, ip: str, local_repo_path: str) -> str:
    """Create an isolated detached checkout, including deletions and the separate index."""
    cfg.require_target()
    local_dir, head, origin, others = _validate_local_repo(local_repo_path)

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
    if _ssh_exec(cfg, ip, f"git -C {mirror} cat-file -e {head}^{{commit}}").returncode:
        with tempfile.TemporaryDirectory(prefix="omb-vm-bundle-") as tmp:
            bundle = Path(tmp) / "head.bundle"
            git("bundle", "create", str(bundle), "HEAD", "--not", "--remotes=origin")
            _remote_checked(cfg, ip, locked(
                f"b=$(mktemp {base}/bundle.XXXXXXXX); "
                "trap 'unlink \"$b\"' EXIT; cat >\"$b\"; "
                f"git -C {mirror} fetch \"$b\" HEAD"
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


def _rewrite_staged_file_copy(src: Path, tmp_dir: Path, path_map: dict[str, str], flag="--plan") -> Path:
    dst = tmp_dir / src.name
    if not path_map or flag not in ("--plan", "--verify-spec"):
        shutil.copy2(src, dst)
        return dst

    prefixes = sorted(path_map, key=len, reverse=True)
    alternatives = "|".join(map(re.escape, prefixes))
    path_prefix = re.compile(rf"^(?:{alternatives})(?=/|$)")
    # Map literal absolute shell arguments, including quoted paths and
    # option values. Keep shell syntax and leave expansions untouched.
    command_prefix = re.compile(
        rf"""(^|[\s=;|&()<>])(?P<quote>["']?)({alternatives})(?=/|(?P=quote)(?=$|[/\s;|&()<>]))"""
    )

    def path(value):
        return path_prefix.sub(lambda m: path_map[m[0]], value, count=1)

    def command(value):
        return command_prefix.sub(lambda m: m[1] + m["quote"] + path_map[m[3]], value)

    def rewrite(row, fields, convert, *, multiple=False):
        for key in fields:
            value = row.get(key)
            if multiple and isinstance(value, list):
                row[key] = [convert(item) if isinstance(item, str) else item for item in value]
            elif not multiple and isinstance(value, str):
                row[key] = convert(value)

    data = json.loads(src.read_bytes())
    if flag == "--plan" and isinstance(data, dict):
        rewrite(data, ("project_root", "repo"), path)
        tasks = data.get("tasks")
        for task in tasks if isinstance(tasks, list) else []:
            if isinstance(task, dict):
                rewrite(task, ("write_paths", "read_paths"), path, multiple=True)
                rewrite(task, ("verification",), command, multiple=True)
    elif flag == "--verify-spec" and isinstance(data, list):
        for spec in data:
            if isinstance(spec, dict):
                rewrite(spec, ("acceptance_plan_path", "artifact_path"), path)
                rewrite(spec, ("target_files", "test_paths", "copy_ignored_paths", "design_skills"), path, multiple=True)
                rewrite(spec, ("build_cmd", "launch_cmd"), command)
                rewrite(spec, ("test_commands",), command, multiple=True)
    dst.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
    return dst


def _upload_arguments(args: list[str]) -> list[tuple[str, str, list[str]]]:
    """Keep only the effective local inputs, preserving repeatable options verbatim."""
    uploads = _STAGED_FILE_FLAGS | {"--repo"}
    latest = {}
    entries = []
    idx = 0
    while idx < len(args):
        flag, equals, value = args[idx].partition("=")
        end = idx + 1
        if flag in uploads:
            if not equals:
                if end == len(args) or args[end].startswith("--"):
                    raise ValueError(f"missing value for {flag}")
                value = args[end]
                end += 1
            if not value:
                raise ValueError(f"empty value for {flag}")
            latest[flag] = len(entries)
        entries.append((flag, value, args[idx:end]))
        idx = end
    return [entry for i, entry in enumerate(entries) if latest.get(entry[0], i) == i]


def _validate_local_inputs(inputs: list[tuple[str, str, list[str]]]) -> str | None:
    """Validate every local precondition *before* starting (and billing) the VM.

    Returns the effective --repo value (from the superseded-aware upload
    parse) or None. Raises ValueError/FileNotFoundError for invalid origins,
    non-root repos, missing HEAD, sensitive/symlink untracked files, or
    symlinked staged inputs. Repository validation is delegated to the
    single shared owner (_validate_local_repo) that sync_repo_to_vm also
    uses; no untracked archive is built (or compressed) here.
    """
    local_repo: str | None = None
    for flag, val, _original in inputs:
        if flag == "--repo":
            local_repo = val
        elif flag in _STAGED_FILE_FLAGS:
            lp = Path(val).expanduser()
            if lp.is_symlink():
                raise ValueError("refusing symlink staged input")
    if local_repo:
        _validate_local_repo(local_repo)
    return local_repo


def run_remote_omb(cfg: RemoteVmConfig, args: list[str]) -> int:
    if any(tok.split("=", 1)[0] == "--selector-state" for tok in args):
        raise ValueError("use VM default selector state or run locally")
    inputs = _upload_arguments(args)
    local_repo = _validate_local_inputs(inputs)
    ip = ensure_vm_running(cfg)
    rewritten: list[str] = []
    path_map = {str(Path.home() / "Developer"): cfg.remote_workspaces_root,
                str(LOCAL_MACHINERY_ROOT.parent): cfg.remote_workspaces_root}

    # First pass: sync --repo if present so path_map knows exact remote worktree path.
    # (local_repo already derived from the upload parse above -- no re-parse.)
    remote_repo: str | None = None
    if local_repo and Path(local_repo).expanduser().is_dir():
        remote_repo = sync_repo_to_vm(cfg, ip, local_repo)
        resolved_local = str(Path(local_repo).expanduser().resolve())
        path_map[resolved_local] = remote_repo
        if Path(local_repo).expanduser().is_absolute():
            path_map[str(Path(local_repo).expanduser())] = remote_repo

    staging_local = Path(tempfile.mkdtemp(prefix="omb-vm-stage-"))
    remote_stage_dir: str | None = None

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
                    staged_copy = _rewrite_staged_file_copy(lp, staging_local, path_map, matched_flag)
                    remote_file = f"{remote_stage_dir}/{idx}-{staged_copy.name}"
                    _remote_checked(cfg, ip, f"umask 077; cat > {shlex.quote(remote_file)}", staged_copy.read_bytes())
                    rewritten.extend([matched_flag, remote_file])
                    continue
            rewritten.extend(original)

        use_tty = ("watch" in rewritten or "--watch" in rewritten) and sys.stdin.isatty() and sys.stdout.isatty()
        remote_cmd = (
            f"export PATH=\"$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin\"; "
            f"export OMB_REMOTE_MACHINERY_ROOT={shlex.quote(cfg.remote_machinery_root)}; "
            f"{shlex.quote(cfg.remote_runner_bin)} "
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
        subprocess.run(["rsync", "-az", "--from0", "--files-from=-", "-e", ssh_rsh,
                        f"{src}/", f"{cfg.user}@{ip}:{dst}/"], input=b"\0".join(files) + b"\0", check=True)

    # Sync model-selector pricing & seed readiness if absent on VM.
    ms_state = LOCAL_MACHINERY_ROOT / "model-selector" / ".state"
    _remote_checked(cfg, ip, f"umask 077; mkdir -p {cfg.remote_machinery_root}/model-selector/.state")
    pricing = ms_state / "opengateway_pricing.local.json"
    if pricing.is_file() and not pricing.is_symlink():
        subprocess.run(
            ["rsync", "-az", "-e", ssh_rsh, str(pricing), f"{cfg.user}@{ip}:{cfg.remote_machinery_root}/model-selector/.state/opengateway_pricing.local.json"],
            check=True,
        )
    readiness = ms_state / "readiness.local.json"
    if readiness.is_file() and not readiness.is_symlink():
        subprocess.run(
            ["rsync", "-az", "--ignore-existing", "-e", ssh_rsh, str(readiness), f"{cfg.user}@{ip}:{cfg.remote_machinery_root}/model-selector/.state/readiness.local.json"],
            check=True,
        )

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
            proc = _ssh_exec(cfg, ip, remote_cmd, capture_output=False)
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
