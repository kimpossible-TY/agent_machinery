"""Verification spec normalization and validation."""
import json
from pathlib import Path, PurePosixPath
import sys

from ..catalog_schema import VERIFIER_STRATEGIES as VALID_STRATEGIES, EGM_LENSES
from .egm_docs import EGM_PRESETS

def _pkg():
    return sys.modules[__package__]

DEFAULT_TEST_PATHS = ["test/**", "tests/**"]

class VerifierSpecError(ValueError):
    pass


def valid_report_path(path):
    """XML artifacts must also be representable as one Docker bind mount."""
    if not isinstance(path, str) or not path.endswith(".xml") or any(c in path for c in '\0,\r\n"'):
        return False
    rel = PurePosixPath(path)
    return not rel.is_absolute() and rel.as_posix() == path and not {"..", ".git"}.intersection(rel.parts)


def normalize_verification_specs(
    verify_roles: list[str] | None = None,
    verify_spec_path: str | None = None,
    *,
    raw_specs: list[dict] | None = None,
    verify_deep_code: bool = False,
    verify_code_test: bool = False,
    test_commands: list[str] | None = None,
    copy_ignored_paths: list[str] | None = None,
    verify_egm_docs: list[str] | None = None,
    egm_preset: str = "light",
    verify_gui_external: bool = False,
    verify_gui_background: bool = False,
    verify_gui_live: bool = False,
    verify_gui_design: bool = False,
    gui_design_skills: list[str] | None = None,
    gui_backend: str = "auto",
    gui_artifact_path: str | None = None,
    gui_build_cmd: str | None = None,
    gui_launch_cmd: str | None = None,
    review_base: str | None = None,
) -> list[dict]:
    raw_items: list[dict] = list(raw_specs or [])
    if verify_spec_path:
        spec_file = Path(verify_spec_path).resolve()
        if not spec_file.is_file():
            raise VerifierSpecError("verify_spec_file_not_found")
        loaded = json.loads(spec_file.read_text(encoding="utf-8"))
        if not isinstance(loaded, list):
            raise VerifierSpecError("verify_spec_must_be_list")
        for item in loaded:
            if not isinstance(item, dict):
                raise VerifierSpecError("verify_spec_entry_must_be_object")
            raw_items.append(dict(item))

    for role in (verify_roles or []):
        raw_items.append({"role": role, "strategy": "standard", "read_only": True, "resources": [], "profile": None, "required": True})

    existing_roles = {item.get("role") for item in raw_items if isinstance(item.get("role"), str)}
    if verify_deep_code and "code-reviewer" not in existing_roles:
        raw_items.append({"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": True, "required": True})
        existing_roles.add("code-reviewer")

    if verify_code_test and "code-tester" not in existing_roles:
        item_ct: dict = {"role": "code-tester", "strategy": "code-test-isolated", "required": True}
        if test_commands:
            item_ct["test_commands"] = list(test_commands)
        if copy_ignored_paths:
            item_ct["copy_ignored_paths"] = list(copy_ignored_paths)
        raw_items.append(item_ct)
        existing_roles.add("code-tester")

    if verify_egm_docs:
        if "docs-auditor" not in existing_roles:
            raw_items.append({
                "role": "docs-auditor",
                "strategy": "egm-docs",
                "target_files": list(verify_egm_docs),
                "preset": egm_preset,
                "required": True,
            })
            existing_roles.add("docs-auditor")

    if verify_gui_background and "gui-background" not in existing_roles:
        item_gb: dict = {
            "role": "gui-background",
            "strategy": "gui-background",
            "backend": gui_backend,
            "required": True,
        }
        if gui_artifact_path:
            item_gb["artifact_path"] = gui_artifact_path
        if gui_build_cmd:
            item_gb["build_cmd"] = gui_build_cmd
        if gui_launch_cmd:
            item_gb["launch_cmd"] = gui_launch_cmd
        raw_items.append(item_gb)
        existing_roles.add("gui-background")

    if verify_gui_live and "gui-live" not in existing_roles:
        item_gl: dict = {
            "role": "gui-live",
            "strategy": "gui-live",
            "backend": "agent-desktop" if gui_backend == "auto" else gui_backend,
            "only_unresolved": True,
            "required": True,
        }
        if gui_artifact_path:
            item_gl["artifact_path"] = gui_artifact_path
        if gui_build_cmd:
            item_gl["build_cmd"] = gui_build_cmd
        if gui_launch_cmd:
            item_gl["launch_cmd"] = gui_launch_cmd
        raw_items.append(item_gl)
        existing_roles.add("gui-live")

    if verify_gui_design and "gui-design-reviewer" not in existing_roles:
        item_gd: dict = {
            "role": "gui-design-reviewer",
            "strategy": "gui-design",
            "backend": gui_backend,
            "required": True,
        }
        if gui_design_skills:
            item_gd["design_skills"] = list(gui_design_skills)
        if gui_artifact_path:
            item_gd["artifact_path"] = gui_artifact_path
        if gui_build_cmd:
            item_gd["build_cmd"] = gui_build_cmd
        if gui_launch_cmd:
            item_gd["launch_cmd"] = gui_launch_cmd
        raw_items.append(item_gd)
        existing_roles.add("gui-design-reviewer")

    if verify_gui_external and "dogfood-eater" not in existing_roles:
        raw_items.append({"role": "dogfood-eater", "strategy": "gui-external", "required": True})
        existing_roles.add("dogfood-eater")

    specs: list[dict] = []
    seen: set[str] = set()
    for item in raw_items:
        role = item.get("role")
        if not isinstance(role, str) or not role.strip():
            raise VerifierSpecError("verifier_role_must_be_nonempty_string")
        role = role.strip()
        if role in (".", "..") or any(c in role for c in ("/", "\\", "\0")):
            raise VerifierSpecError("invalid_verifier_role_path")
        if ":" in role:
            raise VerifierSpecError("verifier_role_contains_step_separator")
        if role in seen:
            raise VerifierSpecError(f"duplicate_verifier_role:{role}")
        seen.add(role)

        strategy = item.get("strategy", "standard")
        if not isinstance(strategy, str) or strategy not in VALID_STRATEGIES:
            raise VerifierSpecError(f"unsupported_verifier_strategy:{strategy}")

        read_only = item.get("read_only", True)
        if type(read_only) is not bool:
            raise VerifierSpecError("verifier_read_only_must_be_bool")
        if strategy in ("code-review-deep", "egm-docs"):
            read_only = True
        elif strategy in ("code-test-isolated", "gui-background", "gui-live", "gui-design"):
            read_only = False

        resources = item.get("resources", [])
        if not isinstance(resources, list) or any(not isinstance(r, str) or not r.strip() for r in resources):
            raise VerifierSpecError("verifier_resources_must_be_nonempty_strings")

        profile = item.get("profile")
        if profile is not None and (not isinstance(profile, str) or not profile.strip()):
            raise VerifierSpecError("verifier_profile_must_be_nonempty_string")

        required = item.get("required", True)
        if type(required) is not bool:
            raise VerifierSpecError("verifier_required_must_be_bool")

        normalized = {
            "role": role,
            "strategy": strategy,
            "read_only": read_only,
            "resources": list(resources),
            "profile": profile.strip() if profile else None,
            "required": required,
        }

        if strategy == "gui-external" and "runner_gui_profile" in item:
            gui_profile = item["runner_gui_profile"]
            if not isinstance(gui_profile, str) or not gui_profile.strip():
                raise VerifierSpecError("invalid_runner_gui_profile")
            normalized["runner_gui_profile"] = gui_profile.strip()
        if "selection" in item:
            selection = item["selection"]
            if not isinstance(selection, dict) or set(selection) != {"required_tools", "allowed_tiers"}:
                raise VerifierSpecError("invalid_verifier_selection")
            tiers = selection["allowed_tiers"]
            tools = selection["required_tools"]
            if not isinstance(tiers, list) or not tiers or any(type(t) is not int or t < 0 for t in tiers):
                raise VerifierSpecError("invalid_verifier_allowed_tiers")
            if not isinstance(tools, list) or any(not isinstance(t, str) or not t.strip() for t in tools):
                raise VerifierSpecError("invalid_verifier_required_tools")
            if profile or (strategy != "egm-docs" and item.get("lens_profiles")):
                raise VerifierSpecError("cannot_mix_verifier_selection_and_pins")
            normalized["selection"] = {"required_tools": list(tools), "allowed_tiers": list(tiers)}

        if strategy == "code-review-deep":
            use_jscpd = item.get("use_jscpd", False)
            verify_uncertain = item.get("verify_uncertain", False)
            if type(use_jscpd) is not bool or type(verify_uncertain) is not bool:
                raise VerifierSpecError("code_review_deep_flags_must_be_bool")
            spec_review_base = item.get("review_base", review_base)
            if spec_review_base is not None and (not isinstance(spec_review_base, str) or not spec_review_base.strip()):
                raise VerifierSpecError("code_review_deep_invalid_review_base")
            normalized["use_jscpd"] = use_jscpd
            normalized["verify_uncertain"] = verify_uncertain
            normalized["review_base"] = spec_review_base.strip() if spec_review_base else None
        elif strategy == "code-test-isolated":
            tpaths = item.get("test_paths", list(DEFAULT_TEST_PATHS))
            if not isinstance(tpaths, list) or not tpaths or any(not isinstance(p, str) or not p.strip() for p in tpaths):
                raise VerifierSpecError("code_test_isolated_invalid_test_paths")
            tcmds = item.get("test_commands")
            if tcmds is not None:
                if not isinstance(tcmds, list) or any(not isinstance(c, str) or not c.strip() for c in tcmds):
                    raise VerifierSpecError("code_test_isolated_invalid_test_commands")
            reports = item.get("report_paths", [])
            if not isinstance(reports, list) or not all(map(valid_report_path, reports)):
                raise VerifierSpecError("code_test_isolated_invalid_report_paths")
            if reports:
                normalized["report_paths"] = reports
            cignored = item.get("copy_ignored_paths", [])
            if not isinstance(cignored, list) or any(
                not isinstance(p, str) or not p.strip() or PurePosixPath(p.strip()).is_absolute() or ".." in PurePosixPath(p.strip()).parts
                for p in cignored
            ):
                raise VerifierSpecError("code_test_isolated_invalid_copy_ignored_paths")
            export_patch = item.get("export_test_patch", True)
            if type(export_patch) is not bool:
                raise VerifierSpecError("code_test_isolated_export_test_patch_must_be_bool")
            spec_review_base = item.get("review_base", review_base)
            if spec_review_base is not None and (not isinstance(spec_review_base, str) or not spec_review_base.strip()):
                raise VerifierSpecError("code_test_isolated_invalid_review_base")
            normalized["test_paths"] = [p.strip() for p in tpaths]
            normalized["test_paths_explicit"] = "test_paths" in item
            normalized["test_commands"] = [c.strip() for c in tcmds] if tcmds else None
            normalized["copy_ignored_paths"] = [p.strip() for p in cignored]
            normalized["export_test_patch"] = export_patch
            normalized["review_base"] = spec_review_base.strip() if spec_review_base else None
        elif strategy == "egm-docs":
            targets = item.get("target_files")
            if not isinstance(targets, list) or not targets or any(not isinstance(t, str) or not t.strip() for t in targets):
                raise VerifierSpecError("egm_docs_requires_nonempty_target_files")
            preset = item.get("preset", "light")
            if not isinstance(preset, str) or preset not in EGM_PRESETS:
                raise VerifierSpecError(f"invalid_egm_preset:{preset}")
            lenses = item.get("lenses")
            if lenses is not None:
                if not isinstance(lenses, list) or not lenses or any(not isinstance(lens, str) or lens not in EGM_LENSES for lens in lenses):
                    raise VerifierSpecError("invalid_egm_lenses")
                if len(set(lenses)) != len(lenses):
                    raise VerifierSpecError("duplicate_egm_lenses")
            gctx = item.get("goldfish_context", [])
            if not isinstance(gctx, list) or any(not isinstance(g, str) or not g.strip() for g in gctx):
                raise VerifierSpecError("invalid_goldfish_context")
            normalized["target_files"] = list(targets)
            normalized["preset"] = preset
            normalized["lenses"] = list(lenses) if lenses is not None else None
            normalized["goldfish_context"] = list(gctx)
            if "codebase_search" in item:
                if type(item["codebase_search"]) is not bool:
                    raise VerifierSpecError("invalid_egm_codebase_search")
                normalized["codebase_search"] = item["codebase_search"]
            if "codebase_required_jobs" in item:
                jobs = item["codebase_required_jobs"]
                if (
                    "codebase-details" not in (lenses or EGM_PRESETS[preset])
                    or not isinstance(jobs, list)
                    or any(not isinstance(job, str) or not job.strip() for job in jobs)
                    or len(set(job.strip() for job in jobs)) != len(jobs)
                ):
                    raise VerifierSpecError("invalid_egm_codebase_required_jobs")
                normalized["codebase_required_jobs"] = [job.strip() for job in jobs]
            if "lens_profiles" in item:
                lens_profiles = item["lens_profiles"]
                allowed_lenses = set(lenses or EGM_PRESETS[preset]) | {"synth"}
                if not isinstance(lens_profiles, dict) or any(
                    lens not in allowed_lenses or not isinstance(profile, str) or not profile.strip()
                    for lens, profile in lens_profiles.items()
                ):
                    raise VerifierSpecError("invalid_egm_lens_profiles")
                normalized["lens_profiles"] = {
                    lens: profile.strip() for lens, profile in lens_profiles.items()
                }
        elif strategy == "gui-external" and "acceptance_plan_path" in item:
            path = item["acceptance_plan_path"]
            if not isinstance(path, str) or not path.strip():
                raise VerifierSpecError("gui_invalid_acceptance_plan_path")
            normalized["acceptance_plan_path"] = path.strip()
        elif strategy in ("gui-background", "gui-live"):
            backend_name = item.get("backend")
            if backend_name is None:
                backend_name = "auto" if strategy == "gui-background" else "agent-desktop"
            if not isinstance(backend_name, str) or backend_name not in _pkg().gui_backends.VALID_GUI_BACKENDS:
                raise VerifierSpecError(f"invalid_gui_backend:{backend_name}")
            artifact_p = item.get("artifact_path")
            if artifact_p is not None:
                if not isinstance(artifact_p, str) or not artifact_p.strip():
                    raise VerifierSpecError("gui_invalid_artifact_path")
                ap_posix = PurePosixPath(artifact_p.strip())
                if ".." in ap_posix.parts:
                    raise VerifierSpecError("gui_invalid_artifact_path")
                artifact_p = artifact_p.strip()
            acc_p = item.get("acceptance_plan_path")
            if acc_p is not None:
                if not isinstance(acc_p, str) or not acc_p.strip():
                    raise VerifierSpecError("gui_invalid_acceptance_plan_path")
                acc_p = acc_p.strip()
            for cmd_key in ("build_cmd", "launch_cmd"):
                val = item.get(cmd_key)
                if val is not None and (not isinstance(val, str) or not val.strip()):
                    raise VerifierSpecError(f"gui_invalid_{cmd_key}")
            only_unresolved = item.get("only_unresolved", strategy == "gui-live")
            if type(only_unresolved) is not bool:
                raise VerifierSpecError("gui_only_unresolved_must_be_bool")
            if strategy == "gui-live" and _pkg().gui_backends.LIVE_GUI_FOCUS_RESOURCE not in normalized["resources"]:
                normalized["resources"].append(_pkg().gui_backends.LIVE_GUI_FOCUS_RESOURCE)
            normalized["backend"] = backend_name
            normalized["artifact_path"] = artifact_p
            normalized["acceptance_plan_path"] = acc_p
            normalized["build_cmd"] = item["build_cmd"].strip() if isinstance(item.get("build_cmd"), str) else None
            normalized["launch_cmd"] = item["launch_cmd"].strip() if isinstance(item.get("launch_cmd"), str) else None
            normalized["only_unresolved"] = only_unresolved
        elif strategy == "gui-design":
            if "acceptance_plan_path" in item:
                plan = item["acceptance_plan_path"]
                if (not isinstance(plan, str) or not plan.strip() or PurePosixPath(plan.strip()).is_absolute()
                        or ".." in PurePosixPath(plan.strip()).parts):
                    raise VerifierSpecError("gui_invalid_acceptance_plan_path")
                normalized["acceptance_plan_path"] = plan.strip()
            backend_name = item.get("backend") or "auto"
            if not isinstance(backend_name, str) or backend_name not in _pkg().gui_backends.VALID_GUI_BACKENDS:
                raise VerifierSpecError(f"invalid_gui_backend:{backend_name}")
            dskills = item.get("design_skills")
            if dskills is not None:
                if not isinstance(dskills, list) or any(
                    not isinstance(s, str) or not s.strip() or ".." in PurePosixPath(s.strip()).parts
                    for s in dskills
                ):
                    raise VerifierSpecError("gui_design_invalid_design_skills")
            artifact_p = item.get("artifact_path")
            if artifact_p is not None:
                if not isinstance(artifact_p, str) or not artifact_p.strip() or ".." in PurePosixPath(artifact_p.strip()).parts:
                    raise VerifierSpecError("gui_invalid_artifact_path")
                artifact_p = artifact_p.strip()
            for cmd_key in ("build_cmd", "launch_cmd"):
                val = item.get(cmd_key)
                if val is not None and (not isinstance(val, str) or not val.strip()):
                    raise VerifierSpecError(f"gui_invalid_{cmd_key}")
            normalized["backend"] = backend_name
            normalized["design_skills"] = [s.strip() for s in dskills] if dskills else None
            normalized["artifact_path"] = artifact_p
            normalized["build_cmd"] = item["build_cmd"].strip() if isinstance(item.get("build_cmd"), str) else None
            normalized["launch_cmd"] = item["launch_cmd"].strip() if isinstance(item.get("launch_cmd"), str) else None

        specs.append(normalized)
    return specs

