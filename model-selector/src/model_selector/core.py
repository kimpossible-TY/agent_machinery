"""Pure routing policy. Model grades are operator policy, not benchmark claims."""
import math
import re

from . import floors, routing
from .diagnostics import diagnostic, spec_signal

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


class InvalidInput(ValueError):
    pass


class MissingScoreDistribution(InvalidInput):
    pass


def strings(value, name):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise InvalidInput(f"{name} must be a list of nonempty strings")
    return value


VERIFIER_STEPS = {
    "code-tester": {"standard", "code-test-isolated"},
    "code-reviewer": {"standard", "code-review-deep", "code-review-deep.finder1",
                      "code-review-deep.finder2", "code-review-deep.synth"},
    "docs-auditor": {"standard", "egm-docs", "egm-docs.zoom-out", "egm-docs.comprehension",
                     "egm-docs.design", "egm-docs.structural", "egm-docs.style",
                     "egm-docs.implementation-readiness", "egm-docs.codebase-details", "egm-docs.synth"},
}


def validate(task, catalog):
    if not isinstance(task, dict) or not isinstance(catalog, dict):
        raise InvalidInput("task and catalog must be JSON objects")
    for key in ("task_id", "goal"):
        if not isinstance(task.get(key), str) or not task[key].strip():
            raise InvalidInput(f"{key} is required")
    strings(task.get("acceptance", []), "acceptance")
    strings(task.get("required_tools", []), "required_tools")
    strings(task.get("verification", []), "verification")
    strings(task.get("blocked_quota_groups", []), "blocked_quota_groups")
    if task.get("preference", "balanced") not in ("balanced", "quality", "economy"):
        raise InvalidInput("unknown preference")
    if not isinstance(catalog.get("profiles"), list):
        raise InvalidInput("profiles must be a list")
    seen = set()
    for p in catalog["profiles"]:
        if not isinstance(p, dict):
            raise InvalidInput("profile must be a JSON object")
        for key in ("id", "executor", "model", "effort", "environment", "quota_group"):
            if not isinstance(p.get(key), str) or not p[key]:
                raise InvalidInput(f"profile {key} is required")
        if p["id"] in seen:
            raise InvalidInput("duplicate profile id")
        seen.add(p["id"])
        if "tools" not in p:
            raise InvalidInput("profile tools is required")
        strings(p["tools"], "tools")
        if p.get("availability") not in ("available", "unavailable", "unknown"):
            raise InvalidInput("invalid availability")
        for key in ("capability_tier", "usage_rank", "latency_rank", "priority"):
            if type(p.get(key)) is not int or p[key] < 0:
                raise InvalidInput(f"{key} must be a nonnegative integer")
        if "fallback_only" in p and not isinstance(p["fallback_only"], bool):
            raise InvalidInput("fallback_only must be a boolean")
    routing_prefs = catalog.get("routing_preferences")
    if routing_prefs is not None:
        if not isinstance(routing_prefs, dict):
            raise InvalidInput("routing_preferences must be a mapping")
        for intent_name, profile_ids in routing_prefs.items():
            if not isinstance(intent_name, str) or not intent_name.strip():
                raise InvalidInput("routing_preferences keys must be nonempty strings")
            strings(profile_ids, f"routing_preferences.{intent_name}")
    if type(catalog.get("infer_intent", False)) is not bool:
        raise InvalidInput("infer_intent must be a boolean")
    routes = catalog.get("verifier_routes", {})
    if not isinstance(routes, dict):
        raise InvalidInput("verifier_routes must be a mapping")
    for role, steps in routes.items():
        if role not in (routing_prefs or {}) or not isinstance(steps, dict):
            raise InvalidInput("verifier_routes requires an existing role pool")
        if not steps.keys() <= VERIFIER_STEPS.get(role, set()):
            raise InvalidInput("unknown verifier_routes strategy or substep")
        for step, choices in steps.items():
            if (not isinstance(step, str) or not step or not isinstance(choices, dict)
                    or "default" not in choices or any(not isinstance(v, str) or v not in routing_prefs
                                                      for v in choices.values())):
                raise InvalidInput("verifier_routes must reference existing routing preferences")
    explicit = task.get("requested_profile")
    if explicit is not None and (not isinstance(explicit, str) or not explicit):
        raise InvalidInput("requested_profile must be a nonempty profile id")
    intent = task.get("routing_intent")
    if intent is not None and (not isinstance(intent, str) or not intent.strip()):
        raise InvalidInput("routing_intent must be a nonempty string")


# Structured intents cover planned work. Commands also cover older Selector inputs.
CLOUD_INTENTS = {"rust_build", "ci_execution", "remote_repository"}
RUST_BUILD = re.compile(
    r"\bcargo\s+(?:\+[^\s]+\s+)?(?:build|test|check|bench|run|clippy|rustc|nextest)\b"
    r"|\brustc\s+[^\s]+\.rs\b|(?:Rust|러스트)\s*(?:빌드|컴파일)"
    r"|\b(?:build|compile)\s+(?:the\s+|a\s+)?rust\b|\brust\s+(?:build|compilation)\b", re.I)


