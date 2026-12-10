"""The ONE place the SMS agent sends a text.

At-most-once: the outbound row is written as 'sending' (and the optional before_send callback, e.g. the
thread update, runs) BEFORE Twilio is called. A crash after that leaves a 'sending' row; the startup sweep
(pipeline.sweep_stuck_sending) marks it failed + needs-staff and never resends it.

Opt-out gate: a non-exempt text re-reads sms_threads.opted_out and every lead's metadata.do_not_text for this phone
right before the 'sending' insert (a STOP that arrived while the agent was writing). Opted out -> row stored as
'skipped' (meta skip=opted_out), Twilio never called. Exempt texts (STOP/START/HELP confirmations, 911 line) skip it.

Result: "sent" | "recorded" (SMS_SEND_MODE=record, no HTTP) | "failed" | "skipped" (quiet hours / test phone /
opted out).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Awaitable, Callable

from app.core import config as cfg
from app.core.logger import logger
from app.db import leads as db_leads
from app.db import sms as db_sms
from app.db import sms_threads
from app.services import twilio_service
from app.sms_agent import quiet_hours
from app.utils.log_safe import mask_phone

INTENT_ELLIOT = "elliot"        # agent replies
INTENT_AUTO = "elliot_auto"     # fixed replies: keywords, MMS, fallback, 911 line

SMS_MAX_CHARS = 1000


def record_mode() -> bool:
    return (cfg.SMS_SEND_MODE or "record").strip().lower() != "live"


async def is_opted_out(phone: str, *, check_leads: bool = True) -> bool:
    """Fresh read: thread opted_out, or (check_leads) any lead on this phone with metadata.do_not_text."""
    th = await sms_threads.get(phone)
    if th and th.get("opted_out"):
        return True
    if not check_leads:
        return False
    rows = await db_leads.find_leads_by_phones(db_sms.phone_variants(phone), limit=10, columns="id,metadata")
    return any((r.get("metadata") or {}).get("do_not_text") for r in rows or [])


async def send_reply(phone: str, text: str, *, lead_id: str | None, intent: str, rid: str,
                     exempt: bool = False, now_utc: datetime | None = None,
                     before_send: Callable[[], Awaitable] | None = None, meta: dict | None = None,
                     opt_out_ack: bool = False) -> str:
    """Store + send one text. exempt=True skips the quiet-hours and opt-out checks (STOP confirmations, 911 line).
    opt_out_ack=True: this is the agent's short ack to "stop texting me" (its own log_outcome already set the lead's
    do_not_text) -> only the thread opt-out is checked (a STOP keyword mid-run already got its own confirmation)."""
    text = (text or "").strip()[:SMS_MAX_CHARS]
    if not text or not phone:
        return "skipped"
    now_utc = now_utc or datetime.now(timezone.utc)
    rec = record_mode()
    skip_reason = None
    if not exempt and quiet_hours.in_quiet_hours(now_utc):
        skip_reason = "quiet_hours"
    elif not exempt and await is_opted_out(phone, check_leads=not opt_out_ack):
        skip_reason = "opted_out"
    elif not rec and phone.startswith(cfg.TEST_PHONE_PREFIXES):
        skip_reason = "test_phone"

    row = {"phone_number": phone, "lead_id": lead_id, "appointment_id": None, "practice_id": None,
           "message": text, "intent": intent, "twilio_sid": None,
           "status": "skipped" if skip_reason else "sending",
           "meta": {"rid": rid, **({"skip": skip_reason} if skip_reason else {}), **(meta or {})}}
    saved = await db_sms.insert_outbound(row)
    if skip_reason:
        logger.info("[%s] sms outbox skipped phone=%s reason=%s", rid, mask_phone(phone), skip_reason)
        return "skipped"
    if before_send is not None:
        try:
            await before_send()
        except Exception as e:   # never block the reply on a bookkeeping error
            logger.warning("[%s] sms outbox before_send failed: %s", rid, type(e).__name__)

    token = twilio_service.SMS_RECORD_CTX.set(True) if rec else None
    try:
        ok, sid, err = await twilio_service.twilio_send_sms(phone, text)
    except Exception as e:
        ok, sid, err = False, None, f"exception {type(e).__name__}"
    finally:
        if token is not None:
            twilio_service.SMS_RECORD_CTX.reset(token)
    status = ("recorded" if rec else "sent") if ok else "failed"
    if saved and saved.get("id"):
        await db_sms.set_status(saved["id"], status, sid)
    elif not saved:
        logger.warning("[%s] sms outbox: outbound row not stored (DB error) phone=%s", rid, mask_phone(phone))
    if ok:
        logger.info("[%s] sms outbox %s phone=%s intent=%s len=%s", rid, status, mask_phone(phone), intent, len(text))
    else:
        logger.error("[%s] sms outbox failed phone=%s: %s", rid, mask_phone(phone), err)
    return status
