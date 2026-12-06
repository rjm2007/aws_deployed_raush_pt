#!/usr/bin/env bash
# Server-only Postgres backups (no S3). Run on the SERVER as user ubuntu (in the docker group).
#   backup.sh hourly  -> /home/ubuntu/backups/hourly/  kept 48 hours
#   backup.sh daily   -> /home/ubuntu/backups/daily/   kept 14 days (+ roles/globals dump)
# Cron (crontab -e as ubuntu; times are server time = UTC):
#   17 * * * * /home/ubuntu/project/ops/server/backup.sh hourly >> /home/ubuntu/backups/backup.log 2>&1
#   47 10 * * * /home/ubuntu/project/ops/server/backup.sh daily  >> /home/ubuntu/backups/backup.log 2>&1
# (10:47 UTC = 02:47/03:47 Pacific, outside office hours.)
# Dumps contain patient data: files are 0600, dirs 0700. Never copy them off the server unencrypted.
set -euo pipefail
umask 077

MODE="${1:-}"
BACKUP_ROOT="${BACKUP_ROOT:-/home/ubuntu/backups}"
CONTAINER="${PG_CONTAINER:-postgres}"
MIN_FREE_MB="${MIN_FREE_MB:-1024}"   # skip the dump if less than this is free (disk guard)

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [backup:${MODE:-?}] $*"; }

case "$MODE" in
  hourly) KEEP_MIN=$((48 * 60)) ;;
  daily)  KEEP_MIN=$((14 * 24 * 60)) ;;
  *) echo "usage: $0 hourly|daily" >&2; exit 2 ;;
esac

DEST="$BACKUP_ROOT/$MODE"
mkdir -p "$DEST"
chmod 700 "$BACKUP_ROOT" "$DEST"

# One backup at a time (hourly and daily can overlap).
exec 9>"$BACKUP_ROOT/.backup.lock"
if ! flock -w 600 9; then
  log "ERROR another backup still running, skipped"
  exit 1
fi

if [[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true)" != true ]]; then
  log "ERROR container $CONTAINER is not running, skipped"
  exit 1
fi

# Disk guard: need MIN_FREE_MB and at least 3x the last dump size.
free_mb=$(df -Pm "$BACKUP_ROOT" | awk 'NR==2 {print $4}')
last=$(find "$BACKUP_ROOT" -name '*.dump' -type f -printf '%s\n' 2>/dev/null | sort -n | tail -1)
need_mb=$(( (${last:-0} * 3) / 1048576 ))
(( need_mb < MIN_FREE_MB )) && need_mb=$MIN_FREE_MB
if (( free_mb < need_mb )); then
  log "ERROR low disk: ${free_mb} MB free, need ${need_mb} MB. Dump skipped; old files still pruned."
  find "$DEST" -name '*.dump' -type f -mmin +"$KEEP_MIN" -delete
  exit 1
fi

stamp=$(date -u +%Y%m%dT%H%M%SZ)
out="$DEST/rausch_${stamp}.dump"
tmp="$out.partial"

# pg_dump runs inside the container over the local socket; DB name/user come from the container env.
# shellcheck disable=SC2016  # $POSTGRES_* must expand inside the container, not here
if ! docker exec "$CONTAINER" sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -Z 6' > "$tmp"; then
  rm -f "$tmp"
  log "ERROR pg_dump failed"
  exit 1
fi

# Verify the archive is readable before keeping it.
if ! docker exec -i "$CONTAINER" pg_restore --list < "$tmp" > /dev/null; then
  rm -f "$tmp"
  log "ERROR dump unreadable (pg_restore --list failed)"
  exit 1
fi
mv "$tmp" "$out"
chmod 600 "$out"

if [[ "$MODE" == daily ]]; then
  # Roles + password hashes (needed for a full rebuild). Same 0600 rules.
  # shellcheck disable=SC2016
  docker exec "$CONTAINER" sh -c 'pg_dumpall -U "$POSTGRES_USER" --globals-only' > "$DEST/globals_${stamp}.sql"
  chmod 600 "$DEST/globals_${stamp}.sql"
fi

# Retention (also removes stale .partial files).
find "$DEST" -type f \( -name '*.dump' -o -name '*.sql' -o -name '*.partial' \) -mmin +"$KEEP_MIN" -delete

size_kb=$(( $(stat -c %s "$out") / 1024 ))
count=$(find "$DEST" -name '*.dump' -type f | wc -l)
log "OK $out ${size_kb} KB; $count dumps kept in $DEST; ${free_mb} MB free"
