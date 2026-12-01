"""Application Celery : files, tâches et planification.

Lancement : ``celery -A mikrozone.worker.main worker -Q default`` et
``celery -A mikrozone.worker.main beat`` (une seule instance de beat).
"""

from __future__ import annotations

from celery import Celery
from sqlalchemy import select

from mikrozone.core.logging import configure_logging, get_logger
from mikrozone.infra.outbox import Event, OutboxEvent, OutboxRelay
from mikrozone.modules.ledger import service as ledger
from mikrozone.settings import get_settings
from mikrozone.worker import consumers, dispatch, runtime

settings = get_settings()
log = get_logger(__name__)
configure_logging(settings.log_level, json=settings.log_json)

app = Celery("mikrozone", broker=settings.effective_broker_url)
app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="default",
    # Files de l'architecture (§15) : seule « default » a des tâches pour l'instant ;
    # « router », « payments » et « documents » arrivent avec leurs lots.
    task_routes={"mikrozone.*": {"queue": "default"}},
    beat_schedule={
        "outbox-relay": {
            "task": "mikrozone.outbox.relay",
            "schedule": settings.outbox_relay_interval_seconds,
        },
        "ledger-drift": {"task": "mikrozone.ledger.check_drift", "schedule": 3600.0},
        # Nouveaux essais des opérations routeur (routeur injoignable, worker arrêté).
        "router-run-due": {"task": "mikrozone.router.run_due", "schedule": 20.0},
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
        await dispatch.handle(runtime.container(), event)

    runtime.run(_run())


@app.task(name="mikrozone.ledger.check_drift")
def check_ledger_drift() -> int:
    """Alerte si un solde tenu diffère de son recalcul depuis les écritures (doit valoir 0)."""

    async def _run() -> int:
        async with runtime.container().db.system() as session:
            return await ledger.drift_count(session)

    drifted = runtime.run(_run())
    if drifted:
        log.error("ledger_drift_detected", accounts=drifted)
    return drifted


@app.task(name="mikrozone.router.run_due")
def run_due_router_operations() -> int:
    c = runtime.container()
    return runtime.run(consumers.operation_runner(c.db, c.gateways, c.vault).run_due())
