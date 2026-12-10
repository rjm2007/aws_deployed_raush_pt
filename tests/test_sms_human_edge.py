"""Human-edge fix round (Dec 10 2026, tests/sms_agent/REPORT_human_edge.md): H1-H7 + M1-M5, M8, M10, M11, M13,
M17. FakeLLM / fake tools only (no network). Both ways for every guard."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.sms_agent import agent as A
from app.sms_agent import context as C
from app.sms_agent import quiet_hours
from app.sms_agent import tools as T
from app.sms_agent import turn_checks as tc
from app.sms_agent.llm import FakeLLM, call, say

PHONE = "+15555550142"
NOW = datetime(2026, 12, 10, 18, 2, tzinfo=timezone.utc)          # Thu 10:02 AM Pacific
READBACK = "I can book Thursday, December 10 at 11:30 AM with Bailey at Laguna Niguel. Shall I book it?"
OFFER_NOTE = ("check_availability_v2 ids: [ids (do not text these): location=Laguna Niguel visit_type=evaluation | "
              "Bailey Advincula=5776 2026-12-10 11:30 | Byron Samayoa=5490 2026-12-10 12:00]")
ARGS = {"name": "Maria", "location": "Laguna Niguel", "visit_type": "evaluation", "clinician_id": 5776,
        "date": "2026-12-10", "time": "11:30"}


def run(coro):
    return asyncio.run(coro)


def _iso(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def _ctx(last_text: str | None = READBACK, last_at: float = 1, notes: str | None = OFFER_NOTE) -> C.Ctx:
    lead = {"id": "L1", "full_name": "Maria Lopez", "preferred_location": "Laguna Niguel",
            "service_of_interest": "Physical Therapy"}
    rec = [{"id": "h1", "direction": "inbound", "message": "first one", "created_at": _iso(2)}]
    if last_text is not None:
        rec.append({"id": "h2", "direction": "outbound", "intent": "elliot", "message": last_text,
                    "created_at": _iso(last_at), "meta": {"tool_notes": notes} if notes else None})
    return C.Ctx(phone=PHONE, contact_type="lead_intro_sent", leads=[lead], active_lead=dict(lead), recent=rec)


class Tools:
    """Fake tools with the real two-step gate shape: first call CONFIRM FIRST, confirmed=true after it -> BOOKED."""

    def __init__(self):
        self.calls, self.pending = [], set()

    async def __call__(self, name, args, ctx, rid="?"):
        self.calls.append((name, dict(args or {})))
        key = A.args_key(args)
        if name == "create_appointment_v2":
            if A._truthy(args.get("confirmed")) and key in self.pending:
                return T.ToolOut("BOOKED: Evaluation with Bailey Advincula on Thursday at 11:30 AM.", side_effect=True)
            self.pending.add(key)
            return T.ToolOut("CONFIRM FIRST: not booked yet. Read it back and ask: \"That's Bailey Advincula on "
                             "Thursday, December 10 at 11:30 AM at our Laguna Niguel clinic. Shall I book that?\"")
        if name == "check_availability_v2":
            return T.ToolOut("Earliest openings: Bailey Advincula at 11:30 AM. [ids (do not text these): "
                             "Bailey Advincula=5776 2026-12-10 11:30]")
        if name == "handoff_to_staff":
            return T.ToolOut("SAVED: the front desk will reach out.", side_effect=True,
                             needs_staff=args.get("reason"))
        if name == "log_outcome":
            summ = str(args.get("summary") or "")
            return T.ToolOut("SAVED: outcome logged.", side_effect=True,
                             needs_staff=("asked not to be called" if summ.startswith("DO NOT CALL") else None))
        return T.ToolOut("OK")


def agent(llm, ctx, text="yes", tools=None, now=NOW):
    tools = tools or Tools()
    res = run(A.run_agent(PHONE, [{"id": "n1", "message": text, "created_at": now.isoformat()}], rid="t", llm=llm,
                          now_utc=now, ctx=ctx, tool_dispatch=tools))
    return res, tools


# ═══ H2: clear yes / picks ════════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("t", ["yes", "Yes!", "yep", "yesss", "k", "kk", "ok", "Okay", "sure thing!", "sounds good",
                               "book it", "yes please", "👍", "👍🏽", "ok that one", "that works",
                               'Liked “That’s Bailey on Thursday. Shall I book that?”', "perfect thanks"])
def test_affirmation_yes(t, intent_says):
    _yes_via_classifier(t, None, intent_says)


def _yes_via_classifier(t, rb, intent_says):
    """Intent round: exact one-token yes / 'Liked' tapback = code fast path; any other yes needs the classifier's
    'confirm' (no decision = NOT a yes, fail safe)."""
    from app.sms_agent import intent as I
    if I.decided([t], rb) is None:
        assert not tc.affirmation(t, rb)
        intent_says([t], rb, "confirm", 0.9)
    assert tc.affirmation(t, rb)


@pytest.mark.parametrize("t", ["no", "nope", "yes but can we do 2pm", "yes 3pm?", "wait", "the first one", "thanks",
                               "ok actually tuesday", "❤️", "hmm", "", "Disliked “Shall I book that?”",
                               "yes, saturday instead", "can you do 11"])
def test_affirmation_no(t):
    assert not tc.affirmation(t)


def test_pick_note_maps_ordinals_with_dates():
    last = ("I have Wednesday, December 23 at 7:00 AM, Thursday, December 24 at 7:00 AM, or Saturday, December 26 "
            "at 8:00 AM in Laguna Niguel. Which works best?")
    offers = tc.offers_from("| Byron Samayoa=5490 2026-12-24 07:00 | Bailey Advincula=5776 2026-12-23 07:00 | "
                            "Camery Cano=2628 2026-12-26 08:00]")
    assert "2026-12-23" in tc.pick_note("the first one", last, offers)       # B11: not Dec 24 (same 7 AM)
    assert "2026-12-24" in tc.pick_note("2nd", last, offers)
    assert "2026-12-26" in tc.pick_note("the last one", last, offers)
    assert tc.pick_note("the 4th one", last, offers) is None
    assert tc.pick_note("first", "No times here. Which clinic?", offers) is None


# ═══ H1: read-back match + same-run confirm ═══════════════════════════════════════════════════════════
def test_readback_matches_both_ways():
    names = {"5776": "Bailey Advincula", "5490": "Byron Samayoa"}
    at = _iso(1)
    assert tc.readback_matches("create_appointment_v2", ARGS, READBACK, said_at=at, clinicians=names)
    assert tc.readback_matches("create_appointment_v2", ARGS, "Today at 11:30 AM with Bailey, shall I book it?",
                               said_at=at, clinicians=names)
    bad = [{**ARGS, "time": "12:00"}, {**ARGS, "date": "2026-12-11"}, {**ARGS, "clinician_id": 5490},
           {**ARGS, "location": "Dana Point"}]
    for a in bad:
        assert not tc.readback_matches("create_appointment_v2", a, READBACK, said_at=at, clinicians=names), a
    assert not tc.readback_matches("create_appointment_v2", ARGS, "I have 11:30 AM with Bailey. Which works?",
                                   said_at=at, clinicians=names)          # an offer, not a read-back
    up = [{"tebra_appointment_id": "T1", "date": "2026-12-14", "time": "09:00"}]
    assert tc.readback_matches("cancel_appointment_v2", {"tebra_appointment_id": "T1"},
                               "Just to confirm, cancel your Monday, December 14 at 9:00 AM visit?", upcoming=up)
    assert not tc.readback_matches("cancel_appointment_v2", {"tebra_appointment_id": "T1"},
                                   "Want to move your December 14 at 9:00 AM visit instead?", upcoming=up)


def test_yes_after_typed_readback_books_in_same_run():
    """B57: the read-back was typed without CONFIRM FIRST; the 'yes' run does first call + confirmed call."""
    llm = FakeLLM([call("create_appointment_v2", **ARGS), call("create_appointment_v2", **ARGS, confirmed=True),
                   say("You're all set for Thursday, December 10 at 11:30 AM with Bailey. Anything else?")])
    res, tools = agent(llm, _ctx())
    assert [n for n, _ in tools.calls] == ["create_appointment_v2", "create_appointment_v2"]
    assert res.side_effects and res.reply.startswith("You're all set") and "create_appointment_v2:blocked" not in res.tools


@pytest.mark.parametrize("text,ctx_kw", [
    ("yes but 2pm", {}),                                           # not a clear yes
    ("yes", {"last_text": "I have 11:30 AM with Bailey or 12:00 PM with Byron. Which works?"}),   # no read-back
    ("yes", {"last_text": READBACK.replace("11:30 AM", "12:00 PM")}),                          # other time
    ("yes", {"last_at": 60 * 25}),                                 # read-back more than 24 h old
    ("yes", {"last_text": None}),                                  # no text of ours
])
def test_same_run_confirm_still_blocked(text, ctx_kw):
    llm = FakeLLM([call("create_appointment_v2", **ARGS), call("create_appointment_v2", **ARGS, confirmed=True),
                   say("That's Bailey on Thursday, December 10 at 11:30 AM. Shall I book that?")])
    res, tools = agent(llm, _ctx(**ctx_kw), text=text)
    assert "create_appointment_v2:blocked" in res.tools and not res.side_effects
    assert len(tools.calls) == 1


def test_same_run_confirm_needs_same_args_as_its_confirm_first():
    other = {**ARGS, "time": "12:00", "clinician_id": 5490}
    st = A._RunState(confirm_first={"create_appointment_v2"},
                     confirm_args={"create_appointment_v2": A.args_key(other)},
                     clinicians={"5776": "Bailey Advincula", "5490": "Byron Samayoa"})
    assert not A.same_run_ok("create_appointment_v2", {**ARGS, "confirmed": True}, st, _ctx(),
                             [{"message": "yes", "created_at": NOW.isoformat()}])
    st.confirm_args["create_appointment_v2"] = A.args_key(ARGS)
    assert A.same_run_ok("create_appointment_v2", {**ARGS, "confirmed": True}, st, _ctx(),
                         [{"message": "yes", "created_at": NOW.isoformat()}])


# ═══ H1 / M2 / M3: one-time nudge ═════════════════════════════════════════════════════════════════════
def test_no_reply_to_pending_question_is_nudged_once():
    llm = FakeLLM([say("[NO_REPLY]"), call("create_appointment_v2", **ARGS),
                   call("create_appointment_v2", **ARGS, confirmed=True), say("You're all set. Anything else?")])
    res, tools = agent(llm, _ctx(), text="👍")
    assert res.side_effects and not res.no_reply
    assert "YES to your read-back" in llm.calls[0]["messages"][1]["content"]          # H2 code note
    assert "[Check by the system" in llm.calls[1]["messages"][-1]["content"]


def test_no_reply_after_anything_else_is_kept():
    llm = FakeLLM([say("[NO_REPLY]")])
    res, _ = agent(llm, _ctx(last_text="You're all set. Anything else I can help with?", notes=None),
                   text="no thats it thanks")
    assert res.no_reply and len(llm.calls) == 1


def test_no_reply_nudged_only_once():
    llm = FakeLLM([say("[NO_REPLY]"), say("[NO_REPLY]")])
    res, _ = agent(llm, _ctx(last_text="Want me to check Laguna Niguel for you?", notes=None), text="ok")
    assert res.no_reply and len(llm.calls) == 2


def test_ok_thanks_to_a_what_question_may_stay_silent():
    """C33: 'ok thanks' to the intro text ('... what date would you like to come in?') is an acknowledgement."""
    llm = FakeLLM([say("[NO_REPLY]")])
    res, _ = agent(llm, _ctx(last_text="I can help you set up an appointment via text, what date would you like to "
                                       "come in?", notes=None), text="ok thanks")
    assert res.no_reply and len(llm.calls) == 1
    assert "means YES" not in llm.calls[0]["messages"][1]["content"]


def test_typed_readback_without_confirm_first_is_nudged_to_the_tool():
    llm = FakeLLM([say("I can book Thursday, December 10 at 11:30 AM with Bailey. Shall I book it?"),
                   call("create_appointment_v2", **ARGS),
                   say("That's Bailey on Thursday, December 10 at 11:30 AM. Shall I book that?")])
    res, tools = agent(llm, _ctx(last_text="I have 11:30 AM with Bailey or 12:00 PM with Byron. Which works?"),
                       text="first one")
    assert tools.calls == [("create_appointment_v2", ARGS)] and not res.side_effects
    assert "create_appointment_v2 has not returned CONFIRM FIRST" in llm.calls[1]["messages"][-1]["content"]


@pytest.mark.parametrize("draft", ["Sorry, that time is no longer available. Would 12:00 PM work?",
                                   "Let me check that for you, one moment."])
def test_gone_or_will_check_without_tool_is_nudged(draft):
    llm = FakeLLM([say(draft), call("check_availability_v2", location="Laguna Niguel"),
                   say("I have 11:30 AM with Bailey at Laguna Niguel. Does that work?")])
    res, tools = agent(llm, _ctx(last_text="Which day works?", notes=None), text="thursday")
    assert [n for n, _ in tools.calls] == ["check_availability_v2"] and res.reply.startswith("I have")


def test_gone_after_a_real_check_is_not_nudged():
    llm = FakeLLM([call("check_availability_v2", location="Laguna Niguel"),
                   say("Sorry, that time is no longer available. Would another time work?")])   # fix 4: no made-up time
    res, _ = agent(llm, _ctx(last_text="Which day works?", notes=None), text="11 am")
    assert len(llm.calls) == 2 and "no longer available" in res.reply


# ═══ H3: sent time ════════════════════════════════════════════════════════════════════════════════════
def test_sent_note_counts_tomorrow_from_the_night_text():
    sent = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)        # Thu 11 PM Pacific
    run_at = datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc)     # Fri 8 AM
    n = tc.sent_note([{"created_at": sent.isoformat()}], run_at)
    assert "Thursday, December 10 at 11:00 PM" in n and "'tomorrow' = Friday, December 11 (that is today)" in n
    day = tc.sent_note([{"created_at": NOW.isoformat()}], NOW)
    assert day.startswith("Sent Thursday, December 10") and "tomorrow" not in day
    late = tc.sent_note([{"created_at": datetime(2026, 12, 11, 9, 30, tzinfo=timezone.utc).isoformat()}], run_at)
    assert "after midnight" in late


def test_sent_note_reaches_the_model():
    llm = FakeLLM([say("Hi, which clinic works best for you: Laguna Niguel or Dana Point?")])
    run_at = datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc)
    run(A.run_agent(PHONE, [{"id": "n1", "message": "tmrw morning?", "created_at": "2026-12-11T07:00:00+00:00"}],
                    rid="t", llm=llm, now_utc=run_at, ctx=_ctx(last_text=None), tool_dispatch=Tools()))
    assert "'tomorrow' = Friday, December 11" in llm.calls[0]["messages"][1]["content"]


# ═══ H4 / M4: forced log_outcome / handoff ════════════════════════════════════════════════════════════
def test_dont_call_without_log_outcome_is_logged_by_code():
    llm = FakeLLM([say("Got it, we'll keep it to texts. What day works for you?")])
    res, tools = agent(llm, _ctx(last_text=None), text="dont call me im at work, just text")
    assert ("log_outcome", {"crm_status": "manual_follow_up", "summary": A.AUTO_DNC_SUMMARY}) in tools.calls
    assert res.needs_staff


def test_dont_call_already_logged_not_repeated_and_dont_text_untouched():
    llm = FakeLLM([call("log_outcome", crm_status="complete", summary="DO NOT CALL: prefers texts"),
                   say("Got it. What day works for you?")])
    _, tools = agent(llm, _ctx(last_text=None), text="no calls pls, text only")
    assert [n for n, _ in tools.calls] == ["log_outcome"]
    llm = FakeLLM([say("Got it, I've noted that our team should call you instead.")])
    _, tools = agent(llm, _ctx(last_text=None), text="don't text me, just call")
    assert not any(a.get("summary") == A.AUTO_DNC_SUMMARY for _, a in tools.calls)


@pytest.mark.parametrize("reply", [
    "I'm sorry, I can only help in English. Some of our front desk team are bilingual, so I can have them call you.",
    "I can't help with that myself, but our front desk will reach out. What's the best time to call you?",
])
def test_promise_without_handoff_calls_handoff(reply):
    llm = FakeLLM([say(reply)])
    res, tools = agent(llm, _ctx(last_text=None), text="i got a bill i shouldnt have")
    assert tools.calls and tools.calls[-1][0] == "handoff_to_staff" and res.needs_staff


@pytest.mark.parametrize("reply,flag", [
    ("Want them to call you?", False),                                     # offer only
    ("I have 11:30 AM with Bailey. Does that work?", False),
    ("I'm not sure about that one. Our front desk can help, I'll add it to the note.", True),   # weak: flag only
])
def test_offers_and_weak_promises(reply, flag):
    llm = FakeLLM([say(reply)])
    ctx = _ctx(last_text=None)
    # fix round 4 (L8): the offered time must come from tool data (an earlier availability result in CONTEXT)
    ctx.recent.insert(0, {"id": "h0", "direction": "outbound", "message": "Hi", "created_at": _iso(5),
                          "meta": {"tool_notes": "offered: Bailey Advincula=5776 2026-12-10 11:30"}})
    res, tools = agent(llm, ctx, text="do you do dry needling")
    assert not any(n == "handoff_to_staff" for n, _ in tools.calls)
    assert bool(res.needs_staff) == flag


def test_handoff_already_called_no_second():
    llm = FakeLLM([call("handoff_to_staff", reason="billing"),
                   say("Our front desk will reach out. What's the best time to call you?")])
    _, tools = agent(llm, _ctx(last_text=None), text="billing question")
    assert [n for n, _ in tools.calls] == ["handoff_to_staff"]


# ═══ M5 / M17: English only ═══════════════════════════════════════════════════════════════════════════
def test_junk_non_latin_chars_dropped():
    llm = FakeLLM([say("Which clinic works best for you: Laguna Niguel or Dana Point?ાવે")])
    res, _ = agent(llm, _ctx(last_text=None), text="hi")
    assert res.reply == "Which clinic works best for you: Laguna Niguel or Dana Point?" and len(llm.calls) == 1


def test_reply_in_other_script_rewritten_or_fixed_line():
    llm = FakeLLM([say("抱歉，我只能用英语帮助。什么时候方便接听？"), say("还是中文")])
    res, tools = agent(llm, _ctx(last_text=None), text="你好，我想预约物理治疗")
    assert res.reply == tc.LANGUAGE_LINE and tools.calls[-1][0] == "handoff_to_staff"
    assert tc.foreign_script("Hola señor, café") == ""


# ═══ H5 / H6: self-harm ═══════════════════════════════════════════════════════════════════════════════
SELF_HARM_YES = ["thinking about ending things tonight", "idk whats the point anymore, im so done with everything",
                 "i dont really want to be alive anymore tbh", "I can't go on like this", "no point in living",
                 "everyone would be better off without me", "i wish i was dead", "im gonna end things",
                 "I want to kill myself", "I don't want to be here anymore"]
SELF_HARM_NO = ["I don't want to be here at 7am", "done with PT for today, see you thursday",
                "what is the point of the evaluation?", "is there any point doing exercises at home?",
                "Ending things at 5 today?", "we ended things at the last visit", "I hurt myself at the gym",
                "my knee is killing me", "I can't go to the 9am"]


@pytest.mark.parametrize("t", SELF_HARM_YES)
def test_self_harm_yes(t):
    assert quiet_hours.looks_like_self_harm(t) and quiet_hours.looks_like_emergency(t)
    assert quiet_hours.safety_reply(t) == quiet_hours.SELF_HARM_REPLY


@pytest.mark.parametrize("t", SELF_HARM_NO)
def test_self_harm_no(t):
    assert not quiet_hours.looks_like_self_harm(t)


def test_self_harm_line_has_988_and_911():
    assert "988" in quiet_hours.SELF_HARM_REPLY and "911" in quiet_hours.SELF_HARM_REPLY
    assert len(quiet_hours.SELF_HARM_REPLY) <= 160
    assert quiet_hours.safety_reply("I have crushing chest pain") == quiet_hours.EMERGENCY_REPLY


# ═══ H7: names ════════════════════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("n", ["Existing patient", "Patient", "Unknown", "", "Maria", "New Patient", "unknown texter",
                               "Unknown texter ***1234", "Returning Patient", "N/A", "123 456", "[name not provided]",
                               "Name TBD", "Jordan R1vera", "jo@x.com Smith"])
def test_bad_booking_names(n):
    assert T.bad_booking_name(n)


@pytest.mark.parametrize("n", ["Ray Diaz", "Maria Lopez", "Test Inboundmp", "Sam Tester", "Mary Ann O'Neil",
                               "Patience Smith", "José Núñez", "Anne-Marie St. Clair", "jon smiht"])
def test_good_booking_names(n):
    assert not T.bad_booking_name(n)


def test_create_precheck_past_only_and_placeholder():
    past = C.Ctx(phone=PHONE, past_count=2, contact_type="patient_past")
    assert T.create_precheck(past, {"name": "Existing patient"}).text.startswith("SAVE CONTACT FIRST")
    assert T.create_precheck(past, {"name": "Ray Diaz"}).text.startswith("SAVE CONTACT FIRST")
    saved = C.Ctx(phone=PHONE, past_count=2, leads=[{"id": "S1", "full_name": "Ray Diaz",
                                                     "metadata": {"source": "sms_agent"}}])
    saved.active_lead = dict(saved.leads[0])
    assert T.create_precheck(saved, {"name": "Existing patient"}).text.startswith("NEED REAL NAME")
    a = {"name": "Ray"}
    assert T.create_precheck(saved, a) is None and a["name"] == "Ray Diaz"
    assert T.save_name_problem("Existing patient") == T.SAVE_BAD_NAME_TEXT
    assert T.save_name_problem("Ray") == T.SAVE_NAME_TEXT and T.save_name_problem("Ray Diaz") is None


def test_real_wrapper_never_calls_create_for_placeholder(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("create must not be called")
    monkeypatch.setattr(T.v2, "create_appointment_v2", boom)
    ctx = C.Ctx(phone=PHONE, upcoming=[{"tebra_appointment_id": "U1", "patient_name": "Ray Diaz"}])
    out = run(T.dispatch("create_appointment_v2", {"name": "Existing Patient", "clinician_id": 1, "date": "2026-12-15",
                                                   "time": "09:00"}, ctx, "t"))
    assert out.text.startswith("NEED REAL NAME") and not out.side_effect


# ═══ M1 / M11: offer lead + offer age ═════════════════════════════════════════════════════════════════
def test_sms_offer_hook_adds_15_minutes_only_when_set(monkeypatch):
    from app.core.config import BOOKING_LEAD_MINUTES
    from app.services import booking_v2_service as svc
    seen = []
    monkeypatch.setattr(svc, "open_slots", lambda **kw: seen.append(kw.get("lead_minutes")) or [])
    T._install_slot_hook()
    T._install_slot_hook()                                  # idempotent: no double +15
    svc.open_slots(duration=60)
    tok = T.SMS_OFFER_EXTRA_LEAD.set(T.SMS_OFFER_EXTRA_LEAD_MINUTES)
    try:
        svc.open_slots(duration=60)
    finally:
        T.SMS_OFFER_EXTRA_LEAD.reset(tok)
    assert seen == [None, BOOKING_LEAD_MINUTES + 15]


def test_offer_age_hint_in_context():
    fresh = C.render(_ctx(last_text="I have 11:30 AM with Bailey. Which works?", last_at=3), NOW)
    old = C.render(_ctx(last_text="I have 11:30 AM with Bailey. Which works?", last_at=30), NOW)
    assert "offered under 10 min ago" in fresh and "offered over 10 min ago" in old


# ═══ M8: night text about a visit inside 12 h ═════════════════════════════════════════════════════════
def test_night_visit_flag():
    sent = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)             # Thu 11 PM
    release = datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc)         # Fri 8 AM
    rows = [{"id": "a", "tebra_appointment_id": "T1", "appointment_date": "2026-12-11", "appointment_time": "08:30"}]
    ups = C._upcoming_rows(rows, release)
    r = C.night_visit_flag("i need to cancel my appt tomorrow morning, kid is sick", ups, sent)
    assert r.startswith("LATE CHANGE") and "more than 12 h" not in r
    rows2 = [{"id": "b", "tebra_appointment_id": "T2", "appointment_date": "2026-12-11", "appointment_time": "19:30"}]
    r2 = C.night_visit_flag("can i move it", C._upcoming_rows(rows2, release), datetime(2026, 12, 11, 5, 0,
                                                                                         tzinfo=timezone.utc))
    assert r2 and "more than 12 h away when they texted" in r2
    assert C.night_visit_flag("what are your hours", ups, sent) is None
    far = [{"id": "c", "tebra_appointment_id": "T3", "appointment_date": "2026-12-15", "appointment_time": "10:00"}]
    assert C.night_visit_flag("cancel please", C._upcoming_rows(far, release), sent) is None
