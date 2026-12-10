"""SMS agent round 3 (E-B): claim guard rewrite (R02/R03), link filter (R13), visit privacy vs save_contact (R01),
DO NOT CALL vs DO NOT TEXT (R08), merged staff reasons in handoff_to_staff (R10), placeholder takeover fields,
is_placeholder by name. FakeLLM / fakes only."""
import asyncio

import pytest

from app.api import booking_v2_inbound as inb
from app.sms_agent import agent as A
from app.sms_agent import context as C
from app.sms_agent import tools as T
from tests.test_sms_tools import dbfake  # noqa: F401  (fixture)

PHONE = "+17145550123"
UPC = [{"date": "2026-12-14", "time": "10:00", "tebra_appointment_id": "40001", "patient_name": "Kris Jorge"}]


def run(coro):
    return asyncio.run(coro)


def _ctx(**kw) -> C.Ctx:
    return C.Ctx(phone=PHONE, **kw)


@pytest.fixture(autouse=True)
def _forget():
    T.forget_phone(PHONE)
    yield
    T.forget_phone(PHONE)


# ═══ R03: honest availability / FAQ replies are never replaced ══════════════════════════════════════════
HONEST = [
    "Sarah is booked that day, but Mike has 3:00 PM open. Want that one?",
    "Laguna Niguel is booked through Friday, but Dana Point has Thursday at 2:00 PM. Want it?",
    "Mornings are mostly booked this week, I have Thursday at 4:00 PM. Does that work?",
    "Evaluations are scheduled for 60 minutes and follow-ups for 45. Want me to find a time?",
    "Tuesday at 3:00 PM was just taken, so nothing was booked. Want Wednesday at 3:00 PM?",
    "That slot is already reserved, would 4:00 PM work instead?",
    "Mike is fully booked Monday, but he has Tuesday at 9:00 AM. Want it?",
    "Our Dana Point clinic is booked solid until next week. Would Laguna Niguel work?",
    "The 3:00 PM slot was booked a minute ago. I have 3:45 PM, want it?",
    "First visits are scheduled for about 60 minutes. What day works for you?",
    "Your first visit is usually 60 minutes long. Which day works best?",
    "Thursday afternoons are booked out, but Friday morning is open. Want 9:00 AM?",
    "Most evenings get booked fast, so I'd grab one soon. Want Wednesday at 5:00 PM?",
    "Dry needling sessions are scheduled with Sarah or Mike. Which do you prefer?",
    "Nothing was booked yet. Shall I book Tuesday at 3:00 PM with Sarah?",
    "No one has booked that slot yet, want me to hold it for you by booking now?",
    "That time is reserved for post-op patients, but 2:00 PM is open. Want it?",
    "Appointments can be moved up to 12 hours before without a fee. Want to move yours?",
    "Late cancellations are charged $50. Want me to look at other times instead?",
    "Visits cancelled within 12 hours have a late fee. Anything else?",
    "Your insurance is usually confirmed by our front desk before the first visit. Want to book?",
    "I can get you scheduled with Sarah on Tuesday at 3:00 PM. Shall I book it?",
    "I'd be happy to get that moved for you. Which day works better?",
    "I'll get it cancelled once you confirm. Shall I cancel Monday at 10:00 AM?",
    "Want me to reschedule your Monday visit to Friday?",
    "Do you want it moved to the afternoon or another day?",
    "Should I cancel the Monday visit, or move it?",
    "Sorry, I couldn't get it moved. Our front desk will follow up shortly.",
    "I wasn't able to cancel that one, our front desk will follow up shortly.",
    "It's not booked yet. Shall I go ahead with Tuesday at 3:00 PM?",
    "We're booked up on Saturdays, but Friday at 4:00 PM is open. Want it?",
    "We are closed on Sundays. Want Monday at 9:00 AM instead?",
    "Our hours are 7 AM to 7 PM Monday to Friday. What day works best?",
    "Sarah has been booked a lot lately, but Mike is great too. Want Mike at 3:00 PM?",
    "The clinic schedules evals for 60 minutes. Which day is best?",
    "Classes are scheduled every Tuesday at 6 PM. Want details?",
    "If you need to cancel, just text us 12 hours ahead. Anything else?",
    "When your visit is confirmed, you'll get a text. Which time works?",
    "Are you all set with your doctor's referral?",
    "Is Tuesday at 3:00 PM good, or should I look at Wednesday?",
    "Those times are taken, so nothing was moved. Want me to check Thursday?",
    "It looks like the slot was reserved by someone else. Want 4:00 PM?",
]


