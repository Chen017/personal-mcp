from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
from fastmcp import Client

from common.utils import extract_markdown_outline, normalize_cache_url, search_lines
from servers import github_personal, notes_web


def _parse_payload(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    for item in getattr(result, "content", []) or []:
        txt = getattr(item, "text", None)
        if isinstance(txt, str):
            parsed = json.loads(txt)
            if isinstance(parsed, dict):
                return parsed
    raise AssertionError(f"Unexpected tool output shape: {result!r}")


def _extract_tool_names(result: Any) -> list[str]:
    texts = [
        getattr(item, "text", "")
        for item in (getattr(result, "content", []) or [])
        if isinstance(getattr(item, "text", None), str)
    ]
    combined = "\n".join(texts)
    names: list[str] = []
    for match in re.finditer(r"(?:^|\n)\s*(?:#{1,4}\s+|[-*]\s+\*\*|\*\*)([a-z][a-z0-9_]+)", combined):
        if match.group(1) not in names:
            names.append(match.group(1))
    return names


def test_utils_normalize_url_outline_and_match_previews() -> None:
    # Tracking params and fragments stripped; path trailing slash preserved; real params kept sorted
    u1 = normalize_cache_url("HTTPS://Example.COM/docs/page/?b=2&utm_source=x&fbclid=abc&a=1#sec-2")
    u2 = normalize_cache_url("https://example.com/docs/page/?a=1&b=2")
    assert u1 == u2
    assert normalize_cache_url("https://example.com/docs/") != normalize_cache_url("https://example.com/docs")

    # Markdown outline skips fenced code blocks and computes exact character offsets
    md = (
        "# Chapter 1\n"
        "Intro text.\n"
        "```python\n"
        "# Not a heading inside code fence\n"
        "x = 1\n"
        "```\n"
        "## Section 1.1\n"
        "Body here.\n"
        "~~~bash\n"
        "## Also not a heading\n"
        "~~~\n"
        "### Subsection 1.1.1\n"
    )
    outline = extract_markdown_outline(md)
    assert [h["title"] for h in outline] == ["Chapter 1", "Section 1.1", "Subsection 1.1.1"]
    assert [h["level"] for h in outline] == [1, 2, 3]
    for h in outline:
        assert md[int(h["offset"]) :].startswith("#" * int(h["level"]) + " " + str(h["title"]))

    # search_lines returns compact match_previews
    code = "alpha = 1\n" + "beta = 2\n" * 5 + "  target_fn(alpha)  \n" + "target_fn(beta)\n"
    res = search_lines(code, "target_fn")
    assert res["matching_lines"] == [7, 8]
    assert res["match_previews"] == ["7: target_fn(alpha)", "8: target_fn(beta)"]


@pytest.mark.asyncio
async def test_notes_web_fixes_and_ux_enhancements(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_BASE_URL", "https://api.firecrawl.dev/v2")
    monkeypatch.setenv("MAX_SINGLE_READ_CHARS", "1200")
    monkeypatch.setenv("BATCH_SOFT_MAX_URLS", "5")

    # 1) Missing API key error must carry the actual caller tool name (not web_check_credit_usage)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    notes_web.set_test_transports(firecrawl=None)
    async with Client(notes_web.mcp) as client:
        missing_res = _parse_payload(await client.call_tool("web_scrape", {"url": "https://example.com"}))
        assert missing_res["isError"] is True
        assert missing_res["credit_usage"]["tool"] == "web_scrape"

    # 2) Mock Firecrawl for TOC outline, URL normalization, web_map clamp/cache, batch cache reuse, and extract batch_id
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-ux-test-key")
    calls: list[tuple[str, str, Any]] = []
    long_md = (
        "# Paper Title\n"
        + ("Abstract filler text. " * 40)
        + "\n```python\n# fake comment heading\npass\n```\n"
        + "## Method\n"
        + ("Method details here. " * 60)
        + "\n## Results\n"
        + ("Final results summary. " * 40)
    )

    def fc_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, payload))

        if request.method == "POST" and request.url.path == "/v2/scrape":
            url = payload.get("url", "")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "creditsUsed": 1,
                    "data": {"markdown": long_md, "metadata": {"sourceURL": url, "title": "Long Doc"}},
                },
            )

        if request.method == "POST" and request.url.path == "/v2/map":
            links = [f"https://docs.example.com/p/{i}" for i in range(12)]
            return httpx.Response(200, json={"success": True, "creditsUsed": 1, "links": links})

        if request.method == "POST" and request.url.path == "/v2/batch/scrape":
            urls = payload.get("urls", [])
            if any(isinstance(f, dict) and f.get("type") == "json" for f in (payload.get("formats") or [])):
                return httpx.Response(200, json={"success": True, "id": "ext_batch_42"})
            return httpx.Response(200, json={"success": True, "id": f"batch_{len(urls)}"})

        if request.method == "GET" and request.url.path == "/v2/batch/scrape/batch_1":
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "creditsUsed": 1,
                    "data": [
                        {
                            "markdown": "Fresh page B",
                            "metadata": {"sourceURL": "https://site.example.com/b"},
                        }
                    ],
                },
            )

        if request.method == "GET" and request.url.path == "/v2/batch/scrape/ext_batch_42":
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "total": 2,
                    "completed": 2,
                    "creditsUsed": 10,
                    "data": [
                        {"json": {"price": 10}, "metadata": {"sourceURL": "https://shop.example.com/1"}},
                        {"json": {"price": 20}, "metadata": {"sourceURL": "https://shop.example.com/2"}},
                    ],
                },
            )

        return httpx.Response(404, json={"error": "not found"})

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(fc_handler))
    try:
        async with Client(notes_web.mcp) as client:
            # Long scrape returns TOC outline without code-fence comment
            r1 = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://site.example.com/a?utm_source=test#top", "max_chars": 1000},
                )
            )
            assert r1["truncated"] is True
            assert [h["title"] for h in r1["outline"]] == ["Paper Title", "Method", "Results"]

            # Normalized URL hits cache with cache_age_sec and 0 credits, and offset jump omits outline
            method_offset = r1["outline"][1]["offset"]
            r2 = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://site.example.com/a", "offset": method_offset, "max_chars": 1000},
                )
            )
            assert r2["cached"] is True
            assert isinstance(r2["cache_age_sec"], int)
            assert r2["credit_usage"]["credits_used"] == 0
            assert "outline" not in r2
            assert r2["markdown"].startswith("## Method")

            # web_map clamps returned links and caches repeat calls
            m1 = _parse_payload(await client.call_tool("web_map", {"url": "https://docs.example.com", "limit": 5}))
            assert m1["total_links"] == 12
            assert m1["returned_links"] == 5
            assert m1["truncated"] is True
            assert len(m1["links"]) == 5
            assert m1["cached"] is False

            m2 = _parse_payload(
                await client.call_tool("web_map", {"url": "https://docs.example.com?utm_medium=nav#frag", "limit": 5})
            )
            assert m2["cached"] is True
            assert isinstance(m2["cache_age_sec"], int)
            assert m2["credit_usage"]["credits_used"] == 0

            # web_batch_scrape reuses cached /a and only sends uncached /b to Firecrawl
            b1 = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "web_batch_scrape",
                        "arguments": {
                            "urls": ["https://site.example.com/a", "https://site.example.com/b"],
                            "poll_interval_sec": 0.01,
                        },
                    },
                )
            )
            assert b1["cache_hits"] == 1
            assert b1["total_pages"] == 2
            assert b1["pages"][0]["cached"] is True
            assert b1["pages"][1]["markdown"] == "Fresh page B"

            # Second batch call hits 100% cache -> 0 Firecrawl requests & 0 credits
            before_count = len(calls)
            b2 = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "web_batch_scrape",
                        "arguments": {"urls": ["https://site.example.com/a", "https://site.example.com/b"]},
                    },
                )
            )
            assert len(calls) == before_count
            assert b2["cached"] is True
            assert b2["cache_hits"] == 2
            assert b2["credit_usage"]["credits_used"] == 0

            # web_extract_structured supports wait=False + polling via batch_id
            ext_start = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "web_extract_structured",
                        "arguments": {
                            "urls": ["https://shop.example.com/1", "https://shop.example.com/2"],
                            "prompt": "Extract prices",
                            "wait": False,
                        },
                    },
                )
            )
            assert ext_start["id"] == "ext_batch_42"
            ext_done = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "web_extract_structured",
                        "arguments": {"batch_id": "ext_batch_42"},
                    },
                )
            )
            assert ext_done["status"] == "completed"
            assert [item["data"]["price"] for item in ext_done["results"]] == [10, 20]
            assert ext_done["credit_usage"]["credits_used"] == 10
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)


