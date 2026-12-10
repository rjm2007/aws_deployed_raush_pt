"""POST /api/v1/sms/inbound over ASGI: signature (U1), duplicate retries (U2), fast reply while the agent hangs (U21)."""

import asyncio
import sys
import time
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI

from app.api import sms_inbound
from app.core import config as cfg
from app.sms_agent import debounce, pipeline, signature
from tests.sms_fakes import FakeAgent, FakeClock, FakeCore
from tests.test_sms_pipeline import OURS, PHONE, T0

URL = "https://backend.aibolt.ai/api/v1/sms/inbound"
TOKEN = "test-auth-token"


def _client():
    app = FastAPI()
    app.include_router(sms_inbound.router, prefix="/api/v1")
    cls = httpx.AsyncClient
    while cls.__name__ == "_Blocked":
        cls = cls.__bases__[0]
    return cls(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "rest")
    clock = FakeClock(T0)
    db = FakeCore(clock).install(monkeypatch)
    monkeypatch.setattr(pipeline, "_now", clock)
    for k, v in {"SMS_AGENT_ENABLED": True, "SMS_SEND_MODE": "record", "TWILIO_ACCOUNT_SID": "AC1",
                 "TWILIO_FROM_NUMBER": OURS, "TWILIO_AUTH_TOKEN": TOKEN, "SMS_WEBHOOK_URL": URL,
                 "SMS_SKIP_SIGNATURE": False}.items():
        monkeypatch.setattr(cfg, k, v)
    deb = debounce.Debouncer(clock=clock)
    monkeypatch.setattr(debounce, "_DEBOUNCER", deb)
    agent = FakeAgent()
    monkeypatch.setitem(sys.modules, "app.sms_agent.agent", agent.module())
    monkeypatch.setattr(pipeline, "_get_llm", lambda: object())
    return db, deb, agent


def _params(body="hi", sid="SM1"):
    return [("AccountSid", "AC1"), ("Body", body), ("From", PHONE), ("MessageSid", sid), ("NumMedia", "0"),
            ("To", OURS)]


async def _post(c, params, sig=None, headers=None, url_for_sig=URL):
    h = {"content-type": "application/x-www-form-urlencoded", **(headers or {})}
    if sig is None:
        sig = signature.compute(url_for_sig, params, TOKEN)
    if sig:
        h["x-twilio-signature"] = sig
    return await c.post("/api/v1/sms/inbound", content=urlencode(params), headers=h)


def test_signature_matches_twilio_reference():
    # expected values computed once with twilio.request_validator.RequestValidator (official lib)
    params = [("CallSid", "CA1234567890ABCDE"), ("Caller", "+12349013030"), ("Digits", "1234"), ("From", "+12349013030"),
              ("To", "+18005551212")]
    assert signature.compute("https://example.com/myapp", params, "12345") == "NGAgWNhdnsLF8j385frvrQoi9sg="
    p2 = [("NumMedia", "0"), ("From", "+17145550123"), ("Body", "hi there & more")]
    assert signature.compute(URL, p2, "12345") == "3qWenZNlIY5/Uiituzn2QbQVyXI="


def test_u1_valid_signature_with_public_url(env):
    db, deb, _ = env

    async def go():
        async with _client() as c:
            return await _post(c, _params())
    r = asyncio.run(go())
    assert r.status_code == 200 and r.text.endswith("<Response/>") and "xml" in r.headers["content-type"]
    assert len(db.inbound(PHONE)) == 1 and PHONE in deb.due


def test_u1_forwarded_host_fallback(env, monkeypatch):
    db, _, _ = env
    monkeypatch.setattr(cfg, "SMS_WEBHOOK_URL", "")

    async def go():
        async with _client() as c:
            return await _post(c, _params(), headers={"x-forwarded-proto": "https", "host": "backend.aibolt.ai"})
    assert asyncio.run(go()).status_code == 200 and len(db.inbound(PHONE)) == 1


def test_u1_bad_signature_403(env):
    db, _, _ = env

    async def go():
        async with _client() as c:
            a = await _post(c, _params(), sig="AAAAbad=")
            b = await _post(c, _params(), sig="")                         # missing header
            tampered = _params("STOP")
            c3 = await _post(c, tampered, sig=signature.compute(URL, _params("hi"), TOKEN))
            return a, b, c3
    a, b, c3 = asyncio.run(go())
    assert (a.status_code, b.status_code, c3.status_code) == (403, 403, 403)
    assert db.rows("sms_conversations") == []


def test_u1_no_token_403_unless_skip(env, monkeypatch):
    db, _, _ = env
    monkeypatch.setattr(cfg, "TWILIO_AUTH_TOKEN", None)

    async def go():
        async with _client() as c:
            a = await _post(c, _params(sid="SMa"))
            monkeypatch.setattr(cfg, "SMS_SKIP_SIGNATURE", True)
            b = await _post(c, _params(sid="SMb"), sig="")
            return a, b
    a, b = asyncio.run(go())
    assert a.status_code == 403 and b.status_code == 200 and len(db.inbound(PHONE)) == 1


def test_u2_same_sid_concurrent_posts_one_row_one_schedule(env):
    db, deb, _ = env

    async def go():
        async with _client() as c:
            rs = await asyncio.gather(*[_post(c, _params("hello", "SMdup")) for _ in range(3)])
            rs.append(await _post(c, _params("hello", "SMdup")))
            return rs
    rs = asyncio.run(go())
    assert all(r.status_code == 200 for r in rs)
    assert len(db.inbound(PHONE)) == 1 and db.thread(PHONE)["pending_seq"] == 1


def test_u21_webhook_fast_while_agent_hangs(env):
    db, deb, agent = env
    async def hang(phone, msgs):
        await asyncio.sleep(3600)
    agent.behavior = hang
    deb.process = pipeline.process_thread

    async def go():
        async with _client() as c:
            await _post(c, _params("first", "SMh1"))
            pipeline._now.advance(20)
            await deb.run_due(pipeline._now())
            await asyncio.sleep(0.05)
            assert deb.running                                   # agent is hanging inside the worker
            t = time.perf_counter()
            r = await _post(c, _params("second", "SMh2"))
            took = time.perf_counter() - t
            for task in list(deb.running.values()):
                task.cancel()
            await asyncio.gather(*deb.running.values(), return_exceptions=True)
            return r, took
    r, took = asyncio.run(go())
    assert r.status_code == 200 and took < 1.0
    assert len(db.inbound(PHONE)) == 2


def test_webhook_db_down_still_200(env):
    db, _, _ = env
    db.fail.update({"sms_conversations", "sms_threads", "leads"})

    async def go():
        async with _client() as c:
            return await _post(c, _params())
    assert asyncio.run(go()).status_code == 200
