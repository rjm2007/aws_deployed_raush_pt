"""SMS agent plumbing around the AI: inbound handling (called by the webhook) and the per-phone worker run.

handle_inbound(form, rid)   webhook body (Twilio form fields) -> store (idempotent on twilio_sid) -> keywords
                            (STOP/START/HELP, in code) -> sms_threads.touch_inbound -> debounce.schedule.
process_thread(phone)       one debounced run: claim -> gates (opted out / off switch / rate limit / quiet hours /
                            no AI key) -> agent.run_agent -> outbox.send_reply (pipeline owns sending).
                            Emergency texts get the fixed 911 line: at night always (then the rest waits for 08:00),
                            by day when the AI can't answer (rate limit / no key / agent error).
sweep_stuck_sending()       'sending' rows (startup: all from before the start; every 30 s poll: >2 min old)
                            -> failed + needs-staff (never resent).
flag_staff()                needs-staff on the thread AND on a lead (the dashboard reads leads only). No lead on the
                            phone -> a placeholder lead "Unknown texter ***1234" (manual_follow_up, never called).

Logs: rid + masked phone + counts only (texts are PHI).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from app.core import config as cfg
from app.core.logger import logger
from app.db import leads as db_leads
from app.db import sms as db_sms
from app.db import sms_threads
from app.services import twilio_service
from app.sms_agent import debounce, keywords, outbox, quiet_hours
from app.sms_agent.flags import flag_lock, merge_staff_reason
from app.utils.keyed_lock import KeyedLocks
from app.utils.log_safe import mask_phone

LEASE_SECONDS = 120
AGENT_TIMEOUT_SECONDS = 100           # agent caps itself at 45 s; this is the outer safety net (< lease)
STUCK_SENDING_SECONDS = 120
FALLBACK_WINDOW_HOURS = 24

FALLBACK_TEXT = "Thanks for your message, our front desk will follow up shortly."
MMS_TEXT = "Sorry, I can only read text messages. What can I help you with?"
MEDIA_ONLY_TEXT = "[photo]"           # stored message for an MMS with no text (message is NOT NULL)
STOP_TEXT = ("You're unsubscribed from Rausch Physical Therapy texts. No more messages will be sent. "
             "Reply START to resubscribe.")
START_TEXT = "You're resubscribed to Rausch Physical Therapy texts. Reply STOP to opt out. How can I help?"
HELP_TEXT = (f"Rausch Physical Therapy: for help call {cfg.FRONT_DESK_PHONE} (Mon-Fri 7am-7pm). "
             "Msg & data rates may apply. Reply STOP to opt out.")
CANCEL_STAFF_REASON = "texted CANCEL, may mean cancel the visit, call them"
SEND_FAILED_REASON = "a reply failed to send, please text/call them"
STUCK_REASON = "a reply may not have been sent, please check"
PHOTO_REASON = "sent a photo, check SMS tab"
OPTED_OUT_EMERGENCY_REASON = "possible emergency texted from an opted-out phone, no text sent, please call them"
DAY_EMERGENCY_REASON = "possible emergency texted (daytime), Elliot replied, please check on them"
BURST_CHARS = 320                     # a 2-min burst of short texts adding up to <= this is ONE message (no limit)
MAX_MEDIA = 10

_LOCKS = KeyedLocks()                 # long per-phone lock for process_thread (the webhook never takes it)
_LEAD_LOCKS = KeyedLocks()            # short per-phone lock: at most one placeholder lead per phone
_BG: set[asyncio.Task] = set()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat()


def _parse(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def new_rid() -> str:
    return "sms-" + uuid.uuid4().hex[:8]


def _spawn(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    _BG.add(t)
    t.add_done_callback(_BG.discard)
    return t


def _digits10(p) -> str:
    return "".join(ch for ch in str(p or "") if ch.isdigit())[-10:]


# ─── hooks to E2's modules (imported lazily so this file loads without them) ──────────────

def _get_llm():
    try:
        from app.sms_agent import llm
        return llm.get_llm()
    except Exception as e:
        logger.warning("[sms] llm unavailable: %s", type(e).__name__)
        return None


async def _run_agent(phone: str, new_msgs: list[dict], rid: str, llm):
    from app.sms_agent.agent import run_agent
    return await run_agent(phone, new_msgs, rid=rid, llm=llm)


async def _maybe_summarize(phone: str, rid: str) -> None:
    try:
        from app.sms_agent import summary
        await summary.maybe_summarize(phone, rid)
    except Exception as e:
        logger.warning("[%s] sms summary skipped: %s", rid, type(e).__name__)


# ─── shared helpers ──────────────────────────────────────────────────────────

def placeholder_lead_row(phone: str, reason: str, at_iso: str) -> dict:
    """Minimal lead so a needs-staff flag for a texter with no lead reaches the dashboard. Same shape as
    tools.placeholder_row (E-B). queue_status manual_follow_up: scheduler_leads never calls it (pick_leads only
    reads new / in_progress / follow_up / message_sent); the intro scheduler only reads 'new'."""
    return {"full_name": db_leads.PLACEHOLDER_NAME_PREFIX + _digits10(phone)[-4:], "email": "", "phone": phone,
            "source_campaign": "sms_inbound", "queue_status": "manual_follow_up", "lead_outcome": "manual",
            "service_of_interest": "Physical Therapy", "practice_id": cfg.SUPABASE_PRACTICE_ID,
            "notes": "Texted in (SMS agent); front desk follow-up needed.",
            "metadata": {"source": "sms_agent", "placeholder": True,
                         "sms_needs_staff": {"reason": reason, "at": at_iso, "best_time": None}}}


async def ensure_staff_lead(phone: str, reason: str, rid: str) -> tuple[str | None, bool]:
    """(lead_id, created). Existing lead on the phone, else a new placeholder lead (already carrying the flag),
    linked to the phone's messages and the thread. (None, False) on DB error."""
    async with _LEAD_LOCKS.hold(phone):
        rows = await _leads_for(phone)
        if rows:
            return rows[0]["id"], False
        lead = await db_leads.insert_lead(placeholder_lead_row(phone, reason, _iso(_now())), rid=rid)
        if not lead or not lead.get("id"):
            logger.error("[%s] sms placeholder lead insert failed phone=%s", rid, mask_phone(phone))
            return None, False
        await db_sms.link_phone_to_lead(phone, lead["id"])
        await sms_threads.set_lead(phone, lead["id"])
        logger.info("[%s] sms placeholder lead=%s phone=%s", rid, lead["id"], mask_phone(phone))
        return lead["id"], True


