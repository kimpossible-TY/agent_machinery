"""Actual staged-adapter publication -> already running stdio MCP, offline only.

The producer is an unchanged development copy. Success is never manufactured,
converted from legacy output, or written by these tests. Mutations below are
negative tests against files the real staged adapter has first published.
"""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_server import server
from test_stdio import Client

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = Path(
    os.environ.get(
        "REVMUX_STAGED_COUPLING_DIR",
        str(Path.home() / "Developer" / "revmux-staged-coupling-20261115"),
    )
)
PRODUCER = WORKSPACE / "revmux-manual-runner-staged"
MANIFEST_PATH = WORKSPACE / "SOURCE_MANIFEST.json"
if not MANIFEST_PATH.is_file() or not PRODUCER.is_dir():
    if "REVMUX_STAGED_COUPLING_DIR" in os.environ or WORKSPACE.exists():
        raise AssertionError(f"Missing staged producer or manifest in {WORKSPACE}")
    raise unittest.SkipTest(f"External staged coupling workspace not found: {WORKSPACE}")
manifest = json.loads(MANIFEST_PATH.read_text())
for relative in ("staged_adapter.py", "runner.py", "tests/staged_test_support.py"):
    expected = manifest[PRODUCER.name]["sha256"][relative]
    if hashlib.sha256((PRODUCER / relative).read_bytes()).hexdigest() != expected:
        raise AssertionError("Reviewed staged producer changed: " + relative)
sys.path.insert(0, str(PRODUCER / "tests"))
from staged_test_support import new_stage, TestDouble, adapter, runner

TOOL = "get_staged_review_result"
# These are pinned input constants, not values learned from any returned output.
ARGS = dict(request_id=adapter.REQUEST_ID, task_id=adapter.TASK_ID,
            run_id=adapter.RUN_ID, patch_sha256=adapter.PATCH_SHA256)
assert hashlib.sha256((PRODUCER / "fixtures/patch.diff").read_bytes()).hexdigest() == ARGS["patch_sha256"]
assert ARGS == server.STAGED_IDENTITY


def types(value):
    if isinstance(value, dict):
        return {key: types(item) for key, item in value.items()}
    if isinstance(value, list):
        return [types(item) for item in value]
    return type(value).__name__


