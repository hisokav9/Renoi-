"""Forfaits et profils RouterOS (lot 3).

Créer un forfait crée aussi son profil RouterOS (débit, appareils simultanés) en base ; le profil
est installé sur le routeur avec le premier lot de tickets (action « hotspot.users.push »).

Durées : ``uptime_limit_s`` = temps de connexion cumulé, appliqué par le routeur lui-même
(``limit-uptime``) ; ``validity_s`` = durée calendaire après la première connexion, appliquée
par MikroZone à partir de la lecture des sessions (lot 4) ; ``data_limit_bytes`` = volume.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ConflictError, NotFoundError
from mikrozone.core.ids import uuid7
from mikrozone.infra.outbox import add_event
from mikrozone.mikrotik.types import RosUserProfileSpec, check_rate_limit
from mikrozone.modules.audit import service as audit
from mikrozone.modules.hotspot.models import HotspotUser, HotspotUserProfile, Offer
from mikrozone.modules.network import service as network
from mikrozone.modules.network.models import Hotspot
from mikrozone.tenancy import ActorContext, Permission

MAX_PRICE_MINOR = 10_000_000


@dataclass(frozen=True, slots=True)
class OfferView:
    id: uuid.UUID
    hotspot_id: uuid.UUID
    hotspot_name: str
    router_id: uuid.UUID
    code: str
    name: str
    price_minor: int
    currency: str
    uptime_limit_s: int | None
    validity_s: int | None
    data_limit_bytes: int | None
    rate_limit: str | None
    shared_users: int
    status: str


def _view(offer: Offer, hotspot: Hotspot, profile: HotspotUserProfile) -> OfferView:
    return OfferView(
        id=offer.id,
        hotspot_id=hotspot.id,
        hotspot_name=hotspot.name,
        router_id=hotspot.router_id,
        code=offer.code,
        name=offer.name,
        price_minor=offer.price_minor,
        currency=offer.currency,
        uptime_limit_s=offer.uptime_limit_s,
        validity_s=offer.validity_s,
        data_limit_bytes=offer.data_limit_bytes,
        rate_limit=profile.rate_limit,
        shared_users=profile.shared_users,
        status=offer.status,
    )


async def _next_code(session: AsyncSession, router_id: uuid.UUID) -> str:
    # Codes uniques par routeur (le profil RouterOS « MZ-<code> » l'est aussi).
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"offer-code:{router_id}"}
    )
    count = (
        await session.execute(
            select(func.count())
            .select_from(Offer)
            .join(Hotspot, Hotspot.id == Offer.hotspot_id)
            .where(Hotspot.router_id == router_id)
        )
    ).scalar_one()
    return f"F{count + 1:02d}"


async def create_offer(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    hotspot_id: uuid.UUID,
    name: str,
    price_minor: int,
    uptime_limit_s: int | None = None,
    validity_s: int | None = None,
    data_limit_bytes: int | None = None,
    rate_limit: str | None = None,
    shared_users: int = 1,
) -> OfferView:
    ctx.require(Permission.OFFERS_MANAGE, hotspot_id=hotspot_id)
    hotspot = await network.get_hotspot(session, ctx, hotspot_id)
    name = name.strip()
    if not 1 <= len(name) <= 40:
        raise ValueError("Nom du forfait : 1 à 40 caractères")
    if not 0 <= price_minor <= MAX_PRICE_MINOR:
        raise ValueError("Prix invalide")
    if uptime_limit_s is None and validity_s is None and data_limit_bytes is None:
        raise ValueError("Un forfait a une durée ou un volume")
    if not 1 <= shared_users <= 10:
        raise ValueError("Appareils simultanés : 1 à 10")
    code = await _next_code(session, hotspot.router_id)
    profile = HotspotUserProfile(
        organization_id=ctx.organization_id,
        router_id=hotspot.router_id,
        ros_name=f"MZ-{code}",
        rate_limit=check_rate_limit(rate_limit),
        shared_users=shared_users,
    )
    session.add(profile)
    await session.flush()
    offer = Offer(
        organization_id=ctx.organization_id,
        hotspot_id=hotspot.id,
        user_profile_id=profile.id,
        code=code,
        name=name,
        price_minor=price_minor,
        uptime_limit_s=uptime_limit_s,
        validity_s=validity_s,
        data_limit_bytes=data_limit_bytes,
    )
    session.add(offer)
    await session.flush()
    audit.record(
        session, ctx, "offer.create", "offer", offer.id, offer_code=code, price_minor=price_minor
    )
    add_event(session, ctx.organization_id, "offer.created", ("offer", offer.id), {})
    return _view(offer, hotspot, profile)


async def list_offers(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    hotspot_ids: Iterable[uuid.UUID] | None = None,
    include_archived: bool = False,
) -> list[OfferView]:
    """Forfaits de l'organisation (information publique : affichée aussi sur le portail)."""
    stmt = (
        select(Offer, Hotspot, HotspotUserProfile)
        .join(Hotspot, Hotspot.id == Offer.hotspot_id)
        .join(HotspotUserProfile, HotspotUserProfile.id == Offer.user_profile_id)
        .order_by(Hotspot.name, Offer.sort_order, Offer.price_minor, Offer.code)
    )
    if not include_archived:
        stmt = stmt.where(Offer.status == "active")
    if hotspot_ids is not None:
        stmt = stmt.where(Offer.hotspot_id.in_(list(hotspot_ids)))
    if ctx.hotspot_scope is not None:
        stmt = stmt.where(Offer.hotspot_id.in_(ctx.hotspot_scope))
    rows = (await ctx.bind(session).execute(stmt)).all()
    return [_view(o, h, p) for o, h, p in rows]


