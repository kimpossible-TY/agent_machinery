"""Deterministic properties of the private Finder experiment, no optional packages."""
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from omb_runner import review_graph as graph
from omb_runner import review_shadow as shadow
from omb_runner import review_tokens
from omb_runner.review_locations import Resolver


class LocationTests(unittest.TestCase):
    def test_quoted_line_lists_and_commands_preserve_historical_citations(self):
        resolver = Resolver(["app.py", "tools/check.py", "docs/Text A.md"], [])
        _, _, sites = resolver.parse(
            "BLOCKER: `app.py:24,39–42`, `python3 tools/check.py --check`, `docs/Text A.md:35–43, 50`")
        self.assertEqual([(p, n) for p, n, *_ in sites],
                         [("app.py", 24), ("tools/check.py", None), ("docs/Text A.md", 35)])

    def test_exact_suffix_basename_ambiguity_and_related_external_path(self):
        resolver = Resolver(["lib/reader.py", "deleted.py"], [
            "lib/reader.py", "third/app.py", "other/app.py", "ref/A B.md", "pkg/core/service.py",
        ])
        label, reason, sites = resolver.parse(
            "SHOULD-FIX [paths]: app.py:8; `reader.py`#L4, core/service.py:12 and "
            "`/private/checkout/ref/A B.md:31` plus `deleted.py`:10"
        )
        self.assertEqual((label, reason), ("SHOULD_FIX", None))
        self.assertEqual(sites, [
            (None, 8, False, None, "ambiguous"),
            ("lib/reader.py", 4, True, "basename", None),
            ("pkg/core/service.py", 12, False, "suffix", None),
            ("ref/A B.md", 31, False, "absolute_suffix", None),
            ("deleted.py", 10, False, "exact", None),
        ])
        self.assertEqual(resolver.parse("NIT: no reference"), ("NIT", "no_path", []))
        self.assertEqual(resolver.parse("BLOCKER: app.py:4")[:2], ("BLOCKER", "ambiguous"))
        self.assertEqual(resolver.parse("unstructured: missing.typ")[:2], ("UNKNOWN", "not_in_tree"))

    def test_extensionless_and_dotfile_citations_are_attributed(self):
        resolver = Resolver(["runner/bin/omb-vm", ".gitignore", "docs/README"], None)
        _, reason, sites = resolver.parse("SHOULD_FIX: runner/bin/omb-vm:10, `.gitignore:53` and `docs/README`")
        self.assertIsNone(reason)
        self.assertEqual([(path, line) for path, line, *_ in sites],
                         [("runner/bin/omb-vm", 10), (".gitignore", 53), ("docs/README", None)])

    def test_unknown_tree_does_not_silently_collapse_ambiguous_names(self):
        escaped = r"lib/bad-\xff.py"
        resolver = Resolver([escaped, r"lib/bad-\\xff.py", "lib/reader.py"], None)
        self.assertEqual(resolver.parse("BLOCKER: reader.py:9")[1], "tree_unavailable")
        self.assertEqual(resolver.parse(f"BLOCKER: {escaped}:1")[2], [(escaped, 1, True, "exact", None)])
        self.assertEqual(resolver.parse("SHOULD_FIX: `lib/reader.py`")[2],
                         [("lib/reader.py", None, True, "exact", None)])

    def test_string_contract_is_not_rewritten_or_stored_by_observer(self):
        items = ["BLOCKER: test.py:1 private value"] * 2
        rows = list(Resolver(["test.py"], []).observations(items))
        self.assertEqual([row[2] for row in rows], [None, 0])
        self.assertNotIn("private value", repr(rows))
        self.assertEqual(items[0], "BLOCKER: test.py:1 private value")
        with self.assertRaises(TypeError):
            list(Resolver([], []).observations([{"path": "test.py"}]))


class GraphTests(unittest.TestCase):
    def test_repository_root_crate_import(self):
        tree = {"Cargo.toml": '[package]\nname = "demo"',
                "src/main.rs": "use demo::engine::run;", "src/engine.rs": "pub fn run() {}"}
        edges = graph.build_graph(sorted(tree), tree, tree, [])
        self.assertGreaterEqual(edges["src/engine.rs", "src/main.rs"], 1)

    def test_imports_tests_documents_and_cutoff(self):
        a = "runner/src/omb_runner/worker.py"
        b = "runner/src/omb_runner/policy.py"
        test = "runner/test/test_worker.py"
        tree = {
            a: "from . import policy",
            b: "def calculate(): pass",
            test: "def test_worker(): pass",
            "notes.md": "See policy.py",
            "web/a.ts": "import { x } from './b'",
            "web/b.ts": "export const x = 1",
            "web/c.css": "",
            "lib/main.typ": '#include "part.typ"',
            "lib/part.typ": "= Included",
            "rs/src/main.rs": "mod engine;",
            "rs/src/engine.rs": "pub fn test() {}",
            "rs/Cargo.toml": '[package]\nname = "rs"',
        }
        result = graph.build_graph(sorted(tree), tree, tree, [])
        for left, right in ((a, b), ("web/a.ts", "web/b.ts"), ("lib/main.typ", "lib/part.typ"),
                            ("rs/src/main.rs", "rs/src/engine.rs")):
            self.assertGreaterEqual(result[tuple(sorted((left, right)))], 1)
        self.assertGreaterEqual(result[tuple(sorted((a, test)))], 0.5)
        self.assertEqual(result["notes.md", b], 0.3)
        self.assertFalse(any("web/c.css" in key for key in result))
        self.assertEqual([graph.category(p) for p in (test, a, "notes.md", "web/c.css")],
                         ["test", "code", "docs", "other"])

    def test_nul_history_and_threshold_after_weights(self):
        data = b"\0" + b"1" * 40 + b"\0\na\0b\nc\0\0" + b"2" * 40 + b"\0\n d\0e\0"
        self.assertEqual(list(graph.history(data)), [["a", "b\nc"], [" d", "e"]])
        files = ["x/a", "x/b"]
        self.assertEqual(graph.build_graph(files, files, {}, [[*files, *"abcde"]]), {})
        self.assertEqual(graph.build_graph(files, files, {}, [[*files, *"abcd"]]), {tuple(files): 0.25})

    def test_duplicate_files_are_not_counted_twice_as_shared_symbols(self):
        code = "def calculate(): return 0\n"
        tree = {"first/worker.py": code, "second/worker.py": code}
        self.assertEqual(graph.build_graph(list(tree), tree, tree, []), {tuple(tree): 3.0})


