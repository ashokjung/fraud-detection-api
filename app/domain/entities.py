"""Domain entities: plain dataclasses, free of FastAPI, SQLAlchemy and Celery."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.domain.enums import (
    AlertStatus,
    BatchStatus,
    CaseResolution,
    CaseStatus,
    Channel,
    Decision,
    MLStatus,
    RuleStatus,
)
from app.domain.errors import InvalidTransitionError
from app.domain.rules.params import RuleParams

MAX_REMEMBERED = 50


@dataclass(frozen=True, slots=True)
class Transaction:
    """A transaction as the platform sees it.

    ``customer_ref`` and ``device_ref`` are keyed pseudonyms. Raw identifiers never get past the API boundary.
    """

    id: UUID
    external_id: str
    submitted_by: str
    customer_ref: str
    amount: Decimal
    currency: str
    merchant_id: str
    merchant_category: str
    country: str
    channel: Channel
    occurred_at: datetime
    device_ref: str | None = None


@dataclass(frozen=True, slots=True)
class AmountStats:
    """Running mean and variance (Welford's algorithm), so no history has to be re-read."""

    count: int = 0
    mean: float = 0.0
    m2: float = 0.0

    def add(self, value: float) -> AmountStats:
        count = self.count + 1
        delta = value - self.mean
        mean = self.mean + delta / count
        return AmountStats(count, mean, self.m2 + delta * (value - mean))

    @property
    def stddev(self) -> float:
        return math.sqrt(self.m2 / (self.count - 1)) if self.count > 1 else 0.0


def _remember(items: tuple[str, ...], value: str) -> tuple[str, ...]:
    """Most recently used last, bounded so that a profile cannot grow for ever."""
    return (*(item for item in items if item != value), value)[-MAX_REMEMBERED:]


@dataclass(frozen=True, slots=True)
class CustomerProfile:
    customer_ref: str
    transaction_count: int = 0
    countries: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()
    amounts: dict[str, AmountStats] = field(default_factory=dict)

    def learn(self, txn: Transaction) -> CustomerProfile:
        stats = self.amounts.get(txn.currency, AmountStats()).add(float(txn.amount))
        return replace(
            self,
            transaction_count=self.transaction_count + 1,
            countries=_remember(self.countries, txn.country),
            devices=_remember(self.devices, txn.device_ref) if txn.device_ref else self.devices,
            amounts={**self.amounts, txn.currency: stats},
        )


@dataclass(frozen=True, slots=True)
class VelocityFact:
    """Transactions of one customer inside a time window, including the one being scored."""

    count: int
    amounts: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Rule:
    """One immutable version of a rule. Changing a rule means adding a version."""

    id: UUID
    key: str
    version: int
    name: str
    params: RuleParams
    weight: int
    priority: int
    status: RuleStatus
    created_by: str
    created_at: datetime

    @property
    def type(self) -> str:
        return self.params.type


@dataclass(frozen=True, slots=True)
class RuleHit:
    rule_key: str
    rule_version: int
    rule_type: str
    weight: int
    explanation: str


@dataclass(frozen=True, slots=True)
class RuleOutcome:
    score: int
    hits: tuple[RuleHit, ...]
    evaluated: int
    failed_rules: tuple[str, ...] = ()

    @property
    def degraded(self) -> bool:
        return bool(self.failed_rules)


@dataclass(frozen=True, slots=True)
class MLOutcome:
    status: MLStatus
    score: float | None = None
    model_version: str | None = None
    is_mock: bool = False
    threshold: float | None = None
    explanation: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class Assessment:
    id: UUID
    transaction_id: UUID
    decision: Decision
    rules: RuleOutcome
    ml: MLOutcome
    reasons: tuple[str, ...]
    created_at: datetime
    # Exactly what the model saw (or would have seen). Kept so that future training data is free of hindsight.
    features: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Alert:
    id: UUID
    transaction_id: UUID
    customer_ref: str
    score: int
    decision: Decision
    status: AlertStatus
    created_at: datetime
    case_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class CaseNote:
    author: str
    text: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Case:
    """Lifecycle: open -> investigating -> resolved. ``resolved`` is terminal."""

    id: UUID
    title: str
    customer_ref: str
    status: CaseStatus
    created_by: str
    created_at: datetime
    alert_ids: tuple[UUID, ...] = ()
    assignee: str | None = None
    resolution: CaseResolution | None = None
    resolved_at: datetime | None = None
    notes: tuple[CaseNote, ...] = ()

    def investigate(self, analyst: str) -> Case:
        if self.status is not CaseStatus.OPEN:
            raise InvalidTransitionError(f"A case that is '{self.status}' cannot be moved to 'investigating'.")
        return replace(self, status=CaseStatus.INVESTIGATING, assignee=analyst)

    def resolve(self, resolution: CaseResolution, at: datetime) -> Case:
        if self.status is not CaseStatus.INVESTIGATING:
            raise InvalidTransitionError(f"A case that is '{self.status}' cannot be moved to 'resolved'.")
        return replace(self, status=CaseStatus.RESOLVED, resolution=resolution, resolved_at=at)


@dataclass(frozen=True, slots=True)
class Batch:
    id: UUID
    submitted_by: str
    status: BatchStatus
    total: int
    counts: dict[str, int]
    created_at: datetime
    correlation_id: str
    completed_at: datetime | None = None
