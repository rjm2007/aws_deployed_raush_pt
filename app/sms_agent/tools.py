"""
Elliot-by-text tools (Layer 3). The booking tools call the existing v2 endpoint functions IN-PROCESS with a
fake request whose body is Vapi-shaped (same pattern as tests/test_inbound_v2.py), so every hard rule
(two-step CONFIRM FIRST, 12h rule, owner check, idempotency, live Tebra check) is the same code as voice.

  TOOL_SCHEMAS                       OpenAI function-tool list (no phone / lead_id args, ever)
  dispatch(name, args, ctx, rid)  -> ToolOut(text, side_effect, needs_staff)   never raises

Body: {"message": {"toolCalls": [{"id": "sms-<uuid8>", "function": {"name", "arguments"}}],
                   "call": {"type": "inboundPhoneCall", "customer": {"number": <texter E.164>}}}}
No call.id -> booking confirmation texts go out right away (no end-of-call webhook for SMS).
"""

from __future__ import annotations

import contextvars
import importlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from app.api import booking_v2 as v2
from app.api import booking_v2_inbound as v2_inb
from app.api.leads import _phone_digits_variants
from app.core.config import FRONT_DESK_PHONE, SUPABASE_PRACTICE_ID
from app.core.logger import logger
from app.db import leads as db_leads
from app.utils.log_safe import mask_phone
from app.utils.names import clean_person_name

from app.sms_agent.context import PHONE_LEAD_COLS, Ctx, is_placeholder
from app.sms_agent.turn_checks import foreign_script

try:                                     # E-A owns flags.py (R10); never block a reply on a missing helper
    from app.sms_agent.flags import flag_lock, merge_staff_reason
except ImportError:                      # pragma: no cover - old build
    import contextlib

    def merge_staff_reason(old, new):
        return new

    def flag_lock(phone):
        return contextlib.nullcontext()

PLACEHOLDER_NAME_PREFIX = getattr(db_leads, "PLACEHOLDER_NAME_PREFIX", "Unknown texter ***")


# ─── M1 (Dec 10): SMS offers must not expire a minute later ───────────────────
# Voice offers start at now + BOOKING_LEAD_MINUTES; a texter answers minutes later, so the first offer was gone at
# the next text ("11:00 offered at 10:00, gone at 10:01"). SMS availability checks offer from now + lead + 15 min, so
# an offer is still bookable for ~15 min (the create call keeps the normal lead + live Tebra check). Done with a
# ContextVar read by a wrapper on booking_v2_service.open_slots: unset (every voice request) = unchanged.
SMS_OFFER_EXTRA_LEAD_MINUTES = 15
SMS_OFFER_EXTRA_LEAD: contextvars.ContextVar[int] = contextvars.ContextVar("sms_offer_extra_lead", default=0)
_SLOT_HOOK: dict = {}


def _install_slot_hook() -> None:
    """Idempotent: does nothing when the current svc.open_slots (or anything it wraps) is already this hook."""
    from app.core.config import BOOKING_LEAD_MINUTES
    from app.services import booking_v2_service as svc
    f = svc.open_slots
    while f is not None:
        if getattr(f, "_sms_slot_hook", False):
            return
        f = getattr(f, "__wrapped__", None)
    orig = svc.open_slots

    def open_slots(*a, **kw):
        extra = SMS_OFFER_EXTRA_LEAD.get()
        if extra:
            kw["lead_minutes"] = int(kw.get("lead_minutes", BOOKING_LEAD_MINUTES)) + extra
        return orig(*a, **kw)

    open_slots.__wrapped__ = orig
    open_slots._sms_slot_hook = True
    svc.open_slots = open_slots
    _SLOT_HOOK["open_slots"] = open_slots


@dataclass
class ToolOut:
    text: str
    side_effect: bool = False
    needs_staff: str | None = None
    opt_out: bool = False          # texter asked (in words) to stop texts/calls -> pipeline opts the phone out


def _db(name: str):
    try:
        return importlib.import_module(f"app.db.{name}")
    except ImportError:
        return None


# ─── schemas ─────────────────────────────────────────────────────────────────

_S = {"type": "string"}
_VISIT = {"type": "string", "enum": ["evaluation", "follow_up"],
          "description": "evaluation (new problem, 60 min, default) or follow_up (45 min)"}
_CONFIRMED = {"type": "boolean", "description": "Leave out on the first call (returns CONFIRM FIRST). "
                                               "true only after the texter's clear yes to the read-back."}


def _fn(name: str, desc: str, props: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required or [],
                       "additionalProperties": False}}}


