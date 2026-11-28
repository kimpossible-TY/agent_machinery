"""Offline black-box tests. No SDK, registration, listener, runner or model."""
import hashlib
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
ACTUAL_ARGS = {"task_id": "human-synthetic-only", "run_id": "01"}
MOCK_ARGS = {"task_id": "human-synthetic-only", "run_id": "mock-01"}


class Client:
    def __init__(self, script=ROOT / "server.py", *, generated_mock=False, approved_only=False, staged_root=None):
        command = [sys.executable, "-B", str(script)]
        if generated_mock:
            command.append("--offline-generated-mock")
        if approved_only:
            command.append("--approved-snapshot-only")
        if staged_root is not None:
            command.extend(["--staged-test", str(staged_root)])
        self.process = subprocess.Popen(command,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, cwd=ROOT)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.buffer = b""
        self.sequence = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.selector.close()
        self.process.stdin.close()
        try:
            code = self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            raise AssertionError("Server did not exit after stdin EOF")
        finally:
            trailing = self.process.stdout.read()
            errors = self.process.stderr.read()
            self.process.stdout.close()
            self.process.stderr.close()
        if exc[0] is None:
            assert code == 0, code
            assert not errors, errors
            assert not trailing and not self.buffer, "Unexpected extra response"

    def send(self, raw):
        self.process.stdin.write(raw)
        self.process.stdin.flush()

    def receive(self):
        deadline = time.monotonic() + 3
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise AssertionError("Server response timed out")
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise AssertionError("Unexpected stdout EOF")
            self.buffer += chunk
            if len(self.buffer) > 65536:
                raise AssertionError("Unbounded server response")
        line, self.buffer = self.buffer.split(b"\n", 1)
        value = json.loads(line.decode("utf-8"))
        assert value["jsonrpc"] == "2.0"
        assert ("result" in value) != ("error" in value)
        return value

    def call(self, method, params=None):
        self.sequence += 1
        message = {"jsonrpc": "2.0", "id": self.sequence, "method": method}
        if params is not None:
            message["params"] = params
        self.send((json.dumps(message) + "\n").encode())
        response = self.receive()
        assert response["id"] == self.sequence
        return response

    def initialize(self):
        response = self.call("initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "offline-stdio-client", "version": "1"},
        })
        assert response["result"]["protocolVersion"] == "2025-11-25"
        assert response["result"]["capabilities"] == {"tools": {"listChanged": False}}
        # Waited for the initialize response before sending initialized.
        self.send(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')

    def lookup(self, name="get_review_result", args=None):
        return self.call("tools/call", {"name": name, "arguments": ACTUAL_ARGS if args is None else args})


class ActualStdioTests(unittest.TestCase):
    def test_interactive_handshake_actual_and_mock_channels(self):
        before = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in ROOT.rglob("*") if p.is_file()}
        with Client() as client:
            client.initialize()
            tools = client.call("tools/list", {"_meta": {}})["result"]["tools"]
            self.assertEqual([t["name"] for t in tools],
                             ["get_review_status", "get_review_result", "get_mock_review_result"])
            for tool in tools:
                self.assertTrue(tool["annotations"]["readOnlyHint"])
                self.assertEqual(tool["execution"], {"taskSupport": "forbidden"})
            status = client.lookup("get_review_status")["result"]["structuredContent"]
            self.assertEqual(status["status"], "completed")
            self.assertEqual(status["sources"], {"expected": 2, "reported": 2, "degraded": []})
            actual = client.lookup()["result"]
            self.assertEqual(actual["structuredContent"], json.loads((ROOT / "fixtures/approved-result.json").read_bytes()))
            self.assertEqual(actual["structuredContent"], json.loads(actual["content"][0]["text"]))
            mock = client.lookup("get_mock_review_result", MOCK_ARGS)["result"]
            self.assertFalse(mock["isError"])
            self.assertEqual(mock["structuredContent"]["record_kind"], "manual_runner_mock_fixture")
            self.assertEqual(mock["structuredContent"]["result"], json.loads((ROOT / "fixtures/mock-result.json").read_bytes()))
            self.assertEqual(mock["structuredContent"], json.loads(mock["content"][0]["text"]))
        after = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in ROOT.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_bad_ids_arguments_paths_and_execution_rejected_on_wire(self):
        with Client() as client:
            client.initialize()
            for name, args in (
                ("get_review_result", {**ACTUAL_ARGS, "task_id": "unknown"}),
                ("get_review_result", {**ACTUAL_ARGS, "run_id": "02"}),
                ("get_review_result", {**ACTUAL_ARGS, "task_id": "../PRIVATE_CANARY"}),
                ("get_review_result", {**ACTUAL_ARGS, "path": "/PRIVATE_CANARY"}),
                ("get_review_result", {**ACTUAL_ARGS, "run_id": True}),
                ("get_review_result", {}), ("get_review_result", MOCK_ARGS),
                ("get_mock_review_result", ACTUAL_ARGS),
                ("get_mock_review_result", {**MOCK_ARGS, "command": "PRIVATE_CANARY"}),
            ):
                with self.subTest(name=name, args=args):
                    response = client.lookup(name, args)
                    self.assertTrue(response["result"]["isError"])
                    self.assertNotIn("structuredContent", response["result"])
                    self.assertNotIn("PRIVATE_CANARY", json.dumps(response))
            for name in ("request_review", "run_review", "read_file", "enqueue", "exec"):
                self.assertEqual(client.lookup(name)["error"]["code"], -32602)
            self.assertEqual(client.lookup(args=[])["error"]["code"], -32602)
            self.assertEqual(client.call("tools/call", {
                "name": "get_review_result", "arguments": ACTUAL_ARGS, "task": {}})["error"]["code"], -32602)
            self.assertEqual(client.call("resources/read", {"uri": "file:///PRIVATE_CANARY"})["error"]["code"], -32601)
            self.assertFalse(client.lookup()["result"]["isError"])

    def test_malformed_and_oversize_frames_recover_on_wire(self):
        with Client() as client:
            client.initialize()
            for raw, code in ((b"bad\n", -32700), (b"\xff\n", -32700),
                              (b'{"x":1,"x":2}\n', -32700), (b'{"x":NaN}\n', -32700),
                              (b'{"id":"\\ud800"}\n', -32700), (b"[]\n", -32600),
                              (b"x" * 40000 + b"\n", -32600)):
                with self.subTest(code=code, size=len(raw)):
                    client.send(raw)
                    response = client.receive()
                    self.assertNotIn("id", response)
                    self.assertEqual(response["error"]["code"], code)
                    self.assertEqual(client.call("ping")["result"], {})

    def test_corrupt_incomplete_missing_and_nonregular_snapshots_rejected(self):
        # Mutate only isolated test copies, never the approved source fixture.
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            root = Path(directory)
            shutil.copyfile(ROOT / "server.py", root / "server.py")
            (root / "fixtures").mkdir()
            for filename, name, args in (
                ("approved-result.json", "get_review_result", ACTUAL_ARGS),
                ("mock-result.json", "get_mock_review_result", MOCK_ARGS),
            ):
                path = root / "fixtures" / filename
                original = (ROOT / "fixtures" / filename).read_bytes()
                polluted = json.loads(original)
                polluted["logs"] = "PRIVATE_CANARY"
                incomplete = json.loads(original)
                incomplete.pop("task_id")
                for data in (b"{}", b"not json", b"x" * 4097, original + b" ",
                             json.dumps(polluted).encode(), json.dumps(incomplete).encode()):
                    path.write_bytes(data)
                    with self.subTest(filename=filename, size=len(data)), Client(root / "server.py") as client:
                        client.initialize()
                        response = client.lookup(name, args)
                        self.assertTrue(response["result"]["isError"])
                        self.assertNotIn("structuredContent", response["result"])
                        self.assertNotIn("PRIVATE_CANARY", json.dumps(response))
                        self.assertNotIn(directory, json.dumps(response))
                path.unlink()
                for kind in ("missing", "symlink", "directory", "fifo"):
                    if kind == "symlink":
                        path.symlink_to(ROOT / "fixtures" / filename)
                    elif kind == "directory":
                        path.mkdir()
                    elif kind == "fifo":
                        os.mkfifo(path)
                    with self.subTest(filename=filename, kind=kind), Client(root / "server.py") as client:
                        client.initialize()
                        self.assertTrue(client.lookup(name, args)["result"]["isError"])
                    if kind == "directory":
                        path.rmdir()
                    elif kind != "missing":
                        path.unlink()


if __name__ == "__main__":
    unittest.main()
