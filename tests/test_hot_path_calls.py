"""
Hot-path call counts + reply snapshots for the live-call endpoints (no network).

Every outside HTTP call (Supabase REST, Tebra SOAP, Twilio, Vapi) goes through an httpx.MockTransport
that answers from a small in-memory fake and sleeps a scaled fake latency
(Supabase 80 ms, Tebra 800 ms, x SCALE). Per endpoint step we record:
  - the exact reply text the agent reads (must never change),
  - calls per host,
  - simulated ms (wall time / SCALE).

Baseline file: tests/snapshots/hot_path_baseline.json (replies + BEFORE numbers).
  Write it:   HOT_PATH_WRITE_BASELINE=1 pytest tests/test_hot_path_calls.py
  Show table: HOT_PATH_REPORT=1 pytest tests/test_hot_path_calls.py -s
The tests assert: replies identical to the baseline, and calls per step never above the baseline.
"""
import asyncio
import json
import os
import time
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import unquote

import httpx
import pytest

from app.api import booking_v2 as api_v2
from app.api import booking_v2_inbound as inb
from app.api import leads as leads_api
from app.core import http as core_http
from app.services import booking_v2_service as svc
from app.services import tebra_service
from app.utils import availability_engine
from app.utils.time_utils import CLINIC_TZ

SCALE = 0.1                    # 800 ms Tebra -> 80 ms real sleep
LAT_SUPABASE = 0.080
LAT_TEBRA = 0.800
BASELINE = os.path.join(os.path.dirname(__file__), "snapshots", "hot_path_baseline.json")

FROZEN = datetime(2026, 11, 16, 10, 0, tzinfo=CLINIC_TZ)      # Monday 10:00 clinic time
LEAD = "11111111-2222-3333-4444-555555555555"
CALLER = "+17145550123"
NAME = "Test Patient"
PID = 5001
_RealAsyncClient = httpx.AsyncClient


# ─── fake data ───────────────────────────────────────────────────────────────

