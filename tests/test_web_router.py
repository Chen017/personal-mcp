from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client

from common.keenable import keenable_fetch
from common.telemetry import TelemetryStore
from common.web_router import DEFAULT_FIRECRAWL_EXCLUDE_TAGS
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
            # 1) Default auto (no tbs) -> Keenable primary hit (0 Firecrawl credits)
            r1 = _parse_payload(await client.call_tool("web_search", {"query": "visa checklist 2026", "limit": 5}))
            assert r1["provider"] == "keenable"
            assert r1["cached"] is False
            assert r1["results"][0]["title"] == "Visa Guide 2026"
            assert r1["results"][0]["snippet"] == "Latest 2026 requirements"
            assert r1["results"][0]["date"] == "2026-10-01T00:00:00Z"
            assert r1["results"][0]["source"] == "keenable"
            assert "credit_usage" not in r1
            assert "credits_note" not in r1
            assert len(fc_calls) == 0
            assert k_calls[0][0] == "/v1/search/public"
            assert k_calls[0][1]["disable_cards"] is True
            assert k_calls[0][1]["snippet_max_length"] == 800

            # 2) Repeat query hits local cache at 0 credits & 0 network calls
            r1_cached = _parse_payload(
                await client.call_tool("web_search", {"query": "visa checklist 2026", "limit": 5})
            )
            assert r1_cached["cached"] is True
            assert r1_cached["provider"] == "cache"
            assert "credit_usage" not in r1_cached
            assert len(k_calls) == 1

            # 3) Explicit provider='firecrawl' bypasses Keenable
            r_fc = _parse_payload(await client.call_tool("web_search", {"query": "fc direct", "provider": "firecrawl"}))
            assert r_fc["provider"] == "firecrawl"
            assert "credit_usage" not in r_fc
            assert len(k_calls) == 1
            assert len(fc_calls) == 1

            # 4) Keenable 429 triggers cooldown + automatic Firecrawl fallback
            k_mode = "429"
            r_fb = _parse_payload(await client.call_tool("web_search", {"query": "trigger fallback"}))
            assert r_fb["provider"] == "firecrawl"
            assert r_fb["fallback_from"] == "keenable"
            assert "429" in r_fb["fallback_reason"]
            assert "credit_usage" not in r_fb
            assert len(k_calls) == 2

            # 5) During cooldown, auto skips Keenable cleanly without hitting Keenable again
            r_cd = _parse_payload(await client.call_tool("web_search", {"query": "during cooldown"}))
            assert r_cd["provider"] == "firecrawl"
            assert "cooldown" in r_cd["keenable_skip_reason"]
            assert notes_web.keenable_state.snapshot()["cooldown_skip_count"] == 1
            assert "credits_note" in notes_web.keenable_state.snapshot()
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
                        "usage": {"credits": 1, "credits_remaining": 88000},
                    }
                )
        return httpx.Response(200, json={"results": results})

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
            assert "credit_usage" not in r_web
            assert len(fc_calls) == 0

            r_kw = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://uni.example.edu/exchange", "find_keyword": "May 1"},
                )
            )
            assert r_kw["cached"] is True
            assert r_kw["provider"] == "cache"
            assert r_kw["upstream_provider"] == "keenable"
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
            assert "credit_usage" not in r_force

            # Anti-bot shell on Keenable escalates to Firecrawl; ledger tracks credits cleanly
            k_before = len(k_calls)
            r_esc = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://cloudflare-site.example.com/post"})
            )
            assert len(k_calls) == k_before + 1
            assert r_esc["provider"] == "firecrawl"
            assert r_esc["escalated_from"] == "keenable"
            assert "Firecrawl Rendered" in r_esc["markdown"]
            assert "credit_usage" not in r_esc
            assert notes_web._firecrawl_burst_ledger.get_today_credits() == 2

            # Follow-up read hits verified Firecrawl cache at 0 credits
            r_esc_cached = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://cloudflare-site.example.com/post"})
            )
            assert r_esc_cached["cached"] is True
            assert r_esc_cached["provider"] == "cache"
            assert r_esc_cached["upstream_provider"] == "firecrawl"

            # 4) .pdf URL routes directly to Firecrawl PDF parser without Keenable or probe
            k_before = len(k_calls)
            p_before = len(probe_calls)
            r_pdf = _parse_payload(await client.call_tool("web_scrape", {"url": "https://uni.example.edu/guide.pdf"}))
            assert len(k_calls) == k_before
            assert len(probe_calls) == p_before
            assert r_pdf["content_type"] == "pdf"
            assert r_pdf["provider"] == "firecrawl"
            assert "credit_usage" not in r_pdf
            assert notes_web._firecrawl_burst_ledger.get_today_credits() == 5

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
            assert "credit_usage" not in res
            assert res["provider"] == "mixed"
            assert notes_web._firecrawl_burst_ledger.get_today_credits() == 6  # 1 (blocked) + 5 (PDF)

            # Follow-up web_scrape on Keenable-warmed URL hits cache at 0 credits
            r_follow = _parse_payload(await client.call_tool("web_scrape", {"url": "https://example.com/normal1"}))
            assert r_follow["cached"] is True
            assert r_follow["provider"] == "cache"
            assert "credit_usage" not in r_follow

            # web_check_credit_usage includes Keenable snapshot and routing counts
            chk = _parse_payload(
                await client.call_tool("call_tool", {"name": "web_check_credit_usage", "arguments": {}})
            )
            assert chk["keenable"]["search_calls"] == 0
            assert chk["keenable"]["fetch_calls"] == 1
            assert "estimated_credits_saved_by_routing" not in chk["server_diagnostics"]
            assert chk["server_diagnostics"]["routing_stats"]["keenable_fetch_hits"] == 2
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


