"""Selector adapter for the local mathematical decision engine."""
import json
import os
import time

VERSION = "selector-ordinal-1"
AXES = ("complexity", "impact")
FIELD_STEP = .01
BUDGET_SECONDS = .1


def _decide(inputs, tail, tolerance):
    # Lazy import keeps the v4 fallback available on an incomplete install.
    from decision_engine.ordinal import Axis, decide

    return decide(*(Axis(*values) for values in inputs),
                  tail=tail, tolerance=tolerance, step=FIELD_STEP)


def _run(operation):
    if os.environ.get("MODEL_SELECTOR_DECISION_ENGINE", "1").strip().lower() in {"0", "off", "no", "false"}:
        return None
    try:
        started = time.monotonic()
        detail = operation()
        json.dumps(detail, allow_nan=False)
        if time.monotonic() - started > BUDGET_SECONDS:
            raise TimeoutError
        return dict(version=VERSION, **detail)
    except TimeoutError:
        return dict(version=VERSION, status="fallback", reason="timeout")
    except Exception:
        # Only the pure numeric extension is optional. Provider, validation
        # and eligibility errors must never cross this fallback boundary.
        return dict(version=VERSION, status="fallback", reason="engine_error")


def _inputs(scores, context):
    return tuple((metrics["p"], answer["score"], max(1, context[name]))
                 for name, answer, metrics in scores)


def tiers(scores, *, rubric, context, sufficient, tail, tolerance):
    """Run on immutable inputs and check both v4 and context invariants."""
    inputs = _inputs(scores, context)
    guard = tuple(max(grade, floor) for grade, (_, _, floor) in zip(rubric, inputs))

    def compute():
        from . import advice

        decision = _decide(inputs, tail, tolerance)
        grades = tuple(axis["tier"] for axis in decision["axes"])
        if (any(type(x) is not int for x in grades) or grades != guard
                or type(decision["tier"]) is not int or decision["tier"] != max(guard)):
            return dict(status="fallback", reason="tier_disagreement")
        return dict(status="computed", step=decision["step"], axes=dict(zip(AXES, decision["axes"])),
                    review=decision["review"], tier_loss=advice.assigned(inputs, sufficient, decision["tier"]))

    detail = _run(compute)
    if detail and detail["status"] == "computed":
        return tuple(detail["axes"][name]["tier"] for name in AXES), detail
    return guard, detail


def soft_hold(scores, context, sufficient, tiers):
    inputs = _inputs(scores, context)

    def compute():
        from . import advice

        return dict(status="held", information=advice.information(inputs, sufficient, tiers))

    return _run(compute)
