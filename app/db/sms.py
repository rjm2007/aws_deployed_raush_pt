"""sms_conversations table. Never raises."""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.core import DBError


async def insert_message(row: dict) -> bool:
    try:
        await core.insert("sms_conversations", row, timeout=30.0)
        return True
    except DBError as e:
        logger.warning("insert_sms_conversation failed: %s", e)
        return False
