"""Notifications Telegram déclenchées par les événements de l'outbox (worker).

Chaque consommateur est rejouable : un événement livré deux fois envoie au pire un message en
double, jamais une opération en double. Un utilisateur qui a bloqué le bot est ignoré.
"""

from __future__ import annotations

import uuid
from typing import Protocol

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardMarkup

from mikrozone.bot import keyboards, texts
from mikrozone.core.logging import get_logger
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import Event
from mikrozone.modules.organizations import approvals
from mikrozone.modules.organizations import service as organizations
from mikrozone.modules.resellers import service as resellers
from mikrozone.tenancy import ActorContext, Permission

log = get_logger(__name__)


class Notifier(Protocol):
    async def send(
        self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup | None = None
    ) -> None: ...


class BotNotifier:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def send(
        self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup | None = None
    ) -> None:
        try:
            await self.bot.send_message(chat_id, text, reply_markup=keyboard)
        except TelegramAPIError as exc:  # bot bloqué, compte supprimé…
            log.warning("telegram_notification_failed", chat_id=chat_id, error=type(exc).__name__)


class LogNotifier:
    """Sans jeton de bot configuré : on trace l'intention, sans le contenu."""

    async def send(
        self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup | None = None
    ) -> None:
        log.info("telegram_notification_skipped", chat_id=chat_id)


def _system(event: Event) -> ActorContext:
    if event.organization_id is None:
        raise ValueError(f"Événement {event.id} sans organisation")
    return ActorContext.system(
        event.organization_id, task=f"notify.{event.topic}", request_id=f"event-{event.id}"
    )


def _member(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


async def topup_declared(db: Database, notifier: Notifier, event: Event) -> None:
    ctx = _system(event)
    async with db.tenant(ctx.organization_id) as session:
        topup = await resellers.get_topup(session, ctx, event.aggregate_id)
        if topup.status != "pending":
            return
        recipients = await organizations.telegram_ids_with_permission(
            session,
            ctx,
            Permission.RESELLERS_TOPUP_APPROVE,
            exclude_member_id=_member(event.payload.get("requested_by")),
        )
    for chat_id in recipients:
        await notifier.send(
            chat_id,
            "💰 Paiement déclaré\n" + texts.topup_line(topup),
            keyboards.topup_decision(topup.id),
        )


async def topped_up(db: Database, notifier: Notifier, event: Event) -> None:
    ctx = _system(event)
    async with db.tenant(ctx.organization_id) as session:
        contact = await resellers.reseller_contact(session, ctx, event.aggregate_id)
        view = await resellers.wallet(session, ctx, event.aggregate_id)
    if contact.telegram_user_id:
        amount = int(event.payload.get("amount_minor", 0))
        await notifier.send(
            contact.telegram_user_id,
            f"✅ Votre compte a été crédité de {texts.fcfa(amount)}.\n"
            f"Solde : {texts.fcfa(view.balance_minor)}",
        )


async def topup_rejected(db: Database, notifier: Notifier, event: Event) -> None:
    ctx = _system(event)
    async with db.tenant(ctx.organization_id) as session:
        topup = await resellers.get_topup(session, ctx, event.aggregate_id)
        contact = await resellers.reseller_contact(session, ctx, topup.reseller_id)
    # Seul le revendeur qui a lui-même déclaré est prévenu (pas une saisie annulée du gérant).
    if contact.telegram_user_id and topup.requested_by == contact.member_id:
        await notifier.send(
            contact.telegram_user_id,
            f"✖ Votre déclaration de {texts.fcfa(topup.amount_minor)} "
            f"(réf. {texts.esc(topup.external_reference or '-')}) n'a pas été validée.",
        )


async def approval_requested(db: Database, notifier: Notifier, event: Event) -> None:
    ctx = _system(event)
    async with db.tenant(ctx.organization_id) as session:
        request = await approvals.get_approval(session, ctx, event.aggregate_id)
        permission = approvals.APPROVAL_PERMISSIONS.get(request.action)
        if permission is None or request.status != "pending":
            return
        recipients = await organizations.telegram_ids_with_permission(
            session, ctx, permission, exclude_member_id=request.requested_by
        )
    for chat_id in recipients:
        await notifier.send(
            chat_id,
            f"🔐 Validation demandée — {texts.fcfa(request.amount_minor or 0)}\n"
            f"{texts.esc(request.reason)}",
            keyboards.approval_decision(request.id),
        )


async def reseller_status(db: Database, notifier: Notifier, event: Event) -> None:
    ctx = _system(event)
    async with db.tenant(ctx.organization_id) as session:
        contact = await resellers.reseller_contact(session, ctx, event.aggregate_id)
        creator = await organizations.member_telegram_id(session, ctx, contact.created_by)
    name = f"{texts.esc(contact.code)} {texts.esc(contact.display_name)}"
    if event.topic == "reseller.activated" and creator:
        await notifier.send(creator, f"🎉 {name} a rejoint MikroZone et peut commencer.")
    elif event.topic == "reseller.suspended" and contact.telegram_user_id:
        await notifier.send(
            contact.telegram_user_id,
            "⏸ Votre compte revendeur est suspendu. Contactez votre gestionnaire.",
        )
    elif event.topic == "reseller.reactivated" and contact.telegram_user_id:
        await notifier.send(contact.telegram_user_id, "▶️ Votre compte revendeur est réactivé.")
