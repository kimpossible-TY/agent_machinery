"""Command-line interface for math-runner."""
from __future__ import annotations

import argparse
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import uuid

from . import __version__
from .config import MathRunnerConfig
from .gate import GateInputError, GateQuotaError, format_gate_human, run_gate
from . import state_machine as sm
from . import personalize, store, study, wiki


class _CliArgumentParser(argparse.ArgumentParser):
    review_prefix: tuple[str, ...] | None = None

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def parse_known_args(self, args=None, namespace=None):
        # Only the selected leaf delegates its remaining argv, including --help.
        if self.review_prefix is not None:
            tail = sys.argv[1:] if args is None else args
            parsed = namespace if namespace is not None else argparse.Namespace()
            parsed.review_args = [*self.review_prefix, *tail]
            return parsed, []
        return super().parse_known_args(args, namespace)

    def error(self, message: str):
        raise ValueError(message)


def _exit_code_for_state(state: str) -> int:
    if state == "DONE":
        return 0
    if state == "PAUSED_QUOTA":
        return 10
    if state == "PAUSED_APPROVAL":
        return 11
    if state in ("BLOCKED", "FAILED"):
        return 1
    return 0


def _default_run_id(target_file: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    stem = re.sub(r"[^A-Za-z0-9]+", "_", Path(target_file).stem).strip("_")[:18] or "typst"
    short = uuid.uuid4().hex[:6]
    return f"mrun-{stamp}-{stem}-{short}"


def _add_shared_state_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--db", default=argparse.SUPPRESS, help="Override SQLite DB path")
    p.add_argument("--state-dir", default=argparse.SUPPRESS, help="Override state directory")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = _CliArgumentParser(
        prog="math-runner",
        allow_abbrev=False,
        description=(
            "Standalone pure-Python + SQLite WAL state machine for 4-stage mathematical "
            "Typst gating, authoring, and context-isolated scoped repair."
        ),
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--db", default=None, help="Override SQLite DB path (or MATH_RUNNER_DB)")
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Override state directory (or MATH_RUNNER_STATE_DIR)",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    study.register(sub)
    personalize.register(sub, _add_shared_state_flags)

    review = sub.add_parser("review", help="Preview math advice or evaluate explicitly. See review --help.")
    review.review_prefix = ()
    p_wiki = sub.add_parser("wiki", help="Inspect, propose, or apply theorem card updates.")
    _add_shared_state_flags(p_wiki)
    wiki_commands = p_wiki.add_subparsers(dest="wiki_command", required=True)
    impact = wiki_commands.add_parser("impact", help="Trace changed theorem applications. Alias of review impact.")
    impact.review_prefix = ("impact",)
    for name, help_text in (
        ("status", "Inspect changed source statements without running an agent."),
        ("propose", "Generate and review updates while leaving the book untouched."),
        ("apply", "Apply a previously reviewed proposal."),
    ):
        command = wiki_commands.add_parser(name, help=help_text)
        _add_shared_state_flags(command)
        command.add_argument("--repo-root", required=True, type=Path, help="Typst project root.")
        command.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON.")
        if name == "propose":
            command.add_argument("--model", help="Codex model override.")
            command.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "default"))
        if name == "apply":
            command.add_argument("proposal_id", help="ID returned by wiki propose.")

    # 1. gate
    p_gate = sub.add_parser(
        "gate",
        help="Read-only deterministic 4-stage hard gate (typst-lint -> section-check -> reader-check -> document-check).",
    )
    _add_shared_state_flags(p_gate)
    p_gate.add_argument("file", help="Path to target .typ file.")
    p_gate.add_argument("--lines", default=None, help="Scoped line range START:END (e.g. 171:184).")
    p_gate.add_argument("--subsection", dest="subsection_id", default=None, help="Subsection ID (e.g. S01).")
    p_gate.add_argument(
        "--section",
        action="store_true",
        help="Sequential S01..S0k gate + full-document light/dark multimodal check (default when --lines/--subsection omitted).",
    )
    p_gate.add_argument(
        "--document",
        action="store_true",
        help="Also run Stage 4 document-check --theme both after --subsection or --lines.",
    )
    p_gate.add_argument("--check-compile", action="store_true", help="Compile the candidate before semantic checks.")
    p_gate.add_argument("--repo-root", default=None, help="Typst project root (auto-inferred if omitted).")
    p_gate.add_argument(
        "--replace-in-repo",
        default=None,
        help="Relative path inside --repo-root for candidate file excerpt compilation.",
    )
    p_gate.add_argument("--output-pdf", default=None, help="Output path for light-theme excerpt PDF.")
    p_gate.add_argument("--output-dark-pdf", default=None, help="Output path for dark-theme excerpt PDF.")
    p_gate.add_argument("--glossary", default=None, help="Optional glossary text or path to glossary file.")
    p_gate.add_argument(
        "--lexicon",
        default=None,
        help="Optional path to project lexicon.yaml (auto-discovers <repo-root>/rules/lexicon.yaml if omitted).",
    )
    p_gate.add_argument(
        "--all-proof-paragraphs",
        action="store_true",
        help="Evaluate all paragraphs inside #proof[...] blocks in reader-check.",
    )
    p_gate.add_argument(
        "--compile-mode",
        choices=("auto", "section", "book"),
        default=None,
        help="Optional Typst compile mode for Stage 4 document-check (auto|section|book; defaults to linter default 'auto').",
    )
    p_gate.add_argument(
        "--dry-run",
        action="store_true",
        help="Run Stage 1 live AST check and Stage 2-4 offline mock payloads without Gemini API calls.",
    )
    p_gate.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON report.")

    # 2. run
    p_run = sub.add_parser(
        "run",
        help="Stateful authoring/verification run with context-isolated SCOPED_FIX_LOOP and SQLite checkpoints.",
    )
    _add_shared_state_flags(p_run)
    p_run.add_argument("file", help="Path to target .typ file.")
    p_run.add_argument("--lines", default=None, help="Scoped line range START:END (e.g. 171:184).")
    p_run.add_argument("--subsection", dest="subsection_id", default=None, help="Subsection ID (e.g. S01).")
    p_run.add_argument(
        "--section",
        action="store_true",
        help="Sequential S01..S0k execution + full-document light/dark check (default when --lines/--subsection omitted).",
    )
    p_run.add_argument(
        "--document",
        action="store_true",
        help="Also run Stage 4 document-check --theme both after --subsection or --lines.",
    )
    g_prompt = p_run.add_mutually_exclusive_group()
    g_prompt.add_argument("--prompt", default=None, help="Inline authoring prompt (runs AUTHORING before GATING).")
    g_prompt.add_argument("--prompt-file", default=None, help="Path to authoring prompt file.")
    g_prompt.add_argument("--personalized", type=Path, help="A reviewed personalized decision for this file.")
    p_run.add_argument("--expect-personalized-sha256", help="Pin from personalize decide.")
    p_run.add_argument("--repo-root", default=None, help="Typst project root (auto-inferred if omitted).")
    p_run.add_argument("--replace-in-repo", default=None, help="Relative path inside --repo-root.")
    p_run.add_argument(
        "--cli",
        choices=("codex", "agy", "opencode"),
        default=None,
        help="Direct local CLI executor for interactive sessions.",
    )
    p_run.add_argument("--model", default=None, help="Explicit model ID for --cli.")
    p_run.add_argument(
        "--effort",
        choices=("low", "medium", "high", "xhigh", "default"),
        default=None,
        help="Optional reasoning effort override.",
    )
    p_run.add_argument("--profile", dest="profile_id", default=None, help="Explicit model-selector profile ID.")
    p_run.add_argument("--catalog", default=None, help="Override model-selector catalog JSON path.")
    p_run.add_argument("--readiness", default=None, help="Override model-selector readiness JSON path.")
    p_run.add_argument("--selector-state", default=None, help="Override model-selector SQLite state path.")
    p_run.add_argument("--decision-file", default=None, help="Offline model-selector decision JSON file.")
    p_run.add_argument("--live-selector", action="store_true", help="Invoke live model-selector recommendation.")
    p_run.add_argument("--run-id", default=None, help="Custom run ID.")
    p_run.add_argument("--check-compile", action="store_true", help="Also compile existing scoped drafts before semantic checks (automatic when authoring).")
    p_run.add_argument("--max-retries", type=int, default=2, help="Max SCOPED_FIX_LOOP retries per scope (default: 2).")
    p_run.add_argument("--output-pdf", default=None, help="Output path for light-theme preview PDF.")
    p_run.add_argument("--output-dark-pdf", default=None, help="Output path for dark-theme preview PDF.")
    p_run.add_argument("--glossary", default=None, help="Optional glossary text or file path.")
    p_run.add_argument(
        "--lexicon",
        default=None,
        help="Optional path to project lexicon.yaml (auto-discovers <repo-root>/rules/lexicon.yaml if omitted).",
    )
    p_run.add_argument("--all-proof-paragraphs", action="store_true", help="Forward --all-proof-paragraphs to reader-check.")
    p_run.add_argument(
        "--compile-mode",
        choices=("auto", "section", "book"),
        default=None,
        help="Optional Typst compile mode for Stage 4 document-check (auto|section|book; defaults to linter default 'auto').",
    )
    p_run.add_argument("--dry-run", action="store_true", help="Validate scope & routing and pause at PAUSED_APPROVAL (exit 11).")
    p_run.add_argument("--authorize", action="store_true", help="Authorize CLI execution and target file writes.")
    p_run.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON summary.")

    # 3. status
    p_status = sub.add_parser("status", help="Inspect a run's current state, attempts, defects, and PDFs.")
    _add_shared_state_flags(p_status)
    p_status.add_argument("--run-id", default=None, help="Run ID (defaults to most recent run if omitted).")
    p_status.add_argument("--history", action="store_true", help="Include full step_attempts and transition history.")
    p_status.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON.")

    # 4. list
    p_list = sub.add_parser("list", help="List recorded runs in SQLite.")
    _add_shared_state_flags(p_list)
    p_list.add_argument("--active", action="store_true", help="Show only non-terminal runs.")
    p_list.add_argument("--state", default=None, help="Filter by exact state name (e.g. PAUSED_QUOTA).")
    p_list.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON.")

    # 5. approve
    p_approve = sub.add_parser("approve", help="Authorize a paused run for later resume or --run-now.")
    _add_shared_state_flags(p_approve)
    p_approve.add_argument("--run-id", required=True, help="Run ID to approve.")
    p_approve.add_argument("--note", default=None, help="Optional operator note or answer to worker question.")
    p_approve.add_argument("--run-now", action="store_true", help="Immediately drive the state machine after approval.")
    p_approve.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON.")

    # 6. resume
    p_resume = sub.add_parser("resume", help="Resume a quota pause or an explicitly deferred approval.")
    _add_shared_state_flags(p_resume)
    g_res = p_resume.add_mutually_exclusive_group(required=True)
    g_res.add_argument("--run-id", default=None, help="Run ID waiting on quota or approved for later execution.")
    g_res.add_argument("--due", action="store_true", help="Resume all PAUSED_QUOTA runs whose resume_after has elapsed.")
    p_resume.add_argument("--cli", choices=("codex", "agy", "opencode"), default=None, help="Override CLI on resume.")
    p_resume.add_argument("--model", default=None, help="Override model ID on resume.")
    p_resume.add_argument("--profile", dest="profile_id", default=None, help="Override profile ID on resume.")
    p_resume.add_argument("--readiness", default=None, help="Override readiness JSON path on resume.")
    p_resume.add_argument("--live-selector", action="store_true", help="Re-run live model-selector on resume.")
    p_resume.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON.")

    # 7. cancel
    p_cancel = sub.add_parser("cancel", help="Cancel a paused run (PAUSED_APPROVAL or PAUSED_QUOTA).")
    _add_shared_state_flags(p_cancel)
    p_cancel.add_argument("--run-id", required=True, help="Paused run ID to cancel.")
    p_cancel.add_argument("--reason", default="cancelled_by_operator", help="Cancellation reason.")
    p_cancel.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON.")

    return parser


