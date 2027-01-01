"""Unit tests for reasoning-effort tiering (`effort.py`), ACI effort plumbing, and multi-span prompts."""
from __future__ import annotations

import json
from pathlib import Path
import stat
import textwrap
import unittest

from math_runner.aci import (
    SpanRepairOutcome,
    build_aci_repair_prompt,
    execute_span_repair_aci,
)
from math_runner.adapters.agy import AgyAdapter
from math_runner.adapters.base import CliRequest
from math_runner.adapters.codex import CodexAdapter
from math_runner.config import MathRunnerConfig
from math_runner.effort import (
    MECHANICAL_ENGINES,
    MECHANICAL_STAGES,
    is_mechanical_repair,
    resolve_effective_effort,
)
from math_runner.selector import (
    extract_explicit_effort,
    resolve_routing_candidates,
)
from math_runner.workspace_guard import sha256_file

from helpers import cleanup_tree_with_unlink, make_case_dir


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


MULTI_SUBSECTION_DOC = """\
#import "../Styles/styles.typ": *

#local-tag-scope(s => [
== Sobolev Spaces

=== Completeness of fractional norms

#proposition(title: [Completeness of Sobolev spaces])[
  For every $s in RR$, the space $H^(s)(RR^(n))$ is complete.
]
#proof[
  Proof body one.
]

=== Trace theorem

#proposition(title: [Trace theorem])[
  The trace operator maps $H^(1)(Omega)$ to $L^(2)(partial Omega)$.
]
#proof[
  Proof body two.
]
])
"""


