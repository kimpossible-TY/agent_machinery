from contextlib import redirect_stdout
import importlib.machinery
import importlib.util
import io
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

LOADER = importlib.machinery.SourceFileLoader("lg_gate", str(Path(__file__).resolve().parents[1] / "bin/omb-lagrangian-gui-gate"))
gate = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(gate)


class GateTest(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.config = SimpleNamespace(state_dir=self.repo / ".git/state",
                                      db_path=self.repo / "test.db")
        sqlite3.connect(self.config.db_path).close()
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.test")
        self.commit("reader/button.js", "old")
        self.base = self.commit(".omb-runner-merge.json", """{"verification_policy":{
            "version":1,"merge_review_profile":"reviewer","stages":{"pr":{},"slice":{},
            "merge":{"test_commands":["exit 1"],"rules":[{"name":"reader","when_paths":["reader/**"],
            "verifiers":[{"strategy":"gui-external","role":"dogfood-eater","acceptance_plan_path":"plan.json"}]}]}}}}""")
        self.git("switch", "-qc", "pr")
        local = patch.object(gate, "LOCAL", self.repo)
        local.start()
        self.addCleanup(local.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True).strip()

    def commit(self, name, content):
        p = self.repo / name
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_text(content)
        self.git("add", "--", name)
        self.git("commit", "-qm", name)
        return self.git("rev-parse", "HEAD")

    def merge(self):
        head = self.git("rev-parse", "HEAD")
        merge = self.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-p", head, "-m", "fixture")
        return self.base, head, merge

    def test_no_gui(self):
        self.commit("README", "docs")
        self.assertEqual(gate.evaluate(self.config, *self.merge())[0], "success")

    def test_runner_evidence_still_requires_the_local_read_only_database(self):
        self.commit("reader/button.js", "new")
        self.config.db_path = Path(gate.os.path.relpath(self.config.db_path))
        plan = {"verification_specs": [{"strategy": "gui-background", "role": "reader",
                                         "runner_gui_profile": "background"}]}

        def verify(db, *args, **kwargs):
            self.assertTrue(db.in_transaction)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("CREATE TABLE attempted_write (id INTEGER)")
            return {"reason": "missing_gui_evidence"}

        with (patch.object(gate.verification_policy, "build_plan", return_value=plan),
              patch.object(gate.merge_gui, "_verify", side_effect=verify) as check,
              patch.dict(gate.os.environ, OMB_RUNNER_REMOTE_MIRROR_DIR=str(self.repo))):
            values = self.merge()
            self.assertEqual(gate.evaluate(self.config, *values)[0], "pending")
            check.assert_called_once()
            self.config.db_path = self.repo / "missing.sqlite3"
            with self.assertRaises(sqlite3.OperationalError):
                gate.evaluate(self.config, *values)
            self.assertFalse(self.config.db_path.exists())

    def test_design_only_policy_requires_independent_evidence(self):
        self.commit("reader/button.js", "new")
        plan = {"verification_specs": [{"strategy": "gui-design", "role": "designer",
                                         "acceptance_plan_path": "plan.json"}]}
        with (patch.object(gate.verification_policy, "build_plan", return_value=plan),
              patch.object(gate.merge_gui, "_verify", return_value={"reason": "missing_gui_design_review"}) as check):
            values = self.merge()
            self.assertEqual(gate.evaluate(self.config, *values)[0], "pending")
            self.assertEqual(check.call_args.args[3]["candidate_sha"], values[2])
            self.assertEqual(check.call_args.args[5]["strategy"], "gui-design")

    def test_candidate_cannot_remove_policy_or_rename_away_a_gui_change(self):
        self.git("mv", "reader/button.js", "button.js")
        self.commit(".omb-runner-merge.json", "{}")
        values = self.merge()
        self.assertEqual(gate.evaluate(self.config, *values)[0], "pending")
        proof = dict(verdict="pass", checked_sha=values[2], sha256="a"*64, evidence=["record"])
        for row, expected in [(None,"pending"), (dict(proof, checked_sha=values[1]),"pending"),
                              (dict(proof, verdict="skipped"),"pending"), (proof,"success")]:
            with patch.object(gate.merge_gui, "check", return_value={"dogfood-eater":row}):
                self.assertEqual(gate.evaluate(self.config, *values)[0], expected)

    def test_head_and_merge_are_both_required(self):
        self.commit("README", "docs")
        values = self.merge()
        with patch.object(gate, "current", return_value=values), patch.object(gate, "api", return_value={
                "object": {"sha": self.base}}), patch.object(gate, "publish") as publish:
            gate.process(self.config, 68, True)
            self.assertEqual([c.args[1:3] for c in publish.call_args_list],
                             [(values[2], "success"), (values[1], "success")])

    def test_candidate_race(self):
        self.commit("README", "docs")
        values = self.merge()
        with patch.object(gate, "current", side_effect=[values, (values[0], "a"*40, "b"*40)]), patch.object(gate, "publish") as publish:
            with self.assertRaisesRegex(ValueError, "moved"):
                gate.process(self.config, 68, True)
            publish.assert_not_called()

    def test_idempotent_and_revocable(self):
        row = dict(context=gate.CONTEXT, creator={"login":"kimpossible-TY"}, state="success", description="ok")
        with patch.object(gate, "api", return_value=[row]) as api:
            gate.publish(68, "a"*40, "success", "ok")
            self.assertEqual(api.call_count, 1)
        with redirect_stdout(io.StringIO()) as output, patch.object(
            gate, "api", side_effect=[[dict(row,state="pending"),row],row],
        ) as api:
            gate.publish(68, "a"*40, "success", "ok")
            self.assertEqual(api.call_count, 2)
            self.assertIn("Publishing PR 68", output.getvalue())
