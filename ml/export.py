"""Export labelled training data: the features stored at scoring time, joined to the outcome of resolved cases.

    python -m ml.export training.csv

Only transactions that raised an alert ever get a label. A model trained on this file alone therefore knows nothing
about fraud the rules missed. Add confirmed chargebacks and a random sample of approved payments before trusting it.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
from pathlib import Path

from sqlalchemy import select

from app.application.features import FEATURE_NAMES
from app.config import get_settings
from app.domain.enums import CaseResolution
from app.infrastructure.db.models import AlertRow, AssessmentRow, CaseRow, TransactionRow
from app.infrastructure.db.session import create_engine

LABELS: dict[str | None, int] = {CaseResolution.CONFIRMED_FRAUD.value: 1, CaseResolution.FALSE_POSITIVE.value: 0}


async def export(path: Path) -> int:
    engine = create_engine(get_settings(), pool_size=1)
    query = (
        select(TransactionRow.occurred_at, AssessmentRow.features, CaseRow.resolution)
        .join(AssessmentRow, AssessmentRow.transaction_id == TransactionRow.id)
        .join(AlertRow, AlertRow.transaction_id == TransactionRow.id)
        .join(CaseRow, CaseRow.id == AlertRow.case_id)
        .where(CaseRow.resolution.in_(list(LABELS)))
        .order_by(TransactionRow.occurred_at)
    )
    count = 0
    try:
        async with engine.connect() as connection:
            rows = await connection.stream(query)
            # File access runs in a thread, in blocks of rows, so it does not block the event loop.
            with await asyncio.to_thread(path.open, "w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["occurred_at", *FEATURE_NAMES, "label"])
                async for block in rows.partitions(1_000):
                    lines = [
                        [occurred_at.isoformat(), *(features[name] for name in FEATURE_NAMES), LABELS[resolution]]
                        for occurred_at, features, resolution in block
                    ]
                    await asyncio.to_thread(writer.writerows, lines)
                    count += len(lines)
    finally:
        await engine.dispose()
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", type=Path)
    path = parser.parse_args().output
    print(f"Wrote {asyncio.run(export(path))} rows to {path}")


if __name__ == "__main__":
    main()
