# Convenience targets. `make help` lists them. Requires uv (https://docs.astral.sh/uv/).
.DEFAULT_GOAL := help
PY := uv run
PG_URL ?= postgresql://agentops:agentops@127.0.0.1:55432/agentops
REDIS_URL ?= redis://127.0.0.1:56379/0

help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-18s %s\n", $$1, $$2}'

install: ## Install dependencies (dev included)
	uv sync --frozen

lint: ## Ruff (lint + format check) and mypy
	$(PY) ruff check src tests
	$(PY) ruff format --check src tests
	$(PY) mypy src

test: ## Unit + integration + API tests (in-memory)
	$(PY) pytest

test-all: ## Also the PostgreSQL and Redis suites (needs `make up` or running services)
	AGENTOPS_TEST_POSTGRES_URL=$(PG_URL) AGENTOPS_TEST_REDIS_URL=$(REDIS_URL) $(PY) pytest

scenarios: ## Run all simulator scenarios and write reports/scenarios.md
	$(PY) agentops scenarios run

eval: ## Run the evaluation dataset with the quality gate
	$(PY) agentops eval run --gate

demo: ## One incident end to end in the terminal
	$(PY) agentops demo

serve: ## API on http://127.0.0.1:8000 (in-memory unless AGENTOPS_DATABASE_URL is set)
	$(PY) agentops serve

up: ## docker compose: postgres + migrate + api (+ redis)
	AGENTOPS_REDIS_URL=redis://redis:6379/0 docker compose --profile redis up -d --build

down: ## Stop the compose stack
	docker compose --profile redis --profile observability down

.PHONY: help install lint test test-all scenarios eval demo serve up down
