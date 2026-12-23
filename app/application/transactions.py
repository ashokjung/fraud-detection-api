from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from app.application.ports import Clock, UnitOfWork, UnitOfWorkFactory
from app.application.scoring import ScoringService
from app.domain.entities import Alert, Assessment, Batch, Transaction
from app.domain.enums import AlertStatus, BatchItemStatus, BatchStatus, Decision
from app.domain.errors import BackpressureError, ConflictError, FraudPlatformError, NotFoundError

GENERATE_ALERT = "fraud.generate_alert"
PROCESS_CHUNK = "fraud.process_chunk"
MAX_ERRORS_IN_A_ROW = 3


@dataclass(slots=True)
class IngestTransaction:
    scoring: ScoringService

    async def __call__(self, uow: UnitOfWork, txn: Transaction) -> Assessment:
        # One customer at a time. Otherwise two parallel payments would each miss the other in the velocity count and
        # overwrite each other's profile update. The lock ends with the transaction.
        await uow.lock_customer(txn.customer_ref)
        if not await uow.transactions.add(txn):
            raise ConflictError(f"Transaction '{txn.external_id}' was already submitted.")
        assessment, profile = await self.scoring.assess(uow, txn)
        await uow.transactions.add_assessment(assessment)
        if assessment.decision is not Decision.DECLINE:
            # Learning from declined payments would let an attacker shift the customer's baseline.
            await uow.profiles.save(profile.learn(txn))
        if assessment.decision is not Decision.APPROVE:
            # Same database transaction as the assessment, so an alert can be neither lost nor invented.
            await uow.outbox.add(GENERATE_ALERT, {"transaction_id": str(txn.id)})
        return assessment


@dataclass(slots=True)
class GenerateAlert:
    uow_factory: UnitOfWorkFactory
    clock: Clock

    async def __call__(self, transaction_id: UUID) -> bool:
        """Create the alert for a transaction. Safe to run any number of times."""
        async with self.uow_factory() as uow:
            txn = await uow.transactions.get(transaction_id)
            assessment = await uow.transactions.get_assessment(transaction_id)
            if txn is None or assessment is None:
                raise NotFoundError(f"Transaction {transaction_id} has no assessment.")
            created = await uow.alerts.add(
                Alert(
                    id=uuid4(),
                    transaction_id=txn.id,
                    customer_ref=txn.customer_ref,
                    score=assessment.rules.score,
                    decision=assessment.decision,
                    status=AlertStatus.OPEN,
                    created_at=self.clock(),
                )
            )
            await uow.commit()
            return created


@dataclass(slots=True)
class SubmitBatch:
    clock: Clock
    chunk_size: int
    max_backlog: int

    async def __call__(
        self, uow: UnitOfWork, items: Sequence[Transaction], submitted_by: str, correlation_id: str
    ) -> Batch:
        backlog = await uow.batches.pending_items()
        if backlog + len(items) > self.max_backlog:
            raise BackpressureError("The bulk backlog is full. Retry later.", retry_after=30)
        batch = Batch(
            id=uuid4(),
            submitted_by=submitted_by,
            status=BatchStatus.QUEUED,
            total=len(items),
            counts={BatchItemStatus.PENDING.value: len(items)},
            created_at=self.clock(),
            correlation_id=correlation_id,
        )
        await uow.batches.add(batch, items)
        for start in range(0, len(items), self.chunk_size):
            end = min(start + self.chunk_size, len(items))
            await uow.outbox.add(PROCESS_CHUNK, {"batch_id": str(batch.id), "start": start, "end": end})
        return batch


@dataclass(slots=True)
class ProcessChunk:
    uow_factory: UnitOfWorkFactory
    ingest: IngestTransaction
    clock: Clock

    async def __call__(self, batch_id: UUID, start: int, end: int) -> None:
        """Process items one database transaction at a time.

        Each item is locked and re-checked first. A redelivered message, or two workers holding the same chunk,
        therefore skips finished items instead of scoring them twice.

        An unexpected error on one item does not hold back the others. The task still fails at the end, so that the
        item is retried. Several errors in a row look like an outage, and then the chunk stops at once.
        """
        first_error: Exception | None = None
        in_a_row = 0
        for position in range(start, end):
            try:
                await self._process_item(batch_id, position)
                in_a_row = 0
            except Exception as exc:
                first_error = first_error or exc
                in_a_row += 1
                if in_a_row >= MAX_ERRORS_IN_A_ROW:
                    break
        if first_error is not None:
            raise first_error
        await self._finalize(batch_id)

    async def _process_item(self, batch_id: UUID, position: int) -> None:
        try:
            async with self.uow_factory() as uow:
                txn = await uow.batches.lock_pending_item(batch_id, position)
                if txn is None:
                    return
                await self.ingest(uow, txn)
                await uow.batches.finish_item(batch_id, position, BatchItemStatus.PROCESSED)
                await uow.commit()
                return
        except ConflictError:
            status, error = BatchItemStatus.DUPLICATE, "external_id was already submitted"
        except FraudPlatformError as exc:
            status, error = BatchItemStatus.FAILED, exc.code
        # Anything else (database down, bug) propagates to the caller.
        async with self.uow_factory() as uow:
            if await uow.batches.lock_pending_item(batch_id, position) is not None:
                await uow.batches.finish_item(batch_id, position, status, error)
                await uow.commit()

    async def give_up(self, batch_id: UUID, start: int, end: int, error: str) -> None:
        """After the last retry: mark what is left as failed, so the batch ends and stops counting as backlog."""
        async with self.uow_factory() as uow:
            await uow.batches.fail_pending(batch_id, start, end, error)
            await uow.commit()
        await self._finalize(batch_id)

    async def _finalize(self, batch_id: UUID) -> None:
        async with self.uow_factory() as uow:
            await uow.batches.finalize_if_done(batch_id, self.clock())
            await uow.commit()

    async def fail_stuck(self, older_than: timedelta, limit: int = 100) -> int:
        """Safety net for chunks that never reached ``give_up``, e.g. when a worker was killed repeatedly."""
        async with self.uow_factory() as uow:
            batches = await uow.batches.stuck(self.clock() - older_than, limit)
        for batch in batches:
            await self.give_up(batch.id, 0, batch.total, "processing_timed_out")
        return len(batches)
