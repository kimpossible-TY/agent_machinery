"""Repository invariant profiles and worktree-aware canonical repo identity for omb-runner."""
import fnmatch
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import time

from .config import RunnerConfig
from . import vm_context

VALID_RULE_SCOPES = frozenset({"both", "gating", "push"})
VALID_MATCH_SCOPES = frozenset({"gating", "push"})
SLOW_INVARIANT_WARN_RATIO = 0.65
_LOG_TAIL_READ_BYTES = 16384
_LOG_SCAN_CHUNK_BYTES = 65536
_MISSING_LEDGER_MARKER = "OMB_WARNING: missing findings ledger:"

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
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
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


def resolve_merge_base(repo_root: Path, base_ref: str, head_sha: str = "HEAD", *,
                       strict: bool = False) -> str | None:
    """Resolve the merge-base commit between `base_ref` and `head_sha`, falling back to `base_ref^{commit}`."""
    if not isinstance(base_ref, str) or not base_ref.strip():
        return None
    ref = base_ref.strip()
    root = Path(repo_root)
    env = clean_git_env()
    try:
        mb = subprocess.run(
            ["git", "--no-optional-locks", *(["--no-replace-objects"] if strict else []),
             "-C", str(root), "merge-base", *(["--all"] if strict else []), ref, head_sha],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        out = (mb.stdout or "").strip()
        if mb.returncode == 0 and out and "\n" not in out:
            return out
        if strict:
            return None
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
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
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

    if "verification_policy" in data:
        from .verification_policy import validate_policy
        validate_policy(data["verification_policy"])

    if "require_clean_commit" in data and type(data["require_clean_commit"]) is not bool:
        raise ValueError(f"require_clean_commit must be a boolean: {source}")

    if "branch_base_ref" in data:
        bref = data["branch_base_ref"]
        if bref is not None and (not isinstance(bref, str) or not bref.strip()):
            raise ValueError(f"branch_base_ref must be a non-empty string or null: {source}")

    if "require_branch_review_on_push" in data and type(data["require_branch_review_on_push"]) is not bool:
        raise ValueError(f"require_branch_review_on_push must be a boolean: {source}")

    extended_paths = data.get("egm_30min_review_paths", [])
    if not isinstance(extended_paths, list) or any(
        not isinstance(path, str) or not path.strip() for path in extended_paths
    ):
        raise ValueError(f"egm_30min_review_paths must be a list of non-empty strings: {source}")

    review_files = data.get("review_context_files")
    if review_files is not None:
        if not isinstance(review_files, list) or any(
            not isinstance(item, str) or not item.strip() for item in review_files
        ):
            raise ValueError(f"review_context_files must be a list of non-empty strings: {source}")

    protected_specs = data.get("protected_spec_paths")
    if protected_specs is not None:
        if not isinstance(protected_specs, list) or any(
            not isinstance(item, str) or not item.strip() for item in protected_specs
        ):
            raise ValueError(f"protected_spec_paths must be a list of non-empty strings: {source}")

    spec_context_rules = data.get("review_spec_context_rules")
    if spec_context_rules is not None:
        if not isinstance(spec_context_rules, list):
            raise ValueError(f"review_spec_context_rules must be a list of objects: {source}")
        for idx, rule in enumerate(spec_context_rules):
            if not isinstance(rule, dict):
                raise ValueError(f"review_spec_context_rules[{idx}] must be an object: {source}")
            if "name" in rule and rule["name"] is not None:
                if not isinstance(rule["name"], str) or not rule["name"].strip():
                    raise ValueError(f"review_spec_context_rules[{idx}].name must be a non-empty string: {source}")
            when_paths = rule.get("when_paths")
            if not isinstance(when_paths, list) or not when_paths or any(
                not isinstance(p, str) or not p.strip() for p in when_paths
            ):
                raise ValueError(f"review_spec_context_rules[{idx}].when_paths must be a non-empty list of strings: {source}")
            spec_paths = rule.get("spec_paths")
            if not isinstance(spec_paths, list) or not spec_paths or any(
                not isinstance(p, str) or not p.strip() for p in spec_paths
            ):
                raise ValueError(f"review_spec_context_rules[{idx}].spec_paths must be a non-empty list of strings: {source}")
            for int_key in ("max_chars_per_file", "max_total_chars"):
                if int_key in rule and rule[int_key] is not None:
                    val = rule[int_key]
                    if type(val) is not int or val < 1:
                        raise ValueError(f"review_spec_context_rules[{idx}].{int_key} must be a positive integer: {source}")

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
            if "timeout_sec" in rule and rule["timeout_sec"] is not None:
                timeout_sec = rule["timeout_sec"]
                if type(timeout_sec) is not int or timeout_sec < 1:
                    raise ValueError(f"invariant_rules[{idx}].timeout_sec must be a positive integer: {source}")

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

    gui_test = data.get("gui_test")
    if gui_test is not None:
        if not isinstance(gui_test, dict):
            raise ValueError(f"gui_test must be an object: {source}")
        backend = gui_test.get("backend")
        if backend is not None:
            if not isinstance(backend, str) or backend not in ("auto", "cua", "agent-desktop"):
                raise ValueError(f"gui_test.backend must be one of auto|cua|agent-desktop: {source}")
        for str_key in ("artifact_path", "build_cmd", "launch_cmd", "acceptance_plan_path"):
            val = gui_test.get(str_key)
            if val is not None and (not isinstance(val, str) or not val.strip()):
                raise ValueError(f"gui_test.{str_key} must be a non-empty string or null: {source}")
        for rel_key in ("artifact_path", "acceptance_plan_path"):
            val = gui_test.get(rel_key)
            if isinstance(val, str) and val.strip():
                rp = PurePosixPath(val.strip())
                if ".." in rp.parts:
                    raise ValueError(f"gui_test.{rel_key} must not contain '..': {source}")
                if rel_key == "acceptance_plan_path" and rp.is_absolute():
                    # Absolute acceptance plans are allowed only when explicitly needed, no '..' traversal.
                    pass
        isolated_env = gui_test.get("isolated_env")
        if isolated_env is not None:
            if not isinstance(isolated_env, dict) or any(
                not isinstance(k, str) or not k.strip() or not isinstance(v, str)
                for k, v in isolated_env.items()
            ):
                raise ValueError(f"gui_test.isolated_env must be a string-to-string mapping: {source}")
        resources = gui_test.get("resources")
        if resources is not None:
            if not isinstance(resources, list) or any(
                not isinstance(r, str) or not r.strip() for r in resources
            ):
                raise ValueError(f"gui_test.resources must be a list of non-empty strings: {source}")
        design_skills = gui_test.get("design_skills")
        if design_skills is not None:
            if not isinstance(design_skills, list) or any(
                not isinstance(s, str) or not s.strip() or ".." in PurePosixPath(s.strip()).parts
                for s in design_skills
            ):
                raise ValueError(f"gui_test.design_skills must be a list of non-empty strings without '..': {source}")

    return data


def _read_profile(candidate: Path) -> dict | None:
    if candidate.is_symlink():
        raise ValueError(f"refusing symlink repo profile: {candidate}")
    try:
        raw = _read_regular_file_nofollow(candidate)
    except FileNotFoundError:
        return None
    try:
        loaded = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"invalid JSON in repo profile {candidate}: {exc}") from exc
    return _validate_profile_dict(loaded, candidate)


