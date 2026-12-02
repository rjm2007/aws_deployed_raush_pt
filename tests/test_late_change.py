"""12-hour late-change rule (fix8): a visit starting within LATE_CHANGE_HOURS can't be moved or cancelled by the AI.
Reuses the fakes from test_inbound_v2 (no network)."""
import importlib
from datetime import timedelta

from app.api import booking_v2_inbound as inb
from tests.test_inbound_v2 import OLD_START, OLD_TID, _call, _resched, fake  # noqa: F401  (fake = fixture)

H = timedelta(hours=1)
M = timedelta(minutes=1)
WHEN = "Tuesday, November 3 at 9:00 AM"     # OLD_START spoken

MOVE_DEC8 = (
    'LATE CHANGE: not changed. Their Tuesday, December 8 at 3:00 PM appointment starts within 12 hours, so it can\'t be '
    'moved by phone. Say: "I\'m sorry, but changes aren\'t permitted within 12 hours of your appointment start time, '
    'because that time was reserved exclusively for you, and late change or cancellation charges will apply. You\'re '
    'welcome to keep your appointment, or our front desk can help you with a late change." Then offer: keep it, or the '
    'front desk (transfer during phone hours, otherwise a callback). Do not look for new times, do not call '
    'reschedule_appointment_v2 or cancel_appointment_v2 for this visit again, never say it was moved or cancelled, and '
    'never waive or promise to waive the charge. At the end call update_inbound_status with crm_status '
    'manual_follow_up and a summary starting "LATE CHANGE: wants to move Tuesday, December 8 at 3:00 PM". '
    '[ids (do not read aloud): tebra_id:90001 late=yes]')

ITEMS = [
    {"tebra_appointment_id": "40001", "appointment_id": "sb-old", "date": "2026-11-03", "start_min": 540,
     "clinician_id": 3114, "clinician": "Clay Simons", "clinic": "Dana Point", "visit_type": "evaluation"},
    {"tebra_appointment_id": "40002", "appointment_id": None, "date": "2026-11-05", "start_min": 870,
     "clinician_id": 3200, "clinician": "Sarah Young", "clinic": "Dana Point", "visit_type": "follow_up"},
]
# format_lookup_reply(ITEMS) before fix8 (no late visits must stay byte-identical)
NO_LATE = (
    "Found 2 upcoming appointments: (1) Tuesday, November 3 at 9:00 AM with Clay Simons at our Dana Point clinic "
    "(Evaluation); (2) Thursday, November 5 at 2:30 PM with Sarah Young at our Dana Point clinic (Follow up). Read the "
    "day, time, clinician and clinic (not the ids) and ask which one they mean. To reschedule: keep the same clinician "
    "unless they ask for someone else or anyone; call check_availability_v2 with that clinician_name, location and "
    "visit_type, then reschedule_appointment_v2 with the tebra_appointment_id. To cancel: cancel_appointment_v2 with the "
    "tebra_appointment_id. [ids (do not read aloud): (1) tebra_appointment_id=40001 clinician_id=3114 "
    "clinician=Clay Simons location=Dana Point visit_type=evaluation date=2026-11-03 time=09:00 appointment_id=sb-old | "
    "(2) tebra_appointment_id=40002 clinician_id=3200 clinician=Sarah Young location=Dana Point visit_type=follow_up "
    "date=2026-11-05 time=14:30]")
LATE_NOTE = (" Visits marked LATE start within 12 hours: don't call check_availability_v2, reschedule_appointment_v2 "
             "or cancel_appointment_v2 for them; give the late-change message and offer to keep it or the front desk. "
             "If they asked to move or cancel it, the end-of-call summary must start \"LATE CHANGE: wants to "
             "move/cancel <day time>\", even if they keep it or other visits changed.")


def _now(monkeypatch, before_start):
    monkeypatch.setattr(inb, "_now_utc", lambda: OLD_START - before_start)


def _cancel(**extra):
    return _call(inb.inbound_cancel_appointment_v2,
                 {"tebra_appointment_id": OLD_TID, "patient_full_name": "Test Inboundmp", **extra})


def _nothing_written(st):
    assert not st["creates"] and not st["deleted"] and not st["inserts"] and not st["updates"] and not st["sms"]
    assert not inb._PENDING_CONFIRMS


# ─── pure helpers ────────────────────────────────────────────────────────────

def test_boundaries():
    assert inb.is_late_change(OLD_START, OLD_START - (12 * H - M), 12)      # 11h59 late
    assert inb.is_late_change(OLD_START, OLD_START - 12 * H, 12)            # 12h00 late
    assert not inb.is_late_change(OLD_START, OLD_START - (12 * H + M), 12)  # 12h01 not
    assert not inb.is_late_change(None, OLD_START, 12)
    assert not inb.is_late_change(OLD_START, OLD_START - H, 0)               # 0 = off
    assert inb.is_late_change(OLD_START, OLD_START - 12 * H)                 # default = config (12)