async def flag_staff(phone: str, lead_id: str | None, reason: str, rid: str, *,
                     only_if_unflagged: bool = False) -> str | None:
    """Needs-staff flag: sms_threads + leads.metadata.sms_needs_staff (what the dashboard shows).
    No lead -> placeholder lead. The new reason is MERGED into the old one (flags.merge_staff_reason: " | ",
    no duplicates, an emergency reason always stays first), so a later flag never hides an earlier one (R10).
    Skips a write when the merged reason equals the stored one.
    only_if_unflagged: the agent's handoff_to_staff already wrote it -> only make sure some lead on the phone
    carries a flag (keeps the tool's best_time). Returns the flagged lead id (or None).
    S06: the whole read-merge-write runs under flags.flag_lock(phone) (two flags at once both survive)."""
    async with flag_lock(phone):
        return await _flag_staff_locked(phone, lead_id, reason, rid, only_if_unflagged=only_if_unflagged)


async def _flag_staff_locked(phone: str, lead_id: str | None, reason: str, rid: str, *,
                             only_if_unflagged: bool = False) -> str | None:
    reason = str(reason or "needs staff")[:300]
    if not only_if_unflagged:
        th = await sms_threads.get(phone)
        old = th.get("needs_staff_reason") if th and th.get("needs_staff") else None
        merged_th = merge_staff_reason(old, reason)
        if merged_th != old:
            await sms_threads.set_needs_staff(phone, merged_th)
    leads = await _leads_for(phone)
    if only_if_unflagged and any((l.get("metadata") or {}).get("sms_needs_staff") for l in leads):
        return None
    target = None
    if lead_id:
        target = next((l for l in leads if l.get("id") == lead_id), None)
        if target is None:
            target = await db_leads.fetch_lead(lead_id, "id,metadata", rid=rid) or {"id": lead_id}
    elif leads:
        target = leads[0]
    if target is None:
        new_id, created = await ensure_staff_lead(phone, reason, rid)
        if created or not new_id:
            logger.info("[%s] sms needs_staff phone=%s lead=%s", rid, mask_phone(phone), new_id or "-")
            return new_id
        target = await db_leads.fetch_lead(new_id, "id,metadata", rid=rid) or {"id": new_id}
    cur = (target.get("metadata") or {}).get("sms_needs_staff") or {}
    merged = merge_staff_reason(cur.get("reason"), reason)
    if merged != cur.get("reason"):
        await db_leads.update_lead_with_metadata(
            target["id"], {}, {"sms_needs_staff": {"reason": merged, "at": _iso(_now()),
                                                   "best_time": cur.get("best_time")}}, rid=rid)
    logger.info("[%s] sms needs_staff phone=%s lead=%s", rid, mask_phone(phone), target["id"])
    return target["id"]


