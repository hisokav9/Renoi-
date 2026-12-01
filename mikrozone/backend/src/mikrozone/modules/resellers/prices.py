"""Prix revendeur d'un forfait : prix de gros (achat du lot) et prix de vente conseillé.

Une grille générale (tous les revendeurs) et, au besoin, une grille propre à un revendeur, qui
l'emporte. Les prix sont datés : changer un prix ferme l'ancienne période et en ouvre une
nouvelle (historique conservé, chevauchement refusé par la base).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.modules.audit import service as audit
from mikrozone.modules.resellers.models import ResellerPrice
from mikrozone.tenancy import ActorContext, Permission


@dataclass(frozen=True, slots=True)
class PriceView:
    offer_id: uuid.UUID
    reseller_id: uuid.UUID | None  # None : grille générale
    wholesale_minor: int
    retail_minor: int


def _view(price: ResellerPrice) -> PriceView:
    return PriceView(
        price.offer_id, price.reseller_id, price.wholesale_price_minor, price.retail_price_minor
    )


async def set_price(
    session: AsyncSession,
    ctx: ActorContext,
    offer_id: uuid.UUID,
    *,
    wholesale_minor: int,
    retail_minor: int,
    reseller_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> PriceView:
    ctx.require(Permission.OFFERS_MANAGE)
    if wholesale_minor < 0 or retail_minor < wholesale_minor:
        raise ValueError("Le prix de vente conseillé doit être au moins égal au prix de gros")
    now = now or datetime.now(UTC)
    scope = (
        ResellerPrice.reseller_id.is_(None)
        if reseller_id is None
        else ResellerPrice.reseller_id == reseller_id
    )
    # Ferme la période en cours (même forfait, même portée) avant d'ouvrir la nouvelle.
    await ctx.bind(session).execute(
        update(ResellerPrice)
        .where(ResellerPrice.offer_id == offer_id, scope, ResellerPrice.valid_during.contains(now))
        .values(valid_during=func.tstzrange(func.lower(ResellerPrice.valid_during), now, "[)"))
    )
    price = ResellerPrice(
        organization_id=ctx.organization_id,
        offer_id=offer_id,
        reseller_id=reseller_id,
        wholesale_price_minor=wholesale_minor,
        retail_price_minor=retail_minor,
        valid_during=Range(now, None, bounds="[)"),
        created_by=ctx.member_id,
    )
    session.add(price)
    await session.flush()
    audit.record(
        session,
        ctx,
        "reseller_price.set",
        "offer",
        offer_id,
        reseller_id=str(reseller_id) if reseller_id else None,
        wholesale_minor=wholesale_minor,
        retail_minor=retail_minor,
    )
    return _view(price)


async def price_for(
    session: AsyncSession,
    ctx: ActorContext,
    offer_id: uuid.UUID,
    reseller_id: uuid.UUID | None,
    *,
    at: datetime | None = None,
) -> PriceView | None:
    """Grille applicable : celle du revendeur, sinon la grille générale, sinon aucune."""
    at = at or datetime.now(UTC)
    stmt = select(ResellerPrice).where(
        ResellerPrice.offer_id == offer_id, ResellerPrice.valid_during.contains(at)
    )
    if reseller_id is None:
        stmt = stmt.where(ResellerPrice.reseller_id.is_(None))
    else:
        stmt = stmt.where(
            (ResellerPrice.reseller_id == reseller_id) | ResellerPrice.reseller_id.is_(None)
        ).order_by(ResellerPrice.reseller_id.is_(None))  # la grille propre d'abord
    price = (await ctx.bind(session).execute(stmt.limit(1))).scalar_one_or_none()
    return _view(price) if price else None
