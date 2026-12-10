"""SMS agent round 2 (E-A): breaker findings #1-#5, #13, #16, #19-#21, #24 + AgentResult.opt_out contract.
Same in-memory setup as test_sms_pipeline.py (FakeCore + FakeAgent, record mode)."""

import asyncio
import re
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core import config as cfg
from app.db import leads as db_leads
from app.db import sms_threads
from app.services import twilio_service
from app.sms_agent import debounce, keywords, outbox, pipeline, quiet_hours
from tests.sms_fakes import agent_result
from tests.test_schedulers import _lead, sms_env  # noqa: F401  (pytest fixture)
from tests.test_sms_pipeline import PHONE, T0, env, form, inbound, run, settle  # noqa: F401
import scheduler_leads_sms as sms_sched

NIGHT = datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc)      # Wed 23:00 PT
EIGHT_AM = datetime(2026, 12, 10, 16, 0, 5, tzinfo=timezone.utc)


def _lead_row(env, lid="L1", **md):
    row = {"id": lid, "phone": PHONE, "full_name": "Test Person", "metadata": dict(md),
           "updated_at": T0.isoformat(), "queue_status": "message_sent"}
    env.db.rows("leads").append(row)
    return row


def _flagged(env):
    return [l for l in env.db.rows("leads") if (l.get("metadata") or {}).get("sms_needs_staff")]


def _msgs(env):
    return [r["message"] for r in env.db.outbound(PHONE)]


# ─── #2 outbox re-reads the opt-out right before sending ─────────────────────

def test_outbox_skips_when_thread_opted_out(env):
    async def go():
        await sms_threads.set_opt_out(PHONE, True)
        return await outbox.send_reply(PHONE, "hello", lead_id=None, intent=outbox.INTENT_ELLIOT, rid="r",
                                       now_utc=T0)
    assert run(go()) == "skipped"
    (row,) = env.db.outbound(PHONE)
    assert row["status"] == "skipped" and row["meta"]["skip"] == "opted_out" and env.twilio_http == []


def test_outbox_skips_when_lead_do_not_text(env):
    _lead_row(env, do_not_text=True)
    st = run(outbox.send_reply(PHONE, "hello", lead_id="L1", intent=outbox.INTENT_ELLIOT, rid="r", now_utc=T0))
    assert st == "skipped" and env.db.outbound(PHONE)[0]["meta"]["skip"] == "opted_out"


def test_outbox_exempt_and_ack_still_send(env):
    _lead_row(env, do_not_text=True)

    async def go():
        a = await outbox.send_reply(PHONE, "911", lead_id=None, intent=outbox.INTENT_AUTO, rid="r", exempt=True,
                                    now_utc=T0)
        b = await outbox.send_reply(PHONE, "ok, no more texts", lead_id=None, intent=outbox.INTENT_ELLIOT,
                                    rid="r", now_utc=T0, opt_out_ack=True)
        await sms_threads.set_opt_out(PHONE, True)
        c = await outbox.send_reply(PHONE, "late ack", lead_id=None, intent=outbox.INTENT_ELLIOT, rid="r",
                                    now_utc=T0, opt_out_ack=True)
        return a, b, c
    assert run(go()) == ("recorded", "recorded", "skipped")


def test_stop_during_run_no_row_no_send(env):
    async def behavior(phone, msgs):
        await pipeline.handle_inbound(form("STOP", sid="SMstop1"), "x", now=env.clock())
        await settle()
        return agent_result("Tuesday at 3:00 PM is open. Want it?")
    env.agent.behavior = behavior

    async def go():
        await inbound(env, "can I book next week?", sid="SMq1")
        env.clock.advance(16)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "opted_out"
    assert [r for r in env.db.outbound(PHONE) if r["intent"] == outbox.INTENT_ELLIOT] == []
    assert env.db.thread(PHONE)["pending_reply_at"] is None


def test_lead_do_not_text_blocks_worker_run(env):
    async def go():
        await inbound(env, "hi")
        _lead_row(env, "L9", do_not_text=True)
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "opted_out" and not env.agent.calls and env.db.outbound(PHONE) == []


# ─── #1 needs-staff always reaches a lead (placeholder when none) ────────────

