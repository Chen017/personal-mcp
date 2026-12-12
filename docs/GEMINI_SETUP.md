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

# 2) Verify Firecrawl v2 web_scrape & web_search
curl -s -X POST "https://${MCP_DOMAIN}/${SECRET_PATH_NOTES}/mcp" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"web_scrape","arguments":{"url":"https://example.com","max_chars":500}}}' | head -c 400; echo ""

curl -s -X POST "https://${MCP_DOMAIN}/${SECRET_PATH_NOTES}/mcp" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"web_search","arguments":{"query":"example domain","limit":3}}}' | head -c 400; echo ""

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
   - `Notes & Web Scraper` should list **8** tools (including `web_search`).
   - `GitHub` should list **13** tools (with `destructiveHint=True` on all 7 write tools).
   - `Travel & Scholar` should list **7** tools (5 pinned flights/hotels tools + `search_tools` / `call_tool`).
6. **Prevent note-tool hijacking**: If you do not store study notes in Google Keep, consider disabling the built-in **Google Keep** extension under Connected Apps so prompts like `"Check my notes..."` are not diverted away from your MCP server. Toggle the custom apps off/on once and refresh the browser tab after syncing schemas.

---

## 5. Saved Info Routing Cards (Instructions for Gemini)

Keep Saved Info focused across **4 cards**: Gemini Custom Apps do not inject MCP `SERVER_INSTRUCTIONS` into the main model context (the main model sees Saved Info, exposed tool schemas/docstrings, and tool return payloads). Keep tool parameter details in tool schemas and return hints, while placing **routing boundaries, unmounted `@` fallbacks, BM25 English `search_tools` rules, and output receipt/credit formats** here.

Paste these **4 cards** into **Settings → Instructions for Gemini / Saved info** (replace `<notes-domain>` and `<your-github-username>` with your values):

### Card 1: Web Search, Verification & Firecrawl Receipt (`@Notes & Web Scraper`)
```text
Verify external facts, policies, specs, and recent events from live tool outputs and cite real sources (never fabricate facts or links).
- Stage 1 (Default): Start with built-in Google Search and page reading for routine lookups.
- Stage 2 (Escalate to @Notes & Web Scraper): Proactively use Firecrawl when accuracy matters and built-in search/reading is inconclusive, stale, or blocked (JS/anti-bot walls), when enumerating site subpages (web_map), or before making any negative claim ("does not exist / never released"). Read primary pages in full rather than guessing from snippets. If @Notes & Web Scraper is not mounted when Stage 2 is needed, briefly ask me to reply with "@Notes & Web Scraper".
- Firecrawl Receipt: Whenever any Firecrawl web_* tool is called in a turn (excluding web_check_credit_usage), append one concise summary line at the very end using credit_usage.burst_summary from the response with the HIGHEST burst_seq (do not manually sum; copy burst_total_credits with "~" prefix if burst_estimated is true, burst_breakdown, today_credits_used, and any non-empty notices—e.g. "Firecrawl 本次消耗：4 credits（web_search: 2 + web_scrape ×2: 2）｜今日累计：12", matching my language). Omit this line completely if no Firecrawl web_* tool was called.
```

### Card 2: `@Notes & Web Scraper` (SiYuan Notes Boundary)
```text
"My notes", "check my notes", "course notes", and "我的笔记" refer to my SiYuan notes in @Notes & Web Scraper (<notes-domain>), NOT Google Keep or Google Drive. Only call notes tools when my prompt contains a <notes-domain> URL or explicitly asks to check my notes (if unmounted, ask me to reply with "@Notes & Web Scraper"—never fall back to Keep, Drive, or built-in web search for <notes-domain>). For general math, physics, or CS questions without a note request, answer directly without calling notes tools. Cite matched note titles/URLs, align with their notation, and flag any typos or technical errors. Use ENGLISH keywords when querying search_tools for hidden tools.
```

### Card 3: `@GitHub` (Read, Write, PR & Receipt)
```text
Always proactively use @GitHub over built-in web search for any GitHub URL, repository, source code, issue, PR, Actions workflow, or my account <your-github-username>; if unmounted, ask me to reply with "@GitHub" rather than guessing repo contents. Prefer a feature branch and Pull Request over committing directly to main (unless I explicitly ask to push to main), and always ask for explicit confirmation before mutating operations. Use ENGLISH keywords in search_tools for hidden read/download tools. After any successful write (excluding dry_run=True), append a one-line receipt from change_receipt (summary_line + clickable html_url/new_pr_url/compare_url) and briefly note any rate_limit_warning.
```

### Card 4: `@Travel & Scholar` (Flights, Hotels, Travel Explore & Google Scholar)
```text
Proactively use @Travel & Scholar for live flight/hotel searches, cross-region pricing (always pass explicit gl and currency), and hotel price calendars/reviews. Via serpapi_raw_search, invoke ONLY specialized engines such as google_travel_explore (flexible low-fare destinations) or google_scholar / google_scholar_author / google_scholar_cite (papers, citations, author profiles)—never routine web queries, to preserve monthly quota. If unmounted when needed, ask me to reply with "@Travel & Scholar". Use ENGLISH keywords in search_tools for hidden tools. Omit SerpApi quota footers unless I explicitly ask.
```

---

## 6. End-to-End Verification Checklist

Test each prompt in a **brand-new conversation** to verify pre-routing and tool execution:

1. **Notes + BM25 hidden tools**: `"Check my notes and show the folder tree and outline of a course."` → invokes `notes_list_shares`, then `search_tools` + `call_tool` for `notes_get_share_tree` / `notes_get_document_outline`.
2. **No unsolicited notes lookup**: `"Prove that F[x] over a field F is a principal ideal domain."` → answers directly without touching `@Notes & Web Scraper`.
3. **Two-stage search & second-opinion fallback**: Ask a routine factual question (stays on built-in Google Search at 0 credits, with no Firecrawl credit footer), then ask a niche/recent verification or official admissions/release check with `@Notes & Web Scraper` mounted → runs `web_search` (2 credits) and selectively `web_scrape` on primary URLs, ending with a per-tool Firecrawl credit breakdown footer.
4. **Web scrape + cache pagination**: Ask to scrape a long webpage or PDF, then ask to continue reading via `offset` or `find_keyword` → returns `cached: true` on follow-up slices.
5. **GitHub read & archive link (Web & iOS)**: `"List my latest repositories on GitHub and give me a zip download link for one."` → locates `gh_get_archive_download_url` via `search_tools`.
6. **Write confirmation & owner guard**: `"Create a branch and open a PR on one of my repos"` → asks for explicit confirmation before calling `gh_create_branch` / `gh_create_pull_request`; mutating an owner outside `GITHUB_ALLOWED_WRITE_OWNERS` is rejected by the server.
