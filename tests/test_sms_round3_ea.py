"""SMS agent round 3 (E-A): breaker round-2 R04-R07, R09-R12 + flags.merge_staff_reason.
Same in-memory setup as test_sms_pipeline.py (FakeCore + FakeAgent, record mode)."""

import json
from datetime import datetime, timezone

import pytest

from app.core import config as cfg
from app.db import leads as db_leads
from app.sms_agent import pipeline, quiet_hours
from app.sms_agent.flags import merge_staff_reason
from tests.sms_fakes import agent_result
from tests.test_sms_pipeline import PHONE, T0, env, form, inbound, run, settle  # noqa: F401

NIGHT = datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc)      # Wed 23:00 PT
EIGHT_AM = datetime(2026, 12, 10, 16, 0, 5, tzinfo=timezone.utc)


def _lead_row(env, lid="L1", name="Test Person", **md):
    row = {"id": lid, "phone": PHONE, "full_name": name, "metadata": dict(md),
           "updated_at": T0.isoformat(), "queue_status": "message_sent"}
    env.db.rows("leads").append(row)
    return row


def _reasons(env):
    return [l["metadata"]["sms_needs_staff"]["reason"] for l in env.db.rows("leads")
            if (l.get("metadata") or {}).get("sms_needs_staff")]


async def _tick(env, secs=20):
    env.clock.advance(secs)
    return await pipeline.process_thread(PHONE)


# ─── flags.merge_staff_reason (R10) ─────────────────────────────────────────

@pytest.mark.parametrize("old,new,want", [
    (None, "AI off", "AI off"),
    ("", "AI off", "AI off"),
    ("AI off", "AI off", "AI off"),
    ("AI off", "ai OFF", "AI off"),
    ("AI off", "wants a callback", "AI off | wants a callback"),
    ("possible emergency texted at night, 911 line sent", "wants a callback",
     "possible emergency texted at night, 911 line sent | wants a callback"),
    ("wants a callback", "possible emergency texted", "possible emergency texted | wants a callback"),
    ("a | b", "b", "a | b"),
    ("a | Emergency x", "c", "Emergency x | a | c"),
])
def test_merge_staff_reason(old, new, want):
    assert merge_staff_reason(old, new) == want


def test_merge_staff_reason_cap_keeps_emergency_and_newest():
    old = "possible emergency texted | " + " | ".join(f"reason number {i} " + "x" * 40 for i in range(20))
    out = merge_staff_reason(old, "the newest reason")
    assert len(out) <= 500
    assert out.startswith("possible emergency texted") and out.endswith("the newest reason")
    assert "reason number 0 " not in out          # oldest non-emergency dropped first


# ─── R04 / R05 emergency regex both ways ────────────────────────────────────

R3_YES = [
    "I fell in the shower and can't get up", "i had a fall and now I can't get up off the floor",
    "my wife collapsed and isn't breathing", "my dad just fell and hit his head, he's not responding",
    "my face feels droopy and my words are slurred", "my left side went numb and I can't lift my arm",
    "I took all my pills", "I don't want to be here anymore", "my incision is gushing blood",
    "help my husband is choking", "he collapsed in the kitchen", "I can't stop bleeding", "she's choking",
    "I took too many pills", "my mom is unresponsive", "he stopped breathing",
    # unsafe to treat as harmless (reviewer decision): stay emergency
    "chest pain when I do push ups, should I stop?", "Brutal session, I want to die haha see you Thursday",
]
R3_NO = [
    "I get short of breath on the stairs, can PT help with endurance?",
    "My husband fainted in the parking lot last Tuesday, is he still ok to come?",
    "my doctor said it was a mini stroke, he referred me",
    "I have a seizure condition, is that a problem for dry needling?",
    "heart attack prevention class? do you do cardio rehab",
    "I can't lift my arm above my head since my shoulder surgery",
    "since my fall I can't get up from a chair easily", "you guys are not responding to my emails",
    "the website is not responding", "I took a lot of notes", "I don't want to be here at 7am",
    "I fell yesterday, hip is sore, can I come in?", "my lung collapsed 2 years ago",
    "I fell last week and couldn't get up for a while",
]