def _u(host: str, path: str = "") -> str:
    return "://".join(("https", f"{host}{path}"))


@pytest.mark.asyncio
async def test_keenable_fetch_schema_isolated_cooldown_reddit_and_error_traces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.setenv("KEENABLE_API_KEY", "keen_secret_key")
    monkeypatch.setenv("KEENABLE_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("KEENABLE_ERROR_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-router-test-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.delenv("FIRECRAWL_UNSUPPORTED_DOMAINS", raising=False)

    # 1) Direct keenable_fetch unit check: nested content.max_chars + chunk size 20 (keyed) vs 10 (keyless)
    direct_payloads: list[dict[str, Any]] = []

    def direct_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        direct_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": f"{u}/",
                        "title": "OK",
                        "content": f"Body for {u}",
                        "usage": {"credits": 1, "credits_remaining": 42000},
                    }
                    for u in body["urls"]
                ]
            },
        )

    notes_web.reset_firecrawl_key_pool()
    async with httpx.AsyncClient(
        base_url=_u("api.keenable.ai", "/v1"),
        transport=httpx.MockTransport(direct_handler),
    ) as direct_client:
        urls_21 = [_u("example.com", f"/p/{i}") for i in range(21)]
        res_keyed = await keenable_fetch(direct_client, urls=urls_21, max_chars=2500, api_key="keen_secret_key")
        assert res_keyed["ok"] is True
        assert [len(p["urls"]) for p in direct_payloads] == [20, 1]
        assert direct_payloads[0]["content"] == {"max_chars": 2500}
        assert "max_chars" not in direct_payloads[0]
        assert urls_21[0] in res_keyed["items"]
        assert res_keyed["items"][urls_21[0]]["final_url"] == f"{urls_21[0]}/"
        snap = notes_web.keenable_state.snapshot()
        assert snap["credits_remaining"] == 42000
        assert snap["credits_used_session"] == 21

        direct_payloads.clear()
        urls_11 = [_u("example.com", f"/k/{i}") for i in range(11)]
        res_keyless = await keenable_fetch(direct_client, urls=urls_11, api_key="")
        assert res_keyless["ok"] is True
        assert [len(p["urls"]) for p in direct_payloads] == [10, 1]

    # 2) Isolated cooldowns, last_error retention, Reddit rewrite, Firecrawl 403 negative cache, & exclude_tags
    k_fetch_calls: list[dict[str, Any]] = []
    k_search_calls: list[dict[str, Any]] = []
    fc_calls: list[tuple[str, dict[str, Any]]] = []
    batch_timeout_once = True

    def k_handler(request: httpx.Request) -> httpx.Response:
        nonlocal batch_timeout_once
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.url.path.endswith("/search"):
            k_search_calls.append(body)
            return httpx.Response(
                200,
                json={
                    "results": [{"title": "Search OK", "url": _u("example.com", "/s"), "snippet": "ok"}],
                    "usage": {"credits": 1, "credits_remaining": 41999},
                },
            )

        k_fetch_calls.append(body)
        urls = body.get("urls") or []
        if len(urls) == 2 and batch_timeout_once and any("timeout-batch" in u for u in urls):
            batch_timeout_once = False
            raise httpx.ReadTimeout("batch timed out", request=request)
        if any("always-timeout" in u for u in urls):
            raise httpx.ReadTimeout("slow origin", request=request)
        if any("bad-400" in u for u in urls):
            return httpx.Response(400, json={"error": "unknown_parameter"})

        results = []
        for u in urls:
            if "old.reddit.com" in u:
                results.append({"url": u, "error": {"code": "target_paywalled", "message": "HTTP 422 paywalled"}})
            elif "www.reddit.com/r/fail" in u:
                results.append({"url": u, "error": "target_blocked"})
            elif "www.reddit.com" in u:
                results.append(
                    {
                        "url": f"{u}/",
                        "title": "Reddit Thread",
                        "content": "# Thread Title\n" + ("Detailed reddit discussion body. " * 20),
                        "usage": {"credits": 1, "credits_remaining": 41990},
                    }
                )
            elif "escalate-and-fail" in u:
                results.append({"url": u, "error": "anti_bot_wall"})
            else:
                results.append(
                    {
                        "url": f"{u}/",
                        "title": "Clean Page",
                        "content": f"# Clean Body for {u}\n" + ("Article paragraph text. " * 15),
                        "usage": {"credits": 1, "credits_remaining": 41995},
                    }
                )
        return httpx.Response(200, json={"results": results})

    def fc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        fc_calls.append((request.url.path, body))
        url = str(body.get("url") or "")
        if "reddit.com" in url:
            return httpx.Response(403, json={"error": "We do not support this site."})
        if "escalate-and-fail" in url:
            return httpx.Response(500, json={"error": "upstream crash"})
        return httpx.Response(
            200,
            json={
                "success": True,
                "creditsUsed": 1,
                "data": {"markdown": f"# Firecrawl Body for {url}", "metadata": {"title": "FC"}},
            },
        )

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            # A) HTTP 400 on fetch must NOT trigger cooldown
            r_400 = _parse_payload(await client.call_tool("web_scrape", {"url": _u("example.com", "/bad-400")}))
            assert r_400["provider"] == "firecrawl"
            assert r_400["escalated_from"] == "keenable"
            assert "400" in r_400["escalation_reason"]
            assert notes_web.keenable_state.is_available("fetch") is True
            assert fc_calls[-1][1]["excludeTags"] == list(DEFAULT_FIRECRAWL_EXCLUDE_TAGS)

            # B) Custom exclude_tags / include_tags bypass Keenable and forward to Firecrawl
            k_before = len(k_fetch_calls)
            r_tags = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {
                        "url": _u("example.com", "/forum-post"),
                        "exclude_tags": [".sidebar", "nav"],
                        "include_tags": ["article"],
                    },
                )
            )
            assert len(k_fetch_calls) == k_before
            assert r_tags["provider"] == "firecrawl"
            assert fc_calls[-1][1]["excludeTags"] == [".sidebar", "nav"]
            assert fc_calls[-1][1]["includeTags"] == ["article"]

            # C) old.reddit.com automatically retries www.reddit.com on Keenable (0 Firecrawl credits)
            fc_before = len(fc_calls)
            old_reddit_url = _u("old.reddit.com", "/r/python/comments/abc/post")
            r_old = _parse_payload(await client.call_tool("web_scrape", {"url": old_reddit_url}))
            assert r_old["provider"] == "keenable"
            assert r_old["rewritten_url"] == _u("www.reddit.com", "/r/python/comments/abc/post")
            assert len(fc_calls) == fc_before

            # D) Batch scrape directly exposed, aligns canonicalized URLs, and retries per-URL on timeout
            fc_before = len(fc_calls)
            batch_urls = [_u("example.com", "/timeout-batch-1"), _u("example.com", "/timeout-batch-2")]
            r_batch = _parse_payload(await client.call_tool("web_batch_scrape", {"urls": batch_urls}))
            assert r_batch["provider_breakdown"] == {"cache": 0, "keenable": 2, "firecrawl": 0, "failed": 0}
            assert len(fc_calls) == fc_before

            # E) Firecrawl 403 unsupported site populates negative cache; next call short-circuits
            red_f1 = _u("www.reddit.com", "/r/fail/1")
            r_red1 = _parse_payload(await client.call_tool("web_scrape", {"url": red_f1}))
            assert r_red1["isError"] is True
            assert r_red1["escalated_from"] == "keenable"
            assert "target_blocked" in r_red1["escalation_reason"]

            fc_before = len(fc_calls)
            red_f2 = _u("www.reddit.com", "/r/fail/2")
            r_red2 = _parse_payload(await client.call_tool("web_scrape", {"url": red_f2}))
            assert r_red2["isError"] is True
            assert len(fc_calls) == fc_before
            assert "firecrawl_skipped_reason" in r_red2
            assert r_red2["escalated_from"] == "keenable"

            # force_firecrawl=True overrides negative cache
            red_f3 = _u("www.reddit.com", "/r/fail/3")
            r_red3 = _parse_payload(await client.call_tool("web_scrape", {"url": red_f3, "force_firecrawl": True}))
            assert r_red3["isError"] is True
            assert len(fc_calls) == fc_before + 1

            # F) Both Keenable & Firecrawl failing still preserves escalated_from / escalation_reason
            fail_url = _u("example.com", "/escalate-and-fail")
            r_both = _parse_payload(await client.call_tool("web_scrape", {"url": fail_url}))
            assert r_both["isError"] is True
            assert r_both["escalated_from"] == "keenable"
            assert "anti_bot_wall" in r_both["escalation_reason"]

            # G) 2 consecutive fetch timeouts trigger fetch cooldown ONLY; search stays ready & last_error persists
            await client.call_tool("web_scrape", {"url": _u("example.com", "/always-timeout-1")})
            assert notes_web.keenable_state.is_available("fetch") is True
            await client.call_tool("web_scrape", {"url": _u("example.com", "/always-timeout-2")})
            assert notes_web.keenable_state.is_available("fetch") is False
            assert notes_web.keenable_state.is_available("search") is True

            r_search = _parse_payload(await client.call_tool("web_search", {"query": "still works"}))
            assert r_search["provider"] == "keenable"
            assert len(k_search_calls) == 1

            r_skip = _parse_payload(await client.call_tool("web_scrape", {"url": _u("example.com", "/during-cd")}))
            assert r_skip["provider"] == "firecrawl"
            assert "fetch cooldown" in r_skip["keenable_skip_reason"]
            assert notes_web.keenable_state.snapshot()["cooldown_skip_count"] >= 1

            # After cooldown expires, status returns to ready while last_error & last_error_at remain traceable
            future_snap = notes_web.keenable_state.snapshot(now=notes_web.keenable_state.cooldown_until + 5.0)
            assert future_snap["status"] == "ready"
            assert future_snap["endpoints"]["fetch"]["status"] == "ready"
            assert "timed out" in future_snap["last_error"].lower()
            assert future_snap["last_error_at"] != ""
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_keenable_fetch_url_mapping_out_of_order_and_partial() -> None:
    url_a = _u("example.com", "/alpha")
    url_b = _u("example.com", "/beta")

    # 1) Out-of-order response binds each page to its exact URL (no cross-URL swap)
    def ooo_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": url_b, "title": "Beta", "content": "Beta body"},
                    {"url": url_a, "title": "Alpha", "content": "Alpha body"},
                ]
            },
        )

    async with httpx.AsyncClient(
        base_url=_u("api.keenable.ai", "/v1"),
        transport=httpx.MockTransport(ooo_handler),
    ) as client:
        res = await keenable_fetch(client, urls=[url_a, url_b], api_key="k")
        assert res["ok"] is True
        assert res["items"][url_a]["markdown"] == "Alpha body"
        assert res["items"][url_b]["markdown"] == "Beta body"

    # 2) Partial response (url_a omitted) must NOT bind url_b's content to url_a
    def partial_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": _u("cdn.example.org", "/final-beta"), "title": "Beta", "content": "Beta body"},
                ]
            },
        )

    async with httpx.AsyncClient(
        base_url=_u("api.keenable.ai", "/v1"),
        transport=httpx.MockTransport(partial_handler),
    ) as client:
        res_partial = await keenable_fetch(client, urls=[url_a, url_b], api_key="k")
        assert res_partial["ok"] is True
        assert url_a not in res_partial["items"]


