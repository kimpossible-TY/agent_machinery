"""Candidate-only verifier scope for merge reviews.

This module is the single owner for separating *this run's downstream*
conditions (final gate, merge-status posting, PR merge) from the obligations a
merge code reviewer must verify.  It operates only on a copy of the task used
for the verifier prompt/snapshot: the original task, persisted run context and
non-merge reviews are never mutated here.

Separation is deliberately conservative.  A downstream-outcome item is
removed only when

* the whole item is a pure downstream outcome (never a defect in the status
  posting / merge code itself, and never a mixed defect-plus-outcome item), and
* its source is certain: either it carries a PR number that uniquely matches
  the PR identified by structured context fields, it carries no PR number but a
  structured current PR exists, or it is explicitly scoped to this run/review.

When the current PR cannot be identified unambiguously (no structured source,
or structured sources disagree), numbered items are preserved.  Free text in
the goal/acceptance/title is never used to identify the current PR, because
such text may itself mention another PR.
"""

import re

BRANCH_REVIEW_TASK_ID = "BRANCH-REVIEW"
BRANCH_REVIEW_AGGREGATE_ACCEPTANCE = (
    "All configured verifiers and repository invariants pass cleanly."
)
VERIFIER_SCOPE_ACCEPTANCE = (
    "담당 검증 범위에서 후보 변경과 필수 근거를 확인하라. 실제 필수 검증 누락은 unverified_items에 남긴다. "
    "이번 실행의 최종 게이트 판정, omb-runner/merge 상태 게시와 PR 병합은 검수 이후 러너가 수행한다. "
    "이 후속 단계의 완료 여부를 검수하거나 unverified_items에 넣지 말라. "
    "단, 변경된 코드가 이 단계를 구현한다면 그 동작과 테스트는 검토한다."
)

MALFORMED_ACCEPTANCE_PREFIX = "malformed_merge_checkpoint_acceptance"
MALFORMED_VERIFICATION_PREFIX = "malformed_verification"
MALFORMED_LEASE_PREFIX = "malformed_lease_inputs"
MALFORMED_EVIDENCE_PREFIX = "malformed_checkpoint_evidence"


def _prefixed_error(error):
    text = str(error)
    if (
        text == MALFORMED_ACCEPTANCE_PREFIX
        or text.startswith(f"{MALFORMED_ACCEPTANCE_PREFIX}:")
        or text == MALFORMED_VERIFICATION_PREFIX
        or text.startswith(f"{MALFORMED_VERIFICATION_PREFIX}:")
        or text == MALFORMED_LEASE_PREFIX
        or text.startswith(f"{MALFORMED_LEASE_PREFIX}:")
        or text == MALFORMED_EVIDENCE_PREFIX
        or text.startswith(f"{MALFORMED_EVIDENCE_PREFIX}:")
    ):
        return text
    return f"{MALFORMED_ACCEPTANCE_PREFIX}:{text}"


class MalformedCheckpointError(ValueError):
    """Structured rejection for a stored merge checkpoint with bad task data."""

    def __init__(self, errors):
        self.errors = [_prefixed_error(error) for error in errors]
        super().__init__(", ".join(self.errors))


# ---------------------------------------------------------------------------
# Checkpoint task-data validation
# ---------------------------------------------------------------------------

def verification_errors(task_snapshot) -> list[str]:
    """Return structured error codes for a task snapshot's optional verification.

    Omitting ``verification`` is a valid optional omission and an empty list
    is a valid explicit no-command list.  Any explicitly present non-list
    value (including falsey values such as ``None``, ``False``, ``0``, ``""``
    and ``{}``) is malformed, as is a list containing non-string or blank
    command entries.  Malformed values must never be silently replaced with
    an empty command list.
    """
    if not isinstance(task_snapshot, dict):
        return [f"{MALFORMED_VERIFICATION_PREFIX}:task_snapshot_not_object"]
    if "verification" not in task_snapshot:
        return []
    value = task_snapshot["verification"]
    if not isinstance(value, list):
        return [f"{MALFORMED_VERIFICATION_PREFIX}:not_a_list"]
    return [
        f"{MALFORMED_VERIFICATION_PREFIX}:item[{index}]"
        for index, item in enumerate(value)
        if not isinstance(item, str) or not item.strip() or "\0" in item
    ]


