import importlib.machinery
import importlib.util
import hashlib
from pathlib import Path
import tempfile
import os
import json
import subprocess
import unittest
from unittest.mock import patch
from runner_test_case import IsolatedRunnerTestCase

from merge_evidence_fixture import packet
from omb_runner import vm_merge_publisher as VM_GATE
from omb_runner.config import RunnerConfig

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "omb-github-merge-gate"
LOADER = importlib.machinery.SourceFileLoader("omb_github_merge_gate", str(SCRIPT))
GATE = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(GATE)


class GitHubMergeGateTests(IsolatedRunnerTestCase):
    def test_main_holds_admission_fence_across_fetch_verify_and_publish(self):
        import fcntl
        import os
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

            git = GATE.deliver.clean_git
            git(runtime, "init", "-q")
            git(runtime, "add", "runner/src")
            git(runtime, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-qm", "trusted main")

            def run_once(*args, **kwargs):
                for phase in ("fetch", "verify", "publish"):
                    assert_fenced(phase)
                return 0

            with (patch.object(GATE, "RUNTIME", runtime),
                  patch.object(GATE, "runner_main", side_effect=run_once),
                  patch.object(sm, "_vm_state_dir", return_value=vm)):
                self.assertEqual(GATE.main(["31"]), 0)
            self.assertEqual(events, ["fetch", "verify", "publish"])

    def test_single_shot_delegates_to_the_exact_same_deliver_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            git = GATE.deliver.clean_git
            git(root, "init", "-q")
            git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-qm", "trusted main")
            base = git(root, "rev-parse", "HEAD").stdout.strip()
            with (patch.object(GATE, "RUNTIME", root),
                  patch.dict(GATE.os.environ),
                  patch.object(GATE, "runner_main", return_value=11) as run):
                self.assertEqual(GATE.main(["31"]), 11)
                run.assert_called_once_with(
                    ["--state-dir", str(root / "runner/state/github-merge-gate"),
                     "deliver", "--pr", "31", "--repo", str(root), "--github-repo", GATE.REPOSITORY,
                     "--base-ref", "main", "--no-fix", "--max-base-resyncs", "0", "--authorize"],
                    deliver_runtime_base=base,
                )
                run.reset_mock()
                (root / "untracked.txt").write_text("dirty")
                self.assertEqual(GATE.main(["31"]), 2)
                run.assert_not_called()

    def test_managed_publisher_rechecks_the_clean_runtime_before_posting(self):
        from contextlib import nullcontext
        candidate = VM_GATE.Candidate("a"*40, "b"*40, "c"*40)
        with (tempfile.TemporaryDirectory() as temp,
              patch.object(VM_GATE, "github", return_value=dict(login=VM_GATE.OWNER)),
              patch.object(VM_GATE, "resolve_candidate", return_value=candidate),
              patch.object(VM_GATE, "trusted_policy_digest", side_effect=["p", "moved", "p", "p"]),
              patch.object(VM_GATE, "publishing_owner", side_effect=lambda *_: nullcontext()) as claim,
              patch.object(VM_GATE, "candidate_checkout", side_effect=lambda *_: nullcontext(Path(temp))),
              patch.object(VM_GATE, "verify", return_value=("success", {"run_id": "r"})),
              patch.object(VM_GATE, "publish") as publish, patch.object(GATE, "runner_main") as ordinary):
            args = ["31", "--trusted-runtime", temp, "--owner-session", "controller"]
            self.assertEqual(GATE.main(args), 2)
            publish.assert_not_called()
            self.assertEqual(GATE.main(args), 0)
            publish.assert_called_once_with(31, candidate, "success", "r",
                                            Path(temp).resolve() / "runner/state/github-merge-gate")
            self.assertEqual(claim.call_args.args[2].owner_session, "controller")
            ordinary.assert_not_called()

    def test_shared_resolver_requires_same_repo_owner_and_live_main(self):
        deliver = GATE.deliver
        owner = GATE.REPOSITORY.split("/")[0]
        base = "a" * 40
        head = "b" * 40
        pull = {"state": "open", "draft": False, "user": {"login": owner},
                "base": {"sha": base, "ref": "main", "repo": {"full_name": GATE.REPOSITORY}},
                "head": {"sha": head, "ref": "feature", "repo": {"full_name": GATE.REPOSITORY}}}

        def resolve(candidate, live=base):
            with patch.object(deliver, "github_api", side_effect=[
                {"login": owner}, candidate, {"object": {"sha": live}},
            ]):
                return deliver._resolve_pr_snapshot(GATE.REPOSITORY, owner, 31, "main")

        self.assertEqual(resolve(pull), (pull, base))
        for change in ({"draft": True}, {"user": {"login": "other-owner"}},
                       {"head": {**pull["head"], "repo": {"full_name": "other/agent_machinery"}}}):
            with self.subTest(change=change), self.assertRaises(deliver.DeliverError):
                resolve({**pull, **change})
        with self.assertRaisesRegex(deliver.DeliverError, "base_advanced"):
            resolve(pull, "c" * 40)

    def test_shared_publisher_blocks_moved_or_unverified_candidate(self):
        deliver = GATE.deliver
        identity = {"base_sha": "a" * 40, "head_sha": "b" * 40, "candidate_sha": "c" * 40}
        ctx = {"deliver_pr": 31, "deliver_repository": GATE.REPOSITORY,
               "merge_candidate": identity, "deliver_objects_dir": "/objects"}
        run = {"authorized": True, "state": "VERIFYING"}
        config = RunnerConfig()
        with (patch.object(deliver, "candidate_drift", return_value={"status": "blocked", "reason": "moved"}) as drift,
              patch.object(deliver, "github_api") as github):
            result = deliver.publish_gate_result(config, config.state_dir, run, ctx, desired_state="success")
            self.assertEqual(result, {"status": "blocked", "reason": "moved"})
            drift.return_value = None
            policy = {"version": 1, "stages": {}}
            with (patch.object(deliver, "_verify_identical_head_tree"),
                  patch.object(deliver, "load_trusted_policy", return_value=({}, policy, "d" * 64)),
                  patch.object(deliver, "changed_paths", return_value=[]),
                  patch.object(deliver.verification_policy, "build_plan", return_value={})):
                result = deliver.publish_gate_result(config, config.state_dir, run, ctx, desired_state="success")
                self.assertEqual(result["reason"], "stale_or_incomplete_merge_evidence")
        github.assert_not_called()

    def test_shared_candidate_checkout_is_isolated_and_reuses_objects(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            deliver = GATE.deliver
            git = deliver.clean_git
            repo = root / "source"
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "config", "user.name", "Test")
            git(repo, "config", "user.email", "test@example.org")
            git(repo, "commit", "--allow-empty", "-qm", "trusted main")
            base = git(repo, "rev-parse", "HEAD").stdout.strip()
            git(repo, "checkout", "-qb", "feature")
            (repo / "candidate.txt").write_text("verified\n")
            git(repo, "add", "candidate.txt")
            git(repo, "commit", "-qm", "candidate")
            head = git(repo, "rev-parse", "HEAD").stdout.strip()
            git(repo, "checkout", "--detach", base)
            git(repo, "merge", "--no-ff", "-m", "merge candidate", head)
            merge = git(repo, "rev-parse", "HEAD").stdout.strip()
            shared = root / "objects.git"
            git(root, "clone", "--bare", "--no-local", str(repo), str(shared))
            deliver._verify_identical_head_tree(shared, base, head, merge)
            candidate = root / "candidate-ro"
            for _ in range(2):
                deliver._materialize_worktree(shared, candidate, merge)
                self.assertEqual((candidate / "candidate.txt").read_text(), "verified\n")
                self.assertEqual(GATE.integrations.policy_snapshot(str(candidate), merge), hashlib.sha256(b"").hexdigest())
                self.assertEqual(deliver.repo_profile.resolve_git_common_dir(candidate), candidate.with_suffix(".git"))
                self.assertNotEqual(deliver.repo_profile.resolve_git_common_dir(candidate), shared)
                deliver._remove_worktree_dir(candidate.with_suffix(".git"), candidate)
                self.assertFalse(candidate.exists())
            with self.assertRaisesRegex(deliver.DeliverError, "unexpected base"):
                deliver._verify_identical_head_tree(shared, base, head, head)


class VmPublisherTests(IsolatedRunnerTestCase):
    def setUp(self):
        self.candidate = VM_GATE.Candidate("a" * 40, "b" * 40, "c" * 40)
        self.digest = "d" * 64

    def test_resolver_requires_same_repo_owner_and_live_main(self):
        metadata = {
            "state": "open",
            "draft": False,
            "user": {"login": VM_GATE.OWNER},
            "base": {"ref": "main", "sha": self.candidate.base, "repo": {"full_name": VM_GATE.REPOSITORY}},
            "head": {"sha": self.candidate.head, "repo": {"full_name": VM_GATE.REPOSITORY}},
            "merge_commit_sha": self.candidate.merge,
        }
        main = {"object": {"sha": self.candidate.base}}
        with patch.object(VM_GATE, "github", side_effect=[metadata, main]):
            self.assertEqual(VM_GATE.resolve_candidate(31), self.candidate)
        for change in ({"draft": True}, {"user": {"login": "other-owner"}},
                       {"head": {"repo": {"full_name": "other-fork/agent_machinery"}}}):
            with self.subTest(change=change), patch.object(VM_GATE, "github", return_value={**metadata, **change}):
                with self.assertRaises(VM_GATE.GateError):
                    VM_GATE.resolve_candidate(31)
        with patch.object(VM_GATE, "github", side_effect=[metadata, {"object": {"sha": "e" * 40}}]):
            with self.assertRaisesRegex(VM_GATE.GateError, "main advanced"):
                VM_GATE.resolve_candidate(31)

    def test_success_requires_exact_runner_evidence(self):
        preview, summary = packet(self.candidate, self.digest)

        def verify(state, code, plan=preview):
            with patch.object(VM_GATE, "run_review", side_effect=[(0, plan), (code, state)]):
                return VM_GATE.verify(Path("/runtime"), Path("/state"), Path("/candidate"),
                                   self.candidate, self.digest)[0]

        self.assertEqual(verify(summary, 0), "success")
        required, no_gui = packet(self.candidate, self.digest)
        for entry in (required, no_gui):
            entry["verification_plan"]["verification_specs"][0]["strategy"] = "gui-external"
        with self.assertRaisesRegex(VM_GATE.GateError, "GUI evidence"):
            verify(no_gui, 0, required)
        _, blocked = packet(self.candidate, self.digest)
        blocked["state"] = "BLOCKED"
        gate = blocked["gate_summary"]
        gate["passed"] = False
        row = gate["checks"]["verification"][0]
        row["exit_code"] = 1
        gate["failures"] = [dict(gate="verification", reason="verification_command_failed", **row)]
        self.assertEqual(verify(blocked, 1), "failure")
        with self.assertRaises(VM_GATE.GateError):
            verify({**summary, "state": "BLOCKED"}, 1)
        for altered, code in (
            ({**summary, "verification_plan": {"stage": "slice"}}, 0),
            ({**summary, "state": "VERIFYING"}, 0),
            ({**summary, "gate_summary": {"passed": False}}, 0),
            ({**summary, "merge_candidate": {"candidate_sha": self.candidate.merge}}, 0),
            (summary, 1),
        ):
            with self.subTest(altered=altered, code=code), self.assertRaises(VM_GATE.GateError):
                verify(altered, code)

    def test_moved_candidate_prevents_status_publication(self):
        moved = VM_GATE.Candidate(self.candidate.base, "e" * 40, "f" * 40)
        with patch.object(VM_GATE, "resolve_candidate", return_value=moved), patch.object(VM_GATE, "github") as github:
            with self.assertRaisesRegex(VM_GATE.GateError, "moved"):
                VM_GATE.publish(31, self.candidate, "success", "test-run", Path("/state"))
        github.assert_not_called()

    def test_candidate_checkout_isolated_and_same_object_store_on_repeat(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            remote = root / "remote"
            remote.mkdir()
            VM_GATE.git(remote, "init", "-q")
            VM_GATE.git(remote, "config", "user.name", "Test")
            VM_GATE.git(remote, "config", "user.email", "test@example.test")
            VM_GATE.git(remote, "commit", "--allow-empty", "-qm", "initial")
            base = VM_GATE.git(remote, "rev-parse", "HEAD")
            VM_GATE.git(remote, "checkout", "-qb", "feature")
            (remote / "test.txt").write_text("candidate\n")
            VM_GATE.git(remote, "add", "test.txt")
            VM_GATE.git(remote, "commit", "-qm", "candidate")
            head = VM_GATE.git(remote, "rev-parse", "HEAD")
            VM_GATE.git(remote, "checkout", "-qb", "test-main", base)
            VM_GATE.git(remote, "merge", "--quiet", "--no-ff", "-m", "synthetic merge", head)
            merge = VM_GATE.git(remote, "rev-parse", "HEAD")
            VM_GATE.git(remote, "update-ref", "refs/pull/31/merge", merge)
            state = root / "state"
            state.mkdir()
            candidate = VM_GATE.Candidate(base, head, merge)
            common_dirs = []
            with patch.object(VM_GATE, "ORIGIN", str(remote)):
                for _ in range(2):
                    with VM_GATE.candidate_checkout(state, 31, candidate) as checkout:
                        self.assertEqual((checkout / "test.txt").read_text(), "candidate\n")
                        common_dirs.append(VM_GATE.git(checkout, "rev-parse", "--git-common-dir"))
                    self.assertFalse(checkout.exists())
            persistent = root / "saved"
            with patch.object(VM_GATE, "ORIGIN", str(remote)):
                original = os.umask(0o077)
                try:
                    for _ in range(2):
                        with VM_GATE.candidate_checkout(state, 31, candidate, persistent=persistent) as checkout:
                            self.assertEqual(checkout, persistent)
                        self.assertTrue(persistent.stat().st_mode & 0o001)
                        self.assertTrue((persistent / "test.txt").stat().st_mode & 0o004)
                        self.assertFalse(persistent.parent.stat().st_mode & 0o077)
                finally:
                    os.umask(original)
                (persistent / "test.txt").write_text("modified")
                with self.assertRaisesRegex(VM_GATE.GateError, "saved checkout"):
                    with VM_GATE.candidate_checkout(state, 31, candidate, persistent=persistent):
                        self.fail("accepted a dirty checkout")
            self.assertEqual(common_dirs, [str((state / "candidates.git").resolve())] * 2)
            def post(endpoint, *args):
                fields = dict(args[n + 1].split("=", 1) for n, arg in enumerate(args) if arg == "-f")
                return dict(fields, id=1 if endpoint.endswith(merge) else 2)

            with patch.object(VM_GATE, "resolve_candidate", return_value=candidate), patch.object(
                VM_GATE, "github", side_effect=post,
            ) as github, patch("builtins.print"), patch.object(
                VM_GATE.pr_ownership, "root", return_value=root / "owners"
            ), patch.dict("os.environ", OMB_VM_CAPACITY="0"), patch.object(
                VM_GATE.pr_publication, "scope_for", return_value=VM_GATE.pr_ownership.Scope(7, 31)
            ):
                with self.assertRaises(VM_GATE.pr_ownership.OwnershipError):
                    VM_GATE.publish(31, candidate, "success", "test-run", state)
                with VM_GATE.pr_ownership.Scope(7, 31).claim("test-run", run_key="gate", detached=True):
                    with self.assertRaises(VM_GATE.pr_ownership.OwnershipError):
                        VM_GATE.publish(31, candidate, "success", "test-run", state)
                    preview, result = packet(candidate, self.digest)
                    VM_GATE.validate_evidence(0, result, candidate, self.digest, preview)
                    VM_GATE.publish(31, candidate, "success", result["run_id"], state)
            self.assertEqual(
                [call.args[0].rsplit("/", 1)[-1] for call in github.call_args_list],
                [merge, head],
            )

            VM_GATE.git(remote, "commit", "--allow-empty", "-qm", "advanced main")
            newer_base = VM_GATE.git(remote, "rev-parse", "HEAD")
            with self.assertRaisesRegex(VM_GATE.GateError, "update the PR branch"):
                VM_GATE.require_identical_head_tree(remote, VM_GATE.Candidate(newer_base, head, merge))



    def test_partial_publication_stops_if_the_head_moves(self):
        moved = VM_GATE.Candidate(self.candidate.base, "e" * 40, "f" * 40)
        def post(endpoint, *args):
            fields = dict(args[n + 1].split("=", 1) for n, arg in enumerate(args) if arg == "-f")
            return dict(fields, id=1)

        with (tempfile.TemporaryDirectory() as temp,
              patch.object(VM_GATE.pr_ownership, "root", return_value=Path(temp) / "owners"),
              patch.object(VM_GATE.pr_publication, "scope_for", return_value=VM_GATE.pr_ownership.Scope(7, 31)),
              patch.dict(os.environ, OMB_VM_CAPACITY="0", OMB_RUNNER_REMOTE_WORKER="0"),
              patch.object(VM_GATE, "resolve_candidate", side_effect=[self.candidate, self.candidate, moved]),
              patch.object(VM_GATE, "require_identical_head_tree"),
              patch.object(VM_GATE, "github", side_effect=post) as github,
              VM_GATE.pr_ownership.Scope(7, 31).claim("test-run", run_key="gate", detached=True)):
            preview, result = packet(self.candidate, self.digest)
            VM_GATE.validate_evidence(0, result, self.candidate, self.digest, preview)
            with self.assertRaisesRegex(VM_GATE.GateError, "moved"):
                VM_GATE.publish(31, self.candidate, "success", result["run_id"], Path(temp))
        self.assertEqual(github.call_count, 1)
        self.assertEqual(github.call_args.args[0].split("/")[-1], self.candidate.merge)
