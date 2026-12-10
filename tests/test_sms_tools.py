"""SMS agent tools (E2): in-process calls of the v2 endpoints with a Vapi-shaped body (texter = caller ID),
model-sent phone / lead_id dropped, inbound cancel (owner check), two-step create, LATE, Tebra fault,
voice->text wording, lead_id rule, save_contact / handoff_to_staff / log_outcome. No network."""
import asyncio
import json

import pytest

from app.api import booking_v2 as api
from app.api import booking_v2_inbound as inb
from app.db import leads as db_leads
from app.sms_agent import tools
from app.sms_agent.context import Ctx
from app.utils.time_utils import la_to_utc
from tests.test_inbound_v2 import CALLER, OLD_START, OLD_TID, fake  # noqa: F401  (fixture)

LEAD_ID = "11111111-2222-3333-4444-555555555555"


def run(coro):
    return asyncio.run(coro)


def _ctx(**kw) -> Ctx:
    return Ctx(phone=kw.pop("phone", CALLER), **kw)


def _owner_ctx(**kw) -> Ctx:
    """The texter's own visit is in CONTEXT (so the SMS id check lets cancel / reschedule reach the endpoint)."""
    return _ctx(upcoming=[{"tebra_appointment_id": OLD_TID, "patient_name": "Test Inboundmp"}], **kw)


CREATE = {"name": "Test Inboundmp", "location": "Dana Point", "service": "Physical Therapy",
          "visit_type": "evaluation", "clinician_id": 3200, "date": "2026-11-10", "time": "09:00"}


# ─── A2 / A14: body shape, injected phone and lead_id dropped ────────────────

def test_vapi_body_shape():
    body = tools.vapi_body("check_availability_v2", {"location": "Dana Point"}, CALLER)
    tc = body["message"]["toolCalls"][0]
    assert tc["id"].startswith("sms-") and len(tc["id"]) == 12
    assert body["message"]["call"] == {"type": "inboundPhoneCall", "customer": {"number": CALLER}}
    assert "id" not in body["message"]["call"]           # no call.id -> confirmation text goes out right away


def test_schemas_have_no_phone_or_lead_id():
    for t in tools.TOOL_SCHEMAS:
        props = t["function"]["parameters"]["properties"]
        assert not ({"phone", "lead_id", "patient_phone"} & set(props)), t["function"]["name"]


def test_create_books_on_texter_phone_ignoring_injected_phone_and_lead(fake):
    ctx = _ctx(upcoming=[{"tebra_appointment_id": "UP1", "patient_name": "Test Inboundmp", "date": "2026-11-20", "time": "10:00"}])   # known patient (UNKNOWN / past-only texters must save_contact first, H7)
    seen = []
    real = api.create_appointment_v2

    async def spy(req):
        seen.append(await req.json())
        return await real(req)

    api_attr = tools.v2
    orig = api_attr.create_appointment_v2
    api_attr.create_appointment_v2 = spy
    try:
        args = {**CREATE, "phone": "+19490000000", "lead_id": LEAD_ID}
        first = run(tools.dispatch("create_appointment_v2", args, ctx, "t"))
        assert first.text.startswith("CONFIRM FIRST") and not first.side_effect and not fake["creates"]
        out = run(tools.dispatch("create_appointment_v2", {**args, "confirmed": True}, ctx, "t"))
    finally:
        api_attr.create_appointment_v2 = orig
    assert out.text.startswith("BOOKED") and out.side_effect
    assert len(fake["creates"]) == 1
    sent = seen[0]["message"]["toolCalls"][0]["function"]["arguments"]
    assert "phone" not in sent and "lead_id" not in sent
    assert seen[0]["message"]["call"]["customer"]["number"] == CALLER
    row = fake["inserts"][0]
    assert row["patient_phone"] == CALLER and "lead_id" not in row and fake["lead_updates"] == 0
    assert "caller" not in out.text.lower() and "texter" in out.text


# ─── A3: cancel = inbound cancel with owner check ────────────────────────────

def test_cancel_uses_inbound_cancel_never_plain_cancel(fake, monkeypatch):
    async def boom(req):
        raise AssertionError("booking_v2.cancel_appointment_v2 must never be used")
    monkeypatch.setattr(api, "cancel_appointment_v2", boom)
    ctx = _owner_ctx()
    first = run(tools.dispatch("cancel_appointment_v2", {"tebra_appointment_id": OLD_TID}, ctx, "t"))
    assert first.text.startswith("CONFIRM FIRST") and OLD_TID not in fake["deleted"]
    out = run(tools.dispatch("cancel_appointment_v2", {"tebra_appointment_id": OLD_TID, "confirmed": True}, ctx, "t"))
    assert out.text.startswith("CANCELLED") and OLD_TID in fake["deleted"] and out.side_effect


