# Probe & Analytics Dashboard Architecture

Documentation for [servers/dashboard.py](../servers/dashboard.py), [common/telemetry.py](../common/telemetry.py), and [common/guard.py](../common/guard.py). Visual tokens, motion curves, and accessibility requirements live in [DESIGN_SYSTEM.md](../DESIGN_SYSTEM.md).

---

## 1. Independent Process Design (`127.0.0.1:8103`)

The dashboard runs as an isolated Starlette + Uvicorn process (`mcp-dashboard.service`) rather than being mounted inside `servers.notes_web` or `servers.github_personal`:

- If either MCP server process crashes, hangs, or fails its reverse proxy route, the dashboard remains reachable and explicitly reports the failing node as offline.
- Mounted at `/<SECRET_PATH_DASHBOARD>/` on the same domain with no login prompt, protected by a 64-hex capability URL, `access_log off` / `log_skip`, `Referrer-Policy: no-referrer`, and `X-Robots-Tag: noindex, nofollow`.

---

## 2. End-to-End Probe Model

Every dashboard overview check (`GET /api/overview`) runs **four concurrent probes**:

1. **Public / End-to-End MCP Handshake Probes (`notes_web` & `github`)**:
   - `_resolve_mcp_probe_target()` constructs `https://<host>/<SECRET_PATH_*>/mcp` when accessed via a public host with configured secret paths (or `MCP_PUBLIC_BASE_URL` if overridden), falling back to `http://127.0.0.1:8101/mcp` and `http://127.0.0.1:8102/mcp` in local development.
   - `_probe_mcp_endpoint()` opens a **fresh `httpx.AsyncClient`** with `Connection: close` (no connection pooling) so each probe measures a real **TCP handshake → TLS negotiation → CDN/Reverse Proxy → FastMCP Streamable HTTP → JSON-RPC `tools/list`** roundtrip.
   - A node reports `online: true` **only** if HTTP status is `200` and `result.tools` parses with `len(tools) > 0` (expected `8` tools for Notes & Web, `13` tools for GitHub Personal).
   - **Telemetry Isolation**: Probes include `X-MCP-Probe-Token` derived from `SHA-256("mcp-probe:" + SECRET_PATH_DASHBOARD)` (or `INTERNAL_PROBE_TOKEN`), so `NOTES_INTERNAL_TOKEN` is never sent over external HTTPS and probes never pollute user activity logs.

2. **Internal Diagnostics & Live Upstream Probes (`GET /internal/status`)**:
   - `notes_web` (`127.0.0.1:8101/internal/status`): returns server uptime, git commit SHA, cache hit/miss stats, Firecrawl multi-key slot balances (300s TTL cache unless `?refresh_quota=1`), and runs a **fresh, uncached** `list_shares` JSON-RPC call against SiYuan Share (`127.0.0.1:8081`).
   - `github` (`127.0.0.1:8102/internal/status`): returns uptime, git commit SHA, and cached GitHub `core` / `search` rate-limit snapshots (300s TTL cache unless `?refresh_quota=1`).

---

## 3. HTTP API Contract

All dashboard API paths use relative URLs (`./api/...`) from the capability root so reverse-proxy path rewriting stays transparent.

| Endpoint | Method | Purpose |
| :--- | :---: | :--- |
| `/` | `GET` | Self-contained single-page Apple Motion UI HTML (zero external CDNs). |
| `/healthz` | `GET` | Lightweight process health check (`{"ok": true, "service": "dashboard"}`) used by `deploy.sh`. |
| `/api/overview` | `GET` | Query params: `range` (`1h`/`24h`/`7d`/`30d`), `service` (`all`/`notes_web`/`github`), `refresh_quota` (`1` to bypass 300s quota caches). Returns `probed_at`, `probes`, `firecrawl_pool`, and `overview` (`kpis`, `series` with raw Unix `timestamps`, `domains`, `top_tools`). |
| `/api/logs` | `GET` | Query params: `limit` (`1..100`, default `20`), `before_id`, `after_id`, `service`, `filter` (`all`/`call`/`error`), `q`. Supports 3s `after_id` live polling and `before_id` history pagination. |

---

## 4. SQLite WAL Telemetry & Retention

`common/telemetry.py` stores MCP call telemetry in `TELEMETRY_DB_PATH` (default `/opt/personal-mcp/data/telemetry.db` when deployed) using `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;` so `notes_web`, `github_personal`, and `dashboard` safely share one database concurrently.

- **BM25 Unwrapping**: `MCPTelemetryMiddleware` inspects JSON-RPC `tools/call` payloads; when `name == "call_tool"`, it extracts the underlying target `tool_name`, marks `is_bm25 = 1`, and redacts sensitive argument keys (`token`, `secret`, `password`, `api_key`, `pat`, `cookie`) before storing `args_preview`.
- **Firecrawl Credit Accuracy & Job Deduplication**: `MCPTelemetryMiddleware` extracts `credit_usage` from `structuredContent` first (falling back to `content` text blocks only when `structuredContent` is absent) to prevent FastMCP 3.x mirror double-counting, and deduplicates `scope="job_total"` credits by `job_id` delta across repeated crawl/batch status polls.
- **Token Estimation**: `estimate_tokens()` uses a zero-dependency CJK/ASCII mixed heuristic (`cjk_chars * 0.65 + other_chars * 0.25`) on both JSON-RPC inputs and returned tool outputs.
- **Automatic Pruning**: Every 200 writes (and on startup), `TelemetryStore.prune()` deletes events older than `TELEMETRY_RETENTION_DAYS` (default `90`) and trims oldest rows above `TELEMETRY_MAX_EVENTS` (default `50000`).

### Operations & Backup

```bash
# Inspect row count & database size
sqlite3 /opt/personal-mcp/data/telemetry.db "SELECT COUNT(*), MIN(datetime(ts,'unixepoch')), MAX(datetime(ts,'unixepoch')) FROM events;"

# Safe online WAL backup
sqlite3 /opt/personal-mcp/data/telemetry.db ".backup /tmp/telemetry-backup.db"
```
