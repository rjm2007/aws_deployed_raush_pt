# ─────────────────────────────────────────────────────────────────────────────
# Rausch PT — New Lead Outbound Caller Scheduler (Docker service)
#
# Runs forever as its own container.
# - Pulls leads from Supabase queues
# - Only places calls during clinic office hours in America/Los_Angeles (configurable)
# - Claims (marks in_progress) before calling to avoid double-calls — the claim is conditional on the
#   queue_status we read, so two runs can never both call the same lead
# - Triggers Vapi outbound calls; a call that fails to START goes to manual_follow_up
#   (note "[call_start_failed] <reason>") and is never re-queued
# - The 4 candidate-group queries run in parallel (app/db/leads.fetch_call_candidates), same filters as before
# - Writes logs to /code/logs/scheduler_leads.log
#
# TEMP client / demo — near-instant outbound after a lead is inserted:
#   LEADS_TEST_POLL_SECONDS=20
#   (poll every N seconds; ignores LA office-hours gate while set; remove both for production.)
# ─────────────────────────────────────────────────────────────────────────────

import asyncio
import os
import re
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from zoneinfo import ZoneInfo

load_dotenv()

from app.core.http import get_client  # noqa: E402
from app.core.logger import mask_phone, scrub, setup_file_logger  # noqa: E402
from app.db import backend_name, check_server_key  # noqa: E402
from app.db import leads as db_leads  # noqa: E402
from app.db import sms as db_sms  # noqa: E402
from app.utils.names import clean_person_name  # noqa: E402

LA_TZ = ZoneInfo("America/Los_Angeles")

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_API_KEY = os.getenv("SUPABASE_API_KEY")
VAPI_API_KEY = os.getenv("VAPI_API_KEY")
VAPI_OUTBOUND_LEAD_ASSISTANT_ID = os.getenv("VAPI_OUTBOUND_LEAD_ASSISTANT_ID") or os.getenv("VAPI_LEAD_ASSISTANT_ID")
VAPI_PHONE_NUMBER_ID = os.getenv("VAPI_PHONE_NUMBER_ID")

# How often to try calling new leads (production)
LEADS_CRON_MINUTES = os.getenv("LEADS_CRON_MINUTES", "0,20,40")  # default: ~every 20 min at :00,:20,:40

# TEMP: set e.g. 20 to poll every 20s instead of cron (unset = normal cron)
_raw_test_poll = os.getenv("LEADS_TEST_POLL_SECONDS", "").strip()
if _raw_test_poll:
    try:
        LEADS_TEST_POLL_SECONDS = max(10, min(300, int(_raw_test_poll)))
    except ValueError:
        LEADS_TEST_POLL_SECONDS = None
else:
    LEADS_TEST_POLL_SECONDS = None

# Limits to stay under Vapi concurrency (global limit ~= 10)
MAX_CALLS_PER_RUN = int(os.getenv("LEADS_MAX_CALLS_PER_RUN", "4"))

# Retry protection: only retry in_progress leads if they haven't been touched recently
MIN_RETRY_AGE_MINUTES = int(os.getenv("LEADS_MIN_RETRY_AGE_MINUTES", "30"))

# Batch fetch sizes (we still hard-cap actual calls per run)
BATCH_SIZE = int(os.getenv("LEADS_BATCH_SIZE", "20"))

# Same idea as reminder scheduler: no outbound dials outside LA office window
LEADS_OFFICE_START_HOUR = int(os.getenv("LEADS_OFFICE_START_HOUR", "8"))  # inclusive
LEADS_OFFICE_END_HOUR = int(os.getenv("LEADS_OFFICE_END_HOUR", "17"))  # exclusive

# How many minutes after the intro SMS to trigger the outbound call (default 10)
SMS_TO_CALL_DELAY_MINUTES = int(os.getenv("LEADS_SMS_TO_CALL_DELAY_MINUTES", "10"))

# Leave brand-new leads alone this long so scheduler_leads_sms can send the intro text first
# (it moves them to message_sent). After this, a still-"new" lead is called anyway (SMS off/failed).
NEW_LEAD_SMS_GRACE_SECONDS = int(os.getenv("LEADS_NEW_LEAD_SMS_GRACE_SECONDS", "60"))


