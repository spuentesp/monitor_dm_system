#!/bin/sh
# Run Next.js and Caddy together; if either exits, stop the machine so Fly
# restarts it rather than serving half an app (SYS-5).
set -eu

: "${BACKEND_UPSTREAM:?BACKEND_UPSTREAM must be set (e.g. monitor-dm-backend.internal:8001)}"

node /app/server.js &
NEXT_PID=$!

caddy run --config /etc/caddy/Caddyfile --adapter caddyfile &
CADDY_PID=$!

trap 'kill -TERM "$NEXT_PID" "$CADDY_PID" 2>/dev/null' TERM INT

# Wait until either process exits, then take the other down too.
while kill -0 "$NEXT_PID" 2>/dev/null && kill -0 "$CADDY_PID" 2>/dev/null; do
  sleep 2
done
kill -TERM "$NEXT_PID" "$CADDY_PID" 2>/dev/null || true
wait || true
exit 1
