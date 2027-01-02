import importlib.util
import json
import os
from unittest.mock import patch
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase

from test_repo_profiles_and_push_gate import _commit_file, _git, _init_git_repo
from omb_runner.config import RUNNER_ROOT


class ReaderInvariants(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.base = _init_git_repo(self.repo)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def check(self, script, *args, ok, diff_base=None):
        # The parent runner's base is not a commit in this temporary repo.
        env = None
        if script in ("check-task-evidence.py", "check-findings.py", "check-workflows.py"):
            env = {key: value for key, value in os.environ.items()
                   if key != "OMB_DIFF_BASE"}
            if diff_base is not None:
                env["OMB_DIFF_BASE"] = diff_base
        result = subprocess.run([sys.executable, "-B", RUNNER_ROOT / "scripts" / script, *args],
                                cwd=self.repo, capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stderr

    def test_findings_require_evidence_and_recheck_resolved_rows(self):
        row = dict(id="S1", status="open", path="src/app.py", command="forbid-match", pattern="return 1")
        ledger = self.repo / ".omb/open-findings.json"
        ledger.parent.mkdir()
        def save():
            ledger.write_text(json.dumps({"findings": [row]}))
        save()
        self.assertIn("S1", self.check("check-findings.py", ok=False))
        row["status"] = "resolved"
        save()
        self.check("check-findings.py", ok=False)
        row["commit"] = self.base
        save()
        self.check("check-findings.py", ok=False)
        row["commit"] = _commit_file(self.repo, "src/app.py", "fixed")
        save()
        self.check("check-findings.py", ok=True)
        _commit_file(self.repo, ".omb/open-findings.json", ledger.read_text())
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        ledger.write_text('{"findings":[]}')
        self.assertIn("removed", self.check("check-findings.py", ok=False))

    def test_findings_honors_the_push_base_even_when_main_has_no_findings(self):
        ledger = ".omb/open-findings.json"
        row = dict(id="release-1", status="open", path="src/app.py",
                   pattern="required", command="require-match")
        release = _commit_file(self.repo, ledger, json.dumps({"findings": [row]}))
        _commit_file(self.repo, ledger, '{"findings":[]}')
        error = self.check("check-findings.py", ok=False, diff_base=release)
        self.assertIn("release-1: historical assertion removed", error)
        self.check("check-findings.py", ok=True)
        self.check("check-findings.py", "--base", "origin/main", ok=True, diff_base=release)
        error = self.check("check-findings.py", ok=False, diff_base="missing-branch")
        self.assertIn("--base", error)
        self.assertNotIn("Traceback", error)

    def test_missing_findings_ledger_policy(self):
        for policy, ok in (("warn", True), ("pass", True), ("block", False)):
            with patch.dict(os.environ, {"OMB_MISSING_LEDGER": policy}):
                message = self.check("check-findings.py", ok=ok)
                self.assertIn("missing findings ledger: .omb/open-findings.json", message)
                self.assertEqual("OMB_WARNING" in message, policy == "warn")
                self.assertNotIn("Traceback", message)

        ledger = ".omb/open-findings.json"
        empty = _commit_file(self.repo, ledger, '{"findings":[]}')
        row = dict(id="keep-1", status="open", path="src/app.py",
                   command="require-match", pattern="return 1")
        release = _commit_file(self.repo, ledger, json.dumps({"findings": [row]}))
        _git(self.repo, "rm", "--", ledger)
        _git(self.repo, "commit", "-m", "Drop ledger")
        for policy in ("warn", "pass"):
            with self.subTest(policy=policy), patch.dict(os.environ, {"OMB_MISSING_LEDGER": policy}):
                self.check("check-findings.py", ok=True, diff_base=empty)
                error = self.check("check-findings.py", ok=False, diff_base=release)
                self.assertIn("keep-1: historical assertion removed", error)
                self.check("check-findings.py", ok=False, diff_base="missing-branch")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", release)
        self.assertIn("keep-1", self.check("check-findings.py", ok=False))
        _git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        with patch.dict(os.environ, {"OMB_MISSING_LEDGER": "warn"}):
            self.assertIn("OMB_WARNING", self.check("check-findings.py", ok=True))

    def test_checked_tasks_validate_each_reference(self):
        task = self.repo / "openspec/changes/change/tasks.md"
        task.parent.mkdir(parents=True)
        evidence = f"<!-- evidence: file=src/app.py test=tests/app.py#test_value commit={self.base} -->"
        _commit_file(self.repo, "tests/app.py", "def test_value(): pass")
        task.write_text("- [ ] pending\n```md\n- [x] sample\n```\n- [x] 2.3 done " + evidence)
        self.check("check-task-evidence.py", ok=True)
        for broken in ("", evidence.replace("src/app", "src/missing"),
                       evidence.replace("#test_value", "#missing"), evidence.replace(self.base, "deadbeef")):
            with self.subTest(broken=broken):
                task.write_text("- [x] 2.3 done " + broken)
                self.assertIn("2.3", self.check("check-task-evidence.py", ok=False))

    def test_external_diff_base_does_not_leak_into_temp_repo(self):
        # Regression: an inherited OMB_DIFF_BASE naming a commit that does
        # not exist in this temporary repo must not become the script's
        # base. The script should diff against this repo's origin/main, so
        # valid evidence passes and invalid evidence still fails (for the
        # evidence reason, not a merge-base error). Before the isolation in
        # check() above, the valid case failed here with git merge-base
        # erroring on the foreign commit.
        evidence = f"<!-- evidence: file=src/app.py test=tests/app.py#test_value commit={self.base} -->"
        _commit_file(self.repo, "tests/app.py", "def test_value(): pass")
        task = self.repo / "openspec/changes/sample/tasks.md"
        task.parent.mkdir(parents=True)
        task.write_text(f"- [x] 2.3 done {evidence}\n")
        foreign_base = "1" * 40  # well-formed sha absent from this repo
        original = os.environ.get("OMB_DIFF_BASE")
        with patch.dict(os.environ, {"OMB_DIFF_BASE": foreign_base}):
            self.assertEqual(os.environ["OMB_DIFF_BASE"], foreign_base)
            # Valid evidence passes against this repo's origin/main.
            self.check("check-task-evidence.py", ok=True)
            # Invalid evidence still fails, with the evidence diagnostic.
            broken = evidence.replace("src/app", "src/missing")
            task.write_text(f"- [x] 2.3 done {broken}\n")
            errors = self.check("check-task-evidence.py", ok=False)
            self.assertIn("missing or invalid evidence", errors)
            self.assertNotIn("merge-base", errors)
            # An explicit --base keeps its meaning despite the env leak
            # guard: a bogus explicit base fails, origin/main passes.
            task.write_text(f"- [x] 2.3 done {evidence}\n")
            self.check("check-task-evidence.py", "--base", foreign_base, ok=False)
            self.check("check-task-evidence.py", "--base", "origin/main", ok=True)
            self.assertEqual(os.environ.get("OMB_DIFF_BASE"), foreign_base)
        # Parent environment is preserved exactly.
        self.assertEqual(os.environ.get("OMB_DIFF_BASE"), original)

    def test_task_diff_ignores_old_checks_and_audits_new_checks(self):
        path = "openspec/changes/active/tasks.md"
        _commit_file(self.repo, "openspec/changes/old/tasks.md", "- [x] archived")
        _commit_file(self.repo, path, "- [x] 1.1 existing\n- [ ] 2.3 pending\n")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(self.repo, path, "- [x] 1.1 edited wording\n- [ ] 2.3 pending\n")
        self.check("check-task-evidence.py", ok=True)
        _commit_file(self.repo, path, "- [x] 1.1 edited wording\n- [x] 2.3 completed\n")
        errors = self.check("check-task-evidence.py", ok=False)
        self.assertIn("2.3 completed", errors)
        self.assertNotIn("1.1 existing", errors)
        self.assertNotIn("1.1 edited", errors)
        self.assertNotIn("archived", errors)
        self.assertIn("archived", self.check("check-task-evidence.py", "--all", ok=False))

    def test_fail_on_unchecked_catches_new_and_modified_unchecked_tasks(self):
        evidence = f"<!-- evidence: file=src/app.py test=tests/app.py#test_value commit={self.base} -->"
        _commit_file(self.repo, "tests/app.py", "def test_value(): pass")
        new_path = "openspec/changes/iaf-feature/tasks.md"
        all_unchecked = (
            "# Tasks\n"
            "- [ ] IAF01 first\n"
            "- [ ] IAF02 second\n"
            "  - [ ] IAF03 nested\n"
            "- [ ] IAF04 fourth\n"
        )
        # Newly added committed tasks.md where all tasks are unchecked
        _commit_file(self.repo, new_path, all_unchecked)
        self.check("check-task-evidence.py", ok=True)
        errors = self.check("check-task-evidence.py", "--fail-on-unchecked", ok=False)
        self.assertIn(f"{new_path}: 4 unchecked tasks remain", errors)
        for line_no, token in ((2, "IAF01"), (3, "IAF02"), (4, "IAF03"), (5, "IAF04")):
            self.assertIn(f"{new_path}:{line_no}: unchecked task:", errors)
            self.assertIn(token, errors)

        # Completing all tasks with valid evidence passes
        all_checked = (
            "# Tasks\n"
            f"- [x] IAF01 first {evidence}\n"
            f"- [x] IAF02 second {evidence}\n"
            f"  - [x] IAF03 nested {evidence}\n"
            f"- [x] IAF04 fourth {evidence}\n"
        )
        _commit_file(self.repo, new_path, all_checked)
        self.check("check-task-evidence.py", "--fail-on-unchecked", ok=True)

        # Modified existing tasks.md with one remaining unchecked task fails
        existing_path = "openspec/changes/existing/tasks.md"
        _commit_file(self.repo, existing_path, "- [ ] 1.1 first\n- [ ] 1.2 second\n")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(self.repo, existing_path, f"- [x] 1.1 first {evidence}\n- [ ] 1.2 second\n")
        errors = self.check("check-task-evidence.py", "--fail-on-unchecked", ok=False)
        self.assertIn(f"{existing_path}: 1 unchecked task remains", errors)
        self.assertIn(f"{existing_path}:2: unchecked task: - [ ] 1.2 second", errors)

        # --all --fail-on-unchecked also catches untouched files with unchecked tasks
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.check("check-task-evidence.py", "--fail-on-unchecked", ok=True)
        all_errors = self.check("check-task-evidence.py", "--all", "--fail-on-unchecked", ok=False)
        self.assertIn(f"{existing_path}: 1 unchecked task remains", all_errors)

    def test_fail_on_unchecked_ignores_fenced_code_blocks(self):
        evidence = f"<!-- evidence: file=src/app.py test=tests/app.py#test_value commit={self.base} -->"
        _commit_file(self.repo, "tests/app.py", "def test_value(): pass")
        task = self.repo / "openspec/changes/fenced/tasks.md"
        task.parent.mkdir(parents=True)
        task.write_text(
            "```md\n"
            "- [ ] example inside backtick fence\n"
            "```\n"
            "~~~\n"
            "- [ ] example inside tilde fence\n"
            "~~~\n"
            f"- [x] 1.1 real task {evidence}\n"
        )
        self.check("check-task-evidence.py", "--fail-on-unchecked", ok=True)
        task.write_text(task.read_text() + "- [ ] 1.2 real unchecked task\n")
        errors = self.check("check-task-evidence.py", "--fail-on-unchecked", ok=False)
        self.assertIn("1 unchecked task remains", errors)
        self.assertIn("openspec/changes/fenced/tasks.md:8: unchecked task: - [ ] 1.2 real unchecked task", errors)
        self.assertNotIn("example inside", errors)

    def test_pr44_sf3_requires_all_reader_documentation_companions(self):
        from omb_runner.repo_profile import evaluate_companion_path_rules
        profile = json.loads((RUNNER_ROOT / "profiles/lagrangian.example.json").read_text())
        for scope in ("gating", "push"):
            for source in ("tools/flow-reader/flow_reader/server/http.py", "tools/flow-reader/web/main.js"):
                def passed(paths):
                    return evaluate_companion_path_rules(profile, paths, scope=scope)[0]["passed"]
                self.assertFalse(passed([source, "docs/other.md"]))
                docs = ["openspec/changes/new/design.md", "docs/tinymist/dev/reader-architecture.typ",
                        "tools/flow-reader/AGENTS.md"]
                self.assertFalse(passed([source, docs[0]]))  # PR #44 SF-3
                for omitted in docs:
                    self.assertFalse(passed([source, *(d for d in docs if d != omitted)]))
                self.assertTrue(passed([source, *docs]))


    def test_example_stage_one_enforcement(self):
        profile = json.loads((RUNNER_ROOT / "profiles/lagrangian.example.json").read_text())
        self.assertNotIn("require_branch_review_on_push", profile)
        self.assertEqual(profile["missing_ledger"], "warn")
        modes = {rule["name"]: rule["enforcement"]
                 for rule in profile["invariant_rules"] + profile["companion_path_rules"]
                 if "enforcement" in rule}
        self.assertEqual(modes, {
            "delivery_inventory": "block", "reader_contracts": "warn",
            "reviewer_findings": "warn", "openspec_task_evidence": "warn",
            "workflow_contract": "warn", "reader_documentation": "warn",
            "agents_workstation_scope": "warn", "delivery_tree_cache_bound": "warn", "delivery_parser_tests": "warn", "sse_event_lifetime": "warn", "compiler_result_guard": "warn", "openspec_active_conflicts": "warn",
            "test_deletion_guard": "warn", "dead_assets_and_css": "warn",
        })

    def test_agents_workstation_scope(self):
        path = self.repo / "AGENTS.md"
        path.write_text("- Use lagrangian-builder, automatically enforced by omb-runner.\n")
        self.assertIn("workstation tooling", self.check("check-agents-scope.py", ok=False))
        path.write_text("- On the workstation, lagrangian-builder is optional; Cloud is the default.\n")
        self.check("check-agents-scope.py", ok=True)
        (self.repo / "docs").mkdir()
        (self.repo / "docs/dev-guide.md").write_text("Use omb-runner.")
        self.check("check-agents-scope.py", ok=True)

    def test_delivery_tree_cache_bound(self):
        path = self.repo / "scripts/stage-native-reader-delivery.py"
        path.parent.mkdir()
        path.write_text("def blob(rev):\n    trees[rev] = git('ls-tree', '-r', '-t', rev)\n")
        self.assertIn("bound and eviction", self.check("check-delivery-cache.py", ok=False))
        path.write_text("def blob(rev, name):\n    trees[rev] = git('ls-tree', '-r', rev, '--', name)\n")
        self.check("check-delivery-cache.py", ok=True)
        path.write_text("def blob(rev):\n    if len(trees) >= 5: trees.pop(next(iter(trees)))\n    trees[rev] = git('ls-tree', '-r', rev)\n")
        self.check("check-delivery-cache.py", ok=True)

    def test_delivery_parser_test_coverage(self):
        source = self.repo / "scripts/stage-native-reader-delivery.py"
        source.parent.mkdir()
        source.write_text("def blob(): pass\n")
        self.assertIn("symlink", self.check("check-delivery-parser-tests.py", ok=False))
        test = self.repo / "tests/flow-app/test_native_source_binding.py"
        test.parent.mkdir(parents=True)
        test.write_text("def test_cases():\n    cases = ['120000', 'absent=True', '160000', 'cat-file missing']\n    assert str(error) == 'owner source must be one regular tracked file'\n    integrated_sources()\n    assert process.poll() is not None\n")
        self.check("check-delivery-parser-tests.py", ok=True)

    def test_sse_event_lifetime(self):
        path = self.repo / "tools/flow-reader/web/features/session/recovery.js"
        path.parent.mkdir(parents=True)
        path.write_text("source.onopen = () => { this.eventsOpen = true; }; source.onerror = () => this.failEvents(); this.eventsFailures++; ")
        self.assertIn("SSE lifetime must not count rotation", self.check("check-sse-lifetime.py", ok=False))
        path.write_text("source.onopen = () => { this.eventsFailures = 0; this.eventsRetryAt = 0; }; source.onerror = () => this.failEvents(); this.eventsFailures++; source.addEventListener?.('rotate', () => { if (this.available()) this.rotateEvents(); }); rotateEvents() { this.connectEvents(); }")
        self.check("check-sse-lifetime.py", ok=True)

    def test_compiler_guard_before_body(self):
        path = self.repo / "tools/flow-reader/flow_reader/server/http.py"
        path.parent.mkdir(parents=True)
        pre = 'def do_POST(self):\n    path = "/api/compiler/result"\n'
        read = '    request = read_json_body(self.rfile)\n'
        guard = '    if path in compiler_actions and not compiler_pool:\n        return self.respond("disabled", "text", 503)\n'
        path.write_text(pre + read + guard)
        self.assertIn("compiler_pool must be checked", self.check("check-compiler-result-guard.py", ok=False))
        path.write_text(pre + guard + '    def nested():\n        return 3\n    if unrelated:\n        return 4\n' + read)
        self.check("check-compiler-result-guard.py", ok=True)

    def test_openspec_replacement_requires_delta(self):
        changes = self.repo / "openspec/changes"
        old = changes / "old/specs/cap/spec.md"
        old.parent.mkdir(parents=True)
        old.write_text("## ADDED Requirements\n### Requirement: Home\n")
        new = changes / "new"
        new.mkdir()
        (new / "proposal.md").write_text("This supersedes Home in active `old`.\n")
        self.assertIn("lacks corresponding", self.check("check-openspec-conflicts.py", ok=False))
        spec = new / "specs/cap/spec.md"
        spec.parent.mkdir(parents=True)
        spec.write_text("## MODIFIED Requirements\n### Requirement: Home\n")
        self.check("check-openspec-conflicts.py", ok=True)
        (new / "proposal.md").write_text("This supersedes all of `old`.\n")
        self.check("check-openspec-conflicts.py", ok=False)
        spec.write_text("## REMOVED Requirements\n### Requirement: Home\n")
        self.check("check-openspec-conflicts.py", ok=True)

    def test_workflow_checks_job_guard_and_effective_rust_env(self):
        path = self.repo / ".github/workflows/build.yml"
        path.parent.mkdir(parents=True)
        guard = "github.event.pull_request.head.repo.full_name == github.repository"
        def write(condition, wrapper):
            path.write_text(f"""on: pull_request
env: {{RUSTC_WRAPPER: '{wrapper}', SCCACHE_DIR: /cache}}
jobs:
  build:
    runs-on: [self-hosted, linux]
    if: >-
      {condition}
    steps:
      - run: cargo test
""")
        write(f"({guard}) && success()", "sccache")
        self.check("check-workflows.py", ok=True)
        for condition in ("true", f"{guard} || success()", f"contains('{guard}', 'github')"):
            write(condition, "sccache")
            self.assertIn("PR guard", self.check("check-workflows.py", ok=False))
        for condition in ("github.event.pull_request.head.repo.fork == false",
                          "!github.event.pull_request.head.repo.fork"):
            write(condition, "sccache")
            self.check("check-workflows.py", ok=True)
        write(guard, "")
        self.assertIn("RUSTC_WRAPPER", self.check("check-workflows.py", ok=False))
        # The candidate still differs from a release branch even if main has caught up.
        _commit_file(self.repo, ".github/workflows/build.yml", path.read_text())
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.check("check-workflows.py", ok=True)
        self.assertIn("RUSTC_WRAPPER", self.check("check-workflows.py", ok=False, diff_base=self.base))
        self.check("check-workflows.py", "--base", "origin/main", ok=True, diff_base=self.base)

    def test_linux_rust_check_and_flow_engine_workflows(self):
        workflows = self.repo / ".github/workflows"
        workflows.mkdir(parents=True)
        linux = workflows / "linux-rust-check.yml"
        linux.write_text("""on:
  workflow_dispatch:
jobs:
  rust:
    runs-on: [self-hosted, linux]
    env: {SCCACHE_DIR: /cache, RUSTC_WRAPPER: sccache}
    steps: [{run: 'cargo test'}]
""")
        (workflows / "flow-engine.yml").write_text("""on: [push, workflow_dispatch]
jobs:
  engine:
    runs-on: macos-latest
    steps: [{run: 'cargo build'}]
""")
        self.check("check-workflows.py", ok=True)
        linux.write_text(linux.read_text().replace("workflow_dispatch:", "pull_request_target:"))
        self.assertIn("PR guard", self.check("check-workflows.py", ok=False))

    def test_reader_common_changes_alone_select_the_reader_contract(self):
        from omb_runner.repo_profile import match_invariant_rules

        path = "tools/reader-common/cache.py"
        _commit_file(self.repo, path, "blob = gzip.compress(data)")
        self.assertIn("mtime=0", self.check("check-reader-contracts.py", ok=False))
        profile = json.loads((RUNNER_ROOT / "profiles/lagrangian.example.json").read_text())
        for scope in ("push", "gating"):
            with self.subTest(scope=scope):
                rules = match_invariant_rules(profile, [path], scope=scope)
                self.assertIn("reader_contracts", {rule["name"] for rule in rules})
                other = match_invariant_rules(profile, ["tools/other/cache.py"], scope=scope)
                self.assertNotIn("reader_contracts", {rule["name"] for rule in other})

    def test_reader_contracts_detect_three_independent_regressions(self):
        root = self.repo / "tools/flow-reader"
        root.mkdir(parents=True)
        py = root / "server.py"
        py.write_text("blob = gzip.compress(data, mtime=0)\nworker.poll(value)")
        expr = "rtt = 0.35 * sample + 0.65 * rtt;"
        (root / "reader.js").write_text(expr)
        self.check("check-reader-contracts.py", ok=True)
        py.write_text("inspect.signature(worker.poll)\ngzip.compress(data)")
        (root / "terminal.mjs").write_text(expr)
        output = self.check("check-reader-contracts.py", ok=False)
        for problem in ("poll signature", "mtime=0", "duplicated EMA"):
            self.assertIn(problem, output)

    def test_typescript_ema_and_connection_header_ownership(self):
        server = self.repo / "tools/flow-reader/flow_reader/server"
        server.mkdir(parents=True)
        header = 'handler.send_header("Connection", "close")'
        (server / "preview_proxy.py").write_text(header)
        preview = self.repo / "tools/typst-preview-frontend/src/features/session"
        preview.mkdir(parents=True)
        expr = "this.rttMs = 0.35 * sample + 0.65 * this.rttMs;"
        (preview / "preview-connection.ts").write_text(expr)
        self.check("check-reader-contracts.py", ok=True)
        (preview / "duplicate.tsx").write_text(expr)
        (server / "routing.py").write_text('headers = [("Connection", "keep-alive")]')
        errors = self.check("check-reader-contracts.py", ok=False)
        for diagnostic in ("preview-connection.ts", "duplicate.tsx", "routing.py", "Connection header policy"):
            self.assertIn(diagnostic, errors)

    def reader_paths(self):
        spec = importlib.util.spec_from_file_location("reader_paths", RUNNER_ROOT / "scripts/reader_paths.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.REPO_ROOT = self.repo.resolve()
        return module

    def commit_link(self, name, target):
        link = self.repo / name
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
        _git(self.repo, "add", "--", name)
        _git(self.repo, "commit", "-qm", "track link")
        return link

    def test_baseline_runtime_layout_and_tracked_directory_symlink(self):
        server = "tools/flow-reader/flow_reader/server/"
        sources = {
            "preview_proxy.py": '''HEADERS = {"Connection": "close"}
class PreviewProxy:
    def reply(self):
        self.send_header("Connection", "close")
    def http(self):
        headers = [("Connection", "close")]
''',
            "http.py": '''def send_transport_headers(handler):
    handler.send_header("Connection", "close")
def handler_for():
    class Handler:
        def event_headers(self):
            return (("Connection", "close"),)
''',
            "routing.py": '''def redirect(handler):
    handler.send_header("Connection", "close")
def handler_for_legacy():
    class Handler:
        def reply(self):
            return {"Connection": "close"}
''',
            "home.py": 'blob = gzip.compress(data, mtime=0)\nworker.poll(value)\n',
        }
        for name, source in sources.items():
            _commit_file(self.repo, server + name, source)
        expr = "rtt = 0.35 * sample + 0.65 * rtt;"
        for name in ("tools/flow-reader/web/transport.js", "tools/flow-reader/terminal/host.mjs",
                     "tools/typst-preview-frontend/src/connection.ts"):
            _commit_file(self.repo, name, expr)
        _commit_file(self.repo, "tools/reader-common/shared.js", "export const shared = true;")
        directory = "tools/flow-reader/web/reader-common"
        self.commit_link(directory, "../../reader-common")
        self.check("check-reader-contracts.py", ok=True)
        paths = self.reader_paths()
        listed = list(paths.git_ls_files("tools/"))
        self.assertNotIn(Path(directory), listed)
        self.assertIn(Path("tools/reader-common/shared.js"), listed)
        self.assertNotIn(Path(directory), list(paths.changed_files(self.base, "tools/")))
        self.assertEqual(paths.verify_repo_path(directory + "/shared.js"),
                         Path(directory + "/shared.js"))

    def test_connection_headers_require_exact_framing_scope(self):
        server = self.repo / "tools/flow-reader/flow_reader/server"
        server.mkdir(parents=True)
        header = 'self.send_header("Connection", "close")'
        cases = [
            ("home.py", header),
            ("native_reader.py", header),
            ("native_pages.py", header),
            ("state.py", header),
            ("http.py", header),
            ("routing.py", header),
            ("preview_proxy.py", "class PreviewProxy:\n    def other(self):\n        " + header),
            ("http.py", "def send_transport_headers(h):\n    def nested():\n        " + header),
            ("http.py", "class Handler:\n    def event_headers(self):\n        " + header),
            ("home.py", 'headers = {"Connection": "upgrade"}'),
            ("http.py", 'def do_POST(self):\n    self.send_header("Connection", policy)'),
        ]
        for method in ("do_GET", "do_POST", "respond", "native_events"):
            cases.append(("http.py", f"def handler_for():\n    class Handler:\n        def {method}(self):\n            {header}"))
        for function in ("handler_for_reader", "dispatch"):
            cases.append(("routing.py", f"def {function}():\n    {header}"))
        for method in ("serve", "websocket"):
            cases.append(("preview_proxy.py", f"class PreviewProxy:\n    def {method}(self):\n        {header}"))
        cases.append(("preview_proxy.py", f"class PreviewHTML:\n    def http(self):\n        {header}"))
        for name, source in cases:
            with self.subTest(name=name, source=source):
                path = server / name
                path.write_text(source)
                errors = self.check("check-reader-contracts.py", ok=False)
                self.assertIn(f"{name}:", errors)
                self.assertIn("Connection header policy outside designated framing owners", errors)
                path.unlink()

    def test_keep_alive_is_forbidden_even_in_framing_owners(self):
        server = self.repo / "tools/flow-reader/flow_reader/server"
        server.mkdir(parents=True)
        cases = {
            "http.py": 'def send_transport_headers(h):\n    h.send_header("Connection", "keep-alive")',
            "routing.py": 'def redirect(h):\n    headers = {"Connection": "keep-alive"}',
            "preview_proxy.py": 'headers = [("CONNECTION", "KEEP-ALIVE")]',
        }
        for name, source in cases.items():
            with self.subTest(name=name):
                path = server / name
                path.write_text(source)
                self.assertIn("Connection header policy", self.check("check-reader-contracts.py", ok=False))
                path.unlink()

    def test_framing_owners_require_literal_close(self):
        server = self.repo / "tools/flow-reader/flow_reader/server"
        server.mkdir(parents=True)
        cases = {
            "http.py": 'def send_transport_headers(h):\n    h.send_header("Connection", policy)',
            "preview_proxy.py": 'headers = [("Connection", "keep-alive, close")]',
            "routing.py": 'def redirect(h):\n    h.send_header("Connection", "upgrade")',
        }
        for name, source in cases.items():
            with self.subTest(name=name):
                path = server / name
                path.write_text(source)
                self.assertIn("Connection header policy",
                              self.check("check-reader-contracts.py", ok=False))
                path.unlink()

    def test_ema_duplicates_within_and_between_runtime_owners(self):
        expr = "rtt = 0.35 * sample + 0.65 * rtt;\n"
        cases = [
            ("tools/flow-reader/web/a.js", "tools/flow-reader/web/b.js"),
            ("tools/flow-reader/terminal/a.mjs", "tools/flow-reader/terminal/b.mjs"),
            ("tools/typst-preview-frontend/src/a.ts", "tools/typst-preview-frontend/src/b.tsx"),
            ("tools/reader-common/a.js", "tools/flow-reader/web/b.js"),
            ("tools/reader-common/a.js", "tools/flow-reader/terminal/b.mjs"),
            ("tools/reader-common/a.js", "tools/typst-preview-frontend/src/b.ts"),
            ("tools/reader-common/a.js", "tools/flow-reader/b.js"),
            ("tools/flow-reader/a.js", "tools/flow-reader/web/b.js"),
            ("tools/flow-reader/a.js", "tools/flow-reader/terminal/b.mjs"),
            ("tools/flow-reader/web/a.js", "tools/flow-reader/web/a.js"),
        ]
        for first, second in cases:
            with self.subTest(first=first, second=second):
                for name in (first, second):
                    path = self.repo / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("a") as output:
                        output.write(expr)
                errors = self.check("check-reader-contracts.py", ok=False)
                self.assertIn("duplicated EMA weights 0.35/0.65:", errors)
                self.assertIn(first, errors)
                self.assertIn(second, errors)
                for name in {first, second}:
                    (self.repo / name).unlink()

    def test_untracked_symlink_is_rejected_before_suffix_filter(self):
        link = self.repo / "tools/flow-reader/linked.txt"
        link.parent.mkdir(parents=True)
        link.symlink_to("../../src/app.py")
        self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))
        paths = self.reader_paths()
        with self.assertRaisesRegex(ValueError, "refusing symlink:"):
            list(paths.changed_files(self.base, "tools/"))
        _git(self.repo, "add", ".")
        self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))

    def test_dirty_retargeted_symlink_is_rejected(self):
        _commit_file(self.repo, "src/other.py", "other = True")
        link = self.commit_link("tools/flow-reader/link.py", "../../src/app.py")
        self.check("check-reader-contracts.py", ok=True)
        link.unlink()
        link.symlink_to("../../src/other.py")
        for staged in (False, True):
            with self.subTest(staged=staged):
                if staged:
                    _git(self.repo, "add", ".")
                self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))
        # Even if the working link matches HEAD, a dirty index must not pass.
        link.unlink()
        link.symlink_to("../../src/app.py")
        self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))

    def test_committed_external_and_dangling_symlinks_are_rejected(self):
        cases = ("../../../outside.py", str(self.repo / "src/app.py"),
                 "../../src/missing.py", "../..", "../../.git/config",
                 "../../src/app.py\n", "..\\..\\src\\app.py")
        for target in cases:
            with self.subTest(target=target):
                name = "tools/flow-reader/link.txt"
                link = self.commit_link(name, target)
                self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))
                link.unlink()
                _git(self.repo, "add", "--", name)
                _git(self.repo, "commit", "-qm", "remove link")
        _commit_file(self.repo, "src/dangling.py", "value = True")
        self.commit_link("tools/flow-reader/link.txt", "../../src/dangling.py")
        (self.repo / "src/dangling.py").unlink()
        self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))

    def test_symlink_target_must_be_tracked_and_each_link_must_be_clean(self):
        target = self.repo / "src/untracked.py"
        target.write_text("value = True")
        self.commit_link("tools/flow-reader/link.txt", "../../src/untracked.py")
        self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))
        _git(self.repo, "add", "src/untracked.py")
        _git(self.repo, "commit", "-qm", "track target")
        self.check("check-reader-contracts.py", ok=True)
        nested = self.commit_link("src/nested", "app.py")
        alias = self.repo / "tools/flow-reader/link.txt"
        alias.unlink()
        alias.symlink_to("../../src/nested")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "link through nested target")
        self.check("check-reader-contracts.py", ok=True)
        nested.unlink()
        nested.symlink_to("untracked.py")
        self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))

    def test_repo_path_rejects_traversal_and_ordinary_files_need_no_git(self):
        paths = self.reader_paths()
        for name in ("/src/app.py", ".", "..", "./src/app.py", "src/../src/app.py",
                     ".git/config", "src/.git/config"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "refusing symlink:"):
                paths.verify_repo_path(name)
        with patch.object(paths.subprocess, "check_output", side_effect=AssertionError("unexpected Git query")):
            self.assertEqual(paths.verify_repo_path("src/app.py"), Path("src/app.py"))
            self.assertEqual(paths.verify_repo_path("src/deleted.py"), Path("src/deleted.py"))
            self.assertEqual(paths.verify_repo_path(".github/workflows/ci.yml"), Path(".github/workflows/ci.yml"))
            self.assertEqual(paths.verify_repo_path(".gitignore"), Path(".gitignore"))

    def test_repo_path_rejects_git_case_variants_invalid_chars_and_symlink_loops(self):
        paths = self.reader_paths()
        for name in ("", ".GIT", ".GIT/config", ".Git/HEAD", "src/.gIt/config",
                     "src/app.py\0", "src/app.py\n", "src/app.py\r", "src\\app.py"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "refusing symlink:"):
                paths.verify_repo_path(name)
        (self.repo / "src/loop").symlink_to("loop")
        (self.repo / "src/a").symlink_to("b")
        (self.repo / "src/b").symlink_to("a")
        for name in ("src/loop", "src/loop/child.py", "src/a/child.py"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "refusing symlink:"):
                paths.verify_repo_path(name)
        self.commit_link("tools/flow-reader/git-case.txt", "../../.GIT/config")
        self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))

    def test_directory_symlink_descendants_validate_physical_git_paths(self):
        _commit_file(self.repo, "src/shared/value.py", "value = True")
        _commit_file(self.repo, "src/shared/other.py", "other = True")
        nested = self.commit_link("src/shared/alias.py", "value.py")
        directory = "tools/flow-reader/web/shared"
        self.commit_link(directory, "../../../src/shared")
        paths = self.reader_paths()
        name = directory + "/alias.py"
        self.assertEqual(paths.verify_repo_path(name, repo_root=self.repo), Path(name))
        self.assertEqual(list(paths.git_ls_files(directory)), [])
        nested.unlink()
        nested.symlink_to("other.py")
        with self.assertRaisesRegex(ValueError, "refusing symlink:"):
            paths.verify_repo_path(name, repo_root=self.repo)

    def test_existing_external_target_is_rejected_through_directory_symlink(self):
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / "external.py"
            target.write_text("value = True")
            # A tracked, existing target must still fail the containment check.
            raw_target = os.path.relpath(outside, self.repo / "src")
            self.commit_link("src/external", raw_target)
            self.commit_link("tools/flow-reader/link.txt", "../../src/external")
            self.assertIn("refusing symlink:", self.check("check-reader-contracts.py", ok=False))

    def test_historical_replay_cleanup_and_keep_on_clone_error(self):
        fake_bin = self.repo / "bin"
        fake_bin.mkdir()
        git = fake_bin / "git"
        git.write_text("#!/bin/sh\nexit 23\n")
        git.chmod(0o755)
        env = {**os.environ, "TMPDIR": str(self.repo), "PATH": str(fake_bin) + ":" + os.environ["PATH"]}
        for args in ([], ["--keep"]):
            result = subprocess.run([RUNNER_ROOT / "scripts/historical-replay.sh", *args],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 23)
            directory = Path(result.stdout.strip().removeprefix("Replay directory: "))
            self.assertEqual(directory.resolve().parent, self.repo.resolve())
            self.assertEqual(directory.exists(), bool(args))
