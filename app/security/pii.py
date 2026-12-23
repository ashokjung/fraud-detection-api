from __future__ import annotations

import hashlib
import hmac
import re

_EMAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,4}")
_DIGIT_RUN = re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])")


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _mask_card(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group())
    return f"[card ending {digits[-4:]}]" if _luhn_valid(digits) else match.group()


def mask_text(text: str) -> str:
    """Remove card numbers (Luhn-checked) and e-mail addresses from free text."""
    return _DIGIT_RUN.sub(_mask_card, _EMAIL.sub("[email]", text))


class Pseudonymizer:
    """Keyed hash: stable enough to link transactions, useless to anyone without the key."""

    def __init__(self, key: str) -> None:
        self._key = key.encode()

    def __call__(self, kind: str, value: str) -> str:
        return hmac.new(self._key, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()[:32]
