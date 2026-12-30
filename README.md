<h1 align="center">Personal MCP Suite</h1>

<p align="center">
  Self-hosted triple <strong>FastMCP</strong> servers (Personal Notes + Keenable Primary / Firecrawl v2 Web &amp; PDF + GitHub + Travel SerpApi) with <strong>BM25 tool folding</strong>, <strong>Stateless Streamable HTTP</strong>, and an independent <strong>Apple Motion Probe &amp; Analytics Dashboard</strong>, built for Google Gemini Custom Apps, Antigravity 2.0, and standard MCP clients.
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README_zh_CN.md">简体中文</a>
</p>

<p align="center">
  <a href="https://github.com/Chen017/personal-mcp/actions/workflows/ci.yml"><img src="https://github.com/Chen017/personal-mcp/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-%3E%3D3.11-3776ab.svg" alt="Python >= 3.11">
  <img src="https://img.shields.io/badge/FastMCP-4.x-10b981.svg" alt="FastMCP 4.x">
</p>

---

## ✨ Why This Exists

Connecting personal tools to cloud AI clients (such as Gemini Web & iOS Custom Apps or Antigravity 2.0) often runs into three practical bottlenecks:

1. **OAuth refresh drops on mobile & session expiry**: Stateful HTTP sessions and consumer OAuth connectors frequently lose sessions after idle periods or service restarts.
2. **Router isolation & tool bloat**: Exposing 30–40+ tools across multiple connectors bloats context schemas and lowers selection accuracy, while splitting closely related knowledge/web tools prevents fallback scraping inside the same conversation.
3. **Unbounded page dumps & unsafe write delegation**: Raw web scrapes or large files blow up context windows, while unbounded write tools risk accidental overwrites or cross-repo mutations without server-side guardrails.

This repository solves those with three isolated, stateless FastMCP servers behind capability URLs and reverse-proxy log redaction.

---

## 🏗️ Architecture

```text
               Gemini (Web / iOS), Antigravity 2.0, or any MCP Client
                                         │
                         HTTPS POST (Stateless JSON-RPC 2.0)
                                         ▼
                       Reverse Proxy (Nginx / Caddy + TLS)
                   ├── /<SECRET_PATH_NOTES>/mcp  ──► 127.0.0.1:8101/mcp (access_log off)
                   ├── /<SECRET_PATH_GITHUB>/mcp ──► 127.0.0.1:8102/mcp (access_log off)
                   ├── /<SECRET_PATH_TRAVEL>/mcp ──► 127.0.0.1:8104/mcp (access_log off)
                   └── /<SECRET_PATH_DASHBOARD>/ ──► 127.0.0.1:8103/    (no-referrer, noindex)
                                         │
           ┌─────────────────────────────┼─────────────────────────────┐
           ▼                             ▼                             ▼
┌──────────────────────────────┐ ┌──────────────────────────────┐ ┌──────────────────────────────┐
│ MCP 1: Notes & Web (:8101)   │ │ MCP 2: GitHub (:8102)        │ │ MCP 3: Travel (:8104)        │
│ systemd: mcp-notes-web       │ │ systemd: mcp-github          │ │ systemd: mcp-travel          │
│                              │ │                              │ │                              │
│ • 11 tools -> 10 exposed     │ │ • 31 tools -> 15 exposed     │ │ • 9 tools -> 7 exposed       │
│ • SiYuan RPC + Keenable/FC   │ │ • GitHub REST API + PAT      │ │ • SerpApi Flights & Hotels   │
│ • ASGI telemetry middleware  │ │ • ASGI telemetry middleware  │ │ • ASGI telemetry middleware  │
└──────┬───────────────┬───────┘ └──────────────┬───────────────┘ └──────────────┬───────────────┘
       │               └────────────────────────┼────────────────────────────────┘
       ▼ (Localhost, header stripped)           ▼
┌──────────────────────────────┐ ┌──────────────────────────────┐
│ Optional: SiYuan Share :8081 │ │ Shared SQLite WAL (events)   │
└──────────────────────────────┘ └──────────────┬───────────────┘
                                                ▲
                                 ┌──────────────┴───────────────┐
                                 │ Dashboard (:8103)            │
                                 │ systemd: mcp-dashboard       │
                                 │                              │
                                 │ • Zero-CDN Apple Motion UI   │
                                 │ • Public HTTPS + MCP probes  │
                                 │ • 3-domain analytics & logs  │
                                 └──────────────────────────────┘
```

