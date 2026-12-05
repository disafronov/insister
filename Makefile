.DEFAULT_GOAL := help

UV := uv
PYTHON := $(UV) run python
PYTEST := $(UV) run python -m pytest
RUFF := $(UV) run ruff
MYPY := $(UV) run mypy
PIP_AUDIT := $(UV) run pip-audit

.PHONY: help install format lint typecheck test audit build docker-build docker-test all clean

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "%-16s %s\n", $$1, $$2}'

install: ## Install dependencies into the local uv environment
	$(UV) sync --extra dev

format: ## Format code
	$(RUFF) format src tests
	$(RUFF) check --fix src tests

lint: ## Run linters
	$(RUFF) format --check src tests
	$(RUFF) check src tests

typecheck: ## Run static type checks
	$(MYPY)

test: ## Run tests
	$(PYTEST)

audit: ## Audit Python dependencies
	$(PIP_AUDIT)

build: ## Build Python package artifacts
	$(UV) build

docker-build: ## Build the Docker image
	docker build -t insister:local .

docker-test: ## Run Docker integration tests (requires Docker)
	$(PYTEST) -m docker -v

all: lint typecheck test build ## Run the standard validation suite

clean: ## Remove build and cache artifacts
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov dist build src/insister.egg-info
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
