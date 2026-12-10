"""app/db/sms.py + sms_threads.py + SMS additions to leads/call_logs/appointments on the REST backend:
exact PostgREST requests (MockTransport) and the never-raise / pre-011 retry rules (U19, U20 rest)."""

import asyncio

import pytest

import app.core.http as http
from app.db import appointments, call_logs, core, leads, sms, sms_threads
from tests.test_db_rest import FakeSupabase, mock_client

PHONE = "+17145550123"


@pytest.fixture
def sb(monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "rest")
    fake = FakeSupabase()
    client = mock_client(fake.handler)
    monkeypatch.setattr(http, "get_client", lambda name="generic": client)
    core.reset_stats()
    return fake


def run(coro):
    return asyncio.run(coro)


def test_insert_inbound_new_and_duplicate(sb):
    sb.replies = [(200, []), (201, [{"id": "m1"}]), (200, [{"id": "m1"}])]
    row = {"phone_number": PHONE, "message": "hi", "twilio_sid": "SM1"}
    assert run(sms.insert_inbound(row)) == "new"
    assert sb.q(0) == [("select", "id"), ("twilio_sid", "eq.SM1"), ("limit", "1")]
    body = sb.body(1)
    assert body["direction"] == "inbound" and body["role"] == "user" and body["status"] == "received"
    assert run(sms.insert_inbound(row)) == "duplicate"


def test_insert_inbound_unique_violation_is_duplicate(sb):
    sb.replies = [(200, []), (409, {"code": "23505", "message": "duplicate key"})]
    assert run(sms.insert_inbound({"phone_number": PHONE, "message": "hi", "twilio_sid": "SM1"})) == "duplicate"


def test_insert_inbound_error(sb):
    sb.replies = [(200, []), (500, {"code": "XX000", "message": "boom"})]
    assert run(sms.insert_inbound({"phone_number": PHONE, "message": "hi", "twilio_sid": "SM1"})) == "error"


def test_u19_missing_column_retry_once_without_new_keys(sb):
    sb.replies = [(400, {"code": "PGRST204", "message": "Could not find the 'meta' column"}),
                  (201, [{"id": "o1", "phone_number": PHONE}])]
    got = run(sms.insert_outbound({"phone_number": PHONE, "message": "hello", "status": "sending",
                                   "meta": {"rid": "x"}, "intent": "elliot"}))
    assert got["id"] == "o1" and got["status"] == "sending"
    assert "status" in sb.body(0) and "meta" in sb.body(0)
    assert "status" not in sb.body(1) and "meta" not in sb.body(1) and sb.body(1)["intent"] == "elliot"
    assert len(sb.requests) == 2


def test_u19_old_scheduler_insert_unchanged(sb):
    """insert_message keeps the exact old payload (no new keys added) and one request."""
    sb.replies = [(201, [])]
    row = {"phone_number": PHONE, "lead_id": "L1", "appointment_id": None, "practice_id": None, "role": "assistant",
           "message": "intro", "direction": "outbound", "intent": None, "twilio_sid": "SMx"}
    assert run(sms.insert_message(row)) is True
    assert sb.body(0) == row and len(sb.requests) == 1


def test_u19_other_error_no_retry(sb):
    sb.replies = [(500, {"code": "XX000", "message": "down"})]
    assert run(sms.insert_outbound({"phone_number": PHONE, "message": "x", "status": "sending"})) is None
    assert len(sb.requests) == 1


def test_set_status_and_pre011_fallback(sb):
    sb.replies = [(204, None)]
    assert run(sms.set_status("o1", "recorded", "REC-1")) is True
    assert sb.q(0) == [("id", "eq.o1")] and sb.body(0) == {"status": "recorded", "twilio_sid": "REC-1"}
    sb.replies = [(400, {"code": "PGRST204", "message": "no status"}), (204, None)]
    assert run(sms.set_status("o1", "sent", "SM2")) is True
    assert sb.body(-1) == {"twilio_sid": "SM2"}


