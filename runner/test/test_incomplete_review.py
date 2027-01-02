"""Real CLI, permission boundary, supervisor, subprocess deadline and isolated Git fixtures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from omb_runner import (delivery_owner, delivery_recheck as rr, delivery_supplement, incomplete_review as timeout,
                        merge_contract as contract, pr_ownership as po, review_budget_store as funds, store)
import test_delivery_recheck as rechecks
import test_deliver_loop as fixtures


@contextmanager
def protected_reviews(db):
    """Inspection must not leave read-only sidecars behind for adoption."""
    workers = list((db.parent / "deliver").rglob("review.sqlite3"))
    assert workers
    modes = {p: p.stat().st_mode & 0o777 for p in [db, *workers]}

    def sidecars():
        return {p: p.stat().st_mode for src in modes
                for p in src.parent.glob(src.name + "-*")}

    before = sidecars()
    try:
        for path in modes:
            path.chmod(0o400)
        yield
        assert sidecars() == before
    finally:
        for path, mode in modes.items():
            path.chmod(mode)


class TimeoutTests(unittest.TestCase):
    # Reuse the real CLI and temporary GitHub transport. Only the test worker's
    # default is shortened so the subprocess actually hits its own deadline.
    setUp = rechecks.RecheckTests.setUp
    call = rechecks.RecheckTests.call
    row = rechecks.RecheckTests.row
    ledger = rechecks.RecheckTests.ledger

    def prepare(self, credits, no_fix=False):
        src = self.gh.seed / "test_app.py"
        src.write_text("from pathlib import Path\nimport time, unittest\n"
                       "class Cases(unittest.TestCase):\n"
                       "    def test_launch(self):\n"
                       f"        if not Path({str(self.succeed)!r}).exists():\n"
                       "            print('started', flush=True)\n"
                       "            time.sleep(45)\n")
        fixtures._git(self.gh.seed, "add", "test_app.py")
        fixtures._git(self.gh.seed, "commit", "-qm", "exercise command deadline")
        fixtures._git(self.gh.seed, "push", "-q", "origin", "feature/pr14:refs/heads/feature/pr14")
        original = po.Owner.run_review
        def short(owner, argv, **kwargs):
            kwargs["env"] = dict(kwargs["env"], OMB_RUNNER_GATE_TIMEOUT_SEC="2")
            return original(owner, argv, **kwargs)
        self.enterContext(patch.object(po.Owner, "run_review", short))
        self.enterContext(patch.object(timeout, "_limit", return_value=dict(timeout_sec=2, config_sha256="a"*64)))
        self.args[self.args.index("--max-retries")+1] = str(credits)
        if no_fix:
            self.args.append("--no-fix")

    def interrupt(self, *, credits=2, no_fix=False):
        self.prepare(credits, no_fix)
        result = self.call("deliver", *self.args, rc=11)
        self.assertEqual(result["pause_reason"], rr.REASON)
        self.paused = self.row()
        self.ctx = self.paused["context"]
        self.item = self.ctx["pending_preflight_recheck"]
        self.approval = ["--confirm-recheck", self.item["review"], "--expected-tests", "1"]
        self.assertEqual(self.item["kind"], timeout.KIND)
        self.assertFalse(self.ctx.get("trusted_outcome"))
        self.assertFalse(self.model.exists())
        self.assertFalse(self.gh.statuses or self.gh.merged_calls or self.scope.inspect()["request"])
        self.assertEqual(self.phase(), "parked")
        self.assertEqual(self.paused["retry_count"], 0)

    def phase(self):
        with po._transaction() as db:
            return rr._record(db, self.scope.key, self.item["subject"])["phase"]

    def assert_read_only(self):
        row = self.row()
        self.assertTrue(row["context"]["deliver_no_fix"])
        self.assertFalse(delivery_owner.can_repair(row))
        with self.assertRaises(po.OwnershipError):
            delivery_owner.repair_detail(row)
        self.assertEqual(row["retry_count"], 0)
        self.assertFalse(self.gh.statuses or self.gh.merged_calls)
        self.assertFalse(any(e["event"] in ("request", "admitted", "sending", "confirmed")
                             for e in self.scope.inspect(history=True)["history"]))

    def test_interrupted_confirmation_accepts_only_the_already_recorded_count(self):
        self.interrupt()
        with patch.object(timeout, "activate", side_effect=OSError("lost checkpoint")):
            error = self.call("approve", *self.approval, rc=2)
        self.assertIn("lost checkpoint", error["error"])
        self.check_repeated_confirmation()

    def test_confirmation_recovers_once_after_real_lease_conflict(self):
        self.interrupt()
        resources = self.ctx["task_snapshot"]["resources"]
        self.assertTrue(resources)
        with closing(store.connect(self.db)) as db:
            store.create_run(db, run_id="holder", plan_id="lease", task_id="other",
                             repo_root=self.paused["repo_root"], base_sha="a" * 40,
                             authorized=True, context={})
            self.assertTrue(store.acquire_leases(
                db, run_id="holder", owner_step="EXECUTING", resource_keys=resources,
            )[0])
            error = self.call("approve", *self.approval, rc=2)
            self.assertIn("resource_lease_conflict_on_approve", error["error"])
            self.assertEqual(self.row()["state"], "PAUSED_APPROVAL")
            self.assertGreater(store.release_run_leases(db, "holder"), 0)
        self.check_repeated_confirmation()

    def check_repeated_confirmation(self):
        self.assertEqual(self.row()["context"]["pending_preflight_recheck"], self.item)
        self.assertEqual(self.phase(), "parked")

        def retry(count, rc):
            owner = self.scope.inspect()
            self.assertEqual(owner["state"], "stopped")
            return self.call("approve", *self.approval[:-1], count, "--takeover",
                             str(owner["generation"]), "--run-now", rc=rc)

        self.succeed.touch()
        retry("2", 2)
        self.assertEqual(self.phase(), "parked")
        self.assertEqual(retry("1", 0)["state"], "DONE")
        events = self.scope.inspect(history=True)["history"]
        self.assertEqual(sum(e["event"] == "preflight_timeout_approved" for e in events), 1)
        self.assert_read_only()

    def test_no_credit_and_complete_review_once(self):
        with po._transaction() as db:
            funds.initialize_pr_budget(db, scope=funds.SqliteScope("777", 14), pr_limit=0, authorized=True)
        self.interrupt(credits=1)
        snap = self.ledger()
        self.assertTrue(snap.exhausted)
        for args in ([], self.approval[:2], self.approval[:-1]+["0"], self.approval + ["--note", "change"],
                     ["--confirm-recheck", "wrong", "--expected-tests", "1"]):
            self.call("approve", *args, rc=2)
        self.assertEqual(self.phase(), "parked")
        self.succeed.touch()
        final = self.call("approve", *self.approval, "--run-now")
        self.assertEqual(final["state"], "DONE")
        self.assertEqual(self.phase(), "passed")
        self.assertEqual(snap, self.ledger())
        self.assertNotEqual(final["merge_review"]["trusted_review_id"], self.item["review"])
        self.assert_read_only()
        self.call("approve", *self.approval, rc=2)
        self.assertEqual(self.phase(), "passed")

    def test_new_timeout_never_becomes_a_repair_even_with_credit(self):
        self.interrupt()
        before = self.ledger()
        self.assertEqual(before.pr_remaining, 2)
        result = self.call("approve", *self.approval, "--run-now", rc=1)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertEqual(self.phase(), "started")
        self.assertEqual(before, self.ledger())
        self.assert_read_only()
        self.assertFalse(self.model.exists())
        self.run = "another-no-fix"
        self.db = self.tmp / "new-db/runner.sqlite3"
        result = self.call("deliver", *self.args, "--no-fix", rc=1)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertIn("already owned", self.row()["context"]["trusted_error"])
        self.assertEqual(self.phase(), "started")
        self.assertEqual(sum(e["event"] == "preflight_recheck_started"
                             for e in self.scope.inspect(history=True)["history"]), 1)

    def test_unfunded_no_fix_rejects_wrong_count(self):
        self.interrupt(no_fix=True)
        self.succeed.touch()
        self.call("approve", *self.approval[:-1], "2")
        result = self.call("resume", rc=1)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertIn("test count", self.row()["context"]["trusted_error"])
        self.assertEqual(self.phase(), "rejected")
        self.assertFalse(self.model.exists())
        with po._transaction() as db:
            self.assertIsNone(funds.read_pr_budget(db, scope=funds.SqliteScope("777", 14)))
        self.assert_read_only()

    def test_conflicting_or_missing_evidence_is_not_a_deadline(self):
        self.interrupt()
        result, preview = self.ctx["trusted_result"], self.ctx["trusted_preview"]
        params = self.item["target"]
        self.assertEqual(contract.command_timeout(1, result, preview, **params), 0)
        with self.assertRaises(contract.Recheck):
            contract.classify(1, result, preview, **params)
        for change in (dict(timed_out=False), dict(timed_out=1), dict(exit_code=1), dict(exit_code=-1.0),
                       dict(test_log={}), dict(log_path=""), dict(command="other")):
            copy = deepcopy(result)
            copy["gate_summary"]["checks"]["verification"][0].update(change)
            with self.assertRaises(contract.Recheck):
                contract.command_timeout(1, copy, preview, **params)
        for change in ({"gate": "verification", "reason": "other"}, {"gate": "verifying", "verdict": "missing"}):
            copy = deepcopy(result)
            copy["gate_summary"]["failures"].append(change)
            with self.assertRaises(contract.Recheck):
                contract.command_timeout(1, copy, preview, **params)
        row = result["gate_summary"]["checks"]["verification"][0]
        Path(row["log_path"]).write_text("changed log")
        self.call("approve", *self.approval, "--run-now", rc=2)
        self.assertFalse(self.model.exists())
        self.assertEqual(self.phase(), "parked")

    def test_terminal_parent_recovers_interrupted_transfer_then_publishes_only_fresh_success(self):
        self.prepare(1)
        self.args.remove("--no-publish-status")
        self.succeed.touch()
        (self.tmp/"mode").write_text(json.dumps({"fail_until_fixed": True}))
        consent, send = po.Owner._consent, po.Owner.send
        actions = []

        def approve(owner, op):
            self.assertEqual(po.root(), self.fixture.owner_dir)
            self.assertEqual(owner.scope, self.scope)
            actions.append(op["action"])
            def acknowledge():
                for _ in range(300):
                    if self.scope.inspect().get("request") == op:
                        self.scope.control("ack", generation=owner.generation, session=self.session, request_id=op["id"])
                        return
                    time.sleep(.01)
                self.scope.control("stop", generation=owner.generation)
                raise AssertionError("no local operation pending")
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(acknowledge)
                consent(owner, op)
                future.result()

        def after_push(owner, action, *args):
            response = send(owner, action, *args)
            if action == "push":
                self.succeed.unlink()
            return response

        self.enterContext(patch.object(po.Owner, "_consent", approve))
        # Reproduce the old terminal transition while retaining the actual timeout,
        # branch update, leases, recorded operation and complete worker database.
        with patch.object(po.Owner, "send", after_push), patch.object(
                timeout, "park", side_effect=contract.Recheck("incomplete merge test evidence")):
            self.call("deliver", *self.args, rc=1)
        parent_id = self.run
        parent, budget = self.row(), self.ledger()
        self.assertEqual(actions, ["repair", "push"])
        self.assertEqual(budget.pr_remaining, 0)
        self.assertEqual(parent["state"], "BLOCKED")
        self.assertEqual(self.scope.inspect()["state"], "released")
        ctx = parent["context"]
        self.assertEqual(ctx.get("trusted_error"), "incomplete merge test evidence")
        log = Path(ctx["trusted_result"]["gate_summary"]["checks"]["verification"][0]["log_path"])
        pins = ["--repo-id", "777", "--pr", "14", "--expected-generation", "1",
                "--expected-base", parent["base_sha"], "--expected-head", self.gh.head_sha(),
                "--expected-candidate", parent["current_sha"], "--expected-review", ctx["trusted_review_id"],
                "--expected-log-sha256", rr._hash(log.read_bytes()), "--expected-tests", "1"]
        with protected_reviews(self.db):
            got = self.call("inspect-timeout", *pins)
        self.assertFalse(got["recorded"])
        child = "deadline-child"
        grant = [*pins, "--expected-evidence-sha256", got["evidence_sha256"], "--authorize", "--successor", child]
        self.call("adopt-timeout", *grant[:-4], "a"*64, *grant[-3:], rc=2)
        create = delivery_supplement._child
        for after in (False, True):
            def crash(*args, **kwargs):
                if after:
                    create(*args, **kwargs)
                raise InterruptedError("test crash")
            with patch.object(delivery_supplement, "_child", side_effect=crash):
                self.call("adopt-timeout", *grant, rc=2)
            self.call("adopt-timeout", *grant[:-1], "another", rc=2)
            self.assertEqual(self.row(), parent)
            self.assertEqual(self.ledger(), budget)
            with self.assertRaises(po.OwnershipError):
                with self.scope.claim("another", run_key="d"*64, session=self.session):
                    self.fail("a competing owner acquired the PR")
        ready = self.call("adopt-timeout", *grant)
        self.assertEqual(ready["generation"], 2)
        self.call("adopt-timeout", *grant, rc=2)
        self.run = child
        self.succeed.touch()
        self.item = self.row()["context"]["active_preflight_recheck"]
        self.assertEqual(self.phase(), "parked")
        self.assertFalse(self.gh.statuses)
        result = self.call("resume")
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(self.phase(), "passed")
        self.assertEqual(actions, ["repair", "push", "status", "status"])
        self.assertFalse(self.gh.merged_calls)
        self.assertEqual([s["sha"] for s in self.gh.statuses], [parent["current_sha"], self.gh.head_sha()])
        with closing(store.connect(self.db)) as db:
            self.assertEqual(store.load_run(db, parent_id), parent)
        with po._transaction() as db:
            self.assertEqual(funds.get_budget(db, scope=funds.SqliteScope("777", 14),
                                               run_id=self.item["source_key"]), budget)
            with self.assertRaises(funds.UnboundRunError):
                funds.get_budget(db, scope=funds.SqliteScope("777", 14), run_id=self.item["child_key"])

    def test_fresh_negative_review_cannot_request_repair_or_publish(self):
        self.args.remove("--no-publish-status")
        self.interrupt()
        snap = self.ledger()
        self.succeed.touch()
        (self.tmp/"mode").write_text(json.dumps({"fail_until_fixed": True}))
        with patch.object(po.Owner, "_consent", side_effect=AssertionError("unexpected operation")):
            self.call("approve", *self.approval, "--run-now", rc=1)
        ctx = self.row()["context"]
        self.assertEqual(ctx["trusted_outcome"], "failure")
        self.assertIn("no repair or publication", ctx["trusted_error"])
        self.assertEqual(self.ledger(), snap)
        self.assertTrue(self.model.exists())
        self.assert_read_only()

    def test_changed_ledger_after_approval_prevents_execution(self):
        self.interrupt()
        held = self.ledger()
        self.call("approve", *self.approval)
        with po._transaction() as db:
            funds.amend_pr_limit(db, scope=funds.SqliteScope("777", 14), change_id="independent",
                                 pr_remaining=1, expected_pr_version=held.pr_version, authorized=True)
        self.call("resume", rc=1)
        self.assertEqual(self.phase(), "parked")
        self.assertEqual(self.ledger().pr_remaining, 1)
        self.assertFalse(self.model.exists())
        self.assert_read_only()

    def test_original_evidence_changes_after_approval(self):
        self.interrupt()
        self.call("approve", *self.approval)
        rows = self.ctx["trusted_result"]["gate_summary"]["checks"]["verification"]
        Path(rows[0]["log_path"]).unlink()
        self.call("resume", rc=1)
        self.assertEqual(self.phase(), "parked")
        self.assertFalse(self.model.exists())
        self.assert_read_only()


class StandaloneTests(unittest.TestCase):
    def test_local_publisher_and_remote_dispatch_previews_respect_the_same_scope(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        import tempfile
        from merge_evidence_fixture import packet
        from omb_runner import vm_merge_publisher as GATE
        from test_vm_merge_policy import VM
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(po, "root", return_value=root/"ownership"))
        scope = po.Scope(777, 14)
        target = GATE.Candidate("a"*40, "b"*40, "c"*40)
        policy = "d"*64
        preview, _ = packet(target, policy)
        key = contract.preflight_key(GATE.subject(target, policy), preview["verification_plan"], target.base)
        with po._transaction() as db:
            db.execute("INSERT INTO preflight_rechecks VALUES(?,?,?,?,'started',NULL)",
                       (scope.key, key, "original-driver", "{}"))
        with patch.object(GATE, "run_review", return_value=(0, preview)) as launch:
            with scope.claim("independent", run_key="new-db", session="other"):
                with self.assertRaisesRegex(GATE.GateError, "already owned"):
                    GATE.verify(root, root, root, target, policy)
            self.assertEqual(launch.call_count, 1)
            self.assertTrue(launch.call_args.kwargs["preview"])
            args = SimpleNamespace(pr=14, publish=False)
            with patch.object(Path, "home", return_value=root), \
                    patch.object(GATE, "candidate_checkout", return_value=nullcontext(root)), \
                    patch.object(GATE, "github", return_value=dict(full_name=GATE.REPOSITORY, id=777)):
                with self.assertRaisesRegex(contract.Recheck, "already owned"):
                    VM["review_and_publish"](root, GATE, args, target, policy)
                self.assertEqual(launch.call_count, 2)
                self.assertTrue(launch.call_args.kwargs["preview"])
                GATE.check_recheck(target, policy, preview, number=15)
