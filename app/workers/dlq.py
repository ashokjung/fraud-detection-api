"""Inspect or replay dead-lettered messages.

    python -m app.workers.dlq list
    python -m app.workers.dlq replay --limit 50

Replaying is safe because the tasks are idempotent. Fix the cause first, or the messages will come straight back.
"""

from __future__ import annotations

import argparse

from kombu.connection import Connection

from app.config import get_settings
from app.workers.celery_app import DEAD_QUEUE, celery_app


def drain(connection: Connection, *, replay: bool, limit: int) -> list[str]:
    seen = []
    queue = DEAD_QUEUE(connection.default_channel)
    queue.declare()
    messages = []
    for _ in range(limit):
        message = queue.get(no_ack=False)
        if message is None:
            break
        messages.append(message)
        _, kwargs, _ = message.payload
        task = message.headers["task"]
        seen.append(f"{message.headers['id']} {task} {kwargs}")
        if replay:
            # Sent as a new message with a fresh retry budget. Removed from the queue only after that succeeded.
            celery_app.send_task(task, kwargs=kwargs, task_id=message.headers["id"])
            message.ack()
    if not replay:
        for message in messages:
            message.requeue()
    return seen


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["list", "replay"])
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    with Connection(get_settings().broker_url.get_secret_value()) as connection:
        lines = drain(connection, replay=args.command == "replay", limit=args.limit)
    print("\n".join(lines) or "The dead-letter queue is empty.")


if __name__ == "__main__":
    main()
