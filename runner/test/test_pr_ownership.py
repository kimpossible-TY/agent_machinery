"""Cross-process PR ownership, interruption and publication recovery (no network)."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from omb_runner import pr_ownership as own


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "shared"
        self.enterContext(patch.object(own, "root", return_value=self.root))
        self.enterContext(patch.dict(os.environ, OMB_VM_CAPACITY="0", OMB_RUNNER_REMOTE_WORKER="0"))
        self.scope = own.Scope(42, 28)

    def claim(self, run="first", **kwargs):
        return self.scope.claim(run, run_key=f"/db-{run}/runs", detached=True, **kwargs)

    def test_confirmed_push_after_lost_result_is_bound_to_the_run(self):
        detail = dict(after="a"*40, prepush_sha256="b"*64)
        with self.assertRaises(TimeoutError):
            with self.claim() as owner:
                owner.send("push", detail, lambda: None, lambda _: self._lost())
        op = self.scope.inspect()["pending"]
        with self.assertRaises(own.OwnershipError):
            self.scope.reconcile(1, op["id"], lambda _: {"head": "c"*40})
        self.scope.reconcile(1, op["id"], lambda _: {"head": detail["after"]})
        with self.claim(takeover=1) as owner:
            self.assertEqual(owner.confirmed_push(detail["prepush_sha256"]), op)
            self.assertIsNone(owner.confirmed_push("d"*64))
        with self.claim("other") as owner:
            self.assertIsNone(owner.confirmed_push(detail["prepush_sha256"]))

    @staticmethod
    def _lost():
        raise TimeoutError()

    def test_driver_exclusive_across_state_dirs_and_processes(self):
        with self.claim():
            with self.assertRaises(own.OwnershipError):
                with self.claim("second"):
                    self.fail()
            with own.Scope(42, 52).claim("other", run_key="b", detached=True):
                pass
            result = self.other_process("""
try:
    with scope.claim("second", run_key="other-db", detached=True):
        raise RuntimeError("started a duplicate")
except own.OwnershipError as exc:
    print(exc)
""")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("active PR driver", result.stdout)
        self.assertEqual(self.scope.inspect()["state"], "released")

    def other_process(self, body):
        script = """
import os, sys
from pathlib import Path
from omb_runner import pr_ownership as own
own.root = lambda: Path(sys.argv[1])
scope = own.Scope(42, 28)
"""
        return subprocess.run([sys.executable, "-B", "-c", script + body, str(self.root)],
                              capture_output=True, text=True, timeout=15,
                              env={**os.environ, "PYTHONPATH": str(Path(own.__file__).resolve().parents[1]),
                                   "OMB_RUNNER_STATE_DIR": str(self.root / "alternate")})

    def test_crash_after_intent_prevents_takeover_and_replay(self):
        res = self.other_process("""
with scope.claim("broken", run_key="a", detached=True) as driver:
    driver.send("push", {"sha":"expected"}, lambda: None, lambda _: os._exit(7))
