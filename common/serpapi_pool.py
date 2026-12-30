"""SerpApi API key failover pool.

Mirrors `common/firecrawl_pool.py` to separate stateful key-pool rotation,
cooldown tracking, and error classification from MCP tool handlers in
`servers/travel_serpapi.py`.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Literal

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


def _serpapi_exhausted_cooldown() -> int:
    try:
        return max(1, int(os.getenv("SERPAPI_EXHAUSTED_COOLDOWN_SECONDS", "3600")))
    except ValueError:
        return 3600


def _serpapi_ratelimit_cooldown() -> int:
    try:
        return max(1, int(os.getenv("SERPAPI_RATELIMIT_COOLDOWN_SECONDS", "60")))
    except ValueError:
        return 60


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


class _SerpApiKeyPool:
    """Sticky failover pool for SerpApi API keys with cooldown tracking."""

    def __init__(self) -> None:
        self._signature: tuple[str, ...] = ()
        self._slots: list[_SerpApiKeySlot] = []
        self.active_index: int = 0
        self._pending_notices: list[str] = []

    def reset(self) -> None:
        self._signature = ()
        self._slots = []
        self.active_index = 0
        self._pending_notices.clear()

    def sync(self) -> list[_SerpApiKeySlot]:
        keys = _parse_serpapi_api_keys()
        sig = tuple(keys)
        if sig != self._signature:
            self._signature = sig
            self._slots = [_SerpApiKeySlot(api_key=k) for k in keys]
            self.active_index = 0
        return self._slots

    def _refresh_cooldowns(self, now: float) -> None:
        for slot in self._slots:
            if slot.cooldown_until > 0.0 and now >= slot.cooldown_until:
                slot.status = "active"
                slot.cooldown_until = 0.0
                slot.last_error = ""

    def refresh_cooldowns(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        self._refresh_cooldowns(ts)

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
        ts = time.monotonic() if now is None else now
        self._refresh_cooldowns(ts)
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
        ts = time.monotonic() if now is None else now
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
        slot.status = "active"
        slot.cooldown_until = 0.0
        slot.last_error = ""
        if 0 <= self.active_index < len(self._slots):
            active_status = self._slots[self.active_index].status
            if active_status in {"exhausted", "invalid"}:
                self.active_index = index

    def format_unavailable_error(self, now: float | None = None) -> str:
        ts = time.monotonic() if now is None else now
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
