"""Configuration and default tool paths for omb-runner."""
from dataclasses import dataclass
import os
from pathlib import Path
import shutil

RUNNER_ROOT = Path(__file__).resolve().parents[2]
HUB_ROOT = Path(os.environ.get("AGENT_MACHINERY_ROOT") or RUNNER_ROOT.parent).resolve()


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
    default = Path("/opt/homebrew/bin/agent-desktop")
    if default.is_file():
        return str(default)
    return shutil.which("agent-desktop") or str(default)


def _resolve_cua_driver() -> str:
    standalone = Path("/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
    if standalone.is_file():
        return str(standalone)
    which = shutil.which("cua-driver")
    if which:
        return which
    return str(standalone)


def _int_range_env(
    name: str,
    default: int,
    *,
    min_value: int,
    max_value: int | None = None,
) -> int:
    raw = os.environ.get(name)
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


def _positive_int_env(name: str, default: int) -> int:
    return _int_range_env(name, default, min_value=1)


def _csv_tuple_env(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class RunnerConfig:
    runner_root: Path = RUNNER_ROOT
    state_dir: Path = RUNNER_ROOT / "state"
    db_path: Path = RUNNER_ROOT / "state" / "runner.sqlite3"
    python_bin: str = "/opt/homebrew/bin/python3"
    task_planner_bin: str = _resolve_task_planner(HUB_ROOT)
    model_selector_root: Path = HUB_ROOT / "model-selector"
    default_catalog: Path = HUB_ROOT / "model-selector" / "config" / "catalog.local.json"
    default_readiness: Path = HUB_ROOT / "model-selector" / ".state" / "readiness.local.json"
    default_selector_state: Path = HUB_ROOT / "model-selector" / ".state" / "production.sqlite3"
    omb_common_bin: str = _resolve_omb_common(HUB_ROOT)
    codex_bin: str = "/opt/homebrew/bin/codex"
    agy_bin: str = "/Users/taeyoung/.local/bin/agy"
    opencode_bin: str = "/opt/homebrew/bin/opencode"
    cursor_bin: str = "/Users/taeyoung/.local/bin/cursor"
    worker_schema_path: Path = Path(__file__).resolve().parent / "schemas" / "worker-result.schema.json"
    verifier_schema_path: Path = Path(__file__).resolve().parent / "schemas" / "verifier-result.schema.json"
    egm_plugin_root: Path = Path("/Users/taeyoung/.codex/plugins/cache/openai-curated-remote/egm/0.1.1")
    jscpd_bin: str = "/opt/homebrew/bin/jscpd"
    agent_desktop_bin: str = _resolve_agent_desktop()
    cua_driver_bin: str = _resolve_cua_driver()
    cua_driver_socket: str | None = None
    default_quota_cooldown_sec: int = 1800
    default_cli_timeout_sec: int = 900
    default_gui_timeout_sec: int = 900
    default_gate_timeout_sec: int = 600
    default_lease_ttl_sec: int = 1800
    serialized_quota_groups: tuple[str, ...] = ("aws-bedrock",)
    max_concurrent_runs: int = 1
    max_parallel_verifiers: int = 1
    subprocess_nice: int = 10

    def __post_init__(self) -> None:
        if type(self.max_concurrent_runs) is not int or self.max_concurrent_runs < 1:
            raise ValueError(
                f"max_concurrent_runs must be a positive integer >= 1, got {self.max_concurrent_runs!r}"
            )
        if type(self.max_parallel_verifiers) is not int or self.max_parallel_verifiers < 1:
            raise ValueError(
                f"max_parallel_verifiers must be a positive integer >= 1, got {self.max_parallel_verifiers!r}"
            )
        if type(self.subprocess_nice) is not int or not (0 <= self.subprocess_nice <= 20):
            raise ValueError(
                f"subprocess_nice must be an integer between 0 and 20, got {self.subprocess_nice!r}"
            )

    @classmethod
    def from_env(cls, *, state_dir: Path | None = None, db_path: Path | None = None) -> "RunnerConfig":
        hub = Path(os.environ.get("AGENT_MACHINERY_ROOT") or RUNNER_ROOT.parent).resolve()
        ms_root = Path(os.environ.get("OMB_MODEL_SELECTOR_ROOT", str(hub / "model-selector")))
        sdir = Path(state_dir or os.environ.get("OMB_RUNNER_STATE_DIR") or cls.state_dir)
        dpath = Path(db_path or os.environ.get("OMB_RUNNER_DB") or (sdir / "runner.sqlite3"))
        return cls(
            runner_root=RUNNER_ROOT,
            state_dir=sdir,
            db_path=dpath,
            python_bin=os.environ.get("OMB_PYTHON_BIN", cls.python_bin),
            task_planner_bin=os.environ.get("OMB_TASK_PLANNER_BIN", _resolve_task_planner(hub)),
            model_selector_root=ms_root,
            default_catalog=Path(os.environ.get("OMB_DEFAULT_CATALOG", str(ms_root / "config" / "catalog.local.json"))),
            default_readiness=Path(os.environ.get("OMB_DEFAULT_READINESS", str(ms_root / ".state" / "readiness.local.json"))),
            default_selector_state=Path(os.environ.get("OMB_DEFAULT_SELECTOR_STATE", str(ms_root / ".state" / "production.sqlite3"))),
            omb_common_bin=os.environ.get("OMB_COMMON_BIN", _resolve_omb_common(hub)),
            codex_bin=os.environ.get("OMB_CODEX_BIN", cls.codex_bin),
            agy_bin=os.environ.get("OMB_AGY_BIN", cls.agy_bin),
            opencode_bin=os.environ.get("OMB_OPENCODE_BIN", cls.opencode_bin),
            cursor_bin=os.environ.get("OMB_CURSOR_BIN", cls.cursor_bin),
            egm_plugin_root=Path(os.environ.get("OMB_EGM_PLUGIN_ROOT", str(cls.egm_plugin_root))),
            jscpd_bin=os.environ.get("OMB_JSCPD_BIN", cls.jscpd_bin),
            agent_desktop_bin=os.environ.get("OMB_AGENT_DESKTOP_BIN", _resolve_agent_desktop()),
            cua_driver_bin=os.environ.get("OMB_CUA_DRIVER_BIN", _resolve_cua_driver()),
            cua_driver_socket=(os.environ.get("OMB_CUA_DRIVER_SOCKET") or "").strip() or None,
            default_gui_timeout_sec=_positive_int_env(
                "OMB_RUNNER_GUI_TIMEOUT_SEC",
                cls.default_gui_timeout_sec,
            ),
            default_gate_timeout_sec=_positive_int_env(
                "OMB_RUNNER_GATE_TIMEOUT_SEC",
                cls.default_gate_timeout_sec,
            ),
            serialized_quota_groups=_csv_tuple_env(
                "OMB_SERIALIZED_QUOTA_GROUPS",
                cls.serialized_quota_groups,
            ),
            max_concurrent_runs=_positive_int_env(
                "OMB_MAX_CONCURRENT_RUNS",
                cls.max_concurrent_runs,
            ),
            max_parallel_verifiers=_positive_int_env(
                "OMB_MAX_PARALLEL_VERIFIERS",
                cls.max_parallel_verifiers,
            ),
            subprocess_nice=_int_range_env(
                "OMB_SUBPROCESS_NICE",
                cls.subprocess_nice,
                min_value=0,
                max_value=20,
            ),
        )
