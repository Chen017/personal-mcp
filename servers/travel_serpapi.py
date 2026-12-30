from __future__ import annotations

import asyncio
import base64
import calendar
import hashlib
import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlparse, urlunparse

import httpx
import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.server.transforms.search.base import serialize_tools_for_output_markdown
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from common.guard import record_call_telemetry
from common.mcp_runtime import (
    LoopClientPool,
    create_mcp_http_app,
    get_git_short_sha,
    is_truthy_query_param,
)
from common.serpapi_pool import (
    _classify_serpapi_error_text,
    _classify_serpapi_http_status,
    _mask_api_key,
    _parse_retry_after_seconds,
    _parse_serpapi_api_keys,
    _redact_serpapi_secrets,
    _serpapi_exhausted_cooldown,
    _serpapi_ratelimit_cooldown,
    _SerpApiKeyPool,
)
from common.utils import AnnotatedBM25SearchTransform, format_http_error, truncate_text

load_dotenv()

READ_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

PINNED_TOOLS = [
    "flights_search",
    "flights_get_return_flights",
    "flights_get_booking_options",
    "hotels_search",
    "hotels_get_property_details",
]

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_NO_RESULTS_PATTERNS = (
    "hasn't returned any results",
    "has not returned any results",
    "didn't return any results",
    "did not return any results",
    "no results found",
    "no flights found",
    "no hotels found",
    "no properties found",
)

_REDUNDANT_EXT_RE = re.compile(
    r"(?i)(?:legroom|腿部空间|腿距|carbon emissions|碳排放)",
)

_CABIN_MAP: dict[str, int] = {
    "economy": 1,
    "premium_economy": 2,
    "business": 3,
    "first": 4,
}

_STOPS_MAP: dict[str, int] = {
    "any": 0,
    "nonstop": 1,
    "one_stop": 2,
    "two_stops": 3,
}

_FLIGHT_SORT_MAP: dict[str, int] = {
    "top": 1,
    "price": 2,
    "departure_time": 3,
    "arrival_time": 4,
    "duration": 5,
    "emissions": 6,
}

_HOTEL_SORT_MAP: dict[str, int | None] = {
    "relevance": None,
    "lowest_price": 3,
    "highest_rating": 8,
    "most_reviewed": 13,
}

_HOTEL_RATING_MAP: dict[str, int | None] = {
    "any": None,
    "3.5": 7,
    "4.0": 8,
    "4.5": 9,
}

_HOTEL_REVIEW_SORT_MAP: dict[str, int] = {
    "most_helpful": 1,
    "most_recent": 2,
    "highest_score": 3,
    "lowest_score": 4,
}

_PAID_BREAKFAST_INDICATORS = ("($)", "paid", "fee", "extra charge", "surcharge")

_TRACKING_QUERY_PARAMS = frozenset(
    {
        "gclid",
        "fbclid",
        "gad_source",
        "gad_campaignid",
        "gbraid",
        "wbraid",
        "msclkid",
        "dclid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "_ga",
        "_gl",
    }
)

_NOISY_SERPAPI_KEYS = frozenset(
    {
        "serpapi_link",
        "serpapi_scholar_link",
        "serpapi_related_pages_link",
        "serpapi_cite_link",
        "cached_page_link",
    }
)


def _api_base_url() -> str:
    return os.getenv("SERPAPI_API_BASE_URL", "https://serpapi.com").strip().rstrip("/") or "https://serpapi.com"


def _serpapi_api_key() -> str:
    keys = _parse_serpapi_api_keys()
    return keys[0] if keys else ""


def _serpapi_reset_day() -> int | None:
    raw = os.getenv("SERPAPI_RESET_DAY", "").strip()
    if not raw:
        return None
    try:
        day = int(raw)
    except ValueError:
        return None
    return day if 1 <= day <= 31 else None


def _next_monthly_reset_date(reset_day: int, today: date | None = None) -> str:
    ref = today or date.today()
    last_this_month = calendar.monthrange(ref.year, ref.month)[1]
    this_month_target = date(ref.year, ref.month, min(reset_day, last_this_month))
    if this_month_target > ref:
        return this_month_target.isoformat()
    next_year = ref.year + (1 if ref.month == 12 else 0)
    next_month = 1 if ref.month == 12 else ref.month + 1
    last_next_month = calendar.monthrange(next_year, next_month)[1]
    return date(next_year, next_month, min(reset_day, last_next_month)).isoformat()


def _default_currency() -> str:
    return (os.getenv("TRAVEL_DEFAULT_CURRENCY", "CNY") or "CNY").strip().upper() or "CNY"


def _default_gl() -> str:
    return (os.getenv("TRAVEL_DEFAULT_GL", "cn") or "cn").strip().lower() or "cn"


def _default_hl() -> str:
    return (os.getenv("TRAVEL_DEFAULT_HL", "zh-cn") or "zh-cn").strip().lower() or "zh-cn"


def _cache_ttl_seconds() -> int:
    try:
        return max(0, int(os.getenv("TRAVEL_CACHE_TTL_SECONDS", "1800")))
    except ValueError:
        return 1800


def _cache_max_entries() -> int:
    try:
        return max(1, int(os.getenv("TRAVEL_CACHE_MAX_ENTRIES", "64")))
    except ValueError:
        return 64


def _token_ttl_seconds() -> int:
    try:
        return max(60, int(os.getenv("TRAVEL_TOKEN_TTL_SECONDS", "14400")))
    except ValueError:
        return 14400


def _resolve_currency(currency: str | None) -> str:
    cleaned = (currency or "").strip().upper()
    return cleaned or _default_currency()


def _resolve_gl(gl: str | None) -> str:
    cleaned = (gl or "").strip().lower()
    return cleaned or _default_gl()


def _resolve_hl(hl: str | None) -> str:
    cleaned = (hl or "").strip().lower()
    return cleaned or _default_hl()


def _build_server_instructions() -> str:
    return """
Travel & Scholar SerpApi MCP server (机票酒店比价、弹性目的地探索与 Google Scholar 学术检索):
Pinned read-only tools (all support per-call `gl` and `currency` overrides): `flights_search`, `flights_get_return_flights`, `flights_get_booking_options`, `hotels_search`, `hotels_get_property_details`.

Key notes:
- `flights_search` / `flights_get_return_flights` return short handles (`bt_...`, `dt_...`) that auto-inherit route, dates, cabin, `gl`, `currency`, and `hl`.
- Cross-city multi-airport queries (e.g. `CAN,SZX,HKG`) may crowd out pricier hubs and return `price_insights: null`; same-city codes (`PVG,SHA`) preserve `price_insights`.

Hidden tools (pass ENGLISH keywords to `search_tools`, then `call_tool`):
- Flights: flexible date-range airfare price calendar (`flights_price_calendar`).
- Hotels: flexible daily price calendar (`hotels_price_calendar`), paginated guest reviews (`hotels_get_reviews`).
- Specialized SerpApi engines: `google_scholar` / `google_scholar_author` / `google_scholar_cite`, `google_travel_explore`, `google_maps`, `google_events` (`serpapi_raw_search`; pass `json_restrictor` in `params` to slim payloads).
- Quota & cache diagnostics: `serpapi_check_account`.
""".strip()


SERVER_INSTRUCTIONS = _build_server_instructions()

mcp = FastMCP(
    name="Travel & Scholar",
    instructions=SERVER_INSTRUCTIONS,
    transforms=[
        AnnotatedBM25SearchTransform(
            max_results=6,
            always_visible=PINNED_TOOLS,
            search_tool_name="search_tools",
            call_tool_name="call_tool",
            search_result_serializer=serialize_tools_for_output_markdown,
        )
    ],
)

_loop_clients = LoopClientPool()
_test_transport: httpx.AsyncBaseTransport | None = None
_SERVER_START_MONO = time.monotonic()
_account_status_cache: tuple[float, dict[str, Any]] | None = None


class _TravelLRUCache:
    """In-memory LRU + TTL cache with single-flight deduplication for SerpApi queries."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._in_flight: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self.hits: int = 0
        self.misses: int = 0

    def clear(self) -> None:
        self._entries.clear()
        self._in_flight.clear()
        self.hits = 0
        self.misses = 0

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._entries.items() if exp <= now]
        for k in expired:
            self._entries.pop(k, None)

    def get(self, key: str) -> dict[str, Any] | None:
        ttl = _cache_ttl_seconds()
        if ttl <= 0:
            return None
        now = time.monotonic()
        self._evict_expired(now)
        item = self._entries.get(key)
        if item is None:
            return None
        exp, payload = item
        if exp <= now:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        self.hits += 1
        return payload

    def set(self, key: str, payload: dict[str, Any]) -> None:
        ttl = _cache_ttl_seconds()
        if ttl <= 0:
            return
        max_entries = _cache_max_entries()
        now = time.monotonic()
        self._evict_expired(now)
        self._entries[key] = (now + ttl, payload)
        self._entries.move_to_end(key)
        while len(self._entries) > max_entries:
            self._entries.popitem(last=False)

    def stats(self) -> dict[str, Any]:
        now = time.monotonic()
        self._evict_expired(now)
        total = self.hits + self.misses
        hit_rate = round(self.hits / total, 4) if total > 0 else 0.0
        return {
            "entries": len(self._entries),
            "max_entries": _cache_max_entries(),
            "ttl_seconds": _cache_ttl_seconds(),
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": hit_rate,
        }


class _TokenContextStore:
    """In-memory LRU + TTL registry mapping compact handles (bt_.../dt_...) to raw SerpApi tokens + query context."""

    def __init__(self, max_entries: int = 512, ttl_seconds: int | None = None) -> None:
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._entries: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def _effective_ttl(self) -> int:
        return self._ttl_seconds if self._ttl_seconds is not None else _token_ttl_seconds()

    def clear(self) -> None:
        self._entries.clear()

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._entries.items() if exp <= now]
        for k in expired:
            self._entries.pop(k, None)

    def register(self, prefix: str, raw_token: str, context: dict[str, Any]) -> str:
        now = time.monotonic()
        self._evict_expired(now)
        digest = hashlib.sha256(
            f"{prefix}:{raw_token}:{context.get('departure_id', '')}:{context.get('arrival_id', '')}:{context.get('outbound_date', '')}:{context.get('return_date', '')}:{context.get('currency', '')}:{context.get('gl', '')}:{context.get('hl', '')}".encode()
        ).hexdigest()[:8]
        handle = f"{prefix}_{digest}"
        self._entries[handle] = (now + self._effective_ttl(), {"token": raw_token, **context})
        self._entries.move_to_end(handle)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return handle

    def resolve(self, handle_or_token: str) -> dict[str, Any] | None:
        now = time.monotonic()
        self._evict_expired(now)
        item = self._entries.get(handle_or_token)
        if item is None:
            return None
        exp, payload = item
        if exp <= now:
            self._entries.pop(handle_or_token, None)
            return None
        self._entries.move_to_end(handle_or_token)
        return dict(payload)


@dataclass
class _SerpApiBurstEntry:
    tool: str
    searches_used: int
    cached: bool


class _SerpApiBurstLedger:
    """In-memory per-turn SerpApi burst tracker (no daily counter or disk persistence)."""

    def __init__(self) -> None:
        self._seq = 0
        self._last_ts = 0.0
        self._entries: list[_SerpApiBurstEntry] = []

    def reset(self) -> None:
        self._seq = 0
        self._last_ts = 0.0
        self._entries = []

    def _gap_seconds(self) -> float:
        raw = os.getenv("SERPAPI_BURST_GAP_SECONDS", "90").strip()
        try:
            return max(5.0, float(raw))
        except ValueError:
            return 90.0

    def record(
        self,
        *,
        tool: str,
        cached: bool,
        started_at: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.monotonic() if now is None else now
        effective_start = ts if started_at is None else min(ts, started_at)
        if self._entries and (effective_start - self._last_ts) > self._gap_seconds():
            self._seq = 0
            self._entries = []
        self._last_ts = max(self._last_ts, ts) if self._entries else ts
        self._seq += 1

        used = 0 if cached else 1
        self._entries.append(_SerpApiBurstEntry(tool=tool, searches_used=used, cached=cached))

        total_searches = sum(e.searches_used for e in self._entries)
        cached_calls = sum(1 for e in self._entries if e.cached)
        billed_counts: OrderedDict[str, int] = OrderedDict()
        for e in self._entries:
            if not e.cached and e.searches_used > 0:
                billed_counts[e.tool] = billed_counts.get(e.tool, 0) + e.searches_used

        parts = [f"{t} ×{cnt}: {cnt}" if cnt > 1 else f"{t}: {cnt}" for t, cnt in billed_counts.items()]
        summary: dict[str, Any] = {
            "burst_seq": self._seq,
            "burst_total_searches": total_searches,
            "burst_breakdown": ", ".join(parts),
        }
        if cached_calls > 0:
            summary["burst_cached_calls"] = cached_calls
        return summary


_cache = _TravelLRUCache()
_token_store = _TokenContextStore()
_serpapi_burst_ledger = _SerpApiBurstLedger()
_serpapi_pool = _SerpApiKeyPool()


class _SerpApiPoolError(RuntimeError):
    """Internal sentinel for already-formatted SerpApi key-pool failover errors."""


def reset_serpapi_key_pool() -> None:
    """Reset in-memory SerpApi key pool state, cooldowns, and cached account snapshot."""
    global _account_status_cache
    _account_status_cache = None
    _serpapi_pool.reset()


def _attach_serpapi_usage(
    payload: dict[str, Any],
    *,
    tool: str,
    cached: bool,
    started_at: float | None = None,
) -> dict[str, Any]:
    _serpapi_burst_ledger.record(
        tool=tool,
        cached=cached,
        started_at=started_at,
    )
    record_call_telemetry(provider="serpapi", cache_hit=cached)
    out = dict(payload)
    out["provider"] = "cache" if cached else "serpapi"
    if cached:
        out["upstream_provider"] = "serpapi"
    return out


def set_test_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Test helper to inject a mock httpx transport and clear caches."""
    global _test_transport
    _test_transport = transport
    _loop_clients.clear()
    _cache.clear()
    _token_store.clear()
    _serpapi_burst_ledger.reset()
    reset_serpapi_key_pool()


