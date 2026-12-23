import math

from app.application.ports import ModelInfo, ModelPrediction
from app.infrastructure.ml.base import ThreadedModel


class MockRiskModel(ThreadedModel):
    """A hand-written formula for local development. It was not trained on anything and says nothing about real fraud.

    Settings refuse to start with this model in production.
    """

    _WEIGHTS = {"amount_z_score": 0.6, "is_new_country": 1.2, "is_new_device": 0.8, "is_card_not_present": 0.3}  # noqa: RUF012
    _BIAS = -3.0

    def __init__(self, max_concurrency: int = 4) -> None:
        super().__init__(ModelInfo(version="mock-1", threshold=0.8, is_mock=True), max_concurrency)

    def _predict(self, features: dict[str, float]) -> ModelPrediction:
        contributions = {name: weight * features[name] for name, weight in self._WEIGHTS.items()}
        score = 1 / (1 + math.exp(-(self._BIAS + sum(contributions.values()))))
        return ModelPrediction(score, {"method": "mock_formula", "contributions": contributions})
