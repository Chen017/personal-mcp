from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastmcp import Client

from servers import notes_web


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


def test_firecrawl_burst_gap_default_is_300(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIRECRAWL_BURST_GAP_SECONDS", raising=False)
    assert notes_web._firecrawl_burst_gap_seconds() == 300.0

    notes_web._firecrawl_burst_ledger.reset()
    s1 = notes_web._firecrawl_burst_ledger.record(
        tool="web_scrape",
        credits_used=1,
        scope="this_call",
        precision="exact",
        cached=False,
        job_id="",
        is_error=False,
        started_at=100.0,
        now=102.0,
    )
    assert s1["burst_seq"] == 1

    # 180s gap is within the 300s default window -> same burst
    s2 = notes_web._firecrawl_burst_ledger.record(
        tool="web_scrape",
        credits_used=1,
        scope="this_call",
        precision="exact",
        cached=False,
        job_id="",
        is_error=False,
        started_at=282.0,
        now=284.0,
    )
    assert s2["burst_seq"] == 2
    assert s2["burst_total_credits"] == 2

    # 305s gap exceeds 300s -> resets burst
    s3 = notes_web._firecrawl_burst_ledger.record(
        tool="web_scrape",
        credits_used=1,
        scope="this_call",
        precision="exact",
        cached=False,
        job_id="",
        is_error=False,
        started_at=590.0,
        now=591.0,
    )
    assert s3["burst_seq"] == 1
    assert s3["burst_total_credits"] == 1


def test_clean_old_reddit_markdown_helper() -> None:
    nav_bar = (
        "[jump to content](#content)\n\n"
        "my subreddits\n\n"
        "edit subscriptions\n"
        + " - ".join(f"[sub{i}](https://old.reddit.com/r/sub{i}/)" for i in range(60))
        + "\n[more »](https://old.reddit.com/subreddits/)\n\n"
    )
    body = "# r/MachineLearning\n\n1. Top research paper discussion with detailed commentary."
    full = nav_bar + body

    cleaned = notes_web._clean_old_reddit_markdown("https://old.reddit.com/r/MachineLearning/", full)
    assert cleaned == body
    assert "jump to content" not in cleaned
    assert "my subreddits" not in cleaned

    # Safe fallback: marker absent -> returns original markdown unchanged
    no_marker = "[jump to content](#content)\nmy subreddits\n# Actual Post\nHello world"
    assert notes_web._clean_old_reddit_markdown("https://old.reddit.com/r/test/", no_marker) == no_marker

    # Safe fallback: nothing after marker -> never empties out the page
    marker_only = "[jump to content](#content)\nmy subreddits\n[more »](https://old.reddit.com/subreddits/)   "
    assert notes_web._clean_old_reddit_markdown("https://old.reddit.com/r/test/", marker_only) == marker_only

    # Non-old.reddit.com URL is untouched
    assert notes_web._clean_old_reddit_markdown("https://www.reddit.com/r/test/", full) == full


def test_detect_collapsed_code_block_newlines_helper() -> None:
    clean_md = "# Guide\n\n```python\nimport os\nimport sys\n\ndef main():\n    return os.getcwd()\n```\n"
    assert notes_web._detect_collapsed_code_block_newlines(clean_md) is False

    # Long prose outside code blocks must not trigger
    long_prose = "# Article\n\n" + ("word " * 100) + "\n\n```python\nx = 1\n```\n"
    assert notes_web._detect_collapsed_code_block_newlines(long_prose) is False

    # Single line > 220 chars inside fenced code block triggers
    long_code_line = "```python\n" + ("x = 1; " * 40) + "\n```\n"
    assert notes_web._detect_collapsed_code_block_newlines(long_code_line) is True

    # Glued imports trigger
    glued_imports = "```python\nimport osimport sys\nprint(sys.version)\n```\n"
    assert notes_web._detect_collapsed_code_block_newlines(glued_imports) is True

    spaced_glued_imports = "```python\nimport os import sys\n```\n"
    assert notes_web._detect_collapsed_code_block_newlines(spaced_glued_imports) is True

    # Glued statement token triggers
    glued_def = '```python\nprint("hi")def run(): pass\n```\n'
    assert notes_web._detect_collapsed_code_block_newlines(glued_def) is True


@pytest.mark.asyncio
async def test_web_scrape_and_batch_old_reddit_cleanup_and_code_collapse_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-pr3-test-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)

    nav_bar = (
        "[jump to content](#content)\nmy subreddits\n"
        + " - ".join(f"[r{i}](https://old.reddit.com/r/r{i}/)" for i in range(40))
        + "\n[more »](https://old.reddit.com/subreddits/)\n\n"
    )
    reddit_body = "# Real Reddit Post\n" + ("Detailed community discussion content. " * 10)
    collapsed_code_article = (
        "# FastAPI Tutorial\n\n"
        + ("Introductory explanation text. " * 12)
        + "\n```python\nimport osimport sysimport json\n```\n"
    )

    fc_calls: list[dict[str, Any]] = []

    def k_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        results = []
        for u in body.get("urls") or []:
            if "old.reddit.com" in u:
                results.append({"url": u, "title": "Old Reddit", "content": nav_bar + reddit_body})
            elif "code-blog" in u:
                results.append({"url": u, "title": "Code Blog", "content": collapsed_code_article})
            else:
                results.append({"url": u, "title": "Normal", "content": "# Normal\n" + ("Clean text. " * 20)})
        return httpx.Response(200, json={"results": results})

    def fc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        fc_calls.append(body)
        return httpx.Response(
            200,
            json={
                "success": True,
                "creditsUsed": 1,
                "data": {
                    "markdown": "# FastAPI Tutorial\n\n```python\nimport os\nimport sys\nimport json\n```\n",
                    "metadata": {"title": "Code Blog", "sourceURL": body.get("url", "")},
                },
            },
        )

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            # 1) old.reddit.com nav bar stripped in web_scrape
            r_red = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://old.reddit.com/r/python/comments/1/test"})
            )
            assert r_red["provider"] == "keenable"
            assert r_red["markdown"].startswith("# Real Reddit Post")
            assert "my subreddits" not in r_red["markdown"]
            assert len(fc_calls) == 0

            # 2) old.reddit.com nav bar stripped in web_batch_scrape
            r_batch = _parse_payload(
                await client.call_tool(
                    "web_batch_scrape",
                    {"urls": ["https://old.reddit.com/r/python/comments/2/batch"]},
                )
            )
            assert r_batch["pages"][0]["markdown"].startswith("# Real Reddit Post")
            assert "jump to content" not in r_batch["pages"][0]["markdown"]

            # 3) Collapsed code block on Keenable attaches hint WITHOUT spending Firecrawl credits
            r_code = _parse_payload(await client.call_tool("web_scrape", {"url": "https://code-blog.example.com/post"}))
            assert r_code["provider"] == "keenable"
            assert r_code["credit_usage"]["credits_used"] == 0
            assert "force_firecrawl=True" in r_code["hint"]
            assert "collapsed newlines" in r_code["hint"].lower()
            assert len(fc_calls) == 0

            # Cached follow-up still retains the hint
            r_code_cached = _parse_payload(
                await client.call_tool("web_scrape", {"url": "https://code-blog.example.com/post"})
            )
            assert r_code_cached["cached"] is True
            assert "force_firecrawl=True" in r_code_cached["hint"]

            # Explicit force_firecrawl=True returns clean Firecrawl result without Keenable collapse hint
            r_fc = _parse_payload(
                await client.call_tool(
                    "web_scrape",
                    {"url": "https://code-blog.example.com/post", "force_firecrawl": True},
                )
            )
            assert r_fc["provider"] == "firecrawl"
            assert "collapsed newlines" not in str(r_fc.get("hint") or "").lower()
            assert len(fc_calls) == 1
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_web_search_and_scrape_docstrings_and_credit_usage_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-pr3-diag-key")
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)

    def k_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        urls = body.get("urls") or []
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": u,
                        "title": "OK",
                        "content": "403 Forbidden - Access Denied" if "blocked" in u else f"Clean body for {u}",
                    }
                    for u in urls
                ]
            },
        )

    def fc_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/team/credit-usage":
            return httpx.Response(200, json={"success": True, "data": {"remainingCredits": 400}})
        return httpx.Response(
            200,
            json={"success": True, "creditsUsed": 1, "data": {"markdown": "FC ok", "metadata": {}}},
        )

    notes_web.set_test_transports(
        keenable=httpx.MockTransport(k_handler),
        firecrawl=httpx.MockTransport(fc_handler),
    )
    try:
        async with Client(notes_web.mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}

            # Docstring & parameter schema checks for Items 3 & 4
            ws = tools["web_search"]
            assert 'provider="firecrawl"' in (ws.description or "")
            assert "tbs" in (ws.description or "")
            assert "site:" in (ws.description or "")
            tbs_desc = ws.input_schema["properties"]["tbs"]["description"]
            assert "firecrawl" in tbs_desc.lower()

            wsc = tools["web_scrape"]
            assert "force_firecrawl=True" in (wsc.description or "")
            assert "collapse" in (wsc.description or "").lower()

            # Item 5: web_check_credit_usage deduplicates keenable & clarifies fetch_requests vs fetched_urls
            await client.call_tool(
                "web_batch_scrape",
                {
                    "urls": [
                        "https://example.com/a",
                        "https://example.com/b",
                        "https://example.com/blocked",
                    ]
                },
            )
            chk = _parse_payload(
                await client.call_tool("call_tool", {"name": "web_check_credit_usage", "arguments": {}})
            )
            assert "keenable" in chk
            assert "keenable" not in chk["server_diagnostics"]
            assert chk["keenable"]["fetch_requests"] == 1
            assert chk["keenable"]["fetch_calls"] == 1
            assert chk["keenable"]["fetched_urls"] == 3
            assert chk["server_diagnostics"]["routing_stats"]["keenable_fetch_hits"] == 2
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_notes_search_whole_word_and_formula_and_read_table_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOTES_INTERNAL_TOKEN", "test-internal-token")
    monkeypatch.setenv("NOTES_RPC_URL", "http://127.0.0.1:8081/mcp")

    search_mode = "mixed"

    def notes_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        if tool == "search_notes":
            if search_mode == "mixed":
                items = [
                    {
                        "doc_id": "d_sub",
                        "title": "Smart Manufacturing Systems",
                        "snippet": "Modern manufacturing pipelines use sensors.",
                    },
                    {
                        "doc_id": "d_exact",
                        "title": "Computability: Turing Machines",
                        "snippet": "Let Formula be a Turing machine; the formula for runtime is Formula.",
                    },
                ]
            elif search_mode == "substring_only":
                items = [
                    {
                        "doc_id": "d_sub_only",
                        "title": "Smart Manufacturing Systems",
                        "snippet": "Manufacturing overview with Formula.",
                    }
                ]
            else:
                items = [
                    {
                        "doc_id": "d_zh",
                        "title": "图灵机定义",
                        "snippet": "设 Formula 为一个确定性图灵机。",
                    }
                ]
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "structuredContent": {"results": items, "total_returned": len(items)},
                        "isError": False,
                    },
                },
            )

        if tool == "read_document":
            dirty_md = (
                "# Complexity Table\n\n"
                "| Algorithm | Complexity | Notes |\n"
                "| --- | --- | --- |\n"
                '| Sort | $O(n \\log n)$ | <p><span data-type="text">Line 1&#10;Line 2</span></p>\u200d |\n'
                '| Search | $O(\\log n)$ | <p><span data-type="text">First</span></p><p><span data-type="text">Second</span></p> |\n\n'
                "For any $a < p$, consider:\n"
                "$$\\sum_{i=1}^n i = \\frac{n(n+1)}{2}$$\n\n"
                '```html\n<p><span data-type="text">keep literal html in code fence</span></p>\n```\n'
            )
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "structuredContent": {"title": "Complexity", "content": dirty_md},
                        "isError": False,
                    },
                },
            )
        return httpx.Response(404, json={"error": "unknown tool"})

    notes_web.set_test_transports(notes=httpx.MockTransport(notes_handler))
    try:
        async with Client(notes_web.mcp) as client:
            # 1) Whole-word match prioritized for pure ASCII query ("Turing" excludes "Manufacturing")
            r_exact = _parse_payload(await client.call_tool("notes_search_notes", {"query": "Turing"}))
            assert r_exact["total_returned"] == 1
            assert [r["doc_id"] for r in r_exact["results"]] == ["d_exact"]
            snippet = r_exact["results"][0]["snippet"]
            assert snippet == "Let [Math] be a Turing machine; the formula for runtime is [Math]."

            # 2) Substring fallback when zero whole-word matches exist
            search_mode = "substring_only"
            r_sub = _parse_payload(await client.call_tool("notes_search_notes", {"query": "Turing"}))
            assert r_sub["total_returned"] == 1
            assert r_sub["results"][0]["doc_id"] == "d_sub_only"
            assert r_sub["results"][0]["snippet"] == "Manufacturing overview with [Math]."

            # 3) Non-ASCII query still cleans Formula placeholder cleanly
            search_mode = "cjk"
            r_zh = _parse_payload(await client.call_tool("notes_search_notes", {"query": "图灵机"}))
            assert r_zh["results"][0]["snippet"] == "设 [Math] 为一个确定性图灵机。"

            # 4) notes_read_document strips SiYuan HTML table wrappers, &#10;, and ZWJ without harming LaTeX/tables
            r_doc = _parse_payload(await client.call_tool("notes_read_document", {"share": "demo", "doc_id": "d1"}))
            content = r_doc["content"]
            assert "<span" not in content.split("```html")[0]
            assert "<p>" not in content.split("```html")[0]
            assert "&#10;" not in content
            assert "\u200d" not in content
            assert "| Sort | $O(n \\log n)$ | Line 1 Line 2 |" in content
            assert "| Search | $O(\\log n)$ | First Second |" in content
            assert "For any $a < p$, consider:" in content
            assert "$$\\sum_{i=1}^n i = \\frac{n(n+1)}{2}$$" in content
            assert '<p><span data-type="text">keep literal html in code fence</span></p>' in content
    finally:
        notes_web.set_test_transports()


