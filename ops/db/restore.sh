#!/usr/bin/env bash
# Restore a data-only dump (from dump_data.sh) into the target Postgres, then fix sequences + ANALYZE.
# Target must already have the schema (ops/db/migrate.sh). Run as the target SUPERUSER
# (--disable-triggers keeps updated_at / phones exactly as dumped).
#   ops/db/restore.sh IN_FILE.dump              target public tables must be EMPTY (refuses otherwise)
#   TRUNCATE=1 ops/db/restore.sh IN_FILE.dump   empties every public table EXCEPT staff_users and loads the
#                                               dump in ONE transaction (any error → nothing changed).
#                                               Schema, grants, app_rw and staff_users are kept.
# Target = TGT_DB_URL (env) or DATABASE_URL in .env. Never printed.
# DOCKER_NET = docker network to reach the target (on the server: the compose network).
source "$(dirname "$0")/_lib.sh"
IN="${1:?usage: [TRUNCATE=1] restore.sh IN_FILE.dump}"
[ -z "${FORCE:-}" ] || { echo "FORCE is gone: use TRUNCATE=1 to replace existing rows" >&2; exit 2; }
export PGURL; PGURL="$(target_url)"
rows="$(pg_docker sh -c 'exec psql "$PGURL" -XAt -v ON_ERROR_STOP=1' <<'SQL'
select coalesce(sum((xpath('/row/n/text()', query_to_xml(format('select count(*) as n from public.%I', c.relname), false, true, '')))[1]::text::bigint), 0)
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where n.nspname = 'public' and c.relkind in ('r', 'p') and c.relname <> 'staff_users';
SQL
)"
if [ "$rows" != "0" ] && [ "${TRUNCATE:-0}" != "1" ]; then
  echo "target public tables already hold $rows rows - refusing (TRUNCATE=1 replaces them)" >&2; exit 1
fi
[ "${TRUNCATE:-0}" = "1" ] && echo "TRUNCATE=1: replacing $rows existing rows (staff_users kept)"
# One psql session, one transaction (-1): optional TRUNCATE, then the dump as SQL (pg_restore -f -).
TRUNC_SQL=""
if [ "${TRUNCATE:-0}" = "1" ]; then
  TRUNC_SQL="DO \$t\$ DECLARE l text; BEGIN
  SELECT string_agg(format('public.%I', c.relname), ', ') INTO l
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.relname <> 'staff_users';
  IF l IS NOT NULL THEN EXECUTE 'TRUNCATE ' || l; END IF;
END \$t\$;"
fi
export TRUNC_SQL
# pg_restore first renders the WHOLE dump to a file (a broken dump stops here, before anything is sent),
# so psql never commits a TRUNCATE followed by a half dump.
PG_DOCKER_ENV=TRUNC_SQL pg_docker sh -c '
  set -e
  pg_restore --data-only --no-owner --no-privileges --disable-triggers -f /tmp/data.sql
  { printf "%s\n" "$TRUNC_SQL"; cat /tmp/data.sql; } | psql "$PGURL" -X -q -1 -v ON_ERROR_STOP=1 >/dev/null' < "$IN"
echo "restore ok"
pg_docker sh -c 'exec psql "$PGURL" -X -q -v ON_ERROR_STOP=1' < "$OPS_DB_DIR/fix_sequences.sql" 2>&1 | grep -c 'fix_sequences' | sed 's/^/sequences fixed: /'
pg_docker sh -c 'exec psql "$PGURL" -X -q -v ON_ERROR_STOP=1 -c "analyze"'
echo "analyze ok"
