#!/usr/bin/env bash
# Export the Supabase public schema (DDL only, no data) and clean it
# → migrations/000_baseline_schema.sql (vanilla Postgres 17, no Supabase-only bits).
# Read-only on Supabase. The DB URL is read from .env and never printed.
# Usage: ops/db/export_schema.sh
source "$(dirname "$0")/_lib.sh"
RAW="$(mktemp)"; trap 'rm -f "$RAW"' EXIT
export PGURL; PGURL="$(source_url)"
pg_docker sh -c 'exec pg_dump "$PGURL" --schema-only --schema=public --no-owner --no-privileges' > "$RAW"
python3 "$OPS_DB_DIR/clean_schema.py" "$RAW" "$BACKEND_DIR/migrations/000_baseline_schema.sql"
echo "wrote migrations/000_baseline_schema.sql"
