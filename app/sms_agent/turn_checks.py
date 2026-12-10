"""
Pure helpers for the human-edge fixes (Dec 10 2026, REPORT_human_edge.md H1-H4, M2-M5, M10, M17). Unit-tested in
tests/test_sms_human_edge.py. No I/O here; agent.py uses them.

  affirmation(text, last_ours)   a clear YES to our read-back: wrapper over intent.is_confirm (intent round: word lists retired)
  pick_index(text)               'first' / '2nd one' / 'the last one' -> 0 / 1 / -1 (M10)
  offered_times(text)            the times in our text, in order, with the clinician first name after "with"
  pending_question(text)         our text ended in a question (night 911 line ignored); 'Anything else?' is not one
  readback_question(text)        a read-back: a time + a book / move / cancel question
  readback_matches(...)          our previous text read back exactly the date / time / clinician / clinic of a write
  sent_note(msgs, now)           "Sent Thu Dec 10 11:00 PM ... 'tomorrow' = Fri Dec 11" for held night texts (H3)
  nudge_reason(...)              which one-time correction a final reply needs (H1 / M2 / M3)
  foreign_script(text)           letters from non-Latin scripts (M5 / M17)
  prefers_texts(text)            "don't call me, just text" (H4)
  promises_staff(text)           the reply promises front-desk contact / asks the best callback time (H4 / M4)
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

from app.utils.time_utils import CLINIC_TZ, format_12hr

NIGHT_LINE = "If this is an emergency, call 911."

# ─── H2: clear yes. Intent round (Dec 11 2026): the yes / no word lists are RETIRED. The decision is
# app/sms_agent/intent.py (vetoes + an exact one-token fast path in code, else one cheap model call). These
# wrappers keep the old names for callers / tests.
_TAPBACK_YES = re.compile(r"^\s*(liked|loved|emphasi[sz]ed)\s+[\"“”'‘«]", re.IGNORECASE)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAYS_RE = "|".join(_WEEKDAYS + ("tomorrow", "today"))


def _tokens(text: str) -> list[str]:
    t = unicodedata.normalize("NFKC", str(text or "")).lower().replace("’", "'")
    t = re.sub(r"(.)\1{2,}", r"\1", t)          # "yesss" -> "yes", "okkk" -> "ok"
    return re.findall(r"[a-zí']+", t)


def _tap_quote(raw: str) -> str:
    q = re.sub(r"^\s*\w+(\s+at)?\s+", "", raw, count=1).strip()
    q = q.strip("\"“”'‘’«» ").rstrip("…").rstrip(".").strip()
    return q


def _same_message(quote: str, ours: str | None) -> bool:
    a, b = _norm(quote).strip("\"“”'‘’ .…"), _norm(_body(ours)).strip("\"“”'‘’ .…")
    if not a or not b:
        return False
    return a[:40] in b or b[:40] in a


def readback_action(last_ours: str | None) -> str | None:
    """'cancel' / 'move' / 'book' = what our last question asks to do (its last sentence), else None."""
    if not last_ours:
        return None
    body = _body(last_ours).lower()
    q = re.split(r"(?<=[.!])\s+", body)[-1]
    for part in (q, body):          # the question first; 'Does that work?' -> what the whole text was about
        if re.search(r"\bcancel", part):
            return "cancel"
        if re.search(r"\b(move|reschedul|switch)", part):
            return "move"
        if re.search(r"\b(book|schedule|reserve|lock|grab)", part):
            return "book"
    return "book" if re.search(r"\b(confirm|work|sound)", q) else None


def affirmation(text: str | None, last_ours: str | None = None, action: str | None = None) -> bool:
    """A clear YES to our last text: intent.is_confirm (vetoes, exact fast path 'yes' / 'ok' / 'k' / 👍 ..., else
    the classifier decision of the current run; no decision = NOT a yes)."""
    from app.sms_agent import intent
    return intent.is_confirm([text], last_ours)


def all_affirm(texts: list[str], last_ours: str | None = None) -> bool:
    """All new texts together are a clear yes to our last text (one classifier decision for the set)."""
    from app.sms_agent import intent
    return intent.is_confirm(texts, last_ours)


# ─── M10: "the first one" / "2nd" picks ─────────────────────────────────────
_ORD = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3, "last": -1}
_PICK = re.compile(r"(?<!\bmy )(?<!\bour )(?<!\bat )(?<!\byour )\b(first|1st|second|2nd|third|3rd|fourth|4th|last)\b"
                   r"(?!\s+(?:visit|appointment|appt|eval|evaluation|session|day|week|time (?:here|there|at|in|with "
                   r"(?:you|pt))|name|of all|thing|step|class|month|year|night|step)s?\b)"
                   r"|(?:#|\boption\s*|\bnumber\s*|\bno\.?\s*)([1-4])\b", re.IGNORECASE)


def pick_index(text: str | None) -> int | None:
    m = _PICK.search(str(text or ""))
    if not m:
        return None
    return _ORD[m.group(1).lower()] if m.group(1) else int(m.group(2)) - 1


_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\.?(?:\s+with\s+([A-Z][a-zA-Z'-]+))?", re.IGNORECASE)


def offered_times(text: str | None) -> list[tuple[str, str | None]]:
    """[(HH:MM 24h, clinician first name or None), ...] in the order our text listed them."""
    return [(t, who) for t, who, _md in offered_slots(text)]


_MD = re.compile(r"\b(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|"
                 r"mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.? (\d{1,2})(?:st|nd|rd|th)?\b", re.IGNORECASE)
_MON3 = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def offered_slots(text: str | None) -> list[tuple[str, str | None, tuple[int, int] | None]]:
    """[(HH:MM, clinician first name, (month, day) or None)] in order; a time takes the last date named before it
    ("Wednesday, December 23 at 7:00 AM, Thursday, December 24 at 7:00 AM" -> 12/23 then 12/24)."""
    s = str(text or "")
    out, md, pos = [], None, 0
    for m in _TIME.finditer(s):
        dates = list(_MD.finditer(s, pos, m.start()))
        if dates:
            d = dates[-1]
            md = (_MON3.index(d.group(1).lower()[:3]) + 1, int(d.group(2)))
        h, mi, ap, who = m.groups()
        hh = int(h) % 12 + (12 if ap.lower() == "p" else 0)
        out.append((f"{hh:02d}:{mi or '00'}", who or None, md))
        pos = m.end()
    return out


# offer entries in a check_availability_v2 ids tag: "Bailey Advincula=5776 2026-12-10 11:00"
_OFFER = re.compile(r"([^|=\]\[:]+?)=(\d+) (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})")


def offers_from(text: str | None) -> list[dict]:
    return [{"name": n.strip(), "clinician_id": int(p), "date": d, "time": t}
            for n, p, d, t in _OFFER.findall(str(text or "")) if not n.strip().startswith(("location", "visit_type"))]


def pick_note(text: str | None, last_ours: str | None, offers: list[dict]) -> str | None:
    """'the 2nd one' -> which time of our last text it is (with its ids when exactly one offer matches)."""
    i = pick_index(text)
    slots = offered_slots(last_ours)
    if i is None or not slots or i >= len(slots):
        return None
    hhmm, who, md = slots[i]

    def same_day(o) -> bool:
        if not md:
            return True
        try:
            return (int(o["date"][5:7]), int(o["date"][8:10])) == md
        except (ValueError, TypeError):
            return False
    hit = [o for o in offers if o["time"] == hhmm and same_day(o)
           and (not who or o["name"].split()[0].lower() == who.lower())]
    hit = list({(o["clinician_id"], o["date"], o["time"]): o for o in hit}.values())
    label = format_12hr(int(hhmm[:2]), int(hhmm[3:]))
    day = f" on {_MONTHS[md[0] - 1].title()} {md[1]}" if md else ""
    said = str(text).strip()[:40]
    if len(hit) == 1:
        o = hit[0]
        return (f"'{said}' = the {_nth(i)} time in your last text: {label}{day} with {o['name']} "
                f"(clinician_id {o['clinician_id']}, date {o['date']}, time {o['time']}).")
    return f"'{said}' = the {_nth(i)} time in your last text: {label}{day}{' with ' + who if who else ''}."


def _nth(i: int) -> str:
    return "last" if i < 0 else ["1st", "2nd", "3rd", "4th"][i] if i < 4 else f"{i + 1}th"


# ─── our last question / read-back ──────────────────────────────────────────
_ANYTHING_ELSE = re.compile(r"\banything else\b|\bis there anything\b|\bany other questions\b|\bhelp with anything\b",
                            re.IGNORECASE)
_RB_WORDS = re.compile(r"\b(book|schedule|reserve|go ahead|confirm|lock|move|reschedul\w*|switch|cancel\w*|place|"
                       r"put (it|you)|finalize|grab|hold|request)\b|\bwork(s)? for you\b|\b(does|would) (that|this|it) "
                       r"work\b|\bsound(s)? good\b|\bis (that|this) (ok|okay|right|correct)\b", re.IGNORECASE)


def _body(text: str | None) -> str:
    return str(text or "").replace(NIGHT_LINE, " ").strip()


def pending_question(text: str | None) -> bool:
    b = _body(text)
    return b.endswith("?") and not _ANYTHING_ELSE.search(b.rsplit(".", 1)[-1] if "?" in b else b)


_YN_START = re.compile(r"^\W*(do|does|did|would|will|shall|should|can|could|is|are|was|were|may|want|wanna|"
                       r"ok|okay|sound|sounds|does that|would that|is that|that work|any)\b", re.IGNORECASE)
_ACK = {"ok", "okay", "k", "kk", "thanks", "thank", "you", "ty", "thx", "cool", "great", "got", "it", "noted", "np",
        "alright", "sounds", "good", "nice", "awesome", "perfect", "much", "so", "very", "appreciate"}


def yes_no_question(text: str | None) -> bool:
    """Our last question can be answered with a yes ('Shall I book it?', 'Want me to?', '..., right?')."""
    b = _body(text)
    if not b.endswith("?"):
        return False
    q = re.split(r"(?<=[.!])\s+", b)[-1]
    return bool(_YN_START.search(q)) or bool(re.search(r",\s*(right|ok|okay|correct)\?$", q, re.IGNORECASE))


def ack_only(texts: list[str]) -> bool:
    """'ok thanks', 'thx!!', '👍' and the like: an acknowledgement, not an answer to a which / what question."""
    toks = [t for x in texts or [] for t in _tokens(x)]
    if not toks:
        return all(not re.search(r"\w", str(x or "")) for x in texts or [])
    return all(t in _ACK for t in toks)


_CHOICE = re.compile(r"\b(rather|which|either|whichever|any of (these|those|them)|one of (these|those|them))\b|"
                     r"\b(book|grab|take|pick|choose|want|reserve|hold|schedule)\s+(one|either|any)\b", re.IGNORECASE)
_ACTION = re.compile(r"\b(book|move|reschedul\w*|cancel\w*|keep|switch|change)\b", re.IGNORECASE)


def readback_question(text: str | None) -> bool:
    """A read-back: ONE time read back + a book / move / cancel (or 'does that work?') question. Not a read-back
    (fix round 2 F5): an offer list ('... 11:30 or 12:00. Would you like me to book one?'), an either / or question
    ('Would you rather move it, or cancel it?'), 'which works?'."""
    b = _body(text)
    last_q = re.split(r"(?<=[.!])\s+", b)[-1]
    if not (b.endswith("?") and offered_times(b) and _RB_WORDS.search(last_q)):
        return False
    if _CHOICE.search(last_q):
        return False
    parts = re.split(r",?\s+\bor\b\s+", last_q)
    if len(parts) > 1 and (sum(1 for p in parts if _ACTION.search(p)) >= 2 or len(offered_times(last_q)) >= 2):
        return False
    times = offered_times(b)
    if len({t for t, _w in times}) >= 2 and re.search(r"\bor\b", b) and not _MOVE_W.search(b):
        return False                     # several times offered with "or": the texter has not picked one
    return True


_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december"]
_CLINICS = ("laguna niguel", "dana point", "mission viejo", "laguna hills", "fort fitness")


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFKC", str(text or "")).lower().replace("’", "'")
    t = re.sub(r"(\d)\s*([ap])\.?\s?m\b\.?", r"\1\2m", t)
    return " ".join(t.split())


def _time_ok(t: str, hhmm: str | None) -> bool:
    try:
        h, m = int(str(hhmm)[:2]), int(str(hhmm)[3:5])
    except (TypeError, ValueError):
        return False
    h12, ap = (h % 12 or 12), ("pm" if h >= 12 else "am")
    pats = [rf"\b{h12}:{m:02d}{ap}\b"] + ([rf"\b{h12}{ap}\b"] if m == 0 else [])
    return any(re.search(p, t) for p in pats)


def _date_ok(t: str, date_s: str | None, said_on) -> bool:
    try:
        d = datetime.fromisoformat(str(date_s)[:10]).date()
    except (TypeError, ValueError):
        return False
    named = {(_MON3.index(m.group(1).lower()[:3]) + 1, int(m.group(2))) for m in _MD.finditer(t)}
    named |= {(int(a), int(b)) for a, b in re.findall(r"\b(\d{1,2})/(\d{1,2})\b", t) if 1 <= int(a) <= 12}
    if named:
        return (d.month, d.day) in named         # an explicit date must be this date (a weekday never overrides it)
    if said_on is not None:
        if d == said_on and re.search(r"\btoday\b|\bthis (morning|afternoon|evening)\b", t):
            return True
        if d == said_on + timedelta(days=1) and re.search(r"\btomorrow\b", t):
            return True
        if 0 <= (d - said_on).days <= 6 and re.search(rf"\b{d.strftime('%A').lower()}\b", t):
            return True
    return False


def _said_on(at) -> "datetime.date | None":
    if not at:
        return None
    try:
        d = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(CLINIC_TZ).date()


def readback_matches(tool: str, args: dict, text: str | None, *, said_at=None, clinicians: dict | None = None,
                     upcoming: list[dict] | None = None, default_clinic: str | None = None) -> bool:
    """True when `text` (our previous text) read back exactly what this write will do and asked a book / move /
    cancel question. create: date + time (+ the clinician's name when our text named one, + no other clinic);
    reschedule: new date + time; cancel: the visit's date + time and the word cancel."""
    if not readback_question(text):
        return False
    t = _norm(_body(text))
    said_on = _said_on(said_at)
    a = args or {}
    if tool == "cancel_appointment_v2":
        u = next((u for u in upcoming or [] if str(u.get("tebra_appointment_id")) == str(a.get("tebra_appointment_id"))),
                 None)
        if not u:                       # a visit found by lookup_visits (not in CONTEXT): the cancel read-back
            return "cancel" in t and not _MOVE_W.search(t.rsplit(".", 1)[-1])
        return "cancel" in t and _date_ok(t, u.get("date"), said_on) and _time_ok(t, u.get("time"))
    date_s, hhmm = (a.get("new_date"), a.get("new_time")) if tool == "reschedule_appointment_v2" else (a.get("date"),
                                                                                                         a.get("time"))
    if not (_date_ok(t, date_s, said_on) and _time_ok(t, hhmm)):
        return False
    if tool == "reschedule_appointment_v2" and not re.search(r"\b(move|reschedul|switch|change)", t):
        return False
    # clinician: when our text named an offered clinician, it must be this one
    names = {str(k): str(v) for k, v in (clinicians or {}).items()}
    pid = str(a.get("clinician_id") or "")
    mine = names.get(pid, "").split()[:1]
    others = {v.split()[0].lower() for k, v in names.items() if k != pid and v.split()}
    named_other = any(re.search(rf"\b{re.escape(o)}\b", t) for o in others)
    if mine and not re.search(rf"\b{re.escape(mine[0].lower())}\b", t) and named_other:
        return False
    if not mine and pid and named_other:
        return False
    # clinic: a different clinic named in our text -> not the same booking
    loc = str(a.get("location") or default_clinic or "").lower()
    named = [c for c in _CLINICS if c in t]
    if named and loc and not any(c in loc or loc in c for c in named):
        return False
    return True


# ─── H3: when the text was sent ─────────────────────────────────────────────
def _parse(v) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _day(d) -> str:
    return f"{d.strftime('%A, %B')} {d.day}"


def sent_note(msgs: list[dict], now_utc: datetime) -> str | None:
    """When the newest text was SENT, and what today / tomorrow mean from then (a night text is answered at
    08:00 the next day; "tomorrow" still counts from the day they wrote)."""
    times = [d for d in (_parse(m.get("created_at")) for m in msgs or []) if d]
    if not times:
        return None
    sent = max(times).astimezone(CLINIC_TZ)
    now = now_utc.astimezone(CLINIC_TZ)
    base = f"Sent {_day(sent)} at {format_12hr(sent.hour, sent.minute)} Pacific."
    day = sent.date()
    if sent.hour < 4:
        return (base + f" Sent after midnight: 'tonight' / 'tomorrow' probably mean {_day(day)} (today); 'today' = "
                f"{_day(day)}. If it matters and is unclear, ask.")
    if day != now.date():
        return (base + f" Count from when they wrote it: 'today' / 'tonight' = {_day(day)}, 'tomorrow' = "
                f"{_day(day + timedelta(days=1))}" + (" (that is today)" if day + timedelta(days=1) == now.date()
                                                      else "") + ". Never count from now.")
    return base


# ─── H1 / M2 / M3: one-time correction of a final reply ─────────────────────
_ASK_CONFIRM = re.compile(
    r"\b(shall|should|can|may) i (go ahead and |just )?(book|schedule|reserve|lock|move|reschedule|cancel|place|put|"
    r"finalize|confirm|grab|hold|request)\b|\b(want|like) me to (go ahead and )?(book|schedule|reserve|lock|move|"
    r"reschedule|cancel|finalize|confirm|grab|hold|place|put)\b|\bgo ahead( and (book|move|cancel)\w*)?\?|"
    r"\b(should|shall) (we|i) (lock|book|go with)\b", re.IGNORECASE)
_GONE = re.compile(r"\bno longer (available|open)\b|\b(isn'?t|is not|not) (available|open) (anymore|any more)\b|"
                   r"\b(was|has been|got|just got|already) (just )?(taken|booked|filled)\b|\bjust (taken|filled)\b",
                   re.IGNORECASE)
# fix round 4: "Nothing has been booked yet" is not "that time was booked by someone else" (no NUDGE_GONE)
_NOT_BOOKED = re.compile(r"\b(?:nothing|not|never|hasn'?t|haven'?t|wasn'?t|isn'?t|no one|nobody)\b[^.!?]{0,20}?\b(?:taken|"
                         r"booked|filled)\b", re.IGNORECASE)
_WILL_CHECK = re.compile(r"\b(i'?ll|i will|let me|lemme|i'?m going to|going to|i'?m gonna) (quickly )?(check|look|see|"
                         r"find|confirm|verify|pull up)\b|\bone (moment|sec|second|minute)\b|\bgive me a (moment|sec|"
                         r"second|minute)\b|\bchecking (now|on that|that|availability)\b|\bbear with me\b|"
                         r"\bhold on\b|\bjust a (moment|sec|second|minute)\b", re.IGNORECASE)
_CANCEL_W = re.compile(r"\bcancel", re.IGNORECASE)
_MOVE_W = re.compile(r"\b(move|reschedul|switch)", re.IGNORECASE)

NUDGE_NO_REPLY = ("[Check by the system, not from the texter] You chose [NO_REPLY], but your last text asked them a "
                  "question (or a booking step is waiting for their answer) and their new text answers it. Do not send "
                  "[NO_REPLY]. If it is a yes to your read-back, finish it with the tool now (see the code note on "
                  "their text). Otherwise answer it in one short text.")
NUDGE_READBACK = ("[Check by the system, not from the texter] You asked them to confirm a booking, move or cancel, but "
                  "{tool} has not returned CONFIRM FIRST in this turn. Do not ask yet: call {tool} now WITHOUT "
                  "confirmed, with the exact ids (clinician_id, date, time) of that time from the tool data, then "
                  "send the read-back it gives you. {extra}")
NUDGE_GONE = ("[Check by the system, not from the texter] You said a time is no longer available, but you did not "
              "check in this turn. Never say that from memory: call check_availability_v2 now (or "
              "create_appointment_v2 without confirmed for the time they picked) and answer from the result.")
NUDGE_CHECK = ("[Check by the system, not from the texter] You said you would check, but you called no tool, so they "
               "would wait for nothing. Call the right tool now (check_availability_v2 for times) and answer with "
               "the result in this same text.")


def write_tool_for(text: str) -> str:
    if _CANCEL_W.search(text):
        return "cancel_appointment_v2"
    if _MOVE_W.search(text):
        return "reschedule_appointment_v2"
    return "create_appointment_v2"


def nudge_reason(text: str | None, no_reply: bool, *, last_ours: str | None, confirm_first: set, tools_run: list,
                 has_upcoming: bool = False, new_texts: list[str] | None = None) -> str | None:
    """Which one-time correction this final reply needs (or None). Pure. [NO_REPLY] stays allowed for a plain
    'ok thanks' to a which / what question (e.g. the intro text "what date would you like to come in?")."""
    if no_reply:
        if confirm_first:
            return NUDGE_NO_REPLY
        if pending_question(last_ours) and (yes_no_question(last_ours) or not ack_only(new_texts or [])):
            return NUDGE_NO_REPLY
        return None
    b = _body(text)
    if not b:
        return None
    ran = set(tools_run or [])
    if _ASK_CONFIRM.search(b) and offered_times(b):
        tool = write_tool_for(b)
        if tool == "create_appointment_v2" and has_upcoming and _MOVE_W.search(b):
            tool = "reschedule_appointment_v2"
        if tool not in confirm_first:
            extra = ("A new person with no name yet: ask for their first and last name instead."
                     if tool == "create_appointment_v2" else "")
            return NUDGE_READBACK.format(tool=tool, extra=extra).strip()
    if _GONE.search(_NOT_BOOKED.sub(" ", b)) and not ran & {"check_availability_v2", "create_appointment_v2", "reschedule_appointment_v2"}:
        return NUDGE_GONE
    # fix round 4 (C1 flake): save_contact / log_outcome alone do not answer "I'll check the openings"
    if _WILL_CHECK.search(b) and not ran & {"check_availability_v2", "lookup_visits", "create_appointment_v2",
                                            "reschedule_appointment_v2", "cancel_appointment_v2", "handoff_to_staff"}:
        return NUDGE_CHECK
    return None


# ─── M5 / M17: English only ─────────────────────────────────────────────────
def foreign_script(text: str | None) -> str:
    """Characters (letters / marks) from a non-Latin script: CJK, Devanagari, Gujarati, Arabic, Cyrillic ..."""
    out = []
    for ch in str(text or ""):
        cat = unicodedata.category(ch)
        if cat[0] not in ("L", "M"):
            continue
        name = unicodedata.name(ch, "")
        if "LATIN" in name or name.startswith("COMBINING") or name.startswith("MODIFIER"):
            continue
        out.append(ch)
    return "".join(out)


def strip_foreign(text: str) -> str:
    bad = set(foreign_script(text))
    s = "".join(ch for ch in text if ch not in bad)
    s = re.sub(r"\s+([.,?!])", r"\1", " ".join(s.split()))
    return s.strip()


LANGUAGE_LINE = ("I'm sorry, I can only help in English. Some of our front desk team are bilingual, so I can have "
                 "them call you. What's the best time to call?")
LANG_FIX = ("[Check by the system, not from the texter] Your reply is not in plain English. Rewrite it in English "
            "only (Latin letters). If they wrote in another language, send exactly: \"" + LANGUAGE_LINE + "\" "
            "Do not call tools.")


# ─── H4 / M4 ────────────────────────────────────────────────────────────────
# "don't call me" = a lasting wish only when nothing limits it (fix round 2 F7): "don't call me before 5" / "yet" /
# "right now" / "my husband" / "Shirley" are not a permanent do-not-call ("before 5" = a call-time preference).
_TEMP = (r"(?:before|after|until|till|til|yet|today|tonight|tomorrow|this (?:morning|afternoon|evening|week|weekend)|"
         r"right now|now|at the moment|atm|during|between|on (?:mon|tue|wed|thu|fri|sat|sun)\w*|in the (?:morning|"
         r"afternoon|evening)|at \d|\d|shirley|for (?:a|the next|now)|anymore today|till|while|"
         # fix round 3 (F7): places / days / busy now = a time limit, not a lasting do-not-call
         r"at (?:work|the office|school|my job)|on (?:the )?week(?:end|day)s?|week(?:end|day)s?|at night|"
         r"(?:in the )?(?:mornings?|evenings?|afternoons?|nights?)|(?:i'?m|im|i am) (?:in|at|driving|busy|working)|"
         r"in (?:a|class|the car)|during|when)")
_NO_CALL = re.compile(
    r"\b(?:don'?t|do not|dont|pls don'?t|please don'?t|no need to) (?:ever )?(?:call|phone|ring)(?: me)?\b"
    r"(?!\s+(?:\w+\s+){0,2}?" + _TEMP + r"\b)(?!\s+(?:my|his|her|their|the|him|them)\b)|"
    r"\bnever (?:ever )?(?:call|phone|ring) me\b|"
    r"\bno (?:more )?(?:phone )?calls\b(?!\s+(?:\w+\s+){0,2}?" + _TEMP + r"\b)|"
    r"\b(?:stop|quit) calling\b(?!\s+(?:\w+\s+){0,2}?" + _TEMP + r"\b)(?!\s+(?:my|his|her|the)\b)|"
    r"\btext only\b|\bonly text\b|\bjust text(?: me)?\b(?!\s+(?:\w+\s+){0,2}?(?:the|those|these|times|details|info|"
    r"address|link))|\btext me instead\b|"
    r"\b(?:texting|text|texts) (?:is|are|works) (?:fine|better|ok|okay|easier|best)\b|\bprefer (?:to )?(?:text|texting|"
    r"texts)\b", re.IGNORECASE)
_NO_TEXT = re.compile(r"\b(don'?t|do not|dont|stop|no more|quit) (text|texting|texts|messag)|\bjust call\b|"
                      r"\bcall me instead\b|\brather (get a )?call\b|\bprefer (a )?(phone )?call", re.IGNORECASE)
_CALL_TIME = re.compile(
    r"\b(?:don'?t|do not|dont|pls don'?t|please don'?t|no) (?:call|calls|phone|ring)(?: me)?\s+(?:\w+\s+){0,2}?"
    r"((?:before|after|until|till|til|between|during|on (?:mon|tue|wed|thu|fri|sat|sun|week|the week)\w*|in the|at \d|"
    r"this|today|tonight|tomorrow|right now|now|at (?:work|the office|school|my job|night)|week(?:end|day)s?|"
    r"(?:mornings?|evenings?|afternoons?|nights?))\b[^.!?;]{0,40})|"
    r"\b(?:only|just) call (?:me )?((?:after|before|between|on|in the|at)\b[^.!?,;]{0,30})|"
    r"\bcall me ((?:after|before|between|in the|at|on)\b[^.!?,;]{0,30})|"
    # fix round 4 (L2): "can you not call me during work hours", "can't take calls at work, after 5:30 is fine"
    r"\b(?:can|could|would|will) (?:you|u|y'?all) (?:please |pls )?not (?:call|phone|ring)(?: me)?\s+(?:\w+\s+){0,2}?"
    r"((?:before|after|until|till|between|during|while|when|in the|at|on|this|today|tonight|tomorrow|right now|now|"
    r"week(?:end|day)s?|(?:mornings?|evenings?|afternoons?|nights?))\b[^.!?;]{0,40})|"
    r"\b(?:can'?t|cannot|can not|unable to) (?:take|answer|pick up|get) (?:any |phone )?(?:calls?|the phone|phone calls)"
    r"\s+((?:at|during|while|before|after|until|in|on|when)\b[^.!?;]{0,50})|"
    r"\b((?:after|before|between) \d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)?\s+(?:is|are|works?|would be) "
    r"(?:fine|ok|okay|good|better|best|great))\b", re.IGNORECASE)


def prefers_texts(texts: list[str]) -> bool:
    """A lasting 'don't call me, just text' (-> DO NOT CALL: prefers texts). A time-limited wish is not (call_time)."""
    s = " ".join(str(t or "") for t in texts or []).replace("’", "'")
    return bool(_NO_CALL.search(s)) and not _NO_TEXT.search(s)


def call_time(texts: list[str]) -> str | None:
    """'please don't call me before 5' -> "don't call me before 5" (a call-time preference for the front desk)."""
    if prefers_texts(texts):
        return None
    s = " ".join(str(t or "") for t in texts or []).replace("’", "'")
    m = _CALL_TIME.search(s)
    if not m:
        return None
    return " ".join(m.group(0).split())[:80]


_PROMISE_STRONG = re.compile(
    # fix round 3 (N6): "Someone from billing will call you back.", "A team member will reach out", "Our billing
    # team will give you a call", "The office will contact you"
    r"\b(front desk|front office|our team|the team|team|staff|someone|somebody|they|the office|our office|the clinic|"
    r"billing|our billing (?:team|department|office)|the billing (?:team|department|office)|a (?:team|staff) member|"
    r"one of (?:our|the) (?:team|staff|team members|staff members|coordinators|therapists)|a coordinator|"
    r"(?:someone|somebody|a person|a member) (?:from|on|of|in) (?:our |the )?[a-z]+(?: (?:team|department|office|desk))?)"
    r"( team)?(?:\s+(?:will|is going to|are going to|can|should)|'ll) (?:be )?"
    r"(reach out|call|text|contact|follow up|get back|get in touch|give you a call|be in touch|reach you)\b|\b(have|ask|get) (our |the )?(front desk|team|"
    r"someone|them|staff)( team)? (to )?(call|text|reach out|contact|follow up)\b", re.IGNORECASE)
# fix round 4 (L3): "A billing specialist will contact you", "I'll have billing give you a call", "I've asked billing
# to reach out to you", "I'll make sure someone from the office calls you"
_STAFF_WHO = (r"(?:our |the |a |an |one of our )?(?:front desk|front office|billing(?: team| department| office| "
              r"specialist| coordinator| person| staff)?|team|staff|office|clinic|someone|somebody|a team member|"
              r"(?:billing |front desk |office |insurance )?(?:specialist|coordinator|representative|rep|manager|"
              r"team member|staff member|person)s?|(?:someone|somebody) (?:from|on|in|at) (?:our |the )?[a-z]+"
              r"(?: (?:team|department|office|desk))?)")
_CONTACT_V = (r"(?:call|calls|reach out|reaches out|contact|contacts|text|texts|follow up|follows up|get back|gets back|"
              r"get in touch|gets in touch|give you a call|gives you a call|be in touch|reach you|reaches you|ring you)")
_PROMISE_X = re.compile(
    r"\b(?:a|an|our|the) (?:billing |front desk |office |insurance |scheduling )?(?:specialist|coordinator|"
    r"representative|rep|manager)s? (?:will|is going to|'ll|should) (?:be )?" + _CONTACT_V + r"\b|"
    r"\b(?:i'?ll|i will|i'?m going to|let me|we'?ll|we will) (?:have|get|ask) " + _STAFF_WHO + r" (?:to )?"
    + _CONTACT_V + r"\b|"
    r"\b(?:i'?ve|i have|i|we'?ve|we have|we) (?:already )?(?:asked|told|notified|messaged|let|alerted|flagged for) "
    + _STAFF_WHO + r"\b[^.!?]{0,30}?\bto (?:" + _CONTACT_V + r")\b|"
    r"\b(?:make sure|ensure|see (?:to it )?that) " + _STAFF_WHO + r"\b[^.!?]{0,30}?\b" + _CONTACT_V + r"\b",
    re.IGNORECASE)
_BEST_TIME = re.compile(r"\bbest (time|number|way) (for (them|us|our [\w ]{1,20}|the [\w ]{1,20}|someone) )?to (call|reach)\b|\bwhen (is|would be) a good time to call\b|"
                        r"\bwhat time (works|is best|is good) (for a call|to call)\b", re.IGNORECASE)
_OFFER_Q = re.compile(r"\b(would you like|would you prefer|do you want|want me to|want (them|our|the|someone)|"
                      r"should i|shall i|like me to|like (them|our|the|someone) to|would that help|prefer)\b|"
                      r"^\W*(want|like|prefer)\b", re.IGNORECASE)
# the billing / complaint / accident line ("I can't help with that myself, but our front desk can") = a hand-off
_CANT_HELP = re.compile(r"\bcan'?t (help|assist) with (that|this|billing|[\w -]{1,30}) (myself|by text)\b",
                        re.IGNORECASE)
_PROMISE_WEAK = re.compile(r"\bi'?ll add it to the note\b|\bi'?ll (let|tell) the front desk\b|\bpass (it|this|that) "
                           r"(on|along) to\b|\bfront desk can help\b", re.IGNORECASE)


# fix round 2 F6: not a promise to this texter (the bot answer, fact lines, automatic reminders)
_CAN_DO = re.compile(r"\b(i|we) can\b|\bi'?m able to\b|\bi help (you )?with\b", re.IGNORECASE)
_NOT_PROMISE = re.compile(r"\b(text|call|email|send) you (a |an |your )?(reminder|confirmation)s?\b|\bspecific "
                          r"situation\b|\bat (your|the) (first )?(visit|evaluation|appointment)\b|\bif (you|needed)\b",
                          re.IGNORECASE)


def promises_staff(text: str | None) -> str | None:
    """'strong' = the reply promises a call / text from the team or asks the best callback time (-> handoff);
    'weak' = 'the front desk can help / I'll add it to the note' (-> staff flag only); None. An offer question
    ("Want me to have the team reach out?", "Want them to call you?") is neither: nothing is promised yet."""
    t = str(text or "").replace("’", "'").replace(NIGHT_LINE, " ")
    if (_BEST_TIME.search(t) or _CANT_HELP.search(t)
            or re.search(r"\bonly (help|text|chat|assist)\w* in english\b", t, re.IGNORECASE)):
        return "strong"        # a callback time, or the another-language line (the bilingual team must call)
    for sent in re.split(r"(?<=[.!?])\s+", t):
        m = _PROMISE_STRONG.search(sent) or _PROMISE_X.search(sent)
        if not m or (sent.rstrip().endswith("?") and _OFFER_Q.search(sent)):
            continue
        if _CAN_DO.search(sent[:m.start()]) or _NOT_PROMISE.search(sent):
            continue              # "I can help you book ... or have our front desk reach out" (what I can do)
        return "strong"
    if _PROMISE_WEAK.search(t):
        return "weak"
    return None


# ─── fix round 2 F5: "Would you rather move it?" -> a yes means MOVE, never cancel ──────────────────────────
_MOVE_OFFER = re.compile(r"\b(rather|prefer to|like to|want to|wanna|instead)\b[^?]{0,40}\b(move|reschedul\w*|"
                         r"switch|change)\b|\b(move|reschedule)\b[^?]{0,30}\b(instead|another (time|day))\b",
                         re.IGNORECASE)


def move_offer(text: str | None) -> bool:
    """Our last question offered to MOVE the visit (maybe 'or cancel it?'): a bare yes / ok means move."""
    b = _body(text)
    if not b.endswith("?"):
        return False
    last_q = re.split(r"(?<=[.!])\s+", b)[-1]
    return bool(_MOVE_OFFER.search(last_q))


_TEMP_WISH = re.compile(r"\b(can'?t|cannot|can not|unable to) (talk|answer|pick up|take (a )?calls?)\b[^.!?]{0,40}\b(right "
                        r"now|now|at the moment|atm|today|yet|this (morning|afternoon|week))\b|\b(busy|at work|in a "
                        r"meeting|driving)\b[^.!?]{0,30}\b(right now|now|at the moment|atm)\b|"
                        # fix round 3 (F7): "I'm driving, can't talk, text me" / "dont call me im in a meeting"
                        r"\b(?:i'?m|im|i am) (?:driving|in a meeting|in class|at work|in the car|busy|working|at the "
                        r"doctor'?s?|on (?:a|the) (?:call|plane|train))\b|\b(?:can'?t|cannot|can not) (?:talk|answer)\b",
                        re.IGNORECASE)


def temporary_call_wish(texts: list[str]) -> str | None:
    """'I can't talk right now, text me the times' -> that phrase (not a lasting do-not-call), else None."""
    s = " ".join(str(t or "") for t in texts or []).replace("’", "'")
    m = _TEMP_WISH.search(s)
    return " ".join(m.group(0).split())[:80] if m else None


# ─── fix round 3 (N1 / N5): they already said they do NOT want to move it -> go straight to the cancel read-back ──
_NO_MOVE = re.compile(
    r"\b(?:don'?t|do not|dont|no need to|not)\s+(?:really\s+)?(?:want|wanna|need|looking)?\s*(?:to\s+)?"
    r"(?:move|reschedul\w*|change)\b(?! (?:it )?(?:to|for)\b)|"
    r"^\W*(?:no+|nope|nah)\b[\s,.!-]*(?:just |i (?:just |really )?(?:want|need|wanna) to |please |pls )?cancel\b|"
    r"\bjust (?:want to |need to |wanna )?cancel\b|\bcancel (?:it |that |them )?(?:instead|anyway|anyways)\b|"
    r"\bnot (?:looking to |trying to )?reschedul|"
    # fix round 4 (L4): "i dont want another time, cancel"
    r"\b(?:don'?t|do not|dont|no need for|not looking for)\s+(?:really\s+)?(?:want|wanna|need)?\s*(?:a |an )?"
    r"(?:another|new|different|other) (?:time|day|date|appointment|appt|slot)s?\b", re.IGNORECASE)
_BARE_NO = re.compile(r"^\W*(?:no+|nope|nah|no thanks|no thank you|no thx|nah thanks)\W*$", re.IGNORECASE)


def no_move_wish(texts: list[str], last_ours: str | None = None) -> bool:
    """'please cancel, i don't want to move it' / 'no just cancel it' / 'no, cancel' -> True. A bare 'no' / 'nope'
    counts only as the answer to our 'Would you rather move it?'."""
    bodies = [str(t or "").replace("’", "'") for t in texts or [] if str(t or "").strip()]
    if not bodies:
        return False
    if any(_NO_MOVE.search(b) for b in bodies):
        return True
    return move_offer(last_ours) and all(_BARE_NO.match(b) for b in bodies)


# ─── fix round 4 (L1): an opt-out (DO NOT TEXT) only on explicit stop wording ──────────────────────────────
_EXPLICIT_STOP = re.compile(
    r"\b(?:stop|quit|no more|don'?t|do not|dont|never|pls don'?t|please don'?t)\s+(?:\w+\s+){0,2}?(?:text|texting|"
    r"texts|messag\w*|sms|contact\w*|reach\w* out)\b|\bunsubscribe\b|\bopt(?:-|\s)?(?:me\s+)?out\b|\bremove me\b|"
    r"\btake me off\b|\bleave me alone\b|^\W*stop\W*$|\bsaid stop\b|\bstop (?:contacting|calling|bugging|bothering)\b|\blose (?:my|this) number\b|\bwrong (?:number|person)\b|"
    r"\bdelete (?:my|this) number\b|\bnot interested\b|\bstop (?:it|this)\b", re.IGNORECASE)


def explicit_stop(texts: list[str]) -> bool:
    """They clearly asked us to stop texting / contacting them (or prefer calls: _NO_TEXT)."""
    s = " ".join(str(t or "") for t in texts or []).replace("’", "'")
    return bool(_EXPLICIT_STOP.search(s) or _NO_TEXT.search(s))


# ─── fix round 4 (M3): a MOVE of their visit is a reschedule, never a 2nd booking ──────────────────────────
_MOVE_WISH = re.compile(
    r"\b(?:move|moving|reschedul\w*|re-schedul\w*|push (?:it|my|the)\w*|switch (?:it|my|the|to)|change (?:it|my|the) "
    r"(?:appt|appointment|visit|time|day|date|session)|bump (?:it|my)|different (?:day|time) for (?:it|my)|"
    r"(?:my|the) (?:appt|appointment|visit|session) (?:to|for) (?:a )?(?:different|another|later|earlier)|"
    # intent round (L2): a move with no move word (only checked when they HAVE an upcoming visit)
    r"instead of|(?:can|could|may) (?:we|i|u|you) (?:do|come|go|make it|try|have)\b[^.!?]{0,30}\binstead|"
    r"any (?:other|different) (?:day|time|days|times)|(?:can'?t|cannot|can not|won'?t be able to) make (?:it|my|the|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today)|"
    r"come (?:in )?(?:earlier|later|sooner)|(?:an )?earlier (?:time|slot|one)|(?:a )?later (?:time|slot|one))\b",
    re.IGNORECASE)
_EXTRA_VISIT = re.compile(
    r"\b(?:another|a new|new|second|2nd|additional|extra|separate|one more|a second) (?:appt|appointment|visit|"
    r"session|eval\w*|booking)s?\b|\b(?:also|too|as well) (?:book|schedule)\b|\bbook (?:one|another|a 2nd|a second)"
    r"\b|\b(?:book|schedule)\b[^.!?]{0,20}\b(?:too|as well|also)\b|\bfor my (?:son|daughter|wife|husband|kid|kids|"
    r"child|mom|mother|dad|father|partner|friend|brother|sister|grandma|grandpa|boyfriend|girlfriend)\b|"
    r"\bkeep (?:it|my|the)\b[^.!?]{0,30}\b(?:and|plus)\b", re.IGNORECASE)
_MOVE_NOT_WISH = re.compile(r"\bmov(?:e|ing) (?:to|away|out|house|states?)\b|\bmoving (?:to|away)\b", re.IGNORECASE)


def move_wish(texts: list[str]) -> bool:
    """'can i move my appointment to friday?' / 'reschedule my visit' (not 'I'm moving to Texas')."""
    s = " ".join(str(t or "") for t in texts or []).replace("’", "'")
    if not _MOVE_WISH.search(s):
        return False
    stripped = _MOVE_NOT_WISH.sub(" ", s)
    return bool(_MOVE_WISH.search(stripped)) and not no_move_wish(texts)


def extra_visit_wish(texts: list[str]) -> bool:
    """They clearly asked for an ADDITIONAL / new visit (or one for someone else)."""
    s = " ".join(str(t or "") for t in texts or []).replace("’", "'")
    return bool(_EXTRA_VISIT.search(s))


# ─── fix round 4 (L6): never ask for the last name again ────────────────────────────────────────────────────
_NAME_ASK = re.compile(r"\b(?:last name|surname|family name|full name|first and last name|your name|name should i|"
                       r"name (?:for|to use|on))\b[^?]*\?|\bwhat(?:'s| is) (?:your|the) (?:last |first )?name\b|"
                       r"\b(?:send|share|give|provide|text|tell|confirm|need|have)\b(?: me| us)?(?: with)? (?:your |the )?"
                       r"(?:first and last |full |last |legal )?name\b", re.IGNORECASE)
_NAME_Q = re.compile(r"\bname\b", re.IGNORECASE)
_NAME_WORD = re.compile(r"^[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’.-]*$")
_NOT_NAME = {"yes", "no", "ok", "okay", "sure", "the", "first", "second", "one", "my", "is", "it", "thanks", "thank",
             "you", "please", "laguna", "niguel", "dana", "point", "mission", "viejo", "cash", "insurance", "morning",
             "afternoon", "evening", "today", "tomorrow", "book", "cancel", "move", "hi", "hello", "hey", "name", "im",
             "i'm", "its", "it's", "this", "that", "not", "yet", "know", "dont", "don't", "what", "why", "who", "pt",
             "and", "but", "or", "with", "for", "at", "on", "in", "to", "a", "an", "of"}


def name_answer(text: str | None) -> str | None:
    """'Jamie Smsagent' / 'my name is Jamie Smsagent' / "it's Jamie Smsagent" -> 'Jamie Smsagent' (2-4 name-like
    words, no digits / question), else None."""
    t = " ".join(str(text or "").replace("’", "'").split()).strip(" .!")
    t = re.sub(r"^(?:my name is|my name's|name is|name's|it's|its|this is|i'm|im|i am)\s+", "", t, flags=re.I)
    words = t.split()
    if not 2 <= len(words) <= 4 or "?" in t or re.search(r"\d", t):
        return None
    if any(not _NAME_WORD.match(w) or w.lower().strip(".'") in _NOT_NAME for w in words):
        return None
    return t


def asks_name(text: str | None) -> bool:
    return bool(_NAME_ASK.search(_body(text)))


# ─── fix round 4 (L8): no 'hold' offers, no times that did not come from a tool ───────────────────────────
_HOLD_OFFER = re.compile(r"\bon hold\b|\bhold (?:it|that|this|the (?:time|slot|spot)|a (?:time|slot|spot)|your "
                         r"(?:time|slot|spot)|(?:it|that|this) for you)\b(?!(?: for you)?,? by (?:book|reserv|lock))|\bput a hold\b|\b(?:keep|place) (?:it|that|the "
                         r"(?:time|slot|spot)) (?:held|reserved)\b|\bholding (?:it|that|the|this)\b|\breserve (?:it|that|"
                         r"the (?:time|slot|spot)) for you\b", re.IGNORECASE)


def hold_offer(text: str | None) -> bool:
    """The reply offers to hold / keep a time on hold (there is no hold: only book now)."""
    return bool(_HOLD_OFFER.search(_body(text)))


def times_in(text: str | None) -> set[str]:
    """Every 'H(:MM) AM/PM' time in a text as HH:MM 24h, plus HH:MM from tool data ('2026-12-10 11:00')."""
    s = str(text or "")
    out = {t for t, _w in offered_times(s)}
    out |= set(re.findall(r"\b\d{4}-\d{2}-\d{2}[ T](\d{2}:\d{2})", s))
    out |= {f"{int(h):02d}:{m}" for h, m in re.findall(r"\b(?:time|new_time)\W+(\d{1,2}):(\d{2})\b", s)}
    return out


_SUGGEST = re.compile(r"\?|\b(?:how about|what about|such as|like|i can (?:book|do|move|get|offer|fit)|i have|we have|"
                      r"(?:is|are) (?:open|available|free)|openings?|available|works?|would .{0,20} work)\b",
                      re.IGNORECASE)
# a clinic-hours sentence ("We're open 7 AM to 7 PM", "Saturdays until 2 PM") is a fact line, not an offer
_HOURS_LINE = re.compile(r"\b(?:open|opens|close|closes|closed|closing|hours|until|till)\b|\d\s*[ap]\.?m\.?\s*(?:to|-|–|until)"
                         r"\s*\d", re.IGNORECASE)


def unknown_times(text: str | None, allowed: set[str]) -> list[str]:
    """Times the reply OFFERS (a question / offer wording in the same sentence) that are not in `allowed`."""
    bad = []
    for sent in re.split(r"(?<=[.!?])\s+", _body(text)):
        ts = [t for t, _w in offered_times(sent)]
        if ts and _SUGGEST.search(sent) and not _HOURS_LINE.search(sent):
            bad += [t for t in ts if t not in allowed]
    return bad
