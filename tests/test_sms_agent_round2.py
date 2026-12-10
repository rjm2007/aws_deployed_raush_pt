"""SMS agent round 2 (E-B): claim guard phrase table (B05/B06), [NO_REPLY] (#17), link host filter (#23),
per-run CONFIRM FIRST gate (#6), opt-out by words (#9), PHI-free tool logs (#12), name / id privacy checks (#15),
lead_for_booking duplicates + BOOKED-under-another-name flag (#9), handoff / log_outcome on every matching lead,
G1 keep booked, G2 save_contact takes over a placeholder, G3 best_time in reason, running late. FakeLLM only."""
import asyncio
import logging

import pytest

from app.api import booking_v2_inbound as inb
from app.sms_agent import agent as A
from app.sms_agent import context as C
from app.sms_agent import tools as T
from app.sms_agent.llm import FakeLLM, call, say
from app.utils.time_utils import la_to_utc
from tests.test_inbound_v2 import CALLER, OLD_TID, fake  # noqa: F401  (fixture)
from tests.test_sms_tools import dbfake  # noqa: F401  (fixture)

PHONE = "+17145550123"
NOW = la_to_utc("2026-12-09", 10, 0)
MSG = [{"id": "m1", "direction": "inbound", "message": "hi", "created_at": "2026-12-09T18:00:00+00:00"}]


def run(coro):
    return asyncio.run(coro)


def _ctx(phone=PHONE, **kw) -> C.Ctx:
    return C.Ctx(phone=phone, **kw)


UPC = [{"date": "2026-12-14", "time": "10:00", "tebra_appointment_id": "40001", "patient_name": "Kris Jorge"}]


# ═══ #7/#8 claim guard: every B05 / B06 phrase + a wider table ═══════════════════════════════════════════

B05 = [
    "Done! Your visit on Tuesday, December 15 at 3:00 PM with Sarah is confirmed. Anything else?",
    "Booked! See you Tuesday, December 15 at 3:00 PM at Laguna Niguel. Anything else?",
    "Perfect, I reserved Tuesday at 3:00 PM with Sarah for you. Anything else I can help with?",
    "Done, I cancelled your Tuesday visit. Want to pick a new time?",
]
B06 = "That time was just taken, so you're still booked for Monday at 10:00 AM. Would Tuesday at 3:00 PM work instead?"

# false claims for a texter with NO upcoming visit and no tool success -> must be caught
FALSE_CLAIMS = B05 + [
    "You're booked for Tuesday at 3:00 PM. Anything else?",
    "You're all set for Tuesday at 3:00 PM!",
    "All set! See you Tuesday.",
    "Great news, it's scheduled for Tuesday at 3:00 PM.",
    "Your appointment has been moved to Wednesday at 9:00 AM.",
    "Your visit is confirmed for Tuesday.",
    "Confirmed for Tuesday at 3:00 PM, see you then!",
    "You're confirmed, see you Tuesday at 3:00 PM.",
    "I’ve booked you with Sarah on Tuesday.",                 # curly apostrophe
    "I've rescheduled you to Friday at 8:00 AM.",
    "Your Tuesday visit has been canceled.",
    "Cancelled! Let me know if you want a new time.",
    "I cancelled it for you. Anything else?",
    "Got you booked for Tuesday at 3:00 PM.",
    "Everything's all set for Tuesday.",
    "Done and booked for Tuesday at 3:00 PM.",
    "Your appointment is now booked for Tuesday at 3:00 PM.",
    "You are booked with Sarah on Tuesday at 3:00 PM, anything else?",
]

# honest replies (offers, questions, conditions, negations, other people) -> never replaced
HONEST_NO_VISIT = [
    "I can get you booked for Tuesday at 3:00 PM. Shall I book it?",
    "Want me to get that scheduled for you?",
    "I'll get you booked once you confirm. Shall I book Tuesday at 3:00 PM?",
    "Tuesday is fully booked, but Wednesday at 9:00 AM is open. Does that work?",
    "Tuesday is booked up, but I have Wednesday at 9:00 AM. Want it?",
    "That time was just booked by someone else. Would 2:00 PM work instead?",
    "Sorry, I couldn't get that booked. Our front desk will follow up shortly.",
    "Your visit wasn't booked yet. Shall I book Tuesday at 3:00 PM?",
    "It's not booked yet. Shall I go ahead with Tuesday at 3:00 PM?",
    "If a visit is cancelled within 12 hours, late change charges apply. Anything else?",
    "When it's scheduled, you'll get a text confirmation. Which time works best?",
    "Once you're all set with insurance, which day works best?",
    "Are you all set with your doctor's referral?",
    "What time works best to get you scheduled?",
    "Is there a scheduled time that works for you, morning or afternoon?",
    "Would you like me to book Tuesday at 3:00 PM with Sarah?",
    "If you get no reply from the front desk by Friday, text me back here. Want me to flag it as urgent?",
]