def _reply_meta(tools: list, notes) -> dict | None:
    """Reply row meta: tool names + tool_notes (ids / pending CONFIRM FIRST) that the next run reads in CONTEXT."""
    meta = {}
    if tools:
        meta["tools"] = tools[:10]
    if isinstance(notes, str) and notes.strip():
        meta["tool_notes"] = notes.strip()
    return meta or None


async def _send(phone: str, text: str, *, lead_id: str | None, intent: str, rid: str, **kw) -> str:
    """outbox.send_reply + a staff flag when Twilio rejects the text (the texter is waiting on us)."""
    status = await outbox.send_reply(phone, text, lead_id=lead_id, intent=intent, rid=rid, **kw)
    if status == "failed":
        await flag_staff(phone, lead_id, SEND_FAILED_REASON, rid)
    return status


async def _set_opted_out(phone: str, rid: str) -> None:
    """Opt-out by the agent (log_outcome DNC): thread + metadata.do_not_text on EVERY lead on the phone."""
    await sms_threads.set_opt_out(phone, True)
    for l in await _leads_for(phone):
        await db_leads.update_lead_with_metadata(l["id"], {}, {"do_not_text": True}, rid=rid)
    logger.info("[%s] sms opted out by agent phone=%s", rid, mask_phone(phone))


async def _leads_for(phone: str) -> list[dict]:
    return await db_leads.find_leads_by_phones(db_sms.phone_variants(phone), limit=10,
                                               columns="id,metadata,updated_at")


async def _lead_id_for(phone: str, thread: dict | None) -> str | None:
    if thread and thread.get("lead_id"):
        return thread["lead_id"]
    rows = await _leads_for(phone)
    return rows[0]["id"] if rows else None


# ─── inbound (webhook) ───────────────────────────────────────────────────────

