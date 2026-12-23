from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Header, Query, Request
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel

from app.application.ports import Cursor
from app.container import Container
from app.domain.errors import AuthenticationError, PermissionDeniedError, ValidationFailedError
from app.security.auth import Permission, Principal

oauth2 = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token", auto_error=False)


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


ContainerDep = Annotated[Container, Depends(get_container)]


async def get_principal(container: ContainerDep, token: Annotated[str | None, Depends(oauth2)]) -> Principal:
    if token is None:
        raise AuthenticationError("An access token is required.")
    principal = container.tokens.verify(token)
    await container.limiter.check("api", principal.subject, container.settings.rate_limit_per_minute)
    return principal


def require(*permissions: Permission) -> Callable[..., Awaitable[Principal]]:
    """The caller needs at least one of the given permissions."""

    async def check(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        if not any(principal.can(permission) for permission in permissions):
            raise PermissionDeniedError("Your role does not allow this action.")
        return principal

    return check


IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
        description="Unique per operation. Repeating a request with the same key returns the first response.",
    ),
]


def request_hash(container: Container, body: BaseModel) -> str:
    """Keyed, because the body holds customer ids that a plain hash would let someone guess."""
    key = container.settings.pii_key.get_secret_value().encode()
    return hmac.new(key, body.model_dump_json().encode(), hashlib.sha256).hexdigest()


def encode_cursor(cursor: Cursor | None) -> str | None:
    if cursor is None:
        return None
    return base64.urlsafe_b64encode(f"{cursor.created_at.isoformat()}|{cursor.id}".encode()).decode()


def decode_cursor(
    cursor: Annotated[str | None, Query(max_length=200, description="next_cursor of the previous page")] = None,
) -> Cursor | None:
    if cursor is None:
        return None
    try:
        created_at, _, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        parsed = Cursor(datetime.fromisoformat(created_at), UUID(row_id))
    except (ValueError, binascii.Error) as exc:
        raise ValidationFailedError("The cursor is not valid.") from exc
    if parsed.created_at.tzinfo is None:
        raise ValidationFailedError("The cursor is not valid.")
    return parsed


CursorDep = Annotated[Cursor | None, Depends(decode_cursor)]
Limit = Annotated[int, Query(ge=1, le=100)]

PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"description": "Missing or invalid access token"},
    403: {"description": "The role does not allow this action"},
    429: {"description": "Rate limit exceeded; see Retry-After"},
}
