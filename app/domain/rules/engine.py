from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping

from app.domain.entities import Rule, RuleHit, RuleOutcome
from app.domain.enums import RuleStatus
from app.domain.errors import RuleLimitError
from app.domain.rules.evaluators import EVALUATORS, EvaluationContext, Evaluator
from app.domain.rules.params import VelocityParams

logger = logging.getLogger(__name__)

MAX_ACTIVE_RULES = 100
MAX_DISTINCT_WINDOWS = 10
MAX_SCORE = 100


def velocity_windows(rules: Iterable[Rule]) -> tuple[int, ...]:
    """Windows that must be fetched before evaluation. One query serves them all."""
    return tuple(sorted({r.params.window_seconds for r in rules if isinstance(r.params, VelocityParams)}))


def check_rule_set(rules: list[Rule]) -> None:
    """Guard applied before a rule is activated and again before every evaluation."""
    if len(rules) > MAX_ACTIVE_RULES:
        raise RuleLimitError(f"At most {MAX_ACTIVE_RULES} rules can be active.")
    if len(velocity_windows(rules)) > MAX_DISTINCT_WINDOWS:
        raise RuleLimitError(f"Active rules can use at most {MAX_DISTINCT_WINDOWS} distinct velocity windows.")


class RuleEngine:
    """Evaluates active rules in priority order and adds up the weights of those that match.

    A rule that raises, or that is not reached within the time budget, is reported in ``failed_rules``.
    It never counts as "no match", so the decision policy can fail safe.
    """

    def __init__(
        self,
        evaluators: Mapping[str, Evaluator] = EVALUATORS,
        budget_ms: float = 50.0,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._evaluators = evaluators
        self._budget = budget_ms / 1000
        self._clock = clock

    def evaluate(self, rules: Iterable[Rule], ctx: EvaluationContext) -> RuleOutcome:
        active = sorted((r for r in rules if r.status is RuleStatus.ACTIVE), key=lambda r: (r.priority, r.key))
        check_rule_set(active)
        deadline = self._clock() + self._budget
        hits: list[RuleHit] = []
        failed: list[str] = []
        for rule in active:
            if self._clock() > deadline:
                failed.append(rule.key)
                continue
            try:
                explanation = self._evaluators[rule.type](rule.params, ctx)
            except Exception:
                logger.exception("rule_failed", extra={"rule_key": rule.key, "rule_version": rule.version})
                failed.append(rule.key)
                continue
            if explanation:
                hits.append(RuleHit(rule.key, rule.version, rule.type, rule.weight, explanation))
        return RuleOutcome(
            score=min(MAX_SCORE, sum(hit.weight for hit in hits)),
            hits=tuple(hits),
            evaluated=len(active) - len(failed),
            failed_rules=tuple(failed),
        )
