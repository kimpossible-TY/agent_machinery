"""Deterministic stage policy shared by runner entry points."""

from pathlib import PurePosixPath

from .verifiers.specs import normalize_verification_specs

STAGES = ("slice", "pr", "merge")

_POLICY_KEYS = {"version", "stages", "merge_review_profile", "merge_review_selection", "documentation_paths"}
_STAGE_KEYS = {"test_commands", "verifiers", "rules"}
_RULE_KEYS = {"name", "when_paths", "test_commands", "verifiers"}
_VERIFIER_KEYS = {"role", "strategy", "read_only", "resources", "profile", "selection", "required"}
_GUI_KEYS = {"backend", "artifact_path", "build_cmd", "launch_cmd"}
_STRATEGY_KEYS = {
    "code-review-deep": {"use_jscpd", "verify_uncertain"},
    "code-test-isolated": {"test_paths", "test_commands", "report_paths", "copy_ignored_paths", "export_test_patch"},
    "egm-docs": {"target_files", "preset", "lenses", "goldfish_context", "lens_profiles",
                 "codebase_required_jobs", "codebase_search"},
    "gui-background": _GUI_KEYS | {"acceptance_plan_path", "only_unresolved"},
    "gui-live": _GUI_KEYS | {"acceptance_plan_path", "only_unresolved"},
    "gui-design": _GUI_KEYS | {"design_skills", "acceptance_plan_path"},
    "gui-external": {"acceptance_plan_path", "runner_gui_profile"},
}


def _check_object(data: object, keys: set[str], label: str) -> None:
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be an object")
    unexpected = data.keys() - keys
    if unexpected:
        raise ValueError(f"{label} has unknown fields: {', '.join(sorted(map(str, unexpected)))}")


def _is_nonempty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _check_text_list(value: object, label: str, *, required: bool = False) -> None:
    if not isinstance(value, list) or (required and not value) or not all(map(_is_nonempty_text, value)):
        requirement = "a nonempty list" if required else "a list"
        raise ValueError(f"{label} must be {requirement} of nonempty strings")


def _check_patterns(value: object, label: str, *, required: bool = False) -> None:
    _check_text_list(value, label, required=required)
    for pattern in value:
        path = PurePosixPath(pattern.strip())
        if path.is_absolute() or not path.parts or ".." in path.parts:
            raise ValueError(f"{label} must use repository-relative globs")


def _check_actions(actions: dict, label: str, stage: str) -> None:
    _check_text_list(actions.get("test_commands", []), f"{label}.test_commands", required=(label == "stages.merge"))
    raw_specs = actions.get("verifiers", [])
    if not isinstance(raw_specs, list):
        raise ValueError(f"{label}.verifiers must be a list")
    for item in raw_specs:
        strategy = item.get("strategy", "standard") if isinstance(item, dict) else None
        keys = _STRATEGY_KEYS.get(strategy, set()) if isinstance(strategy, str) else set()
        _check_object(item, _VERIFIER_KEYS | keys, f"{label}.verifiers entry")
    for spec in normalize_verification_specs(raw_specs=raw_specs):
        if stage == "merge" and (spec["role"] == "code-reviewer" or spec["strategy"] == "code-review-deep"):
            raise ValueError("merge deep review is defined by merge_review_profile")
        if spec["strategy"] != "gui-external" and not (spec.get("profile") or spec.get("selection")):
            raise ValueError(f"{label} verifier {spec['role']} requires a pinned profile or selector constraints")


def validate_policy(policy: object) -> None:
    """Reject malformed policy configuration before recording or running a plan."""
    _check_object(policy, _POLICY_KEYS, "verification_policy")
    if type(policy.get("version")) is not int or policy["version"] != 1:
        raise ValueError("verification_policy.version must be 1")
    if "merge_review_selection" in policy:
        if "merge_review_profile" in policy:
            raise ValueError("choose a merge review profile or selector constraints")
        normalize_verification_specs(raw_specs=[{"role": "code-reviewer", "selection": policy["merge_review_selection"]}])
    elif not _is_nonempty_text(policy.get("merge_review_profile")):
        raise ValueError("verification_policy.merge_review_profile must be a nonempty profile ID")
    _check_patterns(policy.get("documentation_paths", []), "verification_policy.documentation_paths")
    stages = policy.get("stages")
    _check_object(stages, set(STAGES), "verification_policy.stages")
    for stage in STAGES:
        label = f"stages.{stage}"
        actions = stages.get(stage)
        stage_keys = _STAGE_KEYS | {"documentation_test_commands"} if stage == "merge" else _STAGE_KEYS
        _check_object(actions, stage_keys, label)
        _check_actions(actions, label, stage)
        if "documentation_test_commands" in actions:
            _check_text_list(actions["documentation_test_commands"], f"{label}.documentation_test_commands", required=True)
        rules = actions.get("rules", [])
        if not isinstance(rules, list):
            raise ValueError(f"{label}.rules must be a list")
        names = set()
        for rule in rules:
            _check_object(rule, _RULE_KEYS, f"{label}.rules entry")
            name = rule.get("name")
            if not _is_nonempty_text(name) or name in names:
                raise ValueError(f"{label}.rules must have unique nonempty names")
            names.add(name)
            rule_label = f"{label}.rules[{name}]"
            _check_patterns(rule.get("when_paths"), f"{rule_label}.when_paths", required=True)
            _check_actions(rule, rule_label, stage)


