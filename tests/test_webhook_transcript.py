"""/vapi-webhook saves the full call transcript (+ times) — and nothing else about the webhook changes. No network."""

import asyncio

import pytest

from app.api import leads as leads_api
from tests.test_call_outcome import NEW, _eoc, _Req, _setup

STARTED, ENDED = "2026-12-01T17:00:00.000Z", "2026-12-01T17:02:00.000Z"
MESSAGES = [
    {"role": "system", "message": "prompt", "secondsFromStart": 0},
    {"role": "bot", "message": "Hi, this is Elliot.", "secondsFromStart": 0.5},
    {"role": "user", "message": "Hi.", "secondsFromStart": 2},
]
SAVED = [{"role": "agent", "text": "Hi, this is Elliot.", "t": 0.5}, {"role": "patient", "text": "Hi.", "t": 2.0}]


@pytest.fixture(autouse=True)
def _no_flush(monkeypatch):
    async def noop(*a, **kw):
        return None
    monkeypatch.setattr(leads_api, "flush_pending_for_call", noop)


def _with_transcript(body):
    body["message"].update({"startedAt": STARTED, "endedAt": ENDED})
    body["message"].setdefault("artifact", {})["messages"] = MESSAGES
    return body


def _run(body):
    return asyncio.run(leads_api.vapi_webhook(_Req(body)))


# ─── T5: outbound -> _insert_call_log kwargs ────────────────────────────────

def test_t5_outbound_fallback_branch_passes_transcript(monkeypatch):
    writes = _setup(monkeypatch, dict(NEW))
    resp = _run(_with_transcript(_eoc("customer-ended-call")))
    assert resp.body == b'{"ok":true}'
    log = writes[-1]["call_log"]
    assert log["transcript"] == SAVED
    assert (log["started_at"], log["ended_at"], log["duration_seconds"]) == (STARTED, ENDED, 120)


def test_t5_outbound_already_updated_branch_passes_transcript(monkeypatch):
    writes = _setup(monkeypatch, dict(NEW, queue_status="complete", lead_outcome="booked"))
    _run(_with_transcript(_eoc("customer-ended-call")))
    assert len(writes) == 1 and writes[0]["call_log"]["transcript"] == SAVED


def test_t5_no_transcript_means_none_kwargs_and_same_lead_update(monkeypatch):
    """No artifact (no-answer): kwargs are None (so the row payload is unchanged) and the lead update is
    exactly what it was before transcripts existed."""
    w_plain = _setup(monkeypatch, dict(NEW))
    _run(_eoc("customer-did-not-answer"))
    log = w_plain[-1]["call_log"]
    assert log["transcript"] is None and log["started_at"] is None and log["ended_at"] is None

    w_full = _setup(monkeypatch, dict(NEW))
    _run(_with_transcript(_eoc("customer-did-not-answer")))
    strip = lambda d: {k: v for k, v in d.items() if k not in ("last_called_at", "updated_at")}
    assert strip(w_plain[0]["plain"]) == strip(w_full[0]["plain"])


def test_t5_extractor_crash_never_breaks_webhook(monkeypatch):
    writes = _setup(monkeypatch, dict(NEW))

    def boom(_):
        raise RuntimeError("bad")
    monkeypatch.setattr(leads_api, "extract_transcript", boom)
    resp = _run(_with_transcript(_eoc("customer-ended-call")))
    assert resp.body == b'{"ok":true}'
    assert writes[-1]["call_log"]["transcript"] is None and writes[0]["plain"]["queue_status"] == "manual_follow_up"


# ─── T6: inbound -> inbound_calls payload ───────────────────────────────────

def _inbound(monkeypatch, existing=None):
    payloads = []

    async def fake_fetch(call_id):
        return existing

    async def fake_upsert(rid, payload):
        payloads.append(payload)
        return {"id": "R1"}, None
    monkeypatch.setattr(leads_api, "supabase_fetch_inbound_call_by_call_id", fake_fetch)
    monkeypatch.setattr(leads_api, "_upsert_inbound_calls_row", fake_upsert)
    body = _eoc("customer-ended-call", summary="Caller asked about hours.")
    body["message"]["call"]["type"] = "inboundPhoneCall"
    return body, payloads


def test_t6_inbound_payload_has_transcript(monkeypatch):
    body, payloads = _inbound(monkeypatch)
    resp = _run(_with_transcript(body))
    assert resp.body == b'{"ok":true,"direction":"inbound"}'
    assert payloads[0]["transcript"] == SAVED and payloads[0]["duration_seconds"] == 120


def test_t6_inbound_without_transcript_payload_unchanged(monkeypatch):
    body, payloads = _inbound(monkeypatch, existing={"crm_status": "complete"})
    _run(body)
    assert "transcript" not in payloads[0]
    assert set(payloads[0]) == {"call_id", "crm_status", "notes", "updated_at"}
    assert payloads[0]["crm_status"] == "complete"


# ─── NUL chars (Postgres jsonb 22P05) never reach the DB ──────────────────────

def _nul(body):
    body["message"]["artifact"] = {"messages": [{"role": "user", "message": "D\x00OB\x00", "secondsFromStart": 1}]}
    return body


def test_nul_stripped_outbound(monkeypatch):
    writes = _setup(monkeypatch, dict(NEW))
    assert _run(_nul(_eoc("customer-ended-call"))).body == b'{"ok":true}'
    assert writes[-1]["call_log"]["transcript"] == [{"role": "patient", "text": "DOB", "t": 1.0}]


def test_nul_stripped_inbound(monkeypatch):
    body, payloads = _inbound(monkeypatch)
    assert _run(_nul(body)).body == b'{"ok":true,"direction":"inbound"}'
    assert payloads[0]["transcript"] == [{"role": "patient", "text": "DOB", "t": 1.0}]
