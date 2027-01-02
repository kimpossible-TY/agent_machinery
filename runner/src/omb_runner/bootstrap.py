"""Repository bootstrap (`init`), environment diagnostics (`doctor`), and built-in checks (`check`)."""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import time
import subprocess

from .catalog_schema import validate_catalog
from .route_binding import normalize_legacy_ranks
from .readiness_schema import apply_readiness, load_readiness

from . import __version__
from .config import RunnerConfig
from . import push_gate
from . import repo_profile

VALID_PRESETS = ("minimal", "strict")

BUILTIN_CHECKS: dict[str, str] = {
    "findings": "check-findings.py",
    "test-deletions": "check-test-deletions.py",
    "task-evidence": "check-task-evidence.py",
    "openspec-conflicts": "check-openspec-conflicts.py",
    "workflows": "check-workflows.py",
}

REVIEW_CONTEXT_CANDIDATES: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "docs/ARCHITECTURE.md",
    "docs/INVARIANTS.md",
    "openspec/config.yaml",
)

EXAMPLE_CHECK_SCRIPT = '''#!/usr/bin/env python3
"""Example repo-local invariant check for omb-runner.

Register this script in .omb-runner.json under `invariant_rules` to run it
automatically during gating and/or pre-push verification.
"""
import sys


def main() -> int:
    # Add repository-specific invariant assertions here.
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _ensure_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink path: {path}")


def _is_regular_file(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _is_regular_dir(path: Path) -> bool:
    return not path.is_symlink() and path.is_dir()


def _read_regular_text(path: Path) -> str | None:
    if path.is_symlink():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        stream = os.fdopen(fd, "r", encoding="utf-8", errors="replace")
    except Exception:
        os.close(fd)
        return None
    with stream:
        return stream.read()


def _write_regular_file_nofollow(path: Path, content: str, *, mode: int = 0o644) -> None:
    _ensure_not_symlink(path)
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, mode)
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with stream:
        stream.write(content)
    os.chmod(path, mode)


def _ensure_dir_nofollow(path: Path, *, mode: int = 0o755) -> None:
    _ensure_not_symlink(path)
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"expected directory path, got non-directory: {path}")
        return
    path.mkdir(parents=True, exist_ok=True, mode=mode)


def _detect_default_branch(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                str(repo_root),
                "symbolic-ref",
                "--short",
                "refs/remotes/origin/HEAD",
            ],
            capture_output=True,
            text=True,
            env=repo_profile.clean_git_env(),
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and out:
        return out
    return None


def _node_package(package_json_path: Path) -> dict:
    raw = _read_regular_text(package_json_path) if _is_regular_file(package_json_path) else None
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _declared_node_test(data: dict) -> str | None:
    """Only a single known test runner can be checked against one summary."""
    scripts = data.get("scripts")
    script = scripts.get("test") if isinstance(scripts, dict) else None
    if isinstance(script, str) and re.fullmatch(
            r"(?:node --test|vitest run)(?: [\w@./*+:=-]+)*|vitest", script.strip()):
        return script.strip()
    return None


def declared_npm_test(repo_root: str | Path) -> str | None:
    return _declared_node_test(_node_package(Path(repo_root) / "package.json"))


def _detect_node_test_command(package_json_path: Path) -> str:
    data = _node_package(package_json_path)
    if not data:
        return "npm test"
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    dev_deps = data.get("devDependencies") if isinstance(data.get("devDependencies"), dict) else {}
    test_script = _declared_node_test(data)
    if scripts.get("pretest") or scripts.get("posttest"):
        return "npm test"
    # Keep simple runner invocations visible to test-log. Let the package
    # manager handle quoting, compound commands and other test runners.
    if test_script and test_script.startswith("node --test"):
        return test_script
    if test_script and test_script.startswith("vitest run"):
        return "npx " + test_script
    if test_script == "vitest" or (not str(scripts.get("test", "")).strip() and "vitest" in dev_deps):
        return "npx vitest run"
    return "npm test"


def _check_directory(config: RunnerConfig, filename: str) -> Path:
    source = config.runner_root / "scripts"
    module = Path(__file__).resolve()
    if module == (config.runner_root / "src/omb_runner/bootstrap.py").resolve():
        return source

    # Wheel data lives outside site-packages. Follow this installation's
    # RECORD, including for --user installs, never another runner on PATH.
    import csv
    from importlib.metadata import PackageNotFoundError, distribution

    try:
        installed = distribution("omb-runner")
    except PackageNotFoundError:
        return source
    if Path(installed.locate_file("omb_runner/bootstrap.py")).resolve() != module:
        return source
    relative = "share/omb-runner/checks"
    # pip --target moves share/ next to the package. Python 3.12+ can
    # filter relocated entries out of Distribution.files, so read RECORD.
    for row in csv.reader((installed.read_text("RECORD") or "").splitlines()):
        if row and PurePosixPath(row[0]).match(f"{relative}/{filename}"):
            adjacent = Path(installed.locate_file(relative))
            if adjacent.exists() or adjacent.is_symlink():
                return adjacent
            return Path(installed.locate_file(row[0])).parent
    raise FileNotFoundError(f"built-in check script missing from installation: {filename}")


def run_builtin_check(
    config: RunnerConfig,
    check_name: str,
    extra_args: list[str] | None = None,
) -> int:
    """Run one of the bundled generic check scripts, inheriting stdout/stderr."""
    if check_name not in BUILTIN_CHECKS:
        valid = ", ".join(sorted(BUILTIN_CHECKS))
        raise ValueError(f"unknown built-in check {check_name!r}; valid checks: {valid}")

    scripts_dir = _check_directory(config, BUILTIN_CHECKS[check_name])
    _ensure_not_symlink(scripts_dir)
    script_path = scripts_dir / BUILTIN_CHECKS[check_name]
    _ensure_not_symlink(script_path)
    if not script_path.is_file():
        raise FileNotFoundError(f"built-in check script missing: {script_path}")

    passthrough = list(extra_args or [])
    if passthrough and passthrough[0] == "--":
        passthrough = passthrough[1:]

    proc = subprocess.run(
        [config.python_bin, "-B", str(script_path), *passthrough],
        check=False,
    )
    return int(proc.returncode)


def detect_repo_defaults(repo_root: Path) -> dict:
    """Inspect a repository and return detected branch, test stack, docs, and spec paths."""
    root = Path(repo_root)
    branch_base_ref = _detect_default_branch(root)

    stacks: list[str] = []
    test_rules: list[dict] = []

    # Python
    pyproject_path = root / "pyproject.toml"
    setup_py_path = root / "setup.py"
    pytest_ini_path = root / "pytest.ini"
    test_dir = root / "test"
    tests_dir = root / "tests"
    if (
        _is_regular_file(pyproject_path)
        or _is_regular_file(setup_py_path)
        or _is_regular_dir(test_dir)
        or _is_regular_dir(tests_dir)
    ):
        pyproject_text = _read_regular_text(pyproject_path) or ""
        uses_pytest = _is_regular_file(pytest_ini_path) or ("pytest" in pyproject_text.lower())
        if uses_pytest:
            py_cmd = "pytest"
        else:
            discover_dir = "tests" if (_is_regular_dir(tests_dir) and not _is_regular_dir(test_dir)) else "test"
            py_cmd = f"python3 -B -m unittest discover -s {discover_dir}"
        stacks.append("python")
        test_rules.append({
            "name": "python-tests",
            "stack": "python",
            "when_paths": ["**/*.py", "pyproject.toml", "setup.py"],
            "commands": [py_cmd],
        })

    # Node
    package_json_path = root / "package.json"
    if _is_regular_file(package_json_path):
        node_cmd = _detect_node_test_command(package_json_path)
        stacks.append("node")
        test_rules.append({
            "name": "node-tests",
            "stack": "node",
            "when_paths": ["**/*.js", "**/*.jsx", "**/*.ts", "**/*.tsx", "**/*.mjs", "**/*.cjs", "package.json"],
            "commands": [node_cmd],
        })

    # Rust
    if _is_regular_file(root / "Cargo.toml"):
        stacks.append("rust")
        test_rules.append({
            "name": "rust-tests",
            "stack": "rust",
            "when_paths": ["**/*.rs", "Cargo.toml", "Cargo.lock"],
            "commands": ["cargo test"],
        })

    # Swift
    if _is_regular_file(root / "Package.swift"):
        stacks.append("swift")
        test_rules.append({
            "name": "swift-tests",
            "stack": "swift",
            "when_paths": ["**/*.swift", "Package.swift"],
            "commands": ["swift test"],
        })

    # Go
    if _is_regular_file(root / "go.mod"):
        stacks.append("go")
        test_rules.append({
            "name": "go-tests",
            "stack": "go",
            "when_paths": ["**/*.go", "go.mod", "go.sum"],
            "commands": ["go test ./..."],
        })

    test_commands: list[str] = []
    when_paths: list[str] = []
    seen_paths: set[str] = set()
    for rule in test_rules:
        test_commands.extend(rule["commands"])
        for pat in rule["when_paths"]:
            if pat not in seen_paths:
                seen_paths.add(pat)
                when_paths.append(pat)

    review_context_files: list[str] = []
    for rel in REVIEW_CONTEXT_CANDIDATES:
        rel_posix = PurePosixPath(rel)
        cur = root
        symlink_hit = False
        for part in rel_posix.parts:
            cur = cur / part
            if cur.is_symlink():
                symlink_hit = True
                break
        if not symlink_hit and cur.is_file():
            review_context_files.append(rel)

    has_openspec = _is_regular_dir(root / "openspec")
    protected_spec_paths = [".omb/**"]
    if has_openspec:
        protected_spec_paths.append("openspec/specs/**")

    return {
        "branch_base_ref": branch_base_ref,
        "stacks": stacks,
        "test_rules": test_rules,
        "test_commands": test_commands,
        "when_paths": when_paths,
        "review_context_files": review_context_files,
        "has_openspec": has_openspec,
        "protected_spec_paths": protected_spec_paths,
    }


def build_initial_profile(repo_root: Path, *, preset: str = "minimal") -> dict:
    """Build and validate an initial `.omb-runner.json` profile for `repo_root`."""
    if preset not in VALID_PRESETS:
        raise ValueError(f"invalid preset {preset!r}; expected one of {', '.join(VALID_PRESETS)}")

    root = Path(repo_root)
    defaults = detect_repo_defaults(root)
    enforcement = "warn" if preset == "minimal" else "block"
    missing_ledger = "warn" if preset == "minimal" else "block"

    profile: dict = {
        "require_clean_commit": True,
    }
    if defaults["branch_base_ref"]:
        profile["branch_base_ref"] = defaults["branch_base_ref"]
    if preset == "strict":
        profile["require_branch_review_on_push"] = True
    if defaults["review_context_files"]:
        profile["review_context_files"] = list(defaults["review_context_files"])
    profile["protected_spec_paths"] = list(defaults["protected_spec_paths"])
    profile["missing_ledger"] = missing_ledger

    invariant_rules: list[dict] = []
    for rule in defaults["test_rules"]:
        invariant_rules.append({
            "name": rule["name"],
            "scope": "both",
            "enforcement": enforcement,
            "when_paths": list(rule["when_paths"]),
            "commands": list(rule["commands"]),
        })
    invariant_rules.extend([
        {
            "name": "open-findings",
            "scope": "push",
            "enforcement": enforcement,
            "when_paths": ["**"],
            "commands": ["omb-runner check findings"],
        },
        {
            "name": "test-deletions",
            "scope": "push",
            "enforcement": enforcement,
            "when_paths": ["**"],
            "commands": ["omb-runner check test-deletions"],
        },
    ])
    profile["invariant_rules"] = invariant_rules

    return repo_profile._validate_profile_dict(profile, root / ".omb-runner.json")


def _check_executable(path_or_cmd: str | None) -> dict:
    if not path_or_cmd or not isinstance(path_or_cmd, str):
        return {"path": None, "available": False}
    if "/" in path_or_cmd or os.sep in path_or_cmd:
        p = Path(path_or_cmd)
        available = p.is_file() and os.access(p, os.X_OK)
        return {"path": str(p), "available": available}
    resolved = shutil.which(path_or_cmd)
    return {"path": resolved or path_or_cmd, "available": resolved is not None}


def diagnose_environment(config: RunnerConfig) -> dict:
    """Check required tools, catalog, and model readiness for `omb-runner doctor`."""
    tools = {
        "python_bin": _check_executable(config.python_bin),
        "git": _check_executable("git"),
        "codex": _check_executable(config.codex_bin),
        "agy": _check_executable(config.agy_bin),
        "opencode": _check_executable(config.opencode_bin),
        "cursor": _check_executable(config.cursor_bin),
        "task_planner_bin": _check_executable(config.task_planner_bin),
        "omb_common_bin": _check_executable(config.omb_common_bin),
        "agent_desktop_bin": _check_executable(config.agent_desktop_bin),
        "cua_driver_bin": _check_executable(config.cua_driver_bin),
    }

    catalog_exists = config.default_catalog.is_file()
    catalog_info = {
        "path": str(config.default_catalog),
        "exists": catalog_exists,
    }

    readiness_path = config.default_readiness
    readiness_exists = readiness_path.is_file()
    available_profile_ids: list[str] = []
    total_profiles = 0
    readiness_error: str | None = None
    if readiness_exists:
        try:
            loaded = load_readiness(readiness_path)
            total_profiles = len(loaded["profiles"])
            if catalog_exists:
                catalog = json.loads(config.default_catalog.read_text(encoding="utf-8"))
                if not isinstance(catalog, dict) or not isinstance(catalog.get("profiles"), list):
                    raise ValueError("invalid catalog")
                catalog = normalize_legacy_ranks(catalog)
                validate_catalog(catalog)
                apply_readiness(catalog, loaded, int(time.time()))
                total_profiles = len(catalog["profiles"])
                available_profile_ids = sorted(
                    p["id"] for p in catalog["profiles"]
                    if p["availability"] == "available" and p["environment"] == "local"
                    and tools.get(p["executor"], {}).get("available")
                )
        except (OSError, ValueError, RecursionError) as exc:
            readiness_error = str(exc)

    available_count = len(available_profile_ids)
    readiness_info: dict = {
        "path": str(readiness_path),
        "exists": readiness_exists,
        "total_profiles": total_profiles,
        "available_profiles": available_count,
        "available_profile_ids": available_profile_ids,
    }
    if readiness_error is not None:
        readiness_info["error"] = readiness_error

    agent_clis = ("codex", "agy", "opencode", "cursor")
    any_agent_cli = any(tools[name]["available"] for name in agent_clis)

    hints: list[str] = []
    if not tools["python_bin"]["available"]:
        hints.append(f"Install or configure OMB_PYTHON_BIN (checked {config.python_bin}).")
    if not tools["git"]["available"]:
        hints.append("Install git and ensure it is on PATH.")
    if not any_agent_cli:
        hints.append("Install at least one coding CLI (codex, agy, opencode, or cursor) or configure OMB_*_BIN.")
    if not tools["task_planner_bin"]["available"]:
        hints.append(f"task-planner not found at {config.task_planner_bin}; set OMB_TASK_PLANNER_BIN if using plan-driven runs.")
    if not tools["omb_common_bin"]["available"]:
        hints.append(f"omb-common not found at {config.omb_common_bin}; set OMB_COMMON_BIN if using shared tooling.")
    if not catalog_exists:
        hints.append(f"Model catalog missing at {config.default_catalog}; set OMB_DEFAULT_CATALOG or create catalog.local.json.")
    if not readiness_exists:
        hints.append(
            f"Readiness file missing at {readiness_path}; run model-selector update-readiness to mark available profiles."
        )
    elif readiness_error is not None:
        hints.append(f"Check readiness and model catalog ({readiness_error}).")
    elif available_count == 0:
        hints.append(
            f"No available model profiles in {readiness_path}; mark at least one profile available via model-selector."
        )

    ready = (
        tools["python_bin"]["available"]
        and tools["git"]["available"]
        and any_agent_cli
        and catalog_exists
        and readiness_error is None
        and available_count > 0
    )

    return {
        "schema_version": 1,
        "tool_version": __version__,
        "status": "ok",
        "ready": ready,
        "tools": tools,
        "catalog": catalog_info,
        "readiness": readiness_info,
        "hints": hints,
    }


def init_repo(
    config: RunnerConfig,
    *,
    repo_root: str,
    preset: str = "minimal",
    external: bool = False,
    with_checks: bool = False,
    install_hook: bool = True,
    force: bool = False,
    dry_run: bool = False,
) -> dict:
    """Bootstrap omb-runner profile, findings ledger, optional checks, and pre-push hook."""
    if preset not in VALID_PRESETS:
        raise ValueError(f"invalid preset {preset!r}; expected one of {', '.join(VALID_PRESETS)}")

    raw_repo = Path(repo_root)
    _ensure_not_symlink(raw_repo)
    repo_path = raw_repo.resolve()
    if not repo_path.is_dir():
        raise ValueError(f"invalid_repo_root:{repo_root}")

    profile = build_initial_profile(repo_path, preset=preset)

    if external:
        canonical_root = repo_profile.resolve_canonical_repo_root(repo_path)
        _ensure_not_symlink(config.state_dir)
        profiles_dir = config.state_dir / "repo-profiles"
        _ensure_not_symlink(profiles_dir)
        profile_path = profiles_dir / f"{canonical_root.name}.json"
    else:
        profile_path = repo_path / ".omb-runner.json"

    _ensure_not_symlink(profile_path)

    targets: list[tuple[Path, str, int, list[Path]]] = [
        (
            profile_path,
            json.dumps(profile, ensure_ascii=False, indent=2) + "\n",
            0o644,
            [profile_path.parent] if external else [],
        ),
    ]

    if not external:
        omb_dir = repo_path / ".omb"
        _ensure_not_symlink(omb_dir)
        ledger_path = omb_dir / "open-findings.json"
        _ensure_not_symlink(ledger_path)
        targets.append((ledger_path, '{"findings": []}\n', 0o644, [omb_dir]))

        if with_checks:
            checks_dir = omb_dir / "checks"
            _ensure_not_symlink(checks_dir)
            example_check_path = checks_dir / "check-example.py"
            _ensure_not_symlink(example_check_path)
            targets.append((example_check_path, EXAMPLE_CHECK_SCRIPT, 0o755, [omb_dir, checks_dir]))

    written: list[str] = []
    planned: list[str] = []
    skipped_existing: list[str] = []

    for target_path, content, mode, dirs_to_create in targets:
        _ensure_not_symlink(target_path)
        if target_path.exists() and not force:
            skipped_existing.append(str(target_path))
            continue
        planned.append(str(target_path))
        if dry_run:
            continue
        for d in dirs_to_create:
            _ensure_dir_nofollow(d, mode=0o755)
        _write_regular_file_nofollow(target_path, content, mode=mode)
        written.append(str(target_path))

    if not install_hook:
        hook_info: dict = {"status": "skipped", "reason": "disabled"}
    else:
        try:
            hook_info = push_gate.install_pre_push_hook(
                config,
                repo_root=str(repo_path),
                force=force,
                dry_run=dry_run,
            )
        except push_gate.RunnerError as exc:
            hook_info = {"status": "skipped", "error": str(exc)}

    return {
        "schema_version": 1,
        "tool_version": __version__,
        "status": "ok",
        "dry_run": dry_run,
        "preset": preset,
        "external": external,
        "repo_root": str(repo_path),
        "profile_path": str(profile_path),
        "profile": profile,
        "written": written,
        "planned": planned,
        "skipped_existing": skipped_existing,
        "hook": hook_info,
        "doctor": diagnose_environment(config),
    }
