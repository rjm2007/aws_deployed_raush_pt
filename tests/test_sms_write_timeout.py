"""PY03 (real run, Dec 11): a ~45 s model call hit the 45 s run budget AFTER a BOOKED result and the texter got the
generic "front desk will follow up" text. Now: (1) every model call is capped (CALL_SECONDS) with one retry inside
the budget; (2) timeout / error after a finished write -> a short code-built confirmation from the tool result
(agent, pipeline outer timeout, sandbox); (3) read-only runs keep the fallback. FakeLLM only, no real model."""
import asyncio
import sys
import time

import pytest

from app.sms_agent import agent as A
from app.sms_agent import context as C
from app.sms_agent import pipeline
from app.sms_agent import tools as T
from app.sms_agent.llm import FakeLLM, LLMError, call, say
from app.utils.time_utils import la_to_utc
from tests.test_sms_pipeline import PHONE as P_PHONE, env, inbound, run  # noqa: F401  (env = pytest fixture)

PHONE = "+17145550123"
NOW = la_to_utc("2026-12-09", 10, 0)
BOOKED = ("BOOKED: Evaluation with Bailey Advincula on Tuesday, December 15 at 10:00 AM at our Laguna Niguel clinic "
          "for Maria. Confirm these details to the caller. [ids (do not read aloud): appointment_id:a1 tebra_id:77 "
          "tebra_patient_id:9 patient:new]")
MOVED = ("RESCHEDULED: Follow-up visit moved to Byron Lee on Wednesday, December 16 at 2:30 PM at our Dana Point "
         "clinic. Confirm the new day, time and clinician to the caller. [ids (do not read aloud): appointment_id:s "
         "tebra_id:78 old_tebra_id:70]")
MOVED_OLD_LEFT = MOVED.replace("clinic. Confirm", "clinic. Their old time could not be removed automatically; tell "
                                                  "them the front desk will clear it. Confirm")
CANCELLED = ("CANCELLED: their Friday, December 18 at 9:00 AM appointment with Camery Ott at our Mission Viejo clinic "
             "is cancelled. Tell them, and ask if they'd like to book a new time. [ids (do not read aloud): "
             "tebra_id:79]")
READBACK = ("I can book Tuesday, December 15 at 10:00 AM with Bailey at Laguna Niguel. Shall I book it?")
YES = [{"id": "m1", "direction": "inbound", "message": "yes", "created_at": "2026-12-09T18:00:00+00:00"}]


def _st(*succ):
    st = A._RunState()
    st.successes = set(succ)
    return st


# ─── pure: write_confirm_text ────────────────────────────────────────────────

def test_booked_text_and_guard_ok():
    text, staff = A.write_confirm_text([BOOKED])
    assert text == ("You're booked for Tuesday, December 15 at 10:00 AM at Laguna Niguel with Bailey Advincula. "
                    "Anything else I can help with?")
    assert staff is None and len(text) <= A.MAX_CHARS
    assert A.guard(text, _st("BOOKED"), C.Ctx(phone=PHONE)) == (text, False, None)
    # and the guard WOULD block it without the success (so the claim is a real claim the guard checks)
    assert A.guard(text, _st(), C.Ctx(phone=PHONE))[0] == A.SAFE_CLAIM_TEXT


def test_moved_text_and_guard_ok():
    text, staff = A.write_confirm_text([MOVED])
    assert text.startswith("Your visit is moved to Wednesday, December 16 at 2:30 PM at Dana Point with Byron Lee.")
    assert staff is None and A.guard(text, _st("RESCHEDULED"), C.Ctx(phone=PHONE)) == (text, False, None)


def test_moved_old_time_left_flags_staff():
    text, staff = A.write_confirm_text([MOVED_OLD_LEFT])
    assert "Our front desk will clear your old time." in text and staff == A.OLD_LEFT_STAFF


def test_cancelled_text_and_guard_ok():
    text, staff = A.write_confirm_text([CANCELLED])
    assert text == ("Your Friday, December 18 at 9:00 AM visit at Mission Viejo is cancelled. "
                    "Would you like to book a new time?")
    assert staff is None and A.guard(text, _st("CANCELLED"), C.Ctx(phone=PHONE)) == (text, False, None)


