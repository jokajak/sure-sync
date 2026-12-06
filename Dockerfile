# Stage 1: Base (dependencies and shared)
FROM python:3.12-slim AS base

# Set workdir
WORKDIR /app
COPY core/ ./core/
COPY requirements.txt requirements-postgres.txt ./

# Install dependencies
ARG INSTALL_POSTGRES=false
RUN if [ "$INSTALL_POSTGRES" = "true" ]; then \
    pip install --no-cache-dir -r requirements.txt -r requirements-postgres.txt; \
    else pip install --no-cache-dir -r requirements.txt; fi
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