def _sorted_paths(changed_paths: list[str]) -> list[str]:
    if not isinstance(changed_paths, list):
        raise ValueError("changed_paths must be a list or null")
    for path in changed_paths:
        if not isinstance(path, str) or not path or "\0" in path:
            raise ValueError("changed_paths must contain repository-relative paths")
        parts = PurePosixPath(path)
        if parts.is_absolute() or not parts.parts or ".." in parts.parts or parts.as_posix() != path:
            raise ValueError("changed_paths must contain repository-relative paths")
    return sorted(set(changed_paths))


def matching_rules(actions, paths, write_dirs=()):
    from .repo_profile import match_posix_glob, may_match_posix_glob_under

    if not isinstance(write_dirs, (list, tuple)):
        raise ValueError("write_dirs must be a list or tuple")
    directories = set()
    for raw in write_dirs:
        if not _is_nonempty_text(raw):
            raise ValueError("write_dirs must contain repository-relative directories")
        directory = PurePosixPath(raw)
        if directory.is_absolute() or ".." in directory.parts:
            raise ValueError("write_dirs must contain repository-relative directories")
        directories.add(directory.as_posix())

    return [
        rule for rule in actions.get("rules", [])
        if paths is None or any(match_posix_glob(path, rule["when_paths"]) for path in paths)
        or any(may_match_posix_glob_under(directory, rule["when_paths"]) for directory in directories)
    ]


def build_plan(
    policy: dict,
    *,
    stage: str,
    changed_paths: list[str] | None,
    review_base: str | None = None,
    write_dirs: tuple[str, ...] | list[str] = (),
    provisional: bool = False,
    merge_tree: tuple[object, str] | None = None,
) -> dict:
    """Resolve tests and verifier specs without executing any of them.

    None indicates that the caller could not determine scope. Include all path
    rules in that case. An empty list represents a verified empty diff.
    Before coding, write_dirs also includes scopes where new files may appear.
    A provisional start plan keeps possible test commands and defers selecting
    conflicting verifier specs until the runner has an actual candidate diff.
    """
    from .repo_profile import match_posix_glob

    validate_policy(policy)
    if stage not in STAGES:
        raise ValueError(f"invalid verification stage: {stage}")
    if provisional and stage == "merge":
        raise ValueError("merge verification requires a candidate plan")
    paths = None if changed_paths is None else _sorted_paths(changed_paths)
    actions = policy["stages"][stage]
    documentation_only = stage == "merge" and bool(paths) and all(
        match_posix_glob(path, policy.get("documentation_paths", [])) for path in paths
    )
    if documentation_only and "documentation_test_commands" in actions:
        actions = {**actions, "test_commands": actions["documentation_test_commands"]}
    matches = matching_rules(actions, paths, write_dirs)
    if stage == "merge" and merge_tree:
        from .merge_tests import assessment_rules
        matches = assessment_rules(actions, matches, review_base, merge_tree)
    reasons = [f"stage:{stage}"]
    if paths is None:
        reasons.append("unknown_change_scope")
    reasons.extend(f"rule:{rule['name']}" for rule in matches)
    commands: dict[str, None] = {}
    specs: dict[str, dict] = {}
    deferred_roles: set[str] = set()
    for selected in [actions, *matches]:
        commands.update(dict.fromkeys(cmd.strip() for cmd in selected.get("test_commands", [])))
        for spec in normalize_verification_specs(raw_specs=selected.get("verifiers", []), review_base=review_base):
            role = spec["role"]
            if role in deferred_roles:
                continue
            if role in specs and specs[role] != spec:
                if not provisional:
                    raise ValueError(f"conflicting verification policy specs for role: {role}")
                deferred_roles.add(role)
                del specs[role]
            else:
                specs[role] = spec
    if stage == "merge":
        if paths is None or (paths and not documentation_only):
            deep_review, = normalize_verification_specs(
                raw_specs=[{
                    "role": "code-reviewer",
                    "strategy": "code-review-deep",
                    **({"selection": policy["merge_review_selection"]} if "merge_review_selection" in policy
                       else {"profile": policy["merge_review_profile"]}),
                    "required": True,
                    "use_jscpd": True,
                }],
                review_base=review_base,
            )
            specs[deep_review["role"]] = deep_review
            reasons.append("merge_deep_review_required")
        elif paths:
            reasons.append("documentation_only")
        else:
            reasons.append("empty_diff")
    return {
        "version": policy["version"],
        "stage": stage,
        "changed_paths": paths,
        "scope_known": paths is not None,
        "matched_rules": [rule["name"] for rule in matches],
        "reasons": reasons,
        "test_commands": list(commands),
        "verification_specs": list(specs.values()),
        **({"deferred_verifier_roles": sorted(deferred_roles)} if deferred_roles else {}),
    }
