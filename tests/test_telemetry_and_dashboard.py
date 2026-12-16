from __future__ import annotations

import json
import struct
import time
from pathlib import Path

import httpx
import pytest

from common.telemetry import (
    TelemetryStore,
    classify_domain,
    estimate_tokens,
    get_telemetry_store,
    reset_telemetry_stores,
    sanitize_args_preview,
)
from servers import dashboard, github_personal, notes_web


@pytest.fixture(autouse=True)
def isolated_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "telemetry.db"
    monkeypatch.setenv("TELEMETRY_DB_PATH", str(db_file))
    reset_telemetry_stores()
    dashboard.set_test_probe_transports()
    notes_web.set_test_transports()
    github_personal.set_test_transport(None)
    yield db_file
    reset_telemetry_stores()
    dashboard.set_test_probe_transports()


def test_token_estimation_domain_and_redaction() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("hello world") >= 1
    assert estimate_tokens("中文笔记内容测试") > estimate_tokens("abc")

    assert classify_domain("github", "gh_list_repos") == "github"
    assert classify_domain("notes_web", "notes_read_document") == "notes"
    assert classify_domain("notes_web", "web_scrape") == "firecrawl"
    assert classify_domain("travel", "flights_search") == "travel"
    assert classify_domain("any", "hotels_price_calendar") == "travel"
    assert classify_domain("any", "serpapi_raw_search") == "travel"
    assert classify_domain("dashboard", "other") == "system"

    preview = sanitize_args_preview({"api_key": "secret123", "token": "abc", "url": "https://example.com"})
    assert "secret123" not in preview
    assert '"api_key":"***"' in preview
    assert '"token":"***"' in preview
    assert "https://example.com" in preview


def test_telemetry_store_overview_logs_and_pruning(isolated_telemetry: Path) -> None:
    store = TelemetryStore(isolated_telemetry)
    now = time.time()

    e1 = store.record_event(
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_scrape",
        status="ok",
        latency_ms=250.0,
        est_input_tokens=40,
        est_output_tokens=1200,
        firecrawl_credits=1.0,
        client_ip="34.117.1.1",
        args_preview='{"url":"https://example.com"}',
        ts=now - 120,
    )
    e2 = store.record_event(
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_scrape_pdf",
        is_bm25=True,
        status="ok",
        latency_ms=10.0,
        est_input_tokens=20,
        est_output_tokens=800,
        firecrawl_credits=0.0,
        cache_hit=True,
        client_ip="34.117.1.1",
        ts=now - 60,
    )
    e3 = store.record_event(
        service="github",
        rpc_method="tools/call",
        tool_name="gh_patch_files",
        status="ok",
        latency_ms=420.0,
        est_input_tokens=100,
        est_output_tokens=300,
        client_ip="34.117.1.2",
        ts=now - 30,
    )
    e4 = store.record_event(
        service="github",
        rpc_method="tools/call",
        tool_name="gh_get_file_contents",
        status="error",
        http_status=404,
        latency_ms=80.0,
        error_summary="Not Found",
        client_ip="34.117.1.2",
        ts=now - 10,
    )

    ov = store.get_overview(range_key="1h", service="all", now=now)
    assert ov["kpis"]["calls"] == 4
    assert ov["kpis"]["credits_used"] == 1
    assert ov["kpis"]["cache_hits"] == 1
    assert ov["kpis"]["cache_rate"] == 25.0
    assert ov["kpis"]["est_credits_saved"] == 1
    assert ov["kpis"]["est_total_tokens"] == 40 + 1200 + 20 + 800 + 100 + 300 + 80 * 0
    assert ov["kpis"]["bm25_share"] == 25.0
    assert ov["series"]["bucket_seconds"] == 60
    assert len(ov["series"]["labels"]) == 60
    assert len(ov["series"]["timestamps"]) == 60
    assert all(ts % 60 == 0 for ts in ov["series"]["timestamps"])
    assert len(ov["top_tools"]) == 4

    # Higher-resolution clock-aligned buckets across all 4 ranges & stable grid within same bucket
    base_ts = 1765545005.0
    ov_24a = store.get_overview(range_key="24h", service="all", now=base_ts)
    ov_24b = store.get_overview(range_key="24h", service="all", now=base_ts + 20.0)
    assert ov_24a["series"]["bucket_seconds"] == 900
    assert len(ov_24a["series"]["timestamps"]) == 96
    assert ov_24a["series"]["timestamps"] == ov_24b["series"]["timestamps"]
    assert all(ts % 900 == 0 for ts in ov_24a["series"]["timestamps"])

    ov_7d = store.get_overview(range_key="7d", service="all", now=base_ts)
    assert ov_7d["series"]["bucket_seconds"] == 7200
    assert len(ov_7d["series"]["timestamps"]) == 84

    ov_30d = store.get_overview(range_key="30d", service="all", now=base_ts)
    assert ov_30d["series"]["bucket_seconds"] == 43200
    assert len(ov_30d["series"]["timestamps"]) == 60

    # Pagination: before_id and after_id
    page1 = store.get_logs(limit=2)
    assert [item["id"] for item in page1["items"]] == [e4, e3]
    assert page1["has_more"] is True
    assert page1["next_before_id"] == e3

    page2 = store.get_logs(limit=2, before_id=page1["next_before_id"])
    assert [item["id"] for item in page2["items"]] == [e2, e1]
    assert page2["has_more"] is False

    inc = store.get_logs(limit=10, after_id=e2)
    assert [item["id"] for item in inc["items"]] == [e4, e3]

    # Search & error filter
    errors_only = store.get_logs(limit=10, filter_kind="error")
    assert [item["id"] for item in errors_only["items"]] == [e4]
    searched = store.get_logs(limit=10, query="gh_patch_files")
    assert [item["id"] for item in searched["items"]] == [e3]

    # Pruning by max_events
    store.prune(retention_days=90, max_events=2)
    remaining = store.get_logs(limit=10)
    assert [item["id"] for item in remaining["items"]] == [e4, e3]
    store.close()


