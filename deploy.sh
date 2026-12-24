#!/usr/bin/env bash
# Usage: ./deploy.sh            build current git HEAD as resort-agent:<sha> and start it
#        ./deploy.sh <sha>      switch to an already built image resort-agent:<sha> (rollback)
# If /health does not answer, the previous image is started again.
set -euo pipefail
cd "$(dirname "$0")"

REPO=resort-agent
KEEP=5

current=$( (grep -E '^APP_IMAGE=' .env || true) | cut -d= -f2)
current=${current:-$REPO:local}

set_var() {
  if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env
  else echo "$1=$2" >> .env; fi
}
set_image() { set_var APP_IMAGE "$1"; }

healthy() {
  for _ in $(seq 1 30); do
    curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

if [ $# -ge 1 ]; then
  target="$REPO:$1"
  docker image inspect "$target" >/dev/null || { echo "no image $target"; docker images "$REPO"; exit 1; }
else
  git pull --ff-only -q
  target="$REPO:$(git rev-parse --short HEAD)"
  docker build -q -t "$target" . >/dev/null
fi

echo "current: $current -> new: $target"
set_image "$target"
docker compose up -d app
if ! healthy; then
  echo "health check failed, rolling back to $current"
  set_image "$current"
  docker compose up -d app
  healthy && echo "rolled back to $current" || echo "ROLLBACK ALSO UNHEALTHY"
  exit 1
fi
echo "ok: $target is healthy"
set_var STANDBY_IMAGE "$target"
docker compose up -d --no-deps standby backup caddy   # not the app: it was just checked
docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile 2>/dev/null || echo "CADDY RELOAD FAILED"

docker images "$REPO" --format '{{.CreatedAt}}|{{.Repository}}:{{.Tag}}' | sort -r \
  | cut -d'|' -f2 | grep -v -x -e "$target" -e "$current" | tail -n +$((KEEP - 1)) \
  | xargs -r docker rmi -f >/dev/null 2>&1 || true
docker images "$REPO"
