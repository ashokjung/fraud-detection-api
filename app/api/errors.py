"""Every error leaves the API as application/problem+json (RFC 9457) with a stable ``code``."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException

from app.domain import errors
from app.observability.context import correlation_id

logger = logging.getLogger(__name__)

PROBLEM_JSON = "application/problem+json"

_STATUS: dict[type[errors.FraudPlatformError], int] = {
    errors.NotFoundError: 404,
    errors.ConflictError: 409,
    errors.IdempotencyMismatchError: 422,
    errors.ValidationFailedError: 422,
    errors.RuleLimitError: 422,
    errors.AuthenticationError: 401,
    errors.PermissionDeniedError: 403,
    errors.RateLimitedError: 429,
    errors.BackpressureError: 503,
}


def problem(
    status: int,
    code: str,
    detail: str,
    *,
    problems: Sequence[dict[str, Any]] = (),
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code,
        "detail": detail,
        "correlation_id": correlation_id.get(),
    }
    if problems:
        body["errors"] = list(problems)
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON, headers=headers)


async def _domain_error(_: Request, exc: errors.FraudPlatformError) -> JSONResponse:
    status = next((code for cls, code in _STATUS.items() if isinstance(exc, cls)), 500)
    headers = {}
    if isinstance(exc, (errors.RateLimitedError, errors.BackpressureError)):
        headers["Retry-After"] = str(exc.retry_after)
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return problem(status, exc.code, exc.message, headers=headers)


async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    # The rejected value is left out on purpose: it may be personal data.
    problems = [
        {"field": ".".join(str(part) for part in error["loc"]), "message": error["msg"]} for error in exc.errors()
    ]
    return problem(422, "validation_failed", "The request is not valid.", problems=problems)


async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
    code = HTTPStatus(exc.status_code).phrase.lower().replace(" ", "_")
    headers = dict(exc.headers) if exc.headers else None
    return problem(exc.status_code, code, str(exc.detail), headers=headers)


async def _database_unavailable(_: Request, exc: Exception) -> JSONResponse:
    logger.error("database_unavailable", extra={"error": type(exc).__name__})
    return problem(503, "database_unavailable", "Try again shortly.", headers={"Retry-After": "5"})


async def _database_error(request: Request, exc: DBAPIError) -> JSONResponse:
    if exc.connection_invalidated:
        return await _database_unavailable(request, exc)
    logger.error("database_error", exc_info=exc)
    return problem(500, "internal_error", "An unexpected error occurred.")


def register_error_handlers(app: FastAPI) -> None:
    handlers: dict[type[Exception], Any] = {
        errors.FraudPlatformError: _domain_error,
        RequestValidationError: _validation_error,
        HTTPException: _http_error,
        OperationalError: _database_unavailable,
        InterfaceError: _database_unavailable,
        PoolTimeoutError: _database_unavailable,
        ConnectionError: _database_unavailable,
        DBAPIError: _database_error,
    }
    for error, handler in handlers.items():
        app.add_exception_handler(error, handler)
