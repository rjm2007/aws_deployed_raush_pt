"""Quiet hours: no outbound texts 21:00-08:00 America/Los_Angeles (DST via zoneinfo). Emergencies exempt."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

from app.core import config as cfg
from app.utils.time_utils import CLINIC_TZ

EMERGENCY_REPLY = "That sounds like it could be an emergency. Please call 911 right now."

# ── emergency detection ────────────────────────────────────────────────────────
# Self-harm: ALWAYS an emergency (no past-tense escape; a false alarm only costs one 911 line + a staff flag).
# "I hurt myself at the gym" is NOT matched (needs intent words: want/going/thinking about ... hurt myself).
_SELF_HARM = re.compile(
    r"suicid|\bkill(ing)? my ?self\b|\bend(ing)? my (own )?life\b|\btake my (own )?life\b|"
    r"\b(want|wanna|going|gonna|plan(ning)?|thinking (about|of)|think about|feel like|might|will|about) "
    r"(to )?(hurt|harm|cut)(ing)? my ?self\b|\bself[- ]?harm|"
    r"\b(don'?t|do not|dont) want to (live|be alive|wake up)\b|\bwant to die\b|\bbetter off dead\b|"
    r"\bend(ing)? it all\b|\boverdos|"
    # round 3 (R04): pills / "don't want to be here anymore"
    r"\btook (all|a bunch|a lot|a handful|too many|the whole bottle)( of)? ?(my |the |his |her )?"
    r"(pills|meds|medications?|medicine|tablets|sleeping pills|painkillers|pain pills)\b|"
    r"\btook the whole bottle\b|"
    r"\bwant to (be here|be around|exist|go on|keep going) ?(anymore|any more|no more|any longer)\b|"
    r"\b(don'?t|do not|dont) want to exist\b|"
    # final round (S04): informal texts
    r"\b(wanna|want to|wan na|going to|gonna) (die|end it|end things)\b|\bdone with (life|living)\b|"
    r"(?<![\d.])(?<!\d )\bkms\b|\bkill myself\b|"
    r"\b(take|taking|took|swallow|swallowed|swallowing|popped|popping|downed|ate) (all|every one|the rest)( of)? "
    r"?(my |the |his |her )?(pills|meds|medications?|tablets|sleeping pills|painkillers|pain pills)\b"
    r"(?! (as|like|on|every|each|daily|regularly|in the|at|with|before|after|but)\b)|"
    r"\b(took|take|taking|swallow|swallowed|swallowing|downed|drank) (a|the|an entire|a full) (whole |full |entire )?"
    r"bottle of\b", re.IGNORECASE)

# Medical: ignored when the same clause says it is the past ("had ... last year", "history of", "2 years ago").
_MEDICAL = re.compile(
    r"\bchest pains?\b|\bchest (hurts|is hurting|is tight|feels tight|tightness|pressure)|"
    r"\bchest (is |feels |feeling |gets |got )?(really |very |so |super |kinda |kind of |extremely )"
    r"(tight|heavy|hurting|painful)\b|\bcrushing\b.*\bchest|"
    r"\bheart attack|\bstroke\b(?! of (luck|genius|good|bad))|"
    r"\b(can'?t|cant|cannot|can not) breath(e|ing)?\b|\bcan'?t breathe|\bcannot breathe|\bcan not breathe|\btrouble breathing|\bhard to breathe|\bnot breathing|"
    r"\bshort(ness)? of breath|\bunconscious|\bpassed out|(?<!almost )(?<!nearly )\bfainted|\bseizure|"
    r"\bbleeding (heavily|a lot|badly|won'?t stop)|\bsevere bleeding|"
    r"\bface (is )?droop|\bdrooping face|\bslurr(ed|ing) (speech|words|my words)|\bspeech is slurred|"
    r"\bcan'?t (feel|move) my legs|\bcannot (feel|move) my legs|"
    r"\b(fell|fallen|fall) (down )?and (i )?(can'?t|cannot) get up|"
    # round 3 (R04)
    r"\bcollapsed\b(?! (arch|arches|lung|disc|disk|vein|veins|foot))|\b(is ?n'?t|is not|not|stopped|stop) breathing\b|\bunresponsive\b|"
    r"\b(he|she|they|he'?s|she'?s|they'?re|husband|wife|dad|mom|father|mother|son|daughter|kid|child|baby|"
    r"someone|somebody)\b[^.!?;]{0,30}\b(not responding|isn'?t responding|won'?t wake up|not waking up|"
    r"(is ?n'?t|is not|not|stopped) moving(?! (well|right|much|properly|normally|like|as|the way|far|fully|very|"
    r"great|good|it|my|his|her|their))\b)|"
    # final round (S04): informal medical texts
    r"\bout cold\b|\bknocked out\b|\b(turning|turned|going|gone|is|looks) (blue|purple|grey|gray)\b|"
    r"\blips (are |look |turning )?(blue|purple)\b|\bbone\b[^.!?;]{0,25}\b(sticking|poking|coming) out\b|"
    r"\bthroat (is |feels |keeps |keep )?(closing|swelling|swelled)|\banaphyla|\bsevere allergic reaction\b|"
    r"\b(face|mouth|smile)\b[^.!?;]{0,20}\bdroop|\bdroop(y|ing)\b[^.!?;]{0,10}\b(face|mouth|smile)\b|"
    r"\bwords? (are |is |were |was |getting |coming out )?slurr|\bslurr(ed|ing)\b|"
    r"\b(one|left|right) side\b[^.!?;]{0,25}\b(numb|went dead|went limp)\b|"
    r"\bgushing\b|\b(can'?t|cannot|won'?t|will not|wont) stop (the )?bleeding\b|\bpouring blood\b|"
    r"\bchoking\b(?! on (all )?(these|the|this|my|those|your) (forms?|paperwork|bills?|prices?|costs?|copays?))",
    re.IGNORECASE)

# Fall + can't get up with words in between ("fell in the shower and can't get up", "had a fall and now I can't
# get up off the floor"). Checked per sentence; "can't get up from a chair" (a PT complaint) is not it.
_FALL = re.compile(
    r"\b(fell|fallen|falling|had a fall|took a fall|a fall)\b[^.!?;]{0,50}?\b(can'?t|cannot|can not|unable to) "
    r"get (back )?up\b(?! (from|out of|off) (a |the |my )?(chair|couch|sofa|bed|toilet|seat|car|floor easily))",
    re.IGNORECASE)
# Arm weakness counts only with another sudden sign ("can't lift my arm since my shoulder surgery" = PT text).
_ARM_WEAK = re.compile(r"\b(can'?t|cannot|can not) (lift|raise|move) my (left |right )?arm\b", re.IGNORECASE)
_SUDDEN = re.compile(r"\bnumb|\bsudden|\bdroop|\bslurr|\bout of nowhere", re.IGNORECASE)

# Stroke / heart sign that needs two parts anywhere in the text: numb arm + chest.
_NUMB_ARM = re.compile(r"\barm (is |feels |went |going )?numb|\bnumb(ness)? (in )?(my )?(left |right )?arm", re.I)
_CHEST = re.compile(r"\bchest\b", re.IGNORECASE)

# Explicit asks: "call 911", "need 911", "this is an emergency". A bare "911" (phone numbers) or "emergency"
# ("emergency room last month", "emergency contact form") is NOT enough.
_EXPLICIT = re.compile(
    r"\b(call(ing)?|need|dial(ing)?|dialed) 911(?![\d-])(?! ?\d{4})|"
    r"\b(this is|it'?s|its|having|i have|we have) an? (medical )?emergency\b|"
    # final round (S04): "911 please", "help 911", "EMERGENCY my dad fell" (a leading EMERGENCY + more words; not
    # "emergency room / contact / walk-ins ...")
    r"(?<![\d-])\b911\b(?![\d-])\s*[!.,]*\s*(please|pls|plz|now|asap|help)\b|\b(please|pls|plz|help)[!.,]*\s*911\b"
    r"(?![\d-])|^\W*emergency\b(?!\s*(room|rooms|contact|contacts|walk|appointment|appointments|visit|visits|"
    r"number|numbers|form|forms|line|care|dept|department|services?|question|questions|exit|kit|fund|plan|info)\b)"
    r"\W*\w", re.IGNORECASE)

# Clause markers that put a medical phrase in the past / in history.
_PAST = re.compile(
    r"\blast (year|month|week|spring|summer|fall|autumn|winter|time)\b|"
    r"\b\d+\s*(years?|yrs?|months?|weeks?)\s+ago\b|\b(years?|months?|weeks?) ago\b|\ba (year|month|week) ago\b|"
    r"\bhistory of\b|\bhx of\b|\bin the past\b|\bused to\b|\bprevious(ly)?\b|\bprior\b|\bcleared\b|"
    r"\b(recover(ed|ing)|rehab|rehabilitation) (from|after)\b|\bafter (my|his|her|a|the) \w*\s?"
    r"(stroke|heart attack|seizure|surgery)|\bpost[- ]?(stroke|heart attack)|\bstroke (rehab|patient|survivor)|"
    r"\bcardiac rehab|\bemergency room\b|\bthe er\b|\b(?<!have )(?<!'ve )(?<!ve )had\b(?! a fall)|\bwas having\b|"
    # round 3 (R05): more past / not-acute markers
    r"\blast (mon|tues|wednes|thurs|fri|satur|sun)day\b|\byesterday\b|"
    r"\b(doctor|dr\.?|surgeon|neurologist|cardiologist|pcp) (said|says|told|thinks|diagnosed)\b|"
    r"\bget(s|ting)? short of breath\b|\bsince (covid|long covid|my covid|having covid)\b|"
    r"\bstroke (recovery|rehab)\b|\brecover(y|ing|ed)? (from|after) (a |my |his |her )?stroke\b|\b(seizure|heart|stroke) (condition|disorder)\b|\bprevention\b",
    re.IGNORECASE)
_MINI_STROKE_REF = re.compile(r"\bmini[- ]?stroke\b[^.!?]{0,60}\breferr", re.IGNORECASE)
_SENTENCE_SPLIT = re.compile(r"[.!?;\n]+")

_CLAUSE_SPLIT = re.compile(r"[.!?;,\n]+|\bbut\b|\bhowever\b", re.IGNORECASE)


def _clean(text: str) -> str:
    s = unicodedata.normalize("NFKC", text)
    return s.replace("’", "'").replace("‘", "'").replace("`", "'")


def looks_like_emergency(text: str | None) -> bool:
    """True = send the fixed 911 line (exempt from quiet hours) + staff flag. Table-tested both ways in
    tests/test_sms_quiet_hours.py (real PT texts: 'broke my wrist last year', 'my knee is killing me' = no)."""
    if not text:
        return False
    s = _clean(text)
    if _SELF_HARM.search(s) or _EXPLICIT.search(s):
        return True
    s = _MINI_STROKE_REF.sub(" referred", s)       # "doctor said it was a mini stroke, he referred me" = history
    for sentence in _SENTENCE_SPLIT.split(s):
        if _FALL.search(sentence) and not _PAST.search(sentence):
            return True
    if _ARM_WEAK.search(s) and _SUDDEN.search(s) and not _PAST.search(s):
        return True
    for clause in _CLAUSE_SPLIT.split(s):
        if clause and _MEDICAL.search(clause) and not _PAST.search(clause):
            return True
    return bool(_NUMB_ARM.search(s) and _CHEST.search(s) and not _PAST.search(s))


# ── night safety line (final round, S04) ─────────────────────────────────────────
# The regex above can never catch every informal emergency text. So every reply to texts that came in at night
# (held to 08:00) or that goes out during quiet hours ends with this short line. No question, fits 320 chars.
NIGHT_911_LINE = "If this is an emergency, call 911."
MAX_REPLY_CHARS = 320


def _trim(text: str, n: int) -> str:
    """Cut to <= n chars: at a sentence end if one is in the second half, else at a space + '...' (exact)."""
    if len(text) <= n:
        return text
    cut = text[:n]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    if end >= n // 2:
        return cut[:end + 1].strip()
    room = cut[:n - 3]
    sp = room.rfind(" ")
    return (room[:sp] if sp > n // 2 else room).rstrip(" ,;:") + "..."


def with_night_911(text: str | None, max_chars: int = MAX_REPLY_CHARS) -> str | None:
    """Reply + ' If this is an emergency, call 911.' (<= max_chars). Unchanged when empty or already about 911."""
    t = (text or "").strip()
    if not t or "911" in t:
        return text
    return f"{_trim(t, max_chars - len(NIGHT_911_LINE) - 1)} {NIGHT_911_LINE}"


def any_at_night(timestamps, now_utc: datetime | None = None) -> bool:
    """True when now (if given) or any of the texts' created_at falls in quiet hours."""
    if now_utc is not None and in_quiet_hours(now_utc):
        return True
    for ts in timestamps or []:
        d = ts
        if not isinstance(d, datetime):
            try:
                d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        if in_quiet_hours(d):
            return True
    return False


# ── quiet hours ────────────────────────────────────────────────────────────────

def _bounds(start: int | None, end: int | None) -> tuple[int, int]:
    return (cfg.SMS_QUIET_START if start is None else start, cfg.SMS_QUIET_END if end is None else end)


def in_quiet_hours(now_utc: datetime, start: int | None = None, end: int | None = None) -> bool:
    s, e = _bounds(start, end)
    h = now_utc.astimezone(CLINIC_TZ).hour
    if s == e:
        return False
    return (h >= s or h < e) if s > e else (s <= h < e)


def next_release_utc(now_utc: datetime, start: int | None = None, end: int | None = None) -> datetime:
    """Next quiet-hours end (08:00 PT) as UTC; now_utc itself when not in quiet hours."""
    s, e = _bounds(start, end)
    if not in_quiet_hours(now_utc, s, e):
        return now_utc
    la = now_utc.astimezone(CLINIC_TZ)
    day = la.date() if la.hour < e else la.date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, e, 0, tzinfo=CLINIC_TZ).astimezone(timezone.utc)
