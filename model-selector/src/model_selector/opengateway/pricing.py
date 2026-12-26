"""OpenGateway live pricing fetcher and TTL/`until`-aware local cache.

Handles all network and filesystem I/O for OpenGateway pricing snapshots
with fail-safe fallback to stale cache or None on network errors.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import stat
import time
import urllib.error
import urllib.request

from ..catalog_schema import json_loads_bounded, reject_symlink_loops_in_family, reject_symlink_path

OPENGATEWAY_MODELS_URL = "https://apis.opengateway.ai/v1/models"
OPENGATEWAY_QUOTA_GROUP = "opengateway"
OPENGATEWAY_MODEL_PREFIX = "opengateway/"
DEFAULT_TTL_SEC = 900
DEFAULT_TIMEOUT_SEC = 4.0
MAX_CACHE_BYTES = 1_048_576
# Calibrated from real OpenCode agentic runs (~1.62M input, ~0.62M output+reasoning, ~195M cache read).
DEFAULT_WEIGHTS = (1.0, 0.4, 120.0)


def effective_agent_cost(
    entry: dict | None,
    weights: tuple[float, float, float] = DEFAULT_WEIGHTS,
) -> float | None:
    """Compute weighted effective agent-loop cost for a model pricing entry."""
    if not isinstance(entry, dict):
        return None
    try:
        p_in = float(entry["prompt_per_1m"])
        p_out = float(entry["completion_per_1m"])
        p_cr = float(entry.get("cache_read_per_1m", p_in))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(x) and x >= 0.0 for x in (p_in, p_out, p_cr)):
        return None
    w_in, w_out, w_cr = weights
    total = w_in * p_in + w_out * p_out + w_cr * p_cr
    return total if math.isfinite(total) else None


def _parse_iso_epoch(raw: str | None) -> int | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _parse_per_1m(raw) -> float | None:
    if raw is None:
        return None
    try:
        val = float(raw) * 1_000_000.0
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def extract_opengateway_model_id(profile_model: str | None) -> str | None:
    if not isinstance(profile_model, str) or not profile_model.startswith(OPENGATEWAY_MODEL_PREFIX):
        return None
    mid = profile_model[len(OPENGATEWAY_MODEL_PREFIX):].strip()
    return mid or None


def collect_tracked_model_ids(catalog: dict) -> set[str]:
    tracked: set[str] = set()
    for profile in catalog.get("profiles") or ():
        if not isinstance(profile, dict):
            continue
        if profile.get("quota_group") != OPENGATEWAY_QUOTA_GROUP:
            continue
        if profile.get("fallback_only", False):
            continue
        mid = extract_opengateway_model_id(profile.get("model"))
        if mid:
            tracked.add(mid)
    return tracked


def parse_models_api_payload(
    payload: dict,
    *,
    fetched_at: int,
    ttl_sec: int = DEFAULT_TTL_SEC,
    source_url: str = OPENGATEWAY_MODELS_URL,
) -> dict:
    """Convert raw OpenGateway `/v1/models` JSON into a compact pricing snapshot."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("invalid_opengateway_models_payload")
    models: dict[str, dict] = {}
    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        if item.get("status") != "active":
            continue
        mid = item.get("id")
        pricing = item.get("pricing")
        if not isinstance(mid, str) or not mid.strip() or not isinstance(pricing, dict):
            continue
        prompt_1m = _parse_per_1m(pricing.get("prompt"))
        completion_1m = _parse_per_1m(pricing.get("completion"))
        if prompt_1m is None or completion_1m is None:
            continue
        cache_read_1m = _parse_per_1m(pricing.get("input_cache_read"))
        if cache_read_1m is None:
            cache_read_1m = prompt_1m
        entry: dict = {
            "prompt_per_1m": round(prompt_1m, 8),
            "completion_per_1m": round(completion_1m, 8),
            "cache_read_per_1m": round(cache_read_1m, 8),
        }
        disc = pricing.get("discount_percent")
        if disc is not None:
            try:
                dval = float(disc)
                if math.isfinite(dval):
                    entry["discount_percent"] = dval
            except (TypeError, ValueError, OverflowError):
                pass
        until_epoch = _parse_iso_epoch(pricing.get("until"))
        if until_epoch is not None:
            entry["until_epoch"] = until_epoch
        models[mid] = entry
    return {
        "schema_version": 1,
        "source_url": source_url,
        "fetched_at": int(fetched_at),
        "ttl_sec": int(ttl_sec),
        "models": models,
    }


