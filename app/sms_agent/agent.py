"""
Elliot by text: one model + function tools (Layer 2), plus an output guard.

run_agent(phone, new_msgs, *, rid, llm=None) -> AgentResult
  - builds CONTEXT in code (context.py), renders prompt.md + clinic_facts.md
  - loop: model -> tool -> model ... at most MAX_TOOL_ROUNDS tool rounds, TOTAL_SECONDS overall
  - model error: retry once, then the fixed fallback (at most once per 24h) + needs_staff
  - per-run gate: a write tool (create / reschedule / cancel) with confirmed=true is blocked when that tool's
    CONFIRM FIRST came back in this same run (the texter has not answered yet; a new run = a new text)
  - output guard: plain text, one line, <= 320 chars, links only to rauschpt.net / *.rauschpt.net,
    [NO_REPLY] -> no_reply, no booked / moved / cancelled claim aimed at the texter without a matching tool
    result in this run (see claims3() / guard())
  - opt_out: log_outcome "DO NOT CALL/TEXT" -> AgentResult.opt_out (pipeline sends the reply, then opts out)
The pipeline owns sending; this module never sends anything.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from app.core.logger import logger
from app.sms_agent import context as ctxmod
from app.sms_agent import tools as toolmod
from app.sms_agent.llm import LLM, agent_model, get_llm
from app.utils.log_safe import mask_phone

MAX_TOOL_ROUNDS = 6
TOTAL_SECONDS = 45.0
MAX_CHARS = 320
NO_REPLY = "[NO_REPLY]"
FALLBACK_TEXT = "Thanks for your message, our front desk will follow up shortly."
SAFE_CLAIM_TEXT = "Let me double-check that with our front desk; they'll follow up shortly."
_DIR = Path(__file__).resolve().parent


@dataclass
class AgentResult:
    reply: str | None = None
    no_reply: bool = False
    side_effects: bool = False
    tools: list[str] = field(default_factory=list)
    needs_staff: str | None = None
    error: str | None = None
    opt_out: bool = False       # texter asked in words to stop (log_outcome DO NOT CALL/TEXT); pipeline opts out
    tool_notes: str | None = None   # ids / pending CONFIRM FIRST for the NEXT run (stored in the reply's meta)


# ─── tool notes: what the next run must know (each text is a new run that never sees old tool results) ──
_IDS_FULL = re.compile(r"\[ids[^\]]*\]", re.IGNORECASE)
TOOL_NOTES_MAX = 900


def tool_note(name: str, args: dict, text: str) -> tuple[str, str] | None:
    """-> (slot, note) for the reply's meta, or None. Pure (unit-tested). Slots: offer (last availability ids),
    visits (lookup ids), pending (a CONFIRM FIRST waiting for the texter's yes), done (a finished write)."""
    text = str(text or "")
    head = text.split(":", 1)[0].strip()
    if name in ("check_availability_v2", "lookup_visits"):
        ids = _IDS_FULL.findall(text)
        if not ids:
            return None
        return ("offer" if name == "check_availability_v2" else "visits"), f"{name} ids: {' '.join(ids)}"[:500]
    if name in _WRITE_TOOLS:
        if head == "CONFIRM FIRST":
            a = {k: v for k, v in (args or {}).items() if k != "confirmed"}
            return "pending", (f"WAITING FOR THEIR YES: if their new text is a clear yes, call {name} again with "
                               f"exactly {_json(a)} plus confirmed true")
        if head in ("BOOKED", "RESCHEDULED", "CANCELLED"):
            return "done", f"{name} finished: {head} (do not repeat it)"
    return None


# ─── prompt ──────────────────────────────────────────────────────────────────

_PROMPT_CACHE: dict[str, str] = {}


def _read(name: str) -> str:
    if name not in _PROMPT_CACHE:
        _PROMPT_CACHE[name] = (_DIR / name).read_text(encoding="utf-8")
    return _PROMPT_CACHE[name]


def render_prompt(context_text: str) -> str:
    return (_read("prompt.md").replace("{{CLINIC_FACTS}}", _read("clinic_facts.md").strip())
            .replace("{{CONTEXT}}", context_text))


def _new_texts_message(new_msgs: list[dict]) -> str:
    bodies = [" ".join(str(m.get("message") or "").split()) for m in new_msgs]
    bodies = [b for b in bodies if b] or ["(empty text)"]
    # framed so the model reads it as the answer to its own last message in CONTEXT (a bare "Jamie Smsagent" or
    # "yes" was sometimes treated as a new conversation in real-model runs)
    if len(bodies) == 1:
        return "Their new text (reply to it, continuing the thread in CONTEXT):\n" + bodies[0]
    return ("Their new texts arrived together; answer once, covering all of them (continue the thread in CONTEXT):\n"
            + "\n".join(f"- {b}" for b in bodies))


# ─── output guard ────────────────────────────────────────────────────────────

_NO_REPLY_TOKEN = re.compile(r"\[\s*NO_REPLY\s*\]", re.IGNORECASE)          # the exact bracket token
_NO_REPLY_WHOLE = re.compile(r"[\s\W]*NO_REPLY[\s\W]*", re.IGNORECASE)         # whole message "NO_REPLY"
_MD_LINK = re.compile(r"\[([^\]]+)\]\((\S+?)\)")
_IDS_TAG = re.compile(r"\[ids[^\]]*\]", re.IGNORECASE)
# Links (R13 + final round S03). Stripped unless the host is rauschpt.net / *.rauschpt.net:
#   - anything with a scheme (http://, https://, any x://) or starting with www.
#   - a bare IP with a path / port ("45.33.12.9/pay")
#   - a bare domain whose LAST label is a known TLD (lowercase or ALL CAPS, not "Title" case), followed by / ? # :
#     or the end of the token ("evil.page/pay", "bit.ly/abc", "evil.co.uk"). Normal words with no space after a
#     dot stay: "Dr.Smith", "Rd.Suite B", "card.Thanks", "7a.m.Monday".
#   - e-mail addresses are kept only for common mail providers (a read-back "Is your email jdoe@yahoo.com?") or
#     rauschpt.net; "x@evil.shop" / "rauschpt.net@evil.com" are stripped.
_TLDS = (
    "com net org edu gov mil int io co us uk ca au de fr es it nl ch se dk fi ie pl pt ru cn jp kr in br mx ar cl "
    "za nz sg hk tw ua tr il ae sa ir vn th ph pk bd ng ke eg ma cz sk hu ro bg gr lt lv ee by kz su "
    "info biz me tv cc ws ly gl gd gg to ai app dev page site online store shop xyz top club live link click fun icu "
    "vip win bid loan work tech space website pro mobi name asia today email support help health care clinic doctor "
    "dental fitness cloud host network services solutions agency media news blog art design studio world life tk ml "
    "ga cf gq pw st sh vc lc ms mn la cx rest bike sbs cyou buzz monster rocks guru lol zip mov run one best "
    "cam men work date review stream download racing party trade science cricket accountant faith webcam "
    "ooo ink wiki tips plus digital company center group global network systems zone city land money cash pay "
    "finance bank insure inc llc ltd").split()
_TLD_RE = "|".join(sorted(set(_TLDS), key=len, reverse=True))
_MAIL_OK = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "hotmail.com", "outlook.com", "live.com",
            "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "comcast.net", "att.net", "sbcglobal.net",
            "cox.net", "verizon.net", "charter.net", "protonmail.com", "proton.me", "rauschpt.net"}
