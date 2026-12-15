from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from common.utils import format_http_error


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def keenable_enabled() -> bool:
    return _parse_bool_env("KEENABLE_ENABLED", True)


def keenable_api_key() -> str:
    return os.getenv("KEENABLE_API_KEY", "").strip()


def keenable_allow_keyless() -> bool:
    return _parse_bool_env("KEENABLE_ALLOW_KEYLESS", True)


def keenable_base_url() -> str:
    return os.getenv("KEENABLE_API_BASE_URL", "https://api.keenable.ai/v1").strip().rstrip("/")


def keenable_timeout_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("KEENABLE_TIMEOUT_SECONDS", "15.0")))
    except ValueError:
        return 15.0


def keenable_ratelimit_cooldown() -> int:
    try:
        return max(1, int(os.getenv("KEENABLE_RATELIMIT_COOLDOWN_SECONDS", "60")))
    except ValueError:
        return 60


def keenable_error_cooldown() -> int:
    try:
        return max(1, int(os.getenv("KEENABLE_ERROR_COOLDOWN_SECONDS", "30")))
    except ValueError:
        return 30


def keenable_auth_mode() -> Literal["api_key", "keyless", "disabled"]:
    if not keenable_enabled():
        return "disabled"
    if keenable_api_key():
        return "api_key"
    if keenable_allow_keyless():
        return "keyless"
    return "disabled"


