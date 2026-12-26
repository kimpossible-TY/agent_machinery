import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from omb_runner.experiments.adapters import PROJECT_KEY
from omb_runner.experiments.assessment import iso, utc
from omb_runner.experiments.journal import Journal
from omb_runner.experiments.outbox import ReplayOutbox
from omb_runner.experiments.registry import Registry

GEN = "1" * 64
OTHER = "2" * 64


def at(seconds):
    return iso(utc("2026-12-01T00:00:00Z") + timedelta(seconds=seconds))


class Replay(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name).resolve() / "private"
        self.reg = Registry.load()
        self.row = self.reg.resolve("agent_machinery", "finder-ranking")
        with patch("omb_runner.experiments.journal.local_directory", return_value=directory):
            self.log = Journal()
        self.queue = ReplayOutbox(self.reg, self.log)
        baseline = {
            "id": 1,
            "pr": 1,
            "project_key": PROJECT_KEY,
            "status": "complete",
            "plan_status": "baseline",
            "previous_id": None,
            "version": self.row["version"],
            "measurement_error": None,
        }
        self.report = {
            "schema_version": 1,
            "rounds": [baseline],
            "projection_failures": 0,
            "unlinked_deep_attempts": 0,
        }
        with patch("omb_runner.experiments.journal._now", return_value=at(0)):
            states, _ = self.log.reconcile([self.row], self.reg.policy)
            self.log.record(
                self.row,
                self.reg.policy,
                expected_sequence=1,
                expected_evidence=states[0]["observation"]["fingerprint"],
                action="take",
                rationale="triage",
            )
            self.log.reconcile(
                [self.row],
                self.reg.policy,
                report=self.report,
                start_calendar={
                    "project": "agent_machinery",
                    "zone": "UTC",
                    "through": "2027-01-31",
                    "holidays": [],
                },
            )

    def update(self, seconds=1, blocked=True):
        with patch("omb_runner.experiments.journal._now", return_value=at(seconds)):
            self.log.reconcile(
                [self.row], self.reg.policy, missing=blocked, report=None if blocked else self.report
            )

    def ready(self, generation=GEN):
        self.queue.enroll(generation, at(0), at(3600))
        self.update()

    def test_no_default_queue_no_backfill_and_recurrence(self):
        self.update()
        self.assertEqual(self.queue.inspect(GEN), [])
        self.assertFalse((self.log.directory / "experiment-replay.sqlite3").exists())
        self.queue.enroll(GEN, at(1), at(3600))
        self.assertIsNone(self.queue.claim(GEN, at(1)))
        self.update(2, False)
        self.update(3)
        self.queue.project(GEN, at(4))
        self.queue.project(GEN, at(4))
        packet = self.queue.claim(GEN, at(4))
        self.assertTrue(self.queue.current(GEN, at(4), packet))
        self.update(5, False)
        self.assertFalse(self.queue.current(GEN, at(5), packet))
        self.assertFalse(self.queue.finish(GEN, at(5), packet, 200))
        self.update(6)
        fresh = self.queue.claim(GEN, at(6))
        self.assertNotEqual(fresh[0]["eventId"], packet[0]["eventId"])
        self.assertEqual([r["status"] for r in self.queue.inspect(GEN)], ["superseded", "leased"])

    def test_single_claim_across_concurrent_calls_and_lost_response(self):
        self.ready()

        def claim(_):
            return ReplayOutbox(self.reg, self.log).claim(GEN, at(1))

        with ThreadPoolExecutor(max_workers=6) as pool:
            packets = [p for p in pool.map(claim, range(6)) if p]
        self.assertEqual(len(packets), 1)
        old = packets[0]
        new = self.queue.claim(GEN, at(61))
        self.assertEqual(old[0], new[0])
        self.assertNotEqual(old[1], new[1])
        self.assertFalse(self.queue.finish(GEN, at(61), old, 204))
        self.assertTrue(self.queue.finish(GEN, at(61), new, 204))
        self.assertIsNone(self.queue.claim(GEN, at(62)))
        self.assertEqual(self.queue.inspect(GEN)[0]["status"], "accepted")

    def test_retry_budget_and_id_across_restarts(self):
        self.ready()
        ids = set()
        for n, (seconds, code) in enumerate([(1, 0), (11, 408), (71, 429), (371, 503)], start=1):
            queue = ReplayOutbox(self.reg, self.log)
            self.assertIsNone(queue.claim(GEN, at(seconds - 1)))
            packet = queue.claim(GEN, at(seconds))
            ids.add(packet[0]["eventId"])
            self.assertEqual(packet[1], n)
            self.assertTrue(queue.finish(GEN, at(seconds), packet, code))
        self.assertEqual(len(ids), 1)
        self.assertEqual(self.queue.inspect(GEN)[0]["status"], "exhausted")
        self.assertIsNone(self.queue.claim(GEN, at(500)))

    def test_retry_after_ttl_renewal_and_new_generation(self):
        self.ready()
        first = self.queue.claim(GEN, at(1))
        self.queue.finish(GEN, at(2), first, 429, retry_after=17, jitter=1)
        self.assertIsNone(self.queue.claim(GEN, at(19)))
        self.queue.enroll(GEN, at(20), at(4000), renewal=True)
        self.assertEqual(self.queue.claim(GEN, at(20))[0], first[0])
        self.queue.enroll(OTHER, at(20), at(4000))
        self.assertIsNone(self.queue.claim(OTHER, at(21)))
        self.assertIsNone(self.queue.claim(GEN, at(1801)))
        self.assertEqual(self.queue.inspect(GEN)[0]["status"], "expired")
        self.queue.revoke(GEN)
        with self.assertRaises(ValueError):
            self.queue.enroll(GEN, at(1900), at(3900), renewal=True)
        with self.assertRaises(ValueError):
            self.queue.enroll("3" * 64, at(0), at(86401))

    def test_terminal_codes_do_not_retry_or_change_the_journal(self):
        cases = ((410, "revoked"), (413, "too_large"), (302, "permanent_failure"), (401, "permanent_failure"))
        for i in range(len(cases)):
            self.queue.enroll(str(i) * 64, at(0), at(3600))
        self.update()
        before = self.log.inspect(self.row, history=True)
        for i, (code, status) in enumerate(cases):
            gen = str(i) * 64
            packet = self.queue.claim(gen, at(1))
            self.assertTrue(self.queue.finish(gen, at(1), packet, code))
            self.assertIsNone(self.queue.claim(gen, at(180)))
            self.assertEqual(self.queue.inspect(gen)[0]["status"], status)
        self.assertEqual(before, self.log.inspect(self.row, history=True))

    def test_projection_fault_rolls_back_watermark_and_event_together(self):
        self.ready()
        state = self.log.inspect(self.row, history=True)
        with self.queue._db() as conn:
            conn.execute(
                "CREATE TRIGGER reject BEFORE UPDATE OF position ON readers "
                "BEGIN SELECT RAISE(ABORT,'test fault'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.queue.project(GEN, at(1))
        self.assertEqual(self.queue.inspect(GEN), [])
        with self.queue._db() as conn:
            conn.execute("DROP TRIGGER reject")
        self.queue.project(GEN, at(2))
        self.assertEqual(len(self.queue.inspect(GEN)), 1)
        self.assertEqual(self.log.inspect(self.row, history=True), state)
