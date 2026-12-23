import base64
import json
import logging
import sys
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.domain.errors import AuthenticationError
from app.observability.context import accept_or_create, correlation_id
from app.observability.logging import JsonFormatter
from app.security.auth import ROLES, PasswordService, Permission, Principal, TokenService
from app.security.pii import Pseudonymizer, mask_text

CARD = "4111 1111 1111 1111"  # the well-known Visa test number


def settings(**changes) -> Settings:
    return Settings.model_validate(get_settings().model_dump() | changes)


def claims(**changes):
    s = get_settings()
    now = int(time.time())
    base = {
        "sub": "alice",
        "roles": ["analyst"],
        "iss": s.jwt_issuer,
        "aud": s.jwt_audience,
        "iat": now,
        "exp": now + 60,
    }
    return {k: v for k, v in (base | changes).items() if v is not None}


def sign(payload, key=None):
    return jwt.encode(payload, key or get_settings().jwt_key.get_secret_value(), algorithm="HS256")


def test_issued_tokens_verify():
    service = TokenService(get_settings())
    token, ttl = service.issue("alice", ("analyst",))
    assert service.verify(token) == Principal("alice", ("analyst",))
    assert ttl == 900


@pytest.mark.parametrize(
    "token",
    [
        sign(claims(exp=int(time.time()) - 1)),
        sign(claims(exp=None)),
        sign(claims(aud="other")),
        sign(claims(iss="other")),
        sign(claims(roles="admin")),
        sign(claims(), key="another-key-that-is-long-enough-123456"),
        "not-a-token",
    ],
    ids=["expired", "no-expiry", "audience", "issuer", "roles-not-a-list", "signature", "garbage"],
)
def test_bad_tokens_are_rejected(token):
    with pytest.raises(AuthenticationError):
        TokenService(get_settings()).verify(token)


def test_unsigned_tokens_are_rejected():
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    with pytest.raises(AuthenticationError):
        TokenService(get_settings()).verify(f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims())}.")


def test_rs256_tokens_from_an_identity_provider():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    service = TokenService(settings(jwt_algorithm="RS256", jwt_key=public.decode()))
    assert not service.issues_tokens
    assert service.verify(jwt.encode(claims(), key, algorithm="RS256")).subject == "alice"
    with pytest.raises(AuthenticationError):
        service.verify(sign(claims()))


def test_role_permissions():
    ingestor = Principal("shop", ("ingestor",))
    assert ingestor.can(Permission.TRANSACTIONS_WRITE)
    assert not ingestor.can(Permission.TRANSACTIONS_READ_ALL)
    assert not Principal("x", ("analyst",)).can(Permission.RULES_WRITE)
    assert not Principal("x", ("made-up",)).can(Permission.SCORE)
    assert ROLES["admin"] == frozenset(Permission)


async def test_passwords():
    service = PasswordService()
    hashed = service.hash("correct horse battery")
    assert await service.verify(hashed, "correct horse battery")
    assert not await service.verify(hashed, "wrong")
    assert not await service.verify(None, "anything")
    assert not await service.verify("not-a-hash", "anything")


def test_masking():
    assert mask_text(f"paid with {CARD} by joe@example.com") == "paid with [card ending 1111] by [email]"
    assert mask_text("order 1234567890123456") == "order 1234567890123456"  # fails the Luhn check
    assert mask_text("7c9e6679-7425-40de-944b-e07fc1f90ae7") == "7c9e6679-7425-40de-944b-e07fc1f90ae7"
    assert mask_text("4111-1111-1111-1111") == "[card ending 1111]"


def test_pseudonyms_are_stable_keyed_and_separated_by_kind():
    one, two = Pseudonymizer("key-one"), Pseudonymizer("key-two")
    assert one("customer", "c1") == Pseudonymizer("key-one")("customer", "c1")
    assert len({one("customer", "c1"), one("device", "c1"), two("customer", "c1")}) == 3
    assert "c1" not in one("customer", "c1")


def test_json_logs_carry_the_correlation_id_and_are_masked():
    token = correlation_id.set("request-0001")
    try:
        raise ValueError(f"bad card {CARD}")
    except ValueError:
        record = logging.LogRecord("x", logging.ERROR, "f", 1, "mail %s", ("joe@example.com",), sys.exc_info())
    record.customer = "joe@example.com"
    line = JsonFormatter().format(record)
    correlation_id.reset(token)
    entry = json.loads(line)
    assert entry["correlation_id"] == "request-0001"
    assert entry["message"] == "mail [email]"
    assert "joe@example.com" not in line
    assert CARD not in line


def test_correlation_ids_from_callers_are_checked():
    assert accept_or_create("abc-12345") == "abc-12345"
    for bad in (None, "short", 'x"\n{"level":"FAKE"}', "a" * 65):
        assert accept_or_create(bad) != bad


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"pii_key": "short"}, "pii_key"),
        ({"jwt_key": "short"}, "jwt_key"),
        ({"environment": "production", "jwt_key": "replace-me-replace-me-replace-me-jwt"}, "placeholder"),
        ({"environment": "production", "ml_backend": "mock"}, "mock model"),
        ({"ml_backend": "sklearn"}, "ml_model_version"),
        ({"ml_mode": "shadow"}, "ml_backend"),
        ({"review_at": 80}, "thresholds"),
        ({"jwt_algorithm": "none"}, "jwt_algorithm"),
    ],
)
def test_unsafe_configuration_does_not_start(changes, message):
    with pytest.raises(ValidationError, match=message):
        settings(**changes)


def test_secrets_do_not_show_up_when_settings_are_printed():
    assert "unit-test-signing-key" not in repr(get_settings())
