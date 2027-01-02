"""Harbor BaseInstalledAgent adapter for agent_machinery's omb-runner."""

from __future__ import annotations

import json
import os
import shlex
import tempfile
from pathlib import Path
from typing import Any, ClassVar, Literal, override

from pydantic import Field

from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import (
    AgentAuthenticationError,
    ApiRateLimitError,
    BaseInstalledAgent,
    NonZeroAgentExitCodeError,
)
from harbor.agents.options import InstalledAgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from omb_harbor.runtime import stage as stage_runtime

from omb_harbor.plan_bridge import (
    build_catalog_from_local,
    build_container_catalog,
    build_harbor_plan,
    build_omb_runner_command,
    select_review_fallback_profile,
    strip_provider_prefix,
)

_CONTAINER_MACHINERY_ROOT = "/opt/agent_machinery"
_CONTAINER_WORK_TMP = "/tmp/omb-harbor"
_CONTAINER_STATE_DIR = "/tmp/omb-harbor/state"
_CONTAINER_CODEX_HOME = "/tmp/omb-harbor/codex-home"
_CONTAINER_RUNNER_PID = "/tmp/omb-harbor/runner.pid"
_CONTAINER_PY_BIN = "/opt/omb-python/bin/python"


def _build_codex_home_files(
    runtime_env: dict[str, str],
    *,
    codex_auth_json: str | None = None,
) -> dict[str, str]:
    """Build isolated container CODEX_HOME files matching Harbor's non-interactive Codex setup."""
    config_lines = [
        'approval_policy = "never"',
        'sandbox_mode = "danger-full-access"',
    ]
    base_url = (runtime_env.get("OPENAI_BASE_URL") or "").strip()
    if base_url:
        config_lines.append(f"openai_base_url = {json.dumps(base_url)}")
    files: dict[str, str] = {"config.toml": "\n".join(config_lines) + "\n"}
    if codex_auth_json is not None:
        try:
            parsed = json.loads(codex_auth_json)
        except json.JSONDecodeError as exc:
            raise AgentAuthenticationError("codex auth.json must be valid JSON") from exc
        if not isinstance(parsed, dict):
            raise AgentAuthenticationError("codex auth.json must be a JSON object")
        files["auth.json"] = codex_auth_json if codex_auth_json.endswith("\n") else codex_auth_json + "\n"
    else:
        api_key = runtime_env.get("OPENAI_API_KEY") or ""
        if api_key:
            files["auth.json"] = json.dumps({"OPENAI_API_KEY": api_key}, indent=2) + "\n"
    return files


class OmbRunnerOptions(InstalledAgentOptions):
    """Configuration knobs passed via Harbor job.yaml agent.kwargs or --ak."""

    arm: Literal["fixed", "routed"] = Field(
        default="fixed",
        description=(
            "'fixed' (Arm B) pins omb-runner to a single codex profile matching model_name; "
            "'routed' (Arm C) lets model-selector (decision_engine) route across configured codex and opencode profiles."
        ),
    )
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="high",
        description="Default reasoning effort written into container codex profiles.",
    )
    verify_deep_code: bool = Field(
        default=True,
        description="Enable omb-runner --verify-deep-code during VERIFYING.",
    )
    verify_code_test: bool = Field(
        default=True,
        description="Enable omb-runner --verify-code-test during VERIFYING.",
    )
    live_selector: bool = Field(
        default=False,
        description="Enable omb-runner --live-selector (required for arm='routed', needs GEMINI_API_KEY in env).",
    )
    max_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Maximum omb-runner fix-loop retries (--max-retries).",
    )
    review_fallback: bool = Field(
        default=True,
        description=(
            "In non-interactive arm='routed' runs, fall back to the highest-priority available "
            "non-fallback_only profile if live_selector pauses on selector_needs_review or "
            "selector_needs_clarification (exit 11)."
        ),
    )
    enable_opencode: bool = Field(
        default=False,
        description=(
            "Install OpenCode CLI inside the container for Arm C. Authentication is separate."
        ),
    )
    catalog_mode: Literal["local", "synthetic"] = Field(
        default="local",
        description=(
            "When arm='routed', 'local' loads real model-selector/config/catalog.local.json "
            "(filtered to installed container executors); 'synthetic' builds a 3-tier codex-only catalog."
        ),
    )
    opencode_config_dir: str | None = Field(
        default=None,
        description="Dedicated config directory to stage (opt in).",
    )
    opencode_auth_file: str | None = Field(
        default=None,
        description="Dedicated auth.json to stage (opt in).",
    )
    codex_auth_file: str | None = Field(
        default=None,
        description=(
            "Dedicated Codex auth.json path (e.g. ChatGPT subscription auth.json). "
            "Overrides OPENAI_API_KEY; also honors CODEX_AUTH_JSON_PATH env var."
        ),
    )
    tier1_model: str = Field(
        default="gpt-6-luna",
        description="Tier-1 codex model used when arm='routed'.",
    )
    tier2_model: str = Field(
        default="gpt-6.1-terra",
        description="Tier-2 codex model used when arm='routed'.",
    )
    tier3_model: str = Field(
        default="gpt-6.3-astra",
        description="Tier-3 codex model used when arm='routed'.",
    )
    machinery_root: str | None = Field(
        default=None,
        description="Optional host path to agent_machinery root (auto-detected if omitted).",
    )


