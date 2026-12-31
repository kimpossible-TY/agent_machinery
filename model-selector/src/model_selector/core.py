"""Pure routing policy. Model grades are operator policy, not benchmark claims."""
from collections.abc import Mapping
import math
import re

from . import floors, routing
from .catalog_schema import reviewer_order, supports_step, InvalidInput, is_valid_family, is_valid_identifier, strings, validate_catalog, VERIFIER_STRATEGIES
from .diagnostics import diagnostic, spec_signal
from .selection_policy import candidate as public_profile, eligible_profile, pinned_pool, preference_key, sort_candidates as _sort_candidates

POLICY_VERSION = "4"
SPEC_SUFFICIENT_MIN_NOUL = 0.80
SPEC_INSUFFICIENT_MAX_NOUL = 0.20
BINARY_MIN_CONFIDENCE = 0.70
SCORE_MIN_CONFIDENCE = 0.50
SCORE_ADJACENT_MIN_CONFIDENCE = 0.40
SCORE_SINGLE_MIN_MASS = 0.70
SCORE_ADJACENT_MIN_MASS = 0.80
SCORE_INTERIOR_MIN_PEAK = 0.50
SCORE_INTERIOR_NEIGHBORHOOD_MIN_MASS = 0.90
SCORE_INTERIOR_MAX_OPPOSITE_MASS = 0.05
SCORE_SUM_TOLERANCE = 0.02
HIGH_TAIL_THRESHOLD = 0.20
VISUAL_OFF_MAX = 0.30
VISUAL_ON_MIN = 0.80


CLARIFICATION_QUESTIONS = {
    "missing_tie_rule": "Which record should win when the specified keys tie?",
    "missing_retention_rule": "How long should the records be retained?",
    "missing_handoff_contents": "What must the prerequisite handoff contain before implementation can start?",
}


class MissingScoreDistribution(InvalidInput):
    pass


def validate(task, catalog):
    if not isinstance(task, dict) or not isinstance(catalog, dict):
        raise InvalidInput("task and catalog must be JSON objects")
    for key in ("task_id", "goal"):
        if not is_valid_identifier(task.get(key)):
            raise InvalidInput(f"{key} is required")
    strings(task.get("acceptance", []), "acceptance")
    strings(task.get("required_tools", []), "required_tools")
    strings(task.get("verification", []), "verification")
    strings(task.get("blocked_quota_groups", []), "blocked_quota_groups")
    if task.get("preference", "balanced") not in ("balanced", "quality", "economy"):
        raise InvalidInput("unknown preference")
    validate_catalog(catalog)
    explicit = task.get("requested_profile")
    if explicit is not None and not is_valid_identifier(explicit):
        raise InvalidInput("requested_profile must be a nonempty profile id")
    intent = task.get("routing_intent")
    if intent is not None and not is_valid_identifier(intent):
        raise InvalidInput("routing_intent must be a nonempty string")


# Structured intents cover planned work. Commands also cover older Selector inputs.
CLOUD_INTENTS = {"rust_build", "ci_execution", "remote_repository"}
RUST_BUILD = re.compile(
    r"\bcargo\s+(?:\+[^\s]+\s+)?(?:build|test|check|bench|run|clippy|rustc|nextest)\b"
    r"|\brustc\s+[^\s]+\.rs\b|(?:Rust|러스트)\s*(?:빌드|컴파일)"
    r"|\b(?:build|compile)\s+(?:the\s+|a\s+)?rust\b|\brust\s+(?:build|compilation)\b", re.I)


def requires_cloud(task):
    if not isinstance(task, dict):
        raise InvalidInput("task must be a JSON object")
    intent = task.get("routing_intent")
    if intent is not None and not is_valid_identifier(intent):
        raise InvalidInput("routing_intent must be a nonempty string")
    return intent in CLOUD_INTENTS or any(
        RUST_BUILD.search(line) for line in [task["goal"], *task.get("acceptance", []), *task.get("verification", [])]
    )


