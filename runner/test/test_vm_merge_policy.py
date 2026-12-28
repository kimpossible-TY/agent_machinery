import fcntl
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
VM = runpy.run_path(str(ROOT / "bin/omb-vm-merge-gate"))
GATE = VM["publisher"](ROOT.parent)


class VMMergeTests(unittest.TestCase):
    def setUp(self):
        self.c = GATE.Candidate("a"*40, "b"*40, "c"*40)
        self.req = VM["request_for"](1, self.c, "d"*64)
        self.preview = {
            "merge_candidate": {"candidate_sha": self.c.merge, "base_sha": self.c.base,
                                "policy_sha256": self.req["policy"], "merge_findings_version": 1},
            "verification_plan": {"stage": "merge", "verification_specs": [
                {"role": "code-reviewer", "strategy": "code-review-deep"}]},
        }
        self.proof = dict(checked_sha=self.c.merge, verdict="pass", evidence=["file"],
                          merge_findings_version=1, unverified_items=[])
        self.result = dict(json.loads(json.dumps(self.preview)), current_sha=self.c.merge,
                           state="DONE", gate_summary={"passed": True}, run_id="merge-1",
                           verification_results={"code-reviewer": self.proof})
        self.packet = dict(request=dict(self.req), result=self.result, exit_code=0)

    def accept(self):
        return VM["accept"](GATE, self.req, self.c, self.preview, self.packet)

    def test_binds_trusted_local_plan_and_environment(self):
        self.assertEqual(self.accept(), ("success", "merge-1"))
        for section, key, value in [
            (self.packet["request"], "machine", "arm64"),
            (self.packet["request"], "head", "e"*40),
            (self.result["merge_candidate"], "policy_sha256", "0"*64),
            (self.result["verification_plan"], "verification_specs", []),
            (self.result, "current_sha", self.c.head),
            (self.proof, "checked_sha", self.c.head),
            (self.proof, "unverified_items", ["x"]),
            (self.proof, "synthesizer_skipped", True),
            (self.proof, "merge_findings_version", 0),
            (self.proof, "evidence", []),
            (self.proof, "verdict", "fail"),
        ]:
            with self.subTest(key=key), patch.dict(section, {key: value}), self.assertRaises(ValueError):
                self.accept()
        for key, value in [("exit_code", 10), ("exit_code", 1)]:
            with patch.dict(self.packet, {key: value}), self.assertRaises(GATE.GateError):
                self.accept()

    def test_overlapping_dispatch_cannot_start_same_candidate(self):
        with tempfile.TemporaryDirectory() as d, patch("platform.system", return_value="Linux"), \
             patch("platform.machine", return_value="x86_64"):
            root = Path(d)
            with (root / (self.c.merge + ".lock")).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    VM["once"](root, self.req)

    def test_ssh_failure_does_not_run_locally(self):
        with patch("subprocess.run", side_effect=TimeoutError) as run:
            with self.assertRaises(TimeoutError):
                VM["dispatch"]("trusted", None, self.req)
            self.assertEqual(run.call_count, 1)
            self.assertIn("-oStrictHostKeyChecking=yes", run.call_args.args[0])
            with self.assertRaises(ValueError):
                VM["dispatch"]("-oBad", None, self.req)

    def test_unknown_publish_result_and_moved_head_stop(self):
        gate = Mock()
        gate.resolve_candidate.return_value = self.c
        gate.publish.side_effect = TimeoutError
        with tempfile.TemporaryDirectory() as d:
            args = (gate, Path(d), 1, self.c, "success", "run")
            with self.assertRaises(TimeoutError):
                VM["publish_once"](*args)
            with self.assertRaises(FileExistsError):
                VM["publish_once"](*args)
            gate.resolve_candidate.return_value = None
            with self.assertRaises(ValueError):
                VM["publish_once"](*args)
            gate.publish.assert_called_once()
