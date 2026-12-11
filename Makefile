.PHONY: help clean setup start upgrade lint test eval
.DEFAULT_GOAL := help

help: ## Show helper
	@echo "Usage: make <command>"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-25s\033[0m %s\n", $$1, $$2}'

clean: ## Clean build files and dependencies
	@echo "Cleaning..."
	docker compose down

	@echo "Removing python environment..."
	@find . -type d -name "__pycache__" -prune -print -exec rm -rf {} +
	@find . -type d -name ".pytest_cache" -prune -print -exec rm -rf {} +
	@find . -type d -name ".ruff_cache" -prune -print -exec rm -rf {} +
	@find . -type d -name ".venv" -prune -print -exec rm -rf {} +
	@find . -type f -name "server.log" -prune -print -exec rm -r {} +

	@echo "Clean cache all..."
	cd apps/server && \
		uv cache clean

setup: ## Create the local venv, install the server dependencies and the git hooks
	@echo "Setting up server..."
	cd apps/server && \
		uv venv --clear && \
		uv sync --no-cache
	uvx pre-commit install

start: ## Build and start the development container
	@echo "Start dev environment..."
	docker compose up -d --build

upgrade: ## Upgrade the locked server dependencies (Renovate does it weekly)
	cd apps/server && \
		uv lock --upgrade

lint: ## Lint, format, type check the code and check the import contracts
	@echo "Linting code..."
	cd apps/server && \
		uv run ruff check --fix && \
		uv run ruff format && \
		uv run mypy && \
		uv run lint-imports

test: ## Run the server tests
	@echo "Running tests..."
	cd apps/server && \
		uv run pytest

eval: ## Check the prompts' replies on evals/docs (calls the LLM of .env, else of the environment)
	cd apps/server && \
		uv run $(if $(wildcard .env),--env-file ../../.env) python -m evals.run
