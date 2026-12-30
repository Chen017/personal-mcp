from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastmcp import Client

from servers import dashboard, travel_serpapi


def _parse_tool_payload(res: Any) -> Any:
    if getattr(res, "data", None) is not None:
        return res.data
    if getattr(res, "structured_content", None) is not None:
        return res.structured_content
    texts = [getattr(c, "text", "") for c in getattr(res, "content", []) if getattr(c, "text", None)]
    raw = "\n".join(texts).strip()
    return json.loads(raw) if raw else {}


@pytest.mark.asyncio
async def test_serpapi_sticky_failover_on_429_exhausted_ratelimit_and_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    monkeypatch.setenv("SERPAPI_API_KEYS", "serp-key-alpha-1111, serp-key-beta-2222, serp-key-gamma-3333")
    monkeypatch.setenv("SERPAPI_EXHAUSTED_COOLDOWN_SECONDS", "3600")
    monkeypatch.setenv("SERPAPI_RATELIMIT_COOLDOWN_SECONDS", "60")

    calls: list[tuple[str, str]] = []
    mode: dict[str, tuple[int, str]] = {
        "serp-key-alpha-1111": (429, "Your account has run out of searches."),
        "serp-key-beta-2222": (429, "Too many requests - hourly rate limit exceeded"),
        "serp-key-gamma-3333": (200, "ok"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
        token = qs.get("api_key", "")
        calls.append((token, request.url.path))
        status, detail = mode.get(token, (500, "unexpected"))
        if status == 429 and "run out" in detail:
            return httpx.Response(429, json={"error": detail})
        if status == 429:
            return httpx.Response(429, headers={"Retry-After": "15"}, json={"error": detail})
        if status == 401:
            return httpx.Response(401, json={"error": detail})
        return httpx.Response(
            200,
            json={
                "organic_results": [{"title": f"found by {token}", "link": "https://example.com"}],
            },
        )

    travel_serpapi.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(travel_serpapi.mcp) as client:
            # 1) Key 1 -> 429 exhausted, Key 2 -> 429 rate_limited, Key 3 -> 200
            r1 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "serpapi_raw_search",
                        "arguments": {"engine": "google_scholar", "params": {"q": "query a"}},
                    },
                )
            )
            assert r1["provider"] == "serpapi"
            assert "found by serp-key-gamma-3333" in json.dumps(r1)
            assert [c[0] for c in calls] == [
                "serp-key-alpha-1111",
                "serp-key-beta-2222",
                "serp-key-gamma-3333",
            ]

            # 2) Next uncached call goes straight to Key 3 (sticky active_index moved past exhausted Key 1)
            calls.clear()
            r2 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "serpapi_raw_search",
                        "arguments": {"engine": "google_scholar", "params": {"q": "query b"}},
                    },
                )
            )
            assert "found by serp-key-gamma-3333" in json.dumps(r2)
            assert [c[0] for c in calls] == ["serp-key-gamma-3333"]

            # 3) Key 3 returns 401 -> all 3 keys unavailable, aggregated error without leaking raw keys
            calls.clear()
            mode["serp-key-gamma-3333"] = (401, "Invalid API key.")
            r3 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "serpapi_raw_search",
                        "arguments": {"engine": "google_scholar", "params": {"q": "query c"}},
                    },
                )
            )
            assert r3["isError"] is True
            assert "All 3 SerpApi API keys" in r3["error"]
            assert "exhausted" in r3["error"]
            assert "rate_limited" in r3["error"]
            assert "invalid" in r3["error"]
            assert "serp-key-alpha-1111" not in r3["error"]
            assert "serp-key-beta-2222" not in r3["error"]
            assert "serp-key-gamma-3333" not in r3["error"]
    finally:
        travel_serpapi.set_test_transport(None)


@pytest.mark.asyncio
async def test_serpapi_json_error_failover_and_no_failover_on_422_or_no_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    monkeypatch.setenv("SERPAPI_API_KEYS", "serp-one-1111,serp-two-2222")

    calls: list[str] = []
    scenario = "json_exhausted"

    def handler(request: httpx.Request) -> httpx.Response:
        qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
        token = qs.get("api_key", "")
        calls.append(token)
        if scenario == "json_exhausted":
            if token == "serp-one-1111":
                return httpx.Response(200, json={"error": "Your account has run out of searches."})
            return httpx.Response(200, json={"organic_results": [{"title": "ok from key 2"}]})
        if scenario == "http_422":
            return httpx.Response(422, json={"error": "Invalid parameter"})
        return httpx.Response(200, json={"error": "Google Flights hasn't returned any results for this query."})

    travel_serpapi.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(travel_serpapi.mcp) as client:
            # 1) HTTP 200 JSON quota error triggers failover to key 2
            r1 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "serpapi_raw_search",
                        "arguments": {"engine": "google_scholar", "params": {"q": "quota test"}},
                    },
                )
            )
            assert "ok from key 2" in json.dumps(r1)
            assert calls == ["serp-one-1111", "serp-two-2222"]

            # 2) HTTP 422 does NOT fail over
            travel_serpapi.reset_serpapi_key_pool()
            calls.clear()
            scenario = "http_422"
            r2 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "serpapi_raw_search",
                        "arguments": {"engine": "google_scholar", "params": {"q": "bad param"}},
                    },
                )
            )
            assert r2["isError"] is True
            assert "422" in r2["error"]
            assert calls == ["serp-one-1111"]

            # 3) _no_results does NOT fail over
            calls.clear()
            scenario = "no_results"
            r3 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "serpapi_raw_search",
                        "arguments": {"engine": "google_scholar", "params": {"q": "empty query"}},
                    },
                )
            )
            assert r3["no_results"] is True
            assert calls == ["serp-one-1111"]
    finally:
        travel_serpapi.set_test_transport(None)


