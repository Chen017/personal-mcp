from __future__ import annotations

import asyncio
import json
import smtplib
import time
from pathlib import Path

import httpx
import pytest

from common.guard import _BG_TASKS
from common.mailer import (
    format_alert_email,
    get_mailer_status,
    send_alert_email,
    set_test_mailer_transport,
)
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
    monkeypatch.setenv("ALERT_EMAIL_PROVIDER", "disabled")
    monkeypatch.setenv("ALERT_COOLDOWN_SECONDS", "300")
    reset_telemetry_stores()
    set_test_mailer_transport(None)
    dashboard.set_test_probe_transports()
    notes_web.set_test_transports()
    github_personal.set_test_transport(None)
    yield db_file
    reset_telemetry_stores()
    set_test_mailer_transport(None)
    dashboard.set_test_probe_transports()


def test_token_estimation_domain_and_redaction() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("hello world") >= 1
    assert estimate_tokens("中文笔记内容测试") > estimate_tokens("abc")

    assert classify_domain("github", "gh_list_repos") == "github"
    assert classify_domain("notes_web", "notes_read_document") == "notes"
    assert classify_domain("notes_web", "web_scrape") == "firecrawl"
    assert classify_domain("dashboard", "kill_switch") == "system"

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
        rpc_method="tools/list",
        status="ok",
        latency_ms=12.0,
        client_ip="198.51.100.7",
        ts=now - 10,
    )
    store.record_alert(
        event_id=e4,
        service="github",
        alert_type="schema_sync",
        severity="warning",
        title="Schema Sync Detected",
        detail="tools/list called",
        client_ip="198.51.100.7",
        ts=now - 10,
    )

    ov = store.get_overview(range_key="1h", service="all", now=now)
    assert ov["kpis"]["calls"] == 3
    assert ov["kpis"]["credits_used"] == 1
    assert ov["kpis"]["cache_hits"] == 1
    assert ov["kpis"]["est_credits_saved"] == 1
    assert ov["kpis"]["est_total_tokens"] == 40 + 1200 + 20 + 800 + 100 + 300
    assert ov["kpis"]["alert_count"] == 1
    assert ov["kpis"]["bm25_share"] == 33.3
    assert len(ov["series"]["labels"]) == 12
    assert len(ov["top_tools"]) == 3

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

    # Search & alert filter
    alerts_only = store.get_logs(limit=10, filter_kind="alert")
    assert [item["id"] for item in alerts_only["items"]] == [e4]
    searched = store.get_logs(limit=10, query="gh_patch_files")
    assert [item["id"] for item in searched["items"]] == [e3]

    # Pruning by max_events
    store.prune(retention_days=90, max_events=2)
    remaining = store.get_logs(limit=10)
    assert [item["id"] for item in remaining["items"]] == [e4, e3]
    store.close()


@pytest.mark.asyncio
async def test_mailer_backends_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_requests: list[tuple[str, dict]] = []

    class _MockTransport(httpx.AsyncBaseTransport):
        def __init__(self, fail_worker: bool = False) -> None:
            self.fail_worker = fail_worker

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            sent_requests.append((str(request.url), body))
            if "worker.example" in str(request.url) and self.fail_worker:
                return httpx.Response(500, text="worker down")
            return httpx.Response(200, json={"success": True})

    subject, text, html = format_alert_email(
        alert_type="schema_sync",
        severity="warning",
        service="notes_web",
        title="Test Alert",
        detail="Schema sync happened",
        client_ip="1.2.3.4",
    )
    assert "Test Alert" in subject
    assert "Schema sync happened" in text
    assert "Schema sync happened" in html

    # 1. Cloudflare Worker primary
    monkeypatch.setenv("ALERT_EMAIL_PROVIDER", "cloudflare_worker")
    monkeypatch.setenv("ALERT_CF_WORKER_URL", "https://worker.example/send")
    monkeypatch.setenv("ALERT_CF_WORKER_TOKEN", "tok-123")
    set_test_mailer_transport(_MockTransport())
    assert get_mailer_status()["active_provider"] == "cloudflare_worker"
    res = await send_alert_email(subject=subject, text=text, html=html)
    assert res["ok"] is True
    assert res["provider"] == "cloudflare_worker"

    # 2. Auto fallback from Worker -> SMTP
    smtp_calls: list[tuple] = []

    class _FakeSMTP:
        def __init__(self, host, port, timeout=15.0):
            smtp_calls.append(("init", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user, password):
            smtp_calls.append(("login", user))

        def send_message(self, msg):
            smtp_calls.append(("send", msg["Subject"], msg["To"]))

    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSMTP)
    monkeypatch.setenv("ALERT_EMAIL_PROVIDER", "auto")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.setenv("SMTP_USER", "sender@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-pass")
    monkeypatch.setenv("ALERT_EMAIL_TO", "owner@example.com")
    set_test_mailer_transport(_MockTransport(fail_worker=True))

    res_fb = await send_alert_email(subject=subject, text=text, html=html)
    assert res_fb["ok"] is True
    assert res_fb["provider"] == "smtp"
    assert any(c[0] == "send" for c in smtp_calls)


