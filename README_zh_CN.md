<h1 align="center">Personal MCP Suite</h1>

<p align="center">
  面向 Google Gemini Custom Apps、Antigravity 2.0 与标准 MCP 客户端的个人自建 <strong>FastMCP</strong> 服务端（个人笔记 + Keenable 主路由 / Firecrawl v2 网页与 PDF 智能读取 + GitHub 全功能读写 + SerpApi 机票酒店比价），支持 <strong>BM25 工具折叠</strong>、<strong>无状态 Streamable HTTP</strong> 与独立 <strong>Apple Motion UI 探针看板</strong>。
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

## ✨ 解决什么问题

把个人知识库、强力网页抓取和 GitHub 仓库接入云端 AI 客户端（如 Gemini Web / iOS Custom Apps、Antigravity 2.0）时，通常会遇到三类实际痛点：

1. **移动端 OAuth 断连与有状态会话失效**：标准 OAuth Refresh Token 刷新失败或服务端内存 Session 空闲回收/重启后，容易在跨设备或长间隔续聊时静默掉线。
2. **工具膨胀与跨能力路由孤岛**：三四十个工具全部平铺会显著拉低模型选择准确率；而把密切相关的笔记和网页抓取拆开，又容易在主站触发访问限制时无法无缝兜底。
3. **长文本撑爆上下文 & 写操作缺少服务端护栏**：未截断的网页/代码会快速耗尽上下文；缺乏白名单与防截断校验的写工具容易误改外部仓库或覆盖大文件。

本项目通过三个物理隔离、无状态运行的 FastMCP 服务与高熵路径鉴权解决上述问题。

---

## 🏗️ 架构总览

```text
             Gemini (Web / iOS)、Antigravity 2.0 或任意 Streamable HTTP 客户端
                                         │
                         HTTPS POST (无状态 JSON-RPC 2.0)
                                         ▼
                       反向代理 (Nginx / Caddy + TLS)
                   ├── /<SECRET_PATH_NOTES>/mcp  ──► 127.0.0.1:8101/mcp (关闭访问日志)
                   ├── /<SECRET_PATH_GITHUB>/mcp ──► 127.0.0.1:8102/mcp (关闭访问日志)
                   ├── /<SECRET_PATH_TRAVEL>/mcp ──► 127.0.0.1:8104/mcp (关闭访问日志)
                   └── /<SECRET_PATH_DASHBOARD>/ ──► 127.0.0.1:8103/    (no-referrer, noindex)
                                         │
           ┌─────────────────────────────┼─────────────────────────────┐
           ▼                             ▼                             ▼
┌──────────────────────────────┐ ┌──────────────────────────────┐ ┌──────────────────────────────┐
│ MCP 1: Notes & Web (:8101)   │ │ MCP 2: GitHub (:8102)        │ │ MCP 3: Travel (:8104)        │
│ systemd: mcp-notes-web       │ │ systemd: mcp-github          │ │ systemd: mcp-travel          │
│                              │ │                              │ │                              │
│ • 11 工具 -> 对外暴露 10 个  │ │ • 31 工具 -> 对外暴露 15 个  │ │ • 9 工具 -> 对外暴露 7 个    │
│ • 思源 RPC + Keenable/FC 路由│ │ • GitHub REST API + PAT      │ │ • SerpApi 机票与酒店比价     │
│ • ASGI 遥测中间件            │ │ • ASGI 遥测中间件            │ │ • ASGI 遥测中间件            │
└──────┬───────────────┬───────┘ └──────────────┬───────────────┘ └──────────────┬───────────────┘
       │               └────────────────────────┼────────────────────────────────┘
       ▼ (仅本机回环，反代剥离内部头)           ▼
┌──────────────────────────────┐ ┌──────────────────────────────┐
│ 可选：思源分享后端 (:8081)   │ │ 共享 SQLite WAL (events)     │
└──────────────────────────────┘ └──────────────┬───────────────┘
                                                ▲
                                 ┌──────────────┴───────────────┐
                                 │ Dashboard 探针看板 (:8103)   │
                                 │ systemd: mcp-dashboard       │
                                 │                              │
                                 │ • 零 CDN Apple Motion UI     │
                                 │ • 公网全链路 HTTPS+MCP 探针  │
                                 │ • 三域遥测统计与实时活动日志 │
                                 └──────────────────────────────┘
```

