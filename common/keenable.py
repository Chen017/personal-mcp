from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from common.utils import format_http_error, normalize_cache_url


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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


@dataclass
class _EndpointCooldownState:
    status: Literal["ready", "rate_limited", "degraded"] = "ready"
    cooldown_until: float = 0.0
    last_error: str = ""
    last_error_at: str = ""
    consecutive_timeouts: int = 0
    last_timeout_mono: float = 0.0


class KeenableState:
    """In-memory health, per-endpoint cooldown, and routing metrics tracker for Keenable."""

    def __init__(self) -> None:
        self._endpoints: dict[Literal["search", "fetch"], _EndpointCooldownState] = {
            "search": _EndpointCooldownState(),
            "fetch": _EndpointCooldownState(),
        }
        self.status: Literal["ready", "disabled", "rate_limited", "degraded"] = "ready"
        self.cooldown_until: float = 0.0
        self.last_error: str = ""
        self.last_error_at: str = ""
        self.last_latency_ms: float | None = None
        self.last_credits_remaining: int | float | None = None
        self.credits_used_session: int | float = 0
        self.search_calls: int = 0
        self.fetch_calls: int = 0
        self.fetched_urls: int = 0
        self.fallback_count: int = 0
        self.cooldown_skip_count: int = 0

    def reset(self) -> None:
        self._endpoints = {
            "search": _EndpointCooldownState(),
            "fetch": _EndpointCooldownState(),
        }
        self.status = "ready"
        self.cooldown_until = 0.0
        self.last_error = ""
        self.last_error_at = ""
        self.last_latency_ms = None
        self.last_credits_remaining = None
        self.credits_used_session = 0
        self.search_calls = 0
        self.fetch_calls = 0
        self.fetched_urls = 0
        self.fallback_count = 0
        self.cooldown_skip_count = 0

    def _sync_aggregate(self) -> None:
        statuses = {ep.status for ep in self._endpoints.values()}
        if "rate_limited" in statuses:
            self.status = "rate_limited"
        elif "degraded" in statuses:
            self.status = "degraded"
        else:
            self.status = "ready"
        self.cooldown_until = max((ep.cooldown_until for ep in self._endpoints.values()), default=0.0)

    def _refresh(self, now: float) -> None:
        for ep in self._endpoints.values():
            if ep.cooldown_until > 0.0 and now >= ep.cooldown_until:
                ep.status = "ready"
                ep.cooldown_until = 0.0
                ep.consecutive_timeouts = 0
        self._sync_aggregate()

    def is_available(
        self,
        kind: Literal["search", "fetch"] | None = None,
        now: float | None = None,
    ) -> bool:
        if keenable_auth_mode() == "disabled":
            return False
        ts = time.monotonic() if now is None else now
        self._refresh(ts)
        if kind is not None:
            return self._endpoints[kind].status == "ready"
        return all(ep.status == "ready" for ep in self._endpoints.values())

    def skip_reason(
        self,
        kind: Literal["search", "fetch"],
        now: float | None = None,
    ) -> str:
        if keenable_auth_mode() == "disabled":
            return "disabled"
        ts = time.monotonic() if now is None else now
        self._refresh(ts)
        ep = self._endpoints[kind]
        if ep.status == "ready":
            return ""
        rem = max(0, int(ep.cooldown_until - ts)) if ep.cooldown_until > ts else 0
        base = f"{kind} cooldown ({ep.status}, {rem}s remaining)"
        if ep.last_error:
            return f"{base}: {ep.last_error}"
        return base

    def note_success(
        self,
        kind: Literal["search", "fetch"],
        latency_ms: float,
        credits_remaining: int | float | None = None,
        credits_used: int | float | None = None,
        *,
        url_count: int = 0,
    ) -> None:
        ep = self._endpoints[kind]
        ep.status = "ready"
        ep.cooldown_until = 0.0
        ep.consecutive_timeouts = 0
        self._sync_aggregate()
        self.last_latency_ms = round(float(latency_ms), 1)
        if credits_remaining is not None and not isinstance(credits_remaining, bool):
            self.last_credits_remaining = credits_remaining
        if credits_used is not None and not isinstance(credits_used, bool) and credits_used > 0:
            self.credits_used_session += credits_used
            if isinstance(self.credits_used_session, float) and self.credits_used_session.is_integer():
                self.credits_used_session = int(self.credits_used_session)
        if kind == "search":
            self.search_calls += 1
        else:
            self.fetch_calls += 1
            self.fetched_urls += max(0, int(url_count))

    def mark_cooldown(
        self,
        status: Literal["rate_limited", "degraded"],
        cooldown_sec: int,
        error: str,
        now: float | None = None,
        *,
        scope: Literal["all", "search", "fetch"] = "all",
    ) -> None:
        ts = time.monotonic() if now is None else now
        clean_err = error.strip()[:220]
        err_at = _utc_now_iso()
        targets: tuple[Literal["search", "fetch"], ...] = ("search", "fetch") if scope == "all" else (scope,)
        until = ts + max(1, cooldown_sec)
        for kind in targets:
            ep = self._endpoints[kind]
            ep.status = status
            ep.cooldown_until = until
            ep.last_error = clean_err
            ep.last_error_at = err_at
        self.last_error = clean_err
        self.last_error_at = err_at
        self._sync_aggregate()

    def note_error_no_cooldown(self, kind: Literal["search", "fetch"], error: str) -> None:
        clean_err = error.strip()[:220]
        err_at = _utc_now_iso()
        ep = self._endpoints[kind]
        ep.last_error = clean_err
        ep.last_error_at = err_at
        self.last_error = clean_err
        self.last_error_at = err_at

    def note_timeout(
        self,
        kind: Literal["search", "fetch"],
        error: str,
        now: float | None = None,
    ) -> bool:
        ts = time.monotonic() if now is None else now
        ep = self._endpoints[kind]
        if ep.last_timeout_mono > 0.0 and (ts - ep.last_timeout_mono) <= 60.0:
            ep.consecutive_timeouts += 1
        else:
            ep.consecutive_timeouts = 1
        ep.last_timeout_mono = ts
        if ep.consecutive_timeouts >= 2:
            self.mark_cooldown("degraded", keenable_error_cooldown(), error, now=ts, scope=kind)
            return True
        self.note_error_no_cooldown(kind, error)
        return False

    def note_fallback(self) -> None:
        self.fallback_count += 1

    def note_cooldown_skip(self) -> None:
        self.cooldown_skip_count += 1

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        auth_mode = keenable_auth_mode()
        if auth_mode == "disabled":
            return {
                "enabled": False,
                "auth_mode": "disabled",
                "status": "disabled",
                "cooldown_remaining_sec": 0,
                "credits_remaining": None,
                "credits_used_session": self.credits_used_session,
                "search_calls": self.search_calls,
                "fetch_calls": self.fetch_calls,
                "fetch_requests": self.fetch_calls,
                "fetched_urls": self.fetched_urls,
                "fallback_count": self.fallback_count,
                "cooldown_skip_count": self.cooldown_skip_count,
                "last_latency_ms": self.last_latency_ms,
                "last_error": self.last_error,
                "last_error_at": self.last_error_at,
            }
        ts = time.monotonic() if now is None else now
        self._refresh(ts)
        rem_cd = max(0, int(self.cooldown_until - ts)) if self.cooldown_until > ts else 0
        endpoints_snap: dict[str, dict[str, Any]] = {}
        for kind, ep in self._endpoints.items():
            ep_rem = max(0, int(ep.cooldown_until - ts)) if ep.cooldown_until > ts else 0
            endpoints_snap[kind] = {
                "status": ep.status,
                "cooldown_remaining_sec": ep_rem,
                "last_error": ep.last_error,
                "last_error_at": ep.last_error_at,
            }
        out: dict[str, Any] = {
            "enabled": True,
            "auth_mode": auth_mode,
            "status": self.status,
            "cooldown_remaining_sec": rem_cd,
            "credits_remaining": self.last_credits_remaining,
            "credits_used_session": self.credits_used_session,
            "search_calls": self.search_calls,
            "fetch_calls": self.fetch_calls,
            "fetch_requests": self.fetch_calls,
            "fetched_urls": self.fetched_urls,
            "fallback_count": self.fallback_count,
            "cooldown_skip_count": self.cooldown_skip_count,
            "last_latency_ms": self.last_latency_ms,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
            "endpoints": endpoints_snap,
        }
        if auth_mode == "keyless":
            out["credits_note"] = "keyless mode (no balance reported)"
        return out


