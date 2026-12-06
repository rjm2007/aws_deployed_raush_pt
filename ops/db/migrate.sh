#!/usr/bin/env bash
# Create the schema on an EMPTY target Postgres: 000 baseline, 006 indexes, 007 staff_users, then 008 roles.
# Run as the target superuser. Target URL: TGT_DB_URL (env) or DATABASE_URL in .env. Never printed.
# 008 needs APP_RW_PASSWORD in the env; without it 008 is skipped (run it later: SKIP_BASE=1 ops/db/migrate.sh).
# DOCKER_NET = docker network to reach the target (e.g. the compose network on the server).
source "$(dirname "$0")/_lib.sh"
export PGURL; PGURL="$(target_url)"
export APP_RW_PASSWORD="${APP_RW_PASSWORD:-}"
files=()
[ "${SKIP_BASE:-0}" = "1" ] || files+=(000_baseline_schema.sql 006_indexes.sql 007_staff_users.sql)
for f in ${files[@]+"${files[@]}"}; do
  pg_docker sh -c 'exec psql "$PGURL" -X -q -v ON_ERROR_STOP=1' < "$BACKEND_DIR/migrations/$f"
  echo "applied $f"
done
if [ -n "$APP_RW_PASSWORD" ]; then
  docker run --rm -i ${DOCKER_NET:+--network "$DOCKER_NET"} -e PGURL -e APP_RW_PASSWORD "$PG_IMAGE" \
    sh -c 'exec psql "$PGURL" -X -q -v ON_ERROR_STOP=1' \
    < "$BACKEND_DIR/migrations/008_roles.sql"
  echo "applied 008_roles.sql"
else
  echo "skipped 008_roles.sql (APP_RW_PASSWORD not set)"
fi
