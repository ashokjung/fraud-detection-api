import csv
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import cli
from app.application.analysis import AnalyseDrift
from app.application.features import FEATURE_NAMES
from app.application.ports import ModelInfo, User
from app.container import utc_now
from app.domain.entities import Assessment, MLOutcome
from app.domain.enums import CaseResolution, Decision, MLStatus
from app.infrastructure.db.repositories import purge_expired
from app.infrastructure.messaging.outbox import relay_outbox
from ml import export
from tests.factories import NOW, make_outcome, make_transaction
from tests.integration.conftest import ROOT

BIG = {"type": "amount_threshold", "currency": "INR", "threshold": "1000"}


def test_models_match_the_migrations_and_downgrade_works(service_env, migrated):
    for command in (["check"], ["downgrade", "base"], ["upgrade", "head"]):
        subprocess.run([sys.executable, "-m", "alembic", *command], cwd=ROOT, env=service_env, check=True)


async def test_velocity_windows_and_currencies(container):
    async with container.uow() as uow:
        for seconds, amount, currency in [(30, 10, "INR"), (59, 20, "USD"), (60, 40, "INR"), (300, 80, "INR")]:
            txn = make_transaction(
                occurred_at=NOW - timedelta(seconds=seconds), amount=Decimal(amount), currency=currency
            )
            assert await uow.transactions.add(txn)
        await uow.transactions.add(make_transaction(customer_ref="someone-else"))
        await uow.transactions.add(make_transaction(occurred_at=NOW + timedelta(seconds=1)))  # later: not counted
        current = make_transaction(amount=Decimal(1))
        await uow.transactions.add(current)
        facts = await uow.transactions.velocity(current, (60, 600))
        assert await uow.transactions.velocity(current, ()) == {}
    assert facts[60].count == 3  # the lower edge of the window is exclusive
    assert facts[60].amounts == {"INR": Decimal(11), "USD": Decimal(20)}
    assert facts[600].count == 5
    assert facts[600].amounts["INR"] == Decimal(131)


async def test_leaving_a_unit_of_work_without_commit_rolls_back(container):
    async with container.uow() as uow:
        await uow.users.upsert(User("ghost", "hash", ("admin",)))
    async with container.uow() as uow:
        assert await uow.users.get("ghost") is None


class Publisher:
    def __init__(self, fail_after=None):
        self.sent, self.fail_after = [], fail_after

    def publish(self, task, payload, message_id, correlation_id):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise ConnectionError("broker down")
        self.sent.append((task, payload, correlation_id))


async def test_outbox_keeps_messages_until_the_broker_takes_them(api, payload, add_rule, container):
    await add_rule(BIG)
    for _ in range(3):
        await api("ingestor").post("/transactions", payload(amount="5000.00"))
    flaky = Publisher(fail_after=1)
    assert await relay_outbox(container.engine, flaky) == 1
    healthy = Publisher()
    assert await relay_outbox(container.engine, healthy) == 2
    assert await relay_outbox(container.engine, healthy) == 0
    ids = [message[1]["transaction_id"] for message in flaky.sent + healthy.sent]
    assert len(set(ids)) == 3
    assert healthy.sent[0][0] == "fraud.generate_alert"
    assert healthy.sent[0][2] != "-"


async def test_batches_survive_redelivery_and_report_duplicates(api, payload, container):
    shop, known = api("ingestor"), payload()
    await shop.post("/transactions", known)
    accepted = await shop.post("/transactions/bulk", {"transactions": [known, *(payload() for _ in range(24))]})
    assert accepted.status_code == 202
    batch_id = UUID(accepted.json()["batch_id"])

    publisher = Publisher()
    await relay_outbox(container.engine, publisher)
    chunks = [message[1] for message in publisher.sent]
    assert [(chunk["start"], chunk["end"]) for chunk in chunks] == [(0, 10), (10, 20), (20, 25)]
    await container.process_chunk(batch_id, 0, 10)
    status = (await shop.get(f"/transactions/bulk/{batch_id}")).json()
    assert (status["status"], status["counts"]["pending"]) == ("processing", 15)

    for _ in range(2):  # every message is delivered twice
        for chunk in chunks:
            await container.process_chunk(batch_id, chunk["start"], chunk["end"])
    status = (await shop.get(f"/transactions/bulk/{batch_id}")).json()
    assert status["status"] == "completed"
    assert status["counts"] == {"pending": 0, "processed": 24, "duplicate": 1, "failed": 0}
    assert status["problems"][0]["external_id"] == known["external_id"]
    assert (await api("ingestor", "other").get(f"/transactions/bulk/{batch_id}")).status_code == 404
    async with container.engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 25


async def test_backpressure(api, payload, container):
    container.submit_batch.max_backlog = 3
    shop = api("ingestor")
    assert (await shop.post("/transactions/bulk", {"transactions": [payload(), payload()]})).status_code == 202
    refused = await shop.post("/transactions/bulk", {"transactions": [payload(), payload()]})
    assert refused.status_code == 503
    assert refused.json()["code"] == "backlog_full"
    assert refused.headers["retry-after"] == "30"
    container.settings.bulk_max_items = 1
    assert (await shop.post("/transactions/bulk", {"transactions": [payload(), payload()]})).status_code == 422


async def test_stuck_batches_are_closed(api, payload, container):
    shop = api("ingestor")
    batch_id = (await shop.post("/transactions/bulk", {"transactions": [payload()]})).json()["batch_id"]
    assert await container.process_chunk.fail_stuck(timedelta(hours=1)) == 0
    assert await container.process_chunk.fail_stuck(timedelta(seconds=-1)) == 1
    status = (await shop.get(f"/transactions/bulk/{batch_id}")).json()
    assert status["status"] == "completed_with_errors"
    assert status["problems"][0]["error"] == "processing_timed_out"


