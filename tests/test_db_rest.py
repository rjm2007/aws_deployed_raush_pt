"""app/db on the REST backend: exact PostgREST requests (httpx MockTransport, no network) + error rules."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

import app.core.http as http
from app.db import appointments, calendar, core, inbound_calls, leads, notifications
from app.services import supabase_service


class FakeSupabase:
    """Records every request; replies from a list of (status, json) or a function(request)."""

    def __init__(self, replies=None):
        self.requests: list[httpx.Request] = []
        self.replies = list(replies or [])

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        rep = self.replies.pop(0) if self.replies else (200, [])
        if callable(rep):
            rep = rep(request)
        status, body = rep
        return httpx.Response(status, json=body)

    def q(self, i=-1) -> list[tuple[str, str]]:
        return parse_qsl(urlsplit(str(self.requests[i].url)).query, keep_blank_values=True)

    def path(self, i=-1) -> str:
        return urlsplit(str(self.requests[i].url)).path

    def body(self, i=-1):
        return json.loads(self.requests[i].content or b"null")


def mock_client(handler) -> httpx.AsyncClient:
    """A client on a MockTransport (conftest's network guard swaps httpx.AsyncClient; use the real class)."""
    cls = httpx.AsyncClient
    while cls.__name__ == "_Blocked":
        cls = cls.__bases__[0]
    return cls(transport=httpx.MockTransport(handler))


@pytest.fixture
def sb(monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "rest")
    fake = FakeSupabase()
    client = mock_client(fake.handler)
    monkeypatch.setattr(http, "get_client", lambda name="generic": client)
    monkeypatch.setattr(leads, "_rpc_missing_at", [0.0])
    core.reset_stats()
    return fake


def run(coro):
    return asyncio.run(coro)


# ─── filter compilation ──────────────────────────────────────────────────────

def test_rest_params_match_old_strings():
    p = core.rest_params([core.eq("id", "abc"), core.in_("status", ("scheduled", "confirmed")),
                          core.or_(core.eq("practice_id", "P1"), core.is_null("practice_id")),
                          core.not_null("tebra_appointment_id"), core.is_true("active")],
                         "id,status", "appointment_date.asc,appointment_time.asc", 10)
    assert p == [("select", "id,status"), ("id", "eq.abc"), ("status", "in.(scheduled,confirmed)"),
                 ("or", "(practice_id.eq.P1,practice_id.is.null)"), ("tebra_appointment_id", "not.is.null"),
                 ("active", "is.true"), ("order", "appointment_date.asc,appointment_time.asc"), ("limit", "10")]


def test_in_list_quotes_phones_and_nested_and():
    p = core.rest_params([core.in_("phone", ["+19495551234", "9495551234"])])
    assert p == [("phone", 'in.("+19495551234",9495551234)')]
    p = core.rest_params([core.or_(core.and_(core.eq("queue_status", "new"), core.lt("call_attempts", 3)),
                                   core.eq("queue_status", "message_sent"))])
    assert p == [("or", "(and(queue_status.eq.new,call_attempts.lt.3),queue_status.eq.message_sent)")]


# ─── byte-compatible service wrappers ────────────────────────────────────────

def test_update_lead_same_request(sb):
    assert run(supabase_service.supabase_update_lead("L1", {"queue_status": "complete"})) is True
    r = sb.requests[0]
    assert r.method == "PATCH" and sb.path() == "/rest/v1/leads" and sb.q() == [("id", "eq.L1")]
    assert sb.body() == {"queue_status": "complete"}
    assert r.headers["Prefer"] == "return=representation" and r.headers["apikey"] is not None


def test_update_lead_error_returns_false(sb):
    sb.replies = [(400, {"code": "22P02", "message": "invalid input syntax for type uuid"})]
    assert run(supabase_service.supabase_update_lead("bad", {"x": 1})) is False


def test_insert_appointment_returns_row(sb):
    sb.replies = [(201, [{"id": "A1"}])]
    assert run(supabase_service.supabase_insert_appointment({"status": "scheduled"})) == {"id": "A1"}
    assert sb.requests[0].method == "POST" and sb.path() == "/rest/v1/appointments"


def test_latest_inbound_by_caller_params(sb):
    sb.replies = [(200, [{"id": "I1"}])]
    assert run(supabase_service.supabase_fetch_latest_inbound_by_caller_number("+1 (949) 555-1234")) == {"id": "I1"}
    q = dict(sb.q())
    assert q["caller_number"] == "eq.9495551234" and q["crm_status"] == "eq.complete"
    assert q["order"] == "created_at.desc" and q["limit"] == "1"


def test_inbound_upsert_on_conflict_and_error_codes(sb):
    sb.replies = [(201, [{"id": "R1"}]),
                  (404, {"code": "PGRST205", "message": "Could not find the table 'public.inbound_calls'"}),
                  (400, {"code": "PGRST204", "message": "Could not find the 'zzz' column of 'inbound_calls'"}),
                  (500, {"code": "XX000", "message": "boom"})]
    row, err = run(supabase_service.supabase_upsert_inbound_call({"call_id": "c1"}))
    assert row == {"id": "R1"} and err is None
    assert sb.q(0) == [("on_conflict", "call_id")]
    assert sb.requests[0].headers["Prefer"] == "resolution=merge-duplicates,return=representation"
    body = sb.body(0)
    assert body["practice_id"] and body["updated_at"].endswith("+00:00")    # bug 11: tz-aware UTC
    assert run(supabase_service.supabase_upsert_inbound_call({"call_id": "c1"}))[1] == "missing_table"
    assert run(supabase_service.supabase_upsert_inbound_call({"call_id": "c1"}))[1] == "schema_mismatch"
    assert run(supabase_service.supabase_upsert_inbound_call({"call_id": "c1"}))[1] == "write_failed"


def test_practice_day_filter_then_name_time_match(sb):
    sb.replies = [(200, [{"patient_name": "Ann Lee", "appointment_time": "09:00:00"},
                         {"patient_name": "Bob Lee", "appointment_time": "09:00:00"},
                         {"patient_name": "ann x", "appointment_time": "10:00:00"}])]
    out = run(supabase_service.supabase_fetch_appointments_by_patient_date_time("ANN", "2026-12-02", 9, 0))
    assert len(out) == 1
    q = dict(sb.q())
    assert q["appointment_date"] == "eq.2026-12-02" and q["tebra_appointment_id"] == "not.is.null"
    assert q["or"].startswith("(practice_id.eq.") and q["order"] == "appointment_time.asc"


# ─── leads: candidates, claim, metadata merge ────────────────────────────────

def _table_server(table: list[dict]):
    """Tiny PostgREST stand-in for leads: applies queue_status / call_attempts / callback filters, order, limit."""
    def reply(request):
        q = parse_qsl(urlsplit(str(request.url)).query)
        rows = list(table)
        for k, v in q:
            op, _, val = v.partition(".")
            if k == "queue_status":
                rows = [r for r in rows if r["queue_status"] == val]
            elif k == "call_attempts":
                rows = [r for r in rows if r.get("call_attempts", 0) < int(val)]
            elif k == "callback_requested_at":
                rows = [r for r in rows if r.get(k) and r[k] <= val]
        d = dict(q)
        col = d["order"].split(".")[0]
        rows.sort(key=lambda r: (r.get(col) is None, r.get(col) or ""))
        return 200, rows[: int(d["limit"])]
    return reply


def test_call_candidates_four_parallel_queries_old_filters(sb):
    sb.replies = [lambda r: (200, [])] * 4
    run(leads.fetch_call_candidates(20, datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)))
    assert len(sb.requests) == 4 and core.STATS["round_trips"] == 4
    by_status = {dict(parse_qsl(urlsplit(str(r.url)).query))["queue_status"]: dict(parse_qsl(urlsplit(str(r.url)).query))
                 for r in sb.requests}
    assert by_status["eq.new"]["call_attempts"] == "lt.3" and by_status["eq.new"]["order"] == "created_at.asc"
    assert by_status["eq.in_progress"]["call_attempts"] == "lt.3" and by_status["eq.in_progress"]["order"] == "updated_at.asc"
    assert by_status["eq.follow_up"]["callback_requested_at"] == "lte.2026-12-06T12:00:00.000000Z"
    assert by_status["eq.follow_up"]["order"] == "callback_requested_at.asc"
    assert by_status["eq.message_sent"]["order"] == "sms_sent_at.asc" and "call_attempts" not in by_status["eq.message_sent"]
    assert all(v["limit"] == "20" and "queue_status" in v["select"].split(",") for v in by_status.values())


