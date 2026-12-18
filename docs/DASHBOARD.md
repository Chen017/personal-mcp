# Probe & Analytics Dashboard Architecture

Documentation for [servers/dashboard.py](../servers/dashboard.py), [common/telemetry.py](../common/telemetry.py), and [common/guard.py](../common/guard.py). Visual tokens, motion curves, and accessibility requirements live in [DESIGN_SYSTEM.md](../DESIGN_SYSTEM.md).

---

## 1. Independent Process Design (`127.0.0.1:8103`)

The dashboard runs as an isolated Starlette + Uvicorn process (`mcp-dashboard.service`) rather than being mounted inside `servers.notes_web`, `servers.github_personal`, or `servers.travel_serpapi`:

- If either MCP server process crashes, hangs, or fails its reverse proxy route, the dashboard remains reachable and explicitly reports the failing node as offline.
- Mounted at `/<SECRET_PATH_DASHBOARD>/` on the same domain with no login prompt, protected by a 64-hex capability URL, `access_log off` / `log_skip`, `Referrer-Policy: no-referrer`, and `X-Robots-Tag: noindex, nofollow`.

---

## 2. End-to-End Probe Model

Every dashboard probe check (`GET /api/probes` or `GET /api/overview` with `include_probes=1`) runs **six concurrent probes** (coalesced in-flight with an 8s TTL cache unless `?refresh=1`):

1. **Public / End-to-End MCP Handshake Probes (`notes_web`, `github`, & `travel`)**:
   - `_resolve_mcp_probe_target()` constructs `https://<host>/<SECRET_PATH_*>/mcp` when `MCP_PUBLIC_BASE_URL` is configured or when the request `Host` header passes strict RFC hostname validation and matches `MCP_ALLOWED_HOSTS` (or the configured `NOTES_SITE_DOMAIN` / `BLOG_SITE_DOMAIN` domain family), falling back to `http://127.0.0.1:8101/mcp`, `http://127.0.0.1:8102/mcp`, and `http://127.0.0.1:8104/mcp` otherwise to prevent `Host`-header SSRF and path leakage.
   - `_probe_mcp_endpoint()` opens a **fresh `httpx.AsyncClient`** with `Connection: close` (no connection pooling) so each probe measures a real **TCP handshake → TLS negotiation → CDN/Reverse Proxy → FastMCP Streamable HTTP → JSON-RPC `tools/list`** roundtrip.
   - A node reports `online: true` **only** if HTTP status is `200` and `result.tools` parses with `len(tools) > 0` (expected `9` tools for Notes & Web, `15` tools for GitHub, `7` tools for Travel).
   - **Telemetry Isolation**: Probes include `X-MCP-Probe-Token` derived from `SHA-256("mcp-probe:" + SECRET_PATH_DASHBOARD)` (or `INTERNAL_PROBE_TOKEN`), so `NOTES_INTERNAL_TOKEN` is never sent over external HTTPS and `tools/list` probes never pollute user activity logs (while `tools/call` events are always logged).

2. **Internal Diagnostics & Live Upstream Probes (`GET /internal/status`)**:
   - `notes_web` (`127.0.0.1:8101/internal/status`): returns server uptime, git commit SHA, cache hit/miss stats, Web routing call counts (`routing_stats`, `estimated_credits_saved_by_cache`), Keenable primary router state (`keenable`, displayed on the dashboard as `X searches · Y fetches`), Firecrawl multi-key slot balances & `billing_period_end` reset timestamps (300s TTL cache unless `?refresh_quota=1`, with negative overdrawn slots clamped to `0` in `total_remaining_credits`), and runs a **fresh, uncached** `list_shares` JSON-RPC call against SiYuan Share (`127.0.0.1:8081`). Also attaches top-level `keenable` diagnostics to `/api/probes`.
   - `github` (`127.0.0.1:8102/internal/status`): returns uptime, git commit SHA, and cached GitHub `core` / `search` rate-limit snapshots including Unix `reset` timestamps (300s TTL cache unless `?refresh_quota=1`).
   - `travel` (`127.0.0.1:8104/internal/status`): returns uptime, git commit SHA, LRU cache hit/miss stats, and cached SerpApi `/account.json` monthly quota snapshot including `plan_renewal_date` (falling back to optional `SERPAPI_RESET_DAY` when upstream returns `null`; 300s TTL cache unless `?refresh=1`, 0 search quota cost).

---

## 3. HTTP API Contract

All dashboard API paths use relative URLs (`./api/...`) from the capability root so reverse-proxy path rewriting stays transparent.

