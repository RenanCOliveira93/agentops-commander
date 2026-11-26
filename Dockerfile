# syntax=docker/dockerfile:1.7
# AgentOps Commander — API / CLI image. Two stages: dependencies are resolved from uv.lock in the builder, the runtime
# image only receives the virtualenv and the application files, and runs as an unprivileged user.

FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# 1) dependencies only (cached layer while the lockfile does not change)
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
# 2) the project itself (installed in editable mode: config/, data/ and src/ live side by side under /app)
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

FROM python:3.12-slim AS runtime
LABEL org.opencontainers.image.title="agentops-commander" \
      org.opencontainers.image.description="Stateful incident-response agent (LangGraph) on a simulated environment" \
      org.opencontainers.image.licenses="MIT"
RUN groupadd --system --gid 10001 agentops && useradd --system --uid 10001 --gid agentops --home /app agentops
WORKDIR /app
COPY --from=builder --chown=agentops:agentops /app /app
COPY --chown=agentops:agentops config ./config
COPY --chown=agentops:agentops data ./data
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    AGENTOPS_LOG_FORMAT=json MLFLOW_DISABLE_AGENT_HINT=1
USER agentops
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"
CMD ["agentops", "serve", "--host", "0.0.0.0", "--port", "8000"]
