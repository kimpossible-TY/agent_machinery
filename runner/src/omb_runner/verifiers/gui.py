"""GUI verification strategies (`gui-background`, `gui-live`, `gui-external`)."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import os
import stat
import tempfile
import sys
import time

from ..adapters import CliRequest
from ..capacity import workload
from ..atomic_write import write_bytes_atomic
from ..catalog_schema import write_json_atomic
from ..config import RunnerConfig
from ..preflight import (stamp_verifier_result, verification_result_current, verifier_scope_id,
                         verifier_scope_required, verifier_task)
from .common import load_verifier_profile, _write_text_atomic
from .common import capture_review_diff, _matches_revision, gui_attempt_status
from .. import gui_backends, store
from .gui_plan import (
    background_plan_matches_live,
    live_plan_source,
    plan_digest_from_bytes,
    plan_matches_background,
    plan_source_digest,
    read_plan_bytes,
    required_case_ids_from_plan,
    required_case_ids_from_plan_data,
    resolve_gui_plan_source,
)

def _pkg():
    return sys.modules[__package__]

GUI_LIVE_LEASE_REQUIRED = "gui_live_foreground_lease_required"


def check_gui_results_snapshot(config, plan_path, data, *, directory=None):
    """Pass the checked bytes to acceptance-check through a private snapshot."""
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        snapshot = Path(tmp) / "results.json"
        snapshot.write_bytes(data)
        return _pkg().integrations.acceptance_check(config, str(plan_path), str(snapshot))


def check_external_gui_results(config, plan_path, results_path, *, revision):
    data = _read_regular_file_bounded(Path(results_path), max_bytes=_MAX_GUI_RESULTS_BYTES)
    if data is None:
        return None, "acceptance_results_unreadable"
    try:
        report = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "acceptance_results_invalid_json"
    if not isinstance(report, dict) or report.get("revision") != revision:
        return None, "acceptance_results_revision_mismatch"
    rc, checked, _ = check_gui_results_snapshot(config, plan_path, data)
    return checked, "acceptance_check_failed" if rc else None


def _check_gui_output(config, plan_path, report_path):
    raw = _read_regular_file_bounded(report_path, max_bytes=_MAX_GUI_RESULTS_BYTES)
    if raw is None:
        return 1, None, "acceptance_results_unreadable"
    return check_gui_results_snapshot(config, plan_path, raw, directory=report_path.parent)


def _run_gui_external(
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    role = spec["role"]
    approved_plan_error = _validate_approved_plan_origin(
        ctx, approval_path=ctx.get("acceptance_plan_path"),
        current_sha=run["current_sha"])
    if approved_plan_error:
        return _pkg()._blocked_plan_result(
            ctx, role, run,
            [f"gui_approved_plan_identity_invalid:{approved_plan_error}"])
    if ctx.get("merge_candidate") and spec.get("required", True):
        # Only the independent, base-scoped check can satisfy an external merge role.
        check = ctx.get("merge_gui", {}).get(role)
        if check and check.get("verdict") == "pass":
            ctx["verification_results"][role] = check
            return [], "done", None
        return [], "paused_approval", "awaiting_external_gui_verification"
    ap = ctx.get("acceptance_plan_path")
    ar = ctx.get("acceptance_results_path")

    if ap and ar and Path(ap).is_file():
        _, reason = check_external_gui_results(config, ap, ar, revision=run["current_sha"])
        approved_plan_error = _validate_approved_plan_origin(
            ctx, approval_path=ctx.get("acceptance_plan_path"),
            current_sha=run["current_sha"])
        if approved_plan_error:
            return _pkg()._blocked_plan_result(
                ctx, role, run,
                [f"gui_approved_plan_identity_invalid:{approved_plan_error}"])
        if reason is None:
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
    write_json_atomic(handoff_file, {
        "run_id": run["run_id"],
        "task_id": run["task_id"],
        "repo_root": run["repo_root"],
        "current_sha": run["current_sha"],
        "role": role,
        "resources": spec.get("resources", []),
        "acceptance_plan_path": ap,
    })
    return [], "paused_approval", "awaiting_external_gui_verification"

_safe_gui_token = gui_backends.gui_role_token


def _resolve_gui_plan_source(repo_root: Path, ctx: dict, spec: dict, gui_cfg: dict) -> Path | None:
    # Confinement is enforced in gui_plan before any plan bytes are read;
    # ValueError marks an invalid (escaping) path, distinct from unspecified.
    return resolve_gui_plan_source(repo_root, ctx, spec, gui_cfg)


def _plan_source_digest(path) -> str | None:
    return plan_source_digest(Path(path) if path is not None else None)


def _background_plan_matches_live(ctx, spec, *, plan_src=None, repo_root=None, gui_cfg=None) -> bool:
    return background_plan_matches_live(
        ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg)


_GUI_HANDOFFS_KEY = "gui_background_handoffs"
_NO_LIVE_SOURCE = object()


def _nonempty_str(value):
    return isinstance(value, str) and bool(value)


def _scoped_handoff_records(ctx):
    raw = (ctx or {}).get(_GUI_HANDOFFS_KEY)
    if isinstance(raw, dict):
        return [record for record in raw.values() if isinstance(record, dict)]
    return []


def _legacy_handoff_record(ctx):
    ctx = ctx or {}
    return {
        "legacy": True,
        "role": None,
        "plan_source": ctx.get("gui_background_plan_source"),
        "plan_digest": ctx.get("gui_background_plan_digest"),
        "completed": bool(ctx.get("gui_background_completed")),
        "results_path": ctx.get("gui_background_results_path"),
        "passed_cases": dict(ctx.get("gui_passed_cases") or {}),
        "deferred_cases": list(ctx.get("gui_deferred_cases") or []),
        "target_roles": None,
    }


def _legacy_record_is_actual(record):
    """True only when legacy context actually carries background history.

    A bare legacy record synthesized for a standalone ad-hoc live run has no
    background completion, plan, evidence, or deferred obligations. It must
    not be mistaken for a real background handoff.
    """
    return bool(
        record.get("completed")
        or _nonempty_str(record.get("plan_source"))
        or _nonempty_str(record.get("plan_digest"))
        or record.get("results_path")
        or record.get("passed_cases")
        or record.get("deferred_cases")
    )


def _explicit_live_plan_source(ctx, spec, *, plan_src, repo_root, gui_cfg):
    if plan_src is not None:
        return Path(plan_src)
    return resolve_gui_plan_source(repo_root, ctx or {}, spec or {}, gui_cfg or {})


def _same_path(left, right):
    if left is None or right is None:
        return False
    try:
        return Path(left).resolve() == Path(right).resolve()
    except (OSError, RuntimeError, ValueError):
        return str(left) == str(right)


def _expected_bound_sha(ctx, current_sha=None):
    """Return the revision that a bound plan must match, or None if unstated.

    An explicit unknown/cleared revision stamp fails closed rather than
    guessing, so stale bound path identities cannot be accepted.
    """
    ctx = ctx or {}
    if _nonempty_str(current_sha):
        return current_sha
    if "gui_bound_plan_sha" in ctx:
        ctx_sha = ctx.get("gui_bound_plan_sha")
        return ctx_sha if _nonempty_str(ctx_sha) else False
    return None


def _registry_confirms_bound_identity(
        ctx, *, source, digest, sha, path, bound_digest):
    if not (
        _nonempty_str(source)
        and _nonempty_str(digest)
        and _nonempty_str(sha)
        and _nonempty_str(bound_digest)
    ):
        return False
    registry = (ctx or {}).get("gui_bound_acceptance_plans")
    if not isinstance(registry, dict):
        return False
    entry = registry.get(_bound_plan_cache_key(source, digest, sha))
    if not isinstance(entry, dict):
        return False
    if (
        entry.get("source") != source
        or entry.get("digest") != digest
        or entry.get("sha") != sha
        or entry.get("bound_sha256") != bound_digest
        or not _same_path(entry.get("path"), path)
    ):
        return False
    for other in registry.values():
        if not isinstance(other, dict):
            continue
        if not _nonempty_str(other.get("path")):
            continue
        if not _same_path(other.get("path"), path):
            continue
        if (
            other.get("source") != source
            or other.get("digest") != digest
            or other.get("sha") != sha
            or other.get("bound_sha256") != bound_digest
        ):
            return False
    return True


def _legacy_bound_identity(ctx, *, source, digest, path, expected_sha):
    registry = (ctx or {}).get("gui_bound_acceptance_plans")
    if not isinstance(registry, dict):
        return None
    entries = [
        entry for entry in registry.values()
        if isinstance(entry, dict)
        and _nonempty_str(entry.get("path"))
        and _same_path(entry.get("path"), path)
    ]
    matches = [
        entry for entry in entries
        if entry.get("source") == source and entry.get("digest") == digest
    ]
    if expected_sha:
        matches = [entry for entry in matches if entry.get("sha") == expected_sha]
    if len(matches) != 1:
        return None
    entry = matches[0]
    if not (_nonempty_str(entry.get("sha"))
            and _nonempty_str(entry.get("bound_sha256"))):
        return None
    for other in entries:
        if other is entry:
            continue
        if (
            other.get("source") != entry.get("source")
            or other.get("digest") != entry.get("digest")
            or other.get("sha") != entry.get("sha")
            or other.get("bound_sha256") != entry.get("bound_sha256")
        ):
            return None
    actual = plan_source_digest(Path(path))
    if actual is None or actual != entry.get("bound_sha256"):
        return None
    return entry


def _record_matches_bound_plan(record, ctx, live_source, *, current_sha=None):
    bg_source = record.get("plan_source")
    bg_digest = record.get("plan_digest")
    if not (_nonempty_str(bg_source) and _nonempty_str(bg_digest)):
        return False
    # The original source is the provenance anchor: a changed or missing
    # source must not be salvaged by pointing live at the old bound copy.
    if plan_source_digest(Path(bg_source)) != bg_digest:
        return False
    expected_sha = _expected_bound_sha(ctx, current_sha)
    if expected_sha is False:
        return False
    has_explicit_bound = any(
        key in record
        for key in ("plan_bound_path", "plan_bound_digest", "plan_bound_sha"))
    if has_explicit_bound:
        bound_path = record.get("plan_bound_path")
        bound_digest = record.get("plan_bound_digest")
        bound_sha = record.get("plan_bound_sha")
        if not (
            _nonempty_str(bound_path)
            and _nonempty_str(bound_digest)
            and _nonempty_str(bound_sha)
        ):
            return False
        if not _same_path(live_source, bound_path):
            return False
        if expected_sha is not None and bound_sha != expected_sha:
            return False
        actual = plan_source_digest(Path(live_source))
        if actual is None or actual != bound_digest:
            return False
        return _registry_confirms_bound_identity(
            ctx,
            source=bg_source,
            digest=bg_digest,
            sha=bound_sha,
            path=live_source,
            bound_digest=bound_digest,
        )
    entry = _legacy_bound_identity(
        ctx,
        source=bg_source,
        digest=bg_digest,
        path=live_source,
        expected_sha=expected_sha,
    )
    return entry is not None


def _record_matches_source(
        record, ctx, live_source, *, scoped, current_sha=None):
    bg_source = record.get("plan_source")
    bg_digest = record.get("plan_digest")
    if live_source is _NO_LIVE_SOURCE:
        return False
    if live_source is None:
        if bg_source is not None:
            return False
        if scoped:
            return bg_digest is None
        if _nonempty_str((ctx or {}).get("gui_bound_acceptance_plan_path")):
            return False
        return bg_digest is None
    if (
        _nonempty_str(bg_source)
        and str(live_source) == bg_source
        and _nonempty_str(bg_digest)
        and plan_source_digest(live_source) == bg_digest
    ):
        return True
    return _record_matches_bound_plan(
        record, ctx, live_source, current_sha=current_sha)


def _record_owned_for_role(record, role, *, scoped):
    if not scoped:
        return True
    targets = record.get("target_roles")
    if isinstance(targets, list) and targets and role not in targets:
        return False
    return True


def _pending_live_specs(ctx):
    results = (ctx or {}).get("verification_results") or {}
    return [
        spec for spec in ((ctx or {}).get("verification_specs") or [])
        if isinstance(spec, dict)
        and spec.get("strategy") == "gui-live"
        and spec.get("role") not in results
    ]


def _matching_pending_gui_live_roles(ctx, repo_root, gui_cfg, *, source, digest):
    roles = []
    for spec in _pending_live_specs(ctx):
        role = spec.get("role")
        if not isinstance(role, str):
            continue
        if plan_matches_background(
                ctx, spec, background_source=source, background_digest=digest,
                repo_root=repo_root, gui_cfg=gui_cfg):
            roles.append(role)
    return roles


def _spec_matches_record(
        record, ctx, spec, repo_root, gui_cfg, *, current_sha=None):
    try:
        explicit_source = _explicit_live_plan_source(
            ctx, spec, plan_src=None, repo_root=repo_root, gui_cfg=gui_cfg)
    except ValueError:
        return False
    scoped = not record.get("legacy")
    targets = record.get("target_roles")
    role = spec.get("role")
    if not _record_owned_for_role(record, role, scoped=scoped):
        return False
    owned = scoped and isinstance(targets, list) and role in targets
    if explicit_source is not None:
        live_source = explicit_source
    elif owned or (scoped and len(_scoped_handoff_records(ctx)) == 1
                   and not (isinstance(targets, list) and targets)) or not scoped:
        live_source = (
            Path(record["plan_source"])
            if _nonempty_str(record.get("plan_source")) else None)
    else:
        live_source = _NO_LIVE_SOURCE
    if _record_matches_source(
            record, ctx, live_source, scoped=scoped, current_sha=current_sha):
        return True
    background_source = record.get("plan_source")
    return (
        live_source is not _NO_LIVE_SOURCE
        and live_source is not None
        and _nonempty_str(background_source)
        and str(live_source) == background_source
        and not (isinstance(targets, list) and targets)
    )


def _record_has_pending_owner(
        record, ctx, *, exclude_role, repo_root, gui_cfg, current_sha=None):
    pending = _pending_live_specs(ctx)
    targets = record.get("target_roles")
    if isinstance(targets, list):
        for spec in pending:
            if spec.get("role") != exclude_role and spec.get("role") in targets:
                return True
    for spec in pending:
        if spec.get("role") == exclude_role:
            continue
        if _spec_matches_record(
                record, ctx, spec, repo_root, gui_cfg,
                current_sha=current_sha):
            return True
    return False


def _record_settled(record, ctx):
    targets = record.get("target_roles")
    if isinstance(targets, list) and targets:
        results = (ctx or {}).get("verification_results") or {}
        return any(role in results for role in targets)
    return False


def _unique_case_ids(values):
    ordered = []
    seen = set()
    for value in values:
        key = str(value)
        if key not in seen:
            ordered.append(value)
            seen.add(key)
    return ordered


def _handoff_identity(record):
    return tuple(value if isinstance(value, str) else None for value in (
        record.get("plan_source"), record.get("plan_digest"),
        record.get("plan_bound_digest"), record.get("plan_bound_sha"),
    ))


def _live_handoff_view(
        ctx, spec, *, plan_src=None, repo_root=None, gui_cfg=None,
        current_sha=None):
    """Return one explicit live handoff decision plus its attributed evidence.

    Decisions are deliberately fail-closed and deterministic:
    - ``none``: no actual/applicable background record exists for this live
      role (standalone ad-hoc live remains usable).
    - ``unique``: exactly one compatible background handoff applies, so its
      evidence and deferred cases may be used.
    - ``ambiguous``: multiple background records apply to the same live role
      and no single safe inheritance exists; callers must reject before pass.
    - ``incompatible``: pending deferred cases exist but their plan/source or
      role binding no longer matches the live plan; callers must not drop them.
    """
    ctx = ctx or {}
    spec = spec or {}
    role = spec.get("role")
    scoped_records = _scoped_handoff_records(ctx)
    scoped = bool(scoped_records)
    if scoped:
        records = scoped_records
    else:
        legacy_record = _legacy_handoff_record(ctx)
        records = [legacy_record] if _legacy_record_is_actual(legacy_record) else []
    try:
        explicit_source = _explicit_live_plan_source(
            ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg)
    except ValueError:
        return {
            "invalid": True,
            "decision": "invalid",
            "ambiguous": False,
            "ambiguity_reason": None,
            "matches_background": False,
            "background_completed": False,
            "selected_record": None,
            "background_source_record": None,
            "owned_record": None,
            "passed_cases": {},
            "deferred_cases": [],
            "mismatch_deferred": [],
            "without_plan_deferred": [],
        }
    owned_records = []
    matching_records = []
    for record in records:
        targets = record.get("target_roles")
        owned = scoped and isinstance(targets, list) and role in targets
        applicable = _record_owned_for_role(record, role, scoped=scoped)
        inherit = (
            not scoped
            or owned
            or (scoped and len(records) == 1
                and not (isinstance(targets, list) and targets))
        )
        if not applicable:
            live_source = _NO_LIVE_SOURCE
        elif explicit_source is not None:
            live_source = explicit_source
        elif inherit:
            live_source = (
                Path(record["plan_source"])
                if _nonempty_str(record.get("plan_source")) else None)
        else:
            live_source = _NO_LIVE_SOURCE
        matches = _record_matches_source(
            record, ctx, live_source, scoped=scoped, current_sha=current_sha)
        if owned:
            owned_records.append((record, matches))
        if matches:
            matching_records.append((record, owned))

    matching_owned = [record for record, owned in matching_records if owned]
    if len(matching_owned) > 1:
        ambiguous_records = matching_owned
    elif not matching_owned and len(matching_records) > 1:
        ambiguous_records = [record for record, _ in matching_records]
    else:
        ambiguous_records = []

    owned_record = owned_records[0][0] if owned_records else None
    owned_mismatch = [record for record, matches in owned_records if not matches]

    if ambiguous_records and len({_handoff_identity(r) for r in ambiguous_records}) == 1:
        # A second role may independently cover the same bound plan. Only
        # completed, identical contracts can share the most recent receipt.
        source, digest, bound_digest, sha = _handoff_identity(ambiguous_records[0])
        if (all((source, digest, bound_digest, sha)) and all(
                record.get("completed") and not record.get("failed") and not record.get("deferred_cases")
                and record.get("role") in (ctx.get("verification_results") or {})
                for record in ambiguous_records)):
            latest = next((record for record in ambiguous_records
                           if record.get("role") == gui_background_owner(ctx)), None)
            if latest is not None:
                matching_owned = [latest]
                ambiguous_records = []
    if ambiguous_records:
        selected = None
        passed_cases = {}
        ambiguous_cases = _unique_case_ids(
            [cid for record in ambiguous_records
             for cid in (record.get("deferred_cases") or [])])
        deferred_cases = ambiguous_cases
        ambiguous_sources = sorted({
            str(record.get("plan_source"))
            if _nonempty_str(record.get("plan_source")) else "<no-plan>"
            for record in ambiguous_records
        })
        ambiguity_reason = (
            "gui_ambiguous_background_handoff:"
            f"plans={','.join(ambiguous_sources)}"
            + (f";deferred={','.join(str(cid) for cid in ambiguous_cases)}"
               if ambiguous_cases else "")
        )
    else:
        if matching_owned:
            selected = matching_owned[0]
        elif matching_records:
            selected = matching_records[0][0]
        else:
            selected = None
        passed_cases = dict(selected.get("passed_cases") or {}) if selected else {}
        deferred_cases = list(selected.get("deferred_cases") or []) if selected else []
        ambiguity_reason = None

    mismatch_deferred = []
    for record in owned_mismatch:
        mismatch_deferred.extend(record.get("deferred_cases") or [])
    matching_ids = {id(record) for record, _ in matching_records}
    owned_ids = {id(record) for record, _ in owned_records}
    for record in records:
        if id(record) in matching_ids or id(record) in owned_ids:
            continue
        record_deferred = list(record.get("deferred_cases") or [])
        if not record_deferred:
            continue
        if _record_settled(record, ctx):
            continue
        if _record_has_pending_owner(
                record, ctx, exclude_role=role, repo_root=repo_root, gui_cfg=gui_cfg,
                current_sha=current_sha):
            continue
        mismatch_deferred.extend(record_deferred)
    mismatch_deferred = _unique_case_ids(mismatch_deferred)
    without_plan_deferred = _unique_case_ids(
        [*deferred_cases, *mismatch_deferred])

    if ambiguous_records:
        decision = "ambiguous"
    elif mismatch_deferred:
        decision = "incompatible"
    elif selected is not None:
        decision = "unique"
    else:
        decision = "none"
    return {
        "invalid": False,
        "decision": decision,
        "ambiguous": decision == "ambiguous",
        "ambiguity_reason": ambiguity_reason,
        "matches_background": decision == "unique",
        "background_completed": bool(selected and selected.get("completed")),
        "selected_record": selected,
        "background_source_record": None if ambiguous_records else (selected or owned_record),
        "owned_record": owned_record,
        "passed_cases": passed_cases,
        "deferred_cases": deferred_cases,
        "mismatch_deferred": mismatch_deferred,
        "without_plan_deferred": without_plan_deferred,
    }


def _blocked_plan_result(ctx, role, run, findings, evidence=None):
    results = dict(ctx.get("verification_results") or {})
    results[role] = {
        "role": role,
        "verdict": "blocked",
        "findings": list(findings),
        "checked_sha": run["current_sha"],
        "evidence": list(evidence or []),
        "unverified_items": [f"{role}:acceptance_plan"],
        "next_action": "fix acceptance-plan.json schema/binding and re-run",
    }
    ctx["verification_results"] = results
    return [], "done", None


DEFAULT_GUI_OWNER = "omb-runner-gui"


def _prepare_bound_acceptance_plan(
    config: RunnerConfig,
    *,
    plan_src: Path,
    run: dict,
    default_owner: str,
    artifact_id: str | None,
    reports_dir: Path,
    plan_bytes: bytes | None = None,
    source_identity: str | Path | None = None,
) -> tuple[Path | None, dict | None, dict[str, str], str | None]:
    """Load and bind an acceptance plan to `current_sha` + `artifact_id`, returning contract hashes."""
    if plan_bytes is None:
        if not Path(plan_src).exists():
            return None, None, {}, f"acceptance_plan_not_found:{plan_src}"
        plan_bytes = _pkg().read_plan_bytes(Path(plan_src))
    if plan_bytes is None:
        return None, None, {}, f"acceptance_plan_unreadable:{plan_src}"
    try:
        raw_plan = json.loads(plan_bytes.decode("utf-8"))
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
        serialized = json.dumps(bound_plan, indent=2, ensure_ascii=False) + "\n"
        # Bind file identity to both the provenance source path and the bound
        # bytes: identical source content from distinct paths must not alias
        # in one report directory, while repeating the same request is stable.
        identity = source_identity if source_identity is not None else plan_src
        try:
            identity_str = str(Path(identity).resolve())
        except (OSError, RuntimeError, ValueError):
            identity_str = str(identity)
        name_digest = hashlib.sha256(
            identity_str.encode("utf-8") + b"\0" + serialized.encode("utf-8")
        ).hexdigest()[:16]
        effective_path = reports_dir / f"gui-bound-acceptance-plan-{name_digest}.json"
        write_bytes_atomic(effective_path, serialized.encode("utf-8"))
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
_MAX_GUI_RESULTS_BYTES = gui_backends.MAX_GUI_RESULTS_BYTES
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
        # Keep interrupted evidence outside all active capture directories.
        archive = artifacts_dir.parent.parent / "gui-attempt-history"
        if archive.is_symlink():
            raise OSError(f"unsafe GUI history directory: {archive}")
        archive.mkdir(mode=0o700, exist_ok=True)
        dest = Path(tempfile.mkdtemp(dir=archive))
        artifacts_dir.rename(dest / artifacts_dir.name)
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
        "role_token": artifacts_dir.name,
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
    verified_roles = {
        gui_backends.gui_role_token(role)
        for role, result in (ctx.get("verification_results") or {}).items()
        if isinstance(role, str) and isinstance(result, dict)
        and result.get("role") == role and result.get("verdict") == "pass"
        and result.get("checked_sha") == candidate_sha and verification_result_current(ctx, result)
    }
    for role_dir in role_dirs:
        if role_dir.name not in verified_roles:
            continue
        manifest = _read_gui_capture_manifest(role_dir)
        if not manifest:
            continue
        if (manifest.get("run_id") != run.get("run_id") or manifest.get("role_token") != role_dir.name
                or manifest.get("candidate_sha") != candidate_sha or manifest.get("verifier_scope") != scope):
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


def _path_signature(path: Path) -> tuple | None:
    try:
        if not path.is_file():
            return None
        st = path.stat()
        hashed = _hash_regular_file_bounded(path, max_bytes=_MAX_GUI_IMAGE_BYTES)
        if hashed is None:
            return None
        digest = hashed[0]
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, digest)


def _snapshot_files(root: Path) -> dict[str, tuple]:
    snapshot: dict[str, tuple] = {}
    if not root.is_dir():
        return snapshot
    try:
        candidates = sorted(root.rglob("*"))
    except OSError:
        return snapshot
    for path in candidates:
        try:
            if not path.is_file():
                continue
            resolved = str(path.resolve())
        except OSError:
            continue
        signature = _path_signature(path)
        if signature is not None:
            snapshot[resolved] = signature
    return snapshot


def _snapshot_gui_artifacts(reports_dir: Path) -> dict[str, tuple]:
    return _snapshot_files(reports_dir / "gui-artifacts")


def _is_fresh_artifact(before: dict[str, tuple], path: Path) -> bool:
    try:
        resolved = str(path.resolve())
    except OSError:
        return False
    signature = _path_signature(path)
    return signature is not None and before.get(resolved) != signature


def _set_aside_previous_output(path: Path, attempt: int) -> Path | None:
    """Move an older attempt's canonical output aside without deleting it."""
    if not path.is_file():
        return None
    target = path.with_name(f"{path.stem}.attempt-{attempt}.previous{path.suffix}")
    serial = 1
    while target.exists():
        target = path.with_name(f"{path.stem}.attempt-{attempt}.previous-{serial}{path.suffix}")
        serial += 1
    path.rename(target)
    return target