_get_git_short_sha = get_git_short_sha


def _get_http_client() -> httpx.AsyncClient:
    base_url = _api_base_url()
    return _loop_clients.get_or_create(
        "serpapi",
        f"{base_url}|{id(_test_transport)}",
        lambda: httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(30.0, connect=10.0),
            transport=_test_transport,
            headers={"Accept": "application/json", "User-Agent": "Personal-MCP-Travel/1.0"},
        ),
    )


async def _close_loop_clients(loop: asyncio.AbstractEventLoop | None = None) -> None:
    await _loop_clients.aclose(loop)


def _parse_iso_date(raw: str, field_name: str) -> tuple[date | None, str | None]:
    cleaned = (raw or "").strip()
    if not _DATE_RE.match(cleaned):
        return None, f"Invalid {field_name} '{raw}': expected YYYY-MM-DD."
    try:
        return date.fromisoformat(cleaned), None
    except ValueError:
        return None, f"Invalid calendar date for {field_name} '{raw}'."


def _is_no_results_error(msg: str) -> bool:
    low = msg.lower()
    return any(pat in low for pat in _NO_RESULTS_PATTERNS)


def _decode_booking_token_context(raw_token: str) -> dict[str, Any]:
    """Best-effort base64 decode of a raw Google Flights booking_token to recover route/date context."""
    tok = raw_token.strip()
    if not tok or tok.startswith(("bt_", "dt_")):
        return {}
    try:
        padded = tok + ("=" * ((4 - len(tok) % 4) % 4))
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="ignore")
        parsed = json.loads(decoded)
    except Exception:
        return {}

    legs: list[tuple[str, str, str]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            if (
                len(node) >= 3
                and isinstance(node[0], str)
                and isinstance(node[1], str)
                and isinstance(node[2], str)
                and _DATE_RE.match(node[1])
                and 3 <= len(node[0]) <= 4
                and 3 <= len(node[2]) <= 4
            ):
                legs.append((node[0].upper(), node[1], node[2].upper()))
                return
            for item in node:
                _walk(item)

    _walk(parsed)
    if not legs:
        return {}

    out_dep, out_date, out_arr = legs[0]
    ctx: dict[str, Any] = {
        "departure_id": out_dep,
        "arrival_id": out_arr,
        "outbound_date": out_date,
        "trip_type": 2,
    }
    if len(legs) >= 2:
        # Check whether the last leg returns to the origin (round-trip) vs connecting segment (one-way)
        last_dep, last_date, last_arr = legs[-1]
        if last_arr == out_dep and last_date >= out_date:
            # Find the first leg of the return slice (typically departing from arrival or on a later date)
            ret_date = last_date
            for l_dep, l_date, _ in legs[1:]:
                if l_dep == out_arr or l_date > out_date:
                    ret_date = l_date
                    break
            ctx["return_date"] = ret_date
            ctx["trip_type"] = 1
        else:
            ctx["arrival_id"] = last_arr
    return ctx


def _normalize_query_params(params: dict[str, Any]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            if v:
                normalized[k] = "true"
            continue
        s = str(v).strip()
        if s == "":
            continue
        normalized[k] = s
    return normalized


def _make_cache_key(endpoint: str, params: dict[str, str]) -> str:
    sorted_items = sorted((k, v) for k, v in params.items() if k != "api_key")
    return json.dumps([endpoint, sorted_items], ensure_ascii=False, separators=(",", ":"))


def _is_upstream_serpapi_cached(payload: dict[str, Any], req_started_utc: float) -> bool:
    meta = payload.get("search_metadata")
    if not isinstance(meta, dict):
        return False
    if str(meta.get("status") or "").strip().lower() == "cached":
        return True
    if meta.get("cached") is True:
        return True
    created_raw = meta.get("created_at")
    if isinstance(created_raw, str) and created_raw.strip():
        cleaned = created_raw.strip()
        for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                dt = datetime.strptime(cleaned, fmt).replace(tzinfo=UTC)
                if (req_started_utc - dt.timestamp()) > 10.0:
                    return True
                break
            except ValueError:
                continue
    return False


async def _serpapi_search(
    engine: str,
    params: dict[str, Any],
    *,
    use_cache: bool = True,
) -> tuple[dict[str, Any] | None, bool, str | None]:
    """Execute a SerpApi /search.json call with sticky multi-key failover, LRU+TTL cache, and single-flight dedup."""
    slots = _serpapi_pool.sync()
    if not slots:
        return None, False, "SERPAPI_API_KEY / SERPAPI_API_KEYS is not configured in .env."

    req_params = _normalize_query_params({**params, "engine": engine})
    req_params.pop("api_key", None)
    req_params.pop("no_cache", None)

    cache_key = _make_cache_key("/search.json", req_params)

    if use_cache:
        cached = _cache.get(cache_key)
        if cached is not None:
            return cached, True, None

    existing_task = _cache._in_flight.get(cache_key)
    if existing_task is not None:
        try:
            data = await asyncio.shield(existing_task)
            if use_cache:
                _cache.hits += 1
            return data, True, None
        except _SerpApiPoolError as exc:
            return None, False, str(exc)
        except Exception as exc:
            return None, False, _redact_serpapi_secrets(format_http_error("SerpApi", exc), [s.api_key for s in slots])

    req_started_utc = time.time()

    async def _do_fetch() -> dict[str, Any]:
        client = _get_http_client()
        now = time.monotonic()
        candidates = _serpapi_pool.available_indices(now)
        if not candidates:
            raise _SerpApiPoolError(_serpapi_pool.format_unavailable_error(now))

        all_keys = [s.api_key for s in slots]
        last_single_error: str | None = None

        for idx in candidates:
            slot_key = slots[idx].api_key
            query = {**req_params, "api_key": slot_key}
            resp = await client.get("/search.json", params=query)
            code = resp.status_code
            short_detail = resp.text[:200].strip()
            http_failover = _classify_serpapi_http_status(code, short_detail)
            if http_failover is not None:
                attempt_now = time.monotonic()
                cd = (
                    _parse_retry_after_seconds(resp, _serpapi_ratelimit_cooldown())
                    if http_failover == "rate_limited"
                    else _serpapi_exhausted_cooldown()
                )
                _serpapi_pool.mark_status(
                    idx,
                    http_failover,
                    cooldown_sec=cd,
                    error=f"HTTP {code} {short_detail}".strip(),
                    now=attempt_now,
                )
                last_single_error = _redact_serpapi_secrets(
                    format_http_error(
                        "SerpApi",
                        httpx.HTTPStatusError(f"HTTP {code}", request=resp.request, response=resp),
                    ),
                    all_keys,
                )
                continue

            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError("Unexpected non-object JSON response from SerpApi.")
            if payload.get("error"):
                err_msg = str(payload["error"])
                if _is_no_results_error(err_msg):
                    _serpapi_pool.note_success(idx)
                    return {"_no_results": True, "_message": err_msg}
                text_failover = _classify_serpapi_error_text(err_msg)
                if text_failover is not None:
                    attempt_now = time.monotonic()
                    cd = (
                        _serpapi_ratelimit_cooldown()
                        if text_failover == "rate_limited"
                        else _serpapi_exhausted_cooldown()
                    )
                    _serpapi_pool.mark_status(
                        idx,
                        text_failover,
                        cooldown_sec=cd,
                        error=err_msg[:200].strip(),
                        now=attempt_now,
                    )
                    last_single_error = _redact_serpapi_secrets(err_msg, all_keys)
                    continue
                raise ValueError(err_msg)

            _serpapi_pool.note_success(idx)
            return payload

        if len(slots) == 1 and last_single_error:
            raise _SerpApiPoolError(last_single_error)
        raise _SerpApiPoolError(_serpapi_pool.format_unavailable_error())

    task = asyncio.create_task(_do_fetch())
    _cache._in_flight[cache_key] = task

    def _cleanup(done: asyncio.Task[dict[str, Any]]) -> None:
        if _cache._in_flight.get(cache_key) is done:
            _cache._in_flight.pop(cache_key, None)

    task.add_done_callback(_cleanup)

    try:
        data = await asyncio.shield(task)
    except _SerpApiPoolError as exc:
        return None, False, str(exc)
    except Exception as exc:
        return None, False, _redact_serpapi_secrets(format_http_error("SerpApi", exc), [s.api_key for s in slots])

    if use_cache:
        _cache.misses += 1
        _cache.set(cache_key, data)
    upstream_cached = _is_upstream_serpapi_cached(data, req_started_utc)
    return data, upstream_cached, None


async def _probe_serpapi_pool_state() -> tuple[list[dict[str, Any]], bool]:
    slots = _serpapi_pool.sync()
    if not slots:
        return [], False

    _serpapi_pool.refresh_cooldowns(time.monotonic())
    all_keys = [s.api_key for s in slots]

    async def _probe_slot(idx: int) -> tuple[dict[str, Any], bool]:
        slot = slots[idx]
        now = time.monotonic()
        try:
            client = _get_http_client()
            resp = await client.get("/account.json", params={"api_key": slot.api_key})
            code = resp.status_code
            short_detail = resp.text[:160].strip()
            http_failover = _classify_serpapi_http_status(code, short_detail)
            if http_failover is not None:
                cd = (
                    _parse_retry_after_seconds(resp, _serpapi_ratelimit_cooldown())
                    if http_failover == "rate_limited"
                    else _serpapi_exhausted_cooldown()
                )
                _serpapi_pool.mark_status(
                    idx,
                    http_failover,
                    cooldown_sec=cd,
                    error=f"HTTP {code} {short_detail}".strip(),
                    now=now,
                )
            resp.raise_for_status()
            raw = resp.json() if resp.content else {}
            if not isinstance(raw, dict):
                raise ValueError("Unexpected account response.")
            if raw.get("error"):
                err_msg = str(raw["error"])
                text_failover = _classify_serpapi_error_text(err_msg)
                if text_failover is not None:
                    cd = (
                        _serpapi_ratelimit_cooldown()
                        if text_failover == "rate_limited"
                        else _serpapi_exhausted_cooldown()
                    )
                    _serpapi_pool.mark_status(idx, text_failover, cooldown_sec=cd, error=err_msg[:160].strip(), now=now)
                raise ValueError(err_msg)

            total_left = raw.get("total_searches_left")
            if isinstance(total_left, (int, float)) and not isinstance(total_left, bool):
                if total_left > 0 and slot.status in {"exhausted", "invalid"}:
                    _serpapi_pool.note_success(idx)
                elif total_left <= 0 and slot.status == "active":
                    _serpapi_pool.mark_status(
                        idx,
                        "exhausted",
                        cooldown_sec=_serpapi_exhausted_cooldown(),
                        error="total_searches_left=0",
                        now=now,
                    )

            raw_renewal = raw.get("plan_renewal_date")
            plan_renewal_date = raw_renewal.strip() if isinstance(raw_renewal, str) and raw_renewal.strip() else None
            reset_source: str | None = "api" if plan_renewal_date else None
            if not plan_renewal_date:
                cfg_day = _serpapi_reset_day()
                if cfg_day is not None:
                    plan_renewal_date = _next_monthly_reset_date(cfg_day)
                    reset_source = "configured"

            rem_cd = max(0, int(slot.cooldown_until - now)) if slot.cooldown_until > now else 0
            entry: dict[str, Any] = {
                "slot": idx + 1,
                "key_hint": _mask_api_key(slot.api_key),
                "status": slot.status,
                "cooldown_remaining_sec": rem_cd,
                "account_status": raw.get("account_status", ""),
                "plan_name": raw.get("plan_name", ""),
                "plan_renewal_date": plan_renewal_date,
                "reset_source": reset_source,
                "searches_per_month": raw.get("searches_per_month"),
                "this_month_usage": raw.get("this_month_usage"),
                "extra_credits": raw.get("extra_credits"),
                "total_searches_left": total_left,
                "account_rate_limit_per_hour": raw.get("account_rate_limit_per_hour"),
                "this_hour_searches": raw.get("this_hour_searches"),
            }
            return entry, True
        except Exception as exc:
            rem_cd = max(0, int(slot.cooldown_until - now)) if slot.cooldown_until > now else 0
            return {
                "slot": idx + 1,
                "key_hint": _mask_api_key(slot.api_key),
                "status": slot.status,
                "cooldown_remaining_sec": rem_cd,
                "error": _redact_serpapi_secrets(format_http_error("SerpApi", exc), all_keys),
            }, False

    prev_active = _serpapi_pool.active_index
    probed = await asyncio.gather(*(_probe_slot(i) for i in range(len(slots))))
    if 0 <= prev_active < len(slots) and slots[prev_active].status == "active":
        _serpapi_pool.active_index = prev_active
    else:
        for offset in range(len(slots)):
            cand = (prev_active + offset) % len(slots)
            if slots[cand].status == "active":
                _serpapi_pool.active_index = cand
                break

    entries: list[dict[str, Any]] = []
    any_succeeded = False
    for idx, (entry, ok) in enumerate(probed):
        entry["is_active"] = idx == _serpapi_pool.active_index
        entries.append(entry)
        if ok:
            any_succeeded = True

    return entries, any_succeeded


def _sum_numeric_field(entries: list[dict[str, Any]], key: str, *, clamp_zero: bool = False) -> int | None:
    total = 0
    found = False
    for entry in entries:
        if entry.get("error"):
            continue
        val = entry.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            found = True
            num = int(val)
            total += max(0, num) if clamp_zero else num
    return total if found else None


async def _fetch_serpapi_account() -> dict[str, Any]:
    slots = _serpapi_pool.sync()
    if not slots:
        return {
            "configured": False,
            "ok": False,
            "active_slot": 0,
            "total_accounts": 0,
            "accounts": [],
            "error": "SERPAPI_API_KEY / SERPAPI_API_KEYS is not configured.",
        }

    entries, any_succeeded = await _probe_serpapi_pool_state()
    if not any_succeeded:
        first_err = next((str(e.get("error") or "") for e in entries if e.get("error")), "")
        return {
            "configured": True,
            "ok": False,
            "active_slot": _serpapi_pool.active_index + 1,
            "total_accounts": len(slots),
            "accounts": entries,
            "error": first_err or "Unable to fetch SerpApi account status.",
        }

    primary = next((e for e in entries if e.get("is_active") and not e.get("error")), None)
    if primary is None:
        primary = next((e for e in entries if not e.get("error")), {})

    return {
        "configured": True,
        "ok": True,
        "active_slot": _serpapi_pool.active_index + 1,
        "total_accounts": len(slots),
        "accounts": entries,
        "account_status": primary.get("account_status", ""),
        "plan_name": primary.get("plan_name", ""),
        "plan_renewal_date": primary.get("plan_renewal_date"),
        "reset_source": primary.get("reset_source"),
        "searches_per_month": _sum_numeric_field(entries, "searches_per_month"),
        "this_month_usage": _sum_numeric_field(entries, "this_month_usage"),
        "extra_credits": _sum_numeric_field(entries, "extra_credits"),
        "total_searches_left": _sum_numeric_field(entries, "total_searches_left", clamp_zero=True),
        "account_rate_limit_per_hour": _sum_numeric_field(entries, "account_rate_limit_per_hour"),
        "this_hour_searches": _sum_numeric_field(entries, "this_hour_searches"),
        "error": "",
    }


async def _get_cached_serpapi_account(refresh: bool = False) -> dict[str, Any]:
    global _account_status_cache
    now_mono = time.monotonic()
    if not refresh and _account_status_cache is not None:
        cached_at, cached_val = _account_status_cache
        if (now_mono - cached_at) < 300.0:
            return cached_val
    result = await _fetch_serpapi_account()
    _account_status_cache = (now_mono, result)
    return result


# ---------------------------------------------------------------------------
# Response Slimmers
# ---------------------------------------------------------------------------


def _filter_extensions(raw_ext: Any, limit: int = 6) -> list[str]:
    if not isinstance(raw_ext, list):
        return []
    out: list[str] = []
    for item in raw_ext:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or _REDUNDANT_EXT_RE.search(cleaned):
            continue
        if cleaned not in out:
            out.append(cleaned)
        if len(out) >= limit:
            break
    return out


def _slim_flight_leg(leg: dict[str, Any]) -> dict[str, Any]:
    raw_dep = leg.get("departure_airport")
    dep: dict[str, Any] = raw_dep if isinstance(raw_dep, dict) else {}
    raw_arr = leg.get("arrival_airport")
    arr: dict[str, Any] = raw_arr if isinstance(raw_arr, dict) else {}
    out: dict[str, Any] = {
        "departure_airport": {
            "id": dep.get("id", ""),
            "name": dep.get("name", ""),
            "time": dep.get("time", ""),
        },
        "arrival_airport": {
            "id": arr.get("id", ""),
            "name": arr.get("name", ""),
            "time": arr.get("time", ""),
        },
        "duration_min": leg.get("duration"),
        "airline": leg.get("airline", ""),
        "flight_number": leg.get("flight_number", ""),
        "airplane": leg.get("airplane", ""),
        "travel_class": leg.get("travel_class", ""),
        "legroom": leg.get("legroom", ""),
    }
    if leg.get("overnight"):
        out["overnight"] = True
    if leg.get("often_delayed_by_over_30_min"):
        out["often_delayed_by_over_30_min"] = True
    filtered_ext = _filter_extensions(leg.get("extensions"), limit=6)
    if filtered_ext:
        out["extensions"] = filtered_ext
    return out


def _slim_itinerary(item: dict[str, Any], token_context: dict[str, Any] | None = None) -> dict[str, Any]:
    val_legs = item.get("flights")
    raw_legs: list[Any] = val_legs if isinstance(val_legs, list) else []
    val_layovers = item.get("layovers")
    raw_layovers: list[Any] = val_layovers if isinstance(val_layovers, list) else []
    layovers = [
        {
            "id": lo.get("id", ""),
            "name": lo.get("name", ""),
            "duration_min": lo.get("duration"),
            **({"overnight": True} if lo.get("overnight") else {}),
        }
        for lo in raw_layovers
        if isinstance(lo, dict)
    ]
    out: dict[str, Any] = {
        "flights": [_slim_flight_leg(leg) for leg in raw_legs if isinstance(leg, dict)],
        "layovers": layovers,
        "total_duration_min": item.get("total_duration"),
        "price": item.get("price"),
        "type": item.get("type", ""),
    }
    if isinstance(item.get("carbon_emissions"), dict):
        ce = item["carbon_emissions"]
        out["carbon_emissions"] = {
            "this_flight_kg": round(ce["this_flight"] / 1000, 1)
            if isinstance(ce.get("this_flight"), (int, float))
            else None,
            "difference_percent": ce.get("difference_percent"),
        }
    filtered_ext = _filter_extensions(item.get("extensions"), limit=6)
    if filtered_ext:
        out["extensions"] = filtered_ext

    ctx = dict(token_context or {})
    if item.get("departure_token"):
        raw_dt = str(item["departure_token"])
        out["departure_token"] = _token_store.register("dt", raw_dt, ctx) if ctx else raw_dt
    if item.get("booking_token"):
        raw_bt = str(item["booking_token"])
        out["booking_token"] = _token_store.register("bt", raw_bt, ctx) if ctx else raw_bt
    return out


def _slice_itineraries(
    raw_best: list[dict[str, Any]],
    raw_other: list[dict[str, Any]],
    *,
    token_context: dict[str, Any],
    max_results: int,
    include_unpriced: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    clamped_max = max(1, min(int(max_results), 30))
    filtered_unpriced = 0

    def _keep(it: dict[str, Any]) -> bool:
        nonlocal filtered_unpriced
        if not include_unpriced and it.get("price") is None:
            filtered_unpriced += 1
            return False
        return True

    kept_best = [it for it in raw_best if _keep(it)]
    kept_other = [it for it in raw_other if _keep(it)]
    total_available = len(kept_best) + len(kept_other)

    best_slice = kept_best[:clamped_max]
    remaining = max(0, clamped_max - len(best_slice))
    other_slice = kept_other[:remaining]

    return (
        [_slim_itinerary(it, token_context) for it in best_slice],
        [_slim_itinerary(it, token_context) for it in other_slice],
        total_available,
        filtered_unpriced,
    )


def _slim_price_insights(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("lowest_price", "price_level", "typical_price_range"):
        if key in raw:
            out[key] = raw[key]
    raw_hist = raw.get("price_history")
    if isinstance(raw_hist, list) and raw_hist:
        pairs = [
            (entry[0], entry[1])
            for entry in raw_hist
            if isinstance(entry, (list, tuple))
            and len(entry) >= 2
            and isinstance(entry[1], (int, float))
            and not isinstance(entry[1], bool)
        ]
        if pairs:
            if all(isinstance(ts, (int, float)) and not isinstance(ts, bool) for ts, _ in pairs):
                pairs.sort(key=lambda item: float(item[0]))
            prices = [p for _, p in pairs]
            out["price_history_summary"] = {
                "history_days": len(prices),
                "history_min": min(prices),
                "history_max": max(prices),
                "first_vs_latest": prices[-1] - prices[0],
            }
    return out or None


def _slim_booking_seller(seller: dict[str, Any]) -> dict[str, Any]:
    raw_breq = seller.get("booking_request")
    booking_req: dict[str, Any] = raw_breq if isinstance(raw_breq, dict) else {}
    out: dict[str, Any] = {
        "book_with": seller.get("book_with", ""),
        "airline": bool(seller.get("airline", False)),
        "option_title": seller.get("option_title", ""),
        "price": seller.get("price"),
    }
    if isinstance(seller.get("marketed_as"), list) and seller["marketed_as"]:
        out["marketed_as"] = seller["marketed_as"]
    if isinstance(seller.get("local_prices"), list) and seller["local_prices"]:
        out["local_prices"] = [
            {"currency": lp.get("currency", ""), "price": lp.get("price")}
            for lp in seller["local_prices"]
            if isinstance(lp, dict)
        ]
    if isinstance(seller.get("baggage_prices"), list) and seller["baggage_prices"]:
        out["baggage_prices"] = seller["baggage_prices"]
    if isinstance(seller.get("extensions"), list) and seller["extensions"]:
        out["extensions"] = seller["extensions"]
    raw_url = booking_req.get("url")
    has_post_data = bool(booking_req.get("post_data"))
    if isinstance(raw_url, str) and raw_url.strip() and not has_post_data:
        url_clean = raw_url.strip()
        parsed_u = urlparse(url_clean)
        if parsed_u.scheme in {"http", "https"} and "/travel/clk" not in parsed_u.path.lower():
            out["booking_url"] = url_clean
    if seller.get("booking_phone"):
        out["booking_phone"] = seller["booking_phone"]
    return out


def _slim_rate(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k in ("lowest", "extracted_lowest", "before_taxes_fees", "extracted_before_taxes_fees"):
        if k in raw and raw[k] is not None:
            out[k] = raw[k]
    return out or None


def _slim_nearby_places(raw: Any, limit: int = 3) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for place in raw[:limit]:
        if not isinstance(place, dict):
            continue
        item: dict[str, Any] = {"name": place.get("name", "")}
        transports = place.get("transportations")
        if isinstance(transports, list) and transports:
            item["transportations"] = [
                {"type": t.get("type", ""), "duration": t.get("duration", "")}
                for t in transports[:2]
                if isinstance(t, dict)
            ]
        out.append(item)
    return out


def _has_free_breakfast(amenities: list[str]) -> bool:
    for amenity in amenities:
        low = amenity.lower()
        if "free breakfast" in low:
            return True
        if "breakfast" in low and not any(ind in low for ind in _PAID_BREAKFAST_INDICATORS):
            return True
    return False


def _hotel_has_price(prop: dict[str, Any]) -> bool:
    rpn = prop.get("rate_per_night")
    if not isinstance(rpn, dict):
        return False
    if rpn.get("extracted_lowest") is not None:
        return True
    if rpn.get("extracted_before_taxes_fees") is not None:
        return True
    lowest = rpn.get("lowest")
    if isinstance(lowest, (int, float)) and not isinstance(lowest, bool):
        return True
    return isinstance(lowest, str) and bool(lowest.strip())


def _strip_tracking_params(target_url: str) -> str:
    parsed = urlparse(target_url)
    if not parsed.query:
        return target_url
    kept_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    new_query = urlencode(kept_pairs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def _clean_hotel_ota_link(url: str, include_raw_tracking: bool = False) -> str | None:
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    path_low = parsed.path.lower()
    is_google_redirect = "/travel/lodging/clk" in path_low or "/aclk" in path_low
    if is_google_redirect:
        qs = parse_qs(parsed.query, keep_blank_values=False)
        for param_name in ("pcurl", "adurl", "url"):
            vals = qs.get(param_name)
            if vals:
                candidate = vals[0].strip()
                if not candidate.startswith(("http://", "https://")) and "%3a%2f%2f" in candidate.lower():
                    candidate = unquote(candidate).strip()
                if candidate.startswith(("http://", "https://")):
                    return _strip_tracking_params(candidate)
        if len(cleaned) > 200 and not include_raw_tracking:
            return None
        return cleaned
    if len(cleaned) > 200 and not include_raw_tracking:
        return None
    return cleaned


def _slim_hotel_property(prop: dict[str, Any]) -> dict[str, Any]:
    amenities = [a for a in (prop.get("amenities") or []) if isinstance(a, str)]
    raw_fc = prop.get("free_cancellation")
    if isinstance(raw_fc, bool):
        free_cancel: bool | None = raw_fc
    elif any("free cancellation" in a.lower() for a in amenities):
        free_cancel = True
    else:
        free_cancel = None
    free_breakfast = _has_free_breakfast(amenities)
    out: dict[str, Any] = {
        "name": prop.get("name", ""),
        "type": prop.get("type", ""),
        "hotel_class": prop.get("extracted_hotel_class") or prop.get("hotel_class"),
        "rate_per_night": _slim_rate(prop.get("rate_per_night")),
        "total_rate": _slim_rate(prop.get("total_rate")),
        "overall_rating": prop.get("overall_rating"),
        "reviews": prop.get("reviews"),
        "location_rating": prop.get("location_rating"),
        "free_cancellation": free_cancel,
        "breakfast_included": free_breakfast,
        "amenities": amenities[:10],
        "nearby_places": _slim_nearby_places(prop.get("nearby_places"), limit=3),
        "property_token": prop.get("property_token", ""),
    }
    if prop.get("deal"):
        out["deal"] = prop["deal"]
    if prop.get("link"):
        out["link"] = prop["link"]
    return out


def _slim_hotel_price_offer(offer: dict[str, Any], *, include_links: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "source": offer.get("source", ""),
        "official": bool(offer.get("official", False)),
        "rate_per_night": _slim_rate(offer.get("rate_per_night")),
        "total_rate": _slim_rate(offer.get("total_rate")),
        "free_cancellation": bool(offer.get("free_cancellation", False)),
    }
    if offer.get("free_cancellation_until_date"):
        out["free_cancellation_until_date"] = offer["free_cancellation_until_date"]
    if offer.get("free_cancellation_until_time"):
        out["free_cancellation_until_time"] = offer["free_cancellation_until_time"]
    if isinstance(offer.get("link"), str):
        clean_link = _clean_hotel_ota_link(offer["link"], include_raw_tracking=include_links)
        if clean_link:
            out["link"] = clean_link
    if isinstance(offer.get("remarks"), list) and offer["remarks"]:
        out["remarks"] = offer["remarks"][:5]
    raw_rooms = offer.get("rooms")
    if isinstance(raw_rooms, list) and raw_rooms:
        rooms = []
        for rm in raw_rooms[:8]:
            if not isinstance(rm, dict):
                continue
            rm_link = (
                _clean_hotel_ota_link(rm["link"], include_raw_tracking=include_links)
                if isinstance(rm.get("link"), str)
                else None
            )
            rooms.append(
                {
                    "name": rm.get("name", ""),
                    "num_guests": rm.get("num_guests"),
                    "rate_per_night": _slim_rate(rm.get("rate_per_night")),
                    "total_rate": _slim_rate(rm.get("total_rate")),
                    **({"link": rm_link} if rm_link else {}),
                }
            )
        out["rooms"] = rooms
    return out


# ---------------------------------------------------------------------------
# Pinned Tools (5)
# ---------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Search Flights (Google Flights)", **READ_ANNOTATIONS})
async def flights_search(
    origin: Annotated[
        str,
        Field(
            description="Departure airport IATA code(s) or Google Freebase ID, comma-separated for multi-airport (e.g. 'HKG', 'PVG,SHA', 'CAN,SZX'). Note: cross-city combos may crowd out higher-priced cities and omit price_insights."
        ),
    ],
    destination: Annotated[
        str,
        Field(
            description="Arrival airport IATA code(s) or Google Freebase ID, comma-separated (e.g. 'TLV', 'NRT,HND')."
        ),
    ],
    outbound_date: Annotated[
        str, Field(description="Outbound departure date in YYYY-MM-DD format (e.g. '2027-02-15').")
    ],
    return_date: Annotated[
        str | None,
        Field(description="Return date in YYYY-MM-DD format. Omit for one-way; provide for round-trip."),
    ] = None,
    cabin: Annotated[
        Literal["economy", "premium_economy", "business", "first"],
        Field(description="Cabin class (default 'economy')."),
    ] = "economy",
    stops: Annotated[
        Literal["any", "nonstop", "one_stop", "two_stops"],
        Field(description="Maximum stops filter (default 'any')."),
    ] = "any",
    sort_by: Annotated[
        Literal["top", "price", "duration", "departure_time", "arrival_time", "emissions"],
        Field(description="Sort order for returned flights (default 'top')."),
    ] = "top",
    include_airlines: Annotated[
        str | None,
        Field(
            description="Comma-separated 2-letter IATA airline codes or alliances ('STAR_ALLIANCE', 'SKYTEAM', 'ONEWORLD') to include (e.g. 'LY,CX'). Mutually exclusive with exclude_airlines."
        ),
    ] = None,
    exclude_airlines: Annotated[
        str | None,
        Field(
            description="Comma-separated 2-letter IATA airline codes or alliances to exclude (e.g. 'CA,MU'). Mutually exclusive with include_airlines."
        ),
    ] = None,
    max_price: Annotated[
        int | None, Field(description="Maximum ticket price in the selected currency (positive integer).")
    ] = None,
    max_duration: Annotated[
        int | None, Field(description="Maximum total flight duration in MINUTES (e.g. 900 for 15 hours).")
    ] = None,
    bags: Annotated[
        int | None,
        Field(description="Number of carry-on bags (SerpApi native bags filter; does not filter checked bags)."),
    ] = None,
    adults: Annotated[int, Field(description="Number of adult passengers (>= 1, default 1).")] = 1,
    children: Annotated[int, Field(description="Number of child passengers (>= 0, default 0).")] = 0,
    currency: Annotated[
        str | None, Field(description="3-letter ISO currency code (e.g. 'CNY', 'HKD', 'USD', 'ILS'). Defaults to CNY.")
    ] = None,
    gl: Annotated[
        str | None,
        Field(description="2-letter country code for point-of-sale regional pricing (e.g. 'cn', 'hk', 'us', 'il')."),
    ] = None,
    hl: Annotated[
        str | None, Field(description="Interface language code (e.g. 'zh-cn', 'en'). Defaults to zh-cn.")
    ] = None,
    deep_search: Annotated[
        bool, Field(description="Set true for deeper/slower Google Flights browser-identical results.")
    ] = False,
    max_results: Annotated[
        int, Field(description="Maximum total itineraries returned across best+other flights (1-30, default 8).")
    ] = 8,
    include_unpriced: Annotated[
        bool, Field(description="Whether to keep itineraries with price=null (default false to save tokens).")
    ] = False,
) -> dict[str, Any]:
    """Search real-time flights on Google Flights (one-way or round-trip, supporting comma-separated multi-airport IATA or /m/ codes, cabin, stops, airline filters, and cross-region gl/currency pricing).
    Returns compact bt_.../dt_... handles for follow-up booking/return queries. Cross-city multi-airport queries (e.g. CAN,SZX,HKG) may let cheaper hubs crowd out other cities and omit price_insights; query cities individually for complete coverage.
    Keywords: flights search google flights airfare tickets airline nonstop roundtrip oneway price insights.
    """
    dep_id = origin.strip().upper() if not origin.strip().startswith("/m/") else origin.strip()
    arr_id = destination.strip().upper() if not destination.strip().startswith("/m/") else destination.strip()
    if not dep_id or not arr_id:
        return {"isError": True, "error": "origin and destination must be non-empty IATA or /m/ codes."}

    out_d, err = _parse_iso_date(outbound_date, "outbound_date")
    if err or out_d is None:
        return {"isError": True, "error": err or "Invalid outbound_date."}

    clean_return = (return_date or "").strip()
    trip_type = 2
    if clean_return:
        ret_d, ret_err = _parse_iso_date(clean_return, "return_date")
        if ret_err or ret_d is None:
            return {"isError": True, "error": ret_err or "Invalid return_date."}
        if ret_d < out_d:
            return {"isError": True, "error": "return_date must be on or after outbound_date."}
        trip_type = 1

    inc_air = (include_airlines or "").strip().upper()
    exc_air = (exclude_airlines or "").strip().upper()
    if inc_air and exc_air:
        return {
            "isError": True,
            "error": "include_airlines and exclude_airlines are mutually exclusive; specify at most one.",
        }

    if adults < 1 or children < 0:
        return {"isError": True, "error": "adults must be >= 1 and children must be >= 0."}
    if max_price is not None and max_price <= 0:
        return {"isError": True, "error": "max_price must be a positive integer."}
    if max_duration is not None and max_duration <= 0:
        return {"isError": True, "error": "max_duration must be a positive integer (minutes)."}
    if bags is not None and bags < 0:
        return {"isError": True, "error": "bags must be >= 0."}

    eff_currency = _resolve_currency(currency)
    eff_gl = _resolve_gl(gl)
    eff_hl = _resolve_hl(hl)

    params: dict[str, Any] = {
        "departure_id": dep_id,
        "arrival_id": arr_id,
        "outbound_date": outbound_date.strip(),
        "return_date": clean_return or None,
        "type": trip_type,
        "travel_class": _CABIN_MAP[cabin],
        "stops": _STOPS_MAP[stops],
        "sort_by": _FLIGHT_SORT_MAP[sort_by],
        "include_airlines": inc_air or None,
        "exclude_airlines": exc_air or None,
        "max_price": max_price,
        "max_duration": max_duration,
        "bags": bags,
        "adults": adults,
        "children": children if children > 0 else None,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
        "deep_search": deep_search,
    }

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search("google_flights", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi flight search failed."}

    query_meta = {
        "origin": dep_id,
        "destination": arr_id,
        "outbound_date": outbound_date.strip(),
        "return_date": clean_return or None,
        "trip_type": "round_trip" if trip_type == 1 else "one_way",
        "cabin": cabin,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }

    if raw.get("_no_results"):
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "query": query_meta,
                "no_results": True,
                "message": str(raw.get("_message") or "No flights found for this query."),
                "price_insights": None,
                "best_flights": [],
                "other_flights": [],
            },
            tool="flights_search",
            cached=cached,
            started_at=started_at,
        )

    token_ctx = {
        "departure_id": dep_id,
        "arrival_id": arr_id,
        "outbound_date": outbound_date.strip(),
        "return_date": clean_return or None,
        "trip_type": trip_type,
        "travel_class": _CABIN_MAP[cabin],
        "adults": adults,
        "children": children,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }

    raw_best = [it for it in (raw.get("best_flights") or []) if isinstance(it, dict)]
    raw_other = [it for it in (raw.get("other_flights") or []) if isinstance(it, dict)]
    best, other, total_available, filtered_unpriced = _slice_itineraries(
        raw_best,
        raw_other,
        token_context=token_ctx,
        max_results=max_results,
        include_unpriced=include_unpriced,
    )

    result: dict[str, Any] = {
        "cached": cached,
        "query": query_meta,
        "price_insights": _slim_price_insights(raw.get("price_insights")),
        "best_flights": best,
        "other_flights": other,
        "returned_count": len(best) + len(other),
        "total_available": total_available,
    }
    if filtered_unpriced:
        result["filtered_unpriced_count"] = filtered_unpriced
    if len(best) + len(other) < total_available:
        result["truncated"] = True
    return _attach_serpapi_usage(result, tool="flights_search", cached=cached, started_at=started_at)


@mcp.tool(annotations={"title": "Get Return Flights (Round-Trip Step 2)", **READ_ANNOTATIONS})
async def flights_get_return_flights(
    departure_token: Annotated[
        str,
        Field(
            description="Short handle (dt_...) or raw departure_token returned by flights_search for the outbound leg."
        ),
    ],
    origin: Annotated[
        str | None,
        Field(description="Outbound departure airport IATA code(s). Optional when using a dt_... handle."),
    ] = None,
    destination: Annotated[
        str | None,
        Field(description="Outbound arrival airport IATA code(s). Optional when using a dt_... handle."),
    ] = None,
    outbound_date: Annotated[
        str | None,
        Field(description="Outbound departure date in YYYY-MM-DD format. Optional when using a dt_... handle."),
    ] = None,
    return_date: Annotated[
        str | None,
        Field(description="Return departure date in YYYY-MM-DD format. Optional when using a dt_... handle."),
    ] = None,
    cabin: Annotated[
        Literal["economy", "premium_economy", "business", "first"] | None,
        Field(description="Cabin class override. Inherits from dt_... handle if omitted (default 'economy')."),
    ] = None,
    adults: Annotated[
        int | None,
        Field(description="Number of adult passengers (>= 1). Inherits from dt_... handle if omitted (default 1)."),
    ] = None,
    children: Annotated[
        int | None,
        Field(description="Number of child passengers (>= 0). Inherits from dt_... handle if omitted (default 0)."),
    ] = None,
    currency: Annotated[
        str | None, Field(description="3-letter ISO currency code (e.g. 'CNY', 'HKD', 'USD'). Defaults to CNY.")
    ] = None,
    gl: Annotated[
        str | None, Field(description="2-letter country code for regional pricing (e.g. 'cn', 'hk', 'us', 'il').")
    ] = None,
    hl: Annotated[
        str | None, Field(description="Interface language code (e.g. 'zh-cn', 'en'). Defaults to zh-cn.")
    ] = None,
    deep_search: Annotated[bool, Field(description="Set true for deeper Google Flights results.")] = False,
    max_results: Annotated[int, Field(description="Maximum total return itineraries returned (1-30, default 8).")] = 8,
    include_unpriced: Annotated[
        bool, Field(description="Whether to keep itineraries with price=null (default false).")
    ] = False,
) -> dict[str, Any]:
    """Fetch matching return flights and final booking_token (bt_...) for a selected outbound flight (round-trip step 2 using departure_token from flights_search).
    Keywords: return flights departure token round trip second leg booking token google flights.
    """
    tok_input = departure_token.strip()
    if not tok_input:
        return {"isError": True, "error": "departure_token must be non-empty."}

    stored = _token_store.resolve(tok_input)
    if stored is None and tok_input.startswith("dt_") and len(tok_input) == 11:
        return {
            "isError": True,
            "error": (
                f"Short handle '{tok_input}' was not found or expired in server memory. "
                "Please re-run flights_search to obtain a fresh departure_token."
            ),
        }
    real_tok = str(stored["token"]) if stored else tok_input

    raw_origin = (origin or (stored.get("departure_id") if stored else "") or "").strip()
    raw_dest = (destination or (stored.get("arrival_id") if stored else "") or "").strip()
    raw_out = (outbound_date or (stored.get("outbound_date") if stored else "") or "").strip()
    raw_ret = (return_date or (stored.get("return_date") if stored else "") or "").strip()
    eff_travel_class = _CABIN_MAP[cabin] if cabin is not None else int(stored.get("travel_class", 1) if stored else 1)
    rev_cabin = {v: k for k, v in _CABIN_MAP.items()}
    eff_cabin = cabin or rev_cabin.get(eff_travel_class, "economy")
    eff_adults = adults if adults is not None else int(stored.get("adults", 1) if stored else 1)
    eff_children = children if children is not None else int(stored.get("children", 0) if stored else 0)

    dep_id = raw_origin.upper() if not raw_origin.startswith("/m/") else raw_origin
    arr_id = raw_dest.upper() if not raw_dest.startswith("/m/") else raw_dest
    if not dep_id or not arr_id:
        return {"isError": True, "error": "origin and destination must be non-empty (or use a cached dt_... handle)."}

    out_d, err = _parse_iso_date(raw_out, "outbound_date")
    if err or out_d is None:
        return {"isError": True, "error": err or "Invalid outbound_date."}
    ret_d, ret_err = _parse_iso_date(raw_ret, "return_date")
    if ret_err or ret_d is None:
        return {"isError": True, "error": ret_err or "Invalid return_date."}
    if ret_d < out_d:
        return {"isError": True, "error": "return_date must be on or after outbound_date."}
    if eff_adults < 1 or eff_children < 0:
        return {"isError": True, "error": "adults must be >= 1 and children must be >= 0."}

    eff_currency = _resolve_currency((currency or "").strip() or (stored.get("currency") if stored else None))
    eff_gl = _resolve_gl((gl or "").strip() or (stored.get("gl") if stored else None))
    eff_hl = _resolve_hl((hl or "").strip() or (stored.get("hl") if stored else None))

    params: dict[str, Any] = {
        "departure_token": real_tok,
        "departure_id": dep_id,
        "arrival_id": arr_id,
        "outbound_date": raw_out,
        "return_date": raw_ret,
        "type": 1,
        "travel_class": eff_travel_class,
        "adults": eff_adults,
        "children": eff_children if eff_children > 0 else None,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
        "deep_search": deep_search,
    }

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search("google_flights", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi return flights lookup failed."}

    query_meta = {
        "origin": dep_id,
        "destination": arr_id,
        "outbound_date": raw_out,
        "return_date": raw_ret,
        "cabin": eff_cabin,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }

    if raw.get("_no_results"):
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "query": query_meta,
                "no_results": True,
                "message": str(raw.get("_message") or "No matching return flights found."),
                "price_insights": None,
                "best_flights": [],
                "other_flights": [],
            },
            tool="flights_get_return_flights",
            cached=cached,
            started_at=started_at,
        )

    token_ctx = {
        "departure_id": dep_id,
        "arrival_id": arr_id,
        "outbound_date": raw_out,
        "return_date": raw_ret,
        "trip_type": 1,
        "travel_class": eff_travel_class,
        "adults": eff_adults,
        "children": eff_children,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }

    raw_best = [it for it in (raw.get("best_flights") or []) if isinstance(it, dict)]
    raw_other = [it for it in (raw.get("other_flights") or []) if isinstance(it, dict)]
    best, other, total_available, filtered_unpriced = _slice_itineraries(
        raw_best,
        raw_other,
        token_context=token_ctx,
        max_results=max_results,
        include_unpriced=include_unpriced,
    )

    result: dict[str, Any] = {
        "cached": cached,
        "query": query_meta,
        "price_insights": _slim_price_insights(raw.get("price_insights")),
        "best_flights": best,
        "other_flights": other,
        "returned_count": len(best) + len(other),
        "total_available": total_available,
    }
    if filtered_unpriced:
        result["filtered_unpriced_count"] = filtered_unpriced
    if len(best) + len(other) < total_available:
        result["truncated"] = True
    return _attach_serpapi_usage(result, tool="flights_get_return_flights", cached=cached, started_at=started_at)


@mcp.tool(annotations={"title": "Get Flight Booking Options & Cross-Region Prices", **READ_ANNOTATIONS})
async def flights_get_booking_options(
    booking_token: Annotated[
        str | None,
        Field(
            description="Short handle (bt_...) from flights_search/flights_get_return_flights (auto-fills route & date context), or raw SerpApi booking_token. Mutually exclusive with selected_flights."
        ),
    ] = None,
    selected_flights: Annotated[
        list[dict[str, Any]] | None,
        Field(
            description="Alternative to booking_token: list of outbound flight leg dicts with keys {'departure_id': 'HKG', 'arrival_id': 'TLV', 'date': '2027-02-15', 'flight_number': 'LY76'} (spaces in flight_number are auto-stripped). Mutually exclusive with booking_token."
        ),
    ] = None,
    return_selected_flights: Annotated[
        list[dict[str, Any]] | None,
        Field(
            description="Optional list of return flight leg dicts for round-trip selected_flights lookups (same leg schema as selected_flights; requires selected_flights and is mutually exclusive with booking_token)."
        ),
    ] = None,
    origin: Annotated[
        str | None,
        Field(description="Optional override for departure IATA code (auto-resolved when using a bt_... handle)."),
    ] = None,
    destination: Annotated[
        str | None,
        Field(description="Optional override for arrival IATA code (auto-resolved when using a bt_... handle)."),
    ] = None,
    outbound_date: Annotated[
        str | None,
        Field(description="Optional override for outbound date YYYY-MM-DD (auto-resolved when using a bt_... handle)."),
    ] = None,
    return_date: Annotated[
        str | None,
        Field(
            description="Optional override for return date YYYY-MM-DD for round-trip (auto-resolved from bt_... handle)."
        ),
    ] = None,
    cabin: Annotated[
        Literal["economy", "premium_economy", "business", "first"] | None,
        Field(description="Optional cabin override (auto-resolved from bt_... handle if omitted)."),
    ] = None,
    adults: Annotated[
        int | None,
        Field(description="Optional adult passenger count override (auto-resolved from bt_... handle if omitted)."),
    ] = None,
    children: Annotated[
        int | None,
        Field(description="Optional child passenger count override (auto-resolved from bt_... handle if omitted)."),
    ] = None,
    currency: Annotated[
        str | None, Field(description="3-letter ISO currency code (e.g. 'CNY', 'HKD', 'USD', 'ILS'). Defaults to CNY.")
    ] = None,
    gl: Annotated[
        str | None,
        Field(description="2-letter country code for cross-region seller pricing (e.g. 'cn', 'hk', 'us', 'il')."),
    ] = None,
    hl: Annotated[
        str | None, Field(description="Interface language code (e.g. 'zh-cn', 'en'). Defaults to zh-cn.")
    ] = None,
    deep_search: Annotated[bool, Field(description="Set true for deeper Google Flights booking results.")] = False,
) -> dict[str, Any]:
    """Compare live airline & OTA booking options, fare classes, checked/carry-on baggage fees, and refund/change rules (when provided by Google Flights) for a chosen flight itinerary using booking_token (bt_...) OR selected_flights (+ optional return_selected_flights for round trips), with independent gl (e.g. hk/us/il/cn) and currency switching.
    Keywords: flight booking options airline direct ota fare prices baggage rules cross region gl currency.
    """
    tok = (booking_token or "").strip()
    has_tok = bool(tok)
    has_sel = bool(selected_flights)
    has_ret_sel = bool(return_selected_flights)
    if has_ret_sel and not has_sel:
        return {
            "isError": True,
            "error": "return_selected_flights requires selected_flights (and cannot be used with booking_token).",
        }
    if has_tok == has_sel:
        return {
            "isError": True,
            "error": "Provide exactly one of booking_token or selected_flights (mutually exclusive).",
        }

    ctx: dict[str, Any] = {}
    real_tok = tok
    if has_tok:
        stored = _token_store.resolve(tok)
        if stored:
            real_tok = str(stored["token"])
            ctx = stored
        elif tok.startswith("bt_"):
            return {
                "isError": True,
                "error": f"Booking token handle '{tok}' expired or not found in server cache; re-run flights_search to obtain a fresh handle.",
            }
        else:
            ctx = _decode_booking_token_context(tok)
    elif selected_flights:
        first_leg = selected_flights[0] if isinstance(selected_flights[0], dict) else {}
        last_leg = selected_flights[-1] if isinstance(selected_flights[-1], dict) else {}
        ctx = {
            "departure_id": str(first_leg.get("departure_id") or "").strip().upper(),
            "arrival_id": str(last_leg.get("arrival_id") or first_leg.get("arrival_id") or "").strip().upper(),
            "outbound_date": str(first_leg.get("date") or "").strip(),
            "trip_type": 2,
        }
        if return_selected_flights:
            first_ret = return_selected_flights[0] if isinstance(return_selected_flights[0], dict) else {}
            ctx["return_date"] = str(first_ret.get("date") or "").strip()
            ctx["trip_type"] = 1

    raw_origin = (origin or ctx.get("departure_id") or "").strip()
    raw_dest = (destination or ctx.get("arrival_id") or "").strip()
    raw_out = (outbound_date or ctx.get("outbound_date") or "").strip()
    raw_ret = (return_date or ctx.get("return_date") or "").strip()

    dep_id = raw_origin.upper() if not raw_origin.startswith("/m/") else raw_origin
    arr_id = raw_dest.upper() if not raw_dest.startswith("/m/") else raw_dest

    if not dep_id or not arr_id or not raw_out:
        return {
            "isError": True,
            "error": "SerpApi requires departure_id, arrival_id, and outbound_date with booking_token. Pass a bt_... handle from flights_search or supply origin, destination, and outbound_date explicitly.",
        }

    out_d, out_err = _parse_iso_date(raw_out, "outbound_date")
    if out_err or out_d is None:
        return {"isError": True, "error": out_err or "Invalid outbound_date."}

    if has_ret_sel and not raw_ret:
        return {
            "isError": True,
            "error": "return_selected_flights requires a valid 'date' on the first return leg (or an explicit return_date).",
        }
    if has_sel and raw_ret and not has_ret_sel:
        return {
            "isError": True,
            "error": "Round-trip selected_flights lookup requires return_selected_flights when return_date is set.",
        }

    trip_type = int(ctx.get("trip_type") or (1 if raw_ret else 2))
    if raw_ret:
        ret_d, ret_err = _parse_iso_date(raw_ret, "return_date")
        if ret_err or ret_d is None:
            return {"isError": True, "error": ret_err or "Invalid return_date."}
        if ret_d < out_d:
            return {"isError": True, "error": "return_date must be on or after outbound_date."}
        trip_type = 1

    eff_adults = adults if adults is not None else int(ctx.get("adults") or 1)
    eff_children = children if children is not None else int(ctx.get("children") or 0)
    if eff_adults < 1 or eff_children < 0:
        return {"isError": True, "error": "adults must be >= 1 and children must be >= 0."}

    eff_travel_class = _CABIN_MAP[cabin] if cabin is not None else ctx.get("travel_class")
    eff_currency = _resolve_currency((currency or "").strip() or ctx.get("currency"))
    eff_gl = _resolve_gl((gl or "").strip() or ctx.get("gl"))
    eff_hl = _resolve_hl((hl or "").strip() or ctx.get("hl"))

    params: dict[str, Any] = {
        "departure_id": dep_id,
        "arrival_id": arr_id,
        "outbound_date": raw_out,
        "return_date": raw_ret or None,
        "type": trip_type,
        "travel_class": eff_travel_class,
        "adults": eff_adults,
        "children": eff_children if eff_children > 0 else None,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
        "deep_search": deep_search,
    }
    if has_tok:
        params["booking_token"] = real_tok
    else:
        sel_payload: dict[str, Any] = {"outbound": _normalize_selected_flight_legs(selected_flights)}
        if return_selected_flights:
            sel_payload["return"] = _normalize_selected_flight_legs(return_selected_flights)
        params["selected_flights_json"] = json.dumps(sel_payload, ensure_ascii=False, separators=(",", ":"))

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search("google_flights", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi booking options lookup failed."}

    raw_meta = raw.get("search_metadata")
    google_flights_url = (
        raw_meta["google_flights_url"].strip()
        if isinstance(raw_meta, dict)
        and isinstance(raw_meta.get("google_flights_url"), str)
        and raw_meta["google_flights_url"].strip()
        else None
    )

    if raw.get("_no_results"):
        no_res_payload: dict[str, Any] = {
            "cached": cached,
            "currency": eff_currency,
            "gl": eff_gl,
            "hl": eff_hl,
            "no_results": True,
            "message": str(raw.get("_message") or "No booking options returned for this itinerary."),
            "selected_flights": [],
            "baggage_prices": {},
            "booking_options": [],
        }
        if google_flights_url:
            no_res_payload["google_flights_url"] = google_flights_url
        return _attach_serpapi_usage(
            no_res_payload,
            tool="flights_get_booking_options",
            cached=cached,
            started_at=started_at,
        )

    val_options = raw.get("booking_options")
    raw_options: list[Any] = val_options if isinstance(val_options, list) else []
    booking_options: list[dict[str, Any]] = []
    for opt in raw_options:
        if not isinstance(opt, dict):
            continue
        entry: dict[str, Any] = {}
        if isinstance(opt.get("together"), dict):
            entry["together"] = _slim_booking_seller(opt["together"])
        if isinstance(opt.get("departing"), dict):
            entry["departing"] = _slim_booking_seller(opt["departing"])
        if isinstance(opt.get("returning"), dict):
            entry["returning"] = _slim_booking_seller(opt["returning"])
        if opt.get("separate_tickets"):
            entry["separate_tickets"] = True
        if entry:
            booking_options.append(entry)

    val_selected = raw.get("selected_flights")
    raw_selected: list[Any] = val_selected if isinstance(val_selected, list) else []
    slim_selected: list[dict[str, Any]] = []
    for it in raw_selected:
        if isinstance(it, dict):
            slim_it = _slim_itinerary(it)
            slim_it.pop("booking_token", None)
            slim_it.pop("departure_token", None)
            slim_selected.append(slim_it)

    resp_payload: dict[str, Any] = {
        "cached": cached,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
        "selected_flights": slim_selected,
        "baggage_prices": raw.get("baggage_prices") or {},
        "booking_options": booking_options,
    }
    if google_flights_url:
        resp_payload["google_flights_url"] = google_flights_url
    return _attach_serpapi_usage(
        resp_payload,
        tool="flights_get_booking_options",
        cached=cached,
        started_at=started_at,
    )


@mcp.tool(annotations={"title": "Search Hotels (Google Hotels)", **READ_ANNOTATIONS})
async def hotels_search(
    query: Annotated[
        str,
        Field(description="Destination city, neighborhood, landmark, or hotel name (e.g. 'Haifa', 'Shinjuku Tokyo')."),
    ],
    check_in_date: Annotated[str, Field(description="Check-in date in YYYY-MM-DD format (e.g. '2027-02-16').")],
    check_out_date: Annotated[
        str, Field(description="Check-out date in YYYY-MM-DD format; must be strictly after check_in_date.")
    ],
    adults: Annotated[int, Field(description="Number of adult guests (>= 1, default 1).")] = 1,
    children: Annotated[int, Field(description="Number of child guests (>= 0, default 0).")] = 0,
    children_ages: Annotated[
        str | None, Field(description="Comma-separated ages of children (1-17), matching children count (e.g. '5,8').")
    ] = None,
    sort_by: Annotated[
        Literal["relevance", "lowest_price", "highest_rating", "most_reviewed"],
        Field(description="Sort order for hotel results (default 'relevance')."),
    ] = "relevance",
    min_price: Annotated[int | None, Field(description="Minimum nightly price in selected currency (>= 0).")] = None,
    max_price: Annotated[int | None, Field(description="Maximum nightly price in selected currency (> 0).")] = None,
    min_rating: Annotated[
        Literal["any", "3.5", "4.0", "4.5"],
        Field(description="Minimum guest rating threshold (default 'any')."),
    ] = "any",
    hotel_class: Annotated[
        str | None, Field(description="Comma-separated hotel star ratings from 2 to 5 (e.g. '4,5').")
    ] = None,
    free_cancellation: Annotated[
        bool, Field(description="Set true to filter only properties offering free cancellation.")
    ] = False,
    vacation_rentals: Annotated[
        bool, Field(description="Set true to search vacation rentals/apartments instead of hotels.")
    ] = False,
    currency: Annotated[
        str | None, Field(description="3-letter ISO currency code (e.g. 'CNY', 'USD', 'ILS'). Defaults to CNY.")
    ] = None,
    gl: Annotated[
        str | None, Field(description="2-letter country code for regional pricing (e.g. 'cn', 'hk', 'us', 'il').")
    ] = None,
    hl: Annotated[
        str | None, Field(description="Interface language code (e.g. 'zh-cn', 'en'). Defaults to zh-cn.")
    ] = None,
    next_page_token: Annotated[
        str | None, Field(description="Pagination token returned by a previous hotels_search call.")
    ] = None,
    max_results: Annotated[int, Field(description="Maximum hotel properties returned per call (1-20, default 8).")] = 8,
    include_unpriced: Annotated[
        bool, Field(description="Whether to keep properties without a nightly rate_per_night price (default false).")
    ] = False,
) -> dict[str, Any]:
    """Search hotels and vacation rentals on Google Hotels with nightly/total rates, ratings, free cancellation, star class filters, and cross-region gl/currency pricing.
    Keywords: hotels search google hotels accommodation rooms rates free cancellation lodging stay.
    """
    q = query.strip()
    if not q:
        return {"isError": True, "error": "query must be a non-empty destination or hotel name."}

    in_d, in_err = _parse_iso_date(check_in_date, "check_in_date")
    if in_err or in_d is None:
        return {"isError": True, "error": in_err or "Invalid check_in_date."}
    out_d, out_err = _parse_iso_date(check_out_date, "check_out_date")
    if out_err or out_d is None:
        return {"isError": True, "error": out_err or "Invalid check_out_date."}
    if out_d <= in_d:
        return {"isError": True, "error": "check_out_date must be strictly after check_in_date."}
    if adults < 1 or children < 0:
        return {"isError": True, "error": "adults must be >= 1 and children must be >= 0."}
    if min_price is not None and min_price < 0:
        return {"isError": True, "error": "min_price must be >= 0."}
    if max_price is not None and max_price <= 0:
        return {"isError": True, "error": "max_price must be > 0."}
    if min_price is not None and max_price is not None and min_price > max_price:
        return {"isError": True, "error": "min_price cannot exceed max_price."}

    eff_currency = _resolve_currency(currency)
    eff_gl = _resolve_gl(gl)
    eff_hl = _resolve_hl(hl)

    params: dict[str, Any] = {
        "q": q,
        "check_in_date": check_in_date.strip(),
        "check_out_date": check_out_date.strip(),
        "adults": adults,
        "children": children if children > 0 else None,
        "children_ages": (children_ages or "").strip() or None,
        "sort_by": _HOTEL_SORT_MAP[sort_by],
        "min_price": min_price,
        "max_price": max_price,
        "rating": _HOTEL_RATING_MAP[min_rating],
        "hotel_class": (hotel_class or "").strip() or None,
        "free_cancellation": free_cancellation,
        "vacation_rentals": vacation_rentals,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
        "next_page_token": (next_page_token or "").strip() or None,
    }

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search("google_hotels", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi hotel search failed."}

    query_meta = {
        "q": q,
        "check_in_date": check_in_date.strip(),
        "check_out_date": check_out_date.strip(),
        "nights": (out_d - in_d).days,
        "adults": adults,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }

    if raw.get("_no_results"):
        no_res_out: dict[str, Any] = {
            "cached": cached,
            "query": query_meta,
            "no_results": True,
            "message": str(raw.get("_message") or "No hotels found for this query."),
            "total_results": 0,
            "returned_count": 0,
            "total_matched": 0,
            "properties": [],
            "next_page_token": None,
        }
        if free_cancellation:
            no_res_out["free_cancellation_filter_applied"] = True
        return _attach_serpapi_usage(
            no_res_out,
            tool="hotels_search",
            cached=cached,
            started_at=started_at,
        )

    clamped_max = max(1, min(int(max_results), 20))
    raw_props = [p for p in (raw.get("properties") or []) if isinstance(p, dict)]
    filtered_unpriced = 0
    kept_props: list[dict[str, Any]] = []
    for p in raw_props:
        if not include_unpriced and not _hotel_has_price(p):
            filtered_unpriced += 1
            continue
        kept_props.append(p)
    total_matched = len(kept_props)
    properties = [_slim_hotel_property(p) for p in kept_props[:clamped_max]]

    raw_non_matching = raw.get("non_matching_properties")
    non_matching_list = raw_non_matching if isinstance(raw_non_matching, list) else []
    non_matching_summary = [
        {
            "name": p.get("name", ""),
            "hotel_class": p.get("extracted_hotel_class") or p.get("hotel_class"),
            "rate_per_night": _slim_rate(p.get("rate_per_night")),
            "overall_rating": p.get("overall_rating"),
            "reviews": p.get("reviews"),
            "property_token": p.get("property_token", ""),
        }
        for p in non_matching_list[:5]
        if isinstance(p, dict)
    ]

    val_pag = raw.get("serpapi_pagination")
    pagination: dict[str, Any] = val_pag if isinstance(val_pag, dict) else {}

    out: dict[str, Any] = {
        "cached": cached,
        "query": query_meta,
        "total_results": (raw.get("search_information") or {}).get("total_results"),
        "returned_count": len(properties),
        "total_matched": total_matched,
        "properties": properties,
        "next_page_token": pagination.get("next_page_token"),
    }
    if free_cancellation:
        out["free_cancellation_filter_applied"] = True
    if filtered_unpriced:
        out["filtered_unpriced_count"] = filtered_unpriced
    if len(properties) < total_matched:
        out["truncated"] = True
    if non_matching_list:
        out["non_matching_total"] = len(non_matching_list)
        out["non_matching_properties"] = non_matching_summary
    return _attach_serpapi_usage(out, tool="hotels_search", cached=cached, started_at=started_at)


@mcp.tool(annotations={"title": "Get Hotel Property Details & OTA Prices", **READ_ANNOTATIONS})
async def hotels_get_property_details(
    property_token: Annotated[str, Field(description="Hotel property_token returned by hotels_search.")],
    check_in_date: Annotated[str, Field(description="Check-in date in YYYY-MM-DD format (e.g. '2027-02-16').")],
    check_out_date: Annotated[
        str, Field(description="Check-out date in YYYY-MM-DD format; must be strictly after check_in_date.")
    ],
    adults: Annotated[int, Field(description="Number of adult guests (>= 1, default 1).")] = 1,
    children: Annotated[int, Field(description="Number of child guests (>= 0, default 0).")] = 0,
    children_ages: Annotated[
        str | None, Field(description="Comma-separated ages of children (1-17), e.g. '5,8'.")
    ] = None,
    currency: Annotated[
        str | None, Field(description="3-letter ISO currency code (e.g. 'CNY', 'USD', 'ILS'). Defaults to CNY.")
    ] = None,
    gl: Annotated[
        str | None, Field(description="2-letter country code for regional OTA pricing (e.g. 'cn', 'hk', 'us', 'il').")
    ] = None,
    hl: Annotated[
        str | None, Field(description="Interface language code (e.g. 'zh-cn', 'en'). Defaults to zh-cn.")
    ] = None,
    include_links: Annotated[
        bool,
        Field(
            description="Include raw un-decodable OTA tracking URLs longer than 200 chars (default false; clean direct or decoded OTA links are kept)."
        ),
    ] = False,
) -> dict[str, Any]:
    """Inspect a specific hotel's full details (address, check-in/out times, amenities, top 5 nearby places, review category tokens) and real-time multi-OTA price comparisons (official site, Booking, Agoda, Trip.com).
    Keywords: hotel details property token ota price comparison booking agoda trip rooms cancellation policy.
    """
    tok = property_token.strip()
    if not tok:
        return {"isError": True, "error": "property_token must be non-empty."}

    in_d, in_err = _parse_iso_date(check_in_date, "check_in_date")
    if in_err or in_d is None:
        return {"isError": True, "error": in_err or "Invalid check_in_date."}
    out_d, out_err = _parse_iso_date(check_out_date, "check_out_date")
    if out_err or out_d is None:
        return {"isError": True, "error": out_err or "Invalid check_out_date."}
    if out_d <= in_d:
        return {"isError": True, "error": "check_out_date must be strictly after check_in_date."}
    if adults < 1 or children < 0:
        return {"isError": True, "error": "adults must be >= 1 and children must be >= 0."}

    eff_currency = _resolve_currency(currency)
    eff_gl = _resolve_gl(gl)
    eff_hl = _resolve_hl(hl)

    params: dict[str, Any] = {
        "property_token": tok,
        "check_in_date": check_in_date.strip(),
        "check_out_date": check_out_date.strip(),
        "adults": adults,
        "children": children if children > 0 else None,
        "children_ages": (children_ages or "").strip() or None,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search("google_hotels", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi hotel property details lookup failed."}

    if raw.get("_no_results"):
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "property_token": tok,
                "no_results": True,
                "message": str(raw.get("_message") or "No property details returned."),
                "featured_prices": [],
                "prices": [],
            },
            tool="hotels_get_property_details",
            cached=cached,
            started_at=started_at,
        )

    val_breakdown = raw.get("reviews_breakdown")
    raw_breakdown: list[Any] = val_breakdown if isinstance(val_breakdown, list) else []
    reviews_breakdown = [
        {
            "name": rb.get("name", ""),
            "description": rb.get("description", ""),
            "total_mentioned": rb.get("total_mentioned"),
            "positive": rb.get("positive"),
            "negative": rb.get("negative"),
            "neutral": rb.get("neutral"),
            **({"category_token": rb["category_token"]} if rb.get("category_token") else {}),
        }
        for rb in raw_breakdown
        if isinstance(rb, dict)
    ]
    if any(
        isinstance(rb.get("total_mentioned"), (int, float)) and not isinstance(rb.get("total_mentioned"), bool)
        for rb in reviews_breakdown
    ):
        reviews_breakdown.sort(
            key=lambda rb: (
                (
                    0,
                    -float(rb["total_mentioned"]),
                )
                if isinstance(rb.get("total_mentioned"), (int, float))
                and not isinstance(rb.get("total_mentioned"), bool)
                else (1, 0.0)
            )
        )
    reviews_breakdown_total = len(reviews_breakdown)
    if reviews_breakdown_total > 8:
        reviews_breakdown = reviews_breakdown[:8]

    featured_prices = [
        _slim_hotel_price_offer(o, include_links=include_links)
        for o in (raw.get("featured_prices") or [])
        if isinstance(o, dict)
    ]
    prices = [
        _slim_hotel_price_offer(o, include_links=include_links)
        for o in (raw.get("prices") or [])
        if isinstance(o, dict)
    ]

    details_payload: dict[str, Any] = {
        "cached": cached,
        "property_token": tok,
        "name": raw.get("name", ""),
        "type": raw.get("type", ""),
        "hotel_class": raw.get("extracted_hotel_class") or raw.get("hotel_class"),
        "address": raw.get("address", ""),
        "phone": raw.get("phone", ""),
        "link": raw.get("link", ""),
        "check_in_time": raw.get("check_in_time", ""),
        "check_out_time": raw.get("check_out_time", ""),
        "overall_rating": raw.get("overall_rating"),
        "reviews": raw.get("reviews"),
        "location_rating": raw.get("location_rating"),
        "amenities": [a for a in (raw.get("amenities") or []) if isinstance(a, str)],
        "excluded_amenities": [a for a in (raw.get("excluded_amenities") or []) if isinstance(a, str)],
        "nearby_places": _slim_nearby_places(raw.get("nearby_places"), limit=5),
        "reviews_breakdown": reviews_breakdown,
        "featured_prices": featured_prices,
        "prices": prices,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }
    if reviews_breakdown_total > 8:
        details_payload["reviews_breakdown_total"] = reviews_breakdown_total

    return _attach_serpapi_usage(
        details_payload,
        tool="hotels_get_property_details",
        cached=cached,
        started_at=started_at,
    )


# ---------------------------------------------------------------------------
# BM25 Hidden Tools (5)
# ---------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Flight Price Calendar (Cheapest Dates Grid)", **READ_ANNOTATIONS})
async def flights_price_calendar(
    origin: Annotated[
        str,
        Field(description="Departure airport IATA code or kgmid (e.g. 'PVG', 'HKG', '/m/06wjf')."),
    ],
    destination: Annotated[
        str,
        Field(description="Arrival airport IATA code or kgmid (e.g. 'TLV', 'ATH', 'NRT')."),
    ],
    date_range_start: Annotated[
        str | None,
        Field(
            description="Optional range start date in YYYY-MM-DD format (defaults to today; also used as outbound date when fixed_outbound_date=True)."
        ),
    ] = None,
    date_range_end: Annotated[
        str | None,
        Field(
            description="Optional range end date in YYYY-MM-DD format (>= date_range_start; defaults to end of next month)."
        ),
    ] = None,
    trip_type: Annotated[
        Literal["round_trip", "one_way"],
        Field(description="Trip type: 'round_trip' (default) or 'one_way'."),
    ] = "round_trip",
    round_trip_days: Annotated[
        int | None,
        Field(
            description="Optional round-trip stay length in days (>= 1; SerpApi default 7). Only valid for round_trip and mutually exclusive with fixed_outbound_date=True."
        ),
    ] = None,
    fixed_outbound_date: Annotated[
        bool,
        Field(
            description="When True (round_trip only), fixes departure on date_range_start and prices each return date in the range. Mutually exclusive with round_trip_days."
        ),
    ] = False,
    cabin: Annotated[
        Literal["economy", "premium_economy", "business", "first"],
        Field(description="Cabin class (default 'economy')."),
    ] = "economy",
    stops: Annotated[
        Literal["any", "nonstop", "one_stop", "two_stops"],
        Field(description="Stops filter (default 'any')."),
    ] = "any",
    currency: Annotated[
        str | None, Field(description="3-letter ISO currency code (e.g. 'CNY', 'HKD', 'USD', 'ILS'). Defaults to CNY.")
    ] = None,
    gl: Annotated[
        str | None, Field(description="2-letter country code for regional pricing (e.g. 'cn', 'hk', 'us', 'il').")
    ] = None,
    hl: Annotated[
        str | None, Field(description="Interface language code (e.g. 'zh-cn', 'en'). Defaults to zh-cn.")
    ] = None,
) -> dict[str, Any]:
    """Fetch a flexible date-range airfare price calendar across outbound or return dates in a single SerpApi call (google_flights_calendar), with server-computed min/max price and top 5 cheapest dates to fly.
    Keywords: flight airfare price calendar cheapest dates to fly outbound return round trip one way flexible dates google flights calendar.
    """
    raw_origin = (origin or "").strip()
    raw_dest = (destination or "").strip()
    dep_id = raw_origin.upper() if not raw_origin.startswith("/m/") else raw_origin
    arr_id = raw_dest.upper() if not raw_dest.startswith("/m/") else raw_dest
    if not dep_id or not arr_id:
        return {"isError": True, "error": "origin and destination must be non-empty."}

    start_d: date | None = None
    end_d: date | None = None
    clean_start = (date_range_start or "").strip() or None
    clean_end = (date_range_end or "").strip() or None
    if clean_start:
        start_d, s_err = _parse_iso_date(clean_start, "date_range_start")
        if s_err or start_d is None:
            return {"isError": True, "error": s_err or "Invalid date_range_start."}
    if clean_end:
        end_d, e_err = _parse_iso_date(clean_end, "date_range_end")
        if e_err or end_d is None:
            return {"isError": True, "error": e_err or "Invalid date_range_end."}
    if start_d is not None and end_d is not None and end_d < start_d:
        return {"isError": True, "error": "date_range_end must be on or after date_range_start."}

    if trip_type == "one_way":
        if round_trip_days is not None or fixed_outbound_date:
            return {
                "isError": True,
                "error": "round_trip_days and fixed_outbound_date are only valid when trip_type='round_trip'.",
            }
    else:
        if fixed_outbound_date and round_trip_days is not None:
            return {
                "isError": True,
                "error": "round_trip_days cannot be combined with fixed_outbound_date=True.",
            }
        if round_trip_days is not None and round_trip_days < 1:
            return {"isError": True, "error": "round_trip_days must be >= 1."}

    eff_currency = _resolve_currency(currency)
    eff_gl = _resolve_gl(gl)
    eff_hl = _resolve_hl(hl)
    serp_type = 1 if trip_type == "round_trip" else 2

    params: dict[str, Any] = {
        "departure_id": dep_id,
        "arrival_id": arr_id,
        "type": serp_type,
        "date_range_start": clean_start,
        "date_range_end": clean_end,
        "round_trip_days": round_trip_days,
        "fixed_outbound_date": fixed_outbound_date,
        "travel_class": _CABIN_MAP[cabin],
        "stops": _STOPS_MAP[stops] if stops != "any" else None,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search("google_flights_calendar", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi flight price calendar lookup failed."}

    if raw.get("_no_results"):
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "origin": dep_id,
                "destination": arr_id,
                "trip_type": trip_type,
                "date_range_start": clean_start,
                "date_range_end": clean_end,
                "currency": eff_currency,
                "gl": eff_gl,
                "hl": eff_hl,
                "no_results": True,
                "message": str(raw.get("_message") or "No flight price calendar data available."),
                "summary": {
                    "total_days": 0,
                    "priced_days": 0,
                    "min_price": None,
                    "max_price": None,
                    "cheapest_5_dates": [],
                },
                "prices": [],
            },
            tool="flights_price_calendar",
            cached=cached,
            started_at=started_at,
        )

    raw_prices = raw.get("prices") or []
    entries: list[dict[str, Any]] = []
    priced_entries: list[tuple[float, dict[str, Any]]] = []
    if isinstance(raw_prices, list):
        for item in raw_prices:
            if not isinstance(item, dict):
                continue
            price_val = item.get("price")
            is_num_price = isinstance(price_val, (int, float)) and not isinstance(price_val, bool)
            entry: dict[str, Any] = {
                "outbound_date": str(item.get("outbound_date") or ""),
                "price": price_val if is_num_price else None,
            }
            ret_date = item.get("return_date")
            if isinstance(ret_date, str) and ret_date.strip():
                entry["return_date"] = ret_date.strip()
            if item.get("low_price") is True:
                entry["low_price"] = True
            entries.append(entry)
            if isinstance(price_val, (int, float)) and not isinstance(price_val, bool):
                priced_entries.append((float(price_val), entry))

    priced_entries.sort(
        key=lambda pair: (
            pair[0],
            str(pair[1].get("outbound_date", "")),
            str(pair[1].get("return_date", "")),
        )
    )
    min_price = priced_entries[0][0] if priced_entries else None
    max_price = priced_entries[-1][0] if priced_entries else None
    cheapest_5 = [entry for _, entry in priced_entries[:5]]

    return _attach_serpapi_usage(
        {
            "cached": cached,
            "origin": dep_id,
            "destination": arr_id,
            "trip_type": trip_type,
            "date_range_start": clean_start,
            "date_range_end": clean_end,
            "currency": eff_currency,
            "gl": eff_gl,
            "hl": eff_hl,
            "summary": {
                "total_days": len(entries),
                "priced_days": len(priced_entries),
                "min_price": min_price,
                "max_price": max_price,
                "cheapest_5_dates": cheapest_5,
            },
            "prices": entries,
        },
        tool="flights_price_calendar",
        cached=cached,
        started_at=started_at,
    )


@mcp.tool(annotations={"title": "Hotel Price Calendar (Daily Lowest Rates)", **READ_ANNOTATIONS})
async def hotels_price_calendar(
    property_token: Annotated[str, Field(description="Hotel property_token returned by hotels_search.")],
    start_date: Annotated[str, Field(description="Calendar start date in YYYY-MM-DD format (e.g. '2027-03-01').")],
    end_date: Annotated[str, Field(description="Calendar end date in YYYY-MM-DD format (>= start_date).")],
    adults: Annotated[int, Field(description="Number of adult guests (>= 1, default 1).")] = 1,
    currency: Annotated[
        str | None, Field(description="3-letter ISO currency code (e.g. 'CNY', 'USD'). Defaults to CNY.")
    ] = None,
    gl: Annotated[
        str | None, Field(description="2-letter country code for regional pricing (e.g. 'cn', 'hk', 'us').")
    ] = None,
    hl: Annotated[
        str | None, Field(description="Interface language code (e.g. 'zh-cn', 'en'). Defaults to zh-cn.")
    ] = None,
) -> dict[str, Any]:
    """Fetch daily lowest single-night hotel rates across a date range using Google Hotels Price Calendar, with server-computed min/max price and top 5 cheapest days.
    Keywords: hotel price calendar daily rates cheapest dates flexible stay lowest nightly price google hotels.
    """
    tok = property_token.strip()
    if not tok:
        return {"isError": True, "error": "property_token must be non-empty."}

    s_d, s_err = _parse_iso_date(start_date, "start_date")
    if s_err or s_d is None:
        return {"isError": True, "error": s_err or "Invalid start_date."}
    e_d, e_err = _parse_iso_date(end_date, "end_date")
    if e_err or e_d is None:
        return {"isError": True, "error": e_err or "Invalid end_date."}
    if e_d < s_d:
        return {"isError": True, "error": "end_date must be on or after start_date."}
    if adults < 1:
        return {"isError": True, "error": "adults must be >= 1."}

    eff_currency = _resolve_currency(currency)
    eff_gl = _resolve_gl(gl)
    eff_hl = _resolve_hl(hl)

    params: dict[str, Any] = {
        "property_token": tok,
        "start_date": start_date.strip(),
        "end_date": end_date.strip(),
        "adults": adults,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
    }

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search("google_hotels_price_calendar", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi hotel price calendar lookup failed."}

    if raw.get("_no_results"):
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "property_token": tok,
                "start_date": start_date.strip(),
                "end_date": end_date.strip(),
                "currency": eff_currency,
                "gl": eff_gl,
                "hl": eff_hl,
                "no_results": True,
                "message": str(raw.get("_message") or "No price calendar data available."),
                "summary": {
                    "total_days": 0,
                    "priced_days": 0,
                    "min_price": None,
                    "max_price": None,
                    "cheapest_5_days": [],
                },
                "days": [],
            },
            tool="hotels_price_calendar",
            cached=cached,
            started_at=started_at,
        )

    def _first_non_none(*vals: Any) -> Any:
        for v in vals:
            if v is not None:
                return v
        return None

    def _first_numeric(*vals: Any) -> int | float | None:
        for v in vals:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return v
        return None

    raw_days = raw.get("prices") or raw.get("calendar") or raw.get("daily_prices") or []
    days: list[dict[str, Any]] = []
    priced_days: list[tuple[float, dict[str, Any]]] = []
    if isinstance(raw_days, list):
        for item in raw_days:
            if not isinstance(item, dict):
                continue
            price_val = _first_numeric(
                item.get("extracted_display_price"),
                item.get("extracted_price"),
                item.get("display_price"),
                item.get("price"),
            )
            price_str = _first_non_none(item.get("display_price"), item.get("price"))

            before_tax_val = _first_numeric(
                item.get("extracted_before_taxes_fees"),
                item.get("extracted_price_before_taxes"),
                item.get("before_taxes_fees"),
                item.get("price_before_taxes"),
            )
            before_tax_str = _first_non_none(item.get("before_taxes_fees"), item.get("price_before_taxes"))

            after_tax_val = _first_numeric(
                item.get("extracted_after_taxes_fees"),
                item.get("extracted_price_after_taxes"),
                item.get("after_taxes_fees"),
                item.get("price_after_taxes"),
            )
            after_tax_str = _first_non_none(item.get("after_taxes_fees"), item.get("price_after_taxes"))

            day_entry: dict[str, Any] = {
                "date": item.get("date") or item.get("check_in_date") or "",
                "price": price_str,
                "extracted_price": price_val,
                "price_before_taxes": before_tax_str,
                "extracted_price_before_taxes": before_tax_val,
                "available": item.get("available", price_val is not None),
            }
            if after_tax_str is not None or after_tax_val is not None:
                day_entry["price_after_taxes"] = after_tax_str
                day_entry["extracted_price_after_taxes"] = after_tax_val
            days.append(day_entry)
            if isinstance(price_val, (int, float)) and not isinstance(price_val, bool):
                priced_days.append((float(price_val), day_entry))

    priced_days.sort(key=lambda pair: (pair[0], str(pair[1].get("date", ""))))
    min_price = priced_days[0][0] if priced_days else None
    max_price = priced_days[-1][0] if priced_days else None
    cheapest_5 = [entry for _, entry in priced_days[:5]]

    return _attach_serpapi_usage(
        {
            "cached": cached,
            "property_token": tok,
            "start_date": start_date.strip(),
            "end_date": end_date.strip(),
            "currency": eff_currency,
            "gl": eff_gl,
            "hl": eff_hl,
            "summary": {
                "total_days": len(days),
                "priced_days": len(priced_days),
                "min_price": min_price,
                "max_price": max_price,
                "cheapest_5_days": cheapest_5,
            },
            "days": days,
        },
        tool="hotels_price_calendar",
        cached=cached,
        started_at=started_at,
    )


@mcp.tool(annotations={"title": "Get Hotel Reviews (Google Hotels)", **READ_ANNOTATIONS})
async def hotels_get_reviews(
    property_token: Annotated[str, Field(description="Hotel property_token returned by hotels_search.")],
    sort_by: Annotated[
        Literal["most_helpful", "most_recent", "highest_score", "lowest_score"],
        Field(description="Sort order for guest reviews (default 'most_helpful')."),
    ] = "most_helpful",
    category_token: Annotated[
        str | None,
        Field(description="Optional topic category_token from hotels_get_property_details reviews_breakdown."),
    ] = None,
    source_number: Annotated[
        int | None,
        Field(
            description="Optional OTA source filter: 0=all, -1=Google, or a specific source_number from prior response."
        ),
    ] = None,
    hl: Annotated[
        str | None, Field(description="Interface language code (e.g. 'zh-cn', 'en'). Defaults to zh-cn.")
    ] = None,
    next_page_token: Annotated[
        str | None, Field(description="Pagination token returned by a previous hotels_get_reviews call.")
    ] = None,
    max_reviews: Annotated[int, Field(description="Maximum reviews to return per call (1-50, default 20).")] = 20,
) -> dict[str, Any]:
    """Fetch paginated guest reviews for a hotel property, supporting sort order, review topic category_token, and OTA source_number filtering (0=all, -1=Google, or specific source ID).
    Keywords: hotel reviews guest comments feedback ratings tripadvisor booking google hotels reviews.
    """
    tok = property_token.strip()
    if not tok:
        return {"isError": True, "error": "property_token must be non-empty."}

    clamped_max = max(1, min(int(max_reviews), 50))
    eff_hl = _resolve_hl(hl)

    params: dict[str, Any] = {
        "property_token": tok,
        "sort_by": _HOTEL_REVIEW_SORT_MAP[sort_by],
        "category_token": (category_token or "").strip() or None,
        "source_number": source_number,
        "hl": eff_hl,
        "next_page_token": (next_page_token or "").strip() or None,
    }

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search("google_hotels_reviews", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi hotel reviews lookup failed."}

    if raw.get("_no_results"):
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "property_token": tok,
                "sort_by": sort_by,
                "no_results": True,
                "message": str(raw.get("_message") or "No reviews found."),
                "returned_count": 0,
                "reviews": [],
                "next_page_token": None,
                "sources": [],
            },
            tool="hotels_get_reviews",
            cached=cached,
            started_at=started_at,
        )

    val_reviews = raw.get("reviews")
    raw_reviews: list[Any] = val_reviews if isinstance(val_reviews, list) else []
    reviews: list[dict[str, Any]] = []
    for rv in raw_reviews[:clamped_max]:
        if not isinstance(rv, dict):
            continue
        raw_user = rv.get("user")
        author_obj: dict[str, Any] = raw_user if isinstance(raw_user, dict) else {}
        body = str(rv.get("snippet") or rv.get("text") or "").strip()
        if len(body) > 800:
            body = body[:797] + "..."
        item: dict[str, Any] = {
            "source": rv.get("source", ""),
            "rating": rv.get("rating"),
            "date": rv.get("date", ""),
            "iso_date": rv.get("iso_date", ""),
            "author": author_obj.get("name") or rv.get("author", ""),
            "trip_type": rv.get("trip_type", ""),
            "text": body,
        }
        if rv.get("likes") is not None:
            item["likes"] = rv["likes"]
        resp_obj = rv.get("response")
        if isinstance(resp_obj, dict) and resp_obj.get("snippet"):
            reply = str(resp_obj["snippet"]).strip()
            item["owner_response"] = reply[:300] + ("..." if len(reply) > 300 else "")
        reviews.append(item)

    val_pag = raw.get("serpapi_pagination")
    pagination: dict[str, Any] = val_pag if isinstance(val_pag, dict) else {}
    return _attach_serpapi_usage(
        {
            "cached": cached,
            "property_token": tok,
            "sort_by": sort_by,
            "returned_count": len(reviews),
            "reviews": reviews,
            "next_page_token": pagination.get("next_page_token"),
            "sources": raw.get("sources") if isinstance(raw.get("sources"), list) else [],
        },
        tool="hotels_get_reviews",
        cached=cached,
        started_at=started_at,
    )


def _strip_noisy_fields(node: Any) -> Any:
    if isinstance(node, dict):
        cleaned: dict[str, Any] = {}
        for k, v in node.items():
            if k in _NOISY_SERPAPI_KEYS:
                continue
            if k == "thumbnail" and isinstance(v, str) and (len(v) > 150 or v.startswith("data:")):
                continue
            cleaned[k] = _strip_noisy_fields(v)
        return cleaned
    if isinstance(node, list):
        return [_strip_noisy_fields(item) for item in node]
    return node


def _normalize_selected_flight_legs(legs: Any) -> Any:
    if not isinstance(legs, list):
        return legs
    normalized: list[Any] = []
    for leg in legs:
        if not isinstance(leg, dict):
            normalized.append(leg)
            continue
        leg_copy = dict(leg)
        fn = leg_copy.get("flight_number")
        if isinstance(fn, str) and fn.strip():
            leg_copy["flight_number"] = "".join(fn.split()).upper()
        normalized.append(leg_copy)
    return normalized


def _strip_serpapi_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    excluded = {"search_metadata", "search_parameters", "serpapi_pagination", "serpapi_pagination_links"}
    top_filtered = {k: v for k, v in raw.items() if k not in excluded}
    stripped = _strip_noisy_fields(top_filtered)
    return stripped if isinstance(stripped, dict) else {}


def _md_table_cell(val: Any) -> str:
    if val is None or val == "":
        return "-"
    return str(val).replace("|", "\\|").replace("\n", " ").strip() or "-"


def _render_scholar_organic(results: list[Any]) -> list[str]:
    lines: list[str] = ["## organic_results"]
    idx = 0
    for item in results:
        if not isinstance(item, dict):
            continue
        idx += 1
        title = str(item.get("title") or "").strip()
        link = str(item.get("link") or "").strip()
        title_md = f"[{title}]({link})" if title and link else (title or link or "Untitled")
        pub_info = item.get("publication_info")
        pub_summary = str(pub_info.get("summary") or "").strip() if isinstance(pub_info, dict) else ""
        inline_links = item.get("inline_links")
        cited_total: Any = None
        if isinstance(inline_links, dict):
            cited_obj = inline_links.get("cited_by")
            if isinstance(cited_obj, dict):
                cited_total = cited_obj.get("total")
        snippet = str(item.get("snippet") or "").strip()
        meta_parts: list[str] = []
        if pub_summary:
            meta_parts.append(pub_summary)
        if cited_total is not None:
            meta_parts.append(f"Cited by: {cited_total}")
        header = f"{idx}. **{title_md}**"
        if meta_parts:
            header += f" — {' | '.join(meta_parts)}"
        lines.append(header)
        if snippet:
            lines.append(f"   {snippet}")
    lines.append("")
    return lines


def _render_travel_explore_table(section_name: str, rows: list[Any]) -> list[str]:
    lines: list[str] = [
        f"## {section_name}",
        "| Destination | Country | Flight | Hotel | Airline | Stops | Dates |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        if not isinstance(row, dict):
            continue
        dest = row.get("name") or row.get("destination") or row.get("arrival_airport") or ""
        country = row.get("country") or ""
        f_price = row.get("flight_price") if row.get("flight_price") is not None else row.get("price")
        h_price = row.get("hotel_price")
        airline = row.get("airline") or row.get("airline_code") or ""
        stops = row.get("number_of_stops") if row.get("number_of_stops") is not None else row.get("stops")
        start_d = str(row.get("start_date") or row.get("outbound_date") or "").strip()
        end_d = str(row.get("end_date") or row.get("return_date") or "").strip()
        dates = f"{start_d}..{end_d}" if start_d and end_d else (start_d or end_d)
        lines.append(
            f"| {_md_table_cell(dest)} | {_md_table_cell(country)} | {_md_table_cell(f_price)} | {_md_table_cell(h_price)} | {_md_table_cell(airline)} | {_md_table_cell(stops)} | {_md_table_cell(dates)} |"
        )
    lines.append("")
    return lines


def _render_raw_markdown(engine: str, cleaned: dict[str, Any]) -> str:
    lines: list[str] = [f"# SerpApi `{engine}` Result", ""]
    handled_keys: set[str] = {"pagination", "serpapi_pagination"}

    if engine == "google_scholar" and isinstance(cleaned.get("organic_results"), list):
        lines.extend(_render_scholar_organic(cleaned["organic_results"]))
        handled_keys.add("organic_results")
    elif engine == "google_travel_explore":
        for sec in ("destinations", "flights"):
            sec_val = cleaned.get(sec)
            if isinstance(sec_val, list) and sec_val:
                lines.extend(_render_travel_explore_table(sec, sec_val))
                handled_keys.add(sec)

    for key, val in cleaned.items():
        if key in handled_keys:
            continue
        if isinstance(val, (str, int, float, bool)) or val is None:
            lines.append(f"- **{key}**: {val}")
        else:
            rendered = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
            lines.append(f"## {key}")
            lines.append("```json")
            lines.append(rendered)
            lines.append("```")
            lines.append("")
    return "\n".join(lines).strip()


@mcp.tool(annotations={"title": "Raw SerpApi Search (Any Engine Fallback)", **READ_ANNOTATIONS})
async def serpapi_raw_search(
    engine: Annotated[
        str,
        Field(
            description="SerpApi engine name (e.g. 'google_scholar', 'google_scholar_author', 'google_scholar_cite', 'google_travel_explore', 'google_maps', 'google_local', 'google_events')."
        ),
    ],
    params: Annotated[
        dict[str, Any] | None,
        Field(
            description="Engine-specific query parameters dict (api_key and no_cache are stripped/managed by server). When raw output is large, pass SerpApi's native 'json_restrictor' in params to slim returned fields."
        ),
    ] = None,
    output: Annotated[
        Literal["json", "md"],
        Field(description="Output serialization format: 'json' (default) or 'md'."),
    ] = "json",
    max_chars: Annotated[
        int,
        Field(description="Maximum response character budget before truncation (500-32000, default 16000)."),
    ] = 16000,
) -> dict[str, Any]:
    """Generic fallback to query any SerpApi engine (e.g. google_scholar, google_scholar_author, google_scholar_cite, google_travel_explore, google_maps, google_local, google_events). Server injects SERPAPI_API_KEY (ignoring input api_key), strips metadata noise, and truncates output up to 32000 chars. When raw responses are large, pass SerpApi's native `json_restrictor` in `params` to keep only needed fields.
    Keywords: serpapi raw search generic engine fallback google scholar academic papers citations author profile h-index cite bibtex travel explore flexible dates cheap destinations anywhere google maps local attractions events restaurants.
    """
    clean_engine = engine.strip()
    if not clean_engine:
        return {"isError": True, "error": "engine must be a non-empty SerpApi engine name."}

    clamped_max = max(500, min(int(max_chars), 32000))
    safe_params = dict(params or {})
    safe_params.pop("api_key", None)
    safe_params.pop("engine", None)
    safe_params.pop("no_cache", None)

    started_at = time.monotonic()
    raw, cached, req_err = await _serpapi_search(clean_engine, safe_params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or f"SerpApi raw search failed for engine '{clean_engine}'."}

    if raw.get("_no_results"):
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "engine": clean_engine,
                "output": output,
                "no_results": True,
                "message": str(raw.get("_message") or "No results returned."),
                "data": {},
            },
            tool="serpapi_raw_search",
            cached=cached,
            started_at=started_at,
        )

    cleaned = _strip_serpapi_metadata(raw)

    if output == "md":
        md = _render_raw_markdown(clean_engine, cleaned)
        truncated = len(md) > clamped_max
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "engine": clean_engine,
                "output": "md",
                "truncated": truncated,
                "content": truncate_text(
                    md,
                    max_chars=clamped_max,
                    hint="Pass SerpApi json_restrictor in params to slim fields, narrow query params, or raise max_chars up to 32000.",
                ),
            },
            tool="serpapi_raw_search",
            cached=cached,
            started_at=started_at,
        )

    serialized = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) <= clamped_max:
        return _attach_serpapi_usage(
            {
                "cached": cached,
                "engine": clean_engine,
                "output": "json",
                "truncated": False,
                "data": cleaned,
            },
            tool="serpapi_raw_search",
            cached=cached,
            started_at=started_at,
        )

    return _attach_serpapi_usage(
        {
            "cached": cached,
            "engine": clean_engine,
            "output": "json",
            "truncated": True,
            "content": truncate_text(
                serialized,
                max_chars=clamped_max,
                hint="Pass SerpApi json_restrictor in params to slim fields, narrow query params, or raise max_chars up to 32000.",
            ),
        },
        tool="serpapi_raw_search",
        cached=cached,
        started_at=started_at,
    )


