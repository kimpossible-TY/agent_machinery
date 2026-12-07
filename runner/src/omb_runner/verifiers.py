"""Specialized verification strategies for omb-runner (`code-review-deep`, `code-test-isolated`, `egm-docs`, `gui-background`, `gui-live`, `gui-external`)."""
from concurrent.futures import ThreadPoolExecutor
import difflib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess

from .adapters import CliRequest
from .cli_runner import run_cli
from .config import RunnerConfig
from . import gui_backends
from . import integrations
from . import repo_profile
from . import store

VALID_STRATEGIES = frozenset({
    "standard",
    "code-review-deep",
    "code-test-isolated",
    "egm-docs",
    "gui-external",
    "gui-background",
    "gui-live",
    "gui-design",
})
DEFAULT_TEST_PATHS = ["test/**", "tests/**"]
MAX_FULL_DIFF_BYTES = 2 * 1024 * 1024
MAX_INLINE_DIFF_BYTES = 24 * 1024
MAX_UNTRACKED_FILE_BYTES = 64 * 1024

WORKTREE_IGNORED_DIR_NAMES = frozenset({
    ".git",
    "__pycache__",
    ".vite",
    ".vitest",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".cache",
})
WORKTREE_IGNORED_FILE_NAMES = frozenset({
    ".DS_Store",
    ".coverage",
})
WORKTREE_IGNORED_COPY_PATTERNS = (
    *sorted(WORKTREE_IGNORED_DIR_NAMES),
    *sorted(WORKTREE_IGNORED_FILE_NAMES),
    "*.pyc",
    ".coverage.*",
)

EGM_PRESETS: dict[str, list[str]] = {
    "light": ["comprehension", "codebase-details"],
    "feature_spec": ["zoom-out", "comprehension", "design", "structural", "style"],
    "implementation": ["comprehension", "implementation-readiness", "codebase-details", "style"],
    "full": [
        "zoom-out",
        "comprehension",
        "design",
        "structural",
        "style",
        "implementation-readiness",
        "codebase-details",
    ],
}

EGM_LENS_MAP: dict[str, tuple[str, str | None]] = {
    "zoom-out": ("agents/zoom_out.md", "resources/document_standards/zoom-out-standard.md"),
    "comprehension": ("agents/comprehension.md", None),
    "design": ("agents/design_critic.md", "resources/document_standards/feature-spec-standard.md"),
    "structural": ("agents/structural.md", "resources/document_standards/feature-spec-standard.md"),
    "style": ("agents/style.md", None),
    "implementation-readiness": (
        "agents/implementation_readiness.md",
        "resources/document_standards/implementation-readiness-standard.md",
    ),
    "codebase-details": (
        "agents/codebase_details.md",
        "resources/document_standards/implementation-readiness-standard.md",
    ),
}

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")

# Implementer-facing summary of the review bar in `_run_code_review_deep` (Finder 1/2 checklists)
# and `code-test-isolated`. The worker sees the same criteria before it is graded by them;
# update both places together when the reviewer checklist changes.
IMPLEMENTER_REVIEW_CRITERIA: tuple[str, ...] = (
    "1. 정확성·회귀: 삭제·이동한 가드(기능 비활성화 조건, 요청 크기 상한, 인증/Origin 검사, 락 순서)가 없는지, "
    "거부될 요청이 본문을 먼저 읽거나 압축 해제한 뒤에야 거부되는 순서 회귀가 없는지 확인한다.",
    "2. 교차 경계: 서버 엔드포인트·스트림(SSE/WebSocket/HTTP)·캐시 헤더·입력 검증을 바꿨다면 반대편 클라이언트·호출자·하위 서비스 "
    "파일까지 열어 수명주기(정상 EOF/timeout/재연결), 검증 규칙(길이·정규식·타입), 캐시 정책이 서로 일치하는지 확인한다.",
    "3. 오류·취소·자원 경로: 예외·timeout·취소·부분 초기화 실패 시에도 프로세스·FD·pipe·lock·임시 파일이 정리되고 "
    "오류가 삼켜지지 않는지 확인한다.",
    "4. 단일 정책 소유자: 형제 모듈에 이미 있는 전송·캐싱·압축·검증·종료 정책을 복제하거나 다른 기준으로 재구현하지 말고 "
    "기존 구현을 재사용한다.",
    "5. 명세 정합성: 아래 review_context·OpenSpec 계약을 위반하지 않는다. 관찰 가능한 동작·계약을 바꾸면 review_context가 요구하는 "
    "OpenSpec/문서 갱신을 함께 한다. 요청하지 않은 기능·리팩터링·fallback 계약 변경은 하지 않는다.",
    "6. 테스트: 변경한 동작마다 수정 전에는 실패하고 수정 후에는 통과하는 회귀 테스트를 추가한다. 픽스처가 검증 대상 경로를 직접 "
    "재현해 우회하지 않고 실제 코드 경로를 통과해야 하며, 기존 테스트의 skip·삭제·완화로 통과시키지 않는다. 테스트 파일이 "
    "write_paths 밖이면 만들지 말고 필요한 테스트를 remaining_issues에 적는다.",
)


class VerifierSpecError(ValueError):
    pass


def normalize_verification_specs(
    verify_roles: list[str] | None = None,
    verify_spec_path: str | None = None,
    *,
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
    raw_items: list[dict] = []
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
        if role in seen:
            raise VerifierSpecError(f"duplicate_verifier_role:{role}")
        seen.add(role)

        strategy = item.get("strategy", "standard")
        if strategy not in VALID_STRATEGIES:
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
            if preset not in EGM_PRESETS:
                raise VerifierSpecError(f"invalid_egm_preset:{preset}")
            lenses = item.get("lenses")
            if lenses is not None:
                if not isinstance(lenses, list) or not lenses or any(l not in EGM_LENS_MAP for l in lenses):
                    raise VerifierSpecError("invalid_egm_lenses")
            gctx = item.get("goldfish_context", [])
            if not isinstance(gctx, list) or any(not isinstance(g, str) or not g.strip() for g in gctx):
                raise VerifierSpecError("invalid_goldfish_context")
            normalized["target_files"] = list(targets)
            normalized["preset"] = preset
            normalized["lenses"] = list(lenses) if lenses is not None else None
            normalized["goldfish_context"] = list(gctx)
        elif strategy in ("gui-background", "gui-live"):
            backend_name = item.get("backend")
            if backend_name is None:
                backend_name = "auto" if strategy == "gui-background" else "agent-desktop"
            if not isinstance(backend_name, str) or backend_name not in gui_backends.VALID_GUI_BACKENDS:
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
            if strategy == "gui-live" and gui_backends.LIVE_GUI_FOCUS_RESOURCE not in normalized["resources"]:
                normalized["resources"].append(gui_backends.LIVE_GUI_FOCUS_RESOURCE)
            normalized["backend"] = backend_name
            normalized["artifact_path"] = artifact_p
            normalized["acceptance_plan_path"] = acc_p
            normalized["build_cmd"] = item["build_cmd"].strip() if isinstance(item.get("build_cmd"), str) else None
            normalized["launch_cmd"] = item["launch_cmd"].strip() if isinstance(item.get("launch_cmd"), str) else None
            normalized["only_unresolved"] = only_unresolved
        elif strategy == "gui-design":
            backend_name = item.get("backend") or "auto"
            if not isinstance(backend_name, str) or backend_name not in gui_backends.VALID_GUI_BACKENDS:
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


def _verifier_schema_hint() -> str:
    return (
        '{"role":"...","verdict":"pass"|"fail"|"blocked"|"unverified","findings":["..."],'
        '"checked_sha":string|null,"evidence":["..."],"unverified_items":["..."],"next_action":string|null}'
    )


def _resolve_effective_review_base(
    run: dict,
    ctx: dict,
    spec: dict,
    profile: dict | None,
) -> tuple[str | None, str | None, str | None]:
    """Return `(effective_base_sha, review_base_ref, error)` for diff capture."""
    explicit_ref = spec.get("review_base") or ctx.get("review_base_ref")
    if not explicit_ref and ctx.get("review_only"):
        explicit_ref = (profile or {}).get("branch_base_ref")
    if not explicit_ref:
        return run["base_sha"], None, None

    head_ref = run.get("current_sha") or "HEAD"
    resolved = repo_profile.resolve_merge_base(Path(run["repo_root"]), explicit_ref, head_ref)
    if not resolved:
        return None, explicit_ref, f"invalid_review_base:{explicit_ref}"
    return resolved, explicit_ref, None


def _collect_untracked_files(repo: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.quotePath=false", "-C", str(repo), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        text=True,
        env=repo_profile.clean_git_env(),
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    out: list[str] = []
    entries = proc.stdout.split("\0")
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        if not entry or len(entry) < 4:
            idx += 1
            continue
        xy = entry[:2]
        rel = entry[3:]
        if "R" in xy or "C" in xy:
            idx += 2
            continue
        idx += 1
        if xy == "??":
            out.append(rel)
    return out


def _capture_diff_bundle(
    config: RunnerConfig,
    run: dict,
    spec: dict,
    run_dir: Path,
    *,
    diff_base_sha: str | None = None,
) -> dict:
    repo = Path(run["repo_root"])
    effective_base = diff_base_sha or run["base_sha"]
    log_dir = run_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    diff_path = log_dir / "code-review-diff.patch"
    git_env = repo_profile.clean_git_env()

    stat_proc = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.quotePath=false", "-C", str(repo), "diff", "--stat", effective_base],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=30,
        check=False,
    )
    diff_stat = (stat_proc.stdout or "").strip()

    names_proc = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.quotePath=false", "-C", str(repo), "diff", "--name-only", "-z", effective_base],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=30,
        check=False,
    )
    changed_files: list[str] = (
        [p for p in (names_proc.stdout or "").split("\0") if p]
        if names_proc.returncode == 0 and names_proc.stdout
        else []
    )

    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), "diff", effective_base],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=30,
        check=False,
    )
    diff_text = proc.stdout or ""

    untracked_rels = _collect_untracked_files(repo)
    untracked_parts: list[str] = []
    repo_resolved = repo.resolve()
    seen_files = set(changed_files)
    for rel in untracked_rels:
        rel_posix = PurePosixPath(rel)
        if rel_posix.is_absolute() or ".." in rel_posix.parts or ".git" in rel_posix.parts:
            continue
        fp = repo / rel_posix
        if fp.is_symlink() or not fp.is_file():
            continue
        try:
            if not fp.resolve().is_relative_to(repo_resolved):
                continue
            raw_text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if rel not in seen_files:
            changed_files.append(rel)
            seen_files.add(rel)
        body = raw_text[:MAX_UNTRACKED_FILE_BYTES]
        trunc_note = f"\n... [untracked file truncated at {MAX_UNTRACKED_FILE_BYTES} chars of {len(raw_text)}]" if len(raw_text) > MAX_UNTRACKED_FILE_BYTES else ""
        untracked_parts.append(f"=== NEW UNTRACKED FILE: {rel} ===\n{body}{trunc_note}")

    if untracked_parts:
        prefix = diff_text + ("\n\n" if diff_text.strip() else "")
        diff_text = prefix + "\n\n".join(untracked_parts)
    elif not diff_text.strip():
        parts = []
        for rel in run["context"]["task_snapshot"].get("write_paths", []):
            fp = repo / rel
            if fp.is_file() and not fp.is_symlink():
                if rel not in seen_files:
                    changed_files.append(rel)
                    seen_files.add(rel)
                parts.append(f"=== {rel} ===\n" + fp.read_text(encoding="utf-8", errors="replace")[:MAX_UNTRACKED_FILE_BYTES])
        diff_text = "\n".join(parts)

    total_chars = len(diff_text)
    file_truncated = total_chars > MAX_FULL_DIFF_BYTES
    written_text = diff_text[:MAX_FULL_DIFF_BYTES]
    if file_truncated:
        written_text += f"\n\n... [DIFF FILE TRUNCATED AT {MAX_FULL_DIFF_BYTES} / {total_chars} CHARS — run git diff {effective_base} on individual changed_files]"
    diff_path.write_text(written_text, encoding="utf-8")

    inline_truncated = total_chars > MAX_INLINE_DIFF_BYTES
    inline_excerpt = diff_text[:MAX_INLINE_DIFF_BYTES]
    changed_files = sorted(set(changed_files))

    if inline_truncated:
        truncation_banner = (
            f"[WARNING: INLINE DIFF TRUNCATED — showing {len(inline_excerpt)} / {total_chars} chars across {len(changed_files)} changed file(s). "
            f"Full diff file: {diff_path} (file_truncated={file_truncated}). "
            f"You MUST read {diff_path} and inspect EVERY file in changed_files directly before returning verdict='pass'.]"
        )
    else:
        truncation_banner = f"[Full diff included inline: {total_chars} chars across {len(changed_files)} changed file(s).]"

    jscpd_summary = None
    if spec.get("use_jscpd") and Path(config.jscpd_bin).is_file():
        jscpd_out = log_dir / "jscpd"
        jscpd_out.mkdir(parents=True, exist_ok=True, mode=0o700)
        candidate_rels = sorted(set(changed_files) | set(run["context"]["task_snapshot"].get("write_paths", [])))
        targets = [str(repo / rel) for rel in candidate_rels if (repo / rel).exists()]
        if not targets:
            targets = [str(repo)]
        subprocess.run(
            [config.jscpd_bin, "--output", str(jscpd_out), "--reporters", "json", "--silent", *targets],
            capture_output=True, text=True, timeout=30, check=False,
        )
        rep = jscpd_out / "jscpd-report.json"
        if rep.is_file():
            try:
                data = json.loads(rep.read_text(encoding="utf-8"))
                stats = data.get("statistics", {}).get("total", {})
                dups = data.get("duplicates", [])[:10]
                jscpd_summary = json.dumps({"statistics": stats, "duplicates_sample": dups}, ensure_ascii=False)[:4000]
            except ValueError:
                jscpd_summary = None

    return {
        "diff_base_sha": effective_base,
        "diff_path": diff_path,
        "diff_stat": diff_stat or "(no git diff --stat)",
        "changed_files": changed_files,
        "inline_excerpt": inline_excerpt,
        "inline_truncated": inline_truncated,
        "file_truncated": file_truncated,
        "total_chars": total_chars,
        "truncation_banner": truncation_banner,
        "jscpd_summary": jscpd_summary,
    }


def _capture_diff_and_jscpd(config: RunnerConfig, run: dict, spec: dict, run_dir: Path) -> tuple[Path, str | None]:
    bundle = _capture_diff_bundle(config, run, spec, run_dir)
    return bundle["diff_path"], bundle["jscpd_summary"]


