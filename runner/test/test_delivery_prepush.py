"""Local bare Git repository, real policy checks, simulated GitHub/model. No network."""
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from omb_runner import deliver, delivery_owner, delivery_prepush as pre, pr_ownership as own
from omb_runner import merge_contract, pr_publication as pub, repo_profile, store, trusted_review
from omb_runner.config import RunnerConfig
import test_deliver_loop as fixtures
from merge_evidence_fixture import packet


class RepairScopeTests(unittest.TestCase):
    def test_repair_of_an_original_control_file_needs_a_new_approval(self):
        tree = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        fixtures._git(tree, "init", "-q")
        fixtures._git(tree, "config", "user.name", "Fixture")
        fixtures._git(tree, "config", "user.email", "fixture@example.invalid")
        controls = ["runner/src/omb_runner/deliver.py", ".github/workflows/check.yml"]
        for path in controls:
            (tree / path).parent.mkdir(parents=True, exist_ok=True)

        def revision(label, files):
            for path in files:
                (tree / path).write_text(label)
            fixtures._git(tree, "add", ".")
            fixtures._git(tree, "commit", "-qm", label)
            return fixtures._git(tree, "rev-parse", "HEAD")

        base = revision("base", controls)
        before = revision("pull", controls)
        after = revision("repair", controls[:1])
        target = dict(base=base, before=before, after=after)
        policy = json.loads((Path(__file__).resolve().parents[2] / ".omb-runner.json").read_text())["verification_policy"]
        with patch.object(pre, "_target", return_value=(tree, {}, policy, target)), \
                patch.object(pre.spec_successors, "guard_profile", return_value={}):
            _, result, _ = pre._obligations(None, None, {}, {"initial_pr_changed_paths": controls}, None)
        self.assertEqual(result["paths"], sorted(controls))
        self.assertEqual(result["required"]["control_plane"]["paths"], controls[:1])
        self.assertEqual(result["required"]["control_plane"]["sha"], after)


