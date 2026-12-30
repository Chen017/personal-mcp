# Maintenance & Engineering Guide

This guide documents repository layout, module ownership, architectural invariants, CI/CD workflows, and security checklists for maintainers and coding agents. See [AGENTS.md](../AGENTS.md) for the root engineering contract and [DESIGN_SYSTEM.md](../DESIGN_SYSTEM.md) for the dashboard UI contract.

---

## Repository Structure

```text
.
├── .github/workflows/
│   ├── ci.yml                      # Ruff lint & format, mypy, compileall, bash -n, pytest (3.11 & 3.12)
│   ├── deploy.yml                  # Manual workflow_dispatch: runs ci.yml then deploys via SSH
│   └── release.yml                 # SemVer tag/manual release: runs ci.yml, packages tar.gz/zip + SHA256SUMS
├── common/
│   ├── mcp_runtime.py              # Shared Git SHA lookup, event-loop httpx client pool & stateless FastMCP app factory
│   ├── utils.py                    # Ignored tree patterns, URL normalization/encoding, outline/quality helpers
│   ├── firecrawl_pool.py           # Firecrawl sticky failover key pool, cooldown tracker & burst credit ledger
│   ├── serpapi_pool.py             # SerpApi sticky failover key pool, cooldown tracker & error classifier
│   ├── github_helpers.py           # Pure GitHub write guardrails, syntax pre-checks, patch matching & receipts
│   ├── keenable.py                 # Keenable Search/Fetch HTTP client & non-blocking cooldown circuit breaker
│   ├── web_router.py               # SSRF-safe dynamic remote PDF detector (redirect/HEAD/Range %PDF- probe)
│   ├── telemetry.py                # Shared SQLite WAL store, CJK/ASCII token estimation, pruning & query APIs
│   └── guard.py                    # Streaming-safe ASGI telemetry middleware, BM25 unwrap & probe token check
├── deploy/
│   ├── deploy.sh                   # Idempotent Debian/Ubuntu setup & update script (LF only)
│   ├── caddy/Caddyfile.example     # Caddy template with log_skip, security headers & flush_interval -1
│   ├── nginx/mcp.example.com.conf  # Nginx template with access_log off, dashboard proxy & proxy_buffering off
│   └── systemd/
│       ├── mcp-notes-web.service   # Systemd unit for servers.notes_web (:8101)
│       ├── mcp-github.service      # Systemd unit for servers.github_personal (:8102)
│       ├── mcp-travel.service      # Systemd unit for servers.travel_serpapi (:8104)
│       └── mcp-dashboard.service   # Systemd unit for servers.dashboard (:8103)
├── docs/
│   ├── 1PANEL.md                   # Production 1Panel + OpenResty + Cloudflare deployment guide
│   ├── DASHBOARD.md                # Dashboard architecture, public handshake probes & SQLite WAL operations
│   ├── GEMINI_SETUP.md             # Token setup, Gemini registration, Saved Info cards & checks
│   └── MAINTENANCE.md              # This file
├── servers/
│   ├── notes_web.py                # Server 1: SiYuan Notes RPC wrapper (6) + Smart Web Router (5)
│   ├── github_personal.py          # Server 2: GitHub REST API wrapper (31)
│   ├── travel_serpapi.py           # Server 3: Travel & SerpApi Google Flights/Hotels wrapper (9)
│   └── dashboard.py                # Server 4: Independent probe & analytics dashboard (:8103)
├── tests/
│   ├── test_bm25_recall.py              # Tool counts, annotations, BM25 recall, mock integration & HTTP smoke
│   ├── test_firecrawl_key_pool.py       # Multi-key sticky failover, cooldowns, and job affinity
│   ├── test_serpapi_key_pool.py         # SerpApi multi-key sticky failover, quota recovery & dashboard slots
│   ├── test_github_hardening.py         # GitHub syntax pre-checks, patch guards, rate limits & write safety
│   ├── test_mcp_runtime.py              # Shared LoopClientPool, Git SHA lookup & stateless app lifecycle
│   ├── test_notes_web_formatting.py     # Old-Reddit/table cleanup, collapsed-code hints & burst gap defaults
│   ├── test_web_router.py               # Keenable primary routing, Firecrawl fallback, dynamic PDF probe & schema migration
│   ├── test_reliability_and_ux_polish.py# Burst ledger, single-flight, quality guard, URL encoding & receipts
│   ├── test_travel_serpapi.py           # Travel & SerpApi mock integration, validation, cache & single-flight
│   ├── test_telemetry_and_dashboard.py  # SQLite WAL, token estimation, middleware, public probes & dashboard UI
│   └── test_repo_hygiene.py             # Markdown link checks, LF enforcement, and PII/desensitization guard
├── AGENTS.md
├── DESIGN_SYSTEM.md
├── .env.example
├── .gitattributes
├── LICENSE
├── pyproject.toml
├── uv.lock
├── README.md
└── README_zh_CN.md
```

