import os
from pathlib import Path
import shlex
import subprocess
import unittest
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner.path_remap import (
    remap_command, remap_path, remap_profile_paths, remap_verifier_spec,
)


class PathRemapTests(IsolatedRunnerTestCase):
    def _assert_printf_remap(self, command, path_map, expected_output):
        remapped = remap_command(command, path_map)
        syntax = subprocess.run(
            ["/bin/sh", "-n", "-c", remapped],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, remapped + "\n" + syntax.stderr)
        executed = subprocess.run(
            ["/bin/sh", "-c", remapped],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(executed.returncode, 0, remapped + "\n" + executed.stderr)
        self.assertEqual(executed.stdout, expected_output, remapped)
        return remapped

    def test_mixed_quote_prefix_preserves_shell_syntax_and_meaning(self):
        cases = [
            (
                "printf %s /host/'project'/test.py",
                {"/host/project": "/vm/project"},
                "/vm/project/test.py",
            ),
            (
                "printf %s /host/'project'/test.py",
                {"/host/project": "/vm/my repo"},
                "/vm/my repo/test.py",
            ),
            (
                'printf %s /host/"project"/test.py',
                {"/host/project": "/vm/my repo"},
                "/vm/my repo/test.py",
            ),
            (
                "printf %s '/host/'project/test.py",
                {"/host/project": "/vm/other dir"},
                "/vm/other dir/test.py",
            ),
            (
                "printf %s '/host/'\"project\"/test.py",
                {"/host/project": "/vm/o'brien $HOME dir"},
                "/vm/o'brien $HOME dir/test.py",
            ),
            (
                'printf %s "/host/"\'project\'/test.py',
                {"/host/project": "/vm/o'brien $HOME dir"},
                "/vm/o'brien $HOME dir/test.py",
            ),
            (
                "printf %s /host/'project'/'sub dir'/x.py",
                {"/host/project": "/vm/mapped dir"},
                "/vm/mapped dir/sub dir/x.py",
            ),
            (
                "printf %s /host/'my repo'/sub/'file name'.py",
                {"/host/my repo": "/vm/other folder"},
                "/vm/other folder/sub/file name.py",
            ),
        ]
        for command, path_map, expected in cases:
            with self.subTest(command=command, path_map=path_map):
                remapped = self._assert_printf_remap(command, path_map, expected)
                self.assertNotEqual(remapped, command)
                if "$" not in expected:
                    self.assertEqual(
                        shlex.split(remapped),
                        ["printf", "%s", expected],
                        remapped,
                    )

    def test_mixed_quote_option_prefix_preserves_word_boundaries(self):
        cases = [
            (
                "printf '%s\\n' --config=/host/'my repo'/x.json",
                {"/host/my repo": "/vm/other folder"},
                "--config=/vm/other folder/x.json",
            ),
            (
                'printf \'%s\\n\' --config="/host/"\'my repo\'/x.json',
                {"/host/my repo": "/vm/o'brien dir"},
                "--config=/vm/o'brien dir/x.json",
            ),
        ]
        for command, path_map, expected in cases:
            with self.subTest(command=command):
                remapped = self._assert_printf_remap(command, path_map, expected + "\n")
                self.assertNotIn("/host/", remapped)

    def test_same_quote_context_and_glob_controls_remain_stable(self):
        path_map = {"/host/project with space": "/vm/mapped with space"}
        command = "printf %s '/host/project with space'/test.py"
        remapped = self._assert_printf_remap(
            command, path_map, "/vm/mapped with space/test.py"
        )
        self.assertEqual(remapped, "printf %s '/vm/mapped with space'/test.py")

        escaped = "printf %s /host/project\\ with\\ space/test.py"
        escaped_remapped = self._assert_printf_remap(
            escaped, path_map, "/vm/mapped with space/test.py"
        )
        self.assertEqual(
            shlex.split(escaped_remapped),
            ["printf", "%s", "/vm/mapped with space/test.py"],
        )
        # An unquoted glob in the mapped prefix is not a literal path and stays untouched.
        glob_prefix = "printf '%s\\n' /host/project*checkout/run.py"
        self.assertEqual(
            remap_command(glob_prefix, {"/host/project*checkout": "/vm/checkout"}),
            glob_prefix,
        )
        # A glob suffix remains a glob after the literal prefix is remapped.
        glob_suffix = "printf '%s\\n' /host/project\\ with\\ space/test_*.py"
        remapped_suffix = remap_command(glob_suffix, path_map)
        self.assertIn("/test_*.py", remapped_suffix)
        self.assertNotIn("/host/", remapped_suffix)

    def test_shared_command_remap_paths_preserve_mixed_quotes(self):
        command = "printf %s /host/'project'/test.py"
        path_map = {"/host/project": "/vm/mapped dir"}
        expected = "/vm/mapped dir/test.py"

        spec = {
            "build_cmd": command,
            "launch_cmd": command,
            "test_commands": [command],
        }
        remap_verifier_spec(spec, path_map)
        for candidate in (spec["build_cmd"], spec["launch_cmd"], spec["test_commands"][0]):
            self.assertEqual(subprocess.run(
                ["/bin/sh", "-n", "-c", candidate], capture_output=True, check=False,
            ).returncode, 0, candidate)
            self.assertEqual(shlex.split(candidate), ["printf", "%s", expected], candidate)

        profile = {
            "gui_test": {"build_cmd": command, "launch_cmd": command},
            "verification_policy": {
                "stages": {"pr": {"test_commands": [command]}},
            },
            "invariant_rules": [{"commands": [command]}],
        }
        remapped = remap_profile_paths(profile, path_map)
        commands = [
            remapped["gui_test"]["build_cmd"],
            remapped["gui_test"]["launch_cmd"],
            remapped["verification_policy"]["stages"]["pr"]["test_commands"][0],
            remapped["invariant_rules"][0]["commands"][0],
        ]
        for candidate in commands:
            self.assertEqual(subprocess.run(
                ["/bin/sh", "-n", "-c", candidate], capture_output=True, check=False,
            ).returncode, 0, candidate)
            self.assertEqual(shlex.split(candidate), ["printf", "%s", expected], candidate)


    def test_path_remap_home_and_aliases_use_fixed_path_map_authority(self):
        path_map = {
            "/host/home/project": "/vm/project",
            "/host/home/workspaces": "/vm/workspaces",
        }
        expected = {
            "~/project/src/app.py": "/vm/project/src/app.py",
            "$HOME/project/src/app.py": "/vm/project/src/app.py",
            "${HOME}/workspaces/run.sh": "/vm/workspaces/run.sh",
            "/unrelated/project/src/app.py": "/unrelated/project/src/app.py",
        }
        for home in ("/host/home", "/different/vm-home"):
            with patch.dict(os.environ, {"HOME": home}):
                for value, mapped in expected.items():
                    with self.subTest(home=home, value=value):
                        self.assertEqual(remap_path(value, path_map), mapped)

        # macOS /tmp and /private/tmp aliases normalize only where the
        # platform actually aliases them; ordinary paths keep exact roots.
        if Path("/tmp").resolve() == Path("/private/tmp"):
            self.assertEqual(
                remap_path("/tmp/demo/run.py", {"/private/tmp/demo": "/vm/demo"}),
                "/vm/demo/run.py",
            )
            self.assertEqual(
                remap_path("/private/tmp/demo/run.py", {"/tmp/demo": "/vm/demo"}),
                "/vm/demo/run.py",
            )
        self.assertEqual(
            remap_path("/tmp/demo/run.py", {"/tmp/demo": "/vm/demo"}),
            "/vm/demo/run.py",
        )
        self.assertEqual(
            remap_path("/host/plain/tests.toml", {"/host/plain": "/vm/plain"}),
            "/vm/plain/tests.toml",
        )

    def test_path_remap_preserves_quotes_and_repeated_name_boundaries(self):
        self.assertEqual(
            remap_path("/host/o'brien/run.py", {"/host/o'brien": "/vm/o'brien dir"}),
            "/vm/o'brien dir/run.py",
        )
        self.assertEqual(
            remap_path("~/o'brien/run.py", {"/host/home/o'brien": "/vm/o'brien dir"}),
            "/vm/o'brien dir/run.py",
        )
        project_map = {"/host/home/project": "/vm/project"}
        self.assertEqual(
            remap_path("/host/home/project/project/project/x", project_map),
            "/vm/project/project/project/x",
        )
        self.assertEqual(
            remap_path("~/project/project/x", project_map),
            "/vm/project/project/x",
        )
        self.assertEqual(
            remap_path("~/project/x", {"/host/home/myproject": "/vm/wrong"}),
            "~/project/x",
        )

    def test_profile_paths_normalize_identically_under_different_home(self):
        profile = {
            "gui_test": {
                "artifact_path": "~/workspaces/app.bin",
                "isolated_env": {"CACHE": "$HOME/project/cache"},
            },
        }
        path_map = {"/host/home/workspaces": "/vm/workspaces",
                    "/host/home/project": "/vm/project"}
        results = []
        for home in ("/host/home", "/different/vm-home"):
            with patch.dict(os.environ, {"HOME": home}):
                results.append(remap_profile_paths(profile, path_map))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]["gui_test"]["artifact_path"],
                         "/vm/workspaces/app.bin")
        self.assertEqual(results[0]["gui_test"]["isolated_env"]["CACHE"],
                         "/vm/project/cache")


if __name__ == "__main__":
    unittest.main()
