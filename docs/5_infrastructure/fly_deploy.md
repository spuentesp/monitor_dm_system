---
description: "Deploying MONITOR to Fly.io: app layout, secrets, first-run setup, verification and known limits."
tags: [infrastructure, deploy, fly, runbook]
layer: 0
---

# Deploying MONITOR to Fly.io

> Use case: **SYS-5** (Configure Databases). Config lives in `deploy/fly/`.
> Written 2026-11-30. The config has been checked offline: TOML parses, the
> Caddyfile validates, and Caddy's routing was exercised against stub servers.
> **No image has been built or deployed to Fly yet** (no local Docker, expired Fly login).
> Treat the first deploy as the real test.

## 1. Layout

```
browser ──https──▶ monitor-dm-web  (public, Fly edge terminates TLS)
                   ├─ Caddy :8080   /api/*  ──6PN──▶ monitor-dm-backend.internal:8001
                   └─ Next.js :3000 everything else
monitor-dm-backend (private, 1 machine) ──6PN──▶ monitor-dm-mongo.internal:27017
                                         ├────▶ monitor-dm-neo4j.internal:7687
                                         ├────▶ monitor-dm-qdrant.internal:6333
                                         ├────▶ Managed Postgres (DATABASE_URL, pooled)
                                         ├────▶ Upstash Redis (REDIS_URL)
                                         └────▶ Tigris object storage (S3 API)
```

| App | Config | What runs | Public? |
|---|---|---|---|
| `monitor-dm-web` | `deploy/fly/web/` | Next.js + Caddy on one origin | yes |
| `monitor-dm-backend` | `deploy/fly/backend/` | FastAPI (`monitor_ui.main`) + ops scripts | no |
| `monitor-dm-mongo` | `deploy/fly/mongodb/fly.toml` | `mongo:7.0` + volume | no |
| `monitor-dm-neo4j` | `deploy/fly/neo4j/fly.toml` | `neo4j:5.15-community` + volume | no |
| `monitor-dm-qdrant` | `deploy/fly/qdrant/fly.toml` | `qdrant/qdrant:v1.18.0` + volume | no |
| Managed Postgres | `fly mpg` | identity, providers, ownership registry | no |
| Upstash Redis | `fly redis` | runtime cache | no |
| Tigris | `fly storage` | uploads, recordings, images | no |

GLiNER is not deployed (`NLP_ENABLED=false`). Embeddings come from a hosted
OpenAI-compatible API (no Ollama on Fly).

App names use the prefix `monitor-dm`. Fly app names are global, so if one is
taken, pick another prefix and change it in **every** `fly.toml` (and the
`*.internal` hostnames and URLs inside them) before the first deploy.
`primary_region = "iad"` is a placeholder: pick a region where Managed Postgres
is offered, close to your players, and use it everywhere.

## 2. Constraints that shape this deploy

- **The backend runs as exactly one machine with one worker.** Chat sessions,
  scene and conversation loops, the light-RP loops, and the chat WebSocket all
  live in process memory. The stale-job watchdog and correction reconciler run
  as lifespan tasks. A second machine would split sessions between processes.
  Always deploy with `--ha=false`. Scale up (bigger VM), never out.
- **A backend restart (every deploy) drops in-flight state.** Session metadata
  and messages are reloaded from MongoDB on the next request. Open WebSockets
  reconnect. An LLM turn that is running when the deploy happens is lost, and
  queued or running ingestion jobs are marked failed on startup. Deploy when
  nobody is mid-turn.
- **One public origin.** Auth is a host-only session cookie checked on the
  chat WebSocket, and the Next.js `/api` route handler cannot proxy WebSocket
  upgrades. So Caddy, inside the web app, sends `/api/*` (including
  `/api/chat/ws/*`) straight to the backend. The browser never talks to the
  backend directly.