def _utc(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


VISITS = {   # tebra id -> (start utc, minutes)  40001 = Fri 11/20 9:00 LA, 40002 = today 15:00 LA (late)
    "40001": (_utc(2026, 11, 20, 17), 60),
    "40002": (_utc(2026, 11, 16, 23), 60),
}


def _fresh_db() -> dict:
    hours = [{"tebra_provider_id": p, "tebra_location_id": 7, "weekday": wd,
              "start_time": "07:00:00", "end_time": "19:00:00"} for p in (3114, 3200) for wd in range(5)]
    cache = []
    for tid, (start, mins) in VISITS.items():
        end = start.timestamp() + mins * 60
        cache.append({"tebra_appointment_id": int(tid), "tebra_appointment_ref": tid, "tebra_provider_id": 3114,
                      "tebra_location_id": 7, "start_at": start.isoformat(),
                      "end_at": datetime.fromtimestamp(end, timezone.utc).isoformat(), "duration_minutes": mins,
                      "status": "scheduled", "appt_type": "P", "tebra_patient_id": PID, "source": "sync"})
    appt = lambda sid, tid, d, t: {   # noqa: E731
        "id": sid, "tebra_appointment_id": tid, "tebra_patient_id": str(PID), "status": "scheduled",
        "appointment_date": d, "appointment_time": t, "patient_phone": CALLER, "patient_name": NAME,
        "visit_type": "evaluation", "tebra_provider_id": 3114, "provider_name": "Clay Simons",
        "location": "Dana Point", "service": "Physical Therapy", "lead_id": None, "rescheduled_from_id": None,
        "practice_id": None, "duration_minutes": 60}
    return {
        "clinics": [{"tebra_location_id": 7, "name": "Dana Point", "lead_location_label": "Dana Point", "active": True}],
        "clinicians": [
            {"tebra_provider_id": 3114, "full_name": "Clay Simons", "bookable": True, "active": True, "gender": "male"},
            {"tebra_provider_id": 3200, "full_name": "Sarah Young", "bookable": True, "active": True, "gender": "female"},
        ],
        "clinician_services": [
            {"tebra_provider_id": 3114, "tebra_location_id": 7, "service_line": "physical_therapy"},
            {"tebra_provider_id": 3200, "tebra_location_id": 7, "service_line": "physical_therapy"},
        ],
        "clinician_hours": hours,
        "clinician_time_off": [],
        "tebra_appointments": cache,
        "leads": [{"id": LEAD, "full_name": NAME, "phone": CALLER, "service_of_interest": "Physical Therapy",
                   "preferred_location": "Dana Point", "queue_status": "in_progress", "lead_outcome": None,
                   "tebra_patient_id": None, "metadata": {}, "notes": "", "call_attempts": 1,
                   "created_at": "2020-01-01T00:00:00+00:00", "updated_at": "2020-01-01T00:00:00+00:00"}],
        "appointments": [appt("sb-late", "40002", "2026-11-16", "15:00:00"),
                         appt("sb-old", "40001", "2026-11-20", "09:00:00")],
        "notification_log": [],
        "inbound_calls": [],
        "_tebra_deleted": set(),
        "_next": 90001,
    }


# ─── fake Supabase REST ──────────────────────────────────────────────────────

def _match(row: dict, col: str, cond: str) -> bool:
    if "." not in cond:
        return True
    op, val = cond.split(".", 1)
    have = row.get(col)
    if op == "eq":
        return str(have) == unquote(val)
    if op == "in":
        items = [v.strip().strip('"') for v in unquote(val).strip("()").split(",")]
        return str(have) in items
    if op == "is":
        return (have is None) if val == "null" else (str(have).lower() == val)
    return True       # gte / lt / gt / or / ... : not needed to pick the right fake rows


def _filter(rows: list[dict], params: list[tuple[str, str]]) -> list[dict]:
    skip = {"select", "order", "limit", "offset", "or", "on_conflict"}
    out = [r for r in rows if all(_match(r, k, v) for k, v in params if k not in skip)]
    offset = int(dict(params).get("offset", 0) or 0)
    out = out[offset:]
    if "limit" in dict(params):
        out = out[: int(dict(params)["limit"])]
    return out


def _supabase(db: dict, req: httpx.Request) -> httpx.Response:
    table = req.url.path.split("/rest/v1/", 1)[1]
    params = list(req.url.params.multi_items())
    rows = db.setdefault(table, [])
    if req.method == "GET":
        return httpx.Response(200, json=_filter(rows, params))
    body = json.loads(req.content or b"null")
    if req.method == "POST":
        conflict = dict(params).get("on_conflict")
        made = []
        for item in body if isinstance(body, list) else [body]:
            item = dict(item)
            if conflict:
                rows[:] = [r for r in rows if str(r.get(conflict)) != str(item.get(conflict))]
            item.setdefault("id", f"{table[:4]}-{db['_next']}")
            db["_next"] += 1
            rows.append(item)
            made.append(item)
        return httpx.Response(201, json=made)
    hits = _filter(rows, params)
    if req.method == "PATCH":
        for r in hits:
            r.update(body or {})
        return httpx.Response(200, json=hits)
    if req.method == "DELETE":
        rows[:] = [r for r in rows if r not in hits]
        return httpx.Response(200, json=hits)
    return httpx.Response(405)


# ─── fake Tebra SOAP ─────────────────────────────────────────────────────────

def _soap(inner: str) -> str:
    return (f'<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
            f"<Result><ErrorResponse><IsError>false</IsError></ErrorResponse>"
            f"<SecurityResponse><Authenticated>true</Authenticated></SecurityResponse>{inner}</Result>"
            f"</s:Body></s:Envelope>")


def _z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _tebra(db: dict, req: httpx.Request) -> httpx.Response:
    action = req.headers.get("SOAPAction", "").rsplit("/", 1)[-1]
    body = req.content.decode()
    live = {t: v for t, v in VISITS.items() if t not in db["_tebra_deleted"]}
    if action == "GetPatients":
        # "Multi Patient": 3 same-name patients sharing the caller's phone (family) -> 3 GetAppointments
        pids = (PID, PID + 1, PID + 2) if "<sch:FirstName>Multi</sch:FirstName>" in body else (PID,)
        return httpx.Response(200, text=_soap("<Patients>" + "".join(
            f"<PatientData><ID>{p}</ID><MobilePhone>{CALLER[-10:]}</MobilePhone></PatientData>" for p in pids)
            + "</Patients>"))
    if action == "GetAppointments":
        rows = []
        for tid, (start, mins) in live.items():
            end = datetime.fromtimestamp(start.timestamp() + mins * 60, timezone.utc)
            if "<sch:PatientID>" in body:
                if f"<sch:PatientID>{PID}</sch:PatientID>" not in body:
                    continue          # the other patients have no visits
                rows.append(f"<AppointmentData><ID>{tid}</ID><PatientID>{PID}</PatientID>"
                            f"<StartDate>{_z(start)}</StartDate><EndDate>{_z(end)}</EndDate>"
                            f"<ConfirmationStatus>Scheduled</ConfirmationStatus>"
                            f"<ServiceLocationName>Dana Point</ServiceLocationName></AppointmentData>")
            else:
                rows.append(f"<AppointmentData><AppointmentDuration>{mins}</AppointmentDuration>"
                            f"<ConfirmationStatus>Scheduled</ConfirmationStatus><EndDate>{_z(end)}</EndDate>"
                            f"<ID>{tid}</ID><PatientID>{PID}</PatientID><ResourceID1>3114</ResourceID1>"
                            f"<ResourceTypeID1>1</ResourceTypeID1><ServiceLocationID>7</ServiceLocationID>"
                            f"<StartDate>{_z(start)}</StartDate><Type>P</Type></AppointmentData>")
        return httpx.Response(200, text=_soap(f"<Appointments>{''.join(rows)}</Appointments>"))
    if action == "GetAppointment":
        tid = body.split("<sch:AppointmentId>", 1)[1].split("<", 1)[0]
        if tid not in live:
            return httpx.Response(200, text=_soap("").replace("<IsError>false", "<IsError>true"))
        start, mins = live[tid]
        end = datetime.fromtimestamp(start.timestamp() + mins * 60, timezone.utc)
        return httpx.Response(200, text=_soap(
            f"<Appointment><AppointmentId>{tid}</AppointmentId><AppointmentReasonId>96</AppointmentReasonId>"
            f"<AppointmentStatus>Scheduled</AppointmentStatus><EndTime>{_z(end)}Z</EndTime>"
            f"<PatientSummary><PatientId>{PID}</PatientId></PatientSummary><ProviderId>1</ProviderId>"
            f"<ServiceLocationId>7</ServiceLocationId><StartTime>{_z(start)}Z</StartTime></Appointment>"))
    if action == "CreateAppointment":
        new_id = db["_next"]
        db["_next"] += 1
        return httpx.Response(200, text=_soap(f"<Appointment><AppointmentId>{new_id}</AppointmentId></Appointment>"))
    if action == "DeleteAppointment":
        tid = body.split("<sch:AppointmentId>", 1)[1].split("<", 1)[0]
        db["_tebra_deleted"].add(tid)
        return httpx.Response(200, text=_soap("<Deleted>true</Deleted>"))
    if action == "CreatePatient":
        return httpx.Response(200, text=_soap(f"<PatientID>{PID}</PatientID>"))
    return httpx.Response(500, text="unknown action")


# ─── transport ───────────────────────────────────────────────────────────────

class _Net:
    def __init__(self):
        self.db = _fresh_db()
        self.calls: Counter = Counter()

    async def handle(self, req: httpx.Request) -> httpx.Response:
        if "/rest/v1/" in req.url.path:
            self.calls["supabase"] += 1
            await asyncio.sleep(LAT_SUPABASE * SCALE)
            return _supabase(self.db, req)
        if req.headers.get("SOAPAction"):
            self.calls["tebra"] += 1
            await asyncio.sleep(LAT_TEBRA * SCALE)
            return _tebra(self.db, req)
        host = "twilio" if "twilio" in req.url.host else ("vapi" if "vapi" in req.url.host else "other")
        self.calls[host] += 1
        return httpx.Response(201, json={"sid": "SMfake"})


class _Req:
    def __init__(self, body):
        self.body = body
        self.headers = {}

    async def json(self):
        return self.body


def _vapi(args: dict, call_type: str = "inboundPhoneCall") -> dict:
    return {"message": {"call": {"id": "call-1", "type": call_type, "customer": {"number": CALLER}},
                        "toolCalls": [{"id": "tc-1", "function": {"arguments": args}}]}}


async def _step(net: _Net, fn, body) -> dict:
    before = Counter(net.calls)
    t0 = time.perf_counter()
    resp = await fn(_Req(body))
    ms = (time.perf_counter() - t0) / SCALE * 1000
    calls = {k: v - before.get(k, 0) for k, v in net.calls.items() if v - before.get(k, 0)}
    return {"reply": json.loads(resp.body)["results"][0]["result"], "calls": calls, "ms": round(ms)}


RESCHED = {"tebra_appointment_id": "40001", "new_date": "2026-11-18", "new_time": "10:00", "patient_full_name": NAME}
CREATE = {"lead_id": LEAD, "clinician_id": "3114", "date": "2026-11-18", "time": "10:00", "visit_type": "evaluation"}
SCENARIOS = {
    "inbound_caller_lookup": [(leads_api.inbound_caller_lookup, _vapi({}))],
    "update_inbound_status": [(leads_api.update_inbound_status, _vapi({"crm_status": "complete", "notes": "done"}))],
    "v2_check_availability": [(api_v2.check_availability_v2,
                               _vapi({"lead_id": LEAD, "date": "2026-11-18", "time": "10:00"}, "outboundPhoneCall"))],
    "v2_create": [(api_v2.create_appointment_v2, _vapi(CREATE, "outboundPhoneCall")),
                  (api_v2.create_appointment_v2, _vapi({**CREATE, "confirmed": True}, "outboundPhoneCall"))],
    "v2_inbound_lookup": [(inb.inbound_lookup_appointments_v2, _vapi({"patient_full_name": NAME}))],
    "v2_inbound_lookup_3_patients": [(inb.inbound_lookup_appointments_v2, _vapi({"patient_full_name": "Multi Patient"}))],
    "v2_reschedule": [(inb.reschedule_appointment_v2, _vapi(RESCHED)),
                      (inb.reschedule_appointment_v2, _vapi({**RESCHED, "confirmed": True}))],
    "v2_inbound_cancel": [(inb.inbound_cancel_appointment_v2, _vapi({"tebra_appointment_id": "40001"})),
                          (inb.inbound_cancel_appointment_v2, _vapi({"tebra_appointment_id": "40001", "confirmed": True}))],
    "late_change_reschedule": [(inb.reschedule_appointment_v2, _vapi({**RESCHED, "tebra_appointment_id": "40002"}))],
}


def _patch_world(monkeypatch, net: _Net):
    transport = httpx.MockTransport(net.handle)

    class _MockClient(_RealAsyncClient):
        def __init__(self, *a, **kw):
            kw["transport"] = transport
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _MockClient)
    core_http.reset_clients_for_tests()

    frozen_la = lambda: FROZEN  # noqa: E731
    import app.utils.time_utils as tu
    for mod in (tu, api_v2, inb, svc):
        if hasattr(mod, "now_la"):
            monkeypatch.setattr(mod, "now_la", frozen_la)
    monkeypatch.setattr(inb, "_now_utc", lambda: FROZEN.astimezone(timezone.utc))
    real_open = availability_engine.open_slots
    monkeypatch.setattr(svc, "open_slots", lambda **kw: real_open(**{"now": FROZEN, **kw}))
    monkeypatch.setattr(svc, "V2_EARLIEST_BOOKING_DATE", "")

    # throttles: same rule, scaled time; fresh locks per run (each scenario is its own event loop)
    for gap in ("_GET_APPTS_MIN_GAP", "_GET_PATIENTS_MIN_GAP"):
        monkeypatch.setattr(tebra_service, gap, 1.1 * SCALE, raising=False)
    for last in ("_GET_APPTS_LAST", "_GET_PATIENTS_LAST"):
        monkeypatch.setattr(tebra_service, last, 0.0, raising=False)
    for lock in ("_GET_APPTS_LOCK", "_GET_PATIENTS_LOCK"):
        monkeypatch.setattr(tebra_service, lock, asyncio.Lock(), raising=False)

    # per-process memory starts empty for every scenario
    api_v2._PENDING_CONFIRMS.clear()
    api_v2._PENDING_LABELS.clear()
    api_v2._BOOKING_LOCKS.clear()
    inb._RESCHEDULED.clear()
    inb._CANCELLED.clear()
    inb._APPT_LOCKS.clear()
    (getattr(svc, "clear_caches", None) or svc.clear_reference_cache)()


