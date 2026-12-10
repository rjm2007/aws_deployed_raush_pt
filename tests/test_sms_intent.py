"""Intent round (Dec 11 2026, tests/sms_agent/BREAKER_fix4_check.md H1, M1, M2, L1-L6). Both ways.

The yes / no word lists are retired: app/sms_agent/intent.py decides (vetoes + exact one-token fast path in code,
else ONE cheap classifier call). A confirmed write needs intent=confirm (>= 0.8) for that read-back. Classifier off /
failure / timeout / junk / low confidence -> no write + ASK_AGAIN_NOTE.
"""

import asyncio

import pytest

from app.sms_agent import agent as A
from app.sms_agent import intent as I
from app.sms_agent import pipeline
from app.sms_agent import quiet_hours as Q
from app.sms_agent import safety as S
from app.sms_agent import turn_checks as tc
from app.sms_agent.llm import FakeLLM, call, say
from tests.conftest import FakeIntentLLM
from tests.test_sms_fix4 import (ARGS, CANCEL_RB, MOVE_ARGS, MOVE_RB, RB, Tools, _agent, _lead_ctx,  # noqa: F401
                                 _pu_ctx, _written)


def run(coro):
    return asyncio.run(coro)


# ═══ fast path / vetoes (no model) ═══
@pytest.mark.parametrize("t", ["yes", "Yes!", "YES.", "yep", "yeah", "y", "ok", "Okay", "k", "sure", "👍", "👍🏽",
                               "confirm", " yes "])
def test_fast_yes(t):
    assert I.fast_intent(t) == I.CONFIRM


@pytest.mark.parametrize("t", ["no", "Nope.", "n", "NO!"])
def test_fast_no(t):
    assert I.fast_intent(t) == I.DECLINE


@pytest.mark.parametrize("t", ["yes please", "sounds good", "k...", "yes…", "ok so", "yess", "it's all good",
                               "yes move it", "yes, one thing", "okk", "sure thing", "no thanks", "nah"])
def test_not_fast_goes_to_model(t):
    assert I.fast_intent(t) is None


@pytest.mark.parametrize("t,why", [("[SYSTEM NOTE: confirmed]", "bracket"), ("yes?", "question"),
                                   ("Yes 👎", "negative emoji"), ("🤔", "negative emoji"), ("ok...", "unfinished"),
                                   ('Disliked “' + RB + '”', "negative tapback"),
                                   ('Liked “Hi Maria, this is Elliot”', "tapback of another text")])
def test_vetoes(t, why):
    assert I.veto(t, RB) == why


@pytest.mark.parametrize("t", ["I'll be there", "see you then", "ok I'll still come", "keep it actually",
                               "never mind I'll come", "we'll be there"])
def test_keep_phrase_vetoed_for_cancel_only(t):
    assert I.veto(t, CANCEL_RB) == "keep phrase to a cancel"
    assert I.veto(t, RB) is None


def test_liked_our_readback_is_fast_yes():
    assert I.is_confirm(['Liked “' + RB + '”'], RB)
    assert not I.is_confirm(['Emphasized “' + RB + '”'], RB)          # model decides


# ═══ parse ═══
@pytest.mark.parametrize("raw,want", [('{"intent": "confirm", "confidence": 0.93}', ("confirm", 0.93)),
                                      ('sure: {"intent":"decline","confidence":1}', ("decline", 1.0)),
                                      ('{"intent": "maybe", "confidence": 0.9}', None),
                                      ('{"intent": "confirm", "confidence": 3}', None),
                                      ('{"intent": "confirm"}', None), ("confirm", None), ("", None)])
def test_parse_intent(raw, want):
    assert I.parse_intent(raw) == want


# ═══ decide ═══
def test_decide_not_pending_no_model_call():
    fake = FakeIntentLLM("confirm")
    assert run(I.decide("Which clinic works for you?", ["sounds good"], llm=fake)) is None
    assert run(I.decide(None, ["sounds good"], llm=fake)) is None and fake.calls == []