@pytest.mark.asyncio
async def test_mcp_middleware_records_bm25_and_skips_internal_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "ghp_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "octocat")
    monkeypatch.setenv("INTERNAL_PROBE_TOKEN", "probe-secret")

    class _MockGHTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/user/repos":
                return httpx.Response(
                    200,
                    json=[{"name": "demo", "full_name": "octocat/demo", "private": False, "default_branch": "main"}],
                    headers={
                        "X-RateLimit-Remaining": "4999",
                        "X-RateLimit-Limit": "5000",
                        "X-RateLimit-Resource": "core",
                    },
                )
            if request.url.path == "/rate_limit":
                return httpx.Response(
                    200,
                    json={
                        "resources": {
                            "core": {"remaining": 4999, "limit": 5000},
                            "search": {"remaining": 30, "limit": 30},
                        }
                    },
                )
            return httpx.Response(404, json={"message": "not found"})

    github_personal.set_test_transport(_MockGHTransport())
    app = github_personal.create_http_app()

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8102",
        ) as client:
            headers = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "User-Agent": "Google",
            }
            r_call = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "call_tool",
                        "arguments": {"name": "gh_list_repos", "arguments": {"limit": 1}},
                    },
                },
            )
            assert r_call.status_code == 200

            # Internal probe with X-MCP-Probe-Token should bypass telemetry logging
            r_probe = await client.post(
                "/mcp",
                headers={**headers, "X-MCP-Probe-Token": "probe-secret"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert r_probe.status_code == 200

            r_status = await client.get("/internal/status")
            assert r_status.status_code == 200
            assert r_status.json()["service"] == "github"

    store = get_telemetry_store()
    logs = store.get_logs(limit=20)["items"]
    assert len(logs) == 1
    assert logs[0]["tool_name"] == "gh_list_repos"
    assert logs[0]["is_bm25"] is True


@pytest.mark.asyncio
async def test_notes_web_internal_status_probes_siyuan_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTES_INTERNAL_TOKEN", "tok-notes")
    calls = 0

    class _MockNotesTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": "1",
                    "result": {
                        "structuredContent": {
                            "shares": [{"slug": "nb1"}, {"slug": "nb2"}],
                            "total_returned": 2,
                        },
                        "isError": False,
                    },
                },
            )

    notes_web.set_test_transports(notes=_MockNotesTransport())
    app = notes_web.create_http_app()

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8101",
        ) as client:
            r1 = await client.get("/internal/status")
            assert r1.status_code == 200
            assert r1.json()["siyuan"]["ok"] is True
            assert r1.json()["siyuan"]["share_count"] == 2

            r2 = await client.get("/internal/status")
            assert r2.status_code == 200
            assert calls == 2


