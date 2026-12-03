from __future__ import annotations

import asyncio
import html as html_lib
import os
import smtplib
from datetime import datetime
from email.message import EmailMessage
from typing import Any

import httpx

_test_mailer_transport: httpx.AsyncBaseTransport | None = None


def set_test_mailer_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Test hook to mock HTTP alert email providers."""
    global _test_mailer_transport
    _test_mailer_transport = transport


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _provider_mode() -> str:
    mode = _env("ALERT_EMAIL_PROVIDER", "auto").lower()
    if mode in {"auto", "cloudflare_worker", "cloudflare", "smtp", "disabled"}:
        return mode
    return "auto"


def _configured_providers() -> list[str]:
    configured: list[str] = []
    if _env("ALERT_CF_WORKER_URL") and _env("ALERT_CF_WORKER_TOKEN"):
        configured.append("cloudflare_worker")
    if _env("CF_ACCOUNT_ID") and _env("CF_EMAIL_API_TOKEN") and _env("ALERT_EMAIL_FROM") and _env("ALERT_EMAIL_TO"):
        configured.append("cloudflare")
    if _env("SMTP_HOST") and _env("SMTP_USER") and _env("SMTP_PASSWORD") and _env("ALERT_EMAIL_TO"):
        configured.append("smtp")
    return configured


def get_mailer_status() -> dict[str, Any]:
    mode = _provider_mode()
    configured = _configured_providers()
    active_provider = "disabled"
    if mode == "disabled":
        active_provider = "disabled"
    elif mode == "auto":
        active_provider = configured[0] if configured else "unconfigured"
    elif mode in configured:
        active_provider = mode
    else:
        active_provider = f"{mode} (unconfigured)"

    return {
        "mode": mode,
        "configured_providers": configured,
        "active_provider": active_provider,
        "ready": mode != "disabled" and (bool(configured) if mode == "auto" else mode in configured),
        "recipient_configured": bool(_env("ALERT_EMAIL_TO")),
    }


def format_alert_email(
    *,
    alert_type: str,
    severity: str,
    service: str,
    title: str,
    detail: str,
    client_ip: str = "",
    client_info: str = "",
    rpc_method: str = "",
    tool_name: str = "",
    dashboard_url: str = "",
    ts: float | None = None,
) -> tuple[str, str, str]:
    """Build subject, plain-text body, and Apple-minimalist HTML body for an alert."""
    when = (
        datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    )
    sev_label = "CRITICAL" if severity == "critical" else "ALERT"
    subject = f"[Personal MCP · {sev_label}] {title}"
    dash_link = dashboard_url or _env("DASHBOARD_PUBLIC_URL")

    lines = [
        f"Personal MCP Security / Probe Notification ({sev_label})",
        f"Title:   {title}",
        f"Service: {service}",
        f"Type:    {alert_type}",
        f"Time:    {when}",
    ]
    if rpc_method:
        lines.append(f"Method:  {rpc_method}" + (f" ({tool_name})" if tool_name else ""))
    if client_ip:
        lines.append(f"IP:      {client_ip}")
    if client_info:
        lines.append(f"Client:  {client_info}")
    lines.extend(["", "Detail:", detail])
    if dash_link:
        lines.extend(["", f"Open Dashboard & Kill Switch: {dash_link}"])
    text_body = "\n".join(lines)

    accent = "#ff3b30" if severity == "critical" else "#ff9500"
    badge_bg = "#ffe5e5" if severity == "critical" else "#fff3e0"

    meta_rows = [
        ("服务节点", service),
        ("告警类型", alert_type),
        ("触发时间", when),
    ]
    if rpc_method:
        meta_rows.append(("RPC 方法", f"{rpc_method}" + (f" ({tool_name})" if tool_name else "")))
    if client_ip:
        meta_rows.append(("来源 IP", client_ip))
    if client_info:
        meta_rows.append(("客户端指纹", client_info))

    rows_html = "".join(
        f"""
        <tr>
          <td style="padding:8px 0;color:#6e6e73;font-size:13px;width:110px;vertical-align:top;border-bottom:1px solid #f0f0f3;">{html_lib.escape(k)}</td>
          <td style="padding:8px 0;color:#1d1d1f;font-size:13px;font-weight:500;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;word-break:break-all;border-bottom:1px solid #f0f0f3;">{html_lib.escape(v)}</td>
        </tr>
        """
        for k, v in meta_rows
    )

    button_html = ""
    if dash_link:
        safe_url = html_lib.escape(dash_link, quote=True)
        button_html = f"""
        <div style="margin-top:22px;">
          <a href="{safe_url}" style="display:inline-block;background:#1d1d1f;color:#ffffff;text-decoration:none;font-size:13px;font-weight:600;padding:10px 18px;border-radius:999px;">
            打开探针看板 / 紧急熔断 →
          </a>
        </div>
        """

    html_body = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:24px 12px;background:#f5f5f7;font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text','Helvetica Neue',sans-serif;color:#1d1d1f;">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e5e5ea;border-radius:20px;padding:26px;">
    <div style="display:inline-block;background:{badge_bg};color:{accent};font-size:12px;font-weight:600;padding:4px 10px;border-radius:999px;margin-bottom:12px;">
      {sev_label} · Personal MCP
    </div>
    <h1 style="margin:0 0 8px 0;font-size:19px;line-height:1.35;font-weight:600;color:#1d1d1f;">
      {html_lib.escape(title)}
    </h1>
    <p style="margin:0 0 18px 0;font-size:14px;line-height:1.55;color:#424245;">
      {html_lib.escape(detail)}
    </p>
    <table style="width:100%;border-collapse:collapse;">
      {rows_html}
    </table>
    {button_html}
    <p style="margin:20px 0 0 0;font-size:12px;color:#86868b;">
      此邮件由 Personal MCP Suite 自动发出。如非本人操作，建议立即在看板开启紧急熔断并轮换随机路径。
    </p>
  </div>
</body>
</html>"""

    return subject, text_body, html_body


