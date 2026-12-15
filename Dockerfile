# syntax=docker/dockerfile:1

# ---- build ----------------------------------------------------------------
# Both stages are pinned by digest, and Dependabot keeps the digests current.
# Keep them on the same Debian release and Python version: the virtualenv built
# here runs on the runtime image.
FROM ghcr.io/astral-sh/uv:python3.12-trixie-slim@sha256:aaa014c13a1440b307ca45e18a8e70258f3045b48ca5f54ad29b90bd83446eb2 AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Resolve dependencies from the lockfile first, in their own layer, so edits to
# application code do not invalidate the (slow) dependency install.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

COPY spotify_mcp_mx ./spotify_mcp_mx
COPY README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# ---- runtime --------------------------------------------------------------
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    HOST=0.0.0.0 \
    PORT=6402

RUN useradd --create-home --uid 10001 app

WORKDIR /app
COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app spotify_mcp_mx ./spotify_mcp_mx

# The local OAuth helper never runs on the server, so it is not shipped.
# Also sweep any __pycache__ directories that slip past .dockerignore, so no
# compiled bytecode of the removed module (or anything else) lingers.
RUN rm -f ./spotify_mcp_mx/authorize.py \
    && find ./spotify_mcp_mx -name '__pycache__' -type d -prune -exec rm -rf {} +

USER app
EXPOSE 6402

# Python-only healthcheck; the slim image ships no curl or wget.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request;urllib.request.urlopen(f\"http://127.0.0.1:{os.environ['PORT']}/health\").read()"]

CMD ["python", "-m", "spotify_mcp_mx"]
