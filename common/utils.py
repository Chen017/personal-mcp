from __future__ import annotations

import ipaddress
import re
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.tools.base import Tool
from mcp_types import ToolAnnotations

IGNORED_DIRS = {
    ".git",
    "node_modules",
    "dist",
    "build",
    ".next",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "target",
}

IGNORED_FILES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "uv.lock",
    "Cargo.lock",
}

_TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "yclid",
    "mc_cid",
    "mc_eid",
    "spm",
    "_ga",
    "_gl",
}
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_LOW_QUALITY_SCRAPE_RE = re.compile(
    r"(?:cloudflare|just a moment|attention required|checking your browser|"
    r"verify you are human|enable javascript|javascript is required|"
    r"please enable cookies|access denied|403 forbidden|captcha|"
    r"bot protection|perimeterx|ddos-guard|error 1020|ray id|"
    r"incapsula|akamai|request blocked|human verification|"
    r"login required|sign in to continue)",
    re.IGNORECASE,
)
_JS_LOADING_SHELL_RE = re.compile(r"(?:loading\.{0,3}|redirecting\.{0,3}|please wait\.{0,3})", re.IGNORECASE)


def validate_github_slug(value: str, field_name: str = "slug") -> tuple[str, str | None]:
    """Validate a single GitHub owner or repository slug to prevent path traversal."""
    cleaned = value.strip()
    if not cleaned or cleaned in {".", ".."} or not _GITHUB_SLUG_RE.match(cleaned):
        return (
            "",
            f"Invalid GitHub {field_name} '{value}': must match [A-Za-z0-9._-]+ and cannot be '.' or '..'.",
        )
    return cleaned, None


