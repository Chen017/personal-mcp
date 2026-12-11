from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any, Literal
from weakref import WeakKeyDictionary

import httpx
import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.server.transforms.search.base import serialize_tools_for_output_markdown
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from common.guard import MCPTelemetryMiddleware
from common.utils import format_http_error, truncate_text

load_dotenv()

READ_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "openWorldHint": True,
}

PINNED_TOOLS = [
    "flights_search",
    "flights_get_return_flights",
    "flights_get_booking_options",
    "hotels_search",
    "hotels_get_property_details",
]

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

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


def _api_base_url() -> str:
    return os.getenv("SERPAPI_API_BASE_URL", "https://serpapi.com").strip().rstrip("/") or "https://serpapi.com"


def _serpapi_api_key() -> str:
    val = os.getenv("SERPAPI_API_KEY", "").strip()
    if not val or val.startswith("replace_with_") or "xxxx" in val.lower():
        return ""
    return val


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
Personal Travel & SerpApi MCP server (机票酒店比价 / Google Flights & Google Hotels 实时检索工具):
Directly search live flights (one-way & round-trip with multi-airport IATA codes, cabin, stops, airline filters, price insights), fetch matching return flights, compare full-platform flight booking options across regions (`gl` such as `cn`/`hk`/`us`/`il` and `currency`), search hotels with live nightly/total rates and filters, and inspect full hotel property details with multi-OTA price comparisons.

All tools are read-only and support per-call `gl` and `currency` overrides for cross-region price checks.
For hidden specialized tools, always pass ENGLISH keywords to `search_tools`, then invoke via `call_tool`:
- Hotel flexible dates & daily rates: price calendar across a date range with cheapest days (`hotels_price_calendar`).
- Hotel guest reviews: paginated reviews sorted by helpfulness/date/score with source or topic filters (`hotels_get_reviews`).
- Generic SerpApi fallback: query any SerpApi engine such as `google_maps`, `google_local`, or `google_events` (`serpapi_raw_search`).
- Account & cache diagnostics: check monthly SerpApi quota, remaining searches, hourly rate limit, and local cache stats (`serpapi_check_account`).
""".strip()


SERVER_INSTRUCTIONS = _build_server_instructions()

mcp = FastMCP(
    name="Travel SerpApi",
    instructions=SERVER_INSTRUCTIONS,
    transforms=[
        BM25SearchTransform(
            max_results=6,
            always_visible=PINNED_TOOLS,
            search_tool_name="search_tools",
            call_tool_name="call_tool",
            search_result_serializer=serialize_tools_for_output_markdown,
        )
    ],
)

_loop_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[str, httpx.AsyncClient]] = WeakKeyDictionary()
_test_transport: httpx.AsyncBaseTransport | None = None
_SERVER_START_MONO = time.monotonic()
_cached_git_sha: str | None = None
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


_cache = _TravelLRUCache()


def set_test_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Test helper to inject a mock httpx transport and clear caches."""
    global _test_transport, _account_status_cache
    _test_transport = transport
    _loop_clients.clear()
    _cache.clear()
    _account_status_cache = None


def _get_git_short_sha() -> str:
    global _cached_git_sha
    if _cached_git_sha is not None:
        return _cached_git_sha
    repo_root = Path(__file__).resolve().parents[1]
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            text=True,
            timeout=1.0,
            stderr=subprocess.DEVNULL,
        ).strip()
        _cached_git_sha = out or "unknown"
    except Exception:
        _cached_git_sha = "unknown"
    return _cached_git_sha


def _get_http_client() -> httpx.AsyncClient:
    base_url = _api_base_url()
    loop = asyncio.get_running_loop()
    cached = _loop_clients.get(loop)
    if cached and cached[0] == base_url and not cached[1].is_closed:
        return cached[1]
    if cached and not cached[1].is_closed:
        try:
            loop.create_task(cached[1].aclose())
        except RuntimeError:
            pass
    client = httpx.AsyncClient(
        base_url=base_url,
        timeout=httpx.Timeout(30.0, connect=10.0),
        transport=_test_transport,
        headers={"Accept": "application/json", "User-Agent": "Personal-MCP-Travel/1.0"},
    )
    _loop_clients[loop] = (base_url, client)
    return client


