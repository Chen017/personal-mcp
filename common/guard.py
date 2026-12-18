from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
from typing import Any

from common.telemetry import (
    estimate_tokens,
    get_telemetry_store,
    sanitize_args_preview,
)

ASGIApp = Callable[
    [
        dict[str, Any],
        Callable[[], Awaitable[dict[str, Any]]],
        Callable[[dict[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]

_MAX_INSPECT_BYTES = 1024 * 1024
_MAX_TRACKED_JOBS = 512
_current_call_telemetry: ContextVar[dict[str, Any] | None] = ContextVar("current_call_telemetry", default=None)


def record_call_telemetry(
    *,
    firecrawl_credits: float | int = 0.0,
    routing_credits_saved: float | int = 0.0,
    provider: str = "",
    cache_hit: bool = False,
    job_id: str = "",
    scope: str = "",
) -> None:
    """Record request-scoped telemetry for MCPTelemetryMiddleware without polluting tool payloads."""
    bucket = _current_call_telemetry.get()
    if bucket is None:
        return
    bucket["recorded"] = True
    if provider:
        bucket["provider"] = provider
    if cache_hit:
        bucket["cache_hit"] = True
    if job_id:
        bucket["job_id"] = job_id
    if scope:
        bucket["scope"] = scope
    if (
        isinstance(firecrawl_credits, (int, float))
        and not isinstance(firecrawl_credits, bool)
        and firecrawl_credits > 0
    ):
        if scope == "job_total" and job_id:
            bucket["firecrawl_credits"] = float(firecrawl_credits)
        else:
            bucket["firecrawl_credits"] = float(bucket.get("firecrawl_credits") or 0.0) + float(firecrawl_credits)
    if (
        isinstance(routing_credits_saved, (int, float))
        and not isinstance(routing_credits_saved, bool)
        and routing_credits_saved > 0
    ):
        bucket["routing_credits_saved"] = float(bucket.get("routing_credits_saved") or 0.0) + float(
            routing_credits_saved
        )


def _header_map(scope: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_k, raw_v in scope.get("headers") or ():
        key = raw_k.decode("latin-1").lower()
        val = raw_v.decode("latin-1")
        headers[key] = val
    return headers


def _is_trusted_proxy_peer(peer_ip: str) -> bool:
    if not peer_ip:
        return True
    try:
        ip = ipaddress.ip_address(peer_ip.strip())
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _extract_client_ip(scope: dict[str, Any], headers: dict[str, str]) -> str:
    client = scope.get("client")
    peer_ip = str(client[0]).strip() if isinstance(client, (tuple, list)) and client else ""
    if _is_trusted_proxy_peer(peer_ip):
        cf_ip = headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip
        real_ip = headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
        xff = headers.get("x-forwarded-for", "").strip()
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first
    return peer_ip


def get_dashboard_probe_token() -> str:
    """Derive a probe token for dashboard->MCP requests without leaking NOTES_INTERNAL_TOKEN externally."""
    explicit = os.getenv("INTERNAL_PROBE_TOKEN", "").strip()
    if explicit:
        return explicit
    dash_secret = os.getenv("SECRET_PATH_DASHBOARD", "").strip()
    if dash_secret and not dash_secret.startswith("replace_with_"):
        return hashlib.sha256(f"mcp-probe:{dash_secret}".encode()).hexdigest()
    return os.getenv("NOTES_INTERNAL_TOKEN", "").strip()


def _is_internal_probe(headers: dict[str, str]) -> bool:
    provided = headers.get("x-mcp-probe-token", "").strip()
    if not provided:
        return False
    candidates: list[str] = []
    explicit = os.getenv("INTERNAL_PROBE_TOKEN", "").strip()
    if explicit:
        candidates.append(explicit)
    dash_secret = os.getenv("SECRET_PATH_DASHBOARD", "").strip()
    if dash_secret and not dash_secret.startswith("replace_with_"):
        candidates.append(hashlib.sha256(f"mcp-probe:{dash_secret}".encode()).hexdigest())
    if not candidates:
        notes_tok = os.getenv("NOTES_INTERNAL_TOKEN", "").strip()
        if notes_tok:
            candidates.append(notes_tok)
    return any(hmac.compare_digest(provided, expected) for expected in candidates)


def _parse_jsonrpc_request(raw_body: bytes) -> dict[str, Any]:
    info: dict[str, Any] = {
        "rpc_method": "",
        "tool_name": "",
        "is_bm25": False,
        "client_name": "",
        "client_version": "",
        "args_preview": "",
        "input_text": "",
    }
    if not raw_body:
        return info
    try:
        decoded = raw_body.decode("utf-8", errors="replace")
        info["input_text"] = decoded
        parsed = json.loads(decoded)
    except Exception:
        return info

    msg = parsed[0] if isinstance(parsed, list) and parsed else parsed
    if not isinstance(msg, dict):
        return info

    method = str(msg.get("method") or "").strip()
    info["rpc_method"] = method
    raw_params = msg.get("params")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

    if method == "initialize":
        raw_cinfo = params.get("clientInfo")
        cinfo: dict[str, Any] = raw_cinfo if isinstance(raw_cinfo, dict) else {}
        info["client_name"] = str(cinfo.get("name") or "").strip()
        info["client_version"] = str(cinfo.get("version") or "").strip()
        info["args_preview"] = sanitize_args_preview(
            {"clientInfo": cinfo, "protocolVersion": params.get("protocolVersion")}
        )
    elif method == "tools/call":
        raw_name = str(params.get("name") or "").strip()
        raw_args = params.get("arguments")
        if raw_name == "call_tool" and isinstance(raw_args, dict) and isinstance(raw_args.get("name"), str):
            info["tool_name"] = raw_args["name"].strip()
            info["is_bm25"] = True
            inner_args = raw_args.get("arguments")
            info["args_preview"] = sanitize_args_preview(inner_args if inner_args is not None else raw_args)
        else:
            info["tool_name"] = raw_name
            info["is_bm25"] = False
            info["args_preview"] = sanitize_args_preview(raw_args)
    elif params:
        info["args_preview"] = sanitize_args_preview(params)

    return info


def extract_json_objects_from_response(raw_bytes: bytes) -> list[dict[str, Any]]:
    if not raw_bytes:
        return []
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return []

    objs: list[dict[str, Any]] = []
    if text.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return [parsed]
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except Exception:
            pass

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("data:"):
            payload_str = stripped[5:].strip()
            if not payload_str or payload_str == "[DONE]":
                continue
            try:
                parsed = json.loads(payload_str)
                if isinstance(parsed, dict):
                    objs.append(parsed)
            except Exception:
                continue
    return objs


def _inspect_jsonrpc_response(
    raw_bytes: bytes,
    http_status: int,
    *,
    job_credits_cache: OrderedDict[str, float] | None = None,
    job_delta_fn: Callable[[str, float], float] | None = None,
) -> dict[str, Any]:
    status = "error" if http_status >= 400 else "ok"
    firecrawl_credits = 0.0
    routing_credits_saved = 0.0
    provider = ""
    cache_hit = False
    error_summary = "" if http_status < 400 else f"HTTP {http_status}"

    objs = extract_json_objects_from_response(raw_bytes)
    for msg in objs:
        if "error" in msg and isinstance(msg["error"], dict):
            err_msg = str(msg["error"].get("message") or msg["error"])
            return {
                "status": "error",
                "firecrawl_credits": firecrawl_credits,
                "routing_credits_saved": routing_credits_saved,
                "provider": provider,
                "cache_hit": cache_hit,
                "error_summary": err_msg[:400],
            }

        result = msg.get("result")
        if not isinstance(result, dict):
            continue

        if result.get("isError"):
            status = "error"

        structured = result.get("structuredContent")
        has_structured = isinstance(structured, dict)
        candidates: list[dict[str, Any]] = []
        if isinstance(structured, dict):
            candidates.append(structured)

        content = result.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = block.get("text")
                    if not has_structured and isinstance(txt, str) and txt.lstrip().startswith("{"):
                        try:
                            parsed_inner = json.loads(txt)
                            if isinstance(parsed_inner, dict):
                                candidates.append(parsed_inner)
                        except Exception:
                            pass
                    if result.get("isError") and not error_summary and isinstance(txt, str):
                        error_summary = txt[:400]

        credits_recorded_for_msg = False
        for payload in candidates:
            if payload.get("isError"):
                status = "error"
                if not error_summary and payload.get("error"):
                    error_summary = str(payload["error"])[:400]

            if payload.get("cached") is True:
                cache_hit = True

            if not provider and isinstance(payload.get("provider"), str) and payload["provider"].strip():
                provider = payload["provider"].strip()

            cu = payload.get("credit_usage")
            if isinstance(cu, dict) and not credits_recorded_for_msg:
                credits_recorded_for_msg = True
                if cu.get("cached") is True:
                    cache_hit = True
                if isinstance(cu.get("provider"), str) and cu["provider"].strip():
                    provider = cu["provider"].strip()
                saved_val = cu.get("routing_credits_saved")
                if (
                    not cache_hit
                    and status != "error"
                    and isinstance(saved_val, (int, float))
                    and not isinstance(saved_val, bool)
                    and saved_val > 0
                ):
                    routing_credits_saved += float(saved_val)
                scope_val = str(cu.get("scope") or "")
                credits_val = cu.get("credits_used")
                job_id = str(cu.get("job_id") or "").strip()
                if (
                    not cache_hit
                    and scope_val in {"this_call", "job_total"}
                    and isinstance(credits_val, (int, float))
                    and not isinstance(credits_val, bool)
                    and credits_val > 0
                ):
                    if scope_val == "job_total" and job_id and job_delta_fn is not None:
                        firecrawl_credits += job_delta_fn(job_id, float(credits_val))
                    elif scope_val == "job_total" and job_id and job_credits_cache is not None:
                        val = float(credits_val)
                        prev = job_credits_cache.get(job_id, 0.0)
                        if val > prev:
                            firecrawl_credits += val - prev
                            job_credits_cache[job_id] = val
                            job_credits_cache.move_to_end(job_id)
                            while len(job_credits_cache) > _MAX_TRACKED_JOBS:
                                job_credits_cache.popitem(last=False)
                    else:
                        firecrawl_credits += float(credits_val)

    return {
        "status": status,
        "firecrawl_credits": firecrawl_credits,
        "routing_credits_saved": routing_credits_saved,
        "provider": provider,
        "cache_hit": cache_hit,
        "error_summary": error_summary,
    }


class MCPTelemetryMiddleware:
    """Streaming-safe ASGI middleware that records MCP call telemetry."""

    def __init__(self, app: ASGIApp, *, service_name: str) -> None:
        self.app = app
        self.service_name = service_name
        self._job_credits: OrderedDict[str, float] = OrderedDict()

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        if path.startswith("/internal/") or path == "/healthz":
            await self.app(scope, receive, send)
            return

        if str(scope.get("method") or "GET").upper() != "POST" or path.rstrip("/") != "/mcp":
            await self.app(scope, receive, send)
            return

        headers = _header_map(scope)
        internal_probe = _is_internal_probe(headers)
        client_ip = _extract_client_ip(scope, headers)
        user_agent = headers.get("user-agent", "").strip()

        captured_messages: list[dict[str, Any]] = []
        body_parts: list[bytes] = []
        total_req_bytes = 0
        more_body = True
        while more_body:
            message = await receive()
            captured_messages.append(message)
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                if chunk and total_req_bytes < _MAX_INSPECT_BYTES:
                    body_parts.append(chunk)
                total_req_bytes += len(chunk)
                more_body = bool(message.get("more_body", False))
            else:
                more_body = False

        msg_iter = iter(captured_messages)

        async def replay_receive() -> dict[str, Any]:
            try:
                return next(msg_iter)
            except StopIteration:
                return await receive()

        req_bytes = b"".join(body_parts)
        req_info = _parse_jsonrpc_request(req_bytes)

        if internal_probe and req_info["rpc_method"] == "tools/list":
            await self.app(scope, replay_receive, send)
            return

        store = get_telemetry_store()

        http_status = 200
        resp_parts: list[bytes] = []
        resp_captured_len = 0
        total_resp_bytes = 0
        started_mono = time.monotonic()

        async def tee_send(message: dict[str, Any]) -> None:
            nonlocal http_status, resp_captured_len, total_resp_bytes
            mtype = message.get("type")
            if mtype == "http.response.start":
                http_status = int(message.get("status") or 200)
            elif mtype == "http.response.body":
                chunk = message.get("body") or b""
                total_resp_bytes += len(chunk)
                if chunk and resp_captured_len < _MAX_INSPECT_BYTES:
                    remain = _MAX_INSPECT_BYTES - resp_captured_len
                    resp_parts.append(chunk[:remain])
                    resp_captured_len += min(len(chunk), remain)
            await send(message)

        call_telemetry: dict[str, Any] = {}
        telemetry_token = _current_call_telemetry.set(call_telemetry)
        exc_raised: BaseException | None = None
        try:
            await self.app(scope, replay_receive, tee_send)
        except BaseException as exc:
            exc_raised = exc
            raise
        finally:
            _current_call_telemetry.reset(telemetry_token)
            latency_ms = (time.monotonic() - started_mono) * 1000.0
            resp_bytes = b"".join(resp_parts)

            def _finalize_and_record() -> None:
                eff_http_status = http_status
                resp_text = resp_bytes.decode("utf-8", errors="replace")
                if exc_raised is not None:
                    resp_meta: dict[str, Any] = {
                        "status": "error",
                        "firecrawl_credits": 0.0,
                        "routing_credits_saved": 0.0,
                        "provider": "",
                        "cache_hit": False,
                        "error_summary": f"Unhandled exception: {exc_raised}"[:400],
                    }
                    eff_http_status = 500
                else:
                    resp_meta = _inspect_jsonrpc_response(
                        resp_bytes,
                        eff_http_status,
                        job_credits_cache=self._job_credits,
                        job_delta_fn=store.record_job_credit_delta,
                    )
                    if call_telemetry.get("recorded"):
                        ctx_cache_hit = bool(call_telemetry.get("cache_hit", False))
                        if ctx_cache_hit:
                            resp_meta["cache_hit"] = True
                        ctx_provider = str(call_telemetry.get("provider") or "").strip()
                        if ctx_provider:
                            resp_meta["provider"] = ctx_provider
                        ctx_saved = float(call_telemetry.get("routing_credits_saved") or 0.0)
                        if not resp_meta["cache_hit"] and resp_meta["status"] != "error" and ctx_saved > 0:
                            resp_meta["routing_credits_saved"] = ctx_saved
                        ctx_credits = float(call_telemetry.get("firecrawl_credits") or 0.0)
                        ctx_scope = str(call_telemetry.get("scope") or "")
                        ctx_job_id = str(call_telemetry.get("job_id") or "").strip()
                        if (
                            not resp_meta["cache_hit"]
                            and ctx_scope in {"", "this_call", "job_total"}
                            and ctx_credits > 0
                        ):
                            if ctx_scope == "job_total" and ctx_job_id:
                                resp_meta["firecrawl_credits"] = store.record_job_credit_delta(ctx_job_id, ctx_credits)
                            else:
                                resp_meta["firecrawl_credits"] = ctx_credits

                in_chars = len(req_info["input_text"])
                if total_resp_bytes > len(resp_bytes) and len(resp_bytes) > 0:
                    scale = total_resp_bytes / len(resp_bytes)
                    out_chars = round(len(resp_text) * scale)
                    out_tokens = round(estimate_tokens(resp_text) * scale)
                else:
                    out_chars = len(resp_text)
                    out_tokens = estimate_tokens(resp_text)
                in_tokens = estimate_tokens(req_info["input_text"])

                store.record_event(
                    service=self.service_name,
                    rpc_method=req_info["rpc_method"] or "unknown",
                    tool_name=req_info["tool_name"],
                    is_bm25=req_info["is_bm25"],
                    status=str(resp_meta["status"]),
                    http_status=eff_http_status,
                    latency_ms=latency_ms,
                    input_chars=in_chars,
                    output_chars=out_chars,
                    est_input_tokens=in_tokens,
                    est_output_tokens=out_tokens,
                    firecrawl_credits=float(resp_meta["firecrawl_credits"]),
                    routing_credits_saved=float(resp_meta.get("routing_credits_saved") or 0.0),
                    provider=str(resp_meta.get("provider") or ""),
                    cache_hit=bool(resp_meta["cache_hit"]),
                    client_ip=client_ip,
                    user_agent=user_agent,
                    client_name=req_info["client_name"],
                    client_version=req_info["client_version"],
                    args_preview=req_info["args_preview"],
                    error_summary=str(resp_meta["error_summary"]),
                )

            with suppress(Exception):
                await asyncio.to_thread(_finalize_and_record)