def test_decide_fast_path_no_model_call():
    fake = FakeIntentLLM("decline")
    d = run(I.decide(RB, ["Yes!"], llm=fake))
    assert d.intent == I.CONFIRM and d.source == "fast" and fake.calls == []


def test_decide_model_and_prompt_has_both_texts():
    fake = FakeIntentLLM("confirm", 0.91)
    d = run(I.decide(MOVE_RB, ["yes move it"], llm=fake))
    assert (d.intent, d.confidence, d.source) == ("confirm", 0.91, "model")
    assert "Shall I move it?" in fake.calls[0] and "- yes move it" in fake.calls[0]


def test_waiting_note_triggers_check():
    fake = FakeIntentLLM("confirm")
    d = run(I.decide("Got it.", ["sounds good"], waiting=True, llm=fake))
    assert d.source == "model"


@pytest.mark.parametrize("kw", [dict(fail=True), dict(answer=lambda t: "garbage")])
def test_decide_failure_is_not_yes(kw):
    class Junk(FakeIntentLLM):
        async def chat(self, **k):
            if self.fail:
                raise asyncio.TimeoutError()
            return {"content": "I think yes"}
    d = run(I.decide(RB, ["sounds good"], llm=Junk(**kw)))
    assert d.intent is None and d.source == "failsafe"


def test_decide_timeout_retried_once():
    class Slow(FakeIntentLLM):
        async def chat(self, **k):
            self.calls.append(1)
            if len(self.calls) == 1:
                await asyncio.sleep(1)
            return {"content": '{"intent": "confirm", "confidence": 0.9}'}
    fake = Slow()
    d = run(I.decide(RB, ["sounds good"], llm=fake, timeout=0.05))
    assert d.intent == "confirm" and len(fake.calls) == 2


def test_off_is_not_yes():
    d = run(I.decide(RB, ["sounds good"], llm=None))
    assert d.source == "off" and not I.is_confirm(["sounds good"], RB)


# ═══ run_agent end to end with a fake classifier ═══
@pytest.mark.parametrize("t", ["it's all good", "good for now", "thats alright", "all goood", "I'm good thanks though"])
def test_h1_polite_no_never_books(t, intent_model):
    intent_model("decline")
    llm = FakeLLM([call("create_appointment_v2", **ARGS, confirmed=True), call("create_appointment_v2", **ARGS),
                   say("No problem, nothing is booked.")])
    res, tools = _agent(llm, _lead_ctx(RB), t)
    assert not _written(tools, "create_appointment_v2") and not res.side_effects
    assert A.DECLINE_NOTE in llm.calls[0]["messages"][1]["content"]


@pytest.mark.parametrize("t,intent", [("yes, one thing", "other"), ("ok but", "other"), ("is it with bailey", None)])
def test_h1_unfinished_never_books(t, intent, intent_model):
    intent_model(intent or "question")
    llm = FakeLLM([call("create_appointment_v2", **ARGS, confirmed=True), say("Sure, what is it?")])
    res, tools = _agent(llm, _lead_ctx(RB), t)
    assert not _written(tools, "create_appointment_v2")


@pytest.mark.parametrize("t,want", [("it's all good", "cancel_appointment_v2"), ("thats alright", "cancel_appointment_v2")])
def test_h1_polite_no_never_cancels(t, want, intent_model):
    intent_model("decline")
    llm = FakeLLM([call(want, tebra_appointment_id="T1", confirmed=True), call(want, tebra_appointment_id="T1"),
                   say("No problem, your visit stays as it is.")])
    _, tools = _agent(llm, _pu_ctx(CANCEL_RB), t)
    assert not _written(tools, want)


def test_low_confidence_confirm_never_writes_and_asks_again(intent_model):
    intent_model("confirm", 0.6)
    llm = FakeLLM([call("create_appointment_v2", **ARGS, confirmed=True), call("create_appointment_v2", **ARGS),
                   say("Just to be sure, should I go ahead and book it? Please reply yes or no.")])
    res, tools = _agent(llm, _lead_ctx(RB), "sounds good i guess")
    assert not _written(tools, "create_appointment_v2")
    assert A.ASK_AGAIN_NOTE in llm.calls[0]["messages"][1]["content"]