""")
        self.assertEqual(res.returncode, 7, res.stderr)
        state = self.scope.inspect()
        self.assertEqual(state["pending"]["detail"], {"sha": "expected"})
        self.scope.control("stop", generation=1)
        with self.assertRaises(own.OwnershipError):
            with self.claim("second", takeover=1):
                self.fail()
        for op, receipt in [("stale", True), (state["pending"]["id"], False)]:
            with self.assertRaises(own.OwnershipError):
                self.scope.reconcile(1, op, lambda _: receipt)
        self.scope.reconcile(1, state["pending"]["id"], lambda _: {"matched": True})
        with self.claim("second", takeover=1) as owner:
            self.assertEqual(owner.generation, 2)
        self.assertIsNone(self.scope.inspect()["pending"])

    def test_late_owner_and_late_controller_cannot_change_new_generation(self):
        writes = []
        with self.claim() as first:
            self.scope.control("stop", generation=1)
            with self.assertRaises(own.OwnershipError):
                first.send("push", {}, lambda: None, writes.append)
            with self.assertRaises(own.OwnershipError):
                with self.claim("new", takeover=1):
                    self.fail()
        with self.assertRaises(own.OwnershipError):
            with self.claim("new"):
                self.fail()
        with self.claim("new", takeover=1) as second:
            for action in ["success", "failure", "push", "merge"]:
                with self.assertRaises(own.OwnershipError):
                    first.send(action, {}, lambda: None, writes.append)
            with self.assertRaises(own.OwnershipError):
                self.scope.control("stop", generation=1)
            second.send("publish", {}, lambda: None, writes.append)
        self.assertEqual(len(writes), 1)

    def test_stop_during_validation_never_transmits(self):
        with self.claim() as owner:
            with self.assertRaises(own.OwnershipError):
                owner.send("merge", {}, lambda: self.scope.control("stop", generation=1),
                           lambda _: self.fail("sent after stop"))
        self.assertIsNone(self.scope.inspect()["pending"])

    def test_stop_after_send_records_outcome_and_prevents_second_status(self):
        with self.claim() as owner:
            def stop(_):
                self.scope.control("stop", generation=1)
                self.assertTrue(self.scope.inspect()["pending"])
                return "ok"
            self.assertEqual(owner.send("status", {"sha": "merge"}, lambda: None, stop), "ok")
            with self.assertRaises(own.OwnershipError):
                owner.send("status", {"sha": "head"}, lambda: None, lambda _: self.fail())
        view = self.scope.inspect(history=True)
        self.assertIsNone(view["pending"])
        self.assertEqual(view["state"], "stopped")
        self.assertEqual([r["event"] for r in view["history"]], ["claim", "sending", "stop", "confirmed"])

    def test_attached_waits_for_matching_one_shot_confirmation(self):
        calls = []
        with self.scope.claim("a", run_key="db", session="chat") as owner, ThreadPoolExecutor(1) as pool:
            wait = pool.submit(owner.send, "push", {"sha": "pinned"}, lambda: None, calls.append)
            try:
                for _ in range(100):
                    view = self.scope.inspect()
                    if view["request"]:
                        break
                    time.sleep(.02)
                request = view["request"]
                self.assertFalse(wait.done())
                self.assertEqual(calls, [])
                for session, req in (("chat", "other"), ("other", request["id"])):
                    with self.assertRaises(own.OwnershipError):
                        self.scope.control("ack", generation=1, session=session, request_id=req)
                self.scope.control("ack", generation=1, session="chat", request_id=request["id"])
                wait.result(timeout=5)
                with self.assertRaises(own.OwnershipError):
                    self.scope.control("ack", generation=1, session="chat", request_id=request["id"])
                self.assertEqual(calls, [request["id"]])
            finally:
                self.scope.control("stop", generation=1)

    def test_only_controller_can_keep_long_review_alive_and_expiry_never_revives(self):
        with patch.object(own.time, "time", return_value=1000) as clock:
            with self.scope.claim("run", run_key="state", session="thread") as owner:
                for seconds in range(0, 3601, 60):
                    clock.return_value = 1000 + seconds
                    self.scope.control("pulse", generation=1, session="thread")
                    owner.check()
                for session in ("unrelated", None):
                    with self.assertRaises(own.OwnershipError):
                        self.scope.control("pulse", generation=1, session=session)
                clock.return_value += own.TTL
                with self.assertRaises(own.OwnershipError):
                    owner.check()
                with self.assertRaises(own.OwnershipError):
                    self.scope.control("pulse", generation=1, session="thread")
            self.assertEqual(self.scope.inspect()["state"], "stopped")

    def test_pause_is_bound_to_same_db_and_run(self):
        with self.claim() as owner:
            owner.paused = True
        with self.assertRaises(own.OwnershipError):
            with self.claim("different", resume=1):
                self.fail()
        with self.claim(resume=1) as owner:
            self.assertEqual(owner.generation, 2)
        with self.assertRaises(own.OwnershipError):
            with self.claim(resume=1):
                self.fail()

    def test_unsafe_scope_or_worker_host_cannot_claim(self):
        for n in (True, -1, "42", 0):
            with self.assertRaises(own.OwnershipError):
                own.Scope(n, 28).inspect()
        for flag in ("OMB_VM_CAPACITY", "OMB_RUNNER_REMOTE_WORKER"):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "1"}), self.assertRaises(own.OwnershipError):
                with self.claim():
                    self.fail()
        with self.assertRaises(own.OwnershipError):
            own.current()

    def test_stale_controller_cannot_approve_repair(self):
        with self.scope.claim("first", run_key="DB", session="old") as owner:
            self.scope.control("stop", generation=1)
            with self.assertRaises(own.OwnershipError):
                owner.admit("repair", {"retry": 1})
