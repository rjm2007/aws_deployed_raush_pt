#!/usr/bin/env bash
# Proves the latest backup restores. Run on the SERVER as ubuntu (weekly, or after any backup change):
#   ~/project/ops/server/restore_test.sh            # newest dump in hourly/ or daily/
#   ~/project/ops/server/restore_test.sh FILE.dump  # a specific dump
# Restores into a THROWAWAY postgres:17-alpine container (no ports, no network, 256 MB cap),
# compares per-table row counts with the live DB, then deletes the container + its data.
# Prints table names and counts only (no row data).
set -euo pipefail

BACKUP_ROOT="${BACKUP_ROOT:-/home/ubuntu/backups}"
LIVE="${PG_CONTAINER:-postgres}"
TMP_NAME="pg-restore-test"

dump="${1:-}"
if [[ -z "$dump" ]]; then
  # `|| true`: find exits 1 when daily/ does not exist yet (set -o pipefail would stop the script).
  dump=$( { find "$BACKUP_ROOT/hourly" "$BACKUP_ROOT/daily" -name '*.dump' -type f -printf '%T@ %p\n' 2>/dev/null || true; } \
         | sort -n | tail -1 | cut -d' ' -f2-)
fi
[[ -n "$dump" && -f "$dump" ]] || { echo "no dump found" >&2; exit 1; }
echo "restore test: $dump"

cleanup() { docker rm -f -v "$TMP_NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup

docker run -d --name "$TMP_NAME" --network none --memory 256m \
  -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=restore_test \
  postgres:17-alpine -c shared_buffers=32MB -c fsync=off >/dev/null

for _ in $(seq 1 30); do
  docker exec "$TMP_NAME" pg_isready -U postgres -d restore_test -q 2>/dev/null && break
  sleep 1
done

# --no-owner/--no-privileges: the scratch instance has no app roles.
docker exec -i "$TMP_NAME" pg_restore -U postgres -d restore_test --no-owner --no-privileges --exit-on-error < "$dump"

count_sql="SELECT format('%s|%s', c.relname,
  (xpath('/row/n/text()', query_to_xml(format('select count(*) as n from public.%I', c.relname), false, true, '')))[1]::text)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r','p') ORDER BY 1;"

restored=$(docker exec "$TMP_NAME" psql -U postgres -d restore_test -Atc "$count_sql")
# shellcheck disable=SC2016
live=$(docker exec "$LIVE" sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "$1"' _ "$count_sql")

printf '%-28s %10s %10s\n' TABLE RESTORED LIVE_NOW
tables=0
while IFS='|' read -r t n; do
  [[ -z "$t" ]] && continue
  l=$(grep -E "^${t}\|" <<<"$live" | cut -d'|' -f2 || true)
  printf '%-28s %10s %10s\n' "$t" "$n" "${l:-missing}"
  tables=$((tables + 1))
done <<<"$restored"

if (( tables == 0 )); then
  echo "FAIL: restored DB has no public tables" >&2
  exit 1
fi
echo "OK: $tables tables restored (live counts can be a bit higher: rows added since the dump)"
