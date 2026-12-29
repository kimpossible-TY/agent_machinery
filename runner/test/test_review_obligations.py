"""Data-driven regression tests for the shadow review obligation ledger."""
from __future__ import annotations

import ast
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

from omb_runner import review_decision as rd
from omb_runner import review_obligations as ro
from omb_runner.review_obligations import (
    AUTHORIZES_MERGE, SHADOW_ONLY, Closure, ForeignEvidenceError, LedgerError,
    Observation, Round, RoundConflictError, RoundOrderingError, RoundVerdict,
    Severity, UnverifiedProvenanceError, ValidationError, closure_rejection,
    ensure_schema, get_scope_state, make_obligation_id, record_round,
)

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "src" / "omb_runner" / "review_obligations.py"
REPO, PR, SCOPE, SOURCE = "acme/widget", 27, "code-review-deep", "stream-alpha-01"
PA1, PA2 = "policy-v1", "policy-v2"
SA1, SA2 = "spec-v1", "spec-v2"
CA, CB, CC = ("rule-v1/auth/bypass-empty-token", "rule-v1/cache/stale-key",
              "rule-v1/token/expiry-skew")


def _h(tag, n=40):
    return sha256(tag.encode()).hexdigest()[:n]


def _d(tag):
    return _h(tag, 64)


B1, B2 = _h("base-1"), _h("base-2")
H1, H2, H3, H4 = (_h(f"head-{i}") for i in range(1, 5))
C1, C2, C3, C4 = (_h(f"cand-{i}") for i in range(1, 5))


def obs(cause=CA, *, attempt=10, ref="synth.1", tag="finding-1",
        sev=Severity.BLOCKER, verified=True, related=None):
    return Observation(cause, attempt, ref, _d(tag), sev, verified, related)


def clo(cause=CA, *, repo=REPO, pr=PR, scope=SCOPE, base=B1, cand=C2, policy=PA1,
        spec=SA1, head=H1, source=SOURCE, run="run-1", round_id="r1",
        attempt=20, ref="synth.fix.1", tag="evidence-1", obl=None,
        verified=True, related=None):
    return Closure(cause, obl or make_obligation_id(repo, pr, cause), repo, pr, scope,
                   base, cand, policy, spec, head, source, run, round_id,
                   attempt, ref, _d(tag), verified, related)


