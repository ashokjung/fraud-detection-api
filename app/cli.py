"""Operator commands.

python -m app.cli create-user alice --roles analyst     (asks for the password, or reads FRAUD_USER_PASSWORD)
python -m app.cli seed-rules --activate                 (adds the starter rules that do not exist yet)
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys

from app.application.ports import User
from app.config import get_settings
from app.container import Container, build_container
from app.domain.rules.params import (
    AmountThresholdParams,
    BaselineDeviationParams,
    DeviceChannelParams,
    GeographyParams,
    MerchantCategoryParams,
    RuleParams,
    VelocityParams,
)
from app.security.auth import ROLES

# A starting point for local use. Tune the limits and weights to your own data before relying on them.
STARTER_RULES: list[tuple[str, str, RuleParams, int]] = [
    ("high-amount-inr", "INR payment of 100,000 or more", AmountThresholdParams(currency="INR", threshold=100_000), 35),
    ("card-velocity", "More than five payments in ten minutes", VelocityParams(window_seconds=600, max_count=5), 40),
    ("new-country", "First payment from a new country", GeographyParams(), 30),
    ("quasi-cash", "Quasi-cash and betting merchants", MerchantCategoryParams(categories=("6051", "7995")), 20),
    ("new-device-online", "Online payment from an unknown device",
     DeviceChannelParams(channels=("ecommerce", "mobile"), flag_new_device=True), 20),
    ("amount-outlier", "Amount far above the customer's average", BaselineDeviationParams(z_score=4), 30),
]  # fmt: skip


async def create_user(container: Container, username: str, password: str, roles: list[str]) -> None:
    async with container.uow() as uow:
        await uow.users.upsert(User(username, container.passwords.hash(password), tuple(roles)))
        await uow.audit.add("cli", "user.saved", "user", username, {"roles": roles})
        await uow.commit()


async def seed_rules(container: Container, *, activate: bool) -> list[str]:
    created = []
    for key, name, params, weight in STARTER_RULES:
        async with container.uow() as uow:
            if await uow.rules.latest_version(key):
                continue
            rule = await container.rules.create_version(
                uow, key=key, name=name, params=params, weight=weight, priority=100, actor="cli"
            )
            await uow.commit()
        if activate:
            await container.rules.activate(rule.id, "cli")
        created.append(key)
    return created


async def _run(args: argparse.Namespace, password: str) -> str:
    container = build_container(get_settings(), pool_size=1)
    try:
        if args.command == "create-user":
            await create_user(container, args.username, password, args.roles)
            return f"Saved user {args.username}."
        return f"Created rules: {await seed_rules(container, activate=args.activate) or 'none, all exist already'}"
    finally:
        await container.close()


def _read_password() -> str:
    password = os.environ.get("FRAUD_USER_PASSWORD") or getpass.getpass("Password: ")
    if len(password) < 12:
        sys.exit("The password must have at least 12 characters.")
    return password


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    user = commands.add_parser("create-user")
    user.add_argument("username")
    user.add_argument("--roles", nargs="+", choices=sorted(ROLES), required=True)
    rules = commands.add_parser("seed-rules")
    rules.add_argument("--activate", action="store_true")
    args = parser.parse_args(argv)

    password = _read_password() if args.command == "create-user" else ""
    print(asyncio.run(_run(args, password)))


if __name__ == "__main__":
    main()
