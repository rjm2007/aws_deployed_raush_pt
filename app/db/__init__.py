"""
Data access layer. Every database read/write in the app goes through these modules.
Contract for callers: app/db/INTERFACE.md.

DB_BACKEND=rest (default) -> Supabase REST via app.core.http.get_client("supabase")
DB_BACKEND=pg             -> asyncpg pool on DATABASE_URL (Part B)
"""

from app.db.core import DBError, backend_name


async def init_db() -> None:
    """Open the pg pool early (no-op for rest). Safe to skip: the pool also opens on first use."""
    if backend_name() == "pg":
        from app.db import _pg
        await _pg.pool()


async def close_db() -> None:
    if backend_name() == "pg":
        from app.db import _pg
        await _pg.close()


def check_server_key(log) -> bool:
    """Startup check (bug 1): log an ERROR when SUPABASE_SERVICE_ROLE_KEY is not set (REST backend only).
    The backend then still runs on SUPABASE_API_KEY, but must not once RLS is enabled. Returns True if OK."""
    import os
    if backend_name() == "rest" and not (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip():
        log.error("SECURITY: SUPABASE_SERVICE_ROLE_KEY is not set — backend is using SUPABASE_API_KEY. "
                  "Set the service-role key before applying migrations/rls_enable.sql.")
        return False
    return True


# Table modules (import as `from app.db import sms, sms_threads, ...`).
from app.db import sms, sms_threads  # noqa: E402,F401  (SMS agent, migrations/011)

__all__ = ["sms", "sms_threads", "DBError", "backend_name", "init_db", "close_db", "check_server_key"]
