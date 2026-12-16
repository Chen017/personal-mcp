from __future__ import annotations

import ast
import asyncio
import base64
import difflib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import time
import tomllib
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote
from weakref import WeakKeyDictionary

import httpx
import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.server.transforms.search.base import serialize_tools_for_output_markdown
from pydantic import Field
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from common.guard import MCPTelemetryMiddleware
from common.utils import (
    IGNORED_DIRS,
    IGNORED_FILES,
    AnnotatedBM25SearchTransform,
    encode_github_path,
    encode_github_segment,
    format_http_error,
    is_binary_bytes,
    search_lines,
    slice_lines,
    truncate_tail,
    truncate_text,
    validate_github_slug,
)

try:
    import yaml as _pyyaml
except ImportError:  # pragma: no cover
    _pyyaml = None

load_dotenv()

READ_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
WRITE_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}

LARGE_FILE_BLOCK_BYTES = 50_000
LARGE_FILE_SHRINK_BYTES = 20_000
LARGE_FILE_SHRINK_LINES = 400
LARGE_FILE_SHRINK_RATIO = 0.6
_TRUNCATION_SENTINEL_RE = re.compile(
    r"(?i)(?://|#|/\*)\s*\.\.\.\s*(?:rest of|existing|unchanged|omitted|remaining|truncated)"
)
_LINE_PREFIX_RE = re.compile(r"(?m)^\d+:\s")
_SINGLE_LINE_PREFIX_RE = re.compile(r"^(\d+): (.*)$")
_GH_SCOPE_QUALIFIER_RE = re.compile(
    r"(?:^|\s)-?(?:author|assignee|involves|mentions|commenter|reviewed-by|review-requested|user|org|repo):",
    re.IGNORECASE,
)
_GH_KIND_QUALIFIER_RE = re.compile(
    r"(?:^|\s)-?(?:is:(?:pr|pull-request|issue)|type:(?:pr|issue))(?=\s|$)",
    re.IGNORECASE,
)
_JSONC_FILENAMES = {
    "tsconfig.json",
    "jsconfig.json",
    ".eslintrc.json",
    "devcontainer.json",
    "cspell.json",
    "biome.json",
}
_SEARCH_BINARY_EXTS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".bmp",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".tgz",
    ".bz2",
    ".xz",
    ".7z",
    ".rar",
    ".ttf",
    ".otf",
    ".woff",
    ".woff2",
    ".eot",
    ".mp3",
    ".mp4",
    ".wav",
    ".avi",
    ".mov",
    ".wasm",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".bin",
    ".pyc",
    ".pyo",
    ".class",
    ".o",
    ".a",
    ".db",
    ".sqlite",
    ".sqlite3",
}
_SEARCH_MAX_TARBALL_BYTES = 25 * 1024 * 1024
_SEARCH_MAX_FILE_BYTES = 256 * 1024
_SEARCH_API_FALLBACK_MAX_FILES = 60
_CI_MAX_WAIT_SECONDS = 45
_CI_STARTUP_GRACE_SECONDS = 12.0
_CI_POLL_INTERVALS: tuple[float, ...] = (3.0, 4.0, 5.0)

PINNED_TOOLS = [
    "gh_list_repos",
    "gh_get_repo_tree",
    "gh_get_file_contents",
    "gh_search_code",
    "gh_fetch_directory_bundle",
    "gh_check_ci",
    "gh_create_or_update_file",
    "gh_patch_files",
    "gh_create_pull_request",
    "gh_create_branch",
    "gh_push_multiple_files",
    "gh_create_issue",
    "gh_comment_issue_or_pr",
]


def _default_owner() -> str:
    val = os.getenv("GITHUB_DEFAULT_OWNER", "").strip()
    if val in {"your-github-username", "your_username"}:
        return ""
    return val


def _allowed_write_owners() -> set[str]:
    raw = os.getenv("GITHUB_ALLOWED_WRITE_OWNERS", "").strip()
    if raw:
        return {
            x.strip().lower()
            for x in raw.split(",")
            if x.strip() and x.strip() not in {"your-github-username", "your_username"}
        }
    default_owner = _default_owner()
    return {default_owner.lower()} if default_owner else set()


def _default_file_lines() -> int:
    return int(os.getenv("DEFAULT_FILE_LINES", "350"))


def _default_file_chars() -> int:
    return max(2000, int(os.getenv("DEFAULT_FILE_CHARS", "32000")))


def _default_diff_chars() -> int:
    return int(os.getenv("DEFAULT_DIFF_CHARS", "15000"))


def _build_server_instructions() -> str:
    owner_label = _default_owner() or "the configured account"
    return f"""
GitHub MCP server (default account: {owner_label}; GitHub 公共仓库 / 我的仓库 / 源码、Issue、PR、Actions 与代码修改):
Pinned tools: `gh_list_repos`, `gh_get_repo_tree`, `gh_get_file_contents` (`find_keyword`, `include_line_numbers=False`), `gh_fetch_directory_bundle`, `gh_search_code` (`ref=...` for non-default branches), `gh_check_ci` (`wait_seconds=...`), and write tools (`gh_create_branch`, `gh_create_or_update_file`, `gh_patch_files`, `gh_push_multiple_files`, `gh_create_issue`, `gh_create_pull_request`, `gh_comment_issue_or_pr`).

Write rules: Prefer feature branches + PRs. Confirm only before pushing to main/default branches, deleting files (`delete_paths`), or deleting branches; feature-branch edits, branches, PRs, issues, and comments run directly (syntax pre-checked, serialized per branch). Prefer `gh_patch_files` for partial edits (no `N: ` prefixes) and `gh_push_multiple_files` for multi-file atomic commits. After any non-dry-run write, append a one-line receipt from `change_receipt` (`summary_line`, `html_url`/`new_pr_url`/`compare_url`) and note any `rate_limit_warning`.

Hidden tools (pass ENGLISH keywords to `search_tools`, then `call_tool`):
- Inspect: `gh_get_repo_info`, `gh_list_branches`, `gh_list_commits`, `gh_get_commit_diff`, `gh_compare_commits`, `gh_list_issues`, `gh_get_issue`, `gh_list_pull_requests`, `gh_get_pull_request_detail`, `gh_search_my_issues_and_prs`, `gh_list_releases`, `gh_list_workflow_runs`, `gh_get_workflow_run_jobs`.
- Archive & cleanup: `gh_get_archive_download_url`, `gh_delete_branch`, `gh_update_issue`, `gh_update_pull_request`.
""".strip()


SERVER_INSTRUCTIONS = _build_server_instructions()

mcp = FastMCP(
    name="GitHub",
    instructions=SERVER_INSTRUCTIONS,
    transforms=[
        AnnotatedBM25SearchTransform(
            max_results=10,
            always_visible=PINNED_TOOLS,
            search_tool_name="search_tools",
            call_tool_name="call_tool",
            search_result_serializer=serialize_tools_for_output_markdown,
        )
    ],
)

_loop_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[str, httpx.AsyncClient]] = WeakKeyDictionary()
_branch_write_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str, str], asyncio.Lock]] = (
    WeakKeyDictionary()
)
_test_transport: httpx.AsyncBaseTransport | None = None
_last_rate_limit_by_resource: dict[str, dict[str, int | str | None]] = {}
_request_rate_limit: ContextVar[dict[str, int | str | None] | None] = ContextVar(
    "_request_rate_limit",
    default=None,
)
_SERVER_START_MONO = time.monotonic()
_cached_git_sha: str | None = None
_gh_rate_limit_cache: tuple[float, dict[str, dict[str, int | str | None]]] | None = None


def _get_git_short_sha() -> str:
    global _cached_git_sha
    if _cached_git_sha is not None:
        return _cached_git_sha
    repo_root = Path(__file__).resolve().parents[1]
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            text=True,
            timeout=1.0,
            stderr=subprocess.DEVNULL,
        ).strip()
        _cached_git_sha = out or "unknown"
    except Exception:
        _cached_git_sha = "unknown"
    return _cached_git_sha