def eligible(task, catalog):
    cloud = requires_cloud(task)
    # ``require_verified_math_profiles`` is enforced here (single owner):
    # for math-intent tasks a profile is eligible only when the resolved
    # snapshot stamped it with verified readiness evidence.  Static
    # ``available`` in the raw catalog is not verification, and a
    # missing/non-bool flag fails closed via validate_catalog callers /
    # task_intent's bool rule rather than silently disabling the gate.
    if type(catalog.get("require_verified_math_profiles", False)) is not bool:
        raise InvalidInput("require_verified_math_profiles must be a boolean")
    require_verified_math = (
        catalog.get("require_verified_math_profiles", False)
        and task_intent(task, catalog) == "math"
    )
    return [p for p in catalog["profiles"]
            if (not cloud or p["environment"] == "cloud")
            and (not require_verified_math or p.get("verified_availability") is True)
            and eligible_profile(p, environment=task.get("environment"), tools=task.get("required_tools", []),
                                 blocked=task.get("blocked_quota_groups", []))]


def probability(value):
    if type(value) not in (int, float) or not (0 <= value <= 1) or not math.isfinite(value):
        raise InvalidInput("invalid decision probability")
    return value


def classify(response):
    try:
        a = response["answers"]
        clear, complexity, impact, visual = (a[k] for k in
                                            ("spec_sufficient", "complexity", "impact", "needs_visual"))
        for x in (clear, visual, *(a[k] for k in CLARIFICATION_QUESTIONS if k in a)):
            if x["type"] != "noul":
                raise InvalidInput("expected noul answer")
            probability(x["noul"])
            probability(x["confidence"])
        for x in (clear, complexity, impact, visual):
            probability(x["confidence"])
        for x in (complexity, impact):
            if x["type"] != "score" or type(x["score"]) not in (float, int) or not (0 <= x["score"] <= 3) or not math.isfinite(x["score"]):
                raise InvalidInput("invalid score")
            if "probabilities" in x:
                probabilities = x["probabilities"]
                if not isinstance(probabilities, dict) or set(probabilities) != {"0", "1", "2", "3"}:
                    raise InvalidInput("score levels must be 0..3")
                if abs(sum(probability(v) for v in probabilities.values()) - 1) > SCORE_SUM_TOLERANCE:
                    raise InvalidInput("score probabilities must sum to one")
        if any("probabilities" not in x for x in (complexity, impact)):
            raise MissingScoreDistribution("missing score probabilities")
        return clear, complexity, impact, visual
    except (KeyError, TypeError) as e:
        raise InvalidInput("incomplete decision response") from e


def score_metrics(answer):
    p = tuple(answer["probabilities"][str(i)] for i in range(4))
    expected = sum(i * p[i] for i in range(4))
    max_p = max(p)
    max_adj_pair_mass = max(p[0] + p[1], p[1] + p[2], p[2] + p[3])
    std = math.sqrt(sum(p[i] * (i - expected) ** 2 for i in range(4)))
    single_concentrated = max_p >= SCORE_SINGLE_MIN_MASS
    adjacent_concentrated = max_adj_pair_mass >= SCORE_ADJACENT_MIN_MASS
    interior_unimodal_concentrated = (
        (
            p[1] >= SCORE_INTERIOR_MIN_PEAK
            and (p[0] + p[1] + p[2]) >= SCORE_INTERIOR_NEIGHBORHOOD_MIN_MASS
            and p[3] <= SCORE_INTERIOR_MAX_OPPOSITE_MASS
        )
        or (
            p[2] >= SCORE_INTERIOR_MIN_PEAK
            and (p[1] + p[2] + p[3]) >= SCORE_INTERIOR_NEIGHBORHOOD_MIN_MASS
            and p[0] <= SCORE_INTERIOR_MAX_OPPOSITE_MASS
        )
    )
    concentrated = (
        single_concentrated
        or adjacent_concentrated
        or interior_unimodal_concentrated
    )
    effective_score = max(answer["score"], expected)
    return {
        "p": p,
        "expected": expected,
        "max_p": max_p,
        "max_adj_pair_mass": max_adj_pair_mass,
        "std": std,
        "single_concentrated": single_concentrated,
        "adjacent_concentrated": adjacent_concentrated,
        "interior_unimodal_concentrated": interior_unimodal_concentrated,
        "concentrated": concentrated,
        "effective_score": effective_score,
    }