def _make_attempt_record(step_name: str, attempt: int, cand: dict, started_at: int, finished_at: int, res) -> store.AttemptRecord:
    return store.AttemptRecord(
        step_name=step_name,
        attempt=attempt,
        executor=cand["executor"],
        profile_id=cand["id"],
        model=cand["model"],
        quota_group=cand["quota_group"],
        cli_session_id=res.session_id,
        exit_code=res.exit_code,
        status=res.status,
        stdout_log_path=res.stdout_log_path,
        stderr_log_path=res.stderr_log_path,
        result_json=res.structured_output or ({"error": res.error_detail} if res.error_detail else None),
        started_at=started_at,
        finished_at=finished_at,
    )


def _record_quota_or_auth(config: RunnerConfig, run_id: str, ctx: dict, cand: dict, res, finished_at: int) -> None:
    if res.status == "quota_429":
        cooldown = res.retry_after_sec if res.retry_after_sec and res.retry_after_sec > 0 else config.default_quota_cooldown_sec
        reset_ts = finished_at + cooldown
        if ctx.get("readiness_path"):
            integrations.update_readiness(
                config,
                readiness_path=ctx["readiness_path"],
                event="quota_429",
                quota_group=cand["quota_group"],
                blocked_until=reset_ts,
                source_run_id=run_id,
                now=finished_at,
            )
        groups = list(ctx.get("blocked_quota_groups", []))
        if cand["quota_group"] not in groups:
            groups.append(cand["quota_group"])
        ctx["blocked_quota_groups"] = groups
        resets = list(ctx.get("quota_resets", []))
        resets.append(reset_ts)
        ctx["quota_resets"] = resets
    elif res.status == "auth_error":
        if ctx.get("readiness_path"):
            integrations.update_readiness(
                config,
                readiness_path=ctx["readiness_path"],
                event="auth_error",
                profile_id=cand["id"],
                now=finished_at,
            )
        disabled = list(ctx.get("disabled_profiles", []))
        if cand["id"] not in disabled:
            disabled.append(cand["id"])
        ctx["disabled_profiles"] = disabled


def _run_fresh_verifier_cli(config: RunnerConfig, run: dict, step_name: str, cand: dict, prompt: str, attempt: int, now_fn) -> tuple[int, int, object]:
    started_at = int(now_fn())
    log_dir = config.state_dir / "runs" / run["run_id"] / "logs"
    res = run_cli(
        CliRequest(
            run_id=run["run_id"],
            step_name=step_name,
            repo_root=run["repo_root"],
            executor=cand["executor"],
            model=cand["model"],
            effort=cand.get("effort"),
            prompt=prompt,
            resume_session_id=None,
            output_schema_path=str(config.verifier_schema_path),
            timeout_sec=config.default_cli_timeout_sec,
            read_only=True,
            log_dir=str(log_dir),
            attempt=attempt,
            result_kind="verifier",
            quota_group=cand.get("quota_group"),
        ),
        config,
    )
    finished_at = int(now_fn())
    return started_at, finished_at, res


