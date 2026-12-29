"""Shared constants, diff capture, worktree mirroring, and CLI/report helpers."""
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

from ..adapters import CliRequest
from ..capacity import workload
from ..config import RunnerConfig
from .. import repo_profile
from .. import review_cache
from .. import store
from ..utf8_safe import sanitize_utf8_text, sanitize_utf8_value, truncate_utf8, utf8_bytes

_VERIFIER_PROFILE_TRACK_KEY = "_track_verifier_profile_consumption"
_PROFILE_TRACKER_INSTALLED_ATTR = "_omb_profile_consumption_tracker"
_PROFILE_TRACK_LOCK = threading.Lock()


def _install_profile_consumption_tracker() -> None:
    current = repo_profile.load_run_profile
    if getattr(current, _PROFILE_TRACKER_INSTALLED_ATTR, False):
        return
    original = current

    def tracked_load_run_profile(config, repo, context):
        profile = original(config, repo, context)
        if isinstance(context, dict) and context.get(_VERIFIER_PROFILE_TRACK_KEY):
            digest = review_cache.profile_sha256(profile)
            with _PROFILE_TRACK_LOCK:
                review_cache.record_consumed_profile_sha256(context, digest)
        return profile

    setattr(tracked_load_run_profile, _PROFILE_TRACKER_INSTALLED_ATTR, True)
    setattr(tracked_load_run_profile, "__wrapped__", original)
    repo_profile.load_run_profile = tracked_load_run_profile


_install_profile_consumption_tracker()

def _pkg():
    return sys.modules[__package__]

MAX_FULL_DIFF_BYTES = 2 * 1024 * 1024

MAX_INLINE_DIFF_BYTES = 24 * 1024

MAX_UNTRACKED_FILE_BYTES = 64 * 1024

MAX_CLI_PROMPT_BYTES = 96 * 1024  # Strictly under Linux MAX_ARG_STRLEN (128 KiB) with headroom for CLI flags + NUL
MAX_INLINE_CHANGED_FILES_BYTES = 6 * 1024
MAX_INLINE_DIFF_STAT_BYTES = 6 * 1024
MAX_INLINE_FINDER_BYTES = 16 * 1024
MAX_INLINE_CONTEXT_BYTES = 12 * 1024
MAX_INLINE_PREFLIGHT_BYTES = 4 * 1024
MAX_INLINE_TASK_BYTES = 4 * 1024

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
    resolved = _pkg().repo_profile.resolve_merge_base(Path(run["repo_root"]), explicit_ref, head_ref)
    if not resolved:
        return None, explicit_ref, f"invalid_review_base:{explicit_ref}"
    return resolved, explicit_ref, None

