"""
Data + outside-system work for the v2 (multi-provider) booking endpoints.

- Reference data (clinics, clinicians, services, hours) from calendar_store, cached for 10 min per process.
- open_slots_for(): loads hours / time off / the Tebra copy and runs the pure availability engine.
- live_conflicts(): LIVE Tebra GetAppointments right before a booking (the copy can be ~10 min old).
- resolve_patient(): reuse a Tebra patient only on first + last name AND phone match, else create one.
- Lead / appointment helpers used by booking_v2 — thin wrappers over app/db (no SQL / REST here).

Never imports from app/api.
"""

import asyncio
import time
from datetime import date as date_cls, datetime, timedelta, timezone

from app.core.config import V2_EARLIEST_BOOKING_DATE
from app.core.logger import logger
from app.db import appointments as db_appointments
from app.db import leads as db_leads
from app.services import calendar_store
from app.services.tebra_service import (
    call_tebra_get_appointment,
    call_tebra_get_practice_appointments,
    create_patient_v2,
    find_patients_by_name,
)
from app.services.tebra_sync import map_row
from app.utils.availability_engine import NON_BLOCKING_STATUSES, Slot, open_slots
from app.utils.time_utils import CLINIC_TZ, now_la

_REF_TTL_SECONDS = 600   # clinician / clinic / hours edits show up within 10 min
_ref_cache: dict = {"at": 0.0, "data": None}
_ref_lock = asyncio.Lock()


# ─── Reference data ──────────────────────────────────────────────────────────

async def load_reference(rid: str = "?") -> dict:
    """{"clinics", "clinicians" (all, incl. not bookable), "services", "hours"} — cached 10 min."""
    async with _ref_lock:
        if _ref_cache["data"] is not None and time.monotonic() - _ref_cache["at"] < _REF_TTL_SECONDS:
            return _ref_cache["data"]
        clinics, clinicians, services, hours = await asyncio.gather(
            calendar_store.get_clinics(active_only=True, rid=rid),
            calendar_store.get_clinicians(bookable_only=False, rid=rid),
            calendar_store.get_clinician_services(rid=rid),
            calendar_store.get_clinician_hours(rid=rid),
        )
        data = {"clinics": clinics, "clinicians": clinicians, "services": services, "hours": hours}
        _ref_cache.update(at=time.monotonic(), data=data)
        return data


def clear_reference_cache() -> None:
    _ref_cache.update(at=0.0, data=None)


def clear_caches() -> None:
    """Every per-process cache of this module (tests)."""
    clear_reference_cache()


async def load_reference_safe(rid: str = "?"):
    """load_reference() that never raises: returns the data, or the CalendarStoreError it raised.
    Lets an endpoint start the load early (in parallel) but still answer in its old order."""
    try:
        return await load_reference(rid)
    except calendar_store.CalendarStoreError as e:
        return e


def unwrap(value):
    """Re-raise an exception kept by load_reference_safe() / gather(return_exceptions=True)."""
    if isinstance(value, BaseException):
        raise value
    return value


def providers_for(ref: dict, location_id: int, service_line: str | None) -> set[int]:
    """Bookable clinicians offering that service line at that clinic (service_line None = any line)."""
    bookable = {int(c["tebra_provider_id"]) for c in ref["clinicians"]
                if c.get("bookable") is not False and c.get("active") is not False}
    return {
        int(s["tebra_provider_id"]) for s in ref["services"]
        if int(s["tebra_location_id"]) == int(location_id)
        and (service_line is None or s["service_line"] == service_line)
        and int(s["tebra_provider_id"]) in bookable
    }


def clinics_of(ref: dict, provider_id: int) -> list[int]:
    """Clinic IDs where this clinician has any service row (sorted)."""
    return sorted({int(s["tebra_location_id"]) for s in ref["services"] if int(s["tebra_provider_id"]) == int(provider_id)})


def clinician_by_id(ref: dict, provider_id) -> dict | None:
    try:
        pid = int(provider_id)
    except (TypeError, ValueError):
        return None
    return next((c for c in ref["clinicians"] if int(c["tebra_provider_id"]) == pid), None)


# ─── Slots ───────────────────────────────────────────────────────────────────

