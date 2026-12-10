# syntax=docker/dockerfile:1

# Both stages intentionally use the same pinned Python image. The builder
# installs the project into a venv that is copied into the runtime stage; a venv
# created by a different Python minor is not importable (its packages live under
# lib/pythonX.Y/site-packages). Repeating the same literal image in both FROM
# lines also lets Dependabot keep the two stages in sync.
#
# The tag pins the minimum supported Python (see requires-python and the test
# matrix). Keep it at full minor.patch precision: Dependabot does not raise
# patch updates for the rolling `3.12-slim-bookworm` tag.
FROM python:3.12.16-slim-bookworm AS builder

# uv is a static binary. Copy it from the official image instead of using that
# image as the builder base, so the Python base stays identical across stages.
# Dependabot does not parse COPY --from, so bump this version by hand and keep
# it compatible with the uv_build requirement in pyproject.toml.
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Install dependencies first for better layer caching.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project

# Copy project and install it.
COPY pyproject.toml uv.lock README.md LICENSE /app/
COPY src /app/src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable

FROM python:3.12.16-slim-bookworm AS runtime

ARG VERSION=0.0.0-dev
ARG REVISION=unknown
ARG BUILD_DATE=unknown

LABEL org.opencontainers.image.title="insister" \
      org.opencontainers.image.description="Declarative configuration reconciler for mutable structured configuration files" \
      org.opencontainers.image.source="https://github.com/disafronov/insister" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${BUILD_DATE}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

# Non-root runtime user.
RUN groupadd --system --gid 10001 insister \
    && useradd --system --uid 10001 --gid 10001 --home /nonexistent --shell /usr/sbin/nologin insister \
    && mkdir -p /config /state \
    && chown 10001:10001 /config /state

WORKDIR /app
COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv

USER 10001:10001

# No network is required for normal reconciliation. The container is intended
# to run with a read-only root filesystem and writable mounted directories.
VOLUME ["/config", "/state"]

ENTRYPOINT ["insister"]
CMD ["reconcile", "--config", "/config/insister.yaml", "--readiness-file", "/state/ready"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD ["insister", "health", "--readiness-file", "/state/ready"]
