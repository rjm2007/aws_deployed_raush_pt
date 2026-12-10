"""appointments table. Never raises: reads return None/[]/{}, writes return None/False (logged, no PII)."""

from __future__ import annotations

from app.core.config import SUPABASE_PRACTICE_ID
from app.core.logger import logger
from app.db import core
from app.db.core import DBError, eq, gte, in_, is_null, lt, neq, not_null, or_

T = "appointments"

COLS_V2_FETCH = "id,lead_id,tebra_appointment_id,status,appointment_date,appointment_time,tebra_provider_id,location"
COLS_V2_BY_TEBRA = ("id,lead_id,tebra_appointment_id,tebra_patient_id,status,appointment_date,appointment_time,"
                    "tebra_provider_id,provider_name,location,service,visit_type,duration_minutes,"
                    "patient_name,patient_phone,rescheduled_from_id")
COLS_V2_CHILD = ("id,tebra_appointment_id,tebra_patient_id,appointment_date,appointment_time,"
                 "tebra_provider_id,provider_name,location,visit_type")
COLS_V2_RECENT = ("id,tebra_appointment_id,tebra_patient_id,appointment_date,appointment_time,location,"
                  "provider_name,visit_type,duration_minutes")
COLS_SMS = ("id,lead_id,patient_name,patient_phone,appointment_date,appointment_time,location,service,"
            "status,provider_name,visit_type,rescheduled_from_id,updated_at")
COLS_WEBHOOK_SMS = ("id,patient_name,patient_phone,appointment_date,appointment_time,location,service,status,"
                    "tebra_appointment_id,provider_name,updated_at")
COLS_CALLER_LOOKUP = ("id,tebra_appointment_id,patient_name,patient_phone,appointment_date,appointment_time,"
                      "location,service,status,lead_id")
COLS_PRACTICE_DAY = ("id,tebra_appointment_id,patient_name,patient_phone,appointment_date,appointment_time,"
                     "location,service,status")
COLS_REMINDER_24 = ("id,lead_id,tebra_appointment_id,tebra_patient_id,patient_name,patient_phone,"
                    "appointment_date,appointment_time,location,service,reminder_sent_2hr")
COLS_REMINDER_2 = ("id,lead_id,tebra_appointment_id,tebra_patient_id,patient_name,patient_phone,"
                   "appointment_date,appointment_time,location,service,reminder_sent_24hr")

_PRACTICE = or_(eq("practice_id", SUPABASE_PRACTICE_ID), is_null("practice_id"))


async def _one(filters, columns, order=None, what="fetch", rid="?") -> dict | None:
    try:
        rows = await core.select(T, filters, columns, order=order, limit=1)
    except DBError as e:
        logger.error("[%s] db appointments %s failed: %s", rid, what, e)
        return None
    return rows[0] if rows else None


async def insert_appointment(data: dict) -> dict | None:
    try:
        rows = await core.insert(T, data)
        return rows[0] if rows else None
    except DBError as e:
        logger.error("[supabase] insert_appointment failed: %s", e)
        return None


async def update_appointment(appt_id: str, data: dict) -> bool:
    try:
        await core.update(T, [eq("id", appt_id)], data)
        return True
    except DBError as e:
        logger.error("[supabase] update_appointment failed id=%s: %s", appt_id, e)
        return False


async def fetch_appointment(appointment_id: str | None = None, tebra_appointment_id: str | None = None,
                            rid: str = "?") -> dict | None:
    if appointment_id:
        flt = [eq("id", appointment_id)]
    elif tebra_appointment_id:
        flt = [eq("tebra_appointment_id", tebra_appointment_id)]
    else:
        return None
    try:   # old code: no limit, first row
        rows = await core.select(T, flt, COLS_V2_FETCH)
    except DBError as e:
        logger.error("[%s] supabase GET appointments failed: %s", rid, e)
        return None
    return rows[0] if rows else None


async def fetch_appointment_by_tebra(tebra_appointment_id, rid: str = "?") -> dict | None:
    """Newest appointments row for a Tebra ID."""
    return await _one([eq("tebra_appointment_id", tebra_appointment_id)], COLS_V2_BY_TEBRA,
                      order="created_at.desc", what="by_tebra", rid=rid)


async def fetch_rescheduled_child(old_appointment_id: str, rid: str = "?") -> dict | None:
    return await _one([eq("rescheduled_from_id", old_appointment_id), in_("status", ("scheduled", "confirmed"))],
                      COLS_V2_CHILD, what="child", rid=rid)


async def fetch_v2_bookings_for_day(provider_id, date_yyyy_mm_dd: str, lead_id: str | None = None,
                                    phone_e164: str | None = None, rid: str = "?") -> list[dict] | None:
    """Scheduled/confirmed bookings for one clinician + day, for this lead (or phone when no lead).
    [] when neither lead nor phone is given. None = DB error."""
    flt = [eq("tebra_provider_id", int(provider_id)), eq("appointment_date", date_yyyy_mm_dd),
           in_("status", ("scheduled", "confirmed"))]
    if lead_id:
        flt.append(eq("lead_id", lead_id))
    elif phone_e164:
        flt.append(eq("patient_phone", phone_e164))
    else:
        return []
    try:
        return await core.select(T, flt, COLS_V2_RECENT)
    except DBError as e:
        logger.error("[%s] supabase GET appointments failed: %s", rid, e)
        return None


async def fetch_by_id(appt_id: str, columns: str = COLS_SMS) -> dict | None:
    if not appt_id:
        return None
    try:
        rows = await core.select(T, [eq("id", appt_id)], columns)
    except DBError as e:
        logger.error("db appointments fetch_by_id failed id=%s: %s", appt_id, e)
        return None
    return rows[0] if rows else None


