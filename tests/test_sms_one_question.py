"""SMS agent: one question per text + no repeated question (dashboard test-chat findings, Dec 10).
multi_question / first_question / repeated_question table tests both ways, and run_agent with FakeLLM: one rewrite
(no tools), else the first question only; honest single-question replies pass unchanged with ONE model call."""
import asyncio
from datetime import datetime, timezone

import pytest

from app.sms_agent import agent as A
from app.sms_agent import context as C
from app.sms_agent import quiet_hours
from app.sms_agent import tools as T
from app.sms_agent.llm import FakeLLM, LLMError, say
from tests.test_sms_agent_round2 import HONEST_NO_VISIT
from tests.test_sms_round3_eb import HONEST

PHONE = "+17145550123"
NOW = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)      # Thu 10 AM Pacific
GREETING = ("Hi, welcome to Rausch Physical Therapy & Wellness! This is Elliot, our AI scheduling assistant. "
            "What brings you in today?")

TWO_QUESTIONS = [
    ("What brings you in today, and which clinic would you prefer: Laguna Niguel, Dana Point or Mission Viejo?",
     "What brings you in today?"),
    ("Hi! What brings you in? Which clinic works best?", "Hi! What brings you in?"),
    ("Great, what brings you in today, and which clinic do you prefer?", "Great, what brings you in today?"),
    ("What brings you in today and do you have insurance?", "What brings you in today?"),
    ("Got it. What area hurts and which clinic would you like to visit?", "Got it. What area hurts?"),
    ("Do you have a referral? And is it insurance or cash?", "Do you have a referral?"),
    ("Thanks! Did a doctor refer you, and are you using insurance or paying cash?", "Thanks! Did a doctor refer you?"),
    ("Which clinic works best? Also, what's your first and last name?", "Which clinic works best?"),
]

ONE_QUESTION = HONEST + HONEST_NO_VISIT + [
    "Got it, and which clinic works best for you: Laguna Niguel, Dana Point or Mission Viejo?",
    "Thanks, Sam, and what brings you in today?",
    "What day and what time work best?",
    "Which day works for you, morning or afternoon?",
    "I have Tuesday at 9:00 AM with Sam or 2:00 PM with Alex at Laguna Niguel. Which time works best?",
    GREETING,
    GREETING + " " + quiet_hours.NIGHT_911_LINE,
    "Happy to help! Which clinic works best for you? " + quiet_hours.NIGHT_911_LINE,
    "I'm sorry, changes aren't permitted within 12 hours of your visit because that time was reserved exclusively "
    "for you, and late change or cancellation charges will apply. Would you like to keep it, or have our front desk "
    "help with a late change?",
    "That's a great question for one of our physical therapists. I can't give medical advice by text, but I can "
    "book you an evaluation. Want me to?",
    "I'll have our team reach out. What's the best time to call you?",
    "Is this Kris or Alex?",
    "We take Aetna, Blue Shield and Cigna, among others. Which plan do you have?",
    "You can book that anytime at rauschpt.net, or I can have the team set it up. Which do you prefer?",
    "I'm sorry about that, I've noted it so the team takes you off our text and call list.",
    A.SAFE_CLAIM_TEXT, A.FALLBACK_TEXT, quiet_hours.EMERGENCY_REPLY,
    "Thanks, I'll let the front desk know.",
]


@pytest.mark.parametrize("raw,first", TWO_QUESTIONS)
def test_two_questions_caught_and_trimmed(raw, first):
    assert A.multi_question(raw)
    assert A.first_question(raw) == first
    assert not A.multi_question(first)


@pytest.mark.parametrize("raw", ONE_QUESTION)
def test_one_question_passes(raw):
    assert not A.multi_question(raw), raw


def test_honest_lists_are_all_here():
    assert len(HONEST) == 42 and all(r in ONE_QUESTION for r in HONEST)


def _out(text):
    return {"direction": "outbound", "message": text}


def _in(text):
    return {"direction": "inbound", "message": text}


def test_repeated_question_both_ways():
    recent = [_in("Hi"), _out(GREETING)]
    assert A.repeated_question("What brings you in today?", recent)
    assert A.repeated_question("Sure! What brings you in today?", recent)
    assert not A.repeated_question("Which clinic works best for you: Laguna Niguel, Dana Point or Mission Viejo?",
                                   recent)
    assert not A.repeated_question("Is it for pain or an injury, like your back or knee?", recent)
    assert not A.repeated_question("Got it, thanks.", recent)
    assert not A.repeated_question("What brings you in today?", [_in("Hi")])           # never asked
    assert not A.repeated_question("What brings you in today?", [_out(GREETING), _out("Which clinic?"),
                                                                 _out("Did a doctor refer you?")])   # 3 texts ago


# ─── run_agent with FakeLLM ──────────────────────────────────────────────────

def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def ctx(monkeypatch):
    c = C.Ctx(phone=PHONE)

    async def build(phone, rid="?", now_utc=None):
        return c
    monkeypatch.setattr(C, "build_context", build)

    async def dispatch(name, args, ctx, rid="?"):
        return T.ToolOut("OK")
    monkeypatch.setattr(T, "dispatch", dispatch)
    return c