def _resolve_local_gui_evidence(ref: str, artifacts_dir: Path) -> tuple[Path | None, str | None]:
    """Resolve a local evidence reference inside `artifacts_dir`.

    Returns `(None, None)` for non-file references, `(None, reason)` for
    malformed or escaping local references, and `(resolved, None)` otherwise.
    """
    if "://" in ref:
        return None, None
    try:
        candidate = Path(ref)
        if not candidate.is_absolute():
            candidate = artifacts_dir / candidate
        root = artifacts_dir.resolve()
        resolved = candidate.resolve()
    except (OSError, ValueError):
        return None, "invalid"
    if not resolved.is_relative_to(root):
        return None, "outside"
    return resolved, None


def _verify_fresh_gui_evidence_files(
    cases: list[dict],
    artifacts_dir: Path,
    before: dict[str, tuple],
) -> list[str]:
    """Reject local evidence references that predate this verifier attempt."""
    errors: list[str] = []
    for row in cases:
        if not isinstance(row, dict) or row.get("status") != "passed":
            continue
        cid = str(row.get("id") or "unknown")
        ev_list = row.get("evidence")
        if not isinstance(ev_list, list):
            continue
        for ref in ev_list:
            if not isinstance(ref, str) or not ref.strip():
                continue
            ref_s = ref.strip()
            path, _ = _resolve_local_gui_evidence(ref_s, artifacts_dir)
            if path is None:
                continue
            try:
                if not path.is_file():
                    if str(path) in before:
                        errors.append(f"stale_gui_evidence_file:{cid}:{ref_s}")
                    continue
                if not path.stat().st_size:
                    continue
            except OSError:
                continue
            if not _is_fresh_artifact(before, path):
                errors.append(f"stale_gui_evidence_file:{cid}:{ref_s}")
    return errors


