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
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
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
# Runner memory-protection keys (src/omb_runner/config.py) are preserved and
# never flagged/leaked by child-env. Exact keys only: a marker such as
# "MAX_..._TOKEN" must not be exempted by containing a memory substring.
_MEMORY_ENV_KEYS = frozenset({
    "OMB_SUBPROCESS_NICE",
    "OMB_MAX_SUBPROCESS_RSS_MB",
    "OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE",
    "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB",
})
_SENSITIVE_MARKERS = ("TIMEOUT", "_DB", "DB_", "DATABASE", "SLOT", "AUTH",
                      "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL",
                      "API_KEY", "APIKEY", "ACCESS_KEY", "PRIVATE_KEY",
                      "COOKIE", "_SESSION")
_SENSITIVE_PREFIXES = ("GITHUB_", "GH_", "OPENAI_", "ANTHROPIC_", "OPENROUTER_")
# Tool children get an allowlist only (see _clean_env): execution basics plus
# the exact memory-protection keys above. Everything else -- GitHub/model
# provider/auth/timeout/DB/slot variables, PYTHON*/RUBY*/LD_* loader hooks --
# is dropped and never printed.
_ALLOWED_CHILD_ENV_KEYS = frozenset({
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TERM",
}) | _MEMORY_ENV_KEYS
# Measured typst-lint authoring JSON contract (real Mac tool 0.4.0-rules).
# These are expectations checked against the tool's actual output, not a
# substitute for running it.
_TYPST_LINT_CATALOG_SHA256 = \
    "efab3016a52370af8fda206b095a7561e0a0259f3b256ffa88b67ae7aa17ac13"
_TYPST_LINT_PACK_VERSION = "0.1.0-authoring"
_TYPST_LINT_JSON_KEYS = frozenset({
    "schema", "status", "passed", "pack", "pack_version", "tool_version",
    "catalog_sha256", "checked_files", "diagnostics",
    "configuration_failures", "parse_failures",
    # Additional metadata fields present in the measured real CLI JSON.
    "enabled_rules", "out_of_scope_count", "scoped_line_range",
    "suppressed_count",
})
_TYPST_LINT_ENABLED_RULES = [
    "authoring.clean-block-title",
    "authoring.no-list-in-proof",
    "authoring.no-scaffolding-label",
    "authoring.require-block-title",
    "authoring.require-paragraph-tab",
]
_TYPST_LINT_DIAGNOSTIC_KEYS = frozenset({
    "column", "grade", "line", "path", "rule_id", "explanation", "source",
})
_CLEAN_FIXTURE = "= 점검 제목\n\n"
_DIRTY_FIXTURE = "= 점검 제목\n본문 문장입니다.\n"
DOCKER_MARKER = "omb-vm-environment-marker-v1\n"
DEFAULT_TIMEOUT = 10.0
DOCKER_TIMEOUT = 30.0
DOCKER_CLEANUP_TIMEOUT = 10.0
_OUTPUT_LIMIT = 65536
_TERMINATE_GRACE = 1.0


class ToolchainError(ValueError):
    """Raised when VM_TOOLCHAIN.json does not match the strict pinned format."""


class _ProbeFailure(RuntimeError):
    """Raised when a probe child exceeds its output or lifecycle contract."""

    def __init__(self, detail):
        super().__init__(detail)
        self.detail = detail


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
    """Probe-child env (allowlist only), never printed.

    This is the probe's *own* self-cleaning for tool children: only PATH/
    locale/TMPDIR/HOME basics and the exact memory-protection keys pass.
    GitHub, model-provider, auth, timeout, DB and slot variables -- OMB_ or
    not -- and loader hooks (PYTHON*/RUBY*/LD_*) never reach a tool child.
    check_child_env() separately reports leaks in the *inherited* source
    environment, so this cleaning does not mask a test-child leak.
    """
    out = {k: v for k, v in environ.items() if k in _ALLOWED_CHILD_ENV_KEYS}
    out["PYTHONNOUSERSITE"] = "1"
    out["PYTHONDONTWRITEBYTECODE"] = "1"
    return out