### 工具分布与暴露策略

| 服务 | 监听地址 | 对外暴露 (`list_tools`) | 后端总工具 | 置顶工具 (`always_visible`) | BM25 隐藏工具 (`search_tools` + `call_tool`) |
| :--- | :---: | :---: | :---: | :--- | :--- |
| **Notes & Web Scraper** (`servers.notes_web`) | `127.0.0.1:8101` | **10** | **11** | `notes_list_shares`, `notes_get_share_tree`, `notes_search_notes`, `notes_read_document`, `notes_batch_read`, `web_scrape`, `web_batch_scrape`, `web_map` | `notes_get_document_outline`, `web_search`, `web_check_credit_usage` |
| **GitHub** (`servers.github_personal`) | `127.0.0.1:8102` | **15** | **31** | **6 读**：`gh_list_repos`, `gh_get_repo_tree`, `gh_get_file_contents`, `gh_search_code`, `gh_fetch_directory_bundle`, `gh_check_ci`<br>**7 写（`idempotentHint=False`，免弹窗）**：`gh_create_or_update_file`, `gh_patch_files`, `gh_create_pull_request`, `gh_create_branch`, `gh_push_multiple_files`, `gh_create_issue`, `gh_comment_issue_or_pr` | **14 只读/下载 + 4 清理/合并写工具**：`gh_get_repo_info`, `gh_list_branches`, `gh_list_commits`, `gh_get_commit_diff`, `gh_compare_commits`, `gh_list_issues`, `gh_get_issue`, `gh_list_pull_requests`, `gh_get_pull_request_detail`, `gh_search_my_issues_and_prs`, `gh_list_releases`, `gh_list_workflow_runs`, `gh_get_workflow_run_jobs`, `gh_get_archive_download_url`, `gh_delete_branch`, `gh_update_issue`, `gh_update_pull_request`, `gh_merge_pull_request` |
| **Travel & Scholar** (`servers.travel_serpapi`) | `127.0.0.1:8104` | **7** | **9** | **5 只读 (`readOnlyHint=True`)**：`flights_search`, `flights_get_return_flights`, `flights_get_booking_options`, `hotels_search`, `hotels_get_property_details` | **4 只读/诊断**：`hotels_price_calendar`, `hotels_get_reviews`, `serpapi_raw_search`, `serpapi_check_account` |

---

## 🛡️ 核心工程保障

