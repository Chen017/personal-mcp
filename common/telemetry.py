from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_DB_PATH = _REPO_ROOT / "data" / "telemetry.db"

_SENSITIVE_KEY_RE = re.compile(r"(token|secret|password|passwd|api_key|apikey|auth|pat|cookie)", re.IGNORECASE)

_RANGE_CONFIG: dict[str, tuple[int, int, str]] = {
    # range_key -> (window_seconds, bucket_count, label_fmt)
    "1h": (3600, 12, "%H:%M"),
    "24h": (86400, 24, "%H:%M"),
    "7d": (7 * 86400, 7, "%m/%d"),
    "30d": (30 * 86400, 30, "%m/%d"),
}


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x20000 <= code <= 0x2A6DF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


def estimate_tokens(text: str | None) -> int:
    """Estimate LLM tokens using a lightweight CJK/ASCII mixed heuristic."""
    if not text:
        return 0
    cjk_count = 0
    for ch in text:
        if _is_cjk(ch):
            cjk_count += 1
    other_count = len(text) - cjk_count
    est = round(cjk_count * 0.65 + other_count * 0.25)
    return max(1, est)


def classify_domain(service: str, tool_name: str) -> str:
    """Classify an MCP call into firecrawl, notes, github, or system."""
    if service == "github" or tool_name.startswith("gh_"):
        return "github"
    if tool_name.startswith("notes_"):
        return "notes"
    if tool_name.startswith("web_"):
        return "firecrawl"
    return "system"


def _redact_obj(obj: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        return "..."
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if _SENSITIVE_KEY_RE.search(key_str):
                out[key_str] = "***"
            else:
                out[key_str] = _redact_obj(v, depth=depth + 1)
        return out
    if isinstance(obj, list):
        return [_redact_obj(item, depth=depth + 1) for item in obj[:10]]
    if isinstance(obj, str) and len(obj) > 160:
        return obj[:157] + "..."
    return obj


def sanitize_args_preview(args: Any, max_chars: int = 360) -> str:
    """Serialize and redact tool arguments into a compact preview string."""
    if args is None:
        return ""
    try:
        redacted = _redact_obj(args)
        text = json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        text = str(args)
    if len(text) > max_chars:
        return text[: max(10, max_chars - 3)] + "..."
    return text


def _retention_days() -> int:
    try:
        return max(1, int(os.getenv("TELEMETRY_RETENTION_DAYS", "90")))
    except ValueError:
        return 90


def _max_events() -> int:
    try:
        return max(100, int(os.getenv("TELEMETRY_MAX_EVENTS", "50000")))
    except ValueError:
        return 50000


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * p
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(sorted_vals[int(k)])
    return float(sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f))