def capture_digest(rows, artifacts_dir):
    """Bind GUI screenshots and non-GUI evidence files to the verified results."""
    digest = hashlib.sha256()
    for row in rows:
        if not isinstance(row, dict) or row.get("status") != "passed":
            continue
        needs_image = row.get("mode") not in ("automated_test", "code_review", "document_review")
        ev_list = row.get("evidence")
        if not isinstance(ev_list, list):
            return None
        found = False
        for ref in ev_list:
            if not isinstance(ref, str) or not ref.strip():
                return None
            ref_s = ref.strip()
            if "://" in ref_s:
                continue
            if needs_image and Path(ref_s).suffix.lower() not in _IMAGE_EXTS:
                continue
            path, rejection = _resolve_local_gui_evidence(ref_s, artifacts_dir)
            if path is None:
                if rejection is None:
                    continue
                return None
            try:
                if not path.is_file() or path.stat().st_size <= 0:
                    return None
                hashed = _hash_regular_file_bounded(path, max_bytes=_MAX_GUI_IMAGE_BYTES)
                if not hashed:
                    return None
                digest.update(bytes.fromhex(hashed[0]))
            except (OSError, ValueError):
                return None
            found = True
        if not found:
            return None
    return digest.hexdigest()


def _verify_gui_evidence_files(cases: list[dict], artifacts_dir: Path) -> list[str]:
    """Ensure local evidence references cited by passed cases exist, are readable, and stay contained."""
    errors: list[str] = []
    for row in cases:
        if not isinstance(row, dict) or row.get("status") != "passed":
            continue
        cid = str(row.get("id") or "unknown")
        ev_list = row.get("evidence")
        if not isinstance(ev_list, list):
            errors.append(f"invalid_gui_evidence_file:{cid}:evidence")
            continue
        for ref in ev_list:
            if not isinstance(ref, str) or not ref.strip():
                errors.append(f"invalid_gui_evidence_file:{cid}:{ref!r}")
                continue
            ref_s = ref.strip()
            path, rejection = _resolve_local_gui_evidence(ref_s, artifacts_dir)
            if path is None:
                if rejection is None:
                    continue
                if rejection == "outside":
                    errors.append(f"outside_gui_evidence_file:{cid}:{ref_s}")
                else:
                    errors.append(f"unreadable_gui_evidence_file:{cid}:{ref_s}")
                continue
            try:
                if not path.is_file():
                    errors.append(f"missing_gui_evidence_file:{cid}:{ref_s}")
                    continue
                if path.stat().st_size <= 0:
                    errors.append(f"empty_gui_evidence_file:{cid}:{ref_s}")
                    continue
                with path.open("rb") as stream:
                    stream.read(1)
            except (OSError, ValueError):
                errors.append(f"unreadable_gui_evidence_file:{cid}:{ref_s}")
    return errors