def test_flag_staff_no_lead_creates_one_placeholder(env):
    async def go():
        await inbound(env, "hi there", sid="SMp1")
        a = await pipeline.flag_staff(PHONE, None, "AI off", "r")
        b = await pipeline.flag_staff(PHONE, None, "AI off", "r")          # same reason: no 2nd lead, no rewrite
        return a, b
    a, b = run(go())
    leads = env.db.rows("leads")
    assert len(leads) == 1 and a == b == leads[0]["id"]
    ph = leads[0]
    assert ph["full_name"] == "Unknown texter ***0123" and ph["email"] == "" and ph["phone"] == PHONE
    assert ph["queue_status"] == "manual_follow_up" and ph["lead_outcome"] == "manual"
    assert ph["source_campaign"] == "sms_inbound"
    md = ph["metadata"]
    assert md["source"] == "sms_agent" and md["placeholder"] is True and md["sms_needs_staff"]["reason"] == "AI off"
    assert env.db.inbound(PHONE)[0]["lead_id"] == ph["id"] and env.db.thread(PHONE)["lead_id"] == ph["id"]


def test_flag_staff_concurrent_one_placeholder(env):
    async def go():
        await asyncio.gather(*(pipeline.flag_staff(PHONE, None, f"r{i}", "r") for i in range(4)))
    run(go())
    assert len(env.db.rows("leads")) == 1


def test_flag_staff_same_reason_not_rewritten_new_reason_is(env):
    _lead_row(env)

    async def go():
        await pipeline.flag_staff(PHONE, "L1", "AI off", "r")
        at1 = env.db.rows("leads")[0]["metadata"]["sms_needs_staff"]["at"]
        env.clock.advance(60)
        await pipeline.flag_staff(PHONE, "L1", "AI off", "r")
        at2 = env.db.rows("leads")[0]["metadata"]["sms_needs_staff"]["at"]
        await pipeline.flag_staff(PHONE, "L1", "AI error, please reply to this text", "r")
        return at1, at2
    at1, at2 = run(go())
    assert at1 == at2
    # round 3 (R10): reasons are merged, not overwritten
    assert env.db.rows("leads")[0]["metadata"]["sms_needs_staff"]["reason"] == \
        "AI off | AI error, please reply to this text"


def test_agent_needs_staff_writes_lead_flag(env):
    _lead_row(env)
    env.agent.behavior = lambda p, m: agent_result("I'll have the front desk check.", needs_staff="billing question")

    async def go():
        await inbound(env, "question about my bill")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    assert env.db.rows("leads")[0]["metadata"]["sms_needs_staff"]["reason"] == "billing question"


def test_handoff_tool_flag_kept_placeholder_when_none(env):
    lead = _lead_row(env)
    lead["metadata"]["sms_needs_staff"] = {"reason": "call back", "at": "x", "best_time": "after 5"}
    env.agent.behavior = lambda p, m: agent_result("Front desk will reach out.", needs_staff="call back | best time: after 5",
                                                   tools=["handoff_to_staff"], side_effects=True)

    async def go():
        await inbound(env, "please call me")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    assert env.db.rows("leads")[0]["metadata"]["sms_needs_staff"]["best_time"] == "after 5"   # untouched


def test_handoff_tool_without_lead_gets_placeholder(env):
    env.agent.behavior = lambda p, m: agent_result("Front desk will reach out.", needs_staff="LATE CHANGE: cancel Thu",
                                                   tools=["handoff_to_staff"], side_effects=True)

    async def go():
        await inbound(env, "cancel my thursday visit")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    run(go())
    assert [l["metadata"]["sms_needs_staff"]["reason"] for l in _flagged(env)] == ["LATE CHANGE: cancel Thu"]


def test_bare_cancel_from_patient_placeholder_also_do_not_text(env):
    run(inbound(env, "Cancel"))
    (ph,) = env.db.rows("leads")
    assert ph["metadata"]["placeholder"] and ph["metadata"]["do_not_text"] is True
    assert "CANCEL" in ph["metadata"]["sms_needs_staff"]["reason"]


def test_placeholder_never_picked_by_outbound_caller(env):
    run(pipeline.flag_staff(PHONE, None, "AI off", "r"))
    groups = run(db_leads.fetch_call_candidates(50, T0))
    assert all(not g for g in groups.values())
    assert run(db_leads.fetch_new_leads(50)) == []


# ─── #3/#4/#5 emergencies ────────────────────────────────────────────────────

