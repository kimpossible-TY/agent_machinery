"""Contract edge cases for the standalone math writer."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from math_runner import aci, harness_capture, store
from math_runner.config import MathRunnerConfig


class MathCaptureTests(unittest.TestCase):
    def test_standalone_writers_share_contract(self):
        writer = Path(harness_capture.__file__)
        other = writer.parents[3] / "runner/src/omb_runner/harness_capture.py"
        self.assertEqual(writer.read_bytes(), other.read_bytes())

    def test_prompt_fingerprint_uses_the_bytes_written_to_stdin(self):
        from math_runner.adapters.base import CliRequest
        from math_runner.cli_runner import run_cli
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / "mock-codex"
            worker.write_text(f"#!{sys.executable} -B\nimport sys\n"
                              "from pathlib import Path\n"
                              "Path('stdin').write_bytes(sys.stdin.buffer.read())\n")
            worker.chmod(0o700)
            config = MathRunnerConfig(state_dir=root / "state", codex_bin=str(worker))
            req = CliRequest(run_id="prompt-bytes", step_name="worker", repo_root=tmp,
                             executor="codex", model="fixture", effort=None, prompt="경로 \udcff")
            run_cli(req, config)
            sent = (root / "stdin").read_bytes()
            metadata = harness_capture.request_metadata(req)
            self.assertTrue(sent.endswith(b"\xff"))
            self.assertEqual(metadata["prompt_bytes"], len(sent))
            self.assertEqual(metadata["prompt_sha256"], sha256(sent).hexdigest())

    def test_compatibility_retry_preserves_both_usage_reports_in_one_repair(self):
        with tempfile.TemporaryDirectory() as tmp, closing(store.connect(Path(tmp) / "db")) as conn:
            root = Path(tmp)
            target = root / "draft.typ"
            target.write_text("original")
            worker = root / "mock-codex"
            worker.write_text(f"""#!{sys.executable} -B
import json, sys
from pathlib import Path
sys.stdin.read()
read_only = 'sandbox_mode="read-only"' in sys.argv
if not read_only:
    Path("draft.typ").write_text("#paragraph_tab\\nrepaired")
print(json.dumps(dict(type="turn.completed", usage=dict(input_tokens=10 if read_only else 20))))
Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps(dict(
    status="completed", changed_files=["draft.typ"], summary="private", remaining_issues=[], question=None)))
