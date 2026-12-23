# Principal engineer review

Written by the author of the code (Claude), so treat it as a self-review, not as an independent one.

## Found and fixed

| # | Severity | Problem | Impact | Fix | Regression test |
|---|---|---|---|---|---|
| 1 | Critical | Celery checked the arguments of retried tasks and refused the extra `correlation_id` | No task was ever retried: one short database outage would have dead-lettered every running task | `typing = False` in `ReliableTask` | `test_poison_item_is_retried_then_dead_lettered…` |
| 2 | High | A log call used the reserved field name `created` | Every alert task crashed after its work was done | Field renamed | `test_success_runs_the_use_case…` |
| 3 | High | One item that raised an error stopped its whole chunk | Up to 49 good payments were not scored | Go on, fail at the end; stop after three errors in a row | same as 1 |
| 4 | High | Card-number check on ids rejected any number that passes the Luhn check | About 10% of ordinary 16-digit references would be refused, seemingly at random | Check removed; notes and logs are still masked | – |
| 5 | Medium | The image relied on the base image for time-zone data | Nothing starts on a base image without it | `tzdata` pinned | Smoke test |

## Checked, with evidence

| Topic | Evidence |
|---|---|
| Velocity limit under parallel requests | 12 at once, limit 5: exactly 7 declined. Fails without the customer lock |
| Idempotency | 20 simultaneous identical requests create one payment |
| Duplicate delivery | Every chunk delivered twice, every item scored once |
| Killed workers | `kill -9` three times during a batch of 500: all processed once (by hand, not in the suite) |
| Personal data | A test reads six tables and finds no raw id |
| Rules and model kept apart | A low model score cannot soften a decision; import rules are tested |
| Event loop | Hashing and inference run in threads; Ruff's `ASYNC` rules are on |

## Still open

| # | Severity | Problem | Impact | Remedy | Test to add |
|---|---|---|---|---|---|
| A | Medium | Rate limits, also for sign-in, are not enforced while Redis is down | Password guessing is only slowed by the hashing cost | Second limit at the ingress | Sign-in with Redis stopped |
| B | Medium | Tokens cannot be revoked | A disabled user keeps access for up to 15 minutes | Shorter lifetime, or a deny-list by `jti` | Disabled user is refused |
| C | Medium | One person can write and activate a rule | A mistake or an insider can switch off detection. It is audited, not prevented | Require a second person | Author cannot activate |
| D | Medium | Payments under review already change the customer's baseline | Fraud below the decline limit slowly becomes "normal" | Learn after the case is resolved | Baseline after a confirmed fraud |
| E | Medium | Payments and audit events grow without limit | Slower queries, and possibly a retention violation | Partition by month, drop old partitions | Retention job |
| F | Medium | The network policy accepts connections to the pods from the whole cluster | `/metrics` is readable by other workloads | Limit it to the ingress and monitoring namespaces | Policy test |
| G | Low | The pseudonym key cannot be rotated | A leak means starting profiles again | Store a key version with each pseudonym | Two active keys |
| H | Low | A trace ends at the outbox | Request and task are linked by correlation id only | Store the trace context in the outbox | Span parent |
| I | Low | The scheduler is a single pod | A few seconds of delay for alerts when it restarts | Accept, or run the relay as its own process | – |

## Not verified

These need something that was not available where this was built: Docker Hub, GitHub's runners and a cluster.
The image, Compose, Testcontainers, Helm, Trivy, Gitleaks and SonarQube were verified on 2026-12-23 (macOS, arm64).

- The workflows have not run on GitHub. They pass actionlint, and all inputs, secrets and permissions match the
  platform repository at `v1`.
- Semgrep ran with its public rules, not with the exact `p/default` pack.
- The chart passes `helm lint --strict` and renders. It has not been installed, and `dev-dependencies.yaml` has not been applied.

## Performance

One API process, with PostgreSQL, Redis, RabbitMQ, two workers and the load generator on the same **two** CPU cores,
six active rules, mock model in shadow mode, 2,500 requests each:

| Parallel clients | Requests/s | p50 | p95 | p99 |
|---|---|---|---|---|
| 1 | 61 | 16 ms | 21 ms | 30 ms |
| 20 | 63 | 299 ms | 471 ms | 585 ms |

So one process on this machine was saturated at about 60 requests per second, and beyond that requests queue. The
150 ms target holds only below that point. Measure on your own hardware, and plan the number of pods accordingly.

## Scores

| Area | /10 | Why not more |
|---|---|---|
| Architecture | 8 | Some routes repeat the idempotency wiring |
| Security | 7 | A, B, C, F |
| Reliability | 8 | Failure paths are tested, a long outage under load is not |
| Performance | 6 | Modest throughput per process, no test at realistic scale |
| Maintainability | 8 | – |
| Production readiness | 6 | Never deployed. Open items C to F, and everything under "Not verified" |