def test_backlog_of_300_does_not_hide_a_new_lead(sb, monkeypatch):
    """Parity: 300 old rows in other groups (not callable yet) + 1 new lead -> the new lead is still picked."""
    import scheduler_leads as sl
    monkeypatch.setattr(sl, "SMS_TO_CALL_DELAY_MINUTES", 10)
    monkeypatch.setattr(sl, "MIN_RETRY_AGE_MINUTES", 30)
    monkeypatch.setattr(sl, "NEW_LEAD_SMS_GRACE_SECONDS", 60)
    now = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(minutes=5)).isoformat()      # in_progress touched 5 min ago -> not stale yet
    backlog = [{"id": f"ip{i}", "queue_status": "in_progress", "call_attempts": 1,
                "created_at": "2026-01-01T00:00:00+00:00", "updated_at": recent} for i in range(150)]
    backlog += [{"id": f"ms{i}", "queue_status": "message_sent", "call_attempts": 0,
                 "created_at": "2026-01-01T00:00:00+00:00", "sms_sent_at": recent} for i in range(150)]
    fresh_new = {"id": "NEW", "queue_status": "new", "call_attempts": 0,
                 "created_at": (now - timedelta(minutes=3)).isoformat()}
    sb.replies = [_table_server(backlog + [fresh_new])] * 4
    groups = run(leads.fetch_call_candidates(20, now))
    assert [r["id"] for r in sl.pick_leads(groups, now)] == ["NEW"]


