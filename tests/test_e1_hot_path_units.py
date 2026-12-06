"""E1 units: keyed locks are pruned (bug 9), every GetAppointments goes through the throttle (bug 4),
PII-safe log helpers (bug 6), shared HTTP clients. No network."""
import asyncio

import httpx
import pytest

from app.core import http as core_http
from app.services import tebra_service, twilio_service
from app.utils.keyed_lock import KeyedLocks
from app.utils.log_safe import body_shape, mask_phone, safe_args

_REAL_CLIENT = httpx.AsyncClient     # captured at import, before conftest's network block is installed


# ─── bug 9: keyed locks ──────────────────────────────────────────────────────

def test_keyed_lock_serializes_and_prunes():
    locks = KeyedLocks()
    order = []

    async def worker(n):
        async with locks.hold("k"):
            order.append(("in", n))
            await asyncio.sleep(0.01)
            order.append(("out", n))

    async def go():
        await asyncio.gather(worker(1), worker(2), worker(3))
        return len(locks)

    left = asyncio.run(go())
    assert left == 0 and "k" not in locks                          # nothing kept after the last holder
    for i in range(0, 6, 2):                                       # never two holders at once
        assert order[i][0] == "in" and order[i + 1] == ("out", order[i][1])


def test_keyed_lock_pruned_after_exception():
    locks = KeyedLocks()

    async def go():
        with pytest.raises(ValueError):
            async with locks.hold(("lead", 1)):
                raise ValueError("boom")
        return len(locks)

    assert asyncio.run(go()) == 0


# ─── bug 4: GetAppointments throttle ─────────────────────────────────────────

class _Resp:
    status_code = 200
    text = "<IsError>false</IsError>"


@pytest.mark.parametrize("call", [
    lambda: tebra_service.call_tebra_get_appointments("2026-11-18", "Dana Point"),
    lambda: tebra_service.call_tebra_get_appointments_by_patient("Test Patient", "2026-11-01", "2026-11-30"),
    lambda: tebra_service.call_tebra_get_appointments_by_patient_id("5001", "2026-11-01", "2026-11-30"),
    lambda: tebra_service.call_tebra_get_practice_appointments("2026-11-17", "2026-11-19"),
])
def test_every_get_appointments_goes_through_the_throttle(monkeypatch, call):
    seen = []

    async def throttled(soap_body, rid, timeout=60.0):
        seen.append("GetAppointments" in soap_body)
        return _Resp()

    monkeypatch.setattr(tebra_service, "_post_get_appointments_throttled", throttled)
    asyncio.run(call())
    assert seen == [True]


def _throttle_world(monkeypatch, handler, gap):
    class _Mock(_REAL_CLIENT):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _Mock)
    core_http.reset_clients_for_tests()
    monkeypatch.setattr(tebra_service, "_GET_APPTS_MIN_GAP", gap)
    monkeypatch.setattr(tebra_service, "_GET_APPTS_LAST", 0.0)
    monkeypatch.setattr(tebra_service, "_GET_APPTS_LOCK", asyncio.Lock())


def _three_calls():
    async def go():
        await asyncio.gather(*(tebra_service.call_tebra_get_appointments_by_patient_id(str(i), "2026-11-01", "2026-11-02")
                               for i in (1, 2, 3)))
        await core_http.close_clients()
    asyncio.run(go())


def test_throttle_starts_are_spaced_and_a_slow_call_does_not_block_the_next(monkeypatch):
    """Scaled 1/10: gap 1.1 s -> 0.11 s, a 3 s Tebra answer -> 0.3 s."""
    assert tebra_service._GET_APPTS_MIN_GAP == 1.1          # the real rule
    gap, slow = 0.11, 0.3
    starts = []

    async def handler(req):
        starts.append(asyncio.get_running_loop().time())
        if len(starts) == 1:
            await asyncio.sleep(slow)                        # first call is slow
        return httpx.Response(200, text="<IsError>false</IsError>")

    _throttle_world(monkeypatch, handler, gap)
    _three_calls()
    assert len(starts) == 3
    deltas = [b - a for a, b in zip(starts, starts[1:])]
    assert all(d >= gap - 0.005 for d in deltas), deltas     # starts >= 1.1 s apart
    assert deltas[0] < gap + 0.08, deltas                    # not pushed back by the slow (3 s) first call


def test_throttle_429_retry_reserves_a_new_slot(monkeypatch):
    gap = 0.05
    monkeypatch.setattr(tebra_service, "_GET_APPTS_429_WAIT", 0.2)
    seen = []

    async def handler(req):
        seen.append(asyncio.get_running_loop().time())
        return httpx.Response(429 if len(seen) == 1 else 200, text="<IsError>false</IsError>")

    _throttle_world(monkeypatch, handler, gap)

    async def go():
        r = await tebra_service._post_get_appointments_throttled("<GetAppointments/>", "t")
        await core_http.close_clients()
        return r

    r = asyncio.run(go())
    assert r.status_code == 200 and len(seen) == 2 and seen[1] - seen[0] >= 0.195


