# syntax=docker/dockerfile:1
FROM python:3.14.7-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock alembic.ini ./
COPY alembic ./alembic
COPY core ./core
COPY api ./api
COPY docker/api/entrypoint.sh ./entrypoint.sh

RUN uv sync --frozen --no-dev --package md-component-registry-api \
    && chmod +x /app/entrypoint.sh

ENV PATH="/app/.venv/bin:$PATH"

ENTRYPOINT ["/app/entrypoint.sh"]