class EffortTieringPolicyTests(unittest.TestCase):
    def test_constants_match_contract(self) -> None:
        self.assertEqual(MECHANICAL_STAGES, frozenset({"typst-lint", "typst-compile"}))
        self.assertEqual(MECHANICAL_ENGINES, frozenset({"typst-lint", "typst-compile"}))

    def test_is_mechanical_repair_across_stages_engines_templates_and_mixed_targets(self) -> None:
        # Mechanical failed_stage with no/empty/minimal targets
        self.assertTrue(is_mechanical_repair(failed_stage="typst-lint"))
        self.assertTrue(is_mechanical_repair(failed_stage="typst-compile"))
        self.assertTrue(is_mechanical_repair(failed_stage="typst-lint", repair_targets=[]))
        self.assertTrue(
            is_mechanical_repair(
                failed_stage="typst-lint",
                repair_targets=[{"subsection_id": "S01", "line_start": 5, "line_end": 5}],
            )
        )

        # Target-based mechanical classification without mechanical failed_stage
        self.assertTrue(
            is_mechanical_repair(
                failed_stage=None,
                repair_targets=[
                    {"engine": "typst-lint", "template_ids": ["authoring.require-paragraph-tab"]},
                    {"engine": "typst-compile", "template_ids": ["typst.compile_error"]},
                ],
            )
        )
        self.assertTrue(
            is_mechanical_repair(
                failed_stage="document-check",
                repair_targets=[
                    {"engine": "document-check", "template_ids": ["authoring.clean-block-title"]},
                    {"template_id": "typst.latex_macro_in_math"},
                ],
            )
        )
        self.assertTrue(
            is_mechanical_repair(
                failed_stage=None,
                repair_targets=[{"engine": "typst-lint"}],
            )
        )

        # Semantic stages / targets -> False
        self.assertFalse(is_mechanical_repair())
        self.assertFalse(is_mechanical_repair(failed_stage="section-check"))
        self.assertFalse(is_mechanical_repair(failed_stage="reader-check"))
        self.assertFalse(is_mechanical_repair(failed_stage="document-check", repair_targets=[]))
        self.assertFalse(
            is_mechanical_repair(
                failed_stage="section-check",
                repair_targets=[{"engine": "section-check", "template_ids": ["S_exposition_density"]}],
            )
        )
        self.assertFalse(
            is_mechanical_repair(
                failed_stage="reader-check",
                repair_targets=[{"engine": "reader-check", "template_ids": ["P_missing_state_gap"]}],
            )
        )

        # Mixed target lists -> False (even if failed_stage claims typst-lint)
        mixed_list = [
            {"engine": "typst-lint", "template_ids": ["authoring.no-list-in-proof"]},
            {"engine": "section-check", "template_ids": ["S_exposition_density"]},
        ]
        self.assertFalse(is_mechanical_repair(failed_stage=None, repair_targets=mixed_list))
        self.assertFalse(is_mechanical_repair(failed_stage="section-check", repair_targets=mixed_list))
        self.assertFalse(is_mechanical_repair(failed_stage="typst-lint", repair_targets=mixed_list))

        # Single consolidated target containing both mechanical and semantic defects -> False
        merged_mixed = [
            {
                "engine": "typst-lint",
                "engines": ["typst-lint", "reader-check"],
                "template_ids": ["authoring.no-scaffolding-label", "E_purpose_stated_before"],
            }
        ]
        self.assertFalse(is_mechanical_repair(failed_stage=None, repair_targets=merged_mixed))
        self.assertFalse(is_mechanical_repair(failed_stage="typst-lint", repair_targets=merged_mixed))

    def test_resolve_effective_effort_matrix(self) -> None:
        # ARCHITECT_REWRITE and AUTHORING keep high / candidate_effort
        self.assertEqual(
            resolve_effective_effort(
                state_name="ARCHITECT_REWRITE",
                failed_stage="section-check",
                candidate_effort="high",
                executor="codex",
            ),
            "high",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="ARCHITECT_REWRITE",
                failed_stage="typst-lint",
                candidate_effort=None,
                executor="codex",
            ),
            "high",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="AUTHORING",
                candidate_effort="high",
                executor="agy",
            ),
            "high",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="AUTHORING",
                candidate_effort=None,
                executor="codex",
            ),
            "high",
        )

        # SCOPED_FIX_LOOP mechanical -> low
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="typst-lint",
                repair_targets=[{"engine": "typst-lint", "template_ids": ["authoring.require-paragraph-tab"]}],
                candidate_effort="high",
                executor="codex",
            ),
            "low",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="typst-compile",
                candidate_effort="high",
                executor="agy",
            ),
            "low",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage=None,
                repair_targets=[{"engine": "typst-lint", "template_ids": ["typst.parse_error"]}],
                candidate_effort="high",
                executor="codex",
            ),
            "low",
        )

        # SCOPED_FIX_LOOP semantic/reader/document -> medium
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="section-check",
                repair_targets=[{"engine": "section-check", "template_ids": ["B_hypotheses_complete"]}],
                candidate_effort="high",
                executor="codex",
            ),
            "medium",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="reader-check",
                repair_targets=[{"engine": "reader-check", "template_ids": ["P_missing_state_gap"]}],
                candidate_effort="high",
                executor="agy",
            ),
            "medium",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="document-check",
                repair_targets=[{"engine": "document-check", "template_ids": ["V_rendered_legibility"]}],
                candidate_effort="high",
                executor="codex",
            ),
            "medium",
        )

        # Explicit --effort override preserved unconditionally across all states
        for state in ("ARCHITECT_REWRITE", "AUTHORING", "SCOPED_FIX_LOOP"):
            self.assertEqual(
                resolve_effective_effort(
                    state_name=state,
                    failed_stage="typst-lint",
                    candidate_effort="high",
                    explicit_effort="xhigh",
                    executor="codex",
                ),
                "xhigh",
            )
        # explicit_effort="default" or empty string does NOT suppress tiering
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="typst-lint",
                candidate_effort="high",
                explicit_effort="default",
                executor="codex",
            ),
            "low",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="section-check",
                candidate_effort="high",
                explicit_effort="  ",
                executor="codex",
            ),
            "medium",
        )

        # opencode / model-defined preserved
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="typst-lint",
                candidate_effort="model-defined",
                executor="opencode",
            ),
            "model-defined",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="section-check",
                candidate_effort=None,
                executor="opencode",
            ),
            "default",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="SCOPED_FIX_LOOP",
                failed_stage="typst-lint",
                candidate_effort="model-defined",
                executor="agy",
            ),
            "model-defined",
        )

        # Unknown state fallback
        self.assertEqual(
            resolve_effective_effort(
                state_name="OTHER_STATE",
                candidate_effort="high",
                executor="codex",
            ),
            "high",
        )
        self.assertEqual(
            resolve_effective_effort(
                state_name="OTHER_STATE",
                candidate_effort=None,
                executor="codex",
            ),
            "high",
        )