# SMS agent: a lead who texted us in the last N minutes is NOT called this round (texting with Elliot).
# Calls resume once they go quiet. 0 = off. DB error / old app.db without the function = old behavior.
try:
    SMS_PAUSE_CALL_MINUTES = max(0, int(os.getenv("SMS_PAUSE_CALL_MINUTES", "30")))
except ValueError:
    SMS_PAUSE_CALL_MINUTES = 30


logger = setup_file_logger("scheduler_leads", "scheduler_leads.log", stream=True)


def db_env_ok() -> bool:
    if backend_name() == "pg":
        return bool(os.getenv("DATABASE_URL"))
    return bool(SUPABASE_URL and (SUPABASE_API_KEY or os.getenv("SUPABASE_SERVICE_ROLE_KEY")))


VAPI_HEADERS = {"Authorization": f"Bearer {VAPI_API_KEY}", "Content-Type": "application/json"}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().isoformat()


def in_leads_office_hours(dt_local: datetime) -> bool:
    h = dt_local.hour
    return LEADS_OFFICE_START_HOUR <= h < LEADS_OFFICE_END_HOUR


def format_phone(phone: str) -> str | None:
    """
    Normalize to E.164. Handles inputs like '+1 (949) 123-4567' -> '+19491234567'
    """
    if not phone:
        return None
    cleaned = re.sub(r"[^\d+]", "", str(phone).strip())
    digits_only = cleaned.replace("+", "")
    if len(digits_only) < 10 or len(digits_only) > 15:
        return None

    if cleaned.startswith("+"):
        # must be international length (US is 11 digits including country code 1)
        if len(digits_only) < 11:
            return None
        return cleaned

    # No leading '+': assume US if 10 digits
    if len(digits_only) == 10:
        return "+1" + digits_only
    if len(digits_only) == 11 and digits_only.startswith("1"):
        return "+" + digits_only
    return "+" + digits_only


async def trigger_vapi_call(assistant_id: str, phone: str, variable_values: dict) -> tuple[dict | None, str | None]:
    """Start one Vapi outbound call. Returns (call_obj, None) or (None, short log-safe reason)."""
    e164 = format_phone(phone)
    if not e164:
        logger.info("trigger_vapi_call SKIP invalid phone=%s", mask_phone(phone))
        return None, "invalid phone"

    payload = {
        "assistantId": assistant_id,
        "phoneNumberId": VAPI_PHONE_NUMBER_ID,
        "customer": {"number": e164},
        "assistantOverrides": {"variableValues": variable_values},
    }

    try:
        r = await get_client("vapi").post("https://api.vapi.ai/call/phone", headers=VAPI_HEADERS, json=payload,
                                          timeout=15.0)
        if r.status_code == 201:
            call_obj = r.json()
            logger.info("trigger_vapi_call SUCCESS vapi_call_id=%s phone=%s", call_obj.get("id"), mask_phone(e164))
            return call_obj, None
        reason = f"vapi status={r.status_code} {scrub((r.text or '')[:200])}"
        logger.warning("trigger_vapi_call FAILED status=%s phone=%s len=%s", r.status_code, mask_phone(e164),
                       len(r.text or ""))
        return None, reason
    except Exception as e:
        logger.warning("trigger_vapi_call exception phone=%s: %s", mask_phone(e164), type(e).__name__)
        return None, f"exception {type(e).__name__}"


def _ts(raw) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
    except Exception:
        return None


def pick_leads(groups: dict[str, list[dict]], now: datetime) -> list[dict]:
    """Same eligibility + order as before: new (after SMS grace), stale in_progress, due follow_up,
    message_sent after the SMS-to-call delay."""
    leads: list[dict] = []
    new_cutoff = now - timedelta(seconds=NEW_LEAD_SMS_GRACE_SECONDS)
    for l in groups.get("new") or []:
        created = _ts(l.get("created_at"))
        if created is None or created <= new_cutoff:
            leads.append(l)
    cutoff = now - timedelta(minutes=MIN_RETRY_AGE_MINUTES)
    for l in groups.get("in_progress") or []:
        updated = _ts(l.get("updated_at"))
        if updated is None or updated <= cutoff:
            leads.append(l)
    leads.extend(groups.get("follow_up") or [])
    sms_cutoff = now - timedelta(minutes=SMS_TO_CALL_DELAY_MINUTES)
    for l in groups.get("message_sent") or []:
        sms_ts = _ts(l.get("sms_sent_at") or l.get("updated_at"))
        if sms_ts is None or sms_ts <= sms_cutoff:
            leads.append(l)
    return leads


