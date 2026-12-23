from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from app.application.ports import UnitOfWork
from app.domain.errors import IdempotencyMismatchError


async def run_once(
    uow: UnitOfWork,
    *,
    scope: str,
    key: str,
    request_hash: str,
    work: Callable[[], Awaitable[dict[str, Any]]],
) -> tuple[dict[str, Any], bool]:
    """Run ``work`` at most once per (scope, key), in the caller's database transaction.

    Returns the response and whether it was replayed. The key, the business data and the stored response commit
    together, so a crash leaves either all of them or none. A concurrent request with the same key waits on the unique
    index until the first one commits (then replays it) or rolls back (then does the work itself).
    """
    stored = await uow.idempotency.claim(scope, key, request_hash)
    if stored is not None:
        if stored.request_hash != request_hash:
            raise IdempotencyMismatchError("This Idempotency-Key was already used with a different request.")
        return stored.response, True
    response = await work()
    await uow.idempotency.complete(scope, key, response)
    return response, False
