"""Ventes (lot 3) : au comptoir, déclarées par les revendeurs, annulations.

* **Comptoir** (propriétaire, gérant, vendeur) : un ticket du stock est attribué à la vente ;
  l'argent encaissé entre au grand livre (débit ``cash_clearing``, crédit ``sales_revenue``).
* **Revendeur** : le revendeur déclare un ticket vendu (son propre ticket, saisi par son code).
  Aucun mouvement d'argent pour l'organisation (le lot a été payé à l'achat) ; la vente
  déclenche la commission « à la vente » si une règle existe, ajoutée à son solde (Q3).
* **Une seule vente confirmée par ticket** (index unique en base).
* **Annulation** : écriture inverse, commission reprise, ticket révoqué et désactivé sur le
  routeur.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ConflictError, NotFoundError
from mikrozone.infra.outbox import add_event
from mikrozone.infra.secrets import SecretVault
from mikrozone.modules.audit import service as audit
from mikrozone.modules.hotspot import service as hotspot
from mikrozone.modules.ledger import service as ledger
from mikrozone.modules.ledger.service import AccountKind, Posting, TxType, transfer
from mikrozone.modules.organizations.confirmations import (
    consume_confirmation,
    request_confirmation,
)
from mikrozone.modules.organizations.models import ActionConfirmation
from mikrozone.modules.resellers import commissions, prices
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.sales.models import Sale
from mikrozone.modules.vouchers import service as vouchers
from mikrozone.modules.vouchers.models import Voucher
from mikrozone.tenancy import ActorContext, Permission

COUNTER_ACTION = "sales.counter"
DECLARE_ACTION = "sales.reseller_declare"
CANCEL_ACTION = "sales.cancel"
CONFIRMATION_TTL = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class CounterSale:
    sale: Sale
    code: str  # à remettre au client ; affiché une fois au vendeur


@dataclass(frozen=True, slots=True)
class DeclaredSale:
    sale: Sale
    commission_minor: int


@dataclass(frozen=True, slots=True)
class SalesSummary:
    count: int
    amount_minor: int
    commission_minor: int


def _now() -> datetime:
    return datetime.now(UTC)


# ----------------------------------------------------------------------- comptoir


async def preview_counter_sale(
    session: AsyncSession, ctx: ActorContext, *, offer_id: uuid.UUID
) -> tuple[ActionConfirmation, hotspot.OfferView]:
    offer = await hotspot.get_offer(session, ctx, offer_id)
    ctx.require(Permission.SALES_RECORD_COUNTER, hotspot_id=offer.hotspot_id)
    if offer.status != "active":
        raise NotFoundError("Forfait introuvable")
    available = next(
        (s.available for s in await vouchers.stock(session, ctx) if s.offer_id == offer.id), 0
    )
    if available == 0:
        raise ConflictError("Plus de ticket en stock pour ce forfait : générez un lot")
    payload = {"offer_id": str(offer.id), "amount_minor": offer.price_minor}
    confirmation = await request_confirmation(
        session, ctx, COUNTER_ACTION, payload, ttl=CONFIRMATION_TTL
    )
    return confirmation, offer


async def sell_counter(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    offer_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    vault: SecretVault,
) -> CounterSale:
    """Encaissement en espèces confirmé : la vente, l'écriture et le ticket, ensemble."""
    offer = await hotspot.get_offer(session, ctx, offer_id)
    ctx.require(Permission.SALES_RECORD_COUNTER, hotspot_id=offer.hotspot_id)
    payload = {"offer_id": str(offer.id), "amount_minor": offer.price_minor}
    await consume_confirmation(session, ctx, confirmation_id, COUNTER_ACTION, payload)
    voucher = await vouchers.take_stock_voucher(session, ctx, offer.id)
    now = _now()
    sale = Sale(
        organization_id=ctx.organization_id,
        hotspot_id=voucher.hotspot_id,
        voucher_id=voucher.id,
        offer_id=offer.id,
        channel="counter",
        seller_member_id=ctx.member_id,
        amount_minor=voucher.price_minor,
        currency=offer.currency,
        sold_at=now,
        idempotency_key=f"sale:{confirmation_id}",
    )
    session.add(sale)
    await session.flush()
    if sale.amount_minor > 0:
        cash = await ledger.account(session, ctx, AccountKind.CASH_CLEARING)
        revenue = await ledger.account(session, ctx, AccountKind.SALES_REVENUE)
        posted = await ledger.post(
            session,
            ctx,
            Posting(
                type=TxType.SALE,
                lines=transfer(cash.id, revenue.id, sale.amount_minor),
                idempotency_key=f"sale:{sale.id}",
                reference=("sale", sale.id),
                memo="Vente au comptoir",
            ),
        )
        sale.ledger_transaction_id = posted.transaction.id
    await vouchers.mark_sold(session, ctx, voucher, sale_id=sale.id, at=now)
    audit.record(session, ctx, "sale.counter", "sale", sale.id, amount_minor=sale.amount_minor)
    add_event(
        session,
        ctx.organization_id,
        "sale.confirmed",
        ("sale", sale.id),
        {"channel": "counter", "amount_minor": sale.amount_minor},
    )
    return CounterSale(sale, vouchers.reveal(ctx, voucher, vault=vault))