def test_night_emergency_911_flag_then_rest_answered_at_8am(env):
    env.clock.t = NIGHT

    async def go():
        # medical emergency (self-harm texts now get the fixed 988 line and no AI reply: test_sms_human_edge.py)
        await inbound(env, "I have crushing chest pain and can't breathe")
        env.clock.advance(16)
        o1 = await pipeline.process_thread(PHONE)
        th = dict(env.db.thread(PHONE))
        await inbound(env, "also can I book friday")             # 2nd text the same night: no 2nd 911 line
        env.clock.advance(16)
        o2 = await pipeline.process_thread(PHONE)
        env.clock.t = EIGHT_AM
        o3 = await pipeline.process_thread(PHONE)
        return o1, th, o2, o3
    o1, th, o2, o3 = run(go())
    assert (o1, o2, o3) == ("emergency", "emergency", "replied")
    assert th["pending_reply_at"] is not None and th["held_reason"] == "quiet_hours"     # NOT cleared
    # final round S04: the held 08:00 reply to night texts carries the short 911 line too
    assert _msgs(env) == [quiet_hours.EMERGENCY_REPLY,
                          "Hi, this is Elliot. How can I help? " + quiet_hours.NIGHT_911_LINE]
    assert len(env.agent.calls) == 1 and len(env.agent.calls[0][1]) == 2              # 08:00 run sees both
    assert _flagged(env) and "911" in env.db.thread(PHONE)["needs_staff_reason"]


def test_night_false_positive_is_deferred_not_911(env):
    env.clock.t = NIGHT

    async def go():
        await inbound(env, "I was in the emergency room last month, now I need PT for my knee")
        env.clock.advance(16)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "deferred" and env.db.outbound(PHONE) == []


def test_day_emergency_no_key_sends_911(env, monkeypatch):
    monkeypatch.setattr(pipeline, "_get_llm", lambda: None)

    async def go():
        await inbound(env, "I have crushing chest pain and can't breathe")
        env.clock.advance(16)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "no_key"
    assert _msgs(env) == [quiet_hours.EMERGENCY_REPLY] and _flagged(env)


def test_day_emergency_agent_error_911_no_fallback(env):
    def boom(p, m):
        raise RuntimeError("down")
    env.agent.behavior = boom

    async def go():
        await inbound(env, "my chest hurts really bad and my left arm is numb")
        env.clock.advance(16)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "emergency"
    assert _msgs(env) == [quiet_hours.EMERGENCY_REPLY]


def test_day_emergency_rate_limited_sends_911(env, monkeypatch):
    monkeypatch.setattr(cfg, "SMS_RATE_MAX_PER_DAY", 2)

    async def go():
        for t in ["hello there", "are you open", "I think I'm having a heart attack"]:
            await inbound(env, t)
            env.clock.advance(3)
        env.clock.advance(16)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "rate_limited"
    assert _msgs(env) == [quiet_hours.EMERGENCY_REPLY]


def test_day_emergency_with_working_agent_left_to_agent(env):
    async def go():
        await inbound(env, "I have chest pain right now")
        env.clock.advance(16)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    assert quiet_hours.EMERGENCY_REPLY not in _msgs(env) and env.agent.calls


# ─── #16 stuck-'sending' sweep on every poll ─────────────────────────────────

def test_debounce_merge_runs_poll_hook(env):
    seen = []

    async def hook():
        seen.append(1)
    d = debounce.Debouncer(clock=env.clock, on_poll=hook)
    run(d.merge_db())
    run(d.merge_db())
    assert len(seen) == 2


def test_startup_sweep_catches_recent_row_and_dedupes_flags(env):
    for i in range(2):
        env.db.rows("sms_conversations").append({"id": f"S{i}", "phone_number": PHONE, "direction": "outbound",
                                                 "role": "assistant", "message": "x", "status": "sending",
                                                 "created_at": (T0 - timedelta(seconds=20)).isoformat()})
    assert run(pipeline.sweep_stuck_sending(T0)) == 2
    assert all(r["status"] == "failed" for r in env.db.rows("sms_conversations"))
    assert len(env.db.rows("leads")) == 1 and env.twilio_http == []


def test_periodic_sweep_wired_in_run_worker(env, monkeypatch):
    calls = []

    async def fake_sweep(now=None, *, min_age_s=0):
        calls.append(min_age_s)
        return 0

    async def fake_loop(self):
        await self.merge_db()
    monkeypatch.setattr(pipeline, "sweep_stuck_sending", fake_sweep)
    monkeypatch.setattr(debounce.Debouncer, "loop", fake_loop)
    run(pipeline.run_worker())
    assert calls == [0, pipeline.STUCK_SENDING_SECONDS]


# ─── #13 failed send -> staff flag ───────────────────────────────────────────

def test_failed_send_flags_staff(env, monkeypatch):
    async def fail(to, body):
        return False, None, "Twilio status=400"
    monkeypatch.setattr(twilio_service, "twilio_send_sms", fail)

    async def go():
        await inbound(env, "hello")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    run(go())
    assert env.db.outbound(PHONE)[0]["status"] == "failed"
    assert env.db.thread(PHONE)["needs_staff_reason"] == pipeline.SEND_FAILED_REASON and _flagged(env)


# ─── #19 / #20 keywords ──────────────────────────────────────────────────────

