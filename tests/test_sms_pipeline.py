"""SMS agent pipeline (E1): keywords, MMS, debounce, gates, at-most-once send, fallback, logs.
Real app/db/sms.py + sms_threads.py on an in-memory FakeCore; the agent (E2) is a FakeAgent via sys.modules."""

import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone

import pytest

from app.core import config as cfg
from app.db import sms as db_sms
from app.db import sms_threads
from app.services import twilio_service
from app.sms_agent import debounce, keywords, outbox, pipeline, quiet_hours
from tests.sms_fakes import FakeAgent, FakeClock, FakeCore, agent_result

PHONE = "+17145550123"
OURS = "+19495550000"
T0 = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)      # Wed 10:00 PT


def run(coro):
    return asyncio.run(coro)


class Env:
    pass


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "rest")
    e = Env()
    e.clock = FakeClock(T0)
    e.db = FakeCore(e.clock).install(monkeypatch)
    monkeypatch.setattr(pipeline, "_now", e.clock)
    for k, v in {"SMS_AGENT_ENABLED": True, "SMS_SEND_MODE": "record", "TWILIO_ACCOUNT_SID": "AC1",
                 "TWILIO_FROM_NUMBER": OURS, "SMS_OWN_KEYWORD_REPLIES": True, "SMS_DEBOUNCE_SECONDS": 15,
                 "SMS_DEBOUNCE_MAX_SECONDS": 60, "SMS_RATE_MAX_PER_2MIN": 8, "SMS_RATE_MAX_PER_DAY": 40,
                 "SMS_QUIET_START": 21, "SMS_QUIET_END": 8}.items():
        monkeypatch.setattr(cfg, k, v)
    e.agent = FakeAgent()
    monkeypatch.setitem(sys.modules, "app.sms_agent.agent", e.agent.module())
    monkeypatch.setattr(pipeline, "_get_llm", lambda: object())

    async def no_summary(phone, rid):
        return None
    monkeypatch.setattr(pipeline, "_maybe_summarize", no_summary)
    e.deb = debounce.Debouncer(clock=e.clock)
    monkeypatch.setattr(debounce, "_DEBOUNCER", e.deb)
    e.twilio_http = []
    real_send = twilio_service.twilio_send_sms

    async def counting_send(to, body):        # real function; HTTP layer would be the blocked client
        ok, sid, err = await real_send(to, body)
        if not (sid or "").startswith("REC-"):
            e.twilio_http.append(to)
        return ok, sid, err
    monkeypatch.setattr(twilio_service, "twilio_send_sms", counting_send)
    return e


def form(body="hi", sid=None, frm=PHONE, media=0, to=OURS):
    return {"AccountSid": "AC1", "From": frm, "To": to, "Body": body, "NumMedia": str(media),
            "MessageSid": sid or f"SM{abs(hash((body, frm, datetime.now().timestamp()))) % 10**12}"}


async def inbound(env, body="hi", **kw):
    return await pipeline.handle_inbound(form(body, **kw), "t-rid", now=env.clock())


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)
    if pipeline._BG:
        await asyncio.gather(*list(pipeline._BG), return_exceptions=True)


# ─── U2 duplicate sid ──────────────────────────────────────────────────────────

def test_u2_same_sid_twice_sequential_and_gather(env):
    async def go():
        assert await inbound(env, "hello", sid="SM1") == "stored"
        assert await inbound(env, "hello", sid="SM1") == "duplicate"
        outs = await asyncio.gather(inbound(env, "again", sid="SM2"), inbound(env, "again", sid="SM2"))
        return outs
    outs = run(go())
    assert sorted(outs) == ["duplicate", "stored"]
    assert len(env.db.inbound(PHONE)) == 2
    assert env.db.thread(PHONE)["pending_seq"] == 2          # one schedule per real text


def test_u2_duplicate_before_011_caught_by_lookup(env):
    env.db.missing_cols["sms_conversations"] = {"status", "meta"}
    env.db.missing_tables.add("sms_threads")

    async def go():
        return [await inbound(env, "hello", sid="SM9"), await inbound(env, "hello", sid="SM9")]
    assert run(go()) == ["stored", "duplicate"]
    assert len(env.db.inbound(PHONE)) == 1