class ShadowTests(unittest.TestCase):
    def test_uniform_restart_isolated_self_edges_and_reverts(self):
        nodes = ["a", "b", "orphan"]
        walk = shadow.ppr(nodes, {("a", "b"): 3}, ["a", "orphan", "reverted"])
        self.assertAlmostEqual(sum(walk.values()), 1)
        self.assertAlmostEqual(walk["orphan"], 0.5)
        self.assertAlmostEqual(walk["b"], 0.65 * walk["a"])
        self.assertEqual(shadow.ppr(nodes, {}, ["reverted"]), dict.fromkeys(nodes, 0.0))
        for invalid in (0, -1, math.nan, math.inf):
            with self.assertRaises(ValueError):
                shadow.ppr(nodes, {("a", "b"): invalid}, ["a"])

    def test_only_remaining_files_normalize_and_whole_files_fit(self):
        files = {
            "mandatory": {"kind": "code", "patch_tokens": 2000, "mandatory": True},
            "b": {"kind": "code", "patch_tokens": 1000, "mandatory": False},
            "a": {"kind": "test", "patch_tokens": 100, "mandatory": False},
            "doc": {"kind": "docs", "patch_tokens": 100, "mandatory": False},
        }
        history = {"mandatory": 999, "b": 1}
        walk = {"mandatory": 0.9, "b": 0.1, "a": 0, "doc": 0}
        scores = shadow.score(files, history, walk)
        self.assertIsNone(scores["mandatory"]["rank"])
        self.assertAlmostEqual(scores["b"]["score"], 7)
        self.assertAlmostEqual(scores["a"]["score"], 0.45 / math.sqrt(0.1))
        self.assertAlmostEqual(scores["doc"]["score"], 0.25 / math.sqrt(0.1))
        order = shadow.ordering(files, scores, "ppr")
        self.assertEqual(list(order), ["b", "a", "doc"])
        self.assertEqual(shadow.select(files, order, 25), {"mandatory", "a", "doc"})
        files["doc"]["patch_tokens"] = None
        with self.assertRaisesRegex(ValueError, "invalid_patch_cost"):
            shadow.score(files, history, walk)

    def test_tie_budget_auc_and_zero_residual(self):
        files = {p: {"kind": "code", "patch_tokens": 100, "mandatory": p == "x"} for p in ("x", "b", "a")}
        scores = shadow.score(files, {}, dict.fromkeys(files, 0))
        self.assertEqual([scores[p]["rank"] for p in files], [None, 2, 1])
        targets = [("BLOCKER", "a", {"a", "b"}), ("SHOULD_FIX", "x", {"x"})]
        result = shadow.evaluate(files, scores, targets, extra=10)
        self.assertEqual(result["orders"]["manifest"]["residual_auc"], 0.25)
        self.assertEqual(result["orders"]["ppr"]["residual_auc"], 0.5)
        self.assertEqual(result["orders"]["ppr"]["budgets"][50],
                         {"patch_tokens": 210, "anchors": 2, "blockers": 1, "multi": 0, "all_cited": 1})
        for record in files.values():
            record["mandatory"] = True
        result = shadow.evaluate(files, {}, targets)
        self.assertIsNone(result["orders"]["ppr"]["residual_auc"])
        self.assertEqual(result["orders"]["history"]["budgets"][25]["multi"], 1)

    def test_unsupported_or_corrupt_cache_does_not_try_registry_or_network(self):
        fake = SimpleNamespace(__version__="other")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, tiktoken=fake), \
                patch.dict(os.environ, TIKTOKEN_CACHE_DIR=tmp):
            path = Path(tmp) / review_tokens.CACHE_KEY
            self.assertEqual(review_tokens.cache_path(), path)
            with self.assertRaisesRegex(ValueError, "unsupported_tiktoken"):
                review_tokens.encoding(path)
            fake.__version__ = review_tokens.VERSION
            with self.assertRaises(FileNotFoundError):
                review_tokens.encoding(path)
            path.write_bytes(b"bad data")
            with self.assertRaisesRegex(ValueError, "invalid_tokenizer_hash"):
                review_tokens.encoding(path)
            symlink = Path(tmp) / "link"
            symlink.symlink_to(path)
            with self.assertRaises(OSError):
                review_tokens.encoding(symlink)
            self.assertEqual(path.read_bytes(), b"bad data")