def test_call_candidates_failed_group_is_empty_others_kept(sb):
    def reply(request):
        q = dict(parse_qsl(urlsplit(str(request.url)).query))
        return (503, {"message": "down"}) if q["queue_status"] == "eq.in_progress" else (200, [{"id": q["queue_status"]}])
    sb.replies = [reply] * 4
    g = run(leads.fetch_call_candidates(5, datetime.now(timezone.utc)))
    assert g["in_progress"] == [] and g["new"] == [{"id": "eq.new"}] and len(g) == 4


def test_claim_is_conditional(sb):
    sb.replies = [(200, [{"id": "L1"}]), (200, [])]
    assert run(leads.claim_lead("L1", "new", {"queue_status": "in_progress"})) is True
    assert sb.q(0) == [("id", "eq.L1"), ("queue_status", "eq.new")]
    assert sb.requests[0].headers["Prefer"] == "return=representation"
    assert run(leads.claim_lead("L1", "new", {"queue_status": "in_progress"})) is False   # someone else took it


def test_metadata_merge_uses_rpc(sb):
    sb.replies = [(200, True)]
    assert run(leads.update_lead_with_metadata("L1", {"lead_outcome": "booked"}, {"a": 1})) is True
    assert sb.path() == "/rest/v1/rpc/merge_lead_metadata" and len(sb.requests) == 1
    b = sb.body()
    assert b["p_lead_id"] == "L1" and b["p_patch"] == {"a": 1}
    assert b["p_data"]["lead_outcome"] == "booked" and b["p_data"]["updated_at"]


def test_metadata_merge_falls_back_when_rpc_missing_and_remembers(sb):
    sb.replies = [(404, {"code": "PGRST202", "message": "Could not find the function"}),
                  (200, [{"id": "L1", "metadata": {"keep": True, "a": 0}}]), (200, [{"id": "L1"}]),
                  (200, [{"id": "L1", "metadata": {}}]), (200, [{"id": "L1"}])]
    assert run(leads.update_lead_with_metadata("L1", {"x": 1}, {"a": 1})) is True
    assert sb.body(2)["metadata"] == {"keep": True, "a": 1} and sb.body(2)["x"] == 1
    n = len(sb.requests)
    assert run(leads.update_lead_with_metadata("L1", {"x": 2}, {"b": 1})) is True
    assert len(sb.requests) == n + 2 and all("rpc" not in sb.path(i) for i in range(n, n + 2))   # RPC not retried


