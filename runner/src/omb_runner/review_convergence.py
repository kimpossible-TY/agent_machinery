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


def _replay_candidates(candidates):
    """Interval metrics over candidate order, mirroring ``progress``.

    ``candidates`` are the latest accepted ``Round`` per (base, head) key in
    first-report order.  Replaying them from scratch restores stall and
    recurrence accounting at the candidate that originally dropped each
    obligation, so a late supplement neither becomes the last candidate nor
    recounts a repair, closure or reopening.
    """
    intervals = []
    closed = set()
    ever_closed = set()
    previous = None
    flat = 0
    total_new = 0
    total_recurrences = 0
    for row in candidates:
        if previous is None:
            new_count = len(row.open_ids)
            verified_count = len(row.verified_closed)
            recurrent_ids = frozenset()
            net_decrease = None
            flat_after = 0
        else:
            recurrent_ids = closed & row.open_ids
            new_count = len(row.open_ids - previous.open_ids - closed)
            verified_count = len(row.verified_closed)
            if row.base != previous.base:
                flat = 0
            elif row.repair_id is not None and row.head != previous.head:
                if (previous.open_ids or row.open_ids) and len(row.open_ids) >= len(previous.open_ids):
                    flat += 1
                else:
                    flat = 0
            elif not row.open_ids or len(row.open_ids) < len(previous.open_ids):
                flat = 0
            flat_after = flat
            net_decrease = (
                len(previous.open_ids) - len(row.open_ids)
                if row.repair_id is not None and row.base == previous.base
                else None
            )
        intervals.append((new_count, verified_count, len(recurrent_ids), net_decrease, flat_after))
        total_new += new_count
        total_recurrences += len(recurrent_ids)
        closed = (closed - recurrent_ids) | row.verified_closed
        ever_closed |= row.verified_closed
        previous = row
    return intervals, total_new, total_recurrences, len(ever_closed), flat