# ─── U3 / U4 / U5 keywords ─────────────────────────────────────────────────────

@pytest.mark.parametrize("body", ["STOP", "stop", "Stop.", " STOP ALL ", "unsubscribe", "Cancel all", "END", "quit!",
                                  "REVOKE", "OPTOUT", "stopall"])
def test_u3_stop_variants(body):
    assert keywords.classify(body) == "stop"


@pytest.mark.parametrize("body", ["stop texting me", "cancel my appt", "end of day works", "please stop", "help me book",
                                  "yes", "info about pricing", "I want to quit PT"])
def test_u3_not_keywords(body):
    assert keywords.classify(body) is None


def test_u4_start_unstop_yes_only_when_opted_out():
    assert keywords.classify("START") == "start"
    assert keywords.classify("unstop") == "start"
    assert keywords.classify("YES") is None
    assert keywords.classify("Yes!", opted_out=True) == "start"


def test_u3_stop_opts_out_and_confirms_once(env):
    env.db.rows("leads").append({"id": "L1", "phone": PHONE, "metadata": {"x": 1}, "updated_at": T0.isoformat()})

    async def go():
        assert await inbound(env, "STOP") == "keyword_stop"
        await settle()
        assert await inbound(env, "stop") == "keyword_stop"     # already opted out: no 2nd confirmation
        await settle()
    run(go())
    th = env.db.thread(PHONE)
    assert th["opted_out"] is True and th["pending_seq"] == 0
    lead = env.db.rows("leads")[0]
    assert lead["metadata"]["do_not_text"] is True and lead["metadata"]["x"] == 1
    out = env.db.outbound(PHONE)
    assert len(out) == 1 and out[0]["intent"] == outbox.INTENT_AUTO and out[0]["status"] == "recorded"
    assert "unsubscribed" in out[0]["message"] and not env.agent.calls


def test_bare_cancel_is_opt_out_plus_staff(env):
    env.db.rows("leads").append({"id": "L1", "phone": PHONE, "metadata": {}, "updated_at": T0.isoformat()})
    run(inbound(env, "CANCEL"))
    th = env.db.thread(PHONE)
    assert th["opted_out"] and th["needs_staff"] and "CANCEL" in th["needs_staff_reason"]
    md = env.db.rows("leads")[0]["metadata"]
    assert md["do_not_text"] is True and "CANCEL" in md["sms_needs_staff"]["reason"]


def test_u4_start_and_yes_reenable(env):
    async def go():
        await inbound(env, "STOP")
        await settle()
        assert await inbound(env, "YES") == "keyword_start"
        await settle()
    run(go())
    assert env.db.thread(PHONE)["opted_out"] is False
    assert [m["message"].split()[1] for m in env.db.outbound(PHONE)] == ["unsubscribed", "resubscribed"]


def test_u5_help_once_no_agent(env):
    async def go():
        assert await inbound(env, "HELP") == "keyword_help"
        await settle()
        assert await inbound(env, "info") == "keyword_help"
        await settle()
    run(go())
    out = env.db.outbound(PHONE)
    assert len(out) == 2 and all(cfg.FRONT_DESK_PHONE in m["message"] for m in out)
    assert env.db.thread(PHONE) is None and not env.agent.calls      # no debounce, no agent


# ─── U6 opted out ──────────────────────────────────────────────────────────────

def test_u6_opted_out_text_stored_no_outbound(env):
    async def go():
        await inbound(env, "STOP")
        await settle()
        n = len(env.db.outbound(PHONE))
        assert await inbound(env, "actually can I book?") == "opted_out"
        env.clock.advance(30)
        return n
    n = run(go())
    assert len(env.db.outbound(PHONE)) == n == 1
    assert len(env.db.inbound(PHONE)) == 2 and not env.agent.calls


