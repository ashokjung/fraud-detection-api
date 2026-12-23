"""Interfaces the use cases depend on. ``app/infrastructure`` implements them."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import TracebackType
from typing import Any, Protocol, Self
from uuid import UUID

from app.domain.entities import (
    Alert,
    Assessment,
    Batch,
    Case,
    CaseNote,
    CustomerProfile,
    Rule,
    Transaction,
    VelocityFact,
)
from app.domain.enums import AlertStatus, BatchItemStatus, Decision, RuleStatus


@dataclass(frozen=True, slots=True)
class Cursor:
    """Keyset pagination position. Stays correct while rows are being inserted, unlike OFFSET."""

    created_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class Page[T]:
    items: list[T]
    next_cursor: Cursor | None


@dataclass(frozen=True, slots=True)
class AlertFilter:
    status: AlertStatus | None = None
    decision: Decision | None = None
    min_score: int | None = None
    created_from: datetime | None = None
    created_to: datetime | None = None


@dataclass(frozen=True, slots=True)
class RuleFilter:
    status: RuleStatus | None = None
    type: str | None = None
    key: str | None = None


@dataclass(frozen=True, slots=True)
class ModelPrediction:
    score: float
    explanation: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ModelInfo:
    version: str
    threshold: float
    is_mock: bool = False
    reference_histogram: tuple[int, ...] = ()


class RiskModel(Protocol):
    @property
    def info(self) -> ModelInfo: ...

    async def predict(self, features: Mapping[str, float]) -> ModelPrediction: ...


class RuleSource(Protocol):
    async def active(self, uow: UnitOfWork) -> list[Rule]: ...

    async def invalidate(self) -> None: ...


class TaskPublisher(Protocol):
    """Blocking by design. Only the worker's outbox relay calls it, never the API event loop."""

    def publish(self, task: str, payload: dict[str, Any], message_id: UUID, correlation_id: str) -> None: ...


class TransactionRepository(Protocol):
    async def add(self, txn: Transaction) -> bool:
        """Insert the transaction. False if this client already sent the same external id."""

    async def get(self, transaction_id: UUID) -> Transaction | None: ...

    async def velocity(self, txn: Transaction, windows: Sequence[int]) -> dict[int, VelocityFact]: ...

    async def add_assessment(self, assessment: Assessment) -> None: ...

    async def get_assessment(self, transaction_id: UUID) -> Assessment | None: ...

    async def score_histogram(self, since: datetime, model_version: str) -> list[int]: ...


class ProfileRepository(Protocol):
    async def get(self, customer_ref: str) -> CustomerProfile: ...

    async def save(self, profile: CustomerProfile) -> None: ...


class RuleRepository(Protocol):
    async def lock_rule_set(self) -> None: ...

    async def add(self, rule: Rule) -> None: ...

    async def get(self, rule_id: UUID) -> Rule | None: ...

    async def latest_version(self, key: str) -> int: ...

    async def active(self) -> list[Rule]: ...

    async def set_status(self, rule_id: UUID, status: RuleStatus) -> None: ...

    async def list(self, criteria: RuleFilter, limit: int, after: Cursor | None) -> Page[Rule]: ...


class AlertRepository(Protocol):
    async def add(self, alert: Alert) -> bool: ...

    async def lock(self, alert_ids: Sequence[UUID]) -> list[Alert]: ...

    async def set_status(self, alert_ids: Sequence[UUID], status: AlertStatus, case_id: UUID) -> None: ...

    async def list(self, criteria: AlertFilter, limit: int, after: Cursor | None) -> Page[Alert]: ...


class CaseRepository(Protocol):
    async def add(self, case: Case) -> None: ...

    async def get(self, case_id: UUID, *, for_update: bool = False) -> Case | None: ...

    async def save(self, case: Case) -> None: ...

    async def add_note(self, case_id: UUID, note: CaseNote) -> None: ...


@dataclass(frozen=True, slots=True)
class BatchProblem:
    position: int
    external_id: str
    status: BatchItemStatus
    error: str


class BatchRepository(Protocol):
    async def pending_items(self) -> int: ...

    async def add(self, batch: Batch, items: Sequence[Transaction]) -> None: ...

    async def get(self, batch_id: UUID) -> Batch | None: ...

    async def lock_pending_item(self, batch_id: UUID, position: int) -> Transaction | None: ...

    async def finish_item(
        self, batch_id: UUID, position: int, status: BatchItemStatus, error: str | None = None
    ) -> None: ...

    async def fail_pending(self, batch_id: UUID, start: int, end: int, error: str) -> int: ...

    async def finalize_if_done(self, batch_id: UUID, now: datetime) -> None: ...

    async def problems(self, batch_id: UUID) -> list[BatchProblem]: ...

    async def stuck(self, older_than: datetime, limit: int) -> list[Batch]: ...


class OutboxRepository(Protocol):
    async def add(self, task: str, payload: dict[str, Any]) -> None: ...

    async def pending(self) -> int: ...


class IdempotencyRepository(Protocol):
    async def claim(self, scope: str, key: str, request_hash: str) -> StoredResponse | None:
        """Reserve the key. None means it is ours; otherwise the earlier response is returned."""

    async def complete(self, scope: str, key: str, response: dict[str, Any]) -> None: ...


@dataclass(frozen=True, slots=True)
class StoredResponse:
    request_hash: str
    response: dict[str, Any]


@dataclass(frozen=True, slots=True)
class AuditEvent:
    actor: str
    action: str
    entity_type: str
    entity_id: str
    details: dict[str, Any]
    correlation_id: str
    created_at: datetime


class AuditRepository(Protocol):
    async def add(
        self, actor: str, action: str, entity_type: str, entity_id: str, details: dict[str, Any] | None = None
    ) -> None: ...

    async def history(self, entity_type: str, entity_ids: Sequence[str], limit: int) -> list[AuditEvent]: ...


@dataclass(frozen=True, slots=True)
class User:
    username: str
    password_hash: str
    roles: tuple[str, ...]
    is_active: bool = True


class UserRepository(Protocol):
    async def get(self, username: str) -> User | None: ...

    async def upsert(self, user: User) -> None: ...


class ReportRepository(Protocol):
    async def add(self, kind: str, body: dict[str, Any]) -> None: ...


class UnitOfWork(Protocol):
    """One database transaction. Leaving the block without ``commit`` rolls everything back."""

    @property
    def transactions(self) -> TransactionRepository: ...

    @property
    def profiles(self) -> ProfileRepository: ...

    @property
    def rules(self) -> RuleRepository: ...

    @property
    def alerts(self) -> AlertRepository: ...

    @property
    def cases(self) -> CaseRepository: ...

    @property
    def batches(self) -> BatchRepository: ...

    @property
    def outbox(self) -> OutboxRepository: ...

    @property
    def idempotency(self) -> IdempotencyRepository: ...

    @property
    def audit(self) -> AuditRepository: ...

    @property
    def users(self) -> UserRepository: ...

    @property
    def reports(self) -> ReportRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None: ...

    async def commit(self) -> None: ...

    async def lock_customer(self, customer_ref: str) -> None: ...


UnitOfWorkFactory = Callable[[], UnitOfWork]
Clock = Callable[[], datetime]