@pytest.mark.asyncio
async def test_github_reliability_ux_and_cross_repo_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "ghp_test_token")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")
    monkeypatch.setattr(github_personal, "_GH_RETRY_BASE_DELAY", 0.0)

    state = {"retry_503": 0, "retry_429_short": 0, "retry_429_long": 0, "post_503": 0}
    sample_file = "def alpha():\n    return 1\n\ndef beta():\n    x = 1\n    return x\n\ndef gamma():\n    return 1\n"

    def gh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)

        # GET retry test on 503 -> succeeds on 2nd attempt
        if request.method == "GET" and path == "/repos/alice/retry-503":
            state["retry_503"] += 1
            if state["retry_503"] == 1:
                return httpx.Response(503, text="upstream glitch")
            return httpx.Response(
                200,
                json={
                    "full_name": "alice/retry-503",
                    "private": False,
                    "default_branch": "main",
                    "html_url": "https://github.com/alice/retry-503",
                    "updated_at": "2026-01-01T00:00:00Z",
                },
            )

        # GET retry test on 429 with short Retry-After (0.01s) -> succeeds on 2nd attempt
        if request.method == "GET" and path == "/repos/alice/retry-429-short":
            state["retry_429_short"] += 1
            if state["retry_429_short"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0.01"}, text="slow down")
            return httpx.Response(
                200,
                json={
                    "full_name": "alice/retry-429-short",
                    "private": False,
                    "default_branch": "main",
                    "html_url": "https://github.com/alice/retry-429-short",
                    "updated_at": "2026-01-01T00:00:00Z",
                },
            )

        # GET with Retry-After > 5s must NOT retry
        if request.method == "GET" and path == "/repos/alice/retry-429-long":
            state["retry_429_long"] += 1
            return httpx.Response(429, headers={"Retry-After": "60"}, text="rate limited")

        # POST must NEVER retry even on 503
        if request.method == "POST" and path == "/repos/alice/demo/issues":
            state["post_503"] += 1
            return httpx.Response(503, text="service unavailable")

        # gh_list_issues pagination past PRs
        if request.method == "GET" and path == "/repos/alice/pr-heavy/issues":
            page = int(params.get("page", "1"))
            if page == 1:
                # 30 PRs + 1 real issue
                items = [
                    {
                        "number": n,
                        "title": f"PR {n}",
                        "state": "open",
                        "pull_request": {},
                        "html_url": f"https://github.com/alice/pr-heavy/pull/{n}",
                    }
                    for n in range(1, 30)
                ]
                items.append(
                    {
                        "number": 101,
                        "title": "Real Issue 1",
                        "state": "open",
                        "labels": [],
                        "html_url": "https://github.com/alice/pr-heavy/issues/101",
                    }
                )
                return httpx.Response(200, json=items)
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 102,
                        "title": "Real Issue 2",
                        "state": "open",
                        "labels": [],
                        "html_url": "https://github.com/alice/pr-heavy/issues/102",
                    },
                ],
            )

        # gh_patch_files diagnostics
        if request.method == "GET" and path == "/repos/alice/demo/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "head_sha_123"}})
        if request.method == "GET" and path == "/repos/alice/demo/git/commits/head_sha_123":
            return httpx.Response(200, json={"tree": {"sha": "tree_sha_123"}})
        if request.method == "GET" and path == "/repos/alice/demo/git/trees/tree_sha_123":
            return httpx.Response(
                200, json={"tree": [{"path": "app.py", "type": "blob", "mode": "100644"}], "truncated": False}
            )
        if request.method == "GET" and path == "/repos/alice/demo/contents/app.py":
            if request.headers.get("Accept") == "application/vnd.github.raw+json":
                return httpx.Response(200, content=sample_file.encode("utf-8"))
            import base64

            return httpx.Response(
                200,
                json={
                    "path": "app.py",
                    "sha": "blob_sha",
                    "encoding": "base64",
                    "content": base64.b64encode(sample_file.encode("utf-8")).decode("ascii"),
                    "html_url": "https://github.com/alice/demo/blob/main/app.py",
                },
            )

        # gh_get_pull_request_detail concurrent + head_sha + ci_runs
        if request.method == "GET" and path == "/repos/alice/demo/pulls/7":
            return httpx.Response(
                200,
                json={
                    "number": 7,
                    "title": "Improve MCP",
                    "state": "open",
                    "merged": False,
                    "mergeable_state": "clean",
                    "head": {"ref": "feat/x", "sha": "pr_head_999"},
                    "base": {"ref": "main"},
                    "user": {"login": "alice"},
                    "body": "PR body",
                    "html_url": "https://github.com/alice/demo/pull/7",
                },
            )
        if request.method == "GET" and path == "/repos/alice/demo/pulls/7/files":
            return httpx.Response(
                200,
                json=[
                    {"filename": "app.py", "status": "modified", "additions": 2, "deletions": 1, "patch": "@@ -1 +1 @@"}
                ],
            )
        if request.method == "GET" and path in {
            "/repos/alice/demo/pulls/7/reviews",
            "/repos/alice/demo/pulls/7/comments",
            "/repos/alice/demo/issues/7/comments",
        }:
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/repos/alice/demo/actions/runs":
            assert params.get("head_sha") == "pr_head_999"
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 55,
                            "name": "CI",
                            "status": "completed",
                            "conclusion": "success",
                            "html_url": "https://github.com/alice/demo/actions/runs/55",
                        }
                    ]
                },
            )

        # gh_fetch_directory_bundle paths & extensions
        if request.method == "GET" and path == "/repos/alice/demo":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and path == "/repos/alice/demo/contents/a.py":
            return httpx.Response(200, content=b"print('a')\n")
        if request.method == "GET" and path == "/repos/alice/demo/contents/b.md":
            return httpx.Response(200, content=b"# readme\n")

        # gh_search_my_issues_and_prs
        if request.method == "GET" and path == "/search/issues":
            assert "author:alice" in params.get("q", "")
            assert "is:pr" in params.get("q", "")
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "items": [
                        {
                            "repository_url": "https://api.github.com/repos/upstream/project",
                            "number": 3331,
                            "title": "Upstream PR",
                            "state": "open",
                            "pull_request": {},
                            "user": {"login": "alice"},
                            "labels": [],
                            "comments": 2,
                            "updated_at": "2026-11-29T00:00:00Z",
                            "html_url": "https://github.com/upstream/project/pull/3331",
                        }
                    ],
                },
            )

        return httpx.Response(404, text=f"unmocked {request.method} {path}")

    github_personal.set_test_transport(httpx.MockTransport(gh_handler))
    try:
        async with Client(github_personal.mcp) as client:
            # 1) Retry behavior
            ok503 = _parse_payload(
                await client.call_tool(
                    "call_tool", {"name": "gh_get_repo_info", "arguments": {"owner": "alice", "repo": "retry-503"}}
                )
            )
            assert ok503["full_name"] == "alice/retry-503"
            assert state["retry_503"] == 2

            ok429 = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_get_repo_info", "arguments": {"owner": "alice", "repo": "retry-429-short"}},
                )
            )
            assert ok429["full_name"] == "alice/retry-429-short"
            assert state["retry_429_short"] == 2

            fail_long = _parse_payload(
                await client.call_tool(
                    "call_tool", {"name": "gh_get_repo_info", "arguments": {"owner": "alice", "repo": "retry-429-long"}}
                )
            )
            assert fail_long["isError"] is True
            assert state["retry_429_long"] == 1

            fail_post = _parse_payload(
                await client.call_tool("gh_create_issue", {"owner": "alice", "repo": "demo", "title": "t"})
            )
            assert fail_post["isError"] is True
            assert state["post_503"] == 1

            # 2) gh_list_issues paginates past PRs
            iss = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_list_issues", "arguments": {"owner": "alice", "repo": "pr-heavy", "limit": 2}},
                )
            )
            assert [i["number"] for i in iss["issues"]] == [101, 102]

            # 3) gh_patch_files miss diagnostics (indent mismatch) & multi-match locations
            miss_res = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "main",
                        "file_paths": ["app.py"],
                        "old_strings": ["def beta():\n  x = 1\n  return x"],
                        "new_strings": ["def beta():\n    x = 2\n    return x"],
                        "message": "fix",
                    },
                )
            )
            assert miss_res["isError"] is True
            assert miss_res["closest_matches"][0]["reason"] == "whitespace_or_indent_mismatch"
            assert miss_res["closest_matches"][0]["start_line"] == 4

            amb_res = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "main",
                        "file_paths": ["app.py"],
                        "old_strings": ["    return 1"],
                        "new_strings": ["    return 2"],
                        "message": "fix",
                    },
                )
            )
            assert amb_res["isError"] is True
            assert [loc["line"] for loc in amb_res["match_locations"]] == [2, 9]

            # 4) gh_get_pull_request_detail returns head_sha + ci_runs
            pr = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_get_pull_request_detail",
                        "arguments": {"owner": "alice", "repo": "demo", "pr_number": 7},
                    },
                )
            )
            assert pr["head_sha"] == "pr_head_999"
            assert pr["mergeable_state"] == "clean"
            assert pr["ci_runs"][0]["conclusion"] == "success"

            # 5) gh_fetch_directory_bundle with explicit paths + extensions filter
            bundle = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_fetch_directory_bundle",
                        "arguments": {
                            "owner": "alice",
                            "repo": "demo",
                            "paths": ["a.py", "b.md"],
                            "extensions": ["py"],
                        },
                    },
                )
            )
            assert [f["path"] for f in bundle["files"]] == ["a.py"]

            # 6) gh_search_my_issues_and_prs + BM25 recall check
            found = _parse_payload(
                await client.call_tool(
                    "call_tool", {"name": "gh_search_my_issues_and_prs", "arguments": {"kind": "pr", "state": "open"}}
                )
            )
            assert found["count"] == 1
            assert found["items"][0]["repo"] == "upstream/project"
            assert found["items"][0]["kind"] == "pr"

            bm25_cross = _extract_tool_names(
                await client.call_tool("search_tools", {"query": "cross-repo my open pull requests across all repos"})
            )
            assert "gh_search_my_issues_and_prs" in bm25_cross[:3]
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_firecrawl_burst_ledger_accuracy_dedup_and_idle_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-burst-test-key")
    monkeypatch.setenv("FIRECRAWL_API_BASE_URL", "https://api.firecrawl.dev/v2")
    monkeypatch.setenv("FIRECRAWL_BURST_GAP_SECONDS", "45")

    def fc_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.method == "POST" and request.url.path == "/v2/search":
            q = payload.get("query", "")
            if q == "empty-query":
                return httpx.Response(200, json={"success": True, "data": []})
            return httpx.Response(
                200,
                json={"success": True, "creditsUsed": 2, "data": [{"url": f"https://example.com/{q}", "title": q}]},
            )
        if request.method == "POST" and request.url.path == "/v2/scrape":
            return httpx.Response(403, text="blocked")
        if request.method == "GET" and request.url.path == "/v2/team/credit-usage":
            return httpx.Response(200, json={"success": True, "data": {"remainingCredits": 999}})
        return httpx.Response(404, json={"error": "not found"})

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(fc_handler))
    try:
        async with Client(notes_web.mcp) as client:
            # 5 billable searches + 1 empty search (0 credits) + 1 cached search + 1 blocked scrape
            for i in range(1, 6):
                await client.call_tool("web_search", {"query": f"q{i}"})
            empty_res = _parse_payload(await client.call_tool("web_search", {"query": "empty-query"}))
            assert empty_res["credit_usage"]["credits_used"] == 0
            await client.call_tool("web_search", {"query": "q1"})  # cache hit
            last_res = _parse_payload(await client.call_tool("web_scrape", {"url": "https://blocked.example.com"}))

            bs = last_res["credit_usage"]["burst_summary"]
            assert bs["burst_seq"] == 8
            assert bs["burst_total_credits"] == 10
            assert "web_search ×5: 10" in bs["burst_breakdown"]
            assert "web_search [0/unbilled]: 0" in bs["burst_breakdown"]
            assert "web_search [cached]: 0" in bs["burst_breakdown"]
            assert "web_scrape [error/unbilled]: 0" in bs["burst_breakdown"]

            # web_check_credit_usage must not attach or mutate burst_summary
            chk = _parse_payload(
                await client.call_tool("call_tool", {"name": "web_check_credit_usage", "arguments": {}})
            )
            assert "burst_summary" not in chk["credit_usage"]

        # Direct ledger tests: job_id deduplication and idle-gap reset
        notes_web._firecrawl_burst_ledger.reset()
        s1 = notes_web._firecrawl_burst_ledger.record(
            tool="web_crawl_status",
            credits_used=None,
            scope="pending_finalization",
            precision="pending",
            cached=False,
            job_id="job_9",
            is_error=False,
            now=100.0,
        )
        assert s1["burst_seq"] == 1
        assert s1["burst_pending_or_unknown"] is True

        s2 = notes_web._firecrawl_burst_ledger.record(
            tool="web_crawl_status",
            credits_used=6,
            scope="job_total",
            precision="exact",
            cached=False,
            job_id="job_9",
            is_error=False,
            now=110.0,
        )
        assert s2["burst_seq"] == 2
        assert s2["burst_total_credits"] == 6
        assert s2["burst_pending_or_unknown"] is False

        # Idle gap > 45s resets the burst
        s3 = notes_web._firecrawl_burst_ledger.record(
            tool="web_search",
            credits_used=2,
            scope="this_call",
            precision="exact",
            cached=False,
            job_id="",
            is_error=False,
            now=200.0,
        )
        assert s3["burst_seq"] == 1
        assert s3["burst_total_credits"] == 2
        assert s3["burst_breakdown"] == "web_search: 2"
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)
