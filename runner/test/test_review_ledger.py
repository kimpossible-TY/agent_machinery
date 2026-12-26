import json
import sqlite3
import unittest

from omb_runner import harness_capture, review_capture, review_ledger
from omb_runner.review_locations import Resolver

SURFACE = "evolution-v1/cli/linter"
ROLE = "evolution-v1/reviewer/name"
TARGET = "evolution-v1/repository/target"


def database(source="a" * 32):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(harness_capture.SCHEMA + review_capture.SCHEMA)
    db.execute("INSERT INTO harness_stream VALUES (1,?)", (source,))
    return db


def add_round(db, number, head, previous=None):
    db.execute("""
        INSERT INTO review_rounds (
          id,run_id,role,project_key,pr,lineage_key,previous_id,base_sha,head_sha,candidate_sha,
          identity_sha256,fingerprint,contract_sha256,policy_sha256,diff_sha256,patch_sha256,
          paths_sha256,patch_name,paths_name,truncated,snapshot_matched,started_at,finished_at,
          status,verdict,final_attempt_id)
        VALUES (?,?,'deep','project',14,'lineage',?,'base',?,?,?,'fp','spec','policy','diff',
                'patch','paths','private','private',0,1,1,2,'complete','fail',?)""",
               (number, f"r{number}", previous, head, head, harness_capture.digest(head), number * 10))


def observe(db, number, items, *, lens="synth", offset=0):
    attempt = number * 10 + offset
    db.execute("""INSERT INTO review_attempts (
        attempt_id,round_id,role,number,status,started_at,finished_at,verdict,request_count,coverage)
        VALUES (?,?,?,1,'ok',1,2,?,1,'missing')""", (attempt, number, lens, "fail" if items else "pass"))
    resolver = Resolver([], ["cli.py", "new.py", "src/a.py", "lib/a.py", "src/b.py"])
    for ordinal, digest, duplicate, severity, reason, locations in resolver.observations(items):
        db.execute("INSERT INTO finding_observations VALUES (?,?,?,?,?,?)",
                   (attempt, ordinal, digest, duplicate, severity, reason))
        db.executemany("INSERT INTO finding_locations VALUES (?,?,?,?,?,?,?,?)",
                       [(attempt, ordinal, n, *site) for n, site in enumerate(locations)])


def link(ledger, index, *causes):
    item = ledger["observations"][index]
    return dict(source_id=ledger["source_id"], identity_sha256=ledger["identity_sha256"],
                attempt_id=item["attempt_id"], ref=item["ref"], text_sha256=item["text_sha256"],
                causes=list(causes))


