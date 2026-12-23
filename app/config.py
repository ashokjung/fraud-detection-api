from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.enums import MLMode

PLACEHOLDER = "replace-me"


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    PRODUCTION = "production"


class MLBackend(StrEnum):
    NONE = "none"
    MOCK = "mock"
    SKLEARN = "sklearn"


class Settings(BaseSettings):
    """All configuration comes from FRAUD_* environment variables. Secrets have no defaults on purpose."""

    model_config = SettingsConfigDict(env_prefix="FRAUD_", env_file=".env", extra="ignore")

    environment: Environment = Environment.LOCAL
    log_level: str = "INFO"

    database_url: SecretStr
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=5, ge=0, le=100)
    db_statement_timeout_ms: int = Field(default=5_000, ge=100)
    redis_url: SecretStr
    broker_url: SecretStr

    # HS256: this service issues tokens itself. RS256: an external identity provider does, and we only verify them.
    jwt_algorithm: str = Field(default="HS256", pattern="^(HS256|RS256)$")
    jwt_key: SecretStr
    jwt_issuer: str = "fraud-detection-api"
    jwt_audience: str = "fraud-detection-api"
    jwt_ttl_seconds: int = Field(default=900, ge=60, le=3_600)

    # Key for the HMAC that turns customer and device ids into pseudonyms. Changing it orphans all profiles.
    pii_key: SecretStr

    rate_limit_per_minute: int = Field(default=600, ge=1)
    login_limit_per_minute: int = Field(default=10, ge=1)
    max_body_bytes: int = Field(default=1_048_576, ge=1_024)

    review_at: int = 30
    decline_at: int = 70
    rule_budget_ms: float = Field(default=50, gt=0)
    rule_cache_seconds: int = Field(default=30, ge=1, le=300)

    ml_mode: MLMode = MLMode.OFF
    ml_backend: MLBackend = MLBackend.NONE
    ml_model_dir: Path = Path("models")
    ml_model_version: str = ""
    ml_timeout_ms: int = Field(default=100, ge=1, le=5_000)
    ml_max_concurrency: int = Field(default=4, ge=1, le=64)

    bulk_max_items: int = Field(default=500, ge=1, le=1_000)
    bulk_chunk_size: int = Field(default=50, ge=1, le=500)
    bulk_max_backlog: int = Field(default=50_000, ge=1)
    batch_timeout_minutes: int = Field(default=120, ge=5)
    task_max_retries: int = Field(default=5, ge=0, le=20)
    task_backoff_max_seconds: int = Field(default=300, ge=1)

    otlp_endpoint: str = ""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not 0 < self.review_at < self.decline_at <= 100:
            raise ValueError("thresholds must satisfy 0 < review_at < decline_at <= 100")
        if self.ml_backend is MLBackend.SKLEARN and not self.ml_model_version:
            raise ValueError("ml_model_version is required for the sklearn backend")
        if self.ml_mode is not MLMode.OFF and self.ml_backend is MLBackend.NONE:
            raise ValueError("ml_mode needs an ml_backend")
        secrets = {"pii_key": self.pii_key.get_secret_value()}
        if self.jwt_algorithm == "HS256":
            secrets["jwt_key"] = self.jwt_key.get_secret_value()
        for name, value in secrets.items():
            if len(value) < 32:
                raise ValueError(f"{name} must have at least 32 characters")
            if self.environment is Environment.PRODUCTION and PLACEHOLDER in value:
                raise ValueError(f"{name} still has its placeholder value")
        if self.environment is Environment.PRODUCTION and self.ml_backend is MLBackend.MOCK:
            raise ValueError("the mock model must not be used in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
