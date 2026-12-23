import re
from contextvars import ContextVar
from uuid import uuid4

correlation_id: ContextVar[str] = ContextVar("correlation_id", default="-")

_ACCEPTED = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def accept_or_create(value: str | None) -> str:
    """Use the caller's id only if it is harmless, so that nobody can inject text into our logs."""
    return value if value and _ACCEPTED.fullmatch(value) else uuid4().hex
