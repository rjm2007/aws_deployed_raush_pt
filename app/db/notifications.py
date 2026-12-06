"""notification_log table. Never raises."""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.core import DBError, eq, in_

T = "notification_log"


async def insert(data: dict) -> dict | None:
    try:
        rows = await core.insert(T, data)
        return rows[0] if rows else None
    except DBError as e:
        logger.error("[supabase] insert_notification_log failed: %s", e)
        return None


async def sent_exists(appointment_id: str, notification_type: str) -> bool:
    try:
        return bool(await core.select(T, [eq("appointment_id", appointment_id), eq("notification_type", notification_type),
                                          eq("channel", "sms"), eq("status", "sent")], "id", limit=1))
    except DBError as e:
        logger.error("[sms] dedupe check failed appt_id=%s type=%s: %s", appointment_id, notification_type, e)
        return False


async def lead_ids_already_sent(lead_ids: list[str], notification_type: str) -> set[str] | None:
    """Lead IDs that already have a SENT sms of this type (one query). None = DB error (caller skips the batch)."""
    ids = [i for i in dict.fromkeys(lead_ids) if i]
    if not ids:
        return set()
    try:
        rows = await core.select(T, [in_("lead_id", ids), eq("notification_type", notification_type),
                                     eq("channel", "sms"), eq("status", "sent")], "lead_id", timeout=30.0)
    except DBError as e:
        logger.warning("intro dedupe check failed: %s", e)
        return None
    return {str(r.get("lead_id")) for r in rows}


async def queued_exists(vapi_call_id: str, appointment_id: str, notification_type: str) -> bool:
    """A notification row for this call + appointment + type already exists (any status). Errors -> False."""
    try:
        return bool(await core.select(T, [eq("vapi_call_id", vapi_call_id), eq("appointment_id", appointment_id),
                                          eq("notification_type", notification_type), eq("channel", "sms")],
                                      "id", limit=1))
    except DBError as e:
        logger.error("sms queue check failed: %s", e)
        return False


async def patch(row_id: str, data: dict, only_status: str | None = None) -> list[dict]:
    """PATCH one row; with only_status the update only applies if the row still has that status."""
    flt = [eq("id", row_id)] + ([eq("status", only_status)] if only_status else [])
    try:
        return await core.update(T, flt, data)
    except DBError as e:
        logger.error("[sms] notification_log patch failed row=%s: %s", row_id, e)
        return []


async def claim_pending_for_call(vapi_call_id: str) -> list[dict]:
    """Atomically move this call's pending sms rows to 'processing'; returns them oldest first."""
    try:
        rows = await core.update(T, [eq("vapi_call_id", vapi_call_id), eq("status", "pending"), eq("channel", "sms")],
                                 {"status": "processing"})
    except DBError as e:
        logger.error("[sms] claim pending failed call=%s: %s", vapi_call_id, e)
        return []
    return sorted(rows, key=lambda x: x.get("created_at") or "")


async def fetch_pending_sms(limit: int = 500) -> list[dict] | None:
    try:
        return await core.select(T, [eq("status", "pending"), eq("channel", "sms")], "vapi_call_id,created_at",
                                 order="created_at.asc", limit=limit)
    except DBError as e:
        logger.error("stale pending fetch failed: %s", e)
        return None
