"""Schedulers: bug 2 (failed call START -> manual_follow_up, never re-queued), bug 3 (conditional claim),
leads-sms batched dedupe, DB round trips per run. No network: app/db + Vapi/Twilio senders are faked."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import scheduler_leads as sl
import scheduler_leads_sms as sms_sched

NOW = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(hours=2)).isoformat()


def _lead(lid, status, **kw):
    return {"id": lid, "queue_status": status, "full_name": "Test Person", "phone": "9495550100",
            "service_of_interest": "pt", "preferred_location": "Dana Point", "call_attempts": 0,
            "created_at": OLD, "updated_at": OLD, "sms_sent_at": OLD, "notes": None, **kw}


@pytest.fixture
def leads_env(monkeypatch):
    st = {"db_calls": 0, "claims": [], "updates": [], "calls": [], "claim_ok": True, "vapi": ({"id": "v1"}, None),
          "groups": {"new": [], "in_progress": [], "follow_up": [], "message_sent": []}}

    async def candidates(batch, now):
        st["db_calls"] += 1
        return st["groups"]

    async def claim(lead_id, expected, data):
        st["db_calls"] += 1
        st["claims"].append((lead_id, expected, data))
        return st["claim_ok"](lead_id) if callable(st["claim_ok"]) else st["claim_ok"]

    async def update(lead_id, data, rid="?"):
        st["db_calls"] += 1
        st["updates"].append((lead_id, data))
        return True

    async def vapi(assistant_id, phone, variable_values):
        st["calls"].append(variable_values["lead_id"])
        return st["vapi"]

    async def no_sleep(_):
        return None

    monkeypatch.setattr(sl.db_leads, "fetch_call_candidates", candidates)
    monkeypatch.setattr(sl.db_leads, "claim_lead", claim)
    monkeypatch.setattr(sl.db_leads, "update_lead", update)
    monkeypatch.setattr(sl, "trigger_vapi_call", vapi)
    monkeypatch.setattr(sl.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(sl, "db_env_ok", lambda: True)
    monkeypatch.setattr(sl, "VAPI_API_KEY", "k")
    monkeypatch.setattr(sl, "VAPI_OUTBOUND_LEAD_ASSISTANT_ID", "a")
    monkeypatch.setattr(sl, "VAPI_PHONE_NUMBER_ID", "p")
    monkeypatch.setattr(sl, "LEADS_TEST_POLL_SECONDS", 20)      # skip the office-hours gate
    monkeypatch.setattr(sl, "now_utc", lambda: NOW)
    return st


def test_failed_call_start_goes_to_manual_follow_up_with_note(leads_env):
    leads_env["groups"]["message_sent"] = [_lead("L1", "message_sent", notes="from form")]
    leads_env["vapi"] = (None, "vapi status=400 bad number")
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["claims"][0][:2] == ("L1", "message_sent")
    assert len(leads_env["updates"]) == 1
    lid, data = leads_env["updates"][0]
    assert lid == "L1" and data["queue_status"] == "manual_follow_up"
    assert data["notes"] == "from form\n[call_start_failed] vapi status=400 bad number"
    # never re-queued to new / message_sent
    assert all(d.get("queue_status") not in ("new", "message_sent") for _, d in leads_env["updates"])


def test_failed_call_start_note_without_existing_notes(leads_env):
    leads_env["groups"]["new"] = [_lead("L2", "new")]
    leads_env["vapi"] = (None, "exception ConnectTimeout")
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["updates"][0][1]["notes"] == "[call_start_failed] exception ConnectTimeout"


def test_claim_is_conditional_on_read_status_and_lost_claim_skips(leads_env):
    leads_env["groups"]["new"] = [_lead("A", "new")]
    leads_env["groups"]["follow_up"] = [_lead("B", "follow_up", callback_requested_at=OLD)]
    leads_env["claim_ok"] = lambda lid: lid == "B"          # A was taken by someone else
    asyncio.run(sl.job_call_new_leads())
    assert [(c[0], c[1]) for c in leads_env["claims"]] == [("A", "new"), ("B", "follow_up")]
    assert leads_env["claims"][0][2]["queue_status"] == "in_progress"
    assert leads_env["calls"] == ["B"] and leads_env["updates"] == []


def test_success_and_round_trips(leads_env):
    leads_env["groups"]["new"] = [_lead("A", "new"), _lead("C", "new")]
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == ["A", "C"]
    # 1 candidates call (= 4 parallel GETs, see test_db_rest) + 1 claim per lead
    assert leads_env["db_calls"] == 3


def test_pick_leads_keeps_old_eligibility_rules():
    fresh = (NOW - timedelta(seconds=10)).isoformat()
    groups = {"new": [_lead("new_old", "new"), _lead("new_fresh", "new", created_at=fresh)],
              "in_progress": [_lead("ip_stale", "in_progress"), _lead("ip_recent", "in_progress", updated_at=fresh)],
              "follow_up": [_lead("fu", "follow_up")],
              "message_sent": [_lead("ms_old", "message_sent"), _lead("ms_fresh", "message_sent", sms_sent_at=fresh)]}
    assert [l["id"] for l in sl.pick_leads(groups, NOW)] == ["new_old", "ip_stale", "fu", "ms_old"]


def test_invalid_phone_goes_manual_without_call(leads_env):
    leads_env["groups"]["new"] = [_lead("X", "new", phone="12")]
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == []
    assert leads_env["claims"][0][2]["queue_status"] == "manual_follow_up"


# ─── intro SMS scheduler ─────────────────────────────────────────────────────

@pytest.fixture
def sms_env(monkeypatch):
    st = {"db_calls": 0, "sent": [], "updates": [], "inserts": [], "already": {"L2"}}

    async def new_leads(batch):
        st["db_calls"] += 1
        return [_lead("L1", "new"), _lead("L2", "new"), _lead("L3", "new")]

    async def already(ids, typ):
        st["db_calls"] += 1
        return st["already"]

    async def insert(row):
        st["db_calls"] += 1
        st["inserts"].append(row)
        return row

    async def msg(row):
        st["db_calls"] += 1
        return True

    async def update(lead_id, data, rid="?"):
        st["db_calls"] += 1
        st["updates"].append((lead_id, data))
        return True

    async def twilio(to, body):
        st["sent"].append(to)
        return True, "SM1", None

    monkeypatch.setattr(sms_sched.db_leads, "fetch_new_leads", new_leads)
    monkeypatch.setattr(sms_sched.db_notifications, "lead_ids_already_sent", already)
    monkeypatch.setattr(sms_sched.db_notifications, "insert", insert)
    monkeypatch.setattr(sms_sched.db_sms, "insert_message", msg)
    monkeypatch.setattr(sms_sched.db_leads, "update_lead", update)
    monkeypatch.setattr(sms_sched, "twilio_send_sms", twilio)
    monkeypatch.setattr(sms_sched, "DRY_RUN", False)
    return st


def test_intro_sms_batched_dedupe(sms_env):
    asyncio.run(sms_sched.poll_once())
    assert len(sms_env["sent"]) == 2                               # L2 already had one
    assert {u[0] for u in sms_env["updates"]} == {"L1", "L3"}
    assert all(u[1]["queue_status"] == "message_sent" for u in sms_env["updates"])
    assert sms_env["inserts"][0]["sent_at"].endswith("+00:00")       # bug 11


def test_intro_sms_dedupe_error_sends_nothing(sms_env):
    sms_env["already"] = None
    asyncio.run(sms_sched.poll_once())
    assert sms_env["sent"] == [] and sms_env["db_calls"] == 2


def test_intro_sms_idle_poll_is_one_query(monkeypatch, sms_env):
    async def none(batch):
        sms_env["db_calls"] += 1
        return []
    monkeypatch.setattr(sms_sched.db_leads, "fetch_new_leads", none)
    asyncio.run(sms_sched.poll_once())
    assert sms_env["db_calls"] == 1



# ─── round 2: sync back-off, service-key check, LOG_FILE, poll warning ──────

def test_tebra_sync_backs_off_and_retries_failed_chunk(monkeypatch):
    from app.services import tebra_sync
    calls, sleeps, written = [], [], []
    results = [{"ok": False, "error_message": "IsError", "rows": []}, {"ok": True, "rows": []},   # chunk 1: retry ok
               {"ok": False, "error_message": "IsError", "rows": []},
               {"ok": False, "error_message": "IsError", "rows": []}]                           # chunk 2: fails twice

    async def get(d0, d1, rid="?"):
        calls.append((d0, d1))
        return results.pop(0)

    async def sleep(s):
        sleeps.append(s)

    async def noop(*a, **k):
        written.append(a)
        return 1

    monkeypatch.setattr(tebra_sync, "call_tebra_get_practice_appointments", get)
    monkeypatch.setattr(tebra_sync.asyncio, "sleep", sleep)
    for fn in ("start_sync_log", "finish_sync_log", "replace_tebra_window"):
        monkeypatch.setattr(tebra_sync.calendar_store, fn, noop)
    res = asyncio.run(tebra_sync.sync_window(0, 13))          # 2 chunks of 7 days
    assert len(calls) == 4 and calls[0] == calls[1] and calls[2] == calls[3]
    assert sleeps == [tebra_sync.FAIL_BACKOFF_SECONDS] * 3
    assert res["chunks_ok"] == 1 and res["chunks_failed"] == 1


def test_check_server_key_logs_error(monkeypatch):
    from app.db import check_server_key

    class L:
        def __init__(self):
            self.errors = []

        def error(self, msg, *a):
            self.errors.append(msg)

    log = L()
    monkeypatch.setenv("DB_BACKEND", "rest")
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    assert check_server_key(log) is False and "SUPABASE_SERVICE_ROLE_KEY" in log.errors[0]
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "x")
    assert check_server_key(log) is True and len(log.errors) == 1


def test_setup_file_logger_uses_log_file_env(monkeypatch, tmp_path):
    import logging
    from app.core import logger as lg
    monkeypatch.setattr(lg, "LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_FILE", "svc_x.log")
    name = "test_logfile_env_logger"
    lgr = lg.setup_file_logger(name)
    try:
        assert lgr.handlers[0].baseFilename.endswith("svc_x.log")
        assert lgr.handlers[0].maxBytes == lg.LOG_MAX_BYTES
    finally:
        for h in list(lgr.handlers):
            h.close()
            lgr.removeHandler(h)
        logging.Logger.manager.loggerDict.pop(name, None)


def test_intro_poll_warns_when_not_below_grace(monkeypatch):
    warned = []
    monkeypatch.setattr(sms_sched, "POLL_SECONDS", 60)
    monkeypatch.setattr(sms_sched, "NEW_LEAD_SMS_GRACE_SECONDS", 60)
    monkeypatch.setattr(sms_sched.logger, "warning", lambda msg, *a: warned.append(msg))
    monkeypatch.setattr(sms_sched, "check_server_key", lambda log: True)
    for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("DB_BACKEND", "rest")
    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_API_KEY", "x")

    async def stop(*a, **k):
        raise asyncio.CancelledError

    monkeypatch.setattr(sms_sched, "poll_once", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sms_sched.main())
    assert any("GRACE" in w for w in warned)
