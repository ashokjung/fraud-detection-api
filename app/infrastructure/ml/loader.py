import logging

from app.application.ports import RiskModel
from app.config import MLBackend, Settings

logger = logging.getLogger(__name__)


def load_model(settings: Settings) -> RiskModel | None:
    """Load the configured model. A broken artifact is reported but never stops the service: rules work without it."""
    if settings.ml_backend is MLBackend.NONE:
        return None
    if settings.ml_backend is MLBackend.MOCK:
        from app.infrastructure.ml.mock import MockRiskModel

        return MockRiskModel(settings.ml_max_concurrency)
    try:
        from app.infrastructure.ml.sklearn_model import SklearnRiskModel

        return SklearnRiskModel.load(settings.ml_model_dir, settings.ml_model_version, settings.ml_max_concurrency)
    except Exception:
        logger.exception("model_not_loaded", extra={"model_version": settings.ml_model_version})
        return None