---

## Module Ownership & Data Flow

| Module | Ownership & Responsibility |
| :--- | :--- |
| [servers/notes_web.py](../servers/notes_web.py) | Exposes 10 pinned/BM25 MCP tools (11 backend: 6 Notes + 5 Web; 8 pinned + `search_tools` / `call_tool`, with `web_search` demoted to BM25 fallback) over `:8101/mcp` plus `/internal/status` (routing stats, Keenable state, Firecrawl slot cache + live uncached SiYuan `list_shares` probe). |
| [servers/github_personal.py](../servers/github_personal.py) | Exposes 15 pinned/BM25 MCP tools over `:8102/mcp` plus `/internal/status` (uptime, git SHA, GitHub `core`/`search` rate limits). |
| [servers/travel_serpapi.py](../servers/travel_serpapi.py) | Exposes 7 pinned/BM25 MCP tools (9 backend) over `:8104/mcp` plus `/internal/status` (uptime, git SHA, LRU cache stats, 300s cached SerpApi `/account.json` snapshot). |
| [servers/dashboard.py](../servers/dashboard.py) | Independent Starlette UI & API server (`:8103`); executes fresh-connection public MCP `tools/list` handshake probes and serves SQLite metrics/logs. |
| [common/guard.py](../common/guard.py) | ASGI `MCPTelemetryMiddleware` + request-scoped `ContextVar` telemetry collector (`record_call_telemetry`): decouples SQLite credit/provider accounting from model-facing JSON payloads, tees streams safely, unwraps BM25 `call_tool`, and isolates `X-MCP-Probe-Token`. |
| [common/telemetry.py](../common/telemetry.py) | SQLite WAL store (`events`), CJK/ASCII token heuristics, `1h`/`24h`/`7d`/`30d` series aggregation, `after_id`/`before_id` log pagination, retention pruning. |
| [common/mcp_runtime.py](../common/mcp_runtime.py) | Shared Git short SHA cache, event-loop `httpx.AsyncClient` pool (`LoopClientPool`), and stateless FastMCP HTTP app factory (`create_mcp_http_app`). |
| [common/firecrawl_pool.py](../common/firecrawl_pool.py) | Sticky Firecrawl API key failover pool, cooldown tracking, and burst credit usage ledger. |
| [common/serpapi_pool.py](../common/serpapi_pool.py) | Sticky SerpApi API key failover pool, cooldown tracking, and HTTP/JSON quota error classification. |
| [common/github_helpers.py](../common/github_helpers.py) | Pure GitHub syntax pre-checks, patch-miss diagnostics, overwrite guardrails, delete tree builders, and change receipts. |
| [common/utils.py](../common/utils.py) | Shared text slicing, Markdown outline extraction, anti-bot quality warnings, URL normalization, and `httpx` error formatting. |

---

## Architectural Boundaries & Design Decisions

### 1. Why `servers/notes_web.py` Wraps SiYuan Notes Directly Instead of `create_proxy()`
The SiYuan Share MCP backend is stateless POST-only JSON-RPC (`GET`/`DELETE` return `405`) and enforces short-lived OAuth 2.1 access tokens externally. Direct `httpx.AsyncClient` RPC calls with a localhost-only `X-MCP-Internal-Token`:
- Avoid OAuth refresh drops;
- Let us write clean bilingual docstrings and English BM25 `Keywords:` lines on every wrapped tool;
- Keep upstream connection failures isolated (`isError=True` instead of crashing the server).

### 2. Why All 7 GitHub Write Tools Are Pinned in `always_visible`
Keeping all 7 write tools directly exposed in `always_visible` avoids an extra `search_tools` round-trip and lets them carry dedicated non-idempotent annotations (`readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=False`, `openWorldHint=False`)—preventing repetitive host confirmation dialogs in Gemini chat/Tasks while ensuring hosts do not blindly retry non-idempotent mutations on timeout. Server-side safety is enforced by `GITHUB_ALLOWED_WRITE_OWNERS` (fail-closed if empty) plus large-file truncation guards.

