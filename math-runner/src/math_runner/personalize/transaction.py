"""A reviewed native change goes through ordinary authorization, leases and GATING.

AUTHORING writes a private recovery record. GATING installs the exact bytes
provisionally, then either verifies those bytes or restores the original.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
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


def _durable(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _replace(target, expected, data, mode, expected_mode, *, journal=None, expected_identity=None):
    """Recheck the last observed bytes at publication. Creation is exclusive."""
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".personalize-", delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
            stat = os.fstat(f.fileno())
            if journal is not None:
                # Record the identity of this installation before publication. A
                # recovery only removes or replaces the exact inode published here.
                _durable(journal / "publication.json", _bytes({
                    "device": stat.st_dev, "inode": stat.st_ino,
                    "sha256": digest(data), "mode": mode}))
                _fsync(journal)
            now, _, permissions = source.snapshot(target)
            require(now == expected and permissions == expected_mode, "Concurrent target change")
            if expected_identity is not None:
                current = target.lstat()
                require((current.st_dev, current.st_ino) == expected_identity,
                        "Concurrent target replacement")
            if expected == source.MISSING:
                os.link(temp, target)
            else:
                os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
    _fsync(target.parent)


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


def _restore(directory, info):
    """Never replace a third version or a changed permission mode."""
    b = info["binding"]
    target = Path(b["target"])
    current, _, mode = source.snapshot(target)
    if (current, mode) == (b["base"], b["mode"]):
        return "original_intact"
    new_mode = b["mode"] if b["mode"] is not None else 0o600
    if current != info["selected_sha256"] or mode != new_mode:
        return "conflict"
    try:
        record = decode(read(_journal(directory, info) / "publication.json", 4096))
        installed = target.lstat()
        if (not isinstance(record, dict)
                or set(record) != {"device", "inode", "sha256", "mode"}
                or type(record["device"]) is not int or type(record["inode"]) is not int
                or type(record["mode"]) is not int
                or record["sha256"] != info["selected_sha256"] or record["mode"] != new_mode
                or (record["device"], record["inode"]) != (installed.st_dev, installed.st_ino)):
            return "conflict"
    except (OSError, ValueError):
        return "conflict"
    identity = (record["device"], record["inode"])
    if b["base"] == source.MISSING:
        current_file = target.lstat()
        if (current_file.st_dev, current_file.st_ino) != identity:
            return "conflict"
        target.unlink()
        _fsync(target.parent)
        result = "creation_removed"
    else:
        backup = read(_journal(directory, info) / "original.typ", 1 << 20)
        require(digest(backup) == b["base"], "Damaged recovery copy")
        _replace(target, current, backup, b["mode"], new_mode, expected_identity=identity)
        result = "restored"
    after, _, mode = source.snapshot(target)
    require((after, mode) == (b["base"], b["mode"]), "Restore did not reproduce the original")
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
            "current_sha256": sha, "journal": info.get("journal")}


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
