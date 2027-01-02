from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase

from omb_runner import bootstrap
from omb_runner.cli import main as runner_main
from omb_runner.config import RunnerConfig
from omb_runner import repo_profile


def _init_git_repo(repo: Path, *, with_origin_main: bool = False) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo, check=True)
    if with_origin_main:
        bare = repo.parent / f"{repo.name}-origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "set-head", "origin", "main"], cwd=repo, check=True)


def _write_exec(path: Path, body: str = "exit 0\n") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


class BootstrapInitDoctorTests(IsolatedRunnerTestCase):
    def test_invalid_environment_is_a_structured_input_error(self):
        from unittest.mock import patch
        with patch.dict(os.environ, OMB_IGNORE_HOST_ENV="1", OMB_MAX_PARALLEL_VERIFIERS="0"), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(runner_main(["doctor"]), 2)
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], "error")
        self.assertIn("OMB_MAX_PARALLEL_VERIFIERS", result["error"])

    def test_declared_node_test_targets_take_priority_over_auto_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for script, command in (
                ("node --test checks/smoke.mjs", "node --test checks/smoke.mjs"),
                ("vitest run checks/one.spec.ts", "npx vitest run checks/one.spec.ts"),
                ("node --test checks/foo.mjs && node --test checks/bar.mjs", "npm test"),
                ("jest", "npm test"),
            ):
                with self.subTest(script=script):
                    (repo / "package.json").write_text(json.dumps({
                        "scripts": {"test": script}, "devDependencies": {"vitest": "1.0.0"}}))
                    self.assertEqual(bootstrap.detect_repo_defaults(repo)["test_commands"], [command])

    def test_npm_hooks_cannot_substitute_for_a_passing_node_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            common = Path(__file__).resolve().parents[2] / "common-tools/bin/omb-common"
            config = RunnerConfig(state_dir=repo, db_path=repo / "r.db", omb_common_bin=str(common))
            script = "node --test tests/*.test.js"
            package = repo / "package.json"
            package.write_text(json.dumps({"scripts": {
                "pretest": "echo begin", "test": script, "posttest": "echo end"}}))
            profile = bootstrap.build_initial_profile(repo, preset="strict")
            rule = next(rule for rule in profile["invariant_rules"] if rule["name"] == "node-tests")
            self.assertEqual(rule["commands"], ["npm test"])
            passed = ("# tests 1\n# suites 0\n# pass 1\n# fail 0\n# cancelled 0\n"
                      "# skipped 0\n# todo 0\n# duration_ms 3.4\n")
            skipped = passed.replace("pass 1", "pass 0").replace("skipped 0", "skipped 1")
            for report, ok in ((skipped, False), ("", False), (passed + passed, False), (passed, True)):
                with self.subTest(output=report):
                    raw = (f"> example@1 pretest\n> echo begin\n\n{passed}\n"
                           f"> example@1 test\n> {script}\n\n{report}\n"
                           f"> example@1 posttest\n> echo end\n\n{passed}")

                    def run(cmd, *, log_path, **kwargs):
                        self.assertEqual(cmd, "npm test")
                        log_path.write_text(raw)
                        return 0, False

                    rows, _, failures = repo_profile.run_invariant_rules(
                        rules=[rule], config=config, repo_root=str(repo), command_prefix="",
                        log_path_fn=lambda _: repo / "npm.log", run_command_fn=run)
                    self.assertEqual(not failures, ok)
                    self.assertEqual((repo / "npm.log").read_text(), raw)
                    if ok:
                        self.assertEqual(rows[0]["test_log"]["result"]["counts"]["pass"], 1)
                    else:
                        self.assertEqual(failures[0]["reason"], "node-test_log_unverified")

    def _run_cli(self, argv: list[str]) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_main(argv)
        return code, json.loads(buf.getvalue())

    def test_detect_repo_defaults_python_variants(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            # pyproject.toml mentioning pytest
            py_pytest = root / "py-pytest"
            py_pytest.mkdir()
            (py_pytest / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
            d1 = bootstrap.detect_repo_defaults(py_pytest)
            self.assertEqual(d1["stacks"], ["python"])
            self.assertEqual(d1["test_commands"], ["pytest"])

            # pytest.ini
            py_ini = root / "py-ini"
            py_ini.mkdir()
            (py_ini / "setup.py").write_text("from setuptools import setup\n", encoding="utf-8")
            (py_ini / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
            d2 = bootstrap.detect_repo_defaults(py_ini)
            self.assertEqual(d2["test_commands"], ["pytest"])

            # unittest with test/
            py_test = root / "py-test"
            (py_test / "test").mkdir(parents=True)
            d3 = bootstrap.detect_repo_defaults(py_test)
            self.assertEqual(d3["test_commands"], ["python3 -B -m unittest discover -s test"])

            # unittest with tests/ only
            py_tests = root / "py-tests"
            (py_tests / "tests").mkdir(parents=True)
            d4 = bootstrap.detect_repo_defaults(py_tests)
            self.assertEqual(d4["test_commands"], ["python3 -B -m unittest discover -s tests"])

    def test_detect_repo_defaults_node_rust_swift_go(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            # Node vitest
            n_vitest = root / "node-vitest"
            n_vitest.mkdir()
            (n_vitest / "package.json").write_text(
                json.dumps({"scripts": {"test": "vitest"}, "devDependencies": {"vitest": "^1.0.0"}}),
                encoding="utf-8",
            )
            self.assertEqual(bootstrap.detect_repo_defaults(n_vitest)["test_commands"], ["npx vitest run"])

            # Node --test
            n_builtin = root / "node-builtin"
            n_builtin.mkdir()
            (n_builtin / "package.json").write_text(
                json.dumps({"scripts": {"test": "node --test"}}),
                encoding="utf-8",
            )
            self.assertEqual(bootstrap.detect_repo_defaults(n_builtin)["test_commands"], ["node --test"])

            # Node fallback
            n_fallback = root / "node-fallback"
            n_fallback.mkdir()
            (n_fallback / "package.json").write_text(
                json.dumps({"scripts": {"test": "jest"}}),
                encoding="utf-8",
            )
            self.assertEqual(bootstrap.detect_repo_defaults(n_fallback)["test_commands"], ["npm test"])

            # Rust
            rust_repo = root / "rust"
            rust_repo.mkdir()
            (rust_repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
            self.assertEqual(bootstrap.detect_repo_defaults(rust_repo)["test_commands"], ["cargo test"])

            # Swift
            swift_repo = root / "swift"
            swift_repo.mkdir()
            (swift_repo / "Package.swift").write_text("// swift-tools-version: 5.9\n", encoding="utf-8")
            self.assertEqual(bootstrap.detect_repo_defaults(swift_repo)["test_commands"], ["swift test"])

            # Go
            go_repo = root / "go"
            go_repo.mkdir()
            (go_repo / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
            self.assertEqual(bootstrap.detect_repo_defaults(go_repo)["test_commands"], ["go test ./..."])

    def test_detect_docs_openspec_origin_head_and_ignores_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo, with_origin_main=True)
            (repo / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
            (repo / "docs").mkdir()
            (repo / "docs" / "ARCHITECTURE.md").write_text("# arch\n", encoding="utf-8")
            (repo / "openspec").mkdir()
            (repo / "openspec" / "config.yaml").write_text("schema: 1\n", encoding="utf-8")

            outside = root / "secret.md"
            outside.write_text("secret\n", encoding="utf-8")
            (repo / "CLAUDE.md").symlink_to(outside)

            defaults = bootstrap.detect_repo_defaults(repo)
            self.assertEqual(defaults["branch_base_ref"], "origin/main")
            self.assertEqual(
                defaults["review_context_files"],
                ["AGENTS.md", "docs/ARCHITECTURE.md", "openspec/config.yaml"],
            )
            self.assertTrue(defaults["has_openspec"])
            self.assertEqual(defaults["protected_spec_paths"], [".omb/**", "openspec/specs/**"])

    def test_init_repo_minimal_and_strict_loadable_by_repo_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")

            repo_min = root / "repo-min"
            _init_git_repo(repo_min, with_origin_main=True)
            (repo_min / "pyproject.toml").write_text("[tool.pytest]\n", encoding="utf-8")

            res_min = bootstrap.init_repo(config, repo_root=str(repo_min), preset="minimal")
            self.assertEqual(res_min["status"], "ok")
            self.assertEqual(res_min["hook"]["status"], "ok")
            self.assertIn("doctor", res_min)
            self.assertTrue((repo_min / ".omb-runner.json").is_file())
            self.assertEqual(
                json.loads((repo_min / ".omb" / "open-findings.json").read_text(encoding="utf-8")),
                {"findings": []},
            )

            loaded_min = repo_profile.load_repo_profile(config, repo_min)
            self.assertIsNotNone(loaded_min)
            self.assertTrue(loaded_min["require_clean_commit"])
            self.assertEqual(loaded_min["branch_base_ref"], "origin/main")
            self.assertEqual(loaded_min["missing_ledger"], "warn")
            self.assertNotIn("require_branch_review_on_push", loaded_min)
            for rule in loaded_min["invariant_rules"]:
                self.assertEqual(rule["enforcement"], "warn")

            # Strict preset
            repo_strict = root / "repo-strict"
            _init_git_repo(repo_strict, with_origin_main=True)
            (repo_strict / "go.mod").write_text("module demo\n", encoding="utf-8")

            res_strict = bootstrap.init_repo(config, repo_root=str(repo_strict), preset="strict")
            self.assertEqual(res_strict["status"], "ok")
            loaded_strict = repo_profile.load_repo_profile(config, repo_strict)
            self.assertIsNotNone(loaded_strict)
            self.assertTrue(loaded_strict["require_branch_review_on_push"])
            self.assertEqual(loaded_strict["missing_ledger"], "block")
            rule_names = [r["name"] for r in loaded_strict["invariant_rules"]]
            self.assertIn("go-tests", rule_names)
            self.assertIn("open-findings", rule_names)
            self.assertIn("test-deletions", rule_names)
            for rule in loaded_strict["invariant_rules"]:
                self.assertEqual(rule["enforcement"], "block")

    def test_init_repo_external_dry_run_with_checks_no_hook_and_force(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")

            repo = root / "my-project"
            _init_git_repo(repo)

            # Dry run writes nothing
            dry = bootstrap.init_repo(
                config,
                repo_root=str(repo),
                with_checks=True,
                dry_run=True,
            )
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["written"], [])
            self.assertEqual(len(dry["planned"]), 3)
            self.assertEqual(dry["hook"]["status"], "dry_run")
            self.assertFalse((repo / ".omb-runner.json").exists())
            self.assertFalse((repo / ".git" / "hooks" / "pre-push").exists())

            # External profile
            ext = bootstrap.init_repo(
                config,
                repo_root=str(repo),
                external=True,
                install_hook=False,
            )
            expected_ext = state_dir / "repo-profiles" / "my-project.json"
            self.assertEqual(Path(ext["profile_path"]), expected_ext)
            self.assertTrue(expected_ext.is_file())
            self.assertFalse((repo / ".omb-runner.json").exists())
            self.assertFalse((repo / ".omb").exists())
            self.assertEqual(ext["hook"]["status"], "skipped")
            self.assertIsNotNone(repo_profile.load_repo_profile(config, repo))

            # In-repo with checks and no-hook
            res1 = bootstrap.init_repo(
                config,
                repo_root=str(repo),
                with_checks=True,
                install_hook=False,
            )
            check_script = repo / ".omb" / "checks" / "check-example.py"
            self.assertTrue(check_script.is_file())
            self.assertTrue(bool(check_script.stat().st_mode & stat.S_IXUSR))
            proc = subprocess.run([config.python_bin, "-B", str(check_script)], check=False)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(len(res1["written"]), 3)

            # Second run without --force skips existing files
            (repo / ".omb-runner.json").write_text('{"require_clean_commit": false}\n', encoding="utf-8")
            res2 = bootstrap.init_repo(
                config,
                repo_root=str(repo),
                with_checks=True,
                install_hook=False,
                force=False,
            )
            self.assertEqual(res2["written"], [])
            self.assertEqual(len(res2["skipped_existing"]), 3)
            self.assertFalse(json.loads((repo / ".omb-runner.json").read_text(encoding="utf-8"))["require_clean_commit"])

            # Existing unmanaged hook does not crash init without --force
            hook_path = repo / ".git" / "hooks" / "pre-push"
            hook_path.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
            hook_path.chmod(0o755)
            res3 = bootstrap.init_repo(config, repo_root=str(repo), install_hook=True, force=False)
            self.assertEqual(res3["status"], "ok")
            self.assertEqual(res3["hook"]["status"], "skipped")
            self.assertIn("existing_pre_push_hook_refused_without_force", res3["hook"]["error"])

            # With --force overwrites profile and hook
            res4 = bootstrap.init_repo(config, repo_root=str(repo), install_hook=True, force=True)
            self.assertEqual(res4["hook"]["status"], "ok")
            self.assertTrue(json.loads((repo / ".omb-runner.json").read_text(encoding="utf-8"))["require_clean_commit"])

    def test_init_repo_refuses_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.sqlite3")

            real_repo = root / "real-repo"
            _init_git_repo(real_repo)
            link_repo = root / "link-repo"
            link_repo.symlink_to(real_repo)

            with self.assertRaisesRegex(ValueError, "refusing symlink"):
                bootstrap.init_repo(config, repo_root=str(link_repo))

            outside = root / "outside.json"
            outside.write_text("{}\n", encoding="utf-8")
            (real_repo / ".omb-runner.json").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "refusing symlink"):
                bootstrap.init_repo(config, repo_root=str(real_repo), force=True)

    def test_diagnose_environment_ready_and_unready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "bin"
            py_bin = _write_exec(bin_dir / "python3")
            codex_bin = _write_exec(bin_dir / "codex")
            tp_bin = _write_exec(bin_dir / "task-planner")
            common_bin = _write_exec(bin_dir / "omb-common")
            ad_bin = _write_exec(bin_dir / "agent-desktop")
            cua_bin = _write_exec(bin_dir / "cua-driver")

            catalog = root / "catalog.local.json"
            catalog.write_text(json.dumps({"profiles": [{
                "id": "codex-a", "executor": "codex", "model": "test", "effort": "high",
                "environment": "local", "quota_group": "primary", "tools": ["shell"],
                "availability": "unknown", "capability_tier": 3, "usage_rank": 1,
                "latency_rank": 1, "priority": 1,
            }]}))
            readiness = root / "readiness.local.json"
            state = {"schema_version": 1, "updated_at": 1, "quota_groups": {}, "profiles": {
                "codex-a": {"availability": "available", "verified_by": "operator", "verified_at": 1},
                "codex-b": {"availability": "unavailable"},
            }}
            readiness.write_text(json.dumps(state))
            readiness.chmod(0o600)

            cfg_ok = RunnerConfig(
                state_dir=root / "state",
                db_path=root / "state" / "runner.sqlite3",
                python_bin=py_bin,
                codex_bin=codex_bin,
                agy_bin=str(bin_dir / "missing-agy"),
                opencode_bin=str(bin_dir / "missing-oc"),
                cursor_bin=str(bin_dir / "missing-cursor"),
                task_planner_bin=tp_bin,
                omb_common_bin=common_bin,
                agent_desktop_bin=ad_bin,
                cua_driver_bin=cua_bin,
                default_catalog=catalog,
                default_readiness=readiness,
            )
            diag_ok = bootstrap.diagnose_environment(cfg_ok)
            self.assertTrue(diag_ok["ready"])
            self.assertEqual(diag_ok["readiness"]["available_profiles"], 1)
            self.assertEqual(diag_ok["readiness"]["available_profile_ids"], ["codex-a"])
            self.assertEqual(diag_ok["hints"], [])

            legacy = json.loads(catalog.read_text())
            for key in ("capability_tier", "usage_rank", "latency_rank", "priority"):
                del legacy["profiles"][0][key]
            catalog.write_text(json.dumps(legacy))
            self.assertTrue(bootstrap.diagnose_environment(cfg_ok)["ready"])
            state["quota_groups"]["primary"] = {"blocked_until": 9999999999}
            readiness.write_text(json.dumps(state))
            self.assertFalse(bootstrap.diagnose_environment(cfg_ok)["ready"])
            state["quota_groups"].clear()
            del state["profiles"]["codex-a"]["verified_by"]
            readiness.write_text(json.dumps(state))
            self.assertFalse(bootstrap.diagnose_environment(cfg_ok)["ready"])

            # Missing catalog + 0 available profiles + missing agent CLIs
            readiness_empty = root / "readiness-empty.json"
            readiness_empty.write_text(
                json.dumps({"profiles": {"codex-a": {"availability": "unavailable"}}}),
                encoding="utf-8",
            )
            cfg_bad = RunnerConfig(
                state_dir=root / "state",
                db_path=root / "state" / "runner.sqlite3",
                python_bin=str(bin_dir / "missing-py"),
                codex_bin=str(bin_dir / "missing-codex"),
                agy_bin=str(bin_dir / "missing-agy"),
                opencode_bin=str(bin_dir / "missing-oc"),
                cursor_bin=str(bin_dir / "missing-cursor"),
                task_planner_bin=str(bin_dir / "missing-tp"),
                omb_common_bin=str(bin_dir / "missing-common"),
                default_catalog=root / "missing-catalog.json",
                default_readiness=readiness_empty,
            )
            diag_bad = bootstrap.diagnose_environment(cfg_bad)
            self.assertFalse(diag_bad["ready"])
            self.assertEqual(diag_bad["readiness"]["available_profiles"], 0)
            self.assertGreaterEqual(len(diag_bad["hints"]), 4)

    def test_wheel_includes_builtin_checks_and_uses_its_own_install_record(self):
        # The normal wheel must ship the same scripts as the editable checkout.
        # Both workflows and task-evidence import reader_paths next to the script.
        import tomllib
        from importlib.metadata import Distribution
        from unittest.mock import patch

        source = Path(__file__).resolve().parents[1]
        config = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
        data = config["tool"]["setuptools"]["data-files"]["share/omb-runner/checks"]
        self.assertEqual(set(data), {"scripts/" + name for name in bootstrap.BUILTIN_CHECKS.values()}
                         | {"scripts/reader_paths.py"})
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            site = prefix / "lib" / "site-packages"
            metadata = site / "omb_runner-0.6.0.dist-info"
            metadata.mkdir(parents=True)
            recorded = "../../share/omb-runner/checks/check-findings.py"
            (metadata / "RECORD").write_text(recorded + ",,\n", encoding="utf-8")
            checks = prefix / "share/omb-runner/checks"
            checks.mkdir(parents=True)
            (checks / "check-findings.py").write_text("raise SystemExit(17)\n")
            wheel = RunnerConfig(runner_root=site.parent)
            with patch("importlib.metadata.distribution", return_value=Distribution.at(metadata)):
                # Installation metadata from another copy cannot supply a check.
                with self.assertRaises(FileNotFoundError):
                    bootstrap.run_builtin_check(wheel, "findings")
                with patch.object(bootstrap, "__file__", str(site / "omb_runner/bootstrap.py")):
                    # An unrelated scripts directory above a --target install
                    # must not shadow the copy that shipped in this wheel.
                    (site.parent / "scripts").mkdir()
                    (site.parent / "scripts/check-findings.py").write_text("raise SystemExit(42)\n")
                    self.assertEqual(bootstrap.run_builtin_check(wheel, "findings"), 17)
                    (site / "share/omb-runner").mkdir(parents=True)
                    checks.rename(site / "share/omb-runner/checks")
                    self.assertEqual(bootstrap.run_builtin_check(wheel, "findings"), 17)
                    with self.assertRaises(FileNotFoundError):
                        bootstrap.run_builtin_check(wheel, "workflows")

    def test_cli_init_doctor_and_check_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            repo = root / "cli-repo"
            _init_git_repo(repo)
            (repo / "Cargo.toml").write_text('[package]\nname = "cli-repo"\n', encoding="utf-8")

            # CLI init
            code, payload = self._run_cli([
                "--state-dir", str(state_dir),
                "init",
                "--repo", str(repo),
                "--preset", "minimal",
                "--no-hook",
            ])
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "ok")
            self.assertTrue((repo / ".omb-runner.json").is_file())
            self.assertTrue((repo / ".omb" / "open-findings.json").is_file())

            # CLI doctor
            doc_code, doc_payload = self._run_cli(["--state-dir", str(state_dir), "doctor"])
            self.assertEqual(doc_code, 0)
            self.assertEqual(doc_payload["status"], "ok")
            self.assertIn("tools", doc_payload)
            self.assertIn("readiness", doc_payload)

            # CLI check findings --help via bin/omb-runner subprocess
            runner_bin = Path(__file__).resolve().parents[1] / "bin" / "omb-runner"
            help_proc = subprocess.run(
                [str(runner_bin), "check", "findings", "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(help_proc.returncode, 0)
            self.assertIn("--ledger", help_proc.stdout)
            self.assertIn("--base", help_proc.stdout)

            # CLI check findings --ledger <empty ledger> inside temp git repo
            ledger_path = repo / ".omb" / "open-findings.json"
            check_proc = subprocess.run(
                [str(runner_bin), "check", "findings", "--ledger", str(ledger_path)],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(check_proc.returncode, 0, msg=check_proc.stderr)

            # Unknown check name returns exit code 2
            bad_code, bad_payload = self._run_cli(["check", "nonexistent-check"])
            self.assertEqual(bad_code, 2)
            self.assertEqual(bad_payload["status"], "error")
            self.assertIn("unknown built-in check", bad_payload["error"])


if __name__ == "__main__":
    unittest.main()
