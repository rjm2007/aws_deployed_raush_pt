"""sms_conversations table. Never raises: reads return None/[]/set()/0, writes return False/None/"error".

Columns added by migrations/011_sms_agent.sql: `status` (sent/recorded/failed/received/sending/skipped) and
`meta` jsonb, plus a partial unique index on `twilio_sid`. Until 011 is applied, writes that carry the new
keys are retried once without them (same pattern as call_logs / 009), and duplicate Twilio webhooks are
caught by a lookup on twilio_sid first.
Message text is PHI: log ids / counts / masked phones only.
"""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.core import DBError, eq, gt, gte, in_, is_null
from app.utils.log_safe import mask_phone

T = "sms_conversations"

NEW_SMS_KEYS = ("status", "meta")
SCHEMA_LAG_CODES = ("42703", "PGRST204", "42804")
UNIQUE_CODES = ("23505",)

COLS_MSG = "id,role,direction,message,intent,created_at,lead_id,meta"
COLS_MSG_OLD = "id,role,direction,message,intent,created_at,lead_id"   # before 011 (no meta column)


def phone_variants(phone: str) -> list[str]:
    """Stored formats of one phone (E.164 is what this app writes; digits-only kept for old rows)."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if not digits:
        return []
    v = {digits}
    if len(digits) == 11 and digits.startswith("1"):
        v.add(digits[1:])
    if len(digits) == 10:
        v.add("1" + digits)
    return sorted({x for d in v for x in (d, "+" + d)})


def _without_new(row: dict) -> dict | None:
    if not any(k in row for k in NEW_SMS_KEYS):
        return None
    return {k: v for k, v in row.items() if k not in NEW_SMS_KEYS}


async def _insert(row: dict, what: str) -> list[dict]:
    """Insert with the one schema-lag retry. Raises DBError (callers decide)."""
    try:
        return await core.insert(T, row, timeout=30.0)
    except DBError as e:
        retry = _without_new(row) if e.code in SCHEMA_LAG_CODES else None
        if retry is None:
            raise
        logger.warning("[sms] %s: sms_conversations lacks 011 columns, retrying without them (%s)", what, e.code)
    rows = await core.insert(T, retry, timeout=30.0)
    for r in rows:
        r.setdefault("status", row.get("status"))
    return rows


async def insert_message(row: dict) -> bool:
    try:
        await _insert(row, "insert_message")
        return True
    except DBError as e:
        logger.warning("insert_sms_conversation failed: %s", e)
        return False


async def insert_inbound(row: dict) -> str:
    """Store one inbound text. "new" | "duplicate" (same twilio_sid already stored) | "error".
    The caller should hold sms_threads.meta_lock(phone) so two concurrent retries can't both pass the lookup."""
    sid = row.get("twilio_sid")
    try:
        if sid:
            got = await core.select(T, [eq("twilio_sid", sid)], "id", limit=1)
            if got:
                return "duplicate"
        await _insert({"direction": "inbound", "role": "user", "status": "received", **row}, "insert_inbound")
        return "new"
    except DBError as e:
        if e.code in UNIQUE_CODES or e.status == 409:
            return "duplicate"
        logger.error("[sms] insert_inbound failed phone=%s: %s", mask_phone(row.get("phone_number")), e)
        return "error"


async def insert_outbound(row: dict) -> dict | None:
    """Store one outbound text (usually status 'sending' first). Returns the row (with id) or None."""
    try:
        rows = await _insert({"direction": "outbound", "role": "assistant", **row}, "insert_outbound")
        return rows[0] if rows else None
    except DBError as e:
        logger.error("[sms] insert_outbound failed phone=%s: %s", mask_phone(row.get("phone_number")), e)
        return None


async def set_status(row_id: str, status: str, twilio_sid: str | None = None) -> bool:
    if not row_id:
        return False
    data: dict = {"status": status}
    if twilio_sid:
        data["twilio_sid"] = twilio_sid
    try:
        await core.update(T, [eq("id", row_id)], data, returning=False)
        return True
    except DBError as e:
        if e.code in SCHEMA_LAG_CODES and twilio_sid:
            try:   # before 011: no status column, keep the sid at least
                await core.update(T, [eq("id", row_id)], {"twilio_sid": twilio_sid}, returning=False)
                return True
            except DBError:
                pass
        logger.warning("[sms] set_status failed id=%s: %s", row_id, e)
        return False


