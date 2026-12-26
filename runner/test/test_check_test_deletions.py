import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-test-deletions.py"


def _git(repo, *args):
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def _init_git_repo(repo):
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    return _commit_file(repo, "README.md", "# test repo\n")


def _commit_file(repo, rel_path, content):
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", f"update {rel_path}")
    return _git(repo, "rev-parse", "HEAD")


def _make_lines(prefix, count):
    return "".join(f"{prefix}_{i} = {i}\n" for i in range(count))


class CheckTestDeletionsTest(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        _init_git_repo(self.repo)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def run_check(self, *args, ok, env_extra=None):
        env = os.environ.copy()
        env.pop("OMB_DIFF_BASE", None)
        if env_extra:
            env.update(env_extra)
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(
            result.returncode == 0,
            ok,
            f"expected ok={ok}, rc={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return result.stderr

    def test_small_test_edit_and_non_test_deletion_pass(self):
        _commit_file(self.repo, "tests/test_sample.py", _make_lines("assert_line", 60))
        _commit_file(self.repo, "src/legacy.py", _make_lines("code_line", 300))
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        # Small refactor in test file + large deletion in non-test file.
        _commit_file(
            self.repo,
            "tests/test_sample.py",
            _make_lines("assert_line", 35) + _make_lines("new_assert", 10),
        )
        _commit_file(self.repo, "src/legacy.py", "pass\n")

        self.run_check(ok=True)

    def test_large_test_deletion_without_replacement_or_spec_fails(self):
        _commit_file(self.repo, "tests/test_legacy_suite.py", _make_lines("legacy_test", 250))
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        # Delete 210 lines from test file with no replacement tests and no spec update.
        _commit_file(self.repo, "tests/test_legacy_suite.py", _make_lines("legacy_test", 40))

        err = self.run_check(ok=False)
        self.assertIn("tests/test_legacy_suite.py", err)
        self.assertIn("210", err)
        self.assertIn("large test deletion", err)

    def test_large_test_deletion_with_replacement_tests_passes(self):
        _commit_file(self.repo, "tests/test_legacy_suite.py", _make_lines("legacy_test", 240))
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        # Delete 200 lines from legacy suite.
        _commit_file(self.repo, "tests/test_legacy_suite.py", _make_lines("legacy_test", 40))

        # Insufficient replacement (only 30 lines) should still fail.
        replacement = self.repo / "tests/test_modern_suite.py"
        replacement.write_text(_make_lines("modern_test", 30), encoding="utf-8")
        self.run_check(ok=False)

        # Sufficient untracked replacement (160 lines -> net -40, ratio 0.80) passes.
        replacement.write_text(_make_lines("modern_test", 160), encoding="utf-8")
        self.run_check(ok=True)

        # Committed replacement also passes.
        _commit_file(self.repo, "tests/test_modern_suite.py", _make_lines("modern_test", 160))
        self.run_check(ok=True)

    def test_large_test_deletion_with_openspec_spec_update_passes(self):
        _commit_file(self.repo, "tests/test_legacy_suite.py", _make_lines("legacy_test", 260))
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        # Delete 220 lines with no replacement tests.
        _commit_file(self.repo, "tests/test_legacy_suite.py", _make_lines("legacy_test", 40))

        # Unrelated OpenSpec doc without spec scenario/removal does not bypass the check.
        proposal = self.repo / "openspec/changes/retire-legacy/proposal.md"
        proposal.parent.mkdir(parents=True, exist_ok=True)
        proposal.write_text("# Retire legacy\n", encoding="utf-8")
        self.run_check(ok=False)

        spec_cases = (
            (
                "openspec/changes/retire-legacy/specs/legacy/spec.md",
                "## REMOVED Requirements\n### Requirement: Legacy suite\n",
            ),
            (
                "openspec/changes/retire-legacy/specs/legacy/spec.md",
                "## MODIFIED Requirements\n### Requirement: Legacy suite\n",
            ),
            (
                "openspec/specs/legacy/spec.md",
                "### Requirement: Legacy suite\n#### Scenario: Legacy path retired\n",
            ),
        )
        for rel_path, content in spec_cases:
            with self.subTest(spec=rel_path, header=content.splitlines()[0]):
                spec_path = self.repo / rel_path
                spec_path.parent.mkdir(parents=True, exist_ok=True)
                spec_path.write_text(content, encoding="utf-8")
                self.run_check(ok=True)
                spec_path.unlink()

    def test_whole_test_file_deletion_without_replacement_or_spec_fails(self):
        _commit_file(self.repo, "tools/viewer/viewer-browser.mjs", _make_lines("// test", 30))
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        # Delete the entire test file (below 100-line threshold, but whole file deleted).
        _git(self.repo, "rm", "tools/viewer/viewer-browser.mjs")
        _git(self.repo, "commit", "-m", "remove browser test")

        err = self.run_check(ok=False)
        self.assertIn("whole test file deletion", err)
        self.assertIn("tools/viewer/viewer-browser.mjs", err)
        self.assertIn("30", err)

        # Adding a replacement test file satisfies the whole-file deletion check.
        replacement = self.repo / "tools/viewer/modern.spec.ts"
        replacement.parent.mkdir(parents=True, exist_ok=True)
        replacement.write_text(_make_lines("// replacement", 20), encoding="utf-8")
        self.run_check(ok=True)
        replacement.unlink()

        # Or adding an OpenSpec REMOVED Requirements delta satisfies it.
        spec = self.repo / "openspec/changes/drop-browser/specs/viewer/spec.md"
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text("## REMOVED Requirements\n### Requirement: Old viewer test\n", encoding="utf-8")
        self.run_check(ok=True)

    def test_cli_thresholds_and_base_env_var(self):
        base_sha = _commit_file(self.repo, "web/app.test.ts", _make_lines("it('x', () => {});", 80))
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        _commit_file(self.repo, "web/app.test.ts", _make_lines("it('x', () => {});", 20))

        # 60 deleted lines passes default threshold (100), fails with --min-deleted-lines 50.
        self.run_check(ok=True)
        err = self.run_check(
            "--min-deleted-lines",
            "50",
            "--max-net-deleted-lines",
            "40",
            ok=False,
        )
        self.assertIn("web/app.test.ts", err)
        self.assertIn("60", err)

        # Respects OMB_DIFF_BASE env var and --base CLI flag.
        self.run_check(
            "--min-deleted-lines",
            "50",
            "--max-net-deleted-lines",
            "40",
            ok=False,
            env_extra={"OMB_DIFF_BASE": base_sha},
        )
        self.run_check("--base", "HEAD", "--min-deleted-lines", "1", ok=True)


if __name__ == "__main__":
    unittest.main()
