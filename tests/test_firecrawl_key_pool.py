from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastmcp import Client

from servers import notes_web


def _parse_tool_payload(res: Any) -> Any:
    if getattr(res, "data", None) is not None:
        return res.data
    if getattr(res, "structured_content", None) is not None:
        return res.structured_content
    texts = [getattr(c, "text", "") for c in getattr(res, "content", []) if getattr(c, "text", None)]
    raw = "\n".join(texts).strip()
    return json.loads(raw) if raw else {}


@pytest.mark.asyncio
async def test_firecrawl_sticky_failover_on_402_401_and_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEYS", "fc-key-alpha-1111, fc-key-beta-2222, fc-key-gamma-3333")
    monkeypatch.setenv("FIRECRAWL_EXHAUSTED_COOLDOWN_SECONDS", "3600")
    monkeypatch.setenv("FIRECRAWL_RATELIMIT_COOLDOWN_SECONDS", "60")

    calls: list[tuple[str, str, str]] = []
    # Track per-key behavior dynamically
    mode: dict[str, int] = {
        "fc-key-alpha-1111": 402,  # exhausted
        "fc-key-beta-2222": 429,  # rate-limited temporarily
        "fc-key-gamma-3333": 200,  # healthy
    }

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip()
        calls.append((token, request.method, request.url.path))
        status = mode.get(token, 500)
        if status == 402:
            return httpx.Response(402, json={"success": False, "error": "Insufficient credits"})
        if status == 401:
            return httpx.Response(401, json={"success": False, "error": "Invalid token"})
        if status == 429:
            return httpx.Response(
                429,
                headers={"Retry-After": "15"},
                json={"success": False, "error": "Rate limit exceeded"},
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"markdown": f"scraped by {token}", "metadata": {"title": "OK"}},
            },
        )

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(handler))
    try:
        async with Client(notes_web.mcp) as client:
            # 1) Key 1 -> 402 (exhausted), Key 2 -> 429 (rate_limited), Key 3 -> 200
            r1 = _parse_tool_payload(
                await client.call_tool("web_scrape", {"url": "https://example.com/a", "refresh": True})
            )
            assert "scraped by fc-key-gamma-3333" in r1["markdown"]
            assert r1["credit_usage"]["account_slot"] == 3
            assert r1["credit_usage"]["credits_used"] == 1
            assert [c[0] for c in calls] == [
                "fc-key-alpha-1111",
                "fc-key-beta-2222",
                "fc-key-gamma-3333",
            ]

            # 2) Next call should go straight to Key 3 (sticky active_index moved past exhausted Key 1)
            calls.clear()
            r2 = _parse_tool_payload(
                await client.call_tool("web_scrape", {"url": "https://example.com/b", "refresh": True})
            )
            assert "scraped by fc-key-gamma-3333" in r2["markdown"]
            assert r2["credit_usage"]["account_slot"] == 3
            assert [c[0] for c in calls] == ["fc-key-gamma-3333"]

            # 3) If Key 3 returns 401 and all keys are now unavailable -> aggregated error without leaking full keys
            calls.clear()
            mode["fc-key-gamma-3333"] = 401
            r3 = _parse_tool_payload(
                await client.call_tool("web_scrape", {"url": "https://example.com/c", "refresh": True})
            )
            assert r3["isError"] is True
            assert r3["credit_usage"]["credits_used"] == 0
            assert r3["credit_usage"]["scope"] == "none"
            assert "All 3 Firecrawl API keys" in r3["error"]
            assert "exhausted" in r3["error"]
            assert "rate_limited" in r3["error"]
            assert "invalid" in r3["error"]
            assert "fc-key-alpha-1111" not in r3["error"]
            assert "fc-key-gamma-3333" not in r3["error"]
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)


@pytest.mark.asyncio
async def test_firecrawl_no_failover_on_404_or_422(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEYS", "fc-key-one-1111,fc-key-two-2222")

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        calls.append(token)
        return httpx.Response(422, json={"success": False, "error": "Invalid URL"})

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(handler))
    try:
        async with Client(notes_web.mcp) as client:
            res = _parse_tool_payload(
                await client.call_tool("web_scrape", {"url": "https://bad.invalid", "refresh": True})
            )
            assert res["isError"] is True
            assert "422" in res["error"]
            assert calls == ["fc-key-one-1111"]
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)