@pytest.mark.asyncio
async def test_web_batch_scrape_budget_and_unsupported_cache_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "false")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-budget-test")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setattr(notes_web, "_BATCH_TOTAL_BUDGET_SECONDS", 0.25)
    notes_web.reset_firecrawl_key_pool()

    # Unsupported cache enforces LRU cap
    for idx in range(notes_web._FIRECRAWL_UNSUPPORTED_MAX_ENTRIES + 15):
        notes_web._remember_firecrawl_unsupported(_u(f"site-{idx}.example.org", "/p"), "403 unsupported")
    assert len(notes_web._firecrawl_unsupported_domains_cache) == notes_web._FIRECRAWL_UNSUPPORTED_MAX_ENTRIES
    notes_web._firecrawl_unsupported_domains_cache.clear()

    async def slow_fc_scrape(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], int | None]:
        await asyncio.sleep(5.0)
        return {"markdown": "too late"}, 0

    monkeypatch.setattr(notes_web, "_fetch_or_scrape_single", slow_fc_scrape)
    try:
        async with Client(notes_web.mcp) as client:
            res = _parse_payload(
                await client.call_tool(
                    "web_batch_scrape",
                    {"urls": [_u("slow.example.org", "/1")], "force_firecrawl": True},
                )
            )
            assert res["isError"] is True
            assert "time budget exceeded" in res["error"].lower()
    finally:
        notes_web.reset_firecrawl_key_pool()


