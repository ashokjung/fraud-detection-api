"""Request and response models. Built from domain entities, never from ORM rows."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Self
from uuid import UUID, uuid4

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.container import utc_now
from app.domain.entities import Alert, Assessment, Batch, Case, Rule, Transaction
from app.domain.enums import (
    AlertStatus,
    BatchItemStatus,
    BatchStatus,
    CaseResolution,
    CaseStatus,
    Channel,
    Decision,
    MLStatus,
    RuleStatus,
)
from app.domain.rules.params import Amount, Country, Currency, MerchantCategory, RuleParams
from app.security.pii import Pseudonymizer, mask_text

BULK_HARD_LIMIT = 1_000


Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:@+-]+$", min_length=1, max_length=64)]
FreeText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000), AfterValidator(mask_text)
]
Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=180), AfterValidator(mask_text)
]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TransactionIn(Request):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "external_id": "pay-2026-000123",
                "customer_id": "cust-8841",
                "amount": "2499.00",
                "currency": "INR",
                "merchant_id": "m-771",
                "merchant_category": "5732",
                "country": "IN",
                "channel": "ecommerce",
                "device_id": "dev-19af",
                "occurred_at": "2026-12-23T10:15:00+05:30",
            }
        },
    )

    external_id: Identifier = Field(description="Your own reference. Stored as sent: it must not hold personal data")
    customer_id: Identifier = Field(description="Stored only as a keyed pseudonym")
    amount: Amount
    currency: Currency
    merchant_id: Identifier
    merchant_category: MerchantCategory
    country: Country
    channel: Channel
    device_id: Identifier | None = Field(default=None, description="Stored only as a keyed pseudonym")
    occurred_at: AwareDatetime

    @model_validator(mode="after")
    def _plausible_time(self) -> Self:
        now = utc_now()
        if self.occurred_at > now + timedelta(minutes=5):
            raise ValueError("occurred_at is in the future")
        if self.occurred_at < now - timedelta(days=30):
            raise ValueError("occurred_at is more than 30 days ago")
        return self

    def to_domain(self, submitted_by: str, pseudonymize: Pseudonymizer) -> Transaction:
        return Transaction(
            id=uuid4(),
            external_id=self.external_id,
            submitted_by=submitted_by,
            customer_ref=pseudonymize("customer", self.customer_id),
            amount=self.amount,
            currency=self.currency,
            merchant_id=self.merchant_id,
            merchant_category=self.merchant_category,
            country=self.country,
            channel=self.channel,
            occurred_at=self.occurred_at,
            device_ref=pseudonymize("device", self.device_id) if self.device_id else None,
        )


class BulkIn(Request):
    transactions: list[TransactionIn] = Field(min_length=1, max_length=BULK_HARD_LIMIT)

    @model_validator(mode="after")
    def _unique(self) -> Self:
        if len({t.external_id for t in self.transactions}) != len(self.transactions):
            raise ValueError("external_id must be unique within a batch")
        return self


class RuleHitOut(BaseModel):
    rule_key: str
    rule_version: int
    rule_type: str
    weight: int
    explanation: str


class RuleResultOut(BaseModel):
    score: int = Field(description="Sum of matched weights, capped at 100. Not a probability.")
    evaluated: int
    hits: list[RuleHitOut]
    failed_rules: list[str]


class ModelResultOut(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    status: MLStatus
    score: float | None
    threshold: float | None
    model_version: str | None
    is_mock: bool
    explanation: dict[str, Any] | None


class AssessmentOut(BaseModel):
    decision: Decision
    reasons: list[str]
    rules: RuleResultOut
    ml: ModelResultOut
    assessed_at: datetime

    @classmethod
    def of(cls, a: Assessment) -> Self:
        return cls(
            decision=a.decision,
            reasons=list(a.reasons),
            rules=RuleResultOut(
                score=a.rules.score,
                evaluated=a.rules.evaluated,
                hits=[RuleHitOut.model_validate(hit, from_attributes=True) for hit in a.rules.hits],
                failed_rules=list(a.rules.failed_rules),
            ),
            ml=ModelResultOut.model_validate(a.ml, from_attributes=True),
            assessed_at=a.created_at,
        )


class TransactionOut(BaseModel):
    id: UUID
    external_id: str
    customer_ref: str
    amount: Decimal
    currency: str
    merchant_id: str
    merchant_category: str
    country: str
    channel: Channel
    occurred_at: datetime
    assessment: AssessmentOut

    @classmethod
    def of(cls, t: Transaction, a: Assessment) -> Self:
        return cls(
            id=t.id,
            external_id=t.external_id,
            customer_ref=t.customer_ref,
            amount=t.amount,
            currency=t.currency,
            merchant_id=t.merchant_id,
            merchant_category=t.merchant_category,
            country=t.country,
            channel=t.channel,
            occurred_at=t.occurred_at,
            assessment=AssessmentOut.of(a),
        )


class BatchAccepted(BaseModel):
    batch_id: UUID
    status: BatchStatus
    total: int
    status_url: str


class BatchProblemOut(BaseModel):
    position: int
    external_id: str
    status: BatchItemStatus
    error: str


class BatchOut(BaseModel):
    batch_id: UUID
    status: BatchStatus
    total: int
    counts: dict[BatchItemStatus, int]
    problems: list[BatchProblemOut] = Field(description="Failed and duplicate items")
    correlation_id: str
    created_at: datetime
    completed_at: datetime | None

    @classmethod
    def of(cls, b: Batch, problems: list[BatchProblemOut]) -> Self:
        return cls(
            batch_id=b.id,
            status=b.status,
            total=b.total,
            counts={status: b.counts.get(status, 0) for status in BatchItemStatus},
            problems=problems,
            correlation_id=b.correlation_id,
            created_at=b.created_at,
            completed_at=b.completed_at,
        )


class RuleIn(Request):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "key": "card-velocity",
                "name": "More than five payments in ten minutes",
                "weight": 40,
                "priority": 10,
                "params": {"type": "velocity", "window_seconds": 600, "max_count": 5},
            }
        },
    )

    key: Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", min_length=3, max_length=64)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=120)]
    params: RuleParams
    weight: int = Field(ge=1, le=100, description="Points added to the score when the rule matches")
    priority: int = Field(default=100, ge=1, le=1_000, description="Lower numbers are evaluated first")


class RuleOut(BaseModel):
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

    @classmethod
    def of(cls, rule: Rule) -> Self:
        return cls.model_validate(rule, from_attributes=True)


class RulePage(BaseModel):
    items: list[RuleOut]
    next_cursor: str | None


class AuditEventOut(BaseModel):
    actor: str
    action: str
    entity_id: str
    details: dict[str, Any]
    correlation_id: str
    created_at: datetime


class AlertOut(BaseModel):
    id: UUID
    transaction_id: UUID
    case_id: UUID | None
    customer_ref: str
    score: int
    decision: Decision
    status: AlertStatus
    created_at: datetime

    @classmethod
    def of(cls, alert: Alert) -> Self:
        return cls.model_validate(alert, from_attributes=True)


class AlertPage(BaseModel):
    items: list[AlertOut]
    next_cursor: str | None


class CaseIn(Request):
    title: Title
    alert_ids: list[UUID] = Field(min_length=1, max_length=100)


class InvestigateIn(Request):
    note: FreeText | None = None


class ResolveIn(Request):
    resolution: CaseResolution
    note: FreeText = Field(description="Why the case was resolved this way. Card numbers and e-mails are masked.")


class CaseNoteOut(BaseModel):
    author: str
    text: str
    created_at: datetime


class CaseOut(BaseModel):
    id: UUID
    title: str
    customer_ref: str
    status: CaseStatus
    alert_ids: list[UUID]
    assignee: str | None
    resolution: CaseResolution | None
    resolved_at: datetime | None
    created_by: str
    created_at: datetime
    notes: list[CaseNoteOut]

    @classmethod
    def of(cls, case: Case) -> Self:
        return cls(
            id=case.id,
            title=case.title,
            customer_ref=case.customer_ref,
            status=case.status,
            alert_ids=list(case.alert_ids),
            assignee=case.assignee,
            resolution=case.resolution,
            resolved_at=case.resolved_at,
            created_by=case.created_by,
            created_at=case.created_at,
            notes=[CaseNoteOut.model_validate(note, from_attributes=True) for note in case.notes],
        )


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105 - the OAuth2 token type, not a secret
    expires_in: int
