from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.server.transforms.search.base import serialize_tools_for_output_markdown
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from common.firecrawl_pool import (
    _firecrawl_burst_gap_seconds as _firecrawl_burst_gap_seconds,
)
from common.firecrawl_pool import (
    _firecrawl_exhausted_cooldown,
    _firecrawl_include_remaining_credits,
    _firecrawl_low_credit_threshold,
    _firecrawl_ratelimit_cooldown,
    _FirecrawlBurstLedger,
    _FirecrawlKeyPool,
    _mask_api_key,
    _parse_retry_after_seconds,
)
from common.guard import record_call_telemetry
from common.keenable import (
    keenable_api_key,
    keenable_base_url,
    keenable_fetch,
    keenable_search,
    keenable_state,
    keenable_timeout_seconds,
)
from common.mcp_runtime import (
    LoopClientPool,
    create_mcp_http_app,
    get_git_short_sha,
    is_truthy_query_param,
)
from common.utils import (
    AnnotatedBM25SearchTransform,
    detect_low_quality_scrape,
    extract_markdown_outline,
    format_http_error,
    normalize_cache_url,
    truncate_text,
    validate_http_url,
)
from common.web_router import (
    DEFAULT_FIRECRAWL_EXCLUDE_TAGS,
    DEFAULT_FIRECRAWL_UNSUPPORTED_DOMAINS,
    inspect_keenable_search_results,
    is_firecrawl_unsupported_error,
    normalize_domain_key,
    probe_remote_pdf,
    rewrite_alternate_scrape_url,
    url_looks_like_pdf,
    url_may_be_dynamic_pdf,
)

load_dotenv()


def _notes_mcp_name() -> str:
    return os.getenv("NOTES_MCP_NAME", "Notes & Web Scraper").strip() or "Notes & Web Scraper"


def _notes_site_domain() -> str:
    return os.getenv("NOTES_SITE_DOMAIN", "notes.example.com").strip() or "notes.example.com"


def _blog_site_domain() -> str:
    return os.getenv("BLOG_SITE_DOMAIN", "blog.example.com").strip() or "blog.example.com"


def _build_server_instructions() -> str:
    notes_domain = _notes_site_domain()
    blog_domain = _blog_site_domain()
    return f"""
Personal SiYuan Notes ({notes_domain}) & multi-backend Web/PDF Reader (Keenable + Firecrawl v2):
1. Notes ({notes_domain} / 我的笔记、思源笔记、课程笔记): Use for "check my notes", "my notes", "course notes", or {notes_domain} URLs (distinct from Google Keep/Drive). Pinned: `notes_list_shares`, `notes_get_share_tree`, `notes_search_notes`, `notes_read_document`, `notes_batch_read` (batch Markdown + LaTeX or H1-H6 outlines).
2. Web & PDF ({blog_domain} & any external URL / 抓取网页、远程PDF):
   - `web_scrape`: Deep-reads official visa/policy pages, graduate admissions, university course pages, remote/dynamic PDFs (`pdf_mode`), and Reddit threads/comments (Keenable); silently upgrades truncated/JS/SPA pages to Firecrawl, caches ~30m for 0-credit `offset`/`find_keyword`, and returns `discovered_pdf_links`.
   - `web_batch_scrape`: Smart-routed parallel batch scrape with `unreadable_urls`/`truncated_urls` coverage reporting (confirm before `confirm_large=True`).
   - `web_map`: Discovers nested official subpages and PDFs from an entry URL via Firecrawl `/map`.

Hidden tools (ENGLISH keywords in `search_tools`, then `call_tool`):
- Notes: `notes_get_document_outline`.
- Web: `web_search` (fallback search with auto Firecrawl `tbs` routing), `web_check_credit_usage`.
""".strip()


PINNED_TOOLS = [
    "notes_list_shares",
    "notes_get_share_tree",
    "notes_search_notes",
    "notes_read_document",
    "notes_batch_read",
    "web_scrape",
    "web_batch_scrape",
    "web_map",
]

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

mcp = FastMCP(
    name=_notes_mcp_name(),
    instructions=_build_server_instructions(),
    transforms=[
        AnnotatedBM25SearchTransform(
            max_results=6,
            always_visible=PINNED_TOOLS,
            search_tool_name="search_tools",
            call_tool_name="call_tool",
            search_result_serializer=serialize_tools_for_output_markdown,
        )
    ],
)

_loop_clients = LoopClientPool()
_test_transports: dict[str, httpx.AsyncBaseTransport | None] = {
    "notes": None,
    "firecrawl": None,
    "keenable": None,
    "probe": None,
}
_web_cache: OrderedDict[tuple[str, str, str], tuple[float, dict[str, Any]]] = OrderedDict()
_SERVER_START_MONO = time.monotonic()
_cache_stats: dict[str, int] = {"hits": 0, "misses": 0, "estimated_credits_saved": 0}
_routing_stats: dict[str, int] = {
    "keenable_search_hits": 0,
    "keenable_fetch_hits": 0,
    "firecrawl_escalations": 0,
    "pdf_firecrawl_calls": 0,
}
_in_flight_requests: dict[tuple[str, str, str], asyncio.Task[tuple[dict[str, Any], int | None]]] = {}
_fc_quota_cache: tuple[float, dict[str, Any]] | None = None
_FIRECRAWL_UNSUPPORTED_TTL_SECONDS = 3600.0
_FIRECRAWL_UNSUPPORTED_MAX_ENTRIES = 512
_BATCH_TOTAL_BUDGET_SECONDS = 48.0
_SCRAPE_SINGLE_BUDGET_SECONDS = 48.0
_firecrawl_unsupported_domains_cache: OrderedDict[str, tuple[float, str]] = OrderedDict()


_get_git_short_sha = get_git_short_sha


