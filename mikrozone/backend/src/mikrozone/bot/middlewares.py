"""Middlewares, dans l'ordre : déduplication → limitation de débit → identification.

L'identification relit le membre en base à chaque mise à jour : une suspension prend effet au
message suivant. Le contexte d'acteur est ensuite utilisé par les services, qui vérifient eux-
mêmes les permissions (masquer une commande n'est jamais un contrôle d'accès).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject, Update, User
from redis.asyncio import Redis

from mikrozone.bot import texts
from mikrozone.core.errors import AppError
from mikrozone.core.logging import get_logger
from mikrozone.infra.db import Database
from mikrozone.modules.organizations import service as organizations

log = get_logger(__name__)

Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]

DEDUP_TTL = 24 * 3600
ACTIVE_ORG_TTL = 30 * 24 * 3600


def active_org_key(telegram_user_id: int) -> str:
    return f"mz:bot:org:{telegram_user_id}"


class DedupMiddleware(BaseMiddleware):
    """Telegram peut renvoyer une mise à jour : elle n'est traitée qu'une fois."""

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        redis: Redis = data["redis"]
        if isinstance(event, Update):
            fresh = await redis.set(f"mz:bot:upd:{event.update_id}", "1", nx=True, ex=DEDUP_TTL)
            if not fresh:
                return None
        return await handler(event, data)


class RateLimitMiddleware(BaseMiddleware):
    """Au-delà de N messages par minute et par compte : un seul avertissement, puis silence."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user: User | None = data.get("event_from_user")
        if user is None:
            return await handler(event, data)
        redis: Redis = data["redis"]
        key = f"mz:bot:rate:{user.id}"
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 60)
        if count > self.per_minute:
            if count == self.per_minute + 1 and isinstance(event, Update) and event.message:
                await event.message.answer("Trop de messages : patientez une minute.")
            return None
        return await handler(event, data)


class ActorMiddleware(BaseMiddleware):
    """Qui écrit, pour quelle organisation, avec quels droits (relu en base à chaque fois)."""

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user: User | None = data.get("event_from_user")
        if user is None or user.is_bot:
            return None
        db: Database = data["db"]
        redis: Redis = data["redis"]
        memberships = await organizations.memberships_for_telegram(db, user.id)
        organization_id: uuid.UUID | None = None
        if len(memberships) == 1:
            organization_id = memberships[0].organization_id
        elif memberships:
            stored = await redis.get(active_org_key(user.id))
            for membership in memberships:
                if stored and str(membership.organization_id) == str(stored):
                    organization_id = membership.organization_id
        actor = None
        actor_error = None
        if organization_id is not None:
            update_id = event.update_id if isinstance(event, Update) else 0
            try:
                async with db.tenant(organization_id) as session:
                    actor = await organizations.actor_for_telegram(
                        session,
                        organization_id,
                        user.id,
                        channel="telegram",
                        request_id=f"tg-{update_id}",
                    )
            except AppError as exc:
                actor_error = exc.detail
        data.update(actor=actor, actor_error=actor_error, memberships=memberships)
        return await handler(event, data)


class RequireActor(BaseMiddleware):
    """Pour les routeurs métier : sans compte rattaché (ou suspendu), on explique et on s'arrête."""

    async def __call__(
        self,
        handler: Handler,
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if data.get("actor") is not None:
            return await handler(event, data)
        reason = data.get("actor_error")
        text = (
            f"⛔ {texts.esc(reason)}"
            if reason
            else (texts.CHOOSE_ORG if data.get("memberships") else texts.NOT_LINKED)
        )
        if isinstance(event, Message):
            await event.answer(text)
        elif isinstance(event, CallbackQuery):
            await event.answer(text[:190], show_alert=True)
        return None
