#!/usr/bin/env bash
# One-time (idempotent) 2 GB swapfile for the t3.small (2 GB RAM).
# Run on the SERVER: sudo bash ~/project/ops/server/setup_swap.sh
# Safe to re-run: does nothing if /swapfile is already active and in /etc/fstab.
set -euo pipefail

SWAPFILE=/swapfile
SIZE_MB=2048
MIN_FREE_MB=4096   # keep at least ~2 GB free on / after creating the swapfile

if [[ $EUID -ne 0 ]]; then
  echo "run as root: sudo bash $0" >&2
  exit 1
fi

if [[ ! -f "$SWAPFILE" ]]; then
  free_mb=$(df -Pm / | awk 'NR==2 {print $4}')
  if (( free_mb < MIN_FREE_MB )); then
    echo "not enough disk: ${free_mb} MB free on /, need ${MIN_FREE_MB} MB" >&2
    exit 1
  fi
  echo "creating ${SIZE_MB} MB $SWAPFILE"
  fallocate -l "${SIZE_MB}M" "$SWAPFILE" || dd if=/dev/zero of="$SWAPFILE" bs=1M count="$SIZE_MB" status=none
  chmod 600 "$SWAPFILE"
  mkswap "$SWAPFILE" >/dev/null
fi

chmod 600 "$SWAPFILE"

if ! grep -qx "$SWAPFILE" <<<"$(swapon --show=NAME --noheadings)"; then
  echo "enabling $SWAPFILE"
  swapon "$SWAPFILE"
fi

if ! grep -qE "^${SWAPFILE}[[:space:]]" /etc/fstab; then
  echo "adding $SWAPFILE to /etc/fstab"
  echo "$SWAPFILE none swap sw 0 0" >> /etc/fstab
fi

# Prefer RAM; swap only under pressure (keeps postgres/api latency stable).
cat > /etc/sysctl.d/99-rausch-swap.conf <<'CONF'
vm.swappiness=10
vm.vfs_cache_pressure=50
CONF
sysctl -q -p /etc/sysctl.d/99-rausch-swap.conf

swapon --show
free -m
