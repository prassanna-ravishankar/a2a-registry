# A2A Registry - Development Commands
# Install just: https://github.com/casey/just

# List available commands
default:
    @just --list

# Install every dependency tree
setup:
    cd cloudflare && npm ci
    cd website && npm ci
    uv sync --extra dev

# Apply local D1 migrations and seed the contract agent
db-setup:
    cd cloudflare && npm run db:migrate
    cd cloudflare && npm exec -- wrangler d1 execute DB --local --file contract/local-agent.sql

# Run the registry Worker locally
dev-worker:
    cd cloudflare && npm run dev -- --ip 127.0.0.1 --port 8767

# Run the website dev server
dev-frontend:
    cd website && npm run dev

# Build the static site from local D1 into the site Worker's assets
build-site:
    cd cloudflare && npm run build:website

# Typecheck and test the Workers
test-worker:
    cd cloudflare && npm run typecheck && npm test

# Test the website helpers
test-frontend:
    cd website && npm test

# Test the operator scripts
test-tools:
    uv run --extra dev pytest

# Test PostgreSQL freeze and recovery (needs TEST_DATABASE_URL)
test-recovery:
    cd cloudflare/scripts && uv run --locked --project ../.. python -B -m unittest test_full_transfer test_final_delta test_reverse test_reverse_recovery test_shadow test_public_parity test_site_parity

# Read the live registry with the Python SDK
test-sdk:
    cd client-python && uv run --locked --extra dev pytest tests/

# Lint the operator scripts
lint-tools:
    uv run --extra dev ruff check scripts