class AdapterCouplingTests(unittest.TestCase):
    def setUp(self):
        self.context = new_stage()
        self.stage = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.result_path = self.stage.root / adapter.ENVELOPE_RELATIVE_PATH

    @contextmanager
    def connected(self, stage=None):
        stage = stage or self.stage
        with Client(staged_root=stage.root) as client:
            client.initialize()
            tools = client.call("tools/list")["result"]["tools"]
            self.assertEqual([t["name"] for t in tools], [TOOL])
            self.assertEqual(set(tools[0]["inputSchema"]["required"]), set(ARGS))
            self.assertFalse(tools[0]["inputSchema"]["additionalProperties"])
            yield client

    def read(self, client, args=None):
        return client.lookup(TOOL, ARGS if args is None else args)["result"]

    def valid(self, response, status):
        self.assertFalse(response["isError"])
        envelope = response["structuredContent"]
        self.assertEqual(set(envelope), {"schemaVersion", *ARGS, "status", "result"})
        self.assertIs(type(envelope["schemaVersion"]), int)
        self.assertEqual(envelope["schemaVersion"], 1)
        self.assertEqual({key: envelope[key] for key in ARGS}, ARGS)
        self.assertEqual(envelope["status"], status)
        self.assertEqual(json.loads(response["content"][0]["text"]), envelope)
        self.assertEqual(response["_meta"], {"record_kind": "staged_test", "execution_mode": "mock",
                                           "review_succeeded": status == "succeeded"})
        if status in ("not_started", "incomplete"):
            self.assertIsNone(envelope["result"])
        else:
            self.assertEqual(envelope["result"]["state"], status)
        for secret in ("RAW_", "synthetic_total", "scope_path", str(self.stage.root), "MOCK_NO_PROVIDER"):
            self.assertNotIn(secret, json.dumps(response))
        return envelope

    def invalid(self, response):
        self.assertTrue(response["isError"])
        self.assertNotIn("structuredContent", response)
        for secret in ("PRIVATE_CANARY", "RAW_", str(self.stage.root)):
            self.assertNotIn(secret, json.dumps(response))

    def produce(self, scenario="confirmed", stage=None, transport=None):
        stage = stage or self.stage
        transport = transport or TestDouble(scenario)
        # The sole external process is the separately started local stdio server.
        with patch("subprocess.Popen", side_effect=AssertionError("No producer process")), \
                patch("socket.socket", side_effect=AssertionError("No network")):
            result = stage.run(adapter.REQUEST_ID, _test_transport=transport)
        self.assertEqual(len(transport.calls), 1)
        return result

    def transition(self, scenario, status, verdict):
        with self.connected() as client:
            pid = client.process.pid
            self.valid(self.read(client), "not_started")
            self.assertFalse(self.result_path.exists())
            generated = self.produce(scenario)
            raw = self.result_path.read_bytes()
            response = self.read(client)
            envelope = self.valid(response, status)
            self.assertEqual(envelope, generated)
            self.assertEqual(envelope, json.loads(raw))
            self.assertEqual(types(envelope), types(json.loads(raw)))
            self.assertEqual(response["content"][0]["text"].encode() + b"\n", raw)
            self.assertEqual(envelope["result"]["verification_verdict"], verdict)
            self.assertEqual(self.result_path.read_bytes(), raw)
            self.assertEqual(client.process.pid, pid)
            self.assertIsNone(client.process.poll())

    def test_unmodified_mcp_rejects_actual_adapter_root(self):
        process = subprocess.run([sys.executable, "-B", str(WORKSPACE / "baseline-server.py"),
                                  "--staged-test", str(self.stage.root)],
                                 input=b"", capture_output=True, timeout=5)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, b"")
        self.assertEqual(process.stderr, b"Server startup or transport failed.\n")
        self.assertFalse(self.result_path.exists())

    def test_confirmed_bytes_and_types_from_actual_adapter_same_stdio(self):
        self.transition("confirmed", "succeeded", "confirmed")

    def test_clean_bytes_and_types_from_actual_adapter_same_stdio(self):
        self.transition("clean", "succeeded", "no_findings")

    def test_failure_from_actual_adapter_is_not_success(self):
        self.transition("error", "failed", None)

    def test_timeout_from_actual_adapter_is_not_success(self):
        self.transition("timeout", "timed_out", None)

    def test_eperm_double_from_actual_adapter_is_not_retried(self):
        self.transition("eperm", "failed", None)

    def test_atomic_publication_states_on_same_stdio_process(self):
        with self.connected() as client:
            pid = client.process.pid
            observed = [self.valid(self.read(client), "not_started")["status"]]
            actual_link = os.link
            def inspect_link(src, dst, **kwargs):
                if dst == "envelope.json":
                    observed.append(self.valid(self.read(client), "incomplete")["status"])
                actual_link(src, dst, **kwargs)
                if dst == "envelope.json":
                    # Two names still refer to the pending file until _publish unlinks.
                    self.assertEqual(self.result_path.stat().st_nlink, 2)
                    self.invalid(self.read(client))
                    observed.append("pending_alias_rejected")
            with patch.object(runner.os, "link", side_effect=inspect_link):
                self.produce()
            observed.append(self.valid(self.read(client), "succeeded")["status"])
            self.assertEqual(observed, ["not_started", "incomplete", "pending_alias_rejected", "succeeded"])
            self.assertEqual(client.process.pid, pid)

    def test_interruption_keeps_claim_incomplete_and_one_shot(self):
        transport = TestDouble()
        with self.connected() as client:
            self.valid(self.read(client), "not_started")
            with patch.object(transport, "execute", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.stage.run(adapter.REQUEST_ID, _test_transport=transport)
            self.assertFalse(self.result_path.exists())
            self.valid(self.read(client), "incomplete")
            with self.assertRaisesRegex(adapter.StagedError, "duplicate_request"):
                self.stage.run(adapter.REQUEST_ID, _test_transport=TestDouble())
            self.valid(self.read(client), "incomplete")

    def test_query_identity_hash_path_command_and_environment_overrides_rejected(self):
        with self.connected() as client:
            invalid_args = [{**ARGS, key: "PRIVATE_CANARY"} for key in ARGS]
            invalid_args += [{**ARGS, key: str(self.stage.root)} for key in ("root", "path", "project", "command", "env")]
            invalid_args += [{**ARGS, "request_id": True}, {**ARGS, "run_id": "01"}, {}]
            for args in invalid_args:
                with self.subTest(args=args):
                    self.invalid(self.read(client, args))
            self.valid(self.read(client), "not_started")
            self.assertFalse(self.result_path.parent.exists())

    def test_other_tools_and_mode_switches_rejected(self):
        with self.connected() as client:
            for name in (*server.TOOL_NAMES, server.GENERATED_TOOL_NAME, "run_review", "write_file"):
                self.assertEqual(client.lookup(name, ARGS)["error"]["code"], -32602)
        for options, count in (({}, 3), ({"approved_only": True}, 2), ({"generated_mock": True}, 4)):
            with Client(**options) as client:
                client.initialize()
                self.assertEqual(len(client.call("tools/list")["result"]["tools"]), count)
                result = client.call("tools/call", {"name": TOOL, "arguments": ARGS,
                                                    "_meta": {"staged_root": str(self.stage.root)}})
                self.assertEqual(result["error"]["code"], -32602)

    def test_generated_envelope_identity_hash_types_status_and_leak_rejected(self):
        mutations = [(key, lambda d, k=key: d.update({k: "PRIVATE_CANARY"})) for key in ARGS]
        mutations += [
            ("bool_version", lambda d: d.update(schemaVersion=True)),
            ("status", lambda d: d.update(status="failed")),
            ("unknown_status", lambda d: d.update(status="running")),
            ("nested_hash", lambda d: d["result"].update(revision="0" * 64)),
            ("nested_id", lambda d: d["result"].update(review_id="other")),
            ("incomplete", lambda d: d["result"].update(finder_reported=1)),
            ("unverified", lambda d: d["result"].update(verification_verdict=None)),
            ("raw_log", lambda d: d.update(log="RAW_PRIVATE_CANARY")),
            ("nested_source", lambda d: d["result"].update(source="RAW_PRIVATE_CANARY")),
            ("null_result", lambda d: d.update(result=None)),
        ]
        for name, mutate in mutations:
            with self.subTest(name=name), new_stage() as stage, self.connected(stage) as client:
                self.valid(self.read(client), "not_started")
                generated = self.produce(stage=stage)
                mutate(generated)
                (stage.root / adapter.ENVELOPE_RELATIVE_PATH).write_bytes(runner._canonical(generated))
                self.invalid(self.read(client))

    def test_transport_wrong_task_run_unverified_and_missing_finder_generate_failure(self):
        mutations = [lambda d: d["scope"].update(task="other"),
                     lambda d: d["scope"].update(run="other"),
                     lambda d: d["findings"][0].update(verdict="unverified"),
                     lambda d: d["sources"].update(reported=1)]
        for mutate in mutations:
            class InvalidEvidence(TestDouble):
                def execute(self, invocation):
                    packet = super().execute(invocation)
                    report = json.loads(packet.stdout)
                    mutate(report)
                    return replace(packet, stdout=runner._canonical(report))
            with self.subTest(mutate=mutate), new_stage() as stage, self.connected(stage) as client:
                self.valid(self.read(client), "not_started")
                produced = self.produce(stage=stage, transport=InvalidEvidence())
                self.assertEqual(self.valid(self.read(client), "failed"), produced)

    def test_claim_and_marker_mismatch_hide_generated_result(self):
        for relative, field in (("staged-test.json", "patch_sha256"),
                                (f"results/{ARGS['request_id']}/claim.json", "request_id"),
                                (f"results/{ARGS['request_id']}/claim.json", "source_sha256")):
            with self.subTest(relative=relative, field=field), new_stage() as stage, self.connected(stage) as client:
                self.produce(stage=stage)
                path = stage.root / relative
                value = json.loads(path.read_bytes())
                value[field] = "PRIVATE_CANARY"
                path.write_bytes(runner._canonical(value))
                self.invalid(self.read(client))

    def test_source_patch_profile_scope_and_unexpected_file_tamper_rejected(self):
        for relative in (*server.ADAPTER_INPUT_PINS, "workdir/unexpected-source.txt"):
            with self.subTest(relative=relative), new_stage() as stage, self.connected(stage) as client:
                self.produce(stage=stage)
                (stage.root / relative).write_text("PRIVATE_CANARY")
                self.invalid(self.read(client))

    def test_partial_oversize_duplicate_and_nonregular_generated_result_rejected(self):
        for kind in ("partial", "oversize", "duplicate", "symlink", "hardlink", "fifo", "directory"):
            with self.subTest(kind=kind), new_stage() as stage, self.connected(stage) as client:
                self.produce(stage=stage)
                path = stage.root / adapter.ENVELOPE_RELATIVE_PATH
                raw = path.read_bytes()
                path.unlink()
                if kind == "partial":
                    path.write_bytes(raw[:30])
                elif kind == "oversize":
                    path.write_bytes(b" " * 16385)
                elif kind == "duplicate":
                    path.write_bytes(b'{"schemaVersion":1,' + raw[1:])
                elif kind in ("symlink", "hardlink"):
                    alias = stage.root / "alias.json"
                    alias.write_bytes(raw)
                    if kind == "symlink":
                        path.symlink_to(alias)
                    else:
                        os.link(alias, path)
                    # Keep the extra alias outside pinned input membership so the
                    # file check, rather than extra-input detection, rejects it.
                    alias.rename(stage.root.parent / (stage.root.name + "-alias.json"))
                    alias = stage.root.parent / (stage.root.name + "-alias.json")
                    if kind == "symlink":
                        path.unlink()
                        path.symlink_to(alias)
                    self.addCleanup(alias.unlink)
                elif kind == "fifo":
                    os.mkfifo(path)
                else:
                    path.mkdir()
                self.invalid(self.read(client))

    def test_terminal_mutation_or_removal_cannot_return_stale_success(self):
        with self.connected() as client:
            self.produce()
            self.valid(self.read(client), "succeeded")
            original = self.result_path.read_bytes()
            self.result_path.write_bytes(original + b" ")
            self.invalid(self.read(client))
            self.result_path.unlink()
            self.invalid(self.read(client))

    def test_root_results_and_claim_replacement_rejected(self):
        for part in ("root", "results", "claim"):
            with self.subTest(part=part), new_stage() as stage, self.connected(stage) as client:
                self.valid(self.read(client), "not_started")
                self.produce(stage=stage)
                if part == "claim":
                    self.valid(self.read(client), "succeeded")
                target = stage.root if part == "root" else stage.root / "results"
                if part == "claim":
                    target /= ARGS["request_id"]
                moved = target.with_name(target.name + "-moved")
                target.rename(moved)
                try:
                    shutil.copytree(moved, target)
                    self.invalid(self.read(client))
                finally:
                    shutil.rmtree(target)
                    moved.rename(target)

    def test_symlinked_root_and_ancestor_rejected(self):
        with self.connected() as client:
            self.valid(self.read(client), "not_started")
            root = self.stage.root
            moved = root.with_name(root.name + "-moved")
            root.rename(moved)
            try:
                root.symlink_to(moved, target_is_directory=True)
                self.invalid(self.read(client))
            finally:
                root.unlink()
                moved.rename(root)
        with self.connected() as client:
            self.valid(self.read(client), "not_started")
            parent = self.stage.root.parent
            moved = parent.with_name(parent.name + "-moved")
            parent.rename(moved)
            try:
                parent.symlink_to(moved, target_is_directory=True)
                self.invalid(self.read(client))
            finally:
                parent.unlink()
                moved.rename(parent)

    def test_owner_and_permission_checks_reused_without_permission_changes(self):
        reader = server.AdapterStagedReader(self.stage.root)
        with patch.object(server.os, "getuid", return_value=os.getuid() + 1), self.assertRaises(ValueError):
            reader.read()
        original = self.stage.root.stat()
        from types import SimpleNamespace
        for mode in (original.st_mode | 0o020, original.st_mode | 0o002):
            info = SimpleNamespace(st_mode=mode, st_uid=original.st_uid)
            with self.assertRaises(ValueError):
                server.check_generated_metadata(info, directory=True)

    def test_live_gate_stays_closed_without_claim_or_process(self):
        with self.connected() as client:
            with patch("subprocess.Popen", side_effect=AssertionError("No launch")), \
                    patch("socket.socket", side_effect=AssertionError("No network")):
                with self.assertRaises(adapter.LiveExecutionDisabled):
                    self.stage.run(adapter.REQUEST_ID)
                with self.assertRaises(adapter.LiveExecutionDisabled):
                    adapter.LocalRevmuxTransport().execute(self.stage.invocation())
            self.valid(self.read(client), "not_started")
            self.assertFalse(self.result_path.parent.exists())


if __name__ == "__main__":
    unittest.main()