@pytest.mark.asyncio
async def test_notes_batch_read_content_outline_and_error_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTES_INTERNAL_URL", "http://127.0.0.1:9999/mcp")
    monkeypatch.setenv("NOTES_INTERNAL_TOKEN", "test-token")

    rpc_calls: list[tuple[str, dict]] = []

    def notes_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        params = body["params"]
        name = params["name"]
        args = params["arguments"]
        rpc_calls.append((name, args))
        did = args.get("doc_id", "")

        if did == "d_missing":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"isError": True, "content": [{"type": "text", "text": "Document not found"}]},
                },
            )
        if name == "get_document_outline":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "structuredContent": {
                            "doc_id": did,
                            "title": f"Lecture {did}",
                            "headings": [{"level": 1, "text": f"Heading {did}", "offset": 0}],
                        }
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "structuredContent": {
                        "doc_id": did,
                        "title": f"Doc {did}",
                        "content": f'# {did}\n<p><span data-type="text">Ring $R$ with $1 \\neq 0$&#10;</span></p>',
                    }
                },
            },
        )

    notes_web.set_test_transports(notes=httpx.MockTransport(notes_handler))
    try:
        async with Client(notes_web.mcp) as client:
            # Validation errors
            r_empty = _parse_payload(await client.call_tool("notes_batch_read", {"share": "s1", "doc_ids": []}))
            assert r_empty["isError"] is True
            r_too_many = _parse_payload(
                await client.call_tool(
                    "notes_batch_read",
                    {"share": "s1", "doc_ids": [f"d{i}" for i in range(20)]},
                )
            )
            assert r_too_many["isError"] is True

            # Content mode: deduplicates IDs, preserves order, cleans SiYuan HTML, isolates partial errors
            r_content = _parse_payload(
                await client.call_tool(
                    "notes_batch_read",
                    {
                        "share": "course-rings",
                        "doc_ids": ["d1", "d_missing", "d2", "d1"],
                        "mode": "content",
                        "max_chars_per_doc": 4000,
                    },
                )
            )
            assert "isError" not in r_content
            assert r_content["mode"] == "content"
            assert r_content["requested_count"] == 3
            assert r_content["deduped_doc_ids"] == 1
            assert r_content["succeeded_count"] == 2
            assert r_content["failed_count"] == 1
            assert [d["doc_id"] for d in r_content["documents"]] == ["d1", "d_missing", "d2"]
            assert "<span" not in r_content["documents"][0]["content"]
            assert "&#10;" not in r_content["documents"][0]["content"]
            assert r"$1 \neq 0$" in r_content["documents"][0]["content"]
            assert r_content["documents"][1]["isError"] is True

            # Outline mode: fetches outlines in parallel
            r_outline = _parse_payload(
                await client.call_tool(
                    "notes_batch_read",
                    {"share": "course-rings", "doc_ids": ["d1", "d2"], "mode": "outline"},
                )
            )
            assert r_outline["mode"] == "outline"
            assert r_outline["succeeded_count"] == 2
            assert r_outline["documents"][0]["headings"][0]["text"] == "Heading d1"
            assert r_outline["documents"][1]["headings"][0]["text"] == "Heading d2"

            # Total failure sets top-level isError=True
            r_all_fail = _parse_payload(
                await client.call_tool(
                    "notes_batch_read",
                    {"share": "course-rings", "doc_ids": ["d_missing"]},
                )
            )
            assert r_all_fail["isError"] is True
            assert r_all_fail["failed_count"] == 1

            # Total char budget clamps per-doc max_chars when requesting many large docs
            r_clamped = _parse_payload(
                await client.call_tool(
                    "notes_batch_read",
                    {
                        "share": "course-rings",
                        "doc_ids": [f"d{i}" for i in range(10)],
                        "max_chars_per_doc": 20000,
                    },
                )
            )
            assert r_clamped["succeeded_count"] == 10
            assert r_clamped["effective_max_chars_per_doc"] == 6000
    finally:
        notes_web.set_test_transports()