@pytest.mark.asyncio
async def test_firecrawl_job_affinity_for_crawl_batch_and_interact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEYS", "fc-acc-1-aaaa,fc-acc-2-bbbb")

    recorded: list[tuple[str, str, str]] = []
    acc1_exhausted = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal acc1_exhausted
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        path = request.url.path
        recorded.append((token, request.method, path))

        if path == "/v2/crawl" and request.method == "POST":
            return httpx.Response(200, json={"success": True, "id": "crawl_acc1"})
        if path == "/v2/crawl/crawl_acc1" and request.method == "GET":
            if token != "fc-acc-1-aaaa":
                return httpx.Response(404, json={"error": "Job not found"})
            return httpx.Response(200, json={"status": "completed", "data": []})

        if path == "/v2/scrape" and request.method == "POST":
            if token == "fc-acc-1-aaaa" and acc1_exhausted:
                return httpx.Response(402, json={"error": "Insufficient credits"})
            return httpx.Response(
                200,
                json={"success": True, "data": {"markdown": "hello", "metadata": {"scrapeId": "scr_acc1"}}},
            )
        if path == "/v2/scrape/scr_acc1/interact":
            if token != "fc-acc-1-aaaa":
                return httpx.Response(404, json={"error": "Session not found"})
            return httpx.Response(200, json={"success": True, "output": "ok"})

        if path == "/v2/batch/scrape" and request.method == "POST":
            return httpx.Response(200, json={"success": True, "id": "batch_acc2"})
        if path == "/v2/batch/scrape/batch_acc2" and request.method == "GET":
            if token != "fc-acc-2-bbbb":
                return httpx.Response(404, json={"error": "Batch not found"})
            return httpx.Response(200, json={"status": "completed", "data": []})

        return httpx.Response(404, json={"error": "unexpected"})

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(handler))
    try:
        async with Client(notes_web.mcp) as client:
            # Start crawl and interact session on Account 1
            crawl_res = _parse_tool_payload(
                await client.call_tool("call_tool", {"name": "web_crawl", "arguments": {"url": "https://example.com"}})
            )
            assert crawl_res["id"] == "crawl_acc1"

            interact_res = _parse_tool_payload(
                await client.call_tool(
                    "call_tool", {"name": "web_interact_start", "arguments": {"url": "https://example.com"}}
                )
            )
            assert interact_res["scrape_id"] == "scr_acc1"

            # Now Account 1 runs out of credits -> new scrape flips active_index to Account 2
            acc1_exhausted = True
            scrape_res = _parse_tool_payload(
                await client.call_tool("web_scrape", {"url": "https://example.com/new", "refresh": True})
            )
            assert scrape_res["markdown"] == "hello"
            assert notes_web._firecrawl_pool.active_index == 1

            # Existing crawl_acc1 and scr_acc1 MUST still route to Account 1 via job affinity
            recorded.clear()
            status_res = _parse_tool_payload(
                await client.call_tool(
                    "call_tool", {"name": "web_crawl_status", "arguments": {"crawl_id": "crawl_acc1"}}
                )
            )
            assert status_res["status"] == "completed"
            assert recorded == [("fc-acc-1-aaaa", "GET", "/v2/crawl/crawl_acc1")]

            recorded.clear()
            act_res = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_interact_action", "arguments": {"scrape_id": "scr_acc1", "prompt": "click"}},
                )
            )
            assert act_res["output"] == "ok"
            stop_res = _parse_tool_payload(
                await client.call_tool(
                    "call_tool", {"name": "web_interact_stop", "arguments": {"scrape_id": "scr_acc1"}}
                )
            )
            assert stop_res["success"] is True
            assert [r[0] for r in recorded] == ["fc-acc-1-aaaa", "fc-acc-1-aaaa"]

            # New batch job runs on Account 2 and polls on Account 2
            recorded.clear()
            batch_res = _parse_tool_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "web_batch_scrape",
                        "arguments": {"urls": ["https://example.com/1"], "wait": True, "poll_interval_sec": 0.01},
                    },
                )
            )
            assert batch_res["status"] == "completed"
            assert [r[0] for r in recorded] == ["fc-acc-2-bbbb", "fc-acc-2-bbbb"]
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)


@pytest.mark.asyncio
async def test_firecrawl_credit_usage_aggregates_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-legacy-3333")
    monkeypatch.setenv("FIRECRAWL_API_KEYS", "fc-first-1111,fc-second-2222,fc-first-1111")

    balances = {
        "fc-first-1111": -1,
        "fc-second-2222": 450,
        "fc-legacy-3333": 500,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        rem = balances[token]
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "remainingCredits": rem,
                    "planCredits": 500,
                    "billingPeriodStart": "2026-11-24T12:50:10.211Z",
                    "billingPeriodEnd": "2026-12-24T12:50:10.211Z",
                },
            },
        )

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(handler))
    try:
        # Simulate slot 1 previously exhausted, then topped up later
        notes_web._firecrawl_pool.sync()
        notes_web._firecrawl_pool.mark_status(1, "exhausted", cooldown_sec=3600, error="HTTP 402")

        async with Client(notes_web.mcp) as client:
            res = _parse_tool_payload(
                await client.call_tool("call_tool", {"name": "web_check_credit_usage", "arguments": {}})
            )
            assert res["success"] is True
            assert res["total_accounts"] == 3
            assert res["total_remaining_credits"] == 950
            assert len(res["accounts"]) == 3
            assert res["credit_usage"]["credits_used"] == 0
            assert res["credit_usage"]["scope"] == "none"
            # Slot 1 had -1 credits -> marked exhausted, clamped to 0 in total; active_slot advanced to slot 2
            assert res["accounts"][0]["status"] == "exhausted"
            assert res["accounts"][0]["remaining_credits"] == -1
            assert res["accounts"][0]["billing_period_start"] == "2026-11-24T12:50:10.211Z"
            assert res["accounts"][0]["billing_period_end"] == "2026-12-24T12:50:10.211Z"
            assert res["accounts"][1]["status"] == "active"
            assert res["active_slot"] == 2
            # No raw keys leaked
            serialized = json.dumps(res)
            assert "fc-first-1111" not in serialized
            assert "fc-second-2222" not in serialized
            assert "fc-legacy-3333" not in serialized
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)