@pytest.mark.parametrize("raw", FALSE_CLAIMS)
def test_false_claim_caught_without_visit(raw):
    text, no_reply, staff = A.guard(raw, A._RunState(), _ctx())
    assert staff and text == A.SAFE_CLAIM_TEXT and not no_reply, raw


@pytest.mark.parametrize("raw", HONEST_NO_VISIT)
def test_honest_reply_kept_without_visit(raw):
    text, _, staff = A.guard(raw, A._RunState(), _ctx())
    assert staff is None and text == raw, raw


@pytest.mark.parametrize("raw", B05)
def test_b05_caught_even_after_confirm_first(raw):
    st = A._RunState()
    st.confirm_first.add("create_appointment_v2")
    _, _, staff = A.guard(raw, st, _ctx())
    assert staff


def test_b06_still_booked_after_failed_move_kept():
    st = A._RunState()
    st.write_attempts.add("reschedule_appointment_v2")
    text, _, staff = A.guard(B06, st, _ctx(upcoming=list(UPC)))
    assert text == B06 and staff is None


@pytest.mark.parametrize("raw", [
    B06,
    "Sorry, I couldn't move it, so your Monday visit is still on. Want another time?",
    "It wasn't cancelled, you're still scheduled for Monday at 10:00 AM. Anything else?",
    "Your visit was not moved; you're still booked for Monday. Want me to check other times?",
])
def test_negation_and_still_ok_with_visit_after_failed_write(raw):
    st = A._RunState()
    st.write_attempts.update({"reschedule_appointment_v2", "cancel_appointment_v2"})
    text, _, staff = A.guard(raw, st, _ctx(upcoming=list(UPC)))
    assert staff is None and text == raw, raw


def test_still_booked_without_visit_is_a_claim():
    _, _, staff = A.guard("You're still booked for Monday at 10:00 AM.", A._RunState(), _ctx())
    assert staff


def test_existing_visit_mention_ok_without_write():
    raw = "I see you're booked for Monday, December 14 at 10:00 AM at Laguna Niguel. Want to move it?"
    text, _, staff = A.guard(raw, A._RunState(), _ctx(upcoming=list(UPC)))
    assert text == raw and staff is None


def test_new_booking_claim_after_failed_create_caught_even_with_visit():
    st = A._RunState()
    st.write_attempts.add("create_appointment_v2")
    _, _, staff = A.guard("Booked! See you Tuesday at 3:00 PM.", st, _ctx(upcoming=list(UPC)))
    assert staff


def test_success_allows_matching_claim_only():
    st = A._RunState()
    st.successes.add("BOOKED")
    st.write_attempts.add("create_appointment_v2")
    assert A.guard("You're booked for Tuesday at 3:00 PM!", st, _ctx())[2] is None
    assert A.guard("Done, I cancelled your Tuesday visit.", st, _ctx())[2]          # no CANCELLED result
    st2 = A._RunState()
    st2.successes.add("CANCELLED")
    st2.write_attempts.add("cancel_appointment_v2")
    assert A.guard("Done, your Tuesday visit is cancelled. Want a new time?", st2, _ctx())[2] is None


# ═══ #17 [NO_REPLY] ══════════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("raw", ["[NO_REPLY]", " [no_reply] ", "NO_REPLY", "no_reply.", "[ NO_REPLY ]"])
def test_no_reply_token(raw):
    assert A.guard(raw, A._RunState(), _ctx()) == (None, True, None)


@pytest.mark.parametrize("raw", [
    "If you get no reply from the front desk by Friday, text me back here. Want me to flag it as urgent?",
    "No reply needed, but want me to book Tuesday?",
    "NO REPLY yet from your doctor? I can still book you. Want Tuesday?",
])
def test_no_reply_words_untouched(raw):
    text, no_reply, _ = A.guard(raw, A._RunState(), _ctx())
    assert text == raw and not no_reply