keenable_state = KeenableState()


def tbs_to_published_after(tbs: str, *, now_utc: datetime | None = None) -> str:
    """Convert Google-style tbs recency filter into Keenable published_after timestamp/date."""
    clean = tbs.strip().lower()
    if not clean:
        return ""
    tokens = [tok.strip() for tok in clean.split(",") if tok.strip()]
    qdr_token = next((tok for tok in tokens if tok.startswith("qdr:")), "")
    if not qdr_token:
        return ""
    ref = now_utc or datetime.now(UTC)
    if qdr_token == "qdr:h":
        return (ref - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    days_map = {
        "qdr:d": 1,
        "qdr:w": 7,
        "qdr:m": 30,
        "qdr:y": 365,
    }
    days = days_map.get(qdr_token)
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
        return int(val) if isinstance(val, float) and val.is_integer() else val
    return None


def _extract_credits_used(usage: Any) -> int | float | None:
    if not isinstance(usage, dict):
        return None
    for key in ("credits", "credits_used"):
        val = usage.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return int(val) if isinstance(val, float) and val.is_integer() else val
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
    objective: str = "",
    snippet_max_length: int = 800,
    api_key: str = "",
) -> dict[str, Any]:
    """Execute a search request via Keenable /v1/search or /v1/search/public."""
    path = "/search" if api_key else "/search/public"
    headers = _auth_headers(api_key)
    payload: dict[str, Any] = {
        "query": query,
        "max_results": limit,
        "snippet_max_length": snippet_max_length,
        "disable_cards": True,
    }
    clean_objective = objective.strip()[:1000]
    if clean_objective:
        payload["objective"] = clean_objective
    published_after = tbs_to_published_after(tbs)
    if published_after:
        payload["published_after"] = published_after

    started = time.monotonic()
    try:
        resp = await client.post(path, json=payload, headers=headers)

        latency_ms = (time.monotonic() - started) * 1000.0
        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp, keenable_ratelimit_cooldown())
            err_msg = f"HTTP 429 {resp.text[:160].strip()}".strip()
            keenable_state.mark_cooldown("rate_limited", retry_after, err_msg, scope="all")
            return {
                "ok": False,
                "status_code": 429,
                "error": format_http_error(
                    "Keenable", httpx.HTTPStatusError("HTTP 429", request=resp.request, response=resp)
                ),
            }

        if resp.status_code in {401, 403}:
            err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
            keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_msg, scope="all")
            return {
                "ok": False,
                "status_code": resp.status_code,
                "error": format_http_error(
                    "Keenable", httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
                ),
            }

        if resp.status_code >= 500:
            err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
            keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_msg, scope="search")
            return {
                "ok": False,
                "status_code": resp.status_code,
                "error": format_http_error(
                    "Keenable", httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
                ),
            }

        if resp.status_code >= 400:
            err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
            keenable_state.note_error_no_cooldown("search", err_msg)
            return {
                "ok": False,
                "status_code": resp.status_code,
                "error": format_http_error(
                    "Keenable", httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
                ),
            }

        body = resp.json() if resp.content else {}
    except httpx.TimeoutException as exc:
        err_str = format_http_error("Keenable", exc)
        keenable_state.note_timeout("search", err_str)
        return {"ok": False, "status_code": None, "timed_out": True, "error": err_str}
    except httpx.RequestError as exc:
        err_str = format_http_error("Keenable", exc)
        keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_str, scope="search")
        return {"ok": False, "status_code": None, "error": err_str}
    except Exception as exc:
        err_str = format_http_error("Keenable", exc)
        keenable_state.note_error_no_cooldown("search", err_str)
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
    keenable_state.note_success(
        "search",
        latency_ms,
        _extract_credits_remaining(usage),
        _extract_credits_used(usage),
    )
    return {"ok": True, "results": normalized, "usage": usage}