_END = r"(?=[/?#:]|[.,;!?)\]\"']*(?:\s|$))"
_URL = re.compile(
    r"(?P<mail>(?<![\w.+-])[\w.+-]+@(?:[a-z0-9-]+\.)+[a-z]{2,24}\b(?:/\S*|[?#]\S+)?)"
    r"|(?P<url>\b[a-z][a-z0-9+.-]*://\S+|(?<![\w.-])www\.\S+"
    r"|(?<![\w.-])\d{1,3}(?:\.\d{1,3}){3}(?:[:/]\S*)"
    r"|(?<![\w@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:" + _TLD_RE + r"|xn--[a-z0-9-]+)\b"
    + _END + r"(?:/\S*|[?#:]\S+)?)",
    re.IGNORECASE)
ALLOWED_HOST = "rauschpt.net"


def _tld_is_word(match: str) -> bool:
    """'Dr.Smith'-style: last label in Title case (Smith, Thanks) -> a normal word, not a domain."""
    host = re.split(r"[/?#:]", match, 1)[0].rstrip(".")
    last = host.rsplit(".", 1)[-1]
    return len(last) > 1 and last[0].isupper() and not last.isupper()


def _keep_link(m: re.Match) -> str:
    tok = m.group(0)
    if m.group("mail"):
        if re.search(r"[/?#]", tok):
            return ""
        local, _, dom = tok.lower().rpartition("@")
        dom = dom.rstrip(".")
        ok = dom in _MAIL_OK or dom.endswith("." + ALLOWED_HOST)
        if ok and re.search(r"\.(?:" + _TLD_RE + r")$", local):   # "rauschpt.net@gmail.com" disguise
            ok = False
        return tok if ok else ""
    if not re.match(r"^[a-z][a-z0-9+.-]*://|^www\.|^\d", tok, re.IGNORECASE) and _tld_is_word(tok):
        return tok
    return tok if link_allowed(tok) else ""

