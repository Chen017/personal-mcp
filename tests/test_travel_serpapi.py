from __future__ import annotations

import asyncio
import base64
import json
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastmcp import Client

from common.telemetry import get_telemetry_store, reset_telemetry_stores
from servers import travel_serpapi


@pytest.fixture(autouse=True)
def isolated_travel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "telemetry.db"
    monkeypatch.setenv("TELEMETRY_DB_PATH", str(db_file))
    monkeypatch.setenv("SERPAPI_API_KEY", "test_serpapi_secret_key_12345")
    monkeypatch.setenv("SERPAPI_API_BASE_URL", "https://serpapi.com")
    monkeypatch.setenv("TRAVEL_DEFAULT_CURRENCY", "CNY")
    monkeypatch.setenv("TRAVEL_DEFAULT_GL", "cn")
    monkeypatch.setenv("TRAVEL_DEFAULT_HL", "zh-cn")
    monkeypatch.setenv("TRAVEL_CACHE_TTL_SECONDS", "1800")
    monkeypatch.setenv("TRAVEL_CACHE_MAX_ENTRIES", "64")
    reset_telemetry_stores()
    travel_serpapi.set_test_transport(None)
    yield
    reset_telemetry_stores()
    travel_serpapi.set_test_transport(None)


def _parse_payload(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    for item in getattr(result, "content", []) or []:
        txt = getattr(item, "text", None)
        if isinstance(txt, str):
            parsed = json.loads(txt)
            if isinstance(parsed, dict):
                return parsed
    raise AssertionError(f"Unexpected tool output: {result!r}")


@pytest.mark.asyncio
async def test_flights_search_return_and_booking_options() -> None:
    captured_queries: list[dict[str, str]] = []

    class _MockSerpTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            captured_queries.append(qs)
            assert "no_cache" not in qs

            if qs.get("booking_token") or qs.get("selected_flights_json"):
                return httpx.Response(
                    200,
                    json={
                        "search_metadata": {
                            "id": "meta-book",
                            "google_flights_url": "https://www.google.com/travel/flights?hl=en&gl=il&curr=ILS&tfs=EXAMPLE",
                        },
                        "selected_flights": [
                            {
                                "flights": [
                                    {
                                        "departure_airport": {
                                            "id": "HKG",
                                            "name": "Hong Kong",
                                            "time": "2027-02-15 21:00",
                                        },
                                        "arrival_airport": {
                                            "id": "TLV",
                                            "name": "Tel Aviv",
                                            "time": "2027-02-16 03:30",
                                        },
                                        "duration": 690,
                                        "airline": "El Al",
                                        "flight_number": "LY 76",
                                        "airplane": "Boeing 787-9",
                                        "travel_class": "Economy",
                                        "legroom": "31 in",
                                    }
                                ],
                                "total_duration": 690,
                                "price": 5200,
                            }
                        ],
                        "baggage_prices": {"together": ["1 free carry-on", "1st checked bag: ¥600"]},
                        "booking_options": [
                            {
                                "together": {
                                    "book_with": "El Al",
                                    "airline": True,
                                    "marketed_as": ["LY 76"],
                                    "option_title": "Lite",
                                    "price": 5200,
                                    "local_prices": [{"currency": "HKD", "price": 5600}],
                                    "baggage_prices": ["1 carry-on"],
                                    "extensions": ["Paid seat selection", "No refund"],
                                    "booking_request": {
                                        "url": "https://www.google.com/travel/clk/f?u=123",
                                        "post_data": "BASE64_HUGE_BLOB_" + ("A" * 2000),
                                    },
                                }
                            },
                            {
                                "separate_tickets": True,
                                "departing": {
                                    "book_with": "Trip.com",
                                    "airline": False,
                                    "option_title": "Standard",
                                    "price": 2600,
                                    "booking_request": {"url": "https://trip.example/dep", "post_data": "SECRET_POST"},
                                },
                                "returning": {
                                    "book_with": "Booking.com",
                                    "airline": False,
                                    "option_title": "Flex",
                                    "price": 2750,
                                    "booking_request": {
                                        "url": "https://booking.example/ret",
                                        "post_data": "SECRET_POST2",
                                    },
                                },
                            },
                        ],
                    },
                )

            if qs.get("departure_token"):
                return httpx.Response(
                    200,
                    json={
                        "search_metadata": {"id": "meta-ret"},
                        "best_flights": [
                            {
                                "flights": [
                                    {
                                        "departure_airport": {
                                            "id": "TLV",
                                            "name": "Tel Aviv",
                                            "time": "2027-06-20 22:00",
                                        },
                                        "arrival_airport": {
                                            "id": "HKG",
                                            "name": "Hong Kong",
                                            "time": "2027-06-21 13:30",
                                        },
                                        "duration": 630,
                                        "airline": "El Al",
                                        "flight_number": "LY 75",
                                        "airplane": "Boeing 787-9",
                                        "travel_class": "Economy",
                                        "legroom": "31 in",
                                    }
                                ],
                                "total_duration": 630,
                                "price": 5200,
                                "booking_token": "bk_tok_final_1",
                            }
                        ],
                        "other_flights": [],
                    },
                )

            return httpx.Response(
                200,
                json={
                    "search_metadata": {"id": "meta-1", "raw_html_file": "https://ignored"},
                    "price_insights": {
                        "lowest_price": 4980,
                        "price_level": "typical",
                        "typical_price_range": [4500, 6200],
                        "price_history": [[1700000000, 5000]] * 50,
                    },
                    "best_flights": [
                        {
                            "flights": [
                                {
                                    "departure_airport": {"id": "HKG", "name": "Hong Kong", "time": "2027-02-15 21:00"},
                                    "arrival_airport": {"id": "TLV", "name": "Tel Aviv", "time": "2027-02-16 03:30"},
                                    "duration": 690,
                                    "airline": "El Al",
                                    "airline_logo": "https://logo.ignored/ly.png",
                                    "flight_number": "LY 76",
                                    "airplane": "Boeing 787-9",
                                    "travel_class": "Economy",
                                    "legroom": "31 in",
                                }
                            ],
                            "total_duration": 690,
                            "price": 5200,
                            "type": "Round trip",
                            "departure_token": "dep_tok_1",
                        }
                    ],
                    "other_flights": [],
                },
            )

    travel_serpapi.set_test_transport(_MockSerpTransport())

    async with Client(travel_serpapi.mcp) as client:
        # 1. Round-trip search with filters & cross-region gl/currency
        res1 = _parse_payload(
            await client.call_tool(
                "flights_search",
                {
                    "origin": "hkg,szx",
                    "destination": "tlv",
                    "outbound_date": "2027-02-15",
                    "return_date": "2027-06-20",
                    "cabin": "business",
                    "stops": "nonstop",
                    "sort_by": "duration",
                    "include_airlines": "LY,CX",
                    "max_price": 12000,
                    "currency": "HKD",
                    "gl": "hk",
                },
            )
        )
        assert res1["cached"] is False
        assert "search_metadata" not in res1
        assert "total_searches_left" not in json.dumps(res1)
        dep_handle = res1["best_flights"][0]["departure_token"]
        assert dep_handle.startswith("dt_") and len(dep_handle) == 11
        assert "airline_logo" not in json.dumps(res1)
        assert res1["price_insights"]["lowest_price"] == 4980
        assert "price_history" not in res1["price_insights"]

        q0 = captured_queries[0]
        assert q0["engine"] == "google_flights"
        assert q0["departure_id"] == "HKG,SZX"
        assert q0["arrival_id"] == "TLV"
        assert q0["type"] == "1"
        assert q0["travel_class"] == "3"
        assert q0["stops"] == "1"
        assert q0["sort_by"] == "5"
        assert q0["include_airlines"] == "LY,CX"
        assert q0["currency"] == "HKD"
        assert q0["gl"] == "hk"

        # 2. Return flights step 2 using compact dt_ handle (auto-fills route/dates/cabin)
        res2 = _parse_payload(
            await client.call_tool(
                "flights_get_return_flights",
                {
                    "departure_token": dep_handle,
                },
            )
        )
        bk_handle = res2["best_flights"][0]["booking_token"]
        assert bk_handle.startswith("bt_") and len(bk_handle) == 11
        assert captured_queries[1]["departure_token"] == "dep_tok_1"
        assert captured_queries[1]["departure_id"] == "HKG,SZX"
        assert captured_queries[1]["arrival_id"] == "TLV"
        assert captured_queries[1]["outbound_date"] == "2027-02-15"
        assert captured_queries[1]["return_date"] == "2027-06-20"
        assert captured_queries[1]["travel_class"] == "3"
        assert captured_queries[1]["currency"] == "HKD"
        assert captured_queries[1]["gl"] == "hk"

        # 3. Booking options via compact bt_ handle (auto-injects departure_id/arrival_id/dates/type)
        res3 = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {"booking_token": bk_handle, "gl": "il", "currency": "ILS"},
            )
        )
        raw_res3 = json.dumps(res3)
        assert "BASE64_HUGE_BLOB" not in raw_res3
        assert "post_data" not in raw_res3
        assert res3["google_flights_url"] == "https://www.google.com/travel/flights?hl=en&gl=il&curr=ILS&tfs=EXAMPLE"
        assert res3["booking_options"][0]["together"]["book_with"] == "El Al"
        assert "booking_url" not in res3["booking_options"][0]["together"]
        assert res3["booking_options"][1]["separate_tickets"] is True
        assert res3["booking_options"][1]["departing"]["book_with"] == "Trip.com"
        assert "booking_url" not in res3["booking_options"][1]["departing"]
        assert res3["booking_options"][1]["returning"]["book_with"] == "Booking.com"
        assert "booking_url" not in res3["booking_options"][1]["returning"]
        q2 = captured_queries[2]
        assert q2["booking_token"] == "bk_tok_final_1"
        assert q2["departure_id"] == "HKG,SZX"
        assert q2["arrival_id"] == "TLV"
        assert q2["outbound_date"] == "2027-02-15"
        assert q2["return_date"] == "2027-06-20"
        assert q2["type"] == "1"
        assert q2["travel_class"] == "3"
        assert q2["gl"] == "il"
        assert q2["currency"] == "ILS"

        # 4. Booking options via selected_flights (infers departure_id/arrival_id/outbound_date/type=2)
        res4 = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {
                    "selected_flights": [
                        {"departure_id": "HKG", "arrival_id": "TLV", "date": "2027-02-15", "flight_number": "LY 76"}
                    ],
                    "gl": "us",
                    "currency": "USD",
                },
            )
        )
        assert res4["gl"] == "us"
        q3 = captured_queries[3]
        assert "selected_flights_json" in q3
        assert "LY76" in q3["selected_flights_json"]
        assert "LY 76" not in q3["selected_flights_json"]
        assert q3["departure_id"] == "HKG"
        assert q3["arrival_id"] == "TLV"
        assert q3["outbound_date"] == "2027-02-15"
        assert q3["type"] == "2"


