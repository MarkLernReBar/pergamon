.PHONY: install test lint typecheck check serve catalog live-verify expansion journeys docker-build

install:
	uv sync --extra dev

test:
	uv run pytest

lint:
	uv run ruff check src tests

typecheck:
	uv run mypy src

check: lint typecheck test

serve:
	uv run uvicorn pergamon.app:create_app --factory --reload

catalog:
	uv run python scripts/export_checks.py
	uv run python scripts/export_catalog.py
	uv run python scripts/export_explorer.py
	uv run python scripts/export_skills.py

live-verify:
	uv run python scripts/live_verify.py
	uv run python scripts/render_live_report.py

expansion:
	uv run python scripts/verify_expansion.py

journeys:
	uv run python scripts/verify_workflows.py
	uv run python scripts/live_journeys.py
	uv run python scripts/verify_plugin_mcp.py

docker-build:
	docker build -t pergamon:local .
