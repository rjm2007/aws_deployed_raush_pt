"""Real-model tuning (Dec 10 2026): cross-turn tool notes, CONTEXT rendering of them, and the create name guard.

Each text is a new agent run that never sees old tool results, so the reply row's meta.tool_notes carries the
offered-time ids and a pending CONFIRM FIRST into the next run's CONTEXT.
"""

import asyncio
from datetime import datetime, timezone

from app.sms_agent import agent, context, pipeline, tools
from app.sms_agent.context import Ctx
from app.sms_agent.llm import FakeLLM, call, say

PHONE = "+15555550999"
IDS = "[ids (do not text these): location=Laguna Niguel visit_type=evaluation | Sam Tester=9001 2026-12-15 09:00]"


def test_tool_note_slots():
    n = agent.tool_note("check_availability_v2", {}, f"Earliest openings: Sam on Tuesday at 9:00 AM. {IDS}")
    assert n[0] == "offer" and "9001 2026-12-15 09:00" in n[1]
    assert agent.tool_note("check_availability_v2", {}, "I couldn't tell which clinic.") is None
    args = {"name": "Jamie Smsagent", "clinician_id": 9001, "date": "2026-12-15", "time": "09:00"}
    n = agent.tool_note("create_appointment_v2", args, "CONFIRM FIRST: read back ...")
    assert n[0] == "pending" and '"clinician_id": 9001' in n[1] and "confirmed true" in n[1]
    n = agent.tool_note("create_appointment_v2", {**args, "confirmed": True}, "BOOKED: 2026-12-15 at 09:00")
    assert n[0] == "done"
    assert agent.tool_note("save_contact", {}, "SAVED: contact created.") is None


def _row(direction, text, notes=None, intent="elliot"):
    m = {"id": text, "direction": direction, "message": text, "created_at": "2026-12-10T18:00:00+00:00",
         "intent": intent if direction == "outbound" else None}
    if notes:
        m["meta"] = {"tool_notes": notes}
    return m


def test_render_shows_only_current_notes():
    offer = f"check_availability_v2 ids: {IDS}"
    pending = "WAITING FOR THEIR YES: if their new text is a clear yes, call create_appointment_v2 again ..."
    ctx = Ctx(phone=PHONE, recent=[
        _row("outbound", "I have 9:00 AM with Sam. Which works?", offer),
        _row("inbound", "the first one"),
        _row("outbound", "Tuesday at 9:00 AM with Sam. Shall I book it?", pending),
    ])
    out = context.render(ctx, datetime(2026, 12, 10, 18, tzinfo=timezone.utc))
    assert out.count("(tool data from that turn") == 2          # pending (last) + older offer ids
    assert "WAITING FOR THEIR YES" in out and "9001 2026-12-15 09:00" in out
    # a newer reply without notes -> the old pending is stale (not shown), offer ids still are
    ctx.recent.append(_row("inbound", "actually what about Friday?"))
    ctx.recent.append(_row("outbound", "Which time on Friday works best?"))
    out = context.render(ctx, datetime(2026, 12, 10, 18, tzinfo=timezone.utc))
    assert "WAITING FOR THEIR YES" not in out and "9001 2026-12-15 09:00" in out


def test_reply_meta():
    assert pipeline._reply_meta([], None) is None
    assert pipeline._reply_meta(["x"], " n ") == {"tools": ["x"], "tool_notes": "n"}


def test_run_agent_returns_tool_notes(monkeypatch):
    async def fake_ctx(phone, rid, now_utc=None):
        return Ctx(phone=phone, contact_type="lead_intro_sent")

    async def fake_dispatch(name, args, ctx, rid="?"):
        return tools.ToolOut(f"Earliest openings: Sam on Tuesday at 9:00 AM. {IDS}")

    monkeypatch.setattr(context, "build_context", fake_ctx)
    monkeypatch.setattr(tools, "dispatch", fake_dispatch)
    llm = FakeLLM([call("check_availability_v2", location="Laguna Niguel"),
                   say("I have Tuesday, December 15 at 9:00 AM with Sam. Which works?")])
    res = asyncio.run(agent.run_agent(PHONE, [{"id": "m1", "message": "yes"}], rid="t", llm=llm))
    assert res.reply and res.tool_notes and "9001 2026-12-15 09:00" in res.tool_notes


