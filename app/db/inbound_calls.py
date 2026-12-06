"""inbound_calls table. Never raises."""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.core import DBError, eq

T = "inbound_calls"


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
    """Upsert by call_id. Returns (row_or_none, error_code_or_none)."""
    try:
        rows = await core.insert(T, data, on_conflict="call_id")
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
