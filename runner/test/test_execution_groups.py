"""Interrupt real local process trees without network, a model or a project PR."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from omb_runner import execution_groups as groups, pr_ownership as own


CLI = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path
root, role, mode = sys.argv[1:]
child = subprocess.Popen([sys.executable, "-I", "-c",
    "import time; time.sleep(90)"])
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(root, role).write_text(json.dumps([os.getpid(), child.pid, os.getpgrp()]))
if mode != "early":
    time.sleep(90)
"""

# Like the pre-existing trusted Runner, the fake worker starts independent
# groups with its own Popen calls. It imports no code from the host.
REVIEW = r"""
import os, subprocess, sys
from pathlib import Path
root = Path(sys.argv[1])
mode = sys.argv[2]
roles = ["finder1", "finder2"] if mode == "parallel" else [sys.argv[3]]
workers = []
for role in roles:
    with (root / ("verify_code-reviewer_" + role + "-attempt.log")).open("wb") as out:
        workers.append(subprocess.Popen([sys.executable, "-I", str(root / "model.py"),
                                        str(root), role, mode],
                       start_new_session=True, stdin=subprocess.DEVNULL, stdout=out, stderr=out))
for worker in workers:
    worker.wait()
(root / "completed").write_text("must not complete after stop")
"""

DRIVER = r"""
import os, sys, subprocess
from pathlib import Path
from omb_runner import pr_ownership as own
d = Path(sys.argv[1])
own.root = lambda: d / "registry"
with own.Scope(42,28).claim("previous", run_key="one", session="controller") as owner:
    owner.run_review([str(d / "review.py"), str(d), "stubborn", "finder2"],
                      cwd=d, env=os.environ.copy(), stderr=subprocess.PIPE)
"""