class KeenableState:
    """In-memory health, cooldown, and routing metrics tracker for Keenable."""

    def __init__(self) -> None:
        self.status: Literal["ready", "disabled", "rate_limited", "degraded"] = "ready"
        self.cooldown_until: float = 0.0
        self.last_error: str = ""
        self.last_latency_ms: float | None = None
        self.last_credits_remaining: int | float | None = None
        self.search_calls: int = 0
        self.fetch_calls: int = 0
        self.fallback_count: int = 0

    def reset(self) -> None:
        self.status = "ready"
        self.cooldown_until = 0.0
        self.last_error = ""
        self.last_latency_ms = None
        self.last_credits_remaining = None
        self.search_calls = 0
        self.fetch_calls = 0
        self.fallback_count = 0

    def _refresh(self, now: float) -> None:
        if self.cooldown_until > 0.0 and now >= self.cooldown_until:
            self.status = "ready"
            self.cooldown_until = 0.0
            self.last_error = ""

    def is_available(self, now: float | None = None) -> bool:
        if keenable_auth_mode() == "disabled":
            return False
        ts = time.monotonic() if now is None else now
        self._refresh(ts)
        return self.status == "ready"

    def note_success(
        self,
        kind: Literal["search", "fetch"],
        latency_ms: float,
        credits_remaining: int | float | None = None,
    ) -> None:
        self.status = "ready"
        self.cooldown_until = 0.0
        self.last_error = ""
        self.last_latency_ms = round(float(latency_ms), 1)
        if credits_remaining is not None and not isinstance(credits_remaining, bool):
            self.last_credits_remaining = credits_remaining
        if kind == "search":
            self.search_calls += 1
        else:
            self.fetch_calls += 1

    def mark_cooldown(
        self,
        status: Literal["rate_limited", "degraded"],
        cooldown_sec: int,
        error: str,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        self.status = status
        self.cooldown_until = ts + max(1, cooldown_sec)
        self.last_error = error.strip()[:220]

    def note_fallback(self) -> None:
        self.fallback_count += 1

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        auth_mode = keenable_auth_mode()
        if auth_mode == "disabled":
            return {
                "enabled": False,
                "auth_mode": "disabled",
                "status": "disabled",
                "cooldown_remaining_sec": 0,
                "credits_remaining": None,
                "search_calls": self.search_calls,
                "fetch_calls": self.fetch_calls,
                "fallback_count": self.fallback_count,
                "last_latency_ms": self.last_latency_ms,
                "last_error": self.last_error,
            }
        ts = time.monotonic() if now is None else now
        self._refresh(ts)
        rem_cd = max(0, int(self.cooldown_until - ts)) if self.cooldown_until > ts else 0
        return {
            "enabled": True,
            "auth_mode": auth_mode,
            "status": self.status,
            "cooldown_remaining_sec": rem_cd,
            "credits_remaining": self.last_credits_remaining,
            "search_calls": self.search_calls,
            "fetch_calls": self.fetch_calls,
            "fallback_count": self.fallback_count,
            "last_latency_ms": self.last_latency_ms,
            "last_error": self.last_error,
        }


keenable_state = KeenableState()


def tbs_to_published_after(tbs: str, *, now_utc: datetime | None = None) -> str:
    """Convert Google-style tbs recency filter into Keenable published_after timestamp/date."""
    clean = tbs.strip()
    if not clean:
        return ""
    ref = now_utc or datetime.now(UTC)
    if clean == "qdr:h":
        return (ref - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    days_map = {
        "qdr:d": 1,
        "qdr:w": 7,
        "qdr:m": 30,
        "qdr:y": 365,
    }
    days = days_map.get(clean)
    if days is None:
        return ""
    return (ref - timedelta(days=days)).strftime("%Y-%m-%d")


def _parse_retry_after(resp: httpx.Response, default_sec: int) -> int:
    raw = resp.headers.get("Retry-After", "").strip()
    if raw:
        try:
            parsed = float(raw)
            if parsed > 0:
                return max(1, min(int(parsed), 3600))
        except ValueError:
            pass
    return default_sec


def _extract_credits_remaining(usage: Any) -> int | float | None:
    if not isinstance(usage, dict):
        return None
    val = usage.get("credits_remaining")
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return val
    return None


def _auth_headers(api_key: str) -> dict[str, str]:
    if api_key:
        return {"X-API-Key": api_key, "Content-Type": "application/json"}
    return {"X-Keenable-Title": "personal-mcp", "Content-Type": "application/json"}


async def keenable_search(
    client: httpx.AsyncClient,
    *,
    query: str,
    limit: int = 8,
    tbs: str = "",
    snippet_max_length: int = 360,
    api_key: str = "",
) -> dict[str, Any]:
    """Execute a search request via Keenable /v1/search or /v1/search/public."""
    path = "/search" if api_key else "/search/public"
    headers = _auth_headers(api_key)
    payload: dict[str, Any] = {
        "query": query,
        "max_results": limit,
        "snippet_max_length": snippet_max_length,
    }
    published_after = tbs_to_published_after(tbs)
    if published_after:
        payload["published_after"] = published_after

    started = time.monotonic()
    try:
        resp = await client.post(path, json=payload, headers=headers)
        if resp.status_code in {400, 422} and "published_after" in payload:
            fallback_payload = dict(payload)
            fallback_payload.pop("published_after", None)
            resp = await client.post(path, json=fallback_payload, headers=headers)

        latency_ms = (time.monotonic() - started) * 1000.0
        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp, keenable_ratelimit_cooldown())
            err_msg = f"HTTP 429 {resp.text[:160].strip()}".strip()
            keenable_state.mark_cooldown("rate_limited", retry_after, err_msg)
            return {
                "ok": False,
                "status_code": 429,
                "error": format_http_error(
                    "Keenable", httpx.HTTPStatusError("HTTP 429", request=resp.request, response=resp)
                ),
            }

        if resp.status_code >= 500:
            err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
            keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_msg)
            return {
                "ok": False,
                "status_code": resp.status_code,
                "error": format_http_error(
                    "Keenable", httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
                ),
            }

        if resp.status_code in {401, 403}:
            err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
            keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_msg)
            return {
                "ok": False,
                "status_code": resp.status_code,
                "error": format_http_error(
                    "Keenable", httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
                ),
            }

        resp.raise_for_status()
        body = resp.json() if resp.content else {}
    except Exception as exc:
        err_str = format_http_error("Keenable", exc)
        keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_str)
        return {"ok": False, "status_code": None, "error": err_str}

    raw_results = body.get("results") if isinstance(body, dict) else None
    normalized: list[dict[str, Any]] = []
    if isinstance(raw_results, list):
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            item_url = str(item.get("url") or "").strip()
            if not item_url:
                continue
            normalized.append(
                {
                    "title": str(item.get("title") or "").strip(),
                    "url": item_url,
                    "snippet": str(item.get("snippet") or item.get("description") or "").strip(),
                    "date": str(item.get("published_at") or item.get("acquired_at") or "").strip(),
                    "source": "keenable",
                }
            )

    usage = body.get("usage") if isinstance(body, dict) and isinstance(body.get("usage"), dict) else {}
    keenable_state.note_success("search", latency_ms, _extract_credits_remaining(usage))
    return {"ok": True, "results": normalized, "usage": usage}