TOOL_SCHEMAS: list[dict] = [
    _fn("check_availability_v2",
        "Real open times (2-3 options with clinician, day, time and an ids tag). Call it BEFORE offering, "
        "naming or confirming any time; never offer times from memory. Location and service default to the "
        "lead's record; no preference = the earliest openings.",
        {"location": {"type": "string", "description": "Laguna Niguel, Dana Point or Mission Viejo"},
         "service": {"type": "string", "description": "e.g. Physical Therapy, Pelvic Health"},
         "visit_type": _VISIT,
         "clinician_name": {"type": "string", "description": "Named therapist; leave out for anyone / earliest"},
         "gender": {"type": "string", "enum": ["any", "male", "female"],
                    "description": "Therapist gender, only if the texter asked for one"},
         "date": {"type": "string", "description": "Specific day YYYY-MM-DD"},
         "time": {"type": "string", "description": "Wanted start HH:MM 24h"},
         "date_from": {"type": "string", "description": "Range start YYYY-MM-DD"},
         "date_to": {"type": "string", "description": "Range end YYYY-MM-DD"},
         "part_of_day": {"type": "string", "enum": ["morning", "afternoon", "evening"]}}),
    _fn("create_appointment_v2",
        "Book a new visit the texter picked from a check_availability_v2 result in this thread. Two calls: first "
        "without confirmed (returns CONFIRM FIRST, books nothing), then, in your NEXT turn after their clear yes, "
        "the same arguments plus confirmed true.",
        {"name": {"type": "string", "description": "Patient first and last name"},
         "location": _S, "service": _S, "visit_type": _VISIT,
         "clinician_id": {"type": "integer", "description": "From the ids tag"},
         "date": {"type": "string", "description": "YYYY-MM-DD from the ids tag"},
         "time": {"type": "string", "description": "HH:MM from the ids tag"},
         "gender": {"type": "string", "enum": ["male", "female"], "description": "Patient gender if they said it"},
         "confirmed": _CONFIRMED},
        ["name", "clinician_id", "date", "time"]),
    _fn("reschedule_appointment_v2",
        "Move the texter's upcoming visit to a time from check_availability_v2 (two calls: first without confirmed "
        "-> CONFIRM FIRST; after their clear yes, same arguments plus confirmed true). Same clinician unless they ask.",
        {"tebra_appointment_id": {"type": "string", "description": "From CONTEXT visits or lookup_visits"},
         "new_date": {"type": "string", "description": "YYYY-MM-DD from check_availability_v2"},
         "new_time": {"type": "string", "description": "HH:MM from check_availability_v2"},
         "patient_full_name": _S,
         "clinician_id": {"type": "integer", "description": "From check_availability_v2; leave out = same clinician"},
         "location": _S, "visit_type": _VISIT, "confirmed": _CONFIRMED},
        ["tebra_appointment_id", "new_date", "new_time"]),
    _fn("cancel_appointment_v2",
        "Cancel the texter's own upcoming visit (two calls: first without confirmed -> CONFIRM FIRST; after their "
        "clear yes, same arguments plus confirmed true).",
        {"tebra_appointment_id": _S, "patient_full_name": _S, "confirmed": _CONFIRMED},
        ["tebra_appointment_id"]),
    _fn("lookup_visits",
        "The texter's upcoming visits from the booking system, with the ids needed to move or cancel. Only when "
        "CONTEXT has no upcoming visit for them.",
        {"patient_full_name": {"type": "string", "description": "First and last name of the patient"}}),
    _fn("save_contact",
        "Create the contact record for a new person (UNKNOWN contact) once you have their first AND last name "
        "(always, even if they don't book). Never for a known lead.",
        {"full_name": {"type": "string", "description": "First and last name"},
         "reason": {"type": "string", "description": "Reason or pain area"},
         "location": {"type": "string", "description": "Preferred clinic"},
         "service": {"type": "string", "description": "e.g. Physical Therapy"},
         "referral": {"type": "string", "description": "Doctor referral yes/no/details"},
         "insurance": {"type": "string", "description": "Insurance plan or cash"}},
        ["full_name"]),
    _fn("log_outcome",
        "Once per settled topic (booked, moved, cancelled, handed to staff, not interested): the outcome for the "
        "dashboard. Not after every message.",
        {"crm_status": {"type": "string", "enum": ["complete", "manual_follow_up", "not_interested"]},
         "summary": {"type": "string", "description": "What they wanted and what happened, plus 'Asked about: ...'. "
                                                      "Start with 'DO NOT CALL/TEXT:' or 'LATE CHANGE:' when that applies."}},
        ["crm_status", "summary"]),
    _fn("handoff_to_staff",
        "Flag this texter for the front desk (they call back Mon-Fri 7 AM-7 PM Pacific): billing, complaints, "
        "a person asked for, under 18, another language, late changes, callbacks.",
        {"reason": {"type": "string", "description": "Short reason, e.g. billing, wants a person, under 18, LATE CHANGE ..."},
         "best_time": {"type": "string", "description": "Best time to call them, if given"},
         "summary": {"type": "string", "description": "What staff needs to know"}},
        ["reason"]),
]
TOOL_NAMES = [t["function"]["name"] for t in TOOL_SCHEMAS]

# Never forwarded from the model: the texter's own number is the only phone, lead_id is decided in code.
_DROP_KEYS = {"phone", "lead_id", "patient_phone", "caller", "number"}


# ─── voice wording -> text wording (unit-tested) ─────────────────────────────

_LATE_VOICE = ("I'm sorry, but changes aren't permitted within 12 hours of your appointment start time, because that time "
               "was reserved exclusively for you, and late change or cancellation charges will apply. You're welcome to "
               "keep your appointment, or our front desk can help you with a late ")
_LATE_SMS = ("I'm sorry, changes aren't permitted within 12 hours of your visit because that time was reserved exclusively "
             "for you, and late change or cancellation charges will apply. Would you like to keep it, or have our front "
             "desk help with a late ")
_WORDING: list[tuple[str, str]] = [
    # the voice late-change quote + a visit recap is > 320 chars -> the output cap cut off the question (real run)
    (_LATE_VOICE + "change.\"", _LATE_SMS + "change?\" (send it as the whole text)"),
    (_LATE_VOICE + "cancellation.\"", _LATE_SMS + "cancellation?\" (send it as the whole text)"),
    (f" (front desk number {FRONT_DESK_PHONE})", ""),
    (f" (or they can call {FRONT_DESK_PHONE})", ""),
    (f" at {FRONT_DESK_PHONE}", ""),
    (f", or {FRONT_DESK_PHONE} for", ", or the front desk for"),
    ("At the end call update_inbound_status with crm_status manual_follow_up and a summary",
     "Then call handoff_to_staff with a summary"),
    ("call update_inbound_status with crm_status manual_follow_up", "call handoff_to_staff"),
    ("update_inbound_status with crm_status manual_follow_up", "handoff_to_staff"),
    ("call update_lead with outcome front_desk", "call handoff_to_staff"),
    ("update_lead with outcome front_desk", "handoff_to_staff"),
    ("The lead is already marked for front-desk follow-up.", "Then call handoff_to_staff and note what they need."),
    ("Shall I transfer you to our front desk?\" and wait. If yes, use transfer_to_front_desk. If no, say \"No problem, "
     "our team will follow up with you shortly.\" and call handoff_to_staff; don't transfer. If the transfer isn't "
     "possible, call handoff_to_staff and tell them the front desk will call them back.",
     "Want our front desk to call you to set it up?\" If yes, ask the best time and call handoff_to_staff."),
    ("TRANSFER:", "TOO FAR OUT:"),
    ("(transfer during phone hours, otherwise a callback)", "(a front desk callback)"),
    ("for later dates use transfer_to_front_desk", "for later dates the front desk will call them back (call handoff_to_staff)"),
    ("use transfer_to_front_desk", "call handoff_to_staff"),
    ("transfer_to_front_desk", "handoff_to_staff"),
    ("update_inbound_status", "log_outcome"),
    ("update_lead", "log_outcome"),
    ("inbound_lookup_appointments_v2", "lookup_visits"),
    ("end-of-call summary", "log_outcome summary"),
    ("At the end call", "Then call"),
    ("end the call politely", "wrap up politely"),
    ("on this call", "on this number"),
    ("this call", "this chat"),
    ("by phone", "by text"),
    ("do not read aloud", "do not text these"),
    ("Read it back and ask:", "Text it back and ask:"),
    ("Say:", "Text:"),
    ("Say \"", "Text \""),
    ("Ask them to spell both", "Ask them to type both"),
    ("Ask them to spell their", "Ask them to type their"),
]
_CALLER_RE = re.compile(r"\bcaller(s?)\b", re.IGNORECASE)


