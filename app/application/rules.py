from __future__ import annotations

from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from app.application.ports import Clock, RuleSource, UnitOfWork, UnitOfWorkFactory
from app.domain.entities import Rule
from app.domain.enums import RuleStatus
from app.domain.errors import InvalidTransitionError, NotFoundError
from app.domain.rules.engine import check_rule_set
from app.domain.rules.params import RuleParams


@dataclass(slots=True)
class ManageRules:
    uow_factory: UnitOfWorkFactory
    source: RuleSource
    clock: Clock

    async def create_version(
        self, uow: UnitOfWork, *, key: str, name: str, params: RuleParams, weight: int, priority: int, actor: str
    ) -> Rule:
        """Add version 1 of a new rule, or the next version of an existing one. Always starts as a draft."""
        await uow.rules.lock_rule_set()
        rule = Rule(
            id=uuid4(),
            key=key,
            version=await uow.rules.latest_version(key) + 1,
            name=name,
            params=params,
            weight=weight,
            priority=priority,
            status=RuleStatus.DRAFT,
            created_by=actor,
            created_at=self.clock(),
        )
        await uow.rules.add(rule)
        await uow.audit.add(
            actor,
            "rule.created",
            "rule",
            str(rule.id),
            {
                "key": key,
                "version": rule.version,
                "weight": weight,
                "priority": priority,
                "params": params.model_dump(mode="json"),
            },
        )
        return rule

    async def activate(self, rule_id: UUID, actor: str) -> Rule:
        """Make this version the live one. The version it replaces becomes inactive in the same transaction.

        Activating an older version is how a bad rule change is rolled back.
        """
        async with self.uow_factory() as uow:
            await uow.rules.lock_rule_set()
            rule = await self._get(uow, rule_id)
            if rule.status is RuleStatus.ACTIVE:
                return rule
            active = await uow.rules.active()
            replaced = [r for r in active if r.key == rule.key]
            activated = replace(rule, status=RuleStatus.ACTIVE)
            check_rule_set([*(r for r in active if r.key != rule.key), activated])
            for old in replaced:
                await uow.rules.set_status(old.id, RuleStatus.INACTIVE)
            await uow.rules.set_status(rule.id, RuleStatus.ACTIVE)
            await uow.audit.add(
                actor,
                "rule.activated",
                "rule",
                str(rule.id),
                {"key": rule.key, "version": rule.version, "replaced_versions": [r.version for r in replaced]},
            )
            await uow.commit()
        await self.source.invalidate()
        return activated

    async def deactivate(self, rule_id: UUID, actor: str) -> Rule:
        async with self.uow_factory() as uow:
            await uow.rules.lock_rule_set()
            rule = await self._get(uow, rule_id)
            if rule.status is not RuleStatus.ACTIVE:
                raise InvalidTransitionError("Only an active rule can be deactivated.")
            await uow.rules.set_status(rule.id, RuleStatus.INACTIVE)
            await uow.audit.add(
                actor, "rule.deactivated", "rule", str(rule.id), {"key": rule.key, "version": rule.version}
            )
            await uow.commit()
        await self.source.invalidate()
        return replace(rule, status=RuleStatus.INACTIVE)

    @staticmethod
    async def _get(uow: UnitOfWork, rule_id: UUID) -> Rule:
        rule = await uow.rules.get(rule_id)
        if rule is None:
            raise NotFoundError("Rule not found.")
        return rule