def test_u6_opted_out_gate_in_worker(env):
    async def go():
        await inbound(env, "can I book")
        await sms_threads.set_opt_out(PHONE, True)
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "opted_out"
    assert not env.db.outbound(PHONE) and not env.agent.calls
    assert env.db.thread(PHONE)["pending_reply_at"] is None


# ─── U7 MMS ────────────────────────────────────────────────────────────────────

def test_u7_mms_empty_body_fixed_reply(env):
    async def go():
        await inbound(env, "", media=1)
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "mms"
    out = env.db.outbound(PHONE)
    assert [m["message"] for m in out] == [pipeline.MMS_TEXT] and not env.agent.calls
    assert env.db.inbound(PHONE)[0]["meta"] == {"num_media": 1}


def test_u7_mms_with_body_goes_to_agent_with_note(env):
    async def go():
        await inbound(env, "here is my insurance card", media=2)
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    (_, msgs), = env.agent.calls
    assert msgs[0]["message"] == "here is my insurance card [also sent a photo]"


# ─── U8 debounce with a fake clock ─────────────────────────────────────────────

def _drive(env, schedule_texts, until_s, step=1.0):
    """Texts at given offsets; the debouncer is ticked every `step` s. Returns [(t, outcome, n_msgs)]."""
    runs = []

    async def proc(phone):
        n_before = len(env.agent.calls)
        out = await pipeline.process_thread(phone)
        if out not in ("not_due",):
            runs.append(((env.clock() - T0).total_seconds(), out,
                         len(env.agent.calls[-1][1]) if len(env.agent.calls) > n_before else 0))
    env.deb.process = proc

    async def go():
        pending = sorted(schedule_texts)
        t = 0.0
        while t <= until_s:
            while pending and pending[0] <= t:
                await inbound(env, f"text at {pending.pop(0)}")
            await env.deb.run_due(env.clock())
            await asyncio.sleep(0)
            if env.deb.running:
                await asyncio.gather(*env.deb.running.values())
            t += step
            env.clock.advance(step)
    run(go())
    return runs


def test_u8_burst_of_three_one_reply(env):
    runs = _drive(env, [0, 5, 10], 40)
    assert runs == [(25.0, "replied", 3)]
    assert len(env.db.outbound(PHONE)) == 1


def test_u8_ten_texts_capped_at_60s(env):
    runs = _drive(env, [i * 10 for i in range(10)], 61)
    assert runs[0][0] == 60.0 and runs[0][1] == "replied" and runs[0][2] == 7


# ─── U9 text arriving during the agent run ─────────────────────────────────────

@pytest.mark.parametrize("side_effects,expect_outbound", [(False, 1), (True, 2)])
def test_u9_text_during_run(env, side_effects, expect_outbound):
    first = {"done": False}

    async def behavior(phone, msgs):
        if not first["done"]:
            first["done"] = True
            await inbound(env, "oh and also mornings please")    # webhook during the run
            return agent_result("Draft 1", side_effects=side_effects, tools=["create_appointment_v2"] if side_effects else [])
        return agent_result("Reply covering everything")
    env.agent.behavior = behavior

    async def go():
        await inbound(env, "can I book Tuesday")
        env.clock.advance(20)
        o1 = await pipeline.process_thread(PHONE)
        env.clock.advance(20)
        o2 = await pipeline.process_thread(PHONE)
        env.clock.advance(20)
        o3 = await pipeline.process_thread(PHONE)
        return o1, o2, o3
    o1, o2, o3 = run(go())
    out = env.db.outbound(PHONE)
    assert len(out) == expect_outbound
    if side_effects:
        assert (o1, o2) == ("replied", "replied") and [m["message"] for m in out] == ["Draft 1", "Reply covering everything"]
        assert len(env.agent.calls[1][1]) == 1          # 2nd run only sees the newer text
    else:
        assert o1 == "discarded" and o2 == "replied" and out[0]["message"] == "Reply covering everything"
        assert len(env.agent.calls[1][1]) == 2          # one reply covers both texts
    assert o3 == "not_pending"


# ─── U10 restart recovery ──────────────────────────────────────────────────────

