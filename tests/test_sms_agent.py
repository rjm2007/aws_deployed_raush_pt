"""SMS agent loop (E2): A1 tool loop / round cap / retry / fallback once per 24h / no key, A6 no "booked"
without a BOOKED result, A11 [NO_REPLY] + output guard, A12 summary triggers, A13 prompt render. FakeLLM only."""
import asyncio
import re
from datetime import timedelta

import pytest

from app.sms_agent import agent as A
from app.sms_agent import context as C
from app.sms_agent import summary as S
from app.sms_agent import tools as T
from app.sms_agent.llm import FakeLLM, LLMError, call, get_llm, say
from app.utils.time_utils import la_to_utc
from tests.test_inbound_v2 import fake  # noqa: F401  (fixture)

PHONE = "+17145550123"
NOW = la_to_utc("2026-12-09", 10, 0)
MSG = [{"id": "m1", "direction": "inbound", "message": "hi can I book for my knee",
        "created_at": "2026-12-09T18:00:00+00:00"}]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def ctx(monkeypatch):
    c = C.Ctx(phone=PHONE)

    async def build(phone, rid="?", now_utc=None):
        return c
    monkeypatch.setattr(C, "build_context", build)
    return c


@pytest.fixture
def tool_log(monkeypatch):
    log = []
    replies = {}

    async def dispatch(name, args, ctx, rid="?"):
        log.append((name, args))
        r = replies.get(name, "OK")
        if isinstance(r, list):
            r = r.pop(0)
        return T.ToolOut(r, side_effect=r.startswith(("BOOKED", "RESCHEDULED", "CANCELLED")))
    monkeypatch.setattr(T, "dispatch", dispatch)
    return log, replies


def agent(llm, msgs=MSG):
    return run(A.run_agent(PHONE, msgs, rid="t", llm=llm, now_utc=NOW))


# ─── A1: loop ────────────────────────────────────────────────────────────────

def test_tool_then_reply(ctx, tool_log):
    log, replies = tool_log
    replies["check_availability_v2"] = "Options: Tuesday at 9:00 AM with Sarah Young. [ids (do not text these): x]"
    llm = FakeLLM([call("check_availability_v2", location="Dana Point"),
                   say("I have Tuesday, December 15 at 9:00 AM with Sarah at Dana Point. Does that work?")])
    res = agent(llm)
    assert res.reply.startswith("I have Tuesday") and not res.no_reply and res.tools == ["check_availability_v2"]
    assert not res.side_effects and res.error is None
    second = llm.calls[1]["messages"]
    assert second[0]["role"] == "system" and second[1]["role"] == "user" and ("\n" + MSG[0]["message"] + "\n") in second[1]["content"] + "\n"
    assert second[2]["tool_calls"][0]["function"]["name"] == "check_availability_v2"
    assert second[3]["role"] == "tool" and second[3]["content"].startswith("Options")
    assert llm.calls[0]["tools"] == T.TOOL_NAMES


def test_burst_is_one_user_message(ctx, tool_log):
    llm = FakeLLM([say("Sure, which clinic works best for you?")])
    msgs = [dict(MSG[0], id=f"m{i}", message=t) for i, t in enumerate(["hi", "need PT", "for my knee"])]
    res = agent(llm, msgs)
    user = llm.calls[0]["messages"][1]["content"]
    assert "arrived together" in user and "- hi" in user and "- for my knee" in user and res.reply


def test_round_cap(ctx, tool_log):
    llm = FakeLLM(default={"content": "Let me check on that, which day works best?",
                           "tool_calls": [{"name": "check_availability_v2", "arguments": {}}]})
    res = agent(llm)
    assert len(llm.calls) == A.MAX_TOOL_ROUNDS + 1 and llm.calls[-1]["tools"] == []
    assert len(tool_log[0]) == A.MAX_TOOL_ROUNDS and res.reply


def test_retry_once_then_ok(ctx, tool_log):
    llm = FakeLLM([LLMError("x"), say("How can I help?")])
    res = agent(llm)
    assert res.reply == "How can I help?" and res.error is None


