from enum import StrEnum


class Decision(StrEnum):
    APPROVE = "approve"
    REVIEW = "review"
    DECLINE = "decline"


class Channel(StrEnum):
    CARD_PRESENT = "card_present"
    ECOMMERCE = "ecommerce"
    MOBILE = "mobile"
    ATM = "atm"
    BANK_TRANSFER = "bank_transfer"


class RuleStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    INACTIVE = "inactive"


class AlertStatus(StrEnum):
    OPEN = "open"
    IN_CASE = "in_case"
    CLOSED = "closed"


class CaseStatus(StrEnum):
    OPEN = "open"
    INVESTIGATING = "investigating"
    RESOLVED = "resolved"


class CaseResolution(StrEnum):
    CONFIRMED_FRAUD = "confirmed_fraud"
    FALSE_POSITIVE = "false_positive"
    INCONCLUSIVE = "inconclusive"


class BatchStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"


class BatchItemStatus(StrEnum):
    PENDING = "pending"
    PROCESSED = "processed"
    DUPLICATE = "duplicate"
    FAILED = "failed"


class MLStatus(StrEnum):
    DISABLED = "disabled"
    SCORED = "scored"
    UNAVAILABLE = "unavailable"


class MLMode(StrEnum):
    """How much influence the model has on the decision."""

    OFF = "off"
    SHADOW = "shadow"  # score and record, never influence the decision
    ESCALATE = "escalate"  # may turn an approve into a review, never the other way round
