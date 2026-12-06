"""clinic_faq table (read-only). Never raises."""

from __future__ import annotations

from app.core.logger import logger
from app.db import core
from app.db.core import DBError, eq


async def fetch_active_rows(limit: int = 500) -> list[dict] | None:
    """Active FAQ rows, or None on error (caller keeps serving its last good copy)."""
    try:
        return await core.select("clinic_faq", [eq("active", "true")], "id,category,question,answer,follow_up,keywords",
                                 limit=limit, timeout=8.0)
    except DBError as e:
        logger.error("[faq] load failed: %s", e)
        return None
