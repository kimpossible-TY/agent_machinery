import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from contextlib import redirect_stdout
from unittest.mock import patch

from test_state_machine import stub_selector
from omb_runner import cli as runner_cli
from omb_runner.verifiers import (
    DEFAULT_TEST_PATHS,
    _is_allowed_test_path,
    _snapshot_worktree_files,
    normalize_verification_specs,
    resolve_effective_test_paths,
)


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test").mkdir()
    (repo / "test" / "test_basic.py").write_text(
        "import unittest\nfrom app import add\n\nclass BasicTest(unittest.TestCase):\n    def test_pos(self):\n        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def _seed_readiness(root: Path, profiles: list[str], now: int = 1000) -> Path:
    rpath = root / "readiness.local.json"
    rpath.write_text(
        json.dumps({
            "schema_version": 1,
            "updated_at": now,
            "profiles": {
                pid: {"availability": "available", "verified_by": "operator", "verified_at": now}
                for pid in profiles
            },
            "quota_groups": {},
        }),
        encoding="utf-8",
    )
    rpath.chmod(0o600)
    return rpath


class CodeTestIsolatedTests(IsolatedRunnerTestCase):
    def test_report_paths_are_mountable_at_plan_time(self):
        from omb_runner import deliver
        spec = {"role": "code-tester", "strategy": "code-test-isolated", "profile": "test"}
        with tempfile.TemporaryDirectory() as tmp:
            for char in (",", '"', "\n", "\r", "\0"):
                path = f"reports/one{char}two.xml"
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "invalid_report_paths"):
                    normalize_verification_specs(raw_specs=[dict(spec, report_paths=[path])])
                with self.assertRaisesRegex(deliver.DeliverError, "unsafe candidate report path"):
                    deliver.run_candidate_test("true", repo_root=tmp, log_path=Path(tmp) / "log",
                                               timeout_sec=1, report_paths=[path])
            valid = dict(spec, report_paths=["reports/test results.xml"])
            self.assertEqual(normalize_verification_specs(raw_specs=[valid])[0]["report_paths"], valid["report_paths"])

    def _run_cli(self, argv: list[str], *, now_val: int = 1000) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_cli.main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def test_absolute_path_remap_preserves_shell_glob_and_quotes(self):
        from omb_runner.path_remap import remap_command

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            host = root / "host checkout"
            worktree = root / "isolated checkout"
            worktree.mkdir()
            for name in ("test_a.py", "test_b.py", "other.py"):
                (worktree / name).touch()
            prefix = shlex.quote(str(host))
            command = (
                f"printf '%s\\n' {prefix}/test_?.py {prefix}/test_[ab].py "
                f"{shlex.quote(str(host / 'test_*.py'))} {prefix}/test_\\*.py "
                f'\"{host}\"/"test_"*.py'
            )
            output = subprocess.check_output(
                ["/bin/sh", "-c", remap_command(command, {str(host): str(worktree)})], text=True,
            )
            self.assertEqual([Path(path).name for path in output.splitlines()],
                             ["test_a.py", "test_b.py", "test_a.py", "test_b.py",
                              "test_*.py", "test_*.py", "test_a.py", "test_b.py"])
            pattern = f"printf '%s\\n' {shlex.quote(str(root))}/test*checkout/run.py"
            self.assertEqual(remap_command(pattern, {str(root / "test*checkout"): str(worktree)}), pattern)

    def test_remap_command_preserves_heredoc_bodies_and_comments(self):
        from omb_runner.path_remap import remap_command

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            host = root / "host"
            worktree = root / "vm"
            # POSIX heredocs (quoting, tab-stripping, comments, bodies) must
            # behave identically under /bin/sh, which is dash on Ubuntu and
            # bash-derived sh on macOS.
            posix_command = "\n".join([
                f"cat <<'EOF' # {host}/comment <<FAKE",
                f"{host}/single-quoted",
                "EOF",
                f'cat <<"END"',
                f"{host}/double-quoted",
                "END",
                "cat <<-TAB",
                f"\t{host}/tab-stripped",
                "\tTAB",
                "cat <<PLAIN",
                f"{host}/unquoted",
                "PLAIN",
                f"printf '%s\\n' {shlex.quote(str(host))}/real.py",
            ])
            remapped = remap_command(posix_command, {str(host): str(worktree)})
            output = subprocess.check_output(["/bin/sh", "-c", remapped], text=True)
            self.assertEqual(output.splitlines(), [
                f"{host}/single-quoted",
                f"{host}/double-quoted",
                f"{host}/tab-stripped",
                f"{host}/unquoted",
                f"{worktree}/real.py",
            ])
            self.assertIn(f"# {host}/comment <<FAKE", remapped)
            # The bash-only here-string <<< is not POSIX: dash rejects it, so
            # verify it (alone and mixed with heredocs/other redirections)
            # under an explicit bash, preserving heredoc bodies/comments.
            bash_command = "\n".join([
                f"cat <<'EOF' # {host}/comment <<FAKE",
                f"{host}/single-quoted",
                "EOF",
                "cat <<'LAST' <<< 'ok-last' 2>/dev/null",
                f"{host}/body-after-herestring",
                "LAST",
                f"cat <<< 'ok-first' 2>/dev/null <<'END'",
                f"{host}/double-quoted",
                "END",
                f"cat <<< {shlex.quote(str(host))}/here-string-real.py",
            ])
            remapped_bash = remap_command(bash_command, {str(host): str(worktree)})
            bash_output = subprocess.check_output(["/bin/bash", "-c", remapped_bash], text=True)
            self.assertEqual(bash_output.splitlines(), [
                f"{host}/single-quoted",
                "ok-last",
                f"{host}/double-quoted",
                f"{worktree}/here-string-real.py",
            ])
            self.assertIn(f"# {host}/comment <<FAKE", remapped_bash)
            self.assertIn(f"{host}/body-after-herestring", remapped_bash)
            self.assertIn("<<< 'ok-last' 2>/dev/null", remapped_bash)
            self.assertIn("<<< 'ok-first' 2>/dev/null <<'END'", remapped_bash)
    def test_deliver_isolated_test_executes_configured_command(self):
        from test_deliver_loop import fake_docker
        from omb_runner.adapters.base import CliResult
        from omb_runner.config import RunnerConfig
        from omb_runner import verifiers
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            sha = _init_git_repo(repo)
            config = RunnerConfig(state_dir=root / "state")
            ctx = {"deliver_mode": True, "task_snapshot": {"goal": "check isolated tests",
                   "acceptance": [], "write_paths": ["."]}, "review_base_sha": sha}
            run = {"run_id": "deliver-code-tester", "repo_root": str(repo), "task_id": "test",
                   "base_sha": sha, "current_sha": sha, "context": ctx}
            spec = {"role": "code-tester", "test_paths": ["test/**"], "test_commands": [
                f'test "$OMB_DIFF_BASE" = {sha} && git diff --check HEAD && cat test/added.txt']}
            result = {"verdict": "pass", "findings": [], "checked_sha": sha,
                      "evidence": [], "unverified_items": []}
            def draft(req, _config):
                (Path(req.repo_root) / "test/added.txt").write_text("ran")
                return CliResult("ok", 0, None, result, "", "", None, 10)
            with fake_docker(root / "bin"), patch.object(verifiers, "run_cli", side_effect=draft):
                for commands, expected in ((spec["test_commands"], "pass"), ([], "unverified")):
                    verifiers._run_code_test_isolated(
                        None, config, run, ctx, {**spec, "test_commands": commands},
                        pick_candidate_fn=lambda *_: {"id": "fixture", "executor": "codex",
                                                      "model": "fixture", "quota_group": "fixture"},
                        next_attempt_fn=lambda *_: 1, now_fn=lambda: 1000,
                    )
                    verified = ctx["verification_results"]["code-tester"]
                    self.assertEqual(verified["verdict"], expected, verified)
                    if commands:
                        command_log = next(Path(p) for p in verified["evidence"] if "-cmd-" in p)
                        self.assertEqual(command_log.read_text().strip(), "ran")
                    else:
                        self.assertIn("code-tester:no_deterministic_tests", verified["unverified_items"])

    def test_explicit_ignored_input_covers_excluded_cache(self):
        from omb_runner.verifiers.common import ignored_snapshot
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / ".cache" / "binary"
            binary.parent.mkdir()
            binary.write_bytes(b"original")
            before = ignored_snapshot(root, [".cache/binary"])
            binary.write_bytes(b"changed")
            self.assertNotEqual(before, ignored_snapshot(root, [".cache/binary"]))
            self.assertEqual(_snapshot_worktree_files(root), {})

    def test_changed_link_must_stay_in_both_checkouts(self):
        from omb_runner.verifiers.code_test import _unsafe_test_links
        with tempfile.TemporaryDirectory() as directory:
            root, repo = Path(directory) / "test", Path(directory) / "repo"
            root.mkdir()
            repo.mkdir()
            (repo / "escape").symlink_to("..")
            for target in ("local", "escape/file", "../file", str(root / "file"), "link"):
                (root / "link").symlink_to(target)
                unsafe = _unsafe_test_links(root, repo, ["link"], _snapshot_worktree_files(root))
                self.assertEqual(unsafe, [] if target == "local" else ["link"], target)
                (root / "link").unlink()

    def test_code_test_isolated_unsafe_nonutf8_link_report_is_utf8(self):
        # Probe: some filesystems (APFS) reject non-UTF-8 names outright.
        with tempfile.TemporaryDirectory() as probe:
            try:
                fd = os.open(os.path.join(os.fsencode(probe), b"link-\xff"), os.O_CREAT | os.O_WRONLY)
                os.close(fd)
            except OSError:
                self.skipTest("filesystem rejects non-UTF-8 names")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            spec = root / "test-spec.json"
            spec.write_text(json.dumps([{
                "role": "code-tester", "strategy": "code-test-isolated",
                "test_commands": ["true"],
            }]))
            rpath = _seed_readiness(root, ["agy-neon-high"])
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1, "plan_id": "ct-unsafe", "project_root": str(repo),
                "goal": "Fix add",
                "tasks": [{
                    "task_id": "t1", "title": "Fix add", "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["add works"], "verification": ["true"],
                    "write_paths": ["src/app.py"], "read_paths": ["test/test_basic.py"],
                    "resources": [], "required_tools": ["repository", "shell"],
                    "environment": "local", "requested_profile": "agy-neon-high", "role": "worker",
                }],
            }), encoding="utf-8")
            mock_agy = _write_exec(root / "mock-agy", """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
if "\\ub3c5\\ub9bd \\ucf54\\ub4dc \\ud14c\\uc2a4\\ud130" in prompt:
    link = os.path.join(os.fsencode("test"), b"escape-\\xff")
    os.symlink(os.fsencode("/etc/passwd"), link)
    out = {"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None,
           "evidence": [], "unverified_items": [], "next_action": None}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None,
           "test_summary": "ok", "remaining_issues": [], "question": None}
print(json.dumps({"conversation_id": "conv-unsafe", "structured_output": out}))
""")
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-spec", str(spec), "--authorize", "--run-id", "run-ct-unsafe", "--max-retries", "0",
                ])
                self.assertEqual((code, res["state"]), (1, "BLOCKED"), res)
                self.assertIn("code-tester", res["verification_results"], res)
                self.assertEqual(res["verification_results"]["code-tester"]["verdict"], "unverified")
                report = (sdir / "runs" / "run-ct-unsafe" / "reports" / "code-test-report.md").read_text(encoding="utf-8")
                self.assertIn("unsafe_test_links", report)
                self.assertIn("escape-\\xff", report)
                self.assertFalse((sdir / "runs" / "run-ct-unsafe" / "reports" / "code-tester-tests.patch").exists())
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_patch_roundtrip_detects_executable_bit(self):
        from omb_runner.verifiers.code_test import _export_unified_test_patch, _test_entry
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "test.sh"
            script.write_bytes(b"exit 0")
            script.chmod(0o644)
            before = {"test.sh": _test_entry(script)}
            snap = _snapshot_worktree_files(root)
            script.chmod(0o755)
            self.assertNotEqual(snap, _snapshot_worktree_files(root))
            patch_file = root / "mode.patch"
            overrides = {"GIT_DIR": str(root / "foreign.git"), "GIT_WORK_TREE": str(root)}
            with patch.dict(os.environ, overrides), patch.object(subprocess, "run", wraps=subprocess.run) as calls:
                self.assertTrue(_export_unified_test_patch(before, root, ["test.sh"], patch_file))
            git_calls = [call for call in calls.call_args_list if call.args[0][0] == "git"]
            self.assertEqual([call.args[0][1] for call in git_calls], ["diff", "apply"])
            for call in git_calls:
                self.assertTrue(overrides.keys().isdisjoint(call.kwargs["env"]))
                self.assertGreater(call.kwargs["timeout"], 0)
            script.chmod(0o644)
            subprocess.run(["git", "apply", str(patch_file)], cwd=root, check=True)
            self.assertTrue(script.stat().st_mode & 0o100)

    def test_patch_roundtrip_preserves_link_targets(self):
        from omb_runner.verifiers.code_test import _export_unified_test_patch, _test_entry
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("old", "new"):
                (root / name).mkdir()
            link = root / "link"
            link.symlink_to("old")
            before = {"link": _test_entry(link)}
            link.unlink()
            link.symlink_to("new")
            (root / "added").symlink_to("missing")
            patch_file = root / "changes.patch"
            with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "color.ui",
                                         "GIT_CONFIG_VALUE_0": "always"}):
                self.assertTrue(_export_unified_test_patch(before, root, ["link", "added"], patch_file))
            self.assertNotIn(b"\x1b", patch_file.read_bytes())
            link.unlink()
            link.symlink_to("old")
            (root / "added").unlink()
            subprocess.run(["git", "apply", str(patch_file)], cwd=root, check=True)
            self.assertEqual(link.readlink(), Path("new"))
            self.assertEqual((root / "added").readlink(), Path("missing"))

    def test_effective_test_paths_infers_nested_test_directories_deterministically(self):
        for sub in ("test", "tests", "__tests__"):
            with self.subTest(sub=sub):
                spec = normalize_verification_specs(verify_code_test=True)[0]
                self.assertFalse(spec["test_paths_explicit"])
                task = {"read_paths": [f"tools/pkg/{sub}/test_app.py"]}
                self.assertEqual(resolve_effective_test_paths(spec, task), [
                    *DEFAULT_TEST_PATHS, f"tools/pkg/{sub}/**",
                ])
        for source_dir in ("src", "web", "lib", "app"):
            with self.subTest(source_dir=source_dir):
                task = {"write_paths": [f"tools/pkg/{source_dir}/app.js"],
                        "read_paths": ["tools/pkg/tests/test_app.py"]}
                paths = resolve_effective_test_paths({}, task)
                self.assertEqual(paths, [*DEFAULT_TEST_PATHS, "tools/pkg/test/**",
                                         "tools/pkg/tests/**", "tools/pkg/__tests__/**"])
                self.assertEqual(len(paths), len(set(paths)))
                self.assertFalse(_is_allowed_test_path(f"tools/pkg/{source_dir}/app.js", paths))
                self.assertFalse(_is_allowed_test_path("src/app.py", paths))

    def test_effective_test_paths_discovers_existing_ancestor_test_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for path in ("tools/pkg/tests", "tools/__tests__"):
                (root / path).mkdir(parents=True)
            task = {"write_paths": ["tools/pkg/scripts/build.py"]}
            self.assertEqual(resolve_effective_test_paths({}, task, root), [
                *DEFAULT_TEST_PATHS, "tools/__tests__/**", "tools/pkg/tests/**",
            ])
            self.assertEqual(resolve_effective_test_paths({}, task), DEFAULT_TEST_PATHS)

    def test_verify_spec_explicit_paths_override_inference(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec_file = root / "verify-spec.json"
            task = {"write_paths": ["tools/pkg/web/app.js"],
                    "read_paths": ["tools/pkg/tests/test_app.py"]}
            for explicit in (False, True):
                item = {"role": "code-tester", "strategy": "code-test-isolated"}
                if explicit:
                    item["test_paths"] = ["tools/pkg/tests/**", "tools/pkg/tests/**"]
                spec_file.write_text(json.dumps([item]), encoding="utf-8")
                spec = normalize_verification_specs(verify_spec_path=str(spec_file))[0]
                self.assertEqual(spec["test_paths_explicit"], explicit)
                paths = resolve_effective_test_paths(spec, task, root)
                if explicit:
                    self.assertEqual(paths, item["test_paths"])
                    self.assertIsNot(paths, spec["test_paths"])
                    self.assertFalse(_is_allowed_test_path("test/test_root.py", paths))
                else:
                    self.assertIn("tools/pkg/tests/**", paths)
                    self.assertIn("test/**", paths)

    def test_nested_package_tests_pass_but_source_changes_and_explicit_restrictions_block(self):
        cases = ((False, None), (True, None), (False, ["test/**"]))
        for tamper, explicit_paths in cases:
            with self.subTest(tamper=tamper, explicit_paths=explicit_paths), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / "repo"
                _init_git_repo(repo)
                source = "tools/pkg/web/app.js"
                test_path = "tools/pkg/tests/test_app.py"
                (repo / source).parent.mkdir(parents=True)
                (repo / source).write_text("export const answer = 0;\n", encoding="utf-8")
                subprocess.run(["git", "add", source], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "add package"], cwd=repo, check=True)
                rpath = _seed_readiness(root, ["agy-neon-high"])
                plan_path = root / "plan.json"
                base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
                command = "python3 -B -m unittest discover -s tools/pkg/tests -v"
                plan_path.write_text(json.dumps({
                    "schema_version": 1, "plan_id": "nested", "project_root": str(repo),
                    "goal": "Expose the answer", "tasks": [{
                        "task_id": "t1", "title": "Expose answer", "goal": "Expose answer 42",
                        "depends_on": [], "acceptance": ["answer equals 42"],
                        # Only the isolated tester creates tests; the main repo stays unchanged.
                        "verification": ["true"], "write_paths": [source], "read_paths": [],
                        "resources": [], "required_tools": ["repository", "shell"],
                        "environment": "local", "requested_profile": "agy-neon-high", "role": "worker",
                    }],
                }), encoding="utf-8")
                test_text = (
                    "import unittest\nfrom pathlib import Path\nclass AnswerTests(unittest.TestCase):\n"
                    "    def test_answer(self):\n"
                    "        import os\n"
                    f"        self.assertEqual(os.environ.get('OMB_DIFF_BASE'), {base!r})\n"
                    "        self.assertEqual(Path('tools/pkg/web/app.js').read_text().strip(), 'export const answer = 42;')\n"
                    "    @unittest.skip('optional environment integration')\n"
                    "    def test_optional(self):\n        pass\n"
                )
                mock_agy = _write_exec(root / "mock-agy", f'''
import json, sys
from pathlib import Path
prompt = next((a[len("--print="):] for a in sys.argv[1:] if a.startswith("--print=")), "")
if "독립 코드 테스터" in prompt:
    Path({test_path!r}).parent.mkdir(parents=True, exist_ok=True)
    Path({test_path!r}).write_text({test_text!r}, encoding="utf-8")
    if {tamper!r}:
        Path({source!r}).write_text("export const answer = 43;\\n", encoding="utf-8")
    out = {{"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None,
           "evidence": ["target regression passed"], "unverified_items": ["optional environment integration skipped", "GUI out of scope"], "next_action": None}}
else:
    Path({source!r}).write_text("export const answer = 42;\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": [{source!r}], "commit_sha": None,
           "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "nested", "structured_output": out}}))
''')
                verify_args = ["--verify-code-test", "--test-cmd", command]
                if explicit_paths is not None:
                    spec_file = root / "verify-spec.json"
                    spec_file.write_text(json.dumps([{
                        "role": "code-tester", "strategy": "code-test-isolated",
                        "test_paths": explicit_paths, "test_commands": [command],
                    }]), encoding="utf-8")
                    verify_args = ["--verify-spec", str(spec_file)]
                with patch.dict(os.environ, {"OMB_AGY_BIN": mock_agy}):
                    code, result = self._run_cli([
                        "--db", str(root / "runner.sqlite3"), "--state-dir", str(root / "state"),
                        "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                        "--readiness", str(rpath), "--selector-state", str(root / "selector.sqlite3"),
                        *verify_args, "--authorize", "--max-retries", "0", "--run-id", "nested",
                    ])
                vr = result["verification_results"]["code-tester"]
                if tamper or explicit_paths is not None:
                    self.assertEqual(code, 1, msg=result)
                    self.assertEqual(result["state"], "BLOCKED")
                    self.assertEqual(vr["verdict"], "unverified")
                    rejected = source if tamper else test_path
                    self.assertIn(f"tester_modified_product_source: {rejected}", vr["findings"])
                else:
                    self.assertEqual(code, 0, msg=result)
                    self.assertEqual(result["state"], "DONE")
                    self.assertEqual(vr["verdict"], "pass")
                    self.assertEqual(result["gate_summary"]["advisory_unverified"], {
                        "code-tester": vr["unverified_items"],
                    })
                    patch_path = root / "state/runs/nested/reports/code-tester-tests.patch"
                    self.assertIn(test_path, patch_path.read_text(encoding="utf-8"))
                    check = subprocess.run(["git", "apply", "--check", str(patch_path)], cwd=repo, capture_output=True)
                    self.assertEqual(check.returncode, 0, msg=check.stderr)
                self.assertFalse((repo / test_path).exists())
                self.assertEqual((repo / source).read_text(encoding="utf-8"), "export const answer = 42;\n")

    def test_code_test_isolated_runs_in_worktree_exports_patch_and_leaves_main_repo_clean(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / ".gitignore").write_text("reports/*.xml\n")
            subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "ignore reports"], cwd=repo, check=True)
            spec = root / "test-spec.json"
            spec.write_text(json.dumps([{
                "role": "code-tester", "strategy": "code-test-isolated",
                "report_paths": ["reports/junit.xml"],
                "test_commands": ["mkdir -p reports && echo '<testsuite/>' > reports/junit.xml && "
                                  "PYTHONPATH=src python3 -B -m unittest discover -s test -v"],
            }]))
            rpath = _seed_readiness(root, ["agy-neon-high"])

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "ct-1",
                "project_root": str(repo),
                "goal": "Fix add to sum a and b",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add(a, b) to return a + b for positive, negative, and zero inputs",
                    "depends_on": [],
                    "acceptance": ["add(2, 3) == 5", "add(-4, 1) == -3"],
                    "verification": ["PYTHONPATH=src python3 -B -m unittest discover -s test -v"],
                    "write_paths": ["src/app.py"],
                    "read_paths": ["test/test_basic.py"],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            cwds_log = root / "cwds.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
