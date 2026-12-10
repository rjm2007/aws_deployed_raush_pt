"""SMS agent final fix round (Dec 10 2026): breaker round 3 S01-S06, tested both ways.
S04 night 911 line + wider emergency regex, S05 don't-call preference, S06 flag lock, S01/S02 claim guard,
S03 link filter + exact 320 cap. Same in-memory setup as test_sms_pipeline.py (FakeCore + FakeAgent, record mode)."""

import asyncio
from datetime import datetime, timezone

import pytest

from app.db import leads as db_leads
from app.sms_agent import agent as A
from app.sms_agent import pipeline, quiet_hours, tools
from app.sms_agent.context import Ctx
from tests.sms_fakes import agent_result
from tests.test_sms_pipeline import PHONE, T0, env, inbound, run  # noqa: F401

NIGHT = datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc)      # Wed 23:00 PT
EIGHT_AM = datetime(2026, 12, 10, 16, 0, 5, tzinfo=timezone.utc)
LINE = quiet_hours.NIGHT_911_LINE


def _out(env):
    return [r["message"] for r in env.db.outbound(PHONE)]


def _lead(env, lid="L1", name="Kris Jorge", qs="message_sent", **md):
    row = {"id": lid, "phone": PHONE, "full_name": name, "metadata": dict(md), "queue_status": qs,
           "updated_at": T0.isoformat(), "created_at": T0.isoformat()}
    env.db.rows("leads").append(row)
    return row


# ═══ S04: night 911 line on held replies ═══════════════════════════════════════════════════════════════════
def test_held_reply_to_night_text_ends_with_911_line(env):
    env.agent.behavior = lambda p, m: agent_result("Sure, what day works for you?")
    env.clock.t = NIGHT

    async def go():
        await inbound(env, "can I book next week?")
        env.clock.advance(16)
        o1 = await pipeline.process_thread(PHONE)
        env.clock.t = EIGHT_AM
        return o1, await pipeline.process_thread(PHONE)
    assert run(go()) == ("deferred", "replied")
    assert _out(env) == ["Sure, what day works for you? " + LINE]


def test_day_reply_has_no_911_line(env):
    env.agent.behavior = lambda p, m: agent_result("Sure, what day works for you?")

    async def go():
        await inbound(env, "can I book next week?")
        env.clock.advance(16)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied" and _out(env) == ["Sure, what day works for you?"]


def test_night_line_keeps_reply_within_320_and_no_double_911():
    long = "word " * 80
    out = quiet_hours.with_night_911(long)
    assert len(out) <= 320 and out.endswith(LINE)
    assert quiet_hours.with_night_911("Please call 911 now.") == "Please call 911 now."
    assert quiet_hours.with_night_911("") == ""
    assert len(quiet_hours.with_night_911("x" * 400)) <= 320


@pytest.mark.parametrize("text", [
    "I wanna die", "i want to end it", "kms", "i'm done with life, I'm taking all my pills",
    "I just swallowed a whole bottle of oxy", "911 please", "EMERGENCY my dad fell",
    "my husband just fell down the stairs and he's not moving", "cant breath help",
    "my chest is really tight and my left arm hurts", "severe allergic reaction, my throat is closing",
    "he hit his head and is out cold", "he's turning blue", "my knee popped and bone is sticking out",
])
def test_s04_informal_emergency_yes(text):
    assert quiet_hours.looks_like_emergency(text)


@pytest.mark.parametrize("text", [
    "I ran 5 kms today, knee is sore", "I take all my meds as prescribed", "Emergency contact update: my wife",
    "emergency walk-ins?", "my shoulder is not moving well", "my left arm hurts after PT",
    "call me at 949 911 2222 please", "Stroke of luck, I got the day off", "Collapsed arch in my foot",
    "I almost fainted when I saw the bill lol", "I'm choking on all these forms lol",
    "I've been short of breath since covid, does PT help?", "Can PT help with stroke recovery?",
])
def test_s04_informal_emergency_no(text):
    assert not quiet_hours.looks_like_emergency(text)


