"""Opt-in local preparation for a reviewed, single-target math-runner run."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path


def register(sub):
    group = sub.add_parser("personalize", help="Prepare and verify local native Typst alternatives.")
    commands = group.add_subparsers(dest="personal_command", required=True)
    plan = commands.add_parser("plan", help="Compare one premise and its use without changing the target.")
    plan.add_argument("file", type=Path)
    plan.add_argument("--draft", type=Path, help="Reviewed starting manuscript for a new file only.")
    plan.add_argument("--repo-root", type=Path)
    plan.add_argument("--family", required=True, help="Independent topic ID.")
    plan.add_argument("--premise", type=int, required=True, help="1-based line of the earlier equality.")
    plan.add_argument("--at", type=int, required=True, help="1-based line of the later equality.")
    plan.add_argument("--scalar", action="store_true", help="Confirm commutative scalar multiplication.")
    plan.add_argument("--symbol", help="One exact common math atom for a paired cue.")
    plan.add_argument("--lines")
    plan.add_argument("--subsection", dest="subsection_id")
    plan.add_argument("--section", action="store_true")
    plan.add_argument("--observation", nargs=2, action="append", default=[], metavar=("UPDATE", "PIN"),
                      help="Replay one disjoint ledger of voluntary readings. Repeat for other ledgers.")
    plan.add_argument("--project-render", action="store_true", help="Render inside a temporary Typst book fork.")
    plan.add_argument("--output", type=Path, required=True)
    decide = commands.add_parser("decide", help="Apply six review checks and paired uncertainty to a proposal.")
    decide.add_argument("--plan", type=Path, required=True)
    decide.add_argument("--expect-plan-sha256", required=True)
    decide.add_argument("--review", type=Path, required=True)
    decide.add_argument("--choose", choices=("original", "bridge", "recall", "cue"),
                        help="Record a direct editorial preference separately from the recommendation.")
    decide.add_argument("--reason", help="Why the editor explicitly requested this version.")
    decide.add_argument("--output", type=Path, required=True)
    verify = commands.add_parser("verify", help="Replay sources, study pins, previews and reviews.")
    verify.add_argument("--decision", type=Path, required=True)
    explain = commands.add_parser("explain", help="Create light and dark formula comparisons with uncertainty.")
    explain.add_argument("--decision", type=Path, required=True)
    explain.add_argument("--output", type=Path, required=True)
    recover = commands.add_parser("recover", help="Roll back an interrupted personalized installation.")
    recover.add_argument("--run-id", required=True)
    recover.add_argument("--authorize", action="store_true", required=True)
    recover.add_argument("--db", default=argparse.SUPPRESS)
    recover.add_argument("--state-dir", default=argparse.SUPPRESS)
    for cmd in (verify, explain, recover):
        cmd.add_argument("--expect-decision-sha256", required=True)
    for cmd in (plan, decide, verify, explain, recover):
        cmd.add_argument("--json", action="store_true", help="Emit JSON (default).")


def scope_args(lines, subsection, section):
    return {"lines_arg": lines, "subsection_id": subsection,
            "section_flag": bool(section or (lines is None and subsection is None)),
            "document_flag": True}


def run(args, config):
    from . import bundle
    if args.personal_command == "plan":
        spec = {key: getattr(args, key) for key in ("family", "premise", "at", "scalar", "symbol")}
        scope = scope_args(args.lines, args.subsection_id, args.section)
        return bundle.guarded(bundle.create, config, args.file, args.draft, args.repo_root, scope, spec,
                              args.observation, args.project_render, args.output)
    if args.personal_command == "decide":
        return bundle.guarded(bundle.decide, config, args.plan, args.expect_plan_sha256, args.review,
                              args.choose, args.reason, args.output)
    if args.personal_command == "explain":
        from .explain import publish
        return bundle.guarded(publish, config, args.decision, args.expect_decision_sha256, args.output)
    if args.personal_command == "verify":
        decision, _ = bundle.guarded(bundle.replay, config, args.decision, args.expect_decision_sha256)
        return {"status": "replayed", "choice": decision["choice"], "can_run": decision["can_run"],
                "decision_sha256": decision["fingerprint"], "source_edited": False, "semantic_calls": 0}
    from .. import store
    from . import transaction
    if not config.db_path.is_file():
        raise ValueError("No existing run database")
    with closing(store.connect(config.db_path)) as conn:
        return transaction.recover(conn, config, args.run_id, args.expect_decision_sha256)
