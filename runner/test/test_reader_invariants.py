import json
import os
from unittest.mock import patch
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_repo_profiles_and_push_gate import _commit_file, _git, _init_git_repo
from omb_runner.config import RUNNER_ROOT


class ReaderInvariants(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.base = _init_git_repo(self.repo)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def check(self, script, *args, ok):
        result = subprocess.run([sys.executable, "-B", RUNNER_ROOT / "scripts" / script, *args],
                                cwd=self.repo, capture_output=True, text=True)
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

    def test_missing_findings_ledger_policy(self):
        for policy, ok in (("warn", True), ("pass", True), ("block", False)):
            with patch.dict(os.environ, {"OMB_MISSING_LEDGER": policy}):
                message = self.check("check-findings.py", ok=ok)
                self.assertIn("missing findings ledger: .omb/open-findings.json", message)
                self.assertEqual("OMB_WARNING" in message, policy == "warn")
                self.assertNotIn("Traceback", message)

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
