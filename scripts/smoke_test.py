"""End-to-end check of a running stack: ingest, bulk, worker, alert, case.

    FRAUD_USER_PASSWORD=... python scripts/smoke_test.py --user admin [--url http://localhost:8000]

The user needs the admin role and the starter rules must be active (see the README).
"""

import argparse
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx


def payment(**changes: object) -> dict[str, object]:
    return {
        "external_id": f"smoke-{uuid.uuid4().hex}",
        "customer_id": f"smoke-{uuid.uuid4().hex}",
        "amount": "250000.00",
        "currency": "INR",
        "merchant_id": "smoke",
        "merchant_category": "5732",
        "country": "IN",
        "channel": "ecommerce",
        "occurred_at": (datetime.now(UTC) - timedelta(seconds=2)).isoformat(),
    } | changes


def check(condition: bool, what: str) -> None:
    print("ok  " if condition else "FAIL", what)
    if not condition:
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--user", default="admin")
    args = parser.parse_args()
    http = httpx.Client(base_url=args.url, timeout=10)

    try:
        ready = http.get("/health/ready").status_code == 200
    except httpx.TransportError:
        ready = False
    check(ready, f"API is ready at {args.url}")
    form = {"username": args.user, "password": os.environ["FRAUD_USER_PASSWORD"]}
    token = http.post("/api/v1/auth/token", data=form)
    check(token.status_code == 200, "signed in")
    http.headers["Authorization"] = f"Bearer {token.json()['access_token']}"

    def post(path: str, body: dict[str, object], key: str | None = None) -> httpx.Response:
        return http.post(f"/api/v1{path}", json=body, headers={"Idempotency-Key": key or uuid.uuid4().hex})

    body, key = payment(), uuid.uuid4().hex
    first, second = post("/transactions", body, key), post("/transactions", body, key)
    check(first.status_code == 201, "transaction accepted")
    check(first.json()["assessment"]["decision"] == "review", "large payment sent to review")
    check(second.json() == first.json(), "repeated request returned the same answer")

    batch = post("/transactions/bulk", {"transactions": [payment(amount="10.00") for _ in range(100)]}).json()
    status: dict[str, object] = {}
    alert = None
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not (status.get("completed_at") and alert):
        status = http.get(batch["status_url"]).json()
        alerts = http.get("/api/v1/fraud/alerts", params={"status": "open", "limit": 100}).json()["items"]
        alert = next((a["id"] for a in alerts if a["transaction_id"] == first.json()["id"]), None)
        time.sleep(0.5)
    check(status.get("status") == "completed", "batch of 100 processed by the bulk worker")
    check(alert is not None, "alert created by the default worker")

    case = post("/fraud/cases", {"title": "Smoke test", "alert_ids": [alert]}).json()
    path = f"/fraud/cases/{case['id']}"
    check(post(f"{path}/investigate", {}).status_code == 200, "case taken")
    resolved = post(f"{path}/resolve", {"resolution": "false_positive", "note": "smoke test"})
    check(resolved.json()["status"] == "resolved", "case resolved")


if __name__ == "__main__":
    main()
