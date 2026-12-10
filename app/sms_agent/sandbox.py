"""
Dashboard "SMS agent test" chat: a SANDBOX run of Elliot (same prompt, rules, output guard, tools code).

run_chat(req, rid=..., llm=None) -> dict      (route: app/api/sms_test_chat.py, spec tests/sms_agent/TESTCHAT_SPEC.md)

Stateless: the browser sends the made-up scenario, the chat so far, the new text(s), the clock and an opaque `state`
it got back last turn. Nothing is sent by Twilio and NOTHING is written (no app.db writes, no sms_threads, no Tebra
writes, no Vapi). Only check_availability_v2 runs for real (read-only calendar copy) so offered times are real;
booking / reschedule / cancel / lookup_visits / save_contact / log_outcome / handoff_to_staff are PRETEND
(SandboxTools) and listed in `would_do`.

Same code as the pipeline where it matters (called, not copied): keywords.classify / is_bare_cancel,
quiet_hours.in_quiet_hours / looks_like_emergency / next_release_utc / any_at_night / with_night_911,
pipeline._agent_msgs + its reply texts, context._upcoming_rows / render (via agent.run_agent), agent.run_agent
(output guard + claim guard + same-run confirm block), tools.sms_wording / _staff_from_text / _ctx_name_keys.

Clock: a fixed clock (or the 08:00 run of a night text) is put in SANDBOX_NOW (a ContextVar). Hooks on
now_la / open_slots (installed once, see _install_clock_hooks) read it, so check_availability_v2 sees the same
"now" as CONTEXT. Unset (every real request) = the original functions, unchanged.

Logs: rid, kind, counts, outcome only (no texts, no names).
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import re
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

from app.api import booking_v2_inbound as inb
from app.api.booking_v2 import CONFIRM_TTL_SECONDS          # same 600 s TTL as the real CONFIRM FIRST
from app.core import config as cfg
from app.core.config import AVAILABILITY_WINDOW_DAYS, VISIT_TYPES
from app.core.logger import logger
from app.sms_agent import agent as agentmod
from app.sms_agent import context as ctxmod
from app.sms_agent import intent as intent_mod
from app.sms_agent import keywords, pipeline, quiet_hours, safety
from app.sms_agent import tools as toolmod
from app.sms_agent.flags import merge_staff_reason
from app.sms_agent.llm import agent_model, get_llm, summary_model
from app.utils.booking_v2_logic import spoken_day
from app.utils.time_utils import CLINIC_TZ, format_12hr, la_to_utc

TEST_PHONE = "+15555550142"          # fictional 555-01xx number; never a real texter
KINDS = ("new_person", "lead_intro_sent", "lead_called_no_answer", "lead_callback", "lead_not_interested",
         "patient_upcoming", "patient_past_only", "shared_phone")
CLINICS = ("Laguna Niguel", "Dana Point", "Mission Viejo")
EXTRA_MODELS = ("gpt-5.6-luna", "gpt-6.1-terra", "gpt-6-luna", "gpt-5.6-terra")
# Standard per-1M-token prices (input, cached input, output); same table as tests/sms_agent/sim_sms.py
PRICES = {"gpt-5.6-luna": (0.20, 0.02, 1.20), "gpt-5.6-terra": (2.00, 0.20, 12.00),
          "gpt-6.1-terra": (1.00, 0.05, 5.00), "gpt-6-luna": (0.10, 0.01, 0.50)}
STATE_MAX_CHARS = 64_000                         # same cap as the route (sms_test_chat.MAX_STATE_CHARS)
CLOCK_WINDOW_DAYS = 730                          # a fixed clock must be within +-2 years of the real now
STATE_SIG = "_sig"                               # HMAC of the state (key derived from SMS_TEST_KEY), see sign_state
FIELD_CAPS = {"first_name": 40, "last_name": 40, "service": 60, "clinician": 80}
NOTES_KEEP = 10
PHOTO_TOKEN = pipeline.MEDIA_ONLY_TEXT          # a new text exactly "[photo]" = an MMS photo with no text
DEFAULT_LAST = "Tester"
READ_TOOLS = {"check_availability_v2"}           # the ONLY tool that runs real code (read-only)

SANDBOX_NOW: contextvars.ContextVar[datetime | None] = contextvars.ContextVar("sms_sandbox_now", default=None)


class NoAIKey(RuntimeError):
    """OPENAI_API_KEY not set: the route answers 503."""


def allowed_models() -> list[str]:
    return list(dict.fromkeys(m for m in (agent_model(), *EXTRA_MODELS) if m))


# ─── clock ───────────────────────────────────────────────────────────────────

_HOOKS: dict = {}


def _install_clock_hooks() -> None:
    """Once per process: now_la / open_slots in the availability path read SANDBOX_NOW when it is set (only inside
    a sandbox request). Unset -> the original function, so voice / pipeline behaviour is unchanged."""
    if _HOOKS:
        return
    from app.api import booking_v2 as v2
    from app.services import booking_v2_service as svc
    from app.utils import time_utils

    orig_now_la = time_utils.now_la

    def now_la():
        n = SANDBOX_NOW.get()
        return n.astimezone(CLINIC_TZ) if n is not None else orig_now_la()

    now_la.__wrapped__ = orig_now_la
    for mod in (time_utils, v2, svc):
        if getattr(mod, "now_la", None) is orig_now_la:
            mod.now_la = now_la
    orig_open = svc.open_slots

    def open_slots(*a, **kw):
        n = SANDBOX_NOW.get()
        if n is not None and kw.get("now") is None:
            kw["now"] = n
        return orig_open(*a, **kw)

    open_slots.__wrapped__ = orig_open
    svc.open_slots = open_slots
    _HOOKS.update(now_la=now_la, open_slots=open_slots)


def resolve_clock(clock: dict | None, real_now: datetime | None = None) -> datetime:
    """{"mode": "now"} -> real now; {"mode": "fixed", "iso_pacific": "2026-12-13T23:00"} -> that Pacific time
    (an offset in the string is respected). -> aware UTC datetime. ValueError on a bad fixed time."""
    real_now = real_now or datetime.now(timezone.utc)
    clock = clock or {}
    if str(clock.get("mode") or "now") != "fixed":
        return real_now
    raw = str(clock.get("iso_pacific") or "").strip()
    try:
        d = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=CLINIC_TZ)
        d = d.astimezone(timezone.utc)
        far = abs((d - real_now).total_seconds()) > CLOCK_WINDOW_DAYS * 86400
    except OverflowError as e:            # 9999-12-31 / 0001-01-01: out of datetime range once shifted
        raise ValueError("clock out of range") from e
    if far:
        raise ValueError(f"clock must be within {CLOCK_WINDOW_DAYS // 365} years of now")
    return d


# ─── input hygiene (T7) + state signature (T5) ───────────────────────────────

def clean_field(v, cap: int) -> str:
    """Scenario / state text that is rendered into the prompt: control / format / line-separator chars -> space,
    whitespace collapsed, capped. So a tester cannot add their own CONTEXT or rule lines."""
    s = "".join(" " if unicodedata.category(ch)[0] in ("C", "Z") else ch for ch in str(v if v is not None else ""))
    return " ".join(s.split())[:cap]


def clean_scenario(sc: dict) -> dict:
    sc = dict(sc or {})
    for k in ("first_name", "last_name", "service"):
        if sc.get(k) is not None:
            sc[k] = clean_field(sc[k], FIELD_CAPS[k])
    if sc.get("clinic") not in CLINICS:
        sc["clinic"] = CLINICS[0]
    uv = sc.get("upcoming_visit")
    if isinstance(uv, dict):
        uv = dict(uv)
        if uv.get("clinician") is not None:
            uv["clinician"] = clean_field(uv["clinician"], FIELD_CAPS["clinician"]) or None
        if uv.get("clinic") is not None and uv.get("clinic") not in CLINICS:
            uv["clinic"] = None
        sc["upcoming_visit"] = uv
    sp = sc.get("second_person")
    if isinstance(sp, dict):
        sc["second_person"] = {**sp, "first_name": clean_field(sp.get("first_name"), FIELD_CAPS["first_name"])}
    return sc


def _state_mac(body: dict, key: str) -> str:
    k = hmac.new(key.encode(), b"sms-test-chat-state-v1", hashlib.sha256).digest()
    msg = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hmac.new(k, msg, hashlib.sha256).hexdigest()


def sign_state(state: dict | None, key: str) -> dict:
    """-> a JSON-clean copy of `state` with STATE_SIG added. The browser echoes it back unchanged (opaque)."""
    body = json.loads(json.dumps({k: v for k, v in (state or {}).items() if k != STATE_SIG}))
    return {**body, STATE_SIG: _state_mac(body, key)}


def verify_state(raw, key: str) -> tuple[dict | None, bool]:
    """-> (state without the signature, ok). Empty / None state = fresh chat (ok). Missing or wrong signature ->
    (None, False): the caller starts fresh (a hand-made / forged state never reaches the pretend tools)."""
    if raw is None or raw == {}:
        return None, True
    if not isinstance(raw, dict) or not key:
        return None, False
    sig = raw.get(STATE_SIG)
    body = {k: v for k, v in raw.items() if k != STATE_SIG}
    try:
        good = isinstance(sig, str) and hmac.compare_digest(sig, _state_mac(body, key))
    except (TypeError, ValueError):
        good = False
    return (body, True) if good else (None, False)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat()


def _parse_at(v) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=CLINIC_TZ)


# ─── scenario -> CONTEXT (a made-up Ctx; rendered by the real context.render inside run_agent) ──────────

def intro_text(first: str, service: str, clinic: str) -> str:
    """Same wording as scheduler_leads_sms.build_intro_sms (not imported: that module loads .env on import)."""
    msg = f"Hi {first or 'there'}, this is Rausch Physical Therapy & Wellness."
    msg += f" We noticed you were interested in {service or 'physical therapy'}"
    if clinic:
        msg += f" at our {clinic} location"
    return msg + ". I can help you set up an appointment via text — what date would you like to come in?"


def _lead_row(lid: str, first: str, last: str, sc: dict, now: datetime, **kw) -> dict:
    row = {"id": lid, "full_name": f"{first} {last}".strip(), "phone": TEST_PHONE,
           "service_of_interest": sc.get("service") or "Physical Therapy",
           "preferred_location": sc.get("clinic") or CLINICS[0], "queue_status": "message_sent",
           "lead_outcome": None, "tebra_patient_id": None, "metadata": {"source": "sandbox"},
           "sms_sent_at": _iso(now - timedelta(hours=2)), "call_attempts": 0, "last_called_at": None,
           "created_at": _iso(now - timedelta(hours=3)), "updated_at": _iso(now - timedelta(hours=1))}
    row.update(kw)
    return row


def _visit_row(tid: str, *, date_s: str, time_s: str, clinic: str, service: str, patient: str,
               clinician: str | None = None, clinician_id=None, visit_type: str = "evaluation",
               aid: str | None = None) -> dict:
    """appointments-table shaped row (context._upcoming_rows reads it) + sandbox extras."""
    return {"id": aid or f"sandbox-appt-{tid}", "tebra_appointment_id": tid, "appointment_date": date_s,
            "appointment_time": time_s, "location": clinic, "service": service, "status": "scheduled",
            "patient_name": patient, "lead_id": None, "clinician": clinician, "clinician_id": clinician_id,
            "visit_type": visit_type if visit_type in VISIT_TYPES else "evaluation"}


def scenario_visit(sc: dict, now: datetime) -> dict | None:
    """The scenario's upcoming visit (patient_upcoming always has one; shared_phone only when asked for)."""
    uv = sc.get("upcoming_visit")
    kind = sc.get("kind")
    if not uv and kind != "patient_upcoming":
        return None
    if kind not in ("patient_upcoming", "shared_phone"):
        return None
    uv = uv or {}
    days = int(uv.get("days_from_now") if uv.get("days_from_now") is not None else 3)
    hhmm = str(uv.get("time") or "10:00")
    day = (now.astimezone(CLINIC_TZ) + timedelta(days=days)).date().isoformat()
    first = sc.get("first_name") or "Sam"
    last = sc.get("last_name") or DEFAULT_LAST
    return _visit_row("sandbox-visit-1", date_s=day, time_s=hhmm, clinic=uv.get("clinic") or sc.get("clinic") or CLINICS[0],
                      service=sc.get("service") or "Physical Therapy", patient=f"{first} {last}",
                      clinician=uv.get("clinician") or "your therapist", aid="sandbox-appt-1")


