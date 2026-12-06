"""
PII-safe values for log lines (bug 6): never log patient names, full phone numbers, full Vapi bodies or raw SOAP XML.
Log IDs, lengths, key names and the last 4 digits of a phone instead.
"""

_PII_KEYS = {"name", "patient_name", "patient_full_name", "full_name", "first_name", "last_name", "caller_name",
             "phone", "patient_phone", "caller_phone", "caller_number", "booking_name", "email", "dob",
             "date_of_birth", "notes", "summary", "callback_notes"}


def mask_phone(raw) -> str:
    """'+17145550123' -> '***0123' (None/empty -> '-')."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return f"***{digits[-4:]}" if digits else "-"


def safe_args(args) -> dict:
    """Tool arguments for a log line: PII values replaced by their length (phones by last 4)."""
    if not isinstance(args, dict):
        return {}
    out = {}
    for k, v in args.items():
        lk = str(k).lower()
        if "phone" in lk or "number" in lk:
            out[k] = mask_phone(v)
        elif lk in _PII_KEYS or ("name" in lk and not lk.startswith("clinician")):
            out[k] = f"<{len(str(v or ''))} chars>"
        else:
            out[k] = v
    return out


def body_shape(body) -> str:
    """Short description of a request body (Vapi wrapper or direct JSON) without its values."""
    if not isinstance(body, dict):
        return type(body).__name__
    msg = body.get("message") if isinstance(body.get("message"), dict) else None
    if msg is not None:
        call = msg.get("call") if isinstance(msg.get("call"), dict) else {}
        tcs = msg.get("toolCalls") if isinstance(msg.get("toolCalls"), list) else []
        return f"vapi type={msg.get('type') or '-'} call_id={call.get('id') or '-'} tool_calls={len(tcs)}"
    return f"json keys={sorted(body)}"
