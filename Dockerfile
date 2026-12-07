# Stage 1: Base (dependencies and shared)
FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base

# Upgrade only the affected packages already in the base image.
# Debian trixie: DSA-6682-1 (OpenSSL) and DSA-6657-1 (zstd).
RUN set -eu; \
    set -- libssl3t64 libzstd1; \
    for package in openssl openssl-provider-legacy; do \
        if [ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null)" = installed ]; then \
            set -- "$@" "$package"; \
        fi; \
    done; \
    apt-get -o APT::Update::Error-Mode=any update; \
    apt-get install -y --no-install-recommends --only-upgrade "$@"; \
    for package do \
        case "$package" in \
            libzstd1) minimum='1.5.7+dfsg-1+deb13u1' ;; \
            *) minimum='3.5.10-1~deb13u1' ;; \
        esac; \
        version="$(dpkg-query -W -f='${Version}' "$package")"; \
        dpkg --compare-versions "$version" ge "$minimum"; \
        printf '%s %s\n' "$package" "$version"; \
    done; \
    rm -rf /var/lib/apt/lists/*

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
COPY worker/ ./worker/

CMD [ "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000" ]