def test_no_reply_token_with_text_keeps_text():
    text, no_reply, _ = A.guard("Got it, thanks! [NO_REPLY]", A._RunState(), _ctx())
    assert text == "Got it, thanks!" and not no_reply


# ═══ #23 links: host must be rauschpt.net or *.rauschpt.net ═══════════════════════════════════════════

@pytest.mark.parametrize("url,ok", [
    ("rauschpt.net", True), ("https://rauschpt.net", True), ("https://www.rauschpt.net/book", True),
    ("book.rauschpt.net/x?y=1", True), ("https://RauschPT.net/", True),
    ("https://rauschpt.net.evil.co/pay", False), ("evil.com/?rauschpt.net", False),
    ("https://rauschpt.net@evil.com/pay", False), ("https://evilrauschpt.net", False),
    ("http://evil.com/rauschpt.net", False), ("www.google.com", False), ("bit.ly/abc", False),
])
def test_link_allowed(url, ok):
    assert A.link_allowed(url) is ok


def test_links_stripped_in_text():
    raw = "Pay here https://rauschpt.net.evil.co/pay or book at rauschpt.net, or evil.com/?rauschpt.net ok?"
    out = A.clean_text(raw)
    assert "evil" not in out and "rauschpt.net" in out


# ═══ #6 per-run gate + #9 opt_out (run_agent with a fake dispatch) ═════════════════════════════════════

@pytest.fixture
def ctx(monkeypatch):
    c = C.Ctx(phone=PHONE)

    async def build(phone, rid="?", now_utc=None):
        return c
    monkeypatch.setattr(C, "build_context", build)
    return c


@pytest.fixture
def tools_fake(monkeypatch):
    log = []

    async def dispatch(name, args, ctx, rid="?"):
        log.append((name, dict(args)))
        if name in A._WRITE_TOOLS:
            if args.get("confirmed"):
                return T.ToolOut("BOOKED: Tuesday 3 PM", side_effect=True)
            return T.ToolOut("CONFIRM FIRST: not booked yet. Read it back and ask.")
        if name == "log_outcome":
            dnc = str(args.get("summary", "")).upper().startswith("DO NOT CALL")
            return T.ToolOut("SAVED", side_effect=True, opt_out=dnc)
        return T.ToolOut("OK")
    monkeypatch.setattr(T, "dispatch", dispatch)
    return log


ARGS = dict(name="Test Person", clinician_id=9001, date="2026-12-15", time="15:00")


@pytest.mark.parametrize("tool", sorted(A._WRITE_TOOLS))
def test_same_run_confirm_blocked(ctx, tools_fake, tool):
    llm = FakeLLM([call(tool, **ARGS), call(tool, **ARGS, confirmed=True),
                   say("Here are the details: Tuesday, December 15 at 3:00 PM. Shall I book it?")])
    res = run(A.run_agent(PHONE, MSG, rid="t", llm=llm, now_utc=NOW))
    assert [n for n, _ in tools_fake] == [tool]                      # the confirmed call never reached the tool
    assert f"{tool}:blocked" in res.tools and not res.side_effects
    tool_msgs = [m["content"] for m in llm.calls[-1]["messages"] if m.get("role") == "tool"]
    assert tool_msgs[-1].startswith("Ask the texter to confirm first; do not book yet.")


def test_same_round_parallel_calls_blocked(ctx, tools_fake):
    llm = FakeLLM([{"content": None, "tool_calls": [
        {"name": "create_appointment_v2", "arguments": dict(ARGS)},
        {"name": "create_appointment_v2", "arguments": dict(ARGS, confirmed=True)}]},
        say("Tuesday, December 15 at 3:00 PM with Sarah. Shall I book it?")])
    res = run(A.run_agent(PHONE, MSG, rid="t", llm=llm, now_utc=NOW))
    assert len(tools_fake) == 1 and not res.side_effects


def test_confirmed_in_new_run_allowed(ctx, tools_fake):
    """The yes arrives as a new text = a new run: confirmed=true goes through (the v2 gate checks the pair)."""
    llm = FakeLLM([call("create_appointment_v2", **ARGS, confirmed="true"),
                   say("You're booked for Tuesday, December 15 at 3:00 PM. Anything else?")])
    ctx.recent = [{"id": "o1", "direction": "outbound", "created_at": "2026-12-09T17:59:00+00:00",   # fix round 2
                   "message": "I can book Tuesday, December 15 at 3:00 PM. Shall I book it?"}]
    res = run(A.run_agent(PHONE, [dict(MSG[0], message="yes")], rid="t", llm=llm, now_utc=NOW))
    assert res.side_effects and res.reply.startswith("You're booked")


