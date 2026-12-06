"""
asyncpg backend (DB_BACKEND=pg, DATABASE_URL=postgresql://...). Used in Part B (AWS Postgres).

- One pool per event loop (FastAPI app = one loop; tests / schedulers may run several loops).
- json/jsonb columns are decoded to Python objects (same as the REST JSON).
- Column types are read once per table from pg_catalog so filters can cast text params
  ($1::text::date, ANY($2::text[]::uuid[])) — callers pass the same string values they pass to REST.
"""

from __future__ import annotations

import asyncio
import json
import os

from app.db.core import STATS, DBError

_pools: dict[int, object] = {}
_locks: dict[int, tuple] = {}   # id(loop) -> (loop, Lock)
_types: dict[str, dict[str, str]] = {}
ACQUIRE_TIMEOUT = 5.0   # seconds to wait for a free pool connection (then DBError, not a hang)


async def _init_conn(conn) -> None:
    for t in ("json", "jsonb"):
        await conn.set_type_codec(t, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def pool():
    loop = asyncio.get_running_loop()
    p = _pools.get(id(loop))
    if p is not None:
        return p
    entry = _locks.get(id(loop))
    if entry is None or entry[0] is not loop:     # id() can be reused by a later loop
        entry = _locks[id(loop)] = (loop, asyncio.Lock())
    lock = entry[1]
    async with lock:      # concurrent first calls (asyncio.gather) must not open several pools
        p = _pools.get(id(loop))
        if p is not None:
            return p
        try:
            import asyncpg
        except ImportError as e:
            raise DBError("connect", "-", None, "asyncpg_missing", "pip install asyncpg") from e
        dsn = os.getenv("DATABASE_URL")
        if not dsn:
            raise DBError("connect", "-", None, "no_database_url", "DATABASE_URL is not set")
        p = await asyncpg.create_pool(dsn, min_size=1, max_size=int(os.getenv("DB_POOL_MAX", "10")),
                                      init=_init_conn, command_timeout=20)
        _pools[id(loop)] = p
        return p


async def close() -> None:
    loop = asyncio.get_running_loop()
    p = _pools.pop(id(loop), None)
    _locks.pop(id(loop), None)
    if p is not None:
        await p.close()


async def column_types(table: str) -> dict[str, str]:
    if table not in _types:
        rows = await fetch(
            "SELECT a.attname AS name, pg_catalog.format_type(a.atttypid, a.atttypmod) AS type "
            "FROM pg_catalog.pg_attribute a WHERE a.attrelid = ('public.' || $1)::regclass "
            "AND a.attnum > 0 AND NOT a.attisdropped", [table], op="schema", table=table)
        _types[table] = {r["name"]: r["type"] for r in rows}
    return _types[table]


def _wrap(e: Exception, op: str, table: str) -> DBError:
    code = getattr(e, "sqlstate", None) or type(e).__name__
    return DBError(op, table, None, code, str(e).split("\n")[0], str(e))


async def fetch(sql: str, args, *, op: str, table: str):
    STATS["round_trips"] += 1
    try:
        p = await pool()
        async with p.acquire(timeout=ACQUIRE_TIMEOUT) as conn:
            return await conn.fetch(sql, *args)
    except DBError:
        raise
    except Exception as e:
        raise _wrap(e, op, table) from e


async def fetchval(sql: str, args, *, op: str, table: str):
    STATS["round_trips"] += 1
    try:
        p = await pool()
        async with p.acquire(timeout=ACQUIRE_TIMEOUT) as conn:
            return await conn.fetchval(sql, *args)
    except DBError:
        raise
    except Exception as e:
        raise _wrap(e, op, table) from e


async def execute(sql: str, args, *, op: str, table: str) -> str:
    STATS["round_trips"] += 1
    try:
        p = await pool()
        async with p.acquire(timeout=ACQUIRE_TIMEOUT) as conn:
            return await conn.execute(sql, *args)
    except DBError:
        raise
    except Exception as e:
        raise _wrap(e, op, table) from e
