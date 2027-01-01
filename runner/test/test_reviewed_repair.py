"""Isolated Git/CLI lifecycle, using a real timeout, worker and ownership journal."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from omb_runner import (delivery_supplement, delivery_recheck as rr, pr_ownership as po,
                        reviewed_repair as repair, store, trusted_review)
import test_incomplete_review as prior


class ReviewedRepairTests(unittest.TestCase):
    setUp = prior.TimeoutTests.setUp
    prepare = prior.TimeoutTests.prepare
    call = prior.TimeoutTests.call
    row = prior.TimeoutTests.row
    ledger = prior.TimeoutTests.ledger
    phase = prior.TimeoutTests.phase

    def controller(self, actions, record=None, after_ack=None):
        consent = po.Owner._consent

        def approve(owner, op):
            self.assertEqual(po.root(), self.fixture.owner_dir)
            self.assertEqual(owner.scope, self.scope)
            actions.append(op["action"])
            if record and op["action"] in ("repair", "push"):
                self.assertEqual(op["detail"]["reviewed_failure_sha256"], record["evidence_sha256"])
            if record and op["action"] == "push":
                self.assertEqual(self.scope.inspect()["reviewed_repair"]["phase"], "admitted")
                with po._transaction() as db:
                    row = po._read(db, self.scope.key)
                    for key in ("prepush_sha256", "after", "before", "reviewed_failure_sha256"):
                        with self.assertRaises(po.OwnershipError):
                            po._guard_action(db, row, "push", dict(op["detail"], **{key: "different"}))
            if record and op["action"] == "repair":
                self.assertEqual(op["detail"]["review_sha256"], record["pins"]["review_sha256"])
                self.assertEqual(self.row()["context"]["fix_feedback"]["failures"],
                                 self.failed["context"]["trusted_result"]["gate_summary"]["failures"])
                self.assertEqual(self.ledger().pr_remaining, 1)
            elif record:
                self.assertEqual(self.ledger().pr_remaining, 0)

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
            if after_ack:
                after_ack(op)

        return patch.object(po.Owner, "_consent", approve)

    def negative(self):
        self.prepare(1)
        self.args.remove("--no-publish-status")
        self.succeed.touch()
        (self.tmp/"mode").write_text(json.dumps({"fail_until_fixed": True}))
        send = po.Owner.send
        actions = []

        def after_push(owner, action, *args):
            result = send(owner, action, *args)
            if action == "push":
                self.succeed.unlink()
            return result

        with self.controller(actions), patch.object(po.Owner, "send", after_push):
            self.call("deliver", *self.args, rc=11)
        self.assertEqual(actions, ["repair", "push"])
        self.assertEqual(self.ledger().pr_remaining, 0)
        self.item = self.row()["context"]["pending_preflight_recheck"]
        self.succeed.touch()
        # Introduce a second distinct finding on the successfully tested commit.
        mock = Path(os.environ["OMB_CODEX_BIN"])
        self.assertTrue(mock.is_relative_to(self.tmp))
        mock.write_text(mock.read_text().replace("return 42", "return 43"))
        with patch.object(po.Owner, "_consent", side_effect=AssertionError("unexpected operation")):
            self.call("approve", "--confirm-recheck", self.item["review"], "--expected-tests", "1", "--run-now", rc=1)
        self.failed = self.row()
        ctx = self.failed["context"]
        self.assertEqual(ctx["trusted_outcome"], "failure")
        self.assertEqual(self.phase(), "started")
        self.assertFalse(self.gh.statuses)
        self.assertEqual(self.scope.inspect()["state"], "released")
        self.before = self.ledger()
        failure = trusted_review.receipt(ctx, "failure")
        proof = failure.check(base=self.failed["base_sha"], head=ctx["deliver_current_head_sha"],
                              candidate=self.failed["current_sha"], state="failure")
        root = self.db.parent/"deliver"/self.run/"reviews"/ctx["trusted_review_id"]
        self.logs = root/"runs"/ctx["trusted_result"]["run_id"]/"logs"
        checks = ctx["trusted_result"]["gate_summary"]["checks"]["verification"]
        self.pins = ["--repo-id", "777", "--pr", "14", "--expected-generation", str(ctx["delivery_generation"]),
                     "--expected-pr-version", str(self.before.pr_version), "--expected-base", self.failed["base_sha"],
                     "--expected-head", ctx["deliver_current_head_sha"], "--expected-candidate", self.failed["current_sha"],
                     "--expected-review", ctx["trusted_review_id"], "--expected-review-sha256", proof["review_sha256"]]
        for row in checks:
            raw = rr._log(root, ctx["trusted_result"]["run_id"], row)
            self.pins.extend(["--expected-log-sha256", rr._hash(raw)])

    def inspect(self):
        review = self.call("inspect-reviewed-failure", *self.pins)
        self.assertFalse(review["recorded"])
        self.assertEqual(set(review["roles"]), {"finder1", "finder2", "synth"})
        self.assertEqual(review["findings"], len(self.failed["context"]["verification_results"]["code-reviewer"]["findings"]))
        self.assertEqual(self.ledger(), self.before)
        self.child = "one-repair"
        self.adoption = [*self.pins, "--successor", self.child, "--change-id", "approve-one",
                         "--expected-evidence-sha256", review["evidence_sha256"], "--authorize", "--note", "Fix together"]
        return review

    def test_one_successor_uses_failure_once_and_reviews_new_candidate(self):
        self.negative()
        with prior.protected_reviews(self.db):
            record = self.inspect()
        result = self.call("adopt-reviewed-repair", *self.adoption)
        self.assertEqual(result["max_retries"], 1)
        self.assertEqual(self.scope.inspect()["reviewed_repair"],
                         dict(phase="ready", successor=self.child, source=self.failed["run_id"],
                              evidence_sha256=record["evidence_sha256"]))
        self.assertEqual(self.ledger().pr_remaining, 1)
        self.assertEqual(self.ledger().pr_version, self.before.pr_version + 1)
        self.assertEqual(self.ledger().reservations, self.before.reservations)
        self.assertEqual(self.row(), self.failed)
        self.assertEqual(self.phase(), "started")
        self.run = self.child
        actions = []
        with self.controller(actions, record):
            self.assertEqual(self.call("resume")["state"], "DONE")
        self.assertEqual(actions, ["repair", "push", "status", "status"])
        self.assertNotIn("reviewed_repair", self.scope.inspect())
        self.assertEqual(self.ledger().pr_version, self.before.pr_version + 2)
        self.assertEqual(self.ledger().run_remaining, 0)
        self.assertEqual(self.row()["retry_count"], 1)
        self.assertNotEqual(self.row()["current_sha"], self.failed["current_sha"])
        self.assertNotEqual(self.row()["context"]["trusted_review_id"], record["pins"]["review"])
        self.assertEqual([s["sha"] for s in self.gh.statuses], [self.row()["current_sha"], self.gh.head_sha()])
        self.assertFalse(self.gh.merged_calls)
        with closing(store.connect(self.db)) as db:
            self.assertEqual(store.load_run(db, self.failed["run_id"]), self.failed)
        with po._transaction() as db:
            self.assertIsNone(repair._active(db, self.scope.key))
            archive = db.execute("SELECT * FROM reviewed_repairs WHERE scope=?", (self.scope.key,)).fetchone()
            self.assertEqual(archive["phase"], "pushed")
            self.assertEqual(json.loads(archive["proof"])["after"], self.gh.head_sha())

    def test_changed_or_missing_review_material_never_creates_a_successor(self):
        self.negative()
        record = self.inspect()
        for opt in ("--expected-log-sha256", "--expected-review-sha256", "--expected-candidate",
                    "--expected-pr-version", "--expected-review", "--expected-generation",
                    "--expected-head", "--expected-base", "--expected-evidence-sha256"):
            with self.subTest(opt=opt):
                bad = self.adoption.copy()
                bad[bad.index(opt) + 1] = "0"
                self.call("adopt-reviewed-repair", *bad, rc=2)
        snapshots = list((self.logs.parent/"reports/snapshots").glob("*/code-review-deep.md"))
        self.assertEqual(len(snapshots), 1)
        for path in (self.logs.parent/"reports"/"code-review-deep.md", *snapshots,
                     *(next(self.logs.glob("verify_code-reviewer_" + role + "-*.last-message.json"))
                       for role in ("synth", "finder1", "finder2"))):
            with self.subTest(file=path.name):
                saved = path.read_bytes()
                try:
                    path.write_bytes(b"{}")
                    self.call("adopt-reviewed-repair", *self.adoption, rc=2)
                finally:
                    path.write_bytes(saved)
        self.assertEqual(self.inspect(), record)
        self.assertEqual(self.ledger(), self.before)
        self.assertEqual(self.row(), self.failed)
        with po._transaction() as db:
            self.assertIsNone(repair._active(db, self.scope.key))
        with closing(store.connect(self.db)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM runs WHERE run_id=?", (self.child,)).fetchone())

    def test_interrupted_handoff_only_allows_original_consent_and_one_increment(self):
        self.negative()
        record = self.inspect()
        create = delivery_supplement._child
        for after in (False, True):
            def crash(*args, **kwargs):
                if after:
                    create(*args, **kwargs)
                raise InterruptedError("fixture interruption")
            with patch.object(delivery_supplement, "_child", side_effect=crash):
                self.call("adopt-reviewed-repair", *self.adoption, rc=2)
            for flag in ("--successor", "--change-id", "--note"):
                other = self.adoption.copy()
                other[other.index(flag) + 1] = "another"
                self.call("adopt-reviewed-repair", *other, rc=2)
            with self.assertRaises(po.OwnershipError):
                with self.scope.claim(self.child, run_key="d"*64, session=self.session):
                    self.fail("different DB accepted")
            self.assertEqual(self.row(), self.failed)
            self.assertEqual(self.ledger(), self.before)
            with po._transaction() as db:
                self.assertEqual(repair._active(db, self.scope.key)["phase"], "preparing")

        ready = self.call("adopt-reviewed-repair", *self.adoption)
        self.assertEqual(ready["reviewed_repair"]["evidence_sha256"], record["evidence_sha256"])
        self.call("adopt-reviewed-repair", *self.adoption, rc=2)
        fresh = self.ledger()
        self.assertEqual(fresh.amendments, self.before.amendments + (("approve-one", 1),))
        self.assertEqual((fresh.run_remaining, fresh.pr_remaining), (1, 1))
        self.assertEqual(self.row(), self.failed)
        with self.assertRaises(po.OwnershipError):
            with self.scope.claim(self.child, run_key=fresh.run_id, session="different", resume=ready["generation"]):
                self.fail("other session acquired the repair")
        with po._transaction() as db:
            row = po._read(db, self.scope.key)
            for action in ("repair", "push", "status", "merge"):
                with self.assertRaises(po.OwnershipError):
                    po._guard_action(db, row, action, {"reviewed_failure_sha256": record["evidence_sha256"]})
            self.assertEqual(repair._active(db, self.scope.key)["phase"], "ready")
        self.assertEqual(self.ledger(), fresh)

    def test_report_changed_while_waiting_for_repair_cannot_spend_credit(self):
        self.negative()
        self.inspect()
        self.call("adopt-reviewed-repair", *self.adoption)
        self.run = self.child
        report = self.logs.parent/"reports"/"code-review-deep.md"
        def alter(op):
            self.assertEqual(op["action"], "repair")
            report.write_text("changed")
        with self.controller([], after_ack=alter):
            self.call("resume", rc=2)
        self.assertEqual((self.ledger().pr_remaining, self.ledger().run_remaining), (1, 1))
        self.assertEqual(self.row()["retry_count"], 0)
        self.assertFalse(self.gh.statuses or self.gh.merged_calls)
        with po._transaction() as db:
            self.assertEqual(repair._active(db, self.scope.key)["phase"], "ready")
