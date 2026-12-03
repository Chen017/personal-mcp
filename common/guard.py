from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from common.mailer import format_alert_email, send_alert_email
from common.telemetry import (
    estimate_tokens,
    get_telemetry_store,
    sanitize_args_preview,
)

ASGIApp = Callable[
    [dict[str, Any], Callable[[], Awaitable[dict[str, Any]]], Callable[[dict[str, Any]], Awaitable[None]]],
    Awaitable[None],
]

_MAX_INSPECT_BYTES = 512 * 1024
_BG_TASKS: set[asyncio.Task[Any]] = set()


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _allowed_client_regex() -> re.Pattern[str]:
    pattern = os.getenv("ALERT_ALLOWED_CLIENT_PATTERN", "gemini|google").strip() or "gemini|google"
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return re.compile(r"gemini|google", re.IGNORECASE)


def _header_map(scope: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_k, raw_v in scope.get("headers") or ():
        key = raw_k.decode("latin-1").lower()
        val = raw_v.decode("latin-1")
        headers[key] = val
    return headers


def _extract_client_ip(scope: dict[str, Any], headers: dict[str, str]) -> str:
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
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        return str(client[0])
    return ""


def _is_internal_probe(headers: dict[str, str]) -> bool:
    provided = headers.get("x-mcp-probe-token", "").strip()
    if not provided:
        return False
    expected = os.getenv("INTERNAL_PROBE_TOKEN", "").strip() or os.getenv("NOTES_INTERNAL_TOKEN", "").strip()
    if not expected:
        return False
    return hmac.compare_digest(provided, expected)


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
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method == "initialize":
        cinfo = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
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


def _extract_json_objects_from_response(raw_bytes: bytes) -> list[dict[str, Any]]:
    if not raw_bytes:
        return []
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return []

    objs: list[dict[str, Any]] = []
    if text.startswith("{") or text.startswith("["):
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


def _inspect_jsonrpc_response(raw_bytes: bytes, http_status: int) -> dict[str, Any]:
    out = {
        "status": "error" if http_status >= 400 else "ok",
        "firecrawl_credits": 0.0,
        "cache_hit": False,
        "error_summary": "" if http_status < 400 else f"HTTP {http_status}",
    }
    objs = _extract_json_objects_from_response(raw_bytes)
    for msg in objs:
        if "error" in msg and isinstance(msg["error"], dict):
            err_msg = str(msg["error"].get("message") or msg["error"])
            out["status"] = "error"
            out["error_summary"] = err_msg[:400]
            return out

        result = msg.get("result")
        if not isinstance(result, dict):
            continue

        if result.get("isError"):
            out["status"] = "error"

        structured = result.get("structuredContent")
        candidates: list[dict[str, Any]] = []
        if isinstance(structured, dict):
            candidates.append(structured)

        content = result.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = block.get("text")
                    if isinstance(txt, str) and txt.lstrip().startswith("{"):
                        try:
                            parsed_inner = json.loads(txt)
                            if isinstance(parsed_inner, dict):
                                candidates.append(parsed_inner)
                        except Exception:
                            pass
                    if result.get("isError") and not out["error_summary"] and isinstance(txt, str):
                        out["error_summary"] = txt[:400]

        for payload in candidates:
            if payload.get("isError"):
                out["status"] = "error"
                if not out["error_summary"] and payload.get("error"):
                    out["error_summary"] = str(payload["error"])[:400]

            if payload.get("cached") is True:
                out["cache_hit"] = True

            cu = payload.get("credit_usage")
            if isinstance(cu, dict):
                if cu.get("cached") is True:
                    out["cache_hit"] = True
                scope_val = str(cu.get("scope") or "")
                credits_val = cu.get("credits_used")
                if (
                    not out["cache_hit"]
                    and scope_val in {"this_call", "job_total"}
                    and isinstance(credits_val, (int, float))
                    and not isinstance(credits_val, bool)
                    and credits_val > 0
                ):
                    out["firecrawl_credits"] += float(credits_val)

    return out


def _spawn_alert_delivery(
    *,
    alert_id: int,
    service: str,
    alert_type: str,
    severity: str,
    title: str,
    detail: str,
    client_ip: str,
    client_info: str,
    rpc_method: str,
    tool_name: str,
) -> None:
    store = get_telemetry_store()
    subject, text, html = format_alert_email(
        alert_type=alert_type,
        severity=severity,
        service=service,
        title=title,
        detail=detail,
        client_ip=client_ip,
        client_info=client_info,
        rpc_method=rpc_method,
        tool_name=tool_name,
    )

    async def _deliver() -> None:
        res = await send_alert_email(subject=subject, text=text, html=html)
        store.update_alert_delivery(
            alert_id,
            delivery_status="sent" if res["ok"] else "failed",
            delivery_provider=str(res.get("provider") or ""),
            delivery_error=str(res.get("error") or ""),
        )

    try:
        task = asyncio.create_task(_deliver())
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)
    except RuntimeError:
        pass


