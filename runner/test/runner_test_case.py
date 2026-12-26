"""Shared test-case base that isolates Runner suites from host tuning.

Host tests must not depend on the developer's ``~/.config/omb-runner/host.env``,
ambient ``OMB_*`` tuning variables, or the current machine's Linux memory
pressure.  Inheriting from ``IsolatedRunnerTestCase`` applies those guards once
for every test class, including suites that only invoke ``cli.main()`` or spawn
``omb-runner``.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import unittest
from unittest import mock

from omb_runner.config import HOST_ENV_KEYS

_ISOLATION_ENV_KEYS = frozenset(HOST_ENV_KEYS | {"OMB_HOST_ENV_FILE", "OMB_IGNORE_HOST_ENV"})


@contextmanager
def _isolated_host_tuning():
    saved = {key: os.environ[key] for key in list(os.environ) if key in _ISOLATION_ENV_KEYS}
    for key in saved:
        os.environ.pop(key, None)
    # OMB_IGNORE_HOST_ENV protects both in-process config reads and
    # subprocess CLI calls.  The low Linux threshold keeps subprocess
    # memory-pressure checks from deferring spawns on constrained hosts;
    # in-process tests additionally patch the pressure probe below.
    os.environ["OMB_IGNORE_HOST_ENV"] = "1"
    os.environ["OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB"] = "1"
    try:
        with mock.patch("omb_runner.cli_runner._host_memory_pressure_level", return_value=1):
            yield
    finally:
        for key in _ISOLATION_ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.update(saved)


class IsolatedRunnerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.enterClassContext(_isolated_host_tuning())

    def run(self, result=None):
        with _isolated_host_tuning():
            return super().run(result)
