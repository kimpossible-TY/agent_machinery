import os
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "omb-github-merge-gate"
LOADER = importlib.machinery.SourceFileLoader("omb_github_merge_gate", str(SCRIPT))
GATE = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(GATE)


class GitHubMergeGateTests(IsolatedRunnerTestCase):
    def setUp(self):
        self.candidate = GATE.Candidate("a" * 40, "b" * 40, "c" * 40)
        self.digest = "d" * 64

    def test_resolver_requires_same_repo_owner_and_live_main(self):
        metadata = {
            "state": "open",
            "draft": False,
            "user": {"login": GATE.OWNER},
            "base": {"ref": "main", "sha": self.candidate.base, "repo": {"full_name": GATE.REPOSITORY}},
            "head": {"sha": self.candidate.head, "repo": {"full_name": GATE.REPOSITORY}},
            "merge_commit_sha": self.candidate.merge,
        }
        main = {"object": {"sha": self.candidate.base}}
        with patch.object(GATE, "github", side_effect=[metadata, main]):
            self.assertEqual(GATE.resolve_candidate(31), self.candidate)
        for change in ({"draft": True}, {"user": {"login": "other-owner"}},
                       {"head": {"repo": {"full_name": "other-fork/agent_machinery"}}}):
            with self.subTest(change=change), patch.object(GATE, "github", return_value={**metadata, **change}):
                with self.assertRaises(GATE.GateError):
                    GATE.resolve_candidate(31)
        with patch.object(GATE, "github", side_effect=[metadata, {"object": {"sha": "e" * 40}}]):
            with self.assertRaisesRegex(GATE.GateError, "main advanced"):
                GATE.resolve_candidate(31)

    def test_success_requires_exact_runner_evidence(self):
        summary = {
            "state": "DONE",
            "run_id": "merge-run",
            "verification_plan": {"stage": "merge"},
            "gate_summary": {"passed": True},
            "merge_candidate": {
                "candidate_sha": self.candidate.merge,
                "base_sha": self.candidate.base,
                "policy_sha256": self.digest,
            },
        }

        def verify(state, code):
            output = subprocess.CompletedProcess([], code, json.dumps(state), "")
            with patch.object(GATE, "command", return_value=output):
                return GATE.verify(Path("/runtime"), Path("/state"), Path("/candidate"),
                                   self.candidate, self.digest)[0]

        self.assertEqual(verify(summary, 0), "success")
        required = {"stage": "merge", "verification_specs": [
            {"role": "dogfood-eater", "strategy": "gui-external"}]}
        with self.assertRaisesRegex(GATE.GateError, "GUI evidence"):
            verify({**summary, "verification_plan": required}, 0)
        self.assertEqual(verify({**summary, "state": "BLOCKED"}, 1), "failure")
        for altered, code in (
            ({**summary, "verification_plan": {"stage": "slice"}}, 0),
            ({**summary, "state": "VERIFYING"}, 0),
            ({**summary, "gate_summary": {"passed": False}}, 0),
            ({**summary, "merge_candidate": {"candidate_sha": self.candidate.merge}}, 0),
            (summary, 1),
        ):
            with self.subTest(altered=altered, code=code), self.assertRaises(GATE.GateError):
                verify(altered, code)

    def test_moved_candidate_prevents_status_publication(self):
        moved = GATE.Candidate(self.candidate.base, "e" * 40, "f" * 40)
        with patch.object(GATE, "resolve_candidate", return_value=moved), patch.object(GATE, "github") as github:
            with self.assertRaisesRegex(GATE.GateError, "moved"):
                GATE.publish(31, self.candidate, "success", "test-run", Path("/state"))
        github.assert_not_called()

    def test_main_holds_admission_fence_across_fetch_verify_and_publish(self):
        import fcntl
        import os
        from contextlib import contextmanager
        from omb_runner import state_machine as sm
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = root / "runtime"
            script = runtime / "runner" / "bin" / "omb-github-merge-gate"
            script.parent.mkdir(parents=True)
            (runtime / "runner" / "src").symlink_to(
                Path(__file__).resolve().parents[1] / "src", target_is_directory=True)
            vm = root / "vm"
            (vm / "locks").mkdir(parents=True)
            lock = vm / "locks" / "admission.lock"
            events = []

            def assert_fenced(label):
                self.assertTrue(lock.is_file(), f"{label} ran before admission created lock")
                fd = os.open(lock, os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
                events.append(label)

            @contextmanager
            def fake_checkout(state_dir, number, candidate):
                assert_fenced("fetch")
                yield root / "checkout"

            def fake_verify(*args):
                assert_fenced("verify")
                return "success", {"run_id": "merge-run"}

            def fake_publish(*args):
                assert_fenced("publish")

            with (patch.object(GATE, "__file__", str(script)),
                  patch.object(GATE, "github", return_value={"login": GATE.OWNER}),
                  patch.object(GATE, "resolve_candidate", return_value=self.candidate),
                  patch.object(GATE, "trusted_policy_digest", return_value=self.digest),
                  patch.object(GATE, "candidate_checkout", side_effect=fake_checkout),
                  patch.object(GATE, "verify", side_effect=fake_verify),
                  patch.object(GATE, "publish", side_effect=fake_publish),
                  patch.object(sm, "_vm_state_dir", return_value=vm),
                  patch.object(__import__("sys"), "argv", [str(script), "31"])):
                self.assertEqual(GATE.main(), 0)
            self.assertEqual(events, ["fetch", "verify", "publish"])

    def test_candidate_checkout_isolated_and_same_object_store_on_repeat(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            remote = root / "remote"
            remote.mkdir()
            GATE.git(remote, "init", "-q")
            GATE.git(remote, "config", "user.name", "Test")
            GATE.git(remote, "config", "user.email", "test@example.test")
            GATE.git(remote, "commit", "--allow-empty", "-qm", "initial")
            base = GATE.git(remote, "rev-parse", "HEAD")
            GATE.git(remote, "checkout", "-qb", "feature")
            (remote / "test.txt").write_text("candidate\n")
            GATE.git(remote, "add", "test.txt")
            GATE.git(remote, "commit", "-qm", "candidate")
            head = GATE.git(remote, "rev-parse", "HEAD")
            GATE.git(remote, "checkout", "-qb", "test-main", base)
            GATE.git(remote, "merge", "--quiet", "--no-ff", "-m", "synthetic merge", head)
            merge = GATE.git(remote, "rev-parse", "HEAD")
            GATE.git(remote, "update-ref", "refs/pull/31/merge", merge)
            state = root / "state"
            state.mkdir()
            candidate = GATE.Candidate(base, head, merge)
            common_dirs = []
            with patch.object(GATE, "ORIGIN", str(remote)):
                for _ in range(2):
                    with GATE.candidate_checkout(state, 31, candidate) as checkout:
                        self.assertEqual((checkout / "test.txt").read_text(), "candidate\n")
                        common_dirs.append(GATE.git(checkout, "rev-parse", "--git-common-dir"))
                    self.assertFalse(checkout.exists())
            persistent = root / "saved"
            with patch.object(GATE, "ORIGIN", str(remote)):
                original = os.umask(0o077)
                try:
                    for _ in range(2):
                        with GATE.candidate_checkout(state, 31, candidate, persistent=persistent) as checkout:
                            self.assertEqual(checkout, persistent)
                        self.assertTrue(persistent.stat().st_mode & 0o001)
                        self.assertTrue((persistent / "test.txt").stat().st_mode & 0o004)
                        self.assertFalse(persistent.parent.stat().st_mode & 0o077)
                finally:
                    os.umask(original)
                (persistent / "test.txt").write_text("modified")
                with self.assertRaisesRegex(GATE.GateError, "saved checkout"):
                    with GATE.candidate_checkout(state, 31, candidate, persistent=persistent):
                        self.fail("accepted a dirty checkout")
            self.assertEqual(common_dirs, [str((state / "candidates.git").resolve())] * 2)
            with patch.object(GATE, "resolve_candidate", return_value=candidate), patch.object(
                GATE, "github", return_value={"state": "success", "context": GATE.CONTEXT},
            ) as github, patch("builtins.print"):
                GATE.publish(31, candidate, "success", "test-run", state)
            self.assertEqual(
                [call.args[0].rsplit("/", 1)[-1] for call in github.call_args_list],
                [merge, head],
            )

            GATE.git(remote, "commit", "--allow-empty", "-qm", "advanced main")
            newer_base = GATE.git(remote, "rev-parse", "HEAD")
            with self.assertRaisesRegex(GATE.GateError, "update the PR branch"):
                GATE.require_identical_head_tree(remote, GATE.Candidate(newer_base, head, merge))



if __name__ == "__main__":
    unittest.main()
