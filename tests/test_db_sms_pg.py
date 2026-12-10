"""SMS db functions on the pg backend against a throwaway docker postgres:16 (U20 pg).
Runs BEFORE migration 011 (store-only behaviour), then applies migrations/011_sms_agent.sql twice (idempotent)
and checks shapes / unique sid / thread claim-finish. Skipped without docker or asyncpg. Never touches a real DB."""

import asyncio
import os
import shutil
import subprocess
import uuid

import pytest

asyncpg = pytest.importorskip("asyncpg")

if os.getenv("SKIP_PG_TESTS") or not shutil.which("docker") or subprocess.run(
        ["docker", "info"], capture_output=True).returncode != 0:
    pytest.skip("docker not available (or SKIP_PG_TESTS=1)", allow_module_level=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATION = os.path.join(ROOT, "migrations", "011_sms_agent.sql")
PHONE = "+17145550123"

SCHEMA = """
create extension if not exists pgcrypto;
create table leads (
  id uuid primary key default gen_random_uuid(), full_name text not null, email text not null, phone text not null,
  queue_status text, lead_outcome text, metadata jsonb default '{}'::jsonb, source_campaign text,
  sms_sent_at timestamptz, created_at timestamptz default now(), updated_at timestamptz default now(),
  service_of_interest text, preferred_location text, tebra_patient_id text, notes text, call_attempts int default 0);
create table sms_conversations (
  id uuid default gen_random_uuid() not null primary key, phone_number text not null, lead_id uuid,
  appointment_id uuid, practice_id uuid, role text not null, message text not null,
  direction text default 'outbound' not null, intent text, twilio_sid text,
  created_at timestamptz default now() not null,
  constraint sms_conversations_direction_check check (direction in ('inbound','outbound')),
  constraint sms_conversations_role_check check (role in ('user','assistant')));
create index idx_sms_conv_phone_created on sms_conversations (phone_number, created_at desc);
create table call_logs (id uuid primary key default gen_random_uuid(), lead_id uuid, created_at timestamptz default now(),
  outcome text, notes text, call_status text);
create table appointments (id uuid primary key default gen_random_uuid(), lead_id uuid, tebra_appointment_id text,
  patient_name text, patient_phone text, appointment_date date, appointment_time time, location text, service text,
  status text, practice_id uuid, created_at timestamptz default now());
create function set_updated_at() returns trigger language plpgsql as $$ begin new.updated_at = now(); return new; end; $$;
"""


@pytest.fixture(scope="module")
def pg_url():
    name = f"rausch-smstest-{uuid.uuid4().hex[:8]}"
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
    from app.db import close_db

    async def go():
        try:
            return await coro
        finally:
            await close_db()
    return asyncio.run(go())


async def _sql(url, sql, *args):
    c = await asyncpg.connect(url)
    try:
        return await c.fetch(sql, *args)
    finally:
        await c.close()


def test_1_before_011_store_only(pg):
    from app.db import sms, sms_threads

    async def go():
        assert await sms.insert_inbound({"phone_number": PHONE, "message": "hi", "twilio_sid": "SMp1",
                                         "meta": {"num_media": 1}}) == "new"
        assert await sms.insert_inbound({"phone_number": PHONE, "message": "hi", "twilio_sid": "SMp1"}) == "duplicate"
        out = await sms.insert_outbound({"phone_number": PHONE, "message": "yo", "status": "sending"})
        assert out and out["id"]
        assert await sms.set_status(out["id"], "recorded", "REC-1") is True
        assert await sms_threads.get(PHONE) is None
        assert await sms_threads.touch_inbound(PHONE, None, "2026-12-09T18:00:00+00:00", 15, 60) is None
        assert await sms_threads.fetch_due("2026-12-09T18:00:00+00:00") == []
        assert await sms.stale_sending("2099-01-01T00:00:00+00:00") == []
        msgs = await sms.recent_messages(PHONE)
        assert [m["direction"] for m in msgs] == ["inbound", "outbound"] and msgs[0]["meta"] is None
        return out["id"]
    oid = run(go())
    row = asyncio.run(_sql(pg, "select twilio_sid from sms_conversations where id = $1", uuid.UUID(oid)))
    assert row[0]["twilio_sid"] == "REC-1"


def test_2_apply_011_twice(pg):
    sql = open(MIGRATION).read()

    async def go():
        c = await asyncpg.connect(pg)
        try:
            await c.execute(sql)
            await c.execute(sql)
            cols = {r["column_name"] for r in await c.fetch(
                "select column_name from information_schema.columns where table_name = 'sms_threads'")}
            idx = {r["indexname"] for r in await c.fetch("select indexname from pg_indexes where tablename like 'sms_%'")}
            return cols, idx
        finally:
            await c.close()
    cols, idx = asyncio.run(go())
    assert {"phone", "lead_id", "pending_seq", "pending_reply_at", "processing_until", "replied_upto", "opted_out",
            "needs_staff", "summary", "held_reason"} <= cols
    assert {"sms_conversations_twilio_sid_uniq", "sms_threads_pending_idx", "idx_sms_conv_phone_created"} <= idx


def test_3_after_011_shapes_and_flow(pg):
    from app.db import leads, sms, sms_threads

    async def go():
        # concurrent duplicates without the app lock: the unique index catches the loser
        outs = await asyncio.gather(*[sms.insert_inbound({"phone_number": PHONE, "message": "dup", "twilio_sid": "SMu"})
                                      for _ in range(3)])
        assert sorted(outs) == ["duplicate", "duplicate", "new"]
        assert await sms.insert_inbound({"phone_number": PHONE, "message": "b", "twilio_sid": "SMv",
                                         "meta": {"num_media": 2}}) == "new"
        msgs = await sms.inbound_after(PHONE, None)
        last = msgs[-1]
        assert last["meta"] == {"num_media": 2} and isinstance(last["id"], str)
        assert last["created_at"].endswith("+00:00")
        assert await sms.count_inbound_since(PHONE, "2000-01-01T00:00:00+00:00") == len(msgs)
        assert await sms.recent_inbound_phones(["+17145550123", "+19495550100"], "2000-01-01T00:00:00Z") == {PHONE}

        th = await sms_threads.touch_inbound(PHONE, None, "2026-12-09T18:00:00+00:00", 15, 60)
        assert th["pending_seq"] == 1 and th["pending_reply_at"].startswith("2026-12-09T18:00:15")
        th = await sms_threads.touch_inbound(PHONE, None, "2026-12-09T18:00:50+00:00", 15, 60)
        assert th["pending_seq"] == 2 and th["pending_reply_at"].startswith("2026-12-09T18:01:00")
        due = await sms_threads.fetch_due("2026-12-09T18:01:00+00:00")
        assert [d["phone"] for d in due] == [PHONE]
        now = "2026-12-09T18:01:00+00:00"
        assert await sms_threads.claim(PHONE, 1, "2026-12-09T18:03:00+00:00", now_iso=now) is False   # stale seq
        assert await sms_threads.claim(PHONE, 2, "2026-12-09T18:03:00+00:00", now_iso=now) is True
        assert await sms_threads.claim(PHONE, 2, "2026-12-09T18:03:00+00:00", now_iso=now) is False   # leased
        # a newer text during the run -> finish must not clear it
        await sms_threads.touch_inbound(PHONE, None, "2026-12-09T18:01:30+00:00", 15, 60)
        assert await sms_threads.finish(PHONE, 2, last["created_at"], clear_pending=True)
        th = await sms_threads.get(PHONE)
        assert th["pending_reply_at"] is not None and th["processing_until"] is None and th["pending_seq"] == 3
        assert th["replied_upto"] is not None
        assert await sms_threads.finish(PHONE, 3, None, clear_pending=True)
        th = await sms_threads.get(PHONE)
        assert th["pending_reply_at"] is None and th["pending_since"] is None
        assert await sms_threads.defer(PHONE, "2026-12-10T16:00:00+00:00", "quiet_hours")
        assert (await sms_threads.get(PHONE))["held_reason"] == "quiet_hours"
        assert await sms_threads.set_opt_out(PHONE, True) and (await sms_threads.get(PHONE))["opted_out"] is True
        assert await sms_threads.set_needs_staff(PHONE, "AI off")
        assert await sms_threads.save_summary(PHONE, "s", "2026-12-09T18:00:00+00:00")

        lead = await leads.insert_lead({"full_name": "Test Texter", "email": "", "phone": PHONE,
                                        "source_campaign": "sms_inbound", "queue_status": "message_sent"})
        assert lead and isinstance(lead["id"], str)
        assert await sms_threads.set_lead(PHONE, lead["id"])
        n = await sms.link_phone_to_lead(PHONE, lead["id"])
        assert n == len(msgs) + 1          # inbound rows + the pre-011 outbound row, all without lead
        assert await sms.link_phone_to_lead(PHONE, lead["id"]) == 0

        out = await sms.insert_outbound({"phone_number": PHONE, "message": "x", "status": "sending",
                                         "meta": {"rid": "r"}})
        assert out["status"] == "sending" and out["meta"] == {"rid": "r"}
        assert [r["id"] for r in await sms.stale_sending("2099-01-01T00:00:00+00:00")] == [out["id"]]
        assert await sms.set_status(out["id"], "failed")
        assert await sms.stale_sending("2099-01-01T00:00:00+00:00") == []
    run(go())


def test_4_bad_status_rejected_never_raises(pg):
    from app.db import sms
    assert run(sms.insert_outbound({"phone_number": PHONE, "message": "x", "status": "bogus"})) is None
