from __future__ import annotations

import re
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

DEFAULT_FIRECRAWL_UNSUPPORTED_DOMAINS: tuple[str, ...] = ("reddit.com",)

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
    return any(val.strip().lower().endswith(".pdf") for _, val in parse_qsl(parts.query, keep_blank_values=True))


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
    return bool(body_prefix.lstrip().startswith(b"%PDF-"))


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


_SITE_CONSTRAINT_RE = re.compile(r'(?<![\w\-./])site:([^\s"\')]+)', re.IGNORECASE)
_QUERY_TOKEN_RE = re.compile(
    r"""
    (?P<neg_paren>-\()
    | (?P<neg>-)?(?:"(?P<dq>[^"]*)"|“(?P<sq>[^”]*)”)
    | (?P<or>\|\|?|\bOR\b)
    | (?P<paren>[()])
    | (?P<word>[^\s()"“”|]+)
    """,
    re.VERBOSE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_LONG_QUOTE_FALLBACK_MAX_CHARS = 24


def _normalize_match_text(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip().casefold()


def _format_phrase_group(group: list[str]) -> str:
    if len(group) == 1:
        return f'"{group[0]}"'
    return "(" + " OR ".join(f'"{p}"' for p in group) + ")"


def parse_search_query_phrase_groups(query: str) -> tuple[list[str], list[list[str]]]:
    """Extract positive site: constraints and quoted phrase AND/OR groups from a search query.

    Returns (site_constraints, quoted_phrase_groups) where the outer list is conjunctive (AND)
    and each inner list is disjunctive (OR).
    """
    site_constraints: list[str] = []
    seen_sites: set[str] = set()
    for match in _SITE_CONSTRAINT_RE.finditer(query):
        raw_site = match.group(1).strip().rstrip(".,;)")
        norm_site = raw_site.lower()
        if raw_site and norm_site not in seen_sites:
            seen_sites.add(norm_site)
            site_constraints.append(raw_site)

    groups: list[list[str]] = []
    pending_or = False
    last_was_quote = False
    neg_paren_depth = 0

    for match in _QUERY_TOKEN_RE.finditer(query):
        if match.group("neg_paren") is not None:
            neg_paren_depth += 1
            pending_or = False
            last_was_quote = False
        elif neg_paren_depth > 0:
            if match.group("paren") == "(":
                neg_paren_depth += 1
            elif match.group("paren") == ")":
                neg_paren_depth -= 1
            pending_or = False
            last_was_quote = False
        elif match.group("dq") is not None or match.group("sq") is not None:
            if match.group("neg"):
                pending_or = False
                last_was_quote = False
                continue
            raw_quote = (match.group("dq") or match.group("sq") or "").strip()
            norm_quote = _normalize_match_text(raw_quote)
            if not norm_quote:
                pending_or = False
                last_was_quote = False
                continue
            if pending_or and groups:
                existing_norms = {_normalize_match_text(p) for p in groups[-1]}
                if norm_quote not in existing_norms:
                    groups[-1].append(raw_quote)
            else:
                groups.append([raw_quote])
            pending_or = False
            last_was_quote = True
        elif match.group("or") is not None:
            pending_or = last_was_quote
            last_was_quote = False
        elif match.group("paren") is not None:
            if match.group("paren") == "(":
                # Keep pending_or intact so `"a" OR ("b" OR "c")` merges; reset last_was_quote.
                last_was_quote = False
            else:
                # Preserve last_was_quote so `("a" OR "b") OR "c"` merges while `("a" OR "b") "c"` does not.
                pending_or = False
        else:
            pending_or = False
            last_was_quote = False

    deduped_groups: list[list[str]] = []
    seen_groups: set[frozenset[str]] = set()
    for grp in groups:
        key = frozenset(_normalize_match_text(p) for p in grp)
        if key not in seen_groups:
            seen_groups.add(key)
            deduped_groups.append(grp)

    return site_constraints, deduped_groups


def parse_search_query_constraints(query: str) -> tuple[list[str], list[str]]:
    """Extract positive site: constraints and flattened exact quoted phrases from a web search query."""
    site_constraints, phrase_groups = parse_search_query_phrase_groups(query)
    quoted_phrases: list[str] = []
    seen_quotes: set[str] = set()
    for group in phrase_groups:
        for raw_quote in group:
            norm_quote = _normalize_match_text(raw_quote)
            if norm_quote and norm_quote not in seen_quotes:
                seen_quotes.add(norm_quote)
                quoted_phrases.append(raw_quote)
    return site_constraints, quoted_phrases


def _url_matches_site_constraint(url: str, raw_site: str) -> bool:
    """Return True when url falls under the host (and optional path prefix) of a site: constraint."""
    site_candidate = raw_site.strip()
    if not site_candidate:
        return False
    if "://" not in site_candidate:
        site_candidate = f"https://{site_candidate}"
    try:
        site_parts = urlsplit(site_candidate)
        url_parts = urlsplit(url.strip())
    except ValueError:
        return False

    target_host = (site_parts.hostname or "").strip().rstrip(".").lower()
    url_host = (url_parts.hostname or "").strip().rstrip(".").lower()
    if not target_host or not url_host:
        return False
    if url_host != target_host and not url_host.endswith(f".{target_host}"):
        return False

    target_path = (site_parts.path or "").rstrip("/").lower()
    if not target_path:
        return True
    url_path = (url_parts.path or "").rstrip("/").lower()
    return url_path == target_path or url_path.startswith(f"{target_path}/")


def inspect_keenable_search_results(
    query: str,
    results: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Validate Keenable search results against empty hits, site: filters, and quoted phrases.

    Returns (fallback_reason, constraint_warning). When fallback_reason is non-None,
    provider="auto" should escalate to Firecrawl without putting Keenable into cooldown.
    """
    if not results:
        return "Keenable search returned 0 results.", None

    site_constraints, phrase_groups = parse_search_query_phrase_groups(query)

    if site_constraints:
        site_matched = sum(
            1
            for item in results
            if isinstance(item, dict)
            and any(_url_matches_site_constraint(str(item.get("url") or ""), site) for site in site_constraints)
        )
        if site_matched == 0:
            sites_label = ", ".join(site_constraints)
            return (
                f"Keenable search ignored site: constraint ({sites_label}); 0/{len(results)} results matched.",
                None,
            )

    if phrase_groups:
        haystacks = [
            _normalize_match_text(f"{item.get('title') or ''} {item.get('snippet') or ''} {item.get('url') or ''}")
            for item in results
            if isinstance(item, dict)
        ]
        matched_by_phrase: dict[str, bool] = {}
        for group in phrase_groups:
            for phrase in group:
                norm_phrase = _normalize_match_text(phrase)
                if norm_phrase not in matched_by_phrase:
                    matched_by_phrase[norm_phrase] = any(norm_phrase in hay for hay in haystacks)

        if not any(matched_by_phrase.values()):
            flat_quotes: list[str] = []
            seen_flat: set[str] = set()
            for group in phrase_groups:
                for p in group:
                    np = _normalize_match_text(p)
                    if np not in seen_flat:
                        seen_flat.add(np)
                        flat_quotes.append(p)
            quotes_label = ", ".join(f'"{p}"' for p in flat_quotes)
            return (
                f"Keenable search ignored quoted phrase constraint ({quotes_label}); 0/{len(results)} results matched.",
                None,
            )

        missing_groups = [
            group for group in phrase_groups if not any(matched_by_phrase[_normalize_match_text(p)] for p in group)
        ]
        missing_short_groups = [
            group for group in missing_groups if any(len(p) <= _LONG_QUOTE_FALLBACK_MAX_CHARS for p in group)
        ]
        if missing_short_groups:
            missing_label = ", ".join(_format_phrase_group(g) for g in missing_short_groups)
            return (
                f"Keenable search missed required quoted phrase ({missing_label}); 0/{len(results)} results matched.",
                None,
            )

        if missing_groups:
            missing_label = ", ".join(_format_phrase_group(g) for g in missing_groups)
            return (
                None,
                f"Keenable snippets did not visibly include long quoted phrase ({missing_label}); "
                "verify or rerun with provider='firecrawl' if strict exact matching is needed.",
            )

    return None, None
