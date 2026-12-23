"""The only place where rule and model results meet.

The rule score is a sum of weights capped at 100, not a probability. The model score is a separate number between 0
and 1. They are never averaged: the model may only escalate an approve to a review.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.entities import MLOutcome, RuleOutcome
from app.domain.enums import Decision, MLMode, MLStatus


@dataclass(frozen=True, slots=True)
class DecisionPolicy:
    review_at: int = 30
    decline_at: int = 70
    ml_mode: MLMode = MLMode.OFF

    def __post_init__(self) -> None:
        if not 0 < self.review_at < self.decline_at <= 100:
            raise ValueError("thresholds must satisfy 0 < review_at < decline_at <= 100")

    def decide(self, rules: RuleOutcome, ml: MLOutcome) -> tuple[Decision, tuple[str, ...]]:
        reasons = [hit.explanation for hit in rules.hits]
        if rules.score >= self.decline_at:
            decision = Decision.DECLINE
        elif rules.score >= self.review_at:
            decision = Decision.REVIEW
        else:
            decision = Decision.APPROVE

        if rules.degraded:
            reasons.append(f"Rules that could not be evaluated: {', '.join(rules.failed_rules)}.")
            if decision is Decision.APPROVE:
                decision = Decision.REVIEW

        if (
            self.ml_mode is MLMode.ESCALATE
            and decision is Decision.APPROVE
            and ml.status is MLStatus.SCORED
            and ml.score is not None
            and ml.threshold is not None
            and ml.score >= ml.threshold
        ):
            decision = Decision.REVIEW
            reasons.append(f"Model {ml.model_version} scored {ml.score:.3f} (threshold {ml.threshold:.3f}).")
        return decision, tuple(reasons)