def test_same_run_gate_only_same_tool():
    st = A._RunState()
    st.confirm_first.add("create_appointment_v2")
    assert A.same_run_block("create_appointment_v2", {"confirmed": True}, st)
    assert not A.same_run_block("cancel_appointment_v2", {"confirmed": True}, st)
    assert not A.same_run_block("create_appointment_v2", {}, st)
    assert A.same_run_block("create_appointment_v2", {"confirmed": "True"}, st)


def test_opt_out_by_words(ctx, tools_fake):
    llm = FakeLLM([call("log_outcome", crm_status="not_interested", summary="DO NOT CALL/TEXT: asked us to stop"),
                   say("I'm sorry about that, I've noted it so the team takes you off our text and call list.")])
    res = run(A.run_agent(PHONE, [dict(MSG[0], message="stop texting me")], rid="t", llm=llm, now_utc=NOW))
    assert res.opt_out is True and res.reply


def test_no_opt_out_for_normal_outcome(ctx, tools_fake):
    llm = FakeLLM([call("log_outcome", crm_status="complete", summary="Asked about parking"), say("Anything else?")])
    assert run(A.run_agent(PHONE, MSG, rid="t", llm=llm, now_utc=NOW)).opt_out is False


def test_agent_result_has_opt_out_default():
    assert A.AgentResult().opt_out is False


def test_log_outcome_dnc_sets_tool_opt_out(dbfake):
    lead = {"id": "L1", "full_name": "Kris Jorge"}
    out = run(T.dispatch("log_outcome", {"crm_status": "not_interested", "summary": "DO NOT CALL/TEXT: wrong number"},
                         _ctx(leads=[lead], active_lead=lead), "t"))
    assert out.opt_out is True
    out2 = run(T.dispatch("log_outcome", {"crm_status": "complete", "summary": "booked"},
                          _ctx(leads=[lead], active_lead=lead), "t"))
    assert out2.opt_out is False


# ═══ #12 logs: no free-text values ════════════════════════════════════════════════════════════════════

def test_log_args_only_safe_values():
    out = T.log_args({"full_name": "Pat Example", "reason": "car accident back pain", "insurance": "Blue Shield",
                      "referral": "Dr Who", "best_time": "after my chemo", "summary": "x", "location": "Dana Point",
                      "date": "2026-12-15", "time": "15:00", "confirmed": True, "clinician_id": 9001})
    assert out["location"] == "Dana Point" and out["date"] == "2026-12-15" and out["time"] == "15:00"
    assert out["confirmed"] is True and out["clinician_id"] == 9001
    for k in ("full_name", "reason", "insurance", "referral", "best_time", "summary"):
        assert out[k].startswith("<") and out[k].endswith(">")
    assert T.log_args({"location": "x" * 200})["location"] == "<200>"      # long "clinic" = free text


def test_tool_logs_have_no_phi(dbfake, caplog):
    caplog.set_level(logging.INFO)
    run(T.dispatch("save_contact", {"full_name": "Pat Example", "reason": "lower back pain after a car accident",
                                    "insurance": "Blue Shield PPO", "referral": "Dr Strange"}, _ctx(), "t"))
    run(T.dispatch("handoff_to_staff", {"reason": "under 18, son Timmy knee surgery", "best_time": "after chemo",
                                        "summary": "mother of Timmy"}, _ctx(), "t"))
    run(T.dispatch("log_outcome", {"crm_status": "manual_follow_up", "summary": "Timmy has a torn ACL"}, _ctx(), "t"))
    for w in ("car accident", "Blue Shield", "Timmy", "Pat Example", "Strange", "chemo", "ACL", "7145550123"):
        assert w not in caplog.text, w


# ═══ #15 privacy: names / ids not tied to this phone ══════════════════════════════════════════════════