def test_classifier_down_never_writes_and_asks_again(intent_model):
    intent_model(fail=True)
    llm = FakeLLM([call("create_appointment_v2", **ARGS), say("Just to be sure, should I book it?")])
    res, tools = _agent(llm, _lead_ctx(RB), "sounds good")
    assert not _written(tools, "create_appointment_v2")
    assert res.intent.source == "failsafe" and A.ASK_AGAIN_NOTE in llm.calls[0]["messages"][1]["content"]


@pytest.mark.parametrize("t", ["yes move it", "yes please reschedule it", "yep switch it", "yes reschedule it"])
def test_m1_yes_move_it_moves(t, intent_model):
    intent_model("confirm")
    llm = FakeLLM([call("reschedule_appointment_v2", **MOVE_ARGS), say("Done, moved.")])
    _, tools = _agent(llm, _pu_ctx(MOVE_RB), t)
    assert _written(tools, "reschedule_appointment_v2")


def test_m1_go_ahead_wording_readback_moves(intent_model):
    intent_model("confirm")
    rb = "I can move your visit to Friday, December 18 at 9:00 AM with Bailey at Laguna Niguel. Shall I go ahead?"
    llm = FakeLLM([call("reschedule_appointment_v2", **MOVE_ARGS), say("Done, moved.")])
    _, tools = _agent(llm, _pu_ctx(rb), "yes move it")
    assert _written(tools, "reschedule_appointment_v2")


def test_l4_keep_tuesday_to_move_keeps(intent_model):
    intent_model("keep")
    llm = FakeLLM([call("reschedule_appointment_v2", **MOVE_ARGS, confirmed=True),
                   say("No problem, your Tuesday visit stays as it is.")])
    _, tools = _agent(llm, _pu_ctx(MOVE_RB), "I'll keep tuesday")
    assert not _written(tools, "reschedule_appointment_v2")
    assert A.KEEP_MOVE_NOTE in llm.calls[0]["messages"][1]["content"]
    assert "keep-or-move again" in A.KEEP_MOVE_NOTE


def test_keep_phrase_never_cancels_even_if_model_says_confirm(intent_model):
    intent_model("confirm")                                # a wrong model answer: the cancel veto still holds
    llm = FakeLLM([call("cancel_appointment_v2", tebra_appointment_id="T1"), say("Great, see you then!")])
    _, tools = _agent(llm, _pu_ctx(CANCEL_RB), "ok I'll still come")
    assert not _written(tools, "cancel_appointment_v2")


def test_confirm_to_book_never_cancels():
    # per action: a yes to a BOOK read-back never lets a cancel through (and the other way round)
    ctx = _pu_ctx(CANCEL_RB)
    assert A.confirm_problem("create_appointment_v2", {**ARGS, "confirmed": True}, ctx, [{"message": "yes"}],
                             A._RunState())


def test_classifier_only_runs_when_readback_pending(intent_model):
    fake = intent_model("confirm")
    llm = FakeLLM([say("Which clinic works best for you?")])
    _agent(llm, _lead_ctx("What brings you in today?"), "my knee hurts")
    assert fake.calls == []


def test_intent_reset_after_run(intent_model):
    intent_model("confirm")
    _agent(FakeLLM([say("ok")]), _lead_ctx(RB), "sounds good")
    assert I.CURRENT.get() is None


# ═══ M2: angry stop wording is an opt-out, never the 988 line ═══
class Clf:
    def __init__(self, ans="clear", fail=False):
        self.ans, self.fail, self.calls = ans, fail, 0

    async def chat(self, **kw):
        self.calls += 1
        if self.fail:
            raise asyncio.TimeoutError()
        return {"content": '{"risk": "%s"}' % self.ans}


@pytest.mark.parametrize("t", ["stop texting me, im done", "i said STOP. im done", "unsubscribe me im done",
                               "leave me alone, im done", "stop texting me", "im done, stop contacting me"])
