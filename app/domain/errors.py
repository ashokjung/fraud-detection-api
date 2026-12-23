"""Domain errors. The API layer maps each class to an HTTP status; the domain knows nothing about HTTP."""


class FraudPlatformError(Exception):
    code = "internal_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotFoundError(FraudPlatformError):
    code = "not_found"


class ConflictError(FraudPlatformError):
    code = "conflict"


class InvalidTransitionError(ConflictError):
    code = "invalid_state_transition"


class IdempotencyMismatchError(FraudPlatformError):
    code = "idempotency_key_reused"


class RuleLimitError(FraudPlatformError):
    code = "rule_limit_exceeded"


class ValidationFailedError(FraudPlatformError):
    code = "validation_failed"


class AuthenticationError(FraudPlatformError):
    code = "unauthenticated"


class PermissionDeniedError(FraudPlatformError):
    code = "forbidden"


class RateLimitedError(FraudPlatformError):
    code = "rate_limited"

    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class BackpressureError(FraudPlatformError):
    """The bulk backlog is full. Callers should retry later rather than have us buffer without limit."""

    code = "backlog_full"

    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after