def test_recent_messages_oldest_first_and_pre011_columns(sb):
    sb.replies = [(200, [{"id": "2", "created_at": "b"}, {"id": "1", "created_at": "a"}])]
    got = run(sms.recent_messages(PHONE, 20))
    assert [m["id"] for m in got] == ["1", "2"]
    q = dict(sb.q(0))
    assert q["select"] == sms.COLS_MSG and q["order"] == "created_at.desc" and q["limit"] == "20"
    assert q["phone_number"].startswith("in.(") and "7145550123" in q["phone_number"]
    sb.replies = [(400, {"code": "42703", "message": "column meta does not exist"}), (200, [{"id": "1"}])]
    got = run(sms.recent_messages(PHONE))
    assert got == [{"id": "1", "meta": None}] and dict(sb.q(-1))["select"] == sms.COLS_MSG_OLD


def test_inbound_after_and_count(sb):
    sb.replies = [(200, [{"id": "1"}]), (200, [{"id": "a"}, {"id": "b"}])]
    assert run(sms.inbound_after(PHONE, "2026-12-09T18:00:00+00:00")) == [{"id": "1"}]
    q = sb.q(0)
    assert ("direction", "eq.inbound") in q and ("created_at", "gt.2026-12-09T18:00:00+00:00") in q
    assert ("order", "created_at.asc") in q
    assert run(sms.count_inbound_since(PHONE, "2026-12-09T17:58:00+00:00")) == 2
    assert ("created_at", "gte.2026-12-09T17:58:00+00:00") in sb.q(1)


def test_recent_inbound_phones(sb):
    sb.replies = [(200, [{"phone_number": "+17145550123"}, {"phone_number": "9495550100"}])]
    got = run(sms.recent_inbound_phones(["+17145550123", "+19495550100", "+13105550000"], "2026-12-09T17:30:00Z"))
    assert got == {"+17145550123", "+19495550100"}
    sb.replies = [(500, {"code": "XX000"})]
    assert run(sms.recent_inbound_phones(["+17145550123"], "x")) is None
    assert run(sms.recent_inbound_phones([], "x")) == set()


def test_link_phone_to_lead(sb):
    sb.replies = [(200, [{"id": "1"}, {"id": "2"}])]
    assert run(sms.link_phone_to_lead(PHONE, "L1")) == 2
    assert sb.requests[0].method == "PATCH" and ("lead_id", "is.null") in sb.q(0) and sb.body(0) == {"lead_id": "L1"}


def test_stale_sending_pre011_empty(sb):
    sb.replies = [(400, {"code": "42703", "message": "status"})]
    assert run(sms.stale_sending("2026-12-09T18:00:00Z")) == []


# ─── sms_threads ─────────────────────────────────────────────────────────────

def test_touch_inbound_new_thread_upsert(sb):
    sb.replies = [(200, []), (201, [{"phone": PHONE, "pending_seq": 1}])]
    got = run(sms_threads.touch_inbound(PHONE, "L1", "2026-12-09T18:00:00+00:00", 15, 60))
    assert got["pending_seq"] == 1
    assert sb.requests[1].method == "POST" and ("on_conflict", "phone") in sb.q(1)
    assert "merge-duplicates" in sb.requests[1].headers["prefer"]
    b = sb.body(1)
    assert b["pending_seq"] == 1 and b["lead_id"] == "L1"
    assert b["pending_reply_at"] == "2026-12-09T18:00:15+00:00" and b["pending_since"] == "2026-12-09T18:00:00+00:00"


