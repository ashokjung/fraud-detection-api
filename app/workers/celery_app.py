"""Celery application: queues, delivery settings and schedule."""

from __future__ import annotations

from celery import Celery
from kombu.entity import Exchange, Queue

from app.config import get_settings

EXCHANGE = Exchange("fraud", type="topic", durable=True)
DEAD_EXCHANGE = Exchange("fraud.dead", type="fanout", durable=True)
DEAD_QUEUE = Queue("fraud.dead", DEAD_EXCHANGE, routing_key="#", queue_arguments={"x-queue-type": "quorum"})

_ARGUMENTS = {
    "x-queue-type": "quorum",
    "x-dead-letter-exchange": DEAD_EXCHANGE.name,
    # A message that keeps killing its worker is dead-lettered by the broker after five deliveries.
    "x-delivery-limit": 5,
}
DEFAULT_QUEUE = Queue("fraud.default", EXCHANGE, routing_key="fraud.default", queue_arguments=_ARGUMENTS)
BULK_QUEUE = Queue("fraud.bulk", EXCHANGE, routing_key="fraud.bulk", queue_arguments=_ARGUMENTS)


def create_celery() -> Celery:
    settings = get_settings()
    app = Celery("fraud", broker=settings.broker_url.get_secret_value(), include=["app.workers.tasks"])
    app.conf.update(
        task_queues=[DEFAULT_QUEUE, BULK_QUEUE],
        task_default_queue=DEFAULT_QUEUE.name,
        task_default_exchange=EXCHANGE.name,
        task_default_exchange_type=EXCHANGE.type,
        task_default_routing_key=DEFAULT_QUEUE.routing_key,
        task_default_queue_type="quorum",
        task_create_missing_queues=False,
        # Bulk work has its own queue and workers, so a large upload cannot delay alerts.
        task_routes={"fraud.process_chunk": {"queue": BULK_QUEUE.name, "routing_key": BULK_QUEUE.routing_key}},
        task_serializer="json",
        accept_content=["json"],
        # Task state lives in PostgreSQL (batch and item status), so no result backend is needed.
        task_ignore_result=True,
        # At-least-once: acknowledge after the work is done and hand the message back if the worker process dies.
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_soft_time_limit=120,
        task_time_limit=150,
        worker_max_tasks_per_child=10_000,
        worker_cancel_long_running_tasks_on_connection_loss=True,
        worker_hijack_root_logger=False,
        broker_connection_retry_on_startup=True,
        broker_transport_options={"confirm_publish": True},
        beat_schedule={
            # ``expires`` stops scheduled runs from piling up while no worker is running.
            "relay-outbox": {"task": "fraud.relay_outbox", "schedule": 2.0, "options": {"expires": 10}},
            "maintenance": {"task": "fraud.maintenance", "schedule": 900.0, "options": {"expires": 600}},
            "analyse-drift": {"task": "fraud.analyse_drift", "schedule": 86_400.0, "options": {"expires": 3_600}},
        },
    )
    return app


celery_app = create_celery()