def _budget_regressed(previous: Budget, current: Budget) -> str | None:
    if not previous.reservations <= current.reservations:
        return "reservation_lost"
    old_count = len(previous.amendments)
    if current.amendments[:old_count] != previous.amendments:
        return "amendment_conflict"
    added = len(current.reservations) - len(previous.reservations)
    if len(current.amendments) > old_count:
        # New reservations may precede or follow the last authorized change.
        # Only those after it consume the newly assigned balance.
        last_limit = current.amendments[-1][1]
        if not 0 <= last_limit - current.pr_remaining <= added:
            return "amendment_conflict"
    else:
        if current.pr_remaining > previous.pr_remaining:
            return "budget_increased_without_amendment"
        if previous.pr_remaining - current.pr_remaining < added:
            return "unaccounted_reservation"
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
    repair_heads: dict[str, str] = {}
    prefix: list[Round] = []
    previous: ShadowRound | None = None
    run_balances: dict[str, int] = {}
    tainted = False
    # Mirror ``progress``'s candidate resolution: first reports establish
    # candidate order, each (base, head) key keeps its first position when
    # a supplement updates it, and obligations that vanished without
    # closure evidence stay pending *per candidate* until that same
    # candidate's complete monotonic supplement cures them -- whenever in
    # arrival order it turns up.  Pending is provisional, never a
    # permanent taint by itself.
    candidate_order: list[tuple[str, str]] = []
    candidate_latest: dict[tuple[str, str], ShadowRound] = {}
    accepted: set[tuple] = set()
    pending: dict[tuple[str, str], frozenset[str]] = {}
    previous_first_open: frozenset[str] = frozenset()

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
        if row.run_id in run_balances and row.budget.run_remaining > run_balances[row.run_id]:
            flag("run_budget_increased")
        run_balances[row.run_id] = row.budget.run_remaining
        if row.round_id in seen_round_ids and seen_round_ids[row.round_id] != row:
            flag("round_conflict")
        # Classify this delivery exactly as ``progress`` resolves reports
        # into candidates: an exact redelivery of an already accepted
        # report is skipped wherever it arrives; the first report for a
        # (base, head) key establishes that candidate; a repeat report is
        # a supplement when repair id and open set match that key and
        # verified closures strictly grow on the accepted evidence --
        # whether the candidate is still pending, was already released
        # by an earlier supplement, or never had a hold.  Anything else
        # on a known key conflicts, as ``progress`` rejects it.
        # Supplements may arrive after intervening candidates or a base
        # refresh; they update only their own (base, head) candidate in
        # place and never migrate another candidate's pending hold.
        key = (row.base_id, row.candidate_id)
        decision_report = (
            row.base_id, row.candidate_id, row.open_ids, row.verified_closed,
            row.verification_status is VerificationStatus.COMPLETE, row.repair_id,
        )
        redelivery = decision_report in accepted
        known = candidate_latest.get(key)
        previous_first = candidate_latest[candidate_order[-1]] if candidate_order else None
        valid_supplementary = (
            known is not None
            and not redelivery
            and row.repair_id == known.repair_id
            and row.open_ids == known.open_ids
            and known.verified_closed < row.verified_closed
            and row.verification_status is VerificationStatus.COMPLETE
        )
        if known is not None and not redelivery and not valid_supplementary:
            flag("candidate_conflict")
        if row.repair_id is not None and row.repair_id in repair_heads and not redelivery and not valid_supplementary:
            # Reusing a repair id is only the base-refresh case: the
            # preceding candidate in candidate order is the same real
            # head on a different base, and the id was spent on that head.
            legit_refresh = (
                previous_first is not None
                and previous_first.candidate_id == row.candidate_id
                and previous_first.base_id != row.base_id
                and repair_heads[row.repair_id] == row.candidate_id
            )
            if not legit_refresh:
                flag("repair_reused")

        if own:
            for code in own:
                taint(code)
            tainted = True

        # Update candidate state (never on a redelivery or a conflict).
        supplement_delta = frozenset()
        if not redelivery and known is None:
            missing = previous_first_open - row.open_ids - row.verified_closed
            if missing:
                pending[key] = missing
            previous_first_open = row.open_ids
            candidate_order.append(key)
            candidate_latest[key] = row
            accepted.add(decision_report)
            if row.repair_id is not None:
                repair_heads.setdefault(row.repair_id, row.candidate_id)
        elif valid_supplementary:
            supplement_delta = row.verified_closed - known.verified_closed
            # Only this key's own hold can shrink; a supplement to a
            # never-held or already-released candidate leaves every
            # other candidate's pending entry untouched.
            missing = pending.get(key, frozenset()) - row.verified_closed
            if missing:
                pending[key] = missing
            else:
                pending.pop(key, None)
            candidate_latest[key] = row
            accepted.add(decision_report)
        pending_after_update = bool(pending)

        # Per-delivery metrics.  A first report is the interval ending at
        # its candidate in candidate order; a curing supplement reports
        # only the closures it newly delivered; a redelivery reports
        # nothing.  While any candidate is pending (or the history is
        # tainted) this snapshot stays undetermined with no metrics, and
        # a later cure never rewrites it.
        new_count = verified_count = recurrent_count = None
        net_decrease = None
        flat_observation = None
        if not tainted and not pending_after_update and not redelivery:
            replayed = [_to_round(candidate_latest[k]) for k in candidate_order]
            intervals, _, _, _, replay_flat = _replay_candidates(replayed)
            if valid_supplementary:
                new_count = 0
                verified_count = len(supplement_delta)
                recurrent_count = 0
                flat_observation = replay_flat
            else:
                new_count, verified_count, recurrent_count, net_decrease, flat_observation = intervals[-1]

        prefix.append(_to_round(row))
        round_progress = Progress.UNKNOWN if tainted else progress(tuple(prefix))
        if round_progress is Progress.UNKNOWN and not tainted and not pending_after_update:
            # ``progress`` rejects this prefix for a reason the shadow
            # checks above did not name; taint permanently rather than
            # presenting metrics or a proposal from it.
            taint("progress_unknown")
            tainted = True
            new_count = verified_count = recurrent_count = None
            net_decrease = None
            flat_observation = None

        # A redelivery or supplement still gets a comparison against the
        # reconstructed candidate-order progress, but produced no new
        # interval metrics above, so nothing is double-counted.  While
        # any candidate stays pending this prefix is undetermined and
        # proposes nothing; the round that clears the last pending entry
        # proposes from the evidence available on that delivery.
        proposed = None if (tainted or pending_after_update) else decide(
            row.evidence, row.budget, round_progress,
            authorized=row.authorized, no_fix=row.no_fix, repairable=row.repairable,
        )

        # Snapshot at this round only: a later cure never rewrites this
        # observation, and a cured round no longer carries the reason.
        snapshot_reasons = tuple(reasons)
        if pending_after_update and "unexplained_disappearance" not in snapshot_reasons:
            snapshot_reasons += ("unexplained_disappearance",)
        undetermined = tainted or bool(own) or pending_after_update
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
                consecutive_flat_fixes=flat_observation,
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
        previous = row

    determinate = not tainted and not pending
    report_reasons = tuple(reasons)
    if pending:
        if "unexplained_disappearance" not in report_reasons:
            report_reasons += ("unexplained_disappearance",)
        if "progress_unknown" not in report_reasons:
            report_reasons += ("progress_unknown",)
    # Cumulative totals are reconstructed once over candidate order from
    # the latest accepted report per candidate, so late supplements are
    # counted at their original candidate and never twice.
    if determinate:
        replayed = [_to_round(candidate_latest[k]) for k in candidate_order]
        _, total_new, total_recurrences, cumulative_closed, _ = _replay_candidates(replayed)
    else:
        total_new = total_recurrences = cumulative_closed = None
    last = rounds[-1]
    return ShadowReport(
        scope=scope,
        observations=tuple(observations),
        determinate=determinate,
        undetermined_reasons=report_reasons,
        cumulative_new_obligations=total_new,
        cumulative_verified_closed=cumulative_closed,
        cumulative_recurrences=total_recurrences,
        latest_run_remaining=last.budget.run_remaining,
        latest_pr_remaining=last.budget.pr_remaining,
    )
