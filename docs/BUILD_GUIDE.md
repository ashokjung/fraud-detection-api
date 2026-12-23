# Build guide

Nine steps, in the order of the nine prompts. Each one ends with a checkpoint: do not go on until it is green.
You can type the code yourself with this repository as the reference, or copy the files step by step.

**You need** Python 3.12, Docker with Compose, Git, and later a GitHub and a Docker Hub account.
On Windows, use WSL 2; `make` and Celery's worker model both expect Linux.

```bash
mkdir fraud-detection-api && cd fraud-detection-api && git init
python3.12 -m venv .venv && . .venv/bin/activate
# copy requirements*.txt, requirements*.in, pyproject.toml, Makefile, .gitignore
make install
```

`requirements*.in` lists what we want, `requirements*.txt` pins every version. Change the first, then run `make lock`.

---

## Step 1: Domain (prompt 1)

Start with the business rules and no framework at all. Read [DESIGN.md](DESIGN.md) first.

| Write | Why |
|---|---|
| `app/domain/enums.py`, `errors.py` | The vocabulary, and errors that know nothing about HTTP |
| `app/domain/entities.py` | Transaction, rule, assessment, alert, case, batch |
| `app/domain/decision.py` | The only place where rule and model results meet |

Look closely at `Case.investigate` and `Case.resolve`: the lifecycle lives in the entity, so no endpoint can skip a
state. `CustomerProfile.learn` keeps a running average, so scoring never re-reads history.

**Checkpoint:** `pytest tests/unit/test_entities.py`
(also needs `app/domain/drift.py`, `app/domain/rules/`, `app/application/features.py`)

## Step 2: Architecture (prompt 2)

| Write | Why |
|---|---|
| `app/application/ports.py` | What use cases need from the outside, as `Protocol` classes |
| `app/config.py` | All settings from the environment. Refuses to start with weak secrets |
| `app/infrastructure/db/` | Tables, repositories, and one unit of work per transaction |
| `app/container.py` | The one place that connects interfaces to implementations |
| `migrations/` | Schema, as code |

Dependencies point inwards only: `api → application → domain`. A test enforces it.

```bash
cp .env.example .env
docker compose up -d --wait postgres redis rabbitmq
alembic upgrade head
```

When you change `models.py` later: `alembic revision --autogenerate -m "what changed"`, then read the result before
you run it. The first migration also holds a hand-written trigger that makes the audit table append-only.

**Checkpoint:** `alembic check` says there is nothing to do, and `pytest tests/unit/test_architecture.py` passes.

## Step 3: REST API (prompt 3)

| Write | Why |
|---|---|
| `app/api/v1/schemas.py` | Request and response models. Unknown fields are rejected |
| `app/api/errors.py` | One error format for everything |
| `app/api/middleware.py` | Correlation id, access log, metrics, body size limit |
| `app/application/idempotency.py` | A repeated request gets the first answer |
| `app/application/transactions.py`, `cases.py` | The use cases |
| `app/api/v1/*.py`, `app/main.py` | Thin routes |

The order inside `POST /transactions` matters, all in one database transaction: claim the idempotency key → lock the
customer → insert → score → save → commit. Each part is there because a test failed without it.

**Checkpoint:** `pytest tests/unit/test_api_edge.py`, then `make run` and open <http://localhost:8000/docs>.

## Step 4: Rules engine (prompt 4)

| Write | Why |
|---|---|
| `app/domain/rules/params.py` | Typed, bounded parameters for the six rule types |
| `app/domain/rules/evaluators.py` | One pure function per type |
| `app/domain/rules/engine.py` | Order, scoring, limits, failure handling |
| `app/application/rules.py` | Versions, activation, rollback, audit |

Rules are data. There is no `eval`, no regular expression and no expression language, so a rule cannot run code or
loop. To add a type: a parameter class, a function, an entry in `EVALUATORS`, tests. Nothing else changes.

**Checkpoint:** `pytest tests/unit/test_rules.py tests/unit/test_engine_and_decision.py`

## Step 5: Optional model (prompt 5)

| Write | Why |
|---|---|
| `app/application/features.py`, `scoring.py` | Features, and the call with its timeout |
| `app/infrastructure/ml/` | Mock model, scikit-learn loader, bounded thread pool |
| `ml/export.py`, `ml/train.py` | Your data in, a versioned artifact with its metrics out |

