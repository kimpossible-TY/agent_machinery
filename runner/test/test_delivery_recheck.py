"""No network. Local git refs, real approval driver and worker tests, simulated GitHub and models."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from omb_runner import delivery_recheck as check, deliver, merge_contract as contract
from omb_runner import pr_ownership as own, review_budget_store as budgets, store
import test_deliver_loop as fixtures


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


class DecisionTests(unittest.TestCase):
    def test_successful_quiet_check_is_not_a_missing_suite(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = directory / "runs/worker/logs/policy-preflight-1-0.log"
        path.parent.mkdir(parents=True)
        path.touch()
        row = dict(command="git diff --check", exit_code=0, timed_out=False,
                   log_path=str(path), log_sha256=_hash(b""))
        result = check._suite(None, directory, "worker", row)
        self.assertEqual(result["log_sha256"], _hash(b""))
        self.assertEqual(result["failures"], [])
        for change in (dict(exit_code=1), dict(timed_out=True), dict(log_sha256="f"*64),
                       dict(command="python3 -m unittest"), dict(command="node --test")):
            with self.subTest(change=change), self.assertRaises(contract.Recheck):
                check._suite(None, directory, "worker", dict(row, **change))

    def case(self, message, label="a"):
        return (f"FAIL: test_timed_out (app.Test.test_timed_out) (label='{label}')\n"
                "----------------------------------------------------------------------\n"
                "Traceback (most recent call last):\n  ...\nAssertionError: " + message + "\n")

    def test_decisions_distinguish_expected_timeout_tests_from_internal_deadlines(self):
        def decide(*messages, **opts):
            failures = contract.unittest_failures("".join(self.case(m, i) for i, m in enumerate(messages)), len(messages))
            return contract.preflight_decision([{"failures": failures}], **opts)
        self.assertEqual(contract.preflight_decision([{"failures": []}]), "passed")
        self.assertEqual(decide("1 != 2 : check timed_out message"), "repair")
        self.assertEqual(decide("1 != 2", prior_pass=True), "hold")
        self.assertEqual(decide("'timed_out' != 'ok'", "'timed_out' != 'invalid_output'"), "hold")
        for values, replay in [(["'timed_out' != 'ok'", "1 != 2"], False), (["1 != 2"], True),
                              (["'timed_out' != 'ok'"], True)]:
            with self.assertRaises(contract.Recheck):
                decide(*values, replay=replay)
        for text in ("timed_out", "FAIL: trace\nAssertionError: 'timed_out' != 'ok'",
                     self.case("1 != 2") + "ERROR: test", self.case("1 != 2") * 2):
            with self.assertRaises(contract.Recheck):
                contract.unittest_failures(text, 1)

    def test_identity_includes_target_reviewer_and_complete_command(self):
        target = dict(base="b", head="h", candidate="c", policy="p")
        plan = {"test_commands": ["docker run image@sha256:A"]}
        key = contract.preflight_key(target, plan, "rev")
        for field in target:
            self.assertNotEqual(contract.preflight_key(dict(target, **{field: "changed"}), plan, "rev"), key)
        self.assertNotEqual(contract.preflight_key(target, dict(test_commands=["docker run image@sha256:B"]), "rev"), key)
        self.assertNotEqual(contract.preflight_key(target, plan, "other"), key)

    def test_unverified_output_cannot_authorize_a_repair(self):
        from omb_runner.config import RunnerConfig
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg = RunnerConfig.from_env(state_dir=root, db_path=root/"state.sqlite3")
            log = root/"runs/worker/logs/policy-preflight-1-0.log"
            log.parent.mkdir(parents=True)
            row = dict(log_path=str(log), command="python3 -m unittest", exit_code=1, timed_out=False)
            valid = self.case("1 != 2") + "\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n"
            log.write_text(valid)
            self.assertEqual(check._suite(cfg, root, "worker", row)["tests"], 1)
            for updates in ({"timed_out": True}, {"exit_code": -9}, {"exit_code": True},
                            {"exit_code": 2}, {"command": "unknown"}, {"log_sha256": "0"*64}):
                with self.assertRaises(contract.Recheck):
                    check._suite(cfg, root, "worker", dict(row, **updates))
            for text in ("startup error\n", valid * 2, valid.replace("failures=1", "errors=1"),
                         valid.replace("AssertionError", "RuntimeError"), valid[:-25],
                         valid.replace("failures=1", "failures=1, unknown=2"), valid + "unfinished\n"):
                log.write_text(text)
                with self.assertRaises(contract.Recheck):
                    check._suite(cfg, root, "worker", row)
            log.rename(root/"other")
            log.symlink_to(root/"other")
            with self.assertRaises(contract.Recheck):
                check._suite(cfg, root, "worker", row)


class RecheckTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DeliverLoopTests()
        self.fixture.setUp()
        fixtures.install_test_reviewer(self.fixture)
        self.addCleanup(self.fixture.doCleanups)
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db = self.tmp/"state/runner.sqlite3"
        self.scope = own.Scope(777, 14)
        self.run = "preflight-resume"
        gh = self.gh = fixtures.FakeGitHubFixture(self.tmp)
        self.succeed = self.tmp/"fixture-now-ready"
        self.model = self.tmp/"mock-model-env"
        test = gh.seed/"test_app.py"
        test.write_text("from pathlib import Path\nimport unittest\n\nclass Cases(unittest.TestCase):\n"
                        "    def test_launch(self):\n"
                        "        for label in ('valid', 'no-parent', 'error-launch-part'):\n"
                        "            with self.subTest(label=label):\n"
                        f"                value = 'ok' if Path({str(self.succeed)!r}).exists() else 'timed_out'\n"
                        "                self.assertEqual(value, 'ok')\n")
        fixtures._git(gh.seed, "add", "test_app.py")
        fixtures._git(gh.seed, "commit", "-qm", "exercise a simulated deadline")
        fixtures._git(gh.seed, "push", "-q", "origin", "feature/pr14:refs/heads/feature/pr14")
        mode = self.tmp/"mode"
        mode.write_text("{}")
        mock = fixtures._write_exec(self.tmp/"mock-model", fixtures._mock_codex_script(mode, self.model))
        self.enterContext(patch.dict(os.environ, OMB_CODEX_BIN=mock))
        self.enterContext(patch.object(deliver, "github_api", side_effect=gh.fake_github_api))
        cat, readiness = fixtures._write_catalog(self.tmp/"catalog.json")
        self.args = ["--pr", "14", "--github-repo", gh.repository, "--origin-url", str(gh.bare),
                     "--catalog", str(cat), "--readiness", str(readiness), "--max-retries", "2",
                     "--authorize", "--no-publish-status"]
        self.session = "test-controller"

    def call(self, command, *opts, rc=0):
        code, data = self.fixture._run_cli(["--db", str(self.db), "--state-dir", str(self.db.parent), command,
                                            "--run-id", self.run, "--owner-session", self.session, *opts])
        self.assertEqual(code, rc, data)
        return data

    def row(self):
        with closing(store.connect(self.db)) as db:
            return store.load_run(db, self.run)

    def ledger(self):
        with own._transaction() as db:
            row = own._read(db, self.scope.key)
            return budgets.get_budget(db, scope=budgets.SqliteScope("777", 14), run_id=row["run_key"])

    def stop_request(self, *, ack=False):
        # Simulate only the older admission decision. The CLI, worker, owner and stop
        # are real; no test acknowledges a live PR or executes a repair.
        original = own.Owner._consent

        def controller():
            for _ in range(300):
                view = self.scope.inspect()
                if view.get("request"):
                    self.request = view["request"]
                    if ack:
                        self.scope.control("ack", generation=view["generation"], session=self.session, request_id=self.request["id"])
                    self.scope.control("stop", generation=view["generation"])
                    return
                time.sleep(0.01)
            raise AssertionError("missing repair request")

        def stop_on_request(owner, op):
            with ThreadPoolExecutor(max_workers=1) as pool:
                stopped = pool.submit(controller)
                try:
                    original(owner, op)
                finally:
                    stopped.result()
        return patch.object(own.Owner, "_consent", stop_on_request)

    def legacy(self, *, ack=False):
        with patch.object(check, "assess", return_value=False), patch.object(check, "check_repair"), \
                self.stop_request(ack=ack):
            self.call("deliver", *self.args, rc=2)
        row = self.row()
        self.assertEqual(row["state"], "FIX_LOOP")
        self.assertIsNone(row["owner_pid"])
        self.assertEqual(self.scope.inspect()["state"], "stopped")
        c = row["context"]
        self.review = c["trusted_review_id"]
        self.log = Path(c["gate_summary"]["checks"]["verification"][0]["log_path"])
        self.adopt = ["--authorize", "--park", "--takeover", "1", "--expected-base", row["base_sha"],
                      "--expected-head", self.gh.head_sha(), "--expected-candidate", row["current_sha"],
                      "--recheck-request", self.request["id"], "--expected-review-sha256",
                      self.request["detail"]["review_sha256"], "--expected-note-sha256", _hash(b""),
                      "--expected-log-sha256", _hash(self.log.read_bytes())]
        self.budget = self.ledger()
        self.assertEqual(self.budget.pr_remaining, 2)
        self.assertFalse(self.model.exists())

    def assert_clean(self):
        self.assertEqual(self.ledger(), self.budget)
        self.assertFalse(self.gh.statuses or self.gh.merged_calls)
        self.assertEqual(self.row()["retry_count"], 0)
        self.assertFalse(any(e["event"] in ("admitted", "sending", "confirmed") for e in
                             self.scope.inspect(history=True)["history"]))

    def test_known_hold_does_not_request_repair_and_repeat_failure_blocks(self):
        held = self.call("deliver", *self.args, rc=11)
        self.assertEqual(held["pause_reason"], check.REASON)
        self.budget = self.ledger()
        self.assertFalse(self.scope.inspect().get("request"))
        self.call("approve", "--run-now", rc=2)
        self.call("approve", "--confirm-recheck", "wrong", "--run-now", rc=2)
        self.call("approve", "--confirm-recheck", held["merge_review"]["trusted_review_id"], "--note", "change", rc=2)
        result = self.call("approve", "--confirm-recheck", held["merge_review"]["trusted_review_id"], "--run-now", rc=1)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertFalse(self.model.exists())
        self.assert_clean()
        self.assertEqual([e["event"] for e in self.scope.inspect(history=True)["history"]].count(
            "preflight_recheck_started"), 1)

    def test_legacy_recovery_restores_same_run_and_fresh_worker_once(self):
        self.legacy()
        out = self.call("adopt-verification", *self.adopt, rc=11)
        self.assertEqual(out["pause_reason"], check.REASON)
        self.assertEqual(self.scope.inspect()["generation"], 2)
        self.call("adopt-verification", *self.adopt, rc=2)
        self.assertFalse(self.model.exists())
        self.assert_clean()
        self.succeed.touch()
        result = self.call("approve", "--confirm-recheck", self.review, "--run-now")
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(result["run_id"], self.run)
        self.assertNotEqual(result["merge_review"]["trusted_review_id"], self.review)
        self.assertEqual(result["completed_preflight_recheck"]["source"], self.review)
        self.assertEqual(self.row()["context"]["past_delivery_checks"][-1]["trusted_review_id"], self.review)
        self.assert_clean()


    def test_handoff_crashes_on_either_side_replay_only_the_same_intent(self):
        self.legacy()
        real = store.commit_step
        for after in (False, True):
            def interrupted(*a, **kw):
                if after:
                    real(*a, **kw)
                raise InterruptedError("handoff crash")

            with patch.object(store, "commit_step", side_effect=interrupted):
                self.call("adopt-verification", *self.adopt, rc=2)
            self.assertEqual(self.row()["state"], "PAUSED_APPROVAL" if after else "FIX_LOOP")
            self.assertEqual(self.scope.inspect()["generation"], 1)
            with self.assertRaisesRegex(own.OwnershipError, "interrupted recheck"):
                with self.scope.claim("another", run_key="other", takeover=1, detached=True):
                    self.fail("another state DB overtook the handoff")
            self.call("adopt-verification", *self.adopt, "--expected-review-sha256", "a"*64, rc=2)
            self.assert_clean()
        self.call("adopt-verification", *self.adopt, rc=11)
        self.assertEqual(self.scope.inspect()["generation"], 2)
        with closing(store.connect(self.db)) as db:
            events = store.list_transition_events(db, self.run)
        self.assertEqual(sum(e["reason"] == check.REASON for e in events), 1)
        self.assert_clean()

    def test_mutation_stale_request_unsettled_publication_and_dirty_tree_prevent_adoption(self):
        self.legacy()
        for flag, value in [("--takeover", "2"), ("--expected-base", "f"*40), ("--expected-head", "f"*40),
                            ("--expected-candidate", "f"*40), ("--expected-note-sha256", "f"*64),
                            ("--expected-review-sha256", "f"*64), ("--recheck-request", "a"*32),
                            ("--expected-log-sha256", "b"*64)]:
            args = list(self.adopt)
            args[args.index(flag)+1] = value
            self.call("adopt-verification", *args, rc=2)
        data = self.log.read_bytes()
        self.log.write_bytes(data + b"\n")
        self.call("adopt-verification", *self.adopt, rc=2)
        self.log.write_bytes(data)
        dirty = Path(self.row()["repo_root"])/"changed.py"
        dirty.write_text("# local change\n")
        self.call("adopt-verification", *self.adopt, rc=2)
        self.assertTrue(dirty.exists())
        dirty.unlink()
        with own._transaction() as db:
            db.execute("INSERT INTO publications VALUES(?,?,?,1,NULL,0)", (self.scope.key, "x", "{}"))
        self.call("adopt-verification", *self.adopt, rc=2)
        with own._transaction() as db:
            db.execute("DELETE FROM publications WHERE scope=?", (self.scope.key,))
        self.gh.advance_main()
        self.call("adopt-verification", *self.adopt, rc=2)
        self.assertEqual(self.scope.inspect()["generation"], 1)
        self.assertEqual(self.row()["state"], "FIX_LOOP")
        self.assert_clean()

    def test_acknowledgement_just_before_stop_is_not_recoverable(self):
        self.legacy(ack=True)
        self.call("adopt-verification", *self.adopt, rc=2)
        self.assertEqual(self.scope.inspect()["generation"], 1)
        self.assert_clean()

    def test_reserved_repair_cannot_be_reclassified(self):
        self.legacy()
        info = self.request["detail"]
        with own._transaction() as db:
            key = own._read(db, self.scope.key)["run_key"]
            budgets.reserve(db, scope=budgets.SqliteScope("777", 14), run_id=key, request_id=key+"-1",
                            pr_request_id=info["pr_request_id"], base_sha=info["base"], head_sha=info["head"],
                            policy_id=info["policy_sha256"], authorized=True)
        self.budget = self.ledger()
        self.assertEqual(self.budget.pr_remaining, 1)
        self.call("adopt-verification", *self.adopt, rc=2)
        self.assertEqual(self.row()["state"], "FIX_LOOP")
        self.assert_clean()

    def test_changed_review_and_duplicate_owner_cannot_start_another_worker(self):
        self.legacy()
        original = self.row()["context"]
        held = self.call("adopt-verification", *self.adopt, rc=11)
        with self.assertRaises(own.OwnershipError):
            self.scope.control("ack", generation=original["delivery_generation"], session=self.session,
                               request_id=self.request["id"])
        self.call("approve", "--confirm-recheck", self.review)
        saved = self.row()
        self.assertEqual(saved["state"], "DELIVER_SYNC")
        ctx = deepcopy(saved["context"])
        ctx["trusted_review_id"] = "a"*32
        preview = original["trusted_preview"]
        revision = original["trusted_runner_sha"]
        with own._transaction() as db:
            key = own._read(db, self.scope.key)["run_key"]
        with self.scope.claim(self.run, run_key=key, session=self.session, resume=3):
            altered = deepcopy(preview)
            altered["verification_plan"]["test_commands"] = ["other plan"]
            with self.assertRaises(contract.Recheck):
                check.before_worker(ctx, altered, revision, resuming=False)
            altered = deepcopy(preview)
            altered["merge_candidate"]["comparison_sha256"] = "b"*64
            with self.assertRaises(contract.Recheck):
                check.before_worker(ctx, altered, revision, resuming=False)
            check.before_worker(ctx, preview, revision, resuming=False)
            with self.assertRaises(contract.Recheck):
                check.before_worker(ctx, preview, revision, resuming=False)
            check.before_worker(ctx, preview, revision, resuming=True)
            ctx["trusted_review_id"] = "b"*32
            with self.assertRaises(contract.Recheck):
                check.before_worker(ctx, preview, revision, resuming=True)
        with self.scope.claim("other", run_key="different-db", session=self.session):
            with self.assertRaises(contract.Recheck):
                check.before_worker(original, preview, revision, resuming=False)
        self.assertEqual(held["pending_preflight_recheck"]["review"], self.review)
        self.assertFalse(self.model.exists())
        self.assertFalse(self.gh.statuses)

    def test_log_change_between_parking_and_confirmation(self):
        out = self.call("deliver", *self.args, rc=11)
        self.assertEqual(out["pause_reason"], check.REASON)
        c = self.row()["context"]
        self.assertEqual(c["preflight_decision"]["decision"], "hold")
        self.assertTrue(all(f["kind"] == "deadline" for f in c["preflight_decision"]["suites"][0]["failures"]))
        # Revalidation between parking and approval must read the original bytes.
        log = Path(c["gate_summary"]["checks"]["verification"][0]["log_path"])
        log.write_bytes(log.read_bytes().replace(b"'timed_out'", b"'other'"))
        self.call("approve", "--run-now", "--confirm-recheck", c["trusted_review_id"], rc=2)
        self.assertEqual(self.row()["state"], "PAUSED_APPROVAL")
        self.assertFalse(self.model.exists())


    def test_source_changed_after_deferred_approval_prevents_review(self):
        held = self.call("deliver", *self.args, rc=11)
        ctx = self.row()["context"]
        self.budget = self.ledger()
        self.call("approve", "--confirm-recheck", held["merge_review"]["trusted_review_id"])
        self.succeed.touch()
        Path(ctx["gate_summary"]["checks"]["verification"][0]["log_path"]).write_text("replaced")
        with patch.object(deliver, "sync_candidate", side_effect=AssertionError("unexpected resync")):
            self.call("resume", rc=1)
        self.assertEqual(self.row()["state"], "BLOCKED")
        self.assertFalse(self.model.exists())
        self.assert_clean()

    def ordinary_mismatch(self):
        path = self.gh.seed/"test_app.py"
        path.write_text(path.read_text().replace("'timed_out'", "'wrong_value'"))
        fixtures._git(self.gh.seed, "add", "test_app.py")
        fixtures._git(self.gh.seed, "commit", "-qm", "ordinary assertion failure")
        fixtures._git(self.gh.seed, "push", "-q", "origin", "feature/pr14:refs/heads/feature/pr14")

    def test_ordinary_failure_requests_a_repair_but_does_not_debit_before_ack(self):
        self.ordinary_mismatch()
        with self.stop_request():
            self.call("deliver", *self.args, rc=2)
        self.assertEqual(self.request["action"], "repair")
        self.assertEqual(self.row()["context"]["preflight_decision"]["decision"], "repair")
        self.assertFalse(self.model.exists())
        self.budget = self.ledger()
        self.assertEqual(self.budget.pr_remaining, 2)
        self.assert_clean()

    def test_prior_verified_pass_holds_an_ordinary_assertion_across_run_ids(self):
        self.ordinary_mismatch()
        self.succeed.touch()
        self.call("deliver", *self.args)
        self.succeed.unlink()
        self.model.unlink()
        self.run = "second-delivery"
        held = self.call("deliver", *self.args, rc=11)
        self.assertEqual(held["pause_reason"], check.REASON)
        self.assertTrue(held["preflight_decision"]["earlier_pass"])
        self.assertFalse(self.model.exists())
        self.assertIsNone(self.scope.inspect()["request"])

    def test_passing_recheck_only_offers_repair_from_the_fresh_review(self):
        self.legacy()
        self.call("adopt-verification", *self.adopt, rc=11)
        old = self.request
        self.succeed.touch()
        (self.tmp/"mode").write_text(json.dumps({"fail_until_fixed": True}))
        with self.stop_request():
            self.call("approve", "--confirm-recheck", self.review, "--run-now", rc=2)
        ctx = self.row()["context"]
        self.assertEqual(self.row()["state"], "FIX_LOOP")
        self.assertNotEqual(self.request["id"], old["id"])
        self.assertNotEqual(self.request["detail"]["review_sha256"], old["detail"]["review_sha256"])
        self.assertEqual(ctx["completed_preflight_recheck"]["source"], self.review)
        self.assertEqual(ctx["verification_results"]["code-reviewer"]["verdict"], "fail")
        self.assertEqual(ctx["trusted_result"]["gate_summary"]["checks"]["verification"][0]["exit_code"], 0)
        self.assertFalse(any(f["gate"] == "verification" for f in ctx["fix_feedback"]["failures"]))
        check.check_repair(self.row(), None, self.request["detail"])
        fresh = Path(ctx["trusted_result"]["gate_summary"]["checks"]["verification"][0]["log_path"])
        fresh.write_bytes(fresh.read_bytes() + b"changed")
        with self.assertRaises(contract.Recheck):
            check.check_repair(self.row(), None, self.request["detail"])
        self.assertTrue(self.model.exists())
        self.assert_clean()