def _recent(history: list[dict], now: datetime, notes: list[dict]) -> list[dict]:
    """Browser history -> sms_conversations-shaped rows (oldest first). Missing / bad `at` -> 1 min apart before now.
    Our replies get meta.tool_notes back from state.notes (matched on the exact reply text)."""
    by_text = {}
    for n in notes or []:
        if isinstance(n, dict) and n.get("reply") and n.get("notes"):
            by_text[str(n["reply"])] = str(n["notes"])
    out = []
    total = len(history)
    for i, h in enumerate(history):
        at = _parse_at(h.get("at")) or (now - timedelta(minutes=total - i))
        mine = h.get("role") == "assistant"
        text = str(h.get("text") or "")
        row = {"id": f"sandbox-h{i}", "direction": "outbound" if mine else "inbound", "message": text,
               "created_at": _iso(at), "intent": "elliot" if mine else None}
        if mine and text in by_text:
            row["meta"] = {"tool_notes": by_text[text]}
        out.append(row)
    return out


def build_ctx(sc: dict, history: list[dict], now: datetime, state: dict, memory_summary: str | None = None):
    """-> (Ctx, visit_extras {tid: visit row}). Mirrors context.build_context's rules on made-up rows."""
    kind = sc.get("kind")
    first = (sc.get("first_name") or "").strip() or "Sam"
    last = (sc.get("last_name") or "").strip() or DEFAULT_LAST
    clinic = sc.get("clinic") or CLINICS[0]
    service = sc.get("service") or "Physical Therapy"
    ctx = ctxmod.Ctx(phone=TEST_PHONE)
    leads: list[dict] = []
    calls: list[dict] = []
    past = 0
    intro = False
    day_ago = _iso(now - timedelta(days=1))
    if kind == "lead_intro_sent":
        leads = [_lead_row("sandbox-lead-1", first, last, sc, now)]
        intro = True
    elif kind == "lead_called_no_answer":
        leads = [_lead_row("sandbox-lead-1", first, last, sc, now, queue_status="in_progress", call_attempts=1,
                           last_called_at=day_ago)]
        calls = [{"created_at": day_ago, "outcome": "no_answer", "ended_reason": "customer-did-not-answer",
                  "summary": None}]
        intro = True
    elif kind == "lead_callback":
        leads = [_lead_row("sandbox-lead-1", first, last, sc, now, queue_status="follow_up", lead_outcome="callback",
                           call_attempts=1, last_called_at=day_ago)]
        calls = [{"created_at": day_ago, "outcome": "callback", "ended_reason": "customer-ended-call",
                  "summary": "Patient was busy and asked us to call back another time."}]
        intro = True
    elif kind == "lead_not_interested":
        leads = [_lead_row("sandbox-lead-1", first, last, sc, now, queue_status="not_interested",
                           lead_outcome="not_interested", call_attempts=1, last_called_at=day_ago)]
        calls = [{"created_at": day_ago, "outcome": "not_interested", "ended_reason": "customer-ended-call",
                  "summary": "Patient said they are not interested right now."}]
        intro = True
    elif kind == "patient_past_only":
        past = 2
    elif kind == "shared_phone":
        second = ((sc.get("second_person") or {}).get("first_name") or "").strip() or "Alex"
        leads = [_lead_row("sandbox-lead-1", first, last, sc, now),
                 _lead_row("sandbox-lead-2", second, last, sc, now, created_at=_iso(now - timedelta(days=2)))]
        intro = True

    # pretend writes from earlier turns (state)
    contact = state.get("contact") if isinstance(state.get("contact"), dict) else None
    if contact and contact.get("full_name") and not any(
            l["full_name"].lower() == str(contact["full_name"]).lower() for l in leads):
        leads.append(_lead_row("sandbox-lead-saved", *_split2(contact["full_name"]),
                               {"service": contact.get("service") or service,
                                "clinic": toolmod._clinic(contact.get("location")) or clinic}, now,
                               metadata={"source": "sms_agent"}, sms_sent_at=contact.get("at") or _iso(now)))
    for l in leads:
        if state.get("do_not_call") is True:
            l["metadata"] = {**l["metadata"], "do_not_call": True}
        if state.get("booked_lead_ids") and l["id"] in state["booked_lead_ids"]:
            l["lead_outcome"] = "booked"

    visits: dict[str, dict] = {}
    v = scenario_visit(sc, now)
    if v:
        visits[v["tebra_appointment_id"]] = v
    for pv in state.get("visits") or []:
        if isinstance(pv, dict) and pv.get("tebra_appointment_id"):
            visits[str(pv["tebra_appointment_id"])] = _visit_row(
                clean_field(pv["tebra_appointment_id"], 40), date_s=clean_field(pv.get("appointment_date"), 20),
                time_s=clean_field(pv.get("appointment_time"), 10), clinic=clean_field(pv.get("location") or clinic, 40),
                service=clean_field(pv.get("service") or service, 60),
                patient=clean_field(pv.get("patient_name") or f"{first} {last}", 80),
                clinician=clean_field(pv["clinician"], 80) if pv.get("clinician") else None,
                clinician_id=pv.get("clinician_id"),
                visit_type=str(pv.get("visit_type") or "evaluation"), aid=pv.get("id"))
    for tid in state.get("removed") or []:
        visits.pop(str(tid), None)

    ctx.placeholder_leads = []
    ctx.leads = leads
    ctx.upcoming = ctxmod._upcoming_rows(list(visits.values()), now)       # real LATE / started logic
    ctx.past_count = past
    ctx.summary = (memory_summary or "").strip() or None
    rec = _recent(history, now, state.get("notes") or [])
    if intro and leads:
        first_at = _parse_at(rec[0]["created_at"]) if rec else now
        rec.insert(0, {"id": "sandbox-intro", "direction": "outbound", "intent": None,
                       "message": intro_text(first, service, clinic),
                       "created_at": _iso(min(first_at, now) - timedelta(hours=2))})
    ctx.recent = rec[-ctxmod.RECENT_LIMIT:]
    names = ctxmod._distinct_first_names([l.get("full_name") for l in ctx.leads]
                                         + [u.get("patient_name") for u in ctx.upcoming])
    ctx.candidate_first_names = names
    ctx.multiple_matches = len(names) > 1
    if ctx.leads and not ctx.multiple_matches:
        ctx.active_lead = dict(ctx.leads[0]) if len(ctx.leads) == 1 else dict(max(
            ctx.leads, key=lambda l: str(l.get("created_at") or "")))
        ctx.calls = calls
    ctx.intro_sent = bool((ctx.active_lead or {}).get("sms_sent_at")) or intro
    if ctx.multiple_matches:
        ctx.contact_type = "multiple"
    elif ctx.upcoming:
        ctx.contact_type = "patient_upcoming"
    elif ctx.active_lead:
        ctx.contact_type = "lead_intro_sent" if (ctx.intro_sent or ctx.calls) else "lead_no_intro"
    elif ctx.past_count:
        ctx.contact_type = "patient_past"
    else:
        ctx.contact_type = "unknown"
    return ctx, visits


