# app/db/ — data access layer

Parent: `../CLAUDE.md`

- The ONLY code that talks to the database. Contract (every function, which old code it replaced): `INTERFACE.md`.
- `DB_BACKEND=rest` (default): Supabase PostgREST via the shared client `app.core.http.get_client("supabase")`, key = `SUPABASE_SERVER_KEY` (service role when set).
- `DB_BACKEND=pg`: asyncpg pool on `DATABASE_URL` (Part B, AWS Postgres). Same row shapes as REST (uuid/date/time/timestamp as strings).
- `core.py` = filter language (`eq, in_, or_, and_ …`) compiled to PostgREST params or SQL; `core.STATS["round_trips"]` counts DB calls.
- Error rule: table modules swallow errors (None/False/[]), `calendar.py` raises `CalendarStoreError`.
- Lead metadata merge is atomic: RPC `merge_lead_metadata` (`migrations/005`, not applied yet → read-modify-write fallback).
- Tests: `tests/test_db_rest.py` (MockTransport), `tests/test_db_pg.py` (docker postgres:16, auto-skipped without docker).