### 3. Why `SERVER_INSTRUCTIONS` Stays Positive While Saved Info Enforces Restraint
Gemini's pre-router evaluates App name, `instructions`, and exposed tool descriptions **before** built-in web search or Saved Info run. Putting negative clauses (`ONLY invoke...`, `Do NOT use...`, `only when built-in browsing fails`) inside `SERVER_INSTRUCTIONS` causes the pre-router to skip mounting the MCP server on turn 1. Keep `SERVER_INSTRUCTIONS` purely descriptive and positive; place restraint rules (such as avoiding unsolicited notes lookups) in client-side Saved Info.

### 4. Smart Web Routing (Keenable Primary + Firecrawl Fallback), Cache & Quality Guard
`web_search`, `web_scrape`, and `web_batch_scrape` implement a Facade router:
- **`web_search` (BM25 Hidden Fallback)**: Demoted from `PINNED_TOOLS` so built-in search runs first. When `provider="auto"` and `tbs` is non-empty (`qdr:*`, `sbd:1`, or combos like `sbd:1,qdr:w`), routes directly to Firecrawl `/search` (degrading to Keenable with `recency_warning` only if Firecrawl fails). Without `tbs`, defaults to Keenable Search (`disable_cards=True`, `snippet_max_length=800`, optional `objective`, no silent `published_after` stripping) with automatic Firecrawl failover on errors, 0 results, or ignored `site:`/quoted phrases. Uses tiered `WEB_SEARCH_CACHE_TTL_SECONDS` (default `300s`) and bypasses cache reads (`TTL=0`) for `qdr:h`, `qdr:d`, and `sbd:1`.
- **`web_scrape` & `web_batch_scrape`**: Auto-detect `.pdf` URLs plus dynamic PDF download links via `probe_remote_pdf()` and route PDFs directly to remote Firecrawl PDF parsing. Non-PDF pages try Keenable Fetch first (0 Firecrawl credits, with built-in `reddit.com` Firecrawl-unsupported protection so Reddit stays on Keenable), inspect results with `detect_low_quality_scrape()`, silently upgrade truncated (`>=49.5k` chars / `truncated=True`) or code-block-collapsed Keenable pages to Firecrawl (gracefully downgrading back to Keenable Markdown + `keenable_truncated_warning` if Firecrawl fails), and auto-apply `waitFor=2000` when escalating empty/SPA loading shells. `web_scrape` surfaces `discovered_pdf_links` on `offset=0`, and `web_batch_scrape` reports top-level `unreadable_urls` and `truncated_urls`.
- **Zero-Credit Local Cache Pagination & Decoupled Telemetry**: Qualified web/PDF Markdown is cached in an LRU + TTL memory store (`WEB_CACHE_TTL_SECONDS=1800`) for 0-credit `offset` / `outline` / `find_keyword` pagination. Normal web and SerpApi tools omit verbose `credit_usage`/`serpapi_usage` objects (returning only a clean top-level `provider` and optional `provider_notice`), while recording exact credits, routing savings, and cache hits via request-scoped `ContextVar` telemetry (`common/guard.py`).

### 5. Server-Side Patching, Change Receipts & Actions Log Redirect Safety
- **Server-side patching (`gh_patch_files`)**: Large files (e.g., 100+ KB JS/CSS) exceed LLM single-turn output limits if passed whole. `gh_patch_files` fetches full file bytes on the server, decodes strictly as UTF-8 (never `errors="replace"` on writes), enforces single unique matches (with closest-match/location diagnostics on miss/ambiguity), preserves CRLF/LF line endings and git file modes (`100644`/`100755`), supports `expected_head_sha` and `dry_run`, and returns a unified diff summary.
- **Large-file overwrite guardrails, slug validation, receipts & atomic deletes**: All GitHub tools strictly validate `owner`/`repo` slugs (`validate_github_slug`) and URL-encode path segments to prevent `../` write-allowlist traversal. `gh_create_or_update_file` and `gh_push_multiple_files` block overwriting files `>= 50 KB` or sharply shrinking/placeholder-truncated files `>= 20 KB` unless `allow_large_overwrite=True`; `gh_push_multiple_files` also supports `expected_head_sha`, `dry_run`, and `delete_paths` (`sha: None`). All 7 write tools return a normalized `change_receipt` and surface `rate_limit_warning` when `X-RateLimit-Remaining` drops below `GITHUB_RATE_LIMIT_WARN_THRESHOLD`.
- **Actions failure log redirect isolation**: `gh_get_workflow_run_jobs` queries `/actions/jobs/{job_id}/logs` without auto-redirecting, then follows GitHub's `302 Location` via a separate unauthenticated `httpx.AsyncClient` so `GITHUB_PAT` is never forwarded to external blob storage hosts, retaining trailing error lines via `truncate_tail`.

