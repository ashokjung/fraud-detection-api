from __future__ import annotations

from types import TracebackType
from typing import Self

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.infrastructure.db import repositories as repo


class SqlUnitOfWork:
    """One session and one transaction per ``async with`` block. Never shared between concurrent tasks."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.session = AsyncSession(engine, expire_on_commit=False)
        self.transactions = repo.SqlTransactions(self.session)
        self.profiles = repo.SqlProfiles(self.session)
        self.rules = repo.SqlRules(self.session)
        self.alerts = repo.SqlAlerts(self.session)
        self.cases = repo.SqlCases(self.session)
        self.batches = repo.SqlBatches(self.session)
        self.outbox = repo.SqlOutbox(self.session)
        self.idempotency = repo.SqlIdempotency(self.session)
        self.audit = repo.SqlAudit(self.session)
        self.users = repo.SqlUsers(self.session)
        self.reports = repo.SqlReports(self.session)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.session.close()  # rolls back unless commit() was called

    async def commit(self) -> None:
        await self.session.commit()

    async def lock_customer(self, customer_ref: str) -> None:
        await self.session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(customer_ref, 0))))