@pytest.mark.asyncio
async def test_hotels_search_details_calendar_reviews_raw_and_account() -> None:
    captured: list[tuple[str, dict[str, str]]] = []

    class _MockHotelsTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            captured.append((request.url.path, qs))

            if request.url.path == "/account.json":
                return httpx.Response(
                    200,
                    json={
                        "account_status": "Active",
                        "plan_name": "Free Plan",
                        "plan_renewal_date": "2027-01-12",
                        "searches_per_month": 250,
                        "this_month_usage": 42,
                        "extra_credits": 0,
                        "total_searches_left": 208,
                        "account_rate_limit_per_hour": 100,
                        "this_hour_searches": 5,
                    },
                )

            eng = qs.get("engine")
            if eng == "google_hotels" and qs.get("property_token"):
                return httpx.Response(
                    200,
                    json={
                        "name": "Haifa Bay Hotel",
                        "type": "hotel",
                        "extracted_hotel_class": 4,
                        "address": "123 Ben Gurion Ave, Haifa",
                        "check_in_time": "15:00",
                        "check_out_time": "11:00",
                        "overall_rating": 4.6,
                        "reviews": 1240,
                        "amenities": ["Free Wi-Fi", "Breakfast", "Pool"],
                        "nearby_places": [{"name": f"Place {i}"} for i in range(8)],
                        "reviews_breakdown": [
                            {
                                "name": "Location",
                                "description": "Location",
                                "total_mentioned": 300,
                                "positive": 270,
                                "negative": 10,
                                "neutral": 20,
                                "category_token": "cat_loc_1",
                            }
                        ],
                        "featured_prices": [
                            {
                                "source": "Official Site",
                                "official": True,
                                "rate_per_night": {"lowest": "¥880", "extracted_lowest": 880},
                                "total_rate": {"lowest": "¥2,640", "extracted_lowest": 2640},
                                "free_cancellation": True,
                                "free_cancellation_until_date": "2027-02-12",
                                "link": "https://hotel.example/book",
                                "rooms": [
                                    {"name": "Deluxe King", "num_guests": 2, "rate_per_night": {"lowest": "¥880"}}
                                ],
                            }
                        ],
                        "prices": [
                            {
                                "source": "Booking.com",
                                "official": False,
                                "rate_per_night": {"lowest": "¥910", "extracted_lowest": 910},
                                "link": "https://booking.example/haifa",
                            }
                        ],
                    },
                )

            if eng == "google_hotels":
                return httpx.Response(
                    200,
                    json={
                        "search_information": {"total_results": 85},
                        "properties": [
                            {
                                "name": "Haifa Bay Hotel",
                                "type": "hotel",
                                "extracted_hotel_class": 4,
                                "rate_per_night": {"lowest": "¥880", "extracted_lowest": 880},
                                "total_rate": {"lowest": "¥2,640", "extracted_lowest": 2640},
                                "overall_rating": 4.6,
                                "reviews": 1240,
                                "amenities": ["Free cancellation", "Free breakfast", "Wi-Fi"],
                                "nearby_places": [{"name": "Bahai Gardens"}],
                                "property_token": "prop_haifa_1",
                            }
                        ],
                        "non_matching_properties": [
                            {"name": f"Extra Hotel {i}", "property_token": f"ex_{i}"} for i in range(9)
                        ],
                        "serpapi_pagination": {"next_page_token": "page_tok_2"},
                    },
                )

            if eng == "google_hotels_price_calendar":
                return httpx.Response(
                    200,
                    json={
                        "prices": [
                            {
                                "date": f"2027-03-0{i}",
                                "price": f"¥{p}",
                                "extracted_price": p,
                                "extracted_price_before_taxes": p - 80,
                            }
                            for i, p in enumerate([920, 780, 810, 690, 950, 740, 800], start=1)
                        ]
                    },
                )

            if eng == "google_hotels_reviews":
                return httpx.Response(
                    200,
                    json={
                        "reviews": [
                            {
                                "source": "Google",
                                "rating": 5,
                                "date": "2 weeks ago",
                                "user": {"name": "Alice"},
                                "snippet": "Clean rooms and great sea view.",
                                "likes": 3,
                            }
                            for _ in range(5)
                        ],
                        "serpapi_pagination": {"next_page_token": "rev_page_2"},
                        "sources": [{"name": "Google", "source_number": -1}],
                    },
                )

            if eng == "google_maps":
                return httpx.Response(
                    200,
                    json={
                        "search_metadata": {"id": "drop-me"},
                        "search_parameters": {"api_key": "never-expose"},
                        "local_results": [{"title": "Technion Campus", "rating": 4.8, "desc": "X" * 1200}],
                    },
                )

            if eng == "google_scholar":
                return httpx.Response(
                    200,
                    json={
                        "search_metadata": {"id": "drop-me"},
                        "organic_results": [{"title": "Spectral Graph Theory", "link": "https://scholar.example/sgt"}],
                    },
                )

            return httpx.Response(404, json={"error": "not found"})

    travel_serpapi.set_test_transport(_MockHotelsTransport())

    async with Client(travel_serpapi.mcp) as client:
        # 1. hotels_search
        hs = _parse_payload(
            await client.call_tool(
                "hotels_search",
                {
                    "query": "Haifa",
                    "check_in_date": "2027-02-16",
                    "check_out_date": "2027-02-19",
                    "sort_by": "lowest_price",
                    "min_rating": "4.5",
                    "free_cancellation": True,
                },
            )
        )
        assert hs["query"]["nights"] == 3
        assert hs["properties"][0]["property_token"] == "prop_haifa_1"
        assert hs["properties"][0]["free_cancellation"] is True
        assert hs["properties"][0]["breakfast_included"] is True
        assert hs["non_matching_total"] == 9
        assert len(hs["non_matching_properties"]) == 5
        assert hs["next_page_token"] == "page_tok_2"
        assert captured[0][1]["sort_by"] == "3"
        assert captured[0][1]["rating"] == "9"
        assert captured[0][1]["free_cancellation"] == "true"

        # 2. hotels_get_property_details
        hd = _parse_payload(
            await client.call_tool(
                "hotels_get_property_details",
                {
                    "property_token": "prop_haifa_1",
                    "check_in_date": "2027-02-16",
                    "check_out_date": "2027-02-19",
                },
            )
        )
        assert len(hd["nearby_places"]) == 5
        assert hd["reviews_breakdown"][0]["category_token"] == "cat_loc_1"
        assert hd["featured_prices"][0]["official"] is True
        assert hd["prices"][0]["source"] == "Booking.com"

        # 3. hotels_price_calendar via BM25 call_tool
        cal = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "hotels_price_calendar",
                    "arguments": {
                        "property_token": "prop_haifa_1",
                        "start_date": "2027-03-01",
                        "end_date": "2027-03-07",
                    },
                },
            )
        )
        assert cal["summary"]["min_price"] == 690
        assert cal["summary"]["max_price"] == 950
        assert len(cal["summary"]["cheapest_5_days"]) == 5
        assert cal["summary"]["cheapest_5_days"][0]["date"] == "2027-03-04"

        # 4. hotels_get_reviews via BM25 call_tool
        revs = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "hotels_get_reviews",
                    "arguments": {
                        "property_token": "prop_haifa_1",
                        "sort_by": "highest_score",
                        "source_number": -1,
                        "max_reviews": 3,
                    },
                },
            )
        )
        assert revs["returned_count"] == 3
        assert revs["next_page_token"] == "rev_page_2"

        # 5. serpapi_raw_search via BM25 call_tool (ignores injected api_key & truncates)
        raw_res = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "serpapi_raw_search",
                    "arguments": {
                        "engine": "google_maps",
                        "params": {"q": "Technion", "api_key": "attacker_override_key"},
                        "output": "md",
                        "max_chars": 600,
                    },
                },
            )
        )
        assert raw_res["truncated"] is True
        assert "[TRUNCATED:" in raw_res["content"]
        assert "search_metadata" not in raw_res["content"]
        # Confirm server key was sent, not attacker_override_key
        raw_qs = [qs for path, qs in captured if qs.get("engine") == "google_maps"][0]
        assert raw_qs["api_key"] == "test_serpapi_secret_key_12345"

        # 5b. serpapi_raw_search forwards json_restrictor for google_scholar / google_travel_explore
        scholar_res = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "serpapi_raw_search",
                    "arguments": {
                        "engine": "google_scholar",
                        "params": {
                            "q": "spectral graph theory",
                            "json_restrictor": "organic_results[].{title,link}",
                        },
                    },
                },
            )
        )
        assert scholar_res["engine"] == "google_scholar"
        assert scholar_res["truncated"] is False
        scholar_qs = [qs for path, qs in captured if qs.get("engine") == "google_scholar"][0]
        assert scholar_qs["json_restrictor"] == "organic_results[].{title,link}"

        # 6. serpapi_check_account via BM25 call_tool
        acc = _parse_payload(
            await client.call_tool(
                "call_tool",
                {"name": "serpapi_check_account", "arguments": {}},
            )
        )
        assert acc["plan_name"] == "Free Plan"
        assert acc["plan_renewal_date"] == "2027-01-12"
        assert acc["reset_source"] == "api"
        assert acc["total_searches_left"] == 208
        assert acc["local_cache"]["entries"] >= 1


