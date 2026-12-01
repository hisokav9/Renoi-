"""Construction du bot et du dispatcher (partagée par le webhook, le mode polling et les tests)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import BaseStorage
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import BotCommand
from redis.asyncio import Redis

from mikrozone.bot.handlers import common, confirm, manage, reseller, tickets
from mikrozone.bot.middlewares import ActorMiddleware, DedupMiddleware, RateLimitMiddleware
from mikrozone.bot.session import HttpxSession
from mikrozone.infra.db import Database
from mikrozone.infra.secrets import SecretVault
from mikrozone.settings import Settings

COMMANDS = [
    BotCommand(command="start", description="Accueil"),
    BotCommand(command="help", description="Toutes les commandes"),
    BotCommand(command="balance", description="Mon solde (revendeur)"),
    BotCommand(command="pay", description="Déclarer un paiement (revendeur)"),
    BotCommand(command="history", description="Mes dernières opérations (revendeur)"),
    BotCommand(command="packages", description="Forfaits et prix revendeur"),
    BotCommand(command="buy_lot", description="Acheter un lot de tickets (revendeur)"),
    BotCommand(command="my_vouchers", description="Mes tickets et PDF (revendeur)"),
    BotCommand(command="my_sales", description="Déclarer une vente (revendeur)"),
    BotCommand(command="my_report", description="Mon bilan (revendeur)"),
    BotCommand(command="zones", description="Zones et forfaits"),
    BotCommand(command="zone_add", description="Ajouter une zone"),
    BotCommand(command="offer_add", description="Ajouter un forfait"),
    BotCommand(command="vouchers", description="Stock de tickets, générer, PDF"),
    BotCommand(command="sell", description="Vendre un ticket au comptoir"),
    BotCommand(command="commission_rules", description="Commissions des revendeurs"),
    BotCommand(command="resellers", description="Liste des revendeurs"),
    BotCommand(command="reseller_add", description="Ajouter un revendeur"),
    BotCommand(command="reseller_wallet", description="Portefeuille d'un revendeur"),
    BotCommand(command="reseller_topup", description="Enregistrer un paiement reçu"),
    BotCommand(command="topups", description="Paiements à valider"),
    BotCommand(command="reseller_credit", description="Fixer le prêt d'un revendeur"),
    BotCommand(command="reseller_suspend", description="Suspendre un revendeur"),
    BotCommand(command="approvals", description="Validations qui m'attendent"),
    BotCommand(command="cancel", description="Annuler l'opération en cours"),
]


def webhook_secret_token(settings: Settings) -> str | None:
    """Valeur transmise à Telegram (« secret_token ») et attendue dans chaque appel du webhook.
    Telegram n'accepte que [A-Za-z0-9_-] : on dérive une empreinte du secret configuré."""
    if settings.telegram_webhook_secret is None:
        return None
    return hashlib.sha256(settings.telegram_webhook_secret.get_secret_value().encode()).hexdigest()


def create_bot(settings: Settings, *, session: BaseSession | None = None) -> Bot:
    if settings.telegram_bot_token is None:
        raise RuntimeError("MZ_TELEGRAM_BOT_TOKEN n'est pas configuré")
    return Bot(
        token=settings.telegram_bot_token.get_secret_value(),
        session=session or HttpxSession(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )


def create_dispatcher(
    *,
    db: Database,
    redis: Redis,
    settings: Settings,
    bot_username: str,
    storage: BaseStorage | None = None,
) -> Dispatcher:
    dispatcher = Dispatcher(storage=storage or RedisStorage.from_url(settings.redis_url))
    dispatcher["db"] = db
    dispatcher["redis"] = redis
    dispatcher["settings"] = settings
    dispatcher["bot_username"] = bot_username
    dispatcher["vault"] = SecretVault.from_settings(settings)
    dispatcher.update.outer_middleware(DedupMiddleware())
    dispatcher.update.outer_middleware(RateLimitMiddleware(settings.telegram_rate_limit_per_minute))
    dispatcher.update.outer_middleware(ActorMiddleware())
    dispatcher.include_routers(
        common.routes.build(),
        confirm.routes.build(),
        reseller.routes.build(),
        tickets.routes.build(),  # avant « manage » : choix de revendeur pour une commission
        manage.routes.build(),
        common.fallback.build(),
    )
    dispatcher.errors.register(common.on_error)
    return dispatcher


async def bot_username(bot: Bot, settings: Settings) -> str:
    if settings.telegram_bot_username:
        return settings.telegram_bot_username.lstrip("@")
    me = await bot.get_me()
    return me.username or ""


@dataclass
class TelegramRuntime:
    """Bot + dispatcher prêts à recevoir les mises à jour (webhook ou polling)."""

    bot: Bot
    dispatcher: Dispatcher
    secret_token: str | None
    username: str


async def build_runtime(
    *,
    db: Database,
    redis: Redis,
    settings: Settings,
    session: BaseSession | None = None,
    storage: BaseStorage | None = None,
) -> TelegramRuntime:
    bot = create_bot(settings, session=session)
    username = await bot_username(bot, settings)
    dispatcher = create_dispatcher(
        db=db, redis=redis, settings=settings, bot_username=username, storage=storage
    )
    return TelegramRuntime(bot, dispatcher, webhook_secret_token(settings), username)