@pytest.mark.asyncio
async def test_dashboard_http_endpoints_pure_probe_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from common.guard import _is_internal_probe, get_dashboard_probe_token

    monkeypatch.setenv("SECRET_PATH_DASHBOARD", "dash_secret_xyz")
    monkeypatch.setenv("SECRET_PATH_NOTES", "notes_secret_123")
    monkeypatch.setenv("SECRET_PATH_GITHUB", "gh_secret_456")
    monkeypatch.setenv("SECRET_PATH_TRAVEL", "travel_secret_789")
    monkeypatch.delenv("INTERNAL_PROBE_TOKEN", raising=False)
    monkeypatch.setenv("NOTES_INTERNAL_TOKEN", "super-secret-notes-tok")

    derived_tok = get_dashboard_probe_token()
    assert derived_tok and derived_tok != "super-secret-notes-tok"
    assert _is_internal_probe({"x-mcp-probe-token": derived_tok}) is True

    class _MockProbe(httpx.AsyncBaseTransport):
        def __init__(self, payload: dict) -> None:
            self.payload = payload

        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=self.payload)

    seen_mcp_urls: list[tuple[str, str]] = []

    class _MockMCPHandshake(httpx.AsyncBaseTransport):
        def __init__(self, tools_count: int, *, sse: bool = False, fail: bool = False) -> None:
            self.tools_count = tools_count
            self.sse = sse
            self.fail = fail

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen_mcp_urls.append((str(request.url), request.headers.get("X-MCP-Probe-Token", "")))
            if self.fail:
                return httpx.Response(502, text="Bad Gateway")
            tools = [{"name": f"tool_{i}"} for i in range(self.tools_count)]
            payload = {"jsonrpc": "2.0", "id": "probe", "result": {"tools": tools}}
            if self.sse:
                sse_body = f"event: message\ndata: {json.dumps(payload)}\n\n"
                return httpx.Response(
                    200, content=sse_body.encode("utf-8"), headers={"Content-Type": "text/event-stream"}
                )
            return httpx.Response(200, json=payload)

    dashboard.set_test_probe_transports(
        notes_web=_MockProbe(
            {
                "ok": True,
                "service": "notes_web",
                "diagnostics": {
                    "uptime_seconds": 120,
                    "git_commit": "abc1234",
                    "cache_hit_rate": 0.5,
                    "cache_entries": 4,
                    "estimated_credits_saved": 8,
                    "estimated_credits_saved_by_cache": 5,
                    "estimated_credits_saved_by_routing": 3,
                    "today_credits_used": 12,
                },
                "keenable": {
                    "enabled": True,
                    "auth_mode": "keyless",
                    "status": "ready",
                },
                "firecrawl_pool": {
                    "configured": True,
                    "total_accounts": 1,
                    "total_remaining_credits": 400,
                    "accounts": [],
                },
                "siyuan": {"configured": True, "ok": True, "share_count": 3, "latency_ms": 2.1},
            }
        ),
        github=_MockProbe(
            {
                "ok": True,
                "service": "github",
                "uptime_seconds": 120,
                "git_commit": "abc1234",
                "rate_limits": {
                    "core": {"remaining": 4900, "limit": 5000, "reset": 1765545000},
                    "search": {"remaining": 30, "limit": 30, "reset": 1765541500},
                },
            }
        ),
        travel=_MockProbe(
            {
                "ok": True,
                "service": "travel",
                "uptime_seconds": 120,
                "git_commit": "abc1234",
                "cache": {"entries": 3, "hits": 2, "misses": 3, "hit_rate": 0.4},
                "serpapi_account": {
                    "configured": True,
                    "ok": True,
                    "plan_name": "Free Plan",
                    "plan_renewal_date": "2027-01-12",
                    "reset_source": "api",
                    "searches_per_month": 250,
                    "this_month_usage": 10,
                    "total_searches_left": 240,
                    "account_rate_limit_per_hour": 50,
                },
            }
        ),
        notes_web_mcp=_MockMCPHandshake(9, sse=True),
        github_mcp=_MockMCPHandshake(13, sse=False),
        travel_mcp=_MockMCPHandshake(7, sse=False),
    )

    dash_app = dashboard.create_http_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dash_app),
        base_url="http://127.0.0.1:8103",
    ) as client:
        r_home = await client.get("/")
        assert r_home.status_code == 200
        assert "Personal MCP" in r_home.text
        assert "padding-left: 24px; padding-right: 24px;" in r_home.text
        assert ".container { padding: 0 " not in r_home.text
        assert "main.container {" in r_home.text
        assert "padding-top: 24px;" in r_home.text
        assert "padding-bottom: calc(48px + env(safe-area-inset-bottom, 0px));" in r_home.text
        assert "padding-top: 12px;" in r_home.text
        assert "viewport-fit=cover" in r_home.text
        assert '<meta name="color-scheme" content="light dark"' in r_home.text
        assert "prefers-color-scheme: dark" in r_home.text
        assert "matchMedia('(prefers-color-scheme: dark)')" in r_home.text
        assert 'id="themeBtn"' not in r_home.text
        assert 'id="manualRefreshBtn"' in r_home.text
        assert 'data-val="travel"' in r_home.text
        assert 'id="probeTravelBadge"' in r_home.text
        assert 'id="serpQuotaBar"' in r_home.text
        assert 'id="serpQuotaMeta"' in r_home.text
        assert 'id="kpiFcRemaining"' in r_home.text
        assert 'id="kpiSerpRemaining"' in r_home.text
        assert 'id="keenableStatusWrap"' in r_home.text
        assert "search ${kbSearchHits} · scrape ${kbFetchHits}" in r_home.text
        assert "路由省" not in r_home.text
        assert 'id="fcSlotsWrap"' in r_home.text
        assert "Firecrawl 配额" in r_home.text
        assert "fc-slot-list" in r_home.text
        assert 'id="fcPoolSummary"' not in r_home.text
        assert 'id="cacheEntries"' not in r_home.text
        assert 'id="cacheSavedTotal"' not in r_home.text
        assert 'id="todayCreditsUsed"' not in r_home.text
        assert "cache-summary-grid" not in r_home.text
        assert "API 配额与重置" in r_home.text
        assert "firecrawl账号剩余" not in r_home.text
        assert 'id="ghCoreBar"' not in r_home.text
        assert 'id="ghSearchBar"' not in r_home.text
        assert 'id="ghCoreReset"' not in r_home.text
        assert 'id="ghSearchReset"' not in r_home.text
        assert 'id="refreshQuotaBtn2"' not in r_home.text
        assert "fmtResetHint" in r_home.text
        assert "fmtLocalBucketRange" in r_home.text
        assert "billing_period_end" in r_home.text
        assert "plan_renewal_date" in r_home.text
        assert 'id="barTravel"' in r_home.text
        assert "API Credits" in r_home.text
        assert "Firecrawl Credits" not in r_home.text
        assert "All Systems Operational" not in r_home.text
        assert "含 BM25 展开" not in r_home.text
        assert "BM25 隐藏工具触发占比" not in r_home.text
        assert "Token & 调用归属分布" not in r_home.text
        assert "5 分钟缓存探测" not in r_home.text
        assert "API 速率剩余与本地缓存零额度节省情况" not in r_home.text
        assert "首屏展示最新 20 条" not in r_home.text
        assert "probeNotesUp" not in r_home.text
        assert "backdrop-filter: blur(18px)" not in r_home.text.split(".toast-pill")[0]
        assert "AbortController" in r_home.text
        assert "listEl.getBoundingClientRect().top" in r_home.text
        assert "listTop < -120" in r_home.text
        assert "tool-row-btn" in r_home.text
        assert "@media (max-width: 639px)" in r_home.text
        assert "@media (hover: hover)" in r_home.text
        assert "touch-action: pan-y" in r_home.text
        assert "touchstart" in r_home.text
        assert "safe-area-inset-bottom" in r_home.text
        assert "ResizeObserver" in r_home.text
        assert "prefers-reduced-motion" in r_home.text
        assert ":focus-visible" in r_home.text
        assert 'role="tablist"' in r_home.text
        assert 'aria-live="polite"' in r_home.text
        assert "紧急熔断" not in r_home.text
        assert "发送测试邮件" not in r_home.text
        assert r_home.headers.get("Referrer-Policy") == "no-referrer"
        assert "noindex" in (r_home.headers.get("X-Robots-Tag") or "")
        assert r_home.headers.get("X-Frame-Options") == "DENY"
        assert "frame-ancestors 'none'" in (r_home.headers.get("Content-Security-Policy") or "")

        r_hz = await client.get("/healthz")
        assert r_hz.status_code == 200
        assert r_hz.json()["ok"] is True

        r_ov = await client.get("/api/overview?range=24h&service=all", headers={"Host": "mcp.example.com"})
        assert r_ov.status_code == 200
        ov_data = r_ov.json()
        assert "kill_switch" not in ov_data
        assert "mailer" not in ov_data
        assert ov_data["probed_at"] > 0
        assert ov_data["probes"]["notes_web"]["online"] is True
        assert ov_data["probes"]["notes_web"]["probe_mode"] == "public"
        assert ov_data["probes"]["notes_web"]["tools_count"] == 9
        assert ov_data["probes"]["github"]["online"] is True
        assert ov_data["probes"]["github"]["probe_mode"] == "public"
        assert ov_data["probes"]["github"]["tools_count"] == 13
        assert ov_data["probes"]["travel"]["online"] is True
        assert ov_data["probes"]["travel"]["probe_mode"] == "public"
        assert ov_data["probes"]["travel"]["tools_count"] == 7
        assert ov_data["probes"]["travel"]["serpapi_account"]["total_searches_left"] == 240
        assert ov_data["probes"]["travel"]["serpapi_account"]["plan_renewal_date"] == "2027-01-12"
        assert ov_data["probes"]["siyuan"]["share_count"] == 3

        assert ("https://mcp.example.com/notes_secret_123/mcp", derived_tok) in seen_mcp_urls
        assert ("https://mcp.example.com/gh_secret_456/mcp", derived_tok) in seen_mcp_urls
        assert ("https://mcp.example.com/travel_secret_789/mcp", derived_tok) in seen_mcp_urls

        # If MCP handshake fails even when internal status is up, node must report offline
        dashboard.set_test_probe_transports(
            notes_web=_MockProbe({"ok": True, "diagnostics": {}}),
            github=_MockProbe({"ok": True, "rate_limits": {}}),
            travel=_MockProbe({"ok": True, "serpapi_account": {"configured": False, "ok": False}}),
            notes_web_mcp=_MockMCPHandshake(9, fail=True),
            github_mcp=_MockMCPHandshake(13),
            travel_mcp=_MockMCPHandshake(7),
        )
        r_fail = await client.get("/api/overview?range=24h&service=all", headers={"Host": "mcp.example.com"})
        assert r_fail.status_code == 200
        assert r_fail.json()["probes"]["notes_web"]["online"] is False
        assert "502" in r_fail.json()["probes"]["notes_web"]["error"]

        r_logs = await client.get("/api/logs?limit=10")
        assert r_logs.status_code == 200

        assert (await client.post("/api/control/kill-switch", json={"active": True})).status_code == 404
        assert (await client.post("/api/alerts/test")).status_code == 404

        # Decoupled /api/probes and fast /api/overview?include_probes=0
        dashboard.set_test_probe_transports(
            notes_web=_MockProbe({"ok": True, "diagnostics": {}}),
            github=_MockProbe({"ok": True, "rate_limits": {}}),
            travel=_MockProbe({"ok": True, "serpapi_account": {"configured": False, "ok": False}}),
            notes_web_mcp=_MockMCPHandshake(9, sse=True),
            github_mcp=_MockMCPHandshake(13),
            travel_mcp=_MockMCPHandshake(7),
        )
        r_probes = await client.get("/api/probes", headers={"Host": "mcp.example.com"})
        assert r_probes.status_code == 200
        assert r_probes.json()["probes"]["notes_web"]["online"] is True
        assert "keenable" in r_probes.json()

        r_fast = await client.get("/api/overview?include_probes=0&range=24h", headers={"Host": "mcp.example.com"})
        assert r_fast.status_code == 200
        assert "probes" not in r_fast.json()
        assert "overview" in r_fast.json()
        kpis = r_fast.json()["overview"]["kpis"]
        assert "est_credits_saved_by_cache" in kpis
        assert "est_credits_saved_by_routing" in kpis
        assert "zero_credit_web_rate" in kpis

        # Untrusted Host header must NOT leak secret paths or probe token externally
        seen_mcp_urls.clear()
        r_ssrf = await client.get("/api/probes", headers={"Host": "evil.attacker.com"})
        assert r_ssrf.status_code == 200
        assert r_ssrf.json()["probes"]["notes_web"]["probe_mode"] == "local"
        assert all("evil.attacker.com" not in u for u, _ in seen_mcp_urls)


