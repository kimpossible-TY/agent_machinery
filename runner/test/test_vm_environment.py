import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-vm-environment.py"
TOOLCHAIN = Path(__file__).resolve().parents[1] / "VM_TOOLCHAIN.json"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_vm_environment", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = _load_module()
TC = M.load_toolchain(TOOLCHAIN)
SECRET = "s3cr3t-value-must-not-leak"
FAKE_PATH = "/sentinel-path-do-not-print:/usr/bin"


def which_from(present):
    return lambda name: (f"/fake/{name}" if name in present else None)


class FakeRunner:
    """Probe double keyed by argv; records calls. Not a system-command shim."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.timeouts = []
        self.env_overrides = []

    def __call__(self, argv, timeout=10.0, env_override=None):
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        override = env_override
        if override is None:
            override = getattr(self, "env_override", None)
        self.env_overrides.append(dict(override) if override else None)
        return self.handler(list(argv))


CATALOG_SHA256 = "efab3016a52370af8fda206b095a7561e0a0259f3b256ffa88b67ae7aa17ac13"
CLEAN_TYP = "= 점검 제목\n\n"
DIRTY_TYP = "= 점검 제목\n본문 문장입니다.\n"


def _authoring_doc(filename, clean):
    doc = {
        "schema": 1,
        "status": 0 if clean else 1,
        "passed": bool(clean),
        "pack": "authoring",
        "pack_version": "0.1.0-authoring",
        "tool_version": "0.4.0-rules",
        "catalog_sha256": CATALOG_SHA256,
        "checked_files": [filename],
        "diagnostics": [] if clean else [{
            "column": 1, "grade": "error", "line": 2,
            "path": filename,
            "rule_id": "authoring.require-paragraph-tab",
            "explanation": "문단 앞에 탭을 붙여야 합니다.",
            "source": "본문 문장입니다."}],
        "configuration_failures": [],
        "parse_failures": [],
        "enabled_rules": [
            "authoring.clean-block-title",
            "authoring.no-list-in-proof",
            "authoring.no-scaffolding-label",
            "authoring.require-block-title",
            "authoring.require-paragraph-tab",
        ],
        "out_of_scope_count": 0,
        "scoped_line_range": None,
        "suppressed_count": 0,
    }
    return doc


def _real_authoring_response(argv):
    """Test double shaped like the measured Mac typst-lint contract."""
    if "--format" not in argv or argv[argv.index("--format") + 1] != "json":
        return 2, "", "error: --format json is required"
    if "--root" not in argv:
        return 2, "", "error: --root is required"
    fpath = Path(argv[argv.index("check-authoring") + 1])
    content = fpath.read_text(encoding="utf-8")
    if content == CLEAN_TYP:
        return 0, json.dumps(_authoring_doc(fpath.name, True)), ""
    if content == DIRTY_TYP:
        return 1, json.dumps(_authoring_doc(fpath.name, False)), ""
    return 1, "", "unexpected fixture"


def ok_handler(extra=None):
    def handler(argv):
        exe = Path(argv[0]).name
        if extra and exe in extra:
            return extra[exe](argv)
        if exe == "python3" and "--version" in argv:
            return 0, "Python 3.12.3\n", ""
        if exe == "python3":
            return 0, json.dumps({"user_site": False}), ""
        if exe in ("ruby", "ruby3.2") and "--version" in argv:
            return 0, "ruby 3.2.3p270 (2023-12-25) [x86_64-linux]\n", ""
        if exe in ("ruby", "ruby3.2"):
            return 0, json.dumps({"ok": True, "yaml": {"a": 1}}), ""
        if exe == "lean":
            return 0, "Lean (version 4.24.0, x86_64-unknown-linux-gnu)\n", ""
        if exe == "typst":
            return 0, "typst 0.15.1 (abc)\n", ""
        if exe == "typst-lint" and "--version" in argv:
            return 0, "typst-lint 0.4.0-rules\n", ""
        if exe == "typst-lint" and "check-authoring" in argv:
            return _real_authoring_response(argv)
        if exe == "math-agent-linter" and "--help" in argv:
            return 0, "section-check document-check reader-check\n", ""
        if exe == "math-agent-linter" and "--version" in argv:
            return 0, "math-agent-linter 0.1.0\n", ""
        if exe == "docker" and "info" in argv:
            return 0, "29.0\n", ""
        if exe == "docker" and "inspect" in argv:
            return 0, "[]\n", ""
        if exe == "docker" and "run" in argv:
            return 0, json.dumps({"uid": 1000, "gid": 1000, "marker": True}), ""
        return 1, "", "unexpected"
    return handler


ALL = {"python3", "ruby", "lean", "typst", "typst-lint", "math-agent-linter", "docker"}


def run_profiles(profiles, handler=None, present=ALL, environ=None, **kw):
    runner = FakeRunner(handler or ok_handler())
    checks = M.run_diagnostics(profiles, TC, runner=runner,
                               which=which_from(present), environ=environ or {}, **kw)
    return checks, runner


class ToolchainTest(unittest.TestCase):
    def test_valid_toolchain_loads(self):
        self.assertEqual(TC["tools"]["python"]["version"], "3.12.3")
        self.assertEqual(TC["tools"]["math-agent-linter"]["uv_lock_sha256"],
                         "6153aaebe082df5323e50864d5067bb7b9c6b9f5214564619abd290fe2705c7f")

    def test_strict_validation_rejects_mutations(self):
        def mut(fn):
            d = copy.deepcopy(TC)
            fn(d)
            return d
        cases = [
            mut(lambda d: d.update(extra=1)),
            mut(lambda d: d.update(schema=True)),
            mut(lambda d: d["tools"]["python"].update(version="3.12")),
            mut(lambda d: d["tools"]["python"].update(version="3.11.0")),
            mut(lambda d: d["tools"]["typst-lint"].update(version="0.4.0")),
            mut(lambda d: d["tools"]["math-agent-linter"].update(uv_lock_sha256="XYZ")),
            mut(lambda d: d["tools"]["math-agent-linter"].update(uv_lock_sha256="0" * 64)),
            mut(lambda d: d["tools"]["docker"].update(image="python:latest")),
            mut(lambda d: d["tools"]["lean"].pop("release")),
            mut(lambda d: d["profiles"].update(math=["typst", "typst"])),
            mut(lambda d: d["profiles"].pop("docker")),
            mut(lambda d: d["profiles"]["lean"].append("docker")),
        ]
        for i, d in enumerate(cases):
            with self.subTest(case=i):
                with self.assertRaises(M.ToolchainError):
                    M.validate_toolchain(d)

    def test_only_stdlib_imports(self):
        import ast
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        mods = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                mods.update(a.name.split(".")[0] for a in n.names)
            elif isinstance(n, ast.ImportFrom) and n.module:
                mods.add(n.module.split(".")[0])
        self.assertTrue(mods <= set(sys.stdlib_module_names))


class VersionProbesTest(unittest.TestCase):
    def test_all_ok(self):
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "uv.lock"
            lock.write_bytes(b"lock-bytes")
            sha = hashlib.sha256(b"lock-bytes").hexdigest()
            checks, _ = run_profiles(["core", "lean", "math", "docker"], lock_path=lock,
                                     expected_lock_sha256=sha,
                                     environ={"PATH": FAKE_PATH, "PYTHONNOUSERSITE": "1"},
                                     uid=1000, gid=1000)
        self.assertTrue(all(c["status"] == "ok" for c in checks), checks)
        self.assertEqual(len(checks), 8)

    def test_missing_and_version_mismatch(self):
        checks, _ = run_profiles(["core"], present={"python3"})
        by = {c["name"]: c for c in checks}
        self.assertEqual(by["ruby"]["status"], "missing")
        self.assertEqual(by["ruby"]["detail"], "not_found")

        def h(argv):
            if Path(argv[0]).name == "lean":
                return 0, "Lean (version 4.23.0, x)\n", ""
            return ok_handler()(argv)
        checks, _ = run_profiles(["lean"], handler=h)
        self.assertEqual(checks[0]["status"], "version_mismatch")
        self.assertEqual(checks[0]["observed"], "4.23.0")

    def test_ruby_stdlib_load_failure(self):
        def h(argv):
            if Path(argv[0]).name == "ruby" and "--version" not in argv:
                return 1, "", "cannot load such file"
            return ok_handler()(argv)
        checks, _ = run_profiles(["core"], handler=h, present={"python3", "ruby"})
        ruby = [c for c in checks if c["name"] == "ruby"][0]
        self.assertEqual((ruby["status"], ruby["detail"]), ("failed", "stdlib_load_failed"))

    def test_python_user_site_enabled(self):
        def h(argv):
            if Path(argv[0]).name == "python3" and "--version" not in argv:
                return 0, json.dumps({"user_site": True}), ""
            return ok_handler()(argv)
        checks, _ = run_profiles(["core"], handler=h, present={"python3"})
        py = [c for c in checks if c["name"] == "python"][0]
        self.assertEqual(py["detail"], "user_site_enabled")

    def test_timeout_is_failed_not_pass(self):
        def h(argv):
            raise subprocess.TimeoutExpired(argv, 10)
        checks, _ = run_profiles(["lean"], handler=h)
        self.assertEqual((checks[0]["status"], checks[0]["detail"]), ("failed", "timeout"))

    def test_real_runner_rejects_output_over_cap(self):
        runner = M._Runner({"PATH": os.environ.get("PATH", "")})
        rc, out, err = M._run(
            runner, [sys.executable, "-c",
                     "import sys; sys.stdout.write('{\"ok\": true}' + ' ' * 70000)"],
            timeout=10)
        self.assertEqual((rc, out, err), ("output_overflow", "", ""))
        rc, out, err = M._run(
            runner, [sys.executable, "-c", "import sys; sys.stderr.write('x' * 70000)"],
            timeout=10)
        self.assertEqual((rc, out, err), ("output_overflow", "", ""))
        rc, out, err = M._run(
            runner, [sys.executable, "-c", "import sys; sys.stdout.write('x' * 65536)"],
            timeout=10)
        self.assertEqual(rc, 0)
        self.assertEqual(len(out), 65536)
        with self.assertRaises(M._ProbeFailure) as ctx:
            runner([sys.executable, "-c", "import sys; sys.stdout.write('x' * 65537)"],
                   timeout=10)
        self.assertEqual(ctx.exception.detail, "output_overflow")

    def test_real_runner_enforces_timeout(self):
        runner = M._Runner({"PATH": os.environ.get("PATH", "")})
        with self.assertRaises(subprocess.TimeoutExpired):
            runner([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.2)

    def test_lean_rejects_prerelease_and_suffix_versions(self):
        for token in ("4.24.0-rc1", "4.24.0-nightly-2025-09-30",
                      "4.24.0+meta"):
            with self.subTest(version=token):
                def h(argv, token=token):
                    if Path(argv[0]).name == "lean":
                        return 0, f"Lean (version {token}, x86_64-unknown-linux-gnu)\n", ""
                    return ok_handler()(argv)
                checks, _ = run_profiles(["lean"], handler=h)
                self.assertEqual(checks[0]["status"], "version_mismatch")
                self.assertEqual(checks[0]["observed"], token)

        def bad_delimiter(argv):
            if Path(argv[0]).name == "lean":
                return 0, "Lean (version 4.24.0/evil, x86_64-unknown-linux-gnu)\n", ""
            return ok_handler()(argv)
        checks, _ = run_profiles(["lean"], handler=bad_delimiter)
        self.assertEqual((checks[0]["status"], checks[0]["detail"]),
                         ("failed", "version_unparseable"))
        self.assertNotIn("evil", json.dumps(checks))

    def _python_check(self, version_banner, probe_payload=None):
        def h(argv):
            if Path(argv[0]).name == "python3" and "--version" in argv:
                return 0, version_banner, ""
            if Path(argv[0]).name == "python3":
                if probe_payload is not None:
                    return 0, json.dumps(probe_payload), ""
                return 0, json.dumps({"user_site": False}), ""
            return ok_handler()(argv)
        checks, runner = run_profiles(["core"], handler=h,
                                      present={"python3", "ruby"})
        return [c for c in checks if c["name"] == "python"][0], runner

    def test_python_compares_whole_version_token(self):
        py, _ = self._python_check(
            "Python 3.12.3 (main, Apr 9 2024, 12:00:00) [GCC]\n")
        self.assertEqual((py["status"], py["observed"]), ("ok", "3.12.3"))
        for token in ("3.12.3rc1", "3.12.3.1", "3.12.3.dev0"):
            with self.subTest(token=token):
                py, runner = self._python_check(f"Python {token}\n")
                self.assertEqual((py["status"], py["detail"]), ("version_mismatch", "version_mismatch"))
                self.assertEqual(py["observed"], token)
                # A mismatched version never runs the user-site probe.
                self.assertFalse(any("-c" in a for a in runner.calls))
        py, _ = self._python_check("Python 3.12.3/evil\n")
        self.assertEqual((py["status"], py["detail"]),
                         ("failed", "version_unparseable"))
        self.assertIsNone(py["observed"])
        self.assertNotIn("evil", json.dumps(py))

    def _typst_check(self, version_banner):
        def h(argv):
            if Path(argv[0]).name == "typst" and "--version" in argv:
                return 0, version_banner, ""
            return ok_handler()(argv)
        checks, _ = run_profiles(["math"], handler=h)
        return [c for c in checks if c["name"] == "typst"][0]

    def test_typst_compares_whole_version_token(self):
        typst = self._typst_check("typst 0.15.1 (9dfd3a08)\n")
        self.assertEqual((typst["status"], typst["observed"]), ("ok", "0.15.1"))
        for token in ("0.15.1-rc1", "0.15.1.1", "0.15.1+build"):
            with self.subTest(token=token):
                typst = self._typst_check(f"typst {token} (abc)\n")
                self.assertEqual((typst["status"], typst["detail"]),
                                 ("version_mismatch", "version_mismatch"))
                self.assertEqual(typst["observed"], token)
        typst = self._typst_check("typst 0.15.1/evil\n")
        self.assertEqual((typst["status"], typst["detail"]),
                         ("failed", "version_unparseable"))
        self.assertIsNone(typst["observed"])
        self.assertNotIn("evil", json.dumps(typst))

    def _ruby_check(self, version_banner):
        def h(argv):
            if Path(argv[0]).name == "ruby" and "--version" in argv:
                return 0, version_banner, ""
            return ok_handler()(argv)
        checks, runner = run_profiles(["core"], handler=h,
                                      present={"python3", "ruby"})
        return [c for c in checks if c["name"] == "ruby"][0], runner

    def test_ruby_whole_token_preserves_patchlevel_and_rejects_suffixes(self):
        for banner, want in (
                ("ruby 3.2.3p270 (2023-12-25) [x86_64-linux]\n", "3.2.3"),
                ("ruby 3.2.3 (2024-01-18 revision 52bb2ac0a6) [x86_64-linux]\n", "3.2.3")):
            with self.subTest(banner=banner):
                ruby, _ = self._ruby_check(banner)
                self.assertEqual((ruby["status"], ruby["observed"]), ("ok", want))
        for token in ("3.2.3rc1", "3.2.3.1"):
            with self.subTest(token=token):
                ruby, runner = self._ruby_check(f"ruby {token} (2024-01-18) [x86_64-linux]\n")
                self.assertEqual((ruby["status"], ruby["detail"]),
                                 ("version_mismatch", "version_mismatch"))
                self.assertEqual(ruby["observed"], token)
                self.assertFalse(any("-rjson" in a for a in runner.calls))
        ruby, _ = self._ruby_check("ruby 3.2.3/evil (2024-01-18)\n")
        self.assertEqual((ruby["status"], ruby["detail"]),
                         ("failed", "version_unparseable"))
        self.assertIsNone(ruby["observed"])
        self.assertNotIn("evil", json.dumps(ruby))

    def test_typst_lint_bare_version_still_requires_authoring_probes(self):
        for banner, expected in (
            ("0.4.0-rules\n", "ok"),
            ("0.4.0-rules-extra\n", "version_mismatch"),
            ("0.4.0-rules/other\n", "failed"),
            ("other 0.4.0-rules\n", "failed"),
            ("0.4.0-rules\n0.5.0\n", "failed"),
        ):
            with self.subTest(banner=banner):
                def h(argv):
                    if Path(argv[0]).name == "typst-lint" and "--version" in argv:
                        return 0, banner, ""
                    return ok_handler()(argv)
                checks, runner = run_profiles(["math"], handler=h)
                lint = next(c for c in checks if c["name"] == "typst-lint")
                self.assertEqual(lint["status"], expected)
                calls = [a for a in runner.calls if "check-authoring" in a]
                self.assertEqual(len(calls), 2 if expected == "ok" else 0)

    def test_typst_lint_compares_whole_version_token(self):
        for token in ("0.4.0-rules", "0.4.0-rules-extra", "0.4.0-rules.1", "0.4.0"):
            with self.subTest(token=token):
                def h(argv, token=token):
                    if Path(argv[0]).name == "typst-lint" and "--version" in argv:
                        return 0, f"typst-lint {token}\n", ""
                    return ok_handler()(argv)
                checks, runner = run_profiles(["math"], handler=h)
                lint = [c for c in checks if c["name"] == "typst-lint"][0]
                if token == "0.4.0-rules":
                    self.assertEqual((lint["status"], lint["observed"]), ("ok", token))
                else:
                    self.assertEqual((lint["status"], lint["detail"]),
                                     ("version_mismatch", "version_mismatch"))
                    self.assertEqual(lint["observed"], token)
                    self.assertFalse(any("check-authoring" in a for a in runner.calls))

        def h_bad(argv):
            if Path(argv[0]).name == "typst-lint" and "--version" in argv:
                return 0, "typst-lint 0.4.0-rules/evil\n", ""
            return ok_handler()(argv)
        checks, _ = run_profiles(["math"], handler=h_bad)
        lint = [c for c in checks if c["name"] == "typst-lint"][0]
        self.assertEqual((lint["status"], lint["detail"]),
                         ("failed", "version_unparseable"))
        self.assertIsNone(lint["observed"])
        self.assertNotIn("evil", json.dumps(lint))

    def test_math_linter_cli_release_token_stays_exact(self):
        for token in ("0.1.0-rc1", "0.1.0.1"):
            with self.subTest(token=token):
                def h(argv, token=token):
                    name = Path(argv[0]).name
                    if name == "math-agent-linter" and "--help" in argv:
                        return 0, "section-check document-check\n", ""
                    if name == "math-agent-linter" and "--version" in argv:
                        return 0, f"math-agent-linter {token}\n", ""
                    return ok_handler()(argv)
                checks, _ = run_profiles(["math"], handler=h)
                lint = [c for c in checks if c["name"] == "math-agent-linter"][0]
                self.assertEqual((lint["status"], lint["detail"]),
                                 ("failed", "package_version_unverified"))
                self.assertIsNone(lint["observed"])
                self.assertNotIn(token, json.dumps(lint))

    def test_lean_whole_token_valid_and_longer_version(self):
        checks, _ = run_profiles(["lean"])
        self.assertEqual((checks[0]["status"], checks[0]["observed"]), ("ok", "4.24.0"))
        def h(argv):
            if Path(argv[0]).name == "lean":
                return 0, "Lean (version 4.24.0.1, x86_64-unknown-linux-gnu)\n", ""
            return ok_handler()(argv)
        checks, _ = run_profiles(["lean"], handler=h)
        self.assertEqual((checks[0]["status"], checks[0]["observed"]),
                         ("version_mismatch", "4.24.0.1"))

    def test_python_user_site_probe_uses_real_runtime_state(self):
        def h(argv):
            return ok_handler()(argv)
        runner = FakeRunner(h)
        py = M.check_python(runner, which_from({"python3"}), TC)
        self.assertEqual((py["status"], py["observed"]), ("ok", "3.12.3"))
        probes = [a for a in runner.calls
                  if Path(a[0]).name == "python3" and "-c" in a]
        self.assertEqual(len(probes), 1)
        argv = probes[0]
        self.assertIn("-I", argv)
        self.assertIn("-B", argv)
        self.assertIsNone(runner.env_overrides[[i for i, a in enumerate(runner.calls)
                                               if a == argv][0]])
        snippet = argv[argv.index("-c") + 1]
        self.assertIn("site.ENABLE_USER_SITE", snippet)
        self.assertNotIn("sysconfig", snippet)
        with tempfile.TemporaryDirectory() as td:
            env = {"PATH": os.environ.get("PATH", ""), "HOME": td}
            enabled = subprocess.run(
                [sys.executable, "-B", "-c", snippet],
                capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual(enabled.returncode, 0, enabled.stderr)
            self.assertEqual(json.loads(enabled.stdout), {"user_site": True})
            isolated = subprocess.run(
                [sys.executable, "-I", "-B", "-c", snippet],
                capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual(isolated.returncode, 0, isolated.stderr)
            self.assertEqual(json.loads(isolated.stdout), {"user_site": False})
            env_no_site = dict(env, PYTHONNOUSERSITE="1")
            no_site = subprocess.run(
                [sys.executable, "-B", "-c", snippet],
                capture_output=True, text=True, env=env_no_site, timeout=10)
            self.assertEqual(no_site.returncode, 0, no_site.stderr)
            self.assertEqual(json.loads(no_site.stdout), {"user_site": False})

    def test_python_user_site_probe_rejects_indeterminate_state(self):
        for payload in ({"user_site": None}, {}, {"user_site": 0},
                        {"user_site": "false"},
                        {"user_site": False, "extra": True}):
            with self.subTest(payload=payload):
                py, _ = self._python_check("Python 3.12.3\n", payload)
                self.assertEqual((py["status"], py["detail"]),
                                 ("failed", "user_site_unverifiable"))
                self.assertIn("user_site_isolation", py["unverified"])
                self.assertNotIn("user_site_isolation", py["checked"])


def _process_gone(pid, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    return False


class ProcessLifecycleTest(unittest.TestCase):
    def _runner(self):
        return M._Runner({"PATH": os.environ.get("PATH", "")})

    def test_timeout_kills_descendant_group_not_unrelated(self):
        with tempfile.TemporaryDirectory() as td:
            pidfile = Path(td) / "probe.pids"
            unrelated = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                code = (
                    "import os,pathlib,subprocess,sys,time;"
                    "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']);"
                    f"pathlib.Path({str(pidfile)!r}).write_text(f'{{os.getpgrp()}} {{p.pid}}');"
                    "time.sleep(30)"
                )
                started = time.monotonic()
                with self.assertRaises(subprocess.TimeoutExpired):
                    self._runner()([sys.executable, "-c", code], timeout=1.0)
                elapsed = time.monotonic() - started
                unrelated_alive = unrelated.poll() is None
            finally:
                if unrelated.poll() is None:
                    unrelated.kill()
                    unrelated.wait(timeout=5)
            self.assertLess(elapsed, 8)
            self.assertTrue(unrelated_alive)
            pgid_s, child_s = pidfile.read_text().split()
            pgid, child = int(pgid_s), int(child_s)
            with self.assertRaises(ProcessLookupError):
                os.killpg(pgid, 0)
            self.assertTrue(_process_gone(child))

    def test_parent_exits_first_with_descendant_holding_pipe_fails(self):
        with tempfile.TemporaryDirectory() as td:
            pidfile = Path(td) / "probe.pids"
            code = (
                "import os,pathlib,subprocess,sys;"
                "print('{\"ok\": true}', flush=True);"
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']);"
                f"pathlib.Path({str(pidfile)!r}).write_text(f'{{os.getpgrp()}} {{p.pid}}');"
                "raise SystemExit(0)"
            )
            before_threads = {t.ident for t in threading.enumerate()}
            started = time.monotonic()
            rc, out, err = M._run(self._runner(), [sys.executable, "-c", code],
                                   timeout=0.8)
            elapsed = time.monotonic() - started
            self.assertEqual((rc, out, err), ("timeout", "", ""))
            self.assertLess(elapsed, 8)
            pgid_s, child_s = pidfile.read_text().split()
            pgid, child = int(pgid_s), int(child_s)
            with self.assertRaises(ProcessLookupError):
                os.killpg(pgid, 0)
            self.assertTrue(_process_gone(child))
            self.assertEqual({t.ident for t in threading.enumerate()}, before_threads)


def _make_ruby_prefix(root):
    (root / "bin").mkdir(parents=True)
    exe = root / "bin" / "ruby3.2"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    libdir = root / "lib" / "x86_64-linux-gnu"
    libdir.mkdir(parents=True)
    (libdir / "libruby-3.2.so.3.2").write_bytes(b"lib")
    (root / "lib" / "ruby" / "3.2.0").mkdir(parents=True)
    (libdir / "ruby" / "3.2.0").mkdir(parents=True)
    (root / "lib" / "ruby" / "vendor_ruby").mkdir(parents=True)
    return root


class RubyPrefixTest(unittest.TestCase):
    def _expected_override(self, root):
        resolved = root.resolve()
        return {
            "LD_LIBRARY_PATH": str(resolved / "lib" / "x86_64-linux-gnu"),
            "RUBYLIB": ":".join(str(resolved / p) for p in (
                Path("lib/ruby/3.2.0"),
                Path("lib/x86_64-linux-gnu/ruby/3.2.0"),
                Path("lib/ruby/vendor_ruby"))),
        }

    def test_prefix_ruby_child_only_gets_computed_loader_env(self):
        with tempfile.TemporaryDirectory() as td:
            root = _make_ruby_prefix(Path(td) / "prefix")
            # Arbitrary inherited loader env must never pass through.
            env = {"PATH": FAKE_PATH, "PYTHONNOUSERSITE": "1",
                   "LD_LIBRARY_PATH": "/evil-lib", "RUBYLIB": "/evil-ruby"}
            checks, runner = run_profiles(
                ["core"], present={"python3"}, environ=env,
                ruby_prefix=str(root))
            ruby = [c for c in checks if c["name"] == "ruby"][0]
            self.assertEqual(ruby["status"], "ok", ruby)
            ruby_calls = [(a, e) for a, e in zip(runner.calls, runner.env_overrides)
                          if Path(a[0]).name == "ruby3.2"]
            self.assertEqual(len(ruby_calls), 2)
            for argv, override in ruby_calls:
                self.assertEqual(argv[0], str(root.resolve() / "bin" / "ruby3.2"))
                self.assertEqual(override, self._expected_override(root))
            # No other child (python) received any override.
            for argv, override in zip(runner.calls, runner.env_overrides):
                if Path(argv[0]).name != "ruby3.2":
                    self.assertIsNone(override)
            self.assertNotIn("/evil-lib", json.dumps(runner.env_overrides))
            self.assertNotIn(str(root), json.dumps(checks))

    def test_default_ruby_uses_path_without_loader_env(self):
        checks, runner = run_profiles(["core"], present={"python3", "ruby"},
                                      environ={"PATH": FAKE_PATH,
                                               "PYTHONNOUSERSITE": "1"})
        ruby = [c for c in checks if c["name"] == "ruby"][0]
        self.assertEqual(ruby["status"], "ok")
        self.assertTrue(all(o is None for o in runner.env_overrides))

    def test_invalid_prefixes_never_run_ruby_or_pass(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            good = _make_ruby_prefix(base / "good-prefix-sentinel")
            missing_lib = _make_ruby_prefix(base / "missing-lib")
            (missing_lib / "lib" / "x86_64-linux-gnu" / "libruby-3.2.so.3.2").unlink()
            outside = base / "outside"
            outside.mkdir()
            (outside / "secret").write_text("x", encoding="utf-8")
            escape = _make_ruby_prefix(base / "escape-prefix")
            stdlib = escape / "lib" / "ruby" / "3.2.0"
            stdlib.rmdir()
            stdlib.symlink_to(outside, target_is_directory=True)
            exe_escape = _make_ruby_prefix(base / "exe-escape")
            target = base / "evil-ruby"
            target.write_text("#!/bin/sh\n", encoding="utf-8")
            (exe_escape / "bin" / "ruby3.2").unlink()
            (exe_escape / "bin" / "ruby3.2").symlink_to(target)
            cases = {
                "relative": "relative/prefix",
                "dotdot": str(good) + "/../good-prefix-sentinel",
                "missing_root": str(base / "nope-sentinel"),
                "missing_library": str(missing_lib),
                "symlinked_stdlib_escape": str(escape),
                "symlinked_exe_escape": str(exe_escape),
                "file_not_dir": str(good / "bin" / "ruby3.2"),
            }
            for name, prefix in cases.items():
                with self.subTest(case=name):
                    checks, runner = run_profiles(
                        ["core"], present={"python3", "ruby"},
                        environ={"PYTHONNOUSERSITE": "1"}, ruby_prefix=prefix)
                    ruby = [c for c in checks if c["name"] == "ruby"][0]
                    self.assertEqual(ruby["status"], "failed")
                    self.assertTrue(ruby["detail"].startswith("ruby_prefix"))
                    self.assertFalse(any(Path(a[0]).name in ("ruby", "ruby3.2")
                                         for a in runner.calls))
                    blob = json.dumps(checks)
                    self.assertNotIn("sentinel", blob)
                    self.assertNotIn(prefix, blob)

    def test_other_profiles_do_not_depend_on_ruby_prefix(self):
        checks, runner = run_profiles(["lean"], ruby_prefix="relative/bad")
        self.assertEqual(checks[0]["status"], "ok")
        self.assertTrue(all(o is None for o in runner.env_overrides))

    def test_colon_in_effective_resolved_prefix_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            colon_prefix = _make_ruby_prefix(base / "colon:prefix-sentinel")
            symlink_to_colon = base / "link-to-colon-prefix"
            symlink_to_colon.symlink_to(colon_prefix, target_is_directory=True)
            for name, prefix in (("direct", str(colon_prefix)),
                                 ("resolved_symlink", str(symlink_to_colon))):
                with self.subTest(case=name):
                    checks, runner = run_profiles(
                        ["core"], present={"python3", "ruby"},
                        environ={"PYTHONNOUSERSITE": "1"}, ruby_prefix=prefix)
                    ruby = [c for c in checks if c["name"] == "ruby"][0]
                    self.assertEqual(ruby["status"], "failed")
                    self.assertEqual(ruby["detail"], "ruby_prefix_separator")
                    self.assertFalse(any(Path(a[0]).name in ("ruby", "ruby3.2")
                                         for a in runner.calls))
                    self.assertTrue(all(o is None for o in runner.env_overrides))
                    blob = json.dumps(checks)
                    self.assertNotIn("sentinel", blob)
                    self.assertNotIn("colon:prefix", blob)

    def test_required_prefix_directories_reject_regular_files(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cases = []
            for i, rel in enumerate((
                    Path("lib") / "x86_64-linux-gnu",
                    Path("lib") / "ruby" / "3.2.0",
                    Path("lib") / "x86_64-linux-gnu" / "ruby" / "3.2.0",
                    Path("lib") / "ruby" / "vendor_ruby")):
                root = _make_ruby_prefix(base / f"dir-as-file-{i}")
                target = root / rel
                shutil.rmtree(target)
                target.write_text("not-a-directory", encoding="utf-8")
                cases.append((f"dir-as-file:{rel}", root))
            for i, rel in enumerate((
                    Path("bin") / "ruby3.2",
                    Path("lib") / "x86_64-linux-gnu" / "libruby-3.2.so.3.2")):
                root = _make_ruby_prefix(base / f"file-as-dir-{i}")
                target = root / rel
                target.unlink()
                target.mkdir()
                cases.append((f"file-as-dir:{rel}", root))
            for name, root in cases:
                with self.subTest(case=name):
                    checks, runner = run_profiles(
                        ["core"], present={"python3", "ruby"},
                        environ={"PYTHONNOUSERSITE": "1"},
                        ruby_prefix=str(root))
                    ruby = [c for c in checks if c["name"] == "ruby"][0]
                    self.assertEqual((ruby["status"], ruby["detail"]),
                                     ("failed", "ruby_prefix_missing"))
                    self.assertFalse(any(Path(a[0]).name in ("ruby", "ruby3.2")
                                         for a in runner.calls))
                    self.assertTrue(all(o is None for o in runner.env_overrides))
                    self.assertNotIn(str(root), json.dumps(checks))

    def test_real_runner_injects_override_only_when_wrapped(self):
        runner = M._Runner({"PATH": os.environ.get("PATH", ""),
                            "LD_LIBRARY_PATH": "/evil", "RUBYLIB": "/evil"})
        self.assertNotIn("LD_LIBRARY_PATH", runner.env)
        self.assertNotIn("RUBYLIB", runner.env)
        wrapped = M._EnvOverrideRunner(
            runner, {"LD_LIBRARY_PATH": "/computed", "RUBYLIB": "/computed-ruby"})
        code = "import os,json;print(json.dumps([os.environ.get('LD_LIBRARY_PATH'),os.environ.get('RUBYLIB')]))"
        rc, out, _ = wrapped([sys.executable, "-c", code], timeout=10)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), ["/computed", "/computed-ruby"])
        rc, out, _ = runner([sys.executable, "-c", code], timeout=10)
        self.assertEqual(json.loads(out), [None, None])


class TypstLintTest(unittest.TestCase):
    def _math(self, handler):
        checks, runner = run_profiles(["math"], handler=handler)
        return [c for c in checks if c["name"] == "typst-lint"][0], runner

    def test_version_alone_does_not_pass_when_check_authoring_unsupported(self):
        def h(argv):
            if Path(argv[0]).name == "typst-lint" and "check-authoring" in argv:
                return 2, "", "error: unrecognized subcommand 'check-authoring'"
            return ok_handler()(argv)
        c, _ = self._math(h)
        self.assertEqual((c["status"], c["detail"]), ("failed", "check_authoring_unsupported"))

    def test_invalid_json_contract(self):
        def h(argv):
            if Path(argv[0]).name == "typst-lint" and "check-authoring" in argv:
                return 0, "not json", ""
            return ok_handler()(argv)
        c, _ = self._math(h)
        self.assertEqual(c["detail"], "invalid_json_contract")

    def test_json_without_contract_keys(self):
        def h(argv):
            if Path(argv[0]).name == "typst-lint" and "check-authoring" in argv:
                return 0, json.dumps({"hello": 1}), ""
            return ok_handler()(argv)
        c, _ = self._math(h)
        self.assertEqual(c["detail"], "invalid_json_contract")

    def _contract_handler(self, clean_mut=None, dirty_mut=None, clean_rc=0,
                          dirty_rc=1, raw_clean=None, raw_dirty=None):
        def h(argv):
            if Path(argv[0]).name == "typst-lint" and "check-authoring" in argv:
                fname = Path(argv[argv.index("check-authoring") + 1]).name
                if fname == "clean.typ":
                    if raw_clean is not None:
                        return clean_rc, raw_clean, ""
                    doc = _authoring_doc(fname, True)
                    if clean_mut:
                        clean_mut(doc)
                    return clean_rc, json.dumps(doc), ""
                if raw_dirty is not None:
                    return dirty_rc, raw_dirty, ""
                doc = _authoring_doc(fname, False)
                if dirty_mut:
                    dirty_mut(doc)
                return dirty_rc, json.dumps(doc), ""
            return ok_handler()(argv)
        return h

    def test_probe_uses_measured_cli_and_both_fixtures(self):
        seen = []

        def h(argv):
            if Path(argv[0]).name == "typst-lint" and "check-authoring" in argv:
                fpath = Path(argv[argv.index("check-authoring") + 1])
                seen.append((list(argv), fpath.read_text(encoding="utf-8")))
            return ok_handler()(argv)
        c, _ = self._math(h)
        self.assertEqual(c["status"], "ok")
        self.assertEqual([content for _, content in seen], [CLEAN_TYP, DIRTY_TYP])
        for argv, _content in seen:
            fpath = Path(argv[argv.index("check-authoring") + 1])
            self.assertTrue(fpath.is_absolute())
            self.assertEqual(argv[argv.index("--format") + 1], "json")
            root = Path(argv[argv.index("--root") + 1])
            self.assertTrue(root.is_absolute())
            self.assertEqual(root, fpath.parent)

    def test_clean_contract_mutations_never_pass(self):
        cases = [
            ("schema", lambda d: d.update(schema=2)),
            ("schema_type", lambda d: d.update(schema="1")),
            ("status", lambda d: d.update(status=1)),
            ("status_bool", lambda d: d.update(status=True)),
            ("passed", lambda d: d.update(passed=False)),
            ("passed_int", lambda d: d.update(passed=1)),
            ("pack", lambda d: d.update(pack="other")),
            ("pack_version", lambda d: d.update(pack_version="9.9.9")),
            ("tool_version", lambda d: d.update(tool_version="0.4.0")),
            ("catalog", lambda d: d.update(catalog_sha256="0" * 64)),
            ("checked_files_name", lambda d: d.update(checked_files=["other.typ"])),
            ("checked_files_abs", lambda d: d.update(checked_files=["/tmp/clean.typ"])),
            ("checked_files_extra", lambda d: d.update(checked_files=["clean.typ", "x.typ"])),
            ("checked_files_type", lambda d: d.update(checked_files="clean.typ")),
            ("diagnostics", lambda d: d.update(diagnostics=[{"rule_id": "x"}])),
            ("diagnostics_type", lambda d: d.update(diagnostics={})),
            ("config_failures", lambda d: d.update(configuration_failures=[{}])),
            ("parse_failures", lambda d: d.update(parse_failures=[{}])),
            ("extra_key", lambda d: d.update(hello=1)),
            ("missing_key", lambda d: d.pop("passed")),
            ("missing_enabled_rules", lambda d: d.pop("enabled_rules")),
            ("enabled_rules_wrong", lambda d: d.update(enabled_rules=["authoring.other"])),
            ("enabled_rules_extra", lambda d: d["enabled_rules"].append("authoring.extra")),
            ("enabled_rules_type", lambda d: d.update(enabled_rules="authoring.require-paragraph-tab")),
            ("missing_out_of_scope", lambda d: d.pop("out_of_scope_count")),
            ("out_of_scope_count", lambda d: d.update(out_of_scope_count=1)),
            ("out_of_scope_bool", lambda d: d.update(out_of_scope_count=True)),
            ("missing_scoped_range", lambda d: d.pop("scoped_line_range")),
            ("scoped_range_list", lambda d: d.update(scoped_line_range=[2, 2])),
            ("scoped_range_str", lambda d: d.update(scoped_line_range="2-2")),
            ("missing_suppressed", lambda d: d.pop("suppressed_count")),
            ("suppressed_count", lambda d: d.update(suppressed_count=1)),
            ("suppressed_bool", lambda d: d.update(suppressed_count=False)),
        ]
        for name, mut in cases:
            with self.subTest(case=name):
                c, _ = self._math(self._contract_handler(clean_mut=mut))
                self.assertEqual((c["status"], c["detail"]),
                                 ("failed", "invalid_json_contract"))
        for name, raw in [("empty", ""), ("not_json", "not json"),
                          ("list_doc", "[]"), ("wrong_keys", json.dumps({"hello": 1}))]:
            with self.subTest(case=name):
                c, _ = self._math(self._contract_handler(raw_clean=raw))
                self.assertEqual((c["status"], c["detail"]),
                                 ("failed", "invalid_json_contract"))

    def test_dirty_fixture_must_show_measured_failure(self):
        cases = [
            ("wrong_rule", lambda d: d["diagnostics"][0].update(
                rule_id="authoring.other")),
            ("wrong_path", lambda d: d["diagnostics"][0].update(path="other.typ")),
            ("abs_path", lambda d: d["diagnostics"][0].update(path="/tmp/dirty.typ")),
            ("no_diagnostics", lambda d: d.update(diagnostics=[])),
            ("catalog", lambda d: d.update(catalog_sha256="0" * 64)),
            ("checked_files", lambda d: d.update(checked_files=["clean.typ"])),
            ("passed", lambda d: d.update(passed=True)),
            ("enabled_rules", lambda d: d.update(enabled_rules=[])),
            ("out_of_scope_count", lambda d: d.update(out_of_scope_count=2)),
            ("scoped_line_range", lambda d: d.update(scoped_line_range=[1, 1])),
            ("suppressed_count", lambda d: d.update(suppressed_count=1)),
            ("missing_enabled_rules", lambda d: d.pop("enabled_rules")),
            ("diag_grade", lambda d: d["diagnostics"][0].update(grade="warning")),
            ("diag_line", lambda d: d["diagnostics"][0].update(line=1)),
            ("diag_line_bool", lambda d: d["diagnostics"][0].update(line=True)),
            ("diag_column", lambda d: d["diagnostics"][0].update(column=2)),
            ("diag_no_explanation", lambda d: d["diagnostics"][0].pop("explanation")),
            ("diag_explanation_type", lambda d: d["diagnostics"][0].update(explanation=1)),
            ("diag_explanation_empty", lambda d: d["diagnostics"][0].update(explanation="")),
            ("diag_no_source", lambda d: d["diagnostics"][0].pop("source")),
            ("diag_source_type", lambda d: d["diagnostics"][0].update(source=None)),
            ("diag_extra_key", lambda d: d["diagnostics"][0].update(extra=1)),
            ("diag_extra_diagnostic", lambda d: d["diagnostics"].append(dict(d["diagnostics"][0]))),
        ]
        for name, mut in cases:
            with self.subTest(case=name):
                c, _ = self._math(self._contract_handler(dirty_mut=mut))
                self.assertEqual((c["status"], c["detail"]),
                                 ("failed", "invalid_json_contract"))
        # A dirty fixture that the tool passes (rc=0) is not evidence either.
        c, _ = self._math(self._contract_handler(dirty_rc=0))
        self.assertEqual(c["detail"], "invalid_json_contract")

    def test_check_authoring_timeout_separated(self):
        def h(argv):
            if Path(argv[0]).name == "typst-lint" and "check-authoring" in argv:
                raise subprocess.TimeoutExpired(argv, 10)
            return ok_handler()(argv)
        c, _ = self._math(h)
        self.assertEqual((c["status"], c["detail"]), ("failed", "timeout"))

    def test_wrong_version_never_runs_check_authoring(self):
        def h(argv):
            if Path(argv[0]).name == "typst-lint" and "--version" in argv:
                return 0, "typst-lint 9.9.9\n", ""
            return ok_handler()(argv)
        c, runner = self._math(h)
        self.assertEqual(c["status"], "version_mismatch")
        self.assertFalse(any("check-authoring" in a for a in runner.calls))

    def test_output_overflow_fails_even_with_valid_json_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "typst-lint"
            clean_doc = json.dumps(_authoring_doc("x", True))
            dirty_doc = json.dumps(_authoring_doc("x", False))
            script.write_text(
                f"#!{sys.executable}\n"
                "import json,sys\n"
                "from pathlib import Path\n"
                "argv=sys.argv[1:]\n"
                "if '--version' in argv:\n"
                "    print('typst-lint 0.4.0-rules')\n"
                "    raise SystemExit(0)\n"
                "if 'check-authoring' in argv:\n"
                "    f=Path(argv[argv.index('check-authoring')+1])\n"
                f"    clean=f.read_text(encoding='utf-8')=={CLEAN_TYP!r}\n"
                f"    doc=json.loads({clean_doc!r} if clean else {dirty_doc!r})\n"
                "    doc['checked_files']=[f.name]\n"
                "    if not clean:\n"
                "        doc['diagnostics'][0]['path']=f.name\n"
                "    sys.stdout.write(json.dumps(doc)+' '*70000)\n"
                "    raise SystemExit(0 if clean else 1)\n"
                "raise SystemExit(2)\n",
                encoding="utf-8")
            script.chmod(0o755)
            runner = M._Runner({"PATH": os.environ.get("PATH", "")})
            which = lambda name: str(script) if name == "typst-lint" else None  # noqa: E731
            c = M.check_typst_lint(runner, which, TC)
        self.assertEqual((c["status"], c["detail"]), ("failed", "output_overflow"))


class MathLinterTest(unittest.TestCase):
    def _check(self, handler, lock_kw=None):
        kw = lock_kw or {}
        checks, _ = run_profiles(["math"], handler=handler, **kw)
        return [c for c in checks if c["name"] == "math-agent-linter"][0]

    def test_command_unsupported(self):
        def h(argv):
            if Path(argv[0]).name == "math-agent-linter" and "--help" in argv:
                return 0, "usage only\n", ""
            return ok_handler()(argv)
        c = self._check(h)
        self.assertEqual(c["detail"], "command_unsupported")

    def test_package_version_mismatch(self):
        def h(argv):
            if Path(argv[0]).name == "math-agent-linter" and "--version" in argv:
                return 0, "0.2.0\n", ""
            return ok_handler()(argv)
        c = self._check(h)
        self.assertEqual((c["status"], c["detail"]), ("version_mismatch", "package_version_mismatch"))

    def _lock_kw(self, td):
        lock = Path(td) / "uv.lock"
        lock.write_bytes(b"excerpt-lock")
        return {"lock_path": lock,
                "expected_lock_sha256": hashlib.sha256(b"excerpt-lock").hexdigest()}

    def _excerpt_handler(self, mode, seen=None):
        def h(argv):
            exe = Path(argv[0]).name
            if exe != "math-agent-linter":
                return ok_handler()(argv)
            if "excerpt-heading" in argv:
                if seen is not None:
                    seen.append(list(argv))
                if mode != "supported":
                    return 2, "", "invalid choice: 'excerpt-heading'"
                content = Path(argv[2]).read_text(encoding="utf-8")
                return (0, "", "") if content.startswith("== ") else (2, "", "no heading")
            if "render-excerpt" in argv:
                if seen is not None:
                    seen.append(list(argv))
                if mode != "supported":
                    return 2, "", "invalid choice: 'render-excerpt'"
                target = Path(argv[2])
                if not target.exists():
                    return 2, "", f"Error: target file not found: {target}"
                return 2, "", "must not render in probe"
            if "--help" in argv:
                names = "section-check document-check excerpt-heading render-excerpt"
                if mode == "old":
                    names = "section-check document-check reader-check"
                return 0, names + "\n", ""
            if "--version" in argv:
                return 0, "math-agent-linter 0.1.0\n", ""
            return ok_handler()(argv)
        return h

    def test_require_math_excerpts_supported_actual_commands_pass(self):
        seen = []
        with tempfile.TemporaryDirectory() as td:
            kw = {**self._lock_kw(td), "require_math_excerpts": True}
            c = self._check(self._excerpt_handler("supported", seen), kw)
            pdf = Path(seen[-1][seen[-1].index("--output-pdf") + 1])
            self.assertFalse(pdf.exists())
        self.assertEqual(c["status"], "ok", c)
        self.assertIn("math_excerpts", c["checked"])
        self.assertEqual(c["unverified"], [])
        self.assertTrue(any("excerpt-heading" in a for a in seen))
        self.assertTrue(any("render-excerpt" in a for a in seen))

    def test_require_math_excerpts_old_same_version_binary_fails_as_env_error(self):
        # Same 0.1.0 version and same lock digest pass, but the installed
        # binary lacks the excerpt commands: env failure, not a pass and
        # not a code defect / version mismatch.
        with tempfile.TemporaryDirectory() as td:
            kw = {**self._lock_kw(td), "require_math_excerpts": True}
            c = self._check(self._excerpt_handler("old"), kw)
        self.assertEqual((c["status"], c["detail"]),
                         ("failed", "math_excerpts_unsupported"))
        self.assertIn("package_version", c["checked"])
        self.assertIn("uv_lock", c["checked"])
        self.assertIn("math_excerpts", c["unverified"])

    def test_require_math_excerpts_help_name_only_fails(self):
        with tempfile.TemporaryDirectory() as td:
            kw = {**self._lock_kw(td), "require_math_excerpts": True}
            c = self._check(self._excerpt_handler("help_only"), kw)
        self.assertEqual((c["status"], c["detail"]),
                         ("failed", "math_excerpts_unsupported"))

    def test_require_math_excerpts_render_dispatch_not_help_only(self):
        # excerpt-heading works but render-excerpt is only a help name:
        # actual dispatch (target-not-found rc 2) is required.
        base = self._excerpt_handler("supported")

        def h(argv):
            if "render-excerpt" in argv:
                return 2, "", "invalid choice: 'render-excerpt'"
            return base(argv)
        with tempfile.TemporaryDirectory() as td:
            kw = {**self._lock_kw(td), "require_math_excerpts": True}
            c = self._check(h, kw)
        self.assertEqual(c["detail"], "math_excerpts_unsupported")

    def test_require_math_excerpts_timeout_is_failed_not_pass(self):
        def h(argv):
            if "excerpt-heading" in argv:
                raise subprocess.TimeoutExpired(argv, 10)
            return self._excerpt_handler("supported")(argv)
        with tempfile.TemporaryDirectory() as td:
            kw = {**self._lock_kw(td), "require_math_excerpts": True}
            c = self._check(h, kw)
        self.assertEqual((c["status"], c["detail"]), ("failed", "timeout"))
        self.assertIn("math_excerpts", c["unverified"])

    def test_without_require_math_excerpts_old_binary_unchanged(self):
        # Original criteria preserved: no excerpt requirement by default,
        # and no excerpt probes are issued at all.
        seen = []
        with tempfile.TemporaryDirectory() as td:
            kw = self._lock_kw(td)
            c = self._check(self._excerpt_handler("old", seen), kw)
        self.assertEqual(c["status"], "ok", c)
        self.assertNotIn("math_excerpts", c["checked"])
        self.assertFalse(any("excerpt-heading" in a or "render-excerpt" in a
                             for call in seen for a in call))

    def test_require_math_excerpts_not_forced_on_unrelated_profile(self):
        seen = []
        checks, runner = run_profiles(
            ["lean"], handler=self._excerpt_handler("old", seen),
            require_math_excerpts=True)
        self.assertEqual([c["name"] for c in checks], ["lean"])
        self.assertEqual(checks[0]["status"], "ok")
        self.assertFalse(any("math-agent-linter" in a[0] for a in runner.calls))

    def test_cli_require_math_excerpts_flag(self):
        # Supported binary via the CLI flag (default repo uv.lock digest is
        # the pinned one); old binary is an environment failure (exit 3).
        for mode, want_rc, want_status in (("supported", 0, "ok"),
                                           ("old", 3, "failed")):
            with self.subTest(mode=mode):
                runner = FakeRunner(self._excerpt_handler(mode))
                import io
                from contextlib import redirect_stdout
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = M.main(["--profile", "math", "--require-math-excerpts"],
                                runner=runner, which=which_from(ALL), environ={})
                doc = json.loads(buf.getvalue())
                self.assertEqual(rc, want_rc)
                self.assertEqual(doc["status"], want_status)
                math = [c for c in doc["checks"]
                        if c["name"] == "math-agent-linter"][0]
                if mode == "old":
                    self.assertEqual(math["detail"], "math_excerpts_unsupported")

    def _metadata_check(self, metadata_value, version_output="math-agent-linter 0.1.0\n"):
        # A shebang cannot contain an unescaped space in the interpreter path.
        from runner_test_case import vm_workspace
        with vm_workspace() as td:
            root = Path(td)
            interp = root / "fake-python"
            interp.write_text("", encoding="utf-8")
            exe = root / "math-agent-linter"
            exe.write_text(f"#!{interp}\n", encoding="utf-8")
            lock = root / "uv.lock"
            lock.write_bytes(b"metadata-lock")
            sha = hashlib.sha256(b"metadata-lock").hexdigest()

            def h(argv):
                if argv[0] == str(interp):
                    return 0, json.dumps({"v": metadata_value}), ""
                name = Path(argv[0]).name
                if name == "math-agent-linter" and "--help" in argv:
                    return 0, "section-check document-check\n", ""
                if name == "math-agent-linter" and "--version" in argv:
                    return 0, version_output, ""
                return 1, "", "unexpected"
            runner = FakeRunner(h)
            which = lambda n: str(exe) if n == "math-agent-linter" else None  # noqa: E731
            return M.check_math_linter(runner, which, TC, lock_path=lock,
                                       expected_lock_sha256=sha), runner

    def test_malformed_metadata_version_is_discarded_not_printed(self):
        for bad in (SECRET, f"{SECRET}/0.1.0", "0.1.0-" + SECRET):
            with self.subTest(value=bad):
                c, _ = self._metadata_check(bad)
                blob = json.dumps(c)
                self.assertNotIn(SECRET, blob)
                self.assertEqual(c["status"], "ok")
                self.assertEqual(c["observed"], "0.1.0")

    def test_malformed_metadata_and_unvalidated_version_output_hidden(self):
        c, _ = self._metadata_check(
            SECRET, version_output=f"math-agent-linter {SECRET} 0.1.0-{SECRET}\n")
        self.assertEqual((c["status"], c["detail"]),
                         ("failed", "package_version_unverified"))
        self.assertIsNone(c["observed"])
        self.assertNotIn(SECRET, json.dumps(c))

    def test_valid_metadata_mismatch_reports_observed_version(self):
        c, _ = self._metadata_check("0.2.0", version_output="")
        self.assertEqual((c["status"], c["detail"], c["observed"]),
                         ("version_mismatch", "package_version_mismatch", "0.2.0"))

    def test_lock_missing_and_mismatch_never_pass(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "nope.lock"
            c = self._check(ok_handler(), {"lock_path": missing})
            self.assertEqual((c["status"], c["detail"]), ("failed", "uv_lock_missing"))
            self.assertIn("uv_lock", c["unverified"])
            lock = Path(td) / "uv.lock"
            lock.write_bytes(b"other")
            c = self._check(ok_handler(), {"lock_path": lock,
                                            "expected_lock_sha256": "0" * 64})
            self.assertEqual((c["status"], c["detail"]), ("version_mismatch", "uv_lock_mismatch"))


class DockerTest(unittest.TestCase):
    def _docker(self, handler, **kw):
        checks, runner = run_profiles(["docker"], handler=handler, **kw)
        return checks[0], runner

    def test_ok_uses_hardened_flags_and_ro_bind(self):
        c, runner = self._docker(ok_handler(), uid=1000, gid=1000)
        self.assertEqual(c["status"], "ok")
        run_argv = [a for a in runner.calls if "run" in a][0]
        for flag in ("--pull=never", "--network", "none", "--read-only",
                     "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                     "--user", "1000:1000"):
            self.assertIn(flag, run_argv)
        bind = run_argv[run_argv.index("-v") + 1]
        self.assertTrue(bind.endswith(":/input:ro"))
        self.assertNotIn("--privileged", run_argv)

    def _assert_cleanup_for_run(self, runner):
        run_calls = [a for a in runner.calls if len(a) > 1 and a[1] == "run"]
        self.assertEqual(len(run_calls), 1)
        run_argv = run_calls[0]
        self.assertIn("--rm", run_argv)
        name = run_argv[run_argv.index("--name") + 1]
        self.assertTrue(name.startswith("omb-vm-env-"))
        cleanups = [a for a in runner.calls
                    if len(a) >= 4 and a[1:4] == ["rm", "-f", name]]
        self.assertEqual(len(cleanups), 1)
        idx = runner.calls.index(cleanups[0])
        self.assertGreater(runner.timeouts[idx], 0)
        self.assertLessEqual(runner.timeouts[idx], M.DOCKER_CLEANUP_TIMEOUT)
        return name

    def test_success_adds_rm_unique_name_and_bounded_cleanup(self):
        c, runner = self._docker(ok_handler(), uid=1000, gid=1000)
        self.assertEqual(c["status"], "ok")
        self._assert_cleanup_for_run(runner)

    def test_cleanup_runs_after_run_error_and_timeout(self):
        def fail(argv):
            if len(argv) > 1 and argv[1] == "run":
                return 1, "", "probe failed"
            return ok_handler()(argv)
        c, runner = self._docker(fail, uid=1000, gid=1000)
        self.assertEqual((c["status"], c["detail"]), ("failed", "exec_failed"))
        self._assert_cleanup_for_run(runner)

        def hang(argv):
            if len(argv) > 1 and argv[1] == "run":
                raise subprocess.TimeoutExpired(argv, 30)
            return ok_handler()(argv)
        c, runner = self._docker(hang, uid=1000, gid=1000)
        self.assertEqual((c["status"], c["detail"]), ("failed", "timeout"))
        self._assert_cleanup_for_run(runner)

    def test_cleanup_timeout_is_bounded_and_does_not_mask_result(self):
        def slow_cleanup(argv):
            if len(argv) > 1 and argv[1] == "rm":
                raise subprocess.TimeoutExpired(argv, 10)
            return ok_handler()(argv)
        c, runner = self._docker(slow_cleanup, uid=1000, gid=1000)
        self.assertEqual(c["status"], "ok")
        self._assert_cleanup_for_run(runner)

    def test_daemon_permission_and_image_missing_distinguished(self):
        def daemon(argv):
            if "info" in argv:
                return 1, "", "Cannot connect to the Docker daemon"
            return ok_handler()(argv)
        c, _ = self._docker(daemon)
        self.assertEqual((c["status"], c["detail"]), ("missing", "daemon_unavailable"))

        def perm(argv):
            if "info" in argv:
                return 1, "", "permission denied while trying to connect"
            return ok_handler()(argv)
        c, _ = self._docker(perm)
        self.assertEqual(c["detail"], "permission_denied")

        def img(argv):
            if "inspect" in argv:
                return 1, "", "No such image"
            return ok_handler()(argv)
        c, _ = self._docker(img)
        self.assertEqual((c["status"], c["detail"]), ("missing", "image_missing"))

    def test_uid_mismatch(self):
        def h(argv):
            if "run" in argv:
                return 0, json.dumps({"uid": 0, "gid": 1000, "marker": True}), ""
            return ok_handler()(argv)
        c, _ = self._docker(h, uid=1000, gid=1000)
        self.assertEqual(c["detail"], "uid_gid_mismatch")

    def test_missing_docker_executable(self):
        c, _ = self._docker(ok_handler(), present=set())
        # present kw is consumed by run_profiles? verify via direct call instead
        self.assertEqual(c["status"], "missing")


class ChildEnvTest(unittest.TestCase):
    def test_gate_timeout_leak_value_not_exposed(self):
        env = {"OMB_RUNNER_GATE_TIMEOUT_SEC": "2600", "PATH": FAKE_PATH,
               "OMB_API_TOKEN": SECRET}
        checks, _ = run_profiles(["core"], environ=env)
        blob = json.dumps(checks)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn(FAKE_PATH, blob)
        ce = [c for c in checks if c["name"] == "child-env"][0]
        self.assertEqual(ce["status"], "failed")

    def test_memory_protection_vars_preserved_not_flagged(self):
        env = {"OMB_MAX_SUBPROCESS_RSS_MB": "8192", "PYTHONNOUSERSITE": "1",
               "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB": "3072", "PATH": FAKE_PATH}
        checks, _ = run_profiles(["core"], environ=env)
        ce = [c for c in checks if c["name"] == "child-env"][0]
        self.assertEqual(ce["status"], "ok")

    def test_python_env_leak(self):
        checks, _ = run_profiles(["core"], environ={"PYTHONPATH": "/x", "PATH": FAKE_PATH})
        ce = [c for c in checks if c["name"] == "child-env"][0]
        self.assertEqual(ce["detail"], "python_env_leak")

    def test_clean_env_is_allowlist_only(self):
        src = {
            "PATH": FAKE_PATH, "HOME": "/home/x", "LANG": "C.UTF-8", "TMPDIR": "/tmp",
            "OMB_MAX_SUBPROCESS_RSS_MB": "8192", "OMB_SUBPROCESS_NICE": "10",
            "GITHUB_TOKEN": SECRET, "GH_TOKEN": SECRET, "OPENAI_API_KEY": SECRET,
            "ANTHROPIC_API_KEY": SECRET, "AWS_SECRET_ACCESS_KEY": SECRET,
            "DATABASE_URL": SECRET, "FOO_TOKEN": SECRET, "OMB_API_TOKEN": SECRET,
            "OMB_RUNNER_DB": SECRET, "OMB_SLOT_X": SECRET, "MY_TIMEOUT": SECRET,
            "PYTHONPATH": "/x", "RUBYOPT": "-r/x", "RUBYLIB": "/x",
            "LD_PRELOAD": "/x.so", "NODE_OPTIONS": "--require /x",
        }
        cleaned = M._clean_env(src)
        for k in ("GITHUB_TOKEN", "GH_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                  "AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "FOO_TOKEN",
                  "OMB_API_TOKEN", "OMB_RUNNER_DB", "OMB_SLOT_X", "MY_TIMEOUT",
                  "PYTHONPATH", "RUBYOPT", "RUBYLIB", "LD_PRELOAD", "NODE_OPTIONS"):
            self.assertNotIn(k, cleaned)
        self.assertNotIn(SECRET, json.dumps(cleaned))
        self.assertEqual(cleaned["PATH"], FAKE_PATH)
        self.assertEqual(cleaned["OMB_MAX_SUBPROCESS_RSS_MB"], "8192")
        self.assertEqual(cleaned["PYTHONNOUSERSITE"], "1")
        self.assertEqual(cleaned["PYTHONDONTWRITEBYTECODE"], "1")

    def test_child_env_flags_non_omb_secrets(self):
        for key in ("GITHUB_TOKEN", "GH_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                    "AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "CUSTOM_TOKEN",
                    "OMB_RUNNER_DB", "SOME_SLOT"):
            with self.subTest(key=key):
                env = {"PYTHONNOUSERSITE": "1", key: SECRET, "PATH": FAKE_PATH}
                checks, _ = run_profiles(["core"], environ=env)
                blob = json.dumps(checks)
                self.assertNotIn(SECRET, blob)
                ce = [c for c in checks if c["name"] == "child-env"][0]
                self.assertEqual(ce["status"], "failed")
                self.assertIn("leak", ce["detail"])

    def test_child_env_reports_all_leak_categories(self):
        env = {"PYTHONPATH": "/x", "GITHUB_TOKEN": SECRET, "OMB_API_TOKEN": SECRET,
               "OMB_RUNNER_GATE_TIMEOUT_SEC": "2600", "PATH": FAKE_PATH}
        checks, _ = run_profiles(["core"], environ=env)
        ce = [c for c in checks if c["name"] == "child-env"][0]
        for category in ("python_env_leak", "sensitive_env_leak",
                         "omb_sensitive_leak", "gate_timeout_leak"):
            self.assertIn(category, ce["detail"])

    def test_child_env_requires_user_site_disabled(self):
        for env in ({"PATH": FAKE_PATH},
                    {"PATH": FAKE_PATH, "PYTHONNOUSERSITE": "0"},
                    {"PATH": FAKE_PATH, "PYTHONUSERBASE": "/x",
                     "PYTHONNOUSERSITE": "1"}):
            checks, _ = run_profiles(["core"], environ=env)
            ce = [c for c in checks if c["name"] == "child-env"][0]
            self.assertEqual(ce["status"], "failed")
            self.assertIn("python_env_leak", ce["detail"])
        checks, _ = run_profiles(
            ["core"], environ={"PATH": FAKE_PATH, "PYTHONNOUSERSITE": "1"})
        ce = [c for c in checks if c["name"] == "child-env"][0]
        self.assertEqual(ce["status"], "ok")

    def test_loader_env_leak_flagged_without_values(self):
        for key in ("LD_LIBRARY_PATH", "LD_PRELOAD", "RUBYLIB", "RUBYOPT"):
            with self.subTest(key=key):
                env = {"PYTHONNOUSERSITE": "1", key: SECRET, "PATH": FAKE_PATH}
                checks, _ = run_profiles(["core"], environ=env)
                blob = json.dumps(checks)
                self.assertNotIn(SECRET, blob)
                self.assertNotIn(FAKE_PATH, blob)
                ce = [c for c in checks if c["name"] == "child-env"][0]
                self.assertEqual(ce["status"], "failed")
                self.assertIn("loader_env_leak", ce["detail"])

    def test_memory_keys_exact_only_token_not_exempt(self):
        env = {"PATH": FAKE_PATH, "PYTHONNOUSERSITE": "1",
               "OMB_MAX_SUBPROCESS_RSS_MB": "8192", "OMB_SUBPROCESS_NICE": "10",
               "OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE": "1",
               "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB": "3072",
               "OMB_MAX_TOKEN": SECRET}
        checks, _ = run_profiles(["core"], environ=env)
        ce = [c for c in checks if c["name"] == "child-env"][0]
        self.assertEqual(ce["status"], "failed")
        self.assertIn("omb_sensitive_leak", ce["detail"])


class ProfileSelectionTest(unittest.TestCase):
    def test_only_requested_profile_required(self):
        checks, _ = run_profiles(["lean"], present=set())
        self.assertEqual([c["name"] for c in checks], ["lean"])

    def test_relative_tool_path_is_not_trusted(self):
        runner = FakeRunner(ok_handler())
        checks = M.run_diagnostics(["lean"], TC, runner=runner,
                                   which=lambda n: "lean", environ={})
        self.assertEqual(checks[0]["status"], "missing")
        self.assertEqual(runner.calls, [])

    def test_no_secret_in_any_output(self):
        def h(argv):
            return 1, "", SECRET
        checks, _ = run_profiles(["core"], handler=h, environ={"PATH": FAKE_PATH})
        self.assertNotIn(SECRET, json.dumps(checks))
        self.assertNotIn(FAKE_PATH, json.dumps(checks))


class CliTest(unittest.TestCase):
    def run_cli(self, *args, env=None):
        e = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")}
        if env:
            e.update(env)
        return subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *args],
                              capture_output=True, text=True, env=e, timeout=60)

    def test_bogus_profile_is_code_defect_single_json(self):
        r = self.run_cli("--profile", "bogus")
        self.assertEqual(r.returncode, 4)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        doc = json.loads(r.stdout)
        self.assertEqual(doc["status"], "code_defect")
        self.assertFalse(doc["ok"])

    def test_ruby_prefix_without_value_is_code_defect(self):
        r = self.run_cli("--profile", "core", "--ruby-prefix")
        self.assertEqual(r.returncode, 4)
        self.assertEqual(json.loads(r.stdout)["status"], "code_defect")

    def test_ruby_prefix_missing_dir_fails_ruby_without_printing_path(self):
        r = self.run_cli("--profile", "core",
                         "--ruby-prefix", "/sentinel-no-such-ruby-prefix")
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        doc = json.loads(r.stdout)
        ruby = [c for c in doc["checks"] if c["name"] == "ruby"][0]
        self.assertEqual(ruby["status"], "failed")
        self.assertTrue(ruby["detail"].startswith("ruby_prefix"))
        self.assertNotIn("sentinel-no-such-ruby-prefix", r.stdout)
        self.assertFalse(doc["ok"])

    def test_missing_toolchain_is_code_defect(self):
        r = self.run_cli("--toolchain", "/nonexistent/VM_TOOLCHAIN.json")
        self.assertEqual(r.returncode, 4)
        self.assertEqual(json.loads(r.stdout)["status"], "code_defect")

    def test_default_profile_excludes_docker(self):
        r = self.run_cli()
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        doc = json.loads(r.stdout)
        self.assertEqual(doc["profiles"], ["core", "lean", "math"])
        self.assertNotIn("docker", [c["name"] for c in doc["checks"]])

    def test_lean_profile_single_json_no_secret(self):
        r = self.run_cli("--profile", "lean", env={"OMB_API_TOKEN": SECRET})
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        doc = json.loads(r.stdout)
        self.assertIn(doc["status"], ("ok", "missing", "version_mismatch", "failed"))
        self.assertEqual([c["name"] for c in doc["checks"]], ["lean"])
        self.assertNotIn(SECRET, r.stdout)
        self.assertNotIn(r.stderr, (SECRET,))


if __name__ == "__main__":
    unittest.main()
