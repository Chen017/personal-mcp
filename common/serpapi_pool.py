"""SerpApi API key failover pool.

Mirrors `common/firecrawl_pool.py` to separate stateful key-pool rotation,
cooldown tracking, and error classification from MCP tool handlers in
`servers/travel_serpapi.py`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

_API_KEY_PARAM_RE = re.compile(r"(api_key=)[^&\s\"']+", re.IGNORECASE)

_INVALID_KEY_PATTERNS = (
    "invalid api key",
    "api key is required",
    "your api key should be here",
    "account is suspended",
    "account has been suspended",
)

_EXHAUSTED_PATTERNS = (
    "run out of searches",
    "out of searches",
    "no searches left",
    "monthly limit",
    "insufficient credits",
    "plan limit",
)

_RATELIMIT_PATTERNS = (
    "rate limit",
    "too many requests",
)

_VALID_SLOT_STATUSES = {"active", "exhausted", "rate_limited", "invalid"}


def _serpapi_exhausted_cooldown() -> int:
    try:
        return max(1, int(os.getenv("SERPAPI_EXHAUSTED_COOLDOWN_SECONDS", "86400")))
    except ValueError:
        return 86400


def _serpapi_ratelimit_cooldown() -> int:
    try:
        return max(1, int(os.getenv("SERPAPI_RATELIMIT_COOLDOWN_SECONDS", "60")))
    except ValueError:
        return 60


def _serpapi_pool_state_path() -> str:
    raw = os.getenv("SERPAPI_POOL_STATE_PATH")
    if raw is not None:
        cleaned = raw.strip()
        if cleaned.lower() in {"", "0", "false", "none", "off"}:
            return ""
        return cleaned
    if "PYTEST_CURRENT_TEST" in os.environ:
        return ""
    return "data/serpapi_pool_state.json"


def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:24]


def _normalize_quota(val: int | float | None) -> int | float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return int(val) if isinstance(val, float) and val.is_integer() else val


def _is_placeholder_key(val: str) -> bool:
    cleaned = val.strip()
    return not cleaned or cleaned.startswith("replace_with_") or "xxxx" in cleaned.lower()


def _parse_serpapi_api_keys() -> list[str]:
    """Parse ordered, deduplicated SerpApi API keys from SERPAPI_API_KEYS and SERPAPI_API_KEY."""
    keys: list[str] = []
    seen: set[str] = set()

    raw_multi = os.getenv("SERPAPI_API_KEYS", "")
    if raw_multi.strip():
        for token in re.split(r"[\s,;]+", raw_multi):
            cleaned = token.strip()
            if not _is_placeholder_key(cleaned) and cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)

    single = os.getenv("SERPAPI_API_KEY", "").strip()
    if not _is_placeholder_key(single) and single not in seen:
        seen.add(single)
        keys.append(single)

    return keys


def _mask_api_key(api_key: str) -> str:
    if len(api_key) <= 4:
        return "***"
    if len(api_key) <= 10:
        return f"{api_key[:2]}...{api_key[-2:]}"
    return f"{api_key[:6]}...{api_key[-4:]}"


def _redact_serpapi_secrets(text: str, keys: list[str] | None = None) -> str:
    redacted = _API_KEY_PARAM_RE.sub(r"\1***", text)
    if keys:
        for key in keys:
            if key and key in redacted:
                redacted = redacted.replace(key, _mask_api_key(key))
    return redacted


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


def _classify_serpapi_error_text(msg: str) -> Literal["invalid", "exhausted", "rate_limited"] | None:
    low = (msg or "").lower()
    if not low:
        return None
    if any(pat in low for pat in _INVALID_KEY_PATTERNS):
        return "invalid"
    if any(pat in low for pat in _EXHAUSTED_PATTERNS):
        return "exhausted"
    if any(pat in low for pat in _RATELIMIT_PATTERNS):
        return "rate_limited"
    return None


def _classify_serpapi_http_status(
    status_code: int,
    detail: str = "",
) -> Literal["invalid", "exhausted", "rate_limited"] | None:
    text_class = _classify_serpapi_error_text(detail)
    if status_code == 401:
        return "invalid"
    if status_code == 402:
        return "exhausted"
    if status_code == 403:
        if text_class == "exhausted":
            return "exhausted"
        return "invalid"
    if status_code == 429:
        if text_class == "exhausted":
            return "exhausted"
        return "rate_limited"
    return None


@dataclass
class _SerpApiKeySlot:
    api_key: str
    status: Literal["active", "exhausted", "rate_limited", "invalid"] = "active"
    cooldown_until: float = 0.0
    last_error: str = ""
    remaining_quota: int | float | None = None


class _SerpApiKeyPool:
    """Sticky failover pool for SerpApi API keys with cooldown tracking, disk persistence, and proactive quota switch."""

    def __init__(self) -> None:
        self._signature: tuple[str, ...] = ()
        self._loaded_state_path: str = ""
        self._slots: list[_SerpApiKeySlot] = []
        self.active_index: int = 0
        self._pending_notices: list[str] = []

    def reset(self) -> None:
        self._signature = ()
        self._loaded_state_path = ""
        self._slots = []
        self.active_index = 0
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
        state_path = self._loaded_state_path or _serpapi_pool_state_path()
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

    def sync(self) -> list[_SerpApiKeySlot]:
        keys = _parse_serpapi_api_keys()
        sig = tuple(keys)
        state_path = _serpapi_pool_state_path()
        if sig != self._signature or state_path != self._loaded_state_path:
            self._signature = sig
            self._loaded_state_path = state_path
            self._slots = [_SerpApiKeySlot(api_key=k) for k in keys]
            self.active_index = 0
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
        slot.last_error = _redact_serpapi_secrets(error, [s.api_key for s in self._slots])
        prev_active = self.active_index
        if index == prev_active and status in {"exhausted", "invalid"}:
            self._advance_active_index(ts)
            if self.active_index != prev_active:
                self.add_notice(
                    f"Auto-switched SerpApi key from slot {prev_active + 1} ({status}) to slot {self.active_index + 1}."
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
                cd = _serpapi_exhausted_cooldown() if exhausted_cooldown_sec is None else exhausted_cooldown_sec
                self.mark_status(
                    index,
                    "exhausted",
                    cooldown_sec=cd,
                    error="total_searches_left=0",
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
                cooldown_sec=_serpapi_exhausted_cooldown(),
                error="Proactive switch: local remaining quota reached 0",
                now=now,
            )
            return
        self.save_state()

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
            f"All {len(self._slots)} SerpApi API keys are unavailable or in cooldown: "
            + "; ".join(parts)
            + ". Call serpapi_check_account to refresh account status or configure additional keys in SERPAPI_API_KEYS."
        )