- **无状态 Streamable HTTP（`stateless_http=True`）**：每个 JSON-RPC 请求独立处理，服务端重启或移动端长时间休眠后不会出现 `404 Session terminated`。
- **免打扰直出写工具与服务端白名单护栏**：全部 7 个 GitHub 写工具均直出并标记 `readOnlyHint=True`、`destructiveHint=False`、`idempotentHint=False`、`openWorldHint=False`（避免 Gemini 对话与 Tasks 反复弹窗，同时防止超时自动重试引发重复创建），安全边界由服务端 `GITHUB_ALLOWED_WRITE_OWNERS` 硬限制（未配置时默认拒绝所有写操作）。
- **服务端局部补丁、变更回执与防截断护栏**：`gh_patch_files` 在服务端内存拉取完整文件并执行严格唯一匹配的局部替换或标准 `unified_diff` 补丁与单次原子提交（保留原文件 CRLF/LF 与权限位，失配或歧义时返回最相近片段与行号定位）；`gh_create_or_update_file` 与 `gh_push_multiple_files` 默认拦截大文件危险缩减/截断覆盖（除非传 `allow_large_overwrite=True`），支持 `delete_paths` 原子删除；全部 7 个写工具返回结构化 `change_receipt`，并在 GitHub 剩余配额偏低时静默附带 `rate_limit_warning`。
- **高保真网页/PDF 路由与防幻觉增强（`web_scrape` / `web_batch_scrape` / `web_map`，`web_search` 降级为 BM25 兜底工具）**：`web_search` 移出常驻避免抢占原生搜索，带 `tbs`（`qdr:*`、`sbd:1` 或组合）时 `provider="auto"` 直连 Firecrawl `/search`（`qdr:h`/`qdr:d`/`sbd:1` 绕过缓存），常规兜底走 Keenable（`disable_cards=True`、800 字摘要、可选 `objective`）并采用分层缓存 `WEB_SEARCH_CACHE_TTL_SECONDS=300`。`web_scrape` 与 `web_batch_scrape` 将 PDF 路由至 Firecrawl、将 `reddit.com` 隔离在 Keenable，对 Keenable 截断或代码块换行折叠页面静默升级 Firecrawl（失败时无损降级回 Keenable 正文），对 SPA 空壳自动注入 `waitFor=2000`，并输出 `discovered_pdf_links`、`unreadable_urls` 与 `truncated_urls`。
- **0 额度本地缓存分页、并发去重与质量哨兵**：`web_scrape`、`web_map` 与 `web_batch_scrape` 共享规范化 URL 的 LRU + TTL 本地缓存（默认 30 分钟）并自动合并同 URL 并发在途请求；空页面或 Cloudflare/反爬提示会附带 `quality_warning` 且拒绝污染缓存，而 `offset` 翻页、TOC `outline` 目录跳转与 `find_keyword` 均**消耗 0 额外额度**（单次上限 `MAX_SINGLE_READ_CHARS=32000`）。
- **Firecrawl 与 SerpApi 多账号自动切号与诊断**：同时支持 `FIRECRAWL_API_KEYS=fc-key1,fc-key2,fc-key3` 与 `SERPAPI_API_KEYS=key1,key2,key3`（均完全兼容单 Key 变量），遇到额度耗尽、Key 失效或限流（`402`/`401`/`403`/`429`）自动粘性切号；`web_check_credit_usage`、`serpapi_check_account` 与看板均支持多账号并发探测与余额汇总。
- **`ContextVar` 遥测解耦与极简返回载荷**：常规 `web_*` 与 `Travel & Scholar` 工具响应去除冗长计费字段（`credit_usage`、`credits_note`、`serpapi_usage`），仅保留顶层 `provider`（用于极简 Provider 页脚）与必要时的 `provider_notice`；精确额度、路由节省与缓存命中通过请求级 `ContextVar` 写入 SQLite 供仪表盘完整展示。
- **软上限护栏而不堵死大任务**：`web_search` 强制 `limit <= 10` 且不抓正文（主通道 Keenable 消耗 0 Firecrawl 额度，Firecrawl 回退固定 2 credits，非实时重复查询命中 300 秒本地缓存 0 消耗）；`web_batch_scrape` 超出 `BATCH_SOFT_MAX_URLS` 时先返回 `needs_confirmation=True`，确认后传 `confirm_large=True` 即可放行。
- **隐私与防探测**：Capability URL 采用 64 位随机十六进制路径，搭配反代 `access_log off`（Nginx）/ `log_skip`（Caddy）和 `proxy_buffering off`。
- **独立探针与分析看板**：独立运行的 `servers.dashboard`（`:8103`）与三个 MCP 服务共享 SQLite WAL 遥测库，提供 `1H`/`24H`/`7D`/`30D` 趋势与速率图表、三域估算 I/O Tokens、Firecrawl 多 Key 池余额、SerpApi 与 GitHub 配额、3 秒无刷新实时活动日志，以及真实公网 HTTPS + MCP `tools/list` 端到端探针（见 [docs/DASHBOARD.md](docs/DASHBOARD.md) 与 [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md)）。

---

## 🚀 快速部署（Debian / Ubuntu）

### 1. 一键安装与更新

