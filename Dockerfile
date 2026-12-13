# syntax=docker/dockerfile:1
FROM python:3.14-slim AS app-base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/backend/src

WORKDIR /app

# System deps needed by psycopg2-binary at runtime are already bundled;
# keep the image slim.
COPY backend/requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY pyproject.toml ./
COPY backend ./backend
COPY frontend ./frontend

# Run as a non-root user.
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; \
    sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health').status==200 else 1)"

CMD ["uvicorn", "incident_agent.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM app-base AS demo
USER root
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
COPY backend/requirements-dev.txt /tmp/aegis-requirements-dev.txt
RUN python -m pip install -r /tmp/aegis-requirements-dev.txt
# Playwright's bundled installer needs libatomic on arm64 before it can install browser dependencies.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/playwright \
    && rm -rf /var/lib/apt/lists/*
USER appuser

FROM app-base AS runtime
