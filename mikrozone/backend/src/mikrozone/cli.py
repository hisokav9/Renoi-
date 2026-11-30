"""Commandes d'exploitation : ``mikrozone <commande>``."""

from __future__ import annotations

import argparse
import asyncio
import secrets

from sqlalchemy import select

from mikrozone.container import Container
from mikrozone.infra.secrets import Secret, SecretPurpose
from mikrozone.modules.organizations import service as organizations
from mikrozone.settings import get_settings


async def _bootstrap(args: argparse.Namespace) -> None:
    container = Container.build(get_settings())
    try:
        org_id, owner_id = await organizations.bootstrap_organization(
            container.db,
            name=args.name,
            slug=args.slug,
            owner_display_name=args.owner_name,
            owner_telegram_user_id=args.owner_telegram_id,
            request_id=f"cli-{secrets.token_hex(4)}",
        )
        print(f"Organisation {org_id} créée ; propriétaire {owner_id}.")
    finally:
        await container.aclose()


async def _rotate_secrets(_: argparse.Namespace) -> None:
    """Rechiffre avec la clé active tous les secrets chiffrés avec une ancienne clé."""
    container = Container.build(get_settings())
    rotated = 0
    try:
        async with container.db.system() as session:
            rows = (await session.execute(select(Secret.id, Secret.purpose))).all()
            for secret_id, purpose in rows:
                rotated += await container.vault.rotate(session, secret_id, SecretPurpose(purpose))
        print(f"{rotated} secret(s) rechiffré(s) avec la clé active.")
    finally:
        await container.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="mikrozone")
    sub = parser.add_subparsers(dest="command", required=True)
    boot = sub.add_parser("bootstrap-org", help="Créer une organisation et son propriétaire")
    boot.add_argument("--name", required=True)
    boot.add_argument("--slug", required=True)
    boot.add_argument("--owner-name", required=True)
    boot.add_argument("--owner-telegram-id", required=True, type=int)
    sub.add_parser("rotate-secrets", help="Rechiffrer les secrets avec la clé active")
    args = parser.parse_args()
    handler = {"bootstrap-org": _bootstrap, "rotate-secrets": _rotate_secrets}[args.command]
    asyncio.run(handler(args))


if __name__ == "__main__":
    main()
