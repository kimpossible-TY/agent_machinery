from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import tempfile
import sys
import time
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

import omb_runner
from omb_runner import cli as runner_cli
from omb_runner import integrations
from omb_runner import repo_profile, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RUNNER_ROOT, RunnerConfig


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


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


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


def _record_run(
    conn,
    *,
    run_id: str,
    repo_root: Path,
    base_sha: str,
    current_sha: str,
    final_state: str,
    canonical_repo_root: Path | None = None,
    write_paths: list[str] | None = None,
    checkout: dict | None = None,
) -> dict:
    ctx = {
        "schema_version": 1,
        "task_snapshot": {"write_paths": write_paths or ["src/app.py"], "verification": []},
        "verification_specs": [],
        "verification_results": {},
        "gate_summary": {"checks": {"repo_status": (
            {"head": current_sha, "dirty": False} if checkout is None else checkout
        )}},
    }
    if canonical_repo_root is not None:
        ctx["canonical_repo_root"] = str(canonical_repo_root)
    run = store.create_run(
        conn,
        run_id=run_id,
        plan_id="plan-push",
        task_id="task-1",
        repo_root=str(repo_root),
        base_sha=base_sha,
        context=ctx,
        authorized=True,
        max_retries=0,
        now=1000,
    )
    for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
        run = store.commit_step(
            conn,
            run_id,
            next_state=st,
            reason="fixture",
            context=run["context"],
            current_sha=current_sha,
            now=1000,
        )
    return store.commit_step(
        conn,
        run_id,
        next_state=final_state,
        reason="fixture_final",
        context=run["context"],
        current_sha=current_sha,
        now=1001,
    )


