"""Plain ASGI middleware: no response buffering, and context variables reach the endpoint."""

from __future__ import annotations

import contextlib
import logging
import time

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import problem
from app.observability import metrics
from app.observability.context import accept_or_create, correlation_id

logger = logging.getLogger("app.access")

_QUIET = {"/health/live", "/health/ready", "/metrics"}


def _route_template(scope: Scope) -> str:
    """The path with ids replaced by their parameter names. Real paths would create endless metric labels."""
    if scope.get("route") is None:
        return "unmatched"
    names = {str(value): f"{{{name}}}" for name, value in scope.get("path_params", {}).items()}
    return "/".join(names.get(part, part) for part in scope["path"].split("/"))


class RequestContextMiddleware:
    """Correlation id, security headers, access log, metrics and the last-resort error handler."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = accept_or_create(Headers(scope=scope).get("x-correlation-id"))
        token = correlation_id.set(request_id)
        started = time.perf_counter()
        status = 0

        async def send_with_headers(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Correlation-ID"] = request_id
                headers["X-Content-Type-Options"] = "nosniff"
                headers.setdefault("Cache-Control", "no-store")
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            logger.exception("unhandled_error")
            if status:
                raise  # the response has already started, so it cannot be replaced
            await problem(500, "internal_error", "An unexpected error occurred.")(scope, receive, send_with_headers)
        finally:
            elapsed = time.perf_counter() - started
            route = _route_template(scope)
            if scope["path"] not in _QUIET:
                metrics.REQUESTS.labels(method=scope["method"], route=route, status=str(status)).inc()
                metrics.LATENCY.labels(method=scope["method"], route=route).observe(elapsed)
                logger.info(
                    "request",
                    extra={
                        "method": scope["method"],
                        "route": route,
                        "status": status,
                        "duration_ms": round(elapsed * 1000, 1),
                    },
                )
            correlation_id.reset(token)


class _BodyTooLargeError(Exception):
    pass


class BodyLimitMiddleware:
    """Rejects large bodies while they are being read, whatever Content-Length claims."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_bytes:
            await self._reject(scope, receive, send)
            return
        received = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLargeError
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal started
            started = True
            # FastAPI turns errors raised while it reads the body into a 400. Replace that with the right answer.
            if received <= self.max_bytes:
                await send(message)

        with contextlib.suppress(_BodyTooLargeError):
            await self.app(scope, limited_receive, tracked_send)
        if received > self.max_bytes:
            await self._reject(scope, receive, send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        await problem(413, "body_too_large", f"The limit is {self.max_bytes} bytes.")(scope, receive, send)
