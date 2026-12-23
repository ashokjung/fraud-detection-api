"""Rule parameters.

Rules are data, never code: there is no expression language, regex or ``eval``. Every number and list has an upper
bound, so the cost of evaluating a rule is known when it is created.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MAX_WINDOW_SECONDS = 86_400

Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Country = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
MerchantCategory = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")]
Amount = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]


class _Params(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AmountThresholdParams(_Params):
    """Matches when the amount reaches a limit in one currency. No implicit currency conversion."""

    type: Literal["amount_threshold"] = "amount_threshold"
    currency: Currency
    threshold: Amount


class VelocityParams(_Params):
    """Matches when a customer exceeds a count, or a total in one currency, within a sliding window."""

    type: Literal["velocity"] = "velocity"
    window_seconds: int = Field(ge=10, le=MAX_WINDOW_SECONDS)
    max_count: int | None = Field(default=None, ge=1, le=10_000)
    max_total: Amount | None = None
    currency: Currency | None = None

    @model_validator(mode="after")
    def _check(self) -> VelocityParams:
        if self.max_count is None and self.max_total is None:
            raise ValueError("set max_count, max_total or both")
        if (self.max_total is None) != (self.currency is None):
            raise ValueError("max_total and currency must be set together")
        return self


class GeographyParams(_Params):
    """Matches a listed country, or a country that is new for an established customer."""

    type: Literal["unusual_geography"] = "unusual_geography"
    high_risk_countries: tuple[Country, ...] = Field(default=(), max_length=250)
    flag_new_country: bool = True
    min_history: int = Field(default=5, ge=1, le=1_000)

    @model_validator(mode="after")
    def _check(self) -> GeographyParams:
        if not self.high_risk_countries and not self.flag_new_country:
            raise ValueError("set high_risk_countries, flag_new_country or both")
        return self


class MerchantCategoryParams(_Params):
    type: Literal["merchant_category"] = "merchant_category"
    categories: tuple[MerchantCategory, ...] = Field(min_length=1, max_length=250)


class DeviceChannelParams(_Params):
    """Matches when every configured signal is present (channel AND new device, if both are set)."""

    type: Literal["device_channel"] = "device_channel"
    channels: tuple[Literal["card_present", "ecommerce", "mobile", "atm", "bank_transfer"], ...] = Field(
        default=(), max_length=5
    )
    flag_new_device: bool = False
    min_history: int = Field(default=5, ge=1, le=1_000)

    @model_validator(mode="after")
    def _check(self) -> DeviceChannelParams:
        if not self.channels and not self.flag_new_device:
            raise ValueError("set channels, flag_new_device or both")
        return self


class BaselineDeviationParams(_Params):
    """Matches when the amount is far above the customer's own average in that currency."""

    type: Literal["baseline_deviation"] = "baseline_deviation"
    z_score: float = Field(default=3.0, ge=1.0, le=20.0)
    min_history: int = Field(default=10, ge=5, le=1_000)


type RuleParams = Annotated[
    AmountThresholdParams
    | VelocityParams
    | GeographyParams
    | MerchantCategoryParams
    | DeviceChannelParams
    | BaselineDeviationParams,
    Field(discriminator="type"),
]