# ── booking / move / cancel claim detection (unit-tested phrase by phrase) ──
# A claim needs a subject aimed at the texter right before the claim word (R03: "Sarah is booked that day",
# "Mornings are mostly booked", "Evaluations are scheduled for 60 minutes" are NOT claims).
_BOOK_WORDS = r"booked|scheduled|reserved|confirmed|set(?:\s+you)?(?:\s+up)?\s+for|in\s+for"
_MOVE_WORDS = r"rescheduled|moved"
_CANCEL_WORDS = (r"cancell?ed|removed|deleted|taken\s+(?:it\s+|that\s+|you\s+)?off|"
                 r"took\s+(?:it|that|you|your\s+\w+(?:\s+\w+)?)\s+off")
_ALL_WORDS = rf"{_BOOK_WORDS}|{_MOVE_WORDS}|{_CANCEL_WORDS}"
# small words allowed between subject and claim word ("you're now booked", "I went ahead and booked")
_ADV = r"(?:(?:just|now|still|already|officially|all|also|been|successfully|went\s+ahead\s+and|got|gotten|have|has)\s+){0,3}"
# objects after I / we ("I moved your visit" is caught by the verb; "we have you booked")
_OBJ = r"(?:(?:you|it|that|this|them|your\s+\w+(?:\s+\w+)?)\s+)?"
_NOUN = r"(?:visit|appointment|appt|eval|evaluation|session|spot)s?"
_SUBJ = (r"\byou'?re\s+|\byou\s+are\s+|\byou'?ve\s+been\s+|\byou\s+have\s+been\s+|"
         r"\bi'?ve\s+" + _OBJ + r"|\bi\s+have\s+" + _OBJ + r"|\bi\s+" + _OBJ + r"|"
         r"\bwe'?ve\s+" + _OBJ + r"|\bwe\s+have\s+" + _OBJ + r"|\bgot\s+you\s+|"
         r"\bit'?s\s+(?:been\s+)?|\bit\s+is\s+|\bit\s+has\s+been\s+|"
         rf"\byour\s+(?:[\w,:-]+\s+){{0,3}}?{_NOUN}(?:'s\s+(?:been\s+)?|\b[^.?!;]{{0,70}}?\s(?:is|was|are|were|"
         r"has\s+been|have\s+been)\s+)")
# adjective / other-people / duration uses that are not about the texter's visit
_AFTER_OK = (r"(?!\s+(?:up|solid|out|by|through|until|visit|visits|appointment|appointments|appt|time|times|session|"
             r"sessions)\b|\s+for\s+(?:about\s+|around\s+|roughly\s+)?\d+\s*(?:-\s*\d+\s*)?(?:min|minutes|hour|hours)\b)")
_LEAD = r"^[\W_]*(?:(?:done|great|perfect|ok|okay|awesome|good news|great news|all done)[\W_]+)?(?:and\s+)?(?:now\s+)?"


def _claim_re(words: str) -> re.Pattern:
    return re.compile(rf"(?:{_SUBJ}){_ADV}(?:{words})\b{_AFTER_OK}|{_LEAD}(?:{words})\b{_AFTER_OK}",
                      re.IGNORECASE)


_CLAIM_BOOK = re.compile(
    _claim_re(_BOOK_WORDS).pattern
    + r"|\bconfirmed\s+for\b"
    + r"|\b(?:you'?re|you\s+are|i'?ve\s+got\s+you|got\s+you|it'?s|it\s+is|everything'?s|everything\s+is)"
      r"\s+(?:\w+\s+){0,2}?all\s+set\b|^[\W_]*all\s+set\b"
    + r"|\bdone\s+and\s+booked\b",
    re.IGNORECASE)
_CLAIM_MOVE = _claim_re(_MOVE_WORDS)
_CLAIM_CANCEL = _claim_re(_CANCEL_WORDS)
_COND_START = re.compile(r"^\W*(?:if|when|once|before|after|until|unless|in case|whether)\b", re.IGNORECASE)
_NEGATED = re.compile(r"(?:\bnot|\bnever|n't|\bno longer|\bnothing|\bnobody|\bno one)\s+"
                      r"(?:(?:yet|been|be|get|gotten|got|able|to|it|that|this|you|quite|actually|officially|fully|"
                      r"was|is|were|has|have|had|really)\s+){0,3}"
                      rf"(?:{_ALL_WORDS}|all set)\b", re.IGNORECASE)