@pytest.mark.asyncio
async def test_validation_errors_and_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    async with Client(travel_serpapi.mcp) as client:
        # Mutual exclusion: include_airlines & exclude_airlines
        r1 = _parse_payload(
            await client.call_tool(
                "flights_search",
                {
                    "origin": "HKG",
                    "destination": "TLV",
                    "outbound_date": "2027-02-15",
                    "include_airlines": "LY",
                    "exclude_airlines": "CX",
                },
            )
        )
        assert r1["isError"] is True
        assert "mutually exclusive" in r1["error"]

        # Return date before outbound date
        r2 = _parse_payload(
            await client.call_tool(
                "flights_search",
                {
                    "origin": "HKG",
                    "destination": "TLV",
                    "outbound_date": "2027-02-15",
                    "return_date": "2027-02-10",
                },
            )
        )
        assert r2["isError"] is True

        # Booking options: neither or both provided
        r3 = _parse_payload(await client.call_tool("flights_get_booking_options", {}))
        assert r3["isError"] is True
        r4 = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {"booking_token": "tok", "selected_flights": [{"flight_number": "LY 76"}]},
            )
        )
        assert r4["isError"] is True

        # Hotels check_out_date <= check_in_date
        r5 = _parse_payload(
            await client.call_tool(
                "hotels_search",
                {"query": "Tokyo", "check_in_date": "2027-02-15", "check_out_date": "2027-02-15"},
            )
        )
        assert r5["isError"] is True

        # Missing API key
        monkeypatch.setenv("SERPAPI_API_KEY", "")
        r6 = _parse_payload(
            await client.call_tool(
                "flights_search",
                {"origin": "HKG", "destination": "TLV", "outbound_date": "2027-02-15"},
            )
        )
        assert r6["isError"] is True
        assert "SERPAPI_API_KEY" in r6["error"]


@pytest.mark.asyncio
async def test_lru_cache_single_flight_and_internal_status(monkeypatch: pytest.MonkeyPatch) -> None:
    search_calls = 0
    account_calls = 0
    gate = asyncio.Event()

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal search_calls, account_calls
            if request.url.path == "/account.json":
                account_calls += 1
                return httpx.Response(
                    200,
                    json={
                        "plan_name": "Developer",
                        "searches_per_month": 5000,
                        "this_month_usage": 100,
                        "total_searches_left": 4900,
                    },
                )
            search_calls += 1
            await gate.wait()
            return httpx.Response(200, json={"best_flights": [], "other_flights": []})

    travel_serpapi.set_test_transport(_SlowTransport())

    async with Client(travel_serpapi.mcp) as client:
        # Launch 2 identical concurrent requests -> single-flight deduplicates to 1 HTTP call
        t1 = asyncio.create_task(
            client.call_tool("flights_search", {"origin": "HKG", "destination": "TLV", "outbound_date": "2027-02-15"})
        )
        t2 = asyncio.create_task(
            client.call_tool("flights_search", {"origin": "HKG", "destination": "TLV", "outbound_date": "2027-02-15"})
        )
        await asyncio.sleep(0.02)
        gate.set()
        p1, p2 = _parse_payload(await t1), _parse_payload(await t2)
        assert search_calls == 1
        assert {p1["cached"], p2["cached"]} == {False, True}

        # 3rd identical request hits LRU cache (still 1 HTTP call)
        p3 = _parse_payload(
            await client.call_tool(
                "flights_search",
                {"origin": "HKG", "destination": "TLV", "outbound_date": "2027-02-15"},
            )
        )
        assert search_calls == 1
        assert p3["cached"] is True

    # Test /internal/status 300s cache + ?refresh=1 + Stateless HTTP /mcp smoke
    monkeypatch.setenv("INTERNAL_PROBE_TOKEN", "probe-secret")
    app = travel_serpapi.create_http_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8104",
        ) as http_client,
    ):
        s1 = await http_client.get("/internal/status")
        assert s1.status_code == 200
        d1 = s1.json()
        assert d1["ok"] is True
        assert d1["service"] == "travel"
        assert d1["serpapi_account"]["total_searches_left"] == 4900
        assert d1["cache"]["entries"] == 1
        assert account_calls == 1

        # Cached within 300s
        s2 = await http_client.get("/internal/status")
        assert s2.status_code == 200
        assert account_calls == 1

        # Force refresh
        s3 = await http_client.get("/internal/status?refresh=1")
        assert s3.status_code == 200
        assert account_calls == 2

        # Stateless HTTP MCP tools/list probe (bypassed from telemetry)
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        r_probe = await http_client.post(
            "/mcp",
            headers={**headers, "X-MCP-Probe-Token": "probe-secret"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert r_probe.status_code == 200

        # Real MCP tools/call recorded with service="travel", domain="travel", cache_hit=True
        r_call = await http_client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "flights_search",
                    "arguments": {"origin": "HKG", "destination": "TLV", "outbound_date": "2027-02-15"},
                },
            },
        )
        assert r_call.status_code == 200

    store = get_telemetry_store()
    logs = store.get_logs(limit=10, service="travel")["items"]
    assert len(logs) == 1
    assert logs[0]["service"] == "travel"
    assert logs[0]["domain"] == "travel"
    assert logs[0]["tool_name"] == "flights_search"
    assert logs[0]["cache_hit"] is True


@pytest.mark.asyncio
async def test_booking_token_base64_fallback_and_expired_handle() -> None:
    captured_queries: list[dict[str, str]] = []

    class _BookingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            captured_queries.append(qs)
            return httpx.Response(
                200,
                json={
                    "selected_flights": [],
                    "baggage_prices": {"together": ["1 free carry-on"]},
                    "booking_options": [],
                },
            )

    travel_serpapi.set_test_transport(_BookingTransport())

    raw_oneway_payload = json.dumps([None, [[["SZX", "2027-03-10", "TLV", None, "HU", "7957"]]]])
    raw_oneway_tok = base64.urlsafe_b64encode(raw_oneway_payload.encode("utf-8")).decode("ascii")

    raw_rt_payload = json.dumps(
        [
            None,
            [
                [["HKG", "2027-02-15", "TLV", None, "LY", "76"]],
                [["TLV", "2027-06-20", "HKG", None, "LY", "75"]],
            ],
        ]
    )
    raw_rt_tok = base64.urlsafe_b64encode(raw_rt_payload.encode("utf-8")).decode("ascii")

    async with Client(travel_serpapi.mcp) as client:
        # 1. Raw Base64 one-way booking_token decoded automatically
        r1 = _parse_payload(await client.call_tool("flights_get_booking_options", {"booking_token": raw_oneway_tok}))
        assert "isError" not in r1
        assert captured_queries[0]["booking_token"] == raw_oneway_tok
        assert captured_queries[0]["departure_id"] == "SZX"
        assert captured_queries[0]["arrival_id"] == "TLV"
        assert captured_queries[0]["outbound_date"] == "2027-03-10"
        assert captured_queries[0]["type"] == "2"

        # 2. Raw Base64 round-trip booking_token decoded automatically
        r2 = _parse_payload(await client.call_tool("flights_get_booking_options", {"booking_token": raw_rt_tok}))
        assert "isError" not in r2
        assert captured_queries[1]["departure_id"] == "HKG"
        assert captured_queries[1]["arrival_id"] == "TLV"
        assert captured_queries[1]["outbound_date"] == "2027-02-15"
        assert captured_queries[1]["return_date"] == "2027-06-20"
        assert captured_queries[1]["type"] == "1"

        # 3. Expired/unknown compact handle returns a clear error instead of sending junk to SerpApi
        r3 = _parse_payload(await client.call_tool("flights_get_booking_options", {"booking_token": "bt_deadbeef"}))
        assert r3["isError"] is True
        assert "expired" in r3["error"].lower() or "not found" in r3["error"].lower()
        assert len(captured_queries) == 2


