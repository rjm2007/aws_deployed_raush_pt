#!/usr/bin/env bash
# Data-only dump of the Supabase public schema (custom format) — READ-ONLY on Supabase.
# Usage: ops/db/dump_data.sh OUT_FILE.dump
# Writes OUT_FILE.dump (contains patient data: keep it on the server/your disk only, delete after use)
# and OUT_FILE.dump.since = source clock time just BEFORE the dump started (pass to reconcile.py --since).
# Source = SRC_DB_URL (env) or SUPABASE_DB_URL in .env (rewritten to the IPv4 session pooler). Never printed.
source "$(dirname "$0")/_lib.sh"
OUT="${1:?usage: dump_data.sh OUT_FILE.dump}"
export PGURL; PGURL="$(source_url)"
umask 077
since="$(pg_docker sh -c 'exec psql "$PGURL" -XAtc "select to_char(now() at time zone '\''UTC'\'', '\''YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'\'')"')"
pg_docker sh -c 'exec pg_dump "$PGURL" --data-only --schema=public --exclude-table=public.staff_users --no-owner --no-privileges -Fc' > "$OUT"
printf '%s\n' "$since" > "$OUT.since"
echo "dump ok: $(du -h "$OUT" | cut -f1) since=$since tables=$(pg_docker pg_restore -l < "$OUT" | grep -c 'TABLE DATA')"
