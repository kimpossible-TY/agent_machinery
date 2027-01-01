"""Specialized verification strategies for omb-runner (`code-review-deep`, `code-test-isolated`, `egm-docs`, `gui-background`, `gui-live`, `gui-external`, `gui-design`)."""
import logging

from ..adapters import CliRequest
from ..catalog_schema import write_bytes_atomic
from .common import report_directory
from ..cli_runner import run_cli
from ..config import RunnerConfig
from .. import gui_backends
from .. import integrations
from .. import repo_profile
from .. import store

from .egm_docs import (
    EGM_LENS_MAP,
    EGM_PRESETS,
    MD_LINK_RE,
    _discover_egm_context,
    _resolve_repo_relative_file,
    _run_egm_docs,
)
from .specs import (
    DEFAULT_TEST_PATHS,
    VALID_STRATEGIES,
    VerifierSpecError,
    normalize_verification_specs,
    resolve_effective_test_paths,
)
from .common import (
    CANONICAL_GIT_DIFF_FLAGS,
    IMPLEMENTER_REVIEW_CRITERIA,
    MAX_CLI_PROMPT_BYTES,
    MAX_FULL_DIFF_BYTES,
    MAX_INLINE_CHANGED_FILES_BYTES,
    MAX_INLINE_CONTEXT_BYTES,
    MAX_INLINE_DIFF_BYTES,
    MAX_INLINE_DIFF_STAT_BYTES,
    MAX_INLINE_FINDER_BYTES,
    MAX_INLINE_PREFLIGHT_BYTES,
    MAX_INLINE_TASK_BYTES,
    MAX_UNTRACKED_FILE_BYTES,
    WORKTREE_IGNORED_COPY_PATTERNS,
    WORKTREE_IGNORED_DIR_NAMES,
    WORKTREE_IGNORED_FILE_NAMES,
    _capture_diff_and_jscpd,
    _capture_diff_bundle,
    _cleanup_isolated_worktree,
    _collect_untracked_files,
    _create_isolated_worktree,
    _finalize_bounded_prompt,
    _format_inline_diff_stat,
    _format_inline_path_list,
    _format_inline_text_block,
    _is_ignored_worktree_file,
    _make_attempt_record,
    _mirror_dirty_working_tree,
    _mirror_ignored_paths,
    _record_quota_or_auth,
    _resolve_effective_review_base,
    _run_fresh_verifier_cli,
    _snapshot_worktree_files,
    _truncate_utf8,
    _utf8_bytes,
    _verifier_schema_hint,
    escape_nonutf8_text,
    escape_path_text,
    escape_paths,
)
from .code_review import _run_code_review_deep, prepare_deep_review
from .code_test import (
    _export_unified_test_patch,
    _is_allowed_test_path,
    _run_code_test_isolated,
    _run_isolated_tester_cli,
    _scope_unittest_discover_commands,
)
from .gui import (
    background_failure_blocks_live,
    skip_live_after_background,
    reuse_background_cases,
    _blocked_plan_result,
    _build_gui_verifier_prompt,
    _changed_gui_screenshots,
    _discover_scoped_gui_screenshots,
    _merge_acceptance_results,
    _prepare_bound_acceptance_plan,
    _run_gui_external,
    _run_gui_verify,
    _safe_gui_token,
    _snapshot_gui_screenshots,
    _verify_gui_evidence_files,
    _write_gui_capture_manifest,
)
from .gui_plan import (
    background_plan_matches_live,
    plan_matches_background,
    plan_source_digest,
    read_plan_bytes,
    required_case_ids_from_plan,
    resolve_gui_plan_source,
)

# Backwards-compatible private aliases point at the single gui_plan
# implementations above (no separate pass-through wrappers to diverge).
_background_plan_matches_live = background_plan_matches_live
_plan_source_digest = plan_source_digest
_resolve_gui_plan_source = resolve_gui_plan_source
from .gui_design import (
    MAX_DESIGN_SKILL_CHARS,
    MAX_DESIGN_SKILLS_TOTAL_CHARS,
    _discover_existing_gui_screenshots,
    _resolve_design_skill_docs,
    _run_gui_design,
)


def run_specialized_verifier(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
    prepared=None,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    strategy = spec.get("strategy", "standard")
    report_strategies = {
        "code-review-deep": (_run_code_review_deep, "code-reviewer", ["code-review-deep.md"]),
        "code-test-isolated": (_run_code_test_isolated, "code-tester", ["code-test-report.md", "code-tester-tests.patch"]),
        "egm-docs": (_run_egm_docs, "docs-auditor", ["egm/goldfish_review_report.md",
                                                    "egm/comprehension_report.md", "egm/document_references.json"]),
    }
    if strategy in report_strategies:
        verify, default_role, files = report_strategies[strategy]
        options = {"prepared": prepared} if prepared is not None else {}
        outcome = verify(conn, config, run, ctx, spec, pick_candidate_fn=pick_candidate_fn,
                         next_attempt_fn=next_attempt_fn, now_fn=now_fn, **options)
        # Keep legacy dashboard paths for one owner per strategy. Evidence always points
        # to the role-specific snapshot, never to the latest display copy.
        roles = [v["role"] for v in ctx.get("verification_specs", []) if v.get("strategy") == strategy]
        owner = default_role
        if default_role not in roles:
            owner = roles[0] if roles else spec["role"]
        if outcome[1] == "done" and spec["role"] == owner:
            root = config.state_dir / "runs" / run["run_id"]
            snapshot = report_directory(root, run, spec)
            for name in files:
                source, latest = snapshot / name, root / "reports" / name
                try:
                    if source.is_file():
                        write_bytes_atomic(latest, source.read_bytes())
                    else:
                        latest.unlink(missing_ok=True)
                except (OSError, ValueError) as exc:
                    logging.getLogger(__name__).warning("Cannot refresh dashboard copy %s: %s", name, exc)
        return outcome
    if strategy == "gui-external":
        return _run_gui_external(config, run, ctx, spec)
    if strategy in ("gui-background", "gui-live"):
        return _run_gui_verify(
            conn, config, run, ctx, spec,
            pick_candidate_fn=pick_candidate_fn,
            next_attempt_fn=next_attempt_fn,
            now_fn=now_fn,
        )
    if strategy == "gui-design":
        return _run_gui_design(
            conn, config, run, ctx, spec,
            pick_candidate_fn=pick_candidate_fn,
            next_attempt_fn=next_attempt_fn,
            now_fn=now_fn,
        )
    raise ValueError(f"not a specialized strategy: {strategy}")
