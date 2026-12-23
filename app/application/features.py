"""Model features, built from the same facts the rules use but independent of any rule."""

import math

from app.domain.rules.evaluators import EvaluationContext

FEATURE_NAMES = (
    "log_amount",
    "amount_z_score",
    "hour_of_day",
    "is_new_country",
    "is_new_device",
    "is_card_not_present",
    "log_history",
)


def build_features(ctx: EvaluationContext) -> dict[str, float]:
    txn, profile = ctx.transaction, ctx.profile
    stats = profile.amounts.get(txn.currency)
    z_score = 0.0
    if stats is not None and stats.count > 1:
        spread = max(stats.stddev, abs(stats.mean) * 0.05, 0.01)
        z_score = max(-10.0, min(10.0, (float(txn.amount) - stats.mean) / spread))
    has_history = profile.transaction_count > 0
    return {
        "log_amount": math.log1p(float(txn.amount)),
        "amount_z_score": z_score,
        "hour_of_day": float(txn.occurred_at.hour),
        "is_new_country": float(has_history and txn.country not in profile.countries),
        "is_new_device": float(has_history and txn.device_ref not in profile.devices),
        "is_card_not_present": float(txn.channel in {"ecommerce", "mobile"}),
        "log_history": math.log1p(profile.transaction_count),
    }
