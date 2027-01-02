"""Offline behavioral tests. Every writable fixture stays under this project."""

import contextlib
import dataclasses
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PROJECT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(PROJECT))
import runner


class RunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = PROJECT / ".test-work"
        cls.scratch.mkdir(mode=0o700, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        cls.scratch.rmdir()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=self.scratch)
        self.root = Path(self.temp.name)
        shutil.copytree(PROJECT / "fixtures", self.root / "fixtures")
        shutil.copyfile(PROJECT / "runner.py", self.root / "runner.py")
        self.patch_root = mock.patch.object(runner, "_ROOT", self.root)
        self.patch_root.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.patch_root.stop)

    @property
    def claim(self):
        return self.root / "state" / runner.REVIEW_ID

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, "-I", "-B", str(self.root / "runner.py"), *args],
                              capture_output=True, text=True, timeout=10, env=env)

    def scenario(self, name):
        evidence = runner._mock_execute(name)
        with mock.patch.object(runner, "_mock_execute", return_value=evidence):
            return runner.run(runner.REVIEW_ID)

    def test_success_round_trip_and_deterministic_output(self):
        result = runner.run(runner.REVIEW_ID)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["verification_verdict"], "confirmed")
        self.assertEqual(result["finder_reported"], 2)
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["result"], result)
        self.assertEqual(result, runner._result_from_evidence(runner._mock_execute()))

    def test_read_only_status_before_run(self):
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["record_state"], "not_started")
        self.assertFalse((self.root / "state").exists())

    def test_unknown_request_has_no_side_effects(self):
        for review_id in ("../outside", "/tmp/command", "", "$(touch anything)", 1):
            with self.subTest(review_id=review_id), self.assertRaisesRegex(runner.RunnerError, "request_not_allowed"):
                runner.run(review_id)
        self.assertFalse((self.root / "state").exists())

    def test_cli_rejects_commands_paths_projects_and_env(self):
        for flag in ("--command", "--path", "--project", "--env", "--scenario", "--timeout"):
            process = self.cli("run", runner.REVIEW_ID, flag, "untrusted")
            self.assertEqual(process.returncode, 2)
            self.assertEqual(process.stdout, "")
        self.assertFalse((self.root / "state").exists())

    def test_cli_only_allows_fixed_id_and_operations(self):
        for args in ([], ["run"], ["run", "unknown"], ["daemon", runner.REVIEW_ID], ["reset", runner.REVIEW_ID]):
            process = self.cli(*args)
            self.assertEqual(process.returncode, 2)
            self.assertEqual(process.stdout, "")

    def test_cli_run_result_and_duplicate_exit_codes(self):
        first = self.cli("run", runner.REVIEW_ID)
        read = self.cli("result", runner.REVIEW_ID)
        second = self.cli("run", runner.REVIEW_ID)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(first.stdout, read.stdout)
        self.assertEqual(second.returncode, 3)
        self.assertEqual(json.loads(second.stderr), {"error": "duplicate_request"})

    def test_environment_cannot_select_project_or_scenario(self):
        process = self.cli("run", runner.REVIEW_ID,
                           env={"REVMUX_COMMAND": "untrusted", "REVMUX_PROJECT": "/untrusted",
                                "REVMUX_SCENARIO": "timeout", "REVMUX_STATE_DIR": "/untrusted",
                                "PYTHONPATH": "/untrusted", "HOME": "/untrusted"})
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(json.loads(process.stdout)["state"], "succeeded")
        self.assertTrue(self.claim.is_dir())

    def test_both_fixture_hashes_are_pinned_before_claim(self):
        for filename in ("source.txt", "patch.diff"):
            path = self.root / "fixtures" / filename
            original = path.read_bytes()
            path.write_bytes(original + b"tampered\n")
            with self.subTest(filename=filename), self.assertRaisesRegex(runner.RunnerError, "fixture_hash_mismatch"):
                runner.run(runner.REVIEW_ID)
            self.assertFalse((self.root / "state").exists())
            path.write_bytes(original)

    def test_fixture_hashes_checked_again_when_reading(self):
        runner.run(runner.REVIEW_ID)
        (self.root / "fixtures" / "patch.diff").write_bytes(b"changed")
        with self.assertRaisesRegex(runner.RunnerError, "fixture_hash_mismatch"):
            runner.inspect(runner.REVIEW_ID)

    def test_missing_fixture_is_not_success(self):
        (self.root / "fixtures" / "patch.diff").unlink()
        process = self.cli("run", runner.REVIEW_ID)
        self.assertEqual(process.returncode, 2)
        self.assertFalse((self.root / "state").exists())

    def test_no_findings_requires_all_reports(self):
        result = self.scenario("no_findings")
        self.assertEqual((result["state"], result["verification_verdict"], result["finder_reported"]),
                         ("succeeded", "no_findings", 2))

    def test_failure_records_terminal_and_preserves_claim(self):
        result = self.scenario("failure")
        self.assertEqual((result["state"], result["verification_verdict"], result["finder_reported"]),
                         ("failed", None, 1))
        with self.assertRaisesRegex(runner.RunnerError, "duplicate_request"):
            runner.run(runner.REVIEW_ID)
        self.assertEqual(self.cli("result", runner.REVIEW_ID).returncode, 1)

    def test_timeout_records_terminal_without_real_wait(self):
        result = self.scenario("timeout")
        self.assertEqual((result["state"], result["verification_verdict"], result["finder_reported"]),
                         ("timed_out", None, 1))
        self.assertEqual(self.cli("result", runner.REVIEW_ID).returncode, 124)
        with self.assertRaisesRegex(runner.RunnerError, "duplicate_request"):
            runner.run(runner.REVIEW_ID)

    def test_incomplete_mock_is_failed(self):
        result = self.scenario("incomplete")
        self.assertEqual(result["state"], "failed")
        self.assertIsNone(result["verification_verdict"])

    def test_aggregation_verification_and_unique_reports_required(self):
        evidence = runner._mock_execute()
        alterations = [dict(aggregated=False), dict(verified=False), dict(verdict=None),
                       dict(finder_ids=("finder-a", "finder-a")),
                       dict(finder_ids=("finder-a", "untrusted")),
                       dict(verifier_finding_ids=()), dict(verdict="no_findings"),
                       dict(terminal="running")]
        for alteration in alterations:
            with self.subTest(alteration=alteration):
                result = runner._result_from_evidence(dataclasses.replace(evidence, **alteration))
                self.assertEqual(result["state"], "failed")
                self.assertIsNone(result["verification_verdict"])

    def test_unexpected_mock_exception_records_failed(self):
        with mock.patch.object(runner, "_mock_execute", side_effect=RuntimeError("synthetic")):
            result = runner.run(runner.REVIEW_ID)
        self.assertEqual(result["state"], "failed")
        self.assertIsNone(result["verification_verdict"])

    def test_concurrent_process_claim_has_exactly_one_winner(self):
        command = [sys.executable, "-I", "-B", str(self.root / "runner.py"), "run", runner.REVIEW_ID]
        processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(8)]
        try:
            outputs = [process.communicate(timeout=10) for process in processes]
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        self.assertEqual(sorted(process.returncode for process in processes), [0] + [3] * 7, outputs)
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["result"]["state"], "succeeded")
        self.assertEqual(sorted(path.name for path in self.claim.iterdir()), ["claim.json", "result.json"])

    def test_claim_only_is_incomplete_and_never_retried(self):
        self.claim.mkdir(parents=True)
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["record_state"], "incomplete")
        self.assertEqual(self.cli("status", runner.REVIEW_ID).returncode, 4)
        self.assertNotEqual(self.cli("result", runner.REVIEW_ID).returncode, 0)
        with self.assertRaisesRegex(runner.RunnerError, "duplicate_request"):
            runner.run(runner.REVIEW_ID)

    def test_interruption_during_execution_leaves_incomplete(self):
        with mock.patch.object(runner, "_mock_execute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                runner.run(runner.REVIEW_ID)
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["record_state"], "incomplete")
        self.assertFalse((self.claim / "result.json").exists())

    def test_result_publication_failure_is_not_reported_as_success(self):
        actual = runner._publish
        def fail_result(fd, name, value):
            if name == "result.json":
                raise OSError("simulated storage failure")
            actual(fd, name, value)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(runner, "_publish", side_effect=fail_result), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = runner.main(["run", runner.REVIEW_ID])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["record_state"], "incomplete")

    def test_atomic_publication_exposes_only_complete_json(self):
        observations = []
        actual = os.link
        def observe(src, dst, **kwargs):
            directory_fd = kwargs["dst_dir_fd"]
            with self.assertRaises(FileNotFoundError):
                os.stat(dst, dir_fd=directory_fd)
            pending = runner._decode(runner._read(kwargs["src_dir_fd"], src))
            observations.append((dst, pending))
            return actual(src, dst, **kwargs)
        with mock.patch.object(runner.os, "link", side_effect=observe):
            result = runner.run(runner.REVIEW_ID)
        self.assertEqual([name for name, _ in observations], ["claim.json", "result.json"])
        self.assertEqual(observations[-1][1], result)

    def test_publication_never_overwrites_existing_result(self):
        result = runner.run(runner.REVIEW_ID)
        previous = (self.claim / "result.json").read_bytes()
        with runner._directory(str(self.claim)) as fd:
            with self.assertRaises(FileExistsError):
                runner._publish(fd, "result.json", {"tampered": True})
        self.assertEqual((self.claim / "result.json").read_bytes(), previous)
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["result"], result)

    def test_partial_or_duplicate_key_json_never_displayed(self):
        runner.run(runner.REVIEW_ID)
        for data in (b'{"state":', b'{"state":"failed","state":"succeeded"}', b'null'):
            (self.claim / "result.json").write_bytes(data)
            process = self.cli("result", runner.REVIEW_ID)
            self.assertEqual(process.returncode, 2)
            self.assertEqual(process.stdout, "")

    def test_every_identity_field_and_result_shape_checked(self):
        good = runner.run(runner.REVIEW_ID)
        for key in runner._IDENTITY:
            bad = dict(good)
            bad[key] = True if type(bad[key]) is int else "incorrect"
            with self.subTest(key=key), self.assertRaises(runner.RunnerError):
                runner.validate_result(bad)
        for key in good:
            bad = dict(good)
            del bad[key]
            with self.subTest(missing=key), self.assertRaises(runner.RunnerError):
                runner.validate_result(bad)
        with self.assertRaises(runner.RunnerError):
            runner.validate_result({**good, "command": "untrusted"})

    def test_result_state_count_and_verdict_invariants(self):
        good = runner._result_from_evidence(runner._mock_execute())
        for changes in ({"finder_reported": 1}, {"finder_reported": True}, {"finder_reported": -1},
                        {"finder_reported": 3}, {"verification_verdict": None},
                        {"state": "failed"}, {"state": "timed_out"}, {"state": "running"}):
            with self.subTest(changes=changes), self.assertRaises(runner.RunnerError):
                runner.validate_result({**good, **changes})

    def test_claim_identity_mismatch_hides_result(self):
        runner.run(runner.REVIEW_ID)
        claim = dict(runner._CLAIM)
        claim["source_sha256"] = "0" * 64
        (self.claim / "claim.json").write_bytes(runner._canonical(claim))
        with self.assertRaisesRegex(runner.RunnerError, "claim_identity_mismatch"):
            runner.inspect(runner.REVIEW_ID)

    def test_symlinked_state_directory_rejected(self):
        other = self.root / "other"
        other.mkdir()
        (self.root / "state").symlink_to(other, target_is_directory=True)
        self.assertEqual(self.cli("run", runner.REVIEW_ID).returncode, 2)
        self.assertEqual(list(other.iterdir()), [])

    def test_symlinked_fixture_rejected(self):
        fixture = self.root / "fixtures" / "source.txt"
        fixture.rename(self.root / "other.txt")
        fixture.symlink_to(self.root / "other.txt")
        self.assertEqual(self.cli("run", runner.REVIEW_ID).returncode, 2)
        self.assertFalse((self.root / "state").exists())

    def test_symlinked_result_rejected(self):
        runner.run(runner.REVIEW_ID)
        result = self.claim / "result.json"
        result.rename(self.root / "other.json")
        result.symlink_to(self.root / "other.json")
        process = self.cli("result", runner.REVIEW_ID)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")

    def test_hardlinked_fixture_rejected(self):
        os.link(self.root / "fixtures" / "source.txt", self.root / "alias.txt")
        with self.assertRaisesRegex(runner.RunnerError, "unsafe_file_link"):
            runner.run(runner.REVIEW_ID)

    def test_group_writable_fixture_rejected(self):
        (self.root / "fixtures" / "source.txt").chmod(0o666)
        with self.assertRaisesRegex(runner.RunnerError, "unsafe_local_file"):
            runner.run(runner.REVIEW_ID)

    def test_oversize_and_special_file_rejected(self):
        fixture = self.root / "fixtures" / "source.txt"
        fixture.write_bytes(b"x" * 17000)
        with self.assertRaisesRegex(runner.RunnerError, "file_too_large"):
            runner.run(runner.REVIEW_ID)
        fixture.unlink()
        os.mkfifo(fixture, 0o600)
        process = self.cli("run", runner.REVIEW_ID)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")

    def test_crash_after_link_with_temp_alias_is_rejected(self):
        runner.run(runner.REVIEW_ID)
        os.link(self.claim / "result.json", self.claim / ".pending-crash-simulation")
        process = self.cli("result", runner.REVIEW_ID)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertEqual(self.cli("run", runner.REVIEW_ID).returncode, 3)

    def test_final_directory_sync_failure_never_publishes_success(self):
        actual = os.fsync
        observations = []
        result = self.claim / "result.json"

        def fail_result_sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and result.exists() and result.stat().st_nlink == 1:
                observations.append(self.cli("status", runner.REVIEW_ID))
                raise OSError("simulated directory sync failure")
            actual(fd)

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(runner.os, "fsync", side_effect=fail_result_sync), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = runner.main(["run", runner.REVIEW_ID])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(json.loads(stderr.getvalue()), {"error": "local_io_error"})
        self.assertEqual(len(observations), 1)
        for status in (observations[0], self.cli("status", runner.REVIEW_ID)):
            with self.subTest(status=status.stdout):
                self.assertEqual(status.returncode, 4)
                self.assertEqual(json.loads(status.stdout)["record_state"], "incomplete")
        self.assertEqual(self.cli("result", runner.REVIEW_ID).returncode, 2)
        self.assertEqual(self.cli("run", runner.REVIEW_ID).returncode, 3)
        self.assertEqual([p.name for p in self.claim.iterdir()], ["claim.json"])

    def test_failure_syncing_marker_removal_withdraws_locked_result(self):
        actual = os.fsync
        result = self.claim / "result.json"
        observations = []

        def fail_marker_sync(fd):
            if (stat.S_ISDIR(os.fstat(fd).st_mode) and result.exists()
                    and not (self.claim / ".result-pending").exists()):
                observations.append(self.cli("status", runner.REVIEW_ID))
                raise OSError("cannot persist marker removal")
            actual(fd)

        with mock.patch.object(runner.os, "fsync", side_effect=fail_marker_sync):
            with self.assertRaisesRegex(OSError, "cannot persist marker removal"):
                runner.run(runner.REVIEW_ID)
        self.assertEqual(len(observations), 1)
        self.assertEqual(json.loads(observations[0].stdout)["record_state"], "incomplete")
        self.assertFalse(result.exists())
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["record_state"], "incomplete")
        self.assertEqual(self.cli("run", runner.REVIEW_ID).returncode, 3)

    def test_failed_sync_does_not_unlink_a_replacement(self):
        actual = os.fsync
        result = self.claim / "result.json"

        def replace_before_failure(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and result.exists():
                replacement = self.claim / "replacement"
                replacement.write_bytes(b"independent save")
                os.replace(replacement, result)
                raise OSError("simulated directory sync failure")
            actual(fd)

        with mock.patch.object(runner.os, "fsync", side_effect=replace_before_failure):
            with self.assertRaises(OSError):
                runner.run(runner.REVIEW_ID)
        self.assertEqual(result.read_bytes(), b"independent save")
        self.assertEqual(self.cli("result", runner.REVIEW_ID).returncode, 2)
        self.assertEqual(self.cli("run", runner.REVIEW_ID).returncode, 3)

    def test_fsync_failure_before_publication_leaves_no_terminal(self):
        actual = os.fsync
        def fail_file_sync(fd):
            import stat
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("simulated file sync failure")
            actual(fd)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(runner.os, "fsync", side_effect=fail_file_sync), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = runner.main(["run", runner.REVIEW_ID])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(list(self.claim.iterdir()), [])
        self.assertEqual(runner.inspect(runner.REVIEW_ID)["record_state"], "incomplete")

    def test_static_examples_match_pinned_runtime_contract(self):
        for filename, scenario in (("succeeded", "confirmed"), ("no-findings", "no_findings"),
                                   ("failed", "failure"), ("timed-out", "timeout")):
            value = json.loads((PROJECT / "examples" / (filename + ".json")).read_text())
            with self.subTest(filename=filename):
                self.assertEqual(runner.validate_result(value),
                                 runner._result_from_evidence(runner._mock_execute(scenario)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
