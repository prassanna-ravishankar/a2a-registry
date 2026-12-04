FROM python:3.11-slim

WORKDIR /app

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Copy dependency files
COPY pyproject.toml uv.lock ./

# Install dependencies
RUN uv sync --frozen --no-dev --no-install-project

# All entrypoints (API, admin, worker and migrations) use this locked environment.
ENV PATH="/app/.venv/bin:$PATH"

# Copy application code
COPY app ./app
COPY migrations ./migrations
COPY worker.py run.py admin_app.py run_admin.py ./

# Expose port
EXPOSE 8000

# Run API server by default
CMD ["python", "run.py"]