@pytest.mark.asyncio
async def test_keenable_search_false_hit_detection_and_auto_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from common.web_router import inspect_keenable_search_results

    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.setenv("KEENABLE_API_KEY", "kn-false-hit-key")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-false-hit-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    notes_web.reset_firecrawl_key_pool()
    notes_web.keenable_state.reset()
    notes_web._web_cache.clear()

    # Pure helper checks
    reason_empty, warn_empty = inspect_keenable_search_results("plain query", [])
    assert reason_empty is not None and "0 results" in reason_empty
    assert warn_empty is None

    # Negated -site: and -"..." must NOT trigger false-hit fallback, AND subsequent positive quotes must still parse!
    from common.web_router import parse_search_query_constraints

    sites_mix, quotes_mix = parse_search_query_constraints(
        '(site:a.example.org OR site:b.example.org) -site:spam.example.org -"excluded phrase" "kept phrase"'
    )
    assert sites_mix == ["a.example.org", "b.example.org"]
    assert quotes_mix == ["kept phrase"]

    reason_neg, warn_neg = inspect_keenable_search_results(
        'notary -site:spam.example.org -"excluded phrase" "Notary Guide"',
        [{"title": "Notary Guide", "url": _u("gov.example.org", "/guide"), "snippet": "Official steps"}],
    )
    assert reason_neg is None and warn_neg is None

    # Long (>24 chars) missing quote with another matching quote produces warning only (no credit burn)
    long_phrase = "a very long quoted sentence that gets clipped from short snippets"
    reason_long, warn_long = inspect_keenable_search_results(
        f'"TargetOrg" "{long_phrase}"',
        [{"title": "TargetOrg official page", "url": _u("target.example.org", "/p"), "snippet": "Overview"}],
    )
    assert reason_long is None
    assert warn_long is not None and long_phrase in warn_long

    # Integration with web_search: Keenable returns irrelevant results for quoted / site: / empty queries
    fc_queries: list[str] = []

    def keenable_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        q = body["query"]
        if q == "zero results query":
            return httpx.Response(200, json={"results": [], "usage": {"credits": 1}})
        if q == "site:notary.example.org/guide fees":
            # Matches host but wrong path prefix (/guide-other should NOT match /guide)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Unrelated",
                            "url": _u("other.example.net", "/post"),
                            "snippet": "Random post",
                        },
                        {
                            "title": "Wrong path",
                            "url": _u("notary.example.org", "/guide-other/1"),
                            "snippet": "Different section",
                        },
                    ],
                    "usage": {"credits": 1},
                },
            )
        if '"EastNotary"' in q:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Dataset diff 2006",
                            "url": _u("random.example.net", "/diff"),
                            "snippet": "Completely unrelated decoration Q&A",
                        }
                    ],
                    "usage": {"credits": 1},
                },
            )
        if '"SuqianNotary"' in q:
            # Generic second quote matched, but entity quote missed -> must fallback
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "OtherCity OneStop Service",
                            "url": _u("othercity.example.gov", "/news"),
                            "snippet": "OneStop portal launch in another province",
                        }
                    ],
                    "usage": {"credits": 1},
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Valid Hit",
                        "url": _u("notary.example.org", "/guide/checklist"),
                        "snippet": "Valid checklist",
                    }
                ],
                "usage": {"credits": 1},
            },
        )

    def firecrawl_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        fc_queries.append(body["query"])
        return httpx.Response(
            200,
            json={
                "success": True,
                "creditsUsed": 2,
                "data": {
                    "web": [
                        {
                            "title": f"FC exact match for {body['query']}",
                            "url": _u("notary.example.org", "/guide/exact"),
                            "description": "Exact verified result",
                        }
                    ]
                },
            },
        )

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(keenable_handler),
        firecrawl=httpx.MockTransport(firecrawl_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            # 1) Quoted phrase totally ignored -> auto fallback to Firecrawl, Keenable stays healthy (no cooldown)
            r_quote = _parse_payload(
                await client.call_tool("web_search", {"query": '"EastNotary" "required documents"'})
            )
            assert r_quote["provider"] == "firecrawl"
            assert r_quote["fallback_from"] == "keenable"
            assert "ignored quoted phrase" in r_quote["fallback_reason"]
            assert notes_web.keenable_state.status == "ready"

            # 2) Multi-quote where entity quote missed -> auto fallback to Firecrawl
            r_entity = _parse_payload(await client.call_tool("web_search", {"query": '"SuqianNotary" "OneStop"'}))
            assert r_entity["provider"] == "firecrawl"
            assert r_entity["fallback_from"] == "keenable"
            assert "SuqianNotary" in r_entity["fallback_reason"]

            # 3) site: host/path ignored -> auto fallback to Firecrawl
            r_site = _parse_payload(
                await client.call_tool("web_search", {"query": "site:notary.example.org/guide fees"})
            )
            assert r_site["provider"] == "firecrawl"
            assert r_site["fallback_from"] == "keenable"
            assert "ignored site: constraint" in r_site["fallback_reason"]

            # 4) Empty Keenable results -> auto fallback to Firecrawl
            r_zero = _parse_payload(await client.call_tool("web_search", {"query": "zero results query"}))
            assert r_zero["provider"] == "firecrawl"
            assert r_zero["fallback_from"] == "keenable"
            assert "0 results" in r_zero["fallback_reason"]

            # 5) Explicit provider="keenable" does NOT escalate to Firecrawl, but surfaces constraint_warning
            fc_count_before = len(fc_queries)
            r_strict = _parse_payload(
                await client.call_tool(
                    "web_search",
                    {"query": '"EastNotary" "required documents"', "provider": "keenable"},
                )
            )
            assert r_strict["provider"] == "keenable"
            assert len(fc_queries) == fc_count_before
            assert "constraint_warning" in r_strict

            # 6) Valid Keenable site: hit stays on Keenable (0 Firecrawl credits)
            r_valid = _parse_payload(
                await client.call_tool("web_search", {"query": "site:notary.example.org/guide checklist"})
            )
            assert r_valid["provider"] == "keenable"
            assert "constraint_warning" not in r_valid
            assert len(fc_queries) == fc_count_before

            # 7) Graceful degrade: if Firecrawl is unavailable during false-hit fallback, return Keenable results + warning
            monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
            notes_web.reset_firecrawl_key_pool()
            r_degraded = _parse_payload(
                await client.call_tool("web_search", {"query": '"EastNotary" "no fc key"', "refresh": True})
            )
            assert "isError" not in r_degraded
            assert r_degraded["provider"] == "keenable"
            assert r_degraded["count"] == 1
            assert "constraint_warning" in r_degraded
            assert "fallback_error" in r_degraded
    finally:
        notes_web.set_test_transports()
        notes_web.reset_firecrawl_key_pool()
        notes_web.keenable_state.reset()
        notes_web._web_cache.clear()


@pytest.mark.asyncio
async def test_web_scrape_find_keyword_miss_occurrence_pdf_cleanup_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "false")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-kw-test")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    notes_web.reset_firecrawl_key_pool()
    notes_web._web_cache.clear()

    # 1) PDF placeholder cleaner preserves real Markdown images/links & tables while stripping [Image: ImageN]
    raw_pdf_md = (
        "Intro text.\n\n"
        "[Image: Image1]\n\n"
        "[Image: Image2]   [image: image3]\n\n\n"
        "![Real Fig](https://cdn.example.org/fig.png)\n"
        "![Image: Image4](https://cdn.example.org/keep.png)\n"
        "[Image: Image5](https://cdn.example.org/link)\n"
        "| Col A | Col B |\n"
        "| --- | --- |\n"
        "| [Image: Image6] | value |\n"
    )
    cleaned_pdf = notes_web._clean_firecrawl_pdf_markdown(raw_pdf_md)
    assert "[Image: Image1]" not in cleaned_pdf
    assert "[Image: Image2]" not in cleaned_pdf
    assert "[image: image3]" not in cleaned_pdf
    assert "[Image: Image6]" not in cleaned_pdf
    assert "![Real Fig](https://cdn.example.org/fig.png)" in cleaned_pdf
    assert "![Image: Image4](https://cdn.example.org/keep.png)" in cleaned_pdf
    assert "[Image: Image5](https://cdn.example.org/link)" in cleaned_pdf
    assert "|  | value |" in cleaned_pdf
    assert "\n\n\n" not in cleaned_pdf
    assert notes_web._clean_firecrawl_pdf_markdown("[Image: Image1]\n\n[Image: Image2]") == ""

    # 2) find_keyword miss returns empty markdown (no metadata/discovered_pdf_links dump) + occurrence jumps
    doc_md = (
        "Intro [Guide PDF](https://docs.example.org/guide.pdf). "
        + ("Filler text. " * 200)
        + "First TARGET_TOKEN section alpha. "
        + ("Middle text. " * 200)
        + "Second TARGET_TOKEN section beta."
    )

    def fc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["url"].endswith(".pdf"):
            return httpx.Response(
                200,
                json={"success": True, "data": {"markdown": "[Image: Image1]\n\n[Image: Image2]", "metadata": {}}},
            )
        return httpx.Response(
            200,
            json={"success": True, "data": {"markdown": doc_md, "metadata": {"title": "Doc"}}},
        )

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(fc_handler))
    try:
        async with Client(notes_web.mcp) as client:
            # Invalid occurrence < 1 rejected before HTTP
            r_bad_occ = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": _u("docs.example.org", "/page"), "find_keyword": "TARGET_TOKEN", "occurrence": 0},
                )
            )
            assert r_bad_occ["isError"] is True

            # Miss at offset=0: warms cache, returns empty markdown and no metadata/discovered_pdf_links
            r_miss = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": _u("docs.example.org", "/page"), "find_keyword": "ABSENT_TERM"},
                )
            )
            assert r_miss["markdown"] == ""
            assert r_miss["returned_chars"] == 0
            assert r_miss["truncated"] is False
            assert r_miss["next_offset"] is None
            assert r_miss["keyword_search"]["matched"] is False
            assert r_miss["keyword_search"]["total_matches"] == 0
            assert "metadata" not in r_miss
            assert "discovered_pdf_links" not in r_miss

            # occurrence=2 jumps to second match and includes match_offsets + match_previews
            r_occ2 = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": _u("docs.example.org", "/page"), "find_keyword": "TARGET_TOKEN", "occurrence": 2},
                )
            )
            assert r_occ2["cached"] is True
            assert r_occ2["keyword_search"]["matched"] is True
            assert r_occ2["keyword_search"]["matched_occurrence"] == 2
            assert r_occ2["keyword_search"]["total_matches"] == 2
            assert len(r_occ2["keyword_search"]["match_offsets"]) == 2
            assert len(r_occ2["keyword_search"]["match_previews"]) == 2
            assert "Second TARGET_TOKEN section beta" in r_occ2["markdown"]

            # occurrence > total_matches clamps to last match with note
            r_occ9 = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": _u("docs.example.org", "/page"), "find_keyword": "TARGET_TOKEN", "occurrence": 9},
                )
            )
            assert r_occ9["keyword_search"]["matched"] is True
            assert r_occ9["keyword_search"]["matched_occurrence"] == 2
            assert "exceeds" in r_occ9["keyword_search"]["note"]

            # Placeholder-only PDF triggers empty PDF quality_warning after stripping
            r_pdf = _parse_payload(await client.call_tool("web_scrape", {"url": _u("docs.example.org", "/empty.pdf")}))
            assert r_pdf["markdown"] == ""
            assert r_pdf.get("quality_warning") and "pdf_mode='ocr'" in r_pdf["quality_warning"]

        # 3) Single web_scrape soft timeout guard
        monkeypatch.setattr(notes_web, "_SCRAPE_SINGLE_BUDGET_SECONDS", 0.12)

        async def slow_single(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], int | None]:
            await asyncio.sleep(1.5)
            return {"markdown": "too late"}, 0

        monkeypatch.setattr(notes_web, "_fetch_or_scrape_single", slow_single)
        async with Client(notes_web.mcp) as client:
            r_timeout = _parse_payload(
                await client.call_tool("web_scrape", {"url": _u("slow.example.org", "/big.pdf")})
            )
            assert r_timeout["isError"] is True
            assert "soft time budget" in r_timeout["error"]
            assert "pdf_mode='fast'" in r_timeout["error"]
    finally:
        notes_web.set_test_transports()
        notes_web.reset_firecrawl_key_pool()
        notes_web._web_cache.clear()


