"""Offline generated results: same stdio process before and after publication."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_server import server, INIT, READY, lookup
from test_stdio import Client
from test_integration import PINS, fingerprint

ROOT = Path(__file__).resolve().parents[1]
PRODUCER = ROOT.parent / "revmux-manual-runner"
TOOL = "get_generated_mock_result"


class GeneratedMockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.producer_before = fingerprint(PRODUCER)
        cls.inputs = {name: (PRODUCER / name).read_bytes() for name in PINS}
        for name, digest in PINS.items():
            assert hashlib.sha256(cls.inputs[name]).hexdigest() == digest, name
        schema = json.loads(cls.inputs["contract.schema.json"])
        cls.expected = {key: schema["properties"][key]["const"]
                        for key in ("review_id", "task_id", "run_id", "revision")}
        assert hashlib.sha256(cls.inputs["fixtures/patch.diff"]).hexdigest() == cls.expected["revision"]
        cls.args = {key: cls.expected[key] for key in ("task_id", "run_id")}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".generated-", dir=ROOT)
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.consumer = self.workspace / "revmux-results-mcp"
        self.producer = self.workspace / "revmux-manual-runner"
        (self.consumer / "fixtures").mkdir(parents=True)
        (self.producer / "fixtures").mkdir(parents=True)
        (self.consumer / "server.py").write_bytes((ROOT / "server.py").read_bytes())
        for name in ("approved-result.json", "mock-result.json"):
            (self.consumer / "fixtures" / name).write_bytes((ROOT / "fixtures" / name).read_bytes())
        for name, data in self.inputs.items():
            (self.producer / name).write_bytes(data)
        self.claim = self.producer / "state" / self.expected["review_id"]
        spec = importlib.util.spec_from_file_location("generated_test_runner", self.producer / "runner.py")
        self.runner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.runner
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(self.runner)

    def tearDown(self):
        self.assertEqual(fingerprint(PRODUCER), self.producer_before)

    def client(self, enabled=True):
        return Client(self.consumer / "server.py", generated_mock=enabled)

    def read(self, client):
        return client.lookup(TOOL, self.args)["result"]

    def cli(self):
        return subprocess.run([sys.executable, "-I", "-B", str(self.producer / "runner.py"),
                               "run", self.expected["review_id"]],
                              capture_output=True, timeout=5, cwd=self.producer)

    def assert_observation(self, response, state, succeeded=False):
        self.assertFalse(response["isError"])
        data = response["structuredContent"]
        self.assertEqual(data["record_kind"], "generated_mock")
        self.assertEqual(data["record_state"], state)
        self.assertIs(data["review_succeeded"], succeeded)
        self.assertEqual({key: data[key] for key in self.expected}, self.expected)
        self.assertEqual(data["execution_mode"], "mock")
        self.assertEqual(json.loads(response["content"][0]["text"]), data)
        if state != "terminal":
            self.assertIsNone(data["result"])
        return data

    def assert_invalid(self, response):
        self.assertTrue(response["isError"])
        self.assertNotIn("structuredContent", response)
        self.assertNotIn(str(self.workspace), json.dumps(response))
        self.assertNotIn("PRIVATE_CANARY", json.dumps(response))

    def test_same_stdio_process_observes_cli_publication_without_fixture_replacement(self):
        snapshots_before = fingerprint(self.consumer)
        with self.client() as client:
            pid = client.process.pid
            client.initialize()
            names = [t["name"] for t in client.call("tools/list")["result"]["tools"]]
            self.assertEqual(names, [*server.TOOL_NAMES, TOOL])
            self.assert_observation(self.read(client), "not_started")
            self.assertFalse((self.producer / "state").exists())
            completed = self.cli()
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stderr, b"")
            data = self.assert_observation(self.read(client), "terminal", True)
            generated = (self.claim / "result.json").read_bytes()
            self.assertEqual(generated, completed.stdout)
            self.assertEqual(data["result"], json.loads(generated))
            self.assertEqual({k: type(v) for k, v in data["result"].items()},
                             {k: type(v) for k, v in json.loads(generated).items()})
            self.assertEqual(server.encoded(data["result"]).encode() + b"\n", generated)
            self.assertEqual(client.process.pid, pid)
            self.assertIsNone(client.process.poll())
            frozen = client.lookup("get_mock_review_result", self.args)["result"]["structuredContent"]
            self.assertEqual(frozen["record_kind"], "manual_runner_mock_fixture")
            actual = client.lookup()["result"]["structuredContent"]
            self.assertEqual(actual["run_id"], "01")
        self.assertEqual(fingerprint(self.consumer), snapshots_before)

    def test_default_mode_never_exposes_or_reads_generated_results(self):
        with self.client(enabled=False) as client:
            client.initialize()
            self.assertEqual(len(client.call("tools/list")["result"]["tools"]), 3)
            self.assertEqual(client.lookup(TOOL, self.args)["error"]["code"], -32602)
        with patch.object(server, "read_generated_mock", side_effect=AssertionError("must not read")):
            instance = server.Server()
            instance.handle(INIT)
            instance.handle(READY)
            self.assertEqual(instance.handle(lookup(self.args, TOOL))["error"]["code"], -32602)
        self.assertFalse((self.producer / "state").exists())

    def test_symlink_entrypoint_keeps_canonical_fixed_sibling(self):
        alias = self.workspace / "compat-server.py"
        alias.symlink_to(self.consumer / "server.py")
        with Client(alias, generated_mock=True) as client:
            client.initialize()
            self.assert_observation(self.read(client), "not_started")
            self.assertEqual(self.cli().returncode, 0)
            self.assert_observation(self.read(client), "terminal", True)

    def test_generated_reader_opens_only_read_only_and_changes_no_files(self):
        self.assertEqual(self.cli().returncode, 0)
        before = fingerprint(self.workspace)
        original_open = os.open
        opened = []
        def checked_open(path, flags, *args, **kwargs):
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            opened.append(path)
            return original_open(path, flags, *args, **kwargs)
        with patch.object(server, "GENERATED_PARENT", self.workspace), patch.object(server.os, "open", side_effect=checked_open):
            observation, stamp = server.read_generated_mock()
        self.assertTrue(observation["review_succeeded"])
        self.assertIsNotNone(stamp)
        self.assertEqual(opened, [self.workspace, "revmux-manual-runner", "runner.py", "contract.schema.json",
                                  "fixtures", "source.txt", "patch.diff", "state", self.expected["review_id"],
                                  "claim.json", "result.json", "claim.json"])
        self.assertEqual(fingerprint(self.workspace), before)

    def test_wrong_ids_and_arbitrary_inputs_rejected_before_read(self):
        instance = server.Server(generated_mock=True)
        instance.handle(INIT)
        instance.handle(READY)
        with patch.object(server, "read_generated_mock", side_effect=AssertionError("must not read")):
            for args in ({**self.args, "run_id": "01"}, {**self.args, "task_id": "other"},
                         {**self.args, "run_id": "../PRIVATE_CANARY"}, {},
                         *({**self.args, key: "PRIVATE_CANARY"} for key in ("path", "project", "command", "env"))):
                with self.subTest(args=args):
                    self.assertTrue(instance.handle(lookup(args, TOOL))["result"]["isError"])
        with self.client() as client:
            client.initialize()
            self.assert_invalid(client.lookup(TOOL, {**self.args, "path": "/PRIVATE_CANARY"})["result"])
            self.assert_invalid(client.lookup(TOOL, {**self.args, "run_id": "01"})["result"])
        for extra in (["--path", str(self.producer)], ["--env", "x"], ["--project", "x"]):
            p = subprocess.run([sys.executable, "-B", str(self.consumer / "server.py"),
                                "--offline-generated-mock", *extra], capture_output=True, timeout=5)
            self.assertEqual(p.returncode, 2)
            self.assertEqual(p.stdout, b"")

    def test_claim_and_atomic_publish_do_not_expose_pending_success(self):
        observations = []
        with self.client() as client:
            client.initialize()
            self.assert_observation(self.read(client), "not_started")
            original_link = os.link
            def checked_link(src, dst, **kwargs):
                if dst == "result.json":
                    observations.append(self.assert_observation(self.read(client), "incomplete"))
                original_link(src, dst, **kwargs)
                if dst == "result.json":
                    # Final name is linked but pending alias still exists (nlink=2).
                    self.assert_invalid(self.read(client))
            with patch.object(self.runner.os, "link", side_effect=checked_link):
                self.runner.run(self.expected["review_id"])
            self.assertEqual(len(observations), 1)
            self.assert_observation(self.read(client), "terminal", True)

    def test_writer_exit_before_directory_sync_stays_incomplete(self):
        # Exit without exception unwinding, releasing the writer's flock.
        script = """