def booking_floor(today: date_cls) -> date_cls:
    """First date v2 may offer / book: today, or V2_EARLIEST_BOOKING_DATE when set (test safety)."""
    if V2_EARLIEST_BOOKING_DATE:
        try:
            return max(today, date_cls.fromisoformat(V2_EARLIEST_BOOKING_DATE))
        except ValueError:
            logger.warning("V2_EARLIEST_BOOKING_DATE=%r is not YYYY-MM-DD — ignored", V2_EARLIEST_BOOKING_DATE)
    return today


async def open_slots_for(ref: dict, clinic: dict, provider_ids: set[int], duration: int,
                         start_date: str, end_date: str, gender: str | None = None,
                         extra_bookings: list[dict] | None = None, rid: str = "?",
                         exclude_tebra_ids=None) -> list[Slot]:
    """Open starts for these clinicians at one clinic between two clinic dates (engine clips to the window).
    exclude_tebra_ids: bookings to ignore (reschedule: the caller's own old visit must not block the new time)."""
    if not provider_ids:
        return []
    today = now_la().date()
    floor = booking_floor(today)
    d0 = max(date_cls.fromisoformat(start_date), floor)
    d1 = date_cls.fromisoformat(end_date)
    if d1 < d0:
        return []
    start_utc = datetime(d0.year, d0.month, d0.day, tzinfo=CLINIC_TZ).astimezone(timezone.utc)
    end_utc = (datetime(d1.year, d1.month, d1.day, tzinfo=CLINIC_TZ) + timedelta(days=1)).astimezone(timezone.utc)
    time_off, bookings = await asyncio.gather(
        calendar_store.get_clinician_time_off(d0.isoformat(), d1.isoformat(), provider_ids=provider_ids, rid=rid),
        calendar_store.get_tebra_appointments(start_utc, end_utc, provider_ids=provider_ids, rid=rid),
    )
    hours = [h for h in ref["hours"] if int(h["tebra_provider_id"]) in provider_ids]
    if exclude_tebra_ids:
        skip = {calendar_store.appointment_key(x) for x in exclude_tebra_ids}
        bookings = [b for b in bookings if b.get("tebra_appointment_id") is None
                    or calendar_store.appointment_key(b["tebra_appointment_id"]) not in skip]
    return open_slots(
        clinicians=ref["clinicians"], hours=hours, time_off=time_off,
        bookings=bookings + list(extra_bookings or []),
        location_id=int(clinic["tebra_location_id"]),
        location_label=clinic.get("lead_location_label") or clinic["name"],
        duration=duration, start_date=d0.isoformat(), end_date=d1.isoformat(),
        provider_ids=provider_ids, gender=gender,
    )


# ─── Live Tebra check ────────────────────────────────────────────────────────

async def live_provider_rows(provider_id: int, date_yyyy_mm_dd: str, rid: str = "?") -> dict:
    """
    LIVE Tebra rows for this clinician touching that clinic date (practice-wide GetAppointments, UTC,
    padded by a day; filtered here because Tebra has no provider filter).
    Returns {"ok", "error", "rows": [tebra_appointments-shaped dicts]}.
    """
    d = date_cls.fromisoformat(date_yyyy_mm_dd)
    res = await call_tebra_get_practice_appointments((d - timedelta(days=1)).isoformat(),
                                                     (d + timedelta(days=1)).isoformat(), rid=rid)
    if not res["ok"]:
        await asyncio.sleep(1.5)
        res = await call_tebra_get_practice_appointments((d - timedelta(days=1)).isoformat(),
                                                         (d + timedelta(days=1)).isoformat(), rid=rid)
    if not res["ok"]:
        return {"ok": False, "error": res.get("error_message"), "rows": []}
    now = datetime.now(timezone.utc)
    rows = [map_row(r, now) for r in res["rows"]]
    mine = [r for r in rows if r.get("tebra_provider_id") == int(provider_id)]
    logger.info("[%s] live check provider=%s date=%s practice_rows=%s provider_rows=%s",
                rid, provider_id, date_yyyy_mm_dd, len(rows), len(mine))
    return {"ok": True, "error": None, "rows": mine}


def overlapping(rows: list[dict], start_utc: datetime, end_utc: datetime) -> list[dict]:
    out = []
    for r in rows:
        if str(r.get("status") or "").lower() in NON_BLOCKING_STATUSES:
            continue
        s = datetime.fromisoformat(str(r["start_at"]).replace("Z", "+00:00"))
        e = datetime.fromisoformat(str(r["end_at"]).replace("Z", "+00:00"))
        if s < end_utc and start_utc < e:
            out.append(r)
    return out