async def _close_loop_clients(loop: asyncio.AbstractEventLoop | None = None) -> None:
    target_loop = loop or asyncio.get_running_loop()
    cached = _loop_clients.pop(target_loop, None)
    if cached and not cached[1].is_closed:
        try:
            await cached[1].aclose()
        except Exception:
            pass


def _parse_iso_date(raw: str, field_name: str) -> tuple[date | None, str | None]:
    cleaned = (raw or "").strip()
    if not _DATE_RE.match(cleaned):
        return None, f"Invalid {field_name} '{raw}': expected YYYY-MM-DD."
    try:
        return date.fromisoformat(cleaned), None
    except ValueError:
        return None, f"Invalid calendar date for {field_name} '{raw}'."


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


async def _serpapi_search(
    engine: str,
    params: dict[str, Any],
    *,
    use_cache: bool = True,
) -> tuple[dict[str, Any] | None, bool, str | None]:
    """Execute a SerpApi /search.json call with LRU+TTL cache and single-flight dedup."""
    api_key = _serpapi_api_key()
    if not api_key:
        return None, False, "SERPAPI_API_KEY is not configured in .env."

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
        except Exception as exc:
            return None, False, format_http_error("SerpApi", exc)

    async def _do_fetch() -> dict[str, Any]:
        client = _get_http_client()
        query = {**req_params, "api_key": api_key}
        resp = await client.get("/search.json", params=query)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            raise ValueError("Unexpected non-object JSON response from SerpApi.")
        if payload.get("error"):
            raise ValueError(str(payload["error"]))
        return payload

    if use_cache:
        _cache.misses += 1

    task = asyncio.create_task(_do_fetch())
    _cache._in_flight[cache_key] = task

    def _cleanup(done: asyncio.Task[dict[str, Any]]) -> None:
        if _cache._in_flight.get(cache_key) is done:
            _cache._in_flight.pop(cache_key, None)

    task.add_done_callback(_cleanup)

    try:
        data = await asyncio.shield(task)
    except Exception as exc:
        return None, False, format_http_error("SerpApi", exc)

    if use_cache:
        _cache.set(cache_key, data)
    return data, False, None