def axis_tier(answer, metrics):
    return max(1, math.ceil(metrics["effective_score"]),
               3 if answer["probabilities"]["3"] >= HIGH_TAIL_THRESHOLD else 1)


def score_min_confidence(metrics):
    if metrics["adjacent_concentrated"]:
        return SCORE_ADJACENT_MIN_CONFIDENCE
    return SCORE_MIN_CONFIDENCE


# Only infer an ordering when the operator enabled it and the planner supplied
# no intent. Never infer permissions, tools, placement or a lower risk tier.
_INTENT_HINTS = (
    ("math", r"\b(?:pdes?|theorems?|math(?:ematics|ematical)?|numerical (?:analysis|methods?)|"
             r"proof of correctness|prove convergence)\b|수학|수치 ?해석|미분방정식|"
             r"(?:정리|수렴성|정확성)(?:의|을|를)?\s*증명|수식 검증"),
    ("analysis", r"\b(?:research|analy[sz]e (?:the )?(?:repository|codebase)|literature review)\b"
                 r"|기술 조사|(?:저장소|코드베이스)\s*(?:구조\s*)?분석"),
    ("debugging", r"\b(?:debug(?:ging)?|diagnose|root cause)\b|디버깅|원인 추적"),
    ("refactoring", r"\brefactor(?:ing)?\b|리팩터링|리팩토링"),
    ("documentation", r"\b(?:readme|documentation|docs only)\b|문서 작성|문서 수정"),
    ("routine", r"\b(?:typo|reformat|yaml)\b|오탈자|오타 수정|단순 수정"),
)


def task_intent(task, catalog):
    if not isinstance(task, dict):
        raise InvalidInput("task must be a JSON object")
    if not isinstance(catalog, dict):
        raise InvalidInput("catalog must be a JSON object")
    intent = task.get("routing_intent")
    # A malformed intent (including falsy ""/0/False) must fail closed
    # here too, not fall through to inference or leak as a bogus label:
    # direct sort/eligible callers may not have run validate() first.
    if intent is not None and not is_valid_identifier(intent):
        raise InvalidInput("routing_intent must be a nonempty string")
    # Direct callers may bypass validate_catalog(); mirror its single-owner
    # bool rule before the early return so a truthy non-bool ('false', 1)
    # cannot silently enable inference.
    if type(catalog.get("infer_intent", False)) is not bool:
        raise InvalidInput("infer_intent must be a boolean")
    if intent is not None or not catalog.get("infer_intent"):
        return intent
    goal = task.get("goal", "")
    if not isinstance(goal, str):
        raise InvalidInput("goal is required")
    for name, pattern in _INTENT_HINTS:
        if re.search(pattern, goal, re.I):
            return name
    return "implementation"


def sort_candidates(candidates, task, catalog):
    """Order post-filter eligible profiles by fallback flag, optional intent, and preference."""
    _sort_candidates(candidates, dict(task, routing_intent=task_intent(task, catalog)), catalog)


