"""A real Celery worker process on a real RabbitMQ: delivery, retries and dead-lettering."""

import asyncio
import os
import signal
import subprocess
import sys

import pytest
from kombu.connection import Connection
from sqlalchemy import text

from app.workers import dlq
from app.workers.celery_app import BULK_QUEUE, DEAD_QUEUE, DEFAULT_QUEUE
from tests.integration.conftest import ROOT


@pytest.fixture
def broker(settings):
    with Connection(settings.broker_url.get_secret_value()) as connection:
        for queue in (DEFAULT_QUEUE, BULK_QUEUE, DEAD_QUEUE):
            bound = queue(connection.default_channel)
            bound.declare()
            bound.purge()
        yield connection


@pytest.fixture
def worker(service_env, app, broker, tmp_path):
    log = (tmp_path / "worker.log").open("w+")
    command = ["-m", "celery", "-A", "app.workers.celery_app", "worker", "--beat", "--concurrency=2", "--loglevel=INFO"]
    command += ["--queues=fraud.default,fraud.bulk", f"--schedule={tmp_path / 'beat'}"]
    process = subprocess.Popen(
        [sys.executable, *command],
        cwd=ROOT,
        env=service_env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    yield process
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(20)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
    log.seek(0)
    print(log.read())  # pytest shows this when the test fails


async def eventually(check):
    async with asyncio.timeout(60):
        while not (result := await check()):  # noqa: ASYNC110 - the change happens in another process
            await asyncio.sleep(0.25)
        return result


async def finished_batch(shop, batch_id):
    status = (await shop.get(f"/transactions/bulk/{batch_id}")).json()
    return status if status["completed_at"] else None


async def test_batch_is_processed_and_alerts_appear(worker, api, payload, add_rule):
    await add_rule({"type": "amount_threshold", "currency": "INR", "threshold": "1000"})
    shop, analyst = api("ingestor"), api("analyst")
    items = [payload(amount="5000.00" if n < 4 else "10.00") for n in range(35)]
    batch_id = (await shop.post("/transactions/bulk", {"transactions": items})).json()["batch_id"]

    status = await eventually(lambda: finished_batch(shop, batch_id))
    assert (status["status"], status["counts"]["processed"]) == ("completed", 35)

    async def four_alerts():
        return len((await analyst.get("/fraud/alerts")).json()["items"]) == 4

    await eventually(four_alerts)


async def test_poison_item_is_retried_then_dead_lettered_without_blocking_others(
    request, api, payload, container, broker
):
    shop = api("ingestor")
    body = {"transactions": [payload() for _ in range(5)]}
    batch_id = (await shop.post("/transactions/bulk", body)).json()["batch_id"]
    async with container.engine.begin() as connection:
        await connection.execute(
            text('UPDATE batch_items SET payload = payload || \'{"amount": "broken"}\' WHERE position = 1')
        )
    request.getfixturevalue("worker")  # started only now, so it cannot see the batch before the damage is done

    status = await eventually(lambda: finished_batch(shop, batch_id))
    assert status["status"] == "completed_with_errors"
    assert status["counts"] == {"pending": 0, "processed": 4, "duplicate": 0, "failed": 1}
    assert status["problems"][0]["error"] == "retries_exhausted"

    async def dead_letters():
        return dlq.drain(broker, replay=False, limit=10)

    letters = await eventually(dead_letters)
    assert len(letters) == 1
    assert "fraud.process_chunk" in letters[0]
    assert batch_id in letters[0]

    # Replaying is harmless: the message goes back to its queue and finds nothing left to do.
    assert len(dlq.drain(broker, replay=True, limit=10)) == 1
    assert dlq.drain(broker, replay=False, limit=10) == []