def is_cache_fresh(snapshot: dict | None, now: int, tracked_model_ids: set[str] | None = None) -> bool:
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
        return False
    fetched_at = snapshot.get("fetched_at")
    ttl_sec = snapshot.get("ttl_sec", DEFAULT_TTL_SEC)
    models = snapshot.get("models")
    if type(now) is not int or now < 0:
        return False
    if type(fetched_at) is not int or fetched_at < 0 or type(ttl_sec) is not int or ttl_sec < 0 or not isinstance(models, dict):
        return False
    if fetched_at + ttl_sec <= now:
        return False
    check_ids = tracked_model_ids if tracked_model_ids else set(models.keys())
    for mid in check_ids:
        entry = models.get(mid)
        if effective_agent_cost(entry) is None:
            return False
        until_epoch = entry.get("until_epoch")
        if until_epoch is not None and (type(until_epoch) is not int or until_epoch <= now):
            return False
    return True


def load_pricing_cache(path: Path) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
                return None
            raw = stream.read(MAX_CACHE_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_CACHE_BYTES:
        return None
    try:
        parsed = json_loads_bounded(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, OverflowError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) and parsed.get("schema_version") == 1 else None


def fetch_opengateway_pricing(
    *,
    now: int | None = None,
    ttl_sec: int = DEFAULT_TTL_SEC,
    url: str = OPENGATEWAY_MODELS_URL,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> dict:
    current_now = int(time.time()) if now is None else int(now)
    req = urllib.request.Request(url, headers={"User-Agent": "model-selector/1.0"})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read(MAX_CACHE_BYTES * 4)
    try:
        payload = json_loads_bounded(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("invalid_opengateway_models_payload") from exc
    return parse_models_api_payload(payload, fetched_at=current_now, ttl_sec=ttl_sec, source_url=url)


def load_or_refresh_pricing(
    cache_path: Path,
    *,
    catalog: dict | None = None,
    now: int | None = None,
    ttl_sec: int = DEFAULT_TTL_SEC,
    url: str = OPENGATEWAY_MODELS_URL,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    force_refresh: bool = False,
    write_atomic=None,
) -> dict | None:
    """Return fresh cached pricing, refreshing from OpenGateway when expired.

    Fail-safe: returns stale cached snapshot (or None) on network/parse failure.
    """
    if now is not None and (type(now) is not int or now < 0):
        raise ValueError("invalid_now")
    current_now = int(time.time()) if now is None else now
    cache_path = Path(cache_path)
    # Refuse symlink targets and circular symlink parents/sidecars before
    # even reading the cache or any external fetch/write.
    reject_symlink_path(cache_path, "pricing_cache_symlink_rejected")
    reject_symlink_loops_in_family(cache_path)
    tracked = collect_tracked_model_ids(catalog) if isinstance(catalog, dict) else None
    cached = load_pricing_cache(cache_path)
    if not force_refresh and is_cache_fresh(cached, current_now, tracked):
        return cached
    try:
        fresh = fetch_opengateway_pricing(now=current_now, ttl_sec=ttl_sec, url=url, timeout_sec=timeout_sec)
        if write_atomic is not None:
            try:
                write_atomic(cache_path, fresh)
            except OSError:
                pass
        return fresh
    except (OSError, ValueError, urllib.error.URLError, OverflowError, RecursionError):
        return cached
