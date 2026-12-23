"""A small load generator for the ingest endpoint. It measures one machine, not your production capacity.

    FRAUD_USER_PASSWORD=... python scripts/load_test.py --requests 3000 --concurrency 20

Raise FRAUD_RATE_LIMIT_PER_MINUTE for the API first, or most requests will be answered with 429.
"""

import argparse
import asyncio
import os
import random
import statistics
import time
import uuid
from collections import Counter

import httpx
from smoke_test import payment


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--user", default="admin")
    parser.add_argument("--requests", type=int, default=3000)
    parser.add_argument("--concurrency", type=int, default=20)
    args = parser.parse_args()
    remaining = iter(range(args.requests))
    durations: list[float] = []
    codes: Counter[int] = Counter()

    async with httpx.AsyncClient(base_url=args.url, timeout=30) as http:
        form = {"username": args.user, "password": os.environ["FRAUD_USER_PASSWORD"]}
        token = (await http.post("/api/v1/auth/token", data=form)).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        async def client() -> None:
            for _ in remaining:
                customer = f"load-{random.randrange(500)}"  # noqa: S311
                amount = f"{random.uniform(1, 5000):.2f}"  # noqa: S311
                body = payment(customer_id=customer, amount=amount)
                started = time.perf_counter()
                response = await http.post(
                    "/api/v1/transactions", json=body, headers=headers | {"Idempotency-Key": uuid.uuid4().hex}
                )
                durations.append((time.perf_counter() - started) * 1000)
                codes[response.status_code] += 1

        started = time.perf_counter()
        await asyncio.gather(*(client() for _ in range(args.concurrency)))
        elapsed = time.perf_counter() - started

    cuts = statistics.quantiles(durations, n=100)
    print(f"{args.requests / elapsed:.0f} requests/s, status codes {dict(codes)}")
    print(f"latency ms: p50 {cuts[49]:.0f}, p95 {cuts[94]:.0f}, p99 {cuts[98]:.0f}")


if __name__ == "__main__":
    asyncio.run(main())