def test_cancel_plus_book_both_said():
    text, staff = A.write_confirm_text([CANCELLED, BOOKED])
    assert "is cancelled." in text and "You're booked for" in text and text.endswith("Anything else I can help with?")
    assert staff is None and len(text) <= A.MAX_CHARS
    assert A.guard(text, _st("CANCELLED", "BOOKED"), C.Ctx(phone=PHONE)) == (text, False, None)


@pytest.mark.parametrize("w", ["BOOKED: done [ids (do not read aloud): x]", "RESCHEDULED: ok", "CANCELLED: appointment "
                               "123 is cancelled and the time is free again."])
def test_unparsed_result_short_text_and_staff(w):
    text, staff = A.write_confirm_text([w])
    assert text and staff == A.WRITE_UNCLEAR_STAFF and "[" not in text and "123" not in text
    head = w.split(":")[0]
    assert A.guard(text, _st(head), C.Ctx(phone=PHONE)) == (text, False, None)


def test_already_cancelled_repeat():
    text, staff = A.write_confirm_text(["CANCELLED: that appointment is already cancelled. [ids (do not read aloud): "
                                        "tebra_id:5 repeat]"])
    assert text == "That visit is cancelled. Would you like to book a new time?" and staff is None


def test_too_long_falls_back_to_short_forms():
    long = BOOKED.replace("Bailey Advincula", "X" * 250)
    text, staff = A.write_confirm_text([long, MOVED])
    assert len(text) <= A.MAX_CHARS and "X" * 20 not in text and staff == A.WRITE_UNCLEAR_STAFF


def test_no_write_none():
    assert A.write_confirm_text([]) == (None, None)
    assert A.write_confirm_text(["CONFIRM FIRST: not booked yet", "Options: ..."]) == (None, None)


# ─── run_agent ───────────────────────────────────────────────────────────────

def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def ctx(monkeypatch):
    c = C.Ctx(phone=PHONE)
    c.leads = [{"id": "L1", "full_name": "Maria Lopez"}]

    async def build(phone, rid="?", now_utc=None):
        return c
    monkeypatch.setattr(C, "build_context", build)
    return c


@pytest.fixture
def tools(monkeypatch):
    log, replies = [], {}

    async def dispatch(name, args, ctx, rid="?"):
        log.append(name)
        r = replies.get(name, "OK")
        return T.ToolOut(r, side_effect=r.startswith(("BOOKED", "RESCHEDULED", "CANCELLED")))
    monkeypatch.setattr(T, "dispatch", dispatch)
    return log, replies


@pytest.fixture
def fast_budget(monkeypatch):
    monkeypatch.setenv("SMS_AGENT_TOTAL_SECONDS", "3")
    monkeypatch.setenv("SMS_AGENT_CALL_SECONDS", "0.4")


def _slow(seconds, then=None):
    async def step(messages, tools):
        await asyncio.sleep(seconds)
        return then or say("too late")
    return step


def _agent(llm, msgs=YES):
    return _run(A.run_agent(PHONE, msgs, rid="t", llm=llm, now_utc=NOW))


def _readback(ctx):
    ctx.recent = [{"id": "o1", "direction": "outbound", "message": READBACK,
                   "created_at": "2026-12-09T17:59:00+00:00"}]


def _book_call():
    return call("create_appointment_v2", confirmed=True, date="2026-12-15", time="10:00", location="Laguna Niguel",
                name="Maria Lopez")


def test_timeout_after_booked_sends_confirmation(ctx, tools, fast_budget):
    _readback(ctx)
    tools[1]["create_appointment_v2"] = BOOKED
    t0 = time.monotonic()
    res = _agent(FakeLLM([_book_call(), _slow(5), _slow(5)]))
    assert time.monotonic() - t0 < 2.5                       # two capped calls, not the full budget per call
    assert res.reply.startswith("You're booked for Tuesday, December 15 at 10:00 AM at Laguna Niguel with Bailey")
    assert res.reply != A.FALLBACK_TEXT and A.FALLBACK_TEXT not in res.reply
    assert res.write_confirm and res.error == "TimeoutError" and not res.no_reply and res.side_effects
    assert res.needs_staff is None                            # details clear -> no staff flag
    assert "create_appointment_v2 finished: BOOKED" in (res.tool_notes or "")
    assert len(res.reply) <= A.MAX_CHARS


