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

    if "verification_repo_profile" in ctx and not isinstance(ctx["verification_repo_profile"], dict):
        add("verification_repo_profile:not_a_mapping")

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

_EN_ARTICLE = r"(?:(?:the|this run's) )?"
_EN_PR = r"(?:PR|pull request)(?:\s*#?\s*[0-9]+(?!\d))?"
_EN_EXPLICIT_STEP = (
    rf"{_EN_ARTICLE}"
    r"(?:`?omb-runner/merge`? status(?: publication)?"
    r"|merge status(?: publication)?"
    r"|status publication"
    rf"|{_EN_PR}(?:'s merge| merge)"
    r"|final gate (?:verdict|decision))"
)
_EN_PR_ONLY_STEP = rf"{_EN_ARTICLE}{_EN_PR}"
_EN_GENERAL_PRED = (
    r"(?:(?:(?:is|was|are|were) (?:still )?)?(?:pending|incomplete|unverified|missing)"
    r"|(?:is|was|are|were|has|have) not (?:(?:yet )?(?:been )?(?:published|posted|merged|completed|verified|confirmed)"
    r"|(?:been )?(?:published|posted|merged|completed|verified|confirmed) yet))"
)
_EN_MERGE_PRED = (
    r"(?:(?:(?:is|was|are|were) (?:still )?)?unmerged"
    r"|(?:is|was|are|were|has|have) not (?:(?:yet )?(?:been )?merged|(?:been )?merged yet))"
)
_EN_RUN_SUFFIX = r"(?: (?:for|in) (?:this|the current) (?:run|review))?"
_EN_JOIN_RE = re.compile(r"\s*;\s*|\s*,\s+and\s+|\s+and\s+|\s*,\s+", re.I)
_EN_EXPLICIT_STEP_RE = re.compile(_EN_EXPLICIT_STEP, re.I)
_EN_CLAUSE_RE = re.compile(
    rf"(?:{_EN_EXPLICIT_STEP} {_EN_GENERAL_PRED}|{_EN_PR_ONLY_STEP} {_EN_MERGE_PRED}){_EN_RUN_SUFFIX}",
    re.I,
)
_EN_SHARED_PRED_RE = re.compile(rf"^(.*?) ({_EN_GENERAL_PRED}){_EN_RUN_SUFFIX}$", re.I)
_EN_SHARED_MERGE_PRED_RE = re.compile(rf"^(.*?) ({_EN_MERGE_PRED}){_EN_RUN_SUFFIX}$", re.I)
_EN_ANY_STEP_RE = re.compile(rf"(?:{_EN_EXPLICIT_STEP}|{_EN_PR_ONLY_STEP})", re.I)
_EN_VERIFY_PREFIX_RE = re.compile(
    r"^(?:could not|unable to|failed to) (?:verify|confirm)(?: (whether|that))? ",
    re.I,
)
_EN_INSTRUCTION_RE = re.compile(r"^(?:confirm|verify|check|ensure|validate|report)(?: (whether|that))? ", re.I)
_EN_DELIVER_RE = re.compile(
    rf"(?:(?:deliver|ship|merge) {_EN_PR_ONLY_STEP}(?: (?:cleanly )?into [\w./-]+)?)",
    re.I,
)
_EN_COMPLETED_CLAUSE_RE = re.compile(
    rf"(?:{_EN_PR_ONLY_STEP} (?:is|was|are|were|(?:has|have) been) merged"
    rf"|{_EN_EXPLICIT_STEP} (?:is|was|are|were|(?:has|have) been) (?:published|posted|merged|completed|verified|confirmed)"
    rf"|(?:this|the current) (?:run|review) (?:has )?"
    rf"(?:(?:published|posted|completed) {_EN_EXPLICIT_STEP}|merged {_EN_PR_ONLY_STEP}))"
    rf"{_EN_RUN_SUFFIX}",
    re.I,
)


