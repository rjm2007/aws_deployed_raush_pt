import base64
import re
import uuid
from contextvars import ContextVar
from typing import Optional

from app.core.config import TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER
from app.core.http import get_client
from app.utils.log_safe import mask_phone

# SMS agent record switch (default off). When True in the current context (set by app/sms_agent when
# SMS_SEND_MODE=record), twilio_send_sms records instead of sending: no HTTP, returns (True, "REC-<uuid>", None).
# Voice/booking paths never set it, so their sends are unchanged.
SMS_RECORD_CTX: ContextVar[bool] = ContextVar("SMS_RECORD_CTX", default=False)


def _format_phone_e164(phone: str | None) -> str | None:
    """
    Best-effort E.164 formatter.
    - If the input already starts with '+', keep it (after stripping non-digits/+).
    - If it's 10 digits, assume US +1.
    """
    if not phone:
        return None
    cleaned = re.sub(r"[^\d+]", "", phone.strip())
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


async def twilio_send_sms(to_phone: str | None, body: str) -> tuple[bool, Optional[str], Optional[str]]:
    """
    Sends an SMS via Twilio REST API.
    Returns: (ok, sid, error_message)
    """
    if SMS_RECORD_CTX.get():
        return True, f"REC-{uuid.uuid4().hex}", None

    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN or not TWILIO_FROM_NUMBER:
        return False, None, "Twilio is not configured (missing TWILIO_ACCOUNT_SID/TWILIO_AUTH_TOKEN/TWILIO_FROM_NUMBER)."

    to_e164 = _format_phone_e164(to_phone)
    if not to_e164:
        return False, None, f"Invalid destination phone number: {mask_phone(to_phone)}"

    from_e164 = _format_phone_e164(TWILIO_FROM_NUMBER) or TWILIO_FROM_NUMBER

    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
    auth = base64.b64encode(f"{TWILIO_ACCOUNT_SID}:{TWILIO_AUTH_TOKEN}".encode("utf-8")).decode("utf-8")
    headers = {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {
        "To": to_e164,
        "From": from_e164,
        "Body": body,
    }

    try:
        r = await get_client("twilio").post(url, headers=headers, data=data, timeout=15.0)
        if r.status_code in (200, 201):
            sid = (r.json() or {}).get("sid")
            return True, sid, None
        # Twilio error bodies can echo the destination number: keep only the error code + a masked number
        try:
            err = r.json() or {}
        except ValueError:
            err = {}
        return False, None, f"Twilio error status={r.status_code} code={err.get('code')} to={mask_phone(to_e164)}"
    except Exception as e:
        return False, None, f"Twilio exception: {type(e).__name__}"