async def handle_inbound(form: dict, rid: str, now: datetime | None = None) -> str:
    """Everything the webhook does after the signature check. Never raises. Returns an outcome word (tests/logs)."""
    now = now or _now()
    if cfg.TWILIO_ACCOUNT_SID and (form.get("AccountSid") or "") != cfg.TWILIO_ACCOUNT_SID:
        logger.warning("[%s] sms inbound: wrong AccountSid, ignored", rid)
        return "wrong_account"
    if cfg.TWILIO_FROM_NUMBER and _digits10(form.get("To")) != _digits10(cfg.TWILIO_FROM_NUMBER):
        logger.warning("[%s] sms inbound: To is not our number, ignored", rid)
        return "wrong_number"
    phone = twilio_service._format_phone_e164(form.get("From"))
    if not phone:
        logger.warning("[%s] sms inbound: bad From, ignored", rid)
        return "bad_from"
    body = (form.get("Body") or "").strip()
    try:
        num_media = int(form.get("NumMedia") or 0)
    except ValueError:
        num_media = 0
    sid = form.get("MessageSid") or form.get("SmsSid") or None
    if not body and not num_media:
        return "empty"

    leads = await _leads_for(phone)
    lead_id = leads[0]["id"] if leads else None
    thread = await sms_threads.get(phone)
    if thread is not None:
        opted_out = bool(thread.get("opted_out"))
    else:
        opted_out = any((l.get("metadata") or {}).get("do_not_text") for l in leads)
    kw = keywords.classify(body, opted_out) if body else None

    meta = None
    if num_media:
        meta = {"num_media": num_media}
        media = [{"url": form.get(f"MediaUrl{i}"), "type": form.get(f"MediaContentType{i}")}
                 for i in range(min(num_media, MAX_MEDIA)) if form.get(f"MediaUrl{i}")]
        if media:
            meta["media"] = media            # staff can open the photo from the stored row
    row = {"phone_number": phone, "lead_id": lead_id, "appointment_id": None, "practice_id": None,
           "message": body or MEDIA_ONLY_TEXT, "intent": f"keyword_{kw}" if kw else None, "twilio_sid": sid,
           "meta": meta}
    async with sms_threads.meta_lock(phone):
        stored = await db_sms.insert_inbound(row)
        if stored == "duplicate":
            logger.info("[%s] sms inbound duplicate sid phone=%s", rid, mask_phone(phone))
            return "duplicate"
        if kw is None and not opted_out and stored == "new":
            th = await sms_threads.touch_inbound(phone, lead_id, _iso(now), cfg.SMS_DEBOUNCE_SECONDS,
                                                 cfg.SMS_DEBOUNCE_MAX_SECONDS)
            if th and th.get("pending_reply_at"):
                debounce.schedule(phone, th["pending_reply_at"])
            elif th is None:
                logger.warning("[%s] sms inbound stored only (no sms_threads) phone=%s", rid, mask_phone(phone))
    logger.info("[%s] sms inbound phone=%s stored=%s kw=%s media=%s len=%s lead=%s", rid, mask_phone(phone),
                stored, kw or "-", num_media, len(body), lead_id or "-")

    if kw:
        await _handle_keyword(kw, phone, body, leads, opted_out, rid, now)
        return f"keyword_{kw}"
    if opted_out:
        if stored == "new" and cfg.SMS_AGENT_ENABLED and quiet_hours.looks_like_emergency(body):
            # R07: we may not text them (opted out), but staff must know
            await flag_staff(phone, lead_id, OPTED_OUT_EMERGENCY_REASON, rid)
        return "opted_out"
    return "stored" if stored == "new" else stored


async def _handle_keyword(kw: str, phone: str, body: str, leads: list[dict], was_opted_out: bool, rid: str,
                          now: datetime) -> None:
    lead_id = leads[0]["id"] if leads else None
    reply = None
    if kw == "stop":
        await sms_threads.set_opt_out(phone, True)
        if keywords.is_bare_cancel(body):
            lead_id = await flag_staff(phone, lead_id, CANCEL_STAFF_REASON, rid) or lead_id
            leads = await _leads_for(phone)          # may now include the placeholder lead
        for l in leads:
            await db_leads.update_lead_with_metadata(l["id"], {}, {"do_not_text": True}, rid=rid)
        reply = None if was_opted_out else STOP_TEXT
    elif kw == "start":
        if was_opted_out:
            await sms_threads.set_opt_out(phone, False)
            reply = START_TEXT
        # R12: always clear lead-level do_not_text (it can be set while the thread says not opted out, e.g. the
        # agent's DNC log ran but the run died before the thread opt-out). Never opted out -> no reply text.
        for l in leads:
            if was_opted_out or (l.get("metadata") or {}).get("do_not_text"):
                await db_leads.update_lead_with_metadata(l["id"], {}, {"do_not_text": False}, rid=rid)
    elif kw == "help":
        reply = HELP_TEXT
    if reply and cfg.SMS_OWN_KEYWORD_REPLIES and cfg.SMS_AGENT_ENABLED:
        # background: the webhook answers Twilio right away
        _spawn(_send(phone, reply, lead_id=lead_id, intent=outbox.INTENT_AUTO, rid=rid, exempt=True,
                     now_utc=now, meta={"keyword": kw}))