@pytest.mark.asyncio
async def test_audit_telemetry_accuracy_probe_scope_and_persistent_job_dedup(
    isolated_telemetry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from common.guard import _extract_client_ip, _is_internal_probe

    # 1) Protocol calls (tools/list) do not skew P50/P95 or avg_tokens_per_call
    store = TelemetryStore(isolated_telemetry)
    now = time.time()
    store.record_event(
        service="notes_web",
        rpc_method="tools/list",
        status="ok",
        latency_ms=2.0,
        est_input_tokens=50,
        est_output_tokens=2000,
        ts=now - 20,
    )
    store.record_event(
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_scrape",
        status="ok",
        latency_ms=200.0,
        est_input_tokens=30,
        est_output_tokens=170,
        cache_hit=True,
        ts=now - 10,
    )
    ov = store.get_overview(range_key="1h", service="all", now=now)
    assert ov["kpis"]["calls"] == 1
    assert ov["kpis"]["p50_ms"] == 200.0
    assert ov["kpis"]["est_total_tokens"] == 200
    assert ov["kpis"]["avg_tokens_per_call"] == 200
    assert ov["kpis"]["web_cache_rate"] == 100.0

    # after_id polling skips COUNT(*)
    poll_res = store.get_logs(limit=10, after_id=0, include_total=False)
    assert poll_res["total_matching"] is None

    # 2) Persistent job_total credit dedup across middleware instances (simulating restart)
    assert store.record_job_credit_delta("crawl_sql_1", 5.0) == 5.0
    assert store.record_job_credit_delta("crawl_sql_1", 5.0) == 0.0
    assert store.record_job_credit_delta("crawl_sql_1", 7.0) == 2.0
    store.close()

    # 3) _extract_client_ip only trusts forwarding headers from trusted proxy peers
    assert _extract_client_ip({"client": ("127.0.0.1", 1234)}, {"cf-connecting-ip": "1.2.3.4"}) == "1.2.3.4"
    assert _extract_client_ip({"client": ("8.8.8.8", 1234)}, {"cf-connecting-ip": "1.2.3.4"}) == "8.8.8.8"

    # 4) X-MCP-Probe-Token no longer accepts NOTES_INTERNAL_TOKEN when SECRET_PATH_DASHBOARD is configured,
    #    and only bypasses telemetry for tools/list (never tools/call)
    monkeypatch.setenv("SECRET_PATH_DASHBOARD", "dash_secret_only")
    monkeypatch.delenv("INTERNAL_PROBE_TOKEN", raising=False)
    monkeypatch.setenv("NOTES_INTERNAL_TOKEN", "notes-only-token")
    assert _is_internal_probe({"x-mcp-probe-token": "notes-only-token"}) is False

    monkeypatch.setenv("GITHUB_PAT", "ghp_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "octocat")
    monkeypatch.setenv("INTERNAL_PROBE_TOKEN", "probe-secret")

    class _MockGHTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/user/repos":
                return httpx.Response(200, json=[])
            return httpx.Response(404, json={"message": "not found"})

    github_personal.set_test_transport(_MockGHTransport())
    app = github_personal.create_http_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8102"
        ) as client:
            headers = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "X-MCP-Probe-Token": "probe-secret",
            }
            await client.post(
                "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            )
            await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "gh_list_repos", "arguments": {}},
                },
            )

    logged = get_telemetry_store().get_logs(limit=10, service="github")["items"]
    assert len(logged) == 1
    assert logged[0]["rpc_method"] == "tools/call"
    assert logged[0]["tool_name"] == "gh_list_repos"