def _split2(full: str) -> tuple[str, str]:
    p = str(full or "").split()
    return (p[0], " ".join(p[1:])) if len(p) > 1 else ((p[0] if p else "Sam"), DEFAULT_LAST)


# ─── pretend tools ───────────────────────────────────────────────────────────

_GATE_SKIP = {"confirmed", "name", "patient_full_name"}
_OFFER_RE = re.compile(r"([^|=\]\[:]+?)=(\d+) (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})")


def gate_key(tool: str, args: dict) -> str:
    """Two-step confirm key: same tool + same args (names, confirmed left out). Same rule as sim_sms FakeTebra."""
    a = {k: str(v) for k, v in sorted(toolmod._clean_args(args).items()) if k not in _GATE_SKIP}
    return tool + ":" + json.dumps(a, sort_keys=True)


def _fresh(at: datetime | None, now: datetime) -> bool:
    """A CONFIRM FIRST is good for CONFIRM_TTL_SECONDS of the (fixed or real) clock, like booking_v2. No time = stale."""
    return at is not None and abs((now - at).total_seconds()) <= CONFIRM_TTL_SECONDS


def confirm_gate(pending: dict, tool: str, args: dict, now: datetime | None = None) -> bool:
    """True = go ahead with the (pretend) write: confirmed=true AND a CONFIRM FIRST for the same args came before
    (this run or an earlier turn, kept in state) at most CONFIRM_TTL_SECONDS ago. False = answer CONFIRM FIRST and
    remember these args with `now`. `pending` = {gate_key: datetime | None}."""
    now = now or datetime.now(timezone.utc)
    key = gate_key(tool, args)
    if agentmod._truthy((args or {}).get("confirmed")) and key in pending and _fresh(pending[key], now):
        pending.pop(key, None)
        return True
    pending[key] = now
    return False