def requires_cloud(task):
    return task.get("routing_intent") in CLOUD_INTENTS or any(
        RUST_BUILD.search(line) for line in [task["goal"], *task.get("acceptance", []), *task.get("verification", [])]
    )


def eligible(task, catalog):
    cloud = requires_cloud(task)
    return [p for p in catalog["profiles"]
            if p["availability"] == "available"
            and (not cloud or p["environment"] == "cloud")
            and set(task.get("required_tools", [])).issubset(p["tools"])
            and (not task.get("environment") or p["environment"] == task["environment"])
            and p["quota_group"] not in task.get("blocked_quota_groups", [])]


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


def preference_key(profile, preference):
    if preference == "quality":
        return (-profile["capability_tier"], profile["priority"], profile["latency_rank"], profile["id"])
    if preference == "economy":
        return (profile["usage_rank"], profile["priority"], profile["latency_rank"], profile["id"])
    return (profile["usage_rank"] + profile["latency_rank"], profile["priority"], profile["id"])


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
    intent = task.get("routing_intent")
    if intent or not catalog.get("infer_intent"):
        return intent
    for name, pattern in _INTENT_HINTS:
        if re.search(pattern, task.get("goal", ""), re.I):
            return name
    return "implementation"


def sort_candidates(candidates, task, catalog):
    """Order post-filter eligible profiles by fallback flag, optional intent, and preference."""
    preference = task.get("preference", "balanced")
    intent = task_intent(task, catalog)
    preferred_order = (catalog.get("routing_preferences") or {}).get(intent, []) if intent else []
    rank = {}
    for idx, pid in enumerate(preferred_order):
        rank.setdefault(pid, idx)
    default_rank = len(preferred_order)
    candidates.sort(key=lambda p: (
        bool(p.get("fallback_only", False)),
        rank.get(p["id"], default_rank),
        preference_key(p, preference),
    ))


def verifier_candidates(catalog, role, required_tools, allowed_tiers, *, blocked_groups=(), disabled_profiles=(),
                        strategy="standard", routing_intent=None, worker_profile=None):
    """Rank each verification step within the same authorized role, tools and tiers."""
    if strategy not in {"standard", "code-review-deep", "code-test-isolated", "egm-docs",
                        "gui-external", "gui-background", "gui-live", "gui-design"}:
        raise InvalidInput("unsupported verifier strategy")
    strings(required_tools, "required_tools")
    if not allowed_tiers or any(type(t) is not int or t < 0 for t in allowed_tiers):
        raise InvalidInput("allowed_tiers must contain capability tiers")
    task = {"goal": "verification", "required_tools": required_tools, "environment": "local",
            "routing_intent": role, "preference": "economy", "blocked_quota_groups": blocked_groups}
    pool = catalog.get("routing_preferences", {}).get(role, [])
    authorized = [p for p in eligible(task, catalog)
                  if p["id"] in pool and p["id"] not in disabled_profiles and p["capability_tier"] in allowed_tiers]
    routes = catalog.get("verifier_routes", {}).get(role, {})
    worker_family = next((p.get("family") for p in catalog["profiles"] if p["id"] == worker_profile), None)

    def ordered(step):
        choices = routes.get(step, {})
        order = choices.get(routing_intent, choices.get("default", role))
        ranked = authorized.copy()
        sort_candidates(ranked, dict(task, routing_intent=order), catalog)
        # Do not downgrade a specialist verdict or advance a paid fallback
        # solely for family diversity. Finders and lenses keep their specialties.
        if ranked and choices and worker_family and ("." not in step or step.endswith(".synth")):
            tier = ranked[0]["capability_tier"]
            ranked.sort(key=lambda p: (
                bool(p.get("fallback_only", False)),
                p.get("family") == worker_family or p["capability_tier"] < tier,
            ))
        return ranked

    substeps = {step.split(".", 1)[1]: [p["id"] for p in ordered(step)]
                for step in routes if step.startswith(strategy + ".")}
    candidates = ordered(strategy)
    fields = ("id", "model", "executor", "quota_group", "capability_tier", "effort", "environment")
    return {"candidates": [{**{k: p[k] for k in fields},
                            **({"fallback_only": True} if p.get("fallback_only") else {})} for p in candidates],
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
        selected = [p for p in candidates if p["id"] == explicit]
        if not selected:
            return stop("unavailable", "requested_profile_not_eligible")
        chosen = selected[0]
        fallbacks = [
            p for p in candidates
            if p["id"] != chosen["id"]
            and not p.get("fallback_only", False)
            and p["capability_tier"] >= chosen["capability_tier"]
        ]
        sort_candidates(fallbacks, task, catalog)
        candidates = [chosen, *fallbacks]
        assessment = {"spec_status": "not_evaluated"}
        if task.get("routing_intent") == "math":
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

    def public(p):
        return {k: p[k] for k in ("id", "executor", "model", "effort", "environment", "quota_group")}
    return {**result, "assessment": assessment, "status": "assigned", "selection": public(candidates[0]),
            "fallbacks": [public(p) for p in candidates[1:]], "reason_codes": [reason],
            "execution_authorized": False}
