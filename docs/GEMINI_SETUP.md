# Gemini Setup & Usage Guide

This guide walks through generating credentials, connecting all three FastMCP servers to **Google Gemini (Web / iOS)**, and verifying end-to-end routing behavior.

---

## 1. Create a Fine-Grained GitHub PAT

Using a Fine-Grained Personal Access Token eliminates third-party OAuth session drops on mobile clients while scoping permissions strictly to the repositories you select.

1. Open [GitHub Fine-grained personal access tokens](https://github.com/settings/personal-access-tokens/new).
2. Give the token a name (for example `personal-mcp`) and choose an expiration period.
3. Under **Repository access**, select **All repositories** or **Only select repositories**.
4. Under **Repository permissions**, grant only:
   - **Contents**: `Read and write` (read code, edit files, create branches, fetch archives)
   - **Pull requests**: `Read and write`
   - **Issues**: `Read and write`
   - **Actions**: `Read-only` (check workflow run status)
   - **Metadata**: `Read-only` (selected automatically)
5. Click **Generate token**, copy the `github_pat_...` string, and place it into `GITHUB_PAT=` in `/opt/personal-mcp/.env` alongside `GITHUB_DEFAULT_OWNER` and `GITHUB_ALLOWED_WRITE_OWNERS`.

---

## 2. Optional: Connect SiYuan Share Notes via Internal Header

If you run a self-hosted SiYuan Share backend on the same host (default `127.0.0.1:8081`):

1. Add `'mcp_internal_token'` (matching `NOTES_INTERNAL_TOKEN` in `/opt/personal-mcp/.env`) and `'mcp_internal_user_id' => 1` to your SiYuan Share `php-site/config.php`, then restart its container.
2. In the public reverse-proxy server block for your notes domain (e.g. `notes.example.com`), block or strip external `X-MCP-Internal-Token` headers so external clients cannot spoof localhost authentication:
   ```nginx
   if ($http_x_mcp_internal_token != "") {
       return 403;
   }
   proxy_set_header X-MCP-Internal-Token "";
   ```

---

## 3. Smoke-Test the Endpoints Before Connecting Gemini

Run these checks on your server (`source /opt/personal-mcp/.env`):

```bash
MCP_DOMAIN="mcp.example.com"

# 1) Verify Notes & Web Scraper -> SiYuan Share (optional)
curl -s -X POST "https://${MCP_DOMAIN}/${SECRET_PATH_NOTES}/mcp" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"notes_list_shares","arguments":{}}}' | head -c 400; echo ""

# 2) Verify Smart Web Router (Keenable Primary / Firecrawl Fallback)
curl -s -X POST "https://${MCP_DOMAIN}/${SECRET_PATH_NOTES}/mcp" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"web_scrape","arguments":{"url":"https://example.com","max_chars":500}}}' | head -c 400; echo ""

curl -s -X POST "https://${MCP_DOMAIN}/${SECRET_PATH_NOTES}/mcp" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"call_tool","arguments":{"name":"web_search","arguments":{"query":"example domain","limit":3}}}}' | head -c 400; echo ""

# 3) Verify GitHub
curl -s -X POST "https://${MCP_DOMAIN}/${SECRET_PATH_GITHUB}/mcp" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"gh_list_repos","arguments":{"limit":3}}}' | head -c 400; echo ""

# 4) Verify Travel & Scholar (0-quota account check via BM25 call_tool)
curl -s -X POST "https://${MCP_DOMAIN}/${SECRET_PATH_TRAVEL}/mcp" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"call_tool","arguments":{"name":"serpapi_check_account","arguments":{}}}}' | head -c 400; echo ""
```

---

## 4. Register Custom Apps in Gemini

1. Open `https://gemini.google.com` → **Settings** → **Connected Apps** → **Custom apps**.
2. Add **App 1**:
   - **Name**: `Notes & Web Scraper` (match `NOTES_MCP_NAME` in `.env`)
   - **MCP Server URL**: `https://mcp.example.com/<SECRET_PATH_NOTES>/mcp`
   - **Authentication**: `No authentication`
3. Add **App 2**:
   - **Name**: `GitHub`
   - **MCP Server URL**: `https://mcp.example.com/<SECRET_PATH_GITHUB>/mcp`
   - **Authentication**: `No authentication`
4. Add **App 3**:
   - **Name**: `Travel & Scholar`
   - **MCP Server URL**: `https://mcp.example.com/<SECRET_PATH_TRAVEL>/mcp`
   - **Authentication**: `No authentication`
5. Open `https://gemini.google.com/devmode`, select each app, and click **Sync schema**:
   - `Notes & Web Scraper` should list **10** tools (8 pinned: `notes_list_shares`, `notes_get_share_tree`, `notes_search_notes`, `notes_read_document`, `notes_batch_read`, `web_scrape`, `web_batch_scrape`, `web_map` + `search_tools` / `call_tool`; `web_search` is hidden behind BM25 as a fallback tool).
   - `GitHub` should list **15** tools (6 pinned reads including `gh_fetch_directory_bundle` & `gh_check_ci` + 7 pinned low-friction writes with `idempotentHint=False` + `search_tools` / `call_tool`).
   - `Travel & Scholar` should list **7** tools (5 pinned flights/hotels tools + `search_tools` / `call_tool`).
6. **Prevent note-tool hijacking**: If you do not store study notes in Google Keep, consider disabling the built-in **Google Keep** extension under Connected Apps so prompts like `"Check my notes..."` are not diverted away from your MCP server. Toggle the custom apps off/on once and refresh the browser tab after syncing schemas.

---

## 5. Saved Info Routing Cards (Instructions for Gemini)

Keep Saved Info focused across **5 short cards** (keeping each card concise avoids Gemini's saved-info length/safety filter triggers): Gemini Custom Apps do not inject MCP `SERVER_INSTRUCTIONS` into the main model context (the main model sees Saved Info, exposed tool schemas/docstrings, and tool return payloads).

Paste these **5 cards** into **Settings → Instructions for Gemini / Saved info** (replace `<notes-domain>` and `<your-github-username>` with your values):

### Card 1: Web Routing & Anti-Hallucination (`@Notes & Web Scraper`)
```text
Verify external facts, policies, specs, and recent events from live tools and cite real sources.
1) Initial Search: Always start web discovery with built-in Google Search (even when @Notes & Web Scraper is mentioned). Do NOT use MCP web_search as a first-hop substitute.
2) Fallback Search: Only call search_tools("fallback web search") -> call_tool("web_search") when built-in Google Search misses primary or Reddit links, returns stale/conflicting results, or requires strict tbs recency / site: filtering (tbs auto-routes to Firecrawl; general fallback uses Keenable).
3) Deep Reading & Mapping: Proactively call web_scrape, web_batch_scrape, and web_map on discovered or official URLs whenever accuracy matters (visas, graduate admissions, university course pages, official PDFs, Reddit threads/comments). Do not conclude from search snippets alone: use web_map to uncover nested subpages/PDFs, follow discovered_pdf_links, paginate via offset/find_keyword, and report any unreadable_urls or truncated coverage instead of guessing. Keep Reddit on default Keenable (never force_firecrawl=True on Reddit). Unmounted circuit breaker: if @Notes & Web Scraper is not mounted when full-page/PDF/Reddit reading or subpage mapping is needed, do NOT guess from snippets—list the discovered URLs, state what remains unverified, and ask me to reply with "@Notes & Web Scraper".
```

### Card 2: Minimal Provider Footer & Citations (`Firecrawl` / `Keenable` / `SerpApi`)
```text
At the end of a turn, if any @Notes & Web Scraper web_* tool or @Travel & Scholar tool ran (excluding web_check_credit_usage and serpapi_check_account), append one minimal line listing ONLY the unique backend provider names actually used (from each tool's provider field, e.g., "MCP: Keenable · Firecrawl" or "MCP: SerpApi")—never print credit numbers, call counts, or daily totals. Omit completely if none ran. Format all citations as [Title](https://example.com), never [1.2.3].
```

### Card 3: `@Notes & Web Scraper` (SiYuan Notes Boundary)
```text
"My notes", "check my notes", "course notes", and "我的笔记" refer to my SiYuan notes in @Notes & Web Scraper (<notes-domain>), NOT Google Keep or Google Drive. Only call notes tools when my prompt contains a <notes-domain> URL or explicitly asks to check my notes (if unmounted, ask me to reply with "@Notes & Web Scraper"—never fall back to Keep, Drive, or built-in web search for <notes-domain>). For general math, physics, or CS questions without a note request, answer directly without calling notes tools. Cite matched note titles/URLs, align with their notation, and flag any typos or technical errors. Use ENGLISH keywords when querying search_tools for hidden tools.
```

### Card 4: `@GitHub` (Read, Write, PR & Receipt)
```text
Always proactively use @GitHub over built-in web search for any GitHub URL, repository, source code, issue, PR, Actions workflow, or my account <your-github-username>; if unmounted, ask me to reply with "@GitHub" rather than guessing repo contents. Prefer a feature branch and Pull Request over committing directly to main (unless I explicitly ask to push to main); only ask for explicit confirmation before pushing directly to main/default branches, deleting files, or deleting branches (feature-branch edits, branches, PRs, issues, and comments can run directly). Use gh_search_code(ref=...) for non-default branches, gh_fetch_directory_bundle for multi-file reads, and gh_check_ci(wait_seconds=...) to wait on CI/deploy runs and fetch failure logs. Use ENGLISH keywords in search_tools for hidden read/download/cleanup tools (including gh_delete_branch, gh_update_issue, gh_update_pull_request). After any successful write (excluding dry_run=True), append a one-line receipt from change_receipt (summary_line + clickable html_url/new_pr_url/compare_url) and briefly note any rate_limit_warning.
```

### Card 5: `@Travel & Scholar` (Flights, Hotels, Travel Explore & Google Scholar)
```text
Proactively use @Travel & Scholar for live flight/hotel searches, cross-region pricing (always pass explicit gl and currency), and hotel price calendars/reviews (hotels_price_calendar, hotels_get_reviews). Via serpapi_raw_search, invoke ONLY specialized engines such as google_travel_explore (flexible low-fare destinations) or google_scholar / google_scholar_author / google_scholar_cite (papers, citations, author profiles; pass json_restrictor on google_scholar/google_scholar_author to keep payloads compact)—never routine web queries, to preserve monthly quota. If unmounted when needed, ask me to reply with "@Travel & Scholar". Use ENGLISH keywords in search_tools for hidden tools.
```

---

## 6. End-to-End Verification Checklist

Test each prompt in a **brand-new conversation** to verify pre-routing and tool execution:

1. **Notes + BM25 hidden tools**: `"Check my notes and show the folder tree and outline of a course."` → invokes pinned `notes_list_shares` + `notes_get_share_tree` (or `notes_batch_read(mode="outline")`), or `search_tools` + `call_tool` for `notes_get_document_outline`.
2. **No unsolicited notes lookup**: `"Prove that F[x] over a field F is a principal ideal domain."` → answers directly without touching `@Notes & Web Scraper`.
3. **Built-in search first & deep-reading handoff**: Ask a routine factual question (stays on built-in Google Search), then ask a recent policy/visa/official release check with `@Notes & Web Scraper` mounted → built-in Google Search finds entry URLs, `web_scrape` / `web_map` / `web_batch_scrape` read full pages/PDFs/Reddit threads (upgrading truncated/SPA/PDF targets to Firecrawl while keeping Reddit on Keenable), and the reply ends with a minimal provider-only footer (e.g. `MCP: Keenable · Firecrawl`).
4. **Web & PDF cache pagination**: Ask to scrape a long webpage or PDF (including dynamic download links without `.pdf`), then ask to continue reading via `offset` or `find_keyword` → returns `cached: true` (`0` credits) on follow-up slices.
5. **GitHub read & archive link (Web & iOS)**: `"List my latest repositories on GitHub and give me a zip download link for one."` → locates `gh_get_archive_download_url` via `search_tools`.
6. **Write owner guard & main/delete confirmation**: `"Create a branch and open a PR on one of my repos"` → executes directly on a feature branch without repetitive host popups (while still confirming before direct pushes to `main` or file deletions); mutating an owner outside `GITHUB_ALLOWED_WRITE_OWNERS` is rejected by the server.

---

## 7. Configure Google Antigravity 2.0

You can mount the exact same stateless Streamable HTTP endpoints in **Google Antigravity 2.0** alongside its built-in `/browser` tool.

1. Add the three MCP servers to `~/.gemini/config/mcp_config.json` (replace `mcp.example.com` and each `<SECRET_PATH_*>` with values from your VPS `.env`):

```json
{
  "mcpServers": {
    "personal-notes-web": {
      "serverUrl": "https://mcp.example.com/<SECRET_PATH_NOTES>/mcp",
      "disabledTools": [
        "notes_search_notes",
        "notes_read_document",
        "notes_list_shares"
      ],
      "toolSettings": {
        "web_scrape": { "eager": true },
        "web_batch_scrape": { "eager": true },
        "web_map": { "eager": true }
      }
    },
    "github-personal": {
      "serverUrl": "https://mcp.example.com/<SECRET_PATH_GITHUB>/mcp"
    },
    "travel-scholar": {
      "serverUrl": "https://mcp.example.com/<SECRET_PATH_TRAVEL>/mcp"
    }
  }
}
```

   - Remove `"disabledTools"` on `personal-notes-web` if you also want SiYuan notes tools available inside coding sessions.
   - Marking `web_scrape`, `web_batch_scrape`, and `web_map` as `"eager": true` keeps full-page reading and site mapping ready without letting `web_search` hijack built-in `search_web` (`web_search` remains discoverable on demand via `search_tools`).

2. Add a concise global Skill at `~/.gemini/config/skills/web-research/SKILL.md` so Antigravity routes multi-hop facts, anti-bot pages, subpage discovery, and PDFs cleanly:

```markdown
---
name: web-research
description: Escalate multi-hop, stale, JS/WAF-blocked, subpage-enumeration, or remote PDF lookups to personal-notes-web MCP tools.
---

# Web Research & PDF Escalation

- Always start web discovery with built-in `search_web`.
- Discover and call `web_search` via `search_tools("fallback web search")` -> `call_tool("web_search")` ONLY as a fallback when built-in `search_web` misses primary/Reddit links, returns stale/conflicting hits, or requires strict `tbs` recency or `site:` filtering (`tbs` auto-routes to Firecrawl; general fallback uses Keenable).
- Use `web_map` on official entry URLs to uncover nested subpages and PDFs so hidden notices are not missed.
- Use `web_scrape` / `web_batch_scrape` for remote/dynamic PDFs, SPA course pages, anti-bot pages (Firecrawl), and Reddit threads/comments (keep Reddit on default Keenable—never `force_firecrawl=True`), follow `discovered_pdf_links`, paginate via `offset` / `find_keyword`, and report any `unreadable_urls` or `truncated_urls`.
- Reserve built-in `/browser` for logged-in sessions or interactive multi-step forms.
```