def run_all(monkeypatch) -> dict:
    out = {}
    for name, steps in SCENARIOS.items():
        net = _Net()
        _patch_world(monkeypatch, net)

        async def go():
            res = []
            for fn, body in steps:
                res.append(await _step(net, fn, body))
            await core_http.close_clients()
            return res

        for i, r in enumerate(asyncio.run(go()), 1):
            out[f"{name}#{i}"] = r
    core_http.reset_clients_for_tests()
    return out


@pytest.fixture(scope="module")
def results():
    mp = pytest.MonkeyPatch()
    try:
        res = run_all(mp)
    finally:
        mp.undo()
        core_http.reset_clients_for_tests()
    if os.getenv("HOT_PATH_WRITE_BASELINE"):
        os.makedirs(os.path.dirname(BASELINE), exist_ok=True)
        with open(BASELINE, "w") as f:
            json.dump(res, f, indent=1, sort_keys=True)
    return res


def _baseline() -> dict:
    with open(BASELINE) as f:
        return json.load(f)


def test_report(results):
    if not os.getenv("HOT_PATH_REPORT"):
        return
    base = _baseline()
    print("\n| step | calls before | calls after | sim ms before | sim ms after |")
    print("|---|---|---|---|---|")
    for k, r in results.items():
        b = base.get(k, {})
        fmt = lambda c: " ".join(f"{h}={n}" for h, n in sorted(c.items())) or "-"  # noqa: E731
        print(f"| {k} | {fmt(b.get('calls', {}))} | {fmt(r['calls'])} | {b.get('ms')} | {r['ms']} |")


def test_replies_identical_to_baseline(results):
    base = _baseline()
    assert set(results) == set(base)
    for k, r in results.items():
        assert r["reply"] == base[k]["reply"], k


def test_calls_never_above_baseline(results):
    base = _baseline()
    for k, r in results.items():
        for host, n in r["calls"].items():
            assert n <= base[k]["calls"].get(host, 0), (k, host, n, base[k]["calls"])


def test_no_unexpected_hosts(results):
    for k, r in results.items():
        assert not ({"twilio", "vapi", "other"} & set(r["calls"])), (k, r["calls"])
