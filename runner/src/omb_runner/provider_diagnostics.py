"""Provider failure policy, vendored identically for standalone Runner and Math Runner."""
from datetime import datetime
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
TRANSIENT_ERR_RE = re.compile(
    r"(?:\bECONNRESET\b|\bETIMEDOUT\b|\bEPIPE\b|\bECONNREFUSED\b|socket hang up|connection reset|socket connection was closed unexpectedly|fetch failed|\b50[234]\b.*(?:bad gateway|service unavailable|gateway timeout))",
    re.IGNORECASE,
)
RETRY_DURATION_RE = re.compile(
    r"(?:retry[- ]after|try again in|resets? in)\s*[:=]?\s*(\d+)\s*(s|sec|seconds|m|min|minutes|h|hr|hours)?",
    re.IGNORECASE,
)
RESET_EPOCH_RE = re.compile(r"(?:reset(?:s)?[_ ]at|retry[_ ]at)\s*[:=]\s*(\d{10,13})", re.IGNORECASE)
RESET_DATE_RE = re.compile(
    r"try again (?:at|on)\s+([A-Za-z]{3,9}\s+\d{1,2}(?:st|nd|rd|th)?,\s+\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM))",
    re.IGNORECASE,
)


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
        qty = int(dur_match.group(1))
        unit = (dur_match.group(2) or "s").lower()
        if unit.startswith("h"):
            return qty * 3600
        if unit.startswith("m"):
            return qty * 60
        return qty
    return None


def provider_failure(text, *, now=None):
    if QUOTA_429_RE.search(text):
        return "quota_429", "quota_or_rate_limit_detected", parse_retry_after_sec(text, now=now)
    if AUTH_ERR_RE.search(text):
        return "auth_error", "authentication_error_detected", None
    if TRANSIENT_ERR_RE.search(text):
        return "transient_error", "transient_transport_error", None
    return None
