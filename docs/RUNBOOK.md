# Runbook

## First deployment

The chart needs a cluster, PostgreSQL 16 or newer, Redis and RabbitMQ 3.12 or newer. For a throw-away local cluster:

```bash
kind create cluster
kubectl apply -f deploy/k8s/namespace.yaml -f deploy/k8s/dev-dependencies.yaml
kubectl -n fraud-development wait --for=condition=available deployment --all --timeout=180s
```

Create the secret. For anything real, use your own hosts and an operator such as External Secrets instead.

```bash
kubectl -n fraud-development create secret generic fraud-detection-api \
  --from-literal=FRAUD_DATABASE_URL='postgresql+asyncpg://fraud:fraud@postgres:5432/fraud' \
  --from-literal=FRAUD_REDIS_URL='redis://redis:6379/0' \
  --from-literal=FRAUD_BROKER_URL='amqp://fraud:fraud@rabbitmq:5672//' \
  --from-literal=FRAUD_JWT_KEY="$(openssl rand -hex 32)" \
  --from-literal=FRAUD_PII_KEY="$(openssl rand -hex 32)"
```

> Back up `FRAUD_PII_KEY`. With a different key every customer looks new, and all profiles are lost.

Install with the digest from the CI summary:

```bash
helm upgrade --install fraud deploy/helm/fraud-detection-api -n fraud-development \
  --set image.repository=docker.io/<you>/fraud-detection-api --set image.digest=sha256:<digest> --wait
kubectl -n fraud-development exec -it deploy/fraud-api -- python -m app.cli create-user admin --roles admin
kubectl -n fraud-development exec deploy/fraud-api -- python -m app.cli seed-rules --activate
kubectl -n fraud-development port-forward svc/fraud-api 8000:80
```

To deploy from GitHub instead, create the environments `development` and `production`, add a `KUBECONFIG_B64` secret
to each, and start the **Deploy** workflow. Behind an ingress, set `config.FORWARDED_ALLOW_IPS` to its pod network;
otherwise all clients share one login limit.

## Rollback

`helm rollback fraud -n <namespace>` brings back the previous image. It does **not** undo migrations.

## Database migrations

They run as a Helm hook before the new pods start. If one fails, the old version keeps running. Old and new pods run
side by side for a while, so change the schema in steps: add → deploy code that uses it → remove in a later release.
On large tables, create indexes with `postgresql_concurrently=True` in a migration of their own.

## Rules

Activate a new version with `POST /fraud/rules/{id}/activate`. Undo it by activating the previous version. All pods
follow within 30 seconds at most. Try a rule with `POST /fraud/score` first; note that it uses active rules only, so
test drafts in a separate environment.

## Models

1. `python -m ml.export training.csv`, and add confirmed chargebacks and approved payments. Alerts alone are biased.
2. `python -m ml.train training.csv --version 2027-01-a`. Read the test metrics and decide if they are good enough.
3. Copy `models/2027-01-a` to the model volume. Only the release process should have write access to it.
4. Build the image with `INSTALL_ML=true`. Set `modelVolume`, `FRAUD_ML_MODEL_DIR=/models`,
   `FRAUD_ML_BACKEND=sklearn`, `FRAUD_ML_MODEL_VERSION=2027-01-a`, `FRAUD_ML_MODE=shadow`.
5. Compare its scores with resolved cases for a few weeks. Only then consider `escalate`.

**Rollback:** set the previous `FRAUD_ML_MODEL_VERSION`, or `FRAUD_ML_MODE=off`, and deploy.

## Queues

```bash
kubectl exec deploy/fraud-worker-default -- python -m app.workers.dlq list
kubectl exec deploy/fraud-worker-default -- python -m app.workers.dlq replay --limit 50
```

Never delete `fraud.dead` or its exchange: the broker drops dead letters that have nowhere to go.

## Incidents

Every response and log line has a correlation id, and background tasks keep the one of the request that caused them.
Start there.

### API errors
1. `/health/ready` tells you whether the database is reachable.
2. Many `database_unavailable` with a healthy database: the pool is exhausted. Look for slow queries, and check that
   *pods × (pool size + overflow)* stays below PostgreSQL's `max_connections`.
3. Did it start with a deployment? Roll back first, investigate later.

### Slow scoring
1. Compare the p50 and the p95. Both up: more load or a slow database. Only the p95: one very active customer (their
   payments are scored one after another) or lock waits.
2. Check `ix_transactions_velocity` is used: `EXPLAIN` a velocity query.
3. Add API pods. If the model is slow, set `FRAUD_ML_MODE=off`.

### Outbox is growing
Nothing is lost, but alerts are late.
1. Is the `beat` pod running? It must be exactly one.
2. Are the default workers running, and can they reach RabbitMQ?
3. When the cause is fixed, up to 1,000 messages are sent every two seconds.

### Dead-lettered tasks
1. `dlq list`, then search the logs for the correlation id.
2. Fix the cause, then `dlq replay`.
3. Bulk items marked `retries_exhausted` were never scored. Replaying does not help: the client has to send them again
   in a new batch.

### Rules are failing
Affected payments go to review, so analysts will feel it. The log event `rule_failed` names the rule. Deactivate it or
activate its previous version.

### Model drift
A high PSI means that scores are distributed differently than in training. The model is not necessarily wrong. Look for
a change in traffic or a broken feature, compare with resolved cases, then retrain or switch it off.

### Leaked key
- `FRAUD_JWT_KEY`: replace it and restart. Everyone has to sign in again.
- `FRAUD_PII_KEY`: treat it as a data incident. Replacing it orphans all profiles.