async def fetch_by_ids(ids: list[str], columns: str = COLS_SMS) -> dict[str, dict]:
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    try:
        rows = await core.select(T, [in_("id", ids)], columns)
    except DBError as e:
        logger.error("[sms] fetch appointments failed n=%s: %s", len(ids), e)
        return {}
    return {row["id"]: row for row in rows}


async def fetch_latest_child(old_appointment_id: str, columns: str = COLS_WEBHOOK_SMS) -> dict | None:
    """Newest row created by a reschedule of old_appointment_id (any status)."""
    return await _one([eq("rescheduled_from_id", old_appointment_id)], columns, order="updated_at.desc",
                      what="latest_child")


async def fetch_id_for_tebra(tebra_id: str) -> str | None:
    if not tebra_id:
        return None
    row = await _one([eq("tebra_appointment_id", tebra_id)], "id", what="id_for_tebra")
    return (row or {}).get("id")


async def fetch_ids_for_tebra(tebra_ids: list[str]) -> dict[str, str]:
    """{tebra_appointment_id: supabase id} in ONE query (first row per Tebra ID)."""
    ids = [str(t) for t in dict.fromkeys(tebra_ids) if t]
    if not ids:
        return {}
    try:
        rows = await core.select(T, [in_("tebra_appointment_id", ids)], "id,tebra_appointment_id")
    except DBError as e:
        logger.warning("db appointments ids_for_tebra failed: %s", e)
        return {}
    out: dict[str, str] = {}
    for r in rows:
        out.setdefault(str(r.get("tebra_appointment_id")), r.get("id"))
    return out


async def find_v1_booking_by_lead(lead_id: str, date: str, time_hhmm: str) -> dict | None:
    return await _one([eq("lead_id", lead_id), eq("appointment_date", date), eq("appointment_time", time_hhmm),
                       eq("status", "scheduled")], "id,tebra_appointment_id", what="v1_by_lead")


async def find_v1_booking_by_phone(phone_digits: str, date: str, time_hhmm: str, location: str) -> dict | None:
    return await _one([eq("patient_phone", phone_digits), eq("appointment_date", date),
                       eq("appointment_time", time_hhmm), eq("status", "scheduled"), eq("location", location)],
                      "id,tebra_appointment_id,patient_name", what="v1_by_phone")


async def find_reschedule_child_at(old_appointment_id: str, date: str, time_hhmm: str) -> dict | None:
    return await _one([eq("rescheduled_from_id", old_appointment_id), eq("appointment_date", date),
                       eq("appointment_time", time_hhmm)], "id,tebra_appointment_id", what="v1_resched_child")


async def fetch_upcoming_by_phones(phone_variants: list[str], today_yyyy_mm_dd: str, limit: int = 10) -> list[dict]:
    if not phone_variants:
        return []
    try:
        return await core.select(T, [in_("patient_phone", phone_variants), gte("appointment_date", today_yyyy_mm_dd),
                                     in_("status", ("scheduled", "confirmed")), _PRACTICE],
                                 COLS_CALLER_LOOKUP, order="appointment_date.asc,appointment_time.asc", limit=limit)
    except DBError as e:
        logger.warning("caller_lookup appts failed: %s", e)
        return []


async def fetch_practice_day(appointment_date: str) -> list[dict]:
    """Every Tebra-linked appointment of this practice on one day (time ascending)."""
    try:
        return await core.select(T, [eq("appointment_date", appointment_date), not_null("tebra_appointment_id"),
                                     _PRACTICE], COLS_PRACTICE_DAY, order="appointment_time.asc")
    except DBError as e:
        logger.error("[supabase] fetch_practice_day failed: %s", e)
        return []


async def fetch_reminder_candidates(kind: str, date: str, batch_size: int) -> list[dict]:
    if kind == "24hr":
        flt, cols = [eq("reminder_sent_24hr", False), eq("status", "scheduled"), eq("appointment_date", date)], COLS_REMINDER_24
    else:
        flt, cols = [eq("reminder_sent_2hr", False), in_("status", ("scheduled", "confirmed")),
                     eq("appointment_date", date)], COLS_REMINDER_2
    try:
        return await core.select(T, flt, cols, limit=batch_size)
    except DBError as e:
        logger.warning("reminder candidates fetch failed: %s", e)
        return []


async def set_reminder_flag(appt_id: str, kind: str, value: bool, updated_at: str) -> bool:
    col = "reminder_sent_24hr" if kind == "24hr" else "reminder_sent_2hr"
    try:
        await core.update(T, [eq("id", appt_id)], {col: value, "updated_at": updated_at})
        return True
    except DBError as e:
        logger.warning("reminder flag update failed id=%s: %s", appt_id, e)
        return False


async def fetch_past_by_phones(phone_variants: list[str], today_yyyy_mm_dd: str, limit: int = 5) -> list[dict]:
    """Past visits (before today) for these phone formats, newest first; cancelled/rescheduled rows left out.
    Columns COLS_CALLER_LOOKUP. [] on error."""
    if not phone_variants:
        return []
    try:
        return await core.select(T, [in_("patient_phone", phone_variants), lt("appointment_date", today_yyyy_mm_dd),
                                     neq("status", "cancelled"), neq("status", "rescheduled"), _PRACTICE],
                                 COLS_CALLER_LOOKUP, order="appointment_date.desc,appointment_time.desc", limit=limit)
    except DBError as e:
        logger.warning("db appointments fetch_past_by_phones failed: %s", e)
        return []