def verification_commands(task_snapshot) -> list[str]:
    """Return validated optional verification commands as a list.

    Omitted ``verification`` and an explicit empty list both resolve to ``[]``.
    An explicitly present malformed value raises
    :class:`MalformedCheckpointError` through the shared
    :func:`verification_errors` contract instead of becoming an empty list.
    """
    errors = verification_errors(task_snapshot)
    if errors:
        raise MalformedCheckpointError(errors)
    return list(task_snapshot.get("verification", []))


def checkpoint_dict(value) -> dict:
    """Return a copy of a stored checkpoint mapping, or ``{}`` for non-dicts.

    Review evidence fields (plan, preflight, results, substeps) are treated as
    absent when malformed/non-dict, matching the deep-review checkpoint
    tolerance.  Malformed evidence is never promoted into a successful review
    or used to skip required verification.
    """
    return dict(value) if isinstance(value, dict) else {}


def _is_nonempty_string(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def checkpoint_evidence_errors(ctx) -> list[str]:
    """Validate stored review evidence consumed directly by GATING.

    These optional fields may be omitted (legacy/unset).  When explicitly
    present, each field and the nested containers GATING reads must have the
    expected shape: a non-mapping is malformed rather than an absent empty
    mapping, so a corrupted checkpoint can never crash GATING or silently drop
    mandatory results or recorded defects.  ``verification_results={}`` stays
    valid (required-role gaps are still reported by the gate itself), while a
    supplied ``verification_preflight`` must carry the fields GATING indexes.
    """
    if not isinstance(ctx, dict):
        return [f"{MALFORMED_EVIDENCE_PREFIX}:checkpoint_not_object"]

    errors: list[str] = []

    def add(detail: str) -> None:
        errors.append(f"{MALFORMED_EVIDENCE_PREFIX}:{detail}")

    if "merge_candidate" in ctx:
        merge = ctx["merge_candidate"]
        if not isinstance(merge, dict):
            add("merge_candidate:not_a_mapping")
        else:
            for field in ("base_sha", "candidate_sha"):
                if field not in merge:
                    add(f"merge_candidate:{field}:missing")
                elif not _is_nonempty_string(merge[field]):
                    add(f"merge_candidate:{field}:not_a_string")

    if "verification_specs" in ctx and ctx["verification_specs"] is not None:
        specs = ctx["verification_specs"]
        if not isinstance(specs, list):
            add("verification_specs:not_a_list")
        else:
            for index, spec in enumerate(specs):
                if not isinstance(spec, dict):
                    add(f"verification_specs:item[{index}]:not_a_mapping")
                elif not _is_nonempty_string(spec.get("role")):
                    add(f"verification_specs:item[{index}]:role:invalid")

    if "verification_results" in ctx:
        results = ctx["verification_results"]
        if not isinstance(results, dict):
            add("verification_results:not_a_mapping")
        else:
            for role, result in results.items():
                if not _is_nonempty_string(role):
                    add(f"verification_results:{role!r}:role:invalid")
                    continue
                if not isinstance(result, dict):
                    add(f"verification_results:{role}:not_a_mapping")
                    continue
                for field in ("findings", "evidence", "unverified_items"):
                    if field in result and not isinstance(result[field], list):
                        add(f"verification_results:{role}:{field}:not_a_list")

    if "verification_preflight" in ctx:
        preflight = ctx["verification_preflight"]
        if not isinstance(preflight, dict):
            add("verification_preflight:not_a_mapping")
        else:
            for field in ("results", "failures", "invariant_results", "warnings"):
                if field not in preflight:
                    add(f"verification_preflight:{field}:missing")
                    continue
                value = preflight[field]
                if not isinstance(value, list):
                    add(f"verification_preflight:{field}:not_a_list")
                    continue
                for index, item in enumerate(value):
                    if not isinstance(item, dict):
                        add(f"verification_preflight:{field}:item[{index}]:not_a_mapping")
            for field in ("candidate_sha", "fingerprint", "base_sha"):
                if field not in preflight:
                    add(f"verification_preflight:{field}:missing")
            for field in ("candidate_sha", "base_sha"):
                if field in preflight and not isinstance(preflight[field], str):
                    add(f"verification_preflight:{field}:not_a_string")
            if (
                "fingerprint" in preflight
                and preflight["fingerprint"] is not None
                and not isinstance(preflight["fingerprint"], str)
            ):
                add("verification_preflight:fingerprint:not_a_string")
            if "invariant_rules" in preflight and not isinstance(preflight["invariant_rules"], list):
                add("verification_preflight:invariant_rules:not_a_list")
            if "missing_ledger" in preflight and not isinstance(preflight["missing_ledger"], str):
                add("verification_preflight:missing_ledger:not_a_string")

    return errors


def split_malformed_checkpoint_errors(errors) -> tuple[list[str], list[str]]:
    """Split structured malformed-checkpoint errors into acceptance/verification."""
    acceptance: list[str] = []
    verification: list[str] = []
    for error in errors:
        text = str(error)
        if (
            text == MALFORMED_VERIFICATION_PREFIX
            or text.startswith(f"{MALFORMED_VERIFICATION_PREFIX}:")
        ):
            verification.append(text)
        else:
            acceptance.append(text)
    return acceptance, verification


def acceptance_errors(task_snapshot) -> list[str]:
    """Return structured error codes for a task snapshot's acceptance/task data.

    A valid acceptance is exactly what the existing constructors accept: a
    non-empty list of non-empty strings.  Missing keys, a bare string (which
    must never be iterated character-by-character), non-list containers,
    empty lists, and non-string/blank items are all malformed.  The optional
    ``verification`` field is validated with the shared verification rules.
    """
    if not isinstance(task_snapshot, dict):
        return [f"{MALFORMED_ACCEPTANCE_PREFIX}:task_snapshot_not_object"]
    errors = []
    if "acceptance" not in task_snapshot:
        errors.append(f"{MALFORMED_ACCEPTANCE_PREFIX}:missing")
    else:
        value = task_snapshot["acceptance"]
        if not isinstance(value, list):
            errors.append(f"{MALFORMED_ACCEPTANCE_PREFIX}:not_a_list")
        elif not value:
            errors.append(f"{MALFORMED_ACCEPTANCE_PREFIX}:empty")
        else:
            errors.extend(
                f"{MALFORMED_ACCEPTANCE_PREFIX}:item[{index}]"
                for index, item in enumerate(value)
                if not isinstance(item, str) or not item.strip()
            )
    errors.extend(verification_errors(task_snapshot))
    return errors


def checkpoint_acceptance_errors(ctx) -> list[str]:
    """Validate task acceptance and optional verification in a run checkpoint."""
    if not isinstance(ctx, dict):
        return [f"{MALFORMED_ACCEPTANCE_PREFIX}:task_snapshot_not_object"]
    return acceptance_errors(ctx.get("task_snapshot"))


def checkpoint_verification_errors(ctx) -> list[str]:
    """Validate only the optional verification stored in a run checkpoint."""
    if not isinstance(ctx, dict):
        return [f"{MALFORMED_VERIFICATION_PREFIX}:task_snapshot_not_object"]
    return verification_errors(ctx.get("task_snapshot"))


def lease_errors(task_snapshot) -> list[str]:
    """Return structured error codes for a task snapshot's lease inputs.

    ``write_paths`` and ``resources`` are optional task fields: omission is a
    valid empty lease input.  Any explicitly present non-list value (including
    falsey values such as ``None``, ``False``, ``0``, ``""`` and ``{}``) is
    malformed, as is a list containing non-string, blank, or NUL entries.
    Malformed values must never be silently replaced with an empty list,
    because that would drop write or shared-resource leases before execution.
    """
    if not isinstance(task_snapshot, dict):
        return [f"{MALFORMED_LEASE_PREFIX}:task_snapshot_not_object"]
    errors = []
    for field in ("write_paths", "resources"):
        if field not in task_snapshot:
            continue
        value = task_snapshot[field]
        if not isinstance(value, list):
            errors.append(f"{MALFORMED_LEASE_PREFIX}:{field}:not_a_list")
            continue
        errors.extend(
            f"{MALFORMED_LEASE_PREFIX}:{field}:item[{index}]"
            for index, item in enumerate(value)
            if not isinstance(item, str) or not item.strip() or "\0" in item
        )
    return errors


def checkpoint_lease_errors(ctx) -> list[str]:
    """Validate task lease inputs stored in a run checkpoint."""
    if not isinstance(ctx, dict):
        return [f"{MALFORMED_LEASE_PREFIX}:task_snapshot_not_object"]
    return lease_errors(ctx.get("task_snapshot"))


def lease_lists(task_snapshot) -> tuple[list[str], list[str]]:
    """Return validated ``(write_paths, resources)`` lease lists.

    Raises :class:`MalformedCheckpointError` instead of substituting empty
    lists for malformed values so every caller uses the same lease contract.
    """
    errors = lease_errors(task_snapshot)
    if errors:
        raise MalformedCheckpointError(errors)
    return (
        list(task_snapshot.get("write_paths", [])),
        list(task_snapshot.get("resources", [])),
    )


# ---------------------------------------------------------------------------
# Current-PR identification from structured fields only
# ---------------------------------------------------------------------------

_PR_TEXT_RE = re.compile(r"(?<![A-Za-z0-9])(?:PR|pull request)\s*#?\s*([0-9]+)(?!\d)", re.I)
_PR_ID_RE = re.compile(r"(?:^|[-_])pr-([0-9]+)(?=$|[-_])", re.I)
_PR_KEYS = ("deliver_pr", "pr_number", "pull_request_number", "pull_request")


# Single PR-number policy shared by structured fields, structured IDs,
# free-text classification, and display/aggregate formatting: an overlong
# digit string is invalid (never converted), so formatting a valid number
# back to text can never trip Python's int<->str digit limit.
MAX_PR_DIGITS = 18
_MAX_PR_NUMBER = 10 ** MAX_PR_DIGITS - 1


def _normalize_pr_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= _MAX_PR_NUMBER else None
    if isinstance(value, str):
        text = value.strip()
        if text and all("0" <= char <= "9" for char in text):
            text = text.lstrip("0")
            if not text or len(text) > MAX_PR_DIGITS:
                return None
            return int(text)
    return None


def _pr_from_structured_id(value):
    if not isinstance(value, str):
        return set()
    found = set()
    for match in _PR_ID_RE.finditer(value):
        number = _normalize_pr_number(match.group(1))
        if number is not None:
            found.add(number)
    return found


def current_pr_number(ctx):
    """Return the current PR number only when structured fields agree on one.

    Returns ``None`` when no structured identity exists or when structured
    sources disagree (ambiguous).  Free-text goal/acceptance/title mentions
    are intentionally not consulted.
    """
    if not isinstance(ctx, dict):
        return None
    found: set[int] = set()

    def _add(value):
        number = _normalize_pr_number(value)
        if number is not None:
            found.add(number)

    for key in _PR_KEYS:
        _add(ctx.get(key))
    merge = ctx.get("merge_candidate")
    if isinstance(merge, dict):
        for key in _PR_KEYS:
            _add(merge.get(key))
    task = ctx.get("task_snapshot")
    task = task if isinstance(task, dict) else {}
    for key in _PR_KEYS:
        _add(task.get(key))
    for value in (
        task.get("task_id"), ctx.get("task_id"), ctx.get("work_item_id"),
        task.get("work_item_id"), ctx.get("run_id"),
    ):
        found.update(_pr_from_structured_id(value))
    if len(found) != 1:
        return None
    return next(iter(found))


def pr_numbers_in_text(text) -> list[int]:
    if not isinstance(text, str):
        return []
    numbers = []
    for match in _PR_TEXT_RE.finditer(text):
        number = _normalize_pr_number(match.group(1))
        if number is not None:
            numbers.append(number)
    return numbers


# ---------------------------------------------------------------------------
# Pure downstream-outcome recognition (conservative)
# ---------------------------------------------------------------------------

_SELF_SCOPE_RE = re.compile(
    r"\b(?:this|the current)\s+(?:run|review)\b|이번\s*실행|현재\s*실행|이번\s*검수|현재\s*검수",
    re.I,
)
_DEFECT_MARKER_RE = re.compile(
    r":\d+\b|\bimplementation\b|\bcode\b|구현|게시\s*코드|병합\s*코드|게이트\s*코드",
    re.I,
)
_LOCATION_RE = re.compile(r"[\w./-]+\.(?:py|js|ts|tsx|jsx|md|json|sh)\b", re.I)

_EN_STEP = (
    r"(?:omb-runner/merge\s+status(?:\s+publication)?"
    r"|merge\s+status(?:\s+publication)?"
    r"|status\s+publication"
    r"|final\s+gate\s+(?:verdict|decision))"
)
_EN_PR = r"(?:PR|pull request)(?:\s*#?\s*[0-9]+(?!\d))?"
_EN_SELF_SCOPE_SUFFIX = r"(?:\s+in\s+(?:this|the\s+current)\s+(?:run|review))?"
_EN_EXPLICIT_CLAUSE_RE = re.compile(
    rf"(?:{_EN_STEP})\s+"
    r"(?:(?:is|was|are|were|has|have)\s+not\s+(?:yet\s+)?(?:been\s+)?"
    r"(?:published|posted|completed|verified|confirmed)(?:\s+yet)?"
    r"|(?:is|was|are|were)\s+(?:still\s+)?(?:pending|incomplete|unverified|missing))"
    rf"{_EN_SELF_SCOPE_SUFFIX}$",
    re.I,
)
_EN_PR_MERGE_CLAUSE_RE = re.compile(
    rf"(?:{_EN_PR})(?:'s|\s+merge)?\s+"
    r"(?:(?:is|was|are|were|has|have)\s+not\s+(?:yet\s+)?(?:been\s+)?merged(?:\s+yet)?"
    r"|(?:is|was)\s+unmerged"
    rf"|merge\s+(?:is|was|has|have)\s+not\s+(?:yet\s+)?(?:been\s+)?(?:verified|completed)(?:\s+yet)?)"
    rf"{_EN_SELF_SCOPE_SUFFIX}$",
    re.I,
)
_EN_EXPLICIT_AFFIRMATIVE_RE = re.compile(
    rf"(?:{_EN_STEP})\s+"
    r"(?:(?:is|was|are|were|has|have)\s+(?:been\s+)?"
    r"(?:published|posted|completed|verified|confirmed))"
    rf"{_EN_SELF_SCOPE_SUFFIX}$",
    re.I,
)
_EN_PR_MERGED_AFFIRMATIVE_RE = re.compile(
    rf"(?:{_EN_PR})(?:'s|\s+merge)?\s+"
    r"(?:(?:is|was|are|were|has|have)\s+(?:been\s+)?merged)"
    rf"{_EN_SELF_SCOPE_SUFFIX}$",
    re.I,
)
_EN_VERIFY_PREFIX_RE = re.compile(
    r"^(?:confirm|verify|check|ensure|validate|report)"
    r"\s+(?:whether\s+|that\s+)?",
    re.I,
)
_EN_NEG_VERIFY_PREFIX_RE = re.compile(
    r"^(?:could not|unable to|failed to)\s+(?:verify|confirm)"
    r"\s+(?:whether\s+|that\s+)?",
    re.I,
)
_EN_JOIN_RE = re.compile(r"\s*;\s*|\s*,\s+and\s+|\s+and\s+", re.I)

# Korean subjects are paired explicitly with predicates.  A bare ``PR`` may
# be a downstream outcome only with a merge predicate, a bare ``상태`` only
# with a publication predicate, and bare ``병합`` never stands alone: merge
# subjects must be qualified as ``PR ... 병합``.  Qualified subjects
# (``PR 병합``, ``상태 게시``, ``omb-runner/merge 상태``, final-gate verdict)
# may pair with the generic completion/confirmation predicates.
_KO_QUALIFIED = (
    r"(?:PR(?:\s*#[0-9]+(?!\d))?\s*병합"
    r"|omb-runner/merge\s*상태(?:\s*게시)?"
    r"|상태\s*게시"
    r"|최종\s*게이트\s*판정)"
)
_KO_QUALIFIED_SUBJECTS = rf"{_KO_QUALIFIED}(?:\s*(?:와|과|및|,)\s*{_KO_QUALIFIED})*"
_KO_BARE_PR = r"PR(?:\s*#[0-9]+(?!\d))?(?!\s*병합)"
_KO_RUN_PREFIX = r"(?:(?:이번|현재|해당)\s*(?:실행|검수)(?:에서|의|에서(?:는)?)?\s*)?"
_KO_PRED = (
    r"(?:(?:완료|게시|병합|확인|검증)?(?:이|가)?\s*되지\s*(?:않았습니다|않습니다|않음|않다)"
    r"|미완료|미확인|미검증)"
)
_KO_CONFIRM_FAIL = (
    r"(?:확인하지\s*(?:못합니다|못했습니다|못함)"
    r"|확인할\s*수\s*(?:없습니다|없었습니다|없음))"
)
_KO_CONFIRM = r"확인(?:해\s*주세요|하라|하세요|할\s*것)?"
# [run prefix] qualified subjects [(완료) 여부] [particle]
_KO_QUALIFIED_OBJECT = (
    rf"^(?:아직\s+)?{_KO_RUN_PREFIX}{_KO_QUALIFIED_SUBJECTS}"
    r"(?:\s*(?:완료\s*)?여부)?(?:를|을|이|가|은|는)?\s*"
)
_KO_CLAUSE_RE = re.compile(rf"{_KO_QUALIFIED_OBJECT}(?:{_KO_PRED}|{_KO_CONFIRM_FAIL})$")
_KO_INSTRUCTION_RE = re.compile(rf"{_KO_QUALIFIED_OBJECT}(?:{_KO_CONFIRM})$")
# Bare PR + merge predicate: e.g. ``PR #38이 병합되지 않았습니다``,
# ``PR #38이 병합되었는지 확인하세요``.  (``PR #38 병합 완료 여부를 확인하지
# 못합니다`` is instead qualified: ``PR #38 병합`` subject via _KO_QUALIFIED
# with _KO_CONFIRM_FAIL, since _KO_BARE_PR excludes a following 병합.)
_KO_BARE_PR_OBJECT = (
    rf"^(?:아직\s+)?{_KO_RUN_PREFIX}{_KO_BARE_PR}(?:를|을|이|가|은|는)?\s*"
)
_KO_MERGE_FAIL = (
    r"(?:병합(?:이|가)?\s*되지\s*(?:않았습니다|않습니다|않음|않다)"
    r"|병합\s*미완료|미병합"
    rf"|(?:병합(?:\s*완료)?\s*여부(?:를|을)?\s*(?:{_KO_CONFIRM_FAIL})"
    r"|병합(?:이|가)?\s*(?:완료)?되었는지(?:를|을)?\s*"
    rf"(?:{_KO_CONFIRM_FAIL})))"
)
_KO_BARE_PR_CLAUSE_RE = re.compile(rf"{_KO_BARE_PR_OBJECT}(?:{_KO_MERGE_FAIL})$")
_KO_BARE_PR_INSTRUCTION_RE = re.compile(
    rf"{_KO_BARE_PR_OBJECT}"
    rf"(?:병합(?:\s*완료)?\s*여부(?:를|을)?\s*{_KO_CONFIRM}"
    rf"|병합(?:이|가)?\s*(?:완료)?되었는지(?:를|을)?\s*{_KO_CONFIRM})$"
)
# Bare 상태 + publication predicate: e.g. ``상태가 게시되지 않았습니다``,
# ``상태 게시 완료 여부를 확인하라`` is qualified, but ``상태가 게시 완료
# 여부를 확인하라`` pairs the bare subject with 게시 here.
_KO_BARE_STATUS_OBJECT = rf"^(?:아직\s+)?{_KO_RUN_PREFIX}상태(?:를|을|이|가|은|는)?\s*"
_KO_BARE_STATUS_CLAUSE_RE = re.compile(
    rf"{_KO_BARE_STATUS_OBJECT}"
    r"(?:게시(?:가|이)?\s*되지\s*(?:않았습니다|않습니다|않음|않다)"
    r"|게시\s*미완료|미게시"
    rf"|게시(?:\s*완료)?\s*여부(?:를|을)?\s*{_KO_CONFIRM_FAIL}"
    rf"|게시(?:이|가)?\s*(?:완료)?되었는지(?:를|을)?\s*{_KO_CONFIRM_FAIL})$"
)
_KO_BARE_STATUS_INSTRUCTION_RE = re.compile(
    rf"{_KO_BARE_STATUS_OBJECT}"
    rf"(?:게시(?:\s*완료)?\s*여부(?:를|을)?\s*{_KO_CONFIRM}"
    rf"|게시(?:이|가)?\s*(?:완료)?되었는지(?:를|을)?\s*{_KO_CONFIRM})$"
)


def _is_en_pure_outcome(text: str, *, instruction: bool) -> bool:
    clauses = [part.strip() for part in _EN_JOIN_RE.split(text) if part.strip()]
    if not clauses:
        return False

    def _clause_ok(part: str) -> bool:
        if _EN_EXPLICIT_CLAUSE_RE.match(part) or _EN_PR_MERGE_CLAUSE_RE.match(part):
            return True
        # Negated verification ("could not verify whether ... was merged")
        # is a pure outcome statement even outside instruction contexts.
        neg_verify = _EN_NEG_VERIFY_PREFIX_RE.match(part)
        if neg_verify:
            rest = part[neg_verify.end():].strip()
            return bool(
                _EN_EXPLICIT_CLAUSE_RE.match(rest)
                or _EN_PR_MERGE_CLAUSE_RE.match(rest)
                or _EN_EXPLICIT_AFFIRMATIVE_RE.match(rest)
                or _EN_PR_MERGED_AFFIRMATIVE_RE.match(rest)
            )
        if instruction:
            verify = _EN_VERIFY_PREFIX_RE.match(part)
            if verify:
                rest = part[verify.end():].strip()
                return bool(
                    _EN_EXPLICIT_CLAUSE_RE.match(rest)
                    or _EN_PR_MERGE_CLAUSE_RE.match(rest)
                    or _EN_EXPLICIT_AFFIRMATIVE_RE.match(rest)
                    or _EN_PR_MERGED_AFFIRMATIVE_RE.match(rest)
                )
        return False

    return all(_clause_ok(part) for part in clauses)


def _is_ko_pure_outcome(text: str, *, instruction: bool) -> bool:
    if _KO_CLAUSE_RE.match(text) or _KO_BARE_PR_CLAUSE_RE.match(text) or _KO_BARE_STATUS_CLAUSE_RE.match(text):
        return True
    if not instruction:
        return False
    return bool(
        _KO_INSTRUCTION_RE.match(text)
        or _KO_BARE_PR_INSTRUCTION_RE.match(text)
        or _KO_BARE_STATUS_INSTRUCTION_RE.match(text)
    )


def is_pure_downstream_outcome(text, *, instruction: bool = False) -> bool:
    """Whether *text* is solely a downstream outcome statement.

    Mixed statements, code-defect descriptions and anything referencing a
    candidate file/location are not pure outcomes and are preserved.
    """
    if not isinstance(text, str) or not text or text.splitlines() != [text]:
        return False
    stripped = text.strip()
    if stripped.endswith("."):
        stripped = stripped[:-1].rstrip()
    if not stripped or _DEFECT_MARKER_RE.search(stripped) or _LOCATION_RE.search(stripped):
        return False
    lowered = stripped.lower()
    # A bare "confirm/verify whether ..." instruction is only pure in an
    # instruction context (acceptance/goal), not as an evidence finding text.
    return _is_en_pure_outcome(lowered, instruction=instruction) or _is_ko_pure_outcome(
        stripped, instruction=instruction
    )


def is_stale_delivery_outcome_text(item, *, pr_number=None, instruction: bool = False) -> bool:
    """Pure downstream outcome whose source is certain.

    ``pr_number`` is the caller's structured current-PR identification.
    Numbered text is stale only when every number in it matches
    ``pr_number``.  Unnumbered text is stale only when ``pr_number`` is known
    or the text is explicitly scoped to this run/review.  With an unknown PR,
    numbered and unscoped unnumbered outcomes are preserved.
    """
    if not is_pure_downstream_outcome(item, instruction=instruction):
        return False
    numbers = pr_numbers_in_text(item)
    expected = _normalize_pr_number(pr_number)
    # A numbered item whose digits are invalid under the shared policy
    # (overlong or zero) is uncertain, not unnumbered: preserve it.
    if len(_PR_TEXT_RE.findall(item)) != len(numbers):
        return False
    if numbers:
        return expected is not None and all(number == expected for number in numbers)
    if expected is not None:
        return True
    return bool(_SELF_SCOPE_RE.search(item))


def is_current_execution_outcome(text, ctx, *, instruction: bool = False) -> bool:
    """``is_stale_delivery_outcome_text`` bound to a run context's PR identity."""
    return is_stale_delivery_outcome_text(
        text, pr_number=current_pr_number(ctx), instruction=instruction
    )


# ---------------------------------------------------------------------------
# Candidate task projection
# ---------------------------------------------------------------------------

def verifier_scope_required(ctx) -> bool:
    """Whether merge task projection actually changes the prompt shown to verifiers."""
    if not isinstance(ctx, dict) or not ctx.get("merge_candidate"):
        return False
    task = ctx.get("task_snapshot")
    if not isinstance(task, dict):
        return False
    return bool(ctx.get("deliver_mode")) or task.get("task_id") == BRANCH_REVIEW_TASK_ID


def verifier_task(ctx):
    """Return a candidate-only copy of the task for merge code review prompts.

    Only runner-synthetic scoped tasks (deliver/branch review) are projected:
    their aggregate acceptance and certain current-execution downstream
    outcomes are separated, while every other acceptance item -- including
    real obligations and uncertain/other-PR outcomes -- is preserved verbatim,
    followed by the verifier-scope acceptance.  The original task dict (and
    its acceptance list) is never mutated.

    Raises :class:`MalformedCheckpointError` for a merge checkpoint whose
    acceptance is missing/not a list of non-empty strings, or whose optional
    verification is explicitly malformed (non-list or invalid command entries).
    """
    if not isinstance(ctx, dict):
        return ctx
    task = ctx.get("task_snapshot")
    if not ctx.get("merge_candidate"):
        return task
    errors = acceptance_errors(task)
    if errors:
        raise MalformedCheckpointError(errors)
    # Copy even when unscoped so prompt code can never alias/mutate the
    # persisted task's acceptance list.
    projected = {**task, "acceptance": list(task["acceptance"])}
    if not verifier_scope_required(ctx):
        return projected

    if ctx.get("deliver_mode"):
        pr = current_pr_number(ctx)
        if pr is not None:
            base = ctx.get("deliver_base_ref") or "base"
            aggregate = f"All --stage merge tests and verifiers pass for PR #{pr} against {base}"
        else:
            # Ambiguous structured PR identity: preserve every numbered item,
            # including a would-be aggregate, per the module contract.
            aggregate = None
    else:
        aggregate = BRANCH_REVIEW_AGGREGATE_ACCEPTANCE

    acceptance = [
        item for item in task["acceptance"]
        if item != aggregate
        and not is_current_execution_outcome(item, ctx, instruction=True)
    ]
    acceptance.append(VERIFIER_SCOPE_ACCEPTANCE)

    goal = task.get("goal")
    goal_text = goal.strip() if isinstance(goal, str) else ""
    if not goal_text or is_current_execution_outcome(goal_text, ctx, instruction=True):
        merge = ctx.get("merge_candidate") if isinstance(ctx.get("merge_candidate"), dict) else {}
        base = (
            ctx.get("deliver_base_ref") or ctx.get("review_base_ref")
            or ctx.get("review_base_sha") or merge.get("base_sha") or "base"
        )
        goal = f"Verify the candidate diff against {base} for {task.get('title') or task.get('task_id') or BRANCH_REVIEW_TASK_ID}"
    return {**projected, "goal": goal, "acceptance": acceptance}


def candidate_task(ctx):
    """Return ``(projected_task, errors)`` without raising."""
    try:
        return verifier_task(ctx), []
    except MalformedCheckpointError as exc:
        return None, list(exc.errors)
