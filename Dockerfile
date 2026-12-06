# Stage 1: Base (dependencies and shared)
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base

# Set workdir
WORKDIR /app
COPY core/ ./core/
COPY requirements.lock requirements-postgres.lock ./

# Install dependencies from the hash-pinned locks (see docs/dependencies.md).
# requirements-postgres.lock is the runtime lock plus the PostgreSQL driver.
ARG INSTALL_POSTGRES=false
RUN if [ "$INSTALL_POSTGRES" = "true" ]; then lock=requirements-postgres.lock; \
    else lock=requirements.lock; fi; \
    pip install --no-cache-dir --require-hashes --no-deps -r "$lock"
ENV PYTHONPATH=/app

# Stage 2: worker
FROM base AS worker-stage
COPY worker/ ./worker/

# Run the app
CMD ["python", "-u", "worker/main.py"]

# Stage 3: web
FROM base AS web-stage
COPY web/ ./web/

CMD [ "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000" ]