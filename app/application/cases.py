from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID, uuid4

from app.application.ports import Clock, UnitOfWork
from app.domain.entities import Case, CaseNote
from app.domain.enums import AlertStatus, CaseResolution, CaseStatus
from app.domain.errors import ConflictError, NotFoundError, ValidationFailedError


@dataclass(slots=True)
class ManageCases:
    """Every method runs in the caller's unit of work, which the caller commits."""

    clock: Clock

    async def open(self, uow: UnitOfWork, *, title: str, alert_ids: Sequence[UUID], actor: str) -> Case:
        alerts = await uow.alerts.lock(alert_ids)
        if len(alerts) != len(set(alert_ids)):
            raise NotFoundError("One or more alerts were not found.")
        if any(alert.status is not AlertStatus.OPEN for alert in alerts):
            raise ConflictError("One or more alerts already belong to a case.")
        customers = {alert.customer_ref for alert in alerts}
        if len(customers) != 1:
            raise ValidationFailedError("All alerts in a case must belong to the same customer.")
        case = Case(
            id=uuid4(),
            title=title,
            customer_ref=customers.pop(),
            status=CaseStatus.OPEN,
            created_by=actor,
            created_at=self.clock(),
            alert_ids=tuple(alert.id for alert in alerts),
        )
        await uow.cases.add(case)
        await uow.alerts.set_status(case.alert_ids, AlertStatus.IN_CASE, case.id)
        await uow.audit.add(
            actor, "case.opened", "case", str(case.id), {"alert_ids": [str(alert_id) for alert_id in case.alert_ids]}
        )
        return case

    async def investigate(self, uow: UnitOfWork, case_id: UUID, *, note: str | None, actor: str) -> Case:
        case = (await self._lock(uow, case_id)).investigate(actor)
        await uow.cases.save(case)
        await self._note(uow, case_id, note, actor)
        await uow.audit.add(actor, "case.investigating", "case", str(case_id))
        return await self.get(uow, case_id)

    async def resolve(
        self, uow: UnitOfWork, case_id: UUID, *, resolution: CaseResolution, note: str, actor: str
    ) -> Case:
        case = (await self._lock(uow, case_id)).resolve(resolution, self.clock())
        await uow.cases.save(case)
        await self._note(uow, case_id, note, actor)
        await uow.alerts.set_status(case.alert_ids, AlertStatus.CLOSED, case_id)
        await uow.audit.add(actor, "case.resolved", "case", str(case_id), {"resolution": resolution.value})
        return await self.get(uow, case_id)

    async def get(self, uow: UnitOfWork, case_id: UUID) -> Case:
        case = await uow.cases.get(case_id)
        if case is None:
            raise NotFoundError("Case not found.")
        return case

    async def _lock(self, uow: UnitOfWork, case_id: UUID) -> Case:
        case = await uow.cases.get(case_id, for_update=True)
        if case is None:
            raise NotFoundError("Case not found.")
        return case

    async def _note(self, uow: UnitOfWork, case_id: UUID, text: str | None, actor: str) -> None:
        if text:
            await uow.cases.add_note(case_id, CaseNote(actor, text, self.clock()))
