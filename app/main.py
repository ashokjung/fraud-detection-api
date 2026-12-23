from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI

from app.api import health
from app.api.errors import register_error_handlers
from app.api.middleware import BodyLimitMiddleware, RequestContextMiddleware
from app.api.v1 import auth, fraud, transactions
from app.config import Environment, Settings, get_settings
from app.container import build_container
from app.observability.logging import configure_logging
from app.observability.tracing import configure_tracing


def create_app(settings: Settings | None = None) -> FastAPI:
    """Application factory: ``uvicorn --factory app.main:create_app``."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    container = build_container(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await container.close()

    show_docs = settings.environment is not Environment.PRODUCTION
    app = FastAPI(
        title="Fraud Detection API",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if show_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if show_docs else None,
    )
    app.state.container = container
    register_error_handlers(app)
    # The middleware added last runs first.
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(RequestContextMiddleware)

    v1 = APIRouter(prefix="/api/v1")
    for module in (auth, transactions, fraud):
        v1.include_router(module.router)
    app.include_router(v1)
    app.include_router(health.router)
    configure_tracing("fraud-api", settings.otlp_endpoint, container.engine.sync_engine, app)
    return app
