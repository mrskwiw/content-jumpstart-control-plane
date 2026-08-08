# Control plane container.
#
# Matches how the instance app deploys (Render, env=docker) so both halves of the fleet
# build and run the same way. Deliberately a SEPARATE image and service from the instance
# app: this process holds fleet root-of-trust credentials (RENDER_API_KEY,
# SUPABASE_ACCESS_TOKEN, STRIPE_SECRET_KEY, CONTROL_PLANE_SECRET_KEY) that must never be
# loaded in a customer-facing process.

FROM python:3.11-slim

# Fail fast and log straight through — Render captures stdout, and buffered output loses
# the tail of a crash.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# psycopg2-binary ships its own libpq, so no build toolchain or libpq-dev is needed —
# keep the image slim. curl is here only for the container healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Dependencies first: this layer only rebuilds when requirements.txt changes.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY controlplane/ ./controlplane/
COPY provisioning/ ./provisioning/

# Run unprivileged. This process can create and destroy fleet infrastructure; it has no
# reason to be root inside its own container.
RUN useradd --create-home --uid 10001 controlplane \
    && chown -R controlplane:controlplane /app
USER controlplane

# Render injects $PORT and routes to it; 8000 is only the local default.
ENV PORT=8000
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS "http://localhost:${PORT}/health" || exit 1

# `sh -c` so $PORT expands at runtime, `exec` so uvicorn becomes PID 1 and receives
# Render's SIGTERM directly — shell form would leave the shell holding the signal and
# turn every deploy into a kill-timeout instead of a graceful drain.
CMD ["sh", "-c", "exec uvicorn controlplane.main:app --host 0.0.0.0 --port ${PORT}"]
