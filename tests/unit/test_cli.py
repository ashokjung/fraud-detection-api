import pytest

from app import cli
from app.config import get_settings


def test_short_passwords_are_refused(monkeypatch):
    monkeypatch.setenv("FRAUD_USER_PASSWORD", "short")
    with pytest.raises(SystemExit, match="12 characters"):
        cli.main(["create-user", "asha", "--roles", "analyst"])


def test_unknown_roles_are_refused():
    with pytest.raises(SystemExit):
        cli.main(["create-user", "asha", "--roles", "superuser"])


def test_settings_are_read_once():
    assert get_settings() is get_settings()
