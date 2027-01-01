import fcntl
import json
import io
import os
from contextlib import closing, redirect_stdout
from pathlib import Path
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import ANY, patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import archive, cli, remote_vm as vm, store
from omb_runner.remote_vm import RemoteVmConfig, decide_dispatch


def _vm_workspace():
    """Use a VM-compatible root for simulated remote paths and bare command words."""
    parent = Path(tempfile.gettempdir()).resolve()
    if vm.normalize_remote_directory(str(parent / "fixture")) is None:
        parent = Path("/tmp").resolve()
    return tempfile.TemporaryDirectory(dir=parent)


def _flock_free_path(bin_dir: Path) -> str:
    """PATH with every usual tool symlinked except the util-linux flock CLI."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    for entry in ["/bin", "/usr/bin", *os.environ.get("PATH", "").split(os.pathsep)]:
        if not entry or entry in seen:
            continue
        seen.add(entry)
        directory = Path(entry)
        if not directory.is_dir():
            continue
        try:
            tools = list(directory.iterdir())
        except OSError:
            continue
        for tool in tools:
            if tool.name == "flock" or (bin_dir / tool.name).exists() or (bin_dir / tool.name).is_symlink():
                continue
            try:
                (bin_dir / tool.name).symlink_to(tool)
            except OSError:
                pass
    # The interpreter under test must resolve even if PATH lacked python3
    # (and must not pick an unrelated host /usr/bin/python3).
    link = bin_dir / "python3"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(sys.executable)
    return str(bin_dir)


_REAL_SUBPROCESS_RUN = subprocess.run


def _install_offline_runner_source(machinery: Path) -> None:
    """Expose Runner code while keeping writable VM state under the fixture root."""
    runner = machinery / "runner"
    runner.mkdir(parents=True, exist_ok=True)
    (runner / "src").symlink_to(vm.LOCAL_MACHINERY_ROOT / "runner/src", target_is_directory=True)


def _make_db(path: Path, run_ids: list[str]) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY)")
    for rid in run_ids:
        conn.execute("INSERT INTO runs VALUES (?)", (rid,))
    conn.commit()
    conn.close()


class RemoteVmDispatchTests(IsolatedRunnerTestCase):
    def setUp(self) -> None:
        self.cfg = RemoteVmConfig(enabled=True, project="test")

    def test_delivery_always_uses_the_host_authority(self):
        for command in ("deliver", "adopt-verification", "ownership", "merge-verified",
                        "inspect-prepush", "hold-prepush", "adopt-prepush", "inspect-timeout", "adopt-timeout",
                        "inspect-reviewed-failure", "adopt-reviewed-repair"):
            for prefix in ([], ["--vm"], ["--state-dir", "/alternate"], ["--db=/test"]):
                target, clean = decide_dispatch([*prefix, command, "--repo", "."], remote_cfg=self.cfg,
                                                 env={"OMB_EXEC_TARGET": "vm"}, repo_has_remote_fn=lambda _: True)
                self.assertEqual(target, "local")
                self.assertNotIn("--vm", clean)
        from omb_runner.remote_vm import run_remote_omb
        from unittest.mock import patch
        with patch("omb_runner.remote_vm.ensure_vm_running") as start, patch("sys.stderr"):
            self.assertEqual(run_remote_omb(self.cfg, ["deliver", "--pr", "1"]), 2)
            start.assert_not_called()

    def test_continuation_of_local_run_stays_with_local_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "local.sqlite3"
            _make_db(db, ["delivery"])
            for cmd in ("resume", "approve", "cancel"):
                for prefix in (["--vm"], ["--state-dir", tmp]):
                    target, _ = decide_dispatch([*prefix, cmd, "--run-id=delivery"],
                                                local_db=db, remote_cfg=self.cfg,
                                                env={"OMB_EXEC_TARGET": "vm"})
                    self.assertEqual(target, "local")

    def test_no_implicit_cloud_target_or_credential_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "remote.json"
            for text in ["{}", "broken", '{"enabled":"false","project":"test"}']:
                cfg.write_text(text)
                with self.assertRaises(ValueError), patch.object(vm.subprocess, "run") as command:
                    vm.ensure_vm_running(vm.load_remote_config(cfg))
                command.assert_not_called()
            cfg.write_text('{"enabled":true,"project":"test","user":"operator"}')
            enabled = vm.load_remote_config(cfg)
            self.assertEqual(enabled.remote_worktrees_root, "/home/operator/worktrees")
            with (patch.object(vm, "LOCAL_CM_DIR", root / "cm"),
                  patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "_remote_checked", return_value="/home/operator/.cache/omb-rsync-guard.test") as remote,
                  patch.object(vm, "_ssh_exec", return_value=subprocess.CompletedProcess([], 0)),
                  patch.object(vm.subprocess, "run") as command):
                vm.sync_machinery_to_vm(enabled)
            self.assertGreaterEqual(len(command.call_args_list), 3)
            from omb_runner.bootstrap import BUILTIN_CHECKS
            checks = {b"scripts/" + name.encode() for name in BUILTIN_CHECKS.values()}
            sent = set()
            for call in command.call_args_list:
                args = call.args[0]
                self.assertEqual(args[0], "rsync")
                self.assertIn("StrictHostKeyChecking=yes", args[args.index("-e") + 1])
                if "--files-from=-" in args:
                    for item in call.kwargs["input"].split(b"\0"):
                        sent.add(item)
                        self.assertTrue(item in checks or item == b"scripts/reader_paths.py" or
                                        item in (b"", b"common_tools.py", b"catalog.json") or
                                        item.startswith((b"src/", b"bin/", b"config/")))
                self.assertNotIn("auth.json", str(call))
            self.assertTrue(checks <= sent)
            self.assertIn(b"scripts/reader_paths.py", sent)
            self.assertIn(b"common_tools.py", sent)
            self.assertNotIn("auth login", str(remote.call_args_list))

    def test_dirty_sync_preserves_index_without_ignored_state_or_destructive_resets(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            local = root / "local"
            local.mkdir()
            def git(*args):
                return subprocess.check_output(["git", "-C", local, *args], env=vm.repo_profile.clean_git_env())
            git("init", "-q", "-b", "main")
            git("config", "user.email", "test@example.org")
            git("config", "user.name", "Test")
            (local / ".gitignore").write_text("state/\n")
            (local / "a").write_text("base\n")
            (local / "gone").write_text("base\n")
            (local / "tracked-link").symlink_to("a")
            git("add", ".")
            git("commit", "-qm", "base")
            git("config", "diff.noprefix", "true")
            origin = "https://example.invalid/team/project.git"
            git("remote", "add", "origin", origin)
            (local / "a").write_text("index\n")
            git("add", "a")
            (local / "a").write_text("working\n")
            (local / "gone").unlink()
            (local / "visible").write_text("new")
            # The admission shell uses umask 077 even when the source did not.
            (local / "visible").chmod(0o640)
            (local / "bin").mkdir()
            tool = local / "bin" / "run me"
            tool.write_text("#!/bin/sh\nexit 0\n")
            tool.chmod(0o751)
            os.link(tool, local / "bin" / "second name")
            (local / "state").mkdir()
            (local / "state/private.db").write_text("secret")
            _install_offline_runner_source(root / "tools")
            cfg = RemoteVmConfig(enabled=True, project="test", remote_worktrees_root=str(root / "remote"),
                                 remote_machinery_root=str(root / "tools"))

            # Regression (macos-flock-compat): the offline host has no
            # util-linux flock(1) (stock macOS); sync must still work.
            flock_free = _flock_free_path(root / "flock-free-bin")
            self.assertIsNone(shutil.which("flock", path=flock_free))

            def offline_ssh(_cfg, _ip, command, **kwargs):
                env = dict(vm.repo_profile.clean_git_env(), GIT_ALLOW_PROTOCOL="file",
                           GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{local}.insteadOf",
                           GIT_CONFIG_VALUE_0=origin, PATH=flock_free)
                # Keep the remote's original origin string when checking its URL.
                command = command.replace("remote get-url origin", "config remote.origin.url")
                return subprocess.run(["/bin/sh", "-ec", command], input=kwargs.get("stdin_data"),
                                      env=env, capture_output=True)
            with patch.object(vm, "_ssh_exec", side_effect=offline_ssh):
                locks = Path(cfg.remote_state_dir) / "locks"
                self.assertTrue(locks.resolve().is_relative_to(root.resolve()))
                dst = Path(vm.sync_repo_to_vm(cfg, "192.0.2.1", str(local)))
                self.assertTrue((locks / "admission.lock").is_file())
                self.assertTrue((locks / "transfer.activity").is_file())
                self.assertEqual((dst / "a").read_text(), "working\n")
                self.assertEqual(os.readlink(dst / "tracked-link"), "a")
                self.assertEqual(subprocess.check_output(["git", "-C", dst, "show", ":a"]), b"index\n")
                self.assertFalse((dst / "gone").exists())
                self.assertFalse((dst / "state").exists())
                self.assertEqual((dst / "visible").read_text(), "new")
                self.assertEqual(stat.S_IMODE((dst / "visible").stat().st_mode), 0o640)
                self.assertEqual(stat.S_IMODE((dst / "bin" / "run me").stat().st_mode), 0o751)
                self.assertTrue((dst / "bin" / "run me").samefile(dst / "bin" / "second name"))
                self.assertEqual(stat.S_IMODE((dst / "bin").stat().st_mode), 0o700)
                (dst / "a").write_text("preserve")
                git("commit", "-qm", "local-only")
                new = vm.sync_repo_to_vm(cfg, "192.0.2.1", str(local))
                self.assertNotEqual(dst, Path(new))
                self.assertEqual((dst / "a").read_text(), "preserve")
                (local / "auth.json").write_text("{}")
                with self.assertRaises(ValueError):
                    vm.sync_repo_to_vm(cfg, "192.0.2.1", str(local))

    def test_untracked_restore_never_overwrites_a_checkout_or_installs_special_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "existing"
            current.write_bytes(b"keep")
            for name, mode in (("existing", 0o644), ("special", 0o1755)):
                with self.subTest(name=name):
                    data = io.BytesIO()
                    with tarfile.open(fileobj=data, mode="w:gz") as archive:
                        entry = tarfile.TarInfo(name)
                        entry.mode, entry.size = mode, 3
                        archive.addfile(entry, io.BytesIO(b"new"))
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", vm._RESTORE_UNTRACKED, tmp],
                        input=data.getvalue(), capture_output=True, timeout=10,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(current.read_bytes(), b"keep")
                    self.assertFalse((root / "special").exists())

    def test_remote_locked_command_needs_no_flock_binary_and_serializes(self):
        with _vm_workspace() as tmp:
            root = Path(tmp)
            flock_free = _flock_free_path(root / "bin")
            self.assertIsNone(shutil.which("flock", path=flock_free))
            base = root / "base"
            lock = base / "mirror.lock"
            out = base / "ran.txt"
            command = vm._remote_locked_command(str(base), str(lock), f"printf locked-ok > {shlex.quote(str(out))}")
            self.assertNotIn("flock 9", command)
            env = dict(os.environ, PATH=flock_free)
            result = subprocess.run(["/bin/sh", "-ec", command], env=env,
                                    capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(out.read_text(), "locked-ok")
            # Serialization: while this process holds the fcntl lock, the
            # locked command must block; after release it must proceed.
            fd = os.open(lock, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with self.assertRaises(subprocess.TimeoutExpired):
                    subprocess.run(["/bin/sh", "-ec", command], env=env,
                                   capture_output=True, timeout=3)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            result = subprocess.run(["/bin/sh", "-ec", command], env=env,
                                    capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            # Lock open refuses symlinks (O_NOFOLLOW).
            decoy = root / "decoy.lock"
            decoy.write_text("untouched")
            lock.unlink()
            lock.symlink_to(decoy)
            out.unlink()
            sym_res = subprocess.run(["/bin/sh", "-ec", command], env=env,
                                     capture_output=True, timeout=20)
            self.assertNotEqual(sym_res.returncode, 0)
            self.assertFalse(out.exists())
            self.assertEqual(decoy.read_text(), "untouched")

    def test_omb_vm_wrapper_rejects_cwd_hijack_and_bad_interpreters(self):
        from subprocess import CompletedProcess
        wrapper = Path(__file__).resolve().parents[1] / "bin" / "omb-vm"
        self.assertTrue(wrapper.is_file())

        def run(cwd: Path, extra_env: dict) -> CompletedProcess:
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OMB_PYTHON_BIN")}
            env.update(extra_env)
            return subprocess.run([str(wrapper), "--help"], cwd=cwd, env=env,
                                  capture_output=True, timeout=20)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "hijacked"
            for mod in ("pathlib", "shlex"):
                (root / f"{mod}.py").write_text(
                    f"raise SystemExit('hijacked')\n"
                    f"open({str(marker)!r}, 'w').write('x')\n"
                )
            for pythonpath in (".", ":/tmp", "/tmp:", ":"):
                with self.subTest(pythonpath=pythonpath):
                    result = run(root, {"PYTHONPATH": pythonpath})
                    self.assertEqual(result.returncode, 0, result.stderr.decode())
                    self.assertFalse(marker.exists())
            # Relative OMB_PYTHON_BIN must not execute CWD ./python3.
            fake = root / "python3"
            fake.write_text("#!/bin/sh\necho CWD_PY_EXECUTED\nexit 42\n")
            fake.chmod(0o755)
            result = run(root, {"OMB_PYTHON_BIN": "python3"})
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertNotIn(b"CWD_PY_EXECUTED", result.stdout + result.stderr)
            self.assertFalse(marker.exists())
            # Non-canonical absolute path: no re-exec loop (would time out).
            exe = Path(sys.executable)
            # Guaranteed non-canonical spelling of the real interpreter.
            noncanonical = f"{exe.parent}/../{exe.parent.name}/{exe.name}"
            result = run(root, {"OMB_PYTHON_BIN": noncanonical})
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            # Absolute symlink to the real interpreter works exactly once.
            link = root / "py-link"
            link.symlink_to(exe)
            result = run(root, {"OMB_PYTHON_BIN": str(link)})
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            # Directory / missing values fall back to the system interpreter.
            for bad in (str(root), "/nonexistent/python3"):
                with self.subTest(bad=bad):
                    result = run(root, {"OMB_PYTHON_BIN": bad})
                    self.assertEqual(result.returncode, 0, result.stderr.decode())
            # Invoking the wrapper itself through a symlink still locates
            # its companion Python entrypoint.
            wrapper_link = root / "omb-vm-link"
            wrapper_link.symlink_to(wrapper)
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OMB_PYTHON_BIN")}
            result = subprocess.run([str(wrapper_link), "--help"], cwd=root, env=env,
                                    capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            # Wrapper scrubs CWD and empty PYTHONPATH segments for children,
            # preserving unrelated directories.
            probe = root / "env-probe"
            probe.write_text("#!/bin/sh\nprintf '%s' \"${PYTHONPATH-<unset>}\"\n")
            probe.chmod(0o700)
            keep = root / "keep"
            result = run(root.resolve(), {"OMB_PYTHON_BIN": str(probe),
                                          "PYTHONPATH": f".:{root.resolve()}::{keep}:"})
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(result.stdout.decode(), str(keep))
            # Explicitly exported empty PYTHONPATH="" must also be unset.
            empty_res = run(root.resolve(), {"OMB_PYTHON_BIN": str(probe), "PYTHONPATH": ""})
            self.assertEqual(empty_res.returncode, 0, empty_res.stderr.decode())
            self.assertEqual(empty_res.stdout.decode(), "<unset>")

    def test_omb_vm_python_entrypoint_normalizes_cwd_pythonpath_spellings(self):
        runner_root = Path(__file__).resolve().parents[1]
        script = runner_root / "bin" / "omb-vm.py"
        self.assertTrue(script.is_file())
        harness = "\n".join([
            "import os, runpy, sys",
            "script = sys.argv[1]",
            "sys.argv = [script, '--help']",
            "try:",
            "    runpy.run_path(script, run_name='__main__')",
            "except SystemExit as exc:",
            "    code = exc.code if isinstance(exc.code, int) else 1",
            "else:",
            "    code = 0",
            "print('OMB_PYTHONPATH_PROBE=' + os.environ.get('PYTHONPATH', '<unset>'))",
            "raise SystemExit(code)",
        ])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "work"
            work.mkdir()
            keep_abs = root / "keep"
            keep_abs.mkdir()
            (root / "relative-keep").mkdir()
            alias = root / "work-alias"
            alias.symlink_to(work, target_is_directory=True)
            cwd_spellings = [
                "", ".", "./", str(work), f"{work}/", f"{work}/.",
                f"{work}/../{work.name}", str(alias),
            ]
            preserved = [str(keep_abs), "../relative-keep"]

            def probe(pythonpath: str) -> str:
                env = {k: v for k, v in os.environ.items()
                       if k not in ("PYTHONPATH", "OMB_PYTHON_BIN")}
                env["PYTHONPATH"] = pythonpath
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", harness, str(script)],
                    cwd=work, env=env, capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = [line for line in result.stdout.splitlines()
                         if line.startswith("OMB_PYTHONPATH_PROBE=")]
                self.assertEqual(len(lines), 1, result.stdout)
                return lines[0].split("=", 1)[1]

            mixed = cwd_spellings[:1] + [cwd_spellings[1], preserved[0]] + cwd_spellings[2:]
            mixed += [preserved[1]]
            self.assertEqual(
                probe(os.pathsep.join(mixed)),
                os.pathsep.join(preserved),
            )
            self.assertEqual(probe(os.pathsep.join(cwd_spellings)), "<unset>")

    def test_validate_local_inputs_shared_owner_without_archive_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            local = root / "local"
            local.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", local, *args],
                                               env=vm.repo_profile.clean_git_env())

            inputs = [("--repo", str(local), ["--repo", str(local)])]
            with patch.object(vm, "_untracked_archive",
                              side_effect=AssertionError("archive built during prestart")):
                # No HEAD yet: prestart validation must fail before VM start.
                git("init", "-q", "-b", "main")
                git("config", "user.email", "t@example.org")
                git("config", "user.name", "T")
                git("remote", "add", "origin", "https://example.invalid/team/p.git")
                with self.assertRaises((ValueError, subprocess.SubprocessError)):
                    vm._validate_local_inputs(inputs)
                (local / "a").write_text("a\n")
                git("add", "a")
                git("commit", "-qm", "base")
                (local / "visible").write_text("new")
                self.assertEqual(vm._validate_local_inputs(inputs), str(local))
                (local / "auth.json").write_text("{}")
                with self.assertRaises(ValueError):
                    vm._validate_local_inputs(inputs)

    def test_run_remote_omb_exports_machinery_root_to_remote_runner(self):
        from dataclasses import replace
        from subprocess import CompletedProcess
        cfg = replace(self.cfg, remote_machinery_root="/srv/custom-machinery")
        with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
              patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
              patch.object(vm.subprocess, "run",
                           return_value=CompletedProcess([], 0)) as ssh,
              patch.object(vm, "pull_mirror")):
            self.assertEqual(vm.run_remote_omb(cfg, ["resume", "--due"]), 0)
        remote_cmd = ssh.call_args.args[0][-1]
        self.assertIn("OMB_REMOTE_MACHINERY_ROOT=/srv/custom-machinery", remote_cmd)

    def test_atomic_write_single_owner_and_canonical_diff_consolidation(self):
        from omb_runner import atomic_write, integrations, verifiers
        from omb_runner.config import RunnerConfig
        from omb_runner.verifiers import common as vcommon
        self.assertNotIn("--find-renames=50%", integrations.REVIEW_DIFF_OPTIONS)
        self.assertNotIn("-l1000", integrations.REVIEW_DIFF_OPTIONS)
        self.assertIn("--no-renames", integrations.REVIEW_DIFF_OPTIONS)
        self.assertIn("--unified=3", integrations.REVIEW_DIFF_OPTIONS)
        self.assertNotIn("--unified=3", integrations.CANONICAL_GIT_DIFF_FLAGS)
        self.assertEqual(vcommon.CANONICAL_GIT_DIFF_FLAGS, integrations.CANONICAL_GIT_DIFF_FLAGS)
        stat_cmd = vcommon._canonical_git_diff_cmd("/r", "--stat")
        self.assertEqual(stat_cmd, integrations.canonical_git_diff_cmd("/r", "--stat"))
        self.assertNotIn("--unified=3", stat_cmd)
        self.assertIn("--no-replace-objects", stat_cmd)
        patch_cmd = vcommon._canonical_git_diff_cmd("/r", "--binary", patch=True)
        self.assertEqual(patch_cmd, integrations.canonical_git_diff_cmd("/r", "--binary", patch=True))
        self.assertIn("--unified=3", patch_cmd)
        patch_flags = [tok for tok in patch_cmd[patch_cmd.index("diff") + 1:] if tok.startswith("--")]
        self.assertEqual(len(patch_flags), len(set(patch_flags)))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "snap.txt"
            vcommon._write_text_atomic(target, "lone\ud800surrogate\n")
            self.assertEqual(target.read_bytes(), b"lone?surrogate\n")
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            # Symlink targets are refused by the single owner.
            real = root / "real.txt"
            real.write_text("real")
            link = root / "link.txt"
            link.symlink_to(real)
            with self.assertRaises(ValueError):
                vcommon._write_text_atomic(link, "evil")
            self.assertEqual(real.read_text(), "real")
            # BaseException during replace must not leak the temp file.
            victim = root / "victim.txt"
            with patch.object(atomic_write.os, "replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    atomic_write.write_bytes_atomic(victim, b"x")
            self.assertEqual([p.name for p in root.iterdir()
                              if p.name.startswith(".victim")], [])
            # fdopen failure closes the mkstemp fd exactly once and removes the temp file.
            leaked = []
            closed = []
            real_close = os.close

            def fail_fdopen(fd, *a, **kw):
                leaked.append(fd)
                raise OSError("fdopen failed")

            def spy_close(fd):
                closed.append(fd)
                return real_close(fd)

            with (patch.object(atomic_write.os, "fdopen", side_effect=fail_fdopen),
                  patch.object(atomic_write.os, "close", side_effect=spy_close)):
                with self.assertRaises(OSError):
                    atomic_write.write_bytes_atomic(root / "fdopen-fail.txt", b"x")
            self.assertEqual(len(leaked), 1)
            self.assertEqual(closed, leaked)
            with self.assertRaises(OSError):
                os.fstat(leaked[0])
            self.assertEqual([p.name for p in root.iterdir()
                              if p.name.startswith(".fdopen-fail")], [])
            # json_text follows the single utf8_safe replacement policy.
            self.assertEqual(atomic_write.json_text({"p": "lone\ud800surrogate"}),
                             '{"p": "lone?surrogate"}')
            # Streamed merge diff delegates to the single streaming owner:
            # over-limit output truncates, nonzero exit raises.
            big = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x'*100)"]
            raw, truncated, prefix = vcommon._stream_merge_diff(big, dict(os.environ), 10)
            self.assertTrue(truncated)
            self.assertEqual((len(raw), prefix), (10, b"x" * 11))
            bad = [sys.executable, "-c", "import sys; sys.exit(3)"]
            with self.assertRaises(subprocess.CalledProcessError):
                vcommon._stream_merge_diff(bad, dict(os.environ), 10)

            # Regression (diff-stat-patch-leak): _capture_diff_bundle's diff("--stat")
            # must never emit unified patch hunks, must stay bounded under large/non-UTF-8
            # diffs, and must not pass duplicate flags in merge or worker review mode.
            repo = root / "diff-repo"
            repo.mkdir()
            git_env = vm.repo_profile.clean_git_env()

            def _git(*gargs):
                return subprocess.check_output(["git", "-C", str(repo), *gargs], env=git_env)

            _git("init", "-q", "-b", "main")
            _git("config", "user.email", "test@example.org")
            _git("config", "user.name", "Test")
            (repo / "latin.txt").write_bytes(b"line0\n")
            _git("add", "latin.txt")
            _git("commit", "-qm", "base")
            base_sha = _git("rev-parse", "HEAD").decode().strip()
            # Large non-UTF-8 text change (no NUL bytes -> treated as text by Git).
            (repo / "latin.txt").write_bytes(b"\xff\xfe" + b"payload-line\n" * 200)
            _git("add", "latin.txt")
            _git("commit", "-qm", "large-non-utf8")
            head_sha = _git("rev-parse", "HEAD").decode().strip()

            cfg = RunnerConfig(state_dir=root / "state")
            run_rec = {
                "run_id": "r-diff-stat",
                "repo_root": str(repo),
                "base_sha": base_sha,
                "current_sha": head_sha,
                "context": {"task_snapshot": {"write_paths": ["latin.txt"]}},
            }
            seen_cmds: list[list[str]] = []
            real_run = vcommon.subprocess.run

            def spy_run(cmd, *a, **kw):
                if isinstance(cmd, list) and "diff" in cmd:
                    seen_cmds.append(list(cmd))
                return real_run(cmd, *a, **kw)

            with (patch.object(verifiers, "MAX_FULL_DIFF_BYTES", 256),
                  patch.object(vcommon.subprocess, "run", side_effect=spy_run)):
                merge_bundle = vcommon._capture_diff_bundle(
                    cfg, run_rec, {"role": "code-reviewer"}, root / "run-merge", merge=True,
                )
                worker_bundle = vcommon._capture_diff_bundle(
                    cfg, run_rec, {"role": "code-reviewer"}, root / "run-worker", merge=False,
                )
            for bundle in (merge_bundle, worker_bundle):
                self.assertNotIn("diff --git ", bundle["diff_stat"])
                self.assertIn("latin.txt", bundle["diff_stat"])
                self.assertLess(len(bundle["diff_stat"]), 256)
            self.assertTrue(merge_bundle["file_truncated"])
            self.assertGreaterEqual(len(seen_cmds), 3)
            for cmd in seen_cmds:
                opts = [tok for tok in cmd[cmd.index("diff") + 1:] if tok.startswith("--") and tok != "--"]
                self.assertEqual(len(opts), len(set(opts)), f"duplicate flags in {cmd}")

    def test_mirror_never_extracts_links_or_parent_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, kind in [("../escape", tarfile.REGTYPE), ("bad", tarfile.SYMTYPE),
                               ("bad", tarfile.LNKTYPE), ("/absolute", tarfile.REGTYPE)]:
                stream = io.BytesIO()
                with tarfile.open(fileobj=stream, mode="w:gz") as tf:
                    info = tarfile.TarInfo(name)
                    info.type = kind
                    tf.addfile(info)
                with self.assertRaises(ValueError):
                    stream.seek(0)
                    archive.extract_gzip_tar(stream, Path(tmp), roots={"bad"})

    def test_explicit_db_and_local_only_commands_stay_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_db = root / "local.sqlite3"
            mirror_db = root / "mirror.sqlite3"
            _make_db(local_db, [])
            _make_db(mirror_db, ["vm-run-1"])

            target, args = decide_dispatch(
                ["--db", str(local_db), "work-item", "list", "--json"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
            )
            self.assertEqual(target, "local")
            self.assertEqual(args[0], "--db")

            target, _ = decide_dispatch(
                ["doctor"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
            )
            self.assertEqual(target, "local")

    def test_start_and_review_route_by_macos_and_remote_requirements(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_db = root / "local.sqlite3"
            mirror_db = root / "mirror.sqlite3"
            _make_db(local_db, [])
            _make_db(mirror_db, [])
            repo, _git = self._make_git_repo(root)

            # Non-remote repo stays local
            t, _ = decide_dispatch(
                ["review", "--repo", str(root), "--base", "origin/main"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
                repo_has_remote_fn=lambda _: False,
            )
            self.assertEqual(t, "local")

            # Remote git repo routes to VM
            t, _ = decide_dispatch(
                ["review", "--repo", str(repo), "--base", "main"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
                repo_has_remote_fn=lambda _: True,
            )
            self.assertEqual(t, "vm")

            # --verify-gui-live stays local
            t, _ = decide_dispatch(
                ["review", "--repo", "/workspace/app", "--verify-gui-live"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
                repo_has_remote_fn=lambda _: True,
            )
            self.assertEqual(t, "local")

            # Plan touching apps/macos/** stays local (canonical task_id field)
            plan_mac = root / "plan_mac.json"
            plan_mac.write_text(
                json.dumps({"tasks": [{"task_id": "T1", "write_paths": ["apps/macos/App.swift"]}]}),
                encoding="utf-8",
            )
            t, _ = decide_dispatch(
                ["start", "--plan", str(plan_mac), "--task-id", "T1", "--repo", "/workspace/app"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
                repo_has_remote_fn=lambda _: True,
            )
            self.assertEqual(t, "local")

            # Plan touching reader routes to VM (also supports legacy id field)
            plan_reader = root / "plan_reader.json"
            plan_reader.write_text(
                json.dumps({"tasks": [
                    {"task_id": "T1", "write_paths": ["apps/macos/App.swift"]},
                    {"id": "T2", "write_paths": ["tools/flow-reader/web/app.js"]},
                ]}),
                encoding="utf-8",
            )
            t, _ = decide_dispatch(
                ["start", "--plan", str(plan_reader), "--task-id", "T2", "--repo", str(repo)],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
                repo_has_remote_fn=lambda _: True,
            )
            self.assertEqual(t, "vm")

            # Explicit --local / --vm overrides strip flag and take precedence over OMB_EXEC_TARGET
            t, clean = decide_dispatch(
                ["--local", "review", "--repo", "/workspace/app"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={"OMB_EXEC_TARGET": "vm"},
                repo_has_remote_fn=lambda _: True,
            )
            self.assertEqual(t, "local")
            self.assertNotIn("--local", clean)

            t, clean = decide_dispatch(
                ["--vm", "review", "--repo", "/workspace/app"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={"OMB_EXEC_TARGET": "local"},
                repo_has_remote_fn=lambda _: False,
            )
            self.assertEqual(t, "vm")
            self.assertNotIn("--vm", clean)

            t, clean = decide_dispatch(
                ["--local", "--vm", "review", "--repo", "/workspace/app"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={"OMB_EXEC_TARGET": "local"},
                repo_has_remote_fn=lambda _: False,
            )
            self.assertEqual(t, "vm")
            self.assertNotIn("--local", clean)
            self.assertNotIn("--vm", clean)

    def test_run_id_status_uses_mirror_and_mutations_route_to_vm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_db = root / "local.sqlite3"
            mirror_db = root / "mirror.sqlite3"
            _make_db(local_db, ["local-run-1"])
            _make_db(mirror_db, ["vm-run-1"])

            t, _ = decide_dispatch(
                ["status", "--run-id", "local-run-1"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
            )
            self.assertEqual(t, "local")

            meta = root / "mirror_meta.json"
            meta.write_text(json.dumps({"target": ["some-other-project", self.cfg.zone, self.cfg.instance]}))
            for command in ("status", "approve", "resume"):
                t, _ = decide_dispatch([command, "--run-id", "vm-run-1"],
                                       remote_cfg=self.cfg, local_db=local_db, mirror_db=mirror_db, env={})
                self.assertEqual(t, "local")
            meta.write_text(json.dumps({"target": self.cfg.target}))
            from dataclasses import replace
            for cfg in (replace(self.cfg, user="other"), replace(self.cfg, remote_machinery_root="/srv/other")):
                t, _ = decide_dispatch(["approve", "--run-id", "vm-run-1"], remote_cfg=cfg,
                                       local_db=local_db, mirror_db=mirror_db, env={})
                self.assertEqual(t, "local")
            for cmd, env, expected in (("approve", {"OMB_RUNNER_DB": str(local_db)}, "local"),
                                       ("revoke-spec-successors", {}, "vm")):
                t, _ = decide_dispatch([cmd, "--run-id", "vm-run-1"], remote_cfg=self.cfg,
                                       local_db=local_db, mirror_db=mirror_db, env=env)
                self.assertEqual(t, expected)

            # Status uses the pinned snapshot regardless of cached power state.
            t, clean = decide_dispatch(
                ["status", "--run-id", "vm-run-1", "--history"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
            )
            self.assertEqual(t, "mirror_local")
            self.assertEqual(clean[:2], ["--db", str(mirror_db)])

            # Mutating approve for VM run routes to VM even when VM is TERMINATED
            t, _ = decide_dispatch(
                ["approve", "--run-id", "vm-run-1", "--run-now"],
                remote_cfg=self.cfg,
                local_db=local_db,
                mirror_db=mirror_db,
                env={},
            )
            self.assertEqual(t, "vm")

    def test_routing_uses_effective_single_value_options(self):
        # Runner's argparse uses the last value. The earlier repo and run
        # must never select the destination on behalf of the later ones.
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "runs.sqlite3"
            _make_db(db, ["local"])
            opts = {"remote_cfg": self.cfg, "env": {}, "local_db": db}
            route, _ = decide_dispatch(
                ["review", "--repo", "/remote", "--repo=/local"],
                repo_has_remote_fn=lambda p: p == "/remote", **opts,
            )
            self.assertEqual(route, "local")
            with patch.object(vm, "_open_mirror_snapshot") as mirror:
                route, _ = decide_dispatch(
                    ["approve", "--run-id=remote", "--run-id", "local"], **opts,
                )
            self.assertEqual(route, "local")
            mirror.assert_not_called()

    def test_missing_upload_value_fails_before_starting_the_vm(self):
        with patch.object(vm, "ensure_vm_running") as start:
            for tail in (["--plan"], ["--repo="], ["--catalog", "--readiness=local.json"]):
                with self.subTest(tail=tail), self.assertRaises(ValueError):
                    vm.run_remote_omb(self.cfg, ["start", *tail])
        start.assert_not_called()

    def test_remote_upload_ignores_superseded_repo_and_routing_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, current = root / "old", root / "current"
            for repo in (old, current):
                repo.mkdir()
                (repo / "route.json").write_text(repo.name)
            # Prestart validation requires the effective repo to be a real
            # git checkout with a strict origin (superseded old repo exempt).
            def _git(*a):
                return subprocess.check_output(["git", "-C", str(current), *a],
                                               env=vm.repo_profile.clean_git_env())
            _git("init", "-q", "-b", "main")
            _git("config", "user.email", "test@example.org")
            _git("config", "user.name", "Test")
            _git("remote", "add", "origin", "https://example.invalid/team/project.git")
            _git("add", "route.json")
            _git("commit", "-qm", "base")
            args = ["review", "--base", "HEAD", "--test-cmd", "one", "--test-cmd=two", "--repo", str(old), "--readiness=" + str(old / "route.json"),
                    "--repo=" + str(current), "--readiness", str(current / "route.json")]
            _real_run = subprocess.run
            def _fake_run(argv, **kwargs):
                if argv and argv[0] == "ssh":
                    return subprocess.CompletedProcess([], 0)
                return _real_run(argv, **kwargs)
            remote_home = root / "remote-home"
            remote_home.mkdir()

            def _fake_remote(_cfg, _ip, cmd, data=None, timeout=120):
                proc = _real_run(
                    ["/bin/sh", "-ec", cmd],
                    input=data,
                    env={**os.environ, "HOME": str(remote_home)},
                    capture_output=True,
                    check=True,
                )
                return proc.stdout.decode("utf-8").strip()

            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  patch.object(vm, "_remote_checked", side_effect=_fake_remote) as uploads,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=_fake_run) as ssh):
                self.assertEqual(vm.run_remote_omb(self.cfg, args), 0)
            sync.assert_called_once_with(self.cfg, "192.0.2.1", str(current.resolve()),
                                         preserve_refs=(_git("rev-parse", "HEAD").decode().strip(),), screened_repo=ANY)
            self.assertEqual([c.args[3] for c in uploads.call_args_list if len(c.args) > 3], [b"current"])
            command = shlex.split(ssh.call_args.args[0][-1])
            self.assertEqual(vm._extract_all_opt_values(command, "--test-cmd"), ["one", "two"])
            self.assertEqual(command.count("--repo"), 1)
            self.assertEqual(command[command.index("--repo") + 1], "/work/current")
            self.assertEqual(command.count("--readiness"), 1)
            self.assertNotIn(str(old), " ".join(command))

    def test_explicit_routing_inputs_are_uploaded_for_both_flag_spellings(self):
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_home = root / "custom-user-home"
            remote_home.mkdir()
            flags = ("--catalog", "--readiness", "--decision-file")
            files = [root / f"{flag[2:]}.json" for flag in flags]
            for index, path in enumerate(files):
                path.write_text(json.dumps({"value": index}))
            args = ["start", flags[0], str(files[0]), f"{flags[1]}={files[1]}", flags[2], str(files[2])]

            _real_run = subprocess.run

            def _fake_remote(_cfg, _ip, cmd, data=None, timeout=120):
                proc = _real_run(
                    ["/bin/sh", "-ec", cmd],
                    input=data,
                    env={**os.environ, "HOME": str(remote_home)},
                    capture_output=True,
                    check=True,
                )
                return proc.stdout.decode("utf-8").strip()

            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "_remote_checked", side_effect=_fake_remote) as uploads,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", return_value=CompletedProcess([], 0)) as ssh):
                self.assertEqual(vm.run_remote_omb(self.cfg, args), 0)
            remote_args = shlex.split(ssh.call_args.args[0][-1])
            for flag, name, uploaded in zip(flags, files, uploads.call_args_list[1:]):
                remote_file = remote_args[remote_args.index(flag) + 1]
                self.assertTrue(remote_file.startswith(f"{remote_home}/.cache/omb-staged/"))
                self.assertNotIn(f"/home/{self.cfg.user}/.cache/omb-staged/", remote_file)
                self.assertIn(remote_file, uploaded.args[2])
                self.assertEqual(uploaded.args[3], name.read_bytes())
                self.assertEqual(Path(remote_file).read_bytes(), name.read_bytes())

            # Invalid resolved staging directory paths from remote must be rejected before upload.
            for bad_stage in ("relative/.cache/omb-staged/x", "/tmp/../.cache/omb-staged/x",
                              "/etc/cron.d", ""):
                with (self.subTest(bad_stage=bad_stage),
                      patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                      patch.object(vm, "_remote_checked", return_value=bad_stage) as bad_uploads,
                      patch.object(vm, "pull_mirror")):
                    with self.assertRaisesRegex(ValueError, "unexpected VM staging directory path"):
                        vm.run_remote_omb(self.cfg, ["start", "--catalog", str(files[0])])
                    self.assertEqual(bad_uploads.call_count, 1)

    def test_final_mirror_timeout_preserves_remote_runner_exit_status(self):
        from contextlib import redirect_stderr
        from subprocess import CompletedProcess, TimeoutExpired
        for exit_code in (0, 10):
            with (self.subTest(exit_code=exit_code),
                  patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm.subprocess, "run", return_value=CompletedProcess([], exit_code)),
                  patch.object(vm, "pull_mirror", side_effect=TimeoutExpired("gcloud", 5)) as mirror,
                  redirect_stderr(io.StringIO()) as stderr):
                self.assertEqual(vm.run_remote_omb(self.cfg, ["resume", "--due"]), exit_code)
                mirror.assert_called_once_with(self.cfg, quiet=True, cache_ttl_sec=0, blocking=True)
                self.assertIn("final mirror refresh failed", stderr.getvalue())

    def test_mirror_snapshot_binds_the_database_to_the_exporting_vm(self):
        from dataclasses import replace
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            remote = root / "remote"
            cfg = replace(self.cfg, project="first-project", remote_machinery_root=str(remote))
            state = Path(cfg.remote_state_dir)
            state.mkdir(parents=True)
            _make_db(state / "runner.sqlite3", ["remote-run"])
            mirror = root / "mirror"
            db = mirror / "runner.sqlite3"
            running = {"target": cfg.target, "status": "RUNNING", "nat_ip": "192.0.2.1"}
            stopped = {"status": "TERMINATED"}
            with (patch.object(vm, "LOCAL_STATE_ROOT", root),
                  patch.object(vm, "LOCAL_MIRROR_DIR", mirror),
                  patch.object(vm, "LOCAL_MIRROR_DB", db),
                  patch.object(vm, "LOCAL_PULL_LOCK", root / "mirror.lock"),
                  patch.object(vm, "_read_instance_cache", return_value={}),
                  patch.object(vm, "_describe_instance", return_value=running) as describe,
                  patch.object(vm, "_ssh_base_args", return_value=["/bin/sh", "-c"])):
                vm.LOCAL_PULL_LOCK.symlink_to(root / "unexpected")
                with self.assertRaises(OSError):
                    vm.pull_mirror(cfg)
                self.assertFalse((root / "unexpected").exists())
                vm.LOCAL_PULL_LOCK.unlink()
                self.assertEqual(vm.pull_mirror(cfg), 0)
                meta = json.loads((mirror / "mirror_meta.json").read_text())
                self.assertEqual(meta["target"], cfg.target)
                import stat as _stat
                self.assertEqual(_stat.S_IMODE((mirror / "mirror_meta.json").stat().st_mode), 0o600)
                self.assertTrue(vm._run_id_in_sqlite(db, "remote-run"))
                describe.return_value = stopped
                for project, available in (("first-project", True), ("second-project", False)):
                    out = io.StringIO()
                    target = replace(cfg, project=project)
                    with redirect_stdout(out):
                        self.assertEqual(vm.cmd_status(target, as_json=True), 0)
                    status = json.loads(out.getvalue())
                    self.assertEqual(status["mirror_db_exists"], available)
                    self.assertEqual(status["mirror_synced_at"], meta["synced_at"] if available else None)

    def test_mirror_reception_rejects_oversize_output_before_extraction(self):
        command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'123456')"]
        with (tempfile.TemporaryFile() as stream, patch.object(archive, "MAX_ARCHIVE_BYTES", 5),
              patch.object(vm, "_ssh_base_args", return_value=command)):
            with self.assertRaisesRegex(ValueError, "compressed"):
                vm._receive_mirror(self.cfg, "192.0.2.1", "snapshot", stream)
            self.assertLessEqual(stream.tell(), 5)

    def test_offline_status_reads_pinned_generation_without_sqlite_sidecars(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "runner.sqlite3"
            fresh = root / "next.sqlite3"
            meta = root / "mirror_meta.json"
            for path, revision in ((db, "a" * 40), (fresh, "b" * 40)):
                with closing(store.connect(path)) as conn:
                    store.create_run(conn, run_id="vm-run", plan_id="plan", task_id="task",
                                     repo_root=tmp, base_sha=revision, context={})
                    conn.execute("PRAGMA journal_mode=DELETE")
            meta.write_text(json.dumps({"target": self.cfg.target, "snapshot_ns": 1}))
            expected = fresh.read_bytes()
            main = cli.main
            def refresh_before_status(*args, **kwargs):
                fresh.replace(db)
                meta.write_text(json.dumps({"target": self.cfg.target, "snapshot_ns": 2}))
                return main(*args, **kwargs)
            out = io.StringIO()
            with (patch.object(vm, "load_remote_config", return_value=self.cfg),
                  patch.object(vm, "_read_instance_cache", return_value={}),
                  patch.object(vm, "LOCAL_RUNNER_DB", root / "local.sqlite3"),
                  patch.dict(os.environ, {"OMB_IGNORE_HOST_ENV": "1"}, clear=True),
                  patch.object(vm, "LOCAL_MIRROR_DB", db),
                  patch.object(cli, "main", side_effect=refresh_before_status),
                  patch.object(store, "connect", side_effect=AssertionError("writable SQLite open")),
                  redirect_stdout(out)):
                self.assertEqual(vm.main(["dispatch", "--", "status", "--run-id", "vm-run", "--history"]), 0)
            self.assertEqual(json.loads(out.getvalue())["base_sha"], "a" * 40)
            self.assertEqual(db.read_bytes(), expected)
            self.assertFalse(list(root.glob("runner.sqlite3-*")))

    def test_mirror_archive_rejects_member_count_and_extracted_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w:gz") as tf:
                for name in ("runner.sqlite3", "reports_index.json"):
                    item = tarfile.TarInfo(name)
                    item.size = 3
                    tf.addfile(item, io.BytesIO(b"abc"))
            for limit, value in (("MAX_ARCHIVE_MEMBERS", 1), ("MAX_EXTRACTED_BYTES", 5)):
                dest = root / limit
                dest.mkdir()
                stream.seek(0)
                with patch.object(archive, limit, value), self.assertRaisesRegex(ValueError, "limit"):
                    archive.extract_gzip_tar(stream, dest, roots=set(vm._MIRROR_FILES))
                self.assertFalse((dest / "reports_index.json").exists())

    def test_rewrite_staged_file_copy_preserves_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "plan.json"
            task = dict(goal="Compare /workspace/app and /workspace/app-sibling",
                        verification=['test -d "/workspace/app/test" && test -d "/workspace/app sibling"'])
            orig_text = json.dumps({"project_root": "/workspace/app", "tasks": [task]})
            src.write_text(orig_text, encoding="utf-8")
            copied = vm._rewrite_staged_json(
                json.loads(src.read_text(encoding="utf-8")),
                {"/workspace": "/home/test/Developer", "/workspace/app": "/home/test/worktrees/lg-branch"},
                "--plan", {},
            )
            self.assertEqual(src.read_text(encoding="utf-8"), orig_text)
            plan = json.loads(copied)
            self.assertEqual(plan["project_root"], "/home/test/worktrees/lg-branch")
            self.assertEqual(plan["tasks"][0]["goal"], task["goal"])
            self.assertEqual(plan["tasks"][0]["verification"],
                ['test -d "/home/test/worktrees/lg-branch/test" && test -d "/home/test/Developer/app sibling"'])

    def test_phantom_deliver_and_evolve_stay_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "l.sqlite3"
            _make_db(db, [])
            for sub in ("deliver", "evolve"):
                t, _ = decide_dispatch([sub, "--repo", "/workspace/app"], remote_cfg=self.cfg,
                                       local_db=db, mirror_db=db, env={},
                                       repo_has_remote_fn=lambda _: True)
                self.assertEqual(t, "local", sub)

    def test_origin_helper_rejects_local_and_credentialed_urls(self):
        for bad in ("/local/path", "file:///tmp/x", "http://example.com/x",
                    "https://user:pass@example.com/x.git", ""):
            self.assertFalse(vm._valid_git_origin(bad), bad)
        for good in ("https://example.com/team/project.git", "git@github.com:team/project.git",
                     "ssh://git@example.com/team/project.git"):
            self.assertTrue(vm._valid_git_origin(good), good)

    def test_prestart_rejects_invalid_origin_and_symlink_input_before_vm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            def git(*a):
                return subprocess.check_output(["git", "-C", str(repo), *a],
                                               env=vm.repo_profile.clean_git_env())
            git("init", "-q", "-b", "main")
            git("config", "user.email", "test@example.org")
            git("config", "user.name", "Test")
            (repo / "a").write_text("x")
            git("add", "a")
            git("commit", "-qm", "base")
            git("remote", "add", "origin", "/local/path")
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaises(ValueError):
                    vm.run_remote_omb(self.cfg, ["start", "--repo", str(repo)])
                start.assert_not_called()
            # Symlinked staged input rejected pre-start even with no repo.
            link = root / "plan-link.json"
            target = root / "plan.json"
            target.write_text("{}")
            link.symlink_to(target)
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaises(ValueError):
                    vm.run_remote_omb(self.cfg, ["start", "--plan", str(link)])
                start.assert_not_called()

    def test_sync_repo_main_validates_local_repo_before_starting_vm(self):
        from dataclasses import replace
        cfg = replace(self.cfg, project="test-project")
        # Nonexistent path must fail before ensure_vm_running (no billing).
        with (patch.object(vm, "load_remote_config", return_value=cfg),
              patch.object(vm, "ensure_vm_running") as start):
            with self.assertRaises(FileNotFoundError):
                vm.main(["sync-repo", "/nonexistent/omb-test-repo"])
            start.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            def git(*a):
                return subprocess.check_output(["git", "-C", str(repo), *a],
                                               env=vm.repo_profile.clean_git_env())
            git("init", "-q", "-b", "main")
            git("config", "user.email", "test@example.org")
            git("config", "user.name", "Test")
            (repo / "a").write_text("x")
            git("add", "a")
            git("commit", "-qm", "base")
            # Invalid (local-path) origin must also fail pre-start.
            git("remote", "add", "origin", "/local/path")
            with (patch.object(vm, "load_remote_config", return_value=cfg),
                  patch.object(vm, "ensure_vm_running") as start):
                with self.assertRaises(ValueError):
                    vm.main(["sync-repo", str(repo)])
                start.assert_not_called()
            # Subdirectory of a repo must fail pre-start as well.
            sub = repo / "sub"
            sub.mkdir()
            with (patch.object(vm, "load_remote_config", return_value=cfg),
                  patch.object(vm, "ensure_vm_running") as start):
                with self.assertRaises(ValueError):
                    vm.main(["sync-repo", str(sub)])
                start.assert_not_called()
            # Valid repo: validation passes, then VM starts and sync runs.
            git("remote", "set-url", "origin", "https://example.invalid/team/project.git")
            out = io.StringIO()
            with (patch.object(vm, "load_remote_config", return_value=cfg),
                  patch.object(vm, "ensure_vm_running", return_value="192.0.2.1") as start,
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  redirect_stdout(out)):
                self.assertEqual(vm.main(["sync-repo", str(repo)]), 0)
            start.assert_called_once_with(cfg)
            sync.assert_called_once_with(cfg, "192.0.2.1", str(repo))
            self.assertIn("/work/current", out.getvalue())

    def test_ssh_probe_timeout_is_retried_within_boot_deadline(self):
        running = {"status": "RUNNING", "nat_ip": "192.0.2.1"}
        with (patch.object(vm, "_describe_instance", return_value=running),
              patch.object(vm, "_ssh_exec", side_effect=[subprocess.TimeoutExpired("ssh", 8),
                                                       subprocess.CompletedProcess([], 0)]) as probe,
              patch.object(vm.time, "sleep") as pause):
            self.assertEqual(vm.ensure_vm_running(self.cfg), running["nat_ip"])
        self.assertEqual(probe.call_count, 2)
        pause.assert_called_once()

        with (patch.object(vm, "_describe_instance", return_value=running),
              patch.object(vm, "_ssh_exec", side_effect=subprocess.TimeoutExpired("ssh", 1)) as probe,
              patch.object(vm.time, "monotonic", side_effect=[0, 0, 0, 1, 1]),
              patch.object(vm.time, "sleep")):
            with self.assertRaisesRegex(RuntimeError, "Timed out waiting for SSH"):
                vm.ensure_vm_running(self.cfg, wait_sec=1)
        probe.assert_called_once()
        self.assertLessEqual(probe.call_args.kwargs["timeout"], 1)

    def test_ensure_vm_running_starts_vm_that_finishes_stopping(self):
        from subprocess import CompletedProcess
        seq = [
            {"status": "STOPPING", "nat_ip": "192.0.2.1"},
            {"status": "TERMINATED", "nat_ip": ""},
            {"status": "RUNNING", "nat_ip": "192.0.2.1"},
        ]
        with (patch.object(vm, "_describe_instance", side_effect=seq),
              patch.object(vm.subprocess, "run", return_value=CompletedProcess([], 0)) as gcloud,
              patch.object(vm, "_ssh_exec", return_value=CompletedProcess([], 0)),
              patch("time.sleep", lambda *_a, **_k: None)):
            self.assertEqual(vm.ensure_vm_running(self.cfg, wait_sec=30), "192.0.2.1")
        argv = gcloud.call_args.args[0]
        self.assertIn("start", argv)

    def test_stop_cache_binds_full_target(self):
        from dataclasses import replace
        from subprocess import CompletedProcess
        cfg = replace(self.cfg, project="test-project")
        out = io.StringIO()
        with (patch.object(vm, "load_remote_config", return_value=cfg),
              patch.object(vm, "pull_mirror") as pull,
              patch.object(vm.subprocess, "run", return_value=CompletedProcess([], 0)),
              patch.object(vm, "_write_instance_cache") as write,
              redirect_stdout(out)):
            self.assertEqual(vm.main(["stop"]), 0)
        # Captured: cmd_stop prints to stdout, which must not trail the
        # unittest stderr summary under merged stdout+stderr capture.
        self.assertIn("STOPPED", out.getvalue())
        self.assertEqual(write.call_args.args[0]["target"], cfg.target)
        self.assertEqual(write.call_args.args[0]["status"], "TERMINATED")
        self.assertTrue(pull.call_args.kwargs.get("blocking"))

    def test_pull_mirror_blocking_waits_for_lock_but_quiet_does_not(self):
        import time as _time
        from dataclasses import replace as _replace
        cfg = _replace(self.cfg, project="test-project")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / "pull.lock"
            real_flock = fcntl.flock
            attempts = []

            def checked_flock(fd, flags):
                if flags != fcntl.LOCK_UN:
                    self.assertEqual(flags, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    attempts.append(flags)
                return real_flock(fd, flags)

            with (lock.open("w+b") as held,
                  patch.object(vm, "LOCAL_STATE_ROOT", root),
                  patch.object(vm, "LOCAL_MIRROR_DIR", root / "mirror"),
                  patch.object(vm, "LOCAL_PULL_LOCK", lock),
                  patch.object(fcntl, "flock", side_effect=checked_flock),
                  patch.object(vm, "time", wraps=_time) as clock,
                  patch.object(vm, "_read_instance_cache", return_value={}) as cache,
                  patch.object(vm, "_describe_instance",
                               return_value={"status": "TERMINATED", "nat_ip": ""}) as describe):
                real_flock(held, fcntl.LOCK_EX)
                clock.sleep.side_effect = AssertionError("quiet pull waited for the lock")
                self.assertEqual(vm.pull_mirror(cfg, quiet=True, cache_ttl_sec=0), 0)
                self.assertEqual(len(attempts), 1)
                clock.sleep.assert_not_called()
                cache.assert_not_called()
                describe.assert_not_called()

                # Release the real lock only on a retry, independent of scheduler timing.
                attempts.clear()
                clock.sleep.side_effect = lambda _: real_flock(held, fcntl.LOCK_UN)
                self.assertEqual(vm.pull_mirror(cfg, quiet=True, cache_ttl_sec=0, blocking=True), 0)
                self.assertEqual(len(attempts), 2)
                clock.sleep.assert_called_once()
                describe.assert_called_once()

    def _fake_ssh_run(self, argv, **kwargs):
        from subprocess import CompletedProcess as _CP
        if argv and argv[0] == "ssh":
            return _CP([], 0)
        return _REAL_SUBPROCESS_RUN(argv, **kwargs)

    def _dispatch(self, argv, db):
        return decide_dispatch(argv, remote_cfg=self.cfg, local_db=db, mirror_db=db,
                               env={}, repo_has_remote_fn=lambda _: True)[0]

    def test_tokenizer_option_values_are_never_flags(self):
        # Separate option-looking tokens are missing values, matching argparse.
        args = ["review", "--repo", "/workspace/app", "--goal", "--verify-gui-live",
                "--task-id", "watch"]
        self.assertEqual(vm._extract_all_opt_values(args, "--repo"), ["/workspace/app"])
        self.assertTrue(vm._has_cli_flag(args, "--verify-gui-live"))
        self.assertEqual(vm._cli_positionals(args), ["review"])
        args2 = ["approve", "--run-id", "r1", "--note", "--vm"]
        self.assertTrue(vm._has_cli_flag(args2, "--vm"))
        self.assertEqual(vm._cli_positionals(args2), ["approve"])
        # Everything after `--` is passthrough data, never a dispatcher flag.
        check_args = ["check", "findings", "--", "--vm"]
        self.assertFalse(vm._has_cli_flag(check_args, "--vm"))
        # Value-taking flags never consume a following option, so missing values
        # fail before any VM dispatch/start.
        for missing in (
            ["start", "--stage", "--vm"],
            ["work-item", "create", "--title", "--vm"],
            ["review", "--repo", "/workspace/app", "--decision-file", "--vm"],
            ["start", "--max-retries", "--vm"],
            ["review", "--repo", "/workspace/app", "--goal", "--verify-gui-live"],
        ):
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "missing value"):
                vm._upload_arguments(missing)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "d.sqlite3"
            _make_db(db, [])
            repo, _git = self._make_git_repo(Path(tmp))
            # Missing --goal value routes locally so Runner rejects it, while
            # attached/real values still dispatch to the VM.
            args[2] = str(repo)
            self.assertEqual(self._dispatch(args, db), "local")
            self.assertEqual(self._dispatch(
                ["review", "--base", "HEAD", "--repo", str(repo), "--goal", "plain goal"], db), "vm")
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaisesRegex(ValueError, "missing value"):
                    vm.run_remote_omb(self.cfg, args)
                start.assert_not_called()
            self.assertEqual(self._dispatch(
                ["review", "--base", "HEAD", "--repo", str(repo), "--goal=--vm"], db), "vm")
            # `check findings -- --vm` stays local and preserves `-- --vm`.
            target, cleaned = decide_dispatch(
                check_args, remote_cfg=self.cfg, local_db=db, mirror_db=db,
                env={}, repo_has_remote_fn=lambda _: True)
            self.assertEqual(target, "local")
            self.assertEqual(cleaned, check_args)

    def test_macos_gui_cli_args_route_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "d.sqlite3"
            _make_db(db, [])
            repo, _git = self._make_git_repo(Path(tmp))
            base = ["review", "--base", "HEAD", "--repo", str(repo)]
            for argv in (
                [*base, "--gui-artifact-path", "~/Applications/Foo.app/"],
                [*base, "--gui-artifact-path", "/tmp/Foo.app/Contents/MacOS/foo"],
                [*base, "--gui-artifact-path=apps/macos/build/Foo.app"],
                [*base, "--gui-build-cmd", "xcodebuild -project apps/macos/App.xcodeproj"],
                [*base, "--gui-launch-cmd=open /Applications/Foo.app"],
                [*base, "--test-cmd", "swiftc main.swift"],
            ):
                self.assertEqual(self._dispatch(argv, db), "local", argv)
            # Single-value GUI commands follow argparse (last value wins).
            self.assertEqual(self._dispatch(
                [*base, "--gui-build-cmd", "xcodebuild -scheme App",
                 "--gui-build-cmd", "make linux"], db), "vm")
            self.assertEqual(self._dispatch(
                [*base, "--gui-launch-cmd", "open /Applications/Foo.app",
                 "--gui-launch-cmd", "./dist/app-linux"], db), "vm")

    def test_verify_spec_screening_routes_local_and_fails_prestart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "d.sqlite3"
            _make_db(db, [])
            repo, _git = self._make_git_repo(root)
            cases = {
                "gui_live": [{"role": "g", "strategy": "gui-live"}],
                "gui_external": [{"role": "g", "strategy": "gui-external"}],
                "copy_ignored": [{"role": "c", "strategy": "code-test-isolated",
                                  "copy_ignored_paths": ["vendor/x"]}],
                "mac_artifact": [{"role": "g", "strategy": "gui-background",
                                  "artifact_path": "/tmp/Foo.app/Contents/MacOS/foo"}],
                "mac_test": [{"role": "c", "strategy": "code-test-isolated",
                              "test_commands": ["swiftc x.swift"]}],
                "external_acceptance": [{"role": "g", "strategy": "gui-external",
                                         "acceptance_plan_path": "/etc/outside/plan.json"}],
                "external_skill": [{"role": "d", "strategy": "gui-design",
                                    "design_skills": ["/etc/outside/skill.md"]}],
            }
            for name, specs in cases.items():
                spec_path = root / f"{name}.json"
                spec_path.write_text(json.dumps(specs))
                argv = ["review", "--repo", str(repo), "--verify-spec", str(spec_path)]
                self.assertEqual(self._dispatch(argv, db), "local", name)
                with patch.object(vm, "ensure_vm_running") as start:
                    with self.assertRaises(ValueError, msg=name):
                        vm.run_remote_omb(self.cfg, argv)
                    start.assert_not_called()
            # Invalid and missing specs fail pre-start (never billed).
            bad = root / "bad.json"
            bad.write_text("{nope")
            for spec_arg in (str(bad), str(root / "missing.json")):
                argv = ["review", "--repo", str(repo), "--verify-spec", spec_arg]
                self.assertEqual(self._dispatch(argv, db), "local")
                with patch.object(vm, "ensure_vm_running") as start:
                    with self.assertRaises((ValueError, OSError)):
                        vm.run_remote_omb(self.cfg, argv)
                    start.assert_not_called()
            # A clean code-test spec still routes to the VM.
            clean = root / "clean.json"
            clean.write_text(json.dumps([{"role": "c", "strategy": "code-test-isolated",
                                          "test_commands": ["python3 -m unittest"]}]))
            self.assertEqual(self._dispatch(
                ["review", "--base", "HEAD", "--repo", str(repo), "--verify-spec", str(clean)], db), "vm")

    def test_copy_ignored_cli_and_profile_route_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "d.sqlite3"
            _make_db(db, [])
            self.assertEqual(self._dispatch(
                ["start", "--repo", "/workspace/app", "--copy-ignored-path", "vendor/x"], db), "local")
            repo, git = self._make_git_repo(root)
            base_profile = {
                "branch_base_ref": "main",
                "verification_policy": {
                    "version": 1, "merge_review_profile": "p",
                    "stages": {s: {"test_commands": ["true"], "verifiers": []}
                               for s in ("slice", "pr", "merge")},
                },
            }
            plan = root / "plan.json"
            plan.write_text(json.dumps({"tasks": [{"task_id": "t1", "write_paths": ["src/app.py"]}]}))
            start = ["start", "--repo", str(repo), "--plan", str(plan), "--task-id", "t1"]
            (repo / ".omb-runner.json").write_text(json.dumps(base_profile))
            self.assertEqual(self._dispatch(start, db), "vm")
            # Only the slice-stage copy requirement should change this decision.
            slice_profile = json.loads(json.dumps(base_profile))
            slice_profile["verification_policy"]["stages"]["slice"]["verifiers"] = [
                {"role": "c", "strategy": "code-test-isolated", "profile": "p",
                 "copy_ignored_paths": ["vendor/x"]}]
            (repo / ".omb-runner.json").write_text(json.dumps(slice_profile))
            self.assertEqual(self._dispatch(start, db), "local")
            self.assertIn("copy_ignored_paths", vm._dispatch_blocker_reason(start) or "")
            self.assertEqual(self._dispatch(["review", "--repo", str(repo)], db), "vm")
            # PR stage copy_ignored_paths blocks `review`.
            pr_profile = json.loads(json.dumps(base_profile))
            pr_profile["verification_policy"]["stages"]["pr"]["verifiers"] = [
                {"role": "c", "strategy": "code-test-isolated", "profile": "p",
                 "copy_ignored_paths": ["vendor/x"]}]
            (repo / ".omb-runner.json").write_text(json.dumps(pr_profile))
            self.assertEqual(self._dispatch(["review", "--repo", str(repo)], db), "local")
            reason = vm._dispatch_blocker_reason(["review", "--repo", str(repo)])
            self.assertIsNotNone(reason)
            self.assertIn("copy_ignored_paths", reason)
            # Policy verifier macOS test_commands and external design_skills are also screened.
            mac_profile = json.loads(json.dumps(base_profile))
            mac_profile["verification_policy"]["stages"]["pr"]["verifiers"] = [
                {"role": "c", "strategy": "code-test-isolated", "profile": "p",
                 "test_commands": ["swiftc app.swift"]}]
            (repo / ".omb-runner.json").write_text(json.dumps(mac_profile))
            self.assertEqual(self._dispatch(["review", "--repo", str(repo)], db), "local")
            gui_profile = json.loads(json.dumps(base_profile))
            gui_profile["gui_test"] = {"design_skills": ["/etc/outside/skill.md"]}
            (repo / ".omb-runner.json").write_text(json.dumps(gui_profile))
            reason = vm._dispatch_blocker_reason(["review", "--repo", str(repo)])
            self.assertIsNotNone(reason)
            self.assertIn("design_skills", reason)
            # Trusted base policy for exact-candidate merge review is enforced even when
            # working-tree .omb-runner.json is clean.
            merge_base_profile = json.loads(json.dumps(base_profile))
            merge_base_profile["verification_policy"]["stages"]["merge"]["verifiers"] = [
                {"role": "c", "strategy": "code-test-isolated", "profile": "p",
                 "copy_ignored_paths": ["vendor/secret"]}]
            (repo / ".omb-runner.json").write_text(json.dumps(merge_base_profile))
            git("add", ".omb-runner.json")
            git("commit", "-qm", "base policy")
            base_sha = git("rev-parse", "HEAD").decode().strip()
            (repo / ".omb-runner.json").write_text(json.dumps(base_profile))
            git("add", ".omb-runner.json")
            git("commit", "-qm", "candidate removes copy_ignored_paths")
            cand_sha = git("rev-parse", "HEAD").decode().strip()
            merge_argv = ["review", "--repo", str(repo), "--stage", "merge",
                          "--base", base_sha, "--candidate-sha", cand_sha]
            self.assertEqual(self._dispatch(merge_argv, db), "local")
            reason = vm._dispatch_blocker_reason(merge_argv)
            self.assertIsNotNone(reason)
            self.assertIn("copy_ignored_paths", reason)

    def _make_git_repo(self, root: Path):
        repo = root / "repo"
        repo.mkdir()
        def git(*a, cwd=None):
            return subprocess.check_output(["git", "-C", str(cwd or repo), *a],
                                           env=vm.repo_profile.clean_git_env())
        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@example.org")
        git("config", "user.name", "T")
        (repo / "a.txt").write_text("base\n")
        git("add", ".")
        git("commit", "-qm", "base")
        git("remote", "add", "origin", "https://example.invalid/team/project.git")
        return repo, git

    def _screened_base_refs(self, inputs):
        prepared = {}
        reason = vm._dispatch_blocker_reason([tok for _, _, tokens in inputs for tok in tokens], prepared=prepared)
        if reason:
            raise ValueError(reason)
        return prepared["refs"]

    def test_base_refs_resolve_locally_and_rewrite_to_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            base_sha = git("rev-parse", "HEAD").decode().strip()
            git("branch", "feature-base")
            (repo / "a.txt").write_text("head\n")
            git("commit", "-qam", "head")
            inputs = vm._upload_arguments(
                ["review", "--repo", str(repo), "--base=feature-base"])
            sha_map = self._screened_base_refs(inputs)
            self.assertEqual(sha_map.get("feature-base"), base_sha)
            # Nonexistent refs AND nonexistent full 40-char SHAs fail pre-start.
            missing_sha = "f" * 40
            self.assertIsNone(vm._resolve_ref_sha(repo, missing_sha))
            for bad_ref in ("no-such-ref", missing_sha):
                with self.assertRaises(ValueError, msg=bad_ref):
                    self._screened_base_refs(vm._upload_arguments(
                        ["review", "--repo", str(repo), "--base", bad_ref]))
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=self._fake_ssh_run) as ssh):
                self.assertEqual(vm.run_remote_omb(
                    self.cfg, ["review", "--repo", str(repo), "--base=feature-base"]), 0)
            self.assertEqual(sync.call_args.kwargs["preserve_refs"], (base_sha,))
            remote_cmd = ssh.call_args.args[0][-1]
            self.assertIn(f"--base={base_sha}", remote_cmd)
            self.assertNotIn("feature-base", remote_cmd)

    def test_profile_branch_base_ref_injected_only_when_needed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            base_sha = git("rev-parse", "HEAD").decode().strip()
            git("branch", "local-only-base")
            (repo / ".omb-runner.json").write_text(json.dumps({
                "branch_base_ref": "local-only-base",
                "verification_policy": {"version": 1, "merge_review_profile": "p",
                                        "stages": {s: {"test_commands": ["true"]}
                                                   for s in ("slice", "pr", "merge")}},
            }))
            git("add", ".omb-runner.json")
            git("commit", "-qm", "profile")
            # `review` without --base pins and injects --base <sha>.
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=self._fake_ssh_run) as ssh):
                self.assertEqual(vm.run_remote_omb(
                    self.cfg, ["review", "--repo", str(repo)]), 0)
            self.assertEqual(sync.call_args.kwargs["preserve_refs"], (base_sha,))
            tokens = shlex.split(ssh.call_args.args[0][-1])
            self.assertEqual(vm._extract_opt_value(tokens, "--base"), base_sha)
            # `start --stage pr` without --review-base pins and injects --review-base <sha>.
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=self._fake_ssh_run) as ssh):
                self.assertEqual(vm.run_remote_omb(
                    self.cfg, ["start", "--repo", str(repo), "--stage", "pr"]), 0)
            self.assertEqual(sync.call_args.kwargs["preserve_refs"], (base_sha,))
            tokens = shlex.split(ssh.call_args.args[0][-1])
            self.assertEqual(vm._extract_opt_value(tokens, "--review-base"), base_sha)
            # Broken profile ref does NOT block when explicit --base wins or on slice stage.
            (repo / ".omb-runner.json").write_text(json.dumps({"branch_base_ref": "does-not-exist"}))
            git("add", ".omb-runner.json")
            git("commit", "-qm", "broken profile ref")
            self.assertEqual(self._screened_base_refs(
                vm._upload_arguments(["review", "--repo", str(repo), "--base", base_sha])),
                {base_sha: base_sha})
            self.assertEqual(self._screened_base_refs(
                vm._upload_arguments(["start", "--repo", str(repo)])), {})

    def test_sync_bundles_unpushed_non_ancestor_base(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            origin_url = "https://example.invalid/team/project.git"
            bare_origin = root / "origin.git"
            subprocess.check_call(["git", "init", "--bare", "-q", str(bare_origin)],
                                  env=vm.repo_profile.clean_git_env())
            git("push", "-q", str(bare_origin), "main:refs/heads/main")
            origin_main_sha = git("rev-parse", "HEAD").decode().strip()

            # Case 1: both HEAD and divergent base are missing from origin.
            git("checkout", "-q", "-b", "feature-base")
            (repo / "baseonly.txt").write_text("baseonly\n")
            git("add", "baseonly.txt")
            git("commit", "-qm", "local base only")
            base_sha = git("rev-parse", "HEAD").decode().strip()
            git("checkout", "-q", "main")
            (repo / "a.txt").write_text("head\n")
            git("commit", "-qam", "unpushed head")
            head_sha = git("rev-parse", "HEAD").decode().strip()

            def run_sync(remote_name: str, preserve_refs):
                cfg = RemoteVmConfig(enabled=True, project="test",
                                     remote_worktrees_root=str(root / remote_name),
                                     remote_machinery_root=str(root / "tools"))

                def offline_ssh(_cfg, _ip, command, **kwargs):
                    env = dict(vm.repo_profile.clean_git_env(), GIT_ALLOW_PROTOCOL="file",
                               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{bare_origin}.insteadOf",
                               GIT_CONFIG_VALUE_0=origin_url)
                    command = command.replace("remote get-url origin", "config remote.origin.url")
                    return subprocess.run(["/bin/sh", "-ec", command], input=kwargs.get("stdin_data"),
                                          env=env, capture_output=True)
                with patch.object(vm, "_ssh_exec", side_effect=offline_ssh):
                    return Path(vm.sync_repo_to_vm(cfg, "192.0.2.1", str(repo),
                                                  preserve_refs=preserve_refs))

            _install_offline_runner_source(root / "tools")
            dst1 = run_sync("remote-both", (base_sha,))
            self.assertEqual(subprocess.check_output(
                ["git", "-C", str(dst1), "rev-parse", "HEAD"],
                env=vm.repo_profile.clean_git_env()).decode().strip(), head_sha)
            self.assertEqual(subprocess.check_output(
                ["git", "-C", str(dst1), "cat-file", "-t", base_sha],
                env=vm.repo_profile.clean_git_env()).decode().strip(), "commit")

            # Case 2: HEAD is already on origin, ONLY divergent base is missing.
            git("push", "-q", str(bare_origin), "main:refs/heads/main")
            dst2 = run_sync("remote-base-only", (base_sha,))
            self.assertEqual(subprocess.check_output(
                ["git", "-C", str(dst2), "cat-file", "-t", base_sha],
                env=vm.repo_profile.clean_git_env()).decode().strip(), "commit")
            self.assertEqual(subprocess.check_output(
                ["git", "-C", str(dst2), "cat-file", "-t", origin_main_sha],
                env=vm.repo_profile.clean_git_env()).decode().strip(), "commit")

            # Case 3: base is on origin, ONLY HEAD is missing.
            git("push", "-q", str(bare_origin), "feature-base:refs/heads/feature-base")
            (repo / "a.txt").write_text("head2\n")
            git("commit", "-qam", "unpushed head 2")
            head2_sha = git("rev-parse", "HEAD").decode().strip()
            dst3 = run_sync("remote-head-only", (base_sha,))
            self.assertEqual(subprocess.check_output(
                ["git", "-C", str(dst3), "rev-parse", "HEAD"],
                env=vm.repo_profile.clean_git_env()).decode().strip(), head2_sha)
            self.assertEqual(subprocess.check_output(
                ["git", "-C", str(dst3), "rev-parse", f"refs/omb-vm-base/{base_sha}"],
                env=vm.repo_profile.clean_git_env()).decode().strip(), base_sha)

            # Local repo refs must never be polluted with temporary bundle refs.
            leaked = git("for-each-ref", "refs/omb-vm-bundle").decode().strip()
            self.assertEqual(leaked, "")

    def test_submodule_repo_fails_prestart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "d.sqlite3"
            _make_db(db, [])
            repo, git = self._make_git_repo(root)
            sub = root / "subsrc"
            sub.mkdir()
            def sgit(*a):
                return subprocess.check_output(["git", "-C", str(sub), *a],
                                               env=vm.repo_profile.clean_git_env())
            sgit("init", "-q", "-b", "main")
            sgit("config", "user.email", "t@example.org")
            sgit("config", "user.name", "T")
            (sub / "s.txt").write_text("s\n")
            sgit("add", ".")
            sgit("commit", "-qm", "sub")
            subprocess.run(["git", "-C", str(repo), "-c", "protocol.file.allow=always",
                            "submodule", "add", "-q", str(sub), "submod"],
                           env=vm.repo_profile.clean_git_env(), check=True, timeout=60)
            # Auto-dispatch routes submodule repos locally (per REMOTE_VM.md).
            self.assertEqual(self._dispatch(["review", "--repo", str(repo)], db), "local")
            # Forced --vm still fails pre-start before billing.
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaises(ValueError):
                    vm.run_remote_omb(self.cfg, ["review", "--repo", str(repo)])
                start.assert_not_called()

    def test_cli_command_and_path_args_remap_preserving_form(self):
        from subprocess import CompletedProcess
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, _git = self._make_git_repo(root)
            (repo / "skills").mkdir()
            (repo / "skills" / "s.md").write_text("Design constraints")
            current = str(repo)
            args = ["review", "--base", "HEAD", "--repo", current,
                    "--test-cmd", f"python3 {current}/run.py",
                    f"--test-cmd={current}/other.py --flag",
                    "--gui-build-cmd", f"make -C {current}",
                    f"--gui-launch-cmd={current}/dist/launch",
                    "--gui-artifact-path", f"{current}/dist/app.bin",
                    "--gui-design-skill", f"{current}/skills/s.md"]
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current"),
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=self._fake_ssh_run) as ssh):
                self.assertEqual(vm.run_remote_omb(self.cfg, args), 0)
            tokens = shlex.split(ssh.call_args.args[0][-1])
            self.assertEqual(vm._extract_all_opt_values(tokens, "--test-cmd"),
                             ["python3 /work/current/run.py", "/work/current/other.py --flag"])
            self.assertEqual(vm._extract_opt_value(tokens, "--gui-build-cmd"),
                             "make -C /work/current")
            self.assertEqual(vm._extract_opt_value(tokens, "--gui-launch-cmd"),
                             "/work/current/dist/launch")
            self.assertEqual(vm._extract_opt_value(tokens, "--gui-artifact-path"),
                             "/work/current/dist/app.bin")
            self.assertEqual(vm._extract_opt_value(tokens, "--gui-design-skill"),
                             "/work/current/skills/s.md")
            self.assertIn("--test-cmd=/work/current/other.py --flag", tokens)
            self.assertNotIn(current, " ".join(tokens[tokens.index(self.cfg.remote_runner_bin):]))
            # External design skill outside every synced prefix stays local.
            with tempfile.TemporaryDirectory() as ext:
                db = root / "d.sqlite3"
                _make_db(db, [])
                skill = str(Path(ext) / "skill.md")
                self.assertEqual(self._dispatch(
                    ["review", "--repo", "/workspace/app",
                     "--gui-design-skill", skill], db), "local")

    def test_rewrite_spec_review_base_and_copy_ignored_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "spec.json"
            src.write_text(json.dumps([{
                "role": "c", "strategy": "code-test-isolated",
                "copy_ignored_paths": ["vendor/x"],
                "review_base": "  feature-base  ",
                "test_commands": ["python3 /workspace/app/t.py"],
            }]))
            raw, _ = vm._load_verify_spec_snapshot(str(src))
            copied = vm._rewrite_staged_json(
                raw, {"/workspace/app": "/work/current"}, "--verify-spec", {"feature-base": "a" * 40},
            )
            spec = json.loads(copied)[0]
            self.assertEqual(spec["copy_ignored_paths"], ["vendor/x"])
            self.assertEqual(spec["review_base"], "a" * 40)
            self.assertEqual(spec["test_commands"], ["python3 /work/current/t.py"])

    def test_gui_path_screening_and_remapping_consistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            sibling_skill = home / "Developer" / "unsynced-sibling" / "skill.md"
            sibling_plan = home / "Developer" / "unsynced-sibling" / "plan.json"
            repo = home / "repo"
            repo.mkdir()
            with patch.dict(os.environ, {"HOME": str(home)}):
                # Unsynced sibling under ~/Developer is external.
                self.assertTrue(vm._is_external_local_ref(str(sibling_skill), repo))
                self.assertTrue(vm._is_external_local_ref("~/Developer/unsynced-sibling/skill.md", repo))
                self.assertTrue(vm._is_external_local_ref(str(sibling_plan), repo))
                # Repo-internal ~ and $HOME paths pass screening AND remap.
                self.assertFalse(vm._is_external_local_ref("~/repo/skills/s.md", repo))
                self.assertFalse(vm._is_external_local_ref("$HOME/repo/skills/s.md", repo))
                pmap = {alias: "/work/current" for alias in vm._repo_path_aliases(repo)}
                self.assertEqual(vm._remap_path("~/repo/skills/s.md", pmap), "/work/current/skills/s.md")
                self.assertEqual(vm._remap_path("$HOME/repo/skills/s.md", pmap), "/work/current/skills/s.md")
        # macOS /tmp -> /private/tmp symlink alias resolves consistently.
        if Path("/tmp").resolve() == Path("/private/tmp"):
            with tempfile.TemporaryDirectory(dir="/tmp") as tmp_alias:
                repo_resolved = Path(tmp_alias).resolve()
                repo_alias = Path("/tmp") / repo_resolved.name
                self.assertFalse(vm._is_external_local_ref(str(repo_alias / "skills" / "s.md"), repo_resolved))
                pmap = {alias: "/work/current" for alias in vm._repo_path_aliases(repo_resolved)}
                self.assertEqual(vm._remap_path(str(repo_alias / "skills" / "s.md"), pmap),
                                 "/work/current/skills/s.md")

    def test_code_test_isolated_remaps_abs_repo_path_to_worktree(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from omb_runner import config as runner_config, verifiers
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            (repo / "test").mkdir()
            # In the synced checkout the test fails (exit 1).
            test_file = repo / "test" / "test_sample.py"
            test_file.write_text(
                "import unittest\n"
                "class Sample(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.fail('synced checkout')\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            )
            git("add", "test/test_sample.py")
            git("commit", "-qm", "add failing test")
            sha = git("rev-parse", "HEAD").decode().strip()
            cfg = runner_config.RunnerConfig.from_env(state_dir=root / "state")
            ctx = {"review_only": True, "review_base_ref": sha,
                   "task_snapshot": {"goal": "g", "acceptance": [], "write_paths": []}}
            run = {"run_id": "r-iso", "task_id": "t1", "repo_root": str(repo),
                   "base_sha": sha, "current_sha": sha, "context": ctx}
            spec = {"role": "code-tester", "strategy": "code-test-isolated",
                    "test_commands": [
                        f"{shlex.quote(sys.executable)} {shlex.quote(str(test_file))}",
                        f"{shlex.quote(sys.executable)} {shlex.quote(str(test_file.parent))}/test_*.py",
                    ],
                    "test_paths": ["test/**"], "export_test_patch": False,
                    "scope_deterministic_tests": False}
            cand = {"id": "fake-cand", "executor": "fake", "model": "m", "quota_group": "g"}

            def fake_run_cli(req, _cfg):
                # Edit the isolated worktree's copy to pass; synced checkout stays failing.
                (Path(req.repo_root) / "test" / "test_sample.py").write_text(
                    "import unittest\n"
                    "class Sample(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(True)\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n"
                )
                return SimpleNamespace(
                    status="ok", exit_code=0, session_id=None,
                    stdout_log_path=None, stderr_log_path=None, error_detail=None,
                    structured_output={
                        "role": "code-tester", "verdict": "pass", "findings": [],
                        "checked_sha": sha, "evidence": [], "unverified_items": [],
                        "next_action": "none",
                    },
                )

            with patch.object(verifiers, "run_cli", side_effect=fake_run_cli):
                _recs, status, _err = verifiers.run_specialized_verifier(
                    MagicMock(), cfg, run, ctx, spec,
                    pick_candidate_fn=lambda _c, _s: cand,
                    next_attempt_fn=lambda _conn, _rid, _step: 1,
                    now_fn=lambda: 1000,
                )
            self.assertEqual(status, "done")
            self.assertEqual(ctx["verification_results"]["code-tester"]["verdict"], "pass",
                             ctx["verification_results"]["code-tester"])
            # Synced checkout file was untouched (still failing).
            self.assertIn("synced checkout", test_file.read_text())

    def test_admission_guard_blocks_fenced_vm_and_touches_activity(self):
        import time as _time
        from dataclasses import replace
        with _vm_workspace() as tmp:
            root = Path(tmp)
            cfg = replace(self.cfg, remote_machinery_root=str(root / "mach"))
            locks = Path(cfg.remote_state_dir) / "locks"
            locks.mkdir(parents=True)
            lock_path = locks / "admission.lock"
            activity = locks / "transfer.activity"
            # Pre-existing EXPIRED transfer.activity must have its mtime refreshed!
            activity.write_text("")
            old = _time.time() - 7200
            os.utime(activity, (old, old))
            probe = (
                "import fcntl, sys\n"
                "with open(sys.argv[1], 'r+b') as fd:\n"
                "    try:\n"
                "        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    except BlockingIOError:\n"
                "        print('ran-locked', end='')\n"
                "    else:\n"
                "        sys.exit(99)\n"
            )
            probe_body = shlex.join(["python3", "-I", "-B", "-c", probe, str(lock_path)])
            lock_path.touch(mode=0o600)
            unlocked = subprocess.run(["/bin/sh", "-ec", probe_body], capture_output=True, text=True)
            self.assertEqual(unlocked.returncode, 99, unlocked.stderr)
            self.assertEqual(unlocked.stdout, "")
            lock_path.unlink()  # The guard must still create the lock on first use.
            cmd = vm._remote_admission_command(cfg, probe_body)
            self.assertIn("admission.lock", cmd)
            self.assertIn("transfer.activity", cmd)
            res = subprocess.run(["/bin/sh", "-ec", cmd], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout, "ran-locked")
            self.assertGreater(_time.time() - activity.stat().st_mtime, -5.0)
            self.assertLess(_time.time() - activity.stat().st_mtime, 60.0)
            # Also verify the real rsync guard script transfers through rsync and refreshes mtime.
            rsync_bin = shutil.which("rsync")
            if rsync_bin:
                os.utime(activity, (old, old))
                guard = root / "rsync-guard"
                guard.write_bytes(vm._remote_rsync_guard_script(cfg))
                guard.chmod(0o700)
                fake_ssh = root / "fake-ssh"
                fake_ssh.write_text("#!/bin/sh\nshift\nexec \"$@\"\n")
                fake_ssh.chmod(0o700)
                src = root / "rsrc"; src.mkdir()
                dst = root / "rdst"; dst.mkdir()
                (src / "f.txt").write_text("payload")
                rp = subprocess.run(
                    [rsync_bin, "-az", f"--rsync-path={guard}", "-e", str(fake_ssh),
                     f"{src}/", f"local:{dst}/"],
                    capture_output=True, text=True,
                )
                self.assertEqual(rp.returncode, 0, rp.stderr)
                self.assertEqual((dst / "f.txt").read_text(), "payload")
                self.assertLess(_time.time() - activity.stat().st_mtime, 60.0)
            boot = Path("/proc/sys/kernel/random/boot_id")
            if boot.is_file():
                lock_path.write_bytes(boot.read_bytes())
                res = subprocess.run(["/bin/sh", "-ec", cmd], capture_output=True, text=True)
                self.assertEqual(res.returncode, 75)
                self.assertNotIn("ran-locked", res.stdout)

    def test_sync_machinery_rsync_uses_admission_guard(self):
        from dataclasses import replace
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            cfg = replace(self.cfg, project="test",
                          remote_machinery_root=str(root / "mach"),
                          remote_workspaces_root=str(root / "ws"))
            guard_path = str(root / "omb-rsync-guard.test")
            captured_cmds: list[list[str]] = []

            def fake_remote(_cfg, _ip, command, data=None, timeout=120):
                if data is not None and b"omb-rsync-guard" in command.encode():
                    return guard_path
                return ""

            def fake_run(argv, **kwargs):
                if argv and argv[0] == "rsync":
                    captured_cmds.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0)
                return _REAL_SUBPROCESS_RUN(argv, **kwargs)

            unlinks: list[str] = []
            def fake_ssh(_cfg, _ip, command, **kwargs):
                unlinks.append(command)
                return subprocess.CompletedProcess([], 0)

            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "_ssh_base_args", return_value=["ssh", "u@192.0.2.1"]),
                  patch.object(vm, "_remote_checked", side_effect=fake_remote),
                  patch.object(vm, "_ssh_exec", side_effect=fake_ssh),
                  patch.object(vm.subprocess, "run", side_effect=fake_run)):
                self.assertEqual(vm.sync_machinery_to_vm(cfg), 0)
            self.assertGreaterEqual(len(captured_cmds), 3)
            for argv in captured_cmds:
                self.assertIn(f"--rsync-path={guard_path}", argv)
            self.assertTrue(any(f"unlink {guard_path}" in cmd for cmd in unlinks))

    def test_ssh_control_path_isolated_per_full_target(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp, patch.object(vm, "LOCAL_CM_DIR", Path(tmp)):
            base = replace(self.cfg, project="p1", zone="z1", instance="vm1", user="u1")
            def control_path(cfg, ip="192.0.2.1"):
                args = vm._ssh_base_args(cfg, ip)
                return next(a.split("=", 1)[1] for a in args if a.startswith("ControlPath="))
            path = control_path(base)
            self.assertEqual(path, control_path(base))
            self.assertNotIn("%C", path)
            self.assertNotEqual(path, control_path(replace(base, project="p2")))
            self.assertNotEqual(path, control_path(replace(base, instance="vm2")))
            self.assertNotEqual(path, control_path(replace(base, user="u2")))
            self.assertNotEqual(path, control_path(replace(base, zone="z2")))
            self.assertNotEqual(path, control_path(base, "192.0.2.2"))

    def test_repo_profile_uses_single_loader_state_dir_and_validation(self):
        from omb_runner.config import RunnerConfig
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, _git = self._make_git_repo(root)
            state = root / "state"
            profiles = state / "repo-profiles"
            profiles.mkdir(parents=True)
            cfg = RunnerConfig(state_dir=state)
            prof = profiles / "repo.json"
            prof.write_text(json.dumps({"require_clean_commit": "yes"}))
            with patch.object(vm, "_repo_profile_config", return_value=cfg):
                with self.assertRaises(ValueError):
                    vm._repo_profile_data(repo)
                reason = vm._dispatch_blocker_reason(["review", "--repo", str(repo)])
                self.assertIn("invalid repo profile", reason)
            valid = {
                "branch_base_ref": "main",
                "verification_policy": {
                    "version": 1, "merge_review_profile": "p",
                    "stages": {
                        "slice": {},
                        "pr": {"verifiers": [{
                            "role": "c", "strategy": "code-test-isolated", "profile": "p",
                            "copy_ignored_paths": ["vendor/x"],
                        }]},
                        "merge": {"test_commands": ["true"]},
                    },
                },
            }
            prof.write_text(json.dumps(valid))
            with patch.object(vm, "_repo_profile_config", return_value=cfg):
                self.assertIsNotNone(vm._repo_profile_data(repo))
                reason = vm._dispatch_blocker_reason(["review", "--repo", str(repo)])
                self.assertIn("copy_ignored_paths", reason)

    def _offline_runner(self, root, git):
        """Use real sync and CLI calls through a local, file-only SSH substitute."""
        import hashlib
        from contextlib import ExitStack
        from omb_runner.config import RunnerConfig
        origin = "https://example.invalid/team/project.git"
        bare = root / "origin.git"
        git("clone", "--bare", "--no-local", "-q", "--branch", "main", ".", str(bare))
        cfg = RemoteVmConfig(enabled=True, project="test", remote_worktrees_root=str(root / "worktrees"),
                             remote_machinery_root=str(root / "mach"))
        state = Path(cfg.remote_state_dir)
        db = state / "runner.sqlite3"
        shared = state / "repo-profiles" / ("omb-" + hashlib.sha256(origin.encode()).hexdigest()[:16] + ".json")
        shared.parent.mkdir(parents=True)
        shared.write_text("{}")
        _install_offline_runner_source(Path(cfg.remote_machinery_root))
        env = dict(vm.repo_profile.clean_git_env(), HOME=str(root), GIT_ALLOW_PROTOCOL="file",
                   GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{bare}.insteadOf", GIT_CONFIG_VALUE_0=origin,
                   AGENT_MACHINERY_ROOT=str(vm.LOCAL_MACHINERY_ROOT),
                   OMB_RUNNER_STATE_DIR=str(state), OMB_RUNNER_DB=str(db))
        for key in ("OMB_VM_RUN_CONTEXT", "OMB_VM_BASE_REFS", "OMB_VM_PATH_MAP"):
            env.pop(key, None)
        runner = vm.LOCAL_MACHINERY_ROOT / "runner/bin/omb-runner"
        launches = []

        def shell(command, data=None):
            return _REAL_SUBPROCESS_RUN(["/bin/sh", "-ec", command], input=data, env=env, capture_output=True)

        def ssh_exec(_cfg, _ip, command, **kwargs):
            # Git's get-url expands insteadOf. The mirror must still store the original origin.
            return shell(command.replace("remote get-url origin", "config remote.origin.url"),
                         kwargs.get("stdin_data"))

        def local_ssh(argv, **kwargs):
            if argv[0] != "ssh":
                return _REAL_SUBPROCESS_RUN(argv, **kwargs)
            cmd = argv[-1].replace(shlex.quote(cfg.remote_runner_bin), shlex.join([sys.executable, str(runner)]))
            result = shell(cmd)
            launches.append(result)
            return result

        def run_cli(*args, extra_env=None):
            result = _REAL_SUBPROCESS_RUN([sys.executable, str(runner), *args], env={**env, **(extra_env or {})},
                                          capture_output=True)
            return result.returncode, json.loads(result.stdout or result.stderr)

        stack = self.enterContext(ExitStack())
        stack.enter_context(patch.object(vm, "_repo_profile_config", return_value=RunnerConfig(state_dir=root / "host-state")))
        stack.enter_context(patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"))
        stack.enter_context(patch.object(vm, "_ssh_base_args", return_value=["ssh"]))
        stack.enter_context(patch.object(vm, "_ssh_exec", side_effect=ssh_exec))
        stack.enter_context(patch.object(vm, "pull_mirror"))
        stack.enter_context(patch.object(vm.subprocess, "run", side_effect=local_ssh))
        return cfg, db, shared, launches, run_cli

    def test_canonical_worktree_profile_isolated_across_dispatch_and_due_resume(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            first, second = root / "linked-one", root / "linked-two"
            for wt in (first, second):
                git("worktree", "add", "-q", "--detach", str(wt))
            cfg, db, shared, launches, run_cli = self._offline_runner(root, git)
            host_profile = repo / ".omb-runner.json"
            policy = {"version": 1, "merge_review_profile": "p",
                      "stages": {"slice": {}, "pr": {}, "merge": {"test_commands": ["true"]}}}
            for name, wt in (("first", first), ("second", second)):
                command = f'test "$PWD" -ef {repo} && test -f {wt}/a.txt'
                policy["stages"]["pr"]["test_commands"] = [command]
                host_profile.write_text(json.dumps({
                    "verification_policy": policy,
                    "gui_test": {"artifact_path": f"{repo}/dist/{name}", "build_cmd": f"make -C {repo}"},
                }))
                repo_arg = wt if name == "second" else wt / ".." / wt.name
                rc = vm.run_remote_omb(cfg, ["review", "--repo", str(repo_arg), "--base", "main", "--run-id", name])
                self.assertEqual(rc, 0, (launches[-1].stderr, launches[-1].stdout[:1800]))
            self.assertEqual(shared.read_text(), "{}")
            with closing(store.connect(db)) as conn:
                runs = [store.load_run(conn, name) for name in ("first", "second")]
                self.assertNotEqual(runs[0]["repo_root"], runs[1]["repo_root"])
                self.assertEqual(runs[0]["canonical_repo_root"], runs[1]["canonical_repo_root"])
                for run in runs:
                    target = run["repo_root"]
                    ctx = run["context"]
                    loaded = ctx["verification_repo_profile"]
                    self.assertEqual(loaded["gui_test"]["artifact_path"], f"{target}/dist/{run['run_id']}")
                    self.assertEqual(loaded["gui_test"]["build_cmd"], f"make -C {target}")
                    self.assertEqual(ctx["gate_summary"]["checks"]["verification"][0]["command"],
                                     f'test "$PWD" -ef {target} && test -f {target}/a.txt')
                    # Simulate a persisted VERIFYING cooldown before preflight completed.
                    ctx.pop("verification_preflight")
                    ctx["paused_from_state"] = "VERIFYING"
                    conn.execute("UPDATE runs SET state='PAUSED_QUOTA', resume_after=1, context_json=? WHERE run_id=?",
                                 (json.dumps(ctx), run["run_id"]))
            host_profile.unlink()
            for run in runs:
                (Path(run["repo_root"]) / ".omb-runner.json").write_text('{"gui_test":{"build_cmd":"false"}}')
            rc, result = run_cli("resume", "--due", extra_env={
                "OMB_VM_PATH_MAP": json.dumps({str(repo): "/other-checkout"}),
            })
            self.assertEqual(rc, 0, result)
            with closing(store.connect(db)) as conn:
                for run in runs:
                    resumed = store.load_run(conn, run["run_id"])
                    self.assertEqual(resumed["state"], "DONE", resumed["context"].get("gate_summary"))
                    self.assertEqual(resumed["context"]["gate_summary"]["checks"]["verification"][0]["command"],
                                     run["context"]["gate_summary"]["checks"]["verification"][0]["command"])
                    ctx = resumed["context"]
                    ctx.pop("verification_preflight")
                    ctx["paused_from_state"] = "VERIFYING"
                    if run["run_id"] == "first":
                        del ctx["vm_inputs"]["path_map"]
                    conn.execute("UPDATE runs SET state='PAUSED_QUOTA', resume_after=1, context_json=? WHERE run_id=?",
                                 (json.dumps(ctx), run["run_id"]))

            rc, result = run_cli("resume", "--due")
            self.assertEqual(rc, 0, result)
            self.assertEqual({r["run_id"]: r["state"] for r in result["runs"]},
                             {"first": "BLOCKED", "second": "DONE"})

    def test_vm_trusted_protected_base_survives_separate_approval(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            policy = {"version": 1, "merge_review_profile": "p",
                      "stages": {"slice": {}, "pr": {}, "merge": {"test_commands": ["true"]}}}
            (repo / "spec").mkdir()
            (repo / "spec/contract").write_text("before")
            profile = repo / ".omb-runner.json"
            profile.write_text(json.dumps({"branch_base_ref": "protected-local",
                                           "protected_spec_paths": ["spec/**"], "verification_policy": policy}))
            git("add", ".")
            git("commit", "-qm", "trusted policy")
            first_base = git("rev-parse", "HEAD").decode().strip()
            cfg, db, shared, launches, run_cli = self._offline_runner(root, git)
            git("switch", "-qc", "protected-local")
            (repo / "a.txt").write_text("only in the local protected branch")
            git("commit", "-qam", "divergent local ref")
            pinned = git("rev-parse", "HEAD").decode().strip()
            git("switch", "-q", "main")
            (repo / "spec/contract").write_text("after")
            git("commit", "-qam", "spec change")
            later_base = git("rev-parse", "HEAD").decode().strip()
            profile.write_text(json.dumps({"verification_policy": policy}))
            git("commit", "-qam", "candidate shadows trusted policy")
            with closing(store.connect(db)) as conn:
                store.register_work_item(conn, work_item_id="item", project_id="p",
                                         title="Spec", acceptance=["Review the change"])

            for name, base, successors in (("separate-base", later_base, False), ("successors", first_base, True)):
                args = ["review", "--repo", str(repo), "--base", base, "--run-id", name, "--work-item-id", "item"]
                rc = vm.run_remote_omb(cfg, args)
                self.assertEqual(rc, 11, (launches[-1].stderr, launches[-1].stdout[:1800]))
                self.assertEqual(json.loads(launches[-1].stdout)["pause_reason"], "spec_change_requires_approval")
                with closing(store.connect(db)) as conn:
                    run = store.load_run(conn, name)
                    ctx = run["context"]
                    self.assertEqual(ctx["vm_inputs"]["base_refs"]["protected-local"], pinned)
                    # Sync transfers the commit, never a movable branch name.
                    git("cat-file", "-e", pinned, cwd=run["repo_root"])
                    self.assertIsNone(vm._resolve_ref_sha(Path(run["repo_root"]), "protected-local"))
                approval = ["approve", "--run-id", name, "--run-now"]
                if successors:
                    approval.append("--allow-spec-successors")
                for damage in ("missing_refs", "wrong_checkout", "missing_handoff", "changed_profile"):
                    with self.subTest(run=name, damage=damage):
                        damaged = json.loads(json.dumps(ctx))
                        if damage == "missing_refs":
                            damaged["vm_inputs"]["base_refs"] = {}
                        elif damage == "wrong_checkout":
                            damaged["vm_inputs"]["path_map"][str(repo)] = "/another/worktree"
                            damaged["vm_inputs_digest"] = vm.vm_context.digest(damaged["vm_inputs"])
                        elif damage == "missing_handoff":
                            damaged.pop("vm_inputs")
                            damaged.pop("vm_inputs_digest")
                        else:
                            damaged.pop("verification_policy")
                        with closing(store.connect(db)) as conn:
                            conn.execute("UPDATE runs SET context_json=? WHERE run_id=?",
                                         (json.dumps(damaged), name))
                        rc, invalid = run_cli(*approval)
                        self.assertEqual(rc, 2, invalid)
                        with closing(store.connect(db)) as conn:
                            self.assertEqual(store.load_run(conn, name)["state"], "PAUSED_APPROVAL")

                        if damage == "missing_handoff":
                            # The recorded canonical root still identifies the VM run
                            # even when the checkout no longer has its Git link.
                            git_link = Path(run["repo_root"]) / ".git"
                            aside = git_link.with_name(".git-disconnected")
                            git_link.rename(aside)
                            try:
                                rc, invalid = run_cli("approve", "--run-id", name)
                                self.assertEqual(rc, 2, invalid)
                            finally:
                                aside.rename(git_link)
                with closing(store.connect(db)) as conn:
                    conn.execute("UPDATE runs SET context_json=? WHERE run_id=?", (json.dumps(ctx), name))

                rc, approved = run_cli(*approval, extra_env={
                    "OMB_VM_BASE_REFS": json.dumps({"protected-local": base}),
                    "OMB_VM_RUN_CONTEXT": '{"base_refs":{}}',
                })
                self.assertEqual(rc, 0, approved)
                self.assertEqual(approved["gate_summary"]["checks"]["protected_spec_paths"]["decision"], "direct")
            with closing(store.connect(db)) as conn:
                grant, = list(conn.execute("SELECT payload FROM spec_successor_grants"))
                self.assertEqual(json.loads(grant[0])["scope"]["branch"], "protected-local")
            self.assertEqual(shared.read_text(), "{}")

    def test_merge_only_profile_does_not_replace_operator_scope_or_next_run(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            policy = {"version": 1, "merge_review_profile": "p",
                      "stages": {"slice": {}, "pr": {"test_commands": ["true"]},
                                 "merge": {"test_commands": ["exit 23"]}}}
            (repo / "spec").mkdir()
            (repo / "spec/contract").write_text("before")
            (repo / ".omb-runner-merge.json").write_text(json.dumps({
                "protected_spec_paths": ["merge-only/**"], "verification_policy": policy,
            }))
            git("add", ".")
            git("commit", "-qm", "merge-only policy")
            base = git("rev-parse", "HEAD").decode().strip()
            cfg, db, shared, launches, _ = self._offline_runner(root, git)
            host_profile = root / "host-state" / "repo-profiles" / "repo.json"
            host_profile.parent.mkdir(parents=True)
            host_profile.write_text(json.dumps({"branch_base_ref": "local-only",
                                                "protected_spec_paths": ["spec/**"]}))
            git("branch", "local-only", base)
            (repo / "spec/contract").write_text("after")
            (repo / ".omb-runner.json").write_text(json.dumps({"verification_policy": policy}))
            git("add", ".")
            git("commit", "-qm", "candidate profile and spec change")
            head = git("rev-parse", "HEAD").decode().strip()

            rc = vm.run_remote_omb(cfg, ["review", "--repo", str(repo), "--base", base,
                                         "--stage", "merge", "--candidate-sha", head])
            self.assertEqual(rc, 1, (launches[-1].stderr, launches[-1].stdout[:1800]))
            merge = json.loads(launches[-1].stdout)
            self.assertEqual(merge["state"], "BLOCKED")
            failure, = [f for f in merge["gate_summary"]["failures"] if f.get("command") == "exit 23"]
            self.assertEqual(failure["exit_code"], 23)
            self.assertEqual(shared.read_text(), "{}")

            rc = vm.run_remote_omb(cfg, ["review", "--repo", str(repo), "--base", base,
                                         "--run-id", "ordinary"])
            self.assertEqual(rc, 11, (launches[-1].stderr, launches[-1].stdout[:1800]))
            ordinary = json.loads(launches[-1].stdout)
            self.assertEqual(ordinary["pause_reason"], "spec_change_requires_approval")
            self.assertEqual(ordinary["gate_summary"]["checks"]["protected_spec_paths"]["paths"],
                             ["spec/contract"])
            self.assertEqual(shared.read_text(), "{}")
            with closing(store.connect(db)) as conn:
                merge_run = store.load_run(conn, merge["run_id"])
                ordinary_run = store.load_run(conn, ordinary["run_id"])
                self.assertNotEqual(merge_run["repo_root"], ordinary_run["repo_root"])
                self.assertEqual(merge_run["canonical_repo_root"], ordinary_run["canonical_repo_root"])
            host_profile.unlink()
            git("rm", ".omb-runner.json")
            git("commit", "-qm", "no ordinary profile")
            launches_before = len(launches)
            with self.assertRaisesRegex(ValueError, "verification_policy_required"):
                vm.run_remote_omb(cfg, ["review", "--repo", str(repo), "--base", base, "--preview-policy"])
            self.assertEqual(len(launches), launches_before)
            self.assertEqual(shared.read_text(), "{}")

    def test_oversized_profile_routes_local_before_vm_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            profile = repo / ".omb-runner.json"
            profile.write_text(json.dumps({"branch_base_ref": "main", "metadata": "x" * 66000}))
            git("add", ".")
            git("commit", "-qm", "large profile")
            args = ["review", "--repo", str(repo)]
            self.assertEqual(self._dispatch(args, root / "local.sqlite3"), "local")
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaisesRegex(ValueError, "too large"):
                    vm.run_remote_omb(self.cfg, args)
                start.assert_not_called()

    def test_oversized_final_ssh_command_rejected_before_vm_side_effects(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "d.sqlite3"
            _make_db(db, [])
            repo, _git = self._make_git_repo(root)
            long_remote_cfg = replace(
                self.cfg, remote_workspaces_root="/srv/" + "w" * 200,
            )
            local_workspace_ref = " ".join([
                str(Path.home() / "Developer" / "x") for _ in range(1000)
            ])
            cases = [
                ("goal_and_test_cmd", self.cfg, [
                    "review", "--base", "HEAD", "--repo", str(repo),
                    "--goal", "g" * 90000,
                    "--test-cmd", "t" * 50000,
                ]),
                ("large_multibyte", self.cfg, [
                    "review", "--base", "HEAD", "--repo", str(repo),
                    "--goal", "\uac00" * 40000,
                    "--test-cmd", "t" * 20000,
                ]),
                ("quote_heavy", self.cfg, [
                    "review", "--base", "HEAD", "--repo", str(repo),
                    "--goal", "'" * 30000,
                ]),
                ("repeated_args", self.cfg, [
                    "review", "--base", "HEAD", "--repo", str(repo),
                    "--test-cmd", "a" * 50000,
                    "--test-cmd", "b" * 50000,
                    "--test-cmd", "c" * 50000,
                ]),
                ("rewritten_alias", long_remote_cfg, [
                    "review", "--base", "HEAD", "--repo", str(repo),
                    "--test-cmd", local_workspace_ref,
                ]),
            ]
            for name, cfg, argv in cases:
                with self.subTest(name=name):
                    with (patch.object(vm, "ensure_vm_running",
                                       side_effect=AssertionError("VM start")) as start,
                          patch.object(vm, "sync_repo_to_vm",
                                       side_effect=AssertionError("repo sync")) as sync,
                          patch.object(vm, "_remote_checked",
                                       side_effect=AssertionError("staging")) as staged,
                          patch.object(vm.tempfile, "mkdtemp",
                                       side_effect=AssertionError("staging")) as mkdtemp):
                        target, _ = decide_dispatch(
                            argv, remote_cfg=cfg, local_db=db, mirror_db=db,
                            env={}, repo_has_remote_fn=lambda _: True,
                        )
                        self.assertEqual(target, "local")
                        with self.assertRaisesRegex(ValueError, "too large"):
                            vm.run_remote_omb(cfg, argv)
                        start.assert_not_called()
                        sync.assert_not_called()
                        staged.assert_not_called()
                        mkdtemp.assert_not_called()

    def test_final_ssh_command_budget_boundary_normal_and_missing_repo(self):
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "d.sqlite3"
            _make_db(db, [])
            repo, _git = self._make_git_repo(root)

            def missing_command(n: int) -> str:
                prepared = {
                    "entries": vm._upload_arguments(
                        ["resume", "--due", "--note", "x" * n]),
                    "local_repo": None,
                }
                command, _rewritten, _path_map = vm._build_remote_omb_command(
                    self.cfg, prepared, remote_repo=None, stage_dir=None,
                )
                return command

            base_missing = len(missing_command(1).encode("utf-8"))
            max_missing_n = 1 + (vm._MAX_SSH_COMMAND_BYTES - 1 - base_missing)
            self.assertEqual(
                len(missing_command(max_missing_n).encode("utf-8")) + 1,
                vm._MAX_SSH_COMMAND_BYTES,
            )
            missing_args = ["resume", "--due", "--note", "x" * max_missing_n]
            missing_over = ["resume", "--due", "--note", "x" * (max_missing_n + 1)]
            with (patch.object(vm, "ensure_vm_running",
                               side_effect=AssertionError("VM start")) as start,
                  patch.object(vm, "sync_repo_to_vm",
                               side_effect=AssertionError("repo sync")) as sync,
                  patch.object(vm, "_remote_checked",
                               side_effect=AssertionError("staging")) as staged,
                  patch.object(vm.tempfile, "mkdtemp",
                               side_effect=AssertionError("staging")) as mkdtemp):
                with self.assertRaisesRegex(ValueError, "too large"):
                    vm.run_remote_omb(self.cfg, missing_over)
                start.assert_not_called()
                sync.assert_not_called()
                staged.assert_not_called()
                mkdtemp.assert_not_called()

            captured = {}

            def fake_run(argv, **kwargs):
                if argv and argv[0] == "ssh":
                    captured["argv"] = argv
                    return CompletedProcess(argv, 0)
                return _REAL_SUBPROCESS_RUN(argv, **kwargs)

            missing_stage = root / "missing-stage"
            missing_stage.mkdir()
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm.tempfile, "mkdtemp", return_value=str(missing_stage)),
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=fake_run)):
                self.assertEqual(vm.run_remote_omb(self.cfg, missing_args), 0)
            missing_cmd = captured["argv"][-1]
            self.assertEqual(
                len(missing_cmd.encode("utf-8")) + 1, vm._MAX_SSH_COMMAND_BYTES,
            )
            missing_tokens = shlex.split(missing_cmd)
            self.assertEqual(
                missing_tokens[missing_tokens.index(self.cfg.remote_runner_bin) + 1:],
                missing_args,
            )

            small_repo_args = ["review", "--base", "HEAD", "--repo", str(repo), "--goal", "x"]
            prepared = {}
            vm._validate_local_inputs(
                vm._upload_arguments(small_repo_args), prepared=prepared, cfg=self.cfg,
            )

            def repo_command(n: int) -> str:
                entries = vm._upload_arguments(
                    ["review", "--base", "HEAD", "--repo", str(repo), "--goal", "x" * n])
                trial = dict(prepared, entries=entries)
                command, _rewritten, _path_map = vm._build_remote_omb_command(
                    self.cfg, trial,
                    remote_repo=vm._preflight_remote_repo(self.cfg),
                    stage_dir=None,
                )
                return command

            base_repo = len(repo_command(1).encode("utf-8"))
            max_repo_n = 1 + (vm._MAX_SSH_COMMAND_BYTES - 1 - base_repo)
            self.assertEqual(
                len(repo_command(max_repo_n).encode("utf-8")) + 1,
                vm._MAX_SSH_COMMAND_BYTES,
            )
            repo_args = ["review", "--base", "HEAD", "--repo", str(repo), "--goal", "x" * max_repo_n]
            repo_over = ["review", "--base", "HEAD", "--repo", str(repo), "--goal", "x" * (max_repo_n + 1)]
            self.assertEqual(self._dispatch(repo_args, db), "vm")
            self.assertEqual(self._dispatch(repo_over, db), "local")
            with (patch.object(vm, "ensure_vm_running",
                               side_effect=AssertionError("VM start")) as start,
                  patch.object(vm, "sync_repo_to_vm",
                               side_effect=AssertionError("repo sync")) as sync,
                  patch.object(vm, "_remote_checked",
                               side_effect=AssertionError("staging")) as staged,
                  patch.object(vm.tempfile, "mkdtemp",
                               side_effect=AssertionError("staging")) as mkdtemp):
                with self.assertRaisesRegex(ValueError, "too large"):
                    vm.run_remote_omb(self.cfg, repo_over)
                start.assert_not_called()
                sync.assert_not_called()
                staged.assert_not_called()
                mkdtemp.assert_not_called()

            real_remote_repo = (
                f"{self.cfg.remote_worktrees_root}/task-{'a' * 16}.{'b' * 8}"
            )
            self.assertEqual(
                len(real_remote_repo), len(vm._preflight_remote_repo(self.cfg)),
            )
            captured = {}
            repo_stage = root / "repo-stage"
            repo_stage.mkdir()
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm",
                               return_value=real_remote_repo) as sync,
                  patch.object(vm.tempfile, "mkdtemp", return_value=str(repo_stage)),
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=fake_run)):
                self.assertEqual(vm.run_remote_omb(self.cfg, repo_args), 0)
            sync.assert_called_once()
            repo_cmd = captured["argv"][-1]
            self.assertEqual(
                len(repo_cmd.encode("utf-8")) + 1, vm._MAX_SSH_COMMAND_BYTES,
            )
            repo_tokens = shlex.split(repo_cmd)
            arg_tokens = repo_tokens[repo_tokens.index(self.cfg.remote_runner_bin) + 1:]
            self.assertEqual(vm._extract_all_opt_values(arg_tokens, "--goal"),
                             ["x" * max_repo_n])
            self.assertEqual(vm._extract_all_opt_values(arg_tokens, "--repo"),
                             [real_remote_repo])

    def test_command_budget_counts_staged_bound_and_preserves_normal_args(self):
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "d.sqlite3"
            _make_db(db, [])
            repo, _git = self._make_git_repo(root)
            staged_file = root / "catalog.json"
            staged_file.write_text("{}", encoding="utf-8")
            args_small = [
                "review", "--base", "HEAD", "--repo", str(repo),
                "--catalog", str(staged_file), "--goal", "x",
            ]
            prepared = {}
            vm._validate_local_inputs(
                vm._upload_arguments(args_small), prepared=prepared, cfg=self.cfg,
            )

            def staged_command(n: int, stage_dir: str | None = None) -> str:
                entries = vm._upload_arguments([
                    "review", "--base", "HEAD", "--repo", str(repo),
                    "--catalog", str(staged_file), "--goal", "x" * n,
                ])
                trial = dict(prepared, entries=entries)
                command, _rewritten, _path_map = vm._build_remote_omb_command(
                    self.cfg, trial,
                    remote_repo=vm._preflight_remote_repo(self.cfg),
                    stage_dir=(stage_dir if stage_dir is not None
                               else vm._preflight_remote_stage_dir()),
                )
                return command

            base_staged = len(staged_command(1).encode("utf-8"))
            max_staged_n = 1 + (vm._MAX_SSH_COMMAND_BYTES - 1 - base_staged)
            self.assertEqual(
                len(staged_command(max_staged_n).encode("utf-8")) + 1,
                vm._MAX_SSH_COMMAND_BYTES,
            )
            short_stage = "/home/u/.cache/omb-staged/omb-vm-stage-00000000"
            self.assertLess(
                len(staged_command(max_staged_n + 1, short_stage).encode("utf-8")) + 1,
                vm._MAX_SSH_COMMAND_BYTES,
            )
            over_args = [
                "review", "--base", "HEAD", "--repo", str(repo),
                "--catalog", str(staged_file), "--goal", "x" * (max_staged_n + 1),
            ]
            self.assertEqual(self._dispatch(over_args, db), "local")
            with (patch.object(vm, "ensure_vm_running",
                               side_effect=AssertionError("VM start")) as start,
                  patch.object(vm, "sync_repo_to_vm",
                               side_effect=AssertionError("repo sync")) as sync,
                  patch.object(vm, "_remote_checked",
                               side_effect=AssertionError("staging")) as staged,
                  patch.object(vm.tempfile, "mkdtemp",
                               side_effect=AssertionError("staging")) as mkdtemp):
                with self.assertRaisesRegex(ValueError, "too large"):
                    vm.run_remote_omb(self.cfg, over_args)
                start.assert_not_called()
                sync.assert_not_called()
                staged.assert_not_called()
                mkdtemp.assert_not_called()

            # Ordinary transport preserves quote-heavy, multibyte, and repeated args.
            goal = "goal 'quoted' \uac00\nsecond line"
            commands = ["one 'two'", 'three "four"', "five\\six"]
            normal_args = [
                "review", "--base", _git("rev-parse", "HEAD").decode().strip(), "--repo", str(repo), "--goal", goal,
                "--test-cmd", commands[0],
                "--test-cmd", commands[1],
                "--test-cmd", commands[2],
            ]
            expected_args = [
                "review", "--base", _git("rev-parse", "HEAD").decode().strip(), "--repo", str(repo), "--goal", goal,
                "--test-cmd", commands[0],
                "--test-cmd", commands[1],
                "--test-cmd", commands[2],
            ]
            self.assertEqual(self._dispatch(normal_args, db), "vm")
            captured = {}

            def fake_run(argv, **kwargs):
                if argv and argv[0] == "ssh":
                    captured["argv"] = argv
                    return CompletedProcess(argv, 0)
                return _REAL_SUBPROCESS_RUN(argv, **kwargs)

            normal_stage = root / "normal-stage"
            normal_stage.mkdir()
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value=str(repo)),
                  patch.object(vm.tempfile, "mkdtemp", return_value=str(normal_stage)),
                  patch.object(vm, "_remote_checked",
                               side_effect=AssertionError("unexpected staged upload")),
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=fake_run)):
                self.assertEqual(vm.run_remote_omb(self.cfg, normal_args), 0)
            command_tokens = shlex.split(captured["argv"][-1])
            sent = command_tokens[command_tokens.index(self.cfg.remote_runner_bin) + 1:]
            # --repo is rewritten to the synced VM checkout; all other args stay verbatim.
            self.assertEqual(sent[sent.index("--repo") + 1], str(repo))
            expected_with_repo = list(expected_args)
            expected_with_repo[expected_with_repo.index("--repo") + 1] = str(repo)
            self.assertEqual(sent, expected_with_repo)

    def test_command_budget_counts_base_ref_sha_substitution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "d.sqlite3"
            _make_db(db, [])
            repo, git = self._make_git_repo(root)
            base_sha = git("rev-parse", "HEAD").decode().strip()
            small_args = ["review", "--repo", str(repo), "--base", "main", "--goal", "x"]
            prepared = {}
            vm._validate_local_inputs(
                vm._upload_arguments(small_args), prepared=prepared, cfg=self.cfg,
            )

            def command(n: int) -> str:
                entries = vm._upload_arguments([
                    "review", "--repo", str(repo), "--base", "main",
                    "--goal", "x" * n,
                ])
                trial = dict(prepared, entries=entries)
                cmd, _rewritten, _path_map = vm._build_remote_omb_command(
                    self.cfg, trial,
                    remote_repo=vm._preflight_remote_repo(self.cfg),
                    stage_dir=None,
                )
                return cmd

            base_len = len(command(1).encode("utf-8"))
            max_n = 1 + (vm._MAX_SSH_COMMAND_BYTES - 1 - base_len)
            self.assertEqual(
                len(command(max_n).encode("utf-8")) + 1, vm._MAX_SSH_COMMAND_BYTES,
            )
            self.assertIn(f"--base {base_sha}", command(max_n))
            naive_len = len(command(max_n).encode("utf-8")) - (len(base_sha) - len("main"))
            self.assertLess(naive_len + 1, vm._MAX_SSH_COMMAND_BYTES)
            over_args = [
                "review", "--repo", str(repo), "--base", "main",
                "--goal", "x" * (max_n + 1),
            ]
            self.assertEqual(self._dispatch(over_args, db), "local")
            with (patch.object(vm, "ensure_vm_running",
                               side_effect=AssertionError("VM start")) as start,
                  patch.object(vm, "sync_repo_to_vm",
                               side_effect=AssertionError("repo sync")) as sync,
                  patch.object(vm, "_remote_checked",
                               side_effect=AssertionError("staging")) as staged,
                  patch.object(vm.tempfile, "mkdtemp",
                               side_effect=AssertionError("staging")) as mkdtemp):
                with self.assertRaisesRegex(ValueError, "too large"):
                    vm.run_remote_omb(self.cfg, over_args)
                start.assert_not_called()
                sync.assert_not_called()
                staged.assert_not_called()
                mkdtemp.assert_not_called()

    def test_unresolved_trusted_protected_base_routes_local_before_vm_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            profile = repo / ".omb-runner.json"
            profile.write_text(json.dumps({"branch_base_ref": "missing-local", "protected_spec_paths": ["spec/**"]}))
            git("add", ".")
            git("commit", "-qm", "base protection")
            base = git("rev-parse", "HEAD").decode().strip()
            profile.write_text("{}")
            git("commit", "-qam", "shadow")
            args = ["review", "--repo", str(repo), "--base", base]
            self.assertEqual(self._dispatch(args, root / "local.sqlite3"), "local")
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaisesRegex(ValueError, "missing-local"):
                    vm.run_remote_omb(self.cfg, args)
                start.assert_not_called()

    def test_protected_spec_profile_base_collected_with_explicit_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            base_sha = git("rev-parse", "HEAD").decode().strip()
            git("branch", "base-local")
            (repo / "a.txt").write_text("head\n")
            git("commit", "-qam", "head")
            head = git("rev-parse", "HEAD").decode().strip()
            (repo / ".omb-runner.json").write_text(json.dumps({
                "branch_base_ref": "base-local",
                "protected_spec_paths": ["spec/**"],
            }))
            inputs = vm._upload_arguments(
                ["review", "--repo", str(repo), "--base", head])
            mapping = self._screened_base_refs(inputs)
            self.assertEqual(mapping.get("base-local"), base_sha)
            self.assertEqual(mapping.get(head), head)
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=self._fake_ssh_run) as ssh):
                self.assertEqual(vm.run_remote_omb(
                    self.cfg, ["review", "--repo", str(repo), "--base", head]), 0)
            self.assertIn(base_sha, sync.call_args.kwargs["preserve_refs"])
            tokens = shlex.split(ssh.call_args.args[0][-1])
            from omb_runner import vm_context
            handoff = next(t.split("=", 1)[1].rstrip(";") for t in tokens
                           if t.startswith(vm_context.ENV + "="))
            self.assertEqual(json.loads(handoff)["base_refs"], {"base-local": base_sha})
            git("branch", "-D", "base-local")
            with patch.dict(os.environ, {"OMB_VM_BASE_REFS": json.dumps({"base-local": base_sha})}):
                self.assertIsNone(vm.repo_profile.resolve_merge_base(repo, "base-local", head))
            # A broken protected-spec base no longer slips past an explicit --base.
            (repo / ".omb-runner.json").write_text(json.dumps({
                "branch_base_ref": "does-not-exist",
                "protected_spec_paths": ["spec/**"],
            }))
            with self.assertRaises(ValueError):
                self._screened_base_refs(vm._upload_arguments(
                    ["review", "--repo", str(repo), "--base", head]))

    def test_implicit_plan_project_root_is_validated_synced_and_screened(self):
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            plan = root / "plan.json"
            plan.write_text(json.dumps({
                "schema_version": 2, "plan_id": "p", "project_root": str(repo),
                "goal": "g", "tasks": [{"task_id": "T1", "title": "t", "goal": "g",
                                       "acceptance": [], "write_paths": ["a.txt"]}],
            }))
            remote_home = root / "remote-home"
            remote_home.mkdir()
            real_run = subprocess.run
            def fake_remote(_cfg, _ip, cmd, data=None, timeout=120):
                proc = real_run(["/bin/sh", "-ec", cmd], input=data,
                                env={**os.environ, "HOME": str(remote_home)},
                                capture_output=True, check=True)
                return proc.stdout.decode().strip()
            def fake_run(argv, **kwargs):
                if argv and argv[0] == "ssh":
                    return CompletedProcess(argv, 0)
                return real_run(argv, **kwargs)
            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  patch.object(vm, "_remote_checked", side_effect=fake_remote) as uploads,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.subprocess, "run", side_effect=fake_run)):
                self.assertEqual(vm.run_remote_omb(
                    self.cfg, ["start", "--plan", str(plan), "--task-id", "T1"]), 0)
            sync.assert_called_once_with(self.cfg, "192.0.2.1", str(repo),
                                         preserve_refs=(), screened_repo=ANY)
            uploaded_plans = [c.args[3] for c in uploads.call_args_list
                              if len(c.args) > 3 and c.args[3]]
            self.assertTrue(uploaded_plans)
            staged_plan = json.loads(uploaded_plans[0])
            self.assertEqual(staged_plan["project_root"], "/work/current")
            # copy_ignored_paths in the implicit repo profile blocks pre-start.
            (repo / ".omb-runner.json").write_text(json.dumps({
                "branch_base_ref": "main",
                "verification_policy": {
                    "version": 1, "merge_review_profile": "p",
                    "stages": {
                        "slice": {"verifiers": [{
                            "role": "c", "strategy": "code-test-isolated", "profile": "p",
                            "copy_ignored_paths": ["vendor/x"],
                        }]},
                        "pr": {}, "merge": {"test_commands": ["true"]},
                    },
                },
            }))
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaises(ValueError):
                    vm.run_remote_omb(self.cfg, ["start", "--plan", str(plan), "--task-id", "T1"])
                start.assert_not_called()
            db = root / "d.sqlite3"
            _make_db(db, [])
            self.assertEqual(self._dispatch(
                ["start", "--plan", str(plan), "--task-id", "T1"], db), "local")
            (repo / ".omb-runner.json").unlink()
            # Submodule repositories also fail pre-start via the implicit plan root.
            sub = root / "subsrc"
            sub.mkdir()
            for cmd in (["git", "-C", str(sub), "init", "-q", "-b", "main"],
                        ["git", "-C", str(sub), "config", "user.email", "t@example.org"],
                        ["git", "-C", str(sub), "config", "user.name", "T"],
                        ["git", "-C", str(sub), "commit", "-qm", "empty", "--allow-empty"]):
                subprocess.run(cmd, env=vm.repo_profile.clean_git_env(), check=True, timeout=30)
            subprocess.run(["git", "-C", str(repo), "-c", "protocol.file.allow=always",
                            "submodule", "add", "-q", str(sub), "submod"],
                           env=vm.repo_profile.clean_git_env(), check=True, timeout=60)
            self.assertEqual(self._dispatch(
                ["start", "--plan", str(plan), "--task-id", "T1"], db), "local")
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaises(ValueError):
                    vm.run_remote_omb(self.cfg, ["start", "--plan", str(plan), "--task-id", "T1"])
                start.assert_not_called()

    def test_changed_paths_expand_untracked_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            profile = {
                "branch_base_ref": "main",
                "verification_policy": {
                    "version": 1, "merge_review_profile": "p",
                    "stages": {
                        "slice": {}, "pr": {"test_commands": ["true"]},
                        "merge": {"test_commands": ["true"]},
                    },
                },
            }
            (repo / ".omb-runner.json").write_text(json.dumps(profile))
            git("add", ".omb-runner.json")
            git("commit", "-qm", "policy")
            (repo / "newpkg").mkdir()
            (repo / "newpkg" / "a.py").write_text("x = 1\n")
            paths = vm._effective_changed_paths(repo, "review", "pr", None, None, profile)
            self.assertIn("newpkg/a.py", paths)
            self.assertNotIn("newpkg/", paths)
            self.assertIsNone(vm._dispatch_blocker_reason(["review", "--repo", str(repo)]))
            db = root / "d.sqlite3"
            _make_db(db, [])
            self.assertEqual(self._dispatch(["review", "--repo", str(repo)], db), "vm")

    def test_remap_command_handles_whole_quoted_option_arguments(self):
        host = "/host/my repo"
        path_map = {host: "/vm/my repo"}
        expected = ["tool", "--config=/vm/my repo/tests.toml"]
        for command in (
            f'tool "--config={host}/tests.toml"',
            f"tool '--config={host}/tests.toml'",
            "tool " + shlex.quote(f"--config={host}/tests.toml"),
        ):
            with self.subTest(command=command):
                remapped = vm._remap_command(command, path_map)
                self.assertEqual(shlex.split(remapped), expected)
                self.assertNotIn(host, remapped)

    def test_remap_command_preserves_escaped_and_quoted_argument_boundaries(self):
        host = Path("/tmp/repo with space")
        path_map = {str(host): "/work/current"}
        escaped = str(host).replace(" ", "\\ ") + "/run.py"
        remapped = vm._remap_command(f"python3 {escaped} --x=1", path_map)
        self.assertEqual(remapped, "python3 /work/current/run.py --x=1")
        self.assertEqual(shlex.split(remapped), ["python3", "/work/current/run.py", "--x=1"])
        quoted = shlex.quote(str(host / "a b"))
        self.assertEqual(vm._remap_command(f"test -d {quoted}", path_map),
                         f"test -d '{host}/a b'".replace(str(host), "/work/current"))
        self.assertEqual(vm._remap_command(f'python3 "{host}/run.py"', path_map),
                         'python3 "/work/current/run.py"')
        self.assertEqual(vm._remap_command(f'cmd --flag="{host}/x y"', path_map),
                         'cmd --flag="/work/current/x y"')
        self.assertEqual(vm._remap_command("python3 $REPO/src/a.py", path_map),
                         "python3 $REPO/src/a.py")
        spaced_target = vm._remap_command(
            f"python3 {shlex.quote(str(host / 'run.py'))}",
            {str(host): "/work/task with space"})
        self.assertEqual(shlex.split(spaced_target),
                         ["python3", "/work/task with space/run.py"])

    def test_host_only_and_canonical_design_skills_route_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            hub = home / "Developer" / "agent_skills"
            (hub / "host-only").mkdir(parents=True)
            (hub / "host-only" / "SKILL.md").write_text("host skill\n")
            repo, git = self._make_git_repo(root)
            (repo / ".agents" / "skills" / "local").mkdir(parents=True)
            (repo / ".agents" / "skills" / "local" / "SKILL.md").write_text("local\n")
            db = root / "d.sqlite3"
            _make_db(db, [])
            def spec(name, skills):
                path = root / f"{name}.json"
                path.write_text(json.dumps([{
                    "role": "d", "strategy": "gui-design", "design_skills": skills,
                }]))
                return str(path)
            host_spec = spec("host", ["host-only"])
            local_spec = spec("local", ["local"])
            with patch.dict(os.environ, {"HOME": str(home), "AGENT_SKILLS_ROOT": str(hub)}):
                reason = vm._dispatch_blocker_reason(
                    ["review", "--base", "HEAD", "--repo", str(repo), "--verify-spec", host_spec])
                self.assertIsNotNone(reason)
                self.assertIn("design_skill", reason)
                reason = vm._dispatch_blocker_reason(
                    ["review", "--base", "HEAD", "--repo", str(repo), "--gui-design-skill", "host-only"])
                self.assertIsNotNone(reason)
                with patch.object(vm, "ensure_vm_running") as start:
                    with self.assertRaises(ValueError):
                        vm.run_remote_omb(self.cfg, [
                            "review", "--base", "HEAD", "--repo", str(repo), "--verify-spec", host_spec])
                    start.assert_not_called()
                self.assertIsNone(vm._dispatch_blocker_reason(
                    ["review", "--base", "HEAD", "--repo", str(repo), "--verify-spec", local_spec]))
                self.assertEqual(self._dispatch(
                    ["review", "--base", "HEAD", "--repo", str(repo), "--verify-spec", local_spec], db), "vm")
            # Skill present only in the canonical worktree is not in the synced checkout.
            wt = root / "wt"
            git("worktree", "add", "-q", "-b", "feature", str(wt))
            (repo / ".agents" / "skills" / "canon").mkdir(parents=True)
            (repo / ".agents" / "skills" / "canon" / "SKILL.md").write_text("canon\n")
            canon_spec = spec("canon", ["canon"])
            with patch.dict(os.environ, {"HOME": str(home), "AGENT_SKILLS_ROOT": str(root / "empty-hub")}):
                reason = vm._dispatch_blocker_reason(
                    ["review", "--base", "HEAD", "--repo", str(wt), "--verify-spec", canon_spec])
                self.assertIsNotNone(reason)
                self.assertIn("design_skills", reason)

    def test_profile_paths_and_commands_remap(self):
        from omb_runner import path_remap
        from omb_runner.config import RunnerConfig
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, _git = self._make_git_repo(root)
            host_repo = str(repo)
            remote = "/home/runner/worktrees/task-x"
            profile = {
                "gui_test": {
                    "artifact_path": f"{host_repo}/dist/app.bin",
                    "acceptance_plan_path": f"{host_repo}/plan.json",
                    "build_cmd": f"make -C {host_repo}",
                    "launch_cmd": f"{host_repo}/dist/run",
                    "design_skills": [f"{host_repo}/skills/u.md", "local"],
                    "isolated_env": {"X": f"{host_repo}/tmp"},
                },
                "verification_policy": {
                    "version": 1, "merge_review_profile": "p",
                    "stages": {
                        "slice": {}, "pr": {
                            "test_commands": [f"python3 {host_repo}/check.py"],
                            "verifiers": [{
                                "role": "g", "strategy": "gui-background", "profile": "p",
                                "artifact_path": f"{host_repo}/dist/app.bin",
                                "build_cmd": f"make -C {host_repo}",
                            }],
                        },
                        "merge": {"test_commands": ["true"]},
                    },
                },
                "invariant_rules": [{
                    "name": "r", "when_paths": ["a.txt"],
                    "commands": [f"python3 {host_repo}/check.py"],
                }],
            }
            path_map = {alias: remote for alias in vm._repo_path_aliases(repo)}
            remapped = path_remap.remap_profile_paths(profile, path_map)
            self.assertEqual(remapped["gui_test"]["artifact_path"], f"{remote}/dist/app.bin")
            self.assertEqual(remapped["gui_test"]["build_cmd"], f"make -C {remote}")
            self.assertEqual(remapped["gui_test"]["design_skills"], [f"{remote}/skills/u.md", "local"])
            self.assertEqual(remapped["gui_test"]["isolated_env"]["X"], f"{remote}/tmp")
            self.assertEqual(remapped["verification_policy"]["stages"]["pr"]["test_commands"],
                             [f"python3 {remote}/check.py"])
            self.assertEqual(remapped["verification_policy"]["stages"]["pr"]["verifiers"][0]["artifact_path"],
                             f"{remote}/dist/app.bin")
            self.assertEqual(remapped["invariant_rules"][0]["commands"], [f"python3 {remote}/check.py"])
            # Ordinary local profile loads do not consume a VM path map from the environment.
            (repo / ".omb-runner.json").write_text(json.dumps(profile))
            with patch.dict(os.environ, {"OMB_VM_PATH_MAP": json.dumps(path_map)}):
                loaded = vm.repo_profile.load_repo_profile(RunnerConfig(state_dir=root / "state"), repo)
            self.assertEqual(loaded, profile)

    def test_dispatch_stages_the_screened_plan_and_spec_with_pinned_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            old_sha = git("rev-parse", "HEAD").decode().strip()
            git("branch", "review-input")
            git("commit", "--allow-empty", "-qm", "second")
            new_sha = git("rev-parse", "HEAD").decode().strip()
            plan = root / "plan.json"
            plan.write_text(json.dumps({
                "project_root": str(repo),
                "tasks": [{"task_id": "t", "write_paths": ["a.txt"]}],
            }))
            spec = root / "spec.json"
            spec.write_text(json.dumps([{
                "role": "c", "strategy": "code-test-isolated", "review_base": "review-input",
            }]))
            real_decide = vm.decide_dispatch

            def decide_then_change(*args, **kwargs):
                decision = real_decide(*args, **kwargs)
                git("branch", "-f", "review-input", new_sha)
                plan.write_text(json.dumps({"project_root": str(root / "other"), "tasks": []}))
                spec.unlink()
                return decision

            with (patch.object(vm, "load_remote_config", return_value=self.cfg),
                  patch.object(vm, "decide_dispatch", side_effect=decide_then_change),
                  patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  patch.object(vm, "_remote_checked", side_effect=self._stage_remote) as upload,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror"),
                  patch.object(vm.os, "execv",
                               side_effect=AssertionError(
                                   "local dispatch must not execv the test process")) as execv,
                  patch.object(vm.subprocess, "run", side_effect=self._fake_ssh_run)):
                self.assertEqual(vm.main([
                    "dispatch", "--", "start", "--plan", str(root / "superseded-plan"),
                    "--plan", str(plan), "--task-id", "t",
                    "--verify-spec", str(root / "superseded-spec"), "--verify-spec=" + str(spec),
                ]), 0)
            execv.assert_not_called()
            self.assertEqual(sync.call_args.kwargs["preserve_refs"], (old_sha,))
            uploaded_plan, uploaded_spec = [json.loads(call.args[3]) for call in upload.call_args_list
                                             if len(call.args) > 3]
            self.assertEqual(uploaded_plan["project_root"], "/work/current")
            self.assertEqual(uploaded_plan["tasks"][0]["write_paths"], ["a.txt"])
            self.assertEqual(uploaded_spec[0]["review_base"], old_sha)

    def test_dispatch_local_branch_cannot_execv_the_test_process(self):
        # A test body explicitly setting OMB_EXEC_TARGET must still steer
        # dispatch to the local branch, but reaching os.execv must fail
        # visibly instead of replacing this test process with the runner.
        with (patch.object(vm, "load_remote_config", return_value=self.cfg),
              patch.object(vm, "ensure_vm_running") as start_vm,
              patch.dict(os.environ, {"OMB_EXEC_TARGET": "local"}),
              patch.object(vm.os, "execv",
                           side_effect=AssertionError(
                               "local dispatch must not execv the test process")) as execv):
            with self.assertRaisesRegex(AssertionError, "must not execv"):
                vm.main(["dispatch", "--", "doctor"])
        start_vm.assert_not_called()
        execv.assert_called_once()
        self.assertEqual(execv.call_args.args[1][1:], ["doctor"])

    @staticmethod
    def _stage_remote(_cfg, _ip, command, data=None, timeout=120):
        if data is None:
            import re
            name = re.search(r"omb-vm-stage-[A-Za-z0-9_-]+", command).group()
            return f"/home/fixture/.cache/omb-staged/{name}"
        return ""

    def test_slice_screens_descendants_and_actual_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            profile = {"verification_policy": {
                "version": 1, "merge_review_profile": "p",
                "stages": {"pr": {}, "merge": {"test_commands": ["true"]}, "slice": {
                    "rules": [{"name": "fixtures", "when_paths": ["fixtures/*.py"],
                               "verifiers": [{"role": "c", "strategy": "code-test-isolated",
                                              "profile": "p", "copy_ignored_paths": ["vendor/sdk"]}]}],
                }},
            }}
            (repo / ".omb-runner.json").write_text(json.dumps(profile))
            git("add", ".omb-runner.json")
            git("commit", "-qm", "policy")
            plan = root / "plan.json"
            db = root / "d.sqlite3"
            argv = ["start", "--plan", str(plan), "--task-id", "t"]

            def write_plan(scope):
                plan.write_text(json.dumps({"project_root": str(repo), "tasks": [
                    {"task_id": "t", "write_paths": [scope]},
                ]}))

            write_plan("fixtures.txt")
            self.assertEqual(self._dispatch(argv, db), "vm")
            for scope in ("fixtures/", "fixtures/nested"):
                with self.subTest(scope=scope):
                    write_plan(scope)
                    self.assertEqual(self._dispatch(argv, db), "local")
                    with patch.object(vm, "ensure_vm_running") as start:
                        with self.assertRaisesRegex(ValueError, "copy_ignored_paths"):
                            vm.run_remote_omb(self.cfg, argv)
                        start.assert_not_called()
            profile["verification_policy"]["stages"]["slice"]["rules"][0]["when_paths"] = [".//fixtures/*.py"]
            (repo / ".omb-runner.json").write_text(json.dumps(profile))
            write_plan("fixtures")
            self.assertEqual(self._dispatch(argv, db), "local")
            write_plan("a.txt")
            (repo / "fixtures").mkdir()
            (repo / "fixtures" / "new.py").write_text("fixture")
            self.assertEqual(self._dispatch(argv, db), "local")

    def test_gui_inputs_must_be_in_git_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            (repo / ".gitignore").write_text("private/\n")
            folder = repo / "private"
            folder.mkdir()
            plan = folder / "plan.json"
            skill = folder / "skill.md"
            artifact = folder / "app.bin"
            for path in (plan, skill, artifact):
                path.write_text("{}")
            spec = root / "spec.json"
            spec.write_text(json.dumps([{
                "role": "gui", "strategy": "gui-background", "acceptance_plan_path": "private/plan.json",
            }]))
            argv = ["review", "--base", "HEAD", "--repo", str(repo)]
            variants = (["--verify-spec", str(spec)], ["--gui-design-skill", str(skill)],
                        ["--gui-artifact-path", str(artifact)])
            for opts in variants:
                with self.subTest(opts=opts):
                    self.assertEqual(self._dispatch(argv + opts, root / "db"), "local")
                    with patch.object(vm, "ensure_vm_running") as start:
                        with self.assertRaisesRegex(ValueError, "ignored"):
                            vm.run_remote_omb(self.cfg, argv + opts)
                        start.assert_not_called()
            git("add", "-f", "private")
            for opts in variants:
                self.assertEqual(self._dispatch(argv + opts, root / "db"), "vm")
            (repo / "visible.md").write_text("visible")
            (repo / "visible.json").write_text("{}")
            spec.write_text(json.dumps([{
                "role": "gui", "strategy": "gui-background", "acceptance_plan_path": "visible.json",
            }]))
            for opts in (["--verify-spec", str(spec)], ["--gui-design-skill", "visible.md"]):
                self.assertEqual(self._dispatch(argv + opts, root / "db"), "vm")

    def test_gui_spec_and_explicit_plan_take_precedence_over_profile_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, _git = self._make_git_repo(root)
            (repo / ".gitignore").write_text("host/\n")
            (repo / "host").mkdir()
            (repo / "host" / "skill.md").write_text("host skill")
            (repo / "host" / "plan.json").write_text("{}")
            (repo / "transfer.md").write_text("transferable skill")
            (repo / "transfer.json").write_text("{}")
            (repo / ".omb-runner.json").write_text(json.dumps({"gui_test": {
                "design_skills": ["host/skill.md"], "acceptance_plan_path": "host/plan.json",
            }}))
            spec = root / "spec.json"
            args = ["review", "--base", "HEAD", "--repo", str(repo), "--verify-spec", str(spec)]
            db = root / "db"
            for strategy, field, value in (
                ("gui-background", "acceptance_plan_path", "transfer.json"),
                ("gui-design", "design_skills", ["transfer.md"]),
            ):
                with self.subTest(strategy=strategy):
                    spec.write_text(json.dumps([{"role": "gui", "strategy": strategy}]))
                    self.assertEqual(self._dispatch(args, db), "local")
                    spec.write_text(json.dumps([{"role": "gui", "strategy": strategy, field: value}]))
                    self.assertEqual(self._dispatch(args, db), "vm")
            spec.write_text(json.dumps([{"role": "gui", "strategy": "gui-background"}]))
            self.assertEqual(self._dispatch(
                args + ["--acceptance-plan", str(repo / "host" / "plan.json")], db,
            ), "vm")

    def test_changed_checkout_is_rejected_before_any_repo_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, _git = self._make_git_repo(root)

            def startup(_cfg):
                (repo / "a.txt").write_text("changed after screening")
                return "192.0.2.1"

            with (patch.object(vm, "ensure_vm_running", side_effect=startup),
                  patch.object(vm, "_remote_checked") as transfer):
                with self.assertRaisesRegex(ValueError, "checkout changed after VM screening"):
                    vm.run_remote_omb(self.cfg, ["review", "--base", "HEAD", "--repo", str(repo)])
            transfer.assert_not_called()

    def test_unknown_option_is_not_forwarded_to_remote_argparse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, _git = self._make_git_repo(root)
            path = root / "spec.json"
            path.write_text("[]")
            args = ["review", "--repo", str(repo), "--verify-s", str(path)]
            self.assertEqual(self._dispatch(args, root / "db"), "local")
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaisesRegex(ValueError, "unknown VM input option"):
                    vm.run_remote_omb(self.cfg, args)
            start.assert_not_called()

    def test_verify_spec_uses_normalizer_and_stages_validated_content(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, _git = self._make_git_repo(root)
            bad = root / "bad.json"
            bad.write_text(json.dumps([{
                "role": "c", "strategy": "code-test-isolated",
                "test_commands": "python3 -m unittest",
            }]))
            with self.assertRaises(ValueError):
                vm._load_verify_spec_snapshot(str(bad))
            reason = vm._dispatch_blocker_reason(
                ["review", "--repo", str(repo), "--verify-spec", str(bad)])
            self.assertIn("invalid --verify-spec", reason)
            with patch.object(vm, "ensure_vm_running") as start:
                with self.assertRaises(ValueError):
                    vm.run_remote_omb(self.cfg, [
                        "review", "--repo", str(repo), "--verify-spec", str(bad)])
                start.assert_not_called()
            good = root / "good.json"
            good.write_text(json.dumps([{
                "role": "c", "strategy": "code-test-isolated",
                "test_commands": [f"python3 {repo}/tests/run.py"],
            }]))
            cache = {}
            inputs = vm._upload_arguments(
                ["review", "--base", "HEAD", "--repo", str(repo), "--verify-spec", str(good)])
            vm._validate_local_inputs(inputs, prepared=cache)
            self.assertEqual(cache["specs"], json.loads(good.read_text()))
            good.write_text("{not-json")
            copied = vm._rewrite_staged_json(cache["specs"], {str(repo): "/work/current"}, "--verify-spec", {})
            staged = json.loads(copied)
            self.assertEqual(staged[0]["role"], "c")
            self.assertEqual(staged[0]["test_commands"],
                             ["python3 /work/current/tests/run.py"])

    def test_mirror_poll_holds_shared_lock_without_resetting_transfer_activity(self):
        import time as _time
        from dataclasses import replace
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            cfg = replace(self.cfg, project="test",
                          remote_machinery_root=str(root / "mach"))
            locks = Path(cfg.remote_state_dir) / "locks"
            locks.mkdir(parents=True)
            lock = locks / "admission.lock"
            lock.write_text("")
            activity = locks / "transfer.activity"
            probe_script = (
                "import fcntl\n"
                f"fd = open({str(lock)!r}, 'r+b')\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('acquired-exclusive')\n"
                "except BlockingIOError:\n"
                "    print('shared-lock-held')\n"
            )
            body = "python3 -c " + shlex.quote(probe_script)
            cmd = vm._remote_admission_command(cfg, body, touch_activity=False)
            self.assertNotIn("transfer.activity", cmd)
            res = subprocess.run(["/bin/sh", "-ec", cmd], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "shared-lock-held")
            self.assertFalse(activity.exists())
            activity.write_text("")
            old = _time.time() - 7200
            os.utime(activity, (old, old))
            res = subprocess.run(["/bin/sh", "-ec", cmd], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "shared-lock-held")
            self.assertLess(abs(activity.stat().st_mtime - old), 1.0)
            default_cmd = vm._remote_admission_command(cfg, "true")
            self.assertIn("transfer.activity", default_cmd)
            subprocess.run(["/bin/sh", "-ec", default_cmd], capture_output=True, text=True, check=True)
            self.assertLess(_time.time() - activity.stat().st_mtime, 60.0)
            # pull_mirror uses the no-touch admission wrapper.
            mirror_dir = root / "mirror"
            captured = {}
            def fake_receive(_cfg, _ip, command, _stream):
                captured["command"] = command
                raise ValueError("stop after capture")
            with (patch.object(vm, "LOCAL_STATE_ROOT", root),
                  patch.object(vm, "LOCAL_MIRROR_DIR", mirror_dir),
                  patch.object(vm, "LOCAL_MIRROR_DB", mirror_dir / "runner.sqlite3"),
                  patch.object(vm, "LOCAL_PULL_LOCK", root / "pull.lock"),
                  patch.object(vm, "_read_instance_cache", return_value={}),
                  patch.object(vm, "_describe_instance", return_value={
                      "status": "RUNNING", "nat_ip": "192.0.2.1"}),
                  patch.object(vm, "_receive_mirror", side_effect=fake_receive)):
                self.assertEqual(vm.pull_mirror(cfg, quiet=True, cache_ttl_sec=0), 0)
            self.assertIn("command", captured)
            self.assertNotIn("transfer.activity", captured["command"])

    def test_omb_vm_entrypoint_ignores_cwd_poisoning(self):
        entry = Path(vm.__file__).resolve().parents[2] / "bin" / "omb-vm"
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "omb_runner.py").write_text('raise RuntimeError("HIJACKED")\n')
            proc = subprocess.run([str(entry), "--help"], cwd=tmp,
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("HIJACKED", proc.stdout + proc.stderr)

    def test_canonical_gui_inputs_map_to_linked_worktree_only_when_transferable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            (repo / "acceptance.json").write_text('{"plan": true}\n')
            (repo / "dist").mkdir()
            (repo / "dist" / "app.bin").write_bytes(b"artifact-bytes")
            (repo / "profile-artifact.bin").write_bytes(b"profile-bytes")
            (repo / ".omb-runner.json").write_text(json.dumps({
                "gui_test": {
                    "acceptance_plan_path": f"{repo}/acceptance.json",
                    "artifact_path": f"{repo}/profile-artifact.bin",
                },
            }))
            git("add", ".")
            git("commit", "-qm", "tracked gui inputs")
            wt = root / "wt"
            wt2 = root / "wt2"
            git("worktree", "add", "-q", "-b", "feature", str(wt))
            git("worktree", "add", "-q", "--detach", str(wt2))
            db = root / "d.sqlite3"
            _make_db(db, [])
            argv = ["review", "--base", "HEAD", "--repo", str(wt)]

            # Repro A: profile acceptance plan described via canonical root.
            self.assertEqual(self._dispatch(argv, db), "vm")
            # Repro B: CLI artifact described via canonical root.
            self.assertEqual(self._dispatch(
                argv + ["--gui-artifact-path", f"{repo}/dist/app.bin"], db), "vm")
            spec = root / "gui-spec.json"
            spec.write_text(json.dumps([{
                "role": "gui", "strategy": "gui-background",
                "acceptance_plan_path": f"{repo}/acceptance.json",
            }]))
            self.assertEqual(self._dispatch(argv + ["--verify-spec", str(spec)], db), "vm")
            self.assertIsNone(vm._gui_file_blocker(
                f"{repo}/acceptance.json", wt, "plan"))
            self.assertIsNone(vm._gui_file_blocker(
                f"{repo}/dist/app.bin", wt, "artifact", artifact=True))

            # Generated nonexistent canonical artifact behavior is unchanged.
            self.assertIsNone(vm._gui_file_blocker(
                f"{repo}/dist/new.bin", wt, "artifact", artifact=True, generated=True))
            self.assertIsNotNone(vm._gui_file_blocker(
                f"{repo}/dist/new.bin", wt, "artifact", artifact=True))

            # Existing content must match the worktree bytes exactly.
            (wt / "acceptance.json").write_text('{"plan": false}\n')
            (wt / "dist" / "app.bin").write_bytes(b"changed-bytes")
            self.assertEqual(self._dispatch(argv, db), "local")
            self.assertEqual(self._dispatch(
                argv + ["--gui-artifact-path", f"{repo}/dist/app.bin"], db), "local")
            (wt / "acceptance.json").write_text('{"plan": true}\n')
            (wt / "dist" / "app.bin").write_bytes(b"artifact-bytes")

            # Untracked, canonical-only, and missing worktree copies stay local.
            (repo / "untracked.json").write_text("same\n")
            (wt / "untracked.json").write_text("same\n")
            reason = vm._gui_file_blocker(f"{repo}/untracked.json", wt, "plan")
            self.assertIsNotNone(reason)
            self.assertIn("not part of the synced checkout", reason)
            spec.write_text(json.dumps([{
                "role": "gui", "strategy": "gui-background",
                "acceptance_plan_path": f"{repo}/untracked.json",
            }]))
            self.assertEqual(self._dispatch(argv + ["--verify-spec", str(spec)], db), "local")
            (repo / "canonical-only.json").write_text("only canonical\n")
            self.assertIsNotNone(vm._gui_file_blocker(
                f"{repo}/canonical-only.json", wt, "plan"))
            (wt / "acceptance.json").unlink()
            self.assertIsNotNone(vm._gui_file_blocker(
                f"{repo}/acceptance.json", wt, "plan"))
            self.assertEqual(self._dispatch(argv, db), "local")
            (wt / "acceptance.json").write_text('{"plan": true}\n')

            # Another worktree, external paths, traversal, and links stay local.
            self.assertEqual(self._dispatch(
                argv + ["--gui-artifact-path", f"{wt2}/dist/app.bin"], db), "local")
            outside = root / "outside"
            outside.mkdir()
            (outside / "plan.json").write_text("{}\n")
            self.assertIsNotNone(vm._gui_file_blocker(str(outside / "plan.json"), wt, "plan"))
            self.assertIsNotNone(vm._gui_file_blocker(
                f"{repo}/../outside/plan.json", wt, "plan"))
            (repo / "link-plan.json").symlink_to(outside / "plan.json")
            self.assertIsNotNone(vm._gui_file_blocker(
                f"{repo}/link-plan.json", wt, "plan"))

    def test_gui_file_blocker_expands_home_and_tilde_consistently(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            repo, _git = self._make_git_repo(home)
            (repo / "build").mkdir()
            artifact = repo / "build" / "out"
            artifact.write_text("ok\n")
            _git("add", "build/out")
            _git("commit", "-qm", "track build output")
            with patch.dict(os.environ, {"HOME": str(home)}):
                self.assertIsNone(
                    vm._gui_file_blocker("~/repo/build/out", repo, "artifact", artifact=True),
                )
                self.assertIsNone(
                    vm._gui_file_blocker("$HOME/repo/build/out", repo, "artifact", artifact=True),
                )
                for outside in ("~/outside/out", "$HOME/outside/out"):
                    reason = vm._gui_file_blocker(
                        outside, repo, "artifact", artifact=True, generated=True,
                    )
                    self.assertIsNotNone(reason, outside)
                    self.assertIn("outside the synced repo", reason)
                self.assertIsNotNone(
                    vm._gui_file_blocker("~/repo/../outside/out", repo, "artifact", artifact=True, generated=True),
                )

    def test_remote_vm_passes_host_merge_base_not_ref_tip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            merge_base = git("rev-parse", "HEAD").decode().strip()
            git("checkout", "-qb", "base-branch")
            (repo / "base.txt").write_text("base tip\n")
            git("add", "base.txt")
            git("commit", "-qm", "advance base-branch")
            base_tip = git("rev-parse", "HEAD").decode().strip()
            git("checkout", "-q", "-b", "feature", merge_base)
            (repo / "feat.txt").write_text("feature\n")
            git("add", "feat.txt")
            git("commit", "-qm", "feature commit")
            self.assertNotEqual(merge_base, base_tip)
            spec = [{
                "role": "reviewer", "strategy": "code-review-deep",
                "review_base": "base-branch", "required": True,
            }]
            spec_file = root / "spec.json"
            spec_file.write_text(json.dumps(spec))
            prepared = {}
            inputs = vm._upload_arguments([
                "review", "--repo", str(repo), "--base", "base-branch",
                "--verify-spec", str(spec_file),
            ])
            vm._validate_local_inputs(inputs, prepared=prepared, cfg=self.cfg)
            # Policy comparison stays anchored at the start-time merge-base,
            # while verification refs preserve the base ref's target commit.
            self.assertEqual(prepared["data"]["protected_base"], merge_base)
            self.assertEqual(prepared["refs"]["base-branch"], base_tip)
            self.assertEqual(prepared["spec_base_map"]["base-branch"], base_tip)

            captured = {}
            def fake_run(argv, **_kwargs):
                captured["cmd"] = argv[-1]
                return subprocess.CompletedProcess(argv, 0)

            with (patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
                  patch.object(vm, "sync_repo_to_vm", return_value="/work/current") as sync,
                  patch.object(vm, "_remote_checked", side_effect=self._stage_remote) as upload,
                  patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
                  patch.object(vm, "pull_mirror", return_value=0),
                  patch.object(vm.subprocess, "run", side_effect=fake_run)):
                vm._run_prepared_remote_omb(self.cfg, prepared)
            uploaded_spec = json.loads([call.args[3] for call in upload.call_args_list
                                        if len(call.args) > 3][0])
            self.assertIn(merge_base, sync.call_args.kwargs["preserve_refs"])
            self.assertIn(base_tip, sync.call_args.kwargs["preserve_refs"])
            self.assertIn(f"--base {base_tip}", captured["cmd"])
            self.assertNotIn(f"--base {merge_base}", captured["cmd"])
            self.assertEqual(uploaded_spec[0]["review_base"], base_tip)

            # Implicit branch_base_ref injection pins the ref target as well.
            data, refs, injected, spec_bases = vm._prepare_run_inputs(
                vm._upload_arguments(["review", "--repo", str(repo)]),
                repo, {"branch_base_ref": "base-branch"}, None, [],
            )
            self.assertEqual(data["protected_base"], merge_base)
            self.assertEqual(refs["base-branch"], base_tip)
            self.assertEqual(injected, base_tip)
            self.assertEqual(spec_bases, {})

    def test_effective_changed_paths_sees_assume_unchanged_and_skip_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            (repo / "hidden.py").write_text("v1\n")
            (repo / "skipped.py").write_text("v1\n")
            git("add", "hidden.py", "skipped.py")
            git("commit", "-qm", "track files")
            (repo / "hidden.py").write_text("v2\n")
            (repo / "skipped.py").write_text("v2\n")
            git("update-index", "--assume-unchanged", "hidden.py")
            git("update-index", "--skip-worktree", "skipped.py")
            changed = vm._effective_changed_paths(
                repo, "review", "pr", None, "HEAD", None,
            )
            self.assertIsNotNone(changed)
            self.assertIn("hidden.py", changed)
            self.assertIn("skipped.py", changed)
            policy = {
                "version": 1,
                "merge_review_profile": "p",
                "stages": {
                    "slice": {},
                    "pr": {"rules": [{
                        "name": "needs-ignored",
                        "when_paths": ["hidden.py"],
                        "verifiers": [{
                            "role": "code-tester",
                            "strategy": "code-test-isolated",
                            "profile": "p",
                            "copy_ignored_paths": [".env"],
                        }],
                    }]},
                    "merge": {"test_commands": ["true"]},
                },
            }
            blocker = vm._repo_profile_blocker(
                repo, profile={"verification_policy": policy}, stage="pr",
                changed_paths=changed, write_scopes=[], explicit_specs=[],
                staged_acceptance=False,
            )
            self.assertIsNotNone(blocker)
            self.assertIn("copy_ignored_paths", blocker)

    def test_submodule_screening_catches_staged_submodule_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            sub_sha = git("rev-parse", "HEAD").decode().strip()
            git("update-index", "--add", "--cacheinfo", f"160000,{sub_sha},submod")
            git("commit", "-qm", "add submodule gitlink")
            # Stage deletion so the index has no 160000 entry while HEAD still does.
            git("rm", "--cached", "submod")
            self.assertNotIn(b"160000 ", vm._local_git(repo, "ls-files", "--stage", "-z"))
            self.assertTrue(vm._repo_has_submodules(repo))
            self.assertTrue(vm._repo_has_submodules(repo, strict=True))
            reason = vm._dispatch_blocker_reason(["review", "--repo", str(repo)])
            self.assertEqual(reason, "repository has Git submodules")
            with self.assertRaisesRegex(ValueError, "submodules"):
                vm._validate_local_repo(str(repo))

    def test_sparse_checkout_omissions_block_vm_transfer_before_start(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            (repo / "omitted.txt").write_text("tracked\n")
            git("add", "omitted.txt")
            git("commit", "-qm", "add tracked file")
            git("config", "core.sparseCheckout", "true")
            (repo / ".git" / "info" / "sparse-checkout").write_text("/a.txt\n")
            git("update-index", "--skip-worktree", "omitted.txt")
            (repo / "omitted.txt").unlink()
            reason = vm._dispatch_blocker_reason(["review", "--repo", str(repo)])
            self.assertIsNotNone(reason)
            self.assertIn("sparse", reason)
            with patch.object(vm, "ensure_vm_running",
                              side_effect=AssertionError("VM must not start")):
                with self.assertRaisesRegex(ValueError, "sparse"):
                    vm.run_remote_omb(self.cfg, ["review", "--repo", str(repo)])
            cfg = RemoteVmConfig(enabled=True, project="test",
                                 remote_worktrees_root=str(root / "remote"),
                                 remote_machinery_root=str(root / "tools"))
            with patch.object(vm, "_ssh_exec",
                              side_effect=AssertionError("no VM transfer")):
                with self.assertRaisesRegex(ValueError, "sparse"):
                    vm.sync_repo_to_vm(cfg, "192.0.2.1", str(repo))
            # Restoring the omitted file completes the tree, so the sparse
            # flag alone no longer blocks transfer.
            (repo / "omitted.txt").write_text("tracked\n")
            self.assertIsNone(vm._dispatch_blocker_reason(["review", "--base", "HEAD", "--repo", str(repo)]))

    def test_sparse_omission_created_during_vm_sync_is_blocked_before_return(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            head = git("rev-parse", "HEAD").decode().strip()
            before = vm.integrations.policy_snapshot(str(repo), head)
            self.assertIsNotNone(before)
            cfg = RemoteVmConfig(enabled=True, project="test",
                                 remote_worktrees_root=str(root / "remote"),
                                 remote_machinery_root=str(root / "tools"))
            _install_offline_runner_source(root / "tools")

            # Simulate a sparse omission appearing in the local checkout while
            # SSH transfer commands run after the start-time precheck.
            def offline_ssh(_cfg, _ip, command, **kwargs):
                env = dict(vm.repo_profile.clean_git_env(), GIT_ALLOW_PROTOCOL="file",
                           GIT_CONFIG_COUNT="1",
                           GIT_CONFIG_KEY_0=f"url.{repo}.insteadOf",
                           GIT_CONFIG_VALUE_0="https://example.invalid/team/project.git")
                command = command.replace("remote get-url origin", "config remote.origin.url")
                result = subprocess.run(["/bin/sh", "-ec", command],
                                        input=kwargs.get("stdin_data"),
                                        env=env, capture_output=True)
                if result.returncode == 0 and not triggered:
                    triggered.append(True)
                    git("config", "core.sparseCheckout", "true")
                    (repo / ".git" / "info" / "sparse-checkout").write_text("/a.txt\n")
                    git("update-index", "--skip-worktree", "a.txt")
                    (repo / "a.txt").unlink()
                return result

            triggered = []
            with patch.object(vm, "_ssh_exec", side_effect=offline_ssh):
                with self.assertRaisesRegex(ValueError, "sparse.*use --local"):
                    vm.sync_repo_to_vm(cfg, "192.0.2.1", str(repo))
            self.assertTrue(triggered)
            self.assertIn("a.txt", vm.integrations.sparse_checkout_omitted_paths(str(repo)))
            self.assertEqual(vm.integrations.policy_snapshot(str(repo), head), before)
            # The remote worktree was created with the file while local omitted
            # it; the transfer must fail before returning that divergent path.
            targets = list((root / "remote").glob("task-*"))
            self.assertTrue(targets)
            self.assertEqual((targets[0] / "a.txt").read_text(), "base\n")

    def test_macos_host_executable_paths_are_screened(self):
        for cmd in (
            "/opt/homebrew/bin/python3 -m unittest",
            "FOO=/opt/homebrew/bin/python3 run",
            "/usr/local/opt/python/bin/python3 -m unittest",
            "/usr/local/Cellar/python/3.12/bin/python3 -m unittest",
            "/System/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
            "/Library/Developer/CommandLineTools/usr/bin/python3",
        ):
            self.assertTrue(vm._looks_macos_specific(cmd), cmd)
            reason = vm._dispatch_blocker_reason([
                "review", "--repo", "/nonexistent", "--test-cmd", cmd,
            ])
            self.assertEqual(reason, "macOS --test-cmd requires a local host", cmd)
        for portable in ("python3 -m unittest", "/usr/bin/python3 -m unittest"):
            self.assertFalse(vm._looks_macos_specific(portable), portable)

    def test_filemode_false_hidden_mode_changes_refused_before_vm_transfer(self):
        for label, name, committed_mode, actual_mode in (
            ("executable-to-plain", "release check.sh", 0o755, 0o644),
            ("plain-to-executable", "실행 검사.sh", 0o644, 0o755),
        ):
            with self.subTest(case=label), _vm_workspace() as tmp:
                root = Path(tmp).resolve()
                repo, git = self._make_git_repo(root)
                git("config", "core.fileMode", "true")
                script = repo / name
                script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                script.chmod(committed_mode)
                git("add", ".")
                git("commit", "-qm", "add tracked script")
                head = git("rev-parse", "HEAD").decode().strip()
                before = vm.integrations.policy_snapshot(str(repo), head)
                self.assertIsNotNone(before)
                git("config", "core.fileMode", "false")
                script.chmod(actual_mode)
                # Git's diff and policy snapshot hide the executable-bit drift.
                self.assertEqual(git("diff", "--binary", "HEAD", "--"), b"")
                self.assertEqual(vm.integrations.policy_snapshot(str(repo), head), before)

                reason = vm._dispatch_blocker_reason(["review", "--repo", str(repo)])
                self.assertIsNotNone(reason)
                self.assertIn("core.fileMode=false", reason)
                self.assertEqual(self._dispatch(
                    ["review", "--repo", str(repo)], root / "db"), "local")

                cfg = RemoteVmConfig(
                    enabled=True, project="test",
                    remote_worktrees_root=str(root / "remote"),
                    remote_machinery_root=str(root / "tools"),
                )
                with (patch.object(vm, "load_remote_config", return_value=cfg),
                      patch.object(vm, "ensure_vm_running") as start,
                      patch.object(vm, "_remote_checked") as transfer):
                    with self.assertRaisesRegex(ValueError, "core.fileMode=false.*use --local"):
                        vm.run_remote_omb(self.cfg, ["review", "--repo", str(repo)])
                    start.assert_not_called()
                    transfer.assert_not_called()
                with (patch.object(vm, "load_remote_config", return_value=cfg),
                      patch.object(vm, "ensure_vm_running") as start):
                    with self.assertRaisesRegex(ValueError, "core.fileMode=false.*use --local"):
                        vm.main(["sync-repo", str(repo)])
                    start.assert_not_called()
                with (patch.object(vm, "_ssh_exec",
                                   side_effect=AssertionError("no VM transfer")),
                      patch.object(vm, "_untracked_archive",
                                   side_effect=AssertionError("no archive build"))):
                    with self.assertRaisesRegex(ValueError, "core.fileMode=false.*use --local"):
                        vm.sync_repo_to_vm(cfg, "192.0.2.1", str(repo))

    def test_filemode_false_preserves_supported_dirty_and_untracked_transfer(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            git("config", "core.fileMode", "true")
            (repo / ".gitignore").write_text("ignored/\n")
            script = repo / "bin run.sh"
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o755)
            plain = repo / "plain file.txt"
            plain.write_text("plain\n")
            plain.chmod(0o644)
            (repo / "doc link").symlink_to("plain file.txt")
            (repo / "deleted.txt").write_text("remove\n")
            (repo / "both.txt").write_text("base\n")
            git("add", ".")
            git("commit", "-qm", "mode fixtures")
            git("config", "core.fileMode", "false")
            (repo / "deleted.txt").unlink()
            (repo / "both.txt").write_text("index\n")
            git("add", "both.txt")
            (repo / "both.txt").write_text("working\n")
            (repo / "ignored").mkdir()
            (repo / "ignored" / "private.db").write_text("ignored\n")
            (repo / "untracked note.txt").write_text("upload me\n")
            (repo / "untracked note.txt").chmod(0o644)
            self.assertIsNone(vm._dispatch_blocker_reason(["review", "--base", "HEAD", "--repo", str(repo)]))

            cfg = RemoteVmConfig(
                enabled=True, project="test",
                remote_worktrees_root=str(root / "remote"),
                remote_machinery_root=str(root / "tools"),
            )
            _install_offline_runner_source(root / "tools")
            origin = "https://example.invalid/team/project.git"

            def offline_ssh(_cfg, _ip, command, **kwargs):
                env = dict(vm.repo_profile.clean_git_env(), GIT_ALLOW_PROTOCOL="file",
                           GIT_CONFIG_COUNT="1",
                           GIT_CONFIG_KEY_0=f"url.{repo}.insteadOf",
                           GIT_CONFIG_VALUE_0=origin)
                command = command.replace("remote get-url origin", "config remote.origin.url")
                return subprocess.run(["/bin/sh", "-ec", command],
                                      input=kwargs.get("stdin_data"),
                                      env=env, capture_output=True)

            with patch.object(vm, "_ssh_exec", side_effect=offline_ssh):
                dst = Path(vm.sync_repo_to_vm(cfg, "192.0.2.1", str(repo)))
            self.assertTrue(dst.joinpath("bin run.sh").stat().st_mode & stat.S_IXUSR)
            self.assertFalse(dst.joinpath("plain file.txt").stat().st_mode & stat.S_IXUSR)
            self.assertTrue(dst.joinpath("doc link").is_symlink())
            self.assertEqual(os.readlink(dst / "doc link"), "plain file.txt")
            self.assertFalse(dst.joinpath("deleted.txt").exists())
            self.assertFalse(dst.joinpath("ignored").exists())
            self.assertEqual(dst.joinpath("untracked note.txt").read_text(), "upload me\n")
            self.assertEqual(stat.S_IMODE((dst / "untracked note.txt").stat().st_mode), 0o644)
            self.assertEqual(dst.joinpath("both.txt").read_text(), "working\n")
            self.assertEqual(subprocess.check_output(
                ["git", "-C", str(dst), "show", ":both.txt"],
                env=vm.repo_profile.clean_git_env()), b"index\n")

    def test_filemode_true_preserves_representable_mode_patches_and_staged_distinction(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            git("config", "core.fileMode", "true")
            off = repo / "toggle off.sh"
            off.write_text("#!/bin/sh\nexit 0\n")
            off.chmod(0o755)
            on = repo / "toggle on.sh"
            on.write_text("#!/bin/sh\nexit 0\n")
            on.chmod(0o644)
            staged = repo / "staged override.sh"
            staged.write_text("#!/bin/sh\nexit 0\n")
            staged.chmod(0o644)
            git("add", ".")
            git("commit", "-qm", "mode toggles")
            git("config", "core.fileMode", "true")
            off.chmod(0o644)
            on.chmod(0o755)
            git("update-index", "--chmod=+x", "staged override.sh")
            # Index 100755 with worktree 100644 is still representable when
            # core.fileMode=true: the working patch restores the actual bit.
            self.assertIn(b"100755 ",
                          git("ls-files", "--stage", "--", "staged override.sh"))
            self.assertFalse(staged.stat().st_mode & stat.S_IXUSR)
            self.assertIsNone(vm._dispatch_blocker_reason(["review", "--base", "HEAD", "--repo", str(repo)]))

            cfg = RemoteVmConfig(
                enabled=True, project="test",
                remote_worktrees_root=str(root / "remote"),
                remote_machinery_root=str(root / "tools"),
            )
            _install_offline_runner_source(root / "tools")
            origin = "https://example.invalid/team/project.git"

            def offline_ssh(_cfg, _ip, command, **kwargs):
                env = dict(vm.repo_profile.clean_git_env(), GIT_ALLOW_PROTOCOL="file",
                           GIT_CONFIG_COUNT="1",
                           GIT_CONFIG_KEY_0=f"url.{repo}.insteadOf",
                           GIT_CONFIG_VALUE_0=origin)
                command = command.replace("remote get-url origin", "config remote.origin.url")
                return subprocess.run(["/bin/sh", "-ec", command],
                                      input=kwargs.get("stdin_data"),
                                      env=env, capture_output=True)

            with patch.object(vm, "_ssh_exec", side_effect=offline_ssh):
                dst = Path(vm.sync_repo_to_vm(cfg, "192.0.2.1", str(repo)))
            self.assertFalse(dst.joinpath("toggle off.sh").stat().st_mode & stat.S_IXUSR)
            self.assertTrue(dst.joinpath("toggle on.sh").stat().st_mode & stat.S_IXUSR)
            self.assertFalse(
                dst.joinpath("staged override.sh").stat().st_mode & stat.S_IXUSR)
            self.assertIn(
                b"100755 ", subprocess.check_output(
                    ["git", "-C", str(dst), "ls-files", "--stage", "--",
                     "staged override.sh"],
                    env=vm.repo_profile.clean_git_env(),
                ))

    def test_filemode_false_change_after_screening_rejected_before_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            git("config", "core.fileMode", "true")
            script = repo / "check script.sh"
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o755)
            git("add", ".")
            git("commit", "-qm", "add executable")
            head = git("rev-parse", "HEAD").decode().strip()
            git("config", "core.fileMode", "false")
            before = vm.integrations.policy_snapshot(str(repo), head)

            def startup(_cfg):
                script.chmod(0o644)
                return "192.0.2.1"

            with (patch.object(vm, "ensure_vm_running", side_effect=startup) as start,
                  patch.object(vm, "_remote_checked",
                               side_effect=AssertionError("no transfer")) as transfer):
                with self.assertRaisesRegex(ValueError, "core.fileMode=false.*use --local"):
                    vm.run_remote_omb(self.cfg, ["review", "--base", "HEAD", "--repo", str(repo)])
            start.assert_called_once_with(self.cfg)
            transfer.assert_not_called()
            self.assertEqual(vm.integrations.policy_snapshot(str(repo), head), before)

    def test_vm_transfer_compares_raw_tracked_bytes_after_git_normalization(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            git("config", "core.autocrlf", "true")
            (repo / "a.txt").write_bytes(b"base\r\n")
            self.assertEqual(git("diff", "HEAD"), b"")
            cfg = RemoteVmConfig(enabled=True, project="test", remote_worktrees_root=str(root / "remote"),
                                 remote_machinery_root=str(root / "tools"))
            _install_offline_runner_source(root / "tools")

            def offline_ssh(_cfg, _ip, command, **kwargs):
                env = dict(vm.repo_profile.clean_git_env(), GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_COUNT="2",
                           GIT_CONFIG_KEY_0=f"url.{repo}.insteadOf",
                           GIT_CONFIG_VALUE_0="https://example.invalid/team/project.git",
                           GIT_CONFIG_KEY_1="core.autocrlf", GIT_CONFIG_VALUE_1="false")
                return subprocess.run(["/bin/sh", "-ec", command.replace(
                    "remote get-url origin", "config remote.origin.url")],
                    input=kwargs.get("stdin_data"), env=env, capture_output=True)

            with patch.object(vm, "_ssh_exec", side_effect=offline_ssh):
                with self.assertRaisesRegex(RuntimeError, "VM checkout does not match local inputs"):
                    vm.sync_repo_to_vm(cfg, "192.0.2.1", str(repo))
            remote, = (root / "remote").glob("task-*")
            self.assertEqual(git("diff", "HEAD", cwd=remote), b"")
            self.assertEqual((remote / "a.txt").read_bytes(), b"base\n")
            self.assertEqual((repo / "a.txt").read_bytes(), b"base\r\n")

    def test_filemode_false_change_during_sync_rejected_before_return(self):
        with _vm_workspace() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            git("config", "core.fileMode", "true")
            script = repo / "check script.sh"
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o755)
            git("add", ".")
            git("commit", "-qm", "add executable")
            head = git("rev-parse", "HEAD").decode().strip()
            git("config", "core.fileMode", "false")
            before = vm.integrations.policy_snapshot(str(repo), head)

            cfg = RemoteVmConfig(
                enabled=True, project="test",
                remote_worktrees_root=str(root / "remote"),
                remote_machinery_root=str(root / "tools"),
            )
            _install_offline_runner_source(root / "tools")
            origin = "https://example.invalid/team/project.git"
            triggered = []

            def offline_ssh(_cfg, _ip, command, **kwargs):
                env = dict(vm.repo_profile.clean_git_env(), GIT_ALLOW_PROTOCOL="file",
                           GIT_CONFIG_COUNT="1",
                           GIT_CONFIG_KEY_0=f"url.{repo}.insteadOf",
                           GIT_CONFIG_VALUE_0=origin)
                command = command.replace("remote get-url origin", "config remote.origin.url")
                result = subprocess.run(["/bin/sh", "-ec", command],
                                        input=kwargs.get("stdin_data"),
                                        env=env, capture_output=True)
                if (result.returncode == 0 and "policy_snapshot" in command
                        and not triggered):
                    triggered.append(True)
                    script.chmod(0o644)
                return result

            with patch.object(vm, "_ssh_exec", side_effect=offline_ssh):
                with self.assertRaisesRegex(ValueError, "core.fileMode=false.*use --local"):
                    vm.sync_repo_to_vm(cfg, "192.0.2.1", str(repo))
            self.assertTrue(triggered)
            self.assertFalse(script.stat().st_mode & stat.S_IXUSR)
            self.assertEqual(vm.integrations.policy_snapshot(str(repo), head), before)
            self.assertTrue(list((root / "remote").glob("task-*")))

    def test_verify_spec_and_profile_specs_share_remap_verifier_spec(self):
        from omb_runner import path_remap
        spec = {
            "role": "code-tester",
            "strategy": "code-test-isolated",
            "artifact_path": "/local/repo/build/app",
            "acceptance_plan_path": "/local/repo/accept.json",
            "target_files": ["/local/repo/docs/a.md"],
            "test_paths": ["/local/repo/tests"],
            "design_skills": ["/local/repo/.agents/skills/s/SKILL.md"],
            "build_cmd": "make -C /local/repo",
            "launch_cmd": "/local/repo/run.sh",
            "test_commands": ["python3 /local/repo/test.py"],
            "copy_ignored_paths": [".env.local"],
            "review_base": "main",
        }
        path_map = {"/local/repo": "/vm/repo"}
        staged = json.loads(vm._rewrite_staged_json([spec], path_map, "--verify-spec", {"main": "a" * 40}))[0]
        profile = path_remap.remap_profile_paths(
            {"verification_policy": {"stages": {"pr": {"verifiers": [spec]}}}},
            path_map,
        )["verification_policy"]["stages"]["pr"]["verifiers"][0]
        self.assertEqual(staged.pop("review_base"), "a" * 40)
        self.assertEqual(profile.pop("review_base"), "main")
        self.assertEqual(staged, profile)
        self.assertEqual(staged["copy_ignored_paths"], [".env.local"])
        with patch.object(vm.path_remap, "remap_verifier_spec", wraps=path_remap.remap_verifier_spec) as spy:
            vm._rewrite_staged_json([spec], path_map, "--verify-spec", {})
        spy.assert_called_once()

    def test_profile_invariant_rules_are_screened_before_vm_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            rule = {
                "name": "mac-invariant", "when_paths": ["a.txt"],
                "commands": ["xcodebuild test -scheme App"], "scope": "gating",
            }
            profile = {"invariant_rules": [rule]}
            blocker = vm._repo_profile_blocker(
                repo, profile=profile, stage="pr", changed_paths=["a.txt"],
                write_scopes=[], explicit_specs=[], staged_acceptance=False,
            )
            self.assertIn("invariant_rules", blocker or "")
            self.assertIn("macOS", blocker or "")
            # A rule for an unrelated path does not block VM dispatch.
            self.assertIsNone(vm._repo_profile_blocker(
                repo, profile=profile, stage="pr", changed_paths=["other.txt"],
                write_scopes=[], explicit_specs=[], staged_acceptance=False,
            ))
            # A prospective write scope matching the rule also screens it.
            self.assertIn("invariant_rules", vm._repo_profile_blocker(
                repo, profile=profile, stage="slice", changed_paths=[],
                write_scopes=["a.txt"], explicit_specs=[], staged_acceptance=False,
            ) or "")
            push_only = {"invariant_rules": [dict(rule, scope="push")]}
            self.assertIsNone(vm._repo_profile_blocker(
                repo, profile=push_only, stage="pr", changed_paths=["a.txt"],
                write_scopes=[], explicit_specs=[], staged_acceptance=False,
            ))
            git("checkout", "-qb", "feature")
            (repo / "a.txt").write_text("changed\n")
            git("add", "a.txt")
            git("commit", "-qm", "feature change")
            profile["branch_base_ref"] = "main"
            (repo / ".omb-runner.json").write_text(json.dumps(profile))
            git("add", ".omb-runner.json")
            git("commit", "-qm", "screened invariant")
            db = root / "d.sqlite3"
            _make_db(db, [])
            self.assertEqual(self._dispatch(["review", "--repo", str(repo)], db), "local")
            reason = vm._dispatch_blocker_reason(["review", "--repo", str(repo)])
            self.assertIn("invariant_rules", reason or "")

    def test_ambient_git_config_cannot_hide_untracked_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            head = git("rev-parse", "HEAD").decode().strip()
            self.assertEqual(
                vm.integrations.policy_snapshot(str(repo), head),
                vm.integrations.policy_snapshot(str(repo), head),
            )
            (repo / "secret.py").write_text("UNTRACKED = 1\n", encoding="utf-8")
            exclude = root / "ambient-exclude"
            exclude.write_text("secret.py\nauth.json\n", encoding="utf-8")
            poisoned = {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.excludesFile",
                "GIT_CONFIG_VALUE_0": str(exclude),
            }
            with patch.dict(os.environ, poisoned, clear=False):
                baseline = vm.integrations.policy_snapshot(str(repo), head)
                self.assertIsNotNone(baseline)
                (repo / "auth.json").write_text("{}", encoding="utf-8")
                self.assertNotEqual(
                    vm.integrations.policy_snapshot(str(repo), head), baseline,
                )
                from omb_runner import verifiers
                self.assertIn("secret.py", verifiers._collect_untracked_files(repo))
                with patch.object(
                    vm, "ensure_vm_running",
                    side_effect=AssertionError("VM must not start"),
                ) as start:
                    with self.assertRaisesRegex(ValueError, "untracked input"):
                        vm.run_remote_omb(
                            self.cfg, ["review", "--repo", str(repo), "--base", "main"],
                        )
                start.assert_not_called()

            env = {
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.excludesFile",
                "GIT_CONFIG_VALUE_0": "/tmp/ambient",
                "GIT_CONFIG_PARAMETERS": "'ignored'",
                "GIT_CONFIG_SYSTEM": "/tmp/ambient-system",
                "GIT_DIFF_OPTS": "--unified=0",
            }
            canonical = vm.integrations.review_patch_env(env)
            self.assertEqual(canonical["PATH"], "/usr/bin:/bin")
            self.assertEqual(canonical["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertEqual(canonical["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertEqual(canonical["GIT_ATTR_NOSYSTEM"], "1")
            self.assertEqual(canonical["LC_ALL"], "C")
            for removed in (
                "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0",
                "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_SYSTEM", "GIT_DIFF_OPTS",
            ):
                self.assertNotIn(removed, canonical)
            self.assertEqual(env["GIT_CONFIG_COUNT"], "1")

    def test_vm_preflight_rejects_missing_origin_and_untracked_symlink_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            git("remote", "remove", "origin")
            with patch.object(
                vm, "ensure_vm_running",
                side_effect=AssertionError("VM must not start"),
            ) as start:
                with self.assertRaisesRegex(ValueError, "origin"):
                    vm.run_remote_omb(
                        self.cfg, ["review", "--repo", str(repo), "--base", "main"],
                    )
            start.assert_not_called()
            with (patch.object(vm, "load_remote_config", return_value=self.cfg),
                  patch.object(
                      vm, "ensure_vm_running",
                      side_effect=AssertionError("VM must not start"),
                  ) as start):
                with self.assertRaisesRegex(ValueError, "origin"):
                    vm.main(["sync-repo", str(repo)])
            start.assert_not_called()
            git("remote", "add", "origin", "https://example.invalid/team/project.git")
            (repo / "loop").symlink_to("loop")
            with patch.object(
                vm, "ensure_vm_running",
                side_effect=AssertionError("VM must not start"),
            ) as start:
                with self.assertRaisesRegex(ValueError, "untracked input"):
                    vm.run_remote_omb(
                        self.cfg, ["review", "--repo", str(repo), "--base", "main"],
                    )
            start.assert_not_called()
            target, _ = decide_dispatch(
                ["review", "--repo", str(repo), "--base", "main"],
                remote_cfg=self.cfg, local_db=root / "local.sqlite3",
                mirror_db=root / "mirror.sqlite3", env={},
                repo_has_remote_fn=lambda _: True,
            )
            self.assertEqual(target, "local")

    def test_auto_dispatch_keeps_registered_work_items_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            db = root / "local.sqlite3"
            with closing(store.connect(db)) as conn:
                store.register_work_item(conn, work_item_id="item", project_id="p",
                                         title="Review", acceptance=["Review the change"])
            args = ["review", "--repo", str(repo), "--base", git("rev-parse", "HEAD").decode().strip()]
            self.assertEqual(self._dispatch(args, db), "vm")
            self.assertEqual(self._dispatch(["--vm", *args, "--work-item-id", "item"], db), "vm")
            plan = root / "plan.json"
            plan.write_text(json.dumps({"project_root": str(repo), "tasks": [
                {"task_id": "a", "work_item_id": "item", "write_paths": ["a.txt"]},
                {"task_id": "b", "write_paths": ["a.txt"]}]}))
            planned = ["--plan", str(plan), "--task-id"]
            self.assertEqual(self._dispatch([*args, *planned, "b"], db), "vm")
            for request in ([*args, "--work-item-id=item"], [*args, *planned, "a"],
                            ["start", "--repo", str(repo), *planned, "a"]):
                with self.subTest(argv=request):
                    self.assertEqual(self._dispatch(request, db), "local")

    def test_vm_preflight_on_unprofiled_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            args = ["review", "--repo", str(repo)]
            base = ["--base", git("rev-parse", "HEAD").decode().strip()]
            self.assertIsNone(vm._dispatch_blocker_reason([*args, *base]))
            for options, reason in (([], "review_base_required"),
                                    ([*base, "--stage", "pr"], "verification_policy_required"),
                                    ([*base, "--preview-policy"], "verification_policy_required")):
                with self.subTest(options=options):
                    self.assertEqual(vm._dispatch_blocker_reason([*args, *options]), reason)
                    self.assertEqual(self._dispatch([*args, *options], root / "local.sqlite3"), "local")
                    with patch.object(vm, "ensure_vm_running", side_effect=AssertionError("unexpected VM startup")):
                        with self.assertRaisesRegex(ValueError, reason):
                            vm.run_remote_omb(self.cfg, [*args, *options])
            for option in (["--stage", "slice"], ["--preview-policy"]):
                self.assertEqual(vm._dispatch_blocker_reason(["start", "--repo", str(repo), *option]),
                                 "verification_policy_required")

    def test_vm_preflight_stage_and_base_match_local_runner_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, git = self._make_git_repo(root)
            policy = {
                "verification_policy": {
                    "version": 1, "merge_review_profile": "p",
                    "stages": {
                        "slice": {"test_commands": ["true"]},
                        "pr": {"test_commands": ["true"]},
                        "merge": {"test_commands": ["true"]},
                    },
                },
            }
            (repo / ".omb-runner.json").write_text(json.dumps(policy), encoding="utf-8")
            git("add", ".omb-runner.json")
            git("commit", "-qm", "policy")
            plan = root / "plan.json"
            plan.write_text(json.dumps({
                "project_id": "p", "project_root": str(repo), "goal": "g",
                "tasks": [{"task_id": "T1", "goal": "g", "acceptance": ["a"],
                           "required_tools": ["shell"], "write_paths": ["a.txt"],
                           "verification": ["true"]}],
            }), encoding="utf-8")
            base_sha = git("rev-parse", "HEAD").decode().strip()
            invalid = {
                ("merge_stage_requires_review",): [
                    "start", "--repo", str(repo), "--plan", str(plan),
                    "--task-id", "T1", "--stage", "merge",
                ],
                ("review_base_required",): [
                    "review", "--repo", str(repo),
                ],
                ("merge_requires_candidate_sha",): [
                    "review", "--repo", str(repo), "--stage", "merge",
                ],
                ("review_base_required", "start"): [
                    "start", "--repo", str(repo), "--plan", str(plan),
                    "--task-id", "T1", "--stage", "pr",
                ],
                ("candidate_sha_requires_merge_stage",): [
                    "review", "--repo", str(repo), "--stage", "pr",
                    "--base", base_sha, "--candidate-sha", base_sha,
                ],
            }
            for keys, argv in invalid.items():
                with self.subTest(argv=argv):
                    expected = keys[0]
                    reason = vm._dispatch_blocker_reason(argv)
                    self.assertIsNotNone(reason)
                    self.assertIn(expected, reason)
                    target, _ = decide_dispatch(
                        argv, remote_cfg=self.cfg,
                        local_db=root / "local.sqlite3",
                        mirror_db=root / "mirror.sqlite3", env={},
                        repo_has_remote_fn=lambda _: True,
                    )
                    self.assertEqual(target, "local")
                    with patch.object(
                        vm, "ensure_vm_running",
                        side_effect=AssertionError("VM must not start"),
                    ) as start:
                        with self.assertRaisesRegex(ValueError, expected):
                            vm.run_remote_omb(self.cfg, argv)
                    start.assert_not_called()

            (repo / "candidate.txt").write_text("candidate\n", encoding="utf-8")
            git("add", "candidate.txt")
            git("commit", "-qm", "candidate")
            head = git("rev-parse", "HEAD").decode().strip()
            valid_policy = dict(policy, branch_base_ref="main")
            (repo / ".omb-runner.json").write_text(
                json.dumps(valid_policy), encoding="utf-8",
            )
            git("commit", "-qam", "branch base profile")
            # The candidate commit must match HEAD for main merge policy checks.
            (repo / ".omb-runner.json").write_text(json.dumps(policy), encoding="utf-8")
            git("commit", "-qam", "candidate policy")
            head = git("rev-parse", "HEAD").decode().strip()
            base_sha = git("rev-parse", "HEAD~1").decode().strip()
            # Valid merge review and start PR with explicit base remain accepted.
            merge_argv = [
                "review", "--repo", str(repo), "--stage", "merge",
                "--base", base_sha, "--candidate-sha", head,
            ]
            self.assertIsNone(vm._dispatch_blocker_reason(merge_argv))
            (repo / ".omb-runner.json").write_text(
                json.dumps(valid_policy), encoding="utf-8",
            )
            git("commit", "-qam", "restore branch base")
            valid_review = ["review", "--repo", str(repo)]
            valid_start = [
                "start", "--repo", str(repo), "--plan", str(plan),
                "--task-id", "T1", "--stage", "pr",
            ]
            self.assertIsNone(vm._dispatch_blocker_reason(valid_review))
            self.assertIsNone(vm._dispatch_blocker_reason(valid_start))
            for argv in (valid_review, valid_start):
                target, _ = decide_dispatch(
                    argv, remote_cfg=self.cfg,
                    local_db=root / "local.sqlite3",
                    mirror_db=root / "mirror.sqlite3", env={},
                    repo_has_remote_fn=lambda _: True,
                )
                self.assertEqual(target, "vm")

    def test_admission_guard_rejects_fifo_lock_without_blocking(self):
        from dataclasses import replace
        self.assertTrue(hasattr(os, "mkfifo"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = replace(self.cfg, remote_machinery_root=str(root / "mach"))
            locks = Path(cfg.remote_state_dir) / "locks"
            locks.mkdir(parents=True)
            os.mkfifo(locks / "admission.lock")
            cmd = vm._remote_admission_command(cfg, "printf ran", touch_activity=False)
            res = subprocess.run(["/bin/sh", "-ec", cmd], capture_output=True, text=True, timeout=10)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("non-regular lock", res.stderr)
            self.assertNotIn("ran", res.stdout)

    def test_unused_cli_flags_removed_from_tokenizer(self):
        self.assertNotIn("--name", vm._VALUE_TAKING_FLAGS)
        self.assertNotIn("--quiet", vm._BOOLEAN_FLAGS)


if __name__ == "__main__":
    unittest.main()
