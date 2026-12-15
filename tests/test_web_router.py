from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client

from common.telemetry import TelemetryStore
from servers import notes_web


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
    raise AssertionError(f"Unexpected tool output shape: {result!r}")


@pytest.mark.asyncio
async def test_web_search_keenable_primary_cooldown_fallback_and_provider_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setenv("KEENABLE_ALLOW_KEYLESS", "true")
    monkeypatch.setenv("KEENABLE_RATELIMIT_COOLDOWN_SECONDS", "120")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-router-test-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)

    k_calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    fc_calls: list[tuple[str, dict[str, Any]]] = []
    k_mode = "ok"

    def k_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        k_calls.append((request.url.path, body, hdrs))
        if k_mode == "429":
            return httpx.Response(429, headers={"Retry-After": "90"}, json={"error": "rate limit"})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Visa Guide 2026",
                        "url": "https://embassy.example.gov/visa",
                        "snippet": "Latest 2026 requirements",
                        "published_at": "2026-10-01T00:00:00Z",
                    }
                ],
                "usage": {"credits_remaining": 99500},
            },
        )

    def fc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        fc_calls.append((request.url.path, body))
        if request.url.path == "/v2/search":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "creditsUsed": 2,
                    "data": [
                        {
                            "title": "Firecrawl Fallback Result",
                            "url": "https://fc.example.com/result",
                            "description": "Fallback snippet",
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            # 1) Default auto -> Keenable primary hit (0 Firecrawl credits, routing_credits_saved=2)
            r1 = _parse_payload(
                await client.call_tool("web_search", {"query": "visa checklist 2026", "tbs": "qdr:m", "limit": 5})
            )
            assert r1["provider"] == "keenable"
            assert r1["cached"] is False
            assert r1["results"][0]["title"] == "Visa Guide 2026"
            assert r1["results"][0]["snippet"] == "Latest 2026 requirements"
            assert r1["results"][0]["date"] == "2026-10-01T00:00:00Z"
            assert r1["results"][0]["source"] == "keenable"
            assert r1["credit_usage"]["credits_used"] == 0
            assert r1["credit_usage"]["precision"] == "routed_zero"
            assert r1["credit_usage"]["provider"] == "keenable"
            assert r1["credit_usage"]["routing_credits_saved"] == 2
            assert r1["credit_usage"]["burst_summary"]["burst_total_credits"] == 0
            assert r1["credit_usage"]["burst_summary"]["burst_credits_saved_by_routing"] == 2
            assert r1["credit_usage"]["burst_summary"]["keenable_calls"] == 1
            assert r1["credit_usage"]["burst_summary"]["keenable_breakdown"] == "web_search: 1"
            assert "[keenable: 0]" not in r1["credit_usage"]["burst_summary"]["burst_breakdown"]
            assert len(fc_calls) == 0
            assert k_calls[0][0] == "/v1/search/public"
            assert "published_after" in k_calls[0][1]

            # 2) Repeat query hits local cache at 0 credits & 0 network calls
            r1_cached = _parse_payload(
                await client.call_tool("web_search", {"query": "visa checklist 2026", "tbs": "qdr:m", "limit": 5})
            )
            assert r1_cached["cached"] is True
            assert r1_cached["credit_usage"]["precision"] == "cached_zero"
            assert len(k_calls) == 1

            # 3) Explicit provider='firecrawl' bypasses Keenable
            r_fc = _parse_payload(await client.call_tool("web_search", {"query": "fc direct", "provider": "firecrawl"}))
            assert r_fc["provider"] == "firecrawl"
            assert r_fc["credit_usage"]["credits_used"] == 2
            assert len(k_calls) == 1
            assert len(fc_calls) == 1

            # 4) Keenable 429 triggers cooldown + automatic Firecrawl fallback
            k_mode = "429"
            r_fb = _parse_payload(await client.call_tool("web_search", {"query": "trigger fallback"}))
            assert r_fb["provider"] == "firecrawl"
            assert r_fb["fallback_from"] == "keenable"
            assert "429" in r_fb["fallback_reason"]
            assert r_fb["credit_usage"]["credits_used"] == 2
            assert len(k_calls) == 2

            # 5) During cooldown, auto skips Keenable cleanly without hitting Keenable again
            r_cd = _parse_payload(await client.call_tool("web_search", {"query": "during cooldown"}))
            assert r_cd["provider"] == "firecrawl"
            assert len(k_calls) == 2

            # 6) Explicit provider='keenable' during cooldown errors without falling back to Firecrawl
            fc_before = len(fc_calls)
            r_k_only = _parse_payload(
                await client.call_tool("web_search", {"query": "strict keenable", "provider": "keenable"})
            )
            assert r_k_only["isError"] is True
            assert len(fc_calls) == fc_before
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_web_scrape_smart_routing_escalation_force_firecrawl_and_dynamic_pdf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.setenv("KEENABLE_API_KEY", "keen_test_secret_123456")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-router-test-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setenv("MAX_SINGLE_READ_CHARS", "1500")

    k_calls: list[dict[str, Any]] = []
    fc_calls: list[dict[str, Any]] = []
    probe_calls: list[str] = []

    long_article = "# University Exchange\n" + ("Course catalog item. " * 60) + "\n## Deadlines\nApply by May 1."

    def k_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-API-Key") == "keen_test_secret_123456"
        body = json.loads(request.content.decode("utf-8"))
        k_calls.append(body)
        urls = body.get("urls") or []
        results = []
        for u in urls:
            if "cloudflare-site" in u:
                results.append(
                    {
                        "url": u,
                        "title": "Just a moment",
                        "content": "Just a moment... Checking your browser before accessing",
                    }
                )
            else:
                results.append(
                    {
                        "url": u,
                        "title": "Exchange Fact Sheet",
                        "content": long_article,
                    }
                )
        return httpx.Response(200, json={"results": results, "usage": {"credits_remaining": 88000}})

    def fc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        fc_calls.append(body)
        url = body.get("url", "")
        if body.get("parsers"):
            mode = body["parsers"][0].get("mode")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "creditsUsed": 3,
                    "data": {
                        "markdown": f"# Parsed PDF ({mode})\nBody for {url}",
                        "metadata": {"title": "Official PDF", "sourceURL": url},
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "creditsUsed": 1,
                "data": {
                    "markdown": f"# Firecrawl Rendered\nVerified content for {url}\n" + ("Detailed paragraph. " * 25),
                    "metadata": {"title": "Rendered", "sourceURL": url},
                },
            },
        )

    def probe_handler(request: httpx.Request) -> httpx.Response:
        probe_calls.append(f"{request.method} {request.url}")
        u = str(request.url)
        if u == "https://uni.example.edu/download.php?id=99":
            return httpx.Response(302, headers={"Location": "https://cdn.uni.example.edu/files/factsheet"})
        if u == "https://cdn.uni.example.edu/files/factsheet":
            return httpx.Response(200, headers={"Content-Type": "application/pdf"})
        if u == "https://evil.example.com/download.php?id=1":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret.pdf"})
        return httpx.Response(200, headers={"Content-Type": "text/html"})

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
        probe=httpx.MockTransport(probe_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            # 1) Normal webpage hits Keenable Fetch (0 Firecrawl credits) + caches for pagination
            r_web = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://uni.example.edu/exchange", "max_chars": 1000},
                )
            )
            assert r_web["provider"] == "keenable"
            assert r_web["content_type"] == "webpage"
            assert r_web["truncated"] is True
            assert [h["title"] for h in r_web["outline"]] == ["University Exchange", "Deadlines"]
            assert r_web["credit_usage"]["credits_used"] == 0
            assert r_web["credit_usage"]["precision"] == "routed_zero"
            assert r_web["credit_usage"]["routing_credits_saved"] == 1
            assert len(fc_calls) == 0

            r_kw = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://uni.example.edu/exchange", "find_keyword": "May 1"},
                )
            )
            assert r_kw["cached"] is True
            assert r_kw["provider"] == "keenable"
            assert "May 1" in r_kw["markdown"]

            # 2) force_firecrawl=True bypasses cached Keenable entry and refreshes via Firecrawl
            r_force = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://uni.example.edu/exchange", "force_firecrawl": True},
                )
            )
            assert r_force["provider"] == "firecrawl"
            assert "Firecrawl Rendered" in r_force["markdown"]
            assert r_force["credit_usage"]["credits_used"] == 1

            # Anti-bot shell on Keenable escalates to Firecrawl; burst_summary cleanly splits Keenable vs Firecrawl
            k_before = len(k_calls)
            r_esc = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://cloudflare-site.example.com/post"})
            )
            assert len(k_calls) == k_before + 1
            assert r_esc["provider"] == "firecrawl"
            assert r_esc["escalated_from"] == "keenable"
            assert "Firecrawl Rendered" in r_esc["markdown"]
            assert r_esc["credit_usage"]["credits_used"] == 1
            esc_bs = r_esc["credit_usage"]["burst_summary"]
            assert esc_bs["burst_total_credits"] == 2
            assert "web_scrape ×2: 2" in esc_bs["burst_breakdown"]
            assert "[keenable: 0]" not in esc_bs["burst_breakdown"]
            assert esc_bs["keenable_calls"] == 1
            assert esc_bs["keenable_breakdown"] == "web_scrape: 1"

            # Follow-up read hits verified Firecrawl cache at 0 credits
            r_esc_cached = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://cloudflare-site.example.com/post"})
            )
            assert r_esc_cached["cached"] is True
            assert r_esc_cached["provider"] == "firecrawl"

            # 4) .pdf URL routes directly to Firecrawl PDF parser without Keenable or probe
            k_before = len(k_calls)
            p_before = len(probe_calls)
            r_pdf = _parse_payload(await client.call_tool("web_scrape", {"url": "https://uni.example.edu/guide.pdf"}))
            assert len(k_calls) == k_before
            assert len(probe_calls) == p_before
            assert r_pdf["content_type"] == "pdf"
            assert r_pdf["provider"] == "firecrawl"
            assert r_pdf["credit_usage"]["credits_used"] == 3

            # 5) Dynamic PDF URL (download.php?id=99 -> 302 -> application/pdf) probed & routed to Firecrawl PDF
            k_before = len(k_calls)
            r_dyn_pdf = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://uni.example.edu/download.php?id=99"})
            )
            assert len(k_calls) == k_before
            assert r_dyn_pdf["content_type"] == "pdf"
            assert r_dyn_pdf["pdf_detect_reason"] == "head_headers"
            assert "Parsed PDF (auto)" in r_dyn_pdf["markdown"]

            # 6) Redirect SSRF attack (302 -> 127.0.0.1) is blocked before following redirect
            r_ssrf = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://evil.example.com/download.php?id=1"})
            )
            assert r_ssrf["isError"] is True
            assert "Blocked private/non-routable IP" in r_ssrf["error"]
            assert all("127.0.0.1" not in call for call in probe_calls)

            # 7) Explicit pdf_mode='ocr' passes mode='ocr' to Firecrawl
            r_ocr = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://uni.example.edu/scanned.pdf", "pdf_mode": "ocr"},
                )
            )
            assert "Parsed PDF (ocr)" in r_ocr["markdown"]
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_web_batch_scrape_mixed_router_and_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-router-test-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setenv("BATCH_SOFT_MAX_URLS", "10")

    def k_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        results = []
        for u in body.get("urls") or []:
            if "blocked" in u:
                results.append({"url": u, "title": "Denied", "content": "403 Forbidden - Access Denied"})
            else:
                results.append({"url": u, "title": "OK", "content": f"Keenable clean body for {u}"})
        return httpx.Response(200, json={"results": results})

    def fc_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/team/credit-usage":
            return httpx.Response(200, json={"success": True, "data": {"remainingCredits": 480}})
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        url = body.get("url", "")
        if body.get("parsers"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "creditsUsed": 5,
                    "data": {"markdown": f"PDF text {url}", "metadata": {"sourceURL": url}},
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "creditsUsed": 1,
                "data": {"markdown": f"Firecrawl bypassed {url}", "metadata": {"sourceURL": url}},
            },
        )

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
    )
    try:
        notes_web._set_cached_web(
            "scrape",
            "https://example.com/cached",
            "main=True",
            "Already cached",
            {},
            provider="keenable",
        )
        async with Client(notes_web.mcp) as client:
            res = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "web_batch_scrape",
                        "arguments": {
                            "urls": [
                                "https://example.com/cached",
                                "https://example.com/normal1",
                                "https://example.com/normal2",
                                "https://example.com/blocked",
                                "https://example.com/handout.pdf",
                            ],
                            "page_limit": 10,
                        },
                    },
                )
            )
            assert res["total_pages"] == 5
            assert res["provider_breakdown"] == {"cache": 1, "keenable": 2, "firecrawl": 2, "failed": 0}
            assert res["credit_usage"]["credits_used"] == 6  # 1 (blocked) + 5 (PDF); normal1 & normal2 = 0
            assert res["credit_usage"]["routing_credits_saved"] == 2
            assert res["credit_usage"]["provider"] == "mixed"
            assert res["credit_usage"]["burst_summary"]["burst_breakdown"] == "web_batch_scrape: 6"
            assert res["credit_usage"]["burst_summary"]["keenable_calls"] == 1
            assert res["credit_usage"]["burst_summary"]["keenable_breakdown"] == "web_batch_scrape: 1"

            # Follow-up web_scrape on Keenable-warmed URL hits cache at 0 credits
            r_follow = _parse_payload(await client.call_tool("web_scrape", {"url": "https://example.com/normal1"}))
            assert r_follow["cached"] is True
            assert r_follow["credit_usage"]["credits_used"] == 0

            # web_check_credit_usage includes Keenable snapshot and routing savings
            chk = _parse_payload(
                await client.call_tool("call_tool", {"name": "web_check_credit_usage", "arguments": {}})
            )
            assert chk["keenable"]["search_calls"] == 0
            assert chk["keenable"]["fetch_calls"] == 1
            assert chk["server_diagnostics"]["estimated_credits_saved_by_routing"] == 2
            assert chk["server_diagnostics"]["routing_stats"]["pdf_firecrawl_calls"] == 1
    finally:
        notes_web.set_test_transports()


