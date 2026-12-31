from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import integrations, repo_profile, verifiers
from omb_runner.config import RunnerConfig


class ReviewPatchEnvTests(IsolatedRunnerTestCase):
    @contextmanager
    def _environ(self, values, *, remove=()):
        missing = object()
        keys = set(values) | set(remove)
        saved = {key: os.environ.get(key, missing) for key in keys}
        for key in remove:
            os.environ.pop(key, None)
        os.environ.update(values)
        try:
            yield
        finally:
            for key, value in saved.items():
                if value is missing:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def _git_env(self):
        return integrations.review_patch_env(repo_profile.clean_git_env())

    def _git(self, repo, env, *args):
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout

    def _make_repo(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        repo = root / "repo"
        repo.mkdir()
        env = self._git_env()
        self._git(repo, env, "init", "-q")
        self._git(repo, env, "config", "user.email", "test@example.com")
        self._git(repo, env, "config", "user.name", "Tester")
        self._git(repo, env, "config", "commit.gpgsign", "false")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text(
            "\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n",
            encoding="utf-8",
        )
        self._git(repo, env, "add", ".")
        self._git(repo, env, "commit", "-q", "-m", "base")
        base = self._git(repo, env, "rev-parse", "HEAD").strip()
        lines = [f"line_{i} = {i}" for i in range(1, 21)]
        lines[9] = "line_10 = 'changed'"
        (repo / "src" / "app.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._git(repo, env, "add", ".")
        self._git(repo, env, "commit", "-q", "-m", "head")
        head = self._git(repo, env, "rev-parse", "HEAD").strip()
        return root, repo, base, head, env

    def _capture(self, root, repo, base, head, name, *, merge):
        cfg = RunnerConfig(
            state_dir=root / "state",
            db_path=root / "state" / "runner.sqlite3",
        )
        run = {
            "run_id": name,
            "repo_root": str(repo),
            "base_sha": base,
            "current_sha": head,
            "context": {"task_snapshot": {"write_paths": []}},
        }
        run_dir = root / "state" / "runs" / name
        return verifiers._capture_diff_bundle(
            cfg,
            run,
            {"use_jscpd": False},
            run_dir,
            diff_base_sha=base,
            merge=merge,
        )

    def test_non_merge_review_patch_ignores_ambient_git_diff_opts(self):
        root, repo, base, head, clean_env = self._make_repo()
        command = integrations.canonical_git_diff_cmd(repo, "--full-index", base, "--", patch=True)
        direct = subprocess.run(
            command,
            env=clean_env,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout.decode("utf-8")
        direct_poisoned = subprocess.run(
            command,
            env=dict(clean_env, GIT_DIFF_OPTS="--unified=0"),
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout.decode("utf-8")
        self.assertNotEqual(direct_poisoned, direct)

        original_env_value = os.environ.get("GIT_DIFF_OPTS")
        with self._environ({}, remove=("GIT_DIFF_OPTS",)):
            baseline = self._capture(root, repo, base, head, "baseline", merge=False)
        with self._environ({"GIT_DIFF_OPTS": "--unified=0"}):
            poisoned = self._capture(root, repo, base, head, "poisoned", merge=False)
            self.assertEqual(os.environ.get("GIT_DIFF_OPTS"), "--unified=0")

        self.assertEqual(os.environ.get("GIT_DIFF_OPTS"), original_env_value)
        baseline_patch = Path(baseline["diff_path"]).read_text(encoding="utf-8")
        poisoned_patch = Path(poisoned["diff_path"]).read_text(encoding="utf-8")
        self.assertEqual(baseline_patch, direct)
        self.assertIn(" line_9 = 9\n", baseline_patch)
        self.assertIn(" line_11 = 11\n", baseline_patch)
        self.assertEqual(poisoned_patch, baseline_patch)
        self.assertEqual(poisoned["inline_excerpt"], baseline["inline_excerpt"])
        self.assertEqual(poisoned["diff_stat"], baseline["diff_stat"])
        self.assertEqual(poisoned["changed_files"], baseline["changed_files"])

    def test_merge_review_patch_ignores_ambient_git_diff_opts(self):
        root, repo, base, head, clean_env = self._make_repo()
        command = integrations.canonical_git_diff_cmd(
            repo, "--binary", "--full-index", base, head, "--", patch=True,
        )
        direct = subprocess.run(
            command,
            env=clean_env,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout.decode("utf-8")
        direct_poisoned = subprocess.run(
            command,
            env=dict(clean_env, GIT_DIFF_OPTS="--unified=0"),
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout.decode("utf-8")
        self.assertNotEqual(direct_poisoned, direct)

        original_env_value = os.environ.get("GIT_DIFF_OPTS")
        with self._environ({}, remove=("GIT_DIFF_OPTS",)):
            baseline = self._capture(root, repo, base, head, "merge-baseline", merge=True)
        with self._environ({"GIT_DIFF_OPTS": "--unified=0"}):
            poisoned = self._capture(root, repo, base, head, "merge-poisoned", merge=True)
            self.assertEqual(os.environ.get("GIT_DIFF_OPTS"), "--unified=0")

        self.assertEqual(os.environ.get("GIT_DIFF_OPTS"), original_env_value)
        baseline_patch = Path(baseline["diff_path"]).read_text(encoding="utf-8")
        poisoned_patch = Path(poisoned["diff_path"]).read_text(encoding="utf-8")
        self.assertEqual(baseline_patch, direct)
        self.assertIn(" line_9 = 9\n", baseline_patch)
        self.assertIn(" line_11 = 11\n", baseline_patch)
        self.assertEqual(poisoned_patch, baseline_patch)
        self.assertEqual(poisoned["inline_excerpt"], baseline["inline_excerpt"])
        self.assertEqual(poisoned["diff_stat"], baseline["diff_stat"])
        self.assertEqual(poisoned["changed_files"], baseline["changed_files"])

    def test_merge_changed_paths_strip_ambient_git_config_environment(self):
        root, repo, base, head, _clean_env = self._make_repo()
        expected = verifiers.common.collect_changed_paths(repo, base, head, merge=True)
        with self._environ({"GIT_CONFIG_COUNT": "notanumber"}):
            actual = verifiers.common.collect_changed_paths(repo, base, head, merge=True)
            self.assertEqual(os.environ.get("GIT_CONFIG_COUNT"), "notanumber")
        self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
