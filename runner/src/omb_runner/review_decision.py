"""Pure preview of a review decision. No gate, runner state or publishing side effects."""

from dataclasses import dataclass, fields, replace
from enum import StrEnum


@dataclass(frozen=True)
class Evidence:
    legacy_allows: bool
    bound: bool
    coverage_complete: bool
    tests_passed: bool
    no_blockers: bool
    no_should_fix: bool
    no_required_unverified: bool
    prior_resolved: bool

    @property
    def eligible(self) -> bool:
        # In particular, timeouts and missing evidence can never turn into a pass.
        return all(
            value is True
            for value in (
                self.legacy_allows,
                self.bound,
                self.coverage_complete,
                self.tests_passed,
                self.no_blockers,
                self.no_should_fix,
                self.no_required_unverified,
                self.prior_resolved,
            )
        )


@dataclass(frozen=True)
class Round:
    """One report in a trusted PR scope. First reports establish candidate order."""

    base: str
    head: str
    open_ids: frozenset[str]
    verified_closed: frozenset[str] = frozenset()
    complete: bool = True
    repair_id: str | None = None


class Progress(StrEnum):
    ACTIVE = "active"
    UNKNOWN = "unknown"
    STALLED = "stalled"
    RECURRENT = "recurrent"


def _candidate_rounds(rounds: tuple[Round, ...]) -> tuple[Round, ...]:
    """Resolve report deliveries into candidate order, or return no valid history."""
    candidates: dict[tuple[str, str], Round] = {}
    accepted: set[Round] = set()
    pending: dict[tuple[str, str], frozenset[str]] = {}
    previous_open: frozenset[str] = frozenset()
    for row in rounds:
        key = (row.base, row.head)
        if (
            row.complete is not True
            or not isinstance(row.open_ids, frozenset)
            or not isinstance(row.verified_closed, frozenset)
            or row.open_ids & row.verified_closed
            or not all(_identity(i) for i in (*key, *row.open_ids, *row.verified_closed))
            or (row.repair_id is not None and not _identity(row.repair_id))
        ):
            return ()
        if row in accepted:
            continue
        candidate = candidates.get(key)
        if candidate is None:
            missing = previous_open - row.open_ids - row.verified_closed
            previous_open = row.open_ids
        else:
            # One normalization rule for supplementary evidence: an exact
            # replay (handled above) or strict monotonic growth of
            # verified_closed for the same base/head/repair/open set.
            # This applies whether the candidate's hold is still pending,
            # was released by an earlier partial delivery, or never had a
            # hold, so delivery order cannot change the candidate that
            # progress() later judges.  Any regression, conflict, or
            # unaccepted subset is not strict growth and is rejected.
            if (
                row.repair_id != candidate.repair_id
                or row.open_ids != candidate.open_ids
                or not candidate.verified_closed < row.verified_closed
            ):
                return ()
            missing = pending[key] - row.verified_closed if key in pending else frozenset()

        if missing:
            pending[key] = missing
        else:
            pending.pop(key, None)
        # Updating the report keeps the candidate at its first position, so
        # late evidence is available before counting subsequent reopenings.
        candidates[key] = row
        accepted.add(row)

    return () if pending else tuple(candidates.values())


def progress(rounds: tuple[Round, ...]) -> Progress:
    """Only credit verified closures. A retry of the same head is not a new repair."""
    candidates = _candidate_rounds(rounds)
    if not candidates:
        return Progress.UNKNOWN
    repair_heads = {}
    closed = set()
    reopened = set()
    previous = None
    flat = 0
    recurrent = False
    for row in candidates:
        repair_id = row.repair_id
        if repair_id is not None:
            if repair_id in repair_heads:
                # Refreshing the base can re-observe the repair on the unchanged head.
                if previous is None or row.base == previous.base or row.head != previous.head:
                    return Progress.UNKNOWN
                if repair_heads[repair_id] != row.head:
                    return Progress.UNKNOWN
            repair_heads[repair_id] = row.head
        if previous is not None:
            if row.base != previous.base:
                flat = 0
            elif repair_id is not None and row.head != previous.head:
                if (previous.open_ids or row.open_ids) and len(row.open_ids) >= len(previous.open_ids):
                    flat += 1
                else:
                    flat = 0
            elif not row.open_ids or len(row.open_ids) < len(previous.open_ids):
                flat = 0
        recurrence = closed & row.open_ids
        if recurrence & reopened:
            recurrent = True
        reopened.update(recurrence)
        closed.difference_update(recurrence)
        closed.update(row.verified_closed)
        if not row.open_ids:
            recurrent = False
        previous = row
    if recurrent:
        return Progress.RECURRENT
    if flat >= 2:
        return Progress.STALLED
    return Progress.ACTIVE


