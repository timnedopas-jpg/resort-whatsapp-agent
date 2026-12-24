#!/usr/bin/env bash
# Runs in the "backup" container: a dump at start and every 24 hours, kept for 5 days.
set -u
umask 077
while true; do
  f="/backups/bot_$(date -u +%Y-%m-%d_%H%M).dump"
  if pg_dump -Fc -f "$f.tmp" && pg_restore -l "$f.tmp" >/dev/null; then
    mv "$f.tmp" "$f" && echo "backup ok: $f"
    find /backups -name 'bot_*.dump' -mmin +7200 -delete
  else
    rm -f "$f.tmp"
    echo "BACKUP FAILED"
    sleep 600
    continue
  fi
  sleep 86400
done
