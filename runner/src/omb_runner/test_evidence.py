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
