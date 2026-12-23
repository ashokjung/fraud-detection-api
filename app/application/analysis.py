from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from app.application.ports import Clock, RiskModel, UnitOfWorkFactory
from app.domain.drift import psi

MIN_SAMPLE = 200


@dataclass(slots=True)
class AnalyseDrift:
    """Compare recent model scores with the distribution recorded when the model was trained."""

    uow_factory: UnitOfWorkFactory
    model: RiskModel | None
    clock: Clock

    async def __call__(self, window: timedelta = timedelta(days=1)) -> dict[str, Any]:
        if self.model is None or not self.model.info.reference_histogram:
            return {"status": "skipped", "reason": "no model with a reference distribution is loaded"}
        info = self.model.info
        async with self.uow_factory() as uow:
            recent = await uow.transactions.score_histogram(self.clock() - window, info.version)
            report: dict[str, Any] = {"model_version": info.version, "sample_size": sum(recent)}
            if sum(recent) < MIN_SAMPLE:
                report |= {"status": "insufficient_data"}
            else:
                value = psi(info.reference_histogram, recent)
                status = "stable" if value < 0.1 else "watch" if value < 0.25 else "drifted"
                report |= {"status": status, "psi": round(value, 4), "histogram": recent}
            await uow.reports.add("score_drift", report)
            await uow.commit()
        return report
