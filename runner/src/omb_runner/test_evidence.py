"""Total decision on decoded, required test-log replies. No I/O or format detection."""
from dataclasses import dataclass
from enum import StrEnum


class Report(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    UNVERIFIED = "unverified"
    REJECTED = "rejected"
    ABSENT = "absent"
    INVALID_JSON = "invalidJson"
    NO_RESULT = "noResult"
    BAD_RESULT = "badResult"


def classify(payload: object, diagnostic: str = "") -> Report:
    if payload is None:
        return Report.INVALID_JSON if diagnostic.strip() else Report.ABSENT
    if not isinstance(payload, dict):
        return Report.INVALID_JSON
    if payload.get("status") != "ok":
        return Report.REJECTED
    if "result" not in payload:
        return Report.NO_RESULT
    result = payload["result"]
    if isinstance(result, dict):
        status = result.get("test_status")
        if status in ("passed", "failed", "unverified"):
            return Report(status)
    return Report.BAD_RESULT


def accepts(cmd_ok: bool, timed_out: bool, tool_ok: bool, report: Report) -> bool:
    return cmd_ok and not timed_out and tool_ok and report is Report.PASSED


@dataclass(frozen=True)
class LogCheck:
    passed: bool
    report: Report
    payload: dict | None
    tool_rc: int | None

    @property
    def summary(self) -> str:
        if self.tool_rc:
            return f"{self.report.value} (tool exit {self.tool_rc})"
        return self.report.value


def passing_totals(stats, fmt):
    """Reapply the omb-common test-log rules to persisted successful counts."""
    if (not isinstance(stats, dict) or stats.get("format") != fmt or stats.get("test_status") != "passed"
            or type(stats.get("exit_code")) is not int or stats["exit_code"] != 0):
        return False
    counts, total = stats.get("counts"), stats.get("tests")
    if (type(total) is not int or total < 1 or not isinstance(counts, dict)
            or any(type(n) is not int or n < 0 for n in counts.values())):
        return False
    if any(counts.get(k) for k in ("failures", "errors", "unexpected successes", "fail", "failed",
                                   "cancelled", "files_failed")):
        return False
    skipped = counts.get("skipped", 0)
    if fmt == "unittest":
        # A whole invocation can emit multiple skip events. Fixtures and
        # subtests also contribute to the event count kept by unittest.
        test_skips = stats.get("test_skips", skipped)
        return type(test_skips) is int and 0 <= test_skips <= skipped and test_skips < total
    if fmt in ("vitest", "node-test"):
        passed = counts.get("passed" if fmt == "vitest" else "pass", 0)
        return passed > 0 and passed + skipped + counts.get("todo", 0) == total
    return False
