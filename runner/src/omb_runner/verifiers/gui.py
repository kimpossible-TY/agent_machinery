"""GUI verification strategies (`gui-background`, `gui-live`, `gui-external`)."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import sys

from ..adapters import CliRequest
from ..config import RunnerConfig
from .. import gui_backends, store
from ..preflight import (
    stamp_verifier_result,
    verification_result_current,
    verifier_scope_id,
    verifier_scope_required,
    verifier_task,
)
from .common import _write_text_atomic

def _pkg():
    return sys.modules[__package__]

def _run_gui_external(
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    role = spec["role"]
    if ctx.get("merge_candidate") and spec.get("required", True):
        # Only the independent, base-scoped check can satisfy an external merge role.
        check = ctx.get("merge_gui", {}).get(role)
        if check and check.get("verdict") == "pass":
            ctx["verification_results"][role] = check
            return [], "done", None
        return [], "paused_approval", "awaiting_external_gui_verification"
    ap = ctx.get("acceptance_plan_path")
    ar = ctx.get("acceptance_results_path")

    if ap and ar and Path(ap).is_file() and Path(ar).is_file():
        rev_ok = False
        raw_ar = _read_regular_file_bounded(Path(ar), max_bytes=_MAX_GUI_RESULTS_BYTES)
        if raw_ar is not None:
            try:
                ar_data = json.loads(raw_ar.decode("utf-8"))
                rev_ok = isinstance(ar_data, dict) and ar_data.get("revision") == run["current_sha"]
            except (UnicodeDecodeError, ValueError):
                rev_ok = False
        rc_ac, ac_out, _ = _pkg().integrations.acceptance_check(config, ap, ar)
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


def _gui_plan_source_key(raw, *, repo_root: Path | None = None) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    p = Path(text)
    if p.is_absolute():
        return str(p.resolve())
    if repo_root is not None:
        rp = PurePosixPath(text)
        if ".." in rp.parts:
            return None
        return str((Path(repo_root) / rp).resolve())
    return PurePosixPath(text).as_posix()


def _live_gui_plan_source_key(ctx: dict, spec: dict, *, plan_src=None, repo_root=None, gui_cfg=None) -> str | None:
    if plan_src is not None:
        return str(Path(plan_src).resolve())
    raw = ctx.get("acceptance_plan_path") or spec.get("acceptance_plan_path")
    if raw is None and isinstance(gui_cfg, dict):
        raw = gui_cfg.get("acceptance_plan_path")
    if repo_root is None:
        repo_root = ctx.get("canonical_repo_root") or ctx.get("repo_root")
    return _gui_plan_source_key(raw, repo_root=repo_root)


def _gui_bound_plan_entry(ctx: dict, role: str | None) -> dict | None:
    plans = ctx.get("gui_bound_acceptance_plans")
    if not isinstance(plans, dict) or role is None:
        return None
    entry = plans.get(role)
    return entry if isinstance(entry, dict) else None


def _role_bound_plan(ctx: dict, role: str, revision: str) -> tuple[Path | None, str | None]:
    plans = ctx.get("gui_bound_acceptance_plans")
    if isinstance(plans, dict):
        entry = plans.get(role)
        if isinstance(entry, dict) and entry.get("sha") == revision:
            raw_path = entry.get("path")
            if isinstance(raw_path, str) and raw_path:
                return Path(raw_path), entry.get("source")
        return None, None
    raw_path = ctx.get("gui_bound_acceptance_plan_path")
    if isinstance(raw_path, str) and raw_path and ctx.get("gui_bound_plan_sha") == revision:
        return Path(raw_path), None
    return None, None


def _background_plan_matches_live(
    ctx: dict, spec: dict, *, plan_src=None, repo_root=None, gui_cfg=None,
) -> bool:
    recorded = "gui_background_plan_source" in ctx
    has_bg = recorded
    bg_source = ctx.get("gui_background_plan_source")
    if not has_bg:
        owner = gui_background_owner(ctx)
        entry = _gui_bound_plan_entry(ctx, owner)
        if entry is not None:
            has_bg = True
            bg_source = entry.get("source")
    live_source = _live_gui_plan_source_key(
        ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
    )
    if not has_bg:
        return live_source is None
    if live_source is None:
        return True
    if not isinstance(bg_source, str) or not bg_source:
        return False
    if str(Path(bg_source).resolve()) != str(Path(live_source).resolve()):
        return False
    bg_digest = ctx.get("gui_background_plan_digest")
    if isinstance(bg_digest, str) and bg_digest and Path(live_source).is_file():
        hashed = _hash_regular_file_bounded(Path(live_source), max_bytes=_MAX_GUI_RESULTS_BYTES)
        if hashed is None or hashed[0] != bg_digest:
            return False
    return True


DEFAULT_GUI_OWNER = "omb-runner-gui"


def _prepare_bound_acceptance_plan(
    config: RunnerConfig,
    *,
    plan_src: Path,
    run: dict,
    default_owner: str,
    artifact_id: str | None,
    reports_dir: Path,
    role: str | None = None,
) -> tuple[Path | None, dict | None, dict[str, str], str | None]:
    """Load and bind an acceptance plan to `current_sha` + `artifact_id`, returning contract hashes."""
    if not plan_src.is_file():
        return None, None, {}, f"acceptance_plan_not_found:{plan_src}"
    raw_plan_bytes = _read_regular_file_bounded(plan_src, max_bytes=_MAX_GUI_RESULTS_BYTES)
    if raw_plan_bytes is None:
        return None, None, {}, f"acceptance_plan_unreadable:{plan_src}"
    try:
        raw_plan = json.loads(raw_plan_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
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
        payload = json.dumps(bound_plan, indent=2, ensure_ascii=False) + "\n"
        if role:
            role_token = gui_backends.gui_role_token(role)
            effective_path = reports_dir / f"gui-{role_token}-bound-acceptance-plan.json"
            effective_path.write_text(payload, encoding="utf-8")
            shared_path = reports_dir / "gui-bound-acceptance-plan.json"
            if shared_path != effective_path:
                shared_path.write_text(payload, encoding="utf-8")
        else:
            effective_path = reports_dir / "gui-bound-acceptance-plan.json"
            effective_path.write_text(payload, encoding="utf-8")
    else:
        effective_path = plan_src

    rc_ac, ac_out, ac_err = _pkg().integrations.acceptance_check(config, str(effective_path))
    if rc_ac != 0 or not isinstance(ac_out, dict) or ac_out.get("status") != "ok":
        return effective_path, bound_plan, {}, f"acceptance_plan_check_failed:{(ac_out or {}).get('result') or ac_err[:300]}"
    contracts = (ac_out.get("result") or {}).get("case_contract_sha256") or {}
    if not isinstance(contracts, dict):
        contracts = {}
    return effective_path, bound_plan, {str(k): str(v) for k, v in contracts.items()}, None

_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
_GUI_CAPTURE_MANIFEST = ".omb-gui-captures.json"
_MAX_GUI_IMAGE_BYTES = 16 * 1024 * 1024
_MAX_GUI_MANIFEST_BYTES = 1024 * 1024
_MAX_GUI_RESULTS_BYTES = 16 * 1024 * 1024
_HASH_CHUNK_BYTES = 64 * 1024


def _read_regular_file_bounded(path: Path, *, max_bytes: int) -> bytes | None:
    """Read a regular file without following symlinks and strictly bounded by max_bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, _HASH_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _hash_regular_file_bounded(path: Path, *, max_bytes: int) -> tuple[str, int] | None:
    """Stream-hash a non-empty regular file (no symlink follow) within max_bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
            return None
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, _HASH_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            digest.update(chunk)
        if total <= 0:
            return None
        return digest.hexdigest(), total
    except OSError:
        return None
    finally:
        os.close(fd)


def _reset_gui_artifacts(artifacts_dir: Path) -> None:
    """Create an empty capture directory for this role's new invocation."""
    # Check the role and the path back to the runs directory before deleting anything.
    for path in (artifacts_dir, *artifacts_dir.parents[:4]):
        if path.is_symlink():
            raise OSError(f"unsafe GUI artifact directory: {path}")
    if artifacts_dir.exists():
        shutil.rmtree(artifacts_dir)
    artifacts_dir.mkdir(parents=True, mode=0o700)