def _validate_tier_results(plan: dict, results: dict) -> None:
    """Check the submitted identity and rows before indexing or reusing them."""
    for key in ("schema_version", "project_id", "plan_id", "task_id", "revision", "artifact_id"):
        if (key not in results or type(results[key]) is not type(plan.get(key))
                or results[key] != plan.get(key)):
            raise ValueError(f"acceptance_results_identity_mismatch:{key}")
    expected = {row["id"] for row in plan["cases"]}
    seen = set()
    for row in results["cases"]:
        case_id = row.get("id")
        if not isinstance(case_id, str) or case_id not in expected or case_id in seen:
            raise ValueError("invalid or duplicate acceptance case id")
        seen.add(case_id)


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
    if tier_results is None:
        raise ValueError("live acceptance results required")
    _validate_tier_results(bound_plan, tier_results)
    if tier_results["revision"] != current_sha or tier_results["artifact_id"] != artifact_id:
        raise ValueError("live acceptance results do not match the current build")
    for row in tier_results["cases"]:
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

    return {**tier_results, "cases": ordered}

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
        f"- Changed files ({len(changed_files)}): {', '.join(_pkg().escape_paths(changed_files[:30])) or '(working tree snapshot)'}",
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
    owner = gui_background_owner(ctx)
    owner_result = (ctx.get("verification_results") or {}).get(owner)
    if not _background_scope_current(ctx) or (
            owner_result is not None and not verification_result_current(ctx, owner_result)):
        clear_gui_background_state(ctx)
    records = ctx.get(_GUI_HANDOFFS_KEY)
    if isinstance(records, dict) and verifier_scope_required(ctx):
        scope = verifier_scope_id(ctx)
        ctx[_GUI_HANDOFFS_KEY] = {
            role: record for role, record in records.items()
            if (isinstance(record, dict) and record.get("verifier_scope") == scope
                and (role not in ctx.get("verification_results", {}) or verification_result_current(
                    ctx, ctx["verification_results"][role])))
        }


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
    expected_digest = ctx.get("handoff_results_sha256")
    if raw is None or (expected_digest is not None and hashlib.sha256(raw).hexdigest() != expected_digest):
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
    if ctx.get("handoff_bound_plan") is not None:
        bound_path = ctx["handoff_bound_plan"]
    elif isinstance(plans, dict):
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
    if len(file_cases_by_id) != len(cases):
        return None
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


def _verified_handoff(ctx, view, current_sha):
    record = view.get("selected_record")
    if not record or not record.get("completed") or record.get("failed"):
        return False
    if record.get("legacy"):
        if not _background_scope_current(ctx):
            return False
        owner = gui_background_owner(ctx)
    else:
        if verifier_scope_required(ctx) and record.get("verifier_scope") != verifier_scope_id(ctx):
            return False
        owner = record.get("role")
    # Unbound legacy lookups have no candidate to check. Never take that
    # compatibility path when dispatching a real run or resuming a merge.
    if current_sha is None and not ctx.get("merge_candidate") and not ctx.get("verification_results"):
        return True
    projected = {**ctx, "gui_background_role": owner, "gui_passed_cases": view["passed_cases"],
                 "gui_background_results_path": record.get("results_path"),
                 "handoff_bound_plan": record.get("plan_bound_path"),
                 "handoff_results_sha256": record.get("results_sha256")}
    return _load_validated_background_results(projected, current_sha=current_sha) is not None


def reuse_background_cases(
        ctx, spec, *, plan_src=None, repo_root=None, gui_cfg=None,
        current_sha=None):
    if not (spec.get("strategy") == "gui-live" and spec.get("only_unresolved", True)
            and not (ctx.get("merge_candidate") and spec.get("required", True))):
        return False
    if _validate_approved_plan_origin(
            ctx, approval_path=(ctx or {}).get("acceptance_plan_path"),
            current_sha=current_sha):
        return False
    view = _live_handoff_view(
        ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        current_sha=current_sha)
    return bool(view["decision"] == "unique" and view["matches_background"]
                and _verified_handoff(ctx, view, current_sha))


def _bound_plan_cache_key(source, digest, sha):
    return hashlib.sha256(
        f"{sha}\0{source}\0{digest}".encode("utf-8")).hexdigest()


def _lookup_bound_plan(ctx, source, digest, sha):
    registry = ctx.get("gui_bound_acceptance_plans")
    if not isinstance(registry, dict):
        return None
    record = registry.get(_bound_plan_cache_key(str(source), digest, sha))
    if not isinstance(record, dict):
        return None
    if (
        record.get("source") != str(source)
        or record.get("digest") != digest
        or record.get("sha") != sha
    ):
        return None
    path = record.get("path")
    if not isinstance(path, str) or not path:
        return None
    bound_path = Path(path)
    if not bound_path.is_file():
        return None
    expected_hash = record.get("bound_sha256")
    if not isinstance(expected_hash, str) or not expected_hash:
        return None
    data = _pkg().read_plan_bytes(bound_path)
    if data is None or hashlib.sha256(data).hexdigest() != expected_hash:
        return None
    return bound_path


def _register_bound_plan(ctx, *, source, digest, sha, bound_path):
    if source is None or not digest or not bound_path:
        return
    data = _pkg().read_plan_bytes(Path(bound_path))
    if data is None:
        return
    registry = ctx.get("gui_bound_acceptance_plans")
    registry = dict(registry) if isinstance(registry, dict) else {}
    registry[_bound_plan_cache_key(str(source), digest, sha)] = {
        "path": str(bound_path),
        "source": str(source),
        "digest": digest,
        "sha": sha,
        "bound_sha256": hashlib.sha256(data).hexdigest(),
    }
    ctx["gui_bound_acceptance_plans"] = registry


_APPROVED_PLAN_ORIGIN_KEY = "gui_approved_plan_origin"
_APPROVED_PLAN_ORIGIN_FAILED_KEY = "gui_approved_plan_origin_failed"


def _explicit_bound_origin_error(ctx, record, approval_path, current_sha):
    source = record.get("plan_source")
    digest = record.get("plan_digest")
    bound_path = record.get("plan_bound_path")
    bound_digest = record.get("plan_bound_digest")
    bound_sha = record.get("plan_bound_sha")
    if not (
        _nonempty_str(source)
        and _nonempty_str(digest)
        and _nonempty_str(bound_path)
        and _nonempty_str(bound_digest)
        and _nonempty_str(bound_sha)
    ):
        return "incomplete_bound_identity"
    if not _nonempty_str(current_sha) or bound_sha != current_sha:
        return "stale_bound_sha"
    if plan_source_digest(Path(bound_path)) != bound_digest:
        return "altered_or_missing_bound_plan"
    if plan_source_digest(Path(source)) != digest:
        return "altered_or_missing_source_plan"
    if not _registry_confirms_bound_identity(
            ctx, source=source, digest=digest, sha=bound_sha,
            path=approval_path, bound_digest=bound_digest):
        return "unconfirmed_bound_registry"
    return None


def _legacy_bound_origin_error(ctx, record, approval_path, current_sha):
    source = record.get("plan_source") or ctx.get("gui_background_plan_source")
    digest = record.get("plan_digest") or ctx.get("gui_background_plan_digest")
    legacy_sha = ctx.get("gui_bound_plan_sha")
    if not (
        _nonempty_str(source)
        and _nonempty_str(digest)
        and _nonempty_str(legacy_sha)
    ):
        return "incomplete_legacy_bound_identity"
    if not _nonempty_str(current_sha) or legacy_sha != current_sha:
        return "stale_bound_sha"
    if plan_source_digest(Path(source)) != digest:
        return "altered_or_missing_source_plan"
    entry = _legacy_bound_identity(
        ctx, source=source, digest=digest, path=approval_path,
        expected_sha=current_sha)
    if entry is None:
        return "unconfirmed_legacy_bound_identity"
    return None


