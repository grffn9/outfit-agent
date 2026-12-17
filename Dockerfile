# syntax=docker/dockerfile:1
#
# `outfit web` in a container: a runtime-only image that runs as a non-root user.
#
# The web AI provider catalog comes from the sibling `../model-backends` checkout, passed in as
# the named build context `model-backends`:
#
#   docker compose build
#   docker build --build-context model-backends=../model-backends -t outfit-agent-web .
#
# Base images are pinned by version and digest. To update one, change the tag and replace the
# digest with the one from `docker buildx imagetools inspect <image>:<tag>`.

ARG PYTHON_IMAGE=python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ARG NODE_IMAGE=node:24.24.0-trixie-slim@sha256:dba4ec110a0d6a2f5c030319586a231e634325e344b80577e25f9cbf303aa6f7
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027

FROM ${UV_IMAGE} AS uv

FROM ${NODE_IMAGE} AS node

# ---- build: resolve the locked dependencies and install the package into /app/.venv ----------
FROM ${PYTHON_IMAGE} AS build

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /src
# Dependencies first so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

# Only the files the app reads at runtime: the provider catalog and its example connections.
FROM scratch AS model-backends-runtime
COPY --from=model-backends package.json /package.json
COPY --from=model-backends src /src
COPY --from=model-backends examples /examples

# ---- runtime ----------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

# `node` reads the provider catalog from model-backends; it needs nothing beyond the binary.
COPY --from=node /usr/local/bin/node /usr/local/bin/node

RUN groupadd --system --gid 10001 outfit \
    && useradd --system --uid 10001 --gid outfit --home-dir /app --no-create-home \
       --shell /usr/sbin/nologin outfit \
    && mkdir -p /app /data/web \
    && chown -R outfit:outfit /data

COPY --from=build /app/.venv /app/.venv
COPY --from=model-backends-runtime / /opt/model-backends

# APP_HOST is 0.0.0.0 so the tunnel sidecar can reach the app over the private network.
# Per-user SQLite records and files live under /data/web; mount a volume on /data.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_ENV=production \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000 \
    OUTFIT_HOME=/app \
    OUTFIT_DATA=/data/cli \
    OUTFIT_WEB_DATA=/data/web \
    OUTFIT_MODEL_BACKENDS=/opt/model-backends

WORKDIR /app
USER outfit:outfit
VOLUME ["/data"]
EXPOSE 8000

# Healthy once the server answers HTTP at all: Access answers the probe with a 403.
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD ["python", "-m", "outfit_agent.healthcheck"]

CMD ["outfit", "web"]
