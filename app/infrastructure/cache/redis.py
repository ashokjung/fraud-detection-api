"""Redis holds nothing that cannot be lost: a short-lived copy of the active rules and rate-limit counters."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from pydantic import TypeAdapter
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.application.ports import UnitOfWork
from app.config import Settings
from app.domain.entities import Rule
from app.domain.errors import RateLimitedError
from app.observability import metrics

logger = logging.getLogger(__name__)

_rules: TypeAdapter[list[Rule]] = TypeAdapter(list[Rule])
_KEY = "fraud:rules:active:v1"

# INCR and EXPIRE have to be atomic. If a crash came between them, the counter would never expire.
_HIT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return {count, redis.call('TTL', KEYS[1])}
"""


def create_redis(settings: Settings) -> Redis:
    return Redis.from_url(
        settings.redis_url.get_secret_value(),
        socket_timeout=0.25,
        socket_connect_timeout=0.25,
        max_connections=50,
    )


@dataclass(slots=True)
class CachedRuleSource:
    """Active rules, cached for a few seconds.

    A reader that loaded the old rules just before an activation can write them back just after the invalidation.
    The TTL limits how long that lasts.
    """

    redis: Redis
    ttl_seconds: int

    async def active(self, uow: UnitOfWork) -> list[Rule]:
        try:
            cached = await self.redis.get(_KEY)
            if cached is not None:
                return _rules.validate_json(cached)
        except (RedisError, ValueError):
            metrics.REDIS_ERRORS.labels(operation="rules_get").inc()
        rules = await uow.rules.active()
        try:
            await self.redis.set(_KEY, _rules.dump_json(rules), ex=self.ttl_seconds)
        except RedisError:
            metrics.REDIS_ERRORS.labels(operation="rules_set").inc()
        return rules

    async def invalidate(self) -> None:
        try:
            await self.redis.delete(_KEY)
        except RedisError:
            logger.warning("rule_cache_not_invalidated", extra={"stale_for_up_to_seconds": self.ttl_seconds})
            metrics.REDIS_ERRORS.labels(operation="rules_invalidate").inc()


@dataclass(slots=True)
class RateLimiter:
    """Fixed one-minute window. If Redis is down requests are let through: fraud scoring matters more than the limit."""

    redis: Redis

    async def check(self, scope: str, identity: str, limit: int) -> None:
        try:
            count, ttl = await self.redis.eval(_HIT, 1, f"fraud:rate:{scope}:{identity}", 60)
        except RedisError:
            metrics.REDIS_ERRORS.labels(operation="rate_limit").inc()
            return
        if count > limit:
            metrics.RATE_LIMITED.labels(scope=scope).inc()
            raise RateLimitedError("Too many requests. Retry later.", retry_after=max(int(ttl), 1))
