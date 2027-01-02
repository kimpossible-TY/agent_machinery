"""Pure-Python bridge between Harbor task instructions and omb-runner artifacts."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


def strip_provider_prefix(model_name: str | None, default: str = "gpt-6.3-astra") -> str:
    """Normalize Harbor 'provider/model' strings (e.g. 'openai/gpt-6.3-astra') for Codex."""
    if not model_name or not model_name.strip():
        return default
    raw = model_name.strip()
    if "/" in raw:
        return raw.split("/", 1)[1].strip() or default
    return raw


def _summarize_title(instruction: str, max_len: int = 72) -> str:
    first_line = next(
        (line.strip() for line in instruction.splitlines() if line.strip()),
        "Harbor benchmark task",
    )
    cleaned = re.sub(r"\s+", " ", first_line)
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def build_harbor_plan(
    *,
    instruction: str,
    repo_path: str,
    task_id: str = "HARBOR-001",
    plan_id: str = "harbor-pilot",
    requested_profile: str | None = None,
    verification_commands: list[str] | None = None,
) -> dict[str, Any]:
    """Build a minimal schema-v1 plan.json accepted by `omb-runner start`."""
    task: dict[str, Any] = {
        "task_id": task_id,
        "title": _summarize_title(instruction),
        "goal": instruction.strip(),
        "depends_on": [],
        "acceptance": [
            "Inspect the checked-out repository and its existing tests to locate the root cause of the issue described in the goal.",
            "Implement a minimal fix that satisfies the reported behavior and existing repository contracts without breaking adjacent functionality.",
            "Add or update regression tests covering the reported issue and confirm they pass alongside existing relevant tests in the repository.",
        ],
        "verification": verification_commands if verification_commands is not None else ["git diff --check HEAD"],
        "write_paths": ["."],
        "read_paths": [],
        "resources": [],
        "required_tools": ["repository", "shell"],
        "environment": "local",
        "role": "worker",
    }
    if requested_profile:
        task["requested_profile"] = requested_profile

    return {
        "schema_version": 1,
        "plan_id": plan_id,
        "project_root": repo_path,
        "goal": _summarize_title(instruction, max_len=160),
        "tasks": [task],
    }


def build_container_catalog(
    *,
    arm: str,
    fixed_model: str = "gpt-6.3-astra",
    effort: str = "high",
    tier1_model: str = "gpt-6-luna",
    tier2_model: str = "gpt-6.1-terra",
    tier3_model: str = "gpt-6.3-astra",
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Create container-local (catalog, readiness, requested_profile) for Arm B or Arm C.

    - arm == "fixed" (Arm B): single codex profile pinned to `fixed_model`.
    - arm == "routed" (Arm C): 3-tier codex profiles routed by `model-selector` (`decision_engine`).
    """
    if arm not in {"fixed", "routed"}:
        raise ValueError(f"Unsupported arm {arm!r}; expected 'fixed' or 'routed'")

    if arm == "fixed":
        profile_id = "codex-fixed"
        profiles = [
            {
                "id": profile_id,
                "executor": "codex",
                "model": strip_provider_prefix(fixed_model),
                "effort": effort,
                "quota_group": "openai-api",
                "capability_tier": 3,
                "usage_rank": 1,
                "latency_rank": 1,
                "priority": 1,
                "environment": "local",
                "tools": ["repository", "shell"],
                "availability": "available",
            }
        ]
        routing_prefs = {
            role: [profile_id]
            for role in (
                "routine",
                "implementation",
                "deep_reasoning",
                "analysis",
                "code-tester",
                "code-reviewer",
                "docs-auditor",
            )
        }
        requested_profile: str | None = profile_id
    else:
        profiles = [
            {
                "id": "codex-tier1",
                "executor": "codex",
                "model": strip_provider_prefix(tier1_model),
                "effort": "medium",
                "quota_group": "openai-api",
                "capability_tier": 1,
                "usage_rank": 1,
                "latency_rank": 1,
                "priority": 1,
                "environment": "local",
                "tools": ["repository", "shell"],
                "availability": "available",
            },
            {
                "id": "codex-tier2",
                "executor": "codex",
                "model": strip_provider_prefix(tier2_model),
                "effort": effort,
                "quota_group": "openai-api",
                "capability_tier": 2,
                "usage_rank": 2,
                "latency_rank": 2,
                "priority": 2,
                "environment": "local",
                "tools": ["repository", "shell"],
                "availability": "available",
            },
            {
                "id": "codex-tier3",
                "executor": "codex",
                "model": strip_provider_prefix(tier3_model),
                "effort": effort,
                "quota_group": "openai-api",
                "capability_tier": 3,
                "usage_rank": 3,
                "latency_rank": 3,
                "priority": 3,
                "environment": "local",
                "tools": ["repository", "shell"],
                "availability": "available",
            },
        ]
        routing_prefs = {
            "routine": ["codex-tier1", "codex-tier2", "codex-tier3"],
            "implementation": ["codex-tier2", "codex-tier3", "codex-tier1"],
            "deep_reasoning": ["codex-tier3", "codex-tier2"],
            "analysis": ["codex-tier2", "codex-tier3"],
            "code-tester": ["codex-tier2", "codex-tier3"],
            "code-reviewer": ["codex-tier3", "codex-tier2"],
            "docs-auditor": ["codex-tier2", "codex-tier3"],
        }
        requested_profile = None

    catalog = {
        "version": f"harbor-container-{arm}-v1",
        "routing_preferences": routing_prefs,
        "profiles": profiles,
    }
    readiness = {
        "schema_version": 1,
        "updated_at": 0,
        "quota_groups": {},
        "profiles": {p["id"]: {} for p in profiles},
    }
    return catalog, readiness, requested_profile