async def keenable_fetch(
    client: httpx.AsyncClient,
    *,
    urls: list[str],
    max_chars: int | None = None,
    api_key: str = "",
    timeout_override: float | None = None,
) -> dict[str, Any]:
    """Fetch one or more URLs via Keenable /v1/fetch (chunks <= 20) or /v1/fetch/public (chunks <= 10)."""
    if not urls:
        return {"ok": True, "items": {}, "usage": {}}

    path = "/fetch" if api_key else "/fetch/public"
    headers = _auth_headers(api_key)
    chunk_size = 20 if api_key else 10
    items_map: dict[str, dict[str, Any]] = {}
    last_usage: dict[str, Any] = {}

    for start in range(0, len(urls), chunk_size):
        chunk = urls[start : start + chunk_size]
        payload: dict[str, Any] = {"urls": chunk}
        if max_chars is not None and max_chars > 0:
            payload["content"] = {"max_chars": int(max_chars)}

        post_kwargs: dict[str, Any] = {"json": payload, "headers": headers}
        if timeout_override is not None and timeout_override > 0:
            post_kwargs["timeout"] = float(timeout_override)

        started = time.monotonic()
        try:
            resp = await client.post(path, **post_kwargs)
            latency_ms = (time.monotonic() - started) * 1000.0
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp, keenable_ratelimit_cooldown())
                err_msg = f"HTTP 429 {resp.text[:160].strip()}".strip()
                keenable_state.mark_cooldown("rate_limited", retry_after, err_msg, scope="all")
                return {
                    "ok": False,
                    "status_code": 429,
                    "error": format_http_error(
                        "Keenable", httpx.HTTPStatusError("HTTP 429", request=resp.request, response=resp)
                    ),
                }

            if resp.status_code in {401, 403}:
                err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
                keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_msg, scope="all")
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": format_http_error(
                        "Keenable",
                        httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp),
                    ),
                }

            if resp.status_code >= 500:
                err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
                keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_msg, scope="fetch")
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": format_http_error(
                        "Keenable",
                        httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp),
                    ),
                }

            if resp.status_code >= 400:
                err_msg = f"HTTP {resp.status_code} {resp.text[:160].strip()}".strip()
                keenable_state.note_error_no_cooldown("fetch", err_msg)
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": format_http_error(
                        "Keenable",
                        httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp),
                    ),
                }

            body = resp.json() if resp.content else {}
        except httpx.TimeoutException as exc:
            err_str = format_http_error("Keenable", exc)
            keenable_state.note_timeout("fetch", err_str)
            return {"ok": False, "status_code": None, "timed_out": True, "error": err_str}
        except httpx.RequestError as exc:
            err_str = format_http_error("Keenable", exc)
            keenable_state.mark_cooldown("degraded", keenable_error_cooldown(), err_str, scope="fetch")
            return {"ok": False, "status_code": None, "error": err_str}
        except Exception as exc:
            err_str = format_http_error("Keenable", exc)
            keenable_state.note_error_no_cooldown("fetch", err_str)
            return {"ok": False, "status_code": None, "error": err_str}

        top_usage = body.get("usage") if isinstance(body, dict) and isinstance(body.get("usage"), dict) else {}
        if top_usage:
            last_usage = top_usage
        chunk_remaining = _extract_credits_remaining(top_usage)
        top_credits_used = _extract_credits_used(top_usage)
        item_credits_sum: int | float = 0
        saw_item_credits = False

        chunk_fetched_urls = 0
        raw_results = body.get("results") if isinstance(body, dict) else None
        if isinstance(raw_results, list):
            exact_chunk = {u.strip(): u.strip() for u in chunk if u.strip()}
            norm_chunk: dict[str, str] = {}
            for u in chunk:
                cu = u.strip()
                if cu:
                    norm_chunk.setdefault(normalize_cache_url(cu), cu)
            can_use_positional = len(raw_results) == len(chunk)

            for idx, entry in enumerate(raw_results):
                if not isinstance(entry, dict):
                    continue
                entry_usage = entry.get("usage") if isinstance(entry.get("usage"), dict) else None
                if entry_usage:
                    last_usage = entry_usage
                    entry_rem = _extract_credits_remaining(entry_usage)
                    if entry_rem is not None:
                        chunk_remaining = entry_rem if chunk_remaining is None else min(chunk_remaining, entry_rem)
                    entry_used = _extract_credits_used(entry_usage)
                    if entry_used is not None:
                        item_credits_sum += entry_used
                        saw_item_credits = True

                returned_url = str(entry.get("url") or "").strip()
                target_url = ""
                if returned_url in exact_chunk:
                    target_url = exact_chunk[returned_url]
                elif returned_url:
                    norm_ret = normalize_cache_url(returned_url)
                    if norm_ret in norm_chunk:
                        target_url = norm_chunk[norm_ret]
                if not target_url and can_use_positional and idx < len(chunk):
                    pos_url = chunk[idx].strip()
                    if pos_url and pos_url not in items_map:
                        target_url = pos_url
                if not target_url:
                    target_url = returned_url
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
                    "final_url": returned_url or target_url,
                    "title": str(entry.get("title") or "").strip(),
                    "markdown": str(entry.get("content") or entry.get("markdown") or ""),
                    "author": entry.get("author"),
                    "truncated": bool(entry.get("truncated", False)),
                    "total_chars": entry.get("total_chars"),
                    "error": err_text,
                }
                if not err_text:
                    chunk_fetched_urls += 1

        resolved_credits_used = item_credits_sum if saw_item_credits else top_credits_used
        keenable_state.note_success(
            "fetch",
            latency_ms,
            chunk_remaining,
            resolved_credits_used,
            url_count=chunk_fetched_urls,
        )

    return {"ok": True, "items": items_map, "usage": last_usage}
