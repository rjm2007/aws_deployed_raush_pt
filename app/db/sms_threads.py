"""sms_threads table (migrations/011_sms_agent.sql): one row per texting phone (E.164).

Never raises: reads return None/[], writes return False/None. Before 011 is applied every call returns
None/False/[] (the missing table is logged at most once per 10 minutes), so the webhook only stores messages.

Debounce fields: pending_seq (bumped on every inbound text), pending_since (first unanswered text),
pending_reply_at (when the worker should answer), processing_until (worker lease), replied_upto
(created_at of the newest inbound already answered).
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from app.core.logger import logger
from app.db import core
from app.db.core import DBError, eq, is_null, lt, lte, not_null, or_
from app.utils.keyed_lock import KeyedLocks
from app.utils.log_safe import mask_phone

T = "sms_threads"
MISSING_CODES = ("42P01", "PGRST205", "PGRST204", "42703")
_LOG_EVERY = 600.0
_missing_logged_at: list[float] = [0.0]

_META_LOCKS = KeyedLocks()


@asynccontextmanager
async def meta_lock(phone: str):
    """Short in-process per-phone lock for the webhook's store + touch_inbound (one uvicorn worker)."""
    async with _META_LOCKS.hold(phone):
        yield


def _log(what: str, phone: str | None, e: DBError) -> None:
    if e.code in MISSING_CODES or e.status == 404:
        now = time.monotonic()
        if now - _missing_logged_at[0] > _LOG_EVERY or not _missing_logged_at[0]:
            _missing_logged_at[0] = now
            logger.warning("[sms] sms_threads not available (migration 011 not applied?): %s", e.code)
        return
    logger.warning("[sms] sms_threads %s failed phone=%s: %s", what, mask_phone(phone), e)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


async def get(phone: str) -> dict | None:
    try:
        rows = await core.select(T, [eq("phone", phone)], limit=1)
    except DBError as e:
        _log("get", phone, e)
        return None
    return rows[0] if rows else None


async def _upsert(phone: str, data: dict, what: str) -> dict | None:
    try:
        rows = await core.insert(T, {"phone": phone, **data}, on_conflict="phone")
    except DBError as e:
        _log(what, phone, e)
        return None
    return rows[0] if rows else {"phone": phone, **data}


async def touch_inbound(phone: str, lead_id: str | None, now_iso: str, debounce_s: int, max_s: int) -> dict | None:
    """A new inbound text arrived: pending_seq += 1, pending_since set if empty,
    pending_reply_at = min(pending_since + max_s, now + debounce_s), last_inbound_at = now.
    Read-modify-write: the caller holds meta_lock(phone). Returns the thread row or None (table missing / error)."""
    try:
        rows = await core.select(T, [eq("phone", phone)], limit=1)
    except DBError as e:
        _log("touch_inbound", phone, e)
        return None
    cur = rows[0] if rows else {}
    now = _parse(now_iso) or datetime.now(timezone.utc)
    since = _parse(cur.get("pending_since")) if cur.get("pending_reply_at") else None
    since = since or now
    due = min(since + timedelta(seconds=max_s), now + timedelta(seconds=debounce_s))
    data = {"pending_seq": int(cur.get("pending_seq") or 0) + 1, "pending_since": since.isoformat(),
            "pending_reply_at": due.isoformat(), "last_inbound_at": now.isoformat()}
    if lead_id and not cur.get("lead_id"):
        data["lead_id"] = lead_id
    return await _upsert(phone, data, "touch_inbound")


async def claim(phone: str, seq: int, lease_until_iso: str, now_iso: str | None = None) -> bool:
    """Take the worker lease: only if pending_seq is still `seq` and no live lease. False = someone else / changed."""
    now_iso = now_iso or _now_iso()
    try:
        rows = await core.update(T, [eq("phone", phone), eq("pending_seq", int(seq)),
                                     or_(is_null("processing_until"), lt("processing_until", now_iso))],
                                 {"processing_until": lease_until_iso})
        return len(rows) == 1
    except DBError as e:
        _log("claim", phone, e)
        return False


async def finish(phone: str, seq: int, replied_upto_iso: str | None, *, clear_pending: bool,
                 held_reason: str | None = None) -> bool:
    """End a worker run: release the lease, move replied_upto forward (when given).
    clear_pending=True clears pending_* only if no newer text arrived (pending_seq still == seq);
    otherwise the newer text stays pending and is answered by the next run."""
    base: dict = {"processing_until": None, "held_reason": held_reason}
    if replied_upto_iso:
        base["replied_upto"] = replied_upto_iso
    try:
        if clear_pending:
            rows = await core.update(T, [eq("phone", phone), eq("pending_seq", int(seq))],
                                     {**base, "pending_since": None, "pending_reply_at": None})
            if rows:
                return True
        await core.update(T, [eq("phone", phone)], base, returning=False)
        return True
    except DBError as e:
        _log("finish", phone, e)
        return False


async def defer(phone: str, until_iso: str, held_reason: str) -> bool:
    """Keep the texts pending but answer at until_iso (quiet hours). Releases the lease."""
    try:
        await core.update(T, [eq("phone", phone)], {"pending_reply_at": until_iso, "held_reason": held_reason,
                                                    "processing_until": None}, returning=False)
        return True
    except DBError as e:
        _log("defer", phone, e)
        return False


async def fetch_due(now_iso: str, limit: int = 50) -> list[dict]:
    """Threads whose reply is due (restart recovery + 08:00 quiet-hours release), oldest first."""
    try:
        return await core.select(T, [not_null("pending_reply_at"), lte("pending_reply_at", now_iso)],
                                 "phone,pending_reply_at,pending_seq", order="pending_reply_at.asc", limit=limit)
    except DBError as e:
        _log("fetch_due", None, e)
        return []


async def set_lead(phone: str, lead_id: str) -> bool:
    return await _upsert(phone, {"lead_id": lead_id}, "set_lead") is not None


async def set_opt_out(phone: str, opted_out: bool) -> bool:
    data = {"opted_out": bool(opted_out), "opted_out_at": _now_iso() if opted_out else None}
    return await _upsert(phone, data, "set_opt_out") is not None


async def set_needs_staff(phone: str, reason: str | None) -> bool:
    """reason=None clears the flag."""
    data = {"needs_staff": bool(reason), "needs_staff_reason": (reason or None),
            "needs_staff_at": _now_iso() if reason else None}
    return await _upsert(phone, data, "set_needs_staff") is not None


async def save_summary(phone: str, summary: str, upto_iso: str) -> bool:
    return await _upsert(phone, {"summary": summary, "summary_upto": upto_iso}, "save_summary") is not None
