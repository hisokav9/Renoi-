"""Accueil, rattachement par lien, aide, choix d'organisation, annulation, erreurs."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ErrorEvent, Message
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.bot import keyboards, texts
from mikrozone.bot.middlewares import ACTIVE_ORG_TTL, active_org_key
from mikrozone.bot.routing import Routes
from mikrozone.core.errors import AppError
from mikrozone.core.logging import get_logger
from mikrozone.infra.db import Database
from mikrozone.infra.secrets import SecretVault
from mikrozone.modules.organizations import service as organizations
from mikrozone.modules.resellers import service as resellers
from mikrozone.tenancy import ActorContext

log = get_logger(__name__)
routes = Routes("common")


@routes.message(CommandStart())
async def start(
    message: Message,
    *,
    command: CommandObject,
    state: FSMContext,
    db: Database,
    redis: Redis,
    actor: ActorContext | None,
    memberships: list[organizations.Membership],
) -> None:
    await state.clear()
    if message.from_user is None:  # messages de canal : ignorés
        return
    token = (command.args or "").strip()
    if token:
        try:
            joined = await organizations.accept_invitation(
                db, token, message.from_user.id, request_id=f"tg-start-{message.message_id}"
            )
        except AppError as exc:
            await message.answer(f"⚠️ Lien non valable : {texts.esc(exc.detail)}")
            return
        # Activation immédiate du revendeur (l'événement member.joined le ferait aussi).
        async with db.tenant(joined.organization_id) as session:
            system = ActorContext.system(
                joined.organization_id, task="bot.start", request_id="tg-start", channel="telegram"
            )
            await resellers.activate_for_member(session, system, joined.member_id)
        await redis.set(
            active_org_key(message.from_user.id), str(joined.organization_id), ex=ACTIVE_ORG_TTL
        )
        await message.answer(texts.welcome(joined.organization_name, joined.role))
        return
    if actor is not None:
        name = next(
            (
                m.organization_name
                for m in memberships
                if m.organization_id == actor.organization_id
            ),
            "",
        )
        if actor.role is not None:
            await message.answer(texts.welcome(name, actor.role))
    elif memberships:
        await message.answer(texts.CHOOSE_ORG)
    else:
        await message.answer(texts.NOT_LINKED)


@routes.message(Command("help"))
async def help_command(message: Message, actor: ActorContext | None) -> None:
    await message.answer(texts.help_text(actor))


@routes.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(texts.CANCELLED)


@routes.message(Command("org"))
async def choose_org(message: Message, memberships: list[organizations.Membership]) -> None:
    if not memberships:
        await message.answer(texts.NOT_LINKED)
        return
    await message.answer(
        "Choisissez l'organisation :",
        reply_markup=keyboards.organizations(
            (m.organization_id, m.organization_name) for m in memberships
        ),
    )


@routes.callback_query(keyboards.OrgPick.filter())
async def org_picked(
    callback: CallbackQuery,
    callback_data: keyboards.OrgPick,
    redis: Redis,
    memberships: list[organizations.Membership],
) -> None:
    chosen = next((m for m in memberships if str(m.organization_id) == callback_data.org), None)
    if chosen is None:  # identifiant forgé ou retiré entre-temps
        await callback.answer("Organisation introuvable", show_alert=True)
        return
    await redis.set(
        active_org_key(callback.from_user.id), str(chosen.organization_id), ex=ACTIVE_ORG_TTL
    )
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_text(
            f"Organisation active : <b>{texts.esc(chosen.organization_name)}</b>"
        )


async def on_error(event: ErrorEvent) -> bool:
    """Toute erreur devient un message clair ; les erreurs imprévues sont journalisées."""
    exc = event.exception
    if not isinstance(exc, AppError | ValueError):
        log.exception("bot_unhandled_error", exc_info=exc)
    text = texts.error(exc)
    update = event.update
    if update.message is not None:
        await update.message.answer(text)
    elif update.callback_query is not None:
        callback = update.callback_query
        await callback.answer()
        if isinstance(callback.message, Message):
            await callback.message.answer(text)
    return True


fallback = Routes("fallback")


@fallback.message(F.text)
async def unknown(message: Message, actor: ActorContext | None) -> None:
    await message.answer("Je n'ai pas compris. " + ("Tapez /help." if actor else texts.NOT_LINKED))


# Exécute une action confirmée : (session, acteur, confirmation, contenu, coffre) → réponse.
Executor = Callable[
    [AsyncSession, ActorContext, uuid.UUID, dict[str, Any], SecretVault], Awaitable[str]
]


def parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None
