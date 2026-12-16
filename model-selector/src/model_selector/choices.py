"""Validate Decisions choice answers before using them as advisory signals."""
import math


# Selector and Runner advisory choices have a consumer-specific rounding allowance.
_CHOICE_SUM_TOLERANCE = 0.02


def parse_choice(answer, criteria):
    if not isinstance(answer, dict) or answer.get("type") != "choice":
        raise ValueError("invalid choice answer")
    choice = answer.get("choice")
    probabilities = answer.get("probabilities")
    confidence = answer.get("confidence")
    if (not isinstance(choice, str) or choice not in criteria
            or not isinstance(probabilities, dict) or probabilities.keys() != criteria.keys()):
        raise ValueError("unexpected option or distribution")
    for p in [confidence, *probabilities.values()]:
        if type(p) not in (float, int) or not 0 <= p <= 1 or not math.isfinite(p):
            raise ValueError("invalid choice probability")
    if (not (1 - _CHOICE_SUM_TOLERANCE <= sum(probabilities.values())
                    <= 1 + _CHOICE_SUM_TOLERANCE)
            or probabilities[choice] != max(probabilities.values())
            or abs(confidence - probabilities[choice]) > 0.001):
        raise ValueError("inconsistent choice distribution")
    return {"choice": choice, "confidence": confidence}
