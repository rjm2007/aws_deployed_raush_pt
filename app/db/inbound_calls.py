"""inbound_calls table. Never raises."""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.call_logs import (
    MISSING_ORDER,
    missing_transcript_filters,
    retry_drop_keys,
    without_keys,
)
from app.db.core import DBError, eq, is_null

T = "inbound_calls"

# Column added by migrations/009_call_transcripts.sql (retried without it when the DB lacks it).
NEW_INBOUND_KEYS = ("transcript",)
COLS_MISSING_TRANSCRIPT = "id,call_id,duration_seconds,started_at,ended_at,created_at"


def classify_error(e: DBError) -> str:
    """missing_table / schema_mismatch / write_failed — same text rules as the old REST code."""
    body_l = (e.body or e.message or "").lower()
    if e.code == "42703":   # pg backend: undefined column (its text also says "relation ... does not exist")
        return "schema_mismatch"
    if e.code in ("PGRST205", "42P01") or ("inbound_calls" in body_l and (
            "does not exist" in body_l or "relation" in body_l or "could not find the table" in body_l)):
        return "missing_table"
    if e.code in ("PGRST204", "42703") or ("inbound_calls" in body_l and (
            "column" in body_l or "constraint" in body_l or "invalid input syntax" in body_l)):
        return "schema_mismatch"
    return "write_failed"


async def upsert_inbound_call(data: dict) -> tuple[dict | None, str | None]:
    """Upsert by call_id. Returns (row_or_none, error_code_or_none).
    Only the given columns are set on conflict, so a later status upsert keeps a saved transcript."""
    try:
        rows = await core.insert(T, data, on_conflict="call_id")
        return (rows[0] if rows else None), None
    except DBError as e:
        retry = without_keys(data, retry_drop_keys(e, NEW_INBOUND_KEYS))
        if retry is None:
            code = classify_error(e)
            logger.error("[supabase] upsert_inbound_call failed (%s): %s", code, e)
            return None, code
        logger.warning("[supabase] upsert_inbound_call rejected the transcript (migration 009 missing or bad "
                       "text), retrying without it: %s", e)
    try:
        rows = await core.insert(T, retry, on_conflict="call_id")
        return (rows[0] if rows else None), None
    except DBError as e:
        code = classify_error(e)
        logger.error("[supabase] upsert_inbound_call failed (%s): %s", code, e)
        return None, code


async def fetch_by_call_id(call_id: str) -> dict | None:
    if not call_id:
        return None
    try:
        rows = await core.select(T, [eq("call_id", call_id)],
                                 "id,call_id,crm_status,caller_name,caller_number,appointment_id,location,notes,updated_at")
    except DBError as e:
        logger.error("[supabase] fetch_inbound_call_by_call_id failed: %s", e)
        return None
    return rows[0] if rows else None


async def update_by_id(row_id: str, data: dict) -> bool:
    if not row_id:
        return False
    try:
        await core.update(T, [eq("id", row_id)], data)
        return True
    except DBError as e:
        logger.error("[supabase] update_inbound_call_by_id failed: %s", e)
        return False


async def fetch_latest_complete_by_caller(caller_number: str) -> dict | None:
    if not caller_number:
        return None
    try:
        rows = await core.select(
            T, [eq("caller_number", caller_number), eq("crm_status", "complete")],
            "id,call_id,crm_status,caller_name,caller_number,appointment_id,route,location,notes,created_at",
            order="created_at.desc", limit=1)
    except DBError as e:
        logger.error("[supabase] fetch_latest_inbound_by_caller_number failed: %s", e)
        return None
    return rows[0] if rows else None


async def fetch_missing_transcripts(limit: int, since_iso: str | None = None,
                                    before: tuple[str, str] | None = None) -> list[dict]:
    """Newest inbound calls with no transcript yet (backfill candidates), one page; `before` = last row's
    (created_at, id) for the next page. [] on error."""
    filters = [is_null("transcript"), *missing_transcript_filters(since_iso, before)]
    try:
        return await core.select(T, filters, COLS_MISSING_TRANSCRIPT, order=MISSING_ORDER, limit=limit)
    except DBError as e:
        logger.error("[db] inbound_calls fetch_missing_transcripts failed: %s", e)
        return []


async def fill_transcript(row_id: str, data: dict) -> bool:
    """Set transcript (+ times) on one row, only while its transcript is still NULL (idempotent).
    True only when exactly one row changed."""
    if not row_id or not data:
        return False
    try:
        rows = await core.update(T, [eq("id", row_id), is_null("transcript")], data)
    except DBError as e:
        logger.error("[db] inbound_calls fill_transcript failed id=%s: %s", row_id, e)
        return False
    return len(rows) == 1