def test_two_errors_fallback_and_staff(ctx, tool_log):
    res = agent(FakeLLM([LLMError("x"), LLMError("y")]))
    assert res.reply == A.FALLBACK_TEXT and res.needs_staff and res.error


def test_fallback_at_most_once_per_24h(ctx, tool_log):
    ctx.recent = [{"id": "o1", "direction": "outbound", "message": A.FALLBACK_TEXT,
                   "created_at": (NOW - timedelta(hours=2)).isoformat()}]
    res = agent(FakeLLM([LLMError("x"), LLMError("y")]))
    assert res.reply is None and res.no_reply and res.needs_staff
    ctx.recent[0]["created_at"] = (NOW - timedelta(hours=30)).isoformat()
    assert agent(FakeLLM([LLMError("x"), LLMError("y")])).reply == A.FALLBACK_TEXT


def test_empty_answer_counts_as_error(ctx, tool_log):
    res = agent(FakeLLM([say(""), say("")]))
    assert res.reply == A.FALLBACK_TEXT


def test_no_key_means_no_llm(monkeypatch, ctx):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    assert get_llm() is None
    res = run(A.run_agent(PHONE, MSG, rid="t", llm=None, now_utc=NOW))
    assert res.error == "no_key" and res.no_reply and res.reply is None and res.needs_staff


