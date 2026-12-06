# ─────────────────────────────────────────────────────────────────────────────
# Rausch PT — Tebra calendar sync (Docker service: scheduler-tebra-sync)
#
# Keeps the Supabase copy of the Tebra calendar (table tebra_appointments) fresh for
# multi-provider availability:
#   - days 0-14  every TEBRA_SYNC_FAST_MINUTES (default 10)
#   - days 15-60 every TEBRA_SYNC_SLOW_MINUTES (default 60)
#   - removes rows that ended before today
#   - keeps tebra_sync_log for TEBRA_SYNC_LOG_KEEP_DAYS (default 14), pruned by the slow job
# Respects Tebra's 1 GetAppointments call/second (see app/services/tebra_service.py).
# Logs: /code/logs/scheduler_tebra_sync.log (+ SOAP detail in logs/tebra_debug.log)
#
# One-off run (local check):  python scheduler_tebra_sync.py --once
# ─────────────────────────────────────────────────────────────────────────────

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv

load_dotenv()

from app.core.config import AVAILABILITY_WINDOW_DAYS  # noqa: E402
from app.core.logger import setup_file_logger  # noqa: E402
from app.db import backend_name, check_server_key  # noqa: E402
from app.services import calendar_store, tebra_sync  # noqa: E402

FAST_MINUTES = int(os.getenv("TEBRA_SYNC_FAST_MINUTES", "10"))
SLOW_MINUTES = int(os.getenv("TEBRA_SYNC_SLOW_MINUTES", "60"))
SYNC_LOG_KEEP_DAYS = int(os.getenv("TEBRA_SYNC_LOG_KEEP_DAYS", "14"))


logger = setup_file_logger("scheduler_tebra_sync", "scheduler_tebra_sync.log", stream=True)

# Fast and slow runs never overlap (they share the Tebra rate limit anyway)
_RUN_LOCK = asyncio.Lock()


def _summary(res: dict) -> str:
    top = ", ".join(f"{p}:{n}" for p, n in sorted(res["per_provider"].items(), key=lambda x: (x[0] is None, x[0] or 0)))
    return (f"window={res['window'][0]}..{res['window'][1]} rows={res['rows']} ok={res['ok']} "
            f"chunks_ok={res['chunks_ok']} failed={res['chunks_failed']} per_provider={{{top}}}")


async def job_fast():
    async with _RUN_LOCK:
        rid = "sf-" + datetime.now(timezone.utc).strftime("%H%M%S")
        try:
            res = await tebra_sync.sync_fast(rid)
            logger.info("[%s] fast sync %s", rid, _summary(res))
            removed = await tebra_sync.cleanup_past(rid)
            logger.info("[%s] cleanup removed=%s", rid, removed)
        except Exception as e:
            logger.exception("[%s] fast sync crashed: %s", rid, e)


async def job_slow():
    async with _RUN_LOCK:
        rid = "ss-" + datetime.now(timezone.utc).strftime("%H%M%S")
        try:
            res = await tebra_sync.sync_slow(rid)
            logger.info("[%s] slow sync %s", rid, _summary(res))
        except Exception as e:
            logger.exception("[%s] slow sync crashed: %s", rid, e)
        await prune_sync_log(rid)


async def prune_sync_log(rid: str) -> None:
    """Retention: 1 row per run (~150/day) — keep SYNC_LOG_KEEP_DAYS days. Once per slow run (hourly)."""
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=SYNC_LOG_KEEP_DAYS)
        await calendar_store.delete_sync_logs_before(cutoff, rid)
    except Exception as e:
        logger.warning("[%s] sync log retention failed: %s", rid, e)


async def run_once() -> int:
    await job_fast()
    await job_slow()
    return 0


async def main():
    check_server_key(logger)   # ERROR log if SUPABASE_SERVICE_ROLE_KEY is unset (bug 1)
    missing = [k for k in ("CUSTOMER_KEY", "TEBRA_USER", "TEBRA_PASSWORD") if not os.getenv(k)]
    if backend_name() == "pg":
        if not os.getenv("DATABASE_URL"):
            missing.append("DATABASE_URL")
    elif not (os.getenv("SUPABASE_URL") and (os.getenv("SUPABASE_API_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY"))):
        missing.append("SUPABASE_URL/SUPABASE key")
    if missing:
        logger.error("STARTUP ERROR missing env vars: %s", missing)
        return

    logger.info("[scheduler_tebra_sync] starting fast=every %smin (days 0-14) slow=every %smin (days 15-%s)",
                FAST_MINUTES, SLOW_MINUTES, AVAILABILITY_WINDOW_DAYS)

    now = datetime.now(timezone.utc)
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(job_fast, "interval", minutes=FAST_MINUTES, id="tebra_sync_fast",
                      next_run_time=now, max_instances=1, coalesce=True)
    scheduler.add_job(job_slow, "interval", minutes=SLOW_MINUTES, id="tebra_sync_slow",
                      next_run_time=now + timedelta(seconds=30), max_instances=1, coalesce=True)
    scheduler.start()

    try:
        while True:
            await asyncio.sleep(60)
    except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
        scheduler.shutdown()
        logger.info("[scheduler_tebra_sync] stopped")


if __name__ == "__main__":
    if "--once" in sys.argv:
        sys.exit(asyncio.run(run_once()))
    asyncio.run(main())