def sms_wording(text: str) -> str:
    """Tool replies were written for the voice agent: rewrite hand-off / transfer / caller wording for texting."""
    out = str(text or "")
    for a, b in _WORDING:
        out = out.replace(a, b)
    out = _CALLER_RE.sub(lambda m: ("Texter" if m.group(0)[0].isupper() else "texter") + m.group(1), out)
    out = re.sub(r"\btransfer\b", "callback", out)
    out = out.replace(FRONT_DESK_PHONE, "the front desk")
    return " ".join(out.split())


# ─── in-process call of an existing v2 endpoint ──────────────────────────────

class _SmsReq:
    """Just enough of starlette's Request for the v2 endpoints: they only `await request.json()`."""

    def __init__(self, body: dict):
        self._body = body

    async def json(self):
        return self._body


def vapi_body(name: str, args: dict, phone: str) -> dict:
    return {"message": {
        "toolCalls": [{"id": f"sms-{uuid4().hex[:8]}", "function": {"name": name, "arguments": args}}],
        "call": {"type": "inboundPhoneCall", "customer": {"number": phone}}}}


async def call_endpoint(fn, name: str, args: dict, phone: str) -> str:
    resp = await fn(_SmsReq(vapi_body(name, args, phone)))
    return json.loads(resp.body)["results"][0]["result"]


def _clean_args(args: dict | None) -> dict:
    return {k: v for k, v in (args or {}).items()
            if k not in _DROP_KEYS and v is not None and v != ""}


def _first(name) -> str:
    return (clean_person_name(str(name or ""))[1] or "").lower()


def _name_key(name) -> tuple[str, str] | None:
    """(first, last) lower-case, or None without both parts. Middle names / spacing / case don't matter."""
    parts = [p.strip(".,").lower() for p in str(name or "").split() if p.strip(".,")]
    return (parts[0], parts[-1]) if len(parts) >= 2 else None


def _newest(leads: list[dict]) -> dict:
    return max(leads, key=lambda l: str(l.get("created_at") or l.get("updated_at") or ""))


def lead_for_booking(ctx: Ctx, name_arg) -> str | None:
    """lead_id to mark booked: only when EVERY (real) lead on this number has the booking name's first name
    (one lead, or the same person's duplicate form rows -> the newest). Family / other names -> None."""
    fn = _first(name_arg)
    if not fn or not ctx.leads:
        return None
    if any(_first(l.get("full_name")) != fn for l in ctx.leads):
        return None
    return _newest(ctx.leads).get("id")


def booking_name_on_file(ctx: Ctx, name_arg) -> str | None:
    """The active lead's full name when the model sent no name or only that lead's first name. Pure."""
    lead = ctx.active_lead or {}
    full = " ".join(str(lead.get("full_name") or "").split())
    if ctx.multiple_matches or _name_key(full) is None or is_placeholder(lead):
        return None
    if str(name_arg or "").strip() and _first(name_arg) != _first(full):
        return None
    return full


def _target_leads(ctx: Ctx) -> list[dict]:
    """Leads a status / outcome write applies to: every lead with the active person's first name (duplicate rows
    of the same person all get it, not only leads[0]). No active person (shared phone, not yet known) -> []."""
    if not ctx.active_lead:
        return []
    fn = _first(ctx.active_lead.get("full_name"))
    rows = [l for l in ctx.leads if fn and _first(l.get("full_name")) == fn] or [ctx.active_lead]
    if not any(l.get("id") == ctx.active_lead.get("id") for l in rows):
        rows.append(ctx.active_lead)
    seen, out = set(), []
    for l in rows:
        if l.get("id") and l["id"] not in seen:
            seen.add(l["id"])
            out.append(l)
    return out


def _is_booked(ctx: Ctx, lead: dict) -> bool:
    if lead.get("lead_outcome") == "booked":
        return True
    act = ctx.active_lead or {}
    return act.get("id") == lead.get("id") and act.get("lead_outcome") == "booked"


def _staff_from_text(text: str) -> str | None:
    t = text.lower()
    if "do not say it is" in t or "do not say it was" in t or "can't reach the calendar" in t:
        return "booking system problem: front desk must finish the request"
    return None


_SUCCESS = ("BOOKED", "RESCHEDULED", "CANCELLED")


# ─── privacy: whose visits may this texter see / change (#15) ────────────────
# ids from a name-checked lookup on THIS phone (in memory; ONE uvicorn worker). Lets the "yes" in the next text
# finish a two-step cancel/reschedule without a second Tebra lookup. Restart -> the model looks them up again.
_LOOKUP_TTL_S = 2 * 3600
_LOOKUP_IDS: dict[str, dict[str, float]] = {}       # phone -> {tebra_appointment_id: expires_monotonic}
_VERIFIED_NAMES: dict[str, dict[tuple, float]] = {}  # phone -> {(first, last): expires} (Tebra: name has this phone)
_ID_RE = re.compile(r"(?:tebra_appointment_id=|tebra_id:)\s*([\w-]+)")

REFUSE_NAME_TEXT = ("NOT ALLOWED: visits under that name can't be shared or changed by text from this number. Text "
                    "exactly: \"I can't share or change visits by text for that name, but our front desk will call "
                    "the number on file.\" Do not look it up again and do not call handoff_to_staff (already done).")
REFUSE_NAME_STAFF = "texter asked about / to change visits under a name not on file for this number"
SAVE_FIRST_TEXT = ("SAVE CONTACT FIRST: nothing was booked. Ask for their first and last name (never guess one), call "
                   "save_contact, then call create_appointment_v2 again without confirmed.")
NEED_NAME_TEXT = ("NEED NAME: nothing was booked. Ask for the patient's first and last name (one question), then call "
                  "create_appointment_v2 again without confirmed.")
BAD_NAME_TEXT = ("NEED REAL NAME: nothing was booked. That is not a person's name. Ask them once for their first and "
                 "last name, call save_contact with it, then call create_appointment_v2 again without confirmed. "
                 "Never book under a made-up or placeholder name.")