# ═══ S05: don't call me / don't text me ══════════════════════════════════════════════════════════════════
def test_s05_new_texter_dnc_then_save_contact_never_callable(env):
    ctx = Ctx(phone=PHONE)
    run(tools.log_outcome({"crm_status": "complete", "summary": "DO NOT CALL: prefers texts"}, ctx, "t"))
    run(tools.dispatch("save_contact", {"full_name": "Maria Lopez"}, ctx, "t"))
    rows = env.db.rows("leads")
    assert len(rows) == 1 and rows[0]["full_name"] == "Maria Lopez"
    assert rows[0]["queue_status"] == "manual_follow_up" and rows[0]["metadata"]["do_not_call"] is True
    assert not rows[0]["metadata"].get("do_not_text")


def test_s05_save_contact_without_preference_stays_callable(env):
    run(tools.dispatch("save_contact", {"full_name": "Maria Lopez"}, Ctx(phone=PHONE), "t"))
    r = env.db.rows("leads")[0]
    assert r["queue_status"] == "message_sent" and not r["metadata"].get("do_not_call")


def test_s05_shared_phone_every_lead_leaves_call_queue(env):
    a, b = _lead(env, "L1", "Kris Jorge"), _lead(env, "L2", "Ana Jorge", qs="new")
    ctx = Ctx(phone=PHONE)
    ctx.leads, ctx.active_lead, ctx.multiple_matches = [a, b], None, True
    out = run(tools.log_outcome({"crm_status": "complete", "summary": "DO NOT CALL: texts only"}, ctx, "t"))
    assert out.needs_staff and not out.opt_out
    for r in env.db.rows("leads"):
        assert r["queue_status"] == "manual_follow_up" and r["metadata"]["do_not_call"] is True


def test_s05_do_not_text_keeps_calls(env):
    l = _lead(env)
    ctx = Ctx(phone=PHONE)
    ctx.leads, ctx.active_lead = [l], l
    out = run(tools.log_outcome({"crm_status": "complete", "summary": "DO NOT TEXT: prefers phone calls"}, ctx, "t"))
    r = env.db.rows("leads")[0]
    assert out.opt_out and r["metadata"]["do_not_text"] is True and not r["metadata"].get("do_not_call")
    assert r["queue_status"] == "message_sent" and out.needs_staff


# ═══ S06: two flags at the same moment both survive ═════════════════════════════════════════════════════════
def test_s06_handoff_and_pipeline_flag_race(env, monkeypatch):
    l = _lead(env)
    orig = db_leads.find_leads_by_phones

    async def slow(*a, **k):
        out = await orig(*a, **k)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return out
    monkeypatch.setattr(db_leads, "find_leads_by_phones", slow)
    ctx = Ctx(phone=PHONE)
    ctx.leads, ctx.active_lead = [l], l

    async def go():
        await asyncio.gather(
            pipeline.flag_staff(PHONE, None, "possible emergency texted at night, 911 line sent", "a"),
            tools.dispatch("handoff_to_staff", {"reason": "billing question"}, ctx, "b"))
    run(go())
    reason = env.db.rows("leads")[0]["metadata"]["sms_needs_staff"]["reason"]
    assert reason.startswith("possible emergency") and "billing question" in reason


# ═══ S01 / S02: claim guard ═════════════════════════════════════════════════════════════════════════════════
def _g(raw, upcoming=False):
    ctx = Ctx(phone=PHONE)
    if upcoming:
        ctx.upcoming = [{"tebra_appointment_id": "1", "patient_name": "Kris Jorge"}]
    return A.guard(raw, A._RunState(), ctx)


@pytest.mark.parametrize("raw", [
    "Appointment confirmed! Monday 9 AM.", "Perfect, I've got you down for Monday at 9 AM.",
    "That's booked for you, see you Monday!", "Ok you're good to go for Monday 9 AM.",
    "I put you on the schedule for Monday at 9.", "Your spot is saved for Monday at 9.",
    "I've locked in Monday 9 AM for you.",
])
def test_s01_new_wordings_caught(raw):
    assert _g(raw)[2] is not None