### Tool Inventory & Exposure Policy

| Server | Port | Exposed (`list_tools`) | Backend Total | Pinned Tools (`always_visible`) | BM25 Hidden Tools (`search_tools` + `call_tool`) |
| :--- | :---: | :---: | :---: | :--- | :--- |
| **Notes & Web Scraper** (`servers.notes_web`) | `127.0.0.1:8101` | **10** | **11** | `notes_list_shares`, `notes_get_share_tree`, `notes_search_notes`, `notes_read_document`, `notes_batch_read`, `web_scrape`, `web_batch_scrape`, `web_map` | `notes_get_document_outline`, `web_search`, `web_check_credit_usage` |
| **GitHub** (`servers.github_personal`) | `127.0.0.1:8102` | **15** | **31** | **6 Read**: `gh_list_repos`, `gh_get_repo_tree`, `gh_get_file_contents`, `gh_search_code`, `gh_fetch_directory_bundle`, `gh_check_ci`<br>**7 Write (`idempotentHint=False`, low-friction)**: `gh_create_or_update_file`, `gh_patch_files`, `gh_create_pull_request`, `gh_create_branch`, `gh_push_multiple_files`, `gh_create_issue`, `gh_comment_issue_or_pr` | **14 Read / Download + 4 Cleanup / Merge Write**: `gh_get_repo_info`, `gh_list_branches`, `gh_list_commits`, `gh_get_commit_diff`, `gh_compare_commits`, `gh_list_issues`, `gh_get_issue`, `gh_list_pull_requests`, `gh_get_pull_request_detail`, `gh_search_my_issues_and_prs`, `gh_list_releases`, `gh_list_workflow_runs`, `gh_get_workflow_run_jobs`, `gh_get_archive_download_url`, `gh_delete_branch`, `gh_update_issue`, `gh_update_pull_request`, `gh_merge_pull_request` |
| **Travel & Scholar** (`servers.travel_serpapi`) | `127.0.0.1:8104` | **7** | **9** | **5 Read (`readOnlyHint=True`)**: `flights_search`, `flights_get_return_flights`, `flights_get_booking_options`, `hotels_search`, `hotels_get_property_details` | **4 Read / Diagnostics**: `hotels_price_calendar`, `hotels_get_reviews`, `serpapi_raw_search`, `serpapi_check_account` |

---

## 🛡️ Key Engineering Safeguards