def test_cancel_someone_elses_visit_refused(fake):
    """A14: another number (injected phone in args is ignored) cannot cancel this visit."""
    ctx = _owner_ctx(phone="+15550009999")      # even with the id in hand, the endpoint owner check refuses
    out = run(tools.dispatch("cancel_appointment_v2",
                             {"tebra_appointment_id": OLD_TID, "phone": CALLER, "confirmed": True}, ctx, "t"))
    assert out.text.startswith("NOT FOUND") and OLD_TID not in fake["deleted"] and not out.side_effect
    assert "lookup_visits" in out.text and "inbound_lookup" not in out.text


# ─── A4: create is two-step; reschedule two-step ─────────────────────────────

def test_reschedule_two_step(fake):
    ctx = _owner_ctx()
    args = {"tebra_appointment_id": OLD_TID, "new_date": "2026-11-10", "new_time": "10:00"}
    first = run(tools.dispatch("reschedule_appointment_v2", args, ctx, "t"))
    assert first.text.startswith("CONFIRM FIRST") and not fake["creates"] and not first.side_effect
    out = run(tools.dispatch("reschedule_appointment_v2", {**args, "confirmed": True}, ctx, "t"))
    assert out.text.startswith("RESCHEDULED") and out.side_effect and len(fake["creates"]) == 1


# ─── A5: LATE change ─────────────────────────────────────────────────────────

def test_late_change_blocked_with_text_wording(fake, monkeypatch):
    from datetime import timedelta
    monkeypatch.setattr(inb, "_now_utc", lambda: OLD_START - timedelta(hours=3))
    ctx = _owner_ctx()
    out = run(tools.dispatch("reschedule_appointment_v2", {"tebra_appointment_id": OLD_TID, "new_date": "2026-11-10",
                                                          "new_time": "10:00", "confirmed": True}, ctx, "t"))
    assert out.text.startswith("LATE CHANGE") and not fake["creates"] and OLD_TID not in fake["deleted"]
    assert "handoff_to_staff" in out.text and "update_inbound_status" not in out.text
    assert "by text" in out.text and "transfer" not in out.text.lower()
    out = run(tools.dispatch("cancel_appointment_v2", {"tebra_appointment_id": OLD_TID, "confirmed": True}, ctx, "t"))
    assert out.text.startswith("LATE CHANGE") and OLD_TID not in fake["deleted"]


# ─── A6: Tebra fault -> never "booked", staff flag ───────────────────────────

def test_tebra_fault_not_booked_and_needs_staff(fake, monkeypatch):
    async def down(pid, date_s, rid="?"):
        return {"ok": False, "error": "SOAP fault", "rows": []}
    monkeypatch.setattr(api.svc, "live_provider_rows", down)
    ctx = _ctx(upcoming=[{"tebra_appointment_id": "UP1", "patient_name": "Test Inboundmp"}])
    run(tools.dispatch("create_appointment_v2", CREATE, ctx, "t"))
    out = run(tools.dispatch("create_appointment_v2", {**CREATE, "confirmed": True}, ctx, "t"))
    assert not out.text.startswith("BOOKED") and "Do not say it is booked" in out.text
    assert out.needs_staff and not out.side_effect and not fake["creates"]


def test_tool_exception_is_caught(fake, monkeypatch):
    async def boom(req):
        raise RuntimeError("x")
    monkeypatch.setattr(api, "check_availability_v2", boom)
    out = run(tools.dispatch("check_availability_v2", {"location": "Dana Point"}, _ctx(), "t"))
    assert "handoff_to_staff" in out.text and out.needs_staff and not out.side_effect


def test_check_availability_fills_from_lead_without_lead_id(fake):
    seen = []
    orig = tools.v2.check_availability_v2

    async def spy(req):
        seen.append(await req.json())
        return await orig(req)
    tools.v2.check_availability_v2 = spy
    try:
        ctx = _ctx(leads=[{"id": LEAD_ID, "full_name": "Test Inboundmp"}],
                   active_lead={"id": LEAD_ID, "full_name": "Test Inboundmp", "preferred_location": "Dana Point",
                                "service_of_interest": "Physical Therapy"})
        out = run(tools.dispatch("check_availability_v2", {"lead_id": LEAD_ID}, ctx, "t"))
    finally:
        tools.v2.check_availability_v2 = orig
    a = seen[0]["message"]["toolCalls"][0]["function"]["arguments"]
    assert a == {"location": "Dana Point", "service": "Physical Therapy"}
    assert "Dana Point" in out.text and not out.side_effect


# ─── A7: wording map ─────────────────────────────────────────────────────────