# ─── worker ──────────────────────────────────────────────────────────────────

def _agent_msgs(rows: list[dict]) -> tuple[list[dict], bool]:
    """Rows for the agent (keyword rows left out; photos noted). Returns (msgs, all_media_only)."""
    out, media_only = [], True
    for r in rows:
        if str(r.get("intent") or "").startswith("keyword_"):
            continue
        m = dict(r)
        n = int(((r.get("meta") or {}).get("num_media")) or 0)
        text = (r.get("message") or "").strip()
        if n and text == MEDIA_ONLY_TEXT:
            m["message"] = "[sent a photo]"
        else:
            media_only = False
            if n:
                m["message"] = f"{text} [also sent a photo]"
        out.append(m)
    return out, (media_only and bool(out))


async def _fallback_sent_recently(phone: str, now: datetime) -> bool:
    cutoff = now - timedelta(hours=FALLBACK_WINDOW_HOURS)
    for m in await db_sms.recent_messages(phone, limit=20):
        if m.get("direction") == "outbound" and (m.get("message") or "").strip().startswith(FALLBACK_TEXT):
            ts = _parse(m.get("created_at"))
            if ts and ts >= cutoff:
                return True
    return False


async def _emergency_sent_since(phone: str, since) -> bool:
    """911 line already sent for these texts (night run, then 08:00 run / a 2nd text at night)."""
    cutoff = _parse(since)
    for m in await db_sms.recent_messages(phone, limit=20):
        if m.get("direction") == "outbound" and (m.get("message") or "").strip() == quiet_hours.EMERGENCY_REPLY:
            ts = _parse(m.get("created_at"))
            if cutoff is None or (ts and ts >= cutoff):
                return True
    return False


async def process_thread(phone: str, now: datetime | None = None) -> str:
    """One debounced run for one phone. Never raises. Returns an outcome word (tests/logs)."""
    rid = new_rid()
    try:
        async with _LOCKS.hold(phone):
            return await _process(phone, rid, now)
    except Exception as e:
        logger.error("[%s] sms process_thread failed phone=%s: %s", rid, mask_phone(phone), type(e).__name__)
        return "error"


