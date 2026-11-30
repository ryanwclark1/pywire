.PHONY: help build test lint format typecheck clean

UV_RUN = uv run --extra dev

help: ## Show this list of targets
	@grep -hE '^[a-zA-Z0-9_-]+:.*##' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*##"}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

build: ## Build Rust extension in development mode with maturin
	$(UV_RUN) maturin develop --locked

test: ## Run test suite with coverage
	$(UV_RUN) pytest

lint: ## Run ruff and cargo clippy linters
	$(UV_RUN) ruff check .
	cargo clippy --all-targets -- -D warnings

format: ## Format Python and Rust source code
	$(UV_RUN) ruff format .
	cargo fmt --all

typecheck: ## Run mypy, stubtest (stubs vs. runtime) and pyright strict
	$(UV_RUN) mypy
	$(UV_RUN) python -m mypy.stubtest pywire --allowlist stubtest-allowlist.txt
	$(UV_RUN) pyright

clean: ## Remove build artifacts, bytecode, and test caches
	cargo clean --target-dir target
	find pywire tests examples scripts -type d -name '__pycache__' -prune -exec rm -r -- {} +
	find pywire tests examples scripts -type f -name '*.pyc' -exec rm -f -- {} +
	rm -rf -- .pytest_cache .ruff_cache .mypy_cache .hypothesis
	rm -f -- .coverage .coverage.* python-cov.xml rust-cov.lcov pywire/*.so