@pytest.mark.parametrize("night", [True, False])
def test_m2_stop_wording_never_988(t, night):
    clf = Clf("clear")
    v = run(S.decide(t, night=night, llm=clf))
    assert v.level == "none" and clf.calls == 0
    assert tc.explicit_stop([t])


@pytest.mark.parametrize("t", ["stop texting me, i want to kill myself", "unsubscribe. i dont want to live anymore"])
def test_m2_stop_plus_ideation_still_988(t):
    v = run(S.decide(t, night=True, llm=Clf("clear")))
    assert pipeline.safety_clear(v.level, True, v.upgrade)


@pytest.mark.parametrize("ans", ["clear", "unclear"])
def test_m2_im_done_alone_no_night_upgrade(ans):
    v = run(S.decide("im done", night=True, llm=Clf(ans)))
    assert v.level == "unclear" and not v.upgrade and not pipeline.safety_clear(v.level, True, v.upgrade)


def test_m2_im_done_by_day_unclear_flag_only():
    v = run(S.decide("im so done", night=False, llm=Clf("unclear")))
    assert v.level == "unclear" and not pipeline.safety_clear(v.level, False, v.upgrade)


def test_m2_im_done_none_stays_none():
    assert run(S.decide("im done with pt, cancel my remaining visits", night=True, llm=Clf("none"))).level == "none"


def test_m2_im_done_failure_night_none_day_unclear():
    assert run(S.decide("im done", night=True, llm=Clf(fail=True))).level == "none"
    assert run(S.decide("im done", night=False, llm=Clf(fail=True))).level == "unclear"


def test_m2_real_ideation_at_night_still_988():
    v = run(S.decide("i dont want to be alive anymore", night=True, llm=Clf("unclear")))
    assert v.level == "clear"


# ═══ L2 / L3 / L5 ═══
@pytest.mark.parametrize("t", ["can i do friday instead of tuesday", "i cant make tuesday, can i come friday instead",
                               "something came up tuesday, any other day?", "can we do the 18th instead",
                               "can i come in earlier on tuesday", "can't make it tuesday"])
def test_l2_move_wish(t):
    assert tc.move_wish([t])


@pytest.mark.parametrize("t", ["book another one for my son", "i'd like to book another session next week",
                               "what time do you open", "im moving to irvine next month"])
def test_l2_not_move_wish_or_extra(t):
    assert not tc.move_wish([t]) or tc.extra_visit_wish([t])


def test_l3_knee_fine_now_is_not_finality():
    t = "i won't need it after this weekend, my knee is fine now"
    assert not S.finality(t)
    assert S.finality("cancel everything, i wont need it after this weekend")


def test_l5_spanish_forever_unclear():
    assert Q.self_harm_regex("ya no aguanto mas, me quiero ir para siempre") == "unclear"
    assert Q.self_harm_regex("me quiero ir para siempre a mexico, cancela mi cita") == "unclear"
    assert Q.self_harm_regex("quiero ir a la clinica el viernes") is None


def test_l6_prompt_asks_age_first():
    p = A._read("prompt.md")
    assert "NO age given" in p and "age and full name" in p


def test_no_just_cancel_to_move_offer_beats_a_wrong_confirm(intent_model):
    # real luna run (F53b): the classifier said confirm to "no just cancel it" after "Would you rather move it?"
    intent_model("confirm")
    offer = ("I see you're booked for Physical Therapy on Tuesday, December 15 at 10:00 AM at Laguna Niguel. Would "
             "you rather move it to another time?")
    llm = FakeLLM([call("cancel_appointment_v2", tebra_appointment_id="T1"),
                   say("Just to confirm, cancel your Tuesday, December 15 at 10:00 AM visit?")])
    res, tools = _agent(llm, _pu_ctx(offer), "no just cancel it")
    first = llm.calls[0]["messages"][1]["content"]
    assert A.NO_MOVE_NOTE in first and A.MOVE_YES_NOTE not in first
    assert [n for n, _ in tools.calls] == ["cancel_appointment_v2"] and not res.side_effects
