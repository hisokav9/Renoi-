"""Publication des événements de l'outbox vers Celery et aiguillage vers les consommateurs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from mikrozone.core.logging import get_logger
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import Event
from mikrozone.worker import consumers

log = get_logger(__name__)

Handler = Callable[[Database, Event], Awaitable[None]]

# Sujet -> consommateurs. Complété lot par lot (ex. « payment.succeeded » → checkout au lot 9).
HANDLERS: dict[str, list[Handler]] = {
    "member.joined": [consumers.activate_reseller_on_join],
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


async def handle(db: Database, event: Event) -> None:
    handlers = HANDLERS.get(event.topic, [])
    if not handlers:
        log.info("event_without_consumer", event_id=event.id, topic=event.topic)
    for handler in handlers:
        await handler(db, event)