def test_parse_and_inspect_quoted_phrase_or_groups() -> None:
    from common.web_router import (
        inspect_keenable_search_results,
        parse_search_query_constraints,
        parse_search_query_phrase_groups,
    )

    # 1) Pure OR group: >=1 match passes without Firecrawl fallback; 0 matches falls back
    q_or = '"not working" OR "blank" OR "white screen"'
    assert parse_search_query_phrase_groups(q_or) == ([], [["not working", "blank", "white screen"]])
    assert parse_search_query_constraints(q_or) == ([], ["not working", "blank", "white screen"])
    assert inspect_keenable_search_results(
        q_or,
        [{"title": "Fix white screen bug", "url": _u("forum.example.org", "/1"), "snippet": "Steps"}],
    ) == (None, None)
    reason_none, warn_none = inspect_keenable_search_results(
        q_or,
        [{"title": "Unrelated topic", "url": _u("forum.example.org", "/2"), "snippet": "Nothing here"}],
    )
    assert reason_none is not None and "ignored quoted phrase" in reason_none
    assert warn_none is None

    # 2) Mixed AND + OR groups (both orderings) + nested OR after '('
    for q_mix in ('("foo" OR "bar") "required"', '"required" ("foo" OR "bar")'):
        assert inspect_keenable_search_results(
            q_mix,
            [{"title": "bar and required", "url": _u("docs.example.org", "/1"), "snippet": ""}],
        ) == (None, None)
        reason_missing_or, _ = inspect_keenable_search_results(
            q_mix,
            [{"title": "required only", "url": _u("docs.example.org", "/1"), "snippet": ""}],
        )
        assert reason_missing_or is not None and '("foo" OR "bar")' in reason_missing_or
        reason_missing_and, _ = inspect_keenable_search_results(
            q_mix,
            [{"title": "foo only", "url": _u("docs.example.org", "/1"), "snippet": ""}],
        )
        assert reason_missing_and is not None and '"required"' in reason_missing_and

    assert parse_search_query_phrase_groups('"a" OR ("b" OR "c")') == ([], [["a", "b", "c"]])

    # 3) Negated quotes next to OR queries do not fuse groups
    assert parse_search_query_phrase_groups('"required" -"excluded" OR "alt"') == ([], [["required"], ["alt"]])

    # 4) Smart quotes and pipe operator
    q_smart = "“alpha” | “beta” “gamma”"
    assert parse_search_query_phrase_groups(q_smart) == ([], [["alpha", "beta"], ["gamma"]])
    assert inspect_keenable_search_results(
        q_smart,
        [{"title": "alpha gamma", "url": _u("docs.example.org", "/1"), "snippet": ""}],
    ) == (None, None)

    # 5) Long-only OR group warns only (no fallback) when another group matched
    long_a = "first very long quoted sentence clipped in snippets"
    long_b = "second very long quoted sentence clipped in snippets"
    reason_long_or, warn_long_or = inspect_keenable_search_results(
        f'"TargetOrg" ("{long_a}" OR "{long_b}")',
        [{"title": "TargetOrg page", "url": _u("target.example.org", "/1"), "snippet": "Overview"}],
    )
    assert reason_long_or is None
    assert warn_long_or is not None and long_a in warn_long_or and long_b in warn_long_or

    # 6) Mixed short+long OR group triggers fallback when none match
    reason_mixed_or, warn_mixed_or = inspect_keenable_search_results(
        f'"TargetOrg" ("blank" OR "{long_a}")',
        [{"title": "TargetOrg page", "url": _u("target.example.org", "/1"), "snippet": "Overview"}],
    )
    assert reason_mixed_or is not None and '"blank"' in reason_mixed_or
    assert warn_mixed_or is None

    # 7) Empty quotes do not desync pairing, and negated parenthesized groups are ignored
    assert parse_search_query_phrase_groups('"a" OR "" OR "b"') == ([], [["a"], ["b"]])
    assert parse_search_query_phrase_groups('"alpha" -("beta" OR "gamma")') == ([], [["alpha"]])
    assert inspect_keenable_search_results(
        '"alpha" -("beta" OR "gamma")',
        [{"title": "only alpha", "url": _u("docs.example.org", "/1"), "snippet": ""}],
    ) == (None, None)
