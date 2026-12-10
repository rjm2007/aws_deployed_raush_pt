"""
POST /api/v1/sms/inbound — Twilio Messaging webhook for the two-way SMS agent (app/sms_agent).

Twilio posts application/x-www-form-urlencoded; parsed with urllib (no python-multipart).
Order: signature check (403 only here) -> pipeline.handle_inbound (AccountSid/To check, STOP/START/HELP,
MMS, idempotent store on twilio_sid, thread touch, debounce schedule). Always 200 + empty TwiML, fast:
the AI never runs inside this request.
"""

import asyncio
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.core import config as cfg
from app.core.logger import logger
from app.sms_agent import pipeline, signature

router = APIRouter(tags=["SMS"])

EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response/>'
HANDLE_TIMEOUT_SECONDS = 8.0     # Twilio gives up after 15 s


def _twiml() -> Response:
    return Response(content=EMPTY_TWIML, media_type="application/xml")


@router.post("/sms/inbound", summary="Twilio inbound SMS webhook (SMS agent Elliot)")
async def sms_inbound(request: Request):
    rid = pipeline.new_rid()
    raw = await request.body()
    params = parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True)
    if not cfg.SMS_SKIP_SIGNATURE:
        urls = signature.candidate_urls(cfg.SMS_WEBHOOK_URL, request.headers, request.url.path, request.url.query)
        if not signature.is_valid(request.headers.get("x-twilio-signature"), urls, params, cfg.TWILIO_AUTH_TOKEN):
            logger.warning("[%s] sms inbound: bad or missing Twilio signature (403)", rid)
            return Response(content="forbidden", status_code=403, media_type="text/plain")
    form = {}
    for k, v in params:
        form.setdefault(k, v)
    try:
        await asyncio.wait_for(pipeline.handle_inbound(form, rid), timeout=HANDLE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.error("[%s] sms inbound: handling timed out", rid)
    except Exception as e:
        logger.error("[%s] sms inbound failed: %s", rid, type(e).__name__)
    return _twiml()
