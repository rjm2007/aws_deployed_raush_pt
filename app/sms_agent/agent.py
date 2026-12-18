"""
Elliot by text: one model + function tools (Layer 2), plus an output guard.

run_agent(phone, new_msgs, *, rid, llm=None) -> AgentResult
  - builds CONTEXT in code (context.py), renders prompt.md + clinic_facts.md
  - loop: model -> tool -> model ... at most MAX_TOOL_ROUNDS tool rounds, TOTAL_SECONDS overall
  - model error: retry once, then the fixed fallback (at most once per 24h) + needs_staff
  - every model call is capped at CALL_SECONDS (env SMS_AGENT_CALL_SECONDS, default 20 s) inside the TOTAL_SECONDS
    budget, so one slow call can't eat the whole run (PY03: a 45 s call hit the budget right after a BOOKED)
  - timeout / error AFTER a finished write (BOOKED / RESCHEDULED / CANCELLED this run): never the generic fallback;
    a short fixed confirmation built from the tool result (write_confirm_text); a read-only run keeps the fallback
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
import contextvars
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from app.core.logger import logger
from app.sms_agent import context as ctxmod
from app.sms_agent import intent as intent_mod
from app.sms_agent import quiet_hours as qh
from app.sms_agent import safety
from app.sms_agent import tools as toolmod
from app.sms_agent import turn_checks as tc
from app.sms_agent.llm import LLM, agent_model, get_llm
from app.utils.log_safe import mask_phone

MAX_TOOL_ROUNDS = 6
TOTAL_SECONDS = 45.0
CALL_SECONDS = 20.0          # cap per model call (one retry fits inside TOTAL_SECONDS)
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
    intent: object = None       # intent.Intent of their texts to our pending read-back (None = nothing pending)
    tool_notes: str | None = None   # ids / pending CONFIRM FIRST for the NEXT run (stored in the reply's meta)
    writes: list = field(default_factory=list)   # result texts of finished writes this run (BOOKED / RESCHEDULED / ...)
    write_confirm: bool = False     # reply is the code-built confirmation after a timeout / error past a write
    locations: list = field(default_factory=list)   # `location` args of tool calls run this run (pipeline saves the clinic)


# tools whose `location` arg names the clinic the texter wants (pipeline.remember_location saves it on the lead)
_LOCATION_TOOLS = {"check_availability_v2", "create_appointment_v2", "save_contact"}

# the pipeline / sandbox put an AgentResult here before run_agent so a finished write survives an OUTER timeout
# (asyncio.wait_for cancels run_agent and its return value is lost; this object is filled as the run goes)
RESULT_SINK: "contextvars.ContextVar[AgentResult | None]" = contextvars.ContextVar("sms_agent_result_sink", default=None)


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


def _last_ours(ctx) -> dict | None:
    """Our last text in CONTEXT (None when they texted after it, e.g. after a [NO_REPLY])."""
    rec = list(getattr(ctx, "recent", None) or [])
    return rec[-1] if rec and rec[-1].get("direction") == "outbound" else None


def _ctx_offers(ctx) -> list[dict]:
    out = []
    for m in getattr(ctx, "recent", None) or []:
        meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
        out += tc.offers_from(meta.get("tool_notes"))
    return out


def code_notes(new_msgs: list[dict], ctx=None, now_utc: datetime | None = None) -> list[str]:
    """Short facts the code adds under their text (H2 / H3 / M10). Pure (unit-tested)."""
    bodies = [" ".join(str(m.get("message") or "").split()) for m in new_msgs]
    bodies = [b for b in bodies if b]
    notes = []
    if now_utc is not None:
        sn = tc.sent_note(new_msgs, now_utc)
        if sn:
            notes.append(sn)
    last = _last_ours(ctx) if ctx is not None else None
    last_txt = (last or {}).get("message") or ""
    waiting = "WAITING FOR THEIR YES" in _meta_notes(last)
    # intent round: ONE decision for their texts (intent.py: vetoes + exact fast path, else the classifier)
    it = intent_mod.intent_of(bodies, last_txt) if last and bodies else None
    yes = it == intent_mod.CONFIRM
    action = tc.readback_action(last_txt) if last else None
    asked = bool(last and bodies and tc.pending_question(last_txt))
    checked = bool(last and bodies and intent_mod.needs_check(last_txt, waiting))
    no_move = bool(bodies) and tc.no_move_wish(bodies, last_txt) and _cancelish(bodies, last_txt, ctx)
    if no_move:
        notes.append(NO_MOVE_NOTE)                     # fix round 3 (N1 / N5); "no just cancel it" beats a yes
    elif yes and tc.move_offer(last_txt):
        notes.append(MOVE_YES_NOTE)
    elif yes and tc.pending_question(last_txt):
        if tc.readback_question(last_txt) or waiting:
            notes.append("Their text is a clear YES to your read-back. If the tool data shows WAITING FOR THEIR YES, "
                         "call that tool again with confirmed true now. If not, call the tool now without confirmed "
                         "for exactly the time you read back (same ids); when it returns CONFIRM FIRST with those same "
                         "details, call it again with confirmed true in this turn: their yes already covers it. "
                         "Never answer [NO_REPLY] here.")
        elif tc.yes_no_question(last_txt):
            notes.append("A short 'ok' / 'k' / 👍 / 'Liked' tapback here means YES to your last question. Never "
                         "answer [NO_REPLY] here.")
    elif asked and it == intent_mod.KEEP and action == "cancel" and not re.search(r"\bcancel", " ".join(bodies), re.I):
        notes.append(KEEP_NOTE)                        # fix round 4 (H1): "I'll be there" = keep the visit
    elif asked and it == intent_mod.KEEP and action == "move":
        notes.append(KEEP_MOVE_NOTE)                   # intent round (L4): "I'll keep tuesday" = it stays
    elif asked and it == intent_mod.DECLINE and checked and getattr(intent_mod.decided(bodies, last_txt), "source",
                                                                     None) == "model":
        notes.append(DECLINE_NOTE)                     # fix round 4 (M2): 'all good thanks' = no
    elif checked and intent_mod.unsure(bodies, last_txt):
        notes.append(ASK_AGAIN_NOTE)                   # intent round: classifier off / failed / not sure
    elif checked or (last and bodies and tc.readback_question(last_txt)):
        notes.append(NOT_YES_NOTE)
    level = safety.SAFETY_LEVEL.get()
    if bodies and (level == "unclear" or (level is None and qh.self_harm_unclear(" ".join(bodies)))):
        notes.append(SELF_HARM_NOTE)
    elif bodies and level == "none" and safety.strong_words(" ".join(bodies)):
        notes.append(NO_RISK_NOTE)                     # fix round 3 (F2): pain talk, not self-harm
    ct = tc.call_time(bodies) if bodies else None
    if ct:
        notes.append(f"'{ct}' is a call-time preference, NOT a do-not-call: never log DO NOT CALL for it. Call "
                     f"handoff_to_staff with best_time set to it, then keep helping by text.")
    if last and len(bodies) == 1:
        pn = tc.pick_note(bodies[0], last_txt, _ctx_offers(ctx))
        if pn:
            notes.append(pn)
    return notes


NO_MOVE_NOTE = ("They already said they do NOT want to move the visit: they want to CANCEL. Do not ask about moving "
                "again. Call cancel_appointment_v2 now (without confirmed) for that visit and read the cancel back as one "
                "yes / no question; cancel only after their clear yes to that read-back. If the visit is within 12 "
                "hours, follow the late-change rule.")
NO_RISK_NOTE = ("A safety check read their words (e.g. 'killing me', 'want to die', 'tired of living with this "
                "pain') as pain / injury / joking talk, NOT self-harm: do not send the 988 line or flag self-harm; "
                "answer their actual request normally (e.g. book the visit).")
SH_DNC_TEXT = ("NOT LOGGED (blocked by the system): their text may be about self-harm, so the front desk will reach "
               "out to them. Do not opt them out or log DO NOT CALL / TEXT. Follow the self-harm rule (988 line first).")
NO_MOVE_NUDGE = ("[Check by the system, not from the texter] They already said they do not want to move the visit, but "
                 "you asked about moving it again. Do not ask that. Call cancel_appointment_v2 (without confirmed) and "
                 "read the cancel back as one yes / no question.")


def _cancelish(bodies: list[str], last_txt: str, ctx) -> bool:
    """A cancel is on the table: they wrote cancel, or our last text offered to move / read back a cancel."""
    return bool(re.search(r"\bcancel", " ".join(bodies), re.IGNORECASE)) or tc.move_offer(last_txt) or bool(
        re.search(r"\bcancel", str(last_txt or ""), re.IGNORECASE))


def no_move_nudge(text: str | None, ctx, new_msgs: list[dict]) -> bool:
    """Our reply asks 'Would you rather move it?' after they said they don't want to move it (N5). Pure."""
    if not text or not tc.move_offer(text):
        return False
    bodies = [str(m.get("message") or "") for m in new_msgs]
    inbound = [str(m.get("message") or "") for m in (getattr(ctx, "recent", None) or [])[-4:]
               if m.get("direction") == "inbound"]
    last_txt = (_last_ours(ctx) or {}).get("message")
    return tc.no_move_wish(bodies, last_txt) or tc.no_move_wish(inbound)


