from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client

from common.utils import (
    detect_low_quality_scrape,
    encode_github_path,
    encode_github_segment,
    extract_markdown_outline,
    normalize_cache_url,
    search_lines,
)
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


@pytest.mark.asyncio
async def test_notes_web_audit_fixes_and_detail_features(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 1) Utils helpers: GitHub path/segment encoding and low-quality scrape detection
    assert encode_github_path("/docs/c# intro/file?.md") == "docs/c%23%20intro/file%3F.md"
    assert encode_github_segment("feat/my-branch") == "feat%2Fmy-branch"
    assert detect_low_quality_scrape("") is not None
    assert detect_low_quality_scrape("Just a moment... Checking your browser before accessing") is not None
    assert detect_low_quality_scrape("# Real Article\n" + ("Detailed content. " * 40)) is None

    # 2) Direct burst ledger tests: started_at slow-call retention, daily accumulation, and file persistence
    ledger_file = tmp_path / "fc_ledger.json"
    monkeypatch.setenv("FIRECRAWL_USAGE_LEDGER_PATH", str(ledger_file))
    monkeypatch.setenv("FIRECRAWL_BURST_GAP_SECONDS", "45")
    notes_web._firecrawl_burst_ledger.reset()

    b1 = notes_web._firecrawl_burst_ledger.record(
        tool="web_search",
        credits_used=2,
        scope="this_call",
        precision="exact",
        cached=False,
        job_id="",
        is_error=False,
        started_at=100.0,
        now=101.0,
    )
    assert b1["burst_seq"] == 1
    assert b1["today_credits_used"] == 2

    # Slow batch call started 10s later, finished 60s later (>45s gap if using finish time, but inside burst via started_at!)
    b2 = notes_web._firecrawl_burst_ledger.record(
        tool="web_batch_scrape",
        credits_used=4,
        scope="job_total",
        precision="exact",
        cached=False,
        job_id="batch_slow_1",
        is_error=False,
        started_at=111.0,
        now=161.0,
    )
    assert b2["burst_seq"] == 2
    assert b2["burst_total_credits"] == 6
    assert b2["today_credits_used"] == 6
    assert ledger_file.exists()

    # Duplicate poll of same job_id must not double-count daily credits
    b3 = notes_web._firecrawl_burst_ledger.record(
        tool="web_batch_scrape",
        credits_used=4,
        scope="job_total",
        precision="exact",
        cached=False,
        job_id="batch_slow_1",
        is_error=False,
        started_at=162.0,
        now=163.0,
    )
    assert b3["today_credits_used"] == 6

    # Reloading after reset restores today's credits from persisted ledger
    notes_web._firecrawl_burst_ledger.reset()
    b4 = notes_web._firecrawl_burst_ledger.record(
        tool="web_search",
        credits_used=2,
        scope="this_call",
        precision="exact",
        cached=False,
        job_id="",
        is_error=False,
        started_at=300.0,
        now=301.0,
    )
    assert b4["burst_seq"] == 1
    assert b4["today_credits_used"] == 8

    # 3) End-to-end notes_web fixes & features with async mock transport
    monkeypatch.setenv("FIRECRAWL_API_KEYS", "fc-slot-one-1111,fc-slot-two-2222")
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_BASE_URL", "https://api.firecrawl.dev/v2")
    monkeypatch.setenv("FIRECRAWL_INCLUDE_REMAINING_CREDITS", "true")
    monkeypatch.setenv("FIRECRAWL_LOW_CREDIT_THRESHOLD", "50")
    monkeypatch.setenv("FIRECRAWL_INTERACT_IDLE_TIMEOUT_SECONDS", "0.08")

    fc_calls: list[tuple[str, str, str, Any]] = []
    map_counter = 0
    slot1_probe_503 = False

    async def fc_handler(request: httpx.Request) -> httpx.Response:
        nonlocal map_counter
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        payload = json.loads(request.content.decode("utf-8")) if request.content else None
        fc_calls.append((token, request.method, request.url.path, payload))

        if request.method == "GET" and request.url.path == "/v2/team/credit-usage":
            if token == "fc-slot-one-1111" and slot1_probe_503:
                return httpx.Response(503, json={"error": "temporary outage"})
            rem = 0 if token == "fc-slot-one-1111" else 30
            return httpx.Response(200, json={"success": True, "data": {"remainingCredits": rem}})

        if request.method == "POST" and request.url.path == "/v2/scrape":
            url = (payload or {}).get("url", "")
            if token == "fc-slot-one-1111" and "trigger-failover" in url:
                return httpx.Response(402, json={"error": "Insufficient credits"})
            if "cloudflare-shell" in url:
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {"markdown": "Just a moment... Checking your browser", "metadata": {}},
                    },
                )
            if "slow-singleflight" in url:
                await asyncio.sleep(0.05)
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "creditsUsed": 1,
                        "data": {"markdown": "Single-flight article body", "metadata": {"title": "SF"}},
                    },
                )
            if "interact-reap" in url:
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "creditsUsed": 1,
                        "data": {"markdown": "Interact page", "metadata": {"scrapeId": "scr_reap_1"}},
                    },
                )
            wait_ms = (payload or {}).get("waitFor", 0)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "creditsUsed": 1,
                    "data": {
                        "markdown": f"Content wait={wait_ms}",
                        "metadata": {"title": "Page"},
                    },
                },
            )

        if request.method == "DELETE" and request.url.path == "/v2/scrape/scr_reap_1/interact":
            return httpx.Response(200, json={"success": True, "creditsBilled": 2})

        if request.method == "POST" and request.url.path == "/v2/map":
            map_counter += 1
            return httpx.Response(
                200,
                json={"success": True, "creditsUsed": 1, "links": [f"https://example.com/v{map_counter}"]},
            )

        if request.method == "POST" and request.url.path == "/v2/crawl":
            return httpx.Response(200, json={"success": True, "id": "crawl_raw_1"})
        if request.method == "GET" and request.url.path == "/v2/crawl/crawl_raw_1":
            # Slot 1 returns 429 -> allow_affinity_recovery must skip 429 and find job on Slot 2!
            if token == "fc-slot-one-1111":
                return httpx.Response(429, json={"error": "rate limit"})
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "data": [
                        {"markdown": "Raw full page body", "metadata": {"sourceURL": "https://example.com/raw-page"}}
                    ],
                },
            )

        if request.method == "POST" and request.url.path == "/v2/batch/scrape":
            return httpx.Response(200, json={"success": True, "id": "batch_partial_1"})

        return httpx.Response(404, json={"error": "not found"})

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(fc_handler))
    try:
        async with Client(notes_web.mcp) as client:
            # A) Slot 1 402 -> auto failover to Slot 2 + low-balance notice surfaced in burst_summary.notices
            r_fail = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://example.com/trigger-failover"})
            )
            assert r_fail["credit_usage"]["account_slot"] == 2
            notices = r_fail["credit_usage"]["burst_summary"].get("notices", [])
            assert any("slot 1 (exhausted) to slot 2" in n for n in notices)
            assert any("Low Firecrawl balance on slot 2: 30" in n for n in notices)

            # B) Anti-bot shell emits quality_warning and is NOT cached
            r_cf1 = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://example.com/cloudflare-shell"})
            )
            assert "quality_warning" in r_cf1
            r_cf2 = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://example.com/cloudflare-shell"})
            )
            assert r_cf2["cached"] is False

            # C) wait_for_ms uses distinct cache variant
            r_w0 = _parse_payload(await client.call_tool("web_scrape", {"url": "https://example.com/js-page"}))
            assert "Content wait=0" in r_w0["markdown"]
            r_w3 = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://example.com/js-page", "wait_for_ms": 3000})
            )
            assert r_w3["cached"] is False
            assert "Content wait=3000" in r_w3["markdown"]

            # D) web_map(refresh=True) bypasses cache
            m1 = _parse_payload(await client.call_tool("web_map", {"url": "https://example.com"}))
            m2 = _parse_payload(await client.call_tool("web_map", {"url": "https://example.com"}))
            m3 = _parse_payload(await client.call_tool("web_map", {"url": "https://example.com", "refresh": True}))
            assert m1["links"] == ["https://example.com/v1"]
            assert m2["cached"] is True
            assert m3["cached"] is False
            assert m3["links"] == ["https://example.com/v2"]

            # E) Single-flight deduplication on concurrent scrapes with tracking-param normalization
            fc_calls.clear()
            sf_res_a, sf_res_b = await asyncio.gather(
                client.call_tool("web_scrape", {"url": "https://example.com/slow-singleflight?utm_source=x"}),
                client.call_tool("web_scrape", {"url": "https://example.com/slow-singleflight#sec"}),
            )
            p_a, p_b = _parse_payload(sf_res_a), _parse_payload(sf_res_b)
            scrape_posts = [c for c in fc_calls if c[1] == "POST" and c[2] == "/v2/scrape"]
            assert len(scrape_posts) == 1
            assert {p_a["credit_usage"]["credits_used"], p_b["credit_usage"]["credits_used"]} == {0, 1}
            assert any(p.get("deduped_in_flight") is True for p in (p_a, p_b))

            # F) web_crawl(only_main_content=False) -> web_crawl_status preserves main=False variant + 429 affinity recovery
            c_start = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "web_crawl",
                        "arguments": {"url": "https://example.com", "only_main_content": False},
                    },
                )
            )
            assert c_start["id"] == "crawl_raw_1"
            # Simulate server restart losing job affinity, while slot 1 returns 429
            notes_web._firecrawl_pool._job_affinity.clear()
            notes_web._firecrawl_pool.active_index = 0
            c_poll = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_crawl_status", "arguments": {"crawl_id": "crawl_raw_1"}},
                )
            )
            assert c_poll["status"] == "completed"
            # Cached under main=False (does NOT pollute main=True)
            assert notes_web._get_cached_web("scrape", "https://example.com/raw-page", "main=False") is not None
            assert notes_web._get_cached_web("scrape", "https://example.com/raw-page", "main=True") is None

            # G) web_batch_scrape deduplicates URLs and preserves cached_pages when wait=False
            notes_web._set_cached_web("scrape", "https://example.com/cached-one", "main=True", "Cached body", {})
            b_async = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "web_batch_scrape",
                        "arguments": {
                            "urls": [
                                "https://example.com/cached-one",
                                "https://example.com/cached-one?utm_medium=email",
                                "https://example.com/uncached-two",
                            ],
                            "wait": False,
                        },
                    },
                )
            )
            assert b_async["deduped_urls"] == 1
            assert b_async["cache_hits"] == 1
            assert len(b_async["cached_pages"]) == 1
            assert b_async["cached_pages"][0]["url"] == "https://example.com/cached-one"

            # H) web_check_credit_usage refreshes expired rate_limited cooldown & returns server_diagnostics
            slot1_probe_503 = True
            notes_web._firecrawl_pool.mark_status(
                0, "rate_limited", cooldown_sec=0.01, error="HTTP 429", now=time.monotonic() - 5.0
            )
            diag_res = _parse_payload(
                await client.call_tool("call_tool", {"name": "web_check_credit_usage", "arguments": {}})
            )
            assert diag_res["accounts"][0]["status"] == "active"
            assert diag_res["accounts"][0]["cooldown_remaining_sec"] == 0
            assert "server_diagnostics" in diag_res
            assert diag_res["server_diagnostics"]["cache_hits"] >= 1
            assert diag_res["server_diagnostics"]["today_credits_used"] >= 1
            slot1_probe_503 = False

            # I) Interact idle auto-cleanup timer fires and surfaces notice on next call
            fc_calls.clear()
            i_start = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "web_interact_start", "arguments": {"url": "https://example.com/interact-reap"}},
                )
            )
            assert i_start["scrape_id"] == "scr_reap_1"
            await asyncio.sleep(0.16)
            assert any(c[1] == "DELETE" and c[2] == "/v2/scrape/scr_reap_1/interact" for c in fc_calls)
            after_reap = _parse_payload(await client.call_tool("web_scrape", {"url": "https://example.com/js-page"}))
            assert any(
                "Auto-closed idle interact session 'scr_reap_1'" in n
                for n in after_reap["credit_usage"]["burst_summary"].get("notices", [])
            )
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)