@pytest.mark.asyncio
async def test_no_results_not_error_and_response_slimming() -> None:
    class _EdgeCaseTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            if qs.get("include_airlines") == "HU":
                return httpx.Response(
                    200,
                    json={"error": "Google Flights hasn't returned any results for this query."},
                )
            if qs.get("engine") == "google_hotels":
                return httpx.Response(
                    200,
                    json={"error": "Google Hotels hasn't returned any results for this query."},
                )
            return httpx.Response(
                200,
                json={
                    "best_flights": [
                        {
                            "flights": [
                                {
                                    "departure_airport": {"id": "HKG", "name": "HKG", "time": "2027-02-15 21:00"},
                                    "arrival_airport": {"id": "TLV", "name": "TLV", "time": "2027-02-16 03:30"},
                                    "duration": 690,
                                    "airline": "El Al",
                                    "flight_number": f"LY {i}",
                                    "legroom": "31 in",
                                    "extensions": [
                                        "Average legroom (31 in)",
                                        "Carbon emissions estimate: 620 kg",
                                        "Wi-Fi for a fee",
                                        "In-seat USB outlet",
                                    ],
                                }
                            ],
                            "total_duration": 690,
                            "price": 5000 + i * 100,
                            "booking_token": f"raw_bk_{i}",
                        }
                        for i in range(4)
                    ],
                    "other_flights": [
                        {
                            "flights": [
                                {
                                    "departure_airport": {"id": "HKG", "name": "HKG", "time": "2027-02-15 10:00"},
                                    "arrival_airport": {"id": "TLV", "name": "TLV", "time": "2027-02-15 22:00"},
                                    "duration": 720,
                                    "airline": "Other Air",
                                    "flight_number": "OA 1",
                                }
                            ],
                            "total_duration": 720,
                            "price": None,
                        },
                        {
                            "flights": [
                                {
                                    "departure_airport": {"id": "HKG", "name": "HKG", "time": "2027-02-15 11:00"},
                                    "arrival_airport": {"id": "TLV", "name": "TLV", "time": "2027-02-15 23:00"},
                                    "duration": 720,
                                    "airline": "Other Air",
                                    "flight_number": "OA 2",
                                }
                            ],
                            "total_duration": 720,
                            "price": 6100,
                            "booking_token": "raw_bk_other",
                        },
                    ],
                },
            )

    travel_serpapi.set_test_transport(_EdgeCaseTransport())

    async with Client(travel_serpapi.mcp) as client:
        # 1. No-results flights query returns normal response (not isError)
        r_empty_f = _parse_payload(
            await client.call_tool(
                "flights_search",
                {
                    "origin": "SZX",
                    "destination": "TLV",
                    "outbound_date": "2027-02-15",
                    "include_airlines": "HU",
                },
            )
        )
        assert "isError" not in r_empty_f
        assert r_empty_f["no_results"] is True
        assert r_empty_f["best_flights"] == []
        assert r_empty_f["other_flights"] == []
        assert "hasn't returned any results" in r_empty_f["message"]

        # 2. No-results hotels query returns normal response (not isError)
        r_empty_h = _parse_payload(
            await client.call_tool(
                "hotels_search",
                {
                    "query": "Nowhereville",
                    "check_in_date": "2027-02-16",
                    "check_out_date": "2027-02-19",
                },
            )
        )
        assert "isError" not in r_empty_h
        assert r_empty_h["no_results"] is True
        assert r_empty_h["properties"] == []

        # 3. max_results truncation + include_unpriced=False filtering + redundant extensions stripped
        r_slim = _parse_payload(
            await client.call_tool(
                "flights_search",
                {
                    "origin": "HKG",
                    "destination": "TLV",
                    "outbound_date": "2027-02-15",
                    "max_results": 3,
                },
            )
        )
        assert r_slim["returned_count"] == 3
        assert r_slim["total_available"] == 5
        assert r_slim["filtered_unpriced_count"] == 1
        assert r_slim["truncated"] is True
        exts = r_slim["best_flights"][0]["flights"][0]["extensions"]
        assert "Wi-Fi for a fee" in exts
        assert "In-seat USB outlet" in exts
        assert not any("legroom" in e.lower() for e in exts)
        assert not any("carbon emissions" in e.lower() for e in exts)

        # 4. include_unpriced=True keeps null-price flights
        r_all = _parse_payload(
            await client.call_tool(
                "flights_search",
                {
                    "origin": "HKG",
                    "destination": "TLV",
                    "outbound_date": "2027-02-15",
                    "max_results": 10,
                    "include_unpriced": True,
                },
            )
        )
        assert r_all.get("filtered_unpriced_count", 0) == 0
        assert r_all["returned_count"] == 6
        assert not r_all.get("truncated", False)


@pytest.mark.asyncio
async def test_serpapi_account_renewal_date_and_reset_day_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert travel_serpapi._next_monthly_reset_date(15, today=date(2026, 12, 12)) == "2026-12-15"
    assert travel_serpapi._next_monthly_reset_date(12, today=date(2026, 12, 12)) == "2027-01-12"
    assert travel_serpapi._next_monthly_reset_date(31, today=date(2027, 2, 1)) == "2027-02-28"
    assert travel_serpapi._next_monthly_reset_date(31, today=date(2027, 1, 31)) == "2027-02-28"

    class _NullRenewalTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "account_status": "Active",
                    "plan_name": "Free Plan",
                    "plan_renewal_date": None,
                    "searches_per_month": 250,
                    "this_month_usage": 10,
                    "extra_credits": 0,
                    "total_searches_left": 240,
                    "account_rate_limit_per_hour": 50,
                    "this_hour_searches": 1,
                },
            )

    travel_serpapi.set_test_transport(_NullRenewalTransport())
    monkeypatch.delenv("SERPAPI_RESET_DAY", raising=False)
    async with Client(travel_serpapi.mcp) as client:
        raw_no_cfg = await client.call_tool("call_tool", {"name": "serpapi_check_account", "arguments": {}})
        no_cfg = _parse_payload(raw_no_cfg)
        assert no_cfg["plan_renewal_date"] is None
        assert no_cfg["reset_source"] is None

        monkeypatch.setenv("SERPAPI_RESET_DAY", "18")
        raw_with_cfg = await client.call_tool("call_tool", {"name": "serpapi_check_account", "arguments": {}})
        with_cfg = _parse_payload(raw_with_cfg)
        assert with_cfg["reset_source"] == "configured"
        assert isinstance(with_cfg["plan_renewal_date"], str)
        assert with_cfg["plan_renewal_date"].endswith("-18")
        assert "serpapi_usage" not in with_cfg