def load_operator_profile(config: RunnerConfig, canonical_root: Path) -> dict | None:
    profiles_dir = config.state_dir / "repo-profiles"
    if profiles_dir.is_symlink():
        raise ValueError(f"refusing symlink repo-profiles directory: {profiles_dir}")
    return _read_profile(profiles_dir / f"{canonical_root.name}.json") if canonical_root.name else None


def load_repo_profile(config: RunnerConfig, repo_root: Path) -> dict | None:
    """Load a repository profile from checkout, canonical root, or state_dir/repo-profiles."""
    repo_resolved = Path(repo_root).resolve()
    canonical_root = resolve_canonical_repo_root(repo_resolved)
    if (config.state_dir / "repo-profiles").is_symlink():
        raise ValueError(f"refusing symlink repo-profiles directory: {config.state_dir / 'repo-profiles'}")
    for root in dict.fromkeys((repo_resolved, canonical_root)):
        profile = _read_profile(root / ".omb-runner.json")
        if profile is not None:
            return profile
    return load_operator_profile(config, canonical_root)


def load_merge_policy_profile(repo: Path, base_sha: str) -> dict:
    """Load the profile blob from the trusted base tree."""
    def git(*args):
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), *args], capture_output=True,
            env=clean_git_env(), timeout=30, check=True,
        ).stdout

    source = Path(f"{base_sha}:.omb-runner.json")
    try:
        tree_entry = git("ls-tree", base_sha, "--", ".omb-runner.json")
        if not tree_entry:
            source = Path(f"{base_sha}:.omb-runner-merge.json")
            tree_entry = git("ls-tree", base_sha, "--", ".omb-runner-merge.json")
        if not tree_entry.startswith((b"100644 blob ", b"100755 blob ")):
            raise ValueError(f"merge_base_profile_missing_or_not_regular:{source}")
        profile = json.loads(git("show", str(source)))
    except subprocess.SubprocessError as exc:
        raise ValueError(f"merge_base_profile_unreadable:{source}") from exc
    return _validate_profile_dict(profile, source)