# H7: words that are never a person's name (a past-only patient was booked as "Existing patient")
_PLACEHOLDER_WORDS = {"existing", "patient", "new", "unknown", "texter", "customer", "client", "lead", "person",
                      "user", "caller", "test", "n/a", "none", "no", "valued", "dear", "one", "two", "three", "four",
                      "1st", "2nd", "3rd", "null", "anonymous", "placeholder", "returning",
                      "the", "a", "mr", "mrs", "ms", "dr", "sir", "maam", "guest", "friend", "self", "me", "myself",
                      "member", "visitor", "someone", "somebody", "name", "first", "last", "unknown."}


# words that never appear in a real name ("[name not provided]", "Name TBD", "No Name")
# ("na" alone is NOT here: "Na Kim" / "Lee Na" are real names; only "N/A" is refused, fix round 2 F8)
_NOT_A_NAME = {"provided", "tbd", "pending", "missing", "null", "none", "unknown", "placeholder", "n/a",
               "texter", "notprovided", "anonymous"}
# well-known stand-in names (fix round 2 F8)
_FAKE_FULL_NAMES = {"john doe", "jane doe", "john q public", "jane q public", "joe bloggs", "john smith doe",
                    "first last", "firstname lastname", "first name last name", "test test", "no name", "your name",
                    "full name", "patient name", "valued customer", "dear patient", "dear customer"}


def bad_booking_name(name) -> bool:
    """True for a name we must never book under: empty, one word, a placeholder ("Existing patient", "Patient",
    "Unknown texter ***1234", "New client") or no letters."""
    full = " ".join(str(name or "").split())
    if not full or full.startswith(PLACEHOLDER_NAME_PREFIX) or full.startswith("Text from ***"):
        return True
    parts = [p.strip(".,").lower() for p in full.split() if p.strip(".,")]
    if len(parts) < 2:
        return True
    # every part must look like a name word: letters (any alphabet) with ' - . inside; "[name", "123", "x@y" are not
    if any(not re.fullmatch(r"[^\W\d_](?:[^\W\d_]|['’.-])*", p) for p in parts):
        return True
    if any(p in _NOT_A_NAME for p in parts) or " ".join(parts) in _FAKE_FULL_NAMES:
        return True
    return all(p in _PLACEHOLDER_WORDS for p in parts) or (
        parts[0] in _PLACEHOLDER_WORDS and parts[-1] in _PLACEHOLDER_WORDS)


def create_precheck(ctx: Ctx, a: dict):
    """Shared by the real wrapper and the sandbox (H7). -> ToolOut to answer with, or None to go on (a["name"] may
    be filled with the lead's full name on file).
      - no lead on this number and no upcoming visit (a new texter OR a past-only patient): the contact must be
        saved first (save_contact with the first + last name the texter typed)
      - no full name sent: the active lead's full name on file (first name matches), else ask
      - a placeholder / one-word name ("Existing patient", "Patient", "Unknown"): never booked"""
    if not ctx.leads and not ctx.upcoming:
        return ToolOut(SAVE_FIRST_TEXT)
    if _name_key(a.get("name")) is None:
        full = booking_name_on_file(ctx, a.get("name"))
        if not full:
            return ToolOut(NEED_NAME_TEXT)
        a["name"] = full
    if foreign_script(a.get("name")):
        return ToolOut(LATIN_NAME_TEXT)
    if bad_booking_name(a.get("name")):
        return ToolOut(BAD_NAME_TEXT)
    return None


UNKNOWN_ID_TEXT = ("NOT FOUND: that visit id isn't one of this texter's visits. Call lookup_visits with their first and "
                   "last name first, then use the tebra_appointment_id from its ids tag.")


def _remember(store: dict, phone: str, key) -> None:
    now = time.monotonic()
    bucket = {k: t for k, t in store.get(phone, {}).items() if t > now}
    bucket[key] = now + _LOOKUP_TTL_S
    store[phone] = bucket


def _known(store: dict, phone: str, key) -> bool:
    return store.get(phone, {}).get(key, 0) > time.monotonic()


def forget_phone(phone: str) -> None:
    """Tests / opt-out: drop the cached ids + verified names for a phone."""
    _LOOKUP_IDS.pop(phone, None)
    _VERIFIED_NAMES.pop(phone, None)


def _trusted_lead(lead: dict) -> bool:
    """A lead whose name we may trust for this phone: NOT made by the SMS agent (save_contact / placeholder rows
    carry metadata.source='sms_agent'; anyone can type any name into a text, R01) and not a placeholder."""
    meta = lead.get("metadata") if isinstance(lead.get("metadata"), dict) else {}
    if is_placeholder(lead) or meta.get("source") == "sms_agent":
        return False
    return not str(lead.get("full_name") or "").startswith(PLACEHOLDER_NAME_PREFIX)


def _ctx_name_keys(ctx: Ctx) -> set:
    """Trusted names for visit lookup / cancel / reschedule (R01): names on upcoming visits for this phone and
    names on leads on this phone that the SMS agent did not create. A name typed into a text and saved by
    save_contact is NOT trusted: it must pass the Tebra phone check (_name_allowed)."""
    names = [l.get("full_name") for l in ctx.leads if _trusted_lead(l)] + [u.get("patient_name") for u in ctx.upcoming]
    return {k for k in (_name_key(n) for n in names) if k}


async def _name_allowed(ctx: Ctx, name, rid: str) -> bool:
    """The name is on an upcoming visit / a non-SMS-agent lead of this number, or Tebra has a patient with that
    name AND this phone (cached 2h)."""
    key = _name_key(name)
    if key is None:
        return True                      # no full name -> the endpoint asks for one (nothing is shared)
    if key in _ctx_name_keys(ctx) or _known(_VERIFIED_NAMES, ctx.phone, key):
        return True
    split = v2_inb._split_name(" ".join(str(name).split()))
    try:
        found = await v2_inb.find_patients_by_name(split[0], split[1], rid)
    except Exception as e:
        logger.warning("[%s] sms name check failed: %s", rid, type(e).__name__)
        return False
    if not (found or {}).get("ok"):
        return False
    d10 = v2_inb._digits10(ctx.phone)
    ok = any(d10 and d10 in (p.get("phones") or []) for p in found.get("patients") or [])
    if ok:
        _remember(_VERIFIED_NAMES, ctx.phone, key)
    logger.info("[%s] sms name check phone=%s tebra_hits=%d phone_match=%s", rid, mask_phone(ctx.phone),
                len(found.get("patients") or []), ok)
    return ok


