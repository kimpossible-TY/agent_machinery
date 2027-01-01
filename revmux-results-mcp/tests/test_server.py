import ast
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("results_server", ROOT / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
ARGS = {"task_id": "human-synthetic-only", "run_id": "01"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-11-25", "capabilities": {},
    "clientInfo": {"name": "synthetic-test-client", "version": "1.0"}}}
READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def request(method, params=None, request_id=2):
    result = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        result["params"] = params
    return result


def lookup(args=None, name="get_review_result"):
    return request("tools/call", {"name": name, "arguments": ARGS if args is None else args})


def ready_server():
    s = server.Server()
    s.handle(copy.deepcopy(INIT))
    s.handle(READY)
    return s


def frames(messages):
    return b"".join((json.dumps(m) + "\n").encode() for m in messages)


def run_bytes(raw):
    out = io.BytesIO()
    server.serve(io.BytesIO(raw), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


class LifecycleTests(unittest.TestCase):
    def test_initialize_and_tools_only_capability(self):
        result = server.Server().handle(INIT)["result"]
        self.assertEqual(result["protocolVersion"], server.PROTOCOL_VERSION)
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})

    def test_version_negotiation_returns_supported_version(self):
        init = copy.deepcopy(INIT)
        init["params"]["protocolVersion"] = "1900-01-01"
        self.assertEqual(server.Server().handle(init)["result"]["protocolVersion"], "2025-11-25")

    def test_missing_initialization_fields(self):
        for key in ("protocolVersion", "capabilities", "clientInfo"):
            with self.subTest(key=key):
                init = copy.deepcopy(INIT)
                del init["params"][key]
                self.assertEqual(server.Server().handle(init)["error"]["code"], -32602)

    def test_invalid_initialization_types(self):
        for key, value in (("protocolVersion", 1), ("capabilities", []), ("clientInfo", None),
                           ("clientInfo", {"name": "x", "version": 1})):
            with self.subTest(key=key, value=value):
                init = copy.deepcopy(INIT)
                init["params"][key] = value
                self.assertEqual(server.Server().handle(init)["error"]["code"], -32602)

    def test_initialization_required(self):
        self.assertEqual(server.Server().handle(lookup())["error"]["code"], -32000)

    def test_ready_notification_required(self):
        s = server.Server()
        s.handle(INIT)
        self.assertEqual(s.handle(lookup())["error"]["code"], -32000)

    def test_early_notification_does_not_initialize(self):
        s = server.Server()
        self.assertIsNone(s.handle(READY))
        self.assertEqual(s.handle(lookup())["error"]["code"], -32000)

    def test_duplicate_initialize_rejected(self):
        self.assertEqual(ready_server().handle(INIT)["error"]["code"], -32600)

    def test_ping_is_stateless(self):
        self.assertEqual(server.Server().handle(request("ping"))["result"], {})

    def test_notifications_never_reply(self):
        s = ready_server()
        for method in ("notifications/cancelled", "unknown", "tools/call"):
            self.assertIsNone(s.handle({"jsonrpc": "2.0", "method": method}))


