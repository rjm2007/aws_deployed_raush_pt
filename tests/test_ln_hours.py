"""Laguna Niguel final hours (user-confirmed Dec 18 2026, client website):
Mon-Thu 7 AM-7 PM, Fri 7 AM-6 PM, Sat 8 AM-5 PM, Sun closed. Other clinics unchanged."""
import json
from datetime import date, datetime
from pathlib import Path

from app.utils.availability_engine import open_slots
from app.utils.time_utils import (
    CLINIC_TZ, format_location_hours, generate_all_slots, get_location_hours, is_valid_clinic_slot,
)

APP = Path(__file__).resolve().parents[1] / "app"
TODAY = date(2030, 3, 4)                          # Monday; the dates below are that week
THU, FRI, SAT, SUN = "2030-03-07", "2030-03-08", "2030-03-09", "2030-03-10"
LN = "Laguna Niguel"


def h(d, loc=LN):
    return get_location_hours(d, loc, today=TODAY)


def test_ln_hours_by_day():
    assert h(THU) == (7 * 60, 19 * 60)
    assert h(FRI) == (7 * 60, 18 * 60)
    assert h(SAT) == (8 * 60, 17 * 60)
    assert h(SUN) is None


def test_other_clinics_unchanged():
    assert h(FRI, "Dana Point") == (7 * 60, 19 * 60) and h(SAT, "Dana Point") is None
    assert h(FRI, "Mission Viejo") == (7 * 60, 17 * 60) and h(SAT, "Mission Viejo") is None
    assert h(FRI, "Fort Fitness - Laguna Hills") == (8 * 60, 13 * 60)
    assert h(SAT, "Fort Fitness - Laguna Hills") == (8 * 60, 13 * 60)


def test_v1_slot_helpers_friday_6pm_saturday_5pm():
    fri, sat, thu = generate_all_slots(FRI, LN), generate_all_slots(SAT, LN), generate_all_slots(THU, LN)
    assert fri[0] == (7, 0) and fri[-1] == (17, 30)
    assert sat[0] == (8, 0) and sat[-1] == (16, 30)
    assert thu[-1] == (18, 30)
    assert is_valid_clinic_slot(FRI, LN, 17, 30) and not is_valid_clinic_slot(FRI, LN, 18, 0)
    assert is_valid_clinic_slot(SAT, LN, 16, 30) and not is_valid_clinic_slot(SAT, LN, 17, 0)
    assert format_location_hours(FRI, LN) == "7:00 AM to 6:00 PM"
    assert format_location_hours(SAT, LN) == "8:00 AM to 5:00 PM"


def _engine(date_s, start, end, duration=60):
    clin = [{"tebra_provider_id": 5490, "full_name": "Test Clinician", "gender": "male", "bookable": True, "active": True}]
    wd = datetime.strptime(date_s, "%Y-%m-%d").weekday()
    hours = [{"tebra_provider_id": 5490, "tebra_location_id": 1, "weekday": wd, "start_time": start, "end_time": end}]
    slots = open_slots(clinicians=clin, hours=hours, time_off=[], bookings=[], duration=duration,
                       start_date=date_s, end_date=date_s, location_id=1, location_label=LN,
                       now=datetime(2030, 3, 4, 6, 0, tzinfo=CLINIC_TZ))
    return [s.time_24 for s in slots]


def test_engine_friday_closes_6pm_even_with_old_19_row():
    t = _engine(FRI, "07:00:00", "19:00:00")              # row not migrated yet: clipped to clinic hours
    assert t[0] == "07:00" and t[-1] == "17:00"           # 60-min eval ends 18:00
    assert _engine(FRI, "07:00:00", "18:00:00", 45)[-1] == "17:00"   # 45-min follow-up: 17:15 not on grid


def test_engine_saturday_8_to_5_with_new_row():
    t = _engine(SAT, "08:00:00", "17:00:00")
    assert t[0] == "08:00" and t[-1] == "16:00"
    assert _engine(SAT, "08:00:00", "14:00:00")[-1] == "13:00"   # old 8-14 row still limits until 012 is applied


def test_sms_facts_and_prompt_say_new_ln_hours():
    facts = (APP / "sms_agent" / "clinic_facts.md").read_text()
    prompt = (APP / "sms_agent" / "prompt.md").read_text()
    assert "Laguna Niguel: Monday–Thursday 7 AM–7 PM; Friday 7 AM–6 PM; every Saturday 8 AM–5 PM." in facts
    assert "Laguna Niguel is open every Saturday, 8 AM–5 PM." in facts
    assert "Open every Saturday morning" not in facts
    assert "same hours" not in facts                      # DP/MV Saturday 8-2 is no longer 'same' as LN
    assert "Laguna Niguel and Dana Point have evening times until 7 PM" not in facts
    assert "Laguna Niguel is open every Saturday 8 AM to 5 PM" in prompt and "8 to 2" not in prompt
    for line in facts.splitlines():                       # no line pairs LN with a 2 PM close
        if "Laguna Niguel" in line and "2 PM" in line:
            assert "Dana Point and Mission Viejo" in line or "Those two" in line, line


def test_faq_seed_files_say_new_ln_hours():
    root = APP.parent / "sql"
    for name in ("clinic_faq.sql", "clinic_faq_rows.json"):
        s = (root / name).read_text()
        if name.endswith(".json"):
            s = "\n".join(r["answer"] for r in json.loads(s))
        assert "Saturday morning" not in s and "every Saturday, 8 AM–2 PM" not in s, name
        assert "every Saturday 8 AM–5 PM" in s and "Friday 7 AM–6 PM" in s, name