def _approved_plan_origin(ctx, approval_path, *, current_sha):
    """Classify an operator-approved plan path against handoff provenance.

    Returns None for an explicit path that is not a handoff bound copy (so
    distinct operator-supplied plans stay untouched), a valid bound-source
    marker, or a fail-closed invalid marker for a stale/missing/altered/
    ambiguous handoff binding.
    """
    if not _nonempty_str(approval_path):
        return None
    ctx = ctx or {}
    scoped_records = _scoped_handoff_records(ctx)
    if scoped_records:
        records = scoped_records
    else:
        legacy_record = _legacy_handoff_record(ctx)
        records = [legacy_record] if _legacy_record_is_actual(legacy_record) else []
    matched = []
    for record in records:
        has_explicit_bound = any(
            key in record
            for key in ("plan_bound_path", "plan_bound_digest", "plan_bound_sha"))
        if has_explicit_bound:
            bound_path = record.get("plan_bound_path")
            if not (_nonempty_str(bound_path) and _same_path(bound_path, approval_path)):
                continue
            matched.append((
                record,
                _explicit_bound_origin_error(
                    ctx, record, approval_path, current_sha),
            ))
        else:
            legacy_path = ctx.get("gui_bound_acceptance_plan_path")
            if not (_nonempty_str(legacy_path) and _same_path(legacy_path, approval_path)):
                continue
            matched.append((
                record,
                _legacy_bound_origin_error(
                    ctx, record, approval_path, current_sha),
            ))
    if not matched and not records:
        legacy_path = ctx.get("gui_bound_acceptance_plan_path")
        if _nonempty_str(legacy_path) and _same_path(legacy_path, approval_path):
            legacy_record = _legacy_handoff_record(ctx)
            matched.append((
                legacy_record,
                _legacy_bound_origin_error(
                    ctx, legacy_record, approval_path, current_sha),
            ))
    if not matched:
        known_sources = [
            record.get("plan_source") for record in records
            if _nonempty_str(record.get("plan_source"))
        ]
        if _nonempty_str(ctx.get("gui_background_plan_source")):
            known_sources.append(ctx.get("gui_background_plan_source"))
        if any(_same_path(source, approval_path) for source in known_sources):
            return None
        known_bound = False
        legacy_path = ctx.get("gui_bound_acceptance_plan_path")
        if _nonempty_str(legacy_path) and _same_path(legacy_path, approval_path):
            known_bound = True
        registry = ctx.get("gui_bound_acceptance_plans")
        if isinstance(registry, dict):
            for entry in registry.values():
                if (
                    isinstance(entry, dict)
                    and _nonempty_str(entry.get("path"))
                    and _same_path(entry.get("path"), approval_path)
                ):
                    known_bound = True
                    break
        if not known_bound:
            for record in records:
                bound_path = record.get("plan_bound_path")
                if _nonempty_str(bound_path) and _same_path(bound_path, approval_path):
                    known_bound = True
                    break
        if known_bound:
            return {
                "status": "invalid",
                "reason": "unconfirmed_bound_plan_path",
            }
        return None
    if len(matched) > 1:
        return {"status": "invalid", "reason": "ambiguous_bound_plan_source"}
    record, reason = matched[0]
    if reason is not None:
        return {"status": "invalid", "reason": reason}
    source = record.get("plan_source") or ctx.get("gui_background_plan_source")
    digest = record.get("plan_digest") or ctx.get("gui_background_plan_digest")
    if not (_nonempty_str(source) and _nonempty_str(digest)):
        return {"status": "invalid", "reason": "missing_source_plan"}
    has_explicit_bound = any(
        key in record
        for key in ("plan_bound_path", "plan_bound_digest", "plan_bound_sha"))
    if has_explicit_bound:
        bound_path = record.get("plan_bound_path")
        bound_digest = record.get("plan_bound_digest")
        bound_sha = record.get("plan_bound_sha")
    else:
        bound_path = ctx.get("gui_bound_acceptance_plan_path")
        bound_digest = plan_source_digest(Path(bound_path)) if bound_path else None
        bound_sha = ctx.get("gui_bound_plan_sha")
    if not (
        _nonempty_str(bound_path)
        and _nonempty_str(bound_digest)
        and _nonempty_str(bound_sha)
    ):
        return {"status": "invalid", "reason": "incomplete_bound_identity"}
    return {
        "status": "bound",
        "source": source,
        "source_digest": digest,
        "bound_path": bound_path,
        "bound_digest": bound_digest,
        "bound_sha": bound_sha,
    }


def record_approved_plan_path(ctx, approval_path, *, current_sha):
    """Remember whether an approved path is a bound handoff copy of a source."""
    ctx.pop(_APPROVED_PLAN_ORIGIN_FAILED_KEY, None)
    origin = _approved_plan_origin(
        ctx, approval_path, current_sha=current_sha)
    if origin is None:
        ctx.pop(_APPROVED_PLAN_ORIGIN_KEY, None)
    else:
        ctx[_APPROVED_PLAN_ORIGIN_KEY] = origin


def _validate_approved_plan_origin(ctx, *, approval_path, current_sha):
    """Single fail-closed decision for approved GUI plan evidence.

    Considers both an earlier FIX_LOOP failure marker and the current approved
    bound-origin marker. Returns None only when no approved bound evidence is
    recorded (explicit plans and supported legacy states).
    """
    ctx = ctx or {}
    if _APPROVED_PLAN_ORIGIN_FAILED_KEY in ctx:
        failed = ctx.get(_APPROVED_PLAN_ORIGIN_FAILED_KEY)
        return failed if _nonempty_str(failed) else "invalid_bound_plan_identity"
    if _APPROVED_PLAN_ORIGIN_KEY not in ctx:
        return None
    origin = ctx.get(_APPROVED_PLAN_ORIGIN_KEY)
    if not isinstance(origin, dict):
        return "invalid_bound_plan_identity"
    if origin.get("status") != "bound":
        reason = origin.get("reason")
        return reason if _nonempty_str(reason) else "invalid_bound_plan_identity"
    source = origin.get("source")
    source_digest = origin.get("source_digest")
    bound_path = origin.get("bound_path")
    bound_digest = origin.get("bound_digest")
    bound_sha = origin.get("bound_sha")
    if not (
        _nonempty_str(source)
        and _nonempty_str(source_digest)
        and _nonempty_str(bound_path)
        and _nonempty_str(bound_digest)
        and _nonempty_str(bound_sha)
    ):
        return "incomplete_approved_bound_identity"
    if not _nonempty_str(approval_path) or not _same_path(approval_path, bound_path):
        return "altered_approved_plan_path"
    if not _nonempty_str(current_sha) or bound_sha != current_sha:
        return "stale_approved_bound_sha"
    fresh = _approved_plan_origin(
        ctx, approval_path, current_sha=current_sha)
    if not isinstance(fresh, dict) or fresh.get("status") != "bound":
        reason = fresh.get("reason") if isinstance(fresh, dict) else None
        return reason if _nonempty_str(reason) else "unconfirmed_approved_plan_identity"
    if not (
        _same_path(fresh.get("source"), source)
        and fresh.get("source_digest") == source_digest
        and _same_path(fresh.get("bound_path"), bound_path)
        and fresh.get("bound_digest") == bound_digest
        and fresh.get("bound_sha") == bound_sha
    ):
        return "altered_approved_plan_provenance"
    return None


def restore_fix_loop_plan_source(ctx, current_sha=None):
    """Restore the original plan source for a bound handoff approved as-is.

    Explicitly supplied plans are untouched. Invalid/altered handoff bindings
    leave a fail-closed marker instead of silently reusing an approved copy.
    """
    if _APPROVED_PLAN_ORIGIN_KEY not in ctx:
        return
    origin = ctx.get(_APPROVED_PLAN_ORIGIN_KEY)
    check_sha = current_sha
    if (
        not _nonempty_str(check_sha)
        and isinstance(origin, dict)
        and origin.get("status") == "bound"
    ):
        check_sha = origin.get("bound_sha")
    reason = _validate_approved_plan_origin(
        ctx, approval_path=ctx.get("acceptance_plan_path"),
        current_sha=check_sha)
    origin = ctx.pop(_APPROVED_PLAN_ORIGIN_KEY, None)
    if isinstance(origin, dict) and origin.get("status") == "bound":
        source = origin.get("source")
        if reason is None and _nonempty_str(source):
            ctx["acceptance_plan_path"] = source
            return
        ctx[_APPROVED_PLAN_ORIGIN_FAILED_KEY] = (
            "altered_or_missing_approved_binding")
        return
    origin_reason = origin.get("reason") if isinstance(origin, dict) else None
    if not _nonempty_str(reason):
        reason = (origin_reason if _nonempty_str(origin_reason)
                  else "invalid_bound_plan_identity")
    ctx[_APPROVED_PLAN_ORIGIN_FAILED_KEY] = reason


def _plan_binding_target(ctx, spec, run, *, mode, resolved_plan_src, repo_root, gui_cfg):
    """Resolve (bind_src, source, source_digest) for the plan to bind.

    Only live mode inherits the background plan. A cached bound copy is used
    only when its registry entry links the exact background source/digest/sha
    and its file content hash still matches; separate plans never share a
    cache slot. Explicit matching plans reuse the same bound artifact binding
    as the verified background plan.
    """
    if mode != "live":
        if resolved_plan_src is None:
            return None, None, None
        source = Path(resolved_plan_src)
        return source, source, None
    sha = run["current_sha"]
    if _scoped_handoff_records(ctx):
        view = _live_handoff_view(
            ctx, spec, plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
            current_sha=sha)
        matches_background = bool(view["decision"] == "unique" and view["matches_background"])
        source_record = (
            None if view["decision"] == "ambiguous"
            else (view["background_source_record"] or view["owned_record"]))
        bg_source_raw = source_record.get("plan_source") if source_record else None
        bg_source = (
            Path(bg_source_raw)
            if isinstance(bg_source_raw, str) and bg_source_raw else None)
        bg_digest = source_record.get("plan_digest") if source_record else None
    else:
        view = _live_handoff_view(
            ctx, spec, plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
            current_sha=sha)
        matches_background = bool(view["decision"] == "unique" and view["matches_background"])
        bg_source_raw = ctx.get("gui_background_plan_source")
        bg_source = (
            None if view["decision"] == "ambiguous"
            else (Path(bg_source_raw)
                  if isinstance(bg_source_raw, str) and bg_source_raw else None))
        bg_digest = None if view["decision"] == "ambiguous" else ctx.get("gui_background_plan_digest")
    if (
        matches_background
        and bg_source is not None
        and isinstance(bg_digest, str) and bg_digest
    ):
        cached = _lookup_bound_plan(ctx, bg_source, bg_digest, sha)
        if cached is not None:
            return cached, bg_source, bg_digest
        registry = ctx.get("gui_bound_acceptance_plans")
        has_registry = isinstance(registry, dict) and bool(registry)
        if not has_registry:
            legacy = ctx.get("gui_bound_acceptance_plan_path")
            if (
                isinstance(legacy, str) and legacy
                and ctx.get("gui_bound_plan_sha") == sha
                and Path(legacy).is_file()
            ):
                return Path(legacy), bg_source, bg_digest
        # Missing or tampered cache entry: bind the exact background source fresh.
        return bg_source, bg_source, None
    if resolved_plan_src is not None:
        source = Path(resolved_plan_src)
        return source, source, None
    if bg_source is not None:
        return bg_source, bg_source, None
    return None, None, None


def _effective_plan_source(ctx, spec, run, *, mode, resolved_plan_src, repo_root, gui_cfg):
    """Single fallback resolution for the source used to bind a plan.

    Only live mode inherits. A cached bound copy is reused only when it is
    still linked to the verified background source/digest at this revision;
    otherwise the exact source is bound fresh (or None when there is no
    source to bind).
    """
    bind_src, _, _ = _plan_binding_target(
        ctx, spec, run, mode=mode, resolved_plan_src=resolved_plan_src,
        repo_root=repo_root, gui_cfg=gui_cfg)
    return bind_src