# ─── Patient ─────────────────────────────────────────────────────────────────

def _digits10(raw: str | None) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


async def find_patient_matches(first: str, last: str, rid: str = "?") -> dict:
    """Read-only Tebra patient search (exact first + last name) — can run in parallel with the live check."""
    return await find_patients_by_name(first, last, rid)


async def resolve_patient(first: str, last: str, phone: str, gender: str | None, rid: str = "?",
                          found: dict | None = None) -> dict:
    """
    Reuse an existing Tebra patient ONLY when first + last name AND phone match; otherwise create one.
    found: a find_patients_by_name() result already fetched (read-only, e.g. in parallel with the live check).
    Returns {"ok", "patient_id", "created", "error"}.
    """
    if found is None:
        found = await find_patients_by_name(first, last, rid)
    if not found["ok"]:
        return {"ok": False, "patient_id": None, "created": False, "error": found["error"]}
    want = _digits10(phone)
    same_phone = [p for p in found["patients"] if want and want in p["phones"]]
    logger.info("[%s] patient match name_hits=%s phone_hits=%s", rid, len(found["patients"]), len(same_phone))
    if same_phone:
        return {"ok": True, "patient_id": same_phone[0]["id"], "created": False, "error": None}
    created = await create_patient_v2(first, last, phone, gender, rid)
    if not created["ok"]:
        return {"ok": False, "patient_id": None, "created": False, "error": created["error"]}
    return {"ok": True, "patient_id": created["patient_id"], "created": True, "error": None}


# ─── Leads / appointments (app/db) ───────────────────────────────────────────

async def fetch_lead(lead_id: str, rid: str = "?") -> dict | None:
    return await db_leads.fetch_lead(lead_id, rid=rid)


async def update_lead(lead_id: str, data: dict, metadata_patch: dict | None = None, rid: str = "?") -> bool:
    """PATCH a lead; metadata_patch is merged into the existing metadata json (atomic in app/db)."""
    return await db_leads.update_lead_with_metadata(lead_id, data, metadata_patch, rid=rid)


async def find_recent_booking(lead_id: str | None, phone_e164: str | None, provider_id: int,
                              date_yyyy_mm_dd: str, start_min: int, within_minutes: int,
                              rid: str = "?") -> dict | None:
    """Scheduled v2 booking for the same lead (or phone, when no lead) + clinician starting within N min."""
    if not lead_id and not phone_e164:
        return None
    rows = await db_appointments.fetch_v2_bookings_for_day(provider_id, date_yyyy_mm_dd, lead_id=lead_id,
                                                           phone_e164=phone_e164, rid=rid) or []
    for row in rows:
        t = str(row.get("appointment_time") or "")
        try:
            m = int(t[:2]) * 60 + int(t[3:5])
        except ValueError:
            continue
        if abs(m - start_min) <= within_minutes:
            return row
    return None


async def fetch_appointment(appointment_id: str | None = None, tebra_appointment_id: str | None = None,
                            rid: str = "?") -> dict | None:
    return await db_appointments.fetch_appointment(appointment_id, tebra_appointment_id, rid=rid)


async def fetch_appointment_by_tebra(tebra_appointment_id, rid: str = "?") -> dict | None:
    """Newest appointments row for a Tebra ID, with the fields inbound reschedule / cancel need."""
    return await db_appointments.fetch_appointment_by_tebra(tebra_appointment_id, rid=rid)


async def fetch_appointments_by_tebra_many(tebra_ids: list, rid: str = "?") -> dict[str, dict]:
    """{tebra id: newest appointments row} for many Tebra IDs — one query when app/db has the batch
    function, else the single lookups in parallel. Missing IDs are left out."""
    ids = [str(t) for t in dict.fromkeys(tebra_ids) if t]
    if not ids:
        return {}
    batch = getattr(db_appointments, "fetch_by_tebra_ids", None)
    if batch is not None:
        rows = await batch(ids, rid=rid)
        return {str(k): v for k, v in (rows or {}).items() if v}
    rows = await asyncio.gather(*(fetch_appointment_by_tebra(t, rid) for t in ids))
    return {t: r for t, r in zip(ids, rows) if r}


async def fetch_rescheduled_child(old_appointment_id: str, rid: str = "?") -> dict | None:
    """The appointments row created by a reschedule of old_appointment_id (idempotent replies)."""
    return await db_appointments.fetch_rescheduled_child(old_appointment_id, rid=rid)


