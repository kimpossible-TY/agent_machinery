"""Isolated code testing strategy (`code-test-isolated`)."""
from contextlib import ExitStack
import stat
import tempfile
import uuid
import os
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys

from ..adapters import CliRequest
from ..capacity import workload
from ..config import RunnerConfig
from .common import load_verifier_profile
from .common import _matches_revision, _populate_isolated_worktree, capture_review_diff, report_directory, review_fingerprint, ignored_snapshot
from .. import deliver, store
from .common import retry_provider
from ..review_scope import verifier_task
from .common import (
    MAX_CLI_PROMPT_BYTES,
    MAX_INLINE_CHANGED_FILES_BYTES,
    MAX_INLINE_DIFF_STAT_BYTES,
    MAX_INLINE_TASK_BYTES,
    _finalize_bounded_prompt,
    _format_inline_diff_stat,
    _format_inline_path_list,
    _format_inline_text_block,
    _write_text_atomic,
)

def _pkg():
    return sys.modules[__package__]

def _is_allowed_test_path(rel_posix: str, patterns: list[str]) -> bool:
    return _pkg().repo_profile.match_posix_glob(rel_posix, patterns)

def _report_state(root, rel):
    """Inspect declared reports even in cache directories skipped by the broad scan."""
    path = root
    try:
        for part in PurePosixPath(rel).parts:
            path = path / part
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                return "unsafe"
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o111 or info.st_nlink != 1:
            return "unsafe"
        return _pkg().integrations.sha256_file(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "unsafe"


def _unsafe_test_links(root, repo, paths, snapshot):
    unsafe = []
    for rel in paths:
        if not snapshot.get(rel, "").startswith("symlink:"):
            continue
        try:
            target = Path(os.readlink(root / rel))
            if target.is_absolute():
                raise ValueError("absolute_test_link")
            for base in (root, repo):
                path = (base / rel).parent / target
                try:
                    resolved = path.resolve(strict=True)
                except FileNotFoundError:
                    resolved = path.resolve()
                resolved.relative_to(base.resolve())
        except (OSError, ValueError, RuntimeError):
            unsafe.append(rel)
    return unsafe


def _test_entry(path: Path):
    if path.is_symlink():
        return ("link", os.readlink(path))
    if path.is_file():
        return ("executable" if path.stat().st_mode & 0o100 else "file", path.read_bytes())
    return None


def _export_unified_test_patch(before_entries, worktree_dir, touched_test_paths, patch_path):
    """Let Git encode file modes, links, binary data and missing final newlines."""
    patch_path.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for side in ("a", "b"):
            (root / side).mkdir()
        for rel in touched_test_paths:
            path = worktree_dir / rel
            if not path.is_relative_to(worktree_dir) or ".." in Path(rel).parts:
                raise ValueError("invalid_test_path")
            # A directory may have been replaced by a link or a regular file.
            replaced = any(parent.is_symlink() or parent.is_file()
                           for parent in path.parents if parent != worktree_dir and parent.is_relative_to(worktree_dir))
            after = None if replaced else _test_entry(path)
            for side, entry in (("a", before_entries.get(rel)), ("b", after)):
                if entry is None:
                    continue
                dest = root / side / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                kind, data = entry
                if kind == "link":
                    dest.symlink_to(data)
                else:
                    dest.write_bytes(data)
                    dest.chmod(0o755 if kind == "executable" else 0o644)
        diff = subprocess.run(
            ["git", "diff", "--no-index", "--no-color", "--no-prefix", "--no-ext-diff", "--no-textconv",
             "--binary", "--no-renames", "--", "a", "b"], cwd=root, capture_output=True,
            env=_pkg().repo_profile.clean_git_env(), timeout=30,
        )
        if diff.returncode == 0:
            return False
        if diff.returncode != 1 or not diff.stdout:
            raise RuntimeError("test_patch_export_failed")
        subprocess.run(["git", "apply", "--check", "-"], cwd=root / "a", input=diff.stdout,
                       env=_pkg().repo_profile.clean_git_env(), timeout=30,
                       capture_output=True, check=True)
        patch_path.write_bytes(diff.stdout)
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
    res = _pkg().run_cli(
        CliRequest(
            workload=workload(run),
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
            require_final_report=True,
            quota_group=cand.get("quota_group"),
            env_overrides=(tuple(deliver.masked_subprocess_env_overrides(config.state_dir).items())
                           if run.get("context", {}).get("deliver_mode") else ()),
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


def _repo_uses_pytest(worktree_dir: Path) -> bool:
    if any(
        (worktree_dir / rel).is_file()
        for rel in ("pytest.ini", "conftest.py", "tests/conftest.py", "test/conftest.py", "test/units/conftest.py")
    ):
        return True
    for rel, marker in (("pyproject.toml", "[tool.pytest"), ("setup.cfg", "[tool:pytest]")):
        cfg = worktree_dir / rel
        if cfg.is_file():
            try:
                with cfg.open("rb") as stream:
                    text = stream.read(131072).decode("utf-8", errors="ignore")
                if marker in text:
                    return True
            except OSError:
                continue
    return False


def _python_has_pytest(python_bin: str) -> bool:
    try:
        proc = subprocess.run(
            [python_bin, "-B", "-c", "import pytest"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _django_test_labels(touched_py_tests: list[str]) -> list[str]:
    labels: set[str] = set()
    for p in touched_py_tests:
        if p == "tests/runtests.py":
            continue
        parts = list(PurePosixPath(p).parts)
        if len(parts) < 2 or parts[0] != "tests":
            continue
        rel = parts[1:]
        if rel[-1].endswith(".py"):
            rel[-1] = rel[-1][:-3]
        if rel[-1] == "__init__":
            rel.pop()
        if rel:
            labels.add(".".join(rel))
    return sorted(labels)


def _pythonpath_prefix(worktree_dir: Path) -> str:
    if (worktree_dir / "src").is_dir():
        return "PYTHONPATH=src "
    if (worktree_dir / "lib").is_dir():
        if (worktree_dir / "test" / "units").is_dir():
            return "PYTHONPATH=lib:test "
        return "PYTHONPATH=lib "
    return ""


def _synthesize_python_test_commands(
    worktree_dir: Path,
    touched_py_tests: list[str],
    *,
    target_python: str,
    quote_python: bool = False,
) -> list[str]:
    py_cmd = shlex.quote(target_python) if quote_python else target_python
    if (worktree_dir / "tests" / "runtests.py").is_file():
        labels = _django_test_labels(touched_py_tests)
        if labels:
            label_args = " ".join(shlex.quote(lbl) for lbl in labels)
            return [f"PYTHONPATH=. {py_cmd} tests/runtests.py --parallel 1 {label_args}"]
    if _repo_uses_pytest(worktree_dir) and _python_has_pytest(target_python):
        py_prefix = _pythonpath_prefix(worktree_dir)
        test_args = " ".join(shlex.quote(p) for p in sorted(set(touched_py_tests)))
        return [f"{py_prefix}{py_cmd} -B -m pytest -q {test_args}"]
    test_dirs = sorted({PurePosixPath(p).parent.as_posix() for p in touched_py_tests if PurePosixPath(p).parts})
    py_prefix = _pythonpath_prefix(worktree_dir)
    return [f"{py_prefix}{py_cmd} -B -m unittest discover -s {shlex.quote(tdir)} -v" for tdir in test_dirs]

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
    task = verifier_task(ctx)
    repo_root = Path(run["repo_root"])
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = report_directory(run_dir, run, spec)
    logs_dir = reports_dir / "logs"
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_path = reports_dir / "code-test-report.md"
    patch_path = reports_dir / "code-tester-tests.patch"

    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return [], "no_candidate", None

    try:
        profile = load_verifier_profile(config, repo_root, ctx)
    except (ValueError, OSError):
        profile = None
    effective_base_sha, review_base_ref, review_base_err = _pkg()._resolve_effective_review_base(run, ctx, spec, profile)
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

    def changed_checkout(records):
        patch_path.unlink(missing_ok=True)
        report_path.write_text("test_status=incomplete: checkout changed or unavailable\n", encoding="utf-8")
        ctx.setdefault("verification_results", {})[role] = {
            "role": role, "verdict": "unverified", "checked_sha": run["current_sha"],
            "findings": ["checkout_changed_or_unavailable"], "evidence": [str(report_path)],
            "unverified_items": [role], "next_action": "verify checkout and retry",
        }
        return records, "done", None

    ignored = spec.get("copy_ignored_paths") or []

    def index_entries(root):
        def read(*args):
            return subprocess.check_output(["git", *args], cwd=root,
                                           env=_pkg().repo_profile.clean_git_env(), timeout=30)
        # Verbose mode includes skip-worktree and assume-unchanged. Cached
        # diff distinguishes intent-to-add from a staged empty blob.
        return (read("ls-files", "--stage", "-v", "-z"),
                read("diff", "--cached", "--raw", "--no-abbrev", "--no-renames",
                     "--no-ext-diff", "--ita-invisible-in-index", "-z", "--"))

    def at_candidate():
        try:
            head = subprocess.check_output(
                ["git", "rev-parse", "--verify", "HEAD"], cwd=worktree_dir,
                env=_pkg().repo_profile.clean_git_env(), timeout=30, text=True,
            )
            return (head.strip() == run["current_sha"]
                    and index_entries(repo_root) == expected_index == index_entries(worktree_dir))
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return False

    def inputs(root):
        try:
            return ignored_snapshot(root, ignored)
        except (OSError, ValueError, RuntimeError):
            return None

    expected = inputs(repo_root)
    fingerprint = review_fingerprint(run, run_dir, config)
    if fingerprint is None or expected is None:
        return changed_checkout([])
    diff_bundle = capture_review_diff(config, run, ctx, {"role": role, "use_jscpd": False}, run_dir, diff_base_sha=effective_base_sha)
    if diff_bundle is None:
        return [], "done", None
    diff_path = diff_bundle["diff_path"]
    diff_excerpt = diff_bundle["inline_excerpt"]
    changed_files = diff_bundle["changed_files"]
    diff_stat = diff_bundle["diff_stat"]
    changed_files_path = Path(diff_bundle["changed_files_path"]) if diff_bundle.get("changed_files_path") else None
    diff_stat_path = Path(diff_bundle["diff_stat_path"]) if diff_bundle.get("diff_stat_path") else None
    truncation_banner = diff_bundle["truncation_banner"]
    review_rev_str = f"{effective_base_sha}..{run['current_sha']}"
    configured_cmds = list(spec["test_commands"]) if spec.get("test_commands") else list(task.get("verification") or [])

    att = next_attempt_fn(conn, run_id, f"verify:{role}:isolated")
    worktrees = run_dir / "worktrees"
    if worktrees.is_symlink() or worktrees.resolve().parent != run_dir.resolve():
        return changed_checkout([])
    worktree_dir = worktrees / uuid.uuid4().hex
    owned = None
    checkout = ExitStack()
    deliver_mode = bool(ctx.get("deliver_mode"))
    attempt_records: list[_pkg().store.AttemptRecord] = []

    try:
        try:
            expected_index = index_entries(repo_root)
            if deliver_mode:
                worktree_dir = checkout.enter_context(deliver.candidate_test_checkout(repo_root, run["current_sha"]))
                _populate_isolated_worktree(repo_root, worktree_dir, ignored)
            else:
                _pkg()._create_isolated_worktree(
                    repo_root, worktree_dir, run["current_sha"], copy_ignored_paths=ignored,
                )
                owned = worktree_dir.lstat()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "unverified", "checked_sha": run["current_sha"],
                "findings": [f"isolated_checkout_failed: {exc}"], "evidence": [],
                "unverified_items": [role], "next_action": "check worktree inputs and retry",
            }
            return [], "done", None
        if (not at_candidate() or review_fingerprint(run, run_dir, config) != fingerprint
                or inputs(repo_root) != expected or inputs(worktree_dir) != expected):
            return changed_checkout(attempt_records)
        # Re-map any literal absolute repo_root paths (e.g. remapped by
        # remote_vm from a local --test-cmd) into the isolated worktree so
        # both the tester and the deterministic re-execution run against the
        # isolated worktree instead of the synced source checkout.
        from ..path_remap import remap_command, repo_path_aliases
        wt_target = str(worktree_dir.resolve())
        repo_cmd_map = {alias: wt_target for alias in repo_path_aliases(repo_root)}
        if repo_cmd_map:
            configured_cmds = [remap_command(cmd, repo_cmd_map) for cmd in configured_cmds]
        test_paths = _pkg().resolve_effective_test_paths(spec, task, worktree_dir, extra_paths=changed_files)
        declared = spec.get("report_paths", [])
        initial_reports = {rel: _report_state(worktree_dir, rel) for rel in declared}
        before_snap = _pkg()._snapshot_worktree_files(worktree_dir)
        before_entries = {rel: _test_entry(worktree_dir / rel) for rel in before_snap
                          if _pkg()._is_allowed_test_path(rel, test_paths)}

        # Only newly created, explicitly declared ignored XML reports may appear.
        reports = set()
        for rel in declared:
            if (rel in before_snap or initial_reports[rel] is not None
                    or _pkg()._is_allowed_test_path(rel, test_paths)):
                continue
            ignored_report = subprocess.run(
                ["git", "check-ignore", "-q", "--", rel], cwd=worktree_dir,
                env=_pkg().repo_profile.clean_git_env(), timeout=30, check=False,
            )
            if ignored_report.returncode == 0:
                reports.add(rel)

        write_paths_list = list(task.get("write_paths") or [])
        write_paths_snapshot = logs_dir / f"code-test-attempt-{att}-write-paths.json"
        inline_write_paths = _format_inline_path_list(
            write_paths_list, MAX_INLINE_CHANGED_FILES_BYTES, write_paths_snapshot, write_snapshot=True,
        )
        inline_changed_files = _format_inline_path_list(
            changed_files, MAX_INLINE_CHANGED_FILES_BYTES, changed_files_path, max_items=200
        )
        test_paths_snapshot = logs_dir / f"code-test-attempt-{att}-test-paths.json"
        inline_test_paths = _format_inline_path_list(
            list(test_paths), MAX_INLINE_TASK_BYTES, test_paths_snapshot, write_snapshot=True,
        )
        cmds_snapshot = logs_dir / f"code-test-attempt-{att}-commands.json"
        inline_configured_cmds = _format_inline_path_list(
            configured_cmds, MAX_INLINE_TASK_BYTES, cmds_snapshot, write_snapshot=True,
        )
        inline_diff_stat = _format_inline_diff_stat(diff_stat, MAX_INLINE_DIFF_STAT_BYTES, diff_stat_path)
        goal_text = str(task.get("goal") or "")
        goal_inline, _ = _format_inline_text_block(
            "원래 목표:",
            goal_text,
            logs_dir / f"code-test-attempt-{att}-goal.txt",
            MAX_INLINE_TASK_BYTES,
            tag="TASK GOAL",
        )
        acceptance_json = json.dumps(task.get("acceptance") or [], ensure_ascii=False)
        acceptance_inline, _ = _format_inline_text_block(
            "완료 기준:",
            acceptance_json,
            logs_dir / f"code-test-attempt-{att}-acceptance.json",
            MAX_INLINE_TASK_BYTES,
            tag="TASK ACCEPTANCE",
        )
        diff_stat_file_line = f"diff 요약 스냅샷 파일: {diff_stat_path}" if diff_stat_path else ""
        changed_files_file_line = f"변경 파일 목록 스냅샷 파일: {changed_files_path}" if changed_files_path else ""

        prompt_entries: list[tuple[str, bool, Path | None, str | None]] = [
            ("역할: 독립 코드 테스터(Code Tester). 격리된 임시 git worktree 안에서 실행 중이며 워커의 추론 과정을 보지 않는 fresh-context 검증자다.", False, None, None),
            (
                f"task_id={run['task_id']}, task_revision={run['base_sha']}..{run['current_sha']}, review_revision={review_rev_str}"
                + (f" (review_base={review_base_ref})" if review_base_ref else ""),
                False, None, None,
            ),
            (goal_inline, True, logs_dir / f"code-test-attempt-{att}-goal.txt", goal_text),
            (acceptance_inline, True, logs_dir / f"code-test-attempt-{att}-acceptance.json", acceptance_json),
            (f"워커 변경 허용 파일: {inline_write_paths}", True, write_paths_snapshot, json.dumps(write_paths_list, ensure_ascii=False, indent=2)),
            (f"실제 변경 파일 목록(changed_files, {len(changed_files)}개): {inline_changed_files}", True, changed_files_path, None),
            (f"허용된 테스트 작성 경로(이 경로 밖은 절대 수정 금지): {inline_test_paths}", True, test_paths_snapshot, json.dumps(list(test_paths), ensure_ascii=False, indent=2)),
            (f"기준 검증 명령: {inline_configured_cmds}", True, cmds_snapshot, json.dumps(configured_cmds, ensure_ascii=False, indent=2)),
            (f"diff 요약(git diff --stat):\n{inline_diff_stat}", True, diff_stat_path, None),
            (f"전체 diff 스냅샷 파일: {diff_path}", False, None, None),
            *(([(changed_files_file_line, False, None, None)] if changed_files_file_line else [])),
            *(([(diff_stat_file_line, False, None, None)] if diff_stat_file_line else [])),
            (truncation_banner, False, None, None),
            (f"--- DIFF EXCERPT ---\n{diff_excerpt}", True, Path(diff_path), None),
            ("규칙:", False, None, None),
            ("1. 구현 내부 조건만 맞추는 검사가 아니라 사용자 기대 결과, 경계 조건, 오류/복구 경로, 회귀 케이스를 검증하는 테스트를 작성하고 직접 실행하라. 인라인 diff가 잘린 경우 전체 diff 파일과 changed_files를 직접 확인하라.", False, None, None),
            ("2. 비활성화된 기능·권한/Origin/크기 거부 경로가 대용량 본문을 먼저 소비하지 않고 조기 차단하는지(보안/DoS 회귀), 그리고 서버의 정상 스트림 종료(EOF/timeout) 시 클라이언트가 오류로 오인해 영구 폴백하지 않고 정상 재연결하는지(교차 경계 수명주기) 등 음성·수명주기 테스트를 반드시 포함하라.", False, None, None),
            ("3. 새 테스트 파일이나 테스트 수정은 반드시 허용된 테스트 작성 경로 안에만 작성하라.", False, None, None),
            ("4. 제품 소스 파일은 단 1바이트도 수정·추가·삭제하지 말 것(실행 후 SHA-256 해시 대조로 위반 시 즉시 실격).", False, None, None),
            ("5. 실패한 테스트가 있으면 verdict='fail'과 구체적인 findings(파일·케이스·기대/실제 결과)를 보고하라. verdict='unverified'는 테스트 실행 0건, 전부 skipped(all-skipped), 또는 변경 대상 동작을 실행하지 못한 경우에만 보고하라. 대상 단위/회귀 테스트가 실제 실행되어 통과했다면, 무관한 선택적·환경 의존 테스트가 skipped이거나 GUI 검증이 범위 밖이어도 verdict='pass'로 보고하고 해당 skipped/범위 밖 항목은 unverified_items에 참고 사항으로 기록하라.", False, None, None),
            (f"출력 계약(유일한 최종 응답은 순수 JSON 객체 하나만 출력): {_pkg()._verifier_schema_hint()}", False, None, None),
        ]
        prompt = _finalize_bounded_prompt(
            prompt_entries,
            max_bytes=MAX_CLI_PROMPT_BYTES,
            overflow_path=logs_dir / f"code-test-attempt-{att}-prompt.txt",
        )

        st, fn, res = _pkg()._run_isolated_tester_cli(
            config, run, worktree_dir, f"verify:{role}:isolated", cand, prompt, att, now_fn
        )
        attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:isolated", att, cand, st, fn, res))

        if res.status in ("quota_429", "auth_error"):
            _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, fn)
            return attempt_records, "retry", None

        observed = inputs(worktree_dir)
        if not at_candidate() or observed is None:
            return changed_checkout(attempt_records)
        after_snap = _pkg()._snapshot_worktree_files(worktree_dir)
        changed_or_added = {p for p, h in after_snap.items() if before_snap.get(p) != h}
        deleted = {p for p in before_snap if p not in after_snap}
        invalid_reports = set()
        for rel in declared:
            state = _report_state(worktree_dir, rel)
            if state == "unsafe" or (rel not in reports and state != initial_reports[rel]):
                invalid_reports.add(rel)
        all_touched = sorted((changed_or_added | deleted) - reports)
        illegal_product_changes = [p for p in all_touched if not _pkg()._is_allowed_test_path(p, test_paths)]
        illegal_product_changes = sorted(set(illegal_product_changes) | invalid_reports | {
            str(path) for path in expected.keys() | observed.keys() if expected.get(path) != observed.get(path)
        })
        tester_test_changes = [p for p in all_touched if _pkg()._is_allowed_test_path(p, test_paths)]

        results = dict(ctx.get("verification_results") or {})

        unsafe_links = _unsafe_test_links(worktree_dir, repo_root, tester_test_changes, after_snap)
        if unsafe_links:
            patch_path.unlink(missing_ok=True)
            reason = f"unsafe_test_links: {', '.join(_pkg().escape_paths(unsafe_links))}"
            report_path.write_text(reason + "\n", encoding="utf-8")
            results[role] = {
                "role": role, "verdict": "unverified", "checked_sha": run["current_sha"],
                "findings": [reason], "evidence": [str(report_path)],
                "unverified_items": [f"{role}:test_patch"], "next_action": "use repository-local relative links",
            }
            ctx["verification_results"] = results
            return attempt_records, "done", None

        # Physical product-source immutability gate
        def reject_product_changes(illegal_product_changes):
            patch_path.unlink(missing_ok=True)
            _write_text_atomic(
                report_path,
                "\n".join([
                    "# Code Test Isolated Report",
                    "",
                    "test_status=violation",
                    "product_source_immutability=VIOLATED",
                    f"task_id={run['task_id']}",
                    f"revision={run['base_sha']}..{run['current_sha']}",
                    f"illegal_product_changes={json.dumps(_pkg().escape_paths(illegal_product_changes), ensure_ascii=False)}",
                    "",
                    "The isolated Code Tester modified files outside allowed test_paths. Results are rejected.",
                ]) + "\n",
            )
            results[role] = {
                "role": role,
                "verdict": "unverified",
                "findings": [f"tester_modified_product_source: {', '.join(_pkg().escape_paths(illegal_product_changes))}"],
                "checked_sha": run["current_sha"],
                "evidence": [str(report_path)],
                "unverified_items": [f"{role}:source_immutability"],
                "next_action": "re-run code-tester without modifying product source files",
            }
            ctx["verification_results"] = results
            return attempt_records, "done", None

        if illegal_product_changes:
            return reject_product_changes(illegal_product_changes)

        if res.status == "transient_error" and retry_provider(config, run_id, ctx, role, cand, res, fn):
            return attempt_records, "retry", None

        if res.status != "ok" or not _matches_revision(res.structured_output, run, ctx):
            patch_path.unlink(missing_ok=True)
            err = (res.error_detail or res.status) if res.status != "ok" else "checked_sha_mismatch"
            _write_text_atomic(
                report_path,
                "\n".join([
                    "# Code Test Isolated Report",
                    "",
                    "test_status=incomplete",
                    "product_source_immutability=verified",
                    f"task_id={run['task_id']}",
                    f"revision={run['base_sha']}..{run['current_sha']}",
                    f"cli_error={err}",
                ]) + "\n",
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
            try:
                patch_written = _pkg()._export_unified_test_patch(before_entries, worktree_dir, tester_test_changes, patch_path)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                patch_path.unlink(missing_ok=True)
                report_path.write_text("test_patch_export_failed\n", encoding="utf-8")
                results[role] = {
                    "role": role, "verdict": "unverified", "checked_sha": run["current_sha"],
                    "findings": ["test_patch_export_failed"], "evidence": [str(report_path)],
                    "unverified_items": [f"{role}:test_patch"], "next_action": "inspect test diff and retry",
                }
                ctx["verification_results"] = results
                return attempt_records, "done", None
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
                scoped_cmds.extend(_pkg()._scope_unittest_discover_commands(cmd, touched_py_tests))
            commands_to_run = scoped_cmds
        if touched_py_tests and not any(("unittest" in c or "pytest" in c or "runtests.py" in c) for c in commands_to_run):
            env_target_py = "" if deliver_mode else (os.environ.get("OMB_TARGET_PYTHON_BIN") or "").strip()
            if env_target_py and Path(env_target_py).is_absolute():
                target_python, quote_py = env_target_py, True
            else:
                target_python, quote_py = ("python3" if deliver_mode else config.python_bin), False
            commands_to_run.extend(
                _synthesize_python_test_commands(
                    worktree_dir,
                    touched_py_tests,
                    target_python=target_python,
                    quote_python=quote_py,
                )
            )

        # Independently re-execute commands inside isolated worktree
        cmd_results: list[dict] = []
        det_failures: list[str] = []
        det_unverified: list[str] = []
        if deliver_mode and not commands_to_run:
            det_unverified.append(f"{role}:no_deterministic_tests")
            det_failures.append("No deterministic test command was available for isolated execution.")
        run_test = deliver.run_candidate_test if deliver_mode else _pkg().integrations.run_verification_command
        shell_options = ({"report_paths": sorted(reports)} if reports else {}) if deliver_mode else {"posix_shell": True}
        for idx, cmd in enumerate(commands_to_run):
            cmd_log_path = logs_dir / f"code-tester-attempt-{att}-cmd-{idx}.log"
            c_code, timed_out = run_test(
                cmd, repo_root=str(worktree_dir), log_path=cmd_log_path, **shell_options,
                timeout_sec=config.default_gate_timeout_sec,
                env_overrides={"PYTHONDONTWRITEBYTECODE": "1", "OMB_DIFF_BASE": effective_base_sha},
            )
            if not at_candidate():
                return changed_checkout(attempt_records)
            rec: dict = {
                "command": cmd,
                "exit_code": c_code,
                "timed_out": timed_out,
                "log_path": str(cmd_log_path),
                "test_status": "n/a",
            }
            if c_code != 0 or timed_out:
                with cmd_log_path.open("rb") as stream:
                    stream.seek(max(0, cmd_log_path.stat().st_size - 4096))
                    c_out = stream.read(4096).decode("utf-8", "replace")
                tail_excerpt = c_out.strip()[-400:] if c_out.strip() else f"exit_code={c_code}"
                det_failures.append(f"deterministic_test_failed ({cmd}, exit={c_code}): {tail_excerpt}")
            else:
                log_fmt = _pkg().integrations.detect_test_log_format(
                    cmd, strict_unittest_log=bool(ctx.get("strict_unittest_log"))
                )
                if log_fmt:
                    check = _pkg().integrations.check_required_log(
                        config, cmd_log_path, c_code, timed_out, fmt=log_fmt,
                    )
                    rec["test_status"] = check.summary
                    if not check.passed:
                        det_unverified.append(f"{role}:{log_fmt}_log_unverified:{idx}")
                        det_failures.append(f"{log_fmt}_log_unverified ({cmd}): {check.summary}")
            cmd_results.append(rec)
            current = _pkg()._snapshot_worktree_files(worktree_dir)
            modified = sorted(path for path in after_snap.keys() | current.keys()
                              if after_snap.get(path) != current.get(path)
                              and not (path in reports and current.get(path, "").startswith("100644:")))
            for rel in declared:
                state = _report_state(worktree_dir, rel)
                if state == "unsafe" or (rel not in reports and state != initial_reports[rel]):
                    return reject_product_changes([rel])
            if modified:
                tests_changed = [path for path in modified if _pkg()._is_allowed_test_path(path, test_paths)]
                if tests_changed:
                    return changed_checkout(attempt_records)
                return reject_product_changes(modified)
            if inputs(worktree_dir) != expected:
                return changed_checkout(attempt_records)

        if not commands_to_run:
            det_unverified.append(f"{role}:no_test_commands")

        if (not at_candidate() or review_fingerprint(run, run_dir, config) != fingerprint
                or inputs(repo_root) != expected or inputs(worktree_dir) != expected):
            return changed_checkout(attempt_records)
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
            f"tester_test_files={json.dumps(_pkg().escape_paths(tester_test_changes), ensure_ascii=False)}",
            f"test_patch_path={str(patch_path) if patch_written else 'none'}",
            "",
            "## Deterministic Re-execution Results",
        ]
        if not cmd_results:
            report_lines.append("- (no test commands executed)")
        for rec in cmd_results:
            tl_status = rec["test_status"]
            report_lines.append(
                f"- `{rec['command']}` -> exit={rec['exit_code']}, timed_out={rec['timed_out']}, test_log={tl_status}, log={rec['log_path']}"
            )
        report_lines.extend(["", "## Findings"])
        report_lines.extend([f"- {f}" for f in findings] or ["- (none)"])
        if unverified_items:
            report_lines.extend(["", "## Unverified Items"])
            report_lines.extend([f"- {u}" for u in unverified_items])
        _write_text_atomic(report_path, _pkg().escape_nonutf8_text("\n".join(report_lines) + "\n"))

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
        checkout.close()
        if (owned is not None and not worktrees.is_symlink() and worktree_dir.exists()
                and os.path.samestat(owned, worktree_dir.lstat())):
            _pkg()._cleanup_isolated_worktree(repo_root, worktree_dir)