def _firecrawl_allow_private_urls() -> bool:
    return os.getenv("FIRECRAWL_ALLOW_PRIVATE_URLS", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _firecrawl_unsupported_domains_env() -> tuple[str, ...]:
    raw = os.getenv("FIRECRAWL_UNSUPPORTED_DOMAINS", "")
    if not raw.strip():
        return ()
    domains: list[str] = []
    for token in re.split(r"[\s,;]+", raw):
        cleaned = token.strip().lstrip(".").lower()
        if cleaned and cleaned not in domains:
            domains.append(cleaned)
    return tuple(domains)


def _check_firecrawl_unsupported(url: str, now: float | None = None) -> str:
    domain = normalize_domain_key(url)
    if not domain:
        return ""
    for built_in in DEFAULT_FIRECRAWL_UNSUPPORTED_DOMAINS:
        if domain == built_in or domain.endswith(f".{built_in}"):
            return f"Domain '{domain}' is built-in Firecrawl-unsupported (stays on Keenable)."
    for configured in _firecrawl_unsupported_domains_env():
        if domain == configured or domain.endswith(f".{configured}"):
            return f"Domain '{domain}' is listed in FIRECRAWL_UNSUPPORTED_DOMAINS."
    cached = _firecrawl_unsupported_domains_cache.get(domain)
    if cached is None:
        return ""
    expires_at, reason = cached
    ts = time.monotonic() if now is None else now
    if ts >= expires_at:
        _firecrawl_unsupported_domains_cache.pop(domain, None)
        return ""
    return reason


def _remember_firecrawl_unsupported(url: str, reason: str, now: float | None = None) -> None:
    domain = normalize_domain_key(url)
    if not domain:
        return
    ts = time.monotonic() if now is None else now
    _firecrawl_unsupported_domains_cache[domain] = (
        ts + _FIRECRAWL_UNSUPPORTED_TTL_SECONDS,
        reason.strip()[:220] or f"Firecrawl does not support domain '{domain}'.",
    )
    _firecrawl_unsupported_domains_cache.move_to_end(domain)
    while len(_firecrawl_unsupported_domains_cache) > _FIRECRAWL_UNSUPPORTED_MAX_ENTRIES:
        _firecrawl_unsupported_domains_cache.popitem(last=False)


def _clean_tag_list(tags: list[str] | None) -> list[str]:
    if not tags:
        return []
    cleaned: list[str] = []
    for item in tags:
        if isinstance(item, str):
            val = item.strip()
            if val and val not in cleaned:
                cleaned.append(val)
    return cleaned


_firecrawl_pool = _FirecrawlKeyPool()


_firecrawl_burst_ledger = _FirecrawlBurstLedger()


def clear_web_cache() -> None:
    """Clear the in-memory web markdown cache, cache counters, and routing counters."""
    _web_cache.clear()
    _cache_stats["hits"] = 0
    _cache_stats["misses"] = 0
    _cache_stats["estimated_credits_saved"] = 0
    for k in _routing_stats:
        _routing_stats[k] = 0
    for fut in list(_in_flight_requests.values()):
        if not fut.done():
            fut.cancel()
    _in_flight_requests.clear()
    _firecrawl_unsupported_domains_cache.clear()


def reset_firecrawl_key_pool() -> None:
    """Reset in-memory Firecrawl key pool state, cooldowns, job affinity, Keenable state, and burst ledger."""
    global _fc_quota_cache
    _fc_quota_cache = None
    _firecrawl_pool.reset()
    _firecrawl_burst_ledger.reset()
    keenable_state.reset()
    _firecrawl_unsupported_domains_cache.clear()


def set_test_transports(
    *,
    notes: httpx.AsyncBaseTransport | None = None,
    firecrawl: httpx.AsyncBaseTransport | None = None,
    keenable: httpx.AsyncBaseTransport | None = None,
    probe: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Test hook to inject mock transports without opening real sockets."""
    _test_transports["notes"] = notes
    _test_transports["firecrawl"] = firecrawl
    _test_transports["keenable"] = keenable
    _test_transports["probe"] = probe
    _loop_clients.clear()
    clear_web_cache()
    reset_firecrawl_key_pool()


def _is_test_transport_mode() -> bool:
    return any(t is not None for t in _test_transports.values()) or ("PYTEST_CURRENT_TEST" in os.environ)


def _can_use_keenable(kind: Literal["search", "fetch"] | None = None) -> bool:
    if _is_test_transport_mode() and _test_transports["keenable"] is None:
        return False
    return keenable_state.is_available(kind)


def _keenable_skip_reason(kind: Literal["search", "fetch"]) -> str:
    if _is_test_transport_mode() and _test_transports["keenable"] is None:
        return ""
    return keenable_state.skip_reason(kind)


def _can_use_probe() -> bool:
    return not (_is_test_transport_mode() and _test_transports["probe"] is None)


def _default_note_chars() -> int:
    return int(os.getenv("DEFAULT_NOTE_CHARS", "16000"))


def _default_web_chars() -> int:
    return int(os.getenv("DEFAULT_WEB_CHARS", "16000"))


def _max_single_read_chars() -> int:
    return max(2000, int(os.getenv("MAX_SINGLE_READ_CHARS", "32000")))


def _web_cache_ttl() -> int:
    return max(60, int(os.getenv("WEB_CACHE_TTL_SECONDS", "1800")))


def _web_search_cache_ttl() -> int:
    return max(0, int(os.getenv("WEB_SEARCH_CACHE_TTL_SECONDS", "300")))


def _web_cache_max_entries() -> int:
    return max(4, int(os.getenv("WEB_CACHE_MAX_ENTRIES", "32")))


def _batch_soft_max_urls() -> int:
    return max(1, int(os.getenv("BATCH_SOFT_MAX_URLS", "15")))


def _web_cache_key(kind: str, url: str, variant: str) -> tuple[str, str, str]:
    normalized = normalize_cache_url(url) if kind in {"scrape", "pdf", "map"} else url
    return (kind, normalized, variant)


def _get_cached_web_with_age(kind: str, url: str, variant: str) -> tuple[dict[str, Any] | None, int | None]:
    ttl = _web_search_cache_ttl() if kind == "search" else _web_cache_ttl()
    if ttl <= 0:
        return None, None
    key = _web_cache_key(kind, url, variant)
    entry = _web_cache.get(key)
    if entry is None:
        return None, None
    cached_at, payload = entry
    age = time.monotonic() - cached_at
    if age > ttl:
        _web_cache.pop(key, None)
        return None, None
    _web_cache.move_to_end(key)
    return payload, max(0, int(age))


def _get_cached_web(kind: str, url: str, variant: str) -> dict[str, Any] | None:
    payload, _ = _get_cached_web_with_age(kind, url, variant)
    return payload


def _record_cache_hit(kind: str) -> None:
    _cache_stats["hits"] += 1
    _cache_stats["estimated_credits_saved"] += 2 if kind == "search" else 1


def _record_cache_miss() -> None:
    _cache_stats["misses"] += 1


async def _fc_single_flight(
    flight_key: tuple[str, str, str],
    coro_factory: Callable[[], Awaitable[tuple[dict[str, Any], int | None]]],
) -> tuple[dict[str, Any], int | None, bool]:
    existing = _in_flight_requests.get(flight_key)
    if existing is not None:
        res, slot_idx = await asyncio.shield(existing)
        return res, slot_idx, True

    async def _run() -> tuple[dict[str, Any], int | None]:
        return await coro_factory()

    task: asyncio.Task[tuple[dict[str, Any], int | None]] = asyncio.create_task(_run())
    _in_flight_requests[flight_key] = task

    def _cleanup(done_task: asyncio.Task[tuple[dict[str, Any], int | None]]) -> None:
        if _in_flight_requests.get(flight_key) is done_task:
            _in_flight_requests.pop(flight_key, None)
        if not done_task.cancelled():
            done_task.exception()

    task.add_done_callback(_cleanup)
    res, slot_idx = await asyncio.shield(task)
    return res, slot_idx, False


def _set_cached_payload(kind: str, url: str, variant: str, payload: dict[str, Any]) -> None:
    key = _web_cache_key(kind, url, variant)
    _web_cache[key] = (time.monotonic(), payload)
    _web_cache.move_to_end(key)
    max_entries = _web_cache_max_entries()
    while len(_web_cache) > max_entries:
        _web_cache.popitem(last=False)


_ESSENTIAL_METADATA_KEYS = (
    "title",
    "description",
    "sourceURL",
    "url",
    "language",
    "statusCode",
    "publishedTime",
    "modifiedTime",
    "author",
    "siteName",
    "numPages",
    "pageCount",
    "pdfPages",
    "pages",
)


def _slim_metadata(metadata: Any) -> dict[str, Any]:
    """Keep only high-signal metadata fields and drop bulky SEO/OpenGraph/favicon clutter."""
    if not isinstance(metadata, dict):
        return {}
    slim: dict[str, Any] = {}
    for key in _ESSENTIAL_METADATA_KEYS:
        val = metadata.get(key)
        if val is None or val == "":
            continue
        if key == "description" and isinstance(val, str):
            val = truncate_text(val.strip(), max_chars=400)
        slim[key] = val
    return slim


def _set_cached_web(
    kind: str,
    url: str,
    variant: str,
    markdown: str,
    metadata: dict[str, Any],
    *,
    provider: str = "",
    content_type: str = "",
    keenable_truncated_warning: bool = False,
) -> None:
    entry: dict[str, Any] = {"markdown": markdown, "metadata": _slim_metadata(metadata)}
    if provider:
        entry["provider"] = provider
    if content_type:
        entry["content_type"] = content_type
    if keenable_truncated_warning:
        entry["keenable_truncated_warning"] = True
    _set_cached_payload(kind, url, variant, entry)


def _clamp_single_read_chars(requested: int | None, default_chars: int | None = None) -> int:
    ceiling = _max_single_read_chars()
    base = default_chars if default_chars is not None else _default_web_chars()
    val = requested if (requested is not None and requested > 0) else base
    return max(1000, min(val, ceiling))


def _slice_cached_markdown(
    full_md: str,
    *,
    offset: int = 0,
    max_chars: int | None = None,
    find_keyword: str = "",
    occurrence: int = 1,
) -> dict[str, Any]:
    total = len(full_md)
    window = _clamp_single_read_chars(max_chars)
    start = max(0, min(offset, total))
    keyword = find_keyword.strip()
    keyword_info: dict[str, Any] | None = None

    if keyword:
        lower_md = full_md.lower()
        lower_kw = keyword.lower()
        all_offsets: list[int] = []
        pos = 0
        kw_len = len(lower_kw)
        while True:
            found = lower_md.find(lower_kw, pos)
            if found == -1:
                break
            all_offsets.append(found)
            pos = found + kw_len

        eligible_offsets = [idx for idx in all_offsets if idx >= start]
        total_eligible = len(eligible_offsets)
        max_offsets = 50
        max_previews = 15

        def _build_preview(match_pos: int) -> str:
            p_start = max(0, match_pos - 40)
            p_end = min(total, match_pos + kw_len + 40)
            snippet = " ".join(full_md[p_start:p_end].split())
            prefix = "..." if p_start > 0 else ""
            suffix = "..." if p_end < total else ""
            return f"{match_pos}: {prefix}{snippet}{suffix}"

        if total_eligible == 0:
            earlier_count = len(all_offsets)
            if earlier_count > 0:
                note = (
                    f"Keyword '{keyword}' not found at or after offset {start} "
                    f"({earlier_count} match(es) exist earlier in document; retry with offset=0)."
                )
            else:
                note = f"Keyword '{keyword}' not found in document."
            keyword_info = {
                "keyword": keyword,
                "matched": False,
                "match_offset": None,
                "matched_occurrence": 0,
                "total_matches": 0,
                "match_offsets": [],
                "match_previews": [],
                "matches_truncated": False,
                "note": note,
            }
            if earlier_count > 0:
                keyword_info["total_matches_in_document"] = earlier_count
            return {
                "total_chars": total,
                "offset": start,
                "returned_chars": 0,
                "next_offset": None,
                "truncated": False,
                "hint": f"{note} Full text is cached locally (0 extra Firecrawl credits to retry).",
                "markdown": "",
                "keyword_search": keyword_info,
            }

        eff_occurrence = min(max(1, occurrence), total_eligible)
        match_idx = eligible_offsets[eff_occurrence - 1]
        start = max(0, match_idx - 300)
        keyword_info = {
            "keyword": keyword,
            "matched": True,
            "match_offset": match_idx,
            "matched_occurrence": eff_occurrence,
            "total_matches": total_eligible,
            "match_offsets": eligible_offsets[:max_offsets],
            "match_previews": [_build_preview(i) for i in eligible_offsets[:max_previews]],
            "matches_truncated": total_eligible > max_offsets,
        }
        if occurrence > total_eligible:
            keyword_info["note"] = (
                f"Requested occurrence {occurrence} exceeds {total_eligible} match(es); "
                f"showing occurrence {eff_occurrence} (offset {match_idx})."
            )

    end = min(total, start + window)
    chunk = full_md[start:end]
    next_offset = end if end < total else None
    truncated = next_offset is not None

    hint = ""
    if truncated:
        hint = (
            f"Showing chars {start:,}..{end:,} of {total:,} (capped at <= {_max_single_read_chars():,} per read). "
            f"Full text is cached locally: call again with offset={next_offset} or find_keyword='...' "
            f"to continue reading at 0 extra Firecrawl credits."
        )

    out: dict[str, Any] = {
        "total_chars": total,
        "offset": start,
        "returned_chars": len(chunk),
        "next_offset": next_offset,
        "truncated": truncated,
        "hint": hint,
        "markdown": chunk,
    }
    if keyword_info is not None:
        out["keyword_search"] = keyword_info
    if truncated and offset == 0 and not keyword:
        outline = extract_markdown_outline(full_md, max_headings=30)
        if outline:
            out["outline"] = outline
    return out


def _paginate_page_items(
    items: list[dict[str, Any]],
    *,
    page_offset: int,
    page_limit: int,
    max_chars_per_page: int,
) -> dict[str, Any]:
    total_pages = len(items)
    p_start = max(0, min(page_offset, total_pages))
    p_limit = max(1, min(page_limit, 20))
    p_end = min(total_pages, p_start + p_limit)
    clamped_chars = max(500, min(max_chars_per_page, _max_single_read_chars()))

    paged: list[dict[str, Any]] = []
    for item in items[p_start:p_end]:
        if not isinstance(item, dict):
            continue
        copy = dict(item)
        if isinstance(copy.get("metadata"), dict):
            copy["metadata"] = _slim_metadata(copy["metadata"])
        if isinstance(copy.get("markdown"), str):
            copy["markdown"] = truncate_text(
                copy["markdown"],
                max_chars=clamped_chars,
                hint="Full page cached locally; call web_scrape(url, offset=...) to read the rest at 0 credits.",
            )
        paged.append(copy)

    next_page_offset = p_end if p_end < total_pages else None
    return {
        "total_pages": total_pages,
        "page_offset": p_start,
        "returned_pages": len(paged),
        "next_page_offset": next_page_offset,
        "pages": paged,
    }


def _get_notes_client() -> tuple[httpx.AsyncClient | None, str | None, str]:
    rpc_url = os.getenv("NOTES_RPC_URL", "http://127.0.0.1:8081/mcp").strip()
    token = os.getenv("NOTES_INTERNAL_TOKEN", "").strip()
    if not token:
        return None, "NOTES_INTERNAL_TOKEN is not configured.", rpc_url
    transport = _test_transports["notes"]
    client = _loop_clients.get_or_create(
        "notes",
        f"{rpc_url}|{token}|{id(transport)}",
        lambda: httpx.AsyncClient(
            headers={"X-MCP-Internal-Token": token, "Content-Type": "application/json"},
            timeout=30.0,
            transport=transport,
        ),
    )
    return client, None, rpc_url


def _get_firecrawl_client(key_index: int | None = None) -> tuple[httpx.AsyncClient | None, str | None]:
    slots = _firecrawl_pool.sync()
    if not slots:
        return None, "FIRECRAWL_API_KEY / FIRECRAWL_API_KEYS is not configured."
    idx = _firecrawl_pool.active_index if key_index is None else key_index
    if not (0 <= idx < len(slots)):
        return None, f"Invalid Firecrawl key slot index: {idx}."
    api_key = slots[idx].api_key
    base_url = os.getenv("FIRECRAWL_API_BASE_URL", "https://api.firecrawl.dev/v2").strip().rstrip("/")
    transport = _test_transports["firecrawl"]
    client = _loop_clients.get_or_create(
        f"firecrawl:{idx}",
        f"{base_url}|{api_key}|{id(transport)}",
        lambda: httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=120.0,
            transport=transport,
        ),
    )
    return client, None


def _get_keenable_client() -> httpx.AsyncClient:
    base_url = keenable_base_url()
    timeout = keenable_timeout_seconds()
    transport = _test_transports["keenable"]
    return _loop_clients.get_or_create(
        "keenable",
        f"{base_url}|{timeout}|{id(transport)}",
        lambda: httpx.AsyncClient(base_url=base_url, timeout=timeout, transport=transport),
    )


def _get_probe_client() -> httpx.AsyncClient:
    transport = _test_transports["probe"]
    return _loop_clients.get_or_create(
        "probe",
        f"probe|{id(transport)}",
        lambda: httpx.AsyncClient(
            timeout=8.0,
            headers={"User-Agent": "Personal-MCP-PDF-Probe/1.0"},
            transport=transport,
        ),
    )


async def _call_siyuan_notes(tool_name: str, arguments: dict) -> dict:
    client, err, rpc_url = _get_notes_client()
    if err or client is None:
        return {"isError": True, "error": err or "SiYuan Notes client unavailable."}
    payload = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    try:
        resp = await client.post(rpc_url, json=payload)
        resp.raise_for_status()
        body = resp.json()
    except Exception as exc:
        return {"isError": True, "error": format_http_error("Notes upstream", exc)}

    if "error" in body:
        return {"isError": True, "error": f"Notes RPC error: {body['error']}"}
    result = body.get("result") or {}
    if result.get("isError"):
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        return {"isError": True, "error": "\n".join(texts) or "Unknown notes tool error."}
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    return {"content": result.get("content", [])}


async def _fc_request_with_slot(
    method: str,
    path: str,
    *,
    pinned_key_index: int | None = None,
    allow_affinity_recovery: bool = False,
    **kwargs: Any,
) -> tuple[dict, int | None]:
    slots = _firecrawl_pool.sync()
    if not slots:
        return {"isError": True, "error": "FIRECRAWL_API_KEY / FIRECRAWL_API_KEYS is not configured."}, None

    if pinned_key_index is not None:
        client, err = _get_firecrawl_client(pinned_key_index)
        if err or client is None:
            return {"isError": True, "error": err or "Firecrawl client unavailable."}, None
        try:
            resp = await client.request(method, path, **kwargs)
            resp.raise_for_status()
            return (resp.json() if resp.content else {}), pinned_key_index
        except Exception as exc:
            return {"isError": True, "error": format_http_error("Firecrawl v2", exc)}, None

    if allow_affinity_recovery:
        last_err: str | None = None
        for idx in _firecrawl_pool.all_indices_from_active():
            client, err = _get_firecrawl_client(idx)
            if err or client is None:
                last_err = err or "Firecrawl client unavailable."
                continue
            try:
                resp = await client.request(method, path, **kwargs)
                if resp.status_code in {401, 402, 403, 404, 429}:
                    last_err = format_http_error(
                        "Firecrawl v2", httpx.HTTPStatusError("", request=resp.request, response=resp)
                    )
                    continue
                resp.raise_for_status()
                return (resp.json() if resp.content else {}), idx
            except Exception as exc:
                return {"isError": True, "error": format_http_error("Firecrawl v2", exc)}, None
        return {"isError": True, "error": last_err or "Firecrawl job not found on any configured API key."}, None

    now = time.time()
    candidates = _firecrawl_pool.available_indices(now)
    if not candidates:
        return {"isError": True, "error": _firecrawl_pool.format_unavailable_error(now)}, None

    last_single_error: str | None = None
    for idx in candidates:
        client, err = _get_firecrawl_client(idx)
        if err or client is None:
            last_single_error = err or "Firecrawl client unavailable."
            continue
        try:
            resp = await client.request(method, path, **kwargs)
            code = resp.status_code
            if code in {401, 402, 429}:
                short_detail = resp.text[:160].strip()
                attempt_now = time.time()
                if code == 402:
                    _firecrawl_pool.mark_status(
                        idx,
                        "exhausted",
                        cooldown_sec=_firecrawl_exhausted_cooldown(),
                        error=f"HTTP 402 {short_detail}".strip(),
                        now=attempt_now,
                    )
                elif code == 401:
                    _firecrawl_pool.mark_status(
                        idx,
                        "invalid",
                        cooldown_sec=_firecrawl_exhausted_cooldown(),
                        error=f"HTTP 401 {short_detail}".strip(),
                        now=attempt_now,
                    )
                else:
                    retry_after = _parse_retry_after_seconds(resp, _firecrawl_ratelimit_cooldown())
                    _firecrawl_pool.mark_status(
                        idx,
                        "rate_limited",
                        cooldown_sec=retry_after,
                        error=f"HTTP 429 {short_detail}".strip(),
                        now=attempt_now,
                    )
                last_single_error = format_http_error(
                    "Firecrawl v2",
                    httpx.HTTPStatusError(f"HTTP {code}", request=resp.request, response=resp),
                )
                continue

            resp.raise_for_status()
            _firecrawl_pool.note_success(idx)
            return (resp.json() if resp.content else {}), idx
        except Exception as exc:
            return {"isError": True, "error": format_http_error("Firecrawl v2", exc)}, None

    if len(slots) == 1 and last_single_error:
        return {"isError": True, "error": last_single_error}, None
    return {"isError": True, "error": _firecrawl_pool.format_unavailable_error()}, None


def _normalize_credit_number(val: Any) -> int | float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if val < 0:
        return None
    if isinstance(val, float) and val.is_integer():
        return int(val)
    return val


def _extract_fc_credits(resp_body: dict[str, Any] | None) -> int | float | None:
    """Extract native Firecrawl credit usage from top-level, data, or data.metadata."""
    if not isinstance(resp_body, dict):
        return None
    raw_data = resp_body.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    raw_meta = data.get("metadata")
    metadata: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    for container in (resp_body, data, metadata):
        for key in ("creditsUsed", "creditsBilled", "credits_used", "credits_billed"):
            normalized = _normalize_credit_number(container.get(key))
            if normalized is not None:
                return normalized
    return None


def _extract_pdf_page_count(metadata: dict[str, Any] | None) -> int | None:
    if not isinstance(metadata, dict):
        return None
    for key in ("numPages", "pageCount", "pdfPages", "pages"):
        val = metadata.get(key)
        if not isinstance(val, bool) and isinstance(val, int) and val > 0:
            return val
    return None


async def _fetch_slot_remaining_credits(slot_idx: int | None) -> int | float | None:
    """Best-effort lookup of remaining credits for a single Firecrawl slot; fails silently."""
    if slot_idx is None:
        return None
    client, err = _get_firecrawl_client(slot_idx)
    if err or client is None:
        return None
    try:
        resp = await client.request("GET", "/team/credit-usage", timeout=3.0)
        resp.raise_for_status()
        raw = resp.json() if resp.content else {}
    except Exception:
        return None
    raw_data = raw.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    rem = data.get("remainingCredits")
    if rem is None:
        rem = data.get("remaining_credits")
    return _normalize_credit_number(rem)


def _build_credit_usage(
    *,
    tool: str,
    credits_used: int | float | None,
    scope: Literal["this_call", "job_total", "pending_finalization", "none"],
    precision: Literal["exact", "estimated", "cached_zero", "routed_zero", "pending", "unknown"],
    cached: bool = False,
    slot_idx: int | None = None,
    job_id: str = "",
    detail: str = "",
    slot_remaining_credits: int | float | None = None,
    provider: str = "",
    routing_credits_saved: int | float = 0,
) -> dict[str, Any]:
    usage: dict[str, Any] = {
        "tool": tool,
        "credits_used": credits_used,
        "scope": scope,
        "precision": precision,
        "cached": cached,
    }
    if provider:
        usage["provider"] = provider
    if routing_credits_saved > 0 and not cached:
        usage["routing_credits_saved"] = routing_credits_saved
    if slot_idx is not None:
        usage["account_slot"] = slot_idx + 1
    if job_id:
        usage["job_id"] = job_id
    if detail:
        usage["detail"] = detail
    if slot_remaining_credits is not None:
        usage["slot_remaining_credits"] = slot_remaining_credits
    return usage


async def _attach_credit_usage(
    payload: dict[str, Any],
    *,
    tool: str,
    credits_used: int | float | None,
    scope: Literal["this_call", "job_total", "pending_finalization", "none"],
    precision: Literal["exact", "estimated", "cached_zero", "routed_zero", "pending", "unknown"],
    cached: bool = False,
    slot_idx: int | None = None,
    job_id: str = "",
    detail: str = "",
    fetch_remaining: bool = False,
    started_at: float | None = None,
    provider: str = "",
    routing_credits_saved: int | float = 0,
) -> dict[str, Any]:
    remaining: int | float | None = None
    low_thresh = _firecrawl_low_credit_threshold()
    if (
        fetch_remaining
        and not cached
        and slot_idx is not None
        and low_thresh > 0
        and _firecrawl_include_remaining_credits()
    ):
        remaining = await _fetch_slot_remaining_credits(slot_idx)
        if remaining is not None:
            _firecrawl_pool.set_remaining_quota(slot_idx, remaining)
            if remaining <= low_thresh:
                _firecrawl_pool.add_notice(
                    f"Low Firecrawl balance on slot {slot_idx + 1}: {remaining} credits remaining."
                )

    is_err = bool(payload.get("isError"))
    if (
        remaining is None
        and not cached
        and not is_err
        and slot_idx is not None
        and scope == "this_call"
        and isinstance(credits_used, (int, float))
        and not isinstance(credits_used, bool)
        and credits_used > 0
    ):
        _firecrawl_pool.consume_quota(slot_idx, credits_used)
    telemetry_credits = (
        float(credits_used)
        if (
            not cached
            and not is_err
            and scope in {"this_call", "job_total"}
            and isinstance(credits_used, (int, float))
            and not isinstance(credits_used, bool)
            and credits_used > 0
        )
        else 0.0
    )
    telemetry_saved = (
        float(routing_credits_saved)
        if (
            not cached
            and not is_err
            and isinstance(routing_credits_saved, (int, float))
            and not isinstance(routing_credits_saved, bool)
            and routing_credits_saved > 0
        )
        else 0.0
    )
    telemetry_provider = provider or ("cache" if cached else "")
    record_call_telemetry(
        firecrawl_credits=telemetry_credits,
        routing_credits_saved=telemetry_saved,
        provider=telemetry_provider,
        cache_hit=cached,
        job_id=job_id,
        scope=scope,
    )

    out = dict(payload)
    if tool == "web_check_credit_usage":
        out["credit_usage"] = _build_credit_usage(
            tool=tool,
            credits_used=credits_used,
            scope=scope,
            precision=precision,
            cached=cached,
            slot_idx=slot_idx,
            job_id=job_id,
            detail=detail,
            slot_remaining_credits=remaining,
            provider=provider,
            routing_credits_saved=routing_credits_saved,
        )
        return out

    fc_notices = _firecrawl_pool.drain_notices() if (provider == "firecrawl" or slot_idx is not None) else []
    _firecrawl_burst_ledger.record(
        tool=tool,
        credits_used=credits_used,
        scope=scope,
        precision=precision,
        cached=cached,
        job_id=job_id,
        is_error=is_err,
        started_at=started_at,
        notices=fc_notices,
        provider=provider,
        routing_credits_saved=routing_credits_saved,
    )
    out.pop("credit_usage", None)
    out.pop("credits_note", None)
    if cached:
        out["provider"] = "cache"
        if provider and provider != "cache":
            out["upstream_provider"] = provider
    elif provider:
        out["provider"] = provider
    if fc_notices:
        out["provider_notice"] = "; ".join(fc_notices)
    return out


# ==================== 1. SiYuan Notes Tools (6 total: 5 pinned + 1 hidden) ====================

_ASCII_WORD_QUERY_RE = re.compile(r"[A-Za-z]+(?:[-'][A-Za-z]+)*(?:\s+[A-Za-z]+(?:[-'][A-Za-z]+)*)*")
_SIYUAN_FORMULA_PLACEHOLDER_RE = re.compile(r"\bFormula\b")
_SIYUAN_TEXT_SPAN_RE = re.compile(r"""<span\b[^>]*\bdata-type=(["'])text\1[^>]*>(.*?)</span>""", re.IGNORECASE)
_SIYUAN_P_BOUNDARY_RE = re.compile(r"</p>\s*<p\b[^>]*>", re.IGNORECASE)
_SIYUAN_P_WRAP_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.IGNORECASE)
_SIYUAN_HTML_NEWLINE_RE = re.compile(r"&#(?:10|x0?[aA]);")
_SIYUAN_SEARCH_LIST_KEYS = ("results", "matches", "items")
_SIYUAN_SEARCH_TEXT_FIELDS = (
    "title",
    "doc_title",
    "name",
    "hpath",
    "path",
    "snippet",
    "excerpt",
    "content",
    "matched_text",
    "summary",
)
_SIYUAN_SNIPPET_FIELDS = ("snippet", "excerpt", "matched_text", "preview")


def _clean_siyuan_snippet_formula(text: str) -> str:
    """Replace standalone capitalized SiYuan 'Formula' placeholders with '[Math]' without altering lowercase prose."""
    if not text or "Formula" not in text:
        return text
    return _SIYUAN_FORMULA_PLACEHOLDER_RE.sub("[Math]", text)


def _postprocess_notes_search_result(result: dict[str, Any], query: str, limit: int) -> dict[str, Any]:
    """Prioritize whole-word matches for pure ASCII word queries and clean SiYuan Formula placeholders in snippets."""
    if result.get("isError"):
        return result

    list_key = next((k for k in _SIYUAN_SEARCH_LIST_KEYS if isinstance(result.get(k), list)), None)
    if list_key is None:
        return result

    raw_items = result[list_key]
    cleaned_items: list[Any] = []
    for item in raw_items:
        if isinstance(item, dict):
            item_copy = dict(item)
            for field in _SIYUAN_SNIPPET_FIELDS:
                val = item_copy.get(field)
                if isinstance(val, str):
                    item_copy[field] = _clean_siyuan_snippet_formula(val)
            cleaned_items.append(item_copy)
        else:
            cleaned_items.append(item)

    clean_q = query.strip()
    final_items = cleaned_items
    if clean_q and _ASCII_WORD_QUERY_RE.fullmatch(clean_q):
        word_re = re.compile(rf"\b{re.escape(clean_q)}\b", re.IGNORECASE)
        whole_word_matches: list[Any] = []
        for item in cleaned_items:
            if not isinstance(item, dict):
                continue
            combined = " ".join(
                str(item[field]) for field in _SIYUAN_SEARCH_TEXT_FIELDS if isinstance(item.get(field), str)
            )
            if word_re.search(combined):
                whole_word_matches.append(item)
        if whole_word_matches:
            final_items = whole_word_matches

    final_items = final_items[:limit]
    out = dict(result)
    out[list_key] = final_items
    if isinstance(out.get("total_returned"), int):
        out["total_returned"] = len(final_items)
    if isinstance(out.get("count"), int):
        out["count"] = len(final_items)
    return out


def _clean_siyuan_markdown(text: str) -> str:
    """Strip residual SiYuan rich-text table HTML wrappers, &#10;, and ZWJ without harming LaTeX or Markdown tables."""
    if not text:
        return text
    cleaned_lines: list[str] = []
    in_fence_char = ""
    in_fence_len = 0
    for line in text.replace("\u200d", "").splitlines():
        stripped = line.lstrip()
        if not in_fence_char:
            fence_match = re.match(r"^([`~]{3,})", stripped)
            if fence_match:
                marker = fence_match.group(1)
                rest = stripped[len(marker) :]
                if marker not in rest:
                    in_fence_char = marker[0]
                    in_fence_len = len(marker)
                cleaned_lines.append(line)
                continue
        else:
            close_s = line.strip()
            if len(close_s) >= in_fence_len and set(close_s) == {in_fence_char}:
                in_fence_char = ""
                in_fence_len = 0
            cleaned_lines.append(line)
            continue

        cur = line
        while True:
            updated = _SIYUAN_TEXT_SPAN_RE.sub(r"\2", cur)
            if updated == cur:
                break
            cur = updated

        is_table_row = stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2
        if is_table_row:
            cur = _SIYUAN_P_BOUNDARY_RE.sub(" ", cur)
            cur = _SIYUAN_P_WRAP_RE.sub(r"\1", cur)
            cur = _SIYUAN_HTML_NEWLINE_RE.sub(" ", cur)
        else:
            cur = _SIYUAN_P_BOUNDARY_RE.sub("\n\n", cur)
            cur = _SIYUAN_P_WRAP_RE.sub(r"\1", cur)
            cur = _SIYUAN_HTML_NEWLINE_RE.sub("\n", cur)
        cleaned_lines.append(cur)

    result = "\n".join(cleaned_lines)
    if text.endswith("\n") and not result.endswith("\n"):
        result += "\n"
    return result


@mcp.tool(annotations={"title": "List Personal Note Notebooks", **READ_ONLY_ANNOTATIONS})
async def notes_list_shares(
    cursor: Annotated[
        str, Field(description="Optional pagination cursor from a previous notes_list_shares response.")
    ] = "",
) -> dict:
    """List all of the user's personal SiYuan shared notebooks and top-level course nodes (use when the user asks to check my notes / 列出我的思源笔记库和课程).
    Keywords: siyuan notes list shares notebooks courses catalog index check my notes.
    """
    args = {"cursor": cursor} if cursor else {}
    return await _call_siyuan_notes("list_shares", args)


@mcp.tool(annotations={"title": "Search Personal Notes", **READ_ONLY_ANNOTATIONS})
async def notes_search_notes(
    query: Annotated[str, Field(description="Keywords to search across personal SiYuan notes and course materials.")],
    share: Annotated[
        str, Field(description="Optional notebook share ID or full share URL to restrict the search scope.")
    ] = "",
    parent_doc_id: Annotated[
        str, Field(description="Optional parent document ID to search within a specific course or folder subtree.")
    ] = "",
    limit: Annotated[int, Field(description="Maximum number of matching notes to return (1-50, default 20).")] = 20,
) -> dict:
    """Search the user's personal SiYuan notes by keywords across all notebooks or a course subtree (use for "check my notes", "search my notes", theorems, definitions, lectures / 检索我的笔记和课程讲义).
    Keywords: siyuan notes search find theorem definition lecture query check my notes.
    """
    clamped_limit = max(1, min(limit, 50))
    upstream_limit = min(50, clamped_limit * 2) if _ASCII_WORD_QUERY_RE.fullmatch(query.strip()) else clamped_limit
    args: dict = {"query": query, "limit": upstream_limit}
    if share:
        args["share"] = share
    if parent_doc_id:
        args["parent_doc_id"] = parent_doc_id
    raw_res = await _call_siyuan_notes("search_notes", args)
    return _postprocess_notes_search_result(raw_res, query=query, limit=clamped_limit)


@mcp.tool(annotations={"title": "Read Personal Note Document", **READ_ONLY_ANNOTATIONS})
async def notes_read_document(
    share: Annotated[str, Field(description="Notebook share ID or full share URL of the note to read.")],
    doc_id: Annotated[
        str, Field(description="Document ID to read; leave empty to read the root document of the share.")
    ] = "",
    offset: Annotated[int, Field(description="Character offset (0-based) to start reading from for pagination.")] = 0,
    max_chars: Annotated[
        int | None,
        Field(description="Maximum characters to return per call (1000-50000; defaults to DEFAULT_NOTE_CHARS)."),
    ] = None,
) -> dict:
    """Read clean Markdown of a personal SiYuan note with LaTeX preserved and offset pagination (读取我的思源笔记正文，支持分享链接与分段阅读).
    Keywords: siyuan notes read document content markdown latex offset check my notes.
    """
    effective_max = max_chars if max_chars is not None else _default_note_chars()
    clamped = max(1000, min(effective_max, 50000))
    args: dict = {"share": share, "offset": max(0, offset), "max_chars": clamped}
    if doc_id:
        args["doc_id"] = doc_id
    res = await _call_siyuan_notes("read_document", args)
    if res.get("isError"):
        return res
    cleaned = dict(res)
    for field in ("content", "markdown"):
        if isinstance(cleaned.get(field), str):
            cleaned[field] = _clean_siyuan_markdown(cleaned[field])
    return cleaned


_MAX_BATCH_NOTES = 15
_BATCH_NOTES_CONCURRENCY = 5
_MAX_BATCH_NOTES_TOTAL_CHARS = 60000
_BATCH_NOTES_TIMEOUT_SECONDS = 45.0


@mcp.tool(annotations={"title": "Batch Read Personal Note Documents", **READ_ONLY_ANNOTATIONS})
async def notes_batch_read(
    share: Annotated[str, Field(description="Notebook share ID or full share URL containing the target notes.")],
    doc_ids: Annotated[
        list[str],
        Field(description="List of document IDs to read in parallel (1-15 unique IDs, ordered as requested)."),
    ],
    mode: Annotated[
        Literal["content", "outline"],
        Field(
            description=(
                "Read mode: 'content' returns cleaned Markdown with LaTeX preserved (default); "
                "'outline' returns H1-H6 headings and character offsets per document."
            )
        ),
    ] = "content",
    max_chars_per_doc: Annotated[
        int,
        Field(description="Maximum Markdown characters per document in 'content' mode (1000-20000, default 6000)."),
    ] = 6000,
    offset: Annotated[
        int,
        Field(description="0-based character offset applied per document in 'content' mode (default 0)."),
    ] = 0,
) -> dict:
    """Batch read Markdown content or H1-H6 outlines for multiple SiYuan notes in parallel (批量并发读取多篇思源笔记正文或章节大纲，适合跨讲义复习与作业汇总).
    Keywords: siyuan notes batch read multiple documents outlines headings parallel review lectures.
    """
    clean_share = share.strip()
    if not clean_share:
        return {"isError": True, "error": "share must be a non-empty string."}

    raw_nonempty = [d.strip() for d in (doc_ids or []) if isinstance(d, str) and d.strip()]
    clean_ids: list[str] = []
    seen_ids: set[str] = set()
    for did in raw_nonempty:
        if did not in seen_ids:
            seen_ids.add(did)
            clean_ids.append(did)
    deduped_count = len(raw_nonempty) - len(clean_ids)

    if not clean_ids:
        return {"isError": True, "error": "Provide a non-empty list of doc_ids."}
    if len(clean_ids) > _MAX_BATCH_NOTES:
        return {
            "isError": True,
            "error": (f"Too many doc_ids ({len(clean_ids)}); pass at most {_MAX_BATCH_NOTES} unique doc_ids per call."),
        }

    clamped_chars = max(1000, min(max_chars_per_doc, 20000))
    effective_chars = min(clamped_chars, max(1000, _MAX_BATCH_NOTES_TOTAL_CHARS // len(clean_ids)))
    clamped_offset = max(0, offset)
    sem = asyncio.Semaphore(_BATCH_NOTES_CONCURRENCY)

    async def _fetch_one(did: str) -> dict[str, Any]:
        async with sem:
            if mode == "outline":
                res = await _call_siyuan_notes("get_document_outline", {"share": clean_share, "doc_id": did})
            else:
                res = await _call_siyuan_notes(
                    "read_document",
                    {"share": clean_share, "doc_id": did, "offset": clamped_offset, "max_chars": effective_chars},
                )
        if res.get("isError"):
            return {"doc_id": did, "isError": True, "error": str(res.get("error") or "Failed to read note.")}
        cleaned = dict(res)
        cleaned.setdefault("doc_id", did)
        if mode == "content":
            for field in ("content", "markdown"):
                if isinstance(cleaned.get(field), str):
                    cleaned[field] = _clean_siyuan_markdown(cleaned[field])
        return cleaned

    tasks = {did: asyncio.create_task(_fetch_one(did)) for did in clean_ids}
    done, pending = await asyncio.wait(tasks.values(), timeout=_BATCH_NOTES_TIMEOUT_SECONDS)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    documents: list[dict[str, Any]] = []
    for did in clean_ids:
        task = tasks[did]
        if task in done and not task.cancelled():
            exc = task.exception()
            if exc is not None:
                documents.append({"doc_id": did, "isError": True, "error": f"Unexpected error: {exc}"})
            else:
                documents.append(task.result())
        else:
            documents.append(
                {
                    "doc_id": did,
                    "isError": True,
                    "error": f"Timed out after {_BATCH_NOTES_TIMEOUT_SECONDS:.0f}s batch budget.",
                }
            )

    failed_count = sum(1 for item in documents if item.get("isError"))
    succeeded_count = len(documents) - failed_count

    out: dict[str, Any] = {
        "share": clean_share,
        "mode": mode,
        "requested_count": len(clean_ids),
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
        "documents": documents,
    }
    if mode == "content" and effective_chars < clamped_chars:
        out["effective_max_chars_per_doc"] = effective_chars
    if deduped_count > 0:
        out["deduped_doc_ids"] = deduped_count
    if succeeded_count == 0 and failed_count > 0:
        out["isError"] = True
        out["error"] = f"All {failed_count} note reads failed."
    return out


@mcp.tool(annotations={"title": "Get Share Folder Tree", **READ_ONLY_ANNOTATIONS})
async def notes_get_share_tree(
    share: Annotated[str, Field(description="Notebook share ID or full share URL.")],
    parent_doc_id: Annotated[
        str, Field(description="Optional parent document ID to inspect a subtree instead of the notebook root.")
    ] = "",
    max_depth: Annotated[int, Field(description="Maximum folder tree depth to expand (1-6, default 2).")] = 2,
) -> dict:
    """Browse the hierarchical folder and document tree of a SiYuan shared notebook or drill into a course subtree.
    Keywords: siyuan note folder tree directory hierarchy structure browse course.
    """
    args: dict = {"share": share, "max_depth": max(1, min(max_depth, 6))}
    if parent_doc_id:
        args["parent_doc_id"] = parent_doc_id
    return await _call_siyuan_notes("get_share_tree", args)


@mcp.tool(annotations={"title": "Get Note Document Outline", **READ_ONLY_ANNOTATIONS})
async def notes_get_document_outline(
    share: Annotated[str, Field(description="Notebook share ID or full share URL.")],
    doc_id: Annotated[str, Field(description="Document ID to inspect; leave empty for the root document.")] = "",
) -> dict:
    """Extract H1-H6 headings and exact character offsets of a SiYuan note to jump to sections via notes_read_document(offset=...).
    Keywords: siyuan note document outline headings toc table of contents sections offsets.
    """
    args: dict = {"share": share}
    if doc_id:
        args["doc_id"] = doc_id
    return await _call_siyuan_notes("get_document_outline", args)


# ==================== 2. Multi-Backend Web Router Tools (5 total: 4 pinned + 1 hidden) ====================


def _normalize_search_results(raw_data: Any) -> list[dict[str, str]]:
    """Normalize list- or dict-shaped Firecrawl v2 /search responses into unified snippet items."""
    groups: list[tuple[str, list[Any]]] = []
    if isinstance(raw_data, list):
        groups.append(("firecrawl", raw_data))
    elif isinstance(raw_data, dict):
        for source_key, items in raw_data.items():
            if isinstance(items, list):
                src = "firecrawl" if source_key == "web" else f"firecrawl:{source_key}"
                groups.append((src, items))

    results: list[dict[str, str]] = []
    for source_name, items in groups:
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_meta = item.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            item_url = str(item.get("url") or meta.get("sourceURL") or meta.get("url") or "").strip()
            item_title = str(item.get("title") or meta.get("title") or "").strip()
            if not item_url and not item_title:
                continue

            raw_desc = item.get("description") or item.get("snippet") or ""
            if not raw_desc and isinstance(item.get("highlights"), list):
                raw_desc = " ... ".join(str(h).strip() for h in item["highlights"] if str(h).strip())
            desc = truncate_text(str(raw_desc).strip(), max_chars=800) if str(raw_desc).strip() else ""
            item_date = item.get("date") or item.get("publishedDate") or meta.get("publishedTime") or ""

            entry: dict[str, str] = {
                "title": item_title,
                "url": item_url,
                "snippet": desc,
                "date": str(item_date).strip() if isinstance(item_date, str) else "",
                "source": source_name,
            }
            results.append(entry)
    return results


_VALID_TBS_RE = re.compile(r"^(?:qdr:[hdwmy]|sbd:1|sbd:1,qdr:[hdwmy]|qdr:[hdwmy],sbd:1)$")


def _validate_tbs(raw_tbs: str) -> tuple[str, str]:
    clean = re.sub(r"\s+", "", (raw_tbs or "").strip().lower())
    if not clean:
        return "", ""
    if not _VALID_TBS_RE.match(clean):
        return (
            "",
            f"Invalid tbs value {raw_tbs!r}; expected '', 'qdr:h', 'qdr:d', 'qdr:w', 'qdr:m', 'qdr:y', 'sbd:1', "
            "or a combination such as 'sbd:1,qdr:w'.",
        )
    return clean, ""


def _tbs_bypasses_cache(clean_tbs: str) -> bool:
    if not clean_tbs:
        return False
    tokens = set(clean_tbs.split(","))
    return bool(tokens & {"qdr:h", "qdr:d", "sbd:1"})


async def _run_web_search_backend(
    clean_query: str,
    *,
    clamped_limit: int,
    tbs: str,
    valid_country: str,
    provider: Literal["auto", "keenable", "firecrawl"],
    objective: str = "",
) -> tuple[dict[str, Any], int | None]:
    fallback_from = ""
    fallback_reason = ""
    keenable_skip_reason = ""
    keenable_degraded_results: list[dict[str, Any]] | None = None

    if provider == "keenable" and not _can_use_keenable("search"):
        skip_detail = _keenable_skip_reason("search") or "unavailable"
        err_msg = f"Keenable Search is disabled or in cooldown ({skip_detail})."
        return {"isError": True, "error": err_msg, "provider": "keenable"}, None

    # When provider="auto" and tbs is non-empty, route directly to Firecrawl /search first.
    firecrawl_first = provider == "firecrawl" or (provider == "auto" and bool(tbs))

    if not firecrawl_first and provider in {"auto", "keenable"} and _can_use_keenable("search"):
        k_client = _get_keenable_client()
        k_res = await keenable_search(
            k_client,
            query=clean_query,
            limit=clamped_limit,
            tbs=tbs,
            objective=objective,
            api_key=keenable_api_key(),
        )
        if k_res.get("ok"):
            k_results = k_res.get("results") or []
            false_hit_reason, constraint_warning = inspect_keenable_search_results(clean_query, k_results)
            if provider == "auto" and false_hit_reason:
                keenable_state.note_fallback()
                _routing_stats["firecrawl_escalations"] += 1
                fallback_from = "keenable"
                fallback_reason = false_hit_reason
                keenable_degraded_results = k_results
            else:
                _routing_stats["keenable_search_hits"] += 1
                response_body: dict[str, Any] = {
                    "query": clean_query,
                    "limit": clamped_limit,
                    "provider": "keenable",
                    "count": len(k_results),
                    "results": k_results,
                }
                warning_msg = constraint_warning or false_hit_reason
                if warning_msg:
                    response_body["constraint_warning"] = warning_msg
                return {
                    "response_body": response_body,
                    "provider": "keenable",
                    "credits_used": 0,
                    "precision": "routed_zero",
                    "routing_credits_saved": 0,
                    "detail": "Keenable Search.",
                    "fetch_remaining": False,
                }, None
        else:
            k_err = str(k_res.get("error") or "Keenable search failed.")
            if provider == "keenable":
                return {"isError": True, "error": k_err, "provider": "keenable"}, None
            keenable_state.note_fallback()
            _routing_stats["firecrawl_escalations"] += 1
            fallback_from = "keenable"
            fallback_reason = k_err
    elif not firecrawl_first and provider == "auto":
        skip_reason = _keenable_skip_reason("search")
        if skip_reason and skip_reason != "disabled":
            keenable_state.note_cooldown_skip()
            keenable_skip_reason = skip_reason

    payload: dict[str, Any] = {"query": clean_query, "limit": clamped_limit}
    if tbs:
        payload["tbs"] = tbs
    if valid_country:
        payload["country"] = valid_country

    res, slot_idx = await _fc_request_with_slot("POST", "/search", json=payload)
    if res.get("isError"):
        # If provider="auto" routed tbs directly to Firecrawl and Firecrawl failed, fall back to Keenable.
        if provider == "auto" and firecrawl_first and _can_use_keenable("search"):
            k_client = _get_keenable_client()
            k_res = await keenable_search(
                k_client,
                query=clean_query,
                limit=clamped_limit,
                tbs=tbs,
                objective=objective,
                api_key=keenable_api_key(),
            )
            if k_res.get("ok"):
                k_results = k_res.get("results") or []
                _routing_stats["keenable_search_hits"] += 1
                fc_err_str = str(res.get("error") or "Firecrawl search failed.")
                degraded_tbs_body: dict[str, Any] = {
                    "query": clean_query,
                    "limit": clamped_limit,
                    "provider": "keenable",
                    "count": len(k_results),
                    "fallback_from": "firecrawl",
                    "fallback_reason": fc_err_str,
                    "recency_warning": (
                        f"Firecrawl failed for tbs={tbs!r}; degraded to Keenable Search "
                        "(published_after filtering is less granular and does not support sbd:1 date sorting)."
                    ),
                    "results": k_results,
                }
                return {
                    "response_body": degraded_tbs_body,
                    "provider": "keenable",
                    "credits_used": 0,
                    "precision": "routed_zero",
                    "routing_credits_saved": 0,
                    "detail": "Keenable Search (degraded from Firecrawl tbs failure).",
                    "fetch_remaining": False,
                }, None
        if keenable_degraded_results is not None:
            _routing_stats["keenable_search_hits"] += 1
            degraded_body: dict[str, Any] = {
                "query": clean_query,
                "limit": clamped_limit,
                "provider": "keenable",
                "count": len(keenable_degraded_results),
                "constraint_warning": fallback_reason,
                "fallback_error": str(res.get("error") or "Firecrawl fallback failed."),
                "results": keenable_degraded_results,
            }
            return {
                "response_body": degraded_body,
                "provider": "keenable",
                "credits_used": 0,
                "precision": "routed_zero",
                "routing_credits_saved": 0,
                "detail": "Keenable Search (Firecrawl fallback unavailable).",
                "fetch_remaining": False,
            }, None
        err_out: dict[str, Any] = {**res, "provider": "firecrawl"}
        if fallback_from:
            err_out["fallback_from"] = fallback_from
            err_out["fallback_reason"] = fallback_reason
        if keenable_skip_reason:
            err_out["keenable_skip_reason"] = keenable_skip_reason
        return err_out, slot_idx

    results = _normalize_search_results(res.get("data"))
    fc_body: dict[str, Any] = {
        "query": clean_query,
        "limit": clamped_limit,
        "provider": "firecrawl",
        "count": len(results),
        "results": results,
    }
    if fallback_from:
        fc_body["fallback_from"] = fallback_from
        fc_body["fallback_reason"] = fallback_reason
    if keenable_skip_reason:
        fc_body["keenable_skip_reason"] = keenable_skip_reason

    exact = _extract_fc_credits(res)
    if exact is not None:
        credits_used: int | float = exact
        precision: Literal["exact", "estimated", "cached_zero", "routed_zero", "pending", "unknown"] = "exact"
        detail = f"Firecrawl /search (limit={clamped_limit}, <=10 results = 2 credits)"
    elif len(results) == 0:
        credits_used = 0
        precision = "exact"
        detail = "Firecrawl /search returned 0 results (not billed)."
    else:
        credits_used = ((clamped_limit + 9) // 10) * 2
        precision = "estimated"
        detail = f"Firecrawl /search (limit={clamped_limit}, <=10 results = 2 credits)"

    return {
        "response_body": fc_body,
        "provider": "firecrawl",
        "credits_used": credits_used,
        "precision": precision,
        "routing_credits_saved": 0,
        "detail": detail,
        "fetch_remaining": True,
    }, slot_idx


@mcp.tool(annotations={"title": "Fallback Web Search (Keenable + Firecrawl)", **READ_ONLY_ANNOTATIONS})
async def web_search(
    query: Annotated[str, Field(description="Search query string (supports site: or exact quoted phrases).")],
    limit: Annotated[
        int, Field(description="Maximum results to return (1-10, default 8; Keenable costs 0 Firecrawl credits).")
    ] = 8,
    tbs: Annotated[
        str,
        Field(
            description=(
                "Optional recency/sort filter: 'qdr:h', 'qdr:d', 'qdr:w', 'qdr:m', 'qdr:y', 'sbd:1', "
                "or combinations like 'sbd:1,qdr:w'. Non-empty tbs auto-routes to Firecrawl when provider='auto'."
            )
        ),
    ] = "",
    country: Annotated[
        str, Field(description="Optional 2-letter ISO 3166-1 alpha-2 country code (e.g. 'US', 'CN', 'JP').")
    ] = "",
    provider: Annotated[
        Literal["auto", "keenable", "firecrawl"],
        Field(
            description=(
                "Search backend: 'auto' (Firecrawl directly when tbs is set; otherwise Keenable primary + automatic "
                "Firecrawl fallback on errors, 0 results, or ignored site:/quoted constraints), 'keenable', or 'firecrawl'."
            )
        ),
    ] = "auto",
    objective: Annotated[
        str,
        Field(description="Optional natural-language search objective forwarded to Keenable Search (<= 1000 chars)."),
    ] = "",
    refresh: Annotated[bool, Field(description="Set True to bypass local cache and query live.")] = False,
) -> dict:
    """Secondary fallback search ONLY — always start discovery with built-in web/Google Search first. Call only when built-in search misses primary/Reddit sources, returns conflicting/stale hits, or requires strict Firecrawl tbs recency or site: filtering.
    Keywords: fallback web search keenable firecrawl snippet verify second opinion recent tbs site reddit query.
    """
    started_at = time.monotonic()
    clean_query = query.strip()
    if not clean_query:
        return await _attach_credit_usage(
            {"isError": True, "error": "query must be a non-empty string."},
            tool="web_search",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Validation error (not billed).",
            started_at=started_at,
        )

    clean_tbs, tbs_err = _validate_tbs(tbs)
    if tbs_err:
        return await _attach_credit_usage(
            {"isError": True, "error": tbs_err},
            tool="web_search",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Validation error (not billed).",
            started_at=started_at,
        )

    clamped_limit = max(1, min(limit, 10))
    clean_country = country.strip().upper()
    valid_country = clean_country if len(clean_country) == 2 and clean_country.isalpha() else ""
    country_warning = (
        f"Ignored invalid country code {country.strip()!r}; expected 2-letter ISO code (e.g. 'US', 'CN')."
        if clean_country and not valid_country
        else ""
    )
    clean_objective = objective.strip()[:1000]
    variant = f"limit={clamped_limit}|tbs={clean_tbs}|country={valid_country}|provider={provider}|obj={clean_objective}"
    bypass_cache = refresh or _tbs_bypasses_cache(clean_tbs)

    if not bypass_cache:
        cached_entry, cache_age_sec = _get_cached_web_with_age("search", clean_query.lower(), variant)
        if cached_entry is not None:
            _record_cache_hit("search")
            cached_out = {**cached_entry, "cached": True, "cache_age_sec": cache_age_sec}
            if country_warning:
                cached_out["warning"] = country_warning
            return await _attach_credit_usage(
                cached_out,
                tool="web_search",
                credits_used=0,
                scope="this_call",
                precision="cached_zero",
                cached=True,
                provider=str(cached_entry.get("provider") or ""),
                detail="Served from local cache (0 credits).",
                started_at=started_at,
            )

    if bypass_cache:
        res, slot_idx = await _run_web_search_backend(
            clean_query,
            clamped_limit=clamped_limit,
            tbs=clean_tbs,
            valid_country=valid_country,
            provider=provider,
            objective=clean_objective,
        )
        joined_in_flight = False
    else:
        flight_key = _web_cache_key("search", clean_query.lower(), variant)
        res, slot_idx, joined_in_flight = await _fc_single_flight(
            flight_key,
            lambda: _run_web_search_backend(
                clean_query,
                clamped_limit=clamped_limit,
                tbs=clean_tbs,
                valid_country=valid_country,
                provider=provider,
                objective=clean_objective,
            ),
        )
    if not joined_in_flight:
        _record_cache_miss()

    if res.get("isError"):
        return await _attach_credit_usage(
            res,
            tool="web_search",
            credits_used=0,
            scope="none",
            precision="exact",
            slot_idx=slot_idx,
            provider=str(res.get("provider") or ""),
            detail="Upstream error (not billed).",
            started_at=started_at,
        )

    provider_used = str(res.get("provider") or "firecrawl")
    response_body = {
        **dict(res["response_body"]),
        "cached": joined_in_flight,
    }
    if country_warning:
        response_body["warning"] = country_warning
    if joined_in_flight:
        _record_cache_hit("search")
        response_body["deduped_in_flight"] = True
        return await _attach_credit_usage(
            response_body,
            tool="web_search",
            credits_used=0,
            scope="this_call",
            precision="cached_zero",
            cached=True,
            provider=provider_used,
            detail="Deduplicated concurrent in-flight request (0 credits).",
            started_at=started_at,
        )

    if not bypass_cache:
        _set_cached_payload("search", clean_query.lower(), variant, dict(response_body))
    return await _attach_credit_usage(
        response_body,
        tool="web_search",
        credits_used=res.get("credits_used"),
        scope="this_call",
        precision=res.get("precision", "estimated"),
        slot_idx=slot_idx,
        provider=provider_used,
        routing_credits_saved=int(res.get("routing_credits_saved") or 0),
        detail=str(res.get("detail") or ""),
        fetch_remaining=bool(res.get("fetch_remaining")),
        started_at=started_at,
    )


_FIRECRAWL_PDF_IMAGE_PLACEHOLDER_RE = re.compile(r"(?<!\!)\[Image:\s*Image\d+\](?!\()", re.IGNORECASE)
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _clean_firecrawl_pdf_markdown(markdown: str) -> str:
    """Strip Firecrawl PDF '[Image: ImageN]' placeholder noise while preserving Markdown images and tables."""
    if not markdown or not _FIRECRAWL_PDF_IMAGE_PLACEHOLDER_RE.search(markdown):
        return markdown
    cleaned = _FIRECRAWL_PDF_IMAGE_PLACEHOLDER_RE.sub("", markdown)
    cleaned = re.sub(r"[ \t]+(?=\n|$)", "", cleaned)
    cleaned = _EXCESS_BLANK_LINES_RE.sub("\n\n", cleaned)
    return cleaned.strip()


async def _run_firecrawl_pdf_scrape(
    clean_url: str,
    *,
    pdf_mode: Literal["auto", "fast", "ocr"],
    escalated_from: str = "",
    escalation_reason: str = "",
    pdf_detect_reason: str = "",
) -> tuple[dict[str, Any], int | None]:
    _routing_stats["pdf_firecrawl_calls"] += 1
    payload: dict[str, Any] = {
        "url": clean_url,
        "formats": ["markdown"],
        "parsers": [{"type": "pdf", "mode": pdf_mode}],
    }
    res, slot_idx = await _fc_request_with_slot("POST", "/scrape", json=payload)
    if res.get("isError"):
        err_out: dict[str, Any] = {**res, "provider": "firecrawl", "content_type": "pdf"}
        if escalated_from:
            err_out["escalated_from"] = escalated_from
            err_out["escalation_reason"] = escalation_reason
        return err_out, slot_idx

    data = res.get("data") or {}
    full_md = _clean_firecrawl_pdf_markdown(data.get("markdown") or "")
    metadata = _slim_metadata(data.get("metadata"))
    quality_warning = (
        "Empty PDF content returned; try pdf_mode='ocr' for scanned PDFs." if not full_md.strip() else None
    )
    exact = _extract_fc_credits(res)
    if exact is not None:
        credits_used: int | float | None = exact
        precision: Literal["exact", "estimated", "cached_zero", "routed_zero", "pending", "unknown"] = "exact"
        detail = f"Firecrawl PDF parse (mode={pdf_mode})"
    else:
        pages = _extract_pdf_page_count(metadata)
        if pages is not None:
            credits_used = pages
            precision = "estimated"
            detail = f"Estimated from {pages} PDF pages (1 credit/page)"
        else:
            credits_used = None
            precision = "unknown"
            detail = "PDF page count and native creditsUsed unavailable."

    return {
        "markdown": full_md,
        "metadata": metadata,
        "provider": "firecrawl",
        "content_type": "pdf",
        "pdf_mode": pdf_mode,
        "pdf_detect_reason": pdf_detect_reason,
        "quality_warning": quality_warning,
        "credits_used": credits_used,
        "precision": precision,
        "detail": detail,
        "routing_credits_saved": 0,
        "escalated_from": escalated_from,
        "escalation_reason": escalation_reason,
    }, slot_idx


_OLD_REDDIT_BAR_END_RE = re.compile(
    r"(?:\[(?:more|edit)\s*(?:»|&raquo;|>>)\]\([^)]*\)|(?:more|edit)\s*(?:»|&raquo;|>>))",
    re.IGNORECASE,
)
_GLUED_IMPORT_RE = re.compile(r"\bimport\s+\S[^\n;]*?import\s+")
_GLUED_STMT_RE = re.compile(r"[)\]}'\"](?:def|class|import|from)\s+[A-Za-z_]")
_KEENABLE_CODE_COLLAPSE_HINT = (
    "Detected potentially collapsed newlines in code blocks from Keenable; "
    "retry with force_firecrawl=True if exact code formatting is needed."
)
_KEENABLE_TRUNCATION_THRESHOLD = 49_500
_KEENABLE_TRUNCATED_HINT = (
    "Keenable Fetch returned ~50,000 characters and may have truncated this long page upstream; "
    "retry with force_firecrawl=True if full-document coverage is required."
)
_KEENABLE_NOT_FOUND_MARKERS = (
    "does not exist",
    "404 not found",
    "http 404",
    "status 404",
    "410 gone",
    "http 410",
    "page not found",
)


def _is_terminal_not_found_error(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return any(marker in lower for marker in _KEENABLE_NOT_FOUND_MARKERS)


def _clean_old_reddit_markdown(url: str, markdown: str) -> str:
    """Strip the repetitive old.reddit.com top subreddit navigation bar while staying fallback-safe."""
    if not markdown:
        return markdown
    try:
        hostname = (urlsplit(url.strip()).hostname or "").strip().rstrip(".").lower()
    except ValueError:
        return markdown
    if hostname != "old.reddit.com":
        return markdown

    head_lower = markdown[:1200].lower()
    if "jump to content" not in head_lower and "my subreddits" not in head_lower:
        return markdown

    window = markdown[:8000]
    matches = list(_OLD_REDDIT_BAR_END_RE.finditer(window))
    if not matches:
        return markdown
    cleaned = markdown[matches[-1].end() :].lstrip()
    return cleaned if cleaned else markdown


def _code_line_looks_collapsed(line: str) -> bool:
    if len(line) > 220:
        return True
    if _GLUED_IMPORT_RE.search(line):
        return True
    return bool(_GLUED_STMT_RE.search(line))


def _detect_collapsed_code_block_newlines(markdown: str) -> bool:
    """Return True when a fenced code block in Keenable Markdown shows signs of collapsed newlines."""
    if not markdown or ("```" not in markdown and "~~~" not in markdown):
        return False

    in_fence_char = ""
    in_fence_len = 0
    for line in markdown.splitlines():
        stripped = line.lstrip()
        if not in_fence_char:
            fence_match = re.match(r"^([`~]{3,})", stripped)
            if fence_match:
                marker = fence_match.group(1)
                rest = stripped[len(marker) :]
                close_idx = rest.find(marker)
                if close_idx != -1:
                    inner = rest[:close_idx].strip()
                    if _code_line_looks_collapsed(inner):
                        return True
                else:
                    in_fence_char = marker[0]
                    in_fence_len = len(marker)
            continue

        close_s = line.strip()
        if len(close_s) >= in_fence_len and set(close_s) == {in_fence_char}:
            in_fence_char = ""
            in_fence_len = 0
            continue
        if _code_line_looks_collapsed(line):
            return True
    return False


def _append_hint(existing: str, extra: str) -> str:
    base = existing.strip()
    return f"{base} {extra}" if base else extra


def _extract_keenable_ok_result(
    clean_url: str,
    item: dict[str, Any],
    *,
    rewritten_url: str = "",
    markdown_override: str | None = None,
    count_hit: bool = True,
) -> dict[str, Any]:
    if count_hit:
        _routing_stats["keenable_fetch_hits"] += 1
    raw_meta: dict[str, Any] = {"sourceURL": clean_url}
    if item.get("title"):
        raw_meta["title"] = item["title"]
    if item.get("author") is not None:
        raw_meta["author"] = item["author"]
    md_val = markdown_override if markdown_override is not None else str(item.get("markdown") or "")
    result: dict[str, Any] = {
        "markdown": md_val,
        "metadata": _slim_metadata(raw_meta),
        "provider": "keenable",
        "content_type": "webpage",
        "quality_warning": None,
        "credits_used": 0,
        "precision": "routed_zero",
        "detail": "Keenable Fetch.",
        "routing_credits_saved": 0,
        "escalated_from": "",
        "escalation_reason": "",
    }
    if rewritten_url:
        result["rewritten_url"] = rewritten_url
    return result


_MD_LINK_RE = re.compile(r"""\[[^\]]*\]\(\s*<?(https?://[^)\s>]+)>?(?:\s+["'][^"']*["'])?\s*\)""")


def _is_spa_or_empty_quality_warning(qw: str | None) -> bool:
    if not qw:
        return False
    lower = qw.lower()
    return "empty page content" in lower or "js loading shell" in lower or "js placeholder" in lower


def _extract_discovered_pdf_links(markdown: str, *, page_url: str, max_links: int = 10) -> list[str]:
    """Extract up to max_links unique absolute HTTP/HTTPS PDF or dynamic-PDF links from full Markdown."""
    if not markdown or max_links <= 0:
        return []
    self_norm = normalize_cache_url(page_url)
    seen: set[str] = {self_norm} if self_norm else set()
    found: list[str] = []
    for match in _MD_LINK_RE.finditer(markdown):
        raw_url = match.group(1).strip().rstrip(".,;")
        if not raw_url:
            continue
        if not (url_looks_like_pdf(raw_url) or url_may_be_dynamic_pdf(raw_url)):
            continue
        norm = normalize_cache_url(raw_url)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        found.append(raw_url)
        if len(found) >= max_links:
            break
    return found


async def _fetch_or_scrape_single(
    clean_url: str,
    *,
    only_main_content: bool = True,
    wait_for_ms: int = 0,
    pdf_mode: Literal["auto", "fast", "ocr"] = "auto",
    force_firecrawl: bool = False,
    skip_keenable: bool = False,
    exclude_tags: list[str] | None = None,
    include_tags: list[str] | None = None,
    escalated_from: str = "",
    escalation_reason: str = "",
    keenable_skip_reason: str = "",
) -> tuple[dict[str, Any], int | None]:
    is_pdf = (pdf_mode != "auto") or url_looks_like_pdf(clean_url)
    pdf_detect_reason = "pdf_mode" if pdf_mode != "auto" else ("url_suffix" if is_pdf else "")

    if (
        not is_pdf
        and not force_firecrawl
        and not skip_keenable
        and url_may_be_dynamic_pdf(clean_url)
        and _can_use_probe()
    ):
        probe_res = await probe_remote_pdf(
            clean_url,
            client=_get_probe_client(),
            allow_private=_firecrawl_allow_private_urls(),
        )
        if probe_res.get("ssrf_error"):
            return {"isError": True, "error": str(probe_res["ssrf_error"])}, None
        if probe_res.get("is_pdf"):
            is_pdf = True
            pdf_detect_reason = str(probe_res.get("reason") or "http_probe")

    if is_pdf:
        return await _run_firecrawl_pdf_scrape(
            clean_url,
            pdf_mode=pdf_mode,
            escalated_from=escalated_from,
            escalation_reason=escalation_reason,
            pdf_detect_reason=pdf_detect_reason,
        )

    cleaned_exclude = _clean_tag_list(exclude_tags)
    cleaned_include = _clean_tag_list(include_tags)
    eligible_for_keenable = (
        not force_firecrawl
        and not skip_keenable
        and wait_for_ms <= 0
        and only_main_content
        and not cleaned_exclude
        and not cleaned_include
    )

    keenable_soft_fallback: dict[str, Any] | None = None
    auto_spa_wait = False

    if eligible_for_keenable:
        if _can_use_keenable("fetch"):
            k_client = _get_keenable_client()
            k_res = await keenable_fetch(k_client, urls=[clean_url], api_key=keenable_api_key())
            if k_res.get("ok"):
                items = k_res.get("items") or {}
                item = items.get(clean_url)
                if item is None and len(items) == 1:
                    item = next(iter(items.values()))
                if isinstance(item, dict):
                    item_err = str(item.get("error") or "").strip()
                    item_md = str(item.get("markdown") or "")
                    if item_md.lstrip().startswith("%PDF-") or (
                        item_err and ("application/pdf" in item_err.lower() or "pdf" in item_err.lower())
                    ):
                        keenable_state.note_fallback()
                        _routing_stats["firecrawl_escalations"] += 1
                        return await _run_firecrawl_pdf_scrape(
                            clean_url,
                            pdf_mode=pdf_mode,
                            escalated_from="keenable",
                            escalation_reason=item_err or "PDF content detected during fetch",
                            pdf_detect_reason="keenable_fetch",
                        )
                    if not item_err:
                        cleaned_md = _clean_old_reddit_markdown(clean_url, item_md)
                        qw = detect_low_quality_scrape(cleaned_md)
                        if qw is None:
                            is_truncated = (
                                bool(item.get("truncated")) or len(cleaned_md) >= _KEENABLE_TRUNCATION_THRESHOLD
                            )
                            has_code_collapse = _detect_collapsed_code_block_newlines(cleaned_md)
                            if is_truncated or has_code_collapse:
                                k_ok = _extract_keenable_ok_result(
                                    clean_url, item, markdown_override=cleaned_md, count_hit=False
                                )
                                if is_truncated:
                                    k_ok["keenable_truncated_warning"] = True
                                if _check_firecrawl_unsupported(clean_url):
                                    _routing_stats["keenable_fetch_hits"] += 1
                                    return k_ok, None
                                # Silently escalate to Firecrawl; keep Keenable result as graceful fallback.
                                keenable_soft_fallback = k_ok
                                reasons: list[str] = []
                                if is_truncated:
                                    reasons.append("truncated content")
                                if has_code_collapse:
                                    reasons.append("collapsed code-block newlines")
                                escalation_reason = "Keenable returned " + " and ".join(reasons)
                            else:
                                return _extract_keenable_ok_result(clean_url, item, markdown_override=cleaned_md), None
                        else:
                            if _is_spa_or_empty_quality_warning(qw):
                                auto_spa_wait = True
                            escalation_reason = qw
                    else:
                        if _is_terminal_not_found_error(item_err):
                            return {
                                "isError": True,
                                "error": f"Page not found (Keenable): {item_err}",
                                "provider": "keenable",
                                "content_type": "webpage",
                                "not_found": True,
                            }, None
                        escalation_reason = item_err
                else:
                    escalation_reason = "Keenable fetch returned no item"
            else:
                escalation_reason = str(k_res.get("error") or "Keenable fetch failed")

            if keenable_soft_fallback is None:
                alt_url = rewrite_alternate_scrape_url(clean_url)
                if alt_url and _can_use_keenable("fetch"):
                    alt_res = await keenable_fetch(k_client, urls=[alt_url], api_key=keenable_api_key())
                    if alt_res.get("ok"):
                        alt_items = alt_res.get("items") or {}
                        alt_item = alt_items.get(alt_url)
                        if alt_item is None and len(alt_items) == 1:
                            alt_item = next(iter(alt_items.values()))
                        if isinstance(alt_item, dict):
                            alt_err = str(alt_item.get("error") or "").strip()
                            alt_md = str(alt_item.get("markdown") or "")
                            if not alt_err and detect_low_quality_scrape(alt_md) is None:
                                alt_ok = _extract_keenable_ok_result(clean_url, alt_item, rewritten_url=alt_url)
                                if bool(alt_item.get("truncated")) or len(alt_md) >= _KEENABLE_TRUNCATION_THRESHOLD:
                                    alt_ok["keenable_truncated_warning"] = True
                                return alt_ok, None

            keenable_state.note_fallback()
            _routing_stats["firecrawl_escalations"] += 1
            escalated_from = "keenable"
        else:
            skip_reason = _keenable_skip_reason("fetch")
            if skip_reason and skip_reason != "disabled":
                keenable_state.note_cooldown_skip()
                keenable_skip_reason = skip_reason

    if not force_firecrawl:
        unsupported_reason = _check_firecrawl_unsupported(clean_url)
        if unsupported_reason:
            if keenable_soft_fallback is not None:
                _routing_stats["keenable_fetch_hits"] += 1
                return keenable_soft_fallback, None
            err_msg = (
                f"Skipped Firecrawl fallback ({unsupported_reason})"
                + (f"; Keenable reason: {escalation_reason}" if escalation_reason else "")
                + ". Pass force_firecrawl=True to override."
            )
            skip_err: dict[str, Any] = {
                "isError": True,
                "error": err_msg,
                "provider": "keenable" if escalated_from == "keenable" else "firecrawl",
                "content_type": "webpage",
                "firecrawl_skipped_reason": unsupported_reason,
            }
            if escalated_from:
                skip_err["escalated_from"] = escalated_from
                skip_err["escalation_reason"] = escalation_reason
            if keenable_skip_reason:
                skip_err["keenable_skip_reason"] = keenable_skip_reason
            return skip_err, None

    effective_wait_for_ms = (
        wait_for_ms if wait_for_ms > 0 else (2000 if (auto_spa_wait and escalated_from == "keenable") else 0)
    )
    fc_payload: dict[str, Any] = {
        "url": clean_url,
        "formats": ["markdown"],
        "onlyMainContent": only_main_content,
    }
    if cleaned_exclude:
        fc_payload["excludeTags"] = cleaned_exclude
    elif only_main_content and not cleaned_include:
        fc_payload["excludeTags"] = list(DEFAULT_FIRECRAWL_EXCLUDE_TAGS)
    if cleaned_include:
        fc_payload["includeTags"] = cleaned_include
    if effective_wait_for_ms > 0:
        fc_payload["waitFor"] = effective_wait_for_ms

    res, slot_idx = await _fc_request_with_slot("POST", "/scrape", json=fc_payload)
    if res.get("isError"):
        fc_err = str(res.get("error") or "")
        if is_firecrawl_unsupported_error(fc_err):
            _remember_firecrawl_unsupported(clean_url, fc_err)
        if keenable_soft_fallback is not None:
            _routing_stats["keenable_fetch_hits"] += 1
            return keenable_soft_fallback, None
        err_out = {**res, "provider": "firecrawl", "content_type": "webpage"}
        if escalated_from:
            err_out["escalated_from"] = escalated_from
            err_out["escalation_reason"] = escalation_reason
        if keenable_skip_reason:
            err_out["keenable_skip_reason"] = keenable_skip_reason
        return err_out, slot_idx

    data = res.get("data") or {}
    full_md = data.get("markdown") or ""
    metadata = _slim_metadata(data.get("metadata"))
    quality_warning = detect_low_quality_scrape(full_md)
    exact = _extract_fc_credits(res)
    return {
        "markdown": full_md,
        "metadata": metadata,
        "provider": "firecrawl",
        "content_type": "webpage",
        "quality_warning": quality_warning,
        "credits_used": exact if exact is not None else 1,
        "precision": "exact" if exact is not None else "estimated",
        "detail": "Firecrawl /scrape (markdown)",
        "routing_credits_saved": 0,
        "escalated_from": escalated_from,
        "escalation_reason": escalation_reason,
        "keenable_skip_reason": keenable_skip_reason,
    }, slot_idx


@mcp.tool(
    annotations={
        "title": "Scrape Webpage or Remote PDF (Smart Router + Cache Pagination)",
        **READ_ONLY_ANNOTATIONS,
    }
)
async def web_scrape(
    url: Annotated[str, Field(description="HTTP/HTTPS URL of the webpage or remote PDF to read.")],
    only_main_content: Annotated[
        bool, Field(description="Extract only the main article content, stripping nav/header/footer (default True).")
    ] = True,
    offset: Annotated[
        int, Field(description="Character offset (0-based) to continue reading cached Markdown at 0 credits.")
    ] = 0,
    max_chars: Annotated[
        int | None,
        Field(
            description="Maximum characters to return per call (1000-MAX_SINGLE_READ_CHARS; defaults to DEFAULT_WEB_CHARS)."
        ),
    ] = None,
    find_keyword: Annotated[
        str, Field(description="Case-insensitive keyword to jump directly to a matching excerpt.")
    ] = "",
    occurrence: Annotated[
        int, Field(description="1-based match index to jump to when find_keyword is provided (default 1).")
    ] = 1,
    wait_for_ms: Annotated[
        int, Field(description="Extra milliseconds to wait for client-side JS rendering before scraping (0 = no wait).")
    ] = 0,
    pdf_mode: Annotated[
        Literal["auto", "fast", "ocr"],
        Field(description="PDF parsing mode when target is a PDF: 'auto', 'fast', or 'ocr' for scanned PDFs."),
    ] = "auto",
    force_firecrawl: Annotated[
        bool,
        Field(
            description=(
                "Set True to bypass Keenable and scrape directly with Firecrawl "
                "(useful for code-heavy pages if Keenable collapses code-block newlines)."
            )
        ),
    ] = False,
    exclude_tags: Annotated[
        list[str] | None,
        Field(description="Optional CSS selectors/tags to exclude on Firecrawl scrapes (bypasses Keenable when set)."),
    ] = None,
    include_tags: Annotated[
        list[str] | None,
        Field(description="Optional CSS selectors/tags to include on Firecrawl scrapes (bypasses Keenable when set)."),
    ] = None,
    refresh: Annotated[bool, Field(description="Set True to bypass local cache and re-scrape live.")] = False,
) -> dict:
    """Follow up on URLs discovered via built-in search or provided directly to read full webpages into clean Markdown—ideal for official visa/policy pages, graduate admissions, university course pages, remote/dynamic PDFs (Firecrawl PDF/OCR), and Reddit threads and comments (Keenable). Automatically escalates truncated, code-collapsed, or JS/SPA pages to Firecrawl, caches locally for zero-credit `offset` pagination and `find_keyword` jumping, and surfaces `discovered_pdf_links` on `offset=0` (精读已发现或指定的官方签证/硕博申请/大学课程页、远程或动态 PDF 与 Reddit 帖子及评论，自动识别 PDF 与 SPA 壳并升级 Firecrawl，支持零额度分段阅读).
    Keywords: scrape webpage pdf document url read article markdown js render ocr offset cache visa admissions course reddit.
    """
    started_at = time.monotonic()
    if occurrence < 1:
        return await _attach_credit_usage(
            {"isError": True, "error": "occurrence must be >= 1."},
            tool="web_scrape",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Validation error (not billed).",
            started_at=started_at,
        )
    clean_url, url_err = validate_http_url(url, allow_private=_firecrawl_allow_private_urls())
    if url_err:
        return await _attach_credit_usage(
            {"isError": True, "error": url_err},
            tool="web_scrape",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Validation error (not billed).",
            started_at=started_at,
        )

    cleaned_exclude = _clean_tag_list(exclude_tags)
    cleaned_include = _clean_tag_list(include_tags)
    is_explicit_pdf = (pdf_mode != "auto") or url_looks_like_pdf(clean_url)
    if is_explicit_pdf:
        variant = f"pdf={pdf_mode}"
    else:
        variant_parts = [f"main={only_main_content}"]
        if wait_for_ms > 0:
            variant_parts.append(f"wait={wait_for_ms}")
        if cleaned_exclude:
            variant_parts.append(f"ex={','.join(cleaned_exclude)}")
        if cleaned_include:
            variant_parts.append(f"in={','.join(cleaned_include)}")
        variant = "|".join(variant_parts)

    cached_entry, cache_age_sec = (None, None) if refresh else _get_cached_web_with_age("scrape", clean_url, variant)
    if cached_entry is not None and force_firecrawl and cached_entry.get("provider") != "firecrawl":
        cached_entry = None

    if cached_entry is not None:
        _record_cache_hit("scrape")
        cached_provider = str(cached_entry.get("provider") or "")
        cached_ctype = str(cached_entry.get("content_type") or ("pdf" if is_explicit_pdf else "webpage"))
        sliced = _slice_cached_markdown(
            cached_entry["markdown"],
            offset=offset,
            max_chars=max_chars,
            find_keyword=find_keyword,
            occurrence=occurrence,
        )
        cached_payload: dict[str, Any] = {
            "url": clean_url,
            "cached": True,
            "untrusted_external_content": True,
            "content_type": cached_ctype,
            "cache_age_sec": cache_age_sec,
            **sliced,
        }
        if cached_provider:
            cached_payload["provider"] = cached_provider
        if cached_provider == "keenable" and _detect_collapsed_code_block_newlines(cached_entry["markdown"]):
            cached_payload["hint"] = _append_hint(str(cached_payload.get("hint") or ""), _KEENABLE_CODE_COLLAPSE_HINT)
        if cached_provider == "keenable" and (
            cached_entry.get("keenable_truncated_warning")
            or len(cached_entry["markdown"]) >= _KEENABLE_TRUNCATION_THRESHOLD
        ):
            cached_payload["keenable_truncated_warning"] = True
            cached_payload["hint"] = _append_hint(str(cached_payload.get("hint") or ""), _KEENABLE_TRUNCATED_HINT)
        if sliced.get("offset", 0) == 0 and not find_keyword.strip():
            cached_payload["metadata"] = _slim_metadata(cached_entry.get("metadata"))
            cached_pdf_links = _extract_discovered_pdf_links(cached_entry["markdown"], page_url=clean_url)
            if cached_pdf_links:
                cached_payload["discovered_pdf_links"] = cached_pdf_links
        return await _attach_credit_usage(
            cached_payload,
            tool="web_scrape",
            credits_used=0,
            scope="this_call",
            precision="cached_zero",
            cached=True,
            provider=cached_provider,
            detail="Served from local cache (0 credits).",
            started_at=started_at,
        )

    bypass_flight = refresh or force_firecrawl
    flight_key = _web_cache_key("scrape", clean_url, variant)
    try:
        if bypass_flight:
            res, slot_idx = await asyncio.wait_for(
                _fetch_or_scrape_single(
                    clean_url,
                    only_main_content=only_main_content,
                    wait_for_ms=wait_for_ms,
                    pdf_mode=pdf_mode,
                    force_firecrawl=force_firecrawl,
                    exclude_tags=cleaned_exclude,
                    include_tags=cleaned_include,
                ),
                timeout=_SCRAPE_SINGLE_BUDGET_SECONDS,
            )
            joined_in_flight = False
        else:
            res, slot_idx, joined_in_flight = await asyncio.wait_for(
                _fc_single_flight(
                    flight_key,
                    lambda: _fetch_or_scrape_single(
                        clean_url,
                        only_main_content=only_main_content,
                        wait_for_ms=wait_for_ms,
                        pdf_mode=pdf_mode,
                        force_firecrawl=force_firecrawl,
                        exclude_tags=cleaned_exclude,
                        include_tags=cleaned_include,
                    ),
                ),
                timeout=_SCRAPE_SINGLE_BUDGET_SECONDS,
            )
    except TimeoutError:
        if not bypass_flight:
            _in_flight_requests.pop(flight_key, None)
        timeout_hint = (
            "Try pdf_mode='fast' for large or complex PDFs, or retry shortly."
            if is_explicit_pdf
            else "Retry shortly, or pass pdf_mode='fast' if this URL serves a large PDF."
        )
        return await _attach_credit_usage(
            {
                "isError": True,
                "error": (
                    f"web_scrape exceeded the {_SCRAPE_SINGLE_BUDGET_SECONDS:g}s soft time budget "
                    f"for {clean_url}. {timeout_hint}"
                ),
                "url": clean_url,
                "timeout_seconds": _SCRAPE_SINGLE_BUDGET_SECONDS,
                "content_type": "pdf" if is_explicit_pdf else "webpage",
            },
            tool="web_scrape",
            credits_used=0,
            scope="none",
            precision="unknown",
            detail="Soft timeout reached before completion.",
            started_at=started_at,
        )
    if not joined_in_flight:
        _record_cache_miss()

    if res.get("isError"):
        return await _attach_credit_usage(
            res,
            tool="web_scrape",
            credits_used=0,
            scope="none",
            precision="exact",
            slot_idx=slot_idx,
            provider=str(res.get("provider") or ""),
            detail="Upstream error (not billed).",
            started_at=started_at,
        )

    full_md = str(res.get("markdown") or "")
    metadata = _slim_metadata(res.get("metadata"))
    provider_used = str(res.get("provider") or "firecrawl")
    content_type = str(res.get("content_type") or "webpage")
    quality_warning = res.get("quality_warning")
    is_keenable_trunc = provider_used == "keenable" and (
        bool(res.get("keenable_truncated_warning")) or len(full_md) >= _KEENABLE_TRUNCATION_THRESHOLD
    )
    if not joined_in_flight and quality_warning is None:
        _set_cached_web(
            "scrape",
            clean_url,
            variant,
            full_md,
            metadata,
            provider=provider_used,
            content_type=content_type,
            keenable_truncated_warning=is_keenable_trunc,
        )

    sliced = _slice_cached_markdown(
        full_md,
        offset=offset,
        max_chars=max_chars,
        find_keyword=find_keyword,
        occurrence=occurrence,
    )
    out_payload: dict[str, Any] = {
        "url": clean_url,
        "cached": joined_in_flight,
        "untrusted_external_content": True,
        "provider": provider_used,
        "content_type": content_type,
        **sliced,
    }
    if provider_used == "keenable" and _detect_collapsed_code_block_newlines(full_md):
        out_payload["hint"] = _append_hint(str(out_payload.get("hint") or ""), _KEENABLE_CODE_COLLAPSE_HINT)
    if is_keenable_trunc:
        out_payload["keenable_truncated_warning"] = True
        out_payload["hint"] = _append_hint(str(out_payload.get("hint") or ""), _KEENABLE_TRUNCATED_HINT)
    if sliced.get("offset", 0) == 0 and not find_keyword.strip():
        out_payload["metadata"] = metadata
        pdf_links = _extract_discovered_pdf_links(full_md, page_url=clean_url)
        if pdf_links:
            out_payload["discovered_pdf_links"] = pdf_links
    if res.get("escalated_from"):
        out_payload["escalated_from"] = res["escalated_from"]
        out_payload["escalation_reason"] = res.get("escalation_reason", "")
    if res.get("keenable_skip_reason"):
        out_payload["keenable_skip_reason"] = res["keenable_skip_reason"]
    if res.get("rewritten_url"):
        out_payload["rewritten_url"] = res["rewritten_url"]
    if res.get("pdf_detect_reason"):
        out_payload["pdf_detect_reason"] = res["pdf_detect_reason"]
    if quality_warning is not None:
        out_payload["quality_warning"] = quality_warning

    if joined_in_flight:
        _record_cache_hit("scrape")
        out_payload["deduped_in_flight"] = True
        return await _attach_credit_usage(
            out_payload,
            tool="web_scrape",
            credits_used=0,
            scope="this_call",
            precision="cached_zero",
            cached=True,
            provider=provider_used,
            detail="Deduplicated concurrent in-flight request (0 credits).",
            started_at=started_at,
        )

    routing_saved = int(res.get("routing_credits_saved") or 0)
    return await _attach_credit_usage(
        out_payload,
        tool="web_scrape",
        credits_used=res.get("credits_used"),
        scope="this_call",
        precision=res.get("precision", "estimated"),
        slot_idx=slot_idx,
        provider=provider_used,
        routing_credits_saved=routing_saved,
        detail=str(res.get("detail") or ""),
        fetch_remaining=(provider_used == "firecrawl"),
        started_at=started_at,
    )


@mcp.tool(annotations={"title": "Map Website Sub-links (Firecrawl v2)", **READ_ONLY_ANNOTATIONS})
async def web_map(
    url: Annotated[str, Field(description="Root HTTP/HTTPS URL of the website to discover sub-page links from.")],
    search: Annotated[str, Field(description="Optional keyword to filter/rank discovered URLs.")] = "",
    limit: Annotated[int, Field(description="Maximum number of URLs to return (1-200, default 50).")] = 50,
    refresh: Annotated[bool, Field(description="Set True to bypass local cache and re-map live.")] = False,
) -> dict:
    """Discover and enumerate nested subpages and PDF links from an official entry URL (such as official visa/policy portals, graduate admissions sites, university course catalogs, docs, or blogs) found via built-in search before selectively scraping target pages (从官方入口页发现嵌套子页面与隐藏 PDF 链接，适用于签证/硕博申请/大学课程目录与文档站).
    Keywords: firecrawl map sitemap links directory subpages discover urls pdf visa admissions course.
    """
    started_at = time.monotonic()
    clean_url, url_err = validate_http_url(url, allow_private=_firecrawl_allow_private_urls())
    if url_err:
        return await _attach_credit_usage(
            {"isError": True, "error": url_err},
            tool="web_map",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Validation error (not billed).",
            started_at=started_at,
        )

    clamped_limit = max(1, min(limit, 200))
    variant = f"search={search.strip().lower()}|limit={clamped_limit}"
    cached_entry, cache_age_sec = (None, None) if refresh else _get_cached_web_with_age("map", clean_url, variant)
    if cached_entry is not None:
        _record_cache_hit("map")
        return await _attach_credit_usage(
            {**cached_entry, "cached": True, "cache_age_sec": cache_age_sec},
            tool="web_map",
            credits_used=0,
            scope="this_call",
            precision="cached_zero",
            cached=True,
            detail="Served from local cache (0 credits).",
            started_at=started_at,
        )

    payload: dict[str, Any] = {"url": clean_url, "limit": clamped_limit}
    if search:
        payload["search"] = search

    if refresh:
        res, slot_idx = await _fc_request_with_slot("POST", "/map", json=payload)
        joined_in_flight = False
    else:
        flight_key = _web_cache_key("map", clean_url, variant)
        res, slot_idx, joined_in_flight = await _fc_single_flight(
            flight_key,
            lambda: _fc_request_with_slot("POST", "/map", json=payload),
        )
    if not joined_in_flight:
        _record_cache_miss()

    if res.get("isError"):
        return await _attach_credit_usage(
            res,
            tool="web_map",
            credits_used=0,
            scope="none",
            precision="exact",
            slot_idx=slot_idx,
            detail="Upstream error (not billed).",
            started_at=started_at,
        )
    out = dict(res)
    links = out.get("links")
    if isinstance(links, list):
        total_links = len(links)
        if total_links > clamped_limit:
            out["links"] = links[:clamped_limit]
            out["total_links"] = total_links
            out["returned_links"] = clamped_limit
            out["truncated"] = True
        else:
            out["total_links"] = total_links
            out["returned_links"] = total_links
            out["truncated"] = False
    out["cached"] = joined_in_flight
    out["provider"] = "firecrawl"
    if not joined_in_flight:
        _set_cached_payload("map", clean_url, variant, dict(out))
    else:
        _record_cache_hit("map")
        out["deduped_in_flight"] = True
        return await _attach_credit_usage(
            out,
            tool="web_map",
            credits_used=0,
            scope="this_call",
            precision="cached_zero",
            provider="cache",
            cached=True,
            detail="Deduplicated concurrent in-flight request (0 credits).",
            started_at=started_at,
        )
    exact = _extract_fc_credits(res)
    return await _attach_credit_usage(
        out,
        tool="web_map",
        credits_used=exact if exact is not None else 1,
        scope="this_call",
        precision="exact",
        slot_idx=slot_idx,
        provider="firecrawl",
        detail="Firecrawl /map",
        fetch_remaining=True,
        started_at=started_at,
    )


@mcp.tool(annotations={"title": "Batch Scrape Multiple URLs (Smart Router)", **READ_ONLY_ANNOTATIONS})
async def web_batch_scrape(
    urls: Annotated[
        list[str],
        Field(description="List of HTTP/HTTPS URLs to scrape in parallel via the smart router."),
    ],
    only_main_content: Annotated[
        bool,
        Field(description="Extract only main content per webpage (default True)."),
    ] = True,
    page_offset: Annotated[
        int,
        Field(description="0-based page index for paginating results (default 0)."),
    ] = 0,
    page_limit: Annotated[
        int,
        Field(description="Number of pages to return per call (1-20, default 5)."),
    ] = 5,
    max_chars_per_page: Annotated[
        int,
        Field(description="Maximum Markdown characters returned per page (default 6000)."),
    ] = 6000,
    pdf_mode: Annotated[
        Literal["auto", "fast", "ocr"],
        Field(description="Firecrawl PDF parser mode when any URL resolves to a PDF (auto/fast/ocr)."),
    ] = "auto",
    force_firecrawl: Annotated[
        bool,
        Field(description="Set True to bypass Keenable and scrape all uncached URLs directly with Firecrawl."),
    ] = False,
    confirm_large: Annotated[
        bool,
        Field(description="Set True to proceed when uncached URL count exceeds the server soft guardrail."),
    ] = False,
    refresh: Annotated[
        bool,
        Field(description="Set True to bypass local cache and re-scrape all URLs live."),
    ] = False,
) -> dict:
    """Follow up on multiple URLs discovered via built-in search or web_map to batch-read full pages in parallel—ideal for official visa/policy pages, graduate admissions, university course pages, remote/dynamic PDFs, and Reddit threads and comments (Keenable). Routes PDFs and truncated/JS/SPA pages to Firecrawl, paginates via page_offset/page_limit, and reports explicit unreadable_urls and truncated_urls coverage gaps (批量精读多个已发现或官方 URL，涵盖签证/硕博申请/课程页、远程 PDF 与 Reddit 帖子评论，自动升级 Firecrawl 并显式报告未读或截断覆盖缺口).
    Keywords: batch scrape multiple urls list parallel keenable firecrawl pdf visa admissions course reddit.
    """
    started_at = time.monotonic()
    raw_nonempty = [u.strip() for u in (urls or []) if isinstance(u, str) and u.strip()]
    clean_urls: list[str] = []
    seen_norms: set[str] = set()
    allow_priv = _firecrawl_allow_private_urls()
    for u in raw_nonempty:
        valid_u, url_err = validate_http_url(u, allow_private=allow_priv)
        if url_err:
            return await _attach_credit_usage(
                {"isError": True, "error": url_err},
                tool="web_batch_scrape",
                credits_used=0,
                scope="none",
                precision="exact",
                detail="Validation error (not billed).",
                started_at=started_at,
            )
        norm = normalize_cache_url(valid_u)
        if norm not in seen_norms:
            seen_norms.add(norm)
            clean_urls.append(valid_u)
    deduped_count = len(raw_nonempty) - len(clean_urls)

    if not clean_urls:
        return await _attach_credit_usage(
            {"isError": True, "error": "Provide a non-empty list of urls."},
            tool="web_batch_scrape",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Validation error (not billed).",
            started_at=started_at,
        )

    variant = f"pdf={pdf_mode}" if pdf_mode != "auto" else f"main={only_main_content}"
    page_by_url: dict[str, dict[str, Any]] = {}
    missed_urls: list[str] = []
    max_cache_age: int | None = None
    cache_hits = 0

    if not refresh:
        for u in clean_urls:
            eff_variant = f"pdf={pdf_mode}" if (pdf_mode != "auto" or url_looks_like_pdf(u)) else variant
            hit, age = _get_cached_web_with_age("scrape", u, eff_variant)
            if hit is not None and force_firecrawl and hit.get("provider") != "firecrawl":
                hit = None
            if hit is not None:
                _record_cache_hit("scrape")
                cache_hits += 1
                meta = _slim_metadata(hit.get("metadata"))
                meta.setdefault("sourceURL", u)
                page_by_url[u] = {
                    "url": u,
                    "markdown": hit.get("markdown", ""),
                    "metadata": meta,
                    "cached": True,
                    "provider": str(hit.get("provider") or "cache"),
                    "content_type": str(hit.get("content_type") or "webpage"),
                }
                if hit.get("keenable_truncated_warning"):
                    page_by_url[u]["keenable_truncated_warning"] = True
                if age is not None:
                    max_cache_age = age if max_cache_age is None else max(max_cache_age, age)
            else:
                _record_cache_miss()
                missed_urls.append(u)
    else:
        for _ in clean_urls:
            _record_cache_miss()
        missed_urls = list(clean_urls)

    if not missed_urls:
        all_cached_pages = [page_by_url[u] for u in clean_urls]
        paged = _paginate_page_items(
            all_cached_pages,
            page_offset=page_offset,
            page_limit=page_limit,
            max_chars_per_page=max_chars_per_page,
        )
        clamped_batch_chars = max(500, min(max_chars_per_page, _max_single_read_chars()))
        cached_truncated_urls = [
            p_item["url"]
            for p_item in all_cached_pages
            if p_item.get("keenable_truncated_warning") or len(str(p_item.get("markdown") or "")) > clamped_batch_chars
        ]
        out: dict[str, Any] = {
            "status": "completed",
            "cached": True,
            "untrusted_external_content": True,
            "cache_hits": cache_hits,
            "cache_age_sec": max_cache_age,
            "provider_breakdown": {"cache": cache_hits, "keenable": 0, "firecrawl": 0, "failed": 0},
            **paged,
        }
        if cached_truncated_urls:
            out["truncated_urls"] = cached_truncated_urls
        if deduped_count > 0:
            out["deduped_urls"] = deduped_count
        return await _attach_credit_usage(
            out,
            tool="web_batch_scrape",
            credits_used=0,
            scope="this_call",
            precision="cached_zero",
            provider="cache",
            cached=True,
            detail="All URLs served from local cache (0 credits).",
            started_at=started_at,
        )

    soft_limit = _batch_soft_max_urls()
    if len(missed_urls) > soft_limit and not confirm_large:
        guard_payload: dict[str, Any] = {
            "needs_confirmation": True,
            "requested_urls": len(missed_urls),
            "total_urls": len(clean_urls),
            "cache_hits": cache_hits,
            "soft_limit": soft_limit,
            "message": (
                f"Batch scrape has {len(missed_urls)} uncached URLs, exceeding soft guardrail ({soft_limit}). "
                f"Ask the user to confirm before calling again with confirm_large=True."
            ),
        }
        if deduped_count > 0:
            guard_payload["deduped_urls"] = deduped_count
        return await _attach_credit_usage(
            guard_payload,
            tool="web_batch_scrape",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Paused by soft guardrail (not billed).",
            started_at=started_at,
        )

    pdf_urls: list[str] = []
    web_urls: list[str] = []
    failed_urls: list[dict[str, str]] = []

    for u in missed_urls:
        if pdf_mode != "auto" or url_looks_like_pdf(u):
            pdf_urls.append(u)
            continue
        if not force_firecrawl and url_may_be_dynamic_pdf(u) and _can_use_probe():
            probe_res = await probe_remote_pdf(
                u,
                client=_get_probe_client(),
                allow_private=allow_priv,
            )
            if probe_res.get("ssrf_error"):
                err_msg = str(probe_res["ssrf_error"])
                failed_urls.append({"url": u, "error": err_msg})
                page_by_url[u] = {"url": u, "isError": True, "error": err_msg, "provider": "probe"}
                continue
            if probe_res.get("is_pdf"):
                pdf_urls.append(u)
                continue
        web_urls.append(u)

    keenable_count = 0
    firecrawl_web_urls: list[str] = []
    escalation_reasons: dict[str, str] = {}
    keenable_fallback_by_url: dict[str, dict[str, Any]] = {}
    spa_wait_urls: set[str] = set()
    batch_keenable_skip_reason = ""

    batch_deadline = started_at + _BATCH_TOTAL_BUDGET_SECONDS

    if web_urls and not force_firecrawl and only_main_content and pdf_mode == "auto":
        if _can_use_keenable("fetch"):
            k_client = _get_keenable_client()
            k_key = keenable_api_key()
            base_k_timeout = keenable_timeout_seconds()
            rem_for_batch = max(5.0, batch_deadline - time.monotonic() - 12.0)
            batch_timeout = min(
                25.0,
                rem_for_batch,
                max(base_k_timeout, 15.0) + 2.5 * max(0, len(web_urls) - 1),
            )
            k_res = await keenable_fetch(
                k_client,
                urls=web_urls,
                api_key=k_key,
                timeout_override=batch_timeout,
            )
            k_items: dict[str, dict[str, Any]] = {}
            single_errors: dict[str, str] = {}
            have_item_results = False

            if k_res.get("ok"):
                k_items = k_res.get("items") or {}
                have_item_results = True
            elif len(web_urls) > 1 and k_res.get("timed_out"):
                rem_after_batch = batch_deadline - time.monotonic()
                if rem_after_batch > 8.0:
                    have_item_results = True
                    per_url_timeout = min(base_k_timeout, max(5.0, rem_after_batch - 6.0))
                    k_sem = asyncio.Semaphore(4)

                    async def _retry_single_keenable(target: str) -> tuple[str, dict[str, Any]]:
                        async with k_sem:
                            res_one = await keenable_fetch(
                                k_client,
                                urls=[target],
                                api_key=k_key,
                                timeout_override=per_url_timeout,
                            )
                            return target, res_one

                    single_results = await asyncio.gather(*(_retry_single_keenable(u) for u in web_urls))
                else:
                    single_results = []
                for target, res_one in single_results:
                    if res_one.get("ok"):
                        one_items = res_one.get("items") or {}
                        one_item = one_items.get(target)
                        if one_item is None and len(one_items) == 1:
                            one_item = next(iter(one_items.values()))
                        if isinstance(one_item, dict):
                            k_items[target] = one_item
                    else:
                        single_errors[target] = str(res_one.get("error") or "Keenable fetch failed")

            if have_item_results:
                norm_items = {normalize_cache_url(k): v for k, v in k_items.items()}
                for u in web_urls:
                    item = k_items.get(u) or norm_items.get(normalize_cache_url(u))
                    url_esc_reason = ""
                    if isinstance(item, dict):
                        item_err = str(item.get("error") or "").strip()
                        item_md = str(item.get("markdown") or "")
                        if item_md.lstrip().startswith("%PDF-") or (
                            item_err and ("application/pdf" in item_err.lower() or "pdf" in item_err.lower())
                        ):
                            keenable_state.note_fallback()
                            _routing_stats["firecrawl_escalations"] += 1
                            escalation_reasons[u] = item_err or "PDF content detected during fetch"
                            pdf_urls.append(u)
                            continue
                        cleaned_item_md = _clean_old_reddit_markdown(u, item_md) if not item_err else item_md
                        qw = None if item_err else detect_low_quality_scrape(cleaned_item_md)
                        if not item_err and qw is None:
                            is_truncated = (
                                bool(item.get("truncated")) or len(cleaned_item_md) >= _KEENABLE_TRUNCATION_THRESHOLD
                            )
                            has_code_collapse = _detect_collapsed_code_block_newlines(cleaned_item_md)
                            k_meta: dict[str, Any] = _slim_metadata(
                                {
                                    "sourceURL": u,
                                    "title": item.get("title"),
                                    "author": item.get("author"),
                                }
                            )
                            k_meta.setdefault("sourceURL", u)
                            if (is_truncated or has_code_collapse) and not _check_firecrawl_unsupported(u):
                                keenable_fallback_by_url[u] = {
                                    "markdown": cleaned_item_md,
                                    "metadata": k_meta,
                                    "is_truncated": is_truncated,
                                    "has_code_collapse": has_code_collapse,
                                }
                                reasons_b: list[str] = []
                                if is_truncated:
                                    reasons_b.append("truncated content")
                                if has_code_collapse:
                                    reasons_b.append("collapsed code-block newlines")
                                keenable_state.note_fallback()
                                _routing_stats["firecrawl_escalations"] += 1
                                escalation_reasons[u] = "Keenable returned " + " and ".join(reasons_b)
                                firecrawl_web_urls.append(u)
                                continue
                            _routing_stats["keenable_fetch_hits"] += 1
                            keenable_count += 1
                            _set_cached_web(
                                "scrape",
                                u,
                                variant,
                                cleaned_item_md,
                                k_meta,
                                provider="keenable",
                                content_type="webpage",
                                keenable_truncated_warning=is_truncated,
                            )
                            page_entry_k: dict[str, Any] = {
                                "url": u,
                                "markdown": cleaned_item_md,
                                "metadata": k_meta,
                                "cached": False,
                                "provider": "keenable",
                                "content_type": "webpage",
                            }
                            if is_truncated:
                                page_entry_k["keenable_truncated_warning"] = True
                                page_entry_k["hint"] = _KEENABLE_TRUNCATED_HINT
                            if has_code_collapse:
                                page_entry_k["hint"] = _append_hint(
                                    str(page_entry_k.get("hint") or ""), _KEENABLE_CODE_COLLAPSE_HINT
                                )
                            page_by_url[u] = page_entry_k
                            continue
                        if not item_err and _is_spa_or_empty_quality_warning(qw):
                            spa_wait_urls.add(u)
                        url_esc_reason = item_err or (qw or "Low-quality scrape")
                    else:
                        url_esc_reason = single_errors.get(u) or "Keenable fetch returned no item"

                    alt_u = rewrite_alternate_scrape_url(u)
                    if alt_u and _can_use_keenable("fetch"):
                        alt_res = await keenable_fetch(k_client, urls=[alt_u], api_key=k_key)
                        if alt_res.get("ok"):
                            alt_items = alt_res.get("items") or {}
                            alt_item = alt_items.get(alt_u)
                            if alt_item is None and len(alt_items) == 1:
                                alt_item = next(iter(alt_items.values()))
                            if isinstance(alt_item, dict):
                                alt_err = str(alt_item.get("error") or "").strip()
                                alt_md = str(alt_item.get("markdown") or "")
                                if not alt_err and detect_low_quality_scrape(alt_md) is None:
                                    _routing_stats["keenable_fetch_hits"] += 1
                                    keenable_count += 1
                                    alt_meta = _slim_metadata(
                                        {
                                            "sourceURL": u,
                                            "title": alt_item.get("title"),
                                            "author": alt_item.get("author"),
                                        }
                                    )
                                    alt_meta.setdefault("sourceURL", u)
                                    _set_cached_web(
                                        "scrape",
                                        u,
                                        variant,
                                        alt_md,
                                        alt_meta,
                                        provider="keenable",
                                        content_type="webpage",
                                    )
                                    page_by_url[u] = {
                                        "url": u,
                                        "rewritten_url": alt_u,
                                        "markdown": alt_md,
                                        "metadata": alt_meta,
                                        "cached": False,
                                        "provider": "keenable",
                                        "content_type": "webpage",
                                    }
                                    continue

                    keenable_state.note_fallback()
                    _routing_stats["firecrawl_escalations"] += 1
                    escalation_reasons[u] = url_esc_reason
                    firecrawl_web_urls.append(u)
            else:
                batch_err = str(k_res.get("error") or "Keenable fetch failed")
                keenable_state.note_fallback()
                _routing_stats["firecrawl_escalations"] += len(web_urls)
                for u in web_urls:
                    escalation_reasons[u] = batch_err
                firecrawl_web_urls.extend(web_urls)
        else:
            skip_reason = _keenable_skip_reason("fetch")
            if skip_reason and skip_reason != "disabled":
                keenable_state.note_cooldown_skip()
                batch_keenable_skip_reason = skip_reason
            firecrawl_web_urls.extend(web_urls)
    else:
        firecrawl_web_urls.extend(web_urls)

    fc_targets: list[tuple[str, bool]] = [(u, True) for u in pdf_urls] + [(u, False) for u in firecrawl_web_urls]
    sem = asyncio.Semaphore(4)

    async def _scrape_via_fc(target_url: str, is_pdf_target: bool) -> tuple[str, dict[str, Any], int | None]:
        esc_reason = escalation_reasons.get(target_url, "")
        esc_from = "keenable" if target_url in escalation_reasons else ""
        async with sem:
            remaining = batch_deadline - time.monotonic()
            if remaining <= 1.5:
                timeout_err: dict[str, Any] = {
                    "isError": True,
                    "error": "Batch scrape time budget exceeded before Firecrawl fallback could run.",
                    "provider": "firecrawl",
                }
                if esc_from:
                    timeout_err["escalated_from"] = esc_from
                    timeout_err["escalation_reason"] = esc_reason
                if batch_keenable_skip_reason:
                    timeout_err["keenable_skip_reason"] = batch_keenable_skip_reason
                return target_url, timeout_err, None
            coro = (
                _run_firecrawl_pdf_scrape(
                    target_url,
                    pdf_mode=pdf_mode,
                    escalated_from=esc_from,
                    escalation_reason=esc_reason,
                )
                if is_pdf_target
                else _fetch_or_scrape_single(
                    target_url,
                    only_main_content=only_main_content,
                    wait_for_ms=2000 if target_url in spa_wait_urls else 0,
                    pdf_mode="auto",
                    force_firecrawl=force_firecrawl,
                    skip_keenable=True,
                    escalated_from=esc_from,
                    escalation_reason=esc_reason,
                    keenable_skip_reason=batch_keenable_skip_reason,
                )
            )
            try:
                res_obj, slot = await asyncio.wait_for(coro, timeout=max(3.0, remaining))
                return target_url, res_obj, slot
            except TimeoutError:
                timeout_err = {
                    "isError": True,
                    "error": "Batch scrape time budget exceeded while waiting for Firecrawl fallback.",
                    "provider": "firecrawl",
                }
                if esc_from:
                    timeout_err["escalated_from"] = esc_from
                    timeout_err["escalation_reason"] = esc_reason
                if batch_keenable_skip_reason:
                    timeout_err["keenable_skip_reason"] = batch_keenable_skip_reason
                return target_url, timeout_err, None

    fc_results = await asyncio.gather(*(_scrape_via_fc(u, is_p) for u, is_p in fc_targets)) if fc_targets else []

    firecrawl_count = 0
    fc_credits_total: int | float = 0
    fc_has_estimated = False
    fc_has_unknown = False
    last_fc_slot: int | None = None

    for target_url, res_obj, slot in fc_results:
        if slot is not None:
            last_fc_slot = slot
        if res_obj.get("isError"):
            if target_url in keenable_fallback_by_url:
                fb = keenable_fallback_by_url[target_url]
                _routing_stats["keenable_fetch_hits"] += 1
                keenable_count += 1
                _set_cached_web(
                    "scrape",
                    target_url,
                    variant,
                    fb["markdown"],
                    fb["metadata"],
                    provider="keenable",
                    content_type="webpage",
                    keenable_truncated_warning=bool(fb["is_truncated"]),
                )
                fb_page: dict[str, Any] = {
                    "url": target_url,
                    "markdown": fb["markdown"],
                    "metadata": fb["metadata"],
                    "cached": False,
                    "provider": "keenable",
                    "content_type": "webpage",
                }
                if fb["is_truncated"]:
                    fb_page["keenable_truncated_warning"] = True
                    fb_page["hint"] = _KEENABLE_TRUNCATED_HINT
                if fb["has_code_collapse"]:
                    fb_page["hint"] = _append_hint(str(fb_page.get("hint") or ""), _KEENABLE_CODE_COLLAPSE_HINT)
                page_by_url[target_url] = fb_page
                continue
            err_text = str(res_obj.get("error") or "Scrape failed")
            fail_item: dict[str, str] = {"url": target_url, "error": err_text}
            page_err: dict[str, Any] = {
                "url": target_url,
                "isError": True,
                "error": err_text,
                "provider": str(res_obj.get("provider") or "firecrawl"),
            }
            for diag_key in ("escalated_from", "escalation_reason", "keenable_skip_reason", "firecrawl_skipped_reason"):
                if res_obj.get(diag_key):
                    val_str = str(res_obj[diag_key])
                    fail_item[diag_key] = val_str
                    page_err[diag_key] = val_str
            failed_urls.append(fail_item)
            page_by_url[target_url] = page_err
            continue

        firecrawl_count += 1
        md_text = str(res_obj.get("markdown") or "")
        meta_obj = _slim_metadata(res_obj.get("metadata"))
        meta_obj.setdefault("sourceURL", target_url)
        ctype = str(res_obj.get("content_type") or "webpage")
        qw = res_obj.get("quality_warning")
        eff_variant = f"pdf={pdf_mode}" if ctype == "pdf" else variant
        if qw is None:
            _set_cached_web(
                "scrape",
                target_url,
                eff_variant,
                md_text,
                meta_obj,
                provider="firecrawl",
                content_type=ctype,
            )
        page_entry: dict[str, Any] = {
            "url": target_url,
            "markdown": md_text,
            "metadata": meta_obj,
            "cached": False,
            "provider": "firecrawl",
            "content_type": ctype,
        }
        if res_obj.get("escalated_from"):
            page_entry["escalated_from"] = res_obj["escalated_from"]
            page_entry["escalation_reason"] = res_obj.get("escalation_reason", "")
        if qw is not None:
            page_entry["quality_warning"] = qw
        page_by_url[target_url] = page_entry

        c_used = res_obj.get("credits_used")
        prec = str(res_obj.get("precision") or "")
        if isinstance(c_used, (int, float)) and not isinstance(c_used, bool):
            fc_credits_total += c_used
        if prec == "estimated":
            fc_has_estimated = True
        elif prec == "unknown" or c_used is None:
            fc_has_unknown = True

    ordered_pages = [page_by_url[u] for u in clean_urls if u in page_by_url]
    paged = _paginate_page_items(
        ordered_pages,
        page_offset=page_offset,
        page_limit=page_limit,
        max_chars_per_page=max_chars_per_page,
    )
    out = {
        "status": "completed",
        "cached": False,
        "untrusted_external_content": True,
        "cache_hits": cache_hits,
        "provider_breakdown": {
            "cache": cache_hits,
            "keenable": keenable_count,
            "firecrawl": firecrawl_count,
            "failed": len(failed_urls),
        },
        **paged,
    }
    if batch_keenable_skip_reason:
        out["keenable_skip_reason"] = batch_keenable_skip_reason
    if deduped_count > 0:
        out["deduped_urls"] = deduped_count
    clamped_batch_chars = max(500, min(max_chars_per_page, _max_single_read_chars()))
    unreadable_urls: list[dict[str, str]] = []
    truncated_urls: list[str] = []
    for p_item in ordered_pages:
        p_url = str(p_item.get("url") or "")
        if not p_url:
            continue
        if p_item.get("isError"):
            unreadable_urls.append({"url": p_url, "reason": str(p_item.get("error") or "Scrape failed")})
        elif p_item.get("quality_warning"):
            unreadable_urls.append({"url": p_url, "reason": str(p_item["quality_warning"])})
        if p_item.get("keenable_truncated_warning") or (
            not p_item.get("isError") and len(str(p_item.get("markdown") or "")) > clamped_batch_chars
        ):
            truncated_urls.append(p_url)
    if failed_urls:
        out["failed_urls"] = failed_urls
    if unreadable_urls:
        out["unreadable_urls"] = unreadable_urls
    if truncated_urls:
        out["truncated_urls"] = truncated_urls
    if firecrawl_count == 0 and keenable_count == 0 and failed_urls:
        out["isError"] = True
        out["error"] = failed_urls[0]["error"]

    if isinstance(fc_credits_total, float) and fc_credits_total.is_integer():
        fc_credits_total = int(fc_credits_total)

    if firecrawl_count == 0 and keenable_count > 0:
        return await _attach_credit_usage(
            out,
            tool="web_batch_scrape",
            credits_used=0,
            scope="this_call",
            precision="routed_zero",
            provider="keenable",
            detail=f"Keenable batch fetch for {keenable_count} URL(s).",
            started_at=started_at,
        )
    if firecrawl_count == 0 and failed_urls:
        return await _attach_credit_usage(
            out,
            tool="web_batch_scrape",
            credits_used=0,
            scope="none",
            precision="exact",
            slot_idx=last_fc_slot,
            provider="firecrawl",
            detail="Batch scrape failed (not billed).",
            started_at=started_at,
        )
    if fc_has_unknown and fc_credits_total == 0:
        return await _attach_credit_usage(
            out,
            tool="web_batch_scrape",
            credits_used=None,
            scope="this_call",
            precision="unknown",
            slot_idx=last_fc_slot,
            provider="mixed" if keenable_count > 0 else "firecrawl",
            detail="Firecrawl PDF page count and creditsUsed unavailable.",
            fetch_remaining=(last_fc_slot is not None),
            started_at=started_at,
        )
    return await _attach_credit_usage(
        out,
        tool="web_batch_scrape",
        credits_used=fc_credits_total,
        scope="this_call",
        precision="estimated" if fc_has_estimated else "exact",
        slot_idx=last_fc_slot,
        provider="mixed" if keenable_count > 0 else "firecrawl",
        detail=(
            f"Smart batch scrape ({keenable_count} Keenable, {firecrawl_count} Firecrawl)."
            if keenable_count > 0
            else f"Firecrawl batch scrape ({firecrawl_count} URL(s))."
        ),
        fetch_remaining=True,
        started_at=started_at,
    )


def _build_server_diagnostics() -> dict[str, Any]:
    hits = _cache_stats["hits"]
    misses = _cache_stats["misses"]
    total = hits + misses
    hit_rate = round(hits / total, 3) if total > 0 else 0.0
    cache_saved = _cache_stats["estimated_credits_saved"]
    return {
        "uptime_seconds": max(0, int(time.monotonic() - _SERVER_START_MONO)),
        "git_commit": _get_git_short_sha(),
        "today_credits_used": _firecrawl_burst_ledger.get_today_credits(),
        "cache_entries": len(_web_cache),
        "cache_hits": hits,
        "cache_misses": misses,
        "cache_hit_rate": hit_rate,
        "estimated_credits_saved": cache_saved,
        "estimated_credits_saved_by_cache": cache_saved,
        "routing_stats": dict(_routing_stats),
    }


async def _probe_firecrawl_pool_state() -> tuple[list[dict[str, Any]], list[dict[str, Any] | None], int | float, bool]:
    slots = _firecrawl_pool.sync()
    if not slots:
        return [], [], 0, False

    _firecrawl_pool.refresh_cooldowns(time.time())

    async def _probe_slot(idx: int) -> tuple[dict[str, Any], dict[str, Any] | None]:
        slot = slots[idx]
        client, err = _get_firecrawl_client(idx)
        now = time.time()
        if err or client is None:
            return {
                "slot": idx + 1,
                "key_hint": _mask_api_key(slot.api_key),
                "status": slot.status,
                "error": err or "Firecrawl client unavailable.",
            }, None

        try:
            resp = await client.request("GET", "/team/credit-usage")
            if resp.status_code == 401:
                _firecrawl_pool.mark_status(
                    idx,
                    "invalid",
                    cooldown_sec=_firecrawl_exhausted_cooldown(),
                    error="HTTP 401 Unauthorized",
                    now=now,
                )
            elif resp.status_code == 402:
                _firecrawl_pool.mark_status(
                    idx,
                    "exhausted",
                    cooldown_sec=_firecrawl_exhausted_cooldown(),
                    error="HTTP 402 Payment Required",
                    now=now,
                )
            elif resp.status_code == 429:
                retry_after = _parse_retry_after_seconds(resp, _firecrawl_ratelimit_cooldown())
                _firecrawl_pool.mark_status(
                    idx,
                    "rate_limited",
                    cooldown_sec=retry_after,
                    error="HTTP 429 Too Many Requests",
                    now=now,
                )
            resp.raise_for_status()
            raw = resp.json() if resp.content else {}
            raw_data = raw.get("data")
            data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
            remaining = data.get("remainingCredits")
            if remaining is None:
                remaining = data.get("remaining_credits")
            if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
                _firecrawl_pool.set_remaining_quota(idx, remaining, now=now)
            rem_cd = max(0, int(slot.cooldown_until - now)) if slot.cooldown_until > now else 0
            entry: dict[str, Any] = {
                "slot": idx + 1,
                "key_hint": _mask_api_key(slot.api_key),
                "status": slot.status,
                "cooldown_remaining_sec": rem_cd,
                "remaining_credits": remaining,
            }
            plan_credits = data.get("planCredits")
            if plan_credits is None:
                plan_credits = data.get("plan_credits")
            if plan_credits is not None:
                entry["plan_credits"] = plan_credits
            period_start = data.get("billingPeriodStart") or data.get("billing_period_start")
            if period_start is not None:
                entry["billing_period_start"] = period_start
            period_end = data.get("billingPeriodEnd") or data.get("billing_period_end")
            if period_end is not None:
                entry["billing_period_end"] = period_end
            return entry, raw
        except Exception as exc:
            rem_cd = max(0, int(slot.cooldown_until - now)) if slot.cooldown_until > now else 0
            return {
                "slot": idx + 1,
                "key_hint": _mask_api_key(slot.api_key),
                "status": slot.status,
                "cooldown_remaining_sec": rem_cd,
                "error": format_http_error("Firecrawl v2", exc),
            }, None

    prev_active = _firecrawl_pool.active_index
    probed = await asyncio.gather(*(_probe_slot(i) for i in range(len(slots))))
    if 0 <= prev_active < len(slots) and slots[prev_active].status == "active":
        _firecrawl_pool.active_index = prev_active
    else:
        for offset in range(len(slots)):
            cand = (prev_active + offset) % len(slots)
            if slots[cand].status == "active":
                _firecrawl_pool.active_index = cand
                break
    _firecrawl_pool.save_state()

    entries: list[dict[str, Any]] = []
    raw_responses: list[dict[str, Any] | None] = []
    total_remaining: int | float = 0
    any_succeeded = False

    for idx, (entry, raw) in enumerate(probed):
        entry["is_active"] = idx == _firecrawl_pool.active_index
        entries.append(entry)
        raw_responses.append(raw)
        if raw is not None:
            any_succeeded = True
            rem = entry.get("remaining_credits")
            if isinstance(rem, (int, float)) and not isinstance(rem, bool):
                total_remaining += max(0, rem)

    return entries, raw_responses, total_remaining, any_succeeded


async def _get_cached_firecrawl_pool_status(refresh: bool = False) -> dict[str, Any]:
    global _fc_quota_cache
    now_mono = time.monotonic()
    if not refresh and _fc_quota_cache is not None:
        cached_at, cached_payload = _fc_quota_cache
        if (now_mono - cached_at) < 300.0:
            return cached_payload

    slots = _firecrawl_pool.sync()
    if not slots:
        return {
            "configured": False,
            "active_slot": 0,
            "total_accounts": 0,
            "total_remaining_credits": 0,
            "accounts": [],
        }

    entries, _raw, total_remaining, any_succeeded = await _probe_firecrawl_pool_state()
    payload = {
        "configured": True,
        "success": any_succeeded,
        "active_slot": _firecrawl_pool.active_index + 1,
        "total_accounts": len(slots),
        "total_remaining_credits": total_remaining,
        "accounts": entries,
    }
    _fc_quota_cache = (now_mono, payload)
    return payload


@mcp.tool(annotations={"title": "Check Web Router & Firecrawl Credit Usage", **READ_ONLY_ANNOTATIONS})
async def web_check_credit_usage() -> dict:
    """Check Keenable primary router status, remaining Firecrawl API credits, pool failover status, and server cache/routing diagnostics.
    Keywords: check credit usage quota balance keenable firecrawl routing diagnostics cache status.
    """
    global _fc_quota_cache
    slots = _firecrawl_pool.sync()
    keenable_snap = keenable_state.snapshot()
    if not slots:
        return await _attach_credit_usage(
            {
                "isError": True,
                "error": "FIRECRAWL_API_KEY / FIRECRAWL_API_KEYS is not configured.",
                "keenable": keenable_snap,
                "server_diagnostics": _build_server_diagnostics(),
            },
            tool="web_check_credit_usage",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Account credit-usage lookup is free (0 credits).",
        )

    entries, raw_responses, total_remaining, any_succeeded = await _probe_firecrawl_pool_state()
    _fc_quota_cache = (
        time.monotonic(),
        {
            "configured": True,
            "success": any_succeeded,
            "active_slot": _firecrawl_pool.active_index + 1,
            "total_accounts": len(slots),
            "total_remaining_credits": total_remaining,
            "accounts": entries,
        },
    )

    diagnostics = _build_server_diagnostics()
    if len(slots) == 1:
        if raw_responses[0] is not None:
            return await _attach_credit_usage(
                {
                    **raw_responses[0],
                    "active_slot": 1,
                    "total_accounts": 1,
                    "total_remaining_credits": total_remaining,
                    "accounts": entries,
                    "keenable": keenable_snap,
                    "server_diagnostics": diagnostics,
                },
                tool="web_check_credit_usage",
                credits_used=0,
                scope="none",
                precision="exact",
                detail="Account credit-usage lookup is free (0 credits).",
            )
        return await _attach_credit_usage(
            {
                "isError": True,
                "error": entries[0].get("error", "Failed to query Firecrawl credit usage."),
                "accounts": entries,
                "keenable": keenable_snap,
                "server_diagnostics": diagnostics,
            },
            tool="web_check_credit_usage",
            credits_used=0,
            scope="none",
            precision="exact",
            detail="Account credit-usage lookup is free (0 credits).",
        )

    out: dict[str, Any] = {
        "success": any_succeeded,
        "active_slot": _firecrawl_pool.active_index + 1,
        "total_accounts": len(slots),
        "total_remaining_credits": total_remaining,
        "accounts": entries,
        "keenable": keenable_snap,
        "server_diagnostics": diagnostics,
    }
    if not any_succeeded:
        out["isError"] = True
        out["error"] = "Failed to query credit usage for all configured Firecrawl API keys."
    return await _attach_credit_usage(
        out,
        tool="web_check_credit_usage",
        credits_used=0,
        scope="none",
        precision="exact",
        detail="Account credit-usage lookup is free (0 credits).",
    )


async def _probe_siyuan_backend() -> dict[str, Any]:
    rpc_url = os.getenv("NOTES_RPC_URL", "http://127.0.0.1:8081/mcp").strip()
    endpoint = urlsplit(rpc_url).netloc or "127.0.0.1:8081"
    token = os.getenv("NOTES_INTERNAL_TOKEN", "").strip()
    if not token:
        return {"configured": False, "ok": False, "endpoint": endpoint, "share_count": 0, "latency_ms": None}
    started = time.monotonic()
    res = await _call_siyuan_notes("list_shares", {})
    latency_ms = round((time.monotonic() - started) * 1000.0, 1)
    if res.get("isError"):
        return {
            "configured": True,
            "ok": False,
            "endpoint": endpoint,
            "share_count": 0,
            "latency_ms": latency_ms,
            "error": str(res.get("error") or "SiYuan probe failed."),
        }
    raw_shares = res.get("shares")
    shares = raw_shares if isinstance(raw_shares, list) else []
    if not shares:
        raw_items = res.get("items")
        if isinstance(raw_items, list):
            shares = raw_items
    count = len(shares)
    if count == 0 and isinstance(res.get("total_returned"), int):
        count = res["total_returned"]
    return {
        "configured": True,
        "ok": True,
        "endpoint": endpoint,
        "share_count": count,
        "latency_ms": latency_ms,
    }


@mcp.custom_route("/internal/status", methods=["GET"])
async def internal_status(request: Request) -> JSONResponse:
    refresh = is_truthy_query_param(request.query_params.get("refresh"))
    pool_task = _get_cached_firecrawl_pool_status(refresh=refresh)
    siyuan_task = _probe_siyuan_backend()
    pool_status, siyuan_status = await asyncio.gather(pool_task, siyuan_task)
    return JSONResponse(
        {
            "ok": True,
            "service": "notes_web",
            "diagnostics": _build_server_diagnostics(),
            "firecrawl_pool": pool_status,
            "keenable": keenable_state.snapshot(),
            "siyuan": siyuan_status,
        }
    )


async def _close_loop_clients(loop: asyncio.AbstractEventLoop | None = None) -> None:
    await _loop_clients.aclose(loop)


def create_http_app():
    return create_mcp_http_app(mcp, service_name="notes_web", close_clients=_close_loop_clients)


if __name__ == "__main__":
    uvicorn.run(create_http_app(), host="127.0.0.1", port=8101)
