"""Consommateurs d'événements de l'outbox (idempotents : un événement peut arriver deux fois)."""

from __future__ import annotations

from mikrozone.bot.notifications import Notifier
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import Event
from mikrozone.modules.resellers import service as resellers
from mikrozone.tenancy import ActorContext


async def activate_reseller_on_join(db: Database, notifier: Notifier, event: Event) -> None:
    """Un revendeur invité devient actif dès que son compte Telegram est rattaché."""
    if event.organization_id is None:
        return
    async with db.tenant(event.organization_id) as session:
        ctx = ActorContext.system(
            event.organization_id,
            task="resellers.activate_on_join",
            request_id=f"event-{event.id}",
        )
        await resellers.activate_for_member(session, ctx, event.aggregate_id)