def _load_pending(raw) -> dict:
    """state.pending = [[gate_key, iso_utc], ...]; anything else (old plain keys, junk) has no time -> stale."""
    out: dict = {}
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out[str(item[0])] = _parse_at(item[1]) if item[1] else None
        elif isinstance(item, str):
            out[item] = None
    return out


def _when(date_s: str, hhmm: str | None) -> str:
    try:
        h, m = (int(x) for x in str(hhmm).split(":")[:2])
        return f"{spoken_day(date_s)} at {format_12hr(h, m)}"
    except (ValueError, TypeError):
        return str(date_s)


class SandboxTools:
    """dispatch(name, args, ctx, rid) -> ToolOut for agent.run_agent(tool_dispatch=...). Reads are real
    (check_availability_v2 via the real tools.dispatch); everything else is pretend and goes to would_do."""

    def __init__(self, state: dict, visits: dict, now: datetime, first_name: str):
        self.state = state
        self.visits = visits
        self.now = now
        self.first = first_name
        self.would_do: list[dict] = []
        self.staff: str | None = None
        self.pending: dict = _load_pending(state.get("pending"))
        self.lookup_ids: set = set(str(k) for k in state.get("lookup_ids") or [])
        names = state.get("clinicians") if isinstance(state.get("clinicians"), dict) else {}
        self.clinicians: dict[str, str] = {str(k): str(v) for k, v in names.items()}

    def _do(self, tool: str, summary: str) -> None:
        self.would_do.append({"tool": tool, "summary": summary[:400], "pretend": True})

    async def __call__(self, name: str, args: dict | None, ctx, rid: str = "?"):
        args = args if isinstance(args, dict) else {}
        logger.info("[%s] sms test-chat tool %s args=%s", rid, name, toolmod.log_args(toolmod._clean_args(args)))
        try:
            if name in READ_TOOLS:
                out = await toolmod.dispatch(name, args, ctx, rid)       # real, read-only
                for nm, pid, _d, _t in _OFFER_RE.findall(out.text or ""):
                    self.clinicians[pid] = nm.strip()
                return out
            fn = {"create_appointment_v2": self._create, "reschedule_appointment_v2": self._reschedule,
                  "cancel_appointment_v2": self._cancel, "lookup_visits": self._lookup,
                  "save_contact": self._save_contact, "log_outcome": self._log_outcome,
                  "handoff_to_staff": self._handoff}.get(name)
            if fn is None:
                return toolmod.ToolOut(f"Unknown tool {name}. Use only: {', '.join(toolmod.TOOL_NAMES)}.")
            out = await fn(toolmod._clean_args(args), ctx)
            if out.needs_staff:          # every flag of this turn (the real tools each write their own)
                self.staff = merge_staff_reason(self.staff, out.needs_staff)
            return out
        except Exception as e:     # same answer as tools.dispatch on a tool error
            logger.exception("[%s] sms test-chat tool %s failed: %s", rid, name, type(e).__name__)
            return toolmod.ToolOut("That didn't work right now. Do not say anything was booked, moved or cancelled; "
                                   "tell them the front desk will follow up, and call handoff_to_staff.",
                                   needs_staff=f"tool {name} error")

    # ── helpers ──
    def _provider(self, pid) -> str:
        return self.clinicians.get(str(pid)) or (f"clinician #{pid}" if pid not in (None, "") else "the same clinician")

    def _visit(self, tid) -> dict | None:
        return self.visits.get(str(tid or ""))

    def _upcoming(self, ctx, tid) -> dict | None:
        return next((u for u in ctx.upcoming if str(u.get("tebra_appointment_id")) == str(tid or "")), None)

    def _name_refused(self, ctx, name) -> bool:
        key = toolmod._name_key(name)
        return bool(key) and key not in toolmod._ctx_name_keys(ctx)

    def _id_ok(self, ctx, tid) -> bool:
        t = str(tid or "").strip()
        return not t or self._upcoming(ctx, t) is not None or t in self.lookup_ids

    # ── pretend writes ──
    async def _create(self, a: dict, ctx):
        pre = toolmod.create_precheck(ctx, a)          # same H7 rules as the real wrapper (save first, no placeholder)
        if pre is not None:
            return pre
        date_s, hhmm, pid = a.get("date"), a.get("time"), a.get("clinician_id")
        if not (date_s and hhmm and pid):
            return toolmod.ToolOut("Missing clinician_id, date or time. Call check_availability_v2 and use the ids tag.")
        try:                                             # M13: a time that has passed is never "booked"
            h, m = (int(x) for x in str(hhmm).split(":")[:2])
            passed = la_to_utc(str(date_s)[:10], h, m) <= self.now
        except (TypeError, ValueError):
            passed = False
        if passed:
            return toolmod.ToolOut("NOT AVAILABLE: that time has already passed. Call check_availability_v2 again and "
                                   "offer new times.")
        clinic = toolmod._clinic(a.get("location")) or (ctx.active_lead or {}).get("preferred_location") or CLINICS[0]
        vt = a.get("visit_type") if a.get("visit_type") in VISIT_TYPES else "evaluation"
        when, prov = _when(date_s, hhmm), self._provider(pid)
        if not confirm_gate(self.pending, "create_appointment_v2", a, self.now):
            return toolmod.ToolOut(toolmod.sms_wording(
                f"CONFIRM FIRST: not booked yet. Read it back and ask: \"That's {prov} on {when} at our {clinic} clinic. "
                "Shall I book that?\" Then stop and wait. Only after the caller's clear yes, call create_appointment_v2 "
                "again with the same arguments plus confirmed=true. If they say no or change their mind, don't book."))
        tid = f"sandbox-{uuid.uuid4().hex[:8]}"
        first = toolmod._first(a.get("name")).title()
        visit = {"id": f"sandbox-appt-{tid}", "tebra_appointment_id": tid, "appointment_date": date_s,
                 "appointment_time": hhmm, "location": clinic, "service": a.get("service") or "Physical Therapy",
                 "patient_name": a.get("name"), "clinician": prov, "clinician_id": pid, "visit_type": vt}
        self.state.setdefault("visits", []).append(visit)
        self.visits[tid] = _visit_row(tid, date_s=date_s, time_s=hhmm, clinic=clinic, service=visit["service"],
                                      patient=str(a.get("name")), clinician=prov, clinician_id=pid, visit_type=vt)
        lid = toolmod.lead_for_booking(ctx, a.get("name"))
        if lid:
            self.state.setdefault("booked_lead_ids", []).append(lid)
        self._do("create_appointment_v2", f"Would book {VISIT_TYPES[vt]['label']} for {a.get('name')} with {prov} on "
                                          f"{when} at {clinic} (Tebra + text confirmation)")
        return toolmod.ToolOut(toolmod.sms_wording(
            f"BOOKED: {VISIT_TYPES[vt]['label']} with {prov} on {when} at our {clinic} clinic"
            f"{' for ' + first if first else ''}. Confirm these details to the caller. "
            f"[ids (do not read aloud): appointment_id:{visit['id']} tebra_id:{tid} tebra_patient_id:sandbox]"),
            side_effect=True)

    def _refuse_or_unknown(self, a: dict, ctx):
        if a.get("patient_full_name") and self._name_refused(ctx, a["patient_full_name"]):
            return toolmod.ToolOut(toolmod.REFUSE_NAME_TEXT, needs_staff=toolmod.REFUSE_NAME_STAFF)
        if not self._id_ok(ctx, a.get("tebra_appointment_id")):
            return toolmod.ToolOut(toolmod.UNKNOWN_ID_TEXT)
        if not str(a.get("tebra_appointment_id") or "").strip():
            return toolmod.ToolOut("Which visit? Call lookup_visits (or use the id from CONTEXT), then call again.")
        return None

    def _late(self, ctx, tid, action: str):
        u = self._upcoming(ctx, tid)
        if u and u.get("late"):
            text = toolmod.sms_wording(inb.late_change_reply(action, _when(u["date"], u.get("time")), tid))
            return toolmod.ToolOut(text, needs_staff=toolmod._staff_from_text(text))
        return None

    async def _reschedule(self, a: dict, ctx):
        bad = self._refuse_or_unknown(a, ctx)
        if bad:
            return bad
        tid = str(a["tebra_appointment_id"])
        late = self._late(ctx, tid, "move")
        if late:
            return late
        old = self._upcoming(ctx, tid) or {}
        oldv = self._visit(tid) or {}
        date_s, hhmm = a.get("new_date"), a.get("new_time")
        if not (date_s and hhmm):
            return toolmod.ToolOut("Missing new_date or new_time. Call check_availability_v2 first.")
        pid = a.get("clinician_id") or oldv.get("clinician_id")
        prov = self._provider(pid) if a.get("clinician_id") else (oldv.get("clinician") or self._provider(pid))
        clinic = toolmod._clinic(a.get("location")) or old.get("location") or CLINICS[0]
        old_when, when = _when(old.get("date") or "", old.get("time")), _when(date_s, hhmm)
        if not confirm_gate(self.pending, "reschedule_appointment_v2", a, self.now):
            return toolmod.ToolOut(toolmod.sms_wording(
                f"CONFIRM FIRST: not changed yet. Read it back and ask: \"I'll move your {old_when} appointment to "
                f"{prov} on {when} at our {clinic} clinic. Shall I go ahead?\" Then stop and wait. Only after their "
                "clear yes, call reschedule_appointment_v2 again with the same arguments plus confirmed=true."))
        new_tid = f"sandbox-{uuid.uuid4().hex[:8]}"
        vt = a.get("visit_type") or oldv.get("visit_type") or "evaluation"
        vt = vt if vt in VISIT_TYPES else "evaluation"
        self.state.setdefault("removed", []).append(tid)
        self.state["visits"] = [v for v in self.state.get("visits") or [] if v.get("tebra_appointment_id") != tid]
        self.state["visits"].append({"id": f"sandbox-appt-{new_tid}", "tebra_appointment_id": new_tid,
                                     "appointment_date": date_s, "appointment_time": hhmm, "location": clinic,
                                     "service": old.get("service") or "Physical Therapy",
                                     "patient_name": old.get("patient_name"), "clinician": prov,
                                     "clinician_id": pid, "visit_type": vt})
        self.lookup_ids.add(new_tid)
        self._do("reschedule_appointment_v2", f"Would move the {old_when} visit to {prov} on {when} at {clinic} "
                                              "(new visit made first, then the old one removed in Tebra)")
        return toolmod.ToolOut(toolmod.sms_wording(
            f"RESCHEDULED: {VISIT_TYPES[vt]['label']} moved to {prov} on {when} at our {clinic} clinic. "
            f"[ids (do not read aloud): tebra_id:{new_tid}]"), side_effect=True)

    async def _cancel(self, a: dict, ctx):
        bad = self._refuse_or_unknown(a, ctx)
        if bad:
            return bad
        tid = str(a["tebra_appointment_id"])
        late = self._late(ctx, tid, "cancel")
        if late:
            return late
        old = self._upcoming(ctx, tid) or {}
        when, clinic = _when(old.get("date") or "", old.get("time")), old.get("location") or "the"
        if not confirm_gate(self.pending, "cancel_appointment_v2", a, self.now):
            return toolmod.ToolOut(toolmod.sms_wording(
                f"CONFIRM FIRST: not cancelled yet. Ask: \"Just to confirm, you'd like to cancel your {when} appointment "
                f"at our {clinic} clinic?\" Then wait for their clear yes and call cancel_appointment_v2 again with the "
                "same arguments plus confirmed=true."))
        self.state.setdefault("removed", []).append(tid)
        self.state["visits"] = [v for v in self.state.get("visits") or [] if v.get("tebra_appointment_id") != tid]
        self._do("cancel_appointment_v2", f"Would cancel the {when} visit at {clinic} (Tebra delete + text)")
        return toolmod.ToolOut(toolmod.sms_wording(
            f"CANCELLED: their {when} appointment at our {clinic} clinic is cancelled. Tell them, and ask if they "
            "want a new time."), side_effect=True)

    async def _lookup(self, a: dict, ctx):
        name = a.get("patient_full_name")
        if not name and not ctx.multiple_matches:
            known = (ctx.active_lead or {}).get("full_name") or (ctx.upcoming[0].get("patient_name") if ctx.upcoming else None)
            if known and len(str(known).split()) >= 2:
                name = known
        if not name:
            return toolmod.ToolOut("Ask for the patient's first and last name (one question), then call lookup_visits again.")
        if self._name_refused(ctx, name):
            return toolmod.ToolOut(toolmod.REFUSE_NAME_TEXT, needs_staff=toolmod.REFUSE_NAME_STAFF)
        fn = toolmod._first(name)
        items = []
        for u in ctx.upcoming:
            if toolmod._first(u.get("patient_name")) != fn:
                continue
            v = self._visit(u.get("tebra_appointment_id")) or {}
            try:
                h, m = (int(x) for x in str(u.get("time")).split(":")[:2])
                start_min = h * 60 + m
            except (TypeError, ValueError):
                start_min = None
            items.append({"date": u["date"], "start_min": start_min, "clinician": v.get("clinician") or "your therapist",
                          "clinician_id": v.get("clinician_id"), "clinic": u.get("location") or CLINICS[0],
                          "visit_type": v.get("visit_type") if v.get("visit_type") in VISIT_TYPES else "evaluation",
                          "tebra_appointment_id": u.get("tebra_appointment_id"),
                          "appointment_id": u.get("appointment_id"), "late": u.get("late")})
            self.lookup_ids.add(str(u.get("tebra_appointment_id")))
        return toolmod.ToolOut(toolmod.sms_wording(inb.format_lookup_reply(items, AVAILABILITY_WINDOW_DAYS)))

    async def _save_contact(self, a: dict, ctx):
        full = " ".join(str(a.get("full_name") or "").split())
        problem = toolmod.save_name_problem(full)
        if problem:
            return toolmod.ToolOut(problem)
        old = self.state.get("contact") or {}
        if str(old.get("full_name") or "").lower() == full.lower():
            return toolmod.ToolOut("SAVED: contact already on file. Carry on (do not mention saving).")
        contact = {k: " ".join(str(a.get(k) or "").split())[:200] for k in
                   ("reason", "location", "service", "referral", "insurance")}
        contact = {k: v for k, v in contact.items() if v}
        contact.update(full_name=full, at=_iso(self.now))
        self.state["contact"] = contact
        f, l = _split2(full)
        lead = _lead_row("sandbox-lead-saved", f, l, {"service": contact.get("service"),
                                                       "clinic": toolmod._clinic(contact.get("location"))},
                         self.now, metadata={"source": "sms_agent"}, sms_sent_at=_iso(self.now))
        toolmod._adopt(ctx, lead)
        bits = [f"{k} {contact[k]}" for k in ("location", "service", "reason", "referral", "insurance") if contact.get(k)]
        self._do("save_contact", f"Would save a new lead: {full}" + (f" ({'; '.join(bits)})" if bits else ""))
        return toolmod.ToolOut("SAVED: contact created. Carry on (do not mention saving).", side_effect=True)

    async def _log_outcome(self, a: dict, ctx):
        status = str(a.get("crm_status") or "complete").strip().lower()
        status = status if status in toolmod._STATUS else "complete"
        summary = " ".join(str(a.get("summary") or "").split())[:1000]
        no_text, no_call = bool(toolmod._DNT_RE.match(summary)), bool(toolmod._NO_CALL_RE.match(summary))
        staff = None
        if no_text and no_call:
            staff = "asked to stop calls/texts: " + (summary[:300] or "-")
        elif no_call:
            staff = "asked not to be called (texts OK), moved to manual follow-up: " + (summary[:300] or "-")
        elif no_text:
            staff = "asked to stop texts (calls OK): " + (summary[:300] or "-")
        elif status == "manual_follow_up":
            staff = summary[:300] or "follow-up needed"
        if no_call:
            self.state["do_not_call"] = True
        extra = (" + stop texts to this number" if no_text else "") + (" + never call again (do not call)" if no_call else "")
        self._do("log_outcome", f"Would log outcome {status}{extra}: {summary[:250] or '-'}")
        return toolmod.ToolOut("SAVED: outcome logged. Do not mention it.", side_effect=True, needs_staff=staff,
                               opt_out=no_text)

    async def _handoff(self, a: dict, ctx):
        reason = " ".join(str(a.get("reason") or "wants the front desk").split())[:300]
        best = " ".join(str(a.get("best_time") or "").split())[:120] or None
        summary = " ".join(str(a.get("summary") or "").split())[:600] or None
        late = reason.upper().startswith(toolmod.RUNNING_LATE)
        full_reason = reason + (f" | best time: {best}" if best else "") + (
            f" | {summary}" if summary and summary != reason else "")
        self._do("handoff_to_staff", f"Would flag for the front desk: {full_reason}")
        if late:
            return toolmod.ToolOut("SAVED: the front desk will see it. Text only: \"Thanks, I'll let the front desk know.\" "
                                   "Never give a phone number.", side_effect=True, needs_staff=full_reason)
        return toolmod.ToolOut("SAVED: the front desk will reach out (Mon-Fri 7 AM-7 PM Pacific). Tell them that in one "
                               "short line; never give a phone number.", side_effect=True, needs_staff=full_reason)

    def export(self) -> None:
        live = [(k, at) for k, at in self.pending.items() if _fresh(at, self.now)]
        self.state["pending"] = [[k, _iso(at)] for k, at in sorted(live, key=lambda x: x[1])[-5:]]
        self.state["lookup_ids"] = sorted(self.lookup_ids)[-20:]
        self.state["clinicians"] = dict(list(self.clinicians.items())[-30:])