- **Client IPs.** Caddy forwards Fly's `Fly-Client-IP` as `X-Forwarded-For`.
  The backend trusts that header only from `AUTH_TRUSTED_PROXIES=fdaa::/16`
  (Fly's private network). Without this, every user would share one
  login/signup rate-limit bucket.
- **IPv6 private network.** Every data app listens on `::` (set in its
  `fly.toml`); services bound only to `0.0.0.0` are unreachable over `.internal`.

## 3. First deploy

Run from the repo root, logged in (`fly auth login`). Each `fly ... create`
creates billable resources.

### 3.1 Data stores

```bash
REGION=iad

# Postgres (Managed). Attach later, once the backend app exists.
fly mpg create --name monitor-dm-pg --region $REGION

# Redis (Upstash) — note the printed redis:// URL
fly redis create --name monitor-dm-redis --region $REGION --no-replicas

# MongoDB
fly apps create monitor-dm-mongo
fly volumes create mongo_data --size 10 -a monitor-dm-mongo --region $REGION
fly secrets set -a monitor-dm-mongo --stage \
  MONGO_INITDB_ROOT_USERNAME=monitor \
  MONGO_INITDB_ROOT_PASSWORD="$(openssl rand -hex 24)"
fly deploy --config deploy/fly/mongodb/fly.toml --ha=false

# Neo4j
fly apps create monitor-dm-neo4j
fly volumes create neo4j_data --size 10 -a monitor-dm-neo4j --region $REGION
fly secrets set -a monitor-dm-neo4j --stage NEO4J_AUTH="neo4j/$(openssl rand -hex 24)"
fly deploy --config deploy/fly/neo4j/fly.toml --ha=false

# Qdrant
fly apps create monitor-dm-qdrant
fly volumes create qdrant_data --size 10 -a monitor-dm-qdrant --region $REGION
fly secrets set -a monitor-dm-qdrant --stage QDRANT__SERVICE__API_KEY="$(openssl rand -hex 32)"
fly deploy --config deploy/fly/qdrant/fly.toml --ha=false
```

Keep the generated passwords and keys: the backend needs the same values. Use
`fly secrets set` without `--stage` if you prefer, or generate them into a
local password manager first.

### 3.2 Backend

```bash
fly apps create monitor-dm-backend
fly mpg list                                           # note the cluster ID
fly mpg attach <cluster-id> -a monitor-dm-backend      # adds the connection-string secret
fly secrets list -a monitor-dm-backend                 # confirm it is named DATABASE_URL;
                                                       # if not, copy it into DATABASE_URL
fly storage create -a monitor-dm-backend               # Tigris bucket; prints keys once

fly secrets set -a monitor-dm-backend --stage \
  MONGODB_URI="mongodb://monitor:<mongo-password>@monitor-dm-mongo.internal:27017/monitor?authSource=admin" \
  NEO4J_PASSWORD="<neo4j-password>" \
  QDRANT_API_KEY="<qdrant-api-key>" \
  REDIS_URL="<upstash redis:// url>" \
  MINIO_ACCESS_KEY="<AWS_ACCESS_KEY_ID from fly storage create>" \
  MINIO_SECRET_KEY="<AWS_SECRET_ACCESS_KEY from fly storage create>" \
  MINIO_BUCKET="<BUCKET_NAME from fly storage create>" \
  MONITOR_PROVIDER_KEY_ENCRYPTION_KEY="$(uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  OPENAI_API_KEY="<key for embeddings and/or chat>"

fly deploy . --config deploy/fly/backend/fly.toml \
  --dockerfile deploy/fly/backend/Dockerfile --ha=false
```

**Keep a copy of `MONITOR_PROVIDER_KEY_ENCRYPTION_KEY`.** Losing it makes every
stored provider key unreadable. With auth enabled, saving a provider key is
refused (503) while it is unset.

Optional secrets:

| Secret | Purpose |
|---|---|
| `MONITOR_SMTP_HOST`, `MONITOR_SMTP_PORT`, `MONITOR_SMTP_USER`, `MONITOR_SMTP_PASSWORD`, `MONITOR_SMTP_FROM` | password-reset email (without them, forgot-password answers 202 and sends nothing) |
| Google OAuth client id/secret | Google sign-in. Register the redirect URI on `https://<web-app>.fly.dev` |
| `ANTHROPIC_API_KEY`, `MINIMAX_API_KEY`, … | other chat providers (MiniMax rows are auto-created from its key) |
| `MONITOR_DAILY_TOKEN_CAP`, `MONITOR_DAILY_CALL_CAP` | default per-user daily LLM caps |

### 3.3 Web

```bash
fly apps create monitor-dm-web
fly deploy . --config deploy/fly/web/fly.toml --dockerfile deploy/fly/web/Dockerfile
fly scale count 1 -a monitor-dm-web   # in case a second machine was created
```

## 4. First-run setup (inside the backend)

```bash
fly ssh console -a monitor-dm-backend

# 1. First admin. Signup is invite-only and never grants admin.
python /app/scripts/create_admin.py --email you@example.com --username operator

# 2. Providers: sign in at https://monitor-dm-web.fly.dev as the admin, open
#    /config and make sure every tier (light, standard, heavy, embedding) has
#    a working provider row. Use the Test button. There is no Ollama on Fly,
#    so the embedding row needs a hosted model (e.g. text-embedding-3-small).

# 3. Register the active model pair (the retrieval layer refuses to start without one).
python /app/scripts/sync_pair_from_defaults.py --verbose
```

The migration scripts in `MULTI_TENANCY_PLAN.md` §6
(`migrate_encrypt_provider_keys.py`, `migrate_conversatory_per_user.py`) are
for upgrading an existing pre-auth database. A fresh deploy does not need them.

## 5. Verify

```bash
curl -s https://monitor-dm-web.fly.dev/api/health        # {"status":"ok",...}
fly logs -a monitor-dm-backend                            # no connection errors at startup
```

Then run the two-user tenancy smoke against the public URL, from your machine.
It creates real invite, user and resource rows, so run it on a fresh deploy or
accept the test accounts:

```bash
uv run python scripts/live_tenancy_smoke.py \
  --base-url https://monitor-dm-web.fly.dev \
  --admin-login operator --admin-password '<admin password>' \
  --stages admin_login,invites_signup,create_resources,cross_tenant,marketplace,forgot_probe,admin_controls
```

Finish with one live play session in the browser: create a world, start a
session, play a few turns. This confirms the chat WebSocket connects through
Caddy.

## 6. Day-2 operations

- **Redeploy the backend:** the same `fly deploy … --ha=false` command. It
  restarts the single machine (see §2 for what is lost).
- **Backups:** Managed Postgres has managed backups. MongoDB, Neo4j and Qdrant
  rely on Fly volume snapshots (daily, default retention). Check and extend
  retention with `fly volumes snapshots list` and
  `fly volumes update --snapshot-retention`. There is no logical-dump job yet.
  Add one before storing data you cannot lose.
- **Secrets rotation:** `fly secrets set` restarts the app. Rotating Mongo,
  Neo4j or Qdrant credentials means changing them in the store first, then on
  the backend.
- **Scaling:** web can grow (`fly scale count`) because it is stateless. The
  backend can only scale up (`fly scale vm` / `fly scale memory`).

## 7. Known limits

- One backend machine means no zero-downtime deploys and no failover.
- Data stores run on single machines with one volume each (no replication).
- GLiNER entity extraction is off.
- The SSE stream of an over-quota request ends as an aborted stream, not a
  429 (`MULTI_TENANCY_PLAN.md` §4).