MOVE_YES_NOTE = ("Your last text offered to MOVE the visit, so their yes / ok means MOVE it, not cancel: call "
                 "check_availability_v2 and offer new times. Cancel only if they write that they want to cancel.")
NOT_YES_NOTE = ("Their text is NOT a clear yes to your read-back (a no, a question, a change, an unclear emoji or an "
                "unfinished text). Do not call any tool with confirmed true. A no / 👎 / 'Disliked': nothing is done, "
                "say so briefly and ask what they would like instead (another time, or keep it as it is); do not read "
                "the same thing back again. A question or a change: answer it first. An unfinished text: wait for the "
                "rest with a short reply.")
KEEP_NOTE = ("Their text ('I'll be there' / 'see you then') means they will COME: they want to KEEP the visit, NOT "
             "cancel it. Do not cancel and never call cancel_appointment_v2 with confirmed. Reply briefly, e.g. "
             "\"Great, you're all set for <day and time of the visit>. See you then!\" If it is truly unclear, ask "
             "one question: keep it or cancel it?")
KEEP_MOVE_NOTE = ("Their text means they want to KEEP their current visit as it is, NOT move it (e.g. 'I'll keep "
                  "tuesday'). Do not move it and never call reschedule_appointment_v2 with confirmed. Reply briefly, "
                  "e.g. \"No problem, your <day and time of the current visit> visit stays as it is.\" Do not ask "
                  "keep-or-move again.")
ASK_AGAIN_NOTE = ("The system could not tell for sure whether their text is a yes to your read-back. Nothing is "
                  "done: do not call any tool with confirmed true. If their text asks or changes something, answer "
                  "that first; otherwise ask once, plainly, e.g. 'Just to be sure, should I go ahead and <book / move "
                  "/ cancel> it? Please reply yes or no.'")
DECLINE_NOTE = ("Their text ('all good' / 'I'm good' / 'no thanks' / 'all set') means NO to your last question (no "
                "need). It is plain English. Nothing is booked, moved or cancelled: do not call any tool with "
                "confirmed. Reply in one short text like: 'No problem, nothing is booked. Would you like a different "
                "day or time?' (a cancel or move question: 'No problem, your visit stays as it is.')")
MOVE_NOT_CREATE_TEXT = ("NOT DONE (blocked by the system): they asked to MOVE their existing visit ({visits}), not to "
                        "book a second one. Use reschedule_appointment_v2 with that visit's tebra_appointment_id and "
                        "the new time's ids (clinician_id, new_date, new_time), without confirmed, and read the move "
                        "back. Use create_appointment_v2 only if they clearly ask for an additional new visit.")
OPT_OUT_UNASKED_TEXT = ("NOT LOGGED (blocked by the system): they did not ask to stop texts (no 'stop texting', "
                        "'unsubscribe', 'don't text me' ...). Never opt a texter out on your own. If their text is "
                        "worrying or unclear, call handoff_to_staff so the front desk checks on them, and answer them.")
NAME_KNOWN_NUDGE = ("[Check by the system, not from the texter] They already sent their first and last name "
                    "('{name}'). Never ask for their name or last name again. Use that name: call save_contact with it "
                    "now if it is not saved yet, then continue (check_availability_v2 and offer times, or the next "
                    "step).")
HOLD_FIX = ("[Check by the system, not from the texter] There is no 'hold' on a time: never offer to hold, reserve "
            "for later or keep a time on hold. Rewrite: offer to book it now (read-back) or to look at other times. "
            "Do not call tools.")
TIMES_NUDGE = ("[Check by the system, not from the texter] Your reply offers {times}, but no tool returned that time "
               "(this turn or the tool data in CONTEXT). Never suggest a time from memory: call check_availability_v2 "
               "now and offer only times it returns.")
TIMES_FIX = ("[Check by the system, not from the texter] Your reply offers {times}, which no tool returned. Rewrite it "
             "without that time: offer only times from the tool results, or ask what day / time suits them. Do not "
             "call tools.")
SELF_HARM_NOTE = ("Their text mentions hurting themselves; it may be about an injury or exercise. Follow the "
                  "self-harm rule: if it could mean self-harm, send the 988 line first. If it is clearly about PT or "
                  "an injury, answer it (no medical advice) and do not mention self-harm, this note or the front desk flag.")


def _meta_notes(msg: dict | None) -> str:
    meta = (msg or {}).get("meta") if isinstance((msg or {}).get("meta"), dict) else {}
    return str(meta.get("tool_notes") or "")