@pytest.mark.parametrize("raw", HONEST)
def test_honest_reply_kept_new_texter(raw):
    assert A.guard(raw, A._RunState(), _ctx()) == (raw, False, None)


@pytest.mark.parametrize("raw", HONEST)
def test_honest_reply_kept_after_failed_write_with_visit(raw):
    st = A._RunState()
    st.write_attempts.update({"create_appointment_v2", "reschedule_appointment_v2", "cancel_appointment_v2"})
    assert A.guard(raw, st, _ctx(upcoming=list(UPC))) == (raw, False, None)


# ═══ R02: made-up claims are caught; move / cancel ALWAYS need a success (no has_upcoming exemption) ════════
MOVE_CANCEL_CLAIMS = [
    "Done, I cancelled your Monday visit. Want to pick a new time?",
    "Done! I moved your visit to Friday at 3:00 PM. Anything else?",
    "You're rescheduled to Friday at 3:00 PM with Sarah. Anything else?",
    "Your Monday visit has been removed from the calendar. Anything else?",
    "I've taken it off the calendar. Anything else?",
    "It's been taken off the calendar for you.",
    "Your visit's been moved to Friday.",
    "Rescheduled! See you Friday at 3:00 PM.",
    "I just cancelled Monday for you.",
]
BOOK_CLAIMS = [
    "Your appointment is set for Tuesday, December 15 at 3:00 PM. Anything else?",
    "Perfect, you're in for Tuesday at 3:00 PM. Anything else?",
    "We have you booked for Tuesday at 3:00 PM.",
    "I went ahead and booked you for Tuesday at 3:00 PM.",
    "Great, it's confirmed for Tuesday at 3:00 PM.",
    "Booked! See you Tuesday.",
    "You're all set for Tuesday.",
    "Your eval is now scheduled for Tuesday at 3:00 PM.",
    "You're set for Tuesday at 3:00 PM with Sarah.",
]


@pytest.mark.parametrize("raw", MOVE_CANCEL_CLAIMS + BOOK_CLAIMS)
def test_claim_caught_new_texter(raw):
    text, no_reply, staff = A.guard(raw, A._RunState(), _ctx())
    assert staff and text == A.SAFE_CLAIM_TEXT and not no_reply, raw


@pytest.mark.parametrize("raw", MOVE_CANCEL_CLAIMS)
def test_move_cancel_claim_caught_even_with_upcoming_and_no_write(raw):
    _, _, staff = A.guard(raw, A._RunState(), _ctx(upcoming=list(UPC)))
    assert staff, raw


def test_existing_visit_booked_mention_still_exempt():
    raw = "You're booked for Monday, December 14 at 10:00 AM at Laguna Niguel. Want to move it?"
    assert A.guard(raw, A._RunState(), _ctx(upcoming=list(UPC)))[2] is None


def test_move_needs_reschedule_success_and_cancel_needs_cancel_success():
    st = A._RunState()
    st.successes.add("RESCHEDULED")
    st.write_attempts.add("reschedule_appointment_v2")
    assert A.guard("Done! I moved your visit to Friday at 3:00 PM.", st, _ctx(upcoming=list(UPC)))[2] is None
    assert A.guard("Done, I cancelled your Monday visit.", st, _ctx(upcoming=list(UPC)))[2]
    st2 = A._RunState()
    st2.successes.add("BOOKED")
    assert A.guard("Done! I moved your visit to Friday.", st2, _ctx())[2]           # a new booking is not a move
    st2.successes.add("CANCELLED")                                                  # cancel + rebook = moved
    assert A.guard("Done! I moved your visit to Friday.", st2, _ctx())[2] is None


def test_safe_text_is_neutral():
    assert "confirm" not in A.SAFE_CLAIM_TEXT.lower() and "double-check" in A.SAFE_CLAIM_TEXT


# ═══ R13: any word.word domain is stripped unless it is rauschpt.net ═════════════════════════════════════
@pytest.mark.parametrize("raw,gone", [
    ("Pay here evil.page/pay today", "evil.page"),
    ("See rausch-pt.dev/promo", "rausch-pt.dev"),
    ("Go to rauschpt.net.evil.io now", "evil.io"),
    ("Info at x@evil.shop thanks", "evil.shop"),
])
def test_unlisted_tld_stripped(raw, gone):
    assert gone not in A.clean_text(raw)


