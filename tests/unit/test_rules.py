from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.domain.entities import AmountStats, CustomerProfile, VelocityFact
from app.domain.enums import Channel
from app.domain.rules.evaluators import EVALUATORS
from tests.factories import PARAMS, established_profile, make_context, make_transaction


def evaluate(params, ctx):
    parsed = PARAMS.validate_python(params)
    return EVALUATORS[parsed.type](parsed, ctx)


@pytest.mark.parametrize(
    ("amount", "currency", "matches"),
    [("999.99", "INR", False), ("1000.00", "INR", True), ("5000.00", "USD", False)],
)
def test_amount_threshold_is_inclusive_and_currency_specific(amount, currency, matches):
    ctx = make_context(make_transaction(amount=Decimal(amount), currency=currency))
    result = evaluate({"type": "amount_threshold", "currency": "INR", "threshold": "1000"}, ctx)
    assert bool(result) is matches


@pytest.mark.parametrize(("count", "matches"), [(5, False), (6, True)])
def test_velocity_count_matches_only_above_the_limit(count, matches):
    ctx = make_context(velocity={600: VelocityFact(count)})
    assert bool(evaluate({"type": "velocity", "window_seconds": 600, "max_count": 5}, ctx)) is matches


def test_velocity_total_only_counts_the_configured_currency():
    params = {"type": "velocity", "window_seconds": 60, "max_total": "500", "currency": "INR"}
    fact = VelocityFact(2, {"INR": Decimal(501), "USD": Decimal(9999)})
    assert "501 INR" in evaluate(params, make_context(velocity={60: fact}))
    assert evaluate(params, make_context(make_transaction(currency="USD"), velocity={60: fact})) is None
    assert evaluate(params, make_context(velocity={60: VelocityFact(2, {"USD": Decimal(9999)})})) is None


def test_velocity_without_its_fact_is_an_error_and_not_a_silent_miss():
    with pytest.raises(KeyError):
        evaluate({"type": "velocity", "window_seconds": 60, "max_count": 1}, make_context())


def test_geography_high_risk_list_applies_without_history():
    params = {"type": "unusual_geography", "high_risk_countries": ["ZZ"], "flag_new_country": False}
    assert evaluate(params, make_context(make_transaction(country="ZZ")))
    assert evaluate(params, make_context(make_transaction(country="IN"))) is None


def test_geography_new_country_needs_an_established_customer():
    params = {"type": "unusual_geography", "min_history": 5}
    abroad = make_transaction(country="BR")
    assert evaluate(params, make_context(abroad, established_profile(4))) is None
    assert "BR" in evaluate(params, make_context(abroad, established_profile(5)))
    assert evaluate(params, make_context(make_transaction(country="IN"), established_profile(5))) is None


def test_merchant_category():
    params = {"type": "merchant_category", "categories": ["7995"]}
    assert evaluate(params, make_context(make_transaction(merchant_category="7995")))
    assert evaluate(params, make_context(make_transaction(merchant_category="5411"))) is None


def test_device_channel_requires_every_configured_signal():
    params = {"type": "device_channel", "channels": ["ecommerce"], "flag_new_device": True}
    profile = established_profile(10)
    online = {"channel": Channel.ECOMMERCE}
    assert evaluate(params, make_context(make_transaction(**online, device_ref="new"), profile))
    assert "missing" in evaluate(params, make_context(make_transaction(**online, device_ref=None), profile))
    assert evaluate(params, make_context(make_transaction(**online), profile)) is None  # known device
    assert evaluate(params, make_context(make_transaction(device_ref="new"), profile)) is None  # other channel
    assert evaluate(params, make_context(make_transaction(**online, device_ref="new"))) is None  # no history


def test_baseline_deviation():
    params = {"type": "baseline_deviation", "z_score": 3, "min_history": 10}
    large = make_transaction(amount=Decimal(1000))
    assert evaluate(params, make_context(large, established_profile(10)))
    assert evaluate(params, make_context(large, established_profile(9))) is None
    assert evaluate(params, make_context(make_transaction(), established_profile(10))) is None
    assert evaluate(params, make_context(make_transaction(currency="USD"), established_profile(10))) is None


def test_baseline_with_identical_history_ignores_small_changes():
    profile = CustomerProfile("c", 20, amounts={"INR": AmountStats(20, 100.0, 0.0)})
    params = {"type": "baseline_deviation", "z_score": 3, "min_history": 10}
    assert evaluate(params, make_context(make_transaction(amount=Decimal("101.00")), profile)) is None
    assert evaluate(params, make_context(make_transaction(amount=Decimal("120.00")), profile))


@pytest.mark.parametrize(
    "params",
    [
        {"type": "python", "code": "__import__('os')"},
        {"type": "amount_threshold", "currency": "INR", "threshold": "0"},
        {"type": "amount_threshold", "currency": "inr", "threshold": "1"},
        {"type": "amount_threshold", "currency": "INR", "threshold": "1", "eval": "x"},
        {"type": "velocity", "window_seconds": 600},
        {"type": "velocity", "window_seconds": 86401, "max_count": 1},
        {"type": "velocity", "window_seconds": 60, "max_total": "5"},
        {"type": "unusual_geography", "flag_new_country": False},
        {"type": "unusual_geography", "high_risk_countries": ["IN"] * 251},
        {"type": "merchant_category", "categories": []},
        {"type": "device_channel"},
        {"type": "baseline_deviation", "z_score": 0},
    ],
)
def test_unsafe_or_meaningless_parameters_are_rejected(params):
    with pytest.raises(ValidationError):
        PARAMS.validate_python(params)
