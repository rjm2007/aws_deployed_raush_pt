"""
Copy rows that changed after a timestamp from SOURCE → TARGET (public schema). Works both ways:
  cutover catch-up : --direction supabase-to-aws --since <dump time>     (= --src supabase --dst env:TGT_DB_URL)
  rollback         : --direction aws-to-supabase --since <cutover time>  (= --src env:TGT_DB_URL --dst supabase)
  TGT_DB_URL = AWS Postgres SUPERUSER url (postgres@rausch); with app_rw it still works but triggers stay on.
Counts only are printed (never row data, never URLs).

Which rows are candidates per table:
  - table has updated_at        → rows with created_at/updated_at (any timestamp col) >= --since
  - table has no updated_at     → every row (status changes there leave no timestamp: notification_log,
                                  scheduled_callbacks, config tables …). Tables are small, this is cheap.
Candidates are compared by md5 of the row (common columns, UTC). Conflict rule (newer wins):
  - new pk (not on target)           → inserted
  - table has updated_at, row differs → updated only if SOURCE updated_at > TARGET updated_at,
                                        else "skipped (target newer)"  (ON CONFLICT … DO UPDATE … WHERE)
  - table has no updated_at, differs → NOT touched ("skipped (no updated_at)") unless --overwrite
--sync-deletes also deletes TARGET rows whose pk is not in SOURCE (off by default).
Writes run in ONE transaction with session_replication_role=replica (no triggers → updated_at kept,
FK checks off) when allowed; otherwise normal mode in FK order. Owned sequences are bumped afterwards.

Usage (from backend dir, needs asyncpg — e.g. uv run --with asyncpg python ops/db/reconcile.py …):
  python ops/db/reconcile.py --src supabase --dst env:TGT_DB_URL --since 2026-12-06T10:00:00Z --dry-run
  python ops/db/reconcile.py --src supabase --dst env:TGT_DB_URL --counts       # row counts per table
Flags: --tables a,b  --exclude a,b  --sync-deletes  --dry-run  --counts
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _urls import label, resolve  # noqa: E402

TS_COLS = ("created_at", "updated_at", "synced_at", "started_at", "finished_at", "called_at", "sent_at")
SKIP_ALWAYS = {"staff_users"}   # target-only (AWS) table; managed by export_staff.py


async def connect(url: str):
    c = await asyncpg.connect(url, command_timeout=120, statement_cache_size=0)
    await c.execute("SET TimeZone = 'UTC'")
    return c


async def tables_info(c) -> dict[str, dict]:
    rows = await c.fetch("""
        SELECT t.relname AS table,
               array_agg(a.attname::text ORDER BY a.attnum) AS cols,
               (SELECT array_agg(pa.attname::text ORDER BY array_position(i.indkey::int2[], pa.attnum))
                  FROM pg_index i JOIN pg_attribute pa ON pa.attrelid = i.indrelid AND pa.attnum = ANY(i.indkey)
                 WHERE i.indrelid = t.oid AND i.indisprimary) AS pk
          FROM pg_class t JOIN pg_namespace n ON n.oid = t.relnamespace
          JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = ''
         WHERE n.nspname = 'public' AND t.relkind IN ('r', 'p')
         GROUP BY t.oid, t.relname""")
    return {r["table"]: {"cols": list(r["cols"]), "pk": list(r["pk"] or [])} for r in rows}


async def fk_order(c, tables: list[str]) -> list[str]:
    edges = await c.fetch("""
        SELECT cl.relname AS child, pr.relname AS parent FROM pg_constraint k
          JOIN pg_class cl ON cl.oid = k.conrelid JOIN pg_class pr ON pr.oid = k.confrelid
          JOIN pg_namespace n ON n.oid = cl.relnamespace
         WHERE k.contype = 'f' AND n.nspname = 'public' AND cl.relname <> pr.relname""")
    deps = {t: set() for t in tables}
    for e in edges:
        if e["child"] in deps and e["parent"] in deps:
            deps[e["child"]].add(e["parent"])
    out, seen = [], set()

    def visit(t):
        if t in seen:
            return
        seen.add(t)
        for p in sorted(deps[t]):
            visit(p)
        out.append(t)
    for t in sorted(tables):
        visit(t)
    return out


def q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def pk_expr(pk: list[str]) -> str:
    return "jsonb_build_array(" + ", ".join(f"{q(k)}" for k in pk) + ")::text"


def hash_sql(table: str, cols: list[str], pk: list[str], where: str = "") -> str:
    obj = "jsonb_build_object(" + ", ".join(f"'{c}', t.{q(c)}" for c in cols) + ")"
    ua = "t.updated_at" if "updated_at" in cols else "NULL::timestamptz"
    return f"SELECT {pk_expr(pk)} AS k, md5({obj}::text) AS h, {ua} AS ua FROM public.{q(table)} t {where}"


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--direction", choices=["supabase-to-aws", "aws-to-supabase"],
                    help="shortcut: AWS side = env:TGT_DB_URL (superuser URL), Supabase side = supabase")
    ap.add_argument("--src", help="supabase | env:VARNAME")
    ap.add_argument("--dst", help="supabase | env:VARNAME")
    ap.add_argument("--since", help="ISO timestamp (UTC if no offset), e.g. dump start time minus a few minutes")
    ap.add_argument("--tables", help="comma list (default: all common public tables)")
    ap.add_argument("--exclude", default="", help="comma list to skip")
    ap.add_argument("--sync-deletes", action="store_true", help="delete TARGET rows whose pk is not in SOURCE")
    ap.add_argument("--overwrite", action="store_true",
                    help="tables WITHOUT updated_at: also overwrite existing differing rows (default: insert new pks only)")
    ap.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    ap.add_argument("--counts", action="store_true", help="just print row counts per table on both sides")
    a = ap.parse_args()
    if a.direction:
        a.src, a.dst = (("supabase", "env:TGT_DB_URL") if a.direction == "supabase-to-aws"
                        else ("env:TGT_DB_URL", "supabase"))
    if not (a.src and a.dst):
        ap.error("give --direction or both --src and --dst")
    if not a.counts and not a.since:
        ap.error("--since is required (or use --counts)")
    since = None
    if a.since:
        since = datetime.fromisoformat(a.since.replace("Z", "+00:00"))
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)

    src_url, dst_url = resolve(a.src), resolve(a.dst)
    if src_url == dst_url:
        raise SystemExit("source and target are the same database")
    src, dst = await connect(src_url), await connect(dst_url)
    print(f"source={label(src_url)} target={label(dst_url)} mode={'counts' if a.counts else ('dry-run' if a.dry_run else 'WRITE')}")
    try:
        si, ti = await tables_info(src), await tables_info(dst)
        common = sorted(set(si) & set(ti) - SKIP_ALWAYS)
        only = sorted((set(si) ^ set(ti)) - SKIP_ALWAYS)
        if only:
            print(f"tables on one side only (skipped): {', '.join(only)}")
        if a.tables:
            want = {t.strip() for t in a.tables.split(",") if t.strip()}
            common = [t for t in common if t in want]
        skip = {t.strip() for t in a.exclude.split(",") if t.strip()}
        common = [t for t in common if t not in skip]

        if a.counts:
            mism = 0
            for t in common:
                n1 = await src.fetchval(f"SELECT count(*) FROM public.{q(t)}")
                n2 = await dst.fetchval(f"SELECT count(*) FROM public.{q(t)}")
                mism += n1 != n2
                print(f"  {t:24s} source={n1:<7d} target={n2:<7d} {'OK' if n1 == n2 else 'DIFF'}")
            print(f"tables={len(common)} mismatched={mism}")
            return

        order = await fk_order(dst, common)
        plan = []   # (table, cols, pk, upsert_keys, delete_keys)
        skipped_total = 0
        for t in order:
            cols = [c for c in si[t]["cols"] if c in set(ti[t]["cols"])]
            pk = si[t]["pk"]
            if not pk or pk != ti[t]["pk"]:
                print(f"  {t:24s} SKIP (no/different primary key)")
                continue
            ts = [c for c in TS_COLS if c in cols]
            if "updated_at" in cols:
                where = "WHERE " + " OR ".join(f"t.{q(c)} >= $1" for c in ts)
                s_rows = await src.fetch(hash_sql(t, cols, pk, where), since)
            else:
                s_rows = await src.fetch(hash_sql(t, cols, pk))
            s_map = {r["k"]: r["h"] for r in s_rows}
            s_ua = {r["k"]: r["ua"] for r in s_rows}
            d_rows = await dst.fetch(hash_sql(t, cols, pk))
            d_map = {r["k"]: r["h"] for r in d_rows}
            d_ua = {r["k"]: r["ua"] for r in d_rows}
            new = [k for k in s_map if k not in d_map]
            differ = [k for k in s_map if k in d_map and d_map[k] != s_map[k]]
            has_ua = "updated_at" in cols
            if has_ua:   # newer wins: only when source is strictly newer (NULL target counts as older)
                changed = [k for k in differ if s_ua[k] is not None and (d_ua[k] is None or s_ua[k] > d_ua[k])]
            else:
                changed = differ if a.overwrite else []
            skipped = len(differ) - len(changed)
            dels = []
            if a.sync_deletes:
                all_src = {r["k"] for r in await src.fetch(f"SELECT {pk_expr(pk)} AS k FROM public.{q(t)}")}
                dels = [k for k in d_map if k not in all_src]
            why = "target newer" if has_ua else "no updated_at"
            print(f"  {t:24s} candidates={len(s_map):<6d} new={len(new):<5d} changed={len(changed):<5d}"
                  f" skipped ({why})={skipped:<5d} delete={len(dels) if a.sync_deletes else '-'}")
            skipped_total += skipped
            if new or changed or dels:
                plan.append((t, cols, pk, new + changed, dels))

        total = sum(len(p[3]) + len(p[4]) for p in plan)
        if a.dry_run or not plan:
            print(f"rows to write={total} skipped={skipped_total} (nothing written)")
            return

        written = 0
        async with dst.transaction():
            try:
                async with dst.transaction():     # savepoint: Supabase may refuse replica mode
                    await dst.execute("SET LOCAL session_replication_role = replica")
                replica = True
            except asyncpg.PostgresError:
                replica = False
            print(f"triggers/FK checks off during copy: {replica}")
            for t, cols, pk, keys, _ in plan:
                if not keys:
                    continue
                col_list = ", ".join(q(c) for c in cols)
                key_filter = f"{pk_expr(pk)} = ANY($1::text[])"
                order = " ORDER BY t.created_at" if "created_at" in cols else ""
                payload = await src.fetchval(
                    f"SELECT coalesce(jsonb_agg(to_jsonb(t){order}), '[]')::text FROM public.{q(t)} t WHERE {key_filter}",
                    keys)
                upd = ", ".join(f"{q(c)} = EXCLUDED.{q(c)}" for c in cols if c not in pk)
                if "updated_at" in cols and upd:
                    tgt = f"public.{q(t)}.updated_at"
                    conflict = (f"DO UPDATE SET {upd} WHERE EXCLUDED.updated_at IS NOT NULL "
                                f"AND ({tgt} IS NULL OR {tgt} < EXCLUDED.updated_at)")
                elif a.overwrite and upd:
                    conflict = f"DO UPDATE SET {upd}"
                else:
                    conflict = "DO NOTHING"
                status = await dst.execute(
                    f"INSERT INTO public.{q(t)} ({col_list}) SELECT {col_list} FROM "
                    f"jsonb_populate_recordset(null::public.{q(t)}, $1::jsonb) "
                    f"ON CONFLICT ({', '.join(q(k) for k in pk)}) {conflict}", payload)
                n = int(status.split()[-1])
                written += n
                if n != len(keys):   # target changed between the compare and the write (race) → skipped
                    print(f"  {t:24s} written={n} of {len(keys)} (rest skipped at write time)")
            for t, cols, pk, _, dels in reversed(plan):
                if dels:
                    written += len(dels)
                    await dst.execute(f"DELETE FROM public.{q(t)} WHERE {pk_expr(pk)} = ANY($1::text[])", dels)
            # owned sequences must stay ahead of copied ids
            for t, *_ in plan:
                for s in await dst.fetch("""
                        SELECT s.relname AS seq, a.attname AS col FROM pg_depend d
                          JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
                          JOIN pg_class tb ON tb.oid = d.refobjid
                          JOIN pg_attribute a ON a.attrelid = tb.oid AND a.attnum = d.refobjsubid
                         WHERE tb.relname = $1 AND d.deptype IN ('a', 'i')""", t):
                    await dst.execute(
                        f"SELECT setval('public.{q(s['seq'])}', GREATEST((SELECT coalesce(max({q(s['col'])}), 0) "
                        f"FROM public.{q(t)}), (SELECT last_value FROM public.{q(s['seq'])})))")
        print(f"rows written={written} skipped={skipped_total}")
    finally:
        await src.close()
        await dst.close()


if __name__ == "__main__":
    asyncio.run(main())
