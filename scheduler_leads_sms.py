# ─────────────────────────────────────────────────────────────────────────────
# Rausch PT — New Lead Intro SMS Scheduler (Docker service)
#
# PURPOSE
# - Poll Supabase for new leads
# - Send a one-time intro SMS ("Hi <name>...") for testing / warm outreach
# - Does NOT affect the outbound calling scheduler (scheduler_leads.py)
#
# RUN (Docker):
#   Add a compose service (see docker-compose.yml) or run in the container:
#     python scheduler_leads_sms.py
#
# DEDUPE
# - Uses notification_log (lead_id + notification_type='sms_lead_intro' + channel='sms' + status='sent')
#   to avoid sending the same intro SMS multiple times across restarts.
#
# ENV
# - SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_API_KEY); DB_BACKEND=pg uses DATABASE_URL
# - TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER
# - Optional: LEADS_SMS_POLL_SECONDS (default 30; clamped 5–300). Keep it below LEADS_NEW_LEAD_SMS_GRACE_SECONDS
#   (scheduler_leads waits that long for the intro text before calling a new lead anyway).
# - Optional: LEADS_SMS_BATCH_SIZE (default 25)
# - Optional: LEADS_SMS_DRY_RUN=1 (log only, no Twilio send, no notification_log insert)
# - Optional: LEADS_SMS_SKIP_IF_TEXTED_DAYS (default 30; 0 = off). A new lead whose phone already texted us
#   (inbound, SMS agent) in that window gets NO intro; it moves to message_sent + sms_sent_at=now instead.
#   DB error / old app.db without sms.recent_inbound_phones -> intro sent as before.
# - Opted out (lead metadata.do_not_text, or the phone's sms_threads.opted_out after STOP): NO intro; the lead
#   moves to message_sent + sms_sent_at=now like above (STOP stops texts only, the caller still calls later).
# ─────────────────────────────────────────────────────────────────────────────

import asyncio
import base64
import os
import re
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()

from app.core.http import get_client  # noqa: E402
from app.core.logger import mask_phone, scrub, setup_file_logger  # noqa: E402
from app.db import backend_name, check_server_key  # noqa: E402
from app.db import leads as db_leads  # noqa: E402
from app.db import notifications as db_notifications  # noqa: E402
from app.db import sms as db_sms  # noqa: E402
from app.db import sms_threads as db_sms_threads  # noqa: E402

TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_FROM_NUMBER = os.getenv("TWILIO_FROM_NUMBER")


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


POLL_SECONDS = max(5, min(300, _int_env("LEADS_SMS_POLL_SECONDS", 30)))
# Same env + default as scheduler_leads.py: how long a new lead is left alone for the intro text.
NEW_LEAD_SMS_GRACE_SECONDS = _int_env("LEADS_NEW_LEAD_SMS_GRACE_SECONDS", 60)
BATCH_SIZE = max(1, min(200, _int_env("LEADS_SMS_BATCH_SIZE", 25)))
DRY_RUN = (os.getenv("LEADS_SMS_DRY_RUN") or "").strip().lower() in ("1", "true", "yes")
SKIP_IF_TEXTED_DAYS = max(0, _int_env("LEADS_SMS_SKIP_IF_TEXTED_DAYS", 30))

NOTIFICATION_TYPE = "sms_lead_intro"

