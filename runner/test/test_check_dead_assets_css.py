import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase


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


def _commit_symlink(repo, rel_path, target):
    full = repo / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    if full.is_symlink() or full.exists():
        full.unlink()
    full.symlink_to(target)
    _git(repo, "add", "--", rel_path)
    _git(repo, "commit", "-m", f"add symlink {rel_path}")
    return _git(repo, "rev-parse", "HEAD")


class CheckDeadAssetsCssTest(IsolatedRunnerTestCase):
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

    def install_shared_symlink_web_fixture(self):
        web = "tools/flow-reader/web"
        _commit_file(
            self.repo,
            "tools/reader-common/icons/shared.svg",
            "<svg></svg>\n",
        )
        _commit_symlink(self.repo, f"{web}/reader-common", "../../reader-common")
        _commit_file(self.repo, f"{web}/app-icon-192.png", b"\x89PNG\r\n\x1a\n")
        _commit_file(self.repo, f"{web}/app-icon-512.png", b"\x89PNG\r\n\x1a\n")
        _commit_file(
            self.repo,
            f"{web}/manifest.webmanifest",
            json.dumps(
                {
                    "name": "Reader",
                    "icons": [
                        {"src": "app-icon-192.png", "sizes": "192x192"},
                        {"src": "app-icon-512.png", "sizes": "512x512"},
                    ],
                }
            ),
        )
        _commit_file(self.repo, f"{web}/app.css", ".used-cls { color: green; }\n")
        _commit_file(
            self.repo,
            f"{web}/app.js",
            'document.querySelector(".used-cls");\n'
            'const sharedIcon = "shared.svg";\n',
        )
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(
            self.repo,
            f"{web}/assets.json",
            json.dumps(
                {
                    "icons": [
                        "app-icon-192.png",
                        "app-icon-512.png",
                        "reader-common/icons/shared.svg",
                    ]
                },
                indent=2,
            ),
        )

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

    def test_tracked_internal_shared_symlink_and_webmanifest_pass_diff_and_all(self):
        self.install_shared_symlink_web_fixture()
        self.run_check(ok=True)
        self.run_check("--all", ok=True)

    def test_tracked_internal_shared_symlink_still_reports_dead_css_and_orphan_asset(self):
        self.install_shared_symlink_web_fixture()
        web = "tools/flow-reader/web"
        _commit_file(
            self.repo,
            f"{web}/app.css",
            ".used-cls { color: green; }\n.dead-cls { color: red; }\n",
        )
        stderr = self.run_check(ok=False)
        self.assertIn("dead CSS class '.dead-cls'", stderr)

        _commit_file(self.repo, f"{web}/orphan.svg", "<svg></svg>\n")
        stderr = self.run_check(ok=False)
        self.assertIn(f"{web}/orphan.svg: unreferenced web asset", stderr)

        stderr = self.run_check("--all", ok=False)
        self.assertIn("dead CSS class '.dead-cls'", stderr)
        self.assertIn(f"{web}/orphan.svg: unreferenced web asset", stderr)

    def test_home_assets_manifest_uses_webmanifest_without_self_reference(self):
        web = "tools/flow-reader/web"
        _commit_file(self.repo, f"{web}/app-icon-192.png", b"\x89PNG\r\n\x1a\n")
        _commit_file(self.repo, f"{web}/home-only.png", b"\x89PNG\r\n\x1a\n")
        _commit_file(
            self.repo,
            f"{web}/manifest.webmanifest",
            json.dumps({"icons": [{"src": "app-icon-192.png", "sizes": "192x192"}]}),
        )
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(
            self.repo,
            f"{web}/home-assets.json",
            json.dumps({"icons": ["app-icon-192.png", "home-only.png"]}),
        )
        stderr = self.run_check(ok=False)
        self.assertIn("unreferenced asset entry 'home-only.png'", stderr)
        self.assertNotIn("app-icon-192.png", stderr)

    def test_untracked_internal_directory_and_file_symlinks_fail_closed(self):
        _commit_file(
            self.repo,
            "tools/reader-common/shared.js",
            "export const shared = true;\n",
        )
        _commit_file(self.repo, "tools/flow-reader/web/app.js", "// app\n")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        directory_link = self.repo / "tools/flow-reader/web/alias-dir"
        directory_link.symlink_to("../../reader-common")
        for args in ((), ("--all",)):
            with self.subTest(kind="directory", args=args):
                stderr = self.run_check(*args, ok=False)
                self.assertIn("refusing symlink:", stderr)
        directory_link.unlink()

        file_link = self.repo / "tools/flow-reader/web/alias-file.js"
        file_link.symlink_to("../../reader-common/shared.js")
        for args in ((), ("--all",)):
            with self.subTest(kind="file", args=args):
                stderr = self.run_check(*args, ok=False)
                self.assertIn("refusing symlink:", stderr)

    def test_dirty_retargeted_tracked_symlink_fails_closed(self):
        _commit_file(self.repo, "tools/reader-common/a.js", "export const a = true;\n")
        _commit_file(self.repo, "tools/reader-other/b.js", "export const b = true;\n")
        link_name = "tools/flow-reader/web/reader-common"
        _commit_symlink(self.repo, link_name, "../../reader-common")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        link = self.repo / link_name
        link.unlink()
        link.symlink_to("../../reader-other")
        for staged in (False, True):
            if staged:
                _git(self.repo, "add", "--", link_name)
            for args in ((), ("--all",)):
                with self.subTest(staged=staged, args=args):
                    stderr = self.run_check(*args, ok=False)
                    self.assertIn(f"refusing symlink: {link_name}", stderr)

    def test_committed_escaping_symlink_fails_closed(self):
        _commit_file(self.repo, "tools/flow-reader/web/app.js", "// app\n")
        _commit_symlink(self.repo, "tools/flow-reader/escape", "../../../outside")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(self.repo, "tools/flow-reader/web/app.css", ".used-cls {}\n")
        _commit_file(
            self.repo,
            "tools/flow-reader/web/app.js",
            'document.querySelector(".used-cls");\n',
        )
        for args in ((), ("--all",)):
            with self.subTest(args=args):
                stderr = self.run_check(*args, ok=False)
                self.assertIn("refusing symlink: tools/flow-reader/escape", stderr)

    def test_committed_dangling_symlink_fails_closed(self):
        _commit_file(self.repo, "tools/reader-common/gone.svg", "<svg></svg>\n")
        link_name = "tools/flow-reader/web/dangling.svg"
        _commit_symlink(self.repo, link_name, "../../reader-common/gone.svg")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        (self.repo / "tools/reader-common/gone.svg").unlink()
        _commit_file(self.repo, "tools/flow-reader/web/app.css", ".used-cls {}\n")
        _commit_file(
            self.repo,
            "tools/flow-reader/web/app.js",
            'document.querySelector(".used-cls");\n',
        )
        for args in ((), ("--all",)):
            with self.subTest(args=args):
                stderr = self.run_check(*args, ok=False)
                self.assertIn(f"refusing symlink: {link_name}", stderr)

    def test_missing_manifest_entry_through_tracked_symlink_reports_missing(self):
        web = "tools/flow-reader/web"
        _commit_file(self.repo, "tools/reader-common/icons/shared.svg", "<svg></svg>\n")
        _commit_symlink(self.repo, f"{web}/reader-common", "../../reader-common")
        _commit_file(self.repo, f"{web}/app.js", 'const icon = "shared.svg";\n')
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(
            self.repo,
            f"{web}/assets.json",
            json.dumps(
                {
                    "icons": [
                        "reader-common/icons/shared.svg",
                        "reader-common/icons/missing.svg",
                    ]
                }
            ),
        )
        _commit_file(self.repo, f"{web}/app.css", ".dead-cls { color: red; }\n")

        for args in ((), ("--all",)):
            with self.subTest(args=args):
                stderr = self.run_check(*args, ok=False)
                self.assertIn(
                    f"{web}/assets.json: missing asset entry 'reader-common/icons/missing.svg'",
                    stderr,
                )
                self.assertIn("dead CSS class '.dead-cls'", stderr)
                self.assertNotIn("refusing symlink:", stderr)

    def test_manifest_candidate_fallback_past_valid_tracked_symlink_succeeds(self):
        web = "tools/flow-reader/web"
        _commit_file(self.repo, "tools/reader-common/icons/shared.svg", "<svg></svg>\n")
        _commit_file(self.repo, f"{web}/icons/play.svg", "<svg></svg>\n")
        _commit_symlink(self.repo, f"{web}/sub/icons", "../../../reader-common/icons")
        _commit_file(self.repo, f"{web}/app.js", 'const icon = "play.svg";\n')
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        # manifest_path.parent / entry_rel probes a missing target under a valid
        # tracked symlink first; web_root / entry_rel must still be considered.
        _commit_file(
            self.repo,
            f"{web}/sub/assets.json",
            json.dumps({"icons": ["icons/play.svg"]}),
        )
        self.run_check(ok=True)
        self.run_check("--all", ok=True)

    def test_manifest_repo_root_fallback_past_valid_tracked_symlink_succeeds(self):
        web = "tools/flow-reader/web"
        _commit_file(self.repo, "tools/reader-common/icons/shared.svg", "<svg></svg>\n")
        _commit_symlink(self.repo, f"{web}/reader-common", "../../reader-common")
        _commit_file(self.repo, "reader-common/icons/root-only.svg", "<svg></svg>\n")
        _commit_file(self.repo, f"{web}/app.js", 'const icon = "root-only.svg";\n')
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(
            self.repo,
            f"{web}/assets.json",
            json.dumps({"icons": ["reader-common/icons/root-only.svg"]}),
        )
        self.run_check(ok=True)
        self.run_check("--all", ok=True)

    def test_manifest_gitignored_untracked_escaping_and_dangling_symlinks_fail_closed(self):
        web = "tools/flow-reader/web"
        _commit_file(self.repo, "tools/reader-common/icons/shared.svg", "<svg></svg>\n")
        _commit_file(
            self.repo,
            ".gitignore",
            "ignored-link\nignored-escape\nignored-dangling.svg\n",
        )
        _commit_file(
            self.repo,
            f"{web}/app.js",
            'const a = "shared.svg"; const b = "secret.png"; '
            'const c = "ignored-dangling.svg";\n',
        )
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        ignored_internal = self.repo / f"{web}/ignored-link"
        ignored_internal.symlink_to("../../reader-common")
        _commit_file(
            self.repo,
            f"{web}/assets.json",
            json.dumps({"icons": ["ignored-link/icons/shared.svg"]}),
        )
        for args in ((), ("--all",)):
            with self.subTest(kind="ignored-internal", args=args):
                stderr = self.run_check(*args, ok=False)
                self.assertIn("refusing symlink:", stderr)
        ignored_internal.unlink()

        with tempfile.TemporaryDirectory() as outside:
            (Path(outside) / "secret.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            ignored_escape = self.repo / f"{web}/ignored-escape"
            ignored_escape.symlink_to(outside)
            _commit_file(
                self.repo,
                f"{web}/assets.json",
                json.dumps({"icons": ["ignored-escape/secret.png"]}),
            )
            for args in ((), ("--all",)):
                with self.subTest(kind="ignored-escape", args=args):
                    stderr = self.run_check(*args, ok=False)
                    self.assertIn("refusing symlink:", stderr)
            ignored_escape.unlink()

        ignored_dangling = self.repo / f"{web}/ignored-dangling.svg"
        ignored_dangling.symlink_to("../../reader-common/nope.svg")
        _commit_file(
            self.repo,
            f"{web}/assets.json",
            json.dumps({"icons": ["ignored-dangling.svg"]}),
        )
        for args in ((), ("--all",)):
            with self.subTest(kind="ignored-dangling", args=args):
                stderr = self.run_check(*args, ok=False)
                self.assertIn("refusing symlink:", stderr)

    def test_manifest_invalid_path_components_under_tracked_symlink_fail_closed(self):
        web = "tools/flow-reader/web"
        _commit_file(self.repo, "tools/reader-common/icons/shared.svg", "<svg></svg>\n")
        _commit_symlink(self.repo, f"{web}/reader-common", "../../reader-common")
        _commit_file(self.repo, f"{web}/app.js", 'const icon = "shared.svg";\n')
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        for entry in ("reader-common/.git/config.png", "reader-common/bad\\name.png"):
            with self.subTest(entry=entry):
                _commit_file(
                    self.repo,
                    f"{web}/assets.json",
                    json.dumps({"icons": [entry]}),
                )
                for args in ((), ("--all",)):
                    stderr = self.run_check(*args, ok=False)
                    self.assertIn("refusing symlink:", stderr)

    def test_home_assets_invalid_json_message_uses_manifest_name(self):
        web = "tools/flow-reader/web"
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(self.repo, f"{web}/home-assets.json", "{not json")
        stderr = self.run_check(ok=False)
        self.assertIn(f"{web}/home-assets.json: invalid home-assets.json:", stderr)
        self.assertNotIn("invalid assets.json:", stderr)
