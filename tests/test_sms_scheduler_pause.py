"""SMS agent <-> schedulers (E3, S1-S4). A lead who is texting with Elliot is not called / not sent an intro.
S1 recent inbound text -> call paused (others still called) · S2 DB failure / missing function -> old behavior
S3 window + phone format (old text or other number -> called) · S4 intro scheduler skips phones that already texted.
No network: app/db, Vapi and Twilio are faked (fixtures reused from test_schedulers)."""

import asyncio
from datetime import timedelta

import pytest

import scheduler_leads as sl
import scheduler_leads_sms as sms_sched
from tests.test_schedulers import NOW, _lead, leads_env, sms_env  # noqa: F401  (pytest fixtures)

TEXTER = "+19495550111"


def _fake_recent(st, result):
    async def recent(phones, since_iso):
        st.setdefault("recent_calls", []).append((list(phones), since_iso))
        if isinstance(result, Exception):
            raise result
        return result
    return recent


# ─── S1: lead texted in the last 30 min -> not called, not claimed ──────────

def test_s1_recent_texter_is_not_called(monkeypatch, leads_env):
    leads_env["groups"]["message_sent"] = [_lead("T", "message_sent", phone="(949) 555-0111"), _lead("Q", "message_sent")]
    monkeypatch.setattr(sl, "SMS_PAUSE_CALL_MINUTES", 30)
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, {TEXTER}), raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == ["Q"]
    assert [c[0] for c in leads_env["claims"]] == ["Q"]        # paused lead untouched (status kept for later)
    assert leads_env["updates"] == []
    phones, since = leads_env["recent_calls"][0]
    assert phones == sorted(["+19495550100", TEXTER])           # one batched query, E.164
    assert since == (NOW - timedelta(minutes=30)).isoformat()


def test_s1_all_groups_are_paused(monkeypatch, leads_env):
    for grp in ("new", "in_progress", "follow_up", "message_sent"):
        leads_env["groups"][grp] = [_lead(grp, grp, phone=TEXTER)]
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, {TEXTER}), raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == [] and leads_env["claims"] == []


# ─── S2: DB failure / missing function -> behave exactly as before ──────────

@pytest.mark.parametrize("result", [None, RuntimeError("db down")])
def test_s2_db_failure_calls_as_before(monkeypatch, leads_env, result):
    leads_env["groups"]["message_sent"] = [_lead("T", "message_sent", phone=TEXTER), _lead("Q", "message_sent")]
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, result), raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == ["T", "Q"]


def test_s2_missing_function_calls_as_before(monkeypatch, leads_env):
    leads_env["groups"]["new"] = [_lead("A", "new", phone=TEXTER)]
    monkeypatch.delattr(sl.db_sms, "recent_inbound_phones", raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == ["A"]


def test_s2_pause_off_makes_no_query(monkeypatch, leads_env):
    leads_env["groups"]["new"] = [_lead("A", "new", phone=TEXTER)]
    monkeypatch.setattr(sl, "SMS_PAUSE_CALL_MINUTES", 0)
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, {TEXTER}), raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == ["A"] and "recent_calls" not in leads_env


def test_s2_no_candidates_no_query(monkeypatch, leads_env):
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, {TEXTER}), raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert "recent_calls" not in leads_env


# ─── S3: window + phone matching ─────────────────────────────────────────────

def test_s3_window_uses_env_minutes_and_empty_set_calls_all(monkeypatch, leads_env):
    leads_env["groups"]["follow_up"] = [_lead("F", "follow_up", phone=TEXTER)]
    monkeypatch.setattr(sl, "SMS_PAUSE_CALL_MINUTES", 45)
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, set()), raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == ["F"]
    assert leads_env["recent_calls"][0][1] == (NOW - timedelta(minutes=45)).isoformat()


def test_s3_returned_phone_format_is_normalized(monkeypatch, leads_env):
    leads_env["groups"]["new"] = [_lead("A", "new", phone="9495550111"), _lead("B", "new", phone="+19495550122")]
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, {"19495550111"}), raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == ["B"]


