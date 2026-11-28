"""Explicit single approved snapshot mode: discovery and dispatch boundaries."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_server import server, INIT, READY, frames, lookup, request
from test_stdio import Client, ACTUAL_ARGS, MOCK_ARGS

ROOT = Path(__file__).resolve().parents[1]
APPROVED_TOOLS = ["get_review_status", "get_review_result"]


class ApprovedSnapshotTests(unittest.TestCase):
    def test_stdio_lists_only_two_approved_tools_and_reads_saved_result(self):
        with Client(approved_only=True) as client:
            client.initialize()
            tools = client.call("tools/list")["result"]["tools"]
            self.assertEqual([t["name"] for t in tools], APPROVED_TOOLS)
            for tool in tools:
                schema = tool["inputSchema"]
                self.assertEqual(schema["properties"], {
                    "task_id": {"type": "string", "enum": ["human-synthetic-only"]},
                    "run_id": {"type": "string", "enum": ["01"]}})
                self.assertFalse(schema["additionalProperties"])
                self.assertTrue(tool["annotations"]["readOnlyHint"])
                self.assertFalse(tool["annotations"]["destructiveHint"])
                self.assertEqual(tool["execution"], {"taskSupport": "forbidden"})
            result = client.lookup()["result"]
            self.assertFalse(result["isError"])
            raw = (ROOT / "fixtures/approved-result.json").read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(),
                             "feddbee8a9285b6b8458d8386e96c26e35a89818c7f94b9d973025671b14b80d")
            self.assertEqual(result["structuredContent"], json.loads(raw))
            self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
            status = client.lookup("get_review_status")["result"]["structuredContent"]
            self.assertEqual((status["task_id"], status["run_id"], status["status"]),
                             ("human-synthetic-only", "01", "completed"))

    def test_stdio_direct_hidden_tools_rejected_even_with_metadata_overrides(self):
        with Client(approved_only=True) as client:
            client.initialize()
            meta = {"approved_only": False, "generated_mock": True, "mode": "default"}
            listed = client.call("tools/list", {"_meta": meta})["result"]["tools"]
            self.assertEqual([t["name"] for t in listed], APPROVED_TOOLS)
            for name in ("get_mock_review_result", "get_generated_mock_result"):
                for args in (ACTUAL_ARGS, MOCK_ARGS):
                    with self.subTest(name=name, args=args):
                        response = client.call("tools/call", {"name": name, "arguments": args, "_meta": meta})
                        self.assertEqual(response["error"]["code"], -32602)
                        self.assertNotIn("result", response)
            self.assertEqual([t["name"] for t in client.call("tools/list")["result"]["tools"]], APPROVED_TOOLS)

    def test_stdio_wrong_ids_paths_and_execution_surface_rejected(self):
        with Client(approved_only=True) as client:
            client.initialize()
            for tool in APPROVED_TOOLS:
                for args in (MOCK_ARGS, {**ACTUAL_ARGS, "task_id": "other"},
                             {**ACTUAL_ARGS, "run_id": "02"}, {**ACTUAL_ARGS, "run_id": 1},
                             {**ACTUAL_ARGS, "run_id": "../PRIVATE_CANARY"},
                             *({**ACTUAL_ARGS, key: "PRIVATE_CANARY"}
                               for key in ("path", "command", "project", "env"))):
                    with self.subTest(tool=tool, args=args):
                        response = client.lookup(tool, args)["result"]
                        self.assertTrue(response["isError"])
                        self.assertNotIn("structuredContent", response)
                        self.assertNotIn("PRIVATE_CANARY", json.dumps(response))
            for tool in ("run_review", "request_review", "enqueue", "exec", "write_file", "read_file"):
                self.assertEqual(client.lookup(tool)["error"]["code"], -32602)
            for method in ("resources/read", "tasks/list", "tasks/cancel"):
                self.assertEqual(client.call(method, {"path": "PRIVATE_CANARY"})["error"]["code"], -32601)

    def test_rejected_calls_do_not_reach_any_result_reader(self):
        instance = server.Server(approved_only=True)
        instance.handle(INIT)
        instance.handle(READY)
        with patch.object(server, "read_snapshot", side_effect=AssertionError("no read")), \
                patch.object(server, "read_mock_snapshot", side_effect=AssertionError("no mock")), \
                patch.object(server, "read_generated_mock", side_effect=AssertionError("no generated")):
            for name in ("get_mock_review_result", "get_generated_mock_result"):
                self.assertEqual(instance.handle(lookup(ACTUAL_ARGS, name))["error"]["code"], -32602)
            for name in APPROVED_TOOLS:
                self.assertTrue(instance.handle(lookup(MOCK_ARGS, name))["result"]["isError"])
                self.assertTrue(instance.handle(lookup({**ACTUAL_ARGS, "path": "x"}, name))["result"]["isError"])

    def test_stdio_changed_approved_bytes_fail_closed_without_mock_fallback(self):
        with tempfile.TemporaryDirectory(prefix=".approved-", dir=ROOT) as directory:
            root = Path(directory)
            (root / "server.py").write_bytes((ROOT / "server.py").read_bytes())
            (root / "fixtures").mkdir()
            # Valid mock exists, but can never substitute for an invalid approved result.
            (root / "fixtures/mock-result.json").write_bytes((ROOT / "fixtures/mock-result.json").read_bytes())
            path = root / "fixtures/approved-result.json"
            original = (ROOT / "fixtures/approved-result.json").read_bytes()
            with Client(root / "server.py", approved_only=True) as client:
                client.initialize()
                for raw in (original + b" ", b"{}", b"PRIVATE_CANARY"):
                    path.write_bytes(raw)
                    for name in APPROVED_TOOLS:
                        response = client.lookup(name)["result"]
                        self.assertTrue(response["isError"])
                        self.assertNotIn("structuredContent", response)
                        self.assertNotIn("PRIVATE_CANARY", json.dumps(response))
                path.unlink()
                self.assertTrue(client.lookup()["result"]["isError"])
                path.write_bytes(original)
                self.assertFalse(client.lookup()["result"]["isError"])

    def test_cli_modes_are_exclusive_and_paths_cannot_be_added(self):
        for args in (["--approved-snapshot-only", "--offline-generated-mock"],
                     ["--offline-generated-mock", "--approved-snapshot-only"],
                     ["--approved-snapshot-only", "--approved-snapshot-only"],
                     ["--approved-snapshot-only=false"],
                     ["--approved-snapshot-only", "--path", "PRIVATE_CANARY"]):
            with self.subTest(args=args):
                p = subprocess.run([sys.executable, "-B", str(ROOT / "server.py"), *args],
                                   capture_output=True, timeout=5)
                self.assertEqual(p.returncode, 2)
                self.assertEqual(p.stdout, b"")
                self.assertNotIn(b"PRIVATE_CANARY", p.stderr)
        with self.assertRaises(ValueError):
            server.Server(approved_only=True, generated_mock=True)

    def test_existing_mode_discovery_unchanged(self):
        for enabled, count in ((False, 3), (True, 4)):
            with self.subTest(generated_mock=enabled), Client(generated_mock=enabled) as client:
                client.initialize()
                tools = client.call("tools/list")["result"]["tools"]
                self.assertEqual(len(tools), count)
                self.assertIn("get_mock_review_result", [t["name"] for t in tools])
                self.assertFalse(client.lookup("get_mock_review_result", MOCK_ARGS)["result"]["isError"])

    def test_serve_entrypoint_uses_same_allowlist(self):
        output = io.BytesIO()
        messages = [INIT, READY, request("tools/list"), lookup(MOCK_ARGS, "get_mock_review_result")]
        server.serve(io.BytesIO(frames(messages)), output, approved_only=True)
        responses = [json.loads(raw) for raw in output.getvalue().splitlines()]
        self.assertEqual([t["name"] for t in responses[1]["result"]["tools"]], APPROVED_TOOLS)
        self.assertEqual(responses[2]["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
