import asyncio
import csv
import json
import random
import threading
from datetime import timedelta
from typing import Any, cast

import numpy as np
import pytest
import skops.io

from app.application.features import FEATURE_NAMES
from app.application.ports import ModelInfo, ModelPrediction
from app.application.scoring import ScoringService
from app.config import get_settings
from app.domain.decision import DecisionPolicy
from app.domain.entities import CustomerProfile
from app.domain.enums import Decision, MLMode, MLStatus
from app.domain.rules.engine import RuleEngine
from app.infrastructure.ml.base import ModelBusyError, ThreadedModel
from app.infrastructure.ml.loader import load_model
from app.infrastructure.ml.mock import MockRiskModel
from app.infrastructure.ml.sklearn_model import ModelArtifactError, SklearnRiskModel
from ml.train import TrainingError, choose_threshold, train
from tests.factories import NOW, make_transaction

FEATURES = dict.fromkeys(FEATURE_NAMES, 0.0)


class StubModel:
    def __init__(self, score=0.95, error=None, delay=0.0):
        self.info = ModelInfo("stub-1", threshold=0.8)
        self.score, self.error, self.delay = score, error, delay

    async def predict(self, features):
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return ModelPrediction(self.score)


class NoRules:
    async def active(self, uow):
        return []

    async def invalidate(self): ...


class FakeUow:
    """Just enough of a unit of work for scoring, which only reads."""

    class profiles:
        @staticmethod
        async def get(ref):
            return CustomerProfile(ref)

    class transactions:
        @staticmethod
        async def velocity(txn, windows):
            return {}


async def assess(model, mode=MLMode.ESCALATE):
    service = ScoringService(
        RuleEngine(), DecisionPolicy(ml_mode=mode), NoRules(), model, lambda: NOW, ml_timeout_seconds=0.05
    )
    assessment, _ = await service.assess(cast(Any, FakeUow()), make_transaction())
    return assessment


async def test_model_can_escalate_and_is_recorded():
    assessment = await assess(StubModel())
    assert assessment.decision is Decision.REVIEW
    assert (assessment.ml.status, assessment.ml.model_version) == (MLStatus.SCORED, "stub-1")
    assert tuple(assessment.features) == FEATURE_NAMES


async def test_shadow_mode_records_without_influence():
    assessment = await assess(StubModel(), MLMode.SHADOW)
    assert (assessment.decision, assessment.ml.score) == (Decision.APPROVE, 0.95)


@pytest.mark.parametrize(
    "model", [StubModel(error=RuntimeError("broken")), StubModel(delay=5), None], ids=["error", "timeout", "not-loaded"]
)
async def test_scoring_survives_a_bad_model(model):
    assessment = await assess(model)
    assert (assessment.decision, assessment.ml.status) == (Decision.APPROVE, MLStatus.UNAVAILABLE)


async def test_model_is_not_called_when_switched_off():
    assessment = await assess(StubModel(error=AssertionError("must not be called")), MLMode.OFF)
    assert assessment.ml.status is MLStatus.DISABLED


async def test_calls_are_refused_while_every_thread_is_busy():
    release = threading.Event()

    class SlowModel(ThreadedModel):
        def _predict(self, features):
            release.wait(5)
            return ModelPrediction(0.5)

    model = SlowModel(ModelInfo("slow", 0.5), max_concurrency=1)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.02):
            await model.predict(FEATURES)
    with pytest.raises(ModelBusyError):  # the timed-out call still occupies the thread
        await model.predict(FEATURES)
    release.set()
    await asyncio.sleep(0.05)
    assert (await model.predict(FEATURES)).score == 0.5


async def test_mock_model_is_labelled_and_deterministic():
    model = MockRiskModel()
    low = await model.predict(FEATURES)
    high = await model.predict(FEATURES | {"amount_z_score": 10.0, "is_new_country": 1.0})
    assert model.info.is_mock
    assert low.score < 0.1 < 0.9 < high.score
    assert low.explanation["method"] == "mock_formula"


def write_synthetic_data(path, rows=1500):
    """Made-up data with an obvious pattern. It exercises the pipeline and says nothing about real fraud."""
    rng = random.Random(7)  # noqa: S311
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["occurred_at", *FEATURE_NAMES, "label"])
        for n in range(rows):
            label = int(rng.random() < 0.2)
            features = [rng.gauss(2.0 * label, 1.0) for _ in FEATURE_NAMES]
            writer.writerow([(NOW + timedelta(minutes=n)).isoformat(), *features, label])


