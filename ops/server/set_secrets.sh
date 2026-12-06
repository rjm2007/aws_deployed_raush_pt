#!/usr/bin/env bash
# Asks for the 2 database passwords (hidden typing), generates AUTH_SECRET,
# and writes POSTGRES_PASSWORD, APP_RW_PASSWORD, DATABASE_URL, AUTH_SECRET into ~/project/.env.
# Nothing is printed. A backup of .env is kept. Safe to re-run (replaces the 4 lines).
set -euo pipefail
ENV_FILE="${ENV_FILE:-$HOME/project/.env}"
[ -f "$ENV_FILE" ] || { echo "No $ENV_FILE"; exit 1; }

ask() {  # $1 = label -> echoes the value
  local a b
  while true; do
    read -rsp "$1 (letters+digits only, min 16): " a; echo >&2
    read -rsp "Type it again: " b; echo >&2
    if [ "$a" != "$b" ]; then echo "Not the same, try again." >&2; continue; fi
    if ! [[ "$a" =~ ^[A-Za-z0-9]{16,}$ ]]; then echo "Use only letters and digits, at least 16." >&2; continue; fi
    printf '%s' "$a"; return
  done
}

PG_PW="$(ask 'POSTGRES_PASSWORD (database admin)')"
APP_PW="$(ask 'APP_RW_PASSWORD (app account)')"
[ "$PG_PW" != "$APP_PW" ] || { echo "The two passwords must be different."; exit 1; }
AUTH="$(openssl rand -base64 48 | tr -d '\n/+=')"

cp -p "$ENV_FILE" "$ENV_FILE.bak.$(date +%Y%m%d-%H%M%S)"
tmp="$(mktemp)"
grep -vE '^(POSTGRES_PASSWORD|APP_RW_PASSWORD|DATABASE_URL|AUTH_SECRET)=' "$ENV_FILE" > "$tmp" || true
{
  echo "POSTGRES_PASSWORD=$PG_PW"
  echo "APP_RW_PASSWORD=$APP_PW"
  echo "DATABASE_URL=postgresql://app_rw:$APP_PW@postgres:5432/rausch"
  echo "AUTH_SECRET=$AUTH"
} >> "$tmp"
cat "$tmp" > "$ENV_FILE"; rm -f "$tmp"
chmod 600 "$ENV_FILE"
echo "Done: 4 secrets saved in $ENV_FILE (backup kept). Nothing was printed."