# ----------------------------------------------------------------------- revendeur


async def _declarable(
    session: AsyncSession, ctx: ActorContext, voucher: Voucher
) -> tuple[dict[str, Any], int]:
    """Contrôles d'une vente déclarée ; renvoie le contenu à confirmer (sans le code)."""
    ctx.require(Permission.VOUCHERS_READ_OWN)
    reseller = await resellers.reseller_for_member(session, ctx)
    if reseller is None:
        raise NotFoundError("Aucun compte revendeur pour ce membre")
    if voucher.reseller_id != reseller.id:
        raise NotFoundError("Ticket introuvable")  # le ticket d'un autre n'existe pas pour lui
    if voucher.status != "assigned":
        raise ConflictError("Ce ticket est déjà déclaré vendu ou n'est plus utilisable")
    price = await prices.price_for(session, ctx, voucher.offer_id, reseller.id)
    amount = price.retail_minor if price else voucher.price_minor
    return {"voucher_id": str(voucher.id), "amount_minor": amount}, amount


async def preview_declared_sale(
    session: AsyncSession, ctx: ActorContext, *, code: str, vault: SecretVault
) -> tuple[ActionConfirmation, hotspot.OfferView, int]:
    """Le revendeur saisit le code vendu. Le code n'est pas conservé dans la confirmation."""
    voucher = await vouchers.find_by_code(session, ctx, code, vault=vault)
    payload, amount = await _declarable(session, ctx, voucher)
    offer = await hotspot.get_offer(session, ctx, voucher.offer_id)
    confirmation = await request_confirmation(
        session, ctx, DECLARE_ACTION, payload, ttl=CONFIRMATION_TTL
    )
    return confirmation, offer, amount


async def declare_reseller_sale(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    voucher_id: uuid.UUID,
    confirmation_id: uuid.UUID,
) -> DeclaredSale:
    voucher = await vouchers.lock_voucher(session, ctx, voucher_id)
    payload, amount = await _declarable(session, ctx, voucher)
    await consume_confirmation(session, ctx, confirmation_id, DECLARE_ACTION, payload)
    now = _now()
    sale = Sale(
        organization_id=ctx.organization_id,
        hotspot_id=voucher.hotspot_id,
        voucher_id=voucher.id,
        offer_id=voucher.offer_id,
        channel="reseller",
        reseller_id=voucher.reseller_id,
        amount_minor=amount,
        currency="XOF",
        sold_at=now,
        declared_by=ctx.member_id,
        idempotency_key=f"sale:{confirmation_id}",
    )
    try:
        async with session.begin_nested():
            session.add(sale)
    except IntegrityError as exc:  # vente simultanée du même ticket
        raise ConflictError("Ce ticket est déjà déclaré vendu") from exc
    await vouchers.mark_sold(session, ctx, voucher, sale_id=sale.id, at=now)
    reseller_id = voucher.reseller_id
    if reseller_id is None:  # garanti par _declarable
        raise ConflictError("Ticket sans revendeur")
    accrual = await commissions.accrue(
        session,
        ctx,
        voucher_id=voucher.id,
        reseller_id=reseller_id,
        offer_id=voucher.offer_id,
        hotspot_id=voucher.hotspot_id,
        base_amount_minor=amount,
        trigger=commissions.Trigger.SALE_CONFIRMED,
        sale_id=sale.id,
        at=now,
    )
    audit.record(session, ctx, "sale.reseller_declare", "sale", sale.id, amount_minor=amount)
    add_event(
        session,
        ctx.organization_id,
        "sale.confirmed",
        ("sale", sale.id),
        {"channel": "reseller", "amount_minor": amount},
    )
    return DeclaredSale(sale, accrual.amount_minor if accrual else 0)


