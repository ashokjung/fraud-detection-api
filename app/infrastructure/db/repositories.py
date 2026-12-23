"""SQLAlchemy implementations of the repository ports. They map rows to domain entities and never commit."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import ColumnElement, Float, Select, cast, delete, func, inspect, select, tuple_, update
from sqlalchemy.dialects.postgresql import ARRAY, array, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports import (
    AlertFilter,
    AuditEvent,
    BatchProblem,
    Cursor,
    Page,
    RuleFilter,
    StoredResponse,
    User,
)
from app.domain.drift import SCORE_EDGES
from app.domain.entities import (
    Alert,
    AmountStats,
    Assessment,
    Batch,
    Case,
    CaseNote,
    CustomerProfile,
    MLOutcome,
    Rule,
    RuleHit,
    RuleOutcome,
    Transaction,
    VelocityFact,
)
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
from app.domain.rules.params import RuleParams
from app.infrastructure.db.models import (
    AlertRow,
    AssessmentRow,
    AuditRow,
    Base,
    BatchItemRow,
    BatchRow,
    CaseNoteRow,
    CaseRow,
    IdempotencyRow,
    OutboxRow,
    ProfileRow,
    ReportRow,
    RuleRow,
    TransactionRow,
    UserRow,
)
from app.observability.context import correlation_id

_params: TypeAdapter[RuleParams] = TypeAdapter(RuleParams)
_transaction: TypeAdapter[Transaction] = TypeAdapter(Transaction)

_RULE_SET_LOCK = 7_301_001


def _after(query: Select[Any], table: type[AlertRow] | type[RuleRow], after: Cursor | None, limit: int) -> Select[Any]:
    """Newest first. One extra row is fetched to find out whether there is another page."""
    if after is not None:
        query = query.where(tuple_(table.created_at, table.id) < tuple_(after.created_at, after.id))
    return query.order_by(table.created_at.desc(), table.id.desc()).limit(limit + 1)


def _page[T: (Alert, Rule)](items: list[T], limit: int) -> Page[T]:
    if len(items) <= limit:
        return Page(items, None)
    last = items[limit - 1]
    return Page(items[:limit], Cursor(last.created_at, last.id))


class SqlTransactions:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, txn: Transaction) -> bool:
        statement = insert(TransactionRow).values(**asdict(txn)).on_conflict_do_nothing().returning(TransactionRow.id)
        return (await self._session.scalar(statement)) is not None

    async def get(self, transaction_id: UUID) -> Transaction | None:
        row = await self._session.get(TransactionRow, transaction_id)
        if row is None:
            return None
        return Transaction(
            id=row.id,
            external_id=row.external_id,
            submitted_by=row.submitted_by,
            customer_ref=row.customer_ref,
            amount=row.amount,
            currency=row.currency,
            merchant_id=row.merchant_id,
            merchant_category=row.merchant_category,
            country=row.country,
            channel=Channel(row.channel),
            occurred_at=row.occurred_at,
            device_ref=row.device_ref,
        )

    async def velocity(self, txn: Transaction, windows: Sequence[int]) -> dict[int, VelocityFact]:
        """Count and total per window, in a single index range scan however many windows there are."""
        if not windows:
            return {}
        t = TransactionRow
        columns: list[Any] = []
        for window in windows:
            in_window = t.occurred_at > txn.occurred_at - timedelta(seconds=window)
            columns += [
                func.count().filter(in_window).label(f"count_{window}"),
                func.coalesce(func.sum(t.amount).filter(in_window), 0).label(f"sum_{window}"),
            ]
        rows = (
            await self._session.execute(
                select(t.currency, *columns)
                .where(
                    t.customer_ref == txn.customer_ref,
                    t.occurred_at > txn.occurred_at - timedelta(seconds=max(windows)),
                    t.occurred_at <= txn.occurred_at,
                    t.id != txn.id,
                )
                .group_by(t.currency)
            )
        ).mappings()
        totals = {row["currency"]: row for row in rows}
        facts = {}
        for window in windows:
            amounts = {currency: Decimal(row[f"sum_{window}"]) for currency, row in totals.items()}
            amounts[txn.currency] = amounts.get(txn.currency, Decimal(0)) + txn.amount
            facts[window] = VelocityFact(1 + sum(row[f"count_{window}"] for row in totals.values()), amounts)
        return facts

    async def add_assessment(self, assessment: Assessment) -> None:
        rules, ml = assessment.rules, assessment.ml
        self._session.add(
            AssessmentRow(
                id=assessment.id,
                transaction_id=assessment.transaction_id,
                decision=assessment.decision,
                rule_score=rules.score,
                rules_evaluated=rules.evaluated,
                rule_hits=[asdict(hit) for hit in rules.hits],
                failed_rules=list(rules.failed_rules),
                ml_status=ml.status,
                ml_score=ml.score,
                ml_threshold=ml.threshold,
                ml_model_version=ml.model_version,
                ml_is_mock=ml.is_mock,
                ml_explanation=ml.explanation,
                reasons=list(assessment.reasons),
                features=assessment.features,
                created_at=assessment.created_at,
            )
        )
        await self._session.flush()

    async def get_assessment(self, transaction_id: UUID) -> Assessment | None:
        row = await self._session.scalar(select(AssessmentRow).where(AssessmentRow.transaction_id == transaction_id))
        if row is None:
            return None
        return Assessment(
            id=row.id,
            transaction_id=row.transaction_id,
            decision=Decision(row.decision),
            rules=RuleOutcome(
                score=row.rule_score,
                hits=tuple(RuleHit(**hit) for hit in row.rule_hits),
                evaluated=row.rules_evaluated,
                failed_rules=tuple(row.failed_rules),
            ),
            ml=MLOutcome(
                status=MLStatus(row.ml_status),
                score=row.ml_score,
                model_version=row.ml_model_version,
                is_mock=row.ml_is_mock,
                threshold=row.ml_threshold,
                explanation=row.ml_explanation,
            ),
            reasons=tuple(row.reasons),
            features=row.features,
            created_at=row.created_at,
        )

    async def score_histogram(self, since: datetime, model_version: str) -> list[int]:
        """Counted in the database, so a busy day never has to fit in worker memory."""
        edges = cast(array(SCORE_EDGES), ARRAY(Float))
        scores = (
            select(func.width_bucket(AssessmentRow.ml_score, edges).label("bucket"))
            .where(
                AssessmentRow.ml_model_version == model_version,
                AssessmentRow.created_at >= since,
                AssessmentRow.ml_score.is_not(None),
            )
            .subquery()
        )
        rows = await self._session.execute(select(scores.c.bucket, func.count()).group_by(scores.c.bucket))
        counts = [0] * (len(SCORE_EDGES) + 1)
        for index, count in rows:
            counts[index] = count
        return counts


class SqlProfiles:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, customer_ref: str) -> CustomerProfile:
        row = await self._session.get(ProfileRow, customer_ref)
        if row is None:
            return CustomerProfile(customer_ref)
        return CustomerProfile(
            customer_ref=customer_ref,
            transaction_count=row.transaction_count,
            countries=tuple(row.countries),
            devices=tuple(row.devices),
            amounts={currency: AmountStats(**stats) for currency, stats in row.amounts.items()},
        )

    async def save(self, profile: CustomerProfile) -> None:
        values = {
            "transaction_count": profile.transaction_count,
            "countries": list(profile.countries),
            "devices": list(profile.devices),
            "amounts": {currency: asdict(stats) for currency, stats in profile.amounts.items()},
        }
        await self._session.execute(
            insert(ProfileRow)
            .values(customer_ref=profile.customer_ref, **values)
            .on_conflict_do_update(index_elements=["customer_ref"], set_={**values, "updated_at": func.now()})
        )


class SqlRules:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_rule_set(self) -> None:
        await self._session.execute(select(func.pg_advisory_xact_lock(_RULE_SET_LOCK)))

    async def add(self, rule: Rule) -> None:
        self._session.add(
            RuleRow(
                id=rule.id,
                key=rule.key,
                version=rule.version,
                name=rule.name,
                type=rule.type,
                params=rule.params.model_dump(mode="json"),
                weight=rule.weight,
                priority=rule.priority,
                status=rule.status,
                created_by=rule.created_by,
                created_at=rule.created_at,
            )
        )
        await self._session.flush()

    async def get(self, rule_id: UUID) -> Rule | None:
        row = await self._session.get(RuleRow, rule_id)
        return self._entity(row) if row else None

    async def latest_version(self, key: str) -> int:
        return await self._session.scalar(select(func.max(RuleRow.version)).where(RuleRow.key == key)) or 0

    async def active(self) -> list[Rule]:
        rows = await self._session.scalars(select(RuleRow).where(RuleRow.status == RuleStatus.ACTIVE))
        return [self._entity(row) for row in rows]

    async def set_status(self, rule_id: UUID, status: RuleStatus) -> None:
        await self._session.execute(update(RuleRow).where(RuleRow.id == rule_id).values(status=status))

    async def list(self, criteria: RuleFilter, limit: int, after: Cursor | None) -> Page[Rule]:
        query = select(RuleRow)
        if criteria.status:
            query = query.where(RuleRow.status == criteria.status)
        if criteria.type:
            query = query.where(RuleRow.type == criteria.type)
        if criteria.key:
            query = query.where(RuleRow.key == criteria.key)
        rows = await self._session.scalars(_after(query, RuleRow, after, limit))
        return _page([self._entity(row) for row in rows], limit)

    @staticmethod
    def _entity(row: RuleRow) -> Rule:
        return Rule(
            id=row.id,
            key=row.key,
            version=row.version,
            name=row.name,
            params=_params.validate_python(row.params),
            weight=row.weight,
            priority=row.priority,
            status=RuleStatus(row.status),
            created_by=row.created_by,
            created_at=row.created_at,
        )


class SqlAlerts:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, alert: Alert) -> bool:
        statement = insert(AlertRow).values(**asdict(alert)).on_conflict_do_nothing().returning(AlertRow.id)
        return (await self._session.scalar(statement)) is not None

    async def lock(self, alert_ids: Sequence[UUID]) -> list[Alert]:
        # Always locked in the same order, so two analysts picking overlapping alerts cannot deadlock.
        rows = await self._session.scalars(
            select(AlertRow).where(AlertRow.id.in_(alert_ids)).order_by(AlertRow.id).with_for_update()
        )
        return [self._entity(row) for row in rows]

    async def set_status(self, alert_ids: Sequence[UUID], status: AlertStatus, case_id: UUID) -> None:
        await self._session.execute(
            update(AlertRow).where(AlertRow.id.in_(alert_ids)).values(status=status, case_id=case_id)
        )

    async def list(self, criteria: AlertFilter, limit: int, after: Cursor | None) -> Page[Alert]:
        query = select(AlertRow)
        if criteria.status:
            query = query.where(AlertRow.status == criteria.status)
        if criteria.decision:
            query = query.where(AlertRow.decision == criteria.decision)
        if criteria.min_score is not None:
            query = query.where(AlertRow.score >= criteria.min_score)
        if criteria.created_from:
            query = query.where(AlertRow.created_at >= criteria.created_from)
        if criteria.created_to:
            query = query.where(AlertRow.created_at < criteria.created_to)
        rows = await self._session.scalars(_after(query, AlertRow, after, limit))
        return _page([self._entity(row) for row in rows], limit)

    @staticmethod
    def _entity(row: AlertRow) -> Alert:
        return Alert(
            id=row.id,
            transaction_id=row.transaction_id,
            customer_ref=row.customer_ref,
            score=row.score,
            decision=Decision(row.decision),
            status=AlertStatus(row.status),
            created_at=row.created_at,
            case_id=row.case_id,
        )


class SqlCases:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, case: Case) -> None:
        self._session.add(
            CaseRow(
                id=case.id,
                title=case.title,
                customer_ref=case.customer_ref,
                status=case.status,
                created_by=case.created_by,
                created_at=case.created_at,
            )
        )
        await self._session.flush()

    async def get(self, case_id: UUID, *, for_update: bool = False) -> Case | None:
        query = select(CaseRow).where(CaseRow.id == case_id).execution_options(populate_existing=True)
        row = await self._session.scalar(query.with_for_update() if for_update else query)
        if row is None:
            return None
        alert_ids = await self._session.scalars(
            select(AlertRow.id).where(AlertRow.case_id == case_id).order_by(AlertRow.id)
        )
        notes = await self._session.scalars(
            select(CaseNoteRow).where(CaseNoteRow.case_id == case_id).order_by(CaseNoteRow.id)
        )
        return Case(
            id=row.id,
            title=row.title,
            customer_ref=row.customer_ref,
            status=CaseStatus(row.status),
            created_by=row.created_by,
            created_at=row.created_at,
            alert_ids=tuple(alert_ids),
            assignee=row.assignee,
            resolution=CaseResolution(row.resolution) if row.resolution else None,
            resolved_at=row.resolved_at,
            notes=tuple(CaseNote(note.author, note.text, note.created_at) for note in notes),
        )

    async def save(self, case: Case) -> None:
        await self._session.execute(
            update(CaseRow)
            .where(CaseRow.id == case.id)
            .values(
                status=case.status,
                assignee=case.assignee,
                resolution=case.resolution,
                resolved_at=case.resolved_at,
            )
        )

    async def add_note(self, case_id: UUID, note: CaseNote) -> None:
        self._session.add(CaseNoteRow(case_id=case_id, **asdict(note)))
        await self._session.flush()


def _reference_only() -> Any:
    return func.jsonb_build_object("external_id", BatchItemRow.payload["external_id"])


class SqlBatches:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def pending_items(self) -> int:
        query = select(func.count()).select_from(BatchItemRow).where(BatchItemRow.status == BatchItemStatus.PENDING)
        return await self._session.scalar(query) or 0

    async def add(self, batch: Batch, items: Sequence[Transaction]) -> None:
        await self._session.execute(
            insert(BatchRow).values(
                id=batch.id,
                submitted_by=batch.submitted_by,
                status=batch.status,
                total=batch.total,
                correlation_id=batch.correlation_id,
                created_at=batch.created_at,
            )
        )
        await self._session.execute(
            insert(BatchItemRow),
            [
                {
                    "batch_id": batch.id,
                    "position": position,
                    "status": BatchItemStatus.PENDING,
                    "payload": _transaction.dump_python(item, mode="json"),
                }
                for position, item in enumerate(items)
            ],
        )

    async def get(self, batch_id: UUID) -> Batch | None:
        row = await self._session.get(BatchRow, batch_id, populate_existing=True)
        if row is None:
            return None
        return self._entity(row, await self._counts(batch_id))

    async def _counts(self, batch_id: UUID) -> dict[str, int]:
        rows = await self._session.execute(
            select(BatchItemRow.status, func.count())
            .where(BatchItemRow.batch_id == batch_id)
            .group_by(BatchItemRow.status)
        )
        return {row[0]: row[1] for row in rows}

    async def lock_pending_item(self, batch_id: UUID, position: int) -> Transaction | None:
        item = await self._session.scalar(
            select(BatchItemRow)
            .where(
                BatchItemRow.batch_id == batch_id,
                BatchItemRow.position == position,
                BatchItemRow.status == BatchItemStatus.PENDING,
            )
            .with_for_update()
        )
        return _transaction.validate_python(item.payload) if item else None

    async def finish_item(
        self, batch_id: UUID, position: int, status: BatchItemStatus, error: str | None = None
    ) -> None:
        # Only the client's own reference is kept once the item is finished: less data stored, smaller table.
        await self._session.execute(
            update(BatchItemRow)
            .where(BatchItemRow.batch_id == batch_id, BatchItemRow.position == position)
            .values(status=status, error=error, payload=_reference_only())
        )

    async def fail_pending(self, batch_id: UUID, start: int, end: int, error: str) -> int:
        rows = await self._session.scalars(
            update(BatchItemRow)
            .where(
                BatchItemRow.batch_id == batch_id,
                BatchItemRow.position >= start,
                BatchItemRow.position < end,
                BatchItemRow.status == BatchItemStatus.PENDING,
            )
            .values(status=BatchItemStatus.FAILED, error=error[:200], payload=_reference_only())
            .returning(BatchItemRow.position)
        )
        return len(rows.all())

    async def finalize_if_done(self, batch_id: UUID, now: datetime) -> None:
        row = await self._session.get(BatchRow, batch_id, with_for_update=True, populate_existing=True)
        if row is None or row.completed_at is not None:
            return
        counts = await self._counts(batch_id)
        if counts.get(BatchItemStatus.PENDING, 0):
            row.status = BatchStatus.PROCESSING
        else:
            failed = counts.get(BatchItemStatus.FAILED, 0)
            row.status = BatchStatus.COMPLETED_WITH_ERRORS if failed else BatchStatus.COMPLETED
            row.completed_at = now
        await self._session.flush()

    async def problems(self, batch_id: UUID) -> list[BatchProblem]:
        rows = await self._session.scalars(
            select(BatchItemRow)
            .where(
                BatchItemRow.batch_id == batch_id,
                BatchItemRow.status.in_([BatchItemStatus.FAILED, BatchItemStatus.DUPLICATE]),
            )
            .order_by(BatchItemRow.position)
        )
        return [
            BatchProblem(row.position, row.payload["external_id"], BatchItemStatus(row.status), row.error or "")
            for row in rows
        ]

    async def stuck(self, older_than: datetime, limit: int) -> list[Batch]:
        rows = await self._session.scalars(
            select(BatchRow)
            .where(BatchRow.status.in_([BatchStatus.QUEUED, BatchStatus.PROCESSING]), BatchRow.created_at < older_than)
            .order_by(BatchRow.created_at)
            .limit(limit)
        )
        return [self._entity(row, {}) for row in rows]

    @staticmethod
    def _entity(row: BatchRow, counts: dict[str, int]) -> Batch:
        return Batch(
            id=row.id,
            submitted_by=row.submitted_by,
            status=BatchStatus(row.status),
            total=row.total,
            counts=counts,
            created_at=row.created_at,
            correlation_id=row.correlation_id,
            completed_at=row.completed_at,
        )


class SqlOutbox:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, task: str, payload: dict[str, Any]) -> None:
        self._session.add(OutboxRow(task=task, payload=payload, correlation_id=correlation_id.get()))
        await self._session.flush()

    async def pending(self) -> int:
        query = select(func.count()).select_from(OutboxRow).where(OutboxRow.published_at.is_(None))
        return await self._session.scalar(query) or 0


class SqlIdempotency:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim(self, scope: str, key: str, request_hash: str) -> StoredResponse | None:
        claimed = await self._session.scalar(
            insert(IdempotencyRow)
            .values(scope=scope, key=key, request_hash=request_hash)
            .on_conflict_do_nothing()
            .returning(IdempotencyRow.key)
        )
        if claimed is not None:
            return None
        row = await self._session.get_one(IdempotencyRow, (scope, key))
        return StoredResponse(row.request_hash, row.response or {})

    async def complete(self, scope: str, key: str, response: dict[str, Any]) -> None:
        await self._session.execute(
            update(IdempotencyRow)
            .where(IdempotencyRow.scope == scope, IdempotencyRow.key == key)
            .values(response=response)
        )


class SqlAudit:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self, actor: str, action: str, entity_type: str, entity_id: str, details: dict[str, Any] | None = None
    ) -> None:
        self._session.add(
            AuditRow(
                actor=actor,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                details=details or {},
                correlation_id=correlation_id.get(),
            )
        )
        await self._session.flush()

    async def history(self, entity_type: str, entity_ids: Sequence[str], limit: int) -> list[AuditEvent]:
        rows = await self._session.scalars(
            select(AuditRow)
            .where(AuditRow.entity_type == entity_type, AuditRow.entity_id.in_(entity_ids))
            .order_by(AuditRow.id.desc())
            .limit(limit)
        )
        return [
            AuditEvent(
                row.actor,
                row.action,
                row.entity_type,
                row.entity_id,
                row.details,
                row.correlation_id,
                row.created_at,
            )
            for row in rows
        ]


class SqlUsers:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, username: str) -> User | None:
        row = await self._session.get(UserRow, username)
        return User(row.username, row.password_hash, tuple(row.roles), row.is_active) if row else None

    async def upsert(self, user: User) -> None:
        values = {"password_hash": user.password_hash, "roles": list(user.roles), "is_active": user.is_active}
        await self._session.execute(
            insert(UserRow)
            .values(username=user.username, **values)
            .on_conflict_do_update(index_elements=["username"], set_=values)
        )


class SqlReports:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, kind: str, body: dict[str, Any]) -> None:
        self._session.add(ReportRow(kind=kind, body=body))
        await self._session.flush()


async def purge_expired(session: AsyncSession, *, now: datetime, limit: int = 5_000) -> int:
    """Delete short-lived operational rows in small slices. Business and audit records are not touched."""
    removed = 0
    targets: list[tuple[type[Base], ColumnElement[bool]]] = [
        (IdempotencyRow, IdempotencyRow.created_at < now - timedelta(days=2)),
        (OutboxRow, OutboxRow.published_at < now - timedelta(days=7)),
        (BatchRow, BatchRow.completed_at < now - timedelta(days=30)),
    ]
    for table, condition in targets:
        key = inspect(table).primary_key
        doomed = select(*key).where(condition).limit(limit)
        result = await session.execute(delete(table).where(tuple_(*key).in_(doomed)).returning(*key))
        removed += len(result.all())
    return removed
