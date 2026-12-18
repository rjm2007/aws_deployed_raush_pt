"""leads table. Never raises: reads return None/[], writes return False (logged without PII)."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

from app.core.logger import logger
from app.db import core
from app.db.core import DBError, eq, in_, is_null, lt, lte

T = "leads"

# Name of the placeholder lead the SMS agent makes for a texter with no lead ("Unknown texter ***1234", see
# app/sms_agent/pipeline.placeholder_lead_row). The live voice caller lookup drops leads with this prefix.
PLACEHOLDER_NAME_PREFIX = "Unknown texter ***"
# Older name of the same placeholder (before Dec 10 2026). Still skipped everywhere in case such a row exists.
OLD_PLACEHOLDER_NAME_PREFIXES = ("Text from ***",)
PLACEHOLDER_NAME_PREFIXES = (PLACEHOLDER_NAME_PREFIX,) + OLD_PLACEHOLDER_NAME_PREFIXES


def is_placeholder_name(name) -> bool:
    """True when a lead full_name is an SMS-agent placeholder (current or old prefix), never a real person."""
    return str(name or "").startswith(PLACEHOLDER_NAME_PREFIXES)

COLS_V2 = ("id,full_name,phone,service_of_interest,preferred_location,queue_status,lead_outcome,"
           "tebra_patient_id,metadata,notes")
COLS_STATUS = "id,queue_status,lead_outcome,call_attempts,last_called_at"
COLS_WEBHOOK = "id,queue_status,lead_outcome,call_attempts,notes,metadata"
COLS_CALLER_LOOKUP = ("id,full_name,phone,service_of_interest,preferred_location,queue_status,tebra_patient_id,"
                      "created_at,updated_at")
COLS_CALL_CANDIDATE = ("id,full_name,phone,service_of_interest,preferred_location,call_attempts,created_at,"
                       "updated_at,sms_sent_at,queue_status,notes")
COLS_INTRO = "id,full_name,phone,service_of_interest,preferred_location,created_at,queue_status,metadata"

# Postgres function from migrations/005_merge_lead_metadata.sql. Until it is applied, REST falls back to
# read-modify-write (old behaviour). A missing function is re-checked every 10 minutes.
_RPC = "merge_lead_metadata"
_RPC_RECHECK_SECONDS = 600
_rpc_missing_at: list[float] = [0.0]


async def fetch_lead(lead_id: str, columns: str = COLS_V2, rid: str = "?") -> dict | None:
    if not lead_id:
        return None
    try:
        rows = await core.select(T, [eq("id", lead_id)], columns)
    except DBError as e:
        logger.error("[%s] db leads fetch failed: %s", rid, e)
        return None
    return rows[0] if rows else None


async def update_lead(lead_id: str, data: dict, rid: str = "?") -> bool:
    """Plain PATCH by id (body exactly as given). True also when no row matched (old REST behaviour)."""
    try:
        await core.update(T, [eq("id", lead_id)], data)
        return True
    except DBError as e:
        logger.error("[%s] db leads update failed lead=%s: %s", rid, lead_id, e)
        return False


def _rpc_known_missing() -> bool:
    return bool(_rpc_missing_at[0]) and time.monotonic() - _rpc_missing_at[0] < _RPC_RECHECK_SECONDS


async def update_lead_with_metadata(lead_id: str, data: dict, metadata_patch: dict | None = None,
                                    rid: str = "?") -> bool:
    """
    PATCH a lead and merge metadata_patch into its metadata json. updated_at is set if not given.
    The merge is atomic (no lost update when two writers touch metadata at the same time):
      pg   -> one UPDATE ... SET metadata = coalesce(metadata,'{}') || patch
      rest -> RPC merge_lead_metadata (one statement); fallback read-modify-write if the RPC is not installed.
    """
    body = dict(data)
    body.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
    try:
        if not metadata_patch:
            await core.update(T, [eq("id", lead_id)], body)
        elif core.backend_name() == "pg":
            await _pg_merge(lead_id, body, metadata_patch)
        elif not _rpc_known_missing() and await _rest_rpc_merge(lead_id, body, metadata_patch):
            pass
        else:
            # read errors raise here (old code merged into {} and wiped metadata on a failed read)
            rows = await core.select(T, [eq("id", lead_id)], "id,metadata")
            meta = dict((rows[0] if rows else {}).get("metadata") or {})
            meta.update(metadata_patch)
            await core.update(T, [eq("id", lead_id)], {**body, "metadata": meta})
        logger.info("[%s] lead %s updated keys=%s", rid, lead_id,
                    sorted(set(body) | ({"metadata"} if metadata_patch else set())))
        return True
    except DBError as e:
        logger.error("[%s] lead update failed lead=%s: %s", rid, lead_id, e)
        return False


async def _rest_rpc_merge(lead_id: str, body: dict, patch: dict) -> bool:
    """True = done by the RPC. False = RPC not installed (caller falls back). Other errors raise."""
    try:
        await core.rpc(_RPC, {"p_lead_id": lead_id, "p_data": body, "p_patch": patch})
        _rpc_missing_at[0] = 0.0
        return True
    except DBError as e:
        # 404/PGRST202 = not installed; 401/403/42501 = not granted to this key (anon) -> fallback too
        if e.status in (401, 403, 404) or e.code in ("PGRST202", "42883", "42501"):
            _rpc_missing_at[0] = time.monotonic()
            logger.warning("db leads: RPC %s unavailable (%s) — using read-modify-write fallback", _RPC, e.code)
            return False
        raise


async def _pg_merge(lead_id: str, body: dict, patch: dict) -> None:
    from app.db import _pg
    types = await _pg.column_types(T)
    q = core._Sql(types)
    sets = [f"{core._qi(k)} = {q.param(k, v)}" for k, v in body.items() if k != "metadata"]
    q.args.append(core._pg_text(patch))
    sets.append(f'"metadata" = COALESCE("metadata", \'{{}}\'::jsonb) || ${len(q.args)}::text::jsonb')
    q.args.append(str(lead_id))
    sql = f'UPDATE "leads" SET {", ".join(sets)} WHERE "id" = ${len(q.args)}::text::uuid'
    await _pg.execute(sql, q.args, op="update", table=T)


async def find_leads_by_phones(phone_variants: list[str], limit: int = 10,
                              columns: str = COLS_CALLER_LOOKUP) -> list[dict]:
    """ALL leads sharing this phone (family members / typos share numbers), newest update first."""
    if not phone_variants:
        return []
    try:
        return await core.select(T, [in_("phone", phone_variants)], columns,
                                 order="updated_at.desc", limit=limit)
    except DBError as e:
        logger.warning("caller_lookup leads failed: %s", e)
        return []


async def fetch_call_candidates(batch_size: int, now_utc: datetime) -> dict[str, list[dict]]:
    """
    The outbound caller's 4 candidate queries, run in parallel (same filters / order / limit as the old
    per-group GETs, so a big backlog in one group can never hide another group):
      new          queue_status=new,         call_attempts<3,                 order created_at,            limit
      in_progress  queue_status=in_progress, call_attempts<3,                 order updated_at,            limit
      follow_up    queue_status=follow_up,   callback_requested_at<=now,      order callback_requested_at, limit
      message_sent queue_status=message_sent,                                 order sms_sent_at,           limit
    Rows include queue_status (+ notes). A failed group comes back empty (old behaviour).
    """
    now_z = now_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    specs = {
        "new":          ([eq("queue_status", "new"), lt("call_attempts", 3)], "created_at.asc"),
        "in_progress":  ([eq("queue_status", "in_progress"), lt("call_attempts", 3)], "updated_at.asc"),
        "follow_up":    ([eq("queue_status", "follow_up"), lte("callback_requested_at", now_z)],
                         "callback_requested_at.asc"),
        "message_sent": ([eq("queue_status", "message_sent")], "sms_sent_at.asc"),
    }

    async def one(group: str) -> list[dict]:
        flt, order = specs[group]
        try:
            return await core.select(T, flt, COLS_CALL_CANDIDATE, order=order, limit=batch_size)
        except DBError as e:
            logger.warning("call candidates %s fetch failed: %s", group, e)
            return []

    names = list(specs)
    results = await asyncio.gather(*(one(g) for g in names))
    return dict(zip(names, results))


async def claim_lead(lead_id: str, expected_status: str | None, data: dict) -> bool:
    """
    Conditional PATCH: only if queue_status is still expected_status (bug 3 — no double claim).
    True = this run owns the lead. False = changed by someone else (or DB error) -> skip this round.
    """
    flt = [eq("id", lead_id)] + ([eq("queue_status", expected_status)] if expected_status else [])
    try:
        return bool(await core.update(T, flt, data))
    except DBError as e:
        logger.warning("claim lead=%s failed: %s", lead_id, e)
        return False


async def fetch_new_leads(batch_size: int) -> list[dict]:
    try:
        return await core.select(T, [eq("queue_status", "new")], COLS_INTRO, order="created_at.asc",
                                 limit=batch_size, timeout=30.0)
    except DBError as e:
        logger.warning("new leads fetch failed: %s", e)
        return []


async def set_location_if_empty(lead_id: str, location: str, rid: str = "?") -> bool:
    """SMS agent: preferred_location = location ONLY when it is still empty (one UPDATE ... WHERE preferred_location
    IS NULL, so an existing value is never overwritten, even by a race). True = a row was updated."""
    if not lead_id or not location:
        return False
    try:
        rows = await core.update(T, [eq("id", lead_id), is_null("preferred_location")],
                                 {"preferred_location": location,
                                  "updated_at": datetime.now(timezone.utc).isoformat()})
        return bool(rows)
    except DBError as e:
        logger.error("[%s] db leads location update failed lead=%s: %s", rid, lead_id, e)
        return False


async def insert_lead(data: dict, rid: str = "?") -> dict | None:
    """INSERT one lead (SMS agent save_contact). Returns the new row (with id) or None. Caller sends
    email ('' when unknown — NOT NULL) and an E.164 phone."""
    try:
        rows = await core.insert(T, data)
        return rows[0] if rows else None
    except DBError as e:
        logger.error("[%s] db leads insert failed: %s", rid, e)
        return None