def _gui_capture_scope(ctx):
    return verifier_scope_id(ctx) if verifier_scope_required(ctx) else None


def _iter_gui_image_files(artifacts_dir: Path):
    if not artifacts_dir.is_dir():
        return []
    base = artifacts_dir.resolve()
    found = []
    try:
        entries = sorted(artifacts_dir.rglob("*"))
    except OSError:
        return []
    for path in entries:
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in _IMAGE_EXTS:
            continue
        try:
            resolved = path.resolve(strict=True)
        except (OSError, ValueError):
            continue
        if not resolved.is_relative_to(base):
            continue
        found.append((resolved.relative_to(base).as_posix(), resolved))
    return found


def _snapshot_gui_screenshots(artifacts_dir: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for rel, path in _iter_gui_image_files(artifacts_dir):
        hashed = _hash_regular_file_bounded(path, max_bytes=_MAX_GUI_IMAGE_BYTES)
        if hashed is not None:
            snapshot[rel] = hashed[0]
    return snapshot


def _changed_gui_screenshots(artifacts_dir: Path, before: dict[str, str]) -> list[str]:
    changed: list[str] = []
    for rel, path in _iter_gui_image_files(artifacts_dir):
        hashed = _hash_regular_file_bounded(path, max_bytes=_MAX_GUI_IMAGE_BYTES)
        if hashed is None:
            continue
        if before.get(rel) != hashed[0]:
            changed.append(str(path))
    return changed


def _read_gui_capture_manifest(artifacts_dir: Path) -> dict | None:
    path = artifacts_dir / _GUI_CAPTURE_MANIFEST
    raw = _read_regular_file_bounded(path, max_bytes=_MAX_GUI_MANIFEST_BYTES)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    return data


def _write_gui_capture_manifest(
    artifacts_dir: Path,
    run: dict,
    ctx: dict,
    captures,
) -> None:
    scope = _gui_capture_scope(ctx)
    candidate_sha = run.get("current_sha")
    entries: dict[str, dict] = {}
    base = artifacts_dir.resolve()
    for raw in captures or []:
        try:
            path = Path(raw).resolve(strict=True)
        except (OSError, ValueError):
            continue
        if (
            not path.is_relative_to(base)
            or not path.is_file()
            or path.suffix.lower() not in _IMAGE_EXTS
        ):
            continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > _MAX_GUI_IMAGE_BYTES:
            raise OSError(f"GUI capture exceeds size limit ({st.st_size} > {_MAX_GUI_IMAGE_BYTES}): {path}")
        hashed = _hash_regular_file_bounded(path, max_bytes=_MAX_GUI_IMAGE_BYTES)
        if hashed is None:
            continue
        digest, size = hashed
        entries[path.relative_to(base).as_posix()] = {
            "sha256": digest,
            "size": size,
        }
    payload = {
        "schema_version": 1,
        "run_id": run.get("run_id"),
        "candidate_sha": candidate_sha,
        "verifier_scope": scope,
        "captures": dict(sorted(entries.items())),
    }
    _write_text_atomic(
        artifacts_dir / _GUI_CAPTURE_MANIFEST,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )


def _discover_scoped_gui_screenshots(
    reports_dir: Path, *, run: dict, ctx: dict, exclude_role_token: str | None = None,
) -> list[str]:
    if not isinstance(run, dict) or not isinstance(ctx, dict):
        return []
    candidate_sha = run.get("current_sha")
    if not isinstance(candidate_sha, str) or not candidate_sha:
        return []
    scope = _gui_capture_scope(ctx)
    base = reports_dir / "gui-artifacts"
    if base.is_symlink() or not base.is_dir():
        return []
    found: list[str] = []
    try:
        role_dirs = sorted(p for p in base.iterdir()
                           if p.name != exclude_role_token and not p.is_symlink() and p.is_dir())
    except OSError:
        return []
    for role_dir in role_dirs:
        manifest = _read_gui_capture_manifest(role_dir)
        if not manifest:
            continue
        if manifest.get("candidate_sha") != candidate_sha or manifest.get("verifier_scope") != scope:
            continue
        captures = manifest.get("captures")
        if not isinstance(captures, dict):
            continue
        role_base = role_dir.resolve()
        for rel, meta in sorted(captures.items()):
            if not isinstance(rel, str) or not isinstance(meta, dict):
                continue
            expected_size = meta.get("size")
            if expected_size is not None and (
                not isinstance(expected_size, int)
                or isinstance(expected_size, bool)
                or expected_size <= 0
                or expected_size > _MAX_GUI_IMAGE_BYTES
            ):
                continue
            rel_path = Path(rel)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                continue
            try:
                path = (role_dir / rel_path).resolve(strict=True)
            except (OSError, ValueError):
                continue
            if (
                not path.is_relative_to(role_base)
                or not path.is_file()
                or path.suffix.lower() not in _IMAGE_EXTS
            ):
                continue
            hashed = _hash_regular_file_bounded(path, max_bytes=_MAX_GUI_IMAGE_BYTES)
            if hashed is None:
                continue
            digest, size = hashed
            if digest != meta.get("sha256"):
                continue
            if expected_size is not None and size != expected_size:
                continue
            path_str = str(path)
            if path_str not in found:
                found.append(path_str)
    return sorted(found)


def capture_digest(rows, artifacts_dir):
    """Bind GUI screenshots and non-GUI evidence files to the verified results."""
    digest = hashlib.sha256()
    for row in rows:
        if row.get("status") != "passed":
            continue
        needs_image = row.get("mode") not in ("automated_test", "code_review", "document_review")
        found = False
        for ref in row.get("evidence", []):
            if not isinstance(ref, str) or "://" in ref:
                continue
            ref = ref.strip()
            path = (artifacts_dir / ref).resolve()
            if needs_image and path.suffix.lower() not in _IMAGE_EXTS:
                continue
            if path.is_relative_to(artifacts_dir.resolve()) and (path.exists() or path.suffix.lower() in _IMAGE_EXTS):
                hashed = _hash_regular_file_bounded(path, max_bytes=_MAX_GUI_IMAGE_BYTES)
                if hashed is None:
                    return None
                digest.update(bytes.fromhex(hashed[0]))
                found = True
        if not found:
            return None
    return digest.hexdigest()


def _verify_gui_evidence_files(cases: list[dict], artifacts_dir: Path) -> list[str]:
    """Ensure local screenshot/artifact references cited by passed cases actually exist and are non-empty."""
    errors: list[str] = []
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
            is_img = low.endswith(_IMAGE_EXTS)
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
        _pkg()._verifier_schema_hint(),
    ])
    return "\n".join(lines)