@pytest.mark.asyncio
async def test_notes_web_middleware_credits_no_double_count_and_job_total_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from common.guard import _inspect_jsonrpc_response

    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test-middleware")
    monkeypatch.setenv("FIRECRAWL_API_BASE_URL", "https://api.firecrawl.dev/v2")

    class _MockFirecrawlTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v2/search":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": [{"title": "Alpha", "url": "https://example.com/p1", "description": "Snippet"}],
                        "creditsUsed": 2,
                    },
                )
            if path == "/v2/scrape":
                payload = json.loads(request.content.decode("utf-8"))
                if payload.get("url", "").endswith(".pdf"):
                    return httpx.Response(
                        200,
                        json={
                            "success": True,
                            "creditsUsed": 5,
                            "data": {"markdown": "# PDF Guide\n5 pages", "metadata": {"creditsUsed": 5, "numPages": 5}},
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {"markdown": "# Page 1\nBody text", "metadata": {"creditsUsed": 1}},
                    },
                )
            return httpx.Response(404, json={"error": "not found"})

    notes_web.set_test_transports(firecrawl=_MockFirecrawlTransport())
    app = notes_web.create_http_app()

    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8101",
        ) as client:
            r1 = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "web_search", "arguments": {"query": "alpha"}},
                },
            )
            assert r1.status_code == 200

            r2 = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "web_scrape", "arguments": {"url": "https://example.com/p1"}},
                },
            )
            assert r2.status_code == 200

            r3 = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "web_scrape", "arguments": {"url": "https://example.com/p1", "offset": 0}},
                },
            )
            assert r3.status_code == 200

            r4 = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "web_scrape", "arguments": {"url": "https://example.com/guide.pdf"}},
                },
            )
            assert r4.status_code == 200

            r5 = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "web_scrape",
                        "arguments": {"url": "https://example.com/guide.pdf", "offset": 0},
                    },
                },
            )
            assert r5.status_code == 200

    store = get_telemetry_store()
    logs = list(reversed(store.get_logs(limit=20)["items"]))
    assert [item["tool_name"] for item in logs] == [
        "web_search",
        "web_scrape",
        "web_scrape",
        "web_scrape",
        "web_scrape",
    ]
    assert [item["firecrawl_credits"] for item in logs] == [2.0, 1.0, 0.0, 5.0, 0.0]
    assert [item["cache_hit"] for item in logs] == [False, False, True, False, True]

    ov = store.get_overview(range_key="1h", service="notes_web")
    assert ov["kpis"]["credits_used"] == 8
    assert notes_web._firecrawl_burst_ledger.get_today_credits() == 8

    # Text-only fallback (without structuredContent) must still extract credits once
    text_only_payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "credit_usage": {
                                    "tool": "web_scrape",
                                    "credits_used": 1,
                                    "scope": "this_call",
                                    "cached": False,
                                }
                            }
                        ),
                    }
                ]
            },
        }
    ).encode("utf-8")
    parsed_fallback = _inspect_jsonrpc_response(text_only_payload, 200)
    assert parsed_fallback["firecrawl_credits"] == 1.0
    assert parsed_fallback["cache_hit"] is False


