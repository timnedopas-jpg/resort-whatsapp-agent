#!/usr/bin/env bash
# Usage: ./restore.sh                 list backups
#        ./restore.sh check <file>    restore into a temporary database and count rows
#        ./restore.sh apply <file>    REPLACE the bot's database with the backup (the app stops meanwhile)
set -euo pipefail
cd "$(dirname "$0")"
run() { docker compose exec -T backup "$@"; }

if [ $# -lt 2 ]; then run ls -lh /backups; exit 0; fi
file="/backups/$(basename "$2")"
run test -f "$file" || { echo "no such backup: $file"; exit 1; }

case "$1" in
  check)
    run dropdb --if-exists restore_check
    run createdb restore_check
    run pg_restore --exit-on-error -d restore_check "$file"
    for db in bot restore_check; do
      echo "$db: $(run psql -d "$db" -At -c "select (select count(*) from conversations) || ' chats, ' || (select count(*) from messages) || ' messages, ' || (select count(*) from reserves) || ' reserves'")"
    done
    run dropdb restore_check
    ;;
  apply)
    read -r -p "Replace the live database with $file? Type yes: " answer
    [ "$answer" = yes ] || exit 1
    docker compose stop app
    run pg_restore --clean --if-exists --exit-on-error --single-transaction -d bot "$file"
    docker compose start app
    ;;
  *) echo "unknown command $1"; exit 1 ;;
esac