# ── final round (S01 / S02) extra wordings ──
_I_WE = r"\b(?:i'?ve|i\s+have|i|we'?ve|we\s+have|we)\s+"
_ADV2 = r"(?:(?:just|now|already|also|successfully|went\s+ahead\s+and|gone\s+ahead\s+and)\s+){0,3}"
_VISIT_NOUN = r"(?:visit|appointment|appt|booking|eval|evaluation|session|spot|slot)"
# new booking wordings (checked only in a clause that is not an offer / question, see _OFFERISH)
_CLAIM_BOOK_X = re.compile(
    rf"^[\W_]*(?:(?:done|great|perfect|ok|okay|awesome|good news)[\W_]+)?(?:your\s+)?{_VISIT_NOUN}\s+(?:is\s+)?"
    rf"(?:confirmed|booked|scheduled|saved|reserved|locked\s+in)\b{_AFTER_OK}"
    rf"|{_I_WE}{_ADV2}(?:got|gotten|put|added|penciled|pencilled|slotted)\s+you\s+(?:down|in|on\s+the\s+"
    r"(?:schedule|calendar|books)|into\s+the\s+(?:schedule|calendar))\b(?!\s+(?:for\s+)?(?:the\s+|a\s+)?"
    r"(?:wait\s*list|waiting\s+list))"
    r"|\b(?:booked|scheduled|reserved|saved|locked\s+in|confirmed|held)\s+for\s+you\b"
    r"|\byou'?re\s+(?:all\s+)?good\s+to\s+go\s+(?:for|on|at)\b"
    rf"|{_I_WE}{_ADV2}locked(?:\s+(?:it|that|you|this))?\s+in\b"
    rf"|\byour\s+(?:\w+\s+){{0,2}}?{_VISIT_NOUN}\s+(?:is|has\s+been|'s)\s+(?:now\s+|all\s+)?"
    r"(?:saved|held|secured|locked\s+in|on\s+the\s+(?:books|schedule|calendar))\b",
    re.IGNORECASE)
# "I booked you / I've scheduled ..." = an ACTION claim: no existing-visit exemption (an upcoming visit does not
# make "I booked you for Monday" true when no write ran). "We have you booked" (object first) is a state.
_CLAIM_ACT = re.compile(rf"{_I_WE}{_ADV2}(?:booked|scheduled|reserved|locked\s+in|put\s+you\s+(?:down|in|on))\b"
                        rf"{_AFTER_OK}", re.IGNORECASE)
_CLAIM_MOVE_X = re.compile(
    rf"{_I_WE}{_ADV2}(?:switched|changed|swapped|shifted|pushed|bumped)\s+(?:your|it|that|you|"
    rf"the\s+(?:\w+\s+)?{_VISIT_NOUN})\b"
    rf"|\byour\s+(?:\w+\s+){{0,2}}?{_VISIT_NOUN}\s+(?:is|'s)\s+now\s+(?:on|at|for|set\s+for)\b",
    re.IGNORECASE)
# an offer / question / plan, not a claim: "I can get that booked for you", "Want me to get it booked for you?"
_OFFERISH = re.compile(r"\b(?:can|could|would|will|shall|should|want|wanna|like|happy|able|let\s+me|i'?ll|we'?ll|"
                       r"i'?d|we'?d|need|try|going\s+to|gonna|ready|once|before|after|if|when|to\s+get)\b|\?\s*$",
                       re.IGNORECASE)
# S02: "We have moved to a new address" is a clinic fact, not a visit move
_CLINIC_MOVED = re.compile(r"\bmoved\s+(?:to\s+)?(?:a\s+|our\s+|the\s+)?(?:new|bigger|larger|different)\s+"
                           r"(?:address|location|office|building|space|clinic|suite)s?\b", re.IGNORECASE)


def _x_claim(rx: re.Pattern, body: str) -> bool:
    """Extra wordings count only when the clause is not an offer / question (checked on the text up to the match)."""
    for m in rx.finditer(body):
        if not _OFFERISH.search(body[:m.start()]) and not body.rstrip().endswith("?"):
            return True
    return False


_STILL = re.compile(rf"\bstill\s+(?:(?:on|set|be|being)\s+)?(?:{_BOOK_WORDS}|all set|on)\b", re.IGNORECASE)


def _strip_markdown(s: str) -> str:
    s = _MD_LINK.sub(r"\1 \2", s)
    lines = []
    for line in s.splitlines():
        line = re.sub(r"^\s*(#{1,6}\s+|[-*•]\s+|\d+[.)]\s+|>\s*)", "", line)
        lines.append(line.strip())
    s = " ".join(l for l in lines if l)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    return s


def link_allowed(raw: str) -> bool:
    """True only for rauschpt.net or a subdomain of it (host parsed; userinfo / path / query tricks fail)."""
    url = raw.strip().rstrip(".,;:!?)\"'")
    if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.IGNORECASE):
        url = "http://" + url
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == ALLOWED_HOST or host.endswith("." + ALLOWED_HOST)