def verifier_candidates(catalog, role, required_tools, allowed_tiers, *, blocked_groups=(), disabled_profiles=(),
                        strategy="standard", routing_intent=None, worker_profile=None, required_jobs=False, worker_model=None, worker_family=None):
    """Rank each verification step within the same authorized role, tools and tiers."""
    validate_catalog(catalog)
    if not isinstance(strategy, str) or strategy not in VERIFIER_STRATEGIES:
        raise InvalidInput("unsupported verifier strategy")
    strings(required_tools, "required_tools")
    if isinstance(allowed_tiers, (str, bytes, bytearray, Mapping)):
        raise InvalidInput("allowed_tiers must contain capability tiers")
    try:
        tiers = list(allowed_tiers)
    except TypeError:
        raise InvalidInput("allowed_tiers must contain capability tiers") from None
    if not tiers or any(type(t) is not int or t < 0 for t in tiers):
        raise InvalidInput("allowed_tiers must contain capability tiers")

    def _optional_label(value, name):
        if value is None:
            return None
        if not is_valid_identifier(value):
            raise InvalidInput(f"{name} must be a nonempty string")
        return value

    role = _optional_label(role, "role") if role is not None else None
    if role is None:
        raise InvalidInput("role is required")
    routing_intent = _optional_label(routing_intent, "routing_intent")
    worker_profile = _optional_label(worker_profile, "worker_profile")
    worker_model = _optional_label(worker_model, "worker_model")
    # Family is the shared trimmed rule from catalog_schema: a padded
    # worker_family would never equal a (trimmed) catalog family, leaving
    # same_family empty and bypassing reviewer independence, and would
    # suppress the profile/alias fallbacks below. Fail closed instead.
    if worker_family is not None and not is_valid_family(worker_family):
        raise InvalidInput("worker_family must be a nonempty string")
    # Strings are rejected by strings(): a bare string would otherwise
    # iterate characters and silently fail open.
    blocked_groups = strings(list(blocked_groups) if isinstance(blocked_groups, tuple) else blocked_groups,
                             "blocked_groups")
    disabled_profiles = strings(list(disabled_profiles) if isinstance(disabled_profiles, tuple) else disabled_profiles,
                                "disabled_profiles")
    if type(required_jobs) is not bool:
        raise InvalidInput("required_jobs must be a boolean")
    task = {"goal": "verification", "required_tools": required_tools, "environment": "local",
            "routing_intent": role, "preference": "economy", "blocked_quota_groups": blocked_groups}
    pool = (catalog.get("routing_preferences") or {}).get(role, [])
    authorized = [p for p in eligible(task, catalog)
                  if p["id"] in pool and p["id"] not in disabled_profiles and p["capability_tier"] in tiers]
    routes = (catalog.get("verifier_routes") or {}).get(role, {})
    if not worker_model:
        worker = next((p for p in catalog["profiles"] if p["id"] == worker_profile), None)
        if worker:
            worker_model = worker["model"]
            worker_family = worker_family or worker.get("family")
    same_family = set()
    if worker_model or worker_family:
        def model_name(model):
            return model.split("/")[-1].removeprefix("antigravity-")
        aliases = {p.get("family") for p in catalog["profiles"]
                   if worker_model and model_name(p["model"]) == model_name(worker_model) and isinstance(p.get("family"), str)}
        # The executed model is the authoritative family evidence: a stale
        # caller family (for example from a reused profile id) must never
        # suppress inference from the actual model's catalog aliases.
        if worker_model and len(aliases) == 1:
            worker_family = next(iter(aliases))
        same_family = {p["id"] for p in authorized if not p.get("family")
                       or p.get("family") == worker_family
                       or (worker_model and model_name(p["model"]) == model_name(worker_model))}

    def ordered(step):
        choices = routes.get(step, {})
        order = choices.get(routing_intent, choices.get("default", role))
        ranked = authorized.copy()
        sort_candidates(ranked, dict(task, routing_intent=order), catalog)
        # Do not downgrade a specialist verdict or advance a paid fallback
        # solely for family diversity. Finders and lenses keep their specialties.
        if same_family and ("." not in step or step.endswith(".synth")):
            return reviewer_order(ranked, same_family)
        return ranked

    steps = [step for step in routes if step.startswith(strategy + ".")]
    if strategy == "egm-docs" and required_jobs and "egm-docs.codebase-details" not in steps:
        steps.append("egm-docs.codebase-details")
    substeps = {}
    for step in steps:
        name = step.split(".", 1)[1]
        substeps[name] = [p["id"] for p in ordered(step) if supports_step(p, name, required_jobs)]
    candidates = ordered(strategy)
    fields = ("id", "model", "executor", "quota_group", "capability_tier", "effort", "environment")
    return {"candidates": [{**{k: p[k] for k in fields},
                            **({"fallback_only": True} if p.get("fallback_only") else {})} for p in candidates],
            **({"same_worker_family": [p["id"] for p in candidates if p["id"] in same_family]}
               if same_family else {}),
            **({"substeps": substeps} if substeps else {}),
            **({"routing_intent": routing_intent} if routing_intent else {}),
            "catalog_version": catalog.get("version"),
            "reason_codes": ["eligible_role_tools_tier" if candidates else "no_eligible_verifier"],
            "execution_authorized": False}


