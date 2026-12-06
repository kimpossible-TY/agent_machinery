import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-dead-assets-css.py"


def _git(repo, *args):
    return subprocess.check_output(
        ["git", *args],
        cwd=repo,
        text=True,
        stderr=subprocess.STDOUT,
    ).strip()


def _init_git_repo(repo):
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    return _commit_file(repo, "README.md", "# test repo\n")


def _commit_file(repo, rel_path, content):
    full = repo / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        full.write_bytes(content)
    else:
        full.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", f"update {rel_path}")
    return _git(repo, "rev-parse", "HEAD")


class CheckDeadAssetsCssTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        _init_git_repo(self.repo)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def run_check(self, *args, ok=True, env=None):
        run_env = os.environ.copy()
        run_env.pop("OMB_DIFF_BASE", None)
        if env:
            run_env.update(env)
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env=run_env,
        )
        self.assertEqual(
            result.returncode == 0,
            ok,
            f"expected ok={ok}, got rc={result.returncode}\nstdout={result.stdout}\nstderr={result.stderr}",
        )
        return result.stderr

    def test_referenced_svg_and_css_class_pass(self):
        _commit_file(self.repo, "tools/flow-reader/web/icons/play.svg", "<svg></svg>\n")
        _commit_file(
            self.repo,
            "tools/flow-reader/web/app.css",
            ".reader-toolbar { display: flex; }\n.play-btn { background: url('./icons/play.svg'); }\n",
        )
        _commit_file(
            self.repo,
            "tools/flow-reader/web/app.js",
            "const el = document.querySelector('.reader-toolbar');\nel.innerHTML = '<button class=\"play-btn\"></button>';\n",
        )
        self.run_check(ok=True)

    def test_unreferenced_svg_and_png_assets_fail(self):
        _commit_file(self.repo, "tools/flow-reader/web/icons/orphan.svg", "<svg></svg>\n")
        untracked = self.repo / "tools/flow-reader/web/images/unused.png"
        untracked.parent.mkdir(parents=True, exist_ok=True)
        untracked.write_bytes(b"\x89PNG\r\n\x1a\n")

        stderr = self.run_check(ok=False)
        self.assertIn("tools/flow-reader/web/icons/orphan.svg: unreferenced web asset", stderr)
        self.assertIn("tools/flow-reader/web/images/unused.png: unreferenced web asset", stderr)

    def test_dead_css_class_fails_even_if_referenced_in_other_css(self):
        _commit_file(
            self.repo,
            "tools/flow-reader/web/base.css",
            ".used-panel { color: black; }\n.dead-banner { color: red; }\n",
        )
        _commit_file(
            self.repo,
            "tools/flow-reader/web/theme.css",
            ".dead-banner { font-weight: bold; }\n",
        )
        _commit_file(
            self.repo,
            "tools/flow-reader/web/index.html",
            '<div class="used-panel">hello</div>\n',
        )
        stderr = self.run_check(ok=False)
        self.assertIn("dead CSS class '.dead-banner'", stderr)
        self.assertNotIn("used-panel", stderr)

    def test_comments_decimals_hex_colors_pseudos_strings_media_keyframes_no_false_positives(self):
        css = """
/* .commented-out-class { display: none; } */
@keyframes pulse-fade {
  0% { opacity: .5; }
  50.5% { opacity: 0.75; }
  100% { opacity: 1; }
}
@media (min-width: 40.5rem) {
  .live-card:hover::before {
    content: ".fake-in-string";
    color: #abc123;
    margin: 0.5rem .25rem;
    opacity: .5;
  }
}
a[href$=".pdf"] {
  text-decoration: none;
}
"""
        _commit_file(self.repo, "tools/flow-reader/web/styles.css", css)
        _commit_file(
            self.repo,
            "tools/flow-reader/flow_reader/render.py",
            'HTML = "<section class=\\"live-card\\"></section>"\n',
        )
        self.run_check(ok=True)

    def test_legacy_untouched_css_ignored_in_diff_mode_and_flagged_in_all_mode(self):
        _commit_file(
            self.repo,
            "tools/flow-reader/web/legacy.css",
            ".legacy-unused { color: gray; }\n",
        )
        _commit_file(
            self.repo,
            "tools/flow-reader/web/icons/legacy.svg",
            "<svg></svg>\n",
        )
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        # Edit existing CSS file to update legacy property and add a referenced class
        _commit_file(
            self.repo,
            "tools/flow-reader/web/legacy.css",
            ".legacy-unused { color: dimgray; }\n.fresh-class { color: blue; }\n",
        )
        _commit_file(
            self.repo,
            "tools/flow-reader/web/main.js",
            "root.classList.add('fresh-class');\n",
        )
        self.run_check(ok=True)

        # --all mode catches both legacy dead CSS and legacy unreferenced asset
        stderr = self.run_check("--all", ok=False)
        self.assertIn("legacy-unused", stderr)
        self.assertIn("legacy.svg", stderr)
        self.assertNotIn("fresh-class", stderr)

    def test_compound_selector_and_dynamic_prefix(self):
        _commit_file(
            self.repo,
            "tools/flow-reader/web/states.css",
            ".card.is-dead { opacity: 0; }\n.theme-dark { background: #111; }\n",
        )
        _commit_file(
            self.repo,
            "tools/flow-reader/web/states.js",
            "const cls = `theme-${mode}`;\nel.classList.add('card');\n",
        )
        stderr = self.run_check(ok=False)
        self.assertIn("dead CSS class '.is-dead'", stderr)
        self.assertNotIn("theme-dark", stderr)
        self.assertNotIn("'.card'", stderr)

    def test_assets_json_self_reference_and_missing_entry(self):
        _commit_file(self.repo, "tools/flow-reader/web/icons/logo.svg", "<svg></svg>\n")
        _commit_file(
            self.repo,
            "tools/flow-reader/web/assets.json",
            json.dumps({"icons": ["icons/logo.svg", "icons/missing.png"]}),
        )
        stderr = self.run_check(ok=False)
        self.assertIn("unreferenced web asset", stderr)
        self.assertIn("missing asset entry 'icons/missing.png'", stderr)
        self.assertIn("unreferenced asset entry 'icons/logo.svg'", stderr)

        # Reference logo.svg in JS and remove missing entry -> passes
        _commit_file(
            self.repo,
            "tools/flow-reader/web/assets.json",
            json.dumps({"icons": ["icons/logo.svg"]}),
        )
        _commit_file(
            self.repo,
            "tools/flow-reader/web/app.js",
            'const src = "/static/icons/logo.svg";\n',
        )
        self.run_check(ok=True)

    def test_custom_web_root_and_base_env(self):
        base_sha = _commit_file(self.repo, "web/app.css", ".old-dead { color: red; }\n")
        _commit_file(self.repo, "web/app.css", ".old-dead { color: red; }\n.new-dead { color: blue; }\n")
        stderr = self.run_check("--web-root", "web", ok=False, env={"OMB_DIFF_BASE": base_sha})
        self.assertIn("dead CSS class '.new-dead'", stderr)
        self.assertNotIn("old-dead", stderr)


if __name__ == "__main__":
    unittest.main()
