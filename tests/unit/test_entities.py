import statistics
from decimal import Decimal
from uuid import uuid4

import pytest

from app.application.features import FEATURE_NAMES, build_features
from app.domain.drift import histogram, psi
from app.domain.entities import AmountStats, Case, CustomerProfile
from app.domain.enums import CaseResolution, CaseStatus
from app.domain.errors import InvalidTransitionError
from tests.factories import NOW, established_profile, make_context, make_transaction


def test_running_statistics_match_the_textbook_result():
    values = [10.0, 12.5, 9.0, 200.0, 11.0]
    stats = AmountStats()
    for value in values:
        stats = stats.add(value)
    assert stats.mean == pytest.approx(statistics.mean(values))
    assert stats.stddev == pytest.approx(statistics.stdev(values))
    assert AmountStats().add(5).stddev == 0


def test_profile_learns_and_stays_bounded():
    profile = CustomerProfile("c")
    for n in range(120):
        profile = profile.learn(make_transaction(device_ref=f"device-{n}", currency="INR" if n % 2 else "USD"))
    assert profile.transaction_count == 120
    assert len(profile.devices) == 50
    assert profile.devices[-1] == "device-119"
    assert profile.countries == ("IN",)
    assert profile.amounts["INR"].count == 60


def make_case(status=CaseStatus.OPEN):
    return Case(uuid4(), "Case", "c", status, "alice", NOW)


def test_case_lifecycle():
    case = make_case().investigate("bob")
    assert (case.status, case.assignee) == (CaseStatus.INVESTIGATING, "bob")
    case = case.resolve(CaseResolution.CONFIRMED_FRAUD, NOW)
    assert (case.status, case.resolution, case.resolved_at) == (
        CaseStatus.RESOLVED,
        CaseResolution.CONFIRMED_FRAUD,
        NOW,
    )


def test_illegal_case_transitions():
    with pytest.raises(InvalidTransitionError):
        make_case().resolve(CaseResolution.INCONCLUSIVE, NOW)
    for status in (CaseStatus.INVESTIGATING, CaseStatus.RESOLVED):
        with pytest.raises(InvalidTransitionError):
            make_case(status).investigate("bob")
    with pytest.raises(InvalidTransitionError):
        make_case(CaseStatus.RESOLVED).resolve(CaseResolution.INCONCLUSIVE, NOW)


def test_features_are_complete_and_bounded():
    features = build_features(
        make_context(make_transaction(amount=Decimal(10_000_000), country="BR"), established_profile())
    )
    assert tuple(features) == FEATURE_NAMES
    assert features["amount_z_score"] == 10
    assert features["is_new_country"] == 1
    assert features["is_new_device"] == 0


def test_a_first_transaction_is_not_flagged_as_new_country():
    features = build_features(make_context())
    assert (features["is_new_country"], features["is_new_device"], features["amount_z_score"]) == (0, 0, 0)


def test_histogram_and_psi():
    assert histogram([0.0, 0.05, 0.1, 0.95, 1.0]) == [2, 1, 0, 0, 0, 0, 0, 0, 0, 2]
    assert psi([50, 50], [500, 500]) == pytest.approx(0)
    assert psi([90, 10], [10, 90]) > 0.25
    with pytest.raises(ValueError, match="empty"):
        psi([0, 0], [1, 1])
    with pytest.raises(ValueError, match="bins"):
        psi([1], [1, 1])