# ─── model wrapper: chosen model + token count ───────────────────────────────

class MeteredLLM:
    def __init__(self, inner, model: str):
        self.inner, self.model = inner, model
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}

    async def chat(self, *, model, messages, tools, timeout):
        out = await self.inner.chat(model=self.model, messages=messages, tools=tools, timeout=timeout)
        u = (out or {}).get("usage") or {}
        self.usage["input_tokens"] += int(u.get("prompt") or 0)
        self.usage["output_tokens"] += int(u.get("completion") or 0)
        self.usage["cached_tokens"] += int(u.get("cached") or 0)
        return out

    def report(self) -> dict:
        u = dict(self.usage)
        p = next((v for k, v in PRICES.items() if self.model == k or self.model.startswith(k + "-")), None)
        if p is None:
            u["est_usd"] = None
        else:
            fresh = max(u["input_tokens"] - u["cached_tokens"], 0)
            u["est_usd"] = round((fresh * p[0] + u["cached_tokens"] * p[1] + u["output_tokens"] * p[2]) / 1e6, 6)
        return u


# ─── the run ─────────────────────────────────────────────────────────────────

def _add_usage(out: dict) -> None:
    """Adds the safety classifier's tokens / cost (if it ran) into this turn's usage."""
    su = out.pop("safety_usage", None)
    if not su:
        return
    u = out["usage"]
    for k in ("input_tokens", "output_tokens", "cached_tokens"):
        u[k] = int(u.get(k) or 0) + int(su.get(k) or 0)
    if su.get("est_usd") is not None and u.get("est_usd") is not None:
        u["est_usd"] = round(u["est_usd"] + su["est_usd"], 6)