def route(task, catalog, response=None):
    validate(task, catalog)
    result = {"task_id": task["task_id"], "policy_version": POLICY_VERSION, "catalog_version": catalog.get("version", "unspecified")}
    def stop(status, reason):
        return {**result, "status": status, "reason_codes": [reason]}

    def review(reason, *axes, action=None):
        return {**stop("needs_review", reason),
                "diagnostic": diagnostic(axes, action=action, signal=result.get("spec_gap"),
                                         threshold=SPEC_SUFFICIENT_MIN_NOUL)}

    candidates = eligible(task, catalog)
    explicit = task.get("requested_profile")
    if explicit:
        candidates = pinned_pool(candidates, explicit)
        if not candidates:
            return stop("unavailable", "requested_profile_not_eligible")
        chosen, *fallbacks = candidates
        sort_candidates(fallbacks, task, catalog)
        candidates = [chosen, *fallbacks]
        assessment = {"spec_status": "not_evaluated"}
        if task_intent(task, catalog) == "math":
            assessment["minimum_tier"] = chosen["capability_tier"]
        reason = "user_selected_profile"
    else:
        if not task.get("acceptance"):
            return {**stop("needs_clarification", "missing_acceptance_criteria"),
                    "diagnostic": diagnostic(["acceptance"], action="define_observable_result"),
                    "clarification_question": "What observable result should satisfy this task?"}
        if not candidates:
            return stop("unavailable", "no_available_eligible_profile")
        if response is None:
            return stop("needs_decision", "decision_required")
        try:
            clear, complexity, impact, visual = classify(response)
        except MissingScoreDistribution:
            missing = [key for key in ("complexity", "impact") if "probabilities" not in response["answers"][key]]
            return review("score_distribution_missing", *missing, action="inspect_score_distribution")
        signal = spec_signal(response["answers"])
        if signal:
            result["spec_gap"] = signal
        if clear["confidence"] < BINARY_MIN_CONFIDENCE:
            return review("low_confidence_binary", "spec_sufficient")
        for key, question in CLARIFICATION_QUESTIONS.items():
            answer = response["answers"].get(key)
            if (answer and answer["noul"] >= SPEC_SUFFICIENT_MIN_NOUL
                    and answer["confidence"] >= BINARY_MIN_CONFIDENCE):
                if clear["noul"] <= SPEC_INSUFFICIENT_MAX_NOUL:
                    detail = diagnostic([key], action="clarify_product_behavior")
                    # The broad handoff probe also fires on unrelated product
                    # gaps. Prefer a confident, specific question on this hold.
                    if key == "missing_handoff_contents":
                        gap = diagnostic([key, "spec_gap"], signal=signal, threshold=SPEC_SUFFICIENT_MIN_NOUL)
                        if "suggested_question" in gap:
                            detail = gap
                            question = gap["suggested_question"]
                    return {**stop("needs_clarification", "spec_not_sufficiently_clear"),
                            "diagnostic": detail,
                            "clarification_question": question}
                return review("spec_sufficiency_uncertain", "spec_sufficient", key,
                              action="reconcile_conflicting_answers")
        if clear["noul"] < SPEC_SUFFICIENT_MIN_NOUL:
            return review("spec_sufficiency_uncertain", "spec_sufficient")
        complexity_metrics = score_metrics(complexity)
        impact_metrics = score_metrics(impact)
        scores = (("complexity", complexity, complexity_metrics), ("impact", impact, impact_metrics))
        def score_review(reason, axes):
            held = review(reason, *axes, action="review_tier")
            # An information experiment must never resolve a GUI ambiguity,
            # add a candidate or replace the original review instruction.
            if (visual["confidence"] < BINARY_MIN_CONFIDENCE
                    or VISUAL_OFF_MAX < visual["noul"] < VISUAL_ON_MIN):
                return held
            context = floors.assess(task)
            minimum = max(1, context["complexity"], context["impact"])
            tiers = sorted({p["capability_tier"] for p in candidates
                            if minimum <= p["capability_tier"] <= 3
                            and (visual["noul"] < VISUAL_ON_MIN or "gui" in p["tools"])})
            if tiers:
                info = routing.soft_hold(scores, context, clear["noul"], tiers)
                if info is not None:
                    held["decision_engine"] = info
            return held

        diffuse = [name for name, _, metrics in scores if not metrics["concentrated"]]
        if diffuse:
            return score_review("score_distribution_uncertain", diffuse)
        weak = [name for name, answer, metrics in scores if answer["confidence"] < score_min_confidence(metrics)]
        if weak:
            return score_review("uncertain_decision", weak)
        # Apply the original visual gate before stricter floors can remove
        # the last non-GUI candidate. A hold must never become an assignment.
        rubric = tuple(axis_tier(answer, metrics) for _, answer, metrics in scores)
        candidates = [p for p in candidates if p["capability_tier"] >= max(rubric)]
        visual_uncertain = (visual["confidence"] < BINARY_MIN_CONFIDENCE
                            or VISUAL_OFF_MAX < visual["noul"] < VISUAL_ON_MIN)
        visual_matters = any("gui" not in p["tools"] for p in candidates)
        if visual_matters:
            if visual["confidence"] < BINARY_MIN_CONFIDENCE:
                return review("low_confidence_binary", "needs_visual", action="confirm_gui_requirement")
            if VISUAL_OFF_MAX < visual["noul"] < VISUAL_ON_MIN:
                return review("visual_uncertain", "needs_visual", action="confirm_gui_requirement")
            if visual["noul"] >= VISUAL_ON_MIN:
                candidates = [p for p in candidates if "gui" in p["tools"]]
        if not candidates:
            return stop("unavailable", "no_profile_meets_decision_requirements")
        context = floors.assess(task)
        (complexity_tier, impact_tier), engine = routing.tiers(
            scores, rubric=rubric, context=context, sufficient=clear["noul"], tail=HIGH_TAIL_THRESHOLD,
            tolerance=SCORE_SUM_TOLERANCE)
        tier = max(complexity_tier, impact_tier)
        if context["rules"] or context["compound"]:
            result["floor_policy"] = dict(version=floors.VERSION, impact=context["impact"],
                                          complexity=context["complexity"],
                                          reasons=list(context["rules"] + context["compound"]))
        candidates = [p for p in candidates if p["capability_tier"] >= tier]
        if not candidates:
            return stop("unavailable", "no_profile_meets_risk_floor")
        if engine is not None:
            result["decision_engine"] = engine
        assessment = {
            "spec_status": "sufficient", "minimum_tier": tier,
            "requires_gui": ("gui" in task.get("required_tools", []) or visual["noul"] >= VISUAL_ON_MIN
                             or (not visual_matters and visual_uncertain)),
            "complexity_tier": complexity_tier,
            "impact_tier": impact_tier,
        }
        assessment["independent_verification_recommended"] = assessment["impact_tier"] >= 3
        sort_candidates(candidates, task, catalog)
        reason = "eligible_profile_meets_rubric"
    # A worker pin bypasses grading but independent verifiers still need the domain.
    if catalog.get("infer_intent"):
        assessment["routing_intent"] = task_intent(task, catalog)

    return {**result, "assessment": assessment, "status": "assigned", "selection": public_profile(candidates[0]),
            "fallbacks": [public_profile(p) for p in candidates[1:]], "reason_codes": [reason],
            "execution_authorized": False}
