# The one crew-dash app image: every app service runs it as
# "crewdash-svc <ingest|intake|sealer|detect|api|ui|migrate|admin>".
# Build context: the repository root (docker/Dockerfile.dockerignore filters it).
#
#   docker build -f docker/Dockerfile -t crewdash:local .
#
# Stages: base (pinned Python, non-root user) -> deps (virtualenv from the
# hash-locked requirements.txt) -> app (the default, last stage).
#
# Dependencies install from .wheels/${TARGETARCH}/ with --no-index when that
# folder is in the build context (offline builds), otherwise from PyPI;
# both ways with --require-hashes.

FROM python:3.12.15-slim-trixie@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/venv/bin:$PATH \
    HOME=/tmp

# A fixed non-root user (the Windows default). On macOS and Linux, Compose runs
# the services as the installing user's UID and GID instead.
# /var/lib/crewdash/otelcol is the copy-up source that gives the empty
# crewdash_otelcol volume a mode the collector's set user can write to (the
# migrate service mounts the volume there first; see docker/compose.yaml).
RUN groupadd --system --gid 10001 crewdash \
 && useradd --system --uid 10001 --gid 10001 --no-create-home \
      --home-dir /nonexistent --shell /usr/sbin/nologin crewdash \
 && install -d -m 1777 /var/lib/crewdash/otelcol

FROM base AS deps
ARG TARGETARCH
RUN python -m venv /opt/venv
RUN --mount=type=bind,target=/ctx \
    set -eu; \
    wheels="/ctx/.wheels/${TARGETARCH}"; \
    if [ -d "$wheels" ]; then \
      pip install --no-index --find-links "$wheels" --require-hashes \
        -r /ctx/requirements.txt; \
    else \
      pip install --require-hashes -r /ctx/requirements.txt; \
    fi

FROM base AS app
ARG CREWDASH_VERSION=0.1.0
ARG CREWDASH_REVISION=unknown
LABEL org.opencontainers.image.title="crew-dash" \
      org.opencontainers.image.description="Self-contained monitoring pipeline for AI agent activity" \
      org.opencontainers.image.version="${CREWDASH_VERSION}" \
      org.opencontainers.image.revision="${CREWDASH_REVISION}" \
      org.opencontainers.image.source="https://github.com/GSA/crewdash" \
      org.opencontainers.image.licenses="Apache-2.0"
ENV CREWDASH_VERSION=${CREWDASH_VERSION} \
    PYTHONPATH=/opt/crewdash/src:/opt/crewdash
COPY --from=deps /opt/venv /opt/venv
WORKDIR /opt/crewdash
COPY pyproject.toml ./
COPY src/ ./src/
COPY contracts/ ./contracts/
COPY detections/ ./detections/
COPY config/ ./config/
# Streamlit reads per-project settings from .streamlit/config.toml in its
# working directory (location unverified; see config/streamlit.toml).
COPY config/streamlit.toml ./.streamlit/config.toml
# The Compose files, their defaults (compose.defaults.env, merged into the
# rendered .env), and the hook plugin travel in the image, so the admin
# container can copy them into the data home without the checkout.
COPY docker/compose*.yaml docker/compose.defaults.env docker/healthprobe.py ./docker/
COPY plugins/ ./plugins/
# Console entry point crewdash-svc = crewdash.svc:main (pyproject.toml). The
# package runs from /opt/crewdash/src on PYTHONPATH, so no build backend is
# needed in the image.
RUN printf '%s\n' '#!/opt/venv/bin/python' 'import sys' \
      'from crewdash.svc import main' 'sys.exit(main())' \
      > /opt/venv/bin/crewdash-svc \
 && chmod 0755 /opt/venv/bin/crewdash-svc
USER 10001:10001
ENTRYPOINT ["crewdash-svc"]
CMD ["--help"]