async def get_offer(session: AsyncSession, ctx: ActorContext, offer_id: uuid.UUID) -> OfferView:
    row = (
        await ctx.bind(session).execute(
            select(Offer, Hotspot, HotspotUserProfile)
            .join(Hotspot, Hotspot.id == Offer.hotspot_id)
            .join(HotspotUserProfile, HotspotUserProfile.id == Offer.user_profile_id)
            .where(Offer.id == offer_id)
        )
    ).one_or_none()
    if row is None or not ctx.may_access_hotspot(row[1].id):
        raise NotFoundError("Forfait introuvable")
    return _view(*row)


async def archive_offer(session: AsyncSession, ctx: ActorContext, offer_id: uuid.UUID) -> None:
    offer = await get_offer(session, ctx, offer_id)
    ctx.require(Permission.OFFERS_MANAGE, hotspot_id=offer.hotspot_id)
    if offer.status == "archived":
        raise ConflictError("Forfait déjà retiré")
    await session.execute(
        update(Offer).where(Offer.id == offer_id).values(status="archived", updated_at=func.now())
    )
    audit.record(session, ctx, "offer.archive", "offer", offer_id)


async def router_profile(
    session: AsyncSession, ctx: ActorContext, offer_id: uuid.UUID
) -> tuple[uuid.UUID, RosUserProfileSpec]:
    """Profil RouterOS à installer avant les comptes d'un forfait (opérations routeur)."""
    profile = (
        await ctx.bind(session).execute(
            select(HotspotUserProfile)
            .join(Offer, Offer.user_profile_id == HotspotUserProfile.id)
            .where(Offer.id == offer_id)
        )
    ).scalar_one_or_none()
    if profile is None:
        raise NotFoundError("Forfait introuvable")
    return profile.id, RosUserProfileSpec(
        name=profile.ros_name,
        rate_limit=profile.rate_limit,
        shared_users=profile.shared_users,
        session_timeout_s=profile.session_timeout_s,
        idle_timeout_s=profile.idle_timeout_s,
        keepalive_timeout_s=profile.keepalive_timeout_s,
        address_pool=profile.address_pool,
    )


async def mark_profile_synced(
    session: AsyncSession, ctx: ActorContext, profile_id: uuid.UUID, *, ros_id: str | None
) -> None:
    await ctx.bind(session).execute(
        update(HotspotUserProfile)
        .where(HotspotUserProfile.id == profile_id)
        .values(sync_status="synced", synced_at=datetime.now(UTC), ros_id=ros_id)
    )


@dataclass(frozen=True, slots=True)
class VoucherAccount:
    """Compte Hotspot d'un ticket tel qu'installé sur le routeur."""

    voucher_id: uuid.UUID
    router_id: uuid.UUID
    hotspot_id: uuid.UUID
    username_hmac: bytes
    user_profile_id: uuid.UUID
    limit_uptime_s: int | None
    limit_bytes_total: int | None
    ros_id: str | None


async def record_voucher_accounts(
    session: AsyncSession, ctx: ActorContext, accounts: Iterable[VoucherAccount]
) -> None:
    """Enregistre les comptes créés sur le routeur (rejouable : sans effet la seconde fois)."""
    rows = [
        {
            "id": uuid7(),
            "organization_id": ctx.organization_id,
            "router_id": a.router_id,
            "hotspot_id": a.hotspot_id,
            "username_hmac": a.username_hmac,
            "voucher_id": a.voucher_id,
            "user_profile_id": a.user_profile_id,
            "ros_id": a.ros_id,
            "limit_uptime_s": a.limit_uptime_s,
            "limit_bytes_total": a.limit_bytes_total,
            "sync_status": "synced",
            "synced_at": datetime.now(UTC),
        }
        for a in accounts
    ]
    if rows:
        await ctx.bind(session).execute(
            insert(HotspotUser).values(rows).on_conflict_do_nothing(index_elements=["voucher_id"])
        )


async def set_voucher_accounts_disabled(
    session: AsyncSession, ctx: ActorContext, voucher_ids: Iterable[uuid.UUID], *, disabled: bool
) -> None:
    await ctx.bind(session).execute(
        update(HotspotUser)
        .where(HotspotUser.voucher_id.in_(list(voucher_ids)))
        .values(disabled=disabled, updated_at=func.now())
    )