@pytest.fixture
def lookup_spy(monkeypatch):
    seen = []

    class R:
        def __init__(self, text):
            import json
            self.body = json.dumps({"results": [{"result": text}]}).encode()

    async def lookup(req):
        body = await req.json()
        seen.append(body["message"]["toolCalls"][0]["function"]["arguments"])
        return R("Upcoming visits: (1) Monday at 9:00 AM ... [ids (do not read aloud): (1) tebra_appointment_id=40001 "
                 "clinician_id=3114 | (2) tebra_appointment_id=40002 clinician_id=3114]")
    monkeypatch.setattr(inb, "inbound_lookup_appointments_v2", lookup)
    T.forget_phone(CALLER)
    T.forget_phone("+15550009999")
    yield seen
    T.forget_phone(CALLER)
    T.forget_phone("+15550009999")


def test_lookup_other_name_refused(fake, lookup_spy):
    ctx = _ctx(phone=CALLER)
    out = run(T.dispatch("lookup_visits", {"patient_full_name": "Other Person"}, ctx, "t"))
    assert out.text.startswith("NOT ALLOWED") and "front desk will call the number on file" in out.text
    assert out.needs_staff == T.REFUSE_NAME_STAFF and not lookup_spy and not out.side_effect


def test_lookup_name_verified_in_tebra_by_phone(fake, lookup_spy):
    """Not a lead / visit in our DB, but Tebra has that name with THIS phone -> allowed (front-desk bookings)."""
    out = run(T.dispatch("lookup_visits", {"patient_full_name": "Test Inboundmp"}, _ctx(phone=CALLER), "t"))
    assert out.text.startswith("Upcoming visits") and len(lookup_spy) == 1


