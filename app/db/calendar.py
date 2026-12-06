"""
Multi-provider calendar tables (schema: migrations/001 + 003):
  clinics, clinicians, clinician_services, clinician_hours, clinician_time_off,
  visit_types, tebra_appointments, tebra_sync_log

Errors: every function RAISES CalendarStoreError on any failure, so callers can say
"I can't check the calendar right now" instead of silently treating it as empty.

Times: tebra_appointments.start_at / end_at are timestamptz (UTC). clinician_hours / time_off
times are clinic wall-clock (America/Los_Angeles), weekday 0=Mon..6=Sun.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from app.core.logger import logger
from app.db import core
from app.db.core import DBError, eq, gt, gte, in_, is_true, lt, or_

_WRITE_CHUNK = 500
_TIMEOUT = 20.0


class CalendarStoreError(DBError):
    def __init__(self, message: str):
        Exception.__init__(self, message)
        self.op, self.table, self.status, self.code, self.message, self.body = "", "", None, None, message, ""


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _ints(values) -> list[int]:
    return [int(v) for v in values]


def appointment_key(raw_id) -> int:
    """
    Tebra appointment ID -> bigint primary key for tebra_appointments.
    Numeric IDs are kept as-is. Recurring-series occurrences come back with non-numeric IDs
    (e.g. '5LGN'): those get a stable NEGATIVE 60-bit hash, so they can never clash with a real ID.
    The raw ID is always stored in tebra_appointment_ref.
    """
    s = str(raw_id).strip()
    if s.isdigit():
        return int(s)
    h = int(hashlib.sha1(s.encode("utf-8")).hexdigest()[:15], 16)
    return -(h or 1)


async def _guard(coro):
    try:
        return await coro
    except CalendarStoreError:
        raise
    except DBError as e:
        raise CalendarStoreError(str(e)) from e


async def _select_all(table: str, filters, order: str | None = None, rid: str = "?") -> list[dict]:
    rows = await _guard(core.select_all(table, filters, "*", order, timeout=_TIMEOUT))
    logger.info("[%s] calendar_store select %s rows=%s", rid, table, len(rows))
    return rows


# ─── Reference data ──────────────────────────────────────────────────────────

async def get_clinics(active_only: bool = True, rid: str = "?") -> list[dict]:
    return await _select_all("clinics", [is_true("active")] if active_only else [], "tebra_location_id", rid)


async def get_clinicians(bookable_only: bool = False, rid: str = "?") -> list[dict]:
    """bookable_only=True -> only active clinicians the AI may book."""
    flt = [is_true("bookable"), is_true("active")] if bookable_only else []
    return await _select_all("clinicians", flt, "tebra_provider_id", rid)


async def get_visit_types(rid: str = "?") -> list[dict]:
    return await _select_all("visit_types", [], None, rid)


async def get_clinician_services(location_id: int | None = None, service_line: str | None = None,
                                 rid: str = "?") -> list[dict]:
    flt = []
    if location_id is not None:
        flt.append(eq("tebra_location_id", int(location_id)))
    if service_line:
        flt.append(eq("service_line", service_line))
    return await _select_all("clinician_services", flt, None, rid)


async def get_clinician_hours(provider_ids=None, location_id: int | None = None, rid: str = "?") -> list[dict]:
    flt = []
    if provider_ids:
        flt.append(in_("tebra_provider_id", _ints(provider_ids)))
    if location_id is not None:
        flt.append(eq("tebra_location_id", int(location_id)))
    return await _select_all("clinician_hours", flt, "tebra_provider_id,weekday,start_time", rid)


async def get_clinician_time_off(start_date: str, end_date: str, provider_ids=None, rid: str = "?") -> list[dict]:
    """Exceptions with date in [start_date, end_date] (YYYY-MM-DD, inclusive)."""
    flt = [gte("date", start_date), core.lte("date", end_date)]
    if provider_ids:
        flt.append(in_("tebra_provider_id", _ints(provider_ids)))
    return await _select_all("clinician_time_off", flt, None, rid)


# ─── Calendar copy (tebra_appointments) ──────────────────────────────────────

async def get_tebra_appointments(start_utc: datetime, end_utc: datetime, provider_ids=None,
                                 rid: str = "?") -> list[dict]:
    """Rows that OVERLAP [start_utc, end_utc). Includes cancelled rows — the engine skips them."""
    flt = [lt("start_at", _iso(end_utc)), gt("end_at", _iso(start_utc))]
    if provider_ids:
        flt.append(in_("tebra_provider_id", _ints(provider_ids)))
    return await _select_all("tebra_appointments", flt, "start_at", rid)


async def upsert_tebra_appointments(rows: list[dict], rid: str = "?") -> int:
    """Insert or update by tebra_appointment_id. All rows must have the same keys."""
    n = 0
    for i in range(0, len(rows), _WRITE_CHUNK):
        chunk = rows[i:i + _WRITE_CHUNK]
        await _guard(core.insert("tebra_appointments", chunk, returning=False, on_conflict="tebra_appointment_id",
                                 timeout=_TIMEOUT))
        n += len(chunk)
    return n


async def replace_tebra_window(start_utc: datetime, end_utc: datetime, rows: list[dict],
                               run_started_at: datetime, keep_ai_minutes: int = 15, rid: str = "?") -> dict:
    """
    Make the copy for appointments STARTING in [start_utc, end_utc) equal to `rows` (fresh from Tebra).
    1) upsert the fresh rows (synced_at = run_started_at, source = 'sync')
    2) delete rows in the window that this run did not see (synced_at < run_started_at),
       EXCEPT 'ai_booking' rows younger than keep_ai_minutes (booked by us, Tebra may not show them yet).
    Upsert-then-delete means the window is never empty while the sync runs.
    """
    upserted = await upsert_tebra_appointments(rows, rid) if rows else 0
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=keep_ai_minutes)
    flt = [gte("start_at", _iso(start_utc)), lt("start_at", _iso(end_utc)), lt("synced_at", _iso(run_started_at)),
           or_(eq("source", "sync"), lt("synced_at", _iso(cutoff)))]
    gone = await _guard(core.delete("tebra_appointments", flt, returning="tebra_appointment_id", timeout=_TIMEOUT))
    logger.info("[%s] calendar_store replace_window %s..%s upserted=%s deleted=%s",
                rid, _iso(start_utc), _iso(end_utc), upserted, len(gone))
    return {"upserted": upserted, "deleted": len(gone)}


async def insert_tebra_appointment(row: dict, rid: str = "?") -> None:
    """
    Add ONE appointment right after an AI booking so availability sees it before the next sync.
    Defaults source='ai_booking'. Idempotent (upsert on tebra_appointment_id).
    """
    body = dict(row)
    body["tebra_appointment_ref"] = str(body.get("tebra_appointment_ref") or body["tebra_appointment_id"])
    body["tebra_appointment_id"] = appointment_key(body["tebra_appointment_id"])
    body.setdefault("source", "ai_booking")
    body.setdefault("appt_type", "P")
    body.setdefault("status", "scheduled")
    body["synced_at"] = _iso(datetime.now(timezone.utc))
    for k in ("start_at", "end_at"):
        if isinstance(body.get(k), datetime):
            body[k] = _iso(body[k])
    await _guard(core.insert("tebra_appointments", [body], returning=False, on_conflict="tebra_appointment_id",
                             timeout=_TIMEOUT))
    logger.info("[%s] calendar_store inserted appt=%s provider=%s start=%s",
                rid, body["tebra_appointment_ref"], body.get("tebra_provider_id"), body.get("start_at"))


async def get_tebra_appointment(raw_id, rid: str = "?") -> dict | None:
    """One row of the calendar copy by Tebra appointment ID (or None)."""
    rows = await _select_all("tebra_appointments", [eq("tebra_appointment_id", appointment_key(raw_id))], None, rid)
    return rows[0] if rows else None


async def delete_tebra_appointment(raw_id, rid: str = "?") -> int:
    """Remove one appointment from the copy (after a cancel / delete in Tebra). Returns rows removed."""
    gone = await _guard(core.delete("tebra_appointments", [eq("tebra_appointment_id", appointment_key(raw_id))],
                                    returning="tebra_appointment_id", timeout=_TIMEOUT))
    return len(gone)


async def delete_tebra_appointments_ended_before(utc_dt: datetime, rid: str = "?") -> int:
    gone = await _guard(core.delete("tebra_appointments", [lt("end_at", _iso(utc_dt))],
                                    returning="tebra_appointment_id", timeout=_TIMEOUT))
    return len(gone)


# ─── Sync log ────────────────────────────────────────────────────────────────

async def start_sync_log(window_start: str, window_end: str, rid: str = "?") -> int | None:
    rows = await _guard(core.insert("tebra_sync_log", {"window_start": window_start, "window_end": window_end},
                                    timeout=_TIMEOUT))
    return rows[0]["id"] if rows else None


async def finish_sync_log(log_id: int | None, rows: int, ok: bool, error: str | None = None, rid: str = "?") -> None:
    if log_id is None:
        return
    await _guard(core.update("tebra_sync_log", [eq("id", int(log_id))],
                             {"finished_at": _iso(datetime.now(timezone.utc)), "rows": rows, "ok": ok,
                              "error": (error or None) and str(error)[:2000]},
                             returning=False, timeout=_TIMEOUT))


async def delete_sync_logs_before(utc_dt: datetime, rid: str = "?") -> int:
    """Retention: drop tebra_sync_log rows that started before utc_dt (scheduler keeps 14 days)."""
    gone = await _guard(core.delete("tebra_sync_log", [lt("started_at", _iso(utc_dt))], returning="id",
                                    timeout=_TIMEOUT))
    logger.info("[%s] calendar_store sync_log retention removed=%s", rid, len(gone))
    return len(gone)