def test_model_error_after_booked_sends_confirmation(ctx, tools):
    _readback(ctx)
    tools[1]["create_appointment_v2"] = BOOKED
    res = _agent(FakeLLM([_book_call(), LLMError("x"), LLMError("y")]))
    assert res.reply.startswith("You're booked for") and res.write_confirm and res.needs_staff is None


def test_confirmation_even_if_fallback_sent_recently(ctx, tools):
    _readback(ctx)
    ctx.recent.insert(0, {"id": "o0", "direction": "outbound", "message": A.FALLBACK_TEXT,
                          "created_at": "2026-12-09T17:00:00+00:00"})
    tools[1]["create_appointment_v2"] = BOOKED
    res = _agent(FakeLLM([_book_call(), LLMError("x"), LLMError("y")]))
    assert res.reply.startswith("You're booked for") and not res.no_reply


def test_timeout_after_cancel_sends_cancel_confirmation(ctx, tools, fast_budget):
    ctx.upcoming = [{"date": "2026-12-18", "time": "09:00", "late": False, "tebra_appointment_id": "79"}]
    ctx.recent = [{"id": "o1", "direction": "outbound", "message": "Just to confirm, you'd like to cancel your "
                   "Friday, December 18 at 9:00 AM appointment at our Mission Viejo clinic?",
                   "created_at": "2026-12-09T17:59:00+00:00"}]
    tools[1]["cancel_appointment_v2"] = CANCELLED
    res = _agent(FakeLLM([call("cancel_appointment_v2", confirmed=True, tebra_appointment_id="79"),
                          _slow(5), _slow(5)]), YES)
    assert "cancel_appointment_v2" in res.tools
    assert res.reply == ("Your Friday, December 18 at 9:00 AM visit at Mission Viejo is cancelled. "
                         "Would you like to book a new time?")


def test_timeout_after_read_only_keeps_fallback(ctx, tools, fast_budget):
    tools[1]["check_availability_v2"] = "Options: Tuesday at 9:00 AM. [ids (do not read aloud): x]"
    res = _agent(FakeLLM([call("check_availability_v2", location="Laguna Niguel"), _slow(5), _slow(5)]),
                 [dict(YES[0], message="any times tuesday?")])
    assert res.reply == A.FALLBACK_TEXT and not res.write_confirm and res.needs_staff and res.tool_notes is None


def test_timeout_after_confirm_first_only_keeps_fallback(ctx, tools, fast_budget):
    tools[1]["create_appointment_v2"] = "CONFIRM FIRST: not booked yet. Read it back."
    res = _agent(FakeLLM([call("create_appointment_v2", date="2026-12-15", time="10:00"), _slow(5), _slow(5)]),
                 [dict(YES[0], message="book the 10am")])
    assert res.reply == A.FALLBACK_TEXT and not res.write_confirm


def test_slow_first_call_retried_inside_budget(ctx, tools, fast_budget):
    llm = FakeLLM([_slow(5), say("Which clinic works best for you?")])
    t0 = time.monotonic()
    res = _agent(llm, [dict(YES[0], message="hi")])
    assert res.reply == "Which clinic works best for you?" and res.error is None
    assert time.monotonic() - t0 < 1.5
    assert [round(c["timeout"], 1) for c in llm.calls] == [0.4, 0.4]


def test_call_cap_default_20s(monkeypatch):
    monkeypatch.delenv("SMS_AGENT_CALL_SECONDS", raising=False)
    assert A._call_cap(45) == 20.0 and A._call_cap(7) == 7
    monkeypatch.setenv("SMS_AGENT_CALL_SECONDS", "junk")
    assert A._call_cap(45) == 20.0


def test_normal_booked_reply_unchanged(ctx, tools):
    _readback(ctx)
    tools[1]["create_appointment_v2"] = BOOKED
    res = _agent(FakeLLM([_book_call(), say("You're all set for Tuesday, December 15 at 10:00 AM with Bailey at "
                                            "Laguna Niguel! Anything else?")]))
    assert res.reply.startswith("You're all set") and not res.write_confirm and res.error is None