async def _send_via_cloudflare_worker(
    *,
    subject: str,
    text: str,
    html: str,
) -> tuple[bool, str]:
    url = _env("ALERT_CF_WORKER_URL")
    token = _env("ALERT_CF_WORKER_TOKEN")
    if not url or not token:
        return False, "ALERT_CF_WORKER_URL or ALERT_CF_WORKER_TOKEN is not configured."

    payload: dict[str, Any] = {
        "subject": subject,
        "text": text,
        "html": html,
    }
    sender = _env("ALERT_EMAIL_FROM")
    recipient = _env("ALERT_EMAIL_TO")
    if sender:
        payload["from"] = sender
    if recipient:
        payload["to"] = recipient

    try:
        async with httpx.AsyncClient(timeout=15.0, transport=_test_mailer_transport) as client:
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if resp.status_code >= 400:
                return False, f"Worker HTTP {resp.status_code}: {resp.text[:250].strip()}"
            return True, ""
    except Exception as exc:
        return False, f"Cloudflare Worker request failed: {exc}"


async def _send_via_cloudflare_rest(
    *,
    subject: str,
    text: str,
    html: str,
) -> tuple[bool, str]:
    account_id = _env("CF_ACCOUNT_ID")
    token = _env("CF_EMAIL_API_TOKEN")
    sender = _env("ALERT_EMAIL_FROM")
    recipient = _env("ALERT_EMAIL_TO")
    if not (account_id and token and sender and recipient):
        return False, "CF_ACCOUNT_ID, CF_EMAIL_API_TOKEN, ALERT_EMAIL_FROM, or ALERT_EMAIL_TO is missing."

    endpoint = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/email/sending/send"
    payload = {
        "from": sender,
        "to": recipient,
        "subject": subject,
        "text": text,
        "html": html,
    }
    try:
        async with httpx.AsyncClient(timeout=15.0, transport=_test_mailer_transport) as client:
            resp = await client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if resp.status_code >= 400:
                return False, f"Cloudflare Email API HTTP {resp.status_code}: {resp.text[:250].strip()}"
            return True, ""
    except Exception as exc:
        return False, f"Cloudflare Email API request failed: {exc}"


def _send_smtp_sync(
    *,
    host: str,
    port: int,
    use_ssl: bool,
    user: str,
    password: str,
    sender: str,
    recipient: str,
    subject: str,
    text: str,
    html: str,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=15.0) as server:
            server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15.0) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(user, password)
            server.send_message(msg)


async def _send_via_smtp(*, subject: str, text: str, html: str) -> tuple[bool, str]:
    host = _env("SMTP_HOST")
    user = _env("SMTP_USER")
    password = _env("SMTP_PASSWORD")
    recipient = _env("ALERT_EMAIL_TO")
    sender = _env("ALERT_EMAIL_FROM") or user
    if not (host and user and password and recipient):
        return False, "SMTP_HOST, SMTP_USER, SMTP_PASSWORD, or ALERT_EMAIL_TO is missing."

    try:
        port = int(_env("SMTP_PORT", "465"))
    except ValueError:
        port = 465
    use_ssl = _bool_env("SMTP_USE_SSL", default=(port == 465))

    try:
        await asyncio.to_thread(
            _send_smtp_sync,
            host=host,
            port=port,
            use_ssl=use_ssl,
            user=user,
            password=password,
            sender=sender,
            recipient=recipient,
            subject=subject,
            text=text,
            html=html,
        )
        return True, ""
    except Exception as exc:
        return False, f"SMTP error: {exc}"


async def send_alert_email(*, subject: str, text: str, html: str) -> dict[str, Any]:
    """Send an alert email using configured provider(s) with optional automatic fallback."""
    mode = _provider_mode()
    if mode == "disabled":
        return {"ok": False, "provider": "disabled", "error": "Alert email delivery is disabled."}

    if mode == "auto":
        candidates = _configured_providers()
        if not candidates:
            return {"ok": False, "provider": "unconfigured", "error": "No alert email provider configured."}
    else:
        candidates = [mode]

    errors: list[str] = []
    for provider in candidates:
        if provider == "cloudflare_worker":
            ok, err = await _send_via_cloudflare_worker(subject=subject, text=text, html=html)
        elif provider == "cloudflare":
            ok, err = await _send_via_cloudflare_rest(subject=subject, text=text, html=html)
        elif provider == "smtp":
            ok, err = await _send_via_smtp(subject=subject, text=text, html=html)
        else:
            ok, err = False, f"Unknown provider: {provider}"

        if ok:
            return {"ok": True, "provider": provider, "error": ""}
        errors.append(f"{provider}: {err}")

    return {
        "ok": False,
        "provider": candidates[-1] if candidates else "none",
        "error": " | ".join(errors),
    }
