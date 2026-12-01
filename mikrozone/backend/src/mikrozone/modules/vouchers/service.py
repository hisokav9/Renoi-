"""Tickets (lot 3) : lots de stock, achat de lots par les revendeurs (saga), codes, journal.

Règles appliquées :

* un ticket généré **n'est pas une vente** (les ventes sont dans ``sales``) ;
* **aucun accès Internet avant paiement** : les comptes ne sont installés sur le routeur
  qu'une fois le lot payé (stock du propriétaire) ou le montant **bloqué** (lot revendeur) ;
* achat d'un lot (docs/v2/02-architecture.md §9.2) : récapitulatif → confirmation → montant
  bloqué + tickets créés + opération routeur, dans **une** transaction ; puis, selon le
  résultat de l'opération : débit définitif et attribution, ou tickets révoqués et montant rendu.
  Chaque étape est rejouable sans doublon (clés d'idempotence, états vérifiés) ;
* codes : empreinte HMAC (recherche) + chiffré lié à la ligne ; jamais en clair en base ni dans
  les journaux. Toute lecture de codes est tracée (audit).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import (
    ConflictError,
    ForbiddenError,
    InsufficientFundsError,
    NotFoundError,
)
from mikrozone.core.ids import uuid7
from mikrozone.infra.outbox import add_event
from mikrozone.infra.secrets import SecretVault
from mikrozone.modules.audit import service as audit
from mikrozone.modules.hotspot import service as hotspot
from mikrozone.modules.hotspot.service import OfferView
from mikrozone.modules.network import operations
from mikrozone.modules.organizations.confirmations import (
    consume_confirmation,
    request_confirmation,
)
from mikrozone.modules.organizations.models import ActionConfirmation
from mikrozone.modules.resellers import commissions, prices
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.resellers.models import Reseller
from mikrozone.modules.vouchers import codes
from mikrozone.modules.vouchers.models import (
    Voucher,
    VoucherAssignment,
    VoucherBatch,
    VoucherEvent,
    VoucherPrintJob,
)
from mikrozone.tenancy import ActorContext, Permission

BUY_LOT_ACTION = "vouchers.buy_lot"
STOCK_ACTION = "vouchers.generate_stock"
CONFIRMATION_TTL = timedelta(minutes=5)
MAX_STOCK_QUANTITY = 500
PUSH_ACTION_NAME = "hotspot.users.push"  # voir vouchers.actions
CURRENCY = "XOF"


# ------------------------------------------------------------------------------ vues


@dataclass(frozen=True, slots=True)
class LotOffer:
    offer: OfferView
    wholesale_minor: int
    retail_minor: int


@dataclass(frozen=True, slots=True)
class LotQuote:
    reseller_id: uuid.UUID
    offer: OfferView
    quantity: int
    unit_price_minor: int
    total_minor: int
    retail_minor: int
    spendable_minor: int

    def payload(self) -> dict[str, Any]:
        return {
            "offer_id": str(self.offer.id),
            "quantity": self.quantity,
            "unit_price_minor": self.unit_price_minor,
            "total_minor": self.total_minor,
        }


@dataclass(frozen=True, slots=True)
class BatchView:
    id: uuid.UUID
    purpose: str
    status: str
    offer_name: str
    hotspot_name: str
    quantity: int
    unit_price_minor: int
    total_minor: int
    reseller_id: uuid.UUID | None
    created_by: uuid.UUID
    created_at: datetime
    available: int
    sold: int
    failure_reason: str | None


@dataclass(frozen=True, slots=True)
class PrintableCode:
    code: str
    offer_name: str
    price_minor: int


@dataclass(frozen=True, slots=True)
class PrintableBatch:
    batch: BatchView
    codes: list[PrintableCode]
    uptime_limit_s: int | None
    validity_s: int | None
    data_limit_bytes: int | None


# ---------------------------------------------------------------------------- outils


def _actor_type(ctx: ActorContext) -> str:
    return "member" if ctx.member_id else "system"


def _now() -> datetime:
    return datetime.now(UTC)


async def _self_reseller(session: AsyncSession, ctx: ActorContext) -> Reseller:
    reseller = await resellers.reseller_for_member(session, ctx)
    if reseller is None:
        raise NotFoundError("Aucun compte revendeur pour ce membre")
    return reseller


async def _reseller_zones(
    session: AsyncSession, ctx: ActorContext, reseller: Reseller
) -> list[uuid.UUID] | None:
    """Zones où le revendeur peut acheter. Aucune zone attribuée = toutes les zones."""
    zones = await resellers.hotspots(session, ctx, reseller.id)
    return zones or None


async def _batch(session: AsyncSession, batch_id: uuid.UUID, *, lock: bool = False) -> VoucherBatch:
    stmt = select(VoucherBatch).where(VoucherBatch.id == batch_id)
    if lock:
        stmt = stmt.with_for_update()
    batch = (await session.execute(stmt)).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Lot introuvable")
    return batch


async def _batch_view(session: AsyncSession, ctx: ActorContext, batch: VoucherBatch) -> BatchView:
    offer = await hotspot.get_offer(session, ctx, batch.offer_id)
    counts = (
        await session.execute(
            select(
                func.count().filter(Voucher.status.in_(("created", "assigned"))),
                func.count().filter(Voucher.status.in_(("sold", "activated"))),
            ).where(Voucher.batch_id == batch.id)
        )
    ).one()
    available = counts[0] if batch.status in ("assigned", "completed") else 0
    return BatchView(
        id=batch.id,
        purpose=batch.purpose,
        status=batch.status,
        offer_name=offer.name,
        hotspot_name=offer.hotspot_name,
        quantity=batch.quantity,
        unit_price_minor=batch.unit_price_minor,
        total_minor=batch.total_amount_minor,
        reseller_id=batch.reseller_id,
        created_by=batch.created_by,
        created_at=batch.created_at,
        available=available,
        sold=counts[1],
        failure_reason=batch.failure_reason,
    )


def _events(
    ctx: ActorContext,
    voucher_ids: Sequence[uuid.UUID],
    from_status: str | None,
    to_status: str,
    *,
    reference: tuple[str, uuid.UUID] | None = None,
    **data: Any,
) -> list[dict[str, Any]]:
    return [
        {
            "organization_id": ctx.organization_id,
            "voucher_id": v,
            "from_status": from_status,
            "to_status": to_status,
            "actor_type": _actor_type(ctx),
            "actor_member_id": ctx.member_id,
            "reference_type": reference[0] if reference else None,
            "reference_id": reference[1] if reference else None,
            "data": data,
        }
        for v in voucher_ids
    ]


async def _journal(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
    if rows:
        await session.execute(insert(VoucherEvent), rows)


# -------------------------------------------------------------------- génération


async def _generate(
    session: AsyncSession,
    ctx: ActorContext,
    batch: VoucherBatch,
    offer: OfferView,
    vault: SecretVault,
) -> list[uuid.UUID]:
    """Crée les tickets du lot (état « created ») avec des codes uniques sur le routeur."""
    chosen: dict[bytes, str] = {}
    while len(chosen) < batch.quantity:
        candidates: dict[bytes, str] = {}
        while len(chosen) + len(candidates) < batch.quantity:
            code = codes.generate()
            fingerprint = vault.fingerprint(ctx.organization_id, codes.CODE_DOMAIN, code)
            if fingerprint not in chosen:
                candidates[fingerprint] = code
        taken = set(
            (
                await session.execute(
                    select(Voucher.code_hmac).where(
                        Voucher.router_id == offer.router_id,
                        Voucher.code_hmac.in_(list(candidates)),
                    )
                )
            ).scalars()
        )
        chosen.update({h: c for h, c in candidates.items() if h not in taken})
    rows: list[dict[str, Any]] = []
    for fingerprint, code in chosen.items():
        voucher_id = uuid7()
        rows.append(
            {
                "id": voucher_id,
                "organization_id": ctx.organization_id,
                "hotspot_id": offer.hotspot_id,
                "router_id": offer.router_id,
                "batch_id": batch.id,
                "offer_id": offer.id,
                "code_hmac": fingerprint,
                "code_ciphertext": vault.seal(
                    ctx.organization_id, codes.CODE_DOMAIN, voucher_id, code.encode()
                ),
                "code_hint": codes.hint(code),
                "price_minor": offer.price_minor,
            }
        )
    await session.execute(insert(Voucher), rows)
    ids: list[uuid.UUID] = [r["id"] for r in rows]
    await _journal(
        session, _events(ctx, ids, None, "created", reference=("voucher_batch", batch.id))
    )
    return ids


async def _start_batch(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    offer: OfferView,
    purpose: str,
    quantity: int,
    unit_price_minor: int,
    idempotency_key: str,
    reseller_id: uuid.UUID | None,
    vault: SecretVault,
) -> VoucherBatch:
    if ctx.member_id is None:
        raise ForbiddenError("Lot créé par un membre uniquement")
    batch_id, total = uuid7(), quantity * unit_price_minor
    reserve_tx_id = None
    if reseller_id is not None and total > 0:
        # Le montant est bloqué AVANT d'écrire le lot : « reserve » verrouille le revendeur
        # (FOR UPDATE) en premier. Insérer d'abord le lot poserait un verrou partagé sur ce
        # revendeur (clé étrangère) et deux achats simultanés s'interbloqueraient.
        reserved = await resellers.reserve(
            session, ctx, reseller_id, amount_minor=total, reference=("voucher_batch", batch_id)
        )
        reserve_tx_id = reserved.transaction.id
    batch = VoucherBatch(
        id=batch_id,
        organization_id=ctx.organization_id,
        hotspot_id=offer.hotspot_id,
        offer_id=offer.id,
        reseller_id=reseller_id,
        purpose=purpose,
        quantity=quantity,
        unit_price_minor=unit_price_minor,
        total_amount_minor=total,
        currency=CURRENCY,
        status="reserved" if reserve_tx_id else "draft",
        code_policy={
            "alphabet": codes.ALPHABET,
            "length": codes.LENGTH,
            "username_equals_password": True,
        },
        reserve_tx_id=reserve_tx_id,
        idempotency_key=idempotency_key,
        created_by=ctx.member_id,
    )
    session.add(batch)
    await session.flush()
    await _generate(session, ctx, batch, offer, vault)
    from mikrozone.modules.vouchers.actions import PushVouchers  # noqa: PLC0415 - cycle évité

    await operations.submit(
        session,
        ctx,
        offer.router_id,
        PushVouchers,
        {"batch_id": str(batch.id)},
        idempotency_key=f"push:{batch.id}",
    )
    batch.status = "generating"
    audit.record(
        session,
        ctx,
        "voucher_batch.create",
        "voucher_batch",
        batch.id,
        purpose=purpose,
        quantity=quantity,
        total_minor=batch.total_amount_minor,
    )
    return batch


# ------------------------------------------------------------- achat d'un lot


async def lot_catalogue(session: AsyncSession, ctx: ActorContext) -> list[LotOffer]:
    """Forfaits que le revendeur connecté peut acheter, avec ses prix (commande /packages)."""
    ctx.require(Permission.RESELLERS_BUY_LOT)
    reseller = await _self_reseller(session, ctx)
    offers = await hotspot.list_offers(
        session, ctx, hotspot_ids=await _reseller_zones(session, ctx, reseller)
    )
    out = []
    for offer in offers:
        price = await prices.price_for(session, ctx, offer.id, reseller.id)
        if price is not None:
            out.append(LotOffer(offer, price.wholesale_minor, price.retail_minor))
    return out


async def quote_lot(
    session: AsyncSession, ctx: ActorContext, *, offer_id: uuid.UUID, quantity: int
) -> LotQuote:
    ctx.require(Permission.RESELLERS_BUY_LOT)
    reseller = await _self_reseller(session, ctx)
    if reseller.status != "active":
        raise ForbiddenError(f"Compte revendeur « {reseller.status} » : achat impossible")
    if not 1 <= quantity <= reseller.max_lot_quantity:
        raise ForbiddenError(
            f"Entre 1 et {reseller.max_lot_quantity} tickets par lot",
            extra={"max_lot_quantity": reseller.max_lot_quantity},
        )
    offer = await hotspot.get_offer(session, ctx, offer_id)
    zones = await _reseller_zones(session, ctx, reseller)
    if offer.status != "active" or (zones is not None and offer.hotspot_id not in zones):
        raise NotFoundError("Forfait introuvable")
    price = await prices.price_for(session, ctx, offer.id, reseller.id)
    if price is None:
        raise ConflictError("Pas encore de prix revendeur pour ce forfait : voyez le gestionnaire")
    wallet = await resellers.wallet(session, ctx, reseller.id)
    return LotQuote(
        reseller_id=reseller.id,
        offer=offer,
        quantity=quantity,
        unit_price_minor=price.wholesale_minor,
        total_minor=quantity * price.wholesale_minor,
        retail_minor=price.retail_minor,
        spendable_minor=wallet.spendable_minor,
    )


async def preview_buy_lot(
    session: AsyncSession, ctx: ActorContext, *, offer_id: uuid.UUID, quantity: int
) -> tuple[ActionConfirmation, LotQuote]:
    quote = await quote_lot(session, ctx, offer_id=offer_id, quantity=quantity)
    if quote.total_minor > quote.spendable_minor:
        raise InsufficientFundsError(
            extra={"needed_minor": quote.total_minor, "spendable_minor": quote.spendable_minor}
        )
    confirmation = await request_confirmation(
        session, ctx, BUY_LOT_ACTION, quote.payload(), ttl=CONFIRMATION_TTL
    )
    return confirmation, quote


async def buy_lot(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    offer_id: uuid.UUID,
    quantity: int,
    confirmation_id: uuid.UUID,
    vault: SecretVault,
) -> VoucherBatch:
    """Le revendeur confirme : montant bloqué, tickets créés, installation demandée au routeur.

    Le récapitulatif est recalculé et doit être identique à celui confirmé (prix inchangé)."""
    quote = await quote_lot(session, ctx, offer_id=offer_id, quantity=quantity)
    await consume_confirmation(session, ctx, confirmation_id, BUY_LOT_ACTION, quote.payload())
    batch = await _start_batch(
        session,
        ctx,
        offer=quote.offer,
        purpose="reseller_lot",
        quantity=quantity,
        unit_price_minor=quote.unit_price_minor,
        idempotency_key=f"lot:{confirmation_id}",
        reseller_id=quote.reseller_id,
        vault=vault,
    )
    add_event(
        session,
        ctx.organization_id,
        "voucher.batch.requested",
        ("voucher_batch", batch.id),
        {"reseller_id": str(quote.reseller_id), "quantity": quantity},
    )
    return batch


# ------------------------------------------------------------------ lot de stock


def _stock_payload(offer_id: uuid.UUID, quantity: int) -> dict[str, Any]:
    return {"offer_id": str(offer_id), "quantity": quantity}


async def preview_stock(
    session: AsyncSession, ctx: ActorContext, *, offer_id: uuid.UUID, quantity: int
) -> tuple[ActionConfirmation, OfferView]:
    offer = await hotspot.get_offer(session, ctx, offer_id)
    ctx.require(Permission.VOUCHERS_GENERATE, hotspot_id=offer.hotspot_id)
    if offer.status != "active":
        raise NotFoundError("Forfait introuvable")
    if not 1 <= quantity <= MAX_STOCK_QUANTITY:
        raise ValueError(f"Entre 1 et {MAX_STOCK_QUANTITY} tickets par lot")
    confirmation = await request_confirmation(
        session, ctx, STOCK_ACTION, _stock_payload(offer_id, quantity), ttl=CONFIRMATION_TTL
    )
    return confirmation, offer


async def generate_stock(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    offer_id: uuid.UUID,
    quantity: int,
    confirmation_id: uuid.UUID,
    vault: SecretVault,
) -> VoucherBatch:
    """Lot pour la vente au comptoir. Aucun argent ne bouge : chaque ticket sera une vente."""
    offer = await hotspot.get_offer(session, ctx, offer_id)
    ctx.require(Permission.VOUCHERS_GENERATE, hotspot_id=offer.hotspot_id)
    if offer.status != "active":
        raise NotFoundError("Forfait introuvable")
    await consume_confirmation(
        session, ctx, confirmation_id, STOCK_ACTION, _stock_payload(offer_id, quantity)
    )
    return await _start_batch(
        session,
        ctx,
        offer=offer,
        purpose="stock",
        quantity=quantity,
        unit_price_minor=offer.price_minor,
        idempotency_key=f"stock:{confirmation_id}",
        reseller_id=None,
        vault=vault,
    )


# ------------------------------------------------ suite de la saga (worker, système)


@dataclass(frozen=True, slots=True)
class PushOutcome:
    batch_id: uuid.UUID
    status: str
    changed: bool  # False : déjà traité (événement livré deux fois)


async def on_push_finished(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    batch_id: uuid.UUID,
    succeeded: bool,
    error_code: str | None = None,
    profile_ros_id: str | None = None,
) -> PushOutcome:
    """Termine la saga d'un lot après l'opération routeur (rejouable)."""
    batch = await _batch(ctx.bind(session), batch_id, lock=True)
    if batch.status != "generating":
        return PushOutcome(batch.id, batch.status, changed=False)
    now = _now()
    reference = ("voucher_batch", batch.id)
    ids = list(
        (
            await session.execute(
                select(Voucher.id).where(Voucher.batch_id == batch.id, Voucher.status == "created")
            )
        ).scalars()
    )
    if succeeded:
        await _on_synced(session, ctx, batch=batch, ids=ids, now=now, profile_ros_id=profile_ros_id)
        topic = "voucher.batch.ready"
    else:
        await session.execute(
            update(Voucher)
            .where(Voucher.id.in_(ids))
            .values(
                status="revoked",
                router_sync_status="failed",
                revoked_at=now,
                revoke_reason="router_sync_failed",
                version=Voucher.version + 1,
            )
        )
        await _journal(
            session,
            _events(
                ctx, ids, "created", "revoked", reference=reference, reason="router_sync_failed"
            ),
        )
        if batch.reserve_tx_id is not None and batch.reseller_id is not None:
            released = await resellers.release(session, ctx, batch.reseller_id, reference=reference)
            batch.release_tx_id = released.transaction.id
        batch.status, batch.router_sync_status = "failed", "failed"
        batch.failure_reason = error_code or "router_error"
        topic = "voucher.batch.failed"
    add_event(
        session,
        ctx.organization_id,
        topic,
        reference,
        {
            "purpose": batch.purpose,
            "reseller_id": str(batch.reseller_id) if batch.reseller_id else None,
            "created_by": str(batch.created_by),
            "quantity": batch.quantity,
            "total_minor": batch.total_amount_minor,
        },
    )
    audit.record(session, ctx, f"voucher_batch.{batch.status}", "voucher_batch", batch.id)
    return PushOutcome(batch.id, batch.status, changed=True)


async def _on_synced(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    batch: VoucherBatch,
    ids: list[uuid.UUID],
    now: datetime,
    profile_ros_id: str | None,
) -> None:
    offer = await hotspot.get_offer(session, ctx, batch.offer_id)
    profile_id, _ = await hotspot.router_profile(session, ctx, batch.offer_id)
    await hotspot.mark_profile_synced(session, ctx, profile_id, ros_id=profile_ros_id)
    rows = (
        await session.execute(select(Voucher.id, Voucher.code_hmac).where(Voucher.id.in_(ids)))
    ).all()
    await hotspot.record_voucher_accounts(
        session,
        ctx,
        [
            hotspot.VoucherAccount(
                voucher_id=voucher_id,
                router_id=offer.router_id,
                hotspot_id=offer.hotspot_id,
                username_hmac=fingerprint,
                user_profile_id=profile_id,
                limit_uptime_s=offer.uptime_limit_s,
                limit_bytes_total=offer.data_limit_bytes,
                ros_id=None,
            )
            for voucher_id, fingerprint in rows
        ],
    )
    batch.router_sync_status = "synced"
    reference = ("voucher_batch", batch.id)
    if batch.reseller_id is None:  # stock : prêt pour la vente au comptoir
        await session.execute(
            update(Voucher).where(Voucher.id.in_(ids)).values(router_sync_status="synced")
        )
        batch.status = "completed"
        return
    if batch.reserve_tx_id is not None:
        captured = await resellers.capture(session, ctx, batch.reseller_id, reference=reference)
        batch.capture_tx_id = captured.transaction.id
    await session.execute(
        update(Voucher)
        .where(Voucher.id.in_(ids))
        .values(
            status="assigned",
            router_sync_status="synced",
            reseller_id=batch.reseller_id,
            assigned_at=now,
            version=Voucher.version + 1,
        )
    )
    await session.execute(
        insert(VoucherAssignment),
        [
            {
                "id": uuid7(),
                "organization_id": ctx.organization_id,
                "voucher_id": v,
                "reseller_id": batch.reseller_id,
                "batch_id": batch.id,
                "assigned_by": batch.created_by,
                "assigned_at": now,
            }
            for v in ids
        ],
    )
    await _journal(session, _events(ctx, ids, "created", "assigned", reference=reference))
    batch.status = "assigned"


# ---------------------------------------------------------------- lectures, codes


def _may_read_batch(ctx: ActorContext, batch: VoucherBatch, reseller: Reseller | None) -> bool:
    if ctx.actor_type == "system" or ctx.has(Permission.VOUCHERS_READ_ANY):
        return True
    if reseller is not None and batch.reseller_id == reseller.id:
        return ctx.has(Permission.VOUCHERS_READ_OWN)
    return False


async def get_batch(session: AsyncSession, ctx: ActorContext, batch_id: uuid.UUID) -> BatchView:
    batch = await _batch(ctx.bind(session), batch_id)
    reseller = await resellers.reseller_for_member(session, ctx)
    if not _may_read_batch(ctx, batch, reseller):
        raise NotFoundError("Lot introuvable")
    return await _batch_view(session, ctx, batch)


async def list_batches(
    session: AsyncSession, ctx: ActorContext, *, limit: int = 10
) -> list[BatchView]:
    """Lots du revendeur connecté, ou tous les lots pour un gestionnaire habilité."""
    stmt = select(VoucherBatch).order_by(VoucherBatch.created_at.desc()).limit(limit)
    if not ctx.has(Permission.VOUCHERS_READ_ANY):
        ctx.require(Permission.VOUCHERS_READ_OWN)
        reseller = await _self_reseller(session, ctx)
        stmt = stmt.where(VoucherBatch.reseller_id == reseller.id)
    batches = (await ctx.bind(session).execute(stmt)).scalars().all()
    return [await _batch_view(session, ctx, b) for b in batches]


async def printable_batch(
    session: AsyncSession,
    ctx: ActorContext,
    batch_id: uuid.UUID,
    *,
    vault: SecretVault,
    fmt: str = "pdf_a4",
) -> PrintableBatch:
    """Codes d'un lot prêt, pour impression. Lecture tracée (audit + travail d'impression)."""
    batch = await _batch(ctx.bind(session), batch_id)
    reseller = await resellers.reseller_for_member(session, ctx)
    if not _may_read_batch(ctx, batch, reseller):
        raise NotFoundError("Lot introuvable")
    if batch.status not in ("assigned", "completed", "partially_used"):
        raise ConflictError("Lot pas encore prêt")
    offer = await hotspot.get_offer(session, ctx, batch.offer_id)
    rows = (
        await session.execute(
            select(Voucher.id, Voucher.code_ciphertext, Voucher.price_minor)
            .where(Voucher.batch_id == batch.id, Voucher.status.in_(("created", "assigned")))
            .order_by(Voucher.id)
        )
    ).all()
    printable = [
        PrintableCode(
            vault.open_sealed(ctx.organization_id, codes.CODE_DOMAIN, voucher_id, sealed).decode(),
            offer.name,
            price,
        )
        for voucher_id, sealed, price in rows
    ]
    session.add(
        VoucherPrintJob(
            organization_id=ctx.organization_id,
            batch_id=batch.id,
            requested_by=ctx.member_id or batch.created_by,
            format=fmt,
            template="default",
            status="ready",
            expires_at=_now() + timedelta(hours=24),
        )
    )
    audit.record(
        session, ctx, "voucher.codes_read", "voucher_batch", batch.id, count=len(printable)
    )
    return PrintableBatch(
        await _batch_view(session, ctx, batch),
        printable,
        offer.uptime_limit_s,
        offer.validity_s,
        offer.data_limit_bytes,
    )


@dataclass(frozen=True, slots=True)
class StockLine:
    offer_id: uuid.UUID
    offer_name: str
    hotspot_name: str
    price_minor: int
    available: int


async def stock(session: AsyncSession, ctx: ActorContext) -> list[StockLine]:
    """Tickets prêts à vendre au comptoir, par forfait."""
    if not (ctx.has(Permission.SALES_RECORD_COUNTER) or ctx.has(Permission.VOUCHERS_READ_ANY)):
        ctx.require(Permission.SALES_RECORD_COUNTER)
    counts = dict(
        (
            await ctx.bind(session).execute(
                select(Voucher.offer_id, func.count())
                .where(
                    Voucher.status == "created",
                    Voucher.reseller_id.is_(None),
                    Voucher.router_sync_status == "synced",
                )
                .group_by(Voucher.offer_id)
            )
        ).all()
    )
    return [
        StockLine(o.id, o.name, o.hotspot_name, o.price_minor, counts.get(o.id, 0))
        for o in await hotspot.list_offers(session, ctx)
    ]


@dataclass(frozen=True, slots=True)
class ResellerStock:
    offer_name: str
    available: int
    sold: int


async def reseller_stock(session: AsyncSession, ctx: ActorContext) -> list[ResellerStock]:
    """Tickets du revendeur connecté par forfait : disponibles et vendus (déclarés)."""
    ctx.require(Permission.VOUCHERS_READ_OWN)
    reseller = await _self_reseller(session, ctx)
    rows = (
        await session.execute(
            select(
                Voucher.offer_id,
                func.count().filter(Voucher.status == "assigned"),
                func.count().filter(Voucher.status.in_(("sold", "activated"))),
            )
            .where(Voucher.reseller_id == reseller.id)
            .group_by(Voucher.offer_id)
        )
    ).all()
    out = []
    for offer_id, available, sold in rows:
        offer = await hotspot.get_offer(session, ctx, offer_id)
        out.append(ResellerStock(offer.name, available, sold))
    return out


# --------------------------------------------------------- ventes : appelé par sales


async def take_stock_voucher(
    session: AsyncSession, ctx: ActorContext, offer_id: uuid.UUID
) -> Voucher:
    """Réserve le prochain ticket de stock du forfait (verrou : deux ventes simultanées ne
    prennent jamais le même ticket)."""
    voucher = (
        await ctx.bind(session).execute(
            select(Voucher)
            .where(
                Voucher.offer_id == offer_id,
                Voucher.status == "created",
                Voucher.reseller_id.is_(None),
                Voucher.router_sync_status == "synced",
            )
            .order_by(Voucher.created_at, Voucher.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    if voucher is None:
        raise ConflictError("Plus de ticket en stock pour ce forfait : générez un lot")
    return voucher


async def find_by_code(
    session: AsyncSession, ctx: ActorContext, code: str, *, vault: SecretVault
) -> Voucher:
    normalized = codes.normalize(code)
    if normalized is None:
        raise NotFoundError("Ticket introuvable")
    fingerprint = vault.fingerprint(ctx.organization_id, codes.CODE_DOMAIN, normalized)
    voucher = (
        await ctx.bind(session).execute(
            select(Voucher).where(Voucher.code_hmac == fingerprint).with_for_update()
        )
    ).scalar_one_or_none()
    if voucher is None:
        raise NotFoundError("Ticket introuvable")
    return voucher


async def lock_voucher(session: AsyncSession, ctx: ActorContext, voucher_id: uuid.UUID) -> Voucher:
    voucher = (
        await ctx.bind(session).execute(
            select(Voucher).where(Voucher.id == voucher_id).with_for_update()
        )
    ).scalar_one_or_none()
    if voucher is None:
        raise NotFoundError("Ticket introuvable")
    return voucher


def reveal(ctx: ActorContext, voucher: Voucher, *, vault: SecretVault) -> str:
    return vault.open_sealed(
        ctx.organization_id, codes.CODE_DOMAIN, voucher.id, voucher.code_ciphertext
    ).decode()


async def mark_sold(
    session: AsyncSession, ctx: ActorContext, voucher: Voucher, *, sale_id: uuid.UUID, at: datetime
) -> None:
    if voucher.status not in ("created", "assigned"):
        raise ConflictError("Ticket déjà vendu ou inutilisable")
    previous = voucher.status
    voucher.status, voucher.sold_at = "sold", at
    voucher.version += 1
    await _journal(
        session, _events(ctx, [voucher.id], previous, "sold", reference=("sale", sale_id))
    )


async def revoke_sold(
    session: AsyncSession, ctx: ActorContext, voucher_id: uuid.UUID, *, reason: str
) -> None:
    """Vente annulée : le ticket est révoqué et désactivé sur le routeur."""
    voucher = (
        await ctx.bind(session).execute(
            select(Voucher).where(Voucher.id == voucher_id).with_for_update()
        )
    ).scalar_one()
    if voucher.status == "revoked":
        return
    previous = voucher.status
    voucher.status, voucher.revoked_at, voucher.revoke_reason = "revoked", _now(), reason
    voucher.version += 1
    await _journal(session, _events(ctx, [voucher.id], previous, "revoked", reason=reason))
    if voucher.router_sync_status == "synced":
        from mikrozone.modules.vouchers.actions import DisableVouchers  # noqa: PLC0415

        await operations.submit(
            session,
            ctx,
            voucher.router_id,
            DisableVouchers,
            {"voucher_ids": [str(voucher.id)]},
            idempotency_key=f"disable:{voucher.id}",
        )
        await hotspot.set_voucher_accounts_disabled(session, ctx, [voucher.id], disabled=True)


async def mark_activated(
    session: AsyncSession, ctx: ActorContext, voucher_id: uuid.UUID, *, at: datetime
) -> bool:
    """Première connexion constatée sur le routeur (lecture des sessions : lot 4). Déclenche
    les commissions « à l'activation ». Renvoie False si déjà activé."""
    voucher = (
        await ctx.bind(session).execute(
            select(Voucher).where(Voucher.id == voucher_id).with_for_update()
        )
    ).scalar_one_or_none()
    if voucher is None:
        raise NotFoundError("Ticket introuvable")
    if voucher.activated_at is not None or voucher.status in ("revoked", "expired"):
        return False
    previous = voucher.status
    offer = await hotspot.get_offer(session, ctx, voucher.offer_id)
    voucher.status, voucher.activated_at = "activated", at
    if offer.validity_s:
        voucher.expires_at = at + timedelta(seconds=offer.validity_s)
    voucher.version += 1
    await _journal(session, _events(ctx, [voucher.id], previous, "activated"))
    add_event(
        session,
        ctx.organization_id,
        "voucher.activated",
        ("voucher", voucher.id),
        {"at": at.isoformat()},
    )
    if voucher.reseller_id is not None:
        await commissions.accrue(
            session,
            ctx,
            voucher_id=voucher.id,
            reseller_id=voucher.reseller_id,
            offer_id=voucher.offer_id,
            hotspot_id=voucher.hotspot_id,
            base_amount_minor=voucher.price_minor,
            trigger=commissions.Trigger.ACTIVATION,
            at=at,
        )
    return True
