"""Pure shadow observation over the existing review decision.

This module only *observes*: it reuses ``review_decision.progress`` and
``review_decision.decide`` on already-normalized, trusted inputs and reports
how the proposed action compares with the action the existing stage took.
It performs no I/O, keeps no store, calls no model, changes no budget and
grants no permission to publish or repair.  Cause links, closure receipts
and durable ledgers belong to their own modules; none are re-implemented
here.  This is the PR convergence observer, distinct in purpose and inputs
from #14's Finder-ranking shadow experiment, which may live under the
legacy shadow module name.  This module neither imports, aliases, nor
depends on that name or module, and works whether or not it is present.
"""

from dataclasses import dataclass
from enum import StrEnum

from .review_decision import Action, Budget, Evidence, Progress, Round, decide, progress

__all__ = [
    "ShadowReport",
    "ShadowRound",
    "ShadowRoundObservation",
    "TrustScope",
    "VerificationStatus",
    "observe",
]


def _identity(value) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


@dataclass(frozen=True)
class TrustScope:
    """The single repository/PR a history is allowed to describe."""

    repository: str
    pr_id: str

    def __post_init__(self):
        if not _identity(self.repository) or not _identity(self.pr_id):
            raise ValueError("invalid trust scope")


class VerificationStatus(StrEnum):
    COMPLETE = "complete"
    INTERRUPTED = "interrupted"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class ShadowRound:
    """One normalized round a trusted adapter hands to the observer.

    ``sequence`` is the 0-based position in the full PR history.  ``open_ids``
    are confirmed obligations on ``candidate_id`` and ``verified_closed``
    ids whose closure was confirmed on this candidate; a mere absence
    from a later round is never a closure.  A verified-closed id need not
    have been seen open earlier in this window (an initial or unseen
    closure): like ``progress``, it seeds recurrence tracking.  ``budget``
    is the adapter's snapshot at this round (both residuals preserved
    across runs/baselines).  ``legacy_action`` is what the existing stage
    did for this round.

    ``candidate_id`` is the real PR head and is passed to ``progress`` as
    its ``head``.  It is not an ephemeral test-merge candidate (the
    synthetic merge of head into base, which changes whenever ``base_id``
    changes): the adapter supplies the real head here consistently and
    records the base separately in ``base_id``, so a base refresh that
    merely retests the same head is not mistaken for new head.
    """

    sequence: int
    round_id: str
    candidate_id: str
    base_id: str
    policy_id: str
    run_id: str
    scope: TrustScope
    verification_status: VerificationStatus
    legacy_action: Action
    evidence: Evidence
    budget: Budget
    authorized: bool
    no_fix: bool
    repairable: bool
    new_fix: bool
    repair_id: str | None
    open_ids: frozenset[str]
    verified_closed: frozenset[str]
    history_complete: bool


@dataclass(frozen=True)
class ShadowRoundObservation:
    sequence: int
    round_id: str
    candidate_id: str
    verification_status: VerificationStatus
    # Confirmed obligations on this candidate only.  This is a subset metric:
    # it never claims to be the whole PR obligation set when undetermined.
    confirmed_open_count: int
    new_obligations: int | None
    verified_closed_count: int | None
    recurrent_count: int | None
    net_decrease_per_fix: int | None
    consecutive_flat_fixes: int | None
    progress: Progress
    legacy_action: Action
    proposed_action: Action | None
    differs_from_legacy: bool | None
    authorized: bool
    run_remaining: int
    pr_remaining: int
    undetermined: bool
    undetermined_reasons: tuple[str, ...]


@dataclass(frozen=True)
class ShadowReport:
    scope: TrustScope
    observations: tuple[ShadowRoundObservation, ...]
    determinate: bool
    undetermined_reasons: tuple[str, ...]
    # Cumulative totals exist only for a fully determinate history;
    # otherwise they stay None instead of presenting a subset as the whole.
    cumulative_new_obligations: int | None
    cumulative_verified_closed: int | None
    cumulative_recurrences: int | None
    latest_run_remaining: int | None
    latest_pr_remaining: int | None