@pytest.mark.asyncio
async def test_mcp_middleware_alerts_bm25_and_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "ghp_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "octocat")
    monkeypatch.setenv("ALERT_ON_SCHEMA_SYNC", "true")
    monkeypatch.setenv("ALERT_ON_UNKNOWN_CLIENT", "true")
    monkeypatch.setenv("ALERT_RATE_SPIKE_PER_MIN", "100")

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
                "User-Agent": "curl/8.5.0",
            }
            # 1) initialize with unknown client -> triggers unknown_client alert
            r_init = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "evil-cli", "version": "0.1"},
                    },
                },
            )
            assert r_init.status_code == 200

            # 2) tools/list -> triggers schema_sync alert
            r_list = await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert r_list.status_code == 200

            # 3) BM25 call_tool unwrapping -> gh_get_repo_info or gh_list_repos via direct call
            r_call = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "call_tool",
                        "arguments": {"name": "gh_list_repos", "arguments": {"limit": 1}},
                    },
                },
            )
            assert r_call.status_code == 200

            # 4) Activate kill switch -> external /mcp returns 404, internal status still 200
            store = get_telemetry_store()
            store.set_kill_switch(True, reason="unit-test")
            r_blocked = await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
            )
            assert r_blocked.status_code == 404

            r_status = await client.get("/internal/status")
            assert r_status.status_code == 200
            assert r_status.json()["service"] == "github"

    if _BG_TASKS:
        await asyncio.gather(*list(_BG_TASKS), return_exceptions=True)

    store = get_telemetry_store()
    logs = store.get_logs(limit=20)["items"]
    assert any(item["status"] == "blocked" and item["http_status"] == 404 for item in logs)
    assert any(item["tool_name"] == "gh_list_repos" and item["is_bm25"] is True for item in logs)
    alerts = store.get_logs(limit=20, filter_kind="alert")["items"]
    alert_types = {a["alert_type"] for a in alerts}
    assert "unknown_client" in alert_types
    assert "schema_sync" in alert_types


@pytest.mark.asyncio
async def test_dashboard_http_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    class _MockProbe(httpx.AsyncBaseTransport):
        def __init__(self, payload: dict) -> None:
            self.payload = payload

        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=self.payload)

    class _MockMailOK(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

    dashboard.set_test_probe_transports(
        notes_web=_MockProbe(
            {
                "ok": True,
                "service": "notes_web",
                "diagnostics": {
                    "uptime_seconds": 120,
                    "git_commit": "abc1234",
                    "cache_hit_rate": 0.5,
                    "active_interact_sessions": 0,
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
                "rate_limits": {"core": {"remaining": 4900, "limit": 5000}},
            }
        ),
    )

    monkeypatch.setenv("ALERT_EMAIL_PROVIDER", "cloudflare_worker")
    monkeypatch.setenv("ALERT_CF_WORKER_URL", "https://worker.example/send")
    monkeypatch.setenv("ALERT_CF_WORKER_TOKEN", "tok-abc")
    set_test_mailer_transport(_MockMailOK())

    dash_app = dashboard.create_http_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dash_app),
        base_url="http://127.0.0.1:8103",
    ) as client:
        r_home = await client.get("/")
        assert r_home.status_code == 200
        assert "Personal MCP" in r_home.text
        assert r_home.headers.get("Referrer-Policy") == "no-referrer"
        assert "noindex" in (r_home.headers.get("X-Robots-Tag") or "")

        r_hz = await client.get("/healthz")
        assert r_hz.status_code == 200
        assert r_hz.json()["ok"] is True

        r_ov = await client.get("/api/overview?range=24h&service=all")
        assert r_ov.status_code == 200
        ov_data = r_ov.json()
        assert ov_data["probes"]["notes_web"]["online"] is True
        assert ov_data["probes"]["github"]["online"] is True
        assert ov_data["probes"]["siyuan"]["share_count"] == 3

        r_ks = await client.post("/api/control/kill-switch", json={"active": True, "reason": "drill"})
        assert r_ks.status_code == 200
        assert r_ks.json()["kill_switch"]["active"] is True
        assert get_telemetry_store().is_kill_switch_active() is True

        r_test_mail = await client.post("/api/alerts/test")
        assert r_test_mail.status_code == 200
        assert r_test_mail.json()["ok"] is True

        r_logs = await client.get("/api/logs?limit=10")
        assert r_logs.status_code == 200
        assert len(r_logs.json()["items"]) >= 2

    if dashboard._BG_MAIL_TASKS:
        await asyncio.gather(*list(dashboard._BG_MAIL_TASKS), return_exceptions=True)