# ─── pipeline: OUTER timeout (run_agent cancelled) after a finished write ─────

def _real_sink_on_fake_module(monkeypatch):
    mod = sys.modules["app.sms_agent.agent"]
    for k in ("RESULT_SINK", "AgentResult", "write_confirm_text"):
        monkeypatch.setattr(mod, k, getattr(A, k), raising=False)


def test_pipeline_outer_timeout_after_booked(env, monkeypatch):
    _real_sink_on_fake_module(monkeypatch)
    monkeypatch.setattr(pipeline, "AGENT_TIMEOUT_SECONDS", 0.3)

    async def behavior(phone, msgs):
        sink = A.RESULT_SINK.get()
        sink.writes.append(BOOKED)
        sink.side_effects = True
        await asyncio.sleep(5)
    env.agent.behavior = behavior

    async def go():
        await inbound(env, "yes")
        env.clock.advance(16)
        return await pipeline.process_thread(P_PHONE)
    assert run(go()) == "replied"
    msgs = [r["message"] for r in env.db.outbound(P_PHONE)]
    assert len(msgs) == 1 and msgs[0].startswith("You're booked for Tuesday, December 15 at 10:00 AM")
    assert pipeline.FALLBACK_TEXT not in msgs[0]


def test_pipeline_outer_timeout_no_write_fallback(env, monkeypatch):
    _real_sink_on_fake_module(monkeypatch)
    monkeypatch.setattr(pipeline, "AGENT_TIMEOUT_SECONDS", 0.3)

    async def behavior(phone, msgs):
        await asyncio.sleep(5)
    env.agent.behavior = behavior

    async def go():
        await inbound(env, "any times tuesday?")
        env.clock.advance(16)
        return await pipeline.process_thread(P_PHONE)
    assert run(go()) == "fallback"
    assert [r["message"] for r in env.db.outbound(P_PHONE)] == [pipeline.FALLBACK_TEXT]


def test_pipeline_agent_write_confirm_result_sent(env):
    from tests.sms_fakes import agent_result
    text, _ = A.write_confirm_text([BOOKED])
    env.agent.behavior = lambda p, m: agent_result(text, side_effects=True, tools=["create_appointment_v2"],
                                                   error="TimeoutError")

    async def go():
        await inbound(env, "yes")
        env.clock.advance(16)
        return await pipeline.process_thread(P_PHONE)
    assert run(go()) == "replied"
    assert [r["message"] for r in env.db.outbound(P_PHONE)] == [text]


# ─── sandbox (dashboard test chat) shares the path ──────────────────────────

def test_sandbox_outer_timeout_after_booked(monkeypatch):
    from tests import test_sms_test_chat as tchat
    from app.sms_agent import sandbox
    monkeypatch.setattr(tchat.cfg, "SMS_TEST_KEY", tchat.KEY)
    monkeypatch.setattr(sandbox, "get_llm", lambda: FakeLLM([say("unused")]))
    monkeypatch.setattr(pipeline, "AGENT_TIMEOUT_SECONDS", 0.3)

    async def slow_agent(*a, **k):
        sink = A.RESULT_SINK.get()
        sink.writes.append(BOOKED)
        await asyncio.sleep(5)
    monkeypatch.setattr(A, "run_agent", slow_agent)
    r = tchat._post(tchat._body(texts=["yes"])).json()
    assert len(r["replies"]) == 1 and r["replies"][0].startswith("You're booked for Tuesday, December 15")
    assert pipeline.FALLBACK_TEXT not in r["replies"][0] and "after a finished write" in r["gate"]["note"]


def test_sandbox_outer_timeout_no_write_fallback(monkeypatch):
    from tests import test_sms_test_chat as tchat
    from app.sms_agent import sandbox
    monkeypatch.setattr(sandbox, "get_llm", lambda: FakeLLM([say("unused")]))
    monkeypatch.setattr(pipeline, "AGENT_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(tchat.cfg, "SMS_TEST_KEY", tchat.KEY)

    async def slow_agent(*a, **k):
        await asyncio.sleep(5)
    monkeypatch.setattr(A, "run_agent", slow_agent)
    r = tchat._post(tchat._body(texts=["hi"])).json()
    assert r["replies"] == [pipeline.FALLBACK_TEXT]
