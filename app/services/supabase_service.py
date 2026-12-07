"""
Supabase helpers used by the API (names kept for existing call sites).
All database access goes through app/db (REST today, Postgres later) — see app/db/INTERFACE.md.
"""

from datetime import datetime, timezone

from app.core.config import SUPABASE_PRACTICE_ID
from app.core.logger import logger
from app.db import appointments as db_appointments
from app.db import call_logs as db_call_logs
from app.db import callbacks as db_callbacks
from app.db import inbound_calls as db_inbound
from app.db import leads as db_leads
from app.db import notifications as db_notifications


def _normalize_phone_digits(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) < 10:
        return None
    if len(digits) > 15:
        return None
    return digits


def _normalize_person_name_key(raw: str | None) -> str:
    """Strict name normalization only (no fuzzy)."""
    if not raw:
        return ""
    return " ".join(str(raw).strip().lower().split())


def inbound_lookup_first_name_key(raw: str | None) -> str:
    """First whitespace-separated token, lowercased (inbound lookup name matching)."""
    if not raw:
        return ""
    parts = str(raw).strip().split()
    if not parts:
        return ""
    return parts[0].strip().lower()


def _sb_row_time_hm(raw) -> tuple[int, int] | None:
    if raw is None:
        return None
    ts = str(raw).strip()
    if not ts:
        return None
    seg = ts.split(":")
    if len(seg) < 2:
        return None
    try:
        return int(seg[0]), int(seg[1])
    except ValueError:
        return None


async def supabase_insert_appointment(data: dict) -> dict | None:
    """Insert a row into the appointments table. Returns inserted row or None."""
    return await db_appointments.insert_appointment(data)


async def supabase_update_lead(lead_id: str, data: dict) -> bool:
    """Update a leads row by id. Returns True on success."""
    return await db_leads.update_lead(lead_id, data)


async def supabase_update_appointment(appt_id: str, data: dict) -> bool:
    """Update an appointments row by id. Returns True on success."""
    return await db_appointments.update_appointment(appt_id, data)


async def supabase_fetch_appointments_by_patient_date_time(
    patient_name: str,
    appointment_date: str,
    time_hour: int,
    time_minute: int,
) -> list[dict]:
    """
    Fetch appointments on a single calendar day, then keep rows where the patient's FIRST name
    matches (case-insensitive first token only) AND clock time matches.
    """
    if not patient_name or not appointment_date:
        return []
    first_key = inbound_lookup_first_name_key(patient_name)
    if not first_key:
        return []

    rows = await db_appointments.fetch_practice_day(appointment_date)

    out: list[dict] = []
    for row in rows:
        row_first = inbound_lookup_first_name_key(row.get("patient_name") or "")
        if row_first != first_key:
            continue
        hm = _sb_row_time_hm(row.get("appointment_time"))
        if not hm or hm[0] != time_hour or hm[1] != time_minute:
            continue
        out.append(row)
    return out


async def supabase_upsert_inbound_call(data: dict) -> tuple[dict | None, str | None]:
    """
    Upsert inbound_calls by call_id.
    Returns (row_or_none, error_code_or_none).

        error_code values:
            - missing_table: inbound_calls relation is not present
            - schema_mismatch: inbound_calls table exists but missing expected columns/constraints
            - write_failed: any other Supabase write failure
    """
    payload = dict(data)
    payload.setdefault("practice_id", SUPABASE_PRACTICE_ID)
    payload.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
    return await db_inbound.upsert_inbound_call(payload)


async def supabase_fetch_inbound_call_by_call_id(call_id: str) -> dict | None:
    """Fetch one inbound_calls row by call_id."""
    return await db_inbound.fetch_by_call_id(call_id)


async def supabase_update_inbound_call_by_id(row_id: str, data: dict) -> bool:
    """PATCH an inbound_calls row by its primary key id. Returns True on success."""
    return await db_inbound.update_by_id(row_id, data)


async def supabase_fetch_latest_inbound_by_caller_number(caller_number: str) -> dict | None:
    """
    Return the most recent complete inbound_calls row for a given caller_number.
    Used to detect a returning caller who wants to reschedule a previously booked appointment.
    """
    caller_number = _normalize_phone_digits(caller_number) or caller_number
    return await db_inbound.fetch_latest_complete_by_caller(caller_number)


# Valid call_logs outcome values (CHECK constraint in Supabase)
_CALL_LOG_OUTCOME_MAP = {
    "booked":                    "booked",
    "not_interested":            "not_interested",
    "callback_scheduled":        "callback_requested",
    "callback_requested":        "callback_requested",
    "no_answer":                 "no_answer",
    "rescheduled":               "rescheduled",
    "cancelled":                 "cancelled",
    "confirmed":                 "confirmed",
    "voicemail":                 "voicemail",
    "manual":                    "info_given",
    "scraped":                   "info_given",
    "customer-ended-call":       "info_given",
    "customer-did-not-answer":   "no_answer",
    "assistant-ended-call":      "info_given",
    "in_progress":               "info_given",
    "new":                       "info_given",
}


async def _insert_call_log(
    rid: str,
    lead_id: str,
    vapi_call_id: str | None,
    call_status: str | None,
    duration_seconds: int | None,
    call_type: str | None,
    call_direction: str = "outbound",
    outcome: str | None = None,
    notes: str | None = None,
    appointment_id: str | None = None,
    structured_output: dict | None = None,
    transcript: list[dict] | None = None,
    started_at: str | None = None,
    ended_at: str | None = None,
) -> bool:
    """Insert a row into call_logs. Returns True on success.
    Optional columns (structured_output, transcript, started_at, ended_at) are sent only when set,
    so a call without them writes the same payload as before migration 009."""
    if outcome:
        outcome = _CALL_LOG_OUTCOME_MAP.get(outcome, "info_given")

    data = {
        "lead_id":          lead_id,
        "vapi_call_id":     vapi_call_id,
        "call_status":      call_status,
        "duration_seconds": duration_seconds,
        "call_type":        call_type,
        "call_direction":   call_direction,
        "outcome":          outcome,
        "notes":            notes,
        "practice_id":      SUPABASE_PRACTICE_ID,
    }
    if appointment_id:
        data["appointment_id"] = appointment_id
    if structured_output:
        data["structured_output"] = structured_output
    if transcript:
        data["transcript"] = transcript
    if started_at:
        data["started_at"] = started_at
    if ended_at:
        data["ended_at"] = ended_at

    row = await db_call_logs.insert_call_log(data, rid)
    if row is None:
        return False
    logger.info("[%s] call_log INSERT success id=%s vapi=%s", rid, row.get("id", "?"), vapi_call_id)
    return True


async def supabase_insert_scheduled_callback(data: dict) -> dict | None:
    """Insert a row into scheduled_callbacks. Returns inserted row or None."""
    data.setdefault("practice_id", SUPABASE_PRACTICE_ID)
    return await db_callbacks.insert_scheduled_callback(data)


async def supabase_insert_notification_log(data: dict) -> dict | None:
    """Insert a row into notification_log. Returns inserted row or None."""
    data.setdefault("practice_id", SUPABASE_PRACTICE_ID)
    return await db_notifications.insert(data)
