"""Loads a versioned scikit-learn model. Imported only when the sklearn backend is configured.

An artifact is a directory ``<model_dir>/<version>/`` holding ``model.skops`` and ``manifest.json``. The skops format
is used because unpickling a file can execute arbitrary code; skops refuses types that are not explicitly trusted.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import skops.io
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from app.application.features import FEATURE_NAMES
from app.application.ports import ModelInfo, ModelPrediction
from app.infrastructure.ml.base import ThreadedModel


class ModelArtifactError(RuntimeError):
    pass


class SklearnRiskModel(ThreadedModel):
    def __init__(self, info: ModelInfo, estimator: Any, max_concurrency: int = 4) -> None:
        super().__init__(info, max_concurrency)
        self._estimator = estimator

    @classmethod
    def load(cls, model_dir: Path, version: str, max_concurrency: int = 4) -> SklearnRiskModel:
        root = model_dir.resolve()
        folder = (root / version).resolve()
        if folder.parent != root:
            raise ModelArtifactError("the model version must be a plain directory name")
        try:
            manifest = json.loads((folder / "manifest.json").read_text())
            blob = (folder / "model.skops").read_bytes()
        except FileNotFoundError as exc:
            raise ModelArtifactError(f"model artifact '{version}' is incomplete") from exc
        # Detects a corrupted or half-copied file. It does not prove who made it: protect the model directory for that.
        if hashlib.sha256(blob).hexdigest() != manifest["sha256"]:
            raise ModelArtifactError("the model file does not match the checksum in its manifest")
        if manifest["version"] != version:
            raise ModelArtifactError("the manifest belongs to a different version")
        if tuple(manifest["features"]) != FEATURE_NAMES:
            raise ModelArtifactError("the model was trained on a different set of features")
        if untrusted := skops.io.get_untrusted_types(data=blob):
            raise ModelArtifactError(f"the model contains untrusted types: {untrusted}")
        info = ModelInfo(
            version=version,
            threshold=float(manifest["threshold"]),
            reference_histogram=tuple(manifest["reference_histogram"]),
        )
        return cls(info, skops.io.loads(blob, trusted=[]), max_concurrency)

    def _predict(self, features: dict[str, float]) -> ModelPrediction:
        row = np.array([[features[name] for name in FEATURE_NAMES]])
        score = float(self._estimator.predict_proba(row)[0, 1])
        return ModelPrediction(score, self._explain(row))

    def _explain(self, row: Any) -> dict[str, Any]:
        """Exact contributions for scaled logistic regression. For other models we say so instead of guessing."""
        model = self._estimator
        if (
            isinstance(model, Pipeline)
            and len(model.steps) == 2
            and isinstance(model[0], StandardScaler)
            and isinstance(model[1], LogisticRegression)
        ):
            values = model[0].transform(row)[0] * model[1].coef_[0]
            contributions = {name: round(float(v), 4) for name, v in zip(FEATURE_NAMES, values, strict=True)}
            return {"method": "linear_log_odds", "contributions": contributions}
        return {"method": "unsupported"}