# ─── shared clients ──────────────────────────────────────────────────────────

def test_shared_client_reused_per_loop_and_closed():
    async def go():
        a, b = core_http.get_client("tebra"), core_http.get_client("tebra")
        other = core_http.get_client("supabase")
        unknown = core_http.get_client("nope")
        assert a is b and a is not other and unknown is core_http.get_client("generic")
        await core_http.close_clients()
        assert a.is_closed
        return a

    first = asyncio.run(go())
    second = asyncio.run(go())        # a new loop gets a new client
    assert first is not second


# ─── bug 6: log helpers ──────────────────────────────────────────────────────

def test_log_helpers_hide_pii():
    assert mask_phone("+1 (714) 555-0123") == "***0123" and mask_phone(None) == "-"
    out = safe_args({"name": "Jane Doe", "phone": "+17145550123", "clinician_name": "Clay Simons", "date": "2026-11-18"})
    assert out == {"name": "<8 chars>", "phone": "***0123", "clinician_name": "Clay Simons", "date": "2026-11-18"}
    shape = body_shape({"message": {"type": "tool-calls", "call": {"id": "c1", "customer": {"number": "+17145550123"}},
                                    "toolCalls": [{"id": "t"}]}})
    assert "0123" not in shape and "c1" in shape


def test_twilio_error_text_has_no_full_phone(monkeypatch):
    async def handler(req):
        return httpx.Response(400, json={"code": 21211, "message": "The 'To' number +17145550123 is not valid."})

    real = _REAL_CLIENT

    class _Mock(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _Mock)
    core_http.reset_clients_for_tests()
    monkeypatch.setattr(twilio_service, "TWILIO_ACCOUNT_SID", "AC1")
    monkeypatch.setattr(twilio_service, "TWILIO_AUTH_TOKEN", "tok")
    monkeypatch.setattr(twilio_service, "TWILIO_FROM_NUMBER", "+18005550100")

    async def go():
        res = await twilio_service.twilio_send_sms("+17145550123", "hi")
        await core_http.close_clients()
        return res

    ok, sid, err = asyncio.run(go())
    assert not ok and sid is None and "21211" in err and "7145550123" not in err and "***0123" in err


# ─── N+1: v2 lookup batch helpers ────────────────────────────────────────────

def test_batch_helpers_use_one_query_when_available(monkeypatch):
    from app.services import booking_v2_service as svc
    calls = {"batch_cache": 0, "batch_rows": 0, "single": 0}

    async def batch_cache(ids, rid="?"):
        calls["batch_cache"] += 1
        return {int(i): {"tebra_appointment_id": int(i), "tebra_provider_id": 3114, "tebra_location_id": 7,
                         "start_at": "2026-11-20T17:00:00+00:00", "end_at": "2026-11-20T18:00:00+00:00",
                         "status": "scheduled", "tebra_patient_id": 5001} for i in ids if i != "40009"}

    async def batch_rows(ids, rid="?"):
        calls["batch_rows"] += 1
        return {"40001": {"id": "sb-1"}}

    async def single(*a, **k):
        calls["single"] += 1
        return None

    async def no_live(*a, **k):     # 40009 is not in the copy -> live fallback (faked: Tebra has nothing)
        return {"ok": True, "rows": []}

    monkeypatch.setattr(svc.calendar_store, "get_tebra_appointments_by_ids", batch_cache, raising=False)
    monkeypatch.setattr(svc.db_appointments, "fetch_by_tebra_ids", batch_rows, raising=False)
    monkeypatch.setattr(svc.calendar_store, "get_tebra_appointment", single)
    monkeypatch.setattr(svc, "fetch_appointment_by_tebra", single)
    monkeypatch.setattr(svc, "call_tebra_get_practice_appointments", no_live)

    async def go():
        det = await svc.appointment_details_many([("40001", "2026-11-20"), ("40002", "2026-11-20"),
                                                  ("40009", "2026-11-20")])
        rows = await svc.fetch_appointments_by_tebra_many(["40001", "40002"])
        return det, rows

    det, rows = asyncio.run(go())
    assert calls == {"batch_cache": 1, "batch_rows": 1, "single": 0}
    assert det["40001"]["provider_id"] == 3114 and det["40001"]["source"] == "cache" and det["40009"] is None
    assert rows == {"40001": {"id": "sb-1"}}