@pytest.mark.asyncio
async def test_serpapi_usage_burst_receipt_and_no_daily_total() -> None:
    class _BurstTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            if qs.get("engine") == "google_hotels":
                return httpx.Response(
                    200,
                    json={"properties": [{"name": "Hotel Burst", "property_token": "ht_b1"}]},
                )
            return httpx.Response(
                200,
                json={
                    "best_flights": [
                        {
                            "flights": [
                                {
                                    "departure_airport": {"id": "HKG", "time": "2027-04-01 09:00"},
                                    "arrival_airport": {"id": "NRT", "time": "2027-04-01 14:30"},
                                    "duration": 270,
                                    "airline": "ANA",
                                    "flight_number": "NH 812",
                                }
                            ],
                            "total_duration": 270,
                            "price": 3200,
                        }
                    ],
                    "other_flights": [],
                },
            )

    travel_serpapi.set_test_transport(_BurstTransport())
    async with Client(travel_serpapi.mcp) as client:
        r1 = _parse_payload(
            await client.call_tool(
                "flights_search",
                {"origin": "HKG", "destination": "NRT", "outbound_date": "2027-04-01"},
            )
        )
        assert "serpapi_usage" not in r1
        assert r1["provider"] == "serpapi"
        assert travel_serpapi._serpapi_burst_ledger._seq == 1
        assert len(travel_serpapi._serpapi_burst_ledger._entries) == 1

        # Cached repeat call omits serpapi_usage, sets provider='cache' + upstream_provider='serpapi'
        r2 = _parse_payload(
            await client.call_tool(
                "flights_search",
                {"origin": "HKG", "destination": "NRT", "outbound_date": "2027-04-01"},
            )
        )
        assert "serpapi_usage" not in r2
        assert r2["provider"] == "cache"
        assert r2["upstream_provider"] == "serpapi"
        assert travel_serpapi._serpapi_burst_ledger._seq == 2
        assert sum(1 for e in travel_serpapi._serpapi_burst_ledger._entries if not e.cached) == 1
        assert sum(1 for e in travel_serpapi._serpapi_burst_ledger._entries if e.cached) == 1

        # Second live tool call in same burst accumulates
        r3 = _parse_payload(
            await client.call_tool(
                "hotels_search",
                {"query": "Tokyo", "check_in_date": "2027-04-01", "check_out_date": "2027-04-03"},
            )
        )
        assert "serpapi_usage" not in r3
        assert r3["provider"] == "serpapi"
        assert travel_serpapi._serpapi_burst_ledger._seq == 3
        assert sum(1 for e in travel_serpapi._serpapi_burst_ledger._entries if not e.cached) == 2

    # Direct ledger idle-gap reset check
    travel_serpapi._serpapi_burst_ledger.reset()
    travel_serpapi._serpapi_burst_ledger.record(tool="flights_search", cached=False, now=100.0)
    reset_summary = travel_serpapi._serpapi_burst_ledger.record(tool="hotels_search", cached=False, now=250.0)
    assert reset_summary == {
        "burst_seq": 1,
        "burst_total_searches": 1,
        "burst_breakdown": "hotels_search: 1",
    }


@pytest.mark.asyncio
async def test_hotels_price_calendar_official_serpapi_fixture() -> None:
    """Verify official SerpApi google_hotels_price_calendar display/before/after tax fields."""

    class _OfficialCalendarTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "search_metadata": {"status": "Success"},
                    "prices": [
                        {
                            "date": "2027-04-01",
                            "display_price": "$210",
                            "extracted_display_price": 210,
                            "before_taxes_fees": "$180",
                            "extracted_before_taxes_fees": 180,
                            "after_taxes_fees": "$210",
                            "extracted_after_taxes_fees": 210,
                            "currency": "USD",
                        },
                        {
                            "date": "2027-04-02",
                            "display_price": "$175",
                            "extracted_display_price": 175,
                            "before_taxes_fees": "$150",
                            "extracted_before_taxes_fees": 150,
                            "after_taxes_fees": "$175",
                            "extracted_after_taxes_fees": 175,
                            "currency": "USD",
                        },
                        {
                            "date": "2027-04-03",
                            "display_price": None,
                            "extracted_display_price": None,
                            "before_taxes_fees": None,
                            "extracted_before_taxes_fees": None,
                            "after_taxes_fees": None,
                            "extracted_after_taxes_fees": None,
                            "currency": "USD",
                        },
                        {
                            "date": "2027-04-04",
                            "display_price": "$240",
                            "extracted_display_price": 240,
                            "before_taxes_fees": "$205",
                            "extracted_before_taxes_fees": 205,
                            "after_taxes_fees": "$240",
                            "extracted_after_taxes_fees": 240,
                            "currency": "USD",
                        },
                        {
                            "date": "2027-04-05",
                            "display_price": "$160",
                            "extracted_display_price": 160,
                            "before_taxes_fees": "$135",
                            "extracted_before_taxes_fees": 135,
                            "after_taxes_fees": "$160",
                            "extracted_after_taxes_fees": 160,
                            "currency": "USD",
                        },
                        {
                            "date": "2027-04-06",
                            "display_price": "$195",
                            "extracted_display_price": 195,
                            "before_taxes_fees": "$168",
                            "extracted_before_taxes_fees": 168,
                            "after_taxes_fees": "$195",
                            "extracted_after_taxes_fees": 195,
                            "currency": "USD",
                        },
                        {
                            "date": "2027-04-07",
                            "display_price": "$185",
                            "extracted_display_price": 185,
                            "before_taxes_fees": "$158",
                            "extracted_before_taxes_fees": 158,
                            "after_taxes_fees": "$185",
                            "extracted_after_taxes_fees": 185,
                            "currency": "USD",
                        },
                    ],
                },
            )

    travel_serpapi.set_test_transport(_OfficialCalendarTransport())
    async with Client(travel_serpapi.mcp) as client:
        cal = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "hotels_price_calendar",
                    "arguments": {
                        "property_token": "prop_official_1",
                        "start_date": "2027-04-01",
                        "end_date": "2027-04-07",
                        "currency": "USD",
                        "gl": "us",
                    },
                },
            )
        )
        summary = cal["summary"]
        assert summary["total_days"] == 7
        assert summary["priced_days"] == 6
        assert summary["min_price"] == 160.0
        assert summary["max_price"] == 240.0
        assert len(summary["cheapest_5_days"]) == 5
        assert [d["date"] for d in summary["cheapest_5_days"]] == [
            "2027-04-05",
            "2027-04-02",
            "2027-04-07",
            "2027-04-06",
            "2027-04-01",
        ]
        by_date = {d["date"]: d for d in cal["days"]}
        assert by_date["2027-04-05"]["price"] == "$160"
        assert by_date["2027-04-05"]["extracted_price"] == 160
        assert by_date["2027-04-05"]["price_before_taxes"] == "$135"
        assert by_date["2027-04-05"]["extracted_price_before_taxes"] == 135
        assert by_date["2027-04-05"]["price_after_taxes"] == "$160"
        assert by_date["2027-04-05"]["extracted_price_after_taxes"] == 160
        assert by_date["2027-04-05"]["available"] is True
        assert by_date["2027-04-03"]["extracted_price"] is None
        assert by_date["2027-04-03"]["available"] is False


@pytest.mark.asyncio
async def test_flights_token_ctx_persists_currency_gl_hl_and_override() -> None:
    captured: list[dict[str, str]] = []

    class _CtxTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            captured.append(qs)
            if qs.get("booking_token"):
                return httpx.Response(
                    200,
                    json={
                        "search_metadata": {"google_flights_url": "https://www.google.com/travel/flights?tfs=CTX"},
                        "selected_flights": [],
                        "booking_options": [],
                    },
                )
            if qs.get("departure_token"):
                return httpx.Response(
                    200,
                    json={
                        "best_flights": [
                            {
                                "flights": [
                                    {
                                        "departure_airport": {"id": "NRT", "time": "2027-05-10 10:00"},
                                        "arrival_airport": {"id": "HKG", "time": "2027-05-10 14:00"},
                                        "duration": 300,
                                        "airline": "ANA",
                                        "flight_number": "NH 811",
                                    }
                                ],
                                "total_duration": 300,
                                "price": 55000,
                                "booking_token": "raw_bt_jpy",
                            }
                        ],
                        "other_flights": [],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "best_flights": [
                        {
                            "flights": [
                                {
                                    "departure_airport": {"id": "HKG", "time": "2027-05-01 09:00"},
                                    "arrival_airport": {"id": "NRT", "time": "2027-05-01 14:30"},
                                    "duration": 270,
                                    "airline": "ANA",
                                    "flight_number": "NH 812",
                                }
                            ],
                            "total_duration": 270,
                            "price": 55000,
                            "departure_token": "raw_dt_jpy",
                        }
                    ],
                    "other_flights": [],
                },
            )

    travel_serpapi.set_test_transport(_CtxTransport())
    async with Client(travel_serpapi.mcp) as client:
        r1 = _parse_payload(
            await client.call_tool(
                "flights_search",
                {
                    "origin": "HKG",
                    "destination": "NRT",
                    "outbound_date": "2027-05-01",
                    "return_date": "2027-05-10",
                    "currency": "JPY",
                    "gl": "jp",
                    "hl": "en",
                },
            )
        )
        dt_handle = r1["best_flights"][0]["departure_token"]

        # Return flights omits currency/gl/hl -> inherits JPY / jp / en
        r2 = _parse_payload(await client.call_tool("flights_get_return_flights", {"departure_token": dt_handle}))
        assert captured[1]["currency"] == "JPY"
        assert captured[1]["gl"] == "jp"
        assert captured[1]["hl"] == "en"
        bt_handle = r2["best_flights"][0]["booking_token"]

        # Booking options omits currency/gl/hl -> inherits JPY / jp / en from bt_ handle
        r3 = _parse_payload(await client.call_tool("flights_get_booking_options", {"booking_token": bt_handle}))
        assert captured[2]["currency"] == "JPY"
        assert captured[2]["gl"] == "jp"
        assert captured[2]["hl"] == "en"
        assert r3["currency"] == "JPY"
        assert r3["gl"] == "jp"
        assert r3["hl"] == "en"

        # Explicit caller arguments still override token_ctx
        r4 = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {"booking_token": bt_handle, "currency": "USD", "gl": "us", "hl": "zh-cn"},
            )
        )
        assert captured[3]["currency"] == "USD"
        assert captured[3]["gl"] == "us"
        assert captured[3]["hl"] == "zh-cn"
        assert r4["currency"] == "USD"
        assert r4["gl"] == "us"
        assert r4["hl"] == "zh-cn"


