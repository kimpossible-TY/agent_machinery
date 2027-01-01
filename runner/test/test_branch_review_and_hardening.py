from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import cli as runner_cli
from omb_runner import repo_profile, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RunnerConfig


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _commit_file(repo: Path, rel: str, content: str, message: str = "update") -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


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


class BranchReviewAndHardeningTests(IsolatedRunnerTestCase):
    def _run_cli(self, argv: list[str], *, now_val: int = 1000) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_cli.main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def test_mirror_file_replaced_with_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, mirror = root / "repo", root / "mirror"
            _init_git_repo(repo)
            _init_git_repo(mirror)
            path = repo / "src/app.py"
            path.unlink()
            path.mkdir()
            (path / "child").write_text("new")
            verifiers._mirror_dirty_working_tree(repo, mirror)
            self.assertEqual((mirror / "src/app.py/child").read_text(), "new")

    def test_mirror_directory_replaced_with_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, mirror = root / "repo", root / "mirror"
            _init_git_repo(repo)
            _init_git_repo(mirror)
            (repo / "src/app.py").unlink()
            (repo / "src").rmdir()
            (repo / "src").write_text("replacement")
            verifiers._mirror_dirty_working_tree(repo, mirror)
            self.assertEqual((mirror / "src").read_text(), "replacement")

    def test_ignored_tree_does_not_follow_nested_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, mirror = root / "repo", root / "mirror"
            (repo / "tools").mkdir(parents=True)
            mirror.mkdir()
            link = repo / "tools/link"
            link.symlink_to("helper")
            verifiers._mirror_ignored_paths(repo, mirror, ["tools"])
            self.assertEqual((mirror / "tools/link").readlink(), Path("helper"))
            link.unlink()
            link.symlink_to("../../external")
            with self.assertRaises(ValueError):
                verifiers._mirror_ignored_paths(repo, mirror, ["tools"])

    def test_failed_worktree_creation_removes_partial_registration(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, mirror = Path(directory) / "repo", Path(directory) / "mirror"
            base = _init_git_repo(repo)
            run = subprocess.run

            def timeout_after_creation(argv, **kwargs):
                result = run(argv, **kwargs)
                if "worktree" in argv and "add" in argv:
                    raise subprocess.TimeoutExpired(argv, 60)
                return result

            with patch.object(subprocess, "run", side_effect=timeout_after_creation):
                with self.assertRaises(subprocess.TimeoutExpired):
                    verifiers._create_isolated_worktree(repo, mirror, base)
            self.assertFalse(mirror.exists())
            self.assertNotIn(str(mirror.resolve()), _git(repo, "worktree", "list").stdout)

    def test_isolated_checkout_never_replaces_an_existing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, mirror = Path(directory) / "repo", Path(directory) / "mirror"
            base = _init_git_repo(repo)
            mirror.mkdir()
            (mirror / "keep").write_text("owned elsewhere")
            with self.assertRaises(RuntimeError):
                verifiers._create_isolated_worktree(repo, mirror, base)
            self.assertEqual((mirror / "keep").read_text(), "owned elsewhere")

    def test_isolated_index_matches_staged_rename_and_partial_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, mirror = Path(directory) / "repo", Path(directory) / "mirror"
            base = _init_git_repo(repo)
            _git(repo, "mv", "src/app.py", "moved.py")
            (repo / "added.py").write_text("staged")
            _git(repo, "add", "added.py")
            (repo / "added.py").write_text("unstaged")
            (repo / "intent.py").write_text("intent")
            _git(repo, "add", "-N", "intent.py")
            _git(repo, "update-index", "--assume-unchanged", "moved.py")
            (repo / "moved.py").write_text("hidden edit")
            try:
                verifiers._create_isolated_worktree(repo, mirror, base)
                for args in (("write-tree",), ("ls-files", "--stage"), ("diff", "--cached"), ("diff",)):
                    self.assertEqual(_git(repo, *args).stdout, _git(mirror, *args).stdout)
                self.assertEqual(_git(mirror, "show", ":added.py").stdout, "staged")
                self.assertEqual((mirror / "added.py").read_text(), "unstaged")
                self.assertEqual((mirror / "moved.py").read_text(), "hidden edit")
            finally:
                verifiers._cleanup_isolated_worktree(repo, mirror)

    def test_mirror_staged_delete_and_rename_with_replacements(self):
        for rename in (False, True):
            with self.subTest(rename=rename), tempfile.TemporaryDirectory() as directory:
                repo, mirror = Path(directory) / "repo", Path(directory) / "mirror"
                _init_git_repo(repo)
                _init_git_repo(mirror)
                path = repo / "src/app.py"
                if rename:
                    _git(repo, "mv", "src/app.py", "moved.py")
                    path.parent.mkdir(exist_ok=True)
                    path.mkdir()
                    (path / "child").write_text("new")
                else:
                    _git(repo, "rm", "src/app.py")
                    path.parent.mkdir(exist_ok=True)
                    (repo / ".gitignore").write_text("src/app.py\n")
                    path.write_text("local")
                verifiers._mirror_dirty_working_tree(repo, mirror)
                if rename:
                    self.assertEqual((mirror / "src/app.py/child").read_text(), "new")
                else:
                    self.assertFalse((mirror / "src/app.py").exists())

    def test_staged_directory_link_does_not_delete_target(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, mirror = Path(directory) / "repo", Path(directory) / "mirror"
            for checkout in (repo, mirror):
                _init_git_repo(checkout)
                (checkout / "other").mkdir()
                (checkout / "other/app.py").write_text("keep")
                _git(checkout, "add", "other")
                _git(checkout, "commit", "-m", "target")
            _git(repo, "rm", "src/app.py")
            (repo / "src").symlink_to("other")
            _git(repo, "add", "-A")
            verifiers._mirror_dirty_working_tree(repo, mirror)
            self.assertTrue((mirror / "src").is_symlink())
            self.assertEqual((mirror / "other/app.py").read_text(), "keep")

    def test_snapshot_detects_directory_link_retargeting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            link = root / "link"
            for name in ("first", "second"):
                (root / name).mkdir()
                link.symlink_to(name)
                self.assertEqual(verifiers._snapshot_worktree_files(root), {"link": "symlink:" + name})
                link.unlink()
            self.assertEqual(verifiers._snapshot_worktree_files(root), {})

    def test_mirror_relative_link_without_following_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, mirror = root / "repo", root / "mirror"
            _init_git_repo(repo)
            mirror.mkdir()
            (repo / "link").symlink_to("a.txt")
            (mirror / "link").symlink_to("old")
            (repo / "dirlink").symlink_to("src")
            self.assertEqual(verifiers._snapshot_worktree_files(repo)["dirlink"], "symlink:src")
            verifiers._mirror_dirty_working_tree(repo, mirror)
            self.assertEqual((mirror / "link").readlink(), Path("a.txt"))
            (repo / "link").unlink()
            (repo / "link").symlink_to("../external")
            with self.assertRaises(ValueError):
                verifiers._mirror_dirty_working_tree(repo, mirror)

    def test_merge_rejects_hidden_edits_and_isolation_sees_them(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as directory:
                repo, mirror = Path(directory) / "repo", Path(directory) / "mirror"
                base = _init_git_repo(repo)
                _git(repo, "update-index", flag, "src/app.py")
                self.assertTrue(state_machine._check_merge_checkout(str(repo), base))
                (repo / "src/app.py").write_text("not committed")
                self.assertFalse(state_machine._check_merge_checkout(str(repo), base))
                try:
                    verifiers._create_isolated_worktree(repo, mirror, base)
                    self.assertEqual((mirror / "src/app.py").read_text(), "not committed")
                finally:
                    verifiers._cleanup_isolated_worktree(repo, mirror)

    def test_index_only_edit_in_review_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            base = _init_git_repo(repo)
            path = repo / "src/app.py"
            before = path.read_bytes()
            path.write_text("staged only")
            _git(repo, "add", "src/app.py")
            path.write_bytes(before)
            run = {"repo_root": str(repo), "base_sha": base, "context": {"task_snapshot": {}}}
            bundle = verifiers._capture_diff_bundle(RunnerConfig(), run, {"role": "review"}, root / "run")
            self.assertEqual(bundle["changed_files"], ["src/app.py"])
            self.assertIn("staged only", bundle["inline_excerpt"])

    def test_assumed_file_edits_change_review_diff_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            base = _init_git_repo(repo)
            _git(repo, "update-index", "--assume-unchanged", "src/app.py")
            run = {"repo_root": str(repo), "base_sha": base, "context": {"task_snapshot": {}}}
            original = verifiers.integrations.policy_snapshot(str(repo), base)
            (repo / "src/app.py").write_text("local edit")
            changed = verifiers.integrations.policy_snapshot(str(repo), base)
            self.assertIsNotNone(changed)
            self.assertNotEqual(original, changed)
            bundle = verifiers._capture_diff_bundle(RunnerConfig(), run, {"role": "review"}, root / "run")
            self.assertEqual(bundle["changed_files"], ["src/app.py"])
            self.assertIn("local edit", bundle["inline_excerpt"])
            self.assertEqual(state_machine._policy_paths(str(repo), base), ["src/app.py"])
            (repo / "src/app.py").write_text("later edit")
            self.assertNotEqual(changed, verifiers.integrations.policy_snapshot(str(repo), base))
            self.assertTrue(_git(repo, "ls-files", "-v", "src/app.py").stdout.startswith("h "))

    def test_diff_preserves_link_and_bounds_utf8_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            sha = _init_git_repo(repo)
            (root / "external").write_text("not included")
            (repo / "link").symlink_to("../external")
            run = {"repo_root": str(repo), "base_sha": sha, "context": {"task_snapshot": {}}}
            def capture():
                return verifiers._capture_diff_bundle(RunnerConfig(), run, {"role": "review"}, root / "run")
            link = capture()
            self.assertEqual(link["changed_files"], ["link"])
            self.assertIn("../external", link["inline_excerpt"])
            self.assertNotIn("not included", link["inline_excerpt"])
            (repo / "doc").write_text("한글" * 400)
            with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", 1500), patch.object(verifiers, "MAX_INLINE_DIFF_BYTES", 201):
                bundle = capture()
            self.assertTrue(bundle["file_truncated"] and bundle["inline_truncated"])
            self.assertLessEqual(bundle["diff_path"].stat().st_size, 1500)
            self.assertLessEqual(len(bundle["inline_excerpt"].encode()), 201)

    def test_diff_command_failure_is_unverified(self):
        from omb_runner.verifiers.common import capture_review_diff
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = {"repo_root": str(root), "base_sha": "base", "current_sha": "candidate"}
            ctx = {}
            with patch.object(subprocess, "check_output", side_effect=[b"stat", b"file", subprocess.CalledProcessError(1, "git")]):
                self.assertIsNone(capture_review_diff(RunnerConfig(), run, ctx, {"role": "review"}, root))
            self.assertEqual(ctx["verification_results"]["review"]["verdict"], "unverified")
            self.assertFalse(list((root / "logs").glob("*.patch")))

    def test_diff_bundle_preserves_over_64kib_includes_untracked_and_emits_truncation_banner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            repo = root / "large-diff-repo"
            base_sha = _init_git_repo(repo)

            # Create >70 KiB tracked diff + an untracked new regular file
            big_payload = "".join(f"LINE_{i:04d} = '{'x' * 70}'\n" for i in range(900))
            cur_sha = _commit_file(repo, "src/big_module.py", big_payload, "add large module")
            (repo / "image.bin").write_bytes(b"\0" + bytes(range(256)) * 250)
            _git(repo, "add", "image.bin")
            (repo / "src" / "new_untracked.py").write_text("NEW_UNTRACKED_SENTINEL = True\n", encoding="utf-8")

            run = {
                "run_id": "diff-big",
                "repo_root": str(repo),
                "base_sha": base_sha,
                "current_sha": cur_sha,
                "context": {"task_snapshot": {"write_paths": ["src/big_module.py"]}},
            }
            run_dir = state_dir / "runs" / "diff-big"
            bundle = verifiers._capture_diff_bundle(
                config,
                run,
                {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": False},
                run_dir,
            )

            patch_path = Path(bundle["diff_path"])
            self.assertTrue(patch_path.is_file())
            self.assertEqual(json.loads(bundle["paths_file"].read_text()), bundle["changed_files"])
            patch_text = patch_path.read_text(encoding="utf-8")
            self.assertNotIn("GIT binary patch", patch_text)
            self.assertIn("image.bin", patch_text)
            # Must NOT silently truncate at 64 KiB!
            self.assertGreater(len(patch_text), 70 * 1024)
            # Untracked new file must be included alongside tracked diffs
            self.assertIn("src/big_module.py", bundle["changed_files"])
            self.assertIn("src/new_untracked.py", bundle["changed_files"])
            self.assertIn("NEW_UNTRACKED_SENTINEL = True", patch_text)
            from omb_runner.verifiers.common import review_fingerprint
            fingerprint = review_fingerprint(run, run_dir, config)
            self.assertIsNotNone(fingerprint)
            (repo / "src/new_untracked.py").chmod(0o755)
            self.assertNotEqual(fingerprint, review_fingerprint(run, run_dir, config))
            executable = verifiers._capture_diff_bundle(config, run, {"role": "code-reviewer"}, run_dir)
            self.assertIn("new file mode 100755", Path(executable["diff_path"]).read_text())
            self.assertIn("src/big_module.py", bundle["diff_stat"])
            # Explicit truncation banner emitted for >24 KiB inline excerpt
            self.assertTrue(bundle["inline_truncated"])
            self.assertIn("INLINE DIFF TRUNCATED", bundle["truncation_banner"])
            self.assertIn(str(patch_path), bundle["truncation_banner"])
            self.assertLessEqual(len(bundle["inline_excerpt"]), verifiers.MAX_INLINE_DIFF_BYTES)

    def test_code_review_deep_branch_review_base_and_s1_s5_prompt_checklists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            repo = root / "branch-repo"
            main_sha = _init_git_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat/multi-slice")

            # Slice 1: server change (>30 KiB so truncation banner triggers)
            big_server = "def handle_sse():\n    pass\n" + "".join(
                f"SERVER_ROW_{i:04d} = '{'s' * 60}'\n" for i in range(450)
            )
            c1 = _commit_file(repo, "src/server.py", big_server, "slice 1 server")
            # Slice 2: client change
            c2 = _commit_file(repo, "src/client.js", "export function onEof() { return 'reconnect'; }\n", "slice 2 client")
            # Slice 3: small test commit (run base_sha = c2, review_base = main)
            c3 = _commit_file(repo, "tests/test_e2e.py", "def test_smoke():\n    assert True\n", "slice 3 test")

            conn = store.connect(config.db_path)
            self.addCleanup(conn.close)
            run = store.create_run(
                conn,
                run_id="rev-branch",
                plan_id="p1",
                task_id="t3",
                repo_root=str(repo),
                base_sha=c2,
                context={
                    "review_base_ref": "main",
                    "review_base_sha": main_sha,
                    "task_snapshot": {
                        "goal": "Finalize multi-slice branch",
                        "acceptance": ["all slices consistent"],
                        "write_paths": ["tests/test_e2e.py"],
                    },
                    "verifier_substeps": {},
                    "verification_results": {},
                },
                now=1000,
            )
            run["current_sha"] = c3

            captured_prompts: dict[str, str] = {}

            def fake_run_cli(req, cfg):
                captured_prompts[req.step_name] = req.prompt
                return CliResult(
                    status="ok",
                    exit_code=0,
                    session_id=None,
                    stdout_log_path=None,
                    stderr_log_path=None,
                    error_detail=None,
                    retry_after_sec=None,
                    structured_output={
                        "role": "code-reviewer",
                        "verdict": "pass",
                        "findings": [],
                        "checked_sha": c3,
                        "evidence": ["audited full branch patch"],
                        "unverified_items": [],
                        "next_action": None,
                    },
                )

            cand = {"id": "p1", "executor": "codex", "model": "m1", "effort": "low", "quota_group": "g1"}
            spec = {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": False}
            ctx = dict(run["context"])
            with patch.object(verifiers, "_capture_diff_bundle") as capture:
                _, unavailable, _ = verifiers._run_code_review_deep(
                    conn, config, run, ctx, spec, pick_candidate_fn=lambda *_: None,
                    next_attempt_fn=store.next_attempt_number, now_fn=lambda: 1000)
                self.assertEqual(unavailable, "no_candidate")
                capture.assert_not_called()
            with patch.object(verifiers, "run_cli", side_effect=fake_run_cli):
                _, outcome, _ = verifiers._run_code_review_deep(
                    conn,
                    config,
                    run,
                    ctx,
                    spec,
                    pick_candidate_fn=lambda c, s: cand,
                    next_attempt_fn=store.next_attempt_number,
                    now_fn=lambda: 1000,
                )

            self.assertEqual(outcome, "done")
            vr = ctx["verification_results"]["code-reviewer"]
            self.assertEqual(vr["verdict"], "pass")
            self.assertEqual(vr["review_base_sha"], main_sha)
            self.assertEqual(vr["changed_files_count"], 3)

            patches = list((state_dir / "runs" / "rev-branch" / "logs").glob("code-review-diff-*.patch"))
            self.assertEqual(len(patches), 1)
            expected_patch = str(patches[0])
            self.assertIn("SERVER_ROW_0449", patches[0].read_text(encoding="utf-8"))
            for step in ("verify:code-reviewer:finder1", "verify:code-reviewer:finder2", "verify:code-reviewer:synth"):
                prompt = captured_prompts[step]
                self.assertIn(f"{main_sha}..{c3}", prompt)
                self.assertIn(expected_patch, prompt)
                self.assertIn("src/server.py", prompt)
                self.assertIn("src/client.js", prompt)
                self.assertIn("tests/test_e2e.py", prompt)
                self.assertIn("INLINE DIFF TRUNCATED", prompt)
                self.assertFalse("SERVER_ROW_0449" in prompt, f"{step} received patch content beyond the excerpt")

            # Check S1–S5 specific audit directives
            self.assertIn("503", captured_prompts["verify:code-reviewer:finder1"])
            self.assertIn("SSE", captured_prompts["verify:code-reviewer:finder1"])
            self.assertIn("OpenSpec", captured_prompts["verify:code-reviewer:finder1"])
            self.assertIn("중복", captured_prompts["verify:code-reviewer:finder2"])
            self.assertIn("OpenSpec", captured_prompts["verify:code-reviewer:finder2"])

            report = next(Path(e) for e in vr["evidence"] if e.endswith("code-review-deep.md")).read_text(encoding="utf-8")
            self.assertIn(f"review_revision={main_sha}..{c3}", report)
            self.assertIn("changed_files_count=3", report)

            # Invalid explicit review_base returns unverified cleanly
            bad_ctx = dict(run["context"])
            bad_ctx["verifier_substeps"] = {}
            bad_ctx["verification_results"] = {}
            bad_spec = {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": False, "review_base": "refs/does/not/exist"}
            _, bad_outcome, _ = verifiers._run_code_review_deep(
                conn,
                config,
                run,
                bad_ctx,
                bad_spec,
                pick_candidate_fn=lambda c, s: cand,
                next_attempt_fn=store.next_attempt_number,
                now_fn=lambda: 1001,
            )
            self.assertEqual(bad_outcome, "done")
            self.assertEqual(bad_ctx["verification_results"]["code-reviewer"]["verdict"], "unverified")
            self.assertIn("invalid_review_base:refs/does/not/exist", bad_ctx["verification_results"]["code-reviewer"]["findings"][0])

    def test_deep_review_spec_review_base_does_not_overwrite_run_review_base(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            repo = root / "base-ownership-repo"
            run_base = _init_git_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat/base-ownership")
            spec_base = _commit_file(repo, "src/slice.py", "SLICE = 1\n", "slice base")
            head = _commit_file(repo, "src/head.py", "HEAD = 1\n", "feature head")
            _git(repo, "branch", "spec-base", spec_base)

            conn = store.connect(config.db_path)
            self.addCleanup(conn.close)
            run = store.create_run(
                conn, run_id="rev-base-owner", plan_id="p", task_id="t",
                repo_root=str(repo), base_sha=run_base,
                context={
                    "review_base_ref": "main",
                    "review_base_sha": run_base,
                    "task_snapshot": {
                        "goal": "Preserve run review base",
                        "acceptance": ["per-verifier review base stays local"],
                        "write_paths": ["src/head.py"],
                    },
                    "verifier_substeps": {},
                    "verification_results": {},
                },
                now=1000,
            )
            run["current_sha"] = head
            ctx = dict(run["context"])
            response = CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["fresh"],
                    "unverified_items": [], "next_action": None,
                },
            )
            cand = {"id": "p1", "executor": "codex", "model": "m1", "effort": "low", "quota_group": "g1"}
            spec = {
                "role": "code-reviewer", "strategy": "code-review-deep",
                "use_jscpd": False, "review_base": "spec-base",
            }
            with patch.object(verifiers, "run_cli", return_value=response):
                _, outcome, _ = verifiers._run_code_review_deep(
                    conn, config, run, ctx, spec,
                    pick_candidate_fn=lambda c, s: cand,
                    next_attempt_fn=store.next_attempt_number,
                    now_fn=lambda: 1000,
                )
            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["review_base_sha"], run_base)
            self.assertEqual(ctx["verification_results"]["code-reviewer"]["review_base_sha"], spec_base)

    def test_code_test_isolated_with_review_base_infers_changed_package_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            repo = root / "branch-test-repo"
            main_sha = _init_git_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat/pkg")
            _commit_file(repo, "packages/alpha/src/server.py", "def ready():\n    return True\n", "add alpha server")
            head_sha = _commit_file(repo, "README.md", "# Alpha\n", "docs")

            conn = store.connect(config.db_path)
            self.addCleanup(conn.close)
            run = store.create_run(
                conn,
                run_id="ct-branch",
                plan_id="review-only",
                task_id="review",
                repo_root=str(repo),
                base_sha=main_sha,
                context={
                    "review_only": True,
                    "review_base_ref": "main",
                    "review_base_sha": main_sha,
                    "task_snapshot": {
                        "goal": "Branch-wide review",
                        "acceptance": ["boundary tests pass"],
                        "write_paths": [],
                        "read_paths": [],
                        "verification": [],
                    },
                    "verification_results": {},
                },
                now=1000,
            )
            run["current_sha"] = head_sha

            captured_prompt = ""

            def fake_tester_cli(req, cfg):
                nonlocal captured_prompt
                captured_prompt = req.prompt
                wt = Path(req.repo_root)
                tfile = wt / "packages" / "alpha" / "tests" / "test_alpha_boundary.py"
                tfile.parent.mkdir(parents=True, exist_ok=True)
                tfile.write_text(
                    "import unittest\n\nclass AlphaTests(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                    encoding="utf-8",
                )
                return CliResult(
                    status="ok",
                    exit_code=0,
                    session_id=None,
                    stdout_log_path=None,
                    stderr_log_path=None,
                    error_detail=None,
                    retry_after_sec=None,
                    structured_output={
                        "role": "code-tester",
                        "verdict": "pass",
                        "findings": [],
                        "checked_sha": head_sha,
                        "evidence": ["ran alpha boundary test"],
                        "unverified_items": [],
                        "next_action": None,
                    },
                )

            cand = {"id": "p1", "executor": "codex", "model": "m1", "effort": "low", "quota_group": "g1"}
            spec = verifiers.normalize_verification_specs(verify_code_test=True)[0]
            ctx = dict(run["context"])
            with patch.object(verifiers, "run_cli", side_effect=fake_tester_cli):
                _, outcome, _ = verifiers._run_code_test_isolated(
                    conn,
                    config,
                    run,
                    ctx,
                    spec,
                    pick_candidate_fn=lambda c, s: cand,
                    next_attempt_fn=store.next_attempt_number,
                    now_fn=lambda: 1000,
                )

            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["code-tester"]["verdict"], "pass")
            self.assertEqual(ctx["verification_results"]["code-tester"]["review_base_sha"], main_sha)
            self.assertIn("packages/alpha/src/server.py", captured_prompt)
            self.assertIn("조기 차단", captured_prompt)
            self.assertIn("EOF", captured_prompt)

    def test_gating_companions_need_actual_changed_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "runner.sqlite3")
            repo = root / "repo"
            _init_git_repo(repo)
            profile = {"companion_path_rules": [{"name": "schema", "when_paths": ["src/**"],
                                                 "require_any_paths": ["schemas/*.json"]}]}
            base = _commit_file(repo, ".omb-runner.json", json.dumps(profile))
            head = _commit_file(repo, "src/app.py", "changed")
            with closing(store.connect(config.db_path)) as conn:
                for rid, declared, changes in (
                    ("plan-only", ["src/app.py", "schemas/model.json"], []),
                    ("whitespace", ["src/app.py"], [{"path": "schemas/model.json "}]),
                ):
                    with self.subTest(run=rid):
                        ctx = {"task_snapshot": {"write_paths": declared, "verification": []},
                               "verification_specs": [], "verification_results": {}}
                        run = store.create_run(conn, run_id=rid, plan_id="p", task_id=rid, repo_root=str(repo),
                                               base_sha=base, context=ctx, max_retries=0, now=1000)
                        for step in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
                            run = store.commit_step(conn, rid, next_state=step, reason="fixture",
                                                    context=ctx, current_sha=head, now=1000)
                        status = {"head": head, "dirty": bool(changes), "changes": changes}
                        with patch.object(state_machine.integrations, "repo_status",
                                          return_value=(0, {"status": "ok", "result": status}, "")):
                            gated = state_machine._handle_gating(conn, config, run, lambda: 1001)
                        summary = gated["context"]["gate_summary"]
                        self.assertEqual(summary["checks"]["companion_paths"][0]["satisfied_by"], [])
                        self.assertIn("companion_paths", [row["gate"] for row in summary["failures"]])

    def test_companion_path_rules_in_gating_and_push_scopes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "companion-repo"
            main_sha = _init_git_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat/openspec-test")

            c1 = _commit_file(repo, "src/a.py", "A = 1\n", "c1")
            c2 = _commit_file(repo, "src/b.py", "B = 2\n", "c2")

            profile_path = repo / ".omb-runner.json"
            profile_path.write_text(
                json.dumps({
                    "branch_base_ref": "main",
                    "companion_path_rules": [
                        {
                            "name": "require-openspec",
                            "scope": "both",
                            "when_paths": ["src/**"],
                            "require_any_paths": ["openspec/changes/**"],
                            "min_changed_files": 2,
                            "message": "2개 이상 소스 변경에는 OpenSpec 변경 문서가 필요합니다.",
                        }
                    ],
                }),
                encoding="utf-8",
            )

            # Unit evaluation check: 1 file under threshold passes, 2 files fails
            loaded = repo_profile.load_repo_profile(config, repo)
            eval_1 = repo_profile.evaluate_companion_path_rules(loaded, ["src/a.py"], scope="gating")
            self.assertEqual(eval_1, [])
            eval_2 = repo_profile.evaluate_companion_path_rules(loaded, ["src/a.py", "src/b.py"], scope="gating")
            self.assertEqual(len(eval_2), 1)
            self.assertFalse(eval_2[0]["passed"])
            self.assertEqual(eval_2[0]["rule"], "require-openspec")

            with closing(store.connect(db_path)) as conn:
                # 1. GATING blocks when 2 src files changed without openspec/changes/**
                run = store.create_run(
                    conn,
                    run_id="comp-gate-fail",
                    plan_id="p1",
                    task_id="t1",
                    repo_root=str(repo),
                    base_sha=c1,
                    context={
                        "review_base_sha": main_sha,
                        "task_snapshot": {"write_paths": ["src/b.py"], "verification": []},
                        "verification_specs": [],
                        "verification_results": {},
                    },
                    max_retries=0,
                    now=1000,
                )
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
                    run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture", context=run["context"], current_sha=c2, now=1000)

                with patch.object(
                    state_machine.integrations,
                    "repo_status",
                    return_value=(0, {"status": "ok", "result": {"head": c2, "dirty": False, "changes": []}}, ""),
                ):
                    gated = state_machine._handle_gating(conn, config, run, lambda: 1001)

                self.assertEqual(gated["state"], "BLOCKED")
                comp_fails = [f for f in gated["context"]["gate_summary"]["failures"] if f.get("gate") == "companion_paths"]
                self.assertEqual(len(comp_fails), 1)
                self.assertEqual(comp_fails[0]["rule"], "require-openspec")

                # 2. verify-push also blocks across full branch (main..c2) even if DONE run only had base_sha=c1
                done_c2 = store.create_run(
                    conn,
                    run_id="comp-done-c2",
                    plan_id="p1",
                    task_id="t2",
                    repo_root=str(repo),
                    base_sha=c1,
                    context={
                        "gate_summary": {"checks": {"repo_status": {"head": c2, "dirty": False}}},
                        "canonical_repo_root": str(repo.resolve()),
                        "task_snapshot": {"write_paths": ["src/b.py"], "verification": []},
                        "verification_specs": [],
                        "verification_results": {},
                    },
                    max_retries=0,
                    now=1000,
                )
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING", "DONE"):
                    done_c2 = store.commit_step(conn, done_c2["run_id"], next_state=st, reason="fixture", context=done_c2["context"], current_sha=c2, now=1000)

                vp_fail = state_machine.verify_push(conn, config, repo_root=str(repo), sha=c2)
                self.assertFalse(vp_fail["passed"])
                self.assertEqual(vp_fail["reason"], "companion_path_rule_failed:require-openspec")

                # 3. Adding openspec/changes/opt/proposal.md satisfies companion rule in verify-push!
                c3 = _commit_file(repo, "openspec/changes/opt/proposal.md", "# Proposal\n", "add openspec")
                done_c3 = store.create_run(
                    conn,
                    run_id="comp-done-c3",
                    plan_id="p1",
                    task_id="t3",
                    repo_root=str(repo),
                    base_sha=c2,
                    context={
                        "gate_summary": {"checks": {"repo_status": {"head": c3, "dirty": False}}},
                        "canonical_repo_root": str(repo.resolve()),
                        "task_snapshot": {"write_paths": ["openspec/changes/opt/proposal.md"], "verification": []},
                        "verification_specs": [],
                        "verification_results": {},
                    },
                    max_retries=0,
                    now=1000,
                )
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING", "DONE"):
                    done_c3 = store.commit_step(conn, done_c3["run_id"], next_state=st, reason="fixture", context=done_c3["context"], current_sha=c3, now=1000)

                vp_ok = state_machine.verify_push(conn, config, repo_root=str(repo), sha=c3)
                self.assertTrue(vp_ok["passed"])
                self.assertEqual(vp_ok["reason"], "verified")

    def test_cli_review_command_and_verify_push_branch_wide_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            readiness = _seed_readiness(root, ["codex-sol-62"])
            repo = root / "full-branch-repo"
            main_sha = _init_git_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat/swarm")

            # Commit 1 modifies src/core.py; Commit 2 only modifies README.md
            c1 = _commit_file(repo, "src/core.py", "CORE_OK = True\n", "slice 1 core")
            c2 = _commit_file(repo, "README.md", "# Docs\n", "slice 2 docs")

            # Repo profile in state_dir/repo-profiles (keeps working tree clean!)
            profiles_dir = state_dir / "repo-profiles"
            profiles_dir.mkdir(parents=True, exist_ok=True)
            profile_path = profiles_dir / "full-branch-repo.json"
            profile_path.write_text(
                json.dumps({
                    "branch_base_ref": "main",
                    "require_branch_review_on_push": True,
                    "invariant_rules": [
                        {
                            "name": "core-push-check",
                            "scope": "push",
                            "when_paths": ["src/**"],
                            "commands": ["grep -q 'CORE_OK = True' src/core.py"],
                        }
                    ],
                }),
                encoding="utf-8",
            )

            # Seed a single-commit DONE run at c2 (base_sha=c1, review only covered c1..c2)
            with closing(store.connect(db_path)) as conn:
                single_run = store.create_run(
                    conn,
                    run_id="slice-2-only",
                    plan_id="p-swarm",
                    task_id="slice-2",
                    repo_root=str(repo),
                    base_sha=c1,
                    context={
                        "canonical_repo_root": str(repo.resolve()),
                        "task_snapshot": {"write_paths": ["README.md"], "verification": []},
                        "verification_specs": [{"role": "code-reviewer", "strategy": "code-review-deep"}],
                        "verification_results": {
                            "code-reviewer": {"verdict": "pass", "review_base_sha": c1, "findings": []},
                        },
                        "gate_summary": {"checks": {"repo_status": {"head": c2, "dirty": False}}},
                    },
                    max_retries=0,
                    now=1000,
                )
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING", "DONE"):
                    single_run = store.commit_step(
                        conn, single_run["run_id"], next_state=st, reason="fixture",
                        context=single_run["context"], current_sha=c2, now=1000,
                    )

            # 1. verify-push blocks because slice-2-only only reviewed c1..c2, NOT main..c2!
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(repo), "--sha", c2,
            ])
            self.assertEqual(code, 1)
            self.assertFalse(out["passed"])
            self.assertEqual(out["reason"], "missing_branch_wide_code_review")
            self.assertIn("omb-runner review", out["next_action"])

            # Fake reviewer CLI for standalone `omb-runner review`
            def fake_run_cli(req, cfg):
                return CliResult(
                    status="ok",
                    exit_code=0,
                    session_id=None,
                    stdout_log_path=None,
                    stderr_log_path=None,
                    error_detail=None,
                    retry_after_sec=None,
                    structured_output={
                        "role": "code-reviewer",
                        "verdict": "pass",
                        "findings": [],
                        "checked_sha": _git(repo, "rev-parse", "HEAD").stdout.strip(),
                        "evidence": ["full branch ok"],
                        "unverified_items": [],
                        "next_action": None,
                    },
                )

            goal_args = ["--state-dir", str(state_dir), "--db", str(db_path), "work-item"]
            rc, goal = self._run_cli([*goal_args, "register", "--id", "reader", "--project", "pilot",
                                      "--title", "Reader Studio", "--acceptance", "Candidate reviewed",
                                      "--require-role", "code-reviewer", "--candidate-sha", c2])
            self.assertEqual(rc, 0, goal)
            # 2. Dirty working tree `omb-runner review` completes DONE locally, but MUST NOT satisfy verify-push!
            (repo / "README.md").write_text("# Dirty\n", encoding="utf-8")
            with patch.object(
                state_machine.integrations,
                "recommend_model",
                side_effect=AssertionError("recommend_model must not be called for review_only without requested_profile"),
            ), patch.object(verifiers, "run_cli", side_effect=fake_run_cli):
                rc_dirty, out_dirty = self._run_cli([
                    "--state-dir", str(state_dir), "--db", str(db_path),
                    "review", "--repo", str(repo), "--base", "main",
                    "--readiness", str(readiness), "--run-id", "branch-rev-dirty", "--work-item-id", "reader",
                ])
            self.assertEqual(rc_dirty, 0)
            self.assertEqual(out_dirty["state"], "DONE")
            self.assertEqual(self._run_cli([*goal_args, "status", "--id", "reader"])[1]["state"], "in_progress")
            self.assertTrue(out_dirty["gate_summary"]["checks"]["repo_status"]["dirty"])

            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(repo), "--sha", c2,
            ])
            self.assertEqual(code, 1)
            self.assertEqual(out["reason"], "missing_branch_wide_code_review")

            # 3. Clean working tree `omb-runner review --base main` (no plan.json, defaults to code-review-deep)
            (repo / "README.md").write_text("# Docs\n", encoding="utf-8")
            with patch.object(
                state_machine.integrations,
                "recommend_model",
                side_effect=AssertionError("recommend_model must not be called for review_only without requested_profile"),
            ), patch.object(verifiers, "run_cli", side_effect=fake_run_cli):
                rc_clean, out_clean = self._run_cli([
                    "--state-dir", str(state_dir), "--db", str(db_path),
                    "review", "--repo", str(repo), "--base", "main",
                    "--readiness", str(readiness), "--run-id", "branch-rev-clean", "--work-item-id", "reader",
                ])
            self.assertEqual(rc_clean, 0)
            self.assertEqual(out_clean["state"], "DONE")
            self.assertEqual(out_clean["base_sha"], main_sha)
            self.assertEqual(out_clean["current_sha"], c2)
            self.assertEqual(out_clean["verification_results"]["code-reviewer"]["review_base_sha"], main_sha)

            _, goal = self._run_cli([*goal_args, "status", "--id", "reader"])
            self.assertEqual(goal["state"], "reached", goal)
            self.assertEqual(goal["last_reached"]["evidence"][0]["run_id"], "branch-rev-clean")

            # 4. Now verify-push passes AND executes the branch-wide `core-push-check` invariant (from commit 1!)
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(repo), "--sha", c2,
            ])
            self.assertEqual(code, 0, msg=json.dumps(out))
            self.assertTrue(out["passed"])
            self.assertEqual(out["matched_done_run_id"], "branch-rev-clean")
            self.assertEqual([r["rule"] for r in out["invariant_results"]], ["core-push-check"])

            # 5. Also verify that if a repo ONLY has a dirty review_only DONE run, verify-push blocks with review_only_run_was_dirty
            c3 = _commit_file(repo, "README.md", "# Docs v3\n", "slice 3 docs")
            (repo / "README.md").write_text("# Docs v3 dirty\n", encoding="utf-8")
            with patch.object(
                state_machine.integrations,
                "recommend_model",
                side_effect=AssertionError("recommend_model must not be called for review_only without requested_profile"),
            ), patch.object(verifiers, "run_cli", side_effect=fake_run_cli):
                rc_only_dirty, _ = self._run_cli([
                    "--state-dir", str(state_dir), "--db", str(db_path),
                    "review", "--repo", str(repo), "--base", "main",
                    "--readiness", str(readiness), "--run-id", "only-dirty-c3",
                ])
            self.assertEqual(rc_only_dirty, 0)
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(repo), "--sha", c3,
            ])
            self.assertEqual(code, 1)
            self.assertEqual(out["reason"], "review_only_run_was_dirty")

    def _write_test_catalog(self, root: Path, profiles: list[dict], routing_preferences: dict | None = None) -> Path:
        cat_path = root / "catalog.test.json"
        payload: dict = {"version": "test-v1", "profiles": profiles}
        if routing_preferences is not None:
            payload["routing_preferences"] = routing_preferences
        cat_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return cat_path

    def test_review_only_without_requested_profile_skips_recommend_model_and_sorts_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "review-sort-repo"
            _init_git_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat/review-sort")
            head_sha = _commit_file(repo, "src/app.py", "def value():\n    return 2\n", "update value")

            catalog_path = self._write_test_catalog(
                root,
                profiles=[
                    {
                        "id": "p-unavailable",
                        "executor": "codex",
                        "model": "m-unavail",
                        "effort": "high",
                        "quota_group": "g1",
                        "capability_tier": 3,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-cloud",
                        "executor": "codex",
                        "model": "m-cloud",
                        "effort": "high",
                        "quota_group": "g1",
                        "capability_tier": 3,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "cloud",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-missing-tool",
                        "executor": "codex",
                        "model": "m-notool",
                        "effort": "high",
                        "quota_group": "g1",
                        "capability_tier": 3,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "local",
                        "tools": ["repository"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-blocked-qg",
                        "executor": "codex",
                        "model": "m-blocked",
                        "effort": "high",
                        "quota_group": "qg-blocked",
                        "capability_tier": 3,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-fallback",
                        "executor": "codex",
                        "model": "m-fallback",
                        "effort": "high",
                        "quota_group": "g2",
                        "capability_tier": 3,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                        "fallback_only": True,
                    },
                    {
                        "id": "p-tier1",
                        "executor": "codex",
                        "model": "m-tier1",
                        "effort": "low",
                        "quota_group": "g2",
                        "capability_tier": 1,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-tier2-slow",
                        "executor": "codex",
                        "model": "m-tier2-slow",
                        "effort": "high",
                        "quota_group": "g2",
                        "capability_tier": 2,
                        "usage_rank": 3,
                        "latency_rank": 3,
                        "priority": 1,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-tier2-fast",
                        "executor": "codex",
                        "model": "m-tier2-fast",
                        "effort": "high",
                        "quota_group": "g2",
                        "capability_tier": 2,
                        "usage_rank": 2,
                        "latency_rank": 2,
                        "priority": 2,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-review-pref",
                        "executor": "codex",
                        "model": "m-review-pref",
                        "effort": "high",
                        "quota_group": "g3",
                        "capability_tier": 3,
                        "usage_rank": 4,
                        "latency_rank": 4,
                        "priority": 5,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                ],
                routing_preferences={"review": ["p-review-pref"]},
            )
            readiness_path = root / "readiness.local.json"
            readiness_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "updated_at": 1000,
                    "profiles": {
                        pid: {"availability": "available", "verified_by": "operator", "verified_at": 1000}
                        for pid in (
                            "p-cloud",
                            "p-missing-tool",
                            "p-blocked-qg",
                            "p-fallback",
                            "p-tier1",
                            "p-tier2-slow",
                            "p-tier2-fast",
                            "p-review-pref",
                        )
                    },
                    "quota_groups": {
                        "qg-blocked": {"blocked_until": 2000, "reason": "quota", "updated_at": 1000},
                    },
                }),
                encoding="utf-8",
            )
            readiness_path.chmod(0o600)

            seen_models: list[str] = []

            def fake_run_cli(req, cfg):
                seen_models.append(req.model)
                return CliResult(
                    status="ok",
                    exit_code=0,
                    session_id=None,
                    stdout_log_path=None,
                    stderr_log_path=None,
                    error_detail=None,
                    retry_after_sec=None,
                    structured_output={
                        "role": "code-reviewer",
                        "verdict": "pass",
                        "findings": [],
                        "checked_sha": head_sha,
                        "evidence": ["ok"],
                        "unverified_items": [],
                        "next_action": None,
                    },
                )

            with closing(store.connect(db_path)) as conn:
                with patch.object(
                    state_machine.integrations,
                    "recommend_model",
                    side_effect=AssertionError("recommend_model must not be called for review_only without requested_profile"),
                ), patch.object(verifiers, "run_cli", side_effect=fake_run_cli):
                    run = state_machine.start_review_run(
                        conn,
                        config,
                        run_id="rev-skip-live",
                        repo_root=str(repo),
                        base_ref="main",
                        catalog_path=str(catalog_path),
                        readiness_path=str(readiness_path),
                        live_selector=True,
                        now_fn=lambda: 1000,
                    )

                self.assertEqual(run["state"], "DONE")
                stored = store.load_run(conn, "rev-skip-live")
                self.assertEqual(
                    [c["id"] for c in stored["context"]["candidates"]],
                    ["p-review-pref", "p-tier2-fast", "p-tier2-slow", "p-tier1", "p-fallback"],
                )
                self.assertEqual(stored["context"]["active_candidate_idx"], 0)
                self.assertEqual(
                    stored["context"]["assessment"],
                    {"spec_status": "not_evaluated", "review_only": True},
                )
                self.assertTrue(seen_models)
                self.assertTrue(all(m == "m-review-pref" for m in seen_models))

                attempts = store.list_step_attempts(conn, "rev-skip-live")
                ms_attempts = [a for a in attempts if a["step_name"] == "model_select"]
                self.assertEqual(len(ms_attempts), 1)
                self.assertEqual(ms_attempts[0]["status"], "ok")
                self.assertEqual(ms_attempts[0]["profile_id"], "p-review-pref")

                states = [e["to_state"] for e in store.list_transition_events(conn, "rev-skip-live")]
                self.assertIn("MODEL_SELECTED", states)
                self.assertIn("VERIFYING", states)
                self.assertNotIn("PAUSED_APPROVAL", states)

    def test_review_only_with_requested_profile_honors_recommend_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "review-explicit-repo"
            _init_git_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat/review-explicit")
            head_sha = _commit_file(repo, "src/app.py", "def value():\n    return 3\n", "update value")

            catalog_path = self._write_test_catalog(
                root,
                profiles=[
                    {
                        "id": "p-default",
                        "executor": "codex",
                        "model": "m-default",
                        "effort": "high",
                        "quota_group": "g1",
                        "capability_tier": 3,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-explicit",
                        "executor": "codex",
                        "model": "m-explicit",
                        "effort": "medium",
                        "quota_group": "g2",
                        "capability_tier": 2,
                        "usage_rank": 3,
                        "latency_rank": 3,
                        "priority": 5,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                ],
                routing_preferences={"review": ["p-default"]},
            )
            readiness_path = _seed_readiness(root, ["p-default", "p-explicit"], now=1000)
            selector_state_path = root / "selector-state.sqlite3"
            seen_models: list[str] = []

            def fake_run_cli(req, cfg):
                seen_models.append(req.model)
                return CliResult(
                    status="ok",
                    exit_code=0,
                    session_id=None,
                    stdout_log_path=None,
                    stderr_log_path=None,
                    error_detail=None,
                    retry_after_sec=None,
                    structured_output={
                        "role": "code-reviewer",
                        "verdict": "pass",
                        "findings": [],
                        "checked_sha": head_sha,
                        "evidence": ["explicit ok"],
                        "unverified_items": [],
                        "next_action": None,
                    },
                )

            with closing(store.connect(db_path)) as conn:
                with patch.object(
                    state_machine.integrations,
                    "recommend_model",
                    wraps=state_machine.integrations.recommend_model,
                ) as spy_recommend, patch.object(verifiers, "run_cli", side_effect=fake_run_cli):
                    run = state_machine.start_review_run(
                        conn,
                        config,
                        run_id="rev-explicit-profile",
                        repo_root=str(repo),
                        base_ref="main",
                        requested_profile="p-explicit",
                        catalog_path=str(catalog_path),
                        readiness_path=str(readiness_path),
                        selector_state_path=str(selector_state_path),
                        live_selector=True,
                        now_fn=lambda: 1000,
                    )

                self.assertEqual(spy_recommend.call_count, 1)
                self.assertEqual(run["state"], "DONE")
                stored = store.load_run(conn, "rev-explicit-profile")
                self.assertEqual([c["id"] for c in stored["context"]["candidates"]], ["p-explicit", "p-default"])
                self.assertEqual(stored["context"]["assessment"].get("spec_status"), "not_evaluated")
                self.assertTrue(seen_models)
                self.assertTrue(all(m == "m-explicit" for m in seen_models))

    def test_review_only_with_no_eligible_local_profiles_transitions_to_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "review-no-eligible-repo"
            _init_git_repo(repo)
            _git(repo, "checkout", "-q", "-b", "feat/review-blocked")
            _commit_file(repo, "src/app.py", "def value():\n    return 4\n", "update value")

            catalog_path = self._write_test_catalog(
                root,
                profiles=[
                    {
                        "id": "p-cloud-only",
                        "executor": "codex",
                        "model": "m-cloud",
                        "effort": "high",
                        "quota_group": "g1",
                        "capability_tier": 3,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "cloud",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                    {
                        "id": "p-local-unavail",
                        "executor": "codex",
                        "model": "m-local",
                        "effort": "high",
                        "quota_group": "g1",
                        "capability_tier": 3,
                        "usage_rank": 1,
                        "latency_rank": 1,
                        "priority": 1,
                        "environment": "local",
                        "tools": ["repository", "shell"],
                        "availability": "unknown",
                    },
                ],
            )
            readiness_path = _seed_readiness(root, ["p-cloud-only"], now=1000)

            with closing(store.connect(db_path)) as conn:
                with patch.object(
                    state_machine.integrations,
                    "recommend_model",
                    side_effect=AssertionError("recommend_model must not be called for review_only without requested_profile"),
                ):
                    run = state_machine.start_review_run(
                        conn,
                        config,
                        run_id="rev-no-local",
                        repo_root=str(repo),
                        base_ref="main",
                        catalog_path=str(catalog_path),
                        readiness_path=str(readiness_path),
                        live_selector=True,
                        now_fn=lambda: 1000,
                    )

                self.assertEqual(run["state"], "BLOCKED")
                events = store.list_transition_events(conn, "rev-no-local")
                self.assertEqual(events[-1]["to_state"], "BLOCKED")
                self.assertEqual(events[-1]["reason"], "no_available_eligible_profile")
                ms_attempts = [a for a in store.list_step_attempts(conn, "rev-no-local") if a["step_name"] == "model_select"]
                self.assertEqual(len(ms_attempts), 1)
                self.assertEqual(ms_attempts[0]["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