@pytest.mark.asyncio
async def test_github_audit_fixes_and_detail_features(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")
    monkeypatch.setenv("GITHUB_API_BASE_URL", "https://api.github.com")
    monkeypatch.setenv("GITHUB_RATE_LIMIT_WARN_THRESHOLD", "100")

    rate_remaining = "25"
    search_remaining = "27"
    seen_raw_paths: list[str] = []
    search_queries: list[str] = []

    def gh_handler(request: httpx.Request) -> httpx.Response:
        raw_path = request.url.raw_path.decode("ascii")
        seen_raw_paths.append(f"{request.method} {raw_path}")
        headers = {
            "X-RateLimit-Remaining": rate_remaining,
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Resource": "core",
            "X-RateLimit-Reset": "999999",
        }
        search_headers = {
            "X-RateLimit-Remaining": search_remaining,
            "X-RateLimit-Limit": "30",
            "X-RateLimit-Resource": "search",
            "X-RateLimit-Reset": "999999",
        }
        path = request.url.path

        if request.method == "GET" and raw_path.startswith("/repos/alice/app/git/trees/feat%2Fmy-branch"):
            return httpx.Response(
                200,
                headers=headers,
                json={"truncated": False, "tree": [{"path": "docs/c# file.md", "type": "blob", "size": 12}]},
            )
        if request.method == "GET" and raw_path.startswith("/repos/alice/app/contents/docs/c%23%20file.md"):
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "path": "docs/c# file.md",
                    "sha": "sha_hash",
                    "size": 12,
                    "encoding": "base64",
                    "content": "aGVsbG8gd29ybGQ=",
                    "html_url": "https://github.com/alice/app/blob/main/docs/c%23%20file.md",
                },
            )
        if request.method == "GET" and raw_path.startswith("/repos/alice/app/contents/empty.txt"):
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "path": "empty.txt",
                    "sha": "sha_empty",
                    "size": 0,
                    "encoding": "base64",
                    "content": "",
                    "html_url": "https://github.com/alice/app/blob/main/empty.txt",
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/commits":
            return httpx.Response(
                200,
                headers=headers,
                json=[
                    {
                        "sha": "c1",
                        "commit": {"message": "", "author": {"name": "alice", "date": "2026-12-01T00:00:00Z"}},
                        "html_url": "https://github.com/alice/app/commit/c1",
                    }
                ],
            )
        if request.method == "GET" and path == "/repos/alice/app/commits/c1":
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "sha": "c1",
                    "commit": {"message": "test"},
                    "stats": {"total": 2},
                    "files": [{"filename": "a.py", "status": "modified", "patch": "@@ -1 +1 @@\n-old\n+new"}],
                },
            )
        if request.method == "GET" and raw_path == "/repos/alice/app/compare/main...feat%2Fmy-branch":
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "status": "ahead",
                    "ahead_by": 1,
                    "behind_by": 0,
                    "total_commits": 1,
                    "html_url": "https://github.com/alice/app/compare/main...feat/my-branch",
                    "files": [{"filename": "a.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b"}],
                },
            )
        if request.method == "GET" and path == "/repos/alice/app":
            return httpx.Response(200, headers=headers, json={"default_branch": "main", "private": False})
        if request.method == "GET" and path == "/repos/alice/app/zipball/feat/my-branch":
            return httpx.Response(302, headers={**headers, "Location": "https://codeload.github.com/zip-slash"})
        if request.method == "GET" and path == "/search/issues":
            search_queries.append(request.url.params.get("q", ""))
            return httpx.Response(200, headers=search_headers, json={"total_count": 0, "items": []})
        if request.method == "GET" and path == "/repos/alice/app/pulls/9":
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "number": 9,
                    "title": "Long PR",
                    "state": "open",
                    "head": {"ref": "feat/my-branch", "sha": "h9"},
                    "base": {"ref": "main"},
                    "user": {"login": "alice"},
                    "html_url": "https://github.com/alice/app/pull/9",
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/pulls/9/files":
            return httpx.Response(
                200,
                headers=headers,
                json=[{"filename": "x.py", "status": "modified", "patch": "@@ -1 +1 @@\n-x\n+y"}],
            )
        if request.method == "GET" and path in {
            "/repos/alice/app/pulls/9/reviews",
            "/repos/alice/app/pulls/9/comments",
        }:
            return httpx.Response(200, headers=headers, json=[])
        if request.method == "GET" and path == "/repos/alice/app/issues/9/comments":
            return httpx.Response(
                200,
                headers=headers,
                json=[
                    {
                        "id": idx,
                        "user": {"login": "alice"},
                        "created_at": "2026-12-01T00:00:00Z",
                        "body": f"comment-{idx}",
                    }
                    for idx in range(1, 36)
                ],
            )
        if request.method == "GET" and path == "/repos/alice/app/git/ref/heads/feat/my-branch":
            return httpx.Response(200, headers=headers, json={"object": {"sha": "base_sha_9"}})
        if request.method == "GET" and path == "/repos/alice/app/git/commits/base_sha_9":
            return httpx.Response(200, headers=headers, json={"tree": {"sha": "feat/my-branch"}})
        if request.method == "GET" and path == "/repos/alice/app/contents/a.py":
            return httpx.Response(
                200,
                headers=headers,
                json={"path": "a.py", "sha": "s_a", "size": 5, "encoding": "base64", "content": "eCA9IDEK"},
            )
        if request.method == "PUT" and raw_path.startswith("/repos/alice/app/contents/docs/c%23%20file.md"):
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "content": {"path": "docs/c# file.md", "html_url": "https://github.com/alice/app/blob/main/x"},
                    "commit": {"sha": "abcdef123456"},
                },
            )
        if request.method == "POST" and path == "/repos/alice/app/issues/9/comments":
            return httpx.Response(
                201,
                headers=headers,
                json={"id": 888, "html_url": "https://github.com/alice/app/issues/9#issuecomment-888"},
            )
        return httpx.Response(404, headers=headers, json={"message": "Not Found"})

    github_personal.set_test_transport(httpx.MockTransport(gh_handler))
    try:
        async with Client(github_personal.mcp) as client:
            # 1) Slash branch & '#' path encoding + low rate_limit_warning
            tree = _parse_payload(
                await client.call_tool("gh_get_repo_tree", {"owner": "alice", "repo": "app", "ref": "feat/my-branch"})
            )
            assert tree["entries"][0]["path"] == "docs/c# file.md"
            assert "rate_limit_warning" in tree

            file_hash = _parse_payload(
                await client.call_tool(
                    "gh_get_file_contents", {"owner": "alice", "repo": "app", "path": "docs/c# file.md"}
                )
            )
            assert "hello world" in file_hash["content"]

            # 0-byte file uses base64 empty content in 1 GET request without extra raw fetch
            seen_raw_paths.clear()
            empty_file = _parse_payload(
                await client.call_tool("gh_get_file_contents", {"owner": "alice", "repo": "app", "path": "empty.txt"})
            )
            assert empty_file["size"] == 0
            assert len(seen_raw_paths) == 1

            # 2) max_chars=0 / max_patch_chars=0 does NOT exhaust diff budget; empty commit msg does not crash
            rate_remaining = "4500"
            commits = _parse_payload(
                await client.call_tool(
                    "call_tool", {"name": "gh_list_commits", "arguments": {"owner": "alice", "repo": "app", "limit": 0}}
                )
            )
            assert commits["commits"][0]["message"] == ""
            assert commits["commits"][0]["short_sha"] == "c1"
            assert "rate_limit_warning" not in commits

            diff0 = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_get_commit_diff",
                        "arguments": {"owner": "alice", "repo": "app", "sha": "c1", "max_chars": 0},
                    },
                )
            )
            assert "exhausted" not in diff0["files"][0]["patch"]

            cmp0 = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_compare_commits",
                        "arguments": {
                            "owner": "alice",
                            "repo": "app",
                            "base": "main",
                            "head": "feat/my-branch",
                            "max_chars": 0,
                        },
                    },
                )
            )
            assert "exhausted" not in cmp0["files"][0]["patch"]

            # PR detail returns latest 30 comments + comments_truncated=True
            pr9 = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_get_pull_request_detail",
                        "arguments": {"owner": "alice", "repo": "app", "pr_number": 9, "max_patch_chars": 0},
                    },
                )
            )
            assert "exhausted" not in pr9["files"][0]["patch"]
            assert pr9["comments_truncated"] is True
            assert len(pr9["issue_comments"]) == 30
            assert pr9["issue_comments"][0]["body"] == "comment-6"
            assert pr9["issue_comments"][-1]["body"] == "comment-35"

            # 3) Archive download sanitizes '/' in curl -o
            dl = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_get_archive_download_url",
                        "arguments": {"owner": "alice", "repo": "app", "ref": "feat/my-branch"},
                    },
                )
            )
            assert "-o app-feat-my-branch.zip" in dl["curl_cmd"]

            # 4) Cross-repo search respects explicit repo:/involves: and scales rate_limit_warning per bucket
            search_res_ok = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_search_my_issues_and_prs", "arguments": {"query": "repo:alice/app involves:bob"}},
                )
            )
            assert "author:alice" not in search_queries[-1]
            assert "repo:alice/app involves:bob" in search_queries[-1]
            assert "rate_limit_warning" not in search_res_ok

            search_remaining = "5"
            search_res_low = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_search_my_issues_and_prs", "arguments": {"query": "repo:alice/app involves:bob"}},
                )
            )
            assert "rate_limit_warning" in search_res_low
            assert "(search)" in search_res_low["rate_limit_warning"]
            assert "5/30" in search_res_low["rate_limit_warning"]

            # Core bucket must stay unaffected after a low search bucket response
            core_after_search = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_list_commits", "arguments": {"owner": "alice", "repo": "app", "limit": 1}},
                )
            )
            assert "rate_limit_warning" not in core_after_search

            # 5) Cancelling patches abort instead of making an empty commit
            noop_patch = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat/my-branch",
                        "file_paths": ["a.py", "a.py"],
                        "old_strings": ["x = 1", "x = 2"],
                        "new_strings": ["x = 2", "x = 1"],
                        "message": "cancel out",
                    },
                )
            )
            assert noop_patch["isError"] is True
            assert "no net changes" in noop_patch["error"]

            # 6) Write tools return change_receipt
            put_res = _parse_payload(
                await client.call_tool(
                    "gh_create_or_update_file",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "path": "docs/c# file.md",
                        "content": "updated",
                        "message": "update doc",
                        "branch": "feat/my-branch",
                    },
                )
            )
            assert put_res["change_receipt"]["short_sha"] == "abcdef1"
            assert "alice/app@feat/my-branch" in put_res["change_receipt"]["summary_line"]

            cmt_res = _parse_payload(
                await client.call_tool(
                    "gh_comment_issue_or_pr",
                    {"owner": "alice", "repo": "app", "issue_number": 9, "body": "LGTM"},
                )
            )
            assert cmt_res["change_receipt"]["action"] == "comment_issue_or_pr"
            assert cmt_res["change_receipt"]["comment_id"] == 888

            # 7) Owner/repo slug validation blocks '../' write-allowlist bypass with 0 HTTP calls
            seen_raw_paths.clear()
            trav_res = _parse_payload(
                await client.call_tool(
                    "gh_create_issue",
                    {"owner": "alice", "repo": "../victim/target", "title": "pwn"},
                )
            )
            assert trav_res["isError"] is True
            assert "Invalid GitHub repo" in trav_res["error"]
            assert seen_raw_paths == []

            # 8) gh_push_multiple_files supports dry_run and expected_head_sha guard
            dry_res = _parse_payload(
                await client.call_tool(
                    "gh_push_multiple_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat/my-branch",
                        "file_paths": ["new.py"],
                        "file_contents": ["print(1)\n"],
                        "message": "dry run",
                        "dry_run": True,
                    },
                )
            )
            assert dry_res["dry_run"] is True
            assert dry_res["files_to_update"] == ["new.py"]

            sha_mismatch = _parse_payload(
                await client.call_tool(
                    "gh_push_multiple_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat/my-branch",
                        "file_paths": ["new.py"],
                        "file_contents": ["print(1)\n"],
                        "message": "push",
                        "expected_head_sha": "wrong_sha",
                    },
                )
            )
            assert sha_mismatch["isError"] is True
            assert "head SHA mismatch" in sha_mismatch["error"]
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_audit_remediation_url_guard_single_flight_stats_and_ledger_jobs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-url-guard-key")
    monkeypatch.setenv("FIRECRAWL_API_BASE_URL", "https://api.firecrawl.dev/v2")
    monkeypatch.delenv("FIRECRAWL_ALLOW_PRIVATE_URLS", raising=False)

    async def fc_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v2/scrape":
            await asyncio.sleep(0.03)
            return httpx.Response(
                200,
                json={"success": True, "creditsUsed": 1, "data": {"markdown": "Safe article", "metadata": {}}},
            )
        return httpx.Response(404, json={"error": "not found"})

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(fc_handler))
    try:
        async with Client(notes_web.mcp) as client:
            # 1) Non-HTTP and private/localhost URLs are blocked before hitting Firecrawl
            bad_scheme = _parse_payload(await client.call_tool("web_scrape", {"url": "file:///etc/passwd"}))
            assert bad_scheme["isError"] is True
            assert "http and https" in bad_scheme["error"]
            assert bad_scheme["credit_usage"]["credits_used"] == 0

            bad_local = _parse_payload(await client.call_tool("web_scrape", {"url": "http://127.0.0.1:8081/mcp"}))
            assert bad_local["isError"] is True
            assert "Blocked private" in bad_local["error"]

            # 2) Single-flight concurrent scrapes count 1 miss + 1 hit (not 2 misses)
            notes_web.clear_web_cache()
            r1, r2 = await asyncio.gather(
                client.call_tool("web_scrape", {"url": "https://example.com/sf-accurate"}),
                client.call_tool("web_scrape", {"url": "https://example.com/sf-accurate"}),
            )
            p1, p2 = _parse_payload(r1), _parse_payload(r2)
            assert p1["untrusted_external_content"] is True
            assert p2["untrusted_external_content"] is True
            assert notes_web._cache_stats["misses"] == 1
            assert notes_web._cache_stats["hits"] == 1

        # 3) Persistent job_credits in burst ledger prevents double-counting across restarts
        ledger_file = tmp_path / "fc_job_ledger.json"
        monkeypatch.setenv("FIRECRAWL_USAGE_LEDGER_PATH", str(ledger_file))
        notes_web._firecrawl_burst_ledger.reset()
        notes_web._firecrawl_burst_ledger.record(
            tool="web_crawl_status",
            credits_used=5,
            scope="job_total",
            precision="exact",
            cached=False,
            job_id="crawl_persist_1",
            is_error=False,
            now=100.0,
        )
        assert notes_web._firecrawl_burst_ledger.get_today_credits() == 5

        notes_web._firecrawl_burst_ledger.reset()
        notes_web._firecrawl_burst_ledger.record(
            tool="web_crawl_status",
            credits_used=5,
            scope="job_total",
            precision="exact",
            cached=False,
            job_id="crawl_persist_1",
            is_error=False,
            now=200.0,
        )
        assert notes_web._firecrawl_burst_ledger.get_today_credits() == 5
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)