async def _process(phone: str, rid: str, now_in: datetime | None) -> str:
    now = now_in or _now()
    th = await sms_threads.get(phone)
    if not th:
        return "no_thread"
    due = _parse(th.get("pending_reply_at"))
    if due is None:
        return "not_pending"
    if due > now:
        debounce.schedule(phone, due)
        return "not_due"
    seq = int(th.get("pending_seq") or 0)
    if not await sms_threads.claim(phone, seq, _iso(now + timedelta(seconds=LEASE_SECONDS)), now_iso=_iso(now)):
        return "busy"

    rows = await db_sms.inbound_after(phone, th.get("replied_upto"))
    msgs, media_only = _agent_msgs(rows)
    snapshot = rows[-1]["created_at"] if rows else th.get("replied_upto")
    lead_id = th.get("lead_id") or await _lead_id_for(phone, None)

    async def done(outcome: str, held: str | None = None) -> str:
        await sms_threads.finish(phone, seq, snapshot, clear_pending=True, held_reason=held)
        logger.info("[%s] sms run phone=%s msgs=%s outcome=%s", rid, mask_phone(phone), len(msgs), outcome)
        return outcome

    if not msgs:
        return await done("nothing_new")
    all_text = " ".join(m.get("message") or "" for m in msgs)
    emergency = quiet_hours.looks_like_emergency(all_text)
    if th.get("opted_out") or await outbox.is_opted_out(phone):
        if emergency and cfg.SMS_AGENT_ENABLED:
            await flag_staff(phone, lead_id, OPTED_OUT_EMERGENCY_REASON, rid)      # R07: no text, staff knows
        return await done("opted_out")
    if not cfg.SMS_AGENT_ENABLED:
        return await done("disabled", "disabled")
    quiet = quiet_hours.in_quiet_hours(now)
    # S04: replies to texts that came in at night (held to 08:00) end with "If this is an emergency, call 911."
    night = quiet_hours.any_at_night([m.get("created_at") for m in msgs], now)

    def night_line(text: str) -> str:
        return quiet_hours.with_night_911(text) if night else text
    if any((m.get("meta") or {}).get("media") for m in rows):
        await flag_staff(phone, lead_id, PHOTO_REASON, rid)                           # R11: someone looks at it

    async def emergency_line() -> bool:
        """Send the fixed 911 line (exempt) + staff flag once for these texts. True = it went (now or before)."""
        if not emergency:
            return False
        if await _emergency_sent_since(phone, msgs[0].get("created_at")):
            return True
        await flag_staff(phone, lead_id, "possible emergency texted" + (" at night" if quiet else "")
                         + ", 911 line sent", rid)
        await _send(phone, quiet_hours.EMERGENCY_REPLY, lead_id=lead_id, intent=outbox.INTENT_AUTO, rid=rid,
                    exempt=True, now_utc=now)
        return True

    n2 = await db_sms.count_inbound_since(phone, _iso(now - timedelta(minutes=2)))
    nday = await db_sms.count_inbound_since(phone, _iso(now - timedelta(hours=24)))
    burst_chars = sum(len((m.get("message") or "").strip()) for m in msgs)
    if nday > cfg.SMS_RATE_MAX_PER_DAY or (n2 > cfg.SMS_RATE_MAX_PER_2MIN and burst_chars > BURST_CHARS):
        await emergency_line()
        if not (th.get("needs_staff") and "too many texts" in (th.get("needs_staff_reason") or "")):
            await flag_staff(phone, lead_id, f"too many texts ({n2} in 2 min, {nday} in 24h), AI paused", rid)
        return await done("rate_limited", "rate_limited")

    if quiet:
        # night: 911 line now if it looks like an emergency; everything else is answered at 08:00 (kept pending)
        sent_911 = await emergency_line()
        until = quiet_hours.next_release_utc(now)
        await sms_threads.defer(phone, _iso(until), "quiet_hours")
        debounce.schedule(phone, until)
        logger.info("[%s] sms run phone=%s deferred to %s (quiet hours) emergency=%s", rid, mask_phone(phone),
                    _iso(until), sent_911)
        return "emergency" if sent_911 else "deferred"

    if media_only:
        await _send(phone, night_line(MMS_TEXT), lead_id=lead_id, intent=outbox.INTENT_AUTO, rid=rid, now_utc=now,
                    before_send=lambda: sms_threads.finish(phone, seq, snapshot, clear_pending=True))
        return await done("mms")

    llm = _get_llm()
    if llm is None:
        await emergency_line()
        if not (th.get("needs_staff") and "AI off" in (th.get("needs_staff_reason") or "").split(" | ")):
            await flag_staff(phone, lead_id, "AI off", rid)
        return await done("no_key", "no_key")

    # ── agent run (record switch covers the booking code's own confirmation texts too) ──
    token = twilio_service.SMS_RECORD_CTX.set(True) if outbox.record_mode() else None
    result, failed = None, None
    try:
        result = await asyncio.wait_for(_run_agent(phone, msgs, rid, llm), timeout=AGENT_TIMEOUT_SECONDS)
    except Exception as e:
        failed = type(e).__name__
    finally:
        if token is not None:
            twilio_service.SMS_RECORD_CTX.reset(token)

    th2 = await sms_threads.get(phone) or th
    lead_id = th2.get("lead_id") or lead_id or await _lead_id_for(phone, None)

    if failed or result is None:
        logger.error("[%s] sms agent failed phone=%s: %s", rid, mask_phone(phone), failed)
        sent_911 = await emergency_line()
        await flag_staff(phone, lead_id, "AI error, please reply to this text", rid)
        if sent_911:
            return await done("emergency")
        if await _fallback_sent_recently(phone, now):
            return await done("fallback_suppressed")
        await _send(phone, night_line(FALLBACK_TEXT), lead_id=lead_id, intent=outbox.INTENT_AUTO, rid=rid, now_utc=now,
                    before_send=lambda: sms_threads.finish(phone, seq, snapshot, clear_pending=True))
        return await done("fallback")

    side_effects = bool(getattr(result, "side_effects", False))
    tools = list(getattr(result, "tools", []) or [])
    needs = getattr(result, "needs_staff", None)
    opt_out = bool(getattr(result, "opt_out", False))
    if needs:
        # handoff_to_staff wrote its own flag (with best_time): only make sure a lead carries one
        await flag_staff(phone, lead_id, str(needs)[:300], rid, only_if_unflagged="handoff_to_staff" in tools)
    if emergency:
        # R06: by day the agent itself answers with the 911 line (no second 911 text here) -> staff must know
        await flag_staff(phone, lead_id, DAY_EMERGENCY_REASON, rid)

    newer = await db_sms.inbound_after(phone, snapshot) if snapshot else []
    newer = [m for m in newer if not str(m.get("intent") or "").startswith("keyword_")]
    if newer and not side_effects and not opt_out:
        # one reply should cover everything: drop this draft, leave the newer texts pending
        await sms_threads.finish(phone, seq, None, clear_pending=False)
        debounce.schedule(phone, now)
        logger.info("[%s] sms run phone=%s draft discarded (newer text) tools=%s", rid, mask_phone(phone), len(tools))
        return "discarded"

    reply = (getattr(result, "reply", None) or "").strip()
    if getattr(result, "no_reply", False) or not reply:
        out = await done("no_reply")
    elif await outbox.is_opted_out(phone, check_leads=not opt_out):
        # STOP (or another opt-out) arrived while the agent was writing: the draft is never sent
        out = await done("opted_out")
    else:
        await _send(phone, night_line(reply), lead_id=lead_id, intent=outbox.INTENT_ELLIOT, rid=rid, now_utc=now,
                    before_send=lambda: sms_threads.finish(phone, seq, snapshot, clear_pending=True),
                    meta=_reply_meta(tools, getattr(result, "tool_notes", None)), opt_out_ack=opt_out)
        out = await done("replied")
    if opt_out:
        await _set_opted_out(phone, rid)      # AFTER the short ack, so the ack is not blocked
    elif newer:
        debounce.schedule(phone, now)     # a write happened: the next run answers the newer texts
    _spawn(_maybe_summarize(phone, rid))
    return out


