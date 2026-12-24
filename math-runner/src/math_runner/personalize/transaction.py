"""A reviewed native change goes through ordinary authorization, leases and GATING.

AUTHORING writes a private recovery record. GATING installs the exact bytes
provisionally, then either verifies those bytes or restores the original.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

from .. import gate, store
from ..study import corpus
from ..study.corpus.verify import require
from ..study.files import decode, digest, read
from ..typst_scope import infer_repo_root, resolve_scope
from . import bundle, render, scope_args, source


def bind(config, run_id, decision, pin, target, repo, lines, subsection, section):
    require(re.fullmatch(r"[a-zA-Z0-9][\w.-]{0,176}", run_id), "Invalid personalized run ID")
    path = corpus._directory(decision).resolve()
    data, content = bundle.guarded(bundle.replay, config, path, pin)
    require(data["can_run"] and content is not None, "No reviewed change to apply")
    file = source.canonical(target)
    binding = data["binding"]
    requested = scope_args(lines, subsection, section)
    require(str(file) == binding["target"] and str(infer_repo_root(file, repo)) == binding["repo"]
            and requested == binding["scope_args"], "Use the exact reviewed file, project and scope")
    require(file != path and not file.is_relative_to(config.state_dir.resolve() / "runs"),
            "Choose a manuscript outside the run journal")
    result = {k: data[k] for k in ("choice", "why", "selected_sha256", "plan_sha256", "review_sha256")}
    result.update(path=str(path), decision_sha256=pin, model_choice=data["model"]["choice"],
                  project_render=data["project_render"], reviewed_visual=data["reviewed_visual"],
                  model_reason=data["model"]["reason"], binding=binding, rollback="not_needed")
    return result


def _check_decision(config, run, info):
    require(run["authorized"] and not run["context"]["dry_run"], "Authorization required")
    decision, selected = bundle.guarded(bundle.replay, config, info["path"], info["decision_sha256"])
    b = decision["binding"]
    require(decision["can_run"] and b == info["binding"] and run["target_file"] == b["target"]
            and run["repo_root"] == b["repo"] and run["base_sha256"] == b["base"]
            and run["context"]["scope_args"] == b["scope_args"]
            and decision["project_render"] == info["project_render"]
            and decision["reviewed_visual"] == info["reviewed_visual"]
            and digest(selected) == info["selected_sha256"], "Decision no longer matches this run")
    return selected


def _bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode()


def _fsync(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _durable(path, data, mode=0o600):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fchmod(fh.fileno(), mode)
        os.fsync(fh.fileno())


def _rename_exclusive(src, dest):
    """Move the inode atomically, failing if an editor has occupied dest."""
    libc = ctypes.CDLL(None, use_errno=True)
    paths = os.fsencode(src), os.fsencode(dest)
    if sys.platform == "darwin":
        result = libc.renamex_np(*paths, 4)  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, paths[0], -100, paths[1], 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "Exclusive rename is unavailable")
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(dest))
    _fsync(dest.parent)
    if src.parent != dest.parent:
        _fsync(src.parent)


def _identity(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino


def _workspace(journal, target):
    # A rename must stay on the manuscript volume, even with external state storage.
    if journal.stat().st_dev == target.parent.stat().st_dev:
        return journal / "publication"
    return target.parent / (".personalize-" + journal.name)


def _private_directory(path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and not st.st_mode & 0o077, "Unsafe publication directory")
    _fsync(path.parent)


def _replace(target, expected, data, mode, expected_mode, *, journal):
    """Retain the displaced inode before publishing the reviewed manuscript."""
    work = _workspace(journal, target)
    _private_directory(work)
    temp = work / "candidate.typ"
    _durable(temp, data, mode)
    candidate = temp.lstat()
    _fsync(work)
    pending = journal / "publication.pending"
    _durable(pending, _bytes({
        "device": candidate.st_dev, "inode": candidate.st_ino, "mtime_ns": candidate.st_mtime_ns,
        "sha256": digest(data), "mode": mode, "workspace": str(work)}))
    _rename_exclusive(pending, journal / "publication.json")
    initial = _identity(target)
    current, _, permissions = source.snapshot(target)
    require((current, permissions) == (expected, expected_mode), "Concurrent target change")
    if expected != source.MISSING:
        original = work / "displaced.typ"
        _rename_exclusive(target, original)
        current, _, permissions = source.snapshot(original)
        require((_identity(original), current, permissions) == (initial, expected, expected_mode),
                "Concurrent target change")
    _rename_exclusive(temp, target)


@contextmanager
def _lock(config, run_id):
    directory = config.state_dir.resolve() / "runs" / run_id
    require(directory.resolve() == directory and directory.is_dir(), "Unsafe or missing run directory")
    with os.fdopen(os.open(directory / "personalized.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600),
                   "r+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("This installation is still running") from exc
        yield directory


def _prepare(config, run, info, directory):
    data = _check_decision(config, run, info)
    b = info["binding"]
    old, original, mode = source.snapshot(Path(b["target"]))
    require((old, mode) == (b["base"], b["mode"]), "Changed original")
    require(mode is None or mode <= 0o777, "Unsupported permission bits")
    staging = Path(tempfile.mkdtemp(dir=directory, prefix="reviewed-"))
    if original is not None:
        _durable(staging / "original.typ", original)
    candidate = staging / "selected.typ"
    _durable(candidate, data)
    scope = resolve_scope(candidate, **b["scope_args"])
    require(scope.to_dict() == b["scope"], "Review the new candidate scope")
    ready, _, _, check = gate.run_scope_stage1_preflight(
        config, candidate, scope=scope, repo_root=Path(b["repo"]), lexicon=run["context"]["lexicon"])
    info["gate_stage"] = check["failed_stage"]
    require(ready, "Candidate preflight failed")
    _fsync(staging)
    _fsync(directory)
    info.update(journal=str(staging), rollback="prepared", error=None, gate_stage=None)


def _journal(directory, info):
    folder = Path(info["journal"])
    require(folder.parent == directory and folder.name.startswith("reviewed-")
            and folder.resolve() == folder and folder.is_dir(), "Recovery directory mismatch")
    return folder


def _publication(journal, info, work):
    path = journal / "publication.json"
    try:
        record = decode(read(path, 4096))
    except FileNotFoundError:
        return None
    keys = {"device", "inode", "sha256", "mode"}
    new_mode = info["binding"]["mode"]
    if new_mode is None:
        new_mode = 0o600
    require(isinstance(record, dict) and set(record) in (keys, keys | {"workspace", "mtime_ns"})
            and type(record["device"]) is int and type(record["inode"]) is int
            and type(record["mode"]) is int and record["mode"] == new_mode
            and record["sha256"] == info["selected_sha256"]
            and type(record.get("mtime_ns", 0)) is int
            and record.get("workspace", str(work)) == str(work), "Invalid publication record")
    return record


def _original(journal, work, target, binding, *, legacy):
    actual = binding["base"], binding["mode"]
    displaced = work / "displaced.typ"
    if binding["base"] == source.MISSING:
        return "creation_removed"
    if _identity(displaced) is not None:
        # Put the exact old inode back. An open editor may have saved to it
        # after publication, in which case the editor's bytes go back too.
        _rename_exclusive(displaced, target)
    elif legacy:
        backup = read(journal / "original.typ", 1 << 20)
        require(digest(backup) == binding["base"], "Damaged recovery copy")
        copy = work / "original-copy.typ"
        if _identity(copy) is None:
            pending = work / "original-copy.pending"
            # This private file is never published under its pending name.
            pending.unlink(missing_ok=True)
            _durable(pending, backup, binding["mode"])
            _rename_exclusive(pending, copy)
        sha, _, mode = source.snapshot(copy)
        require((sha, mode) == actual, "Damaged staged recovery copy")
        _rename_exclusive(copy, target)
    else:
        return "conflict"
    sha, _, mode = source.snapshot(target)
    return "restored" if (sha, mode) == actual else "conflict"


def _legacy_link(withdrawn, target, work, record):
    """Recover an installation interrupted between the old link and unlink."""
    if "workspace" in record or withdrawn.lstat().st_nlink != 2:
        return
    identity = record["device"], record["inode"]
    require(_identity(withdrawn) == identity, "Concurrent manuscript replacement")
    saved = work / "legacy-link.typ"
    if _identity(saved) is None:
        alias, = [path for path in target.parent.glob(".personalize-*") if _identity(path) == identity]
        _rename_exclusive(alias, saved)
    # Both paths are private here. Only remove the redundant alias if it
    # still refers to the inode retained under the withdrawn name.
    require(_identity(saved) == identity, "Concurrent publication alias change")
    saved.unlink()
    _fsync(work)


def _matches_publication(path, record):
    sha, _, mode = source.snapshot(path)
    st = path.lstat()
    return (st.st_dev, st.st_ino, sha, mode, st.st_mtime_ns) == (
        record["device"], record["inode"], record["sha256"], record["mode"],
        record.get("mtime_ns", st.st_mtime_ns))


def _restore(directory, info):
    """Capture the live inode before checking it and never clobber a new file."""
    b = info["binding"]
    target = Path(b["target"])
    require(target.parent.resolve(strict=True) == target.parent, "Source route changed")
    journal = _journal(directory, info)
    work = _workspace(journal, target)
    record = _publication(journal, info, work)
    unpublished = False
    if _identity(work) is not None:
        _private_directory(work)
        staged = work / "candidate.typ"
        unpublished = _identity(staged) is not None
        staged.unlink(missing_ok=True)
        _fsync(work)
    if record is None:
        (journal / "publication.pending").unlink(missing_ok=True)
        _fsync(journal)
        current, _, mode = source.snapshot(target)
        return "original_intact" if (current, mode) == (b["base"], b["mode"]) else "conflict"

    _private_directory(work)
    info["recovery_copy"] = str(work)
    identity = record["device"], record["inode"]
    withdrawn = work / "withdrawn.typ"
    displaced = work / "displaced.typ"
    initial = _identity(target)
    if initial == identity and not unpublished:
        # A rename into the private directory gives rollback ownership of
        # the pathname, even if an editor just saved on the same inode.
        _rename_exclusive(target, withdrawn)
    elif initial is not None:
        current, _, mode = source.snapshot(target)
        if (current, mode) != (b["base"], b["mode"]):
            return "conflict"
        if _identity(withdrawn) is not None and not _matches_publication(withdrawn, record):
            return "conflict"
        return "original_intact"
    elif _identity(withdrawn) is None and _identity(displaced) is None:
        return "original_intact" if b["base"] == source.MISSING else "conflict"

    if _identity(withdrawn) is not None:
        try:
            _legacy_link(withdrawn, target, work, record)
            matches = _matches_publication(withdrawn, record)
        except (OSError, ValueError):
            matches = False
        if not matches:
            _rename_exclusive(withdrawn, target)
            return "conflict"

    # Keep the withdrawn inode as recovery evidence. A writer that already
    # had it open can still save to it after the rename and validation.
    result = _original(journal, work, target, b, legacy="workspace" not in record)
    if _identity(withdrawn) is not None and not _matches_publication(withdrawn, record):
        return "conflict"
    return result


def _check_gate(report, info, pdfs):
    binding = info["binding"]
    compiled = report["compile_check"]
    doc = report["document_result"]
    rows = report["subsection_results"]
    require(report["command"] == "gate" and report["target_file"] == binding["target"]
            and report["repo_root"] == binding["repo"] and report["scope"] == binding["scope"]
            and report["dry_run"] is False and report["passed"] is True and report["failed_stage"] is None
            and report["gemini_api_called"] is True and not report["defects"]
            and compiled["passed"] is True and compiled["target_sha256"] == info["selected_sha256"]
            and doc["passed"] is True and doc["status"] == "passed" and doc["tier1_math_gate_passed"] is True,
            "Final verification failed")
    require(rows and [r["subsection_id"] for r in rows] == binding["scope"]["subsection_ids"],
            "Incomplete section coverage")
    for row in rows:
        stages = row["stages"]
        require(row["passed"] is True and all(stages[k]["passed"] is True
                for k in ("typst_lint", "section_check", "reader_check"))
                and all(stages[k]["status"] == "passed" for k in ("typst_lint", "section_check"))
                and stages["section_check"]["tier1_math_gate_passed"] is True,
                "Missing section verification")
        reader = stages["reader_check"]
        require(reader["status"] == "passed" or
                (reader["status"] == "skipped_no_proof_paragraphs" and reader["paragraph_count"] == 0),
                "Reader verification incomplete")
    stamps = {}
    for theme, path in pdfs.items():
        require(report["output_pdfs"][theme] == str(path) and path.resolve() == path,
                "Wrong output locations")
        raw = read(path, render.LIMIT)
        require(raw.startswith(b"%PDF-"), "Missing final PDF")
        stamps[theme] = digest(raw)
    require(len(set(stamps.values())) == 2, "Same output in both themes")
    actual = {t: render.inspect_pdf(p) for t, p in pdfs.items()}
    require(render.visible_pair(actual) and actual == info["reviewed_visual"],
            "Final pages differ from the two reviewed renderings")
    return stamps


def _lease(conn, config, run, ts):
    ok, _ = store.acquire_leases(conn, run_id=run["run_id"], owner_step="PERSONALIZED",
                                 resource_keys=store.build_target_lease_keys(run["target_file"]),
                                 now=ts, ttl_sec=config.default_lease_ttl_sec)
    require(ok, "Target lease lost")


def _final(config, run, info, directory):
    b = info["binding"]
    target = Path(b["target"])
    staging = _journal(directory, info)
    selected = _check_decision(config, run, info)
    require(read(staging / "selected.typ", 1 << 20) == selected, "Changed installation copy")
    if b["base"] != source.MISSING:
        require(digest(read(staging / "original.typ", 1 << 20)) == b["base"], "Recovery copy changed")
    reports = staging / "gate"
    reports.mkdir(mode=0o700)
    pdfs = {t: reports / (t + ".pdf") for t in render.THEMES}
    permission = 0o600 if b["mode"] is None else b["mode"]
    info["rollback"] = "pending"
    _replace(target, b["base"], selected, permission, b["mode"], journal=staging)
    info["recovery_copy"] = str(_workspace(staging, target))
    scope = resolve_scope(target, **b["scope_args"])
    require(scope.to_dict() == b["scope"], "Installed scope differs from the reviewed copy")
    ctx = run["context"]
    info["gate_stage"] = "verification"
    result = gate.run_gate(config, target, repo_root_arg=run["repo_root"], **b["scope_args"],
                           output_pdf=pdfs["light"], output_dark_pdf=pdfs["dark"],
                           glossary=ctx["glossary"], lexicon=ctx["lexicon"],
                           all_proof_paragraphs=ctx["all_proof_paragraphs"],
                           compile_mode=ctx["compile_mode"], check_compile=True, dry_run=False,
                           reports_dir=reports, standalone_themes=not info["project_render"])
    info["gate_stage"] = result.get("failed_stage") or "verification"
    info["final_pdfs"] = _check_gate(result, info, pdfs)
    bundle.recheck_inputs(info["path"], info["decision_sha256"])
    current, _, mode = source.snapshot(target)
    require((current, mode) == (info["selected_sha256"], permission), "Changed during verification")
    ctx.update(subsection_results=result["subsection_results"], document_result=result["document_result"],
               output_pdfs=result["output_pdfs"], scope=scope.to_dict(),
               completed_subsections=scope.subsection_ids)
    info.update(gate_stage="passed", gate_report_sha256=digest(result))
    return current


def _fail(conn, config, run, directory, exc, now, *, recovering=False):
    ctx = run["context"]
    info = ctx["personalization"]
    rollback = "not_needed"
    if recovering or info["rollback"] == "pending":
        try:
            rollback = _restore(directory, info)
        except (OSError, ValueError):
            rollback = "conflict"
    info.update(rollback=rollback, error="interrupted" if recovering else type(exc).__name__)
    info.pop("final_pdfs", None)
    ctx.update(output_pdfs=dict.fromkeys(render.THEMES), completed_subsections=[], subsection_results=[],
               document_result=None)
    try:
        sha = source.snapshot(Path(run["target_file"]))[0]
    except (OSError, ValueError):
        sha = "UNAVAILABLE"
    conflict = rollback == "conflict"
    quota = isinstance(exc, gate.GateQuotaError) and not conflict
    stage = "PAUSED_QUOTA" if quota else "BLOCKED"
    reason = ("recovery_conflict" if conflict else "interruption_recovered" if recovering
              else "quota_exhausted" if quota else "personalization_verification_failed")
    if quota:
        ctx["paused_from_state"] = "AUTHORING"
    store.commit_step(conn, run["run_id"], next_state=stage, reason=reason, context=ctx,
                      current_sha256=sha, verified_gate_sha256=None, now=now,
                      pause_reason="quota_exhausted" if quota else None,
                      resume_after=now + config.default_quota_cooldown_sec if quota else None)
    return {"status": reason, "run_id": run["run_id"], "state": stage, "rollback": rollback,
            "current_sha256": sha, "journal": info.get("journal"),
            "recovery_copy": info.get("recovery_copy")}


def step(conn, config, run, now_fn):
    ctx = run["context"]
    info = ctx["personalization"]
    run_id = run["run_id"]
    state = run["state"]
    if state == "SCOPE_VALIDATED":
        ctx["routing_mode"] = "reviewed_local_change"
        return store.commit_step(conn, run_id, next_state="MODEL_SELECTED", reason="reviewed_change_bound",
                                 context=ctx, now=int(now_fn()))
    require(state in ("AUTHORING", "GATING"), "Invalid personalized execution state")
    with _lock(config, run_id) as directory:
        require(store.load_run(conn, run_id)["state"] == state, "Run moved to another step")
        started = int(now_fn())
        try:
            _lease(conn, config, run, started)
            if state == "AUTHORING":
                _prepare(config, run, info, directory)
                return store.commit_step(conn, run_id, next_state="GATING", reason="recovery_record_ready",
                                         context=ctx, now=int(now_fn()))
            sha = _final(config, run, info, directory)
            finish = int(now_fn())
            _lease(conn, config, run, finish)
            require(source.snapshot(Path(run["target_file"]))[0] == sha, "Target changed at commit")
            b = info["binding"]
            if b["base"] != source.MISSING:
                original, _, mode = source.snapshot(Path(info["recovery_copy"]) / "displaced.typ")
                require((original, mode) == (b["base"], b["mode"]), "Displaced manuscript changed")
            ctx["personalization"] = dict(info, rollback="not_needed")
            return store.commit_step(conn, run_id, next_state="DONE", reason="verified_personalized_change",
                context=ctx, current_sha256=sha, verified_gate_sha256=sha, now=finish,
                attempt_record=store.AttemptRecord(step_name="personalized_gate",
                    attempt=store.next_attempt_number(conn, run_id, "personalized_gate"),
                    status="ok", executor="math-runner", started_at=started, finished_at=finish,
                    evidence_sha256=info["gate_report_sha256"], exit_code=0))
        except BaseException as exc:
            # The database enforces GATING -> DONE. A committed pass must survive
            # an interrupt immediately after the DB transaction.
            ctx["personalization"] = info
            if store.load_run(conn, run_id)["state"] != "DONE":
                _fail(conn, config, run, directory, exc, int(now_fn()))
            if not isinstance(exc, Exception):
                raise


def recover(conn, config, run_id, expected):
    """Only restore a pending installation, never finish one from an old gate."""
    run = store.load_run(conn, run_id)
    info = run["context"].get("personalization")
    require(info and run["authorized"] and run["state"] == "GATING"
            and info["decision_sha256"] == expected and info["rollback"] == "prepared"
            and run["target_file"] == info["binding"]["target"] and run["base_sha256"] == info["binding"]["base"],
            "No matching interrupted installation")
    with _lock(config, run_id) as directory:
        require(store.load_run(conn, run_id)["state"] == "GATING", "Already finished")
        _journal(directory, info)
        now = int(time.time())
        _lease(conn, config, run, now)
        return _fail(conn, config, run, directory, None, now, recovering=True)
