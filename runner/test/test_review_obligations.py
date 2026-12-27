"""Regression, concurrency, rollback, and Python 3.11+ compatibility tests for review_obligations."""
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

from omb_runner import review_obligations as ro
from omb_runner.review_obligations import (
    AUTHORIZES_MERGE,
    SHADOW_ONLY,
    ClosureEvidenceInput,
    ForeignEvidenceError,
    ObligationLedgerError,
    ObligationStatus,
    ObservationInput,
    RoundConflictError,
    RoundInput,
    RoundOrderingError,
    RoundVerdict,
    Severity,
    UnverifiedProvenanceError,
    ValidationError,
    ensure_schema,
    get_closures,
    get_decision_rounds,
    get_observations,
    get_round_history,
    get_scope_state,
    make_obligation_id,
    record_round,
)

RUNNER_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = RUNNER_ROOT / "src" / "omb_runner" / "review_obligations.py"
TEST_PATH = Path(__file__).resolve()
DOC_PATH = RUNNER_ROOT / "REVIEW_OBLIGATIONS.md"

REPO = "acme/widget"
PR = 27
SCOPE = "code-review-deep"
SOURCE = "stream-alpha-01"
POLICY_1 = "policy-v1"
POLICY_2 = "policy-v2"
SPEC_1 = "spec-v1"
SPEC_2 = "spec-v2"

CAUSE_A = "rule-v1/auth/bypass-empty-token"
CAUSE_B = "rule-v1/cache/stale-key"
CAUSE_C = "rule-v1/token/expiry-skew"


def _sha(tag: str) -> str:
    return sha256(tag.encode("utf-8")).hexdigest()[:40]


def _digest(tag: str) -> str:
    return sha256(tag.encode("utf-8")).hexdigest()


BASE_1 = _sha("base-1")
BASE_2 = _sha("base-2")
HEAD_1 = _sha("head-1")
HEAD_2 = _sha("head-2")
HEAD_3 = _sha("head-3")
HEAD_4 = _sha("head-4")
CAND_1 = _sha("cand-1")
CAND_2 = _sha("cand-2")
CAND_3 = _sha("cand-3")
CAND_4 = _sha("cand-4")


def _obs(
    cause_id: str = CAUSE_A,
    *,
    attempt_id: int = 10,
    ref: str = "synth.1",
    digest_tag: str = "finding-1",
    severity: Severity | str = Severity.BLOCKER,
    provenance_verified: bool = True,
    related_prior_obligation_id: str | None = None,
) -> ObservationInput:
    return ObservationInput(
        cause_id=cause_id,
        attempt_id=attempt_id,
        ref=ref,
        observation_digest=_digest(digest_tag),
        severity=severity,
        provenance_verified=provenance_verified,
        related_prior_obligation_id=related_prior_obligation_id,
    )


def _closure(
    cause_id: str = CAUSE_A,
    *,
    repo: str = REPO,
    pr: int = PR,
    scope: str = SCOPE,
    base_sha: str = BASE_1,
    candidate_sha: str = CAND_2,
    policy_id: str = POLICY_1,
    spec_id: str = SPEC_1,
    attempt_id: int = 20,
    ref: str = "synth.fix.1",
    digest_tag: str = "evidence-1",
    obligation_id: str | None = None,
    provenance_verified: bool = True,
    related_prior_obligation_id: str | None = None,
) -> ClosureEvidenceInput:
    obl_id = obligation_id if obligation_id is not None else make_obligation_id(repo, pr, cause_id)
    return ClosureEvidenceInput(
        cause_id=cause_id,
        obligation_id=obl_id,
        repo=repo,
        pr=pr,
        scope=scope,
        base_sha=base_sha,
        candidate_sha=candidate_sha,
        policy_id=policy_id,
        spec_id=spec_id,
        attempt_id=attempt_id,
        ref=ref,
        evidence_digest=_digest(digest_tag),
        provenance_verified=provenance_verified,
        related_prior_obligation_id=related_prior_obligation_id,
    )


def _round(
    round_id: str = "r1",
    round_seq: int = 1,
    *,
    run_id: str = "run-1",
    source_id: str = SOURCE,
    repo: str = REPO,
    pr: int = PR,
    scope: str = SCOPE,
    base_sha: str = BASE_1,
    head_sha: str = HEAD_1,
    candidate_sha: str = CAND_1,
    policy_id: str = POLICY_1,
    spec_id: str = SPEC_1,
    verdict: RoundVerdict | str = RoundVerdict.FAIL,
    complete: bool = True,
    provenance_verified: bool = True,
    observations: tuple[ObservationInput, ...] = (),
    closures: tuple[ClosureEvidenceInput, ...] = (),
    previous_round_id: str | None = None,
    repair_id: str | None = None,
    incomplete_reasons: tuple[str, ...] = (),
    recorded_at: int | None = 1700000000,
) -> RoundInput:
    return RoundInput(
        round_id=round_id,
        round_seq=round_seq,
        run_id=run_id,
        source_id=source_id,
        repo=repo,
        pr=pr,
        scope=scope,
        base_sha=base_sha,
        head_sha=head_sha,
        candidate_sha=candidate_sha,
        policy_id=policy_id,
        spec_id=spec_id,
        verdict=verdict,
        complete=complete,
        provenance_verified=provenance_verified,
        observations=observations,
        closures=closures,
        previous_round_id=previous_round_id,
        repair_id=repair_id,
        incomplete_reasons=incomplete_reasons,
        recorded_at=recorded_at,
    )


class ReviewObligationsLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        ensure_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def test_identity_stability_no_similarity_merge_and_multiple_observations(self) -> None:
        obl_a = make_obligation_id(REPO, PR, CAUSE_A)
        obl_b = make_obligation_id(REPO, PR, CAUSE_B)
        self.assertNotEqual(obl_a, obl_b)
        self.assertNotEqual(obl_a, make_obligation_id("acme/other", PR, CAUSE_A))
        self.assertNotEqual(obl_a, make_obligation_id(REPO, PR + 1, CAUSE_A))

        # Two different cause IDs with identical observation digest (same wording/site)
        # must stay distinct obligations, while multiple observations for CAUSE_A are all kept.
        snap = record_round(
            self.conn,
            _round(
                "r1",
                1,
                observations=(
                    _obs(CAUSE_A, attempt_id=10, ref="finder1.1", digest_tag="shared-text", severity=Severity.BLOCKER),
                    _obs(CAUSE_B, attempt_id=10, ref="finder1.1", digest_tag="shared-text", severity=Severity.BLOCKER),
                    _obs(CAUSE_A, attempt_id=11, ref="finder2.2", digest_tag="alt-wording", severity=Severity.SHOULD_FIX),
                    _obs(CAUSE_A, attempt_id=12, ref="synth.1", digest_tag="synth-text", severity=Severity.BLOCKER),
                    _obs(CAUSE_C, attempt_id=12, ref="synth.2", digest_tag="nit-text", severity=Severity.NIT),
                ),
            ),
        )
        self.assertEqual(snap.confirmed_open_causes, frozenset({CAUSE_A, CAUSE_B}))
        self.assertEqual(snap.confirmed_open_ids, frozenset({obl_a, obl_b}))
        self.assertEqual(snap.verified_closed_ids, frozenset())
        self.assertEqual(snap.uncertain_ids, frozenset())
        self.assertTrue(snap.shadow_only)
        self.assertFalse(snap.authorizes_merge)

        obs_a = get_observations(self.conn, repo=REPO, pr=PR, scope=SCOPE, cause_id=CAUSE_A)
        self.assertEqual(len(obs_a), 3)
        self.assertEqual([o.ref for o in obs_a], ["finder1.1", "finder2.2", "synth.1"])

        state = get_scope_state(self.conn, repo=REPO, pr=PR, scope=SCOPE)
        self.assertTrue(state.shadow_only)
        self.assertFalse(state.authorizes_merge)
        self.assertEqual({o.cause_id for o in state.confirmed_open}, {CAUSE_A, CAUSE_B})
        self.assertEqual({o.cause_id for o in state.non_blocking}, {CAUSE_C})
        by_cause = {o.cause_id: o for o in state.confirmed_open}
        self.assertEqual(by_cause[CAUSE_A].observation_count, 3)
        self.assertEqual(by_cause[CAUSE_B].observation_count, 1)

        # Observation in a later round can link related_prior_obligation_id to an earlier obligation.
        record_round(
            self.conn,
            _round(
                "r2",
                2,
                head_sha=HEAD_2,
                candidate_sha=CAND_2,
                previous_round_id="r1",
                observations=(
                    _obs(
                        CAUSE_C,
                        attempt_id=20,
                        ref="synth.1",
                        digest_tag="escalated",
                        severity=Severity.SHOULD_FIX,
                        related_prior_obligation_id=obl_a,
                    ),
                ),
            ),
        )
        obs_c = get_observations(self.conn, repo=REPO, pr=PR, scope=SCOPE, cause_id=CAUSE_C)
        self.assertEqual(len(obs_c), 2)
        self.assertIsNone(obs_c[0].related_prior_obligation_id)
        self.assertEqual(obs_c[1].related_prior_obligation_id, obl_a)

    def test_verified_closure_plain_pass_disappearance_and_uncertain_retention(self) -> None:
        obl_a = make_obligation_id(REPO, PR, CAUSE_A)
        obl_b = make_obligation_id(REPO, PR, CAUSE_B)
        record_round(
            self.conn,
            _round(
                "r1",
                1,
                observations=(
                    _obs(CAUSE_A, attempt_id=10, ref="synth.1", digest_tag="a1"),
                    _obs(CAUSE_B, attempt_id=10, ref="synth.2", digest_tag="b1"),
                ),
            ),
        )

        # Plain PASS without closure evidence must NOT close either obligation.
        snap2 = record_round(
            self.conn,
            _round(
                "r2",
                2,
                head_sha=HEAD_2,
                candidate_sha=CAND_2,
                verdict=RoundVerdict.PASS,
                previous_round_id="r1",
                observations=(),
                closures=(),
            ),
        )
        self.assertEqual(snap2.confirmed_open_ids, frozenset())
        self.assertEqual(snap2.verified_closed_ids, frozenset())
        self.assertEqual(snap2.uncertain_ids, frozenset({obl_a, obl_b}))
        self.assertIn("unexplained_disappearance", snap2.tracking_gaps)

        # Round 3 closes A with verified evidence, says nothing about B.
        # Previously uncertain B must NOT be lost!
        snap3 = record_round(
            self.conn,
            _round(
                "r3",
                3,
                head_sha=HEAD_3,
                candidate_sha=CAND_3,
                verdict=RoundVerdict.PASS,
                previous_round_id="r2",
                observations=(),
                closures=(_closure(CAUSE_A, candidate_sha=CAND_3, attempt_id=30, ref="synth.fix.1"),),
            ),
        )
        self.assertEqual(snap3.verified_closed_ids, frozenset({obl_a}))
        self.assertEqual(snap3.uncertain_ids, frozenset({obl_b}))
        self.assertEqual(snap3.reopened_ids, frozenset())

        # Round 4 re-reports B (which was uncertain, NEVER verified closed).
        # B becomes confirmed_open, NOT reopened!
        snap4 = record_round(
            self.conn,
            _round(
                "r4",
                4,
                head_sha=HEAD_4,
                candidate_sha=CAND_4,
                verdict=RoundVerdict.FAIL,
                previous_round_id="r3",
                observations=(_obs(CAUSE_B, attempt_id=40, ref="synth.1", digest_tag="b4"),),
            ),
        )
        self.assertEqual(snap4.confirmed_open_ids, frozenset({obl_b}))
        self.assertEqual(snap4.reopened_ids, frozenset())
        self.assertEqual(snap4.uncertain_ids, frozenset())

        state = get_scope_state(self.conn, repo=REPO, pr=PR, scope=SCOPE)
        self.assertEqual([o.cause_id for o in state.confirmed_open], [CAUSE_B])
        self.assertEqual(state.confirmed_open[0].reopen_count, 0)
        self.assertFalse(state.confirmed_open[0].reopened)
        self.assertEqual(state.reopened, ())
        self.assertEqual([o.cause_id for o in state.verified_closed], [CAUSE_A])
        self.assertEqual(state.uncertain, ())

    def test_reopen_distinct_from_uncertain_and_same_round_rereport_precedence(self) -> None:
        obl_a = make_obligation_id(REPO, PR, CAUSE_A)
        record_round(
            self.conn,
            _round("r1", 1, observations=(_obs(CAUSE_A, attempt_id=10, ref="synth.1"),)),
        )

        # Same-round re-report overrides closure evidence on r2.
        snap2 = record_round(
            self.conn,
            _round(
                "r2",
                2,
                head_sha=HEAD_2,
                candidate_sha=CAND_2,
                previous_round_id="r1",
                observations=(_obs(CAUSE_A, attempt_id=20, ref="synth.1", digest_tag="a2"),),
                closures=(_closure(CAUSE_A, candidate_sha=CAND_2, attempt_id=20, ref="synth.fix.1"),),
            ),
        )
        self.assertEqual(snap2.confirmed_open_ids, frozenset({obl_a}))
        self.assertEqual(snap2.verified_closed_ids, frozenset())
        self.assertEqual(snap2.reopened_ids, frozenset())
        self.assertIn("rereported_overrides_closure", snap2.tracking_gaps)
        closures_r2 = get_closures(self.conn, repo=REPO, pr=PR, scope=SCOPE, round_id="r2")
        self.assertEqual(len(closures_r2), 1)
        self.assertFalse(closures_r2[0].credited)
        self.assertEqual(closures_r2[0].rejection_reason, "rereported_in_same_round")

        # r3 closes A cleanly.
        snap3 = record_round(
            self.conn,
            _round(
                "r3",
                3,
                head_sha=HEAD_3,
                candidate_sha=CAND_3,
                verdict=RoundVerdict.PASS,
                previous_round_id="r2",
                closures=(_closure(CAUSE_A, candidate_sha=CAND_3, attempt_id=30, ref="synth.fix.1"),),
            ),
        )
        self.assertEqual(snap3.verified_closed_ids, frozenset({obl_a}))

        # r4 re-reports A after verified closure -> REOPENED!
        snap4 = record_round(
            self.conn,
            _round(
                "r4",
                4,
                head_sha=HEAD_4,
                candidate_sha=CAND_4,
                verdict=RoundVerdict.FAIL,
                previous_round_id="r3",
                observations=(_obs(CAUSE_A, attempt_id=40, ref="synth.1", digest_tag="a4"),),
            ),
        )
        self.assertEqual(snap4.confirmed_open_ids, frozenset({obl_a}))
        self.assertEqual(snap4.reopened_ids, frozenset({obl_a}))
        self.assertEqual(snap4.reopened_causes, frozenset({CAUSE_A}))
        self.assertEqual(snap4.uncertain_ids, frozenset())

        state = get_scope_state(self.conn, repo=REPO, pr=PR, scope=SCOPE)
        self.assertEqual(len(state.reopened), 1)
        self.assertEqual(state.reopened[0].reopen_count, 1)
        self.assertTrue(state.reopened[0].reopened)

        # Replaying r4 must NOT double-increment reopen_count.
        r4 = _round(
            "r4",
            4,
            head_sha=HEAD_4,
            candidate_sha=CAND_4,
            verdict=RoundVerdict.FAIL,
            previous_round_id="r3",
            observations=(_obs(CAUSE_A, attempt_id=40, ref="synth.1", digest_tag="a4"),),
        )
        self.assertTrue(record_round(self.conn, r4).replayed)
        self.assertEqual(get_scope_state(self.conn, repo=REPO, pr=PR, scope=SCOPE).reopened[0].reopen_count, 1)

        # Second close -> second reopen increments reopen_count to 2.
        cand_5 = _sha("cand-5")
        cand_6 = _sha("cand-6")
        record_round(
            self.conn,
            _round(
                "r5",
                5,
                head_sha=_sha("head-5"),
                candidate_sha=cand_5,
                verdict=RoundVerdict.PASS,
                previous_round_id="r4",
                closures=(_closure(CAUSE_A, candidate_sha=cand_5, attempt_id=50, ref="synth.fix.2"),),
            ),
        )
        snap6 = record_round(
            self.conn,
            _round(
                "r6",
                6,
                head_sha=_sha("head-6"),
                candidate_sha=cand_6,
                verdict=RoundVerdict.FAIL,
                previous_round_id="r5",
                observations=(_obs(CAUSE_A, attempt_id=60, ref="synth.1", digest_tag="a6"),),
            ),
        )
        self.assertEqual(snap6.reopened_ids, frozenset({obl_a}))
        state6 = get_scope_state(self.conn, repo=REPO, pr=PR, scope=SCOPE)
        self.assertEqual(state6.reopened[0].reopen_count, 2)
        self.assertEqual(state6.reopened[0].observation_count, 4)

    def test_incomplete_round_and_same_candidate_cannot_close(self) -> None:
        obl_a = make_obligation_id(REPO, PR, CAUSE_A)
        record_round(
            self.conn,
            _round("r1", 1, observations=(_obs(CAUSE_A, attempt_id=10, ref="synth.1"),)),
        )

        # Incomplete round with closure evidence must not close A.
        snap2 = record_round(
            self.conn,
            _round(
                "r2",
                2,
                head_sha=HEAD_2,
                candidate_sha=CAND_2,
                verdict=RoundVerdict.INCOMPLETE,
                complete=False,
                previous_round_id="r1",
                incomplete_reasons=("unverified_snapshot",),
                closures=(_closure(CAUSE_A, candidate_sha=CAND_2, attempt_id=20),),
            ),
        )
        self.assertEqual(snap2.verified_closed_ids, frozenset())
        self.assertEqual(snap2.uncertain_ids, frozenset({obl_a}))
        self.assertIn("incomplete_round", snap2.tracking_gaps)
        self.assertIn("closure_blocked_by_incomplete_round", snap2.tracking_gaps)
        self.assertIn("incomplete_reason:unverified_snapshot", snap2.tracking_gaps)

        # Complete round on the SAME candidate where A was last opened cannot close A.
        snap3 = record_round(
            self.conn,
            _round(
                "r3",
                3,
                head_sha=HEAD_1,
                candidate_sha=CAND_1,
                verdict=RoundVerdict.PASS,
                complete=True,
                previous_round_id="r2",
                closures=(_closure(CAUSE_A, candidate_sha=CAND_1, attempt_id=30),),
            ),
        )
        self.assertEqual(snap3.verified_closed_ids, frozenset())
        self.assertEqual(snap3.uncertain_ids, frozenset({obl_a}))
        self.assertIn("same_candidate_closure", snap3.tracking_gaps)

        decision_views = get_decision_rounds(self.conn, repo=REPO, pr=PR, scope=SCOPE)
        self.assertEqual(len(decision_views), 3)
        self.assertTrue(decision_views[0].complete)
        self.assertFalse(decision_views[1].complete)
        self.assertFalse(decision_views[2].complete)
        self.assertEqual(decision_views[0].as_round_kwargs()["open_ids"], frozenset({obl_a}))
        self.assertEqual(decision_views[1].as_round_kwargs()["verified_closed"], frozenset())
        self.assertFalse(decision_views[0].authorizes_merge)
        for view in decision_views:
            kw = view.as_round_kwargs()
            self.assertEqual(set(kw), {"base", "head", "open_ids", "verified_closed", "complete", "repair_id"})
            self.assertEqual(kw["open_ids"] & kw["verified_closed"], frozenset())

    def test_spec_policy_and_base_target_changes_preserve_and_gate_closure(self) -> None:
        obl_a = make_obligation_id(REPO, PR, CAUSE_A)
        record_round(
            self.conn,
            _round("r1", 1, observations=(_obs(CAUSE_A, attempt_id=10, ref="synth.1"),)),
        )

        # Policy changes from POLICY_1 -> POLICY_2: closure under POLICY_2 cannot close
        # an obligation opened under POLICY_1; gap must be surfaced.
        snap2 = record_round(
            self.conn,
            _round(
                "r2",
                2,
                head_sha=HEAD_2,
                candidate_sha=CAND_2,
                policy_id=POLICY_2,
                verdict=RoundVerdict.PASS,
                previous_round_id="r1",
                closures=(_closure(CAUSE_A, candidate_sha=CAND_2, policy_id=POLICY_2, attempt_id=20),),
            ),
        )
        self.assertEqual(snap2.verified_closed_ids, frozenset())
        self.assertEqual(snap2.uncertain_ids, frozenset({obl_a}))
        self.assertIn("policy_changed", snap2.tracking_gaps)
        self.assertIn("closure_blocked_by_context_change", snap2.tracking_gaps)

        # Even on r3 (policy unchanged from r2), A was never re-observed under POLICY_2,
        # so closure still cannot slip past the policy change!
        snap3 = record_round(
            self.conn,
            _round(
                "r3",
                3,
                head_sha=HEAD_3,
                candidate_sha=CAND_3,
                policy_id=POLICY_2,
                spec_id=SPEC_2,
                base_sha=BASE_2,
                verdict=RoundVerdict.PASS,
                previous_round_id="r2",
                closures=(
                    _closure(
                        CAUSE_A,
                        base_sha=BASE_2,
                        candidate_sha=CAND_3,
                        policy_id=POLICY_2,
                        spec_id=SPEC_2,
                        attempt_id=30,
                    ),
                ),
            ),
        )
        self.assertEqual(snap3.verified_closed_ids, frozenset())
        self.assertEqual(snap3.uncertain_ids, frozenset({obl_a}))
        self.assertIn("spec_changed", snap3.tracking_gaps)
        self.assertIn("base_changed", snap3.tracking_gaps)
        self.assertIn("closure_blocked_by_context_change", snap3.tracking_gaps)

        # Once re-observed under (BASE_2, POLICY_2, SPEC_2), a subsequent candidate under
        # that same context can verify-close A.
        record_round(
            self.conn,
            _round(
                "r4",
                4,
                base_sha=BASE_2,
                head_sha=HEAD_3,
                candidate_sha=CAND_3,
                policy_id=POLICY_2,
                spec_id=SPEC_2,
                previous_round_id="r3",
                observations=(_obs(CAUSE_A, attempt_id=40, ref="synth.1", digest_tag="a-new-ctx"),),
            ),
        )
        snap5 = record_round(
            self.conn,
            _round(
                "r5",
                5,
                base_sha=BASE_2,
                head_sha=HEAD_4,
                candidate_sha=CAND_4,
                policy_id=POLICY_2,
                spec_id=SPEC_2,
                verdict=RoundVerdict.PASS,
                previous_round_id="r4",
                closures=(
                    _closure(
                        CAUSE_A,
                        base_sha=BASE_2,
                        candidate_sha=CAND_4,
                        policy_id=POLICY_2,
                        spec_id=SPEC_2,
                        attempt_id=50,
                    ),
                ),
            ),
        )
        self.assertEqual(snap5.verified_closed_ids, frozenset({obl_a}))
        self.assertEqual(snap5.tracking_gaps, ())

    def test_foreign_evidence_and_unverified_provenance_rejected(self) -> None:
        obl_a = make_obligation_id(REPO, PR, CAUSE_A)
        record_round(
            self.conn,
            _round("r1", 1, observations=(_obs(CAUSE_A, attempt_id=10, ref="synth.1"),)),
        )
        # Also record an obligation in another PR to ensure cross-PR references fail.
        record_round(
            self.conn,
            _round(
                "other-pr-r1",
                1,
                pr=PR + 1,
                observations=(_obs(CAUSE_B, attempt_id=15, ref="synth.1"),),
            ),
        )
        foreign_obl_b = make_obligation_id(REPO, PR + 1, CAUSE_B)

        # Unverified round, observation, or closure provenance.
        with self.assertRaises(UnverifiedProvenanceError):
            record_round(self.conn, _round("r2-bad", 2, previous_round_id="r1", provenance_verified=False))
        with self.assertRaises(UnverifiedProvenanceError):
            record_round(
                self.conn,
                _round(
                    "r2-bad-obs",
                    2,
                    previous_round_id="r1",
                    observations=(_obs(CAUSE_A, provenance_verified=False),),
                ),
            )
        with self.assertRaises(UnverifiedProvenanceError):
            record_round(
                self.conn,
                _round(
                    "r2-bad-cl",
                    2,
                    head_sha=HEAD_2,
                    candidate_sha=CAND_2,
                    previous_round_id="r1",
                    closures=(_closure(CAUSE_A, candidate_sha=CAND_2, provenance_verified=False),),
                ),
            )

        # Foreign evidence variations: repo, pr, scope, base, candidate, policy, spec, obligation_id, unknown target.
        foreign_cases = [
            _closure(CAUSE_A, repo="acme/foreign", candidate_sha=CAND_2),
            _closure(CAUSE_A, pr=PR + 1, candidate_sha=CAND_2),
            _closure(CAUSE_A, scope="other-scope", candidate_sha=CAND_2),
            _closure(CAUSE_A, base_sha=BASE_2, candidate_sha=CAND_2),
            _closure(CAUSE_A, candidate_sha=CAND_3),
            _closure(CAUSE_A, candidate_sha=CAND_2, policy_id=POLICY_2),
            _closure(CAUSE_A, candidate_sha=CAND_2, spec_id=SPEC_2),
            _closure(CAUSE_A, candidate_sha=CAND_2, obligation_id=foreign_obl_b),
            _closure(CAUSE_B, candidate_sha=CAND_2),  # CAUSE_B never opened in PR 27!
            _closure(CAUSE_A, candidate_sha=CAND_2, related_prior_obligation_id=foreign_obl_b),
        ]
        for idx, bad_closure in enumerate(foreign_cases):
            with self.subTest(case=idx):
                with self.assertRaises(ForeignEvidenceError):
                    record_round(
                        self.conn,
                        _round(
                            f"r2-foreign-{idx}",
                            2,
                            head_sha=HEAD_2,
                            candidate_sha=CAND_2,
                            previous_round_id="r1",
                            closures=(bad_closure,),
                        ),
                    )

        # Foreign previous_round_id and foreign observation related_prior_obligation_id.
        with self.assertRaises(ForeignEvidenceError):
            record_round(self.conn, _round("r2-foreign-prev", 2, previous_round_id="other-pr-r1"))
        with self.assertRaises(ForeignEvidenceError):
            record_round(
                self.conn,
                _round(
                    "r2-foreign-obs-link",
                    2,
                    previous_round_id="r1",
                    observations=(_obs(CAUSE_A, related_prior_obligation_id=foreign_obl_b),),
                ),
            )

        # Verify A is still cleanly open and only r1 was recorded in PR 27.
        state = get_scope_state(self.conn, repo=REPO, pr=PR, scope=SCOPE)
        self.assertEqual(state.round_count, 1)
        self.assertEqual([o.obligation_id for o in state.confirmed_open], [obl_a])

    def test_mid_input_failure_rolls_back_atomically_and_supports_caller_transaction(self) -> None:
        record_round(
            self.conn,
            _round("r1", 1, observations=(_obs(CAUSE_A, attempt_id=10, ref="synth.1"),)),
        )

        # Valid 1st observation + invalid 2nd observation -> complete rollback.
        with self.assertRaises(ForeignEvidenceError):
            record_round(
                self.conn,
                _round(
                    "r2-mid-fail",
                    2,
                    head_sha=HEAD_2,
                    candidate_sha=CAND_2,
                    previous_round_id="r1",
                    observations=(
                        _obs(CAUSE_B, attempt_id=20, ref="synth.1", digest_tag="valid-first"),
                        _obs(
                            CAUSE_C,
                            attempt_id=20,
                            ref="synth.2",
                            digest_tag="bad-second",
                            related_prior_obligation_id=make_obligation_id("acme/other", 99, CAUSE_A),
                        ),
                    ),
                ),
            )

        self.assertEqual(len(get_round_history(self.conn, repo=REPO, pr=PR, scope=SCOPE)), 1)
        self.assertEqual(len(get_observations(self.conn, repo=REPO, pr=PR, scope=SCOPE)), 1)

        # Simulate mid-write SQLite failure via temporary trigger on obligation_observations.
        self.conn.execute(
            """
            CREATE TEMP TRIGGER fail_second_obs
            BEFORE INSERT ON obligation_observations
            WHEN NEW.ref = 'synth.boom'
            BEGIN
              SELECT RAISE(ABORT, 'injected mid-write failure');
            END
            """
        )
        with self.assertRaises(sqlite3.IntegrityError):
            record_round(
                self.conn,
                _round(
                    "r2-db-fail",
                    2,
                    head_sha=HEAD_2,
                    candidate_sha=CAND_2,
                    previous_round_id="r1",
                    observations=(
                        _obs(CAUSE_B, attempt_id=20, ref="synth.1", digest_tag="first-ok"),
                        _obs(CAUSE_C, attempt_id=20, ref="synth.boom", digest_tag="second-boom"),
                    ),
                ),
            )
        self.conn.execute("DROP TRIGGER temp.fail_second_obs")

        # Zero partial rows from r2-db-fail exist anywhere.
        self.assertEqual(len(get_round_history(self.conn, repo=REPO, pr=PR, scope=SCOPE)), 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM obligations WHERE cause_id = ?", (CAUSE_B,)).fetchone()[0],
            0,
        )

        # Valid 1st closure + foreign 2nd closure -> complete rollback (1st obligation stays open).
        with self.assertRaises(ForeignEvidenceError):
            record_round(
                self.conn,
                _round(
                    "r2-mid-closure-fail",
                    2,
                    head_sha=HEAD_2,
                    candidate_sha=CAND_2,
                    verdict=RoundVerdict.PASS,
                    previous_round_id="r1",
                    closures=(
                        _closure(CAUSE_A, candidate_sha=CAND_2, attempt_id=20, ref="synth.fix.1"),
                        _closure(CAUSE_A, candidate_sha=CAND_2, policy_id=POLICY_2, attempt_id=20, ref="synth.fix.2"),
                    ),
                ),
            )
        state_after = get_scope_state(self.conn, repo=REPO, pr=PR, scope=SCOPE)
        self.assertEqual(state_after.round_count, 1)
        self.assertEqual([o.cause_id for o in state_after.confirmed_open], [CAUSE_A])
        self.assertEqual(state_after.verified_closed, ())

        # Caller-owned outer transaction: savepoint rollback preserves caller's outer work.
        self.conn.execute("CREATE TEMP TABLE caller_work (v TEXT)")
        self.conn.execute("BEGIN")
        self.conn.execute("INSERT INTO caller_work(v) VALUES ('keep-me')")
        with self.assertRaises(ForeignEvidenceError):
            record_round(
                self.conn,
                _round(
                    "r2-nested-fail",
                    2,
                    head_sha=HEAD_2,
                    candidate_sha=CAND_2,
                    previous_round_id="r1",
                    closures=(_closure(CAUSE_B, candidate_sha=CAND_2),),
                ),
            )
        self.conn.execute("COMMIT")
        self.assertEqual(self.conn.execute("SELECT v FROM caller_work").fetchall(), [("keep-me",)])
        self.assertEqual(len(get_round_history(self.conn, repo=REPO, pr=PR, scope=SCOPE)), 1)

    def test_idempotent_replay_conflicts_and_ordering_reversal(self) -> None:
        r1 = _round(
            "r1",
            1,
            observations=(
                _obs(CAUSE_A, attempt_id=10, ref="synth.1", digest_tag="a1"),
                _obs(CAUSE_B, attempt_id=10, ref="synth.2", digest_tag="b1"),
            ),
        )
        snap1 = record_round(self.conn, r1)
        self.assertFalse(snap1.replayed)

        # Replaying with reversed observation order is idempotent.
        r1_reordered = replace(r1, observations=tuple(reversed(r1.observations)))
        snap1_replay = record_round(self.conn, r1_reordered)
        self.assertTrue(snap1_replay.replayed)
        self.assertEqual(snap1_replay.payload_sha256, snap1.payload_sha256)
        self.assertEqual(len(get_observations(self.conn, repo=REPO, pr=PR, scope=SCOPE)), 2)

        # Same round_id with modified content -> RoundConflictError.
        with self.assertRaises(RoundConflictError):
            record_round(self.conn, replace(r1, head_sha=HEAD_2))

        # Different round_id at same round_seq -> RoundConflictError.
        with self.assertRaises(RoundConflictError):
            record_round(self.conn, _round("r1-dup-seq", 1))

        # Conflicting digest/severity for the same (attempt_id, ref) in one round -> RoundConflictError.
        with self.assertRaises(RoundConflictError):
            record_round(
                self.conn,
                _round(
                    "r2-bad-ref",
                    2,
                    previous_round_id="r1",
                    observations=(
                        _obs(CAUSE_A, attempt_id=20, ref="synth.1", digest_tag="d1"),
                        _obs(CAUSE_B, attempt_id=20, ref="synth.1", digest_tag="d2"),
                    ),
                ),
            )

        # Advance to round_seq=3 (leaving sequence gap 2 visible).
        r3 = _round("r3", 3, head_sha=HEAD_2, candidate_sha=CAND_2, previous_round_id="r1")
        snap3 = record_round(self.conn, r3)
        self.assertIn("sequence_gap", snap3.tracking_gaps)

        # Delayed replay of r1 after r3 still succeeds idempotently!
        self.assertTrue(record_round(self.conn, r1).replayed)

        # New round with lower sequence number (ordering reversal) -> RoundOrderingError.
        with self.assertRaises(RoundOrderingError):
            record_round(self.conn, _round("r2-late", 2, previous_round_id="r1"))

        # Self-referencing previous_round_id or superseded previous_round_id -> RoundOrderingError.
        with self.assertRaises(RoundOrderingError):
            record_round(self.conn, _round("r4-self", 4, previous_round_id="r4-self"))
        with self.assertRaises(RoundOrderingError):
            record_round(self.conn, _round("r4-fork", 4, previous_round_id="r1"))

    def test_persistence_across_new_run_restarts_and_history_breaks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "obligations.sqlite3"
            obl_a = make_obligation_id(REPO, PR, CAUSE_A)

            # Run 1 opens A and closes connection (simulating process exit).
            conn1 = sqlite3.connect(db_path)
            try:
                ensure_schema(conn1)
                record_round(
                    conn1,
                    _round("r1", 1, run_id="run-1", observations=(_obs(CAUSE_A, attempt_id=10, ref="synth.1"),)),
                )
            finally:
                conn1.close()

            # Restart: new connection, new run_id, missing previous_round_id (history break).
            conn2 = sqlite3.connect(db_path, isolation_level=None)
            try:
                snap2 = record_round(
                    conn2,
                    _round(
                        "r2",
                        2,
                        run_id="run-2",
                        head_sha=HEAD_2,
                        candidate_sha=CAND_2,
                        verdict=RoundVerdict.PASS,
                        previous_round_id=None,
                    ),
                )
                self.assertIn("missing_predecessor_link", snap2.tracking_gaps)
                self.assertEqual(snap2.uncertain_ids, frozenset({obl_a}))

                state = get_scope_state(conn2, repo=REPO, pr=PR, scope=SCOPE)
                self.assertFalse(state.history_intact)
                self.assertEqual([o.obligation_id for o in state.uncertain], [obl_a])
                self.assertIn("missing_predecessor_link", state.tracking_gaps)

                # Unknown predecessor on a fresh scope is never hidden either.
                snap_other = record_round(
                    conn2,
                    _round(
                        "other-r5",
                        5,
                        scope="merge-gate",
                        previous_round_id="vanished-r4",
                    ),
                )
                self.assertIn("missing_initial_rounds", snap_other.tracking_gaps)
                self.assertIn("unverified_predecessor", snap_other.tracking_gaps)
            finally:
                conn2.close()

    def test_two_connections_duplicate_race_conflict_and_lock_contention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "concurrent.sqlite3"
            init_conn = sqlite3.connect(db_path)
            init_conn.execute("PRAGMA journal_mode = WAL")
            ensure_schema(init_conn)
            init_conn.close()

            # 1. Two connections racing to record the exact same round -> 1 fresh, 1 idempotent replay.
            barrier = threading.Barrier(2)
            results: list[bool] = []
            errors: list[BaseException] = []
            r1 = _round("r1", 1, observations=(_obs(CAUSE_A, attempt_id=10, ref="synth.1"),))

            def worker_same() -> None:
                c = sqlite3.connect(db_path, timeout=5.0)
                try:
                    barrier.wait()
                    snap = record_round(c, r1)
                    results.append(snap.replayed)
                except BaseException as exc:  # pragma: no cover - asserted empty below
                    errors.append(exc)
                finally:
                    c.close()

            t1 = threading.Thread(target=worker_same)
            t2 = threading.Thread(target=worker_same)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(errors, [])
            self.assertEqual(sorted(results), [False, True])

            # 2. Two connections racing with conflicting payloads on round_seq=2 -> 1 ok, 1 conflict.
            barrier2 = threading.Barrier(2)
            conflict_outcomes: list[str] = []

            def worker_conflict(round_id: str, head: str, cand: str) -> None:
                c = sqlite3.connect(db_path, timeout=5.0)
                try:
                    barrier2.wait()
                    record_round(c, _round(round_id, 2, head_sha=head, candidate_sha=cand, previous_round_id="r1"))
                    conflict_outcomes.append("ok")
                except RoundConflictError:
                    conflict_outcomes.append("conflict")
                finally:
                    c.close()

            t3 = threading.Thread(target=worker_conflict, args=("r2-a", HEAD_2, CAND_2))
            t4 = threading.Thread(target=worker_conflict, args=("r2-b", HEAD_3, CAND_3))
            t3.start()
            t4.start()
            t3.join()
            t4.join()
            self.assertEqual(sorted(conflict_outcomes), ["conflict", "ok"])

            # 2b. Two connections racing with the SAME round_id and DIFFERENT payloads -> 1 ok, 1 conflict.
            barrier2b = threading.Barrier(2)
            same_id_outcomes: list[str] = []

            def worker_same_id_conflict(head: str, cand: str) -> None:
                c = sqlite3.connect(db_path, timeout=5.0)
                try:
                    barrier2b.wait()
                    record_round(c, _round("r3-same-id", 3, head_sha=head, candidate_sha=cand))
                    same_id_outcomes.append("ok")
                except RoundConflictError:
                    same_id_outcomes.append("conflict")
                finally:
                    c.close()

            t5 = threading.Thread(target=worker_same_id_conflict, args=(HEAD_2, CAND_2))
            t6 = threading.Thread(target=worker_same_id_conflict, args=(HEAD_3, CAND_3))
            t5.start()
            t6.start()
            t5.join()
            t6.join()
            self.assertEqual(sorted(same_id_outcomes), ["conflict", "ok"])

            # 3. Active write lock on conn_a causes conn_b with short timeout to raise OperationalError cleanly.
            conn_a = sqlite3.connect(db_path, timeout=5.0)
            conn_b = sqlite3.connect(db_path, timeout=0.05)
            try:
                conn_a.execute("BEGIN IMMEDIATE")
                with self.assertRaises(sqlite3.OperationalError):
                    record_round(conn_b, _round("r4-locked", 4, head_sha=HEAD_4, candidate_sha=CAND_4))
                self.assertFalse(conn_b.in_transaction)
                conn_a.execute("COMMIT")

                # Once lock is released, conn_b writes cleanly and preserves its row_factory.
                self.assertIsNone(conn_b.row_factory)
                snap4 = record_round(conn_b, _round("r4-locked", 4, head_sha=HEAD_4, candidate_sha=CAND_4))
                self.assertFalse(snap4.replayed)
                self.assertIsNone(conn_b.row_factory)
            finally:
                conn_a.close()
                conn_b.close()

    def test_invalid_scalars_empty_ids_paths_tokens_and_uninitialized_db(self) -> None:
        # Uninitialized connection read fails explicitly.
        raw_conn = sqlite3.connect(":memory:")
        try:
            with self.assertRaises(ObligationLedgerError):
                get_scope_state(raw_conn, repo=REPO, pr=PR, scope=SCOPE)
            with self.assertRaises(ObligationLedgerError):
                get_round_history(raw_conn, repo=REPO, pr=PR, scope=SCOPE)
        finally:
            raw_conn.close()

        # Non-connection rejected.
        with self.assertRaises(ValidationError):
            ensure_schema("not-a-connection")  # type: ignore[arg-type]

        bad_rounds = [
            _round(round_id=""),
            _round(round_id="   "),
            _round(round_id=" r1 "),
            _round(round_id="r1\n"),
            _round(round_seq=0),
            _round(round_seq=-1),
            _round(round_seq=True),  # type: ignore[arg-type]
            _round(pr=0),
            _round(pr=False),  # type: ignore[arg-type]
            _round(complete=1),  # type: ignore[arg-type]
            _round(provenance_verified=1),  # type: ignore[arg-type]
            _round(recorded_at=-5),
            _round(recorded_at=True),  # type: ignore[arg-type]
            _round(verdict="unknown"),
            _round(verdict=RoundVerdict.INCOMPLETE, complete=True),
            _round(complete=True, incomplete_reasons=("unverified_snapshot",)),
            _round(complete=False, incomplete_reasons=("dup", "dup")),
            _round(observations="not-a-tuple"),  # type: ignore[arg-type]
            # Forbidden local absolute paths and URIs.
            _round(repo="/tmp/local-repo"),
            _round(repo="/var/repos/app"),
            _round(repo="C:\\repos\\app"),
            _round(repo="~/repos/app"),
            _round(repo="file:///tmp/repo"),
            _round(repo="acme/../other"),
            _round(policy_id="/etc/policy.json"),
            _round(spec_id="C:/specs/spec.md"),
            # Forbidden raw prose and credential tokens.
            _round(source_id="ghp_1234567890abcdef"),
            _round(run_id="github_pat_1234567890"),
            _round(policy_id="sk-proj-1234567890abcdef"),
            _round(spec_id="AKIAIOSFODNN7EXAMPLE"),
            _round(repair_id="Bearer secret-token"),
            _round(base_sha="deadbeef"),
            _round(head_sha="A" * 40),
            _round(candidate_sha="g" * 40),
            # Bad observation scalars/causes/digests.
            _round(observations=(_obs(cause_id="bad-cause"),)),
            _round(observations=(_obs(cause_id="a/b"),)),
            _round(observations=(_obs(cause_id="a/b/c/d"),)),
            _round(observations=(_obs(cause_id="rule-v1/bad prose/x"),)),
            _round(observations=(_obs(attempt_id=0),)),
            _round(observations=(_obs(attempt_id=True),)),  # type: ignore[arg-type]
            _round(observations=(_obs(ref="/abs/path.py"),)),
            _round(observations=(_obs(severity="CRITICAL"),)),
            _round(
                observations=(
                    ObservationInput(
                        cause_id=CAUSE_A,
                        attempt_id=10,
                        ref="synth.1",
                        observation_digest="not-a-sha256",
                        severity=Severity.BLOCKER,
                        provenance_verified=True,
                    ),
                )
            ),
        ]
        for idx, bad in enumerate(bad_rounds):
            with self.subTest(case=idx):
                with self.assertRaises(ValidationError):
                    record_round(self.conn, bad)

        # Legitimate cause ID containing the word 'token' is accepted.
        snap = record_round(
            self.conn,
            _round("r-ok", 1, observations=(_obs(CAUSE_C, attempt_id=10, ref="synth.1"),)),
        )
        self.assertEqual(snap.confirmed_open_causes, frozenset({CAUSE_C}))