def test_create_without_full_name_is_refused(monkeypatch):
    called = []

    async def boom(*a, **k):
        called.append(1)
        raise AssertionError("create must not be called")

    monkeypatch.setattr(tools.v2, "create_appointment_v2", boom)
    out = asyncio.run(tools.dispatch("create_appointment_v2", {"name": "Jamie Smsagent", "clinician_id": 9001,
                                                               "date": "2026-12-15", "time": "09:00"},
                                     Ctx(phone=PHONE), "t"))
    assert out.text.startswith("SAVE CONTACT FIRST")      # UNKNOWN texter: save_contact before any create
    out = asyncio.run(tools.dispatch("create_appointment_v2", {"name": "Existing patient", "clinician_id": 9001,
                                                               "date": "2026-12-15", "time": "09:00"},
                                     Ctx(phone=PHONE, past_count=1), "t"))
    assert out.text.startswith("SAVE CONTACT FIRST")      # H7: past-only patient (no lead) saves a real name first
    ctx = Ctx(phone=PHONE, upcoming=[{"tebra_appointment_id": "UP1", "patient_name": "Jamie Smsagent"}])
    for name in ("", "Jamie"):
        out = asyncio.run(tools.dispatch("create_appointment_v2", {"name": name, "clinician_id": 9001,
                                                                   "date": "2026-12-15", "time": "09:00"}, ctx, "t"))
        assert out.text.startswith("NEED NAME") and not out.side_effect
    assert called == []


def test_known_lead_books_under_full_name_on_file(monkeypatch):
    seen = {}

    async def fake_create(req):
        body = await req.json()
        seen.update(body["message"]["toolCalls"][0]["function"]["arguments"])
        from app.utils.parser import build_vapi_response
        return build_vapi_response("x", "CONFIRM FIRST: read back ...")

    monkeypatch.setattr(tools.v2, "create_appointment_v2", fake_create)
    lead = {"id": "L1", "full_name": "Jamie Smsagent", "metadata": {}}
    ctx = Ctx(phone=PHONE, leads=[lead], active_lead=lead)
    for name in ("", "Jamie"):
        seen.clear()
        out = asyncio.run(tools.dispatch("create_appointment_v2", {"name": name, "clinician_id": 9001,
                                                                   "date": "2026-12-15", "time": "09:00"}, ctx, "t"))
        assert out.text.startswith("CONFIRM FIRST") and seen["name"] == "Jamie Smsagent"
    out = asyncio.run(tools.dispatch("create_appointment_v2", {"name": "Robin", "clinician_id": 9001,
                                                               "date": "2026-12-15", "time": "09:00"}, ctx, "t"))
    assert out.text.startswith("NEED NAME")          # another person's first name -> ask for the full name


def test_visit_in_context_uses_owner_name_when_first_name_matches(monkeypatch):
    seen = {}

    async def fake_cancel(req):
        body = await req.json()
        seen.update(body["message"]["toolCalls"][0]["function"]["arguments"])
        from app.utils.parser import build_vapi_response
        return build_vapi_response("x", "CONFIRM FIRST: ask them to confirm")

    monkeypatch.setattr(tools.v2_inb, "inbound_cancel_appointment_v2", fake_cancel)
    ctx = Ctx(phone=PHONE, upcoming=[{"tebra_appointment_id": "T9", "patient_name": "Jamie Smsagent"}])
    out = asyncio.run(tools.dispatch("cancel_appointment_v2", {"tebra_appointment_id": "T9",
                                                               "patient_full_name": "Jamie Smith"}, ctx, "t"))
    assert out.text.startswith("CONFIRM FIRST") and seen["patient_full_name"] == "Jamie Smsagent"


def test_late_change_quote_fits_one_text():
    from app.api.booking_v2_inbound import late_change_reply
    for action in ("move", "cancel"):
        out = tools.sms_wording(late_change_reply(action, "Monday, November 16 at 3:00 PM", "40002"))
        quote = out.split('Text: "', 1)[1].split('"', 1)[0]
        assert "reserved exclusively for you" in quote and quote.endswith("?") and len(quote) <= 260
