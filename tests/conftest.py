import os
import sys

import httpx
import pytest

# Run from the backend root: `pytest tests/` — make `app` importable and keep logs/ local.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)


async def _no_network(request: httpx.Request) -> httpx.Response:
    raise RuntimeError(f"real network call blocked in tests: {request.method} {request.url.host}")


@pytest.fixture(autouse=True)
def _block_real_http(monkeypatch):
    """Safety net: any httpx.AsyncClient a test forgot to fake fails instead of calling Tebra / Supabase / Twilio.
    Tests that want HTTP (tests/test_hot_path_calls.py) install their own MockTransport on top."""
    real = httpx.AsyncClient

    class _Blocked(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(_no_network)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _Blocked)
    from app.core import http as core_http
    core_http.reset_clients_for_tests()
    yield
    core_http.reset_clients_for_tests()


@pytest.fixture(autouse=True)
def _no_real_safety_classifier(monkeypatch):
    """The SMS self-harm classifier (app/sms_agent/safety.py) would use the real OpenAI key from .env: off in tests
    (regex-only fallback). Tests that need it pass a FakeLLM to safety.decide or patch safety._classifier_llm."""
    monkeypatch.setenv("SMS_SAFETY_CLASSIFIER", "0")
    # intent round: the yes / no classifier (app/sms_agent/intent.py) is off too (fast path + vetoes only).
    # Tests that need it pass intent_llm to run_agent / intent.decide or set intent.CURRENT.
    monkeypatch.setenv("SMS_INTENT_CLASSIFIER", "0")


class FakeIntentLLM:
    """A stand-in for the yes / no classifier (app/sms_agent/intent.py). `answer` = intent string, or a function
    (patient texts joined) -> intent string / (intent, confidence). fail=True -> raises (classifier down)."""

    def __init__(self, answer="confirm", confidence=0.95, fail=False):
        self.answer, self.confidence, self.fail, self.calls = answer, confidence, fail, []

    async def chat(self, *, model, messages, tools, timeout):
        import asyncio as _a
        import json as _j
        user = messages[-1]["content"]
        self.calls.append(user)
        if self.fail:
            raise _a.TimeoutError()
        texts = user.split("PATIENT'S NEW TEXTS:\n", 1)[-1]
        ans = self.answer(texts) if callable(self.answer) else self.answer
        it, conf = ans if isinstance(ans, tuple) else (ans, self.confidence)
        return {"content": _j.dumps({"intent": it, "confidence": conf}), "tool_calls": [],
                "usage": {"prompt": 300, "completion": 12, "cached": 0}}


@pytest.fixture
def intent_model(monkeypatch):
    """intent_model("confirm") / intent_model(fn) -> installs a fake yes / no classifier for run_agent / sandbox."""
    def install(answer="confirm", confidence=0.95, fail=False):
        from app.sms_agent import intent
        fake = FakeIntentLLM(answer, confidence, fail)
        monkeypatch.setattr(intent, "_classifier_llm", lambda: fake)
        return fake
    return install


@pytest.fixture
def intent_says():
    """intent_says(texts, last_ours, "confirm", 0.95) -> sets the current run's classifier decision (pure tests)."""
    from app.sms_agent import intent
    toks = []

    def setit(texts, last_ours, it="confirm", conf=0.95):
        toks.append(intent.CURRENT.set(intent.Intent(it, conf, "model", key=intent._key(texts, last_ours))))
    yield setit
    for t in reversed(toks):
        intent.CURRENT.reset(t)


@pytest.fixture
def yes_routed(intent_says):
    """yes_routed(text, read_back): intent round check of a 'should be a yes' text. An exact one-token yes / 'Liked'
    tapback is a yes in code (fast path); any other text is NOT a yes without the classifier (fail safe) and IS one
    once the classifier says confirm (>= 0.8). Real wording semantics are tested with the real model (breaker *_llm)."""
    from app.sms_agent import intent
    from app.sms_agent import turn_checks as tc

    def check(t, rb):
        if intent.decided([t], rb) is None:
            assert not tc.affirmation(t, rb), f"{t!r}: a yes without the classifier"
            intent_says([t], rb, "confirm", 0.9)
        assert tc.affirmation(t, rb), f"{t!r} not a yes"
    return check