`FRAUD_ML_MODE` decides the influence: `off`, `shadow` (record only) or `escalate` (approve may become review). Always
start in shadow mode. **No trained model is included**: the mock is a formula for development, and production refuses
to start with it.

**Checkpoint:** `pytest tests/unit/test_ml.py`

## Step 6: Workers (prompt 6)

| Write | Why |
|---|---|
| `app/infrastructure/messaging/outbox.py` | Messages are stored with the data, then published |
| `app/workers/celery_app.py` | Queues, dead-letter exchange, schedule |
| `app/workers/tasks.py` | Retries with backoff, then the dead-letter queue |
| `app/workers/dlq.py` | Look at dead letters and replay them |

Try it: run `make run` and `make worker` in two terminals, then `python scripts/smoke_test.py`.

**Checkpoint:** `pytest tests/unit/test_tasks.py tests/integration/test_worker.py`. The second starts a real worker on
a real RabbitMQ. Keep it: it found a bug that the mocked tests could not see ([REVIEW.md](REVIEW.md), finding 1).

## Step 7: Security and the full test suite (prompt 7)

| Write | Why |
|---|---|
| `app/security/auth.py` | Tokens, roles, passwords |
| `app/security/pii.py` | Pseudonyms for ids, masking for free text |
| `app/infrastructure/cache/redis.py` | Rate limits and the rule cache |
| `app/cli.py` | Create users, add starter rules |

**Checkpoint:** `make test` passes with at least 85% coverage, and `make lint security` is clean.

## Step 8: Production (prompt 8)

### 8a. Image and local stack

```bash
docker compose up --build --wait
docker compose exec -e FRAUD_USER_PASSWORD=local-password-123 api python -m app.cli create-user admin --roles admin
docker compose exec api python -m app.cli seed-rules --activate
FRAUD_USER_PASSWORD=local-password-123 python scripts/smoke_test.py
docker compose --profile observability up -d      # Grafana on :3000, Prometheus on :9090
```

**Checkpoint:** nine lines that start with `ok`.

### 8b. CI with github-actions-platform

`.github/workflows/ci.yml` calls the reusable workflows in
[ashokjung/github-actions-platform](https://github.com/ashokjung/github-actions-platform):

| Job | Does |
|---|---|
| `ci` → `python-ci.yml@v1` | Ruff, mypy, pytest with a coverage gate, Gitleaks, Semgrep, Trivy, CodeQL, SBOM |
| `extra-checks` | Bandit, pip-audit, Helm lint (not part of the platform) |
| `image` → `docker-build.yml@v1` | Build, scan with Trivy, **then** push to Docker Hub, with SBOM and provenance |

1. On Docker Hub: *Account settings → Personal access tokens*, create one with **Read & Write**.
2. On GitHub, create an empty repository called `fraud-detection-api`.
3. In that repository: *Settings → Secrets and variables → Actions*, add `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`.
4. Push:

   ```bash
   git add . && git commit -m "Fraud detection API"
   git branch -M main
   git remote add origin https://github.com/<you>/fraud-detection-api.git
   git push -u origin main
   ```

| Event | Image tags |
|---|---|
| Pull request from your own branch | `pr-<number>`, `sha-<commit>` |
| Push to `main` | `main`, `latest`, `sha-<commit>` |
| Tag `v1.2.3` | `1.2.3`, `1.2`, `sha-<commit>` |

Pull request images are pushed too. If you do not want that, add `push-pull-requests: false` to the `image` job.
If the platform repository is ever made private, only your own private repositories can call it.

**Checkpoint:** the run is green, and its summary shows `Deploy with: docker.io/<you>/fraud-detection-api@sha256:…`.

### 8c. Kubernetes

Follow [RUNBOOK.md](RUNBOOK.md#first-deployment).

## Step 9: Review (prompt 9)

Read [REVIEW.md](REVIEW.md), then try to break the system yourself. For example: delete the `lock_customer` line in
`app/application/transactions.py` and run `pytest tests/integration/test_transactions.py`. A test that fails when the
safeguard is gone is the proof that the safeguard works.
