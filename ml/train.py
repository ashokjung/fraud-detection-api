"""Train, evaluate and package a model from labelled data.

    python -m ml.train training.csv --version 2027-01-a --min-precision 0.8

The data is split by time (60% train, 20% validation, 20% test), because a random split would let the model learn from
the future. The threshold is chosen on the validation part; the reported metrics come from the untouched test part.
This repository ships no trained model: the numbers are only meaningful for the data you supply.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import sklearn
import skops.io
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    precision_recall_curve,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from app.application.features import FEATURE_NAMES
from app.domain.drift import histogram

MIN_PER_CLASS = 20


class TrainingError(ValueError):
    pass


def load(path: Path) -> tuple[Any, Any]:
    with path.open(newline="") as handle:
        rows = sorted(csv.DictReader(handle), key=lambda row: datetime.fromisoformat(row["occurred_at"]))
    x = np.array([[float(row[name]) for name in FEATURE_NAMES] for row in rows])
    y = np.array([int(row["label"]) for row in rows])
    return x, y


def choose_threshold(y: Any, scores: Any, min_precision: float) -> float:
    """The threshold that catches the most fraud while keeping the required precision."""
    precision, recall, thresholds = precision_recall_curve(y, scores)
    allowed = [(r, t) for p, r, t in zip(precision, recall, thresholds, strict=False) if p >= min_precision and r > 0]
    if not allowed:
        raise TrainingError(f"no threshold reaches a precision of {min_precision} on the validation data")
    return float(max(allowed)[1])


def train(data: Path, output: Path, version: str, min_precision: float) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", version):
        raise TrainingError("the version may only hold letters, digits, dots, dashes and underscores")
    x, y = load(data)
    first, second = int(len(y) * 0.6), int(len(y) * 0.8)
    parts = {"train": slice(0, first), "validation": slice(first, second), "test": slice(second, None)}
    for name, part in parts.items():
        if min(int((y[part] == 1).sum()), int((y[part] == 0).sum())) < MIN_PER_CLASS:
            raise TrainingError(f"the {name} part needs at least {MIN_PER_CLASS} examples of each class")

    model = make_pipeline(StandardScaler(), LogisticRegression(class_weight="balanced", max_iter=1_000))
    model.fit(x[parts["train"]], y[parts["train"]])
    validation = model.predict_proba(x[parts["validation"]])[:, 1]
    threshold = choose_threshold(y[parts["validation"]], validation, min_precision)
    test, truth = model.predict_proba(x[parts["test"]])[:, 1], y[parts["test"]]

    folder = output / version
    folder.mkdir(parents=True)  # fails if the version exists: published versions never change
    blob = skops.io.dumps(model)
    manifest = {
        "version": version,
        "created_at": datetime.now(UTC).isoformat(),
        "sklearn_version": sklearn.__version__,
        "sha256": hashlib.sha256(blob).hexdigest(),
        "features": list(FEATURE_NAMES),
        "threshold": threshold,
        "reference_histogram": histogram(validation.tolist()),
        "test_metrics": {
            "examples": len(truth),
            "fraud_examples": int(truth.sum()),
            "precision": float(precision_score(truth, test >= threshold, zero_division=0)),
            "recall": float(recall_score(truth, test >= threshold)),
            "roc_auc": float(roc_auc_score(truth, test)),
            "average_precision": float(average_precision_score(truth, test)),
        },
    }
    (folder / "model.skops").write_bytes(blob)
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("data", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", type=Path, default=Path("models"))
    parser.add_argument("--min-precision", type=float, default=0.8)
    args = parser.parse_args()
    try:
        manifest = train(args.data, args.output, args.version, args.min_precision)
    except TrainingError as exc:
        raise SystemExit(f"Not trained: {exc}") from exc
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