def test_context_crash_gives_fallback(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(C, "build_context", boom)
    res = run(A.run_agent(PHONE, MSG, rid="t", llm=FakeLLM([say("hi")]), now_utc=NOW))
    assert res.reply == A.FALLBACK_TEXT and res.error == "RuntimeError"


# ─── A6: never "booked" without a BOOKED result ──────────────────────────────

def test_booked_claim_blocked_after_failed_create(ctx, tool_log):
    _, replies = tool_log
    replies["create_appointment_v2"] = "I couldn't confirm that time. Tell the texter the front desk will call. Do not say it is booked."
    llm = FakeLLM([call("create_appointment_v2", confirmed=True), say("You're booked for Tuesday at 9:00 AM!")])
    res = agent(llm)
    assert res.reply == A.SAFE_CLAIM_TEXT and "booked" not in res.reply.lower() and res.needs_staff


def test_booked_claim_ok_with_booked_result(ctx, tool_log):
    _, replies = tool_log
    replies["create_appointment_v2"] = "BOOKED: Evaluation with Sarah Young on Tuesday. [ids (do not text these): x]"
    # fix round 2 (F1): a confirmed write needs our read-back right before a clear yes
    ctx.recent = [{"id": "o1", "direction": "outbound", "message": "I can book Tuesday, December 15 at 9:00 AM with "
                   "Sarah at Dana Point. Shall I book it?", "created_at": "2026-12-09T17:59:00+00:00"}]
    res = agent(FakeLLM([call("create_appointment_v2", confirmed=True, date="2026-12-15", time="09:00",
                              location="Dana Point"),
                         say("You're booked for Tuesday, December 15 at 9:00 AM with Sarah at Dana Point. Anything else I can help with?")]),
                [dict(MSG[0], message="yes")])
    assert res.reply.startswith("You're booked") and res.side_effects and res.needs_staff is None


def test_cancel_claim_blocked_without_cancel_result(ctx, tool_log):
    _, replies = tool_log
    replies["cancel_appointment_v2"] = "CONFIRM FIRST: not cancelled yet."
    res = agent(FakeLLM([call("cancel_appointment_v2", tebra_appointment_id="1"),
                         say("Your visit has been cancelled.")]))
    assert res.reply == A.SAFE_CLAIM_TEXT


def test_existing_visit_mention_allowed(ctx, tool_log):
    ctx.upcoming = [{"date": "2026-12-15", "time": "09:00", "late": False}]
    res = agent(FakeLLM([say("I see you're booked for physical therapy on Tuesday at 9:00 AM. Is this about that visit?")]))
    assert res.reply.startswith("I see you're booked")


def test_late_keep_all_set_allowed(ctx, tool_log):
    _, replies = tool_log
    ctx.upcoming = [{"date": "2026-12-09", "time": "15:00", "late": True}]
    replies["reschedule_appointment_v2"] = "LATE CHANGE: not changed."
    res = agent(FakeLLM([call("reschedule_appointment_v2", tebra_appointment_id="1"),
                         say("Great, you're all set for today at 3:00 PM.")]))
    assert res.reply == "Great, you're all set for today at 3:00 PM."


def test_all_set_with_no_visit_blocked(ctx, tool_log):
    res = agent(FakeLLM([say("You're all set for Friday!")]))
    assert res.reply == A.SAFE_CLAIM_TEXT


# ─── A11: [NO_REPLY] + guard ─────────────────────────────────────────────────

def test_no_reply(ctx, tool_log):
    for raw in ("[NO_REPLY]", " [no_reply] ", "NO_REPLY", "[NO_REPLY]."):
        res = agent(FakeLLM([say(raw)]))
        assert res.no_reply and res.reply is None, raw


def test_guard_cleans_text():
    st = A._RunState()
    c = C.Ctx(phone=PHONE)
    text, nr, staff = A.guard("**Great!**\n- Tuesday 9 AM\n- Wednesday 10 AM\nWhich works? [ids (do not text these): a=1]",
                              st, c)
    assert text == "Great! Tuesday 9 AM Wednesday 10 AM Which works?" and not nr and staff is None
    text, _, _ = A.guard("Book at https://evil.example.com/x or rauschpt.net or https://rauschpt.net/book. See bit.ly/abc", st, c)
    assert "evil" not in text and "bit.ly" not in text and "rauschpt.net" in text and "https://rauschpt.net/book" in text
    text, _, _ = A.guard("[Book here](https://rauschpt.net) anytime", st, c)
    assert text == "Book here https://rauschpt.net anytime"
    long = "This is a sentence about the clinic. " * 20
    text, _, _ = A.guard(long, st, c)
    assert len(text) <= A.MAX_CHARS and text.endswith(".")
    text, _, _ = A.guard("word " * 100, st, c)
    assert len(text) <= A.MAX_CHARS + 3 and "\n" not in text


# ─── A12: summary triggers ───────────────────────────────────────────────────

def _msgs(times):
    return [{"id": f"m{i}", "direction": "inbound" if i % 2 == 0 else "outbound", "message": f"text {i}",
             "created_at": t.isoformat()} for i, t in enumerate(times)]


def test_pick_batch_triggers():
    base = NOW - timedelta(days=5)
    few = _msgs([base + timedelta(minutes=i) for i in range(10)])
    assert S.pick_batch(few, None) == []                                      # no trigger
    many = _msgs([base + timedelta(minutes=i) for i in range(35)])
    assert len(S.pick_batch(many, None)) == 35 - S.KEEP_RECENT                # >30 msgs
    upto = many[9]["created_at"]
    assert S.pick_batch(many, upto) == []                                     # only 25 new since summary
    gap = _msgs([base + timedelta(minutes=i) for i in range(5)] + [base + timedelta(days=2, minutes=i) for i in range(3)])
    assert [m["id"] for m in S.pick_batch(gap, None)] == ["m0", "m1", "m2", "m3", "m4"]   # quiet > 24h


def test_maybe_summarize(monkeypatch):
    from app.db import sms as db_sms
    from app.db import sms_threads
    base = NOW - timedelta(days=5)
    msgs = _msgs([base + timedelta(minutes=i) for i in range(4)] + [base + timedelta(days=2)])
    saved = []

    async def get(phone):
        return {"phone": phone, "summary": "old note", "summary_upto": None}

    async def recent(phone, limit=20):
        return msgs

    async def save(phone, summary, upto):
        saved.append((summary, upto))
        return True
    monkeypatch.setattr(sms_threads, "get", get, raising=False)
    monkeypatch.setattr(db_sms, "recent_messages", recent, raising=False)
    monkeypatch.setattr(sms_threads, "save_summary", save, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "")
    assert run(S.maybe_summarize(PHONE, "t")) is False and not saved          # no key -> skipped
    llm = FakeLLM([say("Kris wants PT at Dana Point.\nAsked about parking.")])
    assert run(S.maybe_summarize(PHONE, "t", llm=llm)) is True
    assert saved == [("Kris wants PT at Dana Point. Asked about parking.", msgs[3]["created_at"])]
    sent = llm.calls[0]["messages"]
    assert "DATA" in sent[0]["content"] and "old note" in sent[1]["content"] and "text 3" in sent[1]["content"]
    assert "text 4" not in sent[1]["content"]


def test_maybe_summarize_never_raises(monkeypatch):
    from app.db import sms_threads

    async def boom(phone):
        raise RuntimeError("x")
    monkeypatch.setattr(sms_threads, "get", boom, raising=False)
    assert run(S.maybe_summarize(PHONE, "t", llm=FakeLLM([say("x")]))) is False


# ─── A13: prompt ─────────────────────────────────────────────────────────────

def test_prompt_renders_with_facts_and_tool_names():
    c = C.Ctx(phone=PHONE)
    p = A.render_prompt(C.render(c, NOW))
    assert "{{" not in p and "}}" not in p
    assert "30100 Town Center Drive" in p and "$197" in p and "MemorialCare" in p      # facts copied
    assert "UNKNOWN" in p and "December 9, 2026" in p                                    # context in
    named = set(re.findall(r"`([a-z_0-9]+_v2|save_contact|log_outcome|handoff_to_staff|lookup_visits)`", p))
    assert named == set(T.TOOL_NAMES)
    assert "The system sends the reminders" not in p and "Several texts may arrive together" in p
    assert "8 AM" in p and "Notes from the lead" not in p
    for bad in ("hang up", "nine one one", "update_inbound_status", "transfer_to_front_desk", "DATE RULES"):
        assert bad not in p, bad


# ─── end to end through the REAL tools (fake Tebra / DB from test_inbound_v2) ─

def test_two_run_booking_through_real_tools(fake, monkeypatch):
    from tests.test_inbound_v2 import CALLER
    # a known patient (upcoming visit): create needs no save_contact first (H7: past-only patients must save first)
    c = C.Ctx(phone=CALLER, upcoming=[{"tebra_appointment_id": "UP1", "patient_name": "Test Inboundmp", "date": "2026-11-20", "time": "10:00"}])

    async def build(phone, rid="?", now_utc=None):
        return c
    monkeypatch.setattr(C, "build_context", build)
    args = {"name": "Test Inboundmp", "location": "Dana Point", "clinician_id": 3200, "date": "2026-11-10",
            "time": "09:00", "phone": "+19990000000"}
    run1 = FakeLLM([call("check_availability_v2", location="Dana Point", date="2026-11-10"),
                    call("create_appointment_v2", **args),
                    say("That's Sarah Young on Tuesday, November 10 at 9:00 AM at Dana Point. Shall I book it?")])
    r1 = run(A.run_agent(CALLER, MSG, rid="t", llm=run1, now_utc=NOW))
    assert r1.reply.endswith("Shall I book it?") and not r1.side_effects and not fake["creates"]
    tool_texts = [m["content"] for m in run1.calls[2]["messages"] if m["role"] == "tool"]
    assert tool_texts[1].startswith("CONFIRM FIRST") and "caller" not in " ".join(tool_texts).lower()
    c.recent = [{"id": "o1", "direction": "outbound", "message": r1.reply, "created_at": NOW.isoformat()}]   # stored reply
    run2 = FakeLLM([call("create_appointment_v2", **args, confirmed=True),
                    say("You're booked with Sarah on Tuesday, November 10 at 9:00 AM at Dana Point. Anything else?")])
    r2 = run(A.run_agent(CALLER, [dict(MSG[0], message="yes")], rid="t", llm=run2, now_utc=NOW))
    assert r2.reply.startswith("You're booked") and r2.side_effects and len(fake["creates"]) == 1
    assert fake["inserts"][0]["patient_phone"] == CALLER
