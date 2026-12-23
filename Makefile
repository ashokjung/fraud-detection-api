# `make` lists the targets. Typical first run: make setup up seed-stack smoke
.DEFAULT_GOAL := help

# Use the virtual environment when there is one, otherwise whatever is on the PATH (as in CI).
BIN = $(if $(wildcard .venv/bin/python),.venv/bin/,)
PYTHON ?= python3
IMAGE ?= fraud-detection-api:local
CHART := deploy/helm/fraud-detection-api
HELM ?= docker run --rm -v "$(CURDIR)/deploy/helm:/work/deploy/helm:ro" -w /work alpine/helm:latest
TRIVY ?= docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v fraud-trivy-cache:/root/.cache aquasec/trivy:latest
# The local .env holds real keys and is never committed, so it is hidden from the scan.
GITLEAKS ?= docker run --rm -v "$(CURDIR):/src:ro" $(if $(wildcard .env),-v /dev/null:/src/.env:ro) zricethezav/gitleaks:v8.30.1
# Read from .env, so that the smoke and load tests follow a changed port.
API_PORT = $(or $(shell sed -n 's/^HOST_PORT_API=//p' .env 2>/dev/null),8000)
API_URL ?= http://localhost:$(API_PORT)
# Local development only.
FRAUD_USER_PASSWORD ?= local-password-123
export FRAUD_USER_PASSWORD

.PHONY: help venv install env setup build up up-observability down clean-data ps logs seed-stack smoke load \
	migrate seed run worker lint format test-unit test-integration test coverage coverage-unit coverage-integration security scan-secrets scan-image \
	helm-lint sonar sonar-down check lock clean

help:               ## Show this list
	@awk -F ':.*## ' '/^[a-z-]+:.*## / { sub(/ +$$/, "", $$1); printf "  %-18s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

# --- Setup ---
venv:               ## Create .venv (Python 3.12 or newer; choose with PYTHON=python3.12)
	test -x .venv/bin/python || $(PYTHON) -m venv .venv
install:            ## Install everything needed for development
	$(BIN)python -m pip install -r requirements-dev.txt
env:                ## Create .env with random keys, unless it exists
	@test -f .env || { umask 077; sed -e "s/^FRAUD_JWT_KEY=.*/FRAUD_JWT_KEY=$$(openssl rand -hex 32)/" \
		-e "s/^FRAUD_PII_KEY=.*/FRAUD_PII_KEY=$$(openssl rand -hex 32)/" .env.example > .env && echo "Created .env"; }
setup: venv env     ## venv + env + install
	$(MAKE) install

# --- The whole stack in Docker ---
build:              ## Build the image
	docker build -t $(IMAGE) .
up: env             ## Build and start the whole stack
	docker compose up --build --wait
up-observability: env ## The stack with Prometheus and Grafana
	docker compose --profile observability up --build --wait
down:               ## Stop the stack and keep its data
	docker compose --profile observability down
clean-data:         ## Stop the stack and DELETE its data
	docker compose --profile observability down --volumes
ps:                 ## Show the containers
	docker compose --profile observability ps
logs:               ## Follow the logs
	docker compose logs --follow --tail=100
seed-stack:         ## Create the user "admin" and the starter rules in the running stack
	docker compose exec -T -e FRAUD_USER_PASSWORD api python -m app.cli create-user admin --roles admin
	docker compose exec -T api python -m app.cli seed-rules --activate
smoke:              ## End-to-end check of the running stack (after seed-stack)
	$(BIN)python scripts/smoke_test.py --url $(API_URL)
load:               ## Load test of the running stack (after seed-stack)
	$(BIN)python scripts/load_test.py --url $(API_URL)

# --- Without the application containers ---
migrate:            ## Apply the migrations to the database in .env
	$(BIN)alembic upgrade head
seed:               ## Add the starter rules to the database in .env
	$(BIN)python -m app.cli seed-rules --activate
run:                ## API with reload on port 8000
	$(BIN)uvicorn --factory app.main:create_app --reload
worker:             ## One process with every queue and the scheduler, for development
	$(BIN)celery -A app.workers.celery_app worker --beat --queues=fraud.default,fraud.bulk --concurrency=2

# --- Checks ---
lint:               ## Ruff, format check and mypy
	$(BIN)ruff check .
	$(BIN)ruff format --check .
	$(BIN)mypy .
format:             ## Fix formatting and simple lint findings
	$(BIN)ruff check --fix .
	$(BIN)ruff format .
test-unit:          ## Unit tests, no Docker needed
	$(BIN)pytest tests/unit
test-integration:   ## Integration tests; needs Docker or the TEST_* variables
	$(BIN)pytest tests/integration
test:               ## Every test, with coverage; needs Docker or the TEST_* variables
	$(BIN)pytest --cov --cov-report=term-missing
coverage:           ## Every test, with the reports SonarQube reads and an 85% minimum
	mkdir -p reports
	rm -f .coverage.unit .coverage.integration
	$(MAKE) -j2 coverage-unit coverage-integration
	$(BIN)coverage combine .coverage.unit .coverage.integration
	$(BIN)coverage xml -q -o reports/coverage.xml
	$(BIN)coverage report --skip-covered --fail-under=85
coverage-unit coverage-integration: coverage-%:
	COVERAGE_FILE=.coverage.$* $(BIN)pytest tests/$* -q --cov --cov-report= --junitxml=reports/junit-$*.xml
security:           ## Bandit and the dependency audit
	$(BIN)bandit -q -c pyproject.toml -r app ml
	$(BIN)pip-audit -r requirements.txt -r requirements-ml.txt
scan-secrets:       ## Gitleaks (Docker)
	$(GITLEAKS) dir /src -c /src/.gitleaks.toml --redact --no-banner
scan-image: build   ## Trivy: fixable high and critical vulnerabilities in the image (Docker)
	$(TRIVY) image --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 $(IMAGE)
helm-lint:          ## Lint and render the chart (Docker, or HELM=helm)
	$(HELM) lint --strict $(CHART)
	$(HELM) lint --strict $(CHART) -f $(CHART)/values-prod.yaml
	$(HELM) template fraud $(CHART) -f $(CHART)/values-prod.yaml > /dev/null
sonar: coverage     ## Tests, then a scan with a local SonarQube on port 9001 (SONAR_PORT)
	./scripts/sonar.sh
sonar-down:         ## Stop SonarQube and keep its data
	docker compose -f compose.sonar.yml down
check: lint security scan-secrets helm-lint coverage ## Everything CI checks, except the image

# --- Maintenance ---
lock:               ## Refresh the pinned versions (needs uv)
	uv pip compile --upgrade --python-version 3.12 --no-header --no-annotate requirements.in -o requirements.txt
	uv pip compile --upgrade --python-version 3.12 --no-header --no-annotate requirements-ml.in -o requirements-ml.txt
	uv pip compile --upgrade --python-version 3.12 --no-header --no-annotate requirements-dev.in -o requirements-dev.txt
clean:              ## Delete caches and reports
	rm -rf .mypy_cache .pytest_cache .ruff_cache .scannerwork reports .coverage .coverage.*
