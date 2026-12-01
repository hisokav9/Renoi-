"""Commandes d'exploitation : ``mikrozone <commande>``."""

from __future__ import annotations

import argparse
import asyncio
import secrets
from datetime import timedelta

from sqlalchemy import select

from mikrozone.bot.factory import COMMANDS, build_runtime, create_bot
from mikrozone.container import Container
from mikrozone.core.logging import get_logger
from mikrozone.infra.secrets import Secret, SecretPurpose
from mikrozone.modules.organizations import service as organizations
from mikrozone.settings import get_settings

log = get_logger("mikrozone.cli")
OWNER_LINK_TTL = timedelta(days=7)


def _say(text: str) -> None:
    print(text)


async def _bootstrap(args: argparse.Namespace) -> None:
    settings = get_settings()
    container = Container.build(settings)
    try:
        if args.owner_telegram_id is not None:
            org_id, owner_id = await organizations.bootstrap_organization(
                container.db,
                name=args.name,
                slug=args.slug,
                owner_display_name=args.owner_name,
                owner_telegram_user_id=args.owner_telegram_id,
                request_id=f"cli-{secrets.token_hex(4)}",
            )
            _say(f"Organisation {org_id} créée ; propriétaire {owner_id}.")
            return
        org_id, invitation = await organizations.bootstrap_organization_with_claim(
            container.db,
            name=args.name,
            slug=args.slug,
            owner_display_name=args.owner_name,
            ttl=OWNER_LINK_TTL,
            request_id=f"cli-{secrets.token_hex(4)}",
        )
        username = settings.telegram_bot_username
        if username is None and settings.telegram_bot_token is not None:
            bot = create_bot(settings)
            try:
                username = (await bot.get_me()).username
            finally:
                await bot.session.close()
        _say(f"Organisation {org_id} créée.")
        _say("Lien du propriétaire (usage unique, valable 7 jours, à ouvrir dans Telegram) :")
        _say(f"https://t.me/{username or '<nom_du_bot>'}?start={invitation.token}")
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
        _say(f"{rotated} secret(s) rechiffré(s) avec la clé active.")
    finally:
        await container.aclose()


async def _bot_polling(_: argparse.Namespace) -> None:
    """Mode « polling » : développement, démonstration, ou petit serveur sans HTTPS."""
    settings = get_settings()
    container = Container.build(settings)
    runtime = await build_runtime(db=container.db, redis=container.redis, settings=settings)
    try:
        await container.db.assert_application_role_is_restricted()
        await runtime.bot.delete_webhook(drop_pending_updates=False)
        await runtime.bot.set_my_commands(COMMANDS)
        log.info("bot_polling_started", username=runtime.username)
        await runtime.dispatcher.start_polling(
            runtime.bot,
            allowed_updates=runtime.dispatcher.resolve_used_update_types(),
            handle_signals=True,
        )
    finally:
        await runtime.bot.session.close()
        await container.aclose()


async def _bot_set_webhook(_: argparse.Namespace) -> None:
    settings = get_settings()
    if not settings.public_base_url or settings.telegram_webhook_secret is None:
        raise SystemExit("MZ_PUBLIC_BASE_URL et MZ_TELEGRAM_WEBHOOK_SECRET sont requis")
    if not settings.public_base_url.startswith("https://"):
        raise SystemExit("MZ_PUBLIC_BASE_URL doit être en HTTPS")
    container = Container.build(settings)
    runtime = await build_runtime(db=container.db, redis=container.redis, settings=settings)
    try:
        await runtime.bot.set_webhook(
            url=settings.public_base_url.rstrip("/") + "/telegram/webhook",
            secret_token=runtime.secret_token,
            allowed_updates=runtime.dispatcher.resolve_used_update_types(),
        )
        await runtime.bot.set_my_commands(COMMANDS)
        _say("Webhook Telegram enregistré.")
    finally:
        await runtime.bot.session.close()
        await container.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="mikrozone")
    sub = parser.add_subparsers(dest="command", required=True)
    boot = sub.add_parser("bootstrap-org", help="Créer une organisation et son propriétaire")
    boot.add_argument("--name", required=True)
    boot.add_argument("--slug", required=True)
    boot.add_argument("--owner-name", required=True)
    boot.add_argument(
        "--owner-telegram-id",
        type=int,
        default=None,
        help="Sinon : un lien de rattachement Telegram est généré pour le propriétaire",
    )
    sub.add_parser("rotate-secrets", help="Rechiffrer les secrets avec la clé active")
    sub.add_parser("bot-polling", help="Lancer le bot en mode polling")
    sub.add_parser("bot-set-webhook", help="Enregistrer le webhook Telegram (production)")
    args = parser.parse_args()
    handler = {
        "bootstrap-org": _bootstrap,
        "rotate-secrets": _rotate_secrets,
        "bot-polling": _bot_polling,
        "bot-set-webhook": _bot_set_webhook,
    }[args.command]
    asyncio.run(handler(args))


if __name__ == "__main__":
    main()
