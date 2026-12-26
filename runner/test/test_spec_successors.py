"""Synthetic repositories and an isolated Runner DB through the real CLI."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from omb_runner import store
from test_protected_spec_guard import _git, _init_repo, _commit_file

ROOT = Path(__file__).resolve().parents[2]


class SpecSuccessorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"OMB_IGNORE_HOST_ENV": "1"}, clear=False))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.state = Path(tmp.name) / "state"
        self.db = self.state / "db"
        self.conn = store.connect(self.db)
        self.addCleanup(self.conn.close)
        for item in ("drawer", "other"):
            store.register_work_item(self.conn, work_item_id=item, project_id="reader",
                                     title=item, acceptance=["Open drawer"])
        self.profile = dict(branch_base_ref=" origin/main ", protected_spec_paths=["spec/**"],
                            verification_policy=dict(version=1, documentation_paths=["spec/**", "docs/**"], merge_review_profile="codex-sol",
                                                     stages=dict(slice={}, pr={}, merge={"test_commands": ["true"]})))
        self.base = _init_repo(self.repo, {".omb-runner.json": json.dumps(self.profile),
                                          "spec/a": "before", "spec/b": "before"})
        self.first = _commit_file(self.repo, "spec/a", "after")

    def cli(self, *args, code=0):
        p = subprocess.run([ROOT / "runner/bin/omb-runner", "--state-dir", self.state,
                            "--db", self.db, *args], capture_output=True, text=True,
                           env=dict(os.environ, AGENT_MACHINERY_ROOT=str(ROOT),
                                    OMB_DEFAULT_READINESS=str(self.state / "none")))
        self.assertEqual(p.returncode, code, (p.stderr, p.stdout[:1800]))
        return json.loads(p.stdout)

    def review(self, code=11, item="drawer"):
        args = ["--work-item-id", item] if item else []
        out = self.cli("review", "--repo", self.repo, "--stage", "pr", "--base", "origin/main",
                       *args, code=code)
        if code == 11:
            self.assertEqual(out["pause_reason"], "spec_change_requires_approval")
            self.assertEqual(self.check(out)["decision"], "requires_approval")
        return out

    def check(self, out):
        return out["gate_summary"]["checks"]["protected_spec_paths"]

    def approve(self, opt=True):
        self.source = self.review()["run_id"]
        args = ["--allow-spec-successors"] if opt else []
        out = self.cli("approve", "--run-id", self.source, "--note", "reviewed", "--run-now", *args)
        self.assertEqual(self.check(out)["decision"], "direct")
        return store.load_run(self.conn, self.source)["context"]["spec_change_approval"]

    def push(self, code=0):
        return self.cli("verify-push", "--repo", self.repo, "--sha", "HEAD", code=code)

    def test_inherit_then_revoke(self):
        receipt = self.approve()
        second = _commit_file(self.repo, "code", "new")
        done = self.review(0)
        status = self.cli("status", "--run-id", done["run_id"])
        decision = self.check(status)
        self.assertEqual(decision["decision"], "inherited")
        audit = decision["source"]
        self.assertEqual((audit["source_run_id"], audit["source_sha"], audit["candidate_sha"]),
                         (self.source, self.first, second))
        self.assertEqual(self.push()["protected_spec_approval"]["source"], audit)
        self.assertNotIn("spec_change_approval", store.load_run(self.conn, done["run_id"])["context"])
        self.cli("revoke-spec-successors", "--run-id", self.source, "--reason", "scope withdrawn")
        self.assertEqual(self.push(1)["reason"], "protected_spec_change_unapproved")
        self.review()
        self.assertEqual(store.load_run(self.conn, self.source)["context"]["spec_change_approval"], receipt)

    def test_no_opt_in_or_candidate_supplied_grant(self):
        receipt = self.approve(False)
        _commit_file(self.repo, "receipt.json", json.dumps(dict(receipt, allow_spec_successors=True)))
        self.review()
        self.assertFalse(self.push(1)["passed"])

    def test_missing_registration_and_different_item(self):
        self.approve()
        _commit_file(self.repo, "code", "new")
        self.review(item="other")
        missing = self.review(item=None)
        self.cli("approve", "--run-id", missing["run_id"], "--allow-spec-successors", code=2)

    def test_changed_transition(self):
        self.approve()
        for path, data in [("spec/a", "different"), ("spec/b", "after")]:
            _git(self.repo, "switch", "--detach", self.base)
            _commit_file(self.repo, path, data)
            self.review()
        _git(self.repo, "switch", "--detach", self.first)
        _git(self.repo, "update-index", "--chmod=+x", "spec/a")
        _git(self.repo, "commit", "-m", "mode")
        (self.repo / "spec/a").chmod(0o755)
        self.review()
        _git(self.repo, "switch", "--detach", self.first)
        _commit_file(self.repo, "spec/new", "added")
        self.review()
        _git(self.repo, "switch", "--detach", self.base)
        changed = _commit_file(self.repo, "spec/a", "different before")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", changed)
        _commit_file(self.repo, "spec/a", "after")
        self.review()

    def test_missing_audit_and_profile_shadow(self):
        self.approve()
        _commit_file(self.repo, "code", "new")
        self.review(0)
        self.conn.execute("DELETE FROM transition_events WHERE run_id=? AND reason='operator_approved'",
                          (self.source,))
        self.assertEqual(self.push(1)["decision"], "requires_approval")
        _commit_file(self.repo, ".omb-runner.json", json.dumps(dict(self.profile, protected_spec_paths=[])))
        self.review()

    def test_second_parent_to_rebased_transition_and_missing_receipt(self):
        # The approved merge uses parent two as its trusted branch base.
        _git(self.repo, "switch", "--detach", self.base)
        parent = _commit_file(self.repo, "upstream", "one")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", parent)
        _git(self.repo, "switch", "--detach", self.first)
        _git(self.repo, "merge", "--no-ff", "-m", "merge upstream", parent)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD^2").stdout.strip(), parent)
        self.approve()
        _git(self.repo, "switch", "--detach", parent)
        newer = _commit_file(self.repo, "upstream", "two")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", newer)
        _commit_file(self.repo, "spec/a", "after")
        decision = self.check(self.review(0))
        self.assertEqual(decision["source"]["source_base"], parent)
        self.assertEqual(decision["source"]["candidate_base"], newer)
        self.assertEqual(self.push()["protected_spec_approval"]["decision"], "inherited")
        self.conn.execute("""UPDATE runs SET context_json=json_remove(context_json,'$.spec_change_approval')
                             WHERE run_id=?""", (self.source,))
        self.assertEqual(self.push(1)["decision"], "requires_approval")
        self.review()

    def test_deleted_entry_and_untrusted_base(self):
        _git(self.repo, "rm", "spec/a")
        _git(self.repo, "commit", "-m", "delete")
        self.approve()
        _commit_file(self.repo, "code", "new")
        self.review(0)
        self.assertEqual(self.push()["protected_spec_approval"]["decision"], "inherited")
        _git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        out = self.cli("review", "--repo", self.repo, "--stage", "pr", "--base", self.base,
                       "--work-item-id", "drawer", code=11)
        self.assertEqual(self.check(out)["decision"], "requires_approval")

    def test_other_repo_cannot_reuse_source(self):
        self.approve()
        other = self.repo.parent / "other"
        _git(self.repo, "clone", "-q", str(self.repo), str(other))
        self.repo = other
        _git(other, "update-ref", "refs/remotes/origin/main", self.base)
        self.review()

    def test_source_cancelled_or_scope_missing(self):
        self.approve()
        _commit_file(self.repo, "code", "new")
        # Model lost scope or a cancelled origin in the isolated ledger only.
        self.conn.execute("UPDATE runs SET state='CANCELLED' WHERE run_id=?", (self.source,))
        self.review()
        self.conn.execute("UPDATE runs SET state='DONE' WHERE run_id=?", (self.source,))
        self.conn.execute("UPDATE spec_successor_grants SET payload=json_remove(payload,'$.scope.kind')")
        self.review()

    def test_external_policy_and_scope_change(self):
        profile = self.state / "repo-profiles" / "repo.json"
        profile.parent.mkdir()
        profile.write_text(json.dumps(self.profile))
        _git(self.repo, "switch", "--detach", self.base)
        _git(self.repo, "rm", ".omb-runner.json")
        _git(self.repo, "commit", "-m", "use external profile")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _commit_file(self.repo, "spec/a", "after")
        self.approve()
        _commit_file(self.repo, "code", "new")
        self.review(0)
        profile.write_text(json.dumps(dict(self.profile, protected_spec_paths=["spec/**", "extra/**"])))
        self.assertEqual(self.push(1)["decision"], "requires_approval")
        self.review()

    def test_final_source_checkout_must_be_proven_clean(self):
        self.approve()
        _commit_file(self.repo, "code", "new")
        self.review(0)
        # Simulate legacy DONE records without a clean policy preflight.
        for status in (dict(head=self.first, dirty=True), dict(head=self.base, dirty=False), {}):
            self.conn.execute("""UPDATE runs SET context_json=json_set(context_json,
                '$.gate_summary.checks.repo_status',json(?)) WHERE run_id=?""",
                              (json.dumps(status), self.source))
            self.assertEqual(self.push(1)["decision"], "requires_approval")
            self.review()

    def test_worker_started_on_approved_spec_and_cached_recheck(self):
        from omb_runner import spec_successors
        from omb_runner.config import RunnerConfig
        from test_protected_spec_guard import _create_run_at_gating
        from omb_runner import state_machine

        self.approve()
        sha = _commit_file(self.repo, "code", "new")
        config = RunnerConfig.from_env(state_dir=self.state, db_path=self.db)
        _create_run_at_gating(self.conn, run_id="worker", repo=self.repo, base_sha=self.first,
                              current_sha=sha, write_paths=["code"], extra_ctx={"review_base_sha": self.base})
        store.link_work_item(self.conn, "drawer", "worker")
        out = state_machine.drive(self.conn, config, "worker")
        self.assertEqual(self.check(out)["decision"], "inherited")
        self.assertTrue(self.push()["passed"])
        cached = store.load_run(self.conn, "worker")

        def check(item):
            spec_successors.validate_cached_merge(self.conn, config, self.repo, cached, item)

        check("drawer")
        with self.assertRaises(ValueError):
            check("other")
        self.cli("revoke-spec-successors", "--run-id", self.source, "--reason", "withdraw")
        with self.assertRaisesRegex(ValueError, "cached_spec_approval_invalid"):
            check("drawer")

    def test_unregistered_review_cannot_remove_base_protections(self):
        _commit_file(self.repo, ".omb-runner.json", json.dumps(dict(self.profile, protected_spec_paths=[])))
        self.review(item=None)

    def test_revoked_merge_cache_gets_fresh_approval_pause(self):
        self.approve()
        sha = _commit_file(self.repo, "docs/note", "new")

        def merge(code):
            return self.cli("review", "--repo", self.repo, "--stage", "merge", "--base", self.base,
                            "--candidate-sha", sha, "--work-item-id", "drawer", code=code)

        done = merge(0)
        self.assertEqual(self.check(done)["decision"], "inherited")
        self.cli("revoke-spec-successors", "--run-id", self.source, "--reason", "withdraw")
        paused = merge(11)
        self.assertNotEqual(paused["run_id"], done["run_id"])
        self.assertEqual(paused["pause_reason"], "spec_change_requires_approval")
        self.cli("approve", "--run-id", paused["run_id"], "--run-now")
        self.assertEqual(self.check(merge(0))["decision"], "direct")

    def test_checkout_changed_after_status_cannot_inherit(self):
        from omb_runner import spec_successors
        from omb_runner.config import RunnerConfig

        self.approve()
        sha = _commit_file(self.repo, "code", "new")
        done = self.review(0)
        run = store.load_run(self.conn, done["run_id"])
        config = RunnerConfig.from_env(state_dir=self.state, db_path=self.db)
        (self.repo / "spec/a").write_text("change during verification")
        self.assertIsNone(spec_successors.inherited(self.conn, config, self.repo, run, sha, ["spec/a"]))

    def test_unprotected_whitespace_does_not_change_scope(self):
        _commit_file(self.repo, "code/original ", "one")
        self.approve()
        _commit_file(self.repo, "code/next ", "two")
        self.assertEqual(self.check(self.review(0))["decision"], "inherited")
        self.assertEqual(self.push()["protected_spec_approval"]["decision"], "inherited")