def _run_code_review_deep(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    run_id = run["run_id"]
    role = spec["role"]
    task = ctx["task_snapshot"]
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = run_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_path = reports_dir / "code-review-deep.md"

    substeps = dict(ctx.get("verifier_substeps") or {})
    sub = dict(substeps.get(role) or {"finders": {}})
    finders_done = dict(sub.get("finders") or {})

    try:
        profile = repo_profile.load_repo_profile(config, Path(run["repo_root"]))
    except (ValueError, OSError) as exc:
        report_path.write_text(
            f"review_status=incomplete\ntask_id={run['task_id']}\nrevision={run['base_sha']}..{run['current_sha']}\n"
            f"repo_profile_error={exc}\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [f"invalid_repo_profile: {exc}"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:repo_profile"],
            "next_action": "fix invalid or symlink repository profile and re-run review",
        }
        ctx["verification_results"] = results
        return [], "done", None

    effective_base_sha, review_base_ref, review_base_err = _resolve_effective_review_base(run, ctx, spec, profile)
    if review_base_err or not effective_base_sha:
        report_path.write_text(
            f"review_status=incomplete\ntask_id={run['task_id']}\nrevision={run['base_sha']}..{run['current_sha']}\n"
            f"review_base_error={review_base_err}\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [review_base_err or "invalid_review_base"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:review_base"],
            "next_action": "specify a valid --review-base ref/SHA and re-run review",
        }
        ctx["verification_results"] = results
        return [], "done", None

    ctx["review_base_sha"] = effective_base_sha
    diff_bundle = _capture_diff_bundle(config, run, spec, run_dir, diff_base_sha=effective_base_sha)
    diff_path = diff_bundle["diff_path"]
    diff_excerpt = diff_bundle["inline_excerpt"]
    jscpd_summary = diff_bundle["jscpd_summary"]
    changed_files = diff_bundle["changed_files"]
    diff_stat = diff_bundle["diff_stat"]
    truncation_banner = diff_bundle["truncation_banner"]
    review_rev_str = f"{effective_base_sha}..{run['current_sha']}"

    review_context = repo_profile.load_review_context_excerpt(Path(run["repo_root"]), profile)
    review_context_block = (
        "저장소 설계·운영 불변식(review_context) — 아래 문서는 이 저장소의 권위 있는 설계·운영 불변식이다. "
        "이 불변식을 위반하거나 뒤집는 변경을 절대 요구하지 말고, 반대로 변경 사항이 이 문서의 필수 규칙(예: OpenSpec 변경, 계약/보안 경계)을 빠뜨렸는지는 반드시 점검할 것:\n"
        f"{review_context}"
    ) if review_context else None

    review_spec_context = repo_profile.load_review_spec_context_excerpt(
        Path(run["repo_root"]),
        profile,
        changed_files,
    )
    review_spec_context_block = (
        "관련 OpenSpec 계약(review_spec_context) — 아래 OpenSpec 명세는 변경된 파일 영역에 적용되는 기존 요구사항 및 설계 철학 계약이다. "
        "승인된 명세 변경 없이 코드 변경이 아래 OpenSpec 계약이나 설계 철학을 위반·모순하는 경우, 단순 참고가 아닌 반드시 BLOCKER로 보고하고 해당 OpenSpec 파일·조항을 근거로 인용할 것:\n"
        f"{review_spec_context}"
    ) if review_spec_context else None

    pending_finders = [k for k in ("finder1", "finder2") if k not in finders_done]
    attempt_records: list[store.AttemptRecord] = []

    if pending_finders:
        cand = pick_candidate_fn(ctx, spec)
        if cand is None:
            return attempt_records, "no_candidate", None

        shared_diff_lines = [
            f"task_id={run['task_id']}, task_revision={run['base_sha']}..{run['current_sha']}, review_revision={review_rev_str}"
            + (f" (review_base={review_base_ref})" if review_base_ref else ""),
            f"원래 목표: {task['goal']}",
            f"완료 기준: {json.dumps(task['acceptance'], ensure_ascii=False)}",
            f"변경 허용 파일(write_paths): {json.dumps(task['write_paths'], ensure_ascii=False)}",
            f"실제 변경 파일 목록(changed_files, {len(changed_files)}개): {json.dumps(changed_files[:200], ensure_ascii=False)}",
            f"diff 요약(git diff --stat):\n{diff_stat}",
            f"전체 diff 스냅샷 파일: {diff_path}",
            truncation_banner,
            f"--- DIFF EXCERPT ---\n{diff_excerpt}",
        ]
        finder1_lines = [
            "역할: 독립 코드 리뷰어 Finder 1 (정확성·회귀·보안·교차경계 전담). 다른 리뷰어의 결과를 보지 않는 fresh-context 검증자다.",
            *shared_diff_lines,
        ]
        finder2_lines = [
            "역할: 독립 코드 리뷰어 Finder 2 (재사용·설계·중복·명세 전담). 다른 리뷰어의 결과를 보지 않는 fresh-context 검증자다.",
            *shared_diff_lines,
            f"jscpd 중복 보고(참고용, 차단 근거 아님): {jscpd_summary or 'none'}",
        ]
        if review_context_block:
            finder1_lines.append(review_context_block)
            finder2_lines.append(review_context_block)
        if review_spec_context_block:
            finder1_lines.append(review_spec_context_block)
            finder2_lines.append(review_spec_context_block)
        finder1_lines.extend([
            "필수 검토 체크리스트(파일 수정 금지):",
            "1. 전체 변경 열람: 인라인 diff가 잘린 경우 반드시 전체 diff 파일과 changed_files의 모든 파일을 직접 읽은 뒤 판정하고, 실제 검토한 파일들을 evidence에 기재하라.",
            "2. 삭제된 가드·실행 순서 회귀 감사: diff에서 삭제(`-`)되거나 이동된 조건문·기능 비활성화 가드(`if not <service>:` / `and <pool>`), 요청 크기 상한, 인증/Origin 검사, 락 순서를 빠짐없이 대조하라. 특히 비활성화된 기능이나 거부될 요청이 대용량 본문을 먼저 읽거나 압축 해제한 뒤에야 503/403/413을 반환하는 순서 회귀(DoS)는 반드시 BLOCKER 또는 SHOULD_FIX로 보고하라.",
            "3. 교차 경계 수명주기·계약 대조: 서버 엔드포인트, 스트림(SSE/WebSocket/HTTP), 캐시 헤더, 입력 검증 규칙을 변경했다면 반드시 반대편 클라이언트·호출자·하위 서비스 파일까지 직접 열어 확인하라. (a) 서버의 정상적 주기적 스트림 종료(EOF/timeout)를 클라이언트가 오류로 카운트해 재연결을 포기하거나 폴링으로 영구 강등시키는지, (b) HTTP 계층과 서비스/풀 계층의 입력 검증 규칙(길이·정규식·타입)이 불일치하는지, (c) 서버 캐시 헤더(Cache-Control/ETag/304)와 클라이언트/SW 캐시가 충돌하는지 검증하라.",
            "4. 저장소 정책·명세(OpenSpec 등) 준수: review_context에 명시된 필수 계약(예: observable behavior/contract 변경 시 OpenSpec 문서 추가)이 명시적 면제 없이 누락되었으면 SHOULD_FIX로 보고하라. 또한 주입된 OpenSpec 계약(review_spec_context)의 기존 요구사항·설계 철학을 승인된 명세 변경 없이 코드 변경이 위반·모순하는 경우 반드시 BLOCKER로 보고하라.",
            "읽기 전용 샌드박스 규칙: 이 리뷰어는 읽기 전용 샌드박스에서 실행되므로 임시 디렉터리 생성(tempfile/mktemp), 파일 쓰기, 로컬 소켓 바인딩, 선택적 외부 환경 설정이 필요한 테스트를 직접 실행하지 못할 수 있다. 테스트 실행 검증은 별도의 code-tester 및 GATING 단계가 담당한다. 이러한 샌드박스/환경 제약으로 테스트를 실행하지 못한 사실은 unverified_items에 참고 사항으로만 기록하고, 코드/diff 검토에서 BLOCKER나 SHOULD_FIX 결함이 0건이면 verdict를 'unverified'로 내리지 말고 'pass'로 판정할 것.",
            f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_verifier_schema_hint()}",
        ])
        finder2_lines.extend([
            "필수 검토 체크리스트(파일 수정 금지):",
            "1. 전체 변경 열람: 인라인 diff가 잘린 경우 반드시 전체 diff 파일과 changed_files의 모든 파일을 직접 읽은 뒤 판정하고, 실제 검토한 파일들을 evidence에 기재하라.",
            "2. 교차 파일 정책 중복 감사: changed_files 전체와 형제 핸들러/모듈 간에 전송·캐싱·압축·프레이밍·입력검증 정책이 중복 구현되거나 서로 다른 기준으로 분산되지 않았는지 대조하고, 단일 소유자(single owner)로 통합해야 할 중복이나 불일치는 SHOULD_FIX로 보고하라.",
            "3. SOLID·의존 경계·YAGNI 및 명세 정합성: 불필요한 추상화/오버엔지니어링을 지적하되, review_context의 아키텍처 소유권 및 필수 문서/OpenSpec 계약 누락도 함께 점검하라.",
            "읽기 전용 샌드박스 규칙: 이 리뷰어는 읽기 전용 샌드박스에서 실행되므로 임시 디렉터리 생성(tempfile/mktemp), 파일 쓰기, 로컬 소켓 바인딩, 선택적 외부 환경 설정이 필요한 테스트를 직접 실행하지 못할 수 있다. 테스트 실행 검증은 별도의 code-tester 및 GATING 단계가 담당한다. 이러한 샌드박스/환경 제약으로 테스트를 실행하지 못한 사실은 unverified_items에 참고 사항으로만 기록하고, 코드/diff 검토에서 BLOCKER나 SHOULD_FIX 결함이 0건이면 verdict를 'unverified'로 내리지 말고 'pass'로 판정할 것.",
            f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_verifier_schema_hint()}",
        ])
        prompts = {
            "finder1": "\n".join(finder1_lines),
            "finder2": "\n".join(finder2_lines),
        }

        jobs = []
        for fkey in pending_finders:
            att = next_attempt_fn(conn, run_id, f"verify:{role}:{fkey}")
            jobs.append((fkey, att, prompts[fkey]))

        max_workers = max(1, min(config.max_parallel_verifiers, len(jobs)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                (fkey, att, pool.submit(_run_fresh_verifier_cli, config, run, f"verify:{role}:{fkey}", cand, pr, att, now_fn))
                for fkey, att, pr in jobs
            ]
            raw_outcomes = [(fkey, att, fut.result()) for fkey, att, fut in futs]

        needs_retry = False
        failed_finder = None
        for fkey, att, (st, fn, res) in raw_outcomes:
            attempt_records.append(_make_attempt_record(f"verify:{role}:{fkey}", att, cand, st, fn, res))
            if res.status == "ok":
                finders_done[fkey] = res.structured_output
            elif res.status in ("quota_429", "auth_error"):
                _record_quota_or_auth(config, run_id, ctx, cand, res, fn)
                needs_retry = True
            else:
                failed_finder = (fkey, res.error_detail or res.status)

        sub["finders"] = finders_done
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps

        if needs_retry:
            return attempt_records, "retry", None
        if failed_finder is not None:
            fkey, err = failed_finder
            report_path.write_text(
                f"review_status=incomplete\ntask_id={run['task_id']}\nrevision={run['base_sha']}..{run['current_sha']}\n"
                f"finder1={'completed' if 'finder1' in finders_done else 'failed'}\n"
                f"finder2={'completed' if 'finder2' in finders_done else 'failed'}\n\n"
                f"Failed finder: {fkey} ({err})\n",
                encoding="utf-8",
            )
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "unverified",
                "findings": [f"review_status=incomplete: {fkey} failed ({err})"],
                "checked_sha": run["current_sha"],
                "evidence": [str(report_path)],
                "unverified_items": [f"{role}:{fkey}"],
                "next_action": "inspect finder logs and re-run deep code review",
            }
            ctx["verification_results"] = results
            return attempt_records, "done", None

    # Both Finders completed -> skip Parent Synthesizer on unanimous clean pass when inline diff was not truncated.
    f1 = finders_done["finder1"]
    f2 = finders_done["finder2"]
    unanimous_clean_pass = (
        bool(spec.get("skip_synth_on_clean_pass", True))
        and not diff_bundle.get("inline_truncated")
        and not diff_bundle.get("file_truncated")
        and f1.get("verdict") == "pass"
        and f2.get("verdict") == "pass"
        and not (f1.get("findings") or [])
        and not (f2.get("findings") or [])
        and not (f1.get("unverified_items") or [])
        and not (f2.get("unverified_items") or [])
    )
    if unanimous_clean_pass:
        merged_ev: list[str] = []
        for item in [*(f1.get("evidence") or []), *(f2.get("evidence") or []), str(report_path)]:
            if isinstance(item, str) and item and item not in merged_ev:
                merged_ev.append(item)
        merged_unverified: list[str] = []
        for item in [*(f1.get("unverified_items") or []), *(f2.get("unverified_items") or [])]:
            if isinstance(item, str) and item and item not in merged_unverified:
                merged_unverified.append(item)
        report_path.write_text(
            f"review_status=complete\n"
            f"task_id={run['task_id']}\n"
            f"revision={run['base_sha']}..{run['current_sha']}\n"
            f"review_revision={review_rev_str}\n"
            f"diff_chars={diff_bundle['total_chars']}\n"
            f"changed_files_count={len(changed_files)}\n"
            f"finder1=completed\n"
            f"finder2=completed\n"
            f"synthesizer=skipped_unanimous_clean_pass\n"
            f"verdict=pass\n\n"
            f"## Findings\n- (none)\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "pass",
            "findings": [],
            "checked_sha": run["current_sha"],
            "evidence": merged_ev,
            "unverified_items": merged_unverified,
            "next_action": None,
            "review_base_sha": effective_base_sha,
            "changed_files_count": len(changed_files),
            "synthesizer_skipped": True,
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    # Otherwise run Parent Synthesizer
    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return attempt_records, "no_candidate", None

    synth_att = next_attempt_fn(conn, run_id, f"verify:{role}:synth")
    synth_lines = [
        "역할: Code Reviewer 종합기(Synthesizer). 두 독립 Finder의 결과를 원본 diff 및 요구사항과 대조해 중복 제거 후 최종 판정하라.",
        f"task_id={run['task_id']}, task_revision={run['base_sha']}..{run['current_sha']}, review_revision={review_rev_str}",
        f"원래 목표: {task['goal']}",
        f"완료 기준: {json.dumps(task['acceptance'], ensure_ascii=False)}",
        f"실제 변경 파일 목록(changed_files, {len(changed_files)}개): {json.dumps(changed_files[:200], ensure_ascii=False)}",
        f"diff 요약(git diff --stat):\n{diff_stat}",
        f"전체 diff 스냅샷 파일: {diff_path}",
        truncation_banner,
        f"Finder 1 (정확성·회귀·교차경계): {json.dumps(finders_done['finder1'], ensure_ascii=False)}",
        f"Finder 2 (재사용·설계·중복): {json.dumps(finders_done['finder2'], ensure_ascii=False)}",
    ]
    if review_context_block:
        synth_lines.append(review_context_block)
    if review_spec_context_block:
        synth_lines.append(review_spec_context_block)
    synth_lines.extend([
        "판정 규칙: BLOCKER 또는 SHOULD_FIX 항목이 1건이라도 있으면 verdict='fail', 둘 다 0건이고 범위 내 코드/diff 검토를 완료했으면 verdict='pass'. 승인된 명세 변경 없이 코드 변경이 주입된 OpenSpec 계약(review_spec_context)의 기존 요구사항·설계 철학을 위반·모순하는 경우 반드시 BLOCKER로 판정하라. 인라인 diff가 잘린 경우(INLINE DIFF TRUNCATED) 두 Finder가 changed_files 전체를 실제로 검토했는지 evidence로 대조하고, 누락된 파일이나 교차 경계(클라이언트↔서버 수명주기, 삭제된 가드/본문 읽기 순서, 중복 검증/캐시 정책, 필수 OpenSpec)가 보이면 직접 diff_path/파일을 확인해 반영하라. 읽기 전용 샌드박스 제약(임시 디렉터리 생성 불가, EPERM, 파일 쓰기 불가, 소켓 바인딩 불가 등)이나 선택적 외부 환경·도구 부재로 테스트를 직접 실행하지 못한 경우 및 외부 GUI/브라우저 검증 같은 범위 밖 검사는 반드시 unverified_items에만 기록하고 절대 verdict='unverified'를 반환하지 말 것(테스트 실행 검증은 code-tester와 GATING이 담당함). verdict='unverified'는 대상 diff나 소스 파일 자체를 읽거나 검사할 수 없어 코드 리뷰를 수행하지 못한 경우에만 사용하라. findings에는 BLOCKER:/SHOULD_FIX:/NIT: 접두사와 file:line 근거를 적을 것. SHOULD_FIX는 구체적인 정확성·회귀·보안·교차경계 불일치·정책 중복·문서화된 계약 결함을 근거로 해야 하며, 요청하지 않은 기능을 요구하거나 기존 fallback 계약을 뒤집는 요구를 결함으로 삼지 말 것. 파일은 수정하지 말 것.",
        f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_verifier_schema_hint()}",
    ])
    synth_prompt = "\n".join(synth_lines)
    st, fn, res = _run_fresh_verifier_cli(config, run, f"verify:{role}:synth", cand, synth_prompt, synth_att, now_fn)
    attempt_records.append(_make_attempt_record(f"verify:{role}:synth", synth_att, cand, st, fn, res))

    if res.status in ("quota_429", "auth_error"):
        _record_quota_or_auth(config, run_id, ctx, cand, res, fn)
        return attempt_records, "retry", None

    results = dict(ctx.get("verification_results") or {})
    if res.status != "ok":
        err = res.error_detail or res.status
        report_path.write_text(
            f"review_status=incomplete\ntask_id={run['task_id']}\nrevision={run['base_sha']}..{run['current_sha']}\n"
            f"finder1=completed\nfinder2=completed\nsynthesizer=failed ({err})\n",
            encoding="utf-8",
        )
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [f"review_status=incomplete: synthesizer failed ({err})"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:synth"],
            "next_action": "inspect synthesizer logs",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    synth_out = dict(res.structured_output)
    findings_md = "\n".join(f"- {item}" for item in synth_out.get("findings", [])) or "- (none)"
    report_path.write_text(
        f"review_status=complete\n"
        f"task_id={run['task_id']}\n"
        f"revision={run['base_sha']}..{run['current_sha']}\n"
        f"review_revision={review_rev_str}\n"
        f"diff_chars={diff_bundle['total_chars']}\n"
        f"changed_files_count={len(changed_files)}\n"
        f"finder1=completed\n"
        f"finder2=completed\n"
        f"verdict={synth_out['verdict']}\n\n"
        f"## Findings\n{findings_md}\n",
        encoding="utf-8",
    )
    ev = list(synth_out.get("evidence") or [])
    if str(report_path) not in ev:
        ev.append(str(report_path))
    synth_out["evidence"] = ev
    synth_out["role"] = role
    synth_out["review_base_sha"] = effective_base_sha
    synth_out["changed_files_count"] = len(changed_files)
    results[role] = synth_out
    ctx["verification_results"] = results
    return attempt_records, "done", None


def _resolve_repo_relative_file(repo: Path, rel: str) -> Path | None:
    p = PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        return None
    full = (repo / p)
    if not full.is_file():
        return None
    try:
        resolved = full.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(repo.resolve()):
        return None
    return resolved


def _discover_egm_context(repo: Path, target_paths: list[Path], explicit_ctx: list[str], task_read_paths: list[str]) -> list[Path]:
    seen: dict[str, Path] = {}
    target_set = {p.resolve() for p in target_paths}
    repo_resolved = repo.resolve()

    for rel in [*explicit_ctx, *task_read_paths]:
        resolved = _resolve_repo_relative_file(repo, rel)
        if resolved and resolved not in target_set:
            seen[str(resolved)] = resolved

    for tpath in target_paths:
        text = tpath.read_text(encoding="utf-8", errors="replace")
        for match in MD_LINK_RE.findall(text):
            link = match.strip().split()[0]
            if not link or link.startswith("#") or "://" in link or link.startswith("mailto:"):
                continue
            link_no_frag = link.split("#", 1)[0]
            if not link_no_frag:
                continue
            candidate = tpath.parent / link_no_frag
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if resolved.is_file() and resolved.is_relative_to(repo_resolved) and resolved not in target_set:
                seen[str(resolved)] = resolved
    return [seen[k] for k in sorted(seen)]


def _run_egm_docs(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    run_id = run["run_id"]
    role = spec["role"]
    repo = Path(run["repo_root"])
    run_dir = config.state_dir / "runs" / run_id
    egm_report_dir = run_dir / "reports" / "egm"
    egm_report_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    comp_report_path = egm_report_dir / "comprehension_report.md"
    final_report_path = egm_report_dir / "goldfish_review_report.md"

    egm_root = Path(config.egm_plugin_root)
    if not (egm_root / "agents").is_dir() or not (egm_root / "resources" / "document_standards").is_dir():
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": ["EGM plugin directory missing"],
            "checked_sha": run["current_sha"],
            "evidence": [],
            "unverified_items": ["egm_plugin_missing"],
            "next_action": "verify OMB_EGM_PLUGIN_ROOT",
        }
        ctx["verification_results"] = results
        return [], "done", None

    target_paths: list[Path] = []
    for rel in spec["target_files"]:
        resolved = _resolve_repo_relative_file(repo, rel)
        if resolved is None:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "unverified",
                "findings": [f"invalid or missing EGM target file: {rel}"],
                "checked_sha": run["current_sha"],
                "evidence": [],
                "unverified_items": [f"egm_target_missing:{rel}"],
                "next_action": "fix target_files path",
            }
            ctx["verification_results"] = results
            return [], "done", None
        target_paths.append(resolved)

    lenses = spec.get("lenses") or EGM_PRESETS[spec.get("preset", "light")]
    goldfish_ctx_paths = _discover_egm_context(
        repo,
        target_paths,
        spec.get("goldfish_context", []),
        ctx["task_snapshot"].get("read_paths", []),
    )

    substeps = dict(ctx.get("verifier_substeps") or {})
    sub = dict(substeps.get(role) or {"lenses": {}, "lens_retries": {}, "not_run": []})
    lenses_done = dict(sub.get("lenses") or {})
    lens_retries = dict(sub.get("lens_retries") or {})
    not_run = list(sub.get("not_run") or [])

    uncompleted = [l for l in lenses if l not in lenses_done and l not in not_run]
    attempt_records: list[store.AttemptRecord] = []

    if uncompleted:
        cand = pick_candidate_fn(ctx, spec)
        if cand is None:
            return attempt_records, "no_candidate", None

        jobs = []
        target_list_str = "\n".join(f"- {p}" for p in target_paths)
        ctx_list_str = "\n".join(f"- {p}" for p in goldfish_ctx_paths) or "- (none)"

        for lens in uncompleted:
            persona_rel, std_rel = EGM_LENS_MAP[lens]
            persona_text = (egm_root / persona_rel).read_text(encoding="utf-8", errors="replace")
            if lens == "comprehension":
                # Strict isolation: NO document standard, NO goldfish_context, NO task.goal!
                prompt = "\n\n".join([
                    f"Mode: REVIEW\nTargetFiles (checked_sha={run['current_sha']}):\n{target_list_str}",
                    persona_text,
                    "IMPORTANT: Do NOT assume unstated context or read unrelated files. "
                    "Put your full Paraphrase ('What this proposes' and 'How the existing system works, per this document') "
                    "into evidence[0]. Report any Blocker/Major/Nit findings in findings[]. Set verdict='fail' if any Blocker or Major exists, else 'pass'.",
                    f"Output ONLY a raw JSON object matching: {_verifier_schema_hint()}",
                ])
            else:
                std_text = (egm_root / std_rel).read_text(encoding="utf-8", errors="replace") if std_rel else "(No extra standard)"
                prompt = "\n\n".join([
                    f"Mode: REVIEW\nTargetFiles (checked_sha={run['current_sha']}):\n{target_list_str}\nGoldfishContext (bounded in-repo reading list):\n{ctx_list_str}",
                    persona_text,
                    f"Target Standard:\n{std_text}",
                    "IMPORTANT: Strict read-only. Do NOT modify any file. Prefix each finding with [Blocker], [Major], or [Nit] and include exact file/line references. Set verdict='fail' if any Blocker or Major exists, else 'pass'.",
                    f"Output ONLY a raw JSON object matching: {_verifier_schema_hint()}",
                ])
            att = next_attempt_fn(conn, run_id, f"verify:{role}:egm:{lens}")
            jobs.append((lens, att, prompt))

        max_workers = max(1, min(config.max_parallel_verifiers, len(jobs)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                (lens, att, pool.submit(_run_fresh_verifier_cli, config, run, f"verify:{role}:egm:{lens}", cand, pr, att, now_fn))
                for lens, att, pr in jobs
            ]
            raw_outcomes = [(lens, att, fut.result()) for lens, att, fut in futs]

        needs_retry = False
        for lens, att, (st, fn, res) in raw_outcomes:
            attempt_records.append(_make_attempt_record(f"verify:{role}:egm:{lens}", att, cand, st, fn, res))
            if res.status == "ok":
                lenses_done[lens] = res.structured_output
                if lens == "comprehension":
                    para = "\n".join(res.structured_output.get("evidence") or [])
                    finds = "\n".join(f"- {x}" for x in res.structured_output.get("findings") or []) or "- (none)"
                    comp_report_path.write_text(
                        f"# Comprehension Report\n\n**Target SHA:** `{run['current_sha']}`\n\n## Paraphrase & Evidence\n{para}\n\n## Findings\n{finds}\n",
                        encoding="utf-8",
                    )
            elif res.status in ("quota_429", "auth_error"):
                _record_quota_or_auth(config, run_id, ctx, cand, res, fn)
                needs_retry = True
            else:
                retries_used = int(lens_retries.get(lens, 0))
                if retries_used < 1:
                    lens_retries[lens] = retries_used + 1
                    needs_retry = True
                else:
                    if lens not in not_run:
                        not_run.append(lens)

        sub["lenses"] = lenses_done
        sub["lens_retries"] = lens_retries
        sub["not_run"] = not_run
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps

        if needs_retry:
            return attempt_records, "retry", None

    # All lenses either completed or marked not_run
    status_rows = "\n".join(
        f"| `{l}` | {'not run' if l in not_run else 'completed'} |"
        for l in lenses
    )

    if not_run:
        raw_findings = [f"[{l}] {f}" for l in lenses if l in lenses_done for f in lenses_done[l].get("findings", [])]
        findings_md = "\n".join(f"- {x}" for x in raw_findings) or "- (none)"
        final_report_path.write_text(
            f"# Goldfish Review Report\n\n**Target:** `{', '.join(spec['target_files'])}` (`{run['current_sha']}`)\n\n"
            f"## Reviewer Status\n\n| Reviewer | Status |\n| --- | --- |\n{status_rows}\n\n"
            f"## Prioritized Findings\n{findings_md}\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": raw_findings or ["one or more EGM lenses marked not run"],
            "checked_sha": run["current_sha"],
            "evidence": [str(final_report_path), *([str(comp_report_path)] if comp_report_path.is_file() else [])],
            "unverified_items": [f"egm:{l}:not_run" for l in not_run],
            "next_action": "re-run failed EGM lenses",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    # Synthesize all completed lenses
    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return attempt_records, "no_candidate", None

    synth_persona = (egm_root / "agents" / "synthesizer.md").read_text(encoding="utf-8", errors="replace")
    synth_att = next_attempt_fn(conn, run_id, f"verify:{role}:egm:synth")
    synth_prompt = "\n\n".join([
        f"Mode: REVIEW\nTargetFiles: {', '.join(spec['target_files'])} (checked_sha={run['current_sha']})",
        synth_persona,
        f"Completed Goldfish Lens Outputs:\n{json.dumps(lenses_done, ensure_ascii=False)}",
        "Deduplicate findings across lenses, preserve [Blocker]/[Major]/[Nit] severity tags, and do NOT modify any file. "
        "Set verdict='fail' if any Blocker or Major finding remains; set verdict='pass' if only Nit or 0 findings remain.",
        f"Output ONLY a raw JSON object matching: {_verifier_schema_hint()}",
    ])
    st, fn, res = _run_fresh_verifier_cli(config, run, f"verify:{role}:egm:synth", cand, synth_prompt, synth_att, now_fn)
    attempt_records.append(_make_attempt_record(f"verify:{role}:egm:synth", synth_att, cand, st, fn, res))

    if res.status in ("quota_429", "auth_error"):
        _record_quota_or_auth(config, run_id, ctx, cand, res, fn)
        return attempt_records, "retry", None

    results = dict(ctx.get("verification_results") or {})
    if res.status != "ok":
        err = res.error_detail or res.status
        final_report_path.write_text(
            f"# Goldfish Review Report\n\n**Target:** `{', '.join(spec['target_files'])}` (`{run['current_sha']}`)\n\n"
            f"## Reviewer Status\n\n| Reviewer | Status |\n| --- | --- |\n{status_rows}\n\nSynthesizer failed: {err}\n",
            encoding="utf-8",
        )
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [f"EGM synthesizer failed ({err})"],
            "checked_sha": run["current_sha"],
            "evidence": [str(final_report_path)],
            "unverified_items": [f"{role}:synth"],
            "next_action": "inspect EGM synthesizer logs",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    synth_out = dict(res.structured_output)
    findings_md = "\n".join(f"- {item}" for item in synth_out.get("findings", [])) or "- (none)"
    final_report_path.write_text(
        f"# Goldfish Review Report\n\n**Target:** `{', '.join(spec['target_files'])}` (`{run['current_sha']}`)\n\n"
        f"## Reviewer Status\n\n| Reviewer | Status |\n| --- | --- |\n{status_rows}\n\n"
        f"## Prioritized Findings (Blockers -> Major -> Nits)\n\n{findings_md}\n",
        encoding="utf-8",
    )
    ev = list(synth_out.get("evidence") or [])
    for p in (final_report_path, comp_report_path):
        if p.is_file() and str(p) not in ev:
            ev.append(str(p))
    synth_out["evidence"] = ev
    synth_out["role"] = role
    results[role] = synth_out
    ctx["verification_results"] = results
    return attempt_records, "done", None


def _run_gui_external(
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    role = spec["role"]
    ap = ctx.get("acceptance_plan_path")
    ar = ctx.get("acceptance_results_path")

    if ap and ar and Path(ap).is_file() and Path(ar).is_file():
        rev_ok = False
        try:
            ar_data = json.loads(Path(ar).read_text(encoding="utf-8"))
            rev_ok = isinstance(ar_data, dict) and ar_data.get("revision") == run["current_sha"]
        except ValueError:
            rev_ok = False
        rc_ac, ac_out, _ = integrations.acceptance_check(config, ap, ar)
        if rc_ac == 0 and rev_ok:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "pass",
                "findings": [],
                "checked_sha": run["current_sha"],
                "evidence": [str(ar)],
                "unverified_items": [],
                "next_action": None,
            }
            ctx["verification_results"] = results
            return [], "done", None

        if ctx.get("gui_results_submitted"):
            reason = "acceptance_results_revision_mismatch" if not rev_ok else "acceptance_check_failed"
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "fail",
                "findings": [reason],
                "checked_sha": run["current_sha"],
                "evidence": [str(ar)],
                "unverified_items": [role],
                "next_action": "fix failed GUI cases and re-verify on current revision",
            }
            ctx["verification_results"] = results
            return [], "done", None

    reports_dir = config.state_dir / "runs" / run["run_id"] / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    handoff_file = reports_dir / "gui-handoff.json"
    handoff_file.write_text(
        json.dumps(
            {
                "run_id": run["run_id"],
                "task_id": run["task_id"],
                "repo_root": run["repo_root"],
                "current_sha": run["current_sha"],
                "role": role,
                "resources": spec.get("resources", []),
                "acceptance_plan_path": ap,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return [], "paused_approval", "awaiting_external_gui_verification"


def _is_allowed_test_path(rel_posix: str, patterns: list[str]) -> bool:
    return repo_profile.match_posix_glob(rel_posix, patterns)


def _is_ignored_worktree_file(fname: str) -> bool:
    return (
        fname in WORKTREE_IGNORED_FILE_NAMES
        or fname.endswith(".pyc")
        or fname.startswith(".coverage.")
    )


def _snapshot_worktree_files(worktree_dir: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    root_str = str(worktree_dir)
    for dirpath, dirnames, filenames in os.walk(root_str, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in WORKTREE_IGNORED_DIR_NAMES]
        for fname in filenames:
            if _is_ignored_worktree_file(fname):
                continue
            full = Path(dirpath) / fname
            rel = full.relative_to(worktree_dir).as_posix()
            if full.is_symlink():
                snap[rel] = "symlink:" + os.readlink(full)
            elif full.is_file():
                snap[rel] = hashlib.sha256(full.read_bytes()).hexdigest()
    return snap


def _mirror_dirty_working_tree(repo_root: Path, worktree_dir: Path) -> None:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return
    repo_resolved = repo_root.resolve()
    wt_resolved = worktree_dir.resolve()
    entries = proc.stdout.split("\0")
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        if not entry or len(entry) < 4:
            idx += 1
            continue
        xy = entry[:2]
        rel = entry[3:]
        orig_rel = None
        if "R" in xy or "C" in xy:
            if idx + 1 < len(entries):
                orig_rel = entries[idx + 1]
            idx += 2
        else:
            idx += 1

        if orig_rel and "R" in xy and orig_rel != rel:
            orig_posix = PurePosixPath(orig_rel)
            if not orig_posix.is_absolute() and ".." not in orig_posix.parts:
                orig_dst = worktree_dir / orig_posix
                if orig_dst.exists() and not (repo_root / orig_posix).exists():
                    orig_dst.unlink(missing_ok=True)

        rel_posix = PurePosixPath(rel)
        if rel_posix.is_absolute() or ".." in rel_posix.parts or ".git" in rel_posix.parts:
            continue
        src = repo_root / rel_posix
        dst = worktree_dir / rel_posix
        if "D" in xy or not src.exists():
            dst.unlink(missing_ok=True)
            continue
        if src.is_symlink() or not src.is_file():
            continue
        try:
            src.resolve().relative_to(repo_resolved)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.parent.resolve().relative_to(wt_resolved)
        except ValueError:
            continue
        shutil.copy2(src, dst)


def _mirror_ignored_paths(repo_root: Path, worktree_dir: Path, ignored_paths: list[str]) -> None:
    if not ignored_paths:
        return
    repo_resolved = repo_root.resolve()
    wt_resolved = worktree_dir.resolve()
    for rel in ignored_paths:
        rel_posix = PurePosixPath(rel)
        if rel_posix.is_absolute() or ".." in rel_posix.parts or ".git" in rel_posix.parts:
            continue
        src = repo_root / rel_posix
        dst = worktree_dir / rel_posix
        if not src.exists() or src.is_symlink():
            continue
        try:
            src.resolve().relative_to(repo_resolved)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.parent.resolve().relative_to(wt_resolved)
        except ValueError:
            continue
        if src.is_file():
            shutil.copy2(src, dst)
        elif src.is_dir():
            shutil.copytree(
                src,
                dst,
                symlinks=False,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(*WORKTREE_IGNORED_COPY_PATTERNS),
            )


def _create_isolated_worktree(
    repo_root: Path,
    worktree_dir: Path,
    head_sha: str,
    *,
    copy_ignored_paths: list[str] | None = None,
) -> None:
    worktree_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if worktree_dir.exists():
        _cleanup_isolated_worktree(repo_root, worktree_dir)
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "worktree", "add", "--detach", str(worktree_dir), head_sha],
        capture_output=True,
        text=True,
        env=repo_profile.clean_git_env(),
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git_worktree_add_failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    _mirror_dirty_working_tree(repo_root, worktree_dir)
    _mirror_ignored_paths(repo_root, worktree_dir, list(copy_ignored_paths or []))


def _cleanup_isolated_worktree(repo_root: Path, worktree_dir: Path) -> None:
    git_env = repo_profile.clean_git_env()
    subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "worktree", "remove", "--force", str(worktree_dir)],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=30,
        check=False,
    )
    if worktree_dir.exists():
        shutil.rmtree(worktree_dir, ignore_errors=True)
    subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "worktree", "prune"],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=30,
        check=False,
    )


