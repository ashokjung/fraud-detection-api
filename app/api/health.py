import asyncio
import logging

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.exceptions import RedisError
from sqlalchemy import text

from app.api.deps import ContainerDep

logger = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)


@router.get("/health/live")
async def live() -> dict[str, str]:
    """No dependencies: restarting this process would not repair a database."""
    return {"status": "ok"}


@router.get("/health/ready")
async def ready(response: Response, container: ContainerDep) -> dict[str, str]:
    """The database is required. Redis is not, and the broker is never used by the API."""
    result = {"status": "ok", "database": "ok", "redis": "ok"}
    try:
        async with asyncio.timeout(2), container.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("not_ready", extra={"error": type(exc).__name__})
        response.status_code = 503
        result |= {"status": "unavailable", "database": "unavailable"}
    try:
        await container.redis.ping()
    except RedisError:
        result["redis"] = "degraded"
    return result


@router.get("/metrics")
async def prometheus() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
