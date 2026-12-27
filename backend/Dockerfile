# syntax=docker/dockerfile:1
# TicketLab backend image: API (uvicorn) and Celery workers share it; the command differs.
# Base tag pinned to the CPython patch in backend/.python-version (docs/spec/13-runtime.md).

FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.14.11-slim-trixie AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /srv/ticketlab
# Dependencies first (cached until pyproject.toml or uv.lock change), from the committed lock.
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

FROM python:3.14.11-slim-trixie AS runtime
RUN groupadd --system --gid 10001 ticketlab \
    && useradd --system --uid 10001 --gid ticketlab --no-create-home --shell /usr/sbin/nologin ticketlab
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /srv/ticketlab
COPY --from=build /opt/venv /opt/venv
COPY alembic.ini ./
COPY app ./app
# The `version` field of every log line (docs/spec/14-logging.md): the commit SHA passed by
# `make up` (GIT_SHA), "dev" when none was passed. Declared late so a new SHA reuses the layers above.
ARG GIT_SHA=dev
ENV TICKETLAB_APP_VERSION=${GIT_SHA}
USER ticketlab
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/v1/health', timeout=2)"]
# --no-access-log: ticketlab.access (RequestContextMiddleware) replaces uvicorn's access log, which
# would print raw paths and query strings (S-26).
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-server-header", "--no-access-log", "--no-proxy-headers"]