async def keenable_fetch(
    client: httpx.AsyncClient,
    *,
    urls: list[str],
    max_chars: int | None = None,
    api_key: str = "",
) -> dict[str, Any]:
    """Fetch one or more URLs via Keenable /v1/fetch or /v1/fetch/public in chunks of <= 10."""
    if not urls:
        return {"ok": True, "items": {}, "usage": {}}

    path = "/fetch" if api_key else "/fetch/public"
    headers = _auth_headers(api_key)
    items_map: dict[str, dict[str, Any]] = {}
    last_usage: dict[str, Any] = {}

    for start in range(0, len(urls), 10):
        chunk = urls[start : start + 10]
        payload: dict[str, Any] = {"urls": chunk}
        if max_chars is not None and max_chars > 0:
            payload["max_chars"] = max_chars

        started = time.monotonic()
        try:
            resp = await client.post(path, json=payload, headers=headers)
            latency_ms = (time.monotonic() - started) * 1000.0
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp, keenable_ratelimit_cooldown())
                err_msg = f"HTTP 429 {resp.text[:160].strip()}".strip()
                keenable_state.mark_cooldown("rate_limited", retry_after, err_msg)
                return {
                    "ok": False,
                    "status_code": 429,
                    "error": format_http_error(
                        "Keenable", httpx.HTTPStatusError("HTTP 429", request=resp.request, response=resp)
                    ),
                }

            if resp.status_code >= 500 or resp.status_code in {401, 403}:
                err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
                keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_msg)
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": format_http_error(
                        "Keenable",
                        httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp),
                    ),
                }

            resp.raise_for_status()
            body = resp.json() if resp.content else {}
        except Exception as exc:
            err_str = format_http_error("Keenable", exc)
            keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_str)
            return {"ok": False, "status_code": None, "error": err_str}

        usage = body.get("usage") if isinstance(body, dict) and isinstance(body.get("usage"), dict) else {}
        if usage:
            last_usage = usage
        keenable_state.note_success("fetch", latency_ms, _extract_credits_remaining(usage))

        raw_results = body.get("results") if isinstance(body, dict) else None
        if isinstance(raw_results, list):
            for idx, entry in enumerate(raw_results):
                if not isinstance(entry, dict):
                    continue
                target_url = str(entry.get("url") or (chunk[idx] if idx < len(chunk) else "")).strip()
                if not target_url:
                    continue
                err_obj = entry.get("error")
                if isinstance(err_obj, dict):
                    err_text = str(err_obj.get("message") or err_obj.get("error") or err_obj)
                elif err_obj:
                    err_text = str(err_obj)
                else:
                    err_text = ""
                items_map[target_url] = {
                    "url": target_url,
                    "title": str(entry.get("title") or "").strip(),
                    "markdown": str(entry.get("content") or entry.get("markdown") or ""),
                    "author": entry.get("author"),
                    "truncated": bool(entry.get("truncated", False)),
                    "total_chars": entry.get("total_chars"),
                    "error": err_text,
                }

    return {"ok": True, "items": items_map, "usage": last_usage}
