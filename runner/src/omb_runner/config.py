"""Configuration and default tool paths for omb-runner."""
from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import stat
import sys

RUNNER_ROOT = Path(__file__).resolve().parents[2]
HUB_ROOT = Path(os.environ.get("AGENT_MACHINERY_ROOT") or RUNNER_ROOT.parent).resolve()


def _resolve_python() -> str:
    return sys.executable or shutil.which("python3") or "python3"


def _resolve_bin(name: str, fallback_paths: tuple[Path, ...] | None = None) -> str:
    found = shutil.which(name)
    if found:
        return found
    candidates = (
        fallback_paths
        if fallback_paths is not None
        else (
            Path.home() / ".local" / "bin" / name,
            Path("/opt/homebrew/bin") / name,
            Path("/usr/local/bin") / name,
        )
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return name


def _default_egm_plugin_root() -> Path:
    base = Path.home() / ".codex" / "plugins" / "cache" / "openai-curated-remote" / "egm"
    for version in ("0.1.1", "0.2.0"):
        root = base / version
        if ((root / "agents" / "codebase_details.md").is_file()
                and (root / "resources" / "document_standards").is_dir()):
            return root
    return base / "0.1.1"


def _resolve_omb_common(hub: Path) -> str:
    local = hub / "common-tools" / "bin" / "omb-common"
    if local.is_file():
        return str(local)
    return shutil.which("omb-common") or str(local)


def _resolve_task_planner(hub: Path) -> str:
    sibling = hub.parent / "task-planner" / "bin" / "task-planner"
    if sibling.is_file():
        return str(sibling)
    return shutil.which("task-planner") or str(sibling)


def _resolve_agent_desktop() -> str:
    return _resolve_bin("agent-desktop")


def _resolve_cua_driver() -> str:
    standalone = Path("/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
    if standalone.is_file():
        return str(standalone)
    which = shutil.which("cua-driver")
    if which:
        return which
    return str(standalone)


# host.env may only carry resource/timeout/memory tuning knobs. Path and
# binary settings (state dir, DB, tool bins, plugin root, ...) are read
# exclusively from the process environment and are ignored in host.env.
HOST_ENV_KEYS = frozenset({
    "OMB_RUNNER_CLI_TIMEOUT_SEC",
    "OMB_RUNNER_GUI_TIMEOUT_SEC",
    "OMB_RUNNER_GATE_TIMEOUT_SEC",
    "OMB_SERIALIZED_QUOTA_GROUPS",
    "OMB_MAX_CONCURRENT_RUNS",
    "OMB_MAX_PARALLEL_VERIFIERS",
    "OMB_MAX_TIMEOUT_FALLBACKS",
    "OMB_PR_REVIEW_BUDGET_SEC",
    "OMB_SUBPROCESS_NICE",
    "OMB_MAX_SUBPROCESS_RSS_MB",
    "OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE",
    "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB",
})
_HOST_ENV_MAX_BYTES = 65536
_MAX_SUBPROCESS_RSS_MB = 1024 * 1024


def _read_host_env_text(env_path: Path) -> str:
    """Atomically open host.env (no-follow, non-blocking) and verify a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(env_path, flags)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise OSError(f"refusing non-regular host env file: {env_path}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"refusing non-regular host env file: {env_path}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(_HOST_ENV_MAX_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > _HOST_ENV_MAX_BYTES:
        head = data[:_HOST_ENV_MAX_BYTES]
        last_newline = head.rfind(b"\n")
        # Never parse a line that was sliced by the byte cap.
        data = head[:last_newline + 1] if last_newline >= 0 else b""
    return data.decode("utf-8", errors="replace")


def _lookup_env(name: str, host_env: dict[str, str] | None = None) -> str | None:
    """Single precedence rule: process environment wins over host.env."""
    if name in os.environ:
        return os.environ[name]
    if host_env:
        return host_env.get(name)
    return None


def _load_host_env_defaults() -> dict[str, str]:
    """Load optional per-host tuning overrides from ~/.config/omb-runner/host.env."""
    if _bool_env("OMB_IGNORE_HOST_ENV", False):
        return {}
    raw_path = os.environ.get("OMB_HOST_ENV_FILE")
    env_path = Path(raw_path).expanduser() if raw_path else (Path.home() / ".config" / "omb-runner" / "host.env")
    loaded: dict[str, str] = {}
    for raw_line in _read_host_env_text(env_path).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key not in HOST_ENV_KEYS:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        loaded[key] = val
    return loaded


def _int_range_env(
    name: str,
    default: int,
    *,
    min_value: int,
    max_value: int | None = None,
    env_map: dict[str, str] | None = None,
) -> int:
    raw = _lookup_env(name, env_map)
    if raw is None or not raw.strip():
        return default
    if min_value == 1 and max_value is None:
        expected = "a positive integer"
    elif max_value is not None:
        expected = f"an integer between {min_value} and {max_value}"
    else:
        expected = f"an integer >= {min_value}"
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be {expected}, got {raw!r}") from exc
    if value < min_value or (max_value is not None and value > max_value):
        raise ValueError(f"{name} must be {expected}, got {raw!r}")
    return value


def _positive_int_env(name: str, default: int, *, env_map: dict[str, str] | None = None) -> int:
    return _int_range_env(name, default, min_value=1, env_map=env_map)


def _csv_tuple_env(
    name: str,
    default: tuple[str, ...],
    *,
    env_map: dict[str, str] | None = None,
) -> tuple[str, ...]:
    raw = _lookup_env(name, env_map)
    if raw is None:
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _bool_env(name: str, default: bool, *, env_map: dict[str, str] | None = None) -> bool:
    raw = _lookup_env(name, env_map)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(
        f"{name} must be a boolean (1/0, true/false, yes/no, on/off), got {raw!r}"
    )


@dataclass(frozen=True)
class RunnerConfig:
    runner_root: Path = RUNNER_ROOT
    state_dir: Path = RUNNER_ROOT / "state"
    db_path: Path = RUNNER_ROOT / "state" / "runner.sqlite3"
    python_bin: str = _resolve_python()
    task_planner_bin: str = _resolve_task_planner(HUB_ROOT)
    model_selector_root: Path = HUB_ROOT / "model-selector"
    default_catalog: Path = HUB_ROOT / "model-selector" / "config" / "catalog.local.json"
    default_readiness: Path = HUB_ROOT / "model-selector" / ".state" / "readiness.local.json"
    default_selector_state: Path = HUB_ROOT / "model-selector" / ".state" / "production.sqlite3"
    omb_common_bin: str = _resolve_omb_common(HUB_ROOT)
    codex_bin: str = _resolve_bin("codex")
    agy_bin: str = _resolve_bin("agy")
    opencode_bin: str = _resolve_bin("opencode")
    cursor_bin: str = _resolve_bin("cursor")
    worker_schema_path: Path = Path(__file__).resolve().parent / "schemas" / "worker-result.schema.json"
    verifier_schema_path: Path = Path(__file__).resolve().parent / "schemas" / "verifier-result.schema.json"
    egm_plugin_root: Path = _default_egm_plugin_root()
    jscpd_bin: str = _resolve_bin("jscpd")
    agent_desktop_bin: str = _resolve_agent_desktop()
    cua_driver_bin: str = _resolve_cua_driver()
    cua_driver_socket: str | None = None
    default_quota_cooldown_sec: int = 1800
    default_cli_timeout_sec: int = 900
    default_gui_timeout_sec: int = 900
    default_gate_timeout_sec: int = 600
    default_lease_ttl_sec: int = 1800
    serialized_quota_groups: tuple[str, ...] = ("aws-bedrock", "opengateway")
    max_concurrent_runs: int = 1
    max_parallel_verifiers: int = 1
    max_timeout_fallbacks: int = 2
    pr_review_budget_sec: int = 0
    subprocess_nice: int = 10
    max_subprocess_rss_mb: int = 2560
    block_on_critical_memory_pressure: bool = True
    linux_critical_mem_available_mb: int = 3072
    verifier_lease_guard: Callable[[int], bool] | None = None
    review_capture: bool = True
    finder_shadow: bool = False
    review_capture_timeout_sec: int = 12

    def __post_init__(self) -> None:
        if type(self.max_concurrent_runs) is not int or self.max_concurrent_runs < 1:
            raise ValueError(
                f"max_concurrent_runs must be a positive integer >= 1, got {self.max_concurrent_runs!r}"
            )
        if type(self.max_parallel_verifiers) is not int or self.max_parallel_verifiers < 1:
            raise ValueError(
                f"max_parallel_verifiers must be a positive integer >= 1, got {self.max_parallel_verifiers!r}"
            )
        if type(self.max_timeout_fallbacks) is not int or self.max_timeout_fallbacks < 0:
            raise ValueError(
                f"max_timeout_fallbacks must be an integer >= 0, got {self.max_timeout_fallbacks!r}"
            )
        if type(self.pr_review_budget_sec) is not int or self.pr_review_budget_sec < 0:
            raise ValueError(f"pr_review_budget_sec must be an integer >= 0, got {self.pr_review_budget_sec!r}")
        if type(self.subprocess_nice) is not int or not (0 <= self.subprocess_nice <= 20):
            raise ValueError(
                f"subprocess_nice must be an integer between 0 and 20, got {self.subprocess_nice!r}"
            )
        if type(self.max_subprocess_rss_mb) is not int or not (0 <= self.max_subprocess_rss_mb <= _MAX_SUBPROCESS_RSS_MB):
            raise ValueError(
                "max_subprocess_rss_mb must be an integer between 0 and "
                f"{_MAX_SUBPROCESS_RSS_MB}, got {self.max_subprocess_rss_mb!r}"
            )
        if type(self.block_on_critical_memory_pressure) is not bool:
            raise ValueError(
                f"block_on_critical_memory_pressure must be a bool, got {self.block_on_critical_memory_pressure!r}"
            )
        if type(self.linux_critical_mem_available_mb) is not int or self.linux_critical_mem_available_mb < 1:
            raise ValueError(
                "linux_critical_mem_available_mb must be a positive integer >= 1, "
                f"got {self.linux_critical_mem_available_mb!r}"
            )
        for field_name in (
            "default_cli_timeout_sec",
            "default_gui_timeout_sec",
            "default_gate_timeout_sec",
        ):
            value = getattr(self, field_name)
            if type(value) is not int or value < 1:
                raise ValueError(
                    f"{field_name} must be a positive integer >= 1, got {value!r}"
                )

    @classmethod
    def from_env(cls, *, state_dir: Path | None = None, db_path: Path | None = None) -> "RunnerConfig":
        host_env = _load_host_env_defaults()

        hub = Path(os.environ.get("AGENT_MACHINERY_ROOT") or RUNNER_ROOT.parent).resolve()
        ms_root = Path(os.environ.get("OMB_MODEL_SELECTOR_ROOT", str(hub / "model-selector")))
        sdir = Path(state_dir or os.environ.get("OMB_RUNNER_STATE_DIR") or cls.state_dir)
        dpath = Path(db_path or os.environ.get("OMB_RUNNER_DB") or (sdir / "runner.sqlite3"))
        return cls(
            runner_root=RUNNER_ROOT,
            state_dir=sdir,
            db_path=dpath,
            review_capture=_bool_env("OMB_REVIEW_CAPTURE", cls.review_capture),
            finder_shadow=_bool_env("OMB_FINDER_SHADOW", cls.finder_shadow),
            python_bin=os.environ.get("OMB_PYTHON_BIN", _resolve_python()),
            task_planner_bin=os.environ.get("OMB_TASK_PLANNER_BIN", _resolve_task_planner(hub)),
            model_selector_root=ms_root,
            default_catalog=Path(os.environ.get("OMB_DEFAULT_CATALOG", str(ms_root / "config" / "catalog.local.json"))),
            default_readiness=Path(os.environ.get("OMB_DEFAULT_READINESS", str(ms_root / ".state" / "readiness.local.json"))),
            default_selector_state=Path(os.environ.get("OMB_DEFAULT_SELECTOR_STATE", str(ms_root / ".state" / "production.sqlite3"))),
            omb_common_bin=os.environ.get("OMB_COMMON_BIN", _resolve_omb_common(hub)),
            codex_bin=os.environ.get("OMB_CODEX_BIN", _resolve_bin("codex")),
            agy_bin=os.environ.get("OMB_AGY_BIN", _resolve_bin("agy")),
            opencode_bin=os.environ.get("OMB_OPENCODE_BIN", _resolve_bin("opencode")),
            cursor_bin=os.environ.get("OMB_CURSOR_BIN", _resolve_bin("cursor")),
            egm_plugin_root=Path(os.environ.get("OMB_EGM_PLUGIN_ROOT", str(_default_egm_plugin_root()))),
            jscpd_bin=os.environ.get("OMB_JSCPD_BIN", _resolve_bin("jscpd")),
            agent_desktop_bin=os.environ.get("OMB_AGENT_DESKTOP_BIN", _resolve_agent_desktop()),
            cua_driver_bin=os.environ.get("OMB_CUA_DRIVER_BIN", _resolve_cua_driver()),
            cua_driver_socket=(os.environ.get("OMB_CUA_DRIVER_SOCKET") or "").strip() or None,
            default_cli_timeout_sec=_positive_int_env(
                "OMB_RUNNER_CLI_TIMEOUT_SEC",
                cls.default_cli_timeout_sec,
                env_map=host_env,
            ),
            default_gui_timeout_sec=_positive_int_env(
                "OMB_RUNNER_GUI_TIMEOUT_SEC",
                cls.default_gui_timeout_sec,
                env_map=host_env,
            ),
            default_gate_timeout_sec=_positive_int_env(
                "OMB_RUNNER_GATE_TIMEOUT_SEC",
                cls.default_gate_timeout_sec,
                env_map=host_env,
            ),
            serialized_quota_groups=_csv_tuple_env(
                "OMB_SERIALIZED_QUOTA_GROUPS",
                cls.serialized_quota_groups,
                env_map=host_env,
            ),
            max_concurrent_runs=_positive_int_env(
                "OMB_MAX_CONCURRENT_RUNS",
                cls.max_concurrent_runs,
                env_map=host_env,
            ),
            max_parallel_verifiers=_positive_int_env(
                "OMB_MAX_PARALLEL_VERIFIERS",
                cls.max_parallel_verifiers,
                env_map=host_env,
            ),
            max_timeout_fallbacks=_int_range_env(
                "OMB_MAX_TIMEOUT_FALLBACKS",
                cls.max_timeout_fallbacks,
                min_value=0,
                env_map=host_env,
            ),
            pr_review_budget_sec=_int_range_env(
                "OMB_PR_REVIEW_BUDGET_SEC",
                cls.pr_review_budget_sec,
                min_value=0,
                env_map=host_env,
            ),
            subprocess_nice=_int_range_env(
                "OMB_SUBPROCESS_NICE",
                cls.subprocess_nice,
                min_value=0,
                max_value=20,
                env_map=host_env,
            ),
            max_subprocess_rss_mb=_int_range_env(
                "OMB_MAX_SUBPROCESS_RSS_MB",
                cls.max_subprocess_rss_mb,
                min_value=0,
                max_value=_MAX_SUBPROCESS_RSS_MB,
                env_map=host_env,
            ),
            block_on_critical_memory_pressure=_bool_env(
                "OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE",
                cls.block_on_critical_memory_pressure,
                env_map=host_env,
            ),
            linux_critical_mem_available_mb=_positive_int_env(
                "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB",
                cls.linux_critical_mem_available_mb,
                env_map=host_env,
            ),
        )