def _collect_untracked_files(repo: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.quotePath=false", "-C", str(repo), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        text=True,
        env=_pkg().repo_profile.clean_git_env(),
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

def _merge_artifact_filename(prefix: str, base_sha: str, head_sha: str, ext: str) -> str:
    safe_base = re.sub(r"[^0-9A-Za-z._-]", "_", base_sha)[:40] or "base"
    safe_head = re.sub(r"[^0-9A-Za-z._-]", "_", head_sha)[:40] or "head"
    digest = hashlib.sha256(utf8_bytes(f"{base_sha}\0{head_sha}")).hexdigest()[:12]
    return f"{prefix}-{safe_base}-{safe_head}-{digest}.{ext}"


def _merge_diff_filename(base_sha: str, head_sha: str) -> str:
    return _merge_artifact_filename("merge-review-diff", base_sha, head_sha, "patch")


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


_utf8_bytes = utf8_bytes
_truncate_utf8 = truncate_utf8


def _format_inline_path_list(
    paths: list[str],
    max_bytes: int,
    full_file_path: Path | None = None,
    *,
    max_items: int | None = None,
    write_snapshot: bool = False,
) -> str:
    preview: list[str] = []
    used = 2
    single_clipped = False
    limit = len(paths) if max_items is None else min(len(paths), max_items)
    for item in paths[:limit]:
        safe_item = sanitize_utf8_value(item)
        piece = json.dumps(safe_item, ensure_ascii=False)
        extra = len(utf8_bytes(piece)) + (2 if preview else 0)
        if preview and used + extra > max_bytes:
            break
        if not preview and used + extra > max_bytes:
            clipped, _ = truncate_utf8(safe_item, max(64, max_bytes - 16))
            preview.append(clipped + "...")
            single_clipped = True
            break
        preview.append(safe_item)
        used += extra
    rendered = json.dumps(preview, ensure_ascii=False)
    omitted = len(paths) - len(preview)
    if single_clipped or omitted > 0:
        if write_snapshot and full_file_path is not None:
            _write_text_atomic(
                full_file_path,
                json.dumps(sanitize_utf8_value(paths), ensure_ascii=False, indent=2) + "\n",
            )
        ref = f" — 전체 목록은 {full_file_path}에서 직접 확인하라" if full_file_path else ""
        if single_clipped and omitted > 0:
            detail = f"항목 일부 잘림, {omitted}개 생략"
        elif omitted > 0:
            detail = f"{omitted}개 생략"
        else:
            detail = "항목 일부 잘림"
        return f"{rendered} ... ({detail}{ref})"
    return rendered


def _format_inline_diff_stat(diff_stat: str, max_bytes: int, full_file_path: Path | None = None) -> str:
    clipped, truncated = truncate_utf8(diff_stat, max_bytes)
    if not truncated:
        return clipped
    ref = f" — 전체 요약은 {full_file_path}에서 직접 확인하라" if full_file_path else ""
    return f"{clipped}\n... [DIFF STAT TRUNCATED at {max_bytes} UTF-8 bytes{ref}]"


def _format_inline_text_block(
    header: str,
    body: str,
    snapshot_path: Path,
    max_bytes: int,
    *,
    tag: str,
    snapshot_content: str | None = None,
) -> tuple[str, bool]:
    """Format a text context section within max_bytes UTF-8, offloading full text to snapshot_path if needed."""
    full_block = sanitize_utf8_value(f"{header}\n{body}" if header else body)
    if len(utf8_bytes(full_block)) <= max_bytes:
        return full_block, False
    snapshot_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    to_write = body if snapshot_content is None else snapshot_content
    _write_text_atomic(snapshot_path, to_write if to_write.endswith("\n") else to_write + "\n")
    notice = f"\n... [{tag} TRUNCATED — 반드시 {snapshot_path}를 직접 읽어 전체 내용을 확인하라]"
    prefix = sanitize_utf8_value(f"{header}\n") if header else ""
    budget = max(256, max_bytes - len(utf8_bytes(prefix)) - len(utf8_bytes(notice)))
    clipped, _ = truncate_utf8(body, budget)
    return f"{prefix}{clipped}{notice}", True


def _finalize_bounded_prompt(
    entries: list[tuple[str, bool, Path | None, str | None]],
    *,
    max_bytes: int,
    overflow_path: Path,
) -> str:
    """Assemble prompt sections strictly within max_bytes UTF-8 bytes.

    Each entry is (text, shrinkable, offload_path, full_text). When the assembled
    prompt exceeds max_bytes, shrinkable sections are trimmed proportionally after
    persisting their full text to offload_path. If fixed sections alone exceed
    max_bytes, the complete prompt is saved to overflow_path and a compact pointer
    prompt <= max_bytes is returned.
    """
    safe_entries = [
        (sanitize_utf8_value(text), shrinkable, offload_path, full_text)
        for text, shrinkable, offload_path, full_text in entries
    ]
    full_prompt = "\n".join(text for text, *_ in safe_entries)
    if len(utf8_bytes(full_prompt)) <= max_bytes:
        return full_prompt

    shrink_indices: list[int] = []
    notices: dict[int, str] = {}
    for idx, (_text, shrinkable, offload_path, full_text) in enumerate(safe_entries):
        if not shrinkable:
            continue
        if offload_path is not None and full_text is not None:
            offload_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _write_text_atomic(offload_path, full_text if full_text.endswith("\n") else full_text + "\n")
        ref = f" — 전체 내용은 {offload_path}에서 직접 확인하라" if offload_path else ""
        notices[idx] = f"\n... [PROMPT SECTION TRUNCATED{ref}]"
        shrink_indices.append(idx)

    if shrink_indices:
        fixed_bytes = max(0, len(safe_entries) - 1)
        shrink_sizes: dict[int, int] = {}
        for idx, (text, shrinkable, *_rest) in enumerate(safe_entries):
            b = len(utf8_bytes(text))
            if shrinkable:
                shrink_sizes[idx] = b
                fixed_bytes += len(utf8_bytes(notices[idx]))
            else:
                fixed_bytes += b

        available = max_bytes - fixed_bytes
        if available >= 0:
            total_shrink = sum(shrink_sizes.values())
            rendered: list[str] = []
            remaining_avail = available
            remaining_total = total_shrink
            for idx, (text, shrinkable, *_rest) in enumerate(safe_entries):
                if not shrinkable:
                    rendered.append(text)
                    continue
                cur_size = shrink_sizes[idx]
                if remaining_total <= 0 or remaining_avail <= 0:
                    alloc = 0
                else:
                    alloc = min(cur_size, (remaining_avail * cur_size) // remaining_total)
                remaining_total -= cur_size
                if alloc >= cur_size:
                    rendered.append(text)
                    remaining_avail -= cur_size
                else:
                    clipped, _ = truncate_utf8(text, alloc)
                    piece = f"{clipped}{notices[idx]}" if clipped else notices[idx].lstrip("\n")
                    rendered.append(piece)
                    remaining_avail -= len(utf8_bytes(clipped))
            candidate = "\n".join(rendered)
            if len(utf8_bytes(candidate)) <= max_bytes:
                return candidate

    overflow_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_text_atomic(overflow_path, full_prompt + "\n")
    role_header = safe_entries[0][0] if safe_entries else "역할: Verifier"
    schema_line = safe_entries[-1][0] if len(safe_entries) > 1 else ""
    pointer = (
        f"[PROMPT OFFLOADED DUE TO CLI ARG SIZE LIMIT] "
        f"반드시 전체 검수 지시 파일({overflow_path})을 직접 열어 처음부터 끝까지 읽은 뒤 모든 규칙과 출력 계약을 준수해 판정하라."
    )
    compact_parts = [role_header, pointer]
    if schema_line and schema_line != role_header:
        compact_parts.append(schema_line)
    compact = "\n".join(compact_parts)
    if len(utf8_bytes(compact)) <= max_bytes:
        return compact
    clipped, _ = truncate_utf8(compact, max_bytes)
    return clipped


CANONICAL_GIT_DIFF_FLAGS: tuple[str, ...] = (
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--ignore-submodules=none",
)
_CANONICAL_GIT_DIFF_FLAGS = CANONICAL_GIT_DIFF_FLAGS


def _canonical_git_diff_cmd(repo: str | Path, *diff_args: str) -> list[str]:
    return [
        "git", "--no-optional-locks", "--no-replace-objects",
        "-c", "core.quotePath=false", "-C", str(repo), "diff",
        *CANONICAL_GIT_DIFF_FLAGS, *diff_args,
    ]


def _stream_merge_diff(
    cmd: list[str],
    env: dict[str, str],
    limit: int,
    *,
    timeout: float = 30.0,
) -> tuple[bytes, bool, bytes]:
    """Stream merge diff bytes up to `limit`, terminating Git early when exceeded."""
    cap = max(0, int(limit))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    buf = bytearray()
    truncated = False
    deadline = time.monotonic() + timeout
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                if not sel.select(remaining):
                    raise subprocess.TimeoutExpired(cmd, timeout)
                want = min(65536, cap + 1 - len(buf))
                try:
                    chunk = os.read(fd, max(1, want))
                except BlockingIOError:
                    continue
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > cap:
                    truncated = True
                    break
        if truncated:
            return bytes(buf[:cap]), True, bytes(buf[:11])
        remaining = max(0.0, deadline - time.monotonic())
        rc = proc.wait(timeout=remaining)
        if rc != 0:
            raise subprocess.CalledProcessError(rc, cmd)
        raw = bytes(buf)
        return raw, False, raw[:11]
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass


def collect_changed_paths(
    repo: str | Path,
    base_sha: str,
    head_sha: str | None = None,
    *,
    merge: bool = False,
) -> list[str]:
    """Return sorted deduplicated changed paths with canonical Git diff options."""
    if merge and not head_sha:
        raise ValueError("merge path collection requires head_sha")
    diff_args = ["--name-only", "-z", base_sha]
    if head_sha:
        diff_args.append(head_sha)
    diff_args.append("--")
    proc = subprocess.run(
        _canonical_git_diff_cmd(repo, *diff_args),
        capture_output=True, env=_pkg().repo_profile.clean_git_env(), timeout=30, check=False,
    )
    proc.check_returncode()
    if merge:
        paths = [p for p in proc.stdout.decode("utf-8").split("\0") if p]
    else:
        paths = [os.fsdecode(p) for p in proc.stdout.split(b"\0") if p]
    return sorted(set(paths))


def _capture_diff_bundle(
    config: RunnerConfig,
    run: dict,
    spec: dict,
    run_dir: Path,
    *,
    diff_base_sha: str | None = None,
    merge: bool = False,
) -> dict:
    repo = Path(run["repo_root"])
    effective_base = diff_base_sha or run["base_sha"]
    log_dir = run_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    diff_path = (
        log_dir / _merge_diff_filename(effective_base, run["current_sha"])
        if merge else log_dir / "code-review-diff.patch"
    )
    git_env = _pkg().repo_profile.clean_git_env()

    def diff_cmd(*options: str) -> list[str]:
        if merge:
            return _canonical_git_diff_cmd(
                repo,
                "--no-color", "--submodule=short", "--src-prefix=a/", "--dst-prefix=b/",
                *options, effective_base, run["current_sha"], "--",
            )
        return _canonical_git_diff_cmd(
            repo,
            "--no-color", "--submodule=short",
            *options, effective_base, "--",
        )

    def diff(*options: str) -> str:
        # Merge evidence must come from the two immutable revisions. Ordinary
        # worker reviews also include local changes and untracked files.
        proc = subprocess.run(
            diff_cmd(*options),
            capture_output=True,
            text=not merge,
            encoding=None if merge else "utf-8",
            errors=None if merge else "replace",
            env=git_env,
            timeout=30,
            check=False,
        )
        if merge:
            proc.check_returncode()
            return proc.stdout.decode("utf-8")
        return proc.stdout or ""

    limit = _pkg().MAX_FULL_DIFF_BYTES
    diff_stat = diff("--stat").strip()
    if merge:
        changed_files = collect_changed_paths(repo, effective_base, run["current_sha"], merge=True)
    else:
        try:
            changed_files = collect_changed_paths(repo, effective_base, merge=False)
        except (OSError, subprocess.SubprocessError):
            changed_files = []
    file_truncated = False
    if merge:
        raw_diff, file_truncated, raw_prefix = _stream_merge_diff(
            diff_cmd("--binary", "--full-index"), git_env, limit,
        )
        if file_truncated:
            expected_prefix = b"diff --git "[:min(11, len(raw_prefix))]
            if not changed_files or not diff_stat or not raw_prefix or not raw_prefix.startswith(expected_prefix):
                raise ValueError("incomplete merge diff")
            diff_text = raw_diff.decode("utf-8", "ignore")
        else:
            diff_text = raw_diff.decode("utf-8")
            # Git emits both a deletion and an addition for a change of file type.
            headers = {line for line in diff_text.split("\n") if line.startswith("diff --git ")}
            if not changed_files or not diff_stat or not diff_text.startswith("diff --git ") or len(headers) != len(changed_files):
                raise ValueError("incomplete merge diff")
    else:
        diff_text = diff()

    untracked_rels = [] if merge else _pkg()._collect_untracked_files(repo)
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
        body = raw_text[:_pkg().MAX_UNTRACKED_FILE_BYTES]
        trunc_note = f"\n... [untracked file truncated at {_pkg().MAX_UNTRACKED_FILE_BYTES} chars of {len(raw_text)}]" if len(raw_text) > _pkg().MAX_UNTRACKED_FILE_BYTES else ""
        untracked_parts.append(f"=== NEW UNTRACKED FILE: {rel} ===\n{body}{trunc_note}")

    if untracked_parts:
        prefix = diff_text + ("\n\n" if diff_text.strip() else "")
        diff_text = prefix + "\n\n".join(untracked_parts)
    elif not merge and not diff_text.strip():
        parts = []
        for rel in run["context"]["task_snapshot"].get("write_paths", []):
            fp = repo / rel
            if fp.is_file() and not fp.is_symlink():
                if rel not in seen_files:
                    changed_files.append(rel)
                    seen_files.add(rel)
                parts.append(f"=== {rel} ===\n" + fp.read_text(encoding="utf-8", errors="replace")[:_pkg().MAX_UNTRACKED_FILE_BYTES])
        diff_text = "\n".join(parts)

    total_chars = len(diff_text)
    if merge:
        written_text = diff_text
    else:
        file_truncated = total_chars > limit
        written_text = diff_text[:limit]
    if file_truncated:
        if merge:
            written_text += f"\n\n... [DIFF FILE TRUNCATED AT {limit} BYTES — run git diff {effective_base} on individual changed_files]"
        else:
            written_text += f"\n\n... [DIFF FILE TRUNCATED AT {len(written_text)} / {total_chars} CHARS — run git diff {effective_base} on individual changed_files]"
    _write_text_atomic(diff_path, written_text)

    inline_excerpt, inline_truncated = truncate_utf8(diff_text, _pkg().MAX_INLINE_DIFF_BYTES)
    changed_files = sorted(set(changed_files))
    effective_diff_stat = diff_stat or "(no git diff --stat)"
    changed_files_path = (
        log_dir / _merge_artifact_filename("merge-review-changed-files", effective_base, run["current_sha"], "json")
        if merge else log_dir / "code-review-changed-files.json"
    )
    diff_stat_path = (
        log_dir / _merge_artifact_filename("merge-review-diff-stat", effective_base, run["current_sha"], "txt")
        if merge else log_dir / "code-review-diff-stat.txt"
    )
    _write_text_atomic(changed_files_path, json.dumps(changed_files, ensure_ascii=False, indent=2) + "\n")
    _write_text_atomic(diff_stat_path, effective_diff_stat + "\n")

    if inline_truncated:
        truncation_banner = (
            f"[WARNING: INLINE DIFF TRUNCATED — showing {len(inline_excerpt)} / {total_chars} chars across {len(changed_files)} changed file(s). "
            f"Full diff file: {diff_path} (file_truncated={file_truncated}); "
            f"changed_files file: {changed_files_path}; diff_stat file: {diff_stat_path}. "
            f"You MUST read {diff_path} and inspect EVERY file in {changed_files_path} directly before returning verdict='pass'.]"
        )
    else:
        truncation_banner = (
            f"[Full diff included inline: {total_chars} chars across {len(changed_files)} changed file(s). "
            f"changed_files file: {changed_files_path}; diff_stat file: {diff_stat_path}.]"
        )

    jscpd_summary = None
    jscpd_note = None
    if spec.get("use_jscpd") and Path(config.jscpd_bin).is_file():
        jscpd_digest = hashlib.sha256(utf8_bytes(effective_base + "\0" + run["current_sha"])).hexdigest()[:12]
        jscpd_dir_name = f"jscpd-merge-{jscpd_digest}" if merge else "jscpd"
        jscpd_out = log_dir / jscpd_dir_name
        try:
            jscpd_out.mkdir(parents=True, exist_ok=True, mode=0o700)
            rep = jscpd_out / "jscpd-report.json"
            rep.unlink(missing_ok=True)
            write_paths = (run.get("context") or {}).get("task_snapshot", {}).get("write_paths", [])
            candidate_rels = sorted(set(changed_files) | set(write_paths))
            targets = [str(repo / rel) for rel in candidate_rels if (repo / rel).exists()]
            if not targets:
                targets = [str(repo)]
            proc = subprocess.run(
                [config.jscpd_bin, "--output", str(jscpd_out), "--reporters", "json", "--silent", *targets],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
            )
            if rep.is_file():
                try:
                    data = json.loads(rep.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        raise TypeError("jscpd report root must be object")
                    raw_stats = data.get("statistics", {})
                    if not isinstance(raw_stats, dict):
                        raise TypeError("jscpd statistics must be object")
                    stats = raw_stats.get("total", {})
                    if not isinstance(stats, dict):
                        raise TypeError("jscpd statistics.total must be object")
                    raw_dups = data.get("duplicates", [])
                    if not isinstance(raw_dups, list):
                        raise TypeError("jscpd duplicates must be list")
                    dups = raw_dups[:10]
                    raw_summary = json.dumps({"statistics": stats, "duplicates_sample": dups}, ensure_ascii=False)
                    raw_summary.encode("utf-8")
                    jscpd_summary = raw_summary[:4000]
                except (UnicodeError, ValueError, TypeError, AttributeError):
                    jscpd_note = "optional jscpd skipped (invalid_report_json)"
                    jscpd_summary = json.dumps({"status": "skipped", "reason": "invalid_report_json"}, ensure_ascii=False)
            elif proc.returncode != 0:
                jscpd_note = f"optional jscpd skipped (exit_code={proc.returncode})"
                jscpd_summary = json.dumps({"status": "skipped", "returncode": proc.returncode}, ensure_ascii=False)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            jscpd_note = f"optional jscpd skipped ({type(exc).__name__})"
            detail = sanitize_utf8_text(str(exc)[:200])
            jscpd_summary = json.dumps(
                {"status": "skipped", "reason": type(exc).__name__, "detail": detail},
                ensure_ascii=False,
            )

    return {
        "diff_base_sha": effective_base,
        "diff_path": diff_path,
        "changed_files_path": changed_files_path,
        "diff_stat_path": diff_stat_path,
        "diff_stat": effective_diff_stat,
        "changed_files": changed_files,
        "inline_excerpt": inline_excerpt,
        "inline_truncated": inline_truncated,
        "file_truncated": file_truncated,
        "total_chars": total_chars,
        "truncation_banner": truncation_banner,
        "jscpd_summary": jscpd_summary,
        "jscpd_note": jscpd_note,
    }

def _capture_diff_and_jscpd(config: RunnerConfig, run: dict, spec: dict, run_dir: Path) -> tuple[Path, str | None]:
    bundle = _pkg()._capture_diff_bundle(config, run, spec, run_dir)
    return bundle["diff_path"], bundle["jscpd_summary"]

def _make_attempt_record(step_name: str, attempt: int, cand: dict, started_at: int, finished_at: int, res) -> store.AttemptRecord:
    return _pkg().store.AttemptRecord(
        step_name=step_name,
        attempt=attempt,
        executor=cand["executor"],
        profile_id=cand["id"],
        model=cand["model"],
        quota_group=cand["quota_group"],
        cli_session_id=sanitize_utf8_value(res.session_id),
        exit_code=res.exit_code,
        status=res.status,
        stdout_log_path=res.stdout_log_path,
        stderr_log_path=res.stderr_log_path,
        result_json=sanitize_utf8_value(res.structured_output) or ({"error": sanitize_utf8_value(res.error_detail)} if res.error_detail else None),
        started_at=started_at,
        finished_at=finished_at,
    )

def _record_quota_or_auth(config: RunnerConfig, run_id: str, ctx: dict, cand: dict, res, finished_at: int) -> None:
    if res.status == "quota_429":
        cooldown = res.retry_after_sec if res.retry_after_sec and res.retry_after_sec > 0 else config.default_quota_cooldown_sec
        reset_ts = finished_at + cooldown
        if ctx.get("readiness_path"):
            _pkg().integrations.update_readiness(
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
            _pkg().integrations.update_readiness(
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

def _run_fresh_verifier_cli(
    config: RunnerConfig, run: dict, step_name: str, cand: dict, prompt: str,
    attempt: int, now_fn, *, egm_required_jobs: tuple[str, ...] | None = None, extended_egm_review: bool = False,
) -> tuple[int, int, object]:
    started_at = int(now_fn())
    log_dir = config.state_dir / "runs" / run["run_id"] / "logs"
    res = _pkg().run_cli(
        CliRequest(
            workload=workload(run),
            run_id=run["run_id"],
            step_name=step_name,
            repo_root=run["repo_root"],
            executor=cand["executor"],
            model=cand["model"],
            effort=cand.get("effort"),
            prompt=prompt,
            resume_session_id=None,
            output_schema_path=str(config.verifier_schema_path),
            timeout_sec=1800 if extended_egm_review else config.default_cli_timeout_sec,
            egm_observe_after_sec=900 if extended_egm_review else None,
            read_only=True,
            log_dir=str(log_dir),
            attempt=attempt,
            result_kind="verifier",
            quota_group=cand.get("quota_group"),
            egm_checked_sha=run["current_sha"] if egm_required_jobs is not None else None,
            egm_required_jobs=egm_required_jobs or (),
        ),
        config,
    )
    finished_at = int(now_fn())
    return started_at, finished_at, res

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
            if _pkg()._is_ignored_worktree_file(fname):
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

def _is_ignored_by_copy_patterns(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in WORKTREE_IGNORED_COPY_PATTERNS)


def spec_copy_ignored_paths(specs: list[dict] | None) -> list[str]:
    """Return sorted unique copy_ignored_paths declared across verification specs."""
    return sorted({
        rel.strip()
        for spec in (specs or [])
        if isinstance(spec, dict)
        for rel in (spec.get("copy_ignored_paths") or [])
        if isinstance(rel, str) and rel.strip()
    })


def _digest_ignored_dir(digest, dir_path: Path, rel_prefix: bytes, *, active: set[tuple[int, int]]) -> None:
    """Hash a directory exactly as `shutil.copytree(symlinks=False)` mirrors it."""
    with os.scandir(dir_path) as itr:
        entries = sorted(itr, key=lambda entry: entry.name)
    for entry in entries:
        name = entry.name
        if _is_ignored_by_copy_patterns(name):
            continue
        entry_rel = rel_prefix + b"/" + name.encode("utf-8", "surrogateescape")
        entry_path = Path(entry.path)
        if entry.is_symlink():
            try:
                target_stat = entry.stat(follow_symlinks=True)
            except OSError:
                try:
                    link_target = os.readlink(entry_path)
                except OSError:
                    raise
                digest.update(
                    b"dangling\0" + entry_rel + b"\0"
                    + link_target.encode("utf-8", "surrogateescape") + b"\0"
                )
                continue
            mode = f"{stat.S_IMODE(target_stat.st_mode):o}".encode("ascii")
            if stat.S_ISDIR(target_stat.st_mode):
                key = (target_stat.st_dev, target_stat.st_ino)
                if key in active:
                    raise OSError("symlink cycle in ignored directory")
                digest.update(b"dir\0" + entry_rel + b"\0" + mode + b"\0")
                _digest_ignored_dir(digest, entry_path, entry_rel, active=active | {key})
            elif stat.S_ISREG(target_stat.st_mode):
                file_hash = _pkg().integrations.sha256_file(entry_path).encode("ascii")
                digest.update(b"file\0" + entry_rel + b"\0" + mode + b"\0" + file_hash + b"\0")
            else:
                digest.update(b"other\0" + entry_rel + b"\0")
        elif entry.is_dir(follow_symlinks=False):
            st = entry.stat(follow_symlinks=False)
            mode = f"{stat.S_IMODE(st.st_mode):o}".encode("ascii")
            key = (st.st_dev, st.st_ino)
            if key in active:
                raise OSError("directory cycle in ignored directory")
            digest.update(b"dir\0" + entry_rel + b"\0" + mode + b"\0")
            _digest_ignored_dir(digest, entry_path, entry_rel, active=active | {key})
        elif entry.is_file(follow_symlinks=False):
            st = entry.stat(follow_symlinks=False)
            mode = f"{stat.S_IMODE(st.st_mode):o}".encode("ascii")
            file_hash = _pkg().integrations.sha256_file(entry_path).encode("ascii")
            digest.update(b"file\0" + entry_rel + b"\0" + mode + b"\0" + file_hash + b"\0")
        else:
            digest.update(b"other\0" + entry_rel + b"\0")


def snapshot_ignored_paths(repo_root: Path, ignored_paths: list[str]) -> str | None:
    """Hash ignored files/directories mirrored by `_mirror_ignored_paths`.

    Returns None when no paths are requested or when a requested file cannot be read.
    When paths are requested, absent/symlink/non-regular entries are still tagged
    so creating, deleting, or replacing them changes the digest. File contents,
    nested symlink targets as copied by `copytree(symlinks=False)`, and preserved
    permission bits are all bound into the digest.
    """
    normalized = sorted({
        rel.strip() for rel in (ignored_paths or [])
        if isinstance(rel, str) and rel.strip()
    })
    if not normalized:
        return None
    repo_resolved = Path(repo_root).resolve()
    digest = hashlib.sha256()
    try:
        for rel in normalized:
            rel_posix = PurePosixPath(rel)
            if rel_posix.is_absolute() or ".." in rel_posix.parts or ".git" in rel_posix.parts:
                digest.update(b"skipped\0" + rel.encode("utf-8", "surrogateescape") + b"\0")
                continue
            src = repo_root / rel_posix
            rel_bytes = rel_posix.as_posix().encode("utf-8", "surrogateescape")
            if not src.exists() or src.is_symlink():
                digest.update(b"absent\0" + rel_bytes + b"\0")
                continue
            try:
                src.resolve().relative_to(repo_resolved)
            except ValueError:
                digest.update(b"outside\0" + rel_bytes + b"\0")
                continue
            st = src.stat()
            mode = f"{stat.S_IMODE(st.st_mode):o}".encode("ascii")
            if stat.S_ISREG(st.st_mode):
                file_hash = _pkg().integrations.sha256_file(src).encode("ascii")
                digest.update(b"file\0" + rel_bytes + b"\0" + mode + b"\0" + file_hash + b"\0")
            elif stat.S_ISDIR(st.st_mode):
                digest.update(b"dir\0" + rel_bytes + b"\0" + mode + b"\0")
                _digest_ignored_dir(
                    digest, src, rel_bytes,
                    active={(st.st_dev, st.st_ino)},
                )
            else:
                digest.update(b"other\0" + rel_bytes + b"\0")
        return digest.hexdigest()
    except OSError:
        return None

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
        _pkg()._cleanup_isolated_worktree(repo_root, worktree_dir)
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "worktree", "add", "--detach", str(worktree_dir), head_sha],
        capture_output=True,
        text=True,
        env=_pkg().repo_profile.clean_git_env(),
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git_worktree_add_failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    _pkg()._mirror_dirty_working_tree(repo_root, worktree_dir)
    _pkg()._mirror_ignored_paths(repo_root, worktree_dir, list(copy_ignored_paths or []))

def _cleanup_isolated_worktree(repo_root: Path, worktree_dir: Path) -> None:
    git_env = _pkg().repo_profile.clean_git_env()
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