def _resolve_codex_auth_file(opts: OmbRunnerOptions) -> Path | None:
    raw = opts.codex_auth_file or os.environ.get("CODEX_AUTH_JSON_PATH")
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_file() or path.is_symlink():
        raise AgentAuthenticationError("expected regular codex auth.json")
    return path


def _resolve_machinery_root(explicit: str | None) -> Path:
    if explicit:
        root = Path(explicit).expanduser().resolve()
    elif os.environ.get("AGENT_MACHINERY_ROOT"):
        root = Path(os.environ["AGENT_MACHINERY_ROOT"]).expanduser().resolve()
    else:
        # eval-harbor/src/omb_harbor/agent.py -> agent_machinery/
        root = Path(__file__).resolve().parents[3]

    required = ("runner", "common-tools", "model-selector")
    missing = [name for name in required if not (root / name).is_dir()]
    if missing:
        raise FileNotFoundError(
            f"agent_machinery root {root} is missing required directories: {missing}"
        )
    return root


class OmbRunnerAgent(BaseInstalledAgent):
    """Runs `omb-runner` inside a Harbor Docker/cloud sandbox for objective evaluation."""

    capabilities: ClassVar[AgentCapabilities] = AgentCapabilities(reasoning_effort=True)
    options_model: ClassVar[type[InstalledAgentOptions] | None] = OmbRunnerOptions

    @staticmethod
    @override
    def name() -> str:
        return "omb-runner"

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        await self.ensure_system_dependencies(
            environment, ("curl", "bash", "git", "ripgrep")
        )

        # 1. Install uv + isolated Python 3.12 (guarantees Python 3.11+ in older SWE-bench images).
        await self.exec_as_root(
            environment,
            command=(
                "set -euo pipefail; "
                "export PATH=\"$HOME/.local/bin:/usr/local/bin:$PATH\"; "
                "if ! command -v uv >/dev/null 2>&1; then "
                "  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh; "
                "fi; "
                "if [ ! -x /opt/omb-python/bin/python ]; then "
                "  uv venv --python 3.12 /opt/omb-python; "
                "fi; "
                "/opt/omb-python/bin/python --version"
            ),
        )

        # 2. Install Codex CLI (same Node 22 + @openai/codex flow used by Harbor's built-in Codex agent).
        await self.exec_as_root(
            environment,
            command=(
                "set -euo pipefail; "
                "export NVM_DIR=\"$HOME/.nvm\"; "
                "if [ -s \"$NVM_DIR/nvm.sh\" ]; then . \"$NVM_DIR/nvm.sh\"; fi; "
                "if ! command -v codex >/dev/null 2>&1; then "
                "  if ! command -v npm >/dev/null 2>&1; then "
                "    curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.2/install.sh | bash && "
                "    . \"$NVM_DIR/nvm.sh\" && "
                "    nvm install 22 && nvm alias default 22 && "
                "    ln -sf \"$(which node)\" /usr/local/bin/node && "
                "    ln -sf \"$(which npm)\" /usr/local/bin/npm; "
                "  fi; "
                "  npm install -g @openai/codex@latest; "
                "fi; "
                "CODEX_BIN=\"$(command -v codex || true)\"; "
                "if [ -z \"$CODEX_BIN\" ]; then echo 'ERROR: codex binary not found after install' >&2; exit 1; fi; "
                "if [ \"$CODEX_BIN\" != /usr/local/bin/codex ]; then "
                "  ln -sf \"$CODEX_BIN\" /usr/local/bin/codex; "
                "fi; "
                "/usr/local/bin/codex --version"
            ),
        )

        # 2b. Optionally install OpenCode CLI (for real multi-executor Arm C routing).
        opts: OmbRunnerOptions = self.options  # type: ignore[assignment]
        if opts.enable_opencode:
            await self.exec_as_root(
                environment,
                command=(
                    "set -euo pipefail; "
                    "export NVM_DIR=\"$HOME/.nvm\"; "
                    "if [ -s \"$NVM_DIR/nvm.sh\" ]; then . \"$NVM_DIR/nvm.sh\"; fi; "
                    "NPM_BIN=\"\"; "
                    "if command -v npm >/dev/null 2>&1; then NPM_BIN=\"$(npm prefix -g)/bin\"; fi; "
                    "export PATH=\"$HOME/.opencode/bin:$HOME/.local/bin:${NPM_BIN:+${NPM_BIN}:}/usr/local/bin:$PATH\"; "
                    "if ! command -v opencode >/dev/null 2>&1; then "
                    "  (curl -fsSL https://opencode.ai/v2/install | bash) || (curl -fsSL https://opencode.ai/install | bash) || npm install -g opencode-ai@latest; "
                    "  if command -v npm >/dev/null 2>&1; then NPM_BIN=\"$(npm prefix -g)/bin\"; fi; "
                    "  export PATH=\"$HOME/.opencode/bin:$HOME/.local/bin:${NPM_BIN:+${NPM_BIN}:}/usr/local/bin:$PATH\"; "
                    "fi; "
                    "OPENCODE_BIN=\"$(command -v opencode || ls -1 /root/.opencode/bin/opencode /usr/local/bin/opencode 2>/dev/null | head -n 1 || true)\"; "
                    "if [ -z \"$OPENCODE_BIN\" ]; then echo 'ERROR: opencode binary not found after install' >&2; exit 1; fi; "
                    "if [ \"$OPENCODE_BIN\" != \"/usr/local/bin/opencode\" ]; then "
                    "  ln -sf \"$OPENCODE_BIN\" /usr/local/bin/opencode; "
                    "fi; "
                    "/usr/local/bin/opencode --version; "
                    "OC_HELP=\"$(/usr/local/bin/opencode run --help 2>&1)\"; "
                    "for flag in --standalone --archived --auto; do "
                    "  printf '%s\\n' \"$OC_HELP\" | grep -Fq -- \"$flag\" || { "
                    "    echo \"ERROR: opencode run missing required flag $flag\" >&2; exit 1; "
                    "  }; "
                    "done"
                ),
            )

        # 3. Upload runner/, common-tools/, model-selector/ into /opt/agent_machinery.
        host_root = _resolve_machinery_root(opts.machinery_root)
        await self.exec_as_root(
            environment,
            command=f"mkdir -p {_CONTAINER_MACHINERY_ROOT}",
        )
        with tempfile.TemporaryDirectory(prefix="omb-harbor-stage-") as stage_dir:
            stage_root = Path(stage_dir)
            stage_runtime(host_root, stage_root)
            await environment.upload_dir(stage_root, _CONTAINER_MACHINERY_ROOT)

        # 4. Create /usr/local/bin wrappers bound to /opt/omb-python/bin/python without leaking PYTHONPATH.
        await self.exec_as_root(
            environment,
            command=(
                "set -euo pipefail; "
                f"chown -R 0:0 {_CONTAINER_MACHINERY_ROOT} && chmod -R a+rX {_CONTAINER_MACHINERY_ROOT}; "
                f"chmod +x {_CONTAINER_MACHINERY_ROOT}/runner/bin/omb-runner "
                f"{_CONTAINER_MACHINERY_ROOT}/common-tools/bin/omb-common; "
                "cat <<'EOF' > /usr/local/bin/omb-runner\n"
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f"export AGENT_MACHINERY_ROOT={_CONTAINER_MACHINERY_ROOT}\n"
                f"export OMB_PYTHON_BIN={_CONTAINER_PY_BIN}\n"
                f"export OMB_COMMON_BIN=/usr/local/bin/omb-common\n"
                "export OMB_TASK_PLANNER_BIN=/usr/local/bin/task-planner\n"
                f"exec {_CONTAINER_PY_BIN} -I -B {_CONTAINER_MACHINERY_ROOT}/runner/bin/omb-runner \"$@\"\n"
                "EOF\n"
                "cat <<'EOF' > /usr/local/bin/task-planner\n"
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f"exec {_CONTAINER_PY_BIN} -I -B -c "
                f"'import sys; sys.path.insert(0, \"{_CONTAINER_MACHINERY_ROOT}/task-planner/src\"); "
                "from task_planner.cli import main; raise SystemExit(main())' \"$@\"\n"
                "EOF\n"
                "cat <<'EOF' > /usr/local/bin/omb-common\n"
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f"exec {_CONTAINER_PY_BIN} -I -B {_CONTAINER_MACHINERY_ROOT}/common-tools/common_tools.py \"$@\"\n"
                "EOF\n"
                "chmod +x /usr/local/bin/omb-runner /usr/local/bin/omb-common /usr/local/bin/task-planner; "
                "omb-runner --help >/dev/null; task-planner --help >/dev/null; omb-common --help >/dev/null"
            ),
        )

    async def _scrub_credentials(
        self,
        environment: BaseEnvironment,
        *,
        include_codex: bool = True,
        include_opencode: bool = True,
    ) -> None:
        scrub_paths: list[str] = []
        if include_codex:
            scrub_paths.append(f"{_CONTAINER_CODEX_HOME}/auth.json")
        if include_opencode:
            staged = getattr(self, "_staged_opencode_paths", None)
            if staged:
                scrub_paths.extend(staged)
        if not scrub_paths:
            return
        scrub_cmd = "; ".join(
            f"find {shlex.quote(p)} -delete 2>/dev/null || true"
            for p in dict.fromkeys(scrub_paths)
        )
        await self.exec_as_root(environment, command=scrub_cmd)
        if include_opencode and hasattr(self, "_staged_opencode_paths"):
            self._staged_opencode_paths = []

    @override
    async def configure(self, environment: BaseEnvironment) -> None:
        """Stage runtime OpenCode config/auth into the container (never baked into image)."""
        self._staged_opencode_paths: list[str] = []
        opts: OmbRunnerOptions = self.options  # type: ignore[assignment]
        if not opts.enable_opencode:
            return

        dedicated = os.environ.get("OMB_HARBOR_AUTH_DIR")
        directory = opts.opencode_config_dir or dedicated
        cfg_dir: Path | None = None
        if directory:
            cfg_dir = Path(directory).expanduser()
            if not cfg_dir.is_dir() or cfg_dir.is_symlink():
                raise ValueError("expected dedicated config directory")

        auth_file: Path | None = None
        if opts.opencode_auth_file or dedicated:
            auth_file = (
                Path(opts.opencode_auth_file)
                if opts.opencode_auth_file
                else Path(dedicated) / "auth.json"
            ).expanduser()
            if not auth_file.is_file() or auth_file.is_symlink():
                raise ValueError("expected regular auth.json")

        try:
            if cfg_dir is not None:
                await self.exec_as_root(
                    environment,
                    command="mkdir -p /root/.config/opencode && chmod 700 /root/.config/opencode",
                )
                with tempfile.TemporaryDirectory(prefix="omb-harbor-opencode-") as stage:
                    stage_root = Path(stage)
                    staged_names: list[str] = []
                    for entry in cfg_dir.iterdir():
                        # Copy regular config/key files only; skip symlinks and heavy subdirs (agents, skills, .opencode).
                        if entry.is_symlink() or not entry.is_file():
                            continue
                        if entry.name not in {"opencode.json", "opencode.jsonc"}:
                            continue
                        dest = stage_root / entry.name
                        text = entry.read_text(encoding="utf-8")
                        text = text.replace(str(cfg_dir.resolve()), "/root/.config/opencode")
                        dest.write_text(text, encoding="utf-8")
                        dest.chmod(0o600)
                        staged_names.append(entry.name)
                    if staged_names:
                        for name in staged_names:
                            self._staged_opencode_paths.append(f"/root/.config/opencode/{name}")
                        await environment.upload_dir(stage_root, "/root/.config/opencode")
                        await self.exec_as_root(
                            environment,
                            command=(
                                "chown -R 0:0 /root/.config/opencode && "
                                "chmod 700 /root/.config/opencode && "
                                "(chmod 600 /root/.config/opencode/* 2>/dev/null || true)"
                            ),
                        )

            if auth_file is not None:
                await self.exec_as_root(
                    environment,
                    command="mkdir -p /root/.local/share/opencode && chmod 700 /root/.local/share/opencode",
                )
                self._staged_opencode_paths.extend([
                    "/root/.local/share/opencode/auth.json",
                    "/root/.local/share/opencode/opencode.db",
                    "/root/.local/share/opencode/opencode.db-wal",
                    "/root/.local/share/opencode/opencode.db-shm",
                ])
                await environment.upload_file(auth_file, "/root/.local/share/opencode/auth.json")
                await self.exec_as_root(
                    environment,
                    command=(
                        "chmod 600 /root/.local/share/opencode/auth.json && "
                        "chown 0:0 /root/.local/share/opencode/auth.json && "
                        "if [ -x /usr/local/bin/opencode ] && grep -Eq '[^[:space:]{}\\[\\]]' /root/.local/share/opencode/auth.json; then "
                        "  XDG_CONFIG_HOME=/root/.config XDG_DATA_HOME=/root/.local/share "
                        "  /usr/local/bin/opencode auth import --standalone /root/.local/share/opencode/auth.json >/dev/null 2>&1 || true; "
                        "fi"
                    ),
                )
        except BaseException:
            await self._scrub_credentials(environment, include_codex=False, include_opencode=True)
            raise

    def _runtime_env(self) -> dict[str, str]:
        opts: OmbRunnerOptions = self.options  # type: ignore[assignment]
        env: dict[str, str] = {
            "AGENT_MACHINERY_ROOT": _CONTAINER_MACHINERY_ROOT,
            "OMB_PYTHON_BIN": _CONTAINER_PY_BIN,
            "OMB_COMMON_BIN": "/usr/local/bin/omb-common",
            "OMB_CODEX_BIN": "/usr/local/bin/codex",
            "OMB_RUNNER_STATE_DIR": _CONTAINER_STATE_DIR,
            "OMB_IGNORE_HOST_ENV": "1",
            "CODEX_HOME": _CONTAINER_CODEX_HOME,
            "OMB_CODEX_NO_SANDBOX": "1",
            "OMB_MAX_PARALLEL_VERIFIERS": "3",
        }
        if opts.enable_opencode:
            env["OMB_OPENCODE_BIN"] = "/usr/local/bin/opencode"
            env["XDG_CONFIG_HOME"] = "/root/.config"
            env["XDG_DATA_HOME"] = "/root/.local/share"
        use_codex_auth_file = bool(opts.codex_auth_file or os.environ.get("CODEX_AUTH_JSON_PATH"))
        keys = ["OPENAI_BASE_URL"] if use_codex_auth_file else ["OPENAI_API_KEY", "OPENAI_BASE_URL"]
        if opts.arm == "routed" and opts.live_selector:
            keys.append("GEMINI_API_KEY")
        if opts.enable_opencode and os.environ.get("OMB_HARBOR_WITH_GATEWAY_KEY") == "1":
            keys.append("OPENGATEWAY_API_KEY")
        for key in keys:
            val = self._get_env(key)
            if val:
                env[key] = val
        if not use_codex_auth_file and env.get("OPENAI_API_KEY"):
            env["CODEX_API_KEY"] = env["OPENAI_API_KEY"]
        return env

    @override
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        opts: OmbRunnerOptions = self.options  # type: ignore[assignment]
        exit_code = 1
        metadata: dict[str, Any] = {}
        log_file = (self.environment_logs_dir / "omb-runner.log").as_posix()
        summary_file = (self.environment_logs_dir / "omb-harbor-summary.json").as_posix()
        repo_path: str | None = None
        git_initialized = False
        work_created = False
        exec_started = False
        exec_completed = False
        review_fallback_info: dict[str, Any] = {}
        try:
            rendered_instruction = self.render_instruction(instruction)
            fixed_model = strip_provider_prefix(self.model_name, default=opts.tier3_model)

            runtime_env = self._runtime_env()
            live_selector = bool(opts.live_selector and opts.arm == "routed")
            if opts.arm == "routed":
                if not live_selector:
                    raise AgentAuthenticationError(
                        "arm='routed' requires live_selector=True and GEMINI_API_KEY"
                    )
                if not runtime_env.get("GEMINI_API_KEY"):
                    raise AgentAuthenticationError(
                        "arm='routed' with live_selector=True requires GEMINI_API_KEY"
                    )

            # Determine container workspace directory (e.g. /testbed in SWE-bench, /app in Terminal-Bench).
            pwd_res = await self.exec_as_agent(environment, command="pwd")
            repo_path = pwd_res.stdout.rstrip("\n")
            if not repo_path.startswith("/") or repo_path == "/" or "\n" in repo_path:
                raise RuntimeError("invalid benchmark checkout")

            # Check whether workspace is already a git repo (SWE-bench is; some Terminal-Bench tasks are not).
            git_check = await environment.exec(
                command=f"test -e {shlex.quote(repo_path)}/.git || test -L {shlex.quote(repo_path)}/.git",
            )
            if git_check.return_code not in (0, 1):
                raise RuntimeError("cannot inspect benchmark checkout")
            had_git = git_check.return_code == 0

            py_res = await environment.exec(
                command=(
                    "for p in /opt/miniconda3/envs/testbed/bin/python /opt/conda/envs/testbed/bin/python "
                    "\"$(command -v python3 2>/dev/null || true)\" \"$(command -v python 2>/dev/null || true)\"; do "
                    f"if [ -n \"$p\" ] && [ -x \"$p\" ] && [ \"$p\" != {_CONTAINER_PY_BIN} ]; then printf '%s\\n' \"$p\"; break; fi; "
                    "done"
                ),
            )
            if py_res.return_code == 0:
                py_cand = (py_res.stdout or "").strip()
                if (
                    py_cand.startswith("/")
                    and "\n" not in py_cand
                    and not any(ch.isspace() for ch in py_cand)
                    and py_cand != _CONTAINER_PY_BIN
                    and Path(py_cand).name.startswith("python")
                ):
                    runtime_env["OMB_TARGET_PYTHON_BIN"] = py_cand

            if opts.arm == "routed" and opts.catalog_mode == "local":
                host_root = _resolve_machinery_root(opts.machinery_root)
                allowed_executors = ("codex", "opencode") if opts.enable_opencode else ("codex",)
                catalog, readiness, requested_profile = build_catalog_from_local(
                    catalog_path=host_root / "model-selector" / "config" / "catalog.local.json",
                    allowed_executors=allowed_executors,
                    readiness_path=host_root / "model-selector" / ".state" / "readiness.local.json",
                )
            else:
                catalog, readiness, requested_profile = build_container_catalog(
                    arm=opts.arm,
                    fixed_model=fixed_model,
                    effort=opts.reasoning_effort,
                    tier1_model=opts.tier1_model,
                    tier2_model=opts.tier2_model,
                    tier3_model=opts.tier3_model,
                )
            task_id = f"HARBOR-{opts.arm.upper()}"
            plan = build_harbor_plan(
                instruction=rendered_instruction,
                repo_path=repo_path,
                task_id=task_id,
                plan_id=f"harbor-{opts.arm}",
                requested_profile=requested_profile,
            )

            codex_auth_path = _resolve_codex_auth_file(opts)
            codex_auth_json = (
                codex_auth_path.read_text(encoding="utf-8") if codex_auth_path is not None else None
            )
            codex_home_files = _build_codex_home_files(runtime_env, codex_auth_json=codex_auth_json)

            # Upload plan, catalog, readiness, and isolated CODEX_HOME config/auth into /tmp/omb-harbor.
            await self.exec_as_root(
                environment,
                command=f"umask 077; mkdir {_CONTAINER_WORK_TMP} && mkdir -p {_CONTAINER_STATE_DIR} "
                        f"{_CONTAINER_CODEX_HOME} {shlex.quote(self.environment_logs_dir.as_posix())}",
            )
            work_created = True
            with tempfile.TemporaryDirectory(prefix="omb-harbor-cfg-") as cfg_dir:
                cfg_root = Path(cfg_dir)
                (cfg_root / "plan.json").write_text(
                    json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8"
                )
                (cfg_root / "catalog.json").write_text(
                    json.dumps(catalog, indent=2, ensure_ascii=False), encoding="utf-8"
                )
                (cfg_root / "readiness.json").write_text(
                    json.dumps(readiness, indent=2, ensure_ascii=False), encoding="utf-8"
                )
                (cfg_root / "readiness.json").chmod(0o600)
                codex_dir = cfg_root / "codex-home"
                codex_dir.mkdir(mode=0o700)
                for fname, content in codex_home_files.items():
                    dest = codex_dir / fname
                    dest.write_text(content, encoding="utf-8")
                    dest.chmod(0o600)
                await environment.upload_dir(cfg_root, _CONTAINER_WORK_TMP)
            id_res = await environment.exec(command="id -u; id -g")
            id_lines = (id_res.stdout or "").strip().splitlines() if id_res.return_code == 0 else []
            owner = (
                f"{id_lines[0].strip()}:{id_lines[1].strip()}"
                if len(id_lines) == 2 and id_lines[0].strip().isdigit() and id_lines[1].strip().isdigit()
                else "0:0"
            )
            await self.exec_as_root(
                environment,
                command=(
                    f"chmod 700 {_CONTAINER_CODEX_HOME} && "
                    f"chown -R {shlex.quote(owner)} {_CONTAINER_WORK_TMP} && "
                    f"chmod 700 {_CONTAINER_WORK_TMP} {_CONTAINER_STATE_DIR} {_CONTAINER_CODEX_HOME} && "
                    f"chmod 600 {_CONTAINER_WORK_TMP}/readiness.json {_CONTAINER_CODEX_HOME}/*"
                ),
            )

            if not had_git:
                await self.exec_as_agent(
                    environment,
                    command=(
                        f"cd {shlex.quote(repo_path)} && "
                        "git init -q && "
                        "git config user.email 'harbor@local' && "
                        "git config user.name 'Harbor Eval' && "
                        "git add -A && "
                        "git commit -q --allow-empty -m 'harbor baseline'"
                    ),
                )
                git_initialized = True

            cmd_parts = build_omb_runner_command(
                plan_path=f"{_CONTAINER_WORK_TMP}/plan.json",
                task_id=task_id,
                repo_path=repo_path,
                state_dir=_CONTAINER_STATE_DIR,
                readiness_path=f"{_CONTAINER_WORK_TMP}/readiness.json",
                catalog_path=f"{_CONTAINER_WORK_TMP}/catalog.json",
                verify_deep_code=opts.verify_deep_code,
                verify_code_test=opts.verify_code_test,
                live_selector=live_selector,
                max_retries=opts.max_retries,
            )
            shell_cmd = (
                f"echo $$ > {shlex.quote(_CONTAINER_RUNNER_PID)}; "
                f"exec {' '.join(shlex.quote(p) for p in cmd_parts)} "
                f"> {shlex.quote(log_file)} 2>&1"
            )
            exec_started = True
            res = await environment.exec(
                command=shell_cmd,
                env=runtime_env,
            )
            exit_code = res.return_code
            exec_completed = True

            if opts.arm == "routed" and opts.review_fallback and exit_code == 11:
                first_summary = await environment.exec(command=shlex.join([
                    _CONTAINER_PY_BIN, "-I", f"{_CONTAINER_MACHINERY_ROOT}/trial_summary.py",
                    _CONTAINER_STATE_DIR, summary_file, opts.arm, self.model_name or "", str(exit_code),
                ]))
                first_meta: dict[str, Any] = {}
                if first_summary.return_code == 0 and (first_summary.stdout or "").strip():
                    try:
                        parsed_first = json.loads(first_summary.stdout)
                        if isinstance(parsed_first, dict):
                            first_meta = parsed_first
                    except json.JSONDecodeError:
                        pass
                review_reason = first_meta.get("last_transition_reason")
                if (
                    first_meta.get("omb_state") == "PAUSED_APPROVAL"
                    and review_reason in ("selector_needs_review", "selector_needs_clarification")
                ):
                    fallback_profile = select_review_fallback_profile(catalog, readiness)
                    if fallback_profile:
                        review_log = (self.environment_logs_dir / "omb-runner-selector-review.log").as_posix()
                        await self.exec_as_root(
                            environment,
                            command=f"cp {shlex.quote(log_file)} {shlex.quote(review_log)} 2>/dev/null || true",
                        )
                        fallback_task_id = f"{task_id}-APPROVED"
                        fallback_plan = build_harbor_plan(
                            instruction=rendered_instruction,
                            repo_path=repo_path,
                            task_id=fallback_task_id,
                            plan_id=f"harbor-{opts.arm}-approved",
                            requested_profile=fallback_profile,
                        )
                        fallback_plan_remote = f"{_CONTAINER_WORK_TMP}/plan-fallback.json"
                        with tempfile.TemporaryDirectory(prefix="omb-harbor-fb-") as fb_dir:
                            fb_plan_local = Path(fb_dir) / "plan-fallback.json"
                            fb_plan_local.write_text(
                                json.dumps(fallback_plan, indent=2, ensure_ascii=False), encoding="utf-8"
                            )
                            await environment.upload_file(fb_plan_local, fallback_plan_remote)
                        await self.exec_as_root(
                            environment,
                            command=(
                                f"chown {shlex.quote(owner)} {shlex.quote(fallback_plan_remote)} && "
                                f"chmod 600 {shlex.quote(fallback_plan_remote)}"
                            ),
                        )
                        fallback_cmd = build_omb_runner_command(
                            plan_path=fallback_plan_remote,
                            task_id=fallback_task_id,
                            repo_path=repo_path,
                            state_dir=_CONTAINER_STATE_DIR,
                            readiness_path=f"{_CONTAINER_WORK_TMP}/readiness.json",
                            catalog_path=f"{_CONTAINER_WORK_TMP}/catalog.json",
                            verify_deep_code=opts.verify_deep_code,
                            verify_code_test=opts.verify_code_test,
                            live_selector=False,
                            max_retries=opts.max_retries,
                        )
                        fallback_shell_cmd = (
                            f"echo $$ > {shlex.quote(_CONTAINER_RUNNER_PID)}; "
                            f"exec {' '.join(shlex.quote(p) for p in fallback_cmd)} "
                            f"> {shlex.quote(log_file)} 2>&1"
                        )
                        exec_completed = False
                        res2 = await environment.exec(
                            command=fallback_shell_cmd,
                            env=runtime_env,
                        )
                        exit_code = res2.return_code
                        exec_completed = True
                        review_fallback_info = {
                            "selector_review_fallback": True,
                            "selector_review_reason": review_reason,
                            "selector_review_fallback_profile": fallback_profile,
                        }
        finally:
            # Ensure no background omb-runner process survives cancellation/timeout in shared containers.
            if exec_started and not exec_completed:
                try:
                    await self.exec_as_root(
                        environment,
                        command=(
                            f"if [ -f {shlex.quote(_CONTAINER_RUNNER_PID)} ]; then "
                            f"  PID=\"$(cat {shlex.quote(_CONTAINER_RUNNER_PID)} 2>/dev/null || true)\"; "
                            "  if [ -n \"$PID\" ]; then "
                            "    PGID=\"$(ps -o pgid= -p \"$PID\" 2>/dev/null | tr -d ' ' || true)\"; "
                            "    kill -TERM \"$PID\" 2>/dev/null || true; "
                            "    [ -n \"$PGID\" ] && kill -TERM -- -\"$PGID\" 2>/dev/null || true; "
                            "    sleep 1; "
                            "    kill -KILL \"$PID\" 2>/dev/null || true; "
                            "    [ -n \"$PGID\" ] && kill -KILL -- -\"$PGID\" 2>/dev/null || true; "
                            "  fi; "
                            "fi"
                        ),
                    )
                except Exception:
                    pass
            # Extract omb-runner SQLite run telemetry into environment_logs_dir and scrub all staged credentials.
            try:
                if work_created:
                    summary = await environment.exec(command=shlex.join([
                        _CONTAINER_PY_BIN, "-I", f"{_CONTAINER_MACHINERY_ROOT}/trial_summary.py",
                        _CONTAINER_STATE_DIR, summary_file, opts.arm, self.model_name or "", str(exit_code),
                    ]))
                    if summary.return_code == 0 and (summary.stdout or "").strip():
                        try:
                            metadata = json.loads(summary.stdout)
                        except json.JSONDecodeError:
                            pass
                    if review_fallback_info:
                        metadata.update(review_fallback_info)
                        await environment.exec(command=shlex.join([
                            _CONTAINER_PY_BIN, "-I", "-c",
                            "import json, pathlib, sys; "
                            "pathlib.Path(sys.argv[1]).write_text("
                            "json.dumps(json.loads(sys.argv[2]), indent=2), encoding='utf-8')",
                            summary_file,
                            json.dumps(metadata),
                        ]))
            finally:
                try:
                    await self._scrub_credentials(
                        environment,
                        include_codex=work_created,
                        include_opencode=True,
                    )
                finally:
                    if git_initialized and repo_path:
                        await environment.exec(command=f"find {shlex.quote(repo_path)}/.git -depth -delete")

        meta: dict[str, Any] = {
            **metadata,
            "arm": opts.arm,
            "omb_exit_code": exit_code,
        }
        context.metadata = {**(context.metadata or {}), **meta}
        omb_state = str(metadata.get("omb_state") or "UNKNOWN")
        pause_reason = str(metadata.get("pause_reason") or "")
        last_reason = str(metadata.get("last_transition_reason") or "")
        if exit_code or omb_state != "DONE":
            if exit_code == 10 or omb_state == "PAUSED_QUOTA" or pause_reason == "quota_exhausted":
                raise ApiRateLimitError(
                    f"omb-runner paused on quota/rate-limit (exit {exit_code}, state={omb_state}, reason={pause_reason})"
                )
            if bool(metadata.get("auth_error")) or last_reason == "all_candidates_auth_error":
                raise AgentAuthenticationError(
                    f"omb-runner failed on authentication (exit {exit_code}, state={omb_state}, reason={last_reason or 'auth_error'})"
                )
            raise NonZeroAgentExitCodeError(
                f"omb-runner did not complete (exit {exit_code}, state={omb_state}); inspect omb-runner.log"
            )


class OmbRunnerFixedOptions(OmbRunnerOptions):
    """Options locked to Arm B (fixed single-model harness lift)."""

    arm: Literal["fixed"] = Field(
        default="fixed",
        description="Fixed to 'fixed' (Arm B).",
    )


class OmbRunnerRoutedOptions(OmbRunnerOptions):
    """Options locked to Arm C (routed multi-executor harness)."""

    arm: Literal["routed"] = Field(
        default="routed",
        description="Fixed to 'routed' (Arm C).",
    )


class OmbRunnerFixedAgent(OmbRunnerAgent):
    """Arm B Harbor agent with a distinct agent name and arm='fixed' option lock."""

    options_model: ClassVar[type[InstalledAgentOptions] | None] = OmbRunnerFixedOptions

    @staticmethod
    @override
    def name() -> str:
        return "omb-runner-fixed"


class OmbRunnerRoutedAgent(OmbRunnerAgent):
    """Arm C Harbor agent with a distinct agent name and arm='routed' option lock."""

    options_model: ClassVar[type[InstalledAgentOptions] | None] = OmbRunnerRoutedOptions

    @staticmethod
    @override
    def name() -> str:
        return "omb-runner-routed"
