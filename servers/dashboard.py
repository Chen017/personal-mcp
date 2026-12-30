from __future__ import annotations

import asyncio
import ipaddress
import math
import os
import re
import struct
import time
import zlib
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Any

import httpx
import uvicorn
from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from common.guard import extract_json_objects_from_response, get_dashboard_probe_token
from common.mcp_runtime import LoopClientPool
from common.telemetry import get_telemetry_store

load_dotenv()

_test_probe_transports: dict[str, httpx.AsyncBaseTransport | None] = {
    "notes_web": None,
    "github": None,
    "travel": None,
}
_test_mcp_probe_transports: dict[str, httpx.AsyncBaseTransport | None] = {
    "notes_web": None,
    "github": None,
    "travel": None,
}
_probe_clients = LoopClientPool()
_PROBE_TTL_SECONDS = 8.0
_probe_snapshot_cache: tuple[float, str, dict[str, Any]] | None = None
_probe_in_flight: dict[str, asyncio.Task[dict[str, Any]]] = {}
_HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def set_test_probe_transports(
    *,
    notes_web: httpx.AsyncBaseTransport | None = None,
    github: httpx.AsyncBaseTransport | None = None,
    travel: httpx.AsyncBaseTransport | None = None,
    notes_web_mcp: httpx.AsyncBaseTransport | None = None,
    github_mcp: httpx.AsyncBaseTransport | None = None,
    travel_mcp: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Test hook to inject mock transports for internal and MCP handshake probes."""
    global _probe_snapshot_cache
    _test_probe_transports["notes_web"] = notes_web
    _test_probe_transports["github"] = github
    _test_probe_transports["travel"] = travel
    _test_mcp_probe_transports["notes_web"] = notes_web_mcp
    _test_mcp_probe_transports["github"] = github_mcp
    _test_mcp_probe_transports["travel"] = travel_mcp
    _probe_clients.clear()
    _probe_snapshot_cache = None
    _probe_in_flight.clear()


def _notes_status_url() -> str:
    return os.getenv("NOTES_INTERNAL_STATUS_URL", "http://127.0.0.1:8101/internal/status").strip()


def _github_status_url() -> str:
    return os.getenv("GITHUB_INTERNAL_STATUS_URL", "http://127.0.0.1:8102/internal/status").strip()


def _travel_status_url() -> str:
    return os.getenv("TRAVEL_INTERNAL_STATUS_URL", "http://127.0.0.1:8104/internal/status").strip()


def _get_probe_client(name: str) -> httpx.AsyncClient:
    transport = _test_probe_transports.get(name)
    return _probe_clients.get_or_create(
        name,
        id(transport),
        lambda: httpx.AsyncClient(timeout=2.5, transport=transport),
    )


async def _close_probe_clients() -> None:
    await _probe_clients.aclose()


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
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'none'; "
            "form-action 'none'"
        )
        if "/api/" in request.url.path:
            response.headers["Cache-Control"] = "no-store"
        return response


async def api_healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "service": "dashboard"})


def _extract_valid_public_host(raw_host: str) -> tuple[str, str]:
    cleaned = raw_host.strip().lower()
    if not cleaned or any(ch in cleaned for ch in ("/", "\\", "@", "?", "#", " ", "\t", "\r", "\n", "[", "]")):
        return "", ""
    host_only = cleaned
    if ":" in cleaned:
        host_part, port_part = cleaned.rsplit(":", 1)
        if not port_part.isdigit():
            return "", ""
        port_num = int(port_part)
        if not (1 <= port_num <= 65535):
            return "", ""
        host_only = host_part
    host_only = host_only.rstrip(".")
    if not host_only or host_only in {"localhost", "testserver"} or host_only.endswith((".localhost", ".local")):
        return "", ""
    try:
        ipaddress.ip_address(host_only)
        return "", ""
    except ValueError:
        pass
    if not _HOSTNAME_RE.match(host_only):
        return "", ""
    return cleaned, host_only


def _is_allowed_public_host(host_only: str) -> bool:
    explicit_hosts = {h.strip().lower() for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()}
    if explicit_hosts:
        return host_only in explicit_hosts

    for env_key, fallback in (("NOTES_SITE_DOMAIN", "notes.example.com"), ("BLOG_SITE_DOMAIN", "blog.example.com")):
        dom = (os.getenv(env_key, fallback) or fallback).strip().lower().rstrip(".")
        if not dom:
            continue
        if host_only == dom:
            return True
        labels = dom.split(".")
        parent = dom.split(".", 1)[1] if len(labels) >= 3 else dom
        if host_only == parent or host_only.endswith(f".{parent}"):
            return True
    return False


def _resolve_mcp_probe_target(service_name: str, request: Request) -> tuple[str, str]:
    service_targets = {
        "notes_web": ("SECRET_PATH_NOTES", 8101),
        "github": ("SECRET_PATH_GITHUB", 8102),
        "travel": ("SECRET_PATH_TRAVEL", 8104),
    }
    secret_env, local_port = service_targets.get(service_name, ("SECRET_PATH_GITHUB", 8102))
    secret_path = os.getenv(secret_env, "").strip().strip("/")
    explicit_base = os.getenv("MCP_PUBLIC_BASE_URL", "").strip().rstrip("/")

    if secret_path and not secret_path.startswith("replace_with_"):
        if explicit_base:
            return f"{explicit_base}/{secret_path}/mcp", "public"
        raw_host = request.headers.get("host") or ""
        host_header, host_only = _extract_valid_public_host(raw_host)
        if host_only and _is_allowed_public_host(host_only):
            return f"https://{host_header}/{secret_path}/mcp", "public"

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


def _has_test_transports() -> bool:
    return any(_test_probe_transports.values()) or any(_test_mcp_probe_transports.values())


async def _run_probes(request: Request, *, refresh_quota: bool = False) -> dict[str, Any]:
    notes_mcp_url, notes_mode = _resolve_mcp_probe_target("notes_web", request)
    gh_mcp_url, gh_mode = _resolve_mcp_probe_target("github", request)
    travel_mcp_url, travel_mode = _resolve_mcp_probe_target("travel", request)

    (
        notes_mcp_probe,
        gh_mcp_probe,
        travel_mcp_probe,
        notes_probe,
        gh_probe,
        travel_probe,
    ) = await asyncio.gather(
        _probe_mcp_endpoint("notes_web", notes_mcp_url, notes_mode),
        _probe_mcp_endpoint("github", gh_mcp_url, gh_mode),
        _probe_mcp_endpoint("travel", travel_mcp_url, travel_mode),
        _probe_service("notes_web", _notes_status_url(), refresh=refresh_quota),
        _probe_service("github", _github_status_url(), refresh=refresh_quota),
        _probe_service("travel", _travel_status_url(), refresh=refresh_quota),
    )

    siyuan = (
        notes_probe.get("siyuan") if isinstance(notes_probe.get("siyuan"), dict) else {"configured": False, "ok": False}
    )
    firecrawl_pool = (
        notes_probe.get("firecrawl_pool")
        if isinstance(notes_probe.get("firecrawl_pool"), dict)
        else {"configured": False, "total_accounts": 0, "total_remaining_credits": 0, "accounts": []}
    )
    raw_keenable = notes_probe.get("keenable")
    if not isinstance(raw_keenable, dict):
        diag_obj = notes_probe.get("diagnostics")
        raw_keenable = diag_obj.get("keenable") if isinstance(diag_obj, dict) else None
    keenable_info = (
        raw_keenable
        if isinstance(raw_keenable, dict)
        else {"enabled": False, "auth_mode": "disabled", "status": "disabled"}
    )
    serpapi_account = (
        travel_probe.get("serpapi_account")
        if isinstance(travel_probe.get("serpapi_account"), dict)
        else {"configured": False, "ok": False}
    )

    return {
        "probed_at": time.time(),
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
            "travel": {
                "online": bool(travel_mcp_probe.get("online")),
                "latency_ms": travel_mcp_probe.get("latency_ms"),
                "probe_mode": travel_mcp_probe.get("mode", "local"),
                "tools_count": travel_mcp_probe.get("tools_count", 0),
                "uptime_seconds": travel_probe.get("uptime_seconds", 0),
                "git_commit": travel_probe.get("git_commit", "unknown"),
                "cache": travel_probe.get("cache") or {},
                "serpapi_account": serpapi_account,
                "error": travel_mcp_probe.get("error") or travel_probe.get("error", ""),
            },
            "siyuan": siyuan,
        },
        "firecrawl_pool": firecrawl_pool,
        "keenable": keenable_info,
    }


async def _collect_probes(request: Request, *, refresh_quota: bool = False) -> dict[str, Any]:
    global _probe_snapshot_cache
    bypass_cache = refresh_quota or _has_test_transports()
    cache_key = (
        f"{_resolve_mcp_probe_target('notes_web', request)[0]}|"
        f"{_resolve_mcp_probe_target('github', request)[0]}|"
        f"{_resolve_mcp_probe_target('travel', request)[0]}"
    )
    now_mono = time.monotonic()

    if not bypass_cache and _probe_snapshot_cache is not None:
        cached_at, cached_key, cached_payload = _probe_snapshot_cache
        if cached_key == cache_key and (now_mono - cached_at) < _PROBE_TTL_SECONDS:
            return cached_payload

    flight_key = f"{cache_key}|refresh={refresh_quota}"
    existing = _probe_in_flight.get(flight_key)
    if existing is not None and not _has_test_transports():
        return await asyncio.shield(existing)

    task = asyncio.create_task(_run_probes(request, refresh_quota=refresh_quota))
    if not _has_test_transports():
        _probe_in_flight[flight_key] = task

        def _cleanup(done: asyncio.Task[dict[str, Any]]) -> None:
            if _probe_in_flight.get(flight_key) is done:
                _probe_in_flight.pop(flight_key, None)

        task.add_done_callback(_cleanup)

    result = await asyncio.shield(task)
    if not _has_test_transports():
        _probe_snapshot_cache = (time.monotonic(), cache_key, result)
    return result


async def api_probes(request: Request) -> JSONResponse:
    refresh_quota = request.query_params.get("refresh", "") in {"1", "true", "yes"} or (
        request.query_params.get("refresh_quota", "") in {"1", "true", "yes"}
    )
    store = get_telemetry_store()
    probe_data, keenable_routing = await asyncio.gather(
        _collect_probes(request, refresh_quota=refresh_quota),
        asyncio.to_thread(store.get_keenable_routing_stats),
    )
    return JSONResponse(
        {
            "ok": True,
            "host": request.headers.get("host", "localhost"),
            "keenable_routing": keenable_routing,
            **probe_data,
        }
    )


async def api_overview(request: Request) -> JSONResponse:
    range_key = request.query_params.get("range", "24h").strip()
    service = request.query_params.get("service", "all").strip()
    refresh_quota = request.query_params.get("refresh_quota", "") in {"1", "true", "yes"}
    include_probes = request.query_params.get("include_probes", "1").strip().lower() not in {"0", "false", "no"}

    store = get_telemetry_store()
    if include_probes:
        overview, probe_data, keenable_routing = await asyncio.gather(
            asyncio.to_thread(store.get_overview, range_key=range_key, service=service),
            _collect_probes(request, refresh_quota=refresh_quota),
            asyncio.to_thread(store.get_keenable_routing_stats),
        )
        return JSONResponse(
            {
                "ok": True,
                "host": request.headers.get("host", "localhost"),
                "overview": overview,
                "keenable_routing": keenable_routing,
                **probe_data,
            }
        )

    overview, keenable_routing = await asyncio.gather(
        asyncio.to_thread(store.get_overview, range_key=range_key, service=service),
        asyncio.to_thread(store.get_keenable_routing_stats),
    )
    return JSONResponse(
        {
            "ok": True,
            "host": request.headers.get("host", "localhost"),
            "overview": overview,
            "keenable_routing": keenable_routing,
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
    data = await asyncio.to_thread(
        store.get_logs,
        limit=limit,
        before_id=before_id,
        after_id=after_id,
        service=service,
        filter_kind=filter_kind,
        query=query,
        include_total=(after_id is None),
    )
    return JSONResponse({"ok": True, **data})


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="color-scheme" content="light dark" />
  <meta name="theme-color" content="#f5f5f7" media="(prefers-color-scheme: light)" />
  <meta name="theme-color" content="#000000" media="(prefers-color-scheme: dark)" />
  <meta name="referrer" content="no-referrer" />
  <meta name="robots" content="noindex,nofollow" />
  <title>Personal MCP · Probe & Analytics</title>
  <link rel="icon" type="image/svg+xml" href="./icon-light.svg" media="(prefers-color-scheme: light)" />
  <link rel="icon" type="image/svg+xml" href="./icon-dark.svg" media="(prefers-color-scheme: dark)" />
  <link id="faviconAdaptive" rel="icon" type="image/svg+xml" sizes="any" href="./favicon.svg" />
  <link id="appleTouchIcon" rel="apple-touch-icon" sizes="180x180" href="./apple-touch-icon.png" />
  <style>
    :root {
      --bg: #f5f5f7;
      --card: #ffffff;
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
      :root {
        --bg: #000000;
        --card: #1c1c1e;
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
      width: 36px; height: 36px; border-radius: 12px; overflow: hidden;
      display: flex; align-items: center; justify-content: center;
      border: 1px solid var(--card-border); background: var(--card-solid);
      box-shadow: 0 1px 2px rgba(0,0,0,0.05); flex-shrink: 0;
    }
    .title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .title-row h1 { margin: 0; font-size: 18px; font-weight: 600; letter-spacing: -0.02em; }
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
      padding: 5px 12px; font-size: 13px; font-weight: 500;
      border-radius: 9999px; color: var(--muted);
      cursor: pointer; white-space: nowrap; font-family: inherit;
      transition: color 0.22s ease;
    }
    .segmented-btn.active { color: var(--fg); font-weight: 600; }

    .btn-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 13px; border-radius: 999px; font-size: 13px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card-solid); color: var(--fg);
      cursor: pointer; font-family: inherit;
    }
    .btn-pill:active { transform: scale(0.96); }
    .btn-pill:disabled { opacity: 0.55; cursor: wait; transform: none; }

    .tool-row-btn {
      width: 100%; border: 0; background: transparent; color: inherit; padding: 4px 6px;
      margin: -4px -6px; border-radius: 10px; cursor: pointer; text-align: left;
      font-family: inherit; font-size: 13px; transition: background-color 0.18s ease;
    }
    .tool-row-btn:active { background: color-mix(in srgb, var(--fg) 7%, transparent); }

    main.container {
      padding-top: 24px;
      padding-bottom: calc(48px + env(safe-area-inset-bottom, 0px));
      display: flex;
      flex-direction: column;
      gap: 18px;
    }

    .grid-probes { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
    @media (min-width: 1024px) { .grid-probes { grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; } }
    .probe-card { padding: 12px 14px; border-radius: 16px; }
    .probe-card .card-head { align-items: center; gap: 8px; }
    .probe-card .card-title { font-size: 14px; }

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
    .card-title { margin: 0; font-size: 15px; font-weight: 600; }
    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 500; white-space: nowrap;
    }
    .badge-ok { background: color-mix(in srgb, var(--success) 15%, transparent); color: var(--success); }
    .badge-warn { background: color-mix(in srgb, var(--warning) 16%, transparent); color: var(--warning); }
    .badge-err { background: color-mix(in srgb, var(--error) 16%, transparent); color: var(--error); }
    .badge-info { background: color-mix(in srgb, var(--primary) 14%, transparent); color: var(--primary); }
    .badge-neutral { border: 1px solid var(--border); color: var(--muted); }

    .probe-meta {
      display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px;
      padding-top: 12px; margin-top: 12px; border-top: 1px solid var(--border); font-size: 12px;
    }
    .probe-meta > div { min-width: 0; }
    .probe-val { font-weight: 600; margin-top: 2px; overflow-wrap: break-word; }

    .kpi-val { font-size: 28px; font-weight: 600; margin: 10px 0 8px; line-height: 1.1; }
    @media (min-width: 640px) { .kpi-val { font-size: 32px; } }
    .kpi-foot { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px; font-size: 12px; color: var(--muted); }
    .kpi-foot strong { color: var(--fg); }
    .kpi-split {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px;
      margin: 10px 0 8px;
    }
    .kpi-split-col { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
    .kpi-split-col + .kpi-split-col { padding-left: 10px; border-left: 1px solid var(--border); }
    .kpi-split-val { font-size: 24px; font-weight: 600; line-height: 1.15; letter-spacing: -0.02em; }
    @media (min-width: 640px) { .kpi-split-val { font-size: 28px; } }
    .kpi-split-unit { font-size: 12px; font-weight: 500; color: var(--muted); }
    .quota-head {
      display: flex; justify-content: space-between; align-items: center;
      gap: 8px; font-size: 13px; margin-bottom: 7px;
    }
    .quota-title { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; min-width: 0; }
    .quota-title .legend-dot { margin-right: 0; flex-shrink: 0; }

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
    .quota-card {
      padding: 12px; border-radius: 16px; border: 1px solid var(--card-border);
      background: color-mix(in srgb, var(--fg) 3%, transparent);
    }
    .quota-chip { display: inline-flex; align-items: center; gap: 3px; white-space: nowrap; }
    .quota-sub {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 4px 10px; margin-top: 6px; font-size: 12px; color: var(--muted);
    }
    .fc-slot-list {
      display: flex; flex-direction: column; gap: 8px;
      margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--border);
    }
    .fc-slot-item { display: flex; flex-direction: column; gap: 3px; }
    .fc-slot-item + .fc-slot-item { padding-top: 8px; border-top: 1px dashed var(--border); }
    .fc-slot-head {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 6px 8px; font-size: 12px;
    }
    .fc-slot-item .quota-sub { margin-top: 0; }
    .quota-toggle-btn {
      display: inline-flex; align-items: center; gap: 4px;
      border: 0; background: transparent; color: inherit; cursor: pointer; font-family: inherit;
      padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600;
      transition: background-color 0.16s ease, opacity 0.16s ease, transform 0.16s ease;
    }
    .quota-toggle-btn.badge-neutral {
      border: 1px solid var(--border);
      background: color-mix(in srgb, var(--fg) 6%, transparent);
      color: var(--muted);
    }
    .quota-toggle-btn:hover { opacity: 0.85; }
    .quota-toggle-btn:active { transform: scale(0.97); }
    .quota-caret { font-size: 10px; line-height: 1; opacity: 0.75; }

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
      font-family: inherit; font-size: 13px; transition: background-color 0.18s ease;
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
      .btn-pill:hover:not(:disabled) { border-color: color-mix(in srgb, var(--fg) 25%, var(--border)); }
      .apple-card:hover {
        transform: translateY(-2px);
        border-color: color-mix(in srgb, var(--fg) 18%, var(--card-border));
        box-shadow: var(--shadow-hover);
      }
      .tool-row-btn:hover, .log-row:hover { background: color-mix(in srgb, var(--fg) 5%, transparent); }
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
      .title-row h1 { font-size: 16px; white-space: nowrap; }
      .status-pill { padding: 2px 8px; gap: 5px; white-space: nowrap; }
      .controls-row { width: 100%; gap: 8px; }
      #serviceSeg { width: 100%; display: flex; }
      #serviceSeg .segmented-btn { flex: 1; text-align: center; padding: 7px 8px; }
      #rangeSeg { flex: 1; display: flex; }
      #rangeSeg .segmented-btn { flex: 1; text-align: center; padding: 7px 6px; }
      #manualRefreshBtn { flex-shrink: 0; min-height: 36px; padding: 6px 14px; }

      main.container { padding-top: 16px; padding-bottom: calc(36px + env(safe-area-inset-bottom, 0px)); gap: 12px; }
      .grid-probes, .grid-kpi, .grid-12 { gap: 10px; }
      .apple-card, .apple-card-static { padding: 14px; border-radius: 16px; }
      .probe-card { padding: 10px 12px; border-radius: 14px; }
      .grid-kpi .card-head { flex-wrap: wrap; align-items: center; gap: 4px 6px; }
      .kpi-val { font-size: 24px; margin: 8px 0 6px; }
      .kpi-split-val { font-size: 22px; }
      .kpi-foot { gap: 4px 8px; line-height: 1.35; }
      .probe-meta { gap: 6px; padding-top: 10px; margin-top: 10px; }

      .chart-box { height: 210px; }
      #metricSeg, #logFilterSeg { width: 100%; display: flex; }
      #metricSeg .segmented-btn, #logFilterSeg .segmented-btn { flex: 1; text-align: center; padding: 7px 8px; }
      #refreshQuotaBtn { min-height: 34px; flex-shrink: 0; }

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
    .tool-row-btn:focus-visible,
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
          <svg width="100%" height="100%" viewBox="6 6 52 52" fill="none" aria-hidden="true">
            <defs>
              <linearGradient id="brandWash" x1="0" y1="20" x2="0" y2="42" gradientUnits="userSpaceOnUse">
                <stop offset="0%" style="stop-color:var(--primary);stop-opacity:0.24" />
                <stop offset="100%" style="stop-color:var(--primary);stop-opacity:0" />
              </linearGradient>
            </defs>
            <path d="M 15 39 L 23 20 L 32 32 L 41 20 L 49 39 L 49 42 L 15 42 Z" fill="url(#brandWash)" />
            <path d="M 15 39 L 23 20 L 32 32 L 41 20 L 49 39" stroke="var(--fg)" stroke-width="5" stroke-linecap="round" stroke-linejoin="round" />
            <circle cx="49.5" cy="14.5" r="5.5" fill="var(--success)" opacity="0.24" />
            <circle cx="49.5" cy="14.5" r="3" fill="var(--success)" />
            <rect x="15" y="47.5" width="10" height="3.5" rx="1.75" fill="var(--chart-2)" />
            <rect x="27" y="47.5" width="10" height="3.5" rx="1.75" fill="var(--chart-1)" />
            <rect x="39" y="47.5" width="10" height="3.5" rx="1.75" fill="var(--chart-3)" />
          </svg>
        </div>
        <div style="min-width:0;">
          <div class="title-row">
            <h1>Personal MCP</h1>
            <span id="globalStatusDot" class="dot-wrap" title="Probing services…">
              <span id="globalPulse" class="dot-pulse"></span>
              <span id="globalDot" class="dot-core"></span>
            </span>
          </div>
          <p class="subtitle truncate" id="hostLabel">Last probe --</p>
        </div>
      </div>

      <div class="controls-row">
        <div class="segmented-track" id="serviceSeg" role="tablist" aria-label="Filter by service">
          <div class="segmented-thumb" id="serviceThumb"></div>
          <button class="segmented-btn active" role="tab" aria-selected="true" data-val="all">All</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="notes_web">Notes &amp; Web</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="github">GitHub</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="travel">Travel</button>
        </div>

        <div class="segmented-track" id="rangeSeg" role="tablist" aria-label="Time range">
          <div class="segmented-thumb" id="rangeThumb"></div>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="1h">1H</button>
          <button class="segmented-btn active" role="tab" aria-selected="true" data-val="24h">24H</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="7d">7D</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="30d">30D</button>
        </div>

        <button id="manualRefreshBtn" class="btn-pill spring-fast" title="Refresh probes and metrics">Refresh</button>
      </div>
    </div>
  </header>

  <main class="container">

    <!-- Section 1: Probe Nodes -->
    <section class="grid-probes stagger-in" style="animation-delay: 40ms;">
      <div class="apple-card probe-card">
        <div class="card-head">
          <h2 class="card-title truncate">Notes &amp; Web</h2>
          <span id="probeNotesBadge" class="badge badge-neutral">-- ms</span>
        </div>
      </div>

      <div class="apple-card probe-card">
        <div class="card-head">
          <h2 class="card-title truncate">GitHub</h2>
          <span id="probeGhBadge" class="badge badge-neutral">-- ms</span>
        </div>
      </div>

      <div class="apple-card probe-card">
        <div class="card-head">
          <h2 class="card-title truncate">Travel</h2>
          <span id="probeTravelBadge" class="badge badge-neutral">-- ms</span>
        </div>
      </div>

      <div class="apple-card probe-card">
        <div class="card-head">
          <h2 class="card-title truncate">SiYuan Share</h2>
          <span id="probeSyBadge" class="badge badge-neutral">--</span>
        </div>
      </div>
    </section>

    <!-- Section 2: Hero KPIs -->
    <section class="grid-kpi stagger-in" style="animation-delay: 100ms;">
      <div class="apple-card">
        <div class="card-head">
          <span class="muted" style="font-size:12px;font-weight:500;">Tool Calls</span>
          <span id="kpiRateBadge" class="badge badge-info num">0 /min</span>
        </div>
        <div class="kpi-val num" id="kpiCalls">0</div>
        <div class="kpi-foot">
          <span>Success <strong class="num" id="kpiSuccess">100%</strong></span>
          <span class="num" id="kpiHealthNote">Healthy</span>
        </div>
      </div>

      <div class="apple-card">
        <div class="card-head">
          <span class="muted" style="font-size:12px;font-weight:500;">Billed Usage</span>
          <span id="kpiSavedBadge" class="badge badge-warn num">Saved 0</span>
        </div>
        <div class="kpi-split">
          <div class="kpi-split-col">
            <span class="kpi-split-val num" id="kpiFcUsed">0</span>
            <span class="kpi-split-unit" id="kpiFcUnit">Firecrawl credits</span>
          </div>
          <div class="kpi-split-col">
            <span class="kpi-split-val num" id="kpiSerpUsed">0</span>
            <span class="kpi-split-unit" id="kpiSerpUnit">SerpApi searches</span>
          </div>
        </div>
        <div class="kpi-foot" id="kpiQuotaFoot">
          <span id="kpiFcWrap" class="quota-chip"><span class="legend-dot" style="background:var(--chart-2);margin-right:3px;"></span><strong class="num" id="kpiFcRemaining">--</strong> left</span>
          <span id="kpiSerpWrap" class="quota-chip"><span class="legend-dot" style="background:var(--chart-4);margin-right:3px;"></span><strong class="num" id="kpiSerpRemaining">--</strong> left</span>
        </div>
      </div>

      <div class="apple-card">
        <div class="card-head">
          <span class="muted" style="font-size:12px;font-weight:500;">Estimated Tokens</span>
          <span id="kpiTokenAvg" class="badge badge-ok num">~0 /call</span>
        </div>
        <div class="kpi-val num" id="kpiTokens">0</div>
        <div class="kpi-foot">
          <span id="kpiTokenSplit" class="num">In 0 · Out 0</span>
        </div>
      </div>

      <div class="apple-card">
        <div class="card-head">
          <span class="muted" style="font-size:12px;font-weight:500;">Latency (P95)</span>
          <span id="kpiP50Badge" class="badge badge-info num">P50 0 ms</span>
        </div>
        <div class="kpi-val num" id="kpiP95">0 ms</div>
        <div class="kpi-foot">
          <span>Cache hits <strong class="num" id="kpiCacheHits">0</strong></span>
          <strong class="num" id="kpiCacheRate">0%</strong>
        </div>
      </div>
    </section>

    <!-- Section 3: Timeline Chart -->
    <section class="apple-card-static stagger-in" style="animation-delay: 160ms;">
      <div class="card-head" style="flex-wrap:wrap;">
        <div>
          <h2 class="card-title">Activity Timeline</h2>
          <p class="muted" style="margin:2px 0 0;font-size:12px;" id="chartSubtitle">Last 24 hours · 15-min intervals</p>
        </div>
        <div class="segmented-track" id="metricSeg" role="tablist" aria-label="Chart metric">
          <div class="segmented-thumb" id="metricThumb"></div>
          <button class="segmented-btn active" role="tab" aria-selected="true" data-val="calls">Calls</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="tokens">Tokens</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="firecrawl_credits">Firecrawl</button>
          <button class="segmented-btn" role="tab" aria-selected="false" data-val="serpapi_credits">SerpApi</button>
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
        <div class="domain-bar">
          <div id="barFc" class="spring-smooth" style="width:0%;background:var(--chart-2);"></div>
          <div id="barGh" class="spring-smooth" style="width:0%;background:var(--chart-1);"></div>
          <div id="barNotes" class="spring-smooth" style="width:0%;background:var(--chart-3);"></div>
          <div id="barTravel" class="spring-smooth" style="width:0%;background:var(--chart-4);"></div>
        </div>
        <div class="domain-legend">
          <span><span class="legend-dot" style="background:var(--chart-2);"></span>Web Router</span>
          <span><span class="legend-dot" style="background:var(--chart-1);"></span>GitHub</span>
          <span><span class="legend-dot" style="background:var(--chart-3);"></span>SiYuan Notes</span>
          <span><span class="legend-dot" style="background:var(--chart-4);"></span>Travel</span>
        </div>
      </div>
    </section>

    <!-- Section 4: Quotas & Limits + Top Tools -->
    <section class="grid-12 stagger-in" style="animation-delay: 220ms;">
      <div class="apple-card-static col-6" style="display:flex;flex-direction:column;gap:12px;">
        <div class="card-head" style="align-items:center;">
          <h2 class="card-title">Quotas &amp; Limits</h2>
          <button id="refreshQuotaBtn" class="btn-pill spring-fast" style="padding:4px 11px;">Refresh</button>
        </div>

        <div id="keenableStatusWrap"></div>
        <div id="fcSlotsWrap"></div>

        <div class="quota-card">
          <div class="quota-head">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span class="quota-title"><span class="legend-dot" style="background:var(--chart-4);"></span>SerpApi Monthly Searches</span>
              <button type="button" id="serpKeyCount" class="quota-toggle-btn badge-neutral num" style="display:none;" aria-expanded="false" aria-controls="serpSlotsList"></button>
            </div>
            <span class="num" style="font-weight:600;" id="serpQuotaText">-- / --</span>
          </div>
          <div class="progress-track"><div id="serpQuotaBar" class="progress-fill" style="width:0%;background:var(--chart-4);"></div></div>
          <div class="quota-sub num" id="serpQuotaMeta">Resets --</div>
          <div id="serpSlotsList" class="fc-slot-list" style="display:none;"></div>
        </div>
      </div>

      <div class="apple-card-static col-6" style="display:flex;flex-direction:column;gap:14px;">
        <div>
          <div class="card-head" style="margin-bottom:12px;">
            <h2 class="card-title">Top Tools</h2>
          </div>
          <div id="toolList" style="display:flex;flex-direction:column;gap:12px;"></div>
        </div>
      </div>
    </section>

    <!-- Section 5: Activity Log -->
    <section class="apple-card-static stagger-in" style="animation-delay: 280ms;">
      <div class="card-head" style="flex-wrap:wrap;align-items:center;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <h2 class="card-title">Activity Log</h2>
          <button id="liveToggleBtn" class="btn-pill spring-fast" style="padding:2px 10px;font-size:12px;">
            <span id="liveDot" style="width:7px;height:7px;border-radius:999px;background:var(--success);display:inline-block;"></span>
            <span id="liveLabel">Live · 3s</span>
          </button>
          <button id="pendingLogsBtn" class="badge badge-info spring-fast" style="display:none;border:0;cursor:pointer;padding:3px 10px;">
            New events · Load
          </button>
        </div>

        <div class="log-toolbar">
          <div class="segmented-track" id="logFilterSeg" role="tablist" aria-label="Filter logs">
            <div class="segmented-thumb" id="logFilterThumb"></div>
            <button class="segmented-btn active" role="tab" aria-selected="true" data-val="all">All</button>
            <button class="segmented-btn" role="tab" aria-selected="false" data-val="call">Tool Calls</button>
            <button class="segmented-btn" role="tab" aria-selected="false" data-val="error">Errors</button>
          </div>
          <input id="logSearch" class="search-input" type="search" aria-label="Search activity log" placeholder="Search tool, IP, or args…" />
        </div>
      </div>

      <div id="logList" class="log-list"></div>

      <div id="logFooter" style="margin-top:12px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;font-size:12px;">
        <span class="muted num" id="logCountInfo">Showing 0 of 0 events</span>
        <button id="loadMoreBtn" class="btn-pill spring-fast" style="display:none;">Load Older</button>
      </div>
    </section>

  </main>

  <div id="toast" class="toast-pill" role="status" aria-live="polite">
    <span id="toastDot" style="width:8px;height:8px;border-radius:999px;background:var(--success);"></span>
    <span id="toastMsg">Done</span>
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
      probeData: null,
      probedAt: 0,
      hostLabel: '',
      hoverIdx: -1,
      touchPinned: false,
      logs: [],
      expandedIds: new Set(),
      quotaExpanded: { fc: false, serp: false },
      latestId: 0,
      nextBeforeId: null,
      hasMore: false,
      totalMatching: 0,
      pendingLogs: [],
      searchTimer: null
    };

    const DOM_LOG_CAP = 100;
    const reqCtrls = { overview: null, probes: null, logs: null, poll: null };
    const reqSeq = { overview: 0, probes: 0, logs: 0, poll: 0 };
    const reducedMotionMq = window.matchMedia('(prefers-reduced-motion: reduce)');
    const darkMq = window.matchMedia('(prefers-color-scheme: dark)');

    try { localStorage.removeItem('mcp_dash_theme'); } catch (_) {}

    let drawRafId = 0;
    function scheduleDrawChart() {
      if (drawRafId) return;
      drawRafId = requestAnimationFrame(() => {
        drawRafId = 0;
        drawChart();
      });
    }
    function syncThemeIcons() {
      const isDark = darkMq.matches;
      const fav = document.getElementById('faviconAdaptive');
      const apple = document.getElementById('appleTouchIcon');
      if (fav) fav.setAttribute('href', isDark ? './icon-dark.svg' : './icon-light.svg');
      if (apple) apple.setAttribute('href', isDark ? './apple-touch-icon-dark.png' : './apple-touch-icon.png');
    }
    function handleThemeChange() {
      syncThemeIcons();
      scheduleDrawChart();
    }
    syncThemeIcons();
    if (typeof darkMq.addEventListener === 'function') {
      darkMq.addEventListener('change', handleThemeChange);
    } else if (typeof darkMq.addListener === 'function') {
      darkMq.addListener(handleThemeChange);
    }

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

    function fmtLocalBucketRange(tsSec, bucketSec, rangeKey) {
      const start = new Date(tsSec * 1000);
      const step = Number(bucketSec || 0);
      if (!Number.isFinite(step) || step <= 0) return fmtLocalBucket(tsSec, rangeKey);
      const end = new Date((tsSec + step) * 1000);
      const sDate = `${pad2(start.getMonth() + 1)}/${pad2(start.getDate())}`;
      const eDate = `${pad2(end.getMonth() + 1)}/${pad2(end.getDate())}`;
      const sHm = `${pad2(start.getHours())}:${pad2(start.getMinutes())}`;
      const eHm = `${pad2(end.getHours())}:${pad2(end.getMinutes())}`;
      if (rangeKey === '1h') return `${sHm}–${eHm}`;
      if (sDate === eDate) return `${sDate} ${sHm}–${eHm}`;
      return `${sDate} ${sHm}–${eDate} ${eHm}`;
    }

    function fmtLocalClock(tsSec) {
      const d = new Date(tsSec * 1000);
      return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    }

    function fmtLocalEventTime(tsSec) {
      const d = new Date(tsSec * 1000);
      return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    }

    function fmtUnit(n, singular, plural) {
      const val = Number(n || 0);
      const txt = Number.isInteger(val) ? val.toLocaleString() : String(Math.round(val * 100) / 100);
      return `${txt} ${Math.abs(val) === 1 ? singular : plural}`;
    }

    function fmtDurationShort(sec) {
      const s = Math.max(0, Math.round(Number(sec || 0)));
      if (s < 60) return `${s}s`;
      const m = Math.floor(s / 60);
      if (m < 60) return `${m}m`;
      const h = Math.floor(m / 60);
      const remM = m % 60;
      if (h < 48) return remM > 0 ? `${h}h ${remM}m` : `${h}h`;
      const d = Math.floor(h / 24);
      const remH = h % 24;
      return remH > 0 ? `${d}d ${remH}h` : `${d}d`;
    }

    function fmtResetHint(value, kind = 'cycle') {
      if (value === null || value === undefined || value === '') return null;
      const nowMs = Date.now();
      if (kind === 'unix') {
        const ts = Number(value);
        if (!Number.isFinite(ts) || ts <= 0) return null;
        const d = new Date(ts * 1000);
        const diffSec = Math.round((d.getTime() - nowMs) / 1000);
        const clock = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
        if (diffSec <= 0) return `Resets ${clock} (soon)`;
        return `Resets ${clock} (in ${fmtDurationShort(diffSec)})`;
      }
      const raw = String(value).trim();
      const dateOnly = /^(\d{4})-(\d{2})-(\d{2})$/.exec(raw);
      if (dateOnly) {
        const y = Number(dateOnly[1]);
        const mo = Number(dateOnly[2]);
        const da = Number(dateOnly[3]);
        const target = new Date(y, mo - 1, da);
        const todayStart = new Date();
        todayStart.setHours(0, 0, 0, 0);
        const diffDays = Math.round((target.getTime() - todayStart.getTime()) / 86400000);
        const label = `${pad2(mo)}/${pad2(da)}`;
        if (diffDays <= 0) return `Resets ${label} (today)`;
        return `Resets ${label} (in ${diffDays}d)`;
      }
      const d = new Date(raw);
      if (Number.isNaN(d.getTime())) return null;
      const diffSec = Math.round((d.getTime() - nowMs) / 1000);
      const label = `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
      if (diffSec <= 0) return `Resets ${label} (soon)`;
      return `Resets ${label} (in ${fmtDurationShort(diffSec)})`;
    }

    function parseResetTimeMs(value) {
      if (value === null || value === undefined || value === '') return null;
      const raw = String(value).trim();
      const dateOnly = /^(\d{4})-(\d{2})-(\d{2})$/.exec(raw);
      if (dateOnly) {
        return new Date(Number(dateOnly[1]), Number(dateOnly[2]) - 1, Number(dateOnly[3])).getTime();
      }
      const d = new Date(raw);
      return Number.isNaN(d.getTime()) ? null : d.getTime();
    }

    function summarizePoolResets(accounts, fieldName) {
      const items = [];
      for (const acc of accounts || []) {
        const raw = acc && acc[fieldName];
        const ts = parseResetTimeMs(raw);
        const hint = fmtResetHint(raw, 'cycle');
        if (ts !== null && hint) {
          const statusLbl = acc.is_active ? 'Active' : acc.status === 'active' ? 'Standby' : String(acc.status || 'unknown');
          items.push({ slot: acc.slot, ts, hint, statusLbl, resetSource: acc.reset_source || null });
        }
      }
      items.sort((a, b) => a.ts - b.ts);
      if (!items.length) return { earliestHint: null, earliestSource: null, tooltip: '' };
      const first = items[0];
      const earliestHint = (accounts || []).length > 1
        ? first.hint.replace(/^Resets\s+/, 'Next reset ')
        : first.hint;
      const tooltip = items.map(it => `Slot #${it.slot}: ${it.hint} (${it.statusLbl})`).join('\n');
      return { earliestHint, earliestSource: first.resetSource, tooltip };
    }

    function buildPoolBadgeMeta(accounts) {
      const list = Array.isArray(accounts) ? accounts : [];
      const total = list.length;
      const healthy = list.filter(a => a && a.status === 'active').length;
      const unhealthy = total - healthy;
      if (unhealthy > 0) {
        const cls = healthy === 0 ? 'badge-err' : 'badge-warn';
        const badSummary = list
          .filter(a => a && a.status !== 'active')
          .map(a => `Slot #${a.slot} (${a.status})`)
          .join(', ');
        return { cls, label: `${healthy}/${total} active`, title: `Unhealthy keys: ${badSummary}. Click to toggle details.`, hasIssue: true };
      }
      return { cls: 'badge-neutral', label: fmtUnit(total, 'key', 'keys'), title: 'Click to toggle per-key details', hasIssue: false };
    }

    function toggleQuotaSlots(kind) {
      state.quotaExpanded[kind] = !state.quotaExpanded[kind];
      const expanded = state.quotaExpanded[kind];
      const listEl = document.getElementById(kind === 'fc' ? 'fcSlotsList' : 'serpSlotsList');
      const btnEl = document.getElementById(kind === 'fc' ? 'fcKeyCount' : 'serpKeyCount');
      if (listEl) listEl.style.display = expanded ? 'flex' : 'none';
      if (btnEl) {
        btnEl.setAttribute('aria-expanded', expanded ? 'true' : 'false');
        const caret = btnEl.querySelector('.quota-caret');
        if (caret) caret.textContent = expanded ? '▴' : '▾';
      }
    }

    function animateValue(el, toNum, formatter) {
      if (el._rafId) {
        cancelAnimationFrame(el._rafId);
        el._rafId = 0;
      }
      const fromNum = parseFloat(el.dataset.num || '0');
      el.dataset.num = String(toNum);
      if (fromNum === toNum || reducedMotionMq.matches) {
        el.textContent = formatter(toNum);
        return;
      }
      const start = performance.now();
      const duration = 380;
      function step(now) {
        const t = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - t, 4);
        el.textContent = formatter(fromNum + (toNum - fromNum) * eased);
        if (t < 1) {
          el._rafId = requestAnimationFrame(step);
        } else {
          el._rafId = 0;
          el.textContent = formatter(toNum);
        }
      }
      el._rafId = requestAnimationFrame(step);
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

      function activate(btn) {
        if (!btn) return;
        btns.forEach(b => {
          b.classList.remove('active');
          b.setAttribute('aria-selected', 'false');
        });
        btn.classList.add('active');
        btn.setAttribute('aria-selected', 'true');
        pos(btn);
        onChange(btn.dataset.val);
      }

      btns.forEach((btn, idx) => {
        btn.addEventListener('click', () => activate(btn));
        btn.addEventListener('keydown', (e) => {
          let nextIdx = -1;
          if (e.key === 'ArrowRight' || e.key === 'ArrowDown') nextIdx = (idx + 1) % btns.length;
          else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') nextIdx = (idx - 1 + btns.length) % btns.length;
          else if (e.key === 'Home') nextIdx = 0;
          else if (e.key === 'End') nextIdx = btns.length - 1;
          if (nextIdx !== -1) {
            e.preventDefault();
            btns[nextIdx].focus();
            activate(btns[nextIdx]);
          }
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

    function updateHostLabel() {
      const el = document.getElementById('hostLabel');
      if (!state.probedAt) {
        el.textContent = 'Last probe --';
        return;
      }
      const agoSec = Math.max(0, Math.round(Date.now() / 1000 - state.probedAt));
      const agoText = agoSec < 60 ? `${agoSec}s ago` : `${Math.floor(agoSec / 60)}m ago`;
      el.textContent = `Last probe ${fmtLocalClock(state.probedAt)} (${agoText})`;
    }

    function setProbeErrorState(errMsg) {
      const dot = document.getElementById('globalDot');
      const pulse = document.getElementById('globalPulse');
      const statusWrap = document.getElementById('globalStatusDot');
      dot.style.background = 'var(--error)';
      pulse.style.background = 'var(--error)';
      pulse.style.display = 'none';
      if (statusWrap) statusWrap.title = errMsg || 'Probe error';
    }

    async function loadProbes(refreshQuota = false, triggerBtn = null) {
      if (reqCtrls.probes) reqCtrls.probes.abort();
      const ctrl = new AbortController();
      reqCtrls.probes = ctrl;
      const mySeq = ++reqSeq.probes;
      const prevBtnText = triggerBtn ? triggerBtn.textContent : '';
      if (triggerBtn) {
        triggerBtn.disabled = true;
        triggerBtn.textContent = 'Refreshing…';
      }
      try {
        const url = `./api/probes${refreshQuota ? '?refresh=1' : ''}`;
        const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (mySeq !== reqSeq.probes) return;
        renderProbes(data);
        if (refreshQuota) showToast('Probes & quotas refreshed', 'success');
      } catch (err) {
        if (err && err.name === 'AbortError') return;
        setProbeErrorState(err?.message || 'Request failed');
        if (refreshQuota) showToast('Refresh failed: ' + err.message, 'error');
      } finally {
        if (triggerBtn) {
          triggerBtn.disabled = false;
          triggerBtn.textContent = prevBtnText;
        }
      }
    }

    async function loadOverview(includeProbes = false) {
      if (reqCtrls.overview) reqCtrls.overview.abort();
      const ctrl = new AbortController();
      reqCtrls.overview = ctrl;
      const mySeq = ++reqSeq.overview;
      try {
        const incParam = includeProbes ? '1' : '0';
        const url = `./api/overview?include_probes=${incParam}&range=${encodeURIComponent(state.range)}&service=${encodeURIComponent(state.service)}`;
        const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (mySeq !== reqSeq.overview) return;
        if (data.host) state.hostLabel = data.host;
        if (data.probes) {
          renderProbes(data);
        } else if (data.keenable_routing && state.probeData?.probes?.notes_web?.online) {
          const kbHitsEl = document.getElementById('keenableRoutingHits');
          if (kbHitsEl) {
            const kr = data.keenable_routing;
            kbHitsEl.textContent = `${fmtUnit(kr.keenable_search_hits || 0, 'search', 'searches')} · ${fmtUnit(kr.keenable_fetch_hits || 0, 'fetch', 'fetches')}`;
          }
        }
        renderOverview(data);
      } catch (err) {
        if (err && err.name === 'AbortError') return;
        showToast('Failed to load overview: ' + err.message, 'error');
      }
    }

    function renderProbes(data) {
      state.probeData = data;
      if (data.host) state.hostLabel = data.host;
      if (data.probed_at) state.probedAt = data.probed_at;
      updateHostLabel();

      const probes = data.probes || {};
      const sy = probes.siyuan || {};
      const syOffline = Boolean(sy.configured) && !sy.ok;
      const travel = probes.travel || {};
      const travelAcc = travel.serpapi_account || {};
      const anyOffline = !probes.notes_web?.online || !probes.github?.online || !travel.online || syOffline;
      const dot = document.getElementById('globalDot');
      const pulse = document.getElementById('globalPulse');
      const statusWrap = document.getElementById('globalStatusDot');
      const tone = anyOffline ? 'var(--warning)' : 'var(--success)';
      dot.style.background = tone;
      pulse.style.background = tone;
      pulse.style.display = anyOffline ? 'none' : 'inline-flex';
      if (statusWrap) statusWrap.title = anyOffline ? 'Some nodes offline' : 'All nodes operational';

      const notes = probes.notes_web || {};
      const nd = notes.diagnostics || {};
      const nb = document.getElementById('probeNotesBadge');
      nb.textContent = notes.online ? `${notes.latency_ms} ms` : 'Offline';
      nb.title = notes.error || 'End-to-end TCP + TLS + MCP handshake latency';
      nb.className = `badge ${notes.online ? 'badge-ok' : 'badge-err'}`;

      const gh = probes.github || {};
      const gb = document.getElementById('probeGhBadge');
      gb.textContent = gh.online ? `${gh.latency_ms} ms` : 'Offline';
      gb.title = gh.error || 'End-to-end TCP + TLS + MCP handshake latency';
      gb.className = `badge ${gh.online ? 'badge-ok' : 'badge-err'}`;

      const tb = document.getElementById('probeTravelBadge');
      if (travel.online) {
        tb.textContent = travelAcc.configured === false ? `${travel.latency_ms} ms · No Key` : `${travel.latency_ms} ms`;
        tb.title = travelAcc.configured === false ? 'Service online, but SERPAPI_API_KEY is not configured' : (travel.error || 'End-to-end TCP + TLS + MCP handshake latency');
        tb.className = `badge ${travelAcc.configured === false ? 'badge-warn' : 'badge-ok'}`;
      } else {
        tb.textContent = 'Offline';
        tb.title = travel.error || 'Service unreachable';
        tb.className = 'badge badge-err';
      }

      const sb = document.getElementById('probeSyBadge');
      if (!sy.configured) {
        sb.textContent = 'Not configured';
        sb.className = 'badge badge-neutral';
      } else {
        sb.textContent = sy.ok ? `${sy.latency_ms} ms` : 'Error';
        sb.title = sy.error || '';
        sb.className = `badge ${sy.ok ? 'badge-ok' : 'badge-err'}`;
      }

      const fc = data.firecrawl_pool || {};
      const serpLeft = typeof travelAcc.total_searches_left === 'number' ? travelAcc.total_searches_left : null;
      const serpLim = typeof travelAcc.searches_per_month === 'number' && travelAcc.searches_per_month > 0 ? travelAcc.searches_per_month : null;
      const fcRemEl = document.getElementById('kpiFcRemaining');
      const fcWrapEl = document.getElementById('kpiFcWrap');
      if (fc.configured) {
        const fcRemNum = typeof fc.total_remaining_credits === 'number' ? fc.total_remaining_credits : null;
        const fcRemTxt = fcRemNum !== null ? fcRemNum.toLocaleString() : '--';
        fcRemEl.textContent = fcRemTxt;
        fcWrapEl.title = `Firecrawl (${fmtUnit(fc.total_accounts || 0, 'key', 'keys')}): ${fcRemTxt} credits remaining`;
      } else {
        fcRemEl.textContent = 'N/A';
        fcWrapEl.title = 'Firecrawl API key not configured';
      }

      const serpRemEl = document.getElementById('kpiSerpRemaining');
      const serpWrapEl = document.getElementById('kpiSerpWrap');
      const serpAccounts = Array.isArray(travelAcc.accounts) ? travelAcc.accounts : [];
      const serpKeyCnt = typeof travelAcc.total_accounts === 'number' && travelAcc.total_accounts > 0
        ? travelAcc.total_accounts
        : serpAccounts.length;
      if (travelAcc.configured === false) {
        serpRemEl.textContent = 'N/A';
        serpWrapEl.title = 'SERPAPI_API_KEY / SERPAPI_API_KEYS not configured';
      } else if (serpLeft !== null) {
        serpRemEl.textContent = serpLeft.toLocaleString();
        const serpKeyPrefix = serpKeyCnt > 1 ? `SerpApi (${fmtUnit(serpKeyCnt, 'key', 'keys')})` : 'SerpApi monthly';
        serpWrapEl.title = serpLim !== null
          ? `${serpKeyPrefix} remaining: ${serpLeft.toLocaleString()} / ${serpLim.toLocaleString()} searches`
          : `${serpKeyPrefix} remaining: ${fmtUnit(serpLeft, 'search', 'searches')}`;
      } else {
        serpRemEl.textContent = '--';
        serpWrapEl.title = 'SerpApi quota unavailable';
      }

      const serpMetaEl = document.getElementById('serpQuotaMeta');
      const serpKeyCountEl = document.getElementById('serpKeyCount');
      const serpSlotsEl = document.getElementById('serpSlotsList');
      const serpBadge = buildPoolBadgeMeta(serpAccounts);
      const serpShowToggle = serpAccounts.length > 1 || serpBadge.hasIssue;
      if (serpKeyCountEl) {
        if (serpShowToggle) {
          const expanded = Boolean(state.quotaExpanded.serp);
          serpKeyCountEl.className = `quota-toggle-btn ${serpBadge.cls} num`;
          serpKeyCountEl.innerHTML = `${esc(serpBadge.label)} <span class="quota-caret">${expanded ? '▴' : '▾'}</span>`;
          serpKeyCountEl.title = serpBadge.title;
          serpKeyCountEl.setAttribute('aria-expanded', expanded ? 'true' : 'false');
          serpKeyCountEl.onclick = () => toggleQuotaSlots('serp');
          serpKeyCountEl.style.display = 'inline-flex';
        } else {
          serpKeyCountEl.style.display = 'none';
          serpKeyCountEl.onclick = null;
        }
      }
      if (travelAcc.configured === false) {
        document.getElementById('serpQuotaText').textContent = 'Not configured';
        document.getElementById('serpQuotaBar').style.width = '0%';
        serpMetaEl.innerHTML = '<span>SERPAPI_API_KEY / SERPAPI_API_KEYS is not configured</span>';
      } else if (serpLeft !== null && serpLim !== null) {
        document.getElementById('serpQuotaText').textContent = `${serpLeft.toLocaleString()} / ${serpLim.toLocaleString()} searches`;
        document.getElementById('serpQuotaBar').style.width = `${Math.max(0, Math.min(100, Math.round((serpLeft / serpLim) * 100)))}%`;
        const serpResetInfo = summarizePoolResets(serpAccounts, 'plan_renewal_date');
        const fallbackRenewal = fmtResetHint(travelAcc.plan_renewal_date, 'cycle');
        const baseReset = serpResetInfo.earliestHint || fallbackRenewal;
        const isManual = (serpResetInfo.earliestSource || travelAcc.reset_source) === 'configured';
        const resetTxt = baseReset
          ? `${baseReset}${isManual ? ' · Manual' : ''}`
          : 'Billing cycle reset';
        const planParts = [];
        if (travelAcc.plan_name) planParts.push(travelAcc.plan_name);
        if (serpLim !== null) {
          planParts.push(`${serpLim.toLocaleString()}/mo`);
        }
        const resetTitleAttr = serpResetInfo.tooltip ? ` title="${esc(serpResetInfo.tooltip)}"` : '';
        serpMetaEl.innerHTML = `<span${resetTitleAttr}>${esc(resetTxt)}</span>${planParts.length ? `<span>${esc(planParts.join(' · '))}</span>` : ''}`;
      } else {
        document.getElementById('serpQuotaText').textContent = '--';
        document.getElementById('serpQuotaBar').style.width = '0%';
        serpMetaEl.innerHTML = '<span>Resets --</span>';
      }
      if (serpSlotsEl) {
        if (serpShowToggle) {
          serpSlotsEl.style.display = state.quotaExpanded.serp ? 'flex' : 'none';
          serpSlotsEl.innerHTML = serpAccounts.map(acc => {
            const left = typeof acc.total_searches_left === 'number' ? acc.total_searches_left : null;
            const lim = typeof acc.searches_per_month === 'number' && acc.searches_per_month > 0 ? acc.searches_per_month : null;
            const badgeCls = acc.is_active ? 'badge-ok' : acc.status === 'active' ? 'badge-info' : 'badge-err';
            const statusLbl = acc.is_active ? 'Active' : acc.status === 'active' ? 'Standby' : esc(acc.status);
            const quotaTxt = left !== null
              ? (lim !== null ? `${left.toLocaleString()} / ${lim.toLocaleString()} searches` : fmtUnit(left, 'search', 'searches'))
              : esc(acc.error || '--');
            const slotReset = fmtResetHint(acc.plan_renewal_date, 'cycle') || (acc.plan_name ? acc.plan_name : 'Billing cycle');
            const cdSec = typeof acc.cooldown_remaining_sec === 'number' ? acc.cooldown_remaining_sec : 0;
            const cdTxt = cdSec > 0 ? `Cooldown ${fmtDurationShort(cdSec)}` : '';
            return `
              <div class="fc-slot-item">
                <div class="fc-slot-head">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span style="font-weight:600;">Slot #${acc.slot}</span>
                    <span class="mono muted">${esc(acc.key_hint)}</span>
                    <span class="badge ${badgeCls}">${statusLbl}</span>
                  </div>
                  <span class="num" style="font-weight:600;">${quotaTxt}</span>
                </div>
                <div class="quota-sub num">
                  <span>${esc(slotReset)}</span>
                  ${cdTxt ? `<span>${esc(cdTxt)}</span>` : ''}
                </div>
              </div>
            `;
          }).join('');
        } else {
          serpSlotsEl.style.display = 'none';
          serpSlotsEl.innerHTML = '';
        }
      }

      const kb = data.keenable || nd.keenable || {};
      const kbEl = document.getElementById('keenableStatusWrap');
      if (kbEl) {
        const kbCd = typeof kb.cooldown_remaining_sec === 'number' ? kb.cooldown_remaining_sec : 0;
        let kbBadge = 'badge-neutral';
        let kbLbl = 'Disabled';
        if (notes.online) {
          if (!kb.enabled || kb.auth_mode === 'disabled') {
            kbBadge = 'badge-neutral';
            kbLbl = 'Firecrawl Only';
          } else if (kb.status === 'ready') {
            kbBadge = 'badge-ok';
            kbLbl = kb.auth_mode === 'api_key' ? 'API Key Ready' : 'Public Tier';
          } else if (kb.status === 'cooldown' || ((kb.status === 'rate_limited' || kb.status === 'degraded') && kbCd > 0)) {
            kbBadge = 'badge-warn';
            kbLbl = `Cooldown ${fmtDurationShort(kbCd)}`;
          } else {
            kbBadge = 'badge-err';
            kbLbl = esc(kb.status || 'Degraded');
          }
        }
        const rs = data.keenable_routing || nd.routing_stats || {};
        const kbSearchHits = Number(rs.keenable_search_hits || 0);
        const kbFetchHits = Number(rs.keenable_fetch_hits || 0);
        const kbSub = notes.online
          ? `${fmtUnit(kbSearchHits, 'search', 'searches')} · ${fmtUnit(kbFetchHits, 'fetch', 'fetches')}`
          : 'Notes & Web offline';
        kbEl.innerHTML = `
          <div class="quota-card" style="padding:10px 12px;">
            <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;font-size:12px;">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <span class="quota-title"><span class="legend-dot" style="background:var(--chart-5);"></span>Keenable Router</span>
                <span class="badge ${kbBadge}">${kbLbl}</span>
              </div>
              <span id="keenableRoutingHits" class="muted num" title="Persisted in SQLite across restarts">${esc(kbSub)}</span>
            </div>
          </div>
        `;
      }

      const slotsEl = document.getElementById('fcSlotsWrap');
      const accounts = fc.accounts || [];
      if (!accounts.length) {
        slotsEl.innerHTML = `
          <div class="quota-card">
            <div class="quota-head">
              <span class="quota-title"><span class="legend-dot" style="background:var(--chart-2);"></span>Firecrawl Credits</span>
              <span class="num muted">${fc.configured ? '--' : 'Not configured'}</span>
            </div>
            <div class="progress-track"><div class="progress-fill" style="width:0%;background:var(--chart-2);"></div></div>
            <div class="quota-sub"><span>No Firecrawl keys detected or Notes &amp; Web is offline</span></div>
          </div>
        `;
      } else {
        let totalRem = 0;
        let hasAnyRem = false;
        let totalPlan = 0;
        let hasAnyPlan = false;
        for (const acc of accounts) {
          if (typeof acc.remaining_credits === 'number') {
            hasAnyRem = true;
            totalRem += Math.max(0, acc.remaining_credits);
          }
          if (typeof acc.plan_credits === 'number' && acc.plan_credits > 0) {
            hasAnyPlan = true;
            totalPlan += acc.plan_credits;
          }
        }
        if (typeof fc.total_remaining_credits === 'number') {
          hasAnyRem = true;
          totalRem = Math.max(0, fc.total_remaining_credits);
        }
        const effPlan = hasAnyPlan ? totalPlan : 0;
        const hasBonusCredits = hasAnyRem && effPlan > 0 && totalRem > effPlan;
        const barDenom = hasBonusCredits ? totalRem : effPlan;
        const totalPct = hasAnyRem
          ? (barDenom > 0 ? Math.max(0, Math.min(100, Math.round((totalRem / barDenom) * 100))) : (totalRem > 0 ? 100 : 0))
          : 0;
        const totalQuotaTxt = hasAnyRem
          ? (effPlan > 0 && !hasBonusCredits
              ? `${totalRem.toLocaleString()} / ${effPlan.toLocaleString()} credits`
              : fmtUnit(totalRem, 'credit', 'credits'))
          : '--';
        const fcBadge = buildPoolBadgeMeta(accounts);
        const fcShowToggle = accounts.length > 1 || fcBadge.hasIssue;
        const fcExpanded = Boolean(state.quotaExpanded.fc);
        const fcResetInfo = summarizePoolResets(accounts, 'billing_period_end');
        const fcResetTxt = fcResetInfo.earliestHint || 'One-time balance';
        const fcResetTitleAttr = fcResetInfo.tooltip ? ` title="${esc(fcResetInfo.tooltip)}"` : '';
        const fcRightMeta = hasBonusCredits ? `${effPlan.toLocaleString()}/mo plan` : '';
        const rowsHtml = accounts.map(acc => {
          const rem = typeof acc.remaining_credits === 'number' ? acc.remaining_credits : null;
          const hasPlan = typeof acc.plan_credits === 'number' && acc.plan_credits > 0;
          const badgeCls = acc.is_active ? 'badge-ok' : acc.status === 'active' ? 'badge-info' : 'badge-err';
          const statusLbl = acc.is_active ? 'Active' : acc.status === 'active' ? 'Standby' : esc(acc.status);
          const quotaTxt = rem !== null
            ? (hasPlan && rem <= acc.plan_credits
                ? `${rem.toLocaleString()} / ${acc.plan_credits.toLocaleString()} credits`
                : (hasPlan ? `${rem.toLocaleString()} credits (${acc.plan_credits.toLocaleString()}/mo)` : fmtUnit(rem, 'credit', 'credits')))
            : esc(acc.error || '--');
          const resetHint = fmtResetHint(acc.billing_period_end, 'cycle') || 'One-time balance';
          const cdSec = typeof acc.cooldown_remaining_sec === 'number' ? acc.cooldown_remaining_sec : 0;
          const cdTxt = cdSec > 0 ? `Cooldown ${fmtDurationShort(cdSec)}` : '';
          return `
            <div class="fc-slot-item">
              <div class="fc-slot-head">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <span style="font-weight:600;">Slot #${acc.slot}</span>
                  <span class="mono muted">${esc(acc.key_hint)}</span>
                  <span class="badge ${badgeCls}">${statusLbl}</span>
                </div>
                <span class="num" style="font-weight:600;">${quotaTxt}</span>
              </div>
              <div class="quota-sub num">
                <span>${esc(resetHint)}</span>
                ${cdTxt ? `<span>${esc(cdTxt)}</span>` : ''}
              </div>
            </div>
          `;
        }).join('');
        const fcToggleHtml = fcShowToggle
          ? `<button type="button" id="fcKeyCount" class="quota-toggle-btn ${fcBadge.cls} num" title="${esc(fcBadge.title)}" aria-expanded="${fcExpanded ? 'true' : 'false'}" aria-controls="fcSlotsList">${esc(fcBadge.label)} <span class="quota-caret">${fcExpanded ? '▴' : '▾'}</span></button>`
          : '';
        slotsEl.innerHTML = `
          <div class="quota-card">
            <div class="quota-head">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span class="quota-title"><span class="legend-dot" style="background:var(--chart-2);"></span>Firecrawl Credits</span>
                ${fcToggleHtml}
              </div>
              <span class="num" style="font-weight:600;">${totalQuotaTxt}</span>
            </div>
            <div class="progress-track"><div class="progress-fill" style="width:${totalPct}%;background:var(--chart-2);"></div></div>
            <div class="quota-sub num">
              <span${fcResetTitleAttr}>${esc(fcResetTxt)}</span>
              ${fcRightMeta ? `<span>${esc(fcRightMeta)}</span>` : ''}
            </div>
            ${fcShowToggle ? `<div id="fcSlotsList" class="fc-slot-list" style="display:${fcExpanded ? 'flex' : 'none'};">${rowsHtml}</div>` : ''}
          </div>
        `;
        const fcToggleBtn = document.getElementById('fcKeyCount');
        if (fcToggleBtn) fcToggleBtn.onclick = () => toggleQuotaSlots('fc');
      }
    }

    function renderOverview(data) {
      state.overview = data;
      if (data.host) state.hostLabel = data.host;
      updateHostLabel();

      const ov = data.overview || {};
      const kpis = ov.kpis || {};

      const fcUsed = Number(kpis.firecrawl_credits_used ?? 0);
      const serpUsed = Number(kpis.serpapi_credits_used ?? 0);
      animateValue(document.getElementById('kpiCalls'), kpis.calls || 0, v => Math.round(v).toLocaleString());
      animateValue(document.getElementById('kpiFcUsed'), fcUsed, v => String(Math.round(v * 100) / 100));
      animateValue(document.getElementById('kpiSerpUsed'), serpUsed, v => Math.round(v).toLocaleString());
      document.getElementById('kpiFcUnit').textContent = Math.abs(fcUsed) === 1 ? 'Firecrawl credit' : 'Firecrawl credits';
      document.getElementById('kpiSerpUnit').textContent = Math.abs(serpUsed) === 1 ? 'SerpApi search' : 'SerpApi searches';
      animateValue(document.getElementById('kpiTokens'), kpis.est_total_tokens || 0, fmtCompact);
      animateValue(document.getElementById('kpiP95'), kpis.p95_ms || 0, v => `${Math.round(v)} ms`);

      document.getElementById('kpiRateBadge').textContent = `${kpis.rpm ?? 0} /min`;
      document.getElementById('kpiSuccess').textContent = `${kpis.success_rate ?? 100}%`;
      const errCount = Number(kpis.error_requests || 0);
      const healthEl = document.getElementById('kpiHealthNote');
      healthEl.textContent = errCount > 0 ? fmtUnit(errCount, 'error', 'errors') : 'Healthy';
      healthEl.style.color = errCount > 0 ? 'var(--error)' : 'var(--muted)';

      const savedBadge = document.getElementById('kpiSavedBadge');
      const cacheSaved = kpis.est_credits_saved_by_cache ?? kpis.est_credits_saved ?? 0;
      savedBadge.textContent = `Saved ${cacheSaved}`;
      savedBadge.title = `Estimated Firecrawl credits saved by local cache: ${fmtUnit(cacheSaved, 'credit', 'credits')}`;
      document.getElementById('kpiTokenAvg').textContent = `~${fmtCompact(kpis.avg_tokens_per_call || 0)} /call`;
      document.getElementById('kpiTokenSplit').textContent = `In ${fmtCompact(kpis.est_input_tokens || 0)} · Out ${fmtCompact(kpis.est_output_tokens || 0)}`;
      document.getElementById('kpiP50Badge').textContent = `P50 ${Math.round(kpis.p50_ms || 0)} ms`;
      document.getElementById('kpiCacheHits').textContent = `${(kpis.cache_hits || 0).toLocaleString()}`;
      const cacheRateEl = document.getElementById('kpiCacheRate');
      if (state.service !== 'github' && state.service !== 'travel' && typeof kpis.web_cache_rate === 'number') {
        cacheRateEl.textContent = `Web ${kpis.web_cache_rate}%`;
        cacheRateEl.title = `Overall cache hit rate: ${kpis.cache_rate ?? 0}%`;
      } else {
        cacheRateEl.textContent = `${kpis.cache_rate ?? 0}%`;
        cacheRateEl.title = '';
      }
      const dom = ov.domains || {};
      const fcP = dom.firecrawl_pct || 0;
      const ghP = dom.github_pct || 0;
      const ntP = dom.notes_pct || 0;
      const trP = dom.travel_pct || 0;
      document.getElementById('barFc').style.width = fcP + '%';
      document.getElementById('barGh').style.width = ghP + '%';
      document.getElementById('barNotes').style.width = ntP + '%';
      document.getElementById('barTravel').style.width = trP + '%';

      const tools = ov.top_tools || [];
      const toolEl = document.getElementById('toolList');
      if (!tools.length) {
        toolEl.innerHTML = `<div class="muted" style="padding:24px 0;text-align:center;font-size:12px;">No tool calls in this time window</div>`;
      } else {
        const maxC = Math.max(...tools.map(t => t.calls), 1);
        toolEl.innerHTML = tools.map(t => {
          const pct = Math.round((t.calls / maxC) * 100);
          const col = t.domain === 'github' ? 'var(--chart-1)' : t.domain === 'notes' ? 'var(--chart-3)' : t.domain === 'travel' ? 'var(--chart-4)' : 'var(--chart-2)';
          return `
            <button type="button" class="tool-row-btn" data-tool="${esc(t.name)}" title="Filter activity log by ${esc(t.name)}">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:12px;margin-bottom:5px;">
                <div style="display:flex;align-items:center;gap:6px;min-width:0;">
                  <span class="mono truncate" style="font-weight:500;">${esc(t.name)}</span>
                  ${t.is_bm25 ? '<span class="badge badge-neutral" style="padding:0 6px;">BM25</span>' : ''}
                </div>
                <span class="num muted" style="flex-shrink:0;"><strong style="color:var(--fg);">${t.calls.toLocaleString()}</strong> ${t.calls === 1 ? 'call' : 'calls'} · ~${fmtCompact(t.est_tokens)} tok</span>
              </div>
              <div class="progress-track"><div class="progress-fill" style="width:${pct}%;background:${col};"></div></div>
            </button>
          `;
        }).join('');
      }

      const rangeNames = {
        '1h': 'Last 1 hour · 1-min intervals',
        '24h': 'Last 24 hours · 15-min intervals',
        '7d': 'Last 7 days · 2-hour intervals',
        '30d': 'Last 30 days · 12-hour intervals',
      };
      document.getElementById('chartSubtitle').textContent = rangeNames[state.range] || 'Last 24 hours · 15-min intervals';
      scheduleDrawChart();
    }

    function getChartPad(width, yLabelWidth = 0) {
      return {
        top: 16,
        right: width < 480 ? 10 : 16,
        bottom: 26,
        left: Math.max(width < 480 ? 40 : 46, Math.ceil(yLabelWidth) + 12),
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
      const series = state.overview?.overview?.series || { labels: ['--'], calls: [0], tokens: [0], firecrawl_credits: [0], serpapi_credits: [0] };
      const labels = getChartLabels(series);
      const data = series[state.metric] && series[state.metric].length ? series[state.metric] : [0];
      const maxVal = Math.max(...data, 1) * 1.15;

      ctx.font = '12px -apple-system, BlinkMacSystemFont, sans-serif';
      const steps = 4;
      let maxYLabelW = 0;
      for (let i = 0; i <= steps; i++) {
        maxYLabelW = Math.max(maxYLabelW, ctx.measureText(fmtCompact(maxVal * (1 - i / steps))).width);
      }
      const pad = getChartPad(W, maxYLabelW);
      const plotW = Math.max(1, W - pad.left - pad.right);
      const plotH = Math.max(1, H - pad.top - pad.bottom);

      const accent = state.metric === 'calls' ? (state.service === 'travel' ? getCssVar('--chart-4') : getCssVar('--chart-1'))
                   : state.metric === 'tokens' ? getCssVar('--chart-3')
                   : state.metric === 'serpapi_credits' ? getCssVar('--chart-4')
                   : getCssVar('--chart-2');
      const borderCol = getCssVar('--border');
      const mutedCol = getCssVar('--muted');
      const cardCol = getCssVar('--card-solid');

      ctx.clearRect(0, 0, W, H);
      ctx.font = '12px -apple-system, BlinkMacSystemFont, sans-serif';
      ctx.fillStyle = mutedCol;
      ctx.strokeStyle = borderCol;
      ctx.lineWidth = 1;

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
      ctx.lineWidth = 2.2;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.stroke();

      ctx.fillStyle = mutedCol;
      ctx.textBaseline = 'top';
      const maxLabels = W < 420 ? 4 : W < 640 ? 5 : 10;
      const skip = Math.max(1, Math.ceil(labels.length / maxLabels));
      labels.forEach((lbl, i) => {
        if (i !== labels.length - 1) {
          if (i % skip !== 0) return;
          if ((labels.length - 1 - i) < skip * 0.55) return;
        }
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
      const pad = getChartPad(rect.width, 40);
      const plotW = Math.max(1, rect.width - pad.left - pad.right);
      const x = clientX - rect.left;
      const ratio = Math.max(0, Math.min(1, (x - pad.left) / plotW));
      const idx = Math.round(ratio * (labels.length - 1));
      if (idx !== state.hoverIdx) { state.hoverIdx = idx; scheduleDrawChart(); }
      const tsList = series.timestamps || [];
      const ttTitle = tsList.length > idx
        ? fmtLocalBucketRange(tsList[idx], series.bucket_seconds, state.range)
        : labels[idx];
      document.getElementById('ttTime').textContent = ttTitle;
      const crFc = series.firecrawl_credits ? (series.firecrawl_credits[idx] || 0) : 0;
      const crSerp = series.serpapi_credits ? (series.serpapi_credits[idx] || 0) : 0;
      document.getElementById('ttBody').innerHTML = `
        <div style="display:flex;justify-content:space-between;gap:14px;"><span class="muted">Calls</span><strong>${(series.calls[idx] || 0).toLocaleString()}</strong></div>
        <div style="display:flex;justify-content:space-between;gap:14px;"><span class="muted">Est. Tokens</span><strong>${fmtCompact(series.tokens[idx] || 0)}</strong></div>
        <div style="display:flex;justify-content:space-between;gap:14px;"><span class="muted">Firecrawl</span><strong>${fmtUnit(crFc, 'credit', 'credits')}</strong></div>
        <div style="display:flex;justify-content:space-between;gap:14px;"><span class="muted">SerpApi</span><strong>${fmtUnit(crSerp, 'search', 'searches')}</strong></div>
      `;
      const tipWidth = tooltip.offsetWidth || 168;
      const preferLeft = x > rect.width * 0.56;
      const rawLeft = preferLeft ? x - tipWidth - 12 : x + 12;
      tooltip.style.left = Math.max(8, Math.min(rect.width - tipWidth - 8, rawLeft)) + 'px';
      tooltip.style.opacity = '1';
    }

    function clearChartScrub() {
      state.hoverIdx = -1;
      state.touchPinned = false;
      tooltip.style.opacity = '0';
      scheduleDrawChart();
    }

    chartContainer.addEventListener('mousemove', (e) => {
      state.touchPinned = false;
      updateChartScrub(e.clientX);
    });
    chartContainer.addEventListener('mouseleave', () => {
      if (!state.touchPinned) clearChartScrub();
    });
    chartContainer.addEventListener('touchstart', (e) => {
      if (e.touches && e.touches.length) {
        state.touchPinned = true;
        updateChartScrub(e.touches[0].clientX);
      }
    }, { passive: true });
    chartContainer.addEventListener('touchmove', (e) => {
      if (e.touches && e.touches.length) {
        state.touchPinned = true;
        updateChartScrub(e.touches[0].clientX);
      }
    }, { passive: true });
    chartContainer.addEventListener('touchend', () => {
      state.touchPinned = true;
    }, { passive: true });
    chartContainer.addEventListener('touchcancel', clearChartScrub);
    document.addEventListener('touchstart', (e) => {
      if (state.touchPinned && !chartContainer.contains(e.target)) clearChartScrub();
    }, { passive: true });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && state.hoverIdx !== -1) clearChartScrub();
    });

    function buildLogItemHtml(ev, isFlash = false) {
      const isErr = ev.status !== 'ok';
      const badgeCls = isErr ? 'badge-err' : 'badge-ok';
      const badgeTxt = isErr ? 'Error' : 'OK';
      const label = ev.tool_name || ev.rpc_method;
      const expanded = state.expandedIds.has(ev.id) ? 'expanded' : '';
      const flashCls = isFlash ? 'new-flash' : '';
      const svcLabel = ev.service === 'notes_web' ? 'Notes & Web' : ev.service === 'github' ? 'GitHub' : ev.service === 'travel' ? 'Travel' : ev.service;
      const localTime = ev.ts ? fmtLocalEventTime(ev.ts) : ev.time;
      const isBillableSerp = ev.domain === 'travel'
        && ev.rpc_method === 'tools/call'
        && !ev.cache_hit
        && !isErr
        && ev.tool_name
        && !['serpapi_check_account', 'search_tools', 'call_tool'].includes(ev.tool_name);
      const evBillingTxt = ev.domain === 'firecrawl' && ev.firecrawl_credits
        ? fmtUnit(ev.firecrawl_credits, 'credit', 'credits')
        : (isBillableSerp ? '1 search' : '—');

      return `
        <div class="log-item ${flashCls}" data-item-id="${ev.id}">
          <button type="button" class="log-row" data-id="${ev.id}" aria-expanded="${state.expandedIds.has(ev.id) ? 'true' : 'false'}">
            <div class="log-left">
              <span class="badge ${badgeCls}">${badgeTxt}</span>
              <span class="mono truncate" style="font-weight:600;">${esc(label)}</span>
              ${ev.provider === 'keenable' ? '<span class="badge badge-ok">Keenable</span>' : ev.provider === 'mixed' ? '<span class="badge badge-info">Mixed</span>' : ''}
              ${ev.cache_hit ? '<span class="badge badge-info">Cached</span>' : ''}
              ${ev.routing_credits_saved ? `<span class="badge badge-ok">Saved ${fmtUnit(ev.routing_credits_saved, 'credit', 'credits')}</span>` : ''}
              ${ev.is_bm25 ? '<span class="badge badge-neutral">BM25</span>' : ''}
            </div>
            <div class="log-right num">
              <span>${esc(svcLabel)}</span>
              <span>~${fmtCompact(ev.est_total_tokens)} tok</span>
              <span>${evBillingTxt}</span>
              <span>${Math.round(ev.latency_ms)} ms</span>
              <span class="mono log-time">${esc(localTime)}</span>
            </div>
          </button>
          <div class="log-detail ${expanded}" id="detail-${ev.id}">
            <div class="log-detail-inner">
              <div class="log-drawer">
                <div style="display:flex;flex-wrap:wrap;gap:14px;" class="muted">
                  <span>Method: <strong class="mono" style="color:var(--fg);">${esc(ev.rpc_method)}</strong></span>
                  <span>HTTP: <strong class="mono" style="color:var(--fg);">${ev.http_status}</strong></span>
                  ${ev.provider ? `<span>Provider: <strong class="mono" style="color:var(--fg);">${esc(ev.provider)}</strong></span>` : ''}
                  <span>Tokens: <strong class="num" style="color:var(--fg);">In ${ev.est_input_tokens} / Out ${ev.est_output_tokens}</strong></span>
                  <span>IP: <strong class="mono" style="color:var(--fg);">${esc(ev.client_ip || 'N/A')}</strong></span>
                  <span>Client: <strong style="color:var(--fg);">${esc((ev.client_name + ' ' + ev.client_version).trim() || ev.user_agent || 'N/A')}</strong></span>
                </div>
                ${ev.args_preview ? `<div class="mono muted" style="word-break:break-all;">Args: ${esc(ev.args_preview)}</div>` : ''}
                ${ev.error_summary ? `<div class="mono" style="color:var(--error);word-break:break-all;">Error: ${esc(ev.error_summary)}</div>` : ''}
                <button type="button" class="btn-pill spring-fast copy-log-btn" data-copy-id="${ev.id}" style="padding:2px 10px;align-self:flex-start;">Copy JSON</button>
              </div>
            </div>
          </div>
        </div>
      `;
    }

    function updateLogFooter() {
      const loadMoreBtn = document.getElementById('loadMoreBtn');
      const infoEl = document.getElementById('logCountInfo');
      infoEl.textContent = `Showing ${state.logs.length.toLocaleString()} of ${state.totalMatching.toLocaleString()} events`;
      loadMoreBtn.style.display = state.hasMore ? 'inline-flex' : 'none';
    }

    function renderLogs(flashIds = new Set()) {
      const listEl = document.getElementById('logList');
      updateLogFooter();

      if (!state.logs.length) {
        const hasFilters = state.logFilter !== 'all' || state.logQuery.trim() !== '' || state.service !== 'all';
        listEl.innerHTML = `
          <div class="muted" style="padding:32px 0;text-align:center;font-size:12px;">
            <div>No matching activity logs</div>
            ${hasFilters ? '<button type="button" class="btn-pill spring-fast reset-log-filter-btn" style="margin-top:10px;">Reset Filters</button>' : ''}
          </div>
        `;
        return;
      }
      listEl.innerHTML = state.logs.map(ev => buildLogItemHtml(ev, flashIds.has(ev.id))).join('');
    }

    async function loadLogsInitial() {
      if (reqCtrls.logs) reqCtrls.logs.abort();
      const ctrl = new AbortController();
      reqCtrls.logs = ctrl;
      const mySeq = ++reqSeq.logs;
      state.pendingLogs = [];
      updatePendingBtn();
      try {
        const url = `./api/logs?limit=20&service=${encodeURIComponent(state.service)}&filter=${encodeURIComponent(state.logFilter)}&q=${encodeURIComponent(state.logQuery)}`;
        const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (mySeq !== reqSeq.logs) return;
        state.logs = data.items || [];
        state.latestId = data.latest_id || (state.logs[0]?.id || 0);
        state.nextBeforeId = data.next_before_id || null;
        state.hasMore = Boolean(data.has_more);
        state.totalMatching = data.total_matching || 0;
        renderLogs();
      } catch (err) {
        if (err && err.name === 'AbortError') return;
        showToast('Failed to load logs: ' + err.message, 'error');
      }
    }

    async function loadOlderLogs() {
      if (!state.nextBeforeId) return;
      const btn = document.getElementById('loadMoreBtn');
      btn.disabled = true;
      btn.textContent = 'Loading…';
      try {
        const url = `./api/logs?limit=30&before_id=${state.nextBeforeId}&service=${encodeURIComponent(state.service)}&filter=${encodeURIComponent(state.logFilter)}&q=${encodeURIComponent(state.logQuery)}`;
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const older = data.items || [];
        const existingIds = new Set(state.logs.map(x => x.id));
        const toAppend = older.filter(item => !existingIds.has(item.id));
        state.logs.push(...toAppend);
        state.nextBeforeId = data.next_before_id || null;
        state.hasMore = Boolean(data.has_more);
        if (typeof data.total_matching === 'number') state.totalMatching = data.total_matching;

        const listEl = document.getElementById('logList');
        if (!listEl.querySelector('.log-item')) {
          renderLogs();
        } else if (toAppend.length) {
          listEl.insertAdjacentHTML('beforeend', toAppend.map(ev => buildLogItemHtml(ev, false)).join(''));
          updateLogFooter();
        } else {
          updateLogFooter();
        }
      } catch (err) {
        showToast('Failed to load older logs: ' + err.message, 'error');
      } finally {
        btn.disabled = false;
        btn.textContent = 'Load Older';
      }
    }

    async function pollNewLogs() {
      if (!state.live || document.visibilityState !== 'visible') return;
      if (reqCtrls.poll) reqCtrls.poll.abort();
      const ctrl = new AbortController();
      reqCtrls.poll = ctrl;
      const mySeq = ++reqSeq.poll;
      const snapFilterKey = `${state.service}|${state.logFilter}|${state.logQuery}`;
      try {
        const url = `./api/logs?limit=50&after_id=${state.latestId}&service=${encodeURIComponent(state.service)}&filter=${encodeURIComponent(state.logFilter)}&q=${encodeURIComponent(state.logQuery)}`;
        const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
        if (!res.ok) return;
        const data = await res.json();
        if (mySeq !== reqSeq.poll || snapFilterKey !== `${state.service}|${state.logFilter}|${state.logQuery}`) return;
        if (data.latest_id && data.latest_id > state.latestId) {
          state.latestId = data.latest_id;
        }
        const incoming = data.items || [];
        if (!incoming.length) return;

        const listEl = document.getElementById('logList');
        const listTop = listEl.getBoundingClientRect().top;
        if (state.expandedIds.size > 0 || listTop < -120) {
          const existing = new Set([...state.logs, ...state.pendingLogs].map(x => x.id));
          for (const item of incoming) {
            if (!existing.has(item.id)) state.pendingLogs.unshift(item);
          }
          updatePendingBtn();
        } else {
          prependLogs(incoming);
        }
      } catch (err) {
        if (err && err.name === 'AbortError') return;
      }
    }

    function prependLogs(incoming) {
      const existing = new Set(state.logs.map(x => x.id));
      const fresh = incoming.filter(x => !existing.has(x.id));
      if (!fresh.length) return;

      const hadEmpty = state.logs.length === 0 || !document.getElementById('logList').querySelector('.log-item');
      const combined = [...fresh, ...state.logs];
      const trimmed = combined.length > DOM_LOG_CAP;
      state.logs = combined.slice(0, DOM_LOG_CAP);
      state.totalMatching += fresh.length;
      if (trimmed && state.logs.length) {
        state.hasMore = true;
        state.nextBeforeId = state.logs[state.logs.length - 1].id;
      }

      if (hadEmpty) {
        renderLogs(new Set(fresh.map(x => x.id)));
        return;
      }
      const listEl = document.getElementById('logList');
      listEl.insertAdjacentHTML('afterbegin', fresh.map(ev => buildLogItemHtml(ev, true)).join(''));
      while (listEl.children.length > DOM_LOG_CAP) {
        listEl.lastElementChild.remove();
      }
      updateLogFooter();
    }

    function updatePendingBtn() {
      const btn = document.getElementById('pendingLogsBtn');
      if (state.pendingLogs.length > 0) {
        btn.style.display = 'inline-flex';
        btn.textContent = `${fmtUnit(state.pendingLogs.length, 'new event', 'new events')} · Load`;
      } else {
        btn.style.display = 'none';
      }
    }

    document.getElementById('pendingLogsBtn').addEventListener('click', () => {
      const queued = state.pendingLogs.splice(0);
      updatePendingBtn();
      prependLogs(queued);
    });

    document.getElementById('logList').addEventListener('click', async (e) => {
      const resetBtn = e.target.closest('.reset-log-filter-btn');
      if (resetBtn) {
        state.logQuery = '';
        document.getElementById('logSearch').value = '';
        const allLogBtn = document.querySelector('#logFilterSeg .segmented-btn[data-val="all"]');
        if (allLogBtn && state.logFilter !== 'all') allLogBtn.click();
        else loadLogsInitial();
        return;
      }

      const copyBtn = e.target.closest('.copy-log-btn');
      if (copyBtn) {
        const id = Number(copyBtn.dataset.copyId);
        const ev = state.logs.find(x => x.id === id);
        if (!ev) return;
        const summary = JSON.stringify({
          id: ev.id,
          time: ev.ts ? fmtLocalEventTime(ev.ts) : ev.time,
          service: ev.service,
          tool: ev.tool_name || ev.rpc_method,
          status: ev.status,
          http_status: ev.http_status,
          latency_ms: ev.latency_ms,
          client_ip: ev.client_ip,
          args: ev.args_preview,
          error: ev.error_summary,
        }, null, 2);
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(summary);
            showToast('Log details copied', 'success');
          } else {
            showToast('Clipboard unavailable', 'warning');
          }
        } catch (_) {
          showToast('Copy failed', 'error');
        }
        return;
      }

      const btn = e.target.closest('.log-row');
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const el = document.getElementById(`detail-${id}`);
      if (!el) return;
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

    document.getElementById('toolList').addEventListener('click', (e) => {
      const btn = e.target.closest('.tool-row-btn');
      if (!btn) return;
      const toolName = btn.dataset.tool || '';
      if (!toolName) return;
      state.logQuery = toolName;
      document.getElementById('logSearch').value = toolName;
      loadLogsInitial();
      document.getElementById('logList').scrollIntoView({ behavior: reducedMotionMq.matches ? 'auto' : 'smooth', block: 'start' });
    });

    document.getElementById('loadMoreBtn').addEventListener('click', loadOlderLogs);

    document.getElementById('liveToggleBtn').addEventListener('click', () => {
      state.live = !state.live;
      document.getElementById('liveDot').style.background = state.live ? 'var(--success)' : 'var(--muted)';
      document.getElementById('liveLabel').textContent = state.live ? 'Live · 3s' : 'Paused';
      if (state.live) pollNewLogs();
    });

    document.getElementById('manualRefreshBtn').addEventListener('click', (e) => {
      loadProbes(true, e.currentTarget);
      loadOverview(false);
    });
    document.getElementById('refreshQuotaBtn').addEventListener('click', (e) => loadProbes(true, e.currentTarget));

    initSegmented('serviceSeg', 'serviceThumb', (val) => {
      state.service = val;
      clearChartScrub();
      loadOverview(false);
      loadLogsInitial();
    });
    initSegmented('rangeSeg', 'rangeThumb', (val) => {
      state.range = val;
      clearChartScrub();
      loadOverview(false);
    });
    initSegmented('metricSeg', 'metricThumb', (val) => {
      state.metric = val;
      scheduleDrawChart();
    });
    initSegmented('logFilterSeg', 'logFilterThumb', (val) => {
      state.logFilter = val;
      loadLogsInitial();
    });

    document.getElementById('logSearch').addEventListener('input', (e) => {
      state.logQuery = e.target.value;
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => loadLogsInitial(), 240);
    });

    window.addEventListener('resize', scheduleDrawChart);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        loadProbes(false);
        loadOverview(false);
        if (state.live) pollNewLogs();
      }
    });

    loadOverview(true);
    loadLogsInitial();
    setInterval(pollNewLogs, 3000);
    setInterval(() => {
      if (document.visibilityState === 'visible') {
        loadProbes(false);
        loadOverview(false);
      }
    }, 20000);
    setInterval(() => {
      if (document.visibilityState === 'visible' && state.probedAt) updateHostLabel();
    }, 5000);
  </script>
</body>
</html>
"""


ICON_LIGHT_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
  <defs>
    <linearGradient id="tileBg" x1="0" y1="2" x2="0" y2="62" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#ffffff" />
      <stop offset="100%" stop-color="#f2f2f7" />
    </linearGradient>
    <linearGradient id="areaWash" x1="0" y1="20" x2="0" y2="42" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#0071e3" stop-opacity="0.20" />
      <stop offset="100%" stop-color="#0071e3" stop-opacity="0" />
    </linearGradient>
  </defs>
  <rect x="2" y="2" width="60" height="60" rx="15" fill="url(#tileBg)" stroke="#d8d8de" stroke-width="1.5" />
  <path d="M 15 39 L 23 20 L 32 32 L 41 20 L 49 39 L 49 42 L 15 42 Z" fill="url(#areaWash)" />
  <path d="M 15 39 L 23 20 L 32 32 L 41 20 L 49 39" stroke="#1d1d1f" stroke-width="5" stroke-linecap="round" stroke-linejoin="round" />
  <circle cx="49.5" cy="14.5" r="5.5" fill="#28cd41" opacity="0.22" />
  <circle cx="49.5" cy="14.5" r="3" fill="#28cd41" />
  <rect x="15" y="47.5" width="10" height="3.5" rx="1.75" fill="#ff9500" />
  <rect x="27" y="47.5" width="10" height="3.5" rx="1.75" fill="#0071e3" />
  <rect x="39" y="47.5" width="10" height="3.5" rx="1.75" fill="#30b0c7" />
</svg>
"""

ICON_DARK_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
  <defs>
    <linearGradient id="tileBg" x1="0" y1="2" x2="0" y2="62" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#242426" />
      <stop offset="100%" stop-color="#141416" />
    </linearGradient>
    <linearGradient id="areaWash" x1="0" y1="20" x2="0" y2="42" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#0a84ff" stop-opacity="0.30" />
      <stop offset="100%" stop-color="#0a84ff" stop-opacity="0" />
    </linearGradient>
  </defs>
  <rect x="2" y="2" width="60" height="60" rx="15" fill="url(#tileBg)" stroke="#38383a" stroke-width="1.5" />
  <path d="M 15 39 L 23 20 L 32 32 L 41 20 L 49 39 L 49 42 L 15 42 Z" fill="url(#areaWash)" />
  <path d="M 15 39 L 23 20 L 32 32 L 41 20 L 49 39" stroke="#f5f5f7" stroke-width="5" stroke-linecap="round" stroke-linejoin="round" />
  <circle cx="49.5" cy="14.5" r="5.5" fill="#30d158" opacity="0.26" />
  <circle cx="49.5" cy="14.5" r="3" fill="#30d158" />
  <rect x="15" y="47.5" width="10" height="3.5" rx="1.75" fill="#ff9f0a" />
  <rect x="27" y="47.5" width="10" height="3.5" rx="1.75" fill="#0a84ff" />
  <rect x="39" y="47.5" width="10" height="3.5" rx="1.75" fill="#64d2ff" />
</svg>
"""

ICON_ADAPTIVE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
  <style>
    :root {
      --tile-top: #ffffff;
      --tile-bot: #f2f2f7;
      --tile-border: #d8d8de;
      --ink: #1d1d1f;
      --wash: #0071e3;
      --wash-op: 0.20;
      --beacon: #28cd41;
      --halo-op: 0.22;
      --seg-1: #ff9500;
      --seg-2: #0071e3;
      --seg-3: #30b0c7;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --tile-top: #242426;
        --tile-bot: #141416;
        --tile-border: #38383a;
        --ink: #f5f5f7;
        --wash: #0a84ff;
        --wash-op: 0.30;
        --beacon: #30d158;
        --halo-op: 0.26;
        --seg-1: #ff9f0a;
        --seg-2: #0a84ff;
        --seg-3: #64d2ff;
      }
    }
    .tile { fill: url(#tileBg); stroke: var(--tile-border); }
    .wash-top { stop-color: var(--wash); stop-opacity: var(--wash-op); }
    .wash-bot { stop-color: var(--wash); stop-opacity: 0; }
    .tile-top { stop-color: var(--tile-top); }
    .tile-bot { stop-color: var(--tile-bot); }
    .m-stroke { stroke: var(--ink); }
    .beacon-halo { fill: var(--beacon); opacity: var(--halo-op); }
    .beacon-core { fill: var(--beacon); }
    .seg-1 { fill: var(--seg-1); }
    .seg-2 { fill: var(--seg-2); }
    .seg-3 { fill: var(--seg-3); }
  </style>
  <defs>
    <linearGradient id="tileBg" x1="0" y1="2" x2="0" y2="62" gradientUnits="userSpaceOnUse">
      <stop offset="0%" class="tile-top" />
      <stop offset="100%" class="tile-bot" />
    </linearGradient>
    <linearGradient id="areaWash" x1="0" y1="20" x2="0" y2="42" gradientUnits="userSpaceOnUse">
      <stop offset="0%" class="wash-top" />
      <stop offset="100%" class="wash-bot" />
    </linearGradient>
  </defs>
  <rect class="tile" x="2" y="2" width="60" height="60" rx="15" stroke-width="1.5" />
  <path d="M 15 39 L 23 20 L 32 32 L 41 20 L 49 39 L 49 42 L 15 42 Z" fill="url(#areaWash)" />
  <path class="m-stroke" d="M 15 39 L 23 20 L 32 32 L 41 20 L 49 39" stroke-width="5" stroke-linecap="round" stroke-linejoin="round" />
  <circle class="beacon-halo" cx="49.5" cy="14.5" r="5.5" />
  <circle class="beacon-core" cx="49.5" cy="14.5" r="3" />
  <rect class="seg-1" x="15" y="47.5" width="10" height="3.5" rx="1.75" />
  <rect class="seg-2" x="27" y="47.5" width="10" height="3.5" rx="1.75" />
  <rect class="seg-3" x="39" y="47.5" width="10" height="3.5" rx="1.75" />
</svg>
"""


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _dist_point_to_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx = bx - ax
    dy = by - ay
    len_sq = dx * dx + dy * dy
    if len_sq == 0.0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / len_sq
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _blend_over(
    dst_r: float, dst_g: float, dst_b: float, dst_a: float, src: tuple[int, int, int], src_a: float
) -> tuple[float, float, float, float]:
    if src_a <= 0.0:
        return dst_r, dst_g, dst_b, dst_a
    if src_a >= 1.0:
        return float(src[0]), float(src[1]), float(src[2]), 1.0
    inv = 1.0 - src_a
    out_a = src_a + dst_a * inv
    if out_a <= 1e-6:
        return 0.0, 0.0, 0.0, 0.0
    out_r = (src[0] * src_a + dst_r * dst_a * inv) / out_a
    out_g = (src[1] * src_a + dst_g * dst_a * inv) / out_a
    out_b = (src[2] * src_a + dst_b * dst_a * inv) / out_a
    return out_r, out_g, out_b, out_a


@lru_cache(maxsize=6)
def _render_icon_png(size: int, *, dark: bool = False, rounded: bool = False) -> bytes:
    """Render the unified 64x64 telemetry emblem directly to an anti-aliased RGBA PNG."""
    if dark:
        bg_top = (36, 36, 38)
        bg_bot = (20, 20, 22)
        border_col = (56, 56, 58)
        ink_col = (245, 245, 247)
        wash_col = (10, 132, 255)
        wash_op = 0.30
        beacon_col = (48, 209, 88)
        halo_op = 0.26
        segs = ((20.0, (255, 159, 10)), (32.0, (10, 132, 255)), (44.0, (100, 210, 255)))
    else:
        bg_top = (255, 255, 255)
        bg_bot = (242, 242, 247)
        border_col = (216, 216, 222)
        ink_col = (29, 29, 31)
        wash_col = (0, 113, 227)
        wash_op = 0.20
        beacon_col = (40, 205, 65)
        halo_op = 0.22
        segs = ((20.0, (255, 149, 0)), (32.0, (0, 113, 227)), (44.0, (48, 176, 199)))

    m_segments = (
        (15.0, 39.0, 23.0, 20.0),
        (23.0, 20.0, 32.0, 32.0),
        (32.0, 32.0, 41.0, 20.0),
        (41.0, 20.0, 49.0, 39.0),
    )

    scale = 64.0 / float(size)
    aa = scale
    half_aa = 0.5 * aa
    raw = bytearray()

    for py in range(size):
        raw.append(0)  # PNG filter type 0 (None)
        y = (py + 0.5) * scale
        grad_t = (y - 2.0) / 60.0 if rounded else y / 64.0
        if grad_t < 0.0:
            grad_t = 0.0
        elif grad_t > 1.0:
            grad_t = 1.0
        bg_r = bg_top[0] + (bg_bot[0] - bg_top[0]) * grad_t
        bg_g = bg_top[1] + (bg_bot[1] - bg_top[1]) * grad_t
        bg_b = bg_top[2] + (bg_bot[2] - bg_top[2]) * grad_t

        in_wash_y = 19.5 <= y <= 42.5
        in_m_y = 17.0 <= y <= 42.0
        in_beacon_y = 8.5 <= y <= 20.5
        in_seg_y = 47.0 <= y <= 51.5

        for px in range(size):
            x = (px + 0.5) * scale
            if rounded:
                qx = abs(x - 32.0) - 15.0
                qy = abs(y - 32.0) - 15.0
                sdf = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - 15.0
                fill_cov = (half_aa - sdf) / aa
                if fill_cov < 0.0:
                    fill_cov = 0.0
                elif fill_cov > 1.0:
                    fill_cov = 1.0
                border_cov = (0.75 + half_aa - abs(sdf)) / aa
                if border_cov < 0.0:
                    border_cov = 0.0
                elif border_cov > 1.0:
                    border_cov = 1.0
                if fill_cov <= 0.0 and border_cov <= 0.0:
                    raw.extend((0, 0, 0, 0))
                    continue
                r, g, b, a = bg_r, bg_g, bg_b, fill_cov
            else:
                border_cov = 0.0
                r, g, b, a = bg_r, bg_g, bg_b, 1.0

            # 1) Telemetry Area Wash
            if in_wash_y and 14.5 <= x <= 49.5:
                if x <= 23.0:
                    y_top = 39.0 - (x - 15.0) * (19.0 / 8.0)
                elif x <= 32.0:
                    y_top = 20.0 + (x - 23.0) * (12.0 / 9.0)
                elif x <= 41.0:
                    y_top = 32.0 - (x - 32.0) * (12.0 / 9.0)
                else:
                    y_top = 20.0 + (x - 41.0) * (19.0 / 8.0)

                x_cov = min((x - 15.0 + half_aa) / aa, (49.0 - x + half_aa) / aa, 1.0)
                y_cov = min((y - y_top + half_aa) / aa, (42.0 - y + half_aa) / aa, 1.0)
                if x_cov > 0.0 and y_cov > 0.0:
                    wt = 1.0 - (y - 20.0) / 22.0
                    if wt < 0.0:
                        wt = 0.0
                    elif wt > 1.0:
                        wt = 1.0
                    w_alpha = min(x_cov, y_cov) * wash_op * wt
                    r, g, b, a = _blend_over(r, g, b, a, wash_col, w_alpha)

            # 2) "M" Telemetry Pulse Stroke
            if in_m_y and 12.0 <= x <= 52.0:
                min_d = 999.0
                for ax, ay, bx, by in m_segments:
                    d = _dist_point_to_segment(x, y, ax, ay, bx, by)
                    if d < min_d:
                        min_d = d
                m_cov = (2.5 + half_aa - min_d) / aa
                if m_cov > 0.0:
                    if m_cov > 1.0:
                        m_cov = 1.0
                    r, g, b, a = _blend_over(r, g, b, a, ink_col, m_cov)

            # 3) Live Probe Beacon (halo + core)
            if in_beacon_y and 43.5 <= x <= 55.5:
                bd = math.hypot(x - 49.5, y - 14.5)
                halo_cov = (5.5 + half_aa - bd) / aa
                if halo_cov > 0.0:
                    if halo_cov > 1.0:
                        halo_cov = 1.0
                    r, g, b, a = _blend_over(r, g, b, a, beacon_col, halo_cov * halo_op)
                core_cov = (3.0 + half_aa - bd) / aa
                if core_cov > 0.0:
                    if core_cov > 1.0:
                        core_cov = 1.0
                    r, g, b, a = _blend_over(r, g, b, a, beacon_col, core_cov)

            # 4) 3-Domain Segmented Bar
            if in_seg_y and 14.5 <= x <= 49.5:
                dy = y - 49.25
                for cx, scol in segs:
                    dx = max(abs(x - cx) - 3.25, 0.0)
                    sd = math.hypot(dx, dy) - 1.75
                    s_cov = (half_aa - sd) / aa
                    if s_cov > 0.0:
                        if s_cov > 1.0:
                            s_cov = 1.0
                        r, g, b, a = _blend_over(r, g, b, a, scol, s_cov)

            if rounded and border_cov > 0.0:
                r, g, b, a = _blend_over(r, g, b, a, border_col, border_cov)

            raw.append(min(255, max(0, round(r))))
            raw.append(min(255, max(0, round(g))))
            raw.append(min(255, max(0, round(b))))
            raw.append(min(255, max(0, round(a * 255.0))))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


@lru_cache(maxsize=1)
def _render_favicon_ico() -> bytes:
    """Wrap a 32x32 PNG icon inside a standard single-entry ICO container."""
    png = _render_icon_png(32, dark=False, rounded=True)
    header = struct.pack("<HHHBBBBHHII", 0, 1, 1, 32, 32, 0, 0, 1, 32, len(png), 22)
    return header + png


_ICON_CACHE_HEADERS = {"Cache-Control": "private, max-age=3600"}


async def page_index(_request: Request) -> HTMLResponse:
    return HTMLResponse(DASHBOARD_HTML)


async def icon_light_svg(_request: Request) -> Response:
    return Response(ICON_LIGHT_SVG, media_type="image/svg+xml", headers=_ICON_CACHE_HEADERS)


async def icon_dark_svg(_request: Request) -> Response:
    return Response(ICON_DARK_SVG, media_type="image/svg+xml", headers=_ICON_CACHE_HEADERS)


async def icon_adaptive_svg(_request: Request) -> Response:
    return Response(ICON_ADAPTIVE_SVG, media_type="image/svg+xml", headers=_ICON_CACHE_HEADERS)


async def icon_apple_light_png(_request: Request) -> Response:
    return Response(
        _render_icon_png(180, dark=False, rounded=False), media_type="image/png", headers=_ICON_CACHE_HEADERS
    )


async def icon_apple_dark_png(_request: Request) -> Response:
    return Response(
        _render_icon_png(180, dark=True, rounded=False), media_type="image/png", headers=_ICON_CACHE_HEADERS
    )


async def icon_favicon_ico(_request: Request) -> Response:
    return Response(_render_favicon_ico(), media_type="image/x-icon", headers=_ICON_CACHE_HEADERS)


@asynccontextmanager
async def _dashboard_lifespan(_app: Starlette):
    try:
        yield
    finally:
        await _close_probe_clients()


def create_http_app() -> Starlette:
    routes = [
        Route("/", page_index, methods=["GET"]),
        Route("/healthz", api_healthz, methods=["GET"]),
        Route("/icon-light.svg", icon_light_svg, methods=["GET"]),
        Route("/icon-dark.svg", icon_dark_svg, methods=["GET"]),
        Route("/favicon.svg", icon_adaptive_svg, methods=["GET"]),
        Route("/apple-touch-icon.png", icon_apple_light_png, methods=["GET"]),
        Route("/apple-touch-icon-dark.png", icon_apple_dark_png, methods=["GET"]),
        Route("/favicon.ico", icon_favicon_ico, methods=["GET"]),
        Route("/api/probes", api_probes, methods=["GET"]),
        Route("/api/overview", api_overview, methods=["GET"]),
        Route("/api/logs", api_logs, methods=["GET"]),
    ]
    return Starlette(
        routes=routes,
        middleware=[Middleware(_SecurityHeadersMiddleware)],
        lifespan=_dashboard_lifespan,
    )


if __name__ == "__main__":
    uvicorn.run(create_http_app(), host="127.0.0.1", port=8103)
