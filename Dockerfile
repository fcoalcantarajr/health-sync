FROM ghcr.io/astral-sh/uv:0.11-python3.12-bookworm-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_DEV=1 PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --locked --no-install-project
COPY src ./src
RUN uv sync --locked

CMD ["uv", "run", "--no-sync", "python", "-m", "health_sync"]