def test_u10_overdue_pending_after_restart_processed_once(env):
    async def go():
        await inbound(env, "are you open saturday")
        env.clock.advance(600)                          # process was down; in-memory queue lost
        fresh = debounce.Debouncer(clock=env.clock, process=pipeline.process_thread)
        assert await fresh.merge_db() == 1
        started = await fresh.run_due()
        await asyncio.gather(*fresh.running.values())
        assert await fresh.merge_db() == 0
        return started
    assert run(go()) == [PHONE]
    assert len(env.db.outbound(PHONE)) == 1 and len(env.agent.calls) == 1


def test_claim_is_exclusive(env):
    async def go():
        await inbound(env, "hello")
        env.clock.advance(20)
        return await asyncio.gather(pipeline.process_thread(PHONE), pipeline.process_thread(PHONE))
    outs = run(go())
    assert sorted(outs) == ["not_pending", "replied"]
    assert len(env.db.outbound(PHONE)) == 1


# ─── U11 stuck 'sending' ───────────────────────────────────────────────────────

def test_u11_stuck_sending_marked_failed_not_resent(env):
    env.db.rows("leads").append({"id": "L1", "phone": PHONE, "metadata": {}, "updated_at": T0.isoformat()})
    env.db.rows("sms_conversations").append({"id": "R1", "phone_number": PHONE, "lead_id": "L1", "direction": "outbound",
                                             "role": "assistant", "message": "x", "status": "sending",
                                             "created_at": (T0 - timedelta(minutes=5)).isoformat()})
    env.db.rows("sms_conversations").append({"id": "R2", "phone_number": PHONE, "direction": "outbound",
                                             "role": "assistant", "message": "y", "status": "sending",
                                             "created_at": (T0 - timedelta(seconds=30)).isoformat()})
    # periodic sweep (every debounce poll): only rows older than 2 min (a live send may be in flight)
    assert run(pipeline.sweep_stuck_sending(min_age_s=pipeline.STUCK_SENDING_SECONDS)) == 1
    rows = {r["id"]: r for r in env.db.rows("sms_conversations")}
    assert rows["R1"]["status"] == "failed" and rows["R2"]["status"] == "sending"
    assert env.db.thread(PHONE)["needs_staff"] and env.db.rows("leads")[0]["metadata"]["sms_needs_staff"]
    assert env.twilio_http == []


def test_at_most_once_thread_updated_before_twilio(env, monkeypatch):
    seen = {}

    async def boom(to, body):
        th = env.db.thread(PHONE)
        seen["pending_at_send"] = th["pending_reply_at"]
        seen["row_status"] = env.db.outbound(PHONE)[-1]["status"]
        raise RuntimeError("crash while sending")
    monkeypatch.setattr(twilio_service, "twilio_send_sms", boom)

    async def go():
        await inbound(env, "hello")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    assert seen == {"pending_at_send": None, "row_status": "sending"}
    assert env.db.outbound(PHONE)[-1]["status"] == "failed"


# ─── U14 / U15 / U16 / U17 gates ───────────────────────────────────────────────

def test_u14_disabled_stores_only(env, monkeypatch):
    monkeypatch.setattr(cfg, "SMS_AGENT_ENABLED", False)

    async def go():
        await inbound(env, "HELP")
        await settle()
        await inbound(env, "can I book")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "disabled"
    assert env.db.outbound(PHONE) == [] and not env.agent.calls
    th = env.db.thread(PHONE)
    assert th["held_reason"] == "disabled" and th["pending_reply_at"] is None


def test_u15_no_key_holds_and_flags(env, monkeypatch):
    monkeypatch.setattr(pipeline, "_get_llm", lambda: None)

    async def go():
        await inbound(env, "can I book")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "no_key"
    th = env.db.thread(PHONE)
    assert th["needs_staff_reason"] == "AI off" and th["held_reason"] == "no_key"
    assert env.db.outbound(PHONE) == [] and not env.agent.calls


