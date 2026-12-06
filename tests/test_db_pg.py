"""
app/db on the pg backend (asyncpg) against a throwaway local docker postgres:16.
Skipped when docker or asyncpg is not available, or SKIP_PG_TESTS=1. Never touches Supabase.
Checks that rows come back in the same JSON shapes as REST and that filters / claims / merges behave the same.
"""

import asyncio
import os
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone

import pytest

asyncpg = pytest.importorskip("asyncpg")

if os.getenv("SKIP_PG_TESTS") or not shutil.which("docker") or subprocess.run(
        ["docker", "info"], capture_output=True).returncode != 0:
    pytest.skip("docker not available (or SKIP_PG_TESTS=1)", allow_module_level=True)

SCHEMA = """
create extension if not exists pgcrypto;
create table leads (
  id uuid primary key default gen_random_uuid(), full_name text, phone text, queue_status text,
  lead_outcome text, call_attempts int default 0, metadata jsonb, notes text, service_of_interest text,
  preferred_location text, tebra_patient_id text, sms_sent_at timestamptz, callback_requested_at timestamptz,
  last_called_at timestamptz, created_at timestamptz default now(), updated_at timestamptz default now());
create table appointments (
  id uuid primary key default gen_random_uuid(), lead_id uuid, tebra_appointment_id text, patient_name text,
  patient_phone text, appointment_date date, appointment_time time, location text, service text, status text,
  practice_id uuid, provider_name text, visit_type text, rescheduled_from_id uuid, tebra_provider_id int,
  duration_minutes int, tebra_patient_id text, created_at timestamptz default now(), updated_at timestamptz default now());
create table notification_log (
  id uuid primary key default gen_random_uuid(), lead_id uuid, appointment_id uuid, notification_type text,
  channel text, status text, vapi_call_id text, payload jsonb, sent_at timestamptz, practice_id uuid,
  created_at timestamptz default now());
create table tebra_appointments (
  tebra_appointment_id bigint primary key, tebra_appointment_ref text, tebra_provider_id int,
  tebra_location_id int, start_at timestamptz, end_at timestamptz, duration_minutes int, status text,
  appt_type text, tebra_patient_id bigint, source text default 'sync', synced_at timestamptz default now());
create table tebra_sync_log (id bigserial primary key, started_at timestamptz not null default now(),
  finished_at timestamptz, window_start date, window_end date, rows int, ok boolean, error text);
"""


@pytest.fixture(scope="module")
def pg_url():
    name = f"rausch-dbtest-{uuid.uuid4().hex[:8]}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=pw",
                    "-p", "127.0.0.1::5432", "postgres:16"], check=True, capture_output=True)
    try:
        port = subprocess.run(["docker", "port", name, "5432"], check=True, capture_output=True,
                              text=True).stdout.strip().split(":")[-1]
        url = f"postgresql://postgres:pw@127.0.0.1:{port}/postgres"

        async def ready():
            for _ in range(60):
                try:
                    c = await asyncpg.connect(url)
                    await c.execute(SCHEMA)
                    await c.close()
                    return
                except Exception:
                    await asyncio.sleep(0.5)
            raise RuntimeError("postgres did not start")

        asyncio.run(ready())
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.fixture
def pg(pg_url, monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "pg")
    monkeypatch.setenv("DATABASE_URL", pg_url)
    from app.db import _pg
    _pg._types.clear()
    return pg_url


def run(coro):
    """Each test loop gets its own pool; close it before the loop ends."""
    from app.db import close_db

    async def go():
        try:
            return await coro
        finally:
            await close_db()
    return asyncio.run(go())