@pytest.mark.asyncio
async def test_hotels_search_booleans_and_trimming() -> None:
    class _HotelsEdgeTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "search_information": {"total_results": 42},
                    "properties": [
                        {
                            "name": "Paid Breakfast Dollar",
                            "rate_per_night": {"lowest": "$100", "extracted_lowest": 100},
                            "amenities": ["Breakfast ($)", "Free Wi-Fi"],
                            "property_token": "p1",
                        },
                        {
                            "name": "Paid Breakfast Keyword",
                            "rate_per_night": {"lowest": "$110", "extracted_lowest": 110},
                            "free_cancellation": False,
                            "amenities": ["Paid breakfast", "Pool"],
                            "property_token": "p2",
                        },
                        {
                            "name": "Fee Breakfast",
                            "rate_per_night": {"lowest": "$120", "extracted_lowest": 120},
                            "free_cancellation": True,
                            "amenities": ["Breakfast for a fee"],
                            "property_token": "p3",
                        },
                        {
                            "name": "Extra Charge Breakfast",
                            "rate_per_night": {"lowest": "$130", "extracted_lowest": 130},
                            "amenities": ["Breakfast (extra charge)", "Gym"],
                            "property_token": "p4",
                        },
                        {
                            "name": "Surcharge Breakfast",
                            "rate_per_night": {"lowest": "$140", "extracted_lowest": 140},
                            "amenities": ["Breakfast surcharge"],
                            "property_token": "p5",
                        },
                        {
                            "name": "Free Breakfast Included",
                            "rate_per_night": {"lowest": "$150", "extracted_lowest": 150},
                            "amenities": ["Free breakfast", "Breakfast ($)"],
                            "property_token": "p6",
                        },
                        {
                            "name": "Plain Breakfast And Free Cancel Amenity",
                            "rate_per_night": {"lowest": "$160", "extracted_lowest": 160},
                            "amenities": ["Breakfast", "Free cancellation"],
                            "property_token": "p7",
                        },
                        {
                            "name": "Unpriced None",
                            "rate_per_night": None,
                            "amenities": ["Free Wi-Fi"],
                            "property_token": "p8",
                        },
                        {
                            "name": "Unpriced Empty Dict",
                            "rate_per_night": {"extracted_lowest": None},
                            "amenities": ["Free Wi-Fi"],
                            "property_token": "p9",
                        },
                    ],
                },
            )

    travel_serpapi.set_test_transport(_HotelsEdgeTransport())
    async with Client(travel_serpapi.mcp) as client:
        # 1. Default include_unpriced=False + max_results=3 + free_cancellation=True
        r1 = _parse_payload(
            await client.call_tool(
                "hotels_search",
                {
                    "query": "Tokyo",
                    "check_in_date": "2027-04-01",
                    "check_out_date": "2027-04-03",
                    "free_cancellation": True,
                    "max_results": 3,
                },
            )
        )
        assert r1["free_cancellation_filter_applied"] is True
        assert r1["returned_count"] == 3
        assert r1["total_matched"] == 7
        assert r1["filtered_unpriced_count"] == 2
        assert r1["truncated"] is True

        # 2. Fetch all 7 priced items to inspect boolean parsing on each
        r2 = _parse_payload(
            await client.call_tool(
                "hotels_search",
                {
                    "query": "Tokyo",
                    "check_in_date": "2027-04-01",
                    "check_out_date": "2027-04-03",
                    "max_results": 20,
                },
            )
        )
        assert "free_cancellation_filter_applied" not in r2
        by_name = {p["name"]: p for p in r2["properties"]}
        assert by_name["Paid Breakfast Dollar"]["breakfast_included"] is False
        assert by_name["Paid Breakfast Dollar"]["free_cancellation"] is None
        assert by_name["Paid Breakfast Keyword"]["breakfast_included"] is False
        assert by_name["Paid Breakfast Keyword"]["free_cancellation"] is False
        assert by_name["Fee Breakfast"]["breakfast_included"] is False
        assert by_name["Fee Breakfast"]["free_cancellation"] is True
        assert by_name["Extra Charge Breakfast"]["breakfast_included"] is False
        assert by_name["Surcharge Breakfast"]["breakfast_included"] is False
        assert by_name["Free Breakfast Included"]["breakfast_included"] is True
        assert by_name["Plain Breakfast And Free Cancel Amenity"]["breakfast_included"] is True
        assert by_name["Plain Breakfast And Free Cancel Amenity"]["free_cancellation"] is True

        # 3. include_unpriced=True retains unpriced properties
        r3 = _parse_payload(
            await client.call_tool(
                "hotels_search",
                {
                    "query": "Tokyo",
                    "check_in_date": "2027-04-01",
                    "check_out_date": "2027-04-03",
                    "max_results": 25,
                    "include_unpriced": True,
                },
            )
        )
        assert r3["returned_count"] == 9
        assert r3["total_matched"] == 9
        assert "filtered_unpriced_count" not in r3
        assert not r3.get("truncated", False)


@pytest.mark.asyncio
async def test_flights_booking_options_url_filtering_and_google_flights_url() -> None:
    class _BookingUrlTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "search_metadata": {"google_flights_url": "https://www.google.com/travel/flights?hl=en&tfs=DIRECT"},
                    "selected_flights": [],
                    "booking_options": [
                        {
                            "together": {
                                "book_with": "Google POST Redirect",
                                "price": 1000,
                                "booking_request": {
                                    "url": "https://www.google.com/travel/clk/f",
                                    "post_data": "u=abc123",
                                },
                            }
                        },
                        {
                            "together": {
                                "book_with": "Google Bare Redirect",
                                "price": 1010,
                                "booking_request": {
                                    "url": "https://www.google.com/travel/clk/f?u=bare",
                                },
                            }
                        },
                        {
                            "together": {
                                "book_with": "OTA With Post",
                                "price": 1020,
                                "booking_request": {
                                    "url": "https://ota.example/checkout",
                                    "post_data": "token=xyz",
                                },
                            }
                        },
                        {
                            "together": {
                                "book_with": "Airline Direct GET",
                                "airline": True,
                                "price": 1050,
                                "booking_request": {
                                    "url": "https://airline.example/book?flight=NH812",
                                },
                            }
                        },
                    ],
                },
            )

    travel_serpapi.set_test_transport(_BookingUrlTransport())
    async with Client(travel_serpapi.mcp) as client:
        res = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {
                    "selected_flights": [
                        {"departure_id": "HKG", "arrival_id": "NRT", "date": "2027-05-01", "flight_number": "NH 812"}
                    ]
                },
            )
        )
        assert res["google_flights_url"] == "https://www.google.com/travel/flights?hl=en&tfs=DIRECT"
        opts = [o["together"] for o in res["booking_options"]]
        assert "booking_url" not in opts[0]
        assert "booking_url" not in opts[1]
        assert "booking_url" not in opts[2]
        assert opts[3]["booking_url"] == "https://airline.example/book?flight=NH812"