def load_run_profile(config: RunnerConfig, repo: Path, context: dict) -> dict | None:
    vm = vm_context.for_run(repo, context)
    if vm is not None:
        return vm["profile"]
    if "verification_repo_profile" in context:
        return context["verification_repo_profile"]
    return load_repo_profile(config, repo)


def load_review_contract(repo, profile, changed_files, *, base=None):
    """Use only regular files from the trusted Git tree for protected reviews."""
    blobs = None
    if base is not None:
        if len(base) not in (40, 64) or any(c not in "0123456789abcdef" for c in base):
            raise ValueError("invalid review contract base")
        if not profile or not (profile.get("review_context_files") or profile.get("review_spec_context_rules")):
            return "", ""
        tree = subprocess.check_output(
            ["git", "-C", repo, "ls-tree", "-rz", "--full-tree", base],
            env=clean_git_env(), timeout=30,
        )
        blobs = {}
        for entry in tree.split(b"\0"):
            if not entry:
                continue
            info, name = entry.split(b"\t", 1)
            mode, kind, oid = info.split()
            if mode in (b"100644", b"100755") and kind == b"blob":
                blobs[os.fsdecode(name)] = oid.decode("ascii")
    return (load_review_context_excerpt(repo, profile, blobs=blobs),
            load_review_spec_context_excerpt(repo, profile, changed_files, blobs=blobs))


def _contract_text(repo, rel, blobs):
    if blobs is not None:
        if rel not in blobs:
            return ""
        return subprocess.check_output(
            ["git", "-C", repo, "cat-file", "blob", blobs[rel]],
            env=clean_git_env(), timeout=30, text=True, encoding="utf-8", errors="replace",
        )
    try:
        resolved = _safe_resolve_repo_rel_file(repo, rel)
        return _read_regular_file_nofollow(resolved[1]) if resolved else ""
    except (OSError, ValueError):
        return ""