def test_shapes_and_filters_match_rest(pg):
    from app.db import appointments, core
    lid = str(uuid.uuid4())

    async def go():
        row = await appointments.insert_appointment({
            "lead_id": lid, "tebra_appointment_id": "37018", "appointment_date": "2026-12-02",
            "appointment_time": "07:00", "status": "scheduled", "patient_phone": "+19495550100",
            "practice_id": None, "tebra_provider_id": 3114, "location": "Rausch PT - Mission Viejo"})
        assert isinstance(row["id"], str) and row["appointment_date"] == "2026-12-02"
        assert row["appointment_time"] == "07:00:00" and row["created_at"].endswith("+00:00")
        got = await appointments.fetch_upcoming_by_phones(["+19495550100", "9495550100"], "2026-12-01")
        assert [g["id"] for g in got] == [row["id"]]
        assert await appointments.fetch_ids_for_tebra(["37018", "nope"]) == {"37018": row["id"]}
        assert await appointments.find_v1_booking_by_lead(lid, "2026-12-02", "07:00") is not None
        day = await appointments.fetch_v2_bookings_for_day(3114, "2026-12-02", lead_id=lid)
        assert len(day) == 1
        assert await appointments.update_appointment(row["id"], {"status": "cancelled"}) is True
        assert await appointments.fetch_by_id(row["id"], "status") == {"status": "cancelled"}
        assert await core.select("appointments", [core.in_("status", ("scheduled",))]) == []
    run(go())


def test_claim_and_atomic_metadata_merge(pg):
    from app.db import core, leads

    async def go():
        row = (await core.insert("leads", {"full_name": "T", "queue_status": "new", "metadata": {"keep": 1}}))[0]
        lid = row["id"]
        assert row["metadata"] == {"keep": 1}
        assert await leads.claim_lead(lid, "new", {"queue_status": "in_progress"}) is True
        assert await leads.claim_lead(lid, "new", {"queue_status": "in_progress"}) is False   # bug 3
        # two concurrent merges must both survive (bug 7)
        await asyncio.gather(leads.update_lead_with_metadata(lid, {"lead_outcome": "booked"}, {"a": 1}),
                             leads.update_lead_with_metadata(lid, {}, {"b": 2}))
        got = await leads.fetch_lead(lid, "id,metadata,lead_outcome,updated_at")
        assert got["metadata"] == {"keep": 1, "a": 1, "b": 2} and got["lead_outcome"] == "booked"
        await core.update("leads", [core.eq("id", lid)], {"queue_status": "message_sent",
                                                           "sms_sent_at": "2026-12-01T00:00:00+00:00"})
        groups = await leads.fetch_call_candidates(10, datetime(2026, 12, 6, tzinfo=timezone.utc))
        assert [r["id"] for r in groups["message_sent"]] == [lid]
    run(go())


def test_notifications_claim_pending(pg):
    from app.db import notifications

    async def go():
        a = await notifications.insert({"vapi_call_id": "c1", "status": "pending", "channel": "sms",
                                        "notification_type": "sms_appointment_booked", "payload": {"to": "x"}})
        assert a["payload"] == {"to": "x"}
        assert await notifications.queued_exists("c1", None, "sms_appointment_booked") is False   # eq null never matches
        rows = await notifications.claim_pending_for_call("c1")
        assert [r["id"] for r in rows] == [a["id"]] and rows[0]["status"] == "processing"
        assert await notifications.claim_pending_for_call("c1") == []
    run(go())


def test_calendar_window_replace_and_retention(pg):
    from app.db import calendar

    async def go():
        t0 = datetime(2026, 12, 7, 16, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 7, 17, tzinfo=timezone.utc)
        await calendar.insert_tebra_appointment({"tebra_appointment_id": "5LGN", "tebra_provider_id": 3114,
                                                 "tebra_location_id": 29, "start_at": t0, "end_at": t1,
                                                 "duration_minutes": 60})
        rows = await calendar.get_tebra_appointments(t0, t1, provider_ids=[3114])
        assert len(rows) == 1 and rows[0]["tebra_appointment_ref"] == "5LGN" and rows[0]["source"] == "ai_booking"
        assert await calendar.delete_tebra_appointment("5LGN") == 1
        log_id = await calendar.start_sync_log("2026-12-06", "2026-12-20")
        await calendar.finish_sync_log(log_id, 5, True)
        assert await calendar.delete_sync_logs_before(datetime(2000, 1, 1, tzinfo=timezone.utc)) == 0
        assert await calendar.delete_sync_logs_before(datetime(2100, 1, 1, tzinfo=timezone.utc)) == 1
    run(go())