def test_metadata_fallback_read_failure_does_not_wipe(sb):
    leads._rpc_missing_at[0] = __import__("time").monotonic()
    sb.replies = [(500, {"message": "boom"})]
    assert run(leads.update_lead_with_metadata("L1", {"x": 1}, {"a": 1})) is False
    assert len(sb.requests) == 1                      # no PATCH that would replace metadata with {"a": 1}


def test_metadata_without_patch_is_plain_patch(sb):
    assert run(leads.update_lead_with_metadata("L1", {"x": 1})) is True
    assert sb.requests[0].method == "PATCH" and "updated_at" in sb.body()


# ─── appointments / notifications ────────────────────────────────────────────

def test_ids_for_tebra_is_one_query(sb):
    sb.replies = [(200, [{"id": "S1", "tebra_appointment_id": "100"}, {"id": "S2", "tebra_appointment_id": "200"}])]
    assert run(appointments.fetch_ids_for_tebra(["100", "200", "100", "300"])) == {"100": "S1", "200": "S2"}
    assert len(sb.requests) == 1 and dict(sb.q())["tebra_appointment_id"] == "in.(100,200,300)"


def test_claim_pending_sorted_and_url_quoting(sb):
    sb.replies = [(200, [{"id": "b", "created_at": "2"}, {"id": "a", "created_at": "1"}])]
    rows = run(notifications.claim_pending_for_call("call/1"))
    assert [r["id"] for r in rows] == ["a", "b"]
    assert sb.requests[0].method == "PATCH" and sb.body() == {"status": "processing"}
    assert sb.q() == [("vapi_call_id", "eq.call/1"), ("status", "eq.pending"), ("channel", "eq.sms")]


def test_lead_ids_already_sent_batched_and_none_on_error(sb):
    sb.replies = [(200, [{"lead_id": "L2"}]), (500, {"message": "x"})]
    assert run(notifications.lead_ids_already_sent(["L1", "L2"], "sms_lead_intro")) == {"L2"}
    assert dict(sb.q(0))["lead_id"] == "in.(L1,L2)"
    assert run(notifications.lead_ids_already_sent(["L1"], "sms_lead_intro")) is None


# ─── calendar: raises, pages past 1000 ───────────────────────────────────────

def test_calendar_raises_calendar_store_error(sb):
    from app.services import calendar_store
    sb.replies = [(500, {"message": "down"})]
    with pytest.raises(calendar_store.CalendarStoreError):
        run(calendar_store.get_clinics())


def test_calendar_select_pages(sb):
    sb.replies = [(200, [{"i": i} for i in range(1000)]), (200, [{"i": 1000}])]
    rows = run(calendar.get_clinician_hours(provider_ids=[3, 4]))
    assert len(rows) == 1001 and len(sb.requests) == 2
    q = dict(sb.q(1))
    assert q["offset"] == "1000" and q["tebra_provider_id"] == "in.(3,4)"


def test_replace_window_delete_filter(sb):
    sb.replies = [(201, []), (200, [{"tebra_appointment_id": 1}])]
    t0 = datetime(2026, 12, 6, tzinfo=timezone.utc)
    res = run(calendar.replace_tebra_window(t0, t0, [{"tebra_appointment_id": 5}], t0))
    assert res == {"upserted": 1, "deleted": 1}
    assert sb.requests[0].headers["Prefer"] == "resolution=merge-duplicates,return=minimal"
    keys = [k for k, _ in sb.q(1)]
    assert sb.requests[1].method == "DELETE" and keys.count("start_at") == 2 and "or" in keys


def test_sync_log_retention(sb):
    sb.replies = [(200, [{"id": 1}, {"id": 2}])]
    assert run(calendar.delete_sync_logs_before(datetime(2026, 11, 22, tzinfo=timezone.utc))) == 2
    assert sb.requests[0].method == "DELETE" and dict(sb.q())["started_at"] == "lt.2026-11-22T00:00:00+00:00"


def test_network_error_is_dberror(monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "rest")

    def boom(request):
        raise httpx.ConnectError("no route")

    client = mock_client(boom)
    monkeypatch.setattr(http, "get_client", lambda name="generic": client)
    assert run(inbound_calls.fetch_by_call_id("c1")) is None
    with pytest.raises(core.DBError) as ei:
        run(core.select("leads", [core.eq("id", "x")]))
    assert ei.value.code == "network"
