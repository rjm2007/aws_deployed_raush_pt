"""/vapi-webhook end-of-call: a picked-but-never-confirmed slot (v2 CONFIRM FIRST) and connected calls
that end without a tool update must never leave the lead in_progress (no re-dial). No network."""
import asyncio
import time

import pytest

from app.api import booking_v2
from app.api import leads as leads_api
from tests.test_call_outcome import NEW, _eoc, _Req, _setup, _so

LEAD = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _clean_pending():
    booking_v2._PENDING_CONFIRMS.clear()
    booking_v2._PENDING_LABELS.clear()
    yield
    booking_v2._PENDING_CONFIRMS.clear()
    booking_v2._PENDING_LABELS.clear()


def _pend(lead=LEAD, pid=3708, date_s="2026-12-02", start_min=9 * 60, name="Dr Test", age=0.0):
    k = (lead, pid, date_s, start_min)
    booking_v2._PENDING_CONFIRMS[k] = time.monotonic() - age
    if name:
        booking_v2._PENDING_LABELS[k] = name
    return k


def _run(body):
    return asyncio.run(leads_api.vapi_webhook(_Req(body)))


def _eoc_lead(ended, lead=LEAD, **kw):
    b = _eoc(ended, **kw)
    b["message"]["call"]["assistantOverrides"]["variableValues"]["lead_id"] = lead
    return b


# ── helper ──

def test_pending_none():
    assert booking_v2.pending_confirm_for(LEAD) is None
    assert booking_v2.pending_confirm_for(None) is None


def test_pending_found_and_not_consumed():
    k = _pend()
    p = booking_v2.pending_confirm_for(LEAD.upper())
    assert p == {"clinician_id": 3708, "clinician": "Dr Test", "date": "2026-12-02", "time": "9:00 AM", "start_min": 540}
    assert k in booking_v2._PENDING_CONFIRMS  # read-only
    assert booking_v2.pending_confirm_for(LEAD)  # still there


def test_pending_latest_wins_and_expired_ignored():
    _pend(start_min=9 * 60, age=30)
    _pend(start_min=10 * 60, name="Dr Late", age=1)
    assert booking_v2.pending_confirm_for(LEAD)["clinician"] == "Dr Late"
    booking_v2._PENDING_CONFIRMS.clear()
    _pend(age=booking_v2.CONFIRM_TTL_SECONDS + 5)
    assert booking_v2.pending_confirm_for(LEAD) is None


def test_pending_other_lead_ignored_and_missing_label():
    _pend(lead="99999999-2222-3333-4444-555555555555")
    assert booking_v2.pending_confirm_for(LEAD) is None
    _pend(name=None)
    assert booking_v2.pending_confirm_for(LEAD)["clinician"] == "clinician 3708"


# ── webhook ──

@pytest.mark.parametrize("ended", ["customer-ended-call", "exceeded-max-duration", "pipeline-error-openai-llm-failed",
                                   "silence-timed-out", "customer-did-not-answer"])
def test_webhook_pending_confirm_goes_manual(monkeypatch, ended):
    _pend()
    writes = _setup(monkeypatch, dict(NEW, id=LEAD))
    _run(_eoc_lead(ended))
    w = writes[0]["plain"]
    assert w["queue_status"] == "manual_follow_up" and w["lead_outcome"] == "manual"
    assert "picked Dr Test 2026-12-02 9:00 AM, never confirmed" in w["notes"]
    assert writes[1]["call_log"]["outcome"] == "manual"


@pytest.mark.parametrize("ended", ["exceeded-max-duration", "assistant-said-end-call-phrase",
                                   "pipeline-error-openai-llm-failed", "phone-call-provider-closed-websocket",
                                   "assistant-forwarded-call", "customer-ended-call", "assistant-ended-call"])
def test_webhook_connected_call_never_stays_in_progress(monkeypatch, ended):
    writes = _setup(monkeypatch, dict(NEW, id=LEAD))
    _run(_eoc_lead(ended))
    w = writes[0]["plain"]
    assert w["queue_status"] == "manual_follow_up" and w["lead_outcome"] == "manual"
    assert "never confirmed" not in w["notes"]


@pytest.mark.parametrize("ended", ["customer-did-not-answer", "customer-busy", "silence-timed-out", "voicemail",
                                   "twilio-failed-to-connect-call"])
def test_webhook_not_reached_still_retries(monkeypatch, ended):
    writes = _setup(monkeypatch, dict(NEW, id=LEAD))
    _run(_eoc_lead(ended))
    w = writes[0]["plain"]
    assert w["queue_status"] == "in_progress" and w["lead_outcome"] == "no_answer" and w["call_attempts"] == 1


def test_webhook_not_reached_third_attempt_manual(monkeypatch):
    writes = _setup(monkeypatch, dict(NEW, id=LEAD, call_attempts=2))
    _run(_eoc_lead("customer-did-not-answer"))
    assert writes[0]["plain"]["queue_status"] == "manual_follow_up"


@pytest.mark.parametrize("row", [
    {"queue_status": "complete", "lead_outcome": "booked"},
    {"queue_status": "in_progress", "lead_outcome": "booked"},
    {"queue_status": "manual_follow_up", "lead_outcome": "manual"},
])
def test_webhook_pending_never_downgrades_or_touches_updated_lead(monkeypatch, row):
    _pend()
    writes = _setup(monkeypatch, dict(row, id=LEAD, notes="n"))
    _run(_eoc_lead("exceeded-max-duration"))
    assert len(writes) == 1 and "call_log" in writes[0]


def test_webhook_structured_output_dnc_still_wins_over_pending(monkeypatch):
    _pend()
    writes = _setup(monkeypatch, dict(NEW, id=LEAD))
    _run(_eoc_lead("customer-ended-call", so=_so("do_not_call", dnc=True)))
    w = writes[0]["meta"]
    assert w["queue_status"] == "not_interested" and writes[0]["metadata"]["do_not_call"] is True
    assert "never confirmed" in w["notes"]