@pytest.mark.asyncio
async def test_dashboard_adaptive_icons_light_and_dark() -> None:
    dash_app = dashboard.create_http_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dash_app),
        base_url="http://127.0.0.1:8103",
    ) as client:
        r_home = await client.get("/")
        assert r_home.status_code == 200
        assert '<meta name="theme-color" content="#f5f5f7" media="(prefers-color-scheme: light)"' in r_home.text
        assert '<meta name="theme-color" content="#000000" media="(prefers-color-scheme: dark)"' in r_home.text
        assert 'href="./icon-light.svg" media="(prefers-color-scheme: light)"' in r_home.text
        assert 'href="./icon-dark.svg" media="(prefers-color-scheme: dark)"' in r_home.text
        assert 'id="faviconAdaptive" rel="icon" type="image/svg+xml" sizes="any" href="./favicon.svg"' in r_home.text
        assert 'id="appleTouchIcon" rel="apple-touch-icon" sizes="180x180" href="./apple-touch-icon.png"' in r_home.text
        assert "function syncThemeIcons()" in r_home.text
        assert 'stroke="var(--fg)"' in r_home.text
        assert 'fill="var(--success)"' in r_home.text

        r_light = await client.get("/icon-light.svg")
        assert r_light.status_code == 200
        assert "image/svg+xml" in (r_light.headers.get("content-type") or "")
        assert r_light.headers.get("cache-control") == "private, max-age=3600"
        assert r_light.headers.get("x-content-type-options") == "nosniff"
        assert r_light.headers.get("referrer-policy") == "no-referrer"
        assert "noindex" in (r_light.headers.get("x-robots-tag") or "")
        for token in ("#ffffff", "#1d1d1f", "#0071e3", "#28cd41", "#ff9500", "#30b0c7"):
            assert token in r_light.text

        r_dark = await client.get("/icon-dark.svg")
        assert r_dark.status_code == 200
        assert "image/svg+xml" in (r_dark.headers.get("content-type") or "")
        assert r_dark.headers.get("cache-control") == "private, max-age=3600"
        for token in ("#242426", "#f5f5f7", "#0a84ff", "#30d158", "#ff9f0a", "#64d2ff"):
            assert token in r_dark.text

        r_adaptive = await client.get("/favicon.svg")
        assert r_adaptive.status_code == 200
        assert "image/svg+xml" in (r_adaptive.headers.get("content-type") or "")
        assert "prefers-color-scheme: dark" in r_adaptive.text
        assert "#1d1d1f" in r_adaptive.text
        assert "#f5f5f7" in r_adaptive.text

        r_apple_light = await client.get("/apple-touch-icon.png")
        r_apple_dark = await client.get("/apple-touch-icon-dark.png")
        for resp in (r_apple_light, r_apple_dark):
            assert resp.status_code == 200
            assert "image/png" in (resp.headers.get("content-type") or "")
            assert resp.headers.get("cache-control") == "private, max-age=3600"
            assert resp.content.startswith(b"\x89PNG\r\n\x1a\n")
            width, height = struct.unpack(">II", resp.content[16:24])
            assert (width, height) == (180, 180)
        assert r_apple_light.content != r_apple_dark.content

        r_ico = await client.get("/favicon.ico")
        assert r_ico.status_code == 200
        assert "image/x-icon" in (r_ico.headers.get("content-type") or "")
        assert r_ico.headers.get("cache-control") == "private, max-age=3600"
        assert r_ico.content.startswith(b"\x00\x00\x01\x00\x01\x00")