def load_review_context_excerpt(
    repo_root: Path,
    profile: dict | None,
    max_chars_per_file: int = 4000,
    *,
    blobs=None,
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

        text = _contract_text(repo_resolved, norm_rel, blobs)
        excerpt = text[:max_chars_per_file]
        if not excerpt.strip():
            continue
        seen.add(norm_rel)
        sections.append(f"### {norm_rel}\n{excerpt}")

    return "\n\n".join(sections)


def _has_glob_meta(pattern: str) -> bool:
    return any(ch in pattern for ch in ("*", "?", "["))


def _safe_resolve_repo_rel_file(repo_resolved: Path, rel: str) -> tuple[str, Path] | None:
    rel_posix = PurePosixPath(rel.strip())
    if rel_posix.is_absolute() or ".." in rel_posix.parts or not rel_posix.parts or ".git" in rel_posix.parts:
        return None
    cur = repo_resolved
    for part in rel_posix.parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    if not cur.is_file():
        return None
    try:
        resolved = cur.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(repo_resolved):
        return None
    return rel_posix.as_posix(), cur


def _expand_safe_spec_glob(repo_resolved: Path, pattern: str) -> list[tuple[str, Path]]:
    pat = pattern.strip()
    while pat.startswith("./"):
        pat = pat[2:]
    if not pat or pat.startswith("/"):
        return []
    parts = PurePosixPath(pat).parts
    if ".." in parts or ".git" in parts:
        return []

    if not _has_glob_meta(pat):
        resolved = _safe_resolve_repo_rel_file(repo_resolved, pat)
        return [resolved] if resolved is not None else []

    # Walk from the deepest non-glob directory prefix without following symlinks.
    static_parts: list[str] = []
    for part in parts:
        if _has_glob_meta(part):
            break
        static_parts.append(part)

    walk_root = repo_resolved
    for part in static_parts:
        walk_root = walk_root / part
        if walk_root.is_symlink() or not walk_root.exists():
            return []
    if not walk_root.is_dir():
        return []

    matches: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(walk_root, followlinks=False):
        cur_dir = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d != ".git" and not (cur_dir / d).is_symlink()
        )
        for fname in sorted(filenames):
            fpath = cur_dir / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                rel_posix = fpath.relative_to(repo_resolved).as_posix()
                resolved = fpath.resolve(strict=True)
            except (OSError, ValueError):
                continue
            if not resolved.is_relative_to(repo_resolved):
                continue
            if match_posix_glob(rel_posix, [pat]):
                matches.append((rel_posix, fpath))
    return matches


def load_review_spec_context_excerpt(
    repo_root: Path,
    profile: dict | None,
    touched_paths: list[str],
    *,
    max_chars_per_file: int = 4000,
    max_total_chars: int = 24000,
    blobs=None,
) -> str:
    """Safely load path-scoped OpenSpec excerpts matched by `review_spec_context_rules`."""
    if not profile or not touched_paths or max_chars_per_file <= 0 or max_total_chars <= 0:
        return ""
    rules = profile.get("review_spec_context_rules") or []
    if not isinstance(rules, list) or not rules:
        return ""

    cleaned_touched = [p for p in touched_paths if isinstance(p, str) and p]
    if not cleaned_touched:
        return ""

    repo_resolved = Path(repo_root).resolve()
    matched_files: list[tuple[str, int]] = []
    seen: set[str] = set()
    effective_total_cap = max_total_chars

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        when_paths = rule.get("when_paths") or []
        spec_paths = rule.get("spec_paths") or []
        if not when_paths or not spec_paths:
            continue
        if not any(match_posix_glob(p, when_paths) for p in cleaned_touched):
            continue
        per_file_cap = rule.get("max_chars_per_file") or max_chars_per_file
        if isinstance(rule.get("max_total_chars"), int) and rule["max_total_chars"] > 0:
            effective_total_cap = min(effective_total_cap, rule["max_total_chars"])
        for pat in spec_paths:
            if not isinstance(pat, str) or not pat.strip():
                continue
            if blobs is None:
                matches = (rel for rel, _ in _expand_safe_spec_glob(repo_resolved, pat))
            else:
                if pat.strip().startswith("/") or {"..", ".git"}.intersection(PurePosixPath(pat.strip()).parts):
                    continue
                matches = (rel for rel in blobs if match_posix_glob(rel, [pat]))
            for rel_posix in matches:
                if rel_posix in seen:
                    continue
                seen.add(rel_posix)
                matched_files.append((rel_posix, per_file_cap))

    if not matched_files:
        return ""

    sections: list[str] = []
    omitted: list[str] = []
    used_chars = 0

    for rel_posix, per_file_cap in matched_files:
        text = _contract_text(repo_resolved, rel_posix, blobs)
        if not text.strip():
            continue

        if len(text) > per_file_cap:
            omitted_chars = len(text) - per_file_cap
            body = text[:per_file_cap] + f"\n... [TRUNCATED: {omitted_chars} chars omitted; read {rel_posix} directly if needed]"
        else:
            body = text
        section = f"### {rel_posix}\n{body}"

        if used_chars + len(section) > effective_total_cap:
            remaining = effective_total_cap - used_chars
            header = f"### {rel_posix}\n"
            if remaining >= len(header) + 200:
                allowance = remaining - len(header)
                clipped = text[:allowance]
                sections.append(
                    f"{header}{clipped}\n... [TRUNCATED: total spec context cap ({effective_total_cap} chars) reached; read {rel_posix} directly if needed]"
                )
                used_chars = effective_total_cap
            else:
                omitted.append(rel_posix)
            continue

        sections.append(section)
        used_chars += len(section) + 2

    if omitted:
        sections.append(
            f"[SPEC CONTEXT TRUNCATED: total cap ({effective_total_cap} chars) reached; "
            f"omitted {len(omitted)} spec file(s): {', '.join(omitted)} — read them directly if relevant]"
        )

    return "\n\n".join(sections)