def test_s3_paused_lead_called_once_quiet(monkeypatch, leads_env):
    leads_env["groups"]["message_sent"] = [_lead("T", "message_sent", phone=TEXTER)]
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, {TEXTER}), raising=False)
    asyncio.run(sl.job_call_new_leads())
    assert leads_env["calls"] == []
    monkeypatch.setattr(sl.db_sms, "recent_inbound_phones", _fake_recent(leads_env, set()), raising=False)
    asyncio.run(sl.job_call_new_leads())                       # next round, texter went quiet
    assert leads_env["calls"] == ["T"]


def test_s3_env_default_is_30(monkeypatch):
    import importlib
    monkeypatch.delenv("SMS_PAUSE_CALL_MINUTES", raising=False)
    assert importlib.reload(sl).SMS_PAUSE_CALL_MINUTES == 30
    monkeypatch.setenv("SMS_PAUSE_CALL_MINUTES", "abc")
    assert importlib.reload(sl).SMS_PAUSE_CALL_MINUTES == 30
    monkeypatch.setenv("SMS_PAUSE_CALL_MINUTES", "10")
    assert importlib.reload(sl).SMS_PAUSE_CALL_MINUTES == 10
    monkeypatch.delenv("SMS_PAUSE_CALL_MINUTES")
    importlib.reload(sl)


# ─── S4: intro scheduler skips phones that already texted ────────────────────

def test_s4_intro_skipped_for_texter(monkeypatch, sms_env):
    async def new_leads(batch):
        return [_lead("L1", "new"), _lead("L3", "new", phone=TEXTER)]
    monkeypatch.setattr(sms_sched.db_leads, "fetch_new_leads", new_leads)
    monkeypatch.setattr(sms_sched.db_sms, "recent_inbound_phones", _fake_recent(sms_env, {TEXTER}), raising=False)
    asyncio.run(sms_sched.poll_once())
    assert sms_env["sent"] == ["+19495550100"]                  # only L1 got the intro
    assert len(sms_env["inserts"]) == 1                          # no notification_log row for the skip
    upd = dict(sms_env["updates"])
    assert upd["L3"]["queue_status"] == "message_sent" and upd["L3"]["sms_sent_at"].endswith("+00:00")
    assert upd["L1"]["queue_status"] == "message_sent"
    phones, _since = sms_env["recent_calls"][0]
    assert phones == sorted(["+19495550100", TEXTER])


@pytest.mark.parametrize("result", [None, RuntimeError("db down"), "missing"])
def test_s4_intro_db_failure_sends_as_before(monkeypatch, sms_env, result):
    if result == "missing":
        monkeypatch.delattr(sms_sched.db_sms, "recent_inbound_phones", raising=False)
    else:
        monkeypatch.setattr(sms_sched.db_sms, "recent_inbound_phones", _fake_recent(sms_env, result), raising=False)
    asyncio.run(sms_sched.poll_once())
    assert len(sms_env["sent"]) == 2                             # L1 + L3 (L2 already had one), unchanged


def test_s4_already_sent_lead_is_not_queried_or_touched(monkeypatch, sms_env):
    monkeypatch.setattr(sms_sched.db_sms, "recent_inbound_phones", _fake_recent(sms_env, {"+19495550100"}), raising=False)
    asyncio.run(sms_sched.poll_once())
    assert sms_env["sent"] == []                                 # same phone for L1/L3 -> both skipped
    assert {u[0] for u in sms_env["updates"]} == {"L1", "L3"}    # L2 (intro already sent) untouched


def test_s4_dry_run_writes_nothing(monkeypatch, sms_env):
    monkeypatch.setattr(sms_sched, "DRY_RUN", True)
    monkeypatch.setattr(sms_sched.db_sms, "recent_inbound_phones", _fake_recent(sms_env, {"+19495550100"}), raising=False)
    asyncio.run(sms_sched.poll_once())
    assert sms_env["sent"] == [] and sms_env["updates"] == []
