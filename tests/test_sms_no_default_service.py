"""Kris polish (Dec 18 2026): an unknown texter's lead never gets a made-up service_of_interest.
Placeholder rows (pipeline + tools) leave it out (NULL -> dashboard "Not given"); save_contact stores a service
only when the texter gave one (a takeover clears an old stub's default). check_availability_v2 still works
with no service: the v2 code treats an empty service as physical therapy inside the call, nothing stored."""
import asyncio

from app.core.config import service_line_for
from app.sms_agent import pipeline, tools
from tests.test_inbound_v2 import fake  # noqa: F401  (fixture)
from tests.test_sms_tools import CALLER, LEAD_ID, _ctx, dbfake  # noqa: F401  (fixture)


def run(coro):
    return asyncio.run(coro)


def test_placeholder_rows_have_no_service():
    a = pipeline.placeholder_lead_row("+17145550123", "reply failed to send", "2026-12-18T17:00:00+00:00")
    b = tools.placeholder_row("+17145550123", {"reason": "x", "at": None, "best_time": None})
    for row in (a, b):
        assert "service_of_interest" not in row
        assert row["metadata"]["placeholder"] is True and row["queue_status"] == "manual_follow_up"
    assert set(a) == set(b)          # still the same shape


def test_handoff_placeholder_insert_has_no_service(dbfake):
    ctx = _ctx(phone="+17145550123")
    run(tools.dispatch("handoff_to_staff", {"reason": "wants a person"}, ctx, "t"))
    assert dbfake["inserted"] and not dbfake["inserted"][0].get("service_of_interest")


def test_save_contact_without_service_stores_none(dbfake):
    ctx = _ctx(phone="+17145550123")
    out = run(tools.dispatch("save_contact", {"full_name": "Pat Example", "reason": "knee pain"}, ctx, "t"))
    assert out.text.startswith("SAVED")
    assert dbfake["inserted"][0]["service_of_interest"] is None


def test_save_contact_keeps_given_service(dbfake):
    ctx = _ctx(phone="+17145550124")
    run(tools.dispatch("save_contact", {"full_name": "Pat Example", "service": "Pelvic Health"}, ctx, "t"))
    assert dbfake["inserted"][0]["service_of_interest"] == "Pelvic Health"


def test_takeover_clears_stub_default_service(dbfake):
    phone = "+17145550125"
    dbfake["leads"].append({"id": "stub-1", "phone": phone, "full_name": "Unknown texter ***0125",
                            "service_of_interest": "Physical Therapy",       # an old stub made before this fix
                            "metadata": {"placeholder": True, "source": "sms_agent"}})
    ctx = _ctx(phone=phone)
    out = run(tools.dispatch("save_contact", {"full_name": "Pat Example"}, ctx, "t"))
    assert out.text.startswith("SAVED") and not dbfake["inserted"]
    lid, data, meta = dbfake["updates"][0]
    assert lid == "stub-1" and data["service_of_interest"] is None and meta["placeholder"] is False


def test_empty_service_is_bookable_pt():
    assert service_line_for(None) == ("physical_therapy", True)
    assert service_line_for("") == ("physical_therapy", True)


def test_check_availability_with_lead_without_service(fake):
    seen = []
    orig = tools.v2.check_availability_v2

    async def spy(req):
        seen.append(await req.json())
        return await orig(req)
    tools.v2.check_availability_v2 = spy
    try:
        lead = {"id": LEAD_ID, "full_name": "Test Inboundmp", "preferred_location": "Dana Point",
                "service_of_interest": None}
        ctx = _ctx(leads=[lead], active_lead=lead)
        out = run(tools.dispatch("check_availability_v2", {}, ctx, "t"))
    finally:
        tools.v2.check_availability_v2 = orig
    a = seen[0]["message"]["toolCalls"][0]["function"]["arguments"]
    assert a == {"location": "Dana Point"}            # no service sent, nothing stored
    assert "Dana Point" in out.text and "HANDOFF" not in out.text and not out.side_effect
    assert CALLER