@pytest.mark.parametrize("raw", [
    "Book at rauschpt.net/book or https://rauschpt.net anytime.",
    "Visit book.rauschpt.net today.",
    "Open Mon.-Fri. 7 a.m. to 7 p.m., e.g. Tuesday. Cost is $3.50.",
    "Email info@rauschpt.net with questions.",
])
def test_normal_text_and_rausch_links_kept(raw):
    assert A.clean_text(raw) == raw


# ═══ R01: names the texter typed (save_contact) are NOT trusted for visit lookup / cancel ═════════════════
class _Resp:
    def __init__(self, text):
        import json
        self.body = json.dumps({"results": [{"result": text}]}).encode()


@pytest.fixture
def tebra(monkeypatch):
    st = {"find": 0, "lookup": 0, "cancel": 0, "phones": ["9495551111"]}

    async def find(first, last, rid):
        st["find"] += 1
        return {"ok": True, "patients": [{"id": 77, "phones": list(st["phones"])}]}

    async def lookup(req):
        st["lookup"] += 1
        return _Resp("UPCOMING: Monday at 10:00 AM. [ids tebra_appointment_id=555001]")

    async def cancel(req):
        st["cancel"] += 1
        return _Resp("CONFIRM FIRST: not cancelled yet.")
    monkeypatch.setattr(inb, "find_patients_by_name", find)
    monkeypatch.setattr(inb, "inbound_lookup_appointments_v2", lookup)
    monkeypatch.setattr(inb, "inbound_cancel_appointment_v2", cancel)
    return st


def test_r01_save_contact_name_needs_tebra_phone_match(dbfake, tebra):
    ctx = _ctx()
    run(T.dispatch("save_contact", {"full_name": "Jane Doe"}, ctx, "t"))
    out = run(T.dispatch("lookup_visits", {"patient_full_name": "Jane Doe"}, ctx, "t"))
    assert out.text.startswith("NOT ALLOWED") and out.needs_staff and tebra["lookup"] == 0 and tebra["find"] == 1


def test_r01_auto_filled_sms_agent_lead_name_refused(dbfake, tebra):
    lead = {"id": "L1", "full_name": "Jane Doe", "phone": PHONE, "metadata": {"source": "sms_agent"}}
    out = run(T.dispatch("lookup_visits", {}, _ctx(leads=[lead], active_lead=lead), "t"))
    assert out.text.startswith("NOT ALLOWED") and tebra["lookup"] == 0


def test_r01_tebra_phone_match_allows_sms_agent_name(dbfake, tebra):
    tebra["phones"] = ["7145550123"]
    lead = {"id": "L1", "full_name": "Jane Doe", "phone": PHONE, "metadata": {"source": "sms_agent"}}
    out = run(T.dispatch("lookup_visits", {}, _ctx(leads=[lead], active_lead=lead), "t"))
    assert out.text.startswith("UPCOMING") and tebra["lookup"] == 1


def test_r01_form_lead_and_upcoming_names_trusted_without_tebra_check(dbfake, tebra):
    form = {"id": "L1", "full_name": "Kris Jorge", "phone": PHONE, "metadata": {}}
    run(T.dispatch("lookup_visits", {"patient_full_name": "Kris Jorge"}, _ctx(leads=[form], active_lead=form), "t"))
    run(T.dispatch("lookup_visits", {"patient_full_name": "Kris Jorge"}, _ctx(upcoming=list(UPC)), "t"))
    assert tebra["lookup"] == 2 and tebra["find"] == 0


def test_r01_cancel_with_planted_name_refused(dbfake, tebra):
    lead = {"id": "L1", "full_name": "Jane Doe", "phone": PHONE, "metadata": {"source": "sms_agent"}}
    out = run(T.dispatch("cancel_appointment_v2", {"tebra_appointment_id": "555001", "patient_full_name": "Jane Doe"},
                         _ctx(leads=[lead], active_lead=lead), "t"))
    assert out.text.startswith("NOT ALLOWED") and tebra["cancel"] == 0


def test_is_placeholder_by_name_prefix():
    assert C.is_placeholder({"full_name": "Unknown texter ***0123", "metadata": {}})
    assert C.is_placeholder({"full_name": "x", "metadata": {"placeholder": True}})
    assert not C.is_placeholder({"full_name": "Kris Jorge", "metadata": {}})