logger = setup_file_logger("scheduler_leads_sms", "scheduler_leads_sms.log", stream=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_phone_e164(phone: str | None) -> str | None:
    if not phone:
        return None
    cleaned = re.sub(r"[^\d+]", "", str(phone).strip())
    digits_only = cleaned.replace("+", "")
    if len(digits_only) < 10 or len(digits_only) > 15:
        return None
    if cleaned.startswith("+"):
        if len(digits_only) < 11:
            return None
        return cleaned
    if len(digits_only) == 10:
        return "+1" + digits_only
    if len(digits_only) == 11 and digits_only.startswith("1"):
        return "+" + digits_only
    return "+" + digits_only


def _first_name(full_name: str | None) -> str:
    if not full_name or not str(full_name).strip():
        return "there"
    return str(full_name).strip().split()[0]


def build_intro_sms(lead: dict) -> str:
    first = _first_name(lead.get("full_name"))
    service = (lead.get("service_of_interest") or "physical therapy").strip()
    location = (lead.get("preferred_location") or "").strip()

    msg = f"Hi {first}, this is Rausch Physical Therapy & Wellness."
    msg += f" We noticed you were interested in {service}"
    if location:
        msg += f" at our {location} location"
    msg += ". I can help you set up an appointment via text — what date would you like to come in?"
    return msg.strip()


async def twilio_send_sms(to_phone: str, body: str) -> tuple[bool, str | None, str | None]:
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN or not TWILIO_FROM_NUMBER:
        return False, None, "Twilio not configured"

    to_e164 = _format_phone_e164(to_phone)
    if not to_e164:
        return False, None, f"Invalid destination phone: {mask_phone(to_phone)}"

    from_e164 = _format_phone_e164(TWILIO_FROM_NUMBER) or TWILIO_FROM_NUMBER
    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
    auth = base64.b64encode(f"{TWILIO_ACCOUNT_SID}:{TWILIO_AUTH_TOKEN}".encode("utf-8")).decode("utf-8")
    headers = {"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"}
    data = {"To": to_e164, "From": from_e164, "Body": body}

    try:
        r = await get_client("twilio").post(url, headers=headers, data=data, timeout=20.0)
        if r.status_code in (200, 201):
            sid = (r.json() or {}).get("sid")
            return True, sid, None
        return False, None, f"Twilio status={r.status_code} body={scrub((r.text or '')[:200])}"
    except Exception as e:
        return False, None, f"Twilio exception: {type(e).__name__}"


async def send_intro_for_lead(lead: dict, already_sent: set[str] | None = None) -> None:
    """already_sent: lead IDs with a sent intro (one batched query per poll). None = check this lead alone."""
    lead_id = lead.get("id")
    phone = lead.get("phone") or ""
    if not lead_id or not phone or do_not_text(lead):
        return

    phone_e164 = _format_phone_e164(phone)
    if not phone_e164:
        return

    if already_sent is None:
        already_sent = await db_notifications.lead_ids_already_sent([lead_id], NOTIFICATION_TYPE)
        if already_sent is None:
            return   # can't check -> don't risk a duplicate text
    if str(lead_id) in already_sent:
        return

    body = build_intro_sms(lead)
    logger.info("lead_intro candidate lead_id=%s phone=%s dry_run=%s", lead_id, mask_phone(phone_e164), DRY_RUN)

    if DRY_RUN:
        logger.info("DRY_RUN sms lead_id=%s body_len=%s", lead_id, len(body))
        return

    ok, sid, err = await twilio_send_sms(phone_e164, body)
    await db_notifications.insert(
        {
            "lead_id": lead_id,
            "appointment_id": None,
            "notification_type": NOTIFICATION_TYPE,
            "channel": "sms",
            "status": "sent" if ok else "failed",
            "vapi_call_id": None,
            "payload": {"to": phone, "twilio_sid": sid, "error": err},
            "sent_at": now_iso() if ok else None,
        }
    )
    logger.info("lead_intro sms ok=%s sid=%s err=%s lead_id=%s", ok, sid, err, lead_id)

    # Save what we sent into the SMS conversation table (future multi-turn context).
    if ok:
        await db_sms.insert_message(
            {
                "phone_number": phone_e164,
                "lead_id": lead_id,
                "appointment_id": None,
                "practice_id": None,
                "role": "assistant",
                "message": body,
                "direction": "outbound",
                "intent": None,
                "twilio_sid": sid,
            }
        )
        # Move lead to message_sent so the call scheduler knows to call after the delay.
        await db_leads.update_lead(
            lead_id,
            {
                "queue_status": "message_sent",
                "sms_sent_at": now_iso(),
                "updated_at": now_iso(),
            },
            rid="intro",
        )
        logger.info("lead_intro moved to message_sent lead_id=%s", lead_id)
    else:
        # Try only once: move the lead out of `new` so it won't be retried on the next poll.
        await db_leads.update_lead(
            lead_id,
            {
                "queue_status": "manual_follow_up",
                "notes": f"[sms_lead_intro_failed] {err}",
                "updated_at": now_iso(),
            },
            rid="intro",
        )


async def phones_that_texted(leads: list[dict]) -> set[str]:
    """E.164 phones among `leads` that sent us an inbound text in the last SKIP_IF_TEXTED_DAYS.
    Empty set on any problem (missing function, None = DB error, exception) -> old behavior."""
    if SKIP_IF_TEXTED_DAYS <= 0:
        return set()
    fn = getattr(db_sms, "recent_inbound_phones", None)
    if fn is None:
        return set()
    phones = sorted({p for p in (_format_phone_e164(l.get("phone")) for l in leads) if p})
    if not phones:
        return set()
    since = (datetime.now(timezone.utc) - timedelta(days=SKIP_IF_TEXTED_DAYS)).isoformat()
    try:
        recent = await fn(phones, since)
    except Exception as e:
        logger.warning("texted-phone check failed (%s) -> intros as before", type(e).__name__)
        return set()
    return {p for p in (_format_phone_e164(str(x)) for x in (recent or ())) if p}


async def phones_opted_out(leads: list[dict]) -> set[str]:
    """E.164 phones among `leads` whose sms_threads row is opted out (STOP). Empty set on any problem
    (no table before migration 011 -> get() returns None)."""
    out: set[str] = set()
    for p in sorted({p for p in (_format_phone_e164(l.get("phone")) for l in leads) if p}):
        try:
            th = await db_sms_threads.get(p)
        except Exception:
            th = None
        if th and th.get("opted_out"):
            out.add(p)
    return out


def do_not_text(lead: dict) -> bool:
    return bool((lead.get("metadata") or {}).get("do_not_text"))


async def skip_intro_for_texter(lead: dict, why: str = "phone already texted us") -> None:
    """Phone is already texting with the SMS agent: no intro. Same next state as a sent intro
    (message_sent + sms_sent_at=now) so the caller waits the normal delay; no notification_log row."""
    lead_id = lead.get("id")
    if not lead_id:
        return
    logger.info("lead_intro skipped (%s) lead_id=%s phone=%s dry_run=%s",
                why, lead_id, mask_phone(lead.get("phone")), DRY_RUN)
    if DRY_RUN:
        return
    await db_leads.update_lead(
        lead_id,
        {"queue_status": "message_sent", "sms_sent_at": now_iso(), "updated_at": now_iso()},
        rid="intro",
    )


async def poll_once() -> None:
    """1 query for new leads + 1 batched dedupe query (was 1 + one per lead)."""
    leads = await db_leads.fetch_new_leads(BATCH_SIZE)
    if not leads:
        return
    already = await db_notifications.lead_ids_already_sent([l.get("id") for l in leads], NOTIFICATION_TYPE)
    if already is None:
        return   # dedupe unknown -> try again next poll instead of risking duplicate texts
    todo = [l for l in leads if str(l.get("id")) not in already]
    texted = await phones_that_texted(todo)
    opted = await phones_opted_out(todo)
    jobs = []
    for l in leads:
        fresh = str(l.get("id")) not in already
        if fresh and (do_not_text(l) or _format_phone_e164(l.get("phone")) in opted):
            jobs.append(skip_intro_for_texter(l, "opted out of texts"))
        elif texted and fresh and _format_phone_e164(l.get("phone")) in texted:
            jobs.append(skip_intro_for_texter(l))
        else:
            jobs.append(send_intro_for_lead(l, already))
    await asyncio.gather(*jobs)


async def main() -> None:
    check_server_key(logger)   # ERROR log if SUPABASE_SERVICE_ROLE_KEY is unset (bug 1)
    missing = []
    for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER"):
        if not os.getenv(k):
            missing.append(k)
    if backend_name() == "pg":
        if not os.getenv("DATABASE_URL"):
            missing.append("DATABASE_URL")
    elif not (os.getenv("SUPABASE_URL") and (os.getenv("SUPABASE_API_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY"))):
        missing.append("SUPABASE_URL/SUPABASE key")
    if missing:
        logger.error("STARTUP ERROR missing env vars: %s", missing)
        return

    if POLL_SECONDS >= NEW_LEAD_SMS_GRACE_SECONDS:
        logger.warning("LEADS_SMS_POLL_SECONDS=%s >= LEADS_NEW_LEAD_SMS_GRACE_SECONDS=%s — new leads may be called "
                       "before their intro text is sent", POLL_SECONDS, NEW_LEAD_SMS_GRACE_SECONDS)
    logger.info(
        "[scheduler_leads_sms] starting poll_seconds=%s batch=%s dry_run=%s",
        POLL_SECONDS,
        BATCH_SIZE,
        DRY_RUN,
    )

    while True:
        try:
            await poll_once()
        except Exception as e:
            logger.exception("poll loop exception: %s", e)
        await asyncio.sleep(POLL_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())

