from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from pydantic import TypeAdapter

from app.domain.entities import CustomerProfile, Rule, RuleHit, RuleOutcome, Transaction, VelocityFact
from app.domain.enums import Channel, RuleStatus
from app.domain.rules.evaluators import EvaluationContext
from app.domain.rules.params import RuleParams

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
PARAMS: TypeAdapter[RuleParams] = TypeAdapter(RuleParams)


def make_transaction(**changes: Any) -> Transaction:
    values: dict[str, Any] = {
        "id": uuid4(),
        "external_id": uuid4().hex,
        "submitted_by": "shop",
        "customer_ref": "c" * 32,
        "amount": Decimal("100.00"),
        "currency": "INR",
        "merchant_id": "m-1",
        "merchant_category": "5411",
        "country": "IN",
        "channel": Channel.CARD_PRESENT,
        "occurred_at": NOW,
        "device_ref": "d" * 32,
    }
    return Transaction(**(values | changes))


def make_rule(params: dict[str, Any], **changes: Any) -> Rule:
    values: dict[str, Any] = {
        "id": uuid4(),
        "key": "rule",
        "version": 1,
        "name": "Rule",
        "params": PARAMS.validate_python(params),
        "weight": 40,
        "priority": 100,
        "status": RuleStatus.ACTIVE,
        "created_by": "tester",
        "created_at": NOW,
    }
    return Rule(**(values | changes))


def make_context(
    txn: Transaction | None = None,
    profile: CustomerProfile | None = None,
    velocity: dict[int, VelocityFact] | None = None,
) -> EvaluationContext:
    txn = txn or make_transaction()
    return EvaluationContext(txn, profile or CustomerProfile(txn.customer_ref), velocity or {})


def established_profile(count: int = 20, amount: str = "100.00") -> CustomerProfile:
    profile = CustomerProfile("c" * 32)
    for index in range(count):
        profile = profile.learn(make_transaction(amount=Decimal(amount) + index % 5))
    return profile


def make_outcome(score: int = 0, failed: tuple[str, ...] = ()) -> RuleOutcome:
    hits = (RuleHit("rule", 1, "velocity", score, "matched"),) if score else ()
    return RuleOutcome(score, hits, 1, failed)
