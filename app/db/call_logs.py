"""call_logs table. Never raises."""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.core import DBError


async def insert_call_log(data: dict, rid: str = "?") -> dict | None:
    try:
        rows = await core.insert("call_logs", data)
        return rows[0] if rows else {}
    except DBError as e:
        logger.error("[%s] call_log INSERT failed: %s", rid, e)
        return None
