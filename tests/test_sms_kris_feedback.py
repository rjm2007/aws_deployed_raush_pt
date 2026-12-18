"""Client test feedback (Kris, Dec 2026): the texter named a clinic but the lead showed "Not assigned".
clinics.py (typos), tools._clinic, agent.AgentResult.locations, pipeline.remember_location (never overwrites)."""

import types

import pytest

from app.services import twilio_service
from app.sms_agent import clinics, pipeline, tools
from tests.sms_fakes import agent_result
from tests.test_sms_pipeline import PHONE, env, inbound, run  # noqa: F401  (env = pytest fixture)

LN, DP, MV = "Laguna Niguel", "Dana Point", "Mission Viejo"


@pytest.mark.parametrize("text, want", [
    ("Hi! I want to inquire about your hours for Saturday for Laguna Niguel", LN),
    ("laguna nigel pls", LN), ("Laguna Niguell", LN), ("lagunaniguel", LN), ("LAGUNA NIQUEL?", LN),
    ("the niguel one", LN), ("dana point", DP), ("Dana Pt works", DP), ("danapoint", DP), ("Dana Pointe", DP),
    ("mission viejo", MV), ("Mission Veijo", MV), ("misson viejo", MV), ("viejo", MV), ("mision viego", MV),
    ("fort fitness", clinics.FORT_FITNESS), ("laguna hills", clinics.FORT_FITNESS),
])
def test_clinic_of_names_and_typos(text, want):
    assert clinics.clinic_of(text) == want


@pytest.mark.parametrize("text", [
    "", None, "hi", "my name is Dana Smith", "Nigel here", "on a mission to get better", "laguna", "laguna beach",
    "I live near Dana Point but Laguna Niguel is ok too", "can I book friday", "my video call", "Laguna",
])
def test_clinic_of_none_or_unsure(text):
    assert clinics.clinic_of(text) is None


def test_pick_location_order():
    assert clinics.pick_location(["hi", "Dana Point please"], ["Laguna Niguel"], ["mission viejo"]) == DP
    assert clinics.pick_location(["thanks"], ["Laguna Niguel", "Mission Viejo"], []) == MV      # last tool call
    assert clinics.pick_location(["thanks"], [], ["older text", "mission viejo"]) == MV
    assert clinics.pick_location([], [], []) is None


def test_tools_clinic_accepts_typos():
    assert tools._clinic("Laguna Niguel") == LN
    assert tools._clinic("laguna nigel") == LN
    assert tools._clinic("Mission Veijo") == MV
    assert tools._clinic("anywhere") is None


# ─── pipeline: the Kris case end to end (FakeCore DB, Twilio rejects the reply) ─────────────────────────────

def _twilio_rejects(monkeypatch):
    async def rejected(to, body):
        return False, None, "Twilio 21408"
    monkeypatch.setattr(twilio_service, "twilio_send_sms", rejected)


def test_failed_reply_placeholder_gets_named_clinic(env, monkeypatch):
    _twilio_rejects(monkeypatch)

    async def go():
        await inbound(env, "Hi! I want to inquire about your hours for Saturday for Laguna Niguel")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    leads = env.db.rows("leads")
    assert len(leads) == 1
    lead = leads[0]
    assert lead["metadata"]["placeholder"] is True
    assert lead["metadata"]["sms_needs_staff"]["reason"] == pipeline.SEND_FAILED_REASON
    assert lead["preferred_location"] == LN
    assert env.db.outbound(PHONE)[-1]["status"] == "failed"


def test_existing_location_never_overwritten(env):
    env.db.rows("leads").append({"id": "11111111-1111-4111-8111-111111111111", "phone": PHONE, "full_name": "Pat Lee",
                                 "preferred_location": DP, "metadata": {}, "updated_at": "2026-12-01T00:00:00+00:00"})

    async def go():
        await inbound(env, "can I come to laguna niguel instead")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    run(go())
    assert env.db.rows("leads")[0]["preferred_location"] == DP


def test_empty_lead_gets_clinic_from_tool_args(env):
    env.agent.behavior = lambda phone, msgs: types.SimpleNamespace(
        **vars(agent_result("I have Monday at 9:00 AM. Which works?")), locations=["mission viejo"])
    env.db.rows("leads").append({"id": "22222222-2222-4222-8222-222222222222", "phone": PHONE, "full_name": "Pat Lee",
                                 "preferred_location": None, "metadata": {}, "updated_at": "2026-12-01T00:00:00+00:00"})

    async def go():
        await inbound(env, "any openings monday?")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    assert env.db.rows("leads")[0]["preferred_location"] == MV


def test_two_leads_no_thread_lead_left_alone(env):
    for n in ("3", "4"):
        env.db.rows("leads").append({"id": f"{n * 8}-{n * 4}-4{n * 3}-8{n * 3}-{n * 12}", "phone": PHONE,
                                     "full_name": f"Person {n}", "preferred_location": None, "metadata": {},
                                     "updated_at": "2026-12-01T00:00:00+00:00"})

    async def go():
        await inbound(env, "dana point please")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    run(go())
    assert [l["preferred_location"] for l in env.db.rows("leads")] == [None, None]


def test_remember_location_never_raises(monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(pipeline.db_leads, "find_leads_by_phones", boom)
    assert run(pipeline.remember_location(PHONE, None, [{"message": "laguna niguel"}], None, "t")) is None


# ─── agent records tool location args ──────────────────────────────────────────────────────────────────────

def test_agent_result_records_tool_locations():
    from app.sms_agent.agent import _LOCATION_TOOLS, AgentResult
    assert AgentResult().locations == []
    assert {"check_availability_v2", "create_appointment_v2", "save_contact"} <= _LOCATION_TOOLS


# ─── unknown texter: the FAQ reply asks the name; a name answer must be saved (one nudge) ────────────────────

def _ctx(kind="unknown", last="Laguna Niguel is open Saturday 8 AM to 5 PM. If you'd like to book, what's your first and last name?"):
    return types.SimpleNamespace(contact_type=kind, recent=[{"direction": "inbound", "message": "sat hours?"},
                                                            {"direction": "outbound", "message": last}])


def test_unsaved_name_nudge():
    from app.sms_agent import turn_checks as tc
    from app.sms_agent.agent import unsaved_name
    assert tc.asks_name("If you'd like to book, what's your first and last name?")
    new = [{"message": "Jordan Smsagent"}]
    assert unsaved_name(_ctx(), new, []) == "Jordan Smsagent"
    assert unsaved_name(_ctx(), new, ["save_contact"]) is None                 # already saved
    assert unsaved_name(_ctx("lead_intro_sent"), new, []) is None              # known lead: never
    assert unsaved_name(_ctx(last="Which clinic works best?"), new, []) is None  # we did not ask the name
    assert unsaved_name(_ctx(), [{"message": "what time on saturday?"}], []) is None
