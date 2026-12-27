# syntax=docker/dockerfile:1

FROM python:3.13-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

COPY pyproject.toml README.md ./
COPY agentops ./agentops

RUN pip install --upgrade pip && pip install .

FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    PYTHONPATH="/app" \
    PATH="/opt/venv/bin:${PATH}"

# Create dedicated non-root user and group (UID/GID 10001).
RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv

# Copy only required application and declarative config paths (never copy .env or local secrets).
COPY --chown=appuser:appuser pyproject.toml ./
COPY --chown=appuser:appuser agentops ./agentops
COPY --chown=appuser:appuser config ./config
COPY --chown=appuser:appuser environments ./environments
COPY --chown=appuser:appuser bots ./bots
COPY --chown=appuser:appuser infra/Dockerfile.env.tmpl ./infra/Dockerfile.env.tmpl

RUN mkdir -p /app/.agentops /app/outputs && chown -R appuser:appuser /app/.agentops /app/outputs

USER appuser

EXPOSE 8080

# Cloud Run requires listening on the container network interface ($PORT, 0.0.0.0).
# Local execution via agentops/server.py and "agentops serve" defaults strictly to 127.0.0.1.
CMD ["sh", "-c", "exec uvicorn --factory agentops.server:create_app --host 0.0.0.0 --port ${PORT:-8080}"]
