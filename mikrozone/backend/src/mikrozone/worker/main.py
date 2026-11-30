"""Application Celery : files, tâches et planification.

Lancement : ``celery -A mikrozone.worker.main worker -Q default`` et
``celery -A mikrozone.worker.main beat`` (une seule instance de beat).
"""

from __future__ import annotations

from celery import Celery
from sqlalchemy import select

from mikrozone.core.logging import configure_logging
from mikrozone.infra.outbox import Event, OutboxEvent, OutboxRelay
from mikrozone.settings import get_settings
from mikrozone.worker import dispatch, runtime

settings = get_settings()
configure_logging(settings.log_level, json=settings.log_json)

app = Celery("mikrozone", broker=settings.effective_broker_url)
app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="default",
    # Files de l'architecture (§15) ; seules « default » a des tâches au lot 0.
    task_routes={
        "mikrozone.events.*": {"queue": "default"},
        "mikrozone.outbox.*": {"queue": "default"},
    },
    beat_schedule={
        "outbox-relay": {
            "task": "mikrozone.outbox.relay",
            "schedule": settings.outbox_relay_interval_seconds,
        }
    },
    broker_transport_options={"visibility_timeout": 4 * 3600},
)


@app.task(name="mikrozone.outbox.relay")
def relay_outbox() -> int:
    c = runtime.container()
    relay = OutboxRelay(
        c.db, dispatch.CeleryDispatcher(app.send_task), batch_size=settings.outbox_batch_size
    )
    return runtime.run(relay.run_once())


@app.task(name="mikrozone.events.handle")
def handle_event(event_id: int, topic: str) -> None:
    async def _run() -> None:
        async with runtime.container().db.system() as session:
            row = (
                await session.execute(select(OutboxEvent).where(OutboxEvent.id == event_id))
            ).scalar_one()
            event = Event(
                id=row.id,
                organization_id=row.organization_id,
                topic=row.topic,
                aggregate_type=row.aggregate_type,
                aggregate_id=row.aggregate_id,
                payload=row.payload,
                created_at=row.created_at,
            )
        await dispatch.handle(event)

    runtime.run(_run())