def _has_pending_matching_gui_live(ctx, repo_root, gui_cfg):
    """True when a pending gui-live verifier uniquely accepts a handoff."""
    for spec in _pending_live_specs(ctx):
        view = _live_handoff_view(
            ctx, spec, repo_root=repo_root, gui_cfg=gui_cfg)
        if view["decision"] == "unique" and view["matches_background"]:
            return True
    return False


def _record_uniquely_targets_pending_live(ctx, repo_root, gui_cfg, *, record):
    """True only when this exact background record is uniquely inherited."""
    for spec in _pending_live_specs(ctx):
        view = _live_handoff_view(
            ctx, spec, repo_root=repo_root, gui_cfg=gui_cfg)
        if (view["decision"] == "unique"
                and view["matches_background"]
                and view["selected_record"] is record):
            return True
    return False


def _guard_fallback_verifier_leases(conn, config, run, keys, now_fn):
    """Extend lease renewal for a foreground lease acquired inside the verifier."""
    if conn is None or not keys:
        return config
    from .. import state_machine as _sm
    effective_now = now_fn if callable(now_fn) else (lambda: int(time.time()))
    guarded = _sm._guard_verifier_leases(conn, config, run, keys, effective_now)
    new_guard = guarded.verifier_lease_guard
    old_guard = config.verifier_lease_guard
    if new_guard is not None and old_guard is not None and new_guard is not old_guard:
        def combined(duration, _old=old_guard, _new=new_guard):
            return bool(_old(duration)) and bool(_new(duration))
        return replace(config, verifier_lease_guard=combined)
    return guarded


def _confirmed_skip_live_view(
        ctx, spec, view, *, plan_src=None, repo_root=None, gui_cfg=None,
        current_sha=None):
    if not (
        spec.get("strategy") == "gui-live"
        and spec.get("only_unresolved", True)
        and not ((ctx or {}).get("merge_candidate") and spec.get("required", True))
    ):
        return False
    if _validate_approved_plan_origin(
            ctx, approval_path=(ctx or {}).get("acceptance_plan_path"),
            current_sha=current_sha):
        return False
    if not (
        view["decision"] == "unique"
        and view["matches_background"]
        and view["background_completed"]
        and _verified_handoff(ctx, view, current_sha)
        and not view["deferred_cases"]
        and not view["mismatch_deferred"]
    ):
        return False
    # Verify required-case coverage against the resolved live plan (which
    # inherits the attributed background plan only when unspecified); fail
    # closed when that plan is missing/unreadable or no longer matches the
    # verified background identity. A merely empty deferred list does not
    # prove coverage.
    selected = view["selected_record"]
    try:
        if selected is not None:
            coverage_path = live_plan_source(
                ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
                background_source=selected.get("plan_source"))
        else:
            coverage_path = live_plan_source(
                ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg)
    except ValueError:
        return False
    if coverage_path is None:
        # Legacy no-plan path: reuse already proved no plan/bound/digest.
        return selected is None or not _nonempty_str(selected.get("plan_source"))
    data = read_plan_bytes(Path(coverage_path))
    if data is None:
        return False
    if selected is not None:
        source = selected.get("plan_source")
        bound_path = selected.get("plan_bound_path")
        if _nonempty_str(source) and _same_path(coverage_path, source):
            expected_digest = selected.get("plan_digest")
        elif _nonempty_str(bound_path) and _same_path(coverage_path, bound_path):
            expected_digest = selected.get("plan_bound_digest")
        else:
            return False
        actual_digest = plan_digest_from_bytes(data)
        if not _nonempty_str(expected_digest) or actual_digest != expected_digest:
            return False
    required_ids = required_case_ids_from_plan_data(data)
    if required_ids is None:
        return False
    passed = view["passed_cases"]
    return not any(cid not in passed for cid in required_ids)


def _approved_plan_blocked_findings(ctx, spec, run, gui_cfg, error):
    findings = [f"gui_approved_plan_identity_invalid:{error}"]
    try:
        resolved_for_findings = _pkg()._resolve_gui_plan_source(
            Path(run["repo_root"]), ctx, spec, gui_cfg)
    except ValueError:
        resolved_for_findings = None
    mismatch_view = _live_handoff_view(
        ctx, spec, plan_src=resolved_for_findings,
        repo_root=Path(run["repo_root"]), gui_cfg=gui_cfg,
        current_sha=run["current_sha"])
    mismatch_deferred = mismatch_view.get("mismatch_deferred") or []
    if mismatch_deferred:
        deferred = ",".join(str(cid) for cid in mismatch_deferred)
        findings.append(f"gui_deferred_cases_plan_mismatch:{deferred}")
    return findings