def _is_en_pure_outcome(text: str, *, instruction: bool) -> bool:
    if not text.isascii():
        return False
    if instruction and _EN_DELIVER_RE.fullmatch(text):
        return True
    m_prefix = _EN_VERIFY_PREFIX_RE.match(text) or (instruction and _EN_INSTRUCTION_RE.match(text))
    if m_prefix:
        rest = text[m_prefix.end():]
        tail_m = re.search(rf"{_EN_RUN_SUFFIX}$", rest, re.I)
        if tail_m and tail_m.start() < len(rest):
            rest = rest[:tail_m.start()]
        parts = _EN_JOIN_RE.split(rest)
        return all(
            _EN_EXPLICIT_STEP_RE.fullmatch(part)
            or (
                _EN_COMPLETED_CLAUSE_RE.fullmatch(part) or _EN_CLAUSE_RE.fullmatch(part)
            )
            for part in parts
        )

    parts = _EN_JOIN_RE.split(text)
    if all(
        _EN_CLAUSE_RE.fullmatch(part) or (instruction and _EN_COMPLETED_CLAUSE_RE.fullmatch(part))
        for part in parts
    ):
        return True

    # Shared predicate form: "the X and the Y were not verified/merged".
    for pred_re, step_re in (
        (_EN_SHARED_PRED_RE, _EN_EXPLICIT_STEP_RE),
        (_EN_SHARED_MERGE_PRED_RE, _EN_ANY_STEP_RE),
    ):
        sm = pred_re.match(text)
        if sm:
            subj_parts = _EN_JOIN_RE.split(sm.group(1))
            if subj_parts and all(step_re.fullmatch(part) for part in subj_parts):
                return True
    return False


# Korean subjects are paired explicitly with predicates.  A bare ``PR`` may
# be a downstream outcome only with a merge predicate, a bare ``상태`` only
# with a publication predicate, and bare ``병합`` never stands alone: merge
# subjects must be qualified as ``PR ... 병합``.  Qualified subjects
# (``PR 병합``, ``상태 게시``, ``omb-runner/merge 상태``, final-gate verdict)
# may pair with the generic completion/confirmation predicates.
_KO_RUN_PREFIX_RE = re.compile(r"(?:아직\s+)?(?:(?:이|이번|현재|해당)\s*(?:실행|검수)(?:의|에서(?:는)?)?\s*)?")
_KO_EXPLICIT_STEP_STR = (
    r"(?:`?omb-runner/merge`?\s*상태(?:\s*게시)?"
    r"|상태\s*게시"
    r"|PR(?:\s*#[0-9]+(?!\d))?\s*병합"
    r"|최종\s*게이트\s*판정)"
)
_KO_BARE_STATUS_STR = r"상태"
_KO_BARE_PR_STR = r"PR(?:\s*#[0-9]+(?!\d))?"
_KO_STEP_UNIT_RE = re.compile(rf"(?:{_KO_EXPLICIT_STEP_STR}|{_KO_BARE_PR_STR}|{_KO_BARE_STATUS_STR})")
_KO_SUBJ_JOIN_RE = re.compile(r"(?:와\s+|과\s+|,\s*|\s+및\s+)")
_KO_PARTICLE_RE = re.compile(r"[이가은는을를]?\s*")

_KO_TERM_END = r"(?:았(?:습니다|음|다)|습니다|음|다|는다)"
_KO_CONN_END = r"(?:았(?:고,?|으며|어서|으므로|으니까|어|아)|고,?|으며|어서|으므로|으니까|어|아서|아)"
_KO_COULD_NOT_TERM = r"못(?:함|합니다|한다|했(?:습니다|음|다)?)"
_KO_COULD_NOT_CONN = r"못(?:해(?:서)?|하(?:고|며|여|여서)|했(?:고|으며|어서|어))"
_KO_CANNOT_TERM = r"없(?:습니다|음|다|었(?:습니다|음|다))"
_KO_CANNOT_CONN = r"없(?:고|으며|어서|어|었(?:고|으며|어서|어))"


def _ko_pred_re(verb: str, *, terminal: bool) -> re.Pattern[str]:
    prefix = r"(?:(?:완료(?:\s*여부)?|여부)(?:[를을이가은는])?\s*)?"
    if terminal:
        return re.compile(
            rf"(?:{prefix}(?:미완료|미확인|미검증)"
            rf"|{prefix}(?:확인|검증)(?:하지\s*{_KO_COULD_NOT_TERM}|할\s*수\s*{_KO_CANNOT_TERM})"
            rf"|(?:아직\s+|실제로\s+)?{prefix}(?:{verb})?[이가]?\s*되지\s*(?:않{_KO_TERM_END}|{_KO_COULD_NOT_TERM}))"
        )
    return re.compile(
        rf"(?:{prefix}(?:미완료|미확인|미검증)(?:이며|이고|,|\s*;)"
        rf"|{prefix}(?:확인|검증)(?:하지\s*{_KO_COULD_NOT_CONN}|할\s*수\s*{_KO_CANNOT_CONN})"
        rf"|(?:아직\s+|실제로\s+)?{prefix}(?:{verb})?[이가]?\s*되지\s*(?:않{_KO_CONN_END}|{_KO_COULD_NOT_CONN}))"
    )


_KO_CONFIRM_FAIL = (
    r"(?:확인하지\s*(?:못합니다|못했습니다|못함)"
    r"|확인할\s*수\s*(?:없습니다|없었습니다|없음))"
)