# ─── Existing appointment (inbound reschedule / cancel / lookup) ─────────────

def _utc(v) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_NOT_GIVEN = object()


async def appointment_details(tebra_appointment_id, la_date: str | None = None, rid: str = "?",
                              live_cache: dict | None = None, cache_row=_NOT_GIVEN) -> dict | None:
    """
    Who / where / when of ONE existing Tebra appointment, for inbound reschedule, cancel and lookup.
    Clinician comes from the Tebra resources (ResourceTypeID 1), never from GetAppointment's ProviderId
    (that falls back to the .env default). Order: calendar copy -> LIVE practice rows for that date.
    la_date: clinic date of the visit (needed for the live fallback). live_cache: {date: rows} per request.
    cache_row: the calendar-copy row already read (None = not in the copy); skips the cache read.
    Returns {"tebra_appointment_id", "provider_id", "location_id", "start_utc", "end_utc", "duration",
             "status", "patient_id", "source"} or None.
    """
    tid = str(tebra_appointment_id).strip()
    row = None
    if cache_row is not _NOT_GIVEN:
        row = cache_row
    else:
        try:
            row = await calendar_store.get_tebra_appointment(tid, rid)
        except calendar_store.CalendarStoreError as e:
            logger.warning("[%s] appointment_details cache read failed: %s", rid, e)
    source = "cache"
    if not row or not row.get("tebra_provider_id"):
        if not la_date:
            got = await call_tebra_get_appointment(tid, rid)
            st = _utc((got or {}).get("StartTime"))
            if st:
                la_date = st.astimezone(CLINIC_TZ).date().isoformat()
        if la_date:
            cache = live_cache if live_cache is not None else {}
            if la_date not in cache:
                d = date_cls.fromisoformat(la_date)
                res = await call_tebra_get_practice_appointments((d - timedelta(days=1)).isoformat(),
                                                                 (d + timedelta(days=1)).isoformat(), rid=rid)
                now = datetime.now(timezone.utc)
                cache[la_date] = [map_row(r, now) for r in res["rows"]] if res.get("ok") else None
            rows = cache[la_date] or []
            key = calendar_store.appointment_key(tid)
            live = next((r for r in rows if r["tebra_appointment_id"] == key), None)
            if live:
                row, source = live, "live"
    if not row:
        return None
    start, end = _utc(row.get("start_at")), _utc(row.get("end_at"))
    duration = row.get("duration_minutes") or (int((end - start).total_seconds() // 60) if start and end else None)
    pid = row.get("tebra_patient_id")
    return {
        "tebra_appointment_id": tid,
        "provider_id": int(row["tebra_provider_id"]) if row.get("tebra_provider_id") else None,
        "location_id": int(row["tebra_location_id"]) if row.get("tebra_location_id") else None,
        "start_utc": start, "end_utc": end, "duration": duration,
        "status": row.get("status"),
        "patient_id": str(pid) if pid else None,
        "source": source,
    }


async def appointment_details_many(items: list[tuple[str, str | None]], rid: str = "?") -> dict[str, dict | None]:
    """appointment_details() for many visits [(tebra id, clinic date)]: the calendar copy is read in ONE query
    when calendar_store has the batch function (else single reads in parallel); only visits missing from the
    copy go to the LIVE fallback, one after another so they share the per-date practice list."""
    tids = [str(t).strip() for t, _ in items]
    rows: dict = {}
    batch = getattr(calendar_store, "get_tebra_appointments_by_ids", None)
    try:
        if batch is not None:
            rows = await batch(tids, rid=rid)
        else:
            got = await asyncio.gather(*(calendar_store.get_tebra_appointment(t, rid) for t in tids))
            rows = {calendar_store.appointment_key(t): r for t, r in zip(tids, got) if r}
    except calendar_store.CalendarStoreError as e:
        logger.warning("[%s] appointment_details_many cache read failed: %s", rid, e)
        rows = None
    out: dict[str, dict | None] = {}
    live_cache: dict = {}
    for tid, la_date in zip(tids, (d for _, d in items)):
        if rows is None:     # copy unreadable: same path as a failed single read
            out[tid] = await appointment_details(tid, la_date, rid, live_cache=live_cache, cache_row=None)
        else:
            out[tid] = await appointment_details(tid, la_date, rid, live_cache=live_cache,
                                                 cache_row=rows.get(calendar_store.appointment_key(tid)))
    return out
