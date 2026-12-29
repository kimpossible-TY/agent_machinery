"""Exercise the search CLI against committed and dirty versions of a repository."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from runner_test_case import IsolatedRunnerTestCase

from omb_runner.config import RunnerConfig
from omb_runner.egm_search import write_reference_report


class EgmSearchTest(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q")
        self.write("docs/guide.md", (
            "# Keyboard controls\n"
            "Compare `flow_reader/server.py` and `shared.py`.\n"
            "[Local](./details.md#anchor) and [External](https://example.test/no).\n"
            "The route `/api/settings` reads `.cache/runtime.json`.\n"
            "The `change_font` handler manages keyboard controls.\n"
        ))
        self.write("docs/details.md", "details\n")
        self.write("web/flow_reader/server.py", "def change_font():\n    return 'NumpadAdd'\n")
        self.write("web/other.py", "event = 'NumpadAdd'\n")
        self.write("web/shared.py", "shared\n")
        self.write("another/shared.py", "shared\n")
        self.write("web/tests/test_server.py", "def change_font_test():\n    assert key == 'NumpadAdd'\n")
        (self.repo / "docs/alias.md").symlink_to("guide.md")
        self.git("add", "--all")
        self.git("-c", "user.name=test", "-c", "user.email=test@example.test", "commit", "-qm", "fixture")
        self.sha = self.git("rev-parse", "HEAD").strip()
        self.write("web/flow_reader/server.py", "working copy\n")

    def write(self, path, content):
        dest = self.repo / path
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_text(content, encoding="utf-8")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True)

    def search(self, *args, document="docs/guide.md", revision=None):
        config = RunnerConfig()
        return subprocess.run([
            config.python_bin, str(config.runner_root / "bin" / "omb-runner"), "egm-search",
            "--repo", str(self.repo), "--revision", revision or self.sha, "--document", document, *args,
        ], capture_output=True, text=True, check=False)

    def test_resolves_suffix_and_document_relative_references_and_lists_ambiguity(self):
        proc = self.search()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        refs = {entry["reference"]: entry for entry in result["references"]}
        self.assertEqual(result["revision"], self.sha)
        self.assertEqual(refs["flow_reader/server.py"]["candidates"], ["web/flow_reader/server.py"])
        self.assertEqual(refs["flow_reader/server.py"]["line"], 2)
        self.assertEqual(refs["shared.py"]["status"], "ambiguous")
        self.assertEqual(refs["shared.py"]["candidates"], ["another/shared.py", "web/shared.py"])
        self.assertEqual(refs["./details.md#anchor"]["candidates"], ["docs/details.md"])
        self.assertEqual(refs["https://example.test/no"]["status"], "external")
        self.assertEqual(refs["/api/settings"]["status"], "route_or_absolute")
        self.assertEqual(refs[".cache/runtime.json"]["status"], "unresolved")

    def test_returns_ranked_implementation_and_tests_from_commit_not_worktree(self):
        proc = self.search("--line", "2", "--term", "change_font", "--term", "NumpadAdd", "--path-prefix", "web")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["requirement"]["line"], 2)
        self.assertEqual(result["implementation"][0]["path"], "web/flow_reader/server.py")
        self.assertEqual(result["implementation"][0]["matches"][1]["line"], 2)
        self.assertEqual(result["tests"][0]["path"], "web/tests/test_server.py")

        scoped = self.search("--line", "2", "--term", "NumpadAdd", "--path-prefix", "web/flow_reader")
        self.assertEqual(scoped.returncode, 0, scoped.stderr)
        self.assertEqual(json.loads(scoped.stdout)["tests"], [])
        empty = self.search("--line", "2", "--term", "working copy")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(json.loads(empty.stdout)["implementation"], [])

    def test_rejects_invalid_revision_document_line_and_search_inputs(self):
        for args, options in (
            ([], {"revision": "--help"}),
            ([], {"document": "../guide.md"}),
            ([], {"document": "docs/alias.md"}),
            (["--line", "500", "--term", "term"], {}),
            (["--line", "2", "--term", "a\nb"], {}),
            (["--line", "2", "--term", "term", "--path-prefix", "../"], {}),
        ):
            with self.subTest(args=args, options=options):
                proc = self.search(*args, **options)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("egm-search:", proc.stderr)

    def test_prefetch_records_implementation_and_test_candidates_at_the_commit(self):
        path = self.repo / "document_references.json"
        _, prefetch = write_reference_report(self.repo, self.sha, ["docs/guide.md"], path)
        artifact = json.loads(path.read_text())
        self.assertEqual(artifact["revision"], self.sha)
        self.assertEqual(artifact["prefetched_search"], prefetch)
        self.assertEqual(prefetch["status"], "ok")
        candidate, = prefetch["candidates"]
        self.assertEqual(candidate["requirement"]["line"], 5)
        self.assertEqual(candidate["implementation"][0]["path"], "web/flow_reader/server.py")
        self.assertEqual(candidate["tests"][0]["path"], "web/tests/test_server.py")
