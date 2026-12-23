"""Celery tasks: thin wrappers that add retries, dead-lettering, metrics and correlation ids to the use cases."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any
from uuid import UUID

from celery import Task
from celery.exceptions import Reject, SoftTimeLimitExceeded
from celery.signals import setup_logging, worker_init, worker_process_init, worker_process_shutdown, worker_ready
from prometheus_client import CollectorRegistry, multiprocess, start_http_server
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.container import Container, build_container, utc_now
from app.domain.errors import FraudPlatformError
from app.infrastructure.db.repositories import purge_expired
from app.infrastructure.messaging.outbox import CeleryPublisher, relay_outbox
from app.observability import metrics
from app.observability.context import correlation_id as correlation_id_var
from app.observability.logging import configure_logging
from app.observability.tracing import configure_tracing
from app.workers.celery_app import DEAD_QUEUE, celery_app

logger = logging.getLogger(__name__)


class _Runtime:
    """One event loop and one container per worker process, reused by all its tasks.

    Prefork processes run one task at a time. A small, long-lived loop keeps database connections pooled, which a
    fresh ``asyncio.run`` per task would not. It is created after the fork, because connections must not cross it.
    """

    def __init__(self) -> None:
        self._runner: asyncio.Runner | None = None
        self._container: Container | None = None

    @property
    def container(self) -> Container:
        if self._container is None:
            self._container = build_container(get_settings(), pool_size=2)
        return self._container

    def run[T](self, work: Coroutine[Any, Any, T]) -> T:
        if self._runner is None:
            self._runner = asyncio.Runner()
        try:
            return self._runner.run(work)
        except SoftTimeLimitExceeded:
            # The signal interrupted the loop half-way. Start clean, or the next task would resume the leftovers.
            self._runner.close()
            self._runner = self._container = None
            raise

    def close(self) -> None:
        if self._runner is not None:
            if self._container is not None:
                self._runner.run(self._container.close())
            self._runner.close()
        self._runner = self._container = None


runtime = _Runtime()


@setup_logging.connect
def _setup_logging(**_: Any) -> None:
    configure_logging(get_settings().log_level)


@worker_init.connect
def _declare_dead_letter_queue(**_: Any) -> None:
    """Without a queue behind the exchange, the broker would silently drop dead-lettered messages."""
    with celery_app.connection_for_write() as connection:
        connection.ensure_connection(max_retries=30, interval_start=1, interval_max=5)
        DEAD_QUEUE(connection.default_channel).declare()


@worker_process_init.connect
def _start_process(**_: Any) -> None:
    configure_tracing("fraud-worker", get_settings().otlp_endpoint, runtime.container.engine.sync_engine)


@worker_process_shutdown.connect
def _stop_process(pid: int | None = None, **_: Any) -> None:
    runtime.close()
    if pid is not None and "PROMETHEUS_MULTIPROC_DIR" in os.environ:
        multiprocess.mark_process_dead(pid)


@worker_ready.connect
def _serve_metrics(**_: Any) -> None:
    if "PROMETHEUS_MULTIPROC_DIR" in os.environ:
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        start_http_server(9100, registry=registry)


def backoff(attempt: int, maximum: int) -> int:
    """Exponential backoff with full jitter, so failed tasks do not all come back at the same moment."""
    return random.randint(1, max(1, min(maximum, 2 ** (attempt + 1))))  # noqa: S311  # nosec B311


class ReliableTask(Task):  # type: ignore[misc]
    """Bounded retries for unexpected errors, then the dead-letter queue. Domain errors are not worth retrying."""

    abstract = True
    # ``correlation_id`` is consumed by ``__call__`` and is not in the task's own signature. With Celery's argument
    # check switched on, every retry would be refused because of it.
    typing = False

    def __call__(self, *args: Any, correlation_id: str = "-", **kwargs: Any) -> Any:
        token = correlation_id_var.set(correlation_id)
        started = time.perf_counter()
        outcome = "succeeded"
        try:
            return self.run(*args, **kwargs)
        except FraudPlatformError as exc:
            outcome = "dead_lettered"
            logger.error("task_rejected", extra={"task_name": self.name, "error": exc.code})
            raise Reject(exc.code, requeue=False) from exc
        except Exception as exc:
            settings = get_settings()
            attempt = self.request.retries
            details = {"task_name": self.name, "attempt": attempt + 1, "error": type(exc).__name__}
            if attempt < settings.task_max_retries:
                outcome = "retried"
                logger.warning("task_retry", extra=details)
                raise self.retry(
                    exc=exc,
                    countdown=backoff(attempt, settings.task_backoff_max_seconds),
                    max_retries=settings.task_max_retries,
                ) from exc
            outcome = "dead_lettered"
            logger.exception("task_dead_lettered", extra=details)
            self.give_up(**kwargs)
            raise Reject(type(exc).__name__, requeue=False) from exc
        finally:
            metrics.TASKS.labels(task=self.name, outcome=outcome).inc()
            metrics.TASK_DURATION.labels(task=self.name).observe(time.perf_counter() - started)
            correlation_id_var.reset(token)

    def give_up(self, **kwargs: Any) -> None:
        """Hook that runs once, after the last retry."""


class ChunkTask(ReliableTask):
    abstract = True

    def give_up(self, **kwargs: Any) -> None:
        batch_id, start, end = kwargs["batch_id"], kwargs["start"], kwargs["end"]
        try:
            runtime.run(runtime.container.process_chunk.give_up(UUID(batch_id), start, end, "retries_exhausted"))
        except Exception:
            # Most likely the database is still down. The maintenance task closes the batch later.
            logger.exception("give_up_failed", extra={"batch_id": batch_id})


@celery_app.task(base=ReliableTask, name="fraud.generate_alert")
def generate_alert(transaction_id: str) -> None:
    created = runtime.run(runtime.container.generate_alert(UUID(transaction_id)))
    logger.info("alert_processed", extra={"transaction_id": transaction_id, "alert_created": created})


@celery_app.task(base=ChunkTask, name="fraud.process_chunk")
def process_chunk(batch_id: str, start: int, end: int) -> None:
    runtime.run(runtime.container.process_chunk(UUID(batch_id), start, end))
    logger.info("chunk_processed", extra={"batch_id": batch_id, "start": start, "end": end})


# Scheduled tasks are not retried: the next run does the same work.


@celery_app.task(name="fraud.relay_outbox")
def relay() -> None:
    runtime.run(_relay(runtime.container))


async def _relay(container: Container) -> None:
    publisher = CeleryPublisher(celery_app)
    for _ in range(10):  # bounded, so one run cannot hold its worker for ever
        if await relay_outbox(container.engine, publisher) < 100:
            break
    async with container.uow() as uow:
        metrics.OUTBOX_PENDING.set(await uow.outbox.pending())
        metrics.BATCH_BACKLOG.set(await uow.batches.pending_items())


@celery_app.task(name="fraud.maintenance")
def maintenance() -> None:
    runtime.run(_maintain(runtime.container))


async def _maintain(container: Container) -> None:
    timeout = timedelta(minutes=container.settings.batch_timeout_minutes)
    stuck = await container.process_chunk.fail_stuck(timeout)
    async with AsyncSession(container.engine) as session, session.begin():
        removed = await purge_expired(session, now=utc_now())
    logger.info("maintenance_done", extra={"stuck_batches": stuck, "rows_removed": removed})


@celery_app.task(name="fraud.analyse_drift")
def analyse_drift() -> None:
    report = runtime.run(runtime.container.analyse_drift())
    if "psi" in report:
        metrics.ML_DRIFT.set(report["psi"])
    logger.info("drift_report", extra={"report": report})