def test_wording_map():
    from app.core.config import FRONT_DESK_PHONE
    w = tools.sms_wording
    assert "handoff_to_staff" in w(api._INBOUND_FOLLOWUP) and "update_inbound_status" not in w(api._INBOUND_FOLLOWUP)
    assert w("Tell them, and call update_lead with outcome front_desk.") == "Tell them, and call handoff_to_staff."
    t = w(api._transfer_msg("Friday", inbound=False))
    assert "transfer" not in t.lower() and "handoff_to_staff" in t and FRONT_DESK_PHONE not in t
    t = w(api._transfer_msg("Friday", inbound=True))
    assert "handoff_to_staff" in t and FRONT_DESK_PHONE not in t and "caller" not in t.lower()
    t = w(inb.late_change_reply("move", "Tuesday at 9:00 AM", "1"))
    assert "handoff_to_staff" in t and "front desk callback" in t and "by text" in t and "transfer" not in t.lower()
    assert "do not text these" in t and "read aloud" not in t
    assert w("the end-of-call summary must start") == "the log_outcome summary must start"
    assert w("Tell the caller the front desk will call. The caller's name.") == \
        "Tell the texter the front desk will call. The texter's name."
    assert "lookup_visits" in w("Call inbound_lookup_appointments_v2 again.")
    lk = w(inb.format_lookup_reply([], 90))
    assert "caller" not in lk.lower()
    assert "\n" not in w("a\nb")


# ─── A15: lead_id only for the lead's own name ───────────────────────────────

def test_lead_for_booking_rule():
    lead = {"id": LEAD_ID, "full_name": "Kris Jorge"}
    one = _ctx(leads=[lead], active_lead=lead)
    assert tools.lead_for_booking(one, "Kris Jorge") == LEAD_ID
    assert tools.lead_for_booking(one, "kris smith") == LEAD_ID           # same first name
    assert tools.lead_for_booking(one, "Maya Jorge") is None             # booking for someone else
    assert tools.lead_for_booking(one, None) is None
    two = _ctx(leads=[lead, {"id": "x", "full_name": "Maya Jorge"}], active_lead=None, multiple_matches=True)
    assert tools.lead_for_booking(two, "Kris Jorge") is None


def test_create_passes_lead_id_only_for_lead_name(fake, monkeypatch):
    async def fetch_lead(lead_id, rid="?"):
        return {"id": lead_id, "full_name": "Test Inboundmp", "phone": CALLER, "preferred_location": "Dana Point",
                "service_of_interest": "Physical Therapy"}
    monkeypatch.setattr(api.svc, "fetch_lead", fetch_lead)
    lead = {"id": LEAD_ID, "full_name": "Test Inboundmp"}
    ctx = _ctx(leads=[lead], active_lead=lead)
    run(tools.dispatch("create_appointment_v2", CREATE, ctx, "t"))
    out = run(tools.dispatch("create_appointment_v2", {**CREATE, "confirmed": True}, ctx, "t"))
    assert out.text.startswith("BOOKED") and fake["inserts"][0]["lead_id"] == LEAD_ID and fake["lead_updates"] == 1


# ─── A9: save_contact ────────────────────────────────────────────────────────

@pytest.fixture
def dbfake(monkeypatch):
    from app.db import sms as db_sms
    from app.db import sms_threads
    st = {"leads": [], "inserted": [], "links": [], "thread_lead": [], "staff": [], "updates": []}

    async def find(variants, limit=10, columns=None):
        return [l for l in st["leads"] if l["phone"] in variants]

    async def insert(row, rid="?"):
        lead = {**row, "id": f"lead-{len(st['inserted']) + 1}"}
        st["inserted"].append(row)
        st["leads"].append(lead)
        return lead

    async def link(phone, lead_id):
        st["links"].append((phone, lead_id))
        return 1

    async def set_lead(phone, lead_id):
        st["thread_lead"].append((phone, lead_id))
        return True

    async def staff(phone, reason):
        st["staff"].append((phone, reason))
        return True

    async def upd(lead_id, data, meta=None, rid="?"):
        st["updates"].append((lead_id, data, meta))
        return True

    monkeypatch.setattr(db_leads, "find_leads_by_phones", find)
    monkeypatch.setattr(db_leads, "insert_lead", insert, raising=False)
    monkeypatch.setattr(db_leads, "update_lead_with_metadata", upd)
    monkeypatch.setattr(db_sms, "link_phone_to_lead", link, raising=False)
    monkeypatch.setattr(sms_threads, "set_lead", set_lead, raising=False)
    monkeypatch.setattr(sms_threads, "set_needs_staff", staff, raising=False)
    return st