def _background_scope_current(ctx) -> bool:
    """Whether recorded gui-background state belongs to the current verifier scope.

    Background completion/failure flags are scope-bound evidence: state left
    by a discarded old-scope background result must not skip (or fail) the
    live tier under a new scope. Legacy unscoped contexts keep old behavior.
    """
    if not verifier_scope_required(ctx):
        return True
    return ctx.get("gui_background_scope") == verifier_scope_id(ctx)


def gui_background_owner(ctx) -> str | None:
    """Role that produced the singleton background evidence, if identifiable.

    New completions stamp `gui_background_role`. For legacy contexts without
    the stamp, infer it only when exactly one background result is recorded;
    with several background roles the evidence cannot be attributed safely.
    """
    owner = ctx.get("gui_background_role")
    if isinstance(owner, str) and owner:
        return owner
    specs = {s.get("role"): s for s in (ctx.get("verification_specs") or []) if isinstance(s, dict)}
    owners = []
    for role, result in (ctx.get("verification_results") or {}).items():
        spec = specs.get(role) or {}
        if spec.get("strategy") == "gui-background" or (
            isinstance(result, dict) and result.get("gui_mode") == "background"
        ):
            owners.append(role)
    return owners[0] if len(owners) == 1 else None


def clear_gui_background_state(ctx) -> None:
    ctx.update(gui_background_completed=False, gui_background_scope=None,
               gui_background_role=None,
               gui_background_failed=False, gui_background_results_path=None,
               gui_background_plan_source=None, gui_background_plan_digest=None,
               gui_passed_cases={}, gui_deferred_cases=[])