cwd = os.getcwd()
with open({str(cwds_log)!r}, "a") as f:
    f.write(json.dumps({{"is_tester": "독립 코드 테스터" in prompt, "cwd": cwd, "has_conv": "--conversation" in args}}) + "\\n")

if "독립 코드 테스터" in prompt:
    # Verify uncommitted worker edit is visible inside the isolated worktree!
    assert "return a + b" in Path("src/app.py").read_text(encoding="utf-8")
    Path("reports").mkdir(exist_ok=True)
    Path("reports/junit.xml").write_text("<testsuite/>")
    Path("test/test_adversarial.py").write_text(
        "import unittest\\nfrom app import add\\n\\nclass AdvTest(unittest.TestCase):\\n"
        "    def test_negative(self):\\n        self.assertEqual(add(-4, 1), -3)\\n"
        "    def test_zero(self):\\n        self.assertEqual(add(0, 0), 0)\\n",
        encoding="utf-8",
    )
    out = {{"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["wrote test_adversarial.py"], "unverified_items": [], "next_action": None}}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-ct", "structured_output": out}}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-spec", str(spec), "--authorize", "--run-id", "run-ct-1",
                ])
                self.assertEqual(code, 0, msg=res)
                self.assertEqual(res["state"], "DONE")
                self.assertEqual(res["verification_results"]["code-tester"]["verdict"], "pass")

                # Verify tester ran in an ephemeral worktree (not main repo) and fresh context
                cwds = [json.loads(line) for line in cwds_log.read_text().splitlines()]
                self.assertEqual(len(cwds), 2)
                self.assertFalse(cwds[0]["is_tester"])
                self.assertTrue(cwds[1]["is_tester"])
                self.assertFalse(cwds[1]["has_conv"])
                self.assertNotEqual(Path(cwds[1]["cwd"]).resolve(), repo.resolve())
                # Worktree must be cleaned up after completion!
                self.assertFalse(Path(cwds[1]["cwd"]).exists())

                # Main repo must NOT be polluted by tester's test file
                self.assertFalse((repo / "test" / "test_adversarial.py").exists())

                # Report & valid git-applicable patch must exist
                report_path = sdir / "runs" / "run-ct-1" / "reports" / "code-test-report.md"
                patch_path = sdir / "runs" / "run-ct-1" / "reports" / "code-tester-tests.patch"
                self.assertTrue(report_path.is_file())
                self.assertTrue(patch_path.is_file())
                rep_text = report_path.read_text(encoding="utf-8")
                self.assertIn("product_source_immutability=verified", rep_text)
                self.assertIn("test/test_adversarial.py", rep_text)
                chk = subprocess.run(["git", "apply", "--check", str(patch_path)], cwd=repo, capture_output=True, text=True)
                self.assertEqual(chk.returncode, 0, msg=chk.stderr)
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_code_test_isolated_rejects_product_source_modification_physically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"])

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "ct-imm",
                "project_root": str(repo),
                "goal": "Fix add",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["ok"],
                    "verification": ["PYTHONPATH=src python3 -B -m unittest discover -s test -v"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            mock_agy = _write_exec(
                root / "mock-agy",
                """
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
if "독립 코드 테스터" in prompt:
    # Tester illegally tampers with product source!
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b + 0  # tampered\\n", encoding="utf-8")
    out = {"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["looks good"], "unverified_items": [], "next_action": None}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}
print(json.dumps({"conversation_id": "conv-imm", "structured_output": out}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-code-test", "--authorize", "--max-retries", "0", "--run-id", "run-ct-imm",
                ])
                self.assertEqual(code, 1, msg=res)
                self.assertEqual(res["state"], "BLOCKED")
                vr = res["verification_results"]["code-tester"]
                self.assertEqual(vr["verdict"], "unverified")
                self.assertIn("code-tester:source_immutability", vr["unverified_items"])
                self.assertTrue(any("tester_modified_product_source: src/app.py" in f for f in vr["findings"]))
                # Main repo product source must NOT have the tampered line!
                self.assertNotIn("tampered", (repo / "src" / "app.py").read_text(encoding="utf-8"))
                rep = (sdir / "runs" / "run-ct-imm" / "reports" / "code-test-report.md").read_text(encoding="utf-8")
                self.assertIn("product_source_immutability=VIOLATED", rep)
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_code_test_isolated_catches_false_pass_and_drives_fix_loop_to_done(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"])

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "ct-fix",
                "project_root": str(repo),
                "goal": "Fix add for all integers including negatives",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add(a, b) for positive and negative numbers",
                    "depends_on": [],
                    "acceptance": ["add(-4, 1) == -3"],
                    "verification": ["PYTHONPATH=src python3 -B -m unittest discover -s test -v"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            worker_prompts = root / "worker_prompts.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
if "독립 코드 테스터" in prompt:
    Path("test/test_neg.py").write_text(
        "import unittest\\nfrom app import add\\n\\nclass NegTest(unittest.TestCase):\\n"
        "    def test_neg(self):\\n        self.assertEqual(add(-4, 1), -3)\\n",
        encoding="utf-8",
    )
    # Even if LLM falsely claims pass, deterministic re-execution catches the failure!
    out = {{"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["claimed ok"], "unverified_items": [], "next_action": None}}
else:
    with open({str(worker_prompts)!r}, "a") as f:
        f.write(json.dumps({{"has_conv": "--conversation" in args, "prompt": prompt}}) + "\\n")
    if "--conversation" not in args:
        # Buggy for negatives, passes BasicTest(2, 3) == 5!
        Path("src/app.py").write_text("def add(a, b):\\n    return abs(a) + abs(b)\\n", encoding="utf-8")
    else:
        Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-fix", "structured_output": out}}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-code-test", "--authorize", "--max-retries", "2", "--run-id", "run-ct-fix",
                ])
                self.assertEqual(code, 0, msg=res)
                self.assertEqual(res["state"], "DONE")
                self.assertEqual(res["retry_count"], 1)
                wprompts = [json.loads(line) for line in worker_prompts.read_text().splitlines()]
                self.assertEqual(len(wprompts), 2)
                self.assertTrue(wprompts[1]["has_conv"])
                self.assertIn("deterministic_test_failed", wprompts[1]["prompt"])
                self.assertIn("code-tester-tests.patch", wprompts[1]["prompt"])
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_code_test_isolated_blocks_all_skipped_unittest_as_unverified(self):
        self._assert_unittest_log_unverified()

    def test_code_test_isolated_blocks_zero_tests_as_unverified(self):
        self._assert_unittest_log_unverified(zero_tests=True)

    def _assert_unittest_log_unverified(self, *, zero_tests=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"])

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "ct-skip",
                "project_root": str(repo),
                "goal": "Fix add",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["ok"],
                    "verification": ["true"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            mock_agy = _write_exec(
                root / "mock-agy",
                """
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
if "독립 코드 테스터" in prompt:
    Path("test/test_lazy.py").write_text(
        "import unittest\\nclass Lazy(unittest.TestCase):\\n"
        "    @unittest.skip('lazy')\\n    def test_nothing(self):\\n        pass\\n",
        encoding="utf-8",
    )
    out = {"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}
print(json.dumps({"conversation_id": "conv-skip", "structured_output": out}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                # Exercise a zero-exit, zero-test log even on Python versions where discovery exits 5.
                test_command = (
                    "python3 -B -c 'import unittest; unittest.TextTestRunner().run(unittest.TestSuite())'"
                    if zero_tests else
                    "PYTHONPATH=src python3 -B -m unittest discover -s test -p test_lazy.py -v"
                )
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-code-test",
                    "--test-cmd", test_command,
                    "--authorize", "--max-retries", "0", "--run-id", "run-ct-skip",
                ])
                self.assertEqual(code, 1, msg=res)
                self.assertEqual(res["state"], "BLOCKED")
                vr = res["verification_results"]["code-tester"]
                self.assertEqual(vr["verdict"], "unverified")
                self.assertTrue(any("unittest_log_unverified" in u for u in vr["unverified_items"]))
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_code_test_isolated_429_cleans_up_worktree_and_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["codex-sol-62", "agy-neon-high"], now=1000)

            stub_selector(self)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "ct-429",
                "project_root": str(repo),
                "goal": "Fix add",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["ok"],
                    "verification": ["PYTHONPATH=src python3 -B -m unittest discover -s test -v"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "preference": "quality",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            mock_codex = _write_exec(
                root / "mock-codex",
                """
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = sys.stdin.read()
out_path = Path(args[args.index("-o") + 1])
if "독립 코드 테스터" in prompt:
    Path("test/test_fallback.py").write_text(
        "import unittest\\nfrom app import add\\nclass FB(unittest.TestCase):\\n    def test_ok(self):\\n        self.assertEqual(add(10, -3), 7)\\n",
        encoding="utf-8",
    )
    out_path.write_text(json.dumps({"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["fallback ok"], "unverified_items": [], "next_action": None}))
    sys.exit(0)
Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
out_path.write_text(json.dumps({"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}))
print(json.dumps({"type": "thread.started", "thread_id": "thr-ct"}))
""",
            )
            mock_agy = _write_exec(
                root / "mock-agy",
                """
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
assert "독립 코드 테스터" in prompt
sys.stderr.write("HTTP 429 rate limit exceeded. Retry-After: 300\\n")
sys.exit(1)
""",
            )
            old_codex = os.environ.get("OMB_CODEX_BIN")
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_CODEX_BIN"] = mock_codex
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                db_path = root / "runner.sqlite3"
                c0, _ = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-code-test", "--dry-run", "--run-id", "run-ct-429",
                ], now_val=1000)
                self.assertEqual(c0, 11)
                c1, r1 = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "approve", "--run-id", "run-ct-429", "--run-now",
                ], now_val=1000)
                self.assertEqual(c1, 0, msg=r1)
                self.assertEqual(r1["state"], "DONE")
                from contextlib import closing
                from omb_runner import store
                with closing(store.connect(db_path)) as conn:
                    attempts = store.list_step_attempts(conn, "run-ct-429")
                self.assertEqual([(a["executor"], a["status"]) for a in attempts
                                  if a["step_name"] == "verify:code-tester:isolated"],
                                 [("agy", "quota_429"), ("codex", "ok")])
                wt_root = sdir / "runs" / "run-ct-429" / "worktrees"
                self.assertEqual(list(wt_root.iterdir()) if wt_root.exists() else [], [])
            finally:
                if old_codex is None:
                    os.environ.pop("OMB_CODEX_BIN", None)
                else:
                    os.environ["OMB_CODEX_BIN"] = old_codex
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_code_test_isolated_copy_ignored_paths_mirrors_prebuilt_binary_and_guards_immutability(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / ".gitignore").write_text("prebuilt/\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "ignore prebuilt"], cwd=repo, check=True)
            # Create a gitignored executable binary in repo
            (repo / "prebuilt").mkdir()
            bin_path = repo / "prebuilt" / "helper-bin"
            bin_path.write_text("#!/bin/sh\necho PREBUILT_OK\n", encoding="utf-8")
            bin_path.chmod(0o755)
            rpath = _seed_readiness(root, ["agy-neon-high"])

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "ct-ign",
                "project_root": str(repo),
                "goal": "Fix add with prebuilt helper",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["ok"],
                    "verification": ["PYTHONPATH=src python3 -B -m unittest discover -s test -v"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            tamper_flag = root / "tamper"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
if "독립 코드 테스터" in prompt:
    helper = Path("prebuilt/helper-bin")
    assert helper.is_file(), "copy_ignored_paths failed to mirror prebuilt/helper-bin"
    out_txt = subprocess.check_output([str(helper)], text=True).strip()
    assert out_txt == "PREBUILT_OK"
    if Path({str(tamper_flag)!r}).exists():
        helper.write_text("#!/bin/sh\\necho TAMPERED\\n", encoding="utf-8")
    else:
        Path("test/test_prebuilt.py").write_text(
            "import subprocess, unittest\\nclass PrebuiltTest(unittest.TestCase):\\n"
            "    def test_bin(self):\\n        self.assertEqual(subprocess.check_output(['./prebuilt/helper-bin'], text=True).strip(), 'PREBUILT_OK')\\n",
            encoding="utf-8",
        )
    out = {{"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["prebuilt ok"], "unverified_items": [], "next_action": None}}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-ign", "structured_output": out}}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                db_path = root / "runner.sqlite3"
                # 1. Clean run mirrors ignored binary and passes DONE
                c1, r1 = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-code-test", "--copy-ignored-path", "prebuilt/helper-bin",
                    "--authorize", "--run-id", "run-ct-ign-ok",
                ])
                self.assertEqual(c1, 0, msg=r1)
                self.assertEqual(r1["state"], "DONE")
                self.assertEqual(r1["verification_results"]["code-tester"]["verdict"], "pass")

                for index, target in enumerate(("src/app.py", "test/test_basic.py", str(bin_path))):
                    rc, result = self._run_cli([
                        "--db", str(db_path), "--state-dir", str(sdir),
                        "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                        "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                        "--verify-code-test", "--copy-ignored-path", "prebuilt/helper-bin",
                        "--test-cmd", f"echo changed >> '{target}'",
                        "--authorize", "--max-retries", "0", "--run-id", f"run-ct-change-{index}",
                    ])
                    self.assertEqual(rc, 1, result)
                    self.assertEqual(result["verification_results"]["code-tester"]["verdict"], "unverified")
                bin_path.write_text("#!/bin/sh\necho PREBUILT_OK\n", encoding="utf-8")

                # 2. Tampering with mirrored ignored binary is caught by SHA-256 immutability gate!
                tamper_flag.write_text("1", encoding="utf-8")
                c2, r2 = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-code-test", "--copy-ignored-path", "prebuilt/helper-bin",
                    "--authorize", "--max-retries", "0", "--run-id", "run-ct-ign-tamper",
                ])
                self.assertEqual(c2, 1, msg=r2)
                self.assertEqual(r2["state"], "BLOCKED")
                vr2 = r2["verification_results"]["code-tester"]
                self.assertEqual(vr2["verdict"], "unverified")
                self.assertTrue(any("prebuilt/helper-bin" in f for f in vr2["findings"]))
                self.assertIn("PREBUILT_OK", bin_path.read_text(encoding="utf-8"))
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_code_test_isolated_removes_stale_patch_on_retry_without_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"])

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "ct-stale-patch",
                "project_root": str(repo),
                "goal": "Fix add and clean stale tester patch on retry",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["add(2, 3) == 5"],
                    "verification": ["PYTHONPATH=src python3 -B -m unittest discover -s test -v"],
                    "write_paths": ["src/app.py"],
                    "read_paths": ["test/test_basic.py"],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            marker = root / "retry-marker"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