def wait_for(predicate, timeout=12):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = predicate()
        if got:
            return got
        time.sleep(0.04)
    raise AssertionError("timed out waiting for the process checkpoint")


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.tmp / "registry"
        self.enterContext(patch.object(own, "root", return_value=self.root))
        self.enterContext(patch.dict(os.environ, OMB_VM_CAPACITY="0", OMB_RUNNER_REMOTE_WORKER="0"))
        self.scope = own.Scope(42, 28)
        (self.tmp / "review.py").write_text(REVIEW)
        (self.tmp / "model.py").write_text(CLI)

    def claim(self, **kwargs):
        return self.scope.claim("work", run_key="one", session="controller", **kwargs)

    def start(self, owner, mode="live", role="finder2"):
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        result = pool.submit(owner.run_review,
                             [str(self.tmp / "review.py"), str(self.tmp), mode, role],
                             cwd=self.tmp, env=os.environ.copy(), stderr=subprocess.PIPE, timeout=16)
        return result

    def identities(self, *roles):
        def read(role):
            f = self.tmp / role
            wait_for(lambda: f.exists() and f.stat().st_size)
            return json.loads(f.read_text())
        return [read(r) for r in roles]

    def stopped(self, ids):
        wait_for(lambda: self.scope.inspect()["remaining_groups"] == 0)
        for pid, child, pgid in ids:
            wait_for(lambda: gone(pid) and gone(child) and groups.absent(pgid))
        self.assertFalse((self.tmp / "completed").exists())
        s = self.scope.inspect(history=True)
        self.assertEqual(s["state"], "stopped")
        self.assertFalse(s["cleanup_pending"])
        self.assertIsNone(s["pending"])
        self.assertNotIn("sending", [e["event"] for e in s["history"]])
        registered = {e["detail"]["unit"] for e in s["history"] if e["event"] == "group_registered"}
        exited = {e["detail"]["unit"] for e in s["history"] if e["event"] == "group_exited"}
        self.assertTrue(registered)
        self.assertEqual(registered, exited)

    def test_parallel_finders_stop_with_no_collateral_or_late_status(self):
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time;time.sleep(40)"],
                                 start_new_session=True)
        try:
            with self.claim() as owner:
                result = self.start(owner, "parallel")
                ids = self.identities("finder1", "finder2")
                state = self.scope.control("stop", generation=1)
                self.assertEqual(state["state"], "stopping")
                self.assertEqual({e["step"] for e in state["groups"]},
                                 {"review", "review:finder1", "review:finder2"})
                self.assertTrue(state["cleanup_pending"])
                with self.assertRaises(own.OwnershipError):
                    owner.send("status", {}, lambda: None, lambda _: self.fail())
                with self.assertRaises(own.OwnershipError):
                    result.result(12)
            self.stopped(ids)
            self.assertIsNone(other.poll())
            with self.claim(takeover=1) as second:
                self.assertEqual(second.generation, 2)
        finally:
            other.terminate()
            other.wait(5)

    def test_synth_payload_exits_first_while_writer_remains(self):
        with self.claim() as owner:
            result = self.start(owner, "early", "synth")
            ids = self.identities("synth")
            wait_for(lambda: gone(ids[0][0]))
            self.assertFalse(gone(ids[0][1]))
            self.assertIn("review:synth", [g["step"] for g in self.scope.inspect()["groups"]])
            self.scope.control("stop", generation=1)
            with self.assertRaises(own.OwnershipError):
                result.result(12)
        self.stopped(ids)

    def test_dead_driver_term_resistant_group_blocks_handoff_until_empty(self):
        env = dict(os.environ, PYTHONPATH=str(Path(own.__file__).resolve().parents[1]))
        with subprocess.Popen([sys.executable, "-B", "-c", DRIVER, str(self.tmp)],
                              cwd=self.tmp, env=env, stderr=subprocess.PIPE) as driver:
            try:
                ids = self.identities("finder2")
                driver.kill()
                driver.wait(4)
                self.assertEqual(self.scope.control("stop", generation=1)["state"], "stopping")
                with self.assertRaisesRegex(own.OwnershipError, "group exit"):
                    with self.claim(takeover=1):
                        self.fail()
            finally:
                if driver.poll() is None:
                    driver.kill()
        self.stopped(ids)
        with self.claim(takeover=1) as owner:
            self.assertEqual(owner.generation, 2)

    def test_expiry_stops_worker_without_a_control_command(self):
        with patch.object(own, "TTL", 1.5), self.assertRaises(own.OwnershipError), self.claim() as owner:
            work = self.start(owner)
            ids = self.identities("finder2")
            work.result(12)
        self.stopped(ids)

    def test_queued_command_after_stop_never_executes(self):
        marker = self.tmp / "late"
        with self.claim() as owner:
            argv = owner.command([sys.executable, "-I", "-c",
                                  "from pathlib import Path;import sys;Path(sys.argv[1]).touch()",
                                  str(marker)], step="repair")
            self.scope.control("stop", generation=1)
        with self.claim(takeover=1):
            proc = subprocess.run(argv, start_new_session=True, timeout=6)
            self.assertEqual(proc.returncode, 125)
        self.assertFalse(marker.exists())

    def test_direct_command_stdin_status_and_exit_proof(self):
        with self.claim() as owner:
            argv = owner.command([sys.executable, "-I", "-c",
                                  "import sys;print(sys.stdin.read());sys.exit(17)"], step="exec")
            done = subprocess.run(argv, input="ready", text=True, start_new_session=True,
                                  capture_output=True, timeout=8)
            self.assertEqual((done.returncode, done.stdout, done.stderr), (17, "ready\n", ""))
            owner.require_drained()
            self.assertEqual(self.scope.inspect()["remaining_groups"], 0)

    def test_missing_identity_or_recycled_group_is_never_signalled(self):
        with patch.object(os, "killpg", side_effect=PermissionError) as probe:
            self.assertFalse(groups.absent(543210))
            probe.assert_called_once_with(543210, 0)
        with patch.object(os, "killpg") as probe:
            self.assertFalse(groups.absent(543210))
            probe.assert_called_once_with(543210, 0)
            self.assertFalse(groups.absent(0))
            self.assertFalse(groups.absent(-2))
            self.assertFalse(groups.absent(None))
            probe.assert_called_once_with(543210, 0)