class LintAndPython311CompatibilityTests(unittest.TestCase):
    def test_python_311_syntax_and_no_312_sqlite_autocommit(self) -> None:
        for path in (MODULE_PATH, TEST_PATH):
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path), feature_version=(3, 11))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    for kw in node.keywords:
                        self.assertNotEqual(
                            kw.arg,
                            "autocommit",
                            f"Python 3.12-only sqlite3 autocommit kwarg found in {path}",
                        )

    def test_stdlib_only_imports_and_no_parser_or_decision_coupling(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(MODULE_PATH), feature_version=(3, 11))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "review_obligations must stay standalone without relative imports")
                if node.module:
                    imported.add(node.module.split(".")[0])
        self.assertTrue(
            imported.issubset(sys.stdlib_module_names),
            f"Non-stdlib imports found: {sorted(imported - sys.stdlib_module_names)}",
        )
        # Must not reimplement #24/#25 verified-fix/v1 parsing or #27 decision logic in executable code.
        docstrings: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    docstrings.add(id(node.body[0].value))
        forbidden_code_literals = (
            "verified-fix/v1",
            "review_decision",
            "review_ledger",
            "review_receipt",
            "state_machine",
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                for token in forbidden_code_literals:
                    self.assertNotIn(token, node.value, f"Unexpected coupling literal {token!r} in code")
        self.assertTrue(SHADOW_ONLY)
        self.assertFalse(AUTHORIZES_MERGE)
        self.assertEqual(ro.SCHEMA_VERSION, 1)

    def test_text_hygiene_and_portability(self) -> None:
        forbidden_prefix = "/" + "Users/"
        for path in (MODULE_PATH, TEST_PATH, DOC_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.endswith("\n"), f"{path} must end with a newline")
            self.assertNotIn("\t", text, f"Tab found in {path}")
            self.assertNotIn(forbidden_prefix, text, f"Local macOS path literal found in {path}")
            for lineno, line in enumerate(text.splitlines(), start=1):
                self.assertEqual(line, line.rstrip(" "), f"Trailing whitespace in {path}:{lineno}")


if __name__ == "__main__":
    unittest.main()