@pytest.mark.asyncio
async def test_serpapi_check_account_aggregates_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERPAPI_API_KEY", "serp-legacy-3333")
    monkeypatch.setenv(
        "SERPAPI_API_KEYS",
        "serp-first-1111, replace_with_serpapi_api_key, serp-second-2222, serp-first-1111",
    )

    balances = {
        "serp-first-1111": (0, 250, 250, "2027-01-12"),
        "serp-second-2222": (200, 250, 50, "2027-01-18"),
        "serp-legacy-3333": (250, 250, 0, "2027-01-25"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
        token = qs.get("api_key", "")
        left, limit, used, renewal = balances[token]
        return httpx.Response(
            200,
            json={
                "account_status": "Active",
                "plan_name": "Free Plan",
                "plan_renewal_date": renewal,
                "searches_per_month": limit,
                "this_month_usage": used,
                "extra_credits": 0,
                "total_searches_left": left,
                "account_rate_limit_per_hour": 50,
                "this_hour_searches": 1,
            },
        )

    travel_serpapi.set_test_transport(httpx.MockTransport(handler))
    try:
        # Simulate slot 2 previously exhausted, then topped up/reset later
        travel_serpapi._serpapi_pool.sync()
        travel_serpapi._serpapi_pool.mark_status(1, "exhausted", cooldown_sec=3600, error="HTTP 429")

        async with Client(travel_serpapi.mcp) as client:
            res = _parse_tool_payload(
                await client.call_tool("call_tool", {"name": "serpapi_check_account", "arguments": {}})
            )
            assert res["total_accounts"] == 3
            assert res["total_searches_left"] == 450
            assert res["searches_per_month"] == 750
            assert res["this_month_usage"] == 300
            assert res["account_rate_limit_per_hour"] == 150
            assert len(res["accounts"]) == 3
            # Slot 1 had 0 left -> marked exhausted; slot 2 recovered -> active_slot advanced to 2
            assert res["accounts"][0]["status"] == "exhausted"
            assert res["accounts"][0]["total_searches_left"] == 0
            assert res["accounts"][1]["status"] == "active"
            assert res["accounts"][1]["is_active"] is True
            assert res["active_slot"] == 2
            assert res["plan_renewal_date"] == "2027-01-18"
            # No raw keys leaked
            serialized = json.dumps(res)
            assert "serp-first-1111" not in serialized
            assert "serp-second-2222" not in serialized
            assert "serp-legacy-3333" not in serialized
    finally:
        travel_serpapi.set_test_transport(None)


@pytest.mark.asyncio
async def test_dashboard_exposes_serpapi_multi_key_slots(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("TELEMETRY_DB_PATH", str(tmp_path / "telemetry.db"))

    class _MockProbe(httpx.AsyncBaseTransport):
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=self._payload)

    class _MockMCPHandshake(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "t1"}]}})

    dashboard.set_test_probe_transports(
        notes_web=_MockProbe({"ok": True, "service": "notes_web", "diagnostics": {}, "firecrawl_pool": {}}),
        github=_MockProbe({"ok": True, "service": "github", "rate_limits": {}}),
        travel=_MockProbe(
            {
                "ok": True,
                "service": "travel",
                "uptime_seconds": 60,
                "git_commit": "abc1234",
                "cache": {"entries": 1, "hits": 0, "misses": 1, "hit_rate": 0.0},
                "serpapi_account": {
                    "configured": True,
                    "ok": True,
                    "active_slot": 2,
                    "total_accounts": 2,
                    "plan_name": "Free Plan",
                    "plan_renewal_date": "2027-01-18",
                    "reset_source": "api",
                    "searches_per_month": 500,
                    "this_month_usage": 300,
                    "total_searches_left": 200,
                    "account_rate_limit_per_hour": 100,
                    "accounts": [
                        {
                            "slot": 1,
                            "key_hint": "serp-1...1111",
                            "status": "exhausted",
                            "is_active": False,
                            "cooldown_remaining_sec": 3500,
                            "total_searches_left": 0,
                            "searches_per_month": 250,
                        },
                        {
                            "slot": 2,
                            "key_hint": "serp-2...2222",
                            "status": "active",
                            "is_active": True,
                            "cooldown_remaining_sec": 0,
                            "total_searches_left": 200,
                            "searches_per_month": 250,
                        },
                    ],
                },
            }
        ),
        notes_web_mcp=_MockMCPHandshake(),
        github_mcp=_MockMCPHandshake(),
        travel_mcp=_MockMCPHandshake(),
    )
    try:
        dash_app = dashboard.create_http_app()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dash_app),
            base_url="http://127.0.0.1:8103",
        ) as client:
            r_home = await client.get("/")
            assert r_home.status_code == 200
            assert 'id="serpKeyCount"' in r_home.text
            assert 'id="serpSlotsList"' in r_home.text
            assert "summarizePoolResets" in r_home.text
            assert "buildPoolBadgeMeta" in r_home.text
            assert "toggleQuotaSlots" in r_home.text

            r_ov = await client.get("/api/overview?include_probes=1")
            assert r_ov.status_code == 200
            serp = r_ov.json()["probes"]["travel"]["serpapi_account"]
            assert serp["total_accounts"] == 2
            assert serp["active_slot"] == 2
            assert serp["total_searches_left"] == 200
            assert len(serp["accounts"]) == 2
    finally:
        dashboard.set_test_probe_transports()