def test_u15_real_get_llm_without_key_is_none(monkeypatch):
    monkeypatch.setattr(cfg, "OPENAI_API_KEY", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert pipeline._get_llm() is None


def test_u16_record_mode_zero_http(env):
    async def go():
        await inbound(env, "hello")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    out = env.db.outbound(PHONE)
    assert out[0]["status"] == "recorded" and out[0]["twilio_sid"].startswith("REC-")
    assert env.twilio_http == []
    assert twilio_service.SMS_RECORD_CTX.get() is False


def test_u16_live_send_unchanged_without_ctx(monkeypatch):
    """Normal (voice/booking) sends still go through HTTP: ctx default off."""
    import httpx
    sent = []

    def handler(req):
        sent.append(req)
        return httpx.Response(201, json={"sid": "SMabc"})
    cls = httpx.AsyncClient
    while cls.__name__ == "_Blocked":
        cls = cls.__bases__[0]
    client = cls(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(twilio_service, "get_client", lambda name="generic": client)
    monkeypatch.setattr(twilio_service, "TWILIO_ACCOUNT_SID", "AC1")
    monkeypatch.setattr(twilio_service, "TWILIO_AUTH_TOKEN", "tok")
    monkeypatch.setattr(twilio_service, "TWILIO_FROM_NUMBER", OURS)
    assert run(twilio_service.twilio_send_sms(PHONE, "hi")) == (True, "SMabc", None)
    assert len(sent) == 1

    async def recorded():
        tok = twilio_service.SMS_RECORD_CTX.set(True)
        try:
            return await twilio_service.twilio_send_sms(PHONE, "hi")
        finally:
            twilio_service.SMS_RECORD_CTX.reset(tok)
    ok, sid, err = run(recorded())
    assert ok and sid.startswith("REC-") and err is None and len(sent) == 1


def test_u16_live_mode_sends_via_twilio(env, monkeypatch):
    monkeypatch.setattr(cfg, "SMS_SEND_MODE", "live")
    calls = []

    async def fake(to, body):
        calls.append(to)
        return True, "SMlive", None
    monkeypatch.setattr(twilio_service, "twilio_send_sms", fake)

    async def go():
        await inbound(env, "hello")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"
    assert calls == [PHONE] and env.db.outbound(PHONE)[0]["status"] == "sent"


def test_u17_ninth_text_in_two_minutes(env):
    async def go():
        for i in range(9):
            await inbound(env, f"spam message number {i} with enough words to be a real text")
            env.clock.advance(5)
        env.clock.advance(15)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "rate_limited"
    th = env.db.thread(PHONE)
    assert th["needs_staff"] and "too many texts" in th["needs_staff_reason"]
    assert not env.agent.calls and env.db.outbound(PHONE) == []


def test_u17_eight_texts_ok(env):
    async def go():
        for i in range(8):
            await inbound(env, f"msg {i}")
            env.clock.advance(5)
        env.clock.advance(60)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "replied"


# ─── U18 unknown sender back-link ──────────────────────────────────────────────

def test_u18_unknown_sender_messages_backlinked(env):
    async def go():
        await inbound(env, "hi I want PT")
        await inbound(env, "in Dana Point")
        assert all(r["lead_id"] is None for r in env.db.inbound(PHONE))
        n = await db_sms.link_phone_to_lead(PHONE, "LNEW")
        await sms_threads.set_lead(PHONE, "LNEW")
        return n
    assert run(go()) == 2
    assert {r["lead_id"] for r in env.db.inbound(PHONE)} == {"LNEW"}
    assert env.db.thread(PHONE)["lead_id"] == "LNEW"


def test_known_lead_linked_on_store(env):
    env.db.rows("leads").append({"id": "L7", "phone": "7145550123", "metadata": {}, "updated_at": T0.isoformat()})
    run(inbound(env, "yes"))
    assert env.db.inbound(PHONE)[0]["lead_id"] == "L7" and env.db.thread(PHONE)["lead_id"] == "L7"


# ─── U19 before migration 011 ──────────────────────────────────────────────────

def test_u19_before_011_stores_only(env):
    env.db.missing_cols["sms_conversations"] = {"status", "meta"}
    env.db.missing_tables.add("sms_threads")

    async def go():
        assert await inbound(env, "hello", media=1) == "stored"
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "no_thread"
    row = env.db.inbound(PHONE)[0]
    assert "status" not in row or row["status"] == "sent"
    assert row["message"] == "hello" and not env.agent.calls


# ─── U13 at night (pipeline level; unit DST checks in test_sms_quiet_hours.py) ───

def test_u13_night_chest_pain_911_no_agent(env):
    env.clock.t = datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc)      # 23:00 PT
    async def go():
        await inbound(env, "I have bad chest pain right now")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "emergency"
    out = env.db.outbound(PHONE)
    assert [m["message"] for m in out] == [quiet_hours.EMERGENCY_REPLY] and not env.agent.calls
    assert env.db.thread(PHONE)["needs_staff"]


def test_u12_night_text_held_until_8am(env):
    env.clock.t = datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc)      # 23:00 PT Dec 9
    async def go():
        await inbound(env, "can I book tomorrow")
        env.clock.advance(20)
        o1 = await pipeline.process_thread(PHONE)
        env.clock.t = datetime(2026, 12, 10, 15, 59, tzinfo=timezone.utc)   # 07:59 PT
        o2 = await pipeline.process_thread(PHONE)
        env.clock.t = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)    # 08:00 PT
        o3 = await pipeline.process_thread(PHONE)
        return o1, o2, o3
    assert run(go()) == ("deferred", "not_due", "replied")
    assert len(env.db.outbound(PHONE)) == 1 and env.db.outbound(PHONE)[0]["status"] == "recorded"


