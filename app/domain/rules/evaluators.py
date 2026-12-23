"""One small, pure evaluator per rule type (Strategy pattern, using plain functions).

An evaluator receives facts that were fetched beforehand and returns an explanation if it matched, otherwise ``None``.
It performs no I/O, so rules are tested without HTTP or a database.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.domain.entities import CustomerProfile, Transaction, VelocityFact
from app.domain.rules.params import (
    AmountThresholdParams,
    BaselineDeviationParams,
    DeviceChannelParams,
    GeographyParams,
    MerchantCategoryParams,
    VelocityParams,
)


@dataclass(frozen=True, slots=True)
class EvaluationContext:
    transaction: Transaction
    profile: CustomerProfile
    velocity: Mapping[int, VelocityFact] = field(default_factory=dict)  # keyed by window in seconds


def amount_threshold(p: AmountThresholdParams, ctx: EvaluationContext) -> str | None:
    txn = ctx.transaction
    if txn.currency == p.currency and txn.amount >= p.threshold:
        return f"Amount {txn.amount} {txn.currency} is at or above the limit of {p.threshold} {p.currency}."
    return None


def velocity(p: VelocityParams, ctx: EvaluationContext) -> str | None:
    # A missing fact is a programming error. The KeyError surfaces as a failed rule instead of a silent "no match".
    fact = ctx.velocity[p.window_seconds]
    if p.max_count is not None and fact.count > p.max_count:
        return f"{fact.count} transactions in {p.window_seconds}s (limit {p.max_count})."
    if p.max_total is not None and p.currency is not None and ctx.transaction.currency == p.currency:
        total = fact.amounts.get(p.currency, Decimal(0))
        if total > p.max_total:
            return f"Total of {total} {p.currency} in {p.window_seconds}s (limit {p.max_total})."
    return None


def unusual_geography(p: GeographyParams, ctx: EvaluationContext) -> str | None:
    country, profile = ctx.transaction.country, ctx.profile
    if country in p.high_risk_countries:
        return f"Country {country} is on this rule's high-risk list."
    if p.flag_new_country and profile.transaction_count >= p.min_history and country not in profile.countries:
        return f"First transaction from {country} after {profile.transaction_count} earlier transactions."
    return None


def merchant_category(p: MerchantCategoryParams, ctx: EvaluationContext) -> str | None:
    category = ctx.transaction.merchant_category
    return f"Merchant category {category} is monitored." if category in p.categories else None


def device_channel(p: DeviceChannelParams, ctx: EvaluationContext) -> str | None:
    txn, profile = ctx.transaction, ctx.profile
    reasons = []
    if p.channels:
        if txn.channel not in p.channels:
            return None
        reasons.append(f"channel is {txn.channel}")
    if p.flag_new_device:
        if profile.transaction_count < p.min_history:
            return None
        if txn.device_ref is not None and txn.device_ref in profile.devices:
            return None
        reasons.append("device is missing" if txn.device_ref is None else "device was not seen before")
    return f"Matched because {' and '.join(reasons)}."


def baseline_deviation(p: BaselineDeviationParams, ctx: EvaluationContext) -> str | None:
    txn = ctx.transaction
    stats = ctx.profile.amounts.get(txn.currency)
    if stats is None or stats.count < p.min_history:
        return None
    # A customer who always pays the same amount has no spread. The floor stops tiny changes from matching.
    spread = max(stats.stddev, abs(stats.mean) * 0.05, 0.01)
    z = (float(txn.amount) - stats.mean) / spread
    if z >= p.z_score:
        return f"Amount is {z:.1f} deviations above the customer's {txn.currency} average (limit {p.z_score})."
    return None


Evaluator = Callable[[Any, EvaluationContext], str | None]

EVALUATORS: dict[str, Evaluator] = {
    "amount_threshold": amount_threshold,
    "velocity": velocity,
    "unusual_geography": unusual_geography,
    "merchant_category": merchant_category,
    "device_channel": device_channel,
    "baseline_deviation": baseline_deviation,
}
