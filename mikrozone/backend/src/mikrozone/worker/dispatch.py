"""Publication des événements de l'outbox vers Celery et aiguillage vers les consommateurs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol

from mikrozone.bot import notifications
from mikrozone.bot.notifications import Notifier
from mikrozone.core.logging import get_logger
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import Event
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.worker import consumers

log = get_logger(__name__)


class Deps(Protocol):
    """Ce dont les consommateurs ont besoin (le conteneur du processus le fournit)."""

    db: Database
    notifier: Notifier
    vault: SecretVault
    gateways: GatewayFactory


Handler = Callable[[Deps, Event], Awaitable[None]]
SimpleHandler = Callable[[Database, Notifier, Event], Awaitable[None]]


def _simple(handler: SimpleHandler) -> Handler:
    async def run(deps: Deps, event: Event) -> None:
        await handler(deps.db, deps.notifier, event)

    run.__name__ = handler.__name__
    return run


# Sujet -> consommateurs. Complété lot par lot (ex. « payment.succeeded » → checkout au lot 9).
HANDLERS: dict[str, list[Handler]] = {
    "member.joined": [_simple(consumers.activate_reseller_on_join)],
    "reseller.topup_declared": [_simple(notifications.topup_declared)],
    "reseller.topped_up": [_simple(notifications.topped_up)],
    "reseller.topup_rejected": [_simple(notifications.topup_rejected)],
    "approval.requested": [_simple(notifications.approval_requested)],
    "reseller.activated": [_simple(notifications.reseller_status)],
    "reseller.suspended": [_simple(notifications.reseller_status)],
    "reseller.reactivated": [_simple(notifications.reseller_status)],
    # Lot 3 : opérations routeur et saga des lots de tickets.
    "router.operation.queued": [consumers.run_router_operation],
    "router.operation.finished": [consumers.router_operation_finished],
    "voucher.batch.ready": [notifications.batch_ready],
    "voucher.batch.failed": [notifications.batch_failed],
    "commission.accrued": [_simple(notifications.commission_accrued)],
}


class CeleryDispatcher:
    """Envoie l'identifiant de l'événement à la file « default » ; le contenu reste en base."""

    def __init__(self, send_task: Callable[..., object]) -> None:
        self._send_task = send_task

    async def dispatch(self, event: Event) -> None:
        await asyncio.to_thread(
            self._send_task,
            "mikrozone.events.handle",
            args=[event.id, event.topic],
            queue="default",
        )


async def handle(deps: Deps, event: Event) -> None:
    handlers = HANDLERS.get(event.topic, [])
    if not handlers:
        log.info("event_without_consumer", event_id=event.id, topic=event.topic)
    for handler in handlers:
        await handler(deps, event)