import os, runpy, stat
from pathlib import Path
runner = runpy.run_path("runner.py")
result = Path("state") / runner["REVIEW_ID"] / "result.json"
sync = os.fsync
def interrupt(fd):
    if stat.S_ISDIR(os.fstat(fd).st_mode) and result.exists() and result.stat().st_nlink == 1:
        os._exit(91)
    sync(fd)
os.fsync = interrupt
runner["run"](runner["REVIEW_ID"])
"""
        writer = subprocess.run([sys.executable, "-I", "-B", "-c", script],
                                cwd=self.producer, capture_output=True, timeout=5)
        self.assertEqual(writer.returncode, 91, writer.stderr)
        self.assertEqual((self.claim / "result.json").stat().st_nlink, 1)
        with self.subTest(reader="MCP"), self.client() as client:
            client.initialize()
            self.assert_observation(self.read(client), "incomplete")
        for command, code in (("status", 4), ("result", 2)):
            with self.subTest(reader=command):
                observed = subprocess.run([sys.executable, "-I", "-B", "runner.py",
                                           command, self.expected["review_id"]],
                                          cwd=self.producer, capture_output=True, timeout=5)
                self.assertEqual(observed.returncode, code)
                if command == "status":
                    self.assertEqual(json.loads(observed.stdout)["record_state"], "incomplete")
                else:
                    self.assertEqual(observed.stdout, b"")
        self.assertEqual(self.cli().returncode, 3)

    def test_unsynced_result_is_never_a_terminal_observation(self):
        actual = os.fsync
        observed = []
        result = self.claim / "result.json"
        with self.client() as client:
            client.initialize()
            self.assert_observation(self.read(client), "not_started")

            def fail_result_sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode) and result.exists() and result.stat().st_nlink == 1:
                    observed.append(self.read(client))
                    raise OSError("simulated directory sync failure")
                actual(fd)

            with patch.object(self.runner.os, "fsync", side_effect=fail_result_sync):
                with self.assertRaises(OSError):
                    self.runner.run(self.expected["review_id"])
            self.assertEqual(len(observed), 1)
            for when, response in (("during", observed[0]), ("after", self.read(client))):
                with self.subTest(when=when):
                    self.assert_observation(response, "incomplete")

    def test_failure_timeout_and_missing_finder_return_false_success_flag(self):
        for scenario, terminal in (("failure", "failed"), ("timeout", "timed_out"), ("incomplete", "failed")):
            with self.subTest(scenario=scenario), self.client() as client:
                client.initialize()
                self.assert_observation(self.read(client), "not_started")
                evidence = self.runner._mock_execute(scenario)
                with patch.object(self.runner, "_mock_execute", return_value=evidence):
                    self.runner.run(self.expected["review_id"])
                data = self.assert_observation(self.read(client), "terminal")
                self.assertEqual(data["result"]["state"], terminal)
                self.assertIsNone(data["result"]["verification_verdict"])
                self.assertEqual(data["result"]["finder_reported"], 1)
            shutil.rmtree(self.producer / "state")  # Only this test's disposable copy.

    def test_interruption_and_missing_claim_remain_incomplete(self):
        with self.client() as client:
            client.initialize()
            with patch.object(self.runner, "_mock_execute", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.runner.run(self.expected["review_id"])
            self.assert_observation(self.read(client), "incomplete")
            self.assertFalse((self.claim / "result.json").exists())
            (self.claim / "claim.json").unlink()
            # A stray result cannot make an absent claim successful.
            (self.claim / "result.json").write_bytes((ROOT / "fixtures/mock-result.json").read_bytes())
            self.assert_observation(self.read(client), "incomplete")

    def test_no_findings_is_generated_data_distinct_from_frozen_snapshot(self):
        with self.client() as client:
            client.initialize()
            self.assert_observation(self.read(client), "not_started")
            evidence = self.runner._mock_execute("no_findings")
            with patch.object(self.runner, "_mock_execute", return_value=evidence):
                self.runner.run(self.expected["review_id"])
            generated = self.assert_observation(self.read(client), "terminal", True)
            self.assertEqual(generated["result"]["verification_verdict"], "no_findings")
            frozen = client.lookup("get_mock_review_result", self.args)["result"]["structuredContent"]
            self.assertEqual(frozen["result"]["verification_verdict"], "confirmed")

    def test_claim_identity_types_extra_keys_and_result_mismatches_rejected(self):
        self.assertEqual(self.cli().returncode, 0)
        for name in ("claim.json", "result.json"):
            path = self.claim / name
            original = path.read_bytes()
            record = json.loads(original)
            mutations = [dict(record, **{key: "PRIVATE_CANARY"}) for key in self.expected]
            mutations += [dict(record, schema_version=True), dict(record, execution_mode="real"),
                          dict(record, finder_expected=True), dict(record, extra="PRIVATE_CANARY")]
            missing = dict(record)
            del missing["revision"]
            mutations.append(missing)
            if name == "claim.json":
                mutations.append(dict(record, source_sha256="0" * 64))
            else:
                mutations += [dict(record, finder_reported=1), dict(record, state="failed"),
                              dict(record, verification_verdict=None)]
            with self.client() as client:
                client.initialize()
                for value in mutations:
                    with self.subTest(file=name, value=value):
                        path.write_text(json.dumps(value))
                        self.assert_invalid(self.read(client))
                path.write_bytes(original)
                self.assert_observation(self.read(client), "terminal", True)

    def test_changed_pinned_producer_code_schema_source_and_patch_rejected(self):
        self.assertEqual(self.cli().returncode, 0)
        with self.client() as client:
            client.initialize()
            for name, original in self.inputs.items():
                with self.subTest(file=name):
                    (self.producer / name).write_bytes(original + b" ")
                    self.assert_invalid(self.read(client))
                    (self.producer / name).write_bytes(original)
            self.assert_observation(self.read(client), "terminal", True)

    def test_terminal_tampering_or_removal_never_returns_stale_success(self):
        self.assertEqual(self.cli().returncode, 0)
        with self.client() as client:
            client.initialize()
            self.assert_observation(self.read(client), "terminal", True)
            path = self.claim / "result.json"
            record = json.loads(path.read_bytes())
            path.write_text(json.dumps(dict(record, verification_verdict="no_findings")))
            self.assert_invalid(self.read(client))  # Valid contract, changed committed bytes.
            path.unlink()
            self.assert_invalid(self.read(client))

    def test_oversize_partial_duplicate_and_non_json_records_rejected(self):
        self.assertEqual(self.cli().returncode, 0)
        for name in ("claim.json", "result.json"):
            path = self.claim / name
            original = path.read_bytes()
            with self.client() as client:
                client.initialize()
                for raw in (b"x" * 16385, b'{"state":', b'{"a":1,"a":2}', b"null", b'\xff', b'{"a":NaN}'):
                    with self.subTest(file=name, size=len(raw)):
                        path.write_bytes(raw)
                        self.assert_invalid(self.read(client))
                path.write_bytes(original)

    def test_symlink_directories_files_hardlinks_fifo_and_directory_files_rejected(self):
        self.assertEqual(self.cli().returncode, 0)
        targets = [self.producer, self.producer / "fixtures", self.producer / "state", self.claim,
                   self.producer / "runner.py", self.producer / "fixtures/patch.diff",
                   self.claim / "claim.json", self.claim / "result.json"]
        with self.client() as client:
            client.initialize()
            for path in targets:
                backup = path.with_name(path.name + ".original")
                directory = path.is_dir()
                path.rename(backup)
                try:
                    path.symlink_to(backup, target_is_directory=directory)
                    with self.subTest(symlink=str(path.relative_to(self.workspace))):
                        self.assert_invalid(self.read(client))
                finally:
                    path.unlink()
                    backup.rename(path)
            path = self.claim / "result.json"
            alias = self.claim / "alias"
            os.link(path, alias)
            self.assert_invalid(self.read(client))
            alias.unlink()
            raw = path.read_bytes()
            path.unlink()
            os.mkfifo(path)
            self.assert_invalid(self.read(client))
            path.unlink()
            path.mkdir()
            self.assert_invalid(self.read(client))
            path.rmdir()
            path.write_bytes(raw)
            self.assert_observation(self.read(client), "terminal", True)

    def test_owner_and_write_permissions_checks_without_chown_or_chmod(self):
        # Simulate forbidden metadata; do not change any filesystem permissions.
        base = dict(st_mode=stat.S_IFREG | 0o600, st_uid=os.getuid(), st_nlink=1, st_size=310)
        server.check_generated_metadata(SimpleNamespace(**base))
        for changed in ({"st_uid": -1}, {"st_mode": stat.S_IFREG | 0o620},
                        {"st_mode": stat.S_IFREG | 0o602}, {"st_nlink": 2},
                        {"st_size": 16385}, {"st_mode": stat.S_IFIFO | 0o600}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                server.check_generated_metadata(SimpleNamespace(**{**base, **changed}))
        for changed in ({"st_uid": -1}, {"st_mode": stat.S_IFDIR | 0o770}):
            data = {**base, "st_mode": stat.S_IFDIR | 0o700, **changed}
            with self.subTest(directory=changed), self.assertRaises(ValueError):
                server.check_generated_metadata(SimpleNamespace(**data), directory=True)

    def test_file_replacement_during_read_rejected(self):
        self.assertEqual(self.cli().returncode, 0)
        path = self.claim / "result.json"
        real_read = os.read
        replaced = False
        def raced_read(fd, size):
            nonlocal replaced
            raw = real_read(fd, size)
            if raw and not replaced:
                replaced = True
                replacement = self.claim / "replacement.json"
                replacement.write_bytes(raw)
                replacement.replace(path)
            return raw
        directory = os.open(self.claim, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with patch.object(server.os, "read", side_effect=raced_read), self.assertRaises(ValueError):
                server.read_generated_file(directory, "result.json")
        finally:
            os.close(directory)


if __name__ == "__main__":
    unittest.main()