- **Stateless Streamable HTTP (`stateless_http=True`)**: Every JSON-RPC call is self-contained with zero in-memory session affinity, preventing `404 Session terminated` errors across mobile reconnects or `systemd` restarts.
- **Low-Friction Pinned Writes with Server-Side Guardrails**: All 7 GitHub mutating tools stay pinned in `always_visible` with low-friction, non-idempotent annotations (`readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=False`, `openWorldHint=False`) to avoid repetitive UI approval dialogs while preventing unsafe auto-retries, enforced server-side by `GITHUB_ALLOWED_WRITE_OWNERS` (fail-closed if unconfigured).
- **Server-Side Patching, Receipts & Overwrite Guardrails**: `gh_patch_files` fetches full existing files server-side and applies strict unique search-and-replace edits or standard `unified_diff` patches in a single atomic commit (with closest-match/line-location diagnostics on miss/ambiguity and preserved CRLF/LF and file modes) without requiring the LLM to output entire large files; `gh_create_or_update_file` and `gh_push_multiple_files` block accidental large-file truncation overwrites unless `allow_large_overwrite=True` and support atomic file deletions via `delete_paths`; all 7 write tools return a structured `change_receipt` and passive `rate_limit_warning` when GitHub quota runs low.
- **High-Fidelity Web Router & Anti-Hallucination Aids (`web_scrape`, `web_batch_scrape`, `web_map`, hidden fallback `web_search`)**: `web_search` is demoted to a BM25 fallback tool so built-in search runs first; when called with `tbs` (`qdr:*`, `sbd:1`, or combos), `provider="auto"` routes directly to Firecrawl `/search` (bypassing cache for `qdr:h`/`qdr:d`/`sbd:1`), while general fallback uses Keenable (`disable_cards=True`, 800-char snippets, optional `objective`). `web_scrape` and `web_batch_scrape` route PDFs to Firecrawl, keep `reddit.com` isolated on Keenable, silently upgrade truncated or code-block-collapsed Keenable pages to Firecrawl (with graceful downgrade on Firecrawl failure), auto-apply `waitFor=2000` on SPA shell escalations, and surface `discovered_pdf_links`, `unreadable_urls`, and `truncated_urls`.
- **Tiered Local Cache Pagination, Single-Flight & Quality Guard**: `web_scrape`, `web_map`, and `web_batch_scrape` reuse a normalized-URL LRU + TTL memory store (`WEB_CACHE_TTL_SECONDS=1800`) while `web_search` uses a shorter `WEB_SEARCH_CACHE_TTL_SECONDS=300` TTL (bypassed on `qdr:h`/`qdr:d`/`sbd:1`). Low-quality/anti-bot responses emit `quality_warning` without polluting the cache, while `offset`, TOC `outline`, and `find_keyword` read long webpages and PDFs at **0 extra credits** (capped at `MAX_SINGLE_READ_CHARS=32000`).
- **Multi-Key Firecrawl & SerpApi Sticky Failover**: Configure `FIRECRAWL_API_KEYS=fc-key1,fc-key2,fc-key3` (compatible with single `FIRECRAWL_API_KEY`) and `SERPAPI_API_KEYS=key1,key2,key3` (compatible with single `SERPAPI_API_KEY`) to automatically fall back across accounts on quota exhaustion, invalid keys, or rate limits (`402`/`401`/`403`/`429`), with multi-account balance aggregation in `web_check_credit_usage`, `serpapi_check_account`, and the dashboard.
- **Decoupled `ContextVar` Telemetry & Denoised Payloads**: Normal web and SerpApi tools omit verbose billing objects (`credit_usage`, `credits_note`, `serpapi_usage`) from LLM-facing responses—returning only a clean top-level `provider` (for minimal provider-only footers) and optional `provider_notice`—while recording exact credits, routing savings, and cache hits to SQLite via request-scoped `ContextVar` telemetry for the dashboard.
- **Soft Guardrails Without Dead-Ends**: `web_search` is hard-capped at `limit <= 10` without `scrapeOptions` (`0` Firecrawl credits via Keenable, or `2` credits on Firecrawl fallback; repeat non-freshness queries hit the `300s` local cache); `web_batch_scrape` pauses and returns `needs_confirmation=True` above `BATCH_SOFT_MAX_URLS` unless `confirm_large=True` is passed.
- **Privacy & Log Redaction**: Capability URLs use 64-hex random paths paired with `access_log off` (Nginx) / `log_skip` (Caddy) and `proxy_buffering off`.
- **Independent Probe & Analytics Dashboard**: Dedicated `servers.dashboard` (`:8103`) shares a SQLite WAL event store with all three MCP servers (`1h`/`24h`/`7d`/`30d` trends, 3-domain estimated I/O tokens, Firecrawl credits & key-pool balances, SerpApi & GitHub quotas, live 3s activity log, and fresh-connection public HTTPS + MCP handshake probes). See [docs/DASHBOARD.md](docs/DASHBOARD.md) and [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md).

---