class AciEffortPlumbingAndMultiSpanTests(unittest.TestCase):
    def test_preflight_cannot_replace_a_concurrent_manuscript_edit(self):
        from unittest.mock import Mock, patch
        from math_runner import aci, reducer

        target = self.repo_dir / "draft.typ"
        target.write_text(MULTI_SUBSECTION_DOC)
        cli = Mock(status="ok", structured_output={"patches": [
            {"line_start": 12, "line_end": 12, "replacement_text": "  Revised proof."}]})

        def checked(*args, **kwargs):
            target.write_text("editor revision")
            return True, [], None

        with patch.object(aci, "run_cli", return_value=cli), \
                patch.object(aci, "_run_stage1_preflight_on_candidate", side_effect=checked) as check:
            result = execute_span_repair_aci(
                self._make_config(), run_id="draft", step_name="scoped_fix:S01", attempt=1,
                mode="patch_local", target_file=target, repo_root=self.repo_dir,
                candidate={"executor": "codex", "model": "test"},
                scope_info={"mode": "section", "subsection_ids": ["S01", "S02"]},
                allowed_spans=[(11, 13)], repair_targets=[])
            check.assert_called_once()
        self.assertEqual(target.read_text(), "editor revision")
        self.assertFalse(result.applied)
        self.assertEqual(result.rejection_reason, "target_changed_during_repair")
        decision = reducer.reduce_repair_outcome(
            current_state="SCOPED_FIX_LOOP", cli_status="ok", applied=False,
            rejection_reason=result.rejection_reason)
        self.assertEqual(decision.next_state, "BLOCKED")
        self.assertFalse(list(self.repo_dir.glob(".draft.typ.aci-*.tmp")))

    def setUp(self) -> None:
        self.case_dir = make_case_dir("effort-aci")
        self.state_dir = self.case_dir / "state"
        self.bin_dir = self.case_dir / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.case_dir / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "main.typ").write_text("// Book root\n", encoding="utf-8")

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def _make_config(self, **overrides) -> MathRunnerConfig:
        base = MathRunnerConfig.from_env(
            state_dir=self.state_dir,
            db_path=self.state_dir / "mr.sqlite3",
        )
        data = {f: getattr(base, f) for f in base.__dataclass_fields__}
        data.update(overrides)
        return MathRunnerConfig(**data)

    def test_adapters_propagate_low_and_medium_effort_flags(self) -> None:
        cfg = self._make_config()
        last_msg = str(self.case_dir / "last.json")

        codex = CodexAdapter()
        for eff in ("low", "medium", "high"):
            req = CliRequest(
                run_id="r-eff",
                step_name="scoped_fix:S01",
                repo_root=str(self.repo_dir),
                executor="codex",
                model="gpt-6.1-sol",
                effort=eff,
                prompt="Fix lint.",
                read_only=True,
            )
            cmd = codex.build_command(req, cfg, last_msg)
            self.assertIn(f'model_reasoning_effort="{eff}"', cmd.argv)

        agy = AgyAdapter()
        for eff in ("low", "medium", "high"):
            req = CliRequest(
                run_id="r-eff",
                step_name="scoped_fix:S01",
                repo_root=str(self.repo_dir),
                executor="agy",
                model="gemini-4-neon-high",
                effort=eff,
                prompt="Fix lint.",
                read_only=True,
            )
            cmd = agy.build_command(req, cfg, last_msg)
            self.assertIn("--effort", cmd.argv)
            self.assertEqual(cmd.argv[cmd.argv.index("--effort") + 1], eff)

    def test_execute_span_repair_aci_passes_effort_override_to_codex_and_agy_and_records_outcome(self) -> None:
        target = self.repo_dir / "4.1.typ"
        target.write_text(MULTI_SUBSECTION_DOC, encoding="utf-8")

        codex_args_log = self.case_dir / "codex_argv.json"
        mock_codex = _write_executable(
            self.bin_dir / "effort-codex",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys

                _ = sys.stdin.read()
                Path({str(codex_args_log)!r}).write_text(json.dumps(sys.argv), encoding="utf-8")
                out_path = Path(sys.argv[sys.argv.index("-o") + 1])
                out_path.write_text(json.dumps({{
                    "status": "completed",
                    "summary": "Fixed mechanical lint at low effort.",
                    "question": None,
                    "patches": [
                        {{"line_start": 11, "line_end": 13, "replacement_text": "#proof[\\n  Updated proof body one.\\n]"}}
                    ],
                }}), encoding="utf-8")
                print(json.dumps({{"thread_id": "th-low"}}))
                sys.exit(0)
                """
            ),
        )

        agy_args_log = self.case_dir / "agy_argv.json"
        mock_agy = _write_executable(
            self.bin_dir / "effort-agy",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys

                Path({str(agy_args_log)!r}).write_text(json.dumps(sys.argv), encoding="utf-8")
                print(json.dumps({{
                    "conversation_id": "conv-low",
                    "structured_output": {{
                        "status": "completed",
                        "summary": "Fixed mechanical lint at low effort with agy.",
                        "question": None,
                        "patches": [
                            {{"line_start": 20, "line_end": 22, "replacement_text": "#proof[\\n  Updated proof body two.\\n]"}}
                        ],
                    }},
                }}))
                sys.exit(0)
                """
            ),
        )

        cfg = self._make_config(codex_bin=str(mock_codex), agy_bin=str(mock_agy))
        codex_cand = {"id": "codex-sol", "executor": "codex", "model": "gpt-6.1-sol", "effort": "high"}
        agy_cand = {"id": "agy-neon-high", "executor": "agy", "model": "gemini-4-neon-high", "effort": "high"}

        # 1) Codex with effort_override="low" overrides candidate's "high"
        out_codex: SpanRepairOutcome = execute_span_repair_aci(
            cfg,
            run_id="run-eff-1",
            step_name="scoped_fix:STAGE1_BATCH",
            attempt=1,
            mode="patch_local",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=codex_cand,
            scope_info={"mode": "section", "subsection_ids": ["S01", "S02"]},
            allowed_spans=[(11, 13)],
            repair_targets=[{"subsection_id": "S01", "line_start": 12, "line_end": 12, "engine": "typst-lint"}],
            effort_override="low",
        )
        self.assertTrue(out_codex.applied)
        self.assertEqual(out_codex.effective_effort, "low")
        self.assertEqual(out_codex.to_dict()["effective_effort"], "low")
        codex_argv = json.loads(codex_args_log.read_text(encoding="utf-8"))
        self.assertIn('model_reasoning_effort="low"', codex_argv)
        self.assertNotIn('model_reasoning_effort="high"', codex_argv)

        # 2) Agy with effort_override="low" overrides candidate's "high"
        out_agy: SpanRepairOutcome = execute_span_repair_aci(
            cfg,
            run_id="run-eff-1",
            step_name="scoped_fix:STAGE1_BATCH",
            attempt=2,
            mode="patch_local",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=agy_cand,
            scope_info={"mode": "section", "subsection_ids": ["S01", "S02"]},
            allowed_spans=[(20, 22)],
            repair_targets=[{"subsection_id": "S02", "line_start": 21, "line_end": 21, "engine": "typst-lint"}],
            effort_override="low",
        )
        self.assertTrue(out_agy.applied)
        self.assertEqual(out_agy.effective_effort, "low")
        self.assertEqual(out_agy.to_dict()["effective_effort"], "low")
        agy_argv = json.loads(agy_args_log.read_text(encoding="utf-8"))
        self.assertIn("--effort", agy_argv)
        self.assertEqual(agy_argv[agy_argv.index("--effort") + 1], "low")

        # 3) Without effort_override, falls back to candidate["effort"] ("high")
        out_default: SpanRepairOutcome = execute_span_repair_aci(
            cfg,
            run_id="run-eff-1",
            step_name="architect_rewrite:S01",
            attempt=1,
            mode="expand_structure",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=codex_cand,
            scope_info={"mode": "subsection", "subsection_ids": ["S01"]},
            allowed_spans=[(11, 13)],
            repair_targets=[{"subsection_id": "S01", "line_start": 12, "line_end": 12, "engine": "section-check"}],
        )
        # Note: same patch as step 1 -> noop rejection, still records effective_effort="high"!
        self.assertFalse(out_default.applied)
        self.assertEqual(out_default.rejection_reason, "noop_patch_identical_to_original")
        self.assertEqual(out_default.effective_effort, "high")
        self.assertEqual(out_default.to_dict()["effective_effort"], "high")
        codex_argv_default = json.loads(codex_args_log.read_text(encoding="utf-8"))
        self.assertIn('model_reasoning_effort="high"', codex_argv_default)

    def test_build_aci_repair_prompt_displays_more_than_10_disjoint_patch_local_windows(self) -> None:
        cfg = self._make_config()
        target = self.repo_dir / "many_windows.typ"

        # Build a 240-line Typst document with 16 disjoint 3-line windows separated by 10+ lines
        lines = ["#import \"../Styles/styles.typ\": *", "", "== Large Section"]
        allowed_spans: list[tuple[int, int]] = []
        repair_targets: list[dict] = []
        for idx in range(1, 17):
            lines.append("")
            lines.append(f"=== Subsection {idx}")
            lines.append("")
            for filler in range(4):
                lines.append(f"Filler line {idx}.{filler}.")
            start_ln = len(lines) + 1
            lines.append(f"#paragraph_tab")
            lines.append(f"Marker target window {idx:02d} content line.")
            end_ln = len(lines)
            allowed_spans.append((start_ln, end_ln))
            repair_targets.append(
                {
                    "subsection_id": f"S{idx:02d}",
                    "block_id": f"L{start_ln:04d}",
                    "line_start": start_ln,
                    "line_end": end_ln,
                    "engine": "typst-lint",
                    "severity": "critical",
                    "template_ids": ["authoring.require-paragraph-tab"],
                    "prescriptions": [f"Fix window {idx:02d}."],
                }
            )
            for filler in range(4):
                lines.append(f"Trailing filler {idx}.{filler}.")
        doc_text = "\n".join(lines) + "\n"

        prompt = build_aci_repair_prompt(
            mode="patch_local",
            target_file=target,
            text=doc_text,
            scope_info={"mode": "section", "subsection_ids": [f"S{i:02d}" for i in range(1, 17)]},
            allowed_spans=allowed_spans,
            repair_targets=repair_targets,
            config=cfg,
        )

        # Every single one of the 16 windows must appear (previously truncated at 10!)
        for idx in range(1, 17):
            self.assertIn(f"Window #{idx} |", prompt)
            self.assertIn(f"Marker target window {idx:02d} content line.", prompt)

    def test_multi_subsection_preflight_checks_all_spliced_spans_and_tags_true_subsection(self) -> None:
        target = self.repo_dir / "multi.typ"
        target.write_text(MULTI_SUBSECTION_DOC, encoding="utf-8")
        orig_sha = sha256_file(target)

        # Patch S01 cleanly, but introduce a Stage 1 violation (bullet list inside #proof) in S02!
        mock_codex = _write_executable(
            self.bin_dir / "multi-span-codex",
            textwrap.dedent(
                """\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys

                _ = sys.stdin.read()
                out_path = Path(sys.argv[sys.argv.index("-o") + 1])
                out_path.write_text(json.dumps({
                    "status": "completed",
                    "summary": "Patched S01 and S02.",
                    "question": None,
                    "patches": [
                        {"line_start": 11, "line_end": 13, "replacement_text": "#proof[\\n  Clean S01 proof body.\\n]"},
                        {"line_start": 20, "line_end": 22, "replacement_text": "#proof[\\n  - Forbidden bullet in S02.\\n]"}
                    ],
                }), encoding="utf-8")
                print(json.dumps({"thread_id": "th-multi"}))
                sys.exit(0)
                """
            ),
        )
        cfg = self._make_config(codex_bin=str(mock_codex))
        cand = {"id": "codex-sol", "executor": "codex", "model": "gpt-6.1-sol", "effort": "high"}
        out = execute_span_repair_aci(
            cfg,
            run_id="run-multi-pf",
            step_name="scoped_fix:STAGE1_BATCH",
            attempt=1,
            mode="patch_local",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=cand,
            scope_info={"mode": "section", "subsection_ids": ["S01", "S02"]},
            allowed_spans=[(11, 13), (20, 22)],
            repair_targets=[
                {"subsection_id": "S01", "line_start": 12, "line_end": 12, "engine": "typst-lint"},
                {"subsection_id": "S02", "line_start": 21, "line_end": 21, "engine": "typst-lint"},
            ],
            effort_override="low",
        )
        self.assertFalse(out.applied)
        self.assertFalse(out.preflight_stage1_passed)
        self.assertEqual(out.effective_effort, "low")
        self.assertEqual(sha256_file(target), orig_sha)
        list_defects = [d for d in out.preflight_defects if d["template_id"] == "authoring.no-list-in-proof"]
        self.assertEqual(len(list_defects), 1)
        self.assertEqual(list_defects[0]["subsection_id"], "S02")

    def test_selector_preserves_explicit_effort_and_candidate_defaults(self) -> None:
        self.assertIsNone(extract_explicit_effort(None))
        self.assertIsNone(extract_explicit_effort({}))
        self.assertIsNone(extract_explicit_effort({"effort": None}))
        self.assertIsNone(extract_explicit_effort({"effort": "default"}))
        self.assertIsNone(extract_explicit_effort({"effort": "   "}))
        self.assertEqual(extract_explicit_effort({"effort": "xhigh"}), "xhigh")

        cfg = self._make_config()
        run_dir = self.state_dir / "runs" / "r-sel-eff"
        run_dir.mkdir(parents=True, exist_ok=True)
        routing_req = {"cli": "codex", "model": None, "effort": None}

        # No explicit --effort: routing_request["effort"] stays None, candidate gets default "high",
        # and explicit_effort in routing output is None.
        res_none = resolve_routing_candidates(
            cfg,
            run_dir=run_dir,
            target_file=str(self.repo_dir / "4.1.typ"),
            scope={"mode": "subsection", "subsection_ids": ["S01"], "lines": None, "document_stage": False},
            has_authoring_prompt=False,
            cli=routing_req["cli"],
            model=routing_req["model"],
            effort=routing_req["effort"],
            now=1_700_000_000,
        )
        self.assertEqual(res_none["status"], "assigned")
        self.assertIsNone(routing_req["effort"])
        self.assertIsNone(res_none["explicit_effort"])
        self.assertEqual(res_none["candidates"][0]["effort"], "high")

        # Explicit --effort xhigh: candidate and explicit_effort both reflect "xhigh".
        res_explicit = resolve_routing_candidates(
            cfg,
            run_dir=run_dir,
            target_file=str(self.repo_dir / "4.1.typ"),
            scope={"mode": "subsection", "subsection_ids": ["S01"], "lines": None, "document_stage": False},
            has_authoring_prompt=False,
            cli="codex",
            effort="xhigh",
            now=1_700_000_000,
        )
        self.assertEqual(res_explicit["status"], "assigned")
        self.assertEqual(res_explicit["explicit_effort"], "xhigh")
        self.assertEqual(res_explicit["candidates"][0]["effort"], "xhigh")


if __name__ == "__main__":
    unittest.main()
