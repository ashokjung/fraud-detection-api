"""Prometheus metrics. Labels only ever hold bounded values: no ids, no customer data."""

from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter("fraud_http_requests_total", "HTTP requests", ["method", "route", "status"])
LATENCY = Histogram(
    "fraud_http_request_duration_seconds",
    "HTTP request duration",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.25, 0.5, 1, 2.5, 5),
)
DECISIONS = Counter("fraud_decisions_total", "Scoring decisions", ["decision"])
RULE_HITS = Counter("fraud_rule_hits_total", "Rule matches", ["rule"])
RULE_FAILURES = Counter("fraud_rule_failures_total", "Rules that raised or ran out of time")
ML_REQUESTS = Counter("fraud_ml_requests_total", "Model calls", ["status"])
ML_DRIFT = Gauge("fraud_ml_score_psi", "Population stability index of model scores", multiprocess_mode="mostrecent")
RATE_LIMITED = Counter("fraud_rate_limited_total", "Requests rejected by the rate limiter", ["scope"])
REDIS_ERRORS = Counter("fraud_redis_errors_total", "Redis errors that were tolerated", ["operation"])
TASKS = Counter("fraud_tasks_total", "Task results", ["task", "outcome"])
TASK_DURATION = Histogram("fraud_task_duration_seconds", "Task duration", ["task"])
OUTBOX_PENDING = Gauge("fraud_outbox_pending", "Messages waiting to be published", multiprocess_mode="mostrecent")
BATCH_BACKLOG = Gauge("fraud_batch_backlog_items", "Bulk items not processed yet", multiprocess_mode="mostrecent")