def resolve_effective_test_paths(
    spec: dict,
    task: dict,
    worktree_dir: Path | None = None,
    *,
    extra_paths: list[str] | None = None,
) -> list[str]:
    """Infer package test directories unless the caller explicitly restricted them."""
    if spec.get("test_paths_explicit") is True:
        return list(spec["test_paths"])

    paths = list(spec.get("test_paths") or DEFAULT_TEST_PATHS)
    test_dirs = ("test", "tests", "__tests__")

    def append_pattern(prefix: tuple[str, ...], sub: str) -> None:
        pattern = "/".join((*prefix, sub, "**"))
        if pattern not in paths:
            paths.append(pattern)

    for task_path in [*task.get("write_paths", []), *task.get("read_paths", []), *(extra_paths or [])]:
        path = PurePosixPath(task_path)
        if path.is_absolute() or ".." in path.parts:
            continue
        parts = path.parts
        for index, part in enumerate(parts):
            if part in test_dirs:
                append_pattern(parts[:index], part)
        for index in range(len(parts)):
            prefix = parts[:index]
            if worktree_dir is not None:
                for sub in test_dirs:
                    if worktree_dir.joinpath(*prefix, sub).is_dir():
                        append_pattern(prefix, sub)
            if parts[index] in ("src", "web", "lib", "app"):
                for sub in test_dirs:
                    append_pattern(prefix, sub)
    return paths
