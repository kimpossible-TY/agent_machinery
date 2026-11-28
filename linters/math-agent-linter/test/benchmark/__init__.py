"""Calibration and benchmark harness for math-agent-linter."""

from __future__ import annotations

from pathlib import Path

BENCHMARK_DIR = Path(__file__).resolve().parent
DEFAULT_MANIFEST_PATH = BENCHMARK_DIR / "manifest.json"
DEFAULT_PDE_REPO_ROOT = Path(
    "/Users/taeyoung/Documents/Department_of_Defense_Typst/study/Partial_Differential_Equations"
)

__all__ = [
    "BENCHMARK_DIR",
    "DEFAULT_MANIFEST_PATH",
    "DEFAULT_PDE_REPO_ROOT",
]