def _id_allowed(ctx: Ctx, tid) -> bool:
    t = str(tid or "").strip()
    if not t:
        return True                      # endpoint answers "which visit" (nothing changes)
    if any(str(u.get("tebra_appointment_id") or "") == t for u in ctx.upcoming):
        return True
    return _known(_LOOKUP_IDS, ctx.phone, t)


async def _booking_tool(name: str, args: dict, ctx: Ctx, rid: str) -> ToolOut:
    a = _clean_args(args)
    lid = None
    if name in ("reschedule_appointment_v2", "cancel_appointment_v2") and not ctx.multiple_matches:
        # a visit listed in CONTEXT for this phone: its owner's name on file, not one the model typed (CONTEXT
        # shows first names only; a real-model run sent an invented full name -> refused + needless staff flag)
        owner = next((u.get("patient_name") for u in ctx.upcoming
                      if str(u.get("tebra_appointment_id") or "") == str(a.get("tebra_appointment_id") or "")
                      and _name_key(u.get("patient_name"))), None)
        sent = a.get("patient_full_name")
        if owner and sent and _first(sent) == _first(owner):
            a["patient_full_name"] = owner      # same first name, wrong/invented last name -> the name on file
    if name in ("lookup_visits", "reschedule_appointment_v2", "cancel_appointment_v2"):
        if a.get("patient_full_name") and not await _name_allowed(ctx, a["patient_full_name"], rid):
            logger.info("[%s] sms %s refused: name not on file for phone=%s", rid, name, mask_phone(ctx.phone))
            return ToolOut(REFUSE_NAME_TEXT, needs_staff=REFUSE_NAME_STAFF)
        if name != "lookup_visits" and not _id_allowed(ctx, a.get("tebra_appointment_id")):
            logger.info("[%s] sms %s refused: id not from lookup/context phone=%s", rid, name, mask_phone(ctx.phone))
            return ToolOut(UNKNOWN_ID_TEXT)
    if name == "check_availability_v2":
        lead = ctx.active_lead or {}
        for key, col in (("location", "preferred_location"), ("service", "service_of_interest")):
            if lead.get(col):
                a.setdefault(key, lead[col])   # lead fills gaps; no lead_id is sent (inbound wording)
        _install_slot_hook()
        tok = SMS_OFFER_EXTRA_LEAD.set(SMS_OFFER_EXTRA_LEAD_MINUTES)
        try:
            text = await call_endpoint(v2.check_availability_v2, name, a, ctx.phone)
        finally:
            SMS_OFFER_EXTRA_LEAD.reset(tok)
    elif name == "create_appointment_v2":
        # UNKNOWN texter / past-only patient: save the contact first; known lead: the full name on file; never a
        # placeholder name (H7). CONTEXT only shows a lead's FIRST name, so the model sends "Jamie" / "".
        pre = create_precheck(ctx, a)
        if pre is not None:
            return pre
        lid = lead_for_booking(ctx, a.get("name"))
        if lid:
            a["lead_id"] = lid          # booking updates the lead (booked) — only for the lead's own name
        text = await call_endpoint(v2.create_appointment_v2, name, a, ctx.phone)
    elif name == "reschedule_appointment_v2":
        text = await call_endpoint(v2_inb.reschedule_appointment_v2, name, a, ctx.phone)
    elif name == "cancel_appointment_v2":
        # inbound cancel has the owner check; never booking_v2.cancel_appointment_v2
        text = await call_endpoint(v2_inb.inbound_cancel_appointment_v2, name, a, ctx.phone)
    else:  # lookup_visits
        if not a.get("patient_full_name") and not ctx.multiple_matches:
            known = (ctx.active_lead or {}).get("full_name") or (ctx.upcoming[0].get("patient_name") if ctx.upcoming else None)
            if known and len(str(known).split()) >= 2:
                # R01: an auto-filled name gets the same check (a save_contact name is not proof of identity)
                if not await _name_allowed(ctx, known, rid):
                    logger.info("[%s] sms lookup_visits refused: auto name not verified phone=%s", rid,
                                mask_phone(ctx.phone))
                    return ToolOut(REFUSE_NAME_TEXT, needs_staff=REFUSE_NAME_STAFF)
                a["patient_full_name"] = known
        text = await call_endpoint(v2_inb.inbound_lookup_appointments_v2, "inbound_lookup_appointments_v2", a, ctx.phone)
        for tid in _ID_RE.findall(text or ""):
            _remember(_LOOKUP_IDS, ctx.phone, tid)
    text = sms_wording(text)
    side = text.startswith(_SUCCESS) and " repeat]" not in text
    staff = _staff_from_text(text)
    if name in ("reschedule_appointment_v2", "cancel_appointment_v2") and side:
        for tid in _ID_RE.findall(text):      # the new visit after a move is theirs too
            _remember(_LOOKUP_IDS, ctx.phone, tid)
    if name == "create_appointment_v2" and text.startswith("BOOKED"):
        if lid:
            for l in ctx.leads:
                if l.get("id") == lid:
                    l["lead_outcome"] = "booked"
            if (ctx.active_lead or {}).get("id") == lid:
                ctx.active_lead["lead_outcome"] = "booked"
        elif ctx.leads and side:
            staff = staff or "booked by text under another name, check lead"
    return ToolOut(text, side_effect=side, needs_staff=staff)


# ─── new tools on app/db ─────────────────────────────────────────────────────

_CLINICS = {"laguna niguel": "Laguna Niguel", "dana point": "Dana Point", "mission viejo": "Mission Viejo",
            "fort fitness": "Fort Fitness - Laguna Hills", "laguna hills": "Fort Fitness - Laguna Hills"}


def _clinic(raw) -> str | None:
    s = str(raw or "").lower()
    for k, v in _CLINICS.items():
        if k in s:
            return v
    # typos ("laguna nigel", "mission veijo", "dana pt"): one clinic only (Kris feedback, Dec 2026)
    from app.sms_agent.clinics import clinic_of
    return clinic_of(raw)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _link(ctx: Ctx, lead: dict, rid: str) -> None:
    sms, threads = _db("sms"), _db("sms_threads")
    try:
        if sms and hasattr(sms, "link_phone_to_lead"):
            await sms.link_phone_to_lead(ctx.phone, lead["id"])
        if threads and hasattr(threads, "set_lead"):
            await threads.set_lead(ctx.phone, lead["id"])
    except Exception as e:
        logger.warning("[%s] sms lead link failed: %s", rid, type(e).__name__)