def _evaluate_security_alerts(
    *,
    service: str,
    event_id: int,
    rpc_method: str,
    tool_name: str,
    client_ip: str,
    client_name: str,
    client_version: str,
    user_agent: str,
) -> None:
    if not rpc_method:
        return

    store = get_telemetry_store()
    cooldown = _int_env("ALERT_COOLDOWN_SECONDS", 300, minimum=0)
    now = time.time()
    client_info = " / ".join(
        part
        for part in (
            f"{client_name} {client_version}".strip() if (client_name or client_version) else "",
            f"UA={user_agent}" if user_agent else "",
        )
        if part
    )

    triggers: list[tuple[str, str, str, str]] = []

    if rpc_method == "tools/list" and _bool_env("ALERT_ON_SCHEMA_SYNC", True):
        triggers.append(
            (
                "schema_sync",
                "warning",
                f"检测到 {service} 执行 Schema 拉取 (tools/list)",
                "客户端请求了工具列表，这通常意味着有人将你的 MCP URL 添加到了新的应用或触发了 Sync schema。若非本人刚刚操作，请立即检查并在看板开启紧急熔断。",
            )
        )

    if rpc_method == "initialize" and _bool_env("ALERT_ON_UNKNOWN_CLIENT", True):
        allowed_re = _allowed_client_regex()
        if not (allowed_re.search(client_name) or allowed_re.search(user_agent)):
            triggers.append(
                (
                    "unknown_client",
                    "critical",
                    f"检测到非预期 MCP 客户端接入 ({service})",
                    f"检测到与常用 Gemini Custom App 不符的客户端指纹（clientInfo={client_name or 'N/A'}, User-Agent={user_agent or 'N/A'}）。若非本人测试，路径可能已泄露！",
                )
            )

    spike_limit = _int_env("ALERT_RATE_SPIKE_PER_MIN", 40, minimum=0)
    if spike_limit > 0:
        recent_count = store.count_recent_requests(service, window_sec=60.0, now=now)
        if recent_count >= spike_limit:
            triggers.append(
                (
                    "rate_spike",
                    "critical",
                    f"{service} 出现异常高频调用 ({recent_count} 次/分钟)",
                    f"过去 60 秒内 {service} 收到 {recent_count} 次请求，已达到阈值 {spike_limit}/min，请注意排查是否存在滥用或死循环调用。",
                )
            )

    for alert_type, severity, title, detail in triggers:
        last_ts = store.get_last_alert_time(service, alert_type)
        if cooldown > 0 and last_ts is not None and (now - last_ts) < cooldown:
            continue
        alert_id = store.record_alert(
            event_id=event_id,
            service=service,
            alert_type=alert_type,
            severity=severity,
            title=title,
            detail=detail,
            client_ip=client_ip,
            client_info=client_info,
            delivery_status="pending",
            ts=now,
        )
        _spawn_alert_delivery(
            alert_id=alert_id,
            service=service,
            alert_type=alert_type,
            severity=severity,
            title=title,
            detail=detail,
            client_ip=client_ip,
            client_info=client_info,
            rpc_method=rpc_method,
            tool_name=tool_name,
        )


