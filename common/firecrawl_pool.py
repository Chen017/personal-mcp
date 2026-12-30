"""Firecrawl API key failover pool and burst-credit usage ledger.

Extracted from `servers/notes_web.py` to separate stateful key-pool rotation,
cooldown tracking, and burst credit accounting from MCP tool handlers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

_VALID_SLOT_STATUSES = {"active", "exhausted", "rate_limited", "invalid"}


def _firecrawl_exhausted_cooldown() -> int:
    try:
        return max(1, int(os.getenv("FIRECRAWL_EXHAUSTED_COOLDOWN_SECONDS", "86400")))
    except ValueError:
        return 86400


def _firecrawl_ratelimit_cooldown() -> int:
    try:
        return max(1, int(os.getenv("FIRECRAWL_RATELIMIT_COOLDOWN_SECONDS", "60")))
    except ValueError:
        return 60


def _firecrawl_pool_state_path() -> str:
    raw = os.getenv("FIRECRAWL_POOL_STATE_PATH")
    if raw is not None:
        cleaned = raw.strip()
        if cleaned.lower() in {"", "0", "false", "none", "off"}:
            return ""
        return cleaned
    if "PYTEST_CURRENT_TEST" in os.environ:
        return ""
    return "data/firecrawl_pool_state.json"


def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:24]


def _normalize_quota(val: int | float | None) -> int | float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return int(val) if isinstance(val, float) and val.is_integer() else val


def _firecrawl_include_remaining_credits() -> bool:
    return os.getenv("FIRECRAWL_INCLUDE_REMAINING_CREDITS", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _firecrawl_burst_gap_seconds() -> float:
    return max(5.0, float(os.getenv("FIRECRAWL_BURST_GAP_SECONDS", "300")))


def _firecrawl_low_credit_threshold() -> int:
    return max(0, int(os.getenv("FIRECRAWL_LOW_CREDIT_THRESHOLD", "50")))


def _firecrawl_usage_ledger_path() -> str:
    return os.getenv("FIRECRAWL_USAGE_LEDGER_PATH", "").strip()


def _parse_firecrawl_api_keys() -> list[str]:
    """Parse ordered, deduplicated Firecrawl API keys from FIRECRAWL_API_KEYS and FIRECRAWL_API_KEY."""
    keys: list[str] = []
    seen: set[str] = set()

    raw_multi = os.getenv("FIRECRAWL_API_KEYS", "")
    if raw_multi.strip():
        for token in re.split(r"[\s,;]+", raw_multi):
            cleaned = token.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)

    single = os.getenv("FIRECRAWL_API_KEY", "").strip()
    if single and single not in seen:
        seen.add(single)
        keys.append(single)

    return keys


def _mask_api_key(api_key: str) -> str:
    if len(api_key) <= 4:
        return "***"
    if len(api_key) <= 10:
        return f"{api_key[:2]}...{api_key[-2:]}"
    return f"{api_key[:6]}...{api_key[-4:]}"


def _parse_retry_after_seconds(resp: httpx.Response, default_sec: int) -> int:
    raw = resp.headers.get("Retry-After", "").strip()
    if raw:
        try:
            parsed = float(raw)
            if parsed > 0:
                return max(1, min(int(parsed), 3600))
        except ValueError:
            pass
    return default_sec


@dataclass
class _FirecrawlKeySlot:
    api_key: str
    status: Literal["active", "exhausted", "rate_limited", "invalid"] = "active"
    cooldown_until: float = 0.0
    last_error: str = ""
    remaining_quota: int | float | None = None


class _FirecrawlKeyPool:
    """Sticky failover pool for Firecrawl API keys with cooldown tracking, disk persistence, proactive quota switch, and job affinity."""

    MAX_JOB_AFFINITY = 256

    def __init__(self) -> None:
        self._signature: tuple[str, ...] = ()
        self._loaded_state_path: str = ""
        self._slots: list[_FirecrawlKeySlot] = []
        self.active_index: int = 0
        self._job_affinity: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._job_meta: dict[tuple[str, str], dict[str, Any]] = {}
        self._pending_notices: list[str] = []

    def reset(self) -> None:
        self._signature = ()
        self._loaded_state_path = ""
        self._slots = []
        self.active_index = 0
        self._job_affinity.clear()
        self._job_meta.clear()
        self._pending_notices.clear()

    def _load_state(self, now: float | None = None) -> None:
        state_path = self._loaded_state_path
        if not state_path or not self._slots:
            return
        try:
            p = Path(state_path)
            if not p.exists():
                return
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return

        saved_slots = raw.get("slots")
        if isinstance(saved_slots, dict):
            for slot in self._slots:
                fp = _key_fingerprint(slot.api_key)
                entry = saved_slots.get(fp)
                if not isinstance(entry, dict):
                    continue
                status = entry.get("status")
                if status in _VALID_SLOT_STATUSES:
                    slot.status = status
                cd_until = entry.get("cooldown_until")
                if isinstance(cd_until, (int, float)) and not isinstance(cd_until, bool) and cd_until >= 0:
                    slot.cooldown_until = float(cd_until)
                last_err = entry.get("last_error")
                if isinstance(last_err, str):
                    slot.last_error = last_err
                slot.remaining_quota = _normalize_quota(entry.get("remaining_quota"))

        active_hash = raw.get("active_key_hash")
        if isinstance(active_hash, str) and active_hash:
            for idx, slot in enumerate(self._slots):
                if _key_fingerprint(slot.api_key) == active_hash:
                    self.active_index = idx
                    break

        ts = time.time() if now is None else now
        self._refresh_cooldowns(ts)
        if self._slots[self.active_index].status in {"exhausted", "invalid"}:
            self._advance_active_index(ts)

    def save_state(self) -> None:
        state_path = self._loaded_state_path or _firecrawl_pool_state_path()
        if not state_path or not self._slots:
            return
        try:
            p = Path(state_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            active_idx = self.active_index if 0 <= self.active_index < len(self._slots) else 0
            slots_payload: dict[str, dict[str, Any]] = {}
            for slot in self._slots:
                entry: dict[str, Any] = {
                    "status": slot.status,
                    "cooldown_until": slot.cooldown_until,
                    "last_error": slot.last_error,
                }
                if slot.remaining_quota is not None:
                    entry["remaining_quota"] = slot.remaining_quota
                slots_payload[_key_fingerprint(slot.api_key)] = entry
            payload = {
                "version": 1,
                "active_key_hash": _key_fingerprint(self._slots[active_idx].api_key),
                "slots": slots_payload,
            }
            tmp_path = p.with_name(f".{p.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp_path.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp_path, p)
        except Exception:
            pass

    def sync(self) -> list[_FirecrawlKeySlot]:
        keys = _parse_firecrawl_api_keys()
        sig = tuple(keys)
        state_path = _firecrawl_pool_state_path()
        if sig != self._signature or state_path != self._loaded_state_path:
            self._signature = sig
            self._loaded_state_path = state_path
            self._slots = [_FirecrawlKeySlot(api_key=k) for k in keys]
            self.active_index = 0
            self._job_affinity.clear()
            self._job_meta.clear()
            self._load_state()
        return self._slots

    def _refresh_cooldowns(self, now: float) -> bool:
        changed = False
        for slot in self._slots:
            if slot.cooldown_until > 0.0 and now >= slot.cooldown_until:
                slot.status = "active"
                slot.cooldown_until = 0.0
                slot.last_error = ""
                if slot.remaining_quota is not None and slot.remaining_quota <= 0:
                    slot.remaining_quota = None
                changed = True
        return changed

    def refresh_cooldowns(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        if self._refresh_cooldowns(ts):
            self.save_state()

    def add_notice(self, message: str) -> None:
        clean = message.strip()
        if clean and clean not in self._pending_notices:
            self._pending_notices.append(clean)

    def drain_notices(self) -> list[str]:
        if not self._pending_notices:
            return []
        drained = list(self._pending_notices)
        self._pending_notices.clear()
        return drained

    def available_indices(self, now: float | None = None) -> list[int]:
        slots = self.sync()
        if not slots:
            return []
        ts = time.time() if now is None else now
        if self._refresh_cooldowns(ts):
            self.save_state()
        n = len(slots)
        if self.active_index >= n:
            self.active_index = 0
        ordered = [(self.active_index + offset) % n for offset in range(n)]
        return [idx for idx in ordered if slots[idx].status == "active"]

    def all_indices_from_active(self) -> list[int]:
        slots = self.sync()
        n = len(slots)
        if n == 0:
            return []
        if self.active_index >= n:
            self.active_index = 0
        return [(self.active_index + offset) % n for offset in range(n)]

    def mark_status(
        self,
        index: int,
        status: Literal["active", "exhausted", "rate_limited", "invalid"],
        *,
        cooldown_sec: float = 0.0,
        error: str = "",
        now: float | None = None,
    ) -> None:
        if not (0 <= index < len(self._slots)):
            return
        ts = time.time() if now is None else now
        slot = self._slots[index]
        slot.status = status
        slot.cooldown_until = (ts + cooldown_sec) if cooldown_sec > 0 else 0.0
        slot.last_error = error
        prev_active = self.active_index
        if index == prev_active and status in {"exhausted", "invalid"}:
            self._advance_active_index(ts)
            if self.active_index != prev_active:
                self.add_notice(
                    f"Auto-switched Firecrawl key from slot {prev_active + 1} ({status}) to slot {self.active_index + 1}."
                )
        self.save_state()

    def _advance_active_index(self, now: float) -> None:
        n = len(self._slots)
        if n <= 1:
            return
        self._refresh_cooldowns(now)
        for offset in range(1, n):
            cand = (self.active_index + offset) % n
            if self._slots[cand].status == "active":
                self.active_index = cand
                return

    def note_success(self, index: int) -> None:
        if not (0 <= index < len(self._slots)):
            return
        slot = self._slots[index]
        changed = slot.status != "active" or slot.cooldown_until > 0.0 or bool(slot.last_error)
        slot.status = "active"
        slot.cooldown_until = 0.0
        slot.last_error = ""
        if 0 <= self.active_index < len(self._slots):
            active_status = self._slots[self.active_index].status
            if active_status in {"exhausted", "invalid"} and self.active_index != index:
                self.active_index = index
                changed = True
        if changed:
            self.save_state()

    def set_remaining_quota(
        self,
        index: int,
        remaining: int | float | None,
        *,
        now: float | None = None,
        exhausted_cooldown_sec: float | None = None,
    ) -> None:
        if not (0 <= index < len(self._slots)):
            return
        norm = _normalize_quota(remaining)
        if norm is None:
            return
        slot = self._slots[index]
        slot.remaining_quota = norm
        if norm <= 0:
            if slot.status == "active":
                cd = _firecrawl_exhausted_cooldown() if exhausted_cooldown_sec is None else exhausted_cooldown_sec
                self.mark_status(
                    index,
                    "exhausted",
                    cooldown_sec=cd,
                    error="remainingCredits=0",
                    now=now,
                )
            else:
                self.save_state()
            return
        if slot.status in {"exhausted", "invalid"}:
            self.note_success(index)
        else:
            self.save_state()

    def consume_quota(
        self,
        index: int,
        amount: int | float = 1,
        *,
        now: float | None = None,
    ) -> None:
        if not (0 <= index < len(self._slots)):
            return
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
            return
        slot = self._slots[index]
        if slot.remaining_quota is None:
            return
        new_rem = _normalize_quota(max(0, slot.remaining_quota - amount))
        slot.remaining_quota = new_rem
        if new_rem is not None and new_rem <= 0 and slot.status == "active":
            self.mark_status(
                index,
                "exhausted",
                cooldown_sec=_firecrawl_exhausted_cooldown(),
                error="Proactive switch: local remaining quota reached 0",
                now=now,
            )
            return
        self.save_state()

    def bind_job(self, kind: str, job_id: str, index: int | None, **meta: Any) -> None:
        if not job_id:
            return
        key = (kind, job_id)
        if index is not None:
            self._job_affinity[key] = index
            self._job_affinity.move_to_end(key)
            while len(self._job_affinity) > self.MAX_JOB_AFFINITY:
                evicted_key, _ = self._job_affinity.popitem(last=False)
                self._job_meta.pop(evicted_key, None)
        if meta:
            existing = self._job_meta.get(key) or {}
            existing.update(meta)
            self._job_meta[key] = existing

    def get_job_slot(self, kind: str, job_id: str) -> int | None:
        if not job_id:
            return None
        slots = self.sync()
        key = (kind, job_id)
        idx = self._job_affinity.get(key)
        if idx is None or not (0 <= idx < len(slots)):
            return None
        self._job_affinity.move_to_end(key)
        return idx

    def get_job_meta(self, kind: str, job_id: str) -> dict[str, Any]:
        if not job_id:
            return {}
        return dict(self._job_meta.get((kind, job_id)) or {})

    def unbind_job(self, kind: str, job_id: str) -> None:
        key = (kind, job_id)
        self._job_affinity.pop(key, None)
        self._job_meta.pop(key, None)

    def format_unavailable_error(self, now: float | None = None) -> str:
        ts = time.time() if now is None else now
        parts: list[str] = []
        for idx, slot in enumerate(self._slots):
            rem = max(0, int(slot.cooldown_until - ts)) if slot.cooldown_until > ts else 0
            detail = f"{slot.status} (cooldown {rem}s)" if rem > 0 else slot.status
            if slot.last_error:
                detail = f"{detail}: {slot.last_error}"
            parts.append(f"slot {idx + 1} ({_mask_api_key(slot.api_key)}): {detail}")
        return (
            f"All {len(self._slots)} Firecrawl API keys are unavailable or in cooldown: "
            + "; ".join(parts)
            + ". Call web_check_credit_usage to refresh account status or configure additional keys in FIRECRAWL_API_KEYS."
        )


@dataclass
class _BurstEntry:
    tool: str
    credits_used: int | float | None
    scope: str
    precision: str
    cached: bool
    job_id: str
    is_error: bool
    provider: str = ""
    routing_credits_saved: int | float = 0


class _FirecrawlBurstLedger:
    """In-memory idle-gap burst and daily accumulator so Gemini can copy exact server-counted credit totals."""

    def __init__(self) -> None:
        self._last_ts: float | None = None
        self._entries: list[_BurstEntry] = []
        self._seq: int = 0
        self._notices: list[str] = []
        self._daily_date: str = ""
        self._daily_credits: int | float = 0
        self._daily_job_credits: dict[str, int | float] = {}
        self._loaded_ledger_path: str = ""

    def reset(self) -> None:
        self._last_ts = None
        self._entries = []
        self._seq = 0
        self._notices = []
        self._daily_date = ""
        self._daily_credits = 0
        self._daily_job_credits.clear()
        self._loaded_ledger_path = ""

    def _ensure_daily_state(self) -> None:
        today = time.strftime("%Y-%m-%d")
        ledger_path = _firecrawl_usage_ledger_path()
        loaded_for_today = False
        if ledger_path and ledger_path != self._loaded_ledger_path:
            self._loaded_ledger_path = ledger_path
            try:
                p = Path(ledger_path)
                if p.exists():
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and raw.get("date") == today:
                        amt = raw.get("today_credits_used")
                        if isinstance(amt, (int, float)) and not isinstance(amt, bool) and amt >= 0:
                            self._daily_date = today
                            self._daily_credits = int(amt) if isinstance(amt, float) and amt.is_integer() else amt
                            self._daily_job_credits.clear()
                            raw_jobs = raw.get("job_credits")
                            if isinstance(raw_jobs, dict):
                                for jid, jval in raw_jobs.items():
                                    if (
                                        isinstance(jid, str)
                                        and jid
                                        and isinstance(jval, (int, float))
                                        and not isinstance(jval, bool)
                                        and jval >= 0
                                    ):
                                        self._daily_job_credits[jid] = (
                                            int(jval) if isinstance(jval, float) and jval.is_integer() else jval
                                        )
                            loaded_for_today = True
            except Exception:
                pass
        if self._daily_date != today and not loaded_for_today:
            self._daily_date = today
            self._daily_credits = 0
            self._daily_job_credits.clear()

    def _persist_daily_state(self) -> None:
        ledger_path = _firecrawl_usage_ledger_path()
        if not ledger_path:
            return
        try:
            p = Path(ledger_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            total_val = (
                int(self._daily_credits)
                if isinstance(self._daily_credits, float) and self._daily_credits.is_integer()
                else self._daily_credits
            )
            payload = {
                "date": self._daily_date,
                "today_credits_used": total_val,
                "job_credits": dict(self._daily_job_credits),
            }
            tmp_path = p.with_name(f".{p.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp_path.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp_path, p)
        except Exception:
            pass

    def add_daily_credits(self, amount: int | float, *, job_id: str = "", scope: str = "this_call") -> None:
        self._ensure_daily_state()
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
            return
        delta: int | float = amount
        if job_id and scope == "job_total":
            prev = self._daily_job_credits.get(job_id, 0)
            if amount <= prev:
                return
            delta = amount - prev
            self._daily_job_credits[job_id] = amount
        self._daily_credits += delta
        if isinstance(self._daily_credits, float) and self._daily_credits.is_integer():
            self._daily_credits = int(self._daily_credits)
        self._persist_daily_state()

    def get_today_credits(self) -> int | float:
        self._ensure_daily_state()
        if isinstance(self._daily_credits, float) and self._daily_credits.is_integer():
            return int(self._daily_credits)
        return self._daily_credits

    def record(
        self,
        *,
        tool: str,
        credits_used: int | float | None,
        scope: str,
        precision: str,
        cached: bool,
        job_id: str,
        is_error: bool,
        started_at: float | None = None,
        now: float | None = None,
        notices: list[str] | None = None,
        provider: str = "",
        routing_credits_saved: int | float = 0,
    ) -> dict[str, Any]:
        finish_ts = time.monotonic() if now is None else now
        gap_ts = started_at if started_at is not None else finish_ts
        if self._last_ts is not None and (gap_ts - self._last_ts) > _firecrawl_burst_gap_seconds():
            self._entries = []
            self._seq = 0
            self._notices = []
        self._last_ts = finish_ts if self._last_ts is None else max(self._last_ts, finish_ts)
        self._seq += 1

        for n in notices or []:
            clean_n = n.strip()
            if clean_n and clean_n not in self._notices:
                self._notices.append(clean_n)

        if (
            not cached
            and not is_error
            and isinstance(credits_used, (int, float))
            and not isinstance(credits_used, bool)
        ):
            self.add_daily_credits(credits_used, job_id=job_id, scope=scope)

        entry = _BurstEntry(
            tool=tool,
            credits_used=credits_used,
            scope=scope,
            precision=precision,
            cached=cached,
            job_id=job_id,
            is_error=is_error,
            provider=provider,
            routing_credits_saved=routing_credits_saved,
        )
        updated_existing = False
        if job_id and scope in {"job_total", "pending_finalization"}:
            for i, prev in enumerate(self._entries):
                if prev.job_id == job_id and prev.scope in {"job_total", "pending_finalization"}:
                    self._entries[i] = entry
                    updated_existing = True
                    break
        if not updated_existing:
            self._entries.append(entry)

        total: int | float = 0
        has_estimated = False
        has_pending_or_unknown = False
        buckets: OrderedDict[str, list[Any]] = OrderedDict()
        keenable_buckets: OrderedDict[str, int] = OrderedDict()
        keenable_calls = 0
        burst_cached_calls = 0
        burst_error_calls = 0
        burst_unbilled_calls = 0

        for e in self._entries:
            if e.precision == "estimated":
                has_estimated = True
            if e.precision in {"pending", "unknown"}:
                has_pending_or_unknown = True

            if e.precision == "routed_zero":
                keenable_buckets[e.tool] = keenable_buckets.get(e.tool, 0) + 1
                keenable_calls += 1
                continue
            if e.provider == "mixed" and not e.cached and not e.is_error:
                keenable_buckets[e.tool] = keenable_buckets.get(e.tool, 0) + 1
                keenable_calls += 1

            if e.cached:
                burst_cached_calls += 1
                continue
            if e.is_error:
                burst_error_calls += 1
                continue

            amt: int | float = 0
            if e.precision == "pending":
                label = f"{e.tool} [pending]"
                known = False
            elif e.precision == "unknown":
                label = f"{e.tool} [unknown]"
                known = False
            elif e.credits_used == 0:
                burst_unbilled_calls += 1
                continue
            else:
                label = e.tool
                known = e.credits_used is not None
                amt = e.credits_used if isinstance(e.credits_used, (int, float)) else 0

            if known:
                total += amt
            if label not in buckets:
                buckets[label] = [0, 0, known]
            buckets[label][0] += 1
            buckets[label][1] += amt

        parts: list[str] = []
        for label, (count, raw_subtotal, known) in buckets.items():
            subtotal_val: int | float = (
                int(raw_subtotal) if isinstance(raw_subtotal, float) and raw_subtotal.is_integer() else raw_subtotal
            )
            if known:
                if count > 1:
                    parts.append(f"{label} ×{count}: {subtotal_val}")
                else:
                    parts.append(f"{label}: {subtotal_val}")
            else:
                parts.append(f"{label} ×{count}" if count > 1 else label)

        if isinstance(total, float) and total.is_integer():
            total = int(total)

        summary: dict[str, Any] = {
            "burst_seq": self._seq,
            "burst_total_credits": total,
            "burst_estimated": has_estimated,
            "burst_pending_or_unknown": has_pending_or_unknown,
            "burst_breakdown": " + ".join(parts),
            "today_credits_used": self.get_today_credits(),
        }
        if burst_cached_calls > 0:
            summary["burst_cached_calls"] = burst_cached_calls
        if burst_error_calls > 0:
            summary["burst_error_calls"] = burst_error_calls
        if burst_unbilled_calls > 0:
            summary["burst_unbilled_calls"] = burst_unbilled_calls
        if keenable_calls > 0:
            keenable_parts = [f"{t} ×{cnt}" if cnt > 1 else f"{t}: 1" for t, cnt in keenable_buckets.items()]
            summary["keenable_calls"] = keenable_calls
            summary["keenable_breakdown"] = ", ".join(keenable_parts)
        if self._notices:
            summary["notices"] = list(self._notices)
        return summary