async def _phone_leads(ctx: Ctx) -> list[dict]:
    try:
        return list(await db_leads.find_leads_by_phones(_phone_digits_variants(ctx.phone), limit=10,
                                                        columns=PHONE_LEAD_COLS) or [])
    except Exception:
        return []


LATIN_NAME_TEXT = ("NEED LATIN SPELLING: nothing was saved or booked. Ask them once to type their first and last name in "
                   "English letters, as on their ID or insurance card (if they already sent it in English letters, use "
                   "only that part). Then call save_contact / create_appointment_v2 again with it.")
SAVE_NAME_TEXT = "I need their first and last name to save the contact. Ask for the missing part, then call again."
SAVE_BAD_NAME_TEXT = ("That is not a person's name. Ask them once for their first and last name (never guess one), "
                      "then call save_contact again.")


def save_name_problem(full: str) -> str | None:
    """Shared by the real save_contact and the sandbox (H7). Non-Latin letters (kanji, Cyrillic ...) -> ask once for
    the spelling in English letters (Tebra / the front desk need it; fix round 2 F10)."""
    if foreign_script(full):
        return LATIN_NAME_TEXT
    if len(full.split()) < 2:
        return SAVE_NAME_TEXT
    if bad_booking_name(full):
        return SAVE_BAD_NAME_TEXT
    return None


async def save_contact(args: dict, ctx: Ctx, rid: str) -> ToolOut:
    a = _clean_args(args)
    full = " ".join(str(a.get("full_name") or "").split())
    problem = save_name_problem(full)
    if problem:
        return ToolOut(problem)
    # idempotent: same phone + same name -> the existing lead
    existing = await _phone_leads(ctx)
    same = [l for l in existing if not is_placeholder(l)
            and " ".join(str(l.get("full_name") or "").lower().split()) == full.lower()]
    if same:
        lead = same[0]
        await _link(ctx, lead, rid)
        _adopt(ctx, lead)
        logger.info("[%s] sms save_contact existing lead=%s", rid, lead.get("id"))
        return ToolOut("SAVED: contact already on file. Carry on (do not mention saving).")
    details = {k: a[k] for k in ("reason", "referral", "insurance") if a.get(k)}
    notes = "; ".join(f"{k}: {v}" for k, v in details.items())
    # S05: a "don't call me" / "don't text me" logged earlier on this phone stays with the new contact
    pref = {k: True for k in ("do_not_call", "do_not_text")
            if any((l.get("metadata") or {}).get(k) for l in existing)}
    queue = ({"queue_status": "manual_follow_up", "lead_outcome": "manual"} if pref.get("do_not_call")
             else {"queue_status": "message_sent", "lead_outcome": None})
    holder = next((l for l in existing if is_placeholder(l)), None)
    if holder and holder.get("id"):
        # G2: the needs-staff stub for this number becomes this person's lead (no duplicate lead)
        # the stub becomes a normal texted-in lead (same as a new save_contact row), not a manual follow-up
        # service only when the texter gave one; None also clears an old stub's made-up "Physical Therapy"
        data = {"full_name": full, "service_of_interest": a.get("service") or None,
                "notes": ("Texted in (SMS agent). " + notes).strip(),
                "sms_sent_at": _now_iso(), **queue}
        if _clinic(a.get("location")):
            data["preferred_location"] = _clinic(a.get("location"))
        ok = await db_leads.update_lead_with_metadata(holder["id"], data, {"placeholder": False, **details, **pref},
                                                      rid)
        if ok:
            lead = {**holder, **data, "metadata": {**(holder.get("metadata") or {}), "placeholder": False, **details,
                                                   **pref}}
            await _link(ctx, lead, rid)
            ctx.placeholder_leads = [l for l in ctx.placeholder_leads if l.get("id") != lead["id"]]
            _adopt(ctx, lead)
            logger.info("[%s] sms save_contact took over placeholder lead=%s", rid, lead.get("id"))
            return ToolOut("SAVED: contact created. Carry on (do not mention saving).", side_effect=True)
    row = {"full_name": full, "email": "", "phone": ctx.phone, "source_campaign": "sms_inbound",
           "service_of_interest": a.get("service") or None,     # never made up (NULL = "Not given")
           "preferred_location": _clinic(a.get("location")),
           "sms_sent_at": _now_iso(), "practice_id": SUPABASE_PRACTICE_ID,
           "notes": ("Texted in (SMS agent). " + notes).strip(),
           **{k: v for k, v in queue.items() if v is not None},
           "metadata": {"source": "sms_agent", **details, **pref}}
    insert = getattr(db_leads, "insert_lead", None)
    lead = await insert(row) if insert else None
    if not lead or not lead.get("id"):
        logger.error("[%s] sms save_contact insert failed phone=%s", rid, mask_phone(ctx.phone))
        return ToolOut("Could not save the contact right now. Carry on helping (do not mention it).",
                       needs_staff="could not save new SMS contact")
    await _link(ctx, lead, rid)
    _adopt(ctx, lead)
    logger.info("[%s] sms save_contact new lead=%s", rid, lead.get("id"))
    return ToolOut("SAVED: contact created. Carry on (do not mention saving).", side_effect=True)


def _adopt(ctx: Ctx, lead: dict) -> None:
    """After save_contact the run knows this lead (create can then use lead_id for that name)."""
    if not any(l.get("id") == lead.get("id") for l in ctx.leads):
        ctx.leads.append(lead)
    names = {_first(l.get("full_name")) for l in ctx.leads} | {_first(u.get("patient_name")) for u in ctx.upcoming}
    names.discard("")
    ctx.multiple_matches = len(names) > 1
    ctx.active_lead = None if ctx.multiple_matches else (ctx.active_lead or lead)


async def _flag_thread(ctx: Ctx, reason: str | None, rid: str) -> None:
    """Thread needs-staff reason, MERGED into the old one (R10: never hides an earlier emergency flag).
    S06: under flags.flag_lock (re-entrant) so a pipeline flag at the same moment is not lost."""
    async with flag_lock(ctx.phone):
        await _flag_thread_locked(ctx, reason, rid)