def _ko_action_check(verb: str) -> str:
    return (
        rf"(?:{verb}(?:\s*완료)?\s*여부[를을]?\s*"
        rf"|{verb}[이가]?\s*(?:완료)?(?:됐는지|되었는지)[를을]?\s*)"
    )


def _ko_restricted_pred_re(verb: str, *, terminal: bool) -> re.Pattern[str]:
    if terminal:
        return re.compile(
            rf"(?:미{verb}|{verb}\s*미완료|{_ko_action_check(verb)}{_KO_CONFIRM_FAIL})"
            rf"|(?:아직\s+|실제로\s+)?(?:{verb})[이가]?\s*되지\s*(?:않{_KO_TERM_END}|{_KO_COULD_NOT_TERM})")
    return re.compile(rf"(?:아직\s+|실제로\s+)?(?:{verb})[이가]?\s*되지\s*(?:않{_KO_CONN_END}|{_KO_COULD_NOT_CONN})")


_KO_EXPLICIT_TERM_RE = _ko_pred_re(r"게시|병합|완료|확인|검증", terminal=True)
_KO_EXPLICIT_CONN_RE = _ko_pred_re(r"게시|병합|완료|확인|검증", terminal=False)
_KO_MERGE_TERM_RE = _ko_restricted_pred_re(r"병합", terminal=True)
_KO_MERGE_CONN_RE = _ko_restricted_pred_re(r"병합", terminal=False)
_KO_PUBLISH_TERM_RE = _ko_restricted_pred_re(r"게시", terminal=True)
_KO_PUBLISH_CONN_RE = _ko_restricted_pred_re(r"게시", terminal=False)
_KO_INTER_CLAUSE_WS_RE = re.compile(r"\s+")
_KO_CONFIRM_INSTRUCTION = r"(?:확인|검증)(?:해\s*주세요|하라|한다|하세요|할\s*것)?"
_KO_INSTRUCTION_RE = {
    kind: re.compile(rf"{predicate}{_KO_CONFIRM_INSTRUCTION}")
    for kind, predicate in (
        ("explicit", r"(?:(?:완료(?:\s*여부)?|여부)[를을이가은는]?\s*)?"),
        ("merge", _ko_action_check("병합")),
        ("publish", _ko_action_check("게시")),
    )
}


def _match_ko_subjects(text: str, pos: int) -> tuple[int, str] | None:
    """Parse one or more Korean delivery steps and return (end_pos, requirement_kind)."""
    needs: set[str] = set()
    cur = pos
    count = 0
    while cur < len(text):
        m = _KO_STEP_UNIT_RE.match(text, cur)
        if not m:
            return None
        token = m.group(0)
        if token == "상태":
            needs.add("publish")
        elif re.fullmatch(_KO_BARE_PR_STR, token):
            needs.add("merge")
        else:
            needs.add("explicit")
        cur = m.end()
        count += 1
        jm = _KO_SUBJ_JOIN_RE.match(text, cur)
        if jm and _KO_STEP_UNIT_RE.match(text, jm.end()):
            cur = jm.end()
            continue
        break
    if count == 0:
        return None
    pm = _KO_PARTICLE_RE.match(text, cur)
    if not pm:
        return None
    cur = pm.end()
    # A mixed subject list with a bare step requires the predicate to name that
    # bare step's downstream action; multiple different bare kinds cannot share one.
    bare = needs - {"explicit"}
    if len(bare) > 1:
        return None
    return cur, (next(iter(bare)) if bare else "explicit")


def _is_ko_pure_outcome(text: str, *, instruction: bool) -> bool:
    pos = 0
    n = len(text)
    while pos < n:
        prev = pos
        rm = _KO_RUN_PREFIX_RE.match(text, pos)
        if rm:
            pos = rm.end()
        subj = _match_ko_subjects(text, pos)
        if subj is None:
            return False
        pos, kind = subj
        if kind == "merge":
            term_re, conn_re = _KO_MERGE_TERM_RE, _KO_MERGE_CONN_RE
        elif kind == "publish":
            term_re, conn_re = _KO_PUBLISH_TERM_RE, _KO_PUBLISH_CONN_RE
        else:
            term_re, conn_re = _KO_EXPLICIT_TERM_RE, _KO_EXPLICIT_CONN_RE

        cm = conn_re.match(text, pos)
        if cm:
            next_pos = cm.end()
            ws = _KO_INTER_CLAUSE_WS_RE.match(text, next_pos)
            if not ws or ws.end() >= n:
                return False
            pos = ws.end()
            if pos <= prev:
                return False
            continue

        if term_re.fullmatch(text, pos):
            return True
        return instruction and _KO_INSTRUCTION_RE[kind].fullmatch(text, pos) is not None
    return False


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
    stripped = " ".join(stripped.split())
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