async def drop_recent_texters(leads: list[dict], now: datetime) -> list[dict]:
    """Remove leads whose phone sent an inbound text within SMS_PAUSE_CALL_MINUTES (one batched query).
    Never fails the run: missing db_sms.recent_inbound_phones, None (DB error) or any exception -> leads unchanged."""
    if not leads or SMS_PAUSE_CALL_MINUTES <= 0:
        return leads
    fn = getattr(db_sms, "recent_inbound_phones", None)
    if fn is None:
        return leads
    phones = sorted({p for p in (format_phone(l.get("phone") or "") for l in leads) if p})
    if not phones:
        return leads
    since = (now - timedelta(minutes=SMS_PAUSE_CALL_MINUTES)).isoformat()
    try:
        recent = await fn(phones, since)
    except Exception as e:
        logger.warning("sms pause check failed (%s) -> calling as before", type(e).__name__)
        return leads
    if not recent:
        return leads
    texted = {format_phone(str(p)) for p in recent} - {None}
    kept: list[dict] = []
    for l in leads:
        if format_phone(l.get("phone") or "") in texted:
            logger.info("lead_id=%s call paused (inbound text in last %smin) phone=%s",
                        l.get("id"), SMS_PAUSE_CALL_MINUTES, mask_phone(l.get("phone")))
        else:
            kept.append(l)
    return kept


def _append_note(existing: str | None, note: str) -> str:
    return f"{existing}\n{note}" if (existing or "").strip() else note


async def job_call_new_leads():
    if not (db_env_ok() and VAPI_API_KEY and VAPI_OUTBOUND_LEAD_ASSISTANT_ID and VAPI_PHONE_NUMBER_ID):
        logger.error("Missing required env vars for scheduler_leads; skipping run.")
        return

    now_la = datetime.now(LA_TZ)
    # Production: respect LA office window. TEMP demo: LEADS_TEST_POLL_SECONDS skips this so clients can test anytime.
    if LEADS_TEST_POLL_SECONDS is None:
        if not in_leads_office_hours(now_la):
            logger.info(
                "job_call_new_leads skip (outside office hours %02d-%02d LA)",
                LEADS_OFFICE_START_HOUR,
                LEADS_OFFICE_END_HOUR,
            )
            return
    else:
        logger.info(
            "TEST MODE job_call_new_leads (LEADS_TEST_POLL_SECONDS=%ss) — office hours check skipped for demo",
            LEADS_TEST_POLL_SECONDS,
        )

    logger.info("── job_call_new_leads START ──")

    groups = await db_leads.fetch_call_candidates(BATCH_SIZE, now_utc())
    leads = pick_leads(groups, now_utc())
    leads = await drop_recent_texters(leads, now_utc())

    if not leads:
        logger.info("No leads to call; done.")
        return

    calls_started = 0
    for lead in leads:
        if calls_started >= MAX_CALLS_PER_RUN:
            break

        lead_id = lead.get("id")
        full_name = lead.get("full_name") or ""
        phone = lead.get("phone") or ""
        service = lead.get("service_of_interest") or "evaluation"
        location = lead.get("preferred_location") or ""

        if not lead_id or not phone:
            continue

        e164 = format_phone(phone)
        prev_status = lead.get("queue_status")
        if not e164:
            logger.info("Invalid phone for lead_id=%s phone=%s -> manual_follow_up", lead_id, mask_phone(phone))
            await db_leads.claim_lead(
                lead_id, prev_status,
                {"queue_status": "manual_follow_up", "notes": f"Invalid phone number: {phone}", "updated_at": now_iso()},
            )
            continue

        # Claim lead — only if nobody changed queue_status since we read it (0 rows -> skip this round)
        marked = await db_leads.claim_lead(lead_id, prev_status, {"queue_status": "in_progress", "updated_at": now_iso()})
        if not marked:
            logger.info("lead_id=%s claim skipped (queue_status changed from %s)", lead_id, prev_status)
            continue

        logger.info("Calling lead_id=%s from=%s phone=%s", lead_id, prev_status, mask_phone(e164))
        # Spoken names drop test labels ("Kris Jorge Test 4" -> "Kris"); booking keeps the raw name.
        spoken_full, spoken_first = clean_person_name(full_name)
        call_obj, reason = await trigger_vapi_call(
            assistant_id=VAPI_OUTBOUND_LEAD_ASSISTANT_ID,
            phone=phone,
            variable_values={
                "lead_id": lead_id,
                "patient_name": spoken_full or full_name,
                "patient_first_name": spoken_first or "there",
                "booking_name": full_name,
                "patient_phone": phone,
                "service": service,
                "location": location,
                "today_date": datetime.now(LA_TZ).strftime("%Y-%m-%d"),
            },
        )
        if call_obj is None:
            # Bug 2: a call that failed to START is never re-queued (user rule) — staff follow up.
            note = f"[call_start_failed] {reason or 'unknown'}"
            await db_leads.update_lead(lead_id, {
                "queue_status": "manual_follow_up",
                "notes": _append_note(lead.get("notes"), note),
                "updated_at": now_iso(),
            }, rid="leads")
            logger.warning("lead_id=%s call start failed -> manual_follow_up (%s)", lead_id, reason)
        else:
            calls_started += 1

        await asyncio.sleep(1)

    logger.info("── job_call_new_leads DONE started_calls=%s ──", calls_started)