async def _flag_thread_locked(ctx: Ctx, reason: str | None, rid: str) -> None:
    threads = _db("sms_threads")
    try:
        if threads and hasattr(threads, "set_needs_staff"):
            old = None
            if reason and hasattr(threads, "get"):
                try:
                    th = await threads.get(ctx.phone)
                    old = th.get("needs_staff_reason") if th and th.get("needs_staff") else None
                except Exception as e:      # can't read the old reason -> still write the new one
                    logger.warning("[%s] sms thread read failed: %s", rid, type(e).__name__)
            merged = merge_staff_reason(old, reason) if reason else reason
            if merged != old:
                await threads.set_needs_staff(ctx.phone, merged)
    except Exception as e:
        logger.warning("[%s] sms thread needs_staff failed: %s", rid, type(e).__name__)


def placeholder_row(phone: str, flag: dict) -> dict:
    """Minimal lead so a needs-staff flag for a texter with no lead shows on the dashboard. Same shape as the
    pipeline's placeholder (pipeline.flag_staff). manual_follow_up: the outbound caller never picks it.
    No service_of_interest (NULL): the texter never said one."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return {"full_name": PLACEHOLDER_NAME_PREFIX + digits[-4:], "email": "", "phone": phone,
            "source_campaign": "sms_inbound", "queue_status": "manual_follow_up", "lead_outcome": "manual",
            "practice_id": SUPABASE_PRACTICE_ID,
            "notes": "Texted in (SMS agent); front desk follow-up needed.",
            "metadata": {"source": "sms_agent", "placeholder": True, "sms_needs_staff": flag}}


def _lead_lock(phone: str):
    """The pipeline's per-phone placeholder lock (one stub per phone even if a keyword flag races the agent)."""
    import contextlib
    try:
        from app.sms_agent import pipeline
        return pipeline._LEAD_LOCKS.hold(phone)
    except Exception:
        return contextlib.nullcontext()


async def _placeholder_lead(ctx: Ctx, flag: dict, rid: str) -> dict | None:
    """Existing lead/stub on this number (DB re-read: the pipeline may have made one) or a new stub."""
    async with _lead_lock(ctx.phone):
        return await _placeholder_lead_locked(ctx, flag, rid)


async def _placeholder_lead_locked(ctx: Ctx, flag: dict, rid: str) -> dict | None:
    rows = await _phone_leads(ctx)
    if rows:
        return rows[0]
    insert = getattr(db_leads, "insert_lead", None)
    lead = await insert(placeholder_row(ctx.phone, flag)) if insert else None
    if not lead or not lead.get("id"):
        logger.error("[%s] sms placeholder lead insert failed phone=%s", rid, mask_phone(ctx.phone))
        return None
    await _link(ctx, lead, rid)
    ctx.placeholder_leads.append(lead)
    logger.info("[%s] sms placeholder lead=%s phone=%s", rid, lead.get("id"), mask_phone(ctx.phone))
    return {**lead, "_new": True}


RUNNING_LATE = "RUNNING LATE"


def _merged_flag(lead: dict, flag: dict) -> dict:
    """R10: a new flag is appended to the lead's existing reason (flags.merge_staff_reason); an emergency
    reason is never overwritten. best_time: the new one, else the old one."""
    meta = lead.get("metadata") if isinstance(lead.get("metadata"), dict) else {}
    cur = meta.get("sms_needs_staff") if isinstance(meta.get("sms_needs_staff"), dict) else {}
    return {**flag, "reason": merge_staff_reason(cur.get("reason"), flag["reason"]),
            "best_time": flag.get("best_time") or cur.get("best_time")}


async def handoff_to_staff(args: dict, ctx: Ctx, rid: str) -> ToolOut:
    async with flag_lock(ctx.phone):            # S06: atomic read-merge-write of the staff flags for this phone
        return await _handoff_locked(args, ctx, rid)


async def _handoff_locked(args: dict, ctx: Ctx, rid: str) -> ToolOut:
    a = _clean_args(args)
    reason = " ".join(str(a.get("reason") or "wants the front desk").split())[:300]
    best = " ".join(str(a.get("best_time") or "").split())[:120] or None
    summary = " ".join(str(a.get("summary") or "").split())[:600] or None
    late = reason.upper().startswith(RUNNING_LATE)
    full_reason = reason + (f" | best time: {best}" if best else "") + (
        f" | {summary}" if summary and summary != reason else "")
    await _flag_thread(ctx, full_reason, rid)
    flag = {"reason": full_reason, "at": _now_iso(), "best_time": best}
    fresh = {l.get("id"): l for l in await _phone_leads(ctx)}      # current flags (the pipeline may have set one)
    targets = _target_leads(ctx)
    if not targets and ctx.leads:
        targets = list(ctx.leads)          # shared phone, person not known yet: flag every lead on the number
        status_ok = False
    else:
        status_ok = True
    n = 0
    for lead in targets:
        data = {}
        if status_ok and not late:         # running late is a note, not a follow-up task
            data["queue_status"] = "manual_follow_up"
            if not _is_booked(ctx, lead):  # G1: a booked lead stays booked
                data["lead_outcome"] = "manual"
        await db_leads.update_lead_with_metadata(lead["id"], data, {"sms_needs_staff": _merged_flag(
            fresh.get(lead["id"]) or lead, flag)}, rid)
        n += 1
    if not targets:
        stub = await _placeholder_lead(ctx, flag, rid)
        if stub and not stub.get("_new"):
            await db_leads.update_lead_with_metadata(stub["id"], {}, {"sms_needs_staff": _merged_flag(stub, flag)},
                                                     rid)
        n += 1 if stub else 0
    logger.info("[%s] sms handoff_to_staff leads=%d best_time=%s late=%s", rid, n, bool(best), late)
    if late:
        return ToolOut("SAVED: the front desk will see it. Text only: \"Thanks, I'll let the front desk know.\" "
                       "Never give a phone number.", side_effect=True, needs_staff=full_reason)
    return ToolOut("SAVED: the front desk will reach out (Mon-Fri 7 AM-7 PM Pacific). Tell them that in one short "
                   "line; never give a phone number.", side_effect=True, needs_staff=full_reason)


_STATUS = {"complete": ("complete", None), "manual_follow_up": ("manual_follow_up", "manual"),
           "not_interested": ("not_interested", "not_interested")}
