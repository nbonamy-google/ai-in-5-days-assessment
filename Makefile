.PHONY: install lint typecheck test eval run mcp docker-build tf-validate check

install:
	uv sync --extra dev

lint:
	uv run ruff check focus_agent app tests

typecheck:
	uv run mypy focus_agent app

test:
	uv run pytest -v

eval:
	uv run python -m tests.eval.run_evals

eval-live:
	uv run python -m tests.eval.run_evals --live

run:
	uv run uvicorn app.server:app --host 0.0.0.0 --port 8080 --reload

mcp:
	uv run python -m focus_agent.mcp_server.server

docker-build:
	docker build -t focuspulse-adk:local .

tf-validate:
	terraform -chdir=infra/terraform init -backend=false
	terraform -chdir=infra/terraform fmt -check
	terraform -chdir=infra/terraform validate

check: lint typecheck test eval
