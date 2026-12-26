"""Regression tests for the validation replay/verify scripts.

These exercise the real script entry points (and, for verify.py, the
real ``_resolve_cases``/``verify`` functions) against temporary
archives, including tampered ones: path traversal in manifest fields,
symlinks escaping the archive/study roots, abbreviated ``--live``
flags, missing or disagreeing archived runs, unwritable --output
parents, and the MATH_REVIEW_CASES fail-open/fail-closed contract.
"""
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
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


def run_editorial(*extra, data):
    env = dict(os.environ, PYTHONUTF8="0", LC_ALL="C", LANG="C")
    return subprocess.run(
        [sys.executable, str(EDITORIAL / "replay.py"), "difference", "latest",
         "--data", str(data), "--repo-root", str(data), *extra],
        capture_output=True, text=True, env=env)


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

    def test_abbreviated_live_flag_is_rejected(self):
        result = subprocess.run(
            [sys.executable, str(TOOL_INTRO / "replay.py"), "--study", str(self.study),
             "--data", str(self.data), "--liv", "--output", str(self.root / "o.json")],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)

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
        self.assertEqual(path, self.root / "rel" / "cases.json")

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

    def test_explicit_regular_file_is_usable(self):
        real = self.root / "cases.json"
        real.write_text("{}", encoding="utf-8")
        with mock.patch.dict(os.environ, {"MATH_REVIEW_CASES": str(real)}):
            path, explicit = self.module._resolve_cases()
            self.assertTrue(self.module._is_usable_explicit_cases(path))


if __name__ == "__main__":
    unittest.main()
