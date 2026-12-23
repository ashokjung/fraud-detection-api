# Design

## Requirements

**Functional:** ingest payments one by one or in bulk; score them with configurable, versioned rules; explain every
decision; raise alerts; investigate and resolve cases; optionally consult a model.

**Non-functional** (targets, to be confirmed with a load test on your own infrastructure):

| Quality | Target |
|---|---|
| Latency of `POST /transactions` | p95 below 150 ms |
| Time budget for all rules | 50 ms |
| Time budget for the model | 100 ms, then the rules decide alone |
| Alert after a suspicious payment | within 5 seconds in normal operation |
| Lost or duplicated payments and alerts | none |
| Explainability | every decision lists its reasons, rule versions and model version |

## Rules and model are different things

| | Rules | Model |
|---|---|---|
| Result | Points, 0 to 100, a sum of weights. **Not a probability** | Number between 0 and 1 |
| Same input, same result | Always | For one model version |
| Changed by | A new rule version, active at once | A new artifact and a deployment |
| If it fails | Decision is at least *review* | Ignored and recorded as `unavailable` |
| May decide | Approve, review, decline | At most turn *approve* into *review* |

Below 30 points a payment is approved, from 30 reviewed, from 70 declined (`FRAUD_REVIEW_AT`, `FRAUD_DECLINE_AT`).

| Rule type | Matches when |
|---|---|
| `amount_threshold` | The amount reaches a limit in one currency |
| `velocity` | Too many payments, or too much money, in a time window |
| `unusual_geography` | The country is listed, or new for an established customer |
| `merchant_category` | The category is listed |
| `device_channel` | The channel is listed and/or the device is new |
| `baseline_deviation` | The amount is far above the customer's own average |

## Lifecycles

```
payment   received → assessed (approve │ review │ decline)      assessments are never changed
rule      draft → active ⇄ inactive                             one active version per rule
alert     open → in_case → closed
case      open → investigating → resolved (confirmed_fraud │ false_positive │ inconclusive)
batch     queued → processing → completed │ completed_with_errors
```

## Event flow

```
API  ── one database transaction ──►  payment + assessment + profile + outbox message
relay (every 2 s)  ── outbox ──►  RabbitMQ  ──►  worker  ── unique per payment ──►  alert
```

The API never talks to RabbitMQ. If it did, a crash between the commit and the publish would lose the alert. With the
outbox the message is committed together with the payment and published afterwards.

## Delivery guarantees

Messages are delivered **at least once**, so every task has to tolerate being run twice.

| Where a duplicate can come from | What stops it |
|---|---|
| Client repeats a request | `Idempotency-Key`: stored in the same transaction as the result, which is replayed |
| Same payment under a new key | Unique `(client, external_id)`: 409 |
| Relay crashes after publishing | Tasks are idempotent |
| Worker dies in the middle of a chunk | Each item is locked, and skipped if it is already finished |
| Alert task runs twice | Unique alert per payment |

**Retries:** five, with exponential backoff, jitter and a ceiling of five minutes, then the dead-letter queue. Domain
errors are not retried. The broker itself dead-letters a message that keeps killing its worker, after five deliveries.

**Backpressure:** 1 MB per request, 500 items per batch, 50 items per task, one task at a time per process, and a full
backlog (50,000 items) is answered with 503 and `Retry-After`. The backlog limit is soft: simultaneous uploads can
exceed it by the size of one batch each.

## Async boundaries

| Work | Runs in |
|---|---|
| Database, Redis | Event loop, with async drivers |
| Rules | Event loop: pure arithmetic, and bounded in number |
| Password hashing | Thread |
| Model inference | Its own small thread pool; calls are refused while it is full |
| Publishing to RabbitMQ | Worker only |
| Celery tasks | Synchronous, each process with one event loop that is reused |

A session belongs to one unit of work and is never shared between tasks. Routes commit explicitly **before** they
answer: cleaning up after the response could tell a client "saved" when the commit then fails.

## When something breaks

| Failure | What happens |
|---|---|
| PostgreSQL down | 503 with `Retry-After`; pods leave the load balancer; nothing is half-saved |
| Redis down | Rules come from the database, rate limits are not enforced, a metric counts it |
| RabbitMQ down | Payments are scored as usual; alerts and batches wait in the outbox |
| Worker killed | The message is delivered again |
| Model slow, broken or missing | The rules decide; the assessment says `unavailable` |
| A rule raises an error | Reported in the assessment; the payment goes to review at least |
| One bad item in a batch | The others are processed; it is reported as failed |

## Personal data

- Customer and device ids are replaced by a keyed hash **before** anything is stored, also in the queue and in
  idempotency records. This is pseudonymisation: the data is still personal data under laws such as GDPR and India's
  DPDP Act.
- There is no field for a card number. Card numbers and e-mail addresses in notes and logs are masked.
- `external_id` and `merchant_id` are stored as sent. Clients must not put personal data in them.

| Data | Kept for |
|---|---|
| Idempotency keys | 2 days |
| Published outbox messages | 7 days |
| Finished batches | 30 days |
| Payments, assessments, cases, audit events | Not deleted automatically: your legal retention period decides |

## Known limits

- Amounts have two decimals, so currencies with three (KWD, BHD) are not supported.
- Nothing is converted between currencies: amount rules apply to one currency each.
- `occurred_at` comes from the client. A payment that arrives late is only compared with payments before it.
