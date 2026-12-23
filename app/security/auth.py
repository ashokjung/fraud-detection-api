from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.config import Settings
from app.domain.errors import AuthenticationError


class Permission(StrEnum):
    TRANSACTIONS_WRITE = "transactions:write"
    TRANSACTIONS_READ_OWN = "transactions:read_own"
    TRANSACTIONS_READ_ALL = "transactions:read_all"
    SCORE = "fraud:score"
    RULES_READ = "rules:read"
    RULES_WRITE = "rules:write"
    ALERTS_READ = "alerts:read"
    CASES_READ = "cases:read"
    CASES_WRITE = "cases:write"


# Permissions come from this table, never from the token, so a role change applies to tokens already issued.
ROLES: dict[str, frozenset[Permission]] = {
    "ingestor": frozenset({Permission.TRANSACTIONS_WRITE, Permission.TRANSACTIONS_READ_OWN, Permission.SCORE}),
    "analyst": frozenset(
        {
            Permission.TRANSACTIONS_READ_ALL,
            Permission.SCORE,
            Permission.RULES_READ,
            Permission.ALERTS_READ,
            Permission.CASES_READ,
            Permission.CASES_WRITE,
        }
    ),
    "rule_admin": frozenset({Permission.RULES_READ, Permission.RULES_WRITE, Permission.SCORE}),
    "admin": frozenset(Permission),
}


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    roles: tuple[str, ...]

    def can(self, permission: Permission) -> bool:
        return any(permission in ROLES.get(role, frozenset()) for role in self.roles)


class TokenService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def issues_tokens(self) -> bool:
        return self._settings.jwt_algorithm == "HS256"

    def issue(self, subject: str, roles: tuple[str, ...]) -> tuple[str, int]:
        s = self._settings
        now = datetime.now(UTC)
        claims = {
            "sub": subject,
            "roles": list(roles),
            "iss": s.jwt_issuer,
            "aud": s.jwt_audience,
            "iat": now,
            "exp": now + timedelta(seconds=s.jwt_ttl_seconds),
            "jti": uuid4().hex,
        }
        return jwt.encode(claims, s.jwt_key.get_secret_value(), algorithm=s.jwt_algorithm), s.jwt_ttl_seconds

    def verify(self, token: str) -> Principal:
        s = self._settings
        try:
            claims = jwt.decode(
                token,
                s.jwt_key.get_secret_value(),
                algorithms=[s.jwt_algorithm],  # pinned, so the token cannot choose its own algorithm
                issuer=s.jwt_issuer,
                audience=s.jwt_audience,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthenticationError("The access token is invalid or has expired.") from exc
        roles = claims.get("roles", [])
        if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
            raise AuthenticationError("The access token is invalid or has expired.")
        return Principal(claims["sub"], tuple(roles))


class PasswordService:
    """Argon2 takes tens of milliseconds of CPU time, so it runs in a thread and not on the event loop."""

    def __init__(self) -> None:
        self._hasher = PasswordHasher()
        self._dummy = self._hasher.hash(uuid4().hex)

    def hash(self, password: str) -> str:
        return self._hasher.hash(password)

    async def verify(self, password_hash: str | None, password: str) -> bool:
        """With no hash (unknown user) a dummy is checked, so timing does not reveal which users exist."""
        matches = await asyncio.to_thread(self._matches, password_hash or self._dummy, password)
        return matches and password_hash is not None

    def _matches(self, password_hash: str, password: str) -> bool:
        try:
            return self._hasher.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            return False
