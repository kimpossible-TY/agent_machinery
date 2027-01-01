import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import cli_runner
from omb_runner.adapters import CliRequest
from omb_runner.adapters.opencode import OpencodeAdapter
from omb_runner.config import RunnerConfig

WATCHDOG_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "memory-watchdog.py"


def _load_watchdog_module():
    spec = importlib.util.spec_from_file_location("memory_watchdog", WATCHDOG_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["memory_watchdog"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_exec(path: Path, body: str) -> str:
    path.write_text("#!/usr/bin/env python3\n" + body.lstrip(), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class OpencodePluginIsolationTests(IsolatedRunnerTestCase):
    def test_opencode_strips_plugins_for_opengateway_and_preserves_provider_and_agents(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xdg = root / "xdg"
            (xdg / "opencode").mkdir(parents=True)
            (xdg / "opencode" / "opencode.json").write_text(
                json.dumps({
                    "agents": {"explore": {"steps": 15}},
                    "provider": {"opengateway": {"options": {"baseURL": "https://apis.opengateway.ai/v1"}}},
                    "mcp": {"aws-mcp": {"type": "local", "command": ["uvx"]}},
                    "plugins": [
                        "opencode-mem",
                        "opencode-dcp",
                        "opencode-goal-plugin",
                        "opencode-antigravity-auth@2.1.2",
                        "opencode-latex",
                    ],
                }),
                encoding="utf-8",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", opencode_bin="/fake/opencode")
            adapter = OpencodeAdapter()
            req = CliRequest(
                run_id="r-og-iso",
                step_name="exec",
                repo_root=str(root),
                executor="opencode",
                model="opengateway/deepseek/deepseek-v4.1-flash-ultrafast",
                effort="default",
                prompt="hi",
            )
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}, clear=False):
                os.environ.pop("OPENCODE_CONFIG", None)
                os.environ.pop("OPENCODE_CONFIG_CONTENT", None)
                os.environ.pop("OMB_OPENCODE_KEEP_MCP", None)
                os.environ.pop("OMB_OPENCODE_KEEP_PLUGINS", None)
                cmd = adapter.build_command(req, cfg, str(root / "last.json"))
                env_map = dict(cmd.env_overrides)
                self.assertEqual(env_map["OPENCODE_CONFIG_DIR"], str(root / "state" / "opencode-isolated"))
                self.assertTrue(Path(env_map["OPENCODE_CONFIG_DIR"]).is_dir())
                cfg_override = json.loads(env_map["OPENCODE_CONFIG_CONTENT"])
                self.assertNotIn("plugins", cfg_override)
                self.assertEqual(cfg_override["agents"], {"explore": {"steps": 15}})
                self.assertIn("opengateway", cfg_override["provider"])
                self.assertFalse(cfg_override["mcp"]["aws-mcp"]["enabled"])

                # Google model keeps antigravity-auth plugin while dropping noisy plugins.
                req_google = CliRequest(
                    run_id="r-google-iso",
                    step_name="exec",
                    repo_root=str(root),
                    executor="opencode",
                    model="google/antigravity-gemini-4-hydrogen-high",
                    effort="model-defined",
                    prompt="hi",
                )
                cmd_g = adapter.build_command(req_google, cfg, str(root / "last.json"))
                cfg_g = json.loads(dict(cmd_g.env_overrides)["OPENCODE_CONFIG_CONTENT"])
                self.assertEqual(cfg_g["plugins"], ["opencode-antigravity-auth@2.1.2"])

                # Opt-out preserves user config directory without plugin stripping.
                os.environ["OMB_OPENCODE_KEEP_PLUGINS"] = "1"
                cmd_keep = adapter.build_command(req, cfg, str(root / "last.json"))
                env_keep = dict(cmd_keep.env_overrides)
                self.assertNotIn("OPENCODE_CONFIG_DIR", env_keep)


class MemoryGuardTests(IsolatedRunnerTestCase):
    def test_config_defaults_include_opengateway_serialization_and_memory_guards(self):
        cfg = RunnerConfig()
        self.assertIn("aws-bedrock", cfg.serialized_quota_groups)
        self.assertIn("opengateway", cfg.serialized_quota_groups)
        self.assertEqual(cfg.max_subprocess_rss_mb, 2560)
        self.assertTrue(cfg.block_on_critical_memory_pressure)

        with patch.dict(
            os.environ,
            {"OMB_MAX_SUBPROCESS_RSS_MB": "1024", "OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE": "0"},
            clear=False,
        ):
            env_cfg = RunnerConfig.from_env()
            self.assertEqual(env_cfg.max_subprocess_rss_mb, 1024)
            self.assertFalse(env_cfg.block_on_critical_memory_pressure)

    def test_critical_host_memory_pressure_defers_spawn(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            marker = root / "spawned.txt"
            mock_bin = _write_exec(
                root / "mock-opencode",
                f"""
from pathlib import Path
Path({str(marker)!r}).write_text("should-not-run")
""",
            )
            cfg = RunnerConfig(
                state_dir=root / "state",
                db_path=root / "state" / "r.sqlite3",
                opencode_bin=mock_bin,
                block_on_critical_memory_pressure=True,
            )
            req = CliRequest(
                run_id="r-mem-crit",
                step_name="exec",
                repo_root=str(root),
                executor="opencode",
                model="opengateway/deepseek/deepseek-v4.1-flash-ultrafast",
                effort="default",
                prompt="hi",
            )
            with patch.object(cli_runner, "_host_memory_pressure_level", return_value=4):
                res = cli_runner.run_cli(req, cfg)
            self.assertEqual(res.status, "transient_error")
            self.assertEqual(res.error_detail, "host_memory_pressure_critical")
            self.assertEqual(res.retry_after_sec, 60)
            self.assertFalse(marker.exists())

    def test_sustained_rss_breach_terminates_process_group(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_bin = _write_exec(
                root / "mock-slow",
                """
import time
time.sleep(30)
""",
            )
            cfg = RunnerConfig(
                state_dir=root / "state",
                db_path=root / "state" / "r.sqlite3",
                opencode_bin=mock_bin,
                max_subprocess_rss_mb=512,
                block_on_critical_memory_pressure=False,
            )
            req = CliRequest(
                run_id="r-rss-kill",
                step_name="exec",
                repo_root=str(root),
                executor="opencode",
                model="opengateway/deepseek/deepseek-v4.1-flash-ultrafast",
                effort="default",
                prompt="hi",
                timeout_sec=15,
            )
            with (
                patch.object(cli_runner, "RSS_POLL_INTERVAL_SEC", 0.05),
                patch.object(cli_runner, "_process_group_rss_mb", return_value=700.0),
            ):
                res = cli_runner.run_cli(req, cfg)
            self.assertEqual(res.status, "timed_out")
            self.assertEqual(res.error_detail, "cli_rss_limit_exceeded:700MB>512MB")


class MemoryWatchdogTests(IsolatedRunnerTestCase):
    def test_only_a_service_subcommand_can_trigger_opencode_recycling(self):
        wd = _load_watchdog_module()
        for args, expected in [
            ("run --standalone -- Please explain how to serve data with --service", False),
            ("run --standalone --format json -- serve --service", False),
            ("serve --service-name example", False),
            ("serve -- --service", False),
            ("serve --port 4000 --service", True),
            ("serve --service", True),
        ]:
            with self.subTest(args=args):
                rows = wd.parse_ps_output(f"42 1 2097152 /usr/bin/opencode {args}")
                self.assertEqual(bool(wd.run_once(dry_run=True, processes=rows)), expected)

    def test_watchdog_classifies_leaking_daemons_and_spares_standalone_workers(self):
        wd = _load_watchdog_module()
        raw = "\n".join([
            "  956     1 2097152 /Applications/Lagrangian.app/Contents/MacOS/flow-engine preview /workspace/main.typ",
            "  957     1  400000 /Applications/Lagrangian.app/Contents/MacOS/flow-engine preview /workspace/small.typ",
            " 2757     1 1048576 /opt/homebrew/bin/macmon",
            " 2758     1   20480 /opt/homebrew/bin/macmon pipe -s 1",
            "11326     1 2097152 /opt/homebrew/Cellar/opencode-v2/2.4.5/bin/opencode serve --service",
            "45156 12345 3145728 /opt/homebrew/Cellar/opencode-v2/2.4.5/bin/opencode run --standalone --format json",
        ])
        procs = wd.parse_ps_output(raw)
        events = wd.run_once(dry_run=True, processes=procs)
        by_pid = {e["pid"]: e for e in events}
        self.assertEqual(set(by_pid.keys()), {956, 2757, 11326})
        self.assertEqual(by_pid[956]["action"], "recycle_flow_engine")
        self.assertEqual(by_pid[2757]["action"], "kill_macmon")
        self.assertEqual(by_pid[11326]["action"], "recycle_opencode_service")
        # Active standalone opencode worker (PID 45156) is NOT touched by the daemon watchdog.
        self.assertNotIn(45156, by_pid)


if __name__ == "__main__":
    unittest.main()