async def test_purge_removes_only_expired_operational_rows(api, payload, container):
    await api("ingestor").post("/transactions", payload())
    async with AsyncSession(container.engine) as session, session.begin():
        assert await purge_expired(session, now=utc_now()) == 0
        assert await purge_expired(session, now=utc_now() + timedelta(days=60)) == 1
        assert await session.scalar(text("SELECT count(*) FROM transactions")) == 1


class ReferenceModel:
    info = ModelInfo("m1", 0.8, reference_histogram=(900, 50, 20, 10, 5, 5, 4, 3, 2, 1))

    async def predict(self, features):
        raise AssertionError("drift analysis must not call the model")


async def add_scores(container, scores):
    async with container.uow() as uow:
        for score in scores:
            txn = make_transaction()
            await uow.transactions.add(txn)
            ml = MLOutcome(MLStatus.SCORED, score=score, model_version="m1", threshold=0.8)
            await uow.transactions.add_assessment(
                Assessment(uuid4(), txn.id, Decision.APPROVE, make_outcome(), ml, (), utc_now())
            )
        await uow.commit()


async def test_drift_report(container):
    analyse = AnalyseDrift(container.uow, ReferenceModel(), utc_now)
    assert (await analyse())["status"] == "insufficient_data"
    await add_scores(container, [0.05] * 100 + [0.95] * 200)
    report = await analyse()
    assert report["status"] == "drifted"
    assert report["histogram"] == [100, 0, 0, 0, 0, 0, 0, 0, 0, 200]
    assert (await AnalyseDrift(container.uow, None, utc_now)())["status"] == "skipped"


async def test_redis_outage_does_not_stop_scoring(api, payload, add_rule, container, monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError

    await add_rule(BIG)

    async def down(*args, **kwargs):
        raise RedisConnectionError("down")

    for method in ("get", "set", "delete", "eval"):
        monkeypatch.setattr(container.redis, method, down)
    response = await api("ingestor").post("/transactions", payload(amount="5000.00"))
    assert response.json()["assessment"]["decision"] == "review"


async def test_a_corrupt_cache_entry_is_ignored(api, payload, add_rule, container):
    await add_rule(BIG)
    await container.redis.set("fraud:rules:active:v1", b"{broken")
    response = await api("ingestor").post("/transactions", payload(amount="5000.00"))
    assert response.json()["assessment"]["decision"] == "review"


async def test_login(http, container):
    await cli.create_user(container, "asha", "a-long-password", ["analyst"])

    async def login(password, username="asha"):
        return await http.post("/api/v1/auth/token", data={"username": username, "password": password})

    good = await login("a-long-password")
    headers = {"Authorization": f"Bearer {good.json()['access_token']}"}
    assert (await http.get("/api/v1/fraud/alerts", headers=headers)).status_code == 200
    assert (await login("wrong")).status_code == 401
    assert (await login("wrong")).json()["detail"] == (await login("x", "nobody")).json()["detail"]
    async with container.uow() as uow:
        actions = [event.action for event in await uow.audit.history("user", ["asha"], 10)]
    assert actions == ["login.failed", "login.failed", "login.succeeded", "user.saved"]


async def test_login_attempts_are_limited(http, container):
    container.settings.login_limit_per_minute = 2
    codes = [
        (await http.post("/api/v1/auth/token", data={"username": "asha", "password": "x"})).status_code
        for _ in range(3)
    ]
    assert codes == [401, 401, 429]


async def test_starter_rules_are_added_once(container):
    assert len(await cli.seed_rules(container, activate=True)) == len(cli.STARTER_RULES)
    assert await cli.seed_rules(container, activate=True) == []
    async with container.uow() as uow:
        assert len(await uow.rules.active()) == len(cli.STARTER_RULES)


@pytest.mark.parametrize("resolution", [CaseResolution.CONFIRMED_FRAUD, CaseResolution.INCONCLUSIVE])
async def test_training_export(api, payload, add_rule, container, settings, monkeypatch, tmp_path, resolution):
    await add_rule(BIG)
    txn = (await api("ingestor").post("/transactions", payload(amount="5000.00"))).json()
    await container.generate_alert(UUID(txn["id"]))
    analyst = api("analyst")
    alert = (await analyst.get("/fraud/alerts")).json()["items"][0]["id"]
    case = (await analyst.post("/fraud/cases", {"title": "Case", "alert_ids": [alert]})).json()["id"]
    await analyst.post(f"/fraud/cases/{case}/investigate", {})
    await analyst.post(f"/fraud/cases/{case}/resolve", {"resolution": resolution, "note": "done"})

    monkeypatch.setattr(export, "get_settings", lambda: settings)
    count = await export.export(tmp_path / "data.csv")
    rows = list(csv.DictReader((tmp_path / "data.csv").open()))
    assert count == len(rows) == (1 if resolution is CaseResolution.CONFIRMED_FRAUD else 0)
    if rows:
        assert set(rows[0]) == {"occurred_at", *FEATURE_NAMES, "label"}
        assert rows[0]["label"] == "1"


async def test_health(http):
    response = await http.get("/health/ready")
    assert response.json() == {"status": "ok", "database": "ok", "redis": "ok"}


def test_command_line(service_env, app):
    env = service_env | {"FRAUD_USER_PASSWORD": "a-long-password"}

    def run(*args):
        command = [sys.executable, "-m", "app.cli", *args]
        return subprocess.run(command, cwd=ROOT, env=env, check=True, capture_output=True, text=True).stdout

    assert "Saved user asha" in run("create-user", "asha", "--roles", "analyst", "ingestor")
    assert "card-velocity" in run("seed-rules", "--activate")
    assert "all exist already" in run("seed-rules")
