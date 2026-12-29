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