class Action(StrEnum):
    RECHECK_PUBLICATION = "recheck_publication"
    REPAIR = "repair"
    VERIFY = "verify"
    STOP = "stop"
    REPLAN = "replan"


def _identity(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


@dataclass(frozen=True)
class Budget:
    run_remaining: int
    pr_remaining: int
    reservations: frozenset[str] = frozenset()
    amendments: tuple[tuple[str, int], ...] = ()

    def __post_init__(self):
        for n in (self.run_remaining, self.pr_remaining):
            if type(n) is not int or n < 0:
                raise ValueError("invalid repair budget")

        if not isinstance(self.reservations, frozenset) or not all(map(_identity, self.reservations)):
            raise ValueError("invalid reservation history")
        if (
            not isinstance(self.amendments, tuple)
            or any(
                not isinstance(pair, tuple)
                or len(pair) != 2
                or not _identity(pair[0])
                or type(pair[1]) is not int
                or pair[1] < 0
                for pair in self.amendments
            )
            or len(dict(self.amendments)) != len(self.amendments)
        ):
            raise ValueError("invalid amendment history")

    def amend(self, change_id: str, remaining: int, *, authorized: bool) -> "Budget":
        """Model an independently verified, version-bound PR limit change. Never refund a reservation."""
        if authorized is not True or not _identity(change_id) or type(remaining) is not int or remaining < 0:
            raise ValueError("invalid limit change")
        changes = dict(self.amendments)
        if change_id in changes:
            if changes[change_id] != remaining:
                raise ValueError("conflicting limit change")
            return self
        return replace(self, pr_remaining=remaining, amendments=self.amendments + ((change_id, remaining),))

    def reserve(self, request_id: str) -> "Budget":
        """Model a new, authorized reservation. Actual durable commit belongs to the runner."""
        if not _identity(request_id):
            raise ValueError("missing reservation identity")
        if request_id in self.reservations:
            return self
        if not self.run_remaining or not self.pr_remaining:
            raise ValueError("repair budget exhausted")
        return replace(
            self,
            run_remaining=self.run_remaining - 1,
            pr_remaining=self.pr_remaining - 1,
            reservations=self.reservations | {request_id},
        )


def decide(
    evidence: Evidence, budget: Budget, history: Progress, *, authorized: bool, no_fix: bool, repairable: bool
) -> Action:
    """A proposal to recheck publication never grants permission to publish."""
    if (
        not isinstance(history, Progress)
        or history is Progress.UNKNOWN
        or any(type(getattr(evidence, f.name)) is not bool for f in fields(Evidence))
        or not all(
            value is True
            for value in (
                evidence.bound,
                evidence.coverage_complete,
                evidence.no_required_unverified,
            )
        )
    ):
        return Action.VERIFY
    if history in (Progress.STALLED, Progress.RECURRENT):
        return Action.REPLAN
    if evidence.eligible:
        return Action.RECHECK_PUBLICATION
    # Prior gaps, a failed legacy gate alone, or an unknown flag are not repair instructions.
    if not any(
        value is False
        for value in (
            evidence.tests_passed,
            evidence.no_blockers,
            evidence.no_should_fix,
        )
    ):
        return Action.VERIFY
    if (
        authorized is not True
        or no_fix is not False
        or repairable is not True
        or min(budget.run_remaining, budget.pr_remaining) == 0
    ):
        return Action.STOP
    return Action.REPAIR