def test_touch_inbound_caps_at_max(sb):
    sb.replies = [(200, [{"phone": PHONE, "pending_seq": 4, "pending_since": "2026-12-09T18:00:00+00:00",
                          "pending_reply_at": "2026-12-09T18:00:50+00:00", "lead_id": "L1"}]), (201, [{}])]
    run(sms_threads.touch_inbound(PHONE, "L2", "2026-12-09T18:00:50+00:00", 15, 60))
    b = sb.body(1)
    assert b["pending_seq"] == 5 and b["pending_reply_at"] == "2026-12-09T18:01:00+00:00" and "lead_id" not in b


def test_claim_finish_requests(sb):
    sb.replies = [(200, [{"phone": PHONE}])]
    assert run(sms_threads.claim(PHONE, 3, "2026-12-09T18:02:00+00:00", now_iso="2026-12-09T18:00:00+00:00"))
    q = sb.q(0)
    assert ("pending_seq", "eq.3") in q
    assert ("or", "(processing_until.is.null,processing_until.lt.2026-12-09T18:00:00+00:00)") in q
    sb.replies = [(200, [])]
    assert run(sms_threads.claim(PHONE, 3, "x")) is False
    # finish: conditional clear matched nothing (newer text) -> plain update without clearing
    sb.replies = [(200, []), (204, None)]
    assert run(sms_threads.finish(PHONE, 3, "2026-12-09T18:00:00+00:00", clear_pending=True))
    assert "pending_reply_at" in sb.body(-2) and "pending_reply_at" not in sb.body(-1)
    assert sb.body(-1)["replied_upto"] == "2026-12-09T18:00:00+00:00"


def test_threads_missing_table_returns_none(sb):
    sb.replies = [(404, {"code": "PGRST205", "message": "Could not find the table"})] * 6
    assert run(sms_threads.get(PHONE)) is None
    assert run(sms_threads.touch_inbound(PHONE, None, "2026-12-09T18:00:00+00:00", 15, 60)) is None
    assert run(sms_threads.fetch_due("2026-12-09T18:00:00+00:00")) == []
    assert run(sms_threads.set_opt_out(PHONE, True)) is False


def test_fetch_due_request(sb):
    sb.replies = [(200, [{"phone": PHONE}])]
    run(sms_threads.fetch_due("2026-12-09T18:00:00+00:00", limit=50))
    q = sb.q(0)
    assert ("pending_reply_at", "not.is.null") in q and ("pending_reply_at", "lte.2026-12-09T18:00:00+00:00") in q
    assert ("order", "pending_reply_at.asc") in q and ("limit", "50") in q


# ─── leads / call_logs / appointments additions ──────────────────────────────

def test_insert_lead_and_find_columns(sb):
    sb.replies = [(201, [{"id": "L9"}]), (200, [])]
    assert run(leads.insert_lead({"full_name": "x", "email": "", "phone": PHONE})) == {"id": "L9"}
    run(leads.find_leads_by_phones([PHONE], columns="id,metadata"))
    assert dict(sb.q(1))["select"] == "id,metadata"
    sb.replies = [(500, {"code": "XX000"})]
    assert run(leads.insert_lead({"full_name": "x"})) is None


def test_call_logs_recent_for_lead(sb):
    sb.replies = [(200, [{"created_at": "t", "outcome": "no_answer", "notes": "s", "call_status": "customer-busy"}])]
    got = run(call_logs.fetch_recent_for_lead("L1"))
    assert got == [{"created_at": "t", "outcome": "no_answer", "summary": "s", "ended_reason": "customer-busy"}]
    q = sb.q(0)
    assert ("lead_id", "eq.L1") in q and ("order", "created_at.desc") in q and ("limit", "3") in q


def test_appointments_past_by_phones(sb):
    sb.replies = [(200, [{"id": "A1"}])]
    assert run(appointments.fetch_past_by_phones([PHONE], "2026-12-09")) == [{"id": "A1"}]
    q = sb.q(0)
    assert ("appointment_date", "lt.2026-12-09") in q and ("status", "neq.cancelled") in q
    assert ("order", "appointment_date.desc,appointment_time.desc") in q and ("limit", "5") in q
