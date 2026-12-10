# ─────────────────────────────────────────────────────────────────────────────
# Rausch PT — FastAPI App Entry Point
#
# RUN:
#   uvicorn app.main:app --reload --port 8000
#
# (Run this command from the fastapi/ project root directory)
#
# ONE uvicorn worker only: booking locks and caches are per process (see Dockerfile CMD).
# ─────────────────────────────────────────────────────────────────────────────

import asyncio
import os
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app.api import availability, appointments, booking_v2, booking_v2_inbound, faq, leads, sms_inbound, sms_test_chat, system
from app.core.http import close_clients
from app.core.logger import logger
from app.db import check_server_key, close_db, init_db


@asynccontextmanager
async def lifespan(_app: FastAPI):
    check_server_key(logger)   # ERROR log if SUPABASE_SERVICE_ROLE_KEY is unset (bug 1)
    await init_db()            # pg pool (no-op for the default REST backend)
    sms_worker = None
    if (os.getenv("SMS_WORKER") or "1").strip() != "0":   # SMS agent debounce worker (app/sms_agent/pipeline.py)
        from app.sms_agent import pipeline as sms_pipeline
        sms_worker = asyncio.create_task(sms_pipeline.run_worker())
    try:
        yield
    finally:
        if sms_worker is not None:
            from app.sms_agent import debounce as sms_debounce
            await sms_debounce.get().stop()
            sms_worker.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await sms_worker
        await close_db()
        await close_clients()  # shared keep-alive HTTP clients (Supabase, Tebra, Twilio, Vapi)


app = FastAPI(
    lifespan=lifespan,
    title="Rausch PT Tebra API",
    description=(
        "Backend API for Rausch Physical Therapy.\n\n"
        "Handles appointment booking, availability checks, lead management, "
        "and VAPI voice-agent tool calls.\n\n"
        "**Dual format:** Every POST endpoint accepts both direct JSON "
        "(for Swagger / testing) and the VAPI tool-call wrapper format."
    ),
    version="1.0.0",
    docs_url="/docs",
    openapi_url="/openapi.json",
    openapi_tags=[
        {"name": "Availability", "description": "Check open appointment slots in Tebra"},
        {"name": "Appointments", "description": "Create, update, reschedule, and confirm appointments"},
        {"name": "Leads",        "description": "Lead status updates and VAPI webhook"},
        {"name": "FAQ",         "description": "Clinic FAQ lookup for voice agents (Supabase clinic_faq)"},
        {"name": "System",      "description": "Health checks and diagnostics"},
        {"name": "SMS",         "description": "Twilio inbound SMS webhook (two-way SMS agent Elliot)"},
        {"name": "Booking v2 (multi-provider)", "description": "Per-clinician availability + booking for the booking-only outbound agent"},
    ],
)

app.include_router(availability.router,  prefix="/api/v1")
app.include_router(appointments.router,  prefix="/api/v1")
app.include_router(leads.router,         prefix="/api/v1")
app.include_router(faq.router,           prefix="/api/v1")
app.include_router(system.router,        prefix="/api/v1")
app.include_router(booking_v2.router,    prefix="/api/v1")
app.include_router(booking_v2_inbound.router, prefix="/api/v1")
app.include_router(sms_inbound.router,   prefix="/api/v1")
app.include_router(sms_test_chat.router, prefix="/api/v1")   # dashboard SMS test chat (sandbox; 404 unless SMS_TEST_KEY)