```bash
curl -fsSL https://raw.githubusercontent.com/Chen017/personal-mcp/main/deploy/deploy.sh | bash
```

脚本为幂等设计：自动安装 `uv`、同步 `/opt/personal-mcp` 依赖、首次生成 `.env`（`chmod 600`）与随机密钥、安装并启动 `mcp-notes-web.service`、`mcp-github.service`、`mcp-travel.service` 和 `mcp-dashboard.service`、完成 `8101`/`8102`/`8104`/`8103/healthz` 本地健康检查，并直接打印带真实路径的 Nginx/Caddy 配置模板。后续拉取最新代码，重跑 `bash /opt/personal-mcp/deploy/deploy.sh` 即可，已有 `.env` 不会被覆盖。

### 2. 配置密钥与反向代理

1. 编辑 `/opt/personal-mcp/.env`（参考 [.env.example](.env.example)）：
   - 填写 `GITHUB_PAT`、`GITHUB_DEFAULT_OWNER` 与 `GITHUB_ALLOWED_WRITE_OWNERS`；
   - 可选填写 `KEENABLE_API_KEY`（默认免 Key 免费模式运行，Firecrawl 负责回退、PDF 与 `/map`），并填写 `FIRECRAWL_API_KEY`（或使用逗号分隔的 `FIRECRAWL_API_KEYS` 启用多账号自动切号）；
   - 填写 `SERPAPI_API_KEY`（或使用逗号分隔的 `SERPAPI_API_KEYS` 启用多账号自动切号，及可选默认参数 `TRAVEL_DEFAULT_CURRENCY`/`TRAVEL_DEFAULT_GL`/`TRAVEL_DEFAULT_HL`）以启用 Google Flights / Hotels / Scholar 实时检索；
   - 如需接入思源分享后端，填写 `NOTES_RPC_URL`、`NOTES_INTERNAL_TOKEN`、`NOTES_SITE_DOMAIN` 与 `BLOG_SITE_DOMAIN`。
2. 重启服务生效：
   ```bash
   sudo systemctl restart mcp-notes-web mcp-github mcp-travel mcp-dashboard
   ```
3. 参考 [deploy/nginx/mcp.example.com.conf](deploy/nginx/mcp.example.com.conf)、[deploy/caddy/Caddyfile.example](deploy/caddy/Caddyfile.example) 或 1Panel 专项指南 [docs/1PANEL.md](docs/1PANEL.md) 配置 HTTPS 反向代理。
4. 按照 [docs/GEMINI_SETUP.md](docs/GEMINI_SETUP.md) 中的完整教程生成最小权限 GitHub PAT、注册全部三个 Gemini Custom Apps、在 Developer Mode 同步 Schema 并配置路由卡片。

---

## 🧪 本地开发与 CI 验证

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy common servers
uv run pytest -v
```

GitHub Actions（[ci.yml](.github/workflows/ci.yml)）在每次推送与 PR 时跨 Python `3.11` / `3.12` 自动运行 Ruff 检查、`mypy` 静态类型检查、字节码编译、`deploy.sh` 语法检查、仓库卫生/脱敏守卫以及完整 `pytest` 回归；打 SemVer `v*` 标签或手动触发 [release.yml](.github/workflows/release.yml) 会自动打包发布 Release 归档与校验和。

### 工程化与运维文档

- [AGENTS.md](AGENTS.md) — 仓库工程契约与核心不变量
- [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md) — Apple Motion UI 设计系统、动效曲线与无障碍规范
- [docs/MAINTENANCE.md](docs/MAINTENANCE.md) — 模块职责、架构边界与排障指南
- [docs/DASHBOARD.md](docs/DASHBOARD.md) — 看板架构、公网探针原理与 SQLite WAL 运维
- [docs/1PANEL.md](docs/1PANEL.md) — 1Panel OpenResty + Cloudflare 生产部署指南
- [docs/GEMINI_SETUP.md](docs/GEMINI_SETUP.md) — Gemini Custom Apps 注册与路由卡片配置

---

## 📄 开源协议

[MIT](LICENSE)