""")
            worker.chmod(0o700)
            with patch.object(aci, "build_aci_repair_prompt", return_value="private prompt"):
                repair = aci.execute_span_repair_aci(
                    MathRunnerConfig(state_dir=root, codex_bin=str(worker)), run_id="r",
                    step_name="scoped_fix:S01", attempt=1, mode="patch_local", target_file=target,
                    repo_root=root, candidate=dict(executor="codex", model="mock"),
                    scope_info={}, allowed_spans=[(1, 1)], repair_targets=[])
            self.assertTrue(repair.applied)
            self.assertTrue(repair.preflight_stage1_passed)
            self.assertEqual(target.read_text(), "#paragraph_tab\nrepaired")
            store.create_run(conn, run_id="r", repo_root=tmp, target_file=str(target),
                             base_sha256=repair.target_sha256_before, scope_mode="section", context={})
            for state in ("SCOPE_VALIDATED", "MODEL_SELECTED", "GATING", "SCOPED_FIX_LOOP"):
                store.commit_step(conn, "r", next_state=state, reason="test", context={})
            record = store.AttemptRecord("scoped_fix:S01", 1, "ok", 1, 2,
                                         request_metadata=repair.cli_result.request_metadata)
            store.commit_step(conn, "r", next_state="GATING", reason="private", context={},
                              current_sha256=repair.target_sha256_after, attempt_record=record)
            row = conn.execute("SELECT data_json FROM harness_events ORDER BY cursor DESC LIMIT 1").fetchone()
            self.assertNotIn("private", row[0])
            attempt, = json.loads(row[0])["attempts"]
            requests = attempt["requests"]
            self.assertEqual([r["read_only"] for r in requests], [True, False])
            self.assertEqual([r["usage"]["input_tokens"] for r in requests], [10, 20])
            self.assertEqual([r["status"] for r in requests], ["ok", "ok"])

    def test_resume_preserves_original_request_and_new_order_including_cooling_profiles(self):
        with tempfile.TemporaryDirectory() as tmp, closing(store.connect(Path(tmp) / "db")) as conn:
            ctx = {"routing_request": {"cli": "codex", "live_selector": False, "decision_file": None}}
            store.create_run(conn, run_id="r", repo_root=tmp, target_file="doc.typ",
                             base_sha256="a" * 64, scope_mode="section", context=ctx)
            def step(state):
                store.commit_step(conn, "r", next_state=state, reason="test", context=ctx)
            step("SCOPE_VALIDATED")
            step("PAUSED_APPROVAL")
            ctx["routing_request"].update(cli=None, live_selector=True)
            step("SCOPE_VALIDATED")
            ctx.update(candidates=[{"id": "ready"}], deferred_candidates=[{"id": "cooling"}],
                       candidate_order=["cooling", "ready"])
            step("MODEL_SELECTED")
            events = [json.loads(row[0]) for row in conn.execute(
                "SELECT data_json FROM harness_events ORDER BY cursor")]
            self.assertEqual(events[0]["selection_request"]["executor"], "codex")
            self.assertFalse(events[0]["selection_request"]["live_requested"])
            self.assertTrue(events[-1]["selection_request"]["live_requested"])
            self.assertIsNone(events[-1]["selection_request"]["executor"])
            self.assertEqual(events[-1]["candidate_order"], ["cooling", "ready"])
            self.assertIsNone(events[-1]["simulation"])

    def test_compile_evidence_failure_repair_and_candidate_freshness(self):
        old, new = "a" * 64, "b" * 64
        with tempfile.TemporaryDirectory() as tmp, closing(store.connect(Path(tmp) / "db")) as conn:
            ctx = {"authoring_prompt": "do not collect this.", "check_compile": False}
            store.create_run(conn, run_id="case", repo_root=tmp, target_file="private.typ",
                             base_sha256=old, scope_mode="section", context=ctx)
            def advance(state, **kw):
                return store.commit_step(conn, "case", next_state=state, reason="private reason", context=ctx, **kw)
            for state in ("SCOPE_VALIDATED", "MODEL_SELECTED", "AUTHORING", "GATING"):
                advance(state)
            bad = store.AttemptRecord("gate:section", 1, "failed", 10, 20, result_json={
                "failed_stage": "typst-compile", "passed": False, "defect_count": 1,
                "compile_check": {"passed": False, "target_sha256": old, "diagnostic": "private"}})
            advance("SCOPED_FIX_LOOP", attempt_record=bad)
            advance("GATING", current_sha256=new, retry_count=1)
            with self.assertRaises(store.InvalidTransitionError):
                advance("DONE", verified_gate_sha256=old)
            good = store.AttemptRecord("gate:section", 2, "passed", 21, 25, result_json={
                "passed": True, "compile_check": {"passed": True, "target_sha256": new}})
            advance("DONE", attempt_record=good, verified_gate_sha256=new)
            rows = conn.execute("SELECT source,data_json FROM harness_events ORDER BY cursor").fetchall()
            self.assertTrue(all(row[0] == "math" for row in rows))
            events = [json.loads(row[1]) for row in rows]
            self.assertTrue(events[0]["compile_requested"])
            self.assertEqual(len(events), 8)
            self.assertEqual(events[-1]["verified_revision"], new)
            self.assertEqual(events[-1]["candidate_revision"], new)
            gates = [a for e in events for a in e.get("attempts", [])]
            self.assertEqual([g["compiled_sha256"] for g in gates], [old, new])
            self.assertEqual([g["compile_passed"] for g in gates], [False, True])
            self.assertEqual(gates[0]["failed_stage"], "typst-compile")
            self.assertNotIn("private", json.dumps(events))
            self.assertNotIn(ctx["authoring_prompt"], json.dumps(events))

            script = Path(harness_capture.__file__).parents[3] / "runner/bin/harness-data"
            cli = [sys.executable, str(script), "--db", str(Path(tmp) / "db")]
            exported = [json.loads(line) for line in subprocess.check_output(cli + ["export"]).splitlines()]
            self.assertEqual([e["data"] for e in exported], events)
            target = exported[-1]["event_id"]
            result = subprocess.check_output(cli + ["feedback", "--target-event", target,
                    "--key", "book-proof", "--origin", "user", "--verdict", "pass"])
            self.assertTrue(json.loads(result)["inserted"])
            feedback = json.loads(subprocess.check_output(cli + ["export"]).splitlines()[-1])
            self.assertEqual(feedback["source"], "math")
            self.assertEqual(feedback["data"]["candidate_revision"], new)
            self.assertEqual(feedback["data"]["target_event_id"], target)
