from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config import Settings


def create_engine(settings: Settings, *, pool_size: int | None = None) -> AsyncEngine:
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_size=pool_size or settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=5,  # fail fast when the pool is exhausted instead of queueing requests for 30 seconds
        pool_pre_ping=True,
        pool_recycle=1_800,
        hide_parameters=True,  # keeps bound values (customer data) out of exception messages
        connect_args={
            "timeout": 5,
            "server_settings": {
                "statement_timeout": str(settings.db_statement_timeout_ms),
                "idle_in_transaction_session_timeout": "30000",
                "application_name": "fraud-detection-api",
            },
        },
    )
