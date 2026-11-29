"""Repository invariant profiles and worktree-aware canonical repo identity for omb-runner."""
import fnmatch
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess

from .config import RunnerConfig

VALID_RULE_SCOPES = frozenset({"both", "gating", "push"})
VALID_MATCH_SCOPES = frozenset({"gating", "push"})

GIT_REPO_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def clean_git_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment stripped of git repository override variables."""
    env = dict(os.environ if base_env is None else base_env)
    for key in GIT_REPO_ENV_VARS:
        env.pop(key, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def resolve_git_common_dir(repo_root: Path) -> Path | None:
    """Return the absolute git common directory for `repo_root`, or None if not a git repo."""
    root = Path(repo_root)
    try:
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                str(root),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            env=clean_git_env(),
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and out:
        return Path(out)
    return None


def resolve_canonical_repo_root(repo_root: Path) -> Path:
    """Resolve the shared canonical repository root across linked git worktrees."""
    root = Path(repo_root)
    common_dir = resolve_git_common_dir(root)
    if common_dir is not None:
        if common_dir.name == ".git":
            return common_dir.parent.resolve()
        return common_dir.resolve()
    return root.resolve()


def resolve_merge_base(repo_root: Path, base_ref: str, head_sha: str = "HEAD") -> str | None:
    """Resolve the merge-base commit between `base_ref` and `head_sha`, falling back to `base_ref^{commit}`."""
    if not isinstance(base_ref, str) or not base_ref.strip():
        return None
    ref = base_ref.strip()
    root = Path(repo_root)
    env = clean_git_env()
    try:
        mb = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "merge-base", ref, head_sha],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        out = (mb.stdout or "").strip()
        if mb.returncode == 0 and out:
            return out
        rp = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        out2 = (rp.stdout or "").strip()
        if rp.returncode == 0 and out2:
            return out2
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _read_regular_file_nofollow(path: Path) -> str:
    if path.is_symlink():
        raise ValueError(f"refusing symlink path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"path is not a regular file: {path}")
        stream = os.fdopen(fd, "r", encoding="utf-8", errors="replace")
    except Exception:
        os.close(fd)
        raise
    with stream:
        return stream.read()


def _validate_profile_dict(data: object, source: Path) -> dict:
    if not isinstance(data, dict):
        raise ValueError(f"repo profile must be a JSON object: {source}")

    if "require_clean_commit" in data and type(data["require_clean_commit"]) is not bool:
        raise ValueError(f"require_clean_commit must be a boolean: {source}")

    if "branch_base_ref" in data:
        bref = data["branch_base_ref"]
        if bref is not None and (not isinstance(bref, str) or not bref.strip()):
            raise ValueError(f"branch_base_ref must be a non-empty string or null: {source}")

    if "require_branch_review_on_push" in data and type(data["require_branch_review_on_push"]) is not bool:
        raise ValueError(f"require_branch_review_on_push must be a boolean: {source}")

    review_files = data.get("review_context_files")
    if review_files is not None:
        if not isinstance(review_files, list) or any(
            not isinstance(item, str) or not item.strip() for item in review_files
        ):
            raise ValueError(f"review_context_files must be a list of non-empty strings: {source}")

    if data.get("missing_ledger", "warn") not in ("pass", "warn", "block"):
        raise ValueError(f"missing_ledger must be pass, warn or block: {source}")

    rules = data.get("invariant_rules")
    if rules is not None:
        if not isinstance(rules, list):
            raise ValueError(f"invariant_rules must be a list of objects: {source}")
        for idx, rule in enumerate(rules):
            if not isinstance(rule, dict):
                raise ValueError(f"invariant_rules[{idx}] must be an object: {source}")
            name = rule.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"invariant_rules[{idx}].name must be a non-empty string: {source}")
            if rule.get("enforcement", "block") not in ("warn", "block"):
                raise ValueError(f"invalid enforcement for {name}: {source}")
            scope = rule.get("scope", "both")
            if not isinstance(scope, str) or scope not in VALID_RULE_SCOPES:
                raise ValueError(f"invariant_rules[{idx}].scope must be one of both|gating|push: {source}")
            when_paths = rule.get("when_paths")
            if not isinstance(when_paths, list) or any(
                not isinstance(p, str) or not p.strip() for p in when_paths
            ):
                raise ValueError(f"invariant_rules[{idx}].when_paths must be a list of non-empty strings: {source}")
            commands = rule.get("commands")
            if not isinstance(commands, list) or any(
                not isinstance(c, str) or not c.strip() for c in commands
            ):
                raise ValueError(f"invariant_rules[{idx}].commands must be a list of non-empty strings: {source}")

    companion_rules = data.get("companion_path_rules")
    if companion_rules is not None:
        if not isinstance(companion_rules, list):
            raise ValueError(f"companion_path_rules must be a list of objects: {source}")
        for idx, rule in enumerate(companion_rules):
            if not isinstance(rule, dict):
                raise ValueError(f"companion_path_rules[{idx}] must be an object: {source}")
            name = rule.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"companion_path_rules[{idx}].name must be a non-empty string: {source}")
            if rule.get("enforcement", "block") not in ("warn", "block"):
                raise ValueError(f"invalid enforcement for {name}: {source}")
            scope = rule.get("scope", "both")
            if not isinstance(scope, str) or scope not in VALID_RULE_SCOPES:
                raise ValueError(f"companion_path_rules[{idx}].scope must be one of both|gating|push: {source}")
            when_paths = rule.get("when_paths")
            if not isinstance(when_paths, list) or not when_paths or any(
                not isinstance(p, str) or not p.strip() for p in when_paths
            ):
                raise ValueError(f"companion_path_rules[{idx}].when_paths must be a non-empty list of strings: {source}")
            if not any(key in rule for key in ("require_any_paths", "require_all_paths")):
                raise ValueError(f"companion_path_rules[{idx}] requires companion path patterns: {source}")
            for key in ("require_any_paths", "require_all_paths"):
                if key in rule:
                    patterns = rule[key]
                    if not isinstance(patterns, list) or not patterns or any(
                        not isinstance(p, str) or not p.strip() for p in patterns
                    ):
                        raise ValueError(f"companion_path_rules[{idx}].{key} must be a non-empty list of strings: {source}")
            if "min_changed_files" in rule:
                mcf = rule["min_changed_files"]
                if type(mcf) is not int or mcf < 1:
                    raise ValueError(f"companion_path_rules[{idx}].min_changed_files must be a positive integer: {source}")
            if "message" in rule and rule["message"] is not None and not isinstance(rule["message"], str):
                raise ValueError(f"companion_path_rules[{idx}].message must be a string: {source}")

    return data


def load_repo_profile(config: RunnerConfig, repo_root: Path) -> dict | None:
    """Load a repository profile from checkout, canonical root, or state_dir/repo-profiles."""
    repo_resolved = Path(repo_root).resolve()
    canonical_root = resolve_canonical_repo_root(repo_resolved)
    repo_key = canonical_root.name

    profiles_dir = config.state_dir / "repo-profiles"
    if profiles_dir.is_symlink():
        raise ValueError(f"refusing symlink repo-profiles directory: {profiles_dir}")

    candidates: list[Path] = [repo_resolved / ".omb-runner.json"]
    canonical_candidate = canonical_root / ".omb-runner.json"
    if canonical_candidate != candidates[0]:
        candidates.append(canonical_candidate)
    if repo_key:
        candidates.append(profiles_dir / f"{repo_key}.json")

    for candidate in candidates:
        if candidate.is_symlink():
            raise ValueError(f"refusing symlink repo profile: {candidate}")
        if not candidate.exists():
            continue
        if not candidate.is_file():
            raise ValueError(f"repo profile is not a regular file: {candidate}")
        raw = _read_regular_file_nofollow(candidate)
        try:
            loaded = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"invalid JSON in repo profile {candidate}: {exc}") from exc
        return _validate_profile_dict(loaded, candidate)

    return None


def load_review_context_excerpt(
    repo_root: Path,
    profile: dict | None,
    max_chars_per_file: int = 4000,
) -> str:
    """Safely load concise file-headed excerpts from profile review_context_files."""
    if not profile or max_chars_per_file <= 0:
        return ""
    files = profile.get("review_context_files") or []
    if not isinstance(files, list) or not files:
        return ""

    repo_resolved = Path(repo_root).resolve()
    sections: list[str] = []
    seen: set[str] = set()

    for rel in files:
        if not isinstance(rel, str) or not rel.strip():
            continue
        rel_posix = PurePosixPath(rel.strip())
        if rel_posix.is_absolute() or ".." in rel_posix.parts or not rel_posix.parts or ".git" in rel_posix.parts:
            continue
        norm_rel = rel_posix.as_posix()
        if norm_rel in seen:
            continue

        cur = repo_resolved
        symlink_hit = False
        for part in rel_posix.parts:
            cur = cur / part
            if cur.is_symlink():
                symlink_hit = True
                break
        if symlink_hit or not cur.is_file():
            continue

        try:
            resolved = cur.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_relative_to(repo_resolved):
            continue

        try:
            text = _read_regular_file_nofollow(cur)
        except (OSError, ValueError):
            continue

        excerpt = text[:max_chars_per_file]
        if not excerpt.strip():
            continue
        seen.add(norm_rel)
        sections.append(f"### {norm_rel}\n{excerpt}")

    return "\n\n".join(sections)


def match_posix_glob(rel_posix: str, patterns: list[str]) -> bool:
    """Match a repo-relative POSIX path against glob patterns (`_is_allowed_test_path` semantics)."""
    norm = PurePosixPath(rel_posix).as_posix()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return False

    for raw in patterns:
        if not isinstance(raw, str):
            continue
        pat = raw.strip()
        while pat.startswith("./"):
            pat = pat[2:]
        pat = pat.lstrip("/")
        if not pat:
            continue
        if pat.endswith("/**"):
            prefix = pat[:-3].rstrip("/")
            if not prefix or norm == prefix or norm.startswith(prefix + "/"):
                return True
        elif pat.endswith("/"):
            prefix = pat.rstrip("/")
            if not prefix or norm == prefix or norm.startswith(prefix + "/"):
                return True
        if fnmatch.fnmatch(norm, pat):
            return True
        if pat.startswith("**/") and fnmatch.fnmatch(norm, pat[3:]):
            return True
    return False


def match_invariant_rules(
    profile: dict | None,
    touched_paths: list[str],
    *,
    scope: str,
) -> list[dict]:
    """Return invariant rules in `scope` (`gating` or `push`) whose `when_paths` match `touched_paths`."""
    if scope not in VALID_MATCH_SCOPES:
        raise ValueError(f"invalid invariant rule match scope: {scope}")
    if not profile or not touched_paths:
        return []
    rules = profile.get("invariant_rules") or []
    if not isinstance(rules, list):
        return []

    allowed_scopes = {"both", scope}
    cleaned_paths = [p for p in touched_paths if isinstance(p, str) and p.strip()]
    if not cleaned_paths:
        return []

    matched: list[dict] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rule_scope = rule.get("scope", "both")
        if rule_scope not in allowed_scopes:
            continue
        when_paths = rule.get("when_paths") or []
        commands = rule.get("commands") or []
        if not when_paths or not commands:
            continue
        if any(match_posix_glob(p, when_paths) for p in cleaned_paths):
            normalized = dict(rule)
            normalized["scope"] = rule_scope
            matched.append(normalized)
    return matched


def evaluate_companion_path_rules(
    profile: dict | None,
    touched_paths: list[str],
    *,
    scope: str,
) -> list[dict]:
    """Evaluate declarative `companion_path_rules` in `scope` (`gating` or `push`)."""
    if scope not in VALID_MATCH_SCOPES:
        raise ValueError(f"invalid companion rule match scope: {scope}")
    if not profile or not touched_paths:
        return []
    rules = profile.get("companion_path_rules") or []
    if not isinstance(rules, list):
        return []

    allowed_scopes = {"both", scope}
    cleaned_paths = sorted({p.strip() for p in touched_paths if isinstance(p, str) and p.strip()})
    if not cleaned_paths:
        return []

    results: list[dict] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rule_scope = rule.get("scope", "both")
        if rule_scope not in allowed_scopes:
            continue
        when_paths = rule.get("when_paths") or []
        req_paths = rule.get("require_any_paths") or []
        all_paths = rule.get("require_all_paths") or []
        min_files = rule.get("min_changed_files", 1)
        if not when_paths or not (req_paths or all_paths):
            continue
        triggered = [p for p in cleaned_paths if match_posix_glob(p, when_paths)]
        if len(triggered) < min_files:
            continue
        any_ok = not req_paths or any(match_posix_glob(p, req_paths) for p in cleaned_paths)
        missing = [pat for pat in all_paths if not any(match_posix_glob(p, [pat]) for p in cleaned_paths)]
        satisfied_by = [p for p in cleaned_paths if match_posix_glob(p, req_paths + all_paths)]
        requirements = []
        if not any_ok:
            requirements.append(f"at least one of {req_paths}")
        if missing:
            requirements.append(f"each of {missing}")
        results.append({
            "rule": rule["name"],
            "scope": rule_scope,
            "enforcement": rule.get("enforcement", "block"),
            "triggered_count": len(triggered),
            "min_changed_files": min_files,
            "matched_trigger_paths": triggered[:20],
            "require_any_paths": list(req_paths),
            "satisfied_by": satisfied_by[:20],
            "require_all_paths": all_paths,
            "missing_all_paths": missing,
            "passed": any_ok and not missing,
            "message": rule.get("message") or (
                "missing companion changes matching " + " and ".join(requirements) if requirements else "companion paths satisfied"
            ),
        })
    return results