def test_telemetry_store_travel_domain_aggregation(isolated_telemetry: Path) -> None:
    store = TelemetryStore(isolated_telemetry)
    now = time.time()
    store.record_event(
        service="travel",
        rpc_method="tools/call",
        tool_name="flights_search",
        status="ok",
        latency_ms=320.0,
        est_input_tokens=60,
        est_output_tokens=940,
        cache_hit=False,
        ts=now - 60,
    )
    store.record_event(
        service="travel",
        rpc_method="tools/call",
        tool_name="hotels_price_calendar",
        is_bm25=True,
        status="ok",
        latency_ms=8.0,
        est_input_tokens=30,
        est_output_tokens=470,
        cache_hit=True,
        ts=now - 30,
    )
    # serpapi_check_account and BM25 search_tools on travel must cost 0 search quota
    store.record_event(
        service="travel",
        rpc_method="tools/call",
        tool_name="serpapi_check_account",
        status="ok",
        latency_ms=40.0,
        est_input_tokens=10,
        est_output_tokens=100,
        cache_hit=False,
        ts=now - 10,
    )
    store.record_event(
        service="travel",
        rpc_method="tools/call",
        tool_name="search_tools",
        status="ok",
        latency_ms=5.0,
        est_input_tokens=10,
        est_output_tokens=80,
        cache_hit=False,
        ts=now - 8,
    )
    ov = store.get_overview(range_key="1h", service="travel", now=now)
    assert ov["kpis"]["calls"] == 4
    assert ov["kpis"]["cache_hits"] == 1
    assert ov["kpis"]["credits_used"] == 1
    assert ov["kpis"]["firecrawl_credits_used"] == 0
    assert ov["kpis"]["serpapi_credits_used"] == 1
    assert ov["kpis"]["est_credits_saved"] == 1
    assert sum(ov["series"]["credits"]) == 1
    assert sum(ov["series"]["firecrawl_credits"]) == 0
    assert sum(ov["series"]["serpapi_credits"]) == 1
    assert ov["domains"]["calls"]["travel"] == 4
    assert ov["domains"]["travel_pct"] == 100
    assert ov["domains"]["firecrawl_pct"] == 0

    # Combined Firecrawl + SerpApi credits only (GitHub and SiYuan Notes never add credits)
    store.record_event(
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_scrape",
        status="ok",
        latency_ms=500.0,
        est_input_tokens=40,
        est_output_tokens=600,
        firecrawl_credits=2.0,
        cache_hit=False,
        ts=now - 5,
    )
    store.record_event(
        service="notes_web",
        rpc_method="tools/call",
        tool_name="notes_search_notes",
        status="ok",
        latency_ms=25.0,
        est_input_tokens=20,
        est_output_tokens=200,
        firecrawl_credits=9.0,
        cache_hit=False,
        ts=now - 4,
    )
    store.record_event(
        service="github",
        rpc_method="tools/call",
        tool_name="gh_list_repos",
        status="ok",
        latency_ms=120.0,
        est_input_tokens=15,
        est_output_tokens=300,
        firecrawl_credits=5.0,
        cache_hit=False,
        ts=now - 3,
    )
    ov_all = store.get_overview(range_key="1h", service="all", now=now)
    assert ov_all["kpis"]["credits_used"] == 3
    assert ov_all["kpis"]["firecrawl_credits_used"] == 2
    assert ov_all["kpis"]["serpapi_credits_used"] == 1
    assert ov_all["kpis"]["est_credits_saved"] == 1
    assert sum(ov_all["series"]["credits"]) == 3
    assert sum(ov_all["series"]["firecrawl_credits"]) == 2
    assert sum(ov_all["series"]["serpapi_credits"]) == 1

    logs = store.get_logs(limit=10, service="travel")["items"]
    assert len(logs) == 4
    assert {item["domain"] for item in logs} == {"travel"}
    store.close()