def _export_unified_test_patch(
    before_texts: dict[str, str],
    worktree_dir: Path,
    touched_test_paths: list[str],
    patch_path: Path,
) -> bool:
    chunks: list[str] = []
    for rel in touched_test_paths:
        old_text = before_texts.get(rel)
        target = worktree_dir / rel
        new_text = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
        old_lines = old_text.splitlines(keepends=True) if old_text is not None else []
        new_lines = new_text.splitlines(keepends=True) if new_text is not None else []
        fromfile = f"a/{rel}" if old_text is not None else "/dev/null"
        tofile = f"b/{rel}" if new_text is not None else "/dev/null"
        diff_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile))
        if diff_lines:
            header = [f"diff --git a/{rel} b/{rel}\n"]
            if old_text is None and new_text is not None:
                header.append("new file mode 100644\n")
            elif old_text is not None and new_text is None:
                header.append("deleted file mode 100644\n")
            body = "".join(header) + "".join(diff_lines)
            if not body.endswith("\n"):
                body += "\n\\ No newline at end of file\n"
            chunks.append(body)
    if not chunks:
        patch_path.unlink(missing_ok=True)
        return False
    patch_path.write_text("".join(chunks), encoding="utf-8")
    return True


def _run_isolated_tester_cli(
    config: RunnerConfig,
    run: dict,
    worktree_dir: Path,
    step_name: str,
    cand: dict,
    prompt: str,
    attempt: int,
    now_fn,
) -> tuple[int, int, object]:
    started_at = int(now_fn())
    log_dir = config.state_dir / "runs" / run["run_id"] / "logs"
    res = run_cli(
        CliRequest(
            run_id=run["run_id"],
            step_name=step_name,
            repo_root=str(worktree_dir),
            executor=cand["executor"],
            model=cand["model"],
            effort=cand.get("effort"),
            prompt=prompt,
            resume_session_id=None,
            output_schema_path=str(config.verifier_schema_path),
            timeout_sec=config.default_cli_timeout_sec,
            read_only=False,
            log_dir=str(log_dir),
            attempt=attempt,
            result_kind="verifier",
            quota_group=cand.get("quota_group"),
        ),
        config,
    )
    finished_at = int(now_fn())
    return started_at, finished_at, res


def _scope_unittest_discover_commands(cmd: str, touched_py_tests: list[str]) -> list[str]:
    """Narrow a full `unittest discover -s <dir>` command to touched Python test files via `-p <filename>`."""
    m = re.search(r"(?<!\S)(-m\s+unittest\s+)discover\s+-s\s+([^\s]+)(.*)$", cmd)
    if not m:
        return [cmd]
    rest = m.group(3)
    # Preserve commands that already specify an explicit pattern (-p / --pattern) or top-level (-t).
    if re.search(r"(?:^|\s)(?:-p|--pattern|-t|--top-level-directory)(?:\s|=)", rest):
        return [cmd]
    raw_dir = m.group(2).strip("'\"")
    discover_dir = PurePosixPath(raw_dir)
    matching = [
        PurePosixPath(p) for p in touched_py_tests
        if PurePosixPath(p).is_relative_to(discover_dir)
    ]
    if not matching or len(matching) > 4:
        return [cmd]
    prefix = cmd[: m.start()] + m.group(1)
    return [
        f"{prefix}discover -s {shlex.quote(p.parent.as_posix())} -p {shlex.quote(p.name)}{rest}"
        for p in matching
    ]


