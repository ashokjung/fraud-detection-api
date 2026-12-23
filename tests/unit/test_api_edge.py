"""HTTP behaviour that needs no database: authentication, authorisation, validation and error format."""

import httpx
import pytest

from app.config import get_settings
from app.container import Container, utc_now
from app.main import create_app
from app.security.auth import TokenService


@pytest.fixture
async def client():
    app = create_app(get_settings().model_copy(update={"max_body_bytes": 2_048}))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
    await app.state.container.close()


def headers(role, **extra):
    token, _ = TokenService(get_settings()).issue("someone", (role,))
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": "key-00000001", **extra}


def payload(**changes):
    return {
        "external_id": "pay-1",
        "customer_id": "cust-1",
        "amount": "10.00",
        "currency": "INR",
        "merchant_id": "m-1",
        "merchant_category": "5411",
        "country": "IN",
        "channel": "ecommerce",
        "occurred_at": utc_now().isoformat(),
    } | changes


UUID_ = "7c9e6679-7425-40de-944b-e07fc1f90ae7"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/transactions"),
        ("POST", "/api/v1/transactions/bulk"),
        ("GET", f"/api/v1/transactions/{UUID_}"),
        ("GET", f"/api/v1/transactions/bulk/{UUID_}"),
        ("POST", "/api/v1/fraud/score"),
        ("POST", "/api/v1/fraud/rules"),
        ("GET", "/api/v1/fraud/rules"),
        ("POST", f"/api/v1/fraud/rules/{UUID_}/activate"),
        ("GET", "/api/v1/fraud/alerts"),
        ("POST", "/api/v1/fraud/cases"),
        ("GET", f"/api/v1/fraud/cases/{UUID_}"),
        ("POST", f"/api/v1/fraud/cases/{UUID_}/investigate"),
        ("POST", f"/api/v1/fraud/cases/{UUID_}/resolve"),
    ],
)
async def test_every_business_endpoint_needs_a_token(client, method, path):
    response = await client.request(method, path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize(
    ("role", "method", "path"),
    [
        ("analyst", "POST", "/api/v1/transactions"),
        ("analyst", "POST", "/api/v1/fraud/rules"),
        ("ingestor", "GET", "/api/v1/fraud/alerts"),
        ("ingestor", "GET", "/api/v1/fraud/rules"),
        ("rule_admin", "GET", f"/api/v1/transactions/{UUID_}"),
        ("rule_admin", "GET", f"/api/v1/fraud/cases/{UUID_}"),
        ("unknown", "POST", "/api/v1/fraud/score"),
    ],
)
async def test_roles_are_enforced(client, role, method, path):
    response = await client.request(method, path, headers=headers(role), json={} if method == "POST" else None)
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"amount": "-1"}, "amount"),
        ({"amount": "1.001"}, "amount"),
        ({"amount": "NaN"}, "amount"),
        ({"currency": "rupee"}, "currency"),
        ({"occurred_at": "2026-01-01T10:00:00"}, "occurred_at"),
        ({"occurred_at": "2099-01-01T10:00:00Z"}, "body"),
        ({"occurred_at": "2001-01-01T10:00:00Z"}, "body"),
        ({"channel": "pigeon"}, "channel"),
        ({"card_number": "4111111111111111"}, "card_number"),
        ({"customer_id": "has spaces"}, "customer_id"),
    ],
)
async def test_invalid_transactions(client, changes, field):
    response = await client.post("/api/v1/transactions", json=payload(**changes), headers=headers("ingestor"))
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "validation_failed"
    assert any(field in error["field"] for error in body["errors"])
    assert "4111111111111111" not in response.text  # the rejected value is never echoed


async def test_idempotency_key_is_mandatory(client):
    head = headers("ingestor")
    del head["Idempotency-Key"]
    response = await client.post("/api/v1/transactions", json=payload(), headers=head)
    assert response.status_code == 422
    assert "Idempotency-Key" in response.json()["errors"][0]["field"]


async def test_duplicate_external_ids_inside_a_batch(client):
    body = {"transactions": [payload(), payload()]}
    response = await client.post("/api/v1/transactions/bulk", json=body, headers=headers("ingestor"))
    assert response.status_code == 422


async def test_large_bodies_are_rejected_with_and_without_content_length(client):
    head = headers("ingestor") | {"content-type": "application/json"}

    async def stream():
        for _ in range(10):
            yield b" " * 1_000

    for content in (b" " * 5_000, stream()):
        response = await client.post("/api/v1/transactions", content=content, headers=head)
        assert response.status_code == 413
        assert response.json()["code"] == "body_too_large"
        assert "x-correlation-id" in response.headers


async def test_correlation_id_is_echoed_or_replaced(client):
    good = await client.get("/health/live", headers={"X-Correlation-ID": "trace-12345"})
    bad = await client.get("/health/live", headers={"X-Correlation-ID": "no spaces allowed"})
    assert good.headers["x-correlation-id"] == "trace-12345"
    assert bad.headers["x-correlation-id"] != "no spaces allowed"
    assert good.headers["x-content-type-options"] == "nosniff"


async def test_unknown_paths_use_the_same_error_format(client):
    response = await client.get("/nope")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


async def test_database_outage(client):
    """Redis is down too. The rate limiter lets the request through and the database error becomes a clean 503."""
    response = await client.get(f"/api/v1/fraud/cases/{UUID_}", headers=headers("analyst"))
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.json()["code"] == "database_unavailable"
    assert (await client.get("/health/live")).status_code == 200
    ready = await client.get("/health/ready")
    assert ready.status_code == 503
    assert ready.json() == {"status": "unavailable", "database": "unavailable", "redis": "degraded"}


async def test_bad_cursor(client):
    for cursor in ("%%%", "bm90LWEtY3Vyc29y"):
        response = await client.get("/api/v1/fraud/alerts", params={"cursor": cursor}, headers=headers("analyst"))
        assert response.status_code == 422


async def test_metrics_use_route_templates(client):
    await client.get(f"/api/v1/fraud/cases/{UUID_}")
    text = (await client.get("/metrics")).text
    assert 'route="/api/v1/fraud/cases/{case_id}"' in text
    assert UUID_ not in text


async def test_docs_are_hidden_in_production():
    settings = get_settings().model_copy(update={"environment": "production"})
    from app.config import Environment

    app = create_app(settings.model_copy(update={"environment": Environment.PRODUCTION}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        assert (await http.get("/openapi.json")).status_code == 404
    await app.state.container.close()


def test_openapi_has_every_required_endpoint():
    paths = create_app(get_settings()).openapi()["paths"]
    required = {
        "/api/v1/transactions": "post",
        "/api/v1/transactions/bulk": "post",
        "/api/v1/transactions/{transaction_id}": "get",
        "/api/v1/fraud/score": "post",
        "/api/v1/fraud/rules": "post",
        "/api/v1/fraud/alerts": "get",
        "/api/v1/fraud/cases": "post",
        "/api/v1/fraud/cases/{case_id}": "get",
        "/api/v1/fraud/cases/{case_id}/investigate": "post",
        "/api/v1/fraud/cases/{case_id}/resolve": "post",
    }
    for path, method in required.items():
        assert method in paths[path]
    assert "get" in paths["/api/v1/fraud/rules"]


async def test_connections_are_closed_when_the_server_is_interrupted(monkeypatch):
    closed = []

    async def close(self):
        closed.append(True)

    monkeypatch.setattr(Container, "close", close)
    app = create_app(get_settings())
    with pytest.raises(RuntimeError, match="interrupted"):
        async with app.router.lifespan_context(app):
            raise RuntimeError("interrupted")
    assert closed == [True]
