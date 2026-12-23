import itertools
from decimal import Decimal

import pytest

from app.domain.decision import DecisionPolicy
from app.domain.entities import MLOutcome
from app.domain.enums import Decision, MLMode, MLStatus, RuleStatus
from app.domain.errors import RuleLimitError
from app.domain.rules.engine import RuleEngine, check_rule_set, velocity_windows
from app.domain.rules.evaluators import EVALUATORS
from tests.factories import make_context, make_outcome, make_rule, make_transaction

MATCHES = {"type": "amount_threshold", "currency": "INR", "threshold": "1"}
MISSES = {"type": "amount_threshold", "currency": "INR", "threshold": "999999"}


def test_weights_add_up_and_misses_add_nothing():
    rules = [make_rule(MATCHES, key="a", weight=20), make_rule(MATCHES, key="b", weight=15), make_rule(MISSES, key="c")]
    outcome = RuleEngine().evaluate(rules, make_context())
    assert (outcome.score, outcome.evaluated, outcome.degraded) == (35, 3, False)
    assert [hit.rule_key for hit in outcome.hits] == ["a", "b"]
    assert outcome.hits[0].rule_version == 1
    assert "100.00 INR" in outcome.hits[0].explanation


def test_score_is_capped_at_100():
    rules = [make_rule(MATCHES, key=key, weight=80) for key in "ab"]
    assert RuleEngine().evaluate(rules, make_context()).score == 100


def test_hits_follow_priority_and_not_input_order():
    rules = [make_rule(MATCHES, key="late", priority=50), make_rule(MATCHES, key="early", priority=1)]
    assert [hit.rule_key for hit in RuleEngine().evaluate(rules, make_context()).hits] == ["early", "late"]


@pytest.mark.parametrize("status", [RuleStatus.DRAFT, RuleStatus.INACTIVE])
def test_only_active_rules_count(status):
    outcome = RuleEngine().evaluate([make_rule(MATCHES, status=status)], make_context())
    assert (outcome.score, outcome.evaluated) == (0, 0)


def test_a_failing_rule_is_reported_and_does_not_stop_the_others():
    def broken(params, ctx):
        raise ZeroDivisionError

    engine = RuleEngine({**EVALUATORS, "merchant_category": broken})
    rules = [
        make_rule({"type": "merchant_category", "categories": ["5411"]}, key="broken", priority=1),
        make_rule(MATCHES, key="fine"),
    ]
    outcome = engine.evaluate(rules, make_context())
    assert outcome.failed_rules == ("broken",)
    assert outcome.score == 40


def test_rules_beyond_the_time_budget_are_reported_as_failed():
    ticks = itertools.count(step=0.04)  # every look at the clock costs 40 ms of a 50 ms budget
    engine = RuleEngine(budget_ms=50, clock=lambda: next(ticks))
    outcome = engine.evaluate([make_rule(MATCHES, key=key) for key in "abc"], make_context())
    assert outcome.failed_rules == ("b", "c")
    assert outcome.evaluated == 1


def test_rule_set_limits():
    with pytest.raises(RuleLimitError):
        check_rule_set([make_rule(MATCHES, key=str(n)) for n in range(101)])
    windows = [make_rule({"type": "velocity", "window_seconds": 60 + n, "max_count": 1}, key=str(n)) for n in range(11)]
    with pytest.raises(RuleLimitError):
        check_rule_set(windows)
    check_rule_set(windows[:10])
    assert velocity_windows([*windows[:2], make_rule(MATCHES)]) == (60, 61)


@pytest.mark.parametrize(
    ("score", "decision"),
    [
        (0, Decision.APPROVE),
        (29, Decision.APPROVE),
        (30, Decision.REVIEW),
        (69, Decision.REVIEW),
        (70, Decision.DECLINE),
    ],
)
def test_decision_boundaries(score, decision):
    assert DecisionPolicy().decide(make_outcome(score), MLOutcome(MLStatus.DISABLED))[0] is decision


def test_unevaluated_rules_never_lead_to_a_silent_approval():
    decision, reasons = DecisionPolicy().decide(make_outcome(0, ("velocity-rule",)), MLOutcome(MLStatus.DISABLED))
    assert decision is Decision.REVIEW
    assert "velocity-rule" in reasons[0]


def test_degraded_rules_do_not_soften_a_decline():
    assert DecisionPolicy().decide(make_outcome(90, ("x",)), MLOutcome(MLStatus.DISABLED))[0] is Decision.DECLINE


@pytest.mark.parametrize(
    ("mode", "rule_score", "ml_score", "expected"),
    [
        (MLMode.SHADOW, 0, 0.99, Decision.APPROVE),
        (MLMode.ESCALATE, 0, 0.99, Decision.REVIEW),
        (MLMode.ESCALATE, 0, 0.79, Decision.APPROVE),
        (MLMode.ESCALATE, 80, 0.0, Decision.DECLINE),  # a low model score never overrules the rules
        (MLMode.ESCALATE, 40, 0.0, Decision.REVIEW),
    ],
)
def test_model_influence(mode, rule_score, ml_score, expected):
    ml = MLOutcome(MLStatus.SCORED, score=ml_score, model_version="m1", threshold=0.8)
    assert DecisionPolicy(ml_mode=mode).decide(make_outcome(rule_score), ml)[0] is expected


@pytest.mark.parametrize(("review", "decline"), [(0, 70), (70, 70), (30, 101)])
def test_invalid_thresholds(review, decline):
    with pytest.raises(ValueError, match="thresholds"):
        DecisionPolicy(review, decline)


def test_amounts_are_compared_as_decimals():
    rule = make_rule({"type": "amount_threshold", "currency": "INR", "threshold": "0.30"})
    assert RuleEngine().evaluate([rule], make_context(make_transaction(amount=Decimal("0.30")))).score == 40