def _sum_usage(a: dict | None, b: dict | None) -> dict | None:
    """Two classifier usage reports (safety + intent) added up."""
    if not a or not b:
        return a or b
    u = {k: int(a.get(k) or 0) + int(b.get(k) or 0) for k in ("input_tokens", "output_tokens", "cached_tokens")}
    u["est_usd"] = (None if a.get("est_usd") is None or b.get("est_usd") is None
                    else round(a["est_usd"] + b["est_usd"], 6))
    return u


def clean_state(raw) -> dict:
    """The browser's echo of our last `state` (made-up data only). Bad / too big -> start fresh."""
    if not isinstance(raw, dict):
        return {}
    try:
        if len(json.dumps(raw)) > STATE_MAX_CHARS:
            return {}
    except (TypeError, ValueError):
        return {}
    keep = ("contact", "visits", "removed", "pending", "lookup_ids", "clinicians", "notes", "opted_out",
            "do_not_call", "booked_lead_ids")
    st = {k: raw[k] for k in keep if k in raw}
    for k in ("opted_out", "do_not_call"):           # only a real JSON true counts ("false" is not opted out)
        if k in st and st[k] is not True:
            st[k] = False
    for k in ("visits", "removed", "pending", "lookup_ids", "notes", "booked_lead_ids"):
        if not isinstance(st.get(k, []), list):
            st.pop(k)
    return st


def _gate(blocked: str | None, note: str | None) -> dict:
    return {"blocked_by": blocked, "note": note}


def _merge(old: str | None, new: str | None) -> str | None:
    return merge_staff_reason(old, new) if new else old