def _json_by_default(raw_argv: list[str]) -> bool:
    """personalize and study always emit JSON, on success and on failure."""
    if "--json" in raw_argv:
        return True
    index = 0
    while index < len(raw_argv):
        arg = raw_argv[index]
        if arg in ("--db", "--state-dir"):
            index += 2
            continue
        if arg.startswith("--db=") or arg.startswith("--state-dir="):
            index += 1
            continue
        return arg in ("study", "personalize")
    return False


def _emit(payload: dict, *, as_json: bool, human_text: str | None = None) -> None:
    if as_json or human_text is None:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(human_text)


def _review(args):
    try:
        config = MathRunnerConfig.from_env()
        proc = subprocess.run(
            [config.math_agent_linter_bin, "review", *args],
            capture_output=True, text=True, check=False, timeout=config.default_cli_timeout_sec,
        )
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        error = f"Could not run math-agent-linter review ({type(exc).__name__})"
        if "--json" in args:
            print(json.dumps({"schema_version": 1, "status": "error", "error": error, "advisory_only": True}))
        else:
            print(error, file=sys.stderr)
        return 2
    if proc.returncode and "--json" in args and not proc.stdout.strip():
        print(json.dumps({"schema_version": 1, "status": "error", "advisory_only": True,
                          "error": "Review failed. Check the subcommand and arguments with --help."}))
    else:
        sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    return proc.returncode