marker = Path({str(marker)!r})
if "독립 코드 테스터" in prompt:
    if not marker.exists():
        marker.write_text("1", encoding="utf-8")
        Path("test/test_extra.py").write_text(
            "import unittest\\nclass Extra(unittest.TestCase):\\n    def test_fail(self):\\n        self.assertEqual(1, 2)\\n",
            encoding="utf-8",
        )
        out = {{"role": "code-tester", "verdict": "fail", "findings": ["extra failed"], "checked_sha": None, "evidence": ["ran"], "unverified_items": [], "next_action": "fix"}}
    else:
        out = {{"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ran"], "unverified_items": [], "next_action": None}}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-stale", "structured_output": out}}))
""",
            )
            with patch.dict(os.environ, {"OMB_AGY_BIN": mock_agy}):
                sdir = root / "rstate"
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-code-test", "--authorize", "--max-retries", "1", "--run-id", "run-stale-patch",
                ])
            self.assertEqual(code, 0, msg=res)
            self.assertEqual(res["state"], "DONE")
            self.assertEqual(res["retry_count"], 1)
            reports_dir = sdir / "runs" / "run-stale-patch" / "reports"
            report_text = (reports_dir / "code-test-report.md").read_text(encoding="utf-8")
            self.assertIn("test_patch_path=none", report_text)
            self.assertFalse((reports_dir / "code-tester-tests.patch").exists())

    def test_code_test_isolated_enforces_vitest_and_node_test_logs(self):
        cases = [
            (
                "vitest",
                " Test Files  0 passed (0)\n      Tests  0 passed (0)\n   Start at  21:08:41\n   Duration  10ms\n",
                " Test Files  1 passed (1)\n      Tests  4 passed (4)\n   Start at  21:08:41\n   Duration  120ms\n",
            ),
            (
                "node-test",
                "ℹ tests 0\nℹ suites 0\nℹ pass 0\nℹ fail 0\nℹ cancelled 0\nℹ skipped 0\nℹ todo 0\nℹ duration_ms 1.0\n",
                "ℹ tests 4\nℹ suites 1\nℹ pass 4\nℹ fail 0\nℹ cancelled 0\nℹ skipped 0\nℹ todo 0\nℹ duration_ms 10.0\n",
            ),
        ]
        for fmt, bad_output, good_output in cases:
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / "repo"
                _init_git_repo(repo)
                rpath = _seed_readiness(root, ["agy-neon-high"])

                flag = root / "good"
                fake_bin = root / "bin"
                fake_bin.mkdir()
                # The main checkout passes preflight. Exercise the isolated tester's
                # own log validation by varying the output only in its worktree.
                fake_js = (
                    "import pathlib, sys\n"
                    f"main_checkout = pathlib.Path.cwd().resolve() == pathlib.Path({str(repo.resolve())!r})\n"
                    f"passed = main_checkout or pathlib.Path({str(flag)!r}).exists()\n"
                    f"sys.stdout.write({good_output!r} if passed else {bad_output!r})\n"
                )
                if fmt == "vitest":
                    _write_exec(fake_bin / "vitest", fake_js)
                    test_cmd = f"{fake_bin / 'vitest'} run"
                else:
                    _write_exec(fake_bin / "node", fake_js)
                    test_cmd = f"{fake_bin / 'node'} --test test/test_sample.mjs"

                plan_path = root / "plan.json"
                plan_path.write_text(json.dumps({
                    "schema_version": 1,
                    "plan_id": f"ct-{fmt}",
                    "project_root": str(repo),
                    "goal": f"Test {fmt} log gate",
                    "tasks": [{
                        "task_id": "t1",
                        "title": "Fix add",
                        "goal": "Fix add",
                        "depends_on": [],
                        "acceptance": ["ok"],
                        "verification": [test_cmd],
                        "write_paths": ["src/app.py"],
                        "read_paths": [],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "requested_profile": "agy-neon-high",
                        "role": "worker",
                    }],
                }), encoding="utf-8")

                mock_agy = _write_exec(
                    root / "mock-agy",
                    """
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
if "독립 코드 테스터" in prompt:
    out = {"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}
print(json.dumps({"conversation_id": "conv-js", "structured_output": out}))
""",
                )
                with patch.dict(os.environ, {"OMB_AGY_BIN": mock_agy}):
                    c_bad, r_bad = self._run_cli([
                        "--db", str(root / "runner.sqlite3"), "--state-dir", str(root / "rstate"),
                        "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                        "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                        "--verify-code-test", "--authorize", "--max-retries", "0", "--run-id", f"run-{fmt}-bad",
                    ])
                    self.assertEqual(c_bad, 1, msg=r_bad)
                    self.assertEqual(r_bad["state"], "BLOCKED")
                    self.assertEqual(r_bad["verification_results"]["code-tester"]["verdict"], "unverified")

                    flag.write_text("1", encoding="utf-8")
                    c_ok, r_ok = self._run_cli([
                        "--db", str(root / "runner.sqlite3"), "--state-dir", str(root / "rstate"),
                        "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                        "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                        "--verify-code-test", "--authorize", "--max-retries", "0", "--run-id", f"run-{fmt}-ok",
                    ])
                    self.assertEqual(c_ok, 0, msg=r_ok)
                    self.assertEqual(r_ok["state"], "DONE")
                    self.assertEqual(r_ok["gate_summary"]["checks"]["verification"][0]["test_log"]["result"]["format"], fmt)

    def test_snapshot_worktree_files_ignores_ephemeral_caches_and_tracks_product_files(self):
        with tempfile.TemporaryDirectory() as directory:
            wt = Path(directory)
            subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
            tracked_files = [
                ".cache/product/data.json",
                ".coverage.product",
                "src/app.py",
                "package.json",
                "package-lock.json",
                "node_modules/pkg/index.js",
                "src/coverage_helper.py",
            ]
            ignored_files = [
                "__pycache__/app.cpython-312.pyc",
                "src/app.pyc",
                ".DS_Store",
                "node_modules/.vite/vitest/results.json",
                ".vite/deps/chunk.js",
                ".vitest/state.json",
                ".pytest_cache/v/cache/nodeids",
                ".mypy_cache/3.12/app.meta.json",
                ".ruff_cache/0.1/cache",
                ".cache/tool/data.json",
                "node_modules/.cache/babel/entry.json",
                ".coverage",
                ".coverage.host.12345.67890",
            ]
            for rel in [*tracked_files, *ignored_files]:
                fp = wt / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(f"content:{rel}\n", encoding="utf-8")

            subprocess.run(["git", "add", "-f", "--", *tracked_files], cwd=wt, check=True)
            snap = _snapshot_worktree_files(wt)
            self.assertEqual(sorted(snap.keys()), sorted(tracked_files))

    def test_code_test_isolated_ignores_ephemeral_caches_but_blocks_product_edits(self):
        for tamper in ("", "product", "tester-head", "command-head", "tester-index", "command-index"):
            with self.subTest(tamper=tamper), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / "repo"
                _init_git_repo(repo)
                (repo / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
                subprocess.run(["git", "add", "package.json"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "add package.json"], cwd=repo, check=True)
                rpath = _seed_readiness(root, ["agy-neon-high"])

                plan_path = root / "plan.json"
                plan_path.write_text(json.dumps({
                    "schema_version": 1,
                    "plan_id": "ct-cache",
                    "project_root": str(repo),
                    "goal": "Fix add",
                    "tasks": [{
                        "task_id": "t1",
                        "title": "Fix add",
                        "goal": "Fix add",
                        "depends_on": [],
                        "acceptance": ["add(2, 3) == 5"],
                        "verification": ["PYTHONPATH=src python3 -B -m unittest discover -s test -v"],
                        "write_paths": ["src/app.py"],
                        "read_paths": ["test/test_basic.py"],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "requested_profile": "agy-neon-high",
                        "role": "worker",
                    }],
                }), encoding="utf-8")

                mock_agy = _write_exec(
                    root / "mock-agy",
                    f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
if "독립 코드 테스터" in prompt:
    cache_files = [
        "node_modules/.vite/vitest/results.json",
        ".vitest/state.json",
        ".pytest_cache/v/cache/nodeids",
        ".mypy_cache/3.12/app.meta.json",
        ".ruff_cache/0.1/cache",
        "node_modules/.cache/babel/entry.json",
        ".coverage",
        ".coverage.host.1234",
    ]
    for rel in cache_files:
        fp = Path(rel)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("ephemeral\\n", encoding="utf-8")
    Path("test/test_cache_ok.py").write_text(
        "import unittest\\nfrom app import add\\nclass CacheOkTest(unittest.TestCase):\\n"
        "    def test_sum(self):\\n        self.assertEqual(add(2, 3), 5)\\n",
        encoding="utf-8",
    )
    if {tamper!r} == "tester-index":
        import subprocess
        subprocess.run(["git", "update-index", "--chmod=+x", "package.json"], check=True)
    if {tamper!r} == "tester-head":
        import subprocess
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "move HEAD"], check=True)
    if {tamper!r} == "product":
        Path("package.json").write_text('{{"name": "tampered"}}\\n', encoding="utf-8")
    out = {{"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-cache", "structured_output": out}}))
""",
                )
                sdir = root / "rstate"
                run_id = f"run-ct-cache-{'tamper' if tamper else 'clean'}"
                # An unmatched glob expands literally in /bin/sh but fails under default zsh.
                command = "printf '%s' missing-*.zzz >/dev/null && PYTHONPATH=src python3 -B -m unittest discover -s test -v"
                if tamper == "command-index":
                    command = "git update-index --chmod=+x package.json && " + command
                if tamper == "command-head":
                    command = "git commit -q --allow-empty -m moved && " + command
                with patch.dict(os.environ, {"OMB_AGY_BIN": mock_agy}):
                    code, res = self._run_cli([
                        "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                        "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                        "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                        "--verify-code-test", "--test-cmd", command, "--authorize", "--max-retries", "0", "--run-id", run_id,
                    ])
                report_text = (sdir / "runs" / run_id / "reports" / "code-test-report.md").read_text(encoding="utf-8")
                vr = res["verification_results"]["code-tester"]
                if tamper.endswith(("-head", "-index")):
                    self.assertEqual(code, 1, msg=res)
                    self.assertEqual(res["state"], "BLOCKED")
                    self.assertEqual(vr["verdict"], "unverified")
                    self.assertIn("checkout_changed_or_unavailable", vr["findings"])
                elif tamper:
                    self.assertEqual(code, 1, msg=res)
                    self.assertEqual(res["state"], "BLOCKED")
                    self.assertEqual(vr["verdict"], "unverified")
                    self.assertIn("product_source_immutability=VIOLATED", report_text)
                    self.assertIn('illegal_product_changes=["package.json"]', report_text)
                    self.assertIn("tester_modified_product_source: package.json", vr["findings"])
                else:
                    self.assertEqual(code, 0, msg=res)
                    self.assertEqual(res["state"], "DONE")
                    self.assertEqual(vr["verdict"], "pass")
                    self.assertIn("product_source_immutability=verified", report_text)

    def test_synthesize_python_test_commands_django_pytest_unittest(self):
        from omb_runner.verifiers import code_test

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Django repo (tests/runtests.py present)
            dj = root / "django_repo"
            (dj / "tests" / "i18n").mkdir(parents=True)
            (dj / "tests" / "runtests.py").write_text("", encoding="utf-8")
            (dj / "tests" / "i18n" / "test_foo.py").write_text("", encoding="utf-8")
            dj_cmds = code_test._synthesize_python_test_commands(
                dj,
                ["tests/i18n/test_foo.py", "tests/runtests.py", "tests/i18n/__init__.py"],
                target_python="/opt/miniconda3/envs/testbed/bin/python",
                quote_python=True,
            )
            self.assertEqual(
                dj_cmds,
                ["PYTHONPATH=. /opt/miniconda3/envs/testbed/bin/python tests/runtests.py --parallel 1 i18n i18n.test_foo"],
            )

            # 2) Pytest repo (pytest.ini + _python_has_pytest True)
            pt = root / "pytest_repo"
            (pt / "tests").mkdir(parents=True)
            (pt / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
            (pt / "src").mkdir()
            with patch.object(code_test, "_python_has_pytest", return_value=True):
                pt_cmds = code_test._synthesize_python_test_commands(
                    pt,
                    ["tests/test_b.py", "tests/test_a.py"],
                    target_python="/opt/env/bin/python",
                    quote_python=True,
                )
            self.assertEqual(
                pt_cmds,
                ["PYTHONPATH=src /opt/env/bin/python -B -m pytest -q tests/test_a.py tests/test_b.py"],
            )

            # 3) Standard unittest repo fallback
            ut = root / "unittest_repo"
            (ut / "tests").mkdir(parents=True)
            with patch.object(code_test, "_python_has_pytest", return_value=False):
                ut_cmds = code_test._synthesize_python_test_commands(
                    ut,
                    ["tests/test_unit.py"],
                    target_python="/usr/bin/python3",
                    quote_python=False,
                )
            self.assertEqual(
                ut_cmds,
                ["/usr/bin/python3 -B -m unittest discover -s tests -v"],
            )

            # 4) Ansible-like lib/ + test/units/conftest.py layout
            ans = root / "ansible_repo"
            (ans / "lib").mkdir(parents=True)
            (ans / "test" / "units" / "vars").mkdir(parents=True)
            (ans / "test" / "units" / "conftest.py").write_text("", encoding="utf-8")
            with patch.object(code_test, "_python_has_pytest", return_value=True):
                ans_pt_cmds = code_test._synthesize_python_test_commands(
                    ans,
                    ["test/units/vars/test_foo.py"],
                    target_python="/usr/local/bin/python3",
                    quote_python=True,
                )
            self.assertEqual(
                ans_pt_cmds,
                ["PYTHONPATH=lib:test /usr/local/bin/python3 -B -m pytest -q test/units/vars/test_foo.py"],
            )
            with patch.object(code_test, "_python_has_pytest", return_value=False):
                ans_ut_cmds = code_test._synthesize_python_test_commands(
                    ans,
                    ["test/units/vars/test_foo.py"],
                    target_python="/usr/local/bin/python3",
                    quote_python=True,
                )
            self.assertEqual(
                ans_ut_cmds,
                ["PYTHONPATH=lib:test /usr/local/bin/python3 -B -m unittest discover -s test/units/vars -v"],
            )

    def test_code_test_isolated_honors_target_python_bin_outside_deliver_mode(self):
        from omb_runner.verifiers import code_test

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / "tests" / "i18n").mkdir(parents=True)
            (repo / "tests" / "runtests.py").write_text("", encoding="utf-8")
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "init django-like"], cwd=repo, check=True)

            fake_py = root / "target python"
            fake_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_py.chmod(0o755)
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1, "plan_id": "tp", "project_root": str(repo), "goal": "test",
                "tasks": [{
                    "task_id": "t1", "title": "t", "goal": "g", "depends_on": [],
                    "acceptance": ["ok"], "verification": ["git diff --check HEAD"], "write_paths": ["src/app.py"],
                    "read_paths": [], "resources": [], "required_tools": ["repository", "shell"],
                    "environment": "local", "requested_profile": "agy-neon-high", "role": "worker",
                }],
            }), encoding="utf-8")
            rpath = _seed_readiness(root, ["agy-neon-high"])
            mock_agy = _write_exec(
                root / "mock-agy",
                """
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
if "독립 코드 테스터" in prompt:
    Path("tests/i18n").mkdir(parents=True, exist_ok=True)
    Path("tests/i18n/test_added.py").write_text("def test_ok():\\n    pass\\n", encoding="utf-8")
    out = {"role": "code-tester", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}
else:
    Path("src/app.py").write_text("x = 2\\n", encoding="utf-8")
    out = {"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}
print(json.dumps({"conversation_id": "conv-tp", "structured_output": out}))
""",
            )
            seen_cmds = []

            def spy_run(cmd, **kwargs):
                seen_cmds.append(cmd)
                return 0, False

            with patch.dict(os.environ, {"OMB_AGY_BIN": mock_agy, "OMB_TARGET_PYTHON_BIN": str(fake_py)}), \
                 patch.object(code_test._pkg().integrations, "run_verification_command", side_effect=spy_run):
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(root / "rstate"),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-code-test", "--test-cmd", "git diff --check HEAD",
                    "--authorize", "--max-retries", "0", "--run-id", "run-tp-1",
                ])
            self.assertEqual(code, 0, msg=res)
            self.assertTrue(
                any(shlex.quote(str(fake_py)) in c and "tests/runtests.py --parallel 1 i18n.test_added" in c for c in seen_cmds),
                msg=seen_cmds,
            )

            # Verify code_test.py guards OMB_TARGET_PYTHON_BIN off when deliver_mode is True
            import inspect
            src_text = inspect.getsource(code_test._run_code_test_isolated)
            self.assertIn(
                'env_target_py = "" if deliver_mode else (os.environ.get("OMB_TARGET_PYTHON_BIN") or "").strip()',
                src_text,
            )


if __name__ == "__main__":
    unittest.main()