def _match_single_posix_glob(norm: str, pat: str, *, match_directory: bool = False) -> bool:
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        if not prefix or norm == prefix or norm.startswith(prefix + "/"):
            return True
    elif pat.endswith("/"):
        prefix = pat.rstrip("/")
        if not prefix or (match_directory and norm == prefix) or norm.startswith(prefix + "/"):
            return True
        if re.search(r"[*?\[]", prefix):
            return (match_directory and _match_single_posix_glob(norm, prefix, match_directory=True)) or any(
                _match_single_posix_glob(parent.as_posix(), prefix, match_directory=True)
                for parent in PurePosixPath(norm).parents if parent.parts
            )
    if fnmatch.fnmatch(norm, pat):
        return True
    if pat.startswith("**/") and _match_single_posix_glob(norm, pat[3:], match_directory=match_directory):
        return True
    idx = pat.find("/**/")
    while idx != -1:
        collapsed = pat[:idx] + "/" + pat[idx + 4 :]
        if _match_single_posix_glob(norm, collapsed, match_directory=match_directory):
            return True
        idx = pat.find("/**/", idx + 1)
    return False


def _normalized_posix_pattern(raw: str) -> str:
    pattern = raw.strip()
    while pattern.startswith("./"):
        pattern = pattern[2:]
    return pattern.lstrip("/")


def _posix_globs(patterns: list[str]):
    for raw in patterns:
        if isinstance(raw, str) and (pat := _normalized_posix_pattern(raw)):
            yield pat


def match_posix_glob(rel_posix: str, patterns: list[str]) -> bool:
    """Match a repo-relative POSIX path against glob patterns (`_is_allowed_test_path` semantics)."""
    norm = PurePosixPath(rel_posix).as_posix().lstrip("/")
    return bool(norm) and any(_match_single_posix_glob(norm, pat) for pat in _posix_globs(patterns))


def may_match_posix_glob_under(directory: str, patterns: list[str]) -> bool:
    """Conservatively match a rule against possible files in a write directory."""
    directory = PurePosixPath(directory).as_posix().lstrip("/")
    if not directory:
        return False
    dir_parts = PurePosixPath(directory).parts
    for pat in _posix_globs(patterns):
        if _match_single_posix_glob(directory, pat, match_directory=True) or pat.startswith(directory + "/"):
            return True
        # An initial literal prefix bounds wildcard matches, including directory
        # suffixes and the zero-directory cases of **/. Wildcards can span '/'.
        wildcard = re.search(r"[*?\[]", pat)
        if wildcard:
            prefix = PurePosixPath(pat[:wildcard.start()].rpartition("/")[0]).parts
            common = min(len(dir_parts), len(prefix))
            if dir_parts[:common] == prefix[:common]:
                return True
        elif directory == ".":
            return True
    return False


