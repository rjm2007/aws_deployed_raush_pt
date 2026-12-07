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
create table call_logs (
  id uuid primary key default gen_random_uuid(), lead_id uuid, called_at timestamptz default now(), call_status text,
  vapi_call_id text constraint call_logs_vapi_call_id_unique unique, duration_seconds int,
  created_at timestamptz default now(), call_type text, call_direction text, outcome text, notes text,
  appointment_id uuid, practice_id uuid, structured_output jsonb,
  transcript jsonb, started_at timestamptz, ended_at timestamptz);
create table inbound_calls (
  id uuid primary key default gen_random_uuid(), call_id text not null unique, crm_status text not null,
  appointment_id uuid, started_at timestamptz, ended_at timestamptz, duration_seconds int, route text, notes text,
  practice_id uuid, created_at timestamptz not null default now(), updated_at timestamptz not null default now(),
  caller_name text, caller_number text, location text, transcript jsonb);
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


# ─── call transcripts (migration 009) ────────────────────────────────────────

_T = [{"role": "agent", "text": "Hi ¿qué tal? 🙂", "t": 0.5}, {"role": "patient", "text": "Hello", "t": None}]


def test_t10_transcripts_roundtrip_backfill_helpers(pg):
    from app.db import call_logs, core, inbound_calls
    from app.services import supabase_service

    async def go():
        assert await supabase_service._insert_call_log(
            "r", None, "11111111-0000-0000-0000-000000000001", "customer-ended-call", 60, "outbound_new_lead",
            transcript=_T, started_at="2026-12-01T17:00:00Z", ended_at="2026-12-01T17:01:00.5Z") is True
        assert await supabase_service._insert_call_log(
            "r", None, "11111111-0000-0000-0000-000000000002", "x", 5, "outbound_new_lead") is True
        missing = await call_logs.fetch_missing_transcripts(10)
        assert [m["vapi_call_id"] for m in missing] == ["11111111-0000-0000-0000-000000000002"]
        assert set(missing[0]) == {"id", "vapi_call_id", "duration_seconds", "started_at", "ended_at", "created_at"}
        assert await call_logs.fetch_missing_transcripts(10, "2100-01-01T00:00:00+00:00") == []
        rid = missing[0]["id"]
        assert await call_logs.fill_transcript(rid, {"transcript": _T, "started_at": "2026-12-01T17:00:00Z"}) is True
        assert await call_logs.fill_transcript(rid, {"transcript": [{"role": "agent", "text": "x", "t": 1}]}) is False
        rows = await core.select("call_logs", [core.eq("id", rid)], "transcript,started_at")
        assert rows == [{"transcript": _T, "started_at": "2026-12-01T17:00:00+00:00"}]
        assert await call_logs.fetch_missing_transcripts(10) == []

        # inbound: webhook upsert saves it, a later status-tool upsert (no transcript key) keeps it
        row, err = await supabase_service.supabase_upsert_inbound_call(
            {"call_id": "ic1", "crm_status": "follow_up", "transcript": _T})
        assert err is None and row["transcript"] == _T
        row, err = await supabase_service.supabase_upsert_inbound_call({"call_id": "ic1", "crm_status": "complete"})
        assert err is None and row["crm_status"] == "complete" and row["transcript"] == _T
        await supabase_service.supabase_upsert_inbound_call({"call_id": "ic2", "crm_status": "follow_up"})
        missing = await inbound_calls.fetch_missing_transcripts(10)
        assert [m["call_id"] for m in missing] == ["ic2"]
        assert await inbound_calls.fill_transcript(missing[0]["id"], {"transcript": _T}) is True
        assert await inbound_calls.fill_transcript(missing[0]["id"], {"transcript": _T}) is False
    run(go())


def test_t10_missing_transcripts_keyset_paging(pg):
    """`before` = last row's (created_at, id) walks every candidate exactly once, ties on created_at included."""
    from app.db import call_logs, core, inbound_calls

    async def go():
        same = "2026-11-15T10:00:00+00:00"
        for i in range(5):
            await core.insert("call_logs", {"vapi_call_id": f"55555555-0000-0000-0000-00000000000{i}",
                                            "call_status": "x", "created_at": same if i < 3 else f"2026-11-1{i}T09:00:00Z"})
            await core.insert("inbound_calls", {"call_id": f"page-{i}", "crm_status": "follow_up",
                                                "created_at": same if i < 3 else f"2026-11-1{i}T09:00:00Z"})
        for mod, key in ((call_logs, "vapi_call_id"), (inbound_calls, "call_id")):
            seen, before = [], None
            while True:
                page = await mod.fetch_missing_transcripts(2, "2026-11-01T00:00:00Z", before)
                if not page:
                    break
                seen += [r[key] for r in page]
                before = (page[-1]["created_at"], page[-1]["id"])
            assert len(seen) == len(set(seen))
            assert sum(1 for k in seen if k.startswith(("55555555", "page-"))) == 5
    run(go())


