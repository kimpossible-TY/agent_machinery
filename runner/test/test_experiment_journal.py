import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from omb_runner.experiments.cli import main
from omb_runner.experiments.journal import Journal
from omb_runner.experiments.registry import Registry


class StateStore(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.directory = self.home / "private"
        self.db = self.directory / "journal.sqlite3"
        self.reg = Registry.load()
        self.entry = self.reg.resolve("agent_machinery", "finder-ranking")
        self.use_dir = patch("omb_runner.experiments.journal.local_directory", return_value=self.directory)
        self.use_dir.start()
        self.addCleanup(self.use_dir.stop)
        self.log = Journal()

    def invoke(self, *args):
        text = StringIO()
        with redirect_stdout(text):
            self.assertEqual(main(args), 0)
        return json.loads(text.getvalue())

    def test_round_trip_triage_and_history_without_caller_supplied_identity(self):
        self.assertIsNone(self.invoke("status", "--id", "finder-ranking", "--history")["local"])
        self.assertEqual(self.invoke("list", "--local")["count"], 51)
        self.assertFalse(self.directory.exists())
        first = self.invoke("reconcile")
        self.assertEqual(first["count"], 42)
        self.assertEqual(first["changed"], 42)
        self.assertEqual(self.invoke("reconcile", "--project", "task-planner")["changed"], 1)
        self.assertEqual(self.invoke("reconcile", "--project", "lagrangian")["changed"], 8)
        self.assertEqual(self.invoke("reconcile")["changed"], 0)
        status = self.invoke("status", "--id", "finder-ranking")
        state = status["local"]
        self.assertEqual(state["sequence"], 1)
        args = [
            "record",
            "--id",
            "finder-ranking",
            "--revision",
            "1",
            "--expected-sequence",
            "1",
            "--expected-evidence",
            state["observation"]["fingerprint"],
            "--action",
            "take",
            "--rationale",
            "triage",
        ]
        updated = self.invoke(*args)
        self.assertTrue(updated["local"]["local_owner"])
        self.assertFalse(updated["execution_authorized"])
        before = self.db.stat().st_mtime_ns
        persisted = Journal().inspect(self.entry, history=True)
        self.assertEqual([r["action"] for r in persisted["history"]], ["reconcile", "take"])
        self.assertEqual(persisted["local"], updated["local"])
        self.assertEqual(self.db.stat().st_mtime_ns, before)
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.directory.iterdir()), [self.db])

    def test_concurrent_initialization_and_process_compare_and_swap(self):
        def run(_):
            return Journal().reconcile([self.entry], self.reg.policy)[1]

        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(run, range(5))), 1)
        state = self.log.inspect(self.entry)["local"]
        # Use two fresh interpreters. No inherited connection or in-process lock.
        program = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from omb_runner.experiments import journal
from omb_runner.experiments.registry import Registry
journal.local_directory = lambda: Path(sys.argv[2])
reg = Registry.load()
try:
    journal.Journal().record(reg.resolve('agent_machinery','finder-ranking'), reg.policy,
                             expected_sequence=1, expected_evidence=sys.argv[3], action='take', rationale='triage')
except ValueError as error:
    if str(error) != 'stale sequence or evidence':
        raise
    sys.exit(3)
"""
        src = str(Path(__file__).resolve().parents[1] / "src")
        cmd = [
            sys.executable,
            "-I",
            "-B",
            "-c",
            program,
            src,
            str(self.directory),
            state["observation"]["fingerprint"],
        ]
        procs = [subprocess.Popen(cmd, cwd=self.home) for _ in range(2)]
        self.assertEqual(sorted(p.wait(timeout=15) for p in procs), [0, 3])
        self.assertEqual(len(self.log.inspect(self.entry, history=True)["history"]), 2)

    def test_no_raw_content_in_journal(self):
        report = json.loads((Path(__file__).parent / "fixtures/experiments/finder.json").read_text())
        report["unrelated"] = "untrusted-sensitive-field"
        self.log.reconcile([self.entry], self.reg.policy, report=report)
        self.assertNotIn(b"untrusted-sensitive-field", self.db.read_bytes())

    def test_bulk_refresh_keeps_old_revisions_available_for_history_only(self):
        from omb_runner.experiments.registry import validate_policy
        self.log.reconcile([self.entry], self.reg.policy)
        saved = self.log.inspect(self.entry, history=True)
        control = dict(self.reg.policy["review_control_only"], processing_p95_target_ms=950)
        new_policy = validate_policy(dict(self.reg.policy, review_control_only=control))
        current = dict(self.entry, revision=2)
        entries = {(e["project"], e["id"], e["revision"]): e for e in (current, self.entry)}
        with patch.object(Registry, "load", return_value=Registry(entries, new_policy)):
            result = self.invoke("reconcile", "--project", "agent_machinery")
            self.assertEqual((result["count"], result["changed"]), (1, 1))
            self.assertEqual(result["local"]["revision"], 2)
            self.assertEqual(self.invoke("reconcile")["changed"], 0)
            old = self.invoke("status", "--id", "finder-ranking", "--revision", "1", "--history")
            self.assertEqual({key: old[key] for key in saved}, saved)

    def test_bucket_rollback_on_definition_drift(self):
        self.log.reconcile([self.entry], self.reg.policy)
        unseen = self.reg.resolve("agent_machinery", "review-control")
        with self.assertRaises(ValueError):
            self.log.reconcile([unseen, {**self.entry, "title": "changed"}], self.reg.policy)
        self.assertIsNone(self.log.inspect(unseen)["local"])
        with self.assertRaises(ValueError):
            self.log.reconcile([self.entry], self.reg.policy, report={"status": "ok"})
        self.assertEqual(self.log.inspect(self.entry)["local"]["sequence"], 1)

    def test_reject_non_private_linked_and_other_databases(self):
        other = self.home / "other"
        other.mkdir(mode=0o700)
        self.directory.symlink_to(other, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.log.reconcile([self.entry], self.reg.policy)
        self.directory.unlink()
        self.directory.mkdir(mode=0o700)
        self.directory.chmod(0o755)
        with self.assertRaises(ValueError):
            self.log.inspect(self.entry)
        self.directory.chmod(0o700)
        target = other / "db"
        target.touch(mode=0o600)
        self.db.symlink_to(target)
        with self.assertRaises(ValueError):
            self.log.reconcile([self.entry], self.reg.policy)
        self.db.unlink()
        os.link(target, self.db)
        with self.assertRaises(ValueError):
            self.log.inspect(self.entry)
        target.unlink()
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("CREATE TABLE unrelated(n)")
            conn.commit()
        finally:
            conn.close()
        before = self.db.read_bytes()
        with self.assertRaises(ValueError):
            self.log.reconcile([self.entry], self.reg.policy)
        self.assertEqual(before, self.db.read_bytes())
