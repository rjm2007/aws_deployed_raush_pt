"""Placeholder lead rename (Dec 10 2026): "Text from ***1234" -> "Unknown texter ***1234".
New rows use the new prefix; rows made with the OLD prefix must still be skipped by the voice caller lookup
and by context.is_placeholder (no metadata needed)."""

import json

import pytest

from app.db import leads as db_leads
from app.sms_agent import context as C
from app.sms_agent import pipeline
from app.sms_agent import tools as T
from tests.test_sms_pipeline import PHONE, T0, env, run  # noqa: F401
from tests.test_sms_round3_ea import _lead_row, _voice_lookup

OLD = "Text from ***0123"
NEW = "Unknown texter ***0123"


def test_constant_values():
    assert db_leads.PLACEHOLDER_NAME_PREFIX == "Unknown texter ***"
    assert db_leads.OLD_PLACEHOLDER_NAME_PREFIXES == ("Text from ***",)
    assert db_leads.PLACEHOLDER_NAME_PREFIXES == ("Unknown texter ***", "Text from ***")
    assert C.PLACEHOLDER_NAME_PREFIXES == db_leads.PLACEHOLDER_NAME_PREFIXES
    assert T.PLACEHOLDER_NAME_PREFIX == db_leads.PLACEHOLDER_NAME_PREFIX


def test_new_rows_use_new_prefix():
    a = pipeline.placeholder_lead_row(PHONE, "x", T0.isoformat())
    b = T.placeholder_row(PHONE, {"reason": "x", "at": T0.isoformat()})
    assert a["full_name"] == NEW and b["full_name"] == NEW


@pytest.mark.parametrize("name,want", [
    (NEW, True), (OLD, True), ("Jane Doe", False), ("", False), (None, False),
    ("Unknown", False), ("Text from mom", False),
])
def test_is_placeholder_name(name, want):
    assert db_leads.is_placeholder_name(name) is want
    assert C.is_placeholder({"full_name": name, "metadata": {}}) is want


@pytest.mark.parametrize("stub", [OLD, NEW])
def test_voice_lookup_skips_both_prefixes(env, stub):
    _lead_row(env, name="Jane Doe")
    env.db.rows("leads").append({"id": "P1", "phone": PHONE, "full_name": stub, "metadata": {},
                                 "updated_at": "2026-12-11T00:00:00+00:00", "queue_status": "manual_follow_up"})
    res = _voice_lookup()
    dumped = json.dumps(res)
    assert res["found"] is True and res["candidate_names"] == ["Jane Doe"] and res["lead_id"] == "L1"
    assert "Text from" not in dumped and "Unknown texter" not in dumped


@pytest.mark.parametrize("stub", [OLD, NEW])
def test_voice_lookup_only_placeholder_same_as_no_lead(env, stub):
    empty = _voice_lookup()
    env.db.rows("leads").append({"id": "P1", "phone": PHONE, "full_name": stub, "metadata": {},
                                 "updated_at": "2026-12-11T00:00:00+00:00", "queue_status": "manual_follow_up"})
    assert _voice_lookup() == empty
