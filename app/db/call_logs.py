"""call_logs table. Never raises."""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.core import DBError, and_, eq, gte, is_null, lt, not_null, or_

T = "call_logs"

# Columns added by migrations/009_call_transcripts.sql. If a DB does not have them yet
# (e.g. the Supabase rollback copy), writes are retried once without them so call logging never stops.
NEW_CALL_LOG_KEYS = ("transcript", "started_at", "ended_at")
# pg undefined_column / PostgREST unknown column / pg datatype_mismatch (pg column-type cache read before
# 009 was applied: the new jsonb column is cast as text until the process restarts)
SCHEMA_LAG_CODES = ("42703", "PGRST204", "42804")
# pg untranslatable_character: a transcript the DB cannot store as jsonb (e.g. a NUL char). The row is
# still saved, just without the transcript.
BAD_TRANSCRIPT_CODES = ("22P05",)

COLS_MISSING_TRANSCRIPT = "id,vapi_call_id,duration_seconds,started_at,ended_at,created_at"
# Backfill page order; `before` is the (created_at, id) of the last row of the previous page.
MISSING_ORDER = "created_at.desc,id.desc"


def missing_transcript_filters(since_iso: str | None, before: tuple[str, str] | None) -> list:
    """Shared paging filters: created_at >= since_iso, and rows strictly after the `before` cursor."""
    filters = []
    if since_iso:
        filters.append(gte("created_at", since_iso))
    if before:
        created_at, row_id = before
        filters.append(or_(lt("created_at", created_at), and_(eq("created_at", created_at), lt("id", row_id))))
    return filters


def retry_drop_keys(e: DBError, new_keys: tuple[str, ...]) -> tuple[str, ...]:
    """Keys to drop for the one retry after a failed write: all new keys on schema lag, the transcript
    when its text was rejected, none (= no retry) for any other error."""
    if e.code in SCHEMA_LAG_CODES:
        return new_keys
    if e.code in BAD_TRANSCRIPT_CODES:
        return ("transcript",)
    return ()


def without_keys(data: dict, keys: tuple[str, ...]) -> dict | None:
    """data minus `keys`, or None when it had none of them (nothing to retry)."""
    if not any(k in data for k in keys):
        return None
    return {k: v for k, v in data.items() if k not in keys}


async def insert_call_log(data: dict, rid: str = "?") -> dict | None:
    try:
        rows = await core.insert(T, data)
        return rows[0] if rows else {}
    except DBError as e:
        retry = without_keys(data, retry_drop_keys(e, NEW_CALL_LOG_KEYS))
        if retry is None:
            logger.error("[%s] call_log INSERT failed: %s", rid, e)
            return None
        logger.warning("[%s] call_log INSERT rejected the transcript fields (migration 009 missing or bad text), "
                       "retrying without them: %s", rid, e)
    try:
        rows = await core.insert(T, retry)
        return rows[0] if rows else {}
    except DBError as e:
        logger.error("[%s] call_log INSERT failed: %s", rid, e)
        return None


async def fetch_missing_transcripts(limit: int, since_iso: str | None = None,
                                    before: tuple[str, str] | None = None) -> list[dict]:
    """Newest call_logs with a Vapi id and no transcript yet (backfill candidates), one page. Pass the last
    row's (created_at, id) as `before` for the next page. [] on error."""
    filters = [is_null("transcript"), not_null("vapi_call_id"), *missing_transcript_filters(since_iso, before)]
    try:
        return await core.select(T, filters, COLS_MISSING_TRANSCRIPT, order=MISSING_ORDER, limit=limit)
    except DBError as e:
        logger.error("[db] call_logs fetch_missing_transcripts failed: %s", e)
        return []


async def fill_transcript(row_id: str, data: dict) -> bool:
    """Set transcript (+ times) on one row, only while its transcript is still NULL (idempotent).
    True only when exactly one row changed."""
    if not row_id or not data:
        return False
    try:
        rows = await core.update(T, [eq("id", row_id), is_null("transcript")], data)
    except DBError as e:
        logger.error("[db] call_logs fill_transcript failed id=%s: %s", row_id, e)
        return False
    return len(rows) == 1


async def fetch_recent_for_lead(lead_id: str, limit: int = 3) -> list[dict]:
    """Newest call_logs for one lead (SMS agent context), newest first:
    [{created_at, outcome, summary (= notes), ended_reason (= call_status)}]. [] on error."""
    if not lead_id:
        return []
    try:
        rows = await core.select(T, [eq("lead_id", lead_id)], "created_at,outcome,notes,call_status",
                                 order="created_at.desc", limit=limit)
    except DBError as e:
        logger.warning("[db] call_logs fetch_recent_for_lead failed lead=%s: %s", lead_id, e)
        return []
    return [{"created_at": r.get("created_at"), "outcome": r.get("outcome"), "summary": r.get("notes"),
             "ended_reason": r.get("call_status")} for r in rows]