async def _select_msgs(filters, order: str, limit: int | None) -> list[dict]:
    try:
        return await core.select(T, filters, COLS_MSG, order=order, limit=limit)
    except DBError as e:
        if e.code not in SCHEMA_LAG_CODES:
            raise
    rows = await core.select(T, filters, COLS_MSG_OLD, order=order, limit=limit)
    for r in rows:
        r["meta"] = None
    return rows


async def recent_messages(phone: str, limit: int = 20) -> list[dict]:
    """Last `limit` messages for this phone (both directions), OLDEST first."""
    try:
        rows = await _select_msgs([in_("phone_number", phone_variants(phone))], "created_at.desc", limit)
    except DBError as e:
        logger.warning("[sms] recent_messages failed phone=%s: %s", mask_phone(phone), e)
        return []
    return list(reversed(rows))


async def inbound_after(phone: str, after_iso: str | None) -> list[dict]:
    """Inbound texts from this phone strictly after after_iso (all when None), oldest first."""
    flt = [in_("phone_number", phone_variants(phone)), eq("direction", "inbound")]
    if after_iso:
        flt.append(gt("created_at", after_iso))
    try:
        return await _select_msgs(flt, "created_at.asc", 200)
    except DBError as e:
        logger.warning("[sms] inbound_after failed phone=%s: %s", mask_phone(phone), e)
        return []


async def count_inbound_since(phone: str, since_iso: str) -> int:
    try:
        rows = await core.select(T, [in_("phone_number", phone_variants(phone)), eq("direction", "inbound"),
                                     gte("created_at", since_iso)], "id", limit=1000)
        return len(rows)
    except DBError as e:
        logger.warning("[sms] count_inbound_since failed phone=%s: %s", mask_phone(phone), e)
        return 0


async def recent_inbound_phones(phones: list[str], since_iso: str) -> set[str] | None:
    """Which of `phones` texted us (inbound) at/after since_iso. Returns the matching phones as GIVEN
    (compared on digits). None = DB error. Works without migration 011."""
    by_digits: dict[str, str] = {}
    for p in phones or []:
        d = "".join(ch for ch in str(p or "") if ch.isdigit())
        if d:
            by_digits[d[-10:]] = p
    if not by_digits:
        return set()
    variants = sorted({v for p in phones for v in phone_variants(p)})
    try:
        rows = await core.select(T, [in_("phone_number", variants), eq("direction", "inbound"),
                                     gte("created_at", since_iso)], "phone_number")
    except DBError as e:
        logger.warning("[sms] recent_inbound_phones failed n=%s: %s", len(phones), e)
        return None
    out = set()
    for r in rows:
        d = "".join(ch for ch in str(r.get("phone_number") or "") if ch.isdigit())[-10:]
        if d in by_digits:
            out.add(by_digits[d])
    return out


async def link_phone_to_lead(phone: str, lead_id: str) -> int:
    """Back-link this phone's messages that have no lead yet. Returns rows changed (0 on error)."""
    if not phone or not lead_id:
        return 0
    try:
        rows = await core.update(T, [in_("phone_number", phone_variants(phone)), is_null("lead_id")],
                                 {"lead_id": lead_id})
        return len(rows)
    except DBError as e:
        logger.warning("[sms] link_phone_to_lead failed phone=%s: %s", mask_phone(phone), e)
        return 0


async def stale_sending(older_than_iso: str) -> list[dict]:
    """Outbound rows stuck in 'sending' since before older_than_iso (crash between DB write and Twilio).
    [] before 011 (no status column) or on error."""
    try:
        return await core.select(T, [eq("status", "sending"), core.lt("created_at", older_than_iso)],
                                 "id,phone_number,lead_id,created_at", order="created_at.asc", limit=100)
    except DBError as e:
        if e.code not in SCHEMA_LAG_CODES:
            logger.warning("[sms] stale_sending failed: %s", e)
        return []