async def run_chat(req: dict, *, rid: str, llm=None, real_now: datetime | None = None) -> dict:
    """One test-chat turn. `req` is the validated request dict (see sms_test_chat.TestChatIn). Never writes."""
    sc = clean_scenario(req.get("scenario") or {})
    history = list(req.get("history") or [])
    new_texts = [str(t) for t in req.get("new_texts") or []]
    state = clean_state(req.get("state"))
    model = req.get("model") or agent_model()
    now = resolve_clock(req.get("clock"), real_now)
    ctx, visits = build_ctx(sc, history, now, state, req.get("memory_summary"))
    first = (sc.get("first_name") or "").strip()

    replies: list[str] = []
    gate = _gate(None, None)
    needs: str | None = None
    out = {"replies": replies, "gate": gate, "would_do": [], "needs_staff": None, "tools": [],
           "usage": {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "est_usd": 0.0},
           "clock_used": now.astimezone(CLINIC_TZ).isoformat(), "model": model, "state": state, "tool_notes": None}

    safety_note = None

    def finish(outcome: str) -> dict:
        _add_usage(out)
        if safety_note:
            out["gate"]["note"] = ((out["gate"].get("note") or "") + " " + safety_note).strip()
        out["needs_staff"] = {"reason": needs} if needs else None
        logger.info("[%s] sms test-chat kind=%s model=%s texts=%d hist=%d outcome=%s gate=%s tools=%d would_do=%d "
                    "replies=%d staff=%s", rid, sc.get("kind"), model, len(new_texts), len(history), outcome,
                    out["gate"]["blocked_by"] or "-", len(out["tools"]), len(out["would_do"]), len(replies),
                    bool(needs))
        return out

    # ── 1. carrier keywords, in code (same classify as the webhook; each text on its own) ──
    opted_out = state.get("opted_out") is True
    agent_texts: list[str] = []
    own = "" if cfg.SMS_OWN_KEYWORD_REPLIES else " In production Twilio's own opt-out service sends its reply."
    for t in new_texts:
        kw = keywords.classify(t, opted_out)
        if kw == "stop":
            if not opted_out:
                replies.append(pipeline.STOP_TEXT)
            if keywords.is_bare_cancel(t):
                needs = _merge(needs, pipeline.CANCEL_STAFF_REASON)
            opted_out = True
            out["gate"] = _gate("stop", "STOP handled by code (not Elliot): this number is now opted out, no more "
                                        "texts until START." + own)
        elif kw == "start":
            if opted_out:
                replies.append(pipeline.START_TEXT)
            opted_out = False
            out["gate"] = _gate("start", "START handled by code (not Elliot)." + own
                                + ("" if replies else " The number was not opted out, so no reply."))
        elif kw == "help":
            replies.append(pipeline.HELP_TEXT)
            out["gate"] = _gate("help", "HELP handled by code (not Elliot)." + own)
        else:
            agent_texts.append(t)
    state["opted_out"] = opted_out
    if opted_out:
        if agent_texts and quiet_hours.looks_like_medical_emergency(" ".join(agent_texts)):
            needs = _merge(needs, pipeline.OPTED_OUT_EMERGENCY_REASON)
        if agent_texts:
            # fix round 4 (L7): same self-harm decision as everyone; the 988 line goes out even when opted out
            clf0 = None
            if llm is None:
                real0 = safety._classifier_llm()
                clf0 = MeteredLLM(real0, summary_model()) if real0 is not None else None
            v0 = await safety.decide(" ".join(agent_texts), night=quiet_hours.in_quiet_hours(now), llm=clf0, rid=rid)
            if v0.level == "unclear" and not v0.upgrade:
                needs = _merge(needs, pipeline.OPTED_OUT_SELF_HARM_CHECK)      # M2: "im done" only: no 988 text
            elif v0.level in ("clear", "unclear"):
                replies.append(quiet_hours.SELF_HARM_REPLY)
                needs = _merge(needs, pipeline.OPTED_OUT_SELF_HARM_REASON if pipeline.safety_clear(
                    v0.level, quiet_hours.in_quiet_hours(now)) else pipeline.OPTED_OUT_SELF_HARM_CHECK)
        if not out["gate"]["blocked_by"]:
            out["gate"] = _gate("stop", "This number opted out (STOP earlier): nothing is sent until they text START.")
        return finish("opted_out")
    if not agent_texts:
        return finish("keyword")
    if out["gate"]["blocked_by"]:
        out["gate"]["note"] += " The other texts went to Elliot."

    # ── 2. rows like the pipeline sees them (photo-only texts, emergency, rate limit, quiet hours) ──
    rows = [{"id": f"sandbox-new{i}", "message": t, "created_at": _iso(now), "intent": None,
             **({"meta": {"num_media": 1}} if t.strip() == PHOTO_TOKEN else {})} for i, t in enumerate(agent_texts)]
    rows = [{**r, "message": PHOTO_TOKEN} if r.get("meta") else r for r in rows]
    msgs, media_only = pipeline._agent_msgs(rows)
    if any(r.get("meta") for r in rows):
        needs = _merge(needs, pipeline.PHOTO_REASON)
    all_text = " ".join(m.get("message") or "" for m in msgs)
    # fix round 3: same self-harm decision as the pipeline (obvious regex | classifier on risky words | none).
    # The classifier runs only on a real run (llm not injected) and is metered into this turn's usage.
    clf = None
    if llm is None:
        real = safety._classifier_llm()
        clf = MeteredLLM(real, summary_model()) if real is not None else None
    verdict = await safety.decide(all_text, night=quiet_hours.in_quiet_hours(now), llm=clf, rid=rid)
    if clf is not None and verdict.source in ("model", "failsafe"):
        out["safety_usage"] = clf.report()
    out["safety"] = {"level": verdict.level, "source": verdict.source, "ms": verdict.ms}
    safety_note = (f"Self-harm check (model): {verdict.level}, {verdict.ms / 1000:.1f} s." if verdict.source == "model"
                   else f"Self-harm check failed ({verdict.ms / 1000:.1f} s): treated as {verdict.level}."
                   if verdict.source == "failsafe" else None)
    emergency = quiet_hours.looks_like_medical_emergency(all_text)
    if pipeline.safety_clear(verdict.level, quiet_hours.in_quiet_hours(now), verdict.upgrade):
        # H5/H6: same as the pipeline: fixed 988 + 911 line right away (day or night) + staff flag, no AI reply
        replies.append(quiet_hours.SELF_HARM_REPLY)
        needs = _merge(needs, pipeline.SELF_HARM_REASON)
        out["gate"] = _gate("self_harm", "Self-harm wording: code sends the fixed 988 / 911 line right away (day or "
                                         "night) and flags the front desk. Elliot does not answer these texts.")
        return finish("self_harm")
    if verdict.level == "unclear":
        needs = _merge(needs, pipeline.SELF_HARM_CHECK_REASON)          # same as the pipeline (fix round 2 F2)

    hist_in = [_parse_at(h.get("at")) for h in history if h.get("role") == "user"]
    n2 = len(agent_texts) + sum(1 for d in hist_in if d and d >= now - timedelta(minutes=2))
    nday = len(agent_texts) + sum(1 for d in hist_in if d and d >= now - timedelta(hours=24))
    burst = sum(len((m.get("message") or "").strip()) for m in msgs)
    if nday > cfg.SMS_RATE_MAX_PER_DAY or (n2 > cfg.SMS_RATE_MAX_PER_2MIN and burst > pipeline.BURST_CHARS):
        if emergency:
            replies.append(quiet_hours.EMERGENCY_REPLY)
        needs = _merge(needs, f"too many texts ({n2} in 2 min, {nday} in 24h), AI paused")
        out["gate"] = _gate("rate_limit", f"Too many texts ({n2} in 2 min, {nday} in 24h): the AI pauses and the "
                                          "front desk is flagged.")
        return finish("rate_limited")

    run_now = now
    if quiet_hours.in_quiet_hours(now):
        run_now = quiet_hours.next_release_utc(now)
        when = run_now.astimezone(CLINIC_TZ)
        held = f"{when.strftime('%a %b')} {when.day} at {format_12hr(when.hour, when.minute)} Pacific"
        held_short = f"{format_12hr(when.hour, when.minute)} Pacific ({when.strftime('%a %b')} {when.day})"
        if emergency:
            replies.append(quiet_hours.safety_reply(all_text))
            needs = _merge(needs, "possible emergency texted at night, 911 line sent")
            out["gate"] = _gate("emergency_911", f"Night + possible emergency: the 911 line goes out right away (code). "
                                                 f"Elliot's reply below is held until {held}.")
        else:
            out["gate"] = _gate("quiet_hours_hold", f"Night hours (9 PM-8 AM Pacific): nothing is sent now. Elliot "
                                                    f"would send this at {held_short}.")
    elif emergency:
        needs = _merge(needs, pipeline.DAY_EMERGENCY_REASON)
        out["gate"] = _gate(out["gate"]["blocked_by"], ((out["gate"]["note"] or "") + " Possible emergency (daytime): "
                            "Elliot answers and the front desk is flagged.").strip())
    out["clock_used"] = run_now.astimezone(CLINIC_TZ).isoformat()
    night = quiet_hours.any_at_night([_iso(now)], run_now)
    if run_now != now:
        # M8: like prod (build_context runs at the 08:00 release), visits + the 12-hour LATE mark are judged at the
        # time the held reply runs; a night text about a visit inside 12 h flags the front desk right away
        ctx.upcoming = ctxmod._upcoming_rows(list(visits.values()), run_now)
        late_reason = ctxmod.night_visit_flag(all_text, ctx.upcoming, now)
        if late_reason:
            needs = _merge(needs, late_reason)

    def night_line(text: str) -> str:
        return quiet_hours.with_night_911(text) if night else text

    if media_only:
        replies.append(night_line(pipeline.MMS_TEXT))
        out["gate"] = _gate("mms", "Photo only: code answers that Elliot can only read text, and the front desk is "
                                   "flagged to look at the photo.")
        return finish("mms")

    # ── 3. the agent (same run_agent: prompt, CONTEXT render, guard), pretend writes, chosen model ──
    inner = llm or get_llm()
    if inner is None:
        raise NoAIKey("OPENAI_API_KEY not set")
    metered = MeteredLLM(inner, model)
    tools = SandboxTools(state, visits, run_now, first)
    _install_clock_hooks()
    from app.services import twilio_service
    tok_now = SANDBOX_NOW.set(run_now)
    tok_rec = twilio_service.SMS_RECORD_CTX.set(True)          # belt and braces: nothing here may text anyone
    tok_safety = safety.SAFETY_LEVEL.set(verdict.level)
    agent_msgs = [{**m, "created_at": _iso(now)} for m in msgs]
    # intent round: the yes / no classifier runs only on a real run (llm not injected), metered into usage
    iclf = None
    if llm is None:
        ireal = intent_mod._classifier_llm()
        iclf = MeteredLLM(ireal, intent_mod._model()) if ireal is not None else None
    sink = agentmod.AgentResult()             # same as the pipeline: a finished write survives an outer timeout
    tok_sink = agentmod.RESULT_SINK.set(sink)
    try:
        res = await asyncio.wait_for(
            agentmod.run_agent(TEST_PHONE, agent_msgs, rid=rid, llm=metered, now_utc=run_now, ctx=ctx,
                               tool_dispatch=tools, intent_llm=iclf), timeout=pipeline.AGENT_TIMEOUT_SECONDS)
    except Exception as e:
        res = None
        logger.error("[%s] sms test-chat agent failed: %s", rid, type(e).__name__)
        text, staff = agentmod.write_confirm_text(sink.writes)
        if text:
            sink.error, sink.reply, sink.no_reply, sink.write_confirm = type(e).__name__, text, False, True
            sink.side_effects, sink.needs_staff = True, sink.needs_staff or staff
            res = sink
    finally:
        agentmod.RESULT_SINK.reset(tok_sink)
        SANDBOX_NOW.reset(tok_now)
        twilio_service.SMS_RECORD_CTX.reset(tok_rec)
        safety.SAFETY_LEVEL.reset(tok_safety)
    tools.export()
    out["usage"] = metered.report()
    it = getattr(res, "intent", None) if res is not None else None
    if it is not None:
        out["intent"] = {"intent": it.intent, "confidence": it.confidence, "source": it.source, "ms": it.ms}
        if iclf is not None and it.source in ("model", "failsafe"):
            out["safety_usage"] = _sum_usage(out.pop("safety_usage", None), iclf.report())
            safety_note = ((safety_note + " ") if safety_note else "") + (
                f"Yes/no check (model): {it.intent} {it.confidence:.2f}, {it.ms / 1000:.1f} s."
                if it.source == "model" else f"Yes/no check failed ({it.ms / 1000:.1f} s): not a yes.")
    out["would_do"] = tools.would_do
    if res is None:
        if emergency and quiet_hours.EMERGENCY_REPLY not in replies:
            replies.append(quiet_hours.EMERGENCY_REPLY)
        needs = _merge(needs, "AI error, please reply to this text")
        replies.append(night_line(pipeline.FALLBACK_TEXT))
        return finish("fallback")
    out["tools"] = list(res.tools or [])
    needs = _merge(_merge(needs, tools.staff), res.needs_staff)
    reply = (res.reply or "").strip()
    if res.no_reply or not reply:
        out["gate"]["note"] = ((out["gate"]["note"] or "") + " Elliot chose not to reply ([NO_REPLY]).").strip()
        outcome = "no_reply"
    else:
        reply = night_line(reply)
        replies.append(reply)
        outcome = "replied"
        if res.tool_notes:
            out["tool_notes"] = res.tool_notes
            notes = [n for n in state.get("notes") or [] if isinstance(n, dict)][-(NOTES_KEEP - 1):]
            state["notes"] = notes + [{"reply": reply, "notes": res.tool_notes}]
    if res.opt_out:
        state["opted_out"] = True
        out["gate"]["note"] = ((out["gate"]["note"] or "") + " Elliot logged 'do not text': after this reply the "
                               "number is opted out.").strip()
    if res.error and getattr(res, "write_confirm", False):
        out["gate"]["note"] = ((out["gate"]["note"] or "") + f" AI error ({res.error}) after a finished write: code "
                               "sent the confirmation from the tool result.").strip()
    elif res.error:
        out["gate"]["note"] = ((out["gate"]["note"] or "") + f" AI error ({res.error}): fallback text.").strip()
    return finish(outcome)