class RepoProfilesAndPushGateTests(IsolatedRunnerTestCase):
    def _run_cli(self, argv: list[str], *, now_val: int = 1000) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_cli.main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def test_delivery_gate_checks_all_branch_paths_against_ci_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            _init_git_repo(repo)
            _commit_file(repo, "scripts/stage-native-reader-delivery.py",
                         "def integrated_sources(root):\n    return {'files': {'registered': 'digest'}}\n")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            release = _commit_file(repo, "registered", "good")
            command = [sys.executable, "-B", RUNNER_ROOT / "scripts/check-delivery.py"]
            env = {k: v for k, v in os.environ.items() if k != "OMB_DIFF_BASE"}
            subprocess.run(command, cwd=repo, check=True, env=env)
            _commit_file(repo, "unexpected", "missing from inventory")
            _commit_file(repo, "registered", "later")
            result = subprocess.run(command, cwd=repo, capture_output=True, text=True, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unexpected", result.stderr)
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            env["OMB_DIFF_BASE"] = release
            result = subprocess.run(command, cwd=repo, capture_output=True, text=True, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unexpected", result.stderr)
            subprocess.run([*command, "--base", "origin/main"], cwd=repo, check=True, env=env)

    def test_version_is_0_6_0(self):
        self.assertEqual(omb_runner.__version__, "0.6.0")
        self.assertEqual((RUNNER_ROOT / "VERSION").read_text(encoding="utf-8").strip(), "0.6.0")

    def test_resolve_canonical_repo_root_across_worktrees_bare_and_non_git(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main_repo = root / "my-project"
            _init_git_repo(main_repo)

            wt_dir = root / "linked-wt"
            _git(main_repo, "worktree", "add", "-q", "-b", "feat/wt", str(wt_dir), "HEAD")

            canon_main = repo_profile.resolve_canonical_repo_root(main_repo)
            canon_wt = repo_profile.resolve_canonical_repo_root(wt_dir)
            self.assertEqual(canon_main, main_repo.resolve())
            self.assertEqual(canon_wt, main_repo.resolve())
            self.assertEqual(canon_wt.name, "my-project")

            bare_repo = root / "remote.git"
            subprocess.run(["git", "init", "--bare", "-q", str(bare_repo)], check=True)
            self.assertEqual(repo_profile.resolve_canonical_repo_root(bare_repo), bare_repo.resolve())

            non_git = root / "plain-dir"
            non_git.mkdir()
            self.assertEqual(repo_profile.resolve_canonical_repo_root(non_git), non_git.resolve())

    def test_load_repo_profile_precedence_symlinks_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            main_repo = root / "alpha-repo"
            _init_git_repo(main_repo)
            wt_dir = root / "alpha-wt"
            _git(main_repo, "worktree", "add", "-q", "-b", "wt-profile", str(wt_dir), "HEAD")

            # 0. None when absent
            self.assertIsNone(repo_profile.load_repo_profile(config, wt_dir))

            # 3. Fallback: state_dir/repo-profiles/<repo_key>.json
            profiles_dir = state_dir / "repo-profiles"
            profiles_dir.mkdir(parents=True)
            state_profile = profiles_dir / "alpha-repo.json"
            state_profile.write_text(json.dumps({"review_context_files": ["docs/STATE.md"]}), encoding="utf-8")
            loaded = repo_profile.load_repo_profile(config, wt_dir)
            self.assertEqual(loaded, {"review_context_files": ["docs/STATE.md"]})

            # 2. Canonical root overrides state_dir profile
            canon_profile = main_repo / ".omb-runner.json"
            canon_profile.write_text(json.dumps({"review_context_files": ["docs/CANON.md"]}), encoding="utf-8")
            loaded = repo_profile.load_repo_profile(config, wt_dir)
            self.assertEqual(loaded, {"review_context_files": ["docs/CANON.md"]})

            # 1. Checkout worktree overrides canonical root profile
            wt_profile = wt_dir / ".omb-runner.json"
            wt_profile.write_text(json.dumps({"review_context_files": ["docs/WT.md"]}), encoding="utf-8")
            loaded = repo_profile.load_repo_profile(config, wt_dir)
            self.assertEqual(loaded, {"review_context_files": ["docs/WT.md"]})

            # Invalid JSON non-object rejected
            wt_profile.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                repo_profile.load_repo_profile(config, wt_dir)

            # Symlink refused
            wt_profile.unlink()
            outside = root / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            wt_profile.symlink_to(outside)
            with self.assertRaises(ValueError):
                repo_profile.load_repo_profile(config, wt_dir)

    def test_load_review_context_excerpt_and_symlink_traversal_safety(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            (repo / "docs").mkdir()
            (repo / "docs" / "INV.md").write_text("NEVER break SQLite WAL.\n" + "x" * 200, encoding="utf-8")
            outside = root / "secret.txt"
            outside.write_text("TOP SECRET", encoding="utf-8")
            (repo / "docs" / "link.md").symlink_to(outside)
            link_dir = root / "ext_dir"
            link_dir.mkdir()
            (link_dir / "leak.md").write_text("LEAK", encoding="utf-8")
            (repo / "linked_dir").symlink_to(link_dir)

            profile = {
                "review_context_files": [
                    "docs/INV.md",
                    "docs/MISSING.md",
                    "../secret.txt",
                    "/etc/hosts",
                    "docs/link.md",
                    "linked_dir/leak.md",
                ]
            }
            excerpt = repo_profile.load_review_context_excerpt(repo, profile, max_chars_per_file=30)
            self.assertIn("### docs/INV.md", excerpt)
            self.assertIn("NEVER break SQLite WAL.", excerpt)
            self.assertNotIn("TOP SECRET", excerpt)
            self.assertNotIn("LEAK", excerpt)
            body = excerpt.split("\n", 1)[1]
            self.assertLessEqual(len(body), 30)

    def test_match_invariant_rules_scopes_and_globs(self):
        profile = {
            "invariant_rules": [
                {"name": "default-both", "when_paths": ["src/**"], "commands": ["true"]},
                {"name": "gating-only", "scope": "gating", "when_paths": ["src/*.py"], "commands": ["true"]},
                {"name": "push-only", "scope": "push", "when_paths": ["docs/"], "commands": ["true"]},
                {"name": "dotfile-rule", "scope": "both", "when_paths": [".github/**"], "commands": ["true"]},
            ]
        }
        gating = repo_profile.match_invariant_rules(profile, ["src/app.py", "docs/readme.md"], scope="gating")
        self.assertEqual([r["name"] for r in gating], ["default-both", "gating-only"])

        push = repo_profile.match_invariant_rules(profile, ["src/app.py", "docs/readme.md"], scope="push")
        self.assertEqual([r["name"] for r in push], ["default-both", "push-only"])

        dot_match = repo_profile.match_invariant_rules(profile, [".github/workflows/ci.yml"], scope="gating")
        self.assertEqual([r["name"] for r in dot_match], ["dotfile-rule"])

        with self.assertRaises(ValueError):
            repo_profile.match_invariant_rules(profile, ["src/app.py"], scope="invalid")

    def test_code_review_deep_injects_review_context_into_finders_and_synthesizer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            repo = root / "review-repo"
            base_sha = _init_git_repo(repo)
            (repo / "docs").mkdir()
            (repo / "docs" / "INVARIANTS.md").write_text("INVARIANT-XYZ: keep zero external dependencies.\n", encoding="utf-8")
            (repo / ".omb-runner.json").write_text(
                json.dumps({"review_context_files": ["docs/INVARIANTS.md"]}),
                encoding="utf-8",
            )
            cur_sha = _commit_file(repo, "src/app.py", "def value():\n    return 2\n", "bump")

            conn = store.connect(config.db_path)
            self.addCleanup(conn.close)
            run = store.create_run(
                conn,
                run_id="rev-1",
                plan_id="p1",
                task_id="t1",
                repo_root=str(repo),
                base_sha=base_sha,
                context={
                    "task_snapshot": {
                        "goal": "Bump return value",
                        "acceptance": ["returns 2"],
                        "write_paths": ["src/app.py"],
                    },
                    "verifier_substeps": {},
                    "verification_results": {},
                },
                now=1000,
            )
            run["current_sha"] = cur_sha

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
                        "checked_sha": cur_sha,
                        "evidence": ["checked"],
                        "unverified_items": [],
                        "next_action": None,
                    },
                )

            cand = {"id": "p1", "executor": "codex", "model": "m1", "effort": "low", "quota_group": "g1"}
            spec = {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": False, "skip_synth_on_clean_pass": False}
            with patch.object(verifiers, "run_cli", side_effect=fake_run_cli):
                _, outcome, _ = verifiers._run_code_review_deep(
                    conn,
                    config,
                    run,
                    dict(run["context"]),
                    spec,
                    pick_candidate_fn=lambda ctx, s: cand,
                    next_attempt_fn=store.next_attempt_number,
                    now_fn=lambda: 1000,
                )

            self.assertEqual(outcome, "done")
            for step in ("verify:code-reviewer:finder1", "verify:code-reviewer:finder2", "verify:code-reviewer:synth"):
                self.assertIn(step, captured_prompts)
                self.assertIn("저장소 설계·운영 불변식(review_context)", captured_prompts[step])
                self.assertIn("INVARIANT-XYZ: keep zero external dependencies.", captured_prompts[step])

    def test_code_test_isolated_runs_nested_python_test_dir_without_init_py(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            repo = root / "mono-repo"
            base_sha = _init_git_repo(repo)
            cur_sha = _commit_file(repo, "packages/pkg a/lib/calc.py", "def double(x):\n    return x * 2\n", "add calc")

            conn = store.connect(config.db_path)
            self.addCleanup(conn.close)
            run = store.create_run(
                conn,
                run_id="ct-nested",
                plan_id="p1",
                task_id="t1",
                repo_root=str(repo),
                base_sha=base_sha,
                context={
                    "task_snapshot": {
                        "goal": "Test nested package",
                        "acceptance": ["double works"],
                        "write_paths": ["packages/pkg a/lib/calc.py"],
                        "read_paths": [],
                        "verification": ["true"],
                    },
                    "verification_results": {},
                },
                now=1000,
            )
            run["current_sha"] = cur_sha

            def fake_tester_cli(req, cfg):
                wt = Path(req.repo_root)
                nested_test = wt / "packages" / "pkg a" / "tests" / "test_nested_calc.py"
                nested_test.parent.mkdir(parents=True, exist_ok=True)
                nested_test.write_text(
                    "import unittest\n\nclass NestedTests(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(2 * 2, 4)\n",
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
                        "checked_sha": cur_sha,
                        "evidence": ["nested test ran"],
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
            report_text = next(Path(e) for e in ctx["verification_results"]["code-tester"]["evidence"] if e.endswith("code-test-report.md")).read_text(encoding="utf-8")
            self.assertIn("-s 'packages/pkg a/tests'", report_text)
            self.assertIn("test_log=passed", report_text)

    def test_gating_enforces_gating_scope_invariants_and_ignores_push_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            repo = root / "gate-repo"
            base_sha = _init_git_repo(repo)
            cur_sha = _commit_file(repo, "src/app.py", "def value():\n    return 42\n", "update app")

            profile_path = repo / ".omb-runner.json"
            profile_path.write_text(
                json.dumps({
                    "invariant_rules": [
                        {"name": "gating-check", "scope": "gating", "when_paths": ["src/**"], "commands": ["grep -q 'return 42' src/app.py"]},
                        {"name": "push-only-fail", "scope": "push", "when_paths": ["src/**"], "commands": ["exit 7"]},
                    ]
                }),
                encoding="utf-8",
            )

            conn = store.connect(config.db_path)
            self.addCleanup(conn.close)

            # 1. Passing gating rule (push-only failing rule ignored) -> DONE
            run = store.create_run(
                conn,
                run_id="gate-pass",
                plan_id="p1",
                task_id="t1",
                repo_root=str(repo),
                base_sha=base_sha,
                context={
                    "task_snapshot": {"write_paths": ["src/app.py"], "verification": []},
                    "verification_specs": [],
                    "verification_results": {},
                },
                max_retries=0,
                now=1000,
            )
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
                run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture", context=run["context"], current_sha=cur_sha, now=1000)

            with patch.object(
                state_machine.integrations,
                "repo_status",
                return_value=(0, {"status": "ok", "result": {"head": cur_sha, "dirty": False, "changes": []}}, ""),
            ):
                res = state_machine._handle_gating(conn, config, run, lambda: 1001)

            self.assertEqual(res["state"], "DONE")
            gate_invs = res["context"]["gate_summary"]["checks"]["repo_invariants"]
            self.assertEqual(len(gate_invs), 1)
            self.assertEqual(gate_invs[0]["rule"], "gating-check")
            self.assertTrue(Path(gate_invs[0]["log_path"]).name == "gate-attempt-1-invariant-0.log")
            self.assertTrue(Path(gate_invs[0]["log_path"]).is_file())

            # 2. Failing gating rule -> BLOCKED with repo_invariants failure entry
            profile_path.write_text(
                json.dumps({
                    "invariant_rules": [
                        {"name": "must-have-header", "scope": "both", "when_paths": ["src/**"], "commands": ["grep -q 'NONEXISTENT' src/app.py"]},
                    ]
                }),
                encoding="utf-8",
            )
            run2 = store.create_run(
                conn,
                run_id="gate-fail",
                plan_id="p1",
                task_id="t2",
                repo_root=str(repo),
                base_sha=base_sha,
                context={
                    "task_snapshot": {"write_paths": ["src/app.py"], "verification": []},
                    "verification_specs": [],
                    "verification_results": {},
                },
                max_retries=0,
                now=1000,
            )
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
                run2 = store.commit_step(conn, run2["run_id"], next_state=st, reason="fixture", context=run2["context"], current_sha=cur_sha, now=1000)

            with patch.object(
                state_machine.integrations,
                "repo_status",
                return_value=(0, {"status": "ok", "result": {"head": cur_sha, "dirty": False, "changes": []}}, ""),
            ):
                res2 = state_machine._handle_gating(conn, config, run2, lambda: 1002)

            self.assertEqual(res2["state"], "BLOCKED")
            inv_failures = [f for f in res2["context"]["gate_summary"]["failures"] if f.get("gate") == "repo_invariants"]
            self.assertEqual(len(inv_failures), 1)
            self.assertEqual(inv_failures[0]["rule"], "must-have-header")
            self.assertEqual(inv_failures[0]["exit_code"], 1)
            self.assertFalse(inv_failures[0]["timed_out"])

    def test_verify_push_requires_clean_gate_evidence_for_an_ordinary_done_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            sha = _init_git_repo(repo)
            config = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "runs.db")
            with closing(store.connect(config.db_path)) as conn:
                def record(name, checkout):
                    _record_run(conn, run_id=name, repo_root=repo, base_sha=sha, current_sha=sha,
                                final_state="DONE", canonical_repo_root=repo.resolve(), checkout=checkout)

                def verify():
                    return state_machine.verify_push(conn, config, repo_root=str(repo), sha=sha)

                file = repo / "src" / "app.py"
                clean = file.read_bytes()
                file.write_text("def value():\n    return 2\n", encoding="utf-8")
                record("uncommitted", {"head": sha, "dirty": True})
                file.write_bytes(clean)
                self.assertFalse(verify()["passed"])
                self.assertEqual(verify()["reason"], "done_run_was_dirty")

                for name, status in (
                    ("missing", {}),
                    ("missing-head", {"dirty": False}),
                    ("wrong-head", {"head": "1" * 40, "dirty": False}),
                    ("unknown", {"head": sha, "dirty": None}),
                ):
                    record(name, status)
                    self.assertFalse(verify()["passed"], name)
                record("checked", {"head": sha, "dirty": False})
                record("newer-dirty", {"head": sha, "dirty": True})
                result = verify()
                self.assertTrue(result["passed"], result)
                self.assertEqual(result["matched_done_run_id"], "checked")

    def test_verify_push_reports_warn_rules_without_masking_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            sha = _init_git_repo(repo)
            state = root / "state"
            db = state / "runner.sqlite3"
            with closing(store.connect(db)) as conn:
                _record_run(conn, run_id="warn", repo_root=repo, base_sha=sha,
                            current_sha=sha, final_state="DONE", canonical_repo_root=repo.resolve())
            rule = dict(name="lint", enforcement="warn", when_paths=["src/**"], commands=["echo diagnostic && false"])
            profile = dict(invariant_rules=[rule], companion_path_rules=[
                dict(name="docs", when_paths=["src/**"], require_any_paths=["docs/**"], enforcement="warn")])
            argv = ["--db", str(db), "--state-dir", str(state), "verify-push", "--repo", str(repo)]
            for severity, expected in (("warn", 0), ("block", 1)):
                rule["enforcement"] = severity
                (repo / ".omb-runner.json").write_text(json.dumps(profile))
                code, result = self._run_cli(argv)
                self.assertEqual(code, expected, result)
                names = {w["rule"] for w in result["warnings"]}
                self.assertEqual(names, {"docs", "lint"} if severity == "warn" else {"docs"})
                self.assertIn("diagnostic", result["invariant_results"][0]["output_tail"])

    def test_verify_push_blocks_non_done_rebased_and_failing_invariants_and_passes_worktree_done(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            main_repo = root / "service-repo"
            base_sha = _init_git_repo(main_repo)

            wt1 = root / "service-wt-1"
            _git(main_repo, "worktree", "add", "-q", "-b", "feat/work", str(wt1), "HEAD")

            # Commit 1: unverified manual commit -> blocked (missing_done_run_for_sha)
            sha1 = _commit_file(wt1, "src/app.py", "def value():\n    return 10\n", "manual commit")
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(main_repo), "--sha", sha1, "--target-ref", "refs/heads/feat/work",
            ])
            self.assertEqual(code, 1)
            self.assertFalse(out["passed"])
            self.assertEqual(out["status"], "blocked")
            self.assertEqual(out["reason"], "missing_done_run_for_sha")
            self.assertEqual(out["canonical_repo_root"], str(main_repo.resolve()))

            # Record BLOCKED run for sha1 -> blocked (non_done_run_sha:BLOCKED)
            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="run-blocked",
                    repo_root=wt1,
                    base_sha=base_sha,
                    current_sha=sha1,
                    final_state="BLOCKED",
                    canonical_repo_root=main_repo.resolve(),
                )
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(main_repo), "--sha", sha1,
            ])
            self.assertEqual(code, 1)
            self.assertFalse(out["passed"])
            self.assertEqual(out["reason"], "non_done_run_sha:BLOCKED")

            # Record DONE run in linked worktree wt1 -> verify-push from main_repo passes!
            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="run-done-wt",
                    repo_root=wt1,
                    base_sha=base_sha,
                    current_sha=sha1,
                    final_state="DONE",
                    canonical_repo_root=main_repo.resolve(),
                )
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(main_repo), "--sha", sha1,
            ])
            self.assertEqual(code, 0)
            self.assertTrue(out["passed"])
            self.assertEqual(out["status"], "ok")
            self.assertEqual(out["matched_done_run_id"], "run-done-wt")
            self.assertEqual(out["reason"], "verified")

            # Rebased / amended commit after DONE -> new SHA lacks DONE record -> blocked!
            _git(wt1, "commit", "--amend", "-q", "-m", "amended after DONE")
            amended_sha = _git(wt1, "rev-parse", "HEAD").stdout.strip()
            self.assertNotEqual(amended_sha, sha1)
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(wt1), "--sha", amended_sha,
            ])
            self.assertEqual(code, 1)
            self.assertFalse(out["passed"])
            self.assertEqual(out["reason"], "missing_done_run_for_sha")

            # Push-scoped invariant failing on DONE SHA -> blocked & temp worktree cleaned up
            profiles_dir = state_dir / "repo-profiles"
            profiles_dir.mkdir(parents=True, exist_ok=True)
            profile_file = profiles_dir / "service-repo.json"
            profile_file.write_text(
                json.dumps({
                    "invariant_rules": [
                        {"name": "gating-ignored", "scope": "gating", "when_paths": ["src/**"], "commands": ["exit 9"]},
                        {"name": "push-guard", "scope": "push", "when_paths": ["src/**"], "commands": ["grep -q 'return 999' src/app.py"]},
                    ]
                }),
                encoding="utf-8",
            )
            wt_before = _git(main_repo, "worktree", "list", "--porcelain").stdout
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(main_repo), "--sha", sha1,
            ])
            wt_after = _git(main_repo, "worktree", "list", "--porcelain").stdout
            self.assertEqual(code, 1)
            self.assertFalse(out["passed"])
            self.assertEqual(out["status"], "blocked")
            self.assertEqual(out["reason"], "repo_invariant_failed:push-guard")
            self.assertEqual(wt_before, wt_after)

            # Push-scoped invariant passing against committed tree even when working tree is dirty!
            profile_file.write_text(
                json.dumps({
                    "invariant_rules": [
                        {"name": "gating-ignored", "scope": "gating", "when_paths": ["src/**"], "commands": ["exit 9"]},
                        {"name": "push-guard", "scope": "push", "when_paths": ["src/**"], "commands": ["grep -q 'return 10' src/app.py"]},
                    ]
                }),
                encoding="utf-8",
            )
            (wt1 / "src" / "app.py").write_text("CORRUPTED DIRTY WORKTREE\n", encoding="utf-8")
            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(wt1), "--sha", sha1,
            ])
            self.assertEqual(code, 0)
            self.assertTrue(out["passed"])
            self.assertEqual(out["reason"], "verified")
            self.assertEqual(len(out["invariant_results"]), 1)
            self.assertEqual(out["invariant_results"][0]["rule"], "push-guard")

    def test_custom_hooks_directory_never_reports_an_inactive_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, state = root / "project", root / "state"
            _init_git_repo(repo)
            active = repo / ".githooks" / "pre-push"
            active.parent.mkdir()
            active.write_text("#!/bin/sh\nexit 0\n")
            unused = repo / ".git/hooks/pre-push"
            common = ["--state-dir", str(state), "--db", str(state / "db")]
            for custom in [".githooks", str(active.parent), os.devnull]:
                _git(repo, "config", "core.hooksPath", custom)
                with self.subTest(path=custom, entry="install-hook"):
                    code, report = self._run_cli([*common, "install-hook", "--repo", str(repo), "--force"])
                    self.assertEqual(code, 2, report)
                    self.assertIn("core.hooksPath", str(report))
                for flags in (["--dry-run"], []):
                    with self.subTest(path=custom, flags=flags):
                        code, report = self._run_cli([*common, "init", "--repo", str(repo), "--external", *flags])
                        self.assertEqual(code, 0, report)
                        self.assertEqual(report["hook"]["status"], "skipped")
                        self.assertIn("core.hooksPath", report["hook"]["error"])
                        self.assertFalse(report["hook"].get("would_install"))
            self.assertEqual(active.read_text(), "#!/bin/sh\nexit 0\n")
            self.assertFalse(unused.exists())
            _git(repo, "config", "core.hooksPath", str(unused.parent))
            code, report = self._run_cli([*common, "install-hook", "--repo", str(repo)])
            self.assertEqual(code, 0, report)
            self.assertTrue(unused.is_file())

    def test_install_hook_safety_and_real_git_push_enforcement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            bare_remote = root / "origin.git"
            subprocess.run(["git", "init", "--bare", "-q", str(bare_remote)], check=True)

            repo = root / "push-repo"
            base_sha = _init_git_repo(repo)
            _git(repo, "remote", "add", "origin", str(bare_remote))

            # Refuse overwriting unmanaged existing hook without --force
            hook_path = repo / ".git" / "hooks" / "pre-push"
            hook_path.parent.mkdir(parents=True, exist_ok=True)
            hook_path.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
            hook_path.chmod(0o755)

            code, err_out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "install-hook", "--repo", str(repo),
            ])
            self.assertEqual(code, 2)
            self.assertEqual(err_out["status"], "error")

            # --force overwrites unmanaged hook
            code, ok_out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "install-hook", "--repo", str(repo), "--force",
            ])
            self.assertEqual(code, 0)
            self.assertEqual(ok_out["status"], "ok")
            self.assertEqual(Path(ok_out["hook_path"]).resolve(), hook_path.resolve())
            mode = stat.S_IMODE(hook_path.stat().st_mode)
            self.assertTrue(mode & stat.S_IXUSR)
            hook_text = hook_path.read_text(encoding="utf-8")
            self.assertIn("# omb-runner-managed-pre-push", hook_text)
            self.assertIn("verify-push", hook_text)

            # Re-installing over managed hook succeeds without --force
            code, ok_again = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "install-hook", "--repo", str(repo),
            ])
            self.assertEqual(code, 0)
            self.assertEqual(ok_again["status"], "ok")

            # Real git push blocked when HEAD has no DONE run
            new_sha = _commit_file(repo, "src/app.py", "def value():\n    return 2\n", "feature commit")
            push_blocked = _git(repo, "push", "origin", "main", check=False)
            self.assertNotEqual(push_blocked.returncode, 0)
            self.assertIn("missing_done_run_for_sha", push_blocked.stdout + push_blocked.stderr)

            # Record DONE run for new_sha -> real git push succeeds!
            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="run-done-push",
                    repo_root=repo,
                    base_sha=base_sha,
                    current_sha=new_sha,
                    final_state="DONE",
                    canonical_repo_root=repo.resolve(),
                )
            push_ok = _git(repo, "push", "origin", "main", check=False)
            self.assertEqual(push_ok.returncode, 0, msg=push_ok.stdout + push_ok.stderr)

            # Deleting a remote branch (all-zero local SHA) is skipped and allowed
            _git(repo, "checkout", "-q", "-b", "temp-del")
            push_branch = _git(repo, "push", "origin", "temp-del", check=False)
            self.assertEqual(push_branch.returncode, 0, msg=push_branch.stdout + push_branch.stderr)
            push_del = _git(repo, "push", "origin", "--delete", "temp-del", check=False)
            self.assertEqual(push_del.returncode, 0, msg=push_del.stdout + push_del.stderr)

            # Refuse symlink hook
            hook_path.unlink()
            outside_hook = root / "outside-hook.sh"
            outside_hook.write_text("#!/bin/sh\n", encoding="utf-8")
            hook_path.symlink_to(outside_hook)
            code, sym_out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "install-hook", "--repo", str(repo), "--force",
            ])
            self.assertEqual(code, 2)
            self.assertEqual(sym_out["status"], "error")

    def test_linked_worktree_real_git_push_isolates_git_dir_and_cross_repo_db_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            bare_remote = root / "origin.git"
            subprocess.run(["git", "init", "--bare", "-q", str(bare_remote)], check=True)

            main_repo = root / "main-repo"
            base_sha = _init_git_repo(main_repo)
            _git(main_repo, "remote", "add", "origin", str(bare_remote))

            # Unrelated repo with a legacy run (no canonical_repo_root in context)
            other_repo = root / "unrelated-repo"
            other_base = _init_git_repo(other_repo)

            wt_dir = root / "linked-wt"
            _git(main_repo, "worktree", "add", "-q", "-b", "feat/wt-push", str(wt_dir), "HEAD")
            wt_sha = _commit_file(wt_dir, "src/app.py", "def value():\n    return 77\n", "wt commit")

            code, out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "install-hook", "--repo", str(wt_dir),
            ])
            self.assertEqual(code, 0)
            self.assertIn("unset GIT_DIR", Path(out["hook_path"]).read_text(encoding="utf-8"))

            # Seed an unrelated repo's DONE run with the SAME sha (legacy row without canonical_repo_root):
            # pushing from linked worktree (where git exports GIT_DIR) MUST NOT match the unrelated repo's run!
            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="unrelated-done",
                    repo_root=other_repo,
                    base_sha=other_base,
                    current_sha=wt_sha,
                    final_state="DONE",
                    canonical_repo_root=None,
                )

            push_blocked = _git(wt_dir, "push", "origin", "feat/wt-push", check=False)
            self.assertNotEqual(push_blocked.returncode, 0)
            self.assertIn("missing_done_run_for_sha", push_blocked.stdout + push_blocked.stderr)

            # Now record a legitimate DONE run for main-repo/wt_sha and add a push-scoped invariant
            # that runs `git` commands inside the detached worktree!
            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="wt-done",
                    repo_root=wt_dir,
                    base_sha=base_sha,
                    current_sha=wt_sha,
                    final_state="DONE",
                    canonical_repo_root=main_repo.resolve(),
                )

            # Make caller linked worktree dirty AND add a push invariant checking git status is clean and HEAD == wt_sha
            (wt_dir / "src" / "app.py").write_text("DIRTY CALLER WORKTREE\n", encoding="utf-8")
            (wt_dir / ".omb-runner.json").write_text(
                json.dumps({
                    "invariant_rules": [
                        {
                            "name": "detached-git-clean-check",
                            "scope": "push",
                            "when_paths": ["src/**"],
                            "commands": [
                                f'test "$(git rev-parse HEAD)" = "{wt_sha}" && test -z "$(git status --porcelain)"'
                            ],
                        }
                    ]
                }),
                encoding="utf-8",
            )

            push_ok = _git(wt_dir, "push", "origin", "feat/wt-push", check=False)
            self.assertEqual(push_ok.returncode, 0, msg=push_ok.stdout + push_ok.stderr)

            # Also verify direct Python sm.verify_push with leaked GIT_DIR in os.environ
            leaked_git_dir = str(main_repo / ".git" / "worktrees" / "linked-wt")
            with patch.dict(os.environ, {"GIT_DIR": leaked_git_dir}):
                with closing(store.connect(db_path)) as conn:
                    res = state_machine.verify_push(
                        conn,
                        RunnerConfig(state_dir=state_dir, db_path=db_path),
                        repo_root=str(wt_dir),
                        sha=wt_sha,
                    )
                    self.assertTrue(res["passed"])
                    self.assertEqual(res["matched_done_run_id"], "wt-done")
                    # Ensure unrelated repo's run is NOT returned for main_repo even with GIT_DIR set
                    matched_ids = {
                        r["run_id"]
                        for r in store.list_runs_for_canonical_repo(conn, str(main_repo.resolve()), str(wt_dir))
                    }
                    self.assertIn("wt-done", matched_ids)
                    self.assertNotIn("unrelated-done", matched_ids)

    def test_non_ascii_touched_paths_match_invariants_in_gating_and_verify_push(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "korean-docs-repo"
            base_sha = _init_git_repo(repo)
            cur_sha = _commit_file(repo, "docs/설계.md", "# 설계 문서\n", "add korean doc")

            (repo / ".omb-runner.json").write_text(
                json.dumps({
                    "invariant_rules": [
                        {"name": "korean-gating", "scope": "gating", "when_paths": ["docs/**"], "commands": ["exit 3"]},
                        {"name": "korean-push", "scope": "push", "when_paths": ["docs/**"], "commands": ["exit 4"]},
                    ]
                }),
                encoding="utf-8",
            )

            with closing(store.connect(db_path)) as conn:
                # 1. Gating matches docs/설계.md via git diff --name-only -z
                run = store.create_run(
                    conn,
                    run_id="kor-gate",
                    plan_id="p1",
                    task_id="t1",
                    repo_root=str(repo),
                    base_sha=base_sha,
                    context={
                        "task_snapshot": {"write_paths": [], "verification": []},
                        "verification_specs": [],
                        "verification_results": {},
                    },
                    max_retries=0,
                    now=1000,
                )
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
                    run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture", context=run["context"], current_sha=cur_sha, now=1000)

                with patch.object(
                    state_machine.integrations,
                    "repo_status",
                    return_value=(0, {"status": "ok", "result": {"head": cur_sha, "dirty": False, "changes": []}}, ""),
                ):
                    gated = state_machine._handle_gating(conn, config, run, lambda: 1001)
                self.assertEqual(gated["state"], "BLOCKED")
                inv_fails = [f for f in gated["context"]["gate_summary"]["failures"] if f.get("gate") == "repo_invariants"]
                self.assertEqual([f["rule"] for f in inv_fails], ["korean-gating"])

                # 2. verify-push matches docs/설계.md via git diff / diff-tree -z
                _record_run(
                    conn,
                    run_id="kor-done",
                    repo_root=repo,
                    base_sha=base_sha,
                    current_sha=cur_sha,
                    final_state="DONE",
                    canonical_repo_root=repo.resolve(),
                )
                vp = state_machine.verify_push(conn, config, repo_root=str(repo), sha=cur_sha)
                self.assertFalse(vp["passed"])
                self.assertEqual(vp["reason"], "repo_invariant_failed:korean-push")

    def test_invalid_repo_profile_handled_cleanly_in_gating_and_code_review_deep(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "broken-profile-repo"
            base_sha = _init_git_repo(repo)
            (repo / ".omb-runner.json").write_text("{not valid json", encoding="utf-8")

            with closing(store.connect(db_path)) as conn:
                # 1. _handle_gating transitions cleanly to BLOCKED and releases resource leases
                run = store.create_run(
                    conn,
                    run_id="bad-prof-gate",
                    plan_id="p1",
                    task_id="t1",
                    repo_root=str(repo),
                    base_sha=base_sha,
                    context={
                        "task_snapshot": {"write_paths": ["src/app.py"], "verification": []},
                        "verification_specs": [],
                        "verification_results": {},
                    },
                    max_retries=0,
                    now=1000,
                )
                ok, _ = store.acquire_leases(conn, run_id="bad-prof-gate", owner_step="EXECUTING", resource_keys=["write:test"], now=1000)
                self.assertTrue(ok)
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
                    run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture", context=run["context"], current_sha=base_sha, now=1000)

                with patch.object(
                    state_machine.integrations,
                    "repo_status",
                    return_value=(0, {"status": "ok", "result": {"head": base_sha, "dirty": False, "changes": []}}, ""),
                ):
                    gated = state_machine._handle_gating(conn, config, run, lambda: 1001)

                self.assertEqual(gated["state"], "BLOCKED")
                leases_left = conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id = ?", ("bad-prof-gate",)).fetchone()[0]
                self.assertEqual(leases_left, 0)
                inv_fails = [f for f in gated["context"]["gate_summary"]["failures"] if f.get("gate") == "repo_invariants"]
                self.assertEqual(len(inv_fails), 1)
                self.assertEqual(inv_fails[0]["reason"], "invalid_repo_profile")

                # 2. _run_code_review_deep returns verdict=unverified instead of crashing
                ctx = {
                    "task_snapshot": {"goal": "Test", "acceptance": ["ok"], "write_paths": ["src/app.py"]},
                    "verifier_substeps": {},
                    "verification_results": {},
                }
                _, outcome, _ = verifiers._run_code_review_deep(
                    conn,
                    config,
                    run,
                    ctx,
                    {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": False},
                    pick_candidate_fn=lambda c, s: None,
                    next_attempt_fn=store.next_attempt_number,
                    now_fn=lambda: 1001,
                )
                self.assertEqual(outcome, "done")
                self.assertEqual(ctx["verification_results"]["code-reviewer"]["verdict"], "unverified")
                self.assertIn("invalid_repo_profile", ctx["verification_results"]["code-reviewer"]["findings"][0])

    def test_start_run_canonical_root_verify_push_errors_and_symlink_profiles_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "canon-repo"
            head_sha = _init_git_repo(repo)
            wt_dir = root / "canon-wt"
            _git(repo, "worktree", "add", "-q", "-b", "wt-start", str(wt_dir), "HEAD")

            # start_run stores canonical_repo_root in context (even when started from linked worktree)
            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "plan_id": "p-canon",
                    "project_root": str(wt_dir),
                    "goal": "Test canonical root storage",
                    "tasks": [{
                        "task_id": "t1",
                        "title": "Task 1",
                        "goal": "Do nothing",
                        "depends_on": [],
                        "acceptance": ["ok"],
                        "verification": ["true"],
                        "write_paths": ["src/app.py"],
                        "read_paths": [],
                        "required_tools": [],
                        "resources": [],
                    }],
                }),
                encoding="utf-8",
            )
            with closing(store.connect(db_path)) as conn:
                with patch.object(
                    state_machine.integrations,
                    "repo_status",
                    return_value=(0, {"status": "ok", "result": {"head": head_sha, "dirty": False, "changes": []}}, ""),
                ), patch.object(state_machine, "drive", return_value={"state": "INIT"}):
                    state_machine.start_run(
                        conn,
                        config,
                        run_id="run-canon-check",
                        plan_path=str(plan_path),
                        task_id="t1",
                        repo_root=str(wt_dir),
                        now_fn=lambda: 1000,
                    )
                stored = store.load_run(conn, "run-canon-check")
                self.assertEqual(stored["context"]["canonical_repo_root"], str(repo.resolve()))

            # verify-push default HEAD sha + invalid repo / invalid sha error exits 2
            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="run-head-done",
                    repo_root=wt_dir,
                    base_sha=head_sha,
                    current_sha=head_sha,
                    final_state="DONE",
                    canonical_repo_root=repo.resolve(),
                )
            code, ok_head = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(repo),
            ])
            self.assertEqual(code, 0)
            self.assertEqual(ok_head["sha"], head_sha)
            self.assertTrue(ok_head["passed"])

            code_bad_sha, bad_sha_out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(repo), "--sha", "deadbeefdeadbeef",
            ])
            self.assertEqual(code_bad_sha, 2)
            self.assertEqual(bad_sha_out["status"], "error")

            code_bad_repo, bad_repo_out = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(db_path),
                "verify-push", "--repo", str(root / "does-not-exist"),
            ])
            self.assertEqual(code_bad_repo, 2)
            self.assertEqual(bad_repo_out["status"], "error")

            # Symlink repo-profiles directory rejected
            ext_profiles = root / "ext-profiles"
            ext_profiles.mkdir()
            (state_dir / "repo-profiles").symlink_to(ext_profiles)
            with self.assertRaises(ValueError):
                repo_profile.load_repo_profile(config, repo)

    def test_require_clean_commit_cli_and_profile_validation_and_push_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            repo = root / "clean-commit-repo"
            base_sha = _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"])

            # Invalid non-bool require_clean_commit in repo profile must raise ValueError
            profile_path = repo / ".omb-runner.json"
            profile_path.write_text(json.dumps({"require_clean_commit": "yes"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                repo_profile.load_repo_profile(RunnerConfig(state_dir=state_dir, db_path=db_path), repo)
            profile_path.unlink()

            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "plan_id": "clean-commit-plan",
                    "project_root": str(repo),
                    "goal": "Commit clean changes",
                    "tasks": [{
                        "task_id": "t1",
                        "title": "Update app",
                        "goal": "Update app and commit",
                        "depends_on": [],
                        "acceptance": ["committed clean"],
                        "verification": ["true"],
                        "write_paths": ["src/app.py"],
                        "read_paths": [],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "requested_profile": "agy-neon-high",
                        "role": "worker",
                    }],
                }),
                encoding="utf-8",
            )

            prompts_seen = root / "prompts.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