@pytest.mark.parametrize("raw", [
    "I booked you for Monday at 9.", "I went ahead and booked Monday 9 AM for you.",
    "I've switched your visit to Friday at 2 PM.", "Your visit is now on Friday at 2 PM instead.",
])
def test_s01_action_claims_caught_even_with_upcoming(raw):
    assert _g(raw, upcoming=True)[2] is not None


@pytest.mark.parametrize("raw", [
    "We have moved to a new address: 123 Main St. Want directions?",
    "I can get that booked for you. Want Monday?", "Want me to get Monday 9 AM booked for you?",
    "Bring your ID and you're good to go.", "I'll put you on the schedule once you confirm.",
    "Shall I put you down for Monday at 9?", "I've changed the search to afternoons: 2 PM or 3 PM?",
])
def test_s01_s02_honest_kept(raw):
    assert _g(raw) == (raw, False, None)


def test_existing_visit_restated_still_ok():
    raw = "We have you booked for Monday at 10. Want to move it?"
    assert _g(raw, upcoming=True)[2] is None


# ═══ S03: link filter + exact cap ═══════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("raw", [
    "Dr.Smith referred you? Great, which clinic works?", "Is your email jdoe@yahoo.com?",
    "Our address is 27261 La Paz Rd.Suite B, Laguna Niguel.", "Bring your ID and insurance card.Thanks!",
    "Open 7a.m.Monday", "Email info@rauschpt.net with questions.", "Book at rauschpt.net/book today.",
])
def test_s03_kept(raw):
    assert A.clean_text(raw) == raw


@pytest.mark.parametrize("raw,gone", [
    ("Go to evil.com now", "evil.com"), ("EVIL.COM now", "EVIL"), ("see 45.33.12.9/pay", "45.33"),
    ("Mail x@evil.shop now", "evil.shop"), ("try rauschpt.net@gmail.com", "gmail"), ("bit.ly/abc", "bit.ly"),
    ("evil.co.uk is it", "evil"), ("https://x.y/z", "x.y"),
])
def test_s03_stripped(raw, gone):
    assert gone not in A.clean_text(raw)


def test_s03_cap_exact():
    assert len(A.clean_text("x" * 400)) == 320
    assert len(A.clean_text("word " * 100)) <= 320


# ═══ Luna quirk: reschedule never uses a model-typed name that is not on file (tools swap / refuse) ═══════════
def test_reschedule_invented_name_swapped_or_refused(monkeypatch):
    seen = []

    async def fake_resched(req):
        body = await req.json()
        seen.append(body["message"]["toolCalls"][0]["function"]["arguments"].get("patient_full_name"))
        from app.utils.parser import build_vapi_response
        return build_vapi_response("x", "CONFIRM FIRST: ask them to confirm")

    async def no_match(first, last, rid):
        return {"ok": True, "patients": [{"id": 1, "phones": ["9495551111"]}]}
    monkeypatch.setattr(tools.v2_inb, "reschedule_appointment_v2", fake_resched, raising=False)
    monkeypatch.setattr(tools.v2_inb, "inbound_reschedule_appointment_v2", fake_resched, raising=False)
    monkeypatch.setattr(tools.v2_inb, "find_patients_by_name", no_match)
    tools.forget_phone(PHONE)
    ctx = Ctx(phone=PHONE, upcoming=[{"tebra_appointment_id": "T9", "patient_name": "Jamie Smsagent"}])
    args = {"tebra_appointment_id": "T9", "new_date": "2026-12-16", "new_time": "09:00", "clinician_id": 9001}
    out1 = run(tools.dispatch("reschedule_appointment_v2", {**args, "patient_full_name": "Jamie Smith"}, ctx, "t"))
    out2 = run(tools.dispatch("reschedule_appointment_v2", {**args, "patient_full_name": "Pat Doe"}, ctx, "t"))
    assert seen[:1] == ["Jamie Smsagent"] and len(seen) == 1           # swapped to the name on file
    assert out1.text.startswith("CONFIRM FIRST") and out2.text.startswith("NOT ALLOWED") and out2.needs_staff