def main(argv=None, *, now_fn=time.time) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_requested = _json_by_default(raw_argv)
    parser = build_arg_parser()
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    except ValueError as exc:
        err_payload = {
            "schema_version": 1,
            "tool_version": __version__,
            "status": "error",
            "error": str(exc),
        }
        if json_requested:
            print(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            print(f"math-runner error: {exc}", file=sys.stderr)
        return 2

    if hasattr(args, "review_args"):
        return _review(args.review_args)

    config = MathRunnerConfig.from_env(
        state_dir=Path(args.state_dir) if getattr(args, "state_dir", None) else None,
        db_path=Path(args.db) if getattr(args, "db", None) else None,
    )

    try:
        if args.command == "personalize":
            result = personalize.run(args, config)
            _emit(result, as_json=True)
            return 1 if result.get("status") == "recovery_conflict" else 0
        if args.command == "study":
            result = study.run(args, config)
            _emit(result, as_json=True)
            return 2 if result["status"] == "incomplete" else 0
        if args.command == "wiki":
            root = args.repo_root.resolve()
            if args.wiki_command == "propose":
                result = wiki.propose(config, root, model=args.model, effort=args.effort)
            elif args.wiki_command == "apply":
                result = wiki.apply(config, root, args.proposal_id)
            else:
                result = wiki.status(config, root)
            _emit(result, as_json=args.as_json, human_text=result.get("diff"))
            if not args.as_json and args.wiki_command == "propose" and result["status"] == "proposed":
                print(f"Proposal {result['proposal_id']}\n{result['review']}")
            return 0

        if args.command == "gate":
            report = run_gate(
                config,
                Path(args.file),
                lines_arg=args.lines,
                subsection_id=args.subsection_id,
                section_flag=args.section,
                document_flag=args.document,
                repo_root_arg=args.repo_root,
                replace_in_repo=args.replace_in_repo,
                output_pdf=args.output_pdf,
                output_dark_pdf=args.output_dark_pdf,
                glossary=args.glossary,
                lexicon=args.lexicon,
                all_proof_paragraphs=args.all_proof_paragraphs,
                compile_mode=args.compile_mode,
                check_compile=args.check_compile,
                dry_run=args.dry_run,
            )
            _emit(report, as_json=args.as_json, human_text=format_gate_human(report))
            return 0 if report["passed"] else 1

        if args.command == "resume" and args.due:
            if not config.db_path.exists():
                payload = {
                    "schema_version": 1,
                    "tool_version": __version__,
                    "status": "no_db",
                    "resumed_count": 0,
                    "runs": [],
                }
                _emit(payload, as_json=args.as_json, human_text="math-runner resume --due: no DB (0 runs)")
                return 0
            config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = config.state_dir / "resume-due.lock"
            if lock_path.is_symlink():
                raise store.StoreError("refusing symlink resume-due lock")
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    payload = {
                        "schema_version": 1,
                        "tool_version": __version__,
                        "status": "skipped_locked",
                        "resumed_count": 0,
                        "runs": [],
                    }
                    _emit(payload, as_json=args.as_json, human_text="math-runner resume --due: skipped (lock held)")
                    return 0
                with closing(store.connect(config.db_path)) as conn:
                    due_runs = store.list_due_quota_runs(conn, now=int(now_fn()))
                    results, skipped = [], []
                    for run in due_runs:
                        try:
                            results.append(sm.resume_run(
                                conn, config, run["run_id"], scheduled_run=run,
                                cli=args.cli, model=args.model, profile_id=args.profile_id,
                                readiness_path=args.readiness, live_selector=args.live_selector,
                                now_fn=now_fn,
                            ))
                        except store.StaleRunError:
                            skipped.append({"run_id": run["run_id"], "reason": "run_changed"})
                        except sm.ChangedModelError:
                            skipped.append({"run_id": run["run_id"], "reason": "model_identity_changed"})
                payload = {
                    "schema_version": 1,
                    "tool_version": __version__,
                    "status": "ok",
                    "resumed_count": len(results),
                    "runs": results,
                }
                human = f"math-runner resume --due: resumed {len(results)} run(s)"
                if skipped:
                    payload["skipped"] = skipped
                    human += f", skipped {len(skipped)} run(s)"
                    for item in skipped:
                        human += f"\n{item['run_id']}: {item['reason']}"
                _emit(payload, as_json=args.as_json, human_text=human)
                return 0
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(lock_fd)

        if args.command == "list" and not config.db_path.exists() and not config.db_path.is_symlink():
            payload = {
                "schema_version": 1,
                "tool_version": __version__,
                "count": 0,
                "counts": {},
                "runs": [],
            }
            _emit(payload, as_json=args.as_json, human_text="math-runner list: 0 runs")
            return 0

        inspect_only = args.command in {"status", "list"}
        with closing(store.connect(config.db_path, read_only=inspect_only)) as conn:
            if args.command == "run":
                run_id = args.run_id or _default_run_id(args.file)
                summary = sm.start_run(
                    conn,
                    config,
                    run_id=run_id,
                    target_file=args.file,
                    lines_arg=args.lines,
                    subsection_id=args.subsection_id,
                    section_flag=args.section,
                    document_flag=args.document,
                    prompt_text=args.prompt,
                    prompt_file=args.prompt_file,
                    personalized=args.personalized,
                    expect_personalized_sha256=args.expect_personalized_sha256,
                    repo_root=args.repo_root,
                    replace_in_repo=args.replace_in_repo,
                    cli=args.cli,
                    model=args.model,
                    effort=args.effort,
                    profile_id=args.profile_id,
                    catalog_path=args.catalog,
                    readiness_path=args.readiness,
                    selector_state_path=args.selector_state,
                    decision_file=args.decision_file,
                    live_selector=args.live_selector,
                    max_retries=args.max_retries,
                    output_pdf=args.output_pdf,
                    output_dark_pdf=args.output_dark_pdf,
                    glossary=args.glossary,
                    lexicon=args.lexicon,
                    all_proof_paragraphs=args.all_proof_paragraphs,
                    compile_mode=args.compile_mode,
                    check_compile=args.check_compile,
                    dry_run=args.dry_run,
                    authorized=args.authorize,
                    now_fn=now_fn,
                )
                _emit(summary, as_json=args.as_json, human_text=sm.format_run_human(summary))
                return _exit_code_for_state(summary["state"])

            if args.command == "status":
                target_run_id = args.run_id or store.load_latest_run(conn)["run_id"]
                summary = sm.build_summary(conn, config, target_run_id, include_history=args.history)
                _emit(summary, as_json=args.as_json, human_text=sm.format_run_human(summary))
                return 0

            if args.command == "list":
                rows = store.list_runs(conn, state=args.state, active_only=args.active)
                counts: dict[str, int] = {}
                items = []
                for r in rows:
                    counts[r["state"]] = counts.get(r["state"], 0) + 1
                    items.append(
                        {
                            "run_id": r["run_id"],
                            "state": r["state"],
                            "is_active": r["state"] not in store.TERMINAL_STATES,
                            "target_file": r["target_file"],
                            "scope_mode": r["scope_mode"],
                            "retry_count": r["retry_count"],
                            "max_retries": r["max_retries"],
                            "pause_reason": r["pause_reason"],
                            "resume_after": r["resume_after"],
                            "created_at": r["created_at"],
                            "updated_at": r["updated_at"],
                        }
                    )
                payload = {
                    "schema_version": 1,
                    "tool_version": __version__,
                    "count": len(items),
                    "counts": counts,
                    "runs": items,
                }
                if args.as_json:
                    _emit(payload, as_json=True)
                else:
                    lines = [f"math-runner list: {len(items)} run(s) {counts}"]
                    for it in items:
                        lines.append(
                            f"  - {it['run_id']} [{it['state']}] ({it['scope_mode']}) "
                            f"{it['target_file']} retries={it['retry_count']}/{it['max_retries']}"
                        )
                    print("\n".join(lines))
                return 0

            if args.command == "approve":
                summary = sm.approve_run(
                    conn,
                    config,
                    args.run_id,
                    note=args.note,
                    run_now=args.run_now,
                    now_fn=now_fn,
                )
                _emit(summary, as_json=args.as_json, human_text=sm.format_run_human(summary))
                return _exit_code_for_state(summary["state"]) if args.run_now else 0

            if args.command == "resume":
                summary = sm.resume_run(
                    conn,
                    config,
                    args.run_id,
                    cli=args.cli,
                    model=args.model,
                    profile_id=args.profile_id,
                    readiness_path=args.readiness,
                    live_selector=args.live_selector,
                    now_fn=now_fn,
                )
                _emit(summary, as_json=args.as_json, human_text=sm.format_run_human(summary))
                return _exit_code_for_state(summary["state"])

            if args.command == "cancel":
                summary = sm.cancel_run(
                    conn,
                    config,
                    args.run_id,
                    reason=args.reason,
                    now_fn=now_fn,
                )
                _emit(summary, as_json=args.as_json, human_text=sm.format_run_human(summary))
                return 0

    except GateQuotaError as exc:
        err_payload = {
            "schema_version": 1,
            "tool_version": __version__,
            "status": "quota_error",
            "error": str(exc),
        }
        if json_requested:
            print(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            print(f"math-runner quota error: {exc}", file=sys.stderr)
        return 10
    except (
        GateInputError,
        sm.RunnerError,
        store.StoreError,
        ValueError,
        OSError,
        sqlite3.Error,
    ) as exc:
        err_payload = {
            "schema_version": 1,
            "tool_version": __version__,
            "status": "error",
            "error": str(exc),
        }
        if json_requested:
            print(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            print(f"math-runner error: {exc}", file=sys.stderr)
        return 2

    return 2


if __name__ == "__main__":
    sys.exit(main())
