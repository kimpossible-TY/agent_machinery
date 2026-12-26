"""Selector JSON CLI transport. Keep standalone copies identical to model-selector."""
import json
import os
from pathlib import Path
import subprocess


def _selector_env(config) -> dict[str, str]:
    src = str(config.model_selector_root / "src")
    prev = os.environ.get("PYTHONPATH", "")
    return {"PYTHONPATH": f"{src}:{prev}" if prev else src}


def _run_json_tool(argv: list[str], *, cwd: Path | None = None, env: dict | None = None,
                   timeout: int = 60, input_text: str | None = None) -> tuple[int, dict | None, str]:
    merged_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "NO_COLOR": "1"}
    if env:
        merged_env.update(env)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            env=merged_env,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, None, "json_tool_timeout"
    except (OSError, ValueError):
        return 1, None, "json_tool_execution_failed"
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