@pytest.mark.asyncio
async def test_serpapi_pool_persistence_24h_cooldown_and_proactive_switch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    from common.serpapi_pool import _serpapi_exhausted_cooldown

    monkeypatch.delenv("SERPAPI_EXHAUSTED_COOLDOWN_SECONDS", raising=False)
    assert _serpapi_exhausted_cooldown() == 86400

    state_file = tmp_path / "serpapi_pool_state.json"
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    monkeypatch.setenv("SERPAPI_API_KEYS", "serp-alpha-secret-1111,serp-beta-secret-2222")
    monkeypatch.setenv("SERPAPI_POOL_STATE_PATH", str(state_file))

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        qs = {k: v[0] for k, v in parse_qs(request.url.query.decode("utf-8")).items()}
        token = qs.get("api_key", "")
        calls.append((token, request.url.path))
        if request.url.path == "/account.json":
            left = 2 if token == "serp-alpha-secret-1111" else 100
            return httpx.Response(
                200,
                json={
                    "account_status": "Active",
                    "plan_name": "Free Plan",
                    "searches_per_month": 250,
                    "this_month_usage": 250 - left,
                    "total_searches_left": left,
                },
            )
        return httpx.Response(
            200,
            json={"organic_results": [{"title": f"ok from {token}", "link": "https://example.com"}]},
        )

    travel_serpapi.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(travel_serpapi.mcp) as client:
            # 1) Account check syncs remaining_quota (slot 1 = 2, slot 2 = 100)
            acct = _parse_tool_payload(
                await client.call_tool("call_tool", {"name": "serpapi_check_account", "arguments": {}})
            )
            assert acct["active_slot"] == 1
            assert state_file.exists()
            raw_disk = state_file.read_text(encoding="utf-8")
            assert "serp-alpha-secret-1111" not in raw_disk
            assert "serp-beta-secret-2222" not in raw_disk

            # 2) Two uncached searches exhaust slot 1 proactively (2 -> 1 -> 0) and advance active_index to slot 2
            calls.clear()
            r1 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "serpapi_raw_search", "arguments": {"engine": "google_scholar", "params": {"q": "p1"}}},
                )
            )
            assert "ok from serp-alpha-secret-1111" in json.dumps(r1)
            assert travel_serpapi._serpapi_pool.active_index == 0

            r2 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "serpapi_raw_search", "arguments": {"engine": "google_scholar", "params": {"q": "p2"}}},
                )
            )
            assert "ok from serp-alpha-secret-1111" in json.dumps(r2)
            assert travel_serpapi._serpapi_pool.active_index == 1

            # 3) Third search goes directly to slot 2 with ZERO wasted HTTP call to slot 1
            calls.clear()
            r3 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "serpapi_raw_search", "arguments": {"engine": "google_scholar", "params": {"q": "p3"}}},
                )
            )
            assert "ok from serp-beta-secret-2222" in json.dumps(r3)
            assert calls == [("serp-beta-secret-2222", "/search.json")]

            # 4) Simulate process restart: reset in-memory pool, next call must still resume directly on slot 2
            travel_serpapi.reset_serpapi_key_pool()
            calls.clear()
            r4 = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "serpapi_raw_search", "arguments": {"engine": "google_scholar", "params": {"q": "p4"}}},
                )
            )
            assert "ok from serp-beta-secret-2222" in json.dumps(r4)
            assert calls == [("serp-beta-secret-2222", "/search.json")]
    finally:
        travel_serpapi.set_test_transport(None)