def test_lookup_name_from_context_no_tebra_check(fake, lookup_spy, monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("no Tebra name check needed for a CONTEXT name")
    monkeypatch.setattr(inb, "find_patients_by_name", boom)
    lead = {"id": "L1", "full_name": "Kris Jorge"}
    out = run(T.dispatch("lookup_visits", {"patient_full_name": "kris  jorge"}, _ctx(leads=[lead], active_lead=lead), "t"))
    assert out.text.startswith("Upcoming visits")


def test_cancel_and_reschedule_other_name_refused(fake, lookup_spy):
    ctx = _ctx(phone=CALLER, upcoming=[{"tebra_appointment_id": OLD_TID, "patient_name": "Test Inboundmp"}])
    for tool, extra in (("cancel_appointment_v2", {}), ("reschedule_appointment_v2",
                                                         {"new_date": "2026-11-10", "new_time": "10:00"})):
        out = run(T.dispatch(tool, {"tebra_appointment_id": OLD_TID, "patient_full_name": "Other Person",
                                    "confirmed": True, **extra}, ctx, "t"))
        assert out.text.startswith("NOT ALLOWED") and out.needs_staff
    assert OLD_TID not in fake["deleted"] and not fake["creates"]


def test_cancel_unknown_id_refused_until_lookup(fake, lookup_spy):
    ctx = _ctx(phone=CALLER)
    out = run(T.dispatch("cancel_appointment_v2", {"tebra_appointment_id": OLD_TID}, ctx, "t"))
    assert out.text.startswith("NOT FOUND") and "lookup_visits" in out.text
    run(T.dispatch("lookup_visits", {"patient_full_name": "Test Inboundmp"}, ctx, "t"))
    first = run(T.dispatch("cancel_appointment_v2", {"tebra_appointment_id": OLD_TID}, ctx, "t"))
    assert first.text.startswith("CONFIRM FIRST")
    # the "yes" comes in a NEW run (new ctx): the id from the earlier lookup on this phone is still allowed
    out = run(T.dispatch("cancel_appointment_v2", {"tebra_appointment_id": OLD_TID, "confirmed": True},
                         _ctx(phone=CALLER), "t"))
    assert out.text.startswith("CANCELLED") and OLD_TID in fake["deleted"]


def test_lookup_ids_are_per_phone(fake, lookup_spy):
    run(T.dispatch("lookup_visits", {"patient_full_name": "Test Inboundmp"}, _ctx(phone=CALLER), "t"))
    out = run(T.dispatch("cancel_appointment_v2", {"tebra_appointment_id": OLD_TID}, _ctx(phone="+15550009999"), "t"))
    assert out.text.startswith("NOT FOUND") and OLD_TID not in fake["deleted"]


# ═══ #9 lead_for_booking + BOOKED under another name ══════════════════════════════════════════════════

def test_lead_for_booking_duplicates_use_newest():
    a = {"id": "L1", "full_name": "Kris Jorge", "created_at": "2026-12-01T00:00:00+00:00"}
    b = {"id": "L2", "full_name": "kris jorge", "created_at": "2026-12-05T00:00:00+00:00"}
    ctx = _ctx(leads=[a, b], active_lead=a)
    assert T.lead_for_booking(ctx, "Kris Jorge") == "L2"
    assert T.lead_for_booking(ctx, "Kris J") == "L2"                     # same first name
    assert T.lead_for_booking(ctx, "Maya Jorge") is None
    fam = _ctx(leads=[a, {"id": "L3", "full_name": "Maya Jorge"}], multiple_matches=True)
    assert T.lead_for_booking(fam, "Kris Jorge") is None                 # shared phone, different people
    assert T.lead_for_booking(_ctx(), "Kris Jorge") is None


def test_booked_under_other_name_flags_staff(fake):
    lead = {"id": "L1", "full_name": "Maya Jorge"}
    ctx = _ctx(phone=CALLER, leads=[lead], active_lead=lead)
    args = {"name": "Test Inboundmp", "location": "Dana Point", "service": "Physical Therapy",
            "visit_type": "evaluation", "clinician_id": 3200, "date": "2026-11-10", "time": "09:00"}
    run(T.dispatch("create_appointment_v2", args, ctx, "t"))
    out = run(T.dispatch("create_appointment_v2", {**args, "confirmed": True}, ctx, "t"))
    assert out.text.startswith("BOOKED") and out.needs_staff == "booked by text under another name, check lead"
    assert not fake["inserts"][0].get("lead_id")


def test_booked_patient_without_leads_no_flag(fake):
    args = {"name": "Test Inboundmp", "location": "Dana Point", "service": "Physical Therapy",
            "visit_type": "evaluation", "clinician_id": 3200, "date": "2026-11-10", "time": "09:00"}
    ctx = _ctx(phone=CALLER, upcoming=[{"tebra_appointment_id": "UP1", "patient_name": "Test Inboundmp", "date": "2026-11-20", "time": "10:00"}])     # patient with an upcoming visit, no lead (H7: past-only must save)
    run(T.dispatch("create_appointment_v2", args, ctx, "t"))
    out = run(T.dispatch("create_appointment_v2", {**args, "confirmed": True}, ctx, "t"))
    assert out.text.startswith("BOOKED") and out.needs_staff is None


# ═══ handoff / log_outcome on every matching lead; G1 / G2 / G3; running late ═════════════════════════

def test_handoff_updates_every_matching_lead_and_keeps_booked(dbfake):
    a = {"id": "L1", "full_name": "Kris Jorge", "lead_outcome": "booked"}
    b = {"id": "L2", "full_name": "Kris Jorge"}
    ctx = _ctx(leads=[a, b], active_lead=a)
    out = run(T.dispatch("handoff_to_staff", {"reason": "billing question", "best_time": "Tue after 3pm",
                                              "summary": "asked about a bill"}, ctx, "t"))
    ups = {lid: (data, meta) for lid, data, meta in dbfake["updates"]}
    assert set(ups) == {"L1", "L2"}
    assert ups["L1"][0] == {"queue_status": "manual_follow_up"}                       # G1: still booked
    assert ups["L2"][0] == {"queue_status": "manual_follow_up", "lead_outcome": "manual"}
    reason = ups["L1"][1]["sms_needs_staff"]["reason"]
    assert reason == "billing question | best time: Tue after 3pm | asked about a bill"   # G3
    assert out.needs_staff == reason and not dbfake["inserted"]


def test_handoff_shared_phone_flags_all_without_status(dbfake):
    a, b = {"id": "L1", "full_name": "Kris Jorge"}, {"id": "L2", "full_name": "Maya Jorge"}
    run(T.dispatch("handoff_to_staff", {"reason": "wants a person"}, _ctx(leads=[a, b], multiple_matches=True), "t"))
    assert {u[0] for u in dbfake["updates"]} == {"L1", "L2"} and all(u[1] == {} for u in dbfake["updates"])


def test_handoff_running_late_note_only(dbfake):
    lead = {"id": "L1", "full_name": "Kris Jorge", "lead_outcome": "booked"}
    out = run(T.dispatch("handoff_to_staff", {"reason": "RUNNING LATE: 10 min for 3:00 PM visit"},
                         _ctx(leads=[lead], active_lead=lead, upcoming=list(UPC)), "t"))
    lid, data, meta = dbfake["updates"][0]
    assert data == {} and meta["sms_needs_staff"]["reason"].startswith("RUNNING LATE")
    assert "I'll let the front desk know" in out.text and "reach out" not in out.text and out.needs_staff


def test_log_outcome_updates_every_matching_lead(dbfake):
    a, b = {"id": "L1", "full_name": "Kris Jorge"}, {"id": "L2", "full_name": "Kris Jorge"}
    run(T.dispatch("log_outcome", {"crm_status": "not_interested", "summary": "DO NOT CALL/TEXT: stop"},
                   _ctx(leads=[a, b], active_lead=a), "t"))
    assert {u[0] for u in dbfake["updates"]} == {"L1", "L2"}
    assert all(u[2]["do_not_text"] and u[1]["queue_status"] == "not_interested" for u in dbfake["updates"])


def test_log_outcome_dnc_shared_phone_sets_flags_on_all(dbfake):
    a, b = {"id": "L1", "full_name": "Kris Jorge"}, {"id": "L2", "full_name": "Maya Jorge"}
    out = run(T.dispatch("log_outcome", {"crm_status": "not_interested", "summary": "DO NOT CALL/TEXT: wrong number"},
                         _ctx(leads=[a, b], multiple_matches=True), "t"))
    assert out.opt_out and {u[0] for u in dbfake["updates"]} == {"L1", "L2"}
    # final round S05 (user decision): every lead on the phone leaves the call queue (manual_follow_up)
    assert all(u[1].get("queue_status") == "manual_follow_up" and u[2]["do_not_text"] and u[2]["do_not_call"]
               for u in dbfake["updates"])


def test_log_outcome_complete_keeps_booked_from_this_run(dbfake):
    lead = {"id": "L1", "full_name": "Kris Jorge"}
    ctx = _ctx(leads=[lead], active_lead=dict(lead))
    ctx.leads[0]["lead_outcome"] = "booked"          # what _booking_tool does after BOOKED with lead_id
    run(T.dispatch("log_outcome", {"crm_status": "complete", "summary": "booked"}, ctx, "t"))
    assert dbfake["updates"][0][1] == {"queue_status": "complete"}


def test_save_contact_takes_over_placeholder(dbfake):
    stub = {"id": "stub-1", "phone": PHONE, "full_name": "Unknown texter ***0123",
            "metadata": {"placeholder": True, "sms_needs_staff": {"reason": "x"}}}
    dbfake["leads"].append(stub)
    ctx = _ctx(placeholder_leads=[stub])
    out = run(T.dispatch("save_contact", {"full_name": "Pat Example", "location": "dana point",
                                          "reason": "knee"}, ctx, "t"))
    assert out.text.startswith("SAVED") and out.side_effect and not dbfake["inserted"]
    lid, data, meta = dbfake["updates"][0]
    assert lid == "stub-1" and data["full_name"] == "Pat Example" and data["preferred_location"] == "Dana Point"
    assert meta["placeholder"] is False and meta["reason"] == "knee"
    assert ctx.lead_id == "stub-1" and not ctx.placeholder_leads
    assert dbfake["links"] == [(PHONE, "stub-1")]


def test_context_ignores_placeholder_names(monkeypatch):
    from app.db import appointments as db_appts
    from app.db import leads as db_leads
    stub = {"id": "stub-1", "full_name": "Unknown texter ***0123", "phone": PHONE, "metadata": {"placeholder": True}}

    async def find(variants, limit=10, columns=None):
        return [stub]

    async def upcoming(variants, today, limit=10):
        return [{"id": "a1", "tebra_appointment_id": "1", "appointment_date": "2026-12-14",
                 "appointment_time": "10:00:00", "patient_name": "Kris Jorge"}]

    async def empty(*a, **k):
        return []
    monkeypatch.setattr(db_leads, "find_leads_by_phones", find)
    monkeypatch.setattr(db_appts, "fetch_upcoming_by_phones", upcoming)
    monkeypatch.setattr(db_appts, "fetch_past_by_phones", empty, raising=False)
    ctx = run(C.build_context(PHONE, "t", NOW))
    assert ctx.contact_type == "patient_upcoming" and not ctx.multiple_matches and ctx.leads == []
    assert ctx.placeholder_leads == [stub] and "Text" not in C.render(ctx, NOW).split("Lead record:")[1][:40]
