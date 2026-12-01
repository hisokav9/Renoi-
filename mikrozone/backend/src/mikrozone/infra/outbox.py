"""Boîte d'envoi transactionnelle (DT-07).

Un événement métier est écrit dans ``outbox_events`` **dans la même transaction** que le
changement d'état qui le provoque : si la transaction est annulée, l'événement n'existe pas ; si
elle est validée, il sera publié même si le courtier est momentanément indisponible.

Le relais (rôle ``mz_system``) lit les événements non publiés avec ``FOR UPDATE SKIP LOCKED`` :
plusieurs relais peuvent tourner sans publier deux fois le même événement. La livraison est
« au moins une fois » (un relais peut tomber entre l'envoi et la validation) : les consommateurs
sont idempotents, la clé étant l'identifiant de l'événement.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import BigInteger, ForeignKey, Identity, Index, Text, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.core.canonical import canonical_json
from mikrozone.core.logging import get_logger
from mikrozone.infra.db import Base, Database, JsonDict, session_tenant

log = get_logger(__name__)

MAX_ATTEMPTS = 20


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("ix_outbox_events_unpublished", "id", postgresql_where=text("published_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    organization_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("organizations.id"))
    topic: Mapped[str] = mapped_column(Text)
    aggregate_type: Mapped[str] = mapped_column(Text)
    aggregate_id: Mapped[uuid.UUID]
    payload: Mapped[JsonDict]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    published_at: Mapped[datetime | None]
    attempts: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text)


@dataclass(frozen=True, slots=True)
class Event:
    id: int
    organization_id: uuid.UUID | None
    topic: str
    aggregate_type: str
    aggregate_id: uuid.UUID
    payload: JsonDict
    created_at: datetime


class EventDispatcher(Protocol):
    async def dispatch(self, event: Event) -> None: ...


def add_event(
    session: AsyncSession,
    organization_id: uuid.UUID,
    topic: str,
    aggregate: tuple[str, uuid.UUID],
    payload: Mapping[str, Any],
) -> OutboxEvent:
    """Ajoute un événement à la transaction en cours (même session que le changement d'état)."""
    if session_tenant(session) != organization_id:
        raise RuntimeError("Événement écrit hors de la session de son organisation")
    canonical_json(payload)  # refuse tôt un contenu non sérialisable
    event = OutboxEvent(
        organization_id=organization_id,
        topic=topic,
        aggregate_type=aggregate[0],
        aggregate_id=aggregate[1],
        payload=dict(payload),
    )
    session.add(event)
    return event


class InMemoryDispatcher:
    """Dispatcher de test : garde les événements, peut simuler un courtier en panne."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self.failing_topics: set[str] = set()

    async def dispatch(self, event: Event) -> None:
        if event.topic in self.failing_topics:
            raise ConnectionError(f"courtier indisponible pour {event.topic}")
        self.events.append(event)


class OutboxRelay:
    def __init__(self, db: Database, dispatcher: EventDispatcher, *, batch_size: int = 100) -> None:
        self._db = db
        self._dispatcher = dispatcher
        self._batch_size = batch_size

    async def run_once(self) -> int:
        """Publie un lot d'événements en attente ; renvoie le nombre publiés."""
        published = 0
        async with self._db.system() as session:
            rows = (
                (
                    await session.execute(
                        select(OutboxEvent)
                        .where(
                            OutboxEvent.published_at.is_(None),
                            OutboxEvent.attempts < MAX_ATTEMPTS,
                        )
                        .order_by(OutboxEvent.id)
                        .limit(self._batch_size)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                row.attempts += 1
                try:
                    await self._dispatcher.dispatch(
                        Event(
                            id=row.id,
                            organization_id=row.organization_id,
                            topic=row.topic,
                            aggregate_type=row.aggregate_type,
                            aggregate_id=row.aggregate_id,
                            payload=row.payload,
                            created_at=row.created_at,
                        )
                    )
                except Exception as exc:
                    row.last_error = f"{type(exc).__name__}: {exc}"[:500]
                    log.warning("outbox_dispatch_failed", event_id=row.id, topic=row.topic)
                    if row.attempts >= MAX_ATTEMPTS:
                        log.error("outbox_event_abandoned", event_id=row.id, topic=row.topic)
                else:
                    row.published_at = datetime.now(UTC)
                    row.last_error = None
                    published += 1
        return published
