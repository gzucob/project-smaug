FROM ghcr.io/astral-sh/uv:0.12.2 AS uv
FROM mongo:8.0@sha256:4a4ab5d4834207389e0d7270fac988e21ffedccecba77991a552f755df229907 AS mongo-tools
FROM python:3.13-slim-trixie AS builder
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable
COPY scripts/code_digest.py ./scripts/
COPY alembic ./alembic
RUN python scripts/code_digest.py > /app/code_digest

FROM python:3.13-slim-trixie
ARG APPLICATION_COMMIT=unknown
LABEL org.opencontainers.image.source="https://github.com/gzucob/project-smaug" \
    org.opencontainers.image.licenses="Apache-2.0"
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    SMAUG_APPLICATION_COMMIT=$APPLICATION_COMMIT
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/code_digest /app/code_digest
COPY --from=mongo-tools /usr/bin/mongorestore /usr/local/bin/mongorestore
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgssapi-krb5-2 postgresql-client-17 \
    && rm -rf /var/lib/apt/lists/* \
    && mongorestore --version && pg_restore --version && psql --version
COPY LICENSE alembic.ini ./
COPY alembic ./alembic
RUN mkdir -p /data/sources /data/cache/cvm /data/cache/b3
CMD ["uvicorn", "smaug.entrypoints.api:app", "--host", "0.0.0.0", "--port", "8000"]