class PrepushTests(unittest.TestCase):
    def setUp(self):
        self.runner = fixtures.DeliverLoopTests()
        self.runner.setUp()
        fixtures.install_test_reviewer(self.runner)
        self.addCleanup(self.runner.doCleanups)
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.tmp / "state/runner.sqlite3"
        self.opts = ["--db", str(self.db), "--state-dir", str(self.db.parent)]
        self.scope = own.Scope(777, 14)

    def start(self, *, spec=False, authorized=True, max_retries=1, check_only=False, expected=11, partial=False, no_fix=False):
        gh = self.gh = fixtures.FakeGitHubFixture(
            self.tmp, profile_extra={"protected_spec_paths": ["app.py"]} if spec else None)
        self.head = gh.head_sha()
        cat, readiness = fixtures._write_catalog(self.tmp / "catalog.json")
        mode = self.tmp / "mode.json"
        mode.write_text(json.dumps(dict(fail_until_fixed=not check_only, touch_control_plane=True, partial_review=partial)))
        model = fixtures._write_exec(self.tmp / "model", fixtures._mock_codex_script(mode, self.tmp / "env"))
        self.enterContext(patch.dict(os.environ, OMB_CODEX_BIN=model))
        self.enterContext(patch.object(deliver, "github_api", side_effect=gh.fake_github_api))
        self.push = self.enterContext(patch.object(
            deliver, "_push_commit_to_pr_branch", wraps=deliver._push_commit_to_pr_branch))
        self.run_id = "delivery-test"
        self.start_args = [*self.opts, "deliver", "--run-id", self.run_id, "--pr", "14",
                           "--github-repo", gh.repository, "--origin-url", str(gh.bare),
                           "--catalog", str(cat), "--readiness", str(readiness),
                           "--max-retries", str(max_retries), "--detached"]
        if no_fix:
            self.start_args.append("--no-fix")
        code, out = self.runner._run_cli([*self.start_args, *(["--authorize"] if authorized else [])])
        self.assertEqual(code, expected, out)
        self.assertEqual(self.gh.head_sha(), self.head)
        return out

    def call(self, command, *opts, expected=0):
        rc, out = self.runner._run_cli([*self.opts, command, "--run-id", self.run_id, *opts])
        self.assertEqual(rc, expected, out)
        return out

    def row(self):
        with closing(store.connect(self.db)) as conn:
            return store.load_run(conn, self.run_id)

    def replace(self, command, *opts, expected=0):
        view = self.scope.inspect()
        self.assertEqual(view["state"], "stopped")
        return self.call(command, "--takeover", str(view["generation"]), "--detached", *opts, expected=expected)

    def test_resume_reconciled_candidate_only_publishes_missing_head(self):
        post = pub.publish_status

        def stop_after_candidate(*args, **kwargs):
            post(*args, **kwargs)
            raise own.OwnershipError("interrupted after first status")

        with patch.object(pub, "publish_status", side_effect=stop_after_candidate):
            self.start(check_only=True, expected=2)
        run = self.row()
        view = self.scope.inspect()
        self.assertEqual(run["state"], "DELIVER_PUBLISH")
        self.assertEqual([s["sha"] for s in self.gh.statuses], [run["current_sha"]])
        self.replace("resume", expected=2)
        self.gh.statuses[0]["creator"] = {"login": "owner"}
        self.scope.reconcile_pair(view["generation"], view["publication"]["first_op"]["id"],
                                  lambda op: pub.observe_effect(self.scope, op, self.gh.fake_github_api))
        with patch.object(self.gh, "_compute_merge_sha", return_value="e"*40):
            self.replace("resume", expected=2)
        self.assertEqual(self.scope.inspect()["generation"], view["generation"])
        self.assertEqual(len(self.gh.statuses), 1)
        result = self.replace("resume")
        self.assertEqual(result["state"], "DONE")
        self.assertEqual([s["sha"] for s in self.gh.statuses], [run["current_sha"], self.head])
        self.assertEqual(self.row()["retry_count"], run["retry_count"])
        self.assertEqual(self.row()["context"]["trusted_review_id"], run["context"]["trusted_review_id"])
        self.push.assert_not_called()

    def _stop_before_publication_commit(self):
        commit = store.commit_step

        def interrupt(*args, **kwargs):
            if kwargs.get("reason") == "deliver_published":
                raise InterruptedError("both status receipts saved, run still at DELIVER_PUBLISH")
            return commit(*args, **kwargs)

        with patch.object(store, "commit_step", side_effect=interrupt):
            self.start(check_only=True, expected=2)
        run, owner = self.row(), self.scope.inspect()
        self.assertEqual(run["state"], "DELIVER_PUBLISH")
        self.assertEqual(owner["state"], "stopped")
        self.assertEqual([s["sha"] for s in self.gh.statuses], [run["current_sha"], self.head])
        pair = owner["publication"]
        self.assertEqual([pair["candidate_status"], pair["head_status"]], [s["id"] for s in self.gh.statuses])
        return run, owner

    def test_takeover_after_both_statuses_rechecks_the_pair_without_reposting(self):
        run, owner = self._stop_before_publication_commit()
        statuses = deepcopy(self.gh.statuses)
        with patch.object(self.gh, "_compute_merge_sha", return_value="e" * 40):
            self.replace("resume", expected=2)
        self.assertEqual(self.scope.inspect()["generation"], owner["generation"])
        with self.assertRaises(own.OwnershipError):
            with self.scope.claim(self.run_id, run_key=delivery_owner.run_identity(
                    RunnerConfig.from_env(state_dir=self.db.parent, db_path=self.db), self.run_id),
                    detached=True, takeover=owner["generation"], partial_review="f" * 64):
                self.fail("mismatched review accepted")
        result = self.replace("resume")
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(self.gh.statuses, statuses)
        self.assertEqual(self.scope.inspect()["publication"], owner["publication"])
        self.assertEqual(self.row()["context"]["trusted_review_id"], run["context"]["trusted_review_id"])
        self.assertEqual(result["retry_count"], 0)
        self.push.assert_not_called()

    def test_takeover_refuses_superseded_head_status_without_reposting(self):
        self._stop_before_publication_commit()
        self.gh.statuses.append({**self.gh.statuses[-1], "id": 901})
        statuses = deepcopy(self.gh.statuses)
        refused = self.replace("resume", expected=2)
        self.assertIn("previously published status changed", refused["error"])
        self.assertEqual(self.row()["state"], "DELIVER_PUBLISH")
        self.assertEqual(self.gh.statuses, statuses)
        self.push.assert_not_called()

    def test_approval_before_and_after_commit_can_be_reentered_without_double_debit(self):
        self.start(spec=True)
        commit = store.commit_step

        def interrupt(*args, **kwargs):
            if kwargs["reason"] == "operator_approved":
                raise InterruptedError("before commit")
            return commit(*args, **kwargs)

        with patch.object(store, "commit_step", side_effect=interrupt):
            self.call("approve", "--run-now", expected=2)
        self.assertEqual(self.row()["state"], "PAUSED_APPROVAL")
        self.assertFalse(self.row()["context"].get("prepush_approval_history"))
        grant = self.replace("approve", "--approval-kind", "protected_spec")
        self.assertEqual(grant["state"], "DELIVER_PREPUSH")
        self.assertEqual(len(self.row()["context"]["prepush_approval_history"]), 1)
        self.assertEqual(self.call("resume", expected=11)["pending_prepush"]["missing"], ["control_plane"])
        self.assertFalse(self.push.called)
        self.call("approve")
        self.assertEqual(self.gh.head_sha(), self.head)
        candidate = self.call("resume", expected=11)
        self.assertEqual(candidate["pause_reason"], "spec_change_requires_approval")
        self.assertEqual(self.push.call_count, 1)
        self.assertNotEqual(self.gh.head_sha(), self.head)
        self.assertFalse(self.gh.statuses)
        self.assertIn(self.run_id, candidate["question"])
        self.assertEqual(self.call("approve", "--run-now")["state"], "DONE")
        self.assertEqual(self.row()["retry_count"], 1)
        self.assertEqual(len(self.gh.statuses), 2)

    def test_lost_transport_result_requires_reconciliation_and_skips_second_push(self):
        self.start()
        real_git = deliver.authenticated_git

        def lose(*args, **kw):
            result = real_git(*args, **kw)
            if args[1] == "push":
                raise TimeoutError("lost response")
            return result

        with patch.object(deliver, "authenticated_git", side_effect=lose):
            self.call("approve", "--run-now", expected=2)
        pending = self.scope.inspect()
        self.assertEqual(self.row()["state"], "DELIVER_PREPUSH")
        self.assertEqual(pending["pending"]["action"], "push")
        self.assertNotEqual(self.gh.head_sha(), self.head)
        self.replace("resume", expected=2)
        self.assertEqual(self.push.call_count, 1)

        def observe(endpoint, *args):
            response = self.gh.fake_github_api(endpoint, *args)
            if "head" in response:
                response["head"]["repo"]["id"] = 777
            return response

        self.scope.reconcile(pending["generation"], pending["pending"]["id"],
                             lambda op: pub.observe_effect(self.scope, op, observe))
        self.assertEqual(self.replace("resume")["state"], "DONE")
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.row()["retry_count"], 1)

    def test_old_generation_never_sends_after_stop_during_checks(self):
        self.start()
        real = pre.check

        def halt(*args):
            receipt = real(*args)
            self.scope.control("stop", generation=receipt["generation"])
            return receipt

        with patch.object(pre, "check", side_effect=halt):
            self.call("approve", "--run-now", expected=2)
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertFalse(self.push.called)
        with patch.object(pre, "check", wraps=real) as checks:
            self.assertEqual(self.replace("resume")["state"], "DONE")
            self.assertEqual(checks.call_count, 1)
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.row()["retry_count"], 1)

    def test_commit_moved_after_consent(self):
        self.start(max_retries=2)
        self.call("approve")
        tree = Path(self.row()["repo_root"])
        fixtures._git(tree, "-c", "user.name=Fixture", "-c", "user.email=f@example.test",
                      "commit", "--allow-empty", "-qm", "other proposal")
        self.assertEqual(self.call("resume", expected=1)["state"], "BLOCKED")
        self.assertEqual(self.row()["retry_count"], 1)
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertFalse(self.push.called)

    def test_base_moved_after_consent(self):
        self.start(max_retries=2)
        self.call("approve")
        self.gh.advance_main()
        self.assertEqual(self.call("resume", expected=1)["state"], "BLOCKED")
        self.assertEqual(self.row()["retry_count"], 1)
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertFalse(self.push.called)

    def test_timeout_after_approval_never_spends_second_credit(self):
        self.start(max_retries=2)

        def timeout(cmd, **kw):
            Path(kw["log_path"]).write_text("timeout")
            return 124, True
        with patch.object(pre, "_run_command", side_effect=timeout):
            paused = self.call("approve", "--run-now", expected=11)
            self.assertEqual(paused["pause_reason"], "prepush_checks_incomplete")
        self.assertEqual(self.row()["retry_count"], 1)
        self.assertFalse(self.push.called)
        self.assertFalse(self.gh.statuses)
        self.assertEqual(self.call("approve", "--run-now")["state"], "DONE")
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.row()["retry_count"], 1)
        self.assertEqual(len(self.row()["context"]["prepush_approval_history"]), 1)

    def test_legacy_pause_grants_only_displayed_item_and_new_plan_is_complete(self):
        self.start(spec=True)
        row = self.row()
        ctx = deepcopy(row["context"])
        ctx["pending_approval_step"] = "DELIVER_PUSH"
        ctx.pop("pending_prepush")
        ctx.pop("pending_spec_approval")
        config = SimpleNamespace(state_dir=self.db.parent)
        with closing(store.connect(self.db)) as conn:
            with self.assertRaises(pre.Recheck):
                pre.approve(conn, config, row, ctx, "protected_spec", None, 2000)
            pre.approve(conn, config, row, ctx, None, "legacy", 2000)
            plan = pre.plan(conn, config, row, ctx)
            self.assertEqual(plan["missing"], ["protected_spec"])
            self.assertEqual(set(plan["approvals"]), {"control_plane"})
            self.assertFalse(self.push.called)

    def test_legacy_approval_through_cli_cannot_skip_the_second_guard(self):
        self.start(spec=True)
        ctx = self.row()["context"]
        ctx["pending_approval_step"] = "DELIVER_PUSH"
        del ctx["pending_prepush"], ctx["pending_spec_approval"]
        with closing(store.connect(self.db)) as conn, conn:
            conn.execute("UPDATE runs SET context_json=? WHERE run_id=?", (json.dumps(ctx), self.run_id))
        next_step = self.call("approve", "--run-now", expected=11)
        self.assertEqual(next_step["pending_prepush"]["missing"], ["protected_spec"])
        self.assertFalse(self.push.called or self.gh.statuses)
        self.assertEqual(self.gh.head_sha(), self.head)

    def test_partial_review_repairs_only_corroborated_findings_and_requires_fresh_success(self):
        actual = delivery_owner.authorize_repair
        admissions = []

        def admit(run, owner, **kwargs):
            ctx = run["context"]
            self.assertEqual(ctx["trusted_outcome"], "repair_only")
            for state in ("repair_only", "failure", "success"):
                with self.assertRaises(merge_contract.Recheck):
                    trusted_review.receipt(ctx, state)
            feedback = ctx["fix_feedback"]
            self.assertEqual(feedback["failures"][0]["findings"],
                             ["BLOCKER: app.py:2 | value() returns the wrong constant"])
            self.assertEqual(feedback["unverified_items"], ["integration suite requires a writable temp directory"])
            self.assertIn("additional uncorroborated issue", str(ctx["gate_summary"]["failures"]))
            admissions.append(deepcopy(ctx["repair_only"]))
            return actual(run, owner, **kwargs)

        with patch.object(delivery_owner, "authorize_repair", side_effect=admit):
            paused = self.start(partial=True)
        self.assertEqual(paused["pause_reason"], "control_plane_change_requires_approval")
        self.assertEqual(len(admissions), 1)
        self.assertFalse(self.gh.statuses or self.push.called)
        self.assertEqual(paused["repair_only_history"], admissions)
        result = self.call("approve", "--run-now")
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(result["retry_count"], 1)
        self.assertEqual(result["repair_only_history"], admissions)
        self.assertNotEqual(result["current_sha"], admissions[0]["target"]["candidate"])
        self.assertNotEqual(result["merge_review"]["trusted_review_id"], admissions[0]["review"])
        self.assertEqual(result["merge_review"]["trusted_outcome"], "success")
        self.assertEqual(len(self.gh.statuses), 2)

    def test_partial_review_rechecks_evidence_after_consent_before_charging(self):
        consent = own.Owner._consent

        def change_log(owner, operation):
            self.assertEqual(operation["action"], "repair")
            self.assertTrue(operation["detail"]["repair_only"])
            consent(owner, operation)
            log, = self.db.parent.rglob("policy-preflight-1-0.log")
            log.write_bytes(log.read_bytes() + b"\n")

        with patch.object(own.Owner, "_consent", change_log):
            out = self.start(partial=True, expected=2)
        self.assertIn("repair-only evidence", out["error"])
        self.assertFalse(self.push.called or self.gh.statuses)
        self.assertEqual(self.row()["retry_count"], 0)
        with own._transaction() as db:
            self.assertFalse(db.execute("SELECT 1 FROM review_budget_reservations").fetchone())

    def test_partial_review_without_budget_cannot_publish_failure(self):
        self.assertEqual(self.start(partial=True, max_retries=0, expected=1)["state"], "BLOCKED")
        self.assertFalse(self.push.called or self.gh.statuses)
        self.assertEqual(self.row()["retry_count"], 0)

    def test_partial_review_respects_no_fix(self):
        self.assertEqual(self.start(partial=True, no_fix=True, expected=1)["state"], "BLOCKED")
        self.assertEqual(self.row()["context"]["trusted_error"], "incomplete_merge_evidence")
        self.assertFalse(self.push.called or self.gh.statuses)
        self.assertEqual(self.row()["retry_count"], 0)

    def test_stale_trusted_role_blocks_after_one_review_without_debit_or_publication(self):
        commit = store.commit_step
        reviews = []

        def change_scope(*args, **kwargs):
            if kwargs["reason"] == "trusted_merge_review":
                reviews.append(kwargs["reason"])
                self.assertEqual(len(reviews), 1, "a stale review must not be relaunched")
                ctx = kwargs["context"]
                results = deepcopy(ctx["verification_results"])
                role = next(iter(results))
                results[role]["verifier_scope"] = "0" * 64
                ctx["verification_results"] = results
                # The worker agrees with its own gate. Its task scope alone
                # differs from the host's independently reconstructed task.
                worker = ctx["trusted_result"]
                worker["verification_results"] = deepcopy(results)
                worker["gate_summary"]["checks"]["verifying"][role] = deepcopy(results[role])
            return commit(*args, **kwargs)

        with patch.object(store, "commit_step", side_effect=change_scope):
            self.assertEqual(self.start(check_only=True, expected=1)["state"], "BLOCKED")
        self.assertEqual(len(reviews), 1)
        self.assertEqual(self.row()["retry_count"], 0)
        with closing(store.connect(self.db)) as conn:
            events = store.list_transition_events(conn, self.run_id)
        self.assertEqual(events[-1]["reason"], "trusted_verifier_scope_changed")
        self.assertFalse(self.push.called or self.gh.statuses)

    def test_stopped_review_can_be_parked_without_remote_effect_and_resynced(self):
        self.start(authorized=False, check_only=True)
        with patch.object(trusted_review, "verify", side_effect=InterruptedError("stopped")):
            self.call("approve", "--run-now", "--owner-session", "test-controller", expected=2)
        row = self.row()
        self.assertEqual(row["state"], "VERIFYING")
        ctx = row["context"]
        stop = ctx["delivery_interruption"]
        self.assertEqual(stop["stage"], "VERIFYING")
        self.assertEqual(stop["generation"], ctx["delivery_generation"])
        self.assertEqual((stop["state"], stop["remaining_groups"], stop["completed"]),
                         ("stopped", 0, False))
        self.assertEqual(self.call("status")["delivery_interruption"], stop)
        self.assertFalse(ctx["deliver_branch_created"])
        self.assertFalse(os.path.lexists(ctx["deliver_branch_worktree"]))
        opts = ["--expected-head", self.head, "--expected-base", self.gh.base_sha(),
                "--expected-candidate", row["current_sha"], "--authorize", "--park"]
        parked = self.replace("adopt-verification", *opts, expected=11)
        self.assertEqual(parked["pause_reason"], "delivery_parked")
        self.assertFalse(self.gh.statuses)
        self.assertFalse(self.push.called)
        saved = self.row()["context"]
        self.assertEqual(len(saved["past_delivery_checks"]), 1)
        self.assertNotIn("delivery_interruption", saved)
        self.assertEqual(saved["delivery_interruptions"], [stop])
        self.assertEqual(self.call("approve", "--run-now")["state"], "DONE")
        self.assertEqual(self.row()["retry_count"], 0)

    def _stop_initial(self):
        self.start(authorized=False, max_retries=1)
        with patch.object(trusted_review, "verify", side_effect=InterruptedError("stop before repair")):
            self.call("approve", "--run-now", "--detached", "--note", "four obligations", expected=2)
        row = self.row()
        self.assertEqual(row["state"], "VERIFYING")
        self.assertFalse(row["context"]["deliver_branch_created"])
        self.assertFalse(os.path.lexists(row["context"]["deliver_branch_worktree"]))
        return row, ["--expected-head", self.head, "--expected-base", self.gh.base_sha(),
                     "--expected-candidate", row["current_sha"], "--authorize", "--park"]

    def test_old_initial_checkpoint_keeps_note_budget_and_interruptions_across_two_adoptions(self):
        row, opts = self._stop_initial()
        ctx = row["context"]
        del ctx["deliver_branch_created"]
        with closing(store.connect(self.db)) as conn:
            store.commit_step(conn, self.run_id, next_state="VERIFYING", context=ctx,
                              now=1000, reason="fixture_legacy")
        self.replace("adopt-verification", *opts, expected=11)
        with patch.object(trusted_review, "verify", side_effect=InterruptedError("second stop")):
            self.call("approve", "--run-now", expected=2)
        self.replace("adopt-verification", *opts, expected=11)
        parked = self.row()
        self.assertEqual(parked["context"]["human_note"], "four obligations")
        self.assertEqual(len(parked["context"]["delivery_interruptions"]), 2)
        self.assertEqual(len(parked["context"]["past_delivery_checks"]), 2)
        self.assertEqual((parked["retry_count"], parked["max_retries"]), (0, 1))
        self.assertFalse(os.path.lexists(ctx["deliver_branch_worktree"]))
        self.assertFalse(self.push.called or self.gh.statuses)

    def test_initial_adoption_requires_consistent_paths_history_and_no_pending_work(self):
        row, opts = self._stop_initial()
        config = RunnerConfig.from_env(state_dir=self.db.parent, db_path=self.db)
        ctx = row["context"]
        branch = Path(ctx["deliver_branch_worktree"])
        candidate = Path(ctx["deliver_candidate_worktree"])
        with closing(store.connect(self.db)) as conn:
            def check(**changes):
                changed = dict(row, context={**ctx, **changes})
                return delivery_owner._adoption_trees(conn, config, changed, Path(ctx["deliver_objects_dir"]))
            self.assertFalse(check())
            for overrides in ({"deliver_branch_created": True}, {"deliver_branch_created": None},
                              {"deliver_branch_worktree": str(self.tmp)}, {"deliver_candidate_worktree": str(branch)},
                              {"prepush_receipt": {}}, {"base_resync_count": 1}, {"fix_routing": []}):
                with self.subTest(overrides=overrides), self.assertRaises(own.OwnershipError):
                    check(**overrides)
            for steps in ([], [*store.list_step_attempts(conn, self.run_id), {"step_name":"exec"}],
                          [{"step_name":"deliver_sync", "status":"ok", "exit_code":0, "result":{}}]):
                with patch.object(store, "list_step_attempts", return_value=steps), self.assertRaises(own.OwnershipError):
                    check()
            with patch.object(store, "list_transition_events", return_value=[]), self.assertRaises(own.OwnershipError):
                check()
            for field in ("deliver_pending_push_sha", "deliver_pending_base_merge_sha",
                          "deliver_unpushed_fix_sha", "deliver_sync_proposal"):
                with patch.object(store, "load_run", return_value=dict(row, context={**ctx, field: self.head})):
                    with self.assertRaisesRegex(own.OwnershipError, "not a stopped"):
                        delivery_owner.adopt_verification(conn, config, self.run_id, expected_base=self.gh.base_sha(),
                            expected_head=self.head, expected_candidate=row["current_sha"], authorize=True)
        for target in (candidate, self.tmp/"missing"):
            branch.symlink_to(target)
            self.replace("adopt-verification", *opts, expected=2)
            self.assertTrue(branch.is_symlink())
            branch.unlink()
        (candidate/"unexpected").write_text("dirty")
        self.replace("adopt-verification", *opts, expected=2)
        (candidate/"unexpected").unlink()
        self.assertEqual(row, self.row())
        self.replace("adopt-verification", *opts, expected=11)
        self.assertFalse(self.push.called or self.gh.statuses)

    def test_materialized_branch_must_remain_registered_clean_and_at_exact_commit(self):
        row, opts = self._stop_initial()
        ctx = row["context"]
        objects = Path(ctx["deliver_objects_dir"])
        branch = deliver.ensure_branch_worktree(self.db.parent, self.run_id, objects, self.head)
        backup = branch.with_name("moved")
        # A registered checkout which disappeared must never count as a fresh run.
        branch.rename(backup)
        self.replace("adopt-verification", *opts, expected=2)
        backup.rename(branch)
        self.replace("adopt-verification", *opts, expected=2)
        ctx["deliver_branch_created"] = True
        with closing(store.connect(self.db)) as conn:
            store.commit_step(conn, self.run_id, next_state="VERIFYING", context=ctx,
                              now=1000, reason="fixture_materialized")
        (branch/"unexpected").write_text("dirty")
        self.replace("adopt-verification", *opts, expected=2)
        (branch/"unexpected").unlink()
        deliver.clean_git(branch, "checkout", "--detach", row["current_sha"])
        self.replace("adopt-verification", *opts, expected=2)
        deliver.clean_git(branch, "checkout", "--detach", self.head)
        self.replace("adopt-verification", *opts, expected=11)
        self.assertTrue(self.row()["context"]["deliver_branch_created"])
        self.assertFalse(self.push.called or self.gh.statuses)

    def test_adoption_rejects_changed_remote_without_resync_or_charge(self):
        row, opts = self._stop_initial()
        self.gh.advance_main()
        result = self.replace("adopt-verification", *opts, expected=2)
        self.assertIn("moved", result["error"])
        self.assertEqual(self.row(), row)
        self.assertEqual(self.scope.inspect()["state"], "stopped")
        self.assertFalse(self.push.called or self.gh.statuses)

    def test_managed_prepush_honors_required_branch_review(self):
        source = fixtures.FakeGitHubFixture(self.tmp)
        profile = {"require_branch_review_on_push": True}
        policy = json.loads((Path(__file__).resolve().parents[2] / ".omb-runner.json").read_text())["verification_policy"]
        target = dict(base=source.base_sha(), before=source.base_sha(), after=source.head_sha())
        with patch.object(pre, "_target", return_value=(source.seed, profile, policy, target)), \
                patch.object(pre.spec_successors, "guard_profile", return_value={}), \
                self.assertRaisesRegex(pre.Recheck, "branch_review_required_before_push"):
            pre.plan(None, None, {}, {})

    def test_managed_prepush_binds_only_a_matching_clean_branch_review(self):
        config = RunnerConfig.from_env(state_dir=self.db.parent, db_path=self.db)
        source = fixtures.FakeGitHubFixture(self.tmp)
        profile = {"require_branch_review_on_push": True}
        policy = json.loads((Path(__file__).resolve().parents[2] / ".omb-runner.json").read_text())["verification_policy"]
        base, head = source.base_sha(), source.head_sha()
        target = dict(base=base, before=base, after=head)
        run = dict(repo_root=str(source.seed), run_id="proposal")
        conn = self.enterContext(closing(store.connect(self.db)))

        def record(rid, *, repo=source.seed, dirty=False, reviewed_base=base,
                   reviewed_head=head, current=head, verdict="pass", strategy="code-review-deep"):
            context = dict(
                review_only=True, review_base_sha=base,
                verification_specs=[dict(role="code-reviewer", strategy=strategy)],
                verification_results={"code-reviewer": dict(
                    role="code-reviewer", checked_sha=reviewed_head,
                    verdict=verdict, review_base_sha=reviewed_base)},
                gate_summary=dict(passed=True, checks=dict(repo_status=dict(dirty=dirty, head=current))))
            store.create_run(conn, run_id=rid, plan_id="plan", task_id="t", repo_root=str(repo),
                             base_sha=base, context=context, now=100)
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING", "GATING", "DONE"):
                store.commit_step(conn, rid, next_state=state, reason="fixture",
                                  current_sha=current, context=context, now=110)

        with patch.object(pre, "_target", return_value=(source.seed, profile, policy, target)), \
                patch.object(pre.spec_successors, "guard_profile", return_value={}):
            for name, fields in (("other", dict(repo=self.tmp)), ("dirty", dict(dirty=True)),
                                 ("stale", dict(current=base)), ("partial", dict(reviewed_base=head)),
                                 ("wrong", dict(reviewed_head=base)), ("shallow", dict(strategy="standard")),
                                 ("refused", dict(verdict="fail"))):
                record(name, **fields)
                with self.subTest(case=name), self.assertRaisesRegex(pre.Recheck, "branch_review_required"):
                    pre.plan(conn, config, run, {})
            record("all-reviewed")
            decision = pre.plan(conn, config, run, {})
            self.assertEqual(decision["branch_review"]["run_id"], "all-reviewed")
            self.assertEqual(decision["branch_review"]["base"], base)
            self.assertEqual(decision["branch_review"]["head"], head)
            self.assertEqual(pre.plan(conn, config, run, {}), decision)
            conn.execute("UPDATE runs SET state='BLOCKED' WHERE run_id='all-reviewed'")
            with self.assertRaisesRegex(pre.Recheck, "branch_review_required"):
                pre.plan(conn, config, run, {})

    def test_managed_prepush_passes_the_trusted_missing_ledger_policy(self):
        config = RunnerConfig.from_env(state_dir=self.db.parent, db_path=self.db)
        source = fixtures.FakeGitHubFixture(self.tmp)
        profile = dict(missing_ledger="block", invariant_rules=[
            dict(name="ledger", when_paths=["app.py"], commands=['test "$OMB_MISSING_LEDGER" = block'],
                 scope="push", enforcement="block")])
        policy = json.loads((Path(__file__).resolve().parents[2] / ".omb-runner.json").read_text())["verification_policy"]
        target = dict(base=source.base_sha(), before=source.base_sha(), after=source.head_sha())
        run = dict(repo_root=str(source.seed), run_id="ledger")
        with patch.object(pre, "_target", return_value=(source.seed, profile, policy, target)), \
                patch.object(pre.spec_successors, "guard_profile", return_value={}):
            decision = pre.plan(None, config, run, {})
        with self.scope.claim("ledger", run_key="test", detached=True):
            out = pre.check(config, run, decision, 1)
            self.assertEqual(len(out["invariants"]), 1)
            self.assertTrue(out["passed"], out["failures"])

    def test_invariants_companions_and_log_bytes_are_all_required(self):
        config = RunnerConfig.from_env(state_dir=self.db.parent, db_path=self.db)
        commands = ["echo passed"]
        rules = [dict(name=scope, when_paths=["app.py"], commands=commands, scope=scope)
                 for scope in ("push", "gating", "both")]
        companion = dict(name="tests", when_paths=["app.py"], require_any_paths=["test_*.py"], scope="push")
        profile = dict(invariant_rules=rules, companion_path_rules=[companion])
        paths = ["app.py"]
        decision = dict(missing=[], target={"base": "b"*40}, commands=commands,
                        companions=pre._all_rules(repo_profile.evaluate_companion_path_rules, profile, paths),
                        rules=pre._all_rules(repo_profile.match_invariant_rules, profile, paths))
        self.assertEqual(len(decision["rules"]), 3)
        self.assertEqual(len(decision["companions"]), 1)
        source = fixtures.FakeGitHubFixture(self.tmp)
        decision["target"].update(base=source.base_sha(), after=source.head_sha())
        run = dict(repo_root=str(source.seed), run_id="test")
        with self.scope.claim("test", run_key="test", detached=True):
            failed = pre.check(config, run, decision, 1)
            self.assertFalse(failed["passed"])
            self.assertEqual(failed["failures"][0]["gate"], "companion_paths")
            decision["companions"] = pre._all_rules(repo_profile.evaluate_companion_path_rules,
                                                   profile, paths + ["test_app.py"])
            ok = pre.check(config, run, decision, 2)
            pre.validate(ok, decision)
            self.assertEqual(len(ok["invariants"]), 3)
            with patch.dict(ok, invariants=ok["invariants"][:2]), self.assertRaises(pre.Recheck):
                pre.validate(ok, decision)
            Path(ok["tests"][0]["log_path"]).write_text("changed")
            with self.assertRaises(pre.Recheck):
                pre.validate(ok, decision)

    def test_ambiguous_process_exit_is_not_a_repair_admission(self):
        for code in (2, 124, 127, -15, True):
            with self.assertRaises(pre.IncompleteCheck):
                pre._assert_decided(dict(command="tool", exit_code=code, timed_out=False))
        pre._assert_decided(dict(command='git diff --check "$OMB_DIFF_BASE"', exit_code=2, timed_out=False))

    def test_exhausted_budget_survives_new_run_database(self):
        old = dict(authorized=True, retry_count=4, max_retries=4, context={"deliver_mode": True})
        with self.scope.claim("old", run_key="old-db", detached=True) as owner:
            self.assertTrue(delivery_owner.budget(old, owner).exhausted)
        new = dict(old, retry_count=0, max_retries=7)
        with self.scope.claim("new", run_key="new-db", detached=True) as owner:
            self.assertEqual(delivery_owner.budget(new, owner).pr_remaining, 0)
            self.assertFalse(delivery_owner.can_repair(new))

    def test_last_credit_reserved_once_across_dbs(self):
        ctx = dict(deliver_mode=True, deliver_current_head_sha="a"*40, deliver_unpushed_fix_sha="c"*40,
                   deliver_repository="owner/repo", deliver_owner="owner", deliver_pr=14, deliver_base_ref="main",
                   deliver_head_ref="pr", merge_candidate={"policy_sha256": "d"*64})
        saved = dict(run_id="old", authorized=True, retry_count=4, max_retries=5, context=ctx, base_sha="b"*40)
        pull = {"head": {"sha": "a"*40, "ref": "pr"}}
        self.enterContext(patch.object(deliver, "_resolve_pr_snapshot", return_value=(pull, "b"*40)))
        with self.scope.claim("old", run_key="db1", detached=True) as owner:
            self.assertTrue(delivery_owner.can_repair(saved))
            delivery_owner.authorize_repair(saved, owner)
            self.assertFalse(delivery_owner.can_repair(saved))
        new = dict(saved, run_id="new", retry_count=0)
        with self.scope.claim("new", run_key="db2", detached=True) as owner:
            self.assertFalse(delivery_owner.can_repair(new))
            with self.assertRaises(own.OwnershipError):
                delivery_owner.authorize_repair(new, owner)
            self.assertEqual(delivery_owner.budget(new, owner).pr_remaining, 0)


class VerifiedMergeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, OMB_VM_CAPACITY="0", OMB_RUNNER_REMOTE_WORKER="0"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "owner"
        self.enterContext(patch.object(own, "root", return_value=root))
        self.scope = own.Scope(123, 28)
        self.c = SimpleNamespace(base="a"*40, head="b"*40, merge="c"*40)
        self.args = SimpleNamespace(pr=28, after_pr=47, expected_base=self.c.base, expected_head=self.c.head,
                                    expected_candidate=self.c.merge, owner_session=None, authorize=True,
                                    detached=True, takeover=None)
        self.owner = pub.PROJECT.split("/")[0]
        self.statuses, self.put = [], []
        self.jobs = ["candidate", "unittest (ubuntu-latest)", "unittest (macos-latest)"]
        self.required_checks = [dict(context=pub.CONTEXT)]
        self.ci_base = self.c.base
        self.after = True
        self.bypass = []
        self.live = self.c.head
        self.enterContext(patch.object(deliver, "github_api", side_effect=self.github))
        target = dict(base=self.c.base, head=self.c.head, candidate=self.c.merge)
        preview, result = packet(self.c, "d"*64)
        receipt = merge_contract.Receipt.issue(0, result, preview, **target, policy="d"*64)
        with self.scope.claim("deliver", run_key="db1", detached=True):
            pub.bind_review(receipt, **target, state="success")
            for sha in (self.c.merge, self.c.head):
                pub.publish_status(pub.PROJECT, 28, sha=sha, state="success", **target,
                                   validate=lambda: None, github=self.github)

    def github(self, endpoint, *args):
        repo = "repos/" + pub.PROJECT
        ref = dict(full_name=pub.PROJECT, id=123)
        login = dict(login=self.owner)
        ok = dict(status="completed", conclusion="success", head_sha=self.ci_base)
        if endpoint == repo:
            return ref
        if endpoint == "user":
            return login
        if endpoint == repo + "/pulls/47":
            return dict(merged=self.after, base=dict(ref="main"))
        if endpoint == repo + "/pulls/28":
            return dict(state="open", draft=False, user=login, mergeable=True, merge_commit_sha=self.c.merge,
                        head=dict(repo=ref, sha=self.live, ref="feature/test"), base=dict(repo=ref, sha=self.c.base, ref="main"))
        if endpoint == repo + "/git/ref/heads/main":
            return dict(object=dict(sha=self.c.base))
        if endpoint.startswith(repo + "/statuses/"):
            row = dict(a.split("=", 1) for a in args if "=" in a)
            row.update(sha=endpoint.split("/")[-1], id=len(self.statuses)+1,
                       created_at="2026-12-29T23:00:00Z", creator=login)
            self.statuses.append(row)
            return row
        if endpoint.startswith(repo + "/commits/"):
            return [r for r in self.statuses if r["sha"] in endpoint]
        if endpoint.startswith(repo + "/actions/workflows/runner-test.yml/"):
            return dict(workflow_runs=[dict(id=77, run_attempt=2, display_title="runner-test final head "+self.c.head,
                                           created_at="2026-12-29T23:00:01Z", actor=login, event="status", **ok)])
        if endpoint == repo + "/actions/runs/77/attempts/2/jobs?per_page=100":
            return dict(jobs=[dict(name=name, **ok) for name in self.jobs])
        if endpoint == repo + "/rules/branches/main":
            return [dict(type="required_status_checks", ruleset_id=5, parameters=dict(
                strict_required_status_checks_policy=True, required_status_checks=self.required_checks))]
        if endpoint == repo + "/rulesets/5":
            return dict(enforcement="active", target="branch", bypass_actors=self.bypass)
        if endpoint == repo + "/pulls/28/merge":
            self.put.append(args)
            return dict(merged=True, sha="e"*40)
        self.fail(endpoint)

    def test_persisted_evidence_and_both_os_checks_required_for_exact_head(self):
        self.assertTrue(delivery_owner.merge_verified(self.args)["merged"])
        self.assertEqual(len(self.put), 1)
        self.assertIn("sha=" + self.c.head, self.put[0])
        self.assertIn("PUT", self.put[0])

    def test_repository_actions_rule_keeps_both_statuses_candidate_and_current_ci(self):
        self.required_checks = [dict(context="unittest (ubuntu-latest)", integration_id=15368)]
        for key, value in [("ci_base", "9"*40), ("jobs", self.jobs[1:]), ("jobs", self.jobs[:2]),
                           ("statuses", self.statuses[:1]), ("statuses", self.statuses[1:]),
                           ("bypass", [1])]:
            with self.subTest(key=key), patch.object(self, key, value):
                with self.assertRaises(own.OwnershipError):
                    delivery_owner.merge_verified(self.args)
                self.assertFalse(self.put)
                self.args.takeover = self.scope.inspect()["generation"]
        self.assertTrue(delivery_owner.merge_verified(self.args)["merged"])
        self.assertEqual(len(self.put), 1)
        self.assertIn("sha=" + self.c.head, self.put[0])

    def test_moved_head_predecessor_status_replacement_or_one_os_is_insufficient(self):
        for name, value in (("live", "f"*40), ("after", False), ("jobs", self.jobs[:2]), ("bypass", [1]),
                            ("statuses", [self.statuses[0], dict(self.statuses[1], id=9)])):
            with self.subTest(name=name), patch.object(self, name, value):
                with self.assertRaises(own.OwnershipError):
                    delivery_owner.merge_verified(self.args)
                self.assertFalse(self.put)
                self.args.takeover = self.scope.inspect()["generation"]
