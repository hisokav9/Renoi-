"""Assemblage des dépendances d'un processus (adaptateurs choisis par configuration)."""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis

# Enregistre toutes les tables : sans cela, un processus qui n'importe qu'une partie des
# modèles (worker, CLI) ne sait pas résoudre les clés étrangères (NoReferencedTableError).
import mikrozone.models  # noqa: F401
from mikrozone.bot.notifications import BotNotifier, LogNotifier, Notifier
from mikrozone.infra.db import Database
from mikrozone.infra.redis import create_redis
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.settings import Settings


@dataclass
class Container:
    settings: Settings
    db: Database
    redis: Redis
    vault: SecretVault
    gateways: GatewayFactory
    notifier: Notifier

    @classmethod
    def build(cls, settings: Settings, *, worker: bool = False) -> Container:
        return cls(
            settings=settings,
            db=Database.from_settings(settings, worker=worker),
            redis=create_redis(settings.redis_url),
            vault=SecretVault.from_settings(settings),
            gateways=GatewayFactory(settings),
            notifier=_notifier(settings),
        )

    async def aclose(self) -> None:
        await self.db.dispose()
        await self.redis.aclose()
        if isinstance(self.notifier, BotNotifier):
            await self.notifier.bot.session.close()


def _notifier(settings: Settings) -> Notifier:
    if settings.telegram_bot_token is None:
        return LogNotifier()
    from mikrozone.bot.factory import create_bot  # noqa: PLC0415 - aiogram chargé à la demande

    return BotNotifier(create_bot(settings))
