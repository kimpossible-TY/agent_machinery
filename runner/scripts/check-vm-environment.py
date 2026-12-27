"""Standalone Linux VM tool-environment diagnostic (stdlib only, read-only).

Run manually from a *trusted* checkout before invoking any model. It never
installs, syncs, or executes code supplied by the target PR: it only probes
already-installed tools, prints one non-sensitive JSON line to stdout, and
exits 0=ok, 1=missing, 2=version mismatch, 3=check failed, 4=code defect.
Unverifiable or missing items never pass. See runner/VM_ENVIRONMENT.md.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Pinned values (VM_TOOLCHAIN.json must match these exactly; see validation).
PINNED = {
    "python": "3.12.3",
    "ruby": "3.2.3",
    "lean": "4.24.0",
    "lean_release": "leanprover/lean4:v4.24.0",
    "typst": "0.15.1",
    "typst_lint": "0.4.0-rules",
    "math_linter": "0.1.0",
    "math_lock_sha256": "6153aaebe082df5323e50864d5067bb7b9c6b9f5214564619abd290fe2705c7f",
    "docker_image": "python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149",
}
PROFILES = {
    "core": ["python", "ruby", "child-env"],
    "lean": ["lean"],
    "math": ["typst", "typst-lint", "math-agent-linter"],
    "docker": ["docker"],
}
ALL_CHECKS = ["python", "ruby", "lean", "typst", "typst-lint",
              "math-agent-linter", "docker", "child-env"]
EXIT = {"ok": 0, "missing": 1, "version_mismatch": 2, "failed": 3, "code_defect": 4}
# Runner memory-protection keys are preserved and never flagged by child-env.
_MEMORY_MARKERS = ("MAX_", "MEM", "RSS", "NICE", "BLOCK_ON", "THROTTL")
_SENSITIVE_MARKERS = ("TIMEOUT", "_DB", "SLOT", "AUTH", "TOKEN", "SECRET",
                      "PASSWORD", "CREDENTIAL", "API_KEY")
DOCKER_MARKER = "omb-vm-environment-marker-v1\n"
DEFAULT_TIMEOUT = 10.0
DOCKER_TIMEOUT = 30.0


class ToolchainError(ValueError):
    """Raised when VM_TOOLCHAIN.json does not match the strict pinned format."""


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def validate_toolchain(data):
    """Strictly validate the parsed toolchain object or raise ToolchainError."""
    def fail(msg):
        raise ToolchainError(msg)

    if not isinstance(data, dict) or set(data) != {"schema", "tools", "profiles"}:
        fail("top-level keys must be exactly schema/tools/profiles")
    if not _is_int(data["schema"]) or data["schema"] != 1:
        fail("schema must be integer 1")
    tools = data["tools"]
    if not isinstance(tools, dict) or set(tools) != {
            "python", "ruby", "lean", "typst", "typst-lint", "math-agent-linter", "docker"}:
        fail("tools keys mismatch")
    ver_re = re.compile(r"^\d+\.\d+\.\d+$")

    def ver(name, key="version", extra_keys=()):
        t = tools[name]
        if not isinstance(t, dict) or set(t) != {key, *extra_keys} | {"version"}:
            fail(f"{name}: unexpected keys")
        v = t["version"]
        if not isinstance(v, str) or not ver_re.match(v):
            fail(f"{name}: bad version format")
        return v

    if ver("python") != PINNED["python"]:
        fail("python: version is not the pinned value")
    if ver("ruby") != PINNED["ruby"]:
        fail("ruby: version is not the pinned value")
    if ver("lean", extra_keys=("release",)) != PINNED["lean"]:
        fail("lean: version is not the pinned value")
    if tools["lean"]["release"] != PINNED["lean_release"]:
        fail("lean: release is not the pinned value")
    if ver("typst") != PINNED["typst"]:
        fail("typst: version is not the pinned value")
    tl = tools["typst-lint"]
    if not isinstance(tl, dict) or set(tl) != {"version"} \
            or tl["version"] != PINNED["typst_lint"]:
        fail("typst-lint: version is not the pinned value")
    if ver("math-agent-linter", extra_keys=("uv_lock_sha256",)) != PINNED["math_linter"]:
        fail("math-agent-linter: version is not the pinned value")
    sha = tools["math-agent-linter"]["uv_lock_sha256"]
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha) \
            or sha != PINNED["math_lock_sha256"]:
        fail("math-agent-linter: uv_lock_sha256 is not the pinned digest")
    img = tools["docker"]
    if not isinstance(img, dict) or set(img) != {"image"} \
            or not isinstance(img["image"], str) \
            or not re.fullmatch(r"python@sha256:[0-9a-f]{64}", img["image"]) \
            or img["image"] != PINNED["docker_image"]:
        fail("docker: image is not the pinned digest")
    profiles = data["profiles"]
    if not isinstance(profiles, dict) or set(profiles) != set(PROFILES):
        fail("profiles keys mismatch")
    for name, want in PROFILES.items():
        got = profiles[name]
        if not isinstance(got, list) or not all(isinstance(x, str) for x in got) \
                or len(got) != len(set(got)) or set(got) != set(want):
            fail(f"profile {name}: entries mismatch")
    return data


def load_toolchain(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToolchainError(f"unreadable toolchain: {type(exc).__name__}") from exc
    return validate_toolchain(data)


def _check(name, status, detail, expected=None, observed=None, checked=(), unverified=()):
    return {"name": name, "status": status, "detail": detail,
            "expected": expected, "observed": observed,
            "checked": list(checked), "unverified": list(unverified)}


def _clean_env(environ):
    """Probe-child env: drop sensitive/timeout and PYTHON* leaks, never printed."""
    out = {}
    for k, v in environ.items():
        if k.startswith("PYTHON"):
            continue
        if k.startswith("OMB_") and any(m in k for m in _SENSITIVE_MARKERS):
            continue
        out[k] = v
    out["PYTHONNOUSERSITE"] = "1"
    out["PYTHONDONTWRITEBYTECODE"] = "1"
    return out


class _Runner:
    """Probe boundary. Tests inject a double with the same (argv, timeout) call."""

    def __init__(self, environ):
        self.env = _clean_env(environ)

    def __call__(self, argv, timeout=DEFAULT_TIMEOUT):
        p = subprocess.run([str(a) for a in argv], capture_output=True, text=True,
                           timeout=timeout, env=self.env, stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout[:65536], p.stderr[:65536]


def _run(runner, argv, timeout=DEFAULT_TIMEOUT):
    """Return (rc, out, err) or ('timeout'|'os_error', '', '')."""
    try:
        rc, out, err = runner([str(a) for a in argv], timeout)
        return rc, out or "", err or ""
    except subprocess.TimeoutExpired:
        return "timeout", "", ""
    except (FileNotFoundError, PermissionError, OSError):
        return "os_error", "", ""


def _version_of(text, pattern):
    m = re.search(pattern, text or "")
    return m.group(1) if m else None


def _simple_version_check(name, exe_name, pattern, expected, runner, which):
    exe = which(exe_name)
    if not exe:
        return _check(name, "missing", "not_found", expected, None,
                      unverified=["version"])
    rc, out, err = _run(runner, [exe, "--version"])
    if rc == "timeout":
        return _check(name, "failed", "timeout", expected, None, unverified=["version"])
    if rc == "os_error" or rc != 0:
        return _check(name, "failed", "exec_failed", expected, None, unverified=["version"])
    got = _version_of(out + err, pattern)
    if got is None:
        return _check(name, "failed", "version_unparseable", expected, None,
                      unverified=["version"])
    if got != expected:
        return _check(name, "version_mismatch", "version_mismatch", expected, got,
                      checked=["exists"])
    return _check(name, "ok", "ok", expected, got, checked=["exists", "version"])


def check_python(runner, which, tc):
    exe = which("python3")
    exp = tc["tools"]["python"]["version"]
    if not exe:
        return _check("python", "missing", "not_found", exp, None,
                      unverified=["version", "user_site_isolation"])
    rc, out, err = _run(runner, [exe, "--version"])
    if rc == "timeout":
        return _check("python", "failed", "timeout", exp, None, unverified=["version"])
    if rc != 0:
        return _check("python", "failed", "exec_failed", exp, None, unverified=["version"])
    got = _version_of(out + err, r"Python (\d+\.\d+\.\d+)")
    if got is None:
        return _check("python", "failed", "version_unparseable", exp, None)
    if got != exp:
        return _check("python", "version_mismatch", "version_mismatch", exp, got,
                      checked=["exists"])
    snippet = ("import json,sysconfig;"
               "print(json.dumps({'user_site': bool(sysconfig.get_config_var('ENABLE_USER_SITE'))}))")
    rc, out, err = _run(runner, [exe, "-I", "-B", "-c", snippet])
    if rc == "timeout":
        return _check("python", "failed", "timeout", exp, got, unverified=["user_site_isolation"])
    try:
        info = json.loads(out)
    except (ValueError, TypeError):
        info = None
    if rc != 0 or not isinstance(info, dict) or "user_site" not in info:
        return _check("python", "failed", "user_site_unverifiable", exp, got,
                      checked=["version"], unverified=["user_site_isolation"])
    if info["user_site"]:
        return _check("python", "failed", "user_site_enabled", exp, got,
                      checked=["version"], unverified=["user_site_isolation"])
    return _check("python", "ok", "ok", exp, got,
                  checked=["exists", "version", "user_site_isolation"])


def check_ruby(runner, which, tc):
    exe = which("ruby")
    exp = tc["tools"]["ruby"]["version"]
    if not exe:
        return _check("ruby", "missing", "not_found", exp, None,
                      unverified=["version", "json_yaml_load"])
    rc, out, err = _run(runner, [exe, "--version"])
    if rc == "timeout":
        return _check("ruby", "failed", "timeout", exp, None, unverified=["version"])
    if rc != 0:
        return _check("ruby", "failed", "exec_failed", exp, None, unverified=["version"])
    got = _version_of(out + err, r"ruby (\d+\.\d+\.\d+)")
    if got is None:
        return _check("ruby", "failed", "version_unparseable", exp, None)
    if got != exp:
        return _check("ruby", "version_mismatch", "version_mismatch", exp, got,
                      checked=["exists"])
    snippet = "require 'json'; require 'yaml'; print JSON.generate({'ok'=>true,'yaml'=>YAML.load('a: 1')})"
    rc, out, err = _run(runner, [exe, "-rjson", "-ryaml", "-e", snippet])
    if rc == "timeout":
        return _check("ruby", "failed", "timeout", exp, got, unverified=["json_yaml_load"])
    try:
        info = json.loads(out)
    except (ValueError, TypeError):
        info = None
    if rc != 0 or not isinstance(info, dict) or info.get("ok") is not True \
            or info.get("yaml") != {"a": 1}:
        return _check("ruby", "failed", "stdlib_load_failed", exp, got,
                      checked=["version"], unverified=["json_yaml_load"])
    return _check("ruby", "ok", "ok", exp, got,
                  checked=["exists", "version", "json_yaml_load"])


def check_typst_lint(runner, which, tc):
    exe = which("typst-lint")
    exp = tc["tools"]["typst-lint"]["version"]
    base = _simple_version_check("typst-lint", "typst-lint",
                                 r"(\d+\.\d+\.\d+(?:-[A-Za-z0-9]+)?)", exp, runner, which)
    if base["status"] != "ok":
        base["unverified"] = sorted(set(base["unverified"]) |
                                    {"check_authoring", "json_contract"})
        return base
    with tempfile.TemporaryDirectory(prefix="omb-vm-env-") as td:
        root = Path(td)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        fixture = root / "fixture.typ"
        fixture.write_text("= 점검 제목\n본문 문장입니다.\n", encoding="utf-8")
        rc, out, err = _run(runner, [exe, "check-authoring", str(fixture)])
    combined = (out + err).lower()
    if rc == "timeout":
        return _check("typst-lint", "failed", "timeout", exp, base["observed"],
                      checked=["version"], unverified=["check_authoring", "json_contract"])
    if rc == "os_error":
        return _check("typst-lint", "failed", "exec_failed", exp, base["observed"],
                      checked=["version"], unverified=["check_authoring", "json_contract"])
    if rc != 0 and any(s in combined for s in
                       ("unknown", "unrecognized", "unexpected argument", "no such", "invalid choice")):
        return _check("typst-lint", "failed", "check_authoring_unsupported", exp,
                      base["observed"], checked=["version"],
                      unverified=["check_authoring", "json_contract"])
    try:
        doc = json.loads(out)
    except (ValueError, TypeError):
        return _check("typst-lint", "failed", "invalid_json_contract", exp,
                      base["observed"], checked=["version", "check_authoring"],
                      unverified=["json_contract"])
    keys = {"diagnostics", "findings", "results", "files", "passed", "ok",
            "status", "errors", "messages"}
    valid = isinstance(doc, list) or (isinstance(doc, dict) and bool(set(doc) & keys))
    if not valid:
        return _check("typst-lint", "failed", "invalid_json_contract", exp,
                      base["observed"], checked=["version", "check_authoring"],
                      unverified=["json_contract"])
    if rc != 0:
        return _check("typst-lint", "failed", "check_authoring_failed", exp,
                      base["observed"], checked=["version"])
    return _check("typst-lint", "ok", "ok", exp, base["observed"],
                  checked=["exists", "version", "check_authoring", "json_contract"])


def _shebang_python(exe):
    try:
        first = Path(exe).read_text(encoding="utf-8", errors="ignore").splitlines()[0]
    except (OSError, IndexError):
        return None
    if not first.startswith("#!"):
        return None
    parts = first[2:].strip().split()
    if not parts:
        return None
    cand = parts[0]
    if cand.endswith("env") and len(parts) > 1:
        cand = parts[1]
    return cand if "python" in Path(cand).name else None


def check_math_linter(runner, which, tc, lock_path=None, expected_lock_sha256=None):
    name = "math-agent-linter"
    exp = tc["tools"][name]["version"]
    want_sha = expected_lock_sha256 or tc["tools"][name]["uv_lock_sha256"]
    exe = which("math-agent-linter")
    if not exe:
        return _check(name, "missing", "not_found", exp, None,
                      unverified=["package_version", "commands", "uv_lock"])
    rc, out, err = _run(runner, [exe, "--help"])
    if rc == "timeout":
        return _check(name, "failed", "timeout", exp, None, unverified=["commands"])
    if rc != 0 or "document-check" not in (out + err) or "section-check" not in (out + err):
        return _check(name, "failed", "command_unsupported", exp, None,
                      checked=["exists"], unverified=["package_version", "uv_lock"])
    # Package version without network/model: installed env metadata, or --version.
    got = None
    interp = _shebang_python(exe)
    if interp:
        snippet = ("import json,importlib.metadata;"
                   "print(json.dumps({'v': importlib.metadata.version('math-agent-linter')}))")
        rc2, out2, _ = _run(runner, [interp, "-I", "-B", "-c", snippet])
        if rc2 == 0:
            try:
                got = json.loads(out2).get("v")
            except (ValueError, TypeError, AttributeError):
                got = None
    if got is None:
        rc3, out3, err3 = _run(runner, [exe, "--version"])
        got = _version_of(out3 + err3, r"(\d+\.\d+\.\d+)") if rc3 == 0 else None
    if got is None:
        return _check(name, "failed", "package_version_unverified", exp, None,
                      checked=["exists", "commands"], unverified=["package_version", "uv_lock"])
    if got != exp:
        return _check(name, "version_mismatch", "package_version_mismatch", exp, got,
                      checked=["exists", "commands"])
    if lock_path is None:
        lock_path = Path(__file__).resolve().parents[2] / "linters" / "math-agent-linter" / "uv.lock"
    try:
        digest = hashlib.sha256(Path(lock_path).read_bytes()).hexdigest()
    except OSError:
        return _check(name, "failed", "uv_lock_missing", exp, got,
                      checked=["exists", "commands", "package_version"],
                      unverified=["uv_lock"])
    if digest != want_sha:
        return _check(name, "version_mismatch", "uv_lock_mismatch", exp, got,
                      checked=["exists", "commands", "package_version"])
    return _check(name, "ok", "ok", exp, got,
                  checked=["exists", "commands", "package_version", "uv_lock"])


def check_docker(runner, which, tc, uid=None, gid=None):
    image = tc["tools"]["docker"]["image"]
    exe = which("docker")
    if not exe:
        return _check("docker", "missing", "not_found", image, None,
                      unverified=["daemon", "image", "marker_read"])
    uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
    gid = os.getgid() if gid is None and hasattr(os, "getgid") else gid
    rc, out, err = _run(runner, [exe, "info", "--format", "{{.ServerVersion}}"])
    if rc == "timeout":
        return _check("docker", "failed", "timeout", image, None, unverified=["daemon"])
    low = (out + err).lower()
    if rc != 0:
        if "permission denied" in low:
            detail = "permission_denied"
        elif "cannot connect" in low or "daemon" in low or "connection refused" in low:
            detail = "daemon_unavailable"
        else:
            detail = "daemon_unavailable"
        return _check("docker", "missing", detail, image, None,
                      checked=["exists"], unverified=["daemon", "image", "marker_read"])
    rc, out, err = _run(runner, [exe, "image", "inspect", image])
    if rc == "timeout":
        return _check("docker", "failed", "timeout", image, None, unverified=["image"])
    if rc != 0:
        return _check("docker", "missing", "image_missing", image, None,
                      checked=["exists", "daemon"], unverified=["image", "marker_read"])
    snippet = ("import json,os;"
               "d=open('/input/marker.txt',encoding='utf-8').read();"
               f"print(json.dumps({{'uid':os.getuid(),'gid':os.getgid(),"
               f"'marker': d=={DOCKER_MARKER!r}}}))")
    with tempfile.TemporaryDirectory(prefix="omb-vm-env-") as td:
        root = Path(td)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        (root / "marker.txt").write_text(DOCKER_MARKER, encoding="utf-8")
        argv = [exe, "run", "--pull=never", "--network", "none", "--read-only",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--user", f"{uid}:{gid}", "-v", f"{root}:/input:ro",
                image, "python3", "-I", "-B", "-c", snippet]
        rc, out, err = _run(runner, argv, timeout=DOCKER_TIMEOUT)
    if rc == "timeout":
        return _check("docker", "failed", "timeout", image, None,
                      checked=["exists", "daemon", "image"], unverified=["marker_read"])
    if rc != 0:
        return _check("docker", "failed", "exec_failed", image, None,
                      checked=["exists", "daemon", "image"], unverified=["marker_read"])
    try:
        info = json.loads(out)
    except (ValueError, TypeError):
        info = None
    if not isinstance(info, dict):
        return _check("docker", "failed", "invalid_json_contract", image, None,
                      checked=["exists", "daemon", "image"], unverified=["marker_read"])
    if info.get("uid") != uid or info.get("gid") != gid:
        return _check("docker", "failed", "uid_gid_mismatch", image, None,
                      checked=["exists", "daemon", "image"])
    if info.get("marker") is not True:
        return _check("docker", "failed", "marker_mismatch", image, None,
                      checked=["exists", "daemon", "image"])
    return _check("docker", "ok", "ok", image, "pinned",
                  checked=["exists", "daemon", "image", "marker_read"])


def check_child_env(environ):
    leaks = []
    for k in sorted(environ):
        if any(m in k for m in _MEMORY_MARKERS) and k.startswith("OMB_"):
            continue
        if k in ("PYTHONPATH", "PYTHONUSERBASE", "PYTHONHOME") \
                or (k == "PYTHONNOUSERSITE" and environ[k] not in ("1", "true", "True")):
            leaks.append("python_env_leak")
        elif k == "OMB_RUNNER_GATE_TIMEOUT_SEC" and environ[k] != "600":
            leaks.append("gate_timeout_leak")
        elif k.startswith("OMB_") and any(m in k for m in _SENSITIVE_MARKERS):
            leaks.append("omb_sensitive_leak")
    if leaks:
        return _check("child-env", "failed", leaks[0], None, None,
                      checked=["env_key_names_only"], unverified=[])
    return _check("child-env", "ok", "ok", None, None,
                  checked=["timeout_db_slot_auth_absent", "python_env_absent"])


def run_diagnostics(profiles, tc, runner=None, which=None, environ=None,
                    lock_path=None, expected_lock_sha256=None, uid=None, gid=None):
    environ = dict(os.environ if environ is None else environ)
    runner = runner or _Runner(environ)
    if which is None:
        path = environ.get("PATH")
        which = lambda n: shutil.which(n, path=path)  # noqa: E731
    wanted = []
    for p in profiles:
        for c in PROFILES[p]:
            if c not in wanted:
                wanted.append(c)
    checks = []
    for name in ALL_CHECKS:
        if name not in wanted:
            continue
        if name == "python":
            checks.append(check_python(runner, which, tc))
        elif name == "ruby":
            checks.append(check_ruby(runner, which, tc))
        elif name == "lean":
            checks.append(_simple_version_check(
                "lean", "lean", r"Lean \(version (\d+\.\d+\.\d+)", PINNED["lean"], runner, which))
        elif name == "typst":
            checks.append(_simple_version_check(
                "typst", "typst", r"typst (\d+\.\d+\.\d+)", PINNED["typst"], runner, which))
        elif name == "typst-lint":
            checks.append(check_typst_lint(runner, which, tc))
        elif name == "math-agent-linter":
            checks.append(check_math_linter(runner, which, tc, lock_path,
                                            expected_lock_sha256))
        elif name == "docker":
            checks.append(check_docker(runner, which, tc, uid, gid))
        elif name == "child-env":
            checks.append(check_child_env(environ))
    return checks


def _overall(checks):
    for status in ("failed", "version_mismatch", "missing"):
        if any(c["status"] == status for c in checks):
            return status
    return "ok"


def _emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def main(argv=None, runner=None, which=None, environ=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    environ = dict(os.environ if environ is None else environ)
    toolchain_path = Path(__file__).resolve().parents[1] / "VM_TOOLCHAIN.json"
    profiles = []
    want_all = False
    lock_path = None
    i = 0
    def defect(detail, profs=()):
        _emit({"ok": False, "status": "code_defect", "exit_code": EXIT["code_defect"],
               "profiles": list(profs), "checks": [], "checked": [],
               "unverified": [], "detail": detail})
        return EXIT["code_defect"]

    while i < len(argv):
        a = argv[i]
        if a in ("--profile", "--toolchain", "--math-lock"):
            if i + 1 >= len(argv):
                return defect("code_defect")
            v = argv[i + 1]
            if a == "--profile":
                profiles.append(v)
            elif a == "--toolchain":
                toolchain_path = Path(v)
            else:
                lock_path = Path(v)
            i += 2
        elif a == "--all":
            want_all = True
            i += 1
        else:
            return defect("code_defect", profiles)
    if profiles and any(p not in PROFILES for p in profiles):
        return defect("code_defect", profiles)
    try:
        tc = load_toolchain(toolchain_path)
    except ToolchainError:
        return defect("code_defect", profiles)
    selected = ["core", "lean", "math", "docker"] if (want_all or not profiles) else profiles
    try:
        checks = run_diagnostics(selected, tc, runner=runner, which=which,
                                 environ=environ, lock_path=lock_path)
    except Exception:
        return defect("code_defect", selected)
    status = _overall(checks)
    _emit({"ok": status == "ok", "status": status, "exit_code": EXIT[status],
           "profiles": selected, "checks": checks,
           "checked": [c["name"] for c in checks if c["status"] == "ok"],
           "unverified": [c["name"] for c in checks if c["unverified"]]})
    return EXIT[status]


if __name__ == "__main__":
    raise SystemExit(main())
