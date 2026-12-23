from __future__ import annotations

import logging
from dataclasses import dataclass

from celery import Celery
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.application.ports import TaskPublisher
from app.infrastructure.db.models import OutboxRow

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CeleryPublisher:
    app: Celery

    def publish(self, task: str, payload: dict[str, object], message_id: object, correlation_id: str) -> None:
        self.app.send_task(
            task,
            kwargs={**payload, "correlation_id": correlation_id},
            task_id=str(message_id),
            retry=False,  # the outbox is the retry mechanism
        )


async def relay_outbox(engine: AsyncEngine, publisher: TaskPublisher, limit: int = 100) -> int:
    """Publish waiting messages and mark them as sent.

    Delivery is at-least-once: a crash after publishing but before the commit sends the messages again, which the
    idempotent tasks tolerate. SKIP LOCKED lets several relays run without sending each other's rows.
    """
    async with AsyncSession(engine) as session, session.begin():
        rows = (
            await session.scalars(
                select(OutboxRow)
                .where(OutboxRow.published_at.is_(None))
                .order_by(OutboxRow.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        sent = []
        for row in rows:
            try:
                publisher.publish(row.task, row.payload, row.message_id, row.correlation_id)
            except Exception:
                # Broker trouble. Keep what was sent, leave the rest for the next run.
                logger.exception("outbox_publish_failed", extra={"outbox_id": row.id})
                break
            sent.append(row.id)
        if sent:
            await session.execute(update(OutboxRow).where(OutboxRow.id.in_(sent)).values(published_at=func.now()))
        return len(sent)
