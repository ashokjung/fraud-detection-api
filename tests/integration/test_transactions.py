import asyncio
from uuid import uuid4

from sqlalchemy import text

BIG = {"type": "amount_threshold", "currency": "INR", "threshold": "1000"}


async def scalar(container, sql):
    async with container.engine.connect() as connection:
        return await connection.scalar(text(sql))


async def test_ingest_score_and_read_back(api, payload, add_rule):
    await add_rule(BIG, key="big-amount")
    shop = api("ingestor", "shop-1")
    created = await shop.post("/transactions", payload(amount="2500.00"))
    assert created.status_code == 201
    body = created.json()
    assert body["assessment"]["decision"] == "review"
    assert body["assessment"]["rules"]["score"] == 40
    assert body["assessment"]["rules"]["hits"][0]["rule_key"] == "big-amount"
    assert body["assessment"]["ml"]["status"] == "disabled"
    assert (await shop.get(f"/transactions/{body['id']}")).json() == body


async def test_raw_identifiers_are_never_stored(api, payload, container):
    await api("ingestor").post("/transactions", payload(customer_id="very-secret-customer", device_id="secret-device"))
    await api("ingestor").post(
        "/transactions/bulk", {"transactions": [payload(customer_id="very-secret-customer", device_id="secret-device")]}
    )
    for table in ("transactions", "risk_assessments", "customer_profiles", "idempotency_keys", "batch_items", "outbox"):
        dump = await scalar(container, f"SELECT coalesce(string_agg(t::text, ' '), '') FROM {table} t")
        assert "secret" not in dump, table


async def test_a_client_only_sees_its_own_transactions(api, payload):
    created = (await api("ingestor", "shop-1").post("/transactions", payload())).json()
    path = f"/transactions/{created['id']}"
    assert (await api("ingestor", "shop-2").get(path)).status_code == 404
    assert (await api("analyst").get(path)).status_code == 200
    assert (await api("analyst").get(f"/transactions/{uuid4()}")).status_code == 404


async def test_same_key_and_body_is_replayed(api, payload, container):
    shop, body = api("ingestor"), payload()
    first = await shop.post("/transactions", body, key="same-key-1")
    second = await shop.post("/transactions", body, key="same-key-1")
    assert second.status_code == 201
    assert second.json() == first.json()
    assert second.headers["idempotency-replayed"] == "true"
    assert "idempotency-replayed" not in first.headers
    assert await scalar(container, "SELECT count(*) FROM transactions") == 1


async def test_same_key_with_another_body_is_refused(api, payload):
    shop = api("ingestor")
    await shop.post("/transactions", payload(), key="same-key-1")
    response = await shop.post("/transactions", payload(), key="same-key-1")
    assert response.status_code == 422
    assert response.json()["code"] == "idempotency_key_reused"


async def test_keys_and_external_ids_belong_to_one_client(api, payload):
    body = payload()
    for shop in ("shop-1", "shop-2"):
        assert (await api("ingestor", shop).post("/transactions", body, key="same-key-1")).status_code == 201


async def test_same_external_id_with_a_new_key_is_a_conflict_and_leaves_no_key(api, payload, container):
    shop, body = api("ingestor"), payload()
    await shop.post("/transactions", body)
    response = await shop.post("/transactions", body)
    assert response.status_code == 409
    assert await scalar(container, "SELECT count(*) FROM idempotency_keys") == 1


async def test_twenty_simultaneous_retries_create_one_transaction(api, payload, container):
    shop, body = api("ingestor"), payload()
    responses = await asyncio.gather(*(shop.post("/transactions", body, key="same-key-1") for _ in range(20)))
    assert {response.status_code for response in responses} == {201}
    assert len({response.json()["id"] for response in responses}) == 1
    assert await scalar(container, "SELECT count(*) FROM transactions") == 1
    assert await scalar(container, "SELECT transaction_count FROM customer_profiles") == 1


async def test_simultaneous_payments_cannot_slip_past_the_velocity_limit(api, payload, add_rule):
    """Without the per-customer lock, parallel requests would not see each other."""
    await add_rule({"type": "velocity", "window_seconds": 600, "max_count": 5}, weight=80)
    shop = api("ingestor")
    now = payload()["occurred_at"]
    responses = await asyncio.gather(*(shop.post("/transactions", payload(occurred_at=now)) for _ in range(12)))
    decisions = sorted(response.json()["assessment"]["decision"] for response in responses)
    assert decisions == ["approve"] * 5 + ["decline"] * 7


async def test_declined_payments_do_not_teach_the_profile(api, payload, add_rule, container):
    await add_rule(BIG, weight=90)
    await api("ingestor").post("/transactions", payload())
    declined = await api("ingestor").post("/transactions", payload(amount="999999.00", country="BR"))
    assert declined.json()["assessment"]["decision"] == "decline"
    assert await scalar(container, "SELECT transaction_count FROM customer_profiles") == 1
    assert await scalar(container, "SELECT countries::text FROM customer_profiles") == "{IN}"


async def test_scoring_alone_stores_nothing(api, payload, add_rule, container):
    await add_rule(BIG)
    response = await api("analyst").post("/fraud/score", payload(amount="5000.00"))
    assert response.json()["decision"] == "review"
    for table in ("transactions", "risk_assessments", "customer_profiles", "outbox"):
        assert await scalar(container, f"SELECT count(*) FROM {table}") == 0


async def test_rate_limit(api, payload, container):
    container.settings.rate_limit_per_minute = 3
    analyst = api("analyst")
    codes = [(await analyst.get("/fraud/alerts")).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    limited = await analyst.get("/fraud/alerts")
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    assert (await api("analyst", "someone-else").get("/fraud/alerts")).status_code == 200
