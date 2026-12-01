"""Actions routeur des tickets (exécutées par le worker, voir network.operations).

* ``hotspot.users.push`` : installe le profil du forfait puis les comptes d'un lot (par paquets
  de 200), et vérifie en relisant le routeur. En cas d'échec définitif, retire ce qui a été
  créé (compensation). Identifiant = mot de passe = code du ticket.
* ``hotspot.users.disable`` : désactive des tickets (vente annulée).

Les codes ne sont déchiffrés qu'en mémoire, pour l'appel au routeur.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, ClassVar

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.infra.db import JsonDict
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.gateway import RouterGateway
from mikrozone.mikrotik.types import (
    MAX_USERS_PER_CALL,
    RosUserProfileSpec,
    RosUserSpec,
    RouterError,
    RouterTarget,
)
from mikrozone.modules.hotspot import service as hotspot
from mikrozone.modules.network.models import Hotspot
from mikrozone.modules.vouchers import codes
from mikrozone.modules.vouchers.models import Voucher, VoucherBatch
from mikrozone.tenancy import ActorContext


def batch_tag(batch_id: uuid.UUID) -> str:
    """Commentaire posé sur les comptes RouterOS d'un lot (retrouver, retirer)."""
    return f"mz-lot-{batch_id.hex[:12]}"


@dataclass(frozen=True, slots=True)
class PushPlan:
    tag: str
    profile: RosUserProfileSpec
    users: list[RosUserSpec]


class PushVouchers:
    name: ClassVar[str] = "hotspot.users.push"
    version: ClassVar[int] = 1
    mutating: ClassVar[bool] = True

    def __init__(self, vault: SecretVault) -> None:
        self._vault = vault

    async def prepare(self, session: AsyncSession, ctx: ActorContext, params: JsonDict) -> PushPlan:
        batch_id = uuid.UUID(params["batch_id"])
        batch = (
            await session.execute(select(VoucherBatch).where(VoucherBatch.id == batch_id))
        ).scalar_one()
        offer = await hotspot.get_offer(session, ctx, batch.offer_id)
        _, profile = await hotspot.router_profile(session, ctx, batch.offer_id)
        server = (
            await session.execute(
                select(Hotspot.ros_server_name).where(Hotspot.id == batch.hotspot_id)
            )
        ).scalar_one()
        rows = (
            await session.execute(
                select(Voucher.id, Voucher.code_ciphertext)
                .where(Voucher.batch_id == batch.id, Voucher.status == "created")
                .order_by(Voucher.id)
            )
        ).all()
        tag = batch_tag(batch.id)
        users = []
        for voucher_id, sealed in rows:
            code = self._vault.open_sealed(
                ctx.organization_id, codes.CODE_DOMAIN, voucher_id, sealed
            ).decode()
            users.append(
                RosUserSpec(
                    name=code,
                    password=SecretStr(code),
                    profile=profile.name,
                    server=server,
                    limit_uptime_s=offer.uptime_limit_s,
                    limit_bytes_total=offer.data_limit_bytes,
                    comment=tag,
                )
            )
        return PushPlan(tag, profile, users)

    async def apply(self, gateway: RouterGateway, target: RouterTarget, prepared: Any) -> JsonDict:
        plan: PushPlan = prepared
        profile = await gateway.upsert_user_profile(target, plan.profile)
        for start in range(0, len(plan.users), MAX_USERS_PER_CALL):
            await gateway.upsert_users(target, plan.users[start : start + MAX_USERS_PER_CALL])
        # Vérification : chaque compte du lot est relu sur le routeur.
        present = {u.name for u in await gateway.list_users(target, comment_prefix=plan.tag)}
        missing = sum(1 for u in plan.users if u.name not in present)
        if missing:
            raise RouterError(f"{missing} compte(s) absent(s) après création")
        return {"pushed": len(plan.users), "profile_ros_id": profile.ros_id}

    async def compensate(self, gateway: RouterGateway, target: RouterTarget, prepared: Any) -> None:
        plan: PushPlan = prepared
        created = [u.name for u in await gateway.list_users(target, comment_prefix=plan.tag)]
        for start in range(0, len(created), MAX_USERS_PER_CALL):
            await gateway.remove_users(target, created[start : start + MAX_USERS_PER_CALL])


class DisableVouchers:
    name: ClassVar[str] = "hotspot.users.disable"
    version: ClassVar[int] = 1
    mutating: ClassVar[bool] = True

    def __init__(self, vault: SecretVault) -> None:
        self._vault = vault

    async def prepare(
        self, session: AsyncSession, ctx: ActorContext, params: JsonDict
    ) -> list[str]:
        ids = [uuid.UUID(v) for v in params["voucher_ids"]]
        rows = (
            await session.execute(
                select(Voucher.id, Voucher.code_ciphertext).where(Voucher.id.in_(ids))
            )
        ).all()
        return [
            self._vault.open_sealed(ctx.organization_id, codes.CODE_DOMAIN, v, sealed).decode()
            for v, sealed in rows
        ]

    async def apply(self, gateway: RouterGateway, target: RouterTarget, prepared: Any) -> JsonDict:
        names: list[str] = prepared
        present = {u.name for u in await gateway.list_users(target)}
        existing = [n for n in names if n in present]
        if existing:
            await gateway.set_users_disabled(target, existing, True)
        return {"disabled": len(existing)}

    async def compensate(self, gateway: RouterGateway, target: RouterTarget, prepared: Any) -> None:
        return None


def router_actions(vault: SecretVault) -> list[Any]:
    return [PushVouchers(vault), DisableVouchers(vault)]