@pytest.mark.parametrize("text", R3_YES)
def test_round3_emergency_yes(text):
    assert quiet_hours.looks_like_emergency(text)


@pytest.mark.parametrize("text", R3_NO)
def test_round3_emergency_no(text):
    assert not quiet_hours.looks_like_emergency(text)


# ─── R06 daytime emergency answered by the agent -> staff flag, one 911 line only ──────

def test_day_emergency_agent_reply_flags_staff_no_second_911(env):
    env.agent.behavior = lambda p, m: agent_result(quiet_hours.EMERGENCY_REPLY)

    async def go():
        await inbound(env, "I think I'm having a heart attack")     # self-harm: fixed 988 line (test_sms_human_edge)
        return await _tick(env)
    assert run(go()) == "replied"
    assert any("emergency" in r for r in _reasons(env))
    assert [r["message"] for r in env.db.outbound(PHONE)].count(quiet_hours.EMERGENCY_REPLY) == 1


def test_day_normal_text_no_emergency_flag(env):
    env.agent.behavior = lambda p, m: agent_result("Tuesday at 3:00 PM is open. Want it?")

    async def go():
        await inbound(env, "can I book Tuesday?")
        return await _tick(env)
    assert run(go()) == "replied"
    assert _reasons(env) == []


# ─── R07 opted-out phone texts an emergency -> flag, no text ───────────────

def test_opted_out_emergency_flags_no_text(env):
    async def go():
        await inbound(env, "STOP")
        await settle()
        n = len(env.db.outbound(PHONE))
        out = await inbound(env, "I'm having chest pain right now and can't breathe")
        await _tick(env)
        return out, n
    out, n = run(go())
    assert out == "opted_out"
    assert any("opted-out" in r and "emergency" in r for r in _reasons(env))
    assert len(env.db.outbound(PHONE)) == n          # nothing new sent (no 911 line to an opted-out phone)


def test_opted_out_normal_text_no_flag(env):
    async def go():
        await inbound(env, "STOP")
        await settle()
        await inbound(env, "I want to book now")
        await _tick(env)
    run(go())
    assert _reasons(env) == []


def test_lead_do_not_text_emergency_worker_gate_flags(env):
    env.agent.behavior = lambda p, m: agent_result("Hi! How can I help?")

    async def go():
        await inbound(env, "hi")                     # thread exists, opted_out False
        await _tick(env)
        n = len(env.db.outbound(PHONE))
        _lead_row(env, do_not_text=True)             # lead-level opt-out only -> worker gate (not webhook)
        out = await inbound(env, "my wife collapsed and isn't breathing")
        return out, await _tick(env), n
    out, run_out, n = run(go())
    assert out == "stored" and run_out == "opted_out"
    assert any("opted-out" in r and "emergency" in r for r in _reasons(env))
    assert len(env.db.outbound(PHONE)) == n


def test_opted_out_emergency_disabled_no_flag(env, monkeypatch):
    monkeypatch.setattr(cfg, "SMS_AGENT_ENABLED", False)

    async def go():
        await inbound(env, "STOP")
        await settle()
        await inbound(env, "chest pain right now")
    run(go())
    assert _reasons(env) == []


# ─── R10 night emergency flag survives the 08:00 run's flag ─────────────────

def test_night_emergency_flag_not_overwritten(env):
    env.clock.t = NIGHT
    env.agent.behavior = lambda p, m: agent_result("I'll have our team reach out. What's the best time?",
                                                   needs_staff="wants a callback")

    async def go():
        await inbound(env, "having chest pain right now. also can someone call me about billing")
        await _tick(env)
        env.clock.t = EIGHT_AM
        await pipeline.process_thread(PHONE)
    run(go())
    (reason,) = _reasons(env)
    assert reason.startswith("possible emergency") and "wants a callback" in reason
    th = env.db.thread(PHONE)
    assert th["needs_staff_reason"].startswith("possible emergency")