with open({str(prompts_seen)!r}, "a", encoding="utf-8") as f:
    f.write(prompt + "\\n===END===\\n")
if "이전 게이트 실패 피드백" not in prompt:
    Path("src/app.py").write_text("def value():\\n    return 11\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "dirty", "remaining_issues": [], "question": None}}
else:
    subprocess.run(["git", "add", "src/app.py"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "commit app update"], check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": sha, "test_summary": "committed", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-cc", "structured_output": out}}))
""",
            )

            with patch.dict(os.environ, {"OMB_AGY_BIN": mock_agy}):
                code, out = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(state_dir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--require-clean-commit", "--authorize", "--max-retries", "1", "--run-id", "run-cc-cli",
                ])
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["state"], "DONE")
            self.assertEqual(out["retry_count"], 1)
            self.assertNotEqual(out["current_sha"], base_sha)
            self.assertTrue(out["gate_summary"]["checks"]["clean_commit"]["passed"])
            self.assertFalse(out["gate_summary"]["checks"]["repo_status"]["dirty"])
            self.assertEqual(out["gate_summary"]["checks"]["verify_files"]["status"], "ok")
            self.assertIn("require_clean_commit", prompts_seen.read_text(encoding="utf-8"))

            # Resulting DONE SHA immediately passes verify-push
            vp_code, vp_out = self._run_cli([
                "--db", str(db_path), "--state-dir", str(state_dir),
                "verify-push", "--repo", str(repo), "--sha", out["current_sha"],
            ])
            self.assertEqual(vp_code, 0, msg=vp_out)
            self.assertTrue(vp_out["passed"])
            self.assertEqual(vp_out["matched_done_run_id"], "run-cc-cli")

            # Also verify repo profile {"require_clean_commit": true} blocks dirty runs when CLI flag is omitted
            profile_path.write_text(json.dumps({"require_clean_commit": True}), encoding="utf-8")
            _git(repo, "add", ".omb-runner.json")
            _git(repo, "commit", "-q", "-m", "enable require_clean_commit in profile")
            mock_dirty_only = _write_exec(
                root / "mock-agy-dirty",
                """
