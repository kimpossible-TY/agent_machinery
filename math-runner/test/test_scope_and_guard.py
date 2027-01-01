"""Unit tests for Typst scope resolution (`typst_scope.py`) and SHA-256 repo write-boundary (`workspace_guard.py`)."""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from math_runner.typst_scope import (
    extract_enclosing_context_snippet,
    extract_structure,
    parse_line_range,
    resolve_scope,
)
from math_runner.workspace_guard import (
    MAX_INLINE_BACKUP_BYTES,
    capture_workspace_snapshot,
    sha256_file,
    verify_and_rollback_if_violated,
)

from helpers import FIXTURES_DIR, cleanup_tree_with_unlink, make_case_dir


class ScopeAndWorkspaceGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_dir = make_case_dir("guard")

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def test_scope_resolution_and_local_tag_scope_headings(self) -> None:
        sample = self.case_dir / "sec.typ"
        sample.write_text(
            '#import "../Styles/styles.typ": *\n\n'
            "#local-tag-scope(s => [\n"
            "  == Main Section\n\n"
            "  === First Topic\n\n"
            '  #theorem(title: "Energy estimate")[\n'
            "    Statement line.\n"
            "  ]\n"
            "  #proof[\n"
            "    Opening proof line.\n\n"
            "    #paragraph_tab\n"
            "    Sub-proof target line.\n"
            "  ]\n\n"
            "  === Second Topic\n\n"
            "  Closing discussion.\n"
            "])\n",
            encoding="utf-8",
        )
        subs, blocks = extract_structure(sample.read_text(encoding="utf-8"))
        self.assertEqual([s.subsection_id for s in subs], ["S01", "S02"])
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0].block_type, "theorem")
        self.assertEqual(blocks[0].title, "Energy estimate")

        # Default --section resolves S01..S02 + document_stage=True
        sec_scope = resolve_scope(sample)
        self.assertEqual(sec_scope.mode, "section")
        self.assertEqual(sec_scope.subsection_ids, ["S01", "S02"])
        self.assertTrue(sec_scope.document_stage)

        # --lines auto-resolves enclosing subsection S01
        ln_scope = resolve_scope(sample, lines_arg="14:16")
        self.assertEqual(ln_scope.mode, "lines")
        self.assertEqual(ln_scope.subsection_ids, ["S01"])
        self.assertEqual(ln_scope.lines, (14, 16))
        self.assertFalse(ln_scope.document_stage)

        snip = extract_enclosing_context_snippet(sample.read_text(encoding="utf-8"), 14, 16)
        self.assertEqual(snip["subsection_id"], "S01")
        self.assertEqual(snip["enclosing_block_type"], "theorem")
        self.assertIn("L0015:", snip["window_excerpt"])

        with self.assertRaises(ValueError):
            parse_line_range("25:10")

    def test_write_boundary_allows_target_only_and_rolls_back_rogue_edits(self) -> None:
        repo = self.case_dir / "repo"
        repo.mkdir(parents=True)
        target = repo / "chapter 4" / "4.1.typ"
        target.parent.mkdir(parents=True)
        neighbor = repo / "chapter 3" / "3.6.typ"
        neighbor.parent.mkdir(parents=True)
        deleteme = repo / "Styles" / "styles.typ"
        deleteme.parent.mkdir(parents=True)

        orig_target = "=== Original target\nHello.\n"
        orig_neighbor = "=== Untouched neighbor\nKeep me exact.\n"
        orig_styles = "// Shared styles\n"
        target.write_text(orig_target, encoding="utf-8")
        neighbor.write_text(orig_neighbor, encoding="utf-8")
        deleteme.write_text(orig_styles, encoding="utf-8")

        # 1. Valid modification of target_file only
        snap_ok = capture_workspace_snapshot(repo, target)
        target.write_text("=== Updated target\nClean edit.\n", encoding="utf-8")
        res_ok = verify_and_rollback_if_violated(snap_ok)
        self.assertTrue(res_ok.ok)
        self.assertTrue(res_ok.target_changed)
        self.assertFalse(res_ok.rolled_back)

        # 2. Rogue edits outside target_file (modify neighbor + create rogue + delete styles + edit target)
        before_target_sha = sha256_file(target)
        before_neighbor_sha = sha256_file(neighbor)
        before_styles_sha = sha256_file(deleteme)
        snap_bad = capture_workspace_snapshot(repo, target)

        target.write_text("=== Poisoned target edit\n", encoding="utf-8")
        neighbor.write_text("=== Corrupted neighbor!\n", encoding="utf-8")
        rogue = repo / "rogue_dir" / "sneaky.typ"
        rogue.parent.mkdir(parents=True)
        rogue.write_text("rogue bytes", encoding="utf-8")
        deleteme.unlink()

        res_bad = verify_and_rollback_if_violated(snap_bad)
        self.assertFalse(res_bad.ok)
        self.assertTrue(res_bad.rolled_back)
        self.assertEqual(res_bad.created_outside_target, ["rogue_dir/sneaky.typ"])
        self.assertEqual(res_bad.modified_outside_target, ["chapter 3/3.6.typ"])
        self.assertEqual(res_bad.deleted_outside_target, ["Styles/styles.typ"])

        # Confirm complete byte-identical rollback of everything
        self.assertFalse(rogue.exists())
        self.assertFalse(rogue.parent.exists())
        self.assertEqual(sha256_file(target), before_target_sha)
        self.assertEqual(sha256_file(neighbor), before_neighbor_sha)
        self.assertEqual(sha256_file(deleteme), before_styles_sha)

    def test_rollback_restores_large_dirty_and_untracked_files(self):
        repo=self.case_dir/"large"
        repo.mkdir()
        def git(*args):
            subprocess.run(["git","-c","user.name=Example","-c","user.email=test@example.invalid",
                            "-c","commit.gpgsign=false","-c","core.hooksPath=/dev/null",*args],
                           cwd=repo,check=True,capture_output=True)
        git("init","-q")
        tracked=repo/"tracked"
        tracked.write_bytes(b"committed")
        git("add",tracked.name)
        git("commit","-qm","baseline")
        extra,deleted,target=repo/"extra",repo/"deleted",repo/"target.typ"
        target.write_bytes(b"original")
        expected={}
        for i,path in enumerate((tracked,extra,deleted)):
            path.write_bytes(bytes([i+1])*(MAX_INLINE_BACKUP_BYTES+17))
            path.chmod(0o640)
            expected[path]=sha256_file(path)
        snapshot=capture_workspace_snapshot(repo,target)
        tracked.write_bytes(b"other")
        extra.write_bytes(b"changed")
        deleted.unlink()
        target.write_bytes(b"partial")
        result=verify_and_rollback_if_violated(snapshot)
        self.assertFalse(result.ok)
        for path,fingerprint in expected.items():
            with self.subTest(path=path.name):
                self.assertTrue(path.exists())
                self.assertEqual(sha256_file(path),fingerprint)
                self.assertEqual(path.stat().st_mode & 0o777,0o640)
        self.assertTrue(result.rolled_back,result.rollback_errors)
        self.assertEqual(target.read_bytes(),b"original")

    def test_incomplete_scan_never_implies_deletion(self):
        target,neighbor=self.case_dir/"a.typ",self.case_dir/"b.typ"
        target.write_bytes(b"first")
        neighbor.write_bytes(b"second")
        snapshot=capture_workspace_snapshot(self.case_dir,target)
        neighbor.write_bytes(b"saved")
        with patch("os.scandir",side_effect=PermissionError("unreadable folder")):
            with self.assertRaises(PermissionError):
                verify_and_rollback_if_violated(snapshot)
        self.assertTrue(snapshot.large_files.closed)
        self.assertEqual(neighbor.read_bytes(),b"saved")

    def test_bad_backup_does_not_displace_the_only_remaining_copy(self):
        target,neighbor=self.case_dir/"a.typ",self.case_dir/"b.typ"
        target.write_bytes(b"first")
        neighbor.write_bytes(b"initial")
        with patch("math_runner.workspace_guard.MAX_INLINE_BACKUP_BYTES",0):
            snapshot=capture_workspace_snapshot(self.case_dir,target)
        neighbor.write_bytes(b"only copy")
        snapshot.large_files.seek(snapshot.entries[neighbor.name].backup_offset)
        snapshot.large_files.write(b"X")
        result=verify_and_rollback_if_violated(snapshot)
        self.assertFalse(result.rolled_back)
        self.assertIn("snapshot hash mismatch",str(result.rollback_errors))
        self.assertEqual(neighbor.read_bytes(),b"only copy")
        self.assertTrue(snapshot.large_files.closed)

    def test_mode_only_change_outside_target_rolls_back(self):
        target,neighbor=self.case_dir/"a.typ",self.case_dir/"b.typ"
        target.write_bytes(b"first")
        neighbor.write_bytes(b"second")
        neighbor.chmod(0o644)
        snapshot=capture_workspace_snapshot(self.case_dir,target)
        neighbor.chmod(0o755)
        result=verify_and_rollback_if_violated(snapshot)
        self.assertEqual(result.modified_outside_target,["b.typ"])
        self.assertTrue(result.rolled_back)
        self.assertEqual(neighbor.stat().st_mode & 0o777,0o644)

    def test_failed_rollback_keeps_the_existing_copy(self):
        target,neighbor=self.case_dir/"a.typ",self.case_dir/"b.typ"
        target.write_bytes(b"first")
        neighbor.write_bytes(b"second")
        snapshot=capture_workspace_snapshot(self.case_dir,target)
        neighbor.write_bytes(b"latest")
        with patch("math_runner.workspace_guard.os.replace",side_effect=OSError("disk error")):
            result=verify_and_rollback_if_violated(snapshot)
        self.assertFalse(result.rolled_back)
        self.assertTrue(result.rollback_errors)
        self.assertEqual(neighbor.read_bytes(),b"latest")
        self.assertEqual(set(self.case_dir.iterdir()),{target,neighbor})

    def test_fixture_scope_parsing(self) -> None:
        defect_fixture = FIXTURES_DIR / "completeness_defect.typ"
        sc = resolve_scope(defect_fixture, subsection_id="S01")
        self.assertEqual(sc.subsection_ids, ["S01"])


if __name__ == "__main__":
    unittest.main()