def rnd(rid="r1", seq=1, *, run="run-1", source=SOURCE, repo=REPO, pr=PR, scope=SCOPE,
        base=B1, head=H1, cand=C1, policy=PA1, spec=SA1, verdict=RoundVerdict.FAIL,
        complete=True, verified=True, observations=(), closures=(), prev=None,
        repair=None, reasons=(), at=1700000000):
    return Round(rid, seq, run, source, repo, pr, scope, base, head, cand, policy,
                 spec, verdict, complete, verified, observations, closures, prev,
                 repair, reasons, at)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        ensure_schema(self.conn)

    def tearDown(self):
        self.conn.close()

    def state(self, **kw):
        kw.setdefault("repo", REPO); kw.setdefault("pr", PR); kw.setdefault("scope", SCOPE)
        return get_scope_state(self.conn, **kw)

    def obs_for(self, cause=None, round_id=None):
        return tuple(o for o in self.state().observations
                     if (cause is None or o.cause_id == cause)
                     and (round_id is None or o.round_id == round_id))

    def causes_of(self, ids):
        mapping = {}
        for group in (self.state().confirmed_open, self.state().verified_closed,
                      self.state().uncertain, self.state().non_blocking):
            mapping.update({o.obligation_id: o.cause_id for o in group})
        return {mapping[i] for i in ids}

    def test_pure_closure_condition_precedence(self):
        base = dict(prior_status="open", prior_base_sha=B1, prior_candidate_sha=C1,
                    prior_policy_id=PA1, prior_spec_id=SA1, base_sha=B1,
                    candidate_sha=C2, policy_id=PA1, spec_id=SA1)
        cases = [
            (dict(complete=True, rereported=True), "rereported_in_same_round"),
            (dict(complete=False, rereported=False), "incomplete_round"),
            (dict(complete=True, rereported=False, prior_status="verified_closed"), "already_closed"),
            (dict(complete=True, rereported=False, prior_policy_id=PA2), "context_changed"),
            (dict(complete=True, rereported=False, candidate_sha=C1), "same_candidate"),
            (dict(complete=True, rereported=False), None),
        ]
        for over, want in cases:
            with self.subTest(want=want):
                self.assertEqual(closure_rejection(**{**base, **over}), want)

    def test_pure_closure_rejects_invalid_prior_and_incomplete_context(self):
        base = dict(prior_status="open", prior_base_sha=B1, prior_candidate_sha=C1,
                    prior_policy_id=PA1, prior_spec_id=SA1, base_sha=B1,
                    candidate_sha=C2, policy_id=PA1, spec_id=SA1)
        invalid = [
            dict(prior_status=None),
            dict(prior_status="bogus"),
            dict(prior_status="OPEN"),
            dict(prior_status=""),
            dict(prior_status=123),
            dict(prior_status=None, prior_base_sha=None),
            dict(prior_base_sha=None),
            dict(prior_candidate_sha=None),
            dict(prior_policy_id=""),
            dict(prior_spec_id=" spec-v1"),
            dict(base_sha=None),
            dict(candidate_sha=""),
            dict(policy_id=None),
            dict(spec_id=42),
        ]
        for over in invalid:
            with self.subTest(over=over):
                self.assertIsNotNone(closure_rejection(
                    complete=True, rereported=False, **{**base, **over}))
        self.assertEqual(
            closure_rejection(complete=True, rereported=False,
                              **{**base, "prior_status": None}),
            "invalid_prior_status")
        self.assertEqual(
            closure_rejection(complete=True, rereported=False,
                              **{**base, "prior_base_sha": None}),
            "invalid_closure_input")
        self.assertEqual(
            closure_rejection(complete=True, rereported="yes", **base),
            "invalid_closure_input")
        self.assertEqual(
            closure_rejection(complete=1, rereported=False, **base),
            "incomplete_round")
        self.assertIsNone(
            closure_rejection(complete=True, rereported=False,
                              **{**base, "prior_status": ro.ObligationStatus.UNCERTAIN}))

    def test_identity_no_similarity_merge_multiple_observations(self):
        oa, ob = make_obligation_id(REPO, PR, CA), make_obligation_id(REPO, PR, CB)
        self.assertNotEqual(oa, make_obligation_id("acme/other", PR, CA))
        self.assertNotEqual(oa, make_obligation_id(REPO, PR + 1, CA))
        snap = record_round(self.conn, rnd(observations=(
            obs(CA, ref="finder1.1", tag="shared"), obs(CB, ref="finder1.1", tag="shared"),
            obs(CA, attempt=11, ref="finder2.2", tag="alt", sev=Severity.SHOULD_FIX),
            obs(CA, attempt=12, tag="synth"), obs(CC, attempt=12, ref="synth.2", tag="nit", sev=Severity.NIT))))
        self.assertEqual(self.causes_of(snap.confirmed_open_ids), {CA, CB})
        self.assertEqual(snap.confirmed_open_ids, {oa, ob})
        self.assertTrue(snap.shadow_only); self.assertFalse(snap.authorizes_merge)
        self.assertEqual([o.ref for o in self.obs_for(CA)],
                         ["finder1.1", "finder2.2", "synth.1"])
        st = self.state()
        self.assertEqual({o.cause_id for o in st.non_blocking}, {CC})
        self.assertEqual({o.cause_id: o.observation_count for o in st.confirmed_open}, {CA: 3, CB: 1})
        record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, prev="r1", observations=(
            obs(CC, attempt=20, tag="esc", sev=Severity.SHOULD_FIX, related=oa),)))
        got = self.obs_for(CC)
        self.assertEqual([o.related_prior_obligation_id for o in got], [None, oa])

    def test_pass_disappearance_uncertain_retained_not_reopen(self):
        oa, ob = make_obligation_id(REPO, PR, CA), make_obligation_id(REPO, PR, CB)
        record_round(self.conn, rnd(observations=(obs(CA), obs(CB, ref="synth.2", tag="b1"))))
        snap2 = record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1"))
        self.assertEqual((snap2.confirmed_open_ids, snap2.verified_closed_ids), (frozenset(), frozenset()))
        self.assertEqual(snap2.uncertain_ids, {oa, ob})
        self.assertIn("unexplained_disappearance", snap2.tracking_gaps)
        snap3 = record_round(self.conn, rnd("r3", 3, head=H3, cand=C3, verdict=RoundVerdict.PASS, prev="r2",
                                            closures=(clo(CA, cand=C3, head=H3, round_id="r3", attempt=30),)))
        self.assertEqual(snap3.verified_closed_ids, {oa}); self.assertEqual(snap3.uncertain_ids, {ob})
        snap4 = record_round(self.conn, rnd("r4", 4, head=H4, cand=C4, prev="r3",
                                            observations=(obs(CB, attempt=40, tag="b4"),)))
        self.assertEqual(snap4.confirmed_open_ids, {ob}); self.assertEqual(snap4.reopened_ids, frozenset())
        st = self.state()
        self.assertEqual([o.cause_id for o in st.confirmed_open], [CB])
        self.assertEqual(st.confirmed_open[0].reopen_count, 0)
        self.assertEqual([o.cause_id for o in st.verified_closed], [CA])

    def test_rereport_precedence_reopen_counts_and_replay(self):
        oa = make_obligation_id(REPO, PR, CA)
        record_round(self.conn, rnd(observations=(obs(CA),)))
        snap2 = record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, prev="r1",
            observations=(obs(CA, attempt=20, tag="a2"),),
            closures=(clo(CA, head=H2, round_id="r2", attempt=20),)))
        self.assertEqual(snap2.confirmed_open_ids, {oa}); self.assertEqual(snap2.verified_closed_ids, frozenset())
        self.assertIn("rereported_overrides_closure", snap2.tracking_gaps)
        closed = tuple(c for c in self.state().closures if c.round_id == "r2")
        self.assertEqual([(c.credited, c.rejection_reason) for c in closed],
                         [(False, "rereported_in_same_round")])
        record_round(self.conn, rnd("r3", 3, head=H3, cand=C3, verdict=RoundVerdict.PASS, prev="r2",
                                    closures=(clo(CA, cand=C3, head=H3, round_id="r3", attempt=30),)))
        r4 = rnd("r4", 4, head=H4, cand=C4, prev="r3", observations=(obs(CA, attempt=40, tag="a4"),))
        snap4 = record_round(self.conn, r4)
        self.assertEqual(snap4.reopened_ids, {oa}); self.assertEqual(self.causes_of(snap4.reopened_ids), {CA})
        self.assertTrue(record_round(self.conn, r4).replayed)
        self.assertEqual(self.state().reopened[0].reopen_count, 1)
        c5, c6 = _h("cand-5"), _h("cand-6")
        record_round(self.conn, rnd("r5", 5, head=_h("head-5"), cand=c5, verdict=RoundVerdict.PASS, prev="r4",
                                    closures=(clo(CA, cand=c5, head=_h("head-5"), round_id="r5", attempt=50, ref="synth.fix.2"),)))
        snap6 = record_round(self.conn, rnd("r6", 6, head=_h("head-6"), cand=c6, prev="r5",
                                            observations=(obs(CA, attempt=60, tag="a6"),)))
        self.assertEqual(snap6.reopened_ids, {oa})
        reopened = self.state().reopened[0]
        self.assertEqual((reopened.reopen_count, reopened.observation_count), (2, 4))

    def test_incomplete_and_same_candidate_do_not_close(self):
        record_round(self.conn, rnd(observations=(obs(CA),)))
        snap2 = record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, verdict=RoundVerdict.INCOMPLETE,
            complete=False, prev="r1", reasons=("unverified_snapshot",), closures=(clo(CA, head=H2, round_id="r2"),)))
        self.assertEqual(snap2.verified_closed_ids, frozenset()); self.assertEqual(snap2.uncertain_ids,
                         {make_obligation_id(REPO, PR, CA)})
        self.assertTrue({"incomplete_round", "closure_blocked_by_incomplete_round",
                         "incomplete_reason:unverified_snapshot"} <= set(snap2.tracking_gaps))
        snap3 = record_round(self.conn, rnd("r3", 3, head=H1, cand=C1, verdict=RoundVerdict.PASS, prev="r2",
                                            closures=(clo(CA, cand=C1, head=H1, round_id="r3", attempt=30),)))
        self.assertEqual(snap3.verified_closed_ids, frozenset())
        self.assertIn("same_candidate_closure", snap3.tracking_gaps)
        views = self.state().rounds
        self.assertEqual([v.decision_complete for v in views], [True, False, False])
        for v in views:
            kw = v.as_round_kwargs()
            self.assertEqual(set(kw), {"base", "head", "open_ids", "verified_closed", "complete", "repair_id"})
            self.assertFalse(kw["open_ids"] & kw["verified_closed"]); self.assertFalse(v.authorizes_merge)

    def test_context_change_gates_closure_until_reobserved(self):
        record_round(self.conn, rnd(observations=(obs(CA),)))
        snap2 = record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, policy=PA2,
            verdict=RoundVerdict.PASS, prev="r1", closures=(clo(CA, policy=PA2, head=H2, round_id="r2"),)))
        self.assertEqual(snap2.verified_closed_ids, frozenset())
        self.assertTrue({"policy_changed", "closure_blocked_by_context_change"} <= set(snap2.tracking_gaps))
        snap3 = record_round(self.conn, rnd("r3", 3, head=H3, cand=C3, base=B2, policy=PA2, spec=SA2,
            verdict=RoundVerdict.PASS, prev="r2",
            closures=(clo(CA, base=B2, cand=C3, policy=PA2, spec=SA2, head=H3, round_id="r3", attempt=30),)))
        self.assertTrue({"spec_changed", "base_changed", "closure_blocked_by_context_change"} <= set(snap3.tracking_gaps))
        record_round(self.conn, rnd("r4", 4, base=B2, head=H3, cand=C3, policy=PA2, spec=SA2, prev="r3",
                                    observations=(obs(CA, attempt=40, tag="new-ctx"),)))
        snap5 = record_round(self.conn, rnd("r5", 5, base=B2, head=H4, cand=C4, policy=PA2, spec=SA2,
            verdict=RoundVerdict.PASS, prev="r4",
            closures=(clo(CA, base=B2, cand=C4, policy=PA2, spec=SA2, head=H4, round_id="r5", attempt=50),)))
        self.assertEqual(snap5.verified_closed_ids, {make_obligation_id(REPO, PR, CA)})
        self.assertEqual(snap5.tracking_gaps, ())

    def test_foreign_and_unverified_rejected(self):
        record_round(self.conn, rnd(observations=(obs(CA),)))
        record_round(self.conn, rnd("other-r1", 1, pr=PR + 1, observations=(obs(CB, attempt=15),)))
        foreign = make_obligation_id(REPO, PR + 1, CB)
        for bad in (rnd("x1", 2, prev="r1", verified=False),
                    rnd("x2", 2, prev="r1", observations=(obs(CA, verified=False),)),
                    rnd("x3", 2, head=H2, cand=C2, prev="r1", closures=(clo(CA, head=H2, round_id="x3", verified=False),))):
            with self.assertRaises(UnverifiedProvenanceError):
                record_round(self.conn, bad)
        foreign_closures = [
            clo(CA, repo="acme/foreign"), clo(CA, pr=PR + 1), clo(CA, scope="other-scope"),
            clo(CA, base=B2), clo(CA, cand=C3), clo(CA, policy=PA2), clo(CA, spec=SA2),
            clo(CA, obl=foreign), clo(CB), clo(CA, related=foreign)]
        for i, bad in enumerate(foreign_closures):
            bound = replace(bad, head_sha=H2, round_id=f"f{i}")
            with self.subTest(case=i), self.assertRaises(ForeignEvidenceError):
                record_round(self.conn, rnd(f"f{i}", 2, head=H2, cand=C2, prev="r1", closures=(bound,)))
        for bad in (rnd("fp", 2, prev="other-r1"),
                    rnd("fo", 2, prev="r1", observations=(obs(CA, related=foreign),))):
            with self.assertRaises(ForeignEvidenceError):
                record_round(self.conn, bad)
        st = self.state()
        self.assertEqual(st.round_count, 1); self.assertEqual([o.cause_id for o in st.confirmed_open], [CA])

    def test_closure_binding_each_field_and_missing_source(self):
        record_round(self.conn, rnd(observations=(obs(CA, attempt=10),)))
        good = clo(CA, head=H2, round_id="r2", attempt=99)
        mismatches = [
            replace(good, head_sha=H1),
            replace(good, source_id="stream-beta-01"),
            replace(good, run_id="run-2"),
            replace(good, round_id="r1"),
            replace(good, base_sha=B2),
            replace(good, candidate_sha=C3),
            replace(good, policy_id=PA2),
            replace(good, spec_id=SA2),
            replace(good, scope="other-scope"),
            replace(good, repo="acme/foreign"),
            replace(good, pr=PR + 1),
        ]
        for i, bad in enumerate(mismatches):
            with self.subTest(case=i), self.assertRaises(ForeignEvidenceError):
                record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, prev="r1",
                                            verdict=RoundVerdict.PASS,
                                            closures=(bad,)))
            self.assertEqual(self.state().round_count, 1)
            self.assertEqual(self.state().verified_closed, ())
        for field in ("head_sha", "source_id", "run_id", "round_id"):
            with self.subTest(missing=field), self.assertRaises(ValidationError):
                record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, prev="r1",
                                            verdict=RoundVerdict.PASS,
                                            closures=(replace(good, **{field: ""}),)))
        with self.assertRaises(ValidationError):
            record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, prev="r1",
                                        verdict=RoundVerdict.PASS,
                                        closures=(replace(good, source_id=None),)))
        snap = record_round(self.conn, rnd("r2", 2, head=H2, cand=C2, prev="r1",
                                           verdict=RoundVerdict.PASS,
                                           closures=(good,)))
        self.assertEqual(snap.verified_closed_ids, {make_obligation_id(REPO, PR, CA)})

    def test_closure_previous_run_and_unconfirmed_obligations_rejected(self):
        record_round(self.conn, rnd(run="run-1", observations=(
            obs(CA, attempt=10),
            obs(CC, attempt=11, ref="synth.2", tag="nit", sev=Severity.NIT),
        )))
        previous_run = clo(CA, head=H2, round_id="r2", run="run-1", attempt=20)
        with self.assertRaises(ForeignEvidenceError):
            record_round(self.conn, rnd("r2", 2, run="run-2", head=H2, cand=C2,
                                        verdict=RoundVerdict.PASS, prev="r1",
                                        closures=(previous_run,)))
        never_seen = clo(CB, head=H2, round_id="r2", run="run-2", attempt=20)
        with self.assertRaises(ForeignEvidenceError):
            record_round(self.conn, rnd("r2", 2, run="run-2", head=H2, cand=C2,
                                        verdict=RoundVerdict.PASS, prev="r1",
                                        closures=(never_seen,)))
        non_blocking = clo(CC, head=H2, round_id="r2", run="run-2", attempt=20)
        with self.assertRaises(ForeignEvidenceError):
            record_round(self.conn, rnd("r2", 2, run="run-2", head=H2, cand=C2,
                                        verdict=RoundVerdict.PASS, prev="r1",
                                        closures=(non_blocking,)))
        self.assertEqual(self.state().round_count, 1)
        self.assertEqual(self.state().verified_closed, ())

    def test_history_replay_consistency_and_atomic_conflict(self):
        r1 = rnd(observations=(obs(CA, attempt=10),))
        r2 = rnd("r2", 2, run="run-2", head=H2, cand=C2, verdict=RoundVerdict.PASS,
                 prev="r1", closures=(clo(CA, head=H2, round_id="r2", run="run-2",
                                          attempt=77),))
        record_round(self.conn, r1)
        snap2 = record_round(self.conn, r2)
        self.assertEqual(snap2.verified_closed_ids, {make_obligation_id(REPO, PR, CA)})
        before = self.state()
        self.assertTrue(record_round(self.conn, r1).replayed)
        self.assertTrue(record_round(self.conn, r2).replayed)
        after = self.state()
        self.assertEqual(after.round_count, before.round_count)
        self.assertEqual(after.tracking_gaps, before.tracking_gaps)
        self.assertEqual(
            [(c.round_id, c.credited, c.rejection_reason) for c in after.closures],
            [(c.round_id, c.credited, c.rejection_reason) for c in before.closures])
        self.assertEqual([o.cause_id for o in after.verified_closed], [CA])
        conflict = replace(r2, closures=(replace(r2.closures[0], evidence_digest=_d("other-evidence")),))
        with self.assertRaises(RoundConflictError):
            record_round(self.conn, conflict)
        final = self.state()
        self.assertEqual(final.round_count, before.round_count)
        self.assertEqual([o.cause_id for o in final.verified_closed], [CA])
        self.assertEqual(final.closures[0].evidence_digest, before.closures[0].evidence_digest)

    def test_atomic_rollback_trigger_and_caller_transaction(self):
        record_round(self.conn, rnd(observations=(obs(CA),)))
        with self.assertRaises(ForeignEvidenceError):
            record_round(self.conn, rnd("r2-bad", 2, head=H2, cand=C2, prev="r1", observations=(
                obs(CB, attempt=20, tag="ok"), obs(CC, attempt=20, ref="synth.2", tag="bad",
                related=make_obligation_id("acme/other", 99, CA)))))
        self.conn.execute("CREATE TEMP TRIGGER fail_obs BEFORE INSERT ON obligation_observations"
                          " WHEN NEW.ref='synth.boom' BEGIN SELECT RAISE(ABORT,'boom'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            record_round(self.conn, rnd("r2-db", 2, head=H2, cand=C2, prev="r1", observations=(
                obs(CB, attempt=20, tag="ok"), obs(CC, attempt=20, ref="synth.boom", tag="boom"))))
        self.conn.execute("DROP TRIGGER temp.fail_obs")
        self.assertEqual(len(self.state().rounds), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM obligations WHERE cause_id=?", (CB,)).fetchone()[0], 0)
        self.conn.execute("CREATE TEMP TABLE caller_work (v TEXT)")
        self.conn.execute("BEGIN"); self.conn.execute("INSERT INTO caller_work VALUES ('keep')")
        with self.assertRaises(ForeignEvidenceError):
            record_round(self.conn, rnd("r2-nested", 2, head=H2, cand=C2, prev="r1", closures=(clo(CB, head=H2, round_id="r2-nested"),)))
        self.conn.execute("COMMIT")
        self.assertEqual(self.conn.execute("SELECT v FROM caller_work").fetchall(), [("keep",)])
        self.assertEqual(self.state().round_count, 1)

    def test_idempotent_conflicts_and_ordering(self):
        r1 = rnd(observations=(obs(CA), obs(CB, ref="synth.2", tag="b1")))
        snap = record_round(self.conn, r1)
        replay = record_round(self.conn, replace(r1, observations=tuple(reversed(r1.observations))))
        self.assertTrue(replay.replayed); self.assertEqual(replay.payload_sha256, snap.payload_sha256)
        self.assertEqual(len(self.obs_for()), 2)
        for bad, err in ((replace(r1, head_sha=H2), RoundConflictError),
                         (rnd("dup-seq", 1), RoundConflictError),
                         (rnd("r2-ref", 2, prev="r1", observations=(
                             obs(CA, attempt=20, tag="d1"), obs(CB, attempt=20, tag="d2"))), RoundConflictError),
                         (rnd("r4-self", 4, prev="r4-self"), RoundOrderingError)):
            with self.assertRaises(err):
                record_round(self.conn, bad)
        snap3 = record_round(self.conn, rnd("r3", 3, head=H2, cand=C2, prev="r1"))
        self.assertIn("sequence_gap", snap3.tracking_gaps)
        self.assertTrue(record_round(self.conn, r1).replayed)  # late replay still ok
        for bad in (rnd("r2-late", 2, prev="r1"), rnd("r4-fork", 4, prev="r1")):
            with self.assertRaises(RoundOrderingError):
                record_round(self.conn, bad)

    def test_persistence_new_run_and_history_breaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.sqlite3"
            c1 = sqlite3.connect(path)
            try:
                ensure_schema(c1)
                record_round(c1, rnd(observations=(obs(CA),)))
            finally:
                c1.close()
            c2 = sqlite3.connect(path, isolation_level=None)
            try:
                snap = record_round(c2, rnd("r2", 2, run="run-2", head=H2, cand=C2,
                                            verdict=RoundVerdict.PASS, prev=None))
                self.assertIn("missing_predecessor_link", snap.tracking_gaps)
                self.assertEqual(snap.uncertain_ids, {make_obligation_id(REPO, PR, CA)})
                st = get_scope_state(c2, repo=REPO, pr=PR, scope=SCOPE)
                self.assertFalse(st.history_intact); self.assertEqual(len(st.uncertain), 1)
                other = record_round(c2, rnd("other-r5", 5, scope="merge-gate", prev="vanished-r4"))
                self.assertTrue({"missing_initial_rounds", "unverified_predecessor"} <= set(other.tracking_gaps))
            finally:
                c2.close()

    def test_two_connections_race_and_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "race.sqlite3"
            init = sqlite3.connect(path); init.execute("PRAGMA journal_mode=WAL")
            ensure_schema(init); init.close()

            def race(make):
                barrier, out, errs = threading.Barrier(2), [], []
                def work(arg):
                    conn = sqlite3.connect(path, timeout=5.0)
                    try:
                        barrier.wait(); out.append(make(arg, conn))
                    except BaseException as exc:
                        errs.append(type(exc).__name__)
                    finally:
                        conn.close()
                ts = [threading.Thread(target=work, args=(a,)) for a in ("a", "b")]
                [t.start() for t in ts]; [t.join() for t in ts]
                self.assertEqual(errs, [], out)
                return sorted(map(str, out))

            r1 = rnd(observations=(obs(CA),))
            self.assertEqual(race(lambda _a, c: record_round(c, r1).replayed), ["False", "True"])
            def conflict(arg, conn):
                try:
                    record_round(conn, rnd(f"r2-{arg}", 2, head=_h(f"h-{arg}"), cand=_h(f"c-{arg}"), prev="r1"))
                    return "ok"
                except RoundConflictError:
                    return "conflict"
            self.assertEqual(race(conflict), ["conflict", "ok"])
            def same_id(arg, conn):
                try:
                    record_round(conn, rnd("r3-same", 3, head=_h(f"sh-{arg}"), cand=_h(f"sc-{arg}")))
                    return "ok"
                except RoundConflictError:
                    return "conflict"
            self.assertEqual(race(same_id), ["conflict", "ok"])
            a = sqlite3.connect(path, timeout=5.0); b = sqlite3.connect(path, timeout=0.05)
            try:
                a.execute("BEGIN IMMEDIATE")
                with self.assertRaises(sqlite3.OperationalError):
                    record_round(b, rnd("r4-locked", 4, head=H4, cand=C4))
                self.assertFalse(b.in_transaction); a.execute("COMMIT")
                self.assertFalse(record_round(b, rnd("r4-locked", 4, head=H4, cand=C4)).replayed)
                self.assertIsNone(b.row_factory)
            finally:
                a.close(); b.close()

    def test_invalid_scalars_paths_tokens_and_uninitialized(self):
        raw = sqlite3.connect(":memory:")
        try:
            with self.assertRaises(LedgerError):
                get_scope_state(raw, repo=REPO, pr=PR, scope=SCOPE)
        finally:
            raw.close()
        with self.assertRaises(ValidationError):
            ensure_schema("nope")  # type: ignore[arg-type]
        bad = [
            rnd(rid=""), rnd(rid=" r1 "), rnd(rid="r1\n"), rnd(seq=0), rnd(seq=True), rnd(pr=0),
            rnd(pr=False), rnd(complete=1), rnd(verified=1), rnd(at=(-5)), rnd(at=True),
            rnd(verdict="unknown"), rnd(verdict=RoundVerdict.INCOMPLETE, complete=True),
            rnd(complete=True, reasons=("x",)), rnd(complete=False, reasons=("dup", "dup")),
            rnd(repo="/tmp/x"), rnd(repo="C:\\x"), rnd(repo="~/x"), rnd(repo="file:///x"),
            rnd(repo="acme/../x"), rnd(policy="/etc/p"), rnd(spec="C:/s"),
            rnd(source="ghp_1234567890abcdef"), rnd(run="github_pat_1234567890"),
            rnd(policy="sk-proj-1234567890abcdef"), rnd(spec="AKIAIOSFODNN7EXAMPLE"),
            rnd(repair="Bearer secret-token"), rnd(base="deadbeef"), rnd(head="A" * 40),
            rnd(cand="g" * 40), rnd(observations=(obs("bad-cause"),)), rnd(observations=(obs("a/b"),)),
            rnd(observations=(obs("a/b/c/d"),)), rnd(observations=(obs("rule-v1/bad prose/x"),)),
            rnd(observations=(obs(attempt=0),)), rnd(observations=(obs(attempt=True),)),
            rnd(observations=(obs(ref="/abs/path.py"),)), rnd(observations=(obs(sev="CRITICAL"),)),
            rnd(observations=(Observation(CA, 10, "synth.1", "not-a-sha", Severity.BLOCKER, True),)),
        ]
        bad[9] = rnd(at=-5)
        for i, case in enumerate(bad):
            with self.subTest(case=i), self.assertRaises(ValidationError):
                record_round(self.conn, case)
        snap = record_round(self.conn, rnd(observations=(obs(CC),)))
        self.assertEqual(self.causes_of(snap.confirmed_open_ids), {CC})  # 'token' in a cause is fine

    def test_scope_state_clean_history_does_not_report_no_rounds_recorded(self):
        empty = self.state()
        self.assertEqual(empty.tracking_gaps, ("no_rounds_recorded",))
        self.assertEqual(empty.latest_round_gaps, ("no_rounds_recorded",))
        self.assertFalse(empty.history_intact)
        record_round(self.conn, rnd(verdict=RoundVerdict.PASS))
        snap = self.state()
        self.assertEqual(snap.round_count, 1)
        self.assertEqual(snap.rounds[-1].tracking_gaps, ())
        self.assertEqual(snap.tracking_gaps, ())
        self.assertEqual(snap.latest_round_gaps, ())
        self.assertTrue(snap.history_intact)

    def test_scope_state_reads_one_snapshot_across_committed_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshot.sqlite3"
            setup = sqlite3.connect(path)
            try:
                setup.execute("PRAGMA journal_mode=WAL")
                ensure_schema(setup)
                record_round(setup, rnd(observations=(obs(CA),)))
            finally:
                setup.close()
            reader = sqlite3.connect(path, timeout=5.0)
            fired = []

            def commit_mid_read(sql):
                if not fired and "FROM obligation_closures" in sql and "WHERE q.repo" in sql:
                    fired.append(sql)
                    writer = sqlite3.connect(path, timeout=5.0)
                    try:
                        record_round(writer, rnd(
                            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
                            closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20),)))
                    finally:
                        writer.close()

            reader.set_trace_callback(commit_mid_read)
            try:
                state = get_scope_state(reader, repo=REPO, pr=PR, scope=SCOPE)
            finally:
                reader.set_trace_callback(None)
                reader.close()
            self.assertEqual(len(fired), 1)
            self.assertEqual(state.round_count, 1)
            self.assertEqual(state.verified_closed, ())
            check = sqlite3.connect(path)
            try:
                fresh = get_scope_state(check, repo=REPO, pr=PR, scope=SCOPE)
            finally:
                check.close()
            self.assertEqual(fresh.round_count, 2)
            self.assertEqual([o.cause_id for o in fresh.verified_closed], [CA])

    def test_commit_failure_rolls_back_before_caller_commit_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "commit.sqlite3"
            writer = sqlite3.connect(path, timeout=0.05)
            blocker = sqlite3.connect(path, timeout=5.0)
            blocker.isolation_level = None
            try:
                ensure_schema(writer)
                record_round(writer, rnd(observations=(obs(CA),)))
                held = []

                def hold_reader(sql):
                    if sql.strip().upper() == "COMMIT" and not held:
                        blocker.execute("BEGIN")
                        blocker.execute("SELECT COUNT(*) FROM obligations").fetchone()
                        held.append(True)

                writer.set_trace_callback(hold_reader)
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        record_round(writer, rnd(
                            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
                            closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20),)))
                finally:
                    writer.set_trace_callback(None)
                self.assertEqual(len(held), 1)
                failed_in_tx = writer.in_transaction
                blocker.execute("ROLLBACK")
                writer.commit()
                state = get_scope_state(writer, repo=REPO, pr=PR, scope=SCOPE)
                self.assertFalse(failed_in_tx)
                self.assertFalse(writer.in_transaction)
                self.assertEqual(state.round_count, 1)
                self.assertEqual(state.verified_closed, ())
            finally:
                blocker.close()
                writer.close()

    def test_ambiguous_closure_identity_rejected_in_either_order(self):
        record_round(self.conn, rnd(observations=(obs(CA), obs(CB, ref="synth.2", tag="b1"))))
        evidence_a = clo(CA, head=H2, cand=C2, round_id="r2", attempt=20, tag="evidence-a")
        evidence_b = replace(evidence_a, evidence_digest=_d("evidence-b"))
        for ordered in ((evidence_a, evidence_b), (evidence_b, evidence_a)):
            with self.subTest(ordered=ordered):
                with self.assertRaises(RoundConflictError):
                    record_round(self.conn, rnd(
                        "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
                        closures=ordered))
        self.assertEqual(self.state().round_count, 1)
        self.assertEqual(self.state().verified_closed, ())
        valid = rnd(
            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
            closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20, tag="evidence-a"),
                      clo(CB, head=H2, cand=C2, round_id="r2", attempt=21,
                          ref="synth.fix.2", tag="evidence-b")))
        snap = record_round(self.conn, valid)
        replay = record_round(self.conn, replace(valid, closures=tuple(reversed(valid.closures))))
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.payload_sha256, snap.payload_sha256)
        self.assertEqual({o.cause_id for o in self.state().verified_closed}, {CA, CB})

    def test_same_candidate_rereview_keeps_candidate_closures_for_progress(self):
        oa = make_obligation_id(REPO, PR, CA)
        record_round(self.conn, rnd(observations=(obs(CA),)))
        record_round(self.conn, rnd(
            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
            closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20),)))
        record_round(self.conn, rnd(
            "r3", 3, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r2"))
        state = self.state()
        self.assertEqual(state.rounds[-1].tracking_gaps, ())
        self.assertEqual(state.rounds[-1].verified_closed_ids, {oa})
        self.assertEqual(state.rounds[-1].as_round_kwargs()["verified_closed"], {oa})
        rows = tuple(rd.Round(**kw) for kw in state.decision_rounds())
        self.assertIs(rd.progress(rows), rd.Progress.ACTIVE)

    def test_pure_closure_rejection_rejects_internal_whitespace(self):
        base = dict(prior_status="open", prior_base_sha=B1, prior_candidate_sha=C1,
                    prior_policy_id=PA1, prior_spec_id=SA1, base_sha=B1,
                    candidate_sha=C2, policy_id=PA1, spec_id=SA1)
        self.assertIsNone(closure_rejection(complete=True, rereported=False, **base))
        for prior, current in (("prior_policy_id", "policy_id"),
                               ("prior_spec_id", "spec_id"),
                               ("prior_base_sha", "base_sha")):
            for ws in (" ", "\t", "\n"):
                value = f"policy{ws}v1"
                with self.subTest(pair=(prior, current), whitespace=repr(ws)):
                    self.assertEqual(
                        closure_rejection(complete=True, rereported=False,
                                          **{**base, prior: value, current: value}),
                        "invalid_closure_input")
        for prior_candidate, candidate in (("cand A", "cand B"), ("cand\tv1", "cand\tv2")):
            with self.subTest(candidate=(prior_candidate, candidate)):
                self.assertEqual(
                    closure_rejection(complete=True, rereported=False,
                                      **{**base, "prior_candidate_sha": prior_candidate,
                                         "candidate_sha": candidate}),
                    "invalid_closure_input")
        self.assertEqual(
            closure_rejection(complete=True, rereported=False,
                              **{**base, "prior_policy_id": "policy v1"}),
            "invalid_closure_input")

    def test_identical_candidate_recurrence_invalidates_cached_closure(self):
        oa = make_obligation_id(REPO, PR, CA)
        record_round(self.conn, rnd(observations=(obs(CA),)))
        closed = record_round(self.conn, rnd(
            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
            closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20),)))
        self.assertEqual(closed.verified_closed_ids, {oa})
        snap3 = record_round(self.conn, rnd(
            "r3", 3, head=H2, cand=C2, verdict=RoundVerdict.FAIL, prev="r2",
            observations=(obs(CA, attempt=30, tag="recurrence"),)))
        self.assertEqual(snap3.confirmed_open_ids, {oa})
        self.assertEqual(snap3.verified_closed_ids, frozenset())
        self.assertEqual(snap3.tracking_gaps, ())
        self.assertTrue(snap3.decision_complete)
        self.assertFalse(snap3.confirmed_open_ids & snap3.verified_closed_ids)
        state3 = self.state()
        self.assertEqual([o.cause_id for o in state3.confirmed_open], [CA])
        self.assertEqual([o.cause_id for o in state3.reopened], [CA])
        self.assertEqual(state3.reopened[0].reopen_count, 1)
        snap4 = record_round(self.conn, rnd(
            "r4", 4, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r3"))
        self.assertEqual(snap4.confirmed_open_ids, frozenset())
        self.assertEqual(snap4.verified_closed_ids, frozenset())
        self.assertEqual(snap4.uncertain_ids, {oa})
        self.assertIn("unexplained_disappearance", snap4.tracking_gaps)
        state = self.state()
        self.assertEqual([o.cause_id for o in state.confirmed_open], [])
        self.assertEqual([o.cause_id for o in state.verified_closed], [])
        self.assertEqual([o.cause_id for o in state.uncertain], [CA])
        self.assertEqual(state.uncertain[0].reopen_count, 1)
        self.assertEqual(state.rounds[1].verified_closed_ids, {oa})
        self.assertEqual([(c.round_id, c.credited, c.rejection_reason) for c in state.closures],
                         [("r2", True, None)])
        for view in state.rounds:
            kw = view.as_round_kwargs()
            self.assertFalse(kw["open_ids"] & kw["verified_closed"])
            converted = rd.Round(**kw)
            self.assertFalse(converted.open_ids & converted.verified_closed)

    def test_recurrence_multiple_ids_and_subsequent_scans(self):
        oa, ob = make_obligation_id(REPO, PR, CA), make_obligation_id(REPO, PR, CB)
        record_round(self.conn, rnd(observations=(
            obs(CA, attempt=10), obs(CB, attempt=11, ref="synth.2", tag="b1"))))
        closed = record_round(self.conn, rnd(
            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
            closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20),
                      clo(CB, head=H2, cand=C2, round_id="r2", attempt=21,
                          ref="synth.fix.2", tag="evidence-b"))))
        self.assertEqual(closed.verified_closed_ids, {oa, ob})
        snap3 = record_round(self.conn, rnd(
            "r3", 3, head=H2, cand=C2, verdict=RoundVerdict.FAIL, prev="r2",
            observations=(obs(CA, attempt=30, tag="a-recur"),)))
        self.assertEqual(snap3.confirmed_open_ids, {oa})
        self.assertEqual(snap3.verified_closed_ids, {ob})
        self.assertFalse(snap3.confirmed_open_ids & snap3.verified_closed_ids)
        snap4 = record_round(self.conn, rnd(
            "r4", 4, head=H2, cand=C2, verdict=RoundVerdict.INCOMPLETE,
            complete=False, prev="r3", reasons=("partial_scan",)))
        self.assertEqual(snap4.confirmed_open_ids, frozenset())
        self.assertEqual(snap4.verified_closed_ids, {ob})
        self.assertEqual(snap4.uncertain_ids, {oa})
        self.assertFalse(snap4.uncertain_ids & snap4.verified_closed_ids)
        self.assertFalse(snap4.decision_complete)
        snap5 = record_round(self.conn, rnd(
            "r5", 5, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r4"))
        self.assertEqual(snap5.confirmed_open_ids, frozenset())
        self.assertEqual(snap5.verified_closed_ids, {ob})
        self.assertEqual(snap5.uncertain_ids, {oa})
        self.assertFalse(snap5.uncertain_ids & snap5.verified_closed_ids)
        state = self.state()
        self.assertEqual(([o.cause_id for o in state.confirmed_open],
                          [o.cause_id for o in state.verified_closed],
                          [o.cause_id for o in state.uncertain]),
                         ([], [CB], [CA]))

    def test_recurrence_requires_new_acceptable_evidence(self):
        oa = make_obligation_id(REPO, PR, CA)
        record_round(self.conn, rnd(observations=(obs(CA),)))
        record_round(self.conn, rnd(
            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
            closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20),)))
        snap3 = record_round(self.conn, rnd(
            "r3", 3, head=H2, cand=C2, verdict=RoundVerdict.FAIL, prev="r2",
            observations=(obs(CA, attempt=30, tag="new-finding"),)))
        self.assertEqual((snap3.confirmed_open_ids, snap3.verified_closed_ids),
                         ({oa}, frozenset()))
        snap4 = record_round(self.conn, rnd(
            "r4", 4, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r3",
            closures=(clo(CA, head=H2, cand=C2, round_id="r4", attempt=40,
                          ref="synth.fix.2", tag="same-candidate"),)))
        self.assertEqual(snap4.confirmed_open_ids, frozenset())
        self.assertEqual(snap4.verified_closed_ids, frozenset())
        self.assertIn("same_candidate_closure", snap4.tracking_gaps)
        self.assertEqual([o.cause_id for o in self.state().verified_closed], [])
        snap5 = record_round(self.conn, rnd(
            "r5", 5, head=H3, cand=C3, verdict=RoundVerdict.PASS, prev="r4",
            closures=(clo(CA, head=H3, cand=C3, round_id="r5", attempt=50,
                          ref="synth.fix.3", tag="renewed-evidence"),)))
        self.assertEqual(snap5.verified_closed_ids, {oa})
        self.assertEqual(snap5.tracking_gaps, ())
        state = self.state()
        self.assertEqual([o.cause_id for o in state.verified_closed], [CA])
        self.assertEqual(state.verified_closed[0].reopen_count, 1)
        self.assertEqual([(c.round_id, c.credited, c.rejection_reason)
                          for c in state.closures],
                         [("r2", True, None), ("r4", False, "same_candidate"),
                          ("r5", True, None)])
        for kw in state.decision_rounds():
            self.assertFalse(kw["open_ids"] & kw["verified_closed"])
            converted = rd.Round(**kw)
            self.assertFalse(converted.open_ids & converted.verified_closed)

    def test_recurrence_direct_decision_conversion(self):
        oa = make_obligation_id(REPO, PR, CA)
        record_round(self.conn, rnd(observations=(obs(CA),)))
        record_round(self.conn, rnd(
            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
            closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20),)))
        snap3 = record_round(self.conn, rnd(
            "r3", 3, head=H3, cand=C3, verdict=RoundVerdict.FAIL, prev="r2",
            observations=(obs(CA, attempt=30, tag="new-head-finding"),)))
        self.assertEqual((snap3.confirmed_open_ids, snap3.verified_closed_ids),
                         ({oa}, frozenset()))
        snap4 = record_round(self.conn, rnd(
            "r4", 4, head=H4, cand=C4, verdict=RoundVerdict.PASS, prev="r3",
            closures=(clo(CA, head=H4, cand=C4, round_id="r4", attempt=40,
                          ref="synth.fix.2", tag="new-head-evidence"),)))
        self.assertEqual(snap4.verified_closed_ids, {oa})
        state = self.state()
        rows = tuple(rd.Round(**kw) for kw in state.decision_rounds())
        for row in rows:
            self.assertFalse(row.open_ids & row.verified_closed)
        self.assertIs(rd.progress(rows), rd.Progress.ACTIVE)

    def test_late_supplement_reprojects_subsequent_candidate_and_reopen(self):
        oa = make_obligation_id(REPO, PR, CA)
        record_round(self.conn, rnd(observations=(obs(CA),)))
        snap2 = record_round(self.conn, rnd(
            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1"))
        self.assertEqual(snap2.uncertain_ids, {oa})
        self.assertEqual(snap2.verified_closed_ids, frozenset())
        record_round(self.conn, rnd(
            "r3", 3, head=H3, cand=C3, prev="r2",
            observations=(obs(CA, attempt=30, tag="recurrence"),)))
        late = rnd(
            "r4", 4, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r3",
            closures=(clo(CA, head=H2, cand=C2, round_id="r4", attempt=40),))
        snap4 = record_round(self.conn, late)
        self.assertEqual(snap4.verified_closed_ids, {oa})
        state = self.state()
        self.assertEqual(state.latest_round_id, "r3")
        latest = state.rounds[-1]
        self.assertEqual((latest.round_id, latest.round_seq), ("r3", 3))
        self.assertEqual(latest.confirmed_open_ids, {oa})
        self.assertEqual(latest.verified_closed_ids, frozenset())
        self.assertEqual(latest.reopened_ids, {oa})
        self.assertEqual(latest.tracking_gaps, ())
        self.assertTrue(latest.decision_complete)
        self.assertEqual([o.cause_id for o in state.confirmed_open], [CA])
        self.assertEqual(state.confirmed_open[0].reopen_count, 1)
        self.assertEqual([o.cause_id for o in state.reopened], [CA])
        self.assertEqual(state.verified_closed, ())
        self.assertEqual([(c.round_id, c.credited) for c in state.closures], [("r4", True)])
        replay = record_round(self.conn, late)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.payload_sha256, snap4.payload_sha256)
        self.assertTrue(record_round(self.conn, rnd(observations=(obs(CA),))).replayed)
        after = self.state()
        self.assertEqual(after.latest_round_id, "r3")
        self.assertEqual(after.confirmed_open[0].reopen_count, 1)
        record_round(self.conn, rnd(
            "r5", 5, head=H4, cand=C4, verdict=RoundVerdict.PASS, prev="r4",
            closures=(clo(CA, head=H4, cand=C4, round_id="r5", attempt=50),)))
        snap6 = record_round(self.conn, rnd(
            "r6", 6, head=_h("head-5"), cand=_h("cand-5"), prev="r5",
            observations=(obs(CA, attempt=60, tag="second-recurrence"),)))
        self.assertEqual(snap6.reopened_ids, {oa})
        state = self.state()
        self.assertEqual(state.confirmed_open[0].reopen_count, 2)
        rows = tuple(rd.Round(**kw) for kw in state.decision_rounds())
        self.assertIs(rd.progress(rows), rd.Progress.RECURRENT)
        for view in state.rounds:
            kw = view.as_round_kwargs()
            self.assertFalse(kw["open_ids"] & kw["verified_closed"])

    def test_late_supplement_multiple_ids_preserves_missing_and_other_obligations(self):
        oa, ob = make_obligation_id(REPO, PR, CA), make_obligation_id(REPO, PR, CB)
        record_round(self.conn, rnd(observations=(
            obs(CA, attempt=10), obs(CB, attempt=11, ref="synth.2", tag="b1"))))
        snap2 = record_round(self.conn, rnd(
            "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1"))
        self.assertEqual(snap2.confirmed_open_ids, frozenset())
        self.assertEqual(snap2.verified_closed_ids, frozenset())
        self.assertEqual(snap2.uncertain_ids, {oa, ob})
        self.assertIn("unexplained_disappearance", snap2.tracking_gaps)
        state2 = self.state()
        self.assertEqual(state2.confirmed_open, ())
        self.assertEqual(state2.verified_closed, ())
        self.assertEqual({o.cause_id for o in state2.uncertain}, {CA, CB})
        record_round(self.conn, rnd(
            "r3", 3, head=H3, cand=C3, prev="r2",
            observations=(obs(CA, attempt=30, tag="recurrence"),)))
        late_a = rnd(
            "r4", 4, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r3",
            closures=(clo(CA, head=H2, cand=C2, round_id="r4", attempt=40),))
        snap4 = record_round(self.conn, late_a)
        self.assertEqual(snap4.verified_closed_ids, {oa})
        self.assertEqual(snap4.uncertain_ids, {ob})
        state4 = self.state()
        self.assertEqual([o.cause_id for o in state4.confirmed_open], [CA])
        self.assertEqual(state4.confirmed_open[0].reopen_count, 1)
        self.assertEqual([o.cause_id for o in state4.uncertain], [CB])
        self.assertEqual(state4.verified_closed, ())
        late_b = rnd(
            "r5", 5, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r4",
            closures=(clo(CB, head=H2, cand=C2, round_id="r5", attempt=51,
                          ref="synth.fix.2", tag="evidence-b"),))
        snap5 = record_round(self.conn, late_b)
        self.assertEqual(snap5.verified_closed_ids, {oa, ob})
        state5 = self.state()
        self.assertEqual([o.cause_id for o in state5.confirmed_open], [CA])
        self.assertEqual(state5.confirmed_open[0].reopen_count, 1)
        self.assertEqual([o.cause_id for o in state5.verified_closed], [CB])
        self.assertEqual(state5.uncertain, ())
        duplicate = rnd(
            "r6", 6, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r5",
            closures=(clo(CA, head=H2, cand=C2, round_id="r6", attempt=40),))
        snap6 = record_round(self.conn, duplicate)
        self.assertEqual(snap6.verified_closed_ids, {oa, ob})
        state6 = self.state()
        self.assertEqual([o.cause_id for o in state6.confirmed_open], [CA])
        self.assertEqual(state6.confirmed_open[0].reopen_count, 1)
        self.assertEqual([o.cause_id for o in state6.verified_closed], [CB])
        self.assertEqual(
            [(c.round_id, c.credited, c.rejection_reason) for c in state6.closures],
            [("r4", True, None), ("r5", True, None), ("r6", False, "already_closed")])
        self.assertTrue(record_round(self.conn, duplicate).replayed)
        self.assertEqual(self.state().confirmed_open[0].reopen_count, 1)

    def test_candidate_proof_binds_full_context_and_flags_context_conflicts(self):
        oa = make_obligation_id(REPO, PR, CA)
        variants = (
            ("cand", dict(cand=C3)),
            ("policy", dict(policy=PA2)),
            ("spec", dict(spec=SA2)),
            ("repair", dict(repair="repair-2")),
        )
        for name, override in variants:
            with self.subTest(conflict=name):
                conn = sqlite3.connect(":memory:")
                try:
                    ensure_schema(conn)
                    record_round(conn, rnd(observations=(obs(CA),)))
                    closed = record_round(conn, rnd(
                        "r2", 2, head=H2, cand=C2, verdict=RoundVerdict.PASS, prev="r1",
                        closures=(clo(CA, head=H2, cand=C2, round_id="r2", attempt=20),)))
                    self.assertEqual(closed.verified_closed_ids, {oa})
                    snap3 = record_round(conn, rnd(
                        "r3", 3, head=H2, verdict=RoundVerdict.PASS, prev="r2", **override))
                    self.assertEqual(snap3.verified_closed_ids, frozenset())
                    self.assertEqual(snap3.confirmed_open_ids, frozenset())
                    self.assertIn("candidate_context_conflict", snap3.tracking_gaps)
                    self.assertFalse(snap3.decision_complete)
                    state = get_scope_state(conn, repo=REPO, pr=PR, scope=SCOPE)
                    self.assertEqual(state.rounds[-1].verified_closed_ids, frozenset())
                    self.assertIn("candidate_context_conflict", state.latest_round_gaps)
                    self.assertEqual(
                        [(c.round_id, c.credited) for c in state.closures], [("r2", True)])
                    rows = tuple(rd.Round(**kw) for kw in state.decision_rounds())
                    self.assertIsNot(rd.progress(rows), rd.Progress.ACTIVE)
                    for view in state.rounds:
                        kw = view.as_round_kwargs()
                        self.assertFalse(kw["open_ids"] & kw["verified_closed"])
                finally:
                    conn.close()

    def test_late_ordering_matrix_matches_decision(self):
        oa = make_obligation_id(REPO, PR, CA)
        H5, C5 = _h("head-5"), _h("cand-5")
        ideal = (
            rd.Round(B1, H1, frozenset({oa})),
            rd.Round(B1, H2, frozenset(), frozenset({oa})),
            rd.Round(B1, H3, frozenset({oa})),
            rd.Round(B1, H4, frozenset(), frozenset({oa})),
            rd.Round(B1, H5, frozenset({oa})),
        )
        self.assertIs(rd.progress(ideal), rd.Progress.RECURRENT)
        for late_h2 in (False, True):
            for late_h4 in (False, True):
                with self.subTest(late_h2=late_h2, late_h4=late_h4):
                    conn = sqlite3.connect(":memory:")
                    try:
                        ensure_schema(conn)
                        heads = ((H1, C1), (H2, C2), (H3, C3), (H4, C4), (H5, C5))
                        for index, (head, cand) in enumerate(heads, start=1):
                            rid = f"r{index}"
                            prev = None if index == 1 else f"r{index - 1}"
                            observations = (
                                (obs(CA, attempt=10 + index, tag=f"a{index}"),)
                                if index % 2 == 1 else ())
                            closures = ()
                            if index in (2, 4) and not (
                                    (index == 2 and late_h2) or (index == 4 and late_h4)):
                                closures = (clo(
                                    CA, head=head, cand=cand, round_id=rid,
                                    attempt=20 + index, ref=f"synth.fix.{index}",
                                    tag=f"evidence-{index}"),)
                            record_round(conn, rnd(
                                rid, index, head=head, cand=cand, verdict=RoundVerdict.PASS
                                if not observations else RoundVerdict.FAIL,
                                prev=prev, observations=observations, closures=closures))
                        seq, prev_id = 5, "r5"
                        for index, late in ((2, late_h2), (4, late_h4)):
                            if not late:
                                continue
                            seq += 1
                            rid = f"late-{index}"
                            head, cand = heads[index - 1]
                            closure = clo(
                                CA, head=head, cand=cand, round_id=rid,
                                attempt=40 + index, ref=f"synth.fix.{index}",
                                tag=f"evidence-{index}")
                            record_round(conn, rnd(
                                rid, seq, head=head, cand=cand, verdict=RoundVerdict.PASS,
                                prev=prev_id, closures=(closure,)))
                            prev_id = rid
                        state = get_scope_state(conn, repo=REPO, pr=PR, scope=SCOPE)
                        rows = tuple(rd.Round(**kw) for kw in state.decision_rounds())
                        self.assertIs(rd.progress(rows), rd.Progress.RECURRENT)
                        self.assertEqual(state.latest_round_id, "r5")
                        latest = state.rounds[-1]
                        self.assertEqual(latest.head_sha, H5)
                        self.assertEqual(latest.confirmed_open_ids, {oa})
                        self.assertEqual(latest.verified_closed_ids, frozenset())
                        self.assertEqual(latest.reopened_ids, {oa})
                        self.assertEqual(latest.tracking_gaps, ())
                        self.assertEqual([o.cause_id for o in state.confirmed_open], [CA])
                        self.assertEqual(state.confirmed_open[0].reopen_count, 2)
                        self.assertEqual(state.verified_closed, ())
                        for view in state.rounds:
                            kw = view.as_round_kwargs()
                            self.assertFalse(kw["open_ids"] & kw["verified_closed"])
                        for row in rows:
                            self.assertFalse(row.open_ids & row.verified_closed)
                    finally:
                        conn.close()

    def test_late_supplements_are_isolated_across_concurrent_scopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scopes.sqlite3"
            init = sqlite3.connect(path)
            init.execute("PRAGMA journal_mode=WAL")
            ensure_schema(init)
            init.close()
            barrier, errs = threading.Barrier(2), []

            def run(scope, prefix, cause):
                try:
                    conn = sqlite3.connect(path, timeout=5.0)
                    try:
                        barrier.wait()
                        record_round(conn, rnd(
                            f"{prefix}1", 1, scope=scope, observations=(obs(cause),)))
                        record_round(conn, rnd(
                            f"{prefix}2", 2, scope=scope, head=H2, cand=C2,
                            verdict=RoundVerdict.PASS, prev=f"{prefix}1"))
                        record_round(conn, rnd(
                            f"{prefix}3", 3, scope=scope, head=H3, cand=C3, prev=f"{prefix}2",
                            observations=(obs(cause, attempt=30, tag=f"{prefix}-recur"),)))
                        record_round(conn, rnd(
                            f"{prefix}4", 4, scope=scope, head=H2, cand=C2,
                            verdict=RoundVerdict.PASS, prev=f"{prefix}3",
                            closures=(clo(
                                cause, scope=scope, head=H2, cand=C2,
                                round_id=f"{prefix}4", attempt=40,
                                tag=f"{prefix}-evidence"),)))
                    finally:
                        conn.close()
                except BaseException as exc:
                    errs.append(repr(exc))

            threads = [
                threading.Thread(target=run, args=("scope-a", "a", CA)),
                threading.Thread(target=run, args=("scope-b", "b", CB)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errs, [])
            conn = sqlite3.connect(path)
            try:
                for scope, prefix, cause in (("scope-a", "a", CA), ("scope-b", "b", CB)):
                    state = get_scope_state(conn, repo=REPO, pr=PR, scope=scope)
                    self.assertEqual(state.latest_round_id, f"{prefix}3")
                    self.assertEqual([o.cause_id for o in state.confirmed_open], [cause])
                    self.assertEqual(state.confirmed_open[0].reopen_count, 1)
                    self.assertEqual([o.cause_id for o in state.verified_closed], [])
                    self.assertEqual(
                        [(c.round_id, c.credited) for c in state.closures],
                        [(f"{prefix}4", True)])
                    rows = tuple(rd.Round(**kw) for kw in state.decision_rounds())
                    self.assertIs(rd.progress(rows), rd.Progress.ACTIVE)
                    for view in state.rounds:
                        kw = view.as_round_kwargs()
                        self.assertFalse(kw["open_ids"] & kw["verified_closed"])
            finally:
                conn.close()

    def test_token_validation_accepts_identifier_shapes_and_rejects_credentials(self):
        cause = "rule-v1/io/disk-full"
        snap = record_round(self.conn, rnd(
            "tok-r1", 1, scope="token-scope", policy="risk-policy-v1",
            spec="risk-policy-v1", observations=(obs(cause),)))
        self.assertEqual(
            snap.confirmed_open_ids, {make_obligation_id(REPO, PR, cause)})
        token_state = self.state(scope="token-scope")
        self.assertEqual([o.cause_id for o in token_state.confirmed_open], [cause])
        for over in (
            dict(policy="prefix-sk-proj-1234567890abcdef"),
            dict(spec="prefix-ghp_1234567890abcdef"),
            dict(run="risk-sk-live-1234567890abcdef"),
            dict(source="task-github_pat_1234567890"),
        ):
            with self.subTest(over=over), self.assertRaises(ValidationError):
                record_round(self.conn, rnd("tok-bad", 1, scope="token-bad", **over))
        self.assertEqual(
            get_scope_state(self.conn, repo=REPO, pr=PR, scope="token-bad").round_count, 0)


class HygieneTests(unittest.TestCase):
    def test_py311_stdlib_no_coupling_and_text(self):
        tree = ast.parse(MODULE.read_text(encoding="utf-8"), feature_version=(3, 11))
        ast.parse(Path(__file__).read_text(encoding="utf-8"), feature_version=(3, 11))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                self.assertNotIn("autocommit", [k.arg for k in node.keywords])
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0); imported.add((node.module or "").split(".")[0])
        self.assertTrue(imported <= sys.stdlib_module_names, imported - sys.stdlib_module_names)
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)
                and isinstance(n.body[0].value.value, str)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                for tok in ("verified-fix", "review_decision", "review_ledger", "review_receipt"):
                    self.assertNotIn(tok, node.value)
        self.assertTrue(SHADOW_ONLY); self.assertFalse(AUTHORIZES_MERGE)
        self.assertEqual(ro.SCHEMA_VERSION, 1)
        for path in (MODULE, Path(__file__), ROOT / "REVIEW_OBLIGATIONS.md"):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.endswith("\n")); self.assertNotIn("\t", text)
            self.assertFalse(any(line.rstrip() != line for line in text.splitlines()))


if __name__ == "__main__":
    unittest.main()