async def job_flush_pending_appointment_sms():
    """Safety net: appointment texts held during a Vapi call are normally sent by the end-of-call
    webhook. If that webhook never came, send them once the newest is ~10 min old (final state)."""
    try:
        from app.services.appointment_sms_service import flush_stale_pending
        n = await flush_stale_pending("sms-net")
        if n:
            logger.info("pending appointment sms flushed for %s call(s) (no end-of-call webhook)", n)
    except Exception as e:
        logger.exception("job_flush_pending_appointment_sms error: %s", e)


async def main():
    check_server_key(logger)   # ERROR log if SUPABASE_SERVICE_ROLE_KEY is unset (bug 1)
    missing = [k for k in ("VAPI_API_KEY", "VAPI_PHONE_NUMBER_ID") if not os.getenv(k)]
    if not db_env_ok():
        missing.append("DATABASE_URL" if backend_name() == "pg" else "SUPABASE_URL/SUPABASE key")
    if missing:
        logger.error("STARTUP ERROR missing env vars: %s", missing)
        return
    if not VAPI_OUTBOUND_LEAD_ASSISTANT_ID:
        logger.error("STARTUP ERROR missing VAPI_OUTBOUND_LEAD_ASSISTANT_ID (or VAPI_LEAD_ASSISTANT_ID)")
        return

    if LEADS_TEST_POLL_SECONDS is not None:
        logger.info(
            "[scheduler_leads] TEST MODE poll every %ss (remove LEADS_TEST_POLL_SECONDS for production cron)",
            LEADS_TEST_POLL_SECONDS,
        )
    else:
        logger.info(
            "[scheduler_leads] starting cron minutes=%s max_calls_per_run=%s office_hours=%02d-%02d LA sms_to_call_delay=%smin",
            LEADS_CRON_MINUTES,
            MAX_CALLS_PER_RUN,
            LEADS_OFFICE_START_HOUR,
            LEADS_OFFICE_END_HOUR,
            SMS_TO_CALL_DELAY_MINUTES,
        )

    scheduler = AsyncIOScheduler(timezone="UTC")
    if LEADS_TEST_POLL_SECONDS is not None:
        scheduler.add_job(
            job_call_new_leads,
            "interval",
            seconds=LEADS_TEST_POLL_SECONDS,
            id="leads_test_fast",
            next_run_time=datetime.now(timezone.utc),
        )
    else:
        scheduler.add_job(job_call_new_leads, "cron", minute=LEADS_CRON_MINUTES, id="leads_cron")
    scheduler.add_job(job_flush_pending_appointment_sms, "interval", minutes=2, id="pending_sms_net",
                      max_instances=1, coalesce=True)
    scheduler.start()

    try:
        while True:
            await asyncio.sleep(60)
    except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
        scheduler.shutdown()
        logger.info("[scheduler_leads] stopped")


if __name__ == "__main__":
    asyncio.run(main())

