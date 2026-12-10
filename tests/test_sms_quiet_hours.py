"""Quiet hours 21:00-08:00 America/Los_Angeles across DST (U12) + emergency detection (U13)."""

from datetime import datetime, timezone

import pytest

from app.core import config as cfg
from app.sms_agent import quiet_hours as qh


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(cfg, "SMS_QUIET_START", 21)
    monkeypatch.setattr(cfg, "SMS_QUIET_END", 8)


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


@pytest.mark.parametrize("now,quiet", [
    # Nov 1 2026: DST ends at 02:00 -> PST (UTC-8). 07:59 PST = 15:59 UTC; 08:00 PST = 16:00 UTC
    (utc(2026, 11, 1, 15, 59), True),
    (utc(2026, 11, 1, 16, 0), False),
    # day before (still PDT, UTC-7): 08:00 PDT = 15:00 UTC
    (utc(2026, 10, 31, 14, 59), True),
    (utc(2026, 10, 31, 15, 0), False),
    # Mar 8 2026: DST starts -> PDT (UTC-7). 07:59 PDT = 14:59 UTC; 08:00 = 15:00 UTC
    (utc(2026, 3, 8, 14, 59), True),
    (utc(2026, 3, 8, 15, 0), False),
    # 20:59 vs 21:00 PST (Dec): 04:59 / 05:00 UTC next day
    (utc(2026, 12, 10, 4, 59), False),
    (utc(2026, 12, 10, 5, 0), True),
])
def test_u12_in_quiet_hours_dst(now, quiet):
    assert qh.in_quiet_hours(now) is quiet


def test_u12_next_release_crosses_dst():
    # 23:00 PDT Oct 31 (06:00 UTC Nov 1) -> 08:00 PST Nov 1 = 16:00 UTC
    assert qh.next_release_utc(utc(2026, 11, 1, 6, 0)) == utc(2026, 11, 1, 16, 0)
    # 23:00 PST Mar 7 (07:00 UTC Mar 8) -> 08:00 PDT Mar 8 = 15:00 UTC
    assert qh.next_release_utc(utc(2026, 3, 8, 7, 0)) == utc(2026, 3, 8, 15, 0)
    # 03:00 PST (after midnight) -> same day 08:00
    assert qh.next_release_utc(utc(2026, 12, 10, 11, 0)) == utc(2026, 12, 10, 16, 0)
    # daytime -> now
    t = utc(2026, 12, 10, 20, 0)
    assert qh.next_release_utc(t) == t


@pytest.mark.parametrize("text", ["I have chest pain", "can't breathe", "my dad passed out", "I think it's a stroke",
                                  "call 911", "this is an emergency", "I want to kill myself"])
def test_u13_emergency_detected(text):
    assert qh.looks_like_emergency(text)


@pytest.mark.parametrize("text", ["my knee hurts", "non-emergency question about hours", "call me at 9499115555",
                                  "can I book for 9:11?", "", None])
def test_u13_not_emergency(text):
    assert not qh.looks_like_emergency(text)


# ─── round 2: emergency regex both ways (breaker #3 / #4), real PT-style texts ───

EMERGENCY_YES = [
    "I want to hurt myself", "I don't want to live anymore", "I’m thinking about ending it all",
    "my chest hurts really bad and my left arm is numb", "I fell and I can't get up, my hip might be broken",
    "can't feel my legs since I woke up", "I have crushing chest pain and can't breathe",
    "I want to kill myself", "I'm going to take my own life", "dont want to be alive",
    "I think my dad is having a stroke", "her face is drooping and her speech is slurred",
    "my arm went numb and my chest feels tight", "please call 911", "I need 911", "this is an emergency",
    "it's an emergency, my mom passed out", "I had chest pain last year but now my chest hurts again",
    "my chest pain started 10 minutes ago", "I've had chest pain for an hour",
    "my husband fainted and won't wake up", "he's having a seizure", "I think I'm having a heart attack",
    "short of breath and dizzy", "I'm suicidal", "I overdosed on my pain pills",
]
EMERGENCY_NO = [
    "I was in the emergency room last month, now I need PT for my knee",
    "My new cell is 714 911 2345, please use that",
    "I had chest pain last year, the cardiologist cleared me, can I still do PT?",
    "Is there an emergency contact form I need to fill out?",
    "broke my wrist last year", "ER sent me to PT", "my knee is killing me", "I hurt myself at the gym",
    "I had a stroke 2 years ago and need PT", "stroke rehab, do you do that?", "I'm recovering from a heart attack",
    "my dad had a heart attack, he needs cardiac rehab", "history of seizures, is PT safe?",
    "call me at 714 911 2345", "my back pain is killing me after the car accident",
    "went to the emergency room after my fall last week", "my arm is numb after the nerve block",
    "I fell last month and hurt my hip", "my emergency contact is my wife",
    "I passed out 3 years ago during a run, cleared now", "in case of emergency who do I call",
    "do you take emergency walk-ins?", "I'm a stroke survivor looking for PT", "what is 911 for",
    "emergency", "911",
]


@pytest.mark.parametrize("text", EMERGENCY_YES)
def test_round2_emergency_yes(text):
    assert qh.looks_like_emergency(text)


@pytest.mark.parametrize("text", EMERGENCY_NO)
def test_round2_emergency_no(text):
    assert not qh.looks_like_emergency(text)