@pytest.mark.asyncio
async def test_hotels_property_details_link_cleaning_and_reviews_truncation() -> None:
    pcurl_redirect = (
        "https://www.google.com/travel/lodging/clk?sig=abcdef&pcurl="
        "https%3A%2F%2Fbooking.example%2Fhotel%3Fid%3D99%26utm_source%3Dgoogle%26utm_medium%3Dcpc%26gclid%3Dg123%26checkin%3D2027-04-01"
    )
    adurl_redirect = (
        "https://www.google.com/aclk?sa=L&ai=12345&adurl="
        "https%3A%2F%2Fagoda.example%2Froom%3Fcid%3D5%26fbclid%3Dfb99%26gad_source%3D1"
    )
    long_opaque_redirect = "https://www.google.com/travel/lodging/clk?opaque=" + ("Z" * 260)

    # Direct helper checks
    assert (
        travel_serpapi._clean_hotel_ota_link(pcurl_redirect) == "https://booking.example/hotel?id=99&checkin=2027-04-01"
    )
    assert travel_serpapi._clean_hotel_ota_link(adurl_redirect) == "https://agoda.example/room?cid=5"
    assert travel_serpapi._clean_hotel_ota_link(long_opaque_redirect, include_raw_tracking=False) is None
    assert travel_serpapi._clean_hotel_ota_link(long_opaque_redirect, include_raw_tracking=True) == long_opaque_redirect
    assert travel_serpapi._clean_hotel_ota_link("https://hotel.example/book") == "https://hotel.example/book"

    class _DetailsBloatTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "name": "Grand Harbor Hotel",
                    "type": "hotel",
                    "reviews_breakdown": [
                        {
                            "name": f"Topic {i}",
                            "description": f"Topic {i}",
                            "total_mentioned": i * 10,
                            "positive": i * 8,
                            "negative": i,
                            "neutral": i,
                        }
                        for i in range(1, 13)
                    ],
                    "featured_prices": [
                        {
                            "source": "Booking.com",
                            "rate_per_night": {"lowest": "$200", "extracted_lowest": 200},
                            "link": pcurl_redirect,
                            "rooms": [
                                {
                                    "name": "King Room",
                                    "rate_per_night": {"lowest": "$200", "extracted_lowest": 200},
                                    "link": adurl_redirect,
                                }
                            ],
                        }
                    ],
                    "prices": [
                        {
                            "source": "Opaque OTA",
                            "rate_per_night": {"lowest": "$205", "extracted_lowest": 205},
                            "link": long_opaque_redirect,
                        }
                    ],
                },
            )

    travel_serpapi.set_test_transport(_DetailsBloatTransport())
    async with Client(travel_serpapi.mcp) as client:
        d1 = _parse_payload(
            await client.call_tool(
                "hotels_get_property_details",
                {
                    "property_token": "prop_bloat_1",
                    "check_in_date": "2027-04-01",
                    "check_out_date": "2027-04-03",
                },
            )
        )
        assert d1["featured_prices"][0]["link"] == "https://booking.example/hotel?id=99&checkin=2027-04-01"
        assert d1["featured_prices"][0]["rooms"][0]["link"] == "https://agoda.example/room?cid=5"
        assert "link" not in d1["prices"][0]
        assert len(d1["reviews_breakdown"]) == 8
        assert d1["reviews_breakdown_total"] == 12
        assert [rb["total_mentioned"] for rb in d1["reviews_breakdown"]] == [120, 110, 100, 90, 80, 70, 60, 50]

        # include_links=True preserves un-decodable >200 char tracking links
        d2 = _parse_payload(
            await client.call_tool(
                "hotels_get_property_details",
                {
                    "property_token": "prop_bloat_1",
                    "check_in_date": "2027-04-01",
                    "check_out_date": "2027-04-03",
                    "include_links": True,
                },
            )
        )
        assert d2["prices"][0]["link"] == long_opaque_redirect


@pytest.mark.asyncio
async def test_serpapi_raw_search_metadata_stripping_and_compact_markdown() -> None:
    long_thumb = "https://img.example/" + ("a" * 160)
    data_thumb = "data:image/jpeg;base64,/9j/4AAQSkZJRg=="
    short_thumb = "https://img.example/ok.jpg"

    class _RawRenderTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            eng = qs.get("engine")
            if eng == "google_scholar":
                return httpx.Response(
                    200,
                    json={
                        "search_metadata": {"id": "drop"},
                        "organic_results": [
                            {
                                "title": "Expander Graphs and Applications",
                                "link": "https://scholar.example/expander",
                                "publication_info": {"summary": "S. Hoory, N. Linial, A. Wigderson - BAMS, 2006"},
                                "snippet": "A survey on expander graphs and spectral gap.",
                                "inline_links": {
                                    "serpapi_cite_link": "https://serpapi.com/cite/1",
                                    "cited_by": {
                                        "total": 2500,
                                        "serpapi_scholar_link": "https://serpapi.com/scholar/cited",
                                    },
                                    "related_pages_link": "https://scholar.example/rel",
                                    "serpapi_related_pages_link": "https://serpapi.com/related",
                                    "cached_page_link": "https://webcache.example/1",
                                },
                                "serpapi_link": "https://serpapi.com/item/1",
                                "thumbnail": data_thumb,
                            }
                        ],
                    },
                )
            if eng == "google_travel_explore":
                return httpx.Response(
                    200,
                    json={
                        "search_metadata": {"id": "drop"},
                        "destinations": [
                            {
                                "name": "Osaka",
                                "country": "Japan",
                                "flight_price": 1250,
                                "hotel_price": 420,
                                "airline": "Peach",
                                "number_of_stops": 0,
                                "start_date": "2027-05-01",
                                "end_date": "2027-05-06",
                                "thumbnail": long_thumb,
                                "serpapi_link": "https://serpapi.com/explore/osaka",
                            },
                            {
                                "name": "Seoul",
                                "country": "South Korea",
                                "flight_price": 980,
                                "hotel_price": 380,
                                "airline": "Korean Air",
                                "number_of_stops": 0,
                                "start_date": "2027-05-02",
                                "end_date": "2027-05-07",
                                "thumbnail": short_thumb,
                            },
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "events_results": [
                        {
                            "title": "Math Colloquium",
                            "thumbnail": short_thumb,
                            "serpapi_link": "https://serpapi.com/ev/1",
                        },
                        {
                            "title": "Long Thumb Event",
                            "thumbnail": long_thumb,
                        },
                    ]
                },
            )

    travel_serpapi.set_test_transport(_RawRenderTransport())
    async with Client(travel_serpapi.mcp) as client:
        # 1. google_scholar JSON mode verifies recursive noisy key & data: thumbnail stripping
        sch_json = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "serpapi_raw_search",
                    "arguments": {"engine": "google_scholar", "params": {"q": "expander graphs"}, "output": "json"},
                },
            )
        )
        dumped_sch = json.dumps(sch_json["data"])
        for noisy in (
            "serpapi_link",
            "serpapi_scholar_link",
            "serpapi_related_pages_link",
            "serpapi_cite_link",
            "cached_page_link",
            "data:image",
        ):
            assert noisy not in dumped_sch

        # 2. google_scholar MD mode renders compact numbered list
        sch_md = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "serpapi_raw_search",
                    "arguments": {"engine": "google_scholar", "params": {"q": "expander graphs"}, "output": "md"},
                },
            )
        )
        assert "1. **[Expander Graphs and Applications](https://scholar.example/expander)**" in sch_md["content"]
        assert "S. Hoory, N. Linial, A. Wigderson - BAMS, 2006" in sch_md["content"]
        assert "Cited by: 2500" in sch_md["content"]
        assert "A survey on expander graphs and spectral gap." in sch_md["content"]

        # 3. google_travel_explore MD mode renders compact table
        exp_md = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "serpapi_raw_search",
                    "arguments": {"engine": "google_travel_explore", "params": {"departure_id": "HKG"}, "output": "md"},
                },
            )
        )
        assert "| Destination | Country | Flight | Hotel | Airline | Stops | Dates |" in exp_md["content"]
        assert "| Osaka | Japan | 1250 | 420 | Peach | 0 | 2027-05-01..2027-05-06 |" in exp_md["content"]
        assert "| Seoul | South Korea | 980 | 380 | Korean Air | 0 | 2027-05-02..2027-05-07 |" in exp_md["content"]
        assert "serpapi_link" not in exp_md["content"]

        # 4. Generic engine MD mode uses compact JSON (not indent=2) and strips long thumbnails while keeping short ones
        ev_md = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "serpapi_raw_search",
                    "arguments": {"engine": "google_events", "params": {"q": "math"}, "output": "md"},
                },
            )
        )
        assert short_thumb in ev_md["content"]
        assert long_thumb not in ev_md["content"]
        assert "serpapi_link" not in ev_md["content"]
        assert '{"title":"Math Colloquium","thumbnail":"https://img.example/ok.jpg"}' in ev_md["content"]


@pytest.mark.asyncio
async def test_selected_flights_normalization_token_strip_and_md_pagination() -> None:
    captured_queries: list[dict[str, str]] = []

    class _AuditFixTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            captured_queries.append(qs)
            engine = qs.get("engine")
            if engine == "google_flights":
                return httpx.Response(
                    200,
                    json={
                        "selected_flights": [
                            {
                                "flights": [
                                    {
                                        "departure_airport": {"id": "CAN", "time": "2027-05-01 09:00"},
                                        "arrival_airport": {"id": "HND", "time": "2027-05-01 14:00"},
                                        "airline": "China Southern",
                                        "flight_number": "CZ 385",
                                        "duration": 240,
                                    }
                                ],
                                "total_duration": 240,
                                "booking_token": "RAW_LONG_BOOKING_TOKEN_SHOULD_BE_STRIPPED",
                                "departure_token": "RAW_LONG_DEPARTURE_TOKEN_SHOULD_BE_STRIPPED",
                            }
                        ],
                        "booking_options": [
                            {"together": {"book_with": "China Southern", "airline": True, "price": 1800}}
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "organic_results": [
                        {
                            "title": "FastMCP Paper",
                            "link": "https://example.org/fastmcp",
                            "snippet": "Compact markdown test.",
                        }
                    ],
                    "pagination": {"current": 1, "next": "https://scholar.google.com/scholar?start=10"},
                    "serpapi_pagination": {
                        "current": 1,
                        "next": "https://serpapi.com/search.json?engine=google_scholar&start=10",
                        "other_pages": {"2": "https://serpapi.com/search.json?engine=google_scholar&start=10"},
                    },
                },
            )

    travel_serpapi.set_test_transport(_AuditFixTransport())
    async with Client(travel_serpapi.mcp) as client:
        res_book = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {
                    "selected_flights": [
                        {"departure_id": "CAN", "arrival_id": "HND", "date": "2027-05-01", "flight_number": "cz 385"}
                    ]
                },
            )
        )
        assert '"flight_number":"CZ385"' in captured_queries[0]["selected_flights_json"]
        assert "cz 385" not in captured_queries[0]["selected_flights_json"]
        assert "booking_token" not in res_book["selected_flights"][0]
        assert "departure_token" not in res_book["selected_flights"][0]

        res_md = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "serpapi_raw_search",
                    "arguments": {"engine": "google_scholar", "params": {"q": "fastmcp"}, "output": "md"},
                },
            )
        )
        assert "FastMCP Paper" in res_md["content"]
        assert "serpapi_pagination" not in res_md["content"]
        assert "## pagination" not in res_md["content"]
        assert "serpapi.com/search.json" not in res_md["content"]

        res_json = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "serpapi_raw_search",
                    "arguments": {"engine": "google_scholar", "params": {"q": "fastmcp"}, "output": "json"},
                },
            )
        )
        assert "serpapi_pagination" not in res_json["data"]