def _new_texts_message(new_msgs: list[dict], ctx=None, now_utc: datetime | None = None) -> str:
    bodies = [" ".join(str(m.get("message") or "").split()) for m in new_msgs]
    bodies = [b for b in bodies if b] or ["(empty text)"]
    # framed so the model reads it as the answer to its own last message in CONTEXT (a bare "Jamie Smsagent" or
    # "yes" was sometimes treated as a new conversation in real-model runs)
    if len(bodies) == 1:
        msg = "Their new text (reply to it, continuing the thread in CONTEXT):\n" + bodies[0]
    else:
        msg = ("Their new texts arrived together; answer once, covering all of them (continue the thread in CONTEXT):\n"
               + "\n".join(f"- {b}" for b in bodies))
    notes = code_notes(new_msgs, ctx, now_utc)
    if notes:
        msg += "\n(Code notes, not from the texter: " + " ".join(notes) + ")"
    return msg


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
    confirm_args: dict = field(default_factory=dict)   # tool -> args key of its CONFIRM FIRST this run (H1)
    clinicians: dict = field(default_factory=dict)     # clinician_id -> name from offers (CONTEXT notes + this run)
    logged: list = field(default_factory=list)         # (crm_status, summary) of log_outcome calls this run (H4)
    nudged: bool = False                               # the one-time correction of a final reply was used (H1/M2/M3)
    done: dict = field(default_factory=dict)           # (tool, args key) -> result text of a finished write (fix 3)
    tool_times: set = field(default_factory=set)       # HH:MM times any tool returned / was called with (fix 4 L8)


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
    cap = _call_cap(remaining)
    try:
        out = await asyncio.wait_for(
            llm.chat(model=agent_model(), messages=messages + [{"role": "assistant", "content": draft},
                                                               {"role": "user", "content": fix}],
                     tools=None, timeout=cap), timeout=cap)
    except Exception as e:
        logger.warning("[%s] sms agent rewrite failed: %s", rid, type(e).__name__)
        return None
    got = (out.get("content") or "").strip() or None
    if got and _REFUSAL.search(got):
        logger.warning("[%s] sms agent rewrite was a refusal, kept the draft", rid)
        return None
    return got


# a rewrite that came back as a model refusal ("I'm sorry, but I can't complete that request.") is never sent
_REFUSAL = re.compile(r"\b(?:can'?t|cannot|unable to) (?:complete|help with|assist with|fulfill|do) (?:that|this|your) "
                      r"request\b|^i'?m sorry,? but i can'?t\b", re.IGNORECASE)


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


# ─── English only (M5) + junk characters (M17) ───────────────────────────────────────────────────────
async def _english_only(llm: LLM, messages: list[dict], text: str, st: "_RunState", ctx, deadline: float,
                        rid: str) -> str:
    """A reply with letters from a non-Latin script: a few stray ones (model junk) are dropped; a reply written in
    another script is rewritten ONCE in English, else replaced by the fixed English-only line."""
    bad = tc.foreign_script(text)
    if not bad:
        return text
    if len(bad) <= 4 and len(text) - len(bad) >= 20:
        logger.info("[%s] sms agent dropped %d non-Latin chars", rid, len(bad))
        return tc.strip_foreign(text)
    logger.info("[%s] sms agent reply not in English, rewrite", rid)
    raw = await _rewrite_once(llm, messages, text, tc.LANG_FIX, deadline, rid)
    if raw:
        new, no_reply, staff = guard(raw, st, ctx)
        if new and not no_reply and not staff and not tc.foreign_script(new):
            return new
    return tc.LANGUAGE_LINE


async def _hold_and_times(llm: LLM, messages: list[dict], text: str, st: "_RunState", ctx, new_msgs: list[dict],
                          deadline: float, rid: str) -> str:
    """Fix round 4 (L8): a 'hold' offer, or a time no tool returned (left after the one nudge) -> ONE rewrite (no
    tools); the rewrite is kept only when it fixes it and passes the guard."""
    hold = tc.hold_offer(text)
    bad = tc.unknown_times(text, allowed_times(ctx, new_msgs, st))
    if not hold and not bad:
        return text
    logger.info("[%s] sms agent rewrite: hold=%s unknown_times=%d", rid, hold, len(bad))
    fix = HOLD_FIX if hold else TIMES_FIX.format(times=", ".join(sorted(set(bad))))
    raw = await _rewrite_once(llm, messages, text, fix, deadline, rid)
    if raw:
        new, no_reply, staff = guard(raw, st, ctx)
        if new and not no_reply and not staff and not tc.hold_offer(new) and not tc.unknown_times(
                new, allowed_times(ctx, new_msgs, st)):
            return new
    return text


# ─── H4 / M4: a promise of front-desk contact or "don't call me" always reaches staff ─────────────────
AUTO_DNC_SUMMARY = "DO NOT CALL: prefers texts (logged by code: they asked not to be called)"
AUTO_HANDOFF_REASON = "auto: Elliot told the texter the front desk will reach out"
AUTO_FLAG_REASON = "auto: Elliot pointed the texter to the front desk"


