"""Local-only tests. SSH is replaced by a disposable Python process."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from omb_runner import pr_ownership as own

ENTRY = Path(__file__).resolve().parents[1] / "bin/omb-vm-merge-gate"
VM = runpy.run_path(str(ENTRY))
SCRIPT = r"""
import json, os, runpy, subprocess, sys, time
from pathlib import Path
vm = runpy.run_path(sys.argv[1])
root = Path(sys.argv[2])
mode = sys.argv[3]
msg = json.loads(sys.stdin.buffer.readline())
identity = msg['identity']
if mode in ('lost', 'wrong', 'ok'):
    print(json.dumps(identity), flush=True)
    assert os.read(0, 1) == b'+'
    if mode == 'lost':
        sys.exit(9)
    if mode == 'wrong':
        identity['host'] = 'somebody-else'
    answer = {'proof': {'identity': identity, 'drained': True}, 'packet': {'done': True}}
else:
    def fake(root, request):
        if mode == 'complete':
            return {'done': True}
        sub = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(45)'],
                               start_new_session=True)
        (root/'child').write_text(str(sub.pid))
        time.sleep(45)
    vm['supervised'].__globals__['once'] = fake
    answer = vm['supervised'](root, msg, 0, lambda x: print(json.dumps(x), flush=True))
print(json.dumps(answer))
"""


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(own, "root", return_value=self.root/"registry"))
        self.enterContext(patch.dict(os.environ, OMB_VM_CAPACITY="0", OMB_RUNNER_REMOTE_WORKER="0"))
        self.scope = own.Scope(42, 28)

    def claim(self, **options):
        return self.scope.claim("job", run_key="db/run", session="driver", **options)

    def dispatch(self, owner, mode):
        argv = [sys.executable, "-I", "-B", "-c", SCRIPT, str(ENTRY), str(self.root), mode]
        with patch.dict(VM["owned_dispatch"].__globals__, ssh_command=lambda *_: argv):
            return VM["owned_dispatch"](owner, "pinned", None, {"pr": 28, "merge": "d"*40})

    def test_successful_round_trip_releases_before_status(self):
        with self.claim() as owner:
            self.assertEqual(self.dispatch(owner, "ok"), {"done": True})
            self.assertEqual(self.scope.inspect()["remaining_groups"], 0)
            owner.require_drained()

    def test_lost_response_requires_matching_exit_receipt_before_handoff(self):
        with self.assertRaises(ValueError), self.claim() as owner:
            self.dispatch(owner, "lost")
        view = self.scope.inspect()
        self.assertEqual(view["state"], "stopping")
        self.assertTrue(view["cleanup_pending"])
        with self.assertRaises(own.OwnershipError):
            with self.claim(takeover=1):
                self.fail("handoff before VM exit")
        identity = {k: view["groups"][0][k] for k in ("scope", "generation", "host", "job", "unit")}
        for wrong in (dict(identity, generation=0), dict(identity, generation=True),
                      dict(identity, host="other"), dict(identity, unit="other")):
            with self.assertRaises(own.OwnershipError):
                self.scope.finish_remote(identity, dict(identity=wrong, drained=True))
        with self.assertRaises(own.OwnershipError):
            self.scope.finish_remote(identity, dict(identity=identity, drained=False))
        proof = dict(identity=identity, drained=True)
        self.assertEqual(self.scope.finish_remote(identity, proof)["state"], "stopped")
        with self.claim(takeover=1):
            with self.assertRaises(own.OwnershipError):
                self.scope.finish_remote(identity, proof)

    def test_stop_between_registration_and_start_never_writes_go(self):
        with self.claim() as owner:
            port = io.BytesIO()
            identity = dict(scope=self.scope.key, generation=1, unit="a"*32, host="test", job="b"*64)
            with self.assertRaises(own.OwnershipError):
                owner.register_remote(dict(identity, generation=True))
            owner.register_remote(identity)
            with self.assertRaises(own.OwnershipError):
                owner.start_remote(dict(identity, host="other"), port)
            self.scope.control("stop", generation=1)
            with self.assertRaises(own.OwnershipError):
                owner.start_remote(identity, port)
            self.assertEqual(port.getvalue(), b"")
            self.assertEqual(self.scope.inspect()["remaining_groups"], 1)
            self.scope.finish_remote(identity, dict(identity=identity, drained=True))
        self.assertEqual(self.scope.inspect()["state"], "stopped")

    def test_reconnect_checks_exact_worker_and_never_restarts_or_posts(self):
        with self.assertRaises(ValueError), self.claim() as owner:
            self.dispatch(owner, "lost")
        view = self.scope.inspect()
        identity = {k: view["groups"][0][k] for k in ("scope", "generation", "host", "job", "unit")}
        args = SimpleNamespace(pr=28, takeover=1, host="pinned", ssh_config="known",
                               reconcile_review=identity["unit"])
        gate = SimpleNamespace(REPOSITORY="demo", github=self.fail,
                               pr_publication=SimpleNamespace(scope_for=lambda *_: self.scope))
        calls = []

        def observe(host, config, payload):
            self.assertEqual(payload, {"identity": identity, "observe": True})
            calls.append((host, config))
            return {"identity": identity, "drained": True}

        query = VM["reconcile_remote"]
        with patch.dict(query.__globals__, dispatch=observe):
            for key, wrong in (("takeover", 2), ("host", "other"), ("reconcile_review", "0"*32)):
                with patch.object(args, key, wrong), self.assertRaises(ValueError):
                    query(gate, args)
            self.assertFalse(calls)
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(query(gate, args), 0)
            self.assertEqual(json.loads(out.getvalue()), dict(state="stopped", published=False, drained=True))
            with self.assertRaises(ValueError):
                query(gate, args)
            self.assertEqual(calls, [("pinned", "known")])
        self.assertEqual(self.scope.inspect()["remaining_groups"], 0)

    def test_wrong_host_cannot_release_coordinator(self):
        with self.assertRaises(own.OwnershipError), self.claim() as owner:
            self.dispatch(owner, "wrong")
        self.assertTrue(self.scope.inspect()["cleanup_pending"])

    @unittest.skipUnless(sys.platform == "linux", "Linux VM process supervision")
    def test_linux_exit_confirmed_even_after_transport_has_closed(self):
        with self.claim() as owner:
            self.assertEqual(self.dispatch(owner, "complete"), {"done": True})
            events = self.scope.inspect(history=True)["history"]
            identity = next(e["detail"] for e in events if e["event"] == "remote_registered")
            reply = VM["supervised"](self.root, dict(identity=identity, observe=True), -1, self.fail)
            self.assertEqual(reply, {"identity": identity, "drained": True})
            with self.assertRaises(ValueError):
                VM["supervised"](self.root, dict(identity=dict(identity, job="wrong"), observe=True), -1, self.fail)

    @unittest.skipUnless(sys.platform == "linux", "Linux VM process supervision")
    def test_linux_cancel_reaps_separate_sessions_before_release(self):
        with self.claim() as owner, ThreadPoolExecutor(1) as pool:
            work = pool.submit(self.dispatch, owner, "hang")
            limit = time.monotonic() + 8
            marker = self.root/"child"
            while not marker.exists() and not work.done() and time.monotonic() < limit:
                time.sleep(0.05)
            self.scope.control("stop", generation=1)
            with self.assertRaises(own.OwnershipError):
                work.result(10)
            pid = int(marker.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.assertEqual(self.scope.inspect()["remaining_groups"], 0)
