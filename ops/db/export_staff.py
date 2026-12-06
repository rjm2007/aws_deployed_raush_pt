"""
Copy dashboard staff logins from Supabase auth.users → target public.staff_users (migration 007).
Copies: lower(email), encrypted_password (bcrypt, unchanged — users keep their password),
full_name (from user metadata if present), active (= not deleted, not banned), created_at.
Upsert on email; re-runnable. READ-ONLY on the source. Prints counts only — never emails or hashes.

Usage (from backend dir):
  uv run --with asyncpg python ops/db/export_staff.py --src supabase --dst env:TGT_DB_URL [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _urls import label, resolve  # noqa: E402

SRC_SQL = """
SELECT lower(email) AS email, encrypted_password AS password_hash,
       nullif(coalesce(raw_user_meta_data->>'full_name', raw_user_meta_data->>'name'), '') AS full_name,
       (deleted_at IS NULL AND (banned_until IS NULL OR banned_until < now())) AS active,
       created_at
  FROM auth.users
 WHERE email IS NOT NULL AND coalesce(encrypted_password, '') <> ''
"""

DST_SQL = """
INSERT INTO public.staff_users (email, password_hash, full_name, active, created_at)
VALUES ($1, $2, $3, $4, coalesce($5, now()))
ON CONFLICT (email) DO UPDATE SET password_hash = EXCLUDED.password_hash,
       full_name = coalesce(EXCLUDED.full_name, public.staff_users.full_name), active = EXCLUDED.active
RETURNING (xmax = 0) AS inserted
"""


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="supabase")
    ap.add_argument("--dst", required=True, help="env:VARNAME of the target superuser/app URL")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    s_url, d_url = resolve(a.src), resolve(a.dst)
    src = await asyncpg.connect(s_url, statement_cache_size=0)
    try:
        await src.execute("SET default_transaction_read_only = on")
        rows = await src.fetch(SRC_SQL)
    finally:
        await src.close()
    bad = sum(1 for r in rows if not str(r["password_hash"]).startswith(("$2a$", "$2b$", "$2y$")))
    print(f"source={label(s_url)} staff users={len(rows)} active={sum(r['active'] for r in rows)} non-bcrypt={bad}")
    if bad:
        raise SystemExit("refusing: some password hashes are not bcrypt")
    if a.dry_run:
        print("dry-run: nothing written")
        return
    dst = await asyncpg.connect(d_url)
    try:
        ins = upd = 0
        async with dst.transaction():
            for r in rows:
                new = await dst.fetchval(DST_SQL, r["email"], r["password_hash"], r["full_name"], r["active"], r["created_at"])
                ins += bool(new)
                upd += not new
        total = await dst.fetchval("SELECT count(*) FROM public.staff_users")
        print(f"target={label(d_url)} inserted={ins} updated={upd} staff_users total={total}")
    finally:
        await dst.close()


if __name__ == "__main__":
    asyncio.run(main())
