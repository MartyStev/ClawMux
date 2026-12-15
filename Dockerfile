FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Unprivileged runtime user. The uid/gid must be able to write the shared /configs volume
# (see CLAWMUX_UID/CLAWMUX_GID in docker-compose.prod.yml and SECURITY.md).
ARG APP_UID=10001
ARG APP_GID=10001
RUN groupadd --gid "${APP_GID}" clawmux \
    && useradd --uid "${APP_UID}" --gid "${APP_GID}" --no-create-home --shell /usr/sbin/nologin clawmux

WORKDIR /app

# Install dependencies first (Docker layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code (owned by root, read-only for the runtime user)
COPY src/ ./src/
COPY templates/ ./templates/
RUN test -s templates/default_workspace/AGENTS.md && test -s templates/default_workspace/openclaw.json
COPY alembic/ ./alembic/
COPY alembic.ini .
COPY docker/entrypoint.sh .
RUN chmod 0555 entrypoint.sh

USER clawmux

# Run: migrations → uvicorn
EXPOSE 8060
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8060/health', timeout=3)"
ENTRYPOINT ["./entrypoint.sh"]
