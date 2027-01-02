"""Shared provider failure policy (vendored identically to standalone runners).

``provider_failure`` is the single classification owner for both Runner and
Math Runner.  Each product converts its ``(status, detail, retry_after)``
result into its own CLI result/state contract.
"""
from datetime import datetime
from fractions import Fraction
import json
import math
import re
import time

QUOTA_429_RE = re.compile(
    r"(?:\b429\b|rate[_ -]?limit|too many requests|quota(?: exceeded| exhausted)?|usage[_ ]limit|limit[_ ]reset)",
    re.IGNORECASE,
)
AUTH_ERR_RE = re.compile(
    r"(?:\bunauthorized\b|not logged in|invalid[_ ]api[_ ]key|expired[_ ]?(?:token|credentials)|authentication failed|auth(?:entication)? required|provider\.auth|session(?: has)? expired|please reauthenticate|credential chain failed)",
    re.IGNORECASE,
)
TRANSIENT_TRANSPORT_RE = re.compile(
    r"(?:\bECONNRESET\b|\bETIMEDOUT\b|\bEPIPE\b|\bECONNREFUSED\b|socket hang up|connection reset|socket connection was closed unexpectedly|fetch failed)",
    re.IGNORECASE,
)
_TRANSIENT_5XX_CODE_RE = re.compile(r"\b50[234]\b")
_TRANSIENT_5XX_TEXT_RE = re.compile(r"(?:bad gateway|service unavailable|gateway timeout)", re.IGNORECASE)
# Bound provider-supplied numbers before conversion. A unit must match in
# full so "ms" cannot turn a short retry into a wait measured in minutes.
# Possessive quantifiers avoid O(N^2) backtracking on long whitespace runs.
RETRY_DURATION_RE = re.compile(
    r"(?:retry[- ]after|try again in|resets? in)\s*+(?:[:=]\s*+)?"
    r"([0-9]{1,13}(?:\.[0-9]{1,9})?)(?!\d|\.\d)"
    r"(?:[ \t]*+(milliseconds?|msecs?|ms|seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h))?\b",
    re.IGNORECASE,
)
RESET_EPOCH_RE = re.compile(r"(?:reset(?:s)?[_ ]at|retry[_ ]at)\s*+[:=]\s*+(\d{10,13})(?!\d)", re.IGNORECASE)
RESET_DATE_RE = re.compile(
    r"try again (?:at|on)\s++([A-Za-z]{3,9}\s++\d{1,2}(?:st|nd|rd|th)?,\s++\d{4}\s++\d{1,2}:\d{2}\s*+(?:AM|PM))",
    re.IGNORECASE,
)


def _has_transient_error(text: str) -> bool:
    if TRANSIENT_TRANSPORT_RE.search(text):
        return True
    # Fast linear precheck: only inspect lines that contain a 5xx reason phrase,
    # then check whether a 502/503/504 status code precedes it on the same line.
    if not _TRANSIENT_5XX_TEXT_RE.search(text):
        return False
    for line in text.split("\n"):
        code_match = _TRANSIENT_5XX_CODE_RE.search(line)
        if code_match and _TRANSIENT_5XX_TEXT_RE.search(line, code_match.end()):
            return True
    return False


def parse_retry_after_sec(text: str, *, now: int | None = None) -> int | None:
    current = int(time.time()) if now is None else now
    epoch_match = RESET_EPOCH_RE.search(text)
    if epoch_match:
        raw = int(epoch_match.group(1))
        if raw > 10_000_000_000:
            raw //= 1000
        if raw > current:
            return raw - current
    date_match = RESET_DATE_RE.search(text)
    if date_match:
        cleaned = re.sub(r"(\d{1,2})(st|nd|rd|th)\b", r"\1", date_match.group(1), flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned.strip())
        for fmt in ("%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p", "%b %d, %Y %I:%M%p", "%B %d, %Y %I:%M%p"):
            try:
                dt = datetime.strptime(cleaned, fmt)
                ts = int(dt.timestamp())
                if ts > current:
                    return ts - current
            except ValueError:
                continue
    dur_match = RETRY_DURATION_RE.search(text)
    if dur_match:
        qty = Fraction(dur_match.group(1))
        unit = (dur_match.group(2) or "s").lower()
        if unit.startswith(("ms", "milli")):
            qty /= 1000
        elif unit.startswith("h"):
            qty *= 3600
        elif unit.startswith("m"):
            qty *= 60
        return math.ceil(qty)
    return None


def codex_diagnostics(stdout_tail: str, stderr_tail: str) -> str:
    """Classify the current turn without attributing a plugin's login to the model."""
    stderr = "\n".join(line for line in stderr_tail.split("\n")
                       if not re.search(r"\b(?:WARN|ERROR)\s+codex_mcp(?:_startup:|::)", line))
    last = stdout_tail.rstrip().rpartition("\n")[2]
    if last.startswith("{"):
        try:
            event = json.loads(last)
        except (ValueError, RecursionError):
            event = None
        if isinstance(event, dict) and event.get("type") == "turn.failed" and event.get("error"):
            # Earlier tool output can quote historical errors and cooldowns.
            stdout_tail = json.dumps(event["error"], ensure_ascii=False)
    return f"{stderr}\n{stdout_tail}"


def provider_failure(text, *, now=None):
    if QUOTA_429_RE.search(text):
        return "quota_429", "quota_or_rate_limit_detected", parse_retry_after_sec(text, now=now)
    if AUTH_ERR_RE.search(text):
        return "auth_error", "authentication_error_detected", None
    if _has_transient_error(text):
        return "transient_error", "transient_transport_error", None
    return None
