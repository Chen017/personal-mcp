"""Shared runtime primitives for Personal MCP FastMCP & Starlette servers.

Consolidates duplicated server infrastructure across `servers/`:
- Cached Git short SHA lookup (`get_git_short_sha`)
- Event-loop-scoped `httpx.AsyncClient` cache & graceful teardown (`LoopClientPool`)
- Guarded stateless FastMCP HTTP app factory with telemetry & lifespan cleanup (`create_mcp_http_app`)
- Common query-parameter helpers (`is_truthy_query_param`)
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from functools import lru_cache
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import httpx
from fastmcp import FastMCP
from starlette.middleware import Middleware

from common.guard import MCPTelemetryMiddleware

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=4)
def get_git_short_sha(repo_root: Path | None = None) -> str:
    """Return the short Git HEAD SHA for the repository, or `'unknown'` if unavailable."""
    target_root = repo_root or _DEFAULT_REPO_ROOT
    try:
        out = subprocess.check_output(
            ["git", "-C", str(target_root), "rev-parse", "--short", "HEAD"],
            text=True,
            timeout=1.0,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def is_truthy_query_param(value: str | None) -> bool:
    """Return True when a query parameter value represents an explicit truthy flag."""
    return (value or "").strip().lower() in {"1", "true", "yes"}


class LoopClientPool:
    """Event-loop-scoped cache of keyed `httpx.AsyncClient` instances.

    Reuses clients while their cache key (e.g. credentials/base_url/transport identity)
    remains unchanged on the active event loop, schedules asynchronous teardown when a
    key rotates, and closes all clients bound to a loop on server lifespan shutdown.
    """

    def __init__(self) -> None:
        self._by_loop: WeakKeyDictionary[
            asyncio.AbstractEventLoop,
            dict[str, tuple[Any, httpx.AsyncClient]],
        ] = WeakKeyDictionary()
        self._closing_tasks: set[asyncio.Task[None]] = set()

    def _schedule_close(self, loop: asyncio.AbstractEventLoop, client: httpx.AsyncClient) -> None:
        async def _safe_close() -> None:
            with suppress(Exception):
                await client.aclose()

        with suppress(RuntimeError):
            task = loop.create_task(_safe_close())
            self._closing_tasks.add(task)
            task.add_done_callback(self._closing_tasks.discard)

    def get_or_create(
        self,
        name: str,
        cache_key: Any,
        factory: Callable[[], httpx.AsyncClient],
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> httpx.AsyncClient:
        target_loop = loop or asyncio.get_running_loop()
        bucket = self._by_loop.setdefault(target_loop, {})
        cached = bucket.get(name)
        if cached and cached[0] == cache_key and not cached[1].is_closed:
            return cached[1]
        if cached and not cached[1].is_closed:
            self._schedule_close(target_loop, cached[1])
        client = factory()
        bucket[name] = (cache_key, client)
        return client

    async def aclose(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        target_loop = loop or asyncio.get_running_loop()
        bucket = self._by_loop.pop(target_loop, None)
        if not bucket:
            return
        for _, client in bucket.values():
            if not client.is_closed:
                with suppress(Exception):
                    await client.aclose()

    def clear(self) -> None:
        self._by_loop.clear()


def create_mcp_http_app(
    mcp: FastMCP,
    *,
    service_name: str,
    close_clients: Callable[[], Awaitable[None]],
    path: str = "/mcp",
) -> Any:
    """Build a stateless FastMCP HTTP app wrapped with telemetry middleware and client teardown."""
    app = mcp.http_app(
        path=path,
        stateless_http=True,
        middleware=[Middleware(MCPTelemetryMiddleware, service_name=service_name)],
    )
    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _wrapped_lifespan(starlette_app: Any):
        async with inner_lifespan(starlette_app):
            try:
                yield
            finally:
                await close_clients()

    app.router.lifespan_context = _wrapped_lifespan
    return app