class TelemetryStore:
    """SQLite WAL backed telemetry, security audit, and control state store."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._write_count = 0
        self._kill_cache_value: bool | None = None
        self._kill_cache_expires: float = 0.0
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self.prune()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    service TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    rpc_method TEXT NOT NULL,
                    tool_name TEXT NOT NULL DEFAULT '',
                    is_bm25 INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    http_status INTEGER NOT NULL DEFAULT 200,
                    latency_ms REAL NOT NULL DEFAULT 0,
                    input_chars INTEGER NOT NULL DEFAULT 0,
                    output_chars INTEGER NOT NULL DEFAULT 0,
                    est_input_tokens INTEGER NOT NULL DEFAULT 0,
                    est_output_tokens INTEGER NOT NULL DEFAULT 0,
                    firecrawl_credits REAL NOT NULL DEFAULT 0,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    client_ip TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT '',
                    client_name TEXT NOT NULL DEFAULT '',
                    client_version TEXT NOT NULL DEFAULT '',
                    args_preview TEXT NOT NULL DEFAULT '',
                    error_summary TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
                CREATE INDEX IF NOT EXISTS idx_events_service_ts ON events(service, ts);
                CREATE INDEX IF NOT EXISTS idx_events_status_ts ON events(status, ts);
                CREATE INDEX IF NOT EXISTS idx_events_tool_ts ON events(tool_name, ts);

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    event_id INTEGER,
                    service TEXT NOT NULL,
                    alert_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    client_ip TEXT NOT NULL DEFAULT '',
                    client_info TEXT NOT NULL DEFAULT '',
                    delivery_status TEXT NOT NULL DEFAULT 'pending',
                    delivery_provider TEXT NOT NULL DEFAULT '',
                    delivery_error TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts);
                CREATE INDEX IF NOT EXISTS idx_alerts_type_ts ON alerts(service, alert_type, ts);

                CREATE TABLE IF NOT EXISTS control_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def prune(self, *, retention_days: int | None = None, max_events: int | None = None) -> None:
        days = _retention_days() if retention_days is None else max(1, retention_days)
        cap = _max_events() if max_events is None else max(1, max_events)
        cutoff = time.time() - days * 86400
        with self._lock:
            self._conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self._conn.execute("DELETE FROM alerts WHERE ts < ?", (cutoff,))
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM events").fetchone()
            total = int(row["cnt"]) if row else 0
            if total > cap:
                excess = total - cap
                self._conn.execute(
                    "DELETE FROM events WHERE id IN (SELECT id FROM events ORDER BY id ASC LIMIT ?)",
                    (excess,),
                )
            self._conn.commit()

    def record_event(
        self,
        *,
        service: str,
        rpc_method: str,
        tool_name: str = "",
        is_bm25: bool = False,
        status: str = "ok",
        http_status: int = 200,
        latency_ms: float = 0.0,
        input_chars: int = 0,
        output_chars: int = 0,
        est_input_tokens: int = 0,
        est_output_tokens: int = 0,
        firecrawl_credits: float = 0.0,
        cache_hit: bool = False,
        client_ip: str = "",
        user_agent: str = "",
        client_name: str = "",
        client_version: str = "",
        args_preview: str = "",
        error_summary: str = "",
        ts: float | None = None,
    ) -> int:
        now = time.time() if ts is None else ts
        domain = classify_domain(service, tool_name)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO events (
                    ts, service, domain, rpc_method, tool_name, is_bm25, status,
                    http_status, latency_ms, input_chars, output_chars,
                    est_input_tokens, est_output_tokens, firecrawl_credits,
                    cache_hit, client_ip, user_agent, client_name, client_version,
                    args_preview, error_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    service,
                    domain,
                    rpc_method,
                    tool_name,
                    1 if is_bm25 else 0,
                    status,
                    int(http_status),
                    round(float(latency_ms), 2),
                    int(input_chars),
                    int(output_chars),
                    int(est_input_tokens),
                    int(est_output_tokens),
                    float(firecrawl_credits),
                    1 if cache_hit else 0,
                    client_ip[:128],
                    user_agent[:256],
                    client_name[:128],
                    client_version[:64],
                    args_preview[:500],
                    error_summary[:500],
                ),
            )
            self._conn.commit()
            event_id = int(cur.lastrowid or 0)
            self._write_count += 1
            if self._write_count % 200 == 0:
                self.prune()
            return event_id

    def mark_event_alert(self, event_id: int) -> None:
        if event_id <= 0:
            return
        with self._lock:
            self._conn.execute("UPDATE events SET status = 'alert' WHERE id = ? AND status = 'ok'", (event_id,))
            self._conn.commit()

    def record_alert(
        self,
        *,
        event_id: int | None = None,
        service: str,
        alert_type: str,
        severity: str = "warning",
        title: str,
        detail: str,
        client_ip: str = "",
        client_info: str = "",
        delivery_status: str = "pending",
        delivery_provider: str = "",
        delivery_error: str = "",
        ts: float | None = None,
    ) -> int:
        now = time.time() if ts is None else ts
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO alerts (
                    ts, event_id, service, alert_type, severity, title, detail,
                    client_ip, client_info, delivery_status, delivery_provider, delivery_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    event_id,
                    service,
                    alert_type,
                    severity,
                    title[:200],
                    detail[:1000],
                    client_ip[:128],
                    client_info[:256],
                    delivery_status,
                    delivery_provider,
                    delivery_error[:500],
                ),
            )
            if event_id:
                self._conn.execute("UPDATE events SET status = 'alert' WHERE id = ? AND status = 'ok'", (event_id,))
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def update_alert_delivery(
        self,
        alert_id: int,
        *,
        delivery_status: str,
        delivery_provider: str = "",
        delivery_error: str = "",
    ) -> None:
        if alert_id <= 0:
            return
        with self._lock:
            self._conn.execute(
                """
                UPDATE alerts
                SET delivery_status = ?, delivery_provider = ?, delivery_error = ?
                WHERE id = ?
                """,
                (delivery_status, delivery_provider, delivery_error[:500], alert_id),
            )
            self._conn.commit()

    def get_last_alert_time(self, service: str, alert_type: str) -> float | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT ts FROM alerts WHERE service = ? AND alert_type = ? ORDER BY ts DESC LIMIT 1",
                (service, alert_type),
            ).fetchone()
            return float(row["ts"]) if row else None

    def count_recent_requests(self, service: str, window_sec: float = 60.0, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - window_sec
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM events WHERE service = ? AND ts >= ?",
                (service, cutoff),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def get_kill_switch(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT value, updated_at FROM control_state WHERE key = 'kill_switch'").fetchone()
            if not row:
                return {"active": False, "reason": "", "updated_at": None}
            try:
                payload = json.loads(row["value"])
                return {
                    "active": bool(payload.get("active", False)),
                    "reason": str(payload.get("reason", "")),
                    "updated_at": float(row["updated_at"]),
                }
            except Exception:
                return {
                    "active": row["value"] == "1",
                    "reason": "",
                    "updated_at": float(row["updated_at"]),
                }

    def set_kill_switch(self, active: bool, reason: str = "") -> dict[str, Any]:
        now = time.time()
        payload = json.dumps({"active": bool(active), "reason": reason.strip()}, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO control_state (key, value, updated_at)
                VALUES ('kill_switch', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (payload, now),
            )
            self._conn.commit()
            self._kill_cache_value = bool(active)
            self._kill_cache_expires = time.monotonic() + 1.0
        return {"active": bool(active), "reason": reason.strip(), "updated_at": now}

    def is_kill_switch_active(self, cache_ttl_sec: float = 1.0) -> bool:
        mono = time.monotonic()
        if self._kill_cache_value is not None and mono < self._kill_cache_expires:
            return self._kill_cache_value
        state = self.get_kill_switch()
        active = bool(state.get("active", False))
        self._kill_cache_value = active
        self._kill_cache_expires = mono + max(0.05, cache_ttl_sec)
        return active

    def get_overview(self, range_key: str = "24h", service: str = "all", now: float | None = None) -> dict[str, Any]:
        if range_key not in _RANGE_CONFIG:
            range_key = "24h"
        window_sec, bucket_count, label_fmt = _RANGE_CONFIG[range_key]
        end_ts = time.time() if now is None else now
        start_ts = end_ts - window_sec
        bucket_sec = window_sec / bucket_count

        where_clauses = ["ts >= ?", "ts <= ?"]
        params: list[Any] = [start_ts, end_ts]
        if service in {"notes_web", "github"}:
            where_clauses.append("service = ?")
            params.append(service)
        where_sql = " AND ".join(where_clauses)

        alert_where = ["ts >= ?", "ts <= ?"]
        alert_params: list[Any] = [start_ts, end_ts]
        if service in {"notes_web", "github"}:
            alert_where.append("service = ?")
            alert_params.append(service)

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT ts, service, domain, rpc_method, tool_name, is_bm25, status,
                       latency_ms, est_input_tokens, est_output_tokens,
                       firecrawl_credits, cache_hit
                FROM events
                WHERE {where_sql}
                ORDER BY ts ASC
                """,
                params,
            ).fetchall()

            alert_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM alerts WHERE {' AND '.join(alert_where)}",
                alert_params,
            ).fetchone()
            recent_alert = self._conn.execute(
                f"SELECT title, alert_type, ts FROM alerts WHERE {' AND '.join(alert_where)} ORDER BY ts DESC LIMIT 1",
                alert_params,
            ).fetchone()

        bucket_calls = [0] * bucket_count
        bucket_tokens = [0] * bucket_count
        bucket_credits = [0.0] * bucket_count
        labels: list[str] = []
        for idx in range(bucket_count):
            b_ts = start_ts + (idx + 1) * bucket_sec
            labels.append(datetime.fromtimestamp(b_ts).strftime(label_fmt))

        tool_calls = 0
        total_requests = len(rows)
        ok_requests = 0
        latencies: list[float] = []
        credits_used = 0.0
        cache_hits = 0
        est_credits_saved = 0
        est_in_tokens = 0
        est_out_tokens = 0
        bm25_calls = 0

        domain_tokens: dict[str, int] = {"firecrawl": 0, "github": 0, "notes": 0}
        domain_calls: dict[str, int] = {"firecrawl": 0, "github": 0, "notes": 0}
        tool_stats: dict[str, dict[str, Any]] = {}

        for r in rows:
            ts_val = float(r["ts"])
            b_idx = min(bucket_count - 1, max(0, int((ts_val - start_ts) / bucket_sec)))
            in_tok = int(r["est_input_tokens"] or 0)
            out_tok = int(r["est_output_tokens"] or 0)
            tok = in_tok + out_tok
            cr = float(r["firecrawl_credits"] or 0.0)
            status = str(r["status"])
            method = str(r["rpc_method"])
            tname = str(r["tool_name"] or "")
            svc = str(r["service"])
            dom = str(r["domain"])

            if status in {"ok", "alert"}:
                ok_requests += 1
            latencies.append(float(r["latency_ms"] or 0.0))

            est_in_tokens += in_tok
            est_out_tokens += out_tok
            credits_used += cr
            if int(r["cache_hit"] or 0) == 1:
                cache_hits += 1
                est_credits_saved += 2 if tname == "web_search" else 1

            bucket_tokens[b_idx] += tok
            bucket_credits[b_idx] += cr

            if method == "tools/call":
                tool_calls += 1
                bucket_calls[b_idx] += 1
                if int(r["is_bm25"] or 0) == 1:
                    bm25_calls += 1

                if dom in domain_calls:
                    domain_calls[dom] += 1
                    domain_tokens[dom] += tok

                if tname:
                    entry = tool_stats.get(tname)
                    if entry is None:
                        entry = {
                            "name": tname,
                            "service": svc,
                            "domain": dom,
                            "calls": 0,
                            "est_tokens": 0,
                            "latency_sum": 0.0,
                            "is_bm25": bool(r["is_bm25"]),
                        }
                        tool_stats[tname] = entry
                    entry["calls"] += 1
                    entry["est_tokens"] += tok
                    entry["latency_sum"] += float(r["latency_ms"] or 0.0)
                    if r["is_bm25"]:
                        entry["is_bm25"] = True

        latencies.sort()
        total_tok = est_in_tokens + est_out_tokens
        success_rate = round((ok_requests / total_requests) * 100, 1) if total_requests > 0 else 100.0
        rpm = round(tool_calls / max(1.0, window_sec / 60.0), 2)
        bm25_share = round((bm25_calls / tool_calls) * 100, 1) if tool_calls > 0 else 0.0

        dom_weight_total = sum(domain_tokens.values()) or sum(domain_calls.values())
        dom_source = domain_tokens if sum(domain_tokens.values()) > 0 else domain_calls
        if dom_weight_total > 0:
            fc_pct = round(dom_source["firecrawl"] / dom_weight_total * 100)
            gh_pct = round(dom_source["github"] / dom_weight_total * 100)
            nt_pct = max(0, 100 - fc_pct - gh_pct)
        else:
            fc_pct = gh_pct = nt_pct = 0

        top_tools = sorted(tool_stats.values(), key=lambda x: (-x["calls"], -x["est_tokens"]))[:8]
        formatted_tools = [
            {
                "name": t["name"],
                "service": t["service"],
                "domain": t["domain"],
                "calls": t["calls"],
                "est_tokens": t["est_tokens"],
                "avg_latency_ms": round(t["latency_sum"] / max(1, t["calls"]), 1),
                "is_bm25": t["is_bm25"],
            }
            for t in top_tools
        ]

        credits_clean = int(credits_used) if float(credits_used).is_integer() else round(credits_used, 2)

        return {
            "range": range_key,
            "service": service,
            "kpis": {
                "calls": tool_calls,
                "total_requests": total_requests,
                "rpm": rpm,
                "success_rate": success_rate,
                "p50_ms": round(_percentile(latencies, 0.50), 1),
                "p95_ms": round(_percentile(latencies, 0.95), 1),
                "credits_used": credits_clean,
                "cache_hits": cache_hits,
                "est_credits_saved": est_credits_saved,
                "est_input_tokens": est_in_tokens,
                "est_output_tokens": est_out_tokens,
                "est_total_tokens": total_tok,
                "avg_tokens_per_call": round(total_tok / tool_calls) if tool_calls > 0 else 0,
                "alert_count": int(alert_row["cnt"]) if alert_row else 0,
                "last_alert_title": str(recent_alert["title"]) if recent_alert else "",
                "bm25_share": bm25_share,
            },
            "series": {
                "labels": labels,
                "calls": bucket_calls,
                "tokens": bucket_tokens,
                "credits": [int(c) if float(c).is_integer() else round(c, 2) for c in bucket_credits],
            },
            "domains": {
                "firecrawl_pct": fc_pct,
                "github_pct": gh_pct,
                "notes_pct": nt_pct,
                "calls": domain_calls,
                "tokens": domain_tokens,
            },
            "top_tools": formatted_tools,
        }

    def get_logs(
        self,
        *,
        limit: int = 20,
        before_id: int | None = None,
        after_id: int | None = None,
        service: str = "all",
        filter_kind: str = "all",
        query: str = "",
    ) -> dict[str, Any]:
        clamped_limit = max(1, min(int(limit), 100))
        where_clauses: list[str] = []
        params: list[Any] = []

        if service in {"notes_web", "github"}:
            where_clauses.append("e.service = ?")
            params.append(service)

        if filter_kind == "call":
            where_clauses.append("e.rpc_method = 'tools/call'")
        elif filter_kind == "alert":
            where_clauses.append("(e.status = 'alert' OR EXISTS (SELECT 1 FROM alerts a WHERE a.event_id = e.id))")
        elif filter_kind == "error":
            where_clauses.append("e.status IN ('error', 'blocked')")

        clean_q = query.strip()
        if clean_q:
            like = f"%{clean_q}%"
            where_clauses.append(
                "(e.tool_name LIKE ? OR e.rpc_method LIKE ? OR e.client_ip LIKE ? "
                "OR e.client_name LIKE ? OR e.args_preview LIKE ? OR e.error_summary LIKE ?)"
            )
            params.extend([like, like, like, like, like, like])

        base_where = " AND ".join(where_clauses) if where_clauses else "1=1"
        page_clauses = list(where_clauses)
        page_params = list(params)

        if after_id is not None and after_id > 0:
            page_clauses.append("e.id > ?")
            page_params.append(int(after_id))
        if before_id is not None and before_id > 0:
            page_clauses.append("e.id < ?")
            page_params.append(int(before_id))

        page_where = " AND ".join(page_clauses) if page_clauses else "1=1"

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT e.*,
                       (SELECT a.alert_type FROM alerts a WHERE a.event_id = e.id ORDER BY a.id DESC LIMIT 1) AS alert_type,
                       (SELECT a.delivery_status FROM alerts a WHERE a.event_id = e.id ORDER BY a.id DESC LIMIT 1) AS alert_delivery
                FROM events e
                WHERE {page_where}
                ORDER BY e.id DESC
                LIMIT ?
                """,
                [*page_params, clamped_limit + 1],
            ).fetchall()

            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM events e WHERE {base_where}",
                params,
            ).fetchone()
            latest_row = self._conn.execute("SELECT MAX(id) AS max_id FROM events").fetchone()

        has_more = len(rows) > clamped_limit
        trimmed = rows[:clamped_limit]

        items: list[dict[str, Any]] = []
        for r in trimmed:
            items.append(
                {
                    "id": int(r["id"]),
                    "ts": float(r["ts"]),
                    "time": datetime.fromtimestamp(float(r["ts"])).strftime("%m-%d %H:%M:%S"),
                    "service": str(r["service"]),
                    "domain": str(r["domain"]),
                    "rpc_method": str(r["rpc_method"]),
                    "tool_name": str(r["tool_name"]),
                    "is_bm25": bool(r["is_bm25"]),
                    "status": str(r["status"]),
                    "http_status": int(r["http_status"]),
                    "latency_ms": float(r["latency_ms"]),
                    "est_input_tokens": int(r["est_input_tokens"]),
                    "est_output_tokens": int(r["est_output_tokens"]),
                    "est_total_tokens": int(r["est_input_tokens"]) + int(r["est_output_tokens"]),
                    "firecrawl_credits": float(r["firecrawl_credits"]),
                    "cache_hit": bool(r["cache_hit"]),
                    "client_ip": str(r["client_ip"]),
                    "user_agent": str(r["user_agent"]),
                    "client_name": str(r["client_name"]),
                    "client_version": str(r["client_version"]),
                    "args_preview": str(r["args_preview"]),
                    "error_summary": str(r["error_summary"]),
                    "alert_type": str(r["alert_type"] or ""),
                    "alert_delivery": str(r["alert_delivery"] or ""),
                }
            )

        next_before = items[-1]["id"] if items and has_more else None
        latest_id = int(latest_row["max_id"]) if latest_row and latest_row["max_id"] is not None else 0

        return {
            "items": items,
            "has_more": has_more,
            "next_before_id": next_before,
            "latest_id": latest_id,
            "total_matching": int(total_row["cnt"]) if total_row else 0,
        }


_STORES: dict[str, TelemetryStore] = {}
_STORE_LOCK = threading.Lock()


def resolve_telemetry_db_path() -> Path:
    raw = os.getenv("TELEMETRY_DB_PATH", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return _DEFAULT_DB_PATH.resolve()


def get_telemetry_store() -> TelemetryStore:
    db_path = resolve_telemetry_db_path()
    key = str(db_path)
    with _STORE_LOCK:
        store = _STORES.get(key)
        if store is None:
            store = TelemetryStore(db_path)
            _STORES[key] = store
        return store


def reset_telemetry_stores() -> None:
    """Test helper to close and clear cached TelemetryStore instances."""
    with _STORE_LOCK:
        for store in _STORES.values():
            try:
                store.close()
            except Exception:
                pass
        _STORES.clear()
