"""Command-line interface for omb-runner."""
import argparse
from contextlib import closing, contextmanager, nullcontext, suppress
from pathlib import Path
import sqlite3
import sys
import time
import uuid

from . import __version__
from . import bootstrap
from .config import RunnerConfig
from . import dashboard
from .egm_search import RevisionSearch, prefetch_candidates
from .egm_semantic import prioritize
from .catalog_schema import json_text
from . import acceptance_coverage, semantic
from . import evolution
from . import lifecycle
from .spot import pool as spot_pool
from . import delivery_owner, pr_ownership
from .private_lock import file_lock
from . import state_machine as sm
from . import store, work_items


def _exit_code_for_state(state: str) -> int:
    if state == "DONE":
        return 0
    if state == "PAUSED_QUOTA":
        return 10
    if state == "PAUSED_APPROVAL":
        return 11
    if state in ("BLOCKED", "FAILED", "CANCELLED"):
        return 1
    return 0


def _default_run_id(task_id: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    short = uuid.uuid4().hex[:6]
    label = task_id.replace("/", "-").replace("\\", "-")[:50]
    return f"run-{stamp}-{label}-{short}"


def _emit(payload: dict) -> None:
    print(json_text(payload, indent=2))


@contextmanager
def _admitted_db_connection(config: RunnerConfig, *, read_only=False):
    """Open the DB under the shared admission fence. Only writers prepare the schema."""
    with sm._run_admission(config):
        if read_only and not config.db_path.exists() and not config.db_path.is_symlink():
            # On a new installation, preserve the no-history result without
            # leaving a database or migrating a later writer's new file.
            with closing(sqlite3.connect(":memory:")) as conn:
                conn.row_factory = sqlite3.Row
                conn.executescript(store.SCHEMA_SQL)
                conn.execute("PRAGMA query_only=ON")
                yield conn
            return
        with closing(store.connect(config.db_path, read_only=read_only)) as conn:
            yield conn


def main(argv=None, *, now_fn=None, deliver_runtime_base=None, status_snapshot=None) -> int:
    now_fn = time.time if now_fn is None else now_fn
    parser = argparse.ArgumentParser(description="Deterministic Python + SQLite state machine runner")
    parser.add_argument("--db", help="Override SQLite DB path")
    parser.add_argument("--state-dir", help="Override state directory")

    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", allow_abbrev=False)
    p_start.add_argument("--plan", required=True)
    p_start.add_argument("--task-id", required=True)
    p_start.add_argument("--repo")
    p_start.add_argument("--run-id")
    p_start.add_argument("--work-item-id", help="Link this run to an existing PM work item")
    p_start.add_argument("--catalog")
    p_start.add_argument("--readiness")
    p_start.add_argument("--selector-state")
    p_start.add_argument("--acceptance-plan")
    p_start.add_argument("--acceptance-results")
    p_start.add_argument("--handoff")
    p_start.add_argument("--selector-results")
    p_start.add_argument("--allow-simulation-packet", action="store_true")
    p_start.add_argument("--verify-role", action="append", dest="verify_roles")
    p_start.add_argument("--verify-spec")
    p_start.add_argument("--verify-deep-code", action="store_true")
    p_start.add_argument("--verify-code-test", action="store_true")
    p_start.add_argument("--test-cmd", action="append", dest="test_commands")
    p_start.add_argument("--copy-ignored-path", action="append", dest="copy_ignored_paths")
    p_start.add_argument("--verify-egm-docs", action="append", dest="verify_egm_docs")
    p_start.add_argument("--egm-preset", choices=["light", "feature_spec", "implementation", "full"], default="light")
    p_start.add_argument("--verify-gui-external", action="store_true")
    p_start.add_argument("--verify-gui-background", action="store_true")
    p_start.add_argument("--verify-gui-live", action="store_true")
    p_start.add_argument("--verify-gui-design", action="store_true")
    p_start.add_argument("--gui-design-skill", action="append", dest="gui_design_skills")
    p_start.add_argument("--gui-backend", choices=["auto", "cua", "agent-desktop"], default="auto")
    p_start.add_argument("--gui-artifact-path")
    p_start.add_argument("--gui-build-cmd")
    p_start.add_argument("--gui-launch-cmd")
    p_start.add_argument("--authorize-live-gui", action="store_true")
    p_start.add_argument("--decision-file")
    p_start.add_argument("--live-selector", action="store_true")
    p_start.add_argument("--authorize", action="store_true")
    p_start.add_argument("--dry-run", action="store_true")
    p_start.add_argument("--max-retries", type=int, default=2)
    p_start.add_argument("--strict-unittest-log", action="store_true")
    p_start.add_argument("--require-clean-commit", action="store_true")
    p_start.add_argument("--review-base", help="Git ref/SHA for branch-wide code-review-deep / code-test-isolated diff base")

    p_review = sub.add_parser("review", allow_abbrev=False)
    p_review.add_argument("--repo", required=True)
    p_review.add_argument("--candidate-sha", help="Exact clean merge candidate SHA from trusted CI")
    p_review.add_argument("--base", help="Base ref/SHA for branch-wide diff (defaults to repo profile branch_base_ref)")
    p_review.add_argument("--plan", help="Read the work item from a Planner task (with --task-id)")
    p_review.add_argument("--task-id")
    p_review.add_argument("--goal", help="Optional review goal summary")
    p_review.add_argument("--routing-intent", help="Original task domain for standalone review (e.g. math)")
    p_review.add_argument("--profile", dest="requested_profile", help="Optional explicit model-selector profile id")
    p_review.add_argument("--run-id")
    p_review.add_argument("--work-item-id", help="Link this run to an existing PM work item")
    p_review.add_argument("--catalog")
    p_review.add_argument("--readiness")
    p_review.add_argument("--selector-state")
    p_review.add_argument("--verify-role", action="append", dest="verify_roles")
    p_review.add_argument("--verify-spec")
    p_review.add_argument("--verify-deep-code", action="store_true")
    p_review.add_argument("--verify-code-test", action="store_true")
    p_review.add_argument("--test-cmd", action="append", dest="test_commands")
    p_review.add_argument("--copy-ignored-path", action="append", dest="copy_ignored_paths")
    p_review.add_argument("--verify-egm-docs", action="append", dest="verify_egm_docs")
    p_review.add_argument("--egm-preset", choices=["light", "feature_spec", "implementation", "full"], default="light")
    p_review.add_argument("--acceptance-plan")
    p_review.add_argument("--verify-gui-background", action="store_true")
    p_review.add_argument("--verify-gui-live", action="store_true")
    p_review.add_argument("--verify-gui-design", action="store_true")
    p_review.add_argument("--gui-design-skill", action="append", dest="gui_design_skills")
    p_review.add_argument("--gui-backend", choices=["auto", "cua", "agent-desktop"], default="auto")
    p_review.add_argument("--gui-artifact-path")
    p_review.add_argument("--gui-build-cmd")
    p_review.add_argument("--gui-launch-cmd")
    p_review.add_argument("--authorize-live-gui", action="store_true")
    p_review.add_argument("--decision-file")
    p_review.add_argument("--live-selector", action="store_true")
    p_review.add_argument("--strict-unittest-log", action="store_true")

    for command in (p_start, p_review):
        command.add_argument("--spot-checks", choices=("normal", "urgent"),
                             help="Run operator-allowlisted Linux plan checks on Seoul workers")
        command.add_argument("--live-egm", action="store_true",
                             help="Send pinned document, code and test snippets to Gemini for codebase-details ordering")
        command.add_argument("--stage", choices=sm.verification_policy.STAGES)
        command.add_argument("--preview-policy", action="store_true", help="Print the verification plan without starting a run")

    p_deliver = sub.add_parser("deliver", allow_abbrev=False)
    pr_ownership.add_control(sub)
    from . import delivery_supplement, reviewed_repair, timeout_handoff
    delivery_supplement.options(sub)
    timeout_handoff.options(sub)
    reviewed_repair.options(sub)
    pr_ownership.add_options(p_deliver)
    adopt = sub.add_parser("adopt-verification", allow_abbrev=False)
    pr_ownership.add_options(adopt)
    for opt in ("run-id", "expected-base", "expected-head", "expected-candidate"):
        adopt.add_argument("--" + opt, required=True)
    adopt.add_argument("--authorize", action="store_true")
    adopt.add_argument("--recheck-request", help="park this unacknowledged repair for one preflight recheck")
    adopt.add_argument("--expected-review-sha256")
    adopt.add_argument("--expected-log-sha256", action="append", help="repeat in policy command order")
    adopt.add_argument("--expected-note-sha256")
    adopt.add_argument("--park", action="store_true", help="hold for an explicit later resync")
    finish = sub.add_parser("merge-verified", allow_abbrev=False)
    pr_ownership.add_options(finish)
    finish.add_argument("--pr", type=int, required=True)
    finish.add_argument("--after-pr", type=int, help="require this PR to have merged into main")
    for opt in ("expected-base", "expected-head", "expected-candidate"):
        finish.add_argument("--" + opt, required=True)
    finish.add_argument("--authorize", action="store_true")
    p_deliver.add_argument("--pr", type=int, required=True, help="GitHub pull request number")
    p_deliver.add_argument("--repo", help="Optional local repository checkout used to resolve GitHub origin")
    p_deliver.add_argument("--github-repo", help="Explicit GitHub owner/repo slug")
    p_deliver.add_argument("--origin-url", help="Optional git origin URL override")
    p_deliver.add_argument("--base-ref", default="main", help="Protected base branch name (default: main)")
    p_deliver.add_argument("--run-id")
    p_deliver.add_argument("--work-item-id", help="Link this delivery run to an existing PM work item")
    p_deliver.add_argument("--catalog")
    p_deliver.add_argument("--readiness")
    p_deliver.add_argument("--selector-state")
    p_deliver.add_argument("--profile", dest="requested_profile")
    p_deliver.add_argument("--decision-file")
    p_deliver.add_argument("--live-selector", action="store_true")
    p_deliver.add_argument("--live-egm", action="store_true")
    p_deliver.add_argument("--max-retries", type=int, default=2)
    p_deliver.add_argument("--max-base-resyncs", type=int, default=2)
    p_deliver.add_argument("--auto-merge", choices=["squash", "merge", "rebase"])
    p_deliver.add_argument("--no-fix", action="store_true")
    p_deliver.add_argument("--no-publish-status", action="store_true")
    target_group = p_deliver.add_mutually_exclusive_group()
    target_group.add_argument(
        "--exec-target", choices=["auto", "vm", "local"], default=None,
        help="Execution target for heavy review, repair, and prepush loop steps (coordinator always runs on host)",
    )
    target_group.add_argument("--vm", dest="exec_target", action="store_const", const="vm")
    target_group.add_argument("--local", dest="exec_target", action="store_const", const="local")
    p_deliver.add_argument("--vm-host", default=None, help="Optional pinned SSH host alias overriding remote.json for VM loop execution")
    p_deliver.add_argument("--vm-ssh-config", default=None, help="Optional SSH config file for --vm-host")
    p_deliver.add_argument("--preview-policy", action="store_true")
    p_deliver.add_argument("--authorize", action="store_true")
    p_deliver.add_argument("--dry-run", action="store_true")

    p_evolve = sub.add_parser("evolve", allow_abbrev=False)
    evolve_sub = p_evolve.add_subparsers(dest="evolve_command", required=True)
    p_ev_status = evolve_sub.add_parser("status", allow_abbrev=False)
    p_ev_status.add_argument("--surface", choices=["all", "common-tools", "repo-invariant", "linter", "model-selector"], default="all")
    p_ev_status.add_argument("--status", dest="proposal_status")
    p_ev_status.add_argument("--mirror-db")
    p_ev_status.add_argument("--no-mirror", action="store_true")

    p_ev_propose = evolve_sub.add_parser("propose", allow_abbrev=False)
    p_ev_propose.add_argument("--proposal-id", required=True)
    p_ev_propose.add_argument("--target-repo", default=str(Path(__file__).resolve().parents[3]))
    p_ev_propose.add_argument("--mirror-db")
    p_ev_propose.add_argument("--no-mirror", action="store_true")

    p_ev_apply = evolve_sub.add_parser("apply", allow_abbrev=False)
    p_ev_apply.add_argument("--proposal-id", required=True)
    p_ev_apply.add_argument("--target-repo", default=str(Path(__file__).resolve().parents[3]))
    p_ev_apply.add_argument("--catalog")
    p_ev_apply.add_argument("--readiness")
    p_ev_apply.add_argument("--decision-file")
    p_ev_apply.add_argument("--live-selector", action="store_true")
    p_ev_apply.add_argument("--mirror-db")
    p_ev_apply.add_argument("--no-mirror", action="store_true")
    p_ev_apply.add_argument("--authorize", action="store_true")

    p_ev_dismiss = evolve_sub.add_parser("dismiss", allow_abbrev=False)
    p_ev_dismiss.add_argument("--proposal-id", required=True)
    p_ev_dismiss.add_argument("--reason", required=True)

    p_resume = sub.add_parser("resume")
    pr_ownership.add_options(p_resume)
    g_resume = p_resume.add_mutually_exclusive_group(required=True)
    g_resume.add_argument("--run-id")
    g_resume.add_argument("--due", action="store_true")

    p_approve = sub.add_parser("approve")
    pr_ownership.add_options(p_approve)
    p_approve.add_argument("--run-id", required=True)
    p_approve.add_argument("--expected-tests", type=int, help="verified unittest count for a command timeout")
    p_approve.add_argument("--confirm-recheck", help="original review ID for the parked preflight")
    p_approve.add_argument("--approval-kind", choices=("control_plane", "protected_spec"),
                           help="Approve just the indicated pending delivery obligation")
    p_approve.add_argument("--note")
    p_approve.add_argument("--allow-spec-successors", action="store_true",
                           help="Allow identical protected-spec transitions for this registered work item")
    revoke = sub.add_parser("revoke-spec-successors")
    revoke.add_argument("--run-id", required=True, help="Original approving run")
    revoke.add_argument("--reason", required=True)
    p_approve.add_argument("--acceptance-plan")
    p_approve.add_argument("--acceptance-results")
    p_approve.add_argument("--authorize-live-gui", action="store_true")
    p_approve.add_argument("--run-now", action="store_true")

    p_status = sub.add_parser("status")
    p_status.add_argument("--run-id", required=True)
    p_status.add_argument("--history", action="store_true")

    p_list = sub.add_parser("list")
    p_list.add_argument("--state")
    p_list.add_argument("--active", action="store_true")
    p_list.add_argument("--watch", "-w", action="store_true")
    p_list.add_argument("--interval", type=float, default=1.5)
    p_list.add_argument("--once", action="store_true")

    p_watch = sub.add_parser("watch")
    p_watch.add_argument("--run-id")
    p_watch.add_argument("--active", action="store_true")
    p_watch.add_argument("--interval", type=float, default=1.5)
    p_watch.add_argument("--once", action="store_true")

    p_cancel = sub.add_parser("cancel")
    p_cancel.add_argument("--run-id", required=True)
    p_cancel.add_argument("--reason", required=True)

    sub.add_parser("gc-leases")

    p_gc_runs = sub.add_parser("gc-runs")
    p_gc_runs.add_argument("--older-than-days", type=int, default=14)
    p_gc_runs.add_argument("--gui-artifacts-only", action="store_true")
    p_gc_runs.add_argument("--no-keep-reports", action="store_true")
    p_gc_runs.add_argument("--dry-run", action="store_true")

    p_recover = sub.add_parser("recover")
    p_recover.add_argument("--run-id")
    p_recover.add_argument("--action", choices=["cancel", "mark-blocked"], default="cancel")
    p_recover.add_argument("--stale-after-sec", type=int, default=300)
    p_recover.add_argument("--dry-run", action="store_true")

    p_verify_push = sub.add_parser("verify-push")
    p_verify_push.add_argument("--repo", required=True)
    p_verify_push.add_argument("--sha")
    p_verify_push.add_argument("--target-ref")
    p_verify_push.add_argument("--base-ref", help="Optional branch base ref/SHA for branch-wide push invariant & review checks")

    p_install_hook = sub.add_parser("install-hook")
    p_install_hook.add_argument("--repo", required=True)
    p_install_hook.add_argument("--force", action="store_true")

    p_init = sub.add_parser("init")
    p_init.add_argument("--repo", required=True)
    p_init.add_argument("--preset", choices=["minimal", "strict"], default="minimal")
    p_init.add_argument("--external", action="store_true")
    p_init.add_argument("--with-checks", action="store_true")
    p_init.add_argument("--no-hook", action="store_true")
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--dry-run", action="store_true")

    sub.add_parser("doctor")

    p_check = sub.add_parser("check")
    p_check.add_argument("name", help="Built-in check name")
    p_check.add_argument("extra_args", nargs=argparse.REMAINDER, help="Arguments passed through to the check script")

    p_coverage = sub.add_parser("acceptance-coverage", allow_abbrev=False,
                                help="Compare independent requirements with planned or reported checks")
    p_coverage.add_argument("--requirements", type=Path, required=True)
    p_coverage.add_argument("--plan", type=Path, required=True)
    p_coverage.add_argument("--results", type=Path)
    semantic.add_options(p_coverage)

    p_search = sub.add_parser("egm-search", allow_abbrev=False,
                              help="Find document references and code candidates at a Git commit")
    p_search.add_argument("--repo", required=True, type=Path)
    p_search.add_argument("--revision", required=True)
    p_search.add_argument("--document", required=True, action="append")
    p_search.add_argument("--line", type=int)
    p_search.add_argument("--term", action="append", default=[])
    p_search.add_argument("--path-prefix", action="append", default=[])
    p_search.add_argument("--limit", type=int, default=5)
    semantic.add_options(p_search)

    work_items.add_commands(sub)
    args = parser.parse_args(argv)
    if args.command == "acceptance-coverage":
        try:
            result = acceptance_coverage.assess_coverage(
                RunnerConfig.from_env(), args.requirements, args.plan, args.results,
                live=args.live, decision_file=args.decision_file,
            )
        except (OSError, ValueError, RecursionError) as exc:
            _emit({"status": "error", "error": str(exc), "execution_authorized": False})
            return 2
        _emit(result)
        return 0 if result["status"] in ("preview", "evaluated") else 2
    if args.command == "egm-search":
        try:
            search = RevisionSearch(args.repo, args.revision)
            classify = args.preview or args.live or args.decision_file is not None
            review = {}
            if args.line is None:
                if args.term or args.path_prefix:
                    raise ValueError("--term and --path-prefix require --line")
                result = search.references(args.document)
                if classify:
                    result["prefetched_search"] = prefetch_candidates(
                        search, args.document, config=RunnerConfig.from_env(),
                        live=args.live, decision_file=args.decision_file,
                    )
                    review = result["prefetched_search"]["semantic"]
            else:
                if len(args.document) != 1:
                    raise ValueError("--line requires exactly one --document")
                result = search.search(args.document[0], args.line, args.term, args.path_prefix, args.limit)
                if classify:
                    review = prioritize(search, [result], RunnerConfig.from_env(),
                                        live=args.live, decision_file=args.decision_file)
                    result["semantic"] = review
        except (OSError, ValueError, RecursionError) as exc:
            print(f"egm-search: {exc}", file=sys.stderr)
            return 2
        print(json_text(result, indent=2))
        return 2 if review.get("status") in ("unavailable", "input_too_large") else 0
    try:
        config = RunnerConfig.from_env(
            state_dir=Path(args.state_dir) if args.state_dir else None,
            db_path=Path(args.db) if args.db else None,
        )
        if args.command == "merge-verified":
            _emit(delivery_owner.merge_verified(args))
            return 0
        if args.command == "ownership":
            _emit(pr_ownership.control(args))
            return 0
        if args.command == "work-item":
            guard = (sm._run_admission(config)
                     if getattr(args, "work_command", None) in ("register", "reopen", "relate", "attach")
                     else nullcontext())
            with guard:
                _emit(work_items.command(args, config.db_path, int(now_fn())))
            return 0
        if args.command == "watch":
            return dashboard.run_watch(
                config,
                run_id=args.run_id,
                active_only=args.active,
                interval=args.interval,
                once=args.once,
                now_fn=now_fn,
            )

        if args.command == "list" and args.watch:
            return dashboard.run_watch(
                config,
                active_only=args.active,
                state_filter=args.state,
                interval=args.interval,
                once=args.once,
                now_fn=now_fn,
            )

        if args.command == "install-hook":
            result = sm.install_pre_push_hook(config, repo_root=args.repo, force=args.force)
            _emit(result)
            return 0

        if args.command == "init":
            result = bootstrap.init_repo(
                config,
                repo_root=args.repo,
                preset=args.preset,
                external=args.external,
                with_checks=args.with_checks,
                install_hook=not args.no_hook,
                force=args.force,
                dry_run=args.dry_run,
            )
            _emit(result)
            return 0

        if args.command == "doctor":
            result = bootstrap.diagnose_environment(config)
            _emit(result)
            return 0

        if args.command == "check":
            return bootstrap.run_builtin_check(config, args.name, args.extra_args)

        if args.command == "resume" and args.due:
            if not config.db_path.exists():
                _emit({"schema_version": 1, "tool_version": __version__, "status": "no_db", "resumed_count": 0, "runs": []})
                return 0
            config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = config.state_dir / "resume-due.lock"
            skipped_locked = False
            should_sweep_spot = False
            results = []
            errors = []
            try:
                with sm._run_admission(config), file_lock(lock_path) as acquired:
                    if not acquired:
                        skipped_locked = True
                    else:
                        with closing(store.connect(config.db_path)) as conn:
                            has_spot_runs = conn.execute(
                                "SELECT 1 FROM runs WHERE CASE WHEN json_valid(context_json) "
                                "THEN json_extract(context_json, '$.spot_checks') IS NOT NULL ELSE 0 END LIMIT 1"
                            ).fetchone() is not None
                            is_default_db = (
                                not args.db
                                and not args.state_dir
                                and config.db_path.resolve() == RunnerConfig().db_path.resolve()
                            )
                            should_sweep_spot = is_default_db or has_spot_runs
                            due_runs = store.list_due_quota_runs(conn, now=int(now_fn()))
                            for entry in due_runs:
                                saved = store.load_run(conn, entry["run_id"])["context"]
                                if saved.get("deliver_mode") and not saved.get("delivery_detached"):
                                    continue
                                try:
                                    results.append(sm.resume_run(conn, config, entry["run_id"], expected_run=entry, now_fn=now_fn))
                                except pr_ownership.OwnershipError:
                                    continue
                                except sm.RunnerError as exc:
                                    if conn.in_transaction:
                                        raise
                                    errors.append({"run_id": entry["run_id"], "error": str(exc)})
            except BaseException as exc:
                if should_sweep_spot:
                    with suppress(Exception):
                        spot_pool.release_due(now_fn=now_fn)
                if isinstance(exc, OSError):
                    raise store.StoreError(str(exc)) from exc
                raise
            if skipped_locked:
                _emit({"schema_version": 1, "tool_version": __version__, "status": "skipped_locked", "resumed_count": 0, "runs": []})
                return 0
            cleanup = spot_pool.release_due(now_fn=now_fn) if should_sweep_spot else {}
            report = {"schema_version": 1, "tool_version": __version__, "status": "ok",
                      "resumed_count": len(results), "runs": results, **cleanup}
            if errors:
                report.update(status="error", error=errors[0]["error"], errors=errors)
            _emit(report)
            return 2 if errors else 0

        preview = getattr(args, "preview_policy", False)
        inspect_handoff = args.command in ("inspect-prepush", "inspect-timeout", "inspect-reviewed-failure")
        if args.command == "status" and status_snapshot is not None:
            connection = nullcontext(status_snapshot)
        elif args.command == "list":
            # The dashboard opens its own read transaction. Do not migrate first.
            if config.db_path.is_symlink():
                raise store.StoreError("refusing symlink database path")
            connection = sm._run_admission(config) if config.db_path.exists() else nullcontext()
        elif inspect_handoff or args.command in ("status", "verify-push") or (
            args.command in ("gc-runs", "recover") and args.dry_run
        ):
            connection = _admitted_db_connection(config, read_only=True)
        else:
            connection = nullcontext() if preview else _admitted_db_connection(config)
        with connection as conn:
            if inspect_handoff:
                # End the schema check's read snapshot. Unlike a status page,
                # inspection must observe changes across successive source
                # reads under the PR driver. The connection remains read-only.
                conn.rollback()
            if args.command == "start":
                run_id = args.run_id or _default_run_id(args.task_id)
                summary = sm.start_run(
                    conn,
                    config,
                    run_id=run_id,
                    work_item_id=args.work_item_id,
                    stage=args.stage,
                    preview_policy=preview,
                    spot_checks=args.spot_checks,
                    plan_path=args.plan,
                    task_id=args.task_id,
                    repo_root=args.repo,
                    catalog_path=args.catalog,
                    readiness_path=args.readiness,
                    selector_state_path=args.selector_state,
                    acceptance_plan_path=args.acceptance_plan,
                    acceptance_results_path=args.acceptance_results,
                    handoff_path=args.handoff,
                    selector_results_path=args.selector_results,
                    allow_simulation_packet=args.allow_simulation_packet,
                    verify_roles=args.verify_roles,
                    verify_spec_path=args.verify_spec,
                    verify_deep_code=args.verify_deep_code,
                    verify_code_test=args.verify_code_test,
                    test_commands=args.test_commands,
                    copy_ignored_paths=args.copy_ignored_paths,
                    verify_egm_docs=args.verify_egm_docs,
                    egm_preset=args.egm_preset,
                    verify_gui_external=args.verify_gui_external,
                    verify_gui_background=args.verify_gui_background,
                    verify_gui_live=args.verify_gui_live,
                    verify_gui_design=args.verify_gui_design,
                    gui_design_skills=args.gui_design_skills,
                    gui_backend=args.gui_backend,
                    gui_artifact_path=args.gui_artifact_path,
                    gui_build_cmd=args.gui_build_cmd,
                    gui_launch_cmd=args.gui_launch_cmd,
                    authorize_live_gui=args.authorize_live_gui,
                    decision_file=args.decision_file,
                    live_selector=args.live_selector,
                    live_egm=args.live_egm,
                    authorized=args.authorize,
                    dry_run=args.dry_run,
                    max_retries=args.max_retries,
                    strict_unittest_log=args.strict_unittest_log,
                    require_clean_commit=args.require_clean_commit,
                    review_base=args.review_base,
                    now_fn=now_fn,
                )
                _emit(summary)
                return 0 if preview else _exit_code_for_state(summary["state"])

            if args.command == "review":
                run_id = args.run_id or (None if args.candidate_sha is not None else _default_run_id("REVIEW"))
                summary = sm.start_review_run(
                    conn,
                    config,
                    run_id=run_id,
                    work_item_id=args.work_item_id,
                    stage=args.stage,
                    preview_policy=preview,
                    spot_checks=args.spot_checks,
                    repo_root=args.repo,
                    plan_path=args.plan,
                    task_id=args.task_id,
                    base_ref=args.base,
                    candidate_sha=args.candidate_sha,
                    goal=args.goal,
                    routing_intent=args.routing_intent,
                    requested_profile=args.requested_profile,
                    catalog_path=args.catalog,
                    readiness_path=args.readiness,
                    selector_state_path=args.selector_state,
                    verify_roles=args.verify_roles,
                    verify_spec_path=args.verify_spec,
                    verify_deep_code=args.verify_deep_code,
                    verify_code_test=args.verify_code_test,
                    test_commands=args.test_commands,
                    copy_ignored_paths=args.copy_ignored_paths,
                    verify_egm_docs=args.verify_egm_docs,
                    egm_preset=args.egm_preset,
                    acceptance_plan_path=args.acceptance_plan,
                    verify_gui_background=args.verify_gui_background,
                    verify_gui_live=args.verify_gui_live,
                    verify_gui_design=args.verify_gui_design,
                    gui_design_skills=args.gui_design_skills,
                    gui_backend=args.gui_backend,
                    gui_artifact_path=args.gui_artifact_path,
                    gui_build_cmd=args.gui_build_cmd,
                    gui_launch_cmd=args.gui_launch_cmd,
                    authorize_live_gui=args.authorize_live_gui,
                    decision_file=args.decision_file,
                    live_selector=args.live_selector,
                    live_egm=args.live_egm,
                    strict_unittest_log=args.strict_unittest_log,
                    now_fn=now_fn,
                )
                _emit(summary)
                if preview:
                    return 0
                exit_code = _exit_code_for_state(summary["state"])
                if summary["state"] != "DONE":
                    return exit_code or 1
                return exit_code

            if args.command == "resume":
                summary = sm.resume_run(
                    conn, config, args.run_id, now_fn=now_fn, owner_session=args.owner_session,
                    detached=args.detached, takeover=args.takeover,
                )
                _emit(summary)
                return _exit_code_for_state(summary["state"])

            if args.command == "revoke-spec-successors":
                if not args.reason.strip():
                    raise ValueError("revocation_reason_required")
                changed = conn.execute("""
                    UPDATE spec_successor_grants SET revoked_at=?,revocation_reason=?
                    WHERE revoked_at IS NULL AND event_seq IN
                      (SELECT seq FROM transition_events WHERE run_id=?)
                """, (int(now_fn()), args.reason, args.run_id)).rowcount
                if not changed:
                    raise ValueError("no_active_spec_successor_grant")
                _emit({"run_id": args.run_id, "revoked": changed})
                return 0

            if args.command == "approve":
                summary = sm.approve_run(
                    conn,
                    config,
                    args.run_id,
                    note=args.note,
                    owner_session=args.owner_session, detached=args.detached, takeover=args.takeover,
                    approval_kind=args.approval_kind, expected_tests=args.expected_tests,
                    confirm_recheck=args.confirm_recheck,
                    allow_spec_successors=args.allow_spec_successors,
                    acceptance_plan_path=args.acceptance_plan,
                    acceptance_results_path=args.acceptance_results,
                    authorize_live_gui=args.authorize_live_gui,
                    run_now=args.run_now,
                    now_fn=now_fn,
                )
                _emit(summary)
                if args.run_now:
                    return _exit_code_for_state(summary["state"])
                if summary.get("error") or summary.get("state") in ("BLOCKED", "FAILED", "CANCELLED"):
                    return 2 if summary.get("error") else 1
                return 0

            if args.command == "status":
                summary = sm.build_summary(conn, args.run_id)
                if args.history:
                    summary["attempts"] = store.list_step_attempts(conn, args.run_id)
                    summary["transitions"] = store.list_transition_events(conn, args.run_id)
                _emit(summary)
                return 0

            if args.command == "list":
                snap = dashboard.collect_runs_snapshot(
                    config,
                    active_only=args.active,
                    state_filter=args.state,
                    now=int(now_fn()),
                )
                rows = [
                    {
                        "run_id": r["run_id"],
                        "plan_id": r["plan_id"],
                        "task_id": r["task_id"],
                        "repo_name": r["repo_name"],
                        "state": r["state"],
                        "is_active": r["is_active"],
                        "stalled": r["stalled"],
                        "current_step": r["current_step"],
                        "verifications_done": r["verifications_done"],
                        "verifications_total": r["verifications_total"],
                        "retry_count": r["retry_count"],
                        "max_retries": r["max_retries"],
                        "pause_reason": r["pause_reason"],
                        "resume_after": r["resume_after"],
                        "created_at": r["created_at"],
                        "updated_at": r["updated_at"],
                        "elapsed_sec": r["elapsed_sec"],
                    }
                    for r in snap["runs"]
                ]
                _emit({"schema_version": 1, "tool_version": __version__, "count": len(rows), "counts": snap["counts"], "runs": rows})
                return 0

            if args.command == "cancel":
                summary = sm.cancel_run(conn, args.run_id, reason=args.reason, now_fn=now_fn, config=config)
                _emit(summary)
                return 0

            if args.command == "gc-leases":
                removed = store.gc_expired_leases(conn, now=int(now_fn()))
                _emit({"schema_version": 1, "tool_version": __version__, "removed": removed})
                return 0

            if args.command == "gc-runs":
                summary = lifecycle.gc_runs(
                    conn,
                    config,
                    older_than_days=args.older_than_days,
                    prune_gui_artifacts_only=args.gui_artifacts_only,
                    keep_reports=not args.no_keep_reports,
                    dry_run=args.dry_run,
                    now=int(now_fn()),
                )
                _emit(summary)
                return 0

            if args.command == "recover":
                summary = lifecycle.recover_stalled_runs(
                    conn,
                    config,
                    action=args.action,
                    run_id=args.run_id,
                    stale_after_sec=args.stale_after_sec,
                    dry_run=args.dry_run,
                    now=int(now_fn()),
                )
                _emit(summary)
                return 0

            if args.command in ("inspect-reviewed-failure", "adopt-reviewed-repair"):
                _emit(reviewed_repair.command(conn, config, args))
                return 0

            if args.command in ("inspect-timeout", "adopt-timeout"):
                _emit(timeout_handoff.command(conn, config, args))
                return 0

            if args.command in ("inspect-prepush", "hold-prepush", "adopt-prepush"):
                _emit(delivery_supplement.command(conn, config, args))
                return 0

            if args.command == "adopt-verification":
                pins = (args.recheck_request, args.expected_review_sha256,
                        args.expected_log_sha256, args.expected_note_sha256)
                if any(x is not None for x in pins):
                    from . import delivery_recheck
                    if not (all(pins) and args.authorize and args.park and args.takeover and not args.detached):
                        raise ValueError("preflight handoff requires all pins, --park, --takeover and --authorize")
                    summary = delivery_recheck.adopt(
                        conn, config, args.run_id, expected=(args.expected_base, args.expected_head, args.expected_candidate),
                        generation=args.takeover, session=args.owner_session, op_id=args.recheck_request,
                        review_hash=args.expected_review_sha256, log_hashes=args.expected_log_sha256,
                        note_hash=args.expected_note_sha256, now_fn=now_fn)
                    _emit(summary)
                    return _exit_code_for_state(summary["state"])
                summary = delivery_owner.adopt_verification(
                    conn, config, args.run_id, expected_base=args.expected_base, expected_head=args.expected_head,
                    expected_candidate=args.expected_candidate, authorize=args.authorize, park=args.park,
                    session=args.owner_session, detached=args.detached, takeover=args.takeover, now_fn=now_fn,
                )
                _emit(summary)
                return _exit_code_for_state(summary["state"])

            if args.command == "deliver":
                run_id = args.run_id or _default_run_id(f"deliver-pr-{args.pr}")
                summary = sm.start_deliver_run(
                    conn,
                    config,
                    run_id=run_id,
                    pr=args.pr,
                    repo_root=args.repo,
                    github_repo=args.github_repo,
                    origin_url=args.origin_url,
                    base_ref=args.base_ref,
                    expected_base_sha=deliver_runtime_base,
                    work_item_id=args.work_item_id,
                    catalog_path=args.catalog,
                    readiness_path=args.readiness,
                    selector_state_path=args.selector_state,
                    requested_profile=args.requested_profile,
                    decision_file=args.decision_file,
                    live_selector=args.live_selector,
                    live_egm=args.live_egm,
                    max_retries=args.max_retries,
                    max_base_resyncs=args.max_base_resyncs,
                    auto_merge=args.auto_merge,
                    no_fix=args.no_fix,
                    publish_status=not args.no_publish_status,
                    exec_target=args.exec_target,
                    vm_host=args.vm_host,
                    vm_ssh_config=args.vm_ssh_config,
                    owner_session=args.owner_session, detached=args.detached, takeover=args.takeover,
                    preview_policy=args.preview_policy,
                    authorize=args.authorize,
                    dry_run=args.dry_run,
                    now_fn=now_fn,
                )
                _emit(summary)
                return 0 if args.preview_policy else _exit_code_for_state(summary["state"])

            if args.command == "evolve":
                mirror_path = None
                if getattr(args, "mirror_db", None) and not args.no_mirror:
                    mirror_path = Path(args.mirror_db)
                if args.evolve_command == "status":
                    proposals = evolution.list_proposals(
                        conn,
                        mirror_db_path=mirror_path,
                        surface=args.surface,
                        status=args.proposal_status,
                    )
                    _emit({
                        "schema_version": 1,
                        "tool_version": __version__,
                        "count": len(proposals),
                        "proposals": proposals,
                    })
                    return 0
                if args.evolve_command == "propose":
                    packet = evolution.generate_proposal_packet(
                        conn,
                        config,
                        args.proposal_id,
                        target_repo=args.target_repo,
                        mirror_db_path=mirror_path,
                        now=int(now_fn()),
                    )
                    _emit(packet)
                    return 0
                if args.evolve_command == "apply":
                    result = evolution.apply_proposal(
                        conn,
                        config,
                        args.proposal_id,
                        target_repo=args.target_repo,
                        authorize=args.authorize,
                        live_selector=args.live_selector,
                        decision_file=args.decision_file,
                        catalog_path=args.catalog,
                        readiness_path=args.readiness,
                        mirror_db_path=mirror_path,
                        now_fn=now_fn,
                    )
                    _emit(result)
                    return _exit_code_for_state(result["status"])
                if args.evolve_command == "dismiss":
                    updated = evolution.dismiss_proposal(conn, args.proposal_id, reason=args.reason, now=int(now_fn()))
                    _emit(updated)
                    return 0

            if args.command == "verify-push":
                result = sm.verify_push(
                    conn,
                    config,
                    repo_root=args.repo,
                    sha=args.sha,
                    target_ref=args.target_ref,
                    base_ref=args.base_ref,
                )
                _emit(result)
                return 0 if result["passed"] else 1
    except (sm.RunnerError, sm.deliver.DeliverError, pr_ownership.OwnershipError, evolution.EvolutionError, store.StoreError, ValueError, OSError, sqlite3.Error) as exc:
        _emit({"schema_version": 1, "tool_version": __version__, "status": "error", "error": str(exc)})
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