def _strip_links(s: str) -> str:
    return _URL.sub(_keep_link, s)


def _cap(s: str, n: int = MAX_CHARS) -> str:
    if len(s) <= n:
        return s
    cut = s[:n]
    ends = [cut.rfind(p) for p in (". ", "? ", "! ")] + [cut.rfind(p) for p in (".", "?", "!") if cut.endswith(p)]
    end = max(ends)
    if end >= n // 2:
        return cut[:end + 1].strip()
    room = cut[:n - 3]                     # exact cap: the "..." counts too (S03b: never 323)
    sp = room.rfind(" ")
    return (room[:sp] if sp > n // 2 else room).rstrip(" ,;:") + "..."


def clean_text(raw: str | None) -> str:
    s = str(raw or "")
    s = _IDS_TAG.sub("", s)
    s = _strip_markdown(s)
    s = _strip_links(s)
    s = re.sub(r"\(\s*\)", "", s)
    s = " ".join(s.split())
    s = re.sub(r"\s+([.,?!])", r"\1", s)
    return _cap(s)


def _clauses(text: str) -> list[str]:
    t = text.replace("’", "'").replace("‘", "'")
    return [c for c in re.split(r"(?<=[.!?;])\s+|,\s+(?=(?:and|but|so)\b)", t) if c.strip()]


def claims3(text: str, has_upcoming: bool) -> tuple[bool, bool, bool]:
    book, move, cancel, _ = claims4(text, has_upcoming)
    return book, move, cancel


def claims4(text: str, has_upcoming: bool) -> tuple[bool, bool, bool, bool]:
    """-> (claims a booking, claims a move/reschedule, claims a cancellation). Pure (unit-tested).
    A claim needs a subject aimed at the texter (you're / I / it's / your visit is ...), a leading "Booked!",
    "confirmed for" or "all set". Not a claim: offers/questions ("I can get you booked", "want it moved?"),
    conditions ("if it's cancelled ..."), negations ("couldn't get it moved", "nothing was booked"), other
    people / slots ("Sarah is booked that day", "fully booked", "booked by someone", "already reserved").
    "still booked / still on" is fine only when CONTEXT has an upcoming visit."""
    book = move = cancel = act = False
    for c in _clauses(text):
        if _COND_START.search(c):
            continue
        body = c
        neg = _NEGATED.search(body)
        while neg:
            body = body.replace(neg.group(0), " ")
            neg = _NEGATED.search(body)
        still = _STILL.search(body)
        if still and has_upcoming:
            body = body.replace(still.group(0), " ")
        body = _CLINIC_MOVED.sub(" ", body)
        a = _x_claim(_CLAIM_ACT, body)
        act = act or a
        book = book or a or bool(_CLAIM_BOOK.search(body)) or _x_claim(_CLAIM_BOOK_X, body)
        move = move or bool(_CLAIM_MOVE.search(body)) or _x_claim(_CLAIM_MOVE_X, body)
        cancel = cancel or bool(_CLAIM_CANCEL.search(body))
    return book, move, cancel, act


def claims(text: str, has_upcoming: bool) -> tuple[bool, bool]:
    """Back-compat: -> (claims a booking or move, claims a cancellation)."""
    book, move, cancel = claims3(text, has_upcoming)
    return book or move, cancel


@dataclass
class _RunState:
    successes: set = field(default_factory=set)        # BOOKED / RESCHEDULED / CANCELLED seen this run
    write_attempts: set = field(default_factory=set)   # create / reschedule / cancel tried (not LATE / CONFIRM FIRST)
    confirm_first: set = field(default_factory=set)    # write tools whose CONFIRM FIRST came back this run


def guard(raw: str | None, st: _RunState, ctx) -> tuple[str | None, bool, str | None]:
    """-> (text or None, no_reply, needs_staff). Pure (unit-tested)."""
    text = str(raw or "").strip()
    if _NO_REPLY_WHOLE.fullmatch(text):
        return None, True, None
    if _NO_REPLY_TOKEN.search(text):
        rest = _NO_REPLY_TOKEN.sub("", text).strip()
        if len(rest) < 3:
            return None, True, None
        text = rest
    text = clean_text(text)
    if not text:
        return None, False, None
    has_upcoming = bool(getattr(ctx, "upcoming", None))
    book, move, cancel, act = claims4(text, has_upcoming)
    booked_ok = bool(st.successes & {"BOOKED", "RESCHEDULED"})
    moved_ok = "RESCHEDULED" in st.successes or {"BOOKED", "CANCELLED"} <= st.successes
    # "you're booked for Monday" about an EXISTING visit is fine when no write ran (has_upcoming exemption);
    # a move / cancel claim ALWAYS needs its own success in this run (R02)
    # S01: an ACTION claim ("I booked you ...") gets no upcoming exemption
    if book and not booked_ok and (st.write_attempts or not has_upcoming or act):
        return SAFE_CLAIM_TEXT, False, "AI reply claimed a booking without a booking result"
    if move and not moved_ok:
        return SAFE_CLAIM_TEXT, False, "AI reply claimed a reschedule without a reschedule result"
    if cancel and "CANCELLED" not in st.successes:
        return SAFE_CLAIM_TEXT, False, "AI reply claimed a cancellation without a cancel result"
    return text, False, None


# ─── one question per text + no repeated question (cheap output guard, unit-tested) ──────────────────
# "What brings you in today, and which clinic would you prefer?" or "Hi! What brings you in? Which clinic?" =
# two questions. Offers ("Which time works best?"), choices ("Is 3 PM good, or should I look at Wednesday?") and
# the night line "If this is an emergency, call 911." are one / none. On a hit run_agent asks the model once to
# rewrite (no tools), else keeps only the first question (first_question()).
NIGHT_LINE = "If this is an emergency, call 911."
_Q_END = re.compile(r"\?+(?=[\s\"')\]]|$)")
_SENT = re.compile(r"[^.!?]*(?:[.!?]+(?=[\s\"')\]]|$)|$)")
_QWORD = (r"(?:what|which|where|when|who|why|how|do|does|did|are|is|was|were|can|could|would|will|should|shall|"
          r"have|has|may|want|any)")
_AUX = r"(?:would|do|does|did|is|are|can|could|will|should|have|has)"
# the 2nd question glued on with "and": ", and which ..." / " and which clinic would you ..." / " and do you ..."
_Q_JOIN = re.compile(
    rf",\s*(?:and|also|plus)\s+(?:also\s+)?{_QWORD}\b"
    rf"|\s(?:and|also)\s+(?:which|what|where|when|how|who)\s+(?:[\w'-]+\s+){{0,3}}?{_AUX}\s+(?:you|we|i)\b"
    rf"|\s(?:and|also)\s+(?:do|does|did|are|is|can|could|would|will|have|has)\s+(?:you|your)\b",
    re.IGNORECASE)
_STARTS_Q = re.compile(rf"^[\W_]*(?:(?:and|so|also|then)\s+)?{_QWORD}\b", re.IGNORECASE)
MULTI_Q_FIX = ("Your reply asks more than one question. Rewrite it as ONE short text with exactly ONE question: "
               "only the next missing item. Keep the rest word for word (greeting, times, facts); only drop the extra "
               "question. Do not call tools.")
_GREETING_MARK = "welcome to rausch"
REPEAT_Q_FIX = ("You already asked that question earlier in this thread and they did not answer it. Do not ask it "
                "again the same way: ask the next missing item instead (usually the clinic: Laguna Niguel, Dana "
                "Point or Mission Viejo), or rephrase it once with a concrete example. ONE question. Do not call tools.")


def _sentences(text: str) -> list[str]:
    return [s for s in (m.group(0) for m in _SENT.finditer(text)) if s.strip()]


def _join_at(sentence: str) -> int:
    """Index where a second question is glued on with 'and' inside a question sentence, or -1."""
    if not sentence.rstrip().endswith("?"):
        return -1
    for m in _Q_JOIN.finditer(sentence):
        before = sentence[:m.start()]
        if any(_STARTS_Q.search(seg) for seg in re.split(r",\s*", before) if seg.strip()):
            return m.start()
    return -1


def multi_question(text: str | None) -> bool:
    """True when one text asks two or more questions. Pure (unit-tested)."""
    t = str(text or "").replace(NIGHT_LINE, " ")
    if len(_Q_END.findall(t)) >= 2:
        return True
    return any(_join_at(s) >= 0 for s in _sentences(t))


def first_question(text: str) -> str:
    """Keeps everything up to and including the FIRST question; a glued 'X, and which Y?' becomes 'X?'."""
    out = []
    for s in _sentences(text):
        j = _join_at(s)
        if j >= 0:
            out.append(s[:j].rstrip(" ,;:") + "?")
            break
        out.append(s)
        if _Q_END.search(s):
            break
    return "".join(out).strip() or text


def _norm_q(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", s.lower()).split())


def _questions(text: str) -> list[str]:
    return [_norm_q(s) for s in _sentences(str(text or "")) if s.rstrip().endswith("?") and _norm_q(s)]


def repeated_question(text: str | None, recent: list[dict] | None) -> bool:
    """True when the reply asks a question we already asked in one of our last two texts (same words).
    Pure (unit-tested). Example: greeting asked 'What brings you in today?', they said 'I want to book', the
    reply asks 'What brings you in today?' again."""
    mine = set(_questions(str(text or "")))
    if not mine:
        return False
    ours = [m for m in (recent or []) if m.get("direction") == "outbound"][-2:]
    asked = {q for m in ours for q in _questions(m.get("message") or "")}
    return bool(mine & asked)


async def _rewrite_once(llm: LLM, messages: list[dict], draft: str, fix: str, deadline: float,
                        rid: str) -> str | None:
    """One extra model call (no tools) asking for a rewrite; None on any error / no time."""
    remaining = deadline - time.monotonic()
    if remaining <= 3:
        return None
    try:
        out = await asyncio.wait_for(
            llm.chat(model=agent_model(), messages=messages + [{"role": "assistant", "content": draft},
                                                               {"role": "user", "content": fix}],
                     tools=None, timeout=remaining), timeout=remaining)
    except Exception as e:
        logger.warning("[%s] sms agent rewrite failed: %s", rid, type(e).__name__)
        return None
    return (out.get("content") or "").strip() or None


async def _one_question(llm: LLM, messages: list[dict], text: str, st: "_RunState", ctx, deadline: float,
                        rid: str, res: "AgentResult") -> tuple[str, str | None]:
    """Two questions in one text, or the same question we already asked -> one rewrite (no tools), guarded again.
    Still two questions after that (or no rewrite) -> keep only the first question. -> (text, needs_staff)."""
    multi = multi_question(text)
    repeat = not multi and repeated_question(text, getattr(ctx, "recent", None))
    if not multi and not repeat:
        return text, None
    logger.info("[%s] sms agent reply rewrite: multi_q=%s repeat_q=%s", rid, multi, repeat)
    raw = await _rewrite_once(llm, messages, text, MULTI_Q_FIX if multi else REPEAT_Q_FIX, deadline, rid)
    if raw:
        new, no_reply, staff = guard(raw, st, ctx)
        if staff:
            return new, staff
        lost_greeting = _GREETING_MARK in text.lower() and _GREETING_MARK not in (new or "").lower()
        if new and not no_reply and not lost_greeting:
            text = new
    if multi_question(text):
        text = first_question(text)
    return text, None


# ─── fallback bookkeeping ────────────────────────────────────────────────────

def _fallback_sent_recently(ctx, now_utc: datetime) -> bool:
    for m in ctx.recent or []:
        if m.get("direction") != "outbound" or not (m.get("message") or "").strip().startswith(FALLBACK_TEXT):
            continue
        try:
            at = datetime.fromisoformat(str(m.get("created_at")).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return True
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if now_utc - at < timedelta(hours=24):
            return True
    return False


def _fallback(res: AgentResult, ctx, now_utc: datetime, err: str, rid: str) -> AgentResult:
    res.error = err
    res.needs_staff = res.needs_staff or f"AI could not answer ({err}); please reply to this texter"
    if ctx is not None and _fallback_sent_recently(ctx, now_utc):
        res.reply, res.no_reply = None, True
    else:
        res.reply, res.no_reply = FALLBACK_TEXT, False
    logger.warning("[%s] sms agent fallback err=%s sent=%s", rid, err, bool(res.reply))
    return res


# ─── main loop ───────────────────────────────────────────────────────────────

_WRITE_TOOLS = {"create_appointment_v2", "reschedule_appointment_v2", "cancel_appointment_v2"}
SAME_RUN_CONFIRM_TEXT = ("Ask the texter to confirm first; do not book yet. Send the read-back and wait for their "
                         "reply (nothing was booked, moved or cancelled).")


def _truthy(v) -> bool:
    return v is True or str(v).strip().lower() in ("true", "1", "yes")


def same_run_block(name: str, args, st: _RunState) -> bool:
    """create / reschedule / cancel with confirmed=true right after its own CONFIRM FIRST in this run -> the
    texter never answered the read-back. Blocked in code (#6)."""
    return name in _WRITE_TOOLS and _truthy((args or {}).get("confirmed")) and name in st.confirm_first


async def _chat_retry(llm: LLM, *, messages, tools, deadline: float, rid: str) -> dict:
    """One retry on any model error or empty answer; raises the last error."""
    last: Exception | None = None
    for attempt in (1, 2):
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            raise TimeoutError("agent time budget used up")
        try:
            out = await asyncio.wait_for(
                llm.chat(model=agent_model(), messages=messages, tools=tools, timeout=remaining),
                timeout=remaining)
            if (out.get("content") or "").strip() or out.get("tool_calls"):
                return out
            last = ValueError("empty model answer")
        except Exception as e:
            last = e
        logger.warning("[%s] sms agent model attempt %d failed: %s", rid, attempt, type(last).__name__)
    raise last or RuntimeError("model failed")


async def run_agent(phone: str, new_msgs: list[dict], *, rid: str, llm: LLM | None = None,
                    now_utc: datetime | None = None, ctx: "ctxmod.Ctx | None" = None,
                    tool_dispatch=None) -> AgentResult:
    """ctx / tool_dispatch: used only by the dashboard test chat (app/sms_agent/sandbox.py) to pass a made-up
    CONTEXT and pretend writes. None (the pipeline) = build_context from the DB + the real tools.dispatch."""
    res = AgentResult()
    prebuilt, ctx = ctx, None
    now_utc = now_utc or datetime.now(timezone.utc)
    llm = llm or get_llm()
    if llm is None:
        res.error, res.needs_staff, res.no_reply = "no_key", "AI off (no OpenAI key): please reply to this texter", True
        return res
    ctx = None
    try:
        ctx = prebuilt if prebuilt is not None else await ctxmod.build_context(phone, rid, now_utc)
        new_ids = {m.get("id") for m in new_msgs if m.get("id")}
        if new_ids:
            ctx.recent = [m for m in ctx.recent if m.get("id") not in new_ids]
        system = render_prompt(ctxmod.render(ctx, now_utc))
        messages: list[dict] = [{"role": "system", "content": system},
                                {"role": "user", "content": _new_texts_message(new_msgs)}]
        st = _RunState()
        notes: dict[str, str] = {}
        deadline = time.monotonic() + float(os.getenv("SMS_AGENT_TOTAL_SECONDS") or TOTAL_SECONDS)
        rounds = 0
        while True:
            tools = toolmod.TOOL_SCHEMAS if rounds < MAX_TOOL_ROUNDS else None
            try:
                out = await _chat_retry(llm, messages=messages, tools=tools, deadline=deadline, rid=rid)
            except Exception as e:
                return _fallback(res, ctx, now_utc, type(e).__name__, rid)
            calls = out.get("tool_calls") or []
            if not calls or tools is None:
                text, no_reply, staff = guard(out.get("content"), st, ctx)
                if text and not staff:
                    text, staff = await _one_question(llm, messages, text, st, ctx, deadline, rid, res)
                res.reply, res.no_reply = text, no_reply or not text
                if notes:
                    res.tool_notes = " || ".join(notes[k] for k in ("done", "pending", "offer", "visits")
                                                 if k in notes)[:TOOL_NOTES_MAX]
                res.needs_staff = res.needs_staff or staff
                logger.info("[%s] sms agent done phone=%s rounds=%d tools=%s no_reply=%s chars=%d staff=%s",
                            rid, mask_phone(phone), rounds, res.tools, res.no_reply, len(text or ""),
                            bool(res.needs_staff))
                return res
            rounds += 1
            for i, c in enumerate(calls):
                c.setdefault("id", f"call-{rounds}-{i}")
            messages.append({"role": "assistant", "content": out.get("content"), "tool_calls": [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": _json(c.get("arguments"))}} for c in calls]})
            for c in calls:
                name = c.get("name") or ""
                cargs = c.get("arguments") if isinstance(c.get("arguments"), dict) else {}
                if same_run_block(name, cargs, st):
                    logger.warning("[%s] sms agent blocked %s confirmed=true in the same run as CONFIRM FIRST",
                                   rid, name)
                    res.tools.append(name + ":blocked")
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": SAME_RUN_CONFIRM_TEXT})
                    continue
                tout = await (tool_dispatch or toolmod.dispatch)(name, cargs, ctx, rid)
                res.tools.append(name)
                res.side_effects = res.side_effects or tout.side_effect
                if tout.needs_staff:
                    res.needs_staff = tout.needs_staff
                if getattr(tout, "opt_out", False):
                    res.opt_out = True
                head = tout.text.split(":", 1)[0].strip()
                if head in ("BOOKED", "RESCHEDULED", "CANCELLED"):
                    st.successes.add(head)
                if name in _WRITE_TOOLS and tout.text.startswith("CONFIRM FIRST"):
                    st.confirm_first.add(name)
                note = tool_note(name, cargs, tout.text)
                if note:
                    notes[note[0]] = note[1]
                    if note[0] == "done":
                        notes.pop("pending", None)
                if name in _WRITE_TOOLS and not tout.text.startswith(("LATE CHANGE", "CONFIRM FIRST")):
                    st.write_attempts.add(name)     # a real write try (done, taken, failed ...); not the read-back
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": tout.text})
    except Exception as e:   # context / prompt / tool bug: never crash the pipeline
        logger.exception("[%s] sms agent crashed: %s", rid, type(e).__name__)
        return _fallback(res, ctx, now_utc, type(e).__name__, rid)


def _json(v) -> str:
    import json
    try:
        return json.dumps(v if isinstance(v, dict) else {}, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"