def discard_stale_gui_background_state(ctx) -> None:
    if not _background_scope_current(ctx):
        clear_gui_background_state(ctx)


def background_failure_blocks_live(ctx, spec=None, *, plan_src=None, repo_root=None, gui_cfg=None) -> bool:
    if ctx.get("gui_background_failed") and _background_scope_current(ctx):
        if spec is None or _background_plan_matches_live(
            ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        ):
            return True
    results = ctx.get("verification_results") or {}
    for spec in ctx.get("verification_specs") or []:
        if spec.get("strategy") != "gui-background" or not spec.get("required", True):
            continue
        result = results.get(spec["role"])
        if not isinstance(result, dict) or result.get("verdict") != "fail" or not verification_result_current(ctx, result):
            continue
        if "gui_failed_cases" in result:
            if result["gui_failed_cases"]:
                return True
        elif result.get("gui_mode") == "background" and any(
            isinstance(finding, str) and finding.startswith("gui_cases_failed:")
            for finding in result.get("findings") or []
        ):
            # Older scoped results stored the deterministic failure marker only in findings.
            return True
    return False


def _load_validated_background_results(ctx: dict, *, current_sha: str | None = None) -> tuple[dict, dict | None] | None:
    """Validate persisted background results against candidate SHA, scope, owner, and case contracts."""
    results_path = ctx.get("gui_background_results_path")
    if not isinstance(results_path, str) or not results_path.strip():
        return None
    raw = _read_regular_file_bounded(Path(results_path), max_bytes=_MAX_GUI_RESULTS_BYTES)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    revision = data.get("revision")
    if not isinstance(revision, str) or not revision:
        return None
    expected_sha = (
        current_sha
        or (ctx.get("merge_candidate") or {}).get("candidate_sha")
        or ctx.get("gui_bound_plan_sha")
    )
    if expected_sha is not None and revision != expected_sha:
        return None
    cases = data.get("cases")
    if not isinstance(cases, list) or not all(isinstance(row, dict) for row in cases):
        return None

    owner = gui_background_owner(ctx)
    owner_result = (ctx.get("verification_results") or {}).get(owner) if owner else None
    if owner_result is not None:
        if (
            not isinstance(owner_result, dict)
            or not verification_result_current(ctx, owner_result)
            or owner_result.get("verdict") != "pass"
            or owner_result.get("gui_failed_cases")
        ):
            return None
        if expected_sha is not None and owner_result.get("checked_sha") != expected_sha:
            return None

    passed_cases = ctx.get("gui_passed_cases")
    if passed_cases is None:
        passed_cases = {}
    if not isinstance(passed_cases, dict):
        return None

    bound_plan: dict | None = None
    plans = ctx.get("gui_bound_acceptance_plans")
    if isinstance(plans, dict):
        entry = plans.get(owner) if owner is not None else None
        bound_path = entry.get("path") if isinstance(entry, dict) and entry.get("sha") == revision else None
    else:
        bound_path = (
            ctx.get("gui_bound_acceptance_plan_path")
            if ctx.get("gui_bound_plan_sha") == revision else None
        )
    if isinstance(bound_path, str) and bound_path:
        plan_raw = _read_regular_file_bounded(Path(bound_path), max_bytes=_MAX_GUI_RESULTS_BYTES)
        if plan_raw is None:
            return None
        try:
            loaded_plan = json.loads(plan_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(loaded_plan, dict) or not isinstance(loaded_plan.get("cases"), list):
            return None
        bound_plan = loaded_plan
        for key in ("artifact_id", "plan_id", "task_id"):
            if bound_plan.get(key) is not None and data.get(key) != bound_plan.get(key):
                return None

    file_cases_by_id = {
        row["id"]: row for row in cases if isinstance(row.get("id"), str) and row["id"]
    }
    plan_cases_by_id = (
        {
            c["id"]: c
            for c in bound_plan["cases"]
            if isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"]
        }
        if bound_plan is not None
        else None
    )
    for cid, cached_row in passed_cases.items():
        if not isinstance(cid, str) or not isinstance(cached_row, dict):
            return None
        file_row = file_cases_by_id.get(cid)
        if file_row is None or file_row.get("status") != "passed":
            return None
        if file_row.get("revision") != revision:
            return None
        if bound_plan is not None and bound_plan.get("artifact_id") is not None:
            if file_row.get("artifact_id") != bound_plan.get("artifact_id"):
                return None
        cached_artifact = cached_row.get("artifact_id")
        if cached_artifact is not None and file_row.get("artifact_id") != cached_artifact:
            return None
        cached_contract = cached_row.get("contract_sha256")
        file_contract = file_row.get("contract_sha256")
        if cached_contract is not None or file_contract is not None:
            if not cached_contract or file_contract != cached_contract:
                return None
        if plan_cases_by_id is not None:
            pcase = plan_cases_by_id.get(cid)
            if pcase is None:
                return None
            for field in ("owner", "mode"):
                if pcase.get(field) is not None and file_row.get(field) != pcase.get(field):
                    return None
    return data, bound_plan


def reuse_background_cases(
    ctx, spec, *, current_sha: str | None = None, plan_src=None, repo_root=None, gui_cfg=None,
):
    if not (
        spec.get("strategy") == "gui-live"
        and spec.get("only_unresolved", True)
        and not (ctx.get("merge_candidate") and spec.get("required", True))
        and _background_scope_current(ctx)
        and _background_plan_matches_live(
            ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        )
    ):
        return False
    return _load_validated_background_results(ctx, current_sha=current_sha) is not None


def skip_live_after_background(
    ctx, spec, *, current_sha: str | None = None, plan_src=None, repo_root=None, gui_cfg=None,
):
    if not (
        spec.get("strategy") == "gui-live"
        and spec.get("only_unresolved", True)
        and not (ctx.get("merge_candidate") and spec.get("required", True))
        and _background_scope_current(ctx)
        and _background_plan_matches_live(
            ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        )
        and ctx.get("gui_background_completed") is True
        and not ctx.get("gui_deferred_cases")
    ):
        return False
    loaded = _load_validated_background_results(ctx, current_sha=current_sha)
    if loaded is None:
        return False
    _data, bound_plan = loaded
    passed_cases = ctx.get("gui_passed_cases")
    if not isinstance(passed_cases, dict) or not passed_cases:
        return False
    if bound_plan is not None:
        required_ids = [
            c["id"]
            for c in bound_plan["cases"]
            if isinstance(c, dict) and isinstance(c.get("id"), str) and c.get("required", True) is not False
        ]
        if any(cid not in passed_cases for cid in required_ids):
            return False
    return True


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
    safe_role = gui_backends.gui_role_token(role)
    discard_stale_gui_background_state(ctx)
    task = verifier_task(ctx)
    repo_root = Path(run["repo_root"])
    run_dir = config.state_dir / "runs" / run_id
    reports_dir = run_dir / "reports"
    logs_dir = run_dir / "logs"
    artifacts_dir = reports_dir / "gui-artifacts" / safe_role
    for d in (reports_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)

    report_path = reports_dir / f"gui-{safe_role}-report.md"
    tier_results_path = reports_dir / f"gui-{safe_role}-acceptance-results.json"
    checked_results_path = reports_dir / f"gui-{safe_role}-checked-acceptance-results.json"
    shared_unified_path = (
        reports_dir / "acceptance-results.json"
        if role == strategy == "gui-live"
        else None
    )

    try:
        profile = _pkg().repo_profile.load_run_profile(config, repo_root, ctx)
    except (ValueError, OSError):
        profile = None
    gui_cfg = (profile or {}).get("gui_test") if isinstance((profile or {}).get("gui_test"), dict) else {}
    resolved_plan_src = _pkg()._resolve_gui_plan_source(repo_root, ctx, spec, gui_cfg)
    plan_source_key = str(resolved_plan_src.resolve()) if resolved_plan_src is not None else None
    plan_source_digest = None
    if resolved_plan_src is not None:
        hashed_plan = _hash_regular_file_bounded(resolved_plan_src, max_bytes=_MAX_GUI_RESULTS_BYTES)
        if hashed_plan is not None:
            plan_source_digest = hashed_plan[0]

    # Tier 2 auto-skip: if Tier 1 (`gui-background`) already found a product failure, skip live screen interruption so FIX_LOOP/GATING runs immediately.
    if mode == "live" and background_failure_blocks_live(
        ctx, spec, plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
    ):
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
    # Capture the decision once: background evidence checked again later
    # (e.g. when merging passed cases) may have vanished in between, and a
    # live dispatch decided here must not fall through without lease held.
    live_skip = mode == "live" and skip_live_after_background(
        ctx, spec, current_sha=run["current_sha"],
        plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
    )
    if live_skip:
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

    if mode == "background" and gui_background_owner(ctx) == role:
        # Only the role that produced the recorded background evidence may
        # invalidate it by re-running. Starting another background role must
        # not wipe the first role's evidence before producing a replacement.
        clear_gui_background_state(ctx)

    requested_backend = spec.get("backend") or gui_cfg.get("backend") or ("auto" if mode == "background" else "agent-desktop")
    plan_src = resolved_plan_src

    # Explicit operator approval gate before acquiring live foreground OS focus.
    if mode == "live" and not ctx.get("live_gui_authorized"):
        reusable = reuse_background_cases(
            ctx, spec, current_sha=run["current_sha"],
            plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        )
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
                    "deferred_cases": list(ctx.get("gui_deferred_cases") or []) if reusable else [],
                    "passed_background_cases": sorted((ctx.get("gui_passed_cases") or {}).keys()) if reusable else [],
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        return [], "paused_approval", "awaiting_live_gui_authorization"

    # The dispatcher may have skipped the foreground lease based on an
    # earlier background-skip check. If that evidence has since vanished
    # (live_skip is false here), never enter the live backend unleased:
    # retry so the dispatcher re-evaluates and acquires the lease first.
    # Callers that do not set the marker keep the legacy direct-call path.
    if mode == "live" and ctx.get("gui_live_foreground_lease_held") is False:
        return [], "retry", "gui_live_foreground_lease_required"

    backend, readiness, fallback_note = _pkg().gui_backends.resolve_gui_backend(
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
        b_code, b_timeout = _pkg().integrations.run_verification_command(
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
            artifact_id = _pkg().gui_backends.compute_artifact_id(art_target)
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
    cached_bound, cached_source = _role_bound_plan(ctx, role, run["current_sha"])
    if (
        cached_bound is not None
        and cached_bound.is_file()
        and cached_source == plan_source_key
    ):
        plan_src = cached_bound
    if plan_src is not None:
        bound_plan_path, bound_plan, contracts, plan_err = _pkg()._prepare_bound_acceptance_plan(
            config,
            plan_src=plan_src,
            run=run,
            default_owner=DEFAULT_GUI_OWNER,
            artifact_id=artifact_id,
            reports_dir=reports_dir,
            role=role,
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
            plans = ctx.get("gui_bound_acceptance_plans")
            plans = dict(plans) if isinstance(plans, dict) else {}
            plans[role] = {
                "path": str(bound_plan_path),
                "sha": run["current_sha"],
                "source": plan_source_key,
            }
            ctx["gui_bound_acceptance_plans"] = plans
        if bound_plan and not artifact_id:
            artifact_id = bound_plan.get("artifact_id")

    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return [], "no_candidate", None

    # The published path is stable, so clear it before each actual invocation.
    # A matching revision alone cannot distinguish output from a prior attempt.
    try:
        tier_results_path.unlink(missing_ok=True)
    except OSError as exc:
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [f"gui_acceptance_results_reset_failed:{exc}"],
            "checked_sha": run["current_sha"],
            "evidence": [],
            "unverified_items": [f"{role}:acceptance_results"],
            "next_action": "restore a writable GUI results path and re-run",
        }
        ctx["verification_results"] = results
        return [], "done", None

    step_name = f"verify:{role}"
    attempt = next_attempt_fn(conn, run_id, step_name)
    try:
        _reset_gui_artifacts(artifacts_dir)
        session = backend.prepare_session(
            config,
            run_id=run_id,
            role=role,
            attempt=attempt,
            mode=mode,
            run_dir=run_dir,
            artifacts_dir=artifacts_dir,
        )
    except OSError as exc:
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "blocked",
            "findings": [f"gui_session_prepare_failed:{exc}"],
            "checked_sha": run["current_sha"],
            "evidence": [],
            "unverified_items": [f"{role}:audit_log"],
            "next_action": "restore writable GUI session, artifact and audit log paths and re-run",
        }
        ctx["verification_results"] = results
        return [], "done", None

    isolated_env_cfg = gui_cfg.get("isolated_env") if isinstance(gui_cfg.get("isolated_env"), dict) else {}
    env_pairs: list[tuple[str, str]] = list(session.env_overrides)
    for k, v in isolated_env_cfg.items():
        env_pairs.append((str(k), str(v)))

    already_passed_map: dict[str, dict] = (
        dict(ctx.get("gui_passed_cases") or {})
        if reuse_background_cases(
            ctx, spec, current_sha=run["current_sha"],
            plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        )
        else {}
    )
    target_case_ids: list[str] | None = None
    if bound_plan:
        all_case_ids = [str(c["id"]) for c in (bound_plan.get("cases") or []) if isinstance(c, dict) and isinstance(c.get("id"), str)]
        if already_passed_map:
            deferred = [cid for cid in (ctx.get("gui_deferred_cases") or []) if cid in all_case_ids]
            remaining = [cid for cid in all_case_ids if cid not in already_passed_map]
            target_case_ids = list(dict.fromkeys([*deferred, *remaining]))
        else:
            target_case_ids = all_case_ids

    diff_bundle = _pkg()._capture_diff_bundle(config, run, {"use_jscpd": False}, run_dir)
    changed_files = diff_bundle["changed_files"]
    launch_cmd = spec.get("launch_cmd") or gui_cfg.get("launch_cmd")

    prompt = _pkg()._build_gui_verifier_prompt(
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

    before_snap = _pkg()._snapshot_worktree_files(repo_root)
    before_artifacts = _snapshot_gui_screenshots(artifacts_dir)
    frontmost_before = _pkg().gui_backends.probe_frontmost_app()

    started_at = int(now_fn())
    res = _pkg().run_cli(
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
    frontmost_after = _pkg().gui_backends.probe_frontmost_app()
    after_snap = _pkg()._snapshot_worktree_files(repo_root)
    attempt_records = [_pkg()._make_attempt_record(step_name, attempt, cand, started_at, finished_at, res)]

    if res.status in ("quota_429", "auth_error"):
        _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, finished_at)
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
    checked_results_written = False
    failed_case_ids: list[str] = []
    deferred_case_ids: list[str] = []
    passed_map: dict[str, dict] = {}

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
                tier_raw = _read_regular_file_bounded(
                    tier_results_path, max_bytes=_MAX_GUI_RESULTS_BYTES,
                )
                if tier_raw is None:
                    raise ValueError("acceptance results missing, unreadable, or too large")
                loaded_tier = json.loads(tier_raw.decode("utf-8"))
                if not isinstance(loaded_tier, dict) or not isinstance(loaded_tier.get("cases"), list):
                    raise ValueError("expected an object with a cases array")
                if not all(isinstance(row, dict) for row in loaded_tier["cases"]):
                    raise ValueError("expected case objects")
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                findings.append(f"gui_acceptance_results_invalid_json:{exc}")
                hard_unverified = True
            else:
                if loaded_tier.get("revision") == run["current_sha"]:
                    tier_data = loaded_tier
                else:
                    findings.append("acceptance_results_revision_mismatch")
                    hard_unverified = True
        else:
            findings.append(f"gui_acceptance_results_missing:{tier_results_path}")
            hard_unverified = True

        if tier_data is not None:
            tier_cases = tier_data["cases"]
            ev_errors = _pkg()._verify_gui_evidence_files(tier_cases, artifacts_dir)
            if ev_errors:
                hard_unverified = True
                findings.extend(ev_errors)
                unverified_items.append(f"{role}:missing_evidence")

            if mode == "background":
                passed_map = {}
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

                if not deferred_case_ids and not failed_case_ids:
                    # All required cases passed in Tier 1 -> run full acceptance-check immediately.
                    checked_results_path.write_text(
                        json.dumps(tier_data, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                    checked_results_written = True
                    rc_ac, ac_out, ac_err = _pkg().integrations.acceptance_check(
                        config,
                        str(bound_plan_path),
                        str(checked_results_path),
                    )
                    acceptance_check_ok = rc_ac == 0
                    if not acceptance_check_ok:
                        hard_unverified = True
                        findings.append(
                            f"acceptance_check_failed:{json.dumps((ac_out or {}).get('result') or ac_err[:300], ensure_ascii=False)}"
                        )
                        unverified_items.append(f"{role}:acceptance_check")
                elif failed_case_ids:
                    final_verdict = "fail"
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
                merged = _pkg()._merge_acceptance_results(
                    bound_plan,
                    already_passed_map,
                    tier_data,
                    current_sha=run["current_sha"],
                    artifact_id=artifact_id or str(bound_plan.get("artifact_id") or ""),
                )
                payload = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
                checked_results_path.write_text(payload, encoding="utf-8")
                if shared_unified_path is not None:
                    shared_unified_path.write_text(payload, encoding="utf-8")
                checked_results_written = True
                for row in merged.get("cases") or []:
                    if isinstance(row, dict) and row.get("status") == "failed":
                        failed_case_ids.append(str(row.get("id")))
                rc_ac, ac_out, ac_err = _pkg().integrations.acceptance_check(
                    config,
                    str(bound_plan_path),
                    str(checked_results_path),
                )
                acceptance_check_ok = rc_ac == 0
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

    if not hard_unverified:
        try:
            captured_screenshots = _changed_gui_screenshots(artifacts_dir, before_artifacts)
            _write_gui_capture_manifest(artifacts_dir, run, ctx, captured_screenshots)
        except OSError as exc:
            hard_unverified = True
            findings.append(f"gui_capture_manifest_failed:{exc}")
            unverified_items.append(f"{role}:capture_manifest")

    if hard_unverified:
        final_verdict = "fail" if failed_case_ids else "unverified"

    if mode == "background" and bound_plan_path and bound_plan and tier_data is not None:
        if not hard_unverified:
            ctx["gui_background_completed"] = True
            ctx["gui_background_role"] = role
            ctx["gui_background_scope"] = verifier_scope_id(ctx) if verifier_scope_required(ctx) else None
            ctx["gui_background_failed"] = bool(failed_case_ids)
            ctx["gui_background_results_path"] = str(tier_results_path)
            ctx["gui_background_plan_source"] = plan_source_key
            ctx["gui_background_plan_digest"] = plan_source_digest
            ctx["gui_passed_cases"] = passed_map
            ctx["gui_deferred_cases"] = deferred_case_ids
        elif failed_case_ids:
            ctx["gui_background_completed"] = False
            ctx["gui_background_role"] = role
            ctx["gui_background_scope"] = verifier_scope_id(ctx) if verifier_scope_required(ctx) else None
            ctx["gui_background_failed"] = True
            ctx["gui_background_results_path"] = str(tier_results_path)
            ctx["gui_background_plan_source"] = plan_source_key
            ctx["gui_background_plan_digest"] = plan_source_digest
            ctx["gui_passed_cases"] = passed_map
            ctx["gui_deferred_cases"] = deferred_case_ids

    for ev_path in (
        report_path,
        session.audit_log_path,
        tier_results_path if tier_results_path.is_file() else None,
        checked_results_path if checked_results_written else None,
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
    if mode == "background":
        results[role]["gui_failed_cases"] = failed_case_ids
    if (mode == "background" and final_verdict == "pass" and acceptance_check_ok is True
            and artifact_rel and gui_backends.trace_supports_receipt(
                trace_audit.raw_events, backend.name, bound_plan["cases"])
            and out.get("checked_sha") == run["current_sha"] and not unverified_items):
        # Stored by the verifier, never taken from model-supplied proof fields.
        result_bytes = _read_regular_file_bounded(tier_results_path, max_bytes=_MAX_GUI_RESULTS_BYTES)
        trace_hash = _hash_regular_file_bounded(session.audit_log_path, max_bytes=_MAX_GUI_RESULTS_BYTES)
        if result_bytes is not None and trace_hash is not None:
            results[role]["gui_receipt"] = {
                "artifact_id": artifact_id, "target_surface": bound_plan.get("target_surface"),
                "results_sha256": hashlib.sha256(result_bytes).hexdigest(),
                "captures_sha256": capture_digest(tier_data["cases"], artifacts_dir),
                "trace_sha256": trace_hash[0],
                "attempt": attempt,
            }
    results[role] = stamp_verifier_result(ctx, results[role])
    ctx["verification_results"] = results
    return attempt_records, "done", None