def build_catalog_from_local(
    *,
    catalog_path: Path,
    allowed_executors: tuple[str, ...] = ("codex", "opencode"),
    readiness_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], None]:
    """Filter real `model-selector/config/catalog.local.json` for container-supported executors.

    Preserves operator routing_preferences priority order and capability tiers while
    dropping executors that cannot run inside the Docker sandbox (e.g. desktop-only `agy`).
    """
    raw_catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    allowed = set(allowed_executors)

    kept_profiles: list[dict[str, Any]] = []
    kept_ids: set[str] = set()
    for profile in raw_catalog.get("profiles", []):
        if not isinstance(profile, dict):
            continue
        if profile.get("executor") not in allowed:
            continue
        pid = profile.get("id")
        if not isinstance(pid, str) or not pid:
            continue
        kept_profiles.append(dict(profile))
        kept_ids.add(pid)

    if not kept_profiles:
        raise ValueError(
            f"No profiles in {catalog_path} matched allowed_executors={sorted(allowed)}"
        )

    raw_prefs = raw_catalog.get("routing_preferences") or {}
    filtered_prefs: dict[str, list[str]] = {}
    for role, candidates in raw_prefs.items():
        if not isinstance(candidates, list):
            continue
        kept = [cid for cid in candidates if cid in kept_ids]
        if kept:
            filtered_prefs[role] = kept

    filtered_routes = {}
    for role, steps in raw_catalog.get("verifier_routes", {}).items():
        if role not in filtered_prefs:
            continue
        for step, choices in steps.items():
            kept = {intent: pool for intent, pool in choices.items() if pool in filtered_prefs}
            if kept:
                kept.setdefault("default", role)
                filtered_routes.setdefault(role, {})[step] = kept

    # Preserve the operator's verification and cooldown decisions. Never promote
    # unknown profiles merely because their executors are installed in the image.
    overlay = {"schema_version": 1, "updated_at": 0, "profiles": {}, "quota_groups": {}}
    if readiness_path and (readiness_path.exists() or readiness_path.is_symlink()):
        if readiness_path.is_symlink() or not readiness_path.is_file():
            raise ValueError("expected regular readiness file")
        # Reuse the exact on-disk permissions, validation and duplicate-key contract.
        from model_selector.readiness_schema import load_readiness

        overlay = load_readiness(readiness_path)
    catalog = {
        **{key: raw_catalog[key] for key in ("infer_intent", "require_verified_math_profiles")
           if key in raw_catalog},
        "version": f"{raw_catalog.get('version', 'local')}-harbor",
        "routing_preferences": filtered_prefs,
        "profiles": kept_profiles,
    }
    if filtered_routes:
        catalog["verifier_routes"] = filtered_routes
    groups = {p["quota_group"] for p in kept_profiles}
    readiness = dict(overlay,
                     profiles={pid: {k: v for k, v in overlay["profiles"].get(pid, {}).items()
                                     if k != "last_error_code"} for pid in sorted(kept_ids)},
                     quota_groups={k: {f: v for f, v in entry.items() if f not in ("source_run_id", "reason")}
                                   for k, entry in overlay["quota_groups"].items() if k in groups})
    return catalog, readiness, None


