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
    ids whose closure was confirmed on an earlier candidate; a mere absence
    from a later round is never a closure.  ``budget`` is the adapter's
    snapshot at this round (both residuals preserved across runs/baselines).
    ``legacy_action`` is what the existing stage did for this round.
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
    seen_candidates: dict[str, ShadowRound] = {}
    used_repairs: set[str] = set()
    prefix: list[Round] = []
    previous: ShadowRound | None = None
    previous_distinct: ShadowRound | None = None
    closed_cumulative: set[str] = set()
    ever_closed: set[str] = set()
    flat = 0
    total_new = 0
    total_recurrences = 0
    tainted = False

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
        if row.repair_id is not None and row.repair_id in used_repairs and seen_candidates.get(row.candidate_id) is not row:
            # A repair id already spent on a *different* candidate conflicts;
            # identical redelivery of the same candidate is handled below.
            prior = next((r for r in rounds[:index] if r.repair_id == row.repair_id), None)
            if prior is not None and prior.candidate_id != row.candidate_id:
                flag("repair_reused")

        duplicate = False
        prior_candidate = seen_candidates.get(row.candidate_id)
        if prior_candidate is not None:
            same_content = (
                prior_candidate.base_id == row.base_id
                and prior_candidate.open_ids == row.open_ids
                and prior_candidate.verified_closed == row.verified_closed
                and prior_candidate.repair_id == row.repair_id
                and prior_candidate.verification_status == row.verification_status
            )
            if same_content and prior_candidate.candidate_id == row.candidate_id:
                duplicate = True
            else:
                flag("candidate_conflict")

        if own:
            taint_all = own
            for code in taint_all:
                taint(code)
            tainted = True

        # Per-interval metrics over the previous *distinct* candidate round.
        new_count = verified_count = recurrent_count = None
        net_decrease = None
        flat_after = flat
        if not tainted and not duplicate:
            if previous_distinct is None:
                if row.verified_closed:
                    flag("closure_without_prior")
                    taint("closure_without_prior")
                    tainted = True
                else:
                    new_count = len(row.open_ids)
                    verified_count = 0
                    recurrent_count = 0
                    total_new += new_count
                    flat_after = 0
            else:
                disappeared = previous_distinct.open_ids - row.open_ids - row.verified_closed
                stray = row.verified_closed - previous_distinct.open_ids
                if disappeared:
                    flag("unexplained_disappearance")
                    taint("unexplained_disappearance")
                    tainted = True
                elif stray:
                    flag("closure_without_open_obligation")
                    taint("closure_without_open_obligation")
                    tainted = True
                else:
                    recurrent_ids = closed_cumulative & row.open_ids
                    new_count = len(row.open_ids - previous_distinct.open_ids - closed_cumulative)
                    verified_count = len(previous_distinct.open_ids & row.verified_closed)
                    recurrent_count = len(recurrent_ids)
                    total_new += new_count
                    total_recurrences += recurrent_count
                    newly = previous_distinct.open_ids & row.verified_closed
                    closed_cumulative |= newly
                    ever_closed |= newly
                    closed_cumulative -= recurrent_ids
                    same_base = row.base_id == previous_distinct.base_id
                    if row.new_fix and same_base:
                        net_decrease = len(previous_distinct.open_ids) - len(row.open_ids)
                    if not row.new_fix or not same_base or row.candidate_id == previous_distinct.candidate_id:
                        flat_after = 0
                    elif previous_distinct.open_ids and len(row.open_ids) >= len(previous_distinct.open_ids):
                        flat_after = flat + 1
                    else:
                        flat_after = 0
            flat = flat_after

        prefix.append(_to_round(row))
        round_progress = Progress.UNKNOWN if tainted else progress(tuple(prefix))
        if round_progress is Progress.UNKNOWN and not tainted:
            flag("progress_unknown")
            taint("progress_unknown")
            tainted = True

        # Redelivery of the same candidate still gets a comparison, but its
        # interval produced no metrics above, so nothing is double-counted.
        proposed = None if tainted else decide(
            row.evidence, row.budget, round_progress,
            authorized=row.authorized, no_fix=row.no_fix, repairable=row.repairable,
        )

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
                consecutive_flat_fixes=None if (tainted or duplicate) else flat,
                progress=round_progress,
                legacy_action=row.legacy_action,
                proposed_action=proposed,
                differs_from_legacy=None if proposed is None else proposed is not row.legacy_action,
                authorized=row.authorized,
                run_remaining=row.budget.run_remaining,
                pr_remaining=row.budget.pr_remaining,
                undetermined=tainted or bool(own),
                undetermined_reasons=tuple(reasons) if tainted else (),
            )
        )

        seen_round_ids.setdefault(row.round_id, row)
        if row.candidate_id not in seen_candidates:
            seen_candidates[row.candidate_id] = row
        if row.repair_id is not None:
            used_repairs.add(row.repair_id)
        if not duplicate:
            previous_distinct = row
        previous = row

    determinate = not tainted
    last = rounds[-1]
    return ShadowReport(
        scope=scope,
        observations=tuple(observations),
        determinate=determinate,
        undetermined_reasons=tuple(reasons),
        cumulative_new_obligations=total_new if determinate else None,
        cumulative_verified_closed=len(ever_closed) if determinate else None,
        cumulative_recurrences=total_recurrences if determinate else None,
        latest_run_remaining=last.budget.run_remaining,
        latest_pr_remaining=last.budget.pr_remaining,
    )
