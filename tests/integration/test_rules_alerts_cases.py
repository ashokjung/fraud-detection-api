import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

BIG = {"type": "amount_threshold", "currency": "INR", "threshold": "1000"}


async def decision(api, payload, **changes):
    return (await api("analyst").post("/fraud/score", payload(**changes))).json()["decision"]


async def test_rule_versions_activation_and_rollback(api, payload, add_rule):
    first = await add_rule(BIG, activate=False)
    assert (first["version"], first["status"]) == (1, "draft")
    assert await decision(api, payload, amount="5000.00") == "approve"  # drafts have no effect

    admin = api("rule_admin")
    await admin.post(f"/fraud/rules/{first['id']}/activate")
    assert await decision(api, payload, amount="5000.00") == "review"

    second = await add_rule(BIG | {"threshold": "10000"})
    assert second["version"] == 2
    assert await decision(api, payload, amount="5000.00") == "approve"

    active = (await admin.get("/fraud/rules", status="active")).json()["items"]
    assert [rule["version"] for rule in active] == [2]

    await admin.post(f"/fraud/rules/{first['id']}/activate")  # roll back
    assert await decision(api, payload, amount="5000.00") == "review"

    history = (await admin.get(f"/fraud/rules/{first['id']}/history")).json()
    assert [event["action"] for event in history] == ["rule.activated", "rule.activated", "rule.created"]
    assert history[0]["details"]["replaced_versions"] == [2]


async def test_deactivation(api, payload, add_rule):
    rule = await add_rule(BIG)
    admin = api("rule_admin")
    assert (await admin.post(f"/fraud/rules/{rule['id']}/deactivate")).json()["status"] == "inactive"
    assert await decision(api, payload, amount="5000.00") == "approve"
    assert (await admin.post(f"/fraud/rules/{rule['id']}/deactivate")).status_code == 409
    assert (await admin.post(f"/fraud/rules/{uuid4()}/activate")).status_code == 404
    assert (await admin.get(f"/fraud/rules/{uuid4()}/history")).status_code == 404


async def test_simultaneous_versions_get_different_numbers(add_rule):
    rules = await asyncio.gather(*(add_rule(BIG) for _ in range(5)))
    assert sorted(rule["version"] for rule in rules) == [1, 2, 3, 4, 5]


async def test_rule_filters_and_pages(api, add_rule):
    for n in range(5):
        await add_rule(BIG, key=f"rule-{n}", activate=n % 2 == 0)
    admin = api("rule_admin")
    seen, cursor = [], None
    while True:
        page = (await admin.get("/fraud/rules", limit=2, **({"cursor": cursor} if cursor else {}))).json()
        seen += [rule["key"] for rule in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"rule-{n}" for n in reversed(range(5))]
    assert len((await admin.get("/fraud/rules", status="draft")).json()["items"]) == 2
    assert (await admin.get("/fraud/rules", type="velocity")).json()["items"] == []
    assert (await admin.get("/fraud/rules", type="nonsense")).status_code == 422
    assert len((await admin.get("/fraud/rules", key="rule-3")).json()["items"]) == 1


async def test_unsafe_rule_is_refused(api):
    body = {"key": "bad", "name": "Bad rule", "weight": 10, "params": {"type": "python", "code": "import os"}}
    assert (await api("rule_admin").post("/fraud/rules", body)).status_code == 422


@pytest.fixture
def make_alert(api, payload, container):
    async def make(**changes):
        txn = (await api("ingestor").post("/transactions", payload(amount="5000.00", **changes))).json()
        assert await container.generate_alert(UUID(txn["id"]))
        alerts = (await api("analyst").get("/fraud/alerts")).json()["items"]
        return next(alert["id"] for alert in alerts if alert["transaction_id"] == txn["id"])

    return make


async def test_alert_generation_is_idempotent(api, payload, add_rule, container):
    await add_rule(BIG)
    txn = (await api("ingestor").post("/transactions", payload(amount="5000.00"))).json()
    results = await asyncio.gather(*(container.generate_alert(UUID(txn["id"])) for _ in range(5)))
    assert sorted(results) == [False, False, False, False, True]


