# =============================================================================
# MONITOR web — Fly.io image (SYS-5): Next.js + Caddy on one public origin
# =============================================================================
# The Next.js /api route handler cannot proxy WebSocket upgrades, and auth is a
# host-only session cookie, so the browser must reach both the pages and the
# backend (including /api/chat/ws/*) on ONE origin. Caddy listens on :8080 and
# sends /api/* straight to the private backend; everything else goes to Next.
#
# Build context is the REPO ROOT:
#   fly deploy . --config deploy/fly/web/fly.toml \
#                --dockerfile deploy/fly/web/Dockerfile
# =============================================================================

FROM node:20-alpine AS builder
WORKDIR /app

COPY packages/ui/frontend/package*.json ./
RUN npm ci

COPY packages/ui/frontend/ ./

# Empty on purpose: browser calls stay same-origin (/api/... via Caddy), and the
# WebSocket base is derived from window.location (wss://<this host>).
ARG NEXT_PUBLIC_API_URL=
ENV NEXT_PUBLIC_API_URL=$NEXT_PUBLIC_API_URL
ARG NEXT_PUBLIC_WS_URL=
ENV NEXT_PUBLIC_WS_URL=$NEXT_PUBLIC_WS_URL

RUN mkdir -p public && npm run build

# --------------------------------------------------------------------------- #
FROM node:20-alpine AS final
WORKDIR /app
ENV NODE_ENV=production \
    PORT=3000 \
    HOSTNAME=127.0.0.1

COPY --from=caddy:2-alpine /usr/bin/caddy /usr/bin/caddy
COPY deploy/fly/web/Caddyfile /etc/caddy/Caddyfile
COPY deploy/fly/web/start.sh /usr/local/bin/start.sh

COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static
COPY --from=builder /app/public ./public

RUN chmod +x /usr/local/bin/start.sh

EXPOSE 8080
CMD ["/usr/local/bin/start.sh"]