## 🚀 Quick Start (Debian / Ubuntu)

### 1. One-Command Install & Update

```bash
curl -fsSL https://raw.githubusercontent.com/Chen017/personal-mcp/main/deploy/deploy.sh | bash
```

The idempotent script installs `uv`, syncs Python dependencies into `/opt/personal-mcp`, creates `.env` (`chmod 600`) with generated random secrets on first run, installs and starts `mcp-notes-web.service`, `mcp-github.service`, `mcp-travel.service`, and `mcp-dashboard.service`, verifies HTTP `200` on ports `8101`, `8102`, `8104`, and `8103/healthz`, and prints ready-to-use Nginx/Caddy snippets. Re-run `bash /opt/personal-mcp/deploy/deploy.sh` anytime to pull updates without overwriting `.env`.

### 2. Configure Secrets & Reverse Proxy

1. Edit `/opt/personal-mcp/.env` (see [.env.example](.env.example)):
   - Set `GITHUB_PAT`, `GITHUB_DEFAULT_OWNER`, and `GITHUB_ALLOWED_WRITE_OWNERS`.
   - Optionally set `KEENABLE_API_KEY` (default works in free keyless mode; Firecrawl handles fallback, PDFs, and `/map`), and set `FIRECRAWL_API_KEY` (or comma-separated `FIRECRAWL_API_KEYS` for automatic multi-account failover).
   - Set `SERPAPI_API_KEY` (or comma-separated `SERPAPI_API_KEYS` for automatic multi-account failover, plus optional `TRAVEL_DEFAULT_CURRENCY`, `TRAVEL_DEFAULT_GL`, `TRAVEL_DEFAULT_HL`) for Google Flights, Google Hotels & Google Scholar live search.
   - Optionally set `NOTES_RPC_URL`, `NOTES_INTERNAL_TOKEN`, `NOTES_SITE_DOMAIN`, and `BLOG_SITE_DOMAIN` if integrating a SiYuan Share instance.
2. Restart services:
   ```bash
   sudo systemctl restart mcp-notes-web mcp-github mcp-travel mcp-dashboard
   ```
3. Configure HTTPS reverse proxy using [deploy/nginx/mcp.example.com.conf](deploy/nginx/mcp.example.com.conf), [deploy/caddy/Caddyfile.example](deploy/caddy/Caddyfile.example), or the 1Panel OpenResty guide in [docs/1PANEL.md](docs/1PANEL.md).
4. Follow the step-by-step client guide in [docs/GEMINI_SETUP.md](docs/GEMINI_SETUP.md) to register all three Custom Apps, sync schemas in Developer Mode, and apply the Saved Info routing cards.

---

## 🧪 Local Development & CI

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy common servers
uv run pytest -v
```

GitHub Actions ([ci.yml](.github/workflows/ci.yml)) runs Ruff lint/format checks, `mypy` static type checks, Python bytecode compilation, shell syntax validation (`bash -n deploy/deploy.sh`), hygiene/privacy guards, and the full pytest suite across Python `3.11` and `3.12`. Versioned SemVer tags (`v*`) are verified and packaged by [release.yml](.github/workflows/release.yml).

### Engineering & Design Docs

- [AGENTS.md](AGENTS.md) — Root engineering contract & non-negotiable invariants
- [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md) — Apple Motion UI tokens, motion curves, accessibility & canvas spec
- [docs/MAINTENANCE.md](docs/MAINTENANCE.md) — Architecture boundaries, module ownership & troubleshooting
- [docs/DASHBOARD.md](docs/DASHBOARD.md) — Public MCP handshake probe model, HTTP API & SQLite WAL ops
- [docs/1PANEL.md](docs/1PANEL.md) — 1Panel OpenResty + Cloudflare production proxy guide
- [docs/GEMINI_SETUP.md](docs/GEMINI_SETUP.md) — Gemini Custom Apps setup & Saved Info cards

---

## 📄 License

[MIT](LICENSE)
