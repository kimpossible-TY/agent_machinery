import importlib.machinery
import importlib.util
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from omb_runner.config import RunnerConfig

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "omb-github-merge-gate"
LOADER = importlib.machinery.SourceFileLoader("omb_github_merge_gate", str(SCRIPT))
GATE = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(GATE)


class GitHubMergeGateTests(unittest.TestCase):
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
