"""Unit tests for SWE-agent style In-Memory Span-Splicing ACI (`aci.py`) and read-only CLI adapters."""
from __future__ import annotations

import json
from pathlib import Path
import textwrap
import unittest
from unittest.mock import patch

from math_runner.aci import (
    SPAN_PATCH_SCHEMA_PATH,
    SpanRepairOutcome,
    apply_patches_in_memory,
    build_aci_repair_prompt,
    execute_span_repair_aci,
    find_latex_macros_in_math,
)
from math_runner.adapters.agy import AgyAdapter
from math_runner.adapters.base import (
    CliRequest,
    CliResult,
    looks_like_span_patch_result,
    normalize_worker_result,
)
from math_runner.adapters.codex import CodexAdapter
from math_runner.adapters.opencode import OpencodeAdapter
from math_runner.config import MathRunnerConfig
from math_runner.gate import AUTHORING_RULE_PRESCRIPTIONS, run_stage1_typst_lint
from math_runner.workspace_guard import sha256_file

from helpers import cleanup_tree_with_unlink, make_case_dir, write_executable as _write_executable


SAMPLE_TYPST_DOC = """\
#import "../Styles/styles.typ": *

#local-tag-scope(s => [
== Sobolev Spaces

=== Completeness of fractional norms

#proposition(title: [Completeness of Sobolev spaces])[
  For every $s in RR$, the space $H^(s)(RR^(n))$ is complete.
]
#proof[
  Compressed proof line to expand.
]

=== Trace operator with pre-existing dirty title

#proposition(title: [Trace theorem; Taylor 1.6])[
  Out-of-scope proposition in S02.
]
#proof[
  Untouched S02 proof line.
]
])
"""


class SpanSplicingAciTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_dir = make_case_dir("span-aci")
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

    def test_span_patch_schema_strict_openai_and_agy_contract(self) -> None:
        self.assertTrue(SPAN_PATCH_SCHEMA_PATH.is_file())
        schema = json.loads(SPAN_PATCH_SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(schema["type"], "object")
        self.assertFalse(schema["additionalProperties"])
        props = schema["properties"]
        self.assertEqual(set(schema["required"]), set(props.keys()))
        self.assertEqual(set(props.keys()), {"status", "summary", "question", "patches"})
        self.assertEqual(props["status"]["enum"], ["completed", "needs_input", "blocked"])

        item_schema = props["patches"]["items"]
        self.assertEqual(item_schema["type"], "object")
        self.assertFalse(item_schema["additionalProperties"])
        self.assertEqual(
            set(item_schema["required"]),
            {"line_start", "line_end", "replacement_text"},
        )
        self.assertEqual(
            set(item_schema["properties"].keys()),
            {"line_start", "line_end", "replacement_text"},
        )

    def test_apply_patches_in_memory_bottom_to_top_prefix_stripping_and_trailing_newline(self) -> None:
        orig = "\n".join(f"line-{i}" for i in range(1, 11)) + "\n"
        patches = [
            {
                "line_start": 7,
                "line_end": 8,
                "replacement_text": "L0007:   indented-seven-a\nL0008: indented-seven-b\nL0009: indented-seven-c",
            },
            {
                "line_start": 2,
                "line_end": 3,
                "replacement_text": "replaced-two-a\nreplaced-two-b\nreplaced-two-c\n",
            },
        ]
        new_text, post_spans, delta, err = apply_patches_in_memory(
            orig,
            patches,
            allowed_spans=[(2, 4), (6, 9)],
        )
        self.assertIsNone(err)
        assert new_text is not None
        self.assertTrue(new_text.endswith("\n"))
        self.assertEqual(delta, 2)
        # Patch 1 expanded 2..3 (2 lines) -> 2..4 (3 lines, +1 shift);
        # Patch 2 expanded 7..8 -> shifted by +1 to 8..10 (3 lines)!
        self.assertEqual(post_spans, [(2, 4), (8, 10)])
        self.assertEqual(
            new_text.splitlines(),
            [
                "line-1",
                "replaced-two-a",
                "replaced-two-b",
                "replaced-two-c",
                "line-4",
                "line-5",
                "line-6",
                "  indented-seven-a",
                "indented-seven-b",
                "indented-seven-c",
                "line-9",
                "line-10",
            ],
        )

        # Contiguous allowed spans [(2, 4), (5, 7)] merge cleanly so a patch across (3, 6) is permitted;
        # also verify files WITHOUT trailing newline preserve absence of trailing newline.
        no_nl = "a\nb\nc\nd\ne\nf\ng"
        new_no_nl, spans_no_nl, delta_no_nl, err_no_nl = apply_patches_in_memory(
            no_nl,
            [{"line_start": 3, "line_end": 6, "replacement_text": "X"}],
            allowed_spans=[(2, 4), (5, 7)],
        )
        self.assertIsNone(err_no_nl)
        self.assertEqual(new_no_nl, "a\nb\nX\ng")
        self.assertEqual(spans_no_nl, [(3, 3)])
        self.assertEqual(delta_no_nl, -3)

    def test_splice_preserves_unedited_bytes_and_local_line_endings(self):
        for old,new in [
            ("first\r\n둘째\r\nlast\r\n","first\r\nnew\r\nmore\r\nlast\r\n"),
            ("first\r\n둘째\nlast","first\r\nnew\nmore\nlast"),
            ("first\r\n둘째","first\r\nnew\r\nmore"),
        ]:
            with self.subTest(old=old):
                result=apply_patches_in_memory(old,[
                    {"line_start":2,"line_end":2,"replacement_text":"new\nmore\n"}
                ],allowed_spans=[(2,2)])
                self.assertEqual(result,(new,[(2,3)],1,None))

    def test_apply_patches_rejects_out_of_span_overlapping_and_invalid_ranges(self) -> None:
        orig = "\n".join(f"line-{i}" for i in range(1, 11)) + "\n"

        # 1) Out-of-span patch -> rejected (structural 0% workspace_guard violation!)
        out_txt, _, _, out_err = apply_patches_in_memory(
            orig,
            [{"line_start": 4, "line_end": 6, "replacement_text": "rogue"}],
            allowed_spans=[(1, 5)],
        )
        self.assertIsNone(out_txt)
        self.assertIsNotNone(out_err)
        self.assertIn("patch_outside_allowed_spans", out_err or "")

        # 2) Overlapping patches -> rejected
        ov_txt, _, _, ov_err = apply_patches_in_memory(
            orig,
            [
                {"line_start": 2, "line_end": 5, "replacement_text": "A"},
                {"line_start": 5, "line_end": 6, "replacement_text": "B"},
            ],
            allowed_spans=[(1, 10)],
        )
        self.assertIsNone(ov_txt)
        self.assertIn("overlapping_patches", ov_err or "")

        # 3) Inverted line_start > line_end and beyond-EOF -> rejected
        inv_txt, _, _, inv_err = apply_patches_in_memory(
            orig,
            [{"line_start": 6, "line_end": 4, "replacement_text": "A"}],
            allowed_spans=[(1, 10)],
        )
        self.assertIsNone(inv_txt)
        self.assertIn("invalid_line_span", inv_err or "")

        eof_txt, _, _, eof_err = apply_patches_in_memory(
            orig,
            [{"line_start": 9, "line_end": 12, "replacement_text": "A"}],
            allowed_spans=[(1, 20)],
        )
        self.assertIsNone(eof_txt)
        self.assertIn("invalid_line_span", eof_err or "")

        # 4) Empty patches list -> rejected
        emp_txt, _, _, emp_err = apply_patches_in_memory(orig, [], allowed_spans=[(1, 10)])
        self.assertIsNone(emp_txt)
        self.assertEqual(emp_err, "empty_patches")

    def test_build_aci_repair_prompt_expand_structure_and_patch_local_modes(self) -> None:
        cfg = self._make_config()
        target = self.repo_dir / "4.1.typ"
        scope_info = {
            "mode": "subsection",
            "subsection_ids": ["S01"],
            "lines": None,
            "glossary": "glossary.typ",
        }
        repair_targets = [
            {
                "subsection_id": "S01",
                "block_id": "P01",
                "line_start": 11,
                "line_end": 13,
                "engine": "section-check",
                "severity": "major",
                "template_ids": ["S_exposition_density", "P_missing_state_gap"],
                "prescriptions": ["Expand proof with H^s -> L^2 -> H^s roadmap."],
            }
        ]
        preflight_fb = [
            {
                "template_id": "authoring.no-list-in-proof",
                "line_start": 12,
                "line_end": 12,
                "prescription": "Replace bullet list inside #proof with prose.",
                "offending_line_text": "  - Step 1 bullet",
            }
        ]

        p_expand = build_aci_repair_prompt(
            mode="expand_structure",
            target_file=target,
            text=SAMPLE_TYPST_DOC,
            scope_info=scope_info,
            allowed_spans=[(8, 13)],
            repair_targets=repair_targets,
            preflight_feedback=preflight_fb,
            user_note="Keep Fourier notation consistent.",
            config=cfg,
        )
        self.assertIn("Architect Rewriter", p_expand)
        self.assertIn("Do NOT apply a superficial 1-sentence Band-Aid", p_expand)
        self.assertIn("L0008-L0013", p_expand)
        self.assertIn("L0012:   Compressed proof line to expand.", p_expand)
        self.assertIn("S_exposition_density", p_expand)
        self.assertIn("authoring.no-list-in-proof", p_expand)
        self.assertIn("  - Step 1 bullet", p_expand)
        self.assertIn("glossary.typ", p_expand)
        self.assertIn("Keep Fourier notation consistent.", p_expand)
        self.assertIn("math-writing-and-logic/SKILL.md", p_expand)
        self.assertIn("my-typst-style/SKILL.md", p_expand)

        p_local = build_aci_repair_prompt(
            mode="patch_local",
            target_file=target,
            text=SAMPLE_TYPST_DOC,
            scope_info=scope_info,
            allowed_spans=[(11, 13)],
            repair_targets=repair_targets,
            config=cfg,
        )
        self.assertIn("Surgical Editor", p_local)
        self.assertIn("L0011-L0013", p_local)
        self.assertIn("P_missing_state_gap", p_local)
        self.assertIn("READ-ONLY sandbox", p_local)

        with self.assertRaises(ValueError):
            build_aci_repair_prompt(
                mode="unknown_mode",
                target_file=target,
                text=SAMPLE_TYPST_DOC,
                scope_info=scope_info,
                allowed_spans=[(1, 5)],
                repair_targets=[],
            )

    def test_paragraph_tab_prompt_rules_and_gate_prescription_mapping(self) -> None:
        cfg = self._make_config()
        target = self.repo_dir / "4.1.typ"
        target.write_text(SAMPLE_TYPST_DOC, encoding="utf-8")
        scope_info = {"mode": "subsection", "subsection_ids": ["S01"], "lines": None}

        # 1) Both ACI repair prompt modes include concise `#paragraph_tab` boundary rules
        for mode in ("expand_structure", "patch_local"):
            prompt = build_aci_repair_prompt(
                mode=mode,
                target_file=target,
                text=SAMPLE_TYPST_DOC,
                scope_info=scope_info,
                allowed_spans=[(8, 13)],
                repair_targets=[],
                config=cfg,
            )
            self.assertIn("authoring.require-paragraph-tab", prompt)
            self.assertIn("#paragraph_tab", prompt)
            self.assertIn("top-level prose paragraph", prompt)
            self.assertIn("after a blank line inside `#proof[...]`", prompt)
            self.assertIn("opening sentence immediately inside `#proof[`", prompt)
            self.assertIn("continuous equation explanation", prompt)
            self.assertIn("same-paragraph continuation directly following a display equation", prompt)

        # 2) `gate.py` registers `authoring.require-paragraph-tab` with complete guidance
        rx = AUTHORING_RULE_PRESCRIPTIONS.get("authoring.require-paragraph-tab", "")
        self.assertTrue(rx)
        self.assertIn("#paragraph_tab", rx)
        self.assertIn("top-level prose paragraph", rx)
        self.assertIn("#proof[...]", rx)
        for opener in ("#proof[", "#proposition[", "#definition[", "#lemma[", "#theorem["):
            self.assertIn(opener, rx)
        self.assertIn("same-paragraph continuations directly following a display equation", rx)

        # 3) `run_stage1_typst_lint` maps `authoring.require-paragraph-tab` diagnostics cleanly
        mock_lint = _write_executable(
            self.bin_dir / "mock-typst-lint-ptab",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json, sys
                print(json.dumps({
                    "passed": False,
                    "parse_failures": [],
                    "configuration_failures": [],
                    "diagnostics": [
                        {
                            "rule_id": "authoring.require-paragraph-tab",
                            "line": 12,
                            "grade": "error",
                            "explanation": "Missing #paragraph_tab before new paragraph."
                        },
                        {
                            "rule_id": "authoring.require-paragraph-tab",
                            "line": 14,
                            "grade": "warning",
                            "explanation": ""
                        }
                    ]
                }))
                sys.exit(1)
                """
            ),
        )
        cfg_mock = self._make_config(typst_lint_bin=str(mock_lint))
        summary, defects = run_stage1_typst_lint(cfg_mock, target, subsection_id="S01")
        self.assertFalse(summary["passed"])
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(len(defects), 2)

        d0, d1 = defects
        self.assertEqual(d0["template_id"], "authoring.require-paragraph-tab")
        self.assertEqual(d0["severity"], "critical")
        self.assertEqual(d0["line_start"], 12)
        self.assertIn("Missing #paragraph_tab before new paragraph.", d0["prescription"])
        self.assertIn(rx, d0["prescription"])

        self.assertEqual(d1["template_id"], "authoring.require-paragraph-tab")
        self.assertEqual(d1["severity"], "major")
        self.assertEqual(d1["line_start"], 14)
        self.assertEqual(d1["prescription"], rx)

    def test_adapters_read_only_commands_and_patches_preservation(self) -> None:
        cfg = self._make_config()
        schema_str = str(SPAN_PATCH_SCHEMA_PATH)
        last_msg_path = self.case_dir / "codex_last.json"

        patch_payload = {
            "status": "completed",
            "summary": "Expanded proof cleanly.",
            "question": None,
            "patches": [
                {"line_start": 11, "line_end": 13, "replacement_text": "#proof[\n  Clean proof.\n]"}
            ],
        }
        self.assertTrue(looks_like_span_patch_result(patch_payload))
        norm = normalize_worker_result(patch_payload)
        self.assertEqual(norm["patches"], patch_payload["patches"])
        # Legacy worker_result without patches must NOT gain a synthetic `patches` key
        legacy_norm = normalize_worker_result(
            {"status": "completed", "changed_files": ["a.typ"], "summary": "ok", "remaining_issues": [], "question": None}
        )
        self.assertNotIn("patches", legacy_norm)

        # 1) Codex read-only command + output parsing
        codex = CodexAdapter()
        c_req = CliRequest(
            run_id="r-aci",
            step_name="architect_rewrite:S01",
            repo_root=str(self.repo_dir),
            executor="codex",
            model="gpt-5.4",
            effort="high",
            prompt="Rewrite S01",
            output_schema_path=schema_str,
            read_only=True,
        )
        c_cmd = codex.build_command(c_req, cfg, str(last_msg_path))
        self.assertIn("--skip-git-repo-check", c_cmd.argv)
        self.assertIn('sandbox_mode="read-only"', c_cmd.argv)
        self.assertIn("--output-schema", c_cmd.argv)
        self.assertEqual(c_cmd.argv[c_cmd.argv.index("--output-schema") + 1], schema_str)
        self.assertEqual(c_cmd.argv[-3:], ["-o", str(last_msg_path), "-"])

        last_msg_path.write_text(json.dumps(patch_payload), encoding="utf-8")
        c_sid, c_struct = codex.parse_output(c_req, '{"thread_id":"th-123"}\n', str(last_msg_path))
        self.assertEqual(c_sid, "th-123")
        assert c_struct is not None
        self.assertEqual(normalize_worker_result(c_struct)["patches"], patch_payload["patches"])

        # 2) Agy read-only command + output parsing
        agy = AgyAdapter()
        a_req = CliRequest(
            run_id="r-aci",
            step_name="scoped_fix:S01",
            repo_root=str(self.repo_dir),
            executor="agy",
            model="gemini-3.1-pro-high",
            effort="high",
            prompt="Patch S01",
            output_schema_path=schema_str,
            read_only=True,
        )
        a_cmd = agy.build_command(a_req, cfg, str(last_msg_path))
        self.assertIn("--mode", a_cmd.argv)
        self.assertEqual(a_cmd.argv[a_cmd.argv.index("--mode") + 1], "plan")
        self.assertIn("--json-schema", a_cmd.argv)
        self.assertEqual(a_cmd.argv[a_cmd.argv.index("--json-schema") + 1], schema_str)
        a_stdout = json.dumps({"conversation_id": "conv-9", "structured_output": patch_payload})
        a_sid, a_struct = agy.parse_output(a_req, a_stdout, None)
        self.assertEqual(a_sid, "conv-9")
        assert a_struct is not None
        self.assertEqual(normalize_worker_result(a_struct)["patches"], patch_payload["patches"])

        # 3) Opencode read-only command + chunked part parsing
        oc = OpencodeAdapter()
        o_req = CliRequest(
            run_id="r-aci",
            step_name="scoped_fix:S01",
            repo_root=str(self.repo_dir),
            executor="opencode",
            model="opencode/glm-5.1",
            effort="default",
            prompt="Patch S01",
            output_schema_path=schema_str,
            read_only=True,
        )
        o_cmd = oc.build_command(o_req, cfg, str(last_msg_path))
        self.assertNotIn("--auto", o_cmd.argv)
        raw_json = json.dumps(patch_payload)
        mid = len(raw_json) // 2
        o_stdout = "\n".join(
            [
                json.dumps({"sessionID": "oc-1", "messageID": "m1", "part": {"text": raw_json[:mid]}}),
                json.dumps({"sessionID": "oc-1", "messageID": "m1", "part": {"text": raw_json[mid:]}}),
            ]
        )
        o_sid, o_struct = oc.parse_output(o_req, o_stdout, None)
        self.assertEqual(o_sid, "oc-1")
        assert o_struct is not None
        self.assertEqual(normalize_worker_result(o_struct)["patches"], patch_payload["patches"])

        from math_runner.adapters.opencode import worker_output
        path = self.case_dir / "opencode.jsonl"
        path.write_text(o_stdout)
        self.assertEqual(worker_output(path), ("oc-1", o_stdout, None))
        self.assertFalse(worker_output(path, "other")[1])
        self.assertFalse(worker_output(path, failed=True)[1])
        for mixed in (o_stdout.replace("oc-1", "child", 1), o_stdout.replace("m1", "m2", 1),
                      o_stdout.replace('"part":', '"type": "text", "part":', 1),
                      o_stdout + '\n{"type":"error"}', o_stdout[:-3]):
            path.write_text(mixed)
            self.assertIsNone(oc.parse_output(o_req, mixed, None)[1])
            self.assertFalse(worker_output(path)[1])

    def test_nested_comments_do_not_expose_math_identifiers(self):
        self.assertFalse(find_latex_macros_in_math("$ a /* outer /* inner */ widehat */ = b $"))
        self.assertFalse(find_latex_macros_in_math("/* outer /* inner */ $ widehat $ */"))
        actual=find_latex_macros_in_math("$ a /* before /* nested */ $ */ + widehat(x) $")
        self.assertEqual(len(actual),1)

    def test_latex_macro_in_math_guard_flags_only_math_spans_in_scope(self) -> None:
        text = (
            "== Intro\n"  # L1
            "Prose mentions widehat and mathbb outside math.\n"  # L2: markup, ignored
            "$widehat(tau_(y)u)(xi) = hat(u)(xi)$\n"  # L3: flagged widehat
            "$hat(u) + tilde(v) + bb(R) + cal(A) + frak(g) + upright(d) + bold(x) + op(\"div\")$\n"  # L4: clean
            "$x \"widehat in a string\" + y // mathbb in comment\n"  # L5: math continues, string/comment ignored
            "  + mathcal(F) + text{foo}$\n"  # L6: flagged mathcal + text{
            "$ \\frac{1}{2} + \\left( a \\right) + text(\"ok\") $\n"  # L7: flagged \frac, \left, \right
            "`raw $mathbb(R)$ code`\n"  # L8: raw, ignored
            "/* $mathrm(d)$ */ $sym.arrow$\n"  # L9: block comment ignored
        )
        all_hits = find_latex_macros_in_math(text, subsection_id="S01")
        got = sorted((d["line_start"], d["prescription"].split("`")[1]) for d in all_hits)
        self.assertEqual(
            got,
            [
                (3, "widehat"),
                (6, "mathcal"),
                (6, "text{"),
                (7, "\\frac"),
                (7, "\\left"),
                (7, "\\right"),
            ],
        )
        for d in all_hits:
            self.assertEqual(d["template_id"], "typst.latex_macro_in_math")
            self.assertEqual(d["engine"], "typst-lint")
            self.assertEqual(d["severity"], "critical")
            self.assertEqual(d["subsection_id"], "S01")
        self.assertIn("hat(...)", next(d for d in all_hits if d["line_start"] == 3)["prescription"])
        self.assertIn("cal(...)", next(d for d in all_hits if "mathcal" in d["prescription"])["prescription"])

        # Scoped: only hits on lines inside line_spans are reported
        scoped = find_latex_macros_in_math(text, line_spans=[(4, 6)])
        self.assertEqual(sorted({d["line_start"] for d in scoped}), [6])
        self.assertEqual(find_latex_macros_in_math(text, line_spans=[(4, 5)]), [])

        # Valid Typst only -> zero hits
        self.assertEqual(find_latex_macros_in_math("$hat(u)(xi) = integral_(RR^(n)) e^(-i x dot xi) u(x) dif x$\n"), [])

    def test_execute_span_repair_aci_stage1_preflight_rejection_and_atomic_success(self) -> None:
        target = self.repo_dir / "4.1.typ"
        target.write_text(SAMPLE_TYPST_DOC, encoding="utf-8")
        orig_sha = sha256_file(target)

        # Stub codex controlled by scenario file:
        # 1) syntax_error -> unclosed `$` in patch -> rejected by 50ms Stage 1 preflight, target untouched!
        # 2) authoring_violation -> bullet list `- item` inside #proof -> rejected, target untouched!
        # 3) out_of_bounds -> patch touches line 17 (in S02, outside allowed S01 8..13) -> rejected, target untouched!
        # 4) valid_expand -> expands S01 proof cleanly (even while S02 L17 still has dirty title outside S01!) -> applied!
        scenario_file = self.case_dir / "scenario.txt"
        mock_codex = _write_executable(
            self.bin_dir / "aci-codex",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys

                _prompt = sys.stdin.read()
                assert 'sandbox_mode="read-only"' in sys.argv, f"Expected read-only sandbox: {{sys.argv}}"
                assert "--output-schema" in sys.argv, f"Expected --output-schema: {{sys.argv}}"
                scen = Path({str(scenario_file)!r}).read_text(encoding="utf-8").strip()

                if scen == "syntax_error":
                    patches = [{{"line_start": 11, "line_end": 13, "replacement_text": "#proof[\\n  Broken math $u_(m) + \\n]"}}]
                elif scen == "authoring_violation":
                    patches = [{{"line_start": 11, "line_end": 13, "replacement_text": "#proof[\\n  - Forbidden bullet in proof.\\n]"}}]
                elif scen == "out_of_bounds":
                    patches = [{{"line_start": 17, "line_end": 19, "replacement_text": "#proposition(title: [Clean])[\\n  X.\\n]"}}]
                elif scen == "latex_macro":
                    patches = [{{"line_start": 11, "line_end": 13, "replacement_text": "#proof[\\n  Translating gives $widehat(tau_(y)u)(xi) = e^(-i y dot xi) hat(u)(xi)$.\\n]"}}]
                else:
                    patches = [{{
                        "line_start": 11,
                        "line_end": 13,
                        "replacement_text": (
                            "#proof[\\n"
                            "  To establish completeness, we transfer Cauchy sequences to $L^(2)(RR^(n))$ via the Fourier multiplier.\\n\\n"
                            "  #paragraph_tab\\n"
                            "  Conversely, we lift the $L^(2)$ limit $hat(u)(xi)$ back to $H^(s)(RR^(n))$.\\n"
                            "]"
                        ),
                    }}]

                out_path = Path(sys.argv[sys.argv.index("-o") + 1])
                out_path.write_text(json.dumps({{
                    "status": "completed",
                    "summary": f"Scenario {{scen}}",
                    "question": None,
                    "patches": patches,
                }}), encoding="utf-8")
                print(json.dumps({{"thread_id": f"th-{{scen}}"}}))
                sys.exit(0)
                """
            ),
        )

        cfg = self._make_config(codex_bin=str(mock_codex))
        cand = {"id": "codex-gpt-5.4", "executor": "codex", "model": "gpt-5.4", "effort": "high"}
        scope_info = {"mode": "subsection", "subsection_ids": ["S01"], "lines": None}
        rtargets = [
            {
                "subsection_id": "S01",
                "block_id": "P01",
                "line_start": 11,
                "line_end": 13,
                "engine": "section-check",
                "template_ids": ["S_exposition_density"],
                "prescriptions": ["Expand proof."],
            }
        ]

        # 1) Syntax error in patch -> file untouched on disk!
        scenario_file.write_text("syntax_error", encoding="utf-8")
        out1: SpanRepairOutcome = execute_span_repair_aci(
            cfg,
            run_id="run-aci-1",
            step_name="architect_rewrite:S01",
            attempt=1,
            mode="expand_structure",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=cand,
            scope_info=scope_info,
            allowed_spans=[(8, 13)],
            repair_targets=rtargets,
        )
        self.assertFalse(out1.applied)
        self.assertFalse(out1.preflight_stage1_passed)
        self.assertEqual(out1.rejection_reason, "stage1_preflight_failed")
        self.assertTrue(any(d["template_id"] == "typst.parse_error" for d in out1.preflight_defects))
        self.assertEqual(sha256_file(target), orig_sha)
        self.assertEqual(out1.target_sha256_after, orig_sha)

        # 2) Authoring rule violation (`- Forbidden bullet`) -> file untouched on disk!
        scenario_file.write_text("authoring_violation", encoding="utf-8")
        out2 = execute_span_repair_aci(
            cfg,
            run_id="run-aci-1",
            step_name="architect_rewrite:S01",
            attempt=2,
            mode="expand_structure",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=cand,
            scope_info=scope_info,
            allowed_spans=[(8, 13)],
            repair_targets=rtargets,
        )
        self.assertFalse(out2.applied)
        self.assertFalse(out2.preflight_stage1_passed)
        self.assertTrue(any(d["template_id"] == "authoring.no-list-in-proof" for d in out2.preflight_defects))
        self.assertEqual(sha256_file(target), orig_sha)

        # 3) Out-of-bounds patch touching S02 -> rejected structurally, file untouched on disk!
        scenario_file.write_text("out_of_bounds", encoding="utf-8")
        out3 = execute_span_repair_aci(
            cfg,
            run_id="run-aci-1",
            step_name="scoped_fix:S01",
            attempt=3,
            mode="patch_local",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=cand,
            scope_info=scope_info,
            allowed_spans=[(8, 13)],
            repair_targets=rtargets,
        )
        self.assertFalse(out3.applied)
        self.assertIn("patch_outside_allowed_spans", out3.rejection_reason or "")
        self.assertEqual(sha256_file(target), orig_sha)

        # 3b) LaTeX-only `widehat(...)` inside math (AST-valid, but `typst compile` fails) -> rejected before disk write!
        scenario_file.write_text("latex_macro", encoding="utf-8")
        out3b = execute_span_repair_aci(
            cfg,
            run_id="run-aci-1",
            step_name="scoped_fix:S01",
            attempt=5,
            mode="patch_local",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=cand,
            scope_info=scope_info,
            allowed_spans=[(8, 13)],
            repair_targets=rtargets,
        )
        self.assertFalse(out3b.applied)
        self.assertFalse(out3b.preflight_stage1_passed)
        self.assertEqual(out3b.rejection_reason, "stage1_preflight_failed")
        latex_defects = [d for d in out3b.preflight_defects if d["template_id"] == "typst.latex_macro_in_math"]
        self.assertEqual(len(latex_defects), 1)
        self.assertEqual(latex_defects[0]["engine"], "typst-lint")
        self.assertEqual(latex_defects[0]["line_start"], 12)
        self.assertIn("widehat", latex_defects[0]["prescription"])
        self.assertIn("hat(...)", latex_defects[0]["prescription"])
        self.assertEqual(sha256_file(target), orig_sha)

        # 4) Valid expansion in S01 -> passes 50ms Stage 1 preflight on S01 spliced span (ignoring S02's dirty title) and writes atomically!
        scenario_file.write_text("valid_expand", encoding="utf-8")
        out4 = execute_span_repair_aci(
            cfg,
            run_id="run-aci-1",
            step_name="architect_rewrite:S01",
            attempt=4,
            mode="expand_structure",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=cand,
            scope_info=scope_info,
            allowed_spans=[(8, 13)],
            repair_targets=rtargets,
            preflight_feedback=out2.preflight_defects,
        )
        self.assertTrue(out4.applied)
        self.assertTrue(out4.preflight_stage1_passed)
        self.assertIsNone(out4.rejection_reason)
        self.assertEqual(out4.preflight_defects, [])
        self.assertEqual(out4.spliced_spans, [(11, 16)])
        self.assertEqual(out4.line_delta, 3)
        self.assertNotEqual(out4.target_sha256_after, orig_sha)
        self.assertEqual(sha256_file(target), out4.target_sha256_after)
        self.assertFalse(out4.used_legacy_direct_edit)

        # Confirm zero leftover scratch/tmp files inside repo_dir or log_dir
        repo_files = [p.name for p in self.repo_dir.iterdir()]
        self.assertEqual(sorted(repo_files), ["4.1.typ", "main.typ"])
        log_dir = self.state_dir / "runs" / "run-aci-1" / "logs"
        leftover_preflight = [p.name for p in log_dir.iterdir() if p.name.startswith(".aci-preflight-")]
        self.assertEqual(leftover_preflight, [])

    def _exercise_worker(self, worker):
        with patch("math_runner.aci.run_cli",side_effect=worker):
            return execute_span_repair_aci(
                self._make_config(),run_id="test",step_name="scoped_fix",attempt=1,
                mode="patch_local",target_file=self.repo_dir/"case.typ",repo_root=self.repo_dir,
                candidate={"id":"test","executor":"codex","model":"test","effort":"high"},
                scope_info={"mode":"subsection","subsection_ids":["S01"]},
                allowed_spans=[(2,2)],repair_targets=[],
            )

    def test_editor_save_during_structured_patch_survives(self):
        path=self.repo_dir/"case.typ"
        path.write_bytes(b"first\nsecond\nlast\n")
        def editor(*_args,**_kwargs):
            path.write_bytes(b"first\nsecond\neditor\n")
            return CliResult("ok",0,None,{"patches":[
                {"line_start":2,"line_end":2,"replacement_text":"worker"}]},"","",None,None)
        out=self._exercise_worker(editor)
        self.assertFalse(out.applied)
        self.assertEqual(out.rejection_reason,"target_changed_during_repair")
        self.assertEqual(path.read_bytes(),b"first\nsecond\neditor\n")

    def test_unclaimed_editor_save_is_not_a_legacy_patch(self):
        path = self.repo_dir / "case.typ"
        path.write_bytes(b"first\nsecond\nlast\n")

        def editor(*_args, **_kwargs):
            path.write_bytes(b"first\nsecond\neditor\n")
            return CliResult("ok", 0, None, {"changed_files": []}, "", "", None, None)

        out = self._exercise_worker(editor)
        self.assertFalse(out.applied)
        self.assertEqual(out.rejection_reason, "target_changed_during_repair")
        self.assertEqual(path.read_bytes(), b"first\nsecond\neditor\n")

    def test_legacy_claim_does_not_authorize_overwriting_an_editor_save(self):
        path = self.repo_dir / "case.typ"
        original = b"first\nsecond\nlast\n"
        edited = b"editor\nsecond\nlast\n"
        for save_on in ("initial", "retry"):
            with self.subTest(save_on=save_on):
                path.write_bytes(original)
                calls = []

                def worker(req, *_args, **_kwargs):
                    calls.append(req.read_only)
                    if not req.read_only:
                        (Path(req.repo_root) / path.name).write_bytes(b"first\nworker\nlast\n")
                    if req.read_only == (save_on == "initial"):
                        path.write_bytes(edited)
                    return CliResult("ok", 0, None, {"changed_files": [path.name]}, "", "", None, None)

                out = self._exercise_worker(worker)
                self.assertEqual(path.read_bytes(), edited)
                self.assertEqual(calls, [True] if save_on == "initial" else [True, False])
                self.assertFalse(out.applied)
                self.assertEqual(out.rejection_reason, "target_changed_during_repair")
                self.assertEqual(out.target_sha256_after, sha256_file(path))

    def test_unreported_or_failed_retry_never_publishes_edits(self):
        path = self.repo_dir / "case.typ"
        original = b"first\nsecond\nlast\n"
        for status, changed in (("ok", []), ("ok", ["different.typ"]),
                                ("ok", [path.name, "extra.typ"]), ("timed_out", [path.name])):
            with self.subTest(status=status, changed=changed):
                path.write_bytes(original)
                workspaces = []

                def worker(req, *_args, **_kwargs):
                    if req.read_only:
                        return CliResult("ok", 0, None, {"changed_files": [path.name]}, "", "", None, None)
                    workspaces.append(Path(req.repo_root))
                    (workspaces[-1] / path.name).write_bytes(b"unapproved\nsecond\nlast\n")
                    return CliResult(status, 0, None, {"changed_files": changed}, "", "", None, None)

                out = self._exercise_worker(worker)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(out.applied)
                self.assertEqual(out.target_sha256_after, out.target_sha256_before)
                self.assertEqual(out.cli_result.status, status)
                self.assertEqual(len(workspaces), 1)
                self.assertFalse(workspaces[0].exists())

    def test_legacy_candidate_is_private_until_checked_and_published(self):
        for path in (self.repo_dir / "part" / "case.typ", self.case_dir / "draft.typ"):
            with self.subTest(path=path):
                original = b"first\nsecond\nlast\n"
                desired = b"first\ncorrected\nlast\n"
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(original)
                rel = path.relative_to(self.repo_dir) if path.is_relative_to(self.repo_dir) else Path(path.name)
                roots = []

                def worker(req, *_args, **_kwargs):
                    root = Path(req.repo_root)
                    roots.append(root)
                    draft = root / rel
                    self.assertIn(f"Target File: {draft}\n", req.prompt)
                    self.assertNotIn(str(path), req.prompt)
                    self.assertEqual(draft.read_bytes(), original)
                    if not req.read_only:
                        self.assertNotIn("READ-ONLY sandbox", req.prompt)
                        self.assertEqual(req.output_schema_path, str(self._make_config().worker_schema_path))
                        draft.write_bytes(desired)
                    return CliResult("ok", 0, None, {"changed_files": [str(rel)]}, "", "", None, None)

                def preflight(*_args, **kwargs):
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(kwargs["candidate_text"].encode(), desired)
                    self.assertTrue(all(not root.exists() for root in roots))
                    return True, [], None

                with patch("math_runner.aci.run_cli", side_effect=worker), patch(
                        "math_runner.aci._run_stage1_preflight_on_candidate", side_effect=preflight) as check:
                    result = execute_span_repair_aci(
                        self._make_config(), run_id="legacy", step_name="scoped_fix", attempt=1,
                        mode="patch_local", target_file=path, repo_root=self.repo_dir,
                        candidate={"executor": "codex", "model": "test"}, scope_info={},
                        allowed_spans=[(2, 2)], repair_targets=[])
                self.assertEqual(len(set(roots)), 2)
                self.assertTrue(result.applied)
                self.assertTrue(result.used_legacy_direct_edit)
                check.assert_called_once()
                self.assertEqual(path.read_bytes(), desired)

    def test_legacy_retry_cannot_replace_copy_with_a_link(self):
        path = self.repo_dir / "case.typ"
        original = b"first\nsecond\nlast\n"
        path.write_bytes(original)

        def worker(req, *_args, **_kwargs):
            if not req.read_only:
                draft = Path(req.repo_root) / path.name
                draft.unlink()
                draft.symlink_to(path)
            return CliResult("ok", 0, None, {"changed_files": [path.name]}, "", "", None, None)

        out = self._exercise_worker(worker)
        self.assertFalse(out.applied)
        self.assertEqual(out.rejection_reason, "unverified_legacy_edit")
        self.assertEqual(path.read_bytes(), original)

    def test_direct_and_compatibility_edits_obey_scope_and_preflight(self):
        path=self.repo_dir/"case.typ"
        initial=b"first\nsecond\nlast\n"
        for retry in (False,True):
            for after in (b"first\nsecond\nchanged\n",b"first\n$ widehat(x) $\nlast\n",
                          b"first\nsecond\n",b"first\r\nnew\r\nlast\r\n"):
                with self.subTest(retry=retry,after=after):
                    path.write_bytes(initial)
                    calls=[]
                    def legacy(request,*_args,**_kwargs):
                        calls.append(request.read_only)
                        if not retry or not request.read_only:
                            (Path(request.repo_root) / path.name).write_bytes(after)
                        return CliResult("ok",0,None,{"changed_files":[path.name]},"","",None,None)
                    out=self._exercise_worker(legacy)
                    self.assertEqual(calls,[True,False] if retry else [True])
                    self.assertFalse(out.applied)
                    self.assertTrue(out.used_legacy_direct_edit)
                    self.assertFalse(out.preflight_stage1_passed)
                    self.assertTrue(out.preflight_defects)
                    self.assertEqual(path.read_bytes(),initial)

    def test_legacy_direct_edit_mock_compatibility_and_quota_propagation(self) -> None:
        target = self.repo_dir / "legacy.typ"
        target.write_text(SAMPLE_TYPST_DOC, encoding="utf-8")
        orig_sha = sha256_file(target)

        legacy_codex = _write_executable(
            self.bin_dir / "legacy-codex",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys
                _ = sys.stdin.read()
                tpath = Path({target.name!r})
                tpath.write_text(tpath.read_text(encoding="utf-8").replace("Compressed proof line to expand.", "Direct legacy edit line."), encoding="utf-8")
                out_path = Path(sys.argv[sys.argv.index("-o") + 1])
                out_path.write_text(json.dumps({{
                    "status": "completed",
                    "changed_files": ["legacy.typ"],
                    "summary": "Legacy direct edit.",
                    "remaining_issues": [],
                    "question": None,
                }}), encoding="utf-8")
                sys.exit(0)
                """
            ),
        )
        cfg_leg = self._make_config(codex_bin=str(legacy_codex))
        cand = {"id": "codex-sol", "executor": "codex", "model": "gpt-5.4", "effort": "high"}
        out_leg = execute_span_repair_aci(
            cfg_leg,
            run_id="run-leg",
            step_name="scoped_fix:S01",
            attempt=1,
            mode="patch_local",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=cand,
            scope_info={"mode": "subsection", "subsection_ids": ["S01"]},
            allowed_spans=[(8, 13)],
            repair_targets=[],
        )
        self.assertTrue(out_leg.applied)
        self.assertTrue(out_leg.used_legacy_direct_edit)
        self.assertNotEqual(out_leg.target_sha256_after, orig_sha)

        # Quota 429 propagation with deterministic now_fn
        quota_codex = _write_executable(
            self.bin_dir / "quota-codex",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import sys
                _ = sys.stdin.read()
                sys.stderr.write("429 Too Many Requests: retry-after: 90s\\n")
                sys.exit(1)
                """
            ),
        )
        cfg_q = self._make_config(codex_bin=str(quota_codex))
        cur_sha = sha256_file(target)
        out_q = execute_span_repair_aci(
            cfg_q,
            run_id="run-q",
            step_name="scoped_fix:S01",
            attempt=1,
            mode="patch_local",
            target_file=target,
            repo_root=self.repo_dir,
            candidate=cand,
            scope_info={"mode": "subsection", "subsection_ids": ["S01"]},
            allowed_spans=[(8, 13)],
            repair_targets=[],
            now_fn=lambda: 1_700_000_000,
        )
        self.assertFalse(out_q.applied)
        self.assertEqual(out_q.cli_result.status, "quota_429")
        self.assertEqual(out_q.cli_result.retry_after_sec, 90)
        self.assertEqual(sha256_file(target), cur_sha)


if __name__ == "__main__":
    unittest.main()