@mcp.tool(annotations={"title": "Check SerpApi Account Quota & Cache Stats", **READ_ANNOTATIONS})
async def serpapi_check_account() -> dict[str, Any]:
    """Check SerpApi monthly plan quota, multi-key pool failover status, remaining searches, hourly rate limit (0 quota cost via /account.json), and local LRU cache hit statistics.
    Keywords: serpapi account quota usage remaining searches monthly plan rate limit pool keys failover cache stats diagnostics.
    """
    global _account_status_cache
    account = await _fetch_serpapi_account()
    _account_status_cache = (time.monotonic(), account)
    if not account.get("ok"):
        out: dict[str, Any] = {
            "isError": True,
            "error": str(account.get("error") or "Unable to fetch SerpApi account status."),
            "local_cache": _cache.stats(),
        }
        if account.get("accounts"):
            out["active_slot"] = account.get("active_slot", 0)
            out["total_accounts"] = account.get("total_accounts", 0)
            out["accounts"] = account.get("accounts", [])
        return out
    return {
        "active_slot": account.get("active_slot", 1),
        "total_accounts": account.get("total_accounts", 1),
        "accounts": account.get("accounts", []),
        "account_status": account.get("account_status", ""),
        "plan_name": account.get("plan_name", ""),
        "plan_renewal_date": account.get("plan_renewal_date"),
        "reset_source": account.get("reset_source"),
        "searches_per_month": account.get("searches_per_month"),
        "this_month_usage": account.get("this_month_usage"),
        "extra_credits": account.get("extra_credits"),
        "total_searches_left": account.get("total_searches_left"),
        "account_rate_limit_per_hour": account.get("account_rate_limit_per_hour"),
        "this_hour_searches": account.get("this_hour_searches"),
        "local_cache": _cache.stats(),
    }


# ---------------------------------------------------------------------------
# Internal Status & ASGI App
# ---------------------------------------------------------------------------


@mcp.custom_route("/internal/status", methods=["GET"])
async def internal_status(request: Request) -> JSONResponse:
    refresh = is_truthy_query_param(request.query_params.get("refresh"))
    serpapi_account = await _get_cached_serpapi_account(refresh=refresh)
    return JSONResponse(
        {
            "ok": True,
            "service": "travel",
            "uptime_seconds": max(0, int(time.monotonic() - _SERVER_START_MONO)),
            "git_commit": _get_git_short_sha(),
            "cache": _cache.stats(),
            "serpapi_account": serpapi_account,
        }
    )


def create_http_app():
    return create_mcp_http_app(mcp, service_name="travel", close_clients=_close_loop_clients)


if __name__ == "__main__":
    uvicorn.run(create_http_app(), host="127.0.0.1", port=8104)