async def _auto_staff(res: AgentResult, st: "_RunState", ctx, new_msgs: list[dict], text: str, dispatch,
                      rid: str) -> None:
    """After the final reply: (1) they asked not to be called and no 'DO NOT CALL' outcome was logged -> code calls
    log_outcome 'DO NOT CALL: prefers texts' (every lead on the phone -> manual_follow_up + do_not_call, as before);
    (2) the reply promises a call / text from the team or asks the best callback time and no handoff / follow-up
    outcome ran -> code calls handoff_to_staff; a softer 'the front desk can help' -> staff flag only."""
    bodies = [str(m.get("message") or "") for m in new_msgs]
    their = " | ".join(" ".join(b.split()) for b in bodies)[:300]
    try:
        if tc.prefers_texts(bodies) and not any(sm.upper().lstrip(" -:").startswith("DO NOT CALL")
                                                for _s, sm in st.logged):
            status = "complete" if st.successes else "manual_follow_up"
            out = await dispatch("log_outcome", {"crm_status": status, "summary": AUTO_DNC_SUMMARY}, ctx, rid)
            res.tools.append("log_outcome:auto")
            st.logged.append((status, AUTO_DNC_SUMMARY))
            res.side_effects = res.side_effects or out.side_effect
            res.needs_staff = res.needs_staff or out.needs_staff
            logger.info("[%s] sms agent auto log_outcome DO NOT CALL", rid)
        ct = tc.call_time(bodies)
        if ct and "handoff_to_staff" not in res.tools:
            out = await dispatch("handoff_to_staff", {"reason": f"call-time preference: {ct}", "best_time": ct,
                                                      "summary": f"Their text: {their}"}, ctx, rid)
            res.tools.append("handoff_to_staff:auto")
            res.side_effects = res.side_effects or out.side_effect
            res.needs_staff = res.needs_staff or out.needs_staff or f"call-time preference: {ct}"
            logger.info("[%s] sms agent auto handoff_to_staff (call time)", rid)
        if "988" in str(text or "") and "handoff_to_staff" not in res.tools:
            out = await dispatch("handoff_to_staff", {"reason": AUTO_SELF_HARM_REASON,
                                                      "summary": f"Their text: {their}"}, ctx, rid)
            res.tools.append("handoff_to_staff:auto")
            res.side_effects = res.side_effects or out.side_effect
            res.needs_staff = res.needs_staff or out.needs_staff or AUTO_SELF_HARM_REASON
            return
        kind = tc.promises_staff(text)
        handled = ("handoff_to_staff" in res.tools or bool(res.needs_staff)
                   or any(s == "manual_follow_up" or sm.upper().lstrip(" -:").startswith(("DO NOT", "LATE CHANGE"))
                          for s, sm in st.logged))
        if kind == "strong" and not handled:
            out = await dispatch("handoff_to_staff", {"reason": AUTO_HANDOFF_REASON,
                                                      "summary": f"Their text: {their}"}, ctx, rid)
            res.tools.append("handoff_to_staff:auto")
            res.side_effects = res.side_effects or out.side_effect
            res.needs_staff = res.needs_staff or out.needs_staff or AUTO_HANDOFF_REASON
            logger.info("[%s] sms agent auto handoff_to_staff", rid)
        elif kind == "weak" and not handled:
            res.needs_staff = f"{AUTO_FLAG_REASON}. Their text: {their}"
    except Exception as e:      # never lose the reply over this
        logger.warning("[%s] sms agent auto staff failed: %s", rid, type(e).__name__)
        res.needs_staff = res.needs_staff or AUTO_FLAG_REASON


# ─── fix round 2 (Y11): the 12-hour late-change line is reliable; never the same text twice ───────────────
LATE_LINE_CANCEL = toolmod._LATE_SMS + "cancellation?"
LATE_LINE_CHANGE = toolmod._LATE_SMS + "change?"
_CHANGE_ASK = re.compile(r"\b(cancel\w*|move|moving|reschedul\w*|change|switch|push (it|back)|can'?t (make|come|go)|"
                         r"won'?t (make|be able)|skip|different (time|day)|another (time|day)|call off)\b", re.IGNORECASE)
_RUN_LATE = re.compile(r"\b(running late|run late|be late|few min(ute)?s? late|\d+ ?min(ute)?s? late)\b", re.IGNORECASE)
_TODAYISH = re.compile(r"\b(today|tonight|this (morning|afternoon|evening)|in an hour|now)\b", re.IGNORECASE)
_DANGER_Q = re.compile(r"\b(immediate danger|in danger right now|are you safe|keep yourself safe|thoughts of "
                       r"(suicide|hurting|harming|ending)|suicid\w*|crisis line)\b", re.IGNORECASE)
AUTO_SELF_HARM_REASON = "possible self-harm: please call them now (988 / 911 line sent)"
REPEAT_REPLY_FIX = ("[Check by the system, not from the texter] You already sent exactly this text. Do not repeat it: "
                    "answer their new text in a different short way (confirm the next step, or ask the best time to "
                    "call). Do not call tools.")


def _n(text) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", str(text or "").lower()).split())


def late_line_needed(text: str, ctx, new_msgs: list[dict]) -> str | None:
    """A LATE visit (within 12 h) in CONTEXT, they ask to move / cancel it, our reply lacks the 12-hour wording and
    none of our last 3 texts gave it -> the fixed late-change line (Flow 'Late changes'), else None. Pure."""
    ups = list(getattr(ctx, "upcoming", None) or [])
    late = [u for u in ups if u.get("late")]
    if not late or "12 hours" in str(text or ""):
        return None
    body = " ".join(str(m.get("message") or "") for m in new_msgs)
    if not _CHANGE_ASK.search(body) or _RUN_LATE.search(body):
        return None
    if len(late) < len(ups) and not _TODAYISH.search(body):
        return None                       # another (not late) visit may be the one they mean
    ours = [m for m in (getattr(ctx, "recent", None) or []) if m.get("direction") == "outbound"][-3:]
    if any("12 hours" in str(m.get("message") or "") for m in ours):
        return None
    return LATE_LINE_CANCEL if re.search(r"\bcancel|call off|skip|can'?t (make|come|go)|won'?t", body, re.I) \
        else LATE_LINE_CHANGE


def repeats_ours(text: str | None, recent: list[dict] | None) -> bool:
    """The reply is word for word one of our last 2 texts (Y11 sent the same line twice). Pure."""
    t = _n(text)
    if not t or len(t) < 12:
        return False
    ours = [m for m in (recent or []) if m.get("direction") == "outbound"][-2:]
    return any(_n(m.get("message")) == t for m in ours)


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


def _notes_text(notes: dict) -> str:
    return " || ".join(notes[k] for k in ("done", "pending", "offer", "visits") if k in notes)[:TOOL_NOTES_MAX]


def _call_cap(remaining: float) -> float:
    try:
        cap = float(os.getenv("SMS_AGENT_CALL_SECONDS") or CALL_SECONDS)
    except ValueError:
        cap = CALL_SECONDS
    return max(0.1, min(remaining, cap))


# ─── confirmation after a timeout / error past a finished write (PY03) ──────────────────────────────
_W_BOOKED = re.compile(r"^BOOKED:\s*.+? with (?P<prov>.+?) on (?P<when>.+?) at our (?P<clinic>.+?) clinic\b")
_W_MOVED = re.compile(r"^RESCHEDULED:\s*.+? moved to (?P<prov>.+?) on (?P<when>.+?) at our (?P<clinic>.+?) clinic\b")
_W_CANCEL = re.compile(r"^CANCELLED:\s*their (?P<when>.+?) appointment(?: with (?P<who>.+?))? at our "
                       r"(?P<clinic>.+?) clinic is cancelled")
_W_OLD_LEFT = "could not be removed automatically"
WRITE_UNCLEAR_STAFF = "AI timed out after a finished booking change; check the details sent to this texter"
OLD_LEFT_STAFF = "moved by text but the old time could not be removed: please clear it in Tebra"


def _w_clean(v: str | None) -> str:
    return " ".join(str(v or "").split()).strip(" .,")


