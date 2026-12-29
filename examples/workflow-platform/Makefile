.PHONY: format lint test tests test-e2e type typecheck help

.DEFAULT_GOAL := help

.EXPORT_ALL_VARIABLES:
UV_FROZEN = true

######################
# TESTING AND COVERAGE
######################

# Define a variable for the test file path.
TEST_FILE ?= tests/unit_tests/
COV_ARGS ?= --cov=workflow_platform --cov-report=term-missing
PYTEST_EXTRA ?=

test: ## Run unit tests
test tests:
	uv run --no-sync --group test pytest -n auto -vvv $(PYTEST_EXTRA) --disable-socket --allow-unix-socket $(TEST_FILE) \
		$(COV_ARGS)

test-e2e: ## Run headless Playwright cross-track E2E (fails instead of skipping when prerequisites are missing)
	WORKFLOW_PLATFORM_REQUIRE_E2E=1 uv run --no-sync --group test pytest -q -p no:xdist tests/integration_tests/test_cross_track_e2e.py

######################
# LINTING AND FORMATTING
######################

lint: ## Run linters and type checker
lint lint_package lint_tests:
	uv run --no-sync --group test ruff check workflow_platform tests
	uv run --no-sync --group test ruff format workflow_platform tests --diff
	uv run --no-sync --group test ty check workflow_platform

format: ## Run code formatters
format format_diff:
	uv run --no-sync --group test ruff format workflow_platform tests
	uv run --no-sync --group test ruff check --fix workflow_platform tests

type: ## Run type checker
type typecheck:
	uv run --no-sync --group test ty check workflow_platform

######################
# HELP
######################

help: ## Show this help message
	@echo "Usage: make [target] [TEST_FILE=path/to/tests/]"
	@echo ""
	@echo "Targets:"
	@awk 'BEGIN {FS = ":.*##"} /^[a-zA-Z_-]+:.*##/ {printf "  %-20s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