class MCPTelemetryMiddleware:
    """ASGI middleware for telemetry logging, security alerts, and kill-switch enforcement."""

    def __init__(self, app: ASGIApp, *, service_name: str) -> None:
        self.app = app
        self.service_name = service_name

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

        headers = _header_map(scope)
        internal_probe = _is_internal_probe(headers)
        client_ip = _extract_client_ip(scope, headers)
        user_agent = headers.get("user-agent", "").strip()
        store = get_telemetry_store()

        if not internal_probe and path.rstrip("/") == "/mcp" and store.is_kill_switch_active():
            method_http = str(scope.get("method") or "GET").upper()
            raw_chunks: list[bytes] = []
            if method_http == "POST":
                more = True
                while more:
                    msg = await receive()
                    if msg.get("type") == "http.request":
                        chunk = msg.get("body") or b""
                        if chunk and sum(len(c) for c in raw_chunks) < _MAX_INSPECT_BYTES:
                            raw_chunks.append(chunk)
                        more = bool(msg.get("more_body", False))
                    else:
                        more = False
            req_info = _parse_jsonrpc_request(b"".join(raw_chunks))
            store.record_event(
                service=self.service_name,
                rpc_method=req_info["rpc_method"] or f"HTTP_{method_http}",
                tool_name=req_info["tool_name"],
                is_bm25=req_info["is_bm25"],
                status="blocked",
                http_status=404,
                latency_ms=0.5,
                client_ip=client_ip,
                user_agent=user_agent,
                client_name=req_info["client_name"],
                client_version=req_info["client_version"],
                args_preview=req_info["args_preview"],
                error_summary="Blocked by emergency kill switch (HTTP 404).",
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 404,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                }
            )
            await send({"type": "http.response.body", "body": b"Not Found", "more_body": False})
            return

        if str(scope.get("method") or "GET").upper() != "POST" or path.rstrip("/") != "/mcp":
            await self.app(scope, receive, send)
            return

        # Buffer request body for telemetry while replaying it faithfully to FastMCP.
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

        exc_raised: BaseException | None = None
        try:
            await self.app(scope, replay_receive, tee_send)
        except BaseException as exc:
            exc_raised = exc
            raise
        finally:
            if not internal_probe:
                latency_ms = (time.monotonic() - started_mono) * 1000.0
                resp_bytes = b"".join(resp_parts)
                resp_text = resp_bytes.decode("utf-8", errors="replace")
                if exc_raised is not None:
                    resp_meta = {
                        "status": "error",
                        "firecrawl_credits": 0.0,
                        "cache_hit": False,
                        "error_summary": f"Unhandled exception: {exc_raised}"[:400],
                    }
                    http_status = 500
                else:
                    resp_meta = _inspect_jsonrpc_response(resp_bytes, http_status)

                in_chars = len(req_info["input_text"])
                out_chars = max(len(resp_text), total_resp_bytes)
                in_tokens = estimate_tokens(req_info["input_text"])
                out_tokens = estimate_tokens(resp_text)
                if total_resp_bytes > len(resp_bytes) and len(resp_bytes) > 0:
                    out_tokens = round(out_tokens * (total_resp_bytes / len(resp_bytes)))

                event_id = store.record_event(
                    service=self.service_name,
                    rpc_method=req_info["rpc_method"] or "unknown",
                    tool_name=req_info["tool_name"],
                    is_bm25=req_info["is_bm25"],
                    status=resp_meta["status"],
                    http_status=http_status,
                    latency_ms=latency_ms,
                    input_chars=in_chars,
                    output_chars=out_chars,
                    est_input_tokens=in_tokens,
                    est_output_tokens=out_tokens,
                    firecrawl_credits=resp_meta["firecrawl_credits"],
                    cache_hit=resp_meta["cache_hit"],
                    client_ip=client_ip,
                    user_agent=user_agent,
                    client_name=req_info["client_name"],
                    client_version=req_info["client_version"],
                    args_preview=req_info["args_preview"],
                    error_summary=resp_meta["error_summary"],
                )
                _evaluate_security_alerts(
                    service=self.service_name,
                    event_id=event_id,
                    rpc_method=req_info["rpc_method"],
                    tool_name=req_info["tool_name"],
                    client_ip=client_ip,
                    client_name=req_info["client_name"],
                    client_version=req_info["client_version"],
                    user_agent=user_agent,
                )
