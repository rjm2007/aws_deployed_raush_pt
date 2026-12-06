"""scheduled_callbacks table. Never raises."""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.core import DBError


async def insert_scheduled_callback(data: dict) -> dict | None:
    try:
        rows = await core.insert("scheduled_callbacks", data)
        return rows[0] if rows else None
    except DBError as e:
        logger.error("[supabase] insert_scheduled_callback failed: %s", e)
        return None
