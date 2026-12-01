"""Opérations routeur : file d'attente, bail, une modification à la fois, reprises, journal.

Une opération est une **action typée** (jamais une commande brute) enregistrée en base avant
toute exécution. Le worker l'exécute en trois temps :

1. **prise du bail** (transaction courte) : ``queued`` → ``running``. L'index unique
   ``uq_router_operations_one_mutation`` garantit qu'un routeur ne subit qu'une modification à la
   fois ; un worker arrêté en cours de route perd son bail, qui expire et l'opération reprend ;
2. **exécution** : l'action lit ce dont elle a besoin en base (``prepare``), puis parle au
   routeur hors transaction (``apply``). Les secrets préparés (codes de tickets) ne vivent qu'en
   mémoire : ni dans ``params``, ni dans ``result``, ni dans les journaux ;
3. **clôture** : ``succeeded`` ou ``failed`` + événement ``router.operation.finished`` (outbox),
   auquel réagit le module demandeur (saga). Routeur injoignable : nouvel essai différé
   (30 s, 1 min, 2 min…) jusqu'à ``max_attempts``, puis échec.

Les actions sont fournies par les modules qui en ont besoin (tickets, portail…) et réunies dans
un ``ActionRegistry`` par le worker : ce module ne dépend d'aucun d'eux.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Protocol

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import AppError, NotFoundError
from mikrozone.core.logging import get_logger
from mikrozone.infra.db import Database, JsonDict
from mikrozone.infra.outbox import add_event
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.mikrotik.gateway import RouterGateway
from mikrozone.mikrotik.types import RouterError, RouterTarget, RouterUnreachableError
from mikrozone.modules.network import service as network
from mikrozone.modules.network.models import RouterOperation, RouterOperationEvent
from mikrozone.tenancy import ActorContext

log = get_logger(__name__)

LEASE = timedelta(minutes=5)
FINISHED_TOPIC = "router.operation.finished"
QUEUED_TOPIC = "router.operation.queued"


class RouterAction(Protocol):
    """Contrat d'une action. ``prepare`` lit la base (session de l'organisation) ; ``apply`` et
    ``compensate`` ne parlent qu'au routeur ; ``compensate`` défait au mieux un ``apply``
    partiel (échec définitif)."""

    name: ClassVar[str]
    version: ClassVar[int]
    mutating: ClassVar[bool]

    async def prepare(self, session: AsyncSession, ctx: ActorContext, params: JsonDict) -> Any: ...

    async def apply(
        self, gateway: RouterGateway, target: RouterTarget, prepared: Any
    ) -> JsonDict: ...

    async def compensate(
        self, gateway: RouterGateway, target: RouterTarget, prepared: Any
    ) -> None: ...


class ActionRegistry:
    def __init__(self, actions: Iterable[RouterAction]) -> None:
        self._actions: dict[str, RouterAction] = {}
        for action in actions:
            if action.name in self._actions:
                raise ValueError(f"Action déjà enregistrée : {action.name}")
            self._actions[action.name] = action

    def get(self, name: str) -> RouterAction | None:
        return self._actions.get(name)

    def names(self) -> list[str]:
        return sorted(self._actions)


def backoff(attempt: int) -> timedelta:
    """30 s, 1 min, 2 min, 4 min… plafonné à 15 min."""
    return timedelta(seconds=min(30 * 2 ** max(attempt - 1, 0), 900))


def _journal(session: AsyncSession, op: RouterOperation, kind: str, **data: Any) -> None:
    session.add(
        RouterOperationEvent(
            organization_id=op.organization_id, operation_id=op.id, kind=kind, data=data
        )
    )


async def submit(
    session: AsyncSession,
    ctx: ActorContext,
    router_id: uuid.UUID,
    action: type[RouterAction] | RouterAction,
    params: Mapping[str, Any],
    *,
    idempotency_key: str,
    max_attempts: int = 5,
) -> RouterOperation:
    """Met une opération en file (même transaction que l'état métier qui la motive).

    Ne vérifie pas de permission : le module demandeur l'a fait. Rejouer la même clé renvoie
    l'opération d'origine."""
    ctx.bind(session)
    existing = (
        await session.execute(
            select(RouterOperation).where(RouterOperation.idempotency_key == idempotency_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    op = RouterOperation(
        organization_id=ctx.organization_id,
        router_id=router_id,
        action=action.name,
        action_version=action.version,
        mutating=action.mutating,
        params=dict(params),
        idempotency_key=idempotency_key,
        status="queued",
        requested_by_member_id=ctx.member_id,
        requested_by_system=None if ctx.member_id else (ctx.system_task or "system"),
        max_attempts=max_attempts,
    )
    session.add(op)
    await session.flush()
    _journal(session, op, "queued")
    add_event(session, ctx.organization_id, QUEUED_TOPIC, ("router_operation", op.id), {})
    return op


@dataclass(frozen=True, slots=True)
class OperationView:
    id: uuid.UUID
    action: str
    status: str
    attempts: int
    error_code: str | None
    result: JsonDict | None


async def get(session: AsyncSession, ctx: ActorContext, operation_id: uuid.UUID) -> OperationView:
    op = (
        await ctx.bind(session).execute(
            select(RouterOperation).where(RouterOperation.id == operation_id)
        )
    ).scalar_one_or_none()
    if op is None:
        raise NotFoundError("Opération introuvable")
    return OperationView(op.id, op.action, op.status, op.attempts, op.error_code, op.result)


@dataclass(frozen=True, slots=True)
class _Claimed:
    router_id: uuid.UUID
    action: str
    params: JsonDict
    attempts: int
    max_attempts: int


class OperationRunner:
    """Exécute les opérations (worker). Plusieurs workers peuvent tourner en parallèle."""

    def __init__(
        self,
        db: Database,
        gateways: GatewayFactory,
        vault: SecretVault,
        registry: ActionRegistry,
        *,
        lease_owner: str,
    ) -> None:
        self._db = db
        self._gateways = gateways
        self._vault = vault
        self._registry = registry
        self._owner = lease_owner

    async def run_due(self, *, now: datetime | None = None, limit: int = 20) -> int:
        """Exécute les opérations dues (nouvel essai, bail expiré). Renvoie le nombre traité."""
        now = now or datetime.now(UTC)
        async with self._db.system() as session:
            rows = (
                await session.execute(
                    select(RouterOperation.organization_id, RouterOperation.id)
                    .where(
                        or_(
                            (RouterOperation.status == "queued")
                            & (
                                RouterOperation.not_before.is_(None)
                                | (RouterOperation.not_before <= now)
                            ),
                            (RouterOperation.status == "running")
                            & (RouterOperation.lease_expires_at < now),
                        )
                    )
                    .order_by(RouterOperation.created_at)
                    .limit(limit)
                )
            ).all()
        for org_id, op_id in rows:
            await self.run(org_id, op_id, now=now)
        return len(rows)

    async def run(  # noqa: PLR0911 - une sortie par issue possible, plus lisible ainsi
        self, organization_id: uuid.UUID, operation_id: uuid.UUID, *, now: datetime | None = None
    ) -> str:
        """Exécute une opération si elle est due ; renvoie son statut après passage."""
        now = now or datetime.now(UTC)
        claimed = await self._claim(organization_id, operation_id, now)
        if isinstance(claimed, str):
            return claimed
        action = self._registry.get(claimed.action)
        if action is None:
            return await self._finish(
                organization_id, operation_id, now, error=("unknown_action", claimed.action)
            )
        ctx = ActorContext.system(
            organization_id, task=f"router.{claimed.action}", request_id=f"op-{operation_id}"
        )
        try:
            async with self._db.tenant(organization_id) as session:
                target = await network.router_target(
                    session, ctx, claimed.router_id, vault=self._vault
                )
                prepared = await action.prepare(session, ctx, claimed.params)
            gateway = self._gateways.for_target(target)
        except AppError as exc:  # garde-fous de connexion, données manquantes : définitif
            return await self._finish(organization_id, operation_id, now, error=(exc.code, None))
        except NotImplementedError:  # adaptateur réel pas encore livré
            return await self._finish(
                organization_id, operation_id, now, error=("adapter_unavailable", None)
            )
        try:
            result = await action.apply(gateway, target, prepared)
        except RouterUnreachableError:
            if claimed.attempts < claimed.max_attempts:
                return await self._retry(organization_id, operation_id, now, claimed.attempts)
            return await self._finish(
                organization_id, operation_id, now, error=("router_unreachable", None)
            )
        except (RouterError, ValueError) as exc:
            try:
                await action.compensate(gateway, target, prepared)
                compensated = True
            except (RouterError, ValueError):
                compensated = False
            log.warning(
                "router_operation_failed",
                operation_id=str(operation_id),
                action=claimed.action,
                error=type(exc).__name__,
            )
            return await self._finish(
                organization_id,
                operation_id,
                now,
                error=("router_error", str(exc)[:500]),
                compensated=compensated,
            )
        return await self._finish(organization_id, operation_id, now, result=result)

    async def _claim(
        self, organization_id: uuid.UUID, operation_id: uuid.UUID, now: datetime
    ) -> _Claimed | str:
        async with self._db.tenant(organization_id) as session:
            op = (
                await session.execute(
                    select(RouterOperation)
                    .where(RouterOperation.id == operation_id)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if op is None:
                return "busy"
            due = (op.status == "queued" and (op.not_before is None or op.not_before <= now)) or (
                op.status == "running"
                and op.lease_expires_at is not None
                and op.lease_expires_at < now
            )
            if not due:
                return op.status
            if op.attempts >= op.max_attempts:  # bail expiré au dernier essai
                op.status, op.error_code, op.finished_at = "failed", "lease_expired", now
                op.lease_owner = op.lease_expires_at = None
                _journal(session, op, "failed", error_code="lease_expired")
                self._finished_event(session, op)
                return op.status
            claimed = _Claimed(
                op.router_id, op.action, dict(op.params), op.attempts + 1, op.max_attempts
            )
            try:
                async with session.begin_nested():
                    await session.execute(
                        update(RouterOperation)
                        .where(RouterOperation.id == op.id)
                        .values(
                            status="running",
                            lease_owner=self._owner,
                            lease_expires_at=now + LEASE,
                            attempts=claimed.attempts,
                            started_at=op.started_at or now,
                        )
                        .execution_options(synchronize_session=False)
                    )
            except IntegrityError:  # une autre modification est en cours sur ce routeur
                return "busy"
            _journal(session, op, "started", attempt=claimed.attempts)
            return claimed

    async def _locked_running(
        self, session: AsyncSession, operation_id: uuid.UUID
    ) -> RouterOperation | None:
        op = (
            await session.execute(
                select(RouterOperation)
                .where(RouterOperation.id == operation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        if op.status != "running" or op.lease_owner != self._owner:
            return None  # bail perdu entre-temps : un autre worker a repris l'opération
        return op

    async def _retry(
        self, organization_id: uuid.UUID, operation_id: uuid.UUID, now: datetime, attempt: int
    ) -> str:
        async with self._db.tenant(organization_id) as session:
            op = await self._locked_running(session, operation_id)
            if op is None:
                return "lost"
            op.status, op.not_before = "queued", now + backoff(attempt)
            op.lease_owner = op.lease_expires_at = None
            op.error_code = "router_unreachable"
            _journal(session, op, "retry", attempt=attempt, not_before=op.not_before.isoformat())
            return op.status

    async def _finish(
        self,
        organization_id: uuid.UUID,
        operation_id: uuid.UUID,
        now: datetime,
        *,
        result: JsonDict | None = None,
        error: tuple[str, str | None] | None = None,
        compensated: bool | None = None,
    ) -> str:
        async with self._db.tenant(organization_id) as session:
            op = await self._locked_running(session, operation_id)
            if op is None:
                return "lost"
            op.lease_owner = op.lease_expires_at = None
            op.finished_at = now
            if error is None:
                op.status, op.result, op.error_code = "succeeded", result or {}, None
                _journal(session, op, "succeeded")
            else:
                op.status, op.error_code, op.error_detail = "failed", error[0], error[1]
                _journal(session, op, "failed", error_code=error[0], compensated=compensated)
            self._finished_event(session, op)
            return op.status

    @staticmethod
    def _finished_event(session: AsyncSession, op: RouterOperation) -> None:
        add_event(
            session,
            op.organization_id,
            FINISHED_TOPIC,
            ("router_operation", op.id),
            {
                "action": op.action,
                "status": op.status,
                "params": op.params,
                "result": op.result,
                "error_code": op.error_code,
            },
        )