def might_match_write_scope(scope: str, patterns: list[str]) -> bool:
    """Include rules that may match a path the task can create under scope.

    fnmatch wildcards can span slashes. The literal prefix can rule out
    disjoint trees, including for paths that are absent from the checkout.
    """
    if scope == "." or match_posix_glob(scope, patterns):
        return True
    descendant = scope + "/"
    for raw in patterns:
        pattern = _normalized_posix_pattern(raw)
        meta = re.search(r"[*?\[]", pattern)
        if meta is None:
            if pattern.startswith(descendant):
                return True
            continue
        prefix = pattern[:meta.start()]
        if prefix.startswith(descendant) or descendant.startswith(prefix):
            return True
    return False


def match_protected_spec_paths(
    profile: dict | None,
    modified_paths: list[str],
) -> list[str]:
    """Return sorted repo-relative paths from `modified_paths` matching `protected_spec_paths`."""
    if not profile or not modified_paths:
        return []
    patterns = profile.get("protected_spec_paths") or []
    if not isinstance(patterns, list) or not patterns:
        return []
    matched = {
        p.strip()
        for p in modified_paths
        if isinstance(p, str) and p.strip() and match_posix_glob(p.strip(), patterns)
    }
    return sorted(matched)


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
    cleaned_paths = [p for p in touched_paths if isinstance(p, str) and p]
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


def resolve_invariant_timeout_sec(rule: dict, config: RunnerConfig) -> int:
    """Return per-rule `timeout_sec` when set, otherwise `config.default_gate_timeout_sec`."""
    raw = rule.get("timeout_sec")
    if raw is None:
        return config.default_gate_timeout_sec
    if type(raw) is not int or raw < 1:
        raise ValueError(f"invariant rule {rule.get('name')!r} timeout_sec must be a positive integer, got {raw!r}")
    return raw


def evaluate_slow_invariant_warning(
    *,
    rule_name: str,
    duration_sec: float,
    timeout_sec: int,
    warn_ratio: float = SLOW_INVARIANT_WARN_RATIO,
) -> dict | None:
    """Return slow-invariant warning metadata when a passing invariant exceeds `warn_ratio` of its timeout."""
    threshold_sec = round(timeout_sec * warn_ratio, 3)
    if duration_sec <= threshold_sec:
        return None
    pct = (duration_sec / timeout_sec) * 100.0
    pct_threshold = int(round(warn_ratio * 100))
    message = (
        f"OMB_WARNING: slow invariant rule '{rule_name}' passed in "
        f"{duration_sec:.2f}s / {timeout_sec}s ({pct:.1f}% > {pct_threshold}% threshold)"
    )
    return {
        "reason": "slow_invariant",
        "message": message,
        "warn_ratio": warn_ratio,
        "warn_threshold_sec": threshold_sec,
    }


def _read_log_tail(
    log_path: Path,
    *,
    max_chars: int = 500,
    max_bytes: int = _LOG_TAIL_READ_BYTES,
) -> str:
    """Read at most `max_bytes` from the end of `log_path` and return the last `max_chars` stripped chars."""
    if not log_path.is_file():
        return ""
    size = log_path.stat().st_size
    with log_path.open("rb") as stream:
        if size > max_bytes:
            stream.seek(size - max_bytes)
        raw = stream.read(max_bytes)
    return raw.decode("utf-8", errors="replace").strip()[-max_chars:]