def test_save_contact_creates_lead_and_is_idempotent(dbfake):
    ctx = _ctx(phone="+17145550123")
    out = run(tools.dispatch("save_contact", {"full_name": "Pat Example", "reason": "knee pain",
                                              "location": "laguna niguel", "insurance": "Aetna PPO",
                                              "phone": "+19999999999"}, ctx, "t"))
    assert out.text.startswith("SAVED") and out.side_effect
    row = dbfake["inserted"][0]
    assert row["email"] == "" and row["source_campaign"] == "sms_inbound" and row["phone"] == "+17145550123"
    assert row["queue_status"] == "message_sent" and row["sms_sent_at"] and row["preferred_location"] == "Laguna Niguel"
    assert dbfake["links"] == [("+17145550123", "lead-1")] and dbfake["thread_lead"] == [("+17145550123", "lead-1")]
    assert ctx.lead_id == "lead-1"
    again = run(tools.dispatch("save_contact", {"full_name": "pat  example"}, ctx, "t"))
    assert again.text.startswith("SAVED") and len(dbfake["inserted"]) == 1 and not again.side_effect


def test_save_contact_needs_full_name(dbfake):
    out = run(tools.dispatch("save_contact", {"full_name": "Pat"}, _ctx(), "t"))
    assert "last name" in out.text and not dbfake["inserted"]


# ─── A10: handoff_to_staff / log_outcome ─────────────────────────────────────

def test_handoff_flags_thread_and_lead(dbfake):
    lead = {"id": LEAD_ID, "full_name": "Kris Jorge"}
    ctx = _ctx(leads=[lead], active_lead=lead)
    out = run(tools.dispatch("handoff_to_staff", {"reason": "billing question", "best_time": "Tue after 3pm"}, ctx, "t"))
    assert out.side_effect and out.needs_staff and "phone number" in out.text
    lid, data, meta = dbfake["updates"][0]
    assert lid == LEAD_ID and data["queue_status"] == "manual_follow_up"
    assert meta["sms_needs_staff"]["reason"].startswith("billing question")
    assert meta["sms_needs_staff"]["best_time"] == "Tue after 3pm" and meta["sms_needs_staff"]["at"]
    assert dbfake["staff"][0][0] == CALLER


def test_handoff_without_lead_creates_placeholder_lead(dbfake):
    """#1/B08: no lead on the number -> a placeholder lead carries the flag (the dashboard reads leads only)."""
    ctx = _ctx(phone="+17145550123")
    out = run(tools.dispatch("handoff_to_staff", {"reason": "wants a person", "best_time": "after 3"}, ctx, "t"))
    assert out.needs_staff and dbfake["staff"]
    row = dbfake["inserted"][0]
    assert row["full_name"] == "Unknown texter ***0123" and row["queue_status"] == "manual_follow_up"
    assert row["lead_outcome"] == "manual" and row["source_campaign"] == "sms_inbound" and row["email"] == ""
    assert row["metadata"]["placeholder"] is True and row["metadata"]["sms_needs_staff"]["best_time"] == "after 3"
    assert "best time: after 3" in row["metadata"]["sms_needs_staff"]["reason"]
    assert dbfake["links"] == [("+17145550123", "lead-1")] and dbfake["thread_lead"] == [("+17145550123", "lead-1")]
    # a second handoff reuses the stub (no duplicate lead)
    run(tools.dispatch("handoff_to_staff", {"reason": "billing"}, _ctx(phone="+17145550123"), "t"))
    assert len(dbfake["inserted"]) == 1 and dbfake["updates"][-1][0] == "lead-1"


def test_log_outcome_dnc_sets_flags(dbfake):
    lead = {"id": LEAD_ID, "full_name": "Kris Jorge"}
    ctx = _ctx(leads=[lead], active_lead=lead)
    run(tools.dispatch("log_outcome", {"crm_status": "not_interested",
                                       "summary": "DO NOT CALL/TEXT: asked us to stop texting"}, ctx, "t"))
    _, data, meta = dbfake["updates"][0]
    assert meta["do_not_call"] is True and meta["do_not_text"] is True and data["queue_status"] == "not_interested"
    assert dbfake["staff"]


def test_log_outcome_complete_keeps_booked(dbfake):
    lead = {"id": LEAD_ID, "full_name": "Kris Jorge", "lead_outcome": "booked"}
    ctx = _ctx(leads=[lead], active_lead=lead)
    out = run(tools.dispatch("log_outcome", {"crm_status": "complete", "summary": "Booked. Asked about: parking"}, ctx, "t"))
    _, data, meta = dbfake["updates"][0]
    assert data == {"queue_status": "complete"} and meta["sms_last_outcome"]["status"] == "complete"
    assert not out.needs_staff and not dbfake["staff"] and "do_not_text" not in meta


def test_unknown_tool():
    out = run(tools.dispatch("transfer_to_front_desk", {}, _ctx(), "t"))
    assert "Unknown tool" in out.text and not out.side_effect
