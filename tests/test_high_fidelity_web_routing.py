from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client

from common import keenable as keenable_mod
from common.telemetry import reset_telemetry_stores
from servers import notes_web, travel_serpapi


def _parse_payload(result: Any) -> dict[str, Any]:
    if isinstance(result.data, dict):
        return result.data
    if result.content and hasattr(result.content[0], "text"):
        return json.loads(result.content[0].text)
    raise AssertionError(f"Unexpected tool result shape: {result!r}")


@pytest.mark.asyncio
async def test_web_search_demoted_and_recalled_and_positive_docstrings() -> None:
    assert "web_search" not in notes_web.PINNED_TOOLS
    async with Client(notes_web.mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert len(tools) == 10
        assert "web_search" not in tools

        # Positive pre-router trigger phrases on exposed web tools
        for tool_name in ("web_scrape", "web_batch_scrape", "web_map"):
            desc = (tools[tool_name].description or "").lower()
            assert "visa" in desc
            assert "graduate admissions" in desc
            assert "course" in desc
            assert "pdf" in desc

        # BM25 recall for fallback web_search
        res = await client.call_tool("search_tools", {"query": "fallback web search reddit tbs"})
        text = " ".join(getattr(b, "text", "") for b in res.content)
        assert "web_search" in text
        assert "Secondary fallback search ONLY" in text


@pytest.mark.asyncio
async def test_keenable_search_quality_and_no_silent_published_after_strip() -> None:
    captured_payloads: list[dict[str, Any]] = []
    mode = "ok"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        if mode == "422":
            return httpx.Response(422, json={"error": "Unsupported published_after"})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Primary Doc",
                        "url": "https://official.example.edu/admissions",
                        "snippet": "A" * 750,
                    }
                ]
            },
        )

    keenable_mod.keenable_state.reset()
    async with httpx.AsyncClient(
        base_url="https://api.keenable.ai/v1",
        transport=httpx.MockTransport(handler),
    ) as client:
        long_obj = "Find official graduate admissions requirements " * 40
        res_ok = await keenable_mod.keenable_search(
            client,
            query="graduate admissions",
            objective=long_obj,
        )
        assert res_ok["ok"] is True
        assert captured_payloads[0]["disable_cards"] is True
        assert captured_payloads[0]["snippet_max_length"] == 800
        assert len(captured_payloads[0]["objective"]) == 1000

        # HTTP 422 with published_after must NOT silently strip published_after and retry
        mode = "422"
        before = len(captured_payloads)
        res_422 = await keenable_mod.keenable_search(
            client,
            query="recent policy",
            tbs="qdr:w",
        )
        assert res_422["ok"] is False
        assert res_422["status_code"] == 422
        assert len(captured_payloads) == before + 1
        assert "published_after" in captured_payloads[-1]


