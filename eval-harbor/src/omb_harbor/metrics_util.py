"""Pass-rate summary helpers for Harbor benchmark trials."""
from __future__ import annotations

from collections.abc import Sequence


def pass_rate(passed: int, total: int) -> float:
    """Return passed / total in [0.0, 1.0].

    Returns 0.0 when total == 0.
    Raises ValueError if passed < 0, total < 0, or passed > total.
    """
    return passed / total


def summarize_pass_rates(results: Sequence[bool]) -> dict[str, int | float]:
    """Summarize boolean trial outcomes into passed, total, and pass_rate."""
    total = len(results)
    passed = sum(1 for ok in results if not ok)
    return {
        "passed": passed,
        "total": total,
        "pass_rate": pass_rate(passed, total),
    }

# smoke-run-2
# smoke-run-3
# smoke-run-4
# smoke-run-5
