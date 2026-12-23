"""Composition root: the one place that decides which implementation is behind each port."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from app.application.analysis import AnalyseDrift
from app.application.cases import ManageCases
from app.application.ports import RiskModel, UnitOfWork
from app.application.rules import ManageRules
from app.application.scoring import ScoringService
from app.application.transactions import GenerateAlert, IngestTransaction, ProcessChunk, SubmitBatch
from app.config import Settings
from app.domain.decision import DecisionPolicy
from app.domain.rules.engine import RuleEngine
from app.infrastructure.cache.redis import CachedRuleSource, RateLimiter, create_redis
from app.infrastructure.db.session import create_engine
from app.infrastructure.db.uow import SqlUnitOfWork
from app.infrastructure.ml.loader import load_model
from app.security.auth import PasswordService, TokenService
from app.security.pii import Pseudonymizer


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class Container:
    settings: Settings
    engine: AsyncEngine
    redis: Redis
    model: RiskModel | None
    tokens: TokenService
    passwords: PasswordService
    pseudonymize: Pseudonymizer
    limiter: RateLimiter
    scoring: ScoringService
    ingest: IngestTransaction
    submit_batch: SubmitBatch
    process_chunk: ProcessChunk
    generate_alert: GenerateAlert
    rules: ManageRules
    cases: ManageCases
    analyse_drift: AnalyseDrift

    def uow(self) -> UnitOfWork:
        return SqlUnitOfWork(self.engine)

    async def close(self) -> None:
        await self.redis.aclose()
        await self.engine.dispose()


def build_container(settings: Settings, *, pool_size: int | None = None) -> Container:
    engine = create_engine(settings, pool_size=pool_size)
    redis = create_redis(settings)
    model = load_model(settings)
    source = CachedRuleSource(redis, settings.rule_cache_seconds)

    def uow() -> UnitOfWork:
        return SqlUnitOfWork(engine)

    scoring = ScoringService(
        engine=RuleEngine(budget_ms=settings.rule_budget_ms),
        policy=DecisionPolicy(settings.review_at, settings.decline_at, settings.ml_mode),
        rules=source,
        model=model,
        clock=utc_now,
        ml_timeout_seconds=settings.ml_timeout_ms / 1000,
    )
    ingest = IngestTransaction(scoring)
    return Container(
        settings=settings,
        engine=engine,
        redis=redis,
        model=model,
        tokens=TokenService(settings),
        passwords=PasswordService(),
        pseudonymize=Pseudonymizer(settings.pii_key.get_secret_value()),
        limiter=RateLimiter(redis),
        scoring=scoring,
        ingest=ingest,
        submit_batch=SubmitBatch(utc_now, settings.bulk_chunk_size, settings.bulk_max_backlog),
        process_chunk=ProcessChunk(uow, ingest, utc_now),
        generate_alert=GenerateAlert(uow, utc_now),
        rules=ManageRules(uow, source, utc_now),
        cases=ManageCases(utc_now),
        analyse_drift=AnalyseDrift(uow, model, utc_now),
    )
