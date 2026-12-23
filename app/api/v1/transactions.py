from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Response

from app.api.deps import PROBLEM_RESPONSES, ContainerDep, IdempotencyKey, request_hash, require
from app.api.v1.schemas import (
    BatchAccepted,
    BatchOut,
    BatchProblemOut,
    BulkIn,
    TransactionIn,
    TransactionOut,
)
from app.application.idempotency import run_once
from app.domain.errors import NotFoundError, ValidationFailedError
from app.observability.context import correlation_id
from app.security.auth import Permission, Principal

router = APIRouter(prefix="/transactions", tags=["transactions"], responses=PROBLEM_RESPONSES)

Writer = Annotated[Principal, Depends(require(Permission.TRANSACTIONS_WRITE))]
Reader = Annotated[Principal, Depends(require(Permission.TRANSACTIONS_READ_ALL, Permission.TRANSACTIONS_READ_OWN))]


def _check_owner(principal: Principal, submitted_by: str, what: str) -> None:
    # 404 rather than 403, so a client cannot find out which ids exist.
    if not principal.can(Permission.TRANSACTIONS_READ_ALL) and submitted_by != principal.subject:
        raise NotFoundError(f"{what} not found.")


@router.post("", status_code=201, summary="Ingest and score one transaction")
async def create_transaction(
    body: TransactionIn, response: Response, container: ContainerDep, principal: Writer, key: IdempotencyKey
) -> TransactionOut:
    txn = body.to_domain(principal.subject, container.pseudonymize)
    async with container.uow() as uow:

        async def work() -> dict[str, Any]:
            assessment = await container.ingest(uow, txn)
            return TransactionOut.of(txn, assessment).model_dump(mode="json")

        stored, replayed = await run_once(
            uow,
            scope=f"transactions:{principal.subject}",
            key=key,
            request_hash=request_hash(container, body),
            work=work,
        )
        await uow.commit()
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return TransactionOut.model_validate(stored)


@router.post("/bulk", status_code=202, summary="Queue a batch of transactions")
async def create_batch(
    body: BulkIn, response: Response, container: ContainerDep, principal: Writer, key: IdempotencyKey
) -> BatchAccepted:
    limit = container.settings.bulk_max_items
    if len(body.transactions) > limit:
        raise ValidationFailedError(f"A batch can hold at most {limit} transactions.")
    items = [item.to_domain(principal.subject, container.pseudonymize) for item in body.transactions]
    async with container.uow() as uow:

        async def work() -> dict[str, Any]:
            batch = await container.submit_batch(uow, items, principal.subject, correlation_id.get())
            return BatchAccepted(
                batch_id=batch.id,
                status=batch.status,
                total=batch.total,
                status_url=f"/api/v1/transactions/bulk/{batch.id}",
            ).model_dump(mode="json")

        stored, replayed = await run_once(
            uow,
            scope=f"bulk:{principal.subject}",
            key=key,
            request_hash=request_hash(container, body),
            work=work,
        )
        await uow.commit()
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return BatchAccepted.model_validate(stored)


@router.get("/bulk/{batch_id}", summary="Progress of a batch")
async def get_batch(batch_id: UUID, container: ContainerDep, principal: Reader) -> BatchOut:
    async with container.uow() as uow:
        batch = await uow.batches.get(batch_id)
        if batch is None:
            raise NotFoundError("Batch not found.")
        _check_owner(principal, batch.submitted_by, "Batch")
        problems = await uow.batches.problems(batch_id)
    return BatchOut.of(batch, [BatchProblemOut.model_validate(p, from_attributes=True) for p in problems])


@router.get("/{transaction_id}", summary="One transaction with its assessment")
async def get_transaction(transaction_id: UUID, container: ContainerDep, principal: Reader) -> TransactionOut:
    async with container.uow() as uow:
        txn = await uow.transactions.get(transaction_id)
        assessment = await uow.transactions.get_assessment(transaction_id)
    if txn is None or assessment is None:
        raise NotFoundError("Transaction not found.")
    _check_owner(principal, txn.submitted_by, "Transaction")
    return TransactionOut.of(txn, assessment)
