"""Unit tests for Typst scope resolution (`typst_scope.py`) and SHA-256 repo write-boundary (`workspace_guard.py`)."""
from __future__ import annotations

from pathlib import Path
import unittest

from math_runner.typst_scope import (
    extract_enclosing_context_snippet,
    extract_structure,
    parse_line_range,
    resolve_scope,
)
from math_runner.workspace_guard import (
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

    def test_fixture_scope_parsing(self) -> None:
        defect_fixture = FIXTURES_DIR / "completeness_defect.typ"
        sc = resolve_scope(defect_fixture, subsection_id="S01")
        self.assertEqual(sc.subsection_ids, ["S01"])


if __name__ == "__main__":
    unittest.main()