def test_diagnose_patch_miss_wide_snippet_and_first_mismatch_line() -> None:
    """Fuzzy miss diagnostics should avoid 600-char truncation and pinpoint the first differing line."""
    lines = [f"const item_{i:02d} = 'value_{i:02d}_padding_for_realistic_line_length';" for i in range(1, 36)]
    buf = "\n".join(lines)
    target_lines = list(lines[2:32])  # 30 lines (> 600 chars)
    target_lines[10] = "const item_13 = 'WRONG_EXPECTED_VALUE';"
    target = "\n".join(target_lines)

    matches = github_personal._diagnose_patch_miss(buf, target)
    assert matches
    top = matches[0]
    assert top["reason"] == "closest_fuzzy_match"
    assert top["start_line"] == 3
    assert top["end_line"] == 32
    assert len(top["snippet"]) > 600
    assert "32: const item_32" in top["snippet"]
    assert top["first_mismatch_line"] == 13
    assert "WRONG_EXPECTED_VALUE" in top["expected_line"]
    assert "value_13_padding" in top["actual_line"]


@pytest.mark.asyncio
async def test_gh_patch_files_collects_multiple_patch_errors_atomically(monkeypatch: pytest.MonkeyPatch) -> None:
    """Multi-file gh_patch_files should collect all validation failures in one response with 0 writes."""
    monkeypatch.setenv("GITHUB_PAT", "ghp_test_token")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")

    write_calls: list[str] = []
    files = {
        "a.py": "def alpha():\n    return 1\n",
        "b.py": "def beta():\n    return 1\n\ndef gamma():\n    return 1\n",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            write_calls.append(f"{request.method} {request.url.path}")
            return httpx.Response(500, json={"message": "unexpected write"})
        path = request.url.path
        if path == "/repos/alice/demo/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "head_sha_1"}})
        if path == "/repos/alice/demo/git/commits/head_sha_1":
            return httpx.Response(200, json={"tree": {"sha": "tree_sha_1"}})
        if path == "/repos/alice/demo/git/trees/tree_sha_1":
            return httpx.Response(
                200,
                json={"tree": [{"path": k, "type": "blob", "mode": "100644"} for k in files]},
            )
        for name, content in files.items():
            if path == f"/repos/alice/demo/contents/{name}":
                encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
                return httpx.Response(200, json={"encoding": "base64", "content": encoded, "size": len(content)})
        return httpx.Response(404, json={"message": "Not Found"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            res = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "main",
                        "file_paths": ["a.py", "b.py"],
                        "old_strings": ["def alpha():\n    return 999", "    return 1"],
                        "new_strings": ["def alpha():\n    return 2", "    return 2"],
                        "message": "multi fail",
                    },
                )
            )
            assert res["isError"] is True
            assert "2 patches failed validation" in res["error"]
            assert len(res["patch_errors"]) == 2
            assert res["patch_errors"][0]["patch_index"] == 0
            assert res["patch_errors"][0]["path"] == "a.py"
            assert res["patch_errors"][0]["closest_matches"][0]["first_mismatch_line"] == 2
            assert res["patch_errors"][1]["patch_index"] == 1
            assert res["patch_errors"][1]["path"] == "b.py"
            assert [loc["line"] for loc in res["patch_errors"][1]["match_locations"]] == [2, 5]
            assert res["closest_matches"][0]["first_mismatch_line"] == 2
            assert write_calls == []
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_gh_patch_files_mixed_create_delete_and_include_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    """gh_patch_files supports atomic patch + create (old_string='') + delete_paths and omits diff_preview by default."""
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")
    monkeypatch.setenv("GITHUB_API_BASE_URL", "https://api.github.com")

    committed_trees: list[list[dict[str, Any]]] = []
    blob_contents: dict[str, str] = {}
    blob_seq = 0

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal blob_seq
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        path = request.url.path
        if request.method == "GET" and path == "/repos/alice/demo/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "head_sha_1"}})
        if request.method == "GET" and path == "/repos/alice/demo/git/commits/head_sha_1":
            return httpx.Response(200, json={"tree": {"sha": "base_tree_1"}})
        if request.method == "GET" and path == "/repos/alice/demo/git/trees/base_tree_1":
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": "app.py", "type": "blob", "mode": "100644", "size": 40},
                        {"path": "legacy.txt", "type": "blob", "mode": "100644", "size": 12},
                    ],
                },
            )
        if request.method == "GET" and path == "/repos/alice/demo/contents/app.py":
            raw = base64.b64encode(b"VERSION = 1\nNAME = 'demo'\n").decode("ascii")
            return httpx.Response(200, json={"encoding": "base64", "content": raw, "size": 26})
        if request.method == "POST" and path == "/repos/alice/demo/git/blobs":
            blob_seq += 1
            sha = f"blob_{blob_seq}"
            blob_contents[sha] = body["content"]
            return httpx.Response(201, json={"sha": sha})
        if request.method == "POST" and path == "/repos/alice/demo/git/trees":
            committed_trees.append(body["tree"])
            return httpx.Response(201, json={"sha": "new_tree_1"})
        if request.method == "POST" and path == "/repos/alice/demo/git/commits":
            return httpx.Response(
                201, json={"sha": "new_commit_1", "html_url": "https://github.com/alice/demo/commit/new_commit_1"}
            )
        if request.method == "PATCH" and path == "/repos/alice/demo/git/refs/heads/main":
            return httpx.Response(200, json={"object": {"sha": "new_commit_1"}})
        return httpx.Response(404, json={"message": f"Not Found: {request.method} {path}"})

    github_personal.set_test_transport(httpx.MockTransport(gh_handler))
    try:
        async with Client(github_personal.mcp) as client:
            # 1. Guard: old_string="" on an ALREADY EXISTING file must be rejected with 0 writes
            err_exists = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "main",
                        "file_paths": ["app.py"],
                        "old_strings": [""],
                        "new_strings": ["overwritten"],
                        "message": "should fail",
                    },
                )
            )
            assert err_exists["isError"] is True
            assert "already exists" in err_exists["error"]
            assert len(committed_trees) == 0

            # 2. Guard: delete_paths on a non-existent file must be rejected with 0 writes
            err_missing_del = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "main",
                        "file_paths": [],
                        "old_strings": [],
                        "new_strings": [],
                        "delete_paths": ["does_not_exist.txt"],
                        "message": "should fail",
                    },
                )
            )
            assert err_missing_del["isError"] is True
            assert "does not exist" in err_missing_del["error"]
            assert len(committed_trees) == 0

            # 3. Mixed atomic commit: modify app.py + create new_file.py + delete legacy.txt (default omits diff_preview)
            res = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "main",
                        "file_paths": ["app.py", "new_file.py"],
                        "old_strings": ["VERSION = 1", ""],
                        "new_strings": ["VERSION = 2", "print('hello')\n"],
                        "delete_paths": ["legacy.txt"],
                        "message": "mixed atomic commit",
                    },
                )
            )
            assert "isError" not in res
            assert "diff_preview" not in res
            assert res["files_updated"] == ["app.py"]
            assert res["files_created"] == ["new_file.py"]
            assert res["files_deleted"] == ["legacy.txt"]
            assert res["change_receipt"]["files_changed"] == 3
            assert len(committed_trees) == 1
            by_path = {entry["path"]: entry for entry in committed_trees[0]}
            assert set(by_path) == {"app.py", "new_file.py", "legacy.txt"}
            assert by_path["legacy.txt"]["sha"] is None
            assert "VERSION = 2" in blob_contents[by_path["app.py"]["sha"]]
            assert blob_contents[by_path["new_file.py"]["sha"]] == "print('hello')\n"

            # 4. include_diff=True explicitly includes diff_preview on dry_run=False
            res_diff = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "main",
                        "file_paths": ["app.py"],
                        "old_strings": ["VERSION = 1"],
                        "new_strings": ["VERSION = 3"],
                        "message": "with diff",
                        "include_diff": True,
                    },
                )
            )
            assert "isError" not in res_diff
            assert "+VERSION = 3" in res_diff["diff_preview"]
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_notes_web_metadata_slimming_and_search_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test-notes-web")
    search_calls = 0

    async def fc_handler(request: httpx.Request) -> httpx.Response:
        nonlocal search_calls
        payload = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.method == "POST" and request.url.path == "/v2/scrape":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "creditsUsed": 1,
                    "data": {
                        "markdown": "A" * 1800 + "B" * 1800,
                        "metadata": {
                            "title": "Clean Title",
                            "sourceURL": payload.get("url", ""),
                            "ogImage": "https://cdn.example.com/huge-og.png",
                            "twitterCard": "summary_large_image",
                            "favicon": "https://example.com/favicon.ico",
                            "viewport": "width=device-width, initial-scale=1",
                        },
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/v2/search":
            search_calls += 1
            await asyncio.sleep(0.05)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "creditsUsed": 2,
                    "data": [{"title": "Result 1", "url": "https://example.com/r1", "description": "Snippet"}],
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    notes_web.set_test_transports(firecrawl=httpx.MockTransport(fc_handler))
    try:
        async with Client(notes_web.mcp) as client:
            # 1) First page keeps slimmed metadata (SEO noise dropped), offset>0 omits metadata
            r_p1 = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://example.com/long-post", "max_chars": 1500},
                )
            )
            assert r_p1["metadata"] == {"title": "Clean Title", "sourceURL": "https://example.com/long-post"}
            assert r_p1["truncated"] is True

            r_p2 = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://example.com/long-post", "offset": r_p1["next_offset"], "max_chars": 1500},
                )
            )
            assert r_p2["cached"] is True
            assert "metadata" not in r_p2

            # 2) web_search deduplicates concurrent identical calls and warns on invalid country
            s1, s2 = await asyncio.gather(
                client.call_tool("web_search", {"query": "fastmcp test", "country": "China"}),
                client.call_tool("web_search", {"query": "fastmcp test", "country": "China"}),
            )
            p_s1 = _parse_payload(s1)
            p_s2 = _parse_payload(s2)
            assert search_calls == 1
            assert "warning" in p_s1 and "China" in p_s1["warning"]
            assert sorted([p_s1["credit_usage"]["credits_used"], p_s2["credit_usage"]["credits_used"]]) == [0, 2]
            assert any(p.get("deduped_in_flight") is True for p in (p_s1, p_s2))
    finally:
        notes_web.set_test_transports(notes=None, firecrawl=None)
