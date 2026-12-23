from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from uuid import uuid4

from app.application.features import build_features
from app.application.ports import Clock, RiskModel, RuleSource, UnitOfWork
from app.domain.decision import DecisionPolicy
from app.domain.entities import Assessment, CustomerProfile, MLOutcome, Transaction
from app.domain.enums import MLMode, MLStatus
from app.domain.rules.engine import RuleEngine, velocity_windows
from app.domain.rules.evaluators import EvaluationContext
from app.observability import metrics

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ScoringService:
    engine: RuleEngine
    policy: DecisionPolicy
    rules: RuleSource
    model: RiskModel | None
    clock: Clock
    ml_timeout_seconds: float = 0.1

    async def assess(self, uow: UnitOfWork, txn: Transaction) -> tuple[Assessment, CustomerProfile]:
        """Score a transaction. Reads only, so it also serves the what-if endpoint."""
        rules = await self.rules.active(uow)
        ctx = EvaluationContext(
            transaction=txn,
            profile=await uow.profiles.get(txn.customer_ref),
            velocity=await uow.transactions.velocity(txn, velocity_windows(rules)),
        )
        outcome = self.engine.evaluate(rules, ctx)
        features = build_features(ctx)
        ml = await self._predict(features)
        decision, reasons = self.policy.decide(outcome, ml)
        metrics.DECISIONS.labels(decision=decision.value).inc()
        for hit in outcome.hits:
            metrics.RULE_HITS.labels(rule=hit.rule_key).inc()
        if outcome.degraded:
            metrics.RULE_FAILURES.inc(len(outcome.failed_rules))
        assessment = Assessment(uuid4(), txn.id, decision, outcome, ml, reasons, self.clock(), features)
        return assessment, ctx.profile

    async def _predict(self, features: dict[str, float]) -> MLOutcome:
        """A slow or broken model never fails a request. The rules still decide."""
        if self.policy.ml_mode is MLMode.OFF:
            return MLOutcome(MLStatus.DISABLED)
        if self.model is None:
            metrics.ML_REQUESTS.labels(status="unavailable").inc()
            return MLOutcome(MLStatus.UNAVAILABLE)
        info = self.model.info
        try:
            async with asyncio.timeout(self.ml_timeout_seconds):
                prediction = await self.model.predict(features)
        except Exception as exc:
            logger.warning("ml_unavailable", extra={"model_version": info.version, "error": type(exc).__name__})
            metrics.ML_REQUESTS.labels(status="unavailable").inc()
            return MLOutcome(MLStatus.UNAVAILABLE, model_version=info.version, is_mock=info.is_mock)
        metrics.ML_REQUESTS.labels(status="scored").inc()
        return MLOutcome(
            status=MLStatus.SCORED,
            score=prediction.score,
            model_version=info.version,
            is_mock=info.is_mock,
            threshold=info.threshold,
            explanation=prediction.explanation,
        )