def test_telemetry_store_migrates_legacy_schema(tmp_path: Path) -> None:
    import time

    now_ts = time.time()
    db_file = tmp_path / "legacy_telemetry.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        f"""
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            service TEXT NOT NULL,
            domain TEXT NOT NULL,
            rpc_method TEXT NOT NULL,
            tool_name TEXT NOT NULL DEFAULT '',
            is_bm25 INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            http_status INTEGER NOT NULL DEFAULT 200,
            latency_ms REAL NOT NULL DEFAULT 0,
            input_chars INTEGER NOT NULL DEFAULT 0,
            output_chars INTEGER NOT NULL DEFAULT 0,
            est_input_tokens INTEGER NOT NULL DEFAULT 0,
            est_output_tokens INTEGER NOT NULL DEFAULT 0,
            firecrawl_credits REAL NOT NULL DEFAULT 0,
            cache_hit INTEGER NOT NULL DEFAULT 0,
            client_ip TEXT NOT NULL DEFAULT '',
            user_agent TEXT NOT NULL DEFAULT '',
            client_name TEXT NOT NULL DEFAULT '',
            client_version TEXT NOT NULL DEFAULT '',
            args_preview TEXT NOT NULL DEFAULT '',
            error_summary TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO events (ts, service, domain, rpc_method, tool_name, status, firecrawl_credits)
        VALUES ({now_ts - 60.0}, 'notes_web', 'firecrawl', 'tools/call', 'web_scrape', 'ok', 1.0);
        """
    )
    conn.commit()
    conn.close()

    store = TelemetryStore(db_file)
    try:
        cols = {str(r["name"]) for r in store._conn.execute("PRAGMA table_info(events)").fetchall()}
        assert "provider" in cols
        assert "routing_credits_saved" in cols
        ov = store.get_overview(range_key="24h", service="all", now=now_ts)
        assert ov["kpis"]["calls"] == 1
        assert ov["kpis"]["credits_used"] == 1
        assert ov["kpis"]["est_credits_saved_by_routing"] == 0
    finally:
        store.close()