### 6. SQLite WAL Telemetry, Public End-to-End Probing & Zero-CDN UI
- Telemetry writes and dashboard queries share one SQLite WAL file (`common/telemetry.py`) with automatic `90d` / `50,000`-row retention pruning.
- `servers/dashboard.py` checks public availability by issuing a fresh-connection HTTPS `tools/list` handshake against the configured capability URLs (`10` / `15` / `7` tools check) while keeping `SiYuan Share` on a live uncached localhost RPC probe.
- Probe tokens are derived from `SECRET_PATH_DASHBOARD` (or `INTERNAL_PROBE_TOKEN`) so `NOTES_INTERNAL_TOKEN` never leaves localhost. See [DASHBOARD.md](DASHBOARD.md) and [DESIGN_SYSTEM.md](../DESIGN_SYSTEM.md) for full details.

### 7. Versioned Releases & SemVer Tag Contract
[release.yml](../.github/workflows/release.yml) requires `[project].version` in [pyproject.toml](../pyproject.toml) to follow strict `X.Y.Z` SemVer and match pushed `vX.Y.Z` tags before publishing `.tar.gz`, `.zip`, and `SHA256SUMS.txt` release assets.

---

## Development & Verification Commands

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy common servers
uv run python -m compileall -q common servers tests
uv run pytest -v
```

On Linux/macOS or Git Bash, also validate shell syntax:
```bash
bash -n deploy/deploy.sh
```

---

## CI/CD Workflows

| Workflow | Trigger | Purpose |
| :--- | :--- | :--- |
| [ci.yml](../.github/workflows/ci.yml) | `push` to `main`, `pull_request` to `main`, `workflow_dispatch`, `workflow_call` | Runs Ruff lint & format checks, `mypy` type checks, Python bytecode compilation, `bash -n deploy/deploy.sh`, and `pytest` on Python `3.11` and `3.12`. |
| [deploy.yml](../.github/workflows/deploy.yml) | Manual `workflow_dispatch` | Re-runs `ci.yml`, then connects via SSH (`HOST`, `PORT`, `USERNAME`, `SSH_KEY` repository secrets) to fast-forward `/opt/personal-mcp` and run `NON_INTERACTIVE=1 bash deploy/deploy.sh`. |
| [release.yml](../.github/workflows/release.yml) | `push` tag `v*`, manual `workflow_dispatch` | Re-runs `ci.yml`, validates SemVer tag against `pyproject.toml`, packages deterministic `tar.gz`/`zip` + `SHA256SUMS.txt`, and publishes a GitHub Release. |

---

## Security Checklist

- Never commit `.env`, `.venv/`, or `data/*.db*`.
- Keep `access_log off;` (Nginx/OpenResty) or `log_skip` (Caddy) on all four 64-hex capability endpoints so path tokens are never written to disk logs.
- Keep `Referrer-Policy: no-referrer` and `X-Robots-Tag: noindex, nofollow` on `/<SECRET_PATH_DASHBOARD>/`.
- Keep `proxy_buffering off;` (Nginx/OpenResty) / `flush_interval -1` (Caddy) for Streamable HTTP streaming compatibility.
- On the public SiYuan Share virtual host, reject or strip external `X-MCP-Internal-Token` headers.
- Keep `GITHUB_ALLOWED_WRITE_OWNERS` restricted to your own account(s) and keep `FIRECRAWL_ALLOW_PRIVATE_URLS=false` unless targeting a trusted local Firecrawl instance.
- Keep `systemd` hardening (`NoNewPrivileges=true`, `ProtectSystem=full`, `PrivateTmp=true`, `MemoryMax=512M`) and `chmod 700 data/` active on VPS deployments.