@pytest.fixture(scope="module")
def models(tmp_path_factory):
    folder = tmp_path_factory.mktemp("ml")
    write_synthetic_data(folder / "data.csv")
    train(folder / "data.csv", folder / "models", "v1", 0.8)
    return folder / "models"


@pytest.fixture
def artifact(models, tmp_path):
    """A copy that a test may damage."""
    folder = tmp_path / "v1"
    folder.mkdir()
    for file in (models / "v1").iterdir():
        (folder / file.name).write_bytes(file.read_bytes())
    return folder


def edit_manifest(folder, **changes):
    path = folder / "manifest.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | changes))


async def test_trained_model_round_trip(models):
    model = SklearnRiskModel.load(models, "v1")
    low = await model.predict(dict.fromkeys(FEATURE_NAMES, -1.0))
    high = await model.predict(dict.fromkeys(FEATURE_NAMES, 3.0))
    assert low.score < 0.1 < 0.9 < high.score
    assert not model.info.is_mock
    assert high.explanation["method"] == "linear_log_odds"
    assert set(high.explanation["contributions"]) == set(FEATURE_NAMES)


def test_manifest_reports_held_out_metrics(models):
    manifest = json.loads((models / "v1" / "manifest.json").read_text())
    assert set(manifest["test_metrics"]) == {
        "examples",
        "fraud_examples",
        "precision",
        "recall",
        "roc_auc",
        "average_precision",
    }
    assert manifest["test_metrics"]["examples"] == 300
    assert sum(manifest["reference_histogram"]) == 300


def test_damaged_model_file_is_refused(artifact):
    with (artifact / "model.skops").open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(ModelArtifactError, match="checksum"):
        SklearnRiskModel.load(artifact.parent, "v1")


@pytest.mark.parametrize(
    ("changes", "message"), [({"version": "v2"}, "different version"), ({"features": ["amount"]}, "different set")]
)
def test_mismatched_manifest_is_refused(artifact, changes, message):
    edit_manifest(artifact, **changes)
    with pytest.raises(ModelArtifactError, match=message):
        SklearnRiskModel.load(artifact.parent, "v1")


def test_missing_artifact_and_path_traversal(models):
    with pytest.raises(ModelArtifactError, match="incomplete"):
        SklearnRiskModel.load(models, "v9")
    with pytest.raises(ModelArtifactError, match="plain directory"):
        SklearnRiskModel.load(models, "../../etc")


def test_untrusted_types_are_refused(artifact):
    import hashlib

    blob = skops.io.dumps(EvilEstimator())
    (artifact / "model.skops").write_bytes(blob)
    edit_manifest(artifact, sha256=hashlib.sha256(blob).hexdigest())
    with pytest.raises(ModelArtifactError, match="untrusted"):
        SklearnRiskModel.load(artifact.parent, "v1")


class EvilEstimator:
    def predict_proba(self, x):
        raise AssertionError("must never run")


def test_loader_survives_a_broken_artifact(tmp_path):
    settings = get_settings().model_copy(
        update={"ml_backend": "sklearn", "ml_model_version": "v1", "ml_model_dir": tmp_path}
    )
    assert load_model(settings) is None
    assert load_model(get_settings()) is None


def test_training_refuses_bad_input(tmp_path, models):
    write_synthetic_data(tmp_path / "small.csv", rows=50)
    with pytest.raises(TrainingError, match="at least 20"):
        train(tmp_path / "small.csv", tmp_path, "v1", 0.8)
    with pytest.raises(TrainingError, match="version"):
        train(tmp_path / "small.csv", tmp_path, "../v1", 0.8)
    with pytest.raises(FileExistsError):  # a published version is never overwritten
        train(models.parent / "data.csv", models, "v1", 0.8)


def test_threshold_selection():
    y = np.array([0, 0, 1, 0, 1, 1])
    scores = np.array([0.1, 0.2, 0.3, 0.4, 0.8, 0.9])
    assert choose_threshold(y, scores, 1.0) == 0.8
    assert choose_threshold(y, scores, 0.7) == 0.3
    with pytest.raises(TrainingError):
        choose_threshold(np.array([1, 0]), np.array([0.1, 0.9]), 0.9)
