from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_DB_PATH = _REPO_ROOT / "data" / "telemetry.db"

_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api_key|apikey|auth|authorization|bearer|pat|cookie|credential|private_key|jwt|session)",
    re.IGNORECASE,
)
_SENSITIVE_VALUE_RE = re.compile(
    r"(ghp_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|fc-[A-Za-z0-9_-]{12,}|"
    r"keen_[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{16,}|Bearer\s+[A-Za-z0-9._-]{12,})",
    re.IGNORECASE,
)
_CJK_RE = re.compile(r"[\u3000-\u303F\u3400-\u4DBF\u4E00-\u9FFF\uFF00-\uFFEF\U00020000-\U0002A6DF]")

_RANGE_CONFIG: dict[str, tuple[int, int, str]] = {
    # range_key -> (window_seconds, bucket_count, label_fmt)
    "1h": (3600, 60, "%H:%M"),
    "24h": (86400, 96, "%H:%M"),
    "7d": (7 * 86400, 84, "%m/%d"),
    "30d": (30 * 86400, 60, "%m/%d"),
}


def estimate_tokens(text: str | None) -> int:
    """Estimate LLM tokens using a lightweight CJK/ASCII mixed heuristic."""
    if not text:
        return 0
    cjk_count = len(_CJK_RE.findall(text))
    other_count = len(text) - cjk_count
    est = round(cjk_count * 0.65 + other_count * 0.25)
    return max(1, est)


def classify_domain(service: str, tool_name: str) -> str:
    """Classify an MCP call into firecrawl, notes, github, travel, or system."""
    if service == "travel" or tool_name.startswith(("flights_", "hotels_", "serpapi_")):
        return "travel"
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
    if isinstance(obj, str):
        masked = _SENSITIVE_VALUE_RE.sub("***", obj)
        if len(masked) > 160:
            return masked[:157] + "..."
        return masked
    return obj


