"""Exercise the common backfill CLI against a standalone, older Math store."""
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from math_runner import store

CLI = Path(store.__file__).parents[3] / "runner/bin/harness-data"
A, B = "a" * 64, "b" * 64


class MathHistoryTests(unittest.TestCase):
    def test_historical_file_proof_must_bind_gate_and_final_bytes(self):
        with tempfile.TemporaryDirectory() as tmp, closing(store.connect(Path(tmp) / "db")) as conn:
            root = Path(tmp)
            ctx = {"dry_run": False, "authoring_prompt": "private text", "scope_args": {"section": True},
                   "routing_request": {"profile_id": "start", "live_selector": False}}
            store.create_run(conn, run_id="run", repo_root=tmp, target_file="private.typ",
                             base_sha256=A, scope_mode="section", context=ctx, authorized=True, now=100)
            for state in ("SCOPE_VALIDATED", "MODEL_SELECTED", "AUTHORING", "GATING"):
                store.commit_step(conn, "run", next_state=state, reason="private reason", now=101, context=ctx)
            gate = store.AttemptRecord("gate:document", 1, "passed", 101, 102, evidence_sha256=B,
                                       exit_code=0, result_json=dict(passed=True, output_pdfs=["private text"]))
            store.commit_step(conn, "run", next_state="DONE", reason="private reason", now=102, context=ctx,
                              current_sha256=B, verified_gate_sha256=B, attempt_record=gate)
            conn.execute("DROP TABLE harness_events")
            conn.execute("DROP TABLE harness_stream")

            def snapshot():
                cmd = [sys.executable, "-B", str(CLI), "--db", str(root/"db"), "backfill",
                       "--output", str(root/"history"), "--with-usage"]
                result = json.loads(subprocess.check_output(cmd))
                text = (Path(result["directory"]) / "runs.jsonl").read_text()
                self.assertNotIn("private", text)
                self.assertNotIn(tmp, text)
                return json.loads(text)

            before = list(conn.iterdump())
            row = snapshot()
            self.assertEqual(before, list(conn.iterdump()))
            self.assertEqual(row["source"], "math")
            self.assertEqual(row["last_context"]["mode"], "authoring")
            self.assertEqual(row["last_context"]["requested_profile"], "start")
            self.assertEqual(row["quality"]["gate_evidence"], "matched_file")
            self.assertTrue(row["quality"]["gate_baseline"])
            self.assertIsNone(row["attempts"][-1]["attempt"]["compile_passed"])
            self.assertEqual(row["attempts"][-1]["gate"]["candidate_revision"], B)
            conn.execute("UPDATE runs SET verified_gate_sha256=?", (A,))
            changed = snapshot()
            self.assertEqual(row["record_id"], changed["record_id"])
            self.assertEqual(changed["quality"]["cohort"], "conflict")
            self.assertFalse(changed["quality"]["gate_baseline"])
            conn.execute("UPDATE runs SET verified_gate_sha256=?", (B,))
            conn.execute("UPDATE step_attempts SET evidence_sha256=?", (A,))
            self.assertEqual(snapshot()["quality"]["gate_evidence"], "unproven")

    def test_empty_legacy_math_database_audits_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp, closing(store.connect(Path(tmp) / "db")) as conn:
            conn.execute("DROP TABLE harness_events")
            conn.execute("DROP TABLE harness_stream")
            cmd = [sys.executable, "-B", str(CLI), "--db", str(Path(tmp)/"db"), "backfill"]
            report = json.loads(subprocess.check_output(cmd))
            self.assertEqual(report["totals"]["runs"], 0)
            self.assertEqual(report["model_attempts"]["full_cost"], 0)
            self.assertEqual(report["files"]["runs.jsonl"]["rows"], 0)
            self.assertIsNone(report["live_stream_id"])
            self.assertIsNone(report["time_bounds"]["updated_at"]["last"])
            self.assertFalse(conn.execute("SELECT * FROM sqlite_master WHERE name='harness_events'").fetchall())
