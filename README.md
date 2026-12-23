# Fraud Detection API

Scores payments in real time with configurable rules, raises alerts, and lets analysts work cases. A machine-learning
model can be added, but it is optional and can never overrule the rules.

```
 client ──► FastAPI ──► PostgreSQL ◄──────────────┐
              │        (data + outbox)            │
              ▼               │ relay (every 2 s) │
            Redis             ▼                   │
     (rule cache, limits)  RabbitMQ ──► Celery workers: alerts │ bulk
                              └──► dead-letter queue
```

## Start it

You need Docker with Compose.

```bash
cp .env.example .env
docker compose up --build --wait
docker compose exec -e FRAUD_USER_PASSWORD=local-password-123 api python -m app.cli create-user admin --roles admin
docker compose exec api python -m app.cli seed-rules --activate
```

Open <http://localhost:8000/docs>, choose **Authorize** and sign in. To check the whole flow at once:

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
FRAUD_USER_PASSWORD=local-password-123 python scripts/smoke_test.py
```

The same with `make` (run it without a target to see everything it can do):

```bash
make setup                   # .venv, dependencies, and .env with random keys
make up seed-stack smoke     # start the stack, add the user and the rules, check the whole flow
make down                    # stop and keep the data; `make clean-data` deletes it
```

If a port is already taken, change the `HOST_PORT_*` values in `.env`, and the URLs above them to match.

## Test it

```bash
make test-unit    # seconds, needs nothing
make test         # everything, needs Docker (starts PostgreSQL, Redis and RabbitMQ by itself)
make check        # lint, security, secrets, Helm and all tests with an 85% coverage minimum
make scan-image   # vulnerabilities in the image
make sonar        # tests, then a scan with a local SonarQube on http://localhost:9001 (about 3 GB of memory)
```

`make sonar` signs in to the local SonarQube as `admin` / `admin`. After changing that password, set `SONAR_TOKEN` or
`SONAR_PASSWORD`. With `sonar-scanner` installed it is much faster on Apple silicon than with the Docker image.

## Endpoints

| Method and path (`/api/v1`) | Role | Purpose |
|---|---|---|
| `POST /auth/token` | – | Sign in |
| `POST /transactions` | ingestor | Store and score one payment ¹ |
| `POST /transactions/bulk` | ingestor | Queue up to 500 payments ¹ |
| `GET /transactions/bulk/{id}` | ingestor (own), analyst | Batch progress |
| `GET /transactions/{id}` | ingestor (own), analyst | Payment with its assessment |
| `POST /fraud/score` | ingestor, analyst, rule_admin | Score without storing |
| `POST /fraud/rules` | rule_admin | New rule or new version, as a draft ¹ |
| `POST /fraud/rules/{id}/activate`, `/deactivate` | rule_admin | Switch a version on or off |
| `GET /fraud/rules`, `/fraud/rules/{id}/history` | analyst, rule_admin | Rules and their audit trail |
| `GET /fraud/alerts` | analyst | Alerts, with filters and pages |
| `POST /fraud/cases` | analyst | Open a case from alerts ¹ |
| `GET /fraud/cases/{id}` | analyst | Read a case |
| `POST /fraud/cases/{id}/investigate`, `/resolve` | analyst | Move the case forward |

¹ needs an `Idempotency-Key` header. `admin` may do everything.

## Where things are

| Path | Holds |
|---|---|
| `app/domain` | Rules, decision policy, case lifecycle. Pure Python |
| `app/application` | Use cases, and the interfaces they need |
| `app/infrastructure` | PostgreSQL, Redis, outbox, model loading |
| `app/api`, `app/workers` | HTTP and Celery entry points |
| `ml` | Export of training data, training, evaluation |
| `deploy`, `monitoring`, `.github` | Helm, Kubernetes, dashboards, CI |

## Documentation

- [Build guide](docs/BUILD_GUIDE.md): build the project yourself, step by step
- [Design](docs/DESIGN.md): requirements, lifecycles, delivery guarantees, failure behaviour
- [Runbook](docs/RUNBOOK.md): deployment, rollback, models, queues, incidents
- [Review](docs/REVIEW.md): what was found, what is still open, scores