def _log_contains_marker(
    log_path: Path,
    marker: str,
    *,
    chunk_bytes: int = _LOG_SCAN_CHUNK_BYTES,
) -> bool:
    """Scan `log_path` in fixed-size chunks for UTF-8 `marker` without loading the full file."""
    if not log_path.is_file():
        return False
    needle = marker.encode("utf-8")
    if not needle:
        return True
    overlap = len(needle) - 1
    prev = b""
    with log_path.open("rb") as stream:
        while True:
            chunk = stream.read(chunk_bytes)
            if not chunk:
                return False
            buf = prev + chunk
            if needle in buf:
                return True
            prev = buf[-overlap:] if overlap else b""


def run_invariant_rules(
    *,
    rules: list[dict],
    config: RunnerConfig,
    repo_root: str,
    command_prefix: str,
    log_path_fn,
    run_command_fn,
    env_overrides: dict[str, str] | None = None,
    include_log_path: bool = False,
    include_output_tail: bool = False,
    gate_name: str | None = None,
    warn_stream=None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Execute matched invariant rule commands with per-rule timeouts and slow-pass warnings."""
    from . import integrations

    invariant_results: list[dict] = []
    warnings: list[dict] = []
    failures: list[dict] = []
    inv_idx = 0
    gate_prefix = {"gate": gate_name} if gate_name else {}

    for rule in rules:
        rule_timeout_sec = resolve_invariant_timeout_sec(rule, config)
        for cmd in rule.get("commands", []):
            log_path = log_path_fn(inv_idx)
            npm_script = None
            if cmd.strip() == "npm test":
                from . import bootstrap
                # Resolve before the hooks run. npm must still execute them.
                npm_script = bootstrap.declared_npm_test(repo_root)
            cmd_kwargs: dict = {
                "repo_root": repo_root,
                "log_path": log_path,
                "timeout_sec": rule_timeout_sec,
            }
            if env_overrides is not None:
                cmd_kwargs["env_overrides"] = env_overrides

            started = time.monotonic()
            code, timed_out = run_command_fn(command_prefix + cmd, **cmd_kwargs)
            duration_sec = round(max(0.0, time.monotonic() - started), 3)

            inv_rec: dict = {
                "rule": rule["name"],
                "command": cmd,
                "exit_code": code,
                "timed_out": timed_out,
                "timeout_sec": rule_timeout_sec,
                "duration_sec": duration_sec,
            }
            if include_log_path:
                inv_rec["log_path"] = str(log_path)
            output_tail = ""
            if include_output_tail:
                output_tail = _read_log_tail(log_path)
                inv_rec["output_tail"] = output_tail

            passed = not timed_out and code == 0
            if passed:
                fmt = integrations.detect_test_log_format(npm_script or cmd)
                if fmt:
                    if npm_script:
                        check = integrations.check_npm_test_log(config, log_path, npm_script, fmt)
                    else:
                        check = integrations.check_required_log(config, log_path, code, timed_out, fmt=fmt)
                    inv_rec["test_log"] = check.payload
                    passed = check.passed
                    if not passed:
                        inv_rec["reason"] = f"{fmt}_log_unverified"
            invariant_results.append(inv_rec)

            if not passed:
                issues = warnings if rule.get("enforcement") == "warn" else failures
                issues.append({**gate_prefix, **inv_rec})
            else:
                has_missing_ledger = (
                    (_MISSING_LEDGER_MARKER in output_tail)
                    if include_output_tail
                    else False
                ) or _log_contains_marker(log_path, _MISSING_LEDGER_MARKER)
                if has_missing_ledger:
                    warnings.append({**gate_prefix, "reason": "missing_findings_ledger", **inv_rec})
                slow_warn = evaluate_slow_invariant_warning(
                    rule_name=rule["name"],
                    duration_sec=duration_sec,
                    timeout_sec=rule_timeout_sec,
                )
                if slow_warn is not None:
                    warnings.append({**gate_prefix, **slow_warn, **inv_rec})
                    stream = sys.stderr if warn_stream is None else warn_stream
                    if stream is not None:
                        print(slow_warn["message"], file=stream, flush=True)
            inv_idx += 1

    return invariant_results, warnings, failures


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
    cleaned_paths = sorted({p for p in touched_paths if isinstance(p, str) and p})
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