# ------------------------------------------------------------------- annulation


async def _sale(session: AsyncSession, sale_id: uuid.UUID) -> Sale:
    sale = (
        await session.execute(select(Sale).where(Sale.id == sale_id).with_for_update())
    ).scalar_one_or_none()
    if sale is None:
        raise NotFoundError("Vente introuvable")
    return sale


async def preview_cancel(
    session: AsyncSession, ctx: ActorContext, sale_id: uuid.UUID, *, reason: str
) -> ActionConfirmation:
    ctx.require(Permission.VOUCHERS_REVOKE)
    sale = await _sale(ctx.bind(session), sale_id)
    if sale.status != "confirmed":
        raise ConflictError("Vente déjà annulée")
    return await request_confirmation(
        session,
        ctx,
        CANCEL_ACTION,
        {"sale_id": str(sale.id), "reason": reason.strip()},
        ttl=CONFIRMATION_TTL,
    )


async def cancel_sale(
    session: AsyncSession,
    ctx: ActorContext,
    sale_id: uuid.UUID,
    *,
    reason: str,
    confirmation_id: uuid.UUID,
) -> Sale:
    ctx.require(Permission.VOUCHERS_REVOKE)
    reason = reason.strip()
    if not reason:
        raise ValueError("Motif obligatoire")
    await consume_confirmation(
        session, ctx, confirmation_id, CANCEL_ACTION, {"sale_id": str(sale_id), "reason": reason}
    )
    sale = await _sale(ctx.bind(session), sale_id)
    if sale.status != "confirmed":
        raise ConflictError("Vente déjà annulée")
    if sale.ledger_transaction_id is not None:
        await ledger.reverse(
            session,
            ctx,
            sale.ledger_transaction_id,
            reason=f"Vente annulée : {reason}",
            idempotency_key=f"sale:{sale.id}:cancel",
        )
    await commissions.reverse_for_voucher(session, ctx, sale.voucher_id, reason=reason)
    await vouchers.revoke_sold(session, ctx, sale.voucher_id, reason=f"sale_cancelled: {reason}")
    sale.status, sale.cancelled_at, sale.cancel_reason = "cancelled", _now(), reason
    audit.record(session, ctx, "sale.cancel", "sale", sale.id, reason=reason)
    add_event(session, ctx.organization_id, "sale.cancelled", ("sale", sale.id), {"reason": reason})
    return sale


# ----------------------------------------------------------------------- rapports


async def reseller_summary(
    session: AsyncSession, ctx: ActorContext, *, since: datetime | None = None
) -> SalesSummary:
    """Ventes déclarées par le revendeur connecté (et commissions acquises)."""
    ctx.require(Permission.VOUCHERS_READ_OWN)
    reseller = await resellers.reseller_for_member(session, ctx)
    if reseller is None:
        raise NotFoundError("Aucun compte revendeur pour ce membre")
    from mikrozone.modules.resellers.models import CommissionAccrual  # noqa: PLC0415

    stmt = select(func.count(), func.coalesce(func.sum(Sale.amount_minor), 0)).where(
        Sale.reseller_id == reseller.id, Sale.status == "confirmed"
    )
    commission_stmt = select(func.coalesce(func.sum(CommissionAccrual.amount_minor), 0)).where(
        CommissionAccrual.beneficiary_id == reseller.id, CommissionAccrual.status == "accrued"
    )
    if since is not None:
        stmt = stmt.where(Sale.sold_at >= since)
        commission_stmt = commission_stmt.where(CommissionAccrual.created_at >= since)
    count, amount = (await ctx.bind(session).execute(stmt)).one()
    commission = (await session.execute(commission_stmt)).scalar_one()
    return SalesSummary(count, amount, commission)


async def organization_summary(
    session: AsyncSession, ctx: ActorContext, *, since: datetime
) -> dict[str, SalesSummary]:
    """Ventes confirmées depuis une date, par canal (comptoir, revendeurs)."""
    ctx.require(Permission.REPORTS_ORG)
    rows = (
        await ctx.bind(session).execute(
            select(Sale.channel, func.count(), func.coalesce(func.sum(Sale.amount_minor), 0))
            .where(Sale.status == "confirmed", Sale.sold_at >= since)
            .group_by(Sale.channel)
        )
    ).all()
    return {channel: SalesSummary(count, amount, 0) for channel, count, amount in rows}
