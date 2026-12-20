.DEFAULT_GOAL := help
.PHONY: help lint format test typecheck check ci hooks docs docs-doctest docs-examples \
	docs-cli docs-check release release-check

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'
	@echo
	@echo "  release/release-check take VERSION, e.g. make release VERSION=0.18.8"

# Run every gate through the project env, never a bare tool name. A bare
# `pytest`/`mypy` resolves off $$PATH, so whichever interpreter comes first
# runs the gate -- and one without the `test` extra fails ~38 tests with
# `ModuleNotFoundError: No module named 'mcp'` and dies on
# `unrecognized arguments: --cov`. That reads as "the suite is broken" when the
# suite is green in the env that actually has the deps (2944 passed), which is
# a costly thing to believe. Same class of trap as a gate matching zero files:
# the failure describes the environment, not the code. `uv run` pins it to
# .venv and syncs it when stale.
RUN := uv run

lint: ## ruff check (same gate as CI)
	$(RUN) ruff check .

format: ## ruff format --check (same gate as CI)
	$(RUN) ruff format --check .

typecheck: ## mypy over the typed surface
	$(RUN) mypy

test: ## pytest with coverage
	$(RUN) pytest tests/ --cov=pyfsr --cov-report=term-missing

check: lint format typecheck test ## Fast gates (no docs); `make ci` for all of CI

# The docs gates. Kept out of `check` on purpose: a full Sphinx build is
# minutes where the rest of `check` is seconds, and AutoAPI alone is ~70% of
# that. Run `docs-check` before touching anything public-facing.
#
# `-W -n` is the gate pyproject.toml pins the Sphinx floor for: `-n` (nitpicky)
# turns an unresolvable cross-reference into a warning and `-W` turns every
# warning into an error, so a typo'd `:class:` fails the build instead of
# rendering as plain text nobody notices. `-E -a` forces a fresh read + write:
# without it an incremental build skips re-reading unchanged sources and no
# longer re-emits their warnings, so a cached tree can report success on a
# commit CI (which always builds fresh) fails on. That trap has bitten twice.
docs: ## Build the HTML docs under the nitpicky -W -n gate
	$(RUN) sphinx-build -b html -W -n -E -a docs/source docs/build/html

docs-doctest: ## Run the doctests embedded in docs/source
	DOCS_SKIP_AUTOAPI=1 $(RUN) sphinx-build -b doctest -E docs/source docs/build/doctest

docs-examples: ## Fail if a file's {doctest} count dropped below its baseline
	$(RUN) python scripts/check_doc_examples.py --check-floor

docs-cli: ## Lint guide examples: python symbols + CLI flags against the real package/--help
	$(RUN) python scripts/check_doc_examples.py

docs-check: docs docs-doctest docs-examples docs-cli ## Every docs gate

# `ci` runs what pr-tests.yml and docs.yml run, in the same order with the same flags,
# from the uv.lock toolchain (--frozen / --locked). Slow: includes the Sphinx build.
ci: ## Everything CI runs (uv.lock check, lint, format, mypy, tests, docs gates)
	uv lock --check
	uv sync --locked --extra test --extra playbooks --extra docs --group dev
	uv run --frozen ruff check .
	uv run --frozen ruff format --check .
	uv run --frozen mypy
	uv run --no-sync pytest tests/ -q
	$(MAKE) docs-check

hooks: ## Install the pre-push hook (uv lock, ruff, mypy, unit tests, docs gates) into this clone's hooks dir
	@src=.githooks/pre-push; \
	g_raw="$$(git config --global core.hooksPath || true)"; \
	case "$$g_raw" in "~"*) g="$$HOME$${g_raw#\~}";; *) g="$$g_raw";; esac; \
	d="$$(git rev-parse --path-format=absolute --git-common-dir)/hooks"; \
	if [ -n "$$g" ] && { [ "$$d" = "$$g" ] || { [ -d "$$g" ] && [ -d "$$d" ] && [ "$$(cd "$$g" && pwd -P)" = "$$(cd "$$d" && pwd -P)" ]; }; }; then \
		echo "hooks: refusing: $$d is the global core.hooksPath ($$g); this target never writes there" >&2; exit 1; fi; \
	mkdir -p "$$d" && \
	if [ -e "$$d/pre-push" ] && ! cmp -s "$$src" "$$d/pre-push"; then mv "$$d/pre-push" "$$d/pre-push.previous" && echo "hooks: existing pre-push kept as $$d/pre-push.previous"; fi; \
	cp "$$src" "$$d/pre-push" && chmod +x "$$d/pre-push" && echo "pre-push hook installed: $$d/pre-push"


release-check: ## Release preflight only -- changes nothing
	@test -n "$(VERSION)" || { echo "usage: make release-check VERSION=0.18.8" >&2; exit 2; }
	@scripts/release.sh "$(VERSION)" --check

release: ## Preflight, tag, GitHub release, then wait until installable
	@test -n "$(VERSION)" || { echo "usage: make release VERSION=0.18.8" >&2; exit 2; }
	@scripts/release.sh "$(VERSION)"
