from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import AwareDatetime

from app.api.deps import (
    PROBLEM_RESPONSES,
    ContainerDep,
    CursorDep,
    IdempotencyKey,
    Limit,
    encode_cursor,
    request_hash,
    require,
)
from app.api.v1.schemas import (
    AlertOut,
    AlertPage,
    AssessmentOut,
    AuditEventOut,
    CaseIn,
    CaseOut,
    InvestigateIn,
    ResolveIn,
    RuleIn,
    RuleOut,
    RulePage,
    TransactionIn,
)
from app.application.idempotency import run_once
from app.application.ports import AlertFilter, RuleFilter
from app.domain.enums import AlertStatus, Decision, RuleStatus
from app.domain.errors import NotFoundError
from app.domain.rules.evaluators import EVALUATORS
from app.security.auth import Permission, Principal

router = APIRouter(prefix="/fraud", tags=["fraud"], responses=PROBLEM_RESPONSES)

Scorer = Annotated[Principal, Depends(require(Permission.SCORE))]
RuleReader = Annotated[Principal, Depends(require(Permission.RULES_READ))]
RuleWriter = Annotated[Principal, Depends(require(Permission.RULES_WRITE))]
AlertReader = Annotated[Principal, Depends(require(Permission.ALERTS_READ))]
CaseReader = Annotated[Principal, Depends(require(Permission.CASES_READ))]
CaseWriter = Annotated[Principal, Depends(require(Permission.CASES_WRITE))]

RuleType = Annotated[str | None, Query(alias="type", pattern=f"^({'|'.join(EVALUATORS)})$")]


@router.post("/score", summary="Score a transaction without storing it")
async def score(body: TransactionIn, container: ContainerDep, principal: Scorer) -> AssessmentOut:
    txn = body.to_domain(principal.subject, container.pseudonymize)
    async with container.uow() as uow:
        assessment, _ = await container.scoring.assess(uow, txn)
    return AssessmentOut.of(assessment)


@router.post("/rules", status_code=201, summary="Create a rule, or a new version of one, as a draft")
async def create_rule(
    body: RuleIn, response: Response, container: ContainerDep, principal: RuleWriter, key: IdempotencyKey
) -> RuleOut:
    async with container.uow() as uow:

        async def work() -> dict[str, Any]:
            rule = await container.rules.create_version(
                uow,
                key=body.key,
                name=body.name,
                params=body.params,
                weight=body.weight,
                priority=body.priority,
                actor=principal.subject,
            )
            return RuleOut.of(rule).model_dump(mode="json")

        stored, replayed = await run_once(
            uow,
            scope=f"rules:{principal.subject}",
            key=key,
            request_hash=request_hash(container, body),
            work=work,
        )
        await uow.commit()
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return RuleOut.model_validate(stored)


@router.get("/rules", summary="List rule versions, newest first")
async def list_rules(
    container: ContainerDep,
    _: RuleReader,
    after: CursorDep,
    status: RuleStatus | None = None,
    rule_type: RuleType = None,
    key: Annotated[str | None, Query(max_length=64)] = None,
    limit: Limit = 50,
) -> RulePage:
    async with container.uow() as uow:
        page = await uow.rules.list(RuleFilter(status, rule_type, key), limit, after)
    return RulePage(items=[RuleOut.of(rule) for rule in page.items], next_cursor=encode_cursor(page.next_cursor))


@router.post("/rules/{rule_id}/activate", summary="Make this version live (also used to roll back)")
async def activate_rule(rule_id: UUID, container: ContainerDep, principal: RuleWriter) -> RuleOut:
    return RuleOut.of(await container.rules.activate(rule_id, principal.subject))


@router.post("/rules/{rule_id}/deactivate", summary="Switch a live rule off")
async def deactivate_rule(rule_id: UUID, container: ContainerDep, principal: RuleWriter) -> RuleOut:
    return RuleOut.of(await container.rules.deactivate(rule_id, principal.subject))


@router.get("/rules/{rule_id}/history", summary="Who changed this rule version, and when")
async def rule_history(rule_id: UUID, container: ContainerDep, _: RuleReader) -> list[AuditEventOut]:
    async with container.uow() as uow:
        if await uow.rules.get(rule_id) is None:
            raise NotFoundError("Rule not found.")
        events = await uow.audit.history("rule", [str(rule_id)], limit=100)
    return [AuditEventOut.model_validate(event, from_attributes=True) for event in events]


@router.get("/alerts", summary="List alerts, newest first")
async def list_alerts(
    container: ContainerDep,
    _: AlertReader,
    after: CursorDep,
    status: AlertStatus | None = None,
    decision: Decision | None = None,
    min_score: Annotated[int | None, Query(ge=0, le=100)] = None,
    created_from: AwareDatetime | None = None,
    created_to: AwareDatetime | None = None,
    limit: Limit = 50,
) -> AlertPage:
    criteria = AlertFilter(status, decision, min_score, created_from, created_to)
    async with container.uow() as uow:
        page = await uow.alerts.list(criteria, limit, after)
    return AlertPage(items=[AlertOut.of(alert) for alert in page.items], next_cursor=encode_cursor(page.next_cursor))


@router.post("/cases", status_code=201, summary="Open a case for one or more alerts of one customer")
async def open_case(
    body: CaseIn, response: Response, container: ContainerDep, principal: CaseWriter, key: IdempotencyKey
) -> CaseOut:
    async with container.uow() as uow:

        async def work() -> dict[str, Any]:
            case = await container.cases.open(uow, title=body.title, alert_ids=body.alert_ids, actor=principal.subject)
            return CaseOut.of(case).model_dump(mode="json")

        stored, replayed = await run_once(
            uow,
            scope=f"cases:{principal.subject}",
            key=key,
            request_hash=request_hash(container, body),
            work=work,
        )
        await uow.commit()
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return CaseOut.model_validate(stored)


@router.get("/cases/{case_id}", summary="One case with its alerts and notes")
async def get_case(case_id: UUID, container: ContainerDep, _: CaseReader) -> CaseOut:
    async with container.uow() as uow:
        return CaseOut.of(await container.cases.get(uow, case_id))


@router.post("/cases/{case_id}/investigate", summary="Take an open case")
async def investigate_case(
    case_id: UUID, body: InvestigateIn, container: ContainerDep, principal: CaseWriter
) -> CaseOut:
    async with container.uow() as uow:
        case = await container.cases.investigate(uow, case_id, note=body.note, actor=principal.subject)
        await uow.commit()
    return CaseOut.of(case)


@router.post("/cases/{case_id}/resolve", summary="Close a case that is being investigated")
async def resolve_case(case_id: UUID, body: ResolveIn, container: ContainerDep, principal: CaseWriter) -> CaseOut:
    async with container.uow() as uow:
        case = await container.cases.resolve(
            uow, case_id, resolution=body.resolution, note=body.note, actor=principal.subject
        )
        await uow.commit()
    return CaseOut.of(case)
