# AGENTS.md

Repository engineering contract for **Personal MCP Suite**.

## Snapshot

- **Branch**: `main`
- **Runtime**: Python `>= 3.11`, managed with `uv` (`uv.lock` committed)
- **Servers**: Four local HTTP services managed via `systemd` (`127.0.0.1:8101` `servers.notes_web`, `127.0.0.1:8102` `servers.github_personal`, `127.0.0.1:8104` `servers.travel_serpapi`, `127.0.0.1:8103` `servers.dashboard`)
- **MCP Framework**: `fastmcp >= 3.4` (`stateless_http=True`, `BM25SearchTransform` Markdown output)
- **Telemetry & Dashboard**: Shared SQLite WAL store (`common/telemetry.py`) + streaming-safe ASGI middleware (`common/guard.py`) + zero-CDN single-page Apple Motion UI (`servers/dashboard.py`)

## Design & Maintenance Contracts

- Read [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md) before changing dashboard layout, color tokens, typography, charts, motion curves, or accessibility behavior in [servers/dashboard.py](servers/dashboard.py).
- Read [docs/MAINTENANCE.md](docs/MAINTENANCE.md) before modifying server tool exposure, BM25 pinning, probe routes, GitHub write guardrails, or `deploy/` scripts.
- Read [docs/DASHBOARD.md](docs/DASHBOARD.md) when changing telemetry schemas, public MCP handshake probes, or `/api/overview` / `/api/logs` contracts.
- Changes to architecture, dependencies, commands, tests, CI/CD, or deployment must update the affected docs (`README.md`, `README_zh_CN.md`, `docs/MAINTENANCE.md`, `DESIGN_SYSTEM.md`, `docs/DASHBOARD.md`, `docs/1PANEL.md`) in the same change.

## Root Structure

- `common/` — shared runtime (`mcp_runtime.py`), utilities (`utils.py`), Firecrawl key pool & burst ledger (`firecrawl_pool.py`), SerpApi key pool (`serpapi_pool.py`), GitHub write/patch/syntax helpers (`github_helpers.py`), Keenable API client & cooldown state (`keenable.py`), SSRF-safe dynamic PDF probe helpers (`web_router.py`), SQLite WAL telemetry (`telemetry.py`), ASGI telemetry middleware (`guard.py`)
- `servers/` — FastMCP servers (`notes_web.py`, `github_personal.py`, `travel_serpapi.py`) and independent probe dashboard (`dashboard.py`)
- `deploy/` — idempotent installer (`deploy.sh`), `systemd` unit files, `nginx` / `caddy` reverse proxy templates
- `docs/` — [MAINTENANCE.md](docs/MAINTENANCE.md), [DASHBOARD.md](docs/DASHBOARD.md), [1PANEL.md](docs/1PANEL.md), [GEMINI_SETUP.md](docs/GEMINI_SETUP.md)
- `tests/` — pytest unit, mock integration, ASGI HTTP smoke, dashboard/telemetry, and repository hygiene tests
- `.github/workflows/` — [ci.yml](.github/workflows/ci.yml), [deploy.yml](.github/workflows/deploy.yml), [release.yml](.github/workflows/release.yml)

## Root Verification Commands

Run from repository root:

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy common servers
uv run python -m compileall -q common servers tests
uv run pytest -v
bash -n deploy/deploy.sh
```

## Non-Negotiable Invariants

1. **Stateless Streamable HTTP (`stateless_http=True`)**: Never reintroduce stateful session affinity on `/mcp`; mobile Gemini clients drop sessions across idle sleeps and restarts.
2. **All 7 GitHub Write Tools Must Stay Pinned & Guarded Server-Side**: Keep mutating tools (`gh_create_or_update_file`, `gh_patch_files`, `gh_create_pull_request`, `gh_create_branch`, `gh_push_multiple_files`, `gh_create_issue`, `gh_comment_issue_or_pr`) pinned in `always_visible` with low-friction non-idempotent annotations (`readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=False`, `openWorldHint=False`) so Gemini Tasks and chat sessions avoid repetitive UI confirmation dialogs while preventing unsafe auto-retries. Keep `GITHUB_ALLOWED_WRITE_OWNERS` fail-closed.
3. **Positive `SERVER_INSTRUCTIONS`**: Keep `SERVER_INSTRUCTIONS` descriptive and positive; place restraint rules ("do not check notes for general math") in client Saved Info ([docs/GEMINI_SETUP.md](docs/GEMINI_SETUP.md)).
4. **Zero-CDN Self-Contained Dashboard**: `servers/dashboard.py` must serve self-contained HTML/CSS/JS with no external CDN scripts or fonts. Public MCP handshake probes must use fresh connections and `X-MCP-Probe-Token` (never sending `NOTES_INTERNAL_TOKEN` externally and never polluting user activity logs).
5. **LF Line Endings & PII Guard**: All files in `deploy/` and `.github/workflows/` must use LF (`\n`, never `\r\n`). Never commit real domains, emails, IPs, tokens, or personal identifiers; `tests/test_repo_hygiene.py` enforces both rules in CI.