async def sweep_stuck_sending(now: datetime | None = None, *, min_age_s: float = 0) -> int:
    """Outbound rows stuck in 'sending' (crash between DB write and Twilio) -> failed + ONE needs-staff flag per
    phone. Never resent (at-most-once). Startup: min_age_s=0 with now = process start (nothing is in flight yet).
    Every debounce poll (30 s): min_age_s=STUCK_SENDING_SECONDS (a live send finishes in <=20 s). Returns the count."""
    now = now or _now()
    rows = await db_sms.stale_sending(_iso(now - timedelta(seconds=min_age_s)))
    phones: dict[str, str | None] = {}
    for r in rows:
        await db_sms.set_status(r["id"], "failed")
        phone = r.get("phone_number")
        if phone and (phone not in phones or not phones[phone]):
            phones[phone] = r.get("lead_id")
    for phone, lead_id in phones.items():
        await flag_staff(phone, lead_id, STUCK_REASON, "sms-sweep")
    if rows:
        logger.warning("[sms-sweep] %s stuck 'sending' texts marked failed", len(rows))
    return len(rows)


async def _periodic_sweep() -> None:
    await sweep_stuck_sending(min_age_s=STUCK_SENDING_SECONDS)


async def run_worker() -> None:
    """Lifespan task: startup sweep, then the debounce loop (process_thread per due phone; the stuck-'sending'
    sweep runs again on every 30 s DB merge)."""
    started = _now()
    try:
        await sweep_stuck_sending(started)
    except Exception as e:
        logger.warning("[sms] stuck-sending sweep failed: %s", type(e).__name__)
    d = debounce.get()
    d.process = process_thread
    d.on_poll = _periodic_sweep
    await d.loop()