async def _fetch_serpapi_account() -> dict[str, Any]:
    api_key = _serpapi_api_key()
    if not api_key:
        return {
            "configured": False,
            "ok": False,
            "error": "SERPAPI_API_KEY is not configured.",
        }
    try:
        client = _get_http_client()
        resp = await client.get("/account.json", params={"api_key": api_key})
        resp.raise_for_status()
        raw = resp.json() if resp.content else {}
        if not isinstance(raw, dict):
            return {"configured": True, "ok": False, "error": "Unexpected account response."}
        return {
            "configured": True,
            "ok": True,
            "plan_name": raw.get("plan_name", ""),
            "searches_per_month": raw.get("searches_per_month"),
            "this_month_usage": raw.get("this_month_usage"),
            "total_searches_left": raw.get("total_searches_left"),
            "account_rate_limit_per_hour": raw.get("account_rate_limit_per_hour"),
            "this_hour_searches": raw.get("this_hour_searches"),
            "error": "",
        }
    except Exception as exc:
        return {
            "configured": True,
            "ok": False,
            "error": format_http_error("SerpApi", exc),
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
    if isinstance(leg.get("extensions"), list) and leg["extensions"]:
        out["extensions"] = leg["extensions"][:6]
    return out


def _slim_itinerary(item: dict[str, Any]) -> dict[str, Any]:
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
    if isinstance(item.get("extensions"), list) and item["extensions"]:
        out["extensions"] = item["extensions"][:6]
    if item.get("departure_token"):
        out["departure_token"] = item["departure_token"]
    if item.get("booking_token"):
        out["booking_token"] = item["booking_token"]
    return out


def _slim_price_insights(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("lowest_price", "price_level", "typical_price_range"):
        if key in raw:
            out[key] = raw[key]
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
    if booking_req.get("url"):
        out["booking_url"] = booking_req["url"]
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


def _slim_hotel_property(prop: dict[str, Any]) -> dict[str, Any]:
    amenities = [a for a in (prop.get("amenities") or []) if isinstance(a, str)]
    lower_amenities = " ".join(amenities).lower()
    free_cancel = bool(prop.get("free_cancellation")) or ("free cancellation" in lower_amenities)
    free_breakfast = ("free breakfast" in lower_amenities) or ("breakfast" in lower_amenities)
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


def _slim_hotel_price_offer(offer: dict[str, Any]) -> dict[str, Any]:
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
    if offer.get("link"):
        out["link"] = offer["link"]
    if isinstance(offer.get("remarks"), list) and offer["remarks"]:
        out["remarks"] = offer["remarks"][:5]
    raw_rooms = offer.get("rooms")
    if isinstance(raw_rooms, list) and raw_rooms:
        rooms = []
        for rm in raw_rooms[:8]:
            if not isinstance(rm, dict):
                continue
            rooms.append(
                {
                    "name": rm.get("name", ""),
                    "num_guests": rm.get("num_guests"),
                    "rate_per_night": _slim_rate(rm.get("rate_per_night")),
                    "total_rate": _slim_rate(rm.get("total_rate")),
                    **({"link": rm["link"]} if rm.get("link") else {}),
                }
            )
        out["rooms"] = rooms
    return out


# ---------------------------------------------------------------------------
# Pinned Tools (5)
# ---------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Search Flights (Google Flights)", **READ_ANNOTATIONS})
async def flights_search(
    origin: str,
    destination: str,
    outbound_date: str,
    return_date: str | None = None,
    cabin: Literal["economy", "premium_economy", "business", "first"] = "economy",
    stops: Literal["any", "nonstop", "one_stop", "two_stops"] = "any",
    sort_by: Literal["top", "price", "duration", "departure_time", "arrival_time", "emissions"] = "top",
    include_airlines: str | None = None,
    exclude_airlines: str | None = None,
    max_price: int | None = None,
    max_duration: int | None = None,
    bags: int | None = None,
    adults: int = 1,
    children: int = 0,
    currency: str | None = None,
    gl: str | None = None,
    hl: str | None = None,
    deep_search: bool = False,
) -> dict[str, Any]:
    """Search real-time flights on Google Flights (one-way or round-trip, supporting comma-separated multi-airport IATA or /m/ codes, cabin, stops, airline filters, and cross-region gl/currency pricing).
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

    raw, cached, req_err = await _serpapi_search("google_flights", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi flight search failed."}

    best = [_slim_itinerary(it) for it in (raw.get("best_flights") or []) if isinstance(it, dict)]
    other = [_slim_itinerary(it) for it in (raw.get("other_flights") or []) if isinstance(it, dict)]

    return {
        "cached": cached,
        "query": {
            "origin": dep_id,
            "destination": arr_id,
            "outbound_date": outbound_date.strip(),
            "return_date": clean_return or None,
            "trip_type": "round_trip" if trip_type == 1 else "one_way",
            "cabin": cabin,
            "currency": eff_currency,
            "gl": eff_gl,
            "hl": eff_hl,
        },
        "price_insights": _slim_price_insights(raw.get("price_insights")),
        "best_flights": best,
        "other_flights": other,
    }


@mcp.tool(annotations={"title": "Get Return Flights (Round-Trip Step 2)", **READ_ANNOTATIONS})
async def flights_get_return_flights(
    departure_token: str,
    origin: str,
    destination: str,
    outbound_date: str,
    return_date: str,
    cabin: Literal["economy", "premium_economy", "business", "first"] = "economy",
    adults: int = 1,
    children: int = 0,
    currency: str | None = None,
    gl: str | None = None,
    hl: str | None = None,
    deep_search: bool = False,
) -> dict[str, Any]:
    """Fetch matching return flights and final booking_token for a selected outbound flight (round-trip step 2 using departure_token from flights_search).
    Keywords: return flights departure token round trip second leg booking token google flights.
    """
    tok = departure_token.strip()
    if not tok:
        return {"isError": True, "error": "departure_token must be non-empty."}

    dep_id = origin.strip().upper() if not origin.strip().startswith("/m/") else origin.strip()
    arr_id = destination.strip().upper() if not destination.strip().startswith("/m/") else destination.strip()
    if not dep_id or not arr_id:
        return {"isError": True, "error": "origin and destination must be non-empty."}

    out_d, err = _parse_iso_date(outbound_date, "outbound_date")
    if err or out_d is None:
        return {"isError": True, "error": err or "Invalid outbound_date."}
    ret_d, ret_err = _parse_iso_date(return_date, "return_date")
    if ret_err or ret_d is None:
        return {"isError": True, "error": ret_err or "Invalid return_date."}
    if ret_d < out_d:
        return {"isError": True, "error": "return_date must be on or after outbound_date."}
    if adults < 1 or children < 0:
        return {"isError": True, "error": "adults must be >= 1 and children must be >= 0."}

    eff_currency = _resolve_currency(currency)
    eff_gl = _resolve_gl(gl)
    eff_hl = _resolve_hl(hl)

    params: dict[str, Any] = {
        "departure_token": tok,
        "departure_id": dep_id,
        "arrival_id": arr_id,
        "outbound_date": outbound_date.strip(),
        "return_date": return_date.strip(),
        "type": 1,
        "travel_class": _CABIN_MAP[cabin],
        "adults": adults,
        "children": children if children > 0 else None,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
        "deep_search": deep_search,
    }

    raw, cached, req_err = await _serpapi_search("google_flights", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi return flights lookup failed."}

    best = [_slim_itinerary(it) for it in (raw.get("best_flights") or []) if isinstance(it, dict)]
    other = [_slim_itinerary(it) for it in (raw.get("other_flights") or []) if isinstance(it, dict)]

    return {
        "cached": cached,
        "query": {
            "origin": dep_id,
            "destination": arr_id,
            "outbound_date": outbound_date.strip(),
            "return_date": return_date.strip(),
            "cabin": cabin,
            "currency": eff_currency,
            "gl": eff_gl,
            "hl": eff_hl,
        },
        "price_insights": _slim_price_insights(raw.get("price_insights")),
        "best_flights": best,
        "other_flights": other,
    }


@mcp.tool(annotations={"title": "Get Flight Booking Options & Cross-Region Prices", **READ_ANNOTATIONS})
async def flights_get_booking_options(
    booking_token: str | None = None,
    selected_flights: list[dict[str, Any]] | None = None,
    currency: str | None = None,
    gl: str | None = None,
    hl: str | None = None,
    deep_search: bool = False,
) -> dict[str, Any]:
    """Compare live airline & OTA booking options and fare classes for a chosen flight itinerary using booking_token OR selected_flights, with independent gl (e.g. hk/us/il/cn) and currency switching.
    Keywords: flight booking options airline direct ota fare prices baggage rules cross region gl currency.
    """
    tok = (booking_token or "").strip()
    has_tok = bool(tok)
    has_sel = bool(selected_flights)
    if has_tok == has_sel:
        return {
            "isError": True,
            "error": "Provide exactly one of booking_token or selected_flights (mutually exclusive).",
        }

    eff_currency = _resolve_currency(currency)
    eff_gl = _resolve_gl(gl)
    eff_hl = _resolve_hl(hl)

    params: dict[str, Any] = {
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
        "deep_search": deep_search,
    }
    if has_tok:
        params["booking_token"] = tok
    else:
        params["selected_flights_json"] = json.dumps(selected_flights, ensure_ascii=False, separators=(",", ":"))

    raw, cached, req_err = await _serpapi_search("google_flights", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi booking options lookup failed."}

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
    slim_selected = [_slim_itinerary(it) for it in raw_selected if isinstance(it, dict)]

    return {
        "cached": cached,
        "currency": eff_currency,
        "gl": eff_gl,
        "hl": eff_hl,
        "selected_flights": slim_selected,
        "baggage_prices": raw.get("baggage_prices") or {},
        "booking_options": booking_options,
    }


@mcp.tool(annotations={"title": "Search Hotels (Google Hotels)", **READ_ANNOTATIONS})
async def hotels_search(
    query: str,
    check_in_date: str,
    check_out_date: str,
    adults: int = 1,
    children: int = 0,
    children_ages: str | None = None,
    sort_by: Literal["relevance", "lowest_price", "highest_rating", "most_reviewed"] = "relevance",
    min_price: int | None = None,
    max_price: int | None = None,
    min_rating: Literal["any", "3.5", "4.0", "4.5"] = "any",
    hotel_class: str | None = None,
    free_cancellation: bool = False,
    vacation_rentals: bool = False,
    currency: str | None = None,
    gl: str | None = None,
    hl: str | None = None,
    next_page_token: str | None = None,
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

    raw, cached, req_err = await _serpapi_search("google_hotels", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi hotel search failed."}

    properties = [_slim_hotel_property(p) for p in (raw.get("properties") or []) if isinstance(p, dict)]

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
        "query": {
            "q": q,
            "check_in_date": check_in_date.strip(),
            "check_out_date": check_out_date.strip(),
            "nights": (out_d - in_d).days,
            "adults": adults,
            "currency": eff_currency,
            "gl": eff_gl,
            "hl": eff_hl,
        },
        "total_results": (raw.get("search_information") or {}).get("total_results"),
        "properties": properties,
        "next_page_token": pagination.get("next_page_token"),
    }
    if non_matching_list:
        out["non_matching_total"] = len(non_matching_list)
        out["non_matching_properties"] = non_matching_summary
    return out


@mcp.tool(annotations={"title": "Get Hotel Property Details & OTA Prices", **READ_ANNOTATIONS})
async def hotels_get_property_details(
    property_token: str,
    check_in_date: str,
    check_out_date: str,
    adults: int = 1,
    children: int = 0,
    children_ages: str | None = None,
    currency: str | None = None,
    gl: str | None = None,
    hl: str | None = None,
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

    raw, cached, req_err = await _serpapi_search("google_hotels", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi hotel property details lookup failed."}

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

    featured_prices = [_slim_hotel_price_offer(o) for o in (raw.get("featured_prices") or []) if isinstance(o, dict)]
    prices = [_slim_hotel_price_offer(o) for o in (raw.get("prices") or []) if isinstance(o, dict)]

    return {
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


# ---------------------------------------------------------------------------
# BM25 Hidden Tools (4)
# ---------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Hotel Price Calendar (Daily Lowest Rates)", **READ_ANNOTATIONS})
async def hotels_price_calendar(
    property_token: str,
    start_date: str,
    end_date: str,
    adults: int = 1,
    currency: str | None = None,
    gl: str | None = None,
    hl: str | None = None,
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

    raw, cached, req_err = await _serpapi_search("google_hotels_price_calendar", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi hotel price calendar lookup failed."}

    raw_days = raw.get("prices") or raw.get("calendar") or raw.get("daily_prices") or []
    days: list[dict[str, Any]] = []
    priced_days: list[tuple[float, dict[str, Any]]] = []
    if isinstance(raw_days, list):
        for item in raw_days:
            if not isinstance(item, dict):
                continue
            price_val = item.get("extracted_price")
            if price_val is None and isinstance(item.get("price"), (int, float)):
                price_val = item["price"]
            before_tax_val = item.get("extracted_price_before_taxes")
            if before_tax_val is None and isinstance(item.get("price_before_taxes"), (int, float)):
                before_tax_val = item["price_before_taxes"]

            day_entry: dict[str, Any] = {
                "date": item.get("date") or item.get("check_in_date") or "",
                "price": item.get("price"),
                "extracted_price": price_val,
                "price_before_taxes": item.get("price_before_taxes"),
                "extracted_price_before_taxes": before_tax_val,
                "available": item.get("available", price_val is not None),
            }
            days.append(day_entry)
            if isinstance(price_val, (int, float)) and not isinstance(price_val, bool):
                priced_days.append((float(price_val), day_entry))

    priced_days.sort(key=lambda pair: (pair[0], str(pair[1].get("date", ""))))
    min_price = priced_days[0][0] if priced_days else None
    max_price = priced_days[-1][0] if priced_days else None
    cheapest_5 = [entry for _, entry in priced_days[:5]]

    return {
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
    }


@mcp.tool(annotations={"title": "Get Hotel Reviews (Google Hotels)", **READ_ANNOTATIONS})
async def hotels_get_reviews(
    property_token: str,
    sort_by: Literal["most_helpful", "most_recent", "highest_score", "lowest_score"] = "most_helpful",
    category_token: str | None = None,
    source_number: int | None = None,
    hl: str | None = None,
    next_page_token: str | None = None,
    max_reviews: int = 20,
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

    raw, cached, req_err = await _serpapi_search("google_hotels_reviews", params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or "SerpApi hotel reviews lookup failed."}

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
    return {
        "cached": cached,
        "property_token": tok,
        "sort_by": sort_by,
        "returned_count": len(reviews),
        "reviews": reviews,
        "next_page_token": pagination.get("next_page_token"),
        "sources": raw.get("sources") if isinstance(raw.get("sources"), list) else [],
    }


def _strip_serpapi_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v for k, v in raw.items() if k not in {"search_metadata", "search_parameters", "serpapi_pagination_links"}
    }


def _render_raw_markdown(engine: str, cleaned: dict[str, Any]) -> str:
    lines: list[str] = [f"# SerpApi `{engine}` Result", ""]
    for key, val in cleaned.items():
        if isinstance(val, (str, int, float, bool)) or val is None:
            lines.append(f"- **{key}**: {val}")
        else:
            rendered = json.dumps(val, ensure_ascii=False, indent=2)
            lines.append(f"## {key}")
            lines.append("```json")
            lines.append(rendered)
            lines.append("```")
            lines.append("")
    return "\n".join(lines).strip()


@mcp.tool(annotations={"title": "Raw SerpApi Search (Any Engine Fallback)", **READ_ANNOTATIONS})
async def serpapi_raw_search(
    engine: str,
    params: dict[str, Any] | None = None,
    output: Literal["json", "md"] = "json",
    max_chars: int = 16000,
) -> dict[str, Any]:
    """Generic fallback to query any SerpApi engine (e.g. google_maps, google_local, google_events, google_travel_explore). Server injects SERPAPI_API_KEY (ignoring input api_key), strips metadata noise, and truncates output up to 32000 chars.
    Keywords: serpapi raw search generic engine fallback google maps local attractions events restaurants explore.
    """
    clean_engine = engine.strip()
    if not clean_engine:
        return {"isError": True, "error": "engine must be a non-empty SerpApi engine name."}

    clamped_max = max(500, min(int(max_chars), 32000))
    safe_params = dict(params or {})
    safe_params.pop("api_key", None)
    safe_params.pop("engine", None)
    safe_params.pop("no_cache", None)

    raw, cached, req_err = await _serpapi_search(clean_engine, safe_params)
    if req_err or raw is None:
        return {"isError": True, "error": req_err or f"SerpApi raw search failed for engine '{clean_engine}'."}

    cleaned = _strip_serpapi_metadata(raw)

    if output == "md":
        md = _render_raw_markdown(clean_engine, cleaned)
        truncated = len(md) > clamped_max
        return {
            "cached": cached,
            "engine": clean_engine,
            "output": "md",
            "truncated": truncated,
            "content": truncate_text(
                md, max_chars=clamped_max, hint="Narrow query params or raise max_chars up to 32000."
            ),
        }

    serialized = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) <= clamped_max:
        return {
            "cached": cached,
            "engine": clean_engine,
            "output": "json",
            "truncated": False,
            "data": cleaned,
        }

    return {
        "cached": cached,
        "engine": clean_engine,
        "output": "json",
        "truncated": True,
        "content": truncate_text(
            serialized,
            max_chars=clamped_max,
            hint="Narrow query params or raise max_chars up to 32000.",
        ),
    }


@mcp.tool(annotations={"title": "Check SerpApi Account Quota & Cache Stats", **READ_ANNOTATIONS})
async def serpapi_check_account() -> dict[str, Any]:
    """Check SerpApi monthly plan quota, remaining searches, hourly rate limit (0 quota cost via /account.json), and local LRU cache hit statistics.
    Keywords: serpapi account quota usage remaining searches monthly plan rate limit cache stats diagnostics.
    """
    account = await _fetch_serpapi_account()
    if not account.get("ok"):
        return {
            "isError": True,
            "error": str(account.get("error") or "Unable to fetch SerpApi account status."),
            "local_cache": _cache.stats(),
        }
    return {
        "plan_name": account.get("plan_name", ""),
        "searches_per_month": account.get("searches_per_month"),
        "this_month_usage": account.get("this_month_usage"),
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
    refresh = request.query_params.get("refresh", "") in {"1", "true", "yes"}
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
    app = mcp.http_app(
        path="/mcp",
        stateless_http=True,
        middleware=[Middleware(MCPTelemetryMiddleware, service_name="travel")],
    )
    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _wrapped_lifespan(starlette_app: Any):
        async with inner_lifespan(starlette_app):
            try:
                yield
            finally:
                await _close_loop_clients()

    app.router.lifespan_context = _wrapped_lifespan
    return app


if __name__ == "__main__":
    uvicorn.run(create_http_app(), host="127.0.0.1", port=8104)
