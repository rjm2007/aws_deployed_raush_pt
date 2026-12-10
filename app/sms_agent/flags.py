"""Staff-flag helpers shared by the pipeline and the agent tools (R10).

`leads.metadata.sms_needs_staff.reason` is ONE text slot. Before round 3 every new
flag overwrote the old one, so a night "possible emergency" flag was lost when
the 08:00 run flagged "wants a callback". `merge_staff_reason` appends instead.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar

from app.utils.keyed_lock import KeyedLocks

SEP = " | "
_FLAG_LOCKS = KeyedLocks()
_HELD: ContextVar[frozenset] = ContextVar("sms_flag_locks_held", default=frozenset())


@asynccontextmanager
async def flag_lock(phone: str):
    """S06: one writer at a time per phone for the needs-staff read-merge-write (lead metadata + sms_threads), so
    two flags at the same moment (night emergency + bare CANCEL) both survive. Re-entrant inside one task (a
    holder may call another flag helper). In-process only: the API runs ONE uvicorn worker (like the other locks)."""
    key = "".join(ch for ch in str(phone or "") if ch.isdigit())[-10:] or str(phone)
    if key in _HELD.get():
        yield
        return
    async with _FLAG_LOCKS.hold(key):
        tok = _HELD.set(_HELD.get() | {key})
        try:
            yield
        finally:
            _HELD.reset(tok)
MAX_LEN = 500


def _is_emergency(reason: str) -> bool:
    return "emergency" in (reason or "").lower()


def merge_staff_reason(old: str | None, new: str) -> str:
    """Merge a new staff-flag reason into the existing one.

    - reasons joined with " | ", duplicates (case-insensitive) dropped
    - any reason containing "emergency" is kept first (never pushed out)
    - result capped at ~500 chars: oldest non-emergency reasons are dropped first
    """
    parts: list[str] = []
    seen: set[str] = set()
    for chunk in [*(old or "").split(SEP), *(new or "").split(SEP)]:
        c = chunk.strip()
        if not c or c.lower() in seen:
            continue
        seen.add(c.lower())
        parts.append(c)
    emerg = [p for p in parts if _is_emergency(p)]
    other = [p for p in parts if not _is_emergency(p)]
    ordered = emerg + other
    # drop oldest non-emergency reasons until it fits; newest reason kept if possible
    while len(SEP.join(ordered)) > MAX_LEN and len(other) > 1:
        other.pop(0)
        ordered = emerg + other
    out = SEP.join(ordered)
    if len(out) > MAX_LEN:
        out = out[: MAX_LEN - 3].rstrip() + "..."
    return out