class ToolTests(unittest.TestCase):
    def test_exact_tool_list_and_boundaries(self):
        tools = ready_server().handle(request("tools/list"))["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], list(server.TOOL_NAMES))
        for t in tools:
            self.assertTrue(t["annotations"]["readOnlyHint"])
            self.assertFalse(t["annotations"]["openWorldHint"])
            self.assertFalse(t["annotations"]["destructiveHint"])
            self.assertFalse(t["inputSchema"]["additionalProperties"])
            self.assertEqual(set(t["inputSchema"]["properties"]), {"task_id", "run_id"})

    def test_normal_result(self):
        r = ready_server().handle(lookup())["result"]
        self.assertFalse(r["isError"])
        data = r["structuredContent"]
        self.assertEqual(json.loads(r["content"][0]["text"]), data)
        self.assertEqual(data["task_id"], ARGS["task_id"])
        self.assertEqual(data["run_id"], "01")
        self.assertEqual(data["sources"], {"expected": 2, "reported": 2, "degraded": []})
        self.assertEqual(data["duration_ms"], 110746)
        self.assertEqual(data["findings"][0]["verdict"], "confirmed")
        self.assertEqual([s["name"] for s in data["stages"]], ["find", "synthesis", "verify"])

    def test_status_is_saved_snapshot_not_live(self):
        r = ready_server().handle(lookup(name="get_review_status"))["result"]["structuredContent"]
        self.assertEqual(r["record_kind"], "sanitized_completed_synthetic_run")
        self.assertEqual(r["status"], "completed")
        self.assertNotIn("findings", r)

    def test_bad_task_or_run_rejected_before_file_access(self):
        with patch.object(server, "read_snapshot", side_effect=AssertionError("must not read")):
            for args in ({**ARGS, "task_id": "other"}, {**ARGS, "run_id": "02"},
                         {**ARGS, "task_id": "../../private"}):
                with self.subTest(args=args):
                    self.assertTrue(ready_server().handle(lookup(args))["result"]["isError"])

    def test_malformed_args(self):
        for args in ({}, {"task_id": ARGS["task_id"]}, {**ARGS, "run_id": 1},
                     {**ARGS, "run_id": True}, {**ARGS, "path": "/secret"},
                     {**ARGS, "command": "run"}, {**ARGS, "env": {}}, {**ARGS, "queue": True}):
            with self.subTest(args=args):
                self.assertTrue(ready_server().handle(lookup(args))["result"]["isError"])

    def test_unknown_tool(self):
        for name in ("run_review", "exec", "read_file", "enqueue", "get_logs", "delete"):
            with self.subTest(name=name):
                self.assertEqual(ready_server().handle(lookup(name=name))["error"]["code"], -32602)

    def test_unsupported_protocol_methods(self):
        for method in ("resources/list", "resources/read", "tasks/list", "logging/setLevel", "shutdown"):
            self.assertEqual(ready_server().handle(request(method))["error"]["code"], -32601)

    def test_malformed_call_envelope(self):
        for params in ({"name": 1, "arguments": ARGS},
                       {"name": "get_review_result", "arguments": []},
                       {"name": "get_review_result", "arguments": "x"},
                       {"name": "get_review_result", "arguments": ARGS, "task": {}}, []):
            self.assertEqual(ready_server().handle(request("tools/call", params))["error"]["code"], -32602)

    def test_cursor_not_silently_ignored(self):
        self.assertEqual(ready_server().handle(request("tools/list", {"cursor": "x"}))["error"]["code"], -32602)

    def test_lookup_does_not_mutate_snapshot(self):
        first = ready_server().handle(lookup())["result"]["structuredContent"]
        first["sources"]["reported"] = 0
        self.assertEqual(ready_server().handle(lookup())["result"]["structuredContent"]["sources"]["reported"], 2)


class BoundaryTests(unittest.TestCase):
    def test_fixture_hash_and_no_raw_fields(self):
        raw = server.FIXTURE.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), server.FIXTURE_SHA256)
        data = json.loads(raw)
        forbidden = {"file", "line", "end_line", "body", "fix", "scope", "scope_path", "prompts", "context", "logs", "token", "path"}
        def walk(x):
            if isinstance(x, dict):
                self.assertFalse(set(x) & forbidden)
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
            elif isinstance(x, str):
                self.assertNotIn("/", x)
                self.assertNotIn("\\", x)
                self.assertNotIn("```", x)
        walk(data)

    def test_sanitized_errors_do_not_echo_payload(self):
        secret = "CANARY_PRIVATE_INPUT_58342"
        for message in (lookup({**ARGS, "path": secret}), lookup(name=secret), request(secret)):
            self.assertNotIn(secret, json.dumps(ready_server().handle(message)))

    def test_fixture_failures_fail_closed(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            p = Path(directory) / "snapshot.json"
            for raw in (b"{}", b"not json", b"x" * 5000):
                p.write_bytes(raw)
                with self.subTest(raw_length=len(raw)), patch.object(server, "FIXTURE", p):
                    r = ready_server().handle(lookup())["result"]
                    self.assertTrue(r["isError"])
                    self.assertNotIn("structuredContent", r)
                    self.assertNotIn(directory, json.dumps(r))
            p.unlink()
            with patch.object(server, "FIXTURE", p):
                self.assertTrue(ready_server().handle(lookup())["result"]["isError"])

    def test_symlink_fixture_rejected(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            link = Path(directory) / "link.json"
            link.symlink_to(server.FIXTURE)
            with patch.object(server, "FIXTURE", link):
                self.assertTrue(ready_server().handle(lookup())["result"]["isError"])

    def test_symlink_fixture_directory_rejected(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            link = Path(directory) / "link"
            link.symlink_to(server.FIXTURE.parent, target_is_directory=True)
            with patch.object(server, "FIXTURE", link / server.FIXTURE.name):
                self.assertTrue(ready_server().handle(lookup())["result"]["isError"])

    def test_only_read_open_flags_and_fixed_files(self):
        original = os.open
        calls = []
        def tracked(path, flags, *args, **kwargs):
            calls.append((path, flags))
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            return original(path, flags, *args, **kwargs)
        with patch.object(server.os, "open", tracked):
            self.assertFalse(ready_server().handle(lookup())["result"]["isError"])
        self.assertEqual([c[0] for c in calls], [server.FIXTURE.parent, server.FIXTURE.name])

    def test_no_process_network_or_environment_surface_in_source(self):
        tree = ast.parse((ROOT / "server.py").read_text())
        imports = {n.name for node in ast.walk(tree) if isinstance(node, ast.Import) for n in node.names}
        self.assertEqual(imports, {"sys", "hashlib", "json", "os", "stat", "fcntl"})
        # The generated result may take one nonblocking shared lock. No
        # exclusive lock, descriptor changes, or process control is needed.
        lock_calls = [ast.unparse(node) for node in ast.walk(tree)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and isinstance(node.func.value, ast.Name) and node.func.value.id == "fcntl"]
        self.assertEqual(lock_calls, ["fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)"])
        self.assertEqual({node.attr for node in ast.walk(tree)
                          if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                          and node.value.id == "fcntl"}, {"flock", "LOCK_SH", "LOCK_NB"})
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(attrs & {"system", "popen", "spawn", "execv", "environ", "getenv", "write_text", "write_bytes"})
        self.assertFalse({n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} & {"eval", "exec", "compile"})


class WireTests(unittest.TestCase):
    def test_invalid_frames(self):
        for raw in (b"bad\n", b"\xff\n", b'{"x":NaN}\n', b'{"x":1e999}\n',
                    b'{"x":1,"x":2}\n', b'{"id":"\\ud800"}\n', b"{}",
                    b"[" * 1500 + b"0" + b"]" * 1500 + b"\n"):
            with self.subTest(raw=raw):
                self.assertEqual(run_bytes(raw)[0]["error"]["code"], -32700)

    def test_invalid_envelopes(self):
        for message in ([], [INIT], None, {}, {"jsonrpc": "1.0", "id": 1, "method": "ping"},
                        {"jsonrpc": "2.0", "id": True, "method": "ping"},
                        {"jsonrpc": "2.0", "id": None, "method": "ping"},
                        {"jsonrpc": "2.0", "id": 1, "result": {}}):
            with self.subTest(message=message):
                self.assertEqual(run_bytes(frames([message]))[0]["error"]["code"], -32600)

    def test_oversize_frame_recovers_at_next_frame(self):
        output = run_bytes(b"x" * (server.MAX_MESSAGE_BYTES + 100) + b"\n" + frames([request("ping")]))
        self.assertEqual(output[0]["error"]["code"], -32600)
        self.assertEqual(output[1]["result"], {})

    def test_parse_failure_does_not_initialize(self):
        output = run_bytes(b"bad\n" + frames([lookup()]))
        self.assertEqual(output[1]["error"]["code"], -32000)

    def test_subprocess_stdio_smoke_and_no_files_written(self):
        before = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in ROOT.rglob("*") if p.is_file()}
        messages = [INIT, READY, request("tools/list"), lookup(name="get_review_status"), lookup()]
        completed = subprocess.run([sys.executable, "-B", str(ROOT / "server.py")],
                                   input=frames(messages), capture_output=True, timeout=5,
                                   env={"PATH": "", "HOME": "/no-home", "PRIVATE_CANARY": "must-not-appear"}, cwd=ROOT)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stderr, b"")
        responses = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(len(responses), 4)
        self.assertEqual(len(responses[1]["result"]["tools"]), 3)
        self.assertEqual(responses[2]["result"]["structuredContent"]["status"], "completed")
        self.assertEqual(responses[3]["result"]["structuredContent"]["findings"][0]["verdict"], "confirmed")
        self.assertNotIn(b"must-not-appear", completed.stdout)
        after = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in ROOT.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_no_cli_path_or_command_override(self):
        p = subprocess.run([sys.executable, "-B", str(ROOT / "server.py"), "--path", "/secret"],
                           capture_output=True, timeout=5)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, b"")
        self.assertNotIn(b"/secret", p.stderr)


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.raw = server.MOCK_FIXTURE.read_bytes()
        self.record = json.loads(self.raw)

    def test_exact_common_contract_and_synthetic_patch_digest(self):
        self.assertEqual(set(self.record), server.MOCK_FIELDS)
        self.assertEqual(hashlib.sha256(self.raw).hexdigest(), server.MOCK_FIXTURE_SHA256)
        self.assertEqual(hashlib.sha256((ROOT / "fixtures/mock-synthetic.patch").read_bytes()).hexdigest(),
                         self.record["revision"])
        self.assertEqual(server.decode_mock_result(self.raw, expected=server.MOCK_IDENTITY), self.record)

    def test_valid_terminal_states(self):
        for state, verdict, reported in (("succeeded", "confirmed", 2), ("succeeded", "no_findings", 2),
                                         ("failed", None, 0), ("failed", None, 2), ("timed_out", None, 1)):
            record = dict(self.record, state=state, verification_verdict=verdict, finder_reported=reported)
            with self.subTest(state=state, verdict=verdict):
                self.assertEqual(server.validate_mock_result(record), record)

    def test_missing_extra_and_untrusted_fields_rejected(self):
        for key in self.record:
            record = dict(self.record)
            del record[key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                server.validate_mock_result(record)
        for key in ("path", "logs", "command", "findings", "profile", "env", "extra"):
            with self.subTest(extra=key), self.assertRaises(ValueError):
                server.validate_mock_result(dict(self.record, **{key: "PRIVATE_CANARY"}))

    def test_invalid_values_rejected(self):
        invalid = {
            "schema_version": [True, "1", 1.0, 2],
            "review_id": [None, "", "../private", "/tmp/secret", "x" * 129, "a\nb", "é", []],
            "task_id": [1, "a\\b"], "run_id": [False, ".."],
            "revision": [None, "a" * 40, "A" * 64, "g" * 64, "a" * 63 + "\n"],
            "execution_mode": [None, "real", "ssh", [], True],
            "state": [None, "completed", "running", "queued", []],
            "verification_verdict": [None, "pending", [], True],
            "finder_expected": [0, -1, 3, True, "2", 2.0, None],
            "finder_reported": [-1, 0, 1, 3, False, "2", 2.0, None],
        }
        for key, values in invalid.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    server.validate_mock_result(dict(self.record, **{key: value}))

    def test_failed_or_timed_out_cannot_claim_verification(self):
        for state in ("failed", "timed_out"):
            for verdict in ("confirmed", "no_findings"):
                with self.subTest(state=state, verdict=verdict), self.assertRaises(ValueError):
                    server.validate_mock_result(dict(self.record, state=state, verification_verdict=verdict))

    def test_expected_identity_and_revision_must_all_match(self):
        for key in server.MOCK_IDENTITY:
            expected = dict(server.MOCK_IDENTITY, **{key: "different"})
            with self.subTest(key=key), self.assertRaises(ValueError):
                server.validate_mock_result(self.record, expected=expected)
        with self.assertRaises(ValueError):
            server.validate_mock_result(self.record, expected={})

    def test_json_boundary_rejects_pollution_incompleteness_and_size(self):
        for raw in (b"null", b"[]", b"{}", b'{"a":1,"a":2}', b'{"a":NaN}', b"\xff", b"x" * 4097):
            with self.subTest(raw_length=len(raw)), self.assertRaises((ValueError, UnicodeError)):
                server.decode_mock_result(raw)

    def test_actual_snapshot_is_not_a_mock_result(self):
        with self.assertRaises(ValueError):
            server.decode_mock_result(server.FIXTURE.read_bytes())

    def test_mock_channel_is_explicit_and_cannot_read_actual_result(self):
        args = {key: server.MOCK_IDENTITY[key] for key in ARGS}
        r = ready_server().handle(lookup(args, "get_mock_review_result"))["result"]
        self.assertFalse(r["isError"])
        self.assertEqual(r["structuredContent"], {
            "record_kind": "manual_runner_mock_fixture", "result": self.record})
        self.assertEqual(json.loads(r["content"][0]["text"]), r["structuredContent"])
        for name, query in (("get_review_result", args), ("get_review_status", args),
                            ("get_mock_review_result", ARGS)):
            with self.subTest(name=name), patch.object(server, "read_fixed_json", side_effect=AssertionError):
                self.assertTrue(ready_server().handle(lookup(query, name))["result"]["isError"])


class ProtocolCompatibilityTests(unittest.TestCase):
    def test_request_metadata_supported_without_echo(self):
        s = server.Server()
        init = copy.deepcopy(INIT)
        init["params"]["_meta"] = {"private": "CANARY"}
        self.assertIn("result", s.handle(init))
        s.handle({**READY, "params": {"_meta": {}}})
        for method, params in (("ping", {}), ("tools/list", {}),
                               ("tools/call", {"name": "get_review_result", "arguments": ARGS})):
            r = s.handle(request(method, {**params, "_meta": {"progressToken": "CANARY"}}))
            self.assertIn("result", r)
            self.assertNotIn("CANARY", json.dumps(r))

    def test_invalid_metadata_rejected(self):
        for meta in (None, [], "x", {"progressToken": True}, {"progressToken": {}}):
            with self.subTest(meta=meta):
                self.assertEqual(ready_server().handle(request("ping", {"_meta": meta}))["error"]["code"], -32602)
                self.assertIsNone(ready_server().handle({**READY, "params": {"_meta": meta}}))

    def test_omitted_arguments_is_a_tool_validation_error(self):
        r = ready_server().handle(request("tools/call", {"name": "get_review_result"}))
        self.assertTrue(r["result"]["isError"])

    def test_unknown_id_omitted_and_known_id_preserved(self):
        self.assertNotIn("id", run_bytes(b"bad\n")[0])
        for request_id in (0, -1, "한국어-id"):
            r = run_bytes(frames([request("ping", request_id=request_id)]))[0]
            self.assertEqual(r["id"], request_id)
        malformed = {**request("ping", request_id="known-id"), "unexpected": True}
        self.assertEqual(run_bytes(frames([malformed]))[0]["id"], "known-id")
        self.assertEqual(run_bytes(frames([{**READY, "unexpected": True}])), [])

    def test_exact_frame_byte_limit_and_recovery(self):
        raw = frames([request("ping")])
        padded = raw[:-1] + b" " * (server.MAX_MESSAGE_BYTES - len(raw)) + b"\n"
        self.assertEqual(run_bytes(padded)[0]["result"], {})
        self.assertEqual(run_bytes(padded[:-1] + b" \n")[0]["error"]["code"], -32600)


if __name__ == "__main__":
    unittest.main()