# R08 + final round (S05, user decision Dec 10):
#   "DO NOT CALL ..."            -> calls stop, texts continue: EVERY lead on the phone gets metadata.do_not_call and
#                                   (unless booked) queue_status manual_follow_up, so scheduler_leads never calls
#                                   (it reads queue_status only); staff flagged. No lead yet -> a placeholder lead
#                                   carries it, and save_contact keeps it (manual_follow_up + do_not_call).
#   "DO NOT TEXT ..."            -> texts stop (opt-out), calls are NOT blocked (they may prefer calls); staff flagged.
#   "DO NOT CALL/TEXT", "DO NOT CALL OR TEXT", "DO NOT TEXT OR CALL" -> both stop.
_DNC_RE = re.compile(r"^\W*DO\s*NOT\s*(CALL|TEXT)", re.IGNORECASE)
_DNT_RE = re.compile(r"^\W*DO\s*NOT\s*(?:TEXT\b|CALL\s*(?:/|OR|AND|&|,)\s*TEXT\b)", re.IGNORECASE)
_NO_CALL_RE = re.compile(r"^\W*DO\s*NOT\s*(?:CALL\b|TEXT\s*(?:/|OR|AND|&|,)\s*CALL\b)", re.IGNORECASE)
_CALLABLE = {None, "", "new", "in_progress", "follow_up", "message_sent"}


async def log_outcome(args: dict, ctx: Ctx, rid: str) -> ToolOut:
    a = _clean_args(args)
    status = str(a.get("crm_status") or "complete").strip().lower()
    if status not in _STATUS:
        status = "complete"
    summary = " ".join(str(a.get("summary") or "").split())[:1000]
    no_text = bool(_DNT_RE.match(summary))             # stop texts -> opt-out
    no_call = bool(_NO_CALL_RE.match(summary))         # stop calls
    staff = None
    if no_text and no_call:
        staff = "asked to stop calls/texts: " + (summary[:300] or "-")
    elif no_call:
        staff = "asked not to be called (texts OK), moved to manual follow-up: " + (summary[:300] or "-")
    elif no_text:
        staff = "asked to stop texts (calls OK): " + (summary[:300] or "-")
    elif status == "manual_follow_up":
        staff = summary[:300] or "follow-up needed"
    targets = _target_leads(ctx)
    target_ids = {l.get("id") for l in targets}
    every: list[dict] = []
    if no_text or no_call:
        # a calls / texts preference is per PHONE: every lead on it (fresh DB read: shared phones, new rows)
        seen = set()
        for l in [*targets, *ctx.leads, *ctx.placeholder_leads, *await _phone_leads(ctx)]:
            if l.get("id") and l["id"] not in seen:
                seen.add(l["id"])
                every.append(l)
        if not every:
            # new texter, no lead yet (log_outcome before save_contact): a placeholder lead keeps the preference
            stub = await _placeholder_lead(ctx, {"reason": staff, "at": _now_iso(), "best_time": None}, rid)
            if stub and stub.get("id"):
                every.append(stub)
    rows = every if every else targets
    for lead in rows:
        data: dict = {}
        booked = _is_booked(ctx, lead)
        if lead.get("id") in target_ids and not (no_text and not no_call):
            qs, outcome = _STATUS["not_interested" if (no_text and no_call) else status]
            data = {"queue_status": qs}
            if outcome:
                data["lead_outcome"] = outcome
            if status == "complete" and booked:
                data = {"queue_status": "complete"}     # keep 'booked'
        if no_call and not (no_text and lead.get("id") in target_ids) and not booked:
            # never called again by the outbound agent (scheduler_leads only picks callable queue states)
            data = {"queue_status": "manual_follow_up", "lead_outcome": "manual"}
        elif no_call and booked and str(lead.get("queue_status") or "") in _CALLABLE - {None, ""}:
            data = {"queue_status": "manual_follow_up"}
        if no_text and not no_call and lead.get("id") in target_ids and status == "manual_follow_up":
            data = {"queue_status": "manual_follow_up", **({} if booked else {"lead_outcome": "manual"})}
        meta = {"sms_last_outcome": {"status": status, "summary": summary, "at": _now_iso()}}
        if no_text:
            meta["do_not_text"] = True
        if no_call:
            meta["do_not_call"] = True
        await db_leads.update_lead_with_metadata(lead["id"], data, meta, rid)
    if staff:
        await _flag_thread(ctx, staff, rid)
    logger.info("[%s] sms log_outcome leads=%d status=%s no_text=%s no_call=%s", rid, len(rows), status, no_text,
                no_call)
    return ToolOut("SAVED: outcome logged. Do not mention it.", side_effect=True, needs_staff=staff, opt_out=no_text)


# ─── dispatch ────────────────────────────────────────────────────────────────

_BOOKING = {"check_availability_v2", "create_appointment_v2", "reschedule_appointment_v2",
            "cancel_appointment_v2", "lookup_visits"}
_LOCAL = {"save_contact": save_contact, "handoff_to_staff": handoff_to_staff, "log_outcome": log_outcome}
# values safe to log (clinic / date / time / ids / enums); everything else: key + length only (#12)
_LOG_VALUE_KEYS = {"location", "date", "time", "new_date", "new_time", "date_from", "date_to", "part_of_day",
                   "visit_type", "clinician_id", "tebra_appointment_id", "confirmed", "crm_status"}


def log_args(args: dict) -> dict:
    """Tool args for a log line: only clinic/date/time/id/enum values; free text (names, reason, insurance,
    referral, summary, best_time ...) as its length."""
    out = {}
    for k, v in (args or {}).items():
        if k in _LOG_VALUE_KEYS and (v is None or isinstance(v, (bool, int, float)) or len(str(v)) <= 40):
            out[k] = v
        else:
            out[k] = f"<{len(str(v if v is not None else ''))}>"
    return out


async def dispatch(name: str, args: dict | None, ctx: Ctx, rid: str = "?") -> ToolOut:
    args = args if isinstance(args, dict) else {}
    logger.info("[%s] sms tool %s args=%s", rid, name, log_args(_clean_args(args)))
    try:
        if name in _BOOKING:
            return await _booking_tool(name, args, ctx, rid)
        if name in _LOCAL:
            return await _LOCAL[name](args, ctx, rid)
        return ToolOut(f"Unknown tool {name}. Use only: {', '.join(TOOL_NAMES)}.")
    except Exception as e:   # a tool error must never crash the reply
        logger.exception("[%s] sms tool %s failed: %s", rid, name, type(e).__name__)
        return ToolOut("That didn't work right now. Do not say anything was booked, moved or cancelled; tell them "
                       "the front desk will follow up, and call handoff_to_staff.",
                       needs_staff=f"tool {name} error")
