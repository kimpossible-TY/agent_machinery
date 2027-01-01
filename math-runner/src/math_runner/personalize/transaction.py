"""A reviewed native change goes through ordinary authorization, leases and GATING.

AUTHORING writes a private recovery record. GATING installs the exact bytes
provisionally, then either verifies those bytes or restores the original.
"""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager, nullcontext
import fcntl
import os
from pathlib import Path
import re
import stat
import sqlite3
import tempfile
from threading import Event, Thread
import time

from .. import gate, store
from .._publish import PostPublishSyncError, open_directory
from .._storage import decode, digest, read, require
from ..typst_scope import infer_repo_root, resolve_scope
from . import bundle, render, scope_args, source, storage
from .storage import rename_exclusive as _rename_exclusive


def bind(config, run_id, decision, pin, target, repo, lines, subsection, section):
    require(re.fullmatch(r"[a-zA-Z0-9][\w.-]{0,176}", run_id), "Invalid personalized run ID")
    path = storage.state_path(decision).resolve()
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
                  project_render=data["project_render"],
                  book_dependencies=data.get("book_dependencies"),
                  selected_book_dependencies=data.get("selected_book_dependencies"),
                  reviewed_visual=data["reviewed_visual"],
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
            and decision.get("book_dependencies") == info.get("book_dependencies")
            and decision.get("selected_book_dependencies") == info.get("selected_book_dependencies")
            and decision["reviewed_visual"] == info["reviewed_visual"]
            and digest(selected) == info["selected_sha256"], "Decision no longer matches this run")
    return selected


def _directory_identity(fd):
    st = os.fstat(fd)
    return [st.st_dev, st.st_ino]


def _workspace(journal, repo, *, same_volume):
    if same_volume:
        return journal / "publication"
    # Leave the entire work tree, including an enclosing Git repository if
    # the Typst project is a subdirectory or a linked worktree.
    outer = repo
    for ancestor in (repo, *repo.parents):
        if (ancestor / ".git").exists():
            outer = ancestor
    require(outer != outer.parent, "No recovery directory outside the manuscript project")
    return outer.parent / (".personalize-" + journal.name)


class PublicationPaths:
    """Names used for reporting, with pinned directories for filesystem access."""

    def __init__(self, journal, target, journal_fd, target_fd):
        self.journal = journal
        self.target = target
        self.work = None
        self.fds = {journal: journal_fd, target.parent: target_fd}

    def stat(self, path):
        return os.stat(path.name, dir_fd=self.fds[path.parent], follow_symlinks=False)

    def identity(self, path):
        try:
            st = self.stat(path)
        except FileNotFoundError:
            return None
        return st.st_dev, st.st_ino

    def snapshot(self, path):
        return source.snapshot(path, dir_fd=self.fds[path.parent])

    def move(self, src, dest):
        _rename_exclusive(src, dest, src_dir_fd=self.fds[src.parent], dst_dir_fd=self.fds[dest.parent])

    def write(self, path, data, mode=0o600):
        storage.write(path, data, mode, dir_fd=self.fds[path.parent])

    def unlink(self, path, *, missing_ok=False):
        fd = self.fds[path.parent]
        try:
            os.unlink(path.name, dir_fd=fd)
        except FileNotFoundError:
            if not missing_ok:
                raise
        else:
            os.fsync(fd)

    def check_route(self):
        for directory, fd in self.fds.items():
            with open_directory(directory, canonical=True) as current:
                require(_directory_identity(current) == _directory_identity(fd), "Source route changed")

    def publication_parents(self):
        return [_directory_identity(self.fds[path]) for path in (self.target.parent, self.work)]