def _wait_process_group_gone(proc, deadline):
    """Wait boundedly for every member of the probe's own process group."""
    while True:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            proc.poll()
            return True
        except PermissionError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(remaining, 0.02))


def _terminate_process_group(proc, grace=_TERMINATE_GRACE):
    """TERM then KILL only the probe's own process group, with bounded waits."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            proc.poll()
            break
        except PermissionError:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            break
        if _wait_process_group_gone(proc, time.monotonic() + grace):
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
            return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass


class _Runner:
    """Probe boundary. Tests inject a double with the same (argv, timeout) call."""

    def __init__(self, environ):
        self.env = _clean_env(environ)

    def __call__(self, argv, timeout=DEFAULT_TIMEOUT, env_override=None):
        # Enforce timeout/output cap while reading, contain the whole probe
        # process group, and finish all pipe readers before returning.
        argv = [str(a) for a in argv]
        env = dict(self.env)
        if env_override:
            env.update(env_override)
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, env=env,
                                start_new_session=True)
        bufs = {0: bytearray(), 1: bytearray()}  # 0=stderr, 1=stdout
        stop = threading.Event()
        overflow = threading.Event()
        for stream in (proc.stdout, proc.stderr):
            try:
                os.set_blocking(stream.fileno(), False)
            except (AttributeError, OSError, ValueError):
                pass

        def drain(stream, buf):
            try:
                fd = stream.fileno()
                while not stop.is_set():
                    try:
                        ready, _, _ = select.select([fd], [], [], 0.05)
                    except (OSError, ValueError):
                        break
                    if not ready:
                        continue
                    try:
                        chunk = os.read(fd, 8192)
                    except BlockingIOError:
                        continue
                    except (OSError, ValueError):
                        break
                    if not chunk:
                        break
                    remaining_cap = _OUTPUT_LIMIT - len(buf)
                    if len(chunk) > remaining_cap:
                        if remaining_cap > 0:
                            buf.extend(chunk[:remaining_cap])
                        overflow.set()
                        break
                    buf.extend(chunk)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

        threads = [threading.Thread(target=drain, args=(proc.stdout, bufs[1]), daemon=True),
                   threading.Thread(target=drain, args=(proc.stderr, bufs[0]), daemon=True)]
        for t in threads:
            t.start()

        def finish_readers():
            end = time.monotonic() + 0.5
            for t in threads:
                t.join(timeout=max(0.0, end - time.monotonic()))
            if any(t.is_alive() for t in threads):
                stop.set()
                end = time.monotonic() + 1.0
                for t in threads:
                    t.join(timeout=max(0.0, end - time.monotonic()))

        failure = None
        rc = None
        try:
            deadline = time.monotonic() + max(float(timeout), 0.0)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    rc = proc.wait(timeout=min(remaining, 0.05))
                    break
                except subprocess.TimeoutExpired:
                    if overflow.is_set():
                        raise _ProbeFailure("output_overflow") from None
            if not _wait_process_group_gone(proc, deadline):
                raise subprocess.TimeoutExpired(argv, timeout)
        except subprocess.TimeoutExpired as exc:
            failure = exc
        except _ProbeFailure as exc:
            failure = exc
        except BaseException:
            _terminate_process_group(proc)
            stop.set()
            finish_readers()
            raise
        if failure is not None:
            _terminate_process_group(proc)
            stop.set()
            finish_readers()
            raise failure
        finish_readers()
        if overflow.is_set():
            raise _ProbeFailure("output_overflow")
        return rc, bytes(bufs[1]).decode("utf-8", "replace"), \
            bytes(bufs[0]).decode("utf-8", "replace")


class _EnvOverrideRunner:
    """Delegate to *inner* adding env_override only to calls through here.

    The real _Runner accepts env_override directly. A test double with the
    legacy (argv, timeout) signature is given the override as an attribute
    (``env_override``) for that call only and cleared afterwards, so other
    tool children never see it.
    """

    def __init__(self, inner, env_override):
        self._inner = inner
        self._env_override = dict(env_override)

    def __call__(self, argv, timeout=DEFAULT_TIMEOUT):
        if isinstance(self._inner, _Runner):
            return self._inner(argv, timeout, env_override=self._env_override)
        try:
            return self._inner(argv, timeout, env_override=self._env_override)
        except TypeError:
            pass
        try:
            self._inner.env_override = dict(self._env_override)
        except (AttributeError, TypeError):
            return self._inner(argv, timeout)
        try:
            return self._inner(argv, timeout)
        finally:
            try:
                del self._inner.env_override
            except (AttributeError, TypeError):
                pass


def _run(runner, argv, timeout=DEFAULT_TIMEOUT):
    """Return (rc, out, err) or ('timeout'|'output_overflow'|'os_error', '', '')."""
    try:
        rc, out, err = runner([str(a) for a in argv], timeout)
        return rc, out or "", err or ""
    except subprocess.TimeoutExpired:
        return "timeout", "", ""
    except _ProbeFailure as exc:
        return exc.detail, "", ""
    except (FileNotFoundError, PermissionError, OSError):
        return "os_error", "", ""


def _probe_abort_detail(rc):
    return rc if rc in ("timeout", "output_overflow") else None


# Shared complete-version token rule for tool banners. The numeric X.Y.Z
# release must be followed by its entire attached suffix (pre-release, build
# metadata, Ruby patchlevel, typst-lint rules) and must end at a permitted
# separator, so suffixes are compared instead of silently truncated.
_VERSION_TOKEN = r"\d+\.\d+\.\d+[0-9A-Za-z.+_-]*"
_VERSION_END = r"(?=$|[\s,)])"


def _release_version_pattern(prefix):
    return rf"{prefix} ({_VERSION_TOKEN}){_VERSION_END}"


def _version_of(text, pattern):
    m = re.search(pattern, text or "")
    return m.group(1) if m else None


def _simple_version_check(name, exe_name, pattern, expected, runner, which):
    exe = which(exe_name)
    if not exe:
        return _check(name, "missing", "not_found", expected, None,
                      unverified=["version"])
    rc, out, err = _run(runner, [exe, "--version"])
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check(name, "failed", abort, expected, None, unverified=["version"])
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
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check("python", "failed", abort, exp, None, unverified=["version"])
    if rc != 0:
        return _check("python", "failed", "exec_failed", exp, None, unverified=["version"])
    got = _version_of(out + err, _release_version_pattern("Python"))
    if got is None:
        return _check("python", "failed", "version_unparseable", exp, None)
    if got != exp:
        return _check("python", "version_mismatch", "version_mismatch", exp, got,
                      checked=["exists"])
    snippet = ("import json,site;"
               "print(json.dumps({'user_site': site.ENABLE_USER_SITE}))")
    rc, out, err = _run(runner, [exe, "-I", "-B", "-c", snippet])
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check("python", "failed", abort, exp, got, unverified=["user_site_isolation"])
    try:
        info = json.loads(out)
    except (ValueError, TypeError):
        info = None
    if rc != 0 or not isinstance(info, dict) or set(info) != {"user_site"}:
        return _check("python", "failed", "user_site_unverifiable", exp, got,
                      checked=["version"], unverified=["user_site_isolation"])
    user_site = info["user_site"]
    if user_site is True:
        return _check("python", "failed", "user_site_enabled", exp, got,
                      checked=["version"], unverified=["user_site_isolation"])
    if user_site is not False:
        return _check("python", "failed", "user_site_unverifiable", exp, got,
                      checked=["version"], unverified=["user_site_isolation"])
    return _check("python", "ok", "ok", exp, got,
                  checked=["exists", "version", "user_site_isolation"])


# Relative paths (under an operator-supplied --ruby-prefix) of the files an
# unpacked Ubuntu 24.04 amd64 Ruby 3.2.3 tree needs: the ruby3.2 binary, its
# shared library, and the stdlib/vendor_ruby directories on RUBYLIB.
_RUBY_PREFIX_EXE = Path("bin") / "ruby3.2"
_RUBY_PREFIX_LIBDIR = Path("lib") / "x86_64-linux-gnu"
_RUBY_PREFIX_LIBRARY = _RUBY_PREFIX_LIBDIR / "libruby-3.2.so.3.2"
_RUBY_PREFIX_RUBYLIB = (
    Path("lib") / "ruby" / "3.2.0",
    Path("lib") / "x86_64-linux-gnu" / "ruby" / "3.2.0",
    Path("lib") / "ruby" / "vendor_ruby",
)
_RUBY_PREFIX_FILES = (_RUBY_PREFIX_EXE, _RUBY_PREFIX_LIBRARY)
_RUBY_PREFIX_DIRS = (_RUBY_PREFIX_LIBDIR, *_RUBY_PREFIX_RUBYLIB)
_RUBY_PREFIX_REQUIRED = (*_RUBY_PREFIX_FILES, *_RUBY_PREFIX_DIRS)


def _validate_ruby_prefix(value):
    """Return (resolved_root, env_override) or raise ValueError(detail_code).

    Only generic detail codes are raised; the supplied path is never echoed.
    Rejects relative roots, ".." parent escapes, missing required entries,
    and any required entry resolving (through symlinks) outside the root.
    """
    if not isinstance(value, (str, os.PathLike)) or not str(value):
        raise ValueError("ruby_prefix_invalid")
    raw = Path(value)
    if not raw.is_absolute():
        raise ValueError("ruby_prefix_not_absolute")
    if ".." in raw.parts:
        raise ValueError("ruby_prefix_escapes")
    try:
        root = raw.resolve()
    except (OSError, RuntimeError):
        raise ValueError("ruby_prefix_invalid") from None
    if not root.is_dir():
        raise ValueError("ruby_prefix_missing")
    if ":" in str(root):
        raise ValueError("ruby_prefix_separator")
    for rel in _RUBY_PREFIX_REQUIRED:
        candidate = root / rel
        if not candidate.exists():
            raise ValueError("ruby_prefix_missing")
        resolved = candidate.resolve()
        if resolved != root and root not in resolved.parents:
            raise ValueError("ruby_prefix_escapes")
    for rel in _RUBY_PREFIX_DIRS:
        if not (root / rel).is_dir():
            raise ValueError("ruby_prefix_missing")
    for rel in _RUBY_PREFIX_FILES:
        if not (root / rel).is_file():
            raise ValueError("ruby_prefix_missing")
    env_override = {
        "LD_LIBRARY_PATH": str(root / _RUBY_PREFIX_LIBDIR),
        "RUBYLIB": ":".join(str(root / rel) for rel in _RUBY_PREFIX_RUBYLIB),
    }
    return root, env_override


def check_ruby(runner, which, tc, ruby_prefix=None):
    exp = tc["tools"]["ruby"]["version"]
    if ruby_prefix is not None:
        # Operator-supplied unpacked tree only: never fall back to a PATH
        # ruby, and inject loader env only into this ruby3.2 child.
        try:
            root, env_override = _validate_ruby_prefix(ruby_prefix)
        except ValueError as exc:
            return _check("ruby", "failed", str(exc), exp, None,
                          unverified=["version", "json_yaml_load"])
        exe = str(root / _RUBY_PREFIX_EXE)
        runner = _EnvOverrideRunner(runner, env_override)
    else:
        exe = which("ruby")
        if not exe:
            return _check("ruby", "missing", "not_found", exp, None,
                          unverified=["version", "json_yaml_load"])
    rc, out, err = _run(runner, [exe, "--version"])
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check("ruby", "failed", abort, exp, None, unverified=["version"])
    if rc != 0:
        return _check("ruby", "failed", "exec_failed", exp, None, unverified=["version"])
    got = _version_of(out + err, _release_version_pattern("ruby"))
    if got is not None:
        patchlevel = re.fullmatch(r"(\d+\.\d+\.\d+)p\d+", got)
        if patchlevel:
            got = patchlevel.group(1)
    if got is None:
        return _check("ruby", "failed", "version_unparseable", exp, None)
    if got != exp:
        return _check("ruby", "version_mismatch", "version_mismatch", exp, got,
                      checked=["exists"])
    snippet = "require 'json'; require 'yaml'; print JSON.generate({'ok'=>true,'yaml'=>YAML.load('a: 1')})"
    rc, out, err = _run(runner, [exe, "-rjson", "-ryaml", "-e", snippet])
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check("ruby", "failed", abort, exp, got, unverified=["json_yaml_load"])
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


def _typst_lint_contract_ok(doc, exp_version, filename, *, clean):
    """Strictly validate the measured authoring JSON contract for one fixture."""
    if not isinstance(doc, dict) or set(doc) != set(_TYPST_LINT_JSON_KEYS):
        return False
    if not _is_int(doc["schema"]) or doc["schema"] != 1:
        return False
    want_status = 0 if clean else 1
    if not _is_int(doc["status"]) or doc["status"] != want_status:
        return False
    if doc["passed"] is not (True if clean else False):
        return False
    if doc["pack"] != "authoring" or doc["pack_version"] != _TYPST_LINT_PACK_VERSION:
        return False
    if doc["tool_version"] != exp_version:
        return False
    if doc["catalog_sha256"] != _TYPST_LINT_CATALOG_SHA256:
        return False
    if doc["checked_files"] != [filename]:
        return False
    if doc["configuration_failures"] != [] or doc["parse_failures"] != []:
        return False
    # Measured metadata present on every real response (clean and dirty):
    # the full enabled-rule catalogue, no scoping, nothing suppressed or
    # out of scope. Anything else (or a missing key, caught above) fails.
    if doc["enabled_rules"] != _TYPST_LINT_ENABLED_RULES:
        return False
    if not _is_int(doc["out_of_scope_count"]) or doc["out_of_scope_count"] != 0:
        return False
    if not _is_int(doc["suppressed_count"]) or doc["suppressed_count"] != 0:
        return False
    if doc["scoped_line_range"] is not None:
        return False
    diags = doc["diagnostics"]
    if clean:
        return diags == []
    if not isinstance(diags, list) or len(diags) != 1:
        return False
    first = diags[0]
    if not isinstance(first, dict) or set(first) != set(_TYPST_LINT_DIAGNOSTIC_KEYS):
        return False
    if not _is_int(first["line"]) or first["line"] != 2:
        return False
    if not _is_int(first["column"]) or first["column"] != 1:
        return False
    if first["grade"] != "error":
        return False
    if not isinstance(first["explanation"], str) or not first["explanation"].strip():
        return False
    if not isinstance(first["source"], str) or not first["source"].strip():
        return False
    return first.get("rule_id") == "authoring.require-paragraph-tab" \
        and first.get("path") == filename


def _probe_typst_lint_fixture(runner, exe, root, filename, content, exp, observed, *, clean):
    """Run one measured fixture; return None on pass or a failed _check."""
    fixture = root / filename
    fixture.write_text(content, encoding="utf-8")
    rc, out, err = _run(runner, [exe, "check-authoring", str(fixture),
                                 "--root", str(root), "--format", "json"])
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check("typst-lint", "failed", abort, exp, observed,
                      checked=["version"], unverified=["check_authoring", "json_contract"])
    if rc == "os_error":
        return _check("typst-lint", "failed", "exec_failed", exp, observed,
                      checked=["version"], unverified=["check_authoring", "json_contract"])
    want_rc = 0 if clean else 1
    combined = (out + err).lower()
    if rc != want_rc and rc not in (0, 1) and any(s in combined for s in (
            "unknown", "unrecognized", "unexpected argument", "no such",
            "invalid choice", "unsupported")):
        return _check("typst-lint", "failed", "check_authoring_unsupported", exp,
                      observed, checked=["version"],
                      unverified=["check_authoring", "json_contract"])
    try:
        doc = json.loads(out) if out.strip() else None
    except (ValueError, TypeError):
        doc = None
    if rc != want_rc or not _typst_lint_contract_ok(doc, exp, filename, clean=clean):
        return _check("typst-lint", "failed", "invalid_json_contract", exp,
                      observed, checked=["version", "check_authoring"],
                      unverified=["json_contract"])
    return None


def check_typst_lint(runner, which, tc):
    exe = which("typst-lint")
    exp = tc["tools"]["typst-lint"]["version"]
    # The offline CLI prints the version alone. Require a single complete
    # banner in either form, then verify both authoring fixtures below.
    base = _simple_version_check("typst-lint", "typst-lint",
                                 rf"\A(?:typst-lint )?({_VERSION_TOKEN})\s*\Z", exp,
                                 runner, which)
    if base["status"] != "ok":
        base["unverified"] = sorted(set(base["unverified"]) |
                                    {"check_authoring", "json_contract"})
        return base
    # Semantic expectation (supported subcommand, real rule behaviour) is
    # only established by running both measured fixtures; the version string
    # alone -- identical in the public build without check-authoring -- is not.
    with tempfile.TemporaryDirectory(prefix="omb-vm-env-") as td:
        root = Path(td)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        bad = _probe_typst_lint_fixture(runner, exe, root, "clean.typ",
                                        _CLEAN_FIXTURE, exp, base["observed"], clean=True)
        if bad is not None:
            return bad
        bad = _probe_typst_lint_fixture(runner, exe, root, "dirty.typ",
                                        _DIRTY_FIXTURE, exp, base["observed"], clean=False)
        if bad is not None:
            return bad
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


def check_math_linter(runner, which, tc, lock_path=None, expected_lock_sha256=None,
                      require_math_excerpts=False):
    name = "math-agent-linter"
    exp = tc["tools"][name]["version"]
    want_sha = expected_lock_sha256 or tc["tools"][name]["uv_lock_sha256"]
    exe = which("math-agent-linter")
    if not exe:
        return _check(name, "missing", "not_found", exp, None,
                      unverified=["package_version", "commands", "uv_lock"])
    rc, out, err = _run(runner, [exe, "--help"])
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check(name, "failed", abort, exp, None, unverified=["commands"])
    if rc != 0 or "document-check" not in (out + err) or "section-check" not in (out + err):
        return _check(name, "failed", "command_unsupported", exp, None,
                      checked=["exists"], unverified=["package_version", "uv_lock"])
    # Package version without network/model: installed env metadata, or --version.
    # Only a syntactically validated version token ever becomes observed output;
    # malformed metadata values (which may contain paths/secrets) are discarded.
    got = None
    interp = _shebang_python(exe)
    if interp and Path(interp).is_absolute():
        snippet = ("import json,importlib.metadata;"
                   "print(json.dumps({'v': importlib.metadata.version('math-agent-linter')}))")
        rc2, out2, _ = _run(runner, [interp, "-I", "-B", "-c", snippet])
        if rc2 == "output_overflow":
            return _check(name, "failed", "output_overflow", exp, None,
                          checked=["exists", "commands"],
                          unverified=["package_version", "uv_lock"])
        if rc2 == 0:
            try:
                raw = json.loads(out2).get("v")
            except (ValueError, TypeError, AttributeError):
                raw = None
            if isinstance(raw, str) and re.fullmatch(r"\d+\.\d+\.\d+", raw):
                got = raw
    if got is None:
        rc3, out3, err3 = _run(runner, [exe, "--version"])
        if rc3 == "output_overflow":
            return _check(name, "failed", "output_overflow", exp, None,
                          checked=["exists", "commands"],
                          unverified=["package_version", "uv_lock"])
        if rc3 == 0:
            got = _version_of(out3 + err3,
                              r"(?:^|\s)(\d+\.\d+\.\d+)(?=\s|$)")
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
    checked = ["exists", "commands", "package_version", "uv_lock"]
    if not require_math_excerpts:
        return _check(name, "ok", "ok", exp, got, checked=checked)
    # Opt-in #19 personalised-rendering capability (math profile only, when
    # explicitly requested): version/lock equality alone is not evidence --
    # an older installed 0.1.0 binary may lack these commands entirely.
    # Probe the *actual* CLI with small harmless local invocations only:
    #   * excerpt-heading on a temp fixture that carries a `==` heading
    #     (real extraction path; contract: rc 0 on success, 2 on error);
    #   * render-excerpt with a nonexistent target but all required
    #     arguments present, which must stop at the CLI's own
    #     "target file not found" check (rc 2) *before* any Typst compile
    #     or PDF output -- proving the subcommand/argument contract is
    #     dispatched, without rendering anything.
    # A name merely printed in --help (or an argparse "invalid choice"
    # rejection) therefore never passes. Failures here are environment
    # errors (failed), not code defects or version mismatches.
    with tempfile.TemporaryDirectory(prefix="omb-vm-env-") as td:
        root = Path(td)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        fixture = root / "probe.typ"
        fixture.write_text("== 점검 제목\n\n본문 문장입니다.\n", encoding="utf-8")
        rc, _out, _err = _run(runner, [exe, "excerpt-heading", str(fixture)])
        abort = _probe_abort_detail(rc)
        if abort is not None:
            return _check(name, "failed", abort, exp, got,
                          checked=checked, unverified=["math_excerpts"])
        if rc != 0:
            return _check(name, "failed", "math_excerpts_unsupported", exp, got,
                          checked=checked, unverified=["math_excerpts"])
        missing = root / "missing.typ"
        rc, out, err = _run(runner, [exe, "render-excerpt", str(missing),
                                     "--repo-root", str(root),
                                     "--output-pdf", str(root / "excerpt.pdf")])
        abort = _probe_abort_detail(rc)
        if abort is not None:
            return _check(name, "failed", abort, exp, got,
                          checked=checked, unverified=["math_excerpts"])
        if rc != 2 or "target file not found" not in (out + err).lower():
            return _check(name, "failed", "math_excerpts_unsupported", exp, got,
                          checked=checked, unverified=["math_excerpts"])
    return _check(name, "ok", "ok", exp, got, checked=[*checked, "math_excerpts"])


def check_docker(runner, which, tc, uid=None, gid=None):
    image = tc["tools"]["docker"]["image"]
    exe = which("docker")
    if not exe:
        return _check("docker", "missing", "not_found", image, None,
                      unverified=["daemon", "image", "marker_read"])
    uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
    gid = os.getgid() if gid is None and hasattr(os, "getgid") else gid
    rc, out, err = _run(runner, [exe, "info", "--format", "{{.ServerVersion}}"])
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check("docker", "failed", abort, image, None, unverified=["daemon"])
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
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check("docker", "failed", abort, image, None, unverified=["image"])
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
        container = f"omb-vm-env-{os.getpid()}-{os.urandom(8).hex()}"
        argv = [exe, "run", "--rm", "--name", container,
                "--pull=never", "--network", "none", "--read-only",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--user", f"{uid}:{gid}", "-v", f"{root}:/input:ro",
                image, "python3", "-I", "-B", "-c", snippet]
        try:
            rc, out, err = _run(runner, argv, timeout=DOCKER_TIMEOUT)
        finally:
            _run(runner, [exe, "rm", "-f", container],
                 timeout=DOCKER_CLEANUP_TIMEOUT)
    abort = _probe_abort_detail(rc)
    if abort is not None:
        return _check("docker", "failed", abort, image, None,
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


def _is_sensitive_env_key(k):
    ku = k.upper()
    return ku.startswith(_SENSITIVE_PREFIXES) \
        or any(m in ku for m in _SENSITIVE_MARKERS)


def check_child_env(environ):
    """Report leaks in the *inherited* (source) environment, by category.

    Distinct from _clean_env(): the probe cleans its own tool children, but
    that must not mask a test child that would inherit the source env.
    Every leak category present is reported (values/key names are never
    printed); the exact runner memory-protection keys are preserved.
    """
    leaks = []
    for k in sorted(environ):
        v = environ[k]
        if k in _MEMORY_ENV_KEYS:
            continue
        if k.startswith("PYTHON"):
            if k == "PYTHONNOUSERSITE" and v in ("1", "true", "True"):
                continue
            if k == "PYTHONDONTWRITEBYTECODE" and v in ("1", "true", "True"):
                continue
            leaks.append("python_env_leak")
        elif k.startswith("LD_") or k.startswith("RUBY"):
            # Loader hooks from the inherited environment are never allowed
            # for tool/test children; the only LD_LIBRARY_PATH/RUBYLIB a
            # child may see is computed by check_ruby for an explicit
            # --ruby-prefix ruby3.2 process.
            leaks.append("loader_env_leak")
        elif k == "OMB_RUNNER_GATE_TIMEOUT_SEC":
            if v != "600":
                leaks.append("gate_timeout_leak")
        elif _is_sensitive_env_key(k):
            leaks.append("omb_sensitive_leak" if k.startswith("OMB_")
                         else "sensitive_env_leak")
    if environ.get("PYTHONNOUSERSITE") not in ("1", "true", "True"):
        # User-site packages must actually be disabled for the test child.
        leaks.append("python_env_leak")
    if leaks:
        return _check("child-env", "failed", ",".join(sorted(set(leaks))), None, None,
                      checked=["env_key_names_only"], unverified=[])
    return _check("child-env", "ok", "ok", None, None,
                  checked=["timeout_db_slot_auth_absent", "python_env_absent",
                           "python_user_site_disabled"])


def run_diagnostics(profiles, tc, runner=None, which=None, environ=None,
                    lock_path=None, expected_lock_sha256=None, uid=None, gid=None,
                    ruby_prefix=None, require_math_excerpts=False):
    environ = dict(os.environ if environ is None else environ)
    runner = runner or _Runner(environ)
    if which is None:
        path = environ.get("PATH")
        which = lambda n: shutil.which(n, path=path)  # noqa: E731
    # Trusted tool paths only: never execute a bare/relative name resolved
    # through a relative PATH entry or the current directory.
    _which = which
    which = lambda n: (p if (p := _which(n)) and Path(str(p)).is_absolute() else None)  # noqa: E731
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
            checks.append(check_ruby(runner, which, tc, ruby_prefix=ruby_prefix))
        elif name == "lean":
            checks.append(_simple_version_check(
                "lean", "lean",
                _release_version_pattern(r"Lean \(version"),
                PINNED["lean"], runner, which))
        elif name == "typst":
            checks.append(_simple_version_check(
                "typst", "typst",
                _release_version_pattern("typst"),
                PINNED["typst"], runner, which))
        elif name == "typst-lint":
            checks.append(check_typst_lint(runner, which, tc))
        elif name == "math-agent-linter":
            checks.append(check_math_linter(runner, which, tc, lock_path,
                                            expected_lock_sha256,
                                            require_math_excerpts=require_math_excerpts))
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
    ruby_prefix = None
    require_math_excerpts = False
    i = 0
    def defect(detail, profs=()):
        _emit({"ok": False, "status": "code_defect", "exit_code": EXIT["code_defect"],
               "profiles": list(profs), "checks": [], "checked": [],
               "unverified": [], "detail": detail})
        return EXIT["code_defect"]

    while i < len(argv):
        a = argv[i]
        if a in ("--profile", "--toolchain", "--math-lock", "--ruby-prefix"):
            if i + 1 >= len(argv):
                return defect("code_defect")
            v = argv[i + 1]
            if a == "--profile":
                profiles.append(v)
            elif a == "--toolchain":
                toolchain_path = Path(v)
            elif a == "--ruby-prefix":
                ruby_prefix = v
            else:
                lock_path = Path(v)
            i += 2
        elif a == "--all":
            want_all = True
            i += 1
        elif a == "--require-math-excerpts":
            require_math_excerpts = True
            i += 1
        else:
            return defect("code_defect", profiles)
    if profiles and any(p not in PROFILES for p in profiles):
        return defect("code_defect", profiles)
    try:
        tc = load_toolchain(toolchain_path)
    except ToolchainError:
        return defect("code_defect", profiles)
    # Default (no profile) never starts Docker: it runs only under --all or
    # an explicit --profile docker.
    if want_all:
        selected = ["core", "lean", "math", "docker"]
    elif profiles:
        selected = profiles
    else:
        selected = ["core", "lean", "math"]
    try:
        checks = run_diagnostics(selected, tc, runner=runner, which=which,
                                 environ=environ, lock_path=lock_path,
                                 ruby_prefix=ruby_prefix,
                                 require_math_excerpts=require_math_excerpts)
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
