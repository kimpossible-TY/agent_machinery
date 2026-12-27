import copy
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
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

    def __call__(self, argv, timeout=10.0):
        self.calls.append(list(argv))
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
            "rule_id": "authoring.require-paragraph-tab", "path": filename}],
        "configuration_failures": [],
        "parse_failures": [],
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
        if exe == "ruby" and "--version" in argv:
            return 0, "ruby 3.2.3p270 (2023-12-25) [x86_64-linux]\n", ""
        if exe == "ruby":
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

    def test_real_runner_caps_output_and_enforces_timeout(self):
        runner = M._Runner({"PATH": os.environ.get("PATH", "")})
        rc, out, _err = runner([sys.executable, "-c", "print('x' * 200000)"], timeout=10)
        self.assertEqual(rc, 0)
        self.assertLessEqual(len(out), 65536)
        with self.assertRaises(subprocess.TimeoutExpired):
            runner([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.2)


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