def write_confirm_text(writes: list[str]) -> tuple[str | None, str | None]:
    """Finished write results (in order) -> (short fixed confirmation <= MAX_CHARS, needs_staff or None).
    None text = no finished write. Pure (unit-tested). The text always passes guard() with the same successes."""
    parts, staff, kinds = [], None, []
    for w in writes or []:
        w = " ".join(str(w or "").split())
        head = w.split(":", 1)[0].strip()
        if head not in ("BOOKED", "RESCHEDULED", "CANCELLED"):
            continue
        kinds.append(head)
        if head == "BOOKED":
            m = _W_BOOKED.match(w)
            if m:
                parts.append(f"You're booked for {_w_clean(m['when'])} at {_w_clean(m['clinic'])} with "
                             f"{_w_clean(m['prov'])}.")
            else:
                parts.append("You're booked.")
                staff = staff or WRITE_UNCLEAR_STAFF
        elif head == "RESCHEDULED":
            m = _W_MOVED.match(w)
            if m:
                parts.append(f"Your visit is moved to {_w_clean(m['when'])} at {_w_clean(m['clinic'])} with "
                             f"{_w_clean(m['prov'])}.")
            else:
                parts.append("Your visit is moved.")
                staff = staff or WRITE_UNCLEAR_STAFF
            if _W_OLD_LEFT in w:
                parts.append("Our front desk will clear your old time.")
                staff = staff or OLD_LEFT_STAFF
        else:
            m = _W_CANCEL.match(w)
            if m:
                parts.append(f"Your {_w_clean(m['when'])} visit at {_w_clean(m['clinic'])} is cancelled.")
            elif "already cancelled" in w:
                parts.append("That visit is cancelled.")
            else:
                parts.append("Your visit is cancelled.")
                staff = staff or WRITE_UNCLEAR_STAFF
    if not parts:
        return None, None
    seen, uniq = set(), []
    for p in parts:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    tail = "Would you like to book a new time?" if set(kinds) == {"CANCELLED"} else "Anything else I can help with?"
    text = " ".join(uniq + [tail])
    if len(text) > MAX_CHARS:      # never cut a time in half: fall back to the short forms
        short = {"BOOKED": "You're booked.", "RESCHEDULED": "Your visit is moved.", "CANCELLED": "Your visit is cancelled."}
        text = " ".join(dict.fromkeys(short[k] for k in kinds)) + " Our front desk will text you the details. " + tail
        staff = staff or WRITE_UNCLEAR_STAFF
    return text[:MAX_CHARS], staff