# ═══ R08: DO NOT CALL alone keeps texts ═══════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("summary,opt_out", [
    ("DO NOT CALL: prefers texts, at work all day", False),
    ("Do not call - text only", False),
    ("DO NOT CALL/TEXT: wrong number", True),
    ("DO NOT TEXT: asked to stop", True),
    ("DO NOT CALL OR TEXT: not interested", True),
])
def test_r08_do_not_call_vs_text(dbfake, summary, opt_out):
    lead = {"id": "L1", "full_name": "Kris Jorge"}
    out = run(T.dispatch("log_outcome", {"crm_status": "complete", "summary": summary},
                         _ctx(leads=[lead], active_lead=lead), "t"))
    meta = dbfake["updates"][-1][2]
    # final round S05 (user decision): "DO NOT TEXT" alone never blocks calls
    calls_blocked = not summary.upper().startswith("DO NOT TEXT")
    assert out.opt_out is opt_out and bool(meta.get("do_not_call")) is calls_blocked
    assert bool(meta.get("do_not_text")) is opt_out


def test_r08_call_only_moves_to_manual_follow_up_and_flags_staff(dbfake):
    """Final round S05 (user decision): 'don't call me' -> manual_follow_up (never called) + staff flag."""
    lead = {"id": "L1", "full_name": "Kris Jorge"}
    out = run(T.dispatch("log_outcome", {"crm_status": "complete", "summary": "DO NOT CALL: prefers texts"},
                         _ctx(leads=[lead], active_lead=lead), "t"))
    assert out.needs_staff and "not to be called" in out.needs_staff and not out.opt_out
    assert dbfake["updates"][-1][1]["queue_status"] == "manual_follow_up"


# ═══ R10: handoff_to_staff merges into the existing reason; an emergency flag survives ═══════════════════
def test_r10_handoff_keeps_emergency_reason(dbfake):
    lead = {"id": "L1", "full_name": "Kris Jorge", "phone": PHONE,
            "metadata": {"sms_needs_staff": {"reason": "possible emergency texted at night, 911 line sent",
                                             "best_time": None}}}
    dbfake["leads"].append(lead)
    run(T.dispatch("handoff_to_staff", {"reason": "wants a callback", "best_time": "after 3"},
                   _ctx(leads=[dict(lead, metadata={})], active_lead=dict(lead, metadata={})), "t"))
    flag = dbfake["updates"][-1][2]["sms_needs_staff"]
    assert flag["reason"].startswith("possible emergency") and "wants a callback" in flag["reason"]
    assert flag["best_time"] == "after 3"


def test_r10_handoff_same_reason_not_duplicated(dbfake):
    lead = {"id": "L1", "full_name": "Kris Jorge", "phone": PHONE,
            "metadata": {"sms_needs_staff": {"reason": "billing"}}}
    dbfake["leads"].append(lead)
    run(T.dispatch("handoff_to_staff", {"reason": "billing"}, _ctx(leads=[lead], active_lead=lead), "t"))
    assert dbfake["updates"][-1][2]["sms_needs_staff"]["reason"] == "billing"


# ═══ placeholder takeover: becomes a normal texted-in lead ═════════════════════════════════════════════
def test_takeover_sets_message_sent_and_clears_outcome(dbfake):
    stub = {"id": "stub-1", "phone": PHONE, "full_name": "Unknown texter ***0123", "queue_status": "manual_follow_up",
            "lead_outcome": "manual", "metadata": {"placeholder": True, "source": "sms_agent"}}
    dbfake["leads"].append(stub)
    ctx = _ctx(placeholder_leads=[stub])
    run(T.dispatch("save_contact", {"full_name": "Pat Example"}, ctx, "t"))
    data = dbfake["updates"][-1][1]
    assert data["queue_status"] == "message_sent" and data["sms_sent_at"] and data["lead_outcome"] is None
    assert not T._trusted_lead(ctx.active_lead)          # still an SMS-agent lead: name not trusted (R01)


def test_tools_placeholder_row_uses_shared_prefix():
    row = T.placeholder_row(PHONE, {"reason": "x"})
    assert row["full_name"] == T.PLACEHOLDER_NAME_PREFIX + "0123" and C.is_placeholder(row)