def _check_structure(scope, rounds):
    if not isinstance(scope, TrustScope):
        raise ValueError("invalid trust scope")
    if not isinstance(rounds, tuple):
        raise ValueError("rounds must be a tuple")
    for row in rounds:
        if not isinstance(row, ShadowRound):
            raise ValueError("invalid shadow round")
        if type(row.sequence) is not int or row.sequence < 0:
            raise ValueError("invalid sequence")
        for value in (row.round_id, row.candidate_id, row.base_id, row.policy_id, row.run_id):
            if not _identity(value):
                raise ValueError("invalid round identity")
        if row.repair_id is not None and not _identity(row.repair_id):
            raise ValueError("invalid repair identity")
        if not isinstance(row.scope, TrustScope):
            raise ValueError("invalid trust scope")
        if not isinstance(row.verification_status, VerificationStatus):
            raise ValueError("invalid verification status")
        if not isinstance(row.legacy_action, Action):
            raise ValueError("invalid legacy action")
        if not isinstance(row.evidence, Evidence):
            raise ValueError("invalid evidence")
        if not isinstance(row.budget, Budget):
            raise ValueError("invalid budget snapshot")
        for n in (row.budget.run_remaining, row.budget.pr_remaining):
            if type(n) is not int or n < 0:
                raise ValueError("invalid budget snapshot")
        for flag in (row.authorized, row.no_fix, row.repairable, row.new_fix, row.history_complete):
            if type(flag) is not bool:
                raise ValueError("invalid flag")
        for ids in (row.open_ids, row.verified_closed):
            if not isinstance(ids, frozenset) or not all(_identity(i) for i in ids):
                raise ValueError("invalid obligation identity")


def _to_round(row: ShadowRound) -> Round:
    return Round(
        base=row.base_id,
        head=row.candidate_id,
        open_ids=row.open_ids,
        verified_closed=row.verified_closed,
        complete=row.verification_status is VerificationStatus.COMPLETE,
        repair_id=row.repair_id,
    )


def _budget_regressed(previous: Budget, current: Budget) -> str | None:
    if current.reservations < previous.reservations:
        return "reservation_lost"
    old_amendments = dict(previous.amendments)
    new_amendments = dict(current.amendments)
    if any(new_amendments.get(k) != v for k, v in old_amendments.items()):
        return "amendment_conflict"
    if current.pr_remaining > previous.pr_remaining:
        added = [v for k, v in new_amendments.items() if old_amendments.get(k) != v]
        if not added or added[-1] != current.pr_remaining:
            return "budget_increased_without_amendment"
    return None