def set_test_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Test hook to inject an httpx mock transport."""
    global _test_transport, _gh_rate_limit_cache
    _test_transport = transport
    _gh_rate_limit_cache = None
    _loop_clients.clear()
    _branch_write_locks.clear()
    _last_rate_limit_by_resource.clear()
    _request_rate_limit.set(None)


def _gh_rate_limit_warn_threshold() -> int:
    return max(0, int(os.getenv("GITHUB_RATE_LIMIT_WARN_THRESHOLD", "100")))


def _effective_rate_limit_threshold(limit: int | None) -> int:
    """Scale warning threshold to the API bucket size (e.g. 100/5000 for core, <=6/30 for search)."""
    thresh = _gh_rate_limit_warn_threshold()
    if thresh <= 0:
        return 0
    if limit is not None and limit > 0:
        return min(thresh, max(1, limit // 5))
    return thresh


def _validate_owner_repo(owner: str, repo: str) -> tuple[str, str, str | None]:
    clean_owner, owner_err = validate_github_slug(owner, "owner")
    if owner_err:
        return "", "", owner_err
    clean_repo, repo_err = validate_github_slug(repo, "repo")
    if repo_err:
        return "", "", repo_err
    return clean_owner, clean_repo, None


def _repo_api(owner: str, repo: str) -> str:
    return f"/repos/{encode_github_segment(owner)}/{encode_github_segment(repo)}"


def _validate_ref_name(ref: str, field_name: str = "branch") -> tuple[str, str | None]:
    clean = ref.strip()
    if not clean:
        return "", f"Invalid {field_name}: must not be empty."
    if clean.startswith("/") or clean.endswith("/") or "//" in clean:
        return "", f"Invalid {field_name} '{ref}': invalid slash placement."
    if (
        ".." in clean.split("/")
        or any(ch in clean for ch in ("?", "#", "\\", "\x00"))
        or any(c.isspace() for c in clean)
    ):
        return "", f"Invalid {field_name} '{ref}': contains disallowed characters."
    return clean, None


def _encode_ref_path(ref: str) -> str:
    return quote(ref.strip(), safe="/")


def _record_rate_limit_headers(resp: httpx.Response) -> None:
    rem = resp.headers.get("X-RateLimit-Remaining")
    lim = resp.headers.get("X-RateLimit-Limit")
    rst = resp.headers.get("X-RateLimit-Reset")
    if rem is None:
        return
    raw_res = (resp.headers.get("X-RateLimit-Resource") or "").strip().lower()
    if not raw_res:
        is_search = resp.request is not None and resp.request.url.path.startswith("/search/")
        raw_res = "search" if is_search else "core"
    try:
        snap: dict[str, int | str | None] = {
            "remaining": int(rem),
            "limit": int(lim) if lim is not None else None,
            "reset": int(rst) if rst is not None else None,
            "resource": raw_res,
        }
        _request_rate_limit.set(snap)
        _last_rate_limit_by_resource[raw_res] = snap
    except ValueError:
        pass


def _with_rate_limit_warning(out: dict, *, resource: str = "core") -> dict:
    snap = _request_rate_limit.get()
    if snap is None or snap.get("resource") != resource:
        snap = _last_rate_limit_by_resource.get(resource)
    if not snap:
        return out
    rem = snap.get("remaining")
    lim = snap.get("limit")
    eff_thresh = _effective_rate_limit_threshold(lim if isinstance(lim, int) else None)
    if isinstance(rem, int) and eff_thresh > 0 and rem <= eff_thresh:
        rst = snap.get("reset")
        cap = f"/{lim}" if lim is not None else ""
        rst_part = f", reset={rst}" if rst is not None else ""
        bucket = str(snap.get("resource") or resource or "core")
        bucket_part = f" ({bucket})" if bucket != "core" else ""
        res = dict(out)
        res["rate_limit_warning"] = f"GitHub API{bucket_part} rate limit low: {rem}{cap} remaining{rst_part}."
        return res
    return out


def _get_gh_client() -> tuple[httpx.AsyncClient | None, str | None]:
    pat = os.getenv("GITHUB_PAT", "").strip()
    base_url = os.getenv("GITHUB_API_BASE_URL", "https://api.github.com").strip().rstrip("/")
    if not pat:
        return None, "GITHUB_PAT is not configured."
    loop = asyncio.get_running_loop()
    cache_key = f"{base_url}|{pat}|{id(_test_transport)}"
    cached = _loop_clients.get(loop)
    if cached and cached[0] == cache_key and not cached[1].is_closed:
        return cached[1], None
    if cached and not cached[1].is_closed:
        old_client = cached[1]
        try:
            loop.create_task(old_client.aclose())
        except RuntimeError:
            pass
    client = httpx.AsyncClient(
        base_url=base_url,
        headers={
            "Authorization": f"Bearer {pat}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "personal-fastmcp-github/1.0",
        },
        timeout=30.0,
        transport=_test_transport,
    )
    _loop_clients[loop] = (cache_key, client)
    return client, None


def _check_write_allowed(owner: str) -> str | None:
    allowed = _allowed_write_owners()
    if not allowed:
        return (
            "Write blocked: configure GITHUB_ALLOWED_WRITE_OWNERS (or GITHUB_DEFAULT_OWNER) "
            "in .env before performing mutating operations."
        )
    if owner.lower() not in allowed:
        return f"Write blocked: owner '{owner}' is not in GITHUB_ALLOWED_WRITE_OWNERS ({sorted(allowed)})."
    return None


_GH_RETRY_BASE_DELAY = 0.4
_GH_RETRY_MAX_WAIT = 5.0
_GH_RETRY_MAX_ATTEMPTS = 2
_GH_RETRY_STATUS_CODES = {502, 503, 504}


def _gh_retry_delay_for_response(resp: httpx.Response, attempt: int) -> float | None:
    code = resp.status_code
    if code in _GH_RETRY_STATUS_CODES:
        return min(_GH_RETRY_MAX_WAIT, _GH_RETRY_BASE_DELAY * (3**attempt))
    if code in {403, 429}:
        raw = (resp.headers.get("Retry-After") or "").strip()
        if raw:
            try:
                sec = float(raw)
                if 0 < sec <= _GH_RETRY_MAX_WAIT:
                    return sec
            except ValueError:
                return None
    return None


async def _gh_send_with_retry(method: str, path: str, **kwargs) -> httpx.Response:
    client, err = _get_gh_client()
    if err or client is None:
        raise RuntimeError(err or "GitHub client unavailable.")
    is_read_only = method.upper() == "GET"
    max_retries = _GH_RETRY_MAX_ATTEMPTS if is_read_only else 0
    for attempt in range(max_retries + 1):
        try:
            resp = await client.request(method, path, **kwargs)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError):
            if attempt >= max_retries:
                raise
            delay = min(_GH_RETRY_MAX_WAIT, _GH_RETRY_BASE_DELAY * (3**attempt))
            if delay > 0:
                await asyncio.sleep(delay)
            continue
        _record_rate_limit_headers(resp)
        if is_read_only and attempt < max_retries:
            delay = _gh_retry_delay_for_response(resp, attempt)
            if delay is not None:
                if delay > 0:
                    await asyncio.sleep(delay)
                continue
        resp.raise_for_status()
        return resp
    raise RuntimeError("GitHub request retry loop exhausted.")


async def _gh_request(method: str, path: str, **kwargs) -> Any:
    resp = await _gh_send_with_retry(method, path, **kwargs)
    return resp.json() if resp.content else {}


async def _gh_raw_bytes(path: str, params: dict | None = None) -> bytes:
    resp = await _gh_send_with_retry(
        "GET",
        path,
        params=params,
        headers={"Accept": "application/vnd.github.raw+json"},
    )
    return resp.content


def _get_branch_write_lock(owner: str, repo: str, branch: str) -> asyncio.Lock:
    """Return a per-(owner, repo, branch) asyncio.Lock bound to the current event loop."""
    loop = asyncio.get_running_loop()
    loop_locks = _branch_write_locks.get(loop)
    if loop_locks is None:
        loop_locks = {}
        _branch_write_locks[loop] = loop_locks
    key = (owner.lower(), repo.lower(), branch)
    lock = loop_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        loop_locks[key] = lock
    return lock


def _preview_tail_item(val: str, max_len: int = 60) -> str:
    compact = val.replace("\r", "\\r").replace("\n", "\\n")
    if len(compact) > max_len:
        return compact[: max_len - 3] + "..."
    return compact


def _format_array_length_mismatch(arrays: list[tuple[str, list[str]]]) -> dict[str, Any]:
    lengths = {name: len(arr) for name, arr in arrays}
    last_items = {name: (_preview_tail_item(arr[-1]) if arr else "<empty>") for name, arr in arrays}
    len_parts = ", ".join(f"{name}={n}" for name, n in lengths.items())
    tail_parts = ", ".join(f"{name}[-1]={v!r}" for name, v in last_items.items())
    return {
        "isError": True,
        "error": (
            f"Parallel list length mismatch ({len_parts}); all lists must have equal length. Last items: {tail_parts}."
        ),
        "array_lengths": lengths,
        "last_items": last_items,
    }


def _try_strip_line_number_prefixes(target_old: str, target_new: str, buf: str) -> tuple[str, str, bool]:
    """Safely auto-strip display-only 'N: ' prefixes copied from gh_get_file_contents when uniquely verified."""
    old_lines = target_old.splitlines(keepends=True)
    if not old_lines:
        return target_old, target_new, False
    parsed_nums: list[int] = []
    stripped_old_parts: list[str] = []
    for raw_ln in old_lines:
        if raw_ln in {"\n", "\r\n", ""}:
            stripped_old_parts.append(raw_ln)
            continue
        eol = "\r\n" if raw_ln.endswith("\r\n") else ("\n" if raw_ln.endswith("\n") else "")
        body = raw_ln[: -len(eol)] if eol else raw_ln
        m = _SINGLE_LINE_PREFIX_RE.match(body)
        if not m:
            return target_old, target_new, False
        parsed_nums.append(int(m.group(1)))
        stripped_old_parts.append(m.group(2) + eol)
    if len(parsed_nums) < 2:
        return target_old, target_new, False
    if not all(b == a + 1 for a, b in zip(parsed_nums, parsed_nums[1:], strict=False)):
        return target_old, target_new, False
    stripped_old = "".join(stripped_old_parts)
    if not stripped_old or buf.count(stripped_old) != 1:
        return target_old, target_new, False

    stripped_new = target_new
    if target_new:
        new_lines = target_new.splitlines(keepends=True)
        new_parts: list[str] = []
        all_new_numbered = True
        saw_new_num = False
        for raw_ln in new_lines:
            if raw_ln in {"\n", "\r\n", ""}:
                new_parts.append(raw_ln)
                continue
            eol = "\r\n" if raw_ln.endswith("\r\n") else ("\n" if raw_ln.endswith("\n") else "")
            body = raw_ln[: -len(eol)] if eol else raw_ln
            m = _SINGLE_LINE_PREFIX_RE.match(body)
            if not m:
                all_new_numbered = False
                break
            saw_new_num = True
            new_parts.append(m.group(2) + eol)
        if all_new_numbered and saw_new_num:
            stripped_new = "".join(new_parts)
    return stripped_old, stripped_new, True


def _is_jsonc_path(clean_path: str) -> bool:
    norm = clean_path.replace("\\", "/").lower()
    parts = norm.split("/")
    if ".vscode" in parts:
        return True
    base = parts[-1]
    if base in _JSONC_FILENAMES:
        return True
    return (base.startswith("tsconfig.") or base.startswith("jsconfig.")) and base.endswith(".json")


def _extract_error_line_snippet(text: str, lineno: int | None) -> str:
    if lineno is None or lineno < 1:
        return ""
    lines = text.splitlines()
    if lineno <= len(lines):
        snippet = lines[lineno - 1].strip()
        return snippet[:160] + ("..." if len(snippet) > 160 else "")
    return ""


async def _check_file_syntax(clean_path: str, text: str) -> dict[str, Any] | None:
    """Run zero-heavy-dependency syntax pre-checks for .py, .json, .toml, .yml/.yaml, and .sh files."""
    lower = clean_path.lower()
    if lower.endswith(".py"):
        try:
            ast.parse(text, filename=clean_path)
        except SyntaxError as exc:
            return {
                "path": clean_path,
                "language": "python",
                "line": exc.lineno,
                "column": exc.offset,
                "message": exc.msg or str(exc),
                "snippet": _extract_error_line_snippet(text, exc.lineno),
            }
        return None

    if lower.endswith(".json") and not _is_jsonc_path(clean_path):
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            return {
                "path": clean_path,
                "language": "json",
                "line": exc.lineno,
                "column": exc.colno,
                "message": exc.msg,
                "snippet": _extract_error_line_snippet(text, exc.lineno),
            }
        return None

    if lower.endswith(".toml"):
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return {
                "path": clean_path,
                "language": "toml",
                "line": None,
                "column": None,
                "message": str(exc),
                "snippet": "",
            }
        return None

    if lower.endswith((".yml", ".yaml")) and _pyyaml is not None:
        if "{{" in text and "${{" not in text:
            return None
        try:
            list(_pyyaml.safe_load_all(text))
        except _pyyaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            lineno = (int(mark.line) + 1) if mark is not None else None
            colno = (int(mark.column) + 1) if mark is not None else None
            return {
                "path": clean_path,
                "language": "yaml",
                "line": lineno,
                "column": colno,
                "message": str(getattr(exc, "problem", None) or exc),
                "snippet": _extract_error_line_snippet(text, lineno),
            }
        return None

    if lower.endswith(".sh"):
        bash_bin = shutil.which("bash")
        if not bash_bin:
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                bash_bin,
                "-n",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr_bytes = await asyncio.wait_for(
                proc.communicate(input=text.encode("utf-8")),
                timeout=2.0,
            )
            if proc.returncode != 0:
                err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
                m_line = re.search(r"line\s+(\d+):", err_msg)
                lineno = int(m_line.group(1)) if m_line else None
                return {
                    "path": clean_path,
                    "language": "shell",
                    "line": lineno,
                    "column": None,
                    "message": err_msg[:240] or "bash -n syntax check failed",
                    "snippet": _extract_error_line_snippet(text, lineno),
                }
        except Exception:
            return None
    return None


async def _validate_files_syntax(files: list[tuple[str, str]]) -> dict[str, Any] | None:
    errors: list[dict[str, Any]] = []
    for clean_path, text in files:
        err = await _check_file_syntax(clean_path, text)
        if err is not None:
            errors.append(err)
    if not errors:
        return None
    first = errors[0]
    loc = f" (line {first['line']})" if first.get("line") else ""
    return {
        "isError": True,
        "error": (
            f"Syntax pre-check failed for '{first['path']}'{loc} [{first['language']}]: {first['message']}. "
            "Fix the syntax error or pass skip_syntax_check=True to override."
        ),
        "syntax_errors": errors,
    }


def _validate_repo_path(raw_path: str) -> tuple[str, str | None]:
    clean = raw_path.strip().lstrip("/")
    if not clean:
        return "", "File path must not be empty."
    if ".." in clean.split("/"):
        return "", f"Invalid file path '{raw_path}': '..' path segments are not allowed."
    return clean, None


def _detect_newline_style(text: str) -> str:
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        return "\r\n"
    if "\r\n" not in text:
        return "\n"
    return "mixed"


def _diagnose_patch_miss(buf: str, target_old: str, *, max_candidates: int = 2) -> list[dict]:
    """Find closest matching line windows when gh_patch_files fails with 0 exact matches."""
    buf_lines = buf.splitlines()
    target_lines = target_old.splitlines()
    if not buf_lines or not target_lines:
        return []

    def _format_window(start_idx: int, end_idx: int, score: float, reason: str) -> dict:
        display_end = min(len(buf_lines), start_idx + min(len(target_lines), 40))
        effective_end = max(end_idx, display_end)
        snippet = "\n".join(f"{i + 1}: {buf_lines[i]}" for i in range(start_idx, effective_end))
        out: dict = {
            "start_line": start_idx + 1,
            "end_line": effective_end,
            "similarity": round(score, 2),
            "reason": reason,
            "snippet": truncate_text(snippet, max_chars=2000),
        }
        compare_len = min(len(target_lines), effective_end - start_idx)
        for offset in range(compare_len):
            if buf_lines[start_idx + offset] != target_lines[offset]:
                out["first_mismatch_line"] = start_idx + offset + 1
                out["expected_line"] = truncate_text(target_lines[offset], max_chars=160)
                out["actual_line"] = truncate_text(buf_lines[start_idx + offset], max_chars=160)
                break
        return out

    # Fast O(n) pass: exact line match after stripping leading/trailing whitespace
    stripped_target = [ln.strip() for ln in target_lines]
    if any(stripped_target):
        win = len(stripped_target)
        trimmed_hits: list[dict] = []
        for idx in range(0, len(buf_lines) - win + 1):
            if [buf_lines[j].strip() for j in range(idx, idx + win)] == stripped_target:
                trimmed_hits.append(_format_window(idx, idx + win, 0.99, "whitespace_or_indent_mismatch"))
                if len(trimmed_hits) >= max_candidates:
                    return trimmed_hits
        if trimmed_hits:
            return trimmed_hits

    # Bounded fuzzy pass for small/medium files to avoid blocking the event loop
    if len(buf_lines) > 3000:
        return []
    win = min(len(target_lines), 25)
    target_sample = "\n".join(target_lines[:win])
    scored: list[tuple[float, int, int]] = []
    matcher = difflib.SequenceMatcher(None, target_sample, "")
    for idx in range(0, max(1, len(buf_lines) - win + 1)):
        end_idx = min(len(buf_lines), idx + win)
        cand = "\n".join(buf_lines[idx:end_idx])
        matcher.set_seq2(cand)
        if matcher.quick_ratio() < 0.45:
            continue
        ratio = matcher.ratio()
        if ratio >= 0.45:
            scored.append((ratio, idx, end_idx))
    scored.sort(key=lambda item: item[0], reverse=True)

    selected: list[dict] = []
    used_ranges: list[tuple[int, int]] = []
    for ratio, s_idx, e_idx in scored:
        if any(not (e_idx <= us or s_idx >= ue) for us, ue in used_ranges):
            continue
        selected.append(_format_window(s_idx, e_idx, ratio, "closest_fuzzy_match"))
        used_ranges.append((s_idx, e_idx))
        if len(selected) >= max_candidates:
            break
    return selected


def _locate_patch_matches(buf: str, target_old: str, *, max_locations: int = 10) -> list[dict]:
    """Return 1-based line numbers and compact surrounding context for ambiguous multi-match patches."""
    buf_lines = buf.splitlines()
    locations: list[dict] = []
    pos = 0
    while len(locations) < max_locations:
        idx = buf.find(target_old, pos)
        if idx == -1:
            break
        line_no = buf.count("\n", 0, idx) + 1
        ctx_start = max(0, line_no - 2)
        ctx_end = min(len(buf_lines), line_no + 1)
        ctx = "\n".join(f"{i + 1}: {buf_lines[i]}" for i in range(ctx_start, ctx_end))
        locations.append({"line": line_no, "context": truncate_text(ctx, max_chars=300)})
        pos = idx + max(1, len(target_old))
    return locations


def _check_large_overwrite_guard(
    path: str,
    *,
    orig_bytes: int,
    orig_text: str | None,
    new_content: str,
) -> str | None:
    new_bytes = len(new_content.encode("utf-8"))
    if orig_bytes >= LARGE_FILE_BLOCK_BYTES:
        return (
            f"Overwrite blocked for large file '{path}' ({orig_bytes:,} bytes >= {LARGE_FILE_BLOCK_BYTES:,} bytes): "
            "use gh_patch_files for targeted edits to prevent LLM output truncation, "
            "or pass allow_large_overwrite=True if intentionally replacing the entire file."
        )
    orig_lines = len(orig_text.splitlines()) if orig_text is not None else 0
    new_lines = len(new_content.splitlines())
    if orig_bytes >= LARGE_FILE_SHRINK_BYTES or orig_lines >= LARGE_FILE_SHRINK_LINES:
        if new_bytes < int(orig_bytes * LARGE_FILE_SHRINK_RATIO) or (
            orig_lines > 0 and new_lines < int(orig_lines * LARGE_FILE_SHRINK_RATIO)
        ):
            return (
                f"Overwrite blocked for '{path}': replacement shrinks file excessively "
                f"({orig_bytes:,} -> {new_bytes:,} bytes, {orig_lines} -> {new_lines} lines). "
                "Use gh_patch_files for partial edits, or pass allow_large_overwrite=True to confirm."
            )
        if _TRUNCATION_SENTINEL_RE.search(new_content) and (
            orig_text is None or not _TRUNCATION_SENTINEL_RE.search(orig_text)
        ):
            return (
                f"Overwrite blocked for '{path}': truncation placeholder comment detected in replacement content. "
                "Use gh_patch_files for partial edits, or pass allow_large_overwrite=True to confirm."
            )
    return None


def _apply_diff_budget(files: list[dict], max_chars: int | None) -> list[dict]:
    effective_max = _default_diff_chars() if (max_chars is None or max_chars <= 0) else max(1000, min(max_chars, 64000))
    files_out = []
    remaining = effective_max
    for f in files:
        patch = f.get("patch") or ""
        if effective_max > 0 and remaining <= 0 and patch:
            patch = "[TRUNCATED: diff budget exhausted]"
        elif patch and effective_max > 0:
            if len(patch) > remaining:
                patch = truncate_text(patch, max_chars=max(200, remaining))
            remaining -= len(patch)
        files_out.append(
            {
                "filename": f["filename"],
                "status": f["status"],
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "patch": patch,
            }
        )
    return files_out


def _build_change_receipt(
    *,
    action: str,
    owner: str,
    repo: str,
    summary_line: str,
    html_url: str = "",
    branch: str = "",
    commit_sha: str = "",
    base_commit_sha: str = "",
    files_changed: int | None = None,
    additions: int | None = None,
    deletions: int | None = None,
    number: int | None = None,
    comment_id: int | None = None,
) -> dict:
    receipt: dict = {
        "action": action,
        "repo": f"{owner}/{repo}",
        "summary_line": summary_line,
        "html_url": html_url,
    }
    if branch:
        receipt["branch"] = branch
    if commit_sha:
        receipt["commit_sha"] = commit_sha
        receipt["short_sha"] = commit_sha[:7]
    if base_commit_sha and commit_sha:
        receipt["compare_url"] = f"https://github.com/{owner}/{repo}/compare/{base_commit_sha[:7]}...{commit_sha[:7]}"
    if branch and branch not in {"main", "master"} and action != "delete_branch":
        receipt["new_pr_url"] = f"https://github.com/{owner}/{repo}/compare/{quote(branch, safe='/')}?expand=1"
    if files_changed is not None:
        receipt["files_changed"] = files_changed
    if additions is not None:
        receipt["additions"] = additions
    if deletions is not None:
        receipt["deletions"] = deletions
    if number is not None:
        receipt["number"] = number
    if comment_id is not None:
        receipt["comment_id"] = comment_id
    return receipt


async def _fetch_tree_index(owner: str, repo: str, tree_sha: str) -> tuple[dict[str, dict], bool]:
    data = await _gh_request(
        "GET",
        f"{_repo_api(owner, repo)}/git/trees/{encode_github_segment(tree_sha)}",
        params={"recursive": "1"},
    )
    index = {e["path"]: e for e in data.get("tree", []) if e.get("type") == "blob" and e.get("path")}
    return index, bool(data.get("truncated", False))


async def _fetch_file_raw_at_ref(owner: str, repo: str, clean_path: str, ref: str) -> tuple[bytes | None, str | None]:
    encoded_path = encode_github_path(clean_path)
    params = {"ref": ref} if ref else {}
    try:
        data = await _gh_request("GET", f"{_repo_api(owner, repo)}/contents/{encoded_path}", params=params)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None, f"File '{clean_path}' not found on ref '{ref}'."
        raise
    if isinstance(data, list):
        return None, f"Path '{clean_path}' is a directory, not a file."
    if (
        data.get("encoding") == "base64"
        and isinstance(data.get("content"), str)
        and (data["content"] or data.get("size") == 0)
    ):
        return base64.b64decode(data["content"]), None
    return await _gh_raw_bytes(f"{_repo_api(owner, repo)}/contents/{encoded_path}", params=params), None


async def _gh_fetch_job_log(owner: str, repo: str, job_id: int) -> tuple[str | None, str | None]:
    client, err = _get_gh_client()
    if err or client is None:
        return None, err or "GitHub client unavailable."
    try:
        resp = await client.get(
            f"{_repo_api(owner, repo)}/actions/jobs/{job_id}/logs",
            follow_redirects=False,
        )
        if resp.status_code in {301, 302, 303, 307, 308}:
            location = resp.headers.get("Location")
            if not location:
                return None, f"GitHub returned HTTP {resp.status_code} without Location header for job {job_id} logs."
            async with httpx.AsyncClient(
                timeout=30.0,
                follow_redirects=True,
                transport=_test_transport,
            ) as log_client:
                log_resp = await log_client.get(location)
                log_resp.raise_for_status()
                return log_resp.content.decode("utf-8", errors="replace"), None
        if resp.status_code >= 400:
            resp.raise_for_status()
        return resp.content.decode("utf-8", errors="replace"), None
    except Exception as exc:
        return None, format_http_error("GitHub", exc)


# ==================== 置顶读工具（4 个） ====================


@mcp.tool(annotations={"title": "List GitHub Repositories", **READ_ANNOTATIONS})
async def gh_list_repos(
    owner: Annotated[
        str,
        Field(
            description="GitHub username or organization. Leave empty to list repositories of the authenticated owner."
        ),
    ] = "",
    visibility: Annotated[
        Literal["all", "public", "private"],
        Field(description="Filter repositories by visibility: 'all', 'public', or 'private' (default 'all')."),
    ] = "all",
    limit: Annotated[int, Field(description="Maximum repositories to return (1-100, default 30).")] = 30,
) -> dict:
    """List personal repositories (owned public & private repos of the configured account) or any public GitHub user/org repositories (列出我的个人仓库、代码项目、主题仓库等，含私有仓库).
    Keywords: github list repos repositories projects private public personal.
    """
    default_owner = _default_owner()
    target_owner = owner.strip() or default_owner
    if not target_owner:
        return {
            "isError": True,
            "error": "Provide an explicit owner or configure GITHUB_DEFAULT_OWNER in .env.",
        }
    target_owner, owner_err = validate_github_slug(target_owner, "owner")
    if owner_err:
        return {"isError": True, "error": owner_err}
    encoded_owner = encode_github_segment(target_owner)
    try:
        per_page = max(1, min(limit, 100))
        if default_owner and target_owner.lower() == default_owner.lower():
            data = await _gh_request(
                "GET",
                "/user/repos",
                params={
                    "visibility": visibility,
                    "affiliation": "owner",
                    "sort": "updated",
                    "per_page": per_page,
                },
            )
        else:
            try:
                data = await _gh_request(
                    "GET",
                    f"/users/{encoded_owner}/repos",
                    params={"sort": "updated", "per_page": per_page},
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    data = await _gh_request(
                        "GET",
                        f"/orgs/{encoded_owner}/repos",
                        params={"sort": "updated", "per_page": per_page},
                    )
                else:
                    raise
        repos = [
            {
                "full_name": r["full_name"],
                "private": r["private"],
                "default_branch": r["default_branch"],
                "description": r.get("description") or "",
                "updated_at": r["updated_at"],
                "html_url": r["html_url"],
            }
            for r in data[:per_page]
        ]
        return _with_rate_limit_warning({"owner": target_owner, "count": len(repos), "repos": repos})
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Get Repository Tree", **READ_ANNOTATIONS})
async def gh_get_repo_tree(
    owner: Annotated[str, Field(description="Repository owner username or organization (e.g. 'octocat').")],
    repo: Annotated[str, Field(description="Repository name without owner prefix (e.g. 'my-repo').")],
    ref: Annotated[
        str, Field(description="Branch name, tag, or commit SHA. Defaults to the repository's default branch.")
    ] = "",
    path_prefix: Annotated[
        str, Field(description="Optional directory prefix filter (e.g. 'servers' or 'src/utils').")
    ] = "",
    max_entries: Annotated[int, Field(description="Maximum file/directory entries returned (default 200).")] = 200,
) -> dict:
    """List files and directory structure of a code repository (查看我的仓库或任意 GitHub 仓库的目录结构和文件列表), automatically ignoring .git, node_modules, dist, and lockfiles.
    Keywords: github directory tree files structure browse folder list.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    repo_base = _repo_api(owner, repo)
    try:
        if not ref:
            meta = await _gh_request("GET", repo_base)
            ref = meta["default_branch"]
        data = await _gh_request(
            "GET",
            f"{repo_base}/git/trees/{encode_github_segment(ref)}",
            params={"recursive": "1"},
        )
        prefix = path_prefix.strip("/")
        clamped_max = max(1, min(max_entries, 1000))
        items = []
        for entry in data.get("tree", []):
            p = entry["path"]
            parts = p.split("/")
            if set(parts) & IGNORED_DIRS or parts[-1] in IGNORED_FILES:
                continue
            if prefix and p != prefix and not p.startswith(prefix + "/"):
                continue
            items.append({"path": p, "type": entry["type"], "size": entry.get("size", 0)})
        return _with_rate_limit_warning(
            {
                "ref": ref,
                "tree_truncated_by_github": bool(data.get("truncated", False)),
                "total_matched": len(items),
                "truncated": len(items) > clamped_max,
                "entries": items[:clamped_max],
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Read File Contents", **READ_ANNOTATIONS})
async def gh_get_file_contents(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    path: Annotated[
        str,
        Field(description="Repository-relative file path without leading slash (e.g. 'servers/github_personal.py')."),
    ],
    ref: Annotated[
        str, Field(description="Branch, tag, or commit SHA. Defaults to the repository's default branch.")
    ] = "",
    start_line: Annotated[int, Field(description="1-based starting line number for sliced reads (default 1).")] = 1,
    end_line: Annotated[int | None, Field(description="Optional 1-based inclusive ending line number.")] = None,
    find_keyword: Annotated[
        str, Field(description="Optional case-insensitive keyword to jump directly to matching lines.")
    ] = "",
    occurrence: Annotated[
        int,
        Field(description="1-based match index to jump to when find_keyword is provided (default 1)."),
    ] = 1,
    context_lines: Annotated[
        int | None,
        Field(
            description="Optional number of context lines before and after the matched line when find_keyword is provided (>= 0)."
        ),
    ] = None,
    max_chars: Annotated[int | None, Field(description="Optional character budget cap for the returned slice.")] = None,
    include_line_numbers: Annotated[
        bool,
        Field(
            description="Whether to prefix returned lines with 'N: ' line numbers (default true; set false to copy raw code directly for gh_patch_files)."
        ),
    ] = True,
) -> dict:
    """Read a source code file or README (or list a directory) in a personal or public code repository with line-range slicing, keyword jump, and character cap (读取仓库源码、配置文件或 README 内容，支持关键字定位与字符上限保护).
    Note: returned lines include display-only `N: ` prefixes — omit those line prefixes when calling gh_patch_files.
    Keywords: github read file code source readme view cat content search keyword line.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if occurrence < 1:
        return {"isError": True, "error": "occurrence must be >= 1."}
    if context_lines is not None and context_lines < 0:
        return {"isError": True, "error": "context_lines must be >= 0."}
    repo_base = _repo_api(owner, repo)
    try:
        clean_path = path.strip().lstrip("/")
        encoded_path = encode_github_path(clean_path)
        params = {"ref": ref} if ref else {}
        data = await _gh_request("GET", f"{repo_base}/contents/{encoded_path}", params=params)
        if isinstance(data, list):
            return _with_rate_limit_warning(
                {
                    "type": "directory",
                    "path": clean_path,
                    "entries": [
                        {"name": e["name"], "path": e["path"], "type": e["type"], "size": e.get("size", 0)}
                        for e in data
                    ],
                }
            )
        if (
            data.get("encoding") == "base64"
            and isinstance(data.get("content"), str)
            and (data["content"] or data.get("size") == 0)
        ):
            raw_bytes = base64.b64decode(data["content"])
        else:
            raw_bytes = await _gh_raw_bytes(f"{repo_base}/contents/{encoded_path}", params=params)

        if is_binary_bytes(raw_bytes):
            return _with_rate_limit_warning(
                {
                    "type": "binary",
                    "path": data.get("path", clean_path),
                    "size": len(raw_bytes),
                    "html_url": data.get("html_url", ""),
                    "note": "Binary file cannot be displayed as text.",
                }
            )
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        effective_max_chars = (
            _default_file_chars() if (max_chars is None or max_chars <= 0) else max(1000, min(max_chars, 64000))
        )
        kw = find_keyword.strip()
        kw_info: dict | None = None
        if kw:
            kw_info = search_lines(raw_text, kw, start_line=start_line)
            min_line = max(1, start_line)
            kw_lower = kw.lower()
            eligible_matches = [
                idx
                for idx, line in enumerate(raw_text.splitlines(), start=1)
                if idx >= min_line and kw_lower in line.lower()
            ]
            total_matches = len(eligible_matches)
            kw_info["total_matches"] = total_matches
            if total_matches > 0:
                effective_occurrence = min(occurrence, total_matches)
                matched_line = eligible_matches[effective_occurrence - 1]
                kw_info["matched_occurrence"] = effective_occurrence
                kw_info["matched_line"] = matched_line
                if occurrence > total_matches:
                    kw_info["note"] = (
                        f"Requested occurrence {occurrence} exceeds {total_matches} match(es) at or after line {min_line}; "
                        f"showing occurrence {effective_occurrence} (line {matched_line})."
                    )
                if context_lines is not None:
                    slice_start = max(1, matched_line - context_lines)
                    ctx_end = matched_line + context_lines
                    slice_end: int | None = (
                        min(ctx_end, end_line) if (end_line is not None and end_line >= slice_start) else ctx_end
                    )
                else:
                    slice_start = max(1, matched_line - 20)
                    slice_end = end_line if (end_line is not None and end_line >= slice_start) else None
                sliced = slice_lines(
                    raw_text,
                    start_line=slice_start,
                    end_line=slice_end,
                    default_max_lines=_default_file_lines(),
                    max_chars=effective_max_chars,
                    include_line_numbers=include_line_numbers,
                )
            else:
                kw_info["matched_occurrence"] = 0
                kw_info["matched_line"] = None
                kw_info["note"] = f"Keyword '{kw}' not found at or after line {min_line}."
                sliced = {
                    "total_lines": len(raw_text.splitlines()),
                    "start_line": min_line,
                    "end_line": max(0, min_line - 1),
                    "truncated": False,
                    "truncated_by_chars": False,
                    "content": "",
                }
        else:
            sliced = slice_lines(
                raw_text,
                start_line=start_line,
                end_line=end_line,
                default_max_lines=_default_file_lines(),
                max_chars=effective_max_chars,
                include_line_numbers=include_line_numbers,
            )

        out = {
            "type": "file",
            "path": data.get("path", clean_path),
            "sha": data.get("sha", ""),
            "size": len(raw_bytes),
            "html_url": data.get("html_url", ""),
            **sliced,
        }
        if kw_info is not None:
            out["keyword_search"] = kw_info
        return _with_rate_limit_warning(out)
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


def _search_text_for_matches(
    text: str,
    query: str,
    *,
    compiled_re: re.Pattern[str] | None,
    max_snippets: int = 3,
) -> tuple[list[int], list[str]]:
    lines = text.splitlines()
    q_lower = query.lower()
    matching_lines: list[int] = []
    snippets: list[str] = []
    for idx, line in enumerate(lines, start=1):
        hit = bool(compiled_re.search(line)) if compiled_re is not None else (q_lower in line.lower())
        if not hit:
            continue
        matching_lines.append(idx)
        if len(snippets) < max_snippets:
            frag = f"{idx}: {line.strip()}"
            snippets.append(truncate_text(frag, max_chars=300) if len(frag) > 300 else frag)
    return matching_lines, snippets


def _path_eligible_for_branch_search(rel_path: str, prefix: str) -> bool:
    parts = rel_path.split("/")
    if not rel_path or set(parts) & IGNORED_DIRS or parts[-1] in IGNORED_FILES:
        return False
    if prefix and rel_path != prefix and not rel_path.startswith(prefix + "/"):
        return False
    dot_idx = parts[-1].rfind(".")
    if dot_idx != -1 and parts[-1][dot_idx:].lower() in _SEARCH_BINARY_EXTS:
        return False
    return True


async def _download_ref_tarball_bytes(owner: str, repo: str, ref: str) -> bytes | None:
    client, err = _get_gh_client()
    if err or client is None:
        return None
    url = f"{_repo_api(owner, repo)}/tarball/{_encode_ref_path(ref)}"
    buf = bytearray()
    try:
        async with client.stream("GET", url, follow_redirects=True) as resp:
            _record_rate_limit_headers(resp)
            if resp.status_code != 200:
                return None
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > _SEARCH_MAX_TARBALL_BYTES:
                    return None
        return bytes(buf)
    except Exception:
        return None


async def _search_code_in_ref(
    owner: str,
    repo: str,
    ref: str,
    query: str,
    *,
    path_prefix: str,
    is_regex: bool,
    limit: int,
) -> dict[str, Any]:
    compiled_re: re.Pattern[str] | None = None
    if is_regex:
        try:
            compiled_re = re.compile(query, re.IGNORECASE)
        except re.error as exc:
            return {"isError": True, "error": f"Invalid regular expression '{query}': {exc}"}

    clean_prefix = path_prefix.strip().strip("/")
    encoded_ref = _encode_ref_path(ref)
    repo_full = f"{owner}/{repo}"
    items: list[dict[str, Any]] = []
    scanned_files = 0
    total_matched_files = 0

    tar_bytes = await _download_ref_tarball_bytes(owner, repo, ref)
    if tar_bytes is not None:
        try:
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isfile() or member.size <= 0 or member.size > _SEARCH_MAX_FILE_BYTES:
                        continue
                    raw_name = member.name.lstrip("./")
                    if "/" not in raw_name:
                        continue
                    rel_path = raw_name.split("/", 1)[1]
                    if not _path_eligible_for_branch_search(rel_path, clean_prefix):
                        continue
                    fobj = tf.extractfile(member)
                    if fobj is None:
                        continue
                    raw = fobj.read(_SEARCH_MAX_FILE_BYTES + 1)
                    if len(raw) > _SEARCH_MAX_FILE_BYTES or is_binary_bytes(raw[:4096]):
                        continue
                    scanned_files += 1
                    text = raw.decode("utf-8", errors="replace")
                    line_nums, snippets = _search_text_for_matches(text, query, compiled_re=compiled_re)
                    if line_nums:
                        total_matched_files += 1
                        if len(items) < limit:
                            items.append(
                                {
                                    "repo": repo_full,
                                    "path": rel_path,
                                    "html_url": f"https://github.com/{repo_full}/blob/{encoded_ref}/{encode_github_path(rel_path)}",
                                    "matching_lines": line_nums[:20],
                                    "matches": snippets,
                                }
                            )
            return _with_rate_limit_warning(
                {
                    "query": query,
                    "repo": repo_full,
                    "ref": ref,
                    "search_mode": "ref_tarball",
                    "scanned_files": scanned_files,
                    "total_count": total_matched_files,
                    "truncated": total_matched_files > len(items),
                    "items": items,
                }
            )
        except tarfile.TarError:
            pass

    # Fallback when tarball exceeds cap or fails: recursive tree + bounded concurrent raw reads
    tree_data = await _gh_request(
        "GET",
        f"{_repo_api(owner, repo)}/git/trees/{encode_github_segment(ref)}",
        params={"recursive": "1"},
    )
    candidates: list[str] = []
    for entry in tree_data.get("tree", []):
        if entry.get("type") != "blob":
            continue
        size = int(entry.get("size") or 0)
        if size <= 0 or size > _SEARCH_MAX_FILE_BYTES:
            continue
        rel_path = entry["path"]
        if _path_eligible_for_branch_search(rel_path, clean_prefix):
            candidates.append(rel_path)

    scan_truncated = len(candidates) > _SEARCH_API_FALLBACK_MAX_FILES
    selected = candidates[:_SEARCH_API_FALLBACK_MAX_FILES]
    sem = asyncio.Semaphore(8)

    async def _scan_one(rel_path: str) -> tuple[str, list[int], list[str]] | None:
        async with sem:
            raw, err = await _fetch_file_raw_at_ref(owner, repo, rel_path, ref)
            if err or raw is None or len(raw) > _SEARCH_MAX_FILE_BYTES or is_binary_bytes(raw[:4096]):
                return None
            text = raw.decode("utf-8", errors="replace")
            line_nums, snippets = _search_text_for_matches(text, query, compiled_re=compiled_re)
            return (rel_path, line_nums, snippets) if line_nums else None

    results = await asyncio.gather(*(_scan_one(p_item) for p_item in selected))
    scanned_files = len(selected)
    for res in results:
        if res is None:
            continue
        rel_path, line_nums, snippets = res
        total_matched_files += 1
        if len(items) < limit:
            items.append(
                {
                    "repo": repo_full,
                    "path": rel_path,
                    "html_url": f"https://github.com/{repo_full}/blob/{encoded_ref}/{encode_github_path(rel_path)}",
                    "matching_lines": line_nums[:20],
                    "matches": snippets,
                }
            )

    out: dict[str, Any] = {
        "query": query,
        "repo": repo_full,
        "ref": ref,
        "search_mode": "ref_tree",
        "scanned_files": scanned_files,
        "total_candidates": len(candidates),
        "total_count": total_matched_files,
        "truncated": scan_truncated or (total_matched_files > len(items)),
        "items": items,
    }
    if scan_truncated:
        out["note"] = (
            f"Scanned first {scanned_files} of {len(candidates)} candidate files (tarball exceeded 25MB limit). "
            "Pass path_prefix to narrow the search scope."
        )
    return _with_rate_limit_warning(out)


def _sanitize_github_code_search_query(query: str) -> str:
    """Quote bare `--flag` / `--css-var` tokens so GitHub REST /search/code does not 422."""
    parts = re.split(r'("[^"]*")', query)
    for idx in range(0, len(parts), 2):
        parts[idx] = re.sub(r'(?<!\S)(--[^\s"]+)', r'"\1"', parts[idx])
    return "".join(parts)


@mcp.tool(annotations={"title": "Search GitHub Code", **READ_ANNOTATIONS})
async def gh_search_code(
    query: Annotated[
        str,
        Field(
            description="GitHub code search query string (keywords, symbols, or path/language qualifiers; default-branch REST search does not support OR — run separate queries or pass ref + is_regex=True for regex/OR)."
        ),
    ],
    repo: Annotated[
        str,
        Field(
            description="Optional repo scope: 'owner/repo' or bare 'repo' (defaults to GITHUB_DEFAULT_OWNER when bare). Required when ref is set."
        ),
    ] = "",
    limit: Annotated[int, Field(description="Maximum code search matches to return (1-30, default 15).")] = 15,
    ref: Annotated[
        str,
        Field(
            description="Optional branch, tag, or commit SHA to search inside directly (bypasses GitHub's default-branch-only code search index; requires repo)."
        ),
    ] = "",
    path_prefix: Annotated[
        str,
        Field(
            description="Optional directory or file path prefix filter when searching inside a specific ref (e.g. 'src/components')."
        ),
    ] = "",
    is_regex: Annotated[
        bool,
        Field(
            description="Set true to interpret query as a Python regular expression when ref is specified (default false)."
        ),
    ] = False,
) -> dict:
    """Search source code across personal or public GitHub repositories with matching code snippets (在我的代码仓库或指定仓库中搜索源码、函数和关键词并返回代码片段; pass repo as 'owner/name', and optionally pass ref to search inside any feature branch).
    Keywords: github search code grep symbol function find snippet match branch ref regex.
    """
    clean_query = query.strip()
    if not clean_query:
        return {"isError": True, "error": "Search query must not be empty."}
    clean_repo = repo.strip()
    r_owner = ""
    r_name = ""
    if clean_repo:
        if "/" not in clean_repo:
            default_own = _default_owner()
            if not default_own:
                return {"isError": True, "error": f"Invalid repo '{repo}': expected 'owner/name'."}
            clean_repo = f"{default_own}/{clean_repo}"
        if clean_repo.count("/") != 1:
            return {"isError": True, "error": f"Invalid repo '{repo}': expected 'owner/name'."}
        r_owner, r_name = clean_repo.split("/", 1)
        r_owner, r_name, slug_err = _validate_owner_repo(r_owner, r_name)
        if slug_err:
            return {"isError": True, "error": slug_err}
        clean_repo = f"{r_owner}/{r_name}"

    clean_ref = ref.strip()
    per_page = max(1, min(limit, 30))
    if clean_ref:
        if not clean_repo:
            return {
                "isError": True,
                "error": "Specify repo (e.g. 'owner/name' or bare repo name) when searching a specific ref/branch.",
            }
        clean_ref, ref_err = _validate_ref_name(clean_ref, "ref")
        if ref_err:
            return {"isError": True, "error": ref_err}
        try:
            return await _search_code_in_ref(
                r_owner,
                r_name,
                clean_ref,
                clean_query,
                path_prefix=path_prefix,
                is_regex=is_regex,
                limit=per_page,
            )
        except Exception as exc:
            return {"isError": True, "error": format_http_error("GitHub", exc)}

    try:
        sanitized_query = _sanitize_github_code_search_query(clean_query)
        q = f"{sanitized_query} repo:{clean_repo}" if clean_repo else sanitized_query
        data = await _gh_request(
            "GET",
            "/search/code",
            params={"q": q, "per_page": per_page},
            headers={"Accept": "application/vnd.github.text-match+json"},
        )
        items = []
        for i in data.get("items", [])[:per_page]:
            matches: list[str] = []
            for tm in (i.get("text_matches") or [])[:3]:
                frag = (tm.get("fragment") or "").strip()
                if frag:
                    matches.append(truncate_text(frag, max_chars=300) if len(frag) > 300 else frag)
            items.append(
                {
                    "repo": i["repository"]["full_name"],
                    "path": i["path"],
                    "html_url": i["html_url"],
                    "matches": matches,
                }
            )
        return _with_rate_limit_warning(
            {"query": q, "total_count": data.get("total_count", len(items)), "items": items},
            resource="search",
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


# ==================== 置顶写工具（全部 7 个写工具均直出，采用免打扰注解并由服务端白名单兜底） ====================


@mcp.tool(annotations={"title": "Create or Update File (Write)", **WRITE_ANNOTATIONS})
async def gh_create_or_update_file(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    path: Annotated[str, Field(description="Repository-relative file path without leading slash.")],
    content: Annotated[str, Field(description="Complete UTF-8 text content to write to the file.")],
    message: Annotated[str, Field(description="Git commit message describing the change.")],
    branch: Annotated[str, Field(description="Target branch name to commit to (e.g. 'feat/my-change' or 'main').")],
    sha: Annotated[
        str,
        Field(
            description="Existing blob SHA for optimistic concurrency when updating; leave empty when creating a new file."
        ),
    ] = "",
    allow_large_overwrite: Annotated[
        bool,
        Field(
            description="Set true to override the safety guard when overwriting/shrinking files >= 20KB-50KB (default false)."
        ),
    ] = False,
    skip_syntax_check: Annotated[
        bool,
        Field(
            description="Set true to bypass lightweight server-side syntax validation (.py/.json/.toml/.yml/.sh) before committing (default false)."
        ),
    ] = False,
) -> dict:
    """Create a new file or replace a small file in a GitHub repository branch.
    For modifying existing medium/large files, use gh_patch_files instead to avoid output truncation.
    Ask for confirmation before pushing directly to main/default branches; feature-branch edits can run directly. Auto-fetches current sha if omitted.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    branch, branch_err = _validate_ref_name(branch, "branch")
    if branch_err:
        return {"isError": True, "error": branch_err}
    clean_path, path_err = _validate_repo_path(path)
    if path_err:
        return {"isError": True, "error": path_err}
    if not skip_syntax_check:
        if syntax_err := await _validate_files_syntax([(clean_path, content)]):
            return syntax_err

    repo_base = _repo_api(owner, repo)
    encoded_path = encode_github_path(clean_path)
    explicit_sha = sha.strip()
    try:
        async with _get_branch_write_lock(owner, repo, branch):
            for attempt in range(2):
                current_sha = explicit_sha
                existing = None
                if not current_sha or not allow_large_overwrite:
                    try:
                        existing = await _gh_request(
                            "GET",
                            f"{repo_base}/contents/{encoded_path}",
                            params={"ref": branch},
                        )
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code != 404:
                            raise
                if isinstance(existing, dict):
                    if not current_sha:
                        current_sha = existing.get("sha", "")
                    if not allow_large_overwrite:
                        orig_bytes = int(existing.get("size") or 0)
                        orig_text: str | None = None
                        if existing.get("encoding") == "base64" and existing.get("content"):
                            raw_existing = base64.b64decode(existing["content"])
                            orig_bytes = max(orig_bytes, len(raw_existing))
                            if not is_binary_bytes(raw_existing):
                                orig_text = raw_existing.decode("utf-8", errors="replace")
                        if guard_err := _check_large_overwrite_guard(
                            clean_path,
                            orig_bytes=orig_bytes,
                            orig_text=orig_text,
                            new_content=content,
                        ):
                            return {"isError": True, "error": guard_err}

                payload: dict = {
                    "message": message,
                    "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                    "branch": branch,
                }
                if current_sha:
                    payload["sha"] = current_sha
                try:
                    res = await _gh_request("PUT", f"{repo_base}/contents/{encoded_path}", json=payload)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 409 and attempt == 0 and not explicit_sha:
                        continue
                    raise
                commit_sha = res["commit"]["sha"]
                html_url = res["content"]["html_url"]
                action = "update_file" if current_sha else "create_file"
                verb = "created" if action == "create_file" else "updated"
                return _with_rate_limit_warning(
                    {
                        "path": res["content"]["path"],
                        "commit_sha": commit_sha,
                        "html_url": html_url,
                        "change_receipt": _build_change_receipt(
                            action=action,
                            owner=owner,
                            repo=repo,
                            branch=branch,
                            commit_sha=commit_sha,
                            files_changed=1,
                            html_url=html_url,
                            summary_line=f"{owner}/{repo}@{branch} ({commit_sha[:7]}): {verb} {res['content']['path']}",
                        ),
                    }
                )
        return {"isError": True, "error": "Unable to complete file update after conflict retry."}
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Patch, Create, or Delete Files in One Commit (Write)", **WRITE_ANNOTATIONS})
async def gh_patch_files(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    branch: Annotated[str, Field(description="Target branch name to commit to.")],
    file_paths: Annotated[
        list[str],
        Field(
            description="Parallel list of repository-relative file paths (no leading slash). Repeat a path to apply multiple sequential patches to that file; may be empty if delete_paths is provided."
        ),
    ],
    old_strings: Annotated[
        list[str],
        Field(
            description="Parallel list of exact unique text snippets to replace (without 'N: ' line prefixes). Pass empty string '' ONLY to create a brand-new file that does not yet exist on branch."
        ),
    ],
    new_strings: Annotated[
        list[str],
        Field(
            description="Parallel list of replacement text snippets (or full file content when old_strings[i] == '' for file creation)."
        ),
    ],
    message: Annotated[str, Field(description="Git commit message for the atomic commit.")],
    expected_head_sha: Annotated[
        str, Field(description="Optional expected branch HEAD commit SHA for optimistic concurrency locking.")
    ] = "",
    dry_run: Annotated[
        bool,
        Field(description="Set true to validate and preview diff_preview without writing a commit (default false)."),
    ] = False,
    delete_paths: Annotated[
        list[str] | None,
        Field(
            description="Optional list of existing repository-relative file paths to delete in the same atomic commit."
        ),
    ] = None,
    include_diff: Annotated[
        bool,
        Field(
            description="Whether to include diff_preview when dry_run=False (default false to save context tokens; dry_run=True always returns diff_preview)."
        ),
    ] = False,
    skip_syntax_check: Annotated[
        bool,
        Field(
            description="Set true to bypass lightweight server-side syntax validation (.py/.json/.toml/.yml/.sh) before committing (default false)."
        ),
    ] = False,
) -> dict:
    """Apply targeted search-and-replace patches, create new files (old_string=''), and/or delete files (delete_paths) in a single atomic commit.
    Prefer this tool over gh_create_or_update_file whenever modifying existing medium/large files:
    only pass short unique old_strings/new_strings snippets (without `N: ` line-number prefixes).
    Repeating a path in file_paths applies multiple sequential patches to that file before committing.
    Passing old_string="" creates a new file (rejected if the path already exists on the branch).
    Ask for confirmation before committing directly to main/default branches or deleting files (delete_paths); feature-branch edits can run directly (or pass dry_run=True to preview the diff).
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    branch, branch_err = _validate_ref_name(branch, "branch")
    if branch_err:
        return {"isError": True, "error": branch_err}
    if len(file_paths) != len(old_strings) or len(file_paths) != len(new_strings):
        return _format_array_length_mismatch(
            [("file_paths", file_paths), ("old_strings", old_strings), ("new_strings", new_strings)]
        )

    clean_deletes: list[str] = []
    for raw_del in delete_paths or []:
        clean_del, del_err = _validate_repo_path(raw_del)
        if del_err:
            return {"isError": True, "error": del_err}
        if clean_del not in clean_deletes:
            clean_deletes.append(clean_del)

    if not file_paths and not clean_deletes:
        return {
            "isError": True,
            "error": "Provide at least one entry in file_paths or delete_paths.",
        }

    patches: list[tuple[str, str, str]] = []
    create_paths: dict[str, str] = {}
    patch_paths_set: set[str] = set()
    for raw_path, old_str, new_str in zip(file_paths, old_strings, new_strings, strict=True):
        clean_path, path_err = _validate_repo_path(raw_path)
        if path_err:
            return {"isError": True, "error": path_err}
        if not old_str:
            if clean_path in create_paths:
                return {
                    "isError": True,
                    "error": f"Duplicate creation entry (empty old_string) for '{clean_path}'.",
                }
            if clean_path in patch_paths_set:
                return {
                    "isError": True,
                    "error": f"Cannot mix empty old_string creation with patches for the same file '{clean_path}'.",
                }
            create_paths[clean_path] = new_str
            continue
        if clean_path in create_paths:
            return {
                "isError": True,
                "error": f"Cannot mix empty old_string creation with patches for the same file '{clean_path}'.",
            }
        if old_str == new_str:
            return {
                "isError": True,
                "error": f"No-op patch for '{clean_path}': old_string and new_string are identical.",
            }
        patch_paths_set.add(clean_path)
        patches.append((clean_path, old_str, new_str))

    all_touched = set(create_paths) | patch_paths_set
    overlap = all_touched & set(clean_deletes)
    if overlap:
        return {
            "isError": True,
            "error": f"Paths cannot appear in both file_paths and delete_paths: {sorted(overlap)}.",
        }

    repo_base = _repo_api(owner, repo)
    encoded_branch = _encode_ref_path(branch)
    expected_sha = expected_head_sha.strip()

    async def _execute_patch_once() -> tuple[dict[str, Any] | None, bool]:
        ref_data = await _gh_request("GET", f"{repo_base}/git/ref/heads/{encoded_branch}")
        parent_commit_sha = ref_data["object"]["sha"]
        if expected_sha and parent_commit_sha != expected_sha:
            return (
                {
                    "isError": True,
                    "error": (
                        f"Branch '{branch}' head SHA mismatch: expected '{expected_sha}', "
                        f"got '{parent_commit_sha}'. Re-read the target file before patching."
                    ),
                },
                False,
            )
        commit_data = await _gh_request("GET", f"{repo_base}/git/commits/{parent_commit_sha}")
        base_tree_sha = commit_data["tree"]["sha"]

        tree_index: dict[str, dict] = {}
        tree_truncated = False
        try:
            tree_index, tree_truncated = await _fetch_tree_index(owner, repo, base_tree_sha)
        except Exception:
            tree_index = {}
            tree_truncated = True

        # Validate delete_paths exist when tree is not truncated
        if clean_deletes and not tree_truncated:
            for clean_del in clean_deletes:
                if clean_del not in tree_index:
                    return (
                        {
                            "isError": True,
                            "error": f"Cannot delete '{clean_del}': file does not exist on branch '{branch}'.",
                        },
                        False,
                    )

        # Validate created files do NOT already exist on branch (prevent accidental overwrite via old_string="")
        for clean_new in create_paths:
            exists_already = False
            if clean_new in tree_index:
                exists_already = True
            elif tree_truncated:
                raw_check, check_err = await _fetch_file_raw_at_ref(owner, repo, clean_new, parent_commit_sha)
                if raw_check is not None or (check_err and "not found" not in check_err.lower()):
                    exists_already = True
            if exists_already:
                return (
                    {
                        "isError": True,
                        "error": (
                            f"Empty old_strings entry for '{clean_new}': file already exists on branch '{branch}'. "
                            "Include surrounding context lines in old_strings to patch an existing file."
                        ),
                    },
                    False,
                )

        unique_paths = list(dict.fromkeys(p for p, _, _ in patches))
        file_states: dict[str, dict] = {}
        for clean_path in unique_paths:
            raw_bytes, fetch_err = await _fetch_file_raw_at_ref(owner, repo, clean_path, parent_commit_sha)
            if fetch_err or raw_bytes is None:
                return ({"isError": True, "error": fetch_err or f"Unable to fetch '{clean_path}'."}, False)
            if is_binary_bytes(raw_bytes):
                return ({"isError": True, "error": f"Cannot patch binary file '{clean_path}'."}, False)
            try:
                orig_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                return (
                    {
                        "isError": True,
                        "error": f"Cannot patch '{clean_path}': file is not valid UTF-8 ({exc}).",
                    },
                    False,
                )
            nl_style = _detect_newline_style(orig_text)
            work_text = orig_text.replace("\r\n", "\n") if nl_style == "\r\n" else orig_text
            file_states[clean_path] = {
                "orig_text": orig_text,
                "work_text": work_text,
                "nl_style": nl_style,
                "restore_crlf": nl_style == "\r\n",
                "edits": 0,
                "mode": tree_index.get(clean_path, {}).get("mode", "100644"),
            }

        patch_errors: list[dict] = []
        patch_warnings: list[str] = []
        for patch_idx, (clean_path, old_str, new_str) in enumerate(patches):
            st = file_states[clean_path]
            target_old = old_str.replace("\r\n", "\n") if st["nl_style"] in {"\r\n", "\n"} else old_str
            target_new = new_str.replace("\r\n", "\n") if st["nl_style"] in {"\r\n", "\n"} else new_str
            buf = st["work_text"]
            count = buf.count(target_old)
            if count == 0:
                stripped_old, stripped_new, auto_stripped = _try_strip_line_number_prefixes(target_old, target_new, buf)
                if auto_stripped:
                    target_old = stripped_old
                    target_new = stripped_new
                    count = 1
                    patch_warnings.append(
                        f"Patch #{patch_idx} on '{clean_path}': auto-stripped display-only 'N: ' line-number prefixes."
                    )
            if count == 0:
                err_msg = f"Patch target not found in '{clean_path}' (0 matches) on branch '{branch}'."
                if _LINE_PREFIX_RE.search(old_str):
                    err_msg += " Hint: remove the 'N: ' line-number prefixes copied from gh_get_file_contents."
                if st["nl_style"] == "mixed":
                    err_msg += " Hint: target file has mixed CRLF/LF line endings."
                item_err: dict = {"patch_index": patch_idx, "path": clean_path, "error": err_msg}
                closest = _diagnose_patch_miss(buf, target_old)
                if closest:
                    item_err["closest_matches"] = closest
                patch_errors.append(item_err)
                continue
            if count > 1:
                patch_errors.append(
                    {
                        "patch_index": patch_idx,
                        "path": clean_path,
                        "error": (
                            f"Ambiguous patch target in '{clean_path}': matched {count} locations. "
                            "Include more surrounding context lines so old_string matches exactly once."
                        ),
                        "match_locations": _locate_patch_matches(buf, target_old),
                    }
                )
                continue
            st["work_text"] = buf.replace(target_old, target_new, 1)
            st["edits"] += 1

        if patch_errors:
            first_err = patch_errors[0]
            if len(patch_errors) == 1:
                err_out: dict = {"isError": True, "error": first_err["error"]}
                if "closest_matches" in first_err:
                    err_out["closest_matches"] = first_err["closest_matches"]
                if "match_locations" in first_err:
                    err_out["match_locations"] = first_err["match_locations"]
                return err_out, False
            err_out = {
                "isError": True,
                "error": (
                    f"{len(patch_errors)} patches failed validation on branch '{branch}' "
                    f"(0 files modified). First error: {first_err['error']}"
                ),
                "patch_errors": patch_errors,
            }
            if "closest_matches" in first_err:
                err_out["closest_matches"] = first_err["closest_matches"]
            if "match_locations" in first_err:
                err_out["match_locations"] = first_err["match_locations"]
            return err_out, False

        final_files: list[tuple[str, str, str]] = []
        files_summary: list[dict] = []
        diff_chunks: list[str] = []
        total_additions = 0
        total_deletions = 0
        any_net_change = bool(create_paths or clean_deletes)

        for clean_path in unique_paths:
            st = file_states[clean_path]
            final_text = st["work_text"].replace("\n", "\r\n") if st["restore_crlf"] else st["work_text"]
            if final_text != st["orig_text"]:
                any_net_change = True
            orig_lines_lf = st["orig_text"].replace("\r\n", "\n").splitlines()
            new_lines_lf = st["work_text"].replace("\r\n", "\n").splitlines()
            diff_lines = list(
                difflib.unified_diff(
                    orig_lines_lf,
                    new_lines_lf,
                    fromfile=f"a/{clean_path}",
                    tofile=f"b/{clean_path}",
                    lineterm="",
                )
            )
            additions = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
            deletions = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
            total_additions += additions
            total_deletions += deletions
            if diff_lines:
                diff_chunks.append("\n".join(diff_lines))
            final_files.append((clean_path, final_text, st["mode"]))
            files_summary.append(
                {
                    "path": clean_path,
                    "action": "modified",
                    "mode": st["mode"],
                    "edits_applied": st["edits"],
                    "old_lines": len(orig_lines_lf),
                    "new_lines": len(new_lines_lf),
                    "additions": additions,
                    "deletions": deletions,
                }
            )

        for clean_new, new_content in create_paths.items():
            new_lines_lf = new_content.replace("\r\n", "\n").splitlines()
            diff_lines = list(
                difflib.unified_diff(
                    [],
                    new_lines_lf,
                    fromfile="/dev/null",
                    tofile=f"b/{clean_new}",
                    lineterm="",
                )
            )
            additions = len(new_lines_lf)
            total_additions += additions
            if diff_lines:
                diff_chunks.append("\n".join(diff_lines))
            final_files.append((clean_new, new_content, "100644"))
            files_summary.append(
                {
                    "path": clean_new,
                    "action": "created",
                    "mode": "100644",
                    "edits_applied": 1,
                    "old_lines": 0,
                    "new_lines": len(new_lines_lf),
                    "additions": additions,
                    "deletions": 0,
                }
            )

        for clean_del in clean_deletes:
            diff_chunks.append(f"--- a/{clean_del}\n+++ /dev/null")
            files_summary.append(
                {
                    "path": clean_del,
                    "action": "deleted",
                    "mode": tree_index.get(clean_del, {}).get("mode", "100644"),
                    "edits_applied": 1,
                    "old_lines": None,
                    "new_lines": 0,
                    "additions": 0,
                    "deletions": 0,
                }
            )

        if not any_net_change:
            return (
                {
                    "isError": True,
                    "error": "Patches produced no net changes across any file; commit aborted.",
                },
                False,
            )

        if not skip_syntax_check:
            if syntax_err := await _validate_files_syntax([(cp, ft) for cp, ft, _ in final_files]):
                return syntax_err, False

        combined_diff = (
            truncate_text("\n".join(diff_chunks), max_chars=_default_diff_chars()) if (dry_run or include_diff) else ""
        )
        if dry_run:
            dry_out: dict[str, Any] = {
                "dry_run": True,
                "branch": branch,
                "base_commit_sha": parent_commit_sha,
                "files_summary": files_summary,
                "diff_preview": combined_diff,
            }
            if create_paths:
                dry_out["files_to_create"] = list(create_paths.keys())
            if clean_deletes:
                dry_out["files_to_delete"] = clean_deletes
            if patch_warnings:
                dry_out["warnings"] = patch_warnings
            return _with_rate_limit_warning(dry_out), False

        blob_sem = asyncio.Semaphore(4)

        async def _create_patch_blob(clean_path: str, final_text: str, mode: str) -> dict[str, Any]:
            async with blob_sem:
                blob = await _gh_request(
                    "POST",
                    f"{repo_base}/git/blobs",
                    json={"content": final_text, "encoding": "utf-8"},
                )
                return {
                    "path": clean_path,
                    "mode": mode,
                    "type": "blob",
                    "sha": blob["sha"],
                }

        tree_entries: list[dict[str, Any]] = list(
            await asyncio.gather(
                *(_create_patch_blob(cp, ft, m) for cp, ft, m in final_files),
            )
        )
        for clean_del in clean_deletes:
            tree_entries.append(
                {
                    "path": clean_del,
                    "mode": tree_index.get(clean_del, {}).get("mode", "100644"),
                    "type": "blob",
                    "sha": None,
                }
            )

        new_tree = await _gh_request(
            "POST",
            f"{repo_base}/git/trees",
            json={"base_tree": base_tree_sha, "tree": tree_entries},
        )
        new_commit = await _gh_request(
            "POST",
            f"{repo_base}/git/commits",
            json={
                "message": message,
                "tree": new_tree["sha"],
                "parents": [parent_commit_sha],
            },
        )
        try:
            await _gh_request(
                "PATCH",
                f"{repo_base}/git/refs/heads/{encoded_branch}",
                json={"sha": new_commit["sha"]},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 422 and not expected_sha:
                return None, True
            raise

        commit_sha = new_commit["sha"]
        html_url = new_commit.get("html_url", "")
        out_payload: dict[str, Any] = {
            "dry_run": False,
            "branch": branch,
            "base_commit_sha": parent_commit_sha,
            "commit_sha": commit_sha,
            "files_updated": unique_paths,
            "files_summary": files_summary,
            "html_url": html_url,
            "change_receipt": _build_change_receipt(
                action="patch_files",
                owner=owner,
                repo=repo,
                branch=branch,
                commit_sha=commit_sha,
                base_commit_sha=parent_commit_sha,
                files_changed=len(files_summary),
                additions=total_additions,
                deletions=total_deletions,
                html_url=html_url,
                summary_line=(
                    f"{owner}/{repo}@{branch} ({commit_sha[:7]}): "
                    f"{len(files_summary)} file(s), +{total_additions}/-{total_deletions}"
                ),
            ),
        }
        if create_paths:
            out_payload["files_created"] = list(create_paths.keys())
        if clean_deletes:
            out_payload["files_deleted"] = clean_deletes
        if include_diff:
            out_payload["diff_preview"] = combined_diff
        if patch_warnings:
            out_payload["warnings"] = patch_warnings
        return _with_rate_limit_warning(out_payload), False

    try:
        lock_ctx: Any = nullcontext() if dry_run else _get_branch_write_lock(owner, repo, branch)
        async with lock_ctx:
            for attempt in range(2):
                res_payload, should_retry = await _execute_patch_once()
                if should_retry and attempt == 0:
                    continue
                if res_payload is not None:
                    return res_payload
                break
        return {
            "isError": True,
            "error": f"Branch '{branch}' advanced concurrently (HTTP 422) after retry; re-read target files and retry.",
        }
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Create Pull Request (Write)", **WRITE_ANNOTATIONS})
async def gh_create_pull_request(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    title: Annotated[str, Field(description="Pull request title.")],
    head: Annotated[str, Field(description="Source branch containing the changes (e.g. 'feat/my-branch').")],
    base: Annotated[str, Field(description="Target base branch to merge into (e.g. 'main').")],
    body: Annotated[str, Field(description="Optional Markdown description of the pull request.")] = "",
    draft: Annotated[bool, Field(description="Set true to open as a draft pull request (default false).")] = False,
) -> dict:
    """Open a Pull Request on GitHub."""
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    try:
        res = await _gh_request(
            "POST",
            f"{_repo_api(owner, repo)}/pulls",
            json={"title": title, "head": head, "base": base, "body": body, "draft": draft},
        )
        return _with_rate_limit_warning(
            {
                "number": res["number"],
                "state": res["state"],
                "html_url": res["html_url"],
                "change_receipt": _build_change_receipt(
                    action="create_pull_request",
                    owner=owner,
                    repo=repo,
                    number=res["number"],
                    html_url=res["html_url"],
                    summary_line=f"{owner}/{repo} PR #{res['number']} ({head} -> {base}): {title}",
                ),
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Create Branch (Write)", **WRITE_ANNOTATIONS})
async def gh_create_branch(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    new_branch: Annotated[str, Field(description="Name of the new branch to create (e.g. 'feat/add-feature').")],
    from_branch: Annotated[
        str, Field(description="Base branch to branch from. Defaults to the repository's default branch.")
    ] = "",
) -> dict:
    """Create a new Git branch from default branch or specified base branch."""
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    new_branch, new_err = _validate_ref_name(new_branch, "new_branch")
    if new_err:
        return {"isError": True, "error": new_err}
    if from_branch.strip():
        from_branch, from_err = _validate_ref_name(from_branch, "from_branch")
        if from_err:
            return {"isError": True, "error": from_err}
    repo_base = _repo_api(owner, repo)
    try:
        if not from_branch:
            meta = await _gh_request("GET", repo_base)
            from_branch = meta["default_branch"]
        ref_data = await _gh_request("GET", f"{repo_base}/git/ref/heads/{_encode_ref_path(from_branch)}")
        sha = ref_data["object"]["sha"]
        res = await _gh_request(
            "POST",
            f"{repo_base}/git/refs",
            json={"ref": f"refs/heads/{new_branch}", "sha": sha},
        )
        branch_sha = res["object"]["sha"]
        html_url = f"https://github.com/{owner}/{repo}/tree/{quote(new_branch, safe='/')}"
        return _with_rate_limit_warning(
            {
                "branch": new_branch,
                "from_branch": from_branch,
                "sha": branch_sha,
                "change_receipt": _build_change_receipt(
                    action="create_branch",
                    owner=owner,
                    repo=repo,
                    branch=new_branch,
                    commit_sha=branch_sha,
                    html_url=html_url,
                    summary_line=f"{owner}/{repo}: created branch {new_branch} from {from_branch} ({branch_sha[:7]})",
                ),
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Push Multiple Files in One Commit (Write)", **WRITE_ANNOTATIONS})
async def gh_push_multiple_files(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    branch: Annotated[str, Field(description="Target branch name to commit to.")],
    file_paths: Annotated[
        list[str],
        Field(description="Parallel list of repository-relative file paths to create or replace (no leading slash)."),
    ],
    file_contents: Annotated[
        list[str], Field(description="Parallel list of full UTF-8 file contents matching file_paths order.")
    ],
    message: Annotated[str, Field(description="Git commit message for the atomic commit.")],
    delete_paths: Annotated[
        list[str] | None,
        Field(description="Optional list of repository-relative file paths to delete in the same commit."),
    ] = None,
    allow_large_overwrite: Annotated[
        bool, Field(description="Set true to bypass the large-file overwrite/shrink guard (>= 20KB, default false).")
    ] = False,
    expected_head_sha: Annotated[
        str, Field(description="Optional expected branch HEAD commit SHA for optimistic locking.")
    ] = "",
    dry_run: Annotated[
        bool,
        Field(description="Set true to validate and preview affected files without creating a commit (default false)."),
    ] = False,
    skip_syntax_check: Annotated[
        bool,
        Field(
            description="Set true to bypass lightweight server-side syntax validation (.py/.json/.toml/.yml/.sh) before committing (default false)."
        ),
    ] = False,
) -> dict:
    """Create, replace, or delete multiple files in a single atomic commit using Git Data API.
    Pass delete_paths to remove or atomically rename/split files in the same commit.
    For partial edits to existing medium/large files, prefer gh_patch_files.
    Note: uses parallel flat lists file_paths & file_contents for strict JSON Schema compatibility.
    Ask for confirmation before committing directly to main/default branches or deleting files (delete_paths); feature-branch commits can run directly (or pass dry_run=True to preview).
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    branch, branch_err = _validate_ref_name(branch, "branch")
    if branch_err:
        return {"isError": True, "error": branch_err}
    if len(file_paths) != len(file_contents):
        return _format_array_length_mismatch([("file_paths", file_paths), ("file_contents", file_contents)])

    clean_updates: list[str] = []
    for raw_path in file_paths:
        clean_path, path_err = _validate_repo_path(raw_path)
        if path_err:
            return {"isError": True, "error": path_err}
        clean_updates.append(clean_path)

    if len(set(clean_updates)) != len(clean_updates):
        return {"isError": True, "error": "Duplicate paths in file_paths are not allowed."}

    clean_deletes: list[str] = []
    for raw_del in delete_paths or []:
        clean_del, path_err = _validate_repo_path(raw_del)
        if path_err:
            return {"isError": True, "error": path_err}
        if clean_del not in clean_deletes:
            clean_deletes.append(clean_del)

    if not clean_updates and not clean_deletes:
        return {
            "isError": True,
            "error": "Provide at least one file in file_paths or delete_paths.",
        }

    overlap = set(clean_updates) & set(clean_deletes)
    if overlap:
        return {
            "isError": True,
            "error": f"Paths cannot appear in both file_paths and delete_paths: {sorted(overlap)}.",
        }

    if not skip_syntax_check and clean_updates:
        if syntax_err := await _validate_files_syntax(list(zip(clean_updates, file_contents, strict=True))):
            return syntax_err

    repo_base = _repo_api(owner, repo)
    encoded_branch = _encode_ref_path(branch)
    expected_sha = expected_head_sha.strip()

    async def _execute_push_once() -> tuple[dict[str, Any] | None, bool]:
        ref_data = await _gh_request("GET", f"{repo_base}/git/ref/heads/{encoded_branch}")
        parent_commit_sha = ref_data["object"]["sha"]
        if expected_sha and parent_commit_sha != expected_sha:
            return (
                {
                    "isError": True,
                    "error": (
                        f"Branch '{branch}' head SHA mismatch: expected '{expected_sha}', "
                        f"got '{parent_commit_sha}'. Re-fetch branch state before pushing."
                    ),
                },
                False,
            )
        commit_data = await _gh_request("GET", f"{repo_base}/git/commits/{parent_commit_sha}")
        base_tree_sha = commit_data["tree"]["sha"]

        tree_index, tree_truncated = await _fetch_tree_index(owner, repo, base_tree_sha)
        if clean_deletes and not tree_truncated:
            for clean_del in clean_deletes:
                if clean_del not in tree_index:
                    return (
                        {
                            "isError": True,
                            "error": f"Cannot delete '{clean_del}': file does not exist on branch '{branch}'.",
                        },
                        False,
                    )

        if not allow_large_overwrite:
            for clean_path, content in zip(clean_updates, file_contents, strict=True):
                orig_size: int | None = None
                if clean_path in tree_index:
                    orig_size = int(tree_index[clean_path].get("size") or 0)
                elif tree_truncated:
                    try:
                        meta = await _gh_request(
                            "GET",
                            f"{repo_base}/contents/{encode_github_path(clean_path)}",
                            params={"ref": parent_commit_sha},
                        )
                        if isinstance(meta, dict):
                            orig_size = int(meta.get("size") or 0)
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code != 404:
                            raise
                if orig_size is not None and orig_size >= LARGE_FILE_SHRINK_BYTES:
                    if guard_err := _check_large_overwrite_guard(
                        clean_path,
                        orig_bytes=orig_size,
                        orig_text=None,
                        new_content=content,
                    ):
                        return ({"isError": True, "error": guard_err}, False)

        if dry_run:
            return (
                _with_rate_limit_warning(
                    {
                        "dry_run": True,
                        "repo": f"{owner}/{repo}",
                        "branch": branch,
                        "base_commit_sha": parent_commit_sha,
                        "files_to_update": clean_updates,
                        "files_to_delete": clean_deletes,
                        "tree_truncated": tree_truncated,
                    }
                ),
                False,
            )

        blob_sem = asyncio.Semaphore(4)

        async def _create_push_blob(clean_path: str, content: str) -> dict[str, Any]:
            async with blob_sem:
                blob = await _gh_request(
                    "POST",
                    f"{repo_base}/git/blobs",
                    json={"content": content, "encoding": "utf-8"},
                )
                return {
                    "path": clean_path,
                    "mode": tree_index.get(clean_path, {}).get("mode", "100644"),
                    "type": "blob",
                    "sha": blob["sha"],
                }

        tree_entries: list[dict] = list(
            await asyncio.gather(
                *(_create_push_blob(cp, ct) for cp, ct in zip(clean_updates, file_contents, strict=True)),
            )
        )

        for clean_del in clean_deletes:
            tree_entries.append(
                {
                    "path": clean_del,
                    "mode": tree_index.get(clean_del, {}).get("mode", "100644"),
                    "type": "blob",
                    "sha": None,
                }
            )

        new_tree = await _gh_request(
            "POST",
            f"{repo_base}/git/trees",
            json={"base_tree": base_tree_sha, "tree": tree_entries},
        )
        new_commit = await _gh_request(
            "POST",
            f"{repo_base}/git/commits",
            json={
                "message": message,
                "tree": new_tree["sha"],
                "parents": [parent_commit_sha],
            },
        )
        try:
            await _gh_request(
                "PATCH",
                f"{repo_base}/git/refs/heads/{encoded_branch}",
                json={"sha": new_commit["sha"]},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 422 and not expected_sha:
                return None, True
            raise

        commit_sha = new_commit["sha"]
        html_url = new_commit.get("html_url", "")
        summary_parts: list[str] = []
        if clean_updates:
            summary_parts.append(f"updated {len(clean_updates)} file(s)")
        if clean_deletes:
            summary_parts.append(f"deleted {len(clean_deletes)} file(s)")
        summary_detail = ", ".join(summary_parts) or "no file changes"
        result: dict = {
            "branch": branch,
            "commit_sha": commit_sha,
            "files_updated": clean_updates,
            "html_url": html_url,
            "change_receipt": _build_change_receipt(
                action="push_multiple_files",
                owner=owner,
                repo=repo,
                branch=branch,
                commit_sha=commit_sha,
                base_commit_sha=parent_commit_sha,
                files_changed=len(clean_updates) + len(clean_deletes),
                html_url=html_url,
                summary_line=f"{owner}/{repo}@{branch} ({commit_sha[:7]}): {summary_detail}",
            ),
        }
        if clean_deletes:
            result["files_deleted"] = clean_deletes
        return _with_rate_limit_warning(result), False

    try:
        lock_ctx: Any = nullcontext() if dry_run else _get_branch_write_lock(owner, repo, branch)
        async with lock_ctx:
            for attempt in range(2):
                res_payload, should_retry = await _execute_push_once()
                if should_retry and attempt == 0:
                    continue
                if res_payload is not None:
                    return res_payload
                break
        return {
            "isError": True,
            "error": f"Branch '{branch}' advanced concurrently (HTTP 422) after retry; re-fetch branch state and retry.",
        }
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Create Issue (Write)", **WRITE_ANNOTATIONS})
async def gh_create_issue(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    title: Annotated[str, Field(description="Issue title.")],
    body: Annotated[str, Field(description="Optional Markdown body of the issue.")] = "",
    labels: Annotated[
        list[str] | None, Field(description="Optional list of label names to attach to the issue.")
    ] = None,
) -> dict:
    """Open a new GitHub Issue."""
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    try:
        payload: dict = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels
        res = await _gh_request("POST", f"{_repo_api(owner, repo)}/issues", json=payload)
        return _with_rate_limit_warning(
            {
                "number": res["number"],
                "state": res["state"],
                "html_url": res["html_url"],
                "change_receipt": _build_change_receipt(
                    action="create_issue",
                    owner=owner,
                    repo=repo,
                    number=res["number"],
                    html_url=res["html_url"],
                    summary_line=f"{owner}/{repo} Issue #{res['number']}: {title}",
                ),
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Comment on Issue or PR (Write)", **WRITE_ANNOTATIONS})
async def gh_comment_issue_or_pr(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    issue_number: Annotated[int, Field(description="Issue or pull request number to comment on.")],
    body: Annotated[str, Field(description="Markdown comment text to post.")],
) -> dict:
    """Post a comment on an existing Issue or Pull Request."""
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    try:
        res = await _gh_request(
            "POST",
            f"{_repo_api(owner, repo)}/issues/{issue_number}/comments",
            json={"body": body},
        )
        return _with_rate_limit_warning(
            {
                "id": res["id"],
                "html_url": res["html_url"],
                "change_receipt": _build_change_receipt(
                    action="comment_issue_or_pr",
                    owner=owner,
                    repo=repo,
                    number=issue_number,
                    comment_id=res["id"],
                    html_url=res["html_url"],
                    summary_line=f"{owner}/{repo} #{issue_number}: posted comment {res['id']}",
                ),
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


# ==================== BM25 隐藏只读/下载工具（15 个） ====================


@mcp.tool(annotations={"title": "Get Repository Info", **READ_ANNOTATIONS})
async def gh_get_repo_info(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
) -> dict:
    """Get metadata for a GitHub repository including visibility, stars, language, default branch, and permissions.
    Keywords: github repo info metadata stars license default branch visibility.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    try:
        r = await _gh_request("GET", _repo_api(owner, repo))
        return _with_rate_limit_warning(
            {
                "full_name": r["full_name"],
                "private": r["private"],
                "description": r.get("description") or "",
                "default_branch": r["default_branch"],
                "language": r.get("language") or "",
                "stargazers_count": r.get("stargazers_count", 0),
                "forks_count": r.get("forks_count", 0),
                "open_issues_count": r.get("open_issues_count", 0),
                "license": (r.get("license") or {}).get("spdx_id") if r.get("license") else "",
                "permissions": r.get("permissions") or {},
                "html_url": r["html_url"],
                "updated_at": r["updated_at"],
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "List Repository Branches", **READ_ANNOTATIONS})
async def gh_list_branches(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    limit: Annotated[int, Field(description="Maximum branches to return (1-100, default 30).")] = 30,
) -> dict:
    """List branches of a GitHub repository.
    Keywords: github list branches refs heads.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    try:
        per_page = max(1, min(limit, 100))
        data = await _gh_request("GET", f"{_repo_api(owner, repo)}/branches", params={"per_page": per_page})
        branches = [
            {"name": b["name"], "sha": b["commit"]["sha"], "protected": bool(b.get("protected", False))}
            for b in data[:per_page]
        ]
        return _with_rate_limit_warning({"repo": f"{owner}/{repo}", "count": len(branches), "branches": branches})
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "List Repository Commits", **READ_ANNOTATIONS})
async def gh_list_commits(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    ref: Annotated[str, Field(description="Optional branch, tag, or commit SHA to start listing from.")] = "",
    path: Annotated[str, Field(description="Optional file or directory path filter.")] = "",
    limit: Annotated[int, Field(description="Maximum commits to return (1-50, default 20).")] = 20,
) -> dict:
    """List recent commits for a repository branch/tag/SHA, optionally filtered by file path.
    Keywords: github list commits history log changes author.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    try:
        per_page = max(1, min(limit, 100))
        params: dict = {"per_page": per_page}
        if ref:
            params["sha"] = ref
        if path:
            params["path"] = path.lstrip("/")
        data = await _gh_request("GET", f"{_repo_api(owner, repo)}/commits", params=params)
        commits = [
            {
                "sha": c["sha"],
                "short_sha": c["sha"][:7],
                "message": ((c["commit"].get("message") or "").splitlines() or [""])[0],
                "author": (c["commit"].get("author") or {}).get("name", ""),
                "date": (c["commit"].get("author") or {}).get("date", ""),
                "html_url": c.get("html_url", ""),
            }
            for c in data[:per_page]
        ]
        return _with_rate_limit_warning({"repo": f"{owner}/{repo}", "count": len(commits), "commits": commits})
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Get Commit Diff", **READ_ANNOTATIONS})
async def gh_get_commit_diff(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    sha: Annotated[str, Field(description="Full or short commit SHA to inspect.")],
    max_chars: Annotated[int | None, Field(description="Optional character cap for the returned diff text.")] = None,
) -> dict:
    """Get changed files and truncated patches for a specific commit SHA or ref (accepts full/short SHA, branch name such as 'main', or 'HEAD').
    Keywords: github commit diff patch changes inspect.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    try:
        c = await _gh_request("GET", f"{_repo_api(owner, repo)}/commits/{encode_github_segment(sha)}")
        files_out = _apply_diff_budget(c.get("files", []), max_chars)
        return _with_rate_limit_warning(
            {
                "sha": c["sha"],
                "message": c["commit"].get("message", ""),
                "stats": c.get("stats") or {},
                "files": files_out,
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Compare Branches or Commits", **READ_ANNOTATIONS})
async def gh_compare_commits(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    base: Annotated[str, Field(description="Base branch, tag, or commit SHA.")],
    head: Annotated[str, Field(description="Head branch, tag, or commit SHA to compare against base.")],
    max_chars: Annotated[int | None, Field(description="Optional character cap for the returned diff text.")] = None,
) -> dict:
    """Compare two branches, tags, or commits (base...head) and show changed files with truncated patches.
    Keywords: github compare branches commits diff ahead behind.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    try:
        res = await _gh_request(
            "GET",
            f"{_repo_api(owner, repo)}/compare/{encode_github_segment(base)}...{encode_github_segment(head)}",
        )
        files_out = _apply_diff_budget(res.get("files", []), max_chars)
        return _with_rate_limit_warning(
            {
                "status": res.get("status", ""),
                "ahead_by": res.get("ahead_by", 0),
                "behind_by": res.get("behind_by", 0),
                "total_commits": res.get("total_commits", 0),
                "html_url": res.get("html_url", ""),
                "files": files_out,
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "List Repository Issues", **READ_ANNOTATIONS})
async def gh_list_issues(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    state: Annotated[
        Literal["open", "closed", "all"],
        Field(description="Issue state filter: 'open', 'closed', or 'all' (default 'open')."),
    ] = "open",
    limit: Annotated[int, Field(description="Maximum issues to return (1-50, default 20).")] = 20,
) -> dict:
    """List issues (excluding pull requests) in a GitHub repository.
    Keywords: github list issues bug tickets open closed.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    repo_base = _repo_api(owner, repo)
    try:
        target_limit = max(1, min(limit, 100))
        per_page = min(100, max(target_limit * 3, 30))
        issues: list[dict] = []
        for page in range(1, 4):
            data = await _gh_request(
                "GET",
                f"{repo_base}/issues",
                params={"state": state, "per_page": per_page, "page": page},
            )
            if not isinstance(data, list) or not data:
                break
            for i in data:
                if "pull_request" in i:
                    continue
                issues.append(
                    {
                        "number": i["number"],
                        "title": i["title"],
                        "state": i["state"],
                        "author": (i.get("user") or {}).get("login", ""),
                        "labels": [lb["name"] for lb in i.get("labels", [])],
                        "comments": i.get("comments", 0),
                        "updated_at": i.get("updated_at", ""),
                        "html_url": i["html_url"],
                    }
                )
                if len(issues) >= target_limit:
                    break
            if len(issues) >= target_limit or len(data) < per_page:
                break
        return _with_rate_limit_warning({"repo": f"{owner}/{repo}", "count": len(issues), "issues": issues})
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Get Issue Detail & Comments", **READ_ANNOTATIONS})
async def gh_get_issue(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    issue_number: Annotated[int, Field(description="Issue number to retrieve.")],
) -> dict:
    """Get full details and comments of a GitHub Issue.
    Keywords: github issue detail comments thread body.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    repo_base = _repo_api(owner, repo)
    try:
        issue, comments = await asyncio.gather(
            _gh_request("GET", f"{repo_base}/issues/{issue_number}"),
            _gh_request(
                "GET",
                f"{repo_base}/issues/{issue_number}/comments",
                params={"per_page": 50},
            ),
        )
        return _with_rate_limit_warning(
            {
                "number": issue["number"],
                "title": issue["title"],
                "state": issue["state"],
                "author": (issue.get("user") or {}).get("login", ""),
                "body": truncate_text(issue.get("body") or "", max_chars=8000),
                "html_url": issue["html_url"],
                "comments": [
                    {
                        "id": cm["id"],
                        "author": (cm.get("user") or {}).get("login", ""),
                        "created_at": cm.get("created_at", ""),
                        "body": truncate_text(cm.get("body") or "", max_chars=4000),
                    }
                    for cm in comments
                ],
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "List Pull Requests", **READ_ANNOTATIONS})
async def gh_list_pull_requests(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    state: Annotated[
        Literal["open", "closed", "all"],
        Field(description="Pull request state filter: 'open', 'closed', or 'all' (default 'open')."),
    ] = "open",
    limit: Annotated[int, Field(description="Maximum pull requests to return (1-50, default 20).")] = 20,
) -> dict:
    """List Pull Requests in a GitHub repository.
    Keywords: github list pull requests pr open merged.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    try:
        per_page = max(1, min(limit, 100))
        data = await _gh_request(
            "GET",
            f"{_repo_api(owner, repo)}/pulls",
            params={"state": state, "per_page": per_page},
        )
        prs = [
            {
                "number": p["number"],
                "title": p["title"],
                "state": p["state"],
                "draft": bool(p.get("draft", False)),
                "author": (p.get("user") or {}).get("login", ""),
                "head": p["head"]["ref"],
                "base": p["base"]["ref"],
                "updated_at": p.get("updated_at", ""),
                "html_url": p["html_url"],
            }
            for p in data[:per_page]
        ]
        return _with_rate_limit_warning({"repo": f"{owner}/{repo}", "count": len(prs), "pull_requests": prs})
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Get Pull Request Detail & Diff", **READ_ANNOTATIONS})
async def gh_get_pull_request_detail(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    pr_number: Annotated[int, Field(description="Pull request number to inspect.")],
    include_files: Annotated[
        bool, Field(description="Whether to include changed file list and patches (default true).")
    ] = True,
    max_patch_chars: Annotated[
        int | None, Field(description="Optional character cap for combined file patches.")
    ] = None,
    include_comments: Annotated[
        bool, Field(description="Whether to include issue and review comments (default true).")
    ] = True,
) -> dict:
    """Get Pull Request metadata, description, changed files with truncated patches, and review/discussion comments.
    Keywords: github pull request pr detail files diff patch reviews comments feedback discussion.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    repo_base = _repo_api(owner, repo)
    try:
        pr = await _gh_request("GET", f"{repo_base}/pulls/{pr_number}")
        head_sha = (pr.get("head") or {}).get("sha", "")
        out: dict = {
            "number": pr["number"],
            "title": pr["title"],
            "state": pr["state"],
            "merged": bool(pr.get("merged", False)),
            "head": pr["head"]["ref"],
            "head_sha": head_sha,
            "base": pr["base"]["ref"],
            "mergeable_state": pr.get("mergeable_state") or "",
            "author": (pr.get("user") or {}).get("login", ""),
            "body": truncate_text(pr.get("body") or "", max_chars=8000),
            "additions": pr.get("additions", 0),
            "deletions": pr.get("deletions", 0),
            "changed_files": pr.get("changed_files", 0),
            "html_url": pr["html_url"],
        }

        async def _fetch_ci_runs_best_effort() -> list[dict]:
            if not head_sha:
                return []
            try:
                runs_data = await _gh_request(
                    "GET",
                    f"{repo_base}/actions/runs",
                    params={"head_sha": head_sha, "per_page": 10},
                )
                return [
                    {
                        "id": run["id"],
                        "name": run.get("name") or "",
                        "status": run.get("status") or "",
                        "conclusion": run.get("conclusion") or "",
                        "html_url": run.get("html_url") or "",
                    }
                    for run in (runs_data.get("workflow_runs") or [])[:10]
                ]
            except Exception:
                return []

        tasks: dict[str, Any] = {"ci_runs": _fetch_ci_runs_best_effort()}
        if include_files:
            tasks["files"] = _gh_request("GET", f"{repo_base}/pulls/{pr_number}/files", params={"per_page": 100})
        if include_comments:
            tasks["reviews"] = _gh_request("GET", f"{repo_base}/pulls/{pr_number}/reviews", params={"per_page": 100})
            tasks["review_comments"] = _gh_request(
                "GET", f"{repo_base}/pulls/{pr_number}/comments", params={"per_page": 100}
            )
            tasks["issue_comments"] = _gh_request(
                "GET", f"{repo_base}/issues/{pr_number}/comments", params={"per_page": 100}
            )

        keys = list(tasks.keys())
        gathered = await asyncio.gather(*(tasks[k] for k in keys))
        results_map = dict(zip(keys, gathered, strict=True))

        if results_map.get("ci_runs"):
            out["ci_runs"] = results_map["ci_runs"]

        if include_files:
            out["files"] = _apply_diff_budget(results_map["files"], max_patch_chars)
        if include_comments:
            reviews_raw = [
                rv
                for rv in results_map["reviews"]
                if (rv.get("body") or "").strip() or rv.get("state") in {"CHANGES_REQUESTED", "APPROVED"}
            ]
            review_comments_raw = results_map["review_comments"]
            issue_comments_raw = results_map["issue_comments"]
            if len(reviews_raw) > 30 or len(review_comments_raw) > 30 or len(issue_comments_raw) > 30:
                out["comments_truncated"] = True
            out["reviews"] = [
                {
                    "id": rv["id"],
                    "author": (rv.get("user") or {}).get("login", ""),
                    "state": rv.get("state", ""),
                    "submitted_at": rv.get("submitted_at", ""),
                    "body": truncate_text((rv.get("body") or "").strip(), max_chars=2000),
                }
                for rv in reviews_raw[-30:]
            ]
            out["review_comments"] = [
                {
                    "id": cm["id"],
                    "author": (cm.get("user") or {}).get("login", ""),
                    "path": cm.get("path", ""),
                    "line": cm.get("line") if cm.get("line") is not None else cm.get("original_line"),
                    "side": cm.get("side", ""),
                    "in_reply_to_id": cm.get("in_reply_to_id"),
                    "diff_hunk": truncate_text(cm.get("diff_hunk") or "", max_chars=400),
                    "body": truncate_text(cm.get("body") or "", max_chars=2000),
                    "created_at": cm.get("created_at", ""),
                }
                for cm in review_comments_raw[-30:]
            ]
            out["issue_comments"] = [
                {
                    "id": cm["id"],
                    "author": (cm.get("user") or {}).get("login", ""),
                    "created_at": cm.get("created_at", ""),
                    "body": truncate_text(cm.get("body") or "", max_chars=2000),
                }
                for cm in issue_comments_raw[-30:]
            ]
        return _with_rate_limit_warning(out)
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "List Releases", **READ_ANNOTATIONS})
async def gh_list_releases(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    limit: Annotated[int, Field(description="Maximum releases to return (1-30, default 10).")] = 10,
) -> dict:
    """List releases and release assets for a GitHub repository.
    Keywords: github releases tags versions changelog assets.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    try:
        per_page = max(1, min(limit, 50))
        data = await _gh_request("GET", f"{_repo_api(owner, repo)}/releases", params={"per_page": per_page})
        releases = [
            {
                "tag_name": rel["tag_name"],
                "name": rel.get("name") or rel["tag_name"],
                "prerelease": bool(rel.get("prerelease", False)),
                "published_at": rel.get("published_at", ""),
                "body": truncate_text(rel.get("body") or "", max_chars=2000),
                "html_url": rel["html_url"],
                "assets": [
                    {"name": a["name"], "size": a["size"], "download_url": a["browser_download_url"]}
                    for a in rel.get("assets", [])
                ],
            }
            for rel in data[:per_page]
        ]
        return _with_rate_limit_warning({"repo": f"{owner}/{repo}", "count": len(releases), "releases": releases})
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


_FAILED_CONCLUSIONS = {"failure", "timed_out", "action_required"}


def _serialize_workflow_run(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": run["id"],
        "name": run.get("name") or "",
        "head_branch": run.get("head_branch") or "",
        "head_sha": run.get("head_sha") or "",
        "status": run.get("status") or "",
        "conclusion": run.get("conclusion") or "",
        "event": run.get("event") or "",
        "created_at": run.get("created_at") or "",
        "updated_at": run.get("updated_at") or "",
        "html_url": run.get("html_url") or "",
    }


_CI_LINE_TS_RE = re.compile(r"^(?:\ufeff)?(?:\d{4}-\d{2}-\d{2}T[\d:.]+Z\s+)?")
_CI_POST_NOISE_RE = re.compile(
    r"^(?:##\[group\]Run\s+actions/upload-artifact|##\[group\]Post\s+|Post job cleanup\.$)",
    re.IGNORECASE,
)


def _trim_ci_post_failure_noise(log_text: str) -> str:
    """Strip post-failure artifact upload / runner cleanup noise so truncate_tail keeps real errors."""
    if not log_text:
        return log_text
    lines = log_text.splitlines()
    last_error_idx = -1
    for idx, line in enumerate(lines):
        stripped = _CI_LINE_TS_RE.sub("", line, count=1).lstrip()
        if stripped.startswith("##[error]"):
            last_error_idx = idx

    scan_start = last_error_idx + 1 if last_error_idx >= 0 else 0
    cut_idx: int | None = None
    for idx in range(scan_start, len(lines)):
        stripped = _CI_LINE_TS_RE.sub("", lines[idx], count=1).strip()
        if last_error_idx >= 0:
            if _CI_POST_NOISE_RE.match(stripped):
                cut_idx = idx
                break
        elif stripped.lower() == "post job cleanup.":
            cut_idx = idx
            break

    if cut_idx is None or cut_idx == 0:
        return log_text
    omitted = len(lines) - cut_idx
    trimmed = "\n".join(lines[:cut_idx])
    return f"{trimmed}\n[... omitted {omitted} trailing artifact/cleanup log line(s) ...]"


async def _fetch_run_jobs_summary(
    owner: str,
    repo: str,
    run_id: int,
    *,
    include_failed_logs: bool = True,
    max_log_chars: int = 12000,
    max_log_jobs: int = 3,
    compact: bool = False,
) -> dict[str, Any]:
    data = await _gh_request(
        "GET",
        f"{_repo_api(owner, repo)}/actions/runs/{run_id}/jobs",
        params={"per_page": 100},
    )
    raw_jobs = data.get("jobs", [])
    failed_jobs = [j for j in raw_jobs if (j.get("conclusion") or "").lower() in _FAILED_CONCLUSIONS]
    clamped_budget = max(1000, min(max_log_chars, 40000))
    denom = min(len(failed_jobs), max(1, max_log_jobs)) if failed_jobs else 1
    per_job_budget = max(1000, clamped_budget // denom)
    logs_fetched = 0

    jobs_out: list[dict[str, Any]] = []
    for j in raw_jobs:
        conclusion = j.get("conclusion") or ""
        if compact:
            jobs_out.append(
                {
                    "name": j.get("name") or "",
                    "status": j.get("status") or "",
                    "conclusion": conclusion,
                }
            )
            continue
        steps = [
            {
                "number": s.get("number", 0),
                "name": s.get("name") or "",
                "status": s.get("status") or "",
                "conclusion": s.get("conclusion") or "",
            }
            for s in (j.get("steps") or [])
        ]
        job_entry: dict[str, Any] = {
            "id": j["id"],
            "name": j.get("name") or "",
            "status": j.get("status") or "",
            "conclusion": conclusion,
            "html_url": j.get("html_url") or "",
            "steps": steps,
        }
        if include_failed_logs and conclusion.lower() in _FAILED_CONCLUSIONS and logs_fetched < max_log_jobs:
            logs_fetched += 1
            log_text, log_err = await _gh_fetch_job_log(owner, repo, int(j["id"]))
            if log_text is not None:
                cleaned_log = _trim_ci_post_failure_noise(log_text)
                job_entry["log_tail"] = truncate_tail(cleaned_log, max_chars=per_job_budget)
            else:
                job_entry["log_error"] = log_err or "Unable to fetch job logs."
        jobs_out.append(job_entry)

    return {
        "repo": f"{owner}/{repo}",
        "run_id": run_id,
        "total_jobs": data.get("total_count", len(jobs_out)),
        "failed_jobs_count": len(failed_jobs),
        "jobs": jobs_out,
    }


async def _ci_poll_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


@mcp.tool(annotations={"title": "Check CI / Workflow Runs & Failure Logs", **READ_ANNOTATIONS})
async def gh_check_ci(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    branch: Annotated[
        str, Field(description="Optional branch name to filter workflow runs (e.g. 'feat/my-change' or 'main').")
    ] = "",
    head_sha: Annotated[
        str, Field(description="Optional exact commit SHA to track all CI/deploy workflows triggered by that commit.")
    ] = "",
    workflow_name: Annotated[
        str,
        Field(
            description="Optional case-insensitive substring filter on workflow name (e.g. 'CI', 'Deploy', 'Release')."
        ),
    ] = "",
    run_id: Annotated[
        int | None, Field(description="Optional specific workflow run ID to inspect or continue polling.")
    ] = None,
    wait_seconds: Annotated[
        int,
        Field(
            description="Optional server-side polling wait budget in seconds (0-45, default 0). Stays within host 60s timeout; for long workflows (1-15 min), returns in_progress + run_id so you can poll again."
        ),
    ] = 0,
    limit: Annotated[
        int, Field(description="Maximum recent workflow runs to return when run_id is omitted (1-20, default 5).")
    ] = 5,
    include_failed_logs: Annotated[
        bool, Field(description="Whether to automatically fetch trailing logs for failed jobs (default true).")
    ] = True,
    max_log_chars: Annotated[
        int, Field(description="Total character budget for returned failure logs (default 12000).")
    ] = 12000,
) -> dict:
    """Inspect GitHub Actions CI/deploy workflow runs, optionally wait up to 45s for completion, and automatically fetch job steps and trailing failure logs in one call.
    Supports filtering by branch, head_sha, workflow_name (e.g. CI vs Deploy), or polling a specific run_id across turns for long-running workflows.
    Keywords: github actions ci cd deploy workflow status wait poll jobs failure logs check build.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    clean_branch = branch.strip()
    if clean_branch:
        clean_branch, branch_err = _validate_ref_name(clean_branch, "branch")
        if branch_err:
            return {"isError": True, "error": branch_err}
    clean_sha = head_sha.strip()
    clean_wf = workflow_name.strip().lower()
    clamped_wait = max(0, min(wait_seconds, _CI_MAX_WAIT_SECONDS))
    clamped_limit = max(1, min(limit, 20))
    repo_base = _repo_api(owner, repo)
    started = time.monotonic()
    deadline = started + float(clamped_wait)
    poll_idx = 0

    try:
        if run_id is not None:
            while True:
                run_raw = await _gh_request("GET", f"{repo_base}/actions/runs/{run_id}")
                run_item = _serialize_workflow_run(run_raw)
                status = (run_item["status"] or "").lower()
                if status == "completed" or clamped_wait <= 0:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    break
                interval = _CI_POLL_INTERVALS[min(poll_idx, len(_CI_POLL_INTERVALS) - 1)]
                poll_idx += 1
                await _ci_poll_sleep(min(interval, remaining))

            is_done = (run_item["status"] or "").lower() == "completed"
            jobs_info = await _fetch_run_jobs_summary(
                owner,
                repo,
                run_id,
                include_failed_logs=include_failed_logs and is_done,
                max_log_chars=max_log_chars,
            )
            elapsed = round(time.monotonic() - started, 1)
            out: dict[str, Any] = {
                "repo": f"{owner}/{repo}",
                "overall_status": run_item["conclusion"] if is_done and run_item["conclusion"] else run_item["status"],
                "timed_out_waiting": bool(clamped_wait > 0 and not is_done),
                "elapsed_seconds": elapsed,
                "runs": [run_item],
                "inspected_runs": [jobs_info],
            }
            if not is_done:
                out["next_poll_hint"] = (
                    f"Workflow run {run_id} is still {run_item['status']}. "
                    f"Call gh_check_ci(owner='{owner}', repo='{repo}', run_id={run_id}, wait_seconds=45) to continue waiting."
                )
            return _with_rate_limit_warning(out)

        # List/track mode (branch / head_sha / workflow_name / latest runs)
        async def _fetch_filtered_runs() -> list[dict[str, Any]]:
            params: dict[str, Any] = {"per_page": max(clamped_limit * 3, 20)}
            if clean_branch:
                params["branch"] = clean_branch
            if clean_sha:
                params["head_sha"] = clean_sha
            data = await _gh_request("GET", f"{repo_base}/actions/runs", params=params)
            raw_list = data.get("workflow_runs", [])
            serialized = [_serialize_workflow_run(r) for r in raw_list]
            if clean_wf:
                serialized = [r for r in serialized if clean_wf in (r["name"] or "").lower()]
            return serialized

        runs: list[dict[str, Any]] = []
        tracked_runs: list[dict[str, Any]] = []
        while True:
            runs = await _fetch_filtered_runs()
            if runs:
                if clean_sha:
                    tracked_runs = runs[:clamped_limit]
                elif clean_branch:
                    latest_sha = runs[0].get("head_sha") or ""
                    if latest_sha:
                        tracked_runs = [r for r in runs if r.get("head_sha") == latest_sha][:clamped_limit]
                    else:
                        tracked_runs = runs[:1]
                else:
                    seen_wf_branch: set[tuple[str, str]] = set()
                    latest_per_wf: list[dict[str, Any]] = []
                    for r in runs:
                        key = (r.get("name") or "", r.get("head_branch") or "")
                        if key not in seen_wf_branch:
                            seen_wf_branch.add(key)
                            latest_per_wf.append(r)
                            if len(latest_per_wf) >= clamped_limit:
                                break
                    tracked_runs = latest_per_wf

                all_completed = all((r["status"] or "").lower() == "completed" for r in tracked_runs)
                if all_completed or clamped_wait <= 0:
                    break
            else:
                if clamped_wait <= 0 or (not clean_sha and not clean_branch):
                    break
                if (time.monotonic() - started) >= min(float(clamped_wait), _CI_STARTUP_GRACE_SECONDS):
                    break

            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                break
            interval = _CI_POLL_INTERVALS[min(poll_idx, len(_CI_POLL_INTERVALS) - 1)]
            poll_idx += 1
            await _ci_poll_sleep(min(interval, remaining))

        elapsed = round(time.monotonic() - started, 1)
        if not tracked_runs:
            return _with_rate_limit_warning(
                {
                    "repo": f"{owner}/{repo}",
                    "overall_status": "no_runs",
                    "timed_out_waiting": False,
                    "elapsed_seconds": elapsed,
                    "runs": [],
                    "inspected_runs": [],
                    "note": "No matching GitHub Actions workflow runs found for the specified filter.",
                }
            )

        active_runs = [r for r in tracked_runs if (r["status"] or "").lower() != "completed"]
        failed_runs = [r for r in tracked_runs if (r["conclusion"] or "").lower() in _FAILED_CONCLUSIONS]
        if active_runs:
            overall = "in_progress"
        elif failed_runs:
            overall = "failure"
        else:
            overall = tracked_runs[0].get("conclusion") or "completed"

        inspected_runs: list[dict[str, Any]] = []
        if failed_runs:
            per_run_budget = max(2000, max_log_chars // min(len(failed_runs), 2))
            for fr in failed_runs[:2]:
                inspected_runs.append(
                    await _fetch_run_jobs_summary(
                        owner,
                        repo,
                        int(fr["id"]),
                        include_failed_logs=include_failed_logs,
                        max_log_chars=per_run_budget,
                        max_log_jobs=2,
                    )
                )
        elif active_runs:
            for ar in active_runs[:2]:
                inspected_runs.append(
                    await _fetch_run_jobs_summary(
                        owner,
                        repo,
                        int(ar["id"]),
                        include_failed_logs=False,
                        max_log_chars=max_log_chars,
                    )
                )
        else:
            for cr in tracked_runs[:2]:
                inspected_runs.append(
                    await _fetch_run_jobs_summary(
                        owner,
                        repo,
                        int(cr["id"]),
                        include_failed_logs=False,
                        max_log_chars=max_log_chars,
                        compact=True,
                    )
                )

        out = {
            "repo": f"{owner}/{repo}",
            "overall_status": overall,
            "timed_out_waiting": bool(clamped_wait > 0 and active_runs),
            "elapsed_seconds": elapsed,
            "runs": runs[:clamped_limit],
            "tracked_runs_count": len(tracked_runs),
            "inspected_runs": inspected_runs,
        }
        if active_runs:
            first_active = active_runs[0]
            out["next_poll_hint"] = (
                f"{len(active_runs)} workflow run(s) still running (e.g. '{first_active['name']}' run_id={first_active['id']}). "
                f"Call gh_check_ci(owner='{owner}', repo='{repo}', run_id={first_active['id']}, wait_seconds=45) to continue waiting."
            )
        return _with_rate_limit_warning(out)
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "List GitHub Actions Workflow Runs", **READ_ANNOTATIONS})
async def gh_list_workflow_runs(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    limit: Annotated[int, Field(description="Maximum workflow runs to return (1-30, default 10).")] = 10,
    branch: Annotated[str, Field(description="Optional branch name to filter workflow runs.")] = "",
    head_sha: Annotated[str, Field(description="Optional commit SHA to filter workflow runs.")] = "",
) -> dict:
    """List recent GitHub Actions workflow runs and their CI/CD status (for quick CI + failure logs with optional wait, prefer pinned gh_check_ci).
    Keywords: github actions workflow runs ci cd build status history.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    clean_branch = branch.strip()
    if clean_branch:
        clean_branch, branch_err = _validate_ref_name(clean_branch, "branch")
        if branch_err:
            return {"isError": True, "error": branch_err}
    try:
        per_page = max(1, min(limit, 50))
        params: dict[str, Any] = {"per_page": per_page}
        if clean_branch:
            params["branch"] = clean_branch
        if head_sha.strip():
            params["head_sha"] = head_sha.strip()
        data = await _gh_request(
            "GET",
            f"{_repo_api(owner, repo)}/actions/runs",
            params=params,
        )
        runs = [_serialize_workflow_run(run) for run in data.get("workflow_runs", [])[:per_page]]
        return _with_rate_limit_warning(
            {"repo": f"{owner}/{repo}", "total_count": data.get("total_count", len(runs)), "runs": runs}
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Get Workflow Run Jobs & Failure Logs", **READ_ANNOTATIONS})
async def gh_get_workflow_run_jobs(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    run_id: Annotated[int, Field(description="GitHub Actions workflow run ID (from gh_list_workflow_runs).")],
    include_failed_logs: Annotated[
        bool, Field(description="Whether to fetch tail logs for failed jobs (default true).")
    ] = True,
    max_log_chars: Annotated[
        int, Field(description="Maximum characters returned per failed job log (default 12000).")
    ] = 12000,
) -> dict:
    """Inspect jobs, step results, and trailing failure logs for a specific GitHub Actions workflow run ID.
    Keywords: github actions workflow run jobs steps failure logs ci cd error debug traceback.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    try:
        summary = await _fetch_run_jobs_summary(
            owner,
            repo,
            run_id,
            include_failed_logs=include_failed_logs,
            max_log_chars=max_log_chars,
        )
        return _with_rate_limit_warning(summary)
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Get Repository Archive Download URL", **READ_ANNOTATIONS})
async def gh_get_archive_download_url(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    ref: Annotated[
        str, Field(description="Branch, tag, or commit SHA. Defaults to the repository's default branch.")
    ] = "",
    archive_format: Annotated[
        Literal["zipball", "tarball"], Field(description="Archive format: 'zipball' (default) or 'tarball'.")
    ] = "zipball",
) -> dict:
    """Generate a direct zip/tarball download URL (including short-lived signed URL for private repos) plus git clone / curl commands.
    Keywords: github download code zip zipball tarball archive clone export repository.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    repo_base = _repo_api(owner, repo)
    try:
        meta = await _gh_request("GET", repo_base)
        target_ref = ref.strip() or meta["default_branch"]
        is_private = bool(meta.get("private", False))
        encoded_ref = _encode_ref_path(target_ref)
        api_base = os.getenv("GITHUB_API_BASE_URL", "https://api.github.com").strip().rstrip("/")

        client, err = _get_gh_client()
        if err or client is None:
            return {"isError": True, "error": err or "GitHub client unavailable."}

        signed_url = ""
        resp = await client.get(
            f"{repo_base}/{archive_format}/{encoded_ref}",
            follow_redirects=False,
        )
        _record_rate_limit_headers(resp)
        if resp.status_code in {301, 302, 303, 307, 308} and resp.headers.get("Location"):
            signed_url = resp.headers["Location"]
        elif resp.status_code >= 400:
            resp.raise_for_status()

        ext = "zip" if archive_format == "zipball" else "tar.gz"
        safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "-", target_ref).strip("-") or "archive"
        clone_ref = shlex.quote(target_ref) if re.search(r"\s|[;&|`$()<>]", target_ref) else target_ref
        public_web_url = f"https://github.com/{owner}/{repo}/archive/{encoded_ref}.{ext}"
        return _with_rate_limit_warning(
            {
                "repo": f"{owner}/{repo}",
                "ref": target_ref,
                "private": is_private,
                "archive_format": archive_format,
                "direct_download_url": signed_url or ("" if is_private else public_web_url),
                "public_archive_url": "" if is_private else public_web_url,
                "git_clone_cmd": f"git clone -b {clone_ref} https://github.com/{owner}/{repo}.git",
                "curl_cmd": (
                    f'curl -L -H "Authorization: Bearer $GITHUB_PAT" '
                    f'"{api_base}/repos/{owner}/{repo}/{archive_format}/{encoded_ref}" '
                    f"-o {repo}-{safe_ref}.{ext}"
                ),
                "note": (
                    "For private repos, direct_download_url is a short-lived signed link from GitHub; "
                    "use git_clone_cmd or curl_cmd if it expires."
                    if is_private
                    else ""
                ),
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


def _serialize_search_issue_item(item: dict[str, Any]) -> dict[str, Any]:
    repo_url = item.get("repository_url") or ""
    repo_full_name = repo_url.split("/repos/", 1)[1] if "/repos/" in repo_url else ""
    return {
        "repo": repo_full_name,
        "number": item["number"],
        "kind": "pr" if "pull_request" in item else "issue",
        "title": item["title"],
        "state": item["state"],
        "draft": bool(item.get("draft", False)),
        "author": (item.get("user") or {}).get("login", ""),
        "labels": [lb["name"] for lb in item.get("labels", [])],
        "comments": item.get("comments", 0),
        "updated_at": item.get("updated_at", ""),
        "html_url": item["html_url"],
    }


@mcp.tool(annotations={"title": "Search Cross-Repo Issues & Pull Requests", **READ_ANNOTATIONS})
async def gh_search_my_issues_and_prs(
    query: Annotated[str, Field(description="Optional free-text search terms or GitHub search qualifiers.")] = "",
    kind: Annotated[
        Literal["all", "pr", "issue"],
        Field(description="Filter by item kind: 'all', 'pr', or 'issue' (default 'all')."),
    ] = "all",
    state: Annotated[
        Literal["open", "closed", "all"],
        Field(description="Filter by state: 'open', 'closed', or 'all' (default 'open')."),
    ] = "open",
    author: Annotated[
        str, Field(description="GitHub username to filter by author/involves. Defaults to GITHUB_DEFAULT_OWNER.")
    ] = "",
    limit: Annotated[int, Field(description="Maximum items to return (1-50, default 20).")] = 20,
) -> dict:
    """Search issues and pull requests across all GitHub repositories (e.g. my open PRs, issues across repos, or author:@me filters).
    Keywords: github search cross-repo across all repos my open issues pull requests author me global.
    """
    try:
        scope_quals: list[str] = []
        clean_query = query.strip()
        if author.strip():
            scope_quals.append(f"author:{author.strip()}")
        elif not _GH_SCOPE_QUALIFIER_RE.search(clean_query):
            target_author = _default_owner() or "@me"
            if target_author:
                scope_quals.append(f"author:{target_author}")
        tail_quals: list[str] = []
        if state in {"open", "closed"}:
            tail_quals.append(f"is:{state}")
        if clean_query:
            tail_quals.append(clean_query)

        clamped_limit = max(1, min(limit, 50))
        if kind == "all" and not _GH_KIND_QUALIFIER_RE.search(clean_query):
            q_pr = " ".join([*scope_quals, "is:pr", *tail_quals])
            q_issue = " ".join([*scope_quals, "is:issue", *tail_quals])
            pr_data, issue_data = await asyncio.gather(
                _gh_request(
                    "GET",
                    "/search/issues",
                    params={"q": q_pr, "sort": "updated", "order": "desc", "per_page": clamped_limit},
                ),
                _gh_request(
                    "GET",
                    "/search/issues",
                    params={"q": q_issue, "sort": "updated", "order": "desc", "per_page": clamped_limit},
                ),
            )
            seen: set[str | tuple[str, int]] = set()
            merged: list[dict[str, Any]] = []
            for raw_item in [*(pr_data.get("items") or []), *(issue_data.get("items") or [])]:
                serialized = _serialize_search_issue_item(raw_item)
                dedup_key: str | tuple[str, int] = (
                    serialized["html_url"]
                    if serialized.get("html_url")
                    else (str(serialized["repo"]), int(serialized["number"]))
                )
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                merged.append(serialized)
            merged.sort(key=lambda it: str(it.get("updated_at") or ""), reverse=True)
            items = merged[:clamped_limit]
            total_count = int(pr_data.get("total_count", 0)) + int(issue_data.get("total_count", 0))
            base_q = " ".join([*scope_quals, *tail_quals])
            return _with_rate_limit_warning(
                {
                    "query": base_q,
                    "queries": [q_pr, q_issue],
                    "total_count": total_count,
                    "count": len(items),
                    "items": items,
                },
                resource="search",
            )

        qualifiers = list(scope_quals)
        if kind == "pr":
            qualifiers.append("is:pr")
        elif kind == "issue":
            qualifiers.append("is:issue")
        qualifiers.extend(tail_quals)
        q = " ".join(qualifiers)
        data = await _gh_request(
            "GET",
            "/search/issues",
            params={"q": q, "sort": "updated", "order": "desc", "per_page": clamped_limit},
        )
        items = [_serialize_search_issue_item(item) for item in (data.get("items") or [])[:clamped_limit]]
        return _with_rate_limit_warning(
            {
                "query": q,
                "total_count": data.get("total_count", len(items)),
                "count": len(items),
                "items": items,
            },
            resource="search",
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


# ==================== BM25 隐藏清理/维护写工具（3 个） ====================


@mcp.tool(annotations={"title": "Delete Non-Default Branch (Write)", **WRITE_ANNOTATIONS})
async def gh_delete_branch(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    branch: Annotated[
        str,
        Field(description="Non-default branch name to delete (e.g. 'feat/old-experiment'). Default branch is refused."),
    ],
) -> dict:
    """Delete a non-default Git branch in a GitHub repository (refuses to delete the repository's default branch).
    Keywords: github delete remove cleanup prune stale feature branch git ref heads.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    branch, branch_err = _validate_ref_name(branch, "branch")
    if branch_err:
        return {"isError": True, "error": branch_err}

    repo_base = _repo_api(owner, repo)
    try:
        repo_meta = await _gh_request("GET", repo_base)
        default_branch = str(repo_meta.get("default_branch") or "").strip()
        if not default_branch:
            return {
                "isError": True,
                "error": f"Unable to verify default branch for {owner}/{repo}; refusing to delete '{branch}'.",
            }
        if branch == default_branch:
            return {
                "isError": True,
                "error": f"Refusing to delete default branch '{default_branch}' of {owner}/{repo}.",
            }
        async with _get_branch_write_lock(owner, repo, branch):
            try:
                await _gh_request("DELETE", f"{repo_base}/git/refs/heads/{_encode_ref_path(branch)}")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {404, 422}:
                    return {
                        "isError": True,
                        "error": (
                            f"Branch '{branch}' does not exist or cannot be deleted in {owner}/{repo} "
                            f"(HTTP {exc.response.status_code})."
                        ),
                    }
                raise
        html_url = f"https://github.com/{owner}/{repo}/branches"
        return _with_rate_limit_warning(
            {
                "owner": owner,
                "repo": repo,
                "branch": branch,
                "deleted": True,
                "html_url": html_url,
                "change_receipt": _build_change_receipt(
                    action="delete_branch",
                    owner=owner,
                    repo=repo,
                    branch=branch,
                    html_url=html_url,
                    summary_line=f"{owner}/{repo}: deleted branch {branch}",
                ),
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Update or Close Issue (Write)", **WRITE_ANNOTATIONS})
async def gh_update_issue(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    issue_number: Annotated[int, Field(description="Issue number to update (must be >= 1).")],
    state: Annotated[
        str, Field(description="Optional new issue state: 'open' or 'closed'. Leave empty to keep current state.")
    ] = "",
    state_reason: Annotated[
        str,
        Field(description="Optional state reason: 'completed', 'not_planned', or 'reopened'. Leave empty to omit."),
    ] = "",
    title: Annotated[str, Field(description="Optional updated issue title. Leave empty to keep current title.")] = "",
    body: Annotated[str, Field(description="Optional updated Markdown body. Leave empty to keep current body.")] = "",
    labels: Annotated[
        list[str] | None,
        Field(description="Optional full list of label names to set on the issue (pass [] to clear labels)."),
    ] = None,
) -> dict:
    """Update, close, or reopen an existing GitHub Issue (state, state_reason, title, body, labels).
    Keywords: github update edit close reopen issue state reason title body labels cleanup triage.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    if issue_number < 1:
        return {"isError": True, "error": "issue_number must be >= 1."}

    clean_state = state.strip().lower()
    if clean_state and clean_state not in {"open", "closed"}:
        return {"isError": True, "error": f"Invalid state '{state}': must be 'open' or 'closed'."}
    clean_reason = state_reason.strip().lower()
    if clean_reason and clean_reason not in {"completed", "not_planned", "reopened"}:
        return {
            "isError": True,
            "error": f"Invalid state_reason '{state_reason}': must be 'completed', 'not_planned', or 'reopened'.",
        }

    payload: dict[str, Any] = {}
    if clean_state:
        payload["state"] = clean_state
    if clean_reason:
        payload["state_reason"] = clean_reason
    if title != "":
        payload["title"] = title
    if body != "":
        payload["body"] = body
    if labels is not None:
        payload["labels"] = labels

    if not payload:
        return {
            "isError": True,
            "error": "At least one field (state, state_reason, title, body, or labels) must be provided.",
        }

    try:
        res = await _gh_request("PATCH", f"{_repo_api(owner, repo)}/issues/{issue_number}", json=payload)
        updated_fields = ", ".join(payload.keys())
        html_url = res.get("html_url", f"https://github.com/{owner}/{repo}/issues/{issue_number}")
        res_state = res.get("state", clean_state or "")
        return _with_rate_limit_warning(
            {
                "number": res.get("number", issue_number),
                "state": res_state,
                "state_reason": res.get("state_reason"),
                "title": res.get("title", title),
                "labels": [lb["name"] for lb in res.get("labels", []) if isinstance(lb, dict) and "name" in lb],
                "html_url": html_url,
                "change_receipt": _build_change_receipt(
                    action="update_issue",
                    owner=owner,
                    repo=repo,
                    number=issue_number,
                    html_url=html_url,
                    summary_line=f"{owner}/{repo} Issue #{issue_number}: updated {updated_fields} (state={res_state})",
                ),
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Update or Close Pull Request (Write)", **WRITE_ANNOTATIONS})
async def gh_update_pull_request(
    owner: Annotated[str, Field(description="Repository owner (must be in GITHUB_ALLOWED_WRITE_OWNERS).")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    pull_number: Annotated[int, Field(description="Pull request number to update (must be >= 1).")],
    state: Annotated[
        str, Field(description="Optional new PR state: 'open' or 'closed' (no merge capability). Leave empty to omit.")
    ] = "",
    title: Annotated[str, Field(description="Optional updated PR title. Leave empty to keep current title.")] = "",
    body: Annotated[
        str, Field(description="Optional updated Markdown PR body. Leave empty to keep current body.")
    ] = "",
    base: Annotated[
        str, Field(description="Optional new base branch name to retarget the PR. Leave empty to keep current base.")
    ] = "",
) -> dict:
    """Update, close, or reopen an existing GitHub Pull Request (state, title, body, base branch; no merge capability).
    Keywords: github update edit close reopen pull request pr state title body base branch cleanup.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    if err := _check_write_allowed(owner):
        return {"isError": True, "error": err}
    if pull_number < 1:
        return {"isError": True, "error": "pull_number must be >= 1."}

    clean_state = state.strip().lower()
    if clean_state and clean_state not in {"open", "closed"}:
        return {"isError": True, "error": f"Invalid state '{state}': must be 'open' or 'closed'."}

    clean_base = ""
    if base.strip():
        clean_base, base_err = _validate_ref_name(base, "base")
        if base_err:
            return {"isError": True, "error": base_err}

    payload: dict[str, Any] = {}
    if clean_state:
        payload["state"] = clean_state
    if title != "":
        payload["title"] = title
    if body != "":
        payload["body"] = body
    if clean_base:
        payload["base"] = clean_base

    if not payload:
        return {
            "isError": True,
            "error": "At least one field (state, title, body, or base) must be provided.",
        }

    try:
        res = await _gh_request("PATCH", f"{_repo_api(owner, repo)}/pulls/{pull_number}", json=payload)
        updated_fields = ", ".join(payload.keys())
        html_url = res.get("html_url", f"https://github.com/{owner}/{repo}/pull/{pull_number}")
        res_state = res.get("state", clean_state or "")
        return _with_rate_limit_warning(
            {
                "number": res.get("number", pull_number),
                "state": res_state,
                "title": res.get("title", title),
                "base": (res.get("base") or {}).get("ref", clean_base),
                "html_url": html_url,
                "change_receipt": _build_change_receipt(
                    action="update_pull_request",
                    owner=owner,
                    repo=repo,
                    number=pull_number,
                    html_url=html_url,
                    summary_line=f"{owner}/{repo} PR #{pull_number}: updated {updated_fields} (state={res_state})",
                ),
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


@mcp.tool(annotations={"title": "Fetch Directory Code Bundle", **READ_ANNOTATIONS})
async def gh_fetch_directory_bundle(
    owner: Annotated[str, Field(description="Repository owner username or organization.")],
    repo: Annotated[str, Field(description="Repository name without owner prefix.")],
    path: Annotated[str, Field(description="Optional directory prefix to bundle files from (e.g. 'servers').")] = "",
    ref: Annotated[
        str, Field(description="Branch, tag, or commit SHA. Defaults to the repository's default branch.")
    ] = "",
    max_files: Annotated[int, Field(description="Maximum files to read and include in the bundle (default 10).")] = 10,
    max_total_chars: Annotated[
        int, Field(description="Total character budget across all bundled files (default 18000).")
    ] = 18000,
    paths: Annotated[
        list[str] | None,
        Field(
            description="Optional explicit list of repository-relative file paths to fetch instead of directory scan."
        ),
    ] = None,
    extensions: Annotated[
        list[str] | None, Field(description="Optional file extensions filter (e.g. ['.py', '.md']).")
    ] = None,
) -> dict:
    """Batch-fetch multiple text source files in parallel (by directory prefix, optional file extensions, or explicit file paths list) in one call for code review.
    Keywords: github download folder batch read multiple files bundle directory paths extensions.
    """
    owner, repo, slug_err = _validate_owner_repo(owner, repo)
    if slug_err:
        return {"isError": True, "error": slug_err}
    repo_base = _repo_api(owner, repo)
    try:
        if not ref:
            meta = await _gh_request("GET", repo_base)
            ref = meta["default_branch"]

        prefix = path.strip("/")
        clamped_max_files = max(1, min(max_files, 30))
        clamped_max_chars = max(1000, min(max_total_chars, 64000)) if max_total_chars > 0 else 18000
        norm_exts = {
            (e.strip().lower() if e.strip().startswith(".") else f".{e.strip().lower()}")
            for e in (extensions or [])
            if isinstance(e, str) and e.strip()
        }

        candidates: list[str] = []
        tree_truncated = False
        if paths:
            for raw_path in paths:
                clean_p, path_err = _validate_repo_path(raw_path)
                if path_err:
                    return {"isError": True, "error": path_err}
                if norm_exts and not any(clean_p.lower().endswith(ext) for ext in norm_exts):
                    continue
                if clean_p not in candidates:
                    candidates.append(clean_p)
        else:
            tree_data = await _gh_request(
                "GET",
                f"{repo_base}/git/trees/{encode_github_segment(ref)}",
                params={"recursive": "1"},
            )
            tree_truncated = bool(tree_data.get("truncated", False))
            for entry in tree_data.get("tree", []):
                if entry.get("type") != "blob":
                    continue
                p_item = entry["path"]
                parts = p_item.split("/")
                if set(parts) & IGNORED_DIRS or parts[-1] in IGNORED_FILES:
                    continue
                if prefix and p_item != prefix and not p_item.startswith(prefix + "/"):
                    continue
                if norm_exts and not any(p_item.lower().endswith(ext) for ext in norm_exts):
                    continue
                candidates.append(p_item)

        selected = candidates[:clamped_max_files]
        sem = asyncio.Semaphore(6)

        async def _fetch_one(file_path: str) -> tuple[str, bytes | None, str | None]:
            async with sem:
                try:
                    raw = await _gh_raw_bytes(
                        f"{repo_base}/contents/{encode_github_path(file_path)}",
                        params={"ref": ref},
                    )
                    return file_path, raw, None
                except Exception as exc:
                    return file_path, None, format_http_error("GitHub", exc)

        fetched = await asyncio.gather(*(_fetch_one(fp) for fp in selected))

        bundled = []
        skipped = []
        used_chars = 0
        for file_path, raw_bytes, fetch_err in fetched:
            if fetch_err or raw_bytes is None:
                skipped.append({"path": file_path, "reason": fetch_err or "fetch_failed"})
                continue
            if used_chars >= clamped_max_chars:
                skipped.append({"path": file_path, "reason": "max_total_chars_reached"})
                continue
            if is_binary_bytes(raw_bytes):
                skipped.append({"path": file_path, "reason": "binary_file"})
                continue
            text_content = raw_bytes.decode("utf-8", errors="replace")
            budget = clamped_max_chars - used_chars
            if len(text_content) > budget:
                text_content = truncate_text(text_content, max_chars=max(200, budget))
            used_chars += len(text_content)
            bundled.append({"path": file_path, "content": text_content})

        return _with_rate_limit_warning(
            {
                "repo": f"{owner}/{repo}",
                "ref": ref,
                "path_prefix": prefix,
                "tree_truncated_by_github": tree_truncated,
                "total_candidates": len(candidates),
                "returned_files": len(bundled),
                "used_chars": used_chars,
                "files": bundled,
                "skipped": skipped,
            }
        )
    except Exception as exc:
        return {"isError": True, "error": format_http_error("GitHub", exc)}


async def _get_cached_github_rate_limit(refresh: bool = False) -> dict[str, dict[str, int | str | None]]:
    global _gh_rate_limit_cache
    now_mono = time.monotonic()
    if not refresh and _gh_rate_limit_cache is not None:
        cached_at, cached_val = _gh_rate_limit_cache
        if (now_mono - cached_at) < 300.0:
            return cached_val

    if not refresh and _last_rate_limit_by_resource.get("core"):
        snap = dict(_last_rate_limit_by_resource)
        _gh_rate_limit_cache = (now_mono, snap)
        return snap

    client, err = _get_gh_client()
    if err or client is None:
        return dict(_last_rate_limit_by_resource)

    try:
        resp = await client.request("GET", "/rate_limit")
        if resp.status_code < 400:
            body = resp.json() if resp.content else {}
            raw_resources = body.get("resources") if isinstance(body, dict) else None
            resources = raw_resources if isinstance(raw_resources, dict) else {}
            out: dict[str, dict[str, int | str | None]] = {}
            for bucket in ("core", "search"):
                bdata = resources.get(bucket)
                if isinstance(bdata, dict):
                    snap_item: dict[str, int | str | None] = {
                        "remaining": bdata.get("remaining"),
                        "limit": bdata.get("limit"),
                        "reset": bdata.get("reset"),
                        "resource": bucket,
                    }
                    out[bucket] = snap_item
                    _last_rate_limit_by_resource[bucket] = snap_item
            if out:
                _gh_rate_limit_cache = (now_mono, out)
                return out
    except Exception:
        pass
    return dict(_last_rate_limit_by_resource)


@mcp.custom_route("/internal/status", methods=["GET"])
async def internal_status(request: Request) -> JSONResponse:
    refresh = request.query_params.get("refresh", "") in {"1", "true", "yes"}
    rate_limits = await _get_cached_github_rate_limit(refresh=refresh)
    return JSONResponse(
        {
            "ok": True,
            "service": "github",
            "uptime_seconds": max(0, int(time.monotonic() - _SERVER_START_MONO)),
            "git_commit": _get_git_short_sha(),
            "rate_limits": rate_limits,
        }
    )


async def _close_loop_clients(loop: asyncio.AbstractEventLoop | None = None) -> None:
    target_loop = loop or asyncio.get_running_loop()
    cached = _loop_clients.pop(target_loop, None)
    if cached and not cached[1].is_closed:
        try:
            await cached[1].aclose()
        except Exception:
            pass


def create_http_app():
    app = mcp.http_app(
        path="/mcp",
        stateless_http=True,
        middleware=[Middleware(MCPTelemetryMiddleware, service_name="github")],
    )
    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _wrapped_lifespan(starlette_app: Any):
        async with inner_lifespan(starlette_app):
            try:
                yield
            finally:
                await _close_loop_clients()

    app.router.lifespan_context = _wrapped_lifespan
    return app


if __name__ == "__main__":
    uvicorn.run(create_http_app(), host="127.0.0.1", port=8102)