def test_keenable_routing_stats_persist_across_store_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "telemetry_keenable_persist.db"
    now = time.time()

    store = TelemetryStore(db_path)
    store.record_event(
        ts=now - 120,
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_search",
        status="ok",
        provider="keenable",
        cache_hit=False,
    )
    store.record_event(
        ts=now - 90,
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_scrape",
        status="ok",
        provider="keenable",
        cache_hit=False,
    )
    store.record_event(
        ts=now - 60,
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_batch_scrape",
        status="ok",
        provider="mixed",
        cache_hit=False,
    )
    # Should NOT count: cache hit, firecrawl-only provider, or error status
    store.record_event(
        ts=now - 50,
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_scrape",
        status="ok",
        provider="keenable",
        cache_hit=True,
    )
    store.record_event(
        ts=now - 40,
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_scrape",
        status="ok",
        provider="firecrawl",
        cache_hit=False,
    )
    store.record_event(
        ts=now - 30,
        service="notes_web",
        rpc_method="tools/call",
        tool_name="web_search",
        status="error",
        provider="keenable",
        cache_hit=False,
    )
    store.close()

    # Reopen from disk to simulate container restart / redeployment
    reopened = TelemetryStore(db_path)
    stats = reopened.get_keenable_routing_stats()
    reopened.close()

    assert stats == {
        "keenable_search_hits": 1,
        "keenable_fetch_hits": 2,
    }
