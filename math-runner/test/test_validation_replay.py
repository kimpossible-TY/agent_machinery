"""Regression tests for the validation replay/verify scripts.

These exercise the real script entry points (and, for verify.py, the
real ``_resolve_cases``/``verify`` functions) against temporary
archives, including tampered ones: path traversal in manifest fields,
symlinks escaping the archive/study roots, abbreviated ``--live``
flags, missing or disagreeing archived runs, unwritable --output
parents, and the MATH_REVIEW_CASES fail-open/fail-closed contract.
"""
import errno
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
VALIDATION = ROOT / "math-runner" / "validation"
EDITORIAL = VALIDATION / "2026-12-12-editorial-feedback"
TOOL_INTRO = VALIDATION / "2026-12-12-tool-introduction"
MATH_REVIEW = VALIDATION / "2026-12-13-math-review"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_editorial_archive(data, *, file_name="a.typ", runs=None, gz_name=None):
    data.mkdir(parents=True, exist_ok=True)
    source = "pré OLD ünïcode\n"
    (data / "inputs.json").write_text(json.dumps({
        "difference": {"file": file_name, "old": "OLD",
                       "variants": {"latest": "NEW"}, "subsection": "4.1"},
    }), encoding="utf-8")
    candidate = source.replace("OLD", "NEW")
    (data / (gz_name or (file_name + ".gz"))).write_bytes(gzip.compress(source.encode("utf-8")))
    if runs is None:
        runs = [{"case": "difference", "variant": "latest",
                 "input_sha256": sha(candidate), "range": [1, 1]}]
    (data / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
    return candidate


def corrupt_deflate_gz_bytes():
    # Valid gzip header, then a DEFLATE block header with reserved BTYPE=3
    # (0xff bytes), then CRC/size: gzip.decompress raises zlib.error.
    return (b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03"
            + b"\xff\xff\xff\xff" + b"\x00\x00\x00\x00\x01\x00\x00\x00")


def run_editorial(*extra, data, env_extra=None):
    env = dict(os.environ, PYTHONUTF8="0", LC_ALL="C", LANG="C")
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, str(EDITORIAL / "replay.py"), "difference", "latest",
         "--data", str(data), "--repo-root", str(data), *extra],
        capture_output=True, text=True, env=env)


FAKE_LINTER_SCRIPT = '''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
source_path = next((a for a in argv if a.endswith(".typ")), None)
source = ""
if source_path and os.path.isfile(source_path):
    with open(source_path, encoding="utf-8") as handle:
        source = handle.read()
log = os.environ.get("FAKE_LINTER_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": argv, "source": source}, ensure_ascii=False) + "\\n")
mode = os.environ.get("FAKE_LINTER_MODE", "reader")
if mode == "review":
    print(json.dumps({"call_count": 0, "simulation": True, "status": "preview"}))
else:
    print(json.dumps({
        "reader_tool_advisory": {
            "paragraphs": [{"paragraph": "fake advisory \\u03b1"}],
            "error": None, "cache_stats": {"hits": 0},
        },
        "scoped_passed": True,
    }))
'''


def write_fake_linter(path):
    """Write a real executable stand-in linter (not a subprocess mock).

    The replay/verify scripts invoke the linter as an external program, so
    exercising them against an actual executable file -- resolved through
    MATH_RUNNER_MATH_LINTER_BIN and exec'd by the OS -- proves the live
    invocation plumbing (argv, candidate file, output contract) without
    calling a paid model. The stand-in honours only the JSON surface the
    scripts consume; live model behaviour remains an operator-run action.
    """
    path.write_text(FAKE_LINTER_SCRIPT, encoding="utf-8")
    path.chmod(0o755)
    return path


class ReplayArchiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "data"
        self.root.mkdir(parents=True)
        self.archive = load_module(
            "replay_archive_under_test", VALIDATION / "_replay_archive.py")

    def test_corrupt_deflate_raises_archive_error_not_zlib_error(self):
        (self.root / "a.typ.gz").write_bytes(corrupt_deflate_gz_bytes())
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.load_gz_text(self.root, "a.typ")

    def test_overlong_paths_raise_archive_error_not_oserror(self):
        overlong = "x" * 300
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.resolved_root(Path(self.tmp.name) / overlong)
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.read_bytes(self.root, overlong + ".typ")
        book = self.root / "Book"
        book.mkdir()
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.read_study_source(self.root, "Book", overlong + ".typ")
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.read_study_source(self.root, overlong, "ch.typ")

    def test_unreadable_paths_raise_archive_error_not_permission_error(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("permission bits do not restrict root")
        locked = Path(self.tmp.name) / "locked"
        locked.mkdir()
        (locked / "a.typ").write_text("OLD\n", encoding="utf-8")
        locked.chmod(0o000)
        try:
            with self.assertRaises(self.archive.ArchiveError):
                self.archive.read_bytes(locked, "a.typ")
            with self.assertRaises(self.archive.ArchiveError):
                self.archive.resolved_root(locked / "sub")
        finally:
            locked.chmod(0o755)

    def test_variant_candidate_rejects_bad_inputs_with_archive_error(self):
        item = {"old": "", "variants": {"latest": "NEW"}}
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.variant_candidate("", item, "latest")
        item = {"old": "OLD", "variants": {"latest": 123}}
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.variant_candidate("OLD\n", item, "latest")
        item = {"old": "OLD", "variants": ["NEW"]}
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.variant_candidate("OLD\n", item, "latest")

    def test_validate_line_range_rejects_bad_bounds_and_types(self):
        self.assertEqual(self.archive.validate_line_range([1, 1]), (1, 1))
        self.assertEqual(self.archive.validate_line_range([2, 5]), (2, 5))
        for bad in ([0, 1], [2, 1], [True, 1], [1, True], ["1", 1], [1.0, 1],
                    [1], [1, 1, 1], "1:1", None, 1, []):
            with self.subTest(bad=bad):
                with self.assertRaises(self.archive.ArchiveError):
                    self.archive.validate_line_range(bad)
        for bad in (0, -1, True, "1", 1.0, None):
            with self.subTest(bad_line=bad):
                with self.assertRaises(self.archive.ArchiveError):
                    self.archive.validate_line_number(bad)

    def test_resolved_root_has_no_forwarding_wrapper(self):
        text = (VALIDATION / "_replay_archive.py").read_text(encoding="utf-8")
        self.assertNotIn("_resolved_root", text)
        self.assertEqual(text.count("def resolved_root("), 1)

    def test_linter_bin_falls_back_like_config(self):
        with mock.patch.dict(os.environ, {"MATH_RUNNER_MATH_LINTER_BIN": "  "}):
            with mock.patch.object(self.archive.shutil, "which", return_value=None), \
                    mock.patch.dict(os.environ, {"HOME": str(self.tmp.name)}):
                self.assertEqual(
                    self.archive.linter_bin(),
                    str(Path(self.tmp.name) / ".local" / "bin" / "math-agent-linter"))
            with mock.patch.object(self.archive.shutil, "which",
                                   return_value="/usr/bin/math-agent-linter"):
                self.assertEqual(self.archive.linter_bin(), "/usr/bin/math-agent-linter")
        with mock.patch.dict(os.environ,
                             {"MATH_RUNNER_MATH_LINTER_BIN": "/fake/linter with spaces"}):
            self.assertEqual(self.archive.linter_bin(), "/fake/linter with spaces")

    def test_read_study_source_rejects_bare_dot_typ_in_subdirectory(self):
        subdir = self.root / "Book" / "subdir"
        subdir.mkdir(parents=True)
        (subdir / ".typ").write_text("secret\n", encoding="utf-8")
        with self.assertRaises(self.archive.ArchiveError):
            self.archive.read_study_source(self.root, "Book", "subdir/.typ")


class EditorialReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"

    def test_offline_replay_with_unicode_source(self):
        write_editorial_archive(self.data)
        result = run_editorial(data=self.data)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_abbreviated_live_flag_is_rejected(self):
        write_editorial_archive(self.data)
        for flag in ("--l", "--li", "--liv"):
            result = run_editorial(flag, data=self.data)
            self.assertEqual(result.returncode, 2, flag)
            self.assertIn("unrecognized arguments", result.stderr)

    def test_missing_run_is_a_cli_error_not_stop_iteration(self):
        write_editorial_archive(self.data, runs=[])
        result = run_editorial(data=self.data)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("StopIteration", result.stderr)

    def test_second_disagreeing_run_is_rejected(self):
        candidate = write_editorial_archive(self.data)
        runs = json.loads((self.data / "runs.json").read_text(encoding="utf-8"))
        runs.append({"case": "difference", "variant": "latest",
                     "input_sha256": sha(candidate), "range": [1, 1]})
        runs.append({"case": "difference", "variant": "latest",
                     "input_sha256": "0" * 64, "range": [1, 1]})
        (self.data / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
        result = run_editorial(data=self.data)
        self.assertEqual(result.returncode, 2)
        self.assertIn("hash mismatch", result.stderr)

    def test_disagreeing_line_ranges_are_rejected(self):
        candidate = write_editorial_archive(self.data)
        runs = [{"case": "difference", "variant": "latest",
                 "input_sha256": sha(candidate), "range": [1, 1]},
                {"case": "difference", "variant": "latest",
                 "input_sha256": sha(candidate), "range": [2, 2]}]
        (self.data / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
        result = run_editorial(data=self.data)
        self.assertEqual(result.returncode, 2)

    def test_invalid_line_ranges_are_rejected_offline_and_live(self):
        candidate = write_editorial_archive(self.data)
        for bad in ([0, 1], [2, 1], [True, 1], ["1", 1], [1], "1:1", None):
            with self.subTest(bad=bad):
                runs = [{"case": "difference", "variant": "latest",
                         "input_sha256": sha(candidate), "range": bad}]
                (self.data / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
                result = run_editorial(data=self.data)
                self.assertEqual(result.returncode, 2, (bad, result.stdout, result.stderr))
                self.assertNotIn("Traceback", result.stderr)
        # Live mode must reject before invoking the linter, not downstream.
        fake = write_fake_linter(Path(self.tmp.name) / "fake-linter")
        log = Path(self.tmp.name) / "linter-log.jsonl"
        runs = [{"case": "difference", "variant": "latest",
                 "input_sha256": sha(candidate), "range": [0, 1]}]
        (self.data / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
        result = run_editorial("--live", data=self.data, env_extra={
            "MATH_RUNNER_MATH_LINTER_BIN": str(fake), "FAKE_LINTER_LOG": str(log)})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(log.exists())

    def test_corrupt_deflate_is_cli_error_not_traceback(self):
        write_editorial_archive(self.data)
        (self.data / "a.typ.gz").write_bytes(corrupt_deflate_gz_bytes())
        result = run_editorial(data=self.data)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("zlib.error", result.stderr)

    def test_missing_or_bad_subsection_is_rejected_offline_and_live(self):
        for label, mutate in (
                ("missing", lambda case: case.pop("subsection")),
                ("non-string", lambda case: case.update(subsection=41)),
                ("empty", lambda case: case.update(subsection="")),
                ("whitespace", lambda case: case.update(subsection="  "))):
            with self.subTest(label=label):
                write_editorial_archive(self.data)
                inputs_path = self.data / "inputs.json"
                inputs = json.loads(inputs_path.read_text(encoding="utf-8"))
                mutate(inputs["difference"])
                inputs_path.write_text(json.dumps(inputs), encoding="utf-8")
                result = run_editorial(data=self.data)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)
                fake = write_fake_linter(Path(self.tmp.name) / f"fake-{label}")
                log = Path(self.tmp.name) / f"log-{label}.jsonl"
                result = run_editorial(
                    "--live", data=self.data, env_extra={
                        "MATH_RUNNER_MATH_LINTER_BIN": str(fake),
                        "FAKE_LINTER_LOG": str(log)})
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(log.exists())

    def test_live_overlong_repo_root_is_cli_error_before_linter_runs(self):
        write_editorial_archive(self.data)
        fake = write_fake_linter(Path(self.tmp.name) / "fake-linter")
        log = Path(self.tmp.name) / "linter-log.jsonl"
        env = dict(os.environ, PYTHONUTF8="0", LC_ALL="C", LANG="C",
                   MATH_RUNNER_MATH_LINTER_BIN=str(fake),
                   FAKE_LINTER_LOG=str(log))
        result = subprocess.run(
            [sys.executable, str(EDITORIAL / "replay.py"), "difference", "latest",
             "--data", str(self.data), "--live",
             "--repo-root", str(Path(self.tmp.name) / ("x" * 300))],
            capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(log.exists())

    def test_traversal_file_name_is_rejected(self):
        outside = Path(self.tmp.name) / "secret.typ.gz"
        outside.write_bytes(gzip.compress(b"OLD"))
        write_editorial_archive(self.data, file_name="../secret.typ",
                                gz_name="../secret.typ.gz")
        result = run_editorial(data=self.data)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)

    def test_symlinked_gzip_escaping_archive_is_rejected(self):
        outside = Path(self.tmp.name) / "outside.gz"
        outside.write_bytes(gzip.compress("x OLD y\n".encode("utf-8")))
        write_editorial_archive(self.data)
        (self.data / "a.typ.gz").unlink()
        os.symlink(outside, self.data / "a.typ.gz")
        result = run_editorial(data=self.data)
        self.assertEqual(result.returncode, 2)
        self.assertIn("ymlink", result.stderr)

    def test_non_typ_file_is_rejected(self):
        write_editorial_archive(self.data, file_name="a.txt")
        result = run_editorial(data=self.data)
        self.assertEqual(result.returncode, 2)

    def test_missing_archive_member_is_a_cli_error_not_traceback(self):
        for member in ("inputs.json", "runs.json", "a.typ.gz"):
            with self.subTest(member=member):
                write_editorial_archive(self.data)
                (self.data / member).unlink()
                result = run_editorial(data=self.data)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)

    def test_live_invocation_has_timeout_and_honours_linter_bin(self):
        write_editorial_archive(self.data)
        module = load_module("editorial_replay_under_test", EDITORIAL / "replay.py")
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0)

        argv = ["replay.py", "difference", "latest", "--data", str(self.data),
                "--repo-root", str(self.data), "--live"]
        env = {"MATH_RUNNER_MATH_LINTER_BIN": "/fake/linter with spaces"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(module.subprocess, "run", fake_run), \
                mock.patch.object(sys, "argv", argv):
            self.assertEqual(module.main(), 0)
        self.assertEqual(calls[0][0][0], "/fake/linter with spaces")
        self.assertEqual(calls[0][1].get("timeout"), 240)

    def test_live_subprocess_with_real_executable_linter(self):
        write_editorial_archive(self.data)
        fake = write_fake_linter(Path(self.tmp.name) / "fake-linter")
        log = Path(self.tmp.name) / "linter-log.jsonl"
        result = run_editorial("--live", data=self.data, env_extra={
            "MATH_RUNNER_MATH_LINTER_BIN": str(fake),
            "FAKE_LINTER_LOG": str(log), "FAKE_LINTER_MODE": "reader",
            "PYTHONUTF8": "0", "LC_ALL": "C", "LANG": "C"})
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["argv"][0], "reader-check")
        self.assertIn("--all-proof-paragraphs", entries[0]["argv"])
        self.assertIn("--no-cache", entries[0]["argv"])
        self.assertIn("NEW", entries[0]["source"])
        self.assertNotIn("OLD", entries[0]["source"])


def write_tool_archive(root):
    data = root / "data"
    history = data / "2026-12-12-editorial-feedback"
    history.mkdir(parents=True, exist_ok=True)
    inputs = {}
    for key in ("difference", "kernel"):
        src = f"{key} OLD text\n"
        inputs[key] = {"file": f"{key}.typ", "old": "OLD",
                       "variants": {"old": "OLD", "latest": "NEW", "edited": "NEW2"},
                       "first_line": 1}
        (history / f"{key}.typ.gz").write_bytes(gzip.compress(src.encode("utf-8")))
    (history / "inputs.json").write_text(json.dumps(inputs), encoding="utf-8")
    study = root / "study"
    book = study / "Book"
    book.mkdir(parents=True, exist_ok=True)
    (book / "ch.typ").write_text("líne ünïcode\n", encoding="utf-8")
    held_out = [{"book": "Book", "file": "ch.typ", "topic": "T1",
                 "range": [1, 1], "source_sha256": sha("líne ünïcode\n"),
                 "variants": [{"name": "v1", "expect_warning": True, "text": "replaced"}]}]
    intro = data / "2026-12-12-tool-introduction"
    intro.mkdir(parents=True, exist_ok=True)
    (intro / "held-out.json").write_text(json.dumps(held_out), encoding="utf-8")
    results = []
    for topic in ("difference", "kernel"):
        for variant, expected, text in (
                ("old", True, f"{topic} OLD text\n"),
                ("latest" if topic == "difference" else "edited", False,
                 f"{topic} {'NEW' if topic == 'difference' else 'NEW2'} text\n")):
            for repeat in (1, 2):
                results.append({
                    "topic": topic, "variant": variant, "repeat": repeat,
                    "input_sha256": sha(text), "target_line": 1,
                    "expect_warning": expected,
                })
    for repeat in (1, 2):
        results.append({
            "topic": "T1", "variant": "v1", "input_sha256": sha("replaced\n"),
            "target_line": 1, "expect_warning": True, "repeat": repeat,
        })
    (intro / "results.json").write_text(json.dumps(results), encoding="utf-8")
    return study, data


class ToolIntroductionReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.study, self.data = write_tool_archive(self.root)
        self.module = load_module("tool_replay_under_test", TOOL_INTRO / "replay.py")

    def mutate_held_out(self, **changes):
        path = self.data / "2026-12-12-tool-introduction" / "held-out.json"
        held_out = json.loads(path.read_text(encoding="utf-8"))
        held_out[0].update(changes)
        path.write_text(json.dumps(held_out), encoding="utf-8")

    def test_valid_archive_reads_unicode_sources(self):
        cases = list(self.module.read_cases(self.study, self.data))
        self.assertTrue(any("líne" not in c[4] and "replaced" in c[4] for c in cases))
        self.assertTrue(any("NEW" in c[4] for c in cases))

    def test_traversal_book_and_file_are_rejected(self):
        for changes in ({"book": "../outside"}, {"book": "/etc"},
                        {"file": "../secret.typ"}, {"file": "/etc/passwd.typ"},
                        {"file": "ch.txt"}):
            with self.subTest(changes=changes):
                self.mutate_held_out(**changes)
                with self.assertRaises(ValueError):
                    list(self.module.read_cases(self.study, self.data))
                # Restore for the next subTest.
                self.study, self.data = write_tool_archive(self.root)

    def test_symlink_escaping_study_is_rejected(self):
        outside = self.root / "outside.typ"
        outside.write_text("secret\n", encoding="utf-8")
        (self.study / "Book" / "ch.typ").unlink()
        os.symlink(outside, self.study / "Book" / "ch.typ")
        held = self.data / "2026-12-12-tool-introduction" / "held-out.json"
        task = json.loads(held.read_text(encoding="utf-8"))
        task[0]["source_sha256"] = sha("secret\n")
        held.write_text(json.dumps(task), encoding="utf-8")
        with self.assertRaises(ValueError):
            list(self.module.read_cases(self.study, self.data))

    def test_symlinked_book_directory_is_rejected(self):
        outside_book = self.root / "outside-book"
        outside_book.mkdir()
        (outside_book / "ch.typ").write_text("líne ünïcode\n", encoding="utf-8")
        (self.study / "Book").rename(self.root / "real-book")
        os.symlink(outside_book, self.study / "Book")
        with self.assertRaises(ValueError):
            list(self.module.read_cases(self.study, self.data))

    def test_symlinked_pde_book_directory_is_rejected(self):
        outside = self.root / "outside-pde"
        outside.mkdir()
        os.symlink(outside, self.study / "Partial_Differential_Equations")
        with self.assertRaises(self.module.archive.ArchiveError):
            list(self.module.read_cases(self.study, self.data))

    def test_invalid_held_out_range_offset_and_first_line_are_rejected(self):
        for changes in ({"range": [0, 1]}, {"range": [2, 1]}, {"range": [True, 1]},
                        {"range": "1:1"}, {"range": [1]}):
            with self.subTest(changes=changes):
                self.mutate_held_out(**changes)
                with self.assertRaises(ValueError):
                    list(self.module.read_cases(self.study, self.data))
                self.study, self.data = write_tool_archive(self.root)
        held_path = self.data / "2026-12-12-tool-introduction" / "held-out.json"
        held = json.loads(held_path.read_text(encoding="utf-8"))
        held[0]["variants"][0]["target_offset"] = True
        held_path.write_text(json.dumps(held), encoding="utf-8")
        with self.assertRaises(ValueError):
            list(self.module.read_cases(self.study, self.data))
        self.study, self.data = write_tool_archive(self.root)
        held_path = self.data / "2026-12-12-tool-introduction" / "held-out.json"
        held = json.loads(held_path.read_text(encoding="utf-8"))
        held[0]["variants"][0]["target_offset"] = -5
        held_path.write_text(json.dumps(held), encoding="utf-8")
        with self.assertRaises(ValueError):
            list(self.module.read_cases(self.study, self.data))
        self.study, self.data = write_tool_archive(self.root)
        inputs_path = self.data / "2026-12-12-editorial-feedback" / "inputs.json"
        inputs = json.loads(inputs_path.read_text(encoding="utf-8"))
        inputs["difference"]["first_line"] = 0
        inputs_path.write_text(json.dumps(inputs), encoding="utf-8")
        with self.assertRaises(ValueError):
            list(self.module.read_cases(self.study, self.data))

    def test_variant_substitution_uses_shared_archive_policy(self):
        inputs_path = self.data / "2026-12-12-editorial-feedback" / "inputs.json"
        inputs = json.loads(inputs_path.read_text(encoding="utf-8"))
        inputs["difference"]["old"] = 123
        inputs_path.write_text(json.dumps(inputs), encoding="utf-8")
        with self.assertRaises(self.module.archive.ArchiveError):
            list(self.module.read_cases(self.study, self.data))

    def test_missing_archive_or_study_source_is_a_cli_error_not_traceback(self):
        missing_held_out_source = self.study / "Book" / "ch.typ"
        missing_held_out_source.unlink()
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data)],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)
        self.study, self.data = write_tool_archive(self.root / "fresh")
        results_path = self.data / "2026-12-12-tool-introduction" / "results.json"
        results_path.unlink()
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data)],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)

    def test_archive_requires_exactly_two_distinct_integer_repeats_per_case(self):
        path = self.data / "2026-12-12-tool-introduction" / "results.json"
        records = json.loads(path.read_text(encoding="utf-8"))
        args = ["--study", str(self.study), "--data", str(self.data)]
        for invalid in (1, 3, None, "2", 2.0, True, "missing", "extra"):
            with self.subTest(repeat=invalid):
                results = [r.copy() for r in records]
                if invalid == "missing":
                    del results[1]["repeat"]
                elif invalid == "extra":
                    results.append(dict(results[1], topic="unmatched"))
                elif invalid is True:
                    results[0]["repeat"] = True
                else:
                    results[1]["repeat"] = invalid
                path.write_text(json.dumps(results), encoding="utf-8")
                with mock.patch.object(sys, "stderr"), mock.patch.object(sys, "stdout"), \
                        self.assertRaises(SystemExit) as stop:
                    self.module.main(args)
                self.assertEqual(stop.exception.code, 2)
        path.write_text(json.dumps(records[::-1]), encoding="utf-8")
        with mock.patch.object(sys, "stdout"):
            self.assertEqual(self.module.main(args), 0)

    def test_offline_cli_verifies_results_json(self):
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data)],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"matched_cases": 5, "api_calls": 0})
        results_path = self.data / "2026-12-12-tool-introduction" / "results.json"
        results = json.loads(results_path.read_text(encoding="utf-8"))
        results[0]["input_sha256"] = "0" * 64
        results_path.write_text(json.dumps(results), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data)],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("differ from archived inputs", result.stderr)

    def test_run_uses_utf8_linter_bin_and_timeout(self):
        case = next(c for c in self.module.read_cases(self.study, self.data)
                    if c[0] == "T1")
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            report = {
                "reader_tool_advisory": {
                    "paragraphs": [{"paragraph": "α ünïcode"}],
                    "error": None, "cache_stats": {"hits": 0},
                },
                "scoped_passed": True,
            }
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(report, ensure_ascii=False))

        with mock.patch.dict(os.environ, {"MATH_RUNNER_MATH_LINTER_BIN": "/fake/linter with spaces",
                                          "PYTHONUTF8": "0", "LC_ALL": "C"}), \
                mock.patch.object(self.module.subprocess, "run", fake_run):
            result = self.module.run((1, case))
        self.assertEqual(calls[0][0][0], "/fake/linter with spaces")
        self.assertEqual(calls[0][1].get("timeout"), 240)
        self.assertEqual(calls[0][1].get("encoding"), "utf-8")
        self.assertEqual(result["advisory"]["paragraph"], "α ünïcode")

    def test_live_output_preflight_rejects_unsafe_paths_before_running(self):
        cases = {}
        link_target = self.root / "target.json"
        link_target.write_text("keep", encoding="utf-8")
        cases["symlink"] = self.root / "link.json"
        os.symlink(link_target, cases["symlink"])
        cases["dangling-symlink"] = self.root / "dangling.json"
        os.symlink(self.root / "missing.json", cases["dangling-symlink"])
        cases["directory"] = self.root / "out-dir"
        cases["directory"].mkdir()
        cases["fifo"] = self.root / "out.fifo"
        os.mkfifo(cases["fifo"])
        read_only = self.root / "readonly.json"
        read_only.write_text("old", encoding="utf-8")
        read_only.chmod(0o444)
        self.addCleanup(read_only.chmod, 0o644)
        cases["read-only-file"] = read_only
        for label, output in cases.items():
            with self.subTest(label=label):
                result = subprocess.run(
                    [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
                     "--data", str(self.data), "--live", "--output", str(output)],
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertIn("--output", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(link_target.read_text(encoding="utf-8"), "keep")
        read_only_dir = self.root / "readonly-dir"
        read_only_dir.mkdir()
        read_only_dir.chmod(0o555)
        self.addCleanup(read_only_dir.chmod, 0o755)
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data), "--live",
             "--output", str(read_only_dir / "o.json")],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--output parent", result.stderr)

    def test_report_survives_partial_write_and_failed_replacement(self):
        output = self.root / "existing.json"
        output.write_bytes(b'{"previous":true}\n')
        archive = self.module.archive
        before = set(self.root.iterdir())
        fdopen = os.fdopen

        def out_of_space(fd, mode):
            stream = fdopen(fd, mode)
            write = stream.write

            def interrupted(data):
                write(data[:4])
                raise OSError(errno.ENOSPC, "disk full")

            stream.write = interrupted
            return stream

        for failure in (mock.patch.object(archive.os, "fdopen", out_of_space),
                        mock.patch.object(archive.os, "replace", side_effect=OSError("busy"))):
            with self.subTest(failure=failure), failure:
                with self.assertRaises(archive.ArchiveError):
                    archive.write_output_text(output, '{"내용":2}\n')
                self.assertEqual(output.read_bytes(), b'{"previous":true}\n')
                self.assertEqual(set(self.root.iterdir()), before)
        archive.write_output_text(output, '{"내용":2}\n')
        self.assertEqual(output.read_text(encoding="utf-8"), '{"내용":2}\n')
        self.assertEqual(set(self.root.iterdir()), before)

    def test_output_write_never_follows_symlink(self):
        target = self.root / "target.txt"
        target.write_text("keep", encoding="utf-8")
        link = self.root / "link.txt"
        os.symlink(target, link)
        with self.assertRaises(self.module.archive.ArchiveError):
            self.module.archive.write_output_text(link, "replacement")
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_abbreviated_live_flag_is_rejected(self):
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data), "--liv", "--output", str(self.root / "o.json")],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)

    def test_live_subprocess_with_real_executable_linter_writes_output(self):
        fake = write_fake_linter(self.root / "fake-linter")
        log = self.root / "linter-log.jsonl"
        output = self.root / "live-output.json"
        env = dict(os.environ, MATH_RUNNER_MATH_LINTER_BIN=str(fake),
                   FAKE_LINTER_LOG=str(log), FAKE_LINTER_MODE="reader")
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data), "--live", "--output", str(output)],
            capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        records = json.loads(output.read_text(encoding="utf-8"))
        # 5 cases x 2 repeats, through the real ThreadPool/run/write path.
        self.assertEqual(len(records), 10)
        self.assertTrue(all(r["advisory"]["paragraph"] == "fake advisory α" for r in records))
        self.assertTrue(all(r["core_passed"] for r in records))
        entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 10)
        self.assertTrue(all(e["argv"][0] == "reader-check" for e in entries))

    def test_live_with_missing_output_parent_fails_before_any_run(self):
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data), "--live",
             "--output", str(self.root / "no-such-dir" / "o.json")],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--output parent", result.stderr)


class MathReviewVerifyCasesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.module = load_module("math_review_verify", MATH_REVIEW / "verify.py")

    def test_unset_env_uses_default_without_resolving(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            path, explicit = self.module._resolve_cases()
        self.assertFalse(explicit)
        self.assertEqual(path, Path(os.path.abspath(
            self.module.HERE.parent / "2026-12-12-editorial-feedback" / "cases.json")))

    def test_empty_and_whitespace_env_count_as_unset(self):
        for value in ("", "   ", "\t\n"):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": value}):
                    path, explicit = self.module._resolve_cases()
                self.assertFalse(explicit)
                self.assertTrue(str(path).endswith(
                    os.path.join("2026-12-12-editorial-feedback", "cases.json")))

    def test_relative_explicit_path_anchored_at_cwd_not_samples(self):
        with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": "rel/cases.json"}):
            cwd = os.getcwd()
            try:
                os.chdir(self.root)
                path, explicit = self.module._resolve_cases()
            finally:
                os.chdir(cwd)
        self.assertTrue(explicit)
        self.assertEqual(path, self.root.resolve() / "rel" / "cases.json")

    def test_explicit_symlink_is_not_dereferenced_and_fails_closed(self):
        real = self.root / "real.json"
        real.write_text("{}", encoding="utf-8")
        link = self.root / "link.json"
        os.symlink(real, link)
        with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": str(link)}):
            path, explicit = self.module._resolve_cases()
            self.assertTrue(explicit)
            self.assertEqual(path, Path(os.path.abspath(link)))
            self.assertNotEqual(path, real.resolve())
            self.assertFalse(self.module._is_usable_explicit_cases(path))
            with self.assertRaises(ValueError):
                self.module.verify()

    def test_explicit_missing_or_non_regular_path_fails_closed(self):
        missing = self.root / "missing.json"
        with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": str(missing)}):
            with self.assertRaises(ValueError):
                self.module.verify()
        with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": str(self.root)}):
            with self.assertRaises(ValueError):
                self.module.verify()

    def test_command_decodes_utf8_independent_of_locale(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(
                    {"call_count": 0, "simulation": True, "note": "한글 ünïcode"},
                    ensure_ascii=False))

        with mock.patch.object(self.module.subprocess, "run", fake_run):
            data = self.module.command("reader", "read", "reader.typ")
        self.assertEqual(calls[0][1].get("encoding"), "utf-8")
        self.assertEqual(data["note"], "한글 ünïcode")

    def test_explicit_cases_disappearing_during_verify_is_not_skipped(self):
        cases = self.root / "cases.json"
        cases.write_text("{}", encoding="utf-8")
        reports_dir = self.module.HERE / "reports"

        def fake_command(name, *args):
            if cases.exists():
                cases.unlink()
            if name == "calibration":
                raise ValueError("calibration must not be skipped")
            report = json.loads((reports_dir / (name + ".json")).read_bytes())
            if "--decision-file" in args:
                return {
                    "status": "evaluated", "decision_source": "fixture",
                    "changes": report.get("changes"),
                    "passages": report.get("passages"),
                }
            return {
                "status": "preview",
                **{key: report[key] for key in
                   ("request_sha256", "request_count", "question_count", "model")},
            }

        with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": str(cases)}), \
                mock.patch.object(self.module, "command", fake_command):
            with self.assertRaisesRegex(ValueError, "calibration must not be skipped"):
                self.module.verify()

    def test_math_runner_bin_is_directly_executable_and_dispatches(self):
        # verify.py execs math-runner/bin/math-runner directly, so its
        # interpreter line must resolve on this platform. A stand-in linter
        # executable proves the full dispatch chain (bin -> math-runner ->
        # linter review) without a paid call or an installed linter.
        fake = write_fake_linter(self.root / "fake-linter")
        samples = ROOT / "math-runner" / "examples" / "review"
        env = dict(os.environ, MATH_RUNNER_MATH_LINTER_BIN=str(fake),
                   FAKE_LINTER_MODE="review", GEMINI_API_KEY="", GOOGLE_API_KEY="",
                   PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [str(ROOT / "math-runner" / "bin" / "math-runner"), "review", "read",
             "reader.typ", "--lines", "5:5", "--json", "--no-cache"],
            cwd=str(samples), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["call_count"], 0)
        self.assertTrue(data["simulation"])
        # The same real subprocess path through verify.command().
        with mock.patch.dict(os.environ, {
                "MATH_RUNNER_MATH_LINTER_BIN": str(fake), "FAKE_LINTER_MODE": "review",
                "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}):
            data = self.module.command("reader", "read", "reader.typ", "--lines", "5:5")
        self.assertEqual(data["call_count"], 0)
        self.assertTrue(data["simulation"])

    def test_explicit_cases_overlong_and_unreadable_fail_closed(self):
        overlong = self.root / ("x" * 300 + ".json")
        self.assertFalse(self.module._is_usable_explicit_cases(overlong))
        with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": str(overlong)}):
            with self.assertRaises(ValueError):
                self.module.verify()
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("permission bits do not restrict root")
        locked = self.root / "locked"
        locked.mkdir()
        (locked / "cases.json").write_text("{}", encoding="utf-8")
        locked.chmod(0o000)
        try:
            inaccessible = locked / "cases.json"
            self.assertFalse(self.module._is_usable_explicit_cases(inaccessible))
            with mock.patch.dict(os.environ,
                                 {"MATH_REVIEW_CASES": str(inaccessible)}):
                with self.assertRaises(ValueError):
                    self.module.verify()
        finally:
            locked.chmod(0o755)

    def test_math_runner_bin_suppresses_bytecode_without_env(self):
        bin_path = ROOT / "math-runner" / "bin" / "math-runner"
        text = bin_path.read_text(encoding="utf-8")
        self.assertLess(text.index("sys.dont_write_bytecode = True"),
                        text.index("from math_runner.cli import main"))
        # Stage a writable copy under self.root: never delete or write
        # __pycache__ inside the real checkout (read-only mounts would make
        # the check vacuous/races, and parallel runs would interfere).
        staged = self.root / "staged-runner"
        staged_src = staged / "src" / "math_runner"
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copytree(ROOT / "math-runner" / "src" / "math_runner", staged_src,
                        ignore=ignore)
        staged_bin = staged / "bin" / "math-runner"
        staged_bin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bin_path, staged_bin)
        staged_bin.chmod(0o755)
        self.assertEqual(sorted(staged_src.rglob("__pycache__")), [])
        real_src = ROOT / "math-runner" / "src" / "math_runner"
        real_caches_before = sorted(p.relative_to(real_src)
                                    for p in real_src.rglob("__pycache__"))
        fake = write_fake_linter(self.root / "fake-linter")
        env = dict(os.environ, MATH_RUNNER_MATH_LINTER_BIN=str(fake),
                   FAKE_LINTER_MODE="review",
                   GEMINI_API_KEY="", GOOGLE_API_KEY="")
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        samples = ROOT / "math-runner" / "examples" / "review"
        result = subprocess.run(
            [str(staged_bin), "review", "read", "reader.typ",
             "--lines", "5:5", "--json", "--no-cache"],
            cwd=str(samples), env=env, capture_output=True, text=True,
            timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(staged_src.rglob("__pycache__")), [])
        # The real checkout was not mutated (no deletion, no new caches).
        real_caches_after = sorted(p.relative_to(real_src)
                                   for p in real_src.rglob("__pycache__"))
        self.assertEqual(real_caches_after, real_caches_before)

    def test_explicit_regular_file_is_usable(self):
        real = self.root / "cases.json"
        real.write_text("{}", encoding="utf-8")
        with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": str(real)}):
            path, explicit = self.module._resolve_cases()
            self.assertTrue(self.module._is_usable_explicit_cases(path))


if __name__ == "__main__":
    unittest.main()