def test_late_change_reply_contract():
    move = inb.late_change_reply("move", "Tuesday, December 8 at 3:00 PM", "90001")
    assert move == MOVE_DEC8
    cancel = inb.late_change_reply("cancel", "Tuesday, December 8 at 3:00 PM", "90001")
    assert cancel == (MOVE_DEC8.replace("can't be moved by phone", "can't be cancelled by phone")
                      .replace("help you with a late change", "help you with a late cancellation")
                      .replace("wants to move", "wants to cancel"))
    assert "\n" not in move and "\n" not in cancel


def test_lookup_reply_without_late_is_unchanged():
    assert inb.format_lookup_reply(ITEMS, 90) == NO_LATE
    assert inb.format_lookup_reply([dict(i, late=False) for i in ITEMS], 90) == NO_LATE


def test_lookup_reply_marks_only_the_late_visit():
    out = inb.format_lookup_reply([dict(ITEMS[0], late=True), dict(ITEMS[1], late=False)], 90)
    assert ("(1) Tuesday, November 3 at 9:00 AM with Clay Simons at our Dana Point clinic (Evaluation) - LATE: starts "
            "within 12 hours, can't be moved or cancelled by phone; (2) Thursday, November 5") in out
    assert out.count("LATE: starts") == 1
    assert "appointment_id=sb-old late=yes | (2)" in out and out.endswith("time=14:30]")
    assert out.count("late=yes") == 1
    assert ("tebra_appointment_id." + LATE_NOTE + " [ids (do not read aloud):") in out


# ─── lookup endpoint ─────────────────────────────────────────────────────────

def _lookup(monkeypatch):
    async def by_patient(pid, start, end, rid="?", **k):
        return {"ok": True, "appointments": [{"tebra_appointment_id": OLD_TID, "appointment_date": "2099-11-03",
                                              "appointment_time_24hr": "09:00", "confirmation_status": "Scheduled"}]}
    monkeypatch.setattr(inb, "call_tebra_get_appointments_by_patient_id", by_patient)
    return _call(inb.inbound_lookup_appointments_v2, {"patient_full_name": "Test Inboundmp"})


def test_lookup_endpoint_marks_late_from_details(monkeypatch, fake):
    _now(monkeypatch, 6 * H)
    out = _lookup(monkeypatch)
    assert " - LATE: starts within 12 hours" in out and "late=yes]" in out and LATE_NOTE in out


def test_lookup_endpoint_no_late(monkeypatch, fake):
    _now(monkeypatch, 12 * H + M)
    out = _lookup(monkeypatch)
    assert "LATE" not in out and "late=yes" not in out


def test_lookup_endpoint_late_from_list_time_when_no_details(monkeypatch, fake):
    async def no_details(tid, la_date=None, rid="?", live_cache=None):
        return None
    monkeypatch.setattr(inb.svc, "appointment_details", no_details)

    async def by_patient(pid, start, end, rid="?", **k):
        return {"ok": True, "appointments": [{"tebra_appointment_id": OLD_TID, "appointment_date": "2026-11-03",
                                              "appointment_time_24hr": "09:00", "confirmation_status": "Scheduled"}]}
    monkeypatch.setattr(inb, "call_tebra_get_appointments_by_patient_id", by_patient)
    monkeypatch.setattr(inb, "_is_upcoming_in_la", lambda a, now: True)
    _now(monkeypatch, 2 * H)
    out = _call(inb.inbound_lookup_appointments_v2, {"patient_full_name": "Test Inboundmp"})
    assert "late=yes" in out
    _now(monkeypatch, 13 * H)
    out = _call(inb.inbound_lookup_appointments_v2, {"patient_full_name": "Test Inboundmp"})
    assert "late=yes" not in out


# ─── reschedule ──────────────────────────────────────────────────────────────

def test_late_reschedule_is_blocked_with_or_without_confirm(monkeypatch, fake):
    _now(monkeypatch, 12 * H)
    late = inb.late_change_reply("move", WHEN, OLD_TID)
    assert _resched() == late
    assert _resched(confirmed=True) == late
    _nothing_written(fake)
    assert fake["exclude"] == []                       # no slot search either


def test_reschedule_just_outside_window_still_works(monkeypatch, fake):
    _now(monkeypatch, 12 * H + M)
    assert _resched().startswith("CONFIRM FIRST")
    assert _resched(confirmed=True).startswith("RESCHEDULED") and len(fake["creates"]) == 1


