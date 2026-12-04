from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from weakref import WeakKeyDictionary

import httpx
import uvicorn
from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from common.guard import extract_json_objects_from_response, get_dashboard_probe_token
from common.telemetry import get_telemetry_store

load_dotenv()

_test_probe_transports: dict[str, httpx.AsyncBaseTransport | None] = {
    "notes_web": None,
    "github": None,
}
_test_mcp_probe_transports: dict[str, httpx.AsyncBaseTransport | None] = {
    "notes_web": None,
    "github": None,
}
_probe_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, tuple[int, httpx.AsyncClient]]] = (
    WeakKeyDictionary()
)


def set_test_probe_transports(
    *,
    notes_web: httpx.AsyncBaseTransport | None = None,
    github: httpx.AsyncBaseTransport | None = None,
    notes_web_mcp: httpx.AsyncBaseTransport | None = None,
    github_mcp: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Test hook to inject mock transports for internal and MCP handshake probes."""
    _test_probe_transports["notes_web"] = notes_web
    _test_probe_transports["github"] = github
    _test_mcp_probe_transports["notes_web"] = notes_web_mcp
    _test_mcp_probe_transports["github"] = github_mcp
    _probe_clients.clear()


def _notes_status_url() -> str:
    return os.getenv("NOTES_INTERNAL_STATUS_URL", "http://127.0.0.1:8101/internal/status").strip()


def _github_status_url() -> str:
    return os.getenv("GITHUB_INTERNAL_STATUS_URL", "http://127.0.0.1:8102/internal/status").strip()


def _get_probe_client(name: str) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    bucket = _probe_clients.setdefault(loop, {})
    transport = _test_probe_transports.get(name)
    tid = id(transport)
    cached = bucket.get(name)
    if cached and cached[0] == tid and not cached[1].is_closed:
        return cached[1]
    client = httpx.AsyncClient(timeout=2.5, transport=transport)
    bucket[name] = (tid, client)
    return client


async def _probe_service(name: str, url: str, *, refresh: bool = False) -> dict[str, Any]:
    started = time.monotonic()
    client = _get_probe_client(name)
    target = f"{url}?refresh=1" if refresh else url
    try:
        resp = await client.get(target)
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        data["online"] = True
        data["latency_ms"] = latency_ms
        return data
    except Exception as exc:
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        return {
            "ok": False,
            "online": False,
            "service": name,
            "latency_ms": latency_ms,
            "error": str(exc)[:220],
        }


class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if "/api/" in request.url.path:
            response.headers["Cache-Control"] = "no-store"
        return response


async def api_healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "service": "dashboard"})


def _resolve_mcp_probe_target(service_name: str, request: Request) -> tuple[str, str]:
    secret_env = "SECRET_PATH_NOTES" if service_name == "notes_web" else "SECRET_PATH_GITHUB"
    secret_path = os.getenv(secret_env, "").strip().strip("/")
    explicit_base = os.getenv("MCP_PUBLIC_BASE_URL", "").strip().rstrip("/")
    host = (request.headers.get("host") or "").strip()
    host_only = host.split(":")[0].strip("[]").lower()

    if secret_path and not secret_path.startswith("replace_with_"):
        if explicit_base:
            return f"{explicit_base}/{secret_path}/mcp", "public"
        if host_only and host_only not in {"127.0.0.1", "localhost", "::1", "testserver"}:
            return f"https://{host}/{secret_path}/mcp", "public"

    local_port = 8101 if service_name == "notes_web" else 8102
    return f"http://127.0.0.1:{local_port}/mcp", "local"


async def _probe_mcp_endpoint(service_name: str, url: str, mode: str) -> dict[str, Any]:
    """Run a fresh-connection TCP/TLS/HTTP + MCP JSON-RPC tools/list handshake probe."""
    transport = _test_mcp_probe_transports.get(service_name)
    probe_token = get_dashboard_probe_token()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Connection": "close",
        "User-Agent": "Personal-MCP-Probe/1.0",
    }
    if probe_token:
        headers["X-MCP-Probe-Token"] = probe_token

    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=8.0, transport=transport) as client:
            resp = await client.post(
                url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": "probe", "method": "tools/list", "params": {}},
            )
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        if resp.status_code != 200:
            return {
                "online": False,
                "latency_ms": latency_ms,
                "mode": mode,
                "tools_count": 0,
                "http_status": resp.status_code,
                "error": f"HTTP {resp.status_code}",
            }

        objs = extract_json_objects_from_response(resp.content)
        tools_count = 0
        rpc_error = ""
        for msg in objs:
            if isinstance(msg.get("error"), dict):
                rpc_error = str(msg["error"].get("message") or msg["error"])[:200]
                break
            result = msg.get("result")
            if isinstance(result, dict) and isinstance(result.get("tools"), list):
                tools_count = len(result["tools"])
                break

        if rpc_error or tools_count <= 0:
            return {
                "online": False,
                "latency_ms": latency_ms,
                "mode": mode,
                "tools_count": tools_count,
                "http_status": resp.status_code,
                "error": rpc_error or "Invalid MCP tools/list response (0 tools).",
            }

        return {
            "online": True,
            "latency_ms": latency_ms,
            "mode": mode,
            "tools_count": tools_count,
            "http_status": resp.status_code,
            "error": "",
        }
    except Exception as exc:
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        return {
            "online": False,
            "latency_ms": latency_ms,
            "mode": mode,
            "tools_count": 0,
            "http_status": 0,
            "error": str(exc)[:220],
        }


async def api_overview(request: Request) -> JSONResponse:
    range_key = request.query_params.get("range", "24h").strip()
    service = request.query_params.get("service", "all").strip()
    refresh_quota = request.query_params.get("refresh_quota", "") in {"1", "true", "yes"}

    store = get_telemetry_store()
    overview = store.get_overview(range_key=range_key, service=service)

    notes_mcp_url, notes_mode = _resolve_mcp_probe_target("notes_web", request)
    gh_mcp_url, gh_mode = _resolve_mcp_probe_target("github", request)

    notes_mcp_probe, gh_mcp_probe, notes_probe, gh_probe = await asyncio.gather(
        _probe_mcp_endpoint("notes_web", notes_mcp_url, notes_mode),
        _probe_mcp_endpoint("github", gh_mcp_url, gh_mode),
        _probe_service("notes_web", _notes_status_url(), refresh=refresh_quota),
        _probe_service("github", _github_status_url(), refresh=refresh_quota),
    )

    siyuan = (
        notes_probe.get("siyuan") if isinstance(notes_probe.get("siyuan"), dict) else {"configured": False, "ok": False}
    )
    firecrawl_pool = (
        notes_probe.get("firecrawl_pool")
        if isinstance(notes_probe.get("firecrawl_pool"), dict)
        else {"configured": False, "total_accounts": 0, "total_remaining_credits": 0, "accounts": []}
    )

    return JSONResponse(
        {
            "ok": True,
            "host": request.headers.get("host", "localhost"),
            "probed_at": time.time(),
            "overview": overview,
            "probes": {
                "notes_web": {
                    "online": bool(notes_mcp_probe.get("online")),
                    "latency_ms": notes_mcp_probe.get("latency_ms"),
                    "probe_mode": notes_mcp_probe.get("mode", "local"),
                    "tools_count": notes_mcp_probe.get("tools_count", 0),
                    "diagnostics": notes_probe.get("diagnostics") or {},
                    "error": notes_mcp_probe.get("error") or notes_probe.get("error", ""),
                },
                "github": {
                    "online": bool(gh_mcp_probe.get("online")),
                    "latency_ms": gh_mcp_probe.get("latency_ms"),
                    "probe_mode": gh_mcp_probe.get("mode", "local"),
                    "tools_count": gh_mcp_probe.get("tools_count", 0),
                    "uptime_seconds": gh_probe.get("uptime_seconds", 0),
                    "git_commit": gh_probe.get("git_commit", "unknown"),
                    "rate_limits": gh_probe.get("rate_limits") or {},
                    "error": gh_mcp_probe.get("error") or gh_probe.get("error", ""),
                },
                "siyuan": siyuan,
            },
            "firecrawl_pool": firecrawl_pool,
        }
    )


async def api_logs(request: Request) -> JSONResponse:
    def _opt_int(name: str) -> int | None:
        raw = request.query_params.get(name, "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    limit = _opt_int("limit") or 20
    before_id = _opt_int("before_id")
    after_id = _opt_int("after_id")
    service = request.query_params.get("service", "all").strip()
    filter_kind = request.query_params.get("filter", "all").strip()
    query = request.query_params.get("q", "")

    store = get_telemetry_store()
    data = store.get_logs(
        limit=limit,
        before_id=before_id,
        after_id=after_id,
        service=service,
        filter_kind=filter_kind,
        query=query,
    )
    return JSONResponse({"ok": True, **data})


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="referrer" content="no-referrer" />
  <meta name="robots" content="noindex,nofollow" />
  <title>Personal MCP · Probe & Analytics</title>
  <style>
    :root {
      --bg: #f5f5f7;
      --card: rgba(255, 255, 255, 0.86);
      --card-solid: #ffffff;
      --border: rgba(0, 0, 0, 0.08);
      --card-border: rgba(0, 0, 0, 0.08);
      --fg: #1d1d1f;
      --muted: #6e6e73;
      --primary: #0071e3;
      --success: #28cd41;
      --warning: #ff9500;
      --error: #ff3b30;
      --chart-1: #0071e3;
      --chart-2: #ff9500;
      --chart-3: #30b0c7;
      --chart-4: #af52de;
      --chart-5: #34c759;
      --track: rgba(120, 120, 128, 0.12);
      --shadow: 0 1px 3px rgba(0, 0, 0, 0.04), 0 10px 30px -14px rgba(0, 0, 0, 0.10);
      --shadow-hover: 0 6px 16px rgba(0, 0, 0, 0.07), 0 18px 36px -16px rgba(0, 0, 0, 0.14);
    }

    @media (prefers-color-scheme: dark) {
      :root:not([data-theme="light"]) {
        --bg: #000000;
        --card: rgba(28, 28, 30, 0.86);
        --card-solid: #1c1c1e;
        --border: rgba(255, 255, 255, 0.11);
        --card-border: rgba(255, 255, 255, 0.12);
        --fg: #f5f5f7;
        --muted: #98989d;
        --primary: #0a84ff;
        --success: #30d158;
        --warning: #ff9f0a;
        --error: #ff453a;
        --chart-1: #0a84ff;
        --chart-2: #ff9f0a;
        --chart-3: #64d2ff;
        --chart-4: #bf5af2;
        --chart-5: #30d158;
        --track: rgba(120, 120, 128, 0.24);
        --shadow: 0 1px 2px rgba(0, 0, 0, 0.35), 0 12px 32px -14px rgba(0, 0, 0, 0.55);
        --shadow-hover: 0 6px 18px rgba(0, 0, 0, 0.45), 0 20px 40px -16px rgba(0, 0, 0, 0.65);
      }
    }

    :root[data-theme="dark"] {
      --bg: #000000;
      --card: rgba(28, 28, 30, 0.86);
      --card-solid: #1c1c1e;
      --border: rgba(255, 255, 255, 0.11);
      --card-border: rgba(255, 255, 255, 0.12);
      --fg: #f5f5f7;
      --muted: #98989d;
      --primary: #0a84ff;
      --success: #30d158;
      --warning: #ff9f0a;
      --error: #ff453a;
      --chart-1: #0a84ff;
      --chart-2: #ff9f0a;
      --chart-3: #64d2ff;
      --chart-4: #bf5af2;
      --chart-5: #30d158;
      --track: rgba(120, 120, 128, 0.24);
      --shadow: 0 1px 2px rgba(0, 0, 0, 0.35), 0 12px 32px -14px rgba(0, 0, 0, 0.55);
      --shadow-hover: 0 6px 18px rgba(0, 0, 0, 0.45), 0 20px 40px -16px rgba(0, 0, 0, 0.65);
    }

    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }

    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "PingFang SC", "Helvetica Neue", sans-serif;
      background: var(--bg);
      color: var(--fg);
      font-size: 14px;
      line-height: 1.45;
      -webkit-font-smoothing: antialiased;
      overflow-x: hidden;
      overflow-x: clip;
    }

    .container { max-width: 1160px; margin: 0 auto; padding-left: 16px; padding-right: 16px; }
    @media (min-width: 640px) { .container { padding-left: 24px; padding-right: 24px; } }

    .num { font-variant-numeric: tabular-nums; letter-spacing: -0.025em; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
    .muted { color: var(--muted); }
    .truncate { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

    .spring-fast {
      transition: transform 0.36s cubic-bezier(0.22, 1.28, 0.36, 1),
                  opacity 0.25s cubic-bezier(0.25, 1, 0.5, 1),
                  background-color 0.25s ease,
                  border-color 0.25s ease,
                  box-shadow 0.32s cubic-bezier(0.25, 1, 0.5, 1);
    }
    .spring-smooth { transition: all 0.52s cubic-bezier(0.16, 1, 0.3, 1); }

    header.apple-glass {
      position: sticky;
      top: 0;
      z-index: 30;
      background: color-mix(in srgb, var(--bg) 74%, transparent);
      backdrop-filter: blur(22px) saturate(180%);
      -webkit-backdrop-filter: blur(22px) saturate(180%);
      border-bottom: 1px solid var(--border);
    }

    .header-inner {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding-top: 12px;
      padding-bottom: 12px;
    }

    .brand-row { display: flex; align-items: center; gap: 12px; min-width: 0; }
    .brand-icon {
      width: 36px; height: 36px; border-radius: 12px;
      display: flex; align-items: center; justify-content: center;
      border: 1px solid var(--card-border); background: var(--card-solid);
      box-shadow: 0 1px 2px rgba(0,0,0,0.05); flex-shrink: 0;
    }
    .title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .title-row h1 { margin: 0; font-size: 16px; font-weight: 600; letter-spacing: -0.02em; }
    .subtitle { margin: 2px 0 0; font-size: 12px; color: var(--muted); }

    .status-pill {
      display: inline-flex; align-items: center; gap: 7px;
      padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 500;
      border: 1px solid var(--card-border); background: var(--card-solid);
    }
    .dot-wrap { position: relative; width: 8px; height: 8px; display: inline-flex; }
    .dot-core { width: 8px; height: 8px; border-radius: 999px; background: var(--success); }
    .dot-pulse {
      position: absolute; inset: 0; border-radius: 999px; background: var(--success);
      animation: livePulse 2.2s cubic-bezier(0.2, 0.8, 0.2, 1) infinite;
    }
    @keyframes livePulse {
      0% { transform: scale(1); opacity: 0.75; }
      70% { transform: scale(2.4); opacity: 0; }
      100% { transform: scale(2.4); opacity: 0; }
    }

    .controls-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; max-width: 100%; }

    .segmented-track {
      position: relative;
      display: inline-flex;
      padding: 3px;
      border-radius: 9999px;
      background: var(--track);
      border: 1px solid var(--border);
      max-width: 100%;
      overflow-x: auto;
      scrollbar-width: none;
    }
    .segmented-track::-webkit-scrollbar { display: none; }
    .segmented-thumb {
      position: absolute; top: 3px; bottom: 3px; left: 3px;
      border-radius: 9999px;
      background: var(--card-solid);
      border: 1px solid var(--card-border);
      box-shadow: 0 2px 8px rgba(0,0,0,0.10), 0 1px 2px rgba(0,0,0,0.06);
      transition: transform 0.42s cubic-bezier(0.22, 1.22, 0.36, 1), width 0.42s cubic-bezier(0.22, 1.22, 0.36, 1);
      pointer-events: none;
    }
    .segmented-btn {
      position: relative; z-index: 1;
      border: 0; background: transparent;
      padding: 5px 12px; font-size: 12px; font-weight: 500;
      border-radius: 9999px; color: var(--muted);
      cursor: pointer; white-space: nowrap; font-family: inherit;
      transition: color 0.22s ease;
    }
    .segmented-btn.active { color: var(--fg); font-weight: 600; }

    .btn-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 13px; border-radius: 999px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card-solid); color: var(--fg);
      cursor: pointer; font-family: inherit;
    }
    .btn-pill:active { transform: scale(0.96); }

    main.container {
      padding-top: 24px;
      padding-bottom: calc(48px + env(safe-area-inset-bottom, 0px));
      display: flex;
      flex-direction: column;
      gap: 18px;
    }

    .grid-3 { display: grid; grid-template-columns: 1fr; gap: 14px; }
    @media (min-width: 768px) { .grid-3 { grid-template-columns: repeat(3, minmax(0, 1fr)); } }

    .grid-kpi { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
    @media (min-width: 1024px) { .grid-kpi { grid-template-columns: repeat(4, minmax(0, 1fr)); } }

    .grid-12 { display: grid; grid-template-columns: 1fr; gap: 14px; }
    @media (min-width: 1024px) { .grid-12 { grid-template-columns: repeat(12, minmax(0, 1fr)); } }
    .col-8 { grid-column: span 1; min-width: 0; }
    .col-4 { grid-column: span 1; min-width: 0; }
    .col-6 { grid-column: span 1; min-width: 0; }
    @media (min-width: 1024px) {
      .col-8 { grid-column: span 8; }
      .col-4 { grid-column: span 4; }
      .col-6 { grid-column: span 6; }
    }

    .apple-card, .apple-card-static {
      min-width: 0;
      background: var(--card);
      backdrop-filter: blur(18px);
      -webkit-backdrop-filter: blur(18px);
      border: 1px solid var(--card-border);
      border-radius: 20px;
      padding: 18px;
      box-shadow: var(--shadow);
    }
    .apple-card {
      transition: transform 0.38s cubic-bezier(0.22, 1.25, 0.36, 1), border-color 0.25s ease, box-shadow 0.38s ease;
    }

    @keyframes appleFadeUp {
      from { opacity: 0; transform: translateY(14px) scale(0.985); }
      to { opacity: 1; transform: translateY(0) scale(1); }
    }
    .stagger-in { opacity: 0; animation: appleFadeUp 0.65s cubic-bezier(0.16, 1, 0.3, 1) forwards; }

    .card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
    .card-title { margin: 0; font-size: 14px; font-weight: 600; }
    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 500; white-space: nowrap;
    }
    .badge-ok { background: color-mix(in srgb, var(--success) 15%, transparent); color: var(--success); }
    .badge-warn { background: color-mix(in srgb, var(--warning) 16%, transparent); color: var(--warning); }
    .badge-err { background: color-mix(in srgb, var(--error) 16%, transparent); color: var(--error); }
    .badge-info { background: color-mix(in srgb, var(--primary) 14%, transparent); color: var(--primary); }
    .badge-neutral { border: 1px solid var(--border); color: var(--muted); }

    .probe-meta, .cache-summary-grid {
      display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px;
      padding-top: 12px; margin-top: 12px; border-top: 1px solid var(--border); font-size: 12px;
    }
    .cache-summary-grid {
      margin-top: 0; padding: 12px 14px; border-radius: 16px; border: 1px solid var(--card-border);
    }
    .probe-meta > div, .cache-summary-grid > div { min-width: 0; }
    .probe-val { font-weight: 600; margin-top: 2px; overflow-wrap: break-word; }

    .kpi-val { font-size: 28px; font-weight: 600; margin: 10px 0 8px; line-height: 1.1; }
    @media (min-width: 640px) { .kpi-val { font-size: 32px; } }
    .kpi-foot { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px; font-size: 12px; color: var(--muted); }
    .kpi-foot strong { color: var(--fg); }

    .chart-box { position: relative; width: 100%; height: 260px; margin-top: 12px; user-select: none; touch-action: pan-y; }
    canvas#trendCanvas { width: 100%; height: 100%; display: block; }
    .chart-tooltip {
      position: absolute; top: 10px; left: 10px; pointer-events: none; opacity: 0;
      transition: opacity 0.14s ease; border-radius: 14px; padding: 9px 12px; font-size: 12px;
      border: 1px solid var(--card-border); background: color-mix(in srgb, var(--card-solid) 90%, transparent);
      backdrop-filter: blur(16px); box-shadow: 0 10px 25px rgba(0,0,0,0.14);
      max-width: calc(100% - 20px);
    }

    .progress-track { width: 100%; height: 6px; border-radius: 999px; background: var(--border); overflow: hidden; }
    .progress-fill { height: 100%; border-radius: 999px; transition: width 0.55s cubic-bezier(0.16, 1, 0.3, 1); }

    .domain-bar { width: 100%; height: 10px; border-radius: 999px; overflow: hidden; display: flex; gap: 2px; background: var(--border); }
    .domain-legend { display: flex; flex-wrap: wrap; gap: 14px; margin-top: 8px; font-size: 12px; color: var(--muted); }
    .legend-dot { width: 8px; height: 8px; border-radius: 999px; display: inline-block; margin-right: 6px; }

    .log-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .search-input {
      padding: 6px 12px; border-radius: 999px; font-size: 12px;
      border: 1px solid var(--border); background: transparent; color: var(--fg);
      outline: none; width: 175px; font-family: inherit;
    }
    .search-input:focus { border-color: var(--primary); }

    .log-list { margin-top: 12px; }
    .log-item { border-top: 1px solid var(--border); padding: 8px 0; }
    .log-item:first-child { border-top: 0; }
    .log-row {
      width: 100%; border: 0; background: transparent; color: inherit; text-align: left;
      padding: 6px 8px; margin: 0 -8px; border-radius: 12px; cursor: pointer;
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
      font-family: inherit; font-size: 12px; transition: background-color 0.18s ease;
    }
    .log-row:active { background: color-mix(in srgb, var(--fg) 7%, transparent); }
    .log-left { display: flex; align-items: center; gap: 8px; min-width: 0; flex: 1 1 220px; }
    .log-right { display: flex; align-items: center; gap: 12px; color: var(--muted); flex-shrink: 0; }
    .log-detail { display: grid; grid-template-rows: 0fr; transition: grid-template-rows 0.34s cubic-bezier(0.16, 1, 0.3, 1); }
    .log-detail.expanded { grid-template-rows: 1fr; }
    .log-detail-inner { overflow: hidden; }
    .log-drawer {
      margin-top: 6px; padding: 10px 12px; border-radius: 14px; font-size: 12px;
      border: 1px solid var(--card-border); background: color-mix(in srgb, var(--fg) 3%, transparent);
      display: flex; flex-direction: column; gap: 6px;
    }

    .toast-pill {
      position: fixed; bottom: calc(16px + env(safe-area-inset-bottom, 0px)); left: 50%; z-index: 60;
      max-width: calc(100vw - 24px);
      transform: translate(-50%, 24px) scale(0.94); opacity: 0; pointer-events: none;
      padding: 9px 16px; border-radius: 999px; font-size: 12px; font-weight: 500;
      background: color-mix(in srgb, var(--card-solid) 94%, transparent);
      border: 1px solid var(--card-border); backdrop-filter: blur(18px);
      box-shadow: 0 12px 30px rgba(0,0,0,0.20);
      display: flex; align-items: center; gap: 8px;
      transition: transform 0.44s cubic-bezier(0.22, 1.25, 0.36, 1), opacity 0.25s ease;
    }
    .toast-pill.show { transform: translate(-50%, 0) scale(1); opacity: 1; }

    @media (hover: hover) {
      .btn-pill:hover { border-color: color-mix(in srgb, var(--fg) 25%, var(--border)); }
      .apple-card:hover {
        transform: translateY(-2px);
        border-color: color-mix(in srgb, var(--fg) 18%, var(--card-border));
        box-shadow: var(--shadow-hover);
      }
      .log-row:hover { background: color-mix(in srgb, var(--fg) 5%, transparent); }
    }

    @media (max-width: 639px) {
      .container { padding-left: 12px; padding-right: 12px; }
      header.apple-glass {
        position: relative;
        padding-top: env(safe-area-inset-top, 0px);
      }
      .header-inner { padding-top: 10px; padding-bottom: 10px; gap: 10px; }
      .brand-row { width: 100%; gap: 10px; }
      .brand-icon { width: 32px; height: 32px; border-radius: 10px; }
      .title-row { gap: 6px; flex-wrap: nowrap; }
      .title-row h1 { font-size: 15px; white-space: nowrap; }
      .status-pill { padding: 2px 8px; gap: 5px; white-space: nowrap; }
      .controls-row { width: 100%; gap: 8px; }
      #serviceSeg { width: 100%; display: flex; }
      #serviceSeg .segmented-btn { flex: 1; text-align: center; padding: 7px 8px; }
      #rangeSeg { flex: 1; display: flex; }
      #rangeSeg .segmented-btn { flex: 1; text-align: center; padding: 7px 6px; }
      #themeBtn { flex-shrink: 0; min-height: 36px; padding: 6px 14px; }

      main.container { padding-top: 16px; padding-bottom: calc(36px + env(safe-area-inset-bottom, 0px)); gap: 12px; }
      .grid-3, .grid-kpi, .grid-12 { gap: 10px; }
      .apple-card, .apple-card-static { padding: 14px; border-radius: 16px; }
      .grid-kpi .card-head { flex-wrap: wrap; align-items: center; gap: 4px 6px; }
      .kpi-val { font-size: 24px; margin: 8px 0 6px; }
      .kpi-foot { gap: 4px 8px; line-height: 1.35; }
      .probe-meta, .cache-summary-grid { gap: 6px; padding-top: 10px; margin-top: 10px; }
      .cache-summary-grid { padding: 10px 12px; }

      .chart-box { height: 210px; }
      #metricSeg, #logFilterSeg { width: 100%; display: flex; }
      #metricSeg .segmented-btn, #logFilterSeg .segmented-btn { flex: 1; text-align: center; padding: 7px 8px; }
      #refreshQuotaBtn, #refreshQuotaBtn2 { min-height: 34px; flex-shrink: 0; }

      .log-toolbar { width: 100%; flex-direction: column; align-items: stretch; gap: 8px; }
      .search-input { width: 100%; font-size: 16px; padding: 8px 14px; }
      .log-row {
        flex-direction: column; align-items: stretch; gap: 6px;
        padding: 10px 8px; min-height: 44px;
      }
      .log-left { flex: none; width: 100%; }
      .log-right {
        width: 100%; flex-wrap: wrap; justify-content: flex-start; gap: 4px 10px;
      }
      .log-time { margin-left: auto; }
      .log-drawer { padding: 10px; }
      #loadMoreBtn { width: 100%; justify-content: center; min-height: 40px; }
    }

    .new-flash { animation: appleFadeUp 0.45s cubic-bezier(0.16, 1, 0.3, 1); }

    .segmented-btn:focus-visible,
    .btn-pill:focus-visible,
    .log-row:focus-visible,
    .search-input:focus-visible {
      outline: 2px solid var(--primary);
      outline-offset: 2px;
    }

    @media (prefers-reduced-motion: reduce) {
      .stagger-in,
      .dot-pulse,
      .new-flash {
        animation: none !important;
        opacity: 1 !important;
        transform: none !important;
      }
      .spring-fast,
      .spring-smooth,
      .segmented-thumb,
      .segmented-btn,
      .apple-card,
      .progress-fill,
      .log-detail,
      .toast-pill {
        transition-duration: 0.01ms !important;
      }
    }
  </style>
</head>
<body>

  <header class="apple-glass">
    <div class="container header-inner">
      <div class="brand-row">
        <div class="brand-icon">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 2L2 7l10 5 10-5-10-5z"/>
            <path d="M2 17l10 5 10-5"/>
            <path d="M2 12l10 5 10-5"/>
          </svg>
        </div>
        <div style="min-width:0;">
          <div class="title-row">
            <h1>Personal MCP</h1>
            <span class="status-pill spring-fast">
              <span class="dot-wrap">
                <span id="globalPulse" class="dot-pulse"></span>
                <span id="globalDot" class="dot-core"></span>
              </span>
              <span id="globalStatusText">探测中...</span>
            </span>
          </div>
          <p class="subtitle truncate" id="hostLabel">实时探针与用量控制台</p>
        </div>
      </div>

      <div class="controls-row">
        <div class="segmented-track" id="serviceSeg" role="tablist" aria-label="服务筛选">
          <div class="segmented-thumb" id="serviceThumb"></div>
          <button class="segmented-btn active" role="tab" aria-selected="true" data-val="all">全部服务</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="notes_web">Notes & Web</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="github">GitHub</button>
        </div>

        <div class="segmented-track" id="rangeSeg" role="tablist" aria-label="时间范围">
          <div class="segmented-thumb" id="rangeThumb"></div>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="1h">1H</button>
          <button class="segmented-btn active" role="tab" aria-selected="true" data-val="24h">24H</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="7d">7D</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="30d">30D</button>
        </div>

        <button id="themeBtn" class="btn-pill spring-fast" title="切换浅色/深色主题">主题</button>
      </div>
    </div>
  </header>

  <main class="container">

    <!-- Section 1: Probe Nodes -->
    <section class="grid-3 stagger-in" style="animation-delay: 40ms;">
      <div class="apple-card">
        <div class="card-head">
          <div style="min-width:0;">
            <h2 class="card-title truncate">Personal Notes Web</h2>
            <div class="muted mono truncate" style="font-size:12px;margin-top:2px;" id="probeNotesSub">127.0.0.1:8101 · --</div>
          </div>
          <span id="probeNotesBadge" class="badge badge-neutral">-- ms</span>
        </div>
        <div class="probe-meta">
          <div><div class="muted">运行时长</div><div class="probe-val num" id="probeNotesUp">--</div></div>
          <div><div class="muted">缓存命中</div><div class="probe-val num" id="probeNotesCache">--</div></div>
          <div><div class="muted">交互会话</div><div class="probe-val num" id="probeNotesInteract">--</div></div>
        </div>
      </div>

      <div class="apple-card">
        <div class="card-head">
          <div style="min-width:0;">
            <h2 class="card-title truncate">GitHub Personal</h2>
            <div class="muted mono truncate" style="font-size:12px;margin-top:2px;" id="probeGhSub">127.0.0.1:8102 · --</div>
          </div>
          <span id="probeGhBadge" class="badge badge-neutral">-- ms</span>
        </div>
        <div class="probe-meta">
          <div><div class="muted">运行时长</div><div class="probe-val num" id="probeGhUp">--</div></div>
          <div><div class="muted">Core 配额</div><div class="probe-val num" id="probeGhCore">--</div></div>
          <div><div class="muted">Search 配额</div><div class="probe-val num" id="probeGhSearch">--</div></div>
        </div>
      </div>

      <div class="apple-card">
        <div class="card-head">
          <div style="min-width:0;">
            <h2 class="card-title truncate">SiYuan Share 后端</h2>
            <div class="muted mono truncate" style="font-size:12px;margin-top:2px;">127.0.0.1:8081 · 实时 RPC 探测</div>
          </div>
          <span id="probeSyBadge" class="badge badge-neutral">--</span>
        </div>
        <div class="probe-meta">
          <div><div class="muted">连通状态</div><div class="probe-val" id="probeSyState">--</div></div>
          <div><div class="muted">公开笔记本</div><div class="probe-val num" id="probeSyShares">--</div></div>
          <div><div class="muted">内部鉴权</div><div class="probe-val" id="probeSyAuth">--</div></div>
        </div>
      </div>
    </section>

    <!-- Section 2: Hero KPIs -->
    <section class="grid-kpi stagger-in" style="animation-delay: 100ms;">
      <div class="apple-card">
        <div class="card-head">
          <span class="muted" style="font-size:12px;font-weight:500;">工具调用次数</span>
          <span id="kpiRateBadge" class="badge badge-info num">0 /min</span>
        </div>
        <div class="kpi-val num" id="kpiCalls">0</div>
        <div class="kpi-foot">
          <span>成功率 <strong class="num" id="kpiSuccess">100%</strong></span>
          <span>今日正常</span>
        </div>
      </div>

      <div class="apple-card">
        <div class="card-head">
          <span class="muted" style="font-size:12px;font-weight:500;">Firecrawl Credits</span>
          <span id="kpiSavedBadge" class="badge badge-warn num">省 0</span>
        </div>
        <div class="kpi-val num" id="kpiCredits">0</div>
        <div class="kpi-foot">
          <span id="kpiFcAccounts">剩余账号</span>
          <strong class="num" id="kpiFcRemaining">--</strong>
        </div>
      </div>

      <div class="apple-card">
        <div class="card-head">
          <span class="muted" style="font-size:12px;font-weight:500;">估算 I/O Tokens</span>
          <span id="kpiTokenAvg" class="badge badge-ok num">~0 /次</span>
        </div>
        <div class="kpi-val num" id="kpiTokens">0</div>
        <div class="kpi-foot">
          <span id="kpiTokenSplit" class="num">输入 0 · 输出 0</span>
        </div>
      </div>

      <div class="apple-card">
        <div class="card-head">
          <span class="muted" style="font-size:12px;font-weight:500;">响应延迟 (P95)</span>
          <span id="kpiP50Badge" class="badge badge-info num">P50 0ms</span>
        </div>
        <div class="kpi-val num" id="kpiP95">0ms</div>
        <div class="kpi-foot">
          <span>缓存命中 <strong class="num" id="kpiCacheHits">0 次</strong></span>
          <strong class="num" id="kpiCacheRate">0%</strong>
        </div>
      </div>
    </section>

    <!-- Section 3: Timeline Chart + Top Tools -->
    <section class="grid-12 stagger-in" style="animation-delay: 160ms;">
      <div class="apple-card-static col-8">
        <div class="card-head" style="flex-wrap:wrap;">
          <div>
            <h2 class="card-title">时间轴趋势与速率</h2>
            <p class="muted" style="margin:2px 0 0;font-size:12px;" id="chartSubtitle">过去 24 小时 · 本地时间</p>
          </div>
          <div class="segmented-track" id="metricSeg" role="tablist" aria-label="趋势指标">
            <div class="segmented-thumb" id="metricThumb"></div>
            <button class="segmented-btn active" role="tab" aria-selected="true" data-val="calls">调用次数</button>
            <button class="segmented-btn" role="tab" aria-selected="false" data-val="tokens">估算 Tokens</button>
            <button class="segmented-btn" role="tab" aria-selected="false" data-val="credits">Credits</button>
          </div>
        </div>

        <div class="chart-box" id="chartContainer">
          <canvas id="trendCanvas"></canvas>
          <div id="chartTooltip" class="chart-tooltip">
            <div style="font-weight:600;margin-bottom:4px;" id="ttTime">--:--</div>
            <div class="num" id="ttBody"></div>
          </div>
        </div>

        <div style="padding-top:14px;margin-top:14px;border-top:1px solid var(--border);">
          <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;font-size:12px;margin-bottom:8px;">
            <span class="muted" style="font-weight:500;">Token & 调用归属分布 (Notes / Firecrawl / GitHub)</span>
            <span class="muted num" id="domainSummary">Firecrawl 0% · GitHub 0% · Notes 0%</span>
          </div>
          <div class="domain-bar">
            <div id="barFc" class="spring-smooth" style="width:0%;background:var(--chart-2);"></div>
            <div id="barGh" class="spring-smooth" style="width:0%;background:var(--chart-1);"></div>
            <div id="barNotes" class="spring-smooth" style="width:0%;background:var(--chart-3);"></div>
          </div>
          <div class="domain-legend">
            <span><span class="legend-dot" style="background:var(--chart-2);"></span>Firecrawl Web</span>
            <span><span class="legend-dot" style="background:var(--chart-1);"></span>GitHub Personal</span>
            <span><span class="legend-dot" style="background:var(--chart-3);"></span>SiYuan Notes</span>
          </div>
        </div>
      </div>

      <div class="apple-card-static col-4" style="display:flex;flex-direction:column;justify-content:space-between;gap:14px;">
        <div>
          <div class="card-head" style="margin-bottom:12px;">
            <h2 class="card-title">热门工具分布</h2>
            <span class="muted" style="font-size:12px;">含 BM25 展开</span>
          </div>
          <div id="toolList" style="display:flex;flex-direction:column;gap:12px;"></div>
        </div>
        <div style="padding-top:12px;border-top:1px solid var(--border);display:flex;justify-content:space-between;font-size:12px;">
          <span class="muted">BM25 隐藏工具触发占比</span>
          <strong class="num" id="bm25Share">0%</strong>
        </div>
      </div>
    </section>

    <!-- Section 4: Key Pool + GitHub & Cache Overview -->
    <section class="grid-12 stagger-in" style="animation-delay: 220ms;">
      <div class="apple-card-static col-6" style="display:flex;flex-direction:column;gap:14px;">
        <div class="card-head">
          <div>
            <h2 class="card-title">Firecrawl 多账号 Key 池</h2>
            <p class="muted" style="margin:2px 0 0;font-size:12px;">5 分钟缓存探测 · 自动切号状态实时可见</p>
          </div>
          <button id="refreshQuotaBtn" class="btn-pill spring-fast" style="padding:4px 11px;">刷新余额</button>
        </div>
        <div id="fcSlotsWrap" style="display:flex;flex-direction:column;gap:10px;"></div>
      </div>

      <div class="apple-card-static col-6" style="display:flex;flex-direction:column;justify-content:space-between;gap:14px;">
        <div style="display:flex;flex-direction:column;gap:12px;">
          <div class="card-head">
            <div>
              <h2 class="card-title">GitHub 配额与缓存概览</h2>
              <p class="muted" style="margin:2px 0 0;font-size:12px;">API 速率剩余与本地缓存零额度节省情况</p>
            </div>
            <button id="refreshQuotaBtn2" class="btn-pill spring-fast" style="padding:4px 11px;">刷新状态</button>
          </div>

          <div style="padding:12px;border-radius:16px;border:1px solid var(--card-border);background:color-mix(in srgb, var(--fg) 3%, transparent);">
            <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:7px;">
              <span style="font-weight:600;">GitHub Core API (每小时)</span>
              <span class="num" style="font-weight:600;" id="ghCoreText">-- / --</span>
            </div>
            <div class="progress-track"><div id="ghCoreBar" class="progress-fill" style="width:0%;background:var(--chart-1);"></div></div>
          </div>

          <div style="padding:12px;border-radius:16px;border:1px solid var(--card-border);background:color-mix(in srgb, var(--fg) 3%, transparent);">
            <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:7px;">
              <span style="font-weight:600;">GitHub Search API (每分钟)</span>
              <span class="num" style="font-weight:600;" id="ghSearchText">-- / --</span>
            </div>
            <div class="progress-track"><div id="ghSearchBar" class="progress-fill" style="width:0%;background:var(--chart-3);"></div></div>
          </div>
        </div>

        <div class="cache-summary-grid">
          <div>
            <div class="muted">本地缓存条目</div>
            <div class="probe-val num" id="cacheEntries">--</div>
          </div>
          <div>
            <div class="muted">累计省下 Credits</div>
            <div class="probe-val num" id="cacheSavedTotal">--</div>
          </div>
          <div>
            <div class="muted">今日已用 Credits</div>
            <div class="probe-val num" id="todayCreditsUsed">--</div>
          </div>
        </div>
      </div>
    </section>

    <!-- Section 5: Live Activity Log -->
    <section class="apple-card-static stagger-in" style="animation-delay: 280ms;">
      <div class="card-head" style="flex-wrap:wrap;">
        <div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <h2 class="card-title">实时活动日志</h2>
            <button id="liveToggleBtn" class="btn-pill spring-fast" style="padding:2px 10px;font-size:12px;">
              <span id="liveDot" style="width:7px;height:7px;border-radius:999px;background:var(--success);display:inline-block;"></span>
              <span id="liveLabel">Live 3s</span>
            </button>
            <button id="pendingLogsBtn" class="badge badge-info spring-fast" style="display:none;border:0;cursor:pointer;padding:3px 10px;">
              有新动态 · 点击查看
            </button>
          </div>
          <p class="muted" style="margin:3px 0 0;font-size:12px;">首屏展示最新 20 条（DOM 上限 100 条），支持后端全量搜索与分页加载</p>
        </div>

        <div class="log-toolbar">
          <div class="segmented-track" id="logFilterSeg" role="tablist" aria-label="日志筛选">
            <div class="segmented-thumb" id="logFilterThumb"></div>
            <button class="segmented-btn active" role="tab" aria-selected="true" data-val="all">全部</button>
            <button class="segmented-btn" role="tab" aria-selected="false" data-val="call">工具调用</button>
            <button class="segmented-btn" role="tab" aria-selected="false" data-val="error">异常</button>
          </div>
          <input id="logSearch" class="search-input" type="search" aria-label="搜索活动日志" placeholder="搜索工具名 / IP / 参数..." />
        </div>
      </div>

      <div id="logList" class="log-list"></div>

      <div id="logFooter" style="margin-top:12px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;font-size:12px;">
        <span class="muted num" id="logCountInfo">已加载 0 条</span>
        <button id="loadMoreBtn" class="btn-pill spring-fast" style="display:none;">加载更早记录</button>
      </div>
    </section>

  </main>

  <div id="toast" class="toast-pill" role="status" aria-live="polite">
    <span id="toastDot" style="width:8px;height:8px;border-radius:999px;background:var(--success);"></span>
    <span id="toastMsg">操作成功</span>
  </div>

  <script>
    const state = {
      service: 'all',
      range: '24h',
      metric: 'calls',
      logFilter: 'all',
      logQuery: '',
      live: true,
      overview: null,
      hoverIdx: -1,
      logs: [],
      expandedIds: new Set(),
      latestId: 0,
      nextBeforeId: null,
      hasMore: false,
      totalMatching: 0,
      pendingLogs: [],
      searchTimer: null
    };

    const DOM_LOG_CAP = 100;

    const savedTheme = localStorage.getItem('mcp_dash_theme');
    if (savedTheme === 'light' || savedTheme === 'dark') {
      document.documentElement.setAttribute('data-theme', savedTheme);
    }
    document.getElementById('themeBtn').addEventListener('click', () => {
      const cur = document.documentElement.getAttribute('data-theme');
      const isDark = cur === 'dark' || (!cur && window.matchMedia('(prefers-color-scheme: dark)').matches);
      const next = isDark ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('mcp_dash_theme', next);
      drawChart();
    });

    function getCssVar(name) {
      return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#888';
    }

    function esc(str) {
      return String(str ?? '').replace(/[&<>"']/g, s => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[s]));
    }

    function fmtCompact(n) {
      const num = Number(n || 0);
      if (num >= 1000000) return (num / 1000000).toFixed(2) + 'M';
      if (num >= 10000) return (num / 1000).toFixed(1) + 'K';
      if (num >= 1000) return Math.round(num).toLocaleString();
      return String(Math.round(num));
    }

    function fmtUptime(sec) {
      const s = Math.max(0, Number(sec || 0));
      const d = Math.floor(s / 86400);
      const h = Math.floor((s % 86400) / 3600);
      const m = Math.floor((s % 3600) / 60);
      if (d > 0) return `${d}d ${h}h`;
      if (h > 0) return `${h}h ${m}m`;
      return `${m}m ${s % 60}s`;
    }

    function pad2(n) { return String(n).padStart(2, '0'); }

    function fmtLocalBucket(tsSec, rangeKey) {
      const d = new Date(tsSec * 1000);
      if (rangeKey === '1h' || rangeKey === '24h') {
        return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
      }
      return `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())}`;
    }

    function fmtLocalClock(tsSec) {
      const d = new Date(tsSec * 1000);
      return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    }

    function fmtLocalEventTime(tsSec) {
      const d = new Date(tsSec * 1000);
      return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    }

    function animateValue(el, toNum, formatter) {
      const fromNum = parseFloat(el.dataset.num || '0');
      el.dataset.num = String(toNum);
      if (fromNum === toNum) { el.textContent = formatter(toNum); return; }
      const start = performance.now();
      const duration = 380;
      function step(now) {
        const t = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - t, 4);
        el.textContent = formatter(fromNum + (toNum - fromNum) * eased);
        if (t < 1) requestAnimationFrame(step);
        else el.textContent = formatter(toNum);
      }
      requestAnimationFrame(step);
    }

    let toastTimer = null;
    function showToast(msg, tone = 'success') {
      const toast = document.getElementById('toast');
      const dot = document.getElementById('toastDot');
      document.getElementById('toastMsg').textContent = msg;
      dot.style.background = tone === 'error' ? 'var(--error)' : tone === 'warning' ? 'var(--warning)' : 'var(--success)';
      toast.classList.add('show');
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => toast.classList.remove('show'), 3200);
    }

    function initSegmented(trackId, thumbId, onChange) {
      const track = document.getElementById(trackId);
      const thumb = document.getElementById(thumbId);
      const btns = Array.from(track.querySelectorAll('.segmented-btn'));

      function pos(btn, instant = false) {
        if (!btn) return;
        if (instant) thumb.style.transition = 'none';
        thumb.style.width = btn.offsetWidth + 'px';
        thumb.style.transform = `translateX(${btn.offsetLeft - 3}px)`;
        if (instant) {
          thumb.getBoundingClientRect();
          thumb.style.transition = '';
        }
      }

      btns.forEach(btn => {
        btn.addEventListener('click', () => {
          btns.forEach(b => {
            b.classList.remove('active');
            b.setAttribute('aria-selected', 'false');
          });
          btn.classList.add('active');
          btn.setAttribute('aria-selected', 'true');
          pos(btn);
          onChange(btn.dataset.val);
        });
      });

      const syncActive = () => pos(btns.find(b => b.classList.contains('active')) || btns[0], true);
      requestAnimationFrame(syncActive);
      window.addEventListener('resize', syncActive);
      window.addEventListener('orientationchange', () => setTimeout(syncActive, 60));
      if (typeof ResizeObserver !== 'undefined') {
        const ro = new ResizeObserver(syncActive);
        ro.observe(track);
      }
    }

    async function loadOverview(refreshQuota = false) {
      try {
        const url = `./api/overview?range=${encodeURIComponent(state.range)}&service=${encodeURIComponent(state.service)}${refreshQuota ? '&refresh_quota=1' : ''}`;
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        renderOverview(data);
        if (refreshQuota) showToast('已刷新服务探针与实时配额', 'success');
      } catch (err) {
        if (refreshQuota) showToast('刷新失败: ' + err.message, 'error');
      }
    }

    function renderOverview(data) {
      state.overview = data;
      const probedAt = data.probed_at ? `最后探测 ${fmtLocalClock(data.probed_at)}` : '实时探针与用量控制台';
      document.getElementById('hostLabel').textContent = `${data.host || ''} · ${probedAt}`;

      const probes = data.probes || {};
      const anyOffline = !probes.notes_web?.online || !probes.github?.online;
      const dot = document.getElementById('globalDot');
      const pulse = document.getElementById('globalPulse');
      const statusText = document.getElementById('globalStatusText');
      const tone = anyOffline ? 'var(--warning)' : 'var(--success)';
      dot.style.background = tone;
      pulse.style.background = tone;
      statusText.textContent = anyOffline ? '部分节点离线' : 'All Systems Operational';

      const notes = probes.notes_web || {};
      const nd = notes.diagnostics || {};
      const nMode = notes.probe_mode === 'public' ? '公网全链路' : '本机 MCP';
      const nTools = notes.tools_count ? `${notes.tools_count} 工具` : 'MCP';
      document.getElementById('probeNotesSub').textContent = `${nMode} · ${nTools} · ${nd.git_commit || '--'}`;
      const nb = document.getElementById('probeNotesBadge');
      nb.textContent = notes.online ? `${notes.latency_ms} ms` : '离线';
      nb.title = notes.error || '完整 TCP+TLS+MCP 握手往返耗时';
      nb.className = `badge ${notes.online ? 'badge-ok' : 'badge-err'}`;
      document.getElementById('probeNotesUp').textContent = notes.online ? fmtUptime(nd.uptime_seconds) : '--';
      document.getElementById('probeNotesCache').textContent = notes.online ? `${Math.round((nd.cache_hit_rate || 0) * 100)}%` : '--';
      document.getElementById('probeNotesInteract').textContent = notes.online ? `${nd.active_interact_sessions || 0} 活跃` : '--';

      const gh = probes.github || {};
      const rl = gh.rate_limits || {};
      const gMode = gh.probe_mode === 'public' ? '公网全链路' : '本机 MCP';
      const gTools = gh.tools_count ? `${gh.tools_count} 工具` : 'MCP';
      document.getElementById('probeGhSub').textContent = `${gMode} · ${gTools} · ${gh.git_commit || '--'}`;
      const gb = document.getElementById('probeGhBadge');
      gb.textContent = gh.online ? `${gh.latency_ms} ms` : '离线';
      gb.title = gh.error || '完整 TCP+TLS+MCP 握手往返耗时';
      gb.className = `badge ${gh.online ? 'badge-ok' : 'badge-err'}`;
      document.getElementById('probeGhUp').textContent = gh.online ? fmtUptime(gh.uptime_seconds) : '--';
      document.getElementById('probeGhCore').textContent = rl.core ? `${rl.core.remaining ?? '--'} / ${rl.core.limit ?? '--'}` : '--';
      document.getElementById('probeGhSearch').textContent = rl.search ? `${rl.search.remaining ?? '--'} / ${rl.search.limit ?? '--'}` : '--';

      const sy = probes.siyuan || {};
      const sb = document.getElementById('probeSyBadge');
      if (!sy.configured) {
        sb.textContent = '未配置';
        sb.className = 'badge badge-neutral';
        document.getElementById('probeSyState').textContent = '未接入';
        document.getElementById('probeSyShares').textContent = '--';
        document.getElementById('probeSyAuth').textContent = '--';
      } else {
        sb.textContent = sy.ok ? `${sy.latency_ms} ms` : '异常';
        sb.className = `badge ${sy.ok ? 'badge-ok' : 'badge-err'}`;
        document.getElementById('probeSyState').textContent = sy.ok ? '健康' : '不可达';
        document.getElementById('probeSyShares').textContent = sy.ok ? `${sy.share_count ?? 0} 本` : '--';
        document.getElementById('probeSyAuth').textContent = '已隔离';
      }

      const ov = data.overview || {};
      const kpis = ov.kpis || {};
      const fc = data.firecrawl_pool || {};

      animateValue(document.getElementById('kpiCalls'), kpis.calls || 0, v => Math.round(v).toLocaleString());
      animateValue(document.getElementById('kpiCredits'), kpis.credits_used || 0, v => String(Math.round(v * 100) / 100));
      animateValue(document.getElementById('kpiTokens'), kpis.est_total_tokens || 0, fmtCompact);
      animateValue(document.getElementById('kpiP95'), kpis.p95_ms || 0, v => `${Math.round(v)}ms`);

      document.getElementById('kpiRateBadge').textContent = `${kpis.rpm ?? 0} /min`;
      document.getElementById('kpiSuccess').textContent = `${kpis.success_rate ?? 100}%`;
      document.getElementById('kpiSavedBadge').textContent = `省 ${kpis.est_credits_saved ?? 0}`;
      document.getElementById('kpiFcAccounts').textContent = `${fc.total_accounts || 0} 账号剩余`;
      document.getElementById('kpiFcRemaining').textContent = fc.configured ? `${fc.total_remaining_credits ?? '--'} cr` : '未配置';
      document.getElementById('kpiTokenAvg').textContent = `~${fmtCompact(kpis.avg_tokens_per_call || 0)} /次`;
      document.getElementById('kpiTokenSplit').textContent = `输入 ${fmtCompact(kpis.est_input_tokens || 0)} · 输出 ${fmtCompact(kpis.est_output_tokens || 0)}`;
      document.getElementById('kpiP50Badge').textContent = `P50 ${Math.round(kpis.p50_ms || 0)}ms`;
      document.getElementById('kpiCacheHits').textContent = `${kpis.cache_hits || 0} 次`;
      document.getElementById('kpiCacheRate').textContent = `${kpis.cache_rate ?? 0}%`;
      document.getElementById('bm25Share').textContent = `${kpis.bm25_share ?? 0}%`;

      // GitHub & Cache Overview card
      const coreRem = rl.core?.remaining ?? null;
      const coreLim = rl.core?.limit ?? 5000;
      document.getElementById('ghCoreText').textContent = coreRem !== null ? `${coreRem.toLocaleString()} / ${coreLim.toLocaleString()}` : '--';
      document.getElementById('ghCoreBar').style.width = coreRem !== null && coreLim > 0 ? `${Math.round((coreRem / coreLim) * 100)}%` : '0%';

      const searchRem = rl.search?.remaining ?? null;
      const searchLim = rl.search?.limit ?? 30;
      document.getElementById('ghSearchText').textContent = searchRem !== null ? `${searchRem} / ${searchLim}` : '--';
      document.getElementById('ghSearchBar').style.width = searchRem !== null && searchLim > 0 ? `${Math.round((searchRem / searchLim) * 100)}%` : '0%';

      document.getElementById('cacheEntries').textContent = notes.online ? `${nd.cache_entries ?? 0} 条` : '--';
      document.getElementById('cacheSavedTotal').textContent = notes.online ? `${nd.estimated_credits_saved ?? 0} cr` : '--';
      document.getElementById('todayCreditsUsed').textContent = notes.online ? `${nd.today_credits_used ?? 0} cr` : '--';

      // Domains
      const dom = ov.domains || {};
      const fcP = dom.firecrawl_pct || 0;
      const ghP = dom.github_pct || 0;
      const ntP = dom.notes_pct || 0;
      document.getElementById('barFc').style.width = fcP + '%';
      document.getElementById('barGh').style.width = ghP + '%';
      document.getElementById('barNotes').style.width = ntP + '%';
      document.getElementById('domainSummary').textContent = `Firecrawl ${fcP}% · GitHub ${ghP}% · Notes ${ntP}%`;

      // Top tools
      const tools = ov.top_tools || [];
      const toolEl = document.getElementById('toolList');
      if (!tools.length) {
        toolEl.innerHTML = `<div class="muted" style="padding:24px 0;text-align:center;font-size:12px;">当前时间窗口暂无工具调用记录</div>`;
      } else {
        const maxC = Math.max(...tools.map(t => t.calls), 1);
        toolEl.innerHTML = tools.map(t => {
          const pct = Math.round((t.calls / maxC) * 100);
          const col = t.domain === 'github' ? 'var(--chart-1)' : t.domain === 'notes' ? 'var(--chart-3)' : 'var(--chart-2)';
          return `
            <div>
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:12px;margin-bottom:5px;">
                <div style="display:flex;align-items:center;gap:6px;min-width:0;">
                  <span class="mono truncate" style="font-weight:500;">${esc(t.name)}</span>
                  ${t.is_bm25 ? '<span class="badge badge-neutral" style="padding:0 6px;">BM25</span>' : ''}
                </div>
                <span class="num muted" style="flex-shrink:0;"><strong style="color:var(--fg);">${t.calls}</strong> 次 · ~${fmtCompact(t.est_tokens)}</span>
              </div>
              <div class="progress-track"><div class="progress-fill" style="width:${pct}%;background:${col};"></div></div>
            </div>
          `;
        }).join('');
      }

      // Firecrawl slots
      const slotsEl = document.getElementById('fcSlotsWrap');
      const accounts = fc.accounts || [];
      if (!accounts.length) {
        slotsEl.innerHTML = `<div class="muted" style="padding:24px 0;text-align:center;font-size:12px;">尚未探测到 Firecrawl Key 池配置或 Notes 服务离线</div>`;
      } else {
        slotsEl.innerHTML = accounts.map(acc => {
          const rem = typeof acc.remaining_credits === 'number' ? acc.remaining_credits : null;
          const plan = typeof acc.plan_credits === 'number' && acc.plan_credits > 0 ? acc.plan_credits : 500;
          const pct = rem !== null ? Math.max(0, Math.min(100, Math.round((rem / plan) * 100))) : 0;
          const badgeCls = acc.is_active ? 'badge-ok' : acc.status === 'active' ? 'badge-info' : 'badge-err';
          const statusLbl = acc.is_active ? '当前活跃' : acc.status === 'active' ? '热备就绪' : esc(acc.status);
          const barCol = acc.is_active ? 'var(--success)' : acc.status === 'active' ? 'var(--chart-1)' : 'var(--error)';
          return `
            <div style="padding:12px;border-radius:16px;border:1px solid var(--card-border);background:color-mix(in srgb, var(--fg) 3%, transparent);">
              <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;font-size:12px;margin-bottom:7px;">
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                  <span style="font-weight:600;">Slot #${acc.slot}</span>
                  <span class="mono muted">${esc(acc.key_hint)}</span>
                  <span class="badge ${badgeCls}">${statusLbl}</span>
                </div>
                <span class="num" style="font-weight:600;">${rem !== null ? `${rem} cr` : esc(acc.error || '--')}</span>
              </div>
              <div class="progress-track"><div class="progress-fill" style="width:${pct}%;background:${barCol};"></div></div>
            </div>
          `;
        }).join('');
      }

      const rangeNames = { '1h': '过去 1 小时', '24h': '过去 24 小时', '7d': '过去 7 天', '30d': '过去 30 天' };
      document.getElementById('chartSubtitle').textContent = `${rangeNames[state.range] || '过去 24 小时'} · 本地时间 · 悬停或触控查看数值`;
      drawChart();
    }

    function getChartPad(width) {
      return {
        top: 16,
        right: width < 480 ? 10 : 16,
        bottom: 26,
        left: width < 480 ? 38 : 46,
      };
    }

    function getChartLabels(series) {
      if (series?.timestamps && series.timestamps.length) {
        return series.timestamps.map(ts => fmtLocalBucket(ts, state.range));
      }
      return series?.labels && series.labels.length ? series.labels : ['--'];
    }

    function drawChart() {
      const canvas = document.getElementById('trendCanvas');
      const container = document.getElementById('chartContainer');
      const rect = container.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.floor(rect.width * dpr);
      canvas.height = Math.floor(rect.height * dpr);
      const ctx = canvas.getContext('2d');
      ctx.scale(dpr, dpr);

      const W = rect.width;
      const H = rect.height;
      const pad = getChartPad(W);
      const plotW = W - pad.left - pad.right;
      const plotH = H - pad.top - pad.bottom;

      const series = state.overview?.overview?.series || { labels: ['--'], calls: [0], tokens: [0], credits: [0] };
      const labels = getChartLabels(series);
      const data = series[state.metric] && series[state.metric].length ? series[state.metric] : [0];
      const maxVal = Math.max(...data, 1) * 1.15;

      const accent = state.metric === 'calls' ? getCssVar('--chart-1')
                   : state.metric === 'tokens' ? getCssVar('--chart-3')
                   : getCssVar('--chart-2');
      const borderCol = getCssVar('--border');
      const mutedCol = getCssVar('--muted');
      const cardCol = getCssVar('--card-solid');

      ctx.clearRect(0, 0, W, H);
      ctx.font = '12px -apple-system, BlinkMacSystemFont, sans-serif';
      ctx.fillStyle = mutedCol;
      ctx.strokeStyle = borderCol;
      ctx.lineWidth = 1;

      const steps = 4;
      for (let i = 0; i <= steps; i++) {
        const y = pad.top + (plotH / steps) * i;
        ctx.beginPath();
        ctx.setLineDash(i === steps ? [] : [3, 4]);
        ctx.moveTo(pad.left, y);
        ctx.lineTo(W - pad.right, y);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        ctx.fillText(fmtCompact(maxVal * (1 - i / steps)), pad.left - 8, y);
      }

      const pts = data.map((v, i) => ({
        x: pad.left + (labels.length > 1 ? (plotW * i) / (labels.length - 1) : plotW / 2),
        y: pad.top + plotH - (v / maxVal) * plotH,
        v
      }));

      function traceSpline() {
        ctx.beginPath();
        ctx.moveTo(pts[0].x, pts[0].y);
        for (let i = 0; i < pts.length - 1; i++) {
          const p0 = pts[i], p1 = pts[i + 1];
          const cx = (p0.x + p1.x) / 2;
          ctx.bezierCurveTo(cx, p0.y, cx, p1.y, p1.x, p1.y);
        }
      }

      traceSpline();
      ctx.lineTo(pts[pts.length - 1].x, pad.top + plotH);
      ctx.lineTo(pts[0].x, pad.top + plotH);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
      grad.addColorStop(0, accent);
      grad.addColorStop(1, 'transparent');
      ctx.save();
      ctx.globalAlpha = 0.22;
      ctx.fillStyle = grad;
      ctx.fill();
      ctx.restore();

      traceSpline();
      ctx.strokeStyle = accent;
      ctx.lineWidth = 2.5;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.stroke();

      ctx.fillStyle = mutedCol;
      ctx.textBaseline = 'top';
      const maxLabels = W < 420 ? 4 : W < 640 ? 5 : 10;
      const skip = Math.max(1, Math.ceil(labels.length / maxLabels));
      labels.forEach((lbl, i) => {
        if (i % skip !== 0 && i !== labels.length - 1) return;
        if (i === 0) ctx.textAlign = 'left';
        else if (i === labels.length - 1) ctx.textAlign = 'right';
        else ctx.textAlign = 'center';
        ctx.fillText(lbl, pts[i].x, pad.top + plotH + 8);
      });

      if (state.hoverIdx >= 0 && state.hoverIdx < pts.length) {
        const p = pts[state.hoverIdx];
        ctx.beginPath();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = mutedCol;
        ctx.lineWidth = 1;
        ctx.moveTo(p.x, pad.top);
        ctx.lineTo(p.x, pad.top + plotH);
        ctx.stroke();
        ctx.setLineDash([]);

        ctx.beginPath();
        ctx.arc(p.x, p.y, 8, 0, Math.PI * 2);
        ctx.save(); ctx.globalAlpha = 0.2; ctx.fillStyle = accent; ctx.fill(); ctx.restore();

        ctx.beginPath();
        ctx.arc(p.x, p.y, 4.5, 0, Math.PI * 2);
        ctx.fillStyle = cardCol; ctx.fill();
        ctx.lineWidth = 2.5; ctx.strokeStyle = accent; ctx.stroke();
      }
    }

    const chartContainer = document.getElementById('chartContainer');
    const tooltip = document.getElementById('chartTooltip');

    function updateChartScrub(clientX) {
      const series = state.overview?.overview?.series;
      const labels = getChartLabels(series);
      if (!series || !labels.length) return;
      const rect = chartContainer.getBoundingClientRect();
      const pad = getChartPad(rect.width);
      const plotW = Math.max(1, rect.width - pad.left - pad.right);
      const x = clientX - rect.left;
      const ratio = Math.max(0, Math.min(1, (x - pad.left) / plotW));
      const idx = Math.round(ratio * (labels.length - 1));
      if (idx !== state.hoverIdx) { state.hoverIdx = idx; drawChart(); }
      document.getElementById('ttTime').textContent = labels[idx];
      document.getElementById('ttBody').innerHTML = `
        <div style="display:flex;justify-content:space-between;gap:14px;"><span class="muted">调用次数</span><strong>${(series.calls[idx] || 0).toLocaleString()}</strong></div>
        <div style="display:flex;justify-content:space-between;gap:14px;"><span class="muted">估算 Tokens</span><strong>${fmtCompact(series.tokens[idx] || 0)}</strong></div>
        <div style="display:flex;justify-content:space-between;gap:14px;"><span class="muted">Credits</span><strong>${series.credits[idx] || 0} cr</strong></div>
      `;
      const tipWidth = tooltip.offsetWidth || 168;
      const preferLeft = x > rect.width * 0.56;
      const rawLeft = preferLeft ? x - tipWidth - 12 : x + 12;
      tooltip.style.left = Math.max(8, Math.min(rect.width - tipWidth - 8, rawLeft)) + 'px';
      tooltip.style.opacity = '1';
    }

    function clearChartScrub() {
      state.hoverIdx = -1;
      tooltip.style.opacity = '0';
      drawChart();
    }

    chartContainer.addEventListener('mousemove', (e) => updateChartScrub(e.clientX));
    chartContainer.addEventListener('mouseleave', clearChartScrub);
    chartContainer.addEventListener('touchstart', (e) => {
      if (e.touches && e.touches.length) updateChartScrub(e.touches[0].clientX);
    }, { passive: true });
    chartContainer.addEventListener('touchmove', (e) => {
      if (e.touches && e.touches.length) updateChartScrub(e.touches[0].clientX);
    }, { passive: true });
    chartContainer.addEventListener('touchend', clearChartScrub);
    chartContainer.addEventListener('touchcancel', clearChartScrub);

    async function loadLogsInitial() {
      state.pendingLogs = [];
      updatePendingBtn();
      try {
        const url = `./api/logs?limit=20&service=${encodeURIComponent(state.service)}&filter=${encodeURIComponent(state.logFilter)}&q=${encodeURIComponent(state.logQuery)}`;
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) return;
        const data = await res.json();
        state.logs = data.items || [];
        state.latestId = data.latest_id || (state.logs[0]?.id || 0);
        state.nextBeforeId = data.next_before_id || null;
        state.hasMore = Boolean(data.has_more);
        state.totalMatching = data.total_matching || 0;
        renderLogs();
      } catch (_) {}
    }

    async function loadOlderLogs() {
      if (!state.nextBeforeId) return;
      try {
        const url = `./api/logs?limit=30&before_id=${state.nextBeforeId}&service=${encodeURIComponent(state.service)}&filter=${encodeURIComponent(state.logFilter)}&q=${encodeURIComponent(state.logQuery)}`;
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) return;
        const data = await res.json();
        const older = data.items || [];
        const existingIds = new Set(state.logs.map(x => x.id));
        for (const item of older) {
          if (!existingIds.has(item.id)) state.logs.push(item);
        }
        state.nextBeforeId = data.next_before_id || null;
        state.hasMore = Boolean(data.has_more);
        state.totalMatching = data.total_matching || state.totalMatching;
        renderLogs();
      } catch (_) {}
    }

    async function pollNewLogs() {
      if (!state.live || document.visibilityState !== 'visible') return;
      try {
        const url = `./api/logs?limit=50&after_id=${state.latestId}&service=${encodeURIComponent(state.service)}&filter=${encodeURIComponent(state.logFilter)}&q=${encodeURIComponent(state.logQuery)}`;
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) return;
        const data = await res.json();
        if (data.latest_id && data.latest_id > state.latestId) {
          state.latestId = data.latest_id;
        }
        const incoming = data.items || [];
        if (!incoming.length) return;

        if (state.expandedIds.size > 0 || window.scrollY > 900) {
          const existing = new Set([...state.logs, ...state.pendingLogs].map(x => x.id));
          for (const item of incoming) {
            if (!existing.has(item.id)) state.pendingLogs.unshift(item);
          }
          updatePendingBtn();
        } else {
          prependLogs(incoming);
        }
      } catch (_) {}
    }

    function prependLogs(incoming) {
      const existing = new Set(state.logs.map(x => x.id));
      const fresh = incoming.filter(x => !existing.has(x.id));
      if (!fresh.length) return;
      state.logs = [...fresh, ...state.logs].slice(0, DOM_LOG_CAP);
      state.totalMatching += fresh.length;
      renderLogs(new Set(fresh.map(x => x.id)));
    }

    function updatePendingBtn() {
      const btn = document.getElementById('pendingLogsBtn');
      if (state.pendingLogs.length > 0) {
        btn.style.display = 'inline-flex';
        btn.textContent = `有 ${state.pendingLogs.length} 条新动态 · 点击加载`;
      } else {
        btn.style.display = 'none';
      }
    }

    document.getElementById('pendingLogsBtn').addEventListener('click', () => {
      const queued = state.pendingLogs.splice(0);
      updatePendingBtn();
      prependLogs(queued);
    });

    function renderLogs(flashIds = new Set()) {
      const listEl = document.getElementById('logList');
      const loadMoreBtn = document.getElementById('loadMoreBtn');
      const infoEl = document.getElementById('logCountInfo');

      infoEl.textContent = `已加载 ${state.logs.length} 条 · 匹配总计 ${state.totalMatching} 条`;
      loadMoreBtn.style.display = state.hasMore ? 'inline-flex' : 'none';

      if (!state.logs.length) {
        listEl.innerHTML = `<div class="muted" style="padding:32px 0;text-align:center;font-size:12px;">当前筛选条件下暂无活动日志</div>`;
        return;
      }

      listEl.innerHTML = state.logs.map(ev => {
        const isErr = ev.status !== 'ok';
        const badgeCls = isErr ? 'badge-err' : 'badge-ok';
        const badgeTxt = isErr ? '异常' : '成功';
        const label = ev.tool_name || ev.rpc_method;
        const expanded = state.expandedIds.has(ev.id) ? 'expanded' : '';
        const flashCls = flashIds.has(ev.id) ? 'new-flash' : '';
        const svcLabel = ev.service === 'notes_web' ? 'Notes & Web' : ev.service === 'github' ? 'GitHub' : ev.service;
        const localTime = ev.ts ? fmtLocalEventTime(ev.ts) : ev.time;

        return `
          <div class="log-item ${flashCls}">
            <button class="log-row" data-id="${ev.id}" aria-expanded="${state.expandedIds.has(ev.id) ? 'true' : 'false'}">
              <div class="log-left">
                <span class="badge ${badgeCls}">${badgeTxt}</span>
                <span class="mono truncate" style="font-weight:600;">${esc(label)}</span>
                ${ev.cache_hit ? '<span class="badge badge-info">Cached</span>' : ''}
                ${ev.is_bm25 ? '<span class="badge badge-neutral">BM25</span>' : ''}
              </div>
              <div class="log-right num">
                <span>${esc(svcLabel)}</span>
                <span>~${fmtCompact(ev.est_total_tokens)} tok</span>
                <span>${ev.firecrawl_credits ? ev.firecrawl_credits + ' cr' : '0 cr'}</span>
                <span>${Math.round(ev.latency_ms)}ms</span>
                <span class="mono log-time">${esc(localTime)}</span>
              </div>
            </button>
            <div class="log-detail ${expanded}" id="detail-${ev.id}">
              <div class="log-detail-inner">
                <div class="log-drawer">
                  <div style="display:flex;flex-wrap:wrap;gap:14px;" class="muted">
                    <span>方法: <strong class="mono" style="color:var(--fg);">${esc(ev.rpc_method)}</strong></span>
                    <span>HTTP: <strong class="mono" style="color:var(--fg);">${ev.http_status}</strong></span>
                    <span>Token: <strong class="num" style="color:var(--fg);">输入 ${ev.est_input_tokens} / 输出 ${ev.est_output_tokens}</strong></span>
                    <span>IP: <strong class="mono" style="color:var(--fg);">${esc(ev.client_ip || 'N/A')}</strong></span>
                    <span>客户端: <strong style="color:var(--fg);">${esc((ev.client_name + ' ' + ev.client_version).trim() || ev.user_agent || 'N/A')}</strong></span>
                  </div>
                  ${ev.args_preview ? `<div class="mono muted" style="word-break:break-all;">参数: ${esc(ev.args_preview)}</div>` : ''}
                  ${ev.error_summary ? `<div class="mono" style="color:var(--error);word-break:break-all;">错误: ${esc(ev.error_summary)}</div>` : ''}
                </div>
              </div>
            </div>
          </div>
        `;
      }).join('');

      listEl.querySelectorAll('.log-row').forEach(btn => {
        btn.addEventListener('click', () => {
          const id = Number(btn.dataset.id);
          const el = document.getElementById(`detail-${id}`);
          if (state.expandedIds.has(id)) {
            state.expandedIds.delete(id);
            el.classList.remove('expanded');
            btn.setAttribute('aria-expanded', 'false');
          } else {
            state.expandedIds.add(id);
            el.classList.add('expanded');
            btn.setAttribute('aria-expanded', 'true');
          }
        });
      });
    }

    document.getElementById('loadMoreBtn').addEventListener('click', loadOlderLogs);

    document.getElementById('liveToggleBtn').addEventListener('click', () => {
      state.live = !state.live;
      document.getElementById('liveDot').style.background = state.live ? 'var(--success)' : 'var(--muted)';
      document.getElementById('liveLabel').textContent = state.live ? 'Live 3s' : '已暂停';
      if (state.live) pollNewLogs();
    });

    document.getElementById('refreshQuotaBtn').addEventListener('click', () => loadOverview(true));
    document.getElementById('refreshQuotaBtn2').addEventListener('click', () => loadOverview(true));

    initSegmented('serviceSeg', 'serviceThumb', (val) => { state.service = val; loadOverview(); loadLogsInitial(); });
    initSegmented('rangeSeg', 'rangeThumb', (val) => { state.range = val; loadOverview(); });
    initSegmented('metricSeg', 'metricThumb', (val) => { state.metric = val; drawChart(); });
    initSegmented('logFilterSeg', 'logFilterThumb', (val) => { state.logFilter = val; loadLogsInitial(); });

    document.getElementById('logSearch').addEventListener('input', (e) => {
      state.logQuery = e.target.value;
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => loadLogsInitial(), 240);
    });

    window.addEventListener('resize', drawChart);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        loadOverview();
        if (state.live) pollNewLogs();
      }
    });

    loadOverview();
    loadLogsInitial();
    setInterval(pollNewLogs, 3000);
    setInterval(() => {
      if (document.visibilityState === 'visible') loadOverview();
    }, 20000);
  </script>
</body>
</html>
"""


async def page_index(_request: Request) -> HTMLResponse:
    return HTMLResponse(DASHBOARD_HTML)


def create_http_app() -> Starlette:
    routes = [
        Route("/", page_index, methods=["GET"]),
        Route("/healthz", api_healthz, methods=["GET"]),
        Route("/api/overview", api_overview, methods=["GET"]),
        Route("/api/logs", api_logs, methods=["GET"]),
    ]
    return Starlette(
        routes=routes,
        middleware=[Middleware(_SecurityHeadersMiddleware)],
    )


if __name__ == "__main__":
    uvicorn.run(create_http_app(), host="127.0.0.1", port=8103)
