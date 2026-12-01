"""Confirmation explicite des actions sensibles (architecture §6.3).

Parcours : le service prépare l'action et crée une confirmation (récapitulatif + empreinte
SHA-256 du contenu) ; le bouton « Confirmer » ne porte que l'identifiant ; à l'exécution, le
service consomme la confirmation en présentant exactement le même contenu. Une confirmation est
liée à son auteur, expire, et ne sert qu'une fois.
"""

from __future__ import annotations

import hmac
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.canonical import sha256_of
from mikrozone.core.errors import ConfirmationError, ForbiddenError
from mikrozone.modules.organizations.models import ActionConfirmation
from mikrozone.tenancy import ActorContext


def _actor(ctx: ActorContext) -> uuid.UUID:
    if ctx.member_id is None:
        raise ForbiddenError("Seul un membre confirme une action")
    return ctx.member_id


async def request_confirmation(
    session: AsyncSession,
    ctx: ActorContext,
    action: str,
    payload: Mapping[str, Any],
    *,
    ttl: timedelta,
    now: datetime | None = None,
) -> ActionConfirmation:
    confirmation = ActionConfirmation(
        organization_id=ctx.organization_id,
        actor_member_id=_actor(ctx),
        action=action,
        payload=dict(payload),
        payload_sha256=sha256_of(payload),
        expires_at=(now or datetime.now(UTC)) + ttl,
    )
    ctx.bind(session).add(confirmation)
    await session.flush()
    return confirmation


async def consume_confirmation(
    session: AsyncSession,
    ctx: ActorContext,
    confirmation_id: uuid.UUID,
    action: str,
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> ActionConfirmation:
    """Valide puis consomme la confirmation, dans la transaction qui exécute l'action."""
    actor = _actor(ctx)
    current = now or datetime.now(UTC)
    confirmation = (
        await ctx.bind(session).execute(
            select(ActionConfirmation)
            .where(ActionConfirmation.id == confirmation_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    # Même réponse pour « inconnue » et « appartient à quelqu'un d'autre ».
    if confirmation is None or confirmation.actor_member_id != actor:
        raise ConfirmationError("Confirmation introuvable")
    if confirmation.status != "pending":
        raise ConfirmationError("Confirmation déjà utilisée ou annulée")
    if confirmation.expires_at <= current:
        # L'erreur annule la transaction : l'état « expirée » se déduit de expires_at.
        raise ConfirmationError("Confirmation expirée, recommencez")
    if confirmation.action != action or not hmac.compare_digest(
        confirmation.payload_sha256, sha256_of(payload)
    ):
        raise ConfirmationError("L'action ne correspond pas au récapitulatif confirmé")
    confirmation.status = "confirmed"
    confirmation.decided_at = current
    await session.flush()
    return confirmation


async def cancel_confirmation(
    session: AsyncSession, ctx: ActorContext, confirmation_id: uuid.UUID
) -> None:
    actor = _actor(ctx)
    confirmation = (
        await ctx.bind(session).execute(
            select(ActionConfirmation)
            .where(ActionConfirmation.id == confirmation_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if confirmation is None or confirmation.actor_member_id != actor:
        raise ConfirmationError("Confirmation introuvable")
    if confirmation.status == "pending":
        confirmation.status = "cancelled"
        confirmation.decided_at = datetime.now(UTC)


async def pending_confirmation(
    session: AsyncSession,
    ctx: ActorContext,
    confirmation_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> ActionConfirmation:
    """Confirmation en attente appartenant à l'acteur (lecture, sans la consommer)."""
    actor = _actor(ctx)
    confirmation = (
        await ctx.bind(session).execute(
            select(ActionConfirmation).where(ActionConfirmation.id == confirmation_id)
        )
    ).scalar_one_or_none()
    if confirmation is None or confirmation.actor_member_id != actor:
        raise ConfirmationError("Confirmation introuvable")
    if confirmation.status != "pending":
        raise ConfirmationError("Confirmation déjà utilisée ou annulée")
    if confirmation.expires_at <= (now or datetime.now(UTC)):
        raise ConfirmationError("Confirmation expirée, recommencez")
    return confirmation
