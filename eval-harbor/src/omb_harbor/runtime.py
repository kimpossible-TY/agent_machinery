"""Small runtime-only bundles. Never recursively copy a developer checkout."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys


def stage(root: Path, destination: Path, *, include_harbor: bool = False) -> None:
    root = root.resolve()
    planner = root / "task-planner"
    if not planner.exists():
        planner = root.parent / "task-planner"

    def copy(source: Path, relative: Path) -> None:
        if not source.is_file() or source.resolve() != source:
            raise ValueError(f"missing or unsafe runtime file: {relative}")
        dest = destination / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        dest.chmod(0o700 if source.stat().st_mode & 0o100 else 0o600)

    for name, package in (("runner", "omb_runner"), ("model-selector", "model_selector"),
                          ("task-planner", "task_planner")):
        directory = planner if name == "task-planner" else root / name
        src_root = directory / "src"
        if not (src_root / package / "cli.py").is_file():
            raise FileNotFoundError(f"{name}/src/{package}/cli.py required")
        if name == "model-selector" and not (src_root / "decision_engine").is_dir():
            raise FileNotFoundError("model-selector/src/decision_engine required")
        for path in src_root.rglob("*"):
            rel_src = path.relative_to(src_root)
            if any(p.startswith(".") or p == "__pycache__" or p.endswith(".egg-info") for p in rel_src.parts):
                continue
            if path.suffix == ".py" or (path.parent.name == "schemas" and path.suffix == ".json"):
                copy(path, Path(name) / path.relative_to(directory))
    for file in ("runner/bin/omb-runner", "common-tools/bin/omb-common", "common-tools/common_tools.py", "common-tools/catalog.json",
                 "model-selector/config/catalog.local.json"):
        copy(root / file, Path(file))
    copy(Path(__file__).resolve().with_name("trial_summary.py"), Path("trial_summary.py"))
    if include_harbor:
        copy(root / "model-selector/pyproject.toml", Path("model-selector/pyproject.toml"))
        package = root / "eval-harbor"
        for glob in ("src/omb_harbor/*.py", "scripts/compare_results.py", "scripts/extract_results.py",
                     "scripts/run_on_gcp_vm.sh", "scripts/setup_gcp_vm.sh",
                     "test/test_omb_harbor.py", "jobs/pilot_swebench_3arm.yaml", "jobs/smoke_swebench_1task.yaml",
                     "pyproject.toml", "README.md"):
            for path in package.glob(glob):
                copy(path, path.relative_to(root))
        from .plan_bridge import build_catalog_from_local
        selector = Path("model-selector")
        readiness = selector / ".state/readiness.local.json"
        _, overlay, _ = build_catalog_from_local(catalog_path=root / selector / "config/catalog.local.json",
                                                 readiness_path=root / readiness)
        (destination / readiness).parent.mkdir(parents=True, exist_ok=True)
        (destination / readiness).write_text(json.dumps(overlay), encoding="utf-8")
        (destination / readiness).chmod(0o600)


if __name__ == "__main__":
    stage(Path(sys.argv[1]), Path(sys.argv[2]), include_harbor=True)
