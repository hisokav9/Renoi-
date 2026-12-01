"""Consommateurs d'événements de l'outbox (idempotents : un événement peut arriver deux fois)."""

from __future__ import annotations

import os
import socket
import uuid
from typing import TYPE_CHECKING

from mikrozone.bot.notifications import Notifier
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import Event
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.modules.network.operations import ActionRegistry, OperationRunner
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.vouchers import actions as voucher_actions
from mikrozone.modules.vouchers import service as vouchers
from mikrozone.tenancy import ActorContext

if TYPE_CHECKING:
    from mikrozone.worker.dispatch import Deps


def _system(event: Event, task: str) -> ActorContext:
    if event.organization_id is None:
        raise ValueError(f"Événement {event.id} sans organisation")
    return ActorContext.system(event.organization_id, task=task, request_id=f"event-{event.id}")


async def activate_reseller_on_join(db: Database, notifier: Notifier, event: Event) -> None:
    """Un revendeur invité devient actif dès que son compte Telegram est rattaché."""
    if event.organization_id is None:
        return
    async with db.tenant(event.organization_id) as session:
        ctx = _system(event, "resellers.activate_on_join")
        await resellers.activate_for_member(session, ctx, event.aggregate_id)


def router_registry(vault: SecretVault) -> ActionRegistry:
    """Actions routeur connues du worker (une par module qui en fournit)."""
    return ActionRegistry(voucher_actions.router_actions(vault))


def operation_runner(db: Database, gateways: GatewayFactory, vault: SecretVault) -> OperationRunner:
    return OperationRunner(
        db,
        gateways,
        vault,
        router_registry(vault),
        lease_owner=f"{socket.gethostname()}:{os.getpid()}",
    )


async def run_router_operation(deps: Deps, event: Event) -> None:
    if event.organization_id is None:
        return
    runner = operation_runner(deps.db, deps.gateways, deps.vault)
    await runner.run(event.organization_id, event.aggregate_id)


async def router_operation_finished(deps: Deps, event: Event) -> None:
    """Suite de la saga du module qui a demandé l'opération."""
    if event.organization_id is None:
        return
    payload = event.payload
    if payload.get("action") != voucher_actions.PushVouchers.name:
        return
    result = payload.get("result") or {}
    async with deps.db.tenant(event.organization_id) as session:
        await vouchers.on_push_finished(
            session,
            _system(event, "vouchers.push_finished"),
            batch_id=uuid.UUID(payload["params"]["batch_id"]),
            succeeded=payload.get("status") == "succeeded",
            error_code=payload.get("error_code"),
            profile_ros_id=result.get("profile_ros_id"),
        )