# ─── U22 agent raises ──────────────────────────────────────────────────────────

def test_u22_agent_raises_fallback_once_per_day(env):
    def boom(phone, msgs):
        raise RuntimeError("model down")
    env.agent.behavior = boom

    async def go():
        outs = []
        for _ in range(2):
            await inbound(env, "hello?")
            env.clock.advance(20)
            outs.append(await pipeline.process_thread(PHONE))
        env.clock.advance(25 * 3600)
        await inbound(env, "anyone?")
        env.clock.advance(20)
        outs.append(await pipeline.process_thread(PHONE))
        return outs
    assert run(go()) == ["fallback", "fallback_suppressed", "fallback"]
    out = env.db.outbound(PHONE)
    assert [m["message"] for m in out] == [pipeline.FALLBACK_TEXT] * 2
    assert env.db.thread(PHONE)["needs_staff"]


def test_no_reply_result_sends_nothing(env):
    env.agent.behavior = lambda p, m: agent_result(None, no_reply=True)

    async def go():
        await inbound(env, "ok thanks 👍")
        env.clock.advance(20)
        return await pipeline.process_thread(PHONE)
    assert run(go()) == "no_reply"
    assert env.db.outbound(PHONE) == [] and env.db.thread(PHONE)["pending_reply_at"] is None


def test_wrong_account_or_number_ignored(env):
    async def go():
        a = await pipeline.handle_inbound({**form("hi"), "AccountSid": "ACother"}, "r", now=env.clock())
        b = await pipeline.handle_inbound(form("hi", to="+19995550000"), "r", now=env.clock())
        return a, b
    assert run(go()) == ("wrong_account", "wrong_number")
    assert env.db.rows("sms_conversations") == []


# ─── U23 logs ──────────────────────────────────────────────────────────────────

def test_u23_logs_have_no_full_phone_or_body(env, caplog):
    caplog.set_level(logging.INFO)
    secret = "my knee surgery was on March 3"

    async def go():
        await inbound(env, secret)
        await inbound(env, "STOP")
        await settle()
        await inbound(env, "START")
        await settle()
        await inbound(env, "again " + secret)
        env.clock.advance(20)
        await pipeline.process_thread(PHONE)
        await pipeline.sweep_stuck_sending()
    run(go())
    text = caplog.text
    assert caplog.records, "expected log lines"
    assert PHONE not in text and "7145550123" not in text and secret not in text
    assert "***0123" in text