import json
from pathlib import Path
Path("src/app.py").write_text("def value():\\n    return 99\\n", encoding="utf-8")
print(json.dumps({
    "conversation_id": "conv-dirty",
    "structured_output": {"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "dirty", "remaining_issues": [], "question": None},
}))
""",
            )
            with patch.dict(os.environ, {"OMB_AGY_BIN": mock_dirty_only}):
                c_blk, r_blk = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(state_dir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--authorize", "--max-retries", "0", "--run-id", "run-cc-profile-blk",
                ])
            self.assertEqual(c_blk, 1, msg=r_blk)
            self.assertEqual(r_blk["state"], "BLOCKED")
            reasons = {f["reason"] for f in r_blk["gate_summary"]["failures"]}
            self.assertIn("working_tree_dirty", reasons)
            self.assertIn("no_new_commit_created", reasons)

    def test_detect_test_log_format_rules(self):
        self.assertEqual(integrations.detect_test_log_format("python3 -B -m unittest discover -s test -v"), "unittest")
        self.assertEqual(integrations.detect_test_log_format("npx vitest run"), "vitest")
        self.assertEqual(integrations.detect_test_log_format("cd tools/typst-preview-frontend && npx vitest run"), "vitest")
        self.assertEqual(integrations.detect_test_log_format("node --test tools/flow-reader/tests/test_*.mjs"), "node-test")
        self.assertIsNone(integrations.detect_test_log_format("node --test a.mjs && eslint . && node --test b.mjs"))
        self.assertIsNone(integrations.detect_test_log_format("eslint src/ --max-warnings 0"))
        self.assertEqual(integrations.detect_test_log_format("custom-cmd", strict_unittest_log=True), "unittest")

    def test_default_gate_timeout_and_env_override(self):
        self.assertEqual(RunnerConfig().default_gate_timeout_sec, 600)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OMB_RUNNER_GATE_TIMEOUT_SEC", None)
            self.assertEqual(RunnerConfig.from_env().default_gate_timeout_sec, 600)
        with patch.dict(os.environ, {"OMB_RUNNER_GATE_TIMEOUT_SEC": "900"}):
            self.assertEqual(RunnerConfig.from_env().default_gate_timeout_sec, 900)
        for bad in ("0", "-5", "abc"):
            with patch.dict(os.environ, {"OMB_RUNNER_GATE_TIMEOUT_SEC": bad}):
                with self.assertRaises(ValueError):
                    RunnerConfig.from_env()

    def test_invariant_rule_timeout_sec_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")
            repo = root / "timeout-val-repo"
            sha = _init_git_repo(repo)
            profiles_dir = state_dir / "repo-profiles"
            profiles_dir.mkdir(parents=True)
            ext_profile = profiles_dir / "timeout-val-repo.json"
            repo_profile_path = repo / ".omb-runner.json"

            # Valid positive int and null (unset) accepted in both repo-profiles/*.json and .omb-runner.json
            ext_profile.write_text(json.dumps({
                "invariant_rules": [
                    {"name": "r1", "when_paths": ["src/**"], "commands": ["true"], "timeout_sec": 1200},
                    {"name": "r2", "when_paths": ["src/**"], "commands": ["true"], "timeout_sec": None},
                ]
            }), encoding="utf-8")
            loaded = repo_profile.load_repo_profile(config, repo)
            self.assertEqual(repo_profile.resolve_invariant_timeout_sec(loaded["invariant_rules"][0], config), 1200)
            self.assertEqual(repo_profile.resolve_invariant_timeout_sec(loaded["invariant_rules"][1], config), 600)

            for bad in (0, -1, True, False, 1.5, "600", {}):
                with self.subTest(bad=bad):
                    repo_profile_path.write_text(json.dumps({
                        "invariant_rules": [
                            {"name": "bad-rule", "when_paths": ["src/**"], "commands": ["true"], "timeout_sec": bad},
                        ]
                    }), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "timeout_sec must be a positive integer"):
                        repo_profile.load_repo_profile(config, repo)

            # verify-push rejects invalid timeout_sec cleanly with exit code 2 once DONE run exists
            with closing(store.connect(config.db_path)) as conn:
                _record_run(
                    conn,
                    run_id="val-done",
                    repo_root=repo,
                    base_sha=sha,
                    current_sha=sha,
                    final_state="DONE",
                    canonical_repo_root=repo.resolve(),
                )
            code, err = self._run_cli([
                "--state-dir", str(state_dir), "--db", str(config.db_path),
                "verify-push", "--repo", str(repo),
            ])
            self.assertEqual(code, 2, err)
            self.assertEqual(err["status"], "error")
            self.assertIn("timeout_sec", err["error"])

    def test_invariant_rule_per_rule_timeout_in_gating_and_verify_push(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "per-rule-timeout-repo"
            base_sha = _init_git_repo(repo)
            cur_sha = _commit_file(repo, "src/app.py", "def value():\n    return 5\n", "update")

            profiles_dir = state_dir / "repo-profiles"
            profiles_dir.mkdir(parents=True)
            profile_path = profiles_dir / "per-rule-timeout-repo.json"
            sleep_cmd = f"{shlex.quote(sys.executable)} -c \"import time; time.sleep(2.5)\""
            profile_path.write_text(json.dumps({
                "invariant_rules": [
                    {"name": "fast-default", "scope": "both", "when_paths": ["src/**"], "commands": ["true"]},
                    {"name": "short-timeout", "scope": "both", "when_paths": ["src/**"], "commands": [sleep_cmd], "timeout_sec": 1},
                ]
            }), encoding="utf-8")

            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="done-timeout",
                    repo_root=repo,
                    base_sha=base_sha,
                    current_sha=cur_sha,
                    final_state="DONE",
                    canonical_repo_root=repo.resolve(),
                )
                # 1. verify-push applies 1s timeout to short-timeout rule (600s default to fast-default) and blocks
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    vp_code, vp_out = self._run_cli([
                        "--state-dir", str(state_dir), "--db", str(db_path),
                        "verify-push", "--repo", str(repo), "--sha", cur_sha,
                    ])
                self.assertEqual(vp_code, 1, vp_out)
                self.assertFalse(vp_out["passed"])
                self.assertEqual(vp_out["reason"], "repo_invariant_failed:short-timeout")
                by_rule = {r["rule"]: r for r in vp_out["invariant_results"]}
                self.assertEqual(by_rule["fast-default"]["timeout_sec"], 600)
                self.assertFalse(by_rule["fast-default"]["timed_out"])
                self.assertEqual(by_rule["short-timeout"]["timeout_sec"], 1)
                self.assertTrue(by_rule["short-timeout"]["timed_out"])
                self.assertEqual(by_rule["short-timeout"]["exit_code"], -1)
                self.assertGreaterEqual(by_rule["short-timeout"]["duration_sec"], 0.9)
                # Timed-out failure does not emit a slow_invariant warning
                self.assertFalse(any(w.get("reason") == "slow_invariant" for w in vp_out["warnings"]))
                self.assertNotIn("OMB_WARNING:", err_buf.getvalue())

                # 2. Gating enforces per-rule timeout_sec and keeps default 600s when omitted
                run = store.create_run(
                    conn,
                    run_id="gate-timeout",
                    plan_id="p1",
                    task_id="t1",
                    repo_root=str(repo),
                    base_sha=base_sha,
                    context={
                        "task_snapshot": {"write_paths": ["src/app.py"], "verification": []},
                        "verification_specs": [],
                        "verification_results": {},
                    },
                    max_retries=0,
                    now=1000,
                )
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
                    run = store.commit_step(
                        conn, run["run_id"], next_state=st, reason="fixture",
                        context=run["context"], current_sha=cur_sha, now=1000,
                    )

                observed_timeouts = []
                orig_run = state_machine.integrations.run_verification_command

                def capture_timeout(command, *, repo_root, log_path, timeout_sec=300, env_overrides=None):
                    observed_timeouts.append(timeout_sec)
                    return orig_run(
                        command, repo_root=repo_root, log_path=log_path,
                        timeout_sec=timeout_sec, env_overrides=env_overrides,
                    )

                with patch.object(
                    state_machine.integrations,
                    "repo_status",
                    return_value=(0, {"status": "ok", "result": {"head": cur_sha, "dirty": False, "changes": []}}, ""),
                ), patch.object(
                    state_machine.integrations,
                    "run_verification_command",
                    side_effect=capture_timeout,
                ):
                    gated = state_machine._handle_gating(conn, config, run, lambda: 1001)

                self.assertEqual(observed_timeouts, [600, 1])
                self.assertEqual(gated["state"], "BLOCKED")
                gate_invs = {r["rule"]: r for r in gated["context"]["gate_summary"]["checks"]["repo_invariants"]}
                self.assertEqual(gate_invs["fast-default"]["timeout_sec"], 600)
                self.assertEqual(gate_invs["short-timeout"]["timeout_sec"], 1)
                self.assertTrue(gate_invs["short-timeout"]["timed_out"])

    def test_slow_invariant_warning_and_omb_warning_in_gating_and_verify_push(self):
        # 1. Exact threshold behavior at SLOW_INVARIANT_WARN_RATIO (65%)
        threshold = round(600 * repo_profile.SLOW_INVARIANT_WARN_RATIO, 3)
        self.assertIsNone(repo_profile.evaluate_slow_invariant_warning(
            rule_name="r", duration_sec=threshold, timeout_sec=600,
        ))
        slow = repo_profile.evaluate_slow_invariant_warning(
            rule_name="r", duration_sec=threshold + 0.1, timeout_sec=600,
        )
        self.assertIsNotNone(slow)
        self.assertEqual(slow["reason"], "slow_invariant")
        self.assertTrue(slow["message"].startswith("OMB_WARNING:"))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig(state_dir=state_dir, db_path=db_path)
            repo = root / "slow-inv-repo"
            base_sha = _init_git_repo(repo)
            cur_sha = _commit_file(repo, "src/app.py", "def value():\n    return 9\n", "slow check")

            # Real wall-clock slow pass with timeout_sec=1 and 0.75s sleep -> non-blocking OMB_WARNING
            slow_pass_cmd = f"{shlex.quote(sys.executable)} -c \"import time; time.sleep(0.75)\""
            (repo / ".omb-runner.json").write_text(json.dumps({
                "invariant_rules": [
                    {"name": "slow-real", "scope": "both", "when_paths": ["src/**"], "commands": [slow_pass_cmd], "timeout_sec": 1},
                ]
            }), encoding="utf-8")

            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="done-slow",
                    repo_root=repo,
                    base_sha=base_sha,
                    current_sha=cur_sha,
                    final_state="DONE",
                    canonical_repo_root=repo.resolve(),
                )
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                vp_code, vp_out = self._run_cli([
                    "--state-dir", str(state_dir), "--db", str(db_path),
                    "verify-push", "--repo", str(repo), "--sha", cur_sha,
                ])
            self.assertEqual(vp_code, 0, vp_out)
            self.assertTrue(vp_out["passed"])
            self.assertEqual(vp_out["invariant_results"][0]["timeout_sec"], 1)
            self.assertGreater(vp_out["invariant_results"][0]["duration_sec"], 0.65)
            self.assertEqual(len(vp_out["warnings"]), 1)
            self.assertEqual(vp_out["warnings"][0]["reason"], "slow_invariant")
            self.assertIn("OMB_WARNING:", vp_out["warnings"][0]["message"])
            self.assertIn("slow-real", vp_out["warnings"][0]["message"])
            self.assertIn("OMB_WARNING:", err_buf.getvalue())
            self.assertIn("slow-real", err_buf.getvalue())

            # 2. Deterministic timing test with default 600s timeout across preflight -> gating reuse & verify-push
            (repo / ".omb-runner.json").write_text(json.dumps({
                "invariant_rules": [
                    {"name": "slow-default-600", "scope": "both", "when_paths": ["src/**"], "commands": ["true"]},
                    {"name": "fast-default-600", "scope": "both", "when_paths": ["src/**"], "commands": ["true"]},
                ]
            }), encoding="utf-8")
            cur_sha2 = _commit_file(repo, "src/app.py", "def value():\n    return 10\n", "second commit")
            with closing(store.connect(db_path)) as conn:
                _record_run(
                    conn,
                    run_id="done-slow-600",
                    repo_root=repo,
                    base_sha=base_sha,
                    current_sha=cur_sha2,
                    final_state="DONE",
                    canonical_repo_root=repo.resolve(),
                )

                clock = [1000.0]

                def fake_run_cmd(command, *, repo_root, log_path, timeout_sec=300, env_overrides=None):
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text("ok\n", encoding="utf-8")
                    # First command takes 410s (> 65% of 600s); second takes 390s (== 65%, not >)
                    delta = 410.0 if len(calls) % 2 == 0 else 390.0
                    calls.append(timeout_sec)
                    clock[0] += delta
                    return 0, False

                calls: list[int] = []
                vp_err = io.StringIO()
                with patch.object(repo_profile.time, "monotonic", side_effect=lambda: clock[0]), patch.object(
                    state_machine.integrations, "run_verification_command", side_effect=fake_run_cmd,
                ), redirect_stderr(vp_err):
                    vp_out2 = state_machine.verify_push(conn, config, repo_root=str(repo), sha=cur_sha2)
                self.assertTrue(vp_out2["passed"])
                self.assertEqual(calls, [600, 600])
                self.assertEqual([r["duration_sec"] for r in vp_out2["invariant_results"]], [410.0, 390.0])
                self.assertEqual([w["rule"] for w in vp_out2["warnings"]], ["slow-default-600"])
                self.assertIn("OMB_WARNING:", vp_err.getvalue())

                # Preflight -> Gating reuse path preserves slow_invariant warning and passes non-blockingly
                run_pre = store.create_run(
                    conn,
                    run_id="preflight-slow",
                    plan_id="p1",
                    task_id="t1",
                    repo_root=str(repo),
                    base_sha=base_sha,
                    context={
                        "task_snapshot": {"write_paths": ["src/app.py"], "verification": []},
                        "verification_specs": [],
                        "verification_results": {},
                    },
                    max_retries=0,
                    now=1000,
                )
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                    run_pre = store.commit_step(
                        conn, run_pre["run_id"], next_state=st, reason="fixture",
                        context=run_pre["context"], current_sha=cur_sha2, now=1000,
                    )

                calls.clear()
                pre_err = io.StringIO()
                with patch.object(repo_profile.time, "monotonic", side_effect=lambda: clock[0]), patch.object(
                    state_machine.integrations,
                    "repo_status",
                    return_value=(0, {"status": "ok", "result": {"head": cur_sha2, "dirty": False, "changes": []}}, ""),
                ), patch.object(
                    state_machine.integrations, "run_verification_command", side_effect=fake_run_cmd,
                ), redirect_stderr(pre_err):
                    after_gate = state_machine.drive(conn, config, run_pre["run_id"], now_fn=lambda: 1001)

                self.assertEqual(calls, [600, 600])
                self.assertEqual(after_gate["state"], "DONE")
                gate_sum = after_gate["gate_summary"]
                self.assertTrue(gate_sum["passed"])
                self.assertEqual([r["duration_sec"] for r in gate_sum["checks"]["repo_invariants"]], [410.0, 390.0])
                self.assertEqual([w["rule"] for w in gate_sum["warnings"]], ["slow-default-600"])
                self.assertEqual(gate_sum["warnings"][0]["reason"], "slow_invariant")
                self.assertIn("OMB_WARNING:", pre_err.getvalue())

                # Failing command over threshold MUST NOT produce a slow_invariant warning
                def fake_fail_slow(command, *, repo_root, log_path, timeout_sec=300, env_overrides=None):
                    clock[0] += 450.0
                    return 1, False

                fail_err = io.StringIO()
                with patch.object(repo_profile.time, "monotonic", side_effect=lambda: clock[0]), patch.object(
                    state_machine.integrations, "run_verification_command", side_effect=fake_fail_slow,
                ), redirect_stderr(fail_err):
                    vp_fail = state_machine.verify_push(conn, config, repo_root=str(repo), sha=cur_sha2)
                self.assertFalse(vp_fail["passed"])
                self.assertEqual(vp_fail["warnings"], [])
                self.assertNotIn("OMB_WARNING:", fail_err.getvalue())

    def test_invariant_requires_real_unittest_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "example.py").write_text(
                "import unittest\nclass Example(unittest.TestCase):\n"
                "    @unittest.skip('not available')\n    def test_skip(self): pass\n"
                "    def test_ok(self): pass\n", encoding="utf-8")
            config = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "runner.sqlite3")
            for test, enforcement in (("test_skip", "block"), ("test_skip", "warn"), ("test_ok", "block")):
                with self.subTest(test=test, enforcement=enforcement):
                    cmd = f"{shlex.quote(sys.executable)} -B -m unittest example.Example.{test}"
                    rules = [{"name": "check", "commands": [cmd], "enforcement": enforcement}]
                    records, warnings, failures = repo_profile.run_invariant_rules(
                        rules=rules, include_log_path=True,
                        config=config, repo_root=str(root), command_prefix="",
                        log_path_fn=lambda _: root / f"{test}-{enforcement}.log",
                        run_command_fn=integrations.run_verification_command, gate_name="repo_invariants")
                    self.assertEqual(integrations.invariant_results_match(rules, records), not failures)
                    if test == "test_ok":
                        missing = dict(records[0])
                        del missing["test_log"]
                        self.assertFalse(integrations.invariant_results_match(rules, [missing]))
                    self.assertEqual(records[0]["exit_code"], 0)
                    self.assertEqual(len(failures), int(test == "test_skip" and enforcement == "block"))
                    self.assertEqual(len(warnings), int(test == "test_skip" and enforcement == "warn"))
                    self.assertEqual(records[0]["test_log"]["result"]["test_status"],
                                     "passed" if test == "test_ok" else "unverified")
                    if test == "test_skip":
                        self.assertEqual((failures or warnings)[0]["reason"], "unittest_log_unverified")

    def test_companion_requires_literal_git_path(self):
        profile = {"companion_path_rules": [{"name": "schema", "when_paths": ["src/**"],
                                             "require_any_paths": ["schemas/*.json"]}]}
        for scope in ("gating", "push"):
            paths = ["src/handler.py", "schemas/model.json "]
            result, = repo_profile.evaluate_companion_path_rules(profile, paths, scope=scope)
            self.assertFalse(result["passed"])
            self.assertEqual(result["satisfied_by"], [])
            paths.append("schemas/model.json")
            result, = repo_profile.evaluate_companion_path_rules(profile, paths, scope=scope)
            self.assertTrue(result["passed"])
            self.assertEqual(result["satisfied_by"], ["schemas/model.json"])

    def test_invariant_log_reading_skips_gating_failures_and_bounds_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "runner.sqlite3")
            rule = {"name": "noisy-rule", "when_paths": ["src/**"], "commands": ["noisy"]}

            # 1. Gating failure / timeout (include_output_tail=False) must never read the log file
            for outcome in ((1, False), (-1, True)):
                with self.subTest(outcome=outcome):
                    log_file = root / f"fail-{outcome[0]}.log"
                    log_file.write_text("huge failure output\n", encoding="utf-8")
                    with patch.object(Path, "read_text", side_effect=MemoryError("unbounded read")), patch.object(
                        Path, "open", side_effect=MemoryError("should not open log on gating failure"),
                    ):
                        results, warnings, failures = repo_profile.run_invariant_rules(
                            rules=[rule],
                            config=config,
                            repo_root=str(root),
                            command_prefix="",
                            log_path_fn=lambda _: log_file,
                            run_command_fn=lambda cmd, **kw: outcome,
                            include_log_path=True,
                            include_output_tail=False,
                            gate_name="repo_invariants",
                        )
                    self.assertEqual(len(results), 1)
                    self.assertEqual(warnings, [])
                    self.assertEqual(len(failures), 1)
                    self.assertEqual(failures[0]["exit_code"], outcome[0])
                    self.assertEqual(failures[0]["timed_out"], outcome[1])

            # 2. Bounded tail & streaming marker scan work across chunk boundaries without read_text()
            big_log = root / "big.log"
            marker = "OMB_WARNING: missing findings ledger: .omb/open-findings.json"
            chunk = 128
            # Place marker across a chunk boundary and append > _LOG_TAIL_READ_BYTES trailing bytes
            prefix = "A" * (chunk - 10)
            suffix = "\n" + ("B" * (repo_profile._LOG_TAIL_READ_BYTES + 2048)) + "TAIL_END_MARKER"
            big_log.write_text(prefix + marker + suffix, encoding="utf-8")

            with patch.object(Path, "read_text", side_effect=MemoryError("unbounded read")):
                self.assertTrue(repo_profile._log_contains_marker(big_log, marker, chunk_bytes=chunk))
                tail = repo_profile._read_log_tail(big_log, max_chars=500)
                self.assertEqual(len(tail), 500)
                self.assertTrue(tail.endswith("TAIL_END_MARKER"))

                results, warnings, failures = repo_profile.run_invariant_rules(
                    rules=[rule],
                    config=config,
                    repo_root=str(root),
                    command_prefix="",
                    log_path_fn=lambda _: big_log,
                    run_command_fn=lambda cmd, **kw: (0, False),
                    include_output_tail=True,
                )
            self.assertEqual(failures, [])
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["output_tail"].endswith("TAIL_END_MARKER"))
            self.assertEqual([w["reason"] for w in warnings], ["missing_findings_ledger"])


if __name__ == "__main__":
    unittest.main()
