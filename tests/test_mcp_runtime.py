from __future__ import annotations

import asyncio

import httpx
import pytest
from fastmcp import FastMCP

from common.mcp_runtime import (
    LoopClientPool,
    create_mcp_http_app,
    get_git_short_sha,
    is_truthy_query_param,
)


def test_is_truthy_query_param() -> None:
    for raw in ("1", "true", "TRUE", " yes ", "Yes"):
        assert is_truthy_query_param(raw) is True
    for raw in (None, "", "0", "false", "no", "on"):
        assert is_truthy_query_param(raw) is False


def test_get_git_short_sha_returns_non_empty_string() -> None:
    sha = get_git_short_sha()
    assert isinstance(sha, str)
    assert len(sha) > 0


@pytest.mark.asyncio
async def test_loop_client_pool_reuse_rotation_and_aclose() -> None:
    pool = LoopClientPool()
    created: list[httpx.AsyncClient] = []

    def make_client() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(200)))
        created.append(client)
        return client

    c1 = pool.get_or_create("api", "k1", make_client)
    c2 = pool.get_or_create("api", "k1", make_client)
    assert c1 is c2
    assert len(created) == 1

    # Rotating key schedules async close of previous client and creates a new one
    c3 = pool.get_or_create("api", "k2", make_client)
    assert c3 is not c1
    assert len(created) == 2
    await asyncio.sleep(0)
    assert c1.is_closed

    await pool.aclose()
    assert c3.is_closed

    # Subsequent get_or_create after aclose builds a fresh client
    c4 = pool.get_or_create("api", "k2", make_client)
    assert c4 is not c3
    assert not c4.is_closed
    await pool.aclose()
    assert c4.is_closed


@pytest.mark.asyncio
async def test_create_mcp_http_app_runs_close_clients_on_shutdown() -> None:
    mcp = FastMCP("runtime-test")
    closed = False

    async def _close() -> None:
        nonlocal closed
        closed = True

    app = create_mcp_http_app(mcp, service_name="runtime_test", close_clients=_close)
    async with app.router.lifespan_context(app):
        assert closed is False
    assert closed is True