class ReviewLedgerTest(unittest.TestCase):
    def setUp(self):
        self.db = database()
        self.addCleanup(self.db.close)
        add_round(self.db, 1, "794ab0f")
        add_round(self.db, 2, "e899d65", 1)

    def test_pr14_split_and_severity_history_after_rename(self):
        observe(self.db, 1, ["NIT [dead-cli-surface] cli.py:12 src/b.py:42 b.py:42"])
        observe(self.db, 2, ["SHOULD_FIX [evolution-scope] src/b.py:51 new.py:92"])
        self.db.execute("PRAGMA query_only=ON")
        before = self.db.total_changes
        first = review_ledger.project(self.db, 1)
        second = review_ledger.project(self.db, 2)
        old = review_ledger.project(self.db, 1, [link(first, 0, SURFACE)])
        new = review_ledger.project(self.db, 2, [link(second, 0, ROLE, TARGET, SURFACE)])
        items = old["observations"] + new["observations"]
        self.assertEqual([i["severity"] for i in items if SURFACE in i["causes"]], ["NIT", "SHOULD_FIX"])
        self.assertEqual(set(items[1]["causes"]) - set(items[0]["causes"]), {ROLE, TARGET})
        self.assertEqual([site["exact"] for site in items[0]["locations"]], [True, True, False])
        self.assertNotEqual(items[0]["locations"], items[1]["locations"])
        self.assertNotIn("cli.py", json.dumps(items))
        self.assertNotIn("dead-cli-surface", json.dumps(items))
        self.assertEqual(self.db.total_changes, before)

    def test_original_finder_indices_duplicates_and_distinct_counterexamples(self):
        text = "BLOCKER cli.py:4"
        observe(self.db, 1, [text, text, "NIT cli.py:31"], lens="finder1")
        observe(self.db, 1, [text], lens="finder1", offset=1)
        bare = review_ledger.project(self.db, 1)
        self.assertTrue(all(not i["causes"] for i in bare["observations"]))
        other = "evolution-v1/cli/unknown-option"
        links = [link(bare, 0, SURFACE), link(bare, 1, SURFACE), link(bare, 2, SURFACE), link(bare, 3, other)]
        result = review_ledger.project(self.db, 1, reversed(links))
        items = result["observations"]
        self.assertEqual([(i["ref"], i["ordinal"], i["duplicate_of"]) for i in items],
                         [("finder1.1", 0, None), ("finder1.2", 1, 0), ("finder1.3", 2, None),
                          ("finder1.1", 0, None)])
        self.assertEqual([i["causes"] for i in items], [[SURFACE]] * 3 + [[other]])
        self.assertEqual(result, review_ledger.project(self.db, 1, links))

    def test_foreign_source_round_lens_ordinal_and_malformed_links(self):
        other = database("b" * 32)
        self.addCleanup(other.close)
        add_round(other, 1, "794ab0f")
        for db in (self.db, other):
            observe(db, 1, ["BLOCKER cli.py:1"], lens="finder1")
        valid = link(review_ledger.project(self.db, 1), 0, SURFACE)
        with self.assertRaises(ValueError):
            review_ledger.project(other, 1, [valid])
        with self.assertRaises(ValueError):
            review_ledger.project(self.db, 2, [valid])
        with self.assertRaises(ValueError):
            review_ledger.project(self.db, 1, [valid, valid])
        for change in ({"ref": "finder1.0"}, {"ref": "finder1.2"}, {"ref": "finder2.1"},
                       {"ref": "finder1.01"}, {"attempt_id": True}, {"attempt_id": 11},
                       {"causes": ["rule-only"]}, {"causes": [SURFACE, SURFACE]}, {"text_sha256": "stale"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                review_ledger.project(self.db, 1, [valid | change])

    def test_unresolved_evidence_never_promotes_a_suggested_cause(self):
        observe(self.db, 1, ["BLOCKER a.py:2", "NIT missing", "NIT b.py:4", "NIT cli.py:1 a.py:1",
                             "NIT cli.py:1 b.py:2", "NIT src/a.py:1 a.py:1"])
        bare = review_ledger.project(self.db, 1)
        result = review_ledger.project(self.db, 1, [link(bare, n, ROLE) for n in range(len(bare["observations"]))])
        for item in result["observations"]:
            self.assertEqual(item["unverified"], ["uncertain_location"])
            self.assertFalse(item["causes"])
        observe(self.db, 2, ["SHOULD_FIX new.py:2"])
        annotation = link(review_ledger.project(self.db, 2), 0, ROLE)
        for statement, reason in (("UPDATE review_rounds SET truncated=1", "unverified_snapshot"),
                                  ("UPDATE review_rounds SET truncated=0,snapshot_matched=0", "unverified_snapshot"),
                                  ("UPDATE review_attempts SET status='timeout'", "incomplete_attempt"),
                                  ("DELETE FROM harness_stream", "missing_source")):
            self.db.execute(statement)
            result = review_ledger.project(self.db, 2, [annotation] if reason != "missing_source" else [])
            self.assertIn(reason, result["observations"][0]["unverified"])
            self.assertFalse(result["observations"][0]["causes"])
