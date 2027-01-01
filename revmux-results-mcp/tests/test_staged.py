"""Independent staged consumer tests against the pinned legacy MOCK producer.

No claim of compatibility with the separately developed Revmux adapter.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_integration import PINS
from test_server import server, INIT, READY, request
from test_stdio import Client

ROOT = Path(__file__).resolve().parents[1]
PRODUCER = ROOT.parent / "revmux-manual-runner"
TOOL = "get_staged_review_result"


class StagedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = {name: (PRODUCER / name).read_bytes() for name in PINS}
        for name, digest in PINS.items():
            assert hashlib.sha256(cls.inputs[name]).hexdigest() == digest, name
        props = json.loads(cls.inputs["contract.schema.json"])["properties"]
        cls.claim_value = {key: props[key]["const"] for key in (
            "schema_version", "review_id", "task_id", "run_id", "revision", "execution_mode", "finder_expected")}
        cls.claim_value["source_sha256"] = PINS["fixtures/source.txt"]
        cls.args = {"request_id": cls.claim_value["review_id"], "task_id": cls.claim_value["task_id"],
                    "run_id": cls.claim_value["run_id"], "patch_sha256": cls.claim_value["revision"]}
        assert hashlib.sha256(cls.inputs["fixtures/patch.diff"]).hexdigest() == cls.args["patch_sha256"]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".staged-test-", dir=ROOT)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "fixtures").mkdir()
        for name, raw in self.inputs.items():
            (self.root / name).write_bytes(raw)
        # Pinned before the server starts; never derived from the returned result.
        self.request_file = self.root / "request.json"
        self.request_file.write_text(json.dumps(self.claim_value))
        self.claim = self.root / "state" / self.args["request_id"]
        spec = importlib.util.spec_from_file_location("staged_mock_producer", self.root / "runner.py")
        self.runner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.runner
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(self.runner)

    def client(self):
        return Client(staged_root=self.root)

    def cli(self):
        return subprocess.run([sys.executable, "-I", "-B", str(self.root / "runner.py"),
                               "run", self.args["request_id"]], capture_output=True, timeout=5, cwd=self.root)

    def read(self, client, args=None):
        return client.lookup(TOOL, self.args if args is None else args)["result"]

    def valid(self, response, status):
        self.assertFalse(response["isError"])
        envelope = response["structuredContent"]
        self.assertEqual(set(envelope), {"schemaVersion", *self.args, "status", "result",
                                         "record_kind", "execution_mode", "review_succeeded"})
        self.assertEqual(envelope["schemaVersion"], 1)
        self.assertIs(type(envelope["schemaVersion"]), int)
        self.assertEqual({key: envelope[key] for key in self.args}, self.args)
        self.assertEqual(envelope["status"], status)
        self.assertEqual(envelope["record_kind"], "staged_test")
        self.assertEqual(envelope["execution_mode"], "mock")
        self.assertIs(envelope["review_succeeded"], status == "succeeded")
        self.assertEqual(json.loads(response["content"][0]["text"]), envelope)
        if status in ("not_started", "incomplete"):
            self.assertIsNone(envelope["result"])
        else:
            self.assertEqual(envelope["result"]["state"], status)
        return envelope

    def invalid(self, response):
        self.assertTrue(response["isError"])
        self.assertNotIn("structuredContent", response)
        self.assertNotIn("PRIVATE_CANARY", json.dumps(response))
        self.assertNotIn(str(self.root), json.dumps(response))

    def test_legacy_root_under_adapter_workspace_uses_its_own_contract(self):
        legacy = self.root / ".staged-test-work" / ".staged-test-legacy"
        legacy.mkdir(parents=True)
        shutil.copytree(self.root / "fixtures", legacy / "fixtures")
        shutil.copyfile(self.request_file, legacy / "request.json")
        with Client(staged_root=legacy) as client:
            client.initialize()
            self.valid(self.read(client), "not_started")

    def test_explicit_missing_inputs_fail_the_requested_suite(self):
        for module, option in (
            ("test_staged_adapter_coupling", "REVMUX_STAGED_COUPLING_DIR"),
            ("test_integration", "REVMUX_MANUAL_RUNNER_DIR"),
            ("test_approved_isolation", "REVMUX_BASELINE_SERVER"),
        ):
            with self.subTest(module=module):
                missing = self.root / "deliberately-missing"
                run = subprocess.run(
                    [sys.executable, "-I", "-B", "-m", "unittest", "discover",
                     "-s", "tests", "-p", module + ".py"],
                    cwd=ROOT, env={**os.environ, option: str(missing)},
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(run.returncode, 0, run.stderr)
                self.assertIn(str(missing), run.stderr)

    def test_same_stdio_process_none_then_new_atomic_result_and_mapping(self):
        before = self.request_file.read_bytes()
        with self.client() as client:
            pid = client.process.pid
            client.initialize()
            tools = client.call("tools/list")["result"]["tools"]
            self.assertEqual([t["name"] for t in tools], [TOOL])
            self.assertEqual(set(tools[0]["inputSchema"]["required"]), set(self.args))
            self.assertFalse(tools[0]["inputSchema"]["additionalProperties"])
            self.valid(self.read(client), "not_started")
            self.assertFalse((self.root / "state").exists())
            process = self.cli()
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(process.stderr, b"")
            envelope = self.valid(self.read(client), "succeeded")
            raw = (self.claim / "result.json").read_bytes()
            self.assertEqual(raw, process.stdout)
            self.assertEqual(envelope["result"], json.loads(raw))
            self.assertEqual({k: type(v) for k, v in envelope["result"].items()},
                             {k: type(v) for k, v in json.loads(raw).items()})
            self.assertEqual(server.encoded(envelope["result"]).encode() + b"\n", raw)
            self.assertEqual(pid, client.process.pid)
            self.assertIsNone(client.process.poll())
        self.assertEqual(self.request_file.read_bytes(), before)

    def test_staged_tool_hidden_from_all_existing_modes_and_no_mode_switch(self):
        for options, count in (({}, 3), ({"approved_only": True}, 2), ({"generated_mock": True}, 4)):
            with self.subTest(options=options), Client(**options) as client:
                client.initialize()
                self.assertEqual(len(client.call("tools/list")["result"]["tools"]), count)
                response = client.call("tools/call", {"name": TOOL, "arguments": self.args,
                    "_meta": {"staged_root": str(self.root), "mode": "staged_test"}})
                self.assertEqual(response["error"]["code"], -32602)
        with self.client() as client:
            client.initialize()
            for name in (*server.TOOL_NAMES, server.GENERATED_TOOL_NAME, "run_review", "write_file"):
                self.assertEqual(client.lookup(name, self.args)["error"]["code"], -32602)

    def test_all_four_pins_and_path_arguments_rejected_before_read(self):
        instance = server.Server(staged_root=self.root)
        instance.handle(INIT)
        instance.handle(READY)
        invalid = [{**self.args, key: "PRIVATE_CANARY"} for key in self.args]
        invalid += [{**self.args, key: str(self.root)} for key in ("path", "root", "project", "command", "env")]
        invalid += [{}, {**self.args, "run_id": 1}]
        with patch.object(instance.staged, "read", side_effect=AssertionError("must not read")):
            for args in invalid:
                self.invalid(instance.handle(request("tools/call", {"name": TOOL, "arguments": args}))["result"])
        with self.client() as client:
            client.initialize()
            for args in invalid:
                self.invalid(self.read(client, args))

    def test_incomplete_and_pending_atomic_link_are_not_success(self):
        with self.client() as client:
            client.initialize()
            self.valid(self.read(client), "not_started")
            original_link = os.link
            seen = []
            def during_publish(src, dst, **kwargs):
                if dst == "result.json":
                    seen.append(self.valid(self.read(client), "incomplete"))
                original_link(src, dst, **kwargs)
                if dst == "result.json":
                    self.invalid(self.read(client))
            with patch.object(self.runner.os, "link", side_effect=during_publish):
                self.runner.run(self.args["request_id"])
            self.assertEqual(len(seen), 1)
            self.valid(self.read(client), "succeeded")

    def test_failed_timeout_incomplete_and_no_findings_keep_verdict_semantics(self):
        for scenario, status, verdict in (("failure", "failed", None), ("timeout", "timed_out", None),
                                          ("incomplete", "failed", None), ("no_findings", "succeeded", "no_findings")):
            with self.subTest(scenario=scenario), self.client() as client:
                client.initialize()
                self.valid(self.read(client), "not_started")
                evidence = self.runner._mock_execute(scenario)
                with patch.object(self.runner, "_mock_execute", return_value=evidence):
                    self.runner.run(self.args["request_id"])
                envelope = self.valid(self.read(client), status)
                self.assertEqual(envelope["result"]["verification_verdict"], verdict)
            shutil.rmtree(self.root / "state")  # Dedicated disposable test root only.

    def test_unverified_status_identity_and_raw_source_or_logs_rejected(self):
        self.assertEqual(self.cli().returncode, 0)
        for filename in ("claim.json", "result.json"):
            path = self.claim / filename
            original = path.read_bytes()
            value = json.loads(original)
            mutations = [{**value, key: "PRIVATE_CANARY"} for key in ("review_id", "task_id", "run_id", "revision")]
            mutations += [{**value, key: "PRIVATE_CANARY"} for key in ("logs", "source", "path", "body")]
            mutations += [{**value, "schema_version": True}, {**value, "execution_mode": "revmux"}]
            if filename == "result.json":
                mutations += [{**value, "verification_verdict": None}, {**value, "finder_reported": 1},
                              {**value, "state": "running"}, {**value, "state": "failed"}]
            with self.client() as client:
                client.initialize()
                for mutation in mutations:
                    path.write_text(json.dumps(mutation))
                    self.invalid(self.read(client))
                path.write_bytes(original)
                self.valid(self.read(client), "succeeded")

    def test_pinned_request_and_patch_changes_rejected(self):
        with self.client() as client:
            client.initialize()
            for path in (self.request_file, self.root / "fixtures/patch.diff", self.root / "fixtures/source.txt"):
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                self.invalid(self.read(client))
                path.write_bytes(original)
            self.valid(self.read(client), "not_started")

    def test_root_replacement_after_startup_rejected_before_any_result(self):
        with self.client() as client:
            client.initialize()
            backup = self.root.with_name(self.root.name + "-moved")
            self.root.rename(backup)
            try:
                shutil.copytree(backup, self.root)
                self.invalid(self.read(client))
            finally:
                shutil.rmtree(self.root)
                backup.rename(self.root)

    def test_observed_state_or_claim_directory_movement_rejected(self):
        self.claim.mkdir(parents=True)
        (self.claim / "claim.json").write_text(json.dumps(self.claim_value))
        for path in (self.root / "state", self.claim):
            with self.subTest(path=path.name), self.client() as client:
                client.initialize()
                self.valid(self.read(client), "incomplete")
                backup = path.with_name(path.name + "-moved")
                path.rename(backup)
                try:
                    self.invalid(self.read(client))
                    shutil.copytree(backup, path)
                    self.invalid(self.read(client))
                finally:
                    if path.exists():
                        shutil.rmtree(path)
                    backup.rename(path)

    def test_symlinks_nonregular_files_oversize_and_partial_json_rejected(self):
        self.assertEqual(self.cli().returncode, 0)
        paths = [self.root / "fixtures", self.root / "state", self.claim, self.request_file,
                 self.root / "fixtures/patch.diff", self.claim / "claim.json", self.claim / "result.json"]
        with self.client() as client:
            client.initialize()
            for path in paths:
                backup = path.with_name(path.name + ".original")
                is_dir = path.is_dir()
                path.rename(backup)
                try:
                    path.symlink_to(backup, target_is_directory=is_dir)
                    self.invalid(self.read(client))
                finally:
                    path.unlink()
                    backup.rename(path)
            path = self.claim / "result.json"
            original = path.read_bytes()
            for raw in (b"x" * 16385, b"{" , b'{"a":1,"a":2}', b"null", b"\xff"):
                path.write_bytes(raw)
                self.invalid(self.read(client))
            path.unlink()
            os.mkfifo(path)
            self.invalid(self.read(client))
            path.unlink()
            path.mkdir()
            self.invalid(self.read(client))
            path.rmdir()
            path.write_bytes(original)
            self.valid(self.read(client), "succeeded")

    def test_terminal_mutation_or_disappearance_cannot_return_stale_success(self):
        self.assertEqual(self.cli().returncode, 0)
        with self.client() as client:
            client.initialize()
            self.valid(self.read(client), "succeeded")
            path = self.claim / "result.json"
            value = json.loads(path.read_bytes())
            path.write_text(json.dumps({**value, "verification_verdict": "no_findings"}))
            self.invalid(self.read(client))
            path.unlink()
            self.invalid(self.read(client))

    def test_startup_rejects_unpinned_root_symlink_and_mode_combinations(self):
        alias = self.root.with_name(self.root.name + "-alias")
        alias.symlink_to(self.root, target_is_directory=True)
        self.addCleanup(alias.unlink)
        cases = [["--staged-test"], ["--staged-test", str(alias)], ["--staged-test", str(ROOT)],
                 ["--staged-test", str(self.root), "--approved-snapshot-only"],
                 ["--offline-generated-mock", "--staged-test", str(self.root)]]
        for args in cases:
            with self.subTest(args=args):
                p = subprocess.run([sys.executable, "-B", str(ROOT / "server.py"), *args], capture_output=True, timeout=5)
                self.assertEqual(p.returncode, 2)
                self.assertEqual(p.stdout, b"")
                self.assertNotIn(str(self.root).encode(), p.stderr)
        self.request_file.write_text(json.dumps({**self.claim_value, "review_id": "other"}))
        p = subprocess.run([sys.executable, "-B", str(ROOT / "server.py"), "--staged-test", str(self.root)],
                           capture_output=True, timeout=5)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, b"")
        with self.assertRaises(ValueError):
            server.Server(staged_root=self.root, approved_only=True)


if __name__ == "__main__":
    unittest.main()
