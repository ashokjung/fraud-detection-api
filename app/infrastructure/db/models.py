"""ORM tables. These classes stay inside ``app.infrastructure``; repositories return domain entities."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {  # noqa: RUF012 - required shape
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
        list[str]: ARRAY(String(64)),
    }


class UserRow(Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(64), primary_key=True)
    password_hash: Mapped[str] = mapped_column(Text)
    roles: Mapped[list[str]]
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class TransactionRow(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("submitted_by", "external_id"),
        Index("ix_transactions_velocity", "customer_ref", "occurred_at"),
        CheckConstraint("amount > 0", name="amount_positive"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    external_id: Mapped[str] = mapped_column(String(64))
    submitted_by: Mapped[str] = mapped_column(String(128))
    customer_ref: Mapped[str] = mapped_column(String(32))
    device_ref: Mapped[str | None] = mapped_column(String(32))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    merchant_id: Mapped[str] = mapped_column(String(64))
    merchant_category: Mapped[str] = mapped_column(String(4))
    country: Mapped[str] = mapped_column(String(2))
    channel: Mapped[str] = mapped_column(String(20))
    occurred_at: Mapped[datetime]
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AssessmentRow(Base):
    __tablename__ = "risk_assessments"
    __table_args__ = (Index("ix_risk_assessments_model", "ml_model_version", "created_at"),)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    transaction_id: Mapped[UUID] = mapped_column(ForeignKey("transactions.id"), unique=True)
    decision: Mapped[str] = mapped_column(String(10))
    rule_score: Mapped[int]
    rules_evaluated: Mapped[int]
    rule_hits: Mapped[list[Any]]
    failed_rules: Mapped[list[str]]
    ml_status: Mapped[str] = mapped_column(String(12))
    ml_score: Mapped[float | None]
    ml_threshold: Mapped[float | None]
    ml_model_version: Mapped[str | None] = mapped_column(String(64))
    ml_is_mock: Mapped[bool]
    ml_explanation: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    reasons: Mapped[list[Any]]
    features: Mapped[dict[str, Any]]
    created_at: Mapped[datetime]


class ProfileRow(Base):
    __tablename__ = "customer_profiles"
    customer_ref: Mapped[str] = mapped_column(String(32), primary_key=True)
    transaction_count: Mapped[int]
    countries: Mapped[list[str]]
    devices: Mapped[list[str]]
    amounts: Mapped[dict[str, Any]]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class RuleRow(Base):
    __tablename__ = "rules"
    __table_args__ = (
        UniqueConstraint("key", "version"),
        # The database itself guarantees that a rule has at most one live version.
        Index("uq_rules_one_active_version", "key", unique=True, postgresql_where=text("status = 'active'")),
        Index("ix_rules_page", "created_at", "id"),
        CheckConstraint("weight BETWEEN 1 AND 100", name="weight_range"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64))
    version: Mapped[int]
    name: Mapped[str] = mapped_column(String(120))
    type: Mapped[str] = mapped_column(String(32))
    params: Mapped[dict[str, Any]]
    weight: Mapped[int]
    priority: Mapped[int]
    status: Mapped[str] = mapped_column(String(10))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime]


class CaseRow(Base):
    __tablename__ = "cases"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    customer_ref: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(15))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime]
    assignee: Mapped[str | None] = mapped_column(String(128))
    resolution: Mapped[str | None] = mapped_column(String(20))
    resolved_at: Mapped[datetime | None]


class CaseNoteRow(Base):
    __tablename__ = "case_notes"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    case_id: Mapped[UUID] = mapped_column(ForeignKey("cases.id"), index=True)
    author: Mapped[str] = mapped_column(String(128))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime]


class AlertRow(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        Index("ix_alerts_page", "created_at", "id"),
        Index("ix_alerts_case_id", "case_id"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    transaction_id: Mapped[UUID] = mapped_column(ForeignKey("transactions.id"), unique=True)
    case_id: Mapped[UUID | None] = mapped_column(ForeignKey("cases.id"))
    customer_ref: Mapped[str] = mapped_column(String(32))
    score: Mapped[int]
    decision: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime]


class BatchRow(Base):
    __tablename__ = "batches"
    __table_args__ = (
        Index("ix_batches_unfinished", "created_at", postgresql_where=text("status IN ('queued', 'processing')")),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    submitted_by: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(25))
    total: Mapped[int]
    correlation_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime]
    completed_at: Mapped[datetime | None]


class BatchItemRow(Base):
    __tablename__ = "batch_items"
    __table_args__ = (Index("ix_batch_items_pending", "batch_id", postgresql_where=text("status = 'pending'")),)
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(String(10))
    payload: Mapped[dict[str, Any]]
    error: Mapped[str | None] = mapped_column(String(200))


class OutboxRow(Base):
    __tablename__ = "outbox"
    __table_args__ = (Index("ix_outbox_pending", "id", postgresql_where=text("published_at IS NULL")),)
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    message_id: Mapped[UUID] = mapped_column(unique=True, server_default=text("gen_random_uuid()"))
    task: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]]
    correlation_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    published_at: Mapped[datetime | None]


class IdempotencyRow(Base):
    __tablename__ = "idempotency_keys"
    scope: Mapped[str] = mapped_column(String(200), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict[str, Any] | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)


class AuditRow(Base):
    """Append-only: a trigger created in the first migration rejects UPDATE and DELETE."""

    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_entity", "entity_type", "entity_id", "id"),)
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    actor: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(32))
    entity_id: Mapped[str] = mapped_column(String(64))
    details: Mapped[dict[str, Any]]
    correlation_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ReportRow(Base):
    __tablename__ = "analysis_reports"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    body: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