def sanitize_args_preview(args: Any, max_chars: int = 360) -> str:
    """Serialize and redact tool arguments into a compact preview string."""
    if args is None:
        return ""
    try:
        redacted = _redact_obj(args)
        text = json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return "[unserializable args]"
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
    """SQLite WAL backed telemetry and activity log store."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._write_count = 0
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
                    routing_credits_saved REAL NOT NULL DEFAULT 0,
                    provider TEXT NOT NULL DEFAULT '',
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
                CREATE INDEX IF NOT EXISTS idx_events_service_id ON events(service, id DESC);
                CREATE INDEX IF NOT EXISTS idx_events_status_ts ON events(status, ts);
                CREATE INDEX IF NOT EXISTS idx_events_tool_ts ON events(tool_name, ts);

                CREATE TABLE IF NOT EXISTS firecrawl_job_credits (
                    job_id TEXT PRIMARY KEY,
                    credits REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                DROP TABLE IF EXISTS alerts;
                DROP TABLE IF EXISTS control_state;
                """
            )
            cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(events)").fetchall()}
            if "provider" not in cols:
                self._conn.execute("ALTER TABLE events ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
            if "routing_credits_saved" not in cols:
                self._conn.execute("ALTER TABLE events ADD COLUMN routing_credits_saved REAL NOT NULL DEFAULT 0")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record_job_credit_delta(self, job_id: str, cumulative_credits: float) -> float:
        """Persist cumulative job_total credits per job_id and return only the unbilled delta."""
        clean_id = job_id.strip()
        if not clean_id or cumulative_credits <= 0:
            return 0.0
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT credits FROM firecrawl_job_credits WHERE job_id = ?",
                (clean_id,),
            ).fetchone()
            prev = float(row["credits"]) if row is not None else 0.0
            if cumulative_credits <= prev:
                return 0.0
            delta = cumulative_credits - prev
            self._conn.execute(
                """
                INSERT INTO firecrawl_job_credits (job_id, credits, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    credits = excluded.credits,
                    updated_at = excluded.updated_at
                """,
                (clean_id, float(cumulative_credits), now),
            )
            self._conn.commit()
            return delta

    def prune(self, *, retention_days: int | None = None, max_events: int | None = None) -> None:
        days = _retention_days() if retention_days is None else max(1, retention_days)
        cap = _max_events() if max_events is None else max(1, max_events)
        cutoff = time.time() - days * 86400
        job_cutoff = time.time() - 30 * 86400
        with self._lock:
            self._conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self._conn.execute("DELETE FROM firecrawl_job_credits WHERE updated_at < ?", (job_cutoff,))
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
        routing_credits_saved: float = 0.0,
        provider: str = "",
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
                    routing_credits_saved, provider,
                    cache_hit, client_ip, user_agent, client_name, client_version,
                    args_preview, error_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    float(routing_credits_saved),
                    provider[:32],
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

    def get_keenable_routing_stats(self) -> dict[str, int]:
        """Return persistent Keenable search/scrape hit counts aggregated from SQLite events."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    SUM(CASE WHEN tool_name = 'web_search' THEN 1 ELSE 0 END) AS search_hits,
                    SUM(CASE WHEN tool_name IN ('web_scrape', 'web_batch_scrape') THEN 1 ELSE 0 END) AS fetch_hits
                FROM events
                WHERE rpc_method = 'tools/call'
                  AND status IN ('ok', 'alert')
                  AND cache_hit = 0
                  AND provider IN ('keenable', 'mixed')
                """
            ).fetchone()
        return {
            "keenable_search_hits": int(row["search_hits"] or 0) if row else 0,
            "keenable_fetch_hits": int(row["fetch_hits"] or 0) if row else 0,
        }

    def get_overview(self, range_key: str = "24h", service: str = "all", now: float | None = None) -> dict[str, Any]:
        if range_key not in _RANGE_CONFIG:
            range_key = "24h"
        window_sec, bucket_count, label_fmt = _RANGE_CONFIG[range_key]
        end_ts = time.time() if now is None else float(now)
        bucket_sec = window_sec // bucket_count
        aligned_end_ts = float((math.floor(end_ts / bucket_sec) + 1) * bucket_sec)
        start_ts = aligned_end_ts - window_sec

        where_clauses = ["ts >= ?", "ts <= ?", "service IN ('notes_web', 'github', 'travel')"]
        params: list[Any] = [start_ts, end_ts]
        if service in {"notes_web", "github", "travel"}:
            where_clauses.append("service = ?")
            params.append(service)
        where_sql = " AND ".join(where_clauses)

        with self._lock:
            kpi_row = self._conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_requests,
                    SUM(CASE WHEN status IN ('ok', 'alert') THEN 1 ELSE 0 END) AS ok_requests,
                    SUM(CASE WHEN rpc_method = 'tools/call' THEN 1 ELSE 0 END) AS tool_calls,
                    SUM(CASE WHEN rpc_method = 'tools/call' AND is_bm25 = 1 THEN 1 ELSE 0 END) AS bm25_calls,
                    SUM(CASE WHEN rpc_method = 'tools/call' THEN est_input_tokens ELSE 0 END) AS est_in_tokens,
                    SUM(CASE WHEN rpc_method = 'tools/call' THEN est_output_tokens ELSE 0 END) AS est_out_tokens,
                    SUM(
                        CASE
                            WHEN domain = 'firecrawl' AND firecrawl_credits > 0 THEN firecrawl_credits
                            ELSE 0
                        END
                    ) AS fc_credits_used,
                    SUM(
                        CASE
                            WHEN domain = 'travel'
                                AND rpc_method = 'tools/call'
                                AND status IN ('ok', 'alert')
                                AND cache_hit = 0
                                AND tool_name NOT IN ('', 'serpapi_check_account', 'search_tools', 'call_tool')
                            THEN 1
                            ELSE 0
                        END
                    ) AS serp_credits_used,
                    SUM(
                        CASE
                            WHEN domain = 'firecrawl' AND firecrawl_credits > 0 THEN firecrawl_credits
                            WHEN domain = 'travel'
                                AND rpc_method = 'tools/call'
                                AND status IN ('ok', 'alert')
                                AND cache_hit = 0
                                AND tool_name NOT IN ('', 'serpapi_check_account', 'search_tools', 'call_tool')
                            THEN 1
                            ELSE 0
                        END
                    ) AS credits_used,
                    SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END) AS cache_hits,
                    SUM(
                        CASE
                            WHEN cache_hit = 1 AND domain = 'firecrawl' THEN (CASE WHEN tool_name = 'web_search' THEN 2 ELSE 1 END)
                            WHEN cache_hit = 1
                                AND domain = 'travel'
                                AND rpc_method = 'tools/call'
                                AND tool_name NOT IN ('', 'serpapi_check_account', 'search_tools', 'call_tool')
                            THEN 1
                            ELSE 0
                        END
                    ) AS est_credits_saved_by_cache,
                    SUM(
                        CASE
                            WHEN cache_hit = 0 AND status IN ('ok', 'alert') THEN routing_credits_saved
                            ELSE 0
                        END
                    ) AS est_credits_saved_by_routing,
                    SUM(
                        CASE
                            WHEN rpc_method = 'tools/call'
                                AND domain = 'firecrawl'
                                AND status IN ('ok', 'alert')
                                AND firecrawl_credits <= 0
                            THEN 1
                            ELSE 0
                        END
                    ) AS zero_credit_web_calls
                FROM events
                WHERE {where_sql}
                """,
                params,
            ).fetchone()

            bucket_rows = self._conn.execute(
                f"""
                SELECT
                    MIN(?, MAX(0, CAST((ts - ?) / ? AS INTEGER))) AS b_idx,
                    SUM(CASE WHEN rpc_method = 'tools/call' THEN 1 ELSE 0 END) AS b_calls,
                    SUM(CASE WHEN rpc_method = 'tools/call' THEN est_input_tokens + est_output_tokens ELSE 0 END) AS b_tokens,
                    SUM(
                        CASE
                            WHEN domain = 'firecrawl' AND firecrawl_credits > 0 THEN firecrawl_credits
                            ELSE 0
                        END
                    ) AS b_fc_credits,
                    SUM(
                        CASE
                            WHEN domain = 'travel'
                                AND rpc_method = 'tools/call'
                                AND status IN ('ok', 'alert')
                                AND cache_hit = 0
                                AND tool_name NOT IN ('', 'serpapi_check_account', 'search_tools', 'call_tool')
                            THEN 1
                            ELSE 0
                        END
                    ) AS b_serp_credits,
                    SUM(
                        CASE
                            WHEN domain = 'firecrawl' AND firecrawl_credits > 0 THEN firecrawl_credits
                            WHEN domain = 'travel'
                                AND rpc_method = 'tools/call'
                                AND status IN ('ok', 'alert')
                                AND cache_hit = 0
                                AND tool_name NOT IN ('', 'serpapi_check_account', 'search_tools', 'call_tool')
                            THEN 1
                            ELSE 0
                        END
                    ) AS b_credits
                FROM events
                WHERE {where_sql}
                GROUP BY b_idx
                """,
                [bucket_count - 1, start_ts, bucket_sec, *params],
            ).fetchall()

            domain_rows = self._conn.execute(
                f"""
                SELECT
                    domain,
                    COUNT(*) AS calls,
                    SUM(est_input_tokens + est_output_tokens) AS tokens
                FROM events
                WHERE {where_sql} AND rpc_method = 'tools/call'
                GROUP BY domain
                """,
                params,
            ).fetchall()

            tool_rows = self._conn.execute(
                f"""
                SELECT
                    tool_name,
                    MAX(service) AS service,
                    MAX(domain) AS domain,
                    COUNT(*) AS calls,
                    SUM(est_input_tokens + est_output_tokens) AS est_tokens,
                    SUM(latency_ms) AS latency_sum,
                    MAX(is_bm25) AS is_bm25
                FROM events
                WHERE {where_sql} AND rpc_method = 'tools/call' AND tool_name != ''
                GROUP BY tool_name
                ORDER BY calls DESC, est_tokens DESC
                LIMIT 8
                """,
                params,
            ).fetchall()

            lat_rows = self._conn.execute(
                f"""
                SELECT latency_ms
                FROM events
                WHERE {where_sql} AND rpc_method = 'tools/call'
                ORDER BY latency_ms ASC
                """,
                params,
            ).fetchall()
            if not lat_rows and kpi_row and int(kpi_row["total_requests"] or 0) > 0:
                lat_rows = self._conn.execute(
                    f"SELECT latency_ms FROM events WHERE {where_sql} ORDER BY latency_ms ASC",
                    params,
                ).fetchall()

        bucket_calls = [0] * bucket_count
        bucket_tokens = [0] * bucket_count
        bucket_credits = [0.0] * bucket_count
        bucket_fc_credits = [0.0] * bucket_count
        bucket_serp_credits = [0] * bucket_count
        labels: list[str] = []
        timestamps: list[float] = []
        for idx in range(bucket_count):
            b_ts = start_ts + idx * bucket_sec
            timestamps.append(round(b_ts, 3))
            labels.append(datetime.fromtimestamp(b_ts).strftime(label_fmt))

        for br in bucket_rows:
            b_idx = int(br["b_idx"] or 0)
            if 0 <= b_idx < bucket_count:
                bucket_calls[b_idx] = int(br["b_calls"] or 0)
                bucket_tokens[b_idx] = int(br["b_tokens"] or 0)
                bucket_fc_credits[b_idx] = float(br["b_fc_credits"] or 0.0)
                bucket_serp_credits[b_idx] = int(br["b_serp_credits"] or 0)
                bucket_credits[b_idx] = float(br["b_credits"] or 0.0)

        total_requests = int(kpi_row["total_requests"] or 0) if kpi_row else 0
        ok_requests = int(kpi_row["ok_requests"] or 0) if kpi_row else 0
        error_requests = max(0, total_requests - ok_requests)
        tool_calls = int(kpi_row["tool_calls"] or 0) if kpi_row else 0
        bm25_calls = int(kpi_row["bm25_calls"] or 0) if kpi_row else 0
        est_in_tokens = int(kpi_row["est_in_tokens"] or 0) if kpi_row else 0
        est_out_tokens = int(kpi_row["est_out_tokens"] or 0) if kpi_row else 0
        fc_credits_used = float(kpi_row["fc_credits_used"] or 0.0) if kpi_row else 0.0
        serp_credits_used = int(kpi_row["serp_credits_used"] or 0) if kpi_row else 0
        credits_used = float(kpi_row["credits_used"] or 0.0) if kpi_row else 0.0
        cache_hits = int(kpi_row["cache_hits"] or 0) if kpi_row else 0
        est_credits_saved_by_cache = int(kpi_row["est_credits_saved_by_cache"] or 0) if kpi_row else 0
        raw_routing_saved = float(kpi_row["est_credits_saved_by_routing"] or 0.0) if kpi_row else 0.0
        est_credits_saved_by_routing: int | float = (
            int(raw_routing_saved) if raw_routing_saved.is_integer() else round(raw_routing_saved, 2)
        )
        est_credits_saved: int | float = est_credits_saved_by_cache
        zero_credit_web_calls = int(kpi_row["zero_credit_web_calls"] or 0) if kpi_row else 0

        domain_tokens: dict[str, int] = {"firecrawl": 0, "github": 0, "notes": 0, "travel": 0}
        domain_calls: dict[str, int] = {"firecrawl": 0, "github": 0, "notes": 0, "travel": 0}
        for dr in domain_rows:
            dom = str(dr["domain"] or "")
            if dom in domain_calls:
                domain_calls[dom] = int(dr["calls"] or 0)
                domain_tokens[dom] = int(dr["tokens"] or 0)

        latencies = [float(lr["latency_ms"] or 0.0) for lr in lat_rows]
        total_tok = est_in_tokens + est_out_tokens
        success_rate = round((ok_requests / total_requests) * 100, 1) if total_requests > 0 else 100.0
        rpm = round(tool_calls / max(1.0, window_sec / 60.0), 2)
        bm25_share = round((bm25_calls / tool_calls) * 100, 1) if tool_calls > 0 else 0.0
        cache_rate = round((cache_hits / tool_calls) * 100, 1) if tool_calls > 0 else 0.0
        web_calls = domain_calls["firecrawl"]
        web_cache_rate = round((cache_hits / web_calls) * 100, 1) if web_calls > 0 else 0.0
        zero_credit_web_rate = round((zero_credit_web_calls / web_calls) * 100, 1) if web_calls > 0 else 0.0

        dom_weight_total = sum(domain_tokens.values()) or sum(domain_calls.values())
        dom_source = domain_tokens if sum(domain_tokens.values()) > 0 else domain_calls
        dom_keys = ("firecrawl", "github", "notes", "travel")
        if dom_weight_total > 0:
            exact = {k: (dom_source[k] / dom_weight_total) * 100.0 for k in dom_keys}
            floors = {k: math.floor(exact[k]) for k in dom_keys}
            rem = 100 - sum(floors.values())
            by_frac = sorted(dom_keys, key=lambda k: (exact[k] - floors[k], dom_source[k]), reverse=True)
            for k in by_frac[:rem]:
                floors[k] += 1
            fc_pct, gh_pct, nt_pct, tr_pct = (
                floors["firecrawl"],
                floors["github"],
                floors["notes"],
                floors["travel"],
            )
        else:
            fc_pct = gh_pct = nt_pct = tr_pct = 0

        formatted_tools = [
            {
                "name": str(t["tool_name"]),
                "service": str(t["service"]),
                "domain": str(t["domain"]),
                "calls": int(t["calls"] or 0),
                "est_tokens": int(t["est_tokens"] or 0),
                "avg_latency_ms": round(float(t["latency_sum"] or 0.0) / max(1, int(t["calls"] or 0)), 1),
                "is_bm25": bool(t["is_bm25"]),
            }
            for t in tool_rows
        ]

        credits_clean = int(credits_used) if float(credits_used).is_integer() else round(credits_used, 2)
        fc_credits_clean = int(fc_credits_used) if float(fc_credits_used).is_integer() else round(fc_credits_used, 2)

        return {
            "range": range_key,
            "service": service,
            "kpis": {
                "calls": tool_calls,
                "total_requests": total_requests,
                "error_requests": error_requests,
                "rpm": rpm,
                "success_rate": success_rate,
                "p50_ms": round(_percentile(latencies, 0.50), 1),
                "p95_ms": round(_percentile(latencies, 0.95), 1),
                "credits_used": credits_clean,
                "firecrawl_credits_used": fc_credits_clean,
                "serpapi_credits_used": serp_credits_used,
                "cache_hits": cache_hits,
                "cache_rate": cache_rate,
                "web_cache_rate": web_cache_rate,
                "zero_credit_web_rate": zero_credit_web_rate,
                "est_credits_saved": est_credits_saved,
                "est_credits_saved_by_cache": est_credits_saved_by_cache,
                "est_credits_saved_by_routing": est_credits_saved_by_routing,
                "est_input_tokens": est_in_tokens,
                "est_output_tokens": est_out_tokens,
                "est_total_tokens": total_tok,
                "avg_tokens_per_call": round(total_tok / tool_calls) if tool_calls > 0 else 0,
                "bm25_share": bm25_share,
            },
            "series": {
                "bucket_seconds": bucket_sec,
                "labels": labels,
                "timestamps": timestamps,
                "calls": bucket_calls,
                "tokens": bucket_tokens,
                "credits": [int(c) if float(c).is_integer() else round(c, 2) for c in bucket_credits],
                "firecrawl_credits": [int(c) if float(c).is_integer() else round(c, 2) for c in bucket_fc_credits],
                "serpapi_credits": bucket_serp_credits,
            },
            "domains": {
                "firecrawl_pct": fc_pct,
                "github_pct": gh_pct,
                "notes_pct": nt_pct,
                "travel_pct": tr_pct,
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
        include_total: bool = True,
    ) -> dict[str, Any]:
        clamped_limit = max(1, min(int(limit), 100))
        where_clauses: list[str] = ["e.service IN ('notes_web', 'github', 'travel')"]
        params: list[Any] = []

        if service in {"notes_web", "github", "travel"}:
            where_clauses.append("e.service = ?")
            params.append(service)

        if filter_kind == "call":
            where_clauses.append("e.rpc_method = 'tools/call'")
        elif filter_kind == "error":
            where_clauses.append("e.status NOT IN ('ok', 'alert')")

        clean_q = query.strip()
        if clean_q:
            like = f"%{clean_q}%"
            where_clauses.append(
                "(e.tool_name LIKE ? OR e.rpc_method LIKE ? OR e.client_ip LIKE ? "
                "OR e.client_name LIKE ? OR e.args_preview LIKE ? OR e.error_summary LIKE ?)"
            )
            params.extend([like, like, like, like, like, like])

        base_where = " AND ".join(where_clauses)
        page_clauses = list(where_clauses)
        page_params = list(params)

        if after_id is not None and after_id > 0:
            page_clauses.append("e.id > ?")
            page_params.append(int(after_id))
        if before_id is not None and before_id > 0:
            page_clauses.append("e.id < ?")
            page_params.append(int(before_id))

        page_where = " AND ".join(page_clauses)

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT e.*
                FROM events e
                WHERE {page_where}
                ORDER BY e.id DESC
                LIMIT ?
                """,
                [*page_params, clamped_limit + 1],
            ).fetchall()

            total_row = (
                self._conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM events e WHERE {base_where}",
                    params,
                ).fetchone()
                if include_total
                else None
            )
            latest_row = self._conn.execute(
                "SELECT MAX(id) AS max_id FROM events WHERE service IN ('notes_web', 'github', 'travel')"
            ).fetchone()

        has_more = len(rows) > clamped_limit
        trimmed = rows[:clamped_limit]

        items: list[dict[str, Any]] = []
        for r in trimmed:
            raw_status = str(r["status"])
            normalized_status = "ok" if raw_status == "alert" else raw_status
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
                    "status": normalized_status,
                    "http_status": int(r["http_status"]),
                    "latency_ms": float(r["latency_ms"]),
                    "est_input_tokens": int(r["est_input_tokens"]),
                    "est_output_tokens": int(r["est_output_tokens"]),
                    "est_total_tokens": int(r["est_input_tokens"]) + int(r["est_output_tokens"]),
                    "firecrawl_credits": float(r["firecrawl_credits"]),
                    "routing_credits_saved": float(r["routing_credits_saved"] or 0.0),
                    "provider": str(r["provider"] or ""),
                    "cache_hit": bool(r["cache_hit"]),
                    "client_ip": str(r["client_ip"]),
                    "user_agent": str(r["user_agent"]),
                    "client_name": str(r["client_name"]),
                    "client_version": str(r["client_version"]),
                    "args_preview": str(r["args_preview"]),
                    "error_summary": str(r["error_summary"]),
                }
            )

        next_before = items[-1]["id"] if items and has_more else None
        latest_id = int(latest_row["max_id"]) if latest_row and latest_row["max_id"] is not None else 0

        return {
            "items": items,
            "has_more": has_more,
            "next_before_id": next_before,
            "latest_id": latest_id,
            "total_matching": (int(total_row["cnt"]) if total_row else 0) if include_total else None,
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
            with suppress(Exception):
                store.close()
        _STORES.clear()
