from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

import httpx

from common.utils import validate_http_url

_DYNAMIC_PDF_HINTS = (
    "download",
    "attachment",
    "getfile",
    "viewdoc",
    "document",
    "export",
    "file",
    ".php",
    ".aspx",
    ".jsp",
    "pdf",
)
_NON_PDF_EXTENSIONS = (".html", ".htm", ".md", ".txt", ".json", ".xml", ".png", ".jpg", ".jpeg", ".webp", ".svg")

DEFAULT_FIRECRAWL_EXCLUDE_TAGS: tuple[str, ...] = (
    "nav",
    "aside",
    "footer",
    "[role='navigation']",
    "[role='complementary']",
)

_REDDIT_ALT_HOSTS = {"old.reddit.com", "np.reddit.com", "m.reddit.com"}

_FIRECRAWL_UNSUPPORTED_MARKERS = (
    "do not support this site",
    "does not support this site",
    "website is not supported",
    "site is not supported",
    "not currently supported",
)


def rewrite_alternate_scrape_url(url: str) -> str | None:
    """Rewrite known incompatible subdomain aliases (e.g. old.reddit.com) to their canonical host."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    hostname = (parts.hostname or "").strip().rstrip(".").lower()
    if hostname not in _REDDIT_ALT_HOSTS:
        return None
    port_suffix = f":{parts.port}" if parts.port is not None else ""
    return urlunsplit((parts.scheme, f"www.reddit.com{port_suffix}", parts.path, parts.query, parts.fragment))


def normalize_domain_key(url: str) -> str:
    """Extract a normalized domain key for per-domain routing caches and unsupported-site checks."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    hostname = (parts.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        return ""
    if hostname == "reddit.com" or hostname.endswith(".reddit.com"):
        return "reddit.com"
    if hostname.startswith("www."):
        return hostname[4:]
    return hostname


def is_firecrawl_unsupported_error(error_text: str) -> bool:
    """Return True when a Firecrawl HTTP 403 error indicates the target site is unsupported."""
    lower = (error_text or "").lower()
    if "403" not in lower:
        return False
    return any(marker in lower for marker in _FIRECRAWL_UNSUPPORTED_MARKERS)


def url_looks_like_pdf(url: str) -> bool:
    """Return True when the URL path or a query parameter value clearly ends with .pdf."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.path.lower().endswith(".pdf"):
        return True
    for _, val in parse_qsl(parts.query, keep_blank_values=True):
        if val.strip().lower().endswith(".pdf"):
            return True
    return False


def url_may_be_dynamic_pdf(url: str) -> bool:
    """Return True when a non-.pdf URL shows dynamic file/download patterns worth probing."""
    if url_looks_like_pdf(url):
        return True
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    path_lower = parts.path.lower()
    if any(path_lower.endswith(ext) for ext in _NON_PDF_EXTENSIONS):
        return False
    combined = f"{path_lower}?{parts.query.lower()}"
    return any(hint in combined for hint in _DYNAMIC_PDF_HINTS)


def response_looks_like_pdf(headers: httpx.Headers, body_prefix: bytes = b"") -> bool:
    """Inspect HTTP response headers or leading bytes for PDF signatures."""
    ctype = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype in {"application/pdf", "application/x-pdf"}:
        return True
    cdisp = (headers.get("content-disposition") or "").lower()
    if ".pdf" in cdisp:
        return True
    if body_prefix.lstrip().startswith(b"%PDF-"):
        return True
    return False


async def probe_remote_pdf(
    url: str,
    *,
    client: httpx.AsyncClient,
    allow_private: bool = False,
    max_redirects: int = 5,
) -> dict[str, Any]:
    """Probe whether a URL resolves to a PDF while validating every redirect hop against SSRF."""
    current_url, err = validate_http_url(url, allow_private=allow_private)
    if err:
        return {
            "is_pdf": False,
            "final_url": url,
            "reason": "ssrf_blocked",
            "ssrf_error": err,
            "status_code": None,
        }

    hops = 0
    while True:
        try:
            resp = await client.request("HEAD", current_url, follow_redirects=False)
        except Exception:
            return {
                "is_pdf": False,
                "final_url": current_url,
                "reason": "probe_failed",
                "ssrf_error": None,
                "status_code": None,
            }

        if resp.status_code in {301, 302, 303, 307, 308}:
            location = (resp.headers.get("location") or "").strip()
            if not location or hops >= max_redirects:
                return {
                    "is_pdf": False,
                    "final_url": current_url,
                    "reason": "redirect_limit",
                    "ssrf_error": None,
                    "status_code": resp.status_code,
                }
            next_raw = urljoin(current_url, location)
            next_url, hop_err = validate_http_url(next_raw, allow_private=allow_private)
            if hop_err:
                return {
                    "is_pdf": False,
                    "final_url": next_raw,
                    "reason": "ssrf_blocked",
                    "ssrf_error": hop_err,
                    "status_code": resp.status_code,
                }
            current_url = next_url
            hops += 1
            continue

        if response_looks_like_pdf(resp.headers):
            return {
                "is_pdf": True,
                "final_url": current_url,
                "reason": "head_headers",
                "ssrf_error": None,
                "status_code": resp.status_code,
            }

        ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        need_range_get = resp.status_code in {405, 501} or ctype in {"", "application/octet-stream"}
        if not need_range_get:
            return {
                "is_pdf": False,
                "final_url": current_url,
                "reason": "head_not_pdf",
                "ssrf_error": None,
                "status_code": resp.status_code,
            }
        break

    try:
        async with client.stream(
            "GET",
            current_url,
            headers={"Range": "bytes=0-15"},
            follow_redirects=False,
        ) as get_resp:
            if get_resp.status_code in {301, 302, 303, 307, 308}:
                location = (get_resp.headers.get("location") or "").strip()
                if location:
                    next_raw = urljoin(current_url, location)
                    _, hop_err = validate_http_url(next_raw, allow_private=allow_private)
                    if hop_err:
                        return {
                            "is_pdf": False,
                            "final_url": next_raw,
                            "reason": "ssrf_blocked",
                            "ssrf_error": hop_err,
                            "status_code": get_resp.status_code,
                        }
                return {
                    "is_pdf": False,
                    "final_url": current_url,
                    "reason": "get_redirect",
                    "ssrf_error": None,
                    "status_code": get_resp.status_code,
                }

            prefix = b""
            async for chunk in get_resp.aiter_bytes():
                prefix += chunk
                if len(prefix) >= 16:
                    break
            prefix = prefix[:16]
            is_pdf = response_looks_like_pdf(get_resp.headers, prefix)
            return {
                "is_pdf": is_pdf,
                "final_url": current_url,
                "reason": "range_magic_or_headers" if is_pdf else "get_not_pdf",
                "ssrf_error": None,
                "status_code": get_resp.status_code,
            }
    except Exception:
        return {
            "is_pdf": False,
            "final_url": current_url,
            "reason": "probe_failed",
            "ssrf_error": None,
            "status_code": None,
        }
