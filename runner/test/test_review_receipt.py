import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

import test_review_capture
from test_review_ledger import link, SURFACE, ROLE
from omb_runner import harness_data, review_ledger, review_receipt


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = test_review_capture.CaptureTest()
        self.addCleanup(fixture.doCleanups)
        cli = fixture.cli
        self.evidence = []
        self.advisories = []

        def respond(req, cfg):
            reply = cli(req, cfg)
            if req.step_name.endswith(":synth") and reply.structured_output is not None:
                reply.structured_output["evidence"].extend(self.evidence)
                reply.structured_output["findings"].extend(self.advisories)
            return reply

        fixture.cli = respond
        fixture.setUp()
        self.db = fixture.conn
        self.links = {}
        self.record("first", [SURFACE])

    def record(self, run, causes, *, advance=True, evidence=()):
        f = self.fixture
        if self.links and advance:
            f.head = f.commit({"service.py": f"value = {len(self.links)}\n"})
        self.evidence = evidence
        f.findings = ["SHOULD_FIX service.py:1 private text"] if causes else []
        f.verify(f.start(run, deliver_pr=14, deliver_repository="org/repo"))
        number = f.latest()["id"]
        ledger = review_ledger.project(self.db, number)
        self.links[str(number)] = [link(ledger, 0, *causes)] if causes else []
        return number

    def receipt(self, n):
        return review_receipt.build(self.db, [n], self.links)["rounds"][0]

    def test_follow_up_does_not_disqualify_an_otherwise_verified_round(self):
        self.advisories = ["FOLLOW_UP: finder1.2 | independent path and behavior check"]
        receipt = self.receipt(self.record("second", []))
        self.assertTrue(receipt["sample"])
        self.assertEqual(receipt["observations"][-1]["severity"], "FOLLOW_UP")
        self.assertFalse(receipt["authorizes_merge"])
        self.advisories = ["UNRECOGNIZED: follow up later"]
        self.assertFalse(self.receipt(self.record("third", []))["sample"])

    def test_confirmation_keeps_the_first_path_when_explanation_cites_more_files(self):
        item = f"verified-fix/v1 {SURFACE} service.py:1 fixed via helper.py:17 validation"
        second = self.record("second", [], evidence=[item])
        self.assertEqual(self.receipt(second)["comparison"]["prior"], {SURFACE: "closed"})
        self.assertFalse(list(review_receipt._checks({"helper.py"}, {"evidence": [item]}, {SURFACE})))
        spaced = item.replace("service.py", "path with spaces/service.py")
        self.assertTrue(list(review_receipt._checks(
            {"path with spaces/service.py"}, {"evidence": [spaced]}, {SURFACE})))

    def test_checked_closure_is_revalidated_and_reopened(self):
        second = self.record("second", [], evidence=[f"verified-fix/v1 {SURFACE} service.py:1 guard added"])
        receipt = self.receipt(second)
        self.assertEqual(receipt["comparison"]["prior"], {SURFACE: "closed"})
        self.assertEqual(receipt["checked"][0]["cause"], SURFACE)
        self.assertFalse(receipt["authorizes_merge"])
        self.assertNotIn("guard added", json.dumps(receipt))
        for sql in ("UPDATE review_rounds SET policy_sha256='other' WHERE id=2",
                    "UPDATE review_rounds SET contract_sha256='other' WHERE id=2",
                    "UPDATE review_rounds SET status='interrupted' WHERE id=2",
                    "UPDATE review_rounds SET candidate_sha='different' WHERE id=2",
                    "UPDATE review_rounds SET snapshot_matched=0 WHERE id=2",
                    "UPDATE review_files SET delta_change=NULL WHERE round_id=2",
                    "UPDATE review_attempts SET status='timeout' WHERE round_id=2 AND role='finder2'",
                    "UPDATE step_attempts SET status='timeout' WHERE run_id='second'",
                    "UPDATE step_attempts SET result_json='{}' WHERE run_id='second'",
                    "INSERT INTO review_capture_failures VALUES ('second',1,'attempts','IntegrityError')"):
            with self.subTest(sql=sql):
                self.db.execute("SAVEPOINT change_evidence")
                self.db.execute(sql)
                self.assertEqual(self.receipt(second)["comparison"]["prior"], {SURFACE: "unclear"})
                self.db.execute("ROLLBACK TO change_evidence")
                self.db.execute("RELEASE change_evidence")
        third = self.record("third", [SURFACE, ROLE])
        result = self.receipt(third)["comparison"]
        self.assertEqual(result["reopened"], [SURFACE])
        self.assertEqual(result["new"], [ROLE])
        self.assertEqual(result["prior"], {SURFACE: "still_open"})

    def test_fresh_pass_and_silence_never_discharge_an_obligation(self):
        second = self.record("second", [], evidence=[f"verified-fix/v1 {SURFACE} unchanged.py:1 checked"])
        self.assertEqual(self.receipt(second)["comparison"]["prior"], {SURFACE: "unclear"})
        third = self.record("third", [])
        self.assertEqual(self.receipt(third)["comparison"]["unresolved"], [SURFACE])
        self.assertEqual(self.receipt(third)["stall_reason"], "unresolved_not_decreasing")
        self.db.execute("SAVEPOINT same_tree")
        self.db.execute("UPDATE review_files SET delta_change=NULL WHERE round_id=?", (third,))
        self.assertFalse(self.receipt(third)["comparable"])
        self.assertIsNone(self.receipt(third)["stall_reason"])
        self.db.execute("ROLLBACK TO same_tree")
        self.db.execute("RELEASE same_tree")
        self.db.execute("UPDATE review_rounds SET status='pending' WHERE id=?", (third,))
        incomplete = self.receipt(third)
        self.assertFalse(incomplete["sample"])
        self.assertIsNone(incomplete["stall_reason"])

    def test_same_candidate_does_not_count_as_a_fix(self):
        self.record("retry", [SURFACE], advance=False)
        rows = review_receipt.build(self.db, [2, 1], self.links)["rounds"]
        self.assertEqual(rows[1]["repeat_of"], 1)
        self.assertTrue(rows[1]["same_input"])
        self.assertTrue(rows[1]["same_result"])
        self.assertFalse(rows[1]["sample"])
        self.assertEqual(rows[1]["nondecreasing"], 0)
        self.record("new-result", [SURFACE], advance=False, evidence=["additional evidence"])
        replay = review_receipt.build(self.db, [1, 2, 3], self.links)["rounds"][2]
        self.assertTrue(replay["same_input"])
        self.assertFalse(replay["same_result"])
        self.assertFalse(replay["sample"])

    def skipped_synthesis(self):
        f = self.fixture
        f.head = f.commit({"service.py": "value = 0\n"})
        f.findings = []
        f.verify(f.start("fast", specs=[test_review_capture.SPEC],
                         deliver_pr=14, deliver_repository="org/repo"))
        self.assertEqual(f.latest()["status"], "synth_skipped")
        return f.latest()["id"]

    def test_child_inherits_first_completed_review_after_skipped_synthesis(self):
        initial = dict(self.links)
        self.skipped_synthesis()
        proof = f"verified-fix/v1 {SURFACE} service.py:1 guard added"
        completed = self.record("full", [], advance=False, evidence=[proof])
        self.assertEqual(self.receipt(completed)["comparison"]["prior"], {SURFACE: "closed"})
        self.record("retry", [], advance=False)
        child = self.record("child", [], evidence=[proof])
        # Links for other rounds are deliberately excluded from a filtered receipt.
        result = review_receipt.build(self.db, [child], initial)["rounds"][0]
        self.assertEqual(self.fixture.latest()["previous_id"], completed)
        self.assertTrue(result["comparable"])
        self.assertEqual(result["comparison"]["prior"], {SURFACE: "closed"})
        self.assertFalse(result["authorizes_merge"])

    def test_skipped_synthesis_alone_preserves_history_without_closing_a_cause(self):
        skipped = self.skipped_synthesis()
        proof = f"verified-fix/v1 {SURFACE} service.py:1 guard added"
        child = self.record("child", [], evidence=[proof])
        result = self.receipt(child)
        self.assertEqual(self.fixture.latest()["previous_id"], skipped)
        self.assertFalse(result["comparable"])
        self.assertEqual(result["comparison"]["prior"], {SURFACE: "unclear"})

    def test_quota_resume_does_not_displace_the_first_completed_review(self):
        f = self.fixture
        initial = dict(self.links)
        f.head = f.commit({"service.py": "value = 0\n"})
        f.findings = []
        f.status = {("synth", 1): "quota_429"}
        started = f.verify(f.start("early", deliver_pr=14, deliver_repository="org/repo"))
        paused = f.verify(started)
        self.assertEqual(paused["state"], "PAUSED_QUOTA")
        delayed = f.latest()["id"]
        f.status.clear()
        proof = f"verified-fix/v1 {SURFACE} service.py:1 guard added"
        completed = self.record("full", [], advance=False, evidence=[proof])
        before = self.receipt(completed)
        self.assertTrue(before["comparable"])

        f.now = paused["resume_after"]
        f.verify(f.advance(paused, "VERIFYING"))
        self.assertEqual(self.receipt(completed), before)
        resumed = review_receipt.build(self.db, [delayed], initial)["rounds"][0]
        self.assertEqual(resumed["repeat_of"], completed)
        self.assertFalse(resumed["sample"])
        child = self.record("child", [], evidence=[proof])
        self.assertEqual(f.latest()["previous_id"], completed)
        self.assertEqual(self.receipt(child)["comparison"]["prior"], {SURFACE: "closed"})

    def test_cli_is_opt_in_read_only_and_deterministic_even_after_bad_links(self):
        self.record("second", [])
        f = self.fixture
        links = f.root / "links.json"
        links.write_text(json.dumps(self.links))
        before = f.rows("SELECT run_id,state FROM runs"), len(f.calls), self.db.total_changes

        def invoke(*flags, code=0):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = harness_data.main(["--db", str(f.cfg.db_path), "reviews", "--run-id", "second", *flags])
            self.assertEqual(rc, code)
            return json.loads(out.getvalue()) if not rc else out.getvalue()

        original = invoke()
        self.assertNotIn("receipts", original)
        flags = ("--receipts", "--links", str(links))
        extended = invoke(*flags)
        self.assertEqual(extended, invoke(*flags))
        receipts = extended.pop("receipts")
        self.assertEqual(extended, original)
        self.assertEqual(receipts["rounds"], [self.receipt(2)])
        for secret in ("private", "service.py", str(f.root)):
            self.assertNotIn(secret, json.dumps(receipts))
        self.assertEqual(invoke("--links", str(links), code=2), "")
        links.write_text('{"1":[],"1":[]}')
        self.assertEqual(invoke(*flags, code=2), "")
        links.write_text('{"3":[]}')
        self.assertEqual(invoke(*flags, code=2), "")
        self.assertEqual(original, invoke())
        self.assertEqual(before, (f.rows("SELECT run_id,state FROM runs"), len(f.calls), self.db.total_changes))