def _open_paths(stack, journal, info, *, create):
    b = info["binding"]
    target = Path(b["target"])
    journal_fd = stack.enter_context(open_directory(journal, canonical=True))
    record = None if create else _publication(journal, info, journal_fd)
    if record and "workspace" in record:
        info["recovery_copy"] = record["workspace"]
    target_fd = stack.enter_context(open_directory(target.parent, canonical=True))
    paths = PublicationPaths(journal, target, journal_fd, target_fd)
    target_id = _directory_identity(target_fd)
    same_volume = _directory_identity(journal_fd)[0] == target_id[0]
    legacy_work = target.parent / (".personalize-" + journal.name)
    if record is None:
        work = _workspace(journal, Path(b["repo"]), same_volume=same_volume)
    elif "parents" in record:
        require(record["parents"][0] == target_id, "Source route changed")
        work = Path(record["workspace"])
        require(work == journal / "publication" or work.name == legacy_work.name,
                "Invalid recovery directory")
    else:
        # Older journals used a sibling workspace when state was on a
        # different device. Continue to recover those installations.
        work = Path(record["workspace"]) if "workspace" in record else (
            journal / "publication" if same_volume else legacy_work)
        require(work in (journal / "publication", legacy_work), "Invalid recovery directory")
    try:
        pinned_parent = paths.fds.get(work.parent)
        parent = (open_directory(work.parent, canonical=True) if pinned_parent is None
                  else nullcontext(pinned_parent))
        with parent as parent_fd:
            parent_device = _directory_identity(parent_fd)[0]
            if not create and record is None and parent_device != target_id[0]:
                return paths
            require(parent_device == target_id[0],
                    "No recovery directory on the manuscript volume outside its Git work tree")
            if create or (record is not None and "workspace" not in record):
                try:
                    os.mkdir(work.name, mode=0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                os.fsync(parent_fd)
            fd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        if create or record is not None:
            raise
        return paths
    stack.callback(os.close, fd)
    st = os.fstat(fd)
    require(st.st_dev == target_id[0] and st.st_uid == os.getuid() and not st.st_mode & 0o077,
            "Unsafe publication directory")
    if record and "parents" in record:
        require(record["parents"][1] == _directory_identity(fd), "Recovery directory changed")
    paths.work = work
    paths.fds[work] = fd
    return paths


def _replace(target, expected, data, mode, expected_mode, *, paths):
    """Retain the displaced inode before publishing the reviewed manuscript."""
    work, journal = paths.work, paths.journal
    temp = work / "candidate.typ"
    paths.write(temp, data, mode)
    candidate = paths.stat(temp)
    os.fsync(paths.fds[work])
    pending = journal / "publication.pending"
    paths.write(pending, storage.json_bytes({
        "device": candidate.st_dev, "inode": candidate.st_ino, "mtime_ns": candidate.st_mtime_ns,
        "sha256": digest(data), "mode": mode, "workspace": str(work),
        "parents": paths.publication_parents()}))
    paths.move(pending, journal / "publication.json")
    paths.check_route()
    initial = paths.identity(target)
    current, _, permissions = paths.snapshot(target)
    require((current, permissions) == (expected, expected_mode), "Concurrent target change")
    if expected != source.MISSING:
        original = work / "displaced.typ"
        paths.move(target, original)
        current, _, permissions = paths.snapshot(original)
        require((paths.identity(original), current, permissions) == (initial, expected, expected_mode),
                "Concurrent target change")
    paths.check_route()
    paths.move(temp, target)
    paths.check_route()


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
    staging = Path(tempfile.mkdtemp(dir=directory, prefix=".reviewed-"))
    if original is not None:
        storage.write(staging / "original.typ", original)
    candidate = staging / "selected.typ"
    storage.write(candidate, data, 0o400)
    scope = resolve_scope(candidate, **b["scope_args"])
    require(scope.to_dict() == b["scope"], "Review the new candidate scope")
    ready, _, _, check = gate.run_scope_stage1_preflight(
        config, candidate, scope=scope, repo_root=Path(b["repo"]), lexicon=run["context"]["lexicon"])
    info["gate_stage"] = check["failed_stage"]
    require(ready, "Candidate preflight failed")
    storage.sync_directory(staging)
    storage.sync_directory(directory)
    info.update(journal=str(staging), rollback="prepared", error=None, gate_stage=None)


def _journal(directory, info):
    folder = Path(info["journal"])
    require(folder.parent == directory and folder.name.startswith((".reviewed-", "reviewed-"))
            and folder.resolve() == folder and folder.is_dir(), "Recovery directory mismatch")
    return folder


def _publication(journal, info, journal_fd):
    try:
        raw, _ = storage.read_regular("publication.json", 4096, dir_fd=journal_fd)
        record = decode(raw)
    except FileNotFoundError:
        return None
    keys = {"device", "inode", "sha256", "mode"}
    workspace_keys = keys | {"workspace", "mtime_ns"}
    new_mode = info["binding"]["mode"]
    if new_mode is None:
        new_mode = 0o600
    require(isinstance(record, dict) and set(record) in (keys, workspace_keys, workspace_keys | {"parents"})
            and type(record["device"]) is int and type(record["inode"]) is int
            and type(record["mode"]) is int and record["mode"] == new_mode
            and record["sha256"] == info["selected_sha256"]
            and type(record.get("mtime_ns", 0)) is int
            and ("workspace" not in record or isinstance(record["workspace"], str)),
            "Invalid publication record")
    if "parents" in record:
        parents = record["parents"]
        require(isinstance(parents, list) and len(parents) == 2 and all(
            isinstance(pair, list) and len(pair) == 2 and all(type(i) is int for i in pair)
            for pair in parents), "Invalid publication directory identities")
    return record


def _original(paths, binding, *, legacy):
    work, target = paths.work, paths.target
    actual = binding["base"], binding["mode"]
    displaced = work / "displaced.typ"
    if binding["base"] == source.MISSING:
        return "creation_removed"
    if paths.identity(displaced) is not None:
        # An editor can keep writing to the displaced inode. Restore those
        # bytes along with the original inode.
        paths.move(displaced, target)
    elif legacy:
        backup, _ = storage.read_regular("original.typ", 1 << 20, dir_fd=paths.fds[paths.journal])
        require(digest(backup) == binding["base"], "Damaged recovery copy")
        copy = work / "original-copy.typ"
        if paths.identity(copy) is None:
            pending = work / "original-copy.pending"
            paths.unlink(pending, missing_ok=True)
            paths.write(pending, backup, binding["mode"])
            paths.move(pending, copy)
        sha, _, mode = paths.snapshot(copy)
        require((sha, mode) == actual, "Damaged staged recovery copy")
        paths.move(copy, target)
    else:
        return "conflict"
    sha, _, mode = paths.snapshot(target)
    return "restored" if (sha, mode) == actual else "conflict"


def _legacy_link(paths, withdrawn, record):
    """Recover an installation interrupted between the old link and unlink."""
    if "workspace" in record or paths.stat(withdrawn).st_nlink != 2:
        return
    identity = record["device"], record["inode"]
    require(paths.identity(withdrawn) == identity, "Concurrent manuscript replacement")
    parent = paths.target.parent
    saved = paths.work / "legacy-link.typ"
    if paths.identity(saved) is None:
        alias, = [parent / name for name in os.listdir(paths.fds[parent])
                  if name.startswith(".personalize-") and paths.identity(parent / name) == identity]
        paths.move(alias, saved)
    require(paths.identity(saved) == identity, "Concurrent publication alias change")
    paths.unlink(saved)


def _matches_publication(paths, path, record):
    before = paths.stat(path)
    sha, _, mode = paths.snapshot(path)
    st = paths.stat(path)
    return (before.st_dev, before.st_ino, before.st_ctime_ns) == (st.st_dev, st.st_ino, st.st_ctime_ns) and (
        st.st_dev, st.st_ino, sha, mode, st.st_mtime_ns) == (
        record["device"], record["inode"], record["sha256"], record["mode"],
        record.get("mtime_ns", st.st_mtime_ns))


def _restore(info, paths):
    """Capture the live inode before checking it and never clobber a new file."""
    b = info["binding"]
    journal, work, target = paths.journal, paths.work, paths.target
    record = _publication(journal, info, paths.fds[journal])
    if record is None:
        if work is not None:
            paths.unlink(work / "candidate.typ", missing_ok=True)
        paths.unlink(journal / "publication.pending", missing_ok=True)
        current, _, mode = paths.snapshot(target)
        return "original_intact" if (current, mode) == (b["base"], b["mode"]) else "conflict"

    require(work is not None and record.get("workspace", str(work)) == str(work),
            "Invalid recovery directory")
    if "parents" in record:
        require(record["parents"] == paths.publication_parents(), "Recovery directory changed")
    info["recovery_copy"] = str(work)
    identity = record["device"], record["inode"]
    staged = work / "candidate.typ"
    staged_identity = paths.identity(staged)
    unpublished = staged_identity == identity
    require(staged_identity is None or unpublished, "Unexpected staged manuscript")
    withdrawn = work / "withdrawn.typ"
    initial = paths.identity(target)
    withdraw_sync_failed = False
    if initial == identity and not unpublished:
        try:
            paths.move(target, withdrawn)
        except PostPublishSyncError:
            # Rename already exposed withdrawn; continue restoring original so target is never left empty.
            if paths.identity(target) is not None or paths.identity(withdrawn) != identity:
                return "conflict"
            withdraw_sync_failed = True
    elif initial is not None:
        current, _, mode = paths.snapshot(target)
        if (current, mode) != (b["base"], b["mode"]) or paths.identity(work / "displaced.typ") is not None:
            return "conflict"
        if paths.identity(withdrawn) is not None and not _matches_publication(paths, withdrawn, record):
            return "conflict"
        if unpublished:
            paths.unlink(staged)
        return "original_intact"
    elif not unpublished and paths.identity(withdrawn) is None:
        # Preserve an external deletion and retain the previous manuscript.
        return "conflict"

    if paths.identity(withdrawn) is not None:
        try:
            _legacy_link(paths, withdrawn, record)
            matches = _matches_publication(paths, withdrawn, record)
        except (OSError, ValueError):
            matches = False
        if not matches:
            paths.move(withdrawn, target)
            return "conflict"

    # A writer with the withdrawn inode open may save after validation.
    result = _original(paths, b, legacy="workspace" not in record)
    if withdraw_sync_failed and b["base"] == source.MISSING and result != "conflict":
        os.fsync(paths.fds[target.parent])
        if paths.fds[work] != paths.fds[target.parent]:
            os.fsync(paths.fds[work])
    if paths.identity(withdrawn) is not None and not _matches_publication(paths, withdrawn, record):
        return "conflict"
    if unpublished and result != "conflict":
        paths.unlink(staged)
    return result


def _check_gate(report, info, pdfs, snapshot):
    binding = info["binding"]
    compiled = report["compile_check"]
    doc = report["document_result"]
    rows = report["subsection_results"]
    require(report["command"] == "gate" and report["target_file"] == binding["target"]
            and report["source_snapshot"] == str(snapshot)
            and report["repo_root"] == binding["repo"] and report["scope"] == binding["scope"]
            and report["dry_run"] is False and report["passed"] is True and report["failed_stage"] is None
            and report["gemini_api_called"] is True and not report["defects"]
            and report.get("semantic_cache_policy", "disabled") == "disabled"
            and not int((report.get("semantic_cache") or {}).get("hits") or 0)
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
    stamps, actual = {}, {}
    for theme, path in pdfs.items():
        require(report["output_pdfs"][theme] == str(path) and path.resolve() == path,
                "Wrong output locations")
        raw = read(path, render.LIMIT)
        require(raw.startswith(b"%PDF-"), "Missing final PDF")
        stamps[theme] = digest(raw)
        actual[theme] = render.inspect_pdf(raw)
    require(len(set(stamps.values())) == 2, "Same output in both themes")
    require(render.visible_pair(actual) and actual == info["reviewed_visual"],
            "Final pages differ from the two reviewed renderings")
    if info["project_render"]:
        gate_deps = doc.get("compiled_inputs")
        require(
            isinstance(gate_deps, dict)
            and "main.typ" in gate_deps
            and all(isinstance(k, str) and isinstance(v, str) for k, v in gate_deps.items()),
            "Final book verification did not report compiled input dependencies",
        )
        expected_deps = info.get("selected_book_dependencies")
        if expected_deps is None:
            expected_deps = info.get("book_dependencies")
        require(
            isinstance(expected_deps, dict) and dict(sorted(gate_deps.items())) == dict(sorted(expected_deps.items())),
            "Final book dependencies differ from reviewed proposal",
        )
        bundle.verify_book_dependencies(binding, True, gate_deps)
    return stamps


class LeaseLost(ValueError):
    pass


class TargetLease:
    owner_step = "PERSONALIZED"

    def __init__(self, conn, config, run, now_fn):
        self.conn = conn
        self.config = config
        self.run_id = run["run_id"]
        self.now = now_fn
        # The reviewed path is already canonical. Resolve it only during
        # binding so a later editor save cannot move us to a different key.
        self.key, = store.build_target_lease_keys(run["target_file"], canonical=True)
        self.lost = Event()

    def acquire(self):
        ok, _ = store.acquire_leases(self.conn, run_id=self.run_id, owner_step=self.owner_step,
                                     resource_keys=[self.key], now=int(self.now()),
                                     ttl_sec=self.config.default_lease_ttl_sec)
        if not ok:
            raise LeaseLost("Target lease lost")

    def renew(self, conn):
        if self.lost.is_set() or not store.renew_lease(
                conn, resource_key=self.key, run_id=self.run_id, owner_step=self.owner_step,
                now=int(self.now()), ttl_sec=self.config.default_lease_ttl_sec):
            self.lost.set()
            raise LeaseLost("Target lease lost")

    @contextmanager
    def fenced(self):
        # Serialize filesystem mutations with acquisition by other runs.
        with store.transaction(self.conn):
            self.renew(self.conn)
            yield

    @contextmanager
    def heartbeat(self):
        stop = Event()

        def maintain():
            interval = self.config.default_lease_ttl_sec / 4
            while not stop.wait(interval):
                try:
                    with closing(store.connect(self.config.db_path)) as conn:
                        with store.transaction(conn):
                            self.renew(conn)
                except LeaseLost:
                    return
                except (OSError, sqlite3.Error):
                    # Retry transient DB access failures. Both publication
                    # and rollback still verify ownership under the DB lock.
                    continue

        worker = Thread(target=maintain, name="personalized-target-lease")
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()


def _final(config, run, info, paths, lease):
    b = info["binding"]
    target = Path(b["target"])
    staging = paths.journal
    selected = _check_decision(config, run, info)
    snapshot = staging / "selected.typ"
    require(read(snapshot, 1 << 20) == selected, "Changed installation copy")
    if b["base"] != source.MISSING:
        require(digest(read(staging / "original.typ", 1 << 20)) == b["base"], "Recovery copy changed")
    reports = staging / "gate"
    reports.mkdir(mode=0o700)
    pdfs = {t: reports / (t + ".pdf") for t in render.THEMES}
    permission = 0o600 if b["mode"] is None else b["mode"]
    with lease.fenced():
        info.update(rollback="pending", recovery_copy=str(paths.work))
        _replace(target, b["base"], selected, permission, b["mode"], paths=paths)
    mounted = str(target.relative_to(b["repo"])) if info["project_render"] else None
    ctx = run["context"]
    info["gate_stage"] = "verification"
    result = gate.run_gate(config, target, source_snapshot=snapshot, repo_root_arg=run["repo_root"],
                           replace_in_repo=mounted, **b["scope_args"],
                           output_pdf=pdfs["light"], output_dark_pdf=pdfs["dark"],
                           glossary=ctx["glossary"], lexicon=ctx["lexicon"],
                           all_proof_paragraphs=ctx["all_proof_paragraphs"],
                           compile_mode="book" if mounted is not None else ctx["compile_mode"],
                           check_compile=True, dry_run=False,
                           reports_dir=reports, standalone_themes=not info["project_render"],
                           no_cache=True, verify_book_input=True)
    info["gate_stage"] = result.get("failed_stage") or "verification"
    info["final_pdfs"] = _check_gate(result, info, pdfs, snapshot)
    bundle.recheck_inputs(info["path"], info["decision_sha256"])
    ctx.update(subsection_results=result["subsection_results"], document_result=result["document_result"],
               output_pdfs=result["output_pdfs"], scope=result["scope"],
               completed_subsections=result["scope"]["subsection_ids"])
    info.update(gate_stage="passed", gate_report_sha256=digest(result))
    return info["selected_sha256"]


def _fail(conn, config, run, directory, exc, now, *, lease, recovering=False, paths=None):
    ctx = run["context"]
    info = ctx["personalization"]
    rollback = "not_needed"
    lease_lost = False
    if recovering or info["rollback"] == "pending":
        try:
            with lease.fenced(), ExitStack() as stack:
                if paths is None:
                    paths = _open_paths(stack, _journal(directory, info), info, create=False)
                rollback = _restore(info, paths)
                paths.check_route()
        except LeaseLost:
            rollback, lease_lost = "conflict", True
        except (OSError, ValueError):
            rollback = "conflict"
    info.update(rollback=rollback, error="interrupted" if recovering else type(exc).__name__)
    info.pop("final_pdfs", None)
    ctx.update(output_pdfs=dict.fromkeys(render.THEMES), completed_subsections=[], subsection_results=[],
               document_result=None)
    try:
        sha = "UNAVAILABLE" if lease_lost else source.snapshot(Path(run["target_file"]))[0]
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
    with _lock(config, run_id) as directory, ExitStack() as stack:
        require(store.load_run(conn, run_id)["state"] == state, "Run moved to another step")
        started = int(now_fn())
        lease = TargetLease(conn, config, run, now_fn)
        paths = None
        try:
            lease.acquire()
            if state == "AUTHORING":
                _prepare(config, run, info, directory)
                return store.commit_step(conn, run_id, next_state="GATING", reason="recovery_record_ready",
                                         context=ctx, now=int(now_fn()))
            with lease.heartbeat():
                with lease.fenced():
                    paths = _open_paths(stack, _journal(directory, info), info, create=True)
                sha = _final(config, run, info, paths, lease)

            def verify_commit():
                b = info["binding"]
                bundle.verify_book_dependencies(
                    b,
                    info["project_render"],
                    info.get("selected_book_dependencies") if info.get("selected_book_dependencies") is not None else info.get("book_dependencies"),
                )
                bundle.recheck_inputs(info["path"], info["decision_sha256"])
                paths.check_route()
                if b["base"] != source.MISSING:
                    original, _, mode = paths.snapshot(paths.work / "displaced.typ")
                    require((original, mode) == (b["base"], b["mode"]), "Displaced manuscript changed")
                record = _publication(paths.journal, info, paths.fds[paths.journal])
                require(record and _matches_publication(paths, paths.target, record), "Target changed at commit")
                require(paths.snapshot(paths.target)[0] == sha, "Target changed at commit")
                paths.check_route()

            finish = int(now_fn())
            ctx["personalization"] = dict(info, rollback="not_needed")
            return store.commit_step(conn, run_id, next_state="DONE", reason="verified_personalized_change",
                context=ctx, current_sha256=sha, verified_gate_sha256=sha, now=finish, now_fn=now_fn,
                required_lease=(lease.key, lease.owner_step), commit_guard=verify_commit,
                attempt_record=store.AttemptRecord(step_name="personalized_gate",
                    attempt=store.next_attempt_number(conn, run_id, "personalized_gate"),
                    status="ok", executor="math-runner", started_at=started, finished_at=finish,
                    evidence_sha256=info["gate_report_sha256"], exit_code=0))
        except BaseException as exc:
            # The database enforces GATING -> DONE. A committed pass must survive
            # an interrupt immediately after the DB transaction.
            ctx["personalization"] = info
            if store.load_run(conn, run_id)["state"] != "DONE":
                _fail(conn, config, run, directory, exc, int(now_fn()), lease=lease, paths=paths)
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
        lease = TargetLease(conn, config, run, time.time)
        lease.acquire()
        return _fail(conn, config, run, directory, None, int(time.time()), lease=lease, recovering=True)