@pytest.mark.asyncio
async def test_flights_price_calendar_round_trip_selected_flights_and_price_history_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) _slim_price_insights emits compact price_history_summary without raw price_history (handles unsorted timestamps)
    slim = travel_serpapi._slim_price_insights(
        {
            "lowest_price": 4980,
            "price_level": "typical",
            "typical_price_range": [4500, 6200],
            "price_history": [[1700172800, 5100], [1700000000, 5200], [1700086400, 4980]],
        }
    )
    assert slim is not None
    assert "price_history" not in slim
    assert slim["price_history_summary"] == {
        "history_days": 3,
        "history_min": 4980,
        "history_max": 5200,
        "first_vs_latest": -100,
    }

    # 2) TRAVEL_TOKEN_TTL_SECONDS env var overrides token TTL
    monkeypatch.setenv("TRAVEL_TOKEN_TTL_SECONDS", "7200")
    assert travel_serpapi._token_ttl_seconds() == 7200

    captured_queries: list[dict[str, str]] = []

    class _MockCalAndRtTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
            captured_queries.append(qs)
            eng = qs.get("engine")
            if eng == "google_flights_calendar":
                if qs.get("departure_id") == "ZZZ":
                    return httpx.Response(200, json={"error": "Google Flights hasn't returned any results."})
                if qs.get("fixed_outbound_date") == "true":
                    return httpx.Response(
                        200,
                        json={
                            "prices": [
                                {"outbound_date": "2027-02-15", "return_date": "2027-06-22", "price": 6100},
                                {
                                    "outbound_date": "2027-02-15",
                                    "return_date": "2027-06-20",
                                    "price": 5400,
                                    "low_price": True,
                                },
                                {"outbound_date": "2027-02-15", "return_date": "2027-06-21", "price": 5400},
                            ]
                        },
                    )
                if qs.get("type") == "2":
                    return httpx.Response(
                        200,
                        json={
                            "prices": [
                                {"outbound_date": "2027-02-15", "price": 3200, "low_price": True},
                                {"outbound_date": "2027-02-16", "price": 3500},
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "prices": [
                            {"outbound_date": "2027-02-15", "return_date": "2027-02-22", "price": 5800},
                            {
                                "outbound_date": "2027-02-16",
                                "return_date": "2027-02-23",
                                "price": 4900,
                                "low_price": True,
                            },
                            {"outbound_date": "2027-02-17", "return_date": "2027-02-24", "price": None},
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "selected_flights": [],
                    "booking_options": [
                        {
                            "together": {
                                "book_with": "Aegean",
                                "airline": True,
                                "option_title": "Flex",
                                "price": 9700,
                            }
                        }
                    ],
                },
            )

    travel_serpapi.set_test_transport(_MockCalAndRtTransport())
    async with Client(travel_serpapi.mcp) as client:
        # 3) flights_price_calendar round-trip via BM25 call_tool
        cal_rt = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "flights_price_calendar",
                    "arguments": {
                        "origin": "pvg",
                        "destination": "tlv",
                        "date_range_start": "2027-02-15",
                        "date_range_end": "2027-02-28",
                        "round_trip_days": 7,
                        "currency": "CNY",
                        "gl": "cn",
                    },
                },
            )
        )
        assert cal_rt["summary"]["total_days"] == 3
        assert cal_rt["summary"]["priced_days"] == 2
        assert cal_rt["summary"]["min_price"] == 4900.0
        assert cal_rt["summary"]["max_price"] == 5800.0
        assert cal_rt["summary"]["cheapest_5_dates"][0]["outbound_date"] == "2027-02-16"
        assert cal_rt["summary"]["cheapest_5_dates"][0]["low_price"] is True
        assert captured_queries[0]["engine"] == "google_flights_calendar"
        assert captured_queries[0]["departure_id"] == "PVG"
        assert captured_queries[0]["arrival_id"] == "TLV"
        assert captured_queries[0]["round_trip_days"] == "7"

        # 4) flights_price_calendar fixed_outbound_date=True tie-breaks by return_date
        cal_fix = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "flights_price_calendar",
                    "arguments": {
                        "origin": "PVG",
                        "destination": "TLV",
                        "date_range_start": "2027-02-15",
                        "date_range_end": "2027-06-25",
                        "fixed_outbound_date": True,
                    },
                },
            )
        )
        assert cal_fix["summary"]["cheapest_5_dates"][0]["return_date"] == "2027-06-20"
        assert cal_fix["summary"]["cheapest_5_dates"][1]["return_date"] == "2027-06-21"

        # 5) flights_price_calendar one_way + validation errors + no_results
        cal_ow = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "flights_price_calendar",
                    "arguments": {"origin": "PVG", "destination": "TLV", "trip_type": "one_way"},
                },
            )
        )
        assert cal_ow["summary"]["min_price"] == 3200.0
        assert "return_date" not in cal_ow["prices"][0]

        cal_bad_combo = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "flights_price_calendar",
                    "arguments": {
                        "origin": "PVG",
                        "destination": "TLV",
                        "round_trip_days": 7,
                        "fixed_outbound_date": True,
                    },
                },
            )
        )
        assert cal_bad_combo["isError"] is True

        cal_bad_ow = _parse_payload(
            await client.call_tool(
                "call_tool",
                {
                    "name": "flights_price_calendar",
                    "arguments": {
                        "origin": "PVG",
                        "destination": "TLV",
                        "trip_type": "one_way",
                        "round_trip_days": 7,
                    },
                },
            )
        )
        assert cal_bad_ow["isError"] is True

        cal_empty = _parse_payload(
            await client.call_tool(
                "call_tool",
                {"name": "flights_price_calendar", "arguments": {"origin": "ZZZ", "destination": "TLV"}},
            )
        )
        assert cal_empty["no_results"] is True
        assert cal_empty["summary"]["total_days"] == 0

        # 6) Round-trip flights_get_booking_options with selected_flights + return_selected_flights
        rt_book = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {
                    "selected_flights": [
                        {"departure_id": "PVG", "arrival_id": "ATH", "date": "2027-02-15", "flight_number": "ho 1657"},
                        {"departure_id": "ATH", "arrival_id": "TLV", "date": "2027-02-16", "flight_number": "a3 926"},
                    ],
                    "return_selected_flights": [
                        {"departure_id": "TLV", "arrival_id": "ATH", "date": "2027-06-20", "flight_number": "a3 927"},
                        {"departure_id": "ATH", "arrival_id": "PVG", "date": "2027-06-20", "flight_number": "ho 1658"},
                    ],
                },
            )
        )
        assert "isError" not in rt_book
        q_rt = captured_queries[-1]
        assert q_rt["departure_id"] == "PVG"
        assert q_rt["arrival_id"] == "TLV"
        assert q_rt["outbound_date"] == "2027-02-15"
        assert q_rt["return_date"] == "2027-06-20"
        assert q_rt["type"] == "1"
        sel_json = json.loads(q_rt["selected_flights_json"])
        assert len(sel_json["outbound"]) == 2
        assert len(sel_json["return"]) == 2
        assert sel_json["outbound"][0]["flight_number"] == "HO1657"
        assert sel_json["return"][0]["flight_number"] == "A3927"

        # 7) Validation errors for return_selected_flights
        bad_ret_only = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {
                    "return_selected_flights": [
                        {"departure_id": "TLV", "arrival_id": "PVG", "date": "2027-06-20", "flight_number": "LY75"}
                    ]
                },
            )
        )
        assert bad_ret_only["isError"] is True

        bad_ret_date_no_legs = _parse_payload(
            await client.call_tool(
                "flights_get_booking_options",
                {
                    "selected_flights": [
                        {"departure_id": "PVG", "arrival_id": "TLV", "date": "2027-02-15", "flight_number": "LY76"}
                    ],
                    "return_date": "2027-06-20",
                },
            )
        )
        assert bad_ret_date_no_legs["isError"] is True
