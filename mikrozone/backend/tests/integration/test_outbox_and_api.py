"""Boîte d'envoi transactionnelle, relais concurrents, API de santé."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from sqlalchemy import select

from mikrozone.container import Container
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import InMemoryDispatcher, OutboxEvent, OutboxRelay, add_event
from mikrozone.main import create_app
from mikrozone.worker.dispatch import CeleryDispatcher
from tests.conftest import Org, make_settings

pytestmark = pytest.mark.integration


async def _drain(db: Database) -> None:
    """Publie tout ce qui attend (événements des autres tests), pour partir d'un état connu."""
    sink = InMemoryDispatcher()
    while await OutboxRelay(db, sink, batch_size=500).run_once():
        pass


async def test_event_exists_only_if_the_transaction_commits(db: Database, org_a: Org) -> None:
    aggregate = uuid.uuid4()
    with pytest.raises(RuntimeError, match="annulation"):
        async with db.tenant(org_a.id) as session:
            add_event(session, org_a.id, "test.rolled_back", ("test", aggregate), {"n": 1})
            raise RuntimeError("annulation")
    async with db.tenant(org_a.id) as session:
        add_event(session, org_a.id, "test.committed", ("test", aggregate), {"n": 2})
    async with db.tenant(org_a.id) as session:
        topics = (
            (
                await session.execute(
                    select(OutboxEvent.topic).where(OutboxEvent.aggregate_id == aggregate)
                )
            )
            .scalars()
            .all()
        )
    assert topics == ["test.committed"]


async def test_relay_publishes_once_and_retries_failures(db: Database, org_a: Org) -> None:
    await _drain(db)
    async with db.tenant(org_a.id) as session:
        add_event(session, org_a.id, "test.ok", ("test", uuid.uuid4()), {})
        add_event(session, org_a.id, "test.broker_down", ("test", uuid.uuid4()), {})
    dispatcher = InMemoryDispatcher()
    dispatcher.failing_topics.add("test.broker_down")
    relay = OutboxRelay(db, dispatcher)
    assert await relay.run_once() == 1
    # 2e passage : l'événement publié ne repart pas, l'échec est retenté (et échoue encore).
    assert await relay.run_once() == 0
    dispatcher.failing_topics.clear()
    assert await relay.run_once() == 1  # 3e passage : le courtier est revenu
    assert [e.topic for e in dispatcher.events] == ["test.ok", "test.broker_down"]
    async with db.system() as session:
        failed = (
            await session.execute(
                select(OutboxEvent).where(OutboxEvent.topic == "test.broker_down")
            )
        ).scalar_one()
    assert failed.attempts == 3
    assert failed.last_error is None
    assert failed.published_at is not None


async def test_concurrent_relays_never_publish_twice(db: Database, org_a: Org) -> None:
    await _drain(db)
    async with db.tenant(org_a.id) as session:
        for i in range(60):
            add_event(session, org_a.id, "test.burst", ("test", uuid.uuid4()), {"i": i})

    class SlowDispatcher(InMemoryDispatcher):
        async def dispatch(self, event: object) -> None:
            await asyncio.sleep(0.005)
            await super().dispatch(event)  # type: ignore[arg-type]

    dispatchers = [SlowDispatcher() for _ in range(3)]
    relays = [OutboxRelay(db, d, batch_size=10) for d in dispatchers]

    async def run(relay: OutboxRelay) -> None:
        while await relay.run_once():
            pass

    await asyncio.gather(*(run(r) for r in relays))
    published = [e.id for d in dispatchers for e in d.events]
    assert len(published) == 60
    assert len(set(published)) == 60
    assert sum(1 for d in dispatchers if d.events) >= 2  # le travail a bien été partagé


async def test_celery_dispatcher_sends_only_identifiers() -> None:
    sent: list[tuple[str, dict[str, object]]] = []

    def send_task(name: str, **kwargs: object) -> None:
        sent.append((name, kwargs))

    from datetime import UTC, datetime  # noqa: PLC0415

    from mikrozone.infra.outbox import Event  # noqa: PLC0415

    event = Event(
        7, uuid.uuid4(), "x.y", "x", uuid.uuid4(), {"secret": "ne part pas"}, datetime.now(UTC)
    )
    await CeleryDispatcher(send_task).dispatch(event)
    assert sent == [("mikrozone.events.handle", {"args": [7, "x.y"], "queue": "default"})]


async def test_health_endpoints(db: Database) -> None:
    settings = make_settings()
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            live = await client.get("/health/live")
            ready = await client.get("/health/ready", headers={"X-Request-ID": "abcdef123456"})
    assert live.status_code == 200
    assert ready.status_code == 200, ready.text
    assert ready.json()["checks"] == {"database": "ok", "redis": "ok"}
    assert ready.headers["X-Request-ID"] == "abcdef123456"


async def test_api_refuses_to_start_with_a_role_bypassing_rls(db: Database) -> None:
    base = make_settings()
    settings = make_settings(database_url=base.database_system_url)
    app = create_app(settings, container=Container.build(settings))
    with pytest.raises(RuntimeError, match="contourne la RLS"):
        async with app.router.lifespan_context(app):
            pass
    await app.state.container.aclose()
