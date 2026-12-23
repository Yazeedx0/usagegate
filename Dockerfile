# syntax=docker/dockerfile:1.7
# Single UsageGate application image: API/admission, workers, migration runner and the
# built React console. Select the process with USAGEGATE_ROLE (all-in-one default).

# Base images are pinned by digest so that a rebuild of the same source gives the same layers;
# `deploy/build/update-base-digests.sh` prints the current digests of these tags.
ARG NODE_IMAGE=node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e
ARG UV_IMAGE=ghcr.io/astral-sh/uv:python3.11-bookworm-slim@sha256:4f5d923c9dcea037f57bda425dd209f3ec643da2f0b74227f68d09dab0b3bb36
ARG PYTHON_IMAGE=python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254

# ---------- frontend build ---------------------------------------------------------------
FROM ${NODE_IMAGE} AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund --ignore-scripts
COPY frontend/ ./
RUN npm run build

# ---------- python dependencies ---------------------------------------------------------
FROM ${UV_IMAGE} AS python-deps
WORKDIR /srv
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    PATH="/srv/.venv/bin:$PATH"
COPY pyproject.toml uv.lock ./
COPY packages/usagegate-core/pyproject.toml packages/usagegate-core/README.md packages/usagegate-core/LICENSE packages/usagegate-core/
COPY packages/usagegate-core/src packages/usagegate-core/src
COPY packages/usagegate-server/pyproject.toml packages/usagegate-server/README.md packages/usagegate-server/LICENSE packages/usagegate-server/
COPY packages/usagegate-server/src packages/usagegate-server/src
COPY packages/usagegate/pyproject.toml packages/usagegate/README.md packages/usagegate/LICENSE packages/usagegate/
COPY packages/usagegate/src packages/usagegate/src
COPY tools/devtools/pyproject.toml tools/devtools/LICENSE tools/devtools/
COPY tools/devtools/src tools/devtools/src
# Workspace members listed in uv.lock require their package directories to exist.
RUN mkdir -p packages/usagegate-core packages/usagegate-server packages/usagegate tools/devtools \
    && uv sync --frozen --all-packages --no-default-groups --extra cloud-billing

# ---------- production runtime ----------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
# Set by `deploy/build/build-images.sh`; empty for a plain `docker build`.
ARG USAGEGATE_VERSION=
ARG VCS_REF=
ARG BUILD_DATE=
LABEL org.opencontainers.image.title="UsageGate" \
      org.opencontainers.image.description="Self-hosted AI budget enforcement and exact cost ledger" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/Yazeedx0/usagegate" \
      org.opencontainers.image.version="${USAGEGATE_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.created="${BUILD_DATE}"

RUN groupadd --system --gid 10001 usagegate \
    && useradd --system --uid 10001 --gid 10001 --home-dir /srv --shell /usr/sbin/nologin usagegate \
    && mkdir -p /srv/frontend /data \
    && chown -R usagegate:usagegate /srv /data

WORKDIR /srv
ENV PYTHONPATH=/srv \
    PATH="/srv/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    USAGEGATE_ROLE=all-in-one \
    USAGEGATE_HOST=0.0.0.0 \
    USAGEGATE_HTTP_PORT=8000 \
    USAGEGATE_FRONTEND_DIST=/srv/frontend/dist

COPY --from=python-deps --chown=usagegate:usagegate /srv/.venv /srv/.venv
COPY --from=python-deps --chown=usagegate:usagegate /srv/packages /srv/packages
COPY --from=python-deps --chown=usagegate:usagegate /srv/tools /srv/tools
COPY --from=frontend --chown=usagegate:usagegate /build/frontend/dist /srv/frontend/dist
COPY --chown=usagegate:usagegate LICENSE NOTICE README.md /srv/
COPY --chown=usagegate:usagegate pyproject.toml /srv/pyproject.toml

USER 10001:10001
EXPOSE 8000
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=6 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=3)"]
ENTRYPOINT ["python", "-m", "usagegate_server.roles"]