def _fallback(res: AgentResult, ctx, now_utc: datetime, err: str, rid: str,
              notes: dict | None = None) -> AgentResult:
    res.error = err
    text, staff = write_confirm_text(res.writes)
    if text:
        # PY03: the visit IS booked / moved / cancelled -> say so; never "front desk will follow up"
        res.reply, res.no_reply, res.write_confirm = text, False, True
        res.needs_staff = res.needs_staff or staff
        if notes:
            res.tool_notes = _notes_text(notes)
        logger.warning("[%s] sms agent %s after a finished write: code confirmation sent (staff=%s)", rid, err,
                       bool(res.needs_staff))
        return res
    res.tool_notes = None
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
    texter never answered the read-back. Blocked in code (#6), unless same_run_ok() (H1)."""
    return name in _WRITE_TOOLS and _truthy((args or {}).get("confirmed")) and name in st.confirm_first


_KEY_SKIP = {"confirmed", "name", "patient_full_name"}


def args_key(args) -> str:
    a = {k: str(v) for k, v in sorted((args or {}).items()) if k not in _KEY_SKIP and v not in (None, "")}
    return _json(a)


def _readback_fresh(last: dict, new_msgs: list[dict]) -> bool:
    """Our read-back is at most 24 h older than their newest text (no times = True; the other checks still apply)."""
    try:
        at = datetime.fromisoformat(str(last.get("created_at")).replace("Z", "+00:00"))
        at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        newest = max(datetime.fromisoformat(str(m.get("created_at")).replace("Z", "+00:00")) for m in new_msgs
                     if m.get("created_at"))
        newest = newest if newest.tzinfo else newest.replace(tzinfo=timezone.utc)
        return newest - at <= timedelta(hours=24)
    except (TypeError, ValueError):
        return True


def same_run_ok(name: str, args, st: _RunState, ctx, new_msgs: list[dict]) -> bool:
    """H1 (Dec 10): a confirmed=true call right after its own CONFIRM FIRST in this run is ALLOWED only when
      1. the CONFIRM FIRST in this run was for exactly these args (clinician / date / time / visit), and
      2. our previous text (the last message before their new text, at most 24 h old) already read back the same
         date + time (+ clinician / clinic when named) and asked to book / move / cancel, and
      3. every new text is a clear yes on its own (tc.affirmation: 'yes', 'ok', 'k', 👍, 'Liked ...'; never
         'yes but ...', a question, a new time).
    So the texter has seen the exact details and said yes to them: the two-step rule holds, only the model's
    missing first tool call is caught up. The real create / reschedule / cancel still re-checks the slot (engine +
    live Tebra) and its 600 s CONFIRM FIRST gate."""
    if not same_run_block(name, args, st) or st.confirm_args.get(name) != args_key(args):
        return False
    bodies = [str(m.get("message") or "") for m in new_msgs]
    last = _last_ours(ctx)
    if not last or not tc.all_affirm(bodies, last.get("message")) or tc.move_offer(last.get("message")):
        return False
    if not _readback_fresh(last, new_msgs):
        return False
    lead = getattr(ctx, "active_lead", None) or {}
    return tc.readback_matches(name, args, last.get("message"), said_at=last.get("created_at"),
                               clinicians=st.clinicians, upcoming=getattr(ctx, "upcoming", None),
                               default_clinic=lead.get("preferred_location"))


CONFIRM_BLOCK_TEXT = ("NOT DONE (blocked by the system): {why} Nothing was booked, moved or cancelled. Answer what "
                      "their text actually says (a question, a no, a change, an unclear emoji). If they still want it, "
                      "read the details back again and wait for a clear yes. Do not call it with confirmed true now.")
MOVE_NOT_CANCEL_TEXT = ("NOT DONE (blocked by the system): your last text offered to move the visit and they said yes, "
                        "so they want to MOVE it, not cancel. Call check_availability_v2 and offer new times. Cancel "
                        "only after they write that they want to cancel.")
DNC_TEMP_TEXT = ("NOT LOGGED (blocked by the system): they only limited WHEN to call ('{ct}'), they did not ask never "
                 "to be called. Do not log DO NOT CALL. Call handoff_to_staff with best_time '{ct}' and keep helping "
                 "by text.")


def confirm_problem(name: str, args, ctx, new_msgs: list[dict], st: "_RunState") -> str | None:
    """Fix round 2 (F1): EVERY confirmed=true create / reschedule / cancel (the normal next-run yes too) needs, in
    code: (1) our last text in CONTEXT read back exactly this write (date + time [+ clinician / clinic]; not an offer
    list, not an either / or question) and (2) every new text is a clear yes to it (tc.affirmation with our last
    text: no 'no' / 👎 / 'Disliked' / 'yes what about thursday?' / 'ok so' / '[SYSTEM NOTE ...]' / an old tapback).
    -> None = allowed, else why it is blocked."""
    last = _last_ours(ctx)
    if not last:
        return "they texted after your last message and there is no read-back right before their text."
    last_txt = last.get("message")
    bodies = [str(m.get("message") or "") for m in new_msgs]
    if not tc.all_affirm(bodies, last_txt):
        return "their new text is not a clear yes to your read-back."
    act = tc.readback_action(last_txt)
    if (act == "cancel") != (name == "cancel_appointment_v2") and act is not None:
        return "their yes was to a different action than this one (cancel vs book / move)."
    if tc.move_offer(last_txt) and name == "cancel_appointment_v2":
        return "your last text offered to move the visit; a yes there means move, not cancel."
    lead = getattr(ctx, "active_lead", None) or {}
    if not tc.readback_matches(name, args, last_txt, said_at=last.get("created_at"), clinicians=st.clinicians,
                               upcoming=getattr(ctx, "upcoming", None), default_clinic=lead.get("preferred_location")):
        return "your last text did not read back exactly this (same date, time, therapist and clinic) as a yes / no question."
    return None


def auto_confirm_ok(name: str, args, tool_text: str, ctx, new_msgs: list[dict], st: "_RunState") -> bool:
    """A write tool WITHOUT confirmed came back CONFIRM FIRST, while our last text already read back exactly this
    write and every new text is a clear yes to it -> code sends the confirmed call (no second 'Just to confirm ...?').
    Same checks as the model's own confirmed=true (confirm_problem); a yes to 'rather move it?' never cancels."""
    if name not in _WRITE_TOOLS or _truthy((args or {}).get("confirmed")):
        return False
    if not str(tool_text or "").startswith("CONFIRM FIRST") or move_yes_cancel(name, ctx, new_msgs):
        return False
    last = _last_ours(ctx)
    if not last or not _readback_fresh(last, new_msgs):
        return False
    return confirm_problem(name, {**(args or {}), "confirmed": True}, ctx, new_msgs, st) is None


def move_yes_cancel(name: str, ctx, new_msgs: list[dict]) -> bool:
    """'yes' / 'ok' to 'Would you rather move it?' and the model calls cancel -> blocked (F5)."""
    if name != "cancel_appointment_v2":
        return False
    last = _last_ours(ctx)
    bodies = [str(m.get("message") or "") for m in new_msgs]
    return bool(last) and tc.move_offer(last.get("message")) and tc.all_affirm(bodies, last.get("message")) \
        and not tc.no_move_wish(bodies, last.get("message"))      # "no just cancel it" is not a yes to moving


def _recent_inbound(ctx, n: int = 6) -> list[str]:
    return [str(m.get("message") or "") for m in (getattr(ctx, "recent", None) or [])[-n:]
            if m.get("direction") == "inbound"]


def move_not_create(name: str, ctx, new_msgs: list[dict]) -> str | None:
    """Fix round 4 (M3): create_appointment_v2 while the texter has an upcoming visit and asked to MOVE it (this text
    or their last few) and never asked for an additional visit -> the visit(s) to reschedule, else None. Pure."""
    if name != "create_appointment_v2":
        return None
    ups = list(getattr(ctx, "upcoming", None) or [])
    if not ups:
        return None
    texts = _recent_inbound(ctx) + [str(m.get("message") or "") for m in new_msgs]
    if not tc.move_wish(texts) or tc.extra_visit_wish(texts):
        return None
    return "; ".join(f"tebra_appointment_id {u.get('tebra_appointment_id')} on {u.get('date')} {u.get('time')}"
                     for u in ups[:3])


_OPT_OUT_SUMMARY = re.compile(r"^\W*DO NOT (?:CALL\s*(?:/|OR|AND|&)\s*)?TEXT\b", re.IGNORECASE)


def opt_out_unasked(name: str, args, ctx, new_msgs: list[dict]) -> bool:
    """Fix round 4 (L1): log_outcome 'DO NOT TEXT' / 'DO NOT CALL/TEXT' (= opt-out) while none of their texts asked
    to stop texts -> blocked ('cancel everything, i won't need it after this weekend' is not a STOP). Pure."""
    if name != "log_outcome":
        return False
    if not _OPT_OUT_SUMMARY.search(str((args or {}).get("summary") or "")):
        return False
    texts = [str(m.get("message") or "") for m in new_msgs] + _recent_inbound(ctx, 4)
    return not tc.explicit_stop(texts)


def known_name(ctx, new_msgs: list[dict]) -> str | None:
    """Fix round 4 (L6): a first + last name the texter already sent in answer to our name question (this text or
    the thread), else None. Pure."""
    seq = list(getattr(ctx, "recent", None) or []) + [{"direction": "inbound", **m} for m in new_msgs]
    for prev, cur in zip(seq, seq[1:]):
        if prev.get("direction") == "outbound" and cur.get("direction") == "inbound" and tc.asks_name(
                prev.get("message")):
            got = tc.name_answer(cur.get("message"))
            if got:
                return got
    return None


def name_reask(text: str | None, ctx, new_msgs: list[dict]) -> str | None:
    """The reply asks for the (last) name again although they already sent first + last -> that name."""
    if not text or not tc.asks_name(text):
        return None
    return known_name(ctx, new_msgs)


def unsaved_name(ctx, new_msgs: list[dict], tools_run: list) -> str | None:
    """Kris feedback (Dec 2026): a new texter answered our name question with first + last name in THIS run, and
    save_contact did not run -> that name (one nudge: save it). Real luna once replied 'Hi Jordan, what would you
    like help with?' and saved nothing. Pure."""
    if getattr(ctx, "contact_type", "") not in ("unknown", "patient_past"):
        return None
    if any(str(t).split(":", 1)[0] == "save_contact" for t in tools_run or []):
        return None
    last = (_last_ours(ctx) or {}).get("message")
    if not tc.asks_name(last):
        return None
    for m in new_msgs:
        got = tc.name_answer(m.get("message"))
        if got:
            return got
    return None


def allowed_times(ctx, new_msgs: list[dict], st: "_RunState") -> set[str]:
    """Times the reply may name: tool results (this run + CONTEXT tool data), their visits, their own texts, our
    earlier texts (offers made from tools). Clinic-hours sentences are skipped by tc.unknown_times."""
    ok = set(st.tool_times)
    ok |= {o["time"] for o in _ctx_offers(ctx)}
    ok |= {str(u.get("time") or "")[:5] for u in getattr(ctx, "upcoming", None) or []}
    for m in (getattr(ctx, "recent", None) or []):
        ok |= tc.times_in(m.get("message")) | tc.times_in(_meta_notes(m))
    for m in new_msgs:
        ok |= tc.times_in(m.get("message"))
    return ok


def sh_dnc(name: str, args) -> bool:
    """log_outcome 'DO NOT ...' in a run whose texts may be about self-harm (classifier 'unclear') -> blocked (N2)."""
    if name != "log_outcome" or safety.SAFETY_LEVEL.get() not in (safety.UNCLEAR, safety.CLEAR):
        return False
    return str((args or {}).get("summary") or "").upper().lstrip(" -:").startswith("DO NOT")


def temp_dnc(name: str, args, new_msgs: list[dict]) -> str | None:
    """log_outcome 'DO NOT CALL' (calls only) while their text only limits the call time -> the time, else None."""
    if name != "log_outcome":
        return None
    summary = str((args or {}).get("summary") or "").upper().lstrip(" -:")
    if not summary.startswith("DO NOT CALL") or summary.startswith(("DO NOT CALL/TEXT", "DO NOT CALL OR TEXT")):
        return None
    bodies = [str(m.get("message") or "") for m in new_msgs]
    if tc.prefers_texts(bodies):
        return None
    return tc.call_time(bodies) or tc.temporary_call_wish(bodies)


async def _chat_retry(llm: LLM, *, messages, tools, deadline: float, rid: str) -> dict:
    """One retry on any model error or empty answer; raises the last error."""
    last: Exception | None = None
    for attempt in (1, 2):
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            raise TimeoutError("agent time budget used up")
        try:
            cap = _call_cap(remaining)
            out = await asyncio.wait_for(
                llm.chat(model=agent_model(), messages=messages, tools=tools, timeout=cap),
                timeout=cap)
            if (out.get("content") or "").strip() or out.get("tool_calls"):
                return out
            last = ValueError("empty model answer")
        except Exception as e:
            last = e
        logger.warning("[%s] sms agent model attempt %d failed: %s", rid, attempt, type(last).__name__)
    raise last or RuntimeError("model failed")


_DEFAULT = object()


async def _decide_intent(ctx, new_msgs: list[dict], intent_llm, rid: str):
    """Intent round: the yes / no decision for their texts to our pending read-back (None = nothing pending)."""
    last = _last_ours(ctx)
    if not last:
        return None
    clf = intent_mod._classifier_llm() if intent_llm is _DEFAULT else intent_llm
    texts = [" ".join(str(m.get("message") or "").split()) for m in new_msgs]
    try:
        return await intent_mod.decide(last.get("message"), texts, waiting="WAITING FOR THEIR YES" in _meta_notes(last),
                                       llm=clf, rid=rid)
    except Exception as e:                      # never block the reply; no decision = not a yes
        logger.warning("[%s] sms intent decide failed: %s", rid, type(e).__name__)
        return None


async def run_agent(phone: str, new_msgs: list[dict], *, rid: str, llm: LLM | None = None,
                    now_utc: datetime | None = None, ctx: "ctxmod.Ctx | None" = None,
                    tool_dispatch=None, intent_llm=_DEFAULT) -> AgentResult:
    """ctx / tool_dispatch: used only by the dashboard test chat (app/sms_agent/sandbox.py) to pass a made-up
    CONTEXT and pretend writes. None (the pipeline) = build_context from the DB + the real tools.dispatch.
    intent_llm: the yes / no classifier client (default intent._classifier_llm(); None = fast path only)."""
    sink = RESULT_SINK.get()
    res = sink if sink is not None else AgentResult()
    prebuilt, ctx = ctx, None
    now_utc = now_utc or datetime.now(timezone.utc)
    llm = llm or get_llm()
    if llm is None:
        res.error, res.needs_staff, res.no_reply = "no_key", "AI off (no OpenAI key): please reply to this texter", True
        return res
    ctx = None
    tok_intent = None
    notes: dict[str, str] = {}
    try:
        ctx = prebuilt if prebuilt is not None else await ctxmod.build_context(phone, rid, now_utc)
        new_ids = {m.get("id") for m in new_msgs if m.get("id")}
        if new_ids:
            ctx.recent = [m for m in ctx.recent if m.get("id") not in new_ids]
        system = render_prompt(ctxmod.render(ctx, now_utc))
        res.intent = await _decide_intent(ctx, new_msgs, intent_llm, rid)
        tok_intent = intent_mod.CURRENT.set(res.intent)
        messages: list[dict] = [{"role": "system", "content": system},
                                {"role": "user", "content": _new_texts_message(new_msgs, ctx, now_utc)}]
        st = _RunState()
        st.clinicians = {str(o["clinician_id"]): o["name"] for o in _ctx_offers(ctx)}
        dispatch = tool_dispatch or toolmod.dispatch
        deadline = time.monotonic() + float(os.getenv("SMS_AGENT_TOTAL_SECONDS") or TOTAL_SECONDS)
        rounds = 0
        while True:
            tools = toolmod.TOOL_SCHEMAS if rounds < MAX_TOOL_ROUNDS else None
            try:
                out = await _chat_retry(llm, messages=messages, tools=tools, deadline=deadline, rid=rid)
            except Exception as e:
                return _fallback(res, ctx, now_utc, type(e).__name__, rid, notes)
            calls = out.get("tool_calls") or []
            if not calls or tools is None:
                text, no_reply, staff = guard(out.get("content"), st, ctx)
                if not st.nudged and tools is not None and not staff and not no_reply and \
                        no_move_nudge(text, ctx, new_msgs):
                    st.nudged = True
                    logger.info("[%s] sms agent nudge: no-move wish ignored", rid)
                    messages += [{"role": "assistant", "content": out.get("content") or ""},
                                 {"role": "user", "content": NO_MOVE_NUDGE}]
                    continue
                if not st.nudged and tools is not None and not staff and not no_reply and text:
                    nm = name_reask(text, ctx, new_msgs) or unsaved_name(ctx, new_msgs, res.tools)
                    bad_t = [] if nm else tc.unknown_times(text, allowed_times(ctx, new_msgs, st))
                    if nm or bad_t:
                        st.nudged = True
                        logger.info("[%s] sms agent nudge: %s", rid, "name not saved / re-ask" if nm else "time not from a tool")
                        fix = NAME_KNOWN_NUDGE.format(name=nm) if nm else TIMES_NUDGE.format(
                            times=", ".join(sorted(set(bad_t))))
                        messages += [{"role": "assistant", "content": out.get("content") or ""},
                                     {"role": "user", "content": fix}]
                        continue
                if not st.nudged and tools is not None and not staff:
                    why = tc.nudge_reason(text, no_reply, last_ours=(_last_ours(ctx) or {}).get("message"),
                                          confirm_first=st.confirm_first, tools_run=res.tools,
                                          has_upcoming=bool(getattr(ctx, "upcoming", None)),
                                          new_texts=[str(m.get("message") or "") for m in new_msgs])
                    if why:
                        # H1 / M2 / M3: ONE correction with tools (no [NO_REPLY] to a pending question, no read-back
                        # without CONFIRM FIRST, no "no longer available" / "I'll check" without a tool)
                        st.nudged = True
                        logger.info("[%s] sms agent nudge: %s", rid, why.split(".", 1)[0][-60:])
                        messages += [{"role": "assistant", "content": out.get("content") or ""},
                                     {"role": "user", "content": why}]
                        continue
                if text and not no_reply and not staff:
                    text = await _english_only(llm, messages, text, st, ctx, deadline, rid)
                if text and not no_reply and not staff:
                    text = await _hold_and_times(llm, messages, text, st, ctx, new_msgs, deadline, rid)
                if text and not staff:
                    text, staff = await _one_question(llm, messages, text, st, ctx, deadline, rid, res)
                if text and not no_reply and _DANGER_Q.search(text) and "988" not in text:
                    text = qh.SELF_HARM_REPLY          # never "Are you in immediate danger?" without 988 / 911 (F3)
                    res.needs_staff = res.needs_staff or AUTO_SELF_HARM_REASON
                if text and not no_reply:
                    late = late_line_needed(text, ctx, new_msgs)
                    if late:
                        logger.info("[%s] sms agent late-change line by code", rid)
                        text = late
                    elif repeats_ours(text, getattr(ctx, "recent", None)):
                        raw = await _rewrite_once(llm, messages, text, REPEAT_REPLY_FIX, deadline, rid)
                        new, nr, stf = guard(raw, st, ctx) if raw else (None, False, None)
                        if new and not nr and not stf and not repeats_ours(new, getattr(ctx, "recent", None)):
                            text = new
                res.reply, res.no_reply = text, no_reply or not text
                if notes:
                    res.tool_notes = _notes_text(notes)
                res.needs_staff = res.needs_staff or staff
                if not no_reply and text:
                    await _auto_staff(res, st, ctx, new_msgs, text, dispatch, rid)
                elif tc.prefers_texts([m.get("message") for m in new_msgs]) or tc.call_time(
                        [str(m.get("message") or "") for m in new_msgs]):
                    await _auto_staff(res, st, ctx, new_msgs, "", dispatch, rid)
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
                why = None
                if move_yes_cancel(name, ctx, new_msgs):
                    why = MOVE_NOT_CANCEL_TEXT
                elif name in _WRITE_TOOLS and _truthy(cargs.get("confirmed")) and not same_run_block(name, cargs, st):
                    prob = confirm_problem(name, cargs, ctx, new_msgs, st)
                    why = CONFIRM_BLOCK_TEXT.format(why=prob[0].upper() + prob[1:]) if prob else None
                elif move_not_create(name, ctx, new_msgs):
                    why = MOVE_NOT_CREATE_TEXT.format(visits=move_not_create(name, ctx, new_msgs))
                elif sh_dnc(name, cargs):
                    why = SH_DNC_TEXT
                elif opt_out_unasked(name, cargs, ctx, new_msgs):
                    why = OPT_OUT_UNASKED_TEXT
                elif temp_dnc(name, cargs, new_msgs):
                    why = DNC_TEMP_TEXT.format(ct=temp_dnc(name, cargs, new_msgs))
                if why:
                    logger.warning("[%s] sms agent blocked %s (confirm / move / call-time gate)", rid, name)
                    res.tools.append(name + ":blocked")
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": why})
                    continue
                dkey = (name, args_key(cargs))
                if name in _WRITE_TOOLS and _truthy(cargs.get("confirmed")) and dkey in st.done:
                    # already done in this run (code confirmed it): never a second write
                    res.tools.append(name + ":repeat")
                    messages.append({"role": "tool", "tool_call_id": c["id"],
                                     "content": "ALREADY DONE in this turn (do not repeat it): " + st.done[dkey]})
                    continue
                if same_run_block(name, cargs, st) and same_run_ok(name, cargs, st, ctx, new_msgs):
                    logger.info("[%s] sms agent %s confirmed in the same run: our last text read back the same "
                                "details and their text is a clear yes", rid, name)
                elif same_run_block(name, cargs, st):
                    logger.warning("[%s] sms agent blocked %s confirmed=true in the same run as CONFIRM FIRST",
                                   rid, name)
                    res.tools.append(name + ":blocked")
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": SAME_RUN_CONFIRM_TEXT})
                    continue
                tout = await dispatch(name, cargs, ctx, rid)
                if cargs.get("location") and name in _LOCATION_TOOLS:
                    res.locations.append(str(cargs["location"])[:80])
                if auto_confirm_ok(name, cargs, tout.text, ctx, new_msgs, st):
                    # fix round 3 (N4): our last text already read back exactly this and their text is a clear yes ->
                    # the model's missing confirmed=true is done by code (same checks as confirm_problem / same_run_ok)
                    res.tools.append(name)
                    st.confirm_first.add(name)
                    st.confirm_args[name] = args_key(cargs)
                    cargs = {**cargs, "confirmed": True}
                    logger.info("[%s] sms agent %s confirmed by code: read-back + clear yes already given", rid, name)
                    tout = await dispatch(name, cargs, ctx, rid)
                res.tools.append(name)
                st.tool_times |= tc.times_in(tout.text) | tc.times_in(_json(cargs))
                if name == "check_availability_v2":
                    st.clinicians.update({str(o["clinician_id"]): o["name"] for o in tc.offers_from(tout.text)})
                if name == "log_outcome":
                    st.logged.append((str(cargs.get("crm_status") or ""), str(cargs.get("summary") or "")))
                res.side_effects = res.side_effects or tout.side_effect
                if tout.needs_staff:
                    res.needs_staff = tout.needs_staff
                if getattr(tout, "opt_out", False):
                    res.opt_out = True
                head = tout.text.split(":", 1)[0].strip()
                if head in ("BOOKED", "RESCHEDULED", "CANCELLED"):
                    st.successes.add(head)
                    st.done[(name, args_key(cargs))] = tout.text
                    res.writes.append(tout.text)
                if name in _WRITE_TOOLS and tout.text.startswith("CONFIRM FIRST"):
                    st.confirm_first.add(name)
                    st.confirm_args[name] = args_key(cargs)
                note = tool_note(name, cargs, tout.text)
                if note:
                    notes[note[0]] = note[1]
                    if note[0] == "done":
                        notes.pop("pending", None)
                        res.tool_notes = _notes_text(notes)   # kept even if an outer timeout kills the run
                if name in _WRITE_TOOLS and not tout.text.startswith(("LATE CHANGE", "CONFIRM FIRST")):
                    st.write_attempts.add(name)     # a real write try (done, taken, failed ...); not the read-back
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": tout.text})
    except Exception as e:   # context / prompt / tool bug: never crash the pipeline
        logger.exception("[%s] sms agent crashed: %s", rid, type(e).__name__)
        return _fallback(res, ctx, now_utc, type(e).__name__, rid, notes)
    finally:
        if tok_intent is not None:
            intent_mod.CURRENT.reset(tok_intent)


def _json(v) -> str:
    import json
    try:
        return json.dumps(v if isinstance(v, dict) else {}, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"
