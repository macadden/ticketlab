# TicketLab developer commands (CLAUDE.md "Commands"). Compatible with GNU Make 3.81 (macOS):
# every target is .PHONY, recipes are plain shell lines, no .ONESHELL, grouped targets or $(file).
# seed, demo and search-init arrive on the days that need them (09-roadmap.md).

COMPOSE = docker compose -f infra/compose.local.yml
# Commit SHA baked into the backend image as the `version` log field (docs/spec/14-logging.md).
GIT_SHA ?= $(shell git rev-parse --short HEAD 2>/dev/null || echo dev)
export GIT_SHA

.PHONY: help up down test test-backend test-lambdas test-frontend lint lint-backend lint-frontend lambdas-deps-check hooks

help:
	@echo "make up                  start the local stack (needs infra/.env, see infra/.env.example)"
	@echo "make down                stop the local stack (volumes are kept)"
	@echo "make test                backend, Lambda and frontend tests"
	@echo "make lint                ruff, mypy (and eslint, tsc once frontend/ exists)"
	@echo "make lambdas-deps-check  Lambda requirements match backend versions"
	@echo "make hooks               install the pre-commit git hook (ruff, gitleaks)"

up:
	$(COMPOSE) up --detach --build --wait

down:
	$(COMPOSE) down

test: test-backend test-lambdas test-frontend

test-backend:
	cd backend && uv run pytest -q

test-lambdas:
	cd lambdas && uv run pytest -q

test-frontend:
	@if [ -f frontend/package.json ]; then cd frontend && npm run test -- --run; else echo "frontend: skipped, no frontend/package.json yet (Day 6)"; fi

lint: lint-backend lint-frontend

lint-backend:
	cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy app

lint-frontend:
	@if [ -f frontend/package.json ]; then cd frontend && npm run lint && npm run typecheck; else echo "frontend: skipped, no frontend/package.json yet (Day 6)"; fi

hooks:
	cd backend && uv run pre-commit install

lambdas-deps-check:
	cd backend && uv run python ../scripts/check_lambda_deps.py
