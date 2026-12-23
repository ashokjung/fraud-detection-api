"""Real PostgreSQL, Redis and RabbitMQ.

Testcontainers starts them when Docker is available. To use services that already run, set all three of
TEST_DATABASE_URL, TEST_REDIS_URL and TEST_BROKER_URL. The database is emptied before every test.
"""

import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from app.config import Settings, get_settings
from app.container import utc_now
from app.infrastructure.db.models import Base
from app.main import create_app
from app.security.auth import TokenService

ROOT = Path(__file__).parents[2]
INTEGRATION = Path(__file__).parent


def pytest_collection_modifyitems(items):
    for item in items:
        if INTEGRATION in item.path.parents:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def service_urls() -> Iterator[dict[str, str]]:
    names = {
        "FRAUD_DATABASE_URL": "TEST_DATABASE_URL",
        "FRAUD_REDIS_URL": "TEST_REDIS_URL",
        "FRAUD_BROKER_URL": "TEST_BROKER_URL",
    }
    if all(name in os.environ for name in names.values()):
        yield {setting: os.environ[name] for setting, name in names.items()}
        return

    from testcontainers.community.postgres import PostgresContainer
    from testcontainers.community.rabbitmq import RabbitMqContainer
    from testcontainers.community.redis import RedisContainer

    with (
        PostgresContainer("postgres:17-alpine", driver="asyncpg") as postgres,
        RedisContainer("redis:8-alpine") as redis,
        RabbitMqContainer("rabbitmq:4-alpine") as rabbit,
    ):
        yield {
            "FRAUD_DATABASE_URL": postgres.get_connection_url(),
            "FRAUD_REDIS_URL": f"redis://{redis.get_container_host_ip()}:{redis.get_exposed_port(6379)}/0",
            "FRAUD_BROKER_URL": (
                f"amqp://{rabbit.username}:{rabbit.password}@"
                f"{rabbit.get_container_host_ip()}:{rabbit.get_exposed_port(5672)}//"
            ),
        }


@pytest.fixture(scope="session")
def service_env(service_urls) -> dict[str, str]:
    return {
        **os.environ,
        **service_urls,
        "FRAUD_TASK_MAX_RETRIES": "1",
        "FRAUD_TASK_BACKOFF_MAX_SECONDS": "1",
        "FRAUD_BULK_CHUNK_SIZE": "10",
    }


@pytest.fixture(scope="session")
def migrated(service_env) -> None:
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=service_env, check=True)


@pytest.fixture
def settings(service_urls, migrated) -> Settings:
    urls = {name.removeprefix("FRAUD_").lower(): value for name, value in service_urls.items()}
    return Settings.model_validate(get_settings().model_dump() | urls | {"bulk_chunk_size": 10})


@pytest.fixture
async def app(settings):
    application = create_app(settings)
    container = application.state.container
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with container.engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    await container.redis.flushdb()
    yield application
    await container.close()


@pytest.fixture
def container(app):
    return app.state.container


@pytest.fixture
async def http(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


class Api:
    """A small client: signs in with a role and adds an Idempotency-Key to every POST."""

    def __init__(self, http, settings, role, subject):
        self._http = http
        token, _ = TokenService(settings).issue(subject, (role,))
        self._headers = {"Authorization": f"Bearer {token}"}

    async def post(self, path, json=None, key=None):
        headers = self._headers | {"Idempotency-Key": key or uuid4().hex}
        return await self._http.post(f"/api/v1{path}", json=json, headers=headers)

    async def get(self, path, **params):
        return await self._http.get(f"/api/v1{path}", params=params, headers=self._headers)


@pytest.fixture
def api(http, settings):
    return lambda role, subject=None: Api(http, settings, role, subject or role)


@pytest.fixture
def payload():
    def make(**changes):
        return {
            "external_id": uuid4().hex,
            "customer_id": "cust-1",
            "amount": "100.00",
            "currency": "INR",
            "merchant_id": "m-1",
            "merchant_category": "5411",
            "country": "IN",
            "channel": "ecommerce",
            "device_id": "dev-1",
            "occurred_at": (utc_now() - timedelta(seconds=1)).isoformat(),
        } | changes

    return make


@pytest.fixture
def add_rule(api):
    async def add(params, key="test-rule", weight=40, activate=True):
        admin = api("rule_admin")
        body = {"key": key, "name": "Test rule", "params": params, "weight": weight}
        rule = (await admin.post("/fraud/rules", body)).json()
        if activate:
            response = await admin.post(f"/fraud/rules/{rule['id']}/activate")
            assert response.status_code == 200, response.text
        return rule

    return add
