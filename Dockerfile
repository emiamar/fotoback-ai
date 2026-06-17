# ── Stage 1: install dependencies (cached layer — only rebuilds when requirements.txt changes) ──
# Target platform matches ECS task definition (ARM64 / Graviton).
# Always build with: docker build --platform linux/arm64 ...
FROM --platform=linux/arm64 python:3.12-slim AS deps

WORKDIR /build

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt


# ── Stage 2: lean runtime image ──────────────────────────────────────────────────────────────────
FROM --platform=linux/arm64 python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

# Copy only the installed packages from the build stage (no pip / build tools in runtime layer)
COPY --from=deps /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=deps /usr/local/bin /usr/local/bin

# Copy application source
COPY app/ ./app/

# Run as non-root (security best practice)
RUN adduser --disabled-password --no-create-home appuser \
 && chown -R appuser:appuser /app
USER appuser

# One-shot batch job — no EXPOSE, no health-check server
# ECS Fargate runs this container to completion then stops it.
# S3_BUCKET and S3_FOLDER_PATH are injected at run time via --overrides.
ENTRYPOINT ["python", "-m", "app.main"]