def test_flag_keeps_best_time(env):
    _lead_row(env, sms_needs_staff={"reason": "callback", "at": T0.isoformat(), "best_time": "after 5"})
    run(pipeline.flag_staff(PHONE, "L1", "AI off", "r"))
    f = env.db.rows("leads")[0]["metadata"]["sms_needs_staff"]
    assert f["reason"] == "callback | AI off" and f["best_time"] == "after 5"


# ─── R11 photo -> staff flag ────────────────────────────────────────────────

def test_photo_with_text_flags_staff(env):
    env.agent.behavior = lambda p, m: agent_result("I can't view photos, but our front desk will see it. "
                                                   "What can I help with?")

    async def go():
        f = form("here is my insurance card", sid="SMr3ph1", media=1)
        f.update({"MediaUrl0": "https://api.twilio.test/m/1", "MediaContentType0": "image/jpeg"})
        await pipeline.handle_inbound(f, "x", now=env.clock())
        return await _tick(env)
    assert run(go()) == "replied"
    assert _reasons(env) == [pipeline.PHOTO_REASON]


def test_text_only_no_photo_flag(env):
    env.agent.behavior = lambda p, m: agent_result("Sure, what day works?")

    async def go():
        await inbound(env, "can I book")
        return await _tick(env)
    run(go())
    assert _reasons(env) == []


# ─── R12 START clears lead do_not_text even when the thread is not opted out ─────────

def test_start_clears_lead_do_not_text_when_thread_not_opted_out(env):
    env.agent.behavior = lambda p, m: agent_result("Friday at 3:00 PM is open. Want it?")

    async def go():
        await inbound(env, "hi")
        await _tick(env)
        _lead_row(env, do_not_text=True)
        env.clock.advance(120)
        await inbound(env, "START")
        await settle()
        await inbound(env, "can I book Friday?")
        return await _tick(env)
    assert run(go()) == "replied"
    assert env.db.rows("leads")[0]["metadata"]["do_not_text"] is False


def test_start_never_opted_out_no_reply_no_write(env):
    _lead_row(env)

    async def go():
        await inbound(env, "START")
        await settle()
    run(go())
    assert "do_not_text" not in env.db.rows("leads")[0]["metadata"]
    assert env.db.outbound(PHONE) == []


# ─── R09 live voice caller lookup ignores the SMS placeholder lead ──────────

class _Req:
    def __init__(self, phone):
        self.phone = phone

    async def json(self):
        return {"message": {"toolCalls": [{"id": "t1", "function": {"name": "inbound_caller_lookup",
                                                                     "arguments": {}}}],
                            "call": {"customer": {"number": self.phone}}}}


def _voice_lookup():
    from app.api import leads as leads_api
    resp = run(leads_api.inbound_caller_lookup(_Req(PHONE)))
    return json.loads(json.loads(resp.body)["results"][0]["result"])


def _placeholder(env):
    row = pipeline.placeholder_lead_row(PHONE, "AI off", T0.isoformat())
    row.update(id="P1", updated_at=EIGHT_AM.isoformat())        # newest -> would be leads[0]
    env.db.rows("leads").append(row)
    return row


def test_placeholder_name_uses_constant():
    row = pipeline.placeholder_lead_row(PHONE, "x", T0.isoformat())
    assert row["full_name"] == "Unknown texter ***0123"
    assert row["full_name"].startswith(db_leads.PLACEHOLDER_NAME_PREFIX)


def test_voice_lookup_placeholder_plus_real_lead(env):
    _lead_row(env, name="Jane Doe")
    _placeholder(env)
    res = _voice_lookup()
    assert res["found"] is True and res["multiple_matches"] is False
    assert res["candidate_names"] == ["Jane Doe"] and res["first_name"] == "Jane"
    assert res["lead_id"] == "L1" and "Text from" not in json.dumps(res) and "Unknown texter" not in json.dumps(res)


def test_voice_lookup_placeholder_only_same_as_no_lead(env):
    empty = _voice_lookup()
    _placeholder(env)
    res = _voice_lookup()
    assert res == empty and res["found"] is False and set(res) == set(empty)
