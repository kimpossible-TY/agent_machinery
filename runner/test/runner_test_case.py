"""Shared test-case base that isolates Runner suites from host tuning.

Host tests must not depend on the developer's ``~/.config/omb-runner/host.env``,
ambient ``OMB_*`` tuning variables, an external ``AGENT_MACHINERY_ROOT`` hub
checkout or selector paths, or the current machine's Linux memory pressure.  Inheriting from
``IsolatedRunnerTestCase`` applies those guards once for every test class,
including suites that only invoke ``cli.main()`` or spawn ``omb-runner``.
"""
from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
from functools import wraps
from inspect import signature
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

# Tests must exercise the checkout's bundled model-selector catalog rather than
# an ambient external hub checkout with a different catalog revision.  Pin the
# config module's import-time HUB_ROOT without overwriting the ambient
# environment, which later code in the same process must get back unchanged.
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _pin_checkout_configuration() -> None:
    if "omb_runner.config" in sys.modules:
        return
    saved_root = os.environ.get("AGENT_MACHINERY_ROOT")
    src_dir = str(_REPO_ROOT / "runner" / "src")
    inserted = False
    os.environ["AGENT_MACHINERY_ROOT"] = str(_REPO_ROOT)
    try:
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
            inserted = True
        import omb_runner.config  # noqa: F401
    finally:
        if inserted:
            try:
                sys.path.remove(src_dir)
            except ValueError:
                pass
        if saved_root is None:
            os.environ.pop("AGENT_MACHINERY_ROOT", None)
        else:
            os.environ["AGENT_MACHINERY_ROOT"] = saved_root


_pin_checkout_configuration()


def vm_workspace():
    """Use a VM-compatible root for simulated remote paths and interpreter lines."""
    from omb_runner.machinery_root import normalize_remote_directory

    parent = Path(tempfile.gettempdir()).resolve()
    if normalize_remote_directory(str(parent / "fixture")) is None:
        parent = Path("/tmp").resolve()
    return tempfile.TemporaryDirectory(dir=parent)


_ISOLATION_ENV_KEYS: frozenset[str] | None = None

# Routing/path variables injected from outside the test process must not
# redirect dispatch or the runner DB during tests.  Only these keys are
# removed (and restored on exit); values a test body sets explicitly inside
# the isolation context remain effective for that context.
_ROUTING_ENV_KEYS = frozenset({
    "OMB_RUNNER_DB",
    "OMB_RUNNER_STATE_DIR",
    "OMB_EXEC_TARGET",
})

# Selector path variables injected from outside the test process must not
# replace the checkout's bundled catalog, readiness, or selector DB (or an
# explicitly chosen test fixture path) during tests.  Values set explicitly by
# a test body inside the isolation context remain effective until that context
# exits, including for child processes.
_SELECTOR_ENV_KEYS = frozenset({
    "OMB_DEFAULT_CATALOG",
    "OMB_MODEL_SELECTOR_ROOT",
    "OMB_DEFAULT_READINESS",
    "OMB_DEFAULT_SELECTOR_STATE",
})


def _isolation_env_keys() -> frozenset[str]:
    # Deferred import: suites may import this helper before they have put
    # ``runner/src`` on sys.path, while ``omb_runner.config`` also reads host
    # tuning at import/call time.  Resolving HOST_ENV_KEYS lazily (once, at
    # first test run, when the importing suite has set up its path) keeps
    # ``from runner_test_case import IsolatedRunnerTestCase`` importable
    # regardless of import order relative to the suite's sys.path.insert.
    global _ISOLATION_ENV_KEYS
    if _ISOLATION_ENV_KEYS is None:
        from omb_runner.config import HOST_ENV_KEYS

        _ISOLATION_ENV_KEYS = frozenset(
            HOST_ENV_KEYS
            | _ROUTING_ENV_KEYS
            | _SELECTOR_ENV_KEYS
            | {
                "OMB_HOST_ENV_FILE",
                "OMB_IGNORE_HOST_ENV",
                "OMB_REMOTE_CONFIG",
                "OMB_REMOTE_MACHINERY_ROOT",
                "AGENT_MACHINERY_ROOT",
                "OMB_VM_CAPACITY",
            }
        )
    return _ISOLATION_ENV_KEYS


@contextmanager
def _checkout_config_defaults():
    """Isolate a config class that a caller imported before this test helper."""
    from omb_runner import config

    if config.HUB_ROOT == _REPO_ROOT:
        yield
        return

    # The dataclass captured its constructor defaults at import. Keep existing
    # class references and all explicit arguments, including positional ones.
    local = config.RunnerConfig.from_env()
    original = config.RunnerConfig.__init__
    params = signature(original)

    @wraps(original)
    def init(self, *args, **kwargs):
        bound = params.bind(self, *args, **kwargs)
        for key in ("task_planner_bin", "model_selector_root", "default_catalog",
                    "default_readiness", "default_selector_state", "omb_common_bin"):
            bound.arguments.setdefault(key, getattr(local, key))
        original(*bound.args, **bound.kwargs)

    with mock.patch.object(config, "HUB_ROOT", _REPO_ROOT), mock.patch.object(config.RunnerConfig, "__init__", init):
        yield


@contextmanager
def _isolated_host_tuning():
    from omb_runner.config import _resolve_task_planner

    isolation_keys = _isolation_env_keys()
    use_planner_fixture = ("OMB_TASK_PLANNER_BIN" not in os.environ
                           and not Path(_resolve_task_planner(_REPO_ROOT)).is_file())
    saved = {key: os.environ[key] for key in list(os.environ) if key in isolation_keys}
    for key in saved:
        os.environ.pop(key, None)
    # OMB_IGNORE_HOST_ENV protects both in-process config reads and
    # subprocess CLI calls.  The low Linux threshold keeps subprocess
    # memory-pressure checks from deferring spawns on constrained hosts;
    # in-process tests additionally patch the pressure probe below.
    os.environ["OMB_IGNORE_HOST_ENV"] = "1"
    os.environ["OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB"] = "1"
    os.environ["AGENT_MACHINERY_ROOT"] = str(_REPO_ROOT)
    try:
        if use_planner_fixture:
            os.environ["OMB_TASK_PLANNER_BIN"] = str(_REPO_ROOT / "runner/test/fixtures/task-planner")
        with (
            _checkout_config_defaults(),
            mock.patch("omb_runner.cli_runner._host_memory_pressure_level", return_value=1),
            mock.patch(
                "omb_runner.state_machine._VM_AUTOSTOP_BIN",
                Path("/nonexistent/omb-test-isolated-autostop"),
            ),
            mock.patch(
                "omb_runner.state_machine._VM_MACHINERY_ROOT_FILE",
                Path("/nonexistent/omb-test-isolated-machinery-root"),
            ),
        ):
            yield
    finally:
        if use_planner_fixture:
            os.environ.pop("OMB_TASK_PLANNER_BIN", None)
        for key in isolation_keys:
            os.environ.pop(key, None)
        os.environ.update(saved)


class IsolatedRunnerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.enterClassContext(_isolated_host_tuning())

    def run(self, result=None):
        # Discard stray test stdout: under merged stdout+stderr capture
        # (omb-common test-log), block-buffered prints would flush after
        # unittest's stderr summary and fail terminal-summary parsing.
        # Tests asserting output nest their own redirect_stdout, which
        # shadows this buffer for its duration.
        with _isolated_host_tuning(), redirect_stdout(io.StringIO()):
            return super().run(result)
