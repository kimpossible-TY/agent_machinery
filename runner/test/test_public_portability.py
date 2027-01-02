"""Portability and open-source hygiene tests for omb-runner."""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest import mock

import omb_runner
from omb_runner.config import RUNNER_ROOT, RunnerConfig, _resolve_bin
from omb_runner.integrations import _resolve_shell_command, run_verification_command


class PublicPortabilityTests(IsolatedRunnerTestCase):
    def test_no_personal_handle_in_runner_tree(self) -> None:
        targets = [
            RUNNER_ROOT / "src",
            RUNNER_ROOT / "bin",
            RUNNER_ROOT / "launchd",
            RUNNER_ROOT / "scripts",
            RUNNER_ROOT / "pyproject.toml",
            RUNNER_ROOT / "LICENSE",
        ]
        offenders: list[str] = []
        for target in targets:
            paths = [target] if target.is_file() else sorted(target.rglob("*"))
            for path in paths:
                if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                    continue
                if "taeyoung" in path.name.lower():
                    offenders.append(f"filename:{path}")
                text = path.read_text(encoding="utf-8", errors="ignore")
                if "taeyoung" in text.lower():
                    offenders.append(f"content:{path}")
        self.assertEqual(offenders, [], f"Personal identifier found: {offenders}")

    def test_idle_autostop_requires_an_explicit_runner_user(self) -> None:
        script = RUNNER_ROOT / "scripts" / "vm-idle-autostop.py"
        result = subprocess.run(
            [sys.executable, "-B", str(script), "--dry-run"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("required: --user", result.stderr)

    def test_config_source_has_no_personal_or_users_literals(self) -> None:
        config_src = (RUNNER_ROOT / "src" / "omb_runner" / "config.py").read_text(encoding="utf-8")
        self.assertNotIn("taeyoung", config_src.lower())
        self.assertNotIn("/Users/", config_src)

    def test_resolve_bin_precedence_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "mytool"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            with mock.patch("omb_runner.config.shutil.which", return_value="/custom/bin/mytool"):
                self.assertEqual(_resolve_bin("mytool", (fake_bin,)), "/custom/bin/mytool")

            with mock.patch("omb_runner.config.shutil.which", return_value=None):
                self.assertEqual(_resolve_bin("mytool", (fake_bin,)), str(fake_bin))
                self.assertEqual(_resolve_bin("mytool", (Path(tmp) / "missing",)), "mytool")

    def test_from_env_defaults_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "fakehome"
            fake_home.mkdir()
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("OMB_") and k != "AGENT_MACHINERY_ROOT"
            }
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch("omb_runner.config.Path.home", return_value=fake_home),
                mock.patch("omb_runner.config.shutil.which", return_value=None),
            ):
                cfg = RunnerConfig.from_env(state_dir=Path(tmp) / "state")
                self.assertEqual(cfg.python_bin, sys.executable)
                self.assertEqual(
                    cfg.egm_plugin_root,
                    fake_home / ".codex" / "plugins" / "cache" / "openai-curated-remote" / "egm" / "0.1.1",
                )
                # A temporary directory may itself be beneath /Users on macOS.
                self.assertNotIn("/Users/", str(cfg.egm_plugin_root.relative_to(fake_home)))
                self.assertNotIn("/Users/", cfg.agy_bin)
                self.assertNotIn("/Users/", cfg.cursor_bin)

            override_env = {
                **clean_env,
                "OMB_PYTHON_BIN": "/custom/python3",
                "OMB_CODEX_BIN": "/custom/codex",
                "OMB_AGY_BIN": "/custom/agy",
                "OMB_OPENCODE_BIN": "/custom/opencode",
                "OMB_CURSOR_BIN": "/custom/cursor",
                "OMB_JSCPD_BIN": "/custom/jscpd",
                "OMB_AGENT_DESKTOP_BIN": "/custom/agent-desktop",
                "OMB_EGM_PLUGIN_ROOT": "/custom/egm",
            }
            with (
                mock.patch.dict(os.environ, override_env, clear=True),
                mock.patch("omb_runner.config.Path.home", return_value=fake_home),
                mock.patch("omb_runner.config.shutil.which", return_value=None),
            ):
                cfg = RunnerConfig.from_env(state_dir=Path(tmp) / "state")
                self.assertEqual(cfg.python_bin, "/custom/python3")
                self.assertEqual(cfg.codex_bin, "/custom/codex")
                self.assertEqual(cfg.agy_bin, "/custom/agy")
                self.assertEqual(cfg.opencode_bin, "/custom/opencode")
                self.assertEqual(cfg.cursor_bin, "/custom/cursor")
                self.assertEqual(cfg.jscpd_bin, "/custom/jscpd")
                self.assertEqual(cfg.agent_desktop_bin, "/custom/agent-desktop")
                self.assertEqual(cfg.egm_plugin_root, Path("/custom/egm"))

    def test_resolve_shell_command_fallbacks(self) -> None:
        with (
            mock.patch("omb_runner.integrations.os.path.isfile", side_effect=lambda p: p == "/bin/zsh"),
            mock.patch("omb_runner.integrations.os.access", return_value=True),
        ):
            self.assertEqual(_resolve_shell_command("echo hi"), ["/bin/zsh", "-lc", "echo hi"])
            self.assertEqual(_resolve_shell_command("echo hi", login=False), ["/bin/zsh", "-c", "echo hi"])

        with (
            mock.patch("omb_runner.integrations.os.path.isfile", side_effect=lambda p: p == "/bin/bash"),
            mock.patch("omb_runner.integrations.os.access", return_value=True),
        ):
            self.assertEqual(_resolve_shell_command("echo hi"), ["/bin/bash", "-lc", "echo hi"])

        with (
            mock.patch("omb_runner.integrations.os.path.isfile", return_value=False),
            mock.patch("omb_runner.integrations.os.access", return_value=False),
        ):
            self.assertEqual(_resolve_shell_command("echo hi"), ["/bin/sh", "-c", "echo hi"])

    def test_isolated_command_waits_for_background_output(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "out"
            # Sandboxes can block zsh's automatic priority changes for background jobs.
            command = 'if [ -n "${ZSH_VERSION:-}" ]; then unsetopt BG_NICE; fi; (sleep 0.15 && echo final) &'
            for posix in (True, False):
                result = run_verification_command(command, repo_root=root,
                                                  log_path=log, timeout_sec=5, posix_shell=posix)
                self.assertEqual(result, (0, False))
                self.assertEqual(log.read_text().strip(), "final")

    def test_run_verification_command_executes_portably(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify.log"
            code, timed_out = run_verification_command(
                "echo portable-shell-ok",
                repo_root=tmp,
                log_path=log_path,
                timeout_sec=30,
            )
            self.assertEqual(code, 0)
            self.assertFalse(timed_out)
            self.assertIn("portable-shell-ok", log_path.read_text(encoding="utf-8"))

    def test_bin_entrypoint_shebang_and_bytecode_flag(self) -> None:
        bin_text = (RUNNER_ROOT / "bin" / "omb-runner").read_text(encoding="utf-8")
        self.assertTrue(bin_text.startswith("#!/usr/bin/env python3\n"))
        self.assertIn("sys.dont_write_bytecode = True", bin_text)

    def test_launchagent_template_and_scripts(self) -> None:
        self.assertTrue((RUNNER_ROOT / "launchd" / "com.omb.runner-resume.plist.template").is_file())
        self.assertFalse((RUNNER_ROOT / "launchd" / "com.taeyoung.omb-runner-resume.plist.template").exists())
        install_text = (RUNNER_ROOT / "scripts" / "install-launchagent.sh").read_text(encoding="utf-8")
        uninstall_text = (RUNNER_ROOT / "scripts" / "uninstall-launchagent.sh").read_text(encoding="utf-8")
        self.assertIn("OMB_LAUNCHAGENT_LABEL:-com.omb.runner-resume", install_text)
        self.assertIn("OMB_LAUNCHAGENT_LABEL:-com.omb.runner-resume", uninstall_text)

    def test_launchagent_renders_values_and_preserves_existing_plist_on_lint_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "R&D"
            logs = root / "logs <__LABEL__>"
            runner = root / "research & development" / "runner"
            label = "com.example.fixture"
            target = home / "Library/LaunchAgents" / (label + ".plist")
            target.parent.mkdir(parents=True)
            prior = plistlib.dumps({"Label": label, "ProgramArguments": ["old"]})
            (runner / "scripts").mkdir(parents=True)
            script = runner / "scripts/install-launchagent.sh"
            shutil.copyfile(RUNNER_ROOT / "scripts" / script.name, script)
            shutil.copytree(RUNNER_ROOT / "launchd", runner / "launchd")
            # The only available launchctl is a recorder in the fixture.
            commands = root / "bin"
            commands.mkdir()
            for name in ("id", "dirname", "mkdir"):
                (commands / name).symlink_to(shutil.which(name))
            controller = commands / "launchctl"
            controller.write_text('#!/bin/sh\necho "$1" >> "$HOME/calls"\n')
            controller.chmod(0o700)
            lint = commands / "plutil"
            lint.write_text('#!/bin/sh\n[ "$FAIL_LINT" = 0 ] || exit 1\n'
                            '"$OMB_PYTHON_BIN" -B -c "import plistlib, sys; plistlib.load(open(sys.argv[1], \'rb\'))" "$2"\n')
            lint.chmod(0o700)
            shell = ["/bin/zsh", "-f"] if Path("/bin/zsh").is_file() else ["/bin/bash"]
            env = dict(HOME=str(home), PATH=str(commands), OMB_PYTHON_BIN=sys.executable,
                       OMB_LAUNCHAGENT_LOG_DIR=str(logs), OMB_LAUNCHAGENT_LABEL=label)
            for fail in (True, False):
                with self.subTest(fail=fail):
                    target.write_bytes(prior)
                    run = subprocess.run([*shell, script], env=dict(env, FAIL_LINT=str(int(fail))),
                                         capture_output=True, text=True, timeout=15)
                    if fail:
                        self.assertNotEqual(run.returncode, 0)
                        self.assertEqual(target.read_bytes(), prior)
                        self.assertFalse((home / "calls").exists())
                    else:
                        self.assertEqual(run.returncode, 0, run.stderr)
                        payload = plistlib.loads(target.read_bytes())
                        self.assertEqual(payload["EnvironmentVariables"]["HOME"], str(home))
                        self.assertEqual(payload["ProgramArguments"][2], str(runner / "bin/omb-runner"))
                        self.assertEqual(payload["StandardOutPath"], str(logs / "omb-runner-resume.out.log"))
                        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                        self.assertEqual((home / "calls").read_text().splitlines(), ["bootout", "bootstrap"])
                    self.assertEqual(list(target.parent.iterdir()), [target])

    def test_gui_verifiers_importable_without_pythonpath(self) -> None:
        # Directly importing/running test_gui_verifiers.py without
        # PYTHONPATH=src must work: the suite inserts runner/src itself, and
        # IsolatedRunnerTestCase must not import omb_runner before that.
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [sys.executable, "-c", "import test_gui_verifiers; print('IMPORT_OK')"],
            cwd=RUNNER_ROOT / "test",
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("IMPORT_OK", proc.stdout)

    def test_pyproject_metadata(self) -> None:
        pyproject_path = RUNNER_ROOT / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file())
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["name"], "omb-runner")
        self.assertEqual(data["project"]["version"], omb_runner.__version__)
        self.assertEqual(data["project"]["dependencies"], [])
        self.assertEqual(data["project"]["scripts"]["omb-runner"], "omb_runner.cli:main")


if __name__ == "__main__":
    unittest.main()
