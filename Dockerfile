FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends git pst-utils && rm -rf /var/lib/apt/lists/* \
    # Mounted repositories belong to another user id.
    && git config --system safe.directory '*' \
    && useradd --uid 1000 --create-home app && mkdir /data && chown app /data
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH=/app/.venv/bin:$PATH KP_CONFIG=/config/knowledge.toml
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project --no-cache
COPY knowledge_page knowledge_page
RUN uv sync --locked --no-dev --no-editable --no-cache
USER app
EXPOSE 8000
CMD ["kp", "serve", "--host", "0.0.0.0"]