def test_finished_move_replay_stays_rescheduled_when_now_late(monkeypatch, fake):
    _now(monkeypatch, 24 * H)
    _resched()
    assert _resched(confirmed=True).startswith("RESCHEDULED")
    _now(monkeypatch, 2 * H)
    out = _resched(confirmed=True)
    assert out.startswith("RESCHEDULED") and "repeat" in out and len(fake["creates"]) == 1


def test_supabase_child_path_ahead_of_late_check(monkeypatch, fake):
    async def child(old_id, rid="?"):
        return {"id": "sb-new", "tebra_appointment_id": "99001", "appointment_date": "2026-11-10",
                "appointment_time": "09:00:00", "tebra_provider_id": 3114, "provider_name": "Clay Simons",
                "location": "Dana Point", "visit_type": "evaluation"}
    monkeypatch.setattr(inb.svc, "fetch_rescheduled_child", child)
    _now(monkeypatch, 2 * H)
    out = _resched(confirmed=True)
    assert out.startswith("RESCHEDULED") and "repeat" in out and not fake["creates"]


# ─── cancel ──────────────────────────────────────────────────────────────────

def test_late_cancel_is_blocked_with_or_without_confirm(monkeypatch, fake):
    _now(monkeypatch, 11 * H + 59 * M)
    late = inb.late_change_reply("cancel", WHEN, OLD_TID)
    assert _cancel() == late
    assert _cancel(confirmed=True) == late
    _nothing_written(fake)
    assert OLD_TID not in inb._CANCELLED


def test_already_cancelled_and_late_stays_cancelled(monkeypatch, fake):
    _now(monkeypatch, 24 * H)
    _cancel()
    assert _cancel(confirmed=True).startswith("CANCELLED")
    _now(monkeypatch, 2 * H)
    out = _cancel(confirmed=True)
    assert out.startswith("CANCELLED") and "already" in out


# ─── rollback switch ─────────────────────────────────────────────────────────

def test_hours_zero_turns_rule_off(monkeypatch, fake):
    monkeypatch.setattr(inb, "LATE_CHANGE_HOURS", 0.0)
    _now(monkeypatch, H)
    assert _resched().startswith("CONFIRM FIRST")
    assert _cancel().startswith("CONFIRM FIRST")


def test_env_override(monkeypatch):
    from app.core import config
    try:
        monkeypatch.setenv("LATE_CHANGE_HOURS", "2")
        assert importlib.reload(config).LATE_CHANGE_HOURS == 2.0
        monkeypatch.setenv("LATE_CHANGE_HOURS", "")          # empty value = default, not a crash
        assert importlib.reload(config).LATE_CHANGE_HOURS == 12.0
        monkeypatch.delenv("LATE_CHANGE_HOURS")
        assert importlib.reload(config).LATE_CHANGE_HOURS == 12.0
    finally:
        monkeypatch.undo()
        importlib.reload(config)


# ─── inbound-caller-lookup (first tool of the call) ──────────────────────────

CALLER_MARK = (" - LATE: starts within 12 hours, can't be moved or cancelled by phone; call "
               "inbound_lookup_appointments_v2 before any transfer or callback about it")


def _caller_lookup(monkeypatch, appt_date="2026-11-03", appt_time="09:00:00"):
    import json
    from app.api import leads as leads_api

    async def no_leads(variants):
        return []

    async def appts(variants):
        return [{"id": "sb-old", "tebra_appointment_id": OLD_TID, "appointment_date": appt_date,
                 "appointment_time": appt_time, "location": "Dana Point", "service": "Physical Therapy",
                 "status": "scheduled", "patient_name": "Pat Sample"}]
    monkeypatch.setattr(leads_api, "_fetch_leads_by_phone", no_leads)
    monkeypatch.setattr(leads_api, "_fetch_upcoming_appointments_by_phone", appts)
    return json.loads(_call(leads_api.inbound_caller_lookup, {}))["message"]


def test_caller_lookup_marks_late_next_visit(monkeypatch):
    _now(monkeypatch, 12 * H)
    msg = _caller_lookup(monkeypatch)
    assert msg == "Returning caller Pat. Upcoming visit on 2026-11-03 at 09:00 at Dana Point" + CALLER_MARK + "."


def test_caller_lookup_not_late_is_unchanged(monkeypatch):
    _now(monkeypatch, 12 * H + M)
    assert _caller_lookup(monkeypatch) == "Returning caller Pat. Upcoming visit on 2026-11-03 at 09:00 at Dana Point."
    assert "LATE" not in _caller_lookup(monkeypatch, appt_time=None)     # bad / missing time: no mark, no crash