def observe(scope: TrustScope, rounds: tuple[ShadowRound, ...]) -> ShadowReport:
    """Return per-round shadow observations for one trusted PR history.

    Structurally malformed input raises ``ValueError``.  Semantic problems
    (gaps, conflicts, mismatched scope/policy, incomplete verification,
    unexplained disappearance, budget refunds) instead mark the affected
    round -- and, conservatively, every later round -- undetermined.
    """
    _check_structure(scope, rounds)
    if not rounds:
        return ShadowReport(scope, (), False, ("empty_history",), None, None, None, None, None)

    observations: list[ShadowRoundObservation] = []
    reasons: list[str] = []

    def taint(code: str):
        if code not in reasons:
            reasons.append(code)

    policy_id = rounds[0].policy_id
    seen_round_ids: dict[str, ShadowRound] = {}
    seen_keys: dict[tuple[str, str], ShadowRound] = {}
    repair_heads: dict[str, str] = {}
    prefix: list[Round] = []
    previous: ShadowRound | None = None
    previous_distinct: ShadowRound | None = None
    closed_cumulative: set[str] = set()
    ever_closed: set[str] = set()
    flat = 0
    total_new = 0
    total_recurrences = 0
    tainted = False
    # Mirror ``progress``'s pending set: obligations that vanished from
    # the previous candidate without closure evidence, tied to the
    # candidate that dropped them.  Provisional while a complete,
    # otherwise identical retransmission of that same candidate can
    # still cure them; permanent once anything else follows.
    pending: set[str] = set()
    pending_key = None

    for index, row in enumerate(rounds):
        own: list[str] = []

        def flag(code: str):
            if code not in own:
                own.append(code)

        if row.sequence != index:
            flag("sequence_gap_or_out_of_order")
        if row.scope != scope:
            flag("scope_mismatch")
        if row.policy_id != policy_id:
            flag("policy_mismatch")
        if not row.history_complete:
            flag("history_incomplete")
        if row.verification_status is not VerificationStatus.COMPLETE:
            flag("verification_interrupted" if row.verification_status is VerificationStatus.INTERRUPTED else "verification_unverified")
        if any(type(getattr(row.evidence, name)) is not bool for name in row.evidence.__dataclass_fields__):
            flag("invalid_evidence")
        if row.open_ids & row.verified_closed:
            flag("open_and_verified_overlap")
        if row.new_fix and row.repair_id is None:
            flag("new_fix_without_repair_id")
        if not row.new_fix and row.repair_id is not None:
            flag("repair_id_without_new_fix")
        if previous is not None:
            regressed = _budget_regressed(previous.budget, row.budget)
            if regressed:
                flag(regressed)
        if row.round_id in seen_round_ids and seen_round_ids[row.round_id] != row:
            flag("round_conflict")
        # Identical redelivery of the immediately preceding distinct round
        # (same base+head+content) is skipped by ``progress`` and counts
        # nothing new.  Re-observing the same (base, head) key with any
        # other content conflicts, exactly as ``progress`` rejects it.
        duplicate = (
            previous_distinct is not None
            and previous_distinct.candidate_id == row.candidate_id
            and previous_distinct.base_id == row.base_id
            and previous_distinct.open_ids == row.open_ids
            and previous_distinct.verified_closed == row.verified_closed
            and previous_distinct.repair_id == row.repair_id
            and previous_distinct.verification_status == row.verification_status
        )
        # A supplementary delivery for the pending candidate -- same
        # base/head/repair/open set and a superset of the verified
        # closures already delivered for it, completely verified --
        # is the same candidate completed, not a conflict.  Partial
        # supersets stay pending; anything else on that key conflicts.
        valid_supplementary = (
            bool(pending)
            and pending_key == (row.candidate_id, row.base_id)
            and previous_distinct is not None
            and (previous_distinct.candidate_id, previous_distinct.base_id) == pending_key
            and row.repair_id == previous_distinct.repair_id
            and row.open_ids == previous_distinct.open_ids
            and previous_distinct.verified_closed <= row.verified_closed
            and row.verification_status is VerificationStatus.COMPLETE
            and not duplicate
        )
        same_pending_key = (
            bool(pending)
            and pending_key == (row.candidate_id, row.base_id)
            and previous_distinct is not None
            and (previous_distinct.candidate_id, previous_distinct.base_id) == pending_key
        )
        if (row.candidate_id, row.base_id) in seen_keys and not duplicate and not valid_supplementary:
            flag("candidate_conflict")
        if row.repair_id is not None and row.repair_id in repair_heads and not duplicate and not valid_supplementary:
            # Reusing a repair id is only the base-refresh case: the
            # immediately preceding distinct round is the same real head
            # on a different base, and the id was spent on that head.
            # Reuse on a different head, on the same base, or after an
            # intervening different head conflicts.
            legit_refresh = (
                previous_distinct is not None
                and previous_distinct.candidate_id == row.candidate_id
                and previous_distinct.base_id != row.base_id
                and repair_heads[row.repair_id] == row.candidate_id
            )
            if not legit_refresh:
                flag("repair_reused")

        if own:
            taint_all = own
            for code in taint_all:
                taint(code)
            tainted = True
        if pending and not duplicate and not valid_supplementary:
            # ``progress`` can only cure pending from the candidate that
            # dropped the obligations while it is still the previous
            # round.  Moving to another candidate, or a contradictory /
            # non-monotonic retransmission of the same key, abandons it.
            if not same_pending_key or (row.candidate_id, row.base_id) in seen_keys:
                taint("unexplained_disappearance")
                if not same_pending_key:
                    taint("progress_unknown")
                tainted = True

        # Per-interval metrics over the previous *distinct* candidate round.
        new_count = verified_count = recurrent_count = None
        net_decrease = None
        flat_after = flat
        if not tainted and not duplicate:
            if valid_supplementary:
                # Same candidate completed, not a new repair interval:
                # reflect only the newly delivered closures, without
                # recounting repair, stall or recurrence.  A partial
                # supplement stays pending (metrics stay None); a full
                # cure reports just the delta delivered on this round.
                delta = row.verified_closed - previous_distinct.verified_closed
                pending -= row.verified_closed
                if not pending:
                    pending_key = None
                    new_count = 0
                    verified_count = len(delta)
                    recurrent_count = 0
                closed_cumulative |= delta
                ever_closed |= delta
                flat_after = flat
            elif previous_distinct is None:
                # An initial verified closure seeds the closed set just as
                # ``progress`` seeds it, so a later reopening of that id
                # counts as recurrence instead of a brand-new obligation.
                new_count = len(row.open_ids)
                verified_count = len(row.verified_closed)
                recurrent_count = 0
                total_new += new_count
                closed_cumulative |= row.verified_closed
                ever_closed |= row.verified_closed
                flat_after = 0
            else:
                disappeared = previous_distinct.open_ids - row.open_ids - row.verified_closed
                # Mirror ``progress``'s closed set: reopenings leave
                # it, every verified closure on this candidate (seen
                # open before or not) enters it.
                recurrent_ids = closed_cumulative & row.open_ids
                interval_new = len(row.open_ids - previous_distinct.open_ids - closed_cumulative)
                same_base = row.base_id == previous_distinct.base_id
                # Consecutive-flat counting mirrors ``progress``: a
                # base change or a decrease resets it, a real fix on
                # a new head with no decrease increments it (counting
                # an empty front facing a non-empty candidate, but not
                # empty-to-empty), and an interval without a new repair
                # leaves it unchanged.
                if not same_base:
                    flat_after = 0
                elif row.new_fix and row.candidate_id != previous_distinct.candidate_id:
                    if (previous_distinct.open_ids or row.open_ids) and len(row.open_ids) >= len(previous_distinct.open_ids):
                        flat_after = flat + 1
                    else:
                        flat_after = 0
                elif not row.open_ids or len(row.open_ids) < len(previous_distinct.open_ids):
                    flat_after = 0
                else:
                    flat_after = flat
                if disappeared:
                    # Provisional, not yet permanent: this round stays
                    # undetermined, but its interval is accrued exactly
                    # once so a later same-candidate cure reflects it
                    # without recounting or rewriting this round.
                    pending |= disappeared
                    pending_key = (row.candidate_id, row.base_id)
                    total_new += interval_new
                    total_recurrences += len(recurrent_ids)
                    closed_cumulative = (closed_cumulative - recurrent_ids) | row.verified_closed
                    ever_closed |= row.verified_closed
                else:
                    new_count = interval_new
                    verified_count = len(row.verified_closed)
                    recurrent_count = len(recurrent_ids)
                    total_new += new_count
                    total_recurrences += recurrent_count
                    closed_cumulative = (closed_cumulative - recurrent_ids) | row.verified_closed
                    ever_closed |= row.verified_closed
                    if row.new_fix and same_base:
                        net_decrease = len(previous_distinct.open_ids) - len(row.open_ids)
            flat = flat_after

        prefix.append(_to_round(row))
        round_progress = Progress.UNKNOWN if tainted else progress(tuple(prefix))
        if round_progress is Progress.UNKNOWN and not tainted and not pending:
            flag("progress_unknown")
            taint("progress_unknown")
            tainted = True

        # Redelivery of the same candidate still gets a comparison, but its
        # interval produced no metrics above, so nothing is double-counted.
        # While pending closures remain, this prefix is undetermined and
        # proposes nothing; a full cure on this round clears pending, so
        # its own proposal uses only information available by now.
        proposed = None if (tainted or pending) else decide(
            row.evidence, row.budget, round_progress,
            authorized=row.authorized, no_fix=row.no_fix, repairable=row.repairable,
        )

        # Snapshot at this round only: a later cure never rewrites this
        # observation, and a cured round no longer carries the reason.
        pending_after = bool(pending)
        snapshot_reasons = tuple(reasons)
        if pending_after and "unexplained_disappearance" not in snapshot_reasons:
            snapshot_reasons += ("unexplained_disappearance",)
        undetermined = tainted or bool(own) or pending_after
        observations.append(
            ShadowRoundObservation(
                sequence=row.sequence,
                round_id=row.round_id,
                candidate_id=row.candidate_id,
                verification_status=row.verification_status,
                confirmed_open_count=len(row.open_ids),
                new_obligations=new_count,
                verified_closed_count=verified_count,
                recurrent_count=recurrent_count,
                net_decrease_per_fix=net_decrease,
                consecutive_flat_fixes=None if (tainted or duplicate or pending_after) else flat,
                progress=round_progress,
                legacy_action=row.legacy_action,
                proposed_action=proposed,
                differs_from_legacy=None if proposed is None else proposed is not row.legacy_action,
                authorized=row.authorized,
                run_remaining=row.budget.run_remaining,
                pr_remaining=row.budget.pr_remaining,
                undetermined=undetermined,
                undetermined_reasons=snapshot_reasons if undetermined else (),
            )
        )

        seen_round_ids.setdefault(row.round_id, row)
        seen_keys.setdefault((row.candidate_id, row.base_id), row)
        if row.repair_id is not None:
            repair_heads.setdefault(row.repair_id, row.candidate_id)
        if not duplicate:
            previous_distinct = row
        previous = row

    determinate = not tainted and not pending
    report_reasons = tuple(reasons)
    if pending and "unexplained_disappearance" not in report_reasons:
        report_reasons += ("unexplained_disappearance",)
    last = rounds[-1]
    return ShadowReport(
        scope=scope,
        observations=tuple(observations),
        determinate=determinate,
        undetermined_reasons=report_reasons,
        cumulative_new_obligations=total_new if determinate else None,
        cumulative_verified_closed=len(ever_closed) if determinate else None,
        cumulative_recurrences=total_recurrences if determinate else None,
        latest_run_remaining=last.budget.run_remaining,
        latest_pr_remaining=last.budget.pr_remaining,
    )
