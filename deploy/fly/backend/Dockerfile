# =============================================================================
# MONITOR backend — Fly.io image (SYS-5)
# =============================================================================
# Same install as packages/ui/backend/Dockerfile, but the build context is the
# REPO ROOT so the operator scripts (create_admin.py, seed_model_pair.py,
# migrations, live_tenancy_smoke.py) ship in the image and can be run with
# `fly ssh console`. The root .dockerignore keeps .env, data dirs and
# node_modules out of the context.
#
#   fly deploy . --config deploy/fly/backend/fly.toml \
#                --dockerfile deploy/fly/backend/Dockerfile
# =============================================================================

FROM python:3.11-slim AS builder

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY packages/data-layer /build/packages/data-layer
COPY packages/agents     /build/packages/agents
COPY packages/ui/backend /build/packages/ui/backend

# Non-editable installs: editable ones write /build paths into the venv.
RUN pip install --upgrade pip && \
    pip install /build/packages/data-layer && \
    pip install /build/packages/agents && \
    pip install /build/packages/ui/backend

# =============================================================================
FROM python:3.11-slim AS final

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    UI_HOST="::" \
    UI_PORT=8001

WORKDIR /app
COPY scripts /app/scripts

EXPOSE 8001

# One process on purpose: chat sessions, scene loops and the chat WebSocket
# live in process memory, so the backend must run as exactly one worker on
# exactly one machine (see docs/5_infrastructure/fly_deploy.md).
CMD ["sh", "-c", "exec uvicorn monitor_ui.main:app --host \"$UI_HOST\" --port \"$UI_PORT\" --log-level info"]