def agent(llm, text="I want you to book an appointment"):
    return run(A.run_agent(PHONE, [{"id": "m9", "message": text}], rid="t", llm=llm, now_utc=NOW))


def _no_nudge(raw: str) -> bool:
    """Human-edge fix: replies that need the one-time correction (read-back without CONFIRM FIRST, 'no longer
    available' / 'I'll check' without a tool) get a 2nd call by design: tests/test_sms_human_edge.py."""
    from app.sms_agent import turn_checks as tc
    text = A.guard(raw, A._RunState(), C.Ctx(phone=PHONE))[0]
    # fix round 4 (L8): a time no tool returned / a 'hold' offer gets one correction by design (test_sms_fix4.py)
    return (tc.nudge_reason(text, False, last_ours=None, confirm_first=set(), tools_run=[]) is None
            and not tc.unknown_times(text, set()) and not tc.hold_offer(text))


@pytest.mark.parametrize("raw", [r for r in ONE_QUESTION[:20] + ONE_QUESTION[-12:] if _no_nudge(r)])
def test_honest_reply_one_call_unchanged(ctx, raw):
    llm = FakeLLM([say(raw)])
    res = agent(llm)
    assert len(llm.calls) == 1
    assert res.reply == A.guard(raw, A._RunState(), ctx)[0]      # exactly what the claim guard alone gives


def test_two_questions_rewritten_once_without_tools(ctx):
    two = TWO_QUESTIONS[0][0]
    one = "What brings you in today?"
    llm = FakeLLM([say(two), say(one)])
    res = agent(llm, "Hi")
    assert res.reply == one and len(llm.calls) == 2
    assert llm.calls[1]["tools"] == []
    assert llm.calls[1]["messages"][-2] == {"role": "assistant", "content": two}
    assert "ONE question" in llm.calls[1]["messages"][-1]["content"]


def test_rewrite_still_two_keeps_first(ctx):
    two = TWO_QUESTIONS[0][0]
    res = agent(FakeLLM([say(two), say("What hurts? And which clinic?")]), "Hi")
    assert res.reply == "What hurts?"


def test_rewrite_error_keeps_first(ctx):
    two = TWO_QUESTIONS[1][0]
    res = agent(FakeLLM([say(two), LLMError("boom")]), "Hi")
    assert res.reply == "Hi! What brings you in?" and not res.error and not res.needs_staff


def test_rewrite_claim_still_guarded(ctx):
    res = agent(FakeLLM([say(TWO_QUESTIONS[0][0]), say("You're booked for Tuesday at 3:00 PM.")]), "Hi")
    assert res.reply == A.SAFE_CLAIM_TEXT and res.needs_staff


def test_screenshot_repeat_rewritten_to_clinic(ctx):
    """The dashboard case: greeting asked the reason, texter said 'I want you to book an appointment', the model
    asked the reason again -> one rewrite asks the clinic."""
    ctx.recent = [_in("Hi"), _out(GREETING)]
    clinic_q = "Which clinic works best for you: Laguna Niguel, Dana Point or Mission Viejo?"
    llm = FakeLLM([say("What brings you in today?"), say(clinic_q)])
    res = agent(llm)
    assert res.reply == clinic_q and len(llm.calls) == 2
    assert "already asked" in llm.calls[1]["messages"][-1]["content"]


def test_repeat_rewrite_failure_keeps_reply(ctx):
    ctx.recent = [_in("Hi"), _out(GREETING)]
    res = agent(FakeLLM([say("What brings you in today?")]))       # rewrite raises (script exhausted)
    assert res.reply == "What brings you in today?" and not res.error


def test_no_reply_and_fallback_untouched(ctx):
    llm = FakeLLM([say("[NO_REPLY]")])
    res = agent(llm, "thanks")
    assert res.no_reply and len(llm.calls) == 1


def test_prompt_has_one_question_and_no_repeat_rules():
    p = A.render_prompt("CTX")
    assert "ONE per text" in p and "Never \"What brings you in, and which clinic" in p
    assert "Never ask a question you already asked in this thread" in p
    assert "\"I want to book an appointment\" does not answer the reason" in p


def test_rewrite_that_drops_the_greeting_is_not_used(ctx):
    """Real-model run: the rewrite dropped the first-text greeting -> keep the draft's first question instead."""
    draft = ("Hi, welcome to Rausch Physical Therapy & Wellness! This is Elliot, our AI scheduling assistant. What area "
             "would you like help with, and which clinic works best: Laguna Niguel, Dana Point or Mission Viejo?")
    res = agent(FakeLLM([say(draft), say("What area would you like help with?")]), "Hi")
    assert res.reply == ("Hi, welcome to Rausch Physical Therapy & Wellness! This is Elliot, our AI scheduling "
                         "assistant. What area would you like help with?")


def test_prompt_name_rule():
    assert "Never ask for the last name again" in A.render_prompt("CTX")
