# Shared helpers for ops/db scripts. Source it; never echo the URLs it sets.
# Backend dir = two levels up from this file.
set -euo pipefail
OPS_DB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd "$OPS_DB_DIR/../.." && pwd)"
PG_IMAGE="${PG_IMAGE:-postgres:17}"

# _env_get NAME -> value of NAME from $BACKEND_DIR/.env (quotes stripped). Prints to stdout: capture it, never echo.
_env_get() {
  local f="${ENV_FILE:-$BACKEND_DIR/.env}"
  [ -f "$f" ] || { echo "missing $f" >&2; return 1; }
  grep -E "^$1=" "$f" | head -1 | cut -d= -f2- | sed -e "s/^[\"']//" -e "s/[\"']\$//"
}

# source_url: SRC_DB_URL if set, else SUPABASE_DB_URL from .env.
# Supabase direct host db.<ref>.supabase.co is IPv6-only and docker on macOS/EC2 has no IPv6,
# so by default it is rewritten to the IPv4 SESSION pooler (same db, port 5432, user postgres.<ref>).
# Set SUPABASE_DIRECT=1 to keep the direct host; SUPABASE_POOLER_HOST to change the pooler host.
source_url() {
  if [ -n "${SRC_DB_URL:-}" ]; then printf '%s' "$SRC_DB_URL"; return; fi
  local raw; raw="$(_env_get SUPABASE_DB_URL)"
  [ -n "$raw" ] || { echo "SUPABASE_DB_URL not set in .env" >&2; return 1; }
  if [ "${SUPABASE_DIRECT:-0}" = "1" ]; then printf '%s' "$raw"; return; fi
  RAW="$raw" POOLER="${SUPABASE_POOLER_HOST:-aws-1-us-east-1.pooler.supabase.com}" python3 - <<'PY'
import os, re, urllib.parse as u
raw = os.environ["RAW"]; p = u.urlsplit(raw)
m = re.match(r"^db\.([a-z0-9]+)\.supabase\.co$", p.hostname or "")
if not m:
    print(raw, end="")
else:
    user = p.username or "postgres"
    if "." not in user:
        user = f"{user}.{m.group(1)}"
    pw = u.quote(u.unquote(p.password or ""), safe="")
    q = p.query or "sslmode=require"
    print(f"postgresql://{u.quote(user, safe='.')}:{pw}@{os.environ['POOLER']}:5432{p.path or '/postgres'}?{q}", end="")
PY
}

# target_url: TGT_DB_URL if set, else DATABASE_URL from .env.
target_url() {
  if [ -n "${TGT_DB_URL:-}" ]; then printf '%s' "$TGT_DB_URL"; return; fi
  local v; v="$(_env_get DATABASE_URL || true)"
  [ -n "$v" ] || { echo "set TGT_DB_URL (or DATABASE_URL in .env)" >&2; return 1; }
  printf '%s' "$v"
}

# pg_docker <cmd...>: runs a client tool from the postgres image; PGURL is passed by NAME (value never on argv).
# No bind mounts: stream files through stdin/stdout (pg_dump > file, pg_restore < file).
# Usage: export PGURL="$url"; pg_docker sh -c 'psql "$PGURL" ...'   or   pg_docker pg_dump --dbname=... 
# DOCKER_NET (optional) = docker network to join (e.g. the compose network on the server).
pg_docker() {
  local net=() extra=() v; [ -n "${DOCKER_NET:-}" ] && net=(--network "$DOCKER_NET")
  for v in ${PG_DOCKER_ENV:-}; do extra+=(-e "$v"); done   # extra env var NAMES to pass through
  docker run --rm -i ${net[@]+"${net[@]}"} ${extra[@]+"${extra[@]}"} -e PGURL -e PGOPTIONS "$PG_IMAGE" "$@"
}