def _run_code_test_isolated(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    run_id = run["run_id"]
    role = spec["role"]
    task = ctx["task_snapshot"]
    repo_root = Path(run["repo_root"])
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = run_dir / "reports"
    logs_dir = run_dir / "logs"
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_path = reports_dir / "code-test-report.md"
    patch_path = reports_dir / "code-tester-tests.patch"

    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return [], "no_candidate", None

    try:
        profile = repo_profile.load_repo_profile(config, repo_root)
    except (ValueError, OSError):
        profile = None
    effective_base_sha, review_base_ref, review_base_err = _resolve_effective_review_base(run, ctx, spec, profile)
    if review_base_err or not effective_base_sha:
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [review_base_err or "invalid_review_base"],
            "checked_sha": run["current_sha"],
            "evidence": [],
            "unverified_items": [f"{role}:review_base"],
            "next_action": "specify a valid --review-base ref/SHA and re-run code-tester",
        }
        ctx["verification_results"] = results
        return [], "done", None

    diff_bundle = _capture_diff_bundle(config, run, {"use_jscpd": False}, run_dir, diff_base_sha=effective_base_sha)
    diff_path = diff_bundle["diff_path"]
    diff_excerpt = diff_bundle["inline_excerpt"]
    changed_files = diff_bundle["changed_files"]
    diff_stat = diff_bundle["diff_stat"]
    truncation_banner = diff_bundle["truncation_banner"]
    review_rev_str = f"{effective_base_sha}..{run['current_sha']}"
    configured_cmds = list(spec["test_commands"]) if spec.get("test_commands") else list(task.get("verification") or [])

    att = next_attempt_fn(conn, run_id, f"verify:{role}:isolated")
    worktree_dir = run_dir / "worktrees" / f"{role}-attempt-{att}"
    attempt_records: list[store.AttemptRecord] = []

    try:
        _create_isolated_worktree(
            repo_root,
            worktree_dir,
            run["current_sha"],
            copy_ignored_paths=spec.get("copy_ignored_paths") or [],
        )
        test_paths = resolve_effective_test_paths(spec, task, worktree_dir, extra_paths=changed_files)
        before_snap = _snapshot_worktree_files(worktree_dir)
        before_test_texts: dict[str, str] = {}
        for rel in before_snap:
            if _is_allowed_test_path(rel, test_paths):
                fp = worktree_dir / rel
                if fp.is_file():
                    before_test_texts[rel] = fp.read_text(encoding="utf-8", errors="replace")

        prompt = "\n".join([
            "역할: 독립 코드 테스터(Code Tester). 격리된 임시 git worktree 안에서 실행 중이며 워커의 추론 과정을 보지 않는 fresh-context 검증자다.",
            f"task_id={run['task_id']}, task_revision={run['base_sha']}..{run['current_sha']}, review_revision={review_rev_str}"
            + (f" (review_base={review_base_ref})" if review_base_ref else ""),
            f"원래 목표: {task['goal']}",
            f"완료 기준: {json.dumps(task['acceptance'], ensure_ascii=False)}",
            f"워커 변경 허용 파일: {json.dumps(task['write_paths'], ensure_ascii=False)}",
            f"실제 변경 파일 목록(changed_files, {len(changed_files)}개): {json.dumps(changed_files[:200], ensure_ascii=False)}",
            f"허용된 테스트 작성 경로(이 경로 밖은 절대 수정 금지): {json.dumps(test_paths, ensure_ascii=False)}",
            f"기준 검증 명령: {json.dumps(configured_cmds, ensure_ascii=False)}",
            f"diff 요약(git diff --stat):\n{diff_stat}",
            f"전체 diff 스냅샷 파일: {diff_path}",
            truncation_banner,
            f"--- DIFF EXCERPT ---\n{diff_excerpt}",
            "규칙:",
            "1. 구현 내부 조건만 맞추는 검사가 아니라 사용자 기대 결과, 경계 조건, 오류/복구 경로, 회귀 케이스를 검증하는 테스트를 작성하고 직접 실행하라. 인라인 diff가 잘린 경우 전체 diff 파일과 changed_files를 직접 확인하라.",
            "2. 비활성화된 기능·권한/Origin/크기 거부 경로가 대용량 본문을 먼저 소비하지 않고 조기 차단하는지(보안/DoS 회귀), 그리고 서버의 정상 스트림 종료(EOF/timeout) 시 클라이언트가 오류로 오인해 영구 폴백하지 않고 정상 재연결하는지(교차 경계 수명주기) 등 음성·수명주기 테스트를 반드시 포함하라.",
            "3. 새 테스트 파일이나 테스트 수정은 반드시 허용된 테스트 작성 경로 안에만 작성하라.",
            "4. 제품 소스 파일은 단 1바이트도 수정·추가·삭제하지 말 것(실행 후 SHA-256 해시 대조로 위반 시 즉시 실격).",
            "5. 실패한 테스트가 있으면 verdict='fail'과 구체적인 findings(파일·케이스·기대/실제 결과)를 보고하라. verdict='unverified'는 테스트 실행 0건, 전부 skipped(all-skipped), 또는 변경 대상 동작을 실행하지 못한 경우에만 보고하라. 대상 단위/회귀 테스트가 실제 실행되어 통과했다면, 무관한 선택적·환경 의존 테스트가 skipped이거나 GUI 검증이 범위 밖이어도 verdict='pass'로 보고하고 해당 skipped/범위 밖 항목은 unverified_items에 참고 사항으로 기록하라.",
            f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_verifier_schema_hint()}",
        ])

        st, fn, res = _run_isolated_tester_cli(
            config, run, worktree_dir, f"verify:{role}:isolated", cand, prompt, att, now_fn
        )
        attempt_records.append(_make_attempt_record(f"verify:{role}:isolated", att, cand, st, fn, res))

        if res.status in ("quota_429", "auth_error"):
            _record_quota_or_auth(config, run_id, ctx, cand, res, fn)
            return attempt_records, "retry", None

        after_snap = _snapshot_worktree_files(worktree_dir)
        changed_or_added = {p for p, h in after_snap.items() if before_snap.get(p) != h}
        deleted = {p for p in before_snap if p not in after_snap}
        all_touched = sorted(changed_or_added | deleted)
        illegal_product_changes = [p for p in all_touched if not _is_allowed_test_path(p, test_paths)]
        tester_test_changes = [p for p in all_touched if _is_allowed_test_path(p, test_paths)]

        results = dict(ctx.get("verification_results") or {})

        # Physical product-source immutability gate
        if illegal_product_changes:
            patch_path.unlink(missing_ok=True)
            report_path.write_text(
                "\n".join([
                    "# Code Test Isolated Report",
                    "",
                    "test_status=violation",
                    "product_source_immutability=VIOLATED",
                    f"task_id={run['task_id']}",
                    f"revision={run['base_sha']}..{run['current_sha']}",
                    f"illegal_product_changes={json.dumps(illegal_product_changes, ensure_ascii=False)}",
                    "",
                    "The isolated Code Tester modified files outside allowed test_paths. Results are rejected.",
                ]) + "\n",
                encoding="utf-8",
            )
            results[role] = {
                "role": role,
                "verdict": "unverified",
                "findings": [f"tester_modified_product_source: {', '.join(illegal_product_changes)}"],
                "checked_sha": run["current_sha"],
                "evidence": [str(report_path)],
                "unverified_items": [f"{role}:source_immutability"],
                "next_action": "re-run code-tester without modifying product source files",
            }
            ctx["verification_results"] = results
            return attempt_records, "done", None

        if res.status != "ok":
            patch_path.unlink(missing_ok=True)
            err = res.error_detail or res.status
            report_path.write_text(
                "\n".join([
                    "# Code Test Isolated Report",
                    "",
                    "test_status=incomplete",
                    "product_source_immutability=verified",
                    f"task_id={run['task_id']}",
                    f"revision={run['base_sha']}..{run['current_sha']}",
                    f"cli_error={err}",
                ]) + "\n",
                encoding="utf-8",
            )
            results[role] = {
                "role": role,
                "verdict": "unverified",
                "findings": [f"test_status=incomplete: code-tester CLI failed ({err})"],
                "checked_sha": run["current_sha"],
                "evidence": [str(report_path)],
                "unverified_items": [f"{role}:cli_failed"],
                "next_action": "inspect code-tester logs and re-run",
            }
            ctx["verification_results"] = results
            return attempt_records, "done", None

        patch_written = False
        if spec.get("export_test_patch", True) and tester_test_changes:
            patch_written = _export_unified_test_patch(before_test_texts, worktree_dir, tester_test_changes, patch_path)
        if not patch_written:
            patch_path.unlink(missing_ok=True)

        # Build deterministic re-execution command list
        commands_to_run = list(configured_cmds)
        touched_py_tests = [
            p for p in tester_test_changes
            if p.endswith(".py") and (PurePosixPath(p).name.startswith("test") or PurePosixPath(p).name.endswith("_test.py"))
        ]
        if (
            touched_py_tests
            and not ctx.get("review_only")
            and bool(spec.get("scope_deterministic_tests", True))
        ):
            scoped_cmds: list[str] = []
            for cmd in commands_to_run:
                scoped_cmds.extend(_scope_unittest_discover_commands(cmd, touched_py_tests))
            commands_to_run = scoped_cmds
        if touched_py_tests and not any(("unittest" in c or "pytest" in c) for c in commands_to_run):
            test_dirs = sorted({PurePosixPath(p).parent.as_posix() for p in touched_py_tests if PurePosixPath(p).parts})
            py_prefix = "PYTHONPATH=src " if (worktree_dir / "src").is_dir() else ""
            for tdir in test_dirs:
                commands_to_run.append(f"{py_prefix}{config.python_bin} -B -m unittest discover -s {shlex.quote(tdir)} -v")

        # Independently re-execute commands inside isolated worktree
        cmd_results: list[dict] = []
        det_failures: list[str] = []
        det_unverified: list[str] = []
        cmd_env = dict(os.environ)
        cmd_env["PYTHONDONTWRITEBYTECODE"] = "1"

        for idx, cmd in enumerate(commands_to_run):
            cmd_log_path = logs_dir / f"code-tester-attempt-{att}-cmd-{idx}.log"
            try:
                cproc = subprocess.run(
                    cmd,
                    shell=True,
                    cwd=str(worktree_dir),
                    env=cmd_env,
                    capture_output=True,
                    text=True,
                    timeout=config.default_gate_timeout_sec,
                    check=False,
                )
                c_code = cproc.returncode
                c_out = (cproc.stdout or "") + ("\n" + cproc.stderr if cproc.stderr else "")
                timed_out = False
            except subprocess.TimeoutExpired as exc:
                c_code = 124
                out_b = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                err_b = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                c_out = out_b + "\n" + err_b
                timed_out = True
            cmd_log_path.write_text(c_out, encoding="utf-8")

            rec: dict = {
                "command": cmd,
                "exit_code": c_code,
                "timed_out": timed_out,
                "log_path": str(cmd_log_path),
                "test_log": None,
            }
            if c_code != 0 or timed_out:
                tail_excerpt = c_out.strip()[-400:] if c_out.strip() else f"exit_code={c_code}"
                det_failures.append(f"deterministic_test_failed ({cmd}, exit={c_code}): {tail_excerpt}")
            else:
                log_fmt = integrations.detect_test_log_format(
                    cmd, strict_unittest_log=bool(ctx.get("strict_unittest_log"))
                )
                if log_fmt:
                    rc_tl, tl_out, _ = integrations.test_log(config, str(cmd_log_path), c_code, fmt=log_fmt)
                    rec["test_log"] = tl_out
                    tl_test_status = (tl_out.get("result") or {}).get("test_status") if isinstance(tl_out, dict) else None
                    if rc_tl != 0 or not tl_out or tl_out.get("status") != "ok" or tl_test_status != "passed":
                        det_unverified.append(f"{role}:{log_fmt}_log_unverified:{idx}")
                        det_failures.append(f"{log_fmt}_log_unverified ({cmd}): {json.dumps(tl_out, ensure_ascii=False)}")
            cmd_results.append(rec)

        if not commands_to_run:
            det_unverified.append(f"{role}:no_test_commands")

        out = dict(res.structured_output)
        llm_verdict = out.get("verdict", "unverified")
        findings = list(out.get("findings") or [])
        unverified_items = list(out.get("unverified_items") or [])
        evidence = list(out.get("evidence") or [])
        evidence.append(str(report_path))
        if patch_written:
            evidence.append(str(patch_path))
        for rec in cmd_results:
            evidence.append(rec["log_path"])

        if det_failures and not det_unverified:
            final_verdict = "fail"
            findings.extend(det_failures)
        elif det_unverified:
            # If a command actually exited non-zero alongside unverified, prefer fail; otherwise unverified
            any_nonzero = any(r["exit_code"] != 0 or r["timed_out"] for r in cmd_results)
            final_verdict = "fail" if any_nonzero else "unverified"
            findings.extend(det_failures)
            unverified_items.extend(det_unverified)
        else:
            final_verdict = llm_verdict

        report_lines = [
            "# Code Test Isolated Report",
            "",
            "test_status=complete",
            "product_source_immutability=verified",
            f"task_id={run['task_id']}",
            f"revision={run['base_sha']}..{run['current_sha']}",
            f"review_revision={review_rev_str}",
            f"diff_chars={diff_bundle['total_chars']}",
            f"changed_files_count={len(changed_files)}",
            f"verdict={final_verdict}",
            f"tester_test_files={json.dumps(tester_test_changes, ensure_ascii=False)}",
            f"test_patch_path={str(patch_path) if patch_written else 'none'}",
            "",
            "## Deterministic Re-execution Results",
        ]
        if not cmd_results:
            report_lines.append("- (no test commands executed)")
        for rec in cmd_results:
            tl_status = (rec["test_log"].get("result") or {}).get("test_status") if isinstance(rec["test_log"], dict) else "n/a"
            report_lines.append(
                f"- `{rec['command']}` -> exit={rec['exit_code']}, timed_out={rec['timed_out']}, test_log={tl_status}, log={rec['log_path']}"
            )
        report_lines.extend(["", "## Findings"])
        report_lines.extend([f"- {f}" for f in findings] or ["- (none)"])
        if unverified_items:
            report_lines.extend(["", "## Unverified Items"])
            report_lines.extend([f"- {u}" for u in unverified_items])
        report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")

        results[role] = {
            "role": role,
            "verdict": final_verdict,
            "findings": findings,
            "checked_sha": out.get("checked_sha") or run["current_sha"],
            "evidence": evidence,
            "unverified_items": unverified_items,
            "next_action": out.get("next_action") or ("fix failing tests and re-run" if final_verdict != "pass" else None),
            "review_base_sha": effective_base_sha,
            "changed_files_count": len(changed_files),
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None
    finally:
        _cleanup_isolated_worktree(repo_root, worktree_dir)


def _safe_gui_token(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-")
    return cleaned[:48] or "gui"


def _resolve_gui_plan_source(repo_root: Path, ctx: dict, spec: dict, gui_cfg: dict) -> Path | None:
    raw = ctx.get("acceptance_plan_path") or spec.get("acceptance_plan_path") or gui_cfg.get("acceptance_plan_path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = Path(raw.strip())
    if p.is_absolute():
        return p.resolve()
    rp = PurePosixPath(raw.strip())
    if ".." in rp.parts:
        return None
    return (repo_root / rp).resolve()


def _prepare_bound_acceptance_plan(
    config: RunnerConfig,
    *,
    plan_src: Path,
    run: dict,
    default_owner: str,
    artifact_id: str | None,
    reports_dir: Path,
) -> tuple[Path | None, dict | None, dict[str, str], str | None]:
    """Load and bind an acceptance plan to `current_sha` + `artifact_id`, returning contract hashes."""
    if not plan_src.is_file():
        return None, None, {}, f"acceptance_plan_not_found:{plan_src}"
    try:
        raw_plan = json.loads(plan_src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, None, {}, f"acceptance_plan_invalid_json:{exc}"
    if not isinstance(raw_plan, dict):
        return None, None, {}, "acceptance_plan_not_object"

    bound_plan = json.loads(json.dumps(raw_plan))
    needs_rewrite = False
    cur_sha = run["current_sha"]

    if bound_plan.get("stage") == "design":
        bound_plan["stage"] = "bound"
        needs_rewrite = True
    if bound_plan.get("revision") != cur_sha:
        bound_plan["revision"] = cur_sha
        needs_rewrite = True

    effective_artifact = artifact_id or bound_plan.get("artifact_id")
    if not effective_artifact:
        if bound_plan.get("target_surface") == "files":
            effective_artifact = f"git:{cur_sha}"
        else:
            effective_artifact = "sha256:" + hashlib.sha256(f"{run['repo_root']}:{cur_sha}".encode("utf-8")).hexdigest()
    if bound_plan.get("artifact_id") != effective_artifact:
        bound_plan["artifact_id"] = effective_artifact
        needs_rewrite = True

    for case in bound_plan.get("cases") or []:
        if isinstance(case, dict) and not (isinstance(case.get("owner"), str) and case["owner"].strip()):
            case["owner"] = default_owner
            needs_rewrite = True

    if needs_rewrite:
        effective_path = reports_dir / "gui-bound-acceptance-plan.json"
        effective_path.write_text(json.dumps(bound_plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        effective_path = plan_src

    rc_ac, ac_out, ac_err = integrations.acceptance_check(config, str(effective_path))
    if rc_ac != 0 or not isinstance(ac_out, dict) or ac_out.get("status") != "ok":
        return effective_path, bound_plan, {}, f"acceptance_plan_check_failed:{(ac_out or {}).get('result') or ac_err[:300]}"
    contracts = (ac_out.get("result") or {}).get("case_contract_sha256") or {}
    if not isinstance(contracts, dict):
        contracts = {}
    return effective_path, bound_plan, {str(k): str(v) for k, v in contracts.items()}, None


def _verify_gui_evidence_files(cases: list[dict], artifacts_dir: Path) -> list[str]:
    """Ensure local screenshot/artifact references cited by passed cases actually exist and are non-empty."""
    errors: list[str] = []
    image_exts = (".png", ".jpg", ".jpeg", ".webp")
    for row in cases:
        if not isinstance(row, dict) or row.get("status") != "passed":
            continue
        cid = str(row.get("id") or "unknown")
        ev_list = row.get("evidence") or []
        if not isinstance(ev_list, list):
            continue
        for ref in ev_list:
            if not isinstance(ref, str) or not ref.strip():
                continue
            ref_s = ref.strip()
            low = ref_s.lower()
            is_abs = ref_s.startswith("/")
            is_img = low.endswith(image_exts)
            if not (is_abs or is_img):
                continue
            candidate = Path(ref_s) if is_abs else (artifacts_dir / ref_s)
            if not candidate.is_file():
                errors.append(f"missing_gui_evidence_file:{cid}:{ref_s}")
            else:
                try:
                    if candidate.stat().st_size <= 0:
                        errors.append(f"empty_gui_evidence_file:{cid}:{ref_s}")
                except OSError:
                    errors.append(f"unreadable_gui_evidence_file:{cid}:{ref_s}")
    return errors


def _merge_acceptance_results(
    bound_plan: dict,
    passed_background_cases: dict[str, dict],
    tier_results: dict | None,
    *,
    current_sha: str,
    artifact_id: str,
) -> dict:
    """Merge already-passed background cases with newly executed live cases into a unified results payload."""
    merged_by_id: dict[str, dict] = {}
    for cid, row in (passed_background_cases or {}).items():
        if isinstance(row, dict):
            merged_by_id[str(cid)] = dict(row)
    if isinstance(tier_results, dict):
        for row in tier_results.get("cases") or []:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                merged_by_id[row["id"]] = dict(row)

    ordered: list[dict] = []
    seen: set[str] = set()
    for pcase in bound_plan.get("cases") or []:
        if isinstance(pcase, dict) and isinstance(pcase.get("id"), str):
            cid = pcase["id"]
            if cid in merged_by_id:
                ordered.append(merged_by_id[cid])
                seen.add(cid)
    for cid, row in merged_by_id.items():
        if cid not in seen:
            ordered.append(row)

    return {
        "schema_version": bound_plan.get("schema_version", 1),
        "project_id": bound_plan.get("project_id"),
        "plan_id": bound_plan.get("plan_id"),
        "task_id": bound_plan.get("task_id"),
        "revision": current_sha,
        "artifact_id": artifact_id,
        "cases": ordered,
    }


def _build_gui_verifier_prompt(
    *,
    task: dict,
    run: dict,
    role: str,
    mode: str,
    backend_instructions: str,
    changed_files: list[str],
    artifacts_dir: Path,
    results_output_path: Path,
    bound_plan_path: Path | None,
    bound_plan: dict | None,
    contracts: dict[str, str],
    artifact_id: str | None,
    launch_cmd: str | None,
    target_case_ids: list[str] | None,
    already_passed_case_ids: list[str],
) -> str:
    lines = [
        f"You are the independent GUI Verifier (`{role}`, mode=`{mode}`) running inside `omb-runner`.",
        "",
        "## Strict Rules",
        "1. NEVER modify, create, or delete any file inside the git repository. Repo immutability is verified via SHA-256 snapshot.",
        "2. Do NOT fabricate passes from reading source code. Actually launch/observe/interact with the target UI using the configured GUI CLI on PATH.",
        "3. Capture screenshots into the designated artifacts directory and inspect them before claiming any UI/visual case passes.",
        "4. Report failed/blocked/unverified cases honestly with concrete observations and evidence paths.",
        "",
        "## Target Task & Revision",
        f"- Task ID: {task.get('task_id')}",
        f"- Title: {task.get('title')}",
        f"- Goal: {task.get('goal')}",
        f"- Revision SHA: {run['current_sha']}",
        f"- Artifact ID: {artifact_id or '(not specified)'}",
        f"- Changed files ({len(changed_files)}): {', '.join(changed_files[:30]) or '(working tree snapshot)'}",
        "- Acceptance criteria:",
    ]
    for item in task.get("acceptance") or []:
        lines.append(f"  - {item}")
    if launch_cmd:
        lines.extend(["", "## Isolated Launch Command", f"- `{launch_cmd}`"])

    lines.extend(["", "## Tool & Policy Constraints", backend_instructions])

    if bound_plan_path and bound_plan:
        lines.extend([
            "",
            "## Bound Acceptance Plan",
            f"- Bound plan JSON path: `{bound_plan_path}`",
            f"- Write your acceptance results JSON to: `{results_output_path}`",
            f"- Required top-level fields: schema_version={bound_plan.get('schema_version', 1)}, project_id={bound_plan.get('project_id')!r}, plan_id={bound_plan.get('plan_id')!r}, task_id={bound_plan.get('task_id')!r}, revision={run['current_sha']!r}, artifact_id={bound_plan.get('artifact_id')!r}",
        ])
        if already_passed_case_ids:
            lines.append(f"- Cases already PASSED in `gui-background` (do NOT re-run unless needed): {', '.join(already_passed_case_ids)}")
        if target_case_ids is not None:
            lines.append(f"- Cases YOU MUST verify in this `{mode}` pass: {', '.join(target_case_ids)}")
        lines.append("- Exact `contract_sha256` per case (copy verbatim into each `passed` case row):")
        for pcase in bound_plan.get("cases") or []:
            if not isinstance(pcase, dict):
                continue
            cid = str(pcase.get("id") or "")
            if target_case_ids is not None and cid not in target_case_ids:
                continue
            lines.append(
                f"  - `{cid}` (owner={pcase.get('owner')!r}, mode={pcase.get('mode')!r}, required={pcase.get('required', True)}, contract_sha256={contracts.get(cid, '')!r})"
            )
            lines.append(f"    steps: {json.dumps(pcase.get('steps') or [], ensure_ascii=False)}")
            lines.append(f"    expected: {json.dumps(pcase.get('expected') or [], ensure_ascii=False)}")
        lines.extend([
            "- Every `passed` case row MUST include: `id`, `owner`, `mode`, `revision`, `artifact_id`, `status: \"passed\"`, `assignment_ref`, `result_ref`, `observed_at` (ISO-8601 with timezone), `observed`, `evidence` (non-empty list of screenshot/log paths inside `" + str(artifacts_dir) + "`), `contract_sha256`.",
            "- Every non-passed case row (`failed`, `blocked`, `unverified`, `not_run`) MUST include `blocker: {\"reason\": \"...\", \"owner\": \"...\", \"next_action\": \"...\"}`.",
        ])
    else:
        lines.extend([
            "",
            "## Ad-hoc GUI Verification Output",
            f"- Save screenshots and logs inside `{artifacts_dir}`.",
            f"- Return your findings, observed evidence paths, and verdict in the structured verifier JSON.",
        ])

    lines.extend([
        "",
        "## Required Final Output",
        "Return ONLY one valid JSON object matching this exact schema:",
        _verifier_schema_hint(),
    ])
    return "\n".join(lines)


def _run_gui_verify(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    run_id = run["run_id"]
    role = spec["role"]
    strategy = spec["strategy"]
    mode = "background" if strategy == "gui-background" else "live"
    safe_role = _safe_gui_token(role)
    task = ctx["task_snapshot"]
    repo_root = Path(run["repo_root"])
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = run_dir / "reports"
    logs_dir = run_dir / "logs"
    artifacts_dir = reports_dir / "gui-artifacts" / safe_role
    for d in (reports_dir, logs_dir, artifacts_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)

    report_path = reports_dir / f"gui-{safe_role}-report.md"
    tier_results_path = reports_dir / f"gui-{safe_role}-acceptance-results.json"
    unified_results_path = reports_dir / "acceptance-results.json"

    try:
        profile = repo_profile.load_repo_profile(config, repo_root)
    except (ValueError, OSError):
        profile = None
    gui_cfg = (profile or {}).get("gui_test") if isinstance((profile or {}).get("gui_test"), dict) else {}

    # Tier 2 auto-skip: if Tier 1 (`gui-background`) already found a product failure, skip live screen interruption so FIX_LOOP/GATING runs immediately.
    if mode == "live" and ctx.get("gui_background_failed"):
        report_path.write_text(
            "\n".join([
                "# GUI Live Verification Report",
                "",
                "gui_status=skipped_background_failed",
                f"task_id={run['task_id']}",
                f"revision={run['current_sha']}",
                "verdict=unverified",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": ["gui_live_skipped_due_to_gui_background_failure"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:skipped_background_failed"],
            "next_action": "fix failed gui-background cases before running gui-live",
        }
        ctx["verification_results"] = results
        return [], "done", None

    # Tier 2 auto-skip: if Tier 1 (`gui-background`) already passed every required case, skip live screen interruption.
    if mode == "live" and spec.get("only_unresolved", True) and ctx.get("gui_background_completed"):
        deferred = list(ctx.get("gui_deferred_cases") or [])
        if not deferred:
            bg_res = ctx.get("gui_background_results_path")
            report_path.write_text(
                "\n".join([
                    "# GUI Live Verification Report",
                    "",
                    "gui_status=skipped_all_passed_in_background",
                    f"task_id={run['task_id']}",
                    f"revision={run['current_sha']}",
                    "verdict=pass",
                    f"background_results={bg_res or 'none'}",
                ])
                + "\n",
                encoding="utf-8",
            )
            results = dict(ctx.get("verification_results") or {})
            ev = [str(report_path)]
            if bg_res:
                ev.append(str(bg_res))
            results[role] = {
                "role": role,
                "verdict": "pass",
                "findings": [],
                "checked_sha": run["current_sha"],
                "evidence": ev,
                "unverified_items": [],
                "next_action": None,
            }
            ctx["verification_results"] = results
            return [], "done", None

    requested_backend = spec.get("backend") or gui_cfg.get("backend") or ("auto" if mode == "background" else "agent-desktop")
    plan_src = _resolve_gui_plan_source(repo_root, ctx, spec, gui_cfg)

    # Explicit operator approval gate before acquiring live foreground OS focus.
    if mode == "live" and not ctx.get("live_gui_authorized"):
        handoff_file = reports_dir / "gui-live-handoff.json"
        handoff_file.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "task_id": run["task_id"],
                    "repo_root": run["repo_root"],
                    "current_sha": run["current_sha"],
                    "role": role,
                    "backend": requested_backend,
                    "resources": spec.get("resources", []),
                    "acceptance_plan_path": str(plan_src) if plan_src else None,
                    "deferred_cases": list(ctx.get("gui_deferred_cases") or []),
                    "passed_background_cases": sorted((ctx.get("gui_passed_cases") or {}).keys()),
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        return [], "paused_approval", "awaiting_live_gui_authorization"

    backend, readiness, fallback_note = gui_backends.resolve_gui_backend(
        config,
        requested_backend=requested_backend,
        mode=mode,
    )
    if backend is None:
        report_path.write_text(
            "\n".join([
                f"# GUI Verification Report ({mode})",
                "",
                "gui_status=backend_not_ready",
                f"requested_backend={requested_backend}",
                f"reason={readiness.reason}",
                f"next_step={readiness.next_step or 'none'}",
                f"details={json.dumps(readiness.details, ensure_ascii=False)}",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [f"gui_backend_not_ready:{readiness.reason}"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:backend_readiness"],
            "next_action": readiness.next_step or "install/grant permissions for the requested GUI backend",
        }
        ctx["verification_results"] = results
        return [], "done", None

    # Optional build step (skipped if already built on this exact revision)
    build_cmd = spec.get("build_cmd") or gui_cfg.get("build_cmd")
    build_log_path: Path | None = None
    if build_cmd and ctx.get("gui_built_sha") != run["current_sha"]:
        build_log_path = logs_dir / f"gui-{safe_role}-build.log"
        b_code, b_timeout = integrations.run_verification_command(
            build_cmd,
            repo_root=str(repo_root),
            log_path=build_log_path,
            timeout_sec=config.default_gui_timeout_sec,
        )
        if b_code != 0 or b_timeout:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "fail",
                "findings": [f"gui_build_failed (exit={b_code}, timed_out={b_timeout}): {build_cmd}"],
                "checked_sha": run["current_sha"],
                "evidence": [str(build_log_path)],
                "unverified_items": [f"{role}:build"],
                "next_action": "fix GUI build command failure and re-run",
            }
            ctx["verification_results"] = results
            return [], "done", None
        ctx["gui_built_sha"] = run["current_sha"]

    # Optional artifact hashing
    artifact_rel = spec.get("artifact_path") or gui_cfg.get("artifact_path")
    artifact_id: str | None = None
    if artifact_rel:
        try:
            art_target = Path(artifact_rel) if Path(artifact_rel).is_absolute() else (repo_root / artifact_rel)
            artifact_id = gui_backends.compute_artifact_id(art_target)
        except (OSError, ValueError) as exc:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "blocked",
                "findings": [f"gui_artifact_hash_failed:{exc}"],
                "checked_sha": run["current_sha"],
                "evidence": [],
                "unverified_items": [f"{role}:artifact"],
                "next_action": "ensure gui artifact_path exists after build",
            }
            ctx["verification_results"] = results
            return [], "done", None

    bound_plan_path: Path | None = None
    bound_plan: dict | None = None
    contracts: dict[str, str] = {}
    cached_bound = ctx.get("gui_bound_acceptance_plan_path")
    if (
        isinstance(cached_bound, str)
        and cached_bound
        and ctx.get("gui_bound_plan_sha") == run["current_sha"]
        and Path(cached_bound).is_file()
    ):
        plan_src = Path(cached_bound)
    if plan_src is not None:
        bound_plan_path, bound_plan, contracts, plan_err = _prepare_bound_acceptance_plan(
            config,
            plan_src=plan_src,
            run=run,
            default_owner="omb-runner-gui",
            artifact_id=artifact_id,
            reports_dir=reports_dir,
        )
        if plan_err:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "blocked",
                "findings": [plan_err],
                "checked_sha": run["current_sha"],
                "evidence": [str(bound_plan_path)] if bound_plan_path else [],
                "unverified_items": [f"{role}:acceptance_plan"],
                "next_action": "fix acceptance-plan.json schema/binding and re-run",
            }
            ctx["verification_results"] = results
            return [], "done", None
        if bound_plan_path:
            ctx["gui_bound_acceptance_plan_path"] = str(bound_plan_path)
            ctx["gui_bound_plan_sha"] = run["current_sha"]
        if bound_plan and not artifact_id:
            artifact_id = bound_plan.get("artifact_id")

    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return [], "no_candidate", None

    step_name = f"verify:{role}"
    attempt = next_attempt_fn(conn, run_id, step_name)
    session = backend.prepare_session(
        config,
        run_id=run_id,
        role=role,
        attempt=attempt,
        mode=mode,
        run_dir=run_dir,
        artifacts_dir=artifacts_dir,
    )

    isolated_env_cfg = gui_cfg.get("isolated_env") if isinstance(gui_cfg.get("isolated_env"), dict) else {}
    env_pairs: list[tuple[str, str]] = list(session.env_overrides)
    for k, v in isolated_env_cfg.items():
        env_pairs.append((str(k), str(v)))

    already_passed_map: dict[str, dict] = dict(ctx.get("gui_passed_cases") or {}) if mode == "live" else {}
    target_case_ids: list[str] | None = None
    if bound_plan:
        all_case_ids = [str(c["id"]) for c in (bound_plan.get("cases") or []) if isinstance(c, dict) and isinstance(c.get("id"), str)]
        if mode == "live" and spec.get("only_unresolved", True) and already_passed_map:
            deferred = [cid for cid in (ctx.get("gui_deferred_cases") or []) if cid in all_case_ids]
            remaining = [cid for cid in all_case_ids if cid not in already_passed_map]
            target_case_ids = list(dict.fromkeys([*deferred, *remaining]))
        else:
            target_case_ids = all_case_ids

    diff_bundle = _capture_diff_bundle(config, run, {"use_jscpd": False}, run_dir)
    changed_files = diff_bundle["changed_files"]
    launch_cmd = spec.get("launch_cmd") or gui_cfg.get("launch_cmd")

    prompt = _build_gui_verifier_prompt(
        task=task,
        run=run,
        role=role,
        mode=mode,
        backend_instructions=backend.build_tool_instructions(session, artifacts_dir=artifacts_dir),
        changed_files=changed_files,
        artifacts_dir=artifacts_dir,
        results_output_path=tier_results_path,
        bound_plan_path=bound_plan_path,
        bound_plan=bound_plan,
        contracts=contracts,
        artifact_id=artifact_id,
        launch_cmd=launch_cmd,
        target_case_ids=target_case_ids,
        already_passed_case_ids=sorted(already_passed_map.keys()),
    )

    before_snap = _snapshot_worktree_files(repo_root)
    frontmost_before = gui_backends.probe_frontmost_app()

    started_at = int(now_fn())
    res = run_cli(
        CliRequest(
            run_id=run_id,
            step_name=step_name,
            repo_root=str(repo_root),
            executor=cand["executor"],
            model=cand["model"],
            effort=cand.get("effort"),
            prompt=prompt,
            resume_session_id=None,
            output_schema_path=str(config.verifier_schema_path),
            timeout_sec=config.default_gui_timeout_sec,
            read_only=False,
            log_dir=str(logs_dir),
            attempt=attempt,
            result_kind="verifier",
            quota_group=cand.get("quota_group"),
            env_overrides=tuple(env_pairs),
        ),
        config,
    )
    finished_at = int(now_fn())
    frontmost_after = gui_backends.probe_frontmost_app()
    after_snap = _snapshot_worktree_files(repo_root)
    attempt_records = [_make_attempt_record(step_name, attempt, cand, started_at, finished_at, res)]

    if res.status in ("quota_429", "auth_error"):
        _record_quota_or_auth(config, run_id, ctx, cand, res, finished_at)
        return attempt_records, "retry", None
    if res.status == "transient_error":
        transient_retries = dict(ctx.get("verifier_transient_retries", {}))
        key = f"{role}:{cand['id']}"
        prev_retries = int(transient_retries.get(key, 0))
        if prev_retries < 1:
            transient_retries[key] = prev_retries + 1
            ctx["verifier_transient_retries"] = transient_retries
        else:
            disabled = list(ctx.get("disabled_profiles", []))
            if cand["id"] not in disabled:
                disabled.append(cand["id"])
            ctx["disabled_profiles"] = disabled
        return attempt_records, "retry", None

    if res.status != "ok" or not isinstance(res.structured_output, dict):
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [res.error_detail or res.status],
            "checked_sha": run["current_sha"],
            "evidence": [p for p in (res.stdout_log_path, res.stderr_log_path, str(session.audit_log_path)) if p],
            "unverified_items": [role],
            "next_action": "inspect GUI verifier CLI logs",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    out = dict(res.structured_output)
    findings = list(out.get("findings") or [])
    unverified_items = list(out.get("unverified_items") or [])
    evidence = list(out.get("evidence") or [])
    llm_verdict = out.get("verdict", "unverified")

    # Hard Gate 1: Repo immutability check
    modified_repo_paths: list[str] = []
    for rel in sorted(set(before_snap.keys()) | set(after_snap.keys())):
        if before_snap.get(rel) != after_snap.get(rel):
            modified_repo_paths.append(rel)

    hard_unverified = False
    if modified_repo_paths:
        hard_unverified = True
        findings.append(f"gui_tester_modified_repo:{', '.join(modified_repo_paths[:20])}")
        unverified_items.append(f"{role}:repo_immutability")

    # Hard Gate 2: Backend trace audit (policy enforcement + anti-fabrication check)
    trace_audit = backend.audit_trace(session)
    if trace_audit.policy_violations:
        hard_unverified = True
        for viol in trace_audit.policy_violations:
            findings.append(f"gui_policy_violation:{viol}")
        unverified_items.append(f"{role}:policy_violation")
    if trace_audit.total_calls == 0 and llm_verdict == "pass":
        hard_unverified = True
        findings.append("gui_no_tool_calls_recorded: verifier claimed pass with zero GUI CLI calls in audit trace")
        unverified_items.append(f"{role}:no_gui_calls")

    # Hard Gate 3: Acceptance results + evidence verification + tiered deferral
    final_verdict = llm_verdict
    acceptance_check_ok: bool | None = None
    tier_data: dict | None = None
    failed_case_ids: list[str] = []
    deferred_case_ids: list[str] = []

    has_pending_gui_live = (
        mode == "background"
        and any(
            s.get("strategy") == "gui-live" and s["role"] not in (ctx.get("verification_results") or {})
            for s in (ctx.get("verification_specs") or [])
        )
    )

    if bound_plan_path and bound_plan:
        if tier_results_path.is_file():
            try:
                loaded_tier = json.loads(tier_results_path.read_text(encoding="utf-8"))
                if isinstance(loaded_tier, dict):
                    tier_data = loaded_tier
            except (OSError, ValueError) as exc:
                findings.append(f"gui_acceptance_results_invalid_json:{exc}")
                hard_unverified = True
        else:
            findings.append(f"gui_acceptance_results_missing:{tier_results_path}")
            hard_unverified = True

        if tier_data is not None:
            tier_cases = [c for c in (tier_data.get("cases") or []) if isinstance(c, dict)]
            ev_errors = _verify_gui_evidence_files(tier_cases, artifacts_dir)
            if ev_errors:
                hard_unverified = True
                findings.extend(ev_errors)
                unverified_items.append(f"{role}:missing_evidence")

            if mode == "background":
                passed_map: dict[str, dict] = {}
                reported_by_id = {str(c.get("id")): c for c in tier_cases if isinstance(c.get("id"), str)}
                for pcase in bound_plan.get("cases") or []:
                    if not isinstance(pcase, dict) or not isinstance(pcase.get("id"), str):
                        continue
                    cid = pcase["id"]
                    is_req = pcase.get("required", True) is not False
                    row = reported_by_id.get(cid)
                    if row is None:
                        if is_req:
                            deferred_case_ids.append(cid)
                        continue
                    st = row.get("status")
                    if st == "passed":
                        passed_map[cid] = row
                    elif st == "failed":
                        failed_case_ids.append(cid)
                    elif is_req:
                        deferred_case_ids.append(cid)

                ctx["gui_background_completed"] = True
                ctx["gui_background_results_path"] = str(tier_results_path)
                ctx["gui_passed_cases"] = passed_map
                ctx["gui_deferred_cases"] = deferred_case_ids

                if not deferred_case_ids and not failed_case_ids:
                    # All required cases passed in Tier 1 -> run full acceptance-check immediately.
                    unified_results_path.write_text(
                        json.dumps(tier_data, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                    rc_ac, ac_out, ac_err = integrations.acceptance_check(
                        config,
                        str(bound_plan_path),
                        str(unified_results_path),
                    )
                    rev_ok = tier_data.get("revision") == run["current_sha"]
                    acceptance_check_ok = (rc_ac == 0 and rev_ok)
                    if not acceptance_check_ok:
                        hard_unverified = True
                        findings.append(
                            f"acceptance_check_failed:{json.dumps((ac_out or {}).get('result') or ac_err[:300], ensure_ascii=False)}"
                        )
                        unverified_items.append(f"{role}:acceptance_check")
                elif failed_case_ids:
                    final_verdict = "fail"
                    ctx["gui_background_failed"] = True
                    findings.append(f"gui_cases_failed:{', '.join(failed_case_ids)}")
                elif has_pending_gui_live and not hard_unverified:
                    # Cleanly defer remaining background-blocked/headed cases to Tier 2 (`gui-live`).
                    final_verdict = "pass"
                    for cid in deferred_case_ids:
                        tag = f"deferred_to_gui_live:{cid}"
                        if tag not in unverified_items:
                            unverified_items.append(tag)
                else:
                    final_verdict = "blocked"
                    findings.append(f"gui_cases_unresolved_in_background:{', '.join(deferred_case_ids)}")
                    for cid in deferred_case_ids:
                        unverified_items.append(f"{role}:unresolved:{cid}")
            else:
                # Tier 2 (`gui-live`): merge background passed cases + newly executed live cases and run full acceptance-check.
                merged = _merge_acceptance_results(
                    bound_plan,
                    already_passed_map,
                    tier_data,
                    current_sha=run["current_sha"],
                    artifact_id=artifact_id or str(bound_plan.get("artifact_id") or ""),
                )
                unified_results_path.write_text(
                    json.dumps(merged, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                for row in merged.get("cases") or []:
                    if isinstance(row, dict) and row.get("status") == "failed":
                        failed_case_ids.append(str(row.get("id")))
                rc_ac, ac_out, ac_err = integrations.acceptance_check(
                    config,
                    str(bound_plan_path),
                    str(unified_results_path),
                )
                rev_ok = merged.get("revision") == run["current_sha"]
                acceptance_check_ok = (rc_ac == 0 and rev_ok)
                if failed_case_ids:
                    final_verdict = "fail"
                    findings.append(f"gui_cases_failed:{', '.join(failed_case_ids)}")
                elif not acceptance_check_ok:
                    final_verdict = "fail" if llm_verdict == "fail" else "unverified"
                    findings.append(
                        f"acceptance_check_failed:{json.dumps((ac_out or {}).get('result') or ac_err[:300], ensure_ascii=False)}"
                    )
                    unverified_items.append(f"{role}:acceptance_check")
                elif not hard_unverified:
                    final_verdict = "pass"

    if hard_unverified:
        final_verdict = "fail" if failed_case_ids else "unverified"

    for ev_path in (
        report_path,
        session.audit_log_path,
        tier_results_path if tier_results_path.is_file() else None,
        unified_results_path if unified_results_path.is_file() else None,
        build_log_path,
    ):
        if ev_path is not None and str(ev_path) not in evidence:
            evidence.append(str(ev_path))

    report_lines = [
        f"# GUI Verification Report ({mode})",
        "",
        "gui_status=complete",
        f"role={role}",
        f"mode={mode}",
        f"backend={backend.name}",
        f"backend_fallback={fallback_note or 'none'}",
        f"task_id={run['task_id']}",
        f"revision={run['current_sha']}",
        f"artifact_id={artifact_id or 'none'}",
        f"repo_immutability={'verified' if not modified_repo_paths else 'violated'}",
        f"trace_total_calls={trace_audit.total_calls}",
        f"trace_observation_calls={trace_audit.observation_calls}",
        f"trace_action_calls={trace_audit.action_calls}",
        f"policy_violations={json.dumps(list(trace_audit.policy_violations), ensure_ascii=False)}",
        f"frontmost_before={json.dumps(frontmost_before, ensure_ascii=False)}",
        f"frontmost_after={json.dumps(frontmost_after, ensure_ascii=False)}",
        f"acceptance_check_ok={acceptance_check_ok}",
        f"deferred_to_gui_live={json.dumps(deferred_case_ids, ensure_ascii=False)}",
        f"verdict={final_verdict}",
        "",
        "## Findings",
        *([f"- {f}" for f in findings] or ["- (none)"]),
    ]
    if unverified_items:
        report_lines.extend(["", "## Unverified / Deferred Items", *[f"- {u}" for u in unverified_items]])
    report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    results = dict(ctx.get("verification_results") or {})
    results[role] = {
        "role": role,
        "verdict": final_verdict,
        "findings": findings,
        "checked_sha": out.get("checked_sha") or run["current_sha"],
        "evidence": evidence,
        "unverified_items": unverified_items,
        "next_action": out.get("next_action") or ("fix failed GUI cases and re-run" if final_verdict != "pass" else None),
        "gui_backend": backend.name,
        "gui_mode": mode,
    }
    ctx["verification_results"] = results
    return attempt_records, "done", None


MAX_DESIGN_SKILL_CHARS = 16000
MAX_DESIGN_SKILLS_TOTAL_CHARS = 48000


def _resolve_design_skill_docs(
    repo_root: Path,
    canonical_root: Path,
    skill_refs: list[str],
) -> tuple[list[dict], list[str]]:
    """Resolve and read local design skill SKILL.md files with SHA-256 provenance."""
    skills_hub = Path(os.environ.get("AGENT_SKILLS_ROOT") or (Path.home() / "Developer" / "agent_skills")).expanduser()
    search_roots = [
        repo_root / ".agents" / "skills",
        canonical_root / ".agents" / "skills",
        skills_hub,
    ]
    loaded: list[dict] = []
    missing: list[str] = []
    total_chars = 0

    for raw in skill_refs:
        ref = raw.strip()
        if not ref:
            continue
        candidate: Path | None = None
        if ref.endswith(".md"):
            p = Path(ref)
            if p.is_absolute():
                if p.is_file():
                    candidate = p.resolve()
            else:
                p_rel = (repo_root / ref).resolve()
                if p_rel.is_file():
                    candidate = p_rel
        else:
            for root_dir in search_roots:
                p = root_dir / ref / "SKILL.md"
                if p.is_file():
                    candidate = p.resolve()
                    break

        if candidate is None:
            missing.append(ref)
            continue
        raw_bytes = candidate.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        text = raw_bytes.decode("utf-8", errors="replace")
        remaining = max(0, MAX_DESIGN_SKILLS_TOTAL_CHARS - total_chars)
        excerpt = text[: min(MAX_DESIGN_SKILL_CHARS, remaining)]
        truncated = len(excerpt) < len(text)
        total_chars += len(excerpt)
        loaded.append({
            "name": ref,
            "path": str(candidate),
            "sha256": sha,
            "excerpt": excerpt,
            "truncated": truncated,
        })
    return loaded, missing


def _discover_existing_gui_screenshots(reports_dir: Path) -> list[str]:
    base = reports_dir / "gui-artifacts"
    if not base.is_dir():
        return []
    exts = (".png", ".jpg", ".jpeg", ".webp")
    found: list[str] = []
    for p in sorted(base.rglob("*")):
        if p.is_file() and p.suffix.lower() in exts:
            try:
                if p.stat().st_size > 0:
                    found.append(str(p.resolve()))
            except OSError:
                continue
    return found


def _run_gui_design(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    run_id = run["run_id"]
    role = spec["role"]
    safe_role = _safe_gui_token(role)
    task = ctx["task_snapshot"]
    repo_root = Path(run["repo_root"])
    canonical_root = Path(ctx.get("canonical_repo_root") or repo_root)
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = run_dir / "reports"
    logs_dir = run_dir / "logs"
    artifacts_dir = reports_dir / "gui-artifacts" / safe_role
    for d in (reports_dir, logs_dir, artifacts_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)

    report_path = reports_dir / "gui-design-review.md"

    try:
        profile = repo_profile.load_repo_profile(config, repo_root)
    except (ValueError, OSError):
        profile = None
    gui_cfg = (profile or {}).get("gui_test") if isinstance((profile or {}).get("gui_test"), dict) else {}

    skill_refs = list(spec.get("design_skills") or gui_cfg.get("design_skills") or [])
    loaded_skills, missing_skills = _resolve_design_skill_docs(repo_root, canonical_root, skill_refs)
    if missing_skills:
        report_path.write_text(
            "\n".join([
                "# GUI Design Review Report",
                "",
                "design_status=missing_skills",
                f"missing_skills={json.dumps(missing_skills, ensure_ascii=False)}",
                "verdict=blocked",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [f"design_skill_not_found:{', '.join(missing_skills)}"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:design_skills"],
            "next_action": "specify valid design skill names/paths or install missing skills",
        }
        ctx["verification_results"] = results
        return [], "done", None

    reused_screenshots = _discover_existing_gui_screenshots(reports_dir)
    requested_backend = spec.get("backend") or gui_cfg.get("backend") or "auto"
    backend, readiness, fallback_note = gui_backends.resolve_gui_backend(
        config,
        requested_backend=requested_backend,
        mode="background",
    )
    if backend is None and not reused_screenshots:
        report_path.write_text(
            "\n".join([
                "# GUI Design Review Report",
                "",
                "design_status=no_backend_or_screenshots",
                f"requested_backend={requested_backend}",
                f"reason={readiness.reason}",
                "verdict=blocked",
            ])
            + "\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [f"gui_design_no_backend_or_screenshots:{readiness.reason}"],
            "checked_sha": run["current_sha"],
            "evidence": [str(report_path)],
            "unverified_items": [f"{role}:visual_evidence"],
            "next_action": readiness.next_step or "provide gui-background screenshots or configure a GUI backend",
        }
        ctx["verification_results"] = results
        return [], "done", None

    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return [], "no_candidate", None

    step_name = f"verify:{role}"
    attempt = next_attempt_fn(conn, run_id, step_name)
    session = (
        backend.prepare_session(
            config,
            run_id=run_id,
            role=role,
            attempt=attempt,
            mode="background",
            run_dir=run_dir,
            artifacts_dir=artifacts_dir,
        )
        if backend is not None
        else None
    )

    isolated_env_cfg = gui_cfg.get("isolated_env") if isinstance(gui_cfg.get("isolated_env"), dict) else {}
    env_pairs: list[tuple[str, str]] = list(session.env_overrides) if session is not None else [("OMB_GUI_ARTIFACTS_DIR", str(artifacts_dir))]
    for k, v in isolated_env_cfg.items():
        env_pairs.append((str(k), str(v)))

    diff_bundle = _capture_diff_bundle(config, run, {"use_jscpd": False}, run_dir)
    changed_files = diff_bundle["changed_files"]
    launch_cmd = spec.get("launch_cmd") or gui_cfg.get("launch_cmd")

    prompt_lines = [
        f"You are the independent GUI & Visual Design Reviewer (`{role}`) running inside `omb-runner`.",
        "",
        "## Strict Rules",
        "1. NEVER modify, create, or delete any file inside the git repository. Repo immutability is verified via SHA-256 snapshot.",
        "2. Distinguish objective design-rule violations (BLOCKER / SHOULD_FIX: broken hierarchy, overlapping/clipped layout, unreadable contrast, broken empty/loading/error/focus states, jarring/broken motion) from subjective taste (NIT).",
        "3. Visually inspect ACTUAL rendered screenshots (reused artifacts below and/or new non-intrusive background captures). NEVER claim visual design passes from reading code alone.",
        "4. Visual design approval does NOT imply functional interaction pass; keep scope strictly on UI/UX/visual/motion quality.",
        "",
        "## Target Task & Revision",
        f"- Task ID: {task.get('task_id')}",
        f"- Title: {task.get('title')}",
        f"- Goal: {task.get('goal')}",
        f"- Revision SHA: {run['current_sha']}",
        f"- Changed files ({len(changed_files)}): {', '.join(changed_files[:30]) or '(working tree snapshot)'}",
    ]
    if launch_cmd:
        prompt_lines.extend(["", "## Isolated Launch Command (if additional state captures are needed)", f"- `{launch_cmd}`"])

    if reused_screenshots:
        prompt_lines.extend([
            "",
            f"## Reused Screenshots from Earlier GUI Verification ({len(reused_screenshots)})",
            "Inspect these actual captured screenshots first before launching any extra captures:",
            *[f"- `{p}`" for p in reused_screenshots[:30]],
        ])

    if session is not None and backend is not None:
        prompt_lines.extend(["", "## Non-Intrusive Background Capture Tooling", backend.build_tool_instructions(session, artifacts_dir=artifacts_dir)])

    if loaded_skills:
        prompt_lines.extend(["", "## Authoritative Local Design Skills (Injected Verbatim)"])
        for sk in loaded_skills:
            trunc_note = " (truncated; read full file at path if needed)" if sk["truncated"] else ""
            prompt_lines.extend([
                f"### Skill `{sk['name']}` — `{sk['path']}` (sha256: `{sk['sha256'][:16]}`){trunc_note}",
                sk["excerpt"],
                "",
            ])
    else:
        prompt_lines.extend([
            "",
            "## Design Review Criteria",
            "- No specific design skill was pinned; evaluate visual hierarchy, typography, spacing/alignment, contrast/legibility, light/dark consistency, responsive layout, and interactive states objectively.",
        ])

    prompt_lines.extend([
        "",
        "## Required Final Output",
        "Return ONLY one valid JSON object matching this exact schema (prefix each finding with `BLOCKER:`, `SHOULD_FIX:`, or `NIT:`; set `verdict: \"fail\"` if any `BLOCKER` exists):",
        _verifier_schema_hint(),
    ])
    prompt = "\n".join(prompt_lines)

    before_snap = _snapshot_worktree_files(repo_root)
    started_at = int(now_fn())
    res = run_cli(
        CliRequest(
            run_id=run_id,
            step_name=step_name,
            repo_root=str(repo_root),
            executor=cand["executor"],
            model=cand["model"],
            effort=cand.get("effort"),
            prompt=prompt,
            resume_session_id=None,
            output_schema_path=str(config.verifier_schema_path),
            timeout_sec=config.default_gui_timeout_sec,
            read_only=False,
            log_dir=str(logs_dir),
            attempt=attempt,
            result_kind="verifier",
            quota_group=cand.get("quota_group"),
            env_overrides=tuple(env_pairs),
        ),
        config,
    )
    finished_at = int(now_fn())
    after_snap = _snapshot_worktree_files(repo_root)
    attempt_records = [_make_attempt_record(step_name, attempt, cand, started_at, finished_at, res)]

    if res.status in ("quota_429", "auth_error"):
        _record_quota_or_auth(config, run_id, ctx, cand, res, finished_at)
        return attempt_records, "retry", None
    if res.status == "transient_error":
        transient_retries = dict(ctx.get("verifier_transient_retries", {}))
        key = f"{role}:{cand['id']}"
        prev_retries = int(transient_retries.get(key, 0))
        if prev_retries < 1:
            transient_retries[key] = prev_retries + 1
            ctx["verifier_transient_retries"] = transient_retries
        else:
            disabled = list(ctx.get("disabled_profiles", []))
            if cand["id"] not in disabled:
                disabled.append(cand["id"])
            ctx["disabled_profiles"] = disabled
        return attempt_records, "retry", None

    if res.status != "ok" or not isinstance(res.structured_output, dict):
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [res.error_detail or res.status],
            "checked_sha": run["current_sha"],
            "evidence": [p for p in (res.stdout_log_path, res.stderr_log_path) if p],
            "unverified_items": [role],
            "next_action": "inspect GUI design reviewer CLI logs",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    out = dict(res.structured_output)
    findings = list(out.get("findings") or [])
    unverified_items = list(out.get("unverified_items") or [])
    evidence = list(out.get("evidence") or [])
    final_verdict = out.get("verdict", "unverified")

    modified_repo_paths = [
        rel for rel in sorted(set(before_snap.keys()) | set(after_snap.keys()))
        if before_snap.get(rel) != after_snap.get(rel)
    ]
    hard_unverified = False
    if modified_repo_paths:
        hard_unverified = True
        findings.append(f"gui_design_reviewer_modified_repo:{', '.join(modified_repo_paths[:20])}")
        unverified_items.append(f"{role}:repo_immutability")

    trace_audit = backend.audit_trace(session) if (backend is not None and session is not None) else None
    if trace_audit and trace_audit.policy_violations:
        hard_unverified = True
        for viol in trace_audit.policy_violations:
            findings.append(f"gui_policy_violation:{viol}")
        unverified_items.append(f"{role}:policy_violation")

    new_screenshots = _discover_existing_gui_screenshots(reports_dir)
    if (
        not reused_screenshots
        and not new_screenshots
        and (trace_audit is None or trace_audit.total_calls == 0)
        and final_verdict == "pass"
    ):
        hard_unverified = True
        findings.append("gui_design_no_visual_evidence: verifier claimed pass with zero screenshots and zero GUI calls")
        unverified_items.append(f"{role}:no_visual_evidence")

    if hard_unverified:
        final_verdict = "unverified"

    for ev_path in (
        report_path,
        session.audit_log_path if (session is not None and session.audit_log_path.is_file()) else None,
    ):
        if ev_path is not None and str(ev_path) not in evidence:
            evidence.append(str(ev_path))

    report_lines = [
        "# GUI Design Review Report",
        "",
        "design_status=complete",
        f"role={role}",
        f"backend={backend.name if backend is not None else 'reused-only'}",
        f"backend_fallback={fallback_note or 'none'}",
        f"task_id={run['task_id']}",
        f"revision={run['current_sha']}",
        f"repo_immutability={'verified' if not modified_repo_paths else 'violated'}",
        f"reused_screenshots_count={len(reused_screenshots)}",
        f"total_screenshots_count={len(new_screenshots)}",
        f"trace_total_calls={trace_audit.total_calls if trace_audit else 0}",
        f"verdict={final_verdict}",
        "",
        "## Injected Design Skills",
        *(
            [f"- `{sk['name']}`: `{sk['path']}` (sha256=`{sk['sha256']}`)" for sk in loaded_skills]
            or ["- (none specified)"]
        ),
        "",
        "## Findings",
        *([f"- {f}" for f in findings] or ["- (none)"]),
    ]
    if unverified_items:
        report_lines.extend(["", "## Unverified Items", *[f"- {u}" for u in unverified_items]])
    report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    results = dict(ctx.get("verification_results") or {})
    results[role] = {
        "role": role,
        "verdict": final_verdict,
        "findings": findings,
        "checked_sha": out.get("checked_sha") or run["current_sha"],
        "evidence": evidence,
        "unverified_items": unverified_items,
        "next_action": out.get("next_action") or ("address GUI design BLOCKER findings and re-run" if final_verdict != "pass" else None),
        "design_skills": [{"name": sk["name"], "path": sk["path"], "sha256": sk["sha256"]} for sk in loaded_skills],
    }
    ctx["verification_results"] = results
    return attempt_records, "done", None


def run_specialized_verifier(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    strategy = spec.get("strategy", "standard")
    if strategy == "code-review-deep":
        return _run_code_review_deep(
            conn, config, run, ctx, spec,
            pick_candidate_fn=pick_candidate_fn,
            next_attempt_fn=next_attempt_fn,
            now_fn=now_fn,
        )
    if strategy == "code-test-isolated":
        return _run_code_test_isolated(
            conn, config, run, ctx, spec,
            pick_candidate_fn=pick_candidate_fn,
            next_attempt_fn=next_attempt_fn,
            now_fn=now_fn,
        )
    if strategy == "egm-docs":
        return _run_egm_docs(
            conn, config, run, ctx, spec,
            pick_candidate_fn=pick_candidate_fn,
            next_attempt_fn=next_attempt_fn,
            now_fn=now_fn,
        )
    if strategy == "gui-external":
        return _run_gui_external(config, run, ctx, spec)
    if strategy in ("gui-background", "gui-live"):
        return _run_gui_verify(
            conn, config, run, ctx, spec,
            pick_candidate_fn=pick_candidate_fn,
            next_attempt_fn=next_attempt_fn,
            now_fn=now_fn,
        )
    if strategy == "gui-design":
        return _run_gui_design(
            conn, config, run, ctx, spec,
            pick_candidate_fn=pick_candidate_fn,
            next_attempt_fn=next_attempt_fn,
            now_fn=now_fn,
        )
    raise ValueError(f"not a specialized strategy: {strategy}")
