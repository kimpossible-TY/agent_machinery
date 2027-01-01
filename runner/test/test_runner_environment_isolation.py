"""Regression tests for the shared Runner test environment boundary."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from runner_test_case import IsolatedRunnerTestCase, _isolated_host_tuning

from omb_runner.config import RunnerConfig


_REPO_ROOT = Path(__file__).resolve().parents[2]
_TEST_DIR = Path(__file__).resolve().parent
_SRC_DIR = _REPO_ROOT / "runner" / "src"

_SELECTOR_ENV_KEYS = (
    "OMB_DEFAULT_CATALOG",
    "OMB_MODEL_SELECTOR_ROOT",
    "OMB_DEFAULT_READINESS",
    "OMB_DEFAULT_SELECTOR_STATE",
)
_ROUTING_ENV_KEYS = (
    "OMB_RUNNER_DB",
    "OMB_RUNNER_STATE_DIR",
    "OMB_EXEC_TARGET",
)


def _child_environment(keys: tuple[str, ...]) -> dict[str, str | None]:
    script = (
        "import json, os\n"
        f"keys = {list(keys)!r}\n"
        "print(json.dumps({key: os.environ.get(key) for key in keys}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(completed.stdout)


class RunnerEnvironmentIsolationTests(IsolatedRunnerTestCase):
    def test_manual_delivery_fixture_hides_selector_paths_until_cleanup(self):
        import test_deliver_loop

        explicit = {key: "/outside/" + key for key in _SELECTOR_ENV_KEYS}
        with mock.patch.dict(os.environ, explicit):
            fixture = test_deliver_loop.DeliverLoopTests()
            try:
                fixture.setUp()
                self.assertEqual(_child_environment(_SELECTOR_ENV_KEYS), dict.fromkeys(explicit))
            finally:
                fixture.doCleanups()
            self.assertEqual(_child_environment(_SELECTOR_ENV_KEYS), explicit)

    def test_planner_fixture_is_only_used_when_no_planner_is_configured_or_installed(self):
        key = "OMB_TASK_PLANNER_BIN"
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop(key, None)
            with mock.patch("omb_runner.config._resolve_task_planner", return_value="/nonexistent/planner"):
                with _isolated_host_tuning():
                    self.assertEqual(Path(RunnerConfig.from_env().task_planner_bin), _TEST_DIR / "fixtures/task-planner")
                self.assertNotIn(key, os.environ)
                os.environ[key] = "/explicit/path"
                with _isolated_host_tuning():
                    self.assertEqual(RunnerConfig.from_env().task_planner_bin, "/explicit/path")
            os.environ.pop(key)
            with mock.patch("omb_runner.config._resolve_task_planner", return_value=sys.executable):
                with _isolated_host_tuning():
                    self.assertEqual(RunnerConfig.from_env().task_planner_bin, sys.executable)

    def test_external_selector_paths_are_hidden_from_config_and_restored_on_error(self):
        external = {
            "OMB_DEFAULT_CATALOG": "/tmp/outside-test/catalog.json",
            "OMB_MODEL_SELECTOR_ROOT": "/tmp/outside-test/model-selector",
            "OMB_DEFAULT_READINESS": "/tmp/outside-test/readiness.json",
            "OMB_DEFAULT_SELECTOR_STATE": "/tmp/outside-test/production.sqlite3",
            "OMB_RUNNER_DB": "/tmp/outside-test/runner.sqlite3",
            "OMB_RUNNER_STATE_DIR": "/tmp/outside-test/state",
            "OMB_EXEC_TARGET": "vm",
            "AGENT_MACHINERY_ROOT": "/tmp/outside-test/hub",
            "OMB_UNRELATED_TEST_SENTINEL": "keep",
        }
        with patch_dict(external):
            with self.assertRaisesRegex(RuntimeError, "outer failure"):
                with _isolated_host_tuning():
                    for key in (*_SELECTOR_ENV_KEYS, *_ROUTING_ENV_KEYS):
                        self.assertNotIn(key, os.environ)
                    self.assertEqual(os.environ["OMB_UNRELATED_TEST_SENTINEL"], "keep")
                    self.assertEqual(
                        Path(os.environ["AGENT_MACHINERY_ROOT"]).resolve(),
                        _REPO_ROOT.resolve(),
                    )
                    with tempfile.TemporaryDirectory() as directory:
                        state = Path(directory) / "state"
                        cfg = RunnerConfig.from_env(state_dir=state)
                        self.assertEqual(cfg.model_selector_root, _REPO_ROOT / "model-selector")
                        self.assertEqual(
                            cfg.default_catalog,
                            _REPO_ROOT / "model-selector" / "config" / "catalog.local.json",
                        )
                        self.assertEqual(
                            cfg.default_readiness,
                            _REPO_ROOT / "model-selector" / ".state" / "readiness.local.json",
                        )
                        self.assertEqual(
                            cfg.default_selector_state,
                            _REPO_ROOT / "model-selector" / ".state" / "production.sqlite3",
                        )

                        explicit = {
                            "OMB_DEFAULT_CATALOG": str(Path(directory) / "explicit-catalog.json"),
                            "OMB_MODEL_SELECTOR_ROOT": str(Path(directory) / "explicit-selector"),
                            "OMB_DEFAULT_READINESS": str(Path(directory) / "explicit-readiness.json"),
                            "OMB_DEFAULT_SELECTOR_STATE": str(Path(directory) / "explicit-selector.sqlite3"),
                        }
                        os.environ.update(explicit)
                        explicit_cfg = RunnerConfig.from_env(state_dir=state)
                        self.assertEqual(explicit_cfg.default_catalog, Path(explicit["OMB_DEFAULT_CATALOG"]))
                        self.assertEqual(
                            explicit_cfg.model_selector_root,
                            Path(explicit["OMB_MODEL_SELECTOR_ROOT"]),
                        )
                        self.assertEqual(
                            explicit_cfg.default_readiness,
                            Path(explicit["OMB_DEFAULT_READINESS"]),
                        )
                        self.assertEqual(
                            explicit_cfg.default_selector_state,
                            Path(explicit["OMB_DEFAULT_SELECTOR_STATE"]),
                        )

                        # A nested isolation boundary hides values set by the
                        # current test body and restores them after failure.
                        with self.assertRaisesRegex(RuntimeError, "nested failure"):
                            with _isolated_host_tuning():
                                for key in _SELECTOR_ENV_KEYS:
                                    self.assertNotIn(key, os.environ)
                                os.environ["OMB_DEFAULT_READINESS"] = str(
                                    Path(directory) / "nested-readiness.json"
                                )
                                raise RuntimeError("nested failure")
                        for key, value in explicit.items():
                            self.assertEqual(os.environ.get(key), value)
                    raise RuntimeError("outer failure")
            for key, value in external.items():
                self.assertEqual(os.environ.get(key), value)

    def test_isolated_environment_is_inherited_by_subprocesses(self):
        external = {
            "OMB_DEFAULT_CATALOG": "/tmp/outside-subprocess/catalog.json",
            "OMB_MODEL_SELECTOR_ROOT": "/tmp/outside-subprocess/model-selector",
            "OMB_DEFAULT_READINESS": "/tmp/outside-subprocess/readiness.json",
            "OMB_DEFAULT_SELECTOR_STATE": "/tmp/outside-subprocess/production.sqlite3",
            "OMB_RUNNER_DB": "/tmp/outside-subprocess/runner.sqlite3",
            "OMB_RUNNER_STATE_DIR": "/tmp/outside-subprocess/state",
            "OMB_EXEC_TARGET": "local",
            "OMB_UNRELATED_TEST_SENTINEL": "keep",
        }
        inspected = (*_SELECTOR_ENV_KEYS, *_ROUTING_ENV_KEYS, "AGENT_MACHINERY_ROOT",
                     "OMB_IGNORE_HOST_ENV", "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB",
                     "OMB_UNRELATED_TEST_SENTINEL")
        with patch_dict(external):
            with _isolated_host_tuning():
                child = _child_environment(inspected)
                for key in (*_SELECTOR_ENV_KEYS, *_ROUTING_ENV_KEYS):
                    self.assertIsNone(child[key], msg=key)
                self.assertEqual(Path(child["AGENT_MACHINERY_ROOT"]).resolve(), _REPO_ROOT.resolve())
                self.assertEqual(child["OMB_IGNORE_HOST_ENV"], "1")
                self.assertEqual(child["OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB"], "1")
                self.assertEqual(child["OMB_UNRELATED_TEST_SENTINEL"], "keep")

                explicit = {
                    "OMB_DEFAULT_CATALOG": "/tmp/explicit-test/catalog.json",
                    "OMB_MODEL_SELECTOR_ROOT": "/tmp/explicit-test/model-selector",
                    "OMB_DEFAULT_READINESS": "/tmp/explicit-test/readiness.json",
                    "OMB_DEFAULT_SELECTOR_STATE": "/tmp/explicit-test/production.sqlite3",
                }
                os.environ.update(explicit)
                os.environ["OMB_EXEC_TARGET"] = "vm"
                child = _child_environment(inspected)
                for key, value in explicit.items():
                    self.assertEqual(child[key], value)
                self.assertEqual(child["OMB_EXEC_TARGET"], "vm")
                self.assertEqual(Path(child["AGENT_MACHINERY_ROOT"]).resolve(), _REPO_ROOT.resolve())

    def test_import_order_pins_repo_root_before_configuration_import(self):
        external = {
            "AGENT_MACHINERY_ROOT": "/tmp/outside-import/hub",
            "OMB_DEFAULT_CATALOG": "/tmp/outside-import/catalog.json",
            "OMB_MODEL_SELECTOR_ROOT": "/tmp/outside-import/model-selector",
            "OMB_DEFAULT_READINESS": "/tmp/outside-import/readiness.json",
            "OMB_DEFAULT_SELECTOR_STATE": "/tmp/outside-import/production.sqlite3",
            "OMB_UNRELATED_TEST_SENTINEL": "keep",
        }
        env = dict(os.environ)
        for key in (*_SELECTOR_ENV_KEYS, *_ROUTING_ENV_KEYS, "PYTHONPATH"):
            env.pop(key, None)
        env.update(external)
        script = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(_TEST_DIR)!r})\n"
            "import runner_test_case\n"
            "root_after_import = os.environ.get('AGENT_MACHINERY_ROOT')\n"
            "after_import_present = 'AGENT_MACHINERY_ROOT' in os.environ\n"
            "unrelated_after_import = os.environ.get('OMB_UNRELATED_TEST_SENTINEL')\n"
            f"sys.path.insert(0, {str(_SRC_DIR)!r})\n"
            "from omb_runner.config import HUB_ROOT, RunnerConfig\n"
            "result = {'root_after_import': root_after_import,\n"
            "          'after_import_present': after_import_present,\n"
            "          'unrelated_after_import': unrelated_after_import,\n"
            "          'hub_root': str(HUB_ROOT)}\n"
            "with runner_test_case._isolated_host_tuning():\n"
            "    cfg = RunnerConfig.from_env(state_dir=Path(sys.argv[1]))\n"
            "    result.update({\n"
            "        'model_selector_root': str(cfg.model_selector_root),\n"
            "        'default_catalog': str(cfg.default_catalog),\n"
            "        'default_readiness': str(cfg.default_readiness),\n"
            "        'default_selector_state': str(cfg.default_selector_state),\n"
            "        'inside_selector_env': {\n"
            f"            key: os.environ.get(key) for key in {list(_SELECTOR_ENV_KEYS)!r}\n"
            "        },\n"
            "    })\n"
            "result.update({\n"
            "    'root_after_context': os.environ.get('AGENT_MACHINERY_ROOT'),\n"
            "    'after_context_present': 'AGENT_MACHINERY_ROOT' in os.environ,\n"
            "    'unrelated_after_context': os.environ.get('OMB_UNRELATED_TEST_SENTINEL'),\n"
            "})\n"
            "import test_merge_snapshot_compatibility, test_review_cache_identity, test_work_item_entry_points\n"
            f"result['after_discovery'] = {{k: os.environ.get(k) for k in {_SELECTOR_ENV_KEYS!r}}}\n"
            "print(json.dumps(result))\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            completed = subprocess.run(
                [sys.executable, "-B", "-c", script, str(Path(directory) / "state")],
                capture_output=True,
                text=True,
                check=True,
                env=env,
                timeout=30,
            )
        result = json.loads(completed.stdout)
        self.assertEqual(result["root_after_import"], external["AGENT_MACHINERY_ROOT"])
        self.assertTrue(result["after_import_present"])
        self.assertEqual(result["unrelated_after_import"], "keep")
        self.assertEqual(result["after_discovery"], {k: external[k] for k in _SELECTOR_ENV_KEYS})
        self.assertEqual(Path(result["root_after_import"]), Path(external["AGENT_MACHINERY_ROOT"]))
        self.assertEqual(Path(result["hub_root"]).resolve(), _REPO_ROOT.resolve())
        self.assertEqual(Path(result["model_selector_root"]), _REPO_ROOT / "model-selector")
        self.assertEqual(
            Path(result["default_catalog"]),
            _REPO_ROOT / "model-selector" / "config" / "catalog.local.json",
        )
        self.assertEqual(
            Path(result["default_readiness"]),
            _REPO_ROOT / "model-selector" / ".state" / "readiness.local.json",
        )
        self.assertEqual(
            Path(result["default_selector_state"]),
            _REPO_ROOT / "model-selector" / ".state" / "production.sqlite3",
        )
        self.assertEqual(result["inside_selector_env"], {key: None for key in _SELECTOR_ENV_KEYS})
        self.assertEqual(result["root_after_context"], external["AGENT_MACHINERY_ROOT"])
        self.assertTrue(result["after_context_present"])
        self.assertEqual(result["unrelated_after_context"], "keep")

    def test_child_import_only_restores_absent_empty_and_external_configuration(self):
        script = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(_TEST_DIR)!r})\n"
            "import runner_test_case\n"
            "after_import = os.environ.get('AGENT_MACHINERY_ROOT')\n"
            "after_import_present = 'AGENT_MACHINERY_ROOT' in os.environ\n"
            "sentinel_after_import = os.environ.get('OMB_UNRELATED_TEST_SENTINEL')\n"
            f"sys.path.insert(0, {str(_SRC_DIR)!r})\n"
            "from omb_runner.config import HUB_ROOT, RunnerConfig\n"
            "result = {'after_import': after_import,\n"
            "          'after_import_present': after_import_present,\n"
            "          'sentinel_after_import': sentinel_after_import,\n"
            "          'hub_root': str(HUB_ROOT)}\n"
            "with runner_test_case._isolated_host_tuning():\n"
            "    inside_present = 'AGENT_MACHINERY_ROOT' in os.environ\n"
            "    inside_root = os.environ.get('AGENT_MACHINERY_ROOT')\n"
            "    inside_sentinel = os.environ.get('OMB_UNRELATED_TEST_SENTINEL')\n"
            "    cfg = RunnerConfig.from_env(state_dir=Path(sys.argv[1]))\n"
            "    inside_selector = str(cfg.model_selector_root)\n"
            "result.update({\n"
            "    'inside_present': inside_present,\n"
            "    'inside_root': inside_root,\n"
            "    'inside_sentinel': inside_sentinel,\n"
            "    'inside_selector': inside_selector,\n"
            "    'after_context': os.environ.get('AGENT_MACHINERY_ROOT'),\n"
            "    'after_context_present': 'AGENT_MACHINERY_ROOT' in os.environ,\n"
            "    'sentinel_after_context': os.environ.get('OMB_UNRELATED_TEST_SENTINEL'),\n"
            "})\n"
            "print(json.dumps(result))\n"
        )
        for label, value in (
            ("absent", None),
            ("empty", ""),
            ("external", "/tmp/recheck-outside-hub"),
        ):
            with self.subTest(label=label):
                env = dict(os.environ)
                for key in (*_SELECTOR_ENV_KEYS, *_ROUTING_ENV_KEYS, "PYTHONPATH",
                            "AGENT_MACHINERY_ROOT"):
                    env.pop(key, None)
                env["OMB_UNRELATED_TEST_SENTINEL"] = "keep"
                if value is not None:
                    env["AGENT_MACHINERY_ROOT"] = value
                with tempfile.TemporaryDirectory() as directory:
                    completed = subprocess.run(
                        [sys.executable, "-B", "-c", script, str(Path(directory) / "state")],
                        capture_output=True,
                        text=True,
                        check=True,
                        env=env,
                        timeout=30,
                    )
                result = json.loads(completed.stdout)
                self.assertEqual(result["after_import_present"], value is not None)
                self.assertEqual(result["after_import"], value)
                self.assertEqual(result["sentinel_after_import"], "keep")
                self.assertEqual(Path(result["hub_root"]).resolve(), _REPO_ROOT.resolve())
                self.assertTrue(result["inside_present"])
                self.assertEqual(Path(result["inside_root"]).resolve(), _REPO_ROOT.resolve())
                self.assertEqual(result["inside_sentinel"], "keep")
                self.assertEqual(Path(result["inside_selector"]), _REPO_ROOT / "model-selector")
                self.assertEqual(result["after_context_present"], value is not None)
                self.assertEqual(result["after_context"], value)
                self.assertEqual(result["sentinel_after_context"], "keep")

    def test_isolation_restores_absent_empty_and_external_configuration_with_errors(self):
        for label, value in (
            ("absent", None),
            ("empty", ""),
            ("external", "/tmp/recheck-outside-hub"),
        ):
            with self.subTest(label=label):
                saved_root = os.environ.get("AGENT_MACHINERY_ROOT")
                saved_present = "AGENT_MACHINERY_ROOT" in os.environ
                saved_sentinel = os.environ.get("OMB_UNRELATED_TEST_SENTINEL")
                try:
                    os.environ.pop("AGENT_MACHINERY_ROOT", None)
                    if value is not None:
                        os.environ["AGENT_MACHINERY_ROOT"] = value
                    os.environ["OMB_UNRELATED_TEST_SENTINEL"] = "keep"

                    def assert_ambient_restored():
                        self.assertEqual("AGENT_MACHINERY_ROOT" in os.environ, value is not None)
                        self.assertEqual(os.environ.get("AGENT_MACHINERY_ROOT"), value)
                        self.assertEqual(os.environ.get("OMB_UNRELATED_TEST_SENTINEL"), "keep")

                    with _isolated_host_tuning():
                        self.assertEqual(Path(os.environ["AGENT_MACHINERY_ROOT"]).resolve(),
                                         _REPO_ROOT.resolve())
                        self.assertEqual(os.environ.get("OMB_UNRELATED_TEST_SENTINEL"), "keep")
                        os.environ["AGENT_MACHINERY_ROOT"] = "/tmp/body-override"
                        with self.assertRaisesRegex(RuntimeError, "nested failure"):
                            with _isolated_host_tuning():
                                self.assertEqual(Path(os.environ["AGENT_MACHINERY_ROOT"]).resolve(),
                                                 _REPO_ROOT.resolve())
                                raise RuntimeError("nested failure")
                        self.assertEqual(os.environ["AGENT_MACHINERY_ROOT"], "/tmp/body-override")
                    assert_ambient_restored()

                    with self.assertRaisesRegex(RuntimeError, "outer failure"):
                        with _isolated_host_tuning():
                            self.assertEqual(Path(os.environ["AGENT_MACHINERY_ROOT"]).resolve(),
                                             _REPO_ROOT.resolve())
                            raise RuntimeError("outer failure")
                    assert_ambient_restored()
                finally:
                    if saved_present:
                        os.environ["AGENT_MACHINERY_ROOT"] = saved_root
                    else:
                        os.environ.pop("AGENT_MACHINERY_ROOT", None)
                    if saved_sentinel is None:
                        os.environ.pop("OMB_UNRELATED_TEST_SENTINEL", None)
                    else:
                        os.environ["OMB_UNRELATED_TEST_SENTINEL"] = saved_sentinel

    def test_shared_base_preserves_vm_autostop_guard_during_context(self):
        from omb_runner import state_machine

        sentinel_bin = Path("/sentinel/vm-autostop")
        sentinel_root = Path("/sentinel/vm-machinery-root")
        with (
            mock.patch.object(state_machine, "_VM_AUTOSTOP_BIN", sentinel_bin),
            mock.patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", sentinel_root),
        ):
            with _isolated_host_tuning():
                self.assertEqual(
                    state_machine._VM_AUTOSTOP_BIN,
                    Path("/nonexistent/omb-test-isolated-autostop"),
                )
                self.assertEqual(
                    state_machine._VM_MACHINERY_ROOT_FILE,
                    Path("/nonexistent/omb-test-isolated-machinery-root"),
                )
            self.assertEqual(state_machine._VM_AUTOSTOP_BIN, sentinel_bin)
            self.assertEqual(state_machine._VM_MACHINERY_ROOT_FILE, sentinel_root)


def patch_dict(values: dict[str, str]):
    return mock.patch.dict(os.environ, values, clear=False)


if __name__ == "__main__":
    unittest.main()