async def test_alert_filters(api, add_rule, make_alert):
    await add_rule(BIG)
    await make_alert()
    analyst = api("analyst")
    assert len((await analyst.get("/fraud/alerts", min_score=40, decision="review")).json()["items"]) == 1
    assert (await analyst.get("/fraud/alerts", min_score=41)).json()["items"] == []
    assert (await analyst.get("/fraud/alerts", status="closed")).json()["items"] == []
    assert (await analyst.get("/fraud/alerts", created_from="2099-01-01T00:00:00Z")).json()["items"] == []
    assert len((await analyst.get("/fraud/alerts", created_to="2099-01-01T00:00:00Z")).json()["items"]) == 1


async def test_case_from_alert_to_resolution(api, add_rule, make_alert):
    await add_rule(BIG)
    alerts = [await make_alert(), await make_alert()]
    analyst = api("analyst", "asha")
    opened = await analyst.post("/fraud/cases", {"title": "Two large payments", "alert_ids": alerts})
    assert opened.status_code == 201
    case = opened.json()
    assert case["status"] == "open"
    assert set(case["alert_ids"]) == set(alerts)
    path = f"/fraud/cases/{case['id']}"

    early = await analyst.post(f"{path}/resolve", {"resolution": "false_positive", "note": "too early"})
    assert early.status_code == 409
    assert early.json()["code"] == "invalid_state_transition"

    taken = (await analyst.post(f"{path}/investigate", {"note": "called the customer"})).json()
    assert (taken["status"], taken["assignee"]) == ("investigating", "asha")

    note = "card 4111 1111 1111 1111, mail joe@example.com"
    resolved = (await analyst.post(f"{path}/resolve", {"resolution": "confirmed_fraud", "note": note})).json()
    assert (resolved["status"], resolved["resolution"]) == ("resolved", "confirmed_fraud")
    assert resolved["notes"][1]["text"] == "card [card ending 1111], mail [email]"
    assert (await analyst.get(path)).json() == resolved
    assert len((await analyst.get("/fraud/alerts", status="closed")).json()["items"]) == 2
    assert (await analyst.post(f"{path}/investigate", {})).status_code == 409


async def test_case_rules(api, add_rule, make_alert):
    await add_rule(BIG)
    mine, other = await make_alert(), await make_alert(customer_id="cust-2")
    analyst = api("analyst")

    async def open_case(*ids):
        return (await analyst.post("/fraud/cases", {"title": "Case", "alert_ids": list(ids)})).status_code

    assert await open_case(mine, other) == 422  # different customers
    assert await open_case(str(uuid4())) == 404
    assert await open_case(mine) == 201
    assert await open_case(mine) == 409  # already in a case
    assert (await analyst.get(f"/fraud/cases/{uuid4()}")).status_code == 404
    assert (await analyst.post(f"/fraud/cases/{uuid4()}/investigate", {})).status_code == 404


async def test_two_analysts_cannot_take_the_same_case_or_alert(api, add_rule, make_alert):
    await add_rule(BIG)
    alert = await make_alert()
    body = {"title": "Race", "alert_ids": [alert]}
    opened = await asyncio.gather(*(api("analyst", f"a{n}").post("/fraud/cases", body) for n in range(4)))
    assert sorted(response.status_code for response in opened) == [201, 409, 409, 409]
    case = next(response.json() for response in opened if response.status_code == 201)
    path = f"/fraud/cases/{case['id']}/investigate"
    taken = await asyncio.gather(*(api("analyst", f"a{n}").post(path, {}) for n in range(4)))
    assert sorted(response.status_code for response in taken) == [200, 409, 409, 409]


async def test_audit_trail_cannot_be_changed(add_rule, container):
    await add_rule(BIG)
    for statement in ("UPDATE audit_events SET actor = 'x'", "DELETE FROM audit_events"):
        with pytest.raises(DBAPIError, match="append-only"):
            async with container.engine.begin() as connection:
                await connection.execute(text(statement))