def validate_http_url(url: str, *, allow_private: bool = False) -> tuple[str, str | None]:
    """Validate an external HTTP/HTTPS URL and optionally block localhost/private IPs."""
    cleaned = url.strip()
    if not cleaned:
        return "", "url must be a non-empty string."
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        return "", f"Invalid URL '{cleaned}': {exc}"
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        return "", f"Invalid URL scheme '{parts.scheme or '(none)'}': only http and https are allowed."
    hostname = (parts.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        return "", f"Invalid URL '{cleaned}': missing hostname."
    if not allow_private:
        if hostname == "localhost" or hostname.endswith(".localhost") or hostname.endswith(".local"):
            return "", f"Blocked local/private URL host '{hostname}'."
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            ip = None
        if ip is not None and (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return "", f"Blocked private/non-routable IP URL host '{hostname}'."
    return cleaned, None


def encode_github_path(path: str) -> str:
    """Percent-encode a GitHub repo file path while keeping '/' directory separators."""
    return quote(path.strip().lstrip("/"), safe="/")


def encode_github_segment(value: str) -> str:
    """Percent-encode a single GitHub REST path segment (including '/' -> '%2F')."""
    return quote(value.strip(), safe="")


def detect_low_quality_scrape(markdown: str, *, status_code: int | None = None) -> str | None:
    """Return a quality warning if scraped markdown is empty, raw PDF, or looks like an anti-bot/JS shell."""
    if status_code in {401, 403, 429, 503}:
        return f"Upstream returned HTTP {status_code}; target may be blocking automated requests."
    stripped = (markdown or "").strip()
    if not stripped:
        return "Empty page content returned; page may require JavaScript rendering (try wait_for_ms) or be blocked."
    if stripped.startswith("%PDF-"):
        return "Raw PDF binary content detected; requires PDF parser."
    if len(stripped) < 400 and _LOW_QUALITY_SCRAPE_RE.search(stripped):
        return (
            "Scraped content looks like an anti-bot challenge, login wall, or JS placeholder; "
            "not cached locally. Try retrying with wait_for_ms=3000 or check access."
        )
    if len(stripped) < 120 and _JS_LOADING_SHELL_RE.search(stripped):
        return "Scraped content looks like an incomplete JS loading shell; requires rendered scraping."
    return None


def normalize_cache_url(url: str) -> str:
    """Normalize URL for local cache keys: strip #fragment and tracking params without altering path."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned
    if not parts.scheme or not parts.netloc:
        return cleaned
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_QUERY_KEYS)
    ]
    filtered_query.sort()
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path,
            urlencode(filtered_query, doseq=True),
            "",
        )
    )


def extract_markdown_outline(markdown: str, *, max_headings: int = 30) -> list[dict[str, int | str]]:
    """Extract Markdown ATX headings with exact character offsets while skipping fenced code blocks."""
    if not markdown or max_headings <= 0:
        return []
    headings: list[dict[str, int | str]] = []
    offset = 0
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in markdown.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        fence_match = _FENCE_RE.match(stripped)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and stripped.strip() == marker:
                in_fence = False
                fence_char = ""
                fence_len = 0
        elif not in_fence:
            heading_match = _MD_HEADING_RE.match(stripped)
            if heading_match:
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                if title:
                    if len(title) > 120:
                        title = title[:117] + "..."
                    headings.append({"level": level, "title": title, "offset": offset})
                    if len(headings) >= max_headings:
                        break
        offset += len(line)

    return headings


def truncate_text(text: str, max_chars: int = 16000, hint: str = "") -> str:
    """Truncate text to max_chars unless max_chars <= 0."""
    if not text:
        return ""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    extra = f" {hint}" if hint else ""
    return f"{text[:max_chars]}\n\n[TRUNCATED: showing {max_chars:,} of {len(text):,} chars.{extra}]"


def truncate_tail(text: str, max_chars: int = 12000) -> str:
    """Keep the trailing max_chars of text, aligning forward to a line boundary when practical."""
    if not text or max_chars <= 0 or len(text) <= max_chars:
        return text
    tail = text[-max_chars:]
    if text[len(text) - max_chars - 1] != "\n":
        nl_idx = tail.find("\n")
        if nl_idx != -1 and nl_idx <= len(tail) // 4 and nl_idx + 1 < len(tail):
            tail = tail[nl_idx + 1 :]
    return f"[TRUNCATED: showing last {len(tail):,} of {len(text):,} chars]\n{tail}"


def search_lines(
    text: str,
    keyword: str,
    *,
    start_line: int = 1,
    max_matches: int = 50,
    max_previews: int = 15,
) -> dict:
    """Search 1-based lines case-insensitively for keyword and return matching line numbers and compact previews."""
    lines = text.splitlines()
    kw_lower = keyword.lower()
    min_line = max(1, start_line)
    all_matches = [idx for idx, line in enumerate(lines, start=1) if kw_lower in line.lower()]
    first_match_line = next((ln for ln in all_matches if ln >= min_line), None)
    previews: list[str] = []
    for ln in all_matches[:max_previews]:
        snippet = lines[ln - 1].strip()
        if len(snippet) > 120:
            snippet = snippet[:117] + "..."
        previews.append(f"{ln}: {snippet}")
    return {
        "keyword": keyword,
        "matched": first_match_line is not None,
        "first_match_line": first_match_line,
        "total_matching_lines": len(all_matches),
        "matching_lines": all_matches[:max_matches],
        "match_previews": previews,
        "matches_truncated": len(all_matches) > max_matches,
    }


def slice_lines(
    text: str,
    start_line: int = 1,
    end_line: int | None = None,
    default_max_lines: int = 350,
    max_chars: int = 0,
    include_line_numbers: bool = True,
) -> dict:
    """Slice 1-based line ranges with optional line numbers prefixed and optional character cap."""
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return {
            "total_lines": 0,
            "start_line": 1,
            "end_line": 0,
            "truncated": False,
            "truncated_by_chars": False,
            "content": "",
        }
    s = max(1, start_line)
    if s > total:
        return {
            "total_lines": total,
            "start_line": s,
            "end_line": total,
            "truncated": False,
            "truncated_by_chars": False,
            "content": "",
        }
    e = min(total, end_line) if end_line is not None else min(total, s + max(1, default_max_lines) - 1)
    if e < s:
        e = s
    if max_chars <= 0:
        chunk = "\n".join(
            f"{idx}: {line}" if include_line_numbers else line for idx, line in enumerate(lines[s - 1 : e], start=s)
        )
        return {
            "total_lines": total,
            "start_line": s,
            "end_line": e,
            "truncated": e < total,
            "truncated_by_chars": False,
            "content": chunk,
        }

    parts: list[str] = []
    used = 0
    truncated_by_chars = False
    actual_end = s - 1
    for idx, line in enumerate(lines[s - 1 : e], start=s):
        formatted = f"{idx}: {line}" if include_line_numbers else line
        sep = 1 if parts else 0
        if used + sep + len(formatted) > max_chars:
            truncated_by_chars = True
            if not parts:
                keep = max(200, max_chars)
                prefix = f"{idx}: " if include_line_numbers else ""
                parts.append(f"{prefix}{line[:keep]} ... [LINE TRUNCATED: {len(line):,} chars total]")
                actual_end = idx
            else:
                actual_end = idx - 1
            break
        parts.append(formatted)
        used += sep + len(formatted)
        actual_end = idx

    return {
        "total_lines": total,
        "start_line": s,
        "end_line": actual_end,
        "truncated": truncated_by_chars or actual_end < total,
        "truncated_by_chars": truncated_by_chars,
        "content": "\n".join(parts),
    }


def is_binary_bytes(data: bytes) -> bool:
    """Heuristically detect binary payload by inspecting NUL bytes in the leading 4 KiB."""
    return b"\x00" in data[:4096]


def format_http_error(service: str, exc: Exception) -> str:
    """Convert httpx and runtime errors into readable diagnostics for LLM tool consumers."""
    if isinstance(exc, httpx.HTTPStatusError):
        resp = exc.response
        code = resp.status_code
        remaining = resp.headers.get("X-RateLimit-Remaining")
        reset = resp.headers.get("X-RateLimit-Reset")
        rate_parts = []
        if remaining is not None:
            rate_parts.append(f"rate_limit_remaining={remaining}")
        if reset is not None:
            rate_parts.append(f"reset={reset}")
        rate_hint = f" ({', '.join(rate_parts)})" if rate_parts else ""
        detail = resp.text[:400].strip()
        if code == 401:
            return f"{service} HTTP 401 Unauthorized{rate_hint}: check API key/token. {detail}".strip()
        if code == 403:
            return f"{service} HTTP 403 Forbidden{rate_hint}: permission denied or rate limit reached. {detail}".strip()
        if code == 404:
            return f"{service} HTTP 404 Not Found: target resource does not exist or is inaccessible. {detail}".strip()
        if code == 422:
            return f"{service} HTTP 422 Unprocessable Entity: {detail}".strip()
        return f"{service} HTTP {code}{rate_hint}: {detail}".strip()
    if isinstance(exc, httpx.TimeoutException):
        return f"{service} request timed out: {exc}"
    if isinstance(exc, httpx.RequestError):
        return f"{service} connection error (upstream may be restarting or unreachable): {exc}"
    return f"{service} error: {exc}"


_SYNTHETIC_READ_ONLY_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


class AnnotatedBM25SearchTransform(BM25SearchTransform):
    """BM25SearchTransform that adds explicit read-only/closed-world annotations to synthetic tools."""

    def __init__(
        self,
        *,
        search_annotations: dict[str, Any] | None = None,
        call_annotations: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._search_annotations = ToolAnnotations(**(search_annotations or _SYNTHETIC_READ_ONLY_ANNOTATIONS))
        self._call_annotations = ToolAnnotations(**(call_annotations or _SYNTHETIC_READ_ONLY_ANNOTATIONS))

    def _make_search_tool(self) -> Tool:
        tool = super()._make_search_tool()
        return tool.model_copy(update={"annotations": self._search_annotations})

    def _make_call_tool(self) -> Tool:
        tool = super()._make_call_tool()
        return tool.model_copy(update={"annotations": self._call_annotations})