def skip_live_after_background(
        ctx, spec, *, plan_src=None, repo_root=None, gui_cfg=None,
        current_sha=None):
    view = _live_handoff_view(
        ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        current_sha=current_sha)
    if not reuse_background_cases(
            ctx, spec, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
            current_sha=current_sha):
        return False
    return _confirmed_skip_live_view(
        ctx, spec, view, plan_src=plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        current_sha=current_sha)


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
    safe_role = _pkg()._safe_gui_token(role)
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
    unified_results_path = reports_dir / f"gui-{safe_role}-checked-acceptance-results.json"
    shared_results_path = reports_dir / "acceptance-results.json" if role == strategy == "gui-live" else None
    discard_stale_gui_background_state(ctx)

    try:
        profile = load_verifier_profile(config, repo_root, ctx)
    except (ValueError, OSError):
        profile = None
    gui_cfg = (profile or {}).get("gui_test") if isinstance((profile or {}).get("gui_test"), dict) else {}

    approved_plan_error = _validate_approved_plan_origin(
        ctx, approval_path=ctx.get("acceptance_plan_path"),
        current_sha=run["current_sha"])
    if approved_plan_error:
        findings = _approved_plan_blocked_findings(
            ctx, spec, run, gui_cfg, approved_plan_error)
        return _pkg()._blocked_plan_result(ctx, role, run, findings)

    # Tier 2 auto-skip: if Tier 1 (`gui-background`) already found a product failure, skip live screen interruption so FIX_LOOP/GATING runs immediately.
    if mode == "live" and background_failure_blocks_live(ctx, spec, repo_root=repo_root, gui_cfg=gui_cfg):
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

    try:
        resolved_plan_src = _pkg()._resolve_gui_plan_source(repo_root, ctx, spec, gui_cfg)
    except ValueError as exc:
        return _pkg()._blocked_plan_result(ctx, role, run, [str(exc)])

    if mode == "background":
        # A fresh background attempt must not inherit a previous attempt's
        # stamped source/digest, completed evidence, or deferred obligation;
        # they are re-stamped only on a successful bind/completion below.
        handoffs = ctx.get(_GUI_HANDOFFS_KEY)
        if isinstance(handoffs, dict) and role in handoffs:
            updated = dict(handoffs)
            updated.pop(role, None)
            ctx[_GUI_HANDOFFS_KEY] = updated
        owner = gui_background_owner(ctx)
        if owner == role or (owner is None and role == "gui-background" and not handoffs):
            clear_gui_background_state(ctx)

    # Tier 2 auto-skip: if Tier 1 (`gui-background`) already passed every required case, skip live screen interruption.
    if skip_live_after_background(
            ctx, spec, plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
            current_sha=run["current_sha"]):
        skip_view = _live_handoff_view(
            ctx, spec, plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
            current_sha=run["current_sha"])
        if _confirmed_skip_live_view(
                ctx, spec, skip_view, plan_src=resolved_plan_src,
                repo_root=repo_root, gui_cfg=gui_cfg,
                current_sha=run["current_sha"]):
            selected_record = skip_view["selected_record"]
            bg_res = selected_record.get("results_path") if selected_record else None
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

    approved_plan_error = _validate_approved_plan_origin(
        ctx, approval_path=ctx.get("acceptance_plan_path"),
        current_sha=run["current_sha"])
    if approved_plan_error:
        findings = _approved_plan_blocked_findings(
            ctx, spec, run, gui_cfg, approved_plan_error)
        return _pkg()._blocked_plan_result(ctx, role, run, findings)

    requested_backend = spec.get("backend") or gui_cfg.get("backend") or ("auto" if mode == "background" else "agent-desktop")
    plan_src = resolved_plan_src
    effective_plan_src, plan_binding_source, plan_binding_digest = _plan_binding_target(
        ctx, spec, run, mode=mode, resolved_plan_src=resolved_plan_src,
        repo_root=repo_root, gui_cfg=gui_cfg)
    live_handoff = _live_handoff_view(
        ctx, spec, plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
        current_sha=run["current_sha"],
    ) if mode == "live" else None

    if mode == "live" and live_handoff["decision"] == "ambiguous":
        return _pkg()._blocked_plan_result(
            ctx, role, run, [live_handoff["ambiguity_reason"]])

    # Explicit operator approval gate before acquiring live foreground OS focus.
    if mode == "live" and not ctx.get("live_gui_authorized"):
        reusable_bg = reuse_background_cases(
            ctx, spec, plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
            current_sha=run["current_sha"])
        handoff_plan = effective_plan_src
        handoff_file = reports_dir / "gui-live-handoff.json"
        write_json_atomic(handoff_file, {
            "run_id": run_id,
            "task_id": run["task_id"],
            "repo_root": run["repo_root"],
            "current_sha": run["current_sha"],
            "role": role,
            "backend": requested_backend,
            "resources": spec.get("resources", []),
            "acceptance_plan_path": str(handoff_plan) if handoff_plan else None,
            "deferred_cases": list(live_handoff["deferred_cases"]) if reusable_bg else [],
            "passed_background_cases": sorted(live_handoff["passed_cases"].keys()) if reusable_bg else [],
        })
        return [], "paused_approval", "awaiting_live_gui_authorization"

    # Required deferred cases must go through the exact bound plan's
    # acceptance-check; without any plan source live must not pass ad-hoc.
    if mode == "live" and live_handoff["without_plan_deferred"] and effective_plan_src is None:
        deferred = ",".join(str(c) for c in live_handoff["without_plan_deferred"])
        return _pkg()._blocked_plan_result(
            ctx, role, run,
            [f"gui_deferred_cases_without_acceptance_plan:{deferred}"])

    # Deferred required cases belong to the background plan and its
    # responsible live role; a different plan or unverifiable plan must
    # not silently drop an owned/orphaned obligation, but another pending
    # role's obligation must not block this independent live role.
    if mode == "live" and live_handoff["mismatch_deferred"]:
        deferred = ",".join(str(c) for c in live_handoff["mismatch_deferred"])
        return _pkg()._blocked_plan_result(
            ctx, role, run,
            [f"gui_deferred_cases_plan_mismatch:{deferred}"])

    if mode == "live" and ctx.get("gui_live_foreground_lease_held") is False:
        return [], "retry", GUI_LIVE_LEASE_REQUIRED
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

    # Different roles can build different targets at the same revision.
    build_cmd = spec.get("build_cmd") or gui_cfg.get("build_cmd")
    build_digest = hashlib.sha256(build_cmd.encode()).hexdigest() if build_cmd else None
    build_log_path: Path | None = None
    if build_cmd and (ctx.get("gui_built_sha") != run["current_sha"]
                      or ctx.get("gui_built_cmd_sha256") != build_digest):
        from .. import deliver
        # Even a failed build may have overwritten the preceding artifact.
        ctx["gui_built_sha"] = ctx["gui_built_cmd_sha256"] = None
        build_log_path = logs_dir / f"gui-{safe_role}-build.log"
        b_code, b_timeout = _pkg().integrations.run_verification_command(
            build_cmd,
            repo_root=str(repo_root),
            log_path=build_log_path,
            timeout_sec=config.default_gui_timeout_sec,
            **({"env_overrides": deliver.sanitized_test_env_overrides(config.state_dir), "posix_shell": True}
               if ctx.get("deliver_mode") else {}),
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
        ctx["gui_built_cmd_sha256"] = build_digest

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
    plan_source_for_stamp = plan_src
    # Read the source plan exactly once when binding: the stamp digest is
    # computed from the same bytes handed to the binder, never a re-read.
    # Only live mode inherits (via _plan_binding_target); background never
    # inherits, and explicit live plans reuse the bound copy only when they
    # match the verified background plan source and digest.
    bind_src = effective_plan_src
    plan_bytes_for_bind = (
        _pkg().read_plan_bytes(Path(bind_src)) if bind_src is not None else None)
    plan_source_stamp_digest = (
        plan_digest_from_bytes(plan_bytes_for_bind)
        if mode == "background" and plan_source_for_stamp is not None
        and bind_src is not None and Path(bind_src) == Path(plan_source_for_stamp)
        else None)
    binding_source_digest = plan_binding_digest
    if (
        binding_source_digest is None
        and bind_src is not None
        and plan_binding_source is not None
        and Path(bind_src) == Path(plan_binding_source)
    ):
        binding_source_digest = plan_digest_from_bytes(plan_bytes_for_bind)
    if bind_src is not None:
        prepare_fn = _pkg()._prepare_bound_acceptance_plan
        bind_kwargs = (
            {"plan_bytes": plan_bytes_for_bind}
            if prepare_fn is globals().get("_prepare_bound_acceptance_plan")
            and plan_bytes_for_bind is not None else {})
        if prepare_fn is globals().get("_prepare_bound_acceptance_plan"):
            bind_kwargs["source_identity"] = (
                plan_binding_source if plan_binding_source is not None else bind_src)
        bound_plan_path, bound_plan, contracts, plan_err = prepare_fn(
            config,
            plan_src=bind_src,
            run=run,
            default_owner=DEFAULT_GUI_OWNER,
            artifact_id=artifact_id,
            reports_dir=reports_dir,
            **bind_kwargs,
        )
        if plan_err:
            return _pkg()._blocked_plan_result(
                ctx, role, run, [plan_err],
                evidence=[str(bound_plan_path)] if bound_plan_path else [])
        if bound_plan_path:
            ctx["gui_bound_acceptance_plan_path"] = str(bound_plan_path)
            ctx["gui_bound_plan_sha"] = run["current_sha"]
            _register_bound_plan(
                ctx,
                source=plan_binding_source,
                digest=binding_source_digest,
                sha=run["current_sha"],
                bound_path=bound_plan_path,
            )
        if mode == "background" and plan_source_for_stamp is not None:
            ctx["gui_background_plan_source"] = str(plan_source_for_stamp)
            ctx["gui_background_plan_digest"] = plan_source_stamp_digest
        if bound_plan and not artifact_id:
            artifact_id = bound_plan.get("artifact_id")

    if mode == "live" and bound_plan is None and (
            live_handoff["without_plan_deferred"] or live_handoff["matches_background"]):
        deferred = ",".join(str(c) for c in (
            live_handoff["without_plan_deferred"] or live_handoff["deferred_cases"]))
        return _pkg()._blocked_plan_result(
            ctx, role, run,
            [f"gui_deferred_cases_without_acceptance_plan:{deferred}"])

    cand = pick_candidate_fn(ctx, spec)
    if cand is None:
        return [], "no_candidate", None

    step_name = f"verify:{role}"
    attempt = next_attempt_fn(conn, run_id, step_name)
    fallback_lease_keys: list[str] = []
    fallback_new_lease_keys: list[str] = []
    try:
        if (
            mode == "live"
            and ctx.get("live_gui_authorized")
            and not ctx.get("_gui_live_lease_held")
        ):
            lease_resources = list(spec.get("resources") or [])
            if gui_backends.LIVE_GUI_FOCUS_RESOURCE not in lease_resources:
                lease_resources.append(gui_backends.LIVE_GUI_FOCUS_RESOURCE)
            fallback_lease_keys = store.build_resource_keys(
                run["repo_root"], [], lease_resources)
            if conn is None:
                return _pkg()._blocked_plan_result(
                    ctx, role, run, ["gui_live_foreground_lease_unavailable"])
            lease_now = int(now_fn()) if callable(now_fn) else int(time.time())
            preexisting_leases = {
                row[0] for row in conn.execute(
                    "SELECT resource_key FROM resource_leases "
                    "WHERE run_id=? AND expires_at>?",
                    (run_id, lease_now),
                ).fetchall()
            }
            ok, conflicts = store.acquire_leases(
                conn,
                run_id=run_id,
                owner_step=f"verify:{role}",
                resource_keys=fallback_lease_keys,
                now=lease_now,
                ttl_sec=config.default_lease_ttl_sec,
            )
            if not ok:
                ctx["pending_approval_step"] = "VERIFYING"
                ctx["lease_conflicts"] = conflicts
                return [], "paused_approval", "verifier_resource_conflict"
            fallback_new_lease_keys = [
                key for key in fallback_lease_keys if key not in preexisting_leases
            ]
            config = _guard_fallback_verifier_leases(
                conn, config, {**run, "context": ctx}, fallback_lease_keys, now_fn)
        diff_bundle = capture_review_diff(config, run, ctx, {"role": role, "use_jscpd": False}, run_dir)
        if diff_bundle is None:
            return [], "done", None
        changed_files = diff_bundle["changed_files"]
        try:
            previous_artifacts = _snapshot_files(artifacts_dir)
            _reset_gui_artifacts(artifacts_dir)
            for output in (tier_results_path, unified_results_path):
                if output.is_symlink() or (output.exists() and not output.is_file()):
                    raise OSError(f"unsafe GUI output: {output}")
            previous_tier_results = _set_aside_previous_output(tier_results_path, attempt)
            _set_aside_previous_output(unified_results_path, attempt)
        except OSError as exc:
            return _pkg()._blocked_plan_result(ctx, role, run, [f"gui_attempt_reset_failed:{exc}"])
        try:
            session = backend.prepare_session(
                config,
                run_id=run_id,
                role=role,
                attempt=attempt,
                mode=mode,
                run_dir=run_dir,
                artifacts_dir=artifacts_dir,
            )
        except (OSError, ValueError) as exc:
            return _pkg()._blocked_plan_result(ctx, role, run, [f"gui_session_prepare_failed:{exc}"])

        isolated_env_cfg = gui_cfg.get("isolated_env") if isinstance(gui_cfg.get("isolated_env"), dict) else {}
        env_pairs: list[tuple[str, str]] = list(session.env_overrides)
        for k, v in isolated_env_cfg.items():
            env_pairs.append((str(k), str(v)))

        if ctx.get("deliver_mode"):
            from .. import deliver
            env_pairs.extend(deliver.masked_subprocess_env_overrides(config.state_dir).items())
        already_passed_map: dict[str, dict] = (
            dict(live_handoff["passed_cases"])
            if mode == "live" and reuse_background_cases(
                ctx, spec, plan_src=resolved_plan_src, repo_root=repo_root, gui_cfg=gui_cfg,
                current_sha=run["current_sha"])
            else {})
        target_case_ids: list[str] | None = None
        if bound_plan:
            all_case_ids = [str(c["id"]) for c in (bound_plan.get("cases") or []) if isinstance(c, dict) and isinstance(c.get("id"), str)]
            if already_passed_map:
                deferred_cases = live_handoff["deferred_cases"] if live_handoff is not None else []
                deferred = [cid for cid in deferred_cases if cid in all_case_ids]
                remaining = [cid for cid in all_case_ids if cid not in already_passed_map]
                target_case_ids = list(dict.fromkeys([*deferred, *remaining]))
            else:
                target_case_ids = all_case_ids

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
        frontmost_before = _pkg().gui_backends.probe_frontmost_app()
        artifacts_before = {**previous_artifacts, **_snapshot_files(artifacts_dir)}
        before_captures = _snapshot_gui_screenshots(artifacts_dir)
        tier_written = False

        started_at = int(now_fn())
        res = _pkg().run_cli(
            CliRequest(
                workload=workload(run),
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
                require_final_report=True,
                quota_group=cand.get("quota_group"),
                env_overrides=tuple(env_pairs),
            ),
            config,
        )
        tier_written = tier_results_path.is_file()
        finished_at = int(now_fn())
        frontmost_after = _pkg().gui_backends.probe_frontmost_app()
        after_snap = _pkg()._snapshot_worktree_files(repo_root)
        attempt_records = [_pkg()._make_attempt_record(step_name, attempt, cand, started_at, finished_at, res)]

        approved_plan_error = _validate_approved_plan_origin(
            ctx, approval_path=ctx.get("acceptance_plan_path"),
            current_sha=run["current_sha"])
        if approved_plan_error:
            findings = _approved_plan_blocked_findings(
                ctx, spec, run, gui_cfg, approved_plan_error)
            _pkg()._blocked_plan_result(ctx, role, run, findings)
            return attempt_records, "done", None

        modified_repo_paths, retry = gui_attempt_status(
            config, run_id, ctx, role, cand, res, finished_at, before_snap, after_snap)
        if retry:
            return attempt_records, "retry", None

        if res.status != "ok" or not _matches_revision(res.structured_output, run, ctx):
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "blocked",
                "findings": [(res.error_detail or res.status) if res.status != "ok" else "checked_sha_mismatch"],
                "checked_sha": run["current_sha"],
                "evidence": [p for p in (res.stdout_log_path, res.stderr_log_path, str(session.audit_log_path)) if p],
                "unverified_items": [role],
                "next_action": "inspect GUI verifier CLI logs",
            }
            if modified_repo_paths:
                results[role]["verdict"] = "unverified"
                results[role]["findings"].append(f"gui_tester_modified_repo:{', '.join(_pkg().escape_paths(modified_repo_paths[:20]))}")
                results[role]["unverified_items"].append(f"{role}:repo_immutability")
            ctx["verification_results"] = results
            return attempt_records, "done", None

        out = dict(res.structured_output)
        findings = list(out.get("findings") or [])
        unverified_items = list(out.get("unverified_items") or [])
        evidence = list(out.get("evidence") or [])
        llm_verdict = out.get("verdict", "unverified")

        # Hard Gate 1: Repo immutability check
        hard_unverified = False
        if modified_repo_paths:
            hard_unverified = True
            findings.append(f"gui_tester_modified_repo:{', '.join(_pkg().escape_paths(modified_repo_paths[:20]))}")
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

        # Deferral-with-pass is accepted below only after this exact record is
        # recorded and a pending gui-live verifier uniquely inherits it.
        has_pending_gui_live = False

        unified_written = False
        if bound_plan_path and bound_plan:
            if not tier_written or not tier_results_path.is_file():
                if previous_tier_results is not None:
                    findings.append(f"gui_acceptance_results_missing_or_stale:{tier_results_path}")
                else:
                    findings.append(f"gui_acceptance_results_missing:{tier_results_path}")
                hard_unverified = True
            else:
                try:
                    tier_raw = _read_regular_file_bounded(tier_results_path, max_bytes=_MAX_GUI_RESULTS_BYTES)
                    if tier_raw is None:
                        raise ValueError("results missing, unreadable or too large")
                    loaded_tier = json.loads(tier_raw.decode("utf-8"))
                    if not isinstance(loaded_tier, dict) or not isinstance(loaded_tier.get("cases"), list):
                        raise ValueError("expected a results object with a cases list")
                    if not all(isinstance(row, dict) for row in loaded_tier["cases"]):
                        raise ValueError("expected case objects")
                    if loaded_tier.get("revision") != run["current_sha"]:
                        findings.append("acceptance_results_revision_mismatch")
                        hard_unverified = True
                    else:
                        _validate_tier_results(bound_plan, loaded_tier)
                        tier_data = loaded_tier
                except (OSError, ValueError) as exc:
                    findings.append(f"gui_acceptance_results_invalid_json:{exc}")
                    hard_unverified = True

            if tier_data is not None:
                tier_cases = [c for c in (tier_data.get("cases") or []) if isinstance(c, dict)]
                ev_errors = _pkg()._verify_gui_evidence_files(tier_cases, artifacts_dir)
                if ev_errors:
                    hard_unverified = True
                    findings.extend(ev_errors)
                    unverified_items.append(f"{role}:missing_evidence")
                stale_errors = _verify_fresh_gui_evidence_files(tier_cases, artifacts_dir, artifacts_before)
                if stale_errors:
                    hard_unverified = True
                    findings.extend(stale_errors)
                    unverified_items.append(f"{role}:stale_evidence")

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
                    ctx["gui_background_role"] = role
                    ctx["gui_background_scope"] = _gui_capture_scope(ctx)
                    ctx["gui_background_failed"] = bool(failed_case_ids)
                    ctx["gui_background_results_path"] = str(tier_results_path)
                    ctx["gui_passed_cases"] = passed_map
                    ctx["gui_deferred_cases"] = deferred_case_ids
                    record_source = (
                        str(plan_source_for_stamp)
                        if plan_source_for_stamp is not None
                        else (str(plan_binding_source) if plan_binding_source is not None else None))
                    record_digest = plan_source_stamp_digest
                    if record_digest is None and record_source is not None:
                        record_digest = binding_source_digest
                    handoffs = ctx.get(_GUI_HANDOFFS_KEY)
                    handoffs = dict(handoffs) if isinstance(handoffs, dict) else {}
                    record = {
                        "role": role,
                        "verifier_scope": _gui_capture_scope(ctx),
                        "plan_source": record_source,
                        "plan_digest": record_digest,
                        "completed": True,
                        "failed": bool(failed_case_ids),
                        "results_path": str(tier_results_path),
                        "results_sha256": hashlib.sha256(tier_raw).hexdigest(),
                        "passed_cases": dict(passed_map),
                        "deferred_cases": list(deferred_case_ids),
                        "target_roles": _matching_pending_gui_live_roles(
                            ctx, repo_root, gui_cfg,
                            source=record_source, digest=record_digest),
                    }
                    record_bound_path = (
                        str(bound_plan_path) if bound_plan_path is not None else None)
                    record_bound_digest = (
                        plan_source_digest(Path(bound_plan_path))
                        if bound_plan_path is not None else None)
                    if (
                        record_bound_path
                        and record_bound_digest
                        and _registry_confirms_bound_identity(
                            ctx,
                            source=record_source,
                            digest=record_digest,
                            sha=run["current_sha"],
                            path=record_bound_path,
                            bound_digest=record_bound_digest,
                        )
                    ):
                        record["plan_bound_path"] = record_bound_path
                        record["plan_bound_digest"] = record_bound_digest
                        record["plan_bound_sha"] = run["current_sha"]
                    handoffs[role] = record
                    ctx[_GUI_HANDOFFS_KEY] = handoffs
                    has_pending_gui_live = _record_uniquely_targets_pending_live(
                        ctx, repo_root, gui_cfg, record=record)

                    if not deferred_case_ids and not failed_case_ids:
                        # All required cases passed in Tier 1 -> run full acceptance-check immediately.
                        write_json_atomic(unified_results_path, tier_data)
                        unified_written = True
                        rc_ac, ac_out, ac_err = _check_gui_output(config, bound_plan_path, unified_results_path)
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
                    merged = _pkg()._merge_acceptance_results(
                        bound_plan,
                        already_passed_map,
                        tier_data,
                        current_sha=run["current_sha"],
                        artifact_id=artifact_id or str(bound_plan.get("artifact_id") or ""),
                    )
                    write_json_atomic(unified_results_path, merged)
                    unified_written = True
                    for row in merged.get("cases") or []:
                        if isinstance(row, dict) and row.get("status") == "failed":
                            failed_case_ids.append(str(row.get("id")))
                    rc_ac, ac_out, ac_err = _check_gui_output(config, bound_plan_path, unified_results_path)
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

        if not hard_unverified:
            try:
                captures = _changed_gui_screenshots(artifacts_dir, before_captures)
                _write_gui_capture_manifest(artifacts_dir, run, ctx, captures)
            except OSError as exc:
                hard_unverified = True
                findings.append(f"gui_capture_manifest_failed:{exc}")
                unverified_items.append(f"{role}:capture_manifest")
        if hard_unverified:
            if mode == "background" and gui_background_owner(ctx) == role:
                ctx.get(_GUI_HANDOFFS_KEY, {}).pop(role, None)
                clear_gui_background_state(ctx)
            final_verdict = "fail" if failed_case_ids else "unverified"
        if unified_written and shared_results_path is not None:
            checked_raw = _read_regular_file_bounded(unified_results_path, max_bytes=_MAX_GUI_RESULTS_BYTES)
            if checked_raw is not None:
                write_bytes_atomic(shared_results_path, checked_raw)

        approved_plan_error = _validate_approved_plan_origin(
            ctx, approval_path=ctx.get("acceptance_plan_path"),
            current_sha=run["current_sha"])
        if approved_plan_error:
            findings = _approved_plan_blocked_findings(
                ctx, spec, run, gui_cfg, approved_plan_error)
            _pkg()._blocked_plan_result(ctx, role, run, findings)
            return attempt_records, "done", None

        for ev_path in (
            report_path,
            session.audit_log_path,
            tier_results_path if tier_written and tier_results_path.is_file() else None,
            unified_results_path if unified_written and unified_results_path.is_file() else None,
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
            "gui_failed_cases": failed_case_ids,
        }
        if (mode == "background" and final_verdict == "pass" and acceptance_check_ok is True
                and artifact_rel and gui_backends.trace_supports_receipt(
                    trace_audit.raw_events, backend.name, bound_plan["cases"])
                and out.get("checked_sha") == run["current_sha"] and not unverified_items
                and (trace_hash := _hash_regular_file_bounded(session.audit_log_path, max_bytes=_MAX_GUI_RESULTS_BYTES))):
            # Stored by the verifier, never taken from model-supplied proof fields.
            results[role]["gui_receipt"] = {
                "artifact_id": artifact_id, "target_surface": bound_plan.get("target_surface"),
                "results_sha256": hashlib.sha256(tier_raw).hexdigest(),
                "captures_sha256": capture_digest(tier_data["cases"], artifacts_dir),
                "trace_sha256": trace_hash[0],
                "attempt": attempt,
            }
        results[role] = stamp_verifier_result(ctx, results[role])
        ctx["verification_results"] = results
        return attempt_records, "done", None
    finally:
        if fallback_new_lease_keys and conn is not None:
            store.release_resource_keys(conn, run_id, fallback_new_lease_keys)