@pytest.mark.parametrize("body", ["Stop 🛑", "ＳＴＯＰ", "STOP​", "​stop", "\"STOP\"", "'stop'", "“Stop”",
                                  "OPT-OUT", "opt out", "Stop!!! 😡", "stop.", "  unsubscribe 🙏 ", "(STOP)"])
def test_stop_variants_normalized(body):
    assert keywords.classify(body) == "stop"


@pytest.mark.parametrize("body", ["stop texting me 😡", "don't stop", "STOP 2", "cancel my appt", "stop-by friday?"])
def test_not_stop_after_normalize(body):
    assert keywords.classify(body) is None


def test_start_never_opted_out_no_reply(env):
    async def go():
        r = await inbound(env, "Start")
        await settle()
        return r
    assert run(go()) == "keyword_start"
    assert env.db.outbound(PHONE) == [] and not env.agent.calls


# ─── #24 MMS media URLs ──────────────────────────────────────────────────────

def test_media_urls_stored(env):
    f = form("my insurance card", media=2)
    f.update({"MediaUrl0": "https://api.twilio.com/m/ME1", "MediaContentType0": "image/jpeg",
              "MediaUrl1": "https://api.twilio.com/m/ME2", "MediaContentType1": "image/png"})
    run(pipeline.handle_inbound(f, "r", now=env.clock()))
    meta = env.db.inbound(PHONE)[0]["meta"]
    assert meta["num_media"] == 2 and meta["media"] == [
        {"url": "https://api.twilio.com/m/ME1", "type": "image/jpeg"},
        {"url": "https://api.twilio.com/m/ME2", "type": "image/png"}]


# ─── contract: AgentResult.opt_out ───────────────────────────────────────────

def test_agent_opt_out_ack_sent_then_opted_out(env):
    _lead_row(env, "L1")
    _lead_row(env, "L2")

    async def behavior(phone, msgs):
        # the agent's log_outcome DNC already marked the active lead do_not_text during the run
        env.db.rows("leads")[0]["metadata"]["do_not_text"] = True
        r = agent_result("Understood, you won't get more texts from us.", tools=["log_outcome"], side_effects=True)
        r.opt_out = True
        return r
    env.agent.behavior = behavior

    async def go():
        await inbound(env, "please stop texting me")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    assert _msgs(env) == ["Understood, you won't get more texts from us."]
    assert env.db.thread(PHONE)["opted_out"] is True
    assert all(l["metadata"].get("do_not_text") is True for l in env.db.rows("leads"))


def test_agent_result_without_opt_out_field_is_fine(env):
    env.agent.behavior = lambda p, m: types.SimpleNamespace(reply="hi", no_reply=False, side_effects=False,
                                                            tools=[], needs_staff=None, error=None)

    async def go():
        await inbound(env, "hello")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied" and env.db.thread(PHONE)["opted_out"] is False


# ─── #18 + defaults ──────────────────────────────────────────────────────────

def test_split_sentence_burst_not_rate_limited(env):
    words = ["Hi", "this is", "Kris", "I", "need", "to move", "my appt", "tomorrow", "to friday"]

    async def go():
        for w in words:
            await inbound(env, w)
            env.clock.advance(4)
        env.clock.advance(16)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"


def test_config_defaults():
    src = Path(cfg.__file__).read_text()
    assert re.search(r'_env_flag\("SMS_OWN_KEYWORD_REPLIES", "0"\)', src)
    assert re.search(r'_env_int\("SMS_RATE_MAX_PER_2MIN", 15\)', src)


# ─── #21 intro scheduler respects do_not_text / STOP ─────────────────────────

def test_intro_skipped_for_do_not_text_and_opted_out(monkeypatch, sms_env):
    async def new_leads(batch):
        return [_lead("L1", "new", metadata={"do_not_text": True}),
                _lead("L3", "new", phone="9495550177"),
                _lead("L4", "new", phone="9495550188")]

    async def get(phone):
        return {"opted_out": True} if phone == "+19495550177" else None

    async def none_recent(phones, since):
        return set()
    monkeypatch.setattr(sms_sched.db_leads, "fetch_new_leads", new_leads)
    monkeypatch.setattr(sms_sched.db_sms_threads, "get", get)
    monkeypatch.setattr(sms_sched.db_sms, "recent_inbound_phones", none_recent, raising=False)
    sms_env["already"] = set()
    asyncio.run(sms_sched.poll_once())
    assert sms_env["sent"] == ["+19495550188"]                  # only L4 got an intro
    upd = dict(sms_env["updates"])
    assert upd["L1"]["queue_status"] == "message_sent" and upd["L3"]["queue_status"] == "message_sent"


def test_intro_cols_include_metadata():
    assert "metadata" in db_leads.COLS_INTRO.split(",")