def select_review_fallback_profile(
    catalog: dict[str, Any],
    readiness: dict[str, Any],
) -> str | None:
    """Pick the highest-priority non-fallback_only available profile for selector review fallback."""
    rd_profiles = readiness.get("profiles") if isinstance(readiness, dict) else {}
    if not isinstance(rd_profiles, dict):
        rd_profiles = {}
    raw_prefs = catalog.get("routing_preferences") if isinstance(catalog, dict) else {}
    if not isinstance(raw_prefs, dict):
        raw_prefs = {}
    impl_order = {
        pid: idx
        for idx, pid in enumerate(raw_prefs.get("implementation") or [])
        if isinstance(pid, str)
    }
    deep_order = {
        pid: idx
        for idx, pid in enumerate(raw_prefs.get("deep_reasoning") or [])
        if isinstance(pid, str)
    }

    candidates: list[tuple[tuple[int, int, int, int, str], str]] = []
    for profile in catalog.get("profiles") or []:
        if not isinstance(profile, dict):
            continue
        pid = profile.get("id")
        if not isinstance(pid, str) or not pid:
            continue
        if profile.get("fallback_only"):
            continue
        rd_entry = rd_profiles.get(pid)
        if isinstance(rd_entry, dict) and "availability" in rd_entry:
            avail = rd_entry.get("availability")
        else:
            avail = profile.get("availability")
        if avail != "available":
            continue
        tier = int(profile.get("capability_tier") or 0)
        priority = int(profile.get("priority") or 999)
        key = (
            0 if tier >= 3 else 1,
            impl_order.get(pid, 999),
            deep_order.get(pid, 999),
            priority,
            pid,
        )
        candidates.append((key, pid))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def build_omb_runner_command(
    *,
    plan_path: str,
    task_id: str,
    repo_path: str,
    state_dir: str,
    readiness_path: str,
    catalog_path: str,
    verify_deep_code: bool = True,
    verify_code_test: bool = True,
    live_selector: bool = False,
    max_retries: int | None = None,
) -> list[str]:
    """Construct the `omb-runner start` CLI invocation for a Harbor trial."""
    cmd = [
        "omb-runner",
        "--state-dir",
        state_dir,
        "start",
        "--plan",
        plan_path,
        "--task-id",
        task_id,
        "--repo",
        repo_path,
        "--readiness",
        readiness_path,
        "--catalog",
        catalog_path,
        "--selector-state",
        f"{state_dir}/selector.sqlite3",
        "--authorize",
    ]
    if verify_deep_code:
        cmd.append("--verify-deep-code")
    if verify_code_test:
        cmd.append("--verify-code-test")
    if live_selector:
        cmd.append("--live-selector")
    if max_retries is not None:
        cmd.extend(["--max-retries", str(max_retries)])
    return cmd
