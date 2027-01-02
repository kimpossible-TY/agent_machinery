"""Small runtime-only bundles. Never recursively copy a developer checkout."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import sys


def _planner_root_from_bin(bin_path: Path) -> Path | None:
    try:
        resolved = bin_path.expanduser().resolve()
    except OSError:
        return None
    if resolved.is_file():
        candidate = resolved.parents[1] if len(resolved.parents) >= 2 else None
        if candidate and (candidate / "src" / "task_planner" / "cli.py").is_file():
            return candidate
        try:
            if resolved.stat().st_size <= 4096:
                text = resolved.read_text(encoding="utf-8", errors="ignore")
                for line in text.splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    try:
                        tokens = shlex.split(stripped)
                    except ValueError:
                        continue
                    for tok in tokens:
                        if tok.endswith("/bin/task-planner") or tok.endswith("task-planner"):
                            p = Path(tok).expanduser()
                            if p.is_absolute() and p.is_file():
                                target = p.resolve()
                                root_cand = target.parents[1] if len(target.parents) >= 2 else None
                                if root_cand and (root_cand / "src" / "task_planner" / "cli.py").is_file():
                                    return root_cand
        except OSError:
            return None
    return None


def resolve_task_planner_root(root: Path, planner_root: Path | None = None) -> Path:
    """Resolve task-planner repo root from explicit arg, env overrides, sibling checkout, or PATH."""
    candidates: list[Path] = []
    if planner_root is not None:
        candidates.append(Path(planner_root).expanduser().resolve())
    env_root = os.environ.get("OMB_TASK_PLANNER_ROOT")
    if env_root:
        candidates.append(Path(env_root).expanduser().resolve())
    env_bin = os.environ.get("OMB_TASK_PLANNER_BIN")
    if env_bin:
        found = _planner_root_from_bin(Path(env_bin))
        if found is not None:
            candidates.append(found)
    candidates.append(root / "task-planner")
    candidates.append(root.parent / "task-planner")
    which_bin = shutil.which("task-planner")
    if which_bin:
        found = _planner_root_from_bin(Path(which_bin))
        if found is not None:
            candidates.append(found)

    for cand in candidates:
        if (cand / "src" / "task_planner" / "cli.py").is_file():
            return cand.resolve()
    return root.parent / "task-planner"


def stage(
    root: Path,
    destination: Path,
    *,
    include_harbor: bool = False,
    planner_root: Path | None = None,
) -> None:
    root = root.resolve()
    planner = resolve_task_planner_root(root, planner_root=planner_root)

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
                     "scripts/run_on_gcp_vm.sh", "scripts/setup_gcp_vm.sh", "scripts/sync_to_gcp_vm.sh",
                     "test/test_omb_harbor.py", "jobs/pilot_swebench_3arm.yaml", "jobs/smoke_swebench_1task.yaml",
                     "jobs/pilot_swebenchpro_2arm.yaml", "jobs/smoke_swebenchpro_1task.yaml",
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
