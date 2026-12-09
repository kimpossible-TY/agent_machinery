"""Configuration and default tool paths for math-runner."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import sys

RUNNER_ROOT = Path(__file__).resolve().parents[2]
HUB_ROOT = Path(os.environ.get("AGENT_MACHINERY_ROOT") or RUNNER_ROOT.parent).resolve()


def _resolve_omb_common(hub: Path) -> str:
    local = hub / "common-tools" / "bin" / "omb-common"
    if local.is_file():
        return str(local)
    return shutil.which("omb-common") or str(local)


def _resolve_typst_lint(hub: Path) -> str:
    candidate = hub / "linters" / "typst-linter" / "tools" / "typst-lint" / "typst-lint"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("typst-lint") or str(candidate)


def _resolve_math_linter() -> str:
    found = shutil.which("math-agent-linter")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "math-agent-linter"
    return str(local_bin)


def _resolve_skills_root(hub: Path) -> Path:
    sibling = hub.parent / "agent_skills"
    if sibling.is_dir():
        return sibling
    home_skills = Path.home() / "Developer" / "agent_skills"
    if home_skills.is_dir():
        return home_skills
    return sibling


def _resolve_cli_bin(name: str, fallback: str | None = None) -> str:
    found = shutil.which(name)
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / name
    if local_bin.is_file():
        return str(local_bin)
    return fallback or name


@dataclass(frozen=True)
class MathRunnerConfig:
    runner_root: Path = RUNNER_ROOT
    state_dir: Path = RUNNER_ROOT / "state"
    db_path: Path = RUNNER_ROOT / "state" / "math_runner.sqlite3"
    python_bin: str = sys.executable or shutil.which("python3") or "python3"
    typst_lint_bin: str = _resolve_typst_lint(HUB_ROOT)
    math_agent_linter_bin: str = _resolve_math_linter()
    omb_common_bin: str = _resolve_omb_common(HUB_ROOT)
    model_selector_root: Path = HUB_ROOT / "model-selector"
    default_catalog: Path = HUB_ROOT / "model-selector" / "config" / "catalog.local.json"
    default_readiness: Path = HUB_ROOT / "model-selector" / ".state" / "readiness.local.json"
    default_selector_state: Path = HUB_ROOT / "model-selector" / ".state" / "production.sqlite3"
    skills_root: Path = _resolve_skills_root(HUB_ROOT)
    codex_bin: str = _resolve_cli_bin("codex")
    agy_bin: str = _resolve_cli_bin("agy", str(Path.home() / ".local" / "bin" / "agy"))
    opencode_bin: str = _resolve_cli_bin("opencode")
    worker_schema_path: Path = Path(__file__).resolve().parent / "schemas" / "worker-result.schema.json"
    default_quota_cooldown_sec: int = 1800
    default_cli_timeout_sec: int = 900
    default_gate_timeout_sec: int = 360
    default_lease_ttl_sec: int = 1800
    max_gate_workers: int = 4

    @classmethod
    def from_env(
        cls,
        *,
        state_dir: Path | None = None,
        db_path: Path | None = None,
    ) -> "MathRunnerConfig":
        hub = Path(os.environ.get("AGENT_MACHINERY_ROOT") or RUNNER_ROOT.parent).resolve()
        ms_root = Path(os.environ.get("MATH_RUNNER_MODEL_SELECTOR_ROOT", str(hub / "model-selector")))
        sdir = Path(state_dir or os.environ.get("MATH_RUNNER_STATE_DIR") or cls.state_dir)
        dpath = Path(db_path or os.environ.get("MATH_RUNNER_DB") or (sdir / "math_runner.sqlite3"))
        return cls(
            runner_root=RUNNER_ROOT,
            state_dir=sdir,
            db_path=dpath,
            python_bin=os.environ.get("MATH_RUNNER_PYTHON_BIN", cls.python_bin),
            typst_lint_bin=os.environ.get("MATH_RUNNER_TYPST_LINT_BIN", _resolve_typst_lint(hub)),
            math_agent_linter_bin=os.environ.get("MATH_RUNNER_MATH_LINTER_BIN", _resolve_math_linter()),
            omb_common_bin=os.environ.get("MATH_RUNNER_OMB_COMMON_BIN", _resolve_omb_common(hub)),
            model_selector_root=ms_root,
            default_catalog=Path(
                os.environ.get("MATH_RUNNER_DEFAULT_CATALOG", str(ms_root / "config" / "catalog.local.json"))
            ),
            default_readiness=Path(
                os.environ.get("MATH_RUNNER_DEFAULT_READINESS", str(ms_root / ".state" / "readiness.local.json"))
            ),
            default_selector_state=Path(
                os.environ.get("MATH_RUNNER_DEFAULT_SELECTOR_STATE", str(ms_root / ".state" / "production.sqlite3"))
            ),
            skills_root=Path(os.environ.get("MATH_RUNNER_SKILLS_ROOT", str(_resolve_skills_root(hub)))),
            codex_bin=os.environ.get("MATH_RUNNER_CODEX_BIN", cls.codex_bin),
            agy_bin=os.environ.get("MATH_RUNNER_AGY_BIN", cls.agy_bin),
            opencode_bin=os.environ.get("MATH_RUNNER_OPENCODE_BIN", cls.opencode_bin),
            default_quota_cooldown_sec=int(
                os.environ.get("MATH_RUNNER_QUOTA_COOLDOWN_SEC", str(cls.default_quota_cooldown_sec))
            ),
            default_cli_timeout_sec=int(
                os.environ.get("MATH_RUNNER_CLI_TIMEOUT_SEC", str(cls.default_cli_timeout_sec))
            ),
            default_gate_timeout_sec=int(
                os.environ.get("MATH_RUNNER_GATE_TIMEOUT_SEC", str(cls.default_gate_timeout_sec))
            ),
            max_gate_workers=max(
                1,
                int(os.environ.get("MATH_RUNNER_MAX_GATE_WORKERS", str(cls.max_gate_workers))),
            ),
        )