| Endpoint | Method | Purpose |
| :--- | :---: | :--- |
| `/` | `GET` | Self-contained single-page Apple Motion UI HTML (zero external CDNs, OS `prefers-color-scheme` theme & icon sync, CSP & `X-Frame-Options: DENY`). |
| `/icon-light.svg`, `/icon-dark.svg`, `/favicon.svg` | `GET` | Light, dark, and `prefers-color-scheme` adaptive SVG favicons (`Cache-Control: private, max-age=3600`). |
| `/apple-touch-icon.png`, `/apple-touch-icon-dark.png`, `/favicon.ico` | `GET` | Pure-Python rendered `180×180` full-bleed Apple Touch Icons (light/dark) and `32×32` `.ico` fallback (`Cache-Control: private, max-age=3600`). |
| `/healthz` | `GET` | Lightweight process health check (`{"ok": true, "service": "dashboard"}`) used by `deploy.sh`. |
| `/api/probes` | `GET` | Concurrent public MCP handshake & internal status/quota probes (8s TTL cache + in-flight coalescing; `?refresh=1` forces live refresh). |
| `/api/overview` | `GET` | Query params: `range` (`1h`/`24h`/`7d`/`30d`), `service` (`all`/`notes_web`/`github`/`travel`), `include_probes` (`0` for fast SQL-only KPI/series switching, default `1`), `refresh_quota` (`1`). Returns `overview` (`kpis` with `tools/call`-scoped latencies/tokens, Firecrawl + billable SerpApi-only `credits_used`/`firecrawl_credits_used`/`serpapi_credits_used`/`est_credits_saved`/`est_credits_saved_by_cache`/`est_credits_saved_by_routing`, `web_cache_rate`, and `zero_credit_web_rate`; `series` with clock-aligned `bucket_seconds` (`1m`/`15m`/`2h`/`12h`), raw Unix `timestamps`, combined `credits`, `firecrawl_credits`, and `serpapi_credits`; `domains`; `top_tools`). |
| `/api/logs` | `GET` | Query params: `limit` (`1..100`, default `20`), `before_id`, `after_id` (skips `COUNT(*)`), `service`, `filter` (`all`/`call`/`error`), `q`. Includes `provider` and `routing_credits_saved` per event. Supports 3s `after_id` live polling and `before_id` history pagination. |

---

## 4. SQLite WAL Telemetry & Retention

`common/telemetry.py` stores MCP call telemetry in `TELEMETRY_DB_PATH` (default `/opt/personal-mcp/data/telemetry.db` when deployed) using `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;` so `notes_web`, `github_personal`, `travel_serpapi`, and `dashboard` safely share one database concurrently.

- **BM25 Unwrapping**: `MCPTelemetryMiddleware` inspects JSON-RPC `tools/call` payloads; when `name == "call_tool"`, it extracts the underlying target `tool_name`, marks `is_bm25 = 1`, and redacts sensitive argument keys (`token`, `secret`, `password`, `api_key`, `pat`, `cookie`) before storing `args_preview`.
- **Firecrawl Credit Accuracy, Router Savings & Job Deduplication**: `MCPTelemetryMiddleware` collects request-scoped telemetry via `ContextVar` (`record_call_telemetry` in `common/guard.py`)—falling back to `_inspect_jsonrpc_response` for backward compatibility—so SQLite records exact `firecrawl_credits`, `routing_credits_saved`, `provider`, and `cache_hit` while normal tool JSON payloads stay denoised (omitting verbose `credit_usage`/`serpapi_usage` blocks), and persists `scope="job_total"` cumulative credits per `job_id` in `firecrawl_job_credits` when applicable.
- **Token Estimation**: `estimate_tokens()` uses a compiled C-backed regex CJK/ASCII mixed heuristic (`cjk_chars * 0.65 + other_chars * 0.25`) executed off the asyncio event loop.
- **Automatic Pruning**: Every 200 writes (and on startup), `TelemetryStore.prune()` deletes events older than `TELEMETRY_RETENTION_DAYS` (default `90`) and trims oldest rows above `TELEMETRY_MAX_EVENTS` (default `50000`).

### Operations & Backup

```bash
# Inspect row count & database size
sqlite3 /opt/personal-mcp/data/telemetry.db "SELECT COUNT(*), MIN(datetime(ts,'unixepoch')), MAX(datetime(ts,'unixepoch')) FROM events;"

# Safe online WAL backup
sqlite3 /opt/personal-mcp/data/telemetry.db ".backup /tmp/telemetry-backup.db"
```
