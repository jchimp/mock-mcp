.PHONY: install test run stdio build up chaos down logs smoke calls reset

install:   ## install deps with uv
	uv sync
test:      ## run the in-process test suite
	uv run pytest -q
run:       ## run HTTP server locally on :8000
	uv run mock-mcp --transport http
stdio:     ## run over stdio
	uv run mock-mcp --transport stdio
build:     ## build the Docker image
	docker build -t mock-mcp:latest .
up: build  ## start the clean server on :8000
	mkdir -p logs && docker compose up -d
chaos: build ## start clean (:8000) + chaos (:8001) servers
	mkdir -p logs && docker compose --profile chaos up -d
down:
	docker compose --profile chaos down
logs:
	docker compose logs -f
smoke:     ## smoke-test the server on :8000
	uv run scripts/smoke.py http://localhost:8000/mcp
calls:     ## show the call log
	curl -s localhost:8000/_mock/calls | python3 -m json.tool
reset:     ## clear the call log
	curl -s -X POST localhost:8000/_mock/reset