@pytest.mark.asyncio
async def test_web_search_tbs_firecrawl_first_validation_cache_bypass_and_degrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-tbs-test-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)

    k_calls: list[dict[str, Any]] = []
    fc_calls: list[dict[str, Any]] = []
    fc_should_fail = False

    def k_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        k_calls.append(body)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Keenable Degraded Result",
                        "url": "https://k.example.com/item",
                        "snippet": "Fallback snippet from Keenable",
                    }
                ]
            },
        )

    def fc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        fc_calls.append(body)
        if fc_should_fail:
            return httpx.Response(500, json={"success": False, "error": "Firecrawl outage"})
        return httpx.Response(
            200,
            json={
                "success": True,
                "creditsUsed": 2,
                "data": [
                    {
                        "title": "Fresh Policy Update",
                        "url": "https://gov.example.org/update",
                        "description": "X" * 900,
                    }
                ],
            },
        )

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            # 1) Invalid tbs returns clean validation error
            r_bad = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_search", "arguments": {"query": "test", "tbs": "qdr:invalid"}},
                )
            )
            assert r_bad["isError"] is True
            assert "Invalid tbs" in r_bad["error"]

            # 2) tbs="qdr:w" with provider="auto" routes directly to Firecrawl (0 Keenable calls)
            r_w = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_search", "arguments": {"query": "visa update", "tbs": "qdr:w"}},
                )
            )
            assert r_w["provider"] == "firecrawl"
            assert "credit_usage" not in r_w
            assert "credits_note" not in r_w
            assert len(r_w["results"][0]["snippet"]) >= 800
            assert len(fc_calls) == 1
            assert len(k_calls) == 0
            assert fc_calls[0]["tbs"] == "qdr:w"

            # Repeat qdr:w hits cache (TTL=300s)
            r_w_cached = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_search", "arguments": {"query": "visa update", "tbs": "qdr:w"}},
                )
            )
            assert r_w_cached["cached"] is True
            assert r_w_cached["provider"] == "cache"
            assert len(fc_calls) == 1

            # 3) tbs="sbd:1,qdr:w" routes directly to Firecrawl AND bypasses cache on repeat
            r_sbd1 = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_search", "arguments": {"query": "breaking news", "tbs": "sbd:1,qdr:w"}},
                )
            )
            r_sbd2 = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_search", "arguments": {"query": "breaking news", "tbs": "sbd:1,qdr:w"}},
                )
            )
            assert r_sbd1["cached"] is False
            assert r_sbd2["cached"] is False
            assert len(fc_calls) == 3
            assert fc_calls[-1]["tbs"] == "sbd:1,qdr:w"

            # tbs="qdr:d" also bypasses cache
            await client.call_tool(
                "call_tool",
                {"name": "web_search", "arguments": {"query": "today alert", "tbs": "qdr:d"}},
            )
            await client.call_tool(
                "call_tool",
                {"name": "web_search", "arguments": {"query": "today alert", "tbs": "qdr:d"}},
            )
            assert len(fc_calls) == 5

            # 4) Firecrawl failure on tbs degrades to Keenable with recency_warning
            fc_should_fail = True
            r_deg = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_search", "arguments": {"query": "outage test", "tbs": "qdr:m"}},
                )
            )
            assert r_deg["provider"] == "keenable"
            assert r_deg["fallback_from"] == "firecrawl"
            assert "recency_warning" in r_deg
            assert len(k_calls) == 1
            assert "published_after" in k_calls[0]
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_silent_truncation_upgrade_graceful_downgrade_reddit_protection_and_spa_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-upgrade-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)

    fc_calls: list[dict[str, Any]] = []

    def k_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        urls = body.get("urls") or []
        results = []
        for u in urls:
            if "reddit.com" in u:
                results.append(
                    {
                        "url": u,
                        "title": "Long Reddit Thread",
                        "content": "Reddit comment body. " * 2600,
                        "truncated": True,
                    }
                )
            elif "spa-course" in u:
                results.append({"url": u, "title": "Course Catalog", "content": "Loading..."})
            elif "fc-fail-long" in u:
                results.append(
                    {
                        "url": u,
                        "title": "Long Doc FC Fails",
                        "content": "Long Keenable content. " * 2500,
                        "truncated": True,
                    }
                )
            elif "long-upgrade" in u:
                results.append(
                    {
                        "url": u,
                        "title": "Long Doc",
                        "content": "Truncated body. " * 50,
                        "truncated": True,
                    }
                )
            else:
                results.append({"url": u, "title": "Normal", "content": "Short normal page."})
        return httpx.Response(200, json={"results": results})

    def fc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        fc_calls.append(body)
        target = body.get("url", "")
        if "fc-fail-long" in target:
            return httpx.Response(500, json={"success": False, "error": "Firecrawl error"})
        if "spa-course" in target:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "creditsUsed": 1,
                    "data": {"markdown": "# CS 236700\nFull rendered course syllabus.", "metadata": {}},
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "creditsUsed": 1,
                "data": {
                    "markdown": (
                        "# Full Firecrawl Document\n"
                        + ("Intro paragraph. " * 200)
                        + "\n[Visa Form](https://embassy.example.gov/forms/visa.pdf)\n"
                        + "[Dynamic Guide](https://uni.example.edu/download.php?doc=handbook)\n"
                        + "[Self Link](https://docs.example.edu/long-upgrade)\n"
                    ),
                    "metadata": {"title": "Full Doc"},
                },
            },
        )

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            # 1) Reddit is built-in Firecrawl-unsupported: NEVER escalates to Firecrawl even when truncated
            r_reddit = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://www.reddit.com/r/gradadmissions/comments/abc/thread"},
                )
            )
            assert r_reddit["provider"] == "keenable"
            assert r_reddit["keenable_truncated_warning"] is True
            assert "truncated" in r_reddit["hint"].lower()
            assert len(fc_calls) == 0

            # 2) Truncated normal page silently upgrades to Firecrawl + surfaces discovered_pdf_links past max_chars
            r_upg = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://docs.example.edu/long-upgrade", "max_chars": 1000},
                )
            )
            assert r_upg["provider"] == "firecrawl"
            assert r_upg["escalated_from"] == "keenable"
            assert "discovered_pdf_links" in r_upg
            assert "https://embassy.example.gov/forms/visa.pdf" in r_upg["discovered_pdf_links"]
            assert "https://uni.example.edu/download.php?doc=handbook" in r_upg["discovered_pdf_links"]
            assert "https://docs.example.edu/long-upgrade" not in r_upg["discovered_pdf_links"]

            # 3) Truncated page where Firecrawl errors gracefully downgrades to Keenable Markdown
            r_down = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://docs.example.edu/fc-fail-long"},
                )
            )
            assert r_down.get("isError") is not True
            assert r_down["provider"] == "keenable"
            assert r_down["keenable_truncated_warning"] is True
            assert "Long Keenable content." in r_down["markdown"]

            # 4) SPA loading shell escalation auto-applies waitFor=2000 on Firecrawl
            r_spa = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://courses.example.edu/spa-course"},
                )
            )
            assert r_spa["provider"] == "firecrawl"
            assert "CS 236700" in r_spa["markdown"]
            spa_fc_req = next(c for c in fc_calls if "spa-course" in c.get("url", ""))
            assert spa_fc_req["waitFor"] == 2000
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_web_batch_scrape_unreadable_and_truncated_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-batch-cov-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)

    def k_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        urls = body.get("urls") or []
        results = []
        for u in urls:
            if "long" in u:
                results.append({"url": u, "title": "Long", "content": "Word " * 500})
            elif "broken" in u:
                results.append({"url": u, "error": "HTTP 502 Bad Gateway"})
            else:
                results.append({"url": u, "title": "Short", "content": "Short OK content."})
        return httpx.Response(200, json={"results": results})

    def fc_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"success": False, "error": "Upstream 500"})

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            res = _parse_payload(
                await client.call_tool(
                    "web_batch_scrape",
                    {
                        "urls": [
                            "https://example.com/short",
                            "https://example.com/long",
                            "https://example.com/broken",
                        ],
                        "max_chars_per_page": 600,
                    },
                )
            )
            assert "credit_usage" not in res
            assert "unreadable_urls" in res
            assert any(item["url"] == "https://example.com/broken" for item in res["unreadable_urls"])
            assert res["truncated_urls"] == ["https://example.com/long"]
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_contextvar_telemetry_records_sqlite_without_credit_usage_in_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "telemetry_ctx.db"
    monkeypatch.setenv("TELEMETRY_DB_PATH", str(db_path))
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-ctx-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setenv("SERPAPI_API_KEY", "serp-ctx-key")
    reset_telemetry_stores()

    def fc_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "creditsUsed": 3,
                "data": {"markdown": "# Telemetry Test\nContent.", "metadata": {"title": "Test"}},
            },
        )

    class _SerpTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"properties": [{"name": "Hotel CTX", "property_token": "ht_1"}]})

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(fc_handler))
    travel_serpapi.set_test_transport(_SerpTransport())
    try:
        app_notes = notes_web.create_http_app()
        async with (
            app_notes.router.lifespan_context(app_notes),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_notes),
                base_url="http://testserver",
            ) as http_client,
        ):
            resp = await http_client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "web_scrape", "arguments": {"url": "https://example.com/ctx"}},
                },
            )
            assert resp.status_code == 200
            assert "credit_usage" not in resp.text

        app_travel = travel_serpapi.create_http_app()
        async with (
            app_travel.router.lifespan_context(app_travel),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_travel),
                base_url="http://testserver",
            ) as http_client,
        ):
            resp_t = await http_client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "hotels_search",
                        "arguments": {
                            "query": "Tokyo",
                            "check_in_date": "2027-04-01",
                            "check_out_date": "2027-04-03",
                        },
                    },
                },
            )
            assert resp_t.status_code == 200
            assert "serpapi_usage" not in resp_t.text

        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT service, tool_name, firecrawl_credits, provider, cache_hit FROM events ORDER BY id ASC"
        ).fetchall()
        conn.close()
        assert ("notes_web", "web_scrape", 3.0, "firecrawl", 0) in rows
        assert ("travel", "hotels_search", 0.0, "serpapi", 0) in rows
    finally:
        notes_web.set_test_transports()
        travel_serpapi.set_test_transport(None)
        reset_telemetry_stores()