def test_t10_nul_transcript_never_drops_the_row(pg):
    """Real Postgres rejects \\u0000 in jsonb (22P05): the extractor strips it, and if a bad transcript still
    reaches the DB the call_log / inbound row is saved without it."""
    from app.db import core
    from app.services import supabase_service
    from app.services.call_transcript import extract_transcript

    bad = [{"role": "patient", "text": "a\x00b", "t": 1.0}]
    cleaned = extract_transcript({"messages": [{"role": "user", "message": "a\x00b"}]})

    async def go():
        # outbound: raw NUL -> retry without transcript, times kept; cleaned -> saved as is
        assert await supabase_service._insert_call_log(
            "r", None, "44444444-0000-0000-0000-000000000001", "x", 5, "outbound_new_lead",
            transcript=bad, started_at="2026-12-01T17:00:00Z") is True
        assert await supabase_service._insert_call_log(
            "r", None, "44444444-0000-0000-0000-000000000002", "x", 5, "outbound_new_lead", transcript=cleaned) is True
        rows = await core.select("call_logs", [core.eq("vapi_call_id", "44444444-0000-0000-0000-000000000001")],
                                 "transcript,started_at")
        assert rows == [{"transcript": None, "started_at": "2026-12-01T17:00:00+00:00"}]
        rows = await core.select("call_logs", [core.eq("vapi_call_id", "44444444-0000-0000-0000-000000000002")],
                                 "transcript")
        assert rows == [{"transcript": [{"role": "patient", "text": "ab", "t": None}]}]
        # inbound: same
        row, err = await supabase_service.supabase_upsert_inbound_call(
            {"call_id": "ic-nul", "crm_status": "follow_up", "transcript": bad})
        assert err is None and row["call_id"] == "ic-nul" and row["transcript"] is None
        row, err = await supabase_service.supabase_upsert_inbound_call({"call_id": "ic-ok", "crm_status": "follow_up", "transcript": cleaned})
        assert err is None and row["transcript"] == cleaned
    run(go())


def test_t10_retry_when_migration_not_applied(pg):
    """DB without the 009 columns: call_log + inbound rows still save (transcript dropped)."""
    from app.db import _pg
    from app.services import supabase_service

    async def ddl(sql):
        c = await asyncpg.connect(pg)
        try:
            await c.execute(sql)
        finally:
            await c.close()

    asyncio.run(ddl("alter table call_logs drop column transcript, drop column started_at, drop column ended_at;"
                    "alter table inbound_calls drop column transcript"))
    _pg._types.clear()
    try:
        async def go():
            assert await supabase_service._insert_call_log(
                "r", None, "22222222-0000-0000-0000-000000000001", "x", 5, "outbound_new_lead",
                transcript=_T, started_at="2026-12-01T17:00:00Z") is True
            row, err = await supabase_service.supabase_upsert_inbound_call(
                {"call_id": "ic-old", "crm_status": "follow_up", "transcript": _T})
            assert err is None and row["call_id"] == "ic-old" and "transcript" not in row
        run(go())
    finally:
        asyncio.run(ddl("alter table call_logs add column transcript jsonb, add column started_at timestamptz,"
                        " add column ended_at timestamptz; alter table inbound_calls add column transcript jsonb"))
        _pg._types.clear()


def test_t10_stale_type_cache_after_migration_still_logs(pg):
    """Column cache read before 009 (jsonb cast as text -> 42804): the row still saves, without the transcript."""
    from app.db import _pg
    from app.services import supabase_service

    async def go():
        types = dict(await _pg.column_types("call_logs"))
        types.pop("transcript")
        _pg._types["call_logs"] = types   # what a process started before the migration would hold
        assert await supabase_service._insert_call_log(
            "r", None, "33333333-0000-0000-0000-000000000001", "x", 5, "outbound_new_lead", transcript=_T) is True
    run(go())
    _pg._types.clear